"""Ask Claude: smart search with Claude Haiku, run by the engine (POST /api/ask).

Haiku searches the library the way Claude does through the MCP server (vf/mcp_server.py): it
runs searches, reads what's known about the promising clips, looks at a contact sheet when the
text isn't enough, and answers with an ordered list of clips (and the moment in each). The tools
run in-process against the engine's loaded library, never over HTTP.

The API key lives in the macOS Keychain (Settings → Claude in the app), read at each ask so
setting it needs no restart; ANTHROPIC_API_KEY is the fallback.
"""
import base64
import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw

MODEL = "claude-haiku-5-5"
EFFORT = "low"  # fast; Haiku 5.5's default is medium
MAX_ROUNDS = 6  # tool rounds before it must answer
TIME_LIMIT = 60.0  # seconds for the whole ask
SEARCH_LIMIT = 12
SHEET_LONG_SIDE = 1024  # images are billed by pixels: keep the contact sheet near 1 MP
SHEET_MAX_PIXELS = 1_150_000
SHEET_FRAMES = 12

KEYCHAIN_SERVICE = "Video Finder"
KEYCHAIN_ACCOUNT = "anthropic-api-key"
KEY_TTL = 30.0  # seconds: a key set or removed in the app is picked up this fast

USAGE_LOG = Path.home() / "Library/Application Support/Video Finder/ask-usage.jsonl"

# Claude Haiku 5.5, $ per million tokens. Two rate cards by prompt length (input + cache reads +
# cache writes of one request); cache reads are 0.1x the input rate, 5-minute cache writes 1.25x.
PRICES = {"small": (0.10, 0.50), "large": (0.50, 2.50)}
LARGE_PROMPT = 100_000
CACHE_READ = 0.1
CACHE_WRITE = 1.25


class NoKey(Exception):
    pass


class AskError(Exception):
    """The API call failed; the message is short enough to show as-is."""


# ---------------------------------------------------------------- key

_key = {"value": None, "at": 0.0}
_key_lock = threading.Lock()


def api_key() -> str | None:
    """The key from the Keychain (cached a few seconds), else ANTHROPIC_API_KEY. Never logged."""
    with _key_lock:
        if time.time() - _key["at"] > KEY_TTL:
            value = None
            try:
                r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                                    "-a", KEYCHAIN_ACCOUNT, "-w"], capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    value = r.stdout.strip() or None
            except (OSError, subprocess.TimeoutExpired):
                pass
            _key.update(value=value, at=time.time())
        return _key["value"] or os.environ.get("ANTHROPIC_API_KEY") or None


# ---------------------------------------------------------------- cost

def cost_usd(usage) -> float:
    """Dollars for one response's usage (fields as in the API's `usage`)."""
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    pin, pout = PRICES["large" if inp + read + write > LARGE_PROMPT else "small"]
    return (inp * pin + read * pin * CACHE_READ + write * pin * CACHE_WRITE + out * pout) / 1e6


# ---------------------------------------------------------------- tool output

def _tc(t: float) -> str:
    t = int(t or 0)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _folder(c) -> str:
    return str(Path(c["path"]).parent).split("/Photos/")[-1]  # search results carry no "folder"


