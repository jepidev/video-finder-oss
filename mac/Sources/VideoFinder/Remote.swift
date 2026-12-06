import Foundation
import Network

/// Video Finder on another Mac (say, a desktop Mac that holds the library), used through its phone server (PhoneServer,
/// docs/PHONE-API.md) as the iPhone does: same search, timeline and clip pages, videos played as
/// the small streams it makes. For when this Mac isn't on the home network (or the NAS isn't
/// mounted): home network first, then Tailscale.
struct RemoteMac: Codable, Equatable {
    var name: String
    var lan: String?
    var tailscale: String?
    var port: Int
    var token: String

    private static let key = "remoteMac"

    static var saved: RemoteMac? {
        get { UserDefaults.standard.data(forKey: key).flatMap { try? JSONDecoder().decode(RemoteMac.self, from: $0) } }
        set {
            if let newValue, let data = try? JSONEncoder().encode(newValue) {
                UserDefaults.standard.set(data, forKey: key)
            } else {
                UserDefaults.standard.removeObject(forKey: key)
            }
        }
    }
}

/// Where the library comes from, chosen in Settings; applies at launch.
enum LibraryPlace: String, CaseIterable, Identifiable {
    case local, remote, auto
    var id: String { rawValue }

    static let key = "libraryPlace"
    static var current: LibraryPlace {
        get { UserDefaults.standard.string(forKey: key).flatMap(LibraryPlace.init) ?? .local }
        set { UserDefaults.standard.set(newValue.rawValue, forKey: key) }
    }

    /// Set to the other Mac for sure (Settings, or a VF_REMOTE test run): no analysis or phone
    /// sharing here, even before the connection is made.
    static var forcedRemote: Bool { ProcessInfo.processInfo.environment["VF_REMOTE"] != nil || current == .remote }

    /// The library's folders are mounted here (the NAS): some root in roots.json exists.
    static func libraryMounted() -> Bool {
        let file = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Video Finder/roots.json")
        guard let data = try? Data(contentsOf: file),
              let roots = try? JSONSerialization.jsonObject(with: data) as? [String] else { return false }
        return roots.contains { FileManager.default.fileExists(atPath: $0) }
    }
}

/// How the clip page plays another Mac's clips, as on the iPhone: Auto, 360p and 1080p are
/// streams that Mac converts while you watch; Original is the file itself (its LUT put on here).
enum PlayQuality: String, CaseIterable, Identifiable {
    case auto, low = "360", hd = "1080", original
    var id: String { rawValue }
    var label: String { [.auto: "Auto (720p)", .low: "360p", .hd: "1080p"][self] ?? "Original" }
    var short: String { [.auto: "720p", .low: "360p", .hd: "1080p"][self] ?? "Original" }
    var detail: String { [.auto: "Fast to start", .low: "For a weak connection", .hd: "Sharper, slower to start"][self] ?? "The file itself" }
    var stream: String { [.low: "360", .hd: "1080"][self] ?? "auto" }  // the stream's q=

    static let key = "remotePlayQuality"
    static var current: PlayQuality {
        UserDefaults.standard.string(forKey: key).flatMap(PlayQuality.init) ?? .auto
    }
}

/// The session every engine request goes through. On another Mac it carries the pairing token
/// (the phone server checks it on every request); here it's the plain shared one.
enum Net {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var _session = URLSession.shared
    nonisolated(unsafe) private static var _token: String?

    static var session: URLSession { lock.withLock { _session } }
    static var token: String? { lock.withLock { _token } }
    static var isRemote: Bool { token != nil }

    static func use(token: String?) {
        var s = URLSession.shared
        if let token {
            let c = URLSessionConfiguration.default
            c.httpAdditionalHeaders = ["Authorization": "Bearer \(token)"]
            c.timeoutIntervalForRequest = 60
            c.connectionProxyDictionary = [:]
            s = URLSession(configuration: c)
        }
        lock.withLock { _session = s; _token = token }
    }

    /// A URL AVPlayer loads itself (it sends no header): the token goes in the query.
    static func media(_ url: URL) -> URL {
        guard let token, var c = URLComponents(url: url, resolvingAgainstBaseURL: true) else { return url }
        c.queryItems = (c.queryItems ?? []) + [URLQueryItem(name: "token", value: token)]
        return c.url ?? url
    }
}

/// Finding, pairing with and reaching the other Mac.
enum RemoteLink {
    /// Set from VF_REMOTE for a test run; never saved.
    nonisolated(unsafe) static var override: RemoteMac?

    struct Ping: Decodable {
        struct Addresses: Decodable { let lan: String?; let tailscale: String? }
        let name: String?
        let ready: Bool
        let clips: Int?
        let addresses: Addresses?
    }

    enum PingResult { case ok(Ping), unauthorized, failed }

    /// "http://host:port", IPv6 in brackets.
    static func base(host: String, port: Int) -> URL? {
        let h = host.contains(":") ? "[" + host.replacingOccurrences(of: "%", with: "%25") + "]" : host
        return URL(string: "http://\(h):\(port)")
    }

    static func isTailscale(_ host: String) -> Bool {
        let p = host.split(separator: ".").compactMap { Int($0) }
        return p.count == 4 && p[0] == 100 && (64...127).contains(p[1])
    }

    static func ping(_ base: URL, token: String, timeout: TimeInterval) async -> PingResult {
        var req = URLRequest(url: base.appendingPathComponent("api/ping"))
        req.timeoutInterval = timeout
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        guard let (data, resp) = try? await URLSession.shared.data(for: req),
              let code = (resp as? HTTPURLResponse)?.statusCode else { return .failed }
        if code == 401 { return .unauthorized }
        guard code == 200, let p = try? JSONDecoder().decode(Ping.self, from: data) else { return .failed }
        return .ok(p)
    }

