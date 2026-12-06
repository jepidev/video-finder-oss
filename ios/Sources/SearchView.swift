import SwiftUI

struct SearchView: View {
    @Environment(AppModel.self) private var app
    @FocusState private var focused: Bool
    @State private var appearQueue = AppearQueue()
    @State private var edgeDrag: CGFloat = 0  // swipe from the left edge = back to the start
    @State private var showPeople = false
    @State private var showBackup = false
    @State private var showPhotos = false
    @State private var gridWidth: CGFloat = UIScreen.main.bounds.width  // for the justified rows
    @State private var showAllPhotos = false
    @State private var viewing: ViewerStart?   // a matching photo, full screen
    @AppStorage("photoColumns") private var photoColumns = 3  // as in the Photos grid

    // Two equal columns: rows (and the row-by-row fade-in) always hold two tiles.
    private let perRow = 2
    private let columns = Array(repeating: GridItem(.flexible(), spacing: 10, alignment: .top), count: 2)

    var body: some View {
        @Bindable var app = app
        @Bindable var search = app.search
        NavigationStack(path: $app.path) {
            VStack(spacing: 0) {
                field($search.query)
                if !search.suggestions.isEmpty {
                    suggestions(search.suggestions)
                }
                if !search.askMode && app.status == .ready {
                    FilterBar().padding(.bottom, 12)
                }
                // The Photos page's switch, in the same place under the top of the page.
                if !search.askMode && search.active && search.folderView == nil {
                    Picker("Show", selection: $search.kind) {
                        Text("All").tag("all")
                        Text("Photos").tag("photo")
                        Text("Videos").tag("video")
                        Text("Screenshots").tag("screenshot")  // and screen recordings
                    }
                    .pickerStyle(.segmented)
                    .padding(.horizontal, 20)
                    .padding(.bottom, 10)
                }
                ScrollViewReader { scroller in
                    ScrollView {
                        VStack(spacing: 0) {
                            Color.clear.frame(height: 0).id("top")
                            results
                            Spacer(minLength: 32)
                        }
                        .background(GeometryReader { g in
                            Color.clear.onAppear { gridWidth = g.size.width }
                                .onChange(of: g.size.width) { gridWidth = g.size.width }
                        })
                        .id(search.version)  // a new set of results fades in again
                        .onChange(of: search.version) {
                            appearQueue.reset()
                            showAllPhotos = false
                            if let f = search.focus {
                                // Open Folder: on the clip it was opened from, once the grid is laid out.
                                search.focus = nil
                                DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { scroller.scrollTo(f, anchor: .center) }
                            } else {
                                scroller.scrollTo("top", anchor: .top)
                            }
                        }
                    }
                    .scrollDismissesKeyboard(.immediately)
                }
            }
            .offset(x: edgeDrag)
            .background(Color.white)
            // As the Mac's back button: a swipe from the left edge clears the words and filters.
            .simultaneousGesture(
                DragGesture(minimumDistance: 12, coordinateSpace: .global)
                    .onChanged { v in
                        guard search.active, v.startLocation.x < 28, v.translation.width > 0,
                              abs(v.translation.height) < 80 else { return }
                        edgeDrag = min(v.translation.width * 0.35, 60)
                    }
                    .onEnded { v in
                        let back = search.active && v.startLocation.x < 28 && v.translation.width > 70
                            && abs(v.translation.height) < 80
                        withAnimation(.easeOut(duration: 0.2)) { edgeDrag = 0 }
                        if back {
                            focused = false
                            search.clearAll()
                        }
                    }
            )
            .toolbar(.hidden, for: .navigationBar)
            .navigationDestination(for: Hit.self) { ClipView(hit: $0) }
        }
        .sheet(isPresented: $showBackup) {
            BackupView()
                .presentationDetents([.large])
                .presentationDragIndicator(.visible)
        }
        .fullScreenCover(item: $viewing) { start in
            PhotoViewer(items: start.items, current: start.id) { hit in
                viewing = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { app.path.append(hit) }
            }
            .environment(app)
        }
        .fullScreenCover(isPresented: $showPhotos) {
            PhotosView().environment(app)
        }
        .sheet(isPresented: $showPeople) {
            PeopleView()
                .presentationDetents([.large])
                .presentationDragIndicator(.visible)
        }
        #if DEBUG
        .task { await DebugLaunch.run(app) }
        .task {
            guard DebugLaunch.people else { return }
            while app.status != .ready { try? await Task.sleep(for: .milliseconds(300)) }
            showPeople = true
        }
        .task {
            guard let b = DebugLaunch.backup else { return }
            while app.status != .ready { try? await Task.sleep(for: .milliseconds(300)) }
            showBackup = true
            if b == "YES" { BackupModel.shared.start() }
        }
        #endif
    }

