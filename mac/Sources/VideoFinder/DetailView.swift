import AVKit
import SwiftUI

/// Click on a clip: the video on the left, what we know about it on the right, similar
/// clips along the bottom. Escape goes back to the results.
struct DetailView: View {
    @EnvironmentObject var engine: Engine
    let hit: Hit
    let lut: CIFilter?

    @State private var details = ClipDetails()
    @State private var player: AVPlayer?
    @State private var newTag = ""
    @State private var saveFailed = false
    @State private var copied = false
    @State private var aspect: CGFloat = 16 / 9  // the clip's width / height, once known
    @State private var view360: View360?         // 360 clips: where you're looking (drag to turn)
    @State private var folderClips: [Hit] = []   // the shoot, in recording order
    @StateObject private var transcript = TranscriptModel()
    @State private var inPoint: Double?    // In / Out: the part Download saves
    @State private var outPoint: Double?
    /// Another Mac's library: the stream's quality (Auto = 720p, fast to start), as on the iPhone.
    @AppStorage(PlayQuality.key) private var qualityRaw = PlayQuality.auto.rawValue

    var body: some View {
        HStack(spacing: 0) {
            VStack(spacing: 16) {
                // Sized to the clip's own shape (vertical clips included), so there are no black bars:
                // just the video with rounded corners, white around it.
                ZStack(alignment: .topLeading) {
                    if let player {
                        // The bar under the video is the player (360 clips keep the built-in controls:
                        // dragging there turns the view).
                        PlayerView(player: player, controls: hit.is360)
                            .onTapGesture { player.rate != 0 ? player.pause() : player.play() }
                    }
                    if let view360 {
                        // Drag to look around, scroll to zoom; the bottom stays for the controls.
                        VStack(spacing: 0) {
                            LookAround(view: view360, player: player)
                            Color.clear.frame(height: 70).allowsHitTesting(false)
                        }
                        Text("360° · drag to look, scroll to zoom")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 8).padding(.vertical, 4)
                            .background(.black.opacity(0.35), in: Capsule())
                            .padding(12)
                            .frame(maxWidth: .infinity, alignment: .trailing)
                            .allowsHitTesting(false)
                    }
                }
                .aspectRatio(aspect, contentMode: .fit)
                .clipShape(RoundedRectangle(cornerRadius: 8))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .overlay {  // ‹ › through the list you came from (⌘← ⌘→)
                    HStack {
                        arrow("chevron.left", to: neighbour(-1)).keyboardShortcut(.leftArrow, modifiers: .command)
                        Spacer()
                        arrow("chevron.right", to: neighbour(1)).keyboardShortcut(.rightArrow, modifiers: .command)
                    }
                    .padding(.top, 56)  // clear of the Back button
                }

                if let player, !hit.is360 {
                    HStack(spacing: 10) {
                        InOutBar(player: player, inPoint: $inPoint, outPoint: $outPoint)
                        if engine.isRemote { qualityMenu }
                    }
                }

                // 1. The list you came from (the search, a folder, Claude's list)  2. the rest of the
                // shoot  3. clips that look alike. The clip playing is outlined.
                if list.count > 1 && !browsingFolder {
                    strip(browseHeader) { row(list, current: true) { s in s.date?.formatted(date: .abbreviated, time: .omitted) } }
                }
                if folderClips.count > 1 {
                    strip("From this folder") { row(folderClips, current: true) { s in s.date?.formatted(date: .omitted, time: .shortened) } }
                }
                if !details.similar.isEmpty {
                    strip("Similar", action: ("See All", {
                        engine.showList("Similar to \(details.name.isEmpty ? hit.url.lastPathComponent : details.name)", details.similar)
                    })) {
                        row(details.similar, current: false) { s in s.date?.formatted(date: .abbreviated, time: .omitted) }
                    }
                }
            }
            .padding(.leading, 28)
            .padding(.vertical, 20)

            panel
                .frame(width: 290)
                .padding(.horizontal, 24)
                .padding(.vertical, 20)
        }
        .overlay(alignment: .topLeading) {
            Button { withAnimation(.easeInOut(duration: 0.38)) { engine.selected = nil } } label: {
                Image(systemName: "chevron.left").font(.system(size: 14, weight: .medium))
                    .padding(8).background(.ultraThinMaterial, in: Circle())
            }
            .buttonStyle(.plain)
            .keyboardShortcut(transcript.editing == nil ? .cancelAction : nil)  // Escape cancels a correction first
            .padding(.leading, 38)
            .padding(.top, 30)
        }
        .task(id: "\(hit.id)#\(engine.engineEpoch)") { await load() }  // again if the engine restarted
        .onChange(of: qualityRaw) { Task { await switchQuality() } }
        .onDisappear { player?.pause(); transcript.stop() }
    }

    private var panel: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 3) {
                        if let d = details.date {
                            Text(d.formatted(date: .long, time: .shortened)).font(.system(size: 15, weight: .medium))
                        }
                        // The shoot it belongs to: the context the file name doesn't give.
                        if !details.place.isEmpty {
                            Text(details.place).font(.system(size: 13)).foregroundStyle(.primary.opacity(0.75))
                                .textSelection(.enabled)
                        }
                        Text(details.name).font(.system(size: 12)).foregroundStyle(.secondary).textSelection(.enabled)
                        Text([details.camera, details.lens].filter { !$0.isEmpty }.joined(separator: " · "))
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                        if !details.description.isEmpty {
                            Text(details.description)
                                .font(.system(size: 13)).foregroundStyle(.primary.opacity(0.75))
                                .fixedSize(horizontal: false, vertical: true)
                                .padding(.top, 8)
                        }
                    }
                    Spacer()
                    Button {
                        Task { await save(favorite: !details.favorite) }
                    } label: {
                        Image(systemName: details.favorite ? "heart.fill" : "heart")
                            .font(.system(size: 20))
                            .foregroundStyle(details.favorite ? Color.red : Color.secondary)
                    }
                    .buttonStyle(.plain)
                    .help(details.favorite ? "Remove from favorites" : "Add to favorites")
                }

                PlaceMap(gps: details.gps, onNo: { scope in
                    Task { if await engine.placeNo(hit.id, scope: scope) { details.gps = nil } }
                }, onSet: { c in
                    let id = hit.id
                    Task {
                        guard await engine.placeSet(id, c), id == hit.id else { return }
                        if let c { details.gps = GPSPlace(lat: c.latitude, lon: c.longitude, mine: true) }
                        else { details.gps = await engine.details(id)?.gps }
                    }
                })

                // Icons with a word under each; more than fit wrap to a second row.
                FlowLayout(spacing: 4) {
                    if !engine.isRemote {  // another Mac's library: its files aren't on this Mac
                        ActionTile(icon: copied ? "checkmark" : "doc.on.doc", title: copied ? "Copied" : "Copy") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.writeObjects([hit.url as NSURL])
                            copied = true
                            Task { try? await Task.sleep(for: .seconds(1.5)); copied = false }
                        }
                        .help("Copy the file (paste it in Finder or an editor)")
                        ActionTile(icon: "magnifyingglass", title: "Finder") { NSWorkspace.shared.activateFileViewerSelecting([hit.url]) }
                            .help("Show in Finder")
                        CopyToTile(file: hit.url)
                    }
                    if !details.folder.isEmpty {
                        // Back to the grid with every clip of this folder, in shooting order.
                        ActionTile(icon: "folder", title: "Folder") { Task { await engine.openFolder(of: hit) } }
                            .help("Every clip of \((details.shoot as NSString).lastPathComponent), in shooting order")
                    }
                    if !details.shoot.isEmpty {
                        // Every camera of the shoot, playing together from this moment.
                        ActionTile(icon: "rectangle.split.3x1", title: details.synced ? "Moment" : "Timeline") {
                            let t = player?.currentTime().seconds ?? hit.time
                            player?.pause()
                            Task { await engine.openTimeline(for: hit.id, at: t.isFinite ? t : hit.time) }
                        }
                        .help("Every camera of this shoot on one timeline, playing together from here")
                    }
                    DownloadButton(hit: hit, part: part, tile: true)
                    if transcript.hasNothing && transcript.job == nil {
                        ActionTile(icon: "text.quote", title: "Transcribe") { transcript.detect() }
                            .help("Write down what's said (the language is detected first)")
                    }
                }

                if transcript.transcript != nil || transcript.job != nil || transcript.picking {
                    TranscriptSection(model: transcript) { t in jump(to: t) }
                        .transition(.opacity)
                }

                // Who's in it: click a face for that person's clips (Back then returns to People).
                if !details.people.isEmpty {
                    section("People") {
                        FlowLayout(spacing: 10) {
                            ForEach(details.people) { p in
                                Button {
                                    let q = p.name ?? "person:\(p.id)"
                                    engine.peopleReturn = (p.id, q)
                                    engine.requestedQuery = q
                                    withAnimation(.easeInOut(duration: 0.38)) { engine.selected = nil }
                                } label: {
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
                                .help("See \(p.name ?? "this person")'s clips")
                                .contextMenu {
                                    // A cat sorted wrong: right-click → "Not Milo".
                                    if p.id.hasPrefix("pet:"), let name = p.name {
                                        Button("Not \(name)") {
                                            Task {
                                                if await engine.notThisPet(p, item: hit.id) {
                                                    withAnimation { details.people.removeAll { $0.id == p.id } }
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
                        ForEach(details.tags, id: \.self) { t in
                            Chip(text: t, strong: true) {
                                Task { await save(tags: details.tags.filter { $0 != t }) }
                            }
                        }
                        TextField("Add…", text: $newTag)
                            .textFieldStyle(.plain)
                            .font(.system(size: 13))
                            .frame(width: 110)
                            .padding(.vertical, 4)
                            .onSubmit {
                                let t = newTag.trimmingCharacters(in: .whitespaces)
                                newTag = ""
                                if !t.isEmpty, !details.tags.contains(t) {
                                    Task { await save(tags: details.tags + [t]) }
                                }
                            }
                    }
                }
                if saveFailed {
                    Text("Couldn't save: is the NAS connected?").font(.system(size: 12)).foregroundStyle(.red)
                }
                // × on a found keyword = it's wrong: hidden here, and this clip stops
                // matching searches for it (undo under "Hidden for").
                if !details.actions.isEmpty {
                    section("Actions") {
                        FlowLayout(spacing: 6) {
                            ForEach(details.actions, id: \.self) { k in Chip(text: k) { hide(k) } }
                        }
                    }
                }
                if !details.keywords.isEmpty {
                    section("In the picture") {
                        FlowLayout(spacing: 6) {
                            ForEach(details.keywords, id: \.self) { k in Chip(text: k) { hide(k) } }
                        }
                    }
                }
                if !details.sounds.isEmpty {
                    section("Sounds") {
                        FlowLayout(spacing: 6) {
                            ForEach(details.sounds, id: \.self) { k in Chip(text: k) { hide(k) } }
                        }
                    }
                }
                // Searches marked "not accurate"; × to undo.
                if !details.nots.isEmpty {
                    section("Hidden for") {
                        FlowLayout(spacing: 6) {
                            ForEach(details.nots, id: \.self) { n in
                                Chip(text: n) {
                                    Task {
                                        if let d = await engine.save(hit.id, nots: details.nots.filter { $0 != n }) {
                                            details.actions = d.actions
                                            details.keywords = d.keywords
                                            details.sounds = d.sounds
                                            details.tags = d.tags
                                            details.nots = d.nots
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    /// The list the ‹ › step through: where you came from, or this folder when you've wandered off it.
    private var list: [Hit] { engine.browse.contains { $0.id == hit.id } ? engine.browse : folderClips }
    private var browsingFolder: Bool { !engine.browse.contains { $0.id == hit.id } }
    private var browseHeader: String {
        let i = (list.firstIndex { $0.id == hit.id } ?? 0) + 1
        return "\(engine.browseTitle ?? "Results") · \(i) of \(list.count)"
    }

    private func neighbour(_ by: Int) -> Hit? {
        guard let i = list.firstIndex(where: { $0.id == hit.id }), list.indices.contains(i + by) else { return nil }
        return list[i + by]
    }

    private func arrow(_ symbol: String, to next: Hit?) -> some View {
        Button {
            if let next { player?.pause(); engine.selected = next }
        } label: {
            Image(systemName: symbol).font(.system(size: 15, weight: .semibold))
                .foregroundStyle(.primary.opacity(0.75))
                .frame(width: 34, height: 34)
                .background(.ultraThinMaterial, in: Circle())
                .padding(.horizontal, 12)
                .frame(maxHeight: .infinity)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .opacity(next == nil ? 0 : 1)
        .disabled(next == nil)
        .help(next == nil ? "" : (symbol == "chevron.left" ? "Previous (⌘←)" : "Next (⌘→)"))
    }

    /// A titled row of clips under the video; `action` is a small link on the right ("See All").
    private func strip<C: View>(_ title: String, action: (String, () -> Void)? = nil, @ViewBuilder content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(title).font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary).textCase(.uppercase)
                Spacer()
                if let action {
                    Button(action: action.1) {
                        HStack(spacing: 3) {
                            Text(action.0)
                            Image(systemName: "square.grid.2x2")
                        }
                        .font(.system(size: 11, weight: .medium))
                    }
                    .buttonStyle(.plain).foregroundStyle(Color.accentColor)
                }
            }
            content()
        }
    }

    /// Same-size rounded tiles with one line under each; the playing clip outlined and centred.
    private func row(_ clips: [Hit], current: Bool, caption: @escaping (Hit) -> String?) -> some View {
        ScrollViewReader { scroller in
            ScrollView(.horizontal, showsIndicators: false) {
                LazyHStack(spacing: 10) {  // a shoot or a search can have hundreds of clips
                    ForEach(clips) { s in
                        let playing = current && s.id == hit.id
                        VStack(alignment: .leading, spacing: 5) {
                            ClipCell(hit: s, lut: engine.filter(s.lut))
                                .frame(width: 148, height: 84)
                                .clipShape(RoundedRectangle(cornerRadius: 7))
                                .overlay {
                                    if playing {
                                        RoundedRectangle(cornerRadius: 7).strokeBorder(Color.accentColor, lineWidth: 2.5)
                                    }
                                }
                            HStack(spacing: 5) {
                                Text(playing ? "Playing" : caption(s) ?? " ")
                                    .font(.system(size: 11, weight: playing ? .semibold : .regular))
                                    .foregroundStyle(playing ? Color.accentColor : .secondary)
                                    .lineLimit(1)
                                if !current, let a = s.date, let b = details.date, Calendar.current.isDate(a, inSameDayAs: b) {
                                    Text("Same day")
                                        .font(.system(size: 9, weight: .semibold))
                                        .foregroundStyle(Color.accentColor)
                                        .padding(.horizontal, 5).padding(.vertical, 1)
                                        .background(Color.accentColor.opacity(0.12), in: Capsule())
                                }
                            }
                            .frame(width: 148, alignment: .leading)
                        }
                        .id(s.id)
                    }
                }
                .padding(.vertical, 2)
            }
            .frame(height: 108)
            .onAppear { if current { scroller.scrollTo(hit.id, anchor: .center) } }
            .onChange(of: clips.map(\.id)) { if current { scroller.scrollTo(hit.id, anchor: .center) } }
            .onChange(of: hit.id) { if current { withAnimation { scroller.scrollTo(hit.id, anchor: .center) } } }
        }
    }

    private func section<C: View>(_ title: String, @ViewBuilder content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                .textCase(.uppercase)
            content()
        }
    }

    /// The In / Out range. Only an Out point: from the start; only an In point: to the end.
    private var part: ClosedRange<Double>? {
        guard inPoint != nil || outPoint != nil else { return nil }
        let item = player?.currentItem?.duration.seconds
        let length = details.duration > 0 ? details.duration : (item?.isFinite == true ? item! : 0)
        let a = inPoint ?? 0
        guard let b = outPoint ?? (length > 0 ? length : nil), b > a else { return nil }
        return a...b
    }

    private func load() async {
        player?.pause()
        player = nil
        inPoint = nil
        outPoint = nil
        newTag = ""
        copied = false
        transcript.attach(nil)
        if let d = await engine.details(hit.id) { details = d }
        await transcript.load(engine, id: hit.id)
        let shoot = await engine.sameFolder(hit.id)
        if folderClips.map(\.id) != shoot.map(\.id) { folderClips = shoot }
        view360 = hit.is360 ? View360(yaw: hit.startYaw, lens: hit.lens360) : nil
        let (item, asset) = await hit.playerItem(lut: lut, view: view360)
        if hit.is360 {
            aspect = 16 / 9
        } else if let track = try? await asset.loadTracks(withMediaType: .video).first,
                  let (size, transform) = try? await track.load(.naturalSize, .preferredTransform) {
            let shown = size.applying(transform)  // rotated clips (phone, Osmo) come out upright
            if shown.width != 0, shown.height != 0 { aspect = abs(shown.width / shown.height) }
        }
        let p = AVPlayer(playerItem: item)
        // From the beginning (the user's choice), unless a link asked for a moment.
        if let t = engine.openAt, t > 0 {
            engine.openAt = nil
            await p.seek(to: CMTime(seconds: t, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        } else if hit.said != nil, hit.time > 0 {
            // Found in what's said: start just before the words.
            await p.seek(to: CMTime(seconds: max(hit.time - 0.3, 0), preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        }
        player = p
        transcript.attach(p)
        p.play()
    }

    /// The quality menu next to the player bar (another Mac's library only).
    private var qualityMenu: some View {
        Menu {
            Picker("Quality", selection: $qualityRaw) {
                ForEach(PlayQuality.allCases) { q in
                    Text("\(q.label) · \(q.detail)").tag(q.rawValue)
                }
            }
            .pickerStyle(.inline)
        } label: {
            Text((PlayQuality(rawValue: qualityRaw) ?? .auto).short).font(.system(size: 12, weight: .medium))
        }
        .menuStyle(.borderlessButton)
        .fixedSize()
        .help("Streaming from \(engine.remote?.name ?? "the other Mac"): choose the quality")
    }

    /// Another quality: same clip, same moment, still playing if it was.
    private func switchQuality() async {
        guard let old = player, !hit.is360 else { return }
        let t = old.currentTime()
        let playing = old.rate > 0
        old.pause()
        let (item, _) = await hit.playerItem(lut: lut, view: view360)
        let p = AVPlayer(playerItem: item)
        await p.seek(to: t, toleranceBefore: .zero, toleranceAfter: .zero)
        player = p
        transcript.attach(p)
        if playing { p.play() }
    }

    /// A word or line of the transcript: play from there.
    private func jump(to t: Double) {
        guard let player else { return }
        player.seek(to: CMTime(seconds: max(t - 0.05, 0), preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        player.play()
    }

    private func hide(_ k: String) {
        Task {
            if let d = await engine.save(hit.id, nots: details.nots + [k]) {
                details.actions = d.actions
                details.keywords = d.keywords
                details.sounds = d.sounds
                details.nots = d.nots
            }
        }
    }

    private func save(tags: [String]? = nil, favorite: Bool? = nil) async {
        if let d = await engine.save(hit.id, tags: tags, favorite: favorite) {
            details.tags = d.tags
            details.favorite = d.favorite
            saveFailed = false
        } else {
            saveFailed = true
        }
    }
}

/// "Song Title - Artist": a keyword naming a song you played (title and artist around a dash).
func isSongKeyword(_ s: String) -> Bool {
    s.range(of: #"\S\s+[-–—]\s+\S"#, options: .regularExpression) != nil
}

struct Chip: View {
    let text: String
    var strong = false
    var remove: (() -> Void)?

    var body: some View {
        HStack(spacing: 4) {
            if strong && isSongKeyword(text) {
                Image(systemName: "music.note").font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
            }
            Text(text).font(.system(size: 12))
            if let remove {
                Button(action: remove) { Image(systemName: "xmark").font(.system(size: 8, weight: .bold)) }
                    .buttonStyle(.plain).foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 9)
        .padding(.vertical, 4)
        .background(strong ? Color.black.opacity(0.09) : Color.black.opacity(0.045), in: Capsule())
    }
}

/// Lays chips out left to right, wrapping to new lines.
struct FlowLayout: Layout {
    var spacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = arrange(width: proposal.width ?? .infinity, subviews: subviews)
        return CGSize(width: proposal.width ?? rows.width, height: rows.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let rows = arrange(width: bounds.width, subviews: subviews)
        for (i, p) in rows.points.enumerated() {
            subviews[i].place(at: CGPoint(x: bounds.minX + p.x, y: bounds.minY + p.y), proposal: .unspecified)
        }
    }

    private func arrange(width: CGFloat, subviews: Subviews) -> (points: [CGPoint], width: CGFloat, height: CGFloat) {
        var points: [CGPoint] = []
        var x: CGFloat = 0, y: CGFloat = 0, rowH: CGFloat = 0, maxW: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x > 0 && x + s.width > width {
                x = 0; y += rowH + spacing; rowH = 0
            }
            points.append(CGPoint(x: x, y: y))
            x += s.width + spacing
            rowH = max(rowH, s.height)
            maxW = max(maxW, x)
        }
        return (points, maxW, y + rowH)
    }
}

/// AppKit's player: play/pause, scrubbing, volume, full screen.
struct PlayerView: NSViewRepresentable {
    let player: AVPlayer
    var controls = true

    func makeNSView(context: Context) -> AVPlayerView {
        let v = AVPlayerView()
        v.controlsStyle = controls ? .floating : .none
        v.videoGravity = .resizeAspectFill  // the box already has the clip's shape: fill it, no bars
        v.showsFullScreenToggleButton = true
        v.player = player
        return v
    }

    func updateNSView(_ v: AVPlayerView, context: Context) { v.player = player }
}


/// A clip page action: an icon with one word under it.
struct ActionTile: View {
    let icon: String
    let title: String
    var action: () -> Void = {}
    @State private var hover = false

    var body: some View {
        Button(action: action) { ActionTileLabel(icon: icon, title: title, hover: hover) }
            .buttonStyle(.plain)
            .onHover { hover = $0 }
    }
}

struct ActionTileLabel: View {
    let icon: String
    let title: String
    var hover = false

    var body: some View {
        VStack(spacing: 4) {
            Image(systemName: icon).font(.system(size: 16)).frame(height: 20)
            Text(title).font(.system(size: 10)).lineLimit(1)
        }
        .foregroundStyle(.primary.opacity(0.8))
        .frame(width: 62, height: 50)
        .background(Color.primary.opacity(hover ? 0.09 : 0.045), in: RoundedRectangle(cornerRadius: 9))
        .contentShape(RoundedRectangle(cornerRadius: 9))
    }
}