    /// The first address of the other Mac that answers with its token: home network first
    /// (short timeout), then Tailscale. The saved addresses are refreshed from its answer.
    static func reach(_ m: RemoteMac) async -> (host: String, ping: Ping)? {
        var tries: [(String, TimeInterval)] = []
        if let lan = m.lan { tries.append((lan, 1.5)) }
        if let ts = m.tailscale { tries.append((ts, 4)) }
        for (h, timeout) in tries {
            guard let b = base(host: h, port: m.port) else { continue }
            if case .ok(let p) = await ping(b, token: m.token, timeout: timeout) {
                if let a = p.addresses {
                    var q = m
                    if let lan = a.lan { q.lan = lan }
                    if let ts = a.tailscale { q.tailscale = ts }
                    if let n = p.name { q.name = n }
                    if q != m, RemoteMac.saved == m { RemoteMac.saved = q }
                }
                return (h, p)
            }
        }
        return nil
    }

    /// Pairs with the Mac at host:port using the code it shows in Settings → iPhone.
    /// Returns the pairing, or what went wrong.
    static func pair(host: String, port: Int, code: String, name: String) async -> Result<RemoteMac, PairError> {
        guard let b = base(host: host, port: port) else { return .failure(.message("That address doesn't look right.")) }
        let code = code.trimmingCharacters(in: .whitespaces)
        for t in [code.uppercased(), code] {
            switch await ping(b, token: t, timeout: 5) {
            case .ok(let p):
                let ts = isTailscale(host) ? host : p.addresses?.tailscale
                let lan = isTailscale(host) ? p.addresses?.lan : host
                return .success(RemoteMac(name: p.name ?? name, lan: lan, tailscale: ts, port: port, token: t))
            case .unauthorized:
                continue
            case .failed:
                return .failure(.message("Couldn't reach \(name). Away from home, Tailscale needs to be on."))
            }
        }
        return .failure(.message("That code didn't work. It's in Settings → iPhone on the other Mac."))
    }

    /// "host" or "host:port" as typed (port 8767 by default).
    static func parse(address: String) -> (String, Int)? {
        var a = address.trimmingCharacters(in: .whitespaces)
        for prefix in ["http://", "https://"] where a.hasPrefix(prefix) { a.removeFirst(prefix.count) }
        a = a.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        var port = 8767
        if a.filter({ $0 == ":" }).count == 1, let i = a.lastIndex(of: ":"), let p = Int(a[a.index(after: i)...]) {
            port = p
            a = String(a[..<i])
        }
        return a.isEmpty ? nil : (a, port)
    }

    struct PairError: Error {
        let text: String
        static func message(_ s: String) -> PairError { PairError(text: s) }
    }
}

/// Macs sharing Video Finder on this network (Bonjour _videofinder._tcp), for pairing.
@MainActor
final class MacBrowser: ObservableObject {
    struct Found: Identifiable, Hashable {
        let name: String
        let endpoint: NWEndpoint
        var id: String { "\(endpoint)" }
    }

    @Published private(set) var found: [Found] = []
    private var browser: NWBrowser?

    func start() {
        guard browser == nil else { return }
        let me = PhoneServer.macName()
        let b = NWBrowser(for: .bonjourWithTXTRecord(type: PhoneServer.serviceType, domain: nil), using: .tcp)
        b.browseResultsChangedHandler = { [weak self] results, _ in
            let list = results.compactMap { r -> Found? in
                var name: String?
                if case .bonjour(let txt) = r.metadata { name = txt["name"] }
                if name == nil, case .service(let n, _, _, _) = r.endpoint { name = n }
                guard let name, name != me else { return nil }  // not this Mac
                return Found(name: name, endpoint: r.endpoint)
            }
            Task { @MainActor in
                var seen = Set<String>()
                self?.found = list.sorted { $0.name < $1.name }.filter { seen.insert($0.name).inserted }
            }
        }
        b.stateUpdateHandler = { state in if case .failed = state { b.cancel() } }
        b.start(queue: .main)
        browser = b
    }

    func stop() { browser?.cancel(); browser = nil }

    /// The service's IPv4 address and port, by connecting to it once.
    func resolve(_ f: Found) async -> (String, Int)? {
        let params = NWParameters.tcp
        if let ip = params.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options { ip.version = .v4 }
        let conn = NWConnection(to: f.endpoint, using: params)
        return await withCheckedContinuation { cont in
            var done = false
            func finish(_ v: (String, Int)?) {
                guard !done else { return }
                done = true
                conn.cancel()
                cont.resume(returning: v)
            }
            conn.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    if case .hostPort(let host, let port)? = conn.currentPath?.remoteEndpoint {
                        var h: String
                        switch host {
                        case .ipv4(let a): h = "\(a)"
                        case .ipv6(let a): h = "\(a)"
                        case .name(let n, _): h = n
                        @unknown default: h = "\(host)"
                        }
                        if let i = h.firstIndex(of: "%"), !h.contains(":") { h = String(h[..<i]) }
                        finish((h, Int(port.rawValue)))
                    } else { finish(nil) }
                case .failed, .cancelled: finish(nil)
                default: break
                }
            }
            conn.start(queue: .main)
            DispatchQueue.main.asyncAfter(deadline: .now() + 5) { finish(nil) }
        }
    }
}
