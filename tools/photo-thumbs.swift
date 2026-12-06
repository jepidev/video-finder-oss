// Photos for the Photos timeline, read with Apple's ImageIO (HEIC, JPEG, PNG, RAW: ARW, DNG, CR2…).
//
//   photo-thumbs [--size 320]              file paths on stdin, one per line; one JSON line each on stdout:
//       {"file", "date", "w", "h", "make", "model", "thumb": base64 JPEG (short side --size, rotated upright)}
//       or {"file", "error"}. With --meta: {"file", "date", "make", "model"} only (no picture read).
//       "date" is when it was taken (EXIF, local time "YYYY-MM-DDTHH:MM:SS") or null.
//   photo-thumbs --full <max px> <in> <out.jpg>   one photo as an upright JPEG (for the iPhone's viewer)
import Foundation
import ImageIO
import UniformTypeIdentifiers

func jpeg(_ image: CGImage, quality: Double) -> Data? {
    let data = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
    CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
    return CGImageDestinationFinalize(dest) ? data as Data : nil
}

/// preview: a RAW's own embedded JPEG is enough (reading it, not the whole RAW, is ~10x less from the NAS).
func upright(_ src: CGImageSource, maxPixels: Int, preview: Bool = false) -> CGImage? {
    let opts: [CFString: Any] = [
        preview ? kCGImageSourceCreateThumbnailFromImageIfAbsent : kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,  // EXIF orientation applied
        kCGImageSourceThumbnailMaxPixelSize: maxPixels,
        kCGImageSourceShouldCacheImmediately: true,
    ]
    return CGImageSourceCreateThumbnailAtIndex(src, CGImageSourceGetPrimaryImageIndex(src), opts as CFDictionary)
}

/// "2024:05:12 14:03:22" -> "2024-05-12T14:03:22" (local time, as the camera wrote it).
func isoDate(_ s: String?) -> String? {
    guard let s, s.count >= 19 else { return nil }
    let c = Array(s.prefix(19))
    guard c[4] == ":" || c[4] == "-", let year = Int(String(c[0..<4])), year > 1900, year < 2100 else { return nil }
    var out = String(c)
    out = out.replacingCharacters(in: out.index(out.startIndex, offsetBy: 4)...out.index(out.startIndex, offsetBy: 4), with: "-")
    out = out.replacingCharacters(in: out.index(out.startIndex, offsetBy: 7)...out.index(out.startIndex, offsetBy: 7), with: "-")
    out = out.replacingCharacters(in: out.index(out.startIndex, offsetBy: 10)...out.index(out.startIndex, offsetBy: 10), with: "T")
    return out.hasPrefix("0000") ? nil : out
}

func taken(_ props: [CFString: Any]) -> String? {
    let exif = props[kCGImagePropertyExifDictionary] as? [CFString: Any] ?? [:]
    let tiff = props[kCGImagePropertyTIFFDictionary] as? [CFString: Any] ?? [:]
    let png = props[kCGImagePropertyPNGDictionary] as? [CFString: Any] ?? [:]
    return isoDate(exif[kCGImagePropertyExifDateTimeOriginal] as? String)
        ?? isoDate(exif[kCGImagePropertyExifDateTimeDigitized] as? String)
        ?? isoDate(tiff[kCGImagePropertyTIFFDateTime] as? String)
        ?? isoDate(png[kCGImagePropertyPNGCreationTime] as? String)
}

/// --meta: only the date and the camera (reads the file's header, no picture).
func meta(_ path: String) -> [String: Any] {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, [kCGImageSourceShouldCache: false] as CFDictionary) else {
        return ["file": path, "error": "unreadable"]
    }
    let props = CGImageSourceCopyPropertiesAtIndex(src, CGImageSourceGetPrimaryImageIndex(src), nil) as? [CFString: Any] ?? [:]
    let tiff = props[kCGImagePropertyTIFFDictionary] as? [CFString: Any] ?? [:]
    return ["file": path, "date": taken(props) ?? NSNull(),
            "make": (tiff[kCGImagePropertyTIFFMake] as? String) ?? NSNull(),
            "model": (tiff[kCGImagePropertyTIFFModel] as? String) ?? NSNull()]
}

