import AppKit
import AVKit
import SwiftUI

/// One file of a duplicate group (vf/dupes.py).
struct DupeCopy: Decodable, Hashable {
    let path: String
    let folder: String
    let name: String
    let size: Int
    let duration: Double
    let date: String?
    let camera: String?
    let thumb: String
    let width: Int?
    let height: Int?
    let codec: String?
    let bitrate: Int?
    let inYear: Bool?
    let `where`: String?   // the folder from the library down: "2012/2012-01-01"
    var shownFolder: String { `where` ?? folder }
    var url: URL { URL(fileURLWithPath: path) }
}

struct DupeGroup: Decodable, Identifiable, Hashable {
    let id: String
    let identical: Bool
    let recoloured: Bool?
    let best: String?
    let copies: [DupeCopy]
    let sure: Bool?
    let keep: String?   // the copy to keep: in a year folder, or the best (see vf/dupes.suggest)
}

private struct DupesResponse: Decodable {
    struct Scan: Decodable { let state: String; let message: String? }
    let groups: [DupeGroup]
    let updated: Double?
    let scan: Scan
}

struct BinItem: Decodable, Identifiable, Hashable {
    let id: String
    let original: String
    let size: Int
    let binned: Double
    let daysLeft: Int
}

private struct BinResponse: Decodable { let items: [BinItem]; let days: Int }
private struct BinnedResponse: Decodable { let binned: [BinItem] }

/// File → Find Duplicates…: the same video saved twice, one group at a time. Pick the copy to
/// keep; the others go to the Bin (on the NAS, really deleted after 30 days), or say it isn't a
/// duplicate. Nothing is deleted without you choosing.
struct DuplicatesView: View {
    @EnvironmentObject var engine: Engine
    @State private var all: [DupeGroup] = []
    @State private var index = 0
    @State private var tab = "sure"
    @State private var confirmAll = false
    @AppStorage("dupesPrefer") private var prefer = "year"
    @State private var keep: String?
    @State private var picks: [String: String] = [:]  // Sure list: group id -> the copy kept
    @State private var comparing: DupeGroup?
    @State private var loaded = false
    @State private var scan = "idle"
    @State private var scanMessage: String?
    @State private var updated: Date?
    @State private var note: String?
    @State private var lastBinned: [BinItem] = []
    @State private var error: String?
    @State private var showBin = false
    @State private var working = false

