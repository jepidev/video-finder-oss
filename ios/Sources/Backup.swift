import BackgroundTasks
import CryptoKit
import Foundation
import Observation
import Photos
import UIKit

/// One file of a Photos asset: the original photo or video, the Live Photo's video, a RAW's
/// JPEG, and the edited version of each (named as the iPhone names them over USB: IMG_E1234).
struct BackupFile: @unchecked Sendable {
    let assetID: String
    let kind: String
    let name: String
    let month: String     // "2025/06", local time, when it was taken
    let date: String      // ISO 8601
    let size: Int64       // -1 when Photos doesn't say
    let resource: PHAssetResource

    var key: String { assetID + "|" + kind }
    /// What the phone remembers as sent: with the size, so a photo edited again goes again.
    var doneKey: String { key + "|" + String(size) }
    var json: [String: Any] {
        ["id": assetID, "kind": kind, "name": name, "month": month, "size": size, "date": date]
    }

    /// The files of an asset worth keeping. Adjustment data and proxies stay on the phone.
    static func files(of asset: PHAsset) -> [BackupFile] {
        let res = PHAssetResource.assetResources(for: asset)
        let taken = asset.creationDate ?? asset.modificationDate ?? Date(timeIntervalSince1970: 0)
        let month = monthFormatter.string(from: taken)
        let date = ISO8601DateFormatter().string(from: taken)
        func name(of t: PHAssetResourceType) -> String? { res.first { $0.type == t }?.originalFilename }
        var out: [BackupFile] = [], seen = Set<String>()
        for r in res {
            let kind: String, file: String
            switch r.type {
            case .photo: kind = "photo"; file = r.originalFilename
            case .video: kind = "video"; file = r.originalFilename
            case .audio: kind = "audio"; file = r.originalFilename
            case .alternatePhoto: kind = "alternate"; file = r.originalFilename
            case .pairedVideo: kind = "paired"; file = r.originalFilename
            case .fullSizePhoto:
                // An edited video carries a still of its edit too: not a photo edit, left out.
                guard let photo = name(of: .photo) else { continue }
                kind = "edited"; file = editedName(photo, r.originalFilename)
            case .fullSizeVideo:
                kind = "editedVideo"; file = editedName(name(of: .video) ?? r.originalFilename, r.originalFilename)
            case .fullSizePairedVideo:
                kind = "editedPaired"; file = editedName(name(of: .pairedVideo) ?? r.originalFilename, r.originalFilename)
            default: continue
            }
            guard seen.insert(kind).inserted else { continue }
            let size = (r.value(forKey: "fileSize") as? NSNumber)?.int64Value ?? -1
            out.append(BackupFile(assetID: asset.localIdentifier, kind: kind, name: file, month: month,
                                  date: date, size: size > 0 ? size : -1, resource: r))
        }
        return out
    }

    /// IMG_1234.HEIC + FullSizeRender.heic -> IMG_E1234.HEIC; ScreenRecording_….mov -> ScreenRecording_…_E.mov.
    static func editedName(_ original: String, _ rendered: String) -> String {
        let stem = (original as NSString).deletingPathExtension
        let origExt = (original as NSString).pathExtension
        var ext = (rendered as NSString).pathExtension
        if ext.isEmpty { ext = origExt }
        if origExt == origExt.uppercased() { ext = ext.uppercased() }
        // Only the camera's own names (IMG_1234) get the E inside; others end in _E.
        var edited = stem + "_E"
        if let r = stem.range(of: #"^[A-Za-z]{3,4}_[0-9]{4}$"#, options: .regularExpression), r == stem.startIndex..<stem.endIndex,
           let u = stem.firstIndex(of: "_") {
            edited = String(stem[...u]) + "E" + String(stem[stem.index(after: u)...])
        }
        return ext.isEmpty ? edited : edited + "." + ext
    }

    static let monthFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = .current
        f.dateFormat = "yyyy/MM"
        return f
    }()

    /// Every asset, newest first: hidden ones and every photo of a burst too.
    static func allAssets(_ predicate: NSPredicate? = nil) -> PHFetchResult<PHAsset> {
        let o = PHFetchOptions()
        o.includeHiddenAssets = true
        o.includeAllBurstAssets = true
        o.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        o.predicate = predicate
        return PHAsset.fetchAssets(with: o)
    }
}

/// The Mac, reached on the home network only (never through Tailscale), for /api/backup/….
struct BackupClient: Sendable {
    let base: URL
    let token: String
    static let session: URLSession = {
        let c = URLSessionConfiguration.default
        c.timeoutIntervalForRequest = 600   // a claim hashes files on the NAS
        c.waitsForConnectivity = false
        return URLSession(configuration: c)
    }()

