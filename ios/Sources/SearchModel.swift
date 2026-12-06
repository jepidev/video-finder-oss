import Foundation
import Observation
import UIKit

/// One search hit: a clip and the moment that matched best. Decoded like the Mac app's
/// Engine.hit(_:): the first frame is the moment.
struct Hit: Identifiable, Hashable {
    let id: String
    let name: String
    let thumb: String   // "/thumb/<folder>/<clip>/<frame>", percent-encoded by the engine
    var time: Double    // where to start playing: the matched moment
    let date: Date?
    let duration: Double?
    let camera: String?
    var isMatch = false
    var why: String?    // Ask Claude: why this clip answers the question
    var path: String?   // the original on the Mac (its extension says if the phone can stream it)
    var aspect: Double? // width / height as it shows, for the justified grid

    /// Insta360 360° recordings play their own small preview, not a stream.
    var is360: Bool { path?.lowercased().hasSuffix(".insv") == true }
}

struct ClipJSON: Decodable {
    struct Frame: Decodable { let thumb: String; let t: Double }
    let id: String
    let name: String?
    let path: String?
    let date: String?
    let duration: Double?
    let camera: String?
    let group: String?
    let why: String?
    let frames: [Frame]
    let aspect: Double?

    var hit: Hit? {
        guard let f = frames.first else { return nil }
        let fallback = path.map { ($0 as NSString).lastPathComponent } ?? id
        return Hit(id: id, name: name ?? fallback, thumb: f.thumb, time: f.t, date: date.flatMap(parseDate),
                   duration: duration, camera: camera, isMatch: group == "match", why: why, path: path, aspect: aspect)
    }
}

/// /api/folder: the clip's shoot, in recording order.
struct FolderResponse: Decodable {
    struct Clip: Decodable {
        let current: Bool?
        let clip: ClipJSON
        init(from decoder: Decoder) throws {
            clip = try ClipJSON(from: decoder)
            current = try decoder.container(keyedBy: Key.self).decodeIfPresent(Bool.self, forKey: .current)
        }
        enum Key: String, CodingKey { case current }
    }
    let folder: String?
    let clips: [Clip]
}

/// /api/facets: what the filter chips offer.
struct Facets: Decodable {
    struct Camera: Decodable, Hashable { let name: String; let count: Int }
    struct Year: Decodable, Hashable { let year: Int; let count: Int }
    struct Folder: Decodable, Hashable { let name: String; let count: Int; let date: String?; let year: Int? }
    let cameras: [Camera]
    let years: [Year]
    let folders: [Folder]
}

/// The filter chips under the search field. Sent to the engine as their own parameters, so they
/// hold with or without typed words.
struct SearchFilters: Equatable {
    enum When: Hashable {
        case thisMonth, thisYear, lastYear
        case custom(Date, Date)
    }
    enum Length: String, CaseIterable { case short, long }

    var when: When?
    var person: PersonRef?   // the People page's tap: that person's clips
    var cameras: Set<String> = []
    var favorites = false
    var folder: String?
    var year: Int?
    var length: Length?

    var isEmpty: Bool { self == SearchFilters() }

    /// The days a date choice covers, in this phone's calendar.
    static func range(_ w: When, today: Date = .now, calendar: Calendar = .current) -> (Date, Date) {
        let cal = calendar
        switch w {
        case .thisMonth:
            return (cal.dateInterval(of: .month, for: today)!.start, today)
        case .thisYear:
            return (cal.dateInterval(of: .year, for: today)!.start, today)
        case .lastYear:
            let last = cal.date(byAdding: .year, value: -1, to: today)!
            let y = cal.dateInterval(of: .year, for: last)!
            return (y.start, cal.date(byAdding: .day, value: -1, to: y.end)!)
        case .custom(let a, let b):
            return (min(a, b), max(a, b))
        }
    }

    func queryItems(today: Date = .now) -> [URLQueryItem] {
        var out: [URLQueryItem] = []
        if let when {
            let (a, b) = Self.range(when, today: today)
            let f = DateFormatter()
            f.calendar = Calendar(identifier: .gregorian)
            f.locale = Locale(identifier: "en_US_POSIX")
            f.dateFormat = "yyyy-MM-dd"
            out += [URLQueryItem(name: "from", value: f.string(from: a)), URLQueryItem(name: "to", value: f.string(from: b))]
        }
        out += cameras.sorted().map { URLQueryItem(name: "camera", value: $0) }
        if favorites { out.append(URLQueryItem(name: "fav", value: "1")) }
        if let folder { out.append(URLQueryItem(name: "folder", value: folder)) }
        if let year { out.append(URLQueryItem(name: "year", value: String(year))) }
        if let length { out.append(URLQueryItem(name: "len", value: length.rawValue)) }
        return out
    }
}

