import CoreLocation
import AVFoundation
import CoreImage
import AppKit
import SwiftUI
import Foundation

/// Thumbnails, kept in memory. The first screenful of a new search is fetched before the results
/// show, so each tile appears with its picture (one after the other) instead of grey boxes that
/// fill in a row at a time.
enum Thumbs {
    /// Decoded, ready to draw (scrolling back shows them at once), with the small JPEGs behind
    /// them, so a picture pushed out of the first is decoded again without asking the engine.
    static let cache = ThumbCache()
    private static let inFlight = InFlight()

    static func load(_ url: URL) async -> NSImage? {
        if let img = cache.object(forKey: url as NSURL) { return img }
        if let data = cache.data(for: url), let img = decode(data) {
            cache.setObject(img, forKey: url as NSURL)
            return img
        }
        // Several tiles asking for the same picture at once share one request.
        return await inFlight.run(url) {
            guard let (data, resp) = try? await Net.session.data(from: url),
                  (resp as? HTTPURLResponse).map({ $0.statusCode == 200 }) ?? true,
                  let img = decode(data) else { return nil }
            cache.setData(data, for: url)
            cache.setObject(img, forKey: url as NSURL)
            return img
        }
    }

    /// Decoded now (off the main thread), not on first draw: no blank frame while scrolling.
    static func decode(_ data: Data) -> NSImage? {
        guard let src = CGImageSourceCreateWithData(data as CFData, nil),
              let cg = CGImageSourceCreateImageAtIndex(src, 0, [kCGImageSourceShouldCacheImmediately: true] as CFDictionary)
        else { return NSImage(data: data) }
        return NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
    }

    /// At most 6 at a time, in order (the first screen first). Stops when its task is cancelled,
    /// so a new search never waits behind the previous one's thumbnails.
    static func preload(_ hits: [Hit], first n: Int = 24) async {
        await preload(urls: hits.prefix(n).map(\.thumbnail))
    }

    /// The same for any list of thumbnail URLs (the Photos timeline's next months); those already
    /// in memory cost nothing.
    static func preload(urls all: [URL]) async {
        let urls = all.filter { cache.object(forKey: $0 as NSURL) == nil }
        await withTaskGroup(of: Void.self) { group in
            var next = 0
            for _ in 0..<min(6, urls.count) {
                let u = urls[next]; next += 1
                group.addTask { _ = await load(u) }
            }
            while await group.next() != nil {
                if Task.isCancelled { group.cancelAll(); return }
                if next < urls.count {
                    let u = urls[next]; next += 1
                    group.addTask { _ = await load(u) }
                }
            }
        }
    }
}

/// Least-recently-used caches with a size budget: decoded pictures (about 1.5 GB) and their
/// JPEG files (about 400 MB, so tens of thousands of thumbnails). Unlike NSCache, nothing is
/// thrown away until the budget is used up, oldest first.
final class ThumbCache: @unchecked Sendable {
    private let lock = NSLock()
    private var images = LRU<NSURL, NSImage>(limit: 1_500_000_000)
    private var files = LRU<URL, Data>(limit: 400_000_000)

    func object(forKey url: NSURL) -> NSImage? {
        lock.lock(); defer { lock.unlock() }
        return images.get(url)
    }

    func setObject(_ img: NSImage, forKey url: NSURL) {
        let px = img.representations.first.map { $0.pixelsWide * $0.pixelsHigh } ?? Int(img.size.width * img.size.height)
        lock.lock(); defer { lock.unlock() }
        images.set(url, img, cost: max(px, 1) * 4)
    }

    func data(for url: URL) -> Data? {
        lock.lock(); defer { lock.unlock() }
        return files.get(url)
    }

    func setData(_ data: Data, for url: URL) {
        lock.lock(); defer { lock.unlock() }
        files.set(url, data, cost: data.count)
    }
}

/// A plain LRU: a dictionary plus a use counter; the least recently used go first when over budget.
struct LRU<K: Hashable, V> {
    let limit: Int
    private var items: [K: (value: V, cost: Int, used: UInt64)] = [:]
    private var total = 0
    private var clock: UInt64 = 0

    init(limit: Int) { self.limit = limit }

    mutating func get(_ k: K) -> V? {
        guard var e = items[k] else { return nil }
        clock += 1
        e.used = clock
        items[k] = e
        return e.value
    }

    mutating func set(_ k: K, _ v: V, cost: Int) {
        clock += 1
        if let old = items[k] { total -= old.cost }
        items[k] = (v, cost, clock)
        total += cost
        guard total > limit else { return }
        // Over budget: drop the oldest quarter-ish in one go (sorting on every insert would be slow).
        let byAge = items.sorted { $0.value.used < $1.value.used }
        for (key, e) in byAge where total > limit * 3 / 4 {
            items[key] = nil
            total -= e.cost
        }
    }
}

/// One request per URL at a time; later callers wait for the first one's answer.
actor InFlight {
    private var running: [URL: Task<NSImage?, Never>] = [:]

    func run(_ url: URL, _ work: @escaping @Sendable () async -> NSImage?) async -> NSImage? {
        if let t = running[url] { return await t.value }
        let t = Task { await work() }
        running[url] = t
        let out = await t.value
        running[url] = nil
        return out
    }
}

/// Clip dates from the engine: Sony writes "2025-06-04T10:12:00-04:00", ffprobe (DJI, iPhone)
/// "2025-10-29T16:45:23.000000Z"; the plain ISO parser refuses the fraction.
func parseDate(_ s: String) -> Date? {
    let plain = ISO8601DateFormatter()
    if let d = plain.date(from: s) { return d }
    let frac = ISO8601DateFormatter()
    frac.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return frac.date(from: s)
}

