import AVFoundation
import AppKit
@preconcurrency import CoreImage
import SwiftUI

/// Insta360 recordings, played from their small preview (.lrv: both fisheye lenses side by side)
/// as an ordinary camera view you drag to look around. Lens 1 looks one way, lens 2 the
/// opposite way; each is an equidistant fisheye of about 200 degrees.
/// Insta360's factory calibration for one camera (from the .insv): where each lens circle really
/// is and how big, in the camera's full dual-fisheye frame (`width` wide).
struct Lens360: Codable, Hashable {
    struct Lens: Codable, Hashable { let r: Double; let cx: Double; let cy: Double }
    /// Finer correction measured on this camera's footage (tools/fit_insta_seam.py): lens 2's
    /// small tilt (degrees about x, y, z), each lens's size and how its edge bends.
    struct Fit: Codable, Hashable {
        let rotate: [Double]; let scale: [Double]; let curve: [Double]
        var shift: [Double]?  // lens centres nudged by (x1, y1, x2, y2) times the preview's width
    }
    let width: Double
    let height: Double
    let lenses: [Lens]
    var fit: Fit?
}

final class View360: @unchecked Sendable {
    private let lock = NSLock()
    /// Where the view looks, as a rotation (rows of a 3x3 matrix): view direction -> camera
    /// direction. Drags turn it around the view's own axes, with no limit, so you can drag up
    /// and over to whatever is behind you, as if standing inside the sphere.
    private var m: [Double] = [1, 0, 0, 0, 1, 0, 0, 0, 1]
    private var _fov: Double  // horizontal field of view of the view, radians

    let lens: Lens360?

    init(yaw: Double = 0, fov: Double = 110 * .pi / 180, lens: Lens360? = nil) {
        _fov = fov
        self.lens = lens
        m = Self.multiply([1, 0, 0, 0, 1, 0, 0, 0, 1], Self.turn(y: yaw))
    }

    var fov: Double {
        lock.lock(); defer { lock.unlock() }
        return _fov
    }

    var rotation: [Double] {
        lock.lock(); defer { lock.unlock() }
        return m
    }

    /// Zoom in (factor < 1: narrower view) or out, between 30 and 150 degrees.
    func zoom(by factor: Double) {
        lock.lock()
        _fov = min(max(_fov * factor, 30 * .pi / 180), 150 * .pi / 180)
        lock.unlock()
    }

    /// Drag by (dx, dy) points on a view `width` points wide: the view turns the way you drag, as
    /// when looking around (the user's preference over grabbing the picture).
    func drag(dx: Double, dy: Double, width: Double) {
        let perPoint = fov / max(width, 1)
        lock.lock()
        m = Self.orthonormal(Self.multiply(Self.multiply(m, Self.turn(y: dx * perPoint)), Self.turn(x: -dy * perPoint)))
        lock.unlock()
    }

    /// Rotation about the view's up axis (y) or right axis (x).
    private static func turn(y: Double = 0, x: Double = 0) -> [Double] {
        if y != 0 { return [cos(y), 0, sin(y), 0, 1, 0, -sin(y), 0, cos(y)] }
        return [1, 0, 0, 0, cos(x), -sin(x), 0, sin(x), cos(x)]
    }

    private static func multiply(_ a: [Double], _ b: [Double]) -> [Double] {
        // Plain loops: the one-line map/reduce took some compilers too long to type-check.
        var out = [Double](repeating: 0, count: 9)
        for i in 0..<3 {
            for j in 0..<3 {
                var sum = 0.0
                for k in 0..<3 { sum += a[i * 3 + k] * b[k * 3 + j] }
                out[i * 3 + j] = sum
            }
        }
        return out
    }

    /// Keep it a pure rotation as small drags add up.
    private static func orthonormal(_ r: [Double]) -> [Double] {
        func norm(_ v: [Double]) -> [Double] { let l = sqrt(v.reduce(0) { $0 + $1 * $1 }); return v.map { $0 / max(l, 1e-9) } }
        let c0 = norm([r[0], r[3], r[6]])
        var c1 = [r[1], r[4], r[7]]
        let d = zip(c0, c1).reduce(0) { $0 + $1.0 * $1.1 }
        c1 = norm(zip(c1, c0).map { $0 - d * $1 })
        let c2 = [c0[1] * c1[2] - c0[2] * c1[1], c0[2] * c1[0] - c0[0] * c1[2], c0[0] * c1[1] - c0[1] * c1[0]]
        return [c0[0], c1[0], c2[0], c0[1], c1[1], c2[1], c0[2], c1[2], c2[2]]
    }

