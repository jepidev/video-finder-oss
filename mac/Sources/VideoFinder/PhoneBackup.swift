import CryptoKit
import Foundation

/// iPhone backup, the Mac side (contract: docs/PHONE-API.md, "Backup"). The phone never writes
/// to the NAS: it sends each Photos resource here and this writes it into
/// `<root>/YYYY/phone/MM/<original name>`, checks size + SHA-256 of what landed, then renames it
/// into place (never over another file). Every file that came from the phone, or that was found
/// already there (earlier copies of the phone's photos), goes in a ledger
/// at `<root>/.videofinder-phone.jsonl`, so nothing is sent twice.
/// Plain Foundation, nothing from the app, so the phone server can be run on its own for testing.
final class PhoneBackup: @unchecked Sendable {
    /// One line of the ledger. The latest line for an (id, kind) wins.
    struct Record: Codable {
        var id: String          // PHAsset localIdentifier
        var kind: String        // photo, video, paired, alternate, edited, editedVideo, editedPaired, audio
        var name: String        // the name on the phone (edits: IMG_E1234.HEIC)
        var month: String       // "2025/06"
        var date: String?       // when it was taken, ISO 8601
        var size: Int64
        var sha256: String
        var path: String        // relative to the root
        var how: String         // "uploaded" or "found" (was already there)
        var at: Double
        /// Optional: set by a backup tool once the file is on a second copy too.
        var backupNAS: Bool?
    }

    struct Item {
        var id: String, kind: String, name: String, month: String, size: Int64
        var date: String?, sha256: String?
        init?(_ o: [String: Any]) {
            guard let id = o["id"] as? String, let kind = o["kind"] as? String, let name = o["name"] as? String,
                  let month = o["month"] as? String, let size = (o["size"] as? NSNumber)?.int64Value else { return nil }
            self.id = id; self.kind = kind; self.name = name; self.month = month; self.size = size
            date = o["date"] as? String
            sha256 = (o["sha256"] as? String)?.lowercased()
        }
    }

    enum Failure: Error { case bad(String), unreachable, conflict(Int64), hash }

    let root: URL
    /// Later: a file counts as safe to delete on the phone only once it's on the backup NAS too.
    var requireBackupNAS = false
    private let lock = NSLock()
    private var records: [String: Record] = [:]      // "id|kind"
    private var bySHA: [String: Record] = [:]
    private var loadedStamp: String?   // the ledger's size and date when it was read
    private var listings: [String: ([String: Int64], Date)] = [:]  // month folder -> name: size

    init(root: URL) { self.root = root.standardizedFileURL }

    /// The root from VF_BACKUP_ROOT (tests: a scratch folder), else the setting, else the NAS library.
    static func defaultRoot() -> URL {
        if let r = ProcessInfo.processInfo.environment["VF_BACKUP_ROOT"], !r.isEmpty { return URL(fileURLWithPath: r) }
        if let r = UserDefaults.standard.string(forKey: "phoneBackupRoot"), !r.isEmpty { return URL(fileURLWithPath: r) }
        return URL(fileURLWithPath: "/Volumes/Footage/Photos")
    }

    var ledgerURL: URL { root.appendingPathComponent(".videofinder-phone.jsonl") }

    /// The root must already be there: an unmounted NAS must never become a folder in /Volumes.
    var reachable: Bool {
        var dir: ObjCBool = false
        return FileManager.default.fileExists(atPath: root.path, isDirectory: &dir) && dir.boolValue
    }

    // MARK: Ledger

    private func loadIfNeeded() throws {
        guard reachable else { throw Failure.unreachable }
        let stamp = Self.stamp(ledgerURL)
        if lock.withLock({ loadedStamp }) == stamp { return }
        var recs: [String: Record] = [:], sha: [String: Record] = [:]
        if let data = try? Data(contentsOf: ledgerURL) {
            let dec = JSONDecoder()
            for line in data.split(separator: UInt8(ascii: "\n")) {
                guard let r = try? dec.decode(Record.self, from: Data(line)) else { continue }
                recs[r.id + "|" + r.kind] = r
                sha[r.sha256] = r
            }
        }
        lock.withLock { records = recs; bySHA = sha; loadedStamp = stamp }
    }