def _short(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _one_line(d) -> str:
    """What the clip shows, in one line: its description, else its actions and keywords."""
    if d.get("description"):
        return _short(d["description"], 150)
    bits = d.get("actions", [])[:5] + d.get("keywords", [])[:5]
    return _short(", ".join(bits), 150) if bits else "(not described yet)"


def _index(lib):
    return {c["id"]: ci for ci, c in enumerate(lib.clips)}


def format_search(lib, query: str, limit: int = SEARCH_LIMIT, best: dict | None = None) -> str:
    """The search as Haiku sees it: a compact numbered list, best first. `best` collects each
    listed clip's best moment (seconds), for answers that don't give one."""
    limit = max(1, min(int(limit or SEARCH_LIMIT), 20))
    r = lib.search(query)
    ix = _index(lib)
    clips = [(c, c.get("group") or "match") for c in r["results"]] + [(c, "weak") for c in r.get("maybe", [])]
    if not clips:
        return f"No clips found for “{query}”."
    head = (f"{len(r['results'])} results for “{query}”" + (f" (dates: {r['dateLabel']})" if r.get("dateLabel") else "")
            + (f", plus {len(r.get('maybe', []))} weaker" if r.get("maybe") else "") + f". Top {min(limit, len(clips))}:")
    lines = [head]
    for n, (c, kind) in enumerate(clips[:limit], 1):
        f = c["frames"][0] if c["frames"] else {"t": 0}
        if best is not None:
            best.setdefault(c["id"], f["t"])
        d = lib.details(ix[c["id"]])
        why = "+".join(f.get("why", [])) or "listed"
        tags = f" · the user's keywords: {', '.join(d['tags'])}" if d.get("tags") else ""
        lines.append(f"{n}. {c['id']} · {c['name']} · {_folder(c)} · {(c.get('date') or '')[:10]} · "
                     f"{c.get('camera') or '?'} · {_tc(c.get('duration') or 0)} · best {f['t']:.1f}s · "
                     f"{kind} ({why}){tags}\n   {_one_line(d)}"
                     + (f"\n   said: “{_short(c['said'], 160)}”" if c.get("said") else "")
                     + (f"\n   what's said, in short: {_short(d['summary'], 220)}" if d.get("summary") else ""))
    return "\n".join(lines)


def format_details(lib, clip_id: str) -> str:
    ci = _index(lib).get(clip_id)
    if ci is None:
        return f"No clip with id {clip_id}."
    c, d = lib.clips[ci], lib.details(ci)
    lines = [f"{c['name']} · {_folder(c)} · {(c.get('date') or '')[:16]} · {c.get('camera') or '?'} · "
             f"{_tc(c.get('duration') or 0)} long"]
    for key, label in (("description", "description"), ("actions", "actions"), ("keywords", "in the picture"),
                       ("sounds", "sounds"), ("tags", "the user's keywords"), ("summary", "what's said (summary)"),
                       ("topics", "topics talked about")):
        v = d.get(key)
        if v:
            lines.append(f"{label}: {_short(v, 400) if isinstance(v, str) else ', '.join(v)}")
    if d.get("favorite"):
        lines.append("favorite: yes")
    # Described moments, with their time span: where to put t.
    moments = sorted(c.get("captions", []), key=lambda x: x.get("t0") or 0)
    if moments:
        lines.append("moments:")
        for m in moments[:14]:
            what = m.get("description") or ", ".join((m.get("actions") or [])[:5])
            lines.append(f"  {m.get('t0', 0):.1f}-{m.get('t1', 0):.1f}s ({m.get('kind', 'moment')}): {_short(what, 160)}")
    ts = [f["t"] for f in c["frames"]]
    lines.append("indexed frames at: " + ", ".join(f"{t:.1f}s" for t in ts) if len(ts) <= 30 else
                 f"{len(ts)} indexed frames from {ts[0]:.1f}s to {ts[-1]:.1f}s")
    return "\n".join(lines)


def format_similar(lib, clip_id: str, limit: int = 8) -> str:
    ci = _index(lib).get(clip_id)
    if ci is None:
        return f"No clip with id {clip_id}."
    sims = lib.similar(ci, n=limit)
    if not sims:
        return "No clip looks clearly alike."
    ix = _index(lib)
    lines = []
    for n, s in enumerate(sims, 1):
        d = lib.details(ix[s["id"]])
        lines.append(f"{n}. {s['id']} · {s['name']} · {_folder(lib.clips[ix[s['id']]])} · {(s.get('date') or '')[:10]} · "
                     f"{s.get('camera') or '?'} · {_tc(s.get('duration') or 0)}\n   {_one_line(d)}")
    return "\n".join(lines)


def contact_sheet(lib, clip_id: str, thumb, n: int = SHEET_FRAMES) -> tuple[bytes, list[float]] | None:
    """One JPEG grid of the clip's stored thumbnails (evenly spread, up to n), each stamped with
    its time, at most SHEET_LONG_SIDE px on the long side and SHEET_MAX_PIXELS in all.
    `thumb(frame)` returns a thumbnail's JPEG bytes (what /thumb/ serves)."""
    ci = _index(lib).get(clip_id)
    if ci is None:
        return None
    frames = lib.clips[ci]["frames"]
    if len(frames) > n:
        frames = [frames[round(k * (len(frames) - 1) / (n - 1))] for k in range(n)]
    tiles = []
    for f in frames:
        try:
            data = thumb(f)
            if data:
                tiles.append((f["t"], Image.open(io.BytesIO(data)).convert("RGB")))
        except Exception:
            continue
    if not tiles:
        return None
    k = len(tiles)
    aspect = tiles[0][1].width / max(tiles[0][1].height, 1)
    cols = min(k, 4 if aspect >= 1 else 6)
    rows = -(-k // cols)
    # Fit the whole grid inside the long-side and pixel budgets.
    cw = SHEET_LONG_SIDE / cols
    ch = cw / aspect
    scale = min(1.0, SHEET_LONG_SIDE / (ch * rows), (SHEET_MAX_PIXELS / (cw * cols * ch * rows)) ** 0.5)
    cw, ch = max(1, int(cw * scale)), max(1, int(ch * scale))
    sheet = Image.new("RGB", (cw * cols, ch * rows), "black")
    draw = ImageDraw.Draw(sheet)
    for i, (t, im) in enumerate(tiles):
        im.thumbnail((cw, ch))
        x, y = (i % cols) * cw, (i // cols) * ch
        sheet.paste(im, (x + (cw - im.width) // 2, y + (ch - im.height) // 2))
        label = f"{t:.1f}s"
        draw.rectangle((x, y, x + 8 + 7 * len(label), y + 16), fill="black")
        draw.text((x + 4, y + 2), label, fill="white")
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=80)
    return buf.getvalue(), [t for t, _ in tiles]


def results_for(lib, picks: list, best: dict | None = None, limit: int = SEARCH_LIMIT) -> list:
    """Haiku's picks as /api/search results: the clip's summary with the frame nearest the
    moment it chose (else its best search moment), plus why. Unknown ids and repeats are dropped."""
    ix = _index(lib)
    out, seen = [], set()
    for p in picks:
        ci = ix.get(p.get("id"))
        if ci is None or ci in seen or not lib.clips[ci]["frames"]:
            continue
        seen.add(ci)
        t = p.get("t")
        if t is None and best:
            t = best.get(p["id"])
        frames = lib.clips[ci]["frames"]
        f = min(frames, key=lambda f: abs(f["t"] - t)) if t is not None else frames[len(frames) // 2]
        out.append({**lib.summary(ci, [f]), "group": "match", "why": (p.get("why") or "").strip()})
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- the agent

SYSTEM = """You find clips in the user's video footage library (filmed on cameras such as Sony, DJI, Insta360 and iPhone), organised in shoot folders named by date and topic (e.g. "2025/2025-06-04-park-day"). "Me" or "I" in a question is the user.

Tools:
- search: the library's own search. It matches the picture (an image model), what was heard, written descriptions of each clip, the user's keywords, dates ("summer 2025", "June 4", "2024"), cameras ("sony", "dji", "iphone", "insta360"), folder words ("day in the life"), "in:<folder name>" for exactly one folder, "favorites", and file names. Write queries as short visual phrases ("drone over a park at sunset", "flipping a coin"); put the sound first for sound-only searches ("the sound of rain"). It also reads what's said in transcribed clips: words in quotes ("\"on va au garage\"") search the exact words spoken, and "where I talk about <topic>" / "où je parle de <topic>" searches what clips are about (their summaries and topics). "match" results are said by a description or the user's keywords; "said" ones by what's said in the clip (its line is shown); "similar" only look alike; "weak" barely stand out.
- clip_details: a clip's description, actions, objects, sounds, the user's keywords, and its described moments with time spans. Use it to check a promising clip and choose the moment.
- contact_sheet: one image of a clip's stored frames, each stamped with its time. Only when the text can't settle whether the clip shows what was asked.
- similar: clips that look like a given clip.

How to search well:
1. Start with one search using the asker's words, then try one or two rephrasings or narrower/wider searches when the first is thin (a synonym, the place, the action alone, a folder or date).
2. Read the descriptions in the list; check details only for the clips you're unsure of. Prefer clips where the action really happens over ones that merely look alike.
3. Stop as soon as you have good answers. Be quick: few tool calls, no commentary.

Answer with the best clips first, at most the number asked for, only clips that fit (none is fine). For each: its id exactly as listed, t = seconds into the clip where the moment is (from the best moment or a described moment), and why = one short line saying what it shows. answer = one short sentence for the user (what you found, or that nothing fits)."""

TOOLS = [
    {"name": "search", "description": "Search the footage library. Returns a numbered list (best first) with each clip's id, file, folder, date, camera, length, best moment and a one-line description.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "What to look for, e.g. 'riding downhill summer 2025' or 'cooking in:day in the life'."},
         "limit": {"type": "integer", "description": "How many clips to list (1-20, default 12)."}},
         "required": ["query"], "additionalProperties": False}},
    {"name": "clip_details", "description": "What is known about one clip: description, actions, objects, sounds, the user's keywords, and described moments with their time spans.",
     "input_schema": {"type": "object", "properties": {"clip_id": {"type": "string"}},
                      "required": ["clip_id"], "additionalProperties": False}},
    {"name": "contact_sheet", "description": "One image showing the clip's stored frames in a grid, each stamped with its time in seconds. Costs more than text: use it only when the descriptions can't decide.",
     "input_schema": {"type": "object", "properties": {"clip_id": {"type": "string"}},
                      "required": ["clip_id"], "additionalProperties": False}},
    {"name": "similar", "description": "Clips that look like this one (same shoot first).",
     "input_schema": {"type": "object", "properties": {"clip_id": {"type": "string"}},
                      "required": ["clip_id"], "additionalProperties": False}},
]

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "results": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"},
                           "t": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                           "why": {"type": "string"}},
            "required": ["id", "t", "why"], "additionalProperties": False}},
    },
    "required": ["answer", "results"], "additionalProperties": False,
}


