import AppKit
import ServiceManagement
import SwiftUI

/// Video Finder → Settings… (⌘,): which folders are in the library, and running the analysis.
struct SettingsView: View {
    @ObservedObject var analyzer: Analyzer
    @ObservedObject var phone: PhoneShare
    @EnvironmentObject var engine: Engine
    @State private var openAtLogin = SMAppService.mainApp.status == .enabled
    @State private var loginError: String?

    var body: some View {
        Form {
            LibrarySourceSection()
            if engine.isRemote {
                Section {
                    Text("Library folders, analysis and iPhone sharing are handled by \(engine.remote?.name ?? "the other Mac") "
                         + "while this Mac uses its library.")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                    LabeledContent("Connection", value: engine.engineState).font(.system(size: 12))
                }
            } else {
            Section("Library folders") {
                if analyzer.roots.isEmpty {
                    Text("No folders yet.").foregroundStyle(.secondary)
                }
                ForEach(analyzer.roots) { root in
                    HStack(alignment: .firstTextBaseline) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text((root.path as NSString).lastPathComponent).font(.system(size: 13, weight: .medium))
                            Text(summary(root)).font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button {
                            Task { await analyzer.remove(root.path) }
                        } label: { Image(systemName: "minus.circle") }
                        .buttonStyle(.borderless)
                        .help("Remove from the library (its analysis stays next to the footage)")
                        .disabled(analyzer.running)
                    }
                }
                Button("Add Folder…") { pick() }
                    .disabled(analyzer.running)
            }

            Section("Analysis") {
                HStack {
                    Text(analyzer.status).font(.system(size: 12)).lineLimit(2)
                    Spacer()
                    if analyzer.running {
                        Button("Pause") { analyzer.pause() }
                    } else {
                        Button("Start") { analyzer.start() }.keyboardShortcut(.defaultAction)
                    }
                }
                if analyzer.running {
                    if let f = analyzer.fraction { ProgressView(value: f) } else { ProgressView().controlSize(.small) }
                }
                Toggle("Keep the Mac awake while analyzing", isOn: $analyzer.keepAwake)
            }

            Section("Schedule") {
                Toggle("Analyze every night", isOn: $analyzer.scheduleOn)
                if analyzer.scheduleOn {
                    DatePicker("From", selection: time($analyzer.scheduleStart), displayedComponents: .hourAndMinute)
                    DatePicker("Until", selection: time($analyzer.scheduleEnd), displayedComponents: .hourAndMinute)
                }
                Text(analyzer.scheduleOn
                     ? "Starts at \(Schedule.label(analyzer.scheduleStart)) with new footage and anything unfinished, and pauses at "
                       + "\(Schedule.label(analyzer.scheduleEnd)). The app has to be open (closing the window keeps it running) "
                       + "and the Mac awake at the start time."
                     : "Run the analysis at night only, every night, so new footage is ready in the morning.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }

            LUTSettingsView()
            PhoneShareSection(phone: phone)
            }
            ClaudeKeyView()

            Section {
                // Always offered: a Mac that serves the iPhone or another Mac (or analyzes at night)
                // has Video Finder open from the moment someone logs in.
                Toggle("Open Video Finder at login", isOn: $openAtLogin)
                    .onChange(of: openAtLogin) { setOpenAtLogin(openAtLogin) }
                if let loginError {
                    Text(loginError).font(.system(size: 11)).foregroundStyle(.red)
                }
                LabeledContent("Search engine", value: engine.engineState).font(.system(size: 12))
                Text("Pausing or quitting keeps everything done so far; Start continues from the clip it stopped on. "
                     + "Folders another Mac already analyzed load in minutes.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(width: 560, height: 680)
        .task { await analyzer.refresh() }
    }

    private func summary(_ r: LibraryRoot) -> String {
        if r.pending { return r.online ? "Waiting for the search engine…" : "Not connected" }
        if !r.online && r.clips == 0 { return "Not connected" }
        if r.clips == 0 { return "Not analyzed yet · \(r.path)" }
        let described = r.clips > 0 ? Int((Double(r.described) / Double(r.clips) * 100).rounded()) : 0
        return "\(r.clips) clips · \(String(format: "%.1f", r.hours)) h · \(described)% described"
            + (r.online ? "" : " · not connected")
    }

    /// A minutes-after-midnight setting as a Date for the time picker.
    private func time(_ minutes: Binding<Int>) -> Binding<Date> {
        Binding(
            get: { Calendar.current.date(bySettingHour: minutes.wrappedValue / 60, minute: minutes.wrappedValue % 60,
                                         second: 0, of: Date()) ?? Date() },
            set: { d in
                let c = Calendar.current.dateComponents([.hour, .minute], from: d)
                minutes.wrappedValue = (c.hour ?? 0) * 60 + (c.minute ?? 0)
            })
    }

    private func setOpenAtLogin(_ on: Bool) {
        do {
            if on { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
            loginError = nil
        } catch {
            loginError = "Couldn't change it: \(error.localizedDescription)"
        }
        openAtLogin = SMAppService.mainApp.status == .enabled
    }

    private func pick() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        panel.prompt = "Add"
        panel.message = "Folders with footage (subfolders included)"
        guard panel.runModal() == .OK else { return }
        Task { for url in panel.urls { await analyzer.add(url) } }
    }
}
