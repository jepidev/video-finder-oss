import AVFoundation
import AVKit
import AppKit
import SwiftUI

/// What /api/timeline returns: a shoot's clips on one time axis, one track per camera.
struct ShootTimeline: Decodable {
    struct Track: Decodable, Identifiable {
        let name: String
        let clips: Int
        let offset: Double?   // seconds added to this camera's clock to reach the shared timeline
        let synced: Bool
        var id: String { name }
        var label: String { name.hasPrefix("? ") ? String(name.dropFirst(2)) : name }
    }
    struct Frame: Decodable { let thumb: String; let t: Double }
    struct Clip: Decodable, Identifiable {
        let id: String
        let name: String
        let path: String
        let track: String
        let start: Double       // shared timeline, seconds since 1970
        let duration: Double
        let synced: Bool
        let how: String         // reference / sound / clock / unsynced
        let lut: String?
        let preview: String?
        let light: String?
        let lens360: Lens360?
        let frames: [Frame]
        var end: Double { start + duration }
    }
    let name: String
    let reference: String?
    let tracks: [Track]
    let clips: [Clip]

    /// The main stretch of the day: the biggest run of synced clips (any clips if none are synced)
    /// without a 2-hour break. A shoot folder can hold a clip from another day, and an unsynced
    /// camera's clock can be hours off; those stay outside.
    var span: (Double, Double) {
        let synced = tracks.contains(where: \.synced)
        let shown = clips.filter { $0.synced || !synced }.sorted { $0.start < $1.start }
        var best: (Double, Double, Int) = (0, 1, 0)
        var lo = shown.first?.start ?? 0, hi = lo, n = 0
        for c in shown {
            if c.start - hi > 7200 { lo = c.start; hi = c.start; n = 0 }
            hi = max(hi, c.end)
            n += 1
            if n > best.2 { best = (lo, hi, n) }
        }
        return (best.0, max(best.1, best.0 + 1))
    }
}

/// Real time <-> a timeline with the empty stretches (no camera recording) cut out, so the
/// recordings sit back to back. v = position on that timeline, in seconds.
struct Gapless {
    private(set) var segments: [(t0: Double, t1: Double, v0: Double)] = []
    var total: Double { segments.last.map { $0.v0 + $0.t1 - $0.t0 } ?? 1 }

    init(clips: [ShootTimeline.Clip], span: (Double, Double)) {
        var spans = clips.map { (max($0.start, span.0), min($0.end, span.1)) }.filter { $0.1 > $0.0 }.sorted { $0.0 < $1.0 }
        var merged: [(Double, Double)] = []
        for s in spans {
            if let last = merged.last, s.0 <= last.1 + 1 { merged[merged.count - 1].1 = max(last.1, s.1) } else { merged.append(s) }
        }
        var v = 0.0
        for m in merged {
            segments.append((m.0, m.1, v))
            v += m.1 - m.0
        }
        spans = []
    }

    func toV(_ t: Double) -> Double {
        for s in segments where t < s.t1 { return s.v0 + max(0, t - s.t0) }  // in a gap: where the next starts
        return total
    }

    func toT(_ v: Double) -> Double {
        for s in segments where v < s.v0 + s.t1 - s.t0 { return s.t0 + max(0, v - s.v0) }
        return segments.last?.t1 ?? 0
    }

    /// The start of the next recording after t, if t is in an empty stretch.
    func resume(after t: Double) -> Double? {
        if segments.contains(where: { $0.t0 <= t && t < $0.t1 }) { return nil }
        return segments.first { $0.t0 > t }?.t0
    }
}

/// The playhead, observed only by the few views that draw it.
@MainActor
final class PlayheadClock: ObservableObject {
    @Published var time: Double = 0
}

/// Plays every camera of a shoot together: for each track, the clip under the playhead, in step.
@MainActor
final class MultiCam: ObservableObject {
    struct Lane {
        var clipID: String?
        var player: AVPlayer?
        var view: View360?
        var aspect: CGFloat = 16 / 9
    }
    @Published private(set) var lanes: [String: Lane] = [:]
    /// Moves 10 times a second while playing: kept out of @Published so only the views that show
    /// it (the playhead line, the time) redraw, not every clip of the timeline. A redraw that size
    /// on every tick is what made play/pause and the spacebar feel stuck.
    let clock = PlayheadClock()
    var playhead: Double {
        get { clock.time }
        set { clock.time = newValue }
    }
    /// Each camera's clips, worked out once (the timeline draws them on every pan).
    lazy var clipsByTrack: [String: [ShootTimeline.Clip]] = Dictionary(grouping: data.clips, by: \.track)
    lazy var gapless = Gapless(clips: data.clips, span: data.span)
    /// Gaps hidden: playback runs straight from one recording to the next.
    var skipGaps = false
    @Published private(set) var playing = false
    @Published var audible: String          // the camera you chose to hear
    @Published private(set) var heard = ""  // the one actually heard: yours, or one that's recording

