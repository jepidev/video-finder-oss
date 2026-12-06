import SwiftUI
import UIKit

/// The original file, from /api/export/source: what the download sheet offers.
struct DownloadSource: Decodable {
    let supported: Bool
    let error: String?
    let width: Int?
    let height: Int?
    let fps: Double?
    let codec: String?
    let size: Int64?
    let hdr: Bool?
    let lut: String?
    let ext: String?
    let passthrough: Bool?

    /// The short side is what 720p / 1080p / 4K name.
    var shortSide: Int? { width.flatMap { w in height.map { min(w, $0) } } }
}

/// A download being prepared on the Mac (/api/export).
struct ExportJob: Decodable {
    let job: String?
    let state: String
    let progress: Double?
    let size: Int64?
    let name: String?
    let error: String?
}

enum DownloadQuality: String, CaseIterable, Identifiable {
    case p720 = "720", p1080 = "1080", k4 = "2160", full
    var id: String { rawValue }
    var label: String {
        switch self {
        case .p720: return "720p"
        case .p1080: return "1080p"
        case .k4: return "4K"
        case .full: return "Full quality"
        }
    }
}

/// Asks the Mac for the file, waits while it encodes, downloads it, then hands it to the share sheet.
@MainActor @Observable
final class Downloader {
    enum State: Equatable {
        case idle
        case preparing(Double)    // the Mac is encoding
        case downloading(Double)  // bytes coming to the phone
        case failed(String)
    }

    private(set) var state = State.idle
    private var work: Task<Void, Never>?
    private var transfer: FileTransfer?

    var busy: Bool {
        switch state {
        case .preparing, .downloading: return true
        default: return false
        }
    }

    /// `part`: only that stretch of the clip (seconds), cut on the exact frames.
    func start(app: AppModel, clip: String, quality: DownloadQuality, lut: Bool, part: ClosedRange<Double>? = nil,
               done: @escaping (URL) -> Void) {
        cancel()
        state = .preparing(0)
        work = Task {
            do {
                let url = try await run(app: app, clip: clip, quality: quality, lut: lut, part: part)
                guard !Task.isCancelled else { return }
                state = .idle
                done(url)
            } catch is CancellationError {
            } catch let e as DownloadError {
                if !Task.isCancelled { state = .failed(e.message) }
            } catch {
                if !Task.isCancelled && (error as? URLError)?.code != .cancelled {
                    state = .failed("The download stopped. Check the connection to your Mac and try again.")
                }
            }
        }
    }

    func cancel() {
        work?.cancel()
        work = nil
        transfer?.cancel()
        transfer = nil
        state = .idle
    }

    struct DownloadError: Error { let message: String }

    private func run(app: AppModel, clip: String, quality: DownloadQuality, lut: Bool,
                     part: ClosedRange<Double>?) async throws -> URL {
        var fields: [String: Any] = ["id": clip, "quality": quality.rawValue, "lut": lut]
        if let part { fields["start"] = part.lowerBound; fields["end"] = part.upperBound }
        let body = try JSONSerialization.data(withJSONObject: fields)
        let (data, code) = try await app.post("api/export", body: body, timeout: 60)
        guard code == 200, var job = try? JSONDecoder().decode(ExportJob.self, from: data) else {
            // The engine's own words when it gave any ("The out point has to be after the in point.").
            if let msg = (try? JSONDecoder().decode(ExportJob.self, from: data))?.error { throw DownloadError(message: msg) }
            throw DownloadError(message: code == 404 ? "The Mac doesn't know this clip anymore." : "The Mac couldn't start the download.")
        }
        // Poll about once a second: the Mac drops a job nobody asks about for 10 minutes.
        while job.state == "queued" || job.state == "running" {
            state = .preparing(job.progress ?? 0)
            try await Task.sleep(for: .seconds(1))
            guard let id = job.job else { break }
            let (d, _) = try await app.get("api/export", query: [URLQueryItem(name: "job", value: id)])
            job = try JSONDecoder().decode(ExportJob.self, from: d)
        }
        guard job.state == "done", let id = job.job else {
            throw DownloadError(message: job.error ?? "The Mac couldn't prepare this clip.")
        }
        guard let url = app.mediaURL("export/\(id)") else { throw DownloadError(message: "Not connected to the Mac.") }
        state = .downloading(0)
        let t = FileTransfer(url: url, expected: job.size) { [weak self] p in
            Task { @MainActor in
                if case .downloading = self?.state { self?.state = .downloading(p) }
            }
        }
        transfer = t
        let name = Self.safeName(job.name ?? "\(id).mp4")
        return try await withTaskCancellationHandler {
            try await t.run(saveAs: name)
        } onCancel: {
            t.cancel()
        }
    }

