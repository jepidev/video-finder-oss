# Phone API

The iPhone app talks to the Mac app's phone server (`mac/Sources/VideoFinder/PhoneServer.swift`).
It runs while **Settings → iPhone → Share with iPhone** is on (also in the View menu), and
starts again at launch if it was left on. The Python engine stays on `127.0.0.1:8766`; this
server is the only thing reachable from the network. It listens on every interface, so the
phone can reach it on the home network or through Tailscale.

## Finding the Mac

- Bonjour service type `_videofinder._tcp`, instance name = the Mac's name.
  TXT record `name=<Mac name>`.
- Port 8767 by default. If that's taken, any free port (it's in the service record and the QR code).
- Pairing QR code (shown in Settings):

  ```
  videofinder-phone://pair?host=<LAN ip>&port=<port>&token=<token>&name=<url-encoded Mac name>&tailscale=<100.x ip>
  ```

  `tailscale` is left out when the Mac has no Tailscale address (an IPv4 in 100.64.0.0/10).
  If the Mac has no LAN address, `host` is the Tailscale one.
- The phone tries the home network first and falls back to Tailscale. `/api/ping` returns
  the current addresses, so the phone can refresh what it saved.

## Auth

Every request needs the pairing token, either as a header or a query parameter (the query
form is for AVPlayer URLs):

```
Authorization: Bearer <token>
GET /api/search?q=dog&token=<token>
```

- Token: 6 characters, uppercase letters and digits without 0/O/1/I. "New code" in Settings
  makes a new one; phones then have to pair again.
- A wrong or missing token returns `401 {"error": "unauthorized"}`.

## Endpoints

