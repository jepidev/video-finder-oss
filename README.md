# Video Finder

Search your own photo and video library on a Mac the way you remember it: *"drone over a lake at
sunset"*, *"the sound of rain"*, *"Alex at the beach"*, *"where I talk about the road trip"*,
*"sony june 2025 long"*. Everything is analysed and searched on your Mac. Nothing is uploaded,
except the optional Claude features, which use your own API key.

> **Setting this up with Claude?** Open the repo in Claude Code and say *"set up Video Finder
> for me"*. [`CLAUDE.md`](CLAUDE.md) gives Claude the setup steps, checks and fixes.

---

## What it does

- **Search by picture.** SigLIP 2 embeds a frame at every scene change (at least one every
  10 s), so a sentence finds the moment, not just the clip.
- **Search by sound.** CLAP embeds the audio ("dog barking", "applause"), and Apple's
  SoundAnalysis adds sound tags.
- **Search by words.** A local vision-language model (Qwen3-VL, on Apple's MLX) writes short
  descriptions of each shot. Apple Vision adds labels and reads text in the picture.
- **Search by what's said.** Clips are transcribed on demand: Whisper for French and other
  languages, Parakeet for English. Search finds exact words (`"on va au garage"` in quotes) or
  topics (`where I talk about …`). Your corrections teach it the words it keeps getting wrong.
- **People.** Faces are found and grouped across the whole library (insightface). Name a group
  and the name works as a search word. Voices in transcripts can be named too.
- **Cats.** Cats are found and sorted by individual.
- **Places.** Places come from GPS (exiftool). Clips without GPS get a guess from the same day.
  There is a map, and searches like `in Paris` or `within 20 km of …` work.
- **Filters.** Dates (`summer 2025`, `June 4`, `2024`), cameras (`sony`, `dji`, `iphone`,
  `drone`, `360`), shoot folders (`in:2025-06-04-park-day`), favorites, length, photos or videos
  only, and your own keywords.
- **Multi-camera shoots.** Clips filmed together are synced by sound, so you can see the same
  moment from every angle.
- **Playback and export.** Log footage (Sony S-Log, DJI D-Log M, Apple Log) plays and exports
  through a LUT, chosen per camera in Settings → LUTs (your own `.cube` files too). Clips can be
  sent into an open DaVinci Resolve project.
- **Duplicates, a "hide" rule** (for example one camera over some days), **a Bin** instead of
  deleting.
- **Optional extras:**
  - An iPhone app that searches and streams your Mac's library over your home network or
    Tailscale, and can back the phone's Photos up into the library.
  - A Claude MCP server, so Claude can search your footage and show you clips.
  - A tiny NAS helper that makes folder listings fast.

## How it works

```
 Video Finder.app (SwiftUI, mac/)
   ├── starts the engine:  .venv/bin/python -m vf.server 8766   (http://127.0.0.1:8766)
   ├── runs the analysis:  .venv/bin/python -m vf.<step> <folders…>   one step at a time
   └── optional phone server on :8767 (iPhone app, other Macs), token-protected, Bonjour

 Your footage folders (local disk, external drive or NAS over SMB)
   └── each folder gets .videofinder.db   ← everything known about its clips
       library root gets .videofinder-people.json, -places.json, -hidden.json, …
```

**The index lives next to the footage.** Each folder gets one hidden SQLite file,
`.videofinder.db`, holding frames, thumbnails, labels, descriptions, vectors and faces. File names
are relative, so a drive or NAS can be mounted elsewhere or read by another Mac. On a NAS the
database is never opened over SMB: it is copied to a local cache, built there, and put back with
one rename. A `.videofinder.lock` file stops two Macs from working on one folder at once.

**The library root** is the folder above your year folders (for example `Photos/` for
`Photos/2024`, `Photos/2025`). It holds the files shared by the whole library:

| File | What |
|---|---|
| `.videofinder-people.json` | face groups, names, merges, "not this person" |
| `.videofinder-places.json`, `-outlines.json` | places, your fixes, map outlines |
| `.videofinder-hidden.json` | hide rules |
| `.videofinder-pets.json` | cats |
| `.videofinder-corrections.jsonl`, `-correction-rules.json` | transcript corrections and the rules learned from them |
| `.videofinder-user.json` (per folder) | your keywords and favorites (separate, so re-indexing never touches them) |

**On your Mac:** `~/Library/Application Support/Video Finder/` holds `roots.json` (your library
folders), `cache/` (local copies of the indexes), `engine.log`, `analyze.log`, `progress.json`
and `nas.json` (optional). The Claude API key is kept in the login Keychain.

### The analysis

The app runs these steps folder by folder. Year folders (`2026`, `2025`, …) go newest first,
each through all the steps, so recent footage is searchable soonest. Other folders come after.

| Step | What it does |
|---|---|
| `vf.index` | finds clips, reads metadata (date, camera, log profile), extracts frames, thumbnails, Apple Vision labels, sound tags, SigLIP 2 and CLAP vectors |
| `vf.caption` | Qwen3-VL describes one frame per shot |
| `vf.screens` | describes what's happening in screen recordings |
| `vf.faces --pass 1` / `group` | finds faces on the saved thumbnails, groups them into people |
| `vf.photos`, `vf.photolook` | the same for photos: vectors, faces, then descriptions |
| `vf.faces --pass 2` | re-reads unclear faces at full resolution |
| `vf.dupes`, `vf.places`, `vf.pets` | duplicates, GPS places, cats |

Every step can be paused (the Pause button, or closing the app) and picks up where it left off.
The first analysis of a large library takes days, which is why there is a nightly schedule
(Settings → Schedule). Rough speed: ~3 s per described frame on Apple Silicon.

## Requirements

| | |
|---|---|
| Mac | Apple Silicon (M1 or later), macOS 15+ |
| Disk | ~10 GB for models, plus room for the indexes (small thumbnails and vectors next to the footage) |
| Tools | [Homebrew](https://brew.sh), Apple's command line tools (`xcode-select --install`) |
| Optional | Xcode + [XcodeGen](https://github.com/yonaskolb/XcodeGen) (iPhone app), DaVinci Resolve (send to timeline), an [Anthropic API key](https://console.anthropic.com/settings/keys) (Ask, summaries), Docker on your NAS (NAS helper) |

No paid Apple Developer account is needed for the Mac app.

## Setup

```sh
git clone <this repo> ~/Documents/git/video-finder
cd ~/Documents/git/video-finder
sh setup.sh
```

`setup.sh` is safe to run again; it only does what's missing:

1. **Tools:** ffmpeg, whisper-cpp, exiftool and Python 3.11 (Homebrew).
2. **Python:** `.venv` with the exact package versions from `requirements.txt` (PyTorch, MLX,
   open_clip, insightface, …). This takes a few minutes.
3. **Swift helpers** in `bin/`: `vision-labels`, `sound-labels`, `photo-thumbs`, `parakeet`.
4. **Models (~10 GB):** SigLIP 2, CLAP and Qwen3-VL from Hugging Face, plus Whisper
   large-v3-turbo in `~/whisper-models/`. insightface and Parakeet fetch theirs on first use.
5. **The app:** builds `Video Finder.app` and copies it to `/Applications`. Set `NO_INSTALL=1`
   to leave it in `mac/build/`.

The app runs the engine from this folder (its path is written into the app), so **keep the repo
where it is**. If you move it, run `sh setup.sh` again.

### First run

1. Open **Video Finder**. The status line says when the engine is ready (a few seconds; the
   first start loads models).
2. **Settings… → Library folders → Add Folder…** Add your year folders (`…/Photos/2025`,
   `…/Photos/2024`, …) or any folder of footage.
3. **Start**, or turn on **Analyze every night** with **Keep the Mac awake**. Folders become
   searchable as each step finishes.
4. Search. Click a result to open its page: playback, transcript, people, place, export.

### How to organise footage (recommended, not required)

```
Photos/                      ← library root (people, places, hidden… files go here)
  2025/
    2025-06-04-park-day/     ← a "shoot": date + topic, both become search words
      camera-a/  camera-b/   ← any subfolders, e.g. one per camera
    2025-07-01-lake-trip/
  2024/
  Stock footage/             ← non-year folders work too (analysed after the years)
```

Year folders control the analysis order. Shoot folders named `YYYY-MM-DD-topic` give dates and
search words for free. Folders that start with `.` and camera `Proxy/` folders are skipped.

## Configuration

Most settings are in the app (**Settings…**). Everything else is optional.

| What | Where | Notes |
|---|---|---|
| Library folders | Settings → Library folders | stored in `~/Library/Application Support/Video Finder/roots.json` |
| Nightly analysis | Settings → Schedule | default 23:00–09:00; the app must be open |
| Claude API key | Settings → Claude | login Keychain; `ANTHROPIC_API_KEY` is the fallback. Used for **Ask Claude** (smart search from the iPhone app, with Claude Haiku; sends clip descriptions, transcripts and small thumbnail sheets) and **Summarize** on a clip's transcript |
| iPhone / other Macs | Settings → iPhone → Share with iPhone | phone server on port 8767, pairing code; see `docs/PHONE-API.md` |
| Another Mac's library | Settings → Library | use a Mac that holds the library through its phone server (home network or Tailscale) |
| Log LUTs | Settings → LUTs | which LUT each camera / log profile gets; add your own `.cube` files (copied into `luts/custom/`, rules in `luts/custom/luts.json`). Sony and DJI LUTs aren't included: see `luts/README.md` |
| NAS helper | `~/Library/Application Support/Video Finder/nas.json` | `{"url": "http://<nas>:8790", "mount": "/Volumes/<share>/Photos", "token": "<optional>"}`; see below |
| iPhone backup folder | `defaults write <app id> phoneBackupRoot /Volumes/…/Photos` | where phone photos land; `VF_BACKUP_ROOT` overrides |

Environment variables (for development or unusual setups):

| Variable | Default | Effect |
|---|---|---|
| `VF_ROOT` | path baked into the app | repo folder the app runs the engine from |
| `VF_PORT` | `8766` | engine port the app uses |
| `VF_CACHE_DIR` | `~/Library/Application Support/Video Finder/cache` | local index cache |
| `VF_PEOPLE_DIR` | library root | where the people file lives |
| `VF_CORRECTIONS_DIR` | library root | where transcript corrections live |
| `VF_WHISPER_MODEL` | `~/whisper-models/ggml-large-v3-turbo.bin` | Whisper model file |
| `VF_PARAKEET` | `bin/parakeet` | Parakeet binary (English transcripts) |
| `PARAKEET_MODEL_DIR` | Application Support | Parakeet model folder |
| `VF_FACES_CPU` | off | run face models on CPU instead of Core ML |
| `VF_EXPORT_DIR`, `VF_STREAM_DIR` | Application Support | export and streaming work folders |
| `VF_REMOTE` | – | `host:port:code`: use another Mac's library (testing) |
| `ANTHROPIC_API_KEY` | – | fallback when no key is in the Keychain |

### Optional: Claude (MCP server)

Claude can search your library, look at frames, read transcripts, sync cameras and open clips
in the app:

```sh
claude mcp add --scope user video-finder -- "$PWD/.venv/bin/python" -m vf.mcp_server
```

It uses the same engine as the app (it starts it if the app is closed). Its tools include
`search_footage`, `clip_details`, `clip_frames`, `transcript`, `transcribe`, `people`,
`open_in_app`, `show_in_app`, `same_moment`, `lut_settings` and the `sync_*` tools. Tools that
change things (`refine_keywords`, `set_lut`, `sync_clips`, `sync_camera`) are meant to be used only
after you approve.

### Optional: iPhone app

```sh
brew install xcodegen
cd ios && xcodegen && open VideoFinder.xcodeproj
```

Pick your team under Signing & Capabilities and change the bundle id
(`com.example.videofinder.ios`) to your own. A free Apple ID works, but the app must be
reinstalled every 7 days; a paid account makes it a year. On the Mac, turn on **Settings →
iPhone → Share with iPhone**; in the app, pick the Mac and type its code or scan its QR code. Remote access outside home works
through [Tailscale](https://tailscale.com) (raw `100.x` addresses).

### Optional: NAS helper

If the library is on a NAS, walking it over SMB is slow. `nas-helper/` is a read-only Docker
service that lists folders from the NAS's own disks:

```sh
# on the NAS: edit nas-helper/compose.yaml (the /path/to/Photos volume), then
docker compose up -d --build
```

Then create `~/Library/Application Support/Video Finder/nas.json` on each Mac (see
Configuration). If the helper is down, everything falls back to normal folder walks.

### Optional: DaVinci Resolve

"Copy to…" with its Resolve switch on, and "send to timeline", need Resolve running with **Preferences → System → General →
External scripting using: Local**. Clips go into a bin (default `Video Finder`) of the open
project, with the camera's LUT copied to Resolve's LUT folder.

## Development

```sh
.venv/bin/python -m vf.server 8765          # engine alone; http://localhost:8765 has a basic web UI
.venv/bin/python -m vf.index /path/folder   # one step on one folder
mac/Tools/make-app.sh                       # rebuild the app (Swift Package in mac/)
.venv/bin/python -m unittest tests.test_ask tests.test_export tests.test_faces tests.test_filters \
  tests.test_luts tests.test_montage tests.test_parts tests.test_stream tests.test_transcripts
```

`tests.test_transcripts…test_claude_summary` calls the Claude API and fails without a valid key.

| Folder | What |
|---|---|
| `vf/` | Python engine: `server.py` (HTTP API and search), `index.py`, `caption.py`, `faces.py`, `transcribe.py`, `mcp_server.py`, … |
| `mac/` | the Mac app (SwiftUI, Swift Package) and `Tools/make-app.sh` |
| `ios/` | the iPhone app (XcodeGen `project.yml`) |
| `tools/` | Swift helpers built by `setup.sh`, LUT generators, model experiments |
| `nas-helper/` | Docker folder-listing service |
| `docs/PHONE-API.md` | the phone server's API |

## Faces, in detail

`python -m vf.faces [<root>...] [--pass 1|2|group|all]`

- **Pass 1** reads the 512 px thumbnails already in each folder's index (no video decoding).
  SCRFD finds the faces and ArcFace makes a 512-number fingerprint (insightface `buffalo_l`,
  onnxruntime with Core ML: ~15 ms a frame). Frames labelled "people" with no upright face are
  also tried sideways and upside down.
- A face **needs a closer look** when its box is under 50 px, its score is under 0.70, it's
  blurry, turned too far or its fingerprint is weak.
- **Pass 2** opens each clip once, reads those moments at full size through the camera's LUT and
  finds the face again. Insta360 clips are skipped.
- **group** clusters faces into people (per-clip appearances first, then average linkage on
  cosine distance). A group needs 4+ faces from 2+ clips. Existing groups keep their ids and
  names.

## Privacy

Your footage, indexes, faces and transcripts stay on your disks. Network use:

- Model downloads (Hugging Face, once).
- Map outlines from OpenStreetMap Nominatim, when you search a place.
- Apple's geocoder for place names.
- Claude API calls, only when you use Ask Claude or Summarize.
- Your own iPhone or other Mac, if you pair them.

## License

[PolyForm Noncommercial 1.0.0](LICENSE): free to use, change and share for any noncommercial
purpose (personal use, hobby projects, research, education, nonprofits). You may not sell it or
use it in a commercial product or service. This makes it *source available*, not OSI open source.

Third-party parts keep their own terms. insightface's pretrained face models (`buffalo_l`) are
for non-commercial research use only, and each model downloaded by `setup.sh` / `vf/prefetch.py`
has its own license. Sony's and DJI's LUTs are not included.
