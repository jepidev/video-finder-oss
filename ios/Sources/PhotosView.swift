import AVFoundation
import SwiftUI
import UIKit

// MARK: Model

/// One tile of the Photos timeline (GET /api/media): a photo, or a video in the search-result shape.
struct MediaItem: Decodable, Identifiable, Equatable {
    let id: String
    let kind: String
    let name: String?
    let thumb: String       // photo: "/pthumb/…"; video: its frame's "/thumb/…"
    let live: String?       // a Live Photo's video on the Mac (played through /live/<id>)
    let duration: Double?
    let hit: Hit?           // videos: what the clip page needs

    var isVideo: Bool { kind == "video" }

    enum Key: String, CodingKey { case id, kind, name, thumb, live, duration, frames }
    struct Frame: Decodable { let thumb: String }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Key.self)
        id = try c.decode(String.self, forKey: .id)
        kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? "photo"
        name = try c.decodeIfPresent(String.self, forKey: .name)
        live = try c.decodeIfPresent(String.self, forKey: .live)
        duration = try c.decodeIfPresent(Double.self, forKey: .duration)
        if kind == "video" {
            hit = try ClipJSON(from: decoder).hit
            let frames = try c.decodeIfPresent([Frame].self, forKey: .frames)
            thumb = hit?.thumb ?? frames?.first?.thumb ?? ""
        } else {
            hit = nil
            thumb = try c.decodeIfPresent(String.self, forKey: .thumb) ?? ""
        }
    }

    static func == (a: MediaItem, b: MediaItem) -> Bool { a.id == b.id }
}

struct MediaMonth: Decodable, Hashable {
    let month: String   // "2026-11", or "none" for everything without a date
    let count: Int
}

/// The grid as a flat list of lines (a month heading or a row of tiles), each with a known
/// height, worked out from the month counts alone: the scrubber can map any point to a line
/// before a single month is loaded.
struct TimelineLine: Identifiable {
    let id: Int
    let month: String
    let row: Int        // -1: the month's heading
    let top: CGFloat    // where it starts in the scroll content
}

@MainActor @Observable
final class PhotosModel {
    weak var app: AppModel?
    var kind = "all" { didSet { if kind != oldValue { reload() } } }
    private(set) var months: [MediaMonth] = [] {
        didSet { monthCounts = Dictionary(months.map { ($0.month, $0.count) }, uniquingKeysWith: { a, _ in a }) }
    }
    private var monthCounts: [String: Int] = [:]
    /// Each month's items as runs of the same shoot, in grid order: the last saved copy at once,
    /// then a fresh one from the Mac.
    private(set) var shoots: [String: [ShootRun]] = [:]
    private(set) var shootsVersion = 0
    private var shootsTask: Task<Void, Never>?
    private(set) var items: [String: [MediaItem]] = [:]
    private(set) var loaded = false
    private(set) var failed = false
    private(set) var photosLoading = false
    private var inFlight = Set<String>()
    private var task: Task<Void, Never>?

    func reload() {
        task?.cancel()
        items = [:]
        inFlight = []
        loaded = false
        failed = false
        let kind = kind
        shoots = ShootRuns.saved(kind)
        shootsVersion += 1
        shootsTask?.cancel()
        shootsTask = Task {
            guard let app,
                  let (data, _) = try? await app.get("api/media/shoots", query: [URLQueryItem(name: "kind", value: kind)]),
                  let fresh = ShootRuns.decode(data), !Task.isCancelled, kind == self.kind else { return }
            ShootRuns.save(data, kind: kind)
            shoots = fresh
            shootsVersion += 1
        }
        task = Task {
            struct R: Decodable { let months: [MediaMonth]; let photosLoading: Bool? }
            guard let app else { return }
            do {
                let (data, _) = try await app.get("api/media/months", query: [URLQueryItem(name: "kind", value: kind)])
                let r = try JSONDecoder().decode(R.self, from: data)
                guard !Task.isCancelled, kind == self.kind else { return }
                months = r.months
                photosLoading = r.photosLoading ?? false
                loaded = true
            } catch {
                if !Task.isCancelled { failed = true }
            }
        }
    }

    /// A month's items, asked for once (the first time one of its lines shows).
    func need(_ month: String) {
        guard items[month] == nil, !inFlight.contains(month), let app else { return }
        inFlight.insert(month)
        let kind = kind
        Task {
            struct R: Decodable { let items: [MediaItem] }
            defer { if kind == self.kind { inFlight.remove(month) } }
            guard let (data, _) = try? await app.get("api/media", query: [
                URLQueryItem(name: "month", value: month), URLQueryItem(name: "kind", value: kind)]),
                  let r = try? JSONDecoder().decode(R.self, from: data), kind == self.kind else { return }
            items[month] = r.items
        }
    }

    /// Everything loaded so far, in timeline order (what the viewer pages through).
    var loadedItems: [MediaItem] { months.flatMap { items[$0.month] ?? [] } }

    /// The shoot of each file in a grid row (from the runs, so months not loaded yet work too);
    /// nil for a month heading or when the runs don't know the month.
    func lineShoots(_ line: TimelineLine, columns: Int) -> [String?]? {
        guard line.row >= 0, let runs = shoots[line.month], let count = monthCounts[line.month] else { return nil }
        let from = line.row * columns, to = min(from + columns, count)
        guard from < to else { return [] }
        return ShootRuns.names(runs, from..<to)
    }

    /// The shoot of about a screenful of rows starting at a line (for the scrubber's bubble).
    func shoot(near at: Int, lines: [TimelineLine], columns: Int, rows: Int) -> String? {
        guard lines.indices.contains(at) else { return nil }
        let slice = lines[at..<min(lines.count, at + max(rows, 1) + 1)]
        return ShootRuns.majority(slice.compactMap { lineShoots($0, columns: columns) })
    }

