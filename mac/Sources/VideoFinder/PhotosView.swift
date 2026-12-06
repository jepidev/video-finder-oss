import AVFoundation
import AVKit
import AppKit
import ImageIO
import SwiftUI

/// One tile of the Photos timeline: a photo (with its Live Photo video, if any) or a video.
struct MediaItem: Identifiable, Hashable {
    enum Kind: Hashable { case photo, video }
    let id: String
    let kind: Kind
    let name: String
    let path: String
    let date: Date?
    let thumbnail: URL
    var live: String?     // a Live Photo's short video
    var hit: Hit?         // a video, as the search shows it (plays on hover, opens its page)
    var duration: Double?
    var camera: String?   // "Apple iPhone 12": what a hide rule goes by
    var aspect: Double?   // width / height (photos)
    /// The day it was taken, as the engine counts days (the camera's clock): "2024-01-10".
    var day: String? { date.map { MediaItem.dayFormat.string(from: $0) } }
    static let dayFormat: DateFormatter = {
        let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "yyyy-MM-dd"; return f
    }()
}

/// A hide rule (vf/hidden.py): one camera's photos and videos over some days, out of the grid and search.
struct HideRule: Decodable, Identifiable, Hashable {
    let id: String
    let camera: String
    let from: String
    let to: String
    var count: Int?
    var label: String { from == to ? "\(camera) · \(Self.nice(from))" : "\(camera) · \(Self.nice(from)) – \(Self.nice(to))" }
    func covers(_ item: MediaItem) -> Bool {
        guard item.camera == camera, let d = item.day else { return false }
        return from <= d && d <= to
    }
    static func nice(_ day: String) -> String {
        guard let d = MediaItem.dayFormat.date(from: day) else { return day }
        return d.formatted(date: .abbreviated, time: .omitted)
    }
}

/// A month of the timeline as the engine lists it ("none" = no date).
struct MediaMonth: Decodable, Hashable {
    let month: String
    let count: Int

    var title: String {
        guard month != "none", let d = Self.parse.date(from: month) else { return "No date" }
        return Self.label.string(from: d)
    }
    var year: String { month == "none" ? "—" : String(month.prefix(4)) }
    private static let parse: DateFormatter = { let f = DateFormatter(); f.dateFormat = "yyyy-MM"; return f }()
    private static let label: DateFormatter = { let f = DateFormatter(); f.dateFormat = "MMMM yyyy"; return f }()
}

/// The grid is a flat list of lines, a month's heading or a row of tiles, each a fixed height, so
/// where everything sits is known from the counts alone (the scrubber, and scrolling to any date
/// without loading what's in between).
private struct Line: Identifiable {
    let id: Int
    let month: Int          // index in months
    let row: Int?           // nil = the heading
    let y: CGFloat          // top, in the content
    let height: CGFloat
}

enum PhotoFilter: String, CaseIterable {
    case all, photo, video, screenshot  // screenshots and screen recordings stay out of All
    case hidden                         // File → Show Only Hidden Photos (not in the picker)
    var label: String { ["all": "All", "photo": "Photos", "video": "Videos", "screenshot": "Screenshots", "hidden": "Hidden"][rawValue]! }
    static let picker: [PhotoFilter] = [.all, .photo, .video, .screenshot]
}

enum PhotoTileSize {
    static let key = "photoTileSize"
    static let `default` = 170.0
    static let range = 80.0...420.0
    static func clamp(_ v: Double) -> Double { min(max(v, range.lowerBound), range.upperBound) }
}

/// Photos and videos together, newest at the top, as in Apple Photos: month headings, square
/// tiles, and a scrubber on the right with the years that scrolls by date as you drag it.
struct PhotosView: View {
    @EnvironmentObject var engine: Engine
    @AppStorage(PhotoTileSize.key) private var tileSize = PhotoTileSize.default
    @AppStorage("photoFilter") private var filterRaw = PhotoFilter.all.rawValue
    @State private var monthsVersion = 0
    @State private var topShoot: String?
    /// Each month's items as runs of the same shoot (engine: /api/media/shoots), kept on disk so
    /// they're there at once, refreshed in the background each time the timeline loads.
    @State private var shootRuns: [String: [ShootRun]] = ShootRuns.saved(PhotoFilter(rawValue: UserDefaults.standard.string(forKey: "photoFilter") ?? "all")?.rawValue ?? "all")
    @State private var visibleRows = VisibleRows()
    @State private var onScreen = OnScreenLines()  // line ids on screen (to re-count when a month loads)  // bumped on each reload of the months (rows then ask again)
    @State private var months: [MediaMonth] = []
    @State private var items: [String: [MediaItem]] = [:]  // month -> its items, once loaded
    /// Months being fetched. A box, not view state: its changes needn't redraw the grid.
    @State private var loadingBox = MonthLoading()
    private var loading: Set<String> {
        get { loadingBox.months }
        nonmutating set { loadingBox.months = newValue }
    }
    @State private var photosLoading = false
    @State private var width: CGFloat = 1200
    @State private var viewport: CGFloat = 800
    @State private var topLine: Int?
    /// The rows, worked out once per change of months / width / tile size (not on every redraw:
    /// with years of photos that's ten thousand rows).
    @State private var lineBox = LineCache()
    @State private var pinchStart: Double?
    @State private var viewing: MediaItem?
    @State private var keepMonth: String?   // filter changed: stay on this month
    @FocusState private var focused: Bool

    private let gap: CGFloat = 4
    private let side: CGFloat = 44
    private let headerHeight: CGFloat = 52
    private var filter: PhotoFilter { PhotoFilter(rawValue: filterRaw) ?? .all }

    private var columns: Int { max(2, Int((width - side * 2 + gap) / (CGFloat(tileSize) + gap))) }
    private var tile: CGFloat { (width - side * 2 - gap * CGFloat(columns - 1)) / CGFloat(columns) }

    private var layoutKey: String { "\(monthsVersion)-\(months.count)-\(columns)-\(Int(tile))" }

    private var lines: [Line] {
        var out: [Line] = [], y: CGFloat = 0
        let cols = columns, rowH = tile + gap
        for (mi, m) in months.enumerated() {
            out.append(Line(id: out.count, month: mi, row: nil, y: y, height: headerHeight))
            y += headerHeight
            for r in 0..<((m.count + cols - 1) / cols) {
                out.append(Line(id: out.count, month: mi, row: r, y: y, height: rowH))
                y += rowH
            }
        }
        return out
    }