def run_tool(lib, name: str, args: dict, thumb, best: dict):
    """A tool's result as tool_result content (text, or text + one image)."""
    try:
        if name == "search":
            return format_search(lib, str(args.get("query", "")), args.get("limit") or SEARCH_LIMIT, best)
        if name == "clip_details":
            return format_details(lib, str(args.get("clip_id", "")))
        if name == "similar":
            return format_similar(lib, str(args.get("clip_id", "")))
        if name == "contact_sheet":
            sheet = contact_sheet(lib, str(args.get("clip_id", "")), thumb)
            if not sheet:
                return "No frames for that clip."
            jpeg, times = sheet
            return [{"type": "text", "text": "Frames at " + ", ".join(f"{t:.1f}s" for t in times)},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.standard_b64encode(jpeg).decode()}}]
        return f"Unknown tool {name}."
    except Exception as e:  # a tool failing shouldn't end the ask
        return f"Error: {e}"


def _parse(message) -> dict | None:
    text = "".join(b.text for b in message.content if b.type == "text").strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def ask(lib, question: str, max_results: int = SEARCH_LIMIT, thumb=None, today: str | None = None) -> dict:
    """Run one ask. Returns {"answer", "picks", "best", "usage", "rounds"}; raises NoKey or AskError."""
    import anthropic  # only needed here: the engine starts without it

    key = api_key()
    if not key:
        raise NoKey()
    client = anthropic.Anthropic(api_key=key, max_retries=1)
    start = time.time()
    max_results = max(1, min(int(max_results or SEARCH_LIMIT), 20))
    # Today's date goes in the question, never the system prompt, so the cached prefix never changes.
    messages = [{"role": "user", "content": f"Today is {today or time.strftime('%Y-%m-%d')}. "
                                            f"Find at most {max_results} clips: {question}"}]
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0}
    best = {}
    rounds = 0
    while True:
        left = TIME_LIMIT - (time.time() - start)
        last = rounds >= MAX_ROUNDS or left < 15
        if last and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
            messages[-1]["content"].append({"type": "text", "text": "No more tool calls: give your final answer now."})
        try:
            msg = client.with_options(timeout=max(left, 10)).messages.create(
                model=MODEL,
                max_tokens=4096,
                system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                tools=TOOLS,
                tool_choice={"type": "none"} if last else {"type": "auto"},
                output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
                cache_control={"type": "ephemeral"},  # also caches the conversation so far, round to round
                messages=messages,
            )
        except anthropic.AuthenticationError:
            raise AskError("The Claude API key was refused: set it again in Video Finder's Settings.")
        except anthropic.PermissionDeniedError:
            raise AskError("This API key isn't allowed to use Claude Haiku.")
        except anthropic.RateLimitError:
            raise AskError("Claude is rate limited right now: try again in a minute.")
        except anthropic.APITimeoutError:
            raise AskError("Claude took too long to answer.")
        except anthropic.APIConnectionError:
            raise AskError("Couldn't reach Claude: is the Mac online?")
        except anthropic.APIStatusError as e:
            raise AskError(f"Claude API error {e.status_code}: {_short(getattr(e, 'message', '') or str(e), 160)}")
        u = msg.usage
        usage["input_tokens"] += u.input_tokens or 0
        usage["output_tokens"] += u.output_tokens or 0
        usage["cache_read_tokens"] += u.cache_read_input_tokens or 0
        usage["cache_write_tokens"] += u.cache_creation_input_tokens or 0
        usage["cost_usd"] += cost_usd(u)
        if msg.stop_reason == "refusal":
            raise AskError("Claude declined this question.")
        calls = [b for b in msg.content if b.type == "tool_use"]
        if msg.stop_reason != "tool_use" or not calls or last:
            data = _parse(msg)
            if data is None:
                raise AskError("Claude's answer couldn't be read." if msg.stop_reason != "max_tokens"
                               else "Claude's answer was cut off.")
            usage["cost_usd"] = round(usage["cost_usd"], 6)
            return {"answer": str(data.get("answer", "")), "picks": data.get("results") or [], "best": best,
                    "usage": usage, "rounds": rounds}
        rounds += 1
        messages.append({"role": "assistant", "content": msg.content})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": run_tool(lib, b.name, b.input or {}, thumb, best)}
            for b in calls]})


