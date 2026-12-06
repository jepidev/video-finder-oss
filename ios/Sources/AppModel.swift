import Foundation
import Network
import Observation
import SwiftUI

/// The Mac this phone is paired with. Two ways to reach it: its address on the home network,
/// and its Tailscale address (100.x.y.z) for when the phone is away.
struct Pairing: Codable, Equatable {
    var name: String
    var lan: String?
    var tailscale: String?
    var port: Int
    var token: String

    private static let key = "pairing"

    static func load() -> Pairing? {
        UserDefaults.standard.data(forKey: key).flatMap { try? JSONDecoder().decode(Pairing.self, from: $0) }
    }

    static func save(_ p: Pairing?) {
        if let p, let data = try? JSONEncoder().encode(p) {
            UserDefaults.standard.set(data, forKey: key)
        } else {
            UserDefaults.standard.removeObject(forKey: key)
        }
    }

    /// From videofinder-phone://pair?host=&port=&token=&name=&tailscale= (the Mac's QR code).
    init?(url: URL) {
        guard url.scheme == "videofinder-phone", url.host == "pair",
              let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems else { return nil }
        func v(_ k: String) -> String? { items.first { $0.name == k }?.value.flatMap { $0.isEmpty ? nil : $0 } }
        guard let token = v("token"), v("host") != nil || v("tailscale") != nil else { return nil }
        // A Mac with no home-network address puts its Tailscale one in host.
        var lan = v("host"), ts = v("tailscale")
        if let h = lan, isTailscale(h) { ts = ts ?? h; lan = nil }
        self.init(name: v("name") ?? "Mac", lan: lan, tailscale: ts,
                  port: v("port").flatMap(Int.init) ?? 8767, token: token)
    }

    init(name: String, lan: String?, tailscale: String?, port: Int, token: String) {
        self.name = name; self.lan = lan; self.tailscale = tailscale; self.port = port; self.token = token
    }
}

/// Tailscale hands out 100.64.0.0/10 (CGNAT space), so such an address isn't the home network.
func isTailscale(_ host: String) -> Bool {
    let p = host.split(separator: ".").compactMap { Int($0) }
    return p.count == 4 && p[0] == 100 && (64...127).contains(p[1])
}

enum Route: Equatable {
    case lan, tailscale
    var label: String { self == .lan ? "Home network" : "Tailscale" }
    var icon: String { self == .lan ? "wifi" : "network" }
}

/// What /api/ping answers.
struct Ping: Decodable {
    struct Addresses: Decodable { let lan: String?; let tailscale: String? }
    let name: String?
    let ready: Bool
    let clips: Int?
    let addresses: Addresses?
}

enum APIError: Error, Equatable { case unauthorized, unreachable, status(Int) }

/// "http://host:port", with IPv6 in brackets (and its %scope escaped).
func baseURL(host: String, port: Int) -> URL? {
    let h = host.contains(":") ? "[" + host.replacingOccurrences(of: "%", with: "%25") + "]" : host
    return URL(string: "http://\(h):\(port)")
}

/// Connection to the paired Mac: which address answers (home network first, Tailscale second),
/// and every request to it.
@MainActor @Observable
final class AppModel {
    enum Status { case connecting, starting, ready, unreachable }

    var pairing: Pairing? { didSet { Pairing.save(pairing) } }
    private(set) var host: String?   // the address in use; nil until one answered this launch
    private(set) var route: Route?
    private(set) var status: Status = .connecting
    var path: [Hit] = []             // clip pages pushed over the search
    let search = SearchModel()
    let discovery = Discovery()

    private var checkTask: Task<Void, Never>?
    private let monitor = NWPathMonitor()
    private var lastPath: String?

    init() {
        pairing = Pairing.load()
        search.app = self
        discovery.start()
        // A Wi-Fi change (left home, came back) may change which address works.
        monitor.pathUpdateHandler = { [weak self] p in
            let sig = "\(p.status)-\(p.availableInterfaces.map(\.name))"
            Task { @MainActor in
                guard let self else { return }
                if self.lastPath != nil && self.lastPath != sig { self.reconnect() }
                self.lastPath = sig
            }
        }
        monitor.start(queue: .main)
        if pairing != nil { reconnect() }
    }

    var base: URL? { host.flatMap { h in pairing.flatMap { baseURL(host: h, port: $0.port) } } }

    // MARK: Pairing

    func pair(_ p: Pairing) {
        pairing = p
        host = nil
        route = nil
        path = []
        search.reset()
        reconnect()
    }