/// Ask Claude (/api/ask): an answer, clips with a reason each, what it cost.
struct AskResponse: Decodable {
    struct Usage: Decodable { let cost_usd: Double? }
    let answer: String?
    let results: [ClipJSON]
    let usage: Usage?
    let model: String?
    let seconds: Double?
}

struct SearchResponse: Decodable {
    let visual: String?
    let results: [ClipJSON]
    let maybe: [ClipJSON]?
    let photos: [MediaItem]?   // photos that match, best first (older engines: none)
    let photosTotal: Int?
    let only: String?          // "photos of …" / "videos of …": "photo" or "video"
}

/// What the clip page shows (/api/clip).
struct ClipDetails: Decodable {
    let name: String?
    let date: String?
    let duration: Double?
    let camera: String?
    let lens: String?
    let description: String?
    let keywords: [String]?
    let actions: [String]?
    let sounds: [String]?
    let tags: [String]?
    let people: [ClipPerson]?   // faces recognized in this clip
    let place: String?          // its folders after the year: "2025-06-04-park-day / camera-a"
    var gps: GPSPlace? = nil    // where it was shot, or a maybe (vf/places.py)
}

/// Someone seen in a clip (/api/clip "people").
struct ClipPerson: Decodable, Hashable, Identifiable {
    let id: String
    let name: String?
    let face: String
}

/// Sony "2025-06-04T10:12:00-04:00", ffprobe "2025-10-29T16:45:23.000000Z".
func parseDate(_ s: String) -> Date? {
    let plain = ISO8601DateFormatter()
    if let d = plain.date(from: s) { return d }
    let frac = ISO8601DateFormatter()
    frac.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return frac.date(from: s)
}

func formatDuration(_ t: Double?) -> String? {
    guard let t, t > 0 else { return nil }
    let s = Int(t.rounded())
    return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
                     : String(format: "%d:%02d", s / 60, s % 60)
}

/// "0.4¢", "12¢", "$1.20".
func formatCost(_ usd: Double) -> String {
    let cents = usd * 100
    if cents >= 100 { return String(format: "$%.2f", usd) }
    return cents < 10 ? String(format: "%.1f¢", cents) : String(format: "%.0f¢", cents)
}

func formatDate(_ d: Date?, long: Bool = false) -> String? {
    guard let d else { return nil }
    return long ? d.formatted(date: .long, time: .shortened) : d.formatted(date: .abbreviated, time: .omitted)
}

/// The search field and its results. Empty search = a random set, new each launch.
@MainActor @Observable
final class SearchModel {
    weak var app: AppModel?
    var query = "" { didSet { if query != oldValue { queryChanged() } } }
    /// Ask Claude: the question only goes out on Return, never while typing.
    var askMode = false { didSet { if askMode != oldValue { modeChanged() } } }
    private(set) var asking = false
    private(set) var answer: String?
    private(set) var askNote: String?    // "0.4¢ · 6 s"
    private(set) var askError: String?
    private var askTask: Task<Void, Never>?
    private(set) var hits: [Hit] = []
    private(set) var maybe: [Hit] = []
    /// Photos that match: the first 300, and how many matched in all.
    private(set) var photos: [MediaItem] = []
    private(set) var photosTotal = 0
    private(set) var onlyKind: String?
    /// Only photos in the results ("photos of …", or the Photos / Screenshots switch): all of them.
    var photosOnly: Bool { onlyKind == "photo" || onlyKind == "screenshot" }
    /// All / Photos / Videos / Screenshots, as on the Photos page; remembered.
    var kind = UserDefaults.standard.string(forKey: "searchKind") ?? "all" {
        didSet {
            guard kind != oldValue else { return }
            UserDefaults.standard.set(kind, forKey: "searchKind")
            search()
        }
    }
    private(set) var random: [Hit] = []
    /// Open Folder: a shoot's clips in filming order, instead of search results.
    private(set) var folderView: (title: String, hits: [Hit])?
    /// A clip the grid scrolls to once it shows (the one Open Folder came from).
    var focus: String?
    private(set) var searching = false
    private(set) var version = 0  // bumps with each new set of results, to replay the fade-in
    private let seed = UUID().uuidString
    private var task: Task<Void, Never>?
    /// The chips under the field; a change searches again at once.
    var filters = SearchFilters() { didSet { if filters != oldValue && !clearing { search() } } }
    private(set) var facets: Facets?
    private var clearing = false

