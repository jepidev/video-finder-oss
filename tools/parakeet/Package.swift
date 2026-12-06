// swift-tools-version: 6.0
// bin/parakeet: English speech to words with NVIDIA's Parakeet TDT 0.6B v2 on Core ML.
// Licences: model CC BY 4.0 (NVIDIA, converted by FluidInference); FluidAudio Apache 2.0.
import PackageDescription

let package = Package(
    name: "parakeet",
    platforms: [.macOS(.v15)],
    dependencies: [
        // Pinned version (the model format follows it).
        .package(url: "https://github.com/FluidInference/FluidAudio.git", exact: "0.17.7"),
    ],
    targets: [
        .executableTarget(name: "parakeet", dependencies: [.product(name: "FluidAudio", package: "FluidAudio")]),
    ]
)