    var body: some View {
        let lines = lineBox.get(layoutKey) { self.lines }
        VStack(spacing: 0) {
            header
            ZStack(alignment: .topTrailing) {
                ScrollView {
                    LazyVStack(spacing: 0) {
                        ForEach(lines) { line in
                            lineView(line)
                                .frame(height: line.height, alignment: .top)
                                .onScrollVisibilityChange(threshold: 0.4) { visible in
                                    noteShoots(line, visible: visible)
                                }
                                .onDisappear { noteShoots(line, visible: false) }
                                // Asks again whenever the months change (a new filter): rows that
                                // stay on screen don't "appear" again, and they'd stay grey.
                                .task(id: "\(monthsVersion)-\(line.month < months.count ? months[line.month].month : "")") {
                                    guard line.month < months.count else { return }
                                    load(months[line.month].month)
                                    // The months just after and before too (with their pictures),
                                    // so scrolling on finds them ready.
                                    for d in [1, -1, 2] where months.indices.contains(line.month + d) {
                                        load(months[line.month + d].month)
                                    }
                                }
                        }
                    }
                    .scrollTargetLayout()
                    .padding(.horizontal, side)
                    .padding(.bottom, 40)
                }
                .scrollPosition(id: $topLine, anchor: .top)
                .scrollIndicators(.never)  // the scrubber is the scroll bar
                .background(GeometryReader { g in
                    Color.clear
                        .onAppear { width = g.size.width; viewport = g.size.height }
                        .onChange(of: g.size) { width = g.size.width; viewport = g.size.height }
                })
                .simultaneousGesture(MagnifyGesture()
                    .onChanged { v in
                        let start = pinchStart ?? tileSize
                        pinchStart = start
                        tileSize = PhotoTileSize.clamp(start * v.magnification)
                    }
                    .onEnded { _ in pinchStart = nil })
                if !lines.isEmpty {
                    Scrubber(lines: lines, months: months, shootOf: monthShoot, top: $topLine)
                        .frame(width: side)
                }
                if months.isEmpty {
                    VStack(spacing: 10) {
                        if photosLoading { ProgressView().controlSize(.small) }
                        Text(photosLoading ? "Loading photos…" : "No photos yet. They're read with the nightly analysis (Settings → Library).")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
        .background(Color.white)
        .overlay {
            if let v = viewing {
                PhotoViewer(item: v, step: { step($0) }, close: close, open: { show($0) })
                    .transition(.opacity)
            }
        }
        .focusable()
        .focusEffectDisabled()
        .focused($focused)
        .onKeyPress(.escape) {
            if viewing != nil { close() } else { withAnimation(.easeInOut(duration: 0.25)) { engine.showPhotos = false } }
            return .handled
        }
        .onKeyPress(.leftArrow) { viewing == nil ? .ignored : { step(-1); return .handled }() }
        .onKeyPress(.rightArrow) { viewing == nil ? .ignored : { step(1); return .handled }() }
        .onAppear { focused = true }
        .onChange(of: engine.selected) { if engine.selected == nil { focused = true } }
        .onChange(of: engine.photoRequest) {
            if let r = engine.photoRequest { engine.photoRequest = nil; viewing = r }
        }
        .task(id: "\(filterRaw)-\(engine.hiddenVersion)-\(engine.libraryVersion)-\(engine.engineEpoch)") { await loadMonths() }
        .task { await engine.loadHiddenRules() }

        .onChange(of: columns) { keepPlace() }
    }

    // MARK: Header

    private var header: some View {
        HStack(spacing: 16) {
            Text(filter == .hidden ? "Hidden" : "Photos")
                .font(.system(size: 30, weight: .light))
                .foregroundStyle(.black)
            if filter == .hidden {
                // The rules, each with Show Again; Done goes back to everything.
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(engine.hiddenRules) { r in
                            HStack(spacing: 4) {
                                Text(r.label + (r.count.map { " · \($0)" } ?? "")).font(.system(size: 11))
                                Button { Task { await engine.removeHideRule(r.id) } } label: {
                                    Image(systemName: "xmark.circle.fill").font(.system(size: 11))
                                }
                                .buttonStyle(.plain)
                                .help("Show these again")
                            }
                            .padding(.horizontal, 8).padding(.vertical, 4)
                            .background(Color.black.opacity(0.06), in: Capsule())
                        }
                    }
                }
                Spacer()
                Button("Done") { filterRaw = PhotoFilter.all.rawValue }
            } else {
                // The shoot most of what's on screen comes from (its folder's name).
                if let shoot = topShoot {
                    Label(shoot, systemImage: "folder")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 9).padding(.vertical, 3)
                        .background(Color.black.opacity(0.05), in: Capsule())
                        .lineLimit(1)
                        .transition(.opacity)
                        .help("The shoot you're looking at (from its folder's name)")
                }
                Spacer()
                Picker("", selection: $filterRaw) {
                    ForEach(PhotoFilter.picker, id: \.self) { Text($0.label).tag($0.rawValue) }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 320)
            }
            HStack(spacing: 6) {
                Image(systemName: "square.grid.3x3").font(.system(size: 10))
                Slider(value: $tileSize, in: PhotoTileSize.range).frame(width: 90).controlSize(.mini)
                Image(systemName: "square").font(.system(size: 13))
            }
            .foregroundStyle(.tertiary)
            .tint(.gray)
        }
        .onChange(of: filterRaw) { keepMonth = currentMonth }
        // Back to the search, in the margin like the search's own back button.
        .overlay(alignment: .leading) {
            Button { withAnimation(.easeInOut(duration: 0.25)) { engine.showPhotos = false } } label: {
                Image(systemName: "chevron.left").font(.system(size: 17))
                    .foregroundStyle(.secondary)
                    .frame(width: 28, height: 36)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("Back to search (Esc)")
            .offset(x: -32)
        }
        .padding(.horizontal, side)
        .padding(.top, 36)
        .padding(.bottom, 14)
    }

    // MARK: Grid

    @ViewBuilder
    private func lineView(_ line: Line) -> some View {
        // The cached rows can trail a new month list by one frame.
        if line.month < months.count { lineContent(line) }
    }

    @ViewBuilder
    private func lineContent(_ line: Line) -> some View {
        let m = months[line.month]
        if let r = line.row {
            let loaded = items[m.month]
            HStack(spacing: gap) {
                ForEach(0..<columns, id: \.self) { c in
                    let i = r * columns + c
                    if i < m.count {
                        if let loaded, i < loaded.count {
                            tileView(loaded[i])
                        } else {
                            Color(white: 0.95).frame(width: tile, height: tile)
                        }
                    } else {
                        Color.clear.frame(width: tile, height: tile)
                    }
                }
            }
        } else {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(m.title).font(.system(size: 17, weight: .semibold)).foregroundStyle(.black.opacity(0.85))
                Text("\(m.count)").font(.system(size: 12)).foregroundStyle(.tertiary)
                Spacer()
            }
            .padding(.top, 20)
        }
    }

    @ViewBuilder
    private func tileView(_ item: MediaItem) -> some View {
        if let hit = item.hit {
            // A video: the search's own tile (plays on hover, opens its page).
            ClipCell(hit: hit, lut: engine.filter(hit.lut), aspect: 1)
                .frame(width: tile, height: tile)
                .overlay(alignment: .bottomTrailing) { DurationBadge(seconds: item.duration) }
        } else {
            PhotoTile(item: item)
                .frame(width: tile, height: tile)
                .onTapGesture { withAnimation(.easeOut(duration: 0.2)) { viewing = item } }
        }
    }

    // MARK: Loading

    private func loadMonths() async {
        struct R: Decodable { let months: [MediaMonth]; let photosLoading: Bool? }
        let wanted = keepMonth
        guard let data = await engine.get("api/media/months?kind=\(filter.rawValue)"),
              let r = try? JSONDecoder().decode(R.self, from: data) else {
            // The engine is still starting (or restarting): ask again shortly.
            photosLoading = true
            try? await Task.sleep(for: .seconds(2))
            if !Task.isCancelled { await loadMonths() }
            return
        }
        photosLoading = r.photosLoading ?? false
        let kindNow = filter.rawValue
        if shootRuns.isEmpty || wanted != nil { shootRuns = ShootRuns.saved(kindNow) }
        Task {  // fresh shoot runs in the background (the saved ones show meanwhile)
            if let fresh = await ShootRuns.fetch(engine, kind: kindNow), kindNow == filter.rawValue {
                shootRuns = fresh
                // Rows on screen: counted again with the fresh runs.
                let ls = lineBox.get(layoutKey) { self.lines }
                for id in onScreen.ids where id < ls.count { noteShoots(ls[id], visible: true) }
            }
        }
        if wanted == nil, !months.isEmpty {
            // A refresh with the same filter (the engine still reading photos, or something hidden):
            // keep what's loaded and where you are, so the grid doesn't flash and jump to the top.
            if r.months.map(\.month) == months.map(\.month) && r.months.map(\.count) == months.map(\.count) {
                // Nothing changed.
            } else {
                let here = currentMonth
                let old = lines, oldTop = topLine ?? 0
                let offset: Int = {
                    guard oldTop < old.count else { return 0 }
                    let mi = old[oldTop].month
                    return oldTop - (old.firstIndex(where: { $0.month == mi }) ?? oldTop)
                }()
                let before = Dictionary(uniqueKeysWithValues: months.map { ($0.month, $0.count) })
                months = r.months
                // Months whose count changed are fetched again; the others stay as they are.
                for m in months where before[m.month] != m.count { items[m.month] = nil; loading.remove(m.month) }
                monthsVersion += 1
                if let here, let mi = months.firstIndex(where: { $0.month <= here || $0.month == "none" }),
                   let first = lines.firstIndex(where: { $0.month == mi }) {
                    topLine = min(lines[first].id + offset, max(lines.count - 1, 0))
                }
            }
        } else {
            items = [:]
            loading = []
            months = r.months
            monthsVersion += 1
            visibleRows = VisibleRows()
            onScreen = OnScreenLines()
            topShoot = nil
            keepMonth = nil
            // Same month as before the filter changed (or the nearest one older).
            if let wanted, let mi = months.firstIndex(where: { $0.month <= wanted || $0.month == "none" }),
               let line = lines.first(where: { $0.month == mi }) {
                topLine = line.id
            } else {
                topLine = 0
            }
        }
        if photosLoading {
            // The engine reads the photo indexes after the videos: ask again shortly.
            try? await Task.sleep(for: .seconds(3))
            if !Task.isCancelled { await loadMonths() }
        }
    }

    private func load(_ month: String) {
        guard items[month] == nil, !loading.contains(month) else { return }
        loading.insert(month)
        let kind = filter.rawValue
        Task {
            let got = await engine.media(month: month, kind: kind)
            guard kind == filter.rawValue else { return }  // filter changed meanwhile
            loading.remove(month)
            if let got {
                items[month] = got
                // Rows of this month already on screen were counted before their files came in.
                let ls = lineBox.get(layoutKey) { self.lines }
                for id in onScreen.ids where id < ls.count && months.indices.contains(ls[id].month)
                    && months[ls[id].month].month == month {
                    noteShoots(ls[id], visible: true)
                }
                // Its pictures, in the background (in order, 6 at a time), before you scroll there.
                let urls = got.prefix(400).map(\.thumbnail)
                Task.detached(priority: .utility) { await Thumbs.preload(urls: urls) }
            }
        }
    }

    /// The shoot at a spot of the grid: what more than half the files of about a screenful
    /// of rows from there come from (as the label at the top would say there); nil when no shoot
    /// is the majority or those months aren't loaded yet.
    private func monthShoot(_ at: Int) -> String? {
        let ls = lineBox.get(layoutKey) { self.lines }
        guard at < ls.count else { return nil }
        let rowsPerScreen = max(1, Int(viewport / max(tile + gap, 1)))
        var count: [String: Int] = [:], total = 0
        for l in ls[at..<min(ls.count, at + rowsPerScreen + 1)] {
            guard let names = lineShoots(l) else { continue }
            for s in names {
                total += 1
                if let s { count[s, default: 0] += 1 }
            }
        }
        guard total > 0, let best = count.max(by: { $0.value < $1.value }), best.value * 2 > total else { return nil }
        return best.key
    }

    /// The shoot of each file in a grid row: from the shoot runs (known for every month), else
    /// from the month's files once loaded; nil when neither is known yet.
    private func lineShoots(_ line: Line) -> [String?]? {
        guard let r = line.row, line.month < months.count else { return nil }
        let m = months[line.month]
        let from = r * columns, to = min(from + columns, m.count)
        guard from < to else { return [] }
        if let runs = shootRuns[m.month] { return ShootRuns.names(runs, from..<to) }
        if let loaded = items[m.month], to <= loaded.count { return loaded[from..<to].map { Shoot.name(of: $0.path) } }
        return nil
    }

    /// The files of a row on screen (or off it), for the shoot label.
    private func noteShoots(_ line: Line, visible: Bool) {
        if visible { onScreen.ids.insert(line.id) } else { onScreen.ids.remove(line.id) }
        let shoots: [String?]? = visible ? lineShoots(line) : nil
        let shoot = visibleRows.update(line.id, shoots)
        if shoot != topShoot { withAnimation(.easeOut(duration: 0.15)) { topShoot = shoot } }
    }

    private var currentMonth: String? {
        let ls = lines
        guard let t = topLine, t < ls.count else { return months.first?.month }
        return months[ls[t].month].month
    }

    /// The window or tile size changed: rows hold a different number of tiles, so line numbers
    /// move; stay on the same month.
    private func keepPlace() {
        guard let m = currentMonth, let mi = months.firstIndex(where: { $0.month == m }) else { return }
        topLine = lines.first(where: { $0.month == mi })?.id
    }

    // MARK: Viewer

    /// Next / previous item across months (loading the next month when needed).
    private func step(_ by: Int) {
        guard let v = viewing else { return }
        Task {
            guard let mi = months.firstIndex(where: { items[$0.month]?.contains(v) == true }),
                  let list = items[months[mi].month], let i = list.firstIndex(of: v) else { return }
            let j = i + by
            if j >= 0 && j < list.count { return show(list[j]) }
            let mj = mi + (by > 0 ? 1 : -1)
            guard mj >= 0 && mj < months.count else { return }
            let month = months[mj].month
            if items[month] == nil, let got = await engine.media(month: month, kind: filter.rawValue) { items[month] = got }
            guard let other = items[month], !other.isEmpty else { return }
            show(by > 0 ? other[0] : other[other.count - 1])
        }
    }

    private func show(_ item: MediaItem) {
        viewing = item
        // Keep the grid under the viewer on it, so closing lands where you are.
        guard let mi = months.firstIndex(where: { items[$0.month]?.contains(item) == true }),
              let i = items[months[mi].month]?.firstIndex(of: item),
              let line = lines.first(where: { $0.month == mi && $0.row == i / columns }) else { return }
        let ls = lines, top = topLine ?? 0
        let visible = top < ls.count ? (ls[top].y...(ls[top].y + viewport - line.height)) : 0...0
        if !visible.contains(line.y) { topLine = max(line.id - 1, 0) }
    }

    private func close() {
        withAnimation(.easeOut(duration: 0.2)) { viewing = nil }
        focused = true
    }
}

// MARK: - Tiles

struct DurationBadge: View {
    let seconds: Double?
    var body: some View {
        if let s = seconds, s > 0 {
            let t = Int(s.rounded())
            Text(t >= 3600 ? String(format: "%d:%02d:%02d", t / 3600, t / 60 % 60, t % 60) : String(format: "%d:%02d", t / 60, t % 60))
                .font(.system(size: 10, weight: .semibold).monospacedDigit())
                .foregroundStyle(.white)
                .shadow(color: .black.opacity(0.5), radius: 2)
                .padding(6)
                .allowsHitTesting(false)
        }
    }
}

/// A photo cut to a square. A Live Photo plays its short video (muted) while hovered.
struct PhotoTile: View {
    @EnvironmentObject var engine: Engine
    let item: MediaItem
    @State private var image: NSImage?
    @State private var player: AVQueuePlayer?
    @State private var looper: AVPlayerLooper?
    @State private var hovering = false