    var typed: Bool { !query.trimmingCharacters(in: .whitespaces).isEmpty }
    /// Words or filters: the results show instead of the random set.
    var active: Bool { typed || (!askMode && !filters.isEmpty) || folderView != nil }

    /// Back (chevron or swipe from the left edge): no words, no filters, the random set again.
    func clearAll() {
        clearing = true
        filters = SearchFilters()
        clearing = false
        if query.isEmpty { search() } else { query = "" }
    }

    func loadFacets() {
        Task {
            guard let app, let (data, _) = try? await app.get("api/facets"),
                  let f = try? JSONDecoder().decode(Facets.self, from: data) else { return }
            facets = f
        }
    }

    func reset() {
        task?.cancel()
        askTask?.cancel()
        hits = []; maybe = []; random = []; searching = false
        clearPhotos()
        facets = nil
        people = []; peopleLoaded = false
        clearAsk()
    }

    private func clearPhotos() { photos = []; photosTotal = 0 }

    private func clearAsk() {
        askTask?.cancel()
        asking = false
        answer = nil; askNote = nil; askError = nil
    }

    private func queryChanged() {
        if askMode {
            // New input cancels the question in flight; the old answer goes with it.
            if asking || answer != nil || askError != nil {
                clearAsk()
                hits = []; maybe = []; clearPhotos()
                version += 1
            }
            if !typed { search() }
        } else {
            search()
        }
    }

    private func modeChanged() {
        clearAsk()
        task?.cancel()
        searching = false
        hits = []; maybe = []; clearPhotos()
        version += 1
        if !askMode { search() }
    }

    /// Sends the question to Claude on the Mac (5-30 s).
    func ask() {
        let q = query.trimmingCharacters(in: .whitespaces)
        guard askMode, !q.isEmpty, let app else { return }
        clearAsk()
        hits = []; maybe = []; clearPhotos()
        version += 1
        asking = true
        askTask = Task {
            defer { if !Task.isCancelled { asking = false } }
            let body = try? JSONSerialization.data(withJSONObject: ["q": q, "max": 12])
            let data: Data, code: Int
            do {
                (data, code) = try await app.post("api/ask", body: body ?? Data(), timeout: 120)
            } catch {
                if !Task.isCancelled && (error as? APIError) != .unauthorized {
                    askError = "Couldn't reach the Mac. Try again."
                }
                return
            }
            guard !Task.isCancelled else { return }
            let err = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            if code == 503 && err == "no_key" {
                askError = "Add your Claude API key in Video Finder's settings on the Mac."
                return
            }
            guard code == 200, let res = try? JSONDecoder().decode(AskResponse.self, from: data) else {
                askError = err.map { "Claude didn't answer: \($0)" } ?? "Claude didn't answer (error \(code))."
                return
            }
            let found = res.results.compactMap(\.hit)
            await Thumbs.preload(found, app: app, first: 6)
            guard !Task.isCancelled else { return }
            answer = res.answer?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
            askNote = [res.usage?.cost_usd.map(formatCost), res.seconds.map { "\(Int($0.rounded())) s" }]
                .compactMap { $0 }.joined(separator: " · ").nilIfEmpty
            hits = found.map { var h = $0; h.isMatch = true; return h }
            version += 1
        }
    }

    // MARK: People

    private(set) var people: [Person] = []
    private(set) var peopleLoaded = false
    private(set) var hiddenPeople = 0

    func loadPeople(hidden: Bool = false) async {
        guard let app, let (data, _) = try? await app.get("api/people", query: hidden ? [URLQueryItem(name: "hidden", value: "1")] : []),
              let r = try? JSONDecoder().decode(PeopleResponse.self, from: data) else { return }
        people = r.people
        hiddenPeople = r.hidden ?? 0
        peopleLoaded = true
    }

    /// Their clips, as the search: the person as a chip, any typed words and filters kept.
    func show(_ p: Person) {
        filters.person = PersonRef(p)
    }

    /// Named people whose name starts like the word being typed ("Al" -> Alexandra).
    var suggestions: [Person] {
        guard !askMode, let word = query.split(separator: " ").last.map(String.init), word.count >= 2,
              !query.hasSuffix(" ") else { return [] }
        let w = fold(word)
        return people.filter { p in
            guard let n = p.name, p.id != filters.person?.id else { return false }
            return fold(n).hasPrefix(w) || fold(n).split(separator: " ").contains { $0.hasPrefix(w) }
        }
        .prefix(3).map { $0 }
    }