/// Apps opened from the Dock get a minimal PATH without Homebrew (ffmpeg lives there).
func toolEnvironment() -> [String: String] {
    var env = ProcessInfo.processInfo.environment
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + (env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin")
    return env
}

/// One search hit: a clip and the moment that matched best.
struct Hit: Identifiable, Hashable {
    let id: String
    let path: String
    let lut: String?  // the LUT it plays through (Sony S-Log3, DJI D-Log M), relative to luts/
    let thumbnail: URL
    let time: Double
    var date: Date?
    var isMatch = false  // a description or your keyword says it (vs. only looks similar)
    var preview: String?  // Insta360: the dual-fisheye .lrv that plays as a look-around view
    var light: String?    // a small copy for playing several at once (DJI .LRF, Insta360 .lrv)
    var lens360: Lens360? // Insta360 factory calibration: where the two lenses really meet
    var aspect: Double?   // width / height as it shows (from the engine), for the justified grid
    var said: String?     // found in what's said: the line that says it (starts at the word)
    var isSaid = false    // found only through what's said ("Said in the video")
    var isPhoto = false   // a photo in the search's mixed grid (engine.photoHits has it, same id)
    var url: URL { URL(fileURLWithPath: path) }
    var is360: Bool { preview != nil }
    /// 360 frames come in pairs per moment (lens 1, lens 2): look the way the matching one did.
    var startYaw: Double { (Int(thumbnail.lastPathComponent) ?? 0) % 2 == 1 ? .pi : 0 }

    /// What to play: the original, or a 360 recording's small preview seen through a View360.
    /// light: play the small copy when there is one (grid hover, multicam); maxWidth: frames are
    /// coloured at this size, not the original's (4K log through a LUT is heavy).
    /// What AVFoundation plays straight from the file (some only when told it's MP4).
    static let mp4Like: Set<String> = ["mov", "mp4", "m4v", "insv", "lrv", "lrf"]

    func playerItem(lut: CIFilter?, view: View360? = nil, light: Bool = false,
                    maxWidth: CGFloat = 1920) async -> (AVPlayerItem, AVAsset) {
        let view = view ?? View360(yaw: startYaw, lens: lens360)
        if Net.isRemote {
            // Another Mac's library: the files aren't here. 360 recordings play their small preview
            // from it; everything else the stream it makes (720p for hover/multicam, 1080p on the
            // clip page), with the LUT put on there.
            if preview != nil, let u = URL(string: "/video/\(id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id)?quality=light",
                                           relativeTo: thumbnail)?.absoluteURL {
                let asset = View360.asset(Net.media(u))
                return (await View360.item(for: asset, view: view), asset)
            }
            // The clip page plays the quality chosen under the video (Auto = 720p by default);
            // multicam and duplicates always the 720p stream.
            let quality = light ? .auto : PlayQuality.current
            let ext = url.pathExtension.lowercased()
            if quality == .original, ["mov", "mp4", "m4v"].contains(ext),
               let u = URL(string: "/video/\(id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id)?quality=original",
                           relativeTo: thumbnail)?.absoluteURL {
                // The file itself, coloured here like a file on the NAS.
                let asset = AVURLAsset(url: Net.media(u))
                return (lut != nil ? await LUT.item(for: asset, lut: lut!, maxWidth: maxWidth) : AVPlayerItem(asset: asset), asset)
            }
            var c = URLComponents(url: URL(string: "/api/stream/index.m3u8", relativeTo: thumbnail)!.absoluteURL,
                                  resolvingAgainstBaseURL: false)!
            c.queryItems = [.init(name: "id", value: id),
                            .init(name: "q", value: quality == .original ? "1080" : quality.stream),  // MTS & co: no file to play
                            .init(name: "lut", value: lut == nil ? "0" : "1")]
            let asset = AVURLAsset(url: Net.media(c.url!))
            return (AVPlayerItem(asset: asset), asset)
        }
        if let preview {
            let asset = View360.asset(URL(fileURLWithPath: preview))
            return (await View360.item(for: asset, view: view), asset)
        }
        let file = light ? self.light.map(URL.init(fileURLWithPath:)) ?? url : url
        let ext = file.pathExtension.lowercased()
        if !Self.mp4Like.contains(ext) {
            // MTS (AVCHD), AVI, MKV…: AVFoundation can't open them, so play the engine's HLS stream
            // (ffmpeg, the same one the iPhone uses). The engine puts the LUT on, too.
            var c = URLComponents(url: URL(string: "/api/stream/index.m3u8", relativeTo: thumbnail)!.absoluteURL,
                                  resolvingAgainstBaseURL: false)!
            c.queryItems = [.init(name: "id", value: id), .init(name: "q", value: "1080"),
                            .init(name: "lut", value: lut == nil ? "0" : "1")]
            let asset = AVURLAsset(url: c.url!)
            return (AVPlayerItem(asset: asset), asset)
        }
        // .LRF, .lrv and .insv are plain MP4 under another name; AVFoundation refuses them by extension
        // (older Insta360s left a .insv per lens with no preview, which played as a grey box).
        let plain = ["mov", "mp4", "m4v"].contains(ext)
        let asset = plain ? AVURLAsset(url: file) : View360.asset(file)
        return (lut != nil ? await LUT.item(for: asset, lut: lut!, maxWidth: maxWidth) : AVPlayerItem(asset: asset), asset)
    }
}

/// A camera sync running in the engine (vf.sync), as /api/sync_status reports it.
struct SyncJob: Decodable {
    struct Pair: Decodable, Identifiable {
        let a: String
        let b: String
        let a_id: String?
        let b_id: String?
        let apart: Double
        var id: String { a + b }
    }
    let state: String          // idle / running / done / failed
    let track: String?
    let message: String?
    let suggestions: [Pair]?
}

/// What was said in a clip (vf/transcripts.py): lines with their words' times.
struct Transcript: Decodable, Equatable {
    struct Word: Decodable, Equatable {
        let w: String; let s: Double; let e: Double
        var auto: String? = nil  // fixed by a rule learned from corrections: what the model wrote
    }
    struct Line: Decodable, Equatable {
        let s: Double
        let e: Double
        let text: String
        let words: [Word]?
        let edited: Bool?
        var speaker: String? = nil   // "S1", "S2"… (who's talking)
    }
    struct Speaker: Decodable, Equatable { let name: String? }
    let language: String
    let engine: String
    let model: String?
    let edited: Bool?
    let segments: [Line]
    var speakers: [String: Speaker]? = nil
    /// Speaker labels show only when more than one person talks.
    var multiSpeaker: Bool { (speakers?.count ?? 0) > 1 }
    func speakerName(_ id: String) -> String {
        speakers?[id]?.name ?? "Speaker \(id.dropFirst())"
    }
}

/// Transcribing a clip in the engine, as /api/transcript/status reports it.
struct TranscriptJob: Decodable, Equatable {
    let state: String        // idle / detecting / detected / waiting / transcribing / done / silent / failed
    let language: String?
    let name: String?        // "French"
    let engine: String?      // whisper / parakeet
    let confidence: Double?
    let progress: Double?
    let message: String?
    var running: Bool { ["detecting", "waiting", "transcribing"].contains(state) }
}

struct TranscriptLanguage: Decodable, Hashable { let code: String; let name: String }

/// What a transcribed clip is about: Claude's (or an agent's) few sentences and topic tags.
struct TranscriptSummary: Decodable, Equatable {
    let text: String
    let tags: [String]
    let model: String?
    let stale: Bool?   // a line was corrected after it was written
}

/// /api/transcript: the saved transcript (or none), the language choices, any job.
struct TranscriptInfo: Decodable {
    let transcript: Transcript?
    let summary: TranscriptSummary?
    let waiting: Bool?       // kept on this Mac until the folder's index is free
    let languages: [TranscriptLanguage]
    let job: TranscriptJob?
}

/// What the detail page shows about one clip.
struct ClipDetails {
    var name = ""
    var date: Date?
    var duration = 0.0
    var camera = ""
    var lens = ""
    var description = ""         // one sentence, from the description model (Qwen)
    var actions: [String] = []   // what happens (description model)
    var keywords: [String] = []  // found in the picture (descriptions, else Apple Vision)
    var sounds: [String] = []    // heard (Apple sound recognizer)
    var tags: [String] = []      // yours
    var favorite = false
    var nots: [String] = []      // searches marked "not accurate" for this clip
    var folder = ""              // full path of the footage folder
    var shoot = ""               // the shoot it belongs to (camera subfolders count as one)
    var synced = false           // its shoot's cameras are on one timeline (Same Moment works)
    var similar: [Hit] = []
    var people: [ClipPerson] = []   // faces recognized in this clip (vf/facelib.in_clip)
    var place = ""                  // its folders after the year: "2025-06-04-park-day / camera-a"
    var gps: GPSPlace?              // where it was shot, or a maybe (vf/places.py)
}

/// Someone seen in a clip: the clip page's People row.
/// A photo's page (vf/server.photo_details): what the description saw, who's in it, look-alikes, its folder.
struct PhotoDetails {
    var place = ""
    var shot = ""
    var keywords: [String] = []
    var actions: [String] = []
    var people: [ClipPerson] = []
    var similar: [MediaItem] = []
    var folder: [MediaItem] = []     // around this photo, in shooting order
    var folderTotal = 0
    var described = false            // the description model has seen it
    var looked = false               // search vectors and faces are done
    var tags: [String] = []          // yours
    var favorite = false
    var nots: [String] = []          // keywords you said are wrong (hidden, and no match for them)
    var faceBoxes: [FaceBox] = []    // every face found, where it is (for the name on hover)
    var gps: GPSPlace?               // where it was shot, or a maybe (vf/places.py)
}

/// A face in a photo: its box (0-1 of the picture) and who it is, when known.
struct FaceBox: Decodable, Hashable {
    let x: Double, y: Double, w: Double, h: Double
    let id: String?
    let name: String?
}

struct ClipPerson: Decodable, Hashable, Identifiable {
    let id: String
    let name: String?
    let face: String
    let faces: Int
}

/// What "Not accurate" would change, shown before doing it.
struct RejectPreview: Decodable, Identifiable {
    let name: String
    let search: String
    let removeTags: [String]
    let hideFound: [String]
    var hitID = ""
    var id: String { hitID + search }
    private enum CodingKeys: String, CodingKey { case name, search, removeTags, hideFound }
}

/// Starts the Python search engine (vf.server) and talks to it over localhost.
@MainActor
final class Engine: ObservableObject {
    @Published var ready = false
    /// What's still loading, for the line under the search field; nil once everything is.
    @Published var loadingText: String? = "Starting Video Finder…"
    @Published var nasSlow: Double?  // seconds the NAS has been silent, when it's slow to answer
    @Published var searching = false  // a search is on its way (spinner in the search field)
    @Published var engineState = "Not started"    // for the settings page
    @Published var hits: [Hit] = []
    /// Photos that match the search (shown in their own section), and how many in all.
    @Published var photoHits: [MediaItem] = [] {
        didSet { photoByID = Dictionary(photoHits.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a }) }
    }
    private(set) var photoByID: [String: MediaItem] = [:]

    /// A search's photo as a tile of the clips' grid (its own shape; a click opens the viewer).
    func photoHit(_ m: MediaItem) -> Hit {
        Hit(id: m.id, path: m.path, lut: nil, thumbnail: m.thumbnail, time: 0, date: m.date, isMatch: true,
            aspect: m.aspect, isPhoto: true)
    }
    @Published var photoTotal = 0
    /// "photos of …" / "videos of …": the search asked for one kind only ("photo" / "video").
    @Published var onlyKind: String?
    /// Only photos in the results ("photos of …", or the Photos / Screenshots switch): all of them.
    var photosOnly: Bool { onlyKind == "photo" || onlyKind == "screenshot" }
    /// A photo from the search results open full screen.
    @Published var viewingPhoto: MediaItem?
    /// A photo to open in the Photos grid's viewer (the grid keeps its own).
    @Published var photoRequest: MediaItem?
    /// Hide rules, and a counter the Photos grid reloads on when they change.
    @Published var hiddenRules: [HideRule] = []
    /// The confirm sheet of a new hide rule (right-click → Hide …), shown over everything.
    @Published var hideRequest: HideRequest?
    @Published var hideProblem: String?
    @Published var hiddenVersion = 0
    /// The engine's library version (/api/status): goes up each time it swaps in new videos or
    /// photos (new clips indexed, the NAS caught up after the start), so the grids refresh.
    @Published var libraryVersion = 0
    /// Goes up when the engine restarted under the app (crashed, updated, restarted by hand):
    /// open pages, thumbnails and grids that failed meanwhile load again.
    @Published var engineEpoch = 0
    private var engineStarted: Double?
    private var watchingStatus = false
    /// Search also shows what the rules hide (the checkbox under the search field).
    @Published var includeHidden = UserDefaults.standard.bool(forKey: "includeHidden") {
        didSet {
            UserDefaults.standard.set(includeHidden, forKey: "includeHidden")
            if !lastQuery.isEmpty { search(lastQuery) }
        }
    }
    /// Search results newest first instead of best match first (the checkbox under the search field).
    @Published var newestFirst = UserDefaults.standard.bool(forKey: "newestFirst") {
        didSet {
            UserDefaults.standard.set(newestFirst, forKey: "newestFirst")
            if !lastQuery.isEmpty { search(lastQuery) }
        }
    }
    /// All / Photos / Videos / Screenshots for search results (the Photos grid's switch); empty = All.
    @Published var searchKind = UserDefaults.standard.string(forKey: "searchKind") ?? "all" {
        didSet {
            UserDefaults.standard.set(searchKind, forKey: "searchKind")
            if !lastQuery.isEmpty { search(lastQuery) }
        }
    }
    @Published var maybe: [Hit] = []   // weaker matches, shown under a line
    @Published var selected: Hit?      // open on the detail page
    /// The list the clip page was opened from (the search, a folder, Claude's list): its ‹ › and first row.
    @Published var browse: [Hit] = []
    @Published var browseTitle: String?
    @Published var showPhotos = false  // the Photos timeline instead of the search
    @Published var showMap = false     // the Map page: photos and videos by place
    @Published var timeline: ShootTimeline?  // a shoot's cameras played together (multicam)
    @Published var timelineVersion = 0      // bumps when the timeline is re-read (after a sync)
    var timelineStart: Double?               // shared time the multicam opens at
    @Published var random: [Hit] = []  // shown while the search is empty; a new set each launch
    @Published var collection: String?  // title of a list of clips Claude sent (videofinder://show)
    var focus: String?  // a clip the grid scrolls to when it shows (the one Open Folder came from)
    /// A clip page opens at the start, except from a link that names a moment (videofinder://open?t=).
    var openAt: Double?
    @Published var resultsVersion = 0  // bumps with each new set of results, to replay the appear animation
    private let randomSeed = UUID().uuidString
    @Published var pendingReject: RejectPreview?  // waiting for the user to confirm
    @Published var requestedQuery: String?        // set by the clip page ("Same folder"); the search field picks it up
    /// The person opened from the People list, and the search that shows their clips: Back on
    /// that search goes back to the list, scrolled to them.
    var peopleReturn: (id: String, query: String)?
    var peopleCache: [Person] = []
    var peopleHiddenCount = 0
    var peopleCacheWithHidden: [Person] = []  // the same with "Show hidden" on
    /// Where the People list was when someone was opened: the face at the top, the list's order
    /// then (to land on the next face when that one got hidden or merged), filter and selection.
    var peopleSpot: (top: String?, order: [String], filter: String, selection: Set<String>)?
    @Published private(set) var lastVisual = ""   // the search words without dates/"favorites"
    private var lastQuery = ""

    let root: URL
    /// VF_PORT: tests (a second copy of the app on a test engine).
    private let port = Int(ProcessInfo.processInfo.environment["VF_PORT"] ?? "") ?? 8766
    private var process: Process?
    private var searchTask: Task<Void, Never>?
    private var backgroundThumbs: Task<Void, Never>?

    init() {
        // Repo folder: baked into Info.plist by make-app.sh, or VF_ROOT when run from Xcode/swift run.
        // The project folder (it has the search engine and its Python). Normally the one setup.sh
        // built the app from; if that moved, the usual place. The first one with Python wins.
        // Plain strings: newer Swift compilers find URL.path ambiguous inside this list.
        let home: String = NSHomeDirectory()
        let candidates: [String] = [ProcessInfo.processInfo.environment["VF_ROOT"],
                                    Bundle.main.object(forInfoDictionaryKey: "VFRoot") as? String,
                                    home + "/Documents/git/video-finder",
                                    home + "/Downloads/video-finder"].compactMap { $0 }
        let found = candidates.first {
            FileManager.default.isExecutableFile(atPath: ($0 as NSString).appendingPathComponent(".venv/bin/python"))
        }
        root = URL(fileURLWithPath: found ?? candidates.first!)
    }

    var base: URL {
        if let remoteHost, let r = remote, let b = RemoteLink.base(host: remoteHost, port: r.port) { return b }
        return URL(string: "http://127.0.0.1:\(port)")!
    }
    /// The other Mac whose library this window shows (Settings → Library), nil = this Mac's engine.
    @Published private(set) var remote: RemoteMac?
    /// The address of it that answered (home network or Tailscale).
    @Published private(set) var remoteHost: String?
    var isRemote: Bool { remote != nil }

    /// This launch uses the other Mac when Settings says so, or (Automatic) when the library's
    /// folders aren't mounted here and the other Mac answers.
    private func chooseRemote() async -> Bool {
        // VF_REMOTE="host:port:code" (tests: a second copy of the app on another Mac's library).
        if let v = ProcessInfo.processInfo.environment["VF_REMOTE"] {
            let p = v.split(separator: ":").map(String.init)
            if p.count == 3, let port = Int(p[1]) {
                RemoteLink.override = RemoteMac(name: p[0], lan: p[0], tailscale: nil, port: port, token: p[2])
            }
        }
        guard let r = RemoteLink.override ?? RemoteMac.saved else { return false }
        switch RemoteLink.override != nil ? .remote : LibraryPlace.current {
        case .local: return false
        case .auto: if LibraryPlace.libraryMounted() { return false }
        case .remote: break
        }
        remote = r
        Net.use(token: r.token)
        loadingText = "Connecting to \(r.name)…"
        engineState = loadingText ?? ""
        while !Task.isCancelled {
            if let found = await RemoteLink.reach(RemoteLink.override ?? RemoteMac.saved ?? r) {
                remote = RemoteLink.override ?? RemoteMac.saved ?? r
                remoteHost = found.host
                return true
            }
            if LibraryPlace.current == .auto, LibraryPlace.libraryMounted() {
                // The NAS came back meanwhile: use this Mac after all.
                remote = nil
                Net.use(token: nil)
                return false
            }
            loadingText = "Can't reach \(r.name). Away from home, Tailscale needs to be on. Trying again…"
            engineState = loadingText ?? ""
            try? await Task.sleep(for: .seconds(5))
        }
        return true
    }

    /// Another Mac's library: wait for its engine through its phone server, then keep checking
    /// that it answers (switching between home network and Tailscale when this Mac moves).
    private func startRemote() async {
        while !Task.isCancelled {
            if await ping() { break }
            try? await Task.sleep(for: .seconds(1))
        }
        await becameReady()
        engineState = "Using \(remote?.name ?? "the other Mac")'s library"
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(10))
            if await ping() { continue }
            guard let r = remote, let found = await RemoteLink.reach(RemoteLink.override ?? RemoteMac.saved ?? r) else {
                nasSlow = nil
                loadingText = "\(remote?.name ?? "The other Mac") isn't answering…"
                continue
            }
            if found.host != remoteHost { remoteHost = found.host }
            if loadingText?.hasSuffix("isn't answering…") == true { loadingText = nil }
        }
    }

    /// Starts the engine, then keeps it alive: if it stops answering (crashed, or it was another
    /// app instance's engine that has since quit), a new one is started.
    func start() async {
        if await chooseRemote() { return await startRemote() }
        await launch()
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(5))
            if await ping() { continue }
            if let p = process, p.isRunning { continue }  // still loading its models
            ready = false
            await launch()
            if ready { search(lastQuery) }
        }
    }

    private func launch() async {
        if await ping() { await becameReady(); return }  // one is already running
        let p = Process()
        p.executableURL = root.appendingPathComponent(".venv/bin/python")
        p.arguments = ["-m", "vf.server", String(port)]
        p.currentDirectoryURL = root
        p.environment = toolEnvironment()
        // Its messages go to engine.log, to see why it didn't start (Settings shows the path).
        let support = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Video Finder")
        try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        let log = support.appendingPathComponent("engine.log")
        FileManager.default.createFile(atPath: log.path, contents: nil)
        p.standardOutput = try? FileHandle(forWritingTo: log)
        p.standardError = p.standardOutput
        engineState = "Starting…"
        loadingText = "Starting Video Finder…"
        do { try p.run() } catch {
            engineState = "Couldn't start \(p.executableURL?.path ?? ""): \(error.localizedDescription). "
                + "Run setup.sh in the project folder."
            NSLog("Video Finder: engine failed to start: \(error)"); return
        }
        process = p
        // It answers within a second or two and says what it's loading (/api/status).
        while !(await ping()) {
            if !p.isRunning {
                engineState = "Stopped. Details in ~/Library/Application Support/Video Finder/engine.log"
                loadingText = "The search engine stopped. Details in Settings."
                NSLog("Video Finder: engine exited"); return
            }
            try? await Task.sleep(for: .milliseconds(250))
        }
        await becameReady()
    }

    /// The library is loaded: show the home grid, and keep the loading line up to date until
    /// the search model is in and the NAS has been checked for newer indexes.
    private func becameReady() async {
        ready = true
        engineState = "Ready"
        Task { await loadHiddenRules() }  // the search's "Include hidden photos" shows when there are some
        Task {
            while let st = await status(), !(st.model && !(st.syncing ?? false)) {
                apply(st)
                try? await Task.sleep(for: .milliseconds(500))
            }
            loadingText = nil
        }
        guard !watchingStatus else { await loadRandom(); return }  // one watcher, however many restarts
        watchingStatus = true
        Task {  // keeps telling whether the NAS answers (shown at the bottom of the window)
            while true {
                let st = await status()
                let slow = st?.nasSlow
                if slow != nasSlow { nasSlow = slow }
                if let v = st?.version, v != libraryVersion { libraryVersion = v }
                if let s = st?.started, st?.ready == true {
                    if let before = engineStarted, before != s { engineRestarted() }
                    engineStarted = s
                }
                try? await Task.sleep(for: .seconds(4))
            }
        }
        await loadRandom()
        Task.detached(priority: .utility) { await self.warmPeople() }
    }

    /// The People list and its faces, fetched once the app is up, so the first opening of the
    /// People sheet already has them.
    /// The engine came back as a new process: what was loading when it went away loads again.
    private func engineRestarted() {
        engineEpoch += 1
        if !lastQuery.isEmpty { search(lastQuery) }
        Task { await loadRandom() }
    }

    func warmPeople() async {
        // Both lists (with and without hidden people): the sheet opens on either.
        guard let data = await get("api/people?hidden=1"),
              let r = try? JSONDecoder().decode(PeopleResponse.self, from: data) else { return }
        await MainActor.run {
            if peopleCacheWithHidden.isEmpty { peopleCacheWithHidden = r.people }
            if peopleCache.isEmpty {
                peopleCache = r.people.filter { $0.hidden != true }
                peopleHiddenCount = r.hidden ?? 0
            }
        }
        let urls = r.people.compactMap { URL(string: $0.face, relativeTo: base)?.absoluteURL }
        await Thumbs.preload(urls: urls)
    }

    struct EngineStatus: Decodable {
        let ready: Bool; let model: Bool; let syncing: Bool?; let stage: String; let clips: Int?
        let nasSlow: Double?
        let version: Int?
        let started: Double?   // when this engine process started: a new value = it restarted
    }

    private func status() async -> EngineStatus? {
        var req = URLRequest(url: base.appendingPathComponent("api/status"))
        req.timeoutInterval = 1
        guard let (data, _) = try? await Net.session.data(for: req) else { return nil }
        return try? JSONDecoder().decode(EngineStatus.self, from: data)
    }

    private func apply(_ st: EngineStatus) {
        if !st.ready {
            loadingText = st.stage == "Starting" ? "Starting Video Finder…" : "\(st.stage)…"
        } else if !st.model {
            loadingText = "Loading the search model… you can browse meanwhile"
        } else if st.syncing ?? false {
            loadingText = "Checking the NAS for newer clips…"
        }
        engineState = loadingText ?? "Ready"
    }

    private func loadRandom() async {
        var comps = URLComponents(url: base.appendingPathComponent("api/random"), resolvingAgainstBaseURL: false)!
        // A pool big enough for any window and tile size; the home page shows the rows that fit.
        comps.queryItems = [URLQueryItem(name: "n", value: "300"), URLQueryItem(name: "seed", value: randomSeed)]
        guard let (data, _) = try? await Net.session.data(from: comps.url!),
              let res = try? JSONDecoder().decode(SearchResponse.self, from: data) else { return }
        let fresh = res.results.compactMap(hit)
        // Show once the first screen has pictures; the rest fade in as they arrive.
        await Thumbs.preload(fresh, first: 40)
        random = fresh
        Task.detached(priority: .utility) { await Thumbs.preload(fresh, first: 1000) }
    }

    func stop() { process?.terminate() }

    /// The engine is up with its library loaded (older engines: /api/search answers).
    private func ping() async -> Bool {
        if let st = await status() {
            if !st.ready { apply(st) }
            return st.ready
        }
        var req = URLRequest(url: base.appendingPathComponent("api/search"))
        req.timeoutInterval = 1
        return (try? await Net.session.data(for: req)).map { ($0.1 as? HTTPURLResponse)?.statusCode == 200 } ?? false
    }

    /// Debounced: typing fast only sends the last query.
    func search(_ text: String) {
        searchTask?.cancel()
        backgroundThumbs?.cancel()  // don't make this search wait behind the last one's thumbnails
        let q = text.trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { hits = []; maybe = []; photoHits = []; photoTotal = 0; lastVisual = ""; searching = false; return }
        lastQuery = q
        searching = true
        searchTask = Task {
            try? await Task.sleep(for: .milliseconds(150))
            guard !Task.isCancelled, ready else { return }
            defer { if !Task.isCancelled { searching = false } }  // a newer search keeps the spinner
            var comps = URLComponents(url: base.appendingPathComponent("api/search"), resolvingAgainstBaseURL: false)!
            comps.queryItems = [URLQueryItem(name: "q", value: q)]
            if includeHidden { comps.queryItems?.append(URLQueryItem(name: "hidden", value: "1")) }
            if newestFirst { comps.queryItems?.append(URLQueryItem(name: "order", value: "date")) }
            if searchKind != "all" { comps.queryItems?.append(URLQueryItem(name: "kind", value: searchKind)) }
            comps.queryItems?.append(URLQueryItem(name: "mixed", value: "1"))  // every photo, in the grid with the clips
            guard let (data, _) = try? await Net.session.data(from: comps.url!),
                  let res = try? JSONDecoder().decode(SearchResponse.self, from: data),
                  !Task.isCancelled else { return }
            let newHits = res.results.compactMap(hit)
            let newMaybe = (res.maybe ?? []).compactMap(hit)
            // Show as soon as the first row or two have pictures; the rest load while they fade in.
            await Thumbs.preload(newHits + newMaybe, first: 8)
            guard !Task.isCancelled else { return }
            hits = newHits
            photoHits = (res.photos ?? []).compactMap(mediaItem)
            photoTotal = res.photosTotal ?? photoHits.count
            onlyKind = res.only
            resultsVersion += 1
            maybe = newMaybe
            // The rest in the background, so tiles further down are ready when you scroll to them;
            // cancelled by the next search.
            backgroundThumbs?.cancel()
            backgroundThumbs = Task.detached(priority: .utility) { await Thumbs.preload(newHits + newMaybe, first: 1000) }
            lastVisual = res.visual ?? q
        }
    }

    /// "Yes, this is what I searched for": the search words become one of your keywords on
    /// that clip, so it ranks first for this search from now on.
    func confirm(_ h: Hit) async {
        let words = lastVisual.trimmingCharacters(in: .whitespaces)
        guard !words.isEmpty, let d = await details(h.id) else { return }
        if !d.tags.contains(where: { $0.caseInsensitiveCompare(words) == .orderedSame }) {
            guard await save(h.id, tags: d.tags + [words]) != nil else { return }
        }
        // Move it up right away, then refresh from the engine.
        maybe.removeAll { $0.id == h.id }
        if !hits.contains(h) { hits.insert(h, at: 0) }
        search(lastQuery)
    }

    func details(_ id: String) async -> ClipDetails? {
        var comps = URLComponents(url: base.appendingPathComponent("api/clip"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        guard let (data, _) = try? await Net.session.data(from: comps.url!) else { return nil }
        return decodeDetails(data)
    }

    /// Every clip of this clip's shoot, in recording order (it is among them).
    func sameFolder(_ id: String) async -> [Hit] {
        var comps = URLComponents(url: base.appendingPathComponent("api/folder"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        struct Folder: Decodable { let clips: [Clip] }
        guard let (data, _) = try? await Net.session.data(from: comps.url!),
              let f = try? JSONDecoder().decode(Folder.self, from: data) else { return [] }
        return f.clips.compactMap(hit)
    }

    /// Saves your keywords and/or favorite next to the footage. Nil if it couldn't be saved.
    func save(_ id: String, tags: [String]? = nil, favorite: Bool? = nil, nots: [String]? = nil) async -> ClipDetails? {
        var req = URLRequest(url: base.appendingPathComponent("api/clip/user"))
        req.httpMethod = "POST"
        var body: [String: Any] = ["id": id]
        if let tags { body["tags"] = tags }
        if let favorite { body["favorite"] = favorite }
        if let nots { body["not"] = nots }
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, resp) = try? await Net.session.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return decodeDetails(data)
    }

    // MARK: Compressed copies (clip page; the same jobs the iPhone's downloads use, vf/export.py)

    struct ExportJob: Decodable {
        let job: String?; let state: String; let progress: Double?; let name: String?
        let file: String?; let error: String?
    }

    /// quality: "720", "1080", "2160"; lut: through the clip's log LUT. Poll exportStatus.
    /// part: only that stretch of the clip, in seconds (the clip page's In / Out points).
    func exportStart(_ id: String, quality: String, lut: Bool, part: ClosedRange<Double>? = nil) async -> ExportJob? {
        var body: [String: Any] = ["id": id, "quality": quality, "lut": lut]
        if let part { body["start"] = part.lowerBound; body["end"] = part.upperBound }
        guard let data = await post("api/export", body) else { return nil }
        return try? JSONDecoder().decode(ExportJob.self, from: data)
    }

    func exportStatus(_ job: String) async -> ExportJob? {
        guard let data = await get("api/export?job=" + escaped(job)) else { return nil }
        return try? JSONDecoder().decode(ExportJob.self, from: data)
    }

    /// A Live Photo's video: the file here, or from the other Mac.
    func liveURL(photo id: String, file: String) -> URL {
        guard isRemote else { return URL(fileURLWithPath: file) }
        var allowed = CharacterSet.urlPathAllowed
        allowed.remove(charactersIn: "/")
        let p = id.addingPercentEncoding(withAllowedCharacters: allowed) ?? id
        return Net.media(URL(string: "/live/\(p)", relativeTo: base)!.absoluteURL)
    }

    /// A photo as a JPEG at most `max` px (/api/photo/full), for another Mac's library.
    func photoURL(_ id: String, max: Int) -> URL {
        URL(string: "/api/photo/full?id=\(escaped(id))&max=\(max)", relativeTo: base)!.absoluteURL
    }

    /// Another Mac's library: a finished download (/export/<job>) or photo (/original/…,
    /// /api/photo/full…) fetched from it into `dest`.
    func fetch(_ path: String, to dest: URL) async throws {
        let url = URL(string: path, relativeTo: base)!.absoluteURL
        var req = URLRequest(url: url)
        req.timeoutInterval = 600
        let (tmp, resp) = try await Net.session.download(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            try? FileManager.default.removeItem(at: tmp)
            throw URLError(.badServerResponse)
        }
        try FileManager.default.moveItem(at: tmp, to: dest)
    }

    // MARK: Transcripts (clip page)

    func transcript(_ id: String) async -> TranscriptInfo? {
        guard let data = await get("api/transcript?id=" + escaped(id)) else { return nil }
        return try? JSONDecoder().decode(TranscriptInfo.self, from: data)
    }

    func transcriptStatus(_ id: String) async -> TranscriptJob? {
        guard let data = await get("api/transcript/status?id=" + escaped(id)) else { return nil }
        return try? JSONDecoder().decode(TranscriptJob.self, from: data)
    }

    /// Which language is spoken (runs in the engine; poll transcriptStatus).
    func detectLanguage(_ id: String) async -> TranscriptJob? {
        guard let data = await post("api/transcript/detect", ["id": id]) else { return nil }
        return try? JSONDecoder().decode(TranscriptJob.self, from: data)
    }

    /// Start transcribing in that language. `.corrected` when the saved one has hand corrections
    /// and `replace` wasn't given.
    enum StartResult { case started(TranscriptJob), corrected, failed }
    func startTranscript(_ id: String, language: String, replace: Bool = false, speakers: Bool = true) async -> StartResult {
        let (data, code) = await postWithStatus("api/transcript/start", ["id": id, "language": language, "replace": replace,
                                                                        "speakers": speakers])
        if code == 409 { return .corrected }
        guard code == 200, let data, let job = try? JSONDecoder().decode(TranscriptJob.self, from: data) else { return .failed }
        return .started(job)
    }

    /// Correct one line's text (its times stay). Nil if it couldn't be saved.
    func editTranscript(_ id: String, line: Int, text: String) async -> TranscriptInfo? {
        guard let data = await post("api/transcript/edit", ["id": id, "index": line, "text": text]) else { return nil }
        return try? JSONDecoder().decode(TranscriptInfo.self, from: data)
    }

    /// Who a voice is ("" forgets the name).
    func nameSpeaker(_ id: String, speaker: String, name: String) async -> TranscriptInfo? {
        guard let data = await post("api/transcript/speaker", ["id": id, "speaker": speaker, "name": name]) else { return nil }
        return try? JSONDecoder().decode(TranscriptInfo.self, from: data)
    }

    /// Names of the people the user named (People), for naming voices.
    func personNames() async -> [String] {
        struct R: Decodable { let people: [Person] }
        guard let data = await get("api/people"), let r = try? JSONDecoder().decode(R.self, from: data) else { return [] }
        return r.people.compactMap(\.name).sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    /// Claude summarizes the transcript (Haiku, the Ask Claude key).
    enum SummaryResult { case done(TranscriptInfo), noKey, failed(String) }
    func summarize(_ id: String) async -> SummaryResult {
        var req = URLRequest(url: base.appendingPathComponent("api/transcript/summarize"))
        req.httpMethod = "POST"
        req.timeoutInterval = 90
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["id": id])
        guard let (data, resp) = try? await Net.session.data(for: req) else { return .failed("The engine didn't answer.") }
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if code == 200, let info = try? JSONDecoder().decode(TranscriptInfo.self, from: data) { return .done(info) }
        let err = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
        return err == "no_key" ? .noKey : .failed(err ?? "Couldn't summarize.")
    }

    private func escaped(_ id: String) -> String {
        id.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed.subtracting(CharacterSet(charactersIn: "&=+:"))) ?? id
    }

    private func postWithStatus(_ path: String, _ body: [String: Any]) async -> (Data?, Int) {
        var req = URLRequest(url: base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, resp) = try? await Net.session.data(for: req) else { return (nil, 0) }
        return (data, (resp as? HTTPURLResponse)?.statusCode ?? 0)
    }

    /// Right-click → "Not accurate": ask the engine what would change, then show the dialog.
    func askReject(_ h: Hit) async {
        guard !lastVisual.isEmpty,
              let data = await post("api/clip/reject", ["id": h.id, "q": lastVisual, "dry": true]),
              var p = try? JSONDecoder().decode(RejectPreview.self, from: data) else { return }
        p.hitID = h.id
        pendingReject = p
    }

    func reject(_ p: RejectPreview) async {
        guard await post("api/clip/reject", ["id": p.hitID, "q": p.search, "dry": false]) != nil else { return }
        hits.removeAll { $0.id == p.hitID }
        maybe.removeAll { $0.id == p.hitID }
        search(lastQuery)
    }

    /// videofinder://open?path=<file>&t=<seconds>: show that clip's page, playing from that moment.
    /// videofinder:// links.
    ///  open?path=<file>&t=<s>   → that clip's page, playing from that moment
    ///  show?file=<json>         → a list of clips at their moments (from Claude), as the grid:
    ///                              {"title": "...", "items": [{"path": "...", "t": 12.5}, ...]}
    func open(_ url: URL) async {
        guard url.scheme == "videofinder",
              let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems else { return }
        while !ready { try? await Task.sleep(for: .milliseconds(300)) }  // app just launched by the link
        NSApp.activate()
        if url.host == "timeline" || url.host == "moment", let id = items.first(where: { $0.name == "id" })?.value {
            await openTimeline(for: id, at: items.first(where: { $0.name == "t" })?.value.flatMap(Double.init))
            return
        }
        if url.host == "show", let file = items.first(where: { $0.name == "file" })?.value {
            struct List: Decodable { let title: String?; let items: [Item] }
            struct Item: Decodable { let path: String; let t: Double? }
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let list = try? JSONDecoder().decode(List.self, from: data) else { return }
            var found: [Hit] = []
            for item in list.items {
                if let h = await hitFor(path: item.path, t: item.t ?? 0) { found.append(h) }
            }
            await Thumbs.preload(found)
            withAnimation(.easeInOut(duration: 0.38)) { selected = nil }
            searchTask?.cancel()
            hits = found
            maybe = []
            collection = list.title ?? "From Claude"
            resultsVersion += 1
            return
        }
        guard let path = items.first(where: { $0.name == "path" })?.value else { return }
        let t = items.first(where: { $0.name == "t" })?.value.flatMap(Double.init) ?? 0
        guard let h = await hitFor(path: path, t: t) else { NSLog("Video Finder: no indexed clip at \(path)"); return }
        openAt = t > 0 ? t : nil
        withAnimation(.easeInOut(duration: 0.38)) { selected = h }
    }

    /// A list of clips as the results grid (Similar → See all), with a title and Back to the search.
    func showList(_ title: String, _ list: [Hit]) {
        withAnimation(.easeInOut(duration: 0.38)) { selected = nil }
        searchTask?.cancel()
        hits = list.map { var x = $0; x.isMatch = true; return x }
        maybe = []
        collection = title
        resultsVersion += 1
    }

    private var filters: [String: CIFilter] = [:]

    /// Settings → LUTs changed a choice: load LUT files again when next needed.
    func forgetLUTs() { filters = [:] }

    /// The colour filter for a hit's LUT, loaded once per file.
    func filter(_ lut: String?) -> CIFilter? {
        guard let lut else { return nil }
        if let f = filters[lut] { return f }
        let f = LUT.load(root.appendingPathComponent("luts").appendingPathComponent(lut))
        filters[lut] = f
        return f
    }

    /// Re-read the open timeline (after a sync), keeping the playhead where it was.
    func reloadTimeline(keeping shared: Double) async {
        guard let id = timeline?.clips.first?.id else { return }
        var comps = URLComponents(url: base.appendingPathComponent("api/timeline"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        guard let (data, _) = try? await Net.session.data(from: comps.url!),
              let t = try? JSONDecoder().decode(ShootTimeline.self, from: data) else { return }
        timelineStart = shared
        timeline = t
        timelineVersion += 1
    }

    /// Sync a camera of the open shoot by itself (track), or from two clips lined up by hand.
    func startSync(clip id: String, track: String) async -> SyncJob? {
        await postSync(["id": id, "track": track])
    }

    func syncPair(a: String, ta: Double, b: String, tb: Double) async -> SyncJob? {
        await postSync(["a": a, "ta": ta, "b": b, "tb": tb])
    }

    func syncStatus(clip id: String) async -> SyncJob? {
        var comps = URLComponents(url: base.appendingPathComponent("api/sync_status"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        guard let (data, _) = try? await Net.session.data(from: comps.url!) else { return nil }
        return try? JSONDecoder().decode(SyncJob.self, from: data)
    }

    private func postSync(_ body: [String: Any]) async -> SyncJob? {
        guard let data = await post("api/sync", body) else { return nil }
        return try? JSONDecoder().decode(SyncJob.self, from: data)
    }

    /// The shoot of this clip as a multicam, opened at `at` seconds into the clip.
    func openTimeline(for id: String, at: Double? = nil) async {
        var comps = URLComponents(url: base.appendingPathComponent("api/timeline"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        guard let (data, _) = try? await Net.session.data(from: comps.url!),
              let t = try? JSONDecoder().decode(ShootTimeline.self, from: data) else { return }
        timelineStart = t.clips.first { $0.id == id }.map { $0.start + (at ?? 0) }
        withAnimation(.easeInOut(duration: 0.38)) {
            selected = nil
            timeline = t
        }
    }

    /// The indexed clip at this path, as a hit starting at t (thumbnail = nearest indexed frame).
    func hitFor(path: String, t: Double) async -> Hit? {
        var comps = URLComponents(url: base.appendingPathComponent("api/clip_by_path"), resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "path", value: path)]
        guard let (data, resp) = try? await Net.session.data(from: comps.url!),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let c = try? JSONDecoder().decode(Clip.self, from: data) else { return nil }
        let near = c.frames.min { abs($0.t - t) < abs($1.t - t) }
        return Hit(id: c.id, path: c.path, lut: c.lut ?? (c.log == true ? LUT.sony : nil),
                   thumbnail: URL(string: near?.thumb ?? "", relativeTo: base)?.absoluteURL ?? base,
                   time: t, date: c.date.flatMap(parseDate), isMatch: true, preview: c.preview, light: c.light, lens360: c.lens360, aspect: c.aspect)
    }

    /// Open Folder: every clip of this clip's shoot in the grid, in the order they were filmed,
    /// scrolled to this one.
    func openFolder(of h: Hit) async {
        struct Entry: Decodable {
            let clip: Clip
            init(from d: Decoder) throws { clip = try Clip(from: d) }
        }
        struct Folder: Decodable { let folder: String?; let clips: [Entry] }
        guard let data = await get("api/folder?id=" + (h.id.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed.subtracting(CharacterSet(charactersIn: "&=+:"))) ?? h.id)),
              let f = try? JSONDecoder().decode(Folder.self, from: data) else { return }
        let found = f.clips.compactMap { hit($0.clip) }.map { var x = $0; x.isMatch = true; return x }
        await Thumbs.preload(found, first: 60)
        withAnimation(.easeInOut(duration: 0.38)) { selected = nil }
        searchTask?.cancel()
        hits = found
        maybe = []
        focus = h.id
        collection = f.folder ?? "This folder"
        resultsVersion += 1
    }

    /// GET an engine endpoint (settings page: library status, reload). Nil if it didn't answer.
    func get(_ path: String) async -> Data? {
        // A query ("api/people?hidden=1") must not be escaped into the path.
        let url = path.contains("?") ? URL(string: path, relativeTo: base)!.absoluteURL : base.appendingPathComponent(path)
        var req = URLRequest(url: url)
        req.timeoutInterval = 600  // a reload re-reads every folder index
        guard let (data, resp) = try? await Net.session.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return data
    }

    /// "Copy to": put the copies in a bin of the project open in DaVinci Resolve ("A/B" nests bins).
    /// Nil when it worked, else why not (Resolve closed, external scripting off…).
    func addToResolve(_ paths: [URL], bin: String) async -> String? {
        let (data, code) = await postWithStatus("api/resolve/add", ["paths": paths.map(\.path), "bin": bin])
        if code == 200 { return nil }
        let err = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["error"] as? String
        return err ?? "The engine didn't answer"
    }

    func post(_ path: String, _ body: [String: Any]) async -> Data? {
        var req = URLRequest(url: base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, resp) = try? await Net.session.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return data
    }

    /// "That's not Milo" on a clip or photo page: out of that cat's clips and photos for good, on
    /// every Mac (vf/petlib.not_this). False if the engine didn't take it.
    func notThisPet(_ p: ClipPerson, item id: String) async -> Bool {
        await post("api/pets/not", ["name": p.id, "id": id]) != nil
    }

    /// One month of the Photos timeline (vf/media.py), nil if the engine didn't answer.
    func media(month: String, kind: String) async -> [MediaItem]? {
        guard let data = await get("api/media?month=\(month)&kind=\(kind)"),
              let r = try? JSONDecoder().decode(MediaResponse.self, from: data) else { return nil }
        return r.items.compactMap(mediaItem)
    }

    /// The photos and videos in a zone of the Map page (vf/mapview.py): newest first, with the
    /// "maybe" ones' reason ("2 days from IMG_1209.jpg") by item id.
    func mapItems(_ query: String) async -> (items: [MediaItem], maybe: [String: String], total: Int)? {
        struct Extra: Decodable { let sure: Bool?; let gapDays: Double?; let from: String? }
        struct R: Decodable { let items: [MediaJSON]; let total: Int }
        struct E: Decodable { let items: [Extra] }
        guard let data = await get("api/map/items?" + query),
              let r = try? JSONDecoder().decode(R.self, from: data),
              let e = try? JSONDecoder().decode(E.self, from: data) else { return nil }
        var items: [MediaItem] = [], maybe: [String: String] = [:]
        for (m, x) in zip(r.items, e.items) {
            guard let item = mediaItem(m) else { continue }
            items.append(item)
            if x.sure == false {
                let g = x.gapDays ?? 0
                let gap = g < 1 ? "same day" : g < 1.5 ? "1 day apart" : "\(Int(g.rounded())) days apart"
                maybe[item.id] = "Maybe here: no GPS, placed from \(x.from ?? "footage with GPS") (\(gap))"
            }
        }
        return (items, maybe, r.total)
    }

    private func mediaItem(_ m: MediaJSON) -> MediaItem? {
        if m.kind == "video", let c = m.clip, let h = hit(c) {
            return MediaItem(id: c.id, kind: .video, name: m.name ?? h.url.lastPathComponent, path: c.path,
                             date: h.date, thumbnail: h.thumbnail, hit: h, duration: m.duration, camera: m.camera)
        }
        guard let id = m.id, let path = m.path, let thumb = m.thumb else { return nil }
        return MediaItem(id: id, kind: .photo, name: m.name ?? "", path: path,
                         date: m.date.flatMap(Self.photoDate),
                         thumbnail: URL(string: thumb, relativeTo: base)!.absoluteURL, live: m.live, camera: m.camera,
                         aspect: m.aspect)
    }

    /// The photo or clip a guessed place comes from: a clip opens its page; a photo opens in the
    /// viewer it was asked from (`photo`), else over the search or the Photos grid.
    func open(_ src: GPSPlace.Source, photo: ((MediaItem) -> Void)? = nil) async {
        if src.kind == "video" {
            guard let path = src.path, let h = await hitFor(path: path, t: 0) else { return }
            withAnimation(.easeInOut(duration: 0.38)) { selected = h }
            return
        }
        guard let id = src.id, let path = src.path, let thumb = src.thumb,
              let url = URL(string: thumb, relativeTo: base)?.absoluteURL else { return }
        let item = MediaItem(id: id, kind: .photo, name: src.name ?? "", path: path,
                             date: src.date.flatMap(Self.photoDate), thumbnail: url, live: src.live, aspect: src.aspect)
        if let photo { photo(item); return }
        withAnimation(.easeInOut(duration: 0.38)) { selected = nil }
        if showPhotos { photoRequest = item } else { viewingPhoto = item }
    }

    /// Everything a photo's page shows (vf/server.photo_details); nil if the engine doesn't know it.
    /// "Not here": a guessed place is wrong for this clip or photo, its folder, or its camera that day.
    func placeSet(_ id: String, _ c: CLLocationCoordinate2D?) async -> Bool {
        await post("api/places/set", ["id": id, "lat": c.map { $0.latitude } as Any? ?? NSNull(),
                                      "lon": c.map { $0.longitude } as Any? ?? NSNull()]) != nil
    }

    func placeNo(_ id: String, scope: String) async -> Bool {
        await post("api/places/no", ["id": id, "scope": scope]) != nil
    }

    func photoDetails(_ id: String) async -> PhotoDetails? {
        var comps = URLComponents(string: "api/photo")!
        comps.queryItems = [URLQueryItem(name: "id", value: id)]
        guard let data = await get(comps.string!) else { return nil }
        return decodePhotoDetails(data)
    }

    /// Saves your keywords / favorite / hidden words for a photo beside it. Nil if it couldn't be saved.
    func savePhoto(_ id: String, tags: [String]? = nil, favorite: Bool? = nil, nots: [String]? = nil) async -> PhotoDetails? {
        var body: [String: Any] = ["id": id]
        if let tags { body["tags"] = tags }
        if let favorite { body["favorite"] = favorite }
        if let nots { body["not"] = nots }
        guard let data = await post("api/photo/user", body) else { return nil }
        return decodePhotoDetails(data)
    }

    private func decodePhotoDetails(_ data: Data) -> PhotoDetails? {
        struct R: Decodable {
            let place: String?; let shot: String?; let keywords: [String]?; let actions: [String]?
            let people: [ClipPerson]?; let similar: [MediaJSON]?; let folderItems: [MediaJSON]?
            let folderTotal: Int?; let described: Bool?; let looked: Bool?
            let tags: [String]?; let favorite: Bool?; let nots: [String]?
            let faceBoxes: [FaceBox]?
            let gps: GPSPlace?
        }
        guard let r = try? JSONDecoder().decode(R.self, from: data) else { return nil }
        return PhotoDetails(place: r.place ?? "", shot: r.shot ?? "", keywords: r.keywords ?? [], actions: r.actions ?? [],
                            people: r.people ?? [], similar: (r.similar ?? []).compactMap(mediaItem),
                            folder: (r.folderItems ?? []).compactMap(mediaItem), folderTotal: r.folderTotal ?? 0,
                            described: r.described ?? false, looked: r.looked ?? false,
                            tags: r.tags ?? [], favorite: r.favorite ?? false, nots: r.nots ?? [],
                            faceBoxes: r.faceBoxes ?? [], gps: r.gps)
    }

    // MARK: Hidden (vf/hidden.py)

    func loadHiddenRules() async {
        struct R: Decodable { let rules: [HideRule] }
        guard let data = await get("api/hidden"), let r = try? JSONDecoder().decode(R.self, from: data) else { return }
        hiddenRules = r.rules
    }

    /// Everything a rule would hide, newest first (the confirm sheet's grid).
    func hidePreview(camera: String, from: String, to: String) async -> [MediaItem]? {
        var comps = URLComponents(string: "api/hidden/preview")!
        comps.queryItems = [URLQueryItem(name: "camera", value: camera), URLQueryItem(name: "from", value: from),
                            URLQueryItem(name: "to", value: to)]
        guard let data = await get(comps.string!),
              let r = try? JSONDecoder().decode(MediaResponse.self, from: data) else { return nil }
        return r.items.compactMap(mediaItem)
    }

    func addHideRule(camera: String, from: String, to: String) async -> Bool {
        let (_, status) = await postWithStatus("api/hidden/add", ["camera": camera, "from": from, "to": to])
        await loadHiddenRules()
        hiddenVersion += 1
        if !lastQuery.isEmpty { search(lastQuery) }
        return status == 200
    }

    /// Right-click on a video → Hide: its camera and day from its details, then the confirm sheet.
    func askHide(clip id: String, range: Bool = false) async {
        guard let d = await details(id), !d.camera.isEmpty, let date = d.date else {
            hideProblem = "This clip doesn't say which camera filmed it, or when."
            return
        }
        let day = MediaItem.dayFormat.string(from: date)
        hideRequest = HideRequest(camera: d.camera, from: day, to: day, range: range)
    }

    func removeHideRule(_ id: String) async {
        _ = await postWithStatus("api/hidden/remove", ["id": id])
        await loadHiddenRules()
        hiddenVersion += 1
        if !lastQuery.isEmpty { search(lastQuery) }
    }

    /// Photo dates are the camera's clock with no zone ("2025-06-02T12:35:14"): this Mac's.
    private static func photoDate(_ s: String) -> Date? {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return f.date(from: String(s.prefix(19)))
    }

    private struct MediaResponse: Decodable { let items: [MediaJSON] }
    /// A photo, or a video in the search-result shape (decoded both ways; one fits).
    private struct MediaJSON: Decodable {
        let kind: String
        let id: String?, name: String?, path: String?, date: String?, thumb: String?, live: String?
        let duration: Double?
        let camera: String?
        let aspect: Double?
        let clip: Clip?
        private enum K: String, CodingKey { case kind, id, name, path, date, thumb, live, duration, camera, aspect }
        init(from d: Decoder) throws {
            let c = try d.container(keyedBy: K.self)
            kind = try c.decode(String.self, forKey: .kind)
            id = try? c.decode(String.self, forKey: .id)
            name = try? c.decode(String.self, forKey: .name)
            path = try? c.decode(String.self, forKey: .path)
            date = try? c.decode(String.self, forKey: .date)
            thumb = try? c.decode(String.self, forKey: .thumb)
            aspect = try? c.decode(Double.self, forKey: .aspect)
            live = try? c.decode(String.self, forKey: .live)
            duration = try? c.decode(Double.self, forKey: .duration)
            camera = try? c.decode(String.self, forKey: .camera)
            clip = kind == "video" ? try? Clip(from: d) : nil
        }
    }

    private func decodeDetails(_ data: Data) -> ClipDetails? {
        guard let d = try? JSONDecoder().decode(DetailsResponse.self, from: data) else { return nil }
        var out = ClipDetails(name: d.name, duration: d.duration ?? 0, camera: d.camera ?? "", lens: d.lens ?? "",
                              keywords: d.keywords, sounds: d.sounds, tags: d.tags, favorite: d.favorite,
                              nots: d.not ?? [])
        out.description = d.description ?? ""
        out.actions = d.actions ?? []
        out.folder = d.folder ?? ""
        out.shoot = d.shoot ?? out.folder
        out.synced = d.synced ?? false
        if let s = d.date {
            out.date = parseDate(s)
        }
        if let similar = d.similar { out.similar = similar.compactMap(hit) }
        out.people = d.people ?? []
        out.place = d.place ?? ""
        out.gps = d.gps
        return out
    }

    private func hit(_ c: Clip) -> Hit? {
        guard let f = c.frames.first else { return nil }
        return Hit(id: c.id, path: c.path, lut: c.lut ?? (c.log == true ? LUT.sony : nil),
                   thumbnail: URL(string: f.thumb, relativeTo: base)!.absoluteURL, time: f.t,
                   date: c.date.flatMap(parseDate),
                   isMatch: c.group == "match", preview: c.preview, light: c.light, lens360: c.lens360, aspect: c.aspect,
                   said: c.said ?? f.said, isSaid: c.group == "said")
    }

    private struct Clip: Decodable {
        let id: String; let path: String; let log: Bool?; let lut: String?; let preview: String?; let light: String?; let lens360: Lens360?; let date: String?; let group: String?; let frames: [Frame]; let aspect: Double?
        let said: String?
    }
    private struct Frame: Decodable { let thumb: String; let t: Double; let said: String? }
    private struct SearchResponse: Decodable {
        let visual: String?
        let results: [Clip]
        let maybe: [Clip]?
        let photos: [MediaJSON]?
        let photosTotal: Int?
        let only: String?
    }
    private struct DetailsResponse: Decodable {
        let gps: GPSPlace?
        let name: String
        let date: String?
        let duration: Double?
        let camera: String?
        let lens: String?
        let description: String?
        let keywords: [String]
        let actions: [String]?
        let sounds: [String]
        let tags: [String]
        let favorite: Bool
        let folder: String?
        let shoot: String?
        let `not`: [String]?
        let similar: [Clip]?
        let synced: Bool?
        let people: [ClipPerson]?
        let place: String?
    }
}
