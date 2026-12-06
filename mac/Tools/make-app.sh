#!/bin/sh
# Build "Video Finder.app" into mac/build/. The app starts the Python engine from this repo.
set -e
cd "$(dirname "$0")/.."
root="$(cd .. && pwd)"
swift build -c release --product VideoFinder
app="build/Video Finder.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp .build/release/VideoFinder "$app/Contents/MacOS/VideoFinder"
cp Resources/AppIcon.icns "$app/Contents/Resources/AppIcon.icns"  # Tools/make-icon.py draws it
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Video Finder</string>
  <key>CFBundleDisplayName</key><string>Video Finder</string>
  <key>CFBundleIdentifier</key><string>com.example.VideoFinder</string>
  <key>CFBundleExecutable</key><string>VideoFinder</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
  <key>VFRoot</key><string>$root</string>
  <key>NSLocalNetworkUsageDescription</key><string>Video Finder shares your footage with the Video Finder app on your iPhone.</string>
  <key>NSBonjourServices</key><array><string>_videofinder._tcp</string></array>
  <key>CFBundleURLTypes</key>
  <array><dict>
    <key>CFBundleURLName</key><string>com.example.VideoFinder</string>
    <key>CFBundleURLSchemes</key><array><string>videofinder</string></array>
  </dict></array>
</dict>
</plist>
PLIST
# A stable signature, so macOS remembers "Allow access to the network volume" across builds
# (an ad-hoc signature is new every build and asks again). VF_SIGN overrides; falls back to ad-hoc.
identity="${VF_SIGN:-$(security find-identity -v -p codesigning | grep -m1 -o '"Apple Development: [^"]*"' | tr -d '"')}"
codesign --force --sign "${identity:--}" "$app" >/dev/null
# So videofinder:// links find this build right away.
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$app" 2>/dev/null || true
echo "signed: ${identity:-ad-hoc}" >&2
echo "$app"
