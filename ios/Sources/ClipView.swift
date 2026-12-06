import MapKit
import AVKit
import SwiftUI

/// How the clip page plays: Auto and 1080p are streams the Mac converts while you watch
/// (through the LUT there); Original is the file itself (DJI: its light copy), LUT on the phone.
enum PlayQuality: String, CaseIterable, Identifiable {
    case auto, low = "360", hd = "1080", original
    var id: String { rawValue }
    var label: String { [.auto: "Auto", .low: "360p", .hd: "1080p"][self] ?? "Original" }
    var detail: String { [.auto: "720p", .low: "For a weak connection", .hd: "1080p"][self] ?? "The file itself" }
    var stream: String { [.low: "360", .hd: "1080"][self] ?? "auto" }  // the Mac's q=
}

/// One clip: the video from the Mac (starting at the matched moment), what it shows, the rest of
/// its folder, and a side panel with its keywords, sounds and actions.
struct ClipView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    /// Starts as the tapped hit; a tile of the folder row swaps it in place.
    @State private var hit: Hit

    enum Playback { case loading, playing(AVPlayer), unsupported, failed }
    @State private var playback = Playback.loading
    @State private var details: ClipDetails?
    @State private var folder: FolderResponse?
    @State private var showKeywords = false
    @State private var showDownload = false
    @State private var downloadRequest: DownloadRequest?  // the open download sheet, with its part
    @AppStorage("playQuality") private var qualityRaw = PlayQuality.auto.rawValue
    @State private var load: Task<Void, Never>?
    @State private var streaming = false  // what's playing is a stream (vs. the file)
    @State private var inPoint: Double?    // In / Out: the part Download saves
    @State private var outPoint: Double?
    /// Width / height of the playing video as it shows (rotation applied); the hit's until it plays.
    @State private var videoAspect: Double?
    @Environment(\.verticalSizeClass) private var verticalSize

    /// iPhone turned sideways: the video alone, full screen (an iPad keeps the page).
    private var fullScreen: Bool { verticalSize == .compact && UIDevice.current.userInterfaceIdiom == .phone }

    init(hit: Hit) { _hit = State(initialValue: hit) }

    private var quality: PlayQuality { PlayQuality(rawValue: qualityRaw) ?? .auto }

    var body: some View {
        Group {
            if fullScreen {
                // Same player (same AVPlayer), so it keeps playing through the turn.
                player
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color.black)
                    .ignoresSafeArea()
            } else {
                GeometryReader { geo in
                    ScrollView {
                        VStack(alignment: .leading, spacing: 0) {
                            if tall {
                                // A vertical video gets most of the screen; the details are a card
                                // under it, brought up with a swipe.
                                player
                                    .frame(maxWidth: .infinity)
                                    .frame(height: geo.size.height * 0.78)
                                    .background(Color.black)
                                VStack(alignment: .leading, spacing: 0) {
                                    Capsule().fill(Color.black.opacity(0.18))
                                        .frame(width: 36, height: 5)
                                        .frame(maxWidth: .infinity)
                                        .padding(.top, 8)
                                    details(in: geo)
                                }
                                .background(Color.white, in: UnevenRoundedRectangle(topLeadingRadius: 18, topTrailingRadius: 18))
                                .padding(.top, -18)
                            } else {
                                player
                                    .aspectRatio(16 / 9, contentMode: .fit)
                                    .background(Color.black)
                                details(in: geo)
                            }
                        }
                    }
                    // Black behind the video's top bounce, white under the card's bottom one.
                    .background {
                        VStack(spacing: 0) { Color(tall ? .black : .white); Color.white }.ignoresSafeArea()
                    }
                }
            }
        }
        .statusBarHidden(fullScreen)
        .persistentSystemOverlays(fullScreen ? .hidden : .automatic)
        .navigationTitle(hit.name)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(fullScreen ? .hidden : .visible, for: .navigationBar)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { showDownload = true } label: { Image(systemName: "arrow.down.circle") }
                    .tint(.black)
                    .accessibilityLabel("Download")
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button { showKeywords = true } label: { Image(systemName: "tag") }
                    .tint(.black)
                    .accessibilityLabel("Keywords")
            }
        }
        .sheet(isPresented: $showKeywords) {
            KeywordsPanel(details: details) { word in
                showKeywords = false
                app.search.query = word
                app.path = []
            }
            .presentationDetents([.medium, .large])
            .presentationDragIndicator(.visible)
        }
        // The sheet gets the In / Out part as it is at the tap, inside the item it's opened with
        // (a sheet built from isPresented kept an old copy of the part).
        .onChange(of: showDownload) {
            if showDownload {
                showDownload = false
                downloadRequest = DownloadRequest(part: part)
            }
        }
        .sheet(item: $downloadRequest) { req in
            DownloadSheet(hit: hit, part: req.part)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
        }
        .task(id: hit.id) { await loadDetails() }
        .task(id: hit.id) { await loadFolder() }
        #if DEBUG
        .onAppear {
            if DebugLaunch.showDownload && DebugLaunch.clip == hit.id { showDownload = true }
            if let q = DebugLaunch.quality { qualityRaw = q.rawValue }
        }
        #endif
        // From the beginning, not the matched moment (the user's choice).
        .onAppear { if load == nil { play(at: 0) } }
        .onChange(of: hit.id) {
            videoAspect = nil
            inPoint = nil  // another clip: its own part
            outPoint = nil
            play(at: 0)
        }
        .onChange(of: qualityRaw) {
            // Same moment, other quality.
            var t = 0.0
            if case .playing(let p) = playback, p.currentTime().seconds.isFinite { t = p.currentTime().seconds }
            play(at: t)
        }
        .onDisappear {
            if case .playing(let p) = playback { p.pause() }
        }
    }

    /// Taller than wide (phone held upright, most iPhone clips).
    private var tall: Bool { (videoAspect ?? hit.aspect ?? 16 / 9) < 0.9 }

    /// Everything under the video.
    private func details(in geo: GeometryProxy) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            playerBar
            partBar
            info.padding(.horizontal, 20).padding(.top, 6).padding(.bottom, 20)
            folderRow
        }
        // The card fills the screen once swiped up, even for a short page.
        .frame(minHeight: tall ? geo.size.height * 0.9 : 0, alignment: .top)
        .background(Color.white)
    }

    @ViewBuilder private var player: some View {
        switch playback {
        case .playing(let p):
            VideoPlayer(player: p)
        case .loading:
            ZStack { thumbnail; ProgressView().tint(.white) }
        case .unsupported:
            ZStack {
                thumbnail
                VStack(spacing: 10) {
                    message("Can't play this format on the phone", icon: "film")
                    HStack(spacing: 8) {
                        if quality == .original && !hit.is360 {
                            // The Mac can stream it converted.
                            pill("Stream it", icon: "play.circle") { qualityRaw = PlayQuality.auto.rawValue }
                        }
                        // The Mac converts it to an .mp4 the phone can play.
                        pill("Download as .mp4", icon: "arrow.down.circle") { showDownload = true }
                    }
                }
            }
        case .failed:
            ZStack {
                thumbnail
                message("The video didn't load", icon: "exclamationmark.triangle")
            }
        }
    }

    private func pill(_ title: String, icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Label(title, systemImage: icon)
                .font(.system(size: 13, weight: .medium)).foregroundStyle(.black)
                .padding(.horizontal, 14).padding(.vertical, 8)
                .background(.white.opacity(0.9), in: Capsule())
        }
        .buttonStyle(.plain)
    }

    /// Under the video: what's playing, and the quality menu.
    private var playerBar: some View {
        HStack(spacing: 6) {
            Text(streaming ? "Streaming \(quality == .auto ? "720p" : quality.label) from \(app.pairing?.name ?? "the Mac")"
                 : hit.is360 && quality != .original ? "360° preview" : "Original file")
                .font(.system(size: 11)).foregroundStyle(.tertiary).lineLimit(1)
            Spacer()
            Menu {
                Picker("Quality", selection: $qualityRaw) {
                    ForEach(PlayQuality.allCases) { q in
                        Text("\(q.label) · \(q.detail)").tag(q.rawValue)
                    }
                }
            } label: {
                HStack(spacing: 3) {
                    Image(systemName: "dial.low").font(.system(size: 10))
                    Text(quality.label).font(.system(size: 12, weight: .medium))
                    Image(systemName: "chevron.down").font(.system(size: 7, weight: .semibold)).opacity(0.6)
                }
                .foregroundStyle(Color.black.opacity(0.65))
                .padding(.horizontal, 10).padding(.vertical, 5)
                .background(Color.black.opacity(0.045), in: Capsule())
            }
            .tint(.black)
            .accessibilityLabel("Quality")
        }
        .padding(.horizontal, 20)
        .padding(.top, 10)
    }

    /// The In / Out range, once both are set the right way round.
    /// Only an Out point: from the start; only an In point: to the end.
    private var part: ClosedRange<Double>? {
        guard inPoint != nil || outPoint != nil else { return nil }
        let length = details?.duration ?? hit.duration ?? 0
        let a = inPoint ?? 0
        guard let b = outPoint ?? (length > 0 ? length : nil), b > a else { return nil }
        return a...b
    }

    /// In / Out under the video (not for 360° clips: those can't be downloaded yet).
    @ViewBuilder private var partBar: some View {
        if case .playing(let p) = playback, !hit.is360 {
            PartBar(player: p, inPoint: $inPoint, outPoint: $outPoint,
                    fallbackDuration: details?.duration ?? hit.duration ?? 0)
                .id(ObjectIdentifier(p))  // another quality is another player: watch that one
                .padding(.horizontal, 20)
                .padding(.top, 8)
        }
    }

    private var thumbnail: some View {
        // The picture fills the player's frame but never sizes it.
        Color(white: 0.94)
            .overlay {
                if let img = Thumbs.cached(hit.thumb) { Image(uiImage: img).resizable().scaledToFill() }
            }
            .clipped()
    }

    private func message(_ text: String, icon: String) -> some View {
        VStack(spacing: 8) {
            Image(systemName: icon).font(.system(size: 20, weight: .light))
            Text(text).font(.system(size: 14))
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 18).padding(.vertical, 14)
        .background(.black.opacity(0.55), in: RoundedRectangle(cornerRadius: 10))
    }

    private var info: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(details?.name ?? hit.name)
                .font(.system(size: 22, weight: .light))
                .textSelection(.enabled)
            let date = details?.date.flatMap(parseDate) ?? hit.date
            let facts: [(String, String)] = [
                ("Folder", details?.place?.nilIfEmpty),  // the shoot: the context the file name doesn't give
                ("Date", formatDate(date, long: true)),
                ("Camera", [details?.camera ?? hit.camera, details?.lens].compactMap { $0 }.filter { !$0.isEmpty }
                    .joined(separator: " · ").nilIfEmpty),
                ("Duration", formatDuration(details?.duration ?? hit.duration)),
            ].compactMap { k, v in v.map { (k, $0) } }
            if let why = hit.why {
                Label { Text(why) } icon: { Image(systemName: "sparkles") }
                    .font(.system(size: 13)).foregroundStyle(.black.opacity(0.6))
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let d = details?.description, !d.isEmpty {
                Text(d).font(.system(size: 15)).foregroundStyle(.black.opacity(0.75))
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let g = details?.gps {
                PlaceMap(gps: g) { scope in
                    Task { if await placeNo(app, id: hit.id, scope: scope) { details?.gps = nil } }
                }
            }
            Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 6) {
                ForEach(facts, id: \.0) { k, v in
                    GridRow {
                        Text(k).font(.system(size: 12)).foregroundStyle(.tertiary)
                        Text(v).font(.system(size: 13)).foregroundStyle(.secondary)
                    }
                }
            }
            // Who's in it: tap a face for that person's clips.
            if let ps = details?.people, !ps.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(ps) { p in
                            Button {
                                app.search.filters.person = PersonRef(p)
                                app.path = []
                            } label: {
                                HStack(spacing: 6) {
                                    FaceImage(path: p.face).frame(width: 28, height: 28).clipShape(Circle())
                                    Text(p.name ?? "Unnamed").font(.system(size: 13))
                                        .foregroundStyle(p.name == nil ? Color.black.opacity(0.4) : Color.black)
                                }
                                .padding(.leading, 3).padding(.trailing, 11).padding(.vertical, 3)
                                .background(Capsule().fill(Color.black.opacity(0.05)))
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                .padding(.top, 2)
            }
            if let d = details, !(d.keywords ?? []).isEmpty {
                Button { showKeywords = true } label: {
                    VStack(alignment: .leading, spacing: 8) {
                        FlowLayout(spacing: 6) {
                            ForEach((d.keywords ?? []).prefix(6), id: \.self) { Chip(text: $0) }
                        }
                        Text("All keywords, sounds and actions ›")
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    .foregroundStyle(.black)
                }
                .buttonStyle(.plain)
                .padding(.top, 4)
            }
        }
    }

    /// The other clips of the shoot, in recording order, this one marked. Tap one to play it here.
    @ViewBuilder private var folderRow: some View {
        if let f = folder, f.clips.count > 1 {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    Text("From this folder").font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary)
                        .textCase(.uppercase)
                    Rectangle().fill(Color.black.opacity(0.08)).frame(height: 1)
                }
                .padding(.horizontal, 20)
                HStack(spacing: 10) {
                    if let name = f.folder {
                        Text("\(name) · \(f.clips.count) clips").font(.system(size: 12)).foregroundStyle(.secondary)
                            .lineLimit(1).truncationMode(.middle)
                    }
                    Spacer(minLength: 0)
                    // The whole shoot in the grid, in filming order, on this clip.
                    Button {
                        app.search.openFolder(f, current: hit.id)
                        app.path = []
                    } label: {
                        Label("Open Folder", systemImage: "square.grid.2x2").font(.system(size: 12, weight: .medium))
                            .padding(.vertical, 10).padding(.leading, 12)
                            .contentShape(Rectangle())  // an easy target, not just the text
                    }
                    .buttonStyle(.plain).foregroundStyle(.black.opacity(0.7))
                }
                .padding(.horizontal, 20)
                ScrollViewReader { scroller in
                    ScrollView(.horizontal, showsIndicators: false) {
                        LazyHStack(alignment: .top, spacing: 10) {
                            ForEach(f.clips.compactMap { $0.clip.hit }, id: \.id) { h in
                                FolderTile(hit: h, current: h.id == hit.id) {
                                    guard h.id != hit.id else { return }
                                    var next = h
                                    next.time = 0  // another clip of the shoot: from its start
                                    hit = next
                                }
                                .id(h.id)
                            }
                        }
                        .padding(.horizontal, 20)
                    }
                    .onAppear { scroller.scrollTo(hit.id, anchor: .center) }
                    .onChange(of: hit.id) { withAnimation { scroller.scrollTo(hit.id, anchor: .center) } }
                }
            }
            .padding(.bottom, 30)
            .transition(.opacity)
        }
    }

    private func loadDetails() async {
        if details != nil { details = nil }
        guard let (data, _) = try? await app.get("api/clip", query: [URLQueryItem(name: "id", value: hit.id)]),
              let d = try? JSONDecoder().decode(ClipDetails.self, from: data) else { return }
        withAnimation(.easeOut(duration: 0.25)) { details = d }
    }

    private func loadFolder() async {
        // Same shoot: keep the row (only the marker moves).
        if folder?.clips.contains(where: { $0.clip.id == hit.id }) == true { return }
        guard let (data, _) = try? await app.get("api/folder", query: [URLQueryItem(name: "id", value: hit.id)]),
              let f = try? JSONDecoder().decode(FolderResponse.self, from: data) else { return }
        withAnimation(.easeOut(duration: 0.25)) { folder = f }
        #if DEBUG
        if let i = DebugLaunch.folderTap, f.clips.indices.contains(i - 1), var h = f.clips[i - 1].clip.hit {
            try? await Task.sleep(for: .seconds(4))
            h.time = 0
            hit = h
        }
        #endif
    }

    // MARK: Playing

    private func play(at t: Double) {
        load?.cancel()
        if case .playing(let p) = playback { p.pause() }
        playback = .loading
        let tapped = Date()
        let q = quality
        load = Task {
            if q != .original && !hit.is360, await stream(q, at: t, tapped: tapped) { return }
            guard !Task.isCancelled else { return }
            await playFile(at: t, tapped: tapped)
        }
    }

    /// HLS from the Mac: it starts converting at `t` when asked for the playlist, and the playlist's
    /// start tag makes the player begin there. False if it didn't work (then the file is tried).
    private func stream(_ q: PlayQuality, at t: Double, tapped: Date) async -> Bool {
        guard let url = app.mediaURL("api/stream/index.m3u8", query: [
            URLQueryItem(name: "id", value: hit.id), URLQueryItem(name: "q", value: q.stream),
            URLQueryItem(name: "lut", value: "1"), URLQueryItem(name: "start", value: String(format: "%.2f", t))]) else { return false }
        let item = AVPlayerItem(url: url)
        let p = AVPlayer(playerItem: item)
        // The Mac makes segments faster than they play: start on the first one instead of
        // waiting for AVPlayer's own buffer estimate.
        p.automaticallyWaitsToMinimizeStalling = false
        streaming = true
        guard await ready(item) else {
            if !Task.isCancelled {
                Self.log("stream failed \(hit.name): \(item.error?.localizedDescription ?? "?")")
                streaming = false
            }
            return Task.isCancelled
        }
        if abs(p.currentTime().seconds - t) > 2.5 {  // no start tag honoured: seek there
            await p.seek(to: CMTime(seconds: t, preferredTimescale: 600), toleranceBefore: .zero,
                         toleranceAfter: CMTime(seconds: 0.5, preferredTimescale: 600))
        }
        guard !Task.isCancelled else { return true }
        start(p, tapped: tapped, label: q.label)
        return true
    }

    /// The file itself (/video): asks for the first bytes before handing the URL to AVPlayer, so a
    /// 415 (.MTS and friends) gets a message instead of a broken player.
    private func playFile(at t: Double, tapped: Date) async {
        streaming = false
        guard let url = app.mediaURL("video/\(hit.id)", query: [URLQueryItem(name: "quality", value: "light")]) else {
            playback = .failed; return
        }
        do {
            let (_, code) = try await app.get("video/\(hit.id)", query: [URLQueryItem(name: "quality", value: "light")],
                                              headers: ["Range": "bytes=0-1"], allow: [200, 206, 415])
            if code == 415 { playback = .unsupported; return }
        } catch {
            if Task.isCancelled { return }
            playback = .failed
            return
        }
        let asset = AVURLAsset(url: url)
        var item = AVPlayerItem(asset: asset)
        if let lut = await loadLUT(), let graded = await LUT.item(for: asset, lut: lut) {
            item = graded
        }
        let p = AVPlayer(playerItem: item)
        if t > 0.5 {
            await p.seek(to: CMTime(seconds: t, preferredTimescale: 600),
                         toleranceBefore: .zero, toleranceAfter: CMTime(seconds: 0.2, preferredTimescale: 600))
        }
        guard !Task.isCancelled else { return }
        start(p, tapped: tapped, label: "Original")
    }

    private func start(_ p: AVPlayer, tapped: Date, label: String) {
        // Timing: tap -> the first decoded frame (a frame output on the item, so "playing" with a
        // black picture doesn't count).
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
        p.currentItem?.add(output)
        playback = .playing(p)
        p.play()
        // The video's real shape (the hit's aspect can be missing or from another quality).
        Task {
            for _ in 0..<40 {
                if Task.isCancelled { return }
                if let size = p.currentItem?.presentationSize, size.width > 0, size.height > 0 {
                    videoAspect = size.width / size.height
                    return
                }
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
        let name = hit.name
        Task {
            while Date().timeIntervalSince(tapped) < 60 {
                if Task.isCancelled { return }
                let t = output.itemTime(forHostTime: CACurrentMediaTime())
                if p.timeControlStatus == .playing, output.hasNewPixelBuffer(forItemTime: t) {
                    Self.log(String(format: "first frame %.2f s · %@ · %@ · at %.1f s", Date().timeIntervalSince(tapped),
                                    label, name, p.currentTime().seconds))
                    #if DEBUG
                    if let jump = DebugLaunch.seek { await Self.measureSeek(p, output: output, by: jump, label: label) }
                    #endif
                    return
                }
                try? await Task.sleep(for: .milliseconds(15))
            }
            Self.log("no frame after 60 s · \(label) · \(name) · \(p.currentItem?.error?.localizedDescription ?? "no error")")
        }
    }

    /// Waits for the item to be ready (true) or to fail (false).
    private func ready(_ item: AVPlayerItem) async -> Bool {
        while !Task.isCancelled {
            switch item.status {
            case .readyToPlay: return true
            case .failed: return false
            default: try? await Task.sleep(for: .milliseconds(15))
            }
        }
        return false
    }

    static func log(_ s: String) { NSLog("VFTIMING %@", s) }

    #if DEBUG
    /// -VFSeek <s>: 3 s after the first frame, jump that far ahead and time the next frame there.
    static func measureSeek(_ p: AVPlayer, output: AVPlayerItemVideoOutput, by jump: Double, label: String) async {
        try? await Task.sleep(for: .seconds(3))
        let target = p.currentTime().seconds + jump
        let begin = Date()
        let done = await p.seek(to: CMTime(seconds: target, preferredTimescale: 600))
        while Date().timeIntervalSince(begin) < 60 {
            let t = output.itemTime(forHostTime: CACurrentMediaTime())
            if p.timeControlStatus == .playing, abs(t.seconds - target) < 5, output.hasNewPixelBuffer(forItemTime: t) {
                log(String(format: "seek +%.0f s: frame after %.2f s · %@ · at %.1f s (finished %@)", jump,
                           Date().timeIntervalSince(begin), label, t.seconds, done ? "yes" : "no"))
                return
            }
            try? await Task.sleep(for: .milliseconds(15))
        }
        log("seek +\(jump) s: no frame after 60 s · \(label)")
    }
    #endif

    /// The clip's log -> Rec.709 LUT (Sony S-Log3, DJI D-Log M), when it has one.
    private func loadLUT() async -> CIFilter? {
        guard let (data, code) = try? await app.get("lut/\(hit.id)", allow: [200, 404]), code == 200,
              let text = String(data: data, encoding: .utf8) else { return nil }
        return LUT.filter(text)
    }
}

/// In / Out points under the clip page's video: set them where the video is, and Download then
/// saves only that part. The strip shows the clip, the chosen part and where you are; tap it to jump.
struct PartBar: View {
    let player: AVPlayer
    @Binding var inPoint: Double?
    @Binding var outPoint: Double?
    /// The clip's length when the player doesn't know it (a stream still being converted).
    let fallbackDuration: Double
    @State private var now: Double = 0
    @State private var itemDuration: Double = 0
    @State private var observer: Any?
    @State private var playingPart = false

    private var duration: Double { itemDuration > 0 ? itemDuration : fallbackDuration }
    private var hasPoints: Bool { inPoint != nil || outPoint != nil }

    var body: some View {
        VStack(spacing: 8) {
            HStack(spacing: 12) {
                strip
                label
            }
            HStack(spacing: 8) {
                pill("Set In", icon: "arrow.right.to.line") { setIn() }
                    .accessibilityHint("The part to download starts here")
                pill("Set Out", icon: "arrow.left.to.line") { setOut() }
                    .accessibilityHint("The part to download ends here")
                Spacer(minLength: 0)
                if hasPoints {
                    pill("Play Part", icon: "play.fill") { playPart() }
                        .disabled(inPoint == nil)
                        .opacity(inPoint == nil ? 0.4 : 1)
                    Button { inPoint = nil; outPoint = nil; playingPart = false } label: {
                        Image(systemName: "xmark.circle.fill").font(.system(size: 20))
                            .foregroundStyle(Color.black.opacity(0.25))
                            .frame(width: 34, height: 34)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Clear the In and Out points")
                }
            }
        }
        .sensoryFeedback(.selection, trigger: inPoint)
        .sensoryFeedback(.selection, trigger: outPoint)
        .onAppear { watch() }
        .onDisappear {
            if let observer { player.removeTimeObserver(observer) }
            observer = nil
        }
    }

    private func pill(_ title: String, icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Label(title, systemImage: icon)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(Color.black.opacity(0.75))
                .padding(.horizontal, 11).padding(.vertical, 7)
                .background(Color.black.opacity(0.05), in: Capsule())
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
    }

    /// The whole clip; the chosen part darker; a line where the video is. Tap to jump there.
    private var strip: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let x = { (t: Double) in duration > 0 ? CGFloat(min(1, max(0, t / duration))) * w : 0 }
            ZStack(alignment: .leading) {
                Capsule().fill(Color.black.opacity(0.07))
                if let a = inPoint ?? (outPoint != nil ? 0 : nil),
                   let b = outPoint ?? (inPoint != nil ? duration : nil), b > a {
                    Capsule().fill(Color.black.opacity(0.45))
                        .frame(width: max(x(b) - x(a), 3))
                        .offset(x: x(a))
                }
                Capsule().fill(Color.black.opacity(0.85)).frame(width: 2, height: 16).offset(x: x(now) - 1)
            }
            .frame(height: 6)
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())  // the whole height is the target, not the 6 pt line
            .onTapGesture { p in
                guard duration > 0 else { return }
                playingPart = false
                seek(duration * Double(max(0, min(1, p.x / max(w, 1)))))
            }
        }
        .frame(height: 30)
        .accessibilityElement()
        .accessibilityLabel("Clip timeline")
        .accessibilityValue(Self.clock(now))
    }

    private var label: some View {
        let a = inPoint.map(Self.clock) ?? "–", b = outPoint.map(Self.clock) ?? "–"
        let len = (inPoint != nil && outPoint != nil && outPoint! > inPoint!) ? " · \(Self.clock(outPoint! - inPoint!))" : ""
        return Text(hasPoints ? "\(a) → \(b)\(len)" : "No part chosen")
            .font(.system(size: 12).monospacedDigit())
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .fixedSize()
    }

    private func watch() {
        guard observer == nil else { return }
        observer = player.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 10), queue: .main) { t in
            MainActor.assumeIsolated { tick(t) }
        }
    }

    private func tick(_ t: CMTime) {
        now = max(0, t.seconds.isFinite ? t.seconds : 0)
        if let d = player.currentItem?.duration.seconds, d.isFinite, d > 0 { itemDuration = d }
        // Play Part stops at the Out point.
        if playingPart, let o = outPoint, now >= o {
            player.pause()
            playingPart = false
        }
    }

    private var current: Double {
        let t = player.currentTime().seconds
        return t.isFinite ? max(0, t) : now
    }

    private func setIn() {
        let t = current
        inPoint = t
        if let o = outPoint, o <= t { outPoint = nil }
    }

    private func setOut() {
        let t = current
        outPoint = t
        if let i = inPoint, i >= t { inPoint = nil }
    }

    private func playPart() {
        guard let a = inPoint else { return }
        seek(a)
        playingPart = outPoint != nil
        player.play()
    }

    private func seek(_ t: Double) {
        now = t
        player.seek(to: CMTime(seconds: t, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
    }

    /// 83.4 -> "1:23"; an hour and more -> "1:02:03".
    static func clock(_ t: Double) -> String {
        let s = Int(max(0, t).rounded(.down))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
                         : String(format: "%d:%02d", s / 60, s % 60)
    }
}

/// A clip of the folder row: 16:9 thumbnail, its time; the one playing is outlined.
struct FolderTile: View {
    @Environment(AppModel.self) private var app
    let hit: Hit
    let current: Bool
    let open: () -> Void
    @State private var image: UIImage?

    var body: some View {
        Button(action: open) {
            VStack(alignment: .leading, spacing: 4) {
                Color(white: 0.94)
                    .frame(width: 144, height: 81)
                    .overlay {
                        if let image { Image(uiImage: image).resizable().scaledToFill().transition(.opacity) }
                    }
                    .clipShape(RoundedRectangle(cornerRadius: 6))
                    .overlay {
                        RoundedRectangle(cornerRadius: 6)
                            .strokeBorder(Color.black.opacity(current ? 0.85 : 0), lineWidth: 2.5)
                    }
                    .overlay(alignment: .bottomTrailing) {
                        if let d = formatDuration(hit.duration) {
                            Text(d).font(.system(size: 9, weight: .medium).monospacedDigit())
                                .foregroundStyle(.white)
                                .padding(.horizontal, 4).padding(.vertical, 1)
                                .background(.black.opacity(0.45), in: Capsule())
                                .padding(4)
                        }
                    }
                HStack(spacing: 4) {
                    if current {
                        Image(systemName: "play.fill").font(.system(size: 8))
                        Text("Playing").font(.system(size: 11, weight: .semibold))
                    } else {
                        Text(hit.date?.formatted(date: .omitted, time: .shortened) ?? hit.name)
                            .font(.system(size: 11))
                    }
                }
                .foregroundStyle(current ? Color.black.opacity(0.85) : Color.secondary)
                .lineLimit(1)
            }
            .frame(width: 144)
        }
        .buttonStyle(.plain)
        .onAppear { if image == nil { image = Thumbs.cached(hit.thumb) } }
        .task(id: hit.thumb) {
            guard image == nil, let img = await Thumbs.load(hit.thumb, app: app) else { return }
            withAnimation(.easeOut(duration: 0.3)) { image = img }
        }
    }
}

/// The side panel: keywords, actions, sounds. Tapping one searches for it.
struct KeywordsPanel: View {
    let details: ClipDetails?
    let search: (String) -> Void

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                if let d = details {
                    section("Keywords", d.keywords)
                    section("Your keywords", d.tags)
                    section("Actions", d.actions)
                    section("Sounds", d.sounds)
                    if [d.keywords, d.tags, d.actions, d.sounds].allSatisfy({ ($0 ?? []).isEmpty }) {
                        Text("No keywords for this clip yet.").font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                } else {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                }
            }
            .padding(.horizontal, 20)
            .padding(.top, 28)
        }
        .background(Color.white)
    }

    @ViewBuilder private func section(_ title: String, _ words: [String]?) -> some View {
        if let words, !words.isEmpty {
            HStack(spacing: 10) {
                Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary).textCase(.uppercase)
                Rectangle().fill(Color.black.opacity(0.08)).frame(height: 1)
            }
            .padding(.bottom, 10)
            FlowLayout(spacing: 6) {
                ForEach(words, id: \.self) { w in
                    Button { search(w) } label: { Chip(text: w, strong: title == "Your keywords") }
                        .buttonStyle(.plain)
                }
            }
            .padding(.bottom, 24)
        }
    }
}