    /// Changes when another program (or a person) changes the ledger.
    private static func stamp(_ url: URL) -> String {
        guard let a = try? FileManager.default.attributesOfItem(atPath: url.path) else { return "none" }
        return "\((a[.size] as? NSNumber)?.int64Value ?? -1)-\((a[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0)"
    }

    private func append(_ r: Record) throws {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        var line = try enc.encode(r)
        line.append(UInt8(ascii: "\n"))
        try lock.withLock {
            if !FileManager.default.fileExists(atPath: ledgerURL.path) {
                try Data().write(to: ledgerURL)
            }
            let fh = try FileHandle(forWritingTo: ledgerURL)
            defer { try? fh.close() }
            try fh.seekToEnd()
            try fh.write(contentsOf: line)
            try fh.synchronize()
            let before = loadedStamp
            records[r.id + "|" + r.kind] = r
            bySHA[r.sha256] = r
            // Our own line: the copy in memory is still the whole file (this Mac is the only writer).
            if before != nil { loadedStamp = Self.stamp(ledgerURL) }
        }
    }

    var count: Int { (try? loadIfNeeded()).map { lock.withLock { records.count } } ?? 0 }

    // MARK: Paths

    /// "2025/06" -> <root>/2025/phone/06. Anything else is refused.
    func folder(_ month: String) throws -> URL {
        let p = month.split(separator: "/")
        guard p.count == 2, p[0].count == 4, p[1].count == 2, p.allSatisfy({ $0.allSatisfy(\.isASCII) && $0.allSatisfy(\.isNumber) }),
              let m = Int(p[1]), (1...12).contains(m) else { throw Failure.bad("month") }
        return root.appendingPathComponent(String(p[0])).appendingPathComponent("phone").appendingPathComponent(String(p[1]))
    }

    /// A plain file name: no folders, not hidden, not too long.
    static func safeName(_ n: String) -> Bool {
        !n.isEmpty && n.utf8.count <= 200 && !n.hasPrefix(".") && !n.contains("/") && !n.contains("\\")
            && !n.contains(":") && !n.unicodeScalars.contains { $0.value < 32 }
    }

    private func relative(_ url: URL) -> String {
        String(url.standardizedFileURL.path.dropFirst(root.path.count + 1))
    }

