import Foundation

/// A library folder as the settings page shows it.
struct LibraryRoot: Identifiable, Decodable {
    let path: String
    var online: Bool
    let clips: Int
    let described: Int
    let hours: Double
    let folders: Int
    var pending = false  // engine hasn't reported on it yet
    var id: String { path }
    private enum CodingKeys: String, CodingKey { case path, online, clips, described, hours, folders }
}

/// Runs the long jobs (index, then describe) for the library folders, and pauses them cleanly.
///
/// Pause = SIGTERM to the job: it drops the clip it was on, deletes its temporary files, saves the
/// folder index to the NAS and releases the folder lock (vf/run.py). Start again later and it
/// continues from there. Quitting the app pauses the same way.
@MainActor
final class Analyzer: ObservableObject {
    @Published var roots: [LibraryRoot] = []
    @Published var running = false
    @Published var status = "Not running"
    @Published var fraction: Double?             // progress of the current step, when known
    @Published var keepAwake = UserDefaults.standard.object(forKey: "keepAwake") as? Bool ?? true {
        didSet { UserDefaults.standard.set(keepAwake, forKey: "keepAwake") }
    }

    // Nightly schedule: start analyzing when the window opens, pause when it closes.
    @Published var scheduleOn = UserDefaults.standard.bool(forKey: "scheduleOn") {
        didSet { UserDefaults.standard.set(scheduleOn, forKey: "scheduleOn"); tick() }
    }
    /// Minutes after midnight.
    @Published var scheduleStart = UserDefaults.standard.object(forKey: "scheduleStart") as? Int ?? 23 * 60 {
        didSet { UserDefaults.standard.set(scheduleStart, forKey: "scheduleStart"); tick() }
    }
    @Published var scheduleEnd = UserDefaults.standard.object(forKey: "scheduleEnd") as? Int ?? 9 * 60 {
        didSet { UserDefaults.standard.set(scheduleEnd, forKey: "scheduleEnd"); tick() }
    }
    private var startedBySchedule = false
    private var ranInWindow: Date?  // one run per window: done or paused by hand = left alone until the next
    private var clock: Task<Void, Never>?

