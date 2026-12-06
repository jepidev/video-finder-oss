import AVFoundation
import AppKit
import SwiftUI

/// A thumbnail that plays the original file (from the NAS) while hovered, with a time bar
/// along the bottom to jump around in the clip. Click opens the detail page.
struct ClipCell: View {
    @EnvironmentObject var engine: Engine
    let hit: Hit
    let lut: CIFilter?
    var onConfirm: (() -> Void)?  // "Maybe" clips: ✓ = yes, this matches my search
    var aspect: CGFloat = 16 / 9   // the clip's own shape in the justified grid
    /// The grid's whole list, for the clip page's ‹ › (read when clicked: the grid can be long).
    var browse: (() -> (title: String?, hits: [Hit]))?

    @State private var image: NSImage?
    @State private var hovering = false
    @State private var player: AVPlayer?
    @State private var observer: Any?
    @State private var progress = 0.0
    @State private var duration = 0.0

    var body: some View {
        ZStack(alignment: .bottom) {
            Color(white: 0.94)
            if let image {
                Image(nsImage: image).resizable().scaledToFill()
                    // Fill the slot but never grow it: a square fisheye in a 16:9 slot spilled
                    // over the next row instead of being cropped.
                    .frame(minWidth: 0, maxWidth: .infinity, minHeight: 0, maxHeight: .infinity)
                    .transition(.opacity)  // a thumbnail that arrives late fades in instead of popping
            }
            if let player {
                PlayerLayerView(player: player)  // fades in once its first frame is ready
                    .transition(.opacity)        // and out when the mouse leaves
            }
            if hovering && duration > 0 {
                TimeBar(progress: progress, duration: duration) { seek(to: $0) }
            } else if let said = hit.said, !hovering {
                // Found in what's said: the line that says it.
                Text("“\(said)”")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.white)
                    .lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 8).padding(.top, 14).padding(.bottom, 6)
                    .background(LinearGradient(colors: [.clear, .black.opacity(0.55)], startPoint: .top, endPoint: .bottom))
                    .allowsHitTesting(false)
                    .transition(.opacity)
            }
        }
        .overlay(alignment: .topTrailing) {
            if let onConfirm, hovering {
                Button(action: onConfirm) {
                    Image(systemName: "checkmark")
                        .font(.system(size: 11, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 24, height: 24)
                        .background(.black.opacity(0.55), in: Circle())
                }
                .buttonStyle(.plain)
                .help("Yes, this matches: remember it for this search")
                .padding(6)
            }
        }
        .aspectRatio(aspect, contentMode: .fit)
        .clipped()
        .clipShape(Rectangle())  // square corners: the justified rows read as one block
        .contentShape(Rectangle())
        .onTapGesture {
            stop()
            if let browse, engine.selected == nil {
                let b = browse()
                engine.browse = b.hits
                engine.browseTitle = b.title
            }
            withAnimation(.easeInOut(duration: 0.38)) { engine.selected = hit }
        }
        .onHover { inside in
            hovering = inside
            inside ? play() : stop()
        }
        .contextMenu {
            if !Net.isRemote {  // another Mac's library: its files aren't on this Mac
                Button("Copy File") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.writeObjects([hit.url as NSURL])
                }
                Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([hit.url]) }
                CopyToMenuItems(file: hit.url)
                Divider()
            }
            // Hide what this clip's camera shot that day (or over some days): the confirm sheet.
            Button("Hide This Camera's Photos from That Day…") { Task { await engine.askHide(clip: hit.id) } }
            Button("Hide This Camera's Photos for Dates…") { Task { await engine.askHide(clip: hit.id, range: true) } }
            if engine.selected == nil && !engine.showPhotos && !engine.lastVisual.isEmpty {
                Divider()
                Button("Not Accurate for “\(engine.lastVisual)”…") {
                    Task { await engine.askReject(hit) }
                }
            }
        }
        .onAppear {
            if image == nil { image = Thumbs.cache.object(forKey: hit.thumbnail as NSURL) }  // preloaded: no fade needed
        }
        .task(id: "\(hit.thumbnail)#\(engine.engineEpoch)") {
            guard image == nil, let loaded = await Thumbs.load(hit.thumbnail) else { return }
            withAnimation(.easeOut(duration: 0.35)) { image = loaded }  // further down: fades in when it arrives
        }
        .onDisappear { stop() }
    }

    private func play() {
        guard player == nil else { return }
        // Another Mac's library: no hover previews (it makes two streams at most, and the clip
        // page's would be stopped for a tile's).
        guard !Net.isRemote else { return }
        // MTS/AVI/MKV only play through the engine's ffmpeg stream: too heavy for a hover, so they
        // play when opened (the user's call). A playable light copy still previews.
        let file = hit.light.map(URL.init(fileURLWithPath:)) ?? hit.url
        guard Hit.mp4Like.contains(file.pathExtension.lowercased()) else { return }
        Task { @MainActor in
            let (item, asset) = await hit.playerItem(lut: lut, light: true, maxWidth: 960)  // a tile: small is enough
            guard hovering else { return }  // mouse already left while the file was opening
            let p = AVPlayer(playerItem: item)
            p.isMuted = true
            duration = (try? await asset.load(.duration).seconds) ?? 0
            progress = duration > 0 ? hit.time / duration : 0
            await p.seek(to: CMTime(seconds: hit.time, preferredTimescale: 600),
                         toleranceBefore: .zero, toleranceAfter: CMTime(seconds: 0.2, preferredTimescale: 600))
            guard hovering else { return }
            observer = p.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 15), queue: .main) { t in
                if duration > 0 { progress = t.seconds / duration }
            }
            p.play()
            player = p
        }
    }

    private func stop() {
        if let observer { player?.removeTimeObserver(observer) }
        observer = nil
        player?.pause()
        withAnimation(.easeOut(duration: 0.25)) { player = nil }
    }

    private func seek(to fraction: Double) {
        guard let player, duration > 0 else { return }
        progress = fraction
        let tol = CMTime(seconds: 0.1, preferredTimescale: 600)
        player.seek(to: CMTime(seconds: fraction * duration, preferredTimescale: 600), toleranceBefore: tol, toleranceAfter: tol)
    }
}

