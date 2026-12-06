#if DEBUG
import Foundation

/// Simulator testing without tapping: launch arguments (they land in UserDefaults).
///   -VFPair "videofinder-phone://pair?…"  pairs (as scanning the Mac's code would)
///   -VFQuery "cycling at sunset"   types a search
///   -VFClip <clip id>              opens that clip
///   -VFTime 600                    ...at that second
///   -VFSeek 300                    then jumps that far ahead (timed in the log)
///   -VFDownload 720|1080|2160|full opens its download sheet and starts that download
///   -VFLUT NO                      with the LUT off
///   -VFQuality auto|1080|original  the player's quality (remembered, as the menu does)
///   -VFCamera "Sony ZV-E1,DJI Osmo Nano"  -VFWhen thisMonth|thisYear|lastYear  -VFFav YES
///   -VFFolder <shoot name>  -VFYear 2025  -VFLength short|long   filter chips
///   -VFSheet dates|cameras|folders  opens that filter sheet
///   -VFBack 5                      after 5 s, does what the back chevron / edge swipe does
///   -VFPeople YES                  opens the People page once connected
///   -VFFaces <person id>           ...and that person's faces ("Not this person")
///   -VFPerson <person id>          searches that person's clips, as a tap on People does
///   -VFBackupDays 7               from now on, back up only the last 7 days (kept; 0 = everything)
///   -VFBackup YES|freeup          opens the Backup page and starts a backup (or opens Free Up Space)
///   -VFFolderTap 3                 on the clip page, taps the 3rd tile of "From this folder" (after 4 s)
@MainActor enum DebugLaunch {
    static let d = UserDefaults.standard
    static var pair: URL? { d.string(forKey: "VFPair").flatMap(URL.init(string:)) }
    static var query: String? { d.string(forKey: "VFQuery") }
    static var clip: String? { d.string(forKey: "VFClip") }
    static var showDownload: Bool { d.string(forKey: "VFDownload") != nil }  // "sheet": just open it
    static var download: DownloadQuality? { d.string(forKey: "VFDownload").flatMap(DownloadQuality.init) }
    static var lut: Bool { d.object(forKey: "VFLUT") == nil ? true : d.bool(forKey: "VFLUT") }
    static var sheet: String? { d.string(forKey: "VFSheet") }
    static var folderTap: Int? { d.object(forKey: "VFFolderTap") == nil ? nil : d.integer(forKey: "VFFolderTap") }
    static var people: Bool { d.bool(forKey: "VFPeople") || faces != nil }
    static var faces: String? { d.string(forKey: "VFFaces") }
    static var person: String? { d.string(forKey: "VFPerson") }
    static var backup: String? { d.string(forKey: "VFBackup") }
    static var seek: Double? { d.string(forKey: "VFSeek").flatMap(Double.init) }
    static var quality: PlayQuality? { d.string(forKey: "VFQuality").flatMap(PlayQuality.init) }
    private static var done = false
    private static var filtersDone = false

    static func applyFilters(_ search: SearchModel) {
        guard !filtersDone else { return }
        filtersDone = true
        var f = SearchFilters()
        if let c = d.string(forKey: "VFCamera") { f.cameras = Set(c.split(separator: ",").map(String.init)) }
        switch d.string(forKey: "VFWhen") {
        case "thisMonth": f.when = .thisMonth
        case "thisYear": f.when = .thisYear
        case "lastYear": f.when = .lastYear
        default: break
        }
        f.favorites = d.bool(forKey: "VFFav")
        f.folder = d.string(forKey: "VFFolder")
        f.year = d.string(forKey: "VFYear").flatMap(Int.init)
        f.length = d.string(forKey: "VFLength").flatMap(SearchFilters.Length.init)
        if !f.isEmpty { search.filters = f }
        if let after = d.string(forKey: "VFBack").flatMap(Double.init) {
            Task {
                try? await Task.sleep(for: .seconds(after))
                search.clearAll()
            }
        }
    }

    static func run(_ app: AppModel) async {
        guard !done, query != nil || clip != nil || person != nil else { return }
        done = true
        while app.status != .ready { try? await Task.sleep(for: .milliseconds(300)) }
        if let id = person {
            while !app.search.peopleLoaded { try? await Task.sleep(for: .milliseconds(300)) }
            if let p = app.search.people.first(where: { $0.id == id }) { app.search.show(p) }
        }
        if let q = query { app.search.query = q }
        if let id = clip, let (data, _) = try? await app.get("api/clip", query: [URLQueryItem(name: "id", value: id)]),
           var hit = (try? JSONDecoder().decode(ClipJSON.self, from: data))?.hit {
            if let t = d.string(forKey: "VFTime").flatMap(Double.init) { hit.time = t }
            app.path = [hit]
        }
    }
}
#endif