    static func lines(_ months: [MediaMonth], columns: Int, tile: CGFloat, gap: CGFloat) -> [TimelineLine] {
        var out: [TimelineLine] = [], y: CGFloat = 0
        for m in months {
            out.append(TimelineLine(id: out.count, month: m.month, row: -1, top: y))
            y += PhotosLayout.header
            for r in 0..<((m.count + columns - 1) / columns) {
                out.append(TimelineLine(id: out.count, month: m.month, row: r, top: y))
                y += tile + gap
            }
        }
        return out
    }
}

/// [shoot or nil, how many] in a month, in grid order.
typealias ShootRun = (name: String?, count: Int)

/// GET /api/media/shoots: for each month, runs of consecutive items from the same shoot (the
/// prettified context of the nearest "YYYY-MM-DD-context" folder above them; nil for none).
enum ShootRuns {
    private static func file(_ kind: String) -> URL {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let safe = kind.filter { $0.isLetter || $0.isNumber }
        return dir.appendingPathComponent("shoots-\(safe.isEmpty ? "all" : safe).json")
    }

    static func decode(_ data: Data) -> [String: [ShootRun]]? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let shoots = obj["shoots"] as? [String: Any] else { return nil }
        var out: [String: [ShootRun]] = [:]
        for (month, v) in shoots {
            guard let runs = v as? [[Any]] else { continue }
            out[month] = runs.compactMap { r in
                guard r.count == 2, let n = (r[1] as? NSNumber)?.intValue else { return nil }
                return (r[0] as? String, n)
            }
        }
        return out
    }

    /// What was saved last time (empty when nothing is).
    static func saved(_ kind: String) -> [String: [ShootRun]] {
        (try? Data(contentsOf: file(kind))).flatMap(decode) ?? [:]
    }

    static func save(_ data: Data, kind: String) {
        try? data.write(to: file(kind), options: .atomic)
    }

    /// The shoot of each item in `range` of a month.
    static func names(_ runs: [ShootRun], _ range: Range<Int>) -> [String?] {
        var out: [String?] = [], start = 0
        for r in runs {
            let end = start + r.count
            let lo = max(start, range.lowerBound), hi = min(end, range.upperBound)
            if lo < hi { out += Array(repeating: r.name, count: hi - lo) }
            if end >= range.upperBound { break }
            start = end
        }
        return out
    }

    /// The shoot more than half of these files come from; nil when none is.
    static func majority<S: Sequence>(_ rows: S) -> String? where S.Element == [String?] {
        var count: [String: Int] = [:], total = 0
        for files in rows {
            for f in files {
                total += 1
                if let f { count[f, default: 0] += 1 }
            }
        }
        guard total > 0, let best = count.max(by: { $0.value < $1.value }), best.value * 2 > total else { return nil }
        return best.key
    }
}

/// Which timeline lines are on screen (a reference: changing it doesn't redraw the grid).
final class OnScreenLines {
    var ids = Set<Int>()
}

enum PhotosLayout {
    static let header: CGFloat = 46
    static let gap: CGFloat = 2
}

/// "November 2026"; "No date" for the undated ones.
func monthTitle(_ m: String) -> String {
    guard m != "none", m.count >= 7, let y = Int(m.prefix(4)), let mo = Int(m.dropFirst(5).prefix(2)),
          let d = Calendar.current.date(from: DateComponents(year: y, month: mo, day: 1)) else { return "No date" }
    return d.formatted(.dateTime.month(.wide).year())
}

// MARK: Grid