All responses are JSON unless noted. GET and HEAD are accepted everywhere. Every engine path
passes through with the token: GET/HEAD under `/api/` and the pictures (`/thumb/`, `/pthumb/`,
`/face/`, `/pface/`), and POST under `/api/` (the phone uses `/api/ask`, `/api/export` and the
`/api/people/…` edits; another Mac in remote mode uses all of the Mac app's, see below). POST
times out after 120 s for `/api/ask` and 300 s otherwise; GET `/api/reload` after 900 s. Other
methods return 405, and unknown paths return 404.

### Another Mac (remote mode)

The Mac app can use this Mac's library the way the phone does (Settings → Library: This Mac /
the paired Mac / Automatic = the paired Mac when the NAS isn't mounted, checked at launch). It
pairs with the same code, sends it as `Authorization: Bearer` on every request (and `?token=` on
URLs AVPlayer loads), calls the engine's API through this server, plays clips as
`/api/stream/index.m3u8` (`q=auto` for multicam and duplicates, `q=1080` on the clip page),
360 recordings from `/video/<id>?quality=light`, photos from `/api/photo/full`, Live Photos from
`/live/`, originals from `/original/<photo id>` and downloads from `/export/<job>`. Copy File /
Show in Finder, hover previews, analysis and its own phone sharing are off in that mode.
`VF_REMOTE=<host>:<port>:<code>` in the app's environment forces it for one run (tests).

| Request | Response |
|---|---|
| `GET /api/ping` | `{"name": "<Mac name>", "ready": <bool: engine answering>, "clips": <int or null>, "addresses": {"lan": "<ip or null>", "tailscale": "<ip or null>"}}` |
| `GET /api/search?q=…` | Proxied unchanged to the engine. Optional filters (see below). |
| `GET /api/facets` | What the filter chips offer: `{"cameras": [{"name", "count"}], "years": [{"year", "count"}], "folders": [{"name", "count", "date", "year"}], "lengths": {"short", "long"}, "favorites": int}`. Folders are shoots (the nearest folder named with a date), newest first. |
| `GET /api/folder?id=…` | The clip's shoot, in recording order: `{"folder": "<shoot name>", "clips": [<search result shape> + "current": bool]}`. Camera subfolders count as the same shoot. 404 for an unknown id. |
| `GET /api/stream/index.m3u8?id=&q=auto\|1080&lut=1\|0&start=<s>` | HLS made on the Mac while you watch (see below). |
| `GET /api/stream/seg.ts?id=&q=&lut=&n=<i>&token=` | One 2 s segment; the playlist lists these URIs already. |
| `GET /api/random?n=&seed=` | Proxied unchanged. |
| `GET /api/clip?id=…` | Proxied unchanged (404 `{}` for an unknown id). |
| `GET /thumb/<…>` | Proxied unchanged (JPEG). The path keeps its percent-encoding (folder names contain spaces, e.g. `/thumb/osmo%20nano-0123456789abcdef/36/10`). Use the `thumb` paths from the results as they are. |
| `POST /api/ask` | Smart search with Claude, run by the engine. Body `{"q": str, "max": int?}`, proxied unchanged with a 120 s timeout. The engine's status and body come back unchanged: 200, 503 `{"error": "no_key"}`, or 502. `results` items have the `/api/search` result shape plus `why`. The response also has `answer`, `usage` and `model`. |
| `GET /video/<clip id>?quality=light\|original` | The clip's file (see below). |
| `POST /api/export` | Start a download (see below). Body `{"id": str, "quality": "720"\|"1080"\|"2160"\|"full", "lut": bool}`. Returns the job. |
| `GET /api/export?job=…` | The job: `{"job", "state": "queued"\|"running"\|"done"\|"error", "progress": 0-1, "size": int\|null, "name": str, "error"?: str}`. 404 for an unknown job. Poll it about once a second. |
| `GET /api/export/source?id=…` | The original file, for the download sheet: `{"supported", "width", "height", "fps", "codec", "size", "duration", "hdr", "lut", "ext", "passthrough"}` (width/height as displayed, rotation applied), or `{"supported": false, "error"}`. Reads the file, so it can take a second on the NAS. |
| `GET /export/<job>` | The finished file (see below). |
| `GET /api/people` | Everyone found in the footage (see People below). |
| `GET /api/person?id=…` | One person's clips: `{"id", "name", "results": [<search result shape>], "faces": {"<clip id>": [{"face", "key", "good"}]}}`. A merged id answers for the group it joined. |
| `GET /face/<stem>/<cid>/<idx>/<n>` | A face cut from its thumbnail (JPEG, 160×160). Proxied unchanged, percent-encoding kept, like `/thumb/`. 404 for an unknown face. |
| `POST /api/people/name` | Body `{"id": str, "name": str}`; an empty name clears it. `{"ok": true}`. |
| `POST /api/people/merge` | Body `{"ids": [str, …]}`: the same person. Returns `{"id"}`, the group that's left (the first named one, else the biggest). |
| `POST /api/people/split` | Body `{"face": "<stem>/<cid>/<idx>/<n>", "id"?: str, "new"?: bool}`, the face's path with its percent-encoding removed (`osmo nano-…/36/10/0`): "not this person". The face leaves that group (`{"ok": true}`); with `"new": true` it starts a group of its own (`{"id"}`). |
| `GET /api/media/months?kind=all\|photo\|video\|screenshot` | The Photos timeline (photos and videos together, newest first; screenshots and screen recordings only under `screenshot`, not in `all`): `{"months": [{"month": "2026-11", "count": int}, …], "photosLoading": bool}`. The last entry may be `"month": "none"`: everything without a date. Live Photo videos aren't listed (they play on their photo). |
| `GET /api/media?month=2026-11&kind=…` | That month's items, newest first: `{"items": […]}`. A photo: `{"id": "p:…", "kind": "photo", "name", "path", "date", "aspect", "thumb": "/pthumb/…", "live": "<path>" or null}`. A video: the search result shape plus `"kind": "video"`. |
| `GET /pthumb/<stem>/<n>` | A photo's preview (JPEG, short side 320 px, upright). Proxied like `/thumb/`. |
| `GET /api/photo/full?id=<photo id>&max=2048` | The photo upright as a JPEG, longest side at most `max` (HEIC and RAW converted on the Mac). The first time can take a second. 404 for an unknown id. |
| `GET /live/<photo id>` | A Live Photo's short video (`video/quicktime` or `video/mp4`), with Range support, for AVPlayer (`?token=`). 404 when the photo has none. |
| `GET /original/<photo id>` | The photo's file as it is (HEIC, JPEG, RAW…), with Range support and `Content-Disposition: attachment`. 404 for an unknown id. |
| `GET /lut/<clip id>` | The clip's `.cube` LUT as `text/plain`, or 404 when it has none. Sony log clips without an explicit `lut` get the Sony S-Log3 LUT, as on the Mac. |

The `token` query parameter is removed before proxying. If the engine isn't answering (it is
still loading, or it stopped), the proxied endpoints return `503 {"error": "starting"}`.

