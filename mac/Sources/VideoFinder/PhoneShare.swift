import AppKit
import CoreImage
import CoreImage.CIFilterBuiltins
import Network
import SwiftUI

/// "Share with iPhone": runs the PhoneServer while it's on (remembered across launches) and
/// holds what the settings page shows to pair a phone.
@MainActor
final class PhoneShare: ObservableObject {
    static let onKey = "phoneShareOn"
    static let tokenKey = "phoneToken"

    @Published var on: Bool {
        didSet {
            guard on != oldValue else { return }
            UserDefaults.standard.set(on, forKey: Self.onKey)
            on ? start() : stop()
        }
    }
    @Published private(set) var token: String
    @Published private(set) var state: PhoneServer.State = .stopped
    @Published private(set) var addresses = PhoneServer.Addresses()
    let name = PhoneServer.macName()
    /// Where the phone's photos and videos are backed up (YYYY/phone/MM below it).
    let backupRoot = PhoneBackup.defaultRoot()

    private let engineBase: URL
    private let lutFolder: URL
    private var server: PhoneServer?
    private let monitor = NWPathMonitor()

    init(engine: Engine) {
        engineBase = engine.base
        lutFolder = engine.root.appendingPathComponent("luts")
        on = UserDefaults.standard.bool(forKey: Self.onKey)
        if let t = UserDefaults.standard.string(forKey: Self.tokenKey), t.count == 6 {
            token = t
        } else {
            token = PhoneServer.newToken()
            UserDefaults.standard.set(token, forKey: Self.tokenKey)
        }
        // Wi-Fi changes, Tailscale coming up: the addresses on the page and in the QR code follow.
        monitor.pathUpdateHandler = { [weak self] _ in
            Task { @MainActor in self?.refreshAddresses() }
        }
        monitor.start(queue: .global(qos: .utility))
        refreshAddresses()
    }

    /// At launch, when it was left on.
    /// Not while this Mac uses another Mac's library (Settings → Library): the phone pairs with that one.
    func startIfOn() { if on && !LibraryPlace.forcedRemote { start() } }

    func refreshAddresses() {
        let a = PhoneServer.addresses()
        if a != addresses { addresses = a }
    }

    /// Phones paired with the old code have to scan again.
    func newCode() {
        token = PhoneServer.newToken()
        UserDefaults.standard.set(token, forKey: Self.tokenKey)
        server?.token = token
    }

    var port: UInt16? { if case .ready(let p) = state { p } else { nil } }

    var status: String {
        switch state {
        case .stopped: "Off"
        case .starting: "Starting…"
        case .ready: "Ready"
        case .failed(let e): "Couldn't start: \(e)"
        }
    }

    /// What the phone scans: videofinder-phone://pair?host=&port=&token=&name=[&tailscale=]
    var pairURL: String? {
        guard let port, let host = addresses.lan ?? addresses.tailscale else { return nil }
        var safe = CharacterSet.alphanumerics
        safe.insert(charactersIn: "-._~")
        var s = "videofinder-phone://pair?host=\(host)&port=\(port)&token=\(token)"
            + "&name=\(name.addingPercentEncoding(withAllowedCharacters: safe) ?? "Mac")"
        if let ts = addresses.tailscale { s += "&tailscale=\(ts)" }
        return s
    }

    var qrImage: NSImage? {
        guard let pairURL else { return nil }
        let f = CIFilter.qrCodeGenerator()
        f.message = Data(pairURL.utf8)
        f.correctionLevel = "M"
        guard let out = f.outputImage?.transformed(by: CGAffineTransform(scaleX: 8, y: 8)),
              let cg = CIContext().createCGImage(out, from: out.extent) else { return nil }
        return NSImage(cgImage: cg, size: NSSize(width: out.extent.width / 2, height: out.extent.height / 2))
    }

    private func start() {
        guard server == nil else { return }
        let s = PhoneServer(name: name, token: token, engineBase: engineBase, lutFolder: lutFolder)
        s.onState = { [weak self] st in Task { @MainActor in self?.state = st } }
        s.backup = PhoneBackup(root: backupRoot)
        server = s
        s.start()
        refreshAddresses()
    }

    private func stop() {
        server?.stop()
        server = nil
        state = .stopped
    }
}

/// The settings section: on/off, the addresses, the code and the QR code to scan.
struct PhoneShareSection: View {
    @ObservedObject var phone: PhoneShare

    var body: some View {
        Section("iPhone") {
            Toggle("Share with iPhone", isOn: $phone.on)
            if phone.on {
                LabeledContent("Status", value: phone.status).font(.system(size: 12))
                LabeledContent("Mac", value: phone.name).font(.system(size: 12))
                LabeledContent("Home network", value: address(phone.addresses.lan)).font(.system(size: 12))
                LabeledContent("Tailscale", value: address(phone.addresses.tailscale)).font(.system(size: 12))
                LabeledContent("Photo backup", value: phone.backupRoot.path + "/YYYY/phone/MM").font(.system(size: 12))
                LabeledContent("Pairing code") {
                    HStack {
                        Text(phone.token).font(.system(size: 15, weight: .semibold, design: .monospaced)).textSelection(.enabled)
                        Button("New code") { phone.newCode() }
                            .help("Phones paired with the current code will need to scan again")
                    }
                }
                if let img = phone.qrImage {
                    HStack {
                        Spacer()
                        Image(nsImage: img).interpolation(.none).resizable().frame(width: 180, height: 180)
                        Spacer()
                    }
                }
                Text("Scan this with Video Finder on the iPhone. It looks for the Mac on the home network first, "
                     + "then through Tailscale. The app has to stay open for the phone to reach it.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            } else {
                Text("Search and watch your footage from the iPhone. Video streams from this Mac.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .onAppear { phone.refreshAddresses() }
    }

    private func address(_ ip: String?) -> String {
        guard let ip else { return "Not connected" }
        return phone.port.map { "\(ip):\($0)" } ?? ip
    }
}