func read(_ path: String, size: Int) -> [String: Any] {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, [kCGImageSourceShouldCache: false] as CFDictionary) else {
        return ["file": path, "error": "unreadable"]
    }
    let props = CGImageSourceCopyPropertiesAtIndex(src, CGImageSourceGetPrimaryImageIndex(src), nil) as? [CFString: Any] ?? [:]
    // --size is the short side (the grid shows square tiles cut from the middle): the long side
    // follows from the photo's shape, at most 3x (panoramas stay a sensible size).
    let pw = props[kCGImagePropertyPixelWidth] as? Int ?? 0, ph = props[kCGImagePropertyPixelHeight] as? Int ?? 0
    let long = pw > 0 && ph > 0 ? min(size * max(pw, ph) / min(pw, ph), size * 3) : size
    let raw = ["arw", "dng", "cr2", "cr3", "nef", "raf", "orf", "rw2", "srw", "pef"].contains(url.pathExtension.lowercased())
    var thumb = raw ? upright(src, maxPixels: long, preview: true) : nil
    if let t = thumb, min(t.width, t.height) < size / 2 { thumb = nil }  // only a tiny preview inside: decode it
    if thumb == nil { thumb = upright(src, maxPixels: long) }
    guard let thumb, let data = jpeg(thumb, quality: 0.7) else {
        return ["file": path, "error": "no picture"]
    }
    var w = props[kCGImagePropertyPixelWidth] as? Int ?? thumb.width
    var h = props[kCGImagePropertyPixelHeight] as? Int ?? thumb.height
    // Turned sideways by its orientation: the thumbnail is upright, so its shape decides.
    if (w > h) != (thumb.width > thumb.height) { swap(&w, &h) }
    let tiff = props[kCGImagePropertyTIFFDictionary] as? [CFString: Any] ?? [:]
    return ["file": path, "date": taken(props) ?? NSNull(), "w": w, "h": h,
            "make": (tiff[kCGImagePropertyTIFFMake] as? String) ?? NSNull(),
            "model": (tiff[kCGImagePropertyTIFFModel] as? String) ?? NSNull(),
            "thumb": data.base64EncodedString()]
}

let args = Array(CommandLine.arguments.dropFirst())
if args.first == "--full" {
    guard args.count == 4, let max = Int(args[1]),
          let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[2]) as CFURL, nil),
          let img = upright(src, maxPixels: max), let data = jpeg(img, quality: 0.85) else {
        FileHandle.standardError.write(Data("could not read \(args.dropFirst(2).first ?? "")\n".utf8))
        exit(1)
    }
    do { try data.write(to: URL(fileURLWithPath: args[3]), options: .atomic) } catch { exit(1) }
    exit(0)
}

var size = 320
let metaOnly = args.contains("--meta")
if let i = args.firstIndex(of: "--size"), i + 1 < args.count, let n = Int(args[i + 1]) { size = n }
let out = FileHandle.standardOutput
let lock = NSLock()
// Several photos at a time: reading from the NAS and decoding overlap.
let queue = OperationQueue()
queue.maxConcurrentOperationCount = 6
while let line = readLine() {
    let path = line.trimmingCharacters(in: .newlines)
    guard !path.isEmpty else { continue }
    queue.addOperation {
        let result = autoreleasepool { metaOnly ? meta(path) : read(path, size: size) }
        guard let json = try? JSONSerialization.data(withJSONObject: result) else { return }
        lock.lock()
        out.write(json + Data("\n".utf8))
        lock.unlock()
    }
    // Don't read the whole list ahead: memory stays flat on a folder of thousands.
    while queue.operationCount > 24 { usleep(2000) }
}
queue.waitUntilAllOperationsAreFinished()
