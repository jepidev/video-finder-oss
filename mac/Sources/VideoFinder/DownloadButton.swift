import AppKit
import SwiftUI

/// "Download": a smaller copy of the clip (H.264 1080p/720p, HEVC 4K), with or without its log
/// LUT, made by the engine (the iPhone's downloads, vf/export.py) and saved to ~/Downloads.
struct DownloadButton: View {
    @EnvironmentObject var engine: Engine
    let hit: Hit
    /// In / Out points set on the clip page: only that part is downloaded.
    var part: ClosedRange<Double>? = nil
    /// The clip page's icon tile instead of a plain menu button.
    var tile = false

    @State private var progress: Double?
    @State private var failed: String?
    @State private var picking = false

    /// The sizes offered (with and without the clip's LUT when it has one).
    private var options: [(label: String, q: String, lut: Bool)] {
        let sizes = [("1080", "1080p"), ("2160", "4K"), ("720", "720p")] + (part != nil ? [("full", "Full size")] : [])
        return sizes.flatMap { q, name in
            hit.lut != nil ? [("\(name) with LUT", q, true), ("\(name) without LUT", q, false)] : [(name, q, false)]
        }
    }

    var body: some View {
        if tile {
            if let progress {
                ActionTileLabel(icon: "arrow.down.circle", title: "\(Int(progress * 100))%")
            } else {
                ActionTile(icon: failed == nil ? (part == nil ? "arrow.down.circle" : "arrow.down.circle.dotted") : "exclamationmark.triangle",
                           title: part == nil ? "Download" : "Part") { picking = true }
                    .help(failed ?? (part == nil ? "A compressed copy in your Downloads folder"
                                                  : "Only \(InOutBar.clock(part!.lowerBound))–\(InOutBar.clock(part!.upperBound)), in your Downloads folder"))
                    .popover(isPresented: $picking, arrowEdge: .bottom) {
                        VStack(alignment: .leading, spacing: 2) {
                            ForEach(options, id: \.label) { o in
                                Button { picking = false; start(o.q, lut: o.lut) } label: {
                                    Text(o.label).frame(maxWidth: .infinity, alignment: .leading)
                                        .padding(.horizontal, 10).padding(.vertical, 5).contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(6)
                        .frame(minWidth: 180)
                    }
            }
        } else if let progress {
            Button("Downloading \(Int(progress * 100))%") {}.disabled(true)
        } else {
            Menu(failed == nil ? (part == nil ? "Download" : "Download \(InOutBar.clock(part!.lowerBound))–\(InOutBar.clock(part!.upperBound))") : "Download Failed") {
                choices
            }
            .fixedSize()
            .help(failed ?? (part == nil ? "A compressed copy in your Downloads folder"
                                          : "Only the part between your In and Out points, in your Downloads folder"))
        }
    }

    @ViewBuilder private var choices: some View {
        ForEach([("1080", "1080p"), ("2160", "4K"), ("720", "720p")] + (part != nil ? [("full", "Full size")] : []), id: \.0) { q, name in
            if hit.lut != nil {
                Button("\(name) with LUT") { start(q, lut: true) }
                Button("\(name) without LUT") { start(q, lut: false) }
                Divider()
            } else {
                Button(name) { start(q, lut: false) }
            }
        }
    }

    private func start(_ quality: String, lut: Bool) {
        failed = nil
        progress = 0
        Task {
            defer { progress = nil }
            guard var job = await engine.exportStart(hit.id, quality: quality, lut: lut, part: part), let id = job.job else {
                failed = "The engine didn't answer."; return
            }
            // Polling also keeps the job alive (the engine drops one nobody asks about).
            while job.state == "queued" || job.state == "running" {
                progress = job.progress ?? 0
                try? await Task.sleep(for: .milliseconds(500))
                guard let next = await engine.exportStatus(id) else { failed = "The engine stopped answering."; return }
                job = next
            }
            guard job.state == "done" else { failed = job.error ?? "It didn't work."; return }
            if engine.isRemote {
                // Made on the other Mac: bring the file over.
                let dest = Self.unique(FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
                    .appendingPathComponent(job.name ?? "\(hit.url.deletingPathExtension().lastPathComponent).mp4"))
                do {
                    try await engine.fetch("/export/\(id)", to: dest)
                    NSWorkspace.shared.activateFileViewerSelecting([dest])
                } catch {
                    failed = "The download didn't come through: \(error.localizedDescription)"
                }
                return
            }
            guard let file = job.file else { failed = job.error ?? "It didn't work."; return }
            let src = URL(fileURLWithPath: file)
            let dest = Self.unique(FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
                .appendingPathComponent(job.name ?? src.lastPathComponent))
            do {
                try FileManager.default.copyItem(at: src, to: dest)
                NSWorkspace.shared.activateFileViewerSelecting([dest])
            } catch {
                failed = error.localizedDescription
            }
        }
    }

    /// "name.mp4", or "name 2.mp4" if that's taken.
    private static func unique(_ url: URL) -> URL {
        var out = url, n = 2
        let stem = url.deletingPathExtension().lastPathComponent, ext = url.pathExtension
        while FileManager.default.fileExists(atPath: out.path) {
            out = url.deletingLastPathComponent().appendingPathComponent("\(stem) \(n).\(ext)"); n += 1
        }
        return out
    }
}