Clip JSON (from the engine): clips have `id`, `name`, `path`, `lut`, `preview`, `light`,
`lens360`, `date`, `duration`, `camera` and `frames` (`thumb`, `t`, …). `/api/clip` adds
`keywords`, `sounds`, `actions`, `description` and `similar`.

### People

Faces are found and grouped on the Mac (vf/faces.py); groups and names live in one file at the
library root, shared by every Mac (vf/people.py). `GET /api/people` returns

```
{"people": [{"id": "7", "name": "Alex" | null, "faces": 312, "clips": 40,
             "face": "/face/<stem>/<cid>/<idx>/<n>", "samples": ["/face/…", …]}],
 "faces": <int>, "file": "<people file on the Mac>"}
```

named people first, then the biggest groups. `face` is the group's best face, `samples` up to six
faces from different clips. Load `/face/…` paths as they are (with the token), like thumbnails.

A person is searchable: a name in `q` ("Alex at the beach") keeps the clips that person is in, and
`person:<id>` does the same for an unnamed group. The search response's `people` lists the names
it found. The POSTs need the token like every request; the engine answers 400 for an unknown id
or face and 503 when it can't write the people file (NAS offline).

### Search filters

`/api/search` takes these next to `q` (all optional, combined with AND, and they work with an
empty `q`: `?q=&camera=DJI%20Osmo%20Nano&year=2026`):

| Param | Meaning |
|---|---|
| `camera=<name>` | Exact camera name from `/api/facets`. Repeat it (or comma-separate) for several. |
| `from=YYYY-MM-DD`, `to=YYYY-MM-DD` | Recording date range, inclusive; either end may be left out. |
| `date=<words>` | Instead of from/to: read like a typed date ("last summer", "2024"). |
| `fav=1` | Favorites only. |
| `folder=<name>` | A folder name on the clip's path from the shoot down (as `in:` does). |
| `year=2025` | Recorded that year. |
| `len=short\|long` | Under 30 s / over 5 min. |

With a date filter the response's `dateLabel` describes it ("Jan 1 – Dec 31, 2025"), and results
come in shooting order.

### Streaming (HLS)

Sony 4K clips are ~100 Mb/s with their index at the end of the file. Streams are made small on
the Mac instead: ffmpeg + VideoToolbox (H.264, AAC), through the clip's LUT as downloads and
thumbnails are, HLG tone-mapped to SDR. The phone never applies a LUT to a stream.

- `q=auto`: 720p (short side), ~3 Mb/s (×1.3 above 40 fps, never above the source). DJI clips
  with an `.LRF` light copy are made from it (same picture and timing, a fraction of the reading).
  `q=1080`: 1080p ~6 Mb/s, from the original. For the file itself use `/video/<id>`.
- `lut=1` (default) colours log footage; `0` keeps it as recorded.
- The playlist is a complete VOD playlist (`application/vnd.apple.mpegurl`), every segment 2 s of
  the clip, so the player shows the whole clip and seeks anywhere. `start=<seconds>` adds
  `#EXT-X-START:TIME-OFFSET=<start>,PRECISE=YES` (the player begins there) and starts the encoder
  there right away. The phone server appends `&token=` to every segment URI.