    /// The tab's groups: sure duplicates (same bytes or same pixels) or ones to check.
    private var groups: [DupeGroup] { all.filter { ($0.sure ?? false) == (tab == "sure") } }
    private var group: DupeGroup? { groups.indices.contains(index) ? groups[index] : nil }
    private var sureCount: Int { all.filter { $0.sure ?? false }.count }

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            if tab == "sure" && !groups.isEmpty {
                sureList
                Divider()
                sureBar
            } else if let group {
                ScrollView { groupView(group).padding(28) }
                Divider()
                actions(group)
            } else {
                empty
            }
        }
        .frame(minWidth: 760, minHeight: 560)
        .background(Color(nsColor: .windowBackgroundColor))
        .task { await load() }
        .task {  // follow a scan while it runs; otherwise stay current (files moved or deleted elsewhere)
            var tick = 0
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(3))
                tick += 1
                if !working && (scan == "running" || tick % 4 == 0) { await load(keepPlace: true) }
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification)) { _ in
            if !working { Task { await load(keepPlace: true) } }  // back to this window: show what's there now
        }
        .sheet(isPresented: $showBin) { BinView().environmentObject(engine) }
        .sheet(item: $comparing) { g in CompareView(group: g).environmentObject(engine) }
        .onChange(of: tab) { index = 0; keep = group?.keep ?? group?.best; note = nil }
        .onChange(of: prefer) { Task { await load(keepPlace: true, resetKeep: true) } }
        .confirmationDialog("Move \(extraCopies) extra copies to the Bin?", isPresented: $confirmAll) {
            Button("Move \(extraCopies) to Bin") { Task { await keepAll() } }
        } message: {
            Text("Each of the \(groups.count) groups keeps the copy selected in the list. The others wait 30 days in the Bin; you can put them back until then.")
        }
    }

    // MARK: parts

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("Duplicates").font(.system(size: 30, weight: .light))
            Picker("", selection: $tab) {
                Text("Sure (\(sureCount))").tag("sure")
                Text("To Check (\(all.count - sureCount))").tag("check")
            }
            .pickerStyle(.segmented).fixedSize()
            .help("Sure: the same bytes or the same pixels. To Check: re-encoded, recoloured or cropped copies")
            Picker("Keep", selection: $prefer) {
                Text("Copy in a year folder").tag("year")
                Text("Best quality copy").tag("quality")
            }
            .fixedSize()
            .help("Which copy is selected first: the one filed in a year folder (2025/…) rather than iCloud, Google Photos or a phone backup, or simply the best quality one")
            if !groups.isEmpty && tab == "check" {
                Text("\(index + 1) of \(groups.count)").font(.system(size: 13)).foregroundStyle(.secondary)
                    .monospacedDigit()
            }
            Spacer()
            if scan == "running" {
                ProgressView().controlSize(.small)
                Text(scanMessage ?? "Looking for duplicates…").font(.system(size: 12)).foregroundStyle(.secondary)
                    .lineLimit(1)
            } else {
                if let updated {
                    Text("Checked \(updated.formatted(.relative(presentation: .named)))")
                        .font(.system(size: 12)).foregroundStyle(.tertiary)
                }
                Button("Look Again") { Task { await startScan() } }
                    .help("Compare the whole library again (only new clips are re-read)")
            }
            Button("Bin") { showBin = true }
                .help("Videos you deleted here wait 30 days in the Bin before they're really deleted")
        }
        .padding(.horizontal, 28).padding(.vertical, 16)
    }

    /// Sure duplicates, all on one page: each group a row with the copy to keep already picked.
    private var sureList: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0) {
                ForEach(groups) { g in
                    sureRow(g)
                    Divider()
                }
            }
            .padding(.horizontal, 28)
        }
    }

    private func sureRow(_ g: DupeGroup) -> some View {
        HStack(alignment: .top, spacing: 14) {
            AsyncImage(url: URL(string: g.copies[0].thumb, relativeTo: engine.base).map { Net.media($0.absoluteURL) }) { img in
                img.resizable().aspectRatio(contentMode: .fit)
            } placeholder: { Color.gray.opacity(0.15) }
            .frame(width: 112, height: 63)
            .background(Color.black.opacity(0.85))
            .clipShape(RoundedRectangle(cornerRadius: 4))
            .overlay(Image(systemName: "play.fill").foregroundStyle(.white.opacity(0.85)))
            .onTapGesture { comparing = g }
            .help("Play the copies side by side")
            VStack(alignment: .leading, spacing: 5) {
                ForEach(g.copies, id: \.path) { c in copyLine(g, c) }
            }
            VStack(alignment: .trailing, spacing: 6) {
                Button("Compare") { comparing = g }.controlSize(.small)
                    .help("Play the copies side by side")
                Button("Not a Duplicate") { Task { await notDuplicate(g) } }
                    .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 10)
    }

    private func copyLine(_ g: DupeGroup, _ c: DupeCopy) -> some View {
        let kept = (picks[g.id] ?? g.keep) == c.path
        return HStack(spacing: 8) {
            Image(systemName: kept ? "largecircle.fill.circle" : "circle")
                .foregroundStyle(kept ? Color.accentColor : .secondary)
            Text(c.name).font(.system(size: 13, weight: kept ? .semibold : .regular))
                .foregroundStyle(kept ? .primary : .secondary)
            Text(c.shownFolder).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                .lineLimit(1).truncationMode(.head)
                .help(c.folder)
            Spacer(minLength: 8)
            if c.inYear == true {
                Text("Year folder").font(.system(size: 10, weight: .semibold))
                    .padding(.horizontal, 5).padding(.vertical, 1)
                    .background(Color.blue.opacity(0.15), in: Capsule())
            }
            Text(kept ? "Keep" : "→ Bin").font(.system(size: 11, weight: .medium))
                .foregroundStyle(kept ? Color.accentColor : .secondary).frame(width: 40, alignment: .leading)
            Text(shortDetails(c)).font(.system(size: 11)).foregroundStyle(.secondary).monospacedDigit()
                .frame(width: 150, alignment: .trailing)
            if !engine.isRemote {  // another Mac's library: its files aren't on this Mac
                Button { NSWorkspace.shared.open(c.url) } label: { Image(systemName: "play.circle") }
                    .buttonStyle(.plain).foregroundStyle(.secondary).help("Play this copy (QuickTime)")
                Button { NSWorkspace.shared.activateFileViewerSelecting([c.url]) } label: {
                    Image(systemName: "folder")
                }
                .buttonStyle(.plain).foregroundStyle(.secondary).help("Show in Finder")
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { picks[g.id] = c.path }
    }

    private func shortDetails(_ c: DupeCopy) -> String {
        var parts = [ByteCountFormatter.string(fromByteCount: Int64(c.size), countStyle: .file)]
        if let w = c.width, let h = c.height { parts.append("\(w)×\(h)") }
        return parts.joined(separator: " · ")
    }

    private var sureBar: some View {
        HStack(spacing: 10) {
            if let note { noteView(note) } else if let error { Text(error).foregroundStyle(.red).font(.system(size: 12)) }
            else {
                Text("Click a copy to keep that one instead. Same bytes or same pixels: nothing is lost.")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            }
            Spacer()
            Button("Move \(extraCopies) Extra Copies to Bin…") { confirmAll = true }
                .buttonStyle(.borderedProminent)
                .disabled(working)
        }
        .padding(.horizontal, 28).padding(.vertical, 14)
    }

    private var empty: some View {
        VStack(spacing: 12) {
            Spacer()
            if !loaded {
                ProgressView()
            } else if scan == "running" {
                ProgressView()
                Text("Looking for duplicates…").font(.title3)
                Text(scanMessage ?? "").foregroundStyle(.secondary)
                Text("The first time reads the files that look alike, which takes a while. You can close this window meanwhile.")
                    .font(.system(size: 12)).foregroundStyle(.tertiary).multilineTextAlignment(.center)
            } else if updated == nil {
                Text("Find the same video saved more than once").font(.title3)
                Text("Copies made twice, or uploads to Google Photos that were compressed and renamed. Similar shots and your colour grades of log footage aren't duplicates.")
                    .foregroundStyle(.secondary).multilineTextAlignment(.center).frame(maxWidth: 460)
                Button("Find Duplicates") { Task { await startScan() } }.controlSize(.large).padding(.top, 6)
            } else {
                Image(systemName: "checkmark.circle").font(.system(size: 36)).foregroundStyle(.green)
                Text("No duplicates left to look at").font(.title3)
            }
            if let note { noteView(note) }
            Spacer()
        }
        .frame(maxWidth: .infinity).padding(28)
    }

    private func groupView(_ g: DupeGroup) -> some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text(explanation(g)).font(.system(size: 13)).foregroundStyle(.secondary)
                Spacer()
                Button("Compare Side by Side") { comparing = g }
            }
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 300), spacing: 18, alignment: .top)], spacing: 18) {
                ForEach(g.copies, id: \.path) { c in copyCard(c, best: c.path == g.best) }
            }
        }
    }

    private func explanation(_ g: DupeGroup) -> String {
        if g.identical {
            return "These files are exactly the same. Pick the one in the folder you want to keep."
        }
        if g.recoloured == true {
            return "The same video with different colours or a slight crop (for example Google Photos converting an iPhone's HDR). Check them before choosing."
        }
        return g.best == nil ? "The same video saved differently. Pick the one to keep."
            : "The same video saved differently. The best quality copy is selected."
    }

    private func copyCard(_ c: DupeCopy, best: Bool) -> some View {
        let selected = keep == c.path
        return VStack(alignment: .leading, spacing: 8) {
            AsyncImage(url: URL(string: c.thumb, relativeTo: engine.base).map { Net.media($0.absoluteURL) }) { img in
                img.resizable().aspectRatio(contentMode: .fit)
            } placeholder: { Color.gray.opacity(0.15) }
            .frame(maxWidth: .infinity, minHeight: 120, maxHeight: 200)
            .background(Color.black.opacity(0.85))
            .clipShape(RoundedRectangle(cornerRadius: 6))
            HStack(spacing: 6) {
                Image(systemName: selected ? "largecircle.fill.circle" : "circle")
                    .foregroundStyle(selected ? Color.accentColor : .secondary)
                Text(selected ? "Keep this one" : "Move to Bin").font(.system(size: 12, weight: .medium))
                    .foregroundStyle(selected ? Color.accentColor : .secondary)
                Spacer()
                if c.inYear == true {
                    Text("Year folder").font(.system(size: 11, weight: .semibold))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.blue.opacity(0.15), in: Capsule())
                }
                if best {
                    Text("Best quality").font(.system(size: 11, weight: .semibold))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.green.opacity(0.18), in: Capsule())
                }
            }
            Text(c.name).font(.system(size: 14, weight: .semibold)).textSelection(.enabled)
            Text(c.shownFolder).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            Text(details(c)).font(.system(size: 12)).foregroundStyle(.secondary).monospacedDigit()
            if !engine.isRemote {
                HStack {
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([c.url]) }
                    Button("Play") { NSWorkspace.shared.open(c.url) }
                }
                .controlSize(.small)
            }
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 10)
            .stroke(selected ? Color.accentColor : Color.gray.opacity(0.25), lineWidth: selected ? 2 : 1))
        .contentShape(Rectangle())
        .onTapGesture { keep = c.path }
    }

    private func details(_ c: DupeCopy) -> String {
        var parts = [ByteCountFormatter.string(fromByteCount: Int64(c.size), countStyle: .file)]
        if let w = c.width, let h = c.height { parts.append("\(w)×\(h)") }
        if let codec = c.codec { parts.append(codec.uppercased()) }
        if let b = c.bitrate { parts.append(String(format: "%.1f Mb/s", Double(b) / 1_000_000)) }
        parts.append(Duration.seconds(c.duration).formatted(.time(pattern: .minuteSecond)))
        if let d = c.date, d.count >= 10 { parts.append(String(d.prefix(10))) }
        return parts.joined(separator: " · ")
    }

    private func actions(_ g: DupeGroup) -> some View {
        let others = g.copies.count - 1
        return HStack(spacing: 10) {
            Button { go(-1) } label: { Image(systemName: "chevron.left") }
                .disabled(index == 0).keyboardShortcut(.leftArrow, modifiers: [])
            Button("Skip") { go(1) }
                .disabled(index >= groups.count - 1).keyboardShortcut(.rightArrow, modifiers: [])
            if let note { noteView(note) } else if let error { Text(error).foregroundStyle(.red).font(.system(size: 12)) }
            Spacer()
            Button("Not a Duplicate") { Task { await notDuplicate(g) } }
                .help("They only look alike: don't show this group again")
                .keyboardShortcut("n", modifiers: [])
            Button(keep == nil ? "Pick the one to keep" : "Keep Selected, Move \(others == 1 ? "Other" : "\(others) Others") to Bin") {
                Task { await keepSelected(g) }
            }
            .buttonStyle(.borderedProminent)
            .disabled(keep == nil || working)
            .keyboardShortcut(.return, modifiers: [])
        }
        .padding(.horizontal, 28).padding(.vertical, 14)
    }

    private func noteView(_ text: String) -> some View {
        HStack(spacing: 8) {
            Text(text).font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
            if !lastBinned.isEmpty {
                Button("Undo") { Task { await undo() } }.controlSize(.small)
            }
        }
    }

    // MARK: actions

    private func go(_ step: Int) {
        index = max(0, min(groups.count - 1, index + step))
        keep = group?.keep ?? group?.best
        note = nil
        error = nil
    }

    private var extraCopies: Int { groups.reduce(0) { $0 + $1.copies.count - 1 } }

    private func load(keepPlace: Bool = false, resetKeep: Bool = false) async {
        guard let data = await engine.get("api/dupes?prefer=\(prefer)"),
              let r = try? JSONDecoder().decode(DupesResponse.self, from: data) else { loaded = true; return }
        let current = group?.id
        all = r.groups
        if resetKeep { picks = [:] }
        scan = r.scan.state
        scanMessage = r.scan.message
        updated = r.updated.map { Date(timeIntervalSince1970: $0) }
        if keepPlace, let current, let i = groups.firstIndex(where: { $0.id == current }) {
            index = i
            if resetKeep { keep = group?.keep ?? group?.best }
        } else {
            if sureCount == 0 && !all.isEmpty { tab = "check" }
            index = min(index, max(0, groups.count - 1))
            keep = group?.keep ?? group?.best
        }
        loaded = true
    }

    private func startScan() async {
        _ = await post("api/dupes/scan", [:])
        scan = "running"
        await load(keepPlace: true)
    }

    private func notDuplicate(_ g: DupeGroup) async {
        guard await post("api/dupes/not", ["id": g.id]).1 == 200 else { error = "The engine didn't answer."; return }
        lastBinned = []
        remove(g, note: "Marked as not a duplicate.")
        await load(keepPlace: true)
    }

    private func keepSelected(_ g: DupeGroup) async {
        guard let keep else { return }
        working = true
        defer { working = false }
        let (data, status) = await post("api/dupes/keep", ["id": g.id, "keep": keep])
        guard status == 200, let data, let r = try? JSONDecoder().decode(BinnedResponse.self, from: data) else {
            error = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["error"] as? String
                ?? "Couldn't move the files (is the NAS connected?)."
            return
        }
        lastBinned = r.binned
        defer { Task { await load(keepPlace: true) } }  // the next group, as the engine sees it now
        remove(g, note: "Moved \(r.binned.count) file\(r.binned.count == 1 ? "" : "s") to the Bin (deleted for good in 30 days).")
    }

    private func keepAll() async {
        working = true
        defer { working = false }
        note = "Moving \(extraCopies) copies to the Bin…"
        var keeps: [String: String] = [:]
        for g in groups { keeps[g.id] = picks[g.id] ?? g.keep ?? g.copies[0].path }
        let (data, status) = await post("api/dupes/keep_all", ["keeps": keeps, "prefer": prefer])
        guard status == 200, let data, let r = try? JSONDecoder().decode(BinnedResponse.self, from: data) else {
            note = nil
            error = "Couldn't move the files (is the NAS connected?)."
            return
        }
        lastBinned = r.binned
        await load()
        note = "Moved \(r.binned.count) copies to the Bin (deleted for good in 30 days)."
    }

    private func undo() async {
        let ids = lastBinned.map(\.id)
        let ok = await post("api/bin/restore", ["ids": ids]).1 == 200
        lastBinned = []
        note = ok ? "Put back." : "Couldn't put them all back: see the Bin."
        await load(keepPlace: true)
    }

    private func remove(_ g: DupeGroup, note text: String) {
        all.removeAll { $0.id == g.id }
        index = min(index, max(0, groups.count - 1))
        keep = group?.keep ?? group?.best
        note = text
        error = nil
    }

    private func post(_ path: String, _ body: [String: Any]) async -> (Data?, Int) {
        var req = URLRequest(url: engine.base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        req.timeoutInterval = 120
        guard let (data, resp) = try? await Net.session.data(for: req) else { return (nil, 0) }
        return (data, (resp as? HTTPURLResponse)?.statusCode ?? 0)
    }
}

