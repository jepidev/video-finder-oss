// swift-tools-version: 6.0
// Video Finder: the native window. Search itself runs in the Python engine (vf/server.py),
// which the app starts in the background.
import PackageDescription

let package = Package(
    name: "VideoFinder",
    platforms: [.macOS(.v15)],
    targets: [
        .executableTarget(name: "VideoFinder", swiftSettings: [.swiftLanguageMode(.v5)]),
    ]
)