    var body: some View {
        ZStack {
            Color(white: 0.95)
            if let image {
                Image(nsImage: image).resizable().scaledToFill()
                    .frame(minWidth: 0, maxWidth: .infinity, minHeight: 0, maxHeight: .infinity)
                    .transition(.opacity)
            }
            if let player {
                PlayerLayerView(player: player).transition(.opacity)
            }
        }
        .overlay(alignment: .topLeading) {
            if item.live != nil {
                Image(systemName: "livephoto")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(.white)
                    .shadow(color: .black.opacity(0.5), radius: 2)
                    .padding(6)
                    .allowsHitTesting(false)
            }
        }
        .clipped()
        .contentShape(Rectangle())
        .onHover { inside in
            hovering = inside
            inside ? play() : stop()
        }
        .contextMenu { PhotoMenu(item: item) }  // Copy, Show in Finder, Hide / Show Again
        .onAppear { if image == nil { image = Thumbs.cache.object(forKey: item.thumbnail as NSURL) } }
        .task(id: "\(item.thumbnail)#\(engine.engineEpoch)") {
            guard image == nil, let loaded = await Thumbs.load(item.thumbnail) else { return }
            withAnimation(.easeOut(duration: 0.25)) { image = loaded }
        }
        .onDisappear { stop() }
    }

