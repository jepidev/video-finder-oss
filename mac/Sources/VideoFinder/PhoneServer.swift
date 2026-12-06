import Darwin
import Foundation
import Network
import SystemConfiguration

/// The server the iPhone app talks to (contract: docs/PHONE-API.md). It listens on every
/// interface (home network and Tailscale), advertises itself over Bonjour, checks the pairing
/// token, passes the read-only search API through to the engine (which stays on localhost) and
/// streams clip files with Range support so AVPlayer can seek.
/// Plain Foundation + Network, nothing from the app, so it can be run on its own for testing.
final class PhoneServer: @unchecked Sendable {
    static let serviceType = "_videofinder._tcp"
    static let defaultPort: UInt16 = 8767

    enum State: Equatable {
        case stopped, starting
        case ready(port: UInt16)
        case failed(String)
    }

    struct Addresses: Equatable {
        var lan: String?
        var tailscale: String?
    }

    /// What the server needs to know about a clip to serve its file or LUT.
    struct ClipFile {
        let path: String
        let light: String?
        let lut: String?
    }

    let name: String
    let engineBase: URL
    let lutFolder: URL
    /// Where the engine keeps finished downloads (vf/export.py). /export/<job> serves files from
    /// here, or the clip's own original when the engine says it's a passthrough.
    var exportFolder = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Caches/Video Finder/exports")
    /// Called on the server's queue whenever the listener changes state.
    var onState: (@Sendable (State) -> Void)?
    /// iPhone backup into the photo library (/api/backup/…); nil = not offered.
    var backup: PhoneBackup?

    let queue = DispatchQueue(label: "phone-server")
    let session: URLSession
    private let lock = NSLock()
    private var _token: String
    private var listener: NWListener?
    private var connections: [ObjectIdentifier: PhoneConnection] = [:]
    private var clipCache: [String: (ClipFile, Date)] = [:]

    init(name: String, token: String, engineBase: URL, lutFolder: URL) {
        self.name = name
        self._token = token
        self.engineBase = engineBase
        self.lutFolder = lutFolder
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 120  // a first search after launch, or Claude (/api/ask), takes a while
        config.connectionProxyDictionary = [:]  // the engine is on localhost; never via a proxy
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        session = URLSession(configuration: config)
    }

    var token: String {
        get { lock.withLock { _token } }
        set { lock.withLock { _token = newValue } }
    }

    // MARK: Listener

    /// 8767 normally; a test harness picks another.
    var preferredPort = PhoneServer.defaultPort

    func start() { queue.async { self.listen(on: self.preferredPort) } }

    func stop() {
        queue.async {
            self.listener?.cancel()
            self.listener = nil
            let open = self.lock.withLock { Array(self.connections.values) }
            open.forEach { $0.close() }
            self.onState?(.stopped)
        }
    }

    /// 8767 when it's free, else whatever port the system gives (the Bonjour record carries it).
    private func listen(on port: UInt16) {
        onState?(.starting)
        let params = NWParameters.tcp
        params.includePeerToPeer = false
        let l: NWListener
        do {
            l = port == 0 ? try NWListener(using: params) : try NWListener(using: params, on: NWEndpoint.Port(rawValue: port)!)
        } catch {
            if port != 0 { return listen(on: 0) }
            onState?(.failed(error.localizedDescription))
            return
        }
        var txt = NWTXTRecord()
        txt["name"] = name
        l.service = NWListener.Service(name: name, type: Self.serviceType, txtRecord: txt)
        l.newConnectionHandler = { [weak self] c in self?.accept(c) }
        l.stateUpdateHandler = { [weak self, weak l] state in
            guard let self, let l, self.listener === l else { return }
            switch state {
            case .ready:
                self.onState?(.ready(port: l.port?.rawValue ?? port))
            case .failed(let err):
                l.cancel()
                self.listener = nil
                if port != 0, case .posix(let code) = err, code == .EADDRINUSE {
                    self.listen(on: 0)
                } else {
                    self.onState?(.failed(err.localizedDescription))
                }
            default:
                break
            }
        }
        listener = l
        l.start(queue: queue)
    }

