import AVKit
import SwiftUI

/// The clip page's transcript: Transcribe → "This video is in French" (change it if it's wrong)
/// → the engine transcribes (English with Parakeet, anything else with Whisper) and saves it
/// next to the footage. Click a word to jump there; the pencil corrects a line.
@MainActor
final class TranscriptModel: ObservableObject {
    @Published var transcript: Transcript?
    @Published var summary: TranscriptSummary?
    @Published var summarizing = false
    @Published var summaryNote: String?      // no key / Claude's error
    @Published var job: TranscriptJob?
    @Published var languages: [TranscriptLanguage] = []
    @Published var waiting = false           // saved on this Mac, not in the folder's index yet
    @Published var picking = false           // the language card is showing
    @Published var chosen = "fr"
    @Published var confirmReplace = false    // Transcribe Again over hand corrections
    @Published var activeLine: Int?          // the line being heard
    @Published var editing: Int?
    @Published var saveFailed = false
    @Published var findSpeakers = true      // diarization with the transcription (a few seconds more)
    @Published var personNames: [String] = []

    private(set) var clipID = ""
    private weak var engine: Engine?
    private var poll: Task<Void, Never>?
    private weak var player: AVPlayer?
    private var observer: Any?

    var busy: Bool { job?.running == true }
    var hasNothing: Bool { transcript == nil && !busy && !picking }

    /// The language choices, with the detected one added when it isn't among them.
    var options: [TranscriptLanguage] {
        if let j = job, let code = j.language, !languages.contains(where: { $0.code == code }) {
            return languages + [TranscriptLanguage(code: code, name: j.name ?? code)]
        }
        return languages
    }

    func load(_ engine: Engine, id: String) async {
        poll?.cancel()
        self.engine = engine
        clipID = id
        transcript = nil; summary = nil; summaryNote = nil; summarizing = false
        job = nil; picking = false; editing = nil; activeLine = nil; saveFailed = false
        guard let info = await engine.transcript(id), clipID == id else { return }
        apply(info)
        if let j = info.job, j.running { follow() }
    }

    private func apply(_ info: TranscriptInfo) {
        transcript = info.transcript
        summary = info.summary
        languages = info.languages
        waiting = info.waiting ?? false
        // "idle" is the engine's placeholder for "no job": treating it as a job hid the Transcribe
        // button and left an empty Transcript section on every clip.
        if let j = info.job, j.state == "idle" || (transcript != nil && j.state == "done") { job = nil } else { job = info.job }
    }

    func detect() {
        guard let engine else { return }
        let id = clipID
        Task {
            guard let j = await engine.detectLanguage(id), clipID == id else { return }
            withAnimation(.easeOut(duration: 0.25)) { job = j }
            follow()
        }
    }

    func start(replace: Bool = false) {
        guard let engine else { return }
        let id = clipID, lang = chosen
        Task {
            switch await engine.startTranscript(id, language: lang, replace: replace, speakers: findSpeakers) {
            case .started(let j):
                guard clipID == id else { return }
                withAnimation(.easeOut(duration: 0.25)) { picking = false; job = j }
                follow()
            case .corrected: confirmReplace = true
            case .failed: job = TranscriptJob(state: "failed", language: lang, name: nil, engine: nil, confidence: nil,
                                              progress: nil, message: "The engine didn't answer.")
            }
        }
    }

    /// Transcribe again, maybe in another language.
    func redo() {
        chosen = transcript?.language ?? chosen
        job = nil
        withAnimation(.easeOut(duration: 0.25)) { picking = true }
    }

    func cancelPicking() {
        withAnimation(.easeOut(duration: 0.25)) { picking = false; if job?.state == "detected" { job = nil } }
    }