    // Each output pixel: the direction it looks in, then where both lenses see that direction
    // (lens 1 at c1 with radius r1 for 90 degrees off-axis, lens 2 at c2 looking the other way).
    // Near 90 degrees both lenses see it: the two are faded together over +-feather degrees
    // instead of cut, which is what hides the seam (as Insta360's own stitching does).
    private static let kernel = CIKernel(source: """
        kernel vec4 dualFisheye(sampler src, float W, float H, float t, vec3 m0, vec3 m1, vec3 m2,
                                vec2 c1, float r1, vec2 c2, float r2, float feather,
                                vec3 f0, vec3 f1, vec3 f2, vec2 curve) {
            vec2 d0 = destCoord();
            vec3 v = normalize(vec3((2.0 * d0.x / W - 1.0) * t, (2.0 * d0.y / H - 1.0) * t * H / W, 1.0));
            vec3 r = vec3(dot(m0, v), dot(m1, v), dot(m2, v));
            float a1 = acos(clamp(r.z, -1.0, 1.0));
            float l1 = length(r.xy);
            vec2 dir1 = l1 > 0.00001 ? r.xy / l1 : vec2(0.0, 0.0);
            float u1 = a1 / 1.5707963;
            vec2 p1 = c1 + dir1 * (u1 * (1.0 + curve.x * (u1 - 1.0)) * r1);
            vec3 q0 = vec3(-r.x, r.y, -r.z);
            vec3 q = vec3(dot(f0, q0), dot(f1, q0), dot(f2, q0));
            float a2 = acos(clamp(q.z, -1.0, 1.0));
            float l2 = length(q.xy);
            vec2 dir2 = l2 > 0.00001 ? q.xy / l2 : vec2(0.0, 0.0);
            float u2 = a2 / 1.5707963;
            vec2 p2 = c2 + dir2 * (u2 * (1.0 + curve.y * (u2 - 1.0)) * r2);
            float w = smoothstep(1.5707963 - feather, 1.5707963 + feather, a1);
            vec4 s1 = sample(src, samplerTransform(src, p1));
            vec4 s2 = sample(src, samplerTransform(src, p2));
            return mix(s1, s2, w);
        }
        """)

    /// The view through this frame of the preview, `size` pixels.
    func image(_ source: CIImage, size: CGSize) -> CIImage {
        guard let kernel = Self.kernel else { return source }
        let m = rotation
        let fov = self.fov
        let src = source.transformed(by: CGAffineTransform(translationX: -source.extent.minX, y: -source.extent.minY))
        let w = src.extent.width, h = src.extent.height
        // Calibrated lenses scaled to this preview, else ideal ones (circles filling each half, 200 degrees).
        // Core Image counts y from the bottom; the calibration from the top.
        var c1 = CIVector(x: h / 2, y: h / 2), c2 = CIVector(x: w - h / 2, y: h / 2)
        var r1 = h / 2 * 90 / 100, r2 = h / 2 * 90 / 100
        if let lens, lens.lenses.count == 2 {
            let k = w / lens.width
            let a = lens.lenses[0], b = lens.lenses[1]
            c1 = CIVector(x: a.cx * k, y: h - a.cy * k)
            c2 = CIVector(x: b.cx * k, y: h - b.cy * k)
            r1 = a.r * k
            r2 = b.r * k
        }
        // Lens 2's tilt as a rotation (Rz * Ry * Rx, degrees), sizes and edge curves.
        var f = [1.0, 0, 0, 0, 1, 0, 0, 0, 1], curve = CIVector(x: 0, y: 0)
        if let fit = lens?.fit, fit.rotate.count == 3, fit.scale.count == 2, fit.curve.count == 2 {
            let (x, y, z) = (fit.rotate[0] * .pi / 180, fit.rotate[1] * .pi / 180, fit.rotate[2] * .pi / 180)
            let rx = [1, 0, 0, 0, cos(x), -sin(x), 0, sin(x), cos(x)]
            let ry = [cos(y), 0, sin(y), 0, 1, 0, -sin(y), 0, cos(y)]
            let rz = [cos(z), -sin(z), 0, sin(z), cos(z), 0, 0, 0, 1]
            f = Self.multiply(Self.multiply(rz, ry), rx)
            r1 *= fit.scale[0]
            r2 *= fit.scale[1]
            if let sh = fit.shift, sh.count == 4 {  // measured downward in the image; Core Image counts up
                c1 = CIVector(x: c1.x + sh[0] * w, y: c1.y - sh[1] * w)
                c2 = CIVector(x: c2.x + sh[2] * w, y: c2.y - sh[3] * w)
            }
            curve = CIVector(x: fit.curve[0], y: fit.curve[1])
        }
        let out = kernel.apply(
            extent: CGRect(origin: .zero, size: size),
            roiCallback: { _, _ in src.extent },
            arguments: [src.clampedToExtent(), size.width, size.height, tan(fov / 2),
                        CIVector(x: m[0], y: m[1], z: m[2]), CIVector(x: m[3], y: m[4], z: m[5]),
                        CIVector(x: m[6], y: m[7], z: m[8]), c1, r1, c2, r2, 8.0 * .pi / 180,
                        CIVector(x: f[0], y: f[1], z: f[2]), CIVector(x: f[3], y: f[4], z: f[5]),
                        CIVector(x: f[6], y: f[7], z: f[8]), curve])
        return out ?? source
    }

