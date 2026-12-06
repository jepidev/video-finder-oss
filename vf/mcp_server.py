"""Video Finder for Claude: search the footage library, read what's known about a clip, and look at
its frames (MCP server over stdio).

  claude mcp add --scope user video-finder -- <repo>/.venv/bin/python -m vf.mcp_server

It talks to the same library as the app: this Mac's search engine (http://127.0.0.1:8766, started
if the app isn't open), or, when the app is set to use another Mac's library (Settings → Library:
the library Mac, or Automatic with the NAS not mounted), that Mac's engine through its phone server,
home network first, then Tailscale. Thumbnails come from the folder indexes; full-quality frames are read from the
original files on the NAS, with the camera's log LUT (Sony S-Log3, DJI D-Log M) applied like in the app.
"""
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer

ROOT = Path(__file__).resolve().parent.parent
ENGINE = "http://127.0.0.1:8766"
APP_ID = "com.example.VideoFinder"
SUPPORT = Path.home() / "Library/Application Support/Video Finder"

server = MCPServer(
    name="video-finder",
    instructions=(
        "Search the user's video footage library (Sony, DJI, Insta360, iPhone...) by "
        "what's in the picture, what's said or heard, actions, dates (\"summer 2025\", \"June 4\"), "
        "cameras (\"sony\", \"osmo\"), folders (\"day in the life\") and file names. Start with "
        "search_footage and look at the thumbnails; use clip_details for a clip's description and "
        "frame timeline, and clip_frames to look closer (high_res=True reads the original file, "
        "slower). Report clips by file name, folder and timecode (m:ss), and when you've found the "
        "moment, call open_in_app so the user sees it right away; with several good candidates, call "
        "show_in_app to show them all as a grid. Always do one or the other before you answer: the "
        "chat can't make videofinder:// links clickable, so never paste them. When a clip's keywords are wrong or missing, propose "
        "a fix and use refine_keywords only once the user says yes. Shoots filmed with several cameras can be "
        "synced and then shown from every angle (same_moment).\n\n"
        "SYNCING A CAMERA (the recipe that worked; the app's Sync button follows the same order):\n"
        "1. Trust phones: an iPhone sets its clock from the network. Other cameras are often off by an "
        "exact number of hours (time zone set wrong; e.g. the Osmo Nano's files are named an hour before "
        "its internal time), so try whole hours first (0, +-1 h, +-2 h), not 'about 57 minutes'.\n"
        "Before anything, clock_history: the gap measured between the same two cameras on the nearest "
        "shoot in time is the first guess (confirm it by sound; time zone settings can flip with "
        "daylight saving).\n"
        "2. sync_candidates(clip, camera): known gaps from other shoots, then for each whole-hour gap, the pairs of clips that would then "
        "overlap with a camera already synced, with what both show, and 'phone moments': clips where "
        "the user holds/checks/films with a phone right when a phone clip starts (that's the strongest clue; "
        "a 360 camera next to the user often sees the phone come out and hears what the phone hears). A gap "
        "where the phone clips fall in the other camera's gaps fits 'filmed with the phone while the "
        "other camera was off'.\n"
        "3. check_sync_pair on the best pairs (seconds each). Outdoors (wind) a real match may be only "
        "a little clearer than the rest; what counts is that it lands within about a second of what "
        "the clocks predict, and that two independent pairs agree to within a second (one bike ride: "
        "+1 h 0.26 s and +1 h 0.48 s). Look at clip_frames of the pair when unsure.\n"
        "4. With the user's OK, sync_clips with that pair (any camera already synced can be the anchor) or "
        "sync_camera to let the engine do it all.\n"
        "Other ways to find a pair, in order of how well they work: a moment every camera catches (a "
        "clap, a high five, holding something up); a distinctive object or place you can search the "
        "shoot for by picture (search_footage('banana in:<shoot folder>')); matching pictures (only for "
        "the same view); and last, sync_clues (shared rare description words: tested at ~1-3 right in "
        "100, so hints only). Whatever finds the pair, confirm it by sound.\n\n"
        "PEOPLE: faces are grouped into people across the library; the user names them in the app. A named "
        "person works as a search word (search_footage('Alex at the beach')). people() lists the groups "
        "(unnamed ones too, by id); people(person='Alex') lists the clips she's in."),
)


# ---------------------------------------------------------------- engine

_conn = {"at": 0.0, "base": ENGINE, "token": None, "name": None}


def _app_settings() -> dict:
    """The app's settings (Settings → Library: where the library is, the paired Mac)."""
    try:
        out = subprocess.run(["defaults", "export", APP_ID, "-"], capture_output=True, timeout=5).stdout
        return plistlib.loads(out) if out else {}
    except Exception:
        return {}


def _library_mounted() -> bool:
    try:
        return any(os.path.exists(r) for r in json.loads((SUPPORT / "roots.json").read_text()))
    except (OSError, ValueError):
        return False


def _remote_mac() -> dict | None:
    """The other Mac to use, as the app would choose at launch; None = this Mac's engine.
    VF_REMOTE=<host>:<port>:<code> forces one (tests)."""
    if os.environ.get("VF_REMOTE"):
        h, port, code = os.environ["VF_REMOTE"].split(":")
        return {"name": h, "lan": h, "tailscale": None, "port": int(port), "token": code}
    st = _app_settings()
    try:
        m = json.loads(st["remoteMac"])
    except (KeyError, ValueError, TypeError):
        return None
    place = st.get("libraryPlace", "local")
    if place == "remote" or (place == "auto" and not _library_mounted()):
        return m
    return None