def log_usage(question: str, out: dict | None, seconds: float, error: str | None = None):
    """One line per ask in ask-usage.jsonl, so the real cost is easy to add up."""
    row = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "q": question, "model": MODEL, "seconds": round(seconds, 2)}
    if out:
        row.update(out["usage"], rounds=out.get("rounds"), results=len(out.get("picks", [])))
    if error:
        row["error"] = error
    try:
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_LOG, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def handle(lib, body: dict, thumb) -> tuple[int, dict]:
    """POST /api/ask {"q", "max"?} -> (HTTP status, JSON body)."""
    q = str(body.get("q") or "").strip()
    if not q:
        return 400, {"error": "empty question"}
    try:
        max_results = max(1, min(int(body.get("max") or SEARCH_LIMIT), 20))
    except (TypeError, ValueError):
        max_results = SEARCH_LIMIT
    start = time.time()
    try:
        out = ask(lib, q, max_results, thumb)
    except NoKey:
        return 503, {"error": "no_key"}
    except AskError as e:
        log_usage(q, None, time.time() - start, str(e))
        return 502, {"error": str(e)}
    seconds = round(time.time() - start, 2)
    log_usage(q, out, seconds)
    u = out["usage"]
    return 200, {"answer": out["answer"],
                 "results": results_for(lib, out["picks"], out["best"], max_results),
                 "usage": {"input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
                           "cache_read_tokens": u["cache_read_tokens"], "cost_usd": u["cost_usd"]},
                 "model": MODEL, "seconds": seconds}