    private func field(_ query: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                if app.search.active || (app.search.askMode && app.search.typed) {
                    Button {
                        focused = false
                        app.search.clearAll()
                    } label: {
                        Image(systemName: "chevron.left").font(.system(size: 17)).foregroundStyle(.secondary)
                            .frame(width: 22, height: 34).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Back")
                    .transition(.opacity)
                }
                TextField(app.search.askMode ? "Ask Claude…" : "What are you searching for?", text: query)
                    .font(.system(size: 24, weight: .light))
                    .foregroundStyle(.black)
                    .focused($focused)
                    .submitLabel(app.search.askMode ? .send : .search)
                    .autocorrectionDisabled(!app.search.askMode)
                    .textInputAutocapitalization(app.search.askMode ? .sentences : .never)
                    .onSubmit { app.search.ask() }
                if app.search.searching || app.status != .ready {
                    ProgressView().controlSize(.small)
                }
                // People: everyone the Mac found in the footage.
                if !app.search.askMode {
                    Button {
                        focused = false
                        showPeople = true
                    } label: {
                        Image(systemName: "person.2")
                            .font(.system(size: 15, weight: .light))
                            .foregroundStyle(Color.black.opacity(0.3))
                            .frame(width: 34, height: 34)
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("People")
                    .transition(.opacity)
                }
                // Photos: every photo and video in the library, newest first.
                if !app.search.askMode {
                    Button {
                        focused = false
                        showPhotos = true
                    } label: {
                        Image(systemName: "photo.on.rectangle")
                            .font(.system(size: 15, weight: .light))
                            .foregroundStyle(Color.black.opacity(0.3))
                            .frame(width: 34, height: 34)
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Photos")
                    .transition(.opacity)
                }
                // Backup of the iPhone's photos to the NAS (and Free Up Space).
                if !app.search.askMode {
                    Button {
                        focused = false
                        showBackup = true
                    } label: {
                        Image(systemName: BackupModel.shared.running ? "arrow.up.circle.fill" : "arrow.up.circle")
                            .font(.system(size: 16, weight: .light))
                            .foregroundStyle(Color.black.opacity(BackupModel.shared.running ? 0.6 : 0.3))
                            .symbolEffect(.pulse, isActive: BackupModel.shared.running)
                            .frame(width: 34, height: 34)
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Backup")
                    .transition(.opacity)
                }
                // Ask Claude: a question in plain words, answered by Claude on the Mac.
                Button {
                    app.search.askMode.toggle()
                    focused = true
                } label: {
                    Image(systemName: app.search.askMode ? "sparkles" : "sparkle")
                        .font(.system(size: 16, weight: .light))
                        .foregroundStyle(app.search.askMode ? Color.black.opacity(0.8) : Color.black.opacity(0.3))
                        .frame(width: 34, height: 34)
                        .background(Color.black.opacity(app.search.askMode ? 0.06 : 0), in: Circle())
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(app.search.askMode ? "Search" : "Ask Claude")
                .animation(.easeOut(duration: 0.2), value: app.search.askMode)
            }
            .animation(.easeOut(duration: 0.2), value: app.search.active)
            ConnectionLabel()
        }
        .padding(.horizontal, 20)
        .padding(.top, 14)
        .padding(.bottom, 16)
    }

    /// Named people matching the word being typed; a tap makes it the person chip.
    private func suggestions(_ people: [Person]) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(people) { p in
                    Button { app.search.pick(p) } label: {
                        HStack(spacing: 6) {
                            FaceImage(path: p.face).frame(width: 22, height: 22).clipShape(Circle())
                            Text(p.name ?? "").font(.system(size: 13)).foregroundStyle(.black.opacity(0.75))
                        }
                        .padding(.leading, 4).padding(.trailing, 11).padding(.vertical, 4)
                        .background(Color.black.opacity(0.045), in: Capsule())
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 20)
        }
        .padding(.bottom, 10)
        .transition(.opacity)
    }

    @ViewBuilder private var results: some View {
        let s = app.search
        if app.status != .ready && s.random.isEmpty && s.hits.isEmpty {
            // The engine loads its models for ~30 s after the Mac app opens.
            VStack(spacing: 10) {
                ProgressView()
                Text(app.status == .unreachable ? "Can't reach \(app.pairing?.name ?? "the Mac")…"
                     : app.status == .starting ? "Mac is starting…" : "Connecting…")
                    .font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity)
            .padding(.top, 80)
        } else if let fv = s.folderView {
            header(fv.title, first: true)
            grid(fv.hits)
        } else if s.askMode && s.typed {
            askResults
        } else if !s.active {
            grid(s.random)
        } else {
            let matches = s.hits.filter(\.isMatch)
            let similar = s.hits.filter { !$0.isMatch }
            let labelled = [matches, similar, s.maybe].filter { !$0.isEmpty }.count > 1
            let photos = !s.photos.isEmpty
            if !matches.isEmpty {
                if labelled { header("Matches", first: true) }
                grid(matches)
            }
            // Photos that match: their own section, two rows until "Show all".
            if photos {
                photoSection(first: matches.isEmpty, startRow: rows(matches.count))
            }
            if !similar.isEmpty {
                if labelled || photos {
                    header(matches.isEmpty && photos ? "Videos" : "Looks similar", first: matches.isEmpty && !photos)
                }
                grid(similar, startRow: rows(matches.count))
            }
            if !s.maybe.isEmpty {
                header("Maybe", first: s.hits.isEmpty && !photos)
                grid(s.maybe, startRow: rows(s.hits.count))
            }
            if s.hits.isEmpty && s.maybe.isEmpty && !photos && !s.searching {
                Text("Nothing found").font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
                    .padding(.top, 60)
            }
        }
    }

    /// Ask Claude: waiting, the answer with its clips, or what went wrong.
    @ViewBuilder private var askResults: some View {
        let s = app.search
        if s.asking {
            ClaudeLooking().padding(.top, 50)
        } else if let e = s.askError {
            Text(e).font(.system(size: 14)).foregroundStyle(.secondary)
                .multilineTextAlignment(.center).padding(.horizontal, 40).padding(.top, 50)
        } else if s.answer != nil || !s.hits.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                if let a = s.answer {
                    Text(a).font(.system(size: 15, weight: .light)).foregroundStyle(.black.opacity(0.8))
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let note = s.askNote {
                    Text(note).font(.system(size: 10).monospacedDigit()).foregroundStyle(.tertiary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 20)
            .padding(.bottom, 16)
            .appearIn(id: "answer", row: 0, queue: appearQueue)
            grid(s.hits, startRow: 1)
        } else {
            Text("Ask in your own words, then tap Send.\nFor example: “the dog running on the beach at sunset”")
                .font(.system(size: 13)).foregroundStyle(.tertiary)
                .multilineTextAlignment(.center).padding(.horizontal, 40).padding(.top, 50)
        }
    }

    private func rows(_ n: Int) -> Int { (n + perRow - 1) / perRow }

    /// Justified rows, as in Google Photos: each clip at its own shape, each row filling the width.
    private func grid(_ hits: [Hit], startRow: Int = 0) -> some View {
        let rows = justifiedRows(hits, width: gridWidth - 40, height: 118, spacing: 8)
        return LazyVStack(alignment: .leading, spacing: 14) {
            ForEach(Array(rows.enumerated()), id: \.offset) { r, row in
                HStack(alignment: .top, spacing: 8) {
                    ForEach(row.items, id: \.hit.id) { item in
                        NavigationLink(value: item.hit) { ClipCell(hit: item.hit, aspect: item.aspect) }
                            .buttonStyle(.plain)
                            .frame(width: item.aspect * row.height)
                            .id(item.hit.id)  // Open Folder scrolls to the clip it came from
                            .appearIn(id: item.hit.id, row: startRow + r, queue: appearQueue)
                    }
                }
            }
        }
        .padding(.horizontal, 20)
    }

    /// Square photo tiles as in the Photos grid; a tap opens the viewer on the search's photos.
    private func photoSection(first: Bool, startRow: Int) -> some View {
        let s = app.search
        let perRow = max(photoColumns, 2)
        let gap = PhotosLayout.gap
        let tile = max((gridWidth - 40 - gap * CGFloat(perRow - 1)) / CGFloat(perRow), 20)
        let all = showAllPhotos || s.photosOnly  // "photos of …": every one
        let shown = all ? s.photos : Array(s.photos.prefix(perRow * 2))
        let total = s.photosTotal
        return VStack(alignment: .leading, spacing: 0) {
            header(total == 1 ? "1 photo" : "\(total) photos", first: first)
            LazyVGrid(columns: Array(repeating: GridItem(.fixed(tile), spacing: gap), count: perRow),
                      alignment: .leading, spacing: gap) {
                ForEach(Array(shown.enumerated()), id: \.element.id) { i, item in
                    MediaTile(item: item, side: tile)
                        .onTapGesture { viewing = ViewerStart(id: item.id, items: s.photos) }
                        .appearIn(id: item.id, row: startRow + i / perRow, queue: appearQueue)
                }
            }
            .padding(.horizontal, 20)
            if s.photos.count > perRow * 2 && !s.photosOnly {
                Button(showAllPhotos ? "Show fewer"
                       : total > s.photos.count ? "Show \(s.photos.count) of \(total)" : "Show all \(total)") {
                    withAnimation(.easeInOut(duration: 0.2)) { showAllPhotos.toggle() }
                }
                .font(.system(size: 13))
                .foregroundStyle(.black.opacity(0.55))
                .buttonStyle(.plain)
                .padding(.horizontal, 20)
                .padding(.top, 10)
            }
        }
    }

    private func header(_ title: String, first: Bool) -> some View {
        HStack(spacing: 10) {
            Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary).textCase(.uppercase)
            Rectangle().fill(Color.black.opacity(0.08)).frame(height: 1)
        }
        .padding(.horizontal, 20)
        .padding(.top, first ? 0 : 22)
        .padding(.bottom, 12)
    }
}

/// "● the user's Mac · Home network", with a menu to pair another Mac.
struct ConnectionLabel: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        Menu {
            Button("Check Connection", systemImage: "arrow.clockwise") { app.reconnect() }
            Button("Pair Another Mac", systemImage: "desktopcomputer") { app.forget() }
        } label: {
            HStack(spacing: 5) {
                Circle().fill(color).frame(width: 6, height: 6)
                Text(app.pairing?.name ?? "Mac")
                Text("·")
                if app.status == .ready, let r = app.route {
                    Image(systemName: r.icon).font(.system(size: 9))
                    Text(r.label)
                } else {
                    Text(app.status == .starting ? "Mac is starting…" : app.status == .unreachable ? "Not reachable" : "Connecting…")
                }
            }
            .font(.system(size: 11))
            .foregroundStyle(Color.black.opacity(0.32))
        }
        .tint(Color.black.opacity(0.32))  // not the blue of a menu
    }

