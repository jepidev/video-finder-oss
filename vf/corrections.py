"""Learning from the user's transcript corrections (mostly Whisper on French).

Every line the user corrects is logged, once and for good, in `.videofinder-corrections.jsonl` at the
library root (next to the people file, so every Mac shares it): the model's own text is never
lost. From that log:
- vocabulary hints: the words the model got wrong, most frequent first, go to Whisper as its
  prompt for that language (Parakeet has no prompt; FluidAudio's vocabulary boosting needs an
  extra CTC model, not set up);
- automatic fixes: the same word or phrase corrected the same way 2+ times becomes a rule
  (`.videofinder-correction-rules.json`, editable; "enabled": false turns one off), applied to
  new transcripts, each fixed word marked {"auto": <what the model wrote>};
- training data: tools/export_training.py cuts each corrected line's audio for fine-tuning later.
"""
import json
import os
import re
import time
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

from . import store
from .transcripts import fold

LOG_NAME = ".videofinder-corrections.jsonl"
RULES_NAME = ".videofinder-correction-rules.json"
PENDING = store.CACHE.parent / "corrections-pending.jsonl"  # NAS away: kept here, written later
MIN_COUNT = 2         # corrections before a fix becomes automatic
PROMPT_CHARS = 600    # Whisper's prompt holds ~224 tokens: stay well under
MAX_PHRASE = 4        # words on either side of a fix


def library_dir() -> Path | None:
    if os.environ.get("VF_CORRECTIONS_DIR"):
        return Path(os.environ["VF_CORRECTIONS_DIR"])
    from .facelib import people_path
    p = people_path()
    return p.parent if p else None


def _write(path: Path, text: str):
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ---------------------------------------------------------------- the log

def read_log(base: Path | None = None) -> list[dict]:
    rows = []
    for p in ((base or library_dir() or Path("/nonexistent")) / LOG_NAME, PENDING):
        try:
            for line in p.read_text().splitlines():
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    return rows


