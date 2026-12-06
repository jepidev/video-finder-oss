# CLAUDE.md: setting up and working on Video Finder

You're helping someone run Video Finder on their own Mac. Read `README.md` for what the app is.
This file is the procedure: what to check, what to run, what to ask, and how to fix the usual
problems. The person may not be technical, so explain each step in a sentence and ask before
anything that installs software system-wide, takes a long time, or touches their footage.

## Golden rules

- **Never write, move or delete anything in their footage folders**, except what the app itself
  writes (`.videofinder*` files). Don't run analysis steps on folders they didn't choose.
- **Ask before** installing Homebrew, running `sh setup.sh` (about 10 GB download and 10–30
  minutes), copying the app to `/Applications`, or starting the analysis (hours to days, and the
  Mac gets busy).
- Don't paste their API key into files, commands or chat. It goes in the app: **Settings →
  Claude**, which stores it in the Keychain.
- The license is noncommercial (`LICENSE`), and insightface's face models are non-commercial
  research only. If they mention business use, tell them.

## 1. Check the Mac

```sh
uname -m                 # must be arm64 (Apple Silicon); Intel Macs aren't supported
sw_vers -productVersion  # must be 15 or later
df -h ~                  # need ~15 GB free (models + venv)
command -v brew || echo "no Homebrew"
xcode-select -p || echo "no command line tools"
```

- No Homebrew: point them to https://brew.sh (it asks for their password, so they run it
  themselves).
- No command line tools: they run `xcode-select --install` (a GUI installer).
- The repo should live somewhere permanent, for example `~/Documents/git/video-finder`. The
  built app runs the engine from this folder.

## 2. Run the setup

```sh
cd <repo> && sh setup.sh    # run in the background, it's long; NO_INSTALL=1 to skip /Applications
```

It prints `1/5`–`5/5`. Check after:

```sh
.venv/bin/python -c "import torch, open_clip, mlx_vlm, insightface; print('python ok')"
ls bin/                                   # vision-labels sound-labels photo-thumbs parakeet
ls ~/whisper-models/ggml-large-v3-turbo.bin
ls "/Applications/Video Finder.app" || ls "mac/build/Video Finder.app"
```

Common failures:

| Symptom | Fix |
|---|---|
| `pip` fails to build a package | make sure `python3.11` is the Homebrew one (`brew install python@3.11`), delete `.venv`, re-run `setup.sh` |
| Swift tool build fails | `xcode-select -p` must point to working tools; try `sudo xcode-select --reset` (they run it) |
| Model download stalls or fails | re-run `.venv/bin/python -m vf.prefetch`; check network or Hugging Face status |
| "couldn't copy it to /Applications" | the app is in `mac/build/`; they can drag it over |

## 3. First launch

1. Open the app (`open "/Applications/Video Finder.app"`). The engine starts on
   `127.0.0.1:8766`. Check it with `curl -s http://127.0.0.1:8766/api/status`.
2. If the engine doesn't start, read `~/Library/Application Support/Video Finder/engine.log`.
   The usual cause is a broken `.venv` or a moved repo. If the repo moved, re-run
   `mac/Tools/make-app.sh` (it writes the repo path into the app as `VFRoot`), or set `VF_ROOT`.
3. macOS may ask to allow access to Documents, external drives or network volumes. They must
   click **Allow**.

## 4. Choose the library

Ask them where their footage is: internal disk, external drive or NAS share
(`/Volumes/<share>/…`). Then:

- Explain the recommended layout (README, "How to organise footage"): year folders under one
  library root, and shoot folders named `YYYY-MM-DD-topic`. **Don't reorganise their files
  yourself.** Suggest it, and only if they want it.
- They add folders in **Settings… → Library folders → Add Folder…**. Year folders one by one
  are best (`…/Photos/2025`, `…/Photos/2024`). The list is saved in
  `~/Library/Application Support/Video Finder/roots.json`.
- The **library root** (where people, places and hidden files go) is the folder all roots
  share. With a single year folder it's that folder's parent.
- A NAS over SMB works. For a large library, suggest the NAS helper (README, "Optional: NAS
  helper").

## 5. Start the analysis

- Small test first: suggest adding one small folder and pressing **Start**, then searching
  something obvious once `vf.index` and `vf.caption` are done.
- For the whole library: **Settings → Schedule → Analyze every night** plus **Keep the Mac
  awake**. The app must stay open (closing the window is fine).
- Progress: the status line in Settings, `~/Library/Application Support/Video Finder/progress.json`
  and `analyze.log`.
- It resumes after a pause or quit. A crashed run leaves a `.videofinder.lock` in a folder.
  Locks older than 6 h are ignored, so don't delete them by hand unless you're sure no Mac is
  working on that folder.

## 6. Optional pieces

Only set these up if they want them:

- **Claude key:** **Settings → Claude**, with a key from https://console.anthropic.com/settings/keys.
  It enables Ask Claude (iPhone app) and transcript summaries. It costs a fraction of a cent per
  question.
- **MCP (you, searching their footage):**
  `claude mcp add --scope user video-finder -- "<repo>/.venv/bin/python" -m vf.mcp_server`.
  Restart Claude Code, then try `search_footage`.
- **iPhone app:** README, "Optional: iPhone app". They need Xcode, their own team and their own
  bundle id. A free Apple ID means reinstalling every 7 days.
- **LUTs for log footage:** `luts/README.md`. They download Sony's or DJI's files themselves;
  don't fetch them from unofficial sites.
  - To set which LUT a camera gets, use **Settings → LUTs**, or with the MCP server call
    `lut_settings` to see each camera, profile and current LUT, then `set_lut(camera, gamma,
    file="/path/to/x.cube")`, or `lut=...`, or `built_in=True`. Confirm with them first.
  - Without the MCP server, edit `luts/custom/luts.json` (format in `luts/README.md`) and
    restart the app.
  - Camera names must match what the library reports: take them from `lut_settings` or Settings,
    don't guess.
- **DaVinci Resolve:** Preferences → System → General → External scripting using: Local.

## Working on the code

- **Engine:** `vf/` (Python 3.11, run with `.venv/bin/python -m vf.<module>`). `vf/server.py`
  is the HTTP API and search (port given as argv, default 8765; the app uses 8766).
- **Mac app:** `mac/` (Swift Package, SwiftUI). Rebuild with `mac/Tools/make-app.sh`; the
  build lands in `mac/build/`.
- **iPhone app:** `ios/` (XcodeGen). The phone API is in `docs/PHONE-API.md`.
- **Tests:**
  ```sh
  .venv/bin/python -m unittest tests.test_ask tests.test_export tests.test_faces tests.test_filters \
    tests.test_luts tests.test_montage tests.test_parts tests.test_stream tests.test_transcripts
  ```
  `test_claude_summary` needs a valid Claude key and fails without one. Everything else should
  pass.
- **Index format:** one `.videofinder.db` (SQLite) per folder, schema in `vf/store.py`. It's
  never opened in place on a NAS: it's copied to the cache and replaced atomically. Keep it that
  way.
- **Don't commit** `.venv/`, `bin/`, `models/`, `mac/build/`, `mac/.build/`, or anything from
  someone's library (thumbnails, `.videofinder*` files, logs). They are personal data.