/// Every photo and video, newest first, under month headings, with a scrubber on the right to
/// travel through the years.
struct PhotosView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var model = PhotosModel()
    @AppStorage("photoColumns") private var columns = 3
    @State private var width: CGFloat = UIScreen.main.bounds.width
    @State private var viewport: CGFloat = 600
    @State private var topLine: Int?
    @State private var pinchBase: CGFloat = 1
    @State private var viewing: ViewerStart?
    @State private var path: [Hit] = []
    @State private var onScreen = OnScreenLines()
    @State private var shootLabel: String?   // the shoot most of the files on screen come from

    private var tile: CGFloat {
        max((width - PhotosLayout.gap * CGFloat(columns - 1)) / CGFloat(columns), 20)
    }

    var body: some View {
        @Bindable var model = model
        NavigationStack(path: $path) {
            VStack(spacing: 0) {
                topBar
                Picker("Show", selection: $model.kind) {
                    Text("All").tag("all")
                    Text("Photos").tag("photo")
                    Text("Videos").tag("video")
                    Text("Screenshots").tag("screenshot")  // and screen recordings; not in All
                }
                .pickerStyle(.segmented)
                .padding(.horizontal, 20)
                .padding(.bottom, 10)
                content
            }
            .background(Color.white)
            .toolbar(.hidden, for: .navigationBar)
            .navigationDestination(for: Hit.self) { ClipView(hit: $0) }
        }
        .fullScreenCover(item: $viewing) { start in
            PhotoViewer(items: start.items, current: start.id) { hit in
                // A video from the viewer: its clip page, over the grid.
                viewing = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { path.append(hit) }
            }
            .environment(app)
        }
        .onAppear {
            model.app = app
            if !model.loaded { model.reload() }
        }
        // The clip page's keyword / person / Open Folder buttons start a search: back to it.
        .onChange(of: app.search.version) { dismiss() }
    }

    private var topBar: some View {
        HStack(spacing: 10) {
            Button { dismiss() } label: {
                Image(systemName: "chevron.left").font(.system(size: 17)).foregroundStyle(.secondary)
                    .frame(width: 22, height: 34).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Back")
            Text("Photos").font(.system(size: 24, weight: .light)).foregroundStyle(.black)
            if let shootLabel {
                Label(shootLabel, systemImage: "folder")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .padding(.horizontal, 9).padding(.vertical, 4)
                    .background(Color.black.opacity(0.045), in: Capsule())
                    .transition(.opacity)
                    .accessibilityLabel("Shoot: \(shootLabel)")
            }
            Spacer(minLength: 0)
            if !model.loaded && !model.failed { ProgressView().controlSize(.small) }
        }
        .padding(.horizontal, 20)
        .padding(.top, 14)
        .padding(.bottom, 12)
    }

    @ViewBuilder private var content: some View {
        if model.failed {
            VStack(spacing: 12) {
                Text("Couldn't load the timeline").font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
                Button("Try Again") { model.reload() }.buttonStyle(.bordered).tint(.black)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if model.loaded && model.months.isEmpty {
            Text(model.photosLoading ? "The Mac is still loading the photos…" : "Nothing here yet")
                .font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            grid
        }
    }

    private var grid: some View {
        let lines = PhotosModel.lines(model.months, columns: columns, tile: tile, gap: PhotosLayout.gap)
        let total = (lines.last.map { $0.top + ($0.row < 0 ? PhotosLayout.header : tile + PhotosLayout.gap) } ?? 0)
        return ScrollView {
            LazyVStack(spacing: 0) {
                ForEach(lines) { line in
                    lineView(line)
                        .id(line.id)
                        .onAppear {
                            model.need(line.month)
                            onScreen.ids.insert(line.id)
                            updateShoot(lines)
                        }
                        .onDisappear {
                            onScreen.ids.remove(line.id)
                            updateShoot(lines)
                        }
                }
            }
            .scrollTargetLayout()
        }
        .scrollPosition(id: $topLine, anchor: .top)
        .scrollIndicators(.hidden)  // the scrubber stands in for it
        .background(GeometryReader { g in
            Color.clear
                .onAppear { width = g.size.width; viewport = g.size.height }
                .onChange(of: g.size) { width = g.size.width; viewport = g.size.height }
        })
        .overlay(alignment: .trailing) {
            if total > viewport * 1.5 {
                let rows = Int(viewport / max(tile + PhotosLayout.gap, 1))
                Scrubber(lines: lines, total: total, viewport: viewport, topLine: $topLine) { at in
                    model.shoot(near: at, lines: lines, columns: columns, rows: rows)
                }
            }
        }
        .onChange(of: topLine) { updateShoot(lines) }
        .onChange(of: model.shootsVersion) { updateShoot(lines) }
        .onChange(of: columns) { updateShoot(lines) }
        // Pinch: fewer, bigger tiles or more, smaller ones; the same photos stay on screen.
        .simultaneousGesture(MagnifyGesture()
            .onChanged { v in
                let ratio = v.magnification / pinchBase
                if ratio > 1.3, columns > 2 { setColumns(columns - 1, lines: lines); pinchBase = v.magnification }
                if ratio < 0.77, columns < 6 { setColumns(columns + 1, lines: lines); pinchBase = v.magnification }
            }
            .onEnded { _ in pinchBase = 1 })
        .id(model.kind)
    }

    /// The label next to the title: the shoot more than half the files on screen come from.
    /// Rows the lazy stack keeps around just off screen don't count.
    private func updateShoot(_ lines: [TimelineLine]) {
        let topY = topLine.flatMap { lines.indices.contains($0) ? lines[$0].top : nil } ?? 0
        let rows = onScreen.ids.compactMap { id -> [String?]? in
            guard lines.indices.contains(id) else { return nil }
            let l = lines[id]
            let height = l.row < 0 ? PhotosLayout.header : tile + PhotosLayout.gap
            guard l.top + height > topY + 1, l.top < topY + viewport - 1 else { return nil }
            return model.lineShoots(l, columns: columns)
        }
        let shoot = ShootRuns.majority(rows)
        if shoot != shootLabel { withAnimation(.easeOut(duration: 0.15)) { shootLabel = shoot } }
    }

    private func setColumns(_ n: Int, lines: [TimelineLine]) {
        let keep = topLine.flatMap { i in lines.indices.contains(i) ? lines[i] : nil }
        let first = max(keep?.row ?? 0, 0) * columns  // the top row's first item, before the change
        withAnimation(.easeInOut(duration: 0.25)) { columns = n }
        guard let keep else { return }
        let newLines = PhotosModel.lines(model.months, columns: n, tile: tile, gap: PhotosLayout.gap)
        let target = keep.row < 0 ? newLines.first { $0.month == keep.month && $0.row == -1 }
            : newLines.first { $0.month == keep.month && $0.row == first / n }
        if let target { topLine = target.id }
    }

    @ViewBuilder private func lineView(_ line: TimelineLine) -> some View {
        if line.row < 0 {
            Text(monthTitle(line.month))
                .font(.system(size: 15, weight: .medium)).foregroundStyle(.black.opacity(0.8))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 16)
                .frame(height: PhotosLayout.header, alignment: .bottomLeading)
                .padding(.bottom, 0)
                .offset(y: -8)
        } else {
            let count = model.months.first { $0.month == line.month }?.count ?? 0
            let start = line.row * columns
            let n = min(columns, max(count - start, 0))
            let loaded = model.items[line.month]
            HStack(spacing: PhotosLayout.gap) {
                ForEach(0..<n, id: \.self) { i in
                    if let items = loaded, start + i < items.count {
                        tileView(items[start + i])
                    } else {
                        Color(white: 0.94).frame(width: tile, height: tile)
                    }
                }
                Spacer(minLength: 0)
            }
            .frame(height: tile + PhotosLayout.gap, alignment: .top)
        }
    }

    @ViewBuilder private func tileView(_ item: MediaItem) -> some View {
        if item.isVideo, let hit = item.hit {
            NavigationLink(value: hit) { MediaTile(item: item, side: tile) }
                .buttonStyle(.plain)
        } else {
            MediaTile(item: item, side: tile)
                .onTapGesture {
                    viewing = ViewerStart(id: item.id, items: model.loadedItems)
                }
        }
    }
}

struct ViewerStart: Identifiable {
    let id: String
    let items: [MediaItem]
}

/// A square tile: the picture cut from the middle, a duration for videos, LIVE for Live Photos.
struct MediaTile: View {
    @Environment(AppModel.self) private var app
    let item: MediaItem
    let side: CGFloat
    @State private var image: UIImage?

    var body: some View {
        Color(white: 0.94)
            .frame(width: side, height: side)
            .overlay {
                if let image {
                    Image(uiImage: image).resizable().scaledToFill().transition(.opacity)
                }
            }
            .clipped()
            .overlay(alignment: .bottomTrailing) {
                if item.isVideo, let d = formatDuration(item.duration) {
                    Text(d).font(.system(size: 10, weight: .medium).monospacedDigit())
                        .foregroundStyle(.white)
                        .shadow(color: .black.opacity(0.5), radius: 2)
                        .padding(5)
                }
            }
            .overlay(alignment: .topLeading) {
                if item.live != nil {
                    Image(systemName: "livephoto").font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.white).shadow(color: .black.opacity(0.5), radius: 2).padding(5)
                }
            }
            .contentShape(Rectangle())
            .onAppear { if image == nil { image = Thumbs.cached(item.thumb) } }
            .task(id: item.thumb) {
                guard image == nil, !item.thumb.isEmpty, let img = await Thumbs.load(item.thumb, app: app) else { return }
                withAnimation(.easeOut(duration: 0.25)) { image = img }
            }
    }
}

