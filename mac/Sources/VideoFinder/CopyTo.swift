import AppKit
import SwiftUI

/// "Copy to…": copies a clip or photo's file into one folder the user picks once, then (if on) imports the
/// copy into a bin of the open DaVinci Resolve project ("Video Finder" by default). Folder,
/// bin and the Resolve switch are kept in UserDefaults, so they survive a quit or a reboot;
/// right-click the button to change them.
@MainActor
final class CopyTo: ObservableObject {
    static let shared = CopyTo()
    private static let key = "copyToFolder"
    static let defaultBin = "Video Finder"

    @Published private(set) var folder: URL? =
        UserDefaults.standard.string(forKey: CopyTo.key).map { URL(fileURLWithPath: $0, isDirectory: true) }

    @Published var resolveOn = UserDefaults.standard.object(forKey: "copyToResolve") as? Bool ?? true {
        didSet { UserDefaults.standard.set(resolveOn, forKey: "copyToResolve") }
    }
    @Published var resolveBin = UserDefaults.standard.string(forKey: "copyToResolveBin") ?? CopyTo.defaultBin {
        didSet { UserDefaults.standard.set(resolveBin, forKey: "copyToResolveBin") }
    }

    /// Asks for the Resolve bin ("Parent/Child").
    func chooseBin() {
        let alert = NSAlert()
        alert.messageText = "DaVinci Resolve Bin"
        alert.informativeText = "Copies go in this bin of the open project. Use / for a bin inside another."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = resolveBin
        alert.accessoryView = field
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = field
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let bin = field.stringValue.trimmingCharacters(in: .whitespaces)
        resolveBin = bin.isEmpty ? Self.defaultBin : bin
    }

    /// The folder's name for a button title ("Copy to Selects"), or nil before one is picked.
    var folderName: String? { folder?.lastPathComponent }

    /// Asks for the folder (starting in the current one) and remembers it. Nil when cancelled.
    @discardableResult
    func choose() -> URL? {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "Copy Here"
        panel.message = "Where should “Copy to” put the files?"
        if let folder { panel.directoryURL = folder }
        guard panel.runModal() == .OK, let url = panel.url else { return nil }
        folder = url
        UserDefaults.standard.set(url.path, forKey: Self.key)
        return url
    }

    /// Copies `file` into the folder, then into Resolve when that's on. `resolveError` is why
    /// Resolve didn't take it (nil when it did, or when it's off).
    func copy(_ file: URL, engine: Engine) async throws -> (dest: URL, resolveError: String?)? {
        guard let dest = try await copy(file) else { return nil }
        guard resolveOn else { return (dest, nil) }
        return (dest, await engine.addToResolve([dest], bin: resolveBin))
    }

    /// Copies `file` into the folder (asks for one first if none is set, or if it went missing,
    /// e.g. an unplugged drive). A file already there with the same name and size counts as copied;
    /// a different one with that name gets " 2", " 3"… Returns where it landed.
    func copy(_ file: URL) async throws -> URL? {
        var dir = folder
        if let d = dir, !Self.isFolder(d) { dir = nil }
        if dir == nil { dir = choose() }
        guard let dir else { return nil }
        return try await Task.detached(priority: .userInitiated) {
            try Self.copy(file, into: dir)
        }.value
    }

    nonisolated private static func isFolder(_ url: URL) -> Bool {
        var isDir: ObjCBool = false
        return FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir) && isDir.boolValue
    }

    nonisolated private static func copy(_ file: URL, into dir: URL) throws -> URL {
        let fm = FileManager.default
        let size = { (u: URL) in (try? fm.attributesOfItem(atPath: u.path)[.size] as? NSNumber)?.int64Value }
        let base = file.deletingPathExtension().lastPathComponent
        let ext = file.pathExtension
        var dest = dir.appendingPathComponent(file.lastPathComponent)
        var n = 2
        while fm.fileExists(atPath: dest.path) {
            if size(dest) == size(file) { return dest }  // already copied
            let name = ext.isEmpty ? "\(base) \(n)" : "\(base) \(n).\(ext)"
            dest = dir.appendingPathComponent(name)
            n += 1
        }
        try fm.copyItem(at: file, to: dest)
        return dest
    }
}

/// What a Copy to button shows while it works.
enum CopyToState: Equatable {
    case idle, copying, copied, failed
    case noResolve(String)  // copied, but Resolve didn't take it

    func title(_ folder: String?) -> String {
        switch self {
        case .idle: folder.map { "Copy to \($0)" } ?? "Copy to…"
        case .copying: "Copying…"
        case .copied: "Copied"
        case .failed: "Couldn't Copy"
        case .noResolve: "Copied, Not in Resolve"
        }
    }
}