    private func play() {
        guard player == nil, let live = item.live else { return }
        let p = AVQueuePlayer()
        p.isMuted = true
        looper = AVPlayerLooper(player: p, templateItem: AVPlayerItem(url: AppDelegate.engine.liveURL(photo: item.id, file: live)))
        p.play()
        player = p
    }

    private func stop() {
        player?.pause()
        looper = nil
        withAnimation(.easeOut(duration: 0.2)) { player = nil }
    }
}

// MARK: - Scrubber

/// The right edge: the years where they start, a handle where you are, and a date bubble that
/// follows the mouse. Click or drag to jump.
private struct Scrubber: View {
    let lines: [Line]
    let months: [MediaMonth]
    /// The shoot at a spot of the grid (a line), under the month in the bubble.
    var shootOf: (Int) -> String? = { _ in nil }
    /// Where the grid is: only the scrubber follows it, so scrolling redraws just this strip.
    @Binding var top: Int?

    @State private var hover: CGFloat?
    @State private var dragging = false

    var body: some View {
        GeometryReader { g in
            let h = g.size.height - 24
            let total = max((lines.last.map { $0.y + $0.height } ?? 1), 1)
            let marks = yearMarks(height: h, total: total)
            let t = top ?? 0
            let here = t < lines.count ? lines[t].y / total * h : 0
            ZStack(alignment: .topTrailing) {
                ForEach(marks, id: \.0) { year, y in
                    Text(year)
                        .font(.system(size: 10, weight: .medium).monospacedDigit())
                        .foregroundStyle(.black.opacity(0.35))
                        .position(x: g.size.width / 2, y: y + 12)
                }
                Capsule().fill(Color.black.opacity(0.55))
                    .frame(width: 18, height: 3)
                    .position(x: g.size.width / 2, y: here + 12)
                    .animation(dragging ? nil : .easeOut(duration: 0.15), value: here)
                if let y = hover {
                    let at = line(at: y, height: h, total: total)
                    VStack(alignment: .trailing, spacing: 1) {
                        Text(label(at: y, height: h, total: total))
                            .font(.system(size: 12, weight: .medium))
                        if let shoot = shootOf(at) {
                            Text(shoot).font(.system(size: 11)).opacity(0.8)
                        }
                    }
                        .foregroundStyle(.white)
                        .padding(.horizontal, 9).padding(.vertical, 4)
                        .background(Color.black.opacity(0.75), in: RoundedRectangle(cornerRadius: 9))
                        .fixedSize()
                        .offset(x: -g.size.width - 10, y: min(max(y + 12, 12), h + 12) - 12)
                        .allowsHitTesting(false)
                }
            }
            .frame(width: g.size.width, height: g.size.height)
            .contentShape(Rectangle())
            .onContinuousHover { phase in
                if case .active(let p) = phase { hover = p.y - 12 } else if !dragging { hover = nil }
            }
            .gesture(DragGesture(minimumDistance: 0)
                .onChanged { v in
                    dragging = true
                    hover = v.location.y - 12
                    top = line(at: v.location.y - 12, height: h, total: total)
                }
                .onEnded { _ in dragging = false })
        }
    }