/// What's in the Bin, with the days left and a way to put each back.
struct BinView: View {
    @EnvironmentObject var engine: Engine
    @Environment(\.dismiss) private var dismiss
    @State private var items: [BinItem] = []
    @State private var days = 30
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text("Bin").font(.system(size: 24, weight: .light))
                Text("\(items.count) video\(items.count == 1 ? "" : "s") · deleted for good after \(days) days")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            .padding(20)
            Divider()
            if items.isEmpty {
                Text("Nothing in the Bin.").foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List(items) { it in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text((it.original as NSString).lastPathComponent).font(.system(size: 13, weight: .medium))
                            Text((it.original as NSString).deletingLastPathComponent)
                                .font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Text(ByteCountFormatter.string(fromByteCount: Int64(it.size), countStyle: .file))
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                        Text(it.daysLeft == 1 ? "1 day left" : "\(it.daysLeft) days left")
                            .font(.system(size: 12)).foregroundStyle(.secondary).frame(width: 80, alignment: .trailing)
                        Button("Put Back") { Task { await restore(it) } }
                    }
                }
            }
            if let error { Text(error).foregroundStyle(.red).font(.system(size: 12)).padding(12) }
        }
        .frame(width: 720, height: 460)
        .task { await load() }
    }

    private func load() async {
        if let data = await engine.get("api/bin"), let r = try? JSONDecoder().decode(BinResponse.self, from: data) {
            items = r.items
            days = r.days
        }
    }

    private func restore(_ it: BinItem) async {
        var req = URLRequest(url: engine.base.appendingPathComponent("api/bin/restore"))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["id": it.id])
        let status = (try? await Net.session.data(for: req)).flatMap { ($0.1 as? HTTPURLResponse)?.statusCode }
        error = status == 200 ? nil : "Couldn't put \((it.original as NSString).lastPathComponent) back."
        await load()
    }
}