/// Floating time bar inside the frame: click or drag anywhere on it to jump. It grows under
/// the mouse and shows the time while dragging.
struct TimeBar: View {
    let progress: Double
    let duration: Double
    let seek: (Double) -> Void

    @State private var over = false
    @State private var dragging = false

    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let p = min(max(progress, 0), 1)
            let big = over || dragging
            ZStack(alignment: .leading) {
                Capsule().fill(.white.opacity(0.3)).frame(height: big ? 6 : 4)
                Capsule().fill(.white).frame(width: max(w * p, big ? 6 : 4), height: big ? 6 : 4)
                Circle().fill(.white)
                    .frame(width: big ? 13 : 9, height: big ? 13 : 9)
                    .shadow(color: .black.opacity(0.35), radius: 2)
                    .offset(x: w * p - (big ? 6.5 : 4.5))
                if dragging {
                    Text(timecode(p * duration))
                        .font(.system(size: 11, weight: .medium).monospacedDigit())
                        .foregroundStyle(.white)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(.black.opacity(0.6), in: Capsule())
                        .fixedSize()
                        .position(x: min(max(w * p, 24), w - 24), y: -12)
                }
            }
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())
            .onHover { over = $0 }
            .highPriorityGesture(DragGesture(minimumDistance: 0)
                .onChanged { v in
                    dragging = true
                    seek(min(max(v.location.x / w, 0), 1))
                }
                .onEnded { _ in dragging = false })
        }
        .frame(height: 24)
        .padding(.horizontal, 10)
        .padding(.vertical, 2)
        .background(.black.opacity(0.35), in: Capsule())
        .padding(.horizontal, 8)
        .padding(.bottom, 8)
        .animation(.easeOut(duration: 0.12), value: over || dragging)
    }

    private func timecode(_ t: Double) -> String {
        let s = Int(t.rounded(.down))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
                         : String(format: "%d:%02d", s / 60, s % 60)
    }
}

struct PlayerLayerView: NSViewRepresentable {
    let player: AVPlayer

    func makeNSView(context: Context) -> PlayerHostView { PlayerHostView(player: player) }

    func updateNSView(_ v: PlayerHostView, context: Context) { v.playerLayer.player = player }
}

/// The hover video: invisible until its first frame is ready, then fades in over the thumbnail,
/// so the switch (and the different colour grade) doesn't flash.
final class PlayerHostView: NSView {
    let playerLayer: AVPlayerLayer
    private var readyObservation: NSKeyValueObservation?

    init(player: AVPlayer) {
        playerLayer = AVPlayerLayer(player: player)
        super.init(frame: .zero)
        playerLayer.videoGravity = .resizeAspectFill
        playerLayer.opacity = 0
        layer = playerLayer
        wantsLayer = true
        readyObservation = playerLayer.observe(\.isReadyForDisplay, options: [.initial, .new]) { layer, _ in
            guard layer.isReadyForDisplay else { return }
            DispatchQueue.main.async {
                let fade = CABasicAnimation(keyPath: "opacity")
                fade.fromValue = 0
                fade.toValue = 1
                fade.duration = 0.35
                fade.timingFunction = CAMediaTimingFunction(name: .easeOut)
                layer.add(fade, forKey: "fadeIn")
                layer.opacity = 1
            }
        }
    }

    required init?(coder: NSCoder) { fatalError("not used") }
}