    let data: ShootTimeline
    private let engine: Engine
    private var timer: Timer?
    private var wallStart = Date()
    private var headStart = 0.0
    private var lastFix: [String: Date] = [:]  // when each track was last nudged back in step

    init(data: ShootTimeline, engine: Engine, at: Double?) {
        self.data = data
        self.engine = engine
        audible = data.reference ?? data.tracks.first?.name ?? ""
        playhead = at ?? data.span.0
    }

    func clip(on track: String, at t: Double) -> ShootTimeline.Clip? {
        data.clips.first { $0.track == track && $0.start <= t && t < $0.end }
    }

    /// Move the playhead; every track shows its clip at that moment (exact when you let go).
    func seek(_ t: Double, exact: Bool = true) {
        playhead = min(max(t, data.span.0), data.span.1)
        lastFix = [:]  // a seek you asked for moves every player now
        if playing { headStart = playhead; wallStart = Date() }
        for track in data.tracks { update(track.name, exact: exact) }
    }

    func play() {
        guard !playing else { return }
        if playhead >= data.span.1 - 0.5 { playhead = data.span.0 }
        playing = true
        headStart = playhead
        wallStart = Date()
        for track in data.tracks { update(track.name, exact: true) }
        timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tick() }
        }
    }

    func pause() {
        playing = false
        timer?.invalidate()
        timer = nil
        for lane in lanes.values { lane.player?.pause() }
    }

    func stop() {
        pause()
        for lane in lanes.values { lane.player?.replaceCurrentItem(with: nil) }
        lanes = [:]
    }

    func hear(_ track: String) {
        audible = track
        updateSound()
    }

    /// Your camera when it's recording here, else the first one that is; back to yours when it
    /// records again.
    private func updateSound() {
        let playingNow = data.tracks.map(\.name).filter { lanes[$0]?.player != nil }
        let pick = playingNow.contains(audible) ? audible : (playingNow.first ?? audible)
        if pick != heard { heard = pick }
        for (name, lane) in lanes { lane.player?.isMuted = name != pick }
    }

    /// Next / previous moment where any camera starts recording.
    func jump(forward: Bool) {
        let starts = data.clips.map(\.start).filter { $0 >= data.span.0 && $0 <= data.span.1 }
        let t = forward ? starts.filter { $0 > playhead + 0.5 }.min() : starts.filter { $0 < playhead - 0.5 }.max()
        if let t { seek(t) }
    }

    private func tick() {
        // Follow a video that's really playing (the one you hear first): a clock of our own runs
        // ahead while files load, and chasing it makes every player re-seek and stutter.
        let lead = ([heard] + data.tracks.map(\.name)).lazy.compactMap { name -> Double? in
            guard let lane = self.lanes[name], let p = lane.player, p.timeControlStatus == .playing,
                  let c = self.data.clips.first(where: { $0.id == lane.clipID }) else { return nil }
            let t = p.currentTime().seconds
            return t.isFinite ? c.start + t : nil
        }.first
        if let lead {
            playhead = lead
            headStart = lead
            wallStart = Date()
        } else {
            playhead = headStart + Date().timeIntervalSince(wallStart)
        }
        if playhead >= data.span.1 { pause(); return }
        if skipGaps, let next = gapless.resume(after: playhead) {  // nobody recording: jump ahead
            playhead = next
            headStart = next
            wallStart = Date()
            lastFix = [:]
        }
        for track in data.tracks { update(track.name, exact: false) }
    }

    private func update(_ track: String, exact: Bool) {
        let c = clip(on: track, at: playhead)
        let lane = lanes[track] ?? Lane()
        if c?.id != lane.clipID {
            lane.player?.pause()
            lanes[track] = Lane(clipID: c?.id)  // nothing recording here, or a new clip to open
            updateSound()
            if let c { load(track, c) }
            return
        }
        guard let c, let p = lane.player else { return }
        let local = playhead - c.start
        let tol = exact ? CMTime.zero : CMTime(seconds: 0.15, preferredTimescale: 600)
        if !playing {
            if p.rate != 0 { p.pause() }
            p.seek(to: CMTime(seconds: local, preferredTimescale: 600), toleranceBefore: tol, toleranceAfter: tol)
        } else {
            // Still loading: let it start; it's nudged once it plays.
            if p.timeControlStatus == .waitingToPlayAtSpecifiedRate { return }
            let off = abs(p.currentTime().seconds - local)
            if off > 0.5, Date().timeIntervalSince(lastFix[track] ?? .distantPast) > 1.5 {
                lastFix[track] = Date()
                p.seek(to: CMTime(seconds: local, preferredTimescale: 600), toleranceBefore: tol, toleranceAfter: tol)
            }
            if p.rate == 0 { p.play() }
        }
    }

    private func load(_ track: String, _ c: ShootTimeline.Clip) {
        Task {
            let hit = hitFor(c, at: playhead - c.start)
            let view = hit.is360 ? View360(yaw: hit.startYaw, lens: hit.lens360) : nil
            // Several play at once: the light copies, coloured at tile size.
            let (item, asset) = await hit.playerItem(lut: engine.filter(c.lut), view: view, light: true, maxWidth: 1280)
            var aspect: CGFloat = 16 / 9
            if !hit.is360, let t = try? await asset.loadTracks(withMediaType: .video).first,
               let (size, transform) = try? await t.load(.naturalSize, .preferredTransform) {
                let shown = size.applying(transform)
                if shown.width != 0, shown.height != 0 { aspect = abs(shown.width / shown.height) }
            }
            guard lanes[track]?.clipID == c.id else { return }  // the playhead moved on meanwhile
            let p = AVPlayer(playerItem: item)
            p.isMuted = true  // updateSound picks who's heard once it's in
            await p.seek(to: CMTime(seconds: playhead - c.start, preferredTimescale: 600),
                         toleranceBefore: .zero, toleranceAfter: .zero)
            guard lanes[track]?.clipID == c.id else { return }
            lanes[track] = Lane(clipID: c.id, player: p, view: view, aspect: aspect)
            updateSound()
            if playing { p.play() }
        }
    }

    func hitFor(_ c: ShootTimeline.Clip, at t: Double) -> Hit {
        let f = c.frames.first
        return Hit(id: c.id, path: c.path, lut: c.lut,
                   thumbnail: URL(string: f?.thumb ?? "", relativeTo: engine.base)?.absoluteURL ?? engine.base,
                   time: min(max(t, 0), max(c.duration - 0.2, 0)), preview: c.preview, light: c.light, lens360: c.lens360)
    }
}

