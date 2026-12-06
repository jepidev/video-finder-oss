import AppKit
import SwiftUI

@main
struct VideoFinderApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject private var engine = AppDelegate.engine
    @StateObject private var analyzer = AppDelegate.analyzer
    @StateObject private var phone = AppDelegate.phone
    @AppStorage(ThumbSize.key) private var thumbSize = ThumbSize.default

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(engine)
                .modifier(OpensDuplicates())
                .task { await engine.start() }
                .onOpenURL { url in
                    // videofinder://analyze and ://pause run the Analyze button from outside (ssh, Claude).
                    // Not on another Mac's library (Settings → Library): that Mac analyzes it.
                    if url.host == "analyze" { if !engine.isRemote { analyzer.start() }; return }
                    if url.host == "pause" { analyzer.pause(); return }
                    if url.host == "duplicates" { NotificationCenter.default.post(name: .openDuplicates, object: nil); return }
                    Task { await engine.open(url) }                         // videofinder:// links
                }
                .handlesExternalEvents(preferring: ["*"], allowing: ["*"])  // into this window, not a new one
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1200, height: 800)
        .commands {
            FindDuplicatesCommand()
            HiddenPhotosCommand(engine: engine)
            CommandGroup(after: .toolbar) {
                Button("Bigger Thumbnails") { thumbSize = ThumbSize.clamp(thumbSize * 1.2) }
                    .keyboardShortcut("+", modifiers: .command)
                Button("Smaller Thumbnails") { thumbSize = ThumbSize.clamp(thumbSize / 1.2) }
                    .keyboardShortcut("-", modifiers: .command)
                // Analyzing and iPhone sharing belong to the Mac that has the library: not shown
                // while this one uses another Mac's (Settings → Library).
                if !engine.isRemote {
                    Divider()
                    // Analyzing in the background: pause it from here when the Mac's power is needed.
                    Button(analyzer.running ? (analyzer.pausing ? "Pausing…" : "Pause Analyzing") : "Start Analyzing") {
                        analyzer.running ? analyzer.pause() : analyzer.start()
                    }
                    .keyboardShortcut("p", modifiers: [.command, .option])
                    .disabled(analyzer.pausing)
                    Toggle("Share with iPhone", isOn: $phone.on)
                }
            }
        }

        Window("Duplicates", id: "duplicates") {
            DuplicatesView().environmentObject(engine)
        }
        .defaultSize(width: 1000, height: 720)

        Settings {
            SettingsView(analyzer: analyzer, phone: phone)
                .environmentObject(engine)
        }
    }
}

/// File → Find Duplicates…
struct FindDuplicatesCommand: Commands {
    @Environment(\.openWindow) private var openWindow

    var body: some Commands {
        CommandGroup(after: .newItem) {
            Button("Find Duplicates…") { openWindow(id: "duplicates") }
                .keyboardShortcut("d", modifiers: [.command, .shift])
        }
    }
}

/// File → Show Only Hidden Photos: the Photos grid with only what the hide rules keep out
/// (right-click → Show Again there); again to go back to everything.
struct HiddenPhotosCommand: Commands {
    @ObservedObject var engine: Engine
    @AppStorage("photoFilter") private var filterRaw = PhotoFilter.all.rawValue

    var body: some Commands {
        CommandGroup(after: .newItem) {
            Button(engine.showPhotos && filterRaw == PhotoFilter.hidden.rawValue ? "Show All Photos" : "Show Only Hidden Photos") {
                if engine.showPhotos && filterRaw == PhotoFilter.hidden.rawValue {
                    filterRaw = PhotoFilter.all.rawValue
                } else {
                    filterRaw = PhotoFilter.hidden.rawValue
                    engine.selected = nil
                    withAnimation(.easeInOut(duration: 0.25)) { engine.showPhotos = true }
                }
            }
            .keyboardShortcut("h", modifiers: [.command, .shift])
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    @MainActor static let engine = Engine()
    @MainActor static let analyzer = Analyzer(engine: engine)
    @MainActor static let phone = PhoneShare(engine: engine)

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate()
        MainActor.assumeIsolated {
            Self.analyzer.startClock()
            Self.phone.startIfOn()
        }
    }

    /// Closing the window quits, unless the nightly schedule needs the app around (it stays in
    /// the Dock; click it to get the window back).
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        MainActor.assumeIsolated { (Self.engine.isRemote || !Self.analyzer.scheduleOn) && !Self.analyzer.running }
    }

    /// Quitting while analyzing = Pause: let the job save and unlock before the app goes away.
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        let analyzer = MainActor.assumeIsolated { Self.analyzer }
        guard MainActor.assumeIsolated({ analyzer.running }) else { return .terminateNow }
        Task { @MainActor in
            await analyzer.pauseAndWait()
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { Self.engine.stop() }
    }
}