    struct Failed: LocalizedError {
        let status: Int, message: String, size: Int64?
        var errorDescription: String? { message }
    }

    func call(_ method: String, _ path: String, query: [URLQueryItem] = [], json: [String: Any]? = nil,
              data: Data? = nil) async throws -> [String: Any] {
        var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        if !query.isEmpty { c.queryItems = query }
        var req = URLRequest(url: c.url!)
        req.httpMethod = method
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let json {
            req.httpBody = try JSONSerialization.data(withJSONObject: json)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        } else if let data {
            req.httpBody = data
            req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        }
        let (body, resp) = try await Self.session.data(for: req)
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] ?? [:]
        guard status == 200 else {
            throw Failed(status: status, message: obj["error"] as? String ?? "The Mac answered \(status)",
                         size: (obj["size"] as? NSNumber)?.int64Value)
        }
        return obj
    }

    /// For each file: "have" (+ "confirmed" with verify), "match" or "missing".
    func check(_ files: [BackupFile], verify: Bool = false) async throws -> [[String: Any]] {
        let r = try await call("POST", "api/backup/check", json: ["items": files.map(\.json), "verify": verify])
        let items = r["items"] as? [[String: Any]] ?? []
        guard items.count == files.count else { throw Failed(status: 0, message: "Odd answer from the Mac", size: nil) }
        return items
    }

    /// The home-network address of the paired Mac, if it answers there right now.
    @MainActor static func home(discovered: (String, Int)? = nil) async -> BackupClient? {
        guard let p = Pairing.load() else { return nil }
        var tries = [discovered, p.lan.map { ($0, p.port) }].compactMap { $0 }.filter { !isTailscale($0.0) }
        tries = tries.reduce(into: []) { acc, t in if !acc.contains(where: { $0 == t }) { acc.append(t) } }
        for (h, port) in tries {
            guard let b = baseURL(host: h, port: port) else { continue }
            if case .ok = await AppModel.ping(b, token: p.token, timeout: 3) {
                return BackupClient(base: b, token: p.token)
            }
        }
        return nil
    }
}

/// Backs up the iPhone's Photos library into the library on the NAS, through the Mac:
/// at home only, automatically while charging (background task, or when the app opens) and on
/// "Back up now". Newest first, a batch at a time: ask the Mac what it has, prove by hash what
/// the library already holds, send the rest in resumable pieces.
@MainActor @Observable
final class BackupModel {
    static let shared = BackupModel()
    static let taskID = "com.example.videofinder.ios.backup"
    static let autoKey = "backupAuto"

    enum Phase: Equatable { case idle, looking, checking, sending, done, failed(String) }

    private(set) var phase: Phase = .idle
    private(set) var running = false
    private(set) var total = 0          // files in the library
    private(set) var left: Int?         // still to back up (nil until counted)
    private(set) var sent = 0           // uploaded this run
    private(set) var found = 0          // already on the NAS (proved this run)
    private(set) var current: String?
    private(set) var fileProgress: Double = 0
    private(set) var lastBackup: Date? = UserDefaults.standard.object(forKey: "backupLast") as? Date
    var auto: Bool = UserDefaults.standard.object(forKey: BackupModel.autoKey) as? Bool ?? true {
        didSet { UserDefaults.standard.set(auto, forKey: Self.autoKey) }
    }
    /// A first, small run: only what was taken in the last N days (0 = everything). Lifted on
    /// the Backup page.
    var limitDays: Int = UserDefaults.standard.integer(forKey: "backupLimitDays") {
        didSet { UserDefaults.standard.set(limitDays, forKey: "backupLimitDays") }
    }
    private var limit: NSPredicate? {
        limitDays > 0 ? NSPredicate(format: "creationDate > %@", Date(timeIntervalSinceNow: -Double(limitDays) * 86400) as NSDate) : nil
    }
    /// The app's Bonjour result for the paired Mac, when it has one.
    var discovered: (() -> (String, Int)?)?

    private var task: Task<Bool, Never>?
    private var doneKeys: Set<String>
    private let doneFile: URL
    /// The last photos and videos sent to the Mac (asset ids, newest first, up to 50), for the
    /// Backup page's grid. Kept on disk.
    private(set) var recent: [String] = []
    private let recentFile: URL

    private init() {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        doneFile = dir.appendingPathComponent("backup-done.txt")
        let text = (try? String(contentsOf: doneFile, encoding: .utf8)) ?? ""
        doneKeys = Set(text.split(separator: "\n").map(String.init))
        recentFile = dir.appendingPathComponent("backup-recent.json")
        recent = (try? JSONDecoder().decode([String].self, from: Data(contentsOf: recentFile))) ?? []
        UIDevice.current.isBatteryMonitoringEnabled = true
    }