    private func accept(_ c: NWConnection) {
        let conn = PhoneConnection(c, server: self)
        lock.withLock { connections[ObjectIdentifier(conn)] = conn }
        conn.start()
    }

    func forget(_ conn: PhoneConnection) {
        _ = lock.withLock { connections.removeValue(forKey: ObjectIdentifier(conn)) }
    }

    // MARK: Engine

    enum EngineError: Error { case notAnswering, notFound }

    /// The engine's own answer, unchanged. `pathAndQuery` keeps the client's percent-encoding.
    func engine(_ pathAndQuery: String, timeout: TimeInterval = 60, post: Data? = nil) async throws -> (Int, String?, Data) {
        guard let url = URL(string: engineBase.absoluteString + pathAndQuery) else { throw EngineError.notFound }
        var req = URLRequest(url: url)
        req.timeoutInterval = timeout
        if let post {
            req.httpMethod = "POST"
            req.httpBody = post
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        do {
            let (data, resp) = try await session.data(for: req)
            let http = resp as? HTTPURLResponse
            return (http?.statusCode ?? 502, http?.value(forHTTPHeaderField: "Content-Type"), data)
        } catch {
            throw EngineError.notAnswering
        }
    }

    /// AVPlayer asks for many ranges of the same clip: remember the lookup for a few minutes.
    func clip(_ id: String) async throws -> ClipFile {
        if let (c, at) = lock.withLock({ clipCache[id] }), Date().timeIntervalSince(at) < 300 { return c }
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#")
        let q = id.addingPercentEncoding(withAllowedCharacters: allowed) ?? id
        let (status, _, data) = try await engine("/api/clip?id=" + q)
        guard status == 200, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let path = obj["path"] as? String else { throw EngineError.notFound }
        // Same rule as the Mac app: an explicit LUT, else Sony S-Log3 for log clips.
        let lut = obj["lut"] as? String ?? ((obj["log"] as? Bool) == true ? "SLog3SGamut3.CineToLC-709TypeA.cube" : nil)
        let c = ClipFile(path: path, light: obj["light"] as? String, lut: lut)
        lock.withLock { clipCache[id] = (c, Date()) }
        return c
    }

    /// The video of a Live Photo (by photo id), remembered like clips.
    func livePhoto(_ id: String) async throws -> String {
        let key = "live:" + id
        if let (c, at) = lock.withLock({ clipCache[key] }), Date().timeIntervalSince(at) < 300 { return c.path }
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#")
        let q = id.addingPercentEncoding(withAllowedCharacters: allowed) ?? id
        let (status, _, data) = try await engine("/api/media/item?id=" + q)
        guard status == 200, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let path = obj["live"] as? String else { throw EngineError.notFound }
        lock.withLock { clipCache[key] = (ClipFile(path: path, light: nil, lut: nil), Date()) }
        return path
    }

    /// A photo's original file (by photo id), for another Mac's "Original File" download.
    func photoFile(_ id: String) async throws -> String {
        let key = "photo:" + id
        if let (c, at) = lock.withLock({ clipCache[key] }), Date().timeIntervalSince(at) < 300 { return c.path }
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#")
        let q = id.addingPercentEncoding(withAllowedCharacters: allowed) ?? id
        let (status, _, data) = try await engine("/api/media/item?id=" + q)
        guard status == 200, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (obj["kind"] as? String) == "photo", let path = obj["path"] as? String else { throw EngineError.notFound }
        lock.withLock { clipCache[key] = (ClipFile(path: path, light: nil, lut: nil), Date()) }
        return path
    }

    /// Ready = the engine answers; clips = how many it has loaded.
    func pingEngine() async -> (Bool, Int?) {
        guard let (status, _, data) = try? await engine("/api/library", timeout: 4), status == 200 else { return (false, nil) }
        let roots = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["roots"] as? [[String: Any]]
        return (true, roots.map { $0.reduce(0) { $0 + ($1["clips"] as? Int ?? 0) } })
    }

    // MARK: This Mac

    static func macName() -> String {
        (SCDynamicStoreCopyComputerName(nil, nil) as String?) ?? Host.current().localizedName ?? "Mac"
    }

    /// The home-network IPv4 (en0 first) and the Tailscale one (100.64.0.0/10, on a utun).
    static func addresses() -> Addresses {
        var out = Addresses()
        var otherLAN: String?
        var ifap: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifap) == 0, let first = ifap else { return out }
        defer { freeifaddrs(ifap) }
        for p in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let ifa = p.pointee
            guard let sa = ifa.ifa_addr, sa.pointee.sa_family == UInt8(AF_INET),
                  ifa.ifa_flags & UInt32(IFF_UP) != 0, ifa.ifa_flags & UInt32(IFF_LOOPBACK) == 0 else { continue }
            var addr = sa.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee.sin_addr }
            let v = UInt32(bigEndian: addr.s_addr)
            var buf = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
            inet_ntop(AF_INET, &addr, &buf, socklen_t(INET_ADDRSTRLEN))
            let ip = String(cString: buf)
            let name = String(cString: ifa.ifa_name)
            if v & 0xFFC0_0000 == 0x6440_0000 {            // 100.64.0.0/10: Tailscale
                if out.tailscale == nil { out.tailscale = ip }
            } else if v & 0xFFFF_0000 == 0xA9FE_0000 {     // 169.254/16: no DHCP, useless
                continue
            } else if name == "en0" {
                out.lan = ip
            } else if name.hasPrefix("en"), otherLAN == nil {
                otherLAN = ip
            }
        }
        if out.lan == nil { out.lan = otherLAN }
        return out
    }

    /// 6 characters a person can read back: no 0/O/1/I.
    static func newToken() -> String {
        let chars = Array("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        return String((0..<6).map { _ in chars.randomElement()! })
    }
}