    /// A suggestion tapped: the typed start of the name becomes the person chip.
    func pick(_ p: Person) {
        var words = query.split(separator: " ").map(String.init)
        if !words.isEmpty { words.removeLast() }
        clearing = true
        filters.person = PersonRef(p)
        clearing = false
        let rest = words.joined(separator: " ")
        if rest == query { search() } else { query = rest }
    }

    private func fold(_ s: String) -> String {
        s.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: nil).lowercased()
    }

    /// The Mac answered and is ready: fill the screen.
    func connected() {
        if random.isEmpty { loadRandom() }
        if facets == nil { loadFacets() }
        if !peopleLoaded { Task { await loadPeople() } }
        if active && hits.isEmpty { search() }
    }

    func loadRandom() {
        Task {
            guard let app, let (data, _) = try? await app.get("api/random", query: [
                URLQueryItem(name: "n", value: "24"), URLQueryItem(name: "seed", value: seed)]),
                  let res = try? JSONDecoder().decode(SearchResponse.self, from: data) else { return }
            let fresh = res.results.compactMap(\.hit)
            await Thumbs.preload(fresh, app: app, first: 8)
            random = fresh
            if !active { version += 1 }
        }
    }

    /// Debounced; typing on cancels the search in flight.
    /// Open Folder from a clip page: that shoot in the grid, on the clip it was opened from.
    func openFolder(_ f: FolderResponse, current id: String) {
        task?.cancel()
        folderView = (f.folder ?? "This folder", f.clips.compactMap(\.clip.hit))
        focus = id
        version += 1
    }

    func search() {
        folderView = nil  // a search (or Back) leaves the folder
        if askMode && typed { return }
        task?.cancel()
        // A person goes in the words: the engine reads names ("Alex at the beach") and person:<id>.
        let q = [filters.person?.term, query.trimmingCharacters(in: .whitespaces)]
            .compactMap { $0?.nilIfEmpty }.joined(separator: " ")
        guard active else {
            hits = []; maybe = []; searching = false
            clearPhotos()
            version += 1
            if random.isEmpty { loadRandom() }
            return
        }
        searching = true
        let items = [URLQueryItem(name: "q", value: q)] + filters.queryItems()
            + (kind == "all" ? [] : [URLQueryItem(name: "kind", value: kind)])
        task = Task {
            // Typing is debounced; a tapped filter goes out at once.
            if typed { try? await Task.sleep(for: .milliseconds(250)) }
            guard !Task.isCancelled, let app else { return }
            defer { if !Task.isCancelled { searching = false } }  // a newer search keeps the spinner
            guard let (data, _) = try? await app.get("api/search", query: items),
                  !Task.isCancelled,
                  let res = try? JSONDecoder().decode(SearchResponse.self, from: data) else { return }
            let newHits = res.results.compactMap(\.hit)
            let newMaybe = (res.maybe ?? []).compactMap(\.hit)
            // Show once the first rows have pictures; the rest fade in as they arrive.
            await Thumbs.preload(newHits + newMaybe, app: app, first: 6)
            guard !Task.isCancelled else { return }
            hits = newHits
            maybe = newMaybe
            photos = res.photos ?? []
            photosTotal = max(res.photosTotal ?? 0, photos.count)
            onlyKind = res.only
            version += 1
        }
    }
}

/// Thumbnails in memory, keyed by the engine's path (the same whichever address is in use).
@MainActor
enum Thumbs {
    static let cache = NSCache<NSString, UIImage>()
    private static var inFlight: [String: Task<UIImage?, Never>] = [:]

    static func cached(_ path: String) -> UIImage? { cache.object(forKey: path as NSString) }

    static func load(_ path: String, app: AppModel) async -> UIImage? {
        if let img = cached(path) { return img }
        if let t = inFlight[path] { return await t.value }
        let t = Task<UIImage?, Never> {
            guard let (data, _) = try? await app.get(path), let img = UIImage(data: data) else { return nil }
            // Decode off the main thread before it's shown, so scrolling stays smooth.
            let ready = await Task.detached { img.preparingForDisplay() ?? img }.value
            cache.setObject(ready, forKey: path as NSString)
            return ready
        }
        inFlight[path] = t
        let img = await t.value
        inFlight[path] = nil
        return img
    }

    static func preload(_ hits: [Hit], app: AppModel, first n: Int) async {
        await withTaskGroup(of: Void.self) { g in
            for h in hits.prefix(n) { g.addTask { _ = await load(h.thumb, app: app) } }
        }
    }
}