    /// The month folder's files and sizes, read at most every 60 s (our own writes update it).
    private func listing(_ dir: URL) -> [String: Int64] {
        if let (l, at) = lock.withLock({ listings[dir.path] }), Date().timeIntervalSince(at) < 60 { return l }
        var out: [String: Int64] = [:]
        let keys: [URLResourceKey] = [.fileSizeKey, .isRegularFileKey]
        let urls = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: keys)) ?? []
        for u in urls where !u.lastPathComponent.hasPrefix(".") {
            guard let v = try? u.resourceValues(forKeys: Set(keys)), v.isRegularFile == true else { continue }
            out[u.lastPathComponent] = Int64(v.fileSize ?? 0)
        }
        lock.withLock { listings[dir.path] = (out, Date()) }
        return out
    }

    private func forgetListing(_ dir: URL) { _ = lock.withLock { listings.removeValue(forKey: dir.path) } }

    /// Files in the month folder that may be this one: the same name, or with the `_1` / ` (1)`
    /// a copy got, any case; and the same size.
    func candidates(_ it: Item) throws -> [URL] {
        let dir = try folder(it.month)
        let ext = (it.name as NSString).pathExtension.lowercased()
        let stem = ((it.name as NSString).deletingPathExtension).lowercased()
        return listing(dir).compactMap { name, size in
            guard size == it.size, (name as NSString).pathExtension.lowercased() == ext else { return nil }
            let s = (name as NSString).deletingPathExtension.lowercased()
            guard s == stem || Self.isCopy(s, of: stem) else { return nil }
            return dir.appendingPathComponent(name)
        }.sorted { $0.lastPathComponent.count < $1.lastPathComponent.count }
    }

    static func isCopy(_ s: String, of stem: String) -> Bool {
        guard s.hasPrefix(stem) else { return false }
        let rest = s.dropFirst(stem.count)
        if rest.hasPrefix("_") { return rest.count > 1 && rest.dropFirst().allSatisfy(\.isNumber) }
        if rest.hasPrefix(" (") && rest.hasSuffix(")") {
            let n = rest.dropFirst(2).dropLast()
            return !n.isEmpty && n.allSatisfy(\.isNumber)
        }
        return false
    }

    // MARK: Check / claim

    /// For each item: "have" (in the ledger), "match" (a file of that name and size is in the
    /// month folder: send its SHA-256 to /claim) or "missing". With verify, "have" also says
    /// whether it's confirmed: the file is still there at that size (and on the backup NAS,
    /// once that's required).
    func check(_ items: [Item], verify: Bool) throws -> [[String: Any]] {
        try loadIfNeeded()
        return try items.map { it in
            guard Self.safeName(it.name) else { throw Failure.bad("name") }
            if let r = lock.withLock({ records[it.id + "|" + it.kind] }), r.size == it.size {
                var out: [String: Any] = ["state": "have", "path": r.path]
                if verify { out["confirmed"] = confirmed(r) }
                return out
            }
            return ["state": try candidates(it).isEmpty ? "missing" : "match"]
        }
    }

    private func confirmed(_ r: Record) -> Bool {
        let attrs = try? FileManager.default.attributesOfItem(atPath: root.appendingPathComponent(r.path).path)
        let onNAS = (attrs?[.size] as? NSNumber)?.int64Value == r.size
        return onNAS && (!requireBackupNAS || r.backupNAS == true)
    }

    /// The phone's SHA-256 for items /check called "match": a file already there with that
    /// content (or one the ledger knows by its hash) is recorded as found; otherwise "missing".
    func claim(_ items: [Item]) throws -> [[String: Any]] {
        try loadIfNeeded()
        return try items.map { it in
            guard Self.safeName(it.name), let sha = it.sha256, sha.count == 64 else { throw Failure.bad("sha256") }
            if let known = lock.withLock({ bySHA[sha] }), known.size == it.size, confirmed(known) {
                try record(it, sha: sha, path: known.path, how: "found")
                return ["state": "found", "path": known.path]
            }
            for url in try candidates(it) where (try? Self.sha256(of: url)) == sha {
                let path = relative(url)
                try record(it, sha: sha, path: path, how: "found")
                return ["state": "found", "path": path]
            }
            return ["state": "missing"]
        }
    }

    private func record(_ it: Item, sha: String, path: String, how: String) throws {
        try append(Record(id: it.id, kind: it.kind, name: it.name, month: it.month, date: it.date, size: it.size,
                          sha256: sha, path: path, how: how, at: Date().timeIntervalSince1970))
    }

    // MARK: Upload

    /// The file being received, in the destination folder (hidden), named by its hash so a
    /// broken-off upload carries on where it stopped.
    func partURL(month: String, key: String) throws -> URL {
        guard key.count == 64, key.allSatisfy({ $0.isHexDigit && !$0.isUppercase }) else { throw Failure.bad("key") }
        return try folder(month).appendingPathComponent(".vfpart-" + key)
    }

    func partSize(month: String, key: String) throws -> Int64 {
        guard reachable else { throw Failure.unreachable }
        let url = try partURL(month: month, key: key)
        return ((try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? NSNumber)?.int64Value ?? 0
    }

    /// Appends a piece at `offset`; it must be where the file ends now (else Failure.conflict
    /// with the size there is, so the phone carries on from it).
    func write(month: String, key: String, offset: Int64, data: Data) throws -> Int64 {
        guard reachable else { throw Failure.unreachable }
        let dir = try folder(month)
        let url = try partURL(month: month, key: key)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: url.path) {
            guard offset == 0 else { throw Failure.conflict(0) }
            try Data().write(to: url)
        }
        let fh = try FileHandle(forWritingTo: url)
        defer { try? fh.close() }
        let end = Int64(try fh.seekToEnd())
        guard end == offset else { throw Failure.conflict(end) }
        try fh.write(contentsOf: data)
        try fh.synchronize()
        return end + Int64(data.count)
    }

    /// All of it arrived: check size and SHA-256 of the file as it is on the disk, then give it
    /// its name (`_1`, `_2`… when another file has it; the same file there already = found).
    func finish(_ it: Item) throws -> [String: Any] {
        try loadIfNeeded()
        guard Self.safeName(it.name), let sha = it.sha256, sha.count == 64 else { throw Failure.bad("item") }
        let dir = try folder(it.month)
        let part = try partURL(month: it.month, key: sha)
        let size = ((try? FileManager.default.attributesOfItem(atPath: part.path))?[.size] as? NSNumber)?.int64Value ?? -1
        guard size == it.size else { throw Failure.conflict(max(size, 0)) }
        guard try Self.sha256(of: part) == sha else {
            try? FileManager.default.removeItem(at: part)
            throw Failure.hash
        }
        let ext = (it.name as NSString).pathExtension
        let stem = (it.name as NSString).deletingPathExtension
        for n in 0..<1000 {
            let name = n == 0 ? it.name : "\(stem)_\(n)" + (ext.isEmpty ? "" : "." + ext)
            let dest = dir.appendingPathComponent(name)
            if FileManager.default.fileExists(atPath: dest.path) {
                let there = ((try? FileManager.default.attributesOfItem(atPath: dest.path))?[.size] as? NSNumber)?.int64Value
                if there == it.size, (try? Self.sha256(of: dest)) == sha {
                    try? FileManager.default.removeItem(at: part)
                    try record(it, sha: sha, path: relative(dest), how: "found")
                    return ["state": "found", "path": relative(dest)]
                }
                continue
            }
            do {
                try FileManager.default.moveItem(at: part, to: dest)  // fails rather than replace
            } catch where FileManager.default.fileExists(atPath: dest.path) {
                continue  // taken in between
            }
            forgetListing(dir)
            let landed = ((try? FileManager.default.attributesOfItem(atPath: dest.path))?[.size] as? NSNumber)?.int64Value
            guard landed == it.size else { throw Failure.bad("size after rename") }
            if let d = it.date.flatMap(Self.parseDate) {
                try? FileManager.default.setAttributes([.creationDate: d, .modificationDate: d], ofItemAtPath: dest.path)
            }
            try record(it, sha: sha, path: relative(dest), how: "uploaded")
            return ["state": "uploaded", "path": relative(dest)]
        }
        throw Failure.bad("no free name")
    }

    static func parseDate(_ s: String) -> Date? {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f.date(from: s) ?? ISO8601DateFormatter().date(from: s)
    }

    static func sha256(of url: URL) throws -> String {
        let fh = try FileHandle(forReadingFrom: url)
        defer { try? fh.close() }
        var h = SHA256()
        while let chunk = try fh.read(upToCount: 4 << 20), !chunk.isEmpty { h.update(data: chunk) }
        return h.finalize().map { String(format: "%02x", $0) }.joined()
    }

    // MARK: Requests

    /// One /api/backup/… request: (status, JSON). Runs off the connection's queue (hashing on
    /// the NAS takes a while).
    func handle(method: String, path: String, param: (String) -> String?, body: Data) -> (Int, [String: Any]) {
        do {
            let obj = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] ?? [:]
            let items = (obj["items"] as? [[String: Any]] ?? []).compactMap(Item.init)
            switch (method, path) {
            case ("GET", "/api/backup/info"):
                return (200, ["root": root.path, "reachable": reachable, "requireBackupNAS": requireBackupNAS,
                              "ledger": reachable ? count : 0])
            case ("POST", "/api/backup/check"):
                guard items.count <= 1000 else { throw Failure.bad("too many") }
                return (200, ["items": try check(items, verify: obj["verify"] as? Bool ?? false)])
            case ("POST", "/api/backup/claim"):
                guard items.count <= 50 else { throw Failure.bad("too many") }
                return (200, ["items": try claim(items)])
            case ("GET", "/api/backup/part"):
                guard let m = param("month"), let k = param("key") else { throw Failure.bad("month/key") }
                return (200, ["size": try partSize(month: m, key: k)])
            case ("PUT", "/api/backup/part"):
                guard let m = param("month"), let k = param("key"), let off = param("offset").flatMap(Int64.init)
                else { throw Failure.bad("month/key/offset") }
                return (200, ["size": try write(month: m, key: k, offset: off, data: body)])
            case ("POST", "/api/backup/finish"):
                guard let it = Item(obj) else { throw Failure.bad("item") }
                return (200, try finish(it))
            default:
                return (404, ["error": "not found"])
            }
        } catch Failure.bad(let why) {
            return (400, ["error": "bad request: \(why)"])
        } catch Failure.unreachable {
            return (503, ["error": "library not reachable"])
        } catch Failure.conflict(let size) {
            return (409, ["error": "offset", "size": size])
        } catch Failure.hash {
            return (422, ["error": "hash mismatch"])
        } catch {
            return (500, ["error": error.localizedDescription])
        }
    }
}