// MARK: Scrubber

/// The bar on the right: the years where they start, a handle where you are; drag it to travel.
struct Scrubber: View {
    let lines: [TimelineLine]
    let total: CGFloat
    let viewport: CGFloat
    @Binding var topLine: Int?
    var shootAt: (Int) -> String? = { _ in nil }   // the shoot around a line, under the month
    @State private var dragging: CGFloat?   // finger's y while dragging
    @State private var lastYear: String?
    @State private var scrolledAt = Date.distantPast   // the years show while you scroll, then fade
    @State private var showYears = false
    private let haptic = UISelectionFeedbackGenerator()

    var body: some View {
        GeometryReader { g in
            let h = g.size.height
            let pad: CGFloat = 14
            let track = max(h - pad * 2, 1)
            let span = max(total - viewport, 1)
            let current = topLine.flatMap { i in lines.indices.contains(i) ? lines[i].top : nil } ?? 0
            let handleY = pad + track * min(max(current / span, 0), 1)
            ZStack(alignment: .topTrailing) {
                // Years where they begin, skipping any too close to the one above.
                ForEach(yearMarks(track: track), id: \.year) { m in
                    Text(m.year)
                        .font(.system(size: 10, weight: .medium).monospacedDigit())
                        .foregroundStyle(.black.opacity(dragging == nil ? 0.35 : 0.6))
                        .padding(.horizontal, 4).padding(.vertical, 1)
                        .background(.white.opacity(0.85), in: Capsule())
                        .position(x: g.size.width - 22, y: pad + m.y)
                        .opacity(showYears || dragging != nil ? 1 : 0)
                }
                Capsule().fill(Color.black.opacity(dragging == nil ? 0.35 : 0.7))
                    .frame(width: 4, height: 36)
                    .position(x: g.size.width - 6, y: dragging ?? handleY)
                if let y = dragging, let line = line(at: (y - pad) / track) {
                    let shoot = shootAt(line.id)
                    VStack(alignment: .trailing, spacing: 1) {
                        Text(monthTitle(line.month))
                            .font(.system(size: 13, weight: .medium))
                        if let shoot {
                            Text(shoot).font(.system(size: 11)).opacity(0.8).lineLimit(1)
                                .frame(maxWidth: 200, alignment: .trailing)
                        }
                    }
                    .foregroundStyle(.white)
                    .padding(.horizontal, 10).padding(.vertical, 6)
                    .background(.black.opacity(0.7), in: RoundedRectangle(cornerRadius: shoot == nil ? 15 : 12))
                    .fixedSize()
                    .frame(width: g.size.width - 30, alignment: .trailing)
                    .position(x: (g.size.width - 30) / 2, y: y)
                }
            }
            .frame(width: g.size.width, height: h)
            .allowsHitTesting(false)  // only the strip below takes touches: the photos under the labels stay tappable
            .overlay(alignment: .trailing) {
                Color.clear
                    .frame(width: 28, height: h)
                    .contentShape(Rectangle())
                    .gesture(DragGesture(minimumDistance: 0, coordinateSpace: .named("scrubber"))
                        .onChanged { v in
                            let y = min(max(v.location.y, pad), h - pad)
                            if dragging == nil { haptic.prepare() }
                            dragging = y
                            if let line = line(at: (y - pad) / track) {
                                topLine = line.id
                                let year = String(line.month.prefix(4))
                                if year != lastYear {
                                    if lastYear != nil { haptic.selectionChanged() }
                                    lastYear = year
                                }
                            }
                        }
                        .onEnded { _ in
                            withAnimation(.easeOut(duration: 0.2)) { dragging = nil }
                            lastYear = nil
                            scrolledAt = Date()  // the years fade a moment after letting go
                        })
            }
            .coordinateSpace(.named("scrubber"))
        }
        .frame(width: 140)
        // Shown while the grid moves (as in Photos), gone a moment after it stops.
        .onChange(of: topLine) {
            withAnimation(.easeOut(duration: 0.15)) { showYears = true }
            scrolledAt = Date()
        }
        .task(id: scrolledAt) {
            try? await Task.sleep(for: .seconds(1.5))
            guard !Task.isCancelled, dragging == nil else { return }
            withAnimation(.easeOut(duration: 0.4)) { showYears = false }
        }
    }