    func forget() {
        checkTask?.cancel()
        pairing = nil
        host = nil
        route = nil
        path = []
        search.reset()
    }

    func open(_ url: URL) {
        if let p = Pairing(url: url) { pair(p) }
    }

    /// Pairs with a Mac found on the network using the 6-character code it shows. If the Mac
    /// can trade the code for a token (/api/pair), use that; otherwise the code is the token.
    func pair(found: Discovery.Found, code: String) async -> String? {
        guard let (h, port) = await discovery.resolve(found) else { return "Couldn't reach \(found.name)." }
        return await pair(host: h, port: port, code: code, name: found.name)
    }

    /// Pairs with a Mac at a typed address (away from home: its Tailscale 100.x address).
    /// "host" or "host:port"; the port defaults to Video Finder's 8767.
    func pair(address: String, code: String) async -> String? {
        var a = address.trimmingCharacters(in: .whitespaces)
        for prefix in ["http://", "https://"] where a.hasPrefix(prefix) { a.removeFirst(prefix.count) }
        a = a.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        var port = 8767
        if a.filter({ $0 == ":" }).count == 1, let i = a.lastIndex(of: ":"), let p = Int(a[a.index(after: i)...]) {
            port = p
            a = String(a[..<i])
        }
        guard !a.isEmpty else { return "Type the Mac's address." }
        return await pair(host: a, port: port, code: code, name: a)
    }

    private func pair(host h: String, port: Int, code: String, name: String) async -> String? {
        guard let b = baseURL(host: h, port: port) else { return "That address doesn't look right." }
        guard let problem = await trade(b, host: h, port: port, code: code, name: name) else { return nil }
        // The code failed: say whether the Mac answered at all (a wrong token gets 401).
        if case .failed = await Self.ping(b, token: "", timeout: 6) {
            return "Couldn't reach \(name). Away from home, Tailscale needs to be on."
        }
        return problem
    }

    private func trade(_ b: URL, host h: String, port: Int, code: String, name: String) async -> String? {
        let code = code.trimmingCharacters(in: .whitespaces)
        var tokens = [String]()
        var c = URLComponents(url: b.appendingPathComponent("api/pair"), resolvingAgainstBaseURL: false)!
        c.queryItems = [URLQueryItem(name: "code", value: code)]
        var req = URLRequest(url: c.url!)
        req.timeoutInterval = 5
        if let (data, resp) = try? await URLSession.shared.data(for: req),
           (resp as? HTTPURLResponse)?.statusCode == 200,
           let t = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["token"] as? String {
            tokens.append(t)
        }
        tokens += [code, code.uppercased(), code.lowercased()]
        for t in tokens {
            if case .ok(let ping) = await Self.ping(b, token: t, timeout: 5) {
                // A typed Tailscale address goes in tailscale; the Mac's ping fills in the rest.
                let ts = isTailscale(h) ? h : ping.addresses?.tailscale
                let lan = isTailscale(h) ? ping.addresses?.lan : h
                pair(Pairing(name: ping.name ?? name, lan: lan, tailscale: ts, port: port, token: t))
                return nil
            }
        }
        return "That code didn't work. Check the code on your Mac."
    }

    // MARK: Choosing the address

    enum PingResult { case ok(Ping), unauthorized, failed }

    static func ping(_ base: URL, token: String, timeout: TimeInterval) async -> PingResult {
        var req = URLRequest(url: base.appendingPathComponent("api/ping"))
        req.timeoutInterval = timeout
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        guard let (data, resp) = try? await URLSession.shared.data(for: req),
              let code = (resp as? HTTPURLResponse)?.statusCode else { return .failed }
        if code == 401 { return .unauthorized }
        if code == 503 { return .ok(Ping(name: nil, ready: false, clips: nil, addresses: nil)) }
        guard code == 200, let p = try? JSONDecoder().decode(Ping.self, from: data) else { return .failed }
        return .ok(p)
    }

    /// Re-checks which address answers: on launch, back in the foreground, network changes and
    /// failed requests. Keeps trying while the Mac is starting or out of reach.
    func reconnect() {
        guard pairing != nil else { return }
        checkTask?.cancel()
        checkTask = Task { await connectLoop() }
    }

