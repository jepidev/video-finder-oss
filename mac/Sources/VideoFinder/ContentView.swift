import CoreImage
import SwiftUI

struct ContentView: View {
    @EnvironmentObject var engine: Engine
    @State private var query = ""
    @FocusState private var focused: Bool

    /// Thumbnail width; slider, ⌘+/⌘− (View menu) and pinch all change it. Remembered.
    @AppStorage(ThumbSize.key) private var thumbSize = ThumbSize.default
    @State private var pinchStart: Double?
    @State private var gridWidth: Double = 1200
    /// The shoot at the top of the results while scrolling ("lake trip" from a folder named
    /// 2025-07-01-lake-trip), shown next to the search options.
    @State private var topShoot: String?
    @State private var visibleRows = VisibleRows()
    @State private var gridHeight: Double = 800
    @State private var appearQueue = AppearQueue()
    @State private var showPeople = false
    @State private var mergingPerson: String?   // "Merge with…" open for this person id
    @State private var personBusy = false
    @State private var unmergingPerson: String?  // "Merged…" open for this person id
    /// A merged group opened from a person's Merged… list: Back returns to that list.
    @State private var groupReturn: (id: String, query: String)?

    /// Back from a person's clips (opened from People): the People list again, on that person.
    private func reopenPeople() {
        // Back from one merged group: the person's page again, with their Merged… list open.
        if let g = groupReturn {
            groupReturn = nil
            engine.peopleReturn = (g.id, g.query)
            query = g.query
            unmergingPerson = g.id
            return
        }
        if engine.peopleReturn != nil { showPeople = true }
    }

    /// Hide person (on their page): out of People, then back to the list.
    private func hidePerson(_ id: String) async {
        personBusy = true
        defer { personBusy = false }
        guard await engine.post("api/people/hide", ["ids": [id], "hidden": true]) != nil else { return }
        engine.peopleReturn = nil
        query = ""
        showPeople = true
    }

    /// Merge with… (on their page): pool them with the person picked, then show the result.
    private func mergePerson(_ id: String, into other: Person) async {
        personBusy = true
        defer { personBusy = false }
        guard let data = await engine.post("api/people/merge", ["ids": [other.id, id]]),
              let kept = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["id"] as? String
        else { return }
        let name = kept == other.id ? other.name : (query.hasPrefix("person:") ? nil : query)
        let q = name ?? "person:\(kept)"
        engine.peopleReturn = (kept, q)
        query = q
    }

    private var columns: [GridItem] { [GridItem(.adaptive(minimum: thumbSize), spacing: 10)] }
    private var smallColumns: [GridItem] { [GridItem(.adaptive(minimum: thumbSize * 0.65), spacing: 8)] }