    /// The line at a point of the track (0…1): the content scrolled to that fraction.
    private func line(at fraction: CGFloat) -> TimelineLine? {
        guard !lines.isEmpty else { return nil }
        let y = min(max(fraction, 0), 1) * max(total - viewport, 0)
        var lo = 0, hi = lines.count - 1
        while lo < hi {  // the last line starting at or above y
            let mid = (lo + hi + 1) / 2
            if lines[mid].top <= y { lo = mid } else { hi = mid - 1 }
        }
        return lines[lo]
    }

    private func yearMarks(track: CGFloat) -> [(year: String, y: CGFloat)] {
        let span = max(total - viewport, 1)
        var out: [(year: String, y: CGFloat)] = [], seen = Set<String>()
        for l in lines where l.row < 0 {
            let year = l.month == "none" ? "—" : String(l.month.prefix(4))
            guard !seen.contains(year) else { continue }
            seen.insert(year)
            let y = track * min(l.top / span, 1)
            if let last = out.last, y - last.y < 22 { continue }
            out.append((year, y))
        }
        return out
    }
}

// MARK: Viewer

/// Full screen, one item at a time: swipe sideways for the next, down to close. A Live Photo
/// plays while pressed; a video opens its clip page.
struct PhotoViewer: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let items: [MediaItem]
    @State var current: String?
    let openVideo: (Hit) -> Void
    @State private var drop: CGFloat = 0
    @State private var info = PhotoInfoStore()
    @State private var infoFor: InfoTarget?   // the info sheet, for this photo
    @State private var showFaces = false

    private var currentItem: MediaItem? { items.first { $0.id == current } }

    init(items: [MediaItem], current: String, openVideo: @escaping (Hit) -> Void) {
        self.items = items
        _current = State(initialValue: current)
        self.openVideo = openVideo
    }

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.black.opacity(1 - min(drop / 400, 0.6)).ignoresSafeArea()
            ScrollView(.horizontal) {
                LazyHStack(spacing: 0) {
                    ForEach(items) { item in
                        ViewerPage(item: item, openVideo: openVideo,
                                   faces: showFaces && !item.isVideo ? info.infos[item.id]?.faceBoxes : nil)
                            .containerRelativeFrame([.horizontal, .vertical])
                            .id(item.id)
                    }
                }
                .scrollTargetLayout()
            }
            .scrollTargetBehavior(.paging)
            .scrollPosition(id: $current)
            .scrollIndicators(.hidden)
            .ignoresSafeArea()
            .offset(y: drop)
            .simultaneousGesture(DragGesture(minimumDistance: 20)
                .onChanged { v in
                    guard v.translation.height > 0, abs(v.translation.height) > abs(v.translation.width) else { return }
                    drop = v.translation.height
                }
                .onEnded { v in
                    // Swipe up on a photo: its info.
                    if v.translation.height < -80, abs(v.translation.height) > abs(v.translation.width),
                       let item = currentItem, !item.isVideo {
                        infoFor = InfoTarget(id: item.id, item: item)
                    }
                    if drop > 120 { dismiss() } else { withAnimation(.easeOut(duration: 0.2)) { drop = 0 } }
                })
            HStack {
                Button { dismiss() } label: {
                    Image(systemName: "xmark").font(.system(size: 15, weight: .medium)).foregroundStyle(.white)
                        .frame(width: 36, height: 36).background(.black.opacity(0.35), in: Circle())
                }
                .accessibilityLabel("Close")
                Spacer()
                if let name = currentItem?.name {
                    Text(name).font(.system(size: 12)).foregroundStyle(.white.opacity(0.7)).lineLimit(1)
                }
                if let item = currentItem, !item.isVideo {
                    Button {
                        showFaces.toggle()
                        if showFaces { Task { await info.load(item.id, app: app) } }
                    } label: {
                        Image(systemName: showFaces ? "person.crop.square.fill" : "person.crop.square")
                            .font(.system(size: 15, weight: .medium)).foregroundStyle(.white)
                            .frame(width: 36, height: 36).background(.black.opacity(0.35), in: Circle())
                    }
                    .accessibilityLabel(showFaces ? "Hide faces" : "Show faces")
                    Button { infoFor = InfoTarget(id: item.id, item: item) } label: {
                        Image(systemName: "info").font(.system(size: 15, weight: .semibold)).foregroundStyle(.white)
                            .frame(width: 36, height: 36).background(.black.opacity(0.35), in: Circle())
                    }
                    .accessibilityLabel("Info")
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .opacity(drop > 0 ? 0 : 1)
        }
        .statusBarHidden()
        .onChange(of: current) {
            if showFaces, let item = currentItem, !item.isVideo { Task { await info.load(item.id, app: app) } }
        }
        .sheet(item: $infoFor) { t in
            PhotoInfoSheet(item: t.item, store: info)
                .environment(app)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
        }
    }
}

/// One page of the viewer.
struct ViewerPage: View {
    @Environment(AppModel.self) private var app
    let item: MediaItem
    let openVideo: (Hit) -> Void
    var faces: [PhotoInfo.FaceBox]? = nil   // shown over the picture with names when set
    @State private var image: UIImage?
    @State private var player: AVPlayer?
    @State private var playing = false

