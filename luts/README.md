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