    var body: some View {
        // The grid stays alive under the clip page, so Back returns to the same scroll position
        // with the tiles as they were (no fade replay).
        ZStack {
            search
                .offset(x: engine.selected == nil ? 0 : -80)   // shifts a little as the page covers it
                .opacity(engine.selected == nil && engine.timeline == nil && !engine.showPhotos && !engine.showMap ? 1 : 0)
                .allowsHitTesting(engine.selected == nil && engine.timeline == nil && !engine.showPhotos && !engine.showMap)
            // Photos and videos by date. Stays alive under a clip page, so Back returns to the same place.
            if engine.showPhotos {
                PhotosView()
                    .offset(x: engine.selected == nil ? 0 : -80)
                    .opacity(engine.selected == nil && engine.timeline == nil ? 1 : 0)
                    .allowsHitTesting(engine.selected == nil && engine.timeline == nil)
                    .transition(.opacity)
                    .zIndex(0.5)
            }
            // Photos and videos by place. Stays alive under a clip page, like Photos.
            if engine.showMap {
                MapPage()
                    .opacity(engine.selected == nil && engine.timeline == nil ? 1 : 0)
                    .allowsHitTesting(engine.selected == nil && engine.timeline == nil)
                    .transition(.opacity)
                    .zIndex(0.6)
            }
            // A photo opened from the search results.
            if let v = engine.viewingPhoto, !engine.showPhotos {
                SearchPhotoViewer(item: v)
                    .transition(.opacity)
                    .zIndex(0.7)
            }
            if let t = engine.timeline {
                TimelineView(data: t, engine: engine, at: engine.timelineStart)
                    .id("\(t.name)-\(engine.timelineVersion)")
                    .transition(.opacity)
                    .zIndex(1)
            }
            if let hit = engine.selected {
                DetailView(hit: hit, lut: engine.filter(hit.lut))
                    .background(Color.white)
                    .shadow(color: .black.opacity(0.12), radius: 18, x: -4)
                    .transition(.move(edge: .trailing))       // slides in from the right, out on Back
                    .zIndex(2)
            }

        }
        // What's still loading (the grid and search work as soon as the library is in): in the
        // title bar, right of the window's close / minimize / zoom buttons, so it never covers
        // or moves anything.
        .overlay(alignment: .topLeading) {
            if let text = engine.loadingText {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.mini)
                    Text(text).font(.system(size: 11)).foregroundStyle(.secondary)
                }
                .padding(.leading, 82)
                .frame(height: 28)  // the title bar's height: centred on the close / minimize / zoom buttons
                .ignoresSafeArea()
                .transition(.opacity)
                .allowsHitTesting(false)
            }
        }
        .animation(.easeInOut(duration: 0.3), value: engine.loadingText)
        // The NAS is overloaded: say so instead of looking frozen (what's loaded stays usable).
        .overlay(alignment: .bottom) {
            if let wait = engine.nasSlow {
                HStack(spacing: 8) {
                    Image(systemName: "externaldrive.badge.exclamationmark")
                    Text("The NAS is taking a long time to answer (\(Int(wait)) s). What's already loaded still works; new files and changes show up once it answers.")
                        .lineLimit(2)
                }
                .font(.system(size: 12))
                .foregroundStyle(.white)
                .padding(.horizontal, 14).padding(.vertical, 8)
                .background(.black.opacity(0.75), in: Capsule())
                .padding(.bottom, 18)
                .transition(.opacity)
                .allowsHitTesting(false)
            }
        }
        .animation(.easeInOut(duration: 0.3), value: engine.nasSlow == nil)
        .frame(minWidth: 800, minHeight: 500)
        .background(Color.white)
        .preferredColorScheme(.light)
        .sheet(item: $engine.hideRequest) { req in HideSheet(request: req).environmentObject(engine) }
        .alert("Can't hide", isPresented: Binding(get: { engine.hideProblem != nil }, set: { if !$0 { engine.hideProblem = nil } })) {
            Button("OK") {}
        } message: { Text(engine.hideProblem ?? "") }
        .modifier(PersonSheets(merging: $mergingPerson, unmerging: $unmergingPerson,
                               merge: { id, other in Task { await mergePerson(id, into: other) } },
                               refresh: { engine.search(query) },
                               openGroup: { gid in
                                   if let r = engine.peopleReturn { groupReturn = (r.id, r.query) }
                                   query = "group:\(gid)"
                               }))
        .sheet(isPresented: $showPeople, onDismiss: {
            // Closed with Done (not by opening someone): start fresh next time.
            if engine.requestedQuery == nil && query != engine.peopleReturn?.query { engine.peopleReturn = nil }
        }) { PeopleView(cached: engine.peopleCache, cachedWithHidden: engine.peopleCacheWithHidden, hiddenCount: engine.peopleHiddenCount).environmentObject(engine) }
        // Typing a different search: Back no longer leads to the People list.
        .onChange(of: query) {
            if let r = engine.peopleReturn, !query.isEmpty, query != r.query, !query.hasPrefix("group:") {
                engine.peopleReturn = nil; engine.peopleSpot = nil
            }
            // Typing something else: Back no longer leads to the Merged… list.
            if let g = groupReturn, !query.isEmpty, !query.hasPrefix("group:"), query != g.query { groupReturn = nil }
        }
        .onAppear {
            focused = true
        }
        // Results found before the engine finished loading.
        .onChange(of: engine.ready) { engine.search(query) }
        .onChange(of: engine.selected) { focused = engine.selected == nil && engine.timeline == nil && !engine.showPhotos }
        .onChange(of: engine.showPhotos) { focused = !engine.showPhotos }  // Escape = back while a clip is open
        .onChange(of: engine.showMap) { focused = !engine.showMap }
        .onChange(of: engine.requestedQuery) {
            if let q = engine.requestedQuery {
                query = q
                engine.requestedQuery = nil
            }
        }
        .alert("Not accurate?", isPresented: Binding(
            get: { engine.pendingReject != nil }, set: { if !$0 { engine.pendingReject = nil } }
        ), presenting: engine.pendingReject) { p in
            Button("Remove from “\(p.search)”", role: .destructive) { Task { await engine.reject(p) } }
            Button("Cancel", role: .cancel) {}
        } message: { p in
            Text(rejectMessage(p))
        }
    }

    private func header(_ title: String, first: Bool) -> some View {
        HStack(spacing: 10) {
            Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary)
                .textCase(.uppercase)
            Rectangle().fill(Color.black.opacity(0.08)).frame(height: 1)
        }
        .padding(.horizontal, 44)
        .padding(.top, first ? 0 : 22)
        .padding(.bottom, 12)
    }

    /// Justified rows, as in Google Photos: each clip keeps its own shape (from its thumbnail),
    /// and each row is scaled so it fills the width exactly. The size slider sets the row height.
    /// The home page: as many full rows of the random clips as fit the window, no scrolling.
    /// Always the start of the same list, so a resize keeps what's there and adds or drops rows.
    private var homeHits: [Hit] {
        let spacing = 10.0
        let rows = JustifiedRows.make(engine.random, width: gridWidth - 88, height: thumbSize * 9 / 16, spacing: spacing)
        var used = 0.0, out: [Hit] = []
        let room = gridHeight - 12  // a little air at the bottom
        for (i, row) in rows.enumerated() {
            // Only full rows (the list's last one keeps its own height and doesn't fill the width).
            if i == rows.count - 1 && rows.count > 1 && row.items.count < 3 { break }
            let h = row.height + (out.isEmpty ? 0 : spacing)
            if used + h > room { break }
            used += h
            out += row.items.map(\.hit)
        }
        return out
    }

    /// Every clip shown, in the order shown: what the clip page's ‹ › step through.
    private var browseList: (title: String?, hits: [Hit]) {
        let q = query.trimmingCharacters(in: .whitespaces)
        if q.isEmpty { return engine.collection != nil ? (engine.collection, engine.hits) : (nil, homeHits) }
        let h = engine.hits
        return ("“\(q)”", h.filter(\.isMatch) + h.filter { !$0.isMatch && $0.isSaid }
                    + h.filter { !$0.isMatch && !$0.isSaid } + engine.maybe)
    }

    private func grid(_ hits: [Hit], columns: [GridItem], startRow: Int = 0, onConfirm: ((Hit) -> Void)? = nil,
                      height: Double? = nil, spacing: Double = 10) -> some View {
        let rows = JustifiedRows.make(hits, width: gridWidth - 88, height: height ?? thumbSize * 9 / 16, spacing: spacing)
        return LazyVStack(alignment: .leading, spacing: spacing) {
            // Each row is known by its first clip ("row-<id>"): the date scrubber jumps to rows the
            // lazy list hasn't built yet (a clip inside an unbuilt row can't be found).
            ForEach(Array(rows.enumerated()), id: \.element.rowID) { r, row in
                let order = startRow + r
                let shoots = row.items.map { Shoot.name(of: $0.hit.path) }
                HStack(spacing: spacing) {
                    ForEach(row.items, id: \.hit.id) { item in
                        Group {
                            if item.hit.isPhoto, let m = engine.photoByID[item.hit.id] {
                                PhotoTile(item: m)
                                    .clipShape(RoundedRectangle(cornerRadius: 6))
                                    .contentShape(Rectangle())
                                    .onTapGesture { withAnimation(.easeOut(duration: 0.2)) { engine.viewingPhoto = m } }
                            } else {
                                ClipCell(hit: item.hit, lut: engine.filter(item.hit.lut),
                                         onConfirm: onConfirm.map { f in { f(item.hit) } }, aspect: item.aspect,
                                         browse: { browseList })
                            }
                        }
                        .frame(width: item.aspect * row.height, height: row.height)
                        .clipped()
                        .id(item.hit.id)  // Open Folder scrolls to the clip it came from
                        .appearIn(id: item.hit.id, row: startRow + r, queue: appearQueue)
                    }
                }
                // Which rows are on screen: the topmost one names the shoot in the options row.
                .onScrollVisibilityChange(threshold: 0.4) { visible in
                    let shoot = visibleRows.update(order, visible ? shoots : nil)
                    if shoot != topShoot { withAnimation(.easeOut(duration: 0.15)) { topShoot = shoot } }
                }
                // A jump (the date scrubber) unloads rows without saying they left the screen.
                .onDisappear {
                    let shoot = visibleRows.update(order, nil)
                    if shoot != topShoot { withAnimation(.easeOut(duration: 0.15)) { topShoot = shoot } }
                }
            }
        }
        .padding(.horizontal, 44)
    }

    /// With Newest first: one mark per row of the biggest section (its first clip or photo and
    /// that one's date), for the date scrubber. Each section is sorted on its own, so the scrubber
    /// follows the one that holds most of the results.
    private func scrubMarks() -> [DateScrubber.Mark] {
        guard engine.newestFirst, !query.trimmingCharacters(in: .whitespaces).isEmpty else { return [] }
        let matches = mixedMatches
        let said = engine.hits.filter { !$0.isMatch && $0.isSaid }
        let similar = engine.hits.filter { !$0.isMatch && !$0.isSaid }
        let biggest = [matches, said, similar].max { $0.count < $1.count } ?? []
        let rows = JustifiedRows.make(biggest, width: gridWidth - 88, height: thumbSize * 9 / 16, spacing: 10)
        return rows.compactMap { r in r.items.first.map { DateScrubber.Mark(id: r.rowID, date: $0.hit.date, shoot: Shoot.name(of: $0.hit.path)) } }
    }

    /// The clips that match and the photos that match, in one list: newest first by date, else
    /// woven together by rank (a photo ranked 10th of 100 sits by the clip ranked 10th of 100).
    private var mixedMatches: [Hit] {
        let clips = engine.hits.filter(\.isMatch)
        let photos = engine.photoHits.map(engine.photoHit)
        if photos.isEmpty { return clips }
        if clips.isEmpty { return photos }
        if engine.newestFirst {
            return (clips + photos).enumerated().sorted { a, b in
                switch (a.element.date, b.element.date) {
                case let (x?, y?): return x != y ? x > y : a.offset < b.offset
                case (nil, nil): return a.offset < b.offset
                case (nil, _): return false
                case (_, nil): return true
                }
            }.map(\.element)
        }
        let a = clips.enumerated().map { (Double($0.offset) / Double(clips.count), 0, $0.element) }
        let b = photos.enumerated().map { (Double($0.offset) / Double(photos.count), 1, $0.element) }
        return (a + b).sorted { ($0.0, $0.1) < ($1.0, $1.1) }.map(\.2)
    }

    /// How many tiles fit in a row (same rule as the adaptive grid).
    private func perRow(_ minWidth: Double, spacing: Double) -> Int {
        max(1, Int((gridWidth - 88 + spacing) / (minWidth + spacing)))
    }

    private func rows(_ count: Int) -> Int {
        // About how many rows `count` clips take (the fade-in only needs the row order).
        let n = perRow(thumbSize, spacing: 10)
        return (count + n - 1) / n
    }

    private func rejectMessage(_ p: RejectPreview) -> String {
        var lines = ["\(p.name) won't show up for “\(p.search)” anymore."]
        if !p.removeTags.isEmpty { lines.append("Your keywords removed: \(p.removeTags.joined(separator: ", "))") }
        if !p.hideFound.isEmpty { lines.append("Found keywords hidden: \(p.hideFound.joined(separator: ", "))") }
        lines.append("You can undo this on the clip's page.")
        return lines.joined(separator: "\n\n")
    }

    private var search: some View {
        VStack(spacing: 0) {
            HStack {
                TextField("What are you searching for?", text: $query)
                    .textFieldStyle(.plain)
                    .font(.system(size: 30, weight: .light))
                    .foregroundStyle(.black)
                    .focused($focused)
                    .onChange(of: query) {
                        if !query.isEmpty { engine.collection = nil }  // typing leaves Claude's list
                        engine.search(query)
                    }
                    .onKeyPress(.escape) {
                        query = ""
                        reopenPeople()
                        return .handled
                    }
                if !engine.ready || engine.searching {
                    ProgressView().controlSize(.small)  // engine still loading its models, or searching
                }
                Button { withAnimation(.easeInOut(duration: 0.25)) { engine.showPhotos = true } } label: {
                    Image(systemName: "photo.on.rectangle").font(.system(size: 15)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .help("Photos: everything by date, newest first")
                Button { withAnimation(.easeInOut(duration: 0.25)) { engine.showMap = true } } label: {
                    Image(systemName: "map").font(.system(size: 15)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .help("Map: photos and videos by place")
                Button { showPeople = true } label: {
                    Image(systemName: "person.2").font(.system(size: 15)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .help("People: name the faces found in your footage")
                // Same place and size as on the Photos grid: right of the title, left of the tile size.
                if !query.trimmingCharacters(in: .whitespaces).isEmpty {
                    Picker("", selection: $engine.searchKind) {
                        ForEach(PhotoFilter.picker, id: \.rawValue) { Text($0.label).tag($0.rawValue) }
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .frame(width: 320)
                    .padding(.leading, 8)
                    .padding(.trailing, 8)  // the grid's 16 pt gap before the tile size
                }
                if !engine.hits.isEmpty || !engine.maybe.isEmpty || !query.trimmingCharacters(in: .whitespaces).isEmpty {
                    HStack(spacing: 6) {
                        Image(systemName: "square.grid.3x3").font(.system(size: 10))
                        Slider(value: $thumbSize, in: ThumbSize.range).frame(width: 90).controlSize(.mini)
                        Image(systemName: "square").font(.system(size: 13))
                    }
                    .foregroundStyle(.tertiary)
                    .tint(.gray)
                }
            }
            // Back = clear the search. Sits in the margin so the text doesn't move.
            .overlay(alignment: .leading) {
                if !query.isEmpty || engine.collection != nil {
                    Button {
                        query = ""
                        engine.collection = nil
                        focused = true
                        reopenPeople()
                    } label: {
                        Image(systemName: "chevron.left").font(.system(size: 17, weight: .regular))
                            .foregroundStyle(.secondary)
                            .frame(width: 28, height: 36)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .offset(x: -32)
                }
            }
            .padding(.horizontal, 44)
            .padding(.top, 36)
            .padding(.bottom, 24)

            // Search options: newest first, and (when some photos are hidden) show those too.
            if !query.trimmingCharacters(in: .whitespaces).isEmpty {
                HStack(spacing: 18) {
                    Toggle("Newest first", isOn: $engine.newestFirst)
                        .toggleStyle(.checkbox)
                    if !engine.hiddenRules.isEmpty {
                        Toggle("Include hidden photos", isOn: $engine.includeHidden)
                            .toggleStyle(.checkbox)
                    }
                    if let shoot = topShoot {
                        Label(shoot, systemImage: "folder")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 8).padding(.vertical, 2)
                            .background(Color.black.opacity(0.05), in: Capsule())
                            .lineLimit(1)
                            .transition(.opacity)
                            .help("The shoot you're looking at (from its folder's name)")
                    }
                    Spacer()
                    // A person's page (opened from People): fix the group right here.
                    if let r = engine.peopleReturn, r.query == query {
                        if personBusy { ProgressView().controlSize(.mini) }
                        Button("Merged…") { unmergingPerson = r.id }
                            .help("The groups merged into this person: unmerge a wrong one")
                        Button("Merge with…") { mergingPerson = r.id }
                            .help("They're the same person as someone else: pick who")
                        Button("Hide person") { Task { await hidePerson(r.id) } }
                            .help("Leave them out of People (strangers, guests). Their name still searches.")
                    }
                }
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 44)
                .padding(.top, -14)
                .padding(.bottom, 12)
            }

            ScrollViewReader { scroller in
            ZStack(alignment: .trailing) {
            ScrollView {
              VStack(spacing: 0) {
                Color.clear.frame(height: 0).id("top")
                // Nothing typed yet: a random handful of clips, new each time the app opens.
                let typed = !query.trimmingCharacters(in: .whitespaces).isEmpty
                if !typed, let title = engine.collection {
                    // A list Claude sent: its clips, each at its moment.
                    header(title, first: true)
                    grid(engine.hits, columns: columns)
                } else if !typed {
                    grid(homeHits, columns: columns)
                }
                let matches = typed ? mixedMatches : []  // clips and photos together
                let said = typed ? engine.hits.filter { !$0.isMatch && $0.isSaid } : []
                let similar = typed ? engine.hits.filter { !$0.isMatch && !$0.isSaid } : []
                let labelled = [matches, said, similar, engine.maybe].filter { !$0.isEmpty }.count > 1
                // 1. A description / your keyword says it  2. only looks like it  3. weaker
                if !matches.isEmpty {
                    if labelled { header("Matches", first: true) }
                    grid(matches, columns: columns)
                }
                // Found through what's said in the clip (transcripts), kept apart from what's seen.
                if !said.isEmpty {
                    if labelled { header("Said in the video", first: matches.isEmpty) }
                    grid(said, columns: columns, startRow: rows(matches.count))
                }
                if !similar.isEmpty {
                    if labelled && !(matches.isEmpty && said.isEmpty) {
                        header(matches.isEmpty && said.isEmpty ? "Videos" : "Looks similar", first: false)
                    }
                    grid(similar, columns: columns, startRow: rows(matches.count + said.count))
                }
                if typed && !engine.maybe.isEmpty {
                    header("Maybe", first: engine.hits.isEmpty)
                    grid(engine.maybe, columns: smallColumns, startRow: rows(engine.hits.count),
                         onConfirm: { hit in Task { await engine.confirm(hit) } },
                         height: thumbSize * 0.65 * 9 / 16, spacing: 8)
                }
                Spacer(minLength: 44)
              }
              .id(engine.resultsVersion)  // a new search animates in again
              .onChange(of: engine.resultsVersion) {
                  appearQueue.reset()
                  visibleRows = VisibleRows()
                  topShoot = nil
                  if let f = engine.focus {
                      // Open Folder: on the clip it was opened from, once the grid is laid out.
                      engine.focus = nil
                      DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { scroller.scrollTo(f, anchor: .center) }
                  } else {
                      scroller.scrollTo("top", anchor: .top)  // new results start at the top
                  }
              }
            }
            // Newest first with lots of results: years down the right edge, click or drag to jump.
            // A layer of its own next to the scroll view (like the Photos page): as an overlay on
            // the scroll view, clicks went to the scroll view instead.
            let marks = scrubMarks()
            if marks.count >= 12 {
                DateScrubber(marks: marks) { id in scroller.scrollTo(id, anchor: .top) }
                    .frame(width: 34)
                    .padding(.trailing, 8)
                    .padding(.vertical, 6)
                    .transition(.opacity)
                    .zIndex(1)
            }
            }
            }
            // The home page fits the window: nothing to scroll.
            .scrollDisabled(query.trimmingCharacters(in: .whitespaces).isEmpty && engine.collection == nil)
            .background(GeometryReader { g in
                Color.clear.onAppear { gridWidth = g.size.width; gridHeight = g.size.height }
                    .onChange(of: g.size) { gridWidth = g.size.width; gridHeight = g.size.height }
            })
            // Pinch on the trackpad to resize the grid.
            .simultaneousGesture(MagnifyGesture()
                .onChanged { v in
                    let start = pinchStart ?? thumbSize
                    pinchStart = start
                    thumbSize = ThumbSize.clamp(start * v.magnification)
                }
                .onEnded { _ in pinchStart = nil })
        }
    }
}

enum ThumbSize {
    static let key = "thumbSize"
    static let `default` = 260.0
    static let range = 140.0...640.0
    static func clamp(_ v: Double) -> Double { min(max(v, range.lowerBound), range.upperBound) }
}

/// Results ease in one after the other in grid order. Inside each tile the fade sweeps from left
/// to right (a soft edge crossing the thumbnail), no movement.
enum AppearTiming {
    static let duration = 0.75  // each tile
    static let stagger = 0.08   // between tiles of a row
}

/// Hands out start times as tiles become visible: one after the other along a row, and a new row
/// only once the row above has finished. Shared by all tiles of the current results.
final class AppearQueue {
    private var lastStart = Date.distantPast
    private var lastRow = -1
    /// When these results came in: only the first screen fades in one row after the other.
    /// After that, tiles show the moment they scroll in (a queue there trails the scroll).
    private var resetAt = Date()

    /// Still revealing the first screen of these results.
    var revealing: Bool { Date().timeIntervalSince(resetAt) < 1.0 }
    /// Tiles that already faded in for these results: the lazy grid rebuilds tiles that scrolled
    /// far away, and they come back as they were instead of fading in again.
    var shown = Set<String>()

    func reset() {
        lastStart = .distantPast
        lastRow = -1
        shown = []
        resetAt = Date()
    }

    /// Seconds to wait before this tile starts.
    func delay(row: Int) -> Double {
        let now = Date()
        let start: Date
        if row == lastRow {
            start = max(now, lastStart.addingTimeInterval(AppearTiming.stagger))
        } else if row > lastRow {
            start = max(now, lastStart.addingTimeInterval(AppearTiming.duration))  // row above done
        } else {
            start = now  // scrolling back up
        }
        lastStart = start
        lastRow = max(lastRow, row)
        return start.timeIntervalSince(now)
    }
}

/// Starts when the tile actually scrolls into view: the grid builds tiles a little before they
/// are visible, so starting on creation would play the animation off-screen.
private struct AppearIn: ViewModifier {
    let id: String
    let row: Int
    let queue: AppearQueue
    @State private var progress: Double = 0
    @State private var started = false

    func body(content: Content) -> some View {
        content
            .opacity(progress)
            .onAppear {
                if queue.shown.contains(id) { started = true; progress = 1 }  // already seen: no replay
            }
            .onScrollVisibilityChange(threshold: 0.05) { visible in
                guard visible, !started else { return }
                started = true
                queue.shown.insert(id)
                if queue.revealing {
                    withAnimation(.easeInOut(duration: AppearTiming.duration).delay(queue.delay(row: row))) { progress = 1 }
                } else {
                    progress = 1  // scrolling: there at once, no waiting behind other rows
                }
            }
    }
}

extension View {
    func appearIn(id: String, row: Int, queue: AppearQueue) -> some View {
        modifier(AppearIn(id: id, row: row, queue: queue))
    }
}

/// Google Photos-style rows: clips at their own aspect ratio, each full row scaled to the width.
enum JustifiedRows {
    struct Item { let hit: Hit; let aspect: CGFloat }
    struct Row {
        var items: [Item]; var height: CGFloat
        /// "row-<first clip id>": what the date scrubber scrolls to.
        var rowID: String { "row-" + (items.first?.hit.id ?? "") }
    }

    /// The clip's shape from its thumbnail (loaded before results show), else 16:9.
    static func aspect(_ hit: Hit) -> CGFloat {
        if let a = hit.aspect, a > 0 { return min(max(a, 0.45), 2.6) }
        guard let img = Thumbs.cache.object(forKey: hit.thumbnail as NSURL), img.size.height > 0 else { return 16 / 9 }
        return min(max(img.size.width / img.size.height, 0.45), 2.6)  // panoramas and tall strips stay usable
    }

    static func make(_ hits: [Hit], width: CGFloat, height: CGFloat, spacing: CGFloat) -> [Row] {
        guard width > 50 else { return [] }
        var rows: [Row] = [], current: [Item] = [], sum: CGFloat = 0
        for hit in hits {
            let item = Item(hit: hit, aspect: aspect(hit))
            current.append(item)
            sum += item.aspect
            let gaps = spacing * CGFloat(current.count - 1)
            if sum * height + gaps >= width {
                rows.append(Row(items: current, height: (width - gaps) / sum))
                current = []; sum = 0
            }
        }
        // The last row keeps the chosen height instead of stretching a few clips across.
        if !current.isEmpty { rows.append(Row(items: current, height: height)) }
        return rows
    }
}


/// The full-screen viewer over the search: ← → move through the search's photos, Esc closes.
private struct SearchPhotoViewer: View {
    @EnvironmentObject var engine: Engine
    let item: MediaItem
    @FocusState private var focused: Bool

    var body: some View {
        PhotoViewer(item: item, step: step, close: close, open: { engine.viewingPhoto = $0 })
            .focusable()
            .focusEffectDisabled()
            .focused($focused)
            .onKeyPress(.escape) { close(); return .handled }
            .onKeyPress(.leftArrow) { step(-1); return .handled }
            .onKeyPress(.rightArrow) { step(1); return .handled }
            .onAppear { focused = true }
    }

    private func step(_ by: Int) {
        let list = engine.photoHits
        guard let i = list.firstIndex(of: item), list.indices.contains(i + by) else { return }
        engine.viewingPhoto = list[i + by]
    }

    private func close() {
        withAnimation(.easeOut(duration: 0.2)) { engine.viewingPhoto = nil }
    }
}


/// The search's right edge with Newest first: the years where they start, a month bubble that
/// follows the mouse, click or drag to jump there. Marks are rows, newest at the top.
struct DateScrubber: View {
    struct Mark {
        let id: String; let date: Date?
        var shoot: String? = nil  // "Beach Day", from the folder's name, under the month
    }
    let marks: [Mark]
    let jump: (String) -> Void

    @State private var hover: CGFloat?
    @State private var dragging = false
    @State private var lastJump: String?

    private static let month: DateFormatter = { let f = DateFormatter(); f.dateFormat = "MMMM yyyy"; return f }()

    var body: some View {
        GeometryReader { g in
            let h = max(g.size.height - 24, 1)
            ZStack(alignment: .topTrailing) {
                ForEach(yearMarks(height: h), id: \.0) { year, y in
                    Text(year)
                        .font(.system(size: 10, weight: .medium).monospacedDigit())
                        .foregroundStyle(.black.opacity(0.35))
                        .position(x: g.size.width / 2, y: y + 12)
                }
                if let y = hover {
                    let m = marks[index(at: y, height: h)]
                    VStack(alignment: .trailing, spacing: 1) {
                        Text(label(at: y, height: h))
                            .font(.system(size: 12, weight: .medium))
                        if let shoot = m.shoot {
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
                    let id = marks[index(at: v.location.y - 12, height: h)].id
                    if id != lastJump { lastJump = id; jump(id) }
                }
                .onEnded { _ in dragging = false; lastJump = nil })
        }
    }

    private func index(at y: CGFloat, height: CGFloat) -> Int {
        min(max(Int(y / height * CGFloat(marks.count)), 0), marks.count - 1)
    }

    private func label(at y: CGFloat, height: CGFloat) -> String {
        marks[index(at: y, height: height)].date.map { Self.month.string(from: $0) } ?? "No date"
    }

    /// Each year once, where its rows start; one that would sit on the previous label is left out.
    private func yearMarks(height: CGFloat) -> [(String, CGFloat)] {
        var out: [(String, CGFloat)] = [], last = ""
        for (i, m) in marks.enumerated() {
            guard let d = m.date else { continue }  // a clip without a date: no label
            let year = String(Calendar.current.component(.year, from: d))
            guard year != last else { continue }
            last = year
            let y = CGFloat(i) / CGFloat(marks.count) * height
            if let prev = out.last, y - prev.1 < 16 { continue }
            out.append((year, y))
        }
        return out
    }
}

/// A person id as a sheet item.
private struct PersonID: Identifiable { let id: String }

/// The person page's sheets: Merge with… and Merged… (kept apart so ContentView type-checks).
private struct PersonSheets: ViewModifier {
    @Binding var merging: String?
    @Binding var unmerging: String?
    let merge: (String, Person) -> Void
    let refresh: () -> Void
    let openGroup: (String) -> Void
    @EnvironmentObject var engine: Engine

    func body(content: Content) -> some View {
        content
            .sheet(item: Binding(get: { merging.map { PersonID(id: $0) } }, set: { merging = $0?.id })) { p in
                PersonPicker(current: p.id) { other in merge(p.id, other) }
                    .environmentObject(engine)
            }
            .sheet(item: Binding(get: { unmerging.map { PersonID(id: $0) } }, set: { unmerging = $0?.id })) { p in
                MergedGroupsSheet(personID: p.id, onChange: refresh, onOpen: openGroup)
                    .environmentObject(engine)
            }
    }
}


/// The rows on screen and the shoot of each file in them. The label is the shoot most of the
/// files on screen come from (more than half of them); none when no shoot is the majority.
final class VisibleRows {
    private var rows: [Int: [String?]] = [:]

    /// shoots nil = the row left the screen. Returns the majority shoot, or nil.
    func update(_ order: Int, _ shoots: [String?]?) -> String? {
        rows[order] = shoots
        var count: [String: Int] = [:], total = 0
        for files in rows.values {
            for s in files {
                total += 1
                if let s { count[s, default: 0] += 1 }
            }
        }
        guard let best = count.max(by: { $0.value < $1.value }), best.value * 2 > total else { return nil }
        return best.key
    }
}

/// A shoot's name from its folder: "2025-07-01-lake-trip" → "lake trip" (the nearest
/// dated folder above the file, so a camera subfolder like "videos" or "a6700" is skipped).
enum Shoot {
    private static let rx = try! NSRegularExpression(pattern: #"^\d{4}-\d{2}(?:-\d{2})?[ _-]+(.+)$"#)

    private static var cache: [String: String?] = [:]

    static func name(of path: String) -> String? {
        let folder = (path as NSString).deletingLastPathComponent
        if let hit = cache[folder] { return hit }
        let out = find(path)
        cache[folder] = out
        return out
    }

    private static func find(_ path: String) -> String? {
        for part in (path as NSString).deletingLastPathComponent.split(separator: "/").reversed() {
            let s = String(part)
            let range = NSRange(s.startIndex..., in: s)
            if let m = rx.firstMatch(in: s, range: range), let r = Range(m.range(at: 1), in: s) {
                let name = s[r].replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: "_", with: " ")
                    .trimmingCharacters(in: .whitespaces)
                // "2014-12-25" reads as "2014-12" + "25": a name needs a letter, a date alone isn't one.
                guard name.contains(where: \.isLetter) else { continue }
                // "beach day" → "Beach Day" (words already capitalized stay as they are)
                let nice = name.split(separator: " ").map { w in w.prefix(1).uppercased() + w.dropFirst() }.joined(separator: " ")
                return nice.isEmpty ? nil : nice
            }
        }
        return nil
    }
}