def _connect() -> dict:
    """Where requests go (checked again every minute: the app's setting, home network or Tailscale)."""
    if time.time() - _conn["at"] < 60:
        return _conn
    m = _remote_mac()
    if m is None:
        _conn.update(at=time.time(), base=ENGINE, token=None, name=None)
        return _conn
    for host, timeout in ((m.get("lan"), 1.5), (m.get("tailscale"), 4)):
        if not host:
            continue
        base = f"http://{host}:{m.get('port', 8767)}"
        req = urllib.request.Request(base + "/api/ping", headers={"Authorization": f"Bearer {m['token']}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                _conn.update(at=time.time(), base=base, token=m["token"], name=m.get("name"))
                return _conn
        except Exception:
            continue
    raise RuntimeError(f"Can't reach {m.get('name', 'the other Mac')}: the app uses its library "
                       "(Settings → Library). Away from home, Tailscale needs to be on.")


def _request(path: str, data: bytes | None = None, timeout: float = 60) -> bytes:
    c = _connect()
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if c["token"]:
        headers["Authorization"] = f"Bearer {c['token']}"
    req = urllib.request.Request(c["base"] + path, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _get(path: str, timeout: float = 60) -> bytes:
    return _request(path, timeout=timeout)


def _remote() -> bool:
    return bool(_connect()["token"])


def _engine_up() -> bool:
    try:
        _get("/api/random?n=1", timeout=2)
        return True
    except Exception:
        return False


def _ensure_engine():
    """Use the app's engine, or start one (loading the models takes ~30-90 s). Another Mac's
    library: its engine must answer (nothing is started here)."""
    if _engine_up():
        return
    if _remote():
        raise RuntimeError(f"{_conn['name'] or 'The other Mac'} answers but its search engine isn't ready yet.")
    subprocess.Popen([str(ROOT / ".venv/bin/python"), "-m", "vf.server", "8766"], cwd=ROOT,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(240):
        time.sleep(1)
        if _engine_up():
            return
    raise RuntimeError("The Video Finder search engine didn't start (see engine.log).")


def _json(path: str):
    _ensure_engine()
    return json.loads(_get(path))


def _post(path: str, body: dict):
    _ensure_engine()
    return json.loads(_request(path, data=json.dumps(body).encode()))


def _needs_files(path: str, what: str) -> str | None:
    """Tools that read the footage folders themselves (camera sync): a message when they aren't
    reachable from this Mac (another Mac's library, NAS not mounted), else None."""
    if os.path.exists(path):
        return None
    where = _conn["name"] or "the Mac with the library"
    return (f"{what} reads the footage on the NAS, which isn't connected to this Mac. It works at home "
            f"or on {where}; meanwhile sync_camera (run by {where}'s engine) and sync_status work from here.")


def _tc(t: float) -> str:
    t = int(t or 0)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _link(path: str, t: float) -> str:
    """Opens the Video Finder app on that clip, playing from t."""
    return "videofinder://open?" + urllib.parse.urlencode({"path": path, "t": f"{t:.1f}"}, quote_via=urllib.parse.quote)


def _thumb(url_path: str) -> Image:
    return Image(data=_get(url_path), format="jpeg")


# ---------------------------------------------------------------- tools

@server.tool()
def search_footage(query: str, limit: int = 8, thumbnails: bool = True) -> list:
    """Search the library like the app does. Natural language works ("typing on my macbook with
    nice light", "biking summer 2025", "osmo cooking", "talking to the camera in the bedroom").
    Returns the best clips (best first) with file, folder, date, camera, the matching moment, why
    it matched, and what the descriptions say; plus each clip's thumbnail at that moment unless
    thumbnails=False. limit: 1-20."""
    limit = max(1, min(int(limit), 20))
    r = _json("/api/search?q=" + urllib.parse.quote(query))
    clips = [(c, c.get("group") if c.get("group") in ("match", "said") else "similar") for c in r["results"]]
    clips += [(c, "maybe") for c in r.get("maybe", [])]
    if not clips:
        return [f"No clips found for “{query}”."]
    out = [f"{len(r['results'])} results for “{query}”"
           + (f" (dates: {r['dateLabel']})" if r.get("dateLabel") else "")
           + (f", plus {len(r.get('maybe', []))} weaker" if r.get("maybe") else "") + f". Top {min(limit, len(clips))}:"]
    for n, (c, kind) in enumerate(clips[:limit], 1):
        f = c["frames"][0] if c["frames"] else {"t": 0}
        d = _json("/api/clip?id=" + urllib.parse.quote(c["id"]))
        folder = str(Path(c["path"]).parent).split("/Photos/")[-1]
        lines = [f"{n}. {c['name']} — {folder}",
                 f"   id: {c['id']} · {(c.get('date') or '')[:10]} · {c.get('camera') or '?'}"
                 f" · {_tc(c.get('duration') or 0)} long · best moment {_tc(f['t'])}"
                 f" · {kind} ({'+'.join(f.get('why', [])) or 'listed'})"]
        if d.get("description"):
            lines.append(f"   description: {d['description']}")
        if d.get("actions"):
            lines.append(f"   actions: {', '.join(d['actions'][:8])}")
        if d.get("keywords"):
            lines.append(f"   in the picture: {', '.join(d['keywords'][:10])}")
        if d.get("tags"):
            lines.append(f"   the user's keywords: {', '.join(d['tags'])}")
        if c.get("said") and c["said"] != d.get("summary"):
            lines.append(f"   said here: “{c['said']}”")
        if d.get("summary"):
            lines.append(f"   what's said, in short: {d['summary']}")
        if d.get("topics"):
            lines.append(f"   topics: {', '.join(d['topics'])}")
        out.append("\n".join(lines))
        if thumbnails and c["frames"]:
            out.append(_thumb(f["thumb"]))
    return out


@server.tool()
def clip_details(clip_id: str) -> str:
    """Everything known about one clip (id from search_footage): path, date, camera, length,
    descriptions, actions, keywords, sounds, the user's keywords and favorite, and the timeline of
    indexed frames (time + what Apple Vision saw) to choose times for clip_frames."""
    d = _json("/api/clip?id=" + urllib.parse.quote(clip_id))
    frames = d.get("frames", [])
    lines = [f"{d['name']}", f"path: {d['path']}",
             f"date: {d.get('date')} · camera: {d.get('camera')} · lens: {d.get('lens') or '?'}"
             f" · length {_tc(d.get('duration') or 0)} · S-Log3: {'yes' if d.get('log') else 'no'}"]
    for key, label in (("description", "description"), ("actions", "actions"), ("keywords", "in the picture"),
                       ("sounds", "sounds"), ("tags", "the user's keywords"), ("not", "marked not accurate for"),
                       ("summary", "what's said (summary)"), ("topics", "topics talked about")):
        v = d.get(key)
        if v:
            lines.append(f"{label}: {v if isinstance(v, str) else ', '.join(v)}")
    if d.get("favorite"):
        lines.append("favorite: yes")
    if d.get("transcribed"):
        lines.append("transcribed: yes (transcript(clip_id) for what's said)"
                     + (" · the summary is older than a correction" if d.get("summaryStale") else ""))
    lines.append(f"{len(frames)} indexed frames:")
    for f in frames:
        extra = ", ".join(f.get("labels", [])[:4])
        lines.append(f"  {_tc(f['t'])} ({f['t']:.1f}s){' — ' + extra if extra else ''}")
    if d.get("similar"):
        lines.append("similar clips: " + ", ".join(s["name"] for s in d["similar"][:8]))
    return "\n".join(lines)


SUMMARY_GUIDE = """How to write the summary (save_summary):
- 2 or 3 sentences on what the clip is ABOUT (the topic, story or message, the places and things
  named), in the same language as the video (French stays French).
- Never assume who is filming or that the user is there; don't invent a narrator. Name people only from
  evidence: names said in the transcript ("on entend Sam et Léa…"), voices the user named (transcript
  shows them), or the People seen in the clip (clip_details: seen is not speaking or filming).
  Unsure: stay neutral ("Des amis discutent…"). No "vlog" unless it clearly is one.
- Most clips are ordinary moments and conversations: summarize them as they are.
- A few are a script read to camera with false starts, flubs and the same line taken again. Only
  when you see that: summarize the script's message, never the retakes, and add a few words
  saying it's a scripted piece to camera with several takes.
- tags: 5 to 10 topics someone would search for, each in English AND in French ("road trip",
  "voyage en voiture", "car repair", "réparation auto"), lower case; for a script read in
  several takes also "script", "texte lu", "retakes", "plusieurs prises"."""


def _transcript_text(t: dict, limit: int = 40000) -> str:
    sp = t.get("speakers") or {}
    names = {k: v.get("name") or f"Speaker {k[1:]}" for k, v in sp.items()} if len(sp) > 1 else {}
    lines, n = [], 0
    for i, s in enumerate(t["segments"]):
        who = f"{names.get(s['speaker'], s['speaker'])}: " if names and s.get("speaker") else ""
        line = f"{i}. [{_tc(s['s'])}] {who}{s['text']}" + (" (corrected)" if s.get("edited") else "")
        n += len(line) + 1
        if n > limit:
            lines.append(f"… {len(t['segments']) - i} more lines (ask for a part with start_line)")
            break
        lines.append(line)
    return "\n".join(lines)


@server.tool()
def transcript(clip_id: str, start_line: int = 0) -> str:
    """What's said in a clip (id from search_footage): language, which model transcribed it (Whisper
    for French and other languages, Parakeet for English), whether the user corrected it, every line with
    its time (m:ss), and the summary + topic tags if there is one (and whether it's older than a
    correction). Says so when the clip isn't transcribed yet: use transcribe() then.
    Parakeet keeps repeated takes and false starts on purpose (they're what an edit is cut from).
    start_line: for long transcripts, the line to start from.

    """ + SUMMARY_GUIDE
    r = _json("/api/transcript?id=" + urllib.parse.quote(clip_id))
    t = r.get("transcript")
    if not t:
        return "Not transcribed yet: call transcribe(clip_id) (it detects the language)."
    segs = t["segments"]
    head = [f"language: {t['language']} · {t['engine']} ({t.get('model')}) · {len(segs)} lines"
            + (" · corrected by the user" if t.get("edited") else "")]
    s = r.get("summary")
    if s:
        head.append(f"summary ({s.get('model')}){' — older than a correction, rewrite it' if s.get('stale') else ''}: {s['text']}")
        head.append(f"topics: {', '.join(s.get('tags', []))}")
    else:
        head.append("summary: none yet (write one with save_summary)")
    part = {**t, "segments": segs[max(0, int(start_line)):]}
    return "\n".join(head) + "\n\n" + _transcript_text(part)


@server.tool()
def transcribe(clip_id: str, language: str | None = None, wait_seconds: int = 600) -> str:
    """Transcribe a clip (runs on the user's Mac: Whisper large-v3-turbo for French/other languages,
    Parakeet for English). language: a code like "fr" or "en"; None = detect it first (from the
    part of the clip with the most speech). Waits until it's done (up to wait_seconds; about 6 s
    per minute of audio with Whisper, much faster with Parakeet, plus reading the file from the
    NAS) and returns the start of the transcript, or the job's state if it's still running (call
    again to keep waiting). Replacing a transcript the user corrected is refused; say so to the user."""
    q = urllib.parse.quote(clip_id)
    deadline = time.time() + max(10, int(wait_seconds))
    job = _json("/api/transcript/status?id=" + q)
    if job.get("state") not in ("waiting", "transcribing"):
        if not language:
            job = _post("/api/transcript/detect", {"id": clip_id})
            while job.get("state") == "detecting" and time.time() < deadline:
                time.sleep(1)
                job = _json("/api/transcript/status?id=" + q)
            if job.get("state") != "detected":
                return f"{job.get('state')}: {job.get('message') or 'no language found'}"
            language = job["language"]
        try:
            job = _post("/api/transcript/start", {"id": clip_id, "language": language})
        except urllib.error.HTTPError as e:
            if e.code == 409:
                return "The user corrected this transcript by hand: transcribing again would replace their corrections. Ask them first."
            raise
    while job.get("state") in ("waiting", "transcribing") and time.time() < deadline:
        time.sleep(2)
        job = _json("/api/transcript/status?id=" + q)
    if job.get("state") in ("waiting", "transcribing"):
        return f"Still {job['state']} ({int((job.get('progress') or 0) * 100)}%): call transcribe(clip_id) again to keep waiting."
    if job.get("state") != "done":
        return f"{job.get('state')}: {job.get('message', '')}"
    return f"Done ({job.get('name')}, {job.get('engine')}, {job.get('seconds')} s).\n" + transcript(clip_id)


@server.tool()
def save_summary(clip_id: str, summary: str, tags: list[str]) -> str:
    """Store a summary of what's said in a transcribed clip, with topic tags. Saved with the
    transcript next to the footage (marked as written over MCP), shown on the clip page, and used
    by search right away ("video where I talk about <topic>", "où je parle de <topic>").
    Read the clip's transcript() first.

    """ + SUMMARY_GUIDE
    try:
        r = _post("/api/transcript/summary", {"id": clip_id, "summary": summary, "tags": list(tags), "model": "mcp"})
    except urllib.error.HTTPError as e:
        return f"Not saved ({e.code}): {e.read().decode(errors='replace')[:200]}"
    s = (r.get("transcript") or {}).get("summary") or {}
    return (f"Saved: {s.get('text')}\ntopics: {', '.join(s.get('tags', []))}"
            + ("" if r.get("written") else "\n(kept on this Mac until the folder's index is free; written soon)"))


@server.tool()
def clips_needing_summary(folder: str | None = None, limit: int = 20) -> str:
    """Transcribed clips with no summary yet, or one older than a correction the user made: work
    through them with transcript() then save_summary(). folder: part of a folder name to narrow
    it down ("park-walk")."""
    path = f"/api/transcripts/todo?limit={max(1, min(int(limit), 200))}"
    if folder:
        path += "&folder=" + urllib.parse.quote(folder)
    r = _json(path)
    if not r["clips"]:
        return "Every transcribed clip has an up-to-date summary."
    lines = [f"{r['total']} clip(s) need a summary" + (f"; first {len(r['clips'])}:" if r["total"] > len(r["clips"]) else ":")]
    for c in r["clips"]:
        lines.append(f"- {c['id']} · {c['name']} · {c['folder']} · {c['language']} · {_tc(c.get('duration') or 0)} · "
                     f"{c['lines']} lines" + (" · summary older than a correction" if c["stale"] else ""))
    return "\n".join(lines)


@server.tool()
def correction_rules(language: str | None = None, disable: str | None = None, enable: str | None = None) -> str:
    """The automatic transcript fixes learned from the user's corrections (the same word or phrase
    corrected 2+ times becomes a rule, applied to new transcripts; fixed words stay marked), and
    the vocabulary Whisper is given as its prompt per language. To turn a rule off or on, pass
    its "from" text as disable= / enable= with its language."""
    if disable or enable:
        if not language:
            return "Say which language the rule is for (e.g. language='fr')."
        _post("/api/corrections/rule", {"language": language, "from": disable or enable, "enabled": bool(enable)})
    r = _json("/api/corrections")
    rules = [x for x in r["rules"] if not language or x.get("language") == language]
    lines = [f"{len(rules)} rule(s) (file next to {r['file']}):"]
    for x in rules:
        lines.append(f"- [{x.get('language')}] “{x['from']}” → “{x['to']}” · seen {x.get('count', 0)}×"
                     + ("" if x.get("enabled", True) else " · OFF") + ("" if x.get("auto", True) else " · added by hand"))
    for lang, p in r["prompts"].items():
        if p and (not language or lang == language):
            lines.append(f"Whisper prompt ({lang}): {p}")
    return "\n".join(lines)


@server.tool()
def correction_stats() -> str:
    """How much corrected speech there is to learn from: lines and hours of audio per language
    (each corrected line once), and how many automatic fixes exist. tools/export_training.py
    turns them into a dataset (audio cuts + metadata.jsonl) for fine-tuning later."""
    st = _json("/api/corrections")["stats"]
    lines = [f"{st['corrections']} corrected line(s); {st['rules']} rule(s), {st['enabled']} on."]
    for lang, v in st["languages"].items():
        lines.append(f"- {lang}: {v['lines']} lines, {v['hours']:.3f} h of audio")
    return "\n".join(lines)


@server.tool()
def clip_frames(clip_id: str, times: list[float] | None = None, count: int = 6, high_res: bool = False) -> list:
    """Frames from a clip, as images. times: seconds into the clip; if omitted, `count` frames
    spread over the whole clip (max 12). high_res=False uses the indexed thumbnails (instant,
    512 px, nearest indexed moment); high_res=True reads the original file from the NAS at the
    exact times (1280 px, colour-corrected like the app, a few seconds each)."""
    d = _json("/api/clip?id=" + urllib.parse.quote(clip_id))
    frames, dur = d.get("frames", []), d.get("duration") or 0
    if not times:
        count = max(1, min(int(count), 12))
        times = [dur * (k + 0.5) / count for k in range(count)] if dur else [f["t"] for f in frames[:count]]
    times = [max(0.0, min(float(t), max(dur - 0.1, 0))) for t in times[:12]]
    out = []
    for t in times:
        if high_res:
            src = d["path"]
            if not os.path.exists(src) and _remote():
                # Another Mac's library: its file over the network (ffmpeg reads only what it needs).
                src = f"{_conn['base']}/video/{urllib.parse.quote(clip_id, safe='')}?quality=original&token={_conn['token']}"
            jpeg = _frame_from_file(src, t, d.get("frameLut", d.get("lut")))
            if jpeg:
                out += [f"{_tc(t)} ({t:.1f}s), from the original",
                        Image(data=jpeg, format="jpeg")]
            else:
                out.append(f"{_tc(t)}: couldn't read the original (is the NAS connected?)")
        elif frames:
            f = min(frames, key=lambda f: abs(f["t"] - t))
            out += [f"{_tc(f['t'])} ({f['t']:.1f}s), indexed frame",
                    _thumb(f["thumb"])]
    return out or ["No frames."]


@server.tool()
def open_in_app(clip_id: str, time_seconds: float = 0) -> str:
    """Show the user the moment: opens the Video Finder app on this clip's page with the video playing
    from time_seconds. Use it once you've found the right moment."""
    d = _json("/api/clip?id=" + urllib.parse.quote(clip_id))
    link = _link(d["path"], time_seconds)
    r = subprocess.run(["open", link], capture_output=True, text=True)
    if r.returncode != 0:
        return f"Couldn't open the app ({r.stderr.strip()}). Link: {link}"
    return f"Opened {d['name']} at {_tc(time_seconds)} in Video Finder."


@server.tool()
def show_in_app(title: str, clips: list[str]) -> str:
    """Show the user several candidates at once: the Video Finder app displays them as its grid, each
    clip starting at its moment (hover plays from there, click opens it). clips: up to 40 entries
    "clip_id@seconds" in the order you want them, best first. title: a few words shown above."""
    items = []
    for entry in clips[:40]:
        cid, _, t = entry.partition("@")
        d = _json("/api/clip?id=" + urllib.parse.quote(cid.strip()))
        items.append({"path": d["path"], "t": float(t or 0)})
    support = Path.home() / "Library/Application Support/Video Finder"
    support.mkdir(parents=True, exist_ok=True)
    f = support / "from-claude.json"
    f.write_text(json.dumps({"title": title, "items": items}))
    link = "videofinder://show?" + urllib.parse.urlencode({"file": str(f)}, quote_via=urllib.parse.quote)
    r = subprocess.run(["open", link], capture_output=True, text=True)
    return (f"Showing {len(items)} clips in Video Finder: “{title}”." if r.returncode == 0
            else f"Couldn't open the app ({r.stderr.strip()}).")


@server.tool()
def refine_keywords(clip_id: str, add: list[str] | None = None, remove: list[str] | None = None) -> str:
    """Correct what a clip is found for. ONLY call this after the user approved this exact change in the
    conversation: show the user the clip, the words to add and the words to remove, and wait for a yes.

    add: the user's keywords for the clip ("riding uphill", "bike ride"); the clip ranks first for
    searches with them. remove: wrong words (an action, something "in the picture", a sound, or
    one of the user's keywords): the user's keywords are deleted; found ones are hidden and the clip stops
    matching searches for them. Everything stays undoable on the clip page ("Hidden for")."""
    d = _json("/api/clip?id=" + urllib.parse.quote(clip_id))
    add = [w.strip() for w in add or [] if w.strip()]
    remove = [w.strip() for w in remove or [] if w.strip()]
    if not add and not remove:
        return "Nothing to change."
    low = lambda xs: {x.lower() for x in xs}
    tags = [t for t in d.get("tags", []) if t.lower() not in low(remove)]
    tags += [w for w in add if w.lower() not in low(tags)]
    hide = [w for w in remove if w.lower() not in low(d.get("tags", []))]  # found words: hide them
    nots = d.get("not", []) + [w for w in hide if w.lower() not in low(d.get("not", []))]
    try:
        out = _post("/api/clip/user", {"id": clip_id, "tags": tags, "not": nots})
    except Exception as e:
        return f"Couldn't save ({e}): is the NAS connected?"
    return (f"{d['name']}: keywords now {', '.join(out.get('tags', [])) or 'none'}"
            + (f"; hidden for {', '.join(out.get('not', []))}" if out.get("not") else "")
            + f". Actions shown: {', '.join(out.get('actions', [])[:8]) or 'none'}.")


def _lut_text(d: dict) -> str:
    lines = ["Cameras and log profiles in the library, and the LUT each gets now:"]
    for c in d.get("cameras", []):
        mine = next((r for r in d.get("rules", []) if (not r["camera"] or r["camera"].lower() == c["camera"].lower())
                     and (not r["gamma"] or r["gamma"].lower() in c["gamma"].lower())), None)
        how = "your rule" if mine else "built in"
        lines.append(f"- {c['camera'] or '(no camera)'} · {c['gamma'] or 'no log profile'} · {c['clips']} clips: "
                     f"{c['lut'] or 'no LUT'} ({how}" + (f"; built in would be {c['builtin'] or 'none'}" if mine else "")
                     + (", thumbnails have Sony's LUT baked in" if c.get("baked") else "") + ")")
    lines.append("Your rules (first match wins): " + ("; ".join(
        f"{r['camera'] or 'any camera'} + {r['gamma'] or 'any profile'} -> {r['lut'] or 'no LUT'}"
        for r in d.get("rules", [])) or "none"))
    lines.append("LUT files: " + (", ".join(d.get("files", [])) or "none") + f" (in {d.get('dir')})")
    return "\n".join(lines)


@server.tool()
def lut_settings() -> str:
    """Which LUT (log -> normal colour) each camera and log profile in the library gets, the user's own
    rules (Settings → LUTs in the app) and the LUT files available. Read-only."""
    return _lut_text(_json("/api/luts"))


@server.tool()
def set_lut(camera: str, gamma: str = "", lut: str | None = None, file: str | None = None,
            built_in: bool = False) -> str:
    """Choose the LUT for a camera (and optionally one log profile), like Settings → LUTs in the app.
    ONLY after the user approved this exact change. Names as lut_settings shows them.

    camera: the camera as listed ("" = any camera, then gamma is required). gamma: a log profile
    ("D-Log M", "s-log3"…; "" = all of that camera's clips). Then exactly one of:
    lut: a LUT file already available (as listed, e.g. "custom/Mini4Pro.cube"), or "" for no LUT;
    file: an absolute path to a .cube on this Mac (with another Mac's library: a path on that Mac),
    copied into luts/custom/ and used; built_in=True: remove the user's rule (back to the default).
    Takes effect at once in the app, the iPhone, exports and clip_frames."""
    if sum([lut is not None, file is not None, built_in]) != 1:
        return "Give exactly one of lut, file or built_in=True."
    try:
        if file is not None:
            lut = _post("/api/luts/import", {"path": file})["name"]
        d = _post("/api/luts", {"camera": camera, "gamma": gamma, "lut": None if built_in else lut})
    except urllib.error.HTTPError as e:
        return f"Not changed: {json.loads(e.read() or b'{}').get('error', e)}"
    return "Saved.\n" + _lut_text(d)


@server.tool()
def sync_clips(clip_a: str, time_a: float, clip_b: str, time_b: float) -> str:
    """Put a camera on the shoot's timeline from one pair. ONLY after the user approved it. clip_a/time_a
    and clip_b/time_b: two clips from different cameras (ids from search_footage) and the seconds
    in each that show the same moment (from check_sync_pair: exact). clip_a may be from any camera
    already synced; every clip of the other camera is then placed by its clock (spot-checked by
    sound). Runs in the background (a minute or more); same_moment works once it's done."""
    a = _json("/api/clip?id=" + urllib.parse.quote(clip_a))
    b = _json("/api/clip?id=" + urllib.parse.quote(clip_b))
    if a.get("shoot") != b.get("shoot"):
        return "Those clips are from different shoots: sync works within one shoot folder."
    if msg := _needs_files(a["shoot"], "sync_clips"):
        return msg
    shoot = Path(a["shoot"])
    rel = lambda d: str(Path(d["path"]).relative_to(shoot))
    log = Path.home() / "Library/Application Support/Video Finder/sync.log"
    with open(log, "a") as f:
        subprocess.Popen([str(ROOT / ".venv/bin/python"), "-m", "vf.sync", str(shoot), rel(a), str(time_a), rel(b), str(time_b)],
                         cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    return (f"Syncing {b['camera'] or 'that camera'} to {a['camera'] or 'the first camera'} in {shoot.name} "
            f"(a few minutes; log: {log}).")


PHONE_WORDS = ("phone", "smartphone", "selfie", "film", "record", "camera")


@server.tool()
def sync_candidates(clip_id: str, camera: str, hours: list[int] | None = None) -> str:
    """Where to look to sync `camera` (a track name like "Apple iPhone 15 Pro", as the timeline
    shows it) with the cameras already synced in clip_id's shoot. For each whole-hour gap (default
    -3..+3 h): how many of its clips would overlap a synced clip, the best pairs (with what each
    shows and the time in each), and phone moments (a synced clip where the user holds/films with a phone
    within 2 min of one of its clips starting). Then confirm the best pairs with check_sync_pair."""
    sys.path.insert(0, str(ROOT))
    from vf import sync as S
    d = _json("/api/clip?id=" + urllib.parse.quote(clip_id))
    if msg := _needs_files(d["shoot"], "sync_candidates"):
        return msg
    shoot = Path(d["shoot"])
    clips = S.shoot_clips(shoot)
    state = S.read(shoot)
    placed = {k: v["start"] for k, v in state.get("clips", {}).items()}
    ids = {Path(c["path"]).as_posix(): c["id"] for c in _json(f"/api/timeline?id={urllib.parse.quote(clip_id)}")["clips"]}
    mine = S.main_stretch([c for c in clips if S.camera_of(c) == camera], lambda c: c["start"])
    synced = [c for c in clips if c["rel"] in placed and S.camera_of(c) != camera]
    if not mine:
        return f"No clips from '{camera}' in {shoot.name}. Tracks: " + ", ".join(sorted({S.camera_of(c) for c in clips}))
    if not synced:
        return "Nothing in this shoot is synced yet: sync two other cameras first (or use sync_camera)."
    det = {}
    def what(c):
        if c["rel"] not in det:
            cid = ids.get(Path(c["path"]).as_posix())
            x = _json("/api/clip?id=" + urllib.parse.quote(cid)) if cid else {}
            det[c["rel"]] = (cid, ", ".join(x.get("actions", [])[:5]) or ", ".join(x.get("keywords", [])[:5]))
        return det[c["rel"]]
    already = state.get("cameras", {}).get(camera)
    here = dict(state.get("cameras", {}))
    when = sorted(placed.values())[len(placed) // 2] if placed else 0
    known = S.known_gaps(camera, here, when)
    out = [f"{camera}: {len(mine)} clips; synced cameras: {', '.join(sorted({S.camera_of(c) for c in synced}))}"
           + (f"; currently placed at {already:+.2f}s" if already is not None else "")]
    if known:
        out.append("Gaps measured on other shoots (try these first with check_sync_pair):")
        out += [f"  {off:+.2f}s: {label}" for off, label in known]
    for k in hours if hours is not None else sorted(range(-3, 4), key=abs):
        gap = k * 3600.0
        pairs, phones = [], []
        for c in mine:
            a = c["start"] + gap
            for r in synced:
                r0 = placed[r["rel"]]
                o = min(a + c["duration"], r0 + r["duration"]) - max(a, r0)
                if o > 3:
                    pairs.append((o, r, c, max(a, r0) - r0, max(a, r0) - a))
                if -120 <= a - r0 <= r["duration"] + 120 and any(w in what(r)[1].lower() for w in PHONE_WORDS):
                    phones.append((r, c, a - r0))
        out.append(f"\n{k:+d} h: {len(pairs)} overlapping pairs, {len(phones)} phone moments")
        for o, r, c, tr, tc in sorted(pairs, key=lambda p: -p[0])[:5]:
            out.append(f"  overlap {o:.0f}s: {what(r)[0]} @{tr:.1f}s [{what(r)[1]}]  ~  {what(c)[0]} @{tc:.1f}s [{what(c)[1]}]")
        # Phone clips starting while the other camera sees the phone come out first.
        phones.sort(key=lambda p: (not (0 <= p[2] <= p[0]["duration"]), abs(p[2])))
        for r, c, at in phones[:5]:
            out.append(f"  phone: {what(r)[0]} [{what(r)[1]}]: {c['rel']} starts at {at:+.0f}s into it")
    return "\n".join(out)


@server.tool()
def clock_history(camera: str | None = None) -> str:
    """Camera clock gaps measured on every synced shoot in the library (all years), from the sync
    files beside the footage. Start a new sync from the gap measured nearest in time between the
    same two cameras, then confirm by sound (clocks can drift, or a time zone setting can be right
    in winter and an hour off in summer). camera: only gaps involving it."""
    sys.path.insert(0, str(ROOT))
    from vf import sync as S
    roots = [r for r in json.loads((SUPPORT / "roots.json").read_text())] if (SUPPORT / "roots.json").exists() else []
    if msg := _needs_files(roots[0] if roots else "/nonexistent", "clock_history"):
        return msg
    out = []
    for h in sorted(S.history(), key=lambda h: h["date"]):
        cams = {k: v for k, v in h["cameras"].items() if not k.startswith("? ")}
        names = sorted(cams)
        lines = []
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                if camera and camera not in (a, b):
                    continue
                ahead = cams[a] - cams[b]  # how far b's clock reads ahead of a's at the same moment
                lines.append(f"  {b}'s clock reads {abs(ahead):.2f}s {'ahead of' if ahead >= 0 else 'behind'} {a}'s"
                             + ("" if a in h["exact"] and b in h["exact"] else " (approximate)"))
        if lines:
            day = __import__("datetime").datetime.fromtimestamp(h["date"]).strftime("%Y-%m-%d")
            out.append(f"{Path(h['shoot']).name} ({day}):\n" + "\n".join(lines))
    return "\n".join(out) or "No synced shoots yet."


@server.tool()
def sync_clues(clip_id: str, camera: str) -> str:
    """LOW PRIORITY, last resort: rare words that `camera` and the synced cameras both use in their
    descriptions ("stand on deck", "cross bridge"), with the clock gap each implies and which
    whole hour gets the most votes. Tested on one bike ride shoot, only ~1-3 clues in 100 land
    within a few minutes of the truth (a day on a bike is described the same way all day, and each
    camera describes its own angle), so treat it as where to look, never as the answer: check
    pairs with clip_frames and check_sync_pair. More useful on days with unique moments."""
    r = _json(f"/api/sync_clues?id={urllib.parse.quote(clip_id)}&camera={urllib.parse.quote(camera)}")
    if not r.get("clues"):
        return "No rare word described on both sides."
    out = ["Votes by whole-hour gap (weak evidence): " + ", ".join(f"{k} {v}" for k, v in r["votes"].items())]
    for c in r["clues"][:15]:
        out.append(f"  {c.get('mine', c.get('idea'))!r} ~ {c.get('other', c.get('idea'))!r}: {c['near_hours']:+d} h {c['off_hours']:+d}s | "
                   f"{c['mine_clip']} @{c['mine_t']}s ~ {c['other_clip']} @{c['other_t']}s")
    return "\n".join(out)


@server.tool()
def check_sync_pair(clip_a: str, clip_b: str, b_starts_at: float, window: float = 60) -> str:
    """Do these two clips (different cameras) share sound, with clip_b starting about `b_starts_at`
    seconds into clip_a (negative = before)? Searches +-window seconds by matching sharp sounds
    (voice, clicks; wind is ignored). A real match is several times clearer than the next best and
    lands near the guess."""
    sys.path.insert(0, str(ROOT))
    from vf import sync as S
    a = _json("/api/clip?id=" + urllib.parse.quote(clip_a))
    b = _json("/api/clip?id=" + urllib.parse.quote(clip_b))
    if msg := _needs_files(a["path"], "check_sync_pair"):
        return msg
    m = S.match(S.full_sound(Path(a["path"])), S.full_sound(Path(b["path"])), b_starts_at - window, b_starts_at + window)
    if not m:
        return "They don't overlap there (or one has no sound)."
    lag, ratio = m
    off = lag - b_starts_at
    # A peak that lands right on the clocks' prediction is unlikely by chance in a 2-minute window,
    # even when it's only a bit clearer than the rest (wind, road noise).
    if ratio >= 3:
        verdict = "clear match"
    elif (ratio >= 1.3 and abs(off) <= 1.5) or (ratio >= 1.15 and abs(off) <= 1.0):
        verdict = "likely match: it lands on the clocks' prediction; confirm with a second pair"
    elif ratio >= 2:
        verdict = "possible match, but away from the prediction: confirm with a second pair"
    else:
        verdict = "no clear match"
    return (f"{b['name']} starts {lag:+.2f}s into {a['name']} ({off:+.2f}s from the guess); "
            f"{ratio:.1f}x clearer than any other alignment: {verdict}.")


@server.tool()
def sync_camera(clip_id: str, camera: str) -> str:
    """Let the engine sync `camera` in clip_id's shoot by itself (whole hours by sound, then the
    whole day's sound, pictures, keywords). ONLY after the user approved it. Runs in the background;
    poll with sync_status."""
    job = _post("/api/sync", {"id": clip_id, "track": camera})
    return f"Started: {job.get('state')}. Check with sync_status."


@server.tool()
def sync_status(clip_id: str) -> str:
    """The sync running (or just finished) in clip_id's shoot: state, message, suggested pairs."""
    j = _json("/api/sync_status?id=" + urllib.parse.quote(clip_id))
    pairs = "; ".join(f"{p['a']} ~ {p['b']} ({p['apart']:.0f}s apart)" for p in j.get("suggestions", [])[:5])
    return f"{j.get('state')}: {j.get('message') or ''}" + (f"\nTry lining up: {pairs}" if pairs else "")


@server.tool()
def same_moment(clip_id: str, time_seconds: float, show: bool = False) -> str:
    """Every angle of a synced shoot (see sync_clips) at this moment: the clips recording then and
    the time in each. show=True opens them side by side in the Video Finder app."""
    r = _json(f"/api/same_moment?id={urllib.parse.quote(clip_id)}&t={time_seconds}")
    clips = r.get("clips", [])
    if not clips:
        return "This clip's shoot isn't synced (or no other camera was recording then). Use sync_clips first."
    if show:
        subprocess.run(["open", "videofinder://moment?" + urllib.parse.urlencode(
            {"id": clip_id, "t": f"{time_seconds:.2f}"}, quote_via=urllib.parse.quote)])
    return "\n".join(f"{c['name']} ({c.get('camera') or '?'}) at {_tc(c['frames'][0]['t'])} · "
                     f"id {c['id']}" for c in clips)


@server.tool()
def people(person: str | None = None, limit: int = 20, faces: bool = False) -> list:
    """The people found in the footage (faces grouped by who they are), or with person= (a name or
    a group id) the clips that person is in, most appearances first. faces=True adds a face
    picture per group / clip. Named people also work inside search_footage queries."""
    limit = max(1, min(int(limit), 50))
    lst = _json("/api/people")
    if not person:
        if not lst["people"]:
            return ["No people found yet (python -m vf.faces hasn't run, or found no one twice)."]
        named = sum(1 for p in lst["people"] if p["name"])
        out = [f"{len(lst['people'])} people ({named} named) from {lst['faces']} faces. Top {limit}:"]
        for p in lst["people"][:limit]:
            out.append(f"- {p['name'] or 'unnamed'} (id {p['id']}): {p['clips']} clips, {p['faces']} faces")
            if faces:
                out.append(_thumb(p["face"]))
        return out
    want = person.strip().lower()
    match = next((p for p in lst["people"] if p["id"] == want or (p["name"] or "").lower() == want), None) \
        or next((p for p in lst["people"] if (p["name"] or "").lower().startswith(want)), None)
    if not match:
        return [f"No person called “{person}”. Named: "
                + (", ".join(p["name"] for p in lst["people"] if p["name"]) or "none yet")]
    r = _json("/api/person?id=" + urllib.parse.quote(match["id"]))
    out = [f"{match['name'] or 'unnamed (id ' + match['id'] + ')'}: {len(r['results'])} clips. Top {limit}:"]
    for n, c in enumerate(r["results"][:limit], 1):
        f = c["frames"][0] if c["frames"] else {"t": 0}
        folder = str(Path(c["path"]).parent).split("/Photos/")[-1]
        out.append(f"{n}. {c['name']} — {folder}\n   id: {c['id']} · {(c.get('date') or '')[:10]}"
                   f" · seen at {', '.join(_tc(x['t']) for x in c['frames'][:6])}")
        if faces and c["frames"]:
            out.append(_thumb(f["thumb"]))
    return out


def _frame_from_file(path: str, t: float, lut: str | None) -> bytes | None:
    sys.path.insert(0, str(ROOT))
    from vf import luts
    from vf.extract import tools
    ffmpeg = tools()[0]
    vf = "scale=1280:-2"
    if lut == luts.SONY:  # Sony's LUT is "full in, full out": keep the code values as recorded
        vf += f":in_range=full:out_range=full:in_color_matrix=bt709,format=rgb48le,lut3d='{luts.DIR / lut}'"
    elif lut:
        vf += f",format=rgb48le,lut3d='{luts.DIR / lut}'"
    try:
        p = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1",
                            "-vf", vf, "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                           capture_output=True, timeout=120)
        return p.stdout or None
    except (subprocess.TimeoutExpired, OSError):
        return None


if __name__ == "__main__":
    server.run()