    var body: some View {
        ZStack {
            if let image {
                Image(uiImage: image).resizable().scaledToFit()
                    .overlay { if let faces, !faces.isEmpty { FaceBoxesOverlay(faces: faces) } }
            } else {
                ProgressView().tint(.white)
            }
            if let player {
                PlayerLayer(player: player)
                    .opacity(playing ? 1 : 0)
                    .allowsHitTesting(false)
            }
            if item.isVideo, let hit = item.hit {
                Button { openVideo(hit) } label: {
                    Image(systemName: "play.fill").font(.system(size: 26)).foregroundStyle(.white)
                        .frame(width: 72, height: 72).background(.black.opacity(0.4), in: Circle())
                }
                .accessibilityLabel("Play")
            }
        }
        .overlay(alignment: .bottom) {
            if item.live != nil && !playing {
                Label("Hold to play", systemImage: "livephoto")
                    .font(.system(size: 12, weight: .medium)).foregroundStyle(.white.opacity(0.75))
                    .padding(.bottom, 40)
            }
        }
        .contentShape(Rectangle())
        // Live Photo: press and hold, as in Photos; back to the still on release.
        .onLongPressGesture(minimumDuration: 0.25, perform: { startLive() },
                            onPressingChanged: { pressing in if !pressing { stopLive() } })
        .task(id: item.id) { await loadImage() }
        .onDisappear { stopLive() }
    }

    private func loadImage() async {
        if image == nil { image = Thumbs.cached(item.thumb) }
        if image == nil, !item.thumb.isEmpty { image = await Thumbs.load(item.thumb, app: app) }
        guard !item.isVideo else { return }
        // The thumbnail first, then the photo itself (converted to JPEG on the Mac).
        let scale = UIScreen.main.scale
        let px = Int(max(UIScreen.main.bounds.width, UIScreen.main.bounds.height) * scale)
        guard let (data, _) = try? await app.get("api/photo/full", query: [
            URLQueryItem(name: "id", value: item.id), URLQueryItem(name: "max", value: String(min(px, 2048)))]),
              let full = UIImage(data: data) else { return }
        let ready = await Task.detached { full.preparingForDisplay() ?? full }.value
        withAnimation(.easeOut(duration: 0.2)) { image = ready }
    }

    private func startLive() {
        guard item.live != nil, let url = app.mediaURL("live/\(item.id)") else { return }
        let p = player ?? AVPlayer(url: url)
        player = p
        p.seek(to: .zero)
        p.play()
        withAnimation(.easeIn(duration: 0.15)) { playing = true }
    }

    private func stopLive() {
        player?.pause()
        withAnimation(.easeOut(duration: 0.25)) { playing = false }
    }
}

/// AVPlayerLayer filling the page at the photo's shape.
struct PlayerLayer: UIViewRepresentable {
    let player: AVPlayer

    final class View: UIView {
        override class var layerClass: AnyClass { AVPlayerLayer.self }
        var playerLayer: AVPlayerLayer { layer as! AVPlayerLayer }
    }

    func makeUIView(context: Context) -> View {
        let v = View()
        v.playerLayer.videoGravity = .resizeAspect
        v.playerLayer.player = player
        return v
    }

    func updateUIView(_ v: View, context: Context) { v.playerLayer.player = player }
}

// MARK: Photo info

/// What GET /api/photo says about a photo (and POST /api/photo/user answers after a change).
struct PhotoInfo: Decodable {
    struct Person: Decodable, Identifiable {
        let id: String
        let name: String?
        let face: String?
        let faces: Int?
    }

    struct FaceBox: Decodable, Hashable {
        let x: Double, y: Double, w: Double, h: Double   // 0–1 of the picture, from the top left
        let id: String?
        let name: String?
    }

    var date: String?
    var place: String
    var shot: String
    var camera: String?
    var keywords: [String]
    var actions: [String]
    var people: [Person]
    var tags: [String]       // your own keywords
    var favorite: Bool
    var nots: [String]       // found keywords you hid
    var described: Bool
    var looked: Bool
    var faceBoxes: [FaceBox]
    var gps: GPSPlace?       // where it was shot, or a maybe (vf/places.py)

    enum Key: String, CodingKey {
        case date, place, shot, camera, keywords, actions, people, tags, favorite, nots, described, looked, faceBoxes, gps
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Key.self)
        date = try? c.decodeIfPresent(String.self, forKey: .date)
        place = (try? c.decodeIfPresent(String.self, forKey: .place)) ?? ""
        shot = (try? c.decodeIfPresent(String.self, forKey: .shot)) ?? ""
        camera = try? c.decodeIfPresent(String.self, forKey: .camera)
        keywords = (try? c.decodeIfPresent([String].self, forKey: .keywords)) ?? []
        actions = (try? c.decodeIfPresent([String].self, forKey: .actions)) ?? []
        people = (try? c.decodeIfPresent([Person].self, forKey: .people)) ?? []
        tags = (try? c.decodeIfPresent([String].self, forKey: .tags)) ?? []
        favorite = (try? c.decodeIfPresent(Bool.self, forKey: .favorite)) ?? false
        nots = (try? c.decodeIfPresent([String].self, forKey: .nots)) ?? []
        described = (try? c.decodeIfPresent(Bool.self, forKey: .described)) ?? false
        looked = (try? c.decodeIfPresent(Bool.self, forKey: .looked)) ?? false
        faceBoxes = (try? c.decodeIfPresent([FaceBox].self, forKey: .faceBoxes)) ?? []
        gps = try? c.decodeIfPresent(GPSPlace.self, forKey: .gps)
    }

    /// "Monday, June 23, 2025 at 2:14 PM" from the engine's ISO date (or just the day / month).
    var dateText: String? {
        guard let date, !date.isEmpty else { return nil }
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        for (format, length) in [("yyyy-MM-dd'T'HH:mm:ss", 19), ("yyyy-MM-dd HH:mm:ss", 19), ("yyyy-MM-dd", 10), ("yyyy-MM", 7)] {
            guard date.count >= length else { continue }
            f.dateFormat = format
            if let d = f.date(from: String(date.prefix(length))) {
                switch length {
                case 19: return d.formatted(date: .complete, time: .shortened)
                case 10: return d.formatted(date: .complete, time: .omitted)
                default: return d.formatted(.dateTime.month(.wide).year())
                }
            }
        }
        return date
    }
}