- Segments are made on demand: segment `n` covers `[2n, 2n+2)` s of the clip with timestamps in
  clip time, so runs started at different points line up. A request for a segment the encoder will
  reach within ~8 s waits for it (up to 25 s); one further away (a seek) restarts the encoder there.
  Only the newest request moves the encoder (the player's abandoned request for the old spot can't
  pull it back). `503 {"error": "not ready"}` if it isn't made in time, 404 past the end.
- One session per (clip, quality, LUT); at most 2 at once (a third stops the least recently used).
  A session nobody asked anything of for 60 s is stopped and its files deleted.
- Insta360 `.insv`: `415 {"error": "unsupported"}` (the phone plays its own 360 preview).
- `VF_STREAM_LOG=1` in the engine's environment logs each segment request and encoder restart.

### Video

- `quality=light` (default) serves the clip's `light` copy when it has one, otherwise the
  original `path`. `quality=original` always serves `path`.
- `Content-Type`: `video/mp4` for .mp4/.m4v/.lrf (and Insta360 .lrv/.insv, MP4 inside) and `video/quicktime` for .mov. Other formats
  (.mts, .mxf, …) return `415 {"error": "unsupported"}`.
- Full Range support, so AVPlayer can seek: `Accept-Ranges: bytes`, `206` with
  `Content-Range`/`Content-Length` for `bytes=a-b`, `bytes=a-` and `bytes=-n`. Only the first
  of several ranges is served. A range past the end returns 416 with `Content-Range: bytes */<size>`.
  HEAD returns the same headers with no body.
- Unknown clip: 404. File not reachable (NAS offline): 404 `{"error": "file not reachable"}`.
- Streamed from disk 1 MB at a time. Connections are keep-alive.

### Downloads

The Mac re-encodes the clip from the **original** file with VideoToolbox (vf/export.py), then the
phone downloads it and shares it.

- `720` / `1080`: H.264 (`avc1`), short side scaled down to 720/1080 (long side to 16:9 of it),
  never up. `2160`: HEVC 10-bit (`hvc1`). `full`: original size and frame rate. AAC audio, `+faststart`.
- `lut: true` colours log footage (Sony S-Log3, DJI D-Log M) through its LUT, as the previews do;
  `false` (or a clip without a LUT) keeps the picture as recorded.
- HDR (HLG, e.g. iPhone): tone-mapped to SDR for 720/1080 (H.264 is 8-bit), kept HLG HDR in HEVC
  for 2160/full.
- `full` with no LUT on an .mp4/.mov is the original file as-is: `state` is `done` at once.
  .MTS/.MXF become an .mp4 (rewrapped when the phone can decode the video, else re-encoded).
- Insta360 `.insv` (360°): `state: "error"` right away; not supported yet.
- One encode at a time on the Mac; the others wait as `queued`. A job nobody polls for 10 minutes
  is dropped. Finished files are kept a day (20 GB at most), so asking again for the same clip,
  quality and LUT returns `done` straight away.
- `GET /export/<job>` serves the file with the same Range support as `/video` (HEAD too), with
  `Content-Disposition: attachment; filename="<clip>_1080p.mp4"`. 404 `{"error": "not ready"}`
  until the job is done. The job id is 20 lowercase hex characters; the Mac only serves files from
  its export cache or the job's own original clip.

## Testing with curl

