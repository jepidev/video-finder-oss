# LUTs

Log footage plays, exports and gets analysed through a LUT that turns it into normal colour.
The ones in this folder were made with this repo's own tools from published formulas:

| File | For | Made by |
|---|---|---|
| `AppleLog-to-Rec709.cube`, `AppleLog-to-Rec709-in2020.cube` | iPhone Apple Log | `tools/make_applelog_lut.py` |
| `HLG-Rec2020-to-Rec709.cube` | HLG (iPhone HDR, DJI HLG) | `tools/make_hlg_lut.py` |
| `a6300-SLog2-to-709.cube`, `a6300-SLog3-to-709.cube` | Sony a6300 S-Log2/3 | `tools/make_a6300_luts.py` |

## Camera makers' LUTs (not included)

Sony's and DJI's LUTs are theirs to distribute, so they aren't in this repo. Download them from
the maker and put them here under these names. Without them, those clips simply play without a
LUT (flat log colours).

| Put it at | What | Where to get it |
|---|---|---|
| `SLog3SGamut3.CineToLC-709TypeA.cube` | Sony S-Log3 / S-Gamut3.Cine → LC-709 Type A | Sony's "LUTs for S-Log3" download (pro.sony) |
| `SLog2SGamut-to-LC-709TypeA.cube` | Sony S-Log2 | run `python tools/make_slog2_lut.py` once the S-Log3 LUT above is here |
| `dji/Mini5Pro-DLogM-to-Rec709.cube` | DJI Mini 5 Pro D-Log M | DJI's download page for that camera |
| `dji/OsmoNano-DLogM-to-Rec709.cube` | DJI Osmo Nano D-Log M | DJI's download page for that camera |
| `dji/Pocket3-DLogM-to-Rec709.cube` | DJI Osmo Pocket 3 D-Log M | DJI's download page for that camera |

## Choosing LUTs yourself

**Settings → LUTs** in the app lists every camera and log profile found in your library, with
the LUT each one gets. For each one you can choose:
- **Built in**: the choice above.
- **No LUT**.
- **Any file in this folder**.
- **Other…**: any `.cube` on your Mac. It's copied into `luts/custom/`.

The change applies at once to playback, thumbnails, exports, the iPhone app and Claude's frames.
Claude can do the same through the MCP tools `lut_settings` and `set_lut`.

Your choices are saved as rules in `luts/custom/luts.json`. git ignores that folder, so updates
never overwrite it:

```json
{"rules": [
  {"camera": "DJI Mini4Pro", "gamma": "",       "lut": "custom/Mini4Pro-DLogM.cube"},
  {"camera": "",             "gamma": "s-log3", "lut": "custom/MyLook.cube"},
  {"camera": "Sony ZV-E1",   "gamma": "",       "lut": ""}
]}
```

- `camera` is the name as the clip's metadata gives it, the same as in Settings. `""` means any
  camera.
- `gamma` is the log profile, matched without case: `s-log3` also matches `s-log3-cine`. `""`
  means any profile.
- `lut` is a path under `luts/`, or `""` for no LUT.
- The first rule that matches wins over the built-in choice.
- Sony S-Log3 thumbnails get Sony's LUT baked in when they're indexed, so the search models see
  normal colours. A rule for those clips changes playback and exports, but not their stored
  thumbnails.