    /// The Mac's file name, without anything that could leave the temporary folder.
    static func safeName(_ s: String) -> String {
        let n = (s as NSString).lastPathComponent.replacingOccurrences(of: ":", with: "_")
        return n.isEmpty || n.hasPrefix(".") ? "video.mp4" : n
    }
}

/// One URLSessionDownloadTask with progress, moved into tmp/Downloads/<name> when it finishes.
final class FileTransfer: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    private let url: URL
    private let expected: Int64?
    private let onProgress: @Sendable (Double) -> Void
    private var session: URLSession?
    private var continuation: CheckedContinuation<URL, Error>?
    private var name = "video.mp4"
    private let lock = NSLock()

    init(url: URL, expected: Int64?, onProgress: @escaping @Sendable (Double) -> Void) {
        self.url = url
        self.expected = expected
        self.onProgress = onProgress
    }

    static var folder: URL { FileManager.default.temporaryDirectory.appendingPathComponent("Downloads", isDirectory: true) }

    func run(saveAs name: String) async throws -> URL {
        self.name = name
        return try await withCheckedThrowingContinuation { c in
            lock.withLock { continuation = c }
            let config = URLSessionConfiguration.default
            config.timeoutIntervalForRequest = 60
            config.timeoutIntervalForResource = 6 * 3600  // several GB over Tailscale
            let s = URLSession(configuration: config, delegate: self, delegateQueue: nil)
            session = s
            s.downloadTask(with: url).resume()
        }
    }

    func cancel() {
        session?.invalidateAndCancel()
        finish(.failure(CancellationError()))
    }

    private func finish(_ r: Result<URL, Error>) {
        let c: CheckedContinuation<URL, Error>? = lock.withLock {
            defer { continuation = nil }
            return continuation
        }
        c?.resume(with: r)
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didWriteData _: Int64,
                    totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        let total = totalBytesExpectedToWrite > 0 ? totalBytesExpectedToWrite : (expected ?? 0)
        if total > 0 { onProgress(min(1, Double(totalBytesWritten) / Double(total))) }
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {
        let code = (downloadTask.response as? HTTPURLResponse)?.statusCode ?? 0
        guard code == 200 else {
            finish(.failure(Downloader.DownloadError(message: code == 401 ? "The Mac no longer knows this phone." :
                                                        "The Mac couldn't send the file (\(code)).")))
            return
        }
        // The file at `location` is gone once this returns: move it now.
        do {
            let fm = FileManager.default
            try fm.createDirectory(at: Self.folder, withIntermediateDirectories: true)
            let dest = Self.folder.appendingPathComponent(name)
            try? fm.removeItem(at: dest)
            try fm.moveItem(at: location, to: dest)
            finish(.success(dest))
        } catch {
            finish(.failure(Downloader.DownloadError(message: "Not enough space on the iPhone for this file.")))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error { finish(.failure(error)) }
        session.finishTasksAndInvalidate()
    }
}

/// The sheet behind the clip page's download button: quality, LUT, then progress.
struct DownloadSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let hit: Hit
    /// In / Out points set on the clip page: only that part is downloaded.
    var part: ClosedRange<Double>? = nil
    @State private var source: DownloadSource?
    @State private var loadFailed = false
    @State private var quality = DownloadQuality.p1080
    @State private var lut = true
    @State private var downloader = Downloader()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(title).font(.system(size: 20, weight: .light))
                Spacer()
                Button {
                    downloader.cancel()
                    dismiss()
                } label: {
                    Image(systemName: "xmark").font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(.black.opacity(0.5))
                        .frame(width: 30, height: 30)
                        .background(Color.black.opacity(0.05), in: Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Close")
            }
            .padding(.bottom, 4)
            Text(sourceLine).font(.system(size: 12)).foregroundStyle(.secondary)
                .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                .padding(.bottom, part == nil ? 18 : 6)
            if let part {
                Label("Only the part between your In and Out points · \(PartBar.clock(part.upperBound - part.lowerBound))",
                      systemImage: "scissors")
                    .font(.system(size: 12)).foregroundStyle(.black.opacity(0.6))
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.bottom, 18)
            }
            if let s = source, !s.supported {
                Text(s.error ?? "This clip can't be downloaded.").font(.system(size: 14)).foregroundStyle(.secondary)
                Spacer(minLength: 0)
            } else {
                options.disabled(downloader.busy).opacity(downloader.busy ? 0.45 : 1)
                Spacer(minLength: 18)
                action
            }
        }
        .padding(20)
        .padding(.top, 10)  // clear of the sheet's grab handle
        .background(Color.white)
        .task { await loadSource() }
        .onDisappear { downloader.cancel() }
    }

    private var qualities: [DownloadQuality] {
        // 4K only when there's more than 1080p to keep.
        DownloadQuality.allCases.filter { $0 != .k4 || (source?.shortSide ?? 0) > 1080 }
    }

    private var hasLUT: Bool { source?.lut != nil }

    /// "Download", or "Download 1:22–1:28" for a part.
    private var title: String {
        guard let part else { return "Download" }
        return "Download \(PartBar.clock(part.lowerBound))–\(PartBar.clock(part.upperBound))"
    }

    private func label(_ q: DownloadQuality) -> String { q == .full && part != nil ? "Full size" : q.label }

    private var sourceLine: String {
        guard let s = source else { return loadFailed ? hit.name : "\(hit.name) · reading the original…" }
        var parts = [hit.name]
        if let w = s.width, let h = s.height { parts.append("\(w)×\(h)") }
        if let f = s.fps, f > 0 { parts.append(String(format: f.rounded() == f ? "%.0f fps" : "%.2f fps", f)) }
        if let b = s.size { parts.append(formatBytes(b)) }
        return parts.joined(separator: " · ")
    }

    private var options: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Quality").font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary).textCase(.uppercase)
                .padding(.bottom, 6)
            ForEach(qualities) { q in
                Button { quality = q } label: {
                    HStack(spacing: 12) {
                        VStack(alignment: .leading, spacing: 1) {
                            Text(label(q)).font(.system(size: 16)).foregroundStyle(.black.opacity(0.85))
                            if let d = detail(q) {
                                Text(d).font(.system(size: 12)).foregroundStyle(.secondary)
                            }
                        }
                        Spacer()
                        if quality == q {
                            Image(systemName: "checkmark").font(.system(size: 14, weight: .semibold))
                                .foregroundStyle(.black.opacity(0.7))
                        }
                    }
                    .padding(.vertical, 9)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                if q != qualities.last { Rectangle().fill(Color.black.opacity(0.06)).frame(height: 1) }
            }
            if hasLUT {
                Toggle(isOn: $lut) {
                    VStack(alignment: .leading, spacing: 1) {
                        Text("Apply LUT").font(.system(size: 16)).foregroundStyle(.black.opacity(0.85))
                        Text("Normal colours instead of the flat log picture").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
                .tint(.black.opacity(0.7))
                .padding(.top, 18)
            }
        }
    }

    private func detail(_ q: DownloadQuality) -> String? {
        let hdr = source?.hdr == true
        switch q {
        case .p720, .p1080:
            if let short = source?.shortSide, short <= Int(q.rawValue)! { return "Same size as the original" }
            return hdr ? "H.264 · HDR shown as SDR" : "H.264, smaller file"
        case .k4:
            return hdr ? "HEVC · HDR kept" : "HEVC"
        case .full:
            if part != nil { return "Original size, cut on the exact frames" }
            guard let s = source else { return "Original size and frame rate" }
            if s.passthrough == true && !(lut && hasLUT) {
                return "The original file" + (s.size.map { ", " + formatBytes($0) } ?? "")
            }
            return s.passthrough == true ? "Original size, HEVC" : "Original size, as .mp4"
        }
    }

    @ViewBuilder private var action: some View {
        switch downloader.state {
        case .idle, .failed:
            VStack(alignment: .leading, spacing: 10) {
                if case .failed(let msg) = downloader.state {
                    Label(msg, systemImage: "exclamationmark.triangle").font(.system(size: 13))
                        .foregroundStyle(.black.opacity(0.65)).fixedSize(horizontal: false, vertical: true)
                }
                Button(action: startDownload) {
                    Text(title).font(.system(size: 16, weight: .medium)).foregroundStyle(.white)
                        .frame(maxWidth: .infinity).padding(.vertical, 13)
                        .background(Color.black.opacity(0.85), in: RoundedRectangle(cornerRadius: 10))
                }
                .buttonStyle(.plain)
            }
        case .preparing(let p), .downloading(let p):
            let preparing = { if case .preparing = downloader.state { return true } else { return false } }()
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(preparing ? "Preparing on the Mac… \(Int(p * 100))%" : "Downloading… \(Int(p * 100))%")
                        .font(.system(size: 14).monospacedDigit()).foregroundStyle(.black.opacity(0.7))
                    Spacer()
                    Button("Cancel") { downloader.cancel() }
                        .font(.system(size: 14)).tint(.black.opacity(0.6))
                }
                ProgressView(value: p).tint(.black.opacity(0.7))
            }
            .padding(.bottom, 6)
        }
    }

    private func startDownload() {
        downloader.start(app: app, clip: hit.id, quality: quality, lut: lut && hasLUT, part: part) { file in
            Share.present(file)
        }
    }

    private func loadSource() async {
        let id = URLQueryItem(name: "id", value: hit.id)
        guard let (data, _) = try? await app.get("api/export/source", query: [id]),
              let s = try? JSONDecoder().decode(DownloadSource.self, from: data) else {
            loadFailed = true
            return
        }
        source = s
        #if DEBUG
        if let q = DebugLaunch.download, DebugLaunch.clip == hit.id, s.supported {
            quality = q
            lut = DebugLaunch.lut
            startDownload()
        }
        #endif
    }
}

/// The iPhone share sheet (Save Video, AirDrop, …) for a downloaded file, deleted afterwards.
enum Share {
    @MainActor static func present(_ file: URL) {
        guard let top = topController() else { return }
        let vc = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        vc.completionWithItemsHandler = { _, _, _, _ in
            try? FileManager.default.removeItem(at: file)
        }
        vc.popoverPresentationController?.sourceView = top.view
        top.present(vc, animated: true)
    }

    @MainActor private static func topController() -> UIViewController? {
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
            .first { $0.activationState == .foregroundActive } ?? UIApplication.shared.connectedScenes.first as? UIWindowScene
        var vc = scene?.windows.first { $0.isKeyWindow }?.rootViewController ?? scene?.windows.first?.rootViewController
        while let next = vc?.presentedViewController, !next.isBeingDismissed { vc = next }
        return vc
    }

    /// Files left from a share that never finished (the app was killed).
    static func cleanUp() {
        try? FileManager.default.removeItem(at: FileTransfer.folder)
    }
}

func formatBytes(_ n: Int64) -> String {
    ByteCountFormatter.string(fromByteCount: n, countStyle: .file)
}