    private func line(at y: CGFloat, height: CGFloat, total: CGFloat) -> Int {
        let target = min(max(y / max(height, 1), 0), 1) * total
        // Last line starting at or before that point.
        var lo = 0, hi = lines.count - 1
        while lo < hi {
            let mid = (lo + hi + 1) / 2
            if lines[mid].y <= target { lo = mid } else { hi = mid - 1 }
        }
        return lines[lo].id
    }

    private func label(at y: CGFloat, height: CGFloat, total: CGFloat) -> String {
        let l = lines[line(at: y, height: height, total: total)]
        return months[l.month].title
    }

    /// Each year once, at its first line; one that would sit on the previous label is left out.
    private func yearMarks(height: CGFloat, total: CGFloat) -> [(String, CGFloat)] {
        var out: [(String, CGFloat)] = [], last = ""
        for l in lines where l.row == nil {
            let year = months[l.month].year
            guard year != last else { continue }
            last = year
            let y = l.y / total * height
            if let prev = out.last, y - prev.1 < 16 { continue }
            out.append((year, y))
        }
        return out
    }
}

// MARK: - Viewer

/// A photo's page, laid out like a clip's: the photo on the left (a video plays there), what we
/// know about it on the right, the rest of its folder and look-alikes along the bottom.
/// ← → for the previous / next, Esc to close. A Live Photo plays with its sound while the mouse is over it.
struct PhotoViewer: View {
    @EnvironmentObject var engine: Engine
    let item: MediaItem
    let step: (Int) -> Void
    let close: () -> Void
    /// Another photo picked on the page (its folder, a look-alike).
    var open: (MediaItem) -> Void = { _ in }

    @State private var image: NSImage?
    @State private var player: AVPlayer?
    @State private var liveOn = false
    @State private var details: PhotoDetails?
    /// The face under the mouse (its box gets drawn, with the name under it).
    @State private var hoveredFace: FaceBox?
    @State private var downloading = false
    @State private var downloadProblem: String?
    @State private var pictureSize: CGSize = .zero
    @State private var copied = false
    @State private var newTag = ""
    @State private var saveFailed = false
    @State private var sharpening: String?   // the photo whose full-quality picture is still loading

    private var aspect: CGFloat {
        if let a = item.aspect, a > 0 { return a }
        if let s = image?.size, s.height > 0 { return s.width / s.height }
        return 3 / 2
    }

    var body: some View {
        // Exactly the window: the strips' long rows must scroll, not widen the page.
        GeometryReader { g in page.frame(width: g.size.width, height: g.size.height) }
    }

    private var page: some View {
        HStack(spacing: 0) {
            VStack(spacing: 16) {
                picture
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .overlay {
                        HStack {
                            arrow("chevron.left") { step(-1) }
                            Spacer()
                            arrow("chevron.right") { step(1) }
                        }
                    }
                if let d = details, d.folder.count > 1 {
                    strip(d.folderTotal > d.folder.count ? "From this folder (\(d.folderTotal))" : "From this folder",
                          d.folder, current: true)
                }
                if let d = details, !d.similar.isEmpty {
                    strip("Similar", d.similar, current: false)
                }
            }
            .padding(.leading, 28)
            .padding(.vertical, 20)

            panel
                .frame(width: 290)
                .padding(.horizontal, 24)
                .padding(.vertical, 20)
        }
        .background(Color.white)
        .overlay(alignment: .topLeading) {
            Button { close() } label: {
                Image(systemName: "chevron.left").font(.system(size: 14, weight: .medium))
                    .padding(8).background(.ultraThinMaterial, in: Circle())
            }
            .buttonStyle(.plain)
            .help("Back (Esc)")
            .padding(.leading, 38)
            .padding(.top, 30)
        }
        .task(id: "\(item.id)#\(engine.engineEpoch)") { await load() }
        .onDisappear { player?.pause() }
    }

    /// The photo at its own shape, rounded corners; a Live Photo's video over it on hover.
    private var picture: some View {
        ZStack {
            Color(white: 0.96)
            if let image {
                Image(nsImage: image).resizable().scaledToFit()
            }
            if let player, item.kind == .video {
                VideoPlayer(player: player)  // with controls, to move around in it
            } else if let player {
                VideoLayer(player: player).opacity(liveOn ? 1 : 0)
            }
        }
        .aspectRatio(aspect, contentMode: .fit)
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .contentShape(Rectangle())
        .onHover { inside in
            guard item.kind == .photo, item.live != nil else { return }
            inside ? playLive() : stopLive()
        }
        // A face under the mouse: a square around it and who it is (or "Unnamed").
        .onGeometryChange(for: CGSize.self) { $0.size } action: { pictureSize = $0 }
        .onContinuousHover { phase in
            switch phase {
            case .active(let p):
                let boxes = item.kind == .photo ? (details?.faceBoxes ?? []) : []
                let W = pictureSize.width, H = pictureSize.height
                let hit = boxes
                    .filter { p.x >= $0.x * W && p.x <= ($0.x + $0.w) * W && p.y >= $0.y * H && p.y <= ($0.y + $0.h) * H }
                    .min { $0.w * $0.h < $1.w * $1.h }  // the smallest when boxes overlap
                if hit != hoveredFace { hoveredFace = hit }
            case .ended:
                hoveredFace = nil
            }
        }
        .overlay(alignment: .topLeading) {
            if let f = hoveredFace { FaceHoverBox(face: f, size: pictureSize) }
        }
        .onChange(of: item.id) { hoveredFace = nil }
        .overlay(alignment: .topTrailing) {
            // Not the full quality yet: a small spinner until the sharp picture is in.
            if sharpening == item.id {
                ProgressView().controlSize(.small)
                    .padding(6)
                    .background(.ultraThinMaterial, in: Circle())
                    .padding(10)
                    .help("Loading the full-quality picture")
                    .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.2), value: sharpening == item.id)
        .overlay(alignment: .bottomLeading) {
            if item.live != nil && item.kind == .photo {
                Text("LIVE").font(.system(size: 10, weight: .semibold)).foregroundStyle(.white)
                    .padding(.horizontal, 6).padding(.vertical, 2)
                    .background(.black.opacity(0.35), in: Capsule())
                    .padding(10)
                    .opacity(liveOn ? 0 : 1)
            }
        }
    }