def _append(base: Path, rows: list[dict]):
    """Append to the shared log by rewriting it in one rename (no half-written line on the NAS)."""
    path = base / LOG_NAME
    try:
        old = path.read_text()
    except FileNotFoundError:
        old = ""
    if old and not old.endswith("\n"):
        old += "\n"
    _write(path, old + "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def flush(base: Path | None = None) -> bool:
    """Corrections kept on this Mac while the NAS was away -> the shared log."""
    base = base or library_dir()
    try:
        waiting = [json.loads(x) for x in PENDING.read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        return True
    if not waiting or base is None:
        return not waiting
    try:
        _append(base, waiting)
    except OSError:
        return False
    PENDING.unlink(missing_ok=True)
    return True


def record(clip: dict, seg: dict, new_text: str, t: dict, base: Path | None = None) -> dict:
    """Log one correction: the model's text (kept from the first correction on), the text before
    this one and after it. Then refresh the rules."""
    row = {"time": time.time(), "clip": clip["id"], "path": clip["path"], "s": seg["s"], "e": seg["e"],
           "language": t.get("language"), "engine": t.get("engine"), "model": t.get("model"),
           "original": seg.get("orig", seg["text"]), "before": seg["text"], "corrected": new_text}
    base = base or library_dir()
    try:
        if base is None:
            raise OSError("no library root")
        flush(base)
        _append(base, [row])
    except OSError:
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        with open(PENDING, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        refresh_rules(base)
    except OSError:
        pass
    return row


def latest(rows: list[dict]) -> list[dict]:
    """The last correction of each line (a line corrected twice counts once)."""
    out = {}
    for r in sorted(rows, key=lambda r: r.get("time", 0)):
        out[(r.get("path"), round(float(r.get("s", 0)), 2))] = r
    return list(out.values())


# ---------------------------------------------------------------- what the model got wrong

_EDGE = re.compile(r"^[^\w]+|[^\w]+$")


def _bare(w: str) -> str:
    return _EDGE.sub("", w)


def word_fixes(original: str, corrected: str) -> list[tuple[str, str]]:
    """(what the model wrote, what the user made it) for each changed stretch of a few words;
    punctuation-only changes don't count."""
    a = [x for x in (_bare(w) for w in original.split()) if x]
    b = [x for x in (_bare(w) for w in corrected.split()) if x]
    out = []
    sm = SequenceMatcher(None, [w.lower() for w in a], [w.lower() for w in b], autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            # Same letters, other accents or capitals ("quebec" -> "Québec"): a fix too.
            out += [(x, y) for x, y in zip(a[i1:i2], b[j1:j2]) if x != y]
        elif op == "replace" and i2 - i1 <= MAX_PHRASE and j2 - j1 <= MAX_PHRASE:
            out.append((" ".join(a[i1:i2]), " ".join(b[j1:j2])))
    return out


def vocabulary(rows: list[dict], language: str, chars: int = PROMPT_CHARS) -> str:
    """The words the user had to write in, most often first, as a Whisper prompt for that language."""
    count = Counter()
    for r in latest(rows):
        if r.get("language") != language:
            continue
        for wrong, right in word_fixes(r.get("original", ""), r.get("corrected", "")):
            wrong_words = {w.lower() for w in wrong.split()}
            for w in right.split():
                if w.lower() not in wrong_words and len(w) > 1:
                    count[w] += 1
    out, n = [], 0
    for w, _ in count.most_common():
        if n + len(w) + 2 > chars:
            break
        out.append(w)
        n += len(w) + 2
    return ", ".join(out)


# ---------------------------------------------------------------- automatic fixes

def derive_rules(rows: list[dict], min_count: int = MIN_COUNT) -> list[dict]:
    """The same fix made min_count+ times (per language, ignoring case) -> a rule."""
    count, shape = Counter(), {}
    for r in latest(rows):
        for wrong, right in word_fixes(r.get("original", ""), r.get("corrected", "")):
            if wrong.lower() == right.lower():  # capitals only: case is kept from the model anyway
                continue
            k = (r.get("language"), wrong.lower(), right.lower())
            count[k] += 1
            shape[k] = (wrong, right)
    return [{"language": k[0], "from": shape[k][0], "to": shape[k][1], "count": n, "enabled": True, "auto": True}
            for k, n in count.most_common() if n >= min_count]


def read_rules(base: Path | None = None) -> list[dict]:
    try:
        return json.loads(((base or library_dir()) / RULES_NAME).read_text()).get("rules", [])
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def write_rules(rules: list[dict], base: Path | None = None):
    _write((base or library_dir()) / RULES_NAME,
           json.dumps({"version": 1, "rules": rules}, indent=1, ensure_ascii=False))


def refresh_rules(base: Path | None = None) -> list[dict]:
    """Re-derive the automatic rules from the log, keeping the user's on/off choices and their own rules."""
    base = base or library_dir()
    if base is None:
        return []
    old = read_rules(base)
    keep = {(r.get("language"), r["from"].lower(), r["to"].lower()): r for r in old}
    rules = [r for r in old if not r.get("auto", True)]  # written by hand
    for r in derive_rules(read_log(base)):
        prev = keep.get((r["language"], r["from"].lower(), r["to"].lower()))
        rules.append({**r, "enabled": prev.get("enabled", True) if prev else True})
    if rules != old:
        write_rules(rules, base)
    return rules


def set_rule(language: str, frm: str, to: str | None = None, enabled: bool = True, base: Path | None = None) -> list[dict]:
    """Turn a rule on/off, or add one by hand (to given, not found)."""
    rules = read_rules(base)
    for r in rules:
        if r.get("language") == language and r["from"].lower() == frm.lower() and (to is None or r["to"].lower() == to.lower()):
            r["enabled"] = bool(enabled)
            break
    else:
        if to is None:
            raise KeyError(frm)
        rules.append({"language": language, "from": frm, "to": to, "count": 0, "enabled": bool(enabled), "auto": False})
    write_rules(rules, base)
    return rules


def _cased(model: str, fix: str) -> str:
    """The fix in the model word's case: Garaje -> Garage, GARAJE -> GARAGE."""
    if model.isupper() and len(model) > 1:
        return fix.upper()
    if model[:1].isupper():
        return fix[:1].upper() + fix[1:]
    return fix


def apply_rules(t: dict, rules: list[dict]) -> dict:
    """A new transcript with the enabled rules of its language applied (whole words, any case or
    accents); each changed word keeps {"auto": what the model wrote}."""
    mine = [(fold(r["from"]), r["to"].split()) for r in rules
            if r.get("enabled", True) and r.get("language") == t.get("language") and fold(r["from"])]
    if not mine:
        return t
    segs = []
    for seg in t["segments"]:
        words = seg.get("words") or []
        keys = [" ".join(fold(w["w"])) for w in words]
        out, i, changed = [], 0, False
        while i < len(words):
            for frm, to in mine:
                n = len(frm)
                if keys[i:i + n] == frm and n:
                    span = words[i:i + n]
                    said = " ".join(w["w"] for w in span)
                    lead = re.match(r"^[^\w]*", span[0]["w"]).group()
                    tail = re.search(r"[^\w]*$", span[-1]["w"]).group()
                    new = [_cased(_bare(span[0]["w"]), x) if k == 0 else x for k, x in enumerate(to)]
                    if " ".join(new) != " ".join(_bare(w["w"]) for w in span):
                        s, e = span[0]["s"], span[-1]["e"]
                        step = (e - s) / max(len(new), 1)
                        for k, x in enumerate(new):
                            out.append({"w": (lead if k == 0 else "") + x + (tail if k == len(new) - 1 else ""),
                                        "s": round(s + k * step, 2), "e": round(s + (k + 1) * step, 2), "auto": said})
                        changed = True
                        i += n
                        break
            else:
                out.append(words[i])
                i += 1
        segs.append({**seg, "words": out, "text": " ".join(w["w"] for w in out)} if changed else seg)
    return {**t, "segments": segs}


# ---------------------------------------------------------------- numbers

def stats(base: Path | None = None) -> dict:
    rows = latest(read_log(base))
    langs = {}
    for r in rows:
        x = langs.setdefault(r.get("language") or "?", {"lines": 0, "seconds": 0.0})
        x["lines"] += 1
        x["seconds"] += max(0.0, float(r.get("e", 0)) - float(r.get("s", 0)))
    rules = read_rules(base)
    return {"languages": {k: {"lines": v["lines"], "hours": round(v["seconds"] / 3600, 3)} for k, v in langs.items()},
            "corrections": len(rows), "rules": len(rules), "enabled": sum(1 for r in rules if r.get("enabled", True))}