/// A shoot played as a multicam: every camera recording at the playhead, side by side, with an
/// editor-style timeline underneath (one row per camera). Drag the timeline to scrub, pinch or
/// −/+ to zoom; the master camera sets the clock and its gaps are shaded.
struct TimelineView: View {
    @EnvironmentObject var engine: Engine
    @StateObject private var mc: MultiCam
    let data: ShootTimeline

    @State private var master = ""
    @State private var zoom = 1.0        // 1 = the whole stretch fits
    @State private var viewStart = 0.0   // left edge of the visible window (shared time)
    @State private var pinchStart: Double?
    @State private var showGaps = true
    @State private var job: SyncJob?                 // a sync running or just finished
    @State private var aligning: SyncJob.Pair?       // lining up two clips by hand
    @State private var scrollMonitor: Any?           // wheel / trackpad over the timeline
    @State private var keyMonitor: Any?              // space = play/pause, wherever the focus is
    @State private var timelineRect: CGRect = .zero  // where the timeline is in the window
    @State private var pannedAt = Date.distantPast   // you scrolled: stop following the playhead a moment

    private let rowHeight = 44.0
    private let rulerHeight = 34.0
    private let bg = Color.white
    private let panel = Color.black.opacity(0.045)

    init(data: ShootTimeline, engine: Engine, at: Double?) {
        self.data = data
        _mc = StateObject(wrappedValue: MultiCam(data: data, engine: engine, at: at))
    }

    private var span: (Double, Double) { data.span }
    /// Positions on screen are in "timeline seconds": real time with gaps shown, real time with the
    /// empty stretches cut out without.
    private var compact: Bool { !showGaps }
    private var vSpan: (Double, Double) { compact ? (0, mc.gapless.total) : span }
    private func toV(_ t: Double) -> Double { compact ? mc.gapless.toV(t) : t }
    private func toT(_ v: Double) -> Double { compact ? mc.gapless.toT(v) : v }
    private var windowLength: Double { (vSpan.1 - vSpan.0) / zoom }
    private var masterOffset: Double { data.tracks.first { $0.name == master }?.offset ?? 0 }
    /// One camera only: nothing to line up with, so no "not synced" and no Sync.
    private var oneCamera: Bool { data.tracks.count < 2 }

    private var masterIsSynced: Bool { data.tracks.first { $0.name == master }?.synced ?? false }