    /// Poll the engine while a job runs (detecting is seconds, transcribing a minute or more).
    private func follow() {
        poll?.cancel()
        let id = clipID
        poll = Task {
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                guard let engine, !Task.isCancelled, clipID == id,
                      let j = await engine.transcriptStatus(id), clipID == id else { return }
                if j.running { job = j; continue }
                if j.state == "detected" {
                    chosen = j.language ?? chosen
                    withAnimation(.easeOut(duration: 0.25)) { job = j; picking = true }
                } else if j.state == "done", let info = await engine.transcript(id), clipID == id {
                    withAnimation(.easeOut(duration: 0.35)) { apply(info); job = nil }
                } else {
                    withAnimation(.easeOut(duration: 0.25)) { job = j }
                }
                return
            }
        }
    }

    /// Claude reads the transcript and writes what it's about + topic tags (search uses them).
    func summarize() {
        guard let engine else { return }
        let id = clipID
        summarizing = true
        summaryNote = nil
        Task {
            let r = await engine.summarize(id)
            guard clipID == id else { return }
            summarizing = false
            switch r {
            case .done(let info): withAnimation(.easeOut(duration: 0.3)) { apply(info) }
            case .noKey: summaryNote = "Add your Claude API key in Settings to summarize."
            case .failed(let m): summaryNote = m
            }
        }
    }

    func nameSpeaker(_ speaker: String, _ name: String) {
        guard let engine else { return }
        let id = clipID
        Task {
            if let info = await engine.nameSpeaker(id, speaker: speaker, name: name), clipID == id { apply(info) }
        }
    }

    func loadNames() {
        guard personNames.isEmpty, let engine else { return }
        Task { personNames = await engine.personNames() }
    }

    func save(line: Int, text: String) {
        guard let engine else { return }
        let id = clipID
        Task {
            if let info = await engine.editTranscript(id, line: line, text: text), clipID == id {
                apply(info)
                saveFailed = false
                editing = nil
            } else {
                saveFailed = true
            }
        }
    }

    // MARK: the line being heard

    func attach(_ p: AVPlayer?) {
        if let observer, let player { player.removeTimeObserver(observer) }
        observer = nil
        player = p
        guard let p else { return }
        observer = p.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 4), queue: .main) { [weak self] t in
            MainActor.assumeIsolated { self?.heard(t.seconds) }
        }
    }

    private func heard(_ t: Double) {
        guard let lines = transcript?.segments, t.isFinite else { return }
        let i = lines.lastIndex { $0.s <= t + 0.05 }.flatMap { lines[$0].e + 0.5 >= t ? $0 : nil }
        if i != activeLine { activeLine = i }
    }

    func stop() {
        poll?.cancel()
        attach(nil)
    }
}

