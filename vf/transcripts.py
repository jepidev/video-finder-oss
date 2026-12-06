"""Saved transcripts: where they live, hand corrections, and finding what was said.

A transcript is stored in its folder's index (`.videofinder.db`, table `transcripts`, one row per
file name, so re-indexing the clip doesn't lose it), written the way every analysis writes:
under the folder lock, on a fresh local copy, pushed back in one rename. When the folder is
locked (the other Mac is analysing it) or the NAS is away, it waits in a local file
(`transcripts-pending.json`) that reads count as saved, and is written later.

    {"language": "fr", "engine": "whisper", "model": "large-v3-turbo", "created": 1.7e9,
     "updated": 1.7e9, "edited": false,
     "segments": [{"s": 0.0, "e": 2.0, "text": "C'est clair", "edited": false,
                   "words": [{"w": "C'est", "s": 0.02, "e": 0.7}, ...]}, ...]}

Search reads the words with accents, case and apostrophes folded away, so «on va au garage»
finds "On va au garage." and "on vâ au garages" alike. Corrections are what search reads.
"""
import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
  file TEXT PRIMARY KEY, language TEXT, engine TEXT, model TEXT, created REAL, updated REAL,
  edited INTEGER, text TEXT, segments TEXT NOT NULL, summary TEXT, speakers TEXT);
