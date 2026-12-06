import AVFoundation
import SwiftUI

@main
struct VideoFinderApp: App {
    @State private var app = AppModel()
    @Environment(\.scenePhase) private var phase

    init() {
        Share.cleanUp()  // downloads left over from a share that never finished
        BackupModel.register()  // the overnight backup (must be registered before launch ends)
        #if DEBUG
        if let d = UserDefaults.standard.string(forKey: "VFBackupDays").flatMap(Int.init) {
            UserDefaults.standard.set(d, forKey: "backupLimitDays")
        }
        #endif
        // A video player: sound plays even with the silent switch on (as in Photos), not muted
        // like a game's.
        try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .moviePlayback)
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(app)
                .preferredColorScheme(.light)
                .onOpenURL { app.open($0) }  // videofinder-phone://pair?... (the Mac's QR code)
                #if DEBUG
                .task { if let u = DebugLaunch.pair { app.open(u) } }
                #endif
                .onChange(of: phase) {
                    if phase == .active { app.reconnect() }  // may be on another network now
                    if phase == .background { BackupModel.schedule() }
                }
                // At home on the charger with the app open: back up now, with progress on the Backup page.
                .onChange(of: app.status == .ready && app.route == .lan) { _, home in
                    if home { BackupModel.shared.autoStart() }
                }
                .task {
                    BackupModel.shared.discovered = { [app] in
                        app.pairing.flatMap { app.discovery.address(of: $0.name) }
                    }
                    BackupModel.schedule()
                }
        }
    }
}

struct RootView: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        Group {
            if app.pairing == nil {
                ConnectView()
            } else if app.host == nil {
                StatusView()
            } else {
                SearchView()
            }
        }
        .background(Color.white)
        .animation(.easeInOut(duration: 0.3), value: app.pairing == nil)
        .animation(.easeInOut(duration: 0.3), value: app.host == nil)
    }
}

/// Paired, but no address has answered yet this launch.
struct StatusView: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        VStack(spacing: 14) {
            Spacer()
            if app.status == .unreachable {
                Image(systemName: "desktopcomputer.trianglebadge.exclamationmark")
                    .font(.system(size: 34, weight: .light)).foregroundStyle(.secondary)
                Text("Can't reach \(app.pairing?.name ?? "your Mac")")
                    .font(.system(size: 20, weight: .light))
                Text("Make sure Video Finder is open on the Mac and sharing with iPhone. Away from home, Tailscale needs to be on.")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
                    .multilineTextAlignment(.center).padding(.horizontal, 40)
                Button("Try Again") { app.reconnect() }
                    .buttonStyle(.bordered).tint(.black).padding(.top, 6)
            } else {
                ProgressView().controlSize(.regular)
                Text(app.status == .starting ? "Mac is starting…" : "Connecting to \(app.pairing?.name ?? "Mac")…")
                    .font(.system(size: 17, weight: .light)).foregroundStyle(.secondary)
            }
            Spacer()
            Button("Pair Another Mac") { app.forget() }
                .font(.system(size: 13)).foregroundStyle(.secondary)
                .padding(.bottom, 24)
        }
        .frame(maxWidth: .infinity)
    }
}