    var body: some View {
        VStack(spacing: 0) {
            topBar
            players
                .padding(.horizontal, 28)
                .padding(.vertical, 16)
            Divider()
            if let job, job.state != "idle" { syncBanner(job) }
            transport
            timeline
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
        }
        .background(bg)
        .overlay {
            if let pair = aligning, let a = data.clips.first(where: { $0.id == pair.a_id }),
               let b = data.clips.first(where: { $0.id == pair.b_id }) {
                AlignView(a: a, b: b, hit: mc.hitFor) { ta, tb in
                    aligning = nil
                    Task { await runSync { await engine.syncPair(a: a.id, ta: ta, b: b.id, tb: tb) } }
                } cancel: { aligning = nil }
            }
        }
        .onAppear {
            // Phones set their clock from the network: when one is synced, it's the true time.
            master = data.tracks.first { $0.synced && $0.name.localizedCaseInsensitiveContains("iphone") }?.name
                ?? data.reference ?? data.tracks.first?.name ?? ""
            mc.seek(mc.playhead)
            center()
            mc.play()
        }
        .onDisappear { mc.stop() }
        .onReceive(mc.clock.$time) { _ in follow() }
    }

    // MARK: Top

    private var topBar: some View {
        ZStack {
            Text(data.name).font(.system(size: 13, weight: .semibold))
            HStack {
                Button { close() } label: {
                    Image(systemName: "chevron.left").font(.system(size: 13, weight: .medium))
                        .frame(width: 28, height: 28).background(.ultraThinMaterial, in: Circle())
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.cancelAction)
                Spacer()
                Menu {
                    ForEach(data.tracks.filter { $0.synced || !data.tracks.contains(where: \.synced) }) { t in
                        Button(t.label) { master = t.name }
                    }
                } label: {
                    Label("Clock: " + (data.tracks.first { $0.name == master }?.label ?? "—"), systemImage: "clock")
                        .font(.system(size: 12))
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                Toggle("Gaps", isOn: $showGaps).toggleStyle(.checkbox).font(.system(size: 12))
                    .help("Off: the stretches where no camera was recording are cut out, and playback runs straight through")
                    .onChange(of: showGaps) {
                        mc.skipGaps = !showGaps
                        center()
                    }
            }
        }
        .padding(.horizontal, 20)
        .padding(.top, 30)
        .padding(.bottom, 4)
    }

    // MARK: Players

    private var players: some View {
        let active = data.tracks.filter { mc.lanes[$0.name]?.clipID != nil }
        return GeometryReader { g in
            let n = max(active.count, 1)
            let cols = n == 1 ? 1 : n <= 4 ? 2 : 3
            let rows = Int(ceil(Double(n) / Double(cols)))
            let w = (g.size.width - Double(cols - 1) * 12) / Double(cols)
            let h = (g.size.height - Double(rows - 1) * 12) / Double(rows)
            VStack(spacing: 12) {
                if active.isEmpty {
                    Text("No camera was recording here").font(.system(size: 13)).foregroundStyle(.tertiary)
                }
                ForEach(0..<rows, id: \.self) { r in
                    HStack(spacing: 12) {
                        ForEach(active.dropFirst(r * cols).prefix(cols)) { t in
                            tile(t).frame(maxWidth: w, maxHeight: h)
                        }
                    }
                }
            }
            .frame(width: g.size.width, height: g.size.height)
        }
    }

    private func tile(_ t: ShootTimeline.Track) -> some View {
        let lane = mc.lanes[t.name] ?? MultiCam.Lane()
        return ZStack(alignment: .bottomLeading) {
            Color.black
            if let p = lane.player { MomentPlayer(player: p) }
            if let v = lane.view { LookAround(view: v, player: lane.player) { mc.hear(t.name) } }
            HStack(spacing: 5) {
                if mc.heard == t.name { Image(systemName: "speaker.wave.2.fill").font(.system(size: 9)) }
                Text(t.label).font(.system(size: 11, weight: .medium))
                if lane.view != nil { Text("360°").font(.system(size: 10, weight: .semibold)).opacity(0.7) }
                if !t.synced && !oneCamera { Text("not synced").font(.system(size: 10)).foregroundStyle(.orange) }
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 7).padding(.vertical, 3)
            .background(.black.opacity(0.45), in: Capsule())
            .padding(8)
            .allowsHitTesting(false)
        }
        .aspectRatio(lane.aspect, contentMode: .fit)
        .clipShape(RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.orange, lineWidth: mc.heard == t.name ? 2 : 0))
        .contentShape(Rectangle())
        .onTapGesture { mc.hear(t.name) }
    }

    // MARK: Transport

