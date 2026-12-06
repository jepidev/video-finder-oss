#!/bin/sh
# Set up Video Finder on a Mac (Apple Silicon, macOS 15+): tools, Python packages (same versions
# as everywhere else, so analyses from different Macs can be mixed), the two Swift tools, the
# models (~10 GB) and the app. Safe to run again: it only does what's missing.
#
#   sh setup.sh
set -e
cd "$(dirname "$0")"
# Homebrew isn't on the PATH in every shell (SSH, apps): add its usual places.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "1/5 Tools"
command -v brew >/dev/null || { echo "Homebrew is needed first: https://brew.sh"; exit 1; }
xcode-select -p >/dev/null 2>&1 || { echo "Apple's command line tools are needed first: run  xcode-select --install"; exit 1; }
command -v ffmpeg >/dev/null || brew install ffmpeg
command -v whisper-cli >/dev/null || brew install whisper-cpp  # transcripts (clip page)
command -v exiftool >/dev/null || brew install exiftool  # where footage was shot (vf/places.py)
PY=$(command -v python3.11 || true)
if [ -z "$PY" ]; then brew install python@3.11; PY="$(brew --prefix python@3.11)/bin/python3.11"; fi

echo "2/5 Python packages (a few minutes the first time)"
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
[ -x .venv/bin/python ] || { echo "The Python environment wasn't created in $(pwd)/.venv"; exit 1; }
.venv/bin/python -c "import torch, open_clip, mlx_vlm" || { echo "Python packages didn't install"; exit 1; }

echo "3/5 Picture and sound labelers (Apple Vision / SoundAnalysis), Parakeet"
mkdir -p bin
swiftc -O tools/vision-labels.swift -o bin/vision-labels
swiftc -O tools/sound-labels.swift -o bin/sound-labels
swiftc -O tools/photo-thumbs.swift -o bin/photo-thumbs
# Parakeet (English transcripts on the clip page): Swift package, FluidAudio fetched the first time.
(cd tools/parakeet && swift build -c release -q) && cp tools/parakeet/.build/release/parakeet bin/parakeet

echo "4/5 Models (~10 GB the first time)"
.venv/bin/python -m vf.prefetch
# Whisper for transcripts (non-English); Parakeet fetches its own model the first time.
W="$HOME/whisper-models/ggml-large-v3-turbo.bin"
if [ ! -f "$W" ]; then
  mkdir -p "$(dirname "$W")"
  curl -fL -o "$W.part" https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin && mv "$W.part" "$W"
fi

echo "5/5 App"
mac/Tools/make-app.sh
if [ -z "$NO_INSTALL" ]; then
  if cp -R "mac/build/Video Finder.app" /Applications/ 2>/dev/null; then echo "Installed in /Applications"
  else echo "The app is in mac/build/ (couldn't copy it to /Applications)"; fi
fi
echo "Keep this folder where it is ($(pwd)): the app runs its search engine from here."
echo
echo "Done. Open Video Finder, then Video Finder > Settings… > Add Folder… and Start."