    private func connectLoop() async {
        var delay = 2.0
        while !Task.isCancelled, let p = pairing {
            if host == nil { status = .connecting }
            // Home network first, with a short timeout (a Bonjour-found address counts as home).
            var tries: [(String, Int, Route, TimeInterval)] = []
            let lans = [p.lan.map { ($0, p.port) }, discovery.address(of: p.name)].compactMap { $0 }
            for (h, port) in lans where !tries.contains(where: { $0.0 == h && $0.1 == port }) {
                tries.append((h, port, isTailscale(h) ? .tailscale : .lan, 1.5))
            }
            if let t = p.tailscale { tries.append((t, p.port, .tailscale, 4)) }
            var answered = false, refused = false
            for (h, port, r, timeout) in tries {
                guard let b = baseURL(host: h, port: port) else { continue }
                switch await Self.ping(b, token: p.token, timeout: timeout) {
                case .unauthorized:
                    // Unpair only if no address takes the token (another Mac can share the name).
                    refused = true
                    continue
                case .failed:
                    continue
                case .ok(let ping):
                    guard !Task.isCancelled, pairing == p else { return }
                    answered = true
                    let wasReady = status == .ready && host == h
                    host = h
                    route = r
                    if let a = ping.addresses {  // the Mac's current addresses (DHCP, Tailscale changes)
                        var q = p
                        q.port = port
                        if let lan = a.lan { q.lan = lan }
                        if let ts = a.tailscale { q.tailscale = ts }
                        if let n = ping.name { q.name = n }
                        if q != p { pairing = q }
                    }
                    if ping.ready {
                        status = .ready
                        if !wasReady { search.connected() }
                        return
                    }
                    status = .starting
                }
                break
            }
            if !answered && refused {
                unauthorized()
                return
            }
            if !answered { status = .unreachable }
            try? await Task.sleep(for: .seconds(answered ? 3 : delay))
            delay = min(delay * 1.5, 15)
        }
    }

    /// Wrong or missing token: the Mac doesn't know this phone anymore. Back to the connect screen.
    func unauthorized() {
        checkTask?.cancel()
        pairing = nil
        host = nil
        route = nil
        path = []
        search.reset()
    }

    // MARK: Requests

    /// URL for something AVPlayer loads itself: the token goes in the query.
    func mediaURL(_ path: String, query: [URLQueryItem] = []) -> URL? {
        guard let base, let p = pairing,
              var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)
        else { return nil }
        c.queryItems = query + [URLQueryItem(name: "token", value: p.token)]
        return c.url
    }

    func request(_ path: String, query: [URLQueryItem] = []) -> URLRequest? {
        guard let base, let p = pairing else { return nil }
        // Paths from the engine (/thumb/...) come percent-encoded already; encode only if not.
        let url: URL?
        if path.hasPrefix("/") {
            let encoded = URL(string: path) != nil ? path
                : path.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? path
            url = URL(string: encoded, relativeTo: base)?.absoluteURL
        } else {
            url = base.appendingPathComponent(path)
        }
        guard let url, var c = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return nil }
        if !query.isEmpty { c.queryItems = query }
        guard let final = c.url else { return nil }
        var req = URLRequest(url: final)
        req.timeoutInterval = 20
        req.setValue("Bearer \(p.token)", forHTTPHeaderField: "Authorization")
        return req
    }

    /// POST JSON with the token; the caller reads the status (503 no_key, 502 Claude failed).
    func post(_ path: String, body: Data, timeout: TimeInterval) async throws -> (Data, Int) {
        guard var req = request(path) else { throw APIError.unreachable }
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.httpBody = body
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let data: Data, resp: URLResponse
        do {
            (data, resp) = try await URLSession.shared.data(for: req)
        } catch {
            if (error as? URLError)?.code != .cancelled && !Task.isCancelled { reconnect() }
            throw error
        }
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if code == 401 { unauthorized(); throw APIError.unauthorized }
        return (data, code)
    }

    /// GET with the token. 401 = unpaired, 503 = the engine is starting (waits and retries),
    /// no answer = re-check which address works.
    func get(_ path: String, query: [URLQueryItem] = [], headers: [String: String] = [:],
             allow: Set<Int> = [200]) async throws -> (Data, Int) {
        for _ in 0..<20 {
            guard var req = request(path, query: query) else { throw APIError.unreachable }
            for (k, v) in headers { req.setValue(v, forHTTPHeaderField: k) }
            let data: Data, resp: URLResponse
            do {
                (data, resp) = try await URLSession.shared.data(for: req)
            } catch {
                if (error as? URLError)?.code != .cancelled && !Task.isCancelled { reconnect() }
                throw error
            }
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            if code == 401 { unauthorized(); throw APIError.unauthorized }
            if code == 503 {
                try await Task.sleep(for: .seconds(2))
                continue
            }
            if allow.contains(code) { return (data, code) }
            throw APIError.status(code)
        }
        throw APIError.status(503)
    }
}