    private var transport: some View {
        HStack(spacing: 18) {
            Spacer()
            ClockLabel(clock: mc.clock, text: clock).font(.system(size: 15, design: .monospaced))
            // Plain buttons only answer where something is drawn: contentShape makes the whole
            // circle (and a finger-sized box around the skip icons) clickable.
            Button { mc.jump(forward: false) } label: {
                Image(systemName: "backward.end").font(.system(size: 16))
                    .frame(width: 32, height: 32).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            Button { mc.playing ? mc.pause() : mc.play() } label: {
                Image(systemName: mc.playing ? "pause.fill" : "play.fill").font(.system(size: 17))
                    .frame(width: 44, height: 44)
                    .overlay(Circle().stroke(Color.primary.opacity(0.8), lineWidth: 2))
                    .contentShape(Circle())
            }
            .buttonStyle(.plain)
            Button { mc.jump(forward: true) } label: {
                Image(systemName: "forward.end").font(.system(size: 16))
                    .frame(width: 32, height: 32).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            Text(clock(span.1)).font(.system(size: 15, design: .monospaced)).foregroundStyle(.secondary)
            Spacer()
        }
        .foregroundStyle(.primary)
        .overlay(alignment: .trailing) {
            HStack(spacing: 6) {
                Button { setZoom(zoom / 1.6) } label: { Image(systemName: "minus.magnifyingglass") }.buttonStyle(.plain)
                Button { setZoom(zoom * 1.6) } label: { Image(systemName: "plus.magnifyingglass") }.buttonStyle(.plain)
            }
            .font(.system(size: 14))
            .foregroundStyle(.secondary)
            .padding(.trailing, 24)
        }
        .padding(.vertical, 12)
    }

    // MARK: Timeline

    private var timeline: some View {
        GeometryReader { g in
            let pps = g.size.width / windowLength  // points per second
            let x = { (t: Double) in (toV(t) - viewStart) * pps }
            ZStack(alignment: .topLeading) {
                ruler(width: g.size.width, pps: pps, x: x)
                ForEach(Array(data.tracks.enumerated()), id: \.element.id) { row, track in
                    trackRow(row, track, width: g.size.width, pps: pps, x: x)
                        .offset(y: rulerHeight + Double(row) * (rowHeight + 6))
                }
                PlayheadLine(clock: mc.clock, x: x, height: rulerHeight + Double(data.tracks.count) * (rowHeight + 6))
            }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0)
                .onChanged { v in mc.seek(toT(viewStart + v.location.x / pps), exact: false) }
                .onEnded { v in mc.seek(toT(viewStart + v.location.x / pps), exact: true) })
            .simultaneousGesture(MagnifyGesture()
                .onChanged { v in
                    let start = pinchStart ?? zoom
                    pinchStart = start
                    setZoom(start * v.magnification)
                }
                .onEnded { _ in pinchStart = nil })
            .clipped()
            .background(Color.clear
                .onAppear { timelineRect = g.frame(in: .global) }
                .onChange(of: g.frame(in: .global)) { timelineRect = g.frame(in: .global) })
        }
        .frame(height: rulerHeight + Double(data.tracks.count) * (rowHeight + 6))
        .onAppear {
            scrollMonitor = NSEvent.addLocalMonitorForEvents(matching: .scrollWheel) { scrolled($0) }
            // Space plays/pauses wherever the focus is: the search field behind the multicam often
            // still has it and would otherwise take the space. (Not while lining up two clips.)
            keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { e in
                guard e.keyCode == 49, e.modifierFlags.intersection([.command, .option, .control]).isEmpty,
                      aligning == nil else { return e }
                mc.playing ? mc.pause() : mc.play()
                return nil
            }
        }
        .onDisappear {
            for m in [scrollMonitor, keyMonitor].compactMap({ $0 }) { NSEvent.removeMonitor(m) }
            scrollMonitor = nil
            keyMonitor = nil
        }
    }

    /// Over the timeline: sideways (a mouse's side wheel, trackpad) or the main wheel pans;
    /// with option or command the main wheel zooms around the pointer.
    private func scrolled(_ e: NSEvent) -> NSEvent? {
        guard let height = e.window?.contentView?.frame.height else { return e }
        let p = CGPoint(x: e.locationInWindow.x, y: height - e.locationInWindow.y)
        guard timelineRect.contains(p), timelineRect.width > 0 else { return e }
        let precise = e.hasPreciseScrollingDeltas
        let pps = timelineRect.width / windowLength
        let px = p.x - timelineRect.minX
        if e.modifierFlags.contains(.option) || e.modifierFlags.contains(.command) {
            let anchor = viewStart + px / pps
            zoom = min(max(zoom * exp(e.scrollingDeltaY * (precise ? 0.01 : 0.08)), 1), 400)
            viewStart = clampStart(anchor - px / (timelineRect.width / windowLength))
        } else {
            let d = abs(e.scrollingDeltaX) > abs(e.scrollingDeltaY) ? e.scrollingDeltaX : e.scrollingDeltaY
            viewStart = clampStart(viewStart - d * (precise ? 1 : 12) / pps)
        }
        pannedAt = Date()
        return nil
    }

