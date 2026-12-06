import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// Settings → LUTs: which LUT turns each camera's log footage into normal colour. One row per
/// camera and log profile found in the library; the choice is saved by the engine as a rule in
/// luts/custom/luts.json (vf/luts.py), which Claude can also change (MCP set_lut). Files picked
/// with "Other…" are copied into luts/custom/.
struct LUTSettingsView: View {
    @EnvironmentObject var engine: Engine
    @State private var data: LUTSettingsData?
    @State private var error: String?
    @State private var busy = false

    private static let builtIn = "\u{1}builtin"
    private static let other = "\u{1}other"

    var body: some View {
        Section("LUTs") {
            if let data {
                if data.cameras.isEmpty {
                    Text("No clips analysed yet: cameras show up here once folders are indexed.")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                ForEach(data.cameras) { cam in
                    HStack(alignment: .firstTextBaseline) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(cam.camera.isEmpty ? "Unknown camera" : cam.camera)
                                .font(.system(size: 13, weight: .medium))
                            Text(detail(cam)).font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Picker("", selection: choice(cam, data)) {
                            Text("Built in (\(short(cam.builtin) ?? "none"))").tag(Self.builtIn)
                            Text("No LUT").tag("")
                            Divider()
                            ForEach(data.files, id: \.self) { Text(short($0) ?? $0).tag($0) }
                            Divider()
                            Text("Other…").tag(Self.other)
                        }
                        .labelsHidden()
                        .frame(maxWidth: 260)
                        .disabled(busy)
                    }
                }
            } else if error == nil {
                ProgressView().controlSize(.small)
            }
            if let error {
                Text(error).font(.system(size: 11)).foregroundStyle(.red)
            }
            HStack {
                Text("Log footage (S-Log, D-Log M, Apple Log…) plays, exports and shows its thumbnails through "
                     + "the LUT chosen here. Files you add are copied into luts/custom/. Claude can change these too.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                Spacer()
                if let dir = data?.dir {
                    Button("Show Folder") { NSWorkspace.shared.open(URL(fileURLWithPath: dir)) }
                }
            }
        }
        .task { await load() }
    }

    private func detail(_ c: LUTCamera) -> String {
        var s = "\(c.gamma.isEmpty ? "no log profile" : c.gamma) · \(c.clips) clip\(c.clips == 1 ? "" : "s")"
        s += " · now: \(short(c.lut) ?? "no LUT")"
        if c.baked { s += " · thumbnails have Sony's LUT built in" }
        return s
    }

    private func short(_ name: String?) -> String? {
        guard let name else { return nil }
        return ((name as NSString).lastPathComponent as NSString).deletingPathExtension
    }

    /// This row's rule (same camera and profile), or "Built in" when there is none.
    private func choice(_ cam: LUTCamera, _ d: LUTSettingsData) -> Binding<String> {
        let rule = d.rules.first { $0.camera.lowercased() == cam.camera.lowercased() && $0.gamma.lowercased() == cam.gamma.lowercased() }
        return Binding(
            get: { rule.map(\.lut) ?? Self.builtIn },
            set: { picked in
                Task {
                    switch picked {
                    case Self.builtIn: await set(cam, lut: nil)
                    case Self.other: if let name = await pickFile() { await set(cam, lut: name) }
                    default: await set(cam, lut: picked)
                    }
                }
            })
    }

    private func load() async {
        guard let raw = await engine.get("api/luts") else {
            error = "The search engine isn't answering yet."
            return
        }
        decode(raw)
    }

    private func set(_ cam: LUTCamera, lut: String?) async {
        busy = true
        defer { busy = false }
        // lut nil = back to built in (JSON null); "" = no LUT.
        let body: [String: Any] = ["camera": cam.camera, "gamma": cam.gamma, "lut": lut as Any? ?? NSNull()]
        if let raw = await send("api/luts", body) {
            engine.forgetLUTs()
            decode(raw)
        }
    }

    /// A .cube from anywhere, copied into luts/custom/ by the engine; its name there.
    private func pickFile() async -> String? {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [UTType(filenameExtension: "cube") ?? .data]
        panel.allowsMultipleSelection = false
        panel.prompt = "Use"
        panel.message = "A 3D LUT (.cube) that turns this camera's log footage into normal colour"
        guard panel.runModal() == .OK, let url = panel.url else { return nil }
        guard let raw = await send("api/luts/import", ["path": url.path]),
              let obj = try? JSONSerialization.jsonObject(with: raw) as? [String: Any] else { return nil }
        return obj["name"] as? String
    }

    /// POST, keeping the engine's error message for a refusal.
    private func send(_ path: String, _ body: [String: Any]) async -> Data? {
        var req = URLRequest(url: engine.base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (raw, resp) = try? await URLSession.shared.data(for: req) else {
            error = "The search engine didn't answer."
            return nil
        }
        if (resp as? HTTPURLResponse)?.statusCode == 200 { error = nil; return raw }
        let msg = (try? JSONSerialization.jsonObject(with: raw) as? [String: Any])?["error"] as? String
        error = msg ?? "The search engine refused the change."
        return nil
    }

    private func decode(_ raw: Data) {
        if let d = try? JSONDecoder().decode(LUTSettingsData.self, from: raw) {
            data = d
            error = nil
        } else {
            error = "Couldn't read the LUT settings."
        }
    }
}

struct LUTRule: Decodable { let camera: String; let gamma: String; let lut: String }

struct LUTCamera: Decodable, Identifiable {
    let camera: String
    let gamma: String
    let clips: Int
    let lut: String?
    let builtin: String?
    let baked: Bool
    var id: String { camera + "|" + gamma }
}

struct LUTSettingsData: Decodable {
    let rules: [LUTRule]
    let files: [String]
    let dir: String
    let cameras: [LUTCamera]
}
