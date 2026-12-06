// Apple's built-in sound classifier (~300 sounds) on a clip's audio, on-device.
// Usage: sound-labels <frames dir>...   reads audio.wav, writes sounds.json (skips dirs that have one)
//        sound-labels --list            prints every sound it knows
import AVFoundation
import Foundation
import SoundAnalysis

struct Window: Codable {
    let start: Double
    let end: Double
    let labels: [String: Float]
}

final class Collector: NSObject, SNResultsObserving {
    var windows: [Window] = []
    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let r = result as? SNClassificationResult else { return }
        var labels: [String: Float] = [:]
        for c in r.classifications where c.confidence >= 0.3 {
            labels[c.identifier] = Float((c.confidence * 1000).rounded() / 1000)
        }
        windows.append(Window(start: r.timeRange.start.seconds,
                              end: r.timeRange.end.seconds, labels: labels))
    }
}

let args = Array(CommandLine.arguments.dropFirst())
if args.first == "--list" {
    let req = try SNClassifySoundRequest(classifierIdentifier: .version1)
    print(req.knownClassifications.sorted().joined(separator: "\n"))
    exit(0)
}

let enc = JSONEncoder()
enc.outputFormatting = [.sortedKeys]
for dir in args {
    let d = URL(fileURLWithPath: dir)
    let wav = d.appendingPathComponent("audio.wav")
    let out = d.appendingPathComponent("sounds.json")
    guard FileManager.default.fileExists(atPath: wav.path),
          !FileManager.default.fileExists(atPath: out.path) else { continue }
    do {
        let req = try SNClassifySoundRequest(classifierIdentifier: .version1)
        req.windowDuration = CMTime(seconds: 3, preferredTimescale: 48000)
        req.overlapFactor = 0.5  // a result every 1.5 s
        let analyzer = try SNAudioFileAnalyzer(url: wav)
        let collector = Collector()
        try analyzer.add(req, withObserver: collector)
        analyzer.analyze()
        try enc.encode(collector.windows).write(to: out)
        print("\(d.lastPathComponent): \(collector.windows.count) windows")
    } catch {
        print("\(d.lastPathComponent): FAILED \(error)")
    }
}
