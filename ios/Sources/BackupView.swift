import Photos
import SwiftUI

/// Backup: what's left, progress, "Back up now", and the way to Free Up Space.
struct BackupView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var freeUp = false
    private var backup: BackupModel { BackupModel.shared }

    var body: some View {
        @Bindable var backup = BackupModel.shared
        NavigationStack {
            ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                HStack(alignment: .firstTextBaseline) {
                    Text("Backup").font(.system(size: 30, weight: .light)).foregroundStyle(.black)
                    Spacer()
                    Button("Done") { dismiss() }.font(.system(size: 14, weight: .medium)).foregroundStyle(.black)
                }
                .buttonStyle(.plain)
                .padding(.top, 24).padding(.bottom, 6)
                Text("Every photo and video on this iPhone goes to \(app.pairing?.name ?? "your Mac"), "
                     + "into the library on the NAS: Photos › year › phone › month, with their original names.")
                    .font(.system(size: 13)).foregroundStyle(.secondary).padding(.bottom, 22)

                if !backup.authorized {
                    access
                } else {
                    if backup.limitDays > 0 {
                        HStack {
                            Text("For now, only the last \(backup.limitDays) days.").font(.system(size: 13))
                            Spacer()
                            Button("Back up everything") {
                                backup.limitDays = 0
                                Task { await backup.count() }
                            }
                            .font(.system(size: 13, weight: .medium)).foregroundStyle(.black).buttonStyle(.plain)
                        }
                        .padding(10).background(Color.black.opacity(0.045), in: RoundedRectangle(cornerRadius: 8))
                        .padding(.bottom, 16)
                        .disabled(backup.running)
                    }
                    status
                    if !backup.recent.isEmpty { recentGrid }
                    Toggle("Back up at home while charging", isOn: $backup.auto)
                        .font(.system(size: 14)).tint(.black.opacity(0.7)).padding(.top, 28)
                    Text("At night on the charger, or when you open the app at home on the charger. Never through Tailscale.")
                        .font(.system(size: 12)).foregroundStyle(.tertiary).padding(.top, 4)
                    Divider().padding(.vertical, 22)
                    Button { freeUp = true } label: {
                        HStack {
                            Image(systemName: "iphone.gen3.slash").font(.system(size: 15, weight: .light))
                            Text("Free Up Space").font(.system(size: 16))
                            Spacer()
                            Image(systemName: "chevron.right").font(.system(size: 13)).foregroundStyle(.tertiary)
                        }
                        .foregroundStyle(.black).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    Text("Remove from this iPhone what's safely on the NAS.")
                        .font(.system(size: 12)).foregroundStyle(.tertiary).padding(.top, 4)
                }
                Spacer(minLength: 20)
            }
            .padding(.horizontal, 20)
            }
            .background(Color.white)
            .toolbar(.hidden, for: .navigationBar)
            .navigationDestination(isPresented: $freeUp) { FreeUpView() }
        }
        .task { await backup.count() }
        // Back from Settings (Photos access changed there).
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in
            Task { await backup.count() }
        }
        #if DEBUG
        .task { if DebugLaunch.backup == "freeup" { freeUp = true } }
        #endif
    }

    private var access: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(backup.limited ? "Video Finder can see only some of your photos. Allow full access to back them all up."
                 : "Video Finder needs access to your photos to back them up.")
                .font(.system(size: 14))
            Button("Allow Access") {
                Task {
                    if backup.access == .notDetermined {
                        await backup.askAccess()
                        await backup.count()
                    } else if let url = URL(string: UIApplication.openSettingsURLString) {
                        await UIApplication.shared.open(url)
                    }
                }
            }
            .buttonStyle(.bordered).tint(.black)
        }
    }

    @ViewBuilder private var status: some View {
        VStack(alignment: .leading, spacing: 8) {
            if backup.running {
                Text(runningTitle).font(.system(size: 20, weight: .light))
                if let c = backup.current {
                    Text(c).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                    ProgressView(value: backup.phase == .sending ? backup.fileProgress : 0).tint(.black.opacity(0.6))
                }
                Text(counts).font(.system(size: 12)).foregroundStyle(.tertiary)
                Button("Stop") { backup.stop() }.buttonStyle(.bordered).tint(.black).padding(.top, 8)
            } else {
                Text(idleTitle).font(.system(size: 20, weight: .light))
                if case .failed(let why) = backup.phase {
                    Text(why).font(.system(size: 13)).foregroundStyle(.red.opacity(0.75))
                }
                if backup.sent + backup.found > 0 { Text(counts).font(.system(size: 12)).foregroundStyle(.tertiary) }
                Text(last).font(.system(size: 12)).foregroundStyle(.tertiary)
                Button("Back Up Now") { backup.start() }
                    .buttonStyle(.borderedProminent).tint(.black).padding(.top, 8)
                    .disabled(app.route == .tailscale)
                if app.route == .tailscale {
                    Text("Away from home: backups wait until the phone is on the home network.")
                        .font(.system(size: 12)).foregroundStyle(.tertiary)
                }
            }
        }
    }

    private var runningTitle: String {
        switch backup.phase {
        case .looking: return "Looking through your photos…"
        case .checking: return "Checking what the NAS has…"
        default: return backup.left.map { "Backing up · \($0) left" } ?? "Backing up…"
        }
    }

    private var idleTitle: String {
        guard let left = backup.left else { return "Counting…" }
        return left == 0 ? "Everything is backed up" : "\(left) file\(left == 1 ? "" : "s") to back up"
    }

    private var counts: String {
        "\(backup.sent) sent · \(backup.found) already on the NAS"
    }

    private var last: String {
        guard let d = backup.lastBackup else { return "Not backed up yet" }
        return "Last complete backup " + d.formatted(.relative(presentation: .named))
    }
}

