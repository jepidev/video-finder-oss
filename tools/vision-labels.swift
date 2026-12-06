// Apple Vision on every frame: scene labels (~1300 classes), on-screen text, face count.
// Runs on the Neural Engine, no model download.
// Usage: vision-labels <frames dir>...   -> writes labels.json in each dir (skips dirs that have one)
import Foundation
import Vision

struct FrameLabels: Codable {
    let file: String
    let labels: [String: Float]   // label -> confidence, only the confident ones
    let text: [String]
    let faces: Int
}

func analyze(_ url: URL) -> FrameLabels? {
    let classify = VNClassifyImageRequest()
    let text = VNRecognizeTextRequest()
    text.recognitionLevel = .accurate
    text.usesLanguageCorrection = true
    let faces = VNDetectFaceRectanglesRequest()
    let handler = VNImageRequestHandler(url: url)
    do { try handler.perform([classify, text, faces]) } catch { return nil }

    var labels: [String: Float] = [:]
    for obs in classify.results ?? [] where obs.confidence >= 0.3 {
        // Apple's taxonomy is a tree; this keeps labels with a sensible precision/recall trade-off.
        if obs.hasMinimumPrecision(0.1, forRecall: 0.8) {
            labels[obs.identifier] = (obs.confidence * 1000).rounded() / 1000
        }
    }
    let words = (text.results ?? []).compactMap { $0.topCandidates(1).first }
        .filter { $0.confidence > 0.5 && $0.string.count >= 2 }
        .map { $0.string }
    return FrameLabels(file: url.lastPathComponent, labels: labels, text: words,
                       faces: faces.results?.count ?? 0)
}

let enc = JSONEncoder()
enc.outputFormatting = [.sortedKeys]
for dir in CommandLine.arguments.dropFirst() {
    let dirURL = URL(fileURLWithPath: dir)
    let out = dirURL.appendingPathComponent("labels.json")
    if FileManager.default.fileExists(atPath: out.path) { continue }
    let files = ((try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [])
        .filter { $0.hasSuffix(".jpg") }.sorted()
    var results = [FrameLabels?](repeating: nil, count: files.count)
    DispatchQueue.concurrentPerform(iterations: files.count) { i in
        results[i] = analyze(dirURL.appendingPathComponent(files[i]))
    }
    try enc.encode(results.compactMap { $0 }).write(to: out)
    print("\(dirURL.lastPathComponent): \(files.count) frames")
}