/// The info sheet's photo.
struct InfoTarget: Identifiable {
    let id: String
    let item: MediaItem
}

/// Photo info fetched for the viewer (the sheet and the face boxes), and saving your edits.
@MainActor @Observable
final class PhotoInfoStore {
    private(set) var infos: [String: PhotoInfo] = [:]

    /// After "Not here": the photo's guessed place goes away.
    func forgetPlace(_ id: String) { infos[id]?.gps = nil }
    private(set) var failed = Set<String>()
    var saveError: String?
    private var inFlight = Set<String>()
    private var saves: [String: Int] = [:]   // the latest save per photo: older answers are dropped

    func load(_ id: String, app: AppModel, again: Bool = false) async {
        guard again || infos[id] == nil, !inFlight.contains(id) else { return }
        inFlight.insert(id)
        failed.remove(id)
        defer { inFlight.remove(id) }
        do {
            let (data, _) = try await app.get("api/photo", query: [URLQueryItem(name: "id", value: id)])
            infos[id] = try JSONDecoder().decode(PhotoInfo.self, from: data)
        } catch {
            if infos[id] == nil { failed.insert(id) }
        }
    }

    /// Saves the full lists (shown at once, put back if the Mac says no).
    func save(_ id: String, tags: [String], favorite: Bool, nots: [String], app: AppModel) async {
        guard var info = infos[id] else { return }
        let before = info
        info.tags = tags
        info.favorite = favorite
        info.nots = nots
        let hidden = Set(nots.map { $0.lowercased() })
        info.keywords.removeAll { hidden.contains($0.lowercased()) }
        info.actions.removeAll { hidden.contains($0.lowercased()) }
        infos[id] = info
        let n = (saves[id] ?? 0) + 1
        saves[id] = n
        struct Body: Encodable { let id: String; let tags: [String]; let favorite: Bool; let nots: [String] }
        do {
            let body = try JSONEncoder().encode(Body(id: id, tags: tags, favorite: favorite, nots: nots))
            let (data, code) = try await app.post("api/photo/user", body: body, timeout: 20)
            guard saves[id] == n else { return }
            if code == 200, let fresh = try? JSONDecoder().decode(PhotoInfo.self, from: data) {
                infos[id] = fresh
                return
            }
        } catch {
            guard saves[id] == n else { return }
        }
        infos[id] = before
        saveError = "Couldn't save the change. Check the connection to the Mac."
    }
}

/// The sheet over the viewer: when and where, who's in it, what's in the picture, your keywords
/// and the heart.
struct PhotoInfoSheet: View {
    @Environment(AppModel.self) private var app
    let item: MediaItem
    let store: PhotoInfoStore
    @State private var newTag = ""
    @FocusState private var adding: Bool