/// One TCP connection: reads requests one after the other (keep-alive) and answers each.
final class PhoneConnection: @unchecked Sendable {
    private let c: NWConnection
    private let server: PhoneServer  // the server cuts the cycle in forget()
    private let queue: DispatchQueue
    private var buffer = Data()
    private var closed = false

    struct Request {
        var method: String
        var path: String            // still percent-encoded
        var query: [String]         // raw "k=v" items, still percent-encoded
        var headers: [String: String]
        var keepAlive: Bool
        var isHead: Bool { method == "HEAD" }

        func param(_ k: String) -> String? {
            query.first { $0.hasPrefix(k + "=") }.map { String($0.dropFirst(k.count + 1)).removingPercentEncoding ?? "" }
        }
    }

    init(_ c: NWConnection, server: PhoneServer) {
        self.c = c
        self.server = server
        queue = DispatchQueue(label: "phone-connection", target: .global(qos: .userInitiated))
    }

    func start() {
        c.stateUpdateHandler = { [self] state in
            switch state {
            case .failed, .cancelled: close()
            default: break
            }
        }
        c.start(queue: queue)
        readRequest()
    }

    /// Safe from any queue; streaming notices `closed` and stops (AVPlayer hangs up mid-file all the time).
    func close() {
        queue.async { [self] in
            guard !closed else { return }
            closed = true
            c.stateUpdateHandler = nil
            c.cancel()
            server.forget(self)
        }
    }

    // MARK: Reading

    private func readRequest() {
        guard !closed else { return }
        if let end = buffer.range(of: Data("\r\n\r\n".utf8)) {
            let head = String(decoding: buffer[buffer.startIndex..<end.lowerBound], as: UTF8.self)
            buffer.removeSubrange(buffer.startIndex..<end.upperBound)
            return handle(head)
        }
        if buffer.count > 64 * 1024 { return close() }
        c.receive(minimumIncompleteLength: 1, maximumLength: 64 * 1024) { [self] data, _, done, err in
            if let data { buffer.append(data) }
            if err != nil { return close() }
            if done && buffer.range(of: Data("\r\n\r\n".utf8)) == nil { return close() }
            readRequest()
        }
    }