    static var charging: Bool {
        UIDevice.current.isBatteryMonitoringEnabled = true
        return [.charging, .full].contains(UIDevice.current.batteryState)
    }

    private(set) var access = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    var authorized: Bool { access == .authorized }
    var limited: Bool { access == .limited }

    func askAccess() async {
        access = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        if authorized, case .failed = phase { phase = .idle }
    }

    func refreshAccess() {
        let a = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        // Right after the dialog, this can still say "not determined": keep what the dialog said.
        if a != access && a != .notDetermined { access = a }
    }

    // MARK: Starting

    func start() {
        guard task == nil else { return }
        let t = Task { await run() }
        task = t
        Task { _ = await t.value; task = nil }
    }

    func stop() { task?.cancel() }

    /// The app came to the foreground at home: back up if charging (and auto isn't off).
    func autoStart() {
        guard auto, Self.charging, authorized, !running else { return }
        start()
    }

    /// Counts what's left without sending anything (for the Backup page).
    func count() async {
        refreshAccess()
        guard authorized, !running else { return }
        let keys = doneKeys, limit = limit
        let n = await Task.detached { () -> Int in
            var n = 0
            BackupFile.allAssets(limit).enumerateObjects { a, _, _ in
                n += BackupFile.files(of: a).filter { !keys.contains($0.doneKey) }.count
            }
            return n
        }.value
        if !running { left = n }
    }

    // MARK: Background task

