import AVFoundation
@preconcurrency import CoreImage

/// A log -> Rec.709 .cube as a Core Image color cube, applied live while playing (same as the
/// Mac app's LUT.swift).
enum LUT {
    static func filter(_ text: String) -> CIFilter? {
        var size = 0
        var values: [Float] = []
        for line in text.split(whereSeparator: \.isNewline) {
            let l = line.trimmingCharacters(in: .whitespaces)
            if l.hasPrefix("LUT_3D_SIZE") {
                // Space or tab (DJI's files use a tab).
                size = Int(l.split(whereSeparator: { $0 == " " || $0 == "\t" }).last ?? "") ?? 0
                values.reserveCapacity(size * size * size * 4)
            } else if let c = l.first, c.isNumber || c == "-" || c == "." {
                let rgb = l.split(whereSeparator: { $0 == " " || $0 == "\t" }).compactMap { Float($0) }
                if rgb.count == 3 { values += [rgb[0], rgb[1], rgb[2], 1] }
            }
        }
        guard size > 0, values.count == size * size * size * 4,
              let f = CIFilter(name: "CIColorCubeWithColorSpace") else { return nil }
        // .cube and Core Image both run red fastest, so the order matches.
        f.setValue(size, forKey: "inputCubeDimension")
        f.setValue(values.withUnsafeBufferPointer { Data(buffer: $0) }, forKey: "inputCubeData")
        // Look up on the encoded (log) values as recorded, not on linear light.
        f.setValue(CGColorSpace(name: CGColorSpace.itur_709)!, forKey: "inputColorSpace")
        return f
    }

    /// A player item that shows the clip through the LUT, or nil if the video can't be composed.
    @MainActor static func item(for asset: AVAsset, lut: CIFilter, maxWidth: CGFloat = 1920) async -> AVPlayerItem? {
        guard let comp = try? await AVMutableVideoComposition.videoComposition(with: asset, applyingCIFiltersWithHandler: { req in
            let src = req.sourceImage
            let scale = min(1, maxWidth / max(src.extent.width, 1))
            let small = scale < 1 ? src.transformed(by: CGAffineTransform(scaleX: scale, y: scale)) : src
            let f = lut.copy() as! CIFilter
            f.setValue(small.clampedToExtent(), forKey: kCIInputImageKey)
            req.finish(with: f.outputImage!.cropped(to: small.extent), context: nil)
        }) else { return nil }
        let size = comp.renderSize
        let scale = min(1, maxWidth / max(size.width, 1))
        comp.renderSize = CGSize(width: (size.width * scale).rounded(), height: (size.height * scale).rounded())
        let item = AVPlayerItem(asset: asset)
        item.videoComposition = comp
        return item
    }
}