/// Free Up Space: only assets every file of which the Mac confirms is on the NAS (size and
/// SHA-256 checked when it was written or found), asked again right now. Deleting goes through
/// iOS's own confirmation, and items stay 30 days in Recently Deleted.
extension BackupView {
    /// The last photos and videos sent to the Mac, newest first (up to 50).
    var recentGrid: some View {
        let ids = BackupModel.shared.recent
        let found = PHAsset.fetchAssets(withLocalIdentifiers: ids, options: nil)
        var byID: [String: PHAsset] = [:]
        found.enumerateObjects { a, _, _ in byID[a.localIdentifier] = a }
        let assets = ids.compactMap { byID[$0] }  // ones deleted from the phone since are left out
        return VStack(alignment: .leading, spacing: 8) {
            Text("Last backed up").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                .textCase(.uppercase)
            LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 2), count: 5), spacing: 2) {
                ForEach(assets, id: \.localIdentifier) { a in
                    Thumb(asset: a)
                        .aspectRatio(1, contentMode: .fill)
                        .clipped()
                }
            }
        }
        .padding(.top, 24)
    }
}

struct FreeUpView: View {
    @Environment(\.dismiss) private var dismiss
    @AppStorage("freeUpDays") private var days = 90
    @AppStorage("freeUpKeepFavorites") private var keepFavorites = true
    @AppStorage("freeUpKind") private var kind = 0   // 0 all, 1 photos, 2 videos
    @State private var assets: [PHAsset] = []
    @State private var bytes: Int64 = 0
    @State private var checked = 0
    @State private var loading = false
    @State private var problem: String?
    @State private var deleted: Int?

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 2), count: 4)

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Button { dismiss() } label: { Image(systemName: "chevron.left").font(.system(size: 17)) }
                    .foregroundStyle(.secondary).buttonStyle(.plain)
                Text("Free Up Space").font(.system(size: 26, weight: .light)).foregroundStyle(.black)
            }
            .padding(.top, 20).padding(.bottom, 14)

            VStack(alignment: .leading, spacing: 10) {
                Picker("Older than", selection: $days) {
                    Text("30 days").tag(30); Text("90 days").tag(90); Text("1 year").tag(365); Text("Any age").tag(0)
                }
                .pickerStyle(.segmented)
                Picker("What", selection: $kind) {
                    Text("Photos & videos").tag(0); Text("Photos").tag(1); Text("Videos").tag(2)
                }
                .pickerStyle(.segmented)
                Toggle("Keep favourites", isOn: $keepFavorites).font(.system(size: 14)).tint(.black.opacity(0.7))
            }

            Group {
                if loading {
                    HStack { ProgressView(); Text("Asking the Mac what's safely on the NAS… \(checked)").font(.system(size: 13)).foregroundStyle(.secondary) }
                } else if let problem {
                    Text(problem).font(.system(size: 13)).foregroundStyle(.red.opacity(0.75))
                } else {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(assets.isEmpty ? "Nothing to remove with these settings"
                             : "\(assets.count) item\(assets.count == 1 ? "" : "s") · \(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))")
                            .font(.system(size: 18, weight: .light))
                        if let deleted { Text("Removed \(deleted). They stay in Recently Deleted for 30 days.").font(.system(size: 12)).foregroundStyle(.tertiary) }
                        Text("Only items whose every file (original, edit, Live Photo video) is on the NAS, checked by size and fingerprint.")
                            .font(.system(size: 12)).foregroundStyle(.tertiary)
                    }
                }
            }
            .padding(.vertical, 16)

            ScrollView {
                LazyVGrid(columns: columns, spacing: 2) {
                    ForEach(assets.prefix(400), id: \.localIdentifier) { a in
                        Thumb(asset: a).aspectRatio(1, contentMode: .fill).clipped()
                    }
                }
            }
            if !assets.isEmpty && !loading {
                Button(role: .destructive) { Task { await delete() } } label: {
                    Text("Remove \(assets.count) from iPhone").frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent).tint(.red.opacity(0.85)).controlSize(.large)
                .padding(.vertical, 12)
            }
        }
        .padding(.horizontal, 20)
        .background(Color.white)
        .toolbar(.hidden, for: .navigationBar)
        .task(id: "\(days)-\(keepFavorites)-\(kind)") { await load() }
    }

    private func load() async {
        loading = true
        problem = nil
        checked = 0
        defer { loading = false }
        guard let client = await BackupClient.home() else {
            assets = []
            problem = "Only at home: the Mac has to confirm what's on the NAS."
            return
        }
        var parts: [NSPredicate] = []
        if days > 0 { parts.append(NSPredicate(format: "creationDate < %@", Date(timeIntervalSinceNow: -Double(days) * 86400) as NSDate)) }
        if keepFavorites { parts.append(NSPredicate(format: "favorite == NO")) }
        if kind == 1 { parts.append(NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)) }
        if kind == 2 { parts.append(NSPredicate(format: "mediaType == %d", PHAssetMediaType.video.rawValue)) }
        let pred = parts.isEmpty ? nil : NSCompoundPredicate(andPredicateWithSubpredicates: parts)
        let list = await Task.detached { () -> [(PHAsset, [BackupFile])] in
            var out: [(PHAsset, [BackupFile])] = []
            BackupFile.allAssets(pred).enumerateObjects { a, _, _ in out.append((a, BackupFile.files(of: a))) }
            return out
        }.value
        var ok: [PHAsset] = [], total: Int64 = 0
        do {
            var i = 0
            while i < list.count {
                try Task.checkCancellation()
                var group: [(PHAsset, [BackupFile])] = [], n = 0
                while i < list.count && n < 500 { group.append(list[i]); n += list[i].1.count; i += 1 }
                let files = group.flatMap(\.1)
                // An unknown size can't be confirmed: such an asset stays.
                let known = files.filter { $0.size > 0 }
                let answers = try await client.check(known, verify: true)
                var confirmed = Set<String>()
                for (f, a) in zip(known, answers) where a["state"] as? String == "have" && a["confirmed"] as? Bool == true {
                    confirmed.insert(f.key)
                }
                for (a, fs) in group where !fs.isEmpty && fs.allSatisfy({ confirmed.contains($0.key) }) {
                    ok.append(a)
                    total += fs.reduce(0) { $0 + $1.size }
                }
                checked = i
            }
            assets = ok
            bytes = total
        } catch is CancellationError {
        } catch {
            assets = []
            problem = error.localizedDescription
        }
    }

    private func delete() async {
        let list = assets
        do {
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetChangeRequest.deleteAssets(list as NSArray)
            }
            deleted = list.count
        } catch {
            // Cancel in iOS's own dialog lands here too.
            if (error as NSError).code != 3072 { problem = error.localizedDescription }
        }
        await load()
    }
}

private struct Thumb: View {
    let asset: PHAsset
    @State private var image: UIImage?

    var body: some View {
        Color.black.opacity(0.05)
            .overlay { if let image { Image(uiImage: image).resizable().scaledToFill() } }
            .overlay(alignment: .bottomTrailing) {
                if asset.mediaType == .video {
                    Image(systemName: "video.fill").font(.system(size: 9)).foregroundStyle(.white).padding(4).shadow(radius: 2)
                }
            }
            .task {
                let o = PHImageRequestOptions()
                o.deliveryMode = .opportunistic
                o.isNetworkAccessAllowed = false
                PHImageManager.default().requestImage(for: asset, targetSize: CGSize(width: 200, height: 200),
                                                      contentMode: .aspectFill, options: o) { img, _ in image = img }
            }
    }
}