struct TranscriptSection: View {
    @ObservedObject var model: TranscriptModel
    let seek: (Double) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Transcript").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    .textCase(.uppercase)
                Spacer()
                if model.transcript != nil && !model.busy && !model.picking {
                    Button("Transcribe Again…") { model.redo() }
                        .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(.secondary)
                        .help("Transcribe this clip again, maybe in another language")
                }
            }
            if model.picking {
                languageCard(detected: model.job)
            } else if let j = model.job, j.running {
                progress(j)
            } else if let j = model.job, j.state == "silent" || j.state == "failed" {
                Text(j.message ?? "")
                    .font(.system(size: 12))
                    .foregroundStyle(j.state == "failed" ? Color.red : .secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if model.transcript != nil, !model.picking {
                summaryBlock
            }
            if let t = model.transcript, !model.picking {
                lines(t)
                Text(footer(t)).font(.system(size: 10)).foregroundStyle(.tertiary)
            }
            if model.saveFailed {
                Text("Couldn't save the correction.").font(.system(size: 11)).foregroundStyle(.red)
            }
        }
        .alert("Replace your corrections?", isPresented: $model.confirmReplace) {
            Button("Transcribe Again", role: .destructive) { model.start(replace: true) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This transcript has lines you corrected. Transcribing again starts over from what the model hears.")
        }
    }

    /// What it's about (Claude), above the lines; Summarize when there's none or it's out of date.
    @ViewBuilder private var summaryBlock: some View {
        if let s = model.summary {
            VStack(alignment: .leading, spacing: 6) {
                Text(s.text).font(.system(size: 13)).foregroundStyle(.primary.opacity(0.8))
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                if !s.tags.isEmpty {
                    FlowLayout(spacing: 5) { ForEach(s.tags, id: \.self) { Chip(text: $0) } }
                }
                if s.stale == true {
                    summarizeButton("Summarize Again", note: "Written before your last correction.")
                }
            }
            .transition(.opacity)
        } else {
            summarizeButton("Summarize", note: nil)
        }
        if let n = model.summaryNote {
            Text(n).font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }

    private func summarizeButton(_ title: String, note: String?) -> some View {
        HStack(spacing: 8) {
            Button(title) { model.summarize() }.controlSize(.small).disabled(model.summarizing)
                .help("Claude reads the transcript and writes what it's about, with topics for search")
            if model.summarizing { ProgressView().controlSize(.mini) }
            if let note { Text(note).font(.system(size: 11)).foregroundStyle(.tertiary) }
        }
    }

    private func languageCard(detected j: TranscriptJob?) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            if let j, j.state == "detected", let name = j.name {
                Text("This video is in \(name)").font(.system(size: 13, weight: .medium))
                if (j.confidence ?? 1) < 0.6 {
                    Text("Not sure about that one: pick another if it's wrong.")
                        .font(.system(size: 11)).foregroundStyle(.secondary)
                }
            } else {
                Text("Which language is spoken?").font(.system(size: 13, weight: .medium))
            }
            HStack(spacing: 8) {
                Picker("", selection: $model.chosen) {
                    ForEach(model.options, id: \.code) { Text($0.name).tag($0.code) }
                }
                .labelsHidden()
                .frame(width: 118)
                Button("Transcribe") { model.start() }
                    .keyboardShortcut(.defaultAction)
                Button("Cancel") { model.cancelPicking() }
                    .buttonStyle(.plain).foregroundStyle(.secondary)
            }
            .controlSize(.small)
            Toggle("Find who's talking", isOn: $model.findSpeakers)
                .toggleStyle(.checkbox).font(.system(size: 11))
                .help("Tell the voices apart (a few seconds more)")
            Text(model.chosen == "en" ? "With Parakeet (English)" : "With Whisper")
                .font(.system(size: 10)).foregroundStyle(.tertiary)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
        .transition(.opacity)
    }

    private func progress(_ j: TranscriptJob) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            if j.state == "detecting" {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.small)
                    Text("Listening for the language…").font(.system(size: 12)).foregroundStyle(.secondary)
                }
            } else {
                Text(j.state == "waiting" ? "Waiting for the other transcription…"
                     : "Transcribing in \(j.name ?? "")\(j.engine == "parakeet" ? " with Parakeet" : " with Whisper")…")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                ProgressView(value: j.engine == "whisper" ? (j.progress ?? 0) : nil)
                    .progressViewStyle(.linear).controlSize(.small)
            }
        }
        .transition(.opacity)
    }

    private func lines(_ t: Transcript) -> some View {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 6) {
                    ForEach(Array(t.segments.enumerated()), id: \.offset) { i, line in
                        if t.multiSpeaker, let sp = line.speaker, i == 0 || t.segments[i - 1].speaker != sp {
                            SpeakerLabel(id: sp, transcript: t, model: model)
                        }
                        LineRow(line: line, index: i, active: model.activeLine == i, model: model, seek: seek)
                    }
                }
                .padding(.trailing, 4)
            }
            .frame(maxHeight: 340)
            .fixedSize(horizontal: false, vertical: t.segments.count < 12)
            .transition(.opacity)
    }

    private func footer(_ t: Transcript) -> String {
        let lang = model.languages.first { $0.code == t.language }?.name ?? t.language
        let eng = t.engine == "parakeet" ? "Parakeet" : "Whisper"
        var s = "\(lang) · \(eng)"
        if t.edited == true { s += " · corrected" }
        if model.waiting { s += " · on this Mac until the folder is free" }
        return s
    }
}

/// One line: its time (click to play from there), its words (click one to jump to it), and on
/// hover a pencil to correct it.
private struct LineRow: View {
    let line: Transcript.Line
    let index: Int
    let active: Bool
    @ObservedObject var model: TranscriptModel
    let seek: (Double) -> Void