    private func clampStart(_ v: Double) -> Double {
        min(max(v, vSpan.0), max(vSpan.1 - windowLength, vSpan.0))
    }

    private func ruler(width: Double, pps: Double, x: @escaping (Double) -> Double) -> some View {
        let steps = [5.0, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]
        let step = steps.first { $0 * pps >= 70 } ?? 3600
        // Ticks every `step` of the master camera's clock (gapless: every `step` along the timeline,
        // labelled with the real clock time there).
        let lo = compact ? viewStart : viewStart - masterOffset
        let hi = lo + windowLength
        let ticks = stride(from: (lo / step).rounded(.up) * step, through: hi, by: step).map { compact ? toT($0) : $0 + masterOffset }
        return ZStack(alignment: .topLeading) {
            ForEach(ticks, id: \.self) { t in
                VStack(alignment: .leading, spacing: 3) {
                    Text(clockText(t - masterOffset, short: step >= 60)).font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                    Rectangle().fill(Color.black.opacity(0.25)).frame(width: 1, height: 7)
                }
                .offset(x: x(t) - 1)
            }
        }
        .frame(width: width, height: rulerHeight, alignment: .topLeading)
    }

    private func trackRow(_ row: Int, _ track: ShootTimeline.Track, width: Double, pps: Double,
                          x: @escaping (Double) -> Double) -> some View {
        let palette: [Color] = [.orange, Color(red: 0.42, green: 0.78, blue: 0.47), Color(red: 0.36, green: 0.62, blue: 0.98),
                                .purple, .pink, .teal, .yellow, .mint]
        let color = palette[row % palette.count]
        let lo = toT(viewStart), hi = toT(viewStart + windowLength)
        let visible = (mc.clipsByTrack[track.name] ?? []).filter { $0.end >= lo && $0.start <= hi }
        return ZStack(alignment: .topLeading) {
            RoundedRectangle(cornerRadius: 8).fill(panel).frame(width: width, height: rowHeight)
            if showGaps && track.name == master { gapShading(track, x: x, lo: lo, hi: hi) }
            ForEach(visible) { c in
                let w = max(3, c.duration * pps)
                ZStack {
                    RoundedRectangle(cornerRadius: 7).fill(color.opacity(c.synced || oneCamera ? 0.85 : 0.35))
                    if !c.synced && !oneCamera {
                        RoundedRectangle(cornerRadius: 7).strokeBorder(color, style: StrokeStyle(lineWidth: 1, dash: [3, 2]))
                    }
                    if w > 70 {
                        Text("\(track.label) · \(duration(c.duration))").font(.system(size: 10, weight: .medium))
                            .foregroundStyle(.black.opacity(c.synced || oneCamera ? 0.75 : 0.9)).lineLimit(1).padding(.horizontal, 6)
                    }
                }
                .frame(width: w, height: rowHeight - 8)
                .offset(x: x(c.start), y: 4)
                .onTapGesture(count: 2) { open(c) }
                .help("\(c.name) · \(duration(c.duration))" + (c.how == "sound" ? " · synced by sound" : !c.synced && !oneCamera ? " · not synced" : ""))
            }
            HStack(spacing: 6) {
                Text(track.label + (track.synced || oneCamera ? "" : " · not synced"))
                    .font(.system(size: 10, weight: .medium))
                    .foregroundStyle(.secondary)
                if !track.synced && !oneCamera {
                    if job?.state == "running" && job?.track == track.name {
                        ProgressView().controlSize(.mini)
                        Text("syncing…").font(.system(size: 10)).foregroundStyle(.secondary)
                    } else {
                        Button("Sync") { sync(track) }
                            .font(.system(size: 10, weight: .semibold))
                            .buttonStyle(.plain)
                            .foregroundStyle(.white)
                            .padding(.horizontal, 7).padding(.vertical, 1)
                            .background(Color.accentColor, in: Capsule())
                            .disabled(job?.state == "running")
                            .help("Find where this camera lines up: sound first, then matching pictures")
                    }
                }
            }
            .padding(.horizontal, 6).padding(.vertical, 2)
            .background(Color.white.opacity(0.85), in: Capsule())
            .offset(x: 6, y: -1)
        }
        .frame(width: width, height: rowHeight, alignment: .topLeading)
    }