    private var color: Color {
        switch app.status {
        case .ready: return .green.opacity(0.7)
        case .unreachable: return .red.opacity(0.6)
        default: return .orange.opacity(0.7)
        }
    }
}

/// Google Photos-style rows: clips at their own aspect ratio, each full row scaled to the width.
struct JustifiedRow { var items: [(hit: Hit, aspect: CGFloat)]; var height: CGFloat }

func justifiedRows(_ hits: [Hit], width: CGFloat, height: CGFloat, spacing: CGFloat) -> [JustifiedRow] {
    guard width > 50 else { return [] }
    var rows: [JustifiedRow] = [], current: [(hit: Hit, aspect: CGFloat)] = [], sum: CGFloat = 0
    for hit in hits {
        let a = min(max(CGFloat(hit.aspect ?? 16 / 9), 0.45), 2.6)
        current.append((hit, a))
        sum += a
        let gaps = spacing * CGFloat(current.count - 1)
        if sum * height + gaps >= width {
            rows.append(JustifiedRow(items: current, height: (width - gaps) / sum))
            current = []; sum = 0
        }
    }
    if !current.isEmpty { rows.append(JustifiedRow(items: current, height: height)) }  // last row: not stretched
    return rows
}

/// A result: the thumbnail, then name, date and duration.
struct ClipCell: View {
    @Environment(AppModel.self) private var app
    let hit: Hit
    var aspect: CGFloat = 16 / 9
    @State private var image: UIImage?

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            // A fixed 16:9 frame the picture fills: a 4:3, portrait or odd-sized thumbnail is cropped,
            // never sizes the tile (as the frame of a ZStack it made tiles taller or wider than their column).
            Color(white: 0.94)
                .aspectRatio(aspect, contentMode: .fit)
                .frame(maxWidth: .infinity)
                .overlay {
                    if let image {
                        Image(uiImage: image).resizable().scaledToFill().transition(.opacity)
                    }
                }
                .clipShape(Rectangle())  // square corners, as on the Mac
            .overlay(alignment: .bottomTrailing) {
                if let d = formatDuration(hit.duration) {
                    Text(d).font(.system(size: 10, weight: .medium).monospacedDigit())
                        .foregroundStyle(.white)
                        .padding(.horizontal, 5).padding(.vertical, 2)
                        .background(.black.opacity(0.45), in: Capsule())
                        .padding(5)
                }
            }
            VStack(alignment: .leading, spacing: 2) {
                Text(hit.name).font(.system(size: 12, weight: .medium)).foregroundStyle(.black.opacity(0.8))
                    .lineLimit(1).truncationMode(.middle)
                Text(formatDate(hit.date) ?? " ").font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                if let why = hit.why {
                    Text(why).font(.system(size: 11)).foregroundStyle(.black.opacity(0.6))
                        .lineLimit(3).fixedSize(horizontal: false, vertical: true).padding(.top, 2)
                }
            }
            .padding(.horizontal, 1)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
        .onAppear { if image == nil { image = Thumbs.cached(hit.thumb) } }
        .task(id: hit.thumb) {
            guard image == nil, let img = await Thumbs.load(hit.thumb, app: app) else { return }
            withAnimation(.easeOut(duration: 0.35)) { image = img }
        }
    }
}