    private let engine: Engine
    private var job: Process?
    @Published private(set) var pausing = false
    private var activity: NSObjectProtocol?
    private var poll: Task<Void, Never>?
    private var support: URL { FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Video Finder") }
    private var rootsFile: URL { support.appendingPathComponent("roots.json") }
    private var progressFile: URL { support.appendingPathComponent("progress.json") }

    init(engine: Engine) { self.engine = engine }

    // MARK: Library folders

    /// The saved folders right away (from roots.json), with their numbers once the engine answers.
    func refresh() async {
        var known: [String: LibraryRoot] = [:]
        if let data = await engine.get("api/library"),
           let res = try? JSONDecoder().decode([String: [LibraryRoot]].self, from: data) {
            for r in res["roots"] ?? [] { known[r.path] = r }
        }
        // Folders the engine didn't answer for: checked off the main thread (a slow NAS froze
        // the window here), and shown as online until known.
        roots = savedRoots().map { path in
            known[path] ?? LibraryRoot(path: path, online: true,
                                       clips: 0, described: 0, hours: 0, folders: 0, pending: true)
        }
        for (i, r) in roots.enumerated() where known[r.path] == nil {
            let path = r.path
            let online = await Task.detached { FileManager.default.fileExists(atPath: path) }.value
            if i < roots.count, roots[i].path == path, !online { roots[i].online = false }
        }
    }

    private func savedRoots() -> [String] {
        (try? JSONDecoder().decode([String].self, from: Data(contentsOf: rootsFile))) ?? []
    }

    private func save(_ roots: [String]) {
        try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        try? JSONEncoder().encode(Array(Set(roots)).sorted()).write(to: rootsFile)
    }

    /// Adding a folder another Mac already analyzed only reads its index files: minutes, not hours.
    func add(_ url: URL) async {
        save(savedRoots() + [url.standardizedFileURL.path])
        await refresh()  // shows up in the list at once, numbers follow
        status = "Loading \(url.lastPathComponent)…"
        _ = await engine.get("api/reload")
        await refresh()
        if !running { status = "Not running" }
    }

    /// Only forgets the folder here; its index stays next to the footage.
    func remove(_ path: String) async {
        save(savedRoots().filter { $0 != path })
        _ = await engine.get("api/reload")
        await refresh()
    }

    // MARK: Schedule

    var schedule: Schedule { Schedule(start: scheduleStart, end: scheduleEnd) }

    /// Checks the schedule every 30 s for as long as the app runs.
    func startClock() {
        guard clock == nil else { return }
        clock = Task { [weak self] in
            while !Task.isCancelled {
                self?.tick()
                try? await Task.sleep(for: .seconds(30))
            }
        }
    }

    private func tick() {
        // Another Mac's library: that Mac's own schedule analyzes it.
        guard scheduleOn, !engine.isRemote, !LibraryPlace.forcedRemote else { return }
        let now = Date()
        if let window = schedule.window(containing: now) {
            if !running && ranInWindow != window {
                ranInWindow = window
                start(scheduled: true)
            }
        } else if running && startedBySchedule && !pausing {
            pause()
        }
    }

    // MARK: Start / pause

    func start(scheduled: Bool = false) {
        guard !running else { return }
        // Another Mac's library: that Mac analyzes it.
        guard !engine.isRemote, !LibraryPlace.forcedRemote else {
            status = "Analysis runs on \(engine.remote?.name ?? RemoteMac.saved?.name ?? "the other Mac")"
            return
        }
        startedBySchedule = scheduled
        let roots = savedRoots()
        guard !roots.isEmpty else { status = "Add a folder first"; return }
        running = true
        pausing = false
        try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: support.appendingPathComponent("analyze.log").path, contents: nil)
        if keepAwake {
            activity = ProcessInfo.processInfo.beginActivity(
                options: [.idleSystemSleepDisabled, .userInitiated], reason: "Analyzing footage")
        }
        poll = Task { [weak self] in
            while !Task.isCancelled {
                self?.readProgress()
                try? await Task.sleep(for: .seconds(2))
            }
        }
        // Year folders one at a time, newest first, each through every step (so recent years
        // are fully searchable soonest); other folders (stock footage…) after.
        let isYear = { (r: String) in (r as NSString).lastPathComponent.range(of: #"^(19|20)\d\d$"#, options: .regularExpression) != nil }
        let years = roots.filter(isYear).sorted { ($0 as NSString).lastPathComponent > ($1 as NSString).lastPathComponent }
        let groups = (years.map { [$0] } + [roots.filter { !isYear($0) }]).filter { !$0.isEmpty }
        // The order: 1. videos, folder by folder (indexed, described, quick face pass on the saved
        // thumbnails, grouped so people show up early); 2. photos (read, then search vectors and
        // faces); 3. the slow full-quality face pass on videos (re-reads the footage);
        // 4. photo descriptions, the longest step (one per burst), so it never holds up the rest;
        // 5. the pets: new photos and clips looked at for cats, then every cat sorted by name.
        // Places (GPS, and a maybe from the same day) come before the descriptions: quick, and the maps show sooner.
        let videoSteps: [[String]] = [["vf.index"], ["vf.caption"], ["vf.screens"],
                                      ["vf.faces", "--pass", "1"], ["vf.faces", "--pass", "group"]]
        let photoSteps: [[String]] = [["vf.photos"], ["vf.photolook", "--pass", "look"]]
        let everything = groups.flatMap { $0 }
        let atEnd: [[String]] = [["vf.faces", "--pass", "group"], ["vf.faces", "--pass", "2"], ["vf.faces", "--pass", "group"],
                                 ["vf.dupes"], ["vf.places"], ["vf.photolook", "--pass", "describe"], ["vf.pets", "all"]]
        let plan = groups.flatMap { g in videoSteps.map { ($0, g) } }
            + groups.flatMap { g in photoSteps.map { ($0, g) } }
            + atEnd.map { ($0, everything) }
        Task {
            var failed: [String] = []
            var lastReload = Date()
            for (step, folders) in plan {
                let ok = await run(step, folders)
                // Show what's done so far, without holding up the next step. Not after every step:
                // the reload lists the whole NAS (~40 s) and slows the next step; every 10 minutes is enough.
                if Date().timeIntervalSince(lastReload) > 600 || step == plan.last?.0 {
                    lastReload = Date()
                    Task { [engine] in _ = await engine.get("api/reload"); await self.refresh() }
                }
                if pausing { break }
                // A step that crashed: note it and go on; the next Start retries what it missed.
                if !ok {
                    failed.append(lastLogLine())
                    log("\(step.joined(separator: " ")) on \(folders.joined(separator: ", ")) stopped with an error; going on with the next step")
                }
            }
            if pausing || !failed.isEmpty {  // stopped early: still show what got done
                Task { [engine] in _ = await engine.get("api/reload"); await self.refresh() }
            }
            finish(failed: failed.isEmpty ? nil : "\(failed.count) step\(failed.count == 1 ? "" : "s") failed, last: \(failed.last!)")
        }
    }

    func pause() {
        guard running, let job else { return }
        pausing = true
        status = "Pausing…"
        job.terminate()  // SIGTERM: the job stops cleanly (see vf/run.py)
    }

    /// For quitting: pause and wait (up to 30 s) until the job has saved and unlocked.
    func pauseAndWait() async {
        guard running else { return }
        pause()
        for _ in 0..<150 where job?.isRunning == true {
            try? await Task.sleep(for: .milliseconds(200))
        }
    }

    private func run(_ step: [String], _ roots: [String]) async -> Bool {
        let module = step[0]
        let p = Process()
        p.executableURL = engine.root.appendingPathComponent(".venv/bin/python")
        p.arguments = ["-m"] + step + roots
        p.currentDirectoryURL = engine.root
        p.environment = toolEnvironment()
        let log = support.appendingPathComponent("analyze.log")
        if !FileManager.default.fileExists(atPath: log.path) {
            FileManager.default.createFile(atPath: log.path, contents: nil)
        }
        let handle = try? FileHandle(forWritingTo: log)
        _ = try? handle?.seekToEnd()  // indexing and describing share one log per Start
        p.standardOutput = handle
        p.standardError = p.standardOutput
        status = ["vf.index": "Indexing…", "vf.photos": "Reading photos…", "vf.photolook": step.contains("describe") ? "Describing photos…" : "Looking at photos…", "vf.caption": "Describing…", "vf.faces": "Finding faces…",
                  "vf.dupes": "Finding duplicates…", "vf.pets": "Finding cats…", "vf.places": "Finding places…"][module]
            ?? "Reading screen recordings…"
        do { try p.run() } catch { status = "Couldn't start: \(error.localizedDescription)"; return false }
        job = p
        await withCheckedContinuation { cont in
            p.terminationHandler = { _ in cont.resume() }
        }
        job = nil
        return p.terminationStatus == 0
    }

    private func log(_ line: String) {
        guard let h = try? FileHandle(forWritingTo: support.appendingPathComponent("analyze.log")) else { return }
        _ = try? h.seekToEnd()
        try? h.write(contentsOf: Data((line + "\n").utf8))
        try? h.close()
    }

    /// The last meaningful line of analyze.log, to say why a run stopped.
    private func lastLogLine() -> String {
        let log = support.appendingPathComponent("analyze.log")
        let text = (try? String(contentsOf: log, encoding: .utf8)) ?? ""
        let lines = text.split(separator: "\n").map(String.init)
        // The exception line, when there is one: Python prints buffered progress after the traceback.
        if let err = lines.suffix(40).last(where: { $0.range(of: #"^\w*(Error|Exception)\b"#, options: .regularExpression) != nil }) {
            return err
        }
        return lines.last { !$0.lowercased().contains("warning") && !$0.trimmingCharacters(in: .whitespaces).isEmpty } ?? ""
    }

    private func finish(failed: String? = nil) {
        poll?.cancel()
        if let activity { ProcessInfo.processInfo.endActivity(activity) }
        activity = nil
        running = false
        fraction = nil
        if pausing && startedBySchedule && scheduleOn && schedule.window(containing: Date()) == nil {
            status = "Paused until \(Schedule.label(scheduleStart)) (schedule)."
        } else if pausing {
            status = "Paused. Start continues where it stopped."
        } else if let failed {
            status = "Done, with errors: \(failed.prefix(160)) (full log: ~/Library/Application Support/Video Finder/analyze.log)"
        } else {
            let found = (try? String(contentsOf: support.appendingPathComponent("analyze.log"), encoding: .utf8))?
                .split(separator: "\n").first { $0.contains("videos in") || $0.contains("No videos found") }
            status = "Done" + (found.map { " · \($0)" } ?? "")
        }
        pausing = false
        startedBySchedule = false
    }

    private func readProgress() {
        guard running, !pausing,
              let data = try? Data(contentsOf: progressFile),
              let p = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (p["running"] as? Bool) == true else { return }
        let phase = ["describe": "Describing", "screens": "Reading screen recordings", "photos": "Reading photos",
                     "faces": "Finding faces", "photodescribe": "Describing photos",
                     "look": "Looking at photos"][p["phase"] as? String ?? ""] ?? "Indexing"
        let folder = ((p["folder"] as? String) ?? "") as NSString
        let done = p["done"] as? Int ?? 0, total = p["total"] as? Int ?? 0
        let place = folder.pathComponents.suffix(2).joined(separator: "/")
        status = "\(phase) \(place): \(done) / \(total) · \(p["clip"] as? String ?? "")"
        fraction = total > 0 ? Double(done) / Double(total) : nil
    }
}

/// A daily time window, e.g. 11 PM to 9 AM (crosses midnight) or 1 PM to 5 PM.
struct Schedule: Equatable {
    var start: Int  // minutes after midnight
    var end: Int

    /// When the window that `date` falls in opened, or nil outside it.
    func window(containing date: Date, calendar: Calendar = .current) -> Date? {
        guard start != end else { return nil }
        let day = calendar.startOfDay(for: date)
        let minute = calendar.dateComponents([.hour, .minute], from: date)
        let now = (minute.hour ?? 0) * 60 + (minute.minute ?? 0)
        let opened: Date?
        if start < end {
            opened = now >= start && now < end ? day : nil
        } else if now >= start {
            opened = day                                                   // evening part
        } else if now < end {
            opened = calendar.date(byAdding: .day, value: -1, to: day)     // after midnight
        } else {
            opened = nil
        }
        // By clock time, not minutes after midnight: on daylight-saving days those differ by an hour.
        return opened.flatMap { calendar.date(bySettingHour: start / 60, minute: start % 60, second: 0, of: $0) }
    }

    static func label(_ minutes: Int) -> String {
        let d = Calendar.current.date(bySettingHour: minutes / 60, minute: minutes % 60, second: 0, of: Date()) ?? Date()
        return d.formatted(date: .omitted, time: .shortened)
    }
}
