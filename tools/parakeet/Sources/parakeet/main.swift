// parakeet <audio.wav>: prints {"words": [{"w", "s", "e"}...]} (seconds) on stdout.
// parakeet diarize <audio.wav>: who speaks when, {"turns": [{"speaker", "s", "e", "q"}],
//   "speakers": {"<id>": [256 floats]}} (pyannote segmentation + WeSpeaker embeddings + VBx
//   clustering on Core ML: FluidAudio's offline diarizer; models fetched once, ~30 MB).
// The model is read from $PARAKEET_MODEL_DIR, else downloaded to Application Support (~600 MB).
// Long audio is fine: FluidAudio cuts it into overlapping chunks itself.
import FluidAudio
import Foundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

let args = CommandLine.arguments
if args.count == 3 && args[1] == "diarize" {
    do {
        let manager = OfflineDiarizerManager(config: .default)
        try await manager.prepareModels()
        let result = try await manager.process(URL(fileURLWithPath: args[2]))
        let turns = result.segments.map {
            ["speaker": $0.speakerId, "s": (Double($0.startTimeSeconds) * 100).rounded() / 100,
             "e": (Double($0.endTimeSeconds) * 100).rounded() / 100, "q": Double($0.qualityScore)] as [String: Any]
        }
        var speakers: [String: [Double]] = [:]
        for (id, v) in result.speakerDatabase ?? [:] { speakers[id] = v.map { (Double($0) * 1e4).rounded() / 1e4 } }
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: ["turns": turns, "speakers": speakers]))
        exit(0)
    } catch {
        fail("diarize: \(error)")
    }
}
guard args.count == 2 else { fail("usage: parakeet <audio.wav> | parakeet diarize <audio.wav>") }
let input = URL(fileURLWithPath: args[1])

let modelDir: URL = {
    if let dir = ProcessInfo.processInfo.environment["PARAKEET_MODEL_DIR"], !dir.isEmpty {
        return URL(fileURLWithPath: dir, isDirectory: true)
    }
    return FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Video Finder/models/parakeet-tdt-0.6b-v2", isDirectory: true)
}()

do {
    let models = try await AsrModels.downloadAndLoad(to: modelDir, version: .v2)
    let manager = AsrManager(config: .default)
    try await manager.loadModels(models)
    var state = TdtDecoderState.make()
    let result = try await manager.transcribe(input, decoderState: &state)
    let words = buildWordTimings(from: result.tokenTimings ?? []).map {
        ["w": $0.word, "s": ($0.startTime * 1000).rounded() / 1000, "e": ($0.endTime * 1000).rounded() / 1000] as [String: Any]
    }
    let data = try JSONSerialization.data(withJSONObject: ["words": words, "text": result.text])
    FileHandle.standardOutput.write(data)
} catch {
    fail("parakeet: \(error)")
}
