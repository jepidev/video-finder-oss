import Foundation
import Network
import Observation

/// Macs sharing Video Finder on this network (Bonjour _videofinder._tcp, TXT name=<Mac name>).
@MainActor @Observable
final class Discovery {
    struct Found: Identifiable, Hashable {
        let name: String
        let endpoint: NWEndpoint
        var id: String { "\(endpoint)" }
    }

    private(set) var found: [Found] = []
    /// Addresses resolved so far, by Mac name: a Bonjour-found address counts as the home network.
    private var resolved: [String: (String, Int)] = [:]
    private var browser: NWBrowser?

    func start() {
        guard browser == nil else { return }
        let b = NWBrowser(for: .bonjourWithTXTRecord(type: "_videofinder._tcp", domain: nil), using: .tcp)
        b.browseResultsChangedHandler = { [weak self] results, _ in
            let list = results.map { r -> Found in
                var name: String?
                if case .bonjour(let txt) = r.metadata { name = txt["name"] }
                if name == nil, case .service(let n, _, _, _) = r.endpoint { name = n }
                return Found(name: name ?? "Mac", endpoint: r.endpoint)
            }
            Task { @MainActor in
                guard let self else { return }
                self.found = list.sorted { $0.name < $1.name }
                for f in list { _ = await self.resolve(f) }  // ready for reconnecting
            }
        }
        b.stateUpdateHandler = { state in
            if case .failed = state { b.cancel() }
        }
        b.start(queue: .main)
        browser = b
    }

    func address(of name: String) -> (String, Int)? { resolved[name] }

    /// The service's IPv4 address and port, by connecting to it once.
    func resolve(_ f: Found) async -> (String, Int)? {
        let params = NWParameters.tcp
        if let ip = params.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options {
            ip.version = .v4  // a plain address that works in a URL
        }
        let conn = NWConnection(to: f.endpoint, using: params)
        let result: (String, Int)? = await withCheckedContinuation { cont in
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
        if let result { resolved[f.name] = result }
        return result
    }
}