    private func parse(_ head: String) -> Request? {
        let lines = head.components(separatedBy: "\r\n")
        let parts = lines[0].split(separator: " ")
        guard parts.count == 3 else { return nil }
        var headers: [String: String] = [:]
        for l in lines.dropFirst() {
            guard let colon = l.firstIndex(of: ":") else { continue }
            headers[l[..<colon].lowercased()] = l[l.index(after: colon)...].trimmingCharacters(in: .whitespaces)
        }
        let target = String(parts[1])
        let pathEnd = target.firstIndex(of: "?") ?? target.endIndex
        let query = pathEnd == target.endIndex ? [] :
            target[target.index(after: pathEnd)...].split(separator: "&").map(String.init)
        let conn = headers["connection"]?.lowercased() ?? ""
        let keepAlive = parts[2] == "HTTP/1.1" ? conn != "close" : conn == "keep-alive"
        return Request(method: String(parts[0]), path: String(target[..<pathEnd]), query: query,
                       headers: headers, keepAlive: keepAlive)
    }

    // MARK: Routing

    private func handle(_ head: String) {
        guard var req = parse(head) else {
            return respond(400, json: ["error": "bad request"], req: nil)
        }
        // Any engine POST (people edits, keywords, hide rules, transcripts, duplicates…): the iPhone
        // uses a few, another Mac's Video Finder (remote mode) uses all of them.
        let isBackup = req.path.hasPrefix("/api/backup/") && ["GET", "POST", "PUT"].contains(req.method)
        let isPost = req.method == "POST" && req.path.hasPrefix("/api/") && !isBackup
        guard req.method == "GET" || req.method == "HEAD" || isPost || isBackup else {
            req.keepAlive = false  // its body is still unread: don't take it for the next request
            return respond(405, json: ["error": "read only"], req: req)
        }
        if isPost || (isBackup && req.method != "GET") {
            // The body is read only after the token checks out.
            req.keepAlive = req.keepAlive && authorized(req)
        }
        guard authorized(req) else {
            return respond(401, json: ["error": "unauthorized"], req: req)
        }
        let p = req.path
        if isBackup { return backup(req) }
        if isPost { return post(req, timeout: p == "/api/ask" ? 120 : 300) }
        if p == "/api/ping" { return ping(req) }
        // Every engine GET (search, timeline, clip pages, people, transcripts, status…) and its
        // pictures pass through unchanged.
        if p.hasPrefix("/api/") || p.hasPrefix("/thumb/") || p.hasPrefix("/pthumb/")
            || p.hasPrefix("/face/") || p.hasPrefix("/pface/") { return proxy(req) }
        if p.hasPrefix("/video/") { return video(req) }
        if p.hasPrefix("/live/") { return live(req) }
        if p.hasPrefix("/original/") { return original(req) }
        if p.hasPrefix("/export/") { return exportFile(req) }
        if p.hasPrefix("/lut/") { return lut(req) }
        respond(404, json: ["error": "not found"], req: req)
    }

    private func authorized(_ req: Request) -> Bool {
        let bearer = req.headers["authorization"].flatMap { h in
            h.lowercased().hasPrefix("bearer ") ? String(h.dropFirst(7)).trimmingCharacters(in: .whitespaces) : nil
        }
        guard let given = bearer ?? req.param("token") else { return false }
        return given.uppercased() == server.token
    }

    /// POST /api/ask (Claude smart search in the engine), /api/export (start a download) and
    /// /api/people/name|hide|merge|split: the JSON body passes through unchanged.
    private func post(_ req: Request, timeout: TimeInterval) {
        guard req.headers["transfer-encoding"] == nil, let n = Int(req.headers["content-length"] ?? "0"),
              n >= 0, n <= 1 << 20 else {
            var r = req
            r.keepAlive = false
            return respond(411, json: ["error": "need a Content-Length under 1 MB"], req: r)
        }
        readBody(n) { [self] body in
            let query = req.query.filter { !$0.hasPrefix("token=") }
            let target = req.path + (query.isEmpty ? "" : "?" + query.joined(separator: "&"))
            later { [self] in
                do {
                    let (status, type, data) = try await server.engine(target, timeout: timeout, post: body)
                    let out = req.path == "/api/export" ? Self.withoutFile(data) : data
                    queue.async { self.respond(status, type: type ?? "application/json", body: out, req: req) }
                } catch {
                    queue.async { self.respond(503, json: ["error": "starting"], req: req) }
                }
            }
        }
    }