/// The Mac app's keyword chip, a touch larger for fingers.
/// "Song Title - Artist": a keyword naming a song you played (title and artist around a dash).
func isSongKeyword(_ s: String) -> Bool {
    s.range(of: #"\S\s+[-–—]\s+\S"#, options: .regularExpression) != nil
}

struct Chip: View {
    let text: String
    var strong = false

    var body: some View {
        HStack(spacing: 5) {
            if strong && isSongKeyword(text) {
                Image(systemName: "music.note").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
            }
            Text(text).font(.system(size: 14))
        }
            .foregroundStyle(.black.opacity(0.8))
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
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

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}


/// The download sheet as opened: with the In / Out part at that moment.
struct DownloadRequest: Identifiable {
    let id = UUID()
    let part: ClosedRange<Double>?
}


/// Where a clip or photo was shot (vf/places.py): its own GPS, or a "maybe" taken from footage
/// with GPS shot in the same folder or on the same day.
struct GPSPlace: Decodable, Hashable {
    let lat: Double
    let lon: Double
    var maybe: Bool? = nil
    var from: String? = nil   // the file the guess comes from
    var how: String? = nil    // folder / day / time
    var source: MediaItem? = nil  // that photo or clip: tap to open it
    var radius: Double? = nil     // metres the guess may be off ("between" days)
    var from2: String? = nil      // "between": the day after's footage
    var mine: Bool? = nil         // put there by hand on the Mac

    var coordinate: CLLocationCoordinate2D { CLLocationCoordinate2D(latitude: lat, longitude: lon) }
    var isGuess: Bool { maybe == true }

    private enum K: String, CodingKey { case lat, lon, maybe, from, how, source, radius, from2, mine }
    init(from d: Decoder) throws {
        let c = try d.container(keyedBy: K.self)
        lat = try c.decode(Double.self, forKey: .lat)
        lon = try c.decode(Double.self, forKey: .lon)
        maybe = try c.decodeIfPresent(Bool.self, forKey: .maybe)
        from = try c.decodeIfPresent(String.self, forKey: .from)
        how = try c.decodeIfPresent(String.self, forKey: .how)
        source = try? c.decodeIfPresent(MediaItem.self, forKey: .source)
        radius = try c.decodeIfPresent(Double.self, forKey: .radius)
        from2 = try c.decodeIfPresent(String.self, forKey: .from2)
        mine = try c.decodeIfPresent(Bool.self, forKey: .mine)
    }
    static func == (a: GPSPlace, b: GPSPlace) -> Bool {
        a.lat == b.lat && a.lon == b.lon && a.maybe == b.maybe && a.from == b.from
    }
    func hash(into h: inout Hasher) { h.combine(lat); h.combine(lon); h.combine(from) }
}

/// A small map: a pin, or for a guess a dashed circle and where the guess comes from. Tap to open Maps.
struct PlaceMap: View {
    let gps: GPSPlace
    /// "Not here" on a guess: "file", "folder" or "camera" (that camera on that day).
    var onNo: ((String) -> Void)? = nil
    @Environment(AppModel.self) private var app
    @State private var name: String?
    @State private var openClip: Hit?          // the clip a guess comes from, in a sheet
    @State private var openPhoto: MediaItem?   // the photo a guess comes from

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Text(gps.isGuess ? "MAYBE HERE" : "LOCATION")
                    .font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                if let name { Text(name).font(.system(size: 13)).foregroundStyle(.black.opacity(0.7)).lineLimit(1) }
                Spacer(minLength: 0)
                if gps.isGuess, let onNo {
                    Menu {
                        Button("Not here") { onNo("file") }
                        Button("Nothing in this folder was here") { onNo("folder") }
                        Button("Nothing from this camera that day") { onNo("camera") }
                    } label: {
                        Text("Not here").font(.system(size: 13, weight: .medium))
                    }
                }
            }
            Map(initialPosition: .region(MKCoordinateRegion(center: gps.coordinate,
                                                            latitudinalMeters: gps.isGuess ? max(6000, (gps.radius ?? 1500) * 3) : 2500,
                                                            longitudinalMeters: gps.isGuess ? max(6000, (gps.radius ?? 1500) * 3) : 2500)),
                interactionModes: []) {
                if gps.isGuess {
                    MapCircle(center: gps.coordinate, radius: gps.radius ?? 1500)
                        .foregroundStyle(Color.orange.opacity(0.18))
                        .stroke(Color.orange, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3]))
                } else {
                    Marker("", coordinate: gps.coordinate).tint(gps.mine == true ? .blue : .red)
                }
            }
            .frame(height: 170)
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .onTapGesture { openInMaps() }
            .id(gps)
            if gps.isGuess, let from = gps.from {
                Text(gps.how == "synced" ? "No GPS in this file: the cameras are synced, so at this moment you were on the way between \(from) and \(gps.from2 ?? from) (within about \(String(format: "%.1f", (gps.radius ?? 1000) / 1000)) km)."
                     : gps.how == "between" ? "No GPS that day: you were here the day before (\(from)) and after (\(gps.from2 ?? "")), so somewhere within about \(Int(((gps.radius ?? 5000) / 1000).rounded())) km."
                     : gps.how == "folder" ? "No GPS in this file: \(from), from the same shoot, was here."
                     : gps.how == "day" ? "No GPS in this file: everything with GPS that day (like \(from)) was here."
                     : "No GPS in this file: \(from), a few hours apart that day, was here.")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let src = gps.source {
                    Button {
                        if src.isVideo { openClip = src.hit } else { openPhoto = src }
                    } label: {
                        Label("Open \(src.name ?? from)", systemImage: src.isVideo ? "video" : "photo")
                            .font(.system(size: 13, weight: .medium))
                    }
                    .buttonStyle(.plain).foregroundStyle(Color.accentColor)
                }
            }
        }
        .sheet(item: $openClip) { h in
            NavigationStack {
                ClipView(hit: h).navigationDestination(for: Hit.self) { ClipView(hit: $0) }
            }
            .environment(app)
        }
        .fullScreenCover(item: $openPhoto) { m in
            PhotoViewer(items: [m], current: m.id) { h in
                openPhoto = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { openClip = h }
            }
            .environment(app)
        }
        .task(id: gps) {
            name = nil
            if let p = try? await CLGeocoder().reverseGeocodeLocation(CLLocation(latitude: gps.lat, longitude: gps.lon)).first {
                name = [p.locality ?? p.name, p.administrativeArea ?? p.country].compactMap { $0 }.joined(separator: ", ")
            }
        }
    }

    private func openInMaps() {
        let item = MKMapItem(placemark: MKPlacemark(coordinate: gps.coordinate))
        item.name = name
        item.openInMaps(launchOptions: [MKLaunchOptionsMapCenterKey: NSValue(mkCoordinate: gps.coordinate)])
    }
}


/// "Not here": the guessed place is wrong for this clip or photo, its folder, or its camera that day.
func placeNo(_ app: AppModel, id: String, scope: String) async -> Bool {
    guard let body = try? JSONSerialization.data(withJSONObject: ["id": id, "scope": scope]),
          let (_, code) = try? await app.post("api/places/no", body: body, timeout: 20) else { return false }
    return code == 200
}
