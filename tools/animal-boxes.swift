// Apple Vision's animal finder: where the cats and dogs are in each picture.
// Usage: animal-boxes < list of image paths   -> one JSON line per picture:
//   {"file": path, "animals": [{"kind": "Cat", "conf": 0.9, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}]}
// Boxes are fractions of the picture, measured from the top left.
import Foundation
import Vision

while let line = readLine() {
    let path = line.trimmingCharacters(in: .whitespaces)
    if path.isEmpty { continue }
    let request = VNRecognizeAnimalsRequest()
    try? VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
    var animals: [[String: Any]] = []
    for o in request.results ?? [] {
        guard let label = o.labels.first else { continue }
        let b = o.boundingBox
        animals.append(["kind": label.identifier, "conf": label.confidence,
                        "x": b.minX, "y": 1 - b.maxY, "w": b.width, "h": b.height])
    }
    let data = try! JSONSerialization.data(withJSONObject: ["file": path, "animals": animals])
    print(String(data: data, encoding: .utf8)!)
    fflush(stdout)
}