```bash
T=<token>; H=http://<LAN ip>:8767
curl -i $H/api/ping                                   # 401
curl -H "Authorization: Bearer $T" $H/api/ping
curl "http://100.64.0.2:8767/api/ping?token=$T"     # through Tailscale
curl "$H/api/search?q=beach&token=$T"
curl -o t.jpg "$H/thumb/osmo%20nano-0123456789abcdef/36/10?token=$T"
curl -r 0-1023 -o /dev/null -w '%{http_code} %{size_download}\n' "$H/video/<id>?quality=original&token=$T"   # 206 1024
curl -r 100- -o /dev/null -D - "$H/video/<id>?token=$T"
curl -X POST -H "Authorization: Bearer $T" -d '{"q":"kids at the beach","max":5}' $H/api/ask
curl "$H/api/search?q=&camera=Sony%20ZV-E1&from=2025-01-01&to=2025-12-31&len=long&token=$T"
curl "$H/api/facets?token=$T"; curl "$H/api/folder?id=<id>&token=$T"
curl "$H/api/stream/index.m3u8?id=<id>&q=auto&start=120&token=$T"   # segment lines carry the token
curl -o s.ts "$H/api/stream/seg.ts?id=<id>&q=auto&lut=1&n=60&token=$T"
curl -X POST -H "Authorization: Bearer $T" -d '{"id":"<id>","quality":"1080","lut":true}' $H/api/export
curl "$H/api/export?job=<job>&token=$T"
curl "$H/api/people?token=$T"; curl -o f.jpg "$H/face/<stem>/<cid>/<idx>/<n>?token=$T"
curl -X POST -H "Authorization: Bearer $T" -d '{"id":"7","name":"Alex"}' $H/api/people/name
curl -OJ "$H/export/<job>?token=$T"
dns-sd -B _videofinder._tcp local.
```

## Backup (iPhone photos into the library)

`mac/Sources/VideoFinder/PhoneBackup.swift`. The phone uses these only on the home network
(an address found over Bonjour or the pairing's LAN one, never Tailscale). The Mac writes into
`<root>/YYYY/phone/MM/` (root: `VF_BACKUP_ROOT`, else the `phoneBackupRoot` default, else
`/Volumes/Footage/Photos`; never created if missing) and records every file in
`<root>/.videofinder-phone.jsonl`: one JSON line per file (`id` = PHAsset localIdentifier, `kind`,
`name`, `month`, `date`, `size`, `sha256`, `path` relative to the root, `how` = `uploaded` or
`found`, `at`, later `backupNAS`). The latest line for an (`id`, `kind`) wins.

Kinds: `photo`, `video`, `audio`, `alternate` (the JPEG of a RAW+JPEG), `paired` (a Live Photo's
video), `edited`, `editedVideo`, `editedPaired`. Edits are named as over USB: `IMG_E1234.HEIC`.

| Request | Response |
|---|---|
| `GET /api/backup/info` | `{"root", "reachable", "requireBackupNAS", "ledger": <records>}` |
| `POST /api/backup/check` | Body `{"items": [{"id","kind","name","month":"YYYY/MM","size"}], "verify"?: bool}` (≤ 1000). Per item, in order: `{"state": "have", "path", "confirmed"?}` (in the ledger; with verify, `confirmed` = the file is still there at that size, and on the backup NAS once that's required), `"match"` (a file of that name, or `_1` / ` (1)` copy, same size, is in the month folder) or `"missing"`. |
| `POST /api/backup/claim` | Same items plus `sha256` (≤ 50). A file with that content already there (or known to the ledger) is recorded as found: `{"state": "found", "path"}`; else `"missing"`. |
| `GET /api/backup/part?month=&key=<sha256>` | `{"size"}`: how much of that upload the Mac has. |
| `PUT /api/backup/part?month=&key=&offset=` | Raw bytes (≤ 64 MB) appended at `offset`; `{"size"}`. 409 `{"error":"offset","size"}` when the Mac's copy ends elsewhere. The piece goes into a hidden `.vfpart-<sha256>` in the month folder. |
| `POST /api/backup/finish` | An item with `sha256` and `date`. Size and SHA-256 of the file as written are checked (422 and the part deleted on a mismatch), then it is renamed to its name, or `_1`, `_2`… when another file has it (never replaced; the same content already there counts as found). `{"state": "uploaded"\|"found", "path"}`. |

Errors: 400 bad item/month/name, 503 `library not reachable` (NAS not mounted).