/// Runs a copy and drives a button's state (back to idle after a moment).
@MainActor
func runCopyTo(_ file: URL, engine: Engine, state: Binding<CopyToState>) {
    guard state.wrappedValue != .copying else { return }
    state.wrappedValue = .copying
    Task {
        do {
            if let done = try await CopyTo.shared.copy(file, engine: engine) {
                state.wrappedValue = done.resolveError.map { .noResolve($0) } ?? .copied
            } else {
                state.wrappedValue = .idle
            }
        } catch {
            state.wrappedValue = .failed
        }
        guard state.wrappedValue != .idle else { return }
        let wait: Double = if case .noResolve = state.wrappedValue { 4 } else { 1.5 }
        try? await Task.sleep(for: .seconds(wait))
        state.wrappedValue = .idle
    }
}

/// The help text of a Copy to button: where it copies, and the Resolve error when there was one.
@MainActor
func copyToHelp(_ state: CopyToState) -> String {
    if case .noResolve(let why) = state { return "Copied, but DaVinci Resolve didn't take it: \(why)" }
    let c = CopyTo.shared
    guard let folder = c.folder else { return "Copy the file to a folder you choose (it's remembered)" }
    let resolve = c.resolveOn ? ", then add it to “\(c.resolveBin)” in DaVinci Resolve" : ""
    return "Copy the file to \(folder.path)\(resolve) (right-click to change)"
}

/// The right-click menu of a Copy to button: change the folder, or open it.
struct CopyToFolderMenu: View {
    @ObservedObject private var copyTo = CopyTo.shared

    var body: some View {
        Button(copyTo.folder == nil ? "Choose Folder…" : "Change Folder…") { copyTo.choose() }
        if let folder = copyTo.folder {
            Button("Show “\(folder.lastPathComponent)” in Finder") { NSWorkspace.shared.open(folder) }
        }
        Divider()
        Toggle("Also Add to DaVinci Resolve (\(copyTo.resolveBin))", isOn: $copyTo.resolveOn)
        Button("Change Resolve Bin…") { copyTo.chooseBin() }
    }
}

/// The clip page's tile: click copies to the folder, right-click changes it.
struct CopyToTile: View {
    @EnvironmentObject var engine: Engine
    let file: URL
    @ObservedObject private var copyTo = CopyTo.shared
    @State private var state = CopyToState.idle

    var body: some View {
        ActionTile(icon: icon, title: tileTitle) { runCopyTo(file, engine: engine, state: $state) }
            .help(copyToHelp(state))
            .contextMenu { CopyToFolderMenu() }
    }

    private var tileTitle: String {
        switch state {
        case .idle: "Copy to"
        case .noResolve: "No Resolve"
        default: state.title(nil)
        }
    }

    private var icon: String {
        switch state {
        case .idle: "folder.badge.plus"
        case .copying: "arrow.down.doc"
        case .copied: "checkmark"
        case .failed, .noResolve: "exclamationmark.triangle"
        }
    }
}

/// The photo page's button: click copies to the folder, right-click changes it.
struct CopyToButton: View {
    @EnvironmentObject var engine: Engine
    let file: URL
    @ObservedObject private var copyTo = CopyTo.shared
    @State private var state = CopyToState.idle

    var body: some View {
        Button(state.title(copyTo.folderName)) { runCopyTo(file, engine: engine, state: $state) }
            .help(copyToHelp(state))
            .contextMenu { CopyToFolderMenu() }
    }
}

/// Grid right-click menu items: copy to the saved folder, or pick another one and copy there.
struct CopyToMenuItems: View {
    @EnvironmentObject var engine: Engine
    let file: URL
    @ObservedObject private var copyTo = CopyTo.shared

    var body: some View {
        if let name = copyTo.folderName {
            Button("Copy to “\(name)”") { copyQuietly() }
        }
        Button(copyTo.folder == nil ? "Copy to Folder…" : "Copy to Another Folder…") {
            if copyTo.choose() != nil { copyQuietly() }
        }
    }

    private func copyQuietly() {
        let file = file, engine = engine
        Task {
            do {
                if let why = try await CopyTo.shared.copy(file, engine: engine)?.resolveError {
                    let alert = NSAlert()
                    alert.messageText = "Copied, but not added to DaVinci Resolve"
                    alert.informativeText = why
                    alert.runModal()
                }
            } catch {
                NSAlert(error: error).runModal()
            }
        }
    }
}
