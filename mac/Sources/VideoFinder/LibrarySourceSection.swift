import AppKit
import SwiftUI

/// Settings → Library: this Mac's own library, or another Mac's (say, a desktop Mac that holds the library) through its
/// phone server, as the iPhone does. Pairing uses the code that Mac shows in Settings → iPhone.
struct LibrarySourceSection: View {
    @EnvironmentObject var engine: Engine
    @StateObject private var browser = MacBrowser()
    @State private var place = LibraryPlace.current
    @State private var saved = RemoteMac.saved
    @State private var picked: String?   // a found Mac's name
    @State private var address = ""
    @State private var code = ""
    @State private var pairing = false
    @State private var problem: String?

    var body: some View {
        Section("Library") {
            Picker("Use the library of", selection: $place) {
                Text("This Mac").tag(LibraryPlace.local)
                Text(saved?.name ?? "Another Mac").tag(LibraryPlace.remote).disabled(saved == nil)
                Text("Automatic").tag(LibraryPlace.auto).disabled(saved == nil)
            }
            .onChange(of: place) { LibraryPlace.current = place }
            Text(explanation).font(.system(size: 11)).foregroundStyle(.secondary)

            if let saved {
                LabeledContent("Paired with") {
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(saved.name)
                        Text([saved.lan, saved.tailscale.map { "Tailscale \($0)" }].compactMap { $0 }.joined(separator: " · "))
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                }
                Button("Forget \(saved.name)") {
                    RemoteMac.saved = nil
                    self.saved = nil
                    place = .local
                }
            } else {
                if !browser.found.isEmpty {
                    Picker("Mac on this network", selection: $picked) {
                        Text("Choose…").tag(String?.none)
                        ForEach(browser.found) { f in Text(f.name).tag(Optional(f.name)) }
                    }
                }
                TextField("Or its address", text: $address, prompt: Text("100.x.y.z (Tailscale) or 192.168…"))
                TextField("Code", text: $code, prompt: Text("6 characters, in its Settings → iPhone"))
                HStack {
                    if let problem { Text(problem).font(.system(size: 11)).foregroundStyle(.red) }
                    Spacer()
                    if pairing { ProgressView().controlSize(.small) }
                    Button("Pair") { Task { await pair() } }
                        .disabled(pairing || code.count < 4 || (picked == nil && address.trimmingCharacters(in: .whitespaces).isEmpty))
                }
            }

            if needsRestart {
                HStack {
                    Text("Applies when Video Finder starts again.").font(.system(size: 11)).foregroundStyle(.secondary)
                    Spacer()
                    Button("Restart Now") { Self.relaunch() }
                }
            }
        }
        .onAppear { browser.start() }
        .onDisappear { browser.stop() }
    }

    private var explanation: String {
        let other = saved?.name ?? "the other Mac"
        switch place {
        case .local:
            return "Search, play and analyze the library on this Mac's own NAS connection."
        case .remote:
            return "Use \(other)'s library over the network, like the iPhone app: videos play as small streams it makes, "
                + "so it works away from home (with Tailscale). \(other) has to be on, with Share with iPhone on."
        case .auto:
            return "\(other)'s library when the NAS isn't connected to this Mac (away from home), this Mac's own otherwise. "
                + "Checked when Video Finder starts."
        }
    }

    /// What the next start would do differs from what this one does.
    private var needsRestart: Bool {
        let wouldBeRemote = saved != nil && (place == .remote || (place == .auto && !LibraryPlace.libraryMounted()))
        return wouldBeRemote != engine.isRemote
    }

    private func pair() async {
        problem = nil
        pairing = true
        defer { pairing = false }
        var host: String, port: Int, name: String
        if let picked, let f = browser.found.first(where: { $0.name == picked }) {
            guard let (h, p) = await browser.resolve(f) else { problem = "Couldn't reach \(picked)."; return }
            (host, port, name) = (h, p, picked)
        } else if let (h, p) = RemoteLink.parse(address: address) {
            (host, port, name) = (h, p, h)
        } else {
            problem = "Choose a Mac or type its address."
            return
        }
        switch await RemoteLink.pair(host: host, port: port, code: code, name: name) {
        case .success(let m):
            RemoteMac.saved = m
            saved = m
            code = ""
            if place == .local { place = .auto }
        case .failure(let e):
            problem = e.text
        }
    }

    /// Quit and open again (a small shell waits for this copy to be gone, so the new one doesn't
    /// find the old engine still answering).
    static func relaunch() {
        let app = Bundle.main.bundleURL.path
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", "while kill -0 \(ProcessInfo.processInfo.processIdentifier) 2>/dev/null; do sleep 0.3; done; sleep 1; open \"$0\"", app]
        try? p.run()
        NSApp.terminate(nil)
    }
}