    private var panel: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    if let d = item.date {
                        Text(d.formatted(date: .long, time: .shortened)).font(.system(size: 15, weight: .medium))
                    }
                    if let place = details?.place, !place.isEmpty {
                        Text(place).font(.system(size: 13)).foregroundStyle(.primary.opacity(0.75))
                            .textSelection(.enabled)
                    }
                    Text(item.name).font(.system(size: 12)).foregroundStyle(.secondary).textSelection(.enabled)
                    if let cam = item.camera {
                        Text(cam).font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
                Spacer()
                if item.kind == .photo, let d = details {
                    Button { save(favorite: !d.favorite) } label: {
                        Image(systemName: d.favorite ? "heart.fill" : "heart")
                            .font(.system(size: 20))
                            .foregroundStyle(d.favorite ? Color.red : Color.secondary)
                    }
                    .buttonStyle(.plain)
                    .help(d.favorite ? "Remove from favorites" : "Add to favorites")
                }
                }

                if details != nil {
                    PlaceMap(gps: details?.gps, onNo: { scope in
                        let id = item.id
                        Task { if await engine.placeNo(id, scope: scope), item.id == id { details?.gps = nil } }
                    }, onSet: { c in
                        let id = item.id
                        Task {
                            guard await engine.placeSet(id, c), item.id == id else { return }
                            if let c { details?.gps = GPSPlace(lat: c.latitude, lon: c.longitude, mine: true) }
                            else { details?.gps = await engine.photoDetails(id)?.gps }
                        }
                    }, openPhoto: open)
                }