extension Notification.Name {
    static let openDuplicates = Notification.Name("openDuplicates")
}

/// videofinder://duplicates opens the Duplicates window (from the shell, or Claude).
struct OpensDuplicates: ViewModifier {
    @Environment(\.openWindow) private var openWindow

    func body(content: Content) -> some View {
        content.onReceive(NotificationCenter.default.publisher(for: .openDuplicates)) { _ in
            openWindow(id: "duplicates")
        }
    }
}

/// A group's copies side by side, playing together from the same moment, to see they're the
/// same video. The sound comes from the first one.
struct CompareView: View {
    @EnvironmentObject var engine: Engine
    let group: DupeGroup
    @Environment(\.dismiss) private var dismiss
    @State private var players: [AVPlayer] = []
    @State private var playing = true

    var body: some View {
        VStack(spacing: 14) {
            HStack(alignment: .top, spacing: 14) {
                ForEach(Array(group.copies.enumerated()), id: \.offset) { i, c in
                    VStack(alignment: .leading, spacing: 6) {
                        if players.indices.contains(i) {
                            VideoPlayer(player: players[i])
                                .frame(minWidth: 280, minHeight: 200)
                                .clipShape(RoundedRectangle(cornerRadius: 6))
                        }
                        Text(c.name).font(.system(size: 13, weight: .semibold))
                        Text(c.shownFolder).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                            .lineLimit(2).truncationMode(.middle)
                        Text([ByteCountFormatter.string(fromByteCount: Int64(c.size), countStyle: .file),
                              c.width.map { "\($0)×\(c.height ?? 0)" }, c.codec?.uppercased()]
                            .compactMap { $0 }.joined(separator: " · "))
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity)
                }
            }
            HStack {
                Button(playing ? "Pause" : "Play") { playing ? pause() : play() }
                    .keyboardShortcut(.space, modifiers: [])
                Button("From the Start") { seek(.zero); play() }
                Text("Some formats (like .MTS) don't play here: use Play in the list to open them in QuickTime or VLC.")
                    .font(.system(size: 11)).foregroundStyle(.tertiary)
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(20)
        .frame(minWidth: 960, minHeight: 600)
        .onAppear {
            guard engine.isRemote else {
                players = group.copies.enumerated().map { i, c in
                    let p = AVPlayer(url: c.url)
                    p.isMuted = i > 0
                    return p
                }
                return play()
            }
            // Another Mac's library: each copy as the stream it makes.
            Task {
                var out: [AVPlayer] = []
                for (i, c) in group.copies.enumerated() {
                    guard let h = await engine.hitFor(path: c.path, t: 0) else { out.append(AVPlayer()); continue }
                    let p = AVPlayer(playerItem: await h.playerItem(lut: nil, light: true).0)
                    p.isMuted = i > 0
                    out.append(p)
                }
                players = out
                play()
            }
        }
        .onDisappear { pause() }
    }

    private func play() {
        // Line the others up with the first before starting, so they run together.
        if let t = players.first?.currentTime() { players.dropFirst().forEach { $0.seek(to: t, toleranceBefore: .zero, toleranceAfter: .zero) } }
        players.forEach { $0.play() }
        playing = true
    }

    private func pause() {
        players.forEach { $0.pause() }
        playing = false
    }

    private func seek(_ t: CMTime) {
        players.forEach { $0.seek(to: t, toleranceBefore: .zero, toleranceAfter: .zero) }
    }
}