    /// Stretches where the master camera wasn't recording, with how long.
    private func gapShading(_ track: ShootTimeline.Track, x: @escaping (Double) -> Double, lo: Double, hi: Double) -> some View {
        let mine = (mc.clipsByTrack[track.name] ?? []).sorted { $0.start < $1.start }
        var holes: [(Double, Double)] = []
        var end = mine.first?.end ?? 0
        for c in mine.dropFirst() {
            if c.start - end > 5 { holes.append((end, c.start)) }
            end = max(end, c.end)
        }
        return ForEach(Array(holes.filter { $0.1 >= lo && $0.0 <= hi }.enumerated()), id: \.offset) { _, h in
            let w = max(1, x(h.1) - x(h.0))
            ZStack {
                RoundedRectangle(cornerRadius: 6).fill(Color.orange.opacity(0.08))
                RoundedRectangle(cornerRadius: 6).strokeBorder(Color.orange.opacity(0.35), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
                if w > 46 {
                    Text(duration(h.1 - h.0)).font(.system(size: 10, weight: .medium)).foregroundStyle(.orange.opacity(0.9))
                }
            }
            .frame(width: w, height: rowHeight - 8)
            .offset(x: x(h.0), y: 4)
            .help("Not recording for \(duration(h.1 - h.0))")
        }
    }

    // MARK: Sync

    private func sync(_ track: ShootTimeline.Track) {
        guard let any = data.clips.first?.id else { return }
        Task { await runSync { await engine.startSync(clip: any, track: track.name) } }
    }

    /// Start a sync, follow it, and re-read the timeline when it lands.
    private func runSync(_ start: () async -> SyncJob?) async {
        guard let first = await start(), let any = data.clips.first?.id else { return }
        job = first
        while job?.state == "running" {
            try? await Task.sleep(for: .seconds(2))
            if let j = await engine.syncStatus(clip: any) { job = j }
        }
        if job?.state == "done" {
            let at = mc.playhead
            mc.stop()
            await engine.reloadTimeline(keeping: at)
        }
    }

    private func syncBanner(_ job: SyncJob) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Image(systemName: job.state == "failed" ? "exclamationmark.triangle" : job.state == "done" ? "checkmark.circle" : "waveform")
                    .foregroundStyle(job.state == "failed" ? Color.orange : Color.accentColor)
                Text(job.state == "running" ? "Listening to every clip of \(job.track ?? "the camera") to find where it lines up…"
                     : job.message ?? "")
                    .font(.system(size: 12))
                Spacer()
                if job.state != "running" {
                    Button { self.job = nil } label: { Image(systemName: "xmark") }.buttonStyle(.plain).foregroundStyle(.secondary)
                }
            }
            if job.state == "failed", let pairs = job.suggestions, !pairs.isEmpty {
                Text("Recorded close together by their clocks — open a pair and line up the same moment:")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(pairs) { p in
                            Button { aligning = p } label: {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text((p.a as NSString).lastPathComponent + "  ↔  " + (p.b as NSString).lastPathComponent)
                                        .font(.system(size: 11, weight: .medium))
                                    Text(p.apart < 60 ? "overlapping" : "\(Int(p.apart / 60)) min apart")
                                        .font(.system(size: 10)).foregroundStyle(.secondary)
                                }
                                .padding(.horizontal, 10).padding(.vertical, 6)
                                .background(Color.black.opacity(0.05), in: RoundedRectangle(cornerRadius: 8))
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 10)
        .background(Color.accentColor.opacity(0.06))
    }

    // MARK: Helpers

    private func setZoom(_ z: Double) {
        zoom = min(max(z, 1), 400)
        center()
    }

    /// Window centred on the playhead (clamped to the stretch).
    private func center() {
        viewStart = clampStart(toV(mc.playhead) - windowLength / 2)
    }

    /// While playing, the window turns the page when the playhead nears its edge.
    private func follow() {
        guard Date().timeIntervalSince(pannedAt) > 4 else { return }  // you're looking elsewhere
        let rel = (toV(mc.playhead) - viewStart) / windowLength
        if rel > 0.92 || rel < 0 {
            viewStart = clampStart(toV(mc.playhead) - windowLength * 0.08)
        }
    }

    private func open(_ c: ShootTimeline.Clip) {
        mc.pause()
        withAnimation(.easeInOut(duration: 0.38)) {
            engine.selected = mc.hitFor(c, at: mc.playhead - c.start)
        }
    }