"""
COLUMNS = ("file", "language", "engine", "model", "created", "updated", "edited", "text", "segments", "summary",
           "speakers")
PENDING = store.CACHE.parent / "transcripts-pending.json"
_LOCK = threading.Lock()


# ---------------------------------------------------------------- db

def put(db, file: str, t: dict):
    db.executescript(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(transcripts)")}
    for col in ("summary", "speakers"):  # this table's first version (Nov 2026) had neither
        if col not in have:
            db.execute(f"ALTER TABLE transcripts ADD COLUMN {col} TEXT")
    db.execute(f"INSERT OR REPLACE INTO transcripts ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
               (file, t.get("language"), t.get("engine"), t.get("model"), t.get("created"),
                t.get("updated", t.get("created")), int(bool(t.get("edited"))),
                "\n".join(s["text"] for s in t["segments"]),
                json.dumps(t["segments"], ensure_ascii=False),
                json.dumps(t["summary"], ensure_ascii=False) if t.get("summary") else None,
                json.dumps(t["speakers"], ensure_ascii=False) if t.get("speakers") else None))


def load_db(local: Path) -> dict:
    """{file: transcript} of one local index copy (read only; none when the table isn't there)."""
    try:
        db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        have = {r[1] for r in db.execute("PRAGMA table_info(transcripts)")}
        cols = ", ".join(c if c in have else f"NULL AS {c}" for c in COLUMNS if c != "text")
        rows = db.execute(f"SELECT {cols} FROM transcripts").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        db.close()
    out = {}
    for f, lang, eng, mod, cr, up, ed, segs, summ, spk in rows:
        t = {"language": lang, "engine": eng, "model": mod, "created": cr, "updated": up, "edited": bool(ed),
             "segments": json.loads(segs)}
        if summ:
            t["summary"] = json.loads(summ)
        if spk:
            t["speakers"] = json.loads(spk)
        out[f] = t
    return out


# ---------------------------------------------------------------- waiting to be written

def _read_pending() -> dict:
    try:
        return json.loads(PENDING.read_text())
    except (OSError, ValueError):
        return {}


def _write_pending(data: dict):
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    tmp = PENDING.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(PENDING)


def pending(folder: str) -> dict:
    with _LOCK:
        return _read_pending().get(folder, {})


def flush(folder: str) -> bool:
    """Write the folder's waiting transcripts into its index. False when it has to wait (folder
    locked by an analysis, NAS away); they stay waiting then."""
    waiting = pending(folder)
    if not waiting:
        return True
    try:
        with store.Lock(Path(folder)):
            local = store.pull(Path(folder))
            if local is None:
                return False
            db = sqlite3.connect(local, timeout=30)
            try:
                for file, t in waiting.items():
                    put(db, file, t)
                db.commit()
            finally:
                db.close()
            store.push(Path(folder), local)
    except (RuntimeError, OSError, sqlite3.Error) as e:
        print(f"Video Finder: transcript for {folder} waits: {e}", flush=True)
        return False
    with _LOCK:  # keep what changed while writing
        data = _read_pending()
        mine = data.get(folder, {})
        for file, t in waiting.items():
            if mine.get(file, {}).get("updated") == t.get("updated"):
                mine.pop(file, None)
        if mine:
            data[folder] = mine
        else:
            data.pop(folder, None)
        _write_pending(data)
    return True


def flush_all() -> int:
    """Try every waiting folder; how many still wait."""
    with _LOCK:
        folders = list(_read_pending())
    return sum(not flush(f) for f in folders)


def save(folder: str, file: str, t: dict) -> tuple[dict, bool]:
    """Keep it (locally at once), then write it into the folder's index. Returns what was kept,
    and whether it's in the index already (else it waits)."""
    t = {**t, "updated": time.time()}
    t["edited"] = any(s.get("edited") for s in t["segments"])
    with _LOCK:
        data = _read_pending()
        data.setdefault(folder, {})[file] = t
        _write_pending(data)
    return t, flush(folder)


def load_all(sources) -> dict:
    """{(index stem, file): transcript} for the library's (local copy, folder) pairs, waiting
    ones over saved ones."""
    out = {}
    with _LOCK:
        waiting = _read_pending()
    for local, folder in sources:
        for file, t in {**load_db(local), **waiting.get(folder, {})}.items():
            out[(local.stem, file)] = t
    return out


# ---------------------------------------------------------------- hand corrections

def edit(t: dict, index: int, text: str) -> dict:
    """A copy of the transcript with line `index` reading `text`. The line keeps its times; its
    words keep theirs when the count is the same, else are spread over the line by length."""
    segs = [dict(s) for s in t["segments"]]
    seg = segs[index]
    text = re.sub(r"\s+", " ", text).strip()
    new = text.split(" ") if text else []
    old = seg.get("words") or []
    if len(new) == len(old):
        words = [{**w, "w": n} for w, n in zip(old, new)]
    else:
        s, e = seg["s"], seg["e"]
        total = sum(len(n) + 1 for n in new) or 1
        words, at = [], s
        for n in new:
            d = (e - s) * (len(n) + 1) / total
            words.append({"w": n, "s": round(at, 2), "e": round(at + d, 2)})
            at += d
    # The model's own text stays with the line (and in vf.corrections' log), whatever the user changes.
    orig = seg.get("orig", seg["text"])
    if text == orig:  # back to what the model wrote: not a correction any more
        segs[index] = {k: v for k, v in seg.items() if k not in ("edited", "orig")} | {"text": text, "words": words}
    else:
        segs[index] = {**seg, "text": text, "words": words, "edited": True, "orig": orig}
    return {**t, "segments": segs, "edited": any(s.get("edited") for s in segs)}


# ---------------------------------------------------------------- finding what was said

def fold(text: str) -> list[str]:
    """Words without case, accents or punctuation: "C'est déjà l'été!" -> c est deja l ete."""
    t = unicodedata.normalize("NFKD", text.lower().replace("œ", "oe").replace("æ", "ae"))
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return re.findall(r"[a-z0-9]+", t)


def key(w: str) -> str:
    """Plural or not: garages / garage, travaux / travau, tornadoes / tornado, stories / story."""
    if len(w) > 6 and w.endswith("oes"):
        return w[:-2]
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    return w[:-1] if len(w) > 3 and w[-1] in "sx" else w


# Too common to find anything with alone (English and French).
STOP = {"a", "an", "the", "of", "in", "on", "at", "to", "and", "or", "is", "it", "i", "you", "we", "that", "this",
        "le", "la", "les", "l", "un", "une", "de", "des", "du", "d", "et", "ou", "a", "au", "aux", "en", "je", "tu",
        "il", "elle", "on", "nous", "vous", "ils", "c", "est", "ce", "que", "qu", "j", "pi", "pis", "ben", "so"}


def tokens(t: dict) -> list[tuple[str, float, int]]:
    """(word key, its start, line index), every word of the transcript in order."""
    out = []
    for i, seg in enumerate(t["segments"]):
        words = seg.get("words") or [{"w": seg["text"], "s": seg["s"]}]
        for w in words:
            for k in fold(w["w"]):
                out.append((key(k), float(w["s"]), i))
    return out


def find(toks, query: str):
    """Where the words were said: (kind, start, line, span) with kind "phrase" (the words in a
    row) or "words" (all of them, nearest together), or None."""
    q = [key(w) for w in fold(query)]
    if not q or not toks:
        return None
    keys = [k for k, _, _ in toks]
    n = len(q)
    for i in range(len(keys) - n + 1):
        if keys[i:i + n] == q:
            return ("phrase", toks[i][1], toks[i][2], n)
    need = set(q)
    if not need <= set(keys):
        return None
    # Smallest stretch holding every word.
    best, have, lo = None, {}, 0
    for hi, k in enumerate(keys):
        if k in need:
            have[k] = have.get(k, 0) + 1
        while len(have) == len(need):
            if best is None or hi - lo < best[1] - best[0]:
                best = (lo, hi)
            k0 = keys[lo]
            if k0 in have:
                have[k0] -= 1
                if not have[k0]:
                    del have[k0]
            lo += 1
    lo, hi = best
    first = next(i for i in range(lo, hi + 1) if keys[i] in need)
    return ("words", toks[first][1], toks[first][2], hi - lo + 1)


def rank(hit) -> tuple:
    """Sort key: phrases first, then the closest-together words."""
    kind, _, _, span = hit
    return (kind != "phrase", span)


def worth_boosting(query: str) -> bool:
    """A normal (picture) search also looks in what was said only when it has a real word."""
    return any(len(w) >= 4 and w not in STOP for w in fold(query))


SPOKEN = re.compile(r'^\s*(?:says|said|dit)\s+(.+?)\s*$', re.I)
QUOTED = re.compile(r'["“”«»]\s*([^"“”«»]*[^"“”«»\s][^"“”«»]*?)\s*["“”«»]')
IN_FOLDER = re.compile(r'\bin:"[^"]*"', re.I)
# "video where I talk about my road trip", "clip où je parle du garage": what the clip is about.
_EN_VERB = (r"(?:talks?|talked|talking|speaks?|spoke|speaking|says?|said|saying|mentions?|mentioned|tells?|told|"
            r"explains?|explained|discuss(?:es|ed)?|rants?|ranted)")
_FR_VERB = r"(?:parle|parles|parlons|parlez|parlent|parlait|parlais|dis|dit|disons|raconte|racontes|explique|mentionne|jase)"
_FR_OF = r"(?:de\s+la\s+|de\s+l'|du\s+|des\s+|de\s+|d'|que\s+|qu'|à\s+propos\s+d[eu]s?\s+|sur\s+)?"
ABOUT = [re.compile(x, re.I) for x in (
    r"^(?:find\s+|show\s+me\s+)?(?:the\s+|a\s+|an\s+|my\s+)?(?:videos?|clips?|footage|moments?|parts?|ones?)?\s*"
    r"(?:where|in\s+which|when)\s+(?:i|we|he|she|they|someone|somebody|people|you)\s+" + _EN_VERB + r"\s+(?:about\s+|of\s+|that\s+)?(.+)$",
    r"^(?:the\s+|a\s+|my\s+)?(?:videos?|clips?|footage)\s+(?:about|on|talking\s+about)\s+(.+)$",
    r"^(?:talking|speaking)\s+about\s+(.+)$",
    r"^(?:la\s+|une\s+|les\s+|des\s+|le\s+|un\s+)?(?:vid[ée]os?|clips?|extraits?|bouts?|moments?)?\s*"
    r"(?:o[uù]|dans\s+laquelle|dans\s+lequel|quand)\s+(?:je\s+|j'|on\s+|il\s+|elle\s+|ils\s+|elles\s+|tu\s+|nous\s+|vous\s+)" + _FR_VERB + r"\s+" + _FR_OF + r"(.+)$",
    r"^(?:je|j'|on)\s*" + _FR_VERB + r"\s+" + _FR_OF + r"(.+)$",
    r"^(?:la\s+|une\s+|les\s+)?vid[ée]os?\s+(?:sur|à\s+propos\s+d[eu]s?|qui\s+parlent?\s+d[eu]s?)\s+(.+)$",
)]


def spoken_query(q: str):
    """(text, rest of the search, mode) when the search is about what's said:
    mode "words" (in quotes, or says / dit: those words) or "about" ("where I talk about…",
    "où je parle de…": what the clip is about). (None, q, None) otherwise."""
    m = SPOKEN.match(q)
    if m:
        return m.group(1).strip('"“”«» '), "", "words"
    masked = IN_FOLDER.sub(lambda m: "_" * len(m.group()), q)  # in:"folder name" isn't speech
    m = QUOTED.search(masked)
    if m:
        return m.group(1), (q[:m.start()] + " " + q[m.end():]).strip(), "words"
    plain = q.replace("’", "'").strip()
    for rx in ABOUT:
        m = rx.match(plain)
        if m and m.group(1).strip(" ?.!"):
            return m.group(1).strip(" ?.!"), "", "about"
    return None, q, None


# ---------------------------------------------------------------- summary (Claude, or an agent over MCP)

def text_hash(t: dict) -> str:
    return hashlib.sha1("\n".join(s["text"] for s in t["segments"]).encode()).hexdigest()[:16]


def clean_tags(tags) -> list[str]:
    out, seen = [], set()
    for x in tags or []:
        x = re.sub(r"\s+", " ", str(x)).strip(" .,#").lower()
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out[:30]


def with_summary(t: dict, summary: str, tags, model: str) -> dict:
    """The transcript with a summary of what's said; stale once a line is corrected after it."""
    return {**t, "summary": {"text": re.sub(r"\s+", " ", summary).strip(), "tags": clean_tags(tags),
                             "model": model, "created": time.time(), "of": text_hash(t)}}


def summary_of(t: dict | None) -> dict | None:
    s = (t or {}).get("summary")
    return {**s, "stale": s.get("of") != text_hash(t)} if s else None


def _retake(a: list[str], b: list[str]) -> bool:
    """Two lines that are takes of the same sentence: mostly the same words, or one a false start
    of the other ("so the reason I" / "so the reason I sold it was money")."""
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    # Only clear repeats: short replies ("oui", "ok", "yeah right") said twice are conversation.
    if len(short) >= 3 and long_[:len(short)] == short:
        return True
    from difflib import SequenceMatcher
    return len(short) >= 4 and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.7


def collapse_retakes(segments: list[dict], back: int = 3) -> list[dict]:
    """A script read to camera, with flubs and repeated takes -> each sentence once (the last
    take, usually the good one), counting the takes. Only for summaries: the saved transcript
    keeps every take (that's what an edit is cut from)."""
    out = []
    for seg in segments:
        w = fold(seg["text"])
        for j in range(len(out) - 1, max(len(out) - 1 - back, -1), -1):
            if _retake(fold(out[j]["text"]), w):
                takes = out[j].get("takes", 1) + 1
                del out[j]
                seg = {**seg, "takes": takes}
                break
        out.append(seg)
    return out


def compact_text(t: dict, limit: int = 60000) -> str:
    """"[m:ss] line" per line for Claude, retakes collapsed ("(3 takes)"). Still too long: every
    n-th line from start to end, so the whole recording is represented, not just its start."""
    segs = collapse_retakes(t["segments"])
    lines = []
    for s in segs:
        x = int(s["s"])
        lines.append(f"[{x // 60}:{x % 60:02d}] {s['text']}" + (f" ({s['takes']} takes)" if s.get("takes") else ""))
    total = sum(len(x) + 1 for x in lines)
    if total > limit:
        step = -(-total // limit)
        lines = [x for i, x in enumerate(lines) if i % step == 0]
        lines.insert(0, f"(long recording: every {step} lines shown)")
    return "\n".join(lines)


# ---------------------------------------------------------------- the spoken layer in search

ALIASES = {"brokedown": "breakdown", "brokendown": "breakdown", "enpanne": "panne", "tombeenpanne": "panne"}
TOPIC_STOP = STOP | {"my", "mon", "ma", "mes", "our", "notre", "about", "video", "videos", "clip", "story", "histoire",
                     "thing", "things", "chose", "affaire", "how", "comment", "what", "quoi", "why", "pourquoi",
                     "being", "been", "get", "got", "getting", "me", "moi", "mon", "son", "sa", "ses"}


def stem2(w: str) -> str:
    """Topic words: plural, -ing and -ed off (talking, talked -> talk), aliases (broke down -> breakdown)."""
    w = ALIASES.get(w, w)
    w = key(w)
    for suf in ("ing", "ed"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[:-len(suf)]
    return w


def topic_words(text: str) -> set[str]:
    ws = fold(text)
    out = {stem2(w) for w in ws}
    out |= {stem2(a + b) for a, b in zip(ws, ws[1:])}  # "broke down" -> breakdown
    return out


def content(query: str) -> list[str]:
    """The words of a topic search that matter, as topic words ("it broke down" -> breakdown)."""
    ws, out, i = fold(query.replace("’", "'")), [], 0
    while i < len(ws):
        if i + 1 < len(ws) and ws[i] + ws[i + 1] in ALIASES:
            out.append(ALIASES[ws[i] + ws[i + 1]])
            i += 2
            continue
        if ws[i] not in TOPIC_STOP and len(ws[i]) > 1:
            out.append(stem2(ws[i]))
        i += 1
    return list(dict.fromkeys(out))


def topic_index(t: dict) -> dict[str, float]:
    """word -> how strongly the clip is about it: a tag 1, the summary 0.8, said somewhere 0.5."""
    idx = {}
    for w in topic_words(" ".join(s["text"] for s in t["segments"])):
        idx[w] = 0.5
    s = summary_of(t)
    if s:
        for w in topic_words(s["text"]):
            idx[w] = max(idx.get(w, 0), 0.8)
        for tag in s["tags"]:
            for w in topic_words(tag):
                idx[w] = 1.0
    return idx


def about(index: dict, words: list[str]) -> float:
    return sum(index.get(w, 0.0) for w in words) / len(words) if words else 0.0


def _line_with(toks, words) -> tuple[float, int] | None:
    """Where the first of these topic words is said."""
    want = set(words)
    for k, t, line in toks:
        if stem2(k) in want:
            return t, line
    return None


def match(toks, index, query: str, mode: str):
    """How a clip's spoken layer answers a search: {"score", "t", "line"} or None.
    mode "words": the words as said (in a row best, else all of them close together);
    "about": what it's about (said in a row, else tags, summary and words);
    "mixed": a picture search, so only clear cases: said in a row, or all its words in the
    tags / summary."""
    if mode == "words":
        h = find(toks, query)
        if not h:
            return None
        return {"score": 3.0 if h[0] == "phrase" else 1 + 1 / h[3], "t": h[1], "line": h[2]}
    h = find(toks, query)
    if h and h[0] == "phrase" and (mode == "about" or worth_boosting(query)):
        return {"score": 3.0, "t": h[1], "line": h[2]}
    words = content(query)
    if not words:
        return None
    if mode == "mixed":
        if not all(index.get(w, 0) >= 0.8 for w in words):
            return None
        score = 1.0
    else:
        score = about(index, words)
        if score < 0.5:
            return None
    where = _line_with(toks, words)
    return {"score": score, "t": where[0] if where else 0.0, "line": where[1] if where else None}


# ---------------------------------------------------------------- who's talking

def assign_speakers(segments: list[dict], turns: list[dict], min_run: int = 2) -> list[dict]:
    """Give each line its speaker (the diarizer's turns), splitting a line where the speaker
    changes. Each word goes to the turn it overlaps most (overlapping speech: the dominant one);
    a word in no turn stays with the speaker before it. A run of fewer than min_run words between
    two runs of the same speaker is a blip, not a change."""
    if not turns:
        return segments

    def who(w):
        best, most = None, 0.0
        for t in turns:
            o = min(w["e"], t["e"]) - max(w["s"], t["s"])
            if o > most:
                best, most = t["speaker"], o
        if best is None:  # between turns: the nearest one within a second
            near = min(turns, key=lambda t: min(abs(w["s"] - t["e"]), abs(t["s"] - w["e"])))
            if min(abs(w["s"] - near["e"]), abs(near["s"] - w["e"])) <= 1.0:
                best = near["speaker"]
        return best

    out = []
    for seg in segments:
        words = seg.get("words") or []
        if not words:
            out.append({**seg, "speaker": who({"s": seg["s"], "e": seg["e"]})})
            continue
        labels = [who(w) for w in words]
        for i in range(len(labels)):
            if labels[i] is None:
                labels[i] = labels[i - 1] if i else next((x for x in labels if x), None)
        runs = []  # [speaker, first, last]
        for i, sp in enumerate(labels):
            if runs and runs[-1][0] == sp:
                runs[-1][2] = i
            else:
                runs.append([sp, i, i])
        changed = True
        while changed and len(runs) > 1:
            changed = False
            for k, (sp, a, b) in enumerate(runs):
                if b - a + 1 < min_run and len(runs) > 1:
                    prev = runs[k - 1] if k else None
                    nxt = runs[k + 1] if k + 1 < len(runs) else None
                    into = prev if prev and (not nxt or prev[0] == nxt[0] or (prev[2] - prev[1]) >= (nxt[2] - nxt[1])) else nxt
                    into[1], into[2] = min(into[1], a), max(into[2], b)
                    del runs[k]
                    # neighbours that now share a speaker become one run
                    merged = []
                    for r in runs:
                        if merged and merged[-1][0] == r[0]:
                            merged[-1][2] = r[2]
                        else:
                            merged.append(r)
                    runs = merged
                    changed = True
                    break
        if len(runs) == 1:
            out.append({**seg, "speaker": runs[0][0]})
            continue
        for sp, a, b in runs:
            ws = words[a:b + 1]
            out.append({**{k: v for k, v in seg.items() if k not in ("words", "text", "s", "e")},
                        "s": ws[0]["s"], "e": ws[-1]["e"], "text": " ".join(w["w"] for w in ws),
                        "words": ws, "speaker": sp})
    return out


def with_speakers(t: dict, turns: list[dict], embeddings: dict) -> dict:
    """The transcript with speakers on its lines; speakers named S1, S2… in order of appearance,
    their voice prints (256 numbers each) kept for matching voices across clips later."""
    segs = assign_speakers(t["segments"], turns)
    for i, seg in enumerate(segs):  # a line outside every turn: the speaker around it
        if not seg.get("speaker"):
            near = next((x.get("speaker") for x in reversed(segs[:i]) if x.get("speaker")), None) \
                or next((x.get("speaker") for x in segs[i + 1:] if x.get("speaker")), None)
            if near:
                segs[i] = {**seg, "speaker": near}
    order = []
    for s in segs:
        if s.get("speaker") and s["speaker"] not in order:
            order.append(s["speaker"])
    rename = {old: f"S{i + 1}" for i, old in enumerate(order)}
    segs = [{**s, "speaker": rename.get(s.get("speaker"))} if s.get("speaker") else s for s in segs]
    speakers = {rename[o]: {"name": None, "embedding": embeddings.get(o)} for o in order}
    return {**t, "segments": segs, "speakers": speakers}


def name_speaker(t: dict, speaker: str, name: str | None) -> dict:
    if speaker not in (t.get("speakers") or {}):
        raise KeyError(speaker)
    sp = {**t["speakers"], speaker: {**t["speakers"][speaker], "name": (name or "").strip() or None}}
    return {**t, "speakers": sp}


WHO_TALKS = re.compile(r"^(?:find\s+|show\s+me\s+)?(?:the\s+|a\s+)?(?:videos?|clips?|vid[ée]os?)?\s*"
                       r"(?:where|when|o[uù]|quand)\s+([^\W\d_][\w'-]*)\s+"
                       r"(?:talks?|talked|speaks?|spoke|says?|said|mentions?|explains?|tells?|parle|parlait|dit|disait|raconte|explique)"
                       r"\s+(?:about\s+|of\s+|that\s+|de\s+la\s+|de\s+l'|du\s+|des\s+|de\s+|d'|que\s+|qu')?(.+)$", re.I)
PRONOUNS = {"i", "we", "he", "she", "they", "you", "someone", "somebody", "people", "je", "j", "on", "il", "elle",
            "ils", "elles", "tu", "nous", "vous"}


def speaker_query(q: str):
    """("Max", "the garage") for "where Max talks about the garage" / "où Max parle du garage"."""
    m = WHO_TALKS.match(q.replace("’", "'").strip())
    if not m or m.group(1).lower() in PRONOUNS or not m.group(2).strip(" ?.!"):
        return None
    return m.group(1), m.group(2).strip(" ?.!")


def lines_of(t: dict, name: str) -> dict | None:
    """The transcript cut down to what the speaker called `name` says (None if nobody is)."""
    want = " ".join(fold(name))
    ids = {k for k, v in (t.get("speakers") or {}).items() if v.get("name") and " ".join(fold(v["name"])).startswith(want)}
    if not ids:
        return None
    keep = [s for s in t["segments"] if s.get("speaker") in ids]
    return {**{k: v for k, v in t.items() if k != "summary"}, "segments": keep} if keep else None
