import AVKit
import SwiftUI

/// The clip page's player bar: play / pause, where you are and how long it is, a strip to
/// click or drag through, and In / Out (Download then saves only that part; I and O keys).
struct InOutBar: View {
    let player: AVPlayer
    @Binding var inPoint: Double?
    @Binding var outPoint: Double?
    @State private var now: Double = 0
    @State private var duration: Double = 0
    @State private var playing = false
    @State private var muted = false
    @State private var observer: Any?
    @State private var keys: Any?   // the Space / I / O key monitor

    var body: some View {
        HStack(spacing: 12) {
            Button { toggle() } label: {
                Image(systemName: playing ? "pause.fill" : "play.fill")
                    .font(.system(size: 15))
                    .frame(width: 30, height: 30)
                    .background(Color.primary.opacity(0.06), in: Circle())
                    .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .help(playing ? "Pause (Space)" : "Play (Space)")
            Text(Self.clock(now)).monospacedDigit().frame(minWidth: 34, alignment: .trailing)
            strip
            Text(Self.clock(duration)).monospacedDigit().foregroundStyle(.secondary).frame(minWidth: 34, alignment: .leading)
            Button { muted.toggle(); player.isMuted = muted } label: {
                Image(systemName: muted ? "speaker.slash.fill" : "speaker.wave.2.fill").frame(width: 18)
            }
            .buttonStyle(.plain).foregroundStyle(.secondary)
            .help(muted ? "Sound on" : "Mute")
            Divider().frame(height: 16)
            if inPoint != nil || outPoint != nil {
                label
                Button { playPart() } label: { Image(systemName: "play.circle") }
                    .buttonStyle(.plain).foregroundStyle(Color.accentColor)
                    .help("Play only that part")
                Button { inPoint = nil; outPoint = nil } label: { Image(systemName: "xmark.circle.fill") }
                    .buttonStyle(.plain).foregroundStyle(.tertiary)
                    .help("Clear the In and Out points")
            }
            pointButton("In", set: inPoint != nil) { setIn() }
                .help("The part to download starts here (I)")
            pointButton("Out", set: outPoint != nil) { setOut() }
                .help("The part to download ends here (O)")
        }
        .font(.system(size: 12))
        .onAppear { watch(); listen() }
        .onDisappear {
            if let observer { player.removeTimeObserver(observer) }
            observer = nil
            if let keys { NSEvent.removeMonitor(keys) }
            keys = nil
        }
    }

    private func pointButton(_ title: String, set: Bool, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title).font(.system(size: 12, weight: .medium))
                .frame(minWidth: 34).padding(.vertical, 4)
                .foregroundStyle(set ? Color.white : Color.primary)
                .background(set ? Color.accentColor : Color.primary.opacity(0.06), in: Capsule())
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
    }

    private func toggle() {
        if player.rate != 0 { player.pause() } else {
            if duration > 0 && now >= duration - 0.1 { seek(0) }  // at the end: from the start
            player.play()
        }
    }

    /// The whole clip; the chosen part in blue; a line where the video is. Click to jump.
    private var strip: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let x = { (t: Double) in duration > 0 ? CGFloat(t / duration) * w : 0 }
            ZStack(alignment: .leading) {
                Capsule().fill(Color.black.opacity(0.07))
                if let a = inPoint ?? (outPoint != nil ? 0 : nil), let b = outPoint ?? (inPoint != nil ? duration : nil), b > a {
                    Capsule().fill(Color.accentColor.opacity(0.45))
                        .frame(width: max(x(b) - x(a), 3))
                        .offset(x: x(a))
                }
                Capsule().fill(Color.primary.opacity(0.35)).frame(width: max(x(now), 0))  // played so far
                Circle().fill(Color.primary.opacity(0.85)).frame(width: 11, height: 11).offset(x: x(now) - 5.5)
            }
            .frame(height: 5)
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0).onChanged { g in
                let t = duration * Double(max(0, min(1, g.location.x / max(w, 1))))
                now = t
                seek(t)
            })
        }
        .frame(height: 16)
    }

    private var label: some View {
        // A missing point is the clip's start or end.
        let a = inPoint.map(Self.clock) ?? "start", b = outPoint.map(Self.clock) ?? "end"
        let s = inPoint ?? 0, e = outPoint ?? duration
        let len = e > s ? " · \(Self.clock(e - s))" : ""
        return Text("\(a) → \(b)\(len)")
            .monospacedDigit()
            .foregroundStyle(.secondary)
            .fixedSize()
    }

    private func watch() {
        guard observer == nil else { return }
        observer = player.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 10), queue: .main) { t in
            now = max(0, t.seconds.isFinite ? t.seconds : 0)
            playing = player.rate != 0
            if let d = player.currentItem?.duration.seconds, d.isFinite, d > 0 { duration = d }
            // Play Part stops at the Out point.
            if playingPart, let o = outPoint, now >= o { player.pause(); playingPart = false }
        }
    }

    @State private var playingPart = false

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

    /// Space, I and O, like in an editor; not while typing (a keyword, a name, a correction) and not
    /// with ⌘/⌥/⌃ held (those stay the menus' shortcuts).
    private func listen() {
        guard keys == nil else { return }
        keys = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { e in
            let mods = e.modifierFlags.intersection([.command, .option, .control])
            guard mods.isEmpty, e.window?.isKeyWindow == true,
                  !(e.window?.firstResponder is NSText),
                  let ch = e.charactersIgnoringModifiers?.lowercased() else { return e }
            switch ch {
            case " ": toggle(); return nil
            case "i": setIn(); return nil
            case "o": setOut(); return nil
            default: return e
            }
        }
    }

    private func playPart() {
        seek(inPoint ?? 0)
        playingPart = outPoint != nil
        player.play()
    }

    private func seek(_ t: Double) {
        player.seek(to: CMTime(seconds: t, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
    }

    /// 83.4 → "1:23"; an hour and more → "1:02:03".
    static func clock(_ t: Double) -> String {
        let s = Int(t.rounded(.down))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
                         : String(format: "%d:%02d", s / 60, s % 60)
    }
}