    private func close() {
        mc.stop()
        withAnimation(.easeInOut(duration: 0.3)) { engine.timeline = nil }
    }

    /// Shared time shown in the master camera's clock.
    private func clock(_ t: Double) -> String {
        clockText(t - masterOffset, short: false)
    }

    private func clockText(_ t: Double, short: Bool) -> String {
        let d = Date(timeIntervalSince1970: t)
        return short ? d.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits))
            : d.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits))
    }

    private func duration(_ s: Double) -> String {
        let s = Int(s.rounded())
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60) : String(format: "%d:%02d", s / 60, s % 60)
    }
}

/// A player without controls (the page has one play button for all).
struct MomentPlayer: NSViewRepresentable {
    let player: AVPlayer
    func makeNSView(context: Context) -> AVPlayerView {
        let v = AVPlayerView()
        v.controlsStyle = .none
        v.videoGravity = .resizeAspect
        v.player = player
        return v
    }
    func updateNSView(_ v: AVPlayerView, context: Context) { v.player = player }
}

/// Two clips side by side, each scrubbed on its own, to mark the same moment by hand.
private struct AlignView: View {
    let a: ShootTimeline.Clip
    let b: ShootTimeline.Clip
    let hit: (ShootTimeline.Clip, Double) -> Hit
    let done: (Double, Double) -> Void
    let cancel: () -> Void

    @EnvironmentObject var engine: Engine
    @State private var players: [AVPlayer?] = [nil, nil]
    @State private var times: [Double] = [0, 0]

    var body: some View {
        ZStack {
            Color.black.opacity(0.25).ignoresSafeArea().onTapGesture { cancel() }
            VStack(alignment: .leading, spacing: 14) {
                Text("Line up the same moment").font(.system(size: 15, weight: .semibold))
                Text("Scrub each clip to one instant both cameras saw (a clap, a bump, someone passing), then confirm.")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                HStack(alignment: .top, spacing: 16) {
                    side(0, a)
                    side(1, b)
                }
                HStack {
                    Spacer()
                    Button("Cancel") { cancel() }.keyboardShortcut(.cancelAction)
                    Button("These show the same moment") { done(times[0], times[1]) }
                        .keyboardShortcut(.defaultAction)
                }
            }
            .padding(22)
            .frame(maxWidth: 1000)
            .background(Color.white, in: RoundedRectangle(cornerRadius: 14))
            .shadow(color: .black.opacity(0.2), radius: 30)
            .padding(40)
        }
        .task { await load() }
    }

    private func side(_ i: Int, _ c: ShootTimeline.Clip) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            ZStack {
                Color.black
                if let p = players[i] { MomentPlayer(player: p) }
            }
            .aspectRatio(16 / 9, contentMode: .fit)
            .clipShape(RoundedRectangle(cornerRadius: 8))
            Text(c.name).font(.system(size: 11)).foregroundStyle(.secondary)
            Slider(value: Binding(get: { times[i] }, set: { times[i] = $0; seek(i) }), in: 0...max(c.duration, 0.1))
            HStack(spacing: 6) {
                ForEach([-1.0, -0.1, 0.1, 1.0], id: \.self) { d in
                    Button(d > 0 ? "+\(d.formatted())s" : "\(d.formatted())s") {
                        times[i] = min(max(times[i] + d, 0), c.duration)
                        seek(i)
                    }
                    .controlSize(.small)
                }
                Spacer()
                Text(String(format: "%.1fs", times[i])).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
            }
        }
    }

    private func seek(_ i: Int) {
        players[i]?.seek(to: CMTime(seconds: times[i], preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
    }

    private func load() async {
        for (i, c) in [a, b].enumerated() {
            let h = hit(c, c.duration / 2)
            let (item, _) = await h.playerItem(lut: engine.filter(c.lut))
            let p = AVPlayer(playerItem: item)
            p.isMuted = true
            times[i] = c.duration / 2
            players[i] = p
            seek(i)
        }
    }
}

/// The orange line and handle; redraws with the clock, nothing else does.
private struct PlayheadLine: View {
    @ObservedObject var clock: PlayheadClock
    let x: (Double) -> Double
    let height: Double

    var body: some View {
        ZStack(alignment: .top) {
            Rectangle().fill(Color.orange).frame(width: 2, height: height - 4).offset(y: 4)
            Capsule().fill(Color.orange).frame(width: 12, height: 16)
        }
        .offset(x: x(clock.time) - 6)
        .allowsHitTesting(false)
    }
}

/// The current time in the transport bar.
private struct ClockLabel: View {
    @ObservedObject var clock: PlayheadClock
    let text: (Double) -> String

    var body: some View { Text(text(clock.time)) }
}