/// "Claude is looking…" with a softly breathing sparkle.
struct ClaudeLooking: View {
    @State private var on = false

    var body: some View {
        VStack(spacing: 12) {
            Image(systemName: "sparkles")
                .font(.system(size: 22, weight: .light))
                .foregroundStyle(.black.opacity(on ? 0.55 : 0.15))
                .scaleEffect(on ? 1.06 : 0.94)
            Text("Claude is looking…").font(.system(size: 15, weight: .light)).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .onAppear {
            withAnimation(.easeInOut(duration: 1.1).repeatForever(autoreverses: true)) { on = true }
        }
    }
}

/// Same timing as the Mac app: results ease in one after the other in grid order.
enum AppearTiming {
    static let duration = 0.75  // each tile
    static let stagger = 0.08   // between tiles of a row
}

/// Hands out start times as tiles appear: along a row one after the other, and a new row once
/// the row above has finished.
final class AppearQueue {
    private var lastStart = Date.distantPast
    private var lastRow = -1
    var shown = Set<String>()  // already faded in: the lazy grid rebuilds tiles, no replay

    func reset() {
        lastStart = .distantPast
        lastRow = -1
        shown = []
    }

    func delay(row: Int) -> Double {
        let now = Date()
        let start: Date
        if row == lastRow {
            start = max(now, lastStart.addingTimeInterval(AppearTiming.stagger))
        } else if row > lastRow {
            // The Mac waits for the whole row; two tiles a row on the phone, so overlap more.
            start = max(now, lastStart.addingTimeInterval(AppearTiming.duration * 0.35))
        } else {
            start = now
        }
        lastStart = start
        lastRow = max(lastRow, row)
        return start.timeIntervalSince(now)
    }
}

private struct AppearIn: ViewModifier {
    let id: String
    let row: Int
    let queue: AppearQueue
    @State private var progress: Double = 0

    func body(content: Content) -> some View {
        content
            .opacity(progress)
            .onAppear {
                if queue.shown.contains(id) { progress = 1; return }
                queue.shown.insert(id)
                withAnimation(.easeInOut(duration: AppearTiming.duration).delay(queue.delay(row: row))) { progress = 1 }
            }
    }
}

extension View {
    func appearIn(id: String, row: Int, queue: AppearQueue) -> some View {
        modifier(AppearIn(id: id, row: row, queue: queue))
    }
}