    private var info: PhotoInfo? { store.infos[item.id] }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                if let info {
                    header(info)
                    if let g = info.gps {
                        PlaceMap(gps: g) { scope in
                            let id = item.id
                            Task { if await placeNo(app, id: id, scope: scope) { store.forgetPlace(id) } }
                        }
                    }
                    if !info.people.isEmpty { people(info.people) }
                    found(info)
                    yours(info)
                    if !info.nots.isEmpty { hidden(info) }
                } else if store.failed.contains(item.id) {
                    VStack(spacing: 12) {
                        Text("Couldn't load this photo's info").font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
                        Button("Try Again") { Task { await store.load(item.id, app: app, again: true) } }
                            .buttonStyle(.bordered).tint(.black)
                    }
                    .frame(maxWidth: .infinity).padding(.top, 40)
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(.horizontal, 20)
            .padding(.top, 24)
            .padding(.bottom, 30)
        }
        .scrollDismissesKeyboard(.interactively)
        .background(Color.white)
        .presentationBackground(Color.white)
        .task(id: item.id) { await store.load(item.id, app: app) }
        .alert("Not saved", isPresented: Binding(get: { store.saveError != nil }, set: { if !$0 { store.saveError = nil } })) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(store.saveError ?? "")
        }
    }

    private func header(_ info: PhotoInfo) -> some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 6) {
                Text(info.dateText ?? "No date")
                    .font(.system(size: 20, weight: .light)).foregroundStyle(.black)
                    .fixedSize(horizontal: false, vertical: true)
                if !info.place.isEmpty {
                    Label(info.place, systemImage: "folder")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                }
                if let name = item.name {
                    Text([name, info.camera].compactMap { $0 }.joined(separator: " · "))
                        .font(.system(size: 12)).foregroundStyle(.secondary.opacity(0.8)).lineLimit(1)
                }
            }
            Spacer(minLength: 0)
            Button {
                save(info, favorite: !info.favorite)
            } label: {
                Image(systemName: info.favorite ? "heart.fill" : "heart")
                    .font(.system(size: 22))
                    .foregroundStyle(info.favorite ? Color.red : Color.black.opacity(0.5))
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(info.favorite ? "Remove from favorites" : "Add to favorites")
        }
    }

    private func people(_ people: [PhotoInfo.Person]) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            sectionTitle("People")
            ScrollView(.horizontal) {
                HStack(alignment: .top, spacing: 14) {
                    ForEach(people) { p in
                        VStack(spacing: 6) {
                            FaceCircle(path: p.face, side: 58)
                            Text(p.name ?? "Unnamed")
                                .font(.system(size: 12))
                                .foregroundStyle(p.name == nil ? Color.secondary : Color.black.opacity(0.8))
                                .lineLimit(1)
                                .frame(maxWidth: 70)
                        }
                    }
                }
            }
            .scrollIndicators(.hidden)
        }
    }

    @ViewBuilder private func found(_ info: PhotoInfo) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            sectionTitle("In the picture")
            if !info.shot.isEmpty {
                Text(info.shot).font(.system(size: 13)).foregroundStyle(.secondary)
            }
            let words = info.keywords + info.actions.filter { a in !info.keywords.contains(a) }
            if words.isEmpty {
                Text(info.described ? "Nothing found" : "Not described yet")
                    .font(.system(size: 13, weight: .light)).foregroundStyle(.secondary)
            } else {
                FlowLayout(spacing: 6) {
                    ForEach(words, id: \.self) { w in
                        Menu {
                            Button(role: .destructive) {
                                save(info, nots: info.nots + [w])
                            } label: { Label("Hide “\(w)” for this photo", systemImage: "eye.slash") }
                        } label: {
                            InfoChip(text: w, strong: info.actions.contains(w) && !info.keywords.contains(w))
                        }
                    }
                }
                Text("Tap a keyword to hide it if it's wrong.")
                    .font(.system(size: 11)).foregroundStyle(.secondary.opacity(0.8))
            }
        }
    }

    private func yours(_ info: PhotoInfo) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            sectionTitle("Your keywords")
            if !info.tags.isEmpty {
                FlowLayout(spacing: 6) {
                    ForEach(info.tags, id: \.self) { t in
                        Button {
                            save(info, tags: info.tags.filter { $0 != t })
                        } label: {
                            InfoChip(text: t, strong: true, removable: true)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Remove \(t)")
                    }
                }
            }
            HStack(spacing: 8) {
                TextField("Add a keyword", text: $newTag)
                    .font(.system(size: 15))
                    .textInputAutocapitalization(.never)
                    .submitLabel(.done)
                    .focused($adding)
                    .onSubmit { add(info) }
                    .padding(.horizontal, 12).padding(.vertical, 9)
                    .background(Color.black.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
                Button { add(info) } label: {
                    Image(systemName: "plus").font(.system(size: 15, weight: .medium))
                        .frame(width: 38, height: 38)
                        .background(Color.black.opacity(0.07), in: Circle())
                }
                .buttonStyle(.plain)
                .disabled(newTag.trimmingCharacters(in: .whitespaces).isEmpty)
                .accessibilityLabel("Add keyword")
            }
        }
    }

    private func hidden(_ info: PhotoInfo) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            sectionTitle("Hidden")
            FlowLayout(spacing: 6) {
                ForEach(info.nots, id: \.self) { w in
                    Button {
                        save(info, nots: info.nots.filter { $0 != w })
                    } label: {
                        InfoChip(text: w, removable: true).opacity(0.6)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Show \(w) again")
                }
            }
        }
    }

    private func sectionTitle(_ s: String) -> some View {
        Text(s.uppercased()).font(.system(size: 11, weight: .semibold)).tracking(0.6).foregroundStyle(.secondary)
    }

    private func add(_ info: PhotoInfo) {
        let t = newTag.trimmingCharacters(in: .whitespacesAndNewlines)
        newTag = ""
        guard !t.isEmpty, !info.tags.contains(where: { $0.lowercased() == t.lowercased() }) else { return }
        save(info, tags: info.tags + [t])
    }

    private func save(_ info: PhotoInfo, tags: [String]? = nil, favorite: Bool? = nil, nots: [String]? = nil) {
        let id = item.id
        Task {
            await store.save(id, tags: tags ?? info.tags, favorite: favorite ?? info.favorite,
                             nots: nots ?? info.nots, app: app)
        }
    }
}

/// A keyword chip for the info sheet; with an ✕ when tapping it removes it.
struct InfoChip: View {
    let text: String
    var strong = false
    var removable = false

    var body: some View {
        HStack(spacing: 5) {
            Text(text).font(.system(size: 14))
            if removable {
                Image(systemName: "xmark").font(.system(size: 9, weight: .bold)).foregroundStyle(.secondary)
            }
        }
        .foregroundStyle(.black.opacity(0.8))
        .padding(.horizontal, 11)
        .padding(.vertical, 6)
        .background(strong ? Color.black.opacity(0.09) : Color.black.opacity(0.045), in: Capsule())
    }
}

/// A face from the Mac (/pface/…), round.
struct FaceCircle: View {
    @Environment(AppModel.self) private var app
    let path: String?
    let side: CGFloat
    @State private var image: UIImage?

    var body: some View {
        Color(white: 0.94)
            .frame(width: side, height: side)
            .overlay {
                if let image { Image(uiImage: image).resizable().scaledToFill() }
                else if path == nil { Image(systemName: "person.fill").foregroundStyle(.black.opacity(0.25)) }
            }
            .clipShape(Circle())
            .overlay(Circle().stroke(Color.black.opacity(0.06), lineWidth: 1))
            .task(id: path) {
                guard let path, !path.isEmpty else { return }
                image = Thumbs.cached(path)
                if image == nil { image = await Thumbs.load(path, app: app) }
            }
    }
}

/// Squares around the faces found in a photo, with who each is.
struct FaceBoxesOverlay: View {
    let faces: [PhotoInfo.FaceBox]

    var body: some View {
        GeometryReader { g in
            ForEach(Array(faces.enumerated()), id: \.offset) { _, f in
                let w = g.size.width * f.w, h = g.size.height * f.h
                RoundedRectangle(cornerRadius: 4)
                    .stroke(Color.white.opacity(0.9), lineWidth: 1.5)
                    .shadow(color: .black.opacity(0.4), radius: 2)
                    .frame(width: w, height: h)
                    .overlay(alignment: .bottom) {
                        Text(f.name ?? "Unnamed")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 7).padding(.vertical, 3)
                            .background(.black.opacity(0.6), in: Capsule())
                            .fixedSize()
                            .offset(y: 22)
                    }
                    .position(x: g.size.width * (f.x + f.w / 2), y: g.size.height * (f.y + f.h / 2))
            }
        }
        .allowsHitTesting(false)
        .transition(.opacity)
    }
}