    static func register() {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: taskID, using: nil) { task in
            Task { @MainActor in
                schedule()
                let model = BackupModel.shared
                guard model.auto, charging else { return task.setTaskCompleted(success: true) }
                model.start()
                task.expirationHandler = { Task { @MainActor in model.stop() } }
                let ok = await model.task?.value ?? false
                task.setTaskCompleted(success: ok)
            }
        }
    }

    /// iOS runs it when it likes, usually at night on the charger.
    static func schedule() {
        let r = BGProcessingTaskRequest(identifier: taskID)
        r.requiresExternalPower = true
        r.requiresNetworkConnectivity = true
        r.earliestBeginDate = Date(timeIntervalSinceNow: 20 * 60)
        try? BGTaskScheduler.shared.submit(r)
    }

    // MARK: Running

    /// true once everything is backed up.
    private func run() async -> Bool {
        running = true
        sent = 0; found = 0; current = nil; fileProgress = 0
        defer { running = false; current = nil }
        refreshAccess()
        guard authorized else { phase = .failed("Video Finder needs access to all your photos."); return false }
        phase = .looking
        guard let client = await BackupClient.home(discovered: discovered?()) else {
            phase = .failed("Backs up only at home: \(Pairing.load()?.name ?? "the Mac") isn't answering on the home network.")
            return false
        }
        do {
            let info = try await client.call("GET", "api/backup/info")
            guard info["reachable"] as? Bool == true else {
                phase = .failed("The Mac can't reach the photo library on the NAS.")
                return false
            }
            let keys = doneKeys, limit = limit
            let (all, todo) = await Task.detached { () -> (Int, [BackupFile]) in
                var all = 0, todo: [BackupFile] = []
                BackupFile.allAssets(limit).enumerateObjects { a, _, _ in
                    let f = BackupFile.files(of: a)
                    all += f.count
                    todo += f.filter { !keys.contains($0.doneKey) }
                }
                return (all, todo)
            }.value
            total = all
            left = todo.count
            for start in stride(from: 0, to: todo.count, by: 200) {
                try Task.checkCancellation()
                try await batch(Array(todo[start..<min(start + 200, todo.count)]), client)
            }
            if limitDays == 0 {
                lastBackup = Date()
                UserDefaults.standard.set(lastBackup, forKey: "backupLast")
            }
            phase = .done
            return true
        } catch is CancellationError {
            phase = .idle
        } catch let e as URLError where e.code == .cancelled {
            phase = .idle
        } catch {
            phase = .failed(error.localizedDescription)
        }
        return false
    }

    private func batch(_ files: [BackupFile], _ client: BackupClient) async throws {
        phase = .checking
        let answers = try await client.check(files.filter { $0.size > 0 })
        var state: [String: String] = [:]
        for (f, a) in zip(files.filter { $0.size > 0 }, answers) { state[f.key] = a["state"] as? String }
        for f in files {
            try Task.checkCancellation()
            switch state[f.key] {
            case "have":
                markDone(f)
            case "match", nil:  // nil: Photos didn't give the size; the hash tells
                current = f.name
                let (sha, size) = try await Self.hash(f)
                var j = f.json
                j["sha256"] = sha
                j["size"] = size
                let r = try await client.call("POST", "api/backup/claim", json: ["items": [j]])
                if (r["items"] as? [[String: Any]])?.first?["state"] as? String == "found" {
                    found += 1
                    markDone(f)
                } else {
                    try await upload(f, client)
                }
            default:
                try await upload(f, client)
            }
        }
    }

    /// One more for the "Last backed up" grid (an asset sent twice, photo + video, counts once).
    private func noteSent(_ assetID: String) {
        recent.removeAll { $0 == assetID }
        recent.insert(assetID, at: 0)
        if recent.count > 50 { recent.removeLast(recent.count - 50) }
        if let data = try? JSONEncoder().encode(recent) { try? data.write(to: recentFile, options: .atomic) }
    }

    private func markDone(_ f: BackupFile) {
        guard doneKeys.insert(f.doneKey).inserted else { return }
        if let l = left { left = max(0, l - 1) }
        let line = Data((f.doneKey + "\n").utf8)
        if let fh = try? FileHandle(forWritingTo: doneFile) {
            _ = try? fh.seekToEnd()
            try? fh.write(contentsOf: line)
            try? fh.close()
        } else {
            try? line.write(to: doneFile)
        }
    }

    /// Copies the file out of Photos, then sends it 8 MB at a time from where the Mac has got to.
    private func upload(_ f: BackupFile, _ client: BackupClient) async throws {
        phase = .sending
        current = f.name
        fileProgress = 0
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("backup-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: tmp) }
        try await Self.export(f.resource, to: tmp)
        let (sha, size) = try await Task.detached { try Self.hash(file: tmp) }.value
        let month = URLQueryItem(name: "month", value: f.month), key = URLQueryItem(name: "key", value: sha)
        var offset = (try await client.call("GET", "api/backup/part", query: [month, key])["size"] as? NSNumber)?.int64Value ?? 0
        if offset > size { offset = 0 }
        let fh = try FileHandle(forReadingFrom: tmp)
        defer { try? fh.close() }
        while offset < size {
            try Task.checkCancellation()
            try fh.seek(toOffset: UInt64(offset))
            let piece = try fh.read(upToCount: 8 << 20) ?? Data()
            do {
                let r = try await client.call("PUT", "api/backup/part",
                                              query: [month, key, URLQueryItem(name: "offset", value: String(offset))], data: piece)
                offset = (r["size"] as? NSNumber)?.int64Value ?? offset + Int64(piece.count)
            } catch let e as BackupClient.Failed where e.status == 409 && e.size != nil {
                offset = e.size!  // the Mac has a different amount: carry on from there
            }
            fileProgress = size > 0 ? Double(offset) / Double(size) : 1
        }
        var j = f.json
        j["sha256"] = sha
        j["size"] = size
        let r = try await client.call("POST", "api/backup/finish", json: j)
        if r["state"] as? String == "found" { found += 1 } else { sent += 1; noteSent(f.assetID) }
        markDone(f)
    }

    // MARK: Photos

    private static func options() -> PHAssetResourceRequestOptions {
        let o = PHAssetResourceRequestOptions()
        o.isNetworkAccessAllowed = true  // with iCloud Photos on, fetch the original
        return o
    }

    static func export(_ r: PHAssetResource, to url: URL) async throws {
        try await PHAssetResourceManager.default().writeData(for: r, toFile: url, options: options())
    }

    /// SHA-256 and size, streamed out of Photos (no copy).
    static func hash(_ f: BackupFile) async throws -> (String, Int64) {
        final class Box: @unchecked Sendable { var h = SHA256(); var n: Int64 = 0 }
        let box = Box()
        return try await withCheckedThrowingContinuation { cont in
            PHAssetResourceManager.default().requestData(for: f.resource, options: options()) { data in
                box.h.update(data: data)
                box.n += Int64(data.count)
            } completionHandler: { err in
                if let err { return cont.resume(throwing: err) }
                cont.resume(returning: (box.h.finalize().map { String(format: "%02x", $0) }.joined(), box.n))
            }
        }
    }

    nonisolated static func hash(file: URL) throws -> (String, Int64) {
        let fh = try FileHandle(forReadingFrom: file)
        defer { try? fh.close() }
        var h = SHA256(), n: Int64 = 0
        while let d = try fh.read(upToCount: 4 << 20), !d.isEmpty {
            h.update(data: d)
            n += Int64(d.count)
        }
        return (h.finalize().map { String(format: "%02x", $0) }.joined(), n)
    }
}
