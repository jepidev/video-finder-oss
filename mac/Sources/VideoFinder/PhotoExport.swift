import AppKit
import ImageIO
import UniformTypeIdentifiers

/// Download a photo to ~/Downloads: a JPEG at a size (made from the RAW/HEIC/JPEG, turned
/// upright, date and place kept), or the original file as it is.
enum PhotoExport: String, CaseIterable, Identifiable {
    case small, medium, high, original

    var id: String { rawValue }

    var label: String {
        switch self {
        case .small: return "Small JPEG (1280 px)"
        case .medium: return "Medium JPEG (2560 px)"
        case .high: return "Full-size JPEG"
        case .original: return "Original File"
        }
    }

    /// Longest side in pixels; nil = the photo's own size.
    private var maxSide: Int? {
        switch self {
        case .small: return 1280
        case .medium: return 2560
        case .high, .original: return nil
        }
    }

    /// Saves it and returns where it went (never overwrites: "name 2.jpg" and so on).
    /// id: the photo's id, for another Mac's library (the file comes from it).
    func save(_ path: String, id: String) async throws -> URL {
        if Net.isRemote { return try await saveRemote(path, id: id) }
        let src = URL(fileURLWithPath: path)
        let downloads = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let stem = src.deletingPathExtension().lastPathComponent
        let kind = self
        return try await Task.detached(priority: .userInitiated) {
            if kind == .original {
                let dest = Self.free(downloads, stem, src.pathExtension)
                try FileManager.default.copyItem(at: src, to: dest)
                return dest
            }
            let suffix = kind == .high ? "" : "-\(kind.rawValue)"
            let dest = Self.free(downloads, stem + suffix, "jpg")
            try Self.jpeg(from: src, to: dest, maxSide: kind.maxSide)
            return dest
        }.value
    }

    /// Another Mac's library: the original as it is, or a JPEG it makes at that size.
    @MainActor private func saveRemote(_ path: String, id: String) async throws -> URL {
        let src = URL(fileURLWithPath: path)
        let downloads = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let stem = src.deletingPathExtension().lastPathComponent
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#/")
        let q = id.addingPercentEncoding(withAllowedCharacters: allowed) ?? id
        if self == .original {
            let dest = Self.free(downloads, stem, src.pathExtension)
            try await AppDelegate.engine.fetch("/original/\(q)", to: dest)
            return dest
        }
        let dest = Self.free(downloads, stem + (self == .high ? "" : "-\(rawValue)"), "jpg")
        try await AppDelegate.engine.fetch("/api/photo/full?id=\(q)&max=\(maxSide ?? 16384)", to: dest)
        return dest
    }

    private static func jpeg(from src: URL, to dest: URL, maxSide: Int?) throws {
        guard let source = CGImageSourceCreateWithURL(src as CFURL, nil) else { throw ExportError.unreadable }
        let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any] ?? [:]
        let w = props[kCGImagePropertyPixelWidth] as? Int ?? 0
        let h = props[kCGImagePropertyPixelHeight] as? Int ?? 0
        let full = max(w, h, 1)
        // Always decode from the full image (a RAW's embedded preview can be small), upright.
        let opts: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: min(maxSide ?? full, full),
            kCGImageSourceShouldCacheImmediately: true,
        ]
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, opts as CFDictionary) else {
            throw ExportError.unreadable
        }
        guard let out = CGImageDestinationCreateWithURL(dest as CFURL, UTType.jpeg.identifier as CFString, 1, nil) else {
            throw ExportError.unwritable
        }
        // Keep the date, camera and GPS; the picture is already upright.
        var meta: [CFString: Any] = [:]
        for key in [kCGImagePropertyExifDictionary, kCGImagePropertyGPSDictionary, kCGImagePropertyTIFFDictionary] {
            if var d = props[key] as? [CFString: Any] {
                d.removeValue(forKey: kCGImagePropertyTIFFOrientation)
                meta[key] = d
            }
        }
        meta[kCGImagePropertyOrientation] = 1
        meta[kCGImageDestinationLossyCompressionQuality] = 0.9
        CGImageDestinationAddImage(out, image, meta as CFDictionary)
        guard CGImageDestinationFinalize(out) else { throw ExportError.unwritable }
    }

    private static func free(_ dir: URL, _ name: String, _ ext: String) -> URL {
        var url = dir.appendingPathComponent(name).appendingPathExtension(ext)
        var n = 2
        while FileManager.default.fileExists(atPath: url.path) {
            url = dir.appendingPathComponent("\(name) \(n)").appendingPathExtension(ext)
            n += 1
        }
        return url
    }

    enum ExportError: LocalizedError {
        case unreadable, unwritable
        var errorDescription: String? {
            self == .unreadable ? "This photo couldn't be read." : "The JPEG couldn't be written to Downloads."
        }
    }
}