                FlowLayout(spacing: 8) {
                    if !Net.isRemote {  // another Mac's library: its files aren't on this Mac
                        Button(copied ? "Copied" : "Copy File") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.writeObjects([URL(fileURLWithPath: item.path) as NSURL])
                            copied = true
                            Task { try? await Task.sleep(for: .seconds(1.5)); copied = false }
                        }
                        Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: item.path)]) }
                        CopyToButton(file: URL(fileURLWithPath: item.path))
                    }
                    if item.kind == .photo {
                        Menu(downloading ? "Saving…" : "Download") {
                            ForEach(PhotoExport.allCases) { kind in
                                Button(kind.label) { Task { await download(kind) } }
                            }
                        }
                        .fixedSize()
                        .disabled(downloading)
                        .help("Save a copy to your Downloads folder")
                    }
                    if let hit = item.hit {
                        Button("Open Clip Page") { close(); engine.selected = hit }
                    }
                    Menu("Hide") { PhotoMenu(item: item) }
                        .fixedSize()
                }
                .controlSize(.small)
                if let downloadProblem {
                    Text(downloadProblem).font(.system(size: 11)).foregroundStyle(.red)
                }

                if item.kind == .photo {
                    if let d = details {
                        // Who's in it: click a face for that person's clips and photos.
                        if !d.people.isEmpty {
                            section("People") {
                                FlowLayout(spacing: 10) {
                                    ForEach(d.people) { p in
                                        Button { showPerson(p) } label: {
                                            HStack(spacing: 6) {
                                                PersonFace(url: URL(string: p.face, relativeTo: engine.base)!.absoluteURL)
                                                    .frame(width: 26, height: 26)
                                                    .clipShape(Circle())
                                                Text(p.name ?? "Unnamed").font(.system(size: 13))
                                                    .foregroundStyle(p.name == nil ? .secondary : .primary)
                                            }
                                            .padding(.leading, 3).padding(.trailing, 10).padding(.vertical, 3)
                                            .background(Capsule().fill(Color.black.opacity(0.05)))
                                        }
                                        .buttonStyle(.plain)
                                        .help("See \(p.name ?? "this person")'s clips and photos")
                                        .contextMenu {
                                            // A cat sorted wrong: right-click → "Not Milo".
                                            if p.id.hasPrefix("pet:"), let name = p.name {
                                                Button("Not \(name)") {
                                                    let id = item.id
                                                    Task {
                                                        if await engine.notThisPet(p, item: id), item.id == id {
                                                            withAnimation {
                                                                details?.people.removeAll { $0.id == p.id }
                                                                details?.faceBoxes.removeAll { $0.id == p.id }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        section("Your keywords") {
                            FlowLayout(spacing: 6) {
                                ForEach(d.tags, id: \.self) { t in
                                    Chip(text: t, strong: true) { save(tags: d.tags.filter { $0 != t }) }
                                }
                                TextField("Add…", text: $newTag)
                                    .textFieldStyle(.plain)
                                    .font(.system(size: 13))
                                    .frame(width: 110)
                                    .padding(.vertical, 4)
                                    .onSubmit {
                                        let t = newTag.trimmingCharacters(in: .whitespaces)
                                        newTag = ""
                                        if !t.isEmpty, !d.tags.contains(t) { save(tags: d.tags + [t]) }
                                    }
                            }
                        }
                        if saveFailed {
                            Text("Couldn't save: is the NAS connected?").font(.system(size: 12)).foregroundStyle(.red)
                        }
                        // × on a found keyword = it's wrong: hidden here, and this photo stops
                        // matching searches for it (undo under "Hidden for").
                        if !d.actions.isEmpty {
                            section("Actions") { chips(d.actions, hide: true) }
                        }
                        if !d.keywords.isEmpty {
                            section("In the picture") { chips(d.keywords, hide: true) }
                        }
                        if !d.nots.isEmpty {
                            section("Hidden for") {
                                FlowLayout(spacing: 6) {
                                    ForEach(d.nots, id: \.self) { n in
                                        Chip(text: n) { save(nots: d.nots.filter { $0 != n }) }
                                    }
                                }
                            }
                        }
                        if !d.described || !d.looked {
                            Text(!d.looked ? "Not analyzed yet: faces and keywords come with the nightly analysis."
                                           : "No keywords yet: the nightly analysis describes photos after the videos.")
                                .font(.system(size: 12)).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    } else {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    /// Keywords; click one to search for it, × (hide) when it's wrong.
    private func chips(_ list: [String], hide: Bool = false) -> some View {
        FlowLayout(spacing: 6) {
            ForEach(list, id: \.self) { k in
                Chip(text: k, remove: hide ? { if let d = details { save(nots: d.nots + [k]) } } : nil)
                    .contentShape(Capsule())
                    .onTapGesture { search(k) }
                    .help("Search for \"\(k)\"")
            }
        }
    }

    private func save(tags: [String]? = nil, favorite: Bool? = nil, nots: [String]? = nil) {
        let id = item.id
        Task {
            if let d = await engine.savePhoto(id, tags: tags, favorite: favorite, nots: nots) {
                if item.id == id { details = d }
                saveFailed = false
            } else {
                saveFailed = true
            }
        }
    }

    private func section<C: View>(_ title: String, @ViewBuilder content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                .textCase(.uppercase)
            content()
        }
    }

    /// A row of thumbnails under the photo; this one outlined (its folder).
    private func strip(_ title: String, _ items: [MediaItem], current: Bool) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary).textCase(.uppercase)
            ScrollViewReader { scroller in
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(spacing: 6) {
                        ForEach(items) { m in
                            AsyncThumb(url: m.thumbnail)
                                .frame(width: 84 * CGFloat(min(max(m.aspect ?? 1, 0.56), 1.8)), height: 84)
                                .clipShape(RoundedRectangle(cornerRadius: 6))
                                .overlay {
                                    if current && m.id == item.id {
                                        RoundedRectangle(cornerRadius: 6).strokeBorder(Color.accentColor, lineWidth: 2)
                                    }
                                }
                                .overlay(alignment: .bottomTrailing) {
                                    if m.kind == .video { DurationBadge(seconds: m.duration) }
                                }
                                .contentShape(Rectangle())
                                .onTapGesture { if m.id != item.id { open(m) } }
                                .contextMenu { PhotoMenu(item: m) }
                                .id(m.id)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .frame(height: 84)
                .onAppear { if current { scroller.scrollTo(item.id, anchor: .center) } }
                .onChange(of: item.id) { if current { scroller.scrollTo(item.id, anchor: .center) } }
            }
        }
    }

    private func arrow(_ symbol: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 15, weight: .semibold))
                .foregroundStyle(.primary.opacity(0.7))
                .frame(width: 30, height: 30)
                .background(.ultraThinMaterial, in: Circle())
                .padding(.horizontal, 10)
                .frame(maxHeight: .infinity)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private func showPerson(_ p: ClipPerson) {
        let q = p.name ?? "person:\(p.id)"
        engine.peopleReturn = (p.id, q)
        search(q)
    }

    /// Leaves the page (and Photos) for a search.
    private func search(_ q: String) {
        close()
        withAnimation(.easeInOut(duration: 0.25)) { engine.showPhotos = false }
        engine.requestedQuery = q
    }

    private func load() async {
        player?.pause()
        player = nil
        liveOn = false
        copied = false
        newTag = ""
        saveFailed = false
        image = Thumbs.cache.object(forKey: item.thumbnail as NSURL)  // at once, then sharp
        if item.kind == .photo {
            let id = item.id
            Task { let d = await engine.photoDetails(id); if item.id == id { details = d ?? PhotoDetails(described: true, looked: true) } }
        } else {
            details = nil
        }
        if item.kind == .video, let hit = item.hit {
            let (playerItem, _) = await hit.playerItem(lut: engine.filter(hit.lut))
            let p = AVPlayer(playerItem: playerItem)
            player = p
            p.play()
            return
        }
        // Sharper in steps, each shown as soon as it's there: the grid's thumbnail (at once), the
        // preview the camera put in the file (a RAW's is a JPEG; an iPhone's is full size, so that's
        // usually the end), then the whole picture decoded, only if the preview is too small.
        let id = item.id
        sharpening = id
        defer { if sharpening == id { sharpening = nil } }
        if image == nil, let thumb = await Thumbs.load(item.thumbnail), !Task.isCancelled { image = thumb }
        let path = item.path
        let screen = (NSScreen.main?.frame.size).map { max($0.width, $0.height) * (NSScreen.main?.backingScaleFactor ?? 2) } ?? 3000
        if engine.isRemote {
            // Another Mac's library: the picture as a JPEG it makes (HEIC and RAW developed there).
            if let full = await Thumbs.load(engine.photoURL(item.id, max: min(Int(screen), 4096))), !Task.isCancelled {
                image = full
            }
            return
        }
        let preview = await Self.read(path, size: Int(screen), decode: false)
        guard !Task.isCancelled else { return }
        if let preview, max(preview.size.width, preview.size.height) > max(image?.size.width ?? 0, image?.size.height ?? 0) {
            image = preview
        }
        if let preview, max(preview.size.width, preview.size.height) >= min(screen * 0.75, 2400) { return }
        let full = await Self.read(path, size: Int(screen), decode: true)
        guard !Task.isCancelled, let full else { return }
        image = full
    }

    /// The picture upright, at most `size` px. decode false: only the preview stored in the file
    /// (fast: a RAW isn't developed); true: the image itself (a 50 MP RAW takes seconds).
    private static func read(_ path: String, size: Int, decode: Bool) async -> NSImage? {
        await Task.detached(priority: .userInitiated) { () -> NSImage? in
            guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL,
                                                       [kCGImageSourceShouldCache: false] as CFDictionary) else { return nil }
            let opts: [CFString: Any] = [decode ? kCGImageSourceCreateThumbnailFromImageAlways : kCGImageSourceCreateThumbnailFromImageIfAbsent: true,
                                         kCGImageSourceCreateThumbnailWithTransform: true,
                                         kCGImageSourceThumbnailMaxPixelSize: size]
            guard let cg = CGImageSourceCreateThumbnailAtIndex(src, CGImageSourceGetPrimaryImageIndex(src), opts as CFDictionary) else { return nil }
            return NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
        }.value
    }

    /// Download → a copy in ~/Downloads, shown in the Finder.
    private func download(_ kind: PhotoExport) async {
        downloading = true
        downloadProblem = nil
        defer { downloading = false }
        do {
            let url = try await kind.save(item.path, id: item.id)
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } catch {
            downloadProblem = error.localizedDescription
        }
    }

    private func playLive() {
        guard let live = item.live else { return }
        if player == nil { player = AVPlayer(url: AppDelegate.engine.liveURL(photo: item.id, file: live)) }
        player?.seek(to: .zero)
        player?.play()
        withAnimation(.easeOut(duration: 0.2)) { liveOn = true }
    }

    private func stopLive() {
        player?.pause()
        withAnimation(.easeOut(duration: 0.3)) { liveOn = false }
    }
}

/// An AVPlayer shown fitted (the viewer), no controls: space and the mouse belong to the viewer.
private struct VideoLayer: NSViewRepresentable {
    let player: AVPlayer
    func makeNSView(context: Context) -> NSView {
        let v = NSView()
        let layer = AVPlayerLayer(player: player)
        layer.videoGravity = .resizeAspect
        v.layer = layer
        v.wantsLayer = true
        return v
    }
    func updateNSView(_ v: NSView, context: Context) { (v.layer as? AVPlayerLayer)?.player = player }
}


// MARK: - Hide

/// A photo's right-click menu (Photos grid and search): Show in Finder, and hide this camera's
/// photos for that day or some days, or, when a rule hides it, Show Again.
struct PhotoMenu: View {
    @EnvironmentObject var engine: Engine
    let item: MediaItem

    var body: some View {
        if !engine.isRemote {  // another Mac's library: its files aren't on this Mac
            Button("Copy File") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.writeObjects([URL(fileURLWithPath: item.path) as NSURL])
            }
            Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: item.path)]) }
            CopyToMenuItems(file: URL(fileURLWithPath: item.path))
        }
        if item.kind == .photo {
            Menu("Download") {
                ForEach(PhotoExport.allCases) { kind in
                    Button(kind.label) {
                        Task {
                            if let url = try? await kind.save(item.path, id: item.id) {
                                NSWorkspace.shared.activateFileViewerSelecting([url])
                            }
                        }
                    }
                }
            }
        }
        Divider()
        let covering = engine.hiddenRules.filter { $0.covers(item) }
        if !covering.isEmpty {
            ForEach(covering) { r in
                Button("Show Again: \(r.label)") { Task { await engine.removeHideRule(r.id) } }
            }
        } else if let cam = item.camera, let day = item.day {
            Button("Hide \(cam) Photos from \(HideRule.nice(day))…") {
                engine.hideRequest = HideRequest(camera: cam, from: day, to: day)
            }
            Button("Hide \(cam) Photos for Dates…") {
                engine.hideRequest = HideRequest(camera: cam, from: day, to: day, range: true)
            }
        } else {
            Button(item.camera == nil ? "Can't hide: the camera isn't known yet" : "Can't hide: no date") {}.disabled(true)
        }
    }
}

struct HideRequest: Identifiable {
    let id = UUID()
    let camera: String
    var from: String
    var to: String
    var range = false   // opened as "for dates": the end date is where to look first
}

/// The confirm sheet: the camera and days, with every photo and video that would be hidden.
struct HideSheet: View {
    @EnvironmentObject var engine: Engine
    @Environment(\.dismiss) private var dismiss
    let request: HideRequest
    @State private var from = Date()
    @State private var to = Date()
    @State private var items: [MediaItem]?
    @State private var saving = false

    private var fromDay: String { MediaItem.dayFormat.string(from: min(from, to)) }
    private var toDay: String { MediaItem.dayFormat.string(from: max(from, to)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Hide \(request.camera) photos").font(.system(size: 18, weight: .semibold))
            Text("They stay where they are: only left out of Photos and search. File → Show Only Hidden Photos lists them, and Show Again undoes it.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
            HStack(spacing: 12) {
                DatePicker("From", selection: $from, displayedComponents: .date)
                DatePicker("To", selection: $to, displayedComponents: .date)
                Spacer()
                if let items {
                    Text(items.count == 1 ? "1 item" : "\(items.count) items").foregroundStyle(.secondary)
                } else {
                    ProgressView().controlSize(.small)
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            ScrollView {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 96), spacing: 4)], spacing: 4) {
                    ForEach(items ?? []) { item in
                        AsyncThumb(url: item.thumbnail)
                            .frame(minWidth: 96, minHeight: 96)
                            .aspectRatio(1, contentMode: .fill)
                            .clipped()
                            .overlay(alignment: .bottomTrailing) {
                                if item.kind == .video { DurationBadge(seconds: item.duration) }
                            }
                    }
                }
            }
            .frame(minHeight: 320)
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button(items.map { "Hide \($0.count) Item\($0.count == 1 ? "" : "s")" } ?? "Hide") {
                    saving = true
                    Task {
                        _ = await engine.addHideRule(camera: request.camera, from: fromDay, to: toDay)
                        dismiss()
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(saving || (items?.isEmpty ?? true))
            }
        }
        .padding(20)
        .frame(width: 720, height: 600)
        .onAppear {
            from = MediaItem.dayFormat.date(from: request.from) ?? Date()
            to = MediaItem.dayFormat.date(from: request.to) ?? from
        }
        .task(id: "\(fromDay)|\(toDay)") {
            items = nil
            try? await Task.sleep(for: .milliseconds(250))  // dragging through dates: only the last
            guard !Task.isCancelled else { return }
            items = await engine.hidePreview(camera: request.camera, from: fromDay, to: toDay) ?? []
        }
    }
}

/// A thumbnail from the engine, through the shared thumbnail cache.
private struct AsyncThumb: View {
    let url: URL
    @State private var image: NSImage?
    var body: some View {
        ZStack {
            Color(white: 0.94)
            if let image { Image(nsImage: image).resizable().scaledToFill() }
        }
        .task(id: url) { image = await Thumbs.load(url) }
    }
}


/// The square around a face on the photo page, with the name (or "Unnamed") under it.
struct FaceHoverBox: View {
    let face: FaceBox
    let size: CGSize

    var body: some View {
        let rect = CGRect(x: face.x * size.width, y: face.y * size.height,
                          width: face.w * size.width, height: face.h * size.height)
        ZStack(alignment: .topLeading) {
            RoundedRectangle(cornerRadius: 4)
                .strokeBorder(Color.white, lineWidth: 2)
                .shadow(color: .black.opacity(0.5), radius: 2)
                .frame(width: rect.width, height: rect.height)
                .offset(x: rect.minX, y: rect.minY)
            Text(face.name ?? "Unnamed")
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.white)
                .padding(.horizontal, 7).padding(.vertical, 3)
                .background(.black.opacity(0.6), in: RoundedRectangle(cornerRadius: 5))
                .fixedSize()
                .frame(width: max(rect.width, 1), alignment: .center)
                .offset(x: rect.minX, y: min(rect.maxY + 4, size.height - 22))
        }
        .allowsHitTesting(false)
    }
}


/// Which months are being fetched (a reference, so changing it doesn't redraw the grid).
final class MonthLoading {
    var months = Set<String>()
}

/// The Photos grid's rows, kept until the layout they were made for changes.
private final class LineCache {
    private var key = ""
    private var lines: [Line] = []

    fileprivate func get(_ k: String, _ make: () -> [Line]) -> [Line] {
        if k != key { lines = make(); key = k }
        return lines
    }
}

/// Which grid lines are on screen (a reference: changing it doesn't redraw the grid).
final class OnScreenLines {
    var ids = Set<Int>()
}


/// [shoot or nil, how many] in a month, in grid order.
typealias ShootRun = (name: String?, count: Int)

enum ShootRuns {
    private static func file(_ kind: String) -> URL {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Video Finder", isDirectory: true)
        return dir.appendingPathComponent("shoots-\(kind).json")
    }

    private static func decode(_ data: Data) -> [String: [ShootRun]]? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let shoots = (obj["shoots"] as? [String: Any]) ?? (obj as? [String: Any]) else { return nil }
        var out: [String: [ShootRun]] = [:]
        for (month, v) in shoots {
            guard let runs = v as? [[Any]] else { continue }
            out[month] = runs.compactMap { r in
                guard r.count == 2, let n = r[1] as? Int else { return nil }
                return (r[0] as? String, n)
            }
        }
        return out
    }

    /// What was saved last time (empty when nothing is).
    static func saved(_ kind: String) -> [String: [ShootRun]] {
        (try? Data(contentsOf: file(kind))).flatMap(decode) ?? [:]
    }

    /// The engine's current runs, saved for next time.
    static func fetch(_ engine: Engine, kind: String) async -> [String: [ShootRun]]? {
        guard let data = await engine.get("api/media/shoots?kind=\(kind)"), let out = decode(data) else { return nil }
        try? data.write(to: file(kind), options: .atomic)
        return out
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
}