    /// A player item showing the preview through this view (16:9).
    @MainActor static func item(for asset: AVAsset, view: View360,
                                size: CGSize = CGSize(width: 1280, height: 720)) async -> AVPlayerItem {
        let item = AVPlayerItem(asset: asset)
        if let comp = try? await AVMutableVideoComposition.videoComposition(with: asset, applyingCIFiltersWithHandler: { req in
            req.finish(with: view.image(req.sourceImage, size: size), context: nil)
        }) {
            comp.renderSize = size
            item.videoComposition = comp
        }
        return item
    }

    /// Insta360 previews have an extension AVFoundation doesn't know; they're plain MP4.
    static func asset(_ url: URL) -> AVURLAsset {
        AVURLAsset(url: url, options: [AVURLAssetOverrideMIMETypeKey: "video/mp4"])
    }
}

/// The mouse on a 360 picture: drag to look around, scroll or pinch to zoom, click (without
/// dragging) for `onClick`. A paused video is redrawn right away.
struct LookAround: NSViewRepresentable {
    let view: View360
    let player: AVPlayer?
    var onClick: (() -> Void)? = nil

    func makeNSView(context: Context) -> Surface { Surface() }

    func updateNSView(_ v: Surface, context: Context) {
        v.view = view
        v.player = player
        v.onClick = onClick
    }

    final class Surface: NSView {
        var view: View360?
        var player: AVPlayer?
        var onClick: (() -> Void)?
        private var last: NSPoint?
        private var moved = false

        override func resetCursorRects() { addCursorRect(bounds, cursor: .openHand) }
        override func mouseDown(with e: NSEvent) { last = e.locationInWindow; moved = false; NSCursor.closedHand.set() }
        override func mouseDragged(with e: NSEvent) {
            guard let last, let view else { return }
            let p = e.locationInWindow
            view.drag(dx: p.x - last.x, dy: -(p.y - last.y), width: bounds.width)
            self.last = p
            moved = true
            redraw()
        }
        override func mouseUp(with e: NSEvent) {
            NSCursor.openHand.set()
            if !moved { onClick?() }
            last = nil
        }
        override func scrollWheel(with e: NSEvent) {
            let dy = e.hasPreciseScrollingDeltas ? e.scrollingDeltaY : e.scrollingDeltaY * 8
            view?.zoom(by: exp(-dy * 0.004))
            redraw()
        }
        override func magnify(with e: NSEvent) {
            view?.zoom(by: 1 / (1 + e.magnification))
            redraw()
        }

        private func redraw() {
            guard let player, player.rate == 0 else { return }  // playing: next frame shows it
            player.currentItem?.videoComposition = player.currentItem?.videoComposition?.mutableCopy() as? AVVideoComposition
        }
    }
}