    @State private var hovering = false
    @State private var draft = ""
    @FocusState private var focused: Bool

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Button(timecode(line.s)) { seek(line.s) }
                .buttonStyle(.plain)
                .font(.system(size: 10).monospacedDigit())
                .foregroundStyle(active ? Color.accentColor : .secondary)
                .frame(width: 34, alignment: .leading)
            if model.editing == index {
                VStack(alignment: .trailing, spacing: 4) {
                    TextField("", text: $draft, axis: .vertical)
                        .textFieldStyle(.plain)
                        .font(.system(size: 13))
                        .focused($focused)
                        .padding(6)
                        .background(Color.black.opacity(0.045), in: RoundedRectangle(cornerRadius: 6))
                        .onSubmit { model.save(line: index, text: draft) }
                        .onExitCommand { model.editing = nil }
                    HStack(spacing: 10) {
                        Button("Cancel") { model.editing = nil }.buttonStyle(.plain).foregroundStyle(.secondary)
                        Button("Save") { model.save(line: index, text: draft) }.buttonStyle(.plain).foregroundStyle(Color.accentColor)
                    }
                    .font(.system(size: 11))
                }
                .onAppear { draft = line.text; focused = true }
            } else {
                Text(words)
                    .help(autoFixed.isEmpty ? "" : "Fixed automatically from your past corrections: " + autoFixed)
                    .font(.system(size: 13))
                    .foregroundStyle(.primary.opacity(active ? 1 : 0.78))
                    .tint(.primary)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .environment(\.openURL, OpenURLAction { url in
                        guard url.scheme == "vfseek", let t = Double(url.absoluteString.dropFirst("vfseek:".count)) else {
                            return .systemAction
                        }
                        seek(t)
                        return .handled
                    })
                Button { model.editing = index } label: {
                    Image(systemName: "pencil").font(.system(size: 10))
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .opacity(hovering ? 1 : 0)
                .help("Correct this line")
            }
        }
        .padding(.vertical, 1)
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .animation(.easeOut(duration: 0.15), value: hovering)
        .animation(.easeOut(duration: 0.2), value: active)
    }

    private var autoFixed: String {
        (line.words ?? []).compactMap { w in w.auto.map { "“\($0)” → “\(w.w)”" } }.joined(separator: ", ")
    }

    /// Each word a link to its moment (one Text, so it wraps like text).
    private var words: AttributedString {
        let ws = line.words?.isEmpty == false ? line.words! : [Transcript.Word(w: line.text, s: line.s, e: line.e)]
        var out = AttributedString()
        for (i, w) in ws.enumerated() {
            if i > 0 { out += AttributedString(" ") }
            var a = AttributedString(w.w)
            a.link = URL(string: "vfseek:\(w.s)")
            if w.auto != nil {  // fixed by a learned rule: dotted underline (hover shows nothing; the line's help says it)
                a.underlineStyle = Text.LineStyle(pattern: .dot, color: .secondary)
            }
            out += a
        }
        return out
    }

    private func timecode(_ t: Double) -> String {
        let s = Int(t.rounded(.down))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
                         : String(format: "%d:%02d", s / 60, s % 60)
    }
}

/// "Speaker 2" (or the name the user gave that voice) above the lines it says; click to name it.
private struct SpeakerLabel: View {
    let id: String
    let transcript: Transcript
    @ObservedObject var model: TranscriptModel
    @State private var typing = false
    @State private var draft = ""

    static let colors: [Color] = [.blue, .orange, .green, .purple, .pink, .teal, .brown, .indigo]
    var color: Color { Self.colors[max((Int(id.dropFirst()) ?? 1) - 1, 0) % Self.colors.count] }

    var body: some View {
        Menu {
            ForEach(model.personNames, id: \.self) { n in Button(n) { model.nameSpeaker(id, n) } }
            if !model.personNames.isEmpty { Divider() }
            Button("Other Name…") { draft = transcript.speakers?[id]?.name ?? ""; typing = true }
            if transcript.speakers?[id]?.name != nil {
                Button("Forget Name") { model.nameSpeaker(id, "") }
            }
        } label: {
            HStack(spacing: 5) {
                Circle().fill(color).frame(width: 7, height: 7)
                Text(transcript.speakerName(id)).font(.system(size: 11, weight: .semibold)).foregroundStyle(color)
            }
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        .padding(.top, 4)
        .help("Who is this? Name the voice")
        .onAppear { model.loadNames() }
        .alert("Who is \(transcript.speakerName(id))?", isPresented: $typing) {
            TextField("Name", text: $draft)
            Button("Save") { model.nameSpeaker(id, draft) }
            Button("Cancel", role: .cancel) {}
        }
    }
}