    /// /api/backup/…: JSON bodies up to 1 MB, and pieces of a file (PUT) up to 64 MB.
    private func backup(_ req: Request) {
        guard let b = server.backup else { return respond(404, json: ["error": "backup off"], req: req) }
        let limit = req.method == "PUT" ? 64 << 20 : 1 << 20
        let n = req.method == "GET" ? 0 : Int(req.headers["content-length"] ?? "")
        guard req.headers["transfer-encoding"] == nil, let n, n >= 0, n <= limit else {
            var r = req
            r.keepAlive = false
            return respond(411, json: ["error": "need a Content-Length under \(limit >> 20) MB"], req: r)
        }
        readBody(n) { [self] body in
            later { [self] in
                let (status, json) = b.handle(method: req.method, path: req.path, param: req.param, body: body)
                queue.async { self.respond(status, json: json, req: req) }
            }
        }
    }

    private func readBody(_ n: Int, then: @escaping (Data) -> Void) {
        guard !closed else { return }
        if buffer.count >= n {
            let body = Data(buffer.prefix(n))
            buffer.removeFirst(n)
            return then(body)
        }
        c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 20) { [self] data, _, done, err in
            if let data { buffer.append(data) }
            if err != nil || (done && buffer.count < n) { return close() }
            readBody(n, then: then)
        }
    }

    /// Runs `work` off the connection's queue, then answers on it.
    private func later(_ work: @escaping @Sendable () async -> Void) {
        Task.detached { await work() }
    }

    private func ping(_ req: Request) {
        later { [self] in
            let (ready, clips) = await server.pingEngine()
            let a = PhoneServer.addresses()
            let body: [String: Any] = ["name": server.name, "ready": ready, "clips": clips.map { $0 as Any } ?? NSNull(),
                                       "addresses": ["lan": a.lan.map { $0 as Any } ?? NSNull(),
                                                     "tailscale": a.tailscale.map { $0 as Any } ?? NSNull()]]
            queue.async { self.respond(200, json: body, req: req) }
        }
    }

    private func proxy(_ req: Request) {
        let query = req.query.filter { !$0.hasPrefix("token=") }
        let target = req.path + (query.isEmpty ? "" : "?" + query.joined(separator: "&"))
        later { [self] in
            do {
                // A reload re-reads every folder index (minutes); the rest answer within a minute.
                let (status, type, data) = try await server.engine(target, timeout: req.path == "/api/reload" ? 900 : 60)
                var out = req.path == "/api/export" ? Self.withoutFile(data) : data
                if req.path == "/api/stream/index.m3u8" && status == 200 {
                    out = Self.withToken(out, token: server.token)
                }
                queue.async { self.respond(status, type: type ?? "application/json", body: out, req: req) }
            } catch {
                queue.async { self.respond(503, json: ["error": "starting"], req: req) }
            }
        }
    }

    /// AVPlayer loads the segments itself, with no header: each segment URI of the engine's
    /// playlist ("seg.ts?id=…&n=3", relative to the playlist) gets the token too.
    static func withToken(_ playlist: Data, token: String) -> Data {
        let text = String(decoding: playlist, as: UTF8.self)
        let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map { line -> String in
            let l = String(line)
            guard !l.isEmpty, !l.hasPrefix("#") else { return l }
            return l + (l.contains("?") ? "&" : "?") + "token=" + token
        }
        return Data(lines.joined(separator: "\n").utf8)
    }

    /// The engine's export JSON says where the file is on the Mac; the phone doesn't need that.
    static func withoutFile(_ data: Data) -> Data {
        guard var obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return data }
        obj["file"] = nil
        obj["clip"] = nil
        return (try? JSONSerialization.data(withJSONObject: obj)) ?? data
    }

    /// GET /export/<job>: a finished download. The job id is only ever looked up in the engine,
    /// never used as a path, and the file the engine names must be in the exports folder or be
    /// that job's clip itself (a full-quality original, served as it is).
    private func exportFile(_ req: Request) {
        let job = String(req.path.dropFirst("/export/".count))
        guard job.count == 20, job.allSatisfy({ $0.isHexDigit && !$0.isUppercase }) else {
            return respond(404, json: ["error": "not found"], req: req)
        }
        later { [self] in
            do {
                let (status, _, data) = try await server.engine("/api/export?job=" + job)
                guard status == 200, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      obj["state"] as? String == "done", let file = obj["file"] as? String else {
                    return queue.async { self.respond(404, json: ["error": "not ready"], req: req) }
                }
                let real = URL(fileURLWithPath: file).standardizedFileURL.resolvingSymlinksInPath().path
                let folder = server.exportFolder.standardizedFileURL.resolvingSymlinksInPath().path + "/"
                var allowed = real.hasPrefix(folder)
                if !allowed, let clipID = obj["clip"] as? String {
                    let original = try await server.clip(clipID).path
                    allowed = URL(fileURLWithPath: original).standardizedFileURL.resolvingSymlinksInPath().path == real
                }
                guard allowed else { return queue.async { self.respond(404, json: ["error": "not found"], req: req) } }
                let name = obj["name"] as? String ?? "\(job).mp4"
                let type = (real as NSString).pathExtension.lowercased() == "mov" ? "video/quicktime" : "video/mp4"
                queue.async {
                    self.serve(file: real, type: type, extra: ["Content-Disposition": Self.disposition(name)], req: req)
                }
            } catch PhoneServer.EngineError.notAnswering {
                queue.async { self.respond(503, json: ["error": "starting"], req: req) }
            } catch {
                queue.async { self.respond(404, json: ["error": "not found"], req: req) }
            }
        }
    }

    /// attachment; filename="<ASCII fallback>"; filename*=UTF-8''<percent-encoded name>
    static func disposition(_ name: String) -> String {
        let plain = String(name.map { $0.isASCII && ($0.isLetter || $0.isNumber || "._- ".contains($0)) ? $0 : "_" })
        var allowed = CharacterSet.alphanumerics
        allowed.insert(charactersIn: ".-_")
        let encoded = name.addingPercentEncoding(withAllowedCharacters: allowed) ?? plain
        return "attachment; filename=\"\(plain)\"; filename*=UTF-8''\(encoded)"
    }

    /// Looks the clip up, then hands it to `then` on the connection's queue (or answers the error).
    private func withClip(_ prefix: String, _ req: Request, then: @escaping (PhoneServer.ClipFile) -> Void) {
        let id = String(req.path.dropFirst(prefix.count)).removingPercentEncoding ?? ""
        later { [self] in
            do {
                let clip = try await server.clip(id)
                queue.async { then(clip) }
            } catch PhoneServer.EngineError.notAnswering {
                queue.async { self.respond(503, json: ["error": "starting"], req: req) }
            } catch {
                queue.async { self.respond(404, json: ["error": "not found"], req: req) }
            }
        }
    }

    private func lut(_ req: Request) {
        withClip("/lut/", req) { [self] clip in
            let folder = server.lutFolder.standardizedFileURL.path + "/"
            guard let name = clip.lut else { return respond(404, json: ["error": "no lut"], req: req) }
            let url = server.lutFolder.appendingPathComponent(name).standardizedFileURL
            guard url.path.hasPrefix(folder), let data = try? Data(contentsOf: url) else {
                return respond(404, json: ["error": "no lut"], req: req)
            }
            respond(200, type: "text/plain; charset=utf-8", body: data, req: req)
        }
    }

    // MARK: Video

    private func video(_ req: Request) {
        withClip("/video/", req) { [self] clip in
            let file = req.param("quality") == "original" ? clip.path : (clip.light ?? clip.path)
            let type: String
            switch (file as NSString).pathExtension.lowercased() {
            case "mp4", "m4v", "lrf", "lrv", "insv": type = "video/mp4"  // Insta360 .lrv/.insv are MP4 inside
            case "mov": type = "video/quicktime"
            default: return respond(415, json: ["error": "unsupported"], req: req)
            }
            serve(file: file, type: type, req: req)
        }
    }

    /// GET /original/<photo id>: the photo's file as it is (another Mac's "Original File" download).
    private func original(_ req: Request) {
        let id = String(req.path.dropFirst("/original/".count)).removingPercentEncoding ?? ""
        later { [self] in
            do {
                let file = try await server.photoFile(id)
                let ext = (file as NSString).pathExtension.lowercased()
                let type = ["jpg": "image/jpeg", "jpeg": "image/jpeg", "heic": "image/heic", "heif": "image/heif",
                            "png": "image/png", "gif": "image/gif", "tif": "image/tiff", "tiff": "image/tiff",
                            "webp": "image/webp"][ext] ?? "application/octet-stream"
                let name = (file as NSString).lastPathComponent
                queue.async { self.serve(file: file, type: type, extra: ["Content-Disposition": Self.disposition(name)], req: req) }
            } catch PhoneServer.EngineError.notAnswering {
                queue.async { self.respond(503, json: ["error": "starting"], req: req) }
            } catch {
                queue.async { self.respond(404, json: ["error": "not found"], req: req) }
            }
        }
    }

    /// GET /live/<photo id>: a Live Photo's short video. The file is only ever the one the engine
    /// lists for that photo.
    private func live(_ req: Request) {
        let id = String(req.path.dropFirst("/live/".count)).removingPercentEncoding ?? ""
        later { [self] in
            do {
                let file = try await server.livePhoto(id)
                let ext = (file as NSString).pathExtension.lowercased()
                queue.async { self.serve(file: file, type: ext == "mp4" ? "video/mp4" : "video/quicktime", req: req) }
            } catch PhoneServer.EngineError.notAnswering {
                queue.async { self.respond(503, json: ["error": "starting"], req: req) }
            } catch {
                queue.async { self.respond(404, json: ["error": "not found"], req: req) }
            }
        }
    }

    /// A file from disk with Range support (/video, /live and /export). Runs on the connection's queue.
    private func serve(file: String, type: String, extra: [String: String] = [:], req: Request) {
        // On the connection's own queue: a slow NAS only holds up this connection.
        guard let fh = FileHandle(forReadingAtPath: file) else {
            return respond(404, json: ["error": "file not reachable"], req: req)
        }
        let size = Int64((try? fh.seekToEnd()) ?? 0)
        var headers = extra.merging(["Accept-Ranges": "bytes", "Content-Type": type]) { $1 }
        var start: Int64 = 0, length = size, status = 200
        switch Self.range(req.headers["range"], size: size) {
        case .whole:
            break
        case .part(let a, let b):
            status = 206
            start = a
            length = b - a + 1
            headers["Content-Range"] = "bytes \(a)-\(b)/\(size)"
        case .unsatisfiable:
            try? fh.close()
            return respond(416, headers: ["Content-Range": "bytes */\(size)", "Accept-Ranges": "bytes"],
                           type: "application/json", body: Data(#"{"error": "range"}"#.utf8), req: req)
        }
        headers["Content-Length"] = String(length)
        sendHead(status, headers: headers, keepAlive: req.keepAlive)
        if req.isHead || length == 0 {
            try? fh.close()
            return finished(req)
        }
        do { try fh.seek(toOffset: UInt64(start)) } catch { try? fh.close(); return close() }
        stream(fh, remaining: length, req: req)
    }

    /// 1 MB at a time; the next read starts once the network stack has taken the previous one.
    private func stream(_ fh: FileHandle, remaining: Int64, req: Request) {
        guard !closed else { try? fh.close(); return }
        guard remaining > 0 else { try? fh.close(); return finished(req) }
        guard let data = try? fh.read(upToCount: Int(min(remaining, 1 << 20))), !data.isEmpty else {
            try? fh.close()
            return close()  // file shrank or NAS gone: the length we promised can't be met
        }
        c.send(content: data, completion: .contentProcessed { [self] err in
            if err != nil { try? fh.close(); return close() }
            stream(fh, remaining: remaining - Int64(data.count), req: req)
        })
    }

    enum ByteRange: Equatable { case whole, part(Int64, Int64), unsatisfiable }

    /// "bytes=a-b", "bytes=a-", "bytes=-n" (the last n). Only the first of several ranges is served;
    /// anything malformed is ignored and the whole file sent, as RFC 9110 allows.
    static func range(_ header: String?, size: Int64) -> ByteRange {
        guard let h = header?.trimmingCharacters(in: .whitespaces), h.lowercased().hasPrefix("bytes=") else { return .whole }
        let spec = h.dropFirst(6).split(separator: ",").first?.trimmingCharacters(in: .whitespaces) ?? ""
        guard let dash = spec.firstIndex(of: "-") else { return .whole }
        let a = spec[..<dash].trimmingCharacters(in: .whitespaces), b = spec[spec.index(after: dash)...].trimmingCharacters(in: .whitespaces)
        if a.isEmpty {
            guard let n = Int64(b) else { return .whole }
            if n <= 0 || size == 0 { return .unsatisfiable }
            return .part(max(0, size - n), size - 1)
        }
        guard let start = Int64(a) else { return .whole }
        var end = size - 1
        if !b.isEmpty {
            guard let e = Int64(b) else { return .whole }
            if e < start { return .whole }
            end = min(e, size - 1)
        }
        return start < size ? .part(start, end) : .unsatisfiable
    }

    // MARK: Writing

    private static let reasons = [200: "OK", 206: "Partial Content", 400: "Bad Request", 401: "Unauthorized",
                                  404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 411: "Length Required", 415: "Unsupported Media Type",
                                  416: "Range Not Satisfiable", 422: "Unprocessable Content", 500: "Internal Server Error", 502: "Bad Gateway",
                                  503: "Service Unavailable"]

    private func sendHead(_ status: Int, headers: [String: String], keepAlive: Bool) {
        var text = "HTTP/1.1 \(status) \(Self.reasons[status] ?? "Status")\r\n"
        for (k, v) in headers { text += "\(k): \(v)\r\n" }
        text += "Connection: \(keepAlive ? "keep-alive" : "close")\r\n\r\n"
        c.send(content: Data(text.utf8), completion: .contentProcessed { [self] err in if err != nil { close() } })
    }

    private func respond(_ status: Int, json: [String: Any], req: Request?) {
        let data = (try? JSONSerialization.data(withJSONObject: json)) ?? Data("{}".utf8)
        respond(status, type: "application/json", body: data, req: req)
    }

    private func respond(_ status: Int, headers: [String: String] = [:], type: String, body: Data, req: Request?) {
        guard !closed else { return }
        var h = headers
        h["Content-Type"] = type
        h["Content-Length"] = String(body.count)
        h["Cache-Control"] = h["Cache-Control"] ?? (req.map { $0.path.hasPrefix("/thumb/") || $0.path.hasPrefix("/face/") } == true ? "max-age=86400" : "no-store")
        let keepAlive = req?.keepAlive ?? false
        sendHead(status, headers: h, keepAlive: keepAlive)
        if req?.isHead != true && !body.isEmpty {
            c.send(content: body, completion: .contentProcessed { [self] err in if err != nil { close() } })
        }
        if let req { finished(req) } else { close() }
    }

    /// After a whole response: wait for the next request, or hang up.
    private func finished(_ req: Request) {
        // Sends complete in order, so a final empty send tells us everything before it went out.
        c.send(content: nil, completion: .contentProcessed { [self] _ in
            if req.keepAlive { readRequest() } else { close() }
        })
    }
}
