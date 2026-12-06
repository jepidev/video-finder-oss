"""Transcripts on demand: the clip page's Transcribe button (not part of the nightly analysis).

First the language: Whisper listens to the 30 s that sound most like speech (Apple's "speech"
sound tag, from indexing) and says which language it is. You confirm or change it, then:
English -> Parakeet (bin/parakeet, writes what's said, fast), anything else -> Whisper with the
language given (the user's French; never auto-translated). Words keep their times, so the
clip page can jump to any word.

Models, all local: Whisper large-v3-turbo through whisper.cpp (MIT), NVIDIA Parakeet TDT 0.6B v2
(CC BY 4.0) through FluidAudio (Apache 2.0).
"""
import json
import os
import re
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from .extract import insta_preview, tool, tools

ROOT = Path(__file__).resolve().parent.parent
WHISPER_MODEL = Path(os.environ.get("VF_WHISPER_MODEL", Path.home() / "whisper-models/ggml-large-v3-turbo.bin"))
PARAKEET = Path(os.environ.get("VF_PARAKEET", ROOT / "bin" / "parakeet"))
SR = 16000
# The languages the clip page offers (Whisper knows ~100; any of its codes works through the API).
LANGUAGES = {"fr": "French", "en": "English", "es": "Spanish", "de": "German", "it": "Italian",
             "pt": "Portuguese", "nl": "Dutch", "ja": "Japanese", "zh": "Chinese"}
DETECT_WINDOW = 30.0  # what Whisper reads to tell the language
# Loudest second quieter than this: nothing to transcribe (an empty clip measured -64 dB mean,
# -25 dB peak clicks; talking is -10 to -30 dB).
SILENT_DB = -50.0
QUIET_DB = -42.0
# What Whisper invents over silence or music (subtitle credits from its training data).
HALLUCINATIONS = {"thank you", "thanks for watching", "thank you for watching", "merci", "merci d avoir regarde",
                  "sous titrage st 501", "sous titrage societe radio canada", "you", "bye",
                  "sous titres realises par la communaute d amara org"}


class NoSpeech(Exception):
    """The clip has no sound, or nothing anyone says."""


def engine_for(language: str) -> str:
    return "parakeet" if language == "en" else "whisper"


def language_name(code: str) -> str:
    return LANGUAGES.get(code, code)


# ---------------------------------------------------------------- audio

def audio_source(path: Path) -> Path:
    return insta_preview(path) or path  # Insta360: the preview carries the same sound, much smaller


def has_audio(path: Path) -> bool:
    out = subprocess.run([tools()[1], "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60)
    return bool(out.stdout.strip())


def extract(src: Path, out: Path, start: float | None = None, length: float | None = None, timeout: float = 1800):
    """16 kHz mono WAV, what both models read."""
    cmd = [tools()[0], "-v", "error", "-nostdin", "-y"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-i", str(src), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError(f"couldn't read the sound: {proc.stderr.strip()[-300:]}")


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def loudness(x: np.ndarray, step: float = 1.0) -> np.ndarray:
    """dBFS of each `step` seconds."""
    n = int(SR * step)
    if len(x) < n:
        x = np.pad(x, (0, n - len(x)))
    m = len(x) // n
    rms = np.sqrt((x[:m * n].reshape(m, n) ** 2).mean(axis=1))
    return 20 * np.log10(rms + 1e-9)


def silent(x: np.ndarray) -> bool:
    return len(x) == 0 or float(loudness(x).max()) < SILENT_DB


# ---------------------------------------------------------------- language

def speech_windows(frames, duration: float, length: float = DETECT_WINDOW, n: int = 2) -> list[float]:
    """Where to listen for the language: the starts of up to n non-overlapping windows with the
    most speech (Apple's sound tag on the indexed frames); the start of the clip when none."""
    duration = float(duration or 0)
    if duration <= length:
        return [0.0]
    pts = [(float(f["t"]), float((f.get("sounds") or {}).get("speech", 0))) for f in frames or []]
    starts = sorted({min(max(t - 2.0, 0.0), duration - length) for t, _ in pts}) or [0.0]
    score = lambda s: sum(v for t, v in pts if s <= t < s + length)
    picks = []
    for s in sorted(starts, key=lambda s: (-score(s), s)):
        if score(s) <= 0 and picks:
            break
        if all(abs(s - p) >= length for p in picks):
            picks.append(s)
        if len(picks) == n:
            break
    return picks or [0.0]


DETECTED = re.compile(r"auto-detected language:\s*([a-z]{2,3})\s*\(p\s*=\s*([0-9.]+)\)")


def parse_detected(text: str):
    m = DETECTED.search(text)
    return (m.group(1), float(m.group(2))) if m else None


def whisper_cli() -> str:
    return tool("whisper-cli")


def detect(path: Path, frames, duration, log=print) -> dict:
    """{"language", "name", "confidence", "engine"}; raises NoSpeech."""
    src = audio_source(path)
    if not has_audio(src):
        raise NoSpeech("This clip has no sound track.")
    votes, heard = {}, 0
    with tempfile.TemporaryDirectory(prefix="vf-lang-") as tmp:
        for i, start in enumerate(speech_windows(frames, duration)):
            wav = Path(tmp) / f"w{i}.wav"
            extract(src, wav, start, DETECT_WINDOW, timeout=300)
            if silent(read_wav(wav)):
                continue
            heard += 1
            proc = subprocess.run([whisper_cli(), "-m", str(WHISPER_MODEL), "-l", "auto", "-dl", "-f", str(wav)],
                                  capture_output=True, text=True, timeout=300)
            got = parse_detected(proc.stderr + proc.stdout)
            log(f"language at {start:.0f}s: {got}")
            if got:
                votes[got[0]] = votes.get(got[0], 0.0) + got[1]
    if not heard:
        raise NoSpeech("Nothing to hear: the sound is silent.")
    if not votes:
        raise RuntimeError("Whisper couldn't tell the language")
    lang = max(votes, key=votes.get)
    conf = votes[lang] / heard  # its probability, averaged over the windows listened to
    return {"language": lang, "name": language_name(lang), "confidence": round(conf, 3), "engine": engine_for(lang)}


# ---------------------------------------------------------------- words -> segments

def _r(x: float) -> float:
    return round(float(x), 2)


def segment(words: list[dict]) -> dict:
    return {"s": words[0]["s"], "e": words[-1]["e"], "text": " ".join(w["w"] for w in words), "words": words}


def group_words(words: list[dict], gap: float = 0.8, longest: float = 12.0, shortest: float = 1.0) -> list[dict]:
    """Parakeet's words -> lines: a new line after a sentence end (once the line is a bit long),
    at a pause, or when it gets too long."""
    out, cur = [], []
    for w in words:
        if not w["w"].strip():
            continue
        if cur:
            pause = w["s"] - cur[-1]["e"]
            long_ = w["e"] - cur[0]["s"]
            ended = cur[-1]["w"][-1:] in ".?!" and cur[-1]["e"] - cur[0]["s"] >= shortest
            if pause >= gap or ended:
                out.append(segment(cur))
                cur = []
            elif long_ > longest:  # too long: cut after its last comma when there is one
                k = max((i for i, x in enumerate(cur[:-1]) if x["w"][-1:] in ",;:"), default=len(cur) - 1)
                out.append(segment(cur[:k + 1]))
                cur = cur[k + 1:]
        cur.append({"w": w["w"].strip(), "s": _r(w["s"]), "e": _r(w["e"])})
    if cur:
        out.append(segment(cur))
    return out


def parse_whisper(data: dict) -> list[dict]:
    """whisper-cli -ojf output -> lines with their words (tokens joined: a space starts a word)."""
    out = []
    for seg in data.get("transcription", []):
        words = []
        for tok in seg.get("tokens", []):
            text = tok.get("text", "")
            if text.startswith("[_") or not text:
                continue
            s, e = tok["offsets"]["from"] / 1000, tok["offsets"]["to"] / 1000
            if text.startswith(" ") or not words:
                if text.strip():
                    words.append({"w": text.strip(), "s": _r(s), "e": _r(e)})
            else:
                words[-1]["w"] += text
                words[-1]["e"] = _r(e)
        if not words:
            continue
        text = seg.get("text", "").strip() or " ".join(w["w"] for w in words)
        out.append({"s": _r(seg["offsets"]["from"] / 1000), "e": _r(seg["offsets"]["to"] / 1000),
                    "text": text, "words": words})
    return out


def plain(text: str) -> str:
    """For comparing: lower case, no accents or punctuation."""
    from .transcripts import fold
    return " ".join(fold(text))


def clean(segments: list[dict], db: np.ndarray | None = None) -> list[dict]:
    """Drop what Whisper makes up: credits over quiet stretches, and a line repeated over and over."""
    out = []
    for s in segments:
        quiet = db is None or len(db) == 0 or float(db[int(s["s"]):max(int(s["e"]) + 1, int(s["s"]) + 1)].max(initial=-120)) < QUIET_DB
        if plain(s["text"]) in HALLUCINATIONS and quiet:
            continue
        if len(out) >= 2 and plain(s["text"]) == plain(out[-1]["text"]) == plain(out[-2]["text"]):
            continue
        out.append(s)
    return out


# ---------------------------------------------------------------- the models

def run_whisper(wav: Path, language: str, duration: float, progress=None, prompt: str = "") -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="vf-whisper-") as tmp:
        base = Path(tmp) / "out"
        cmd = [whisper_cli(), "-m", str(WHISPER_MODEL), "-l", language, "-ojf", "-of", str(base), "-pp", "-f", str(wav)]
        if prompt:  # words the user had to correct before (vf.corrections): Whisper leans towards them
            cmd += ["--prompt", prompt]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + max(900, duration * 2)
        tail = []
        for line in proc.stderr:
            tail = (tail + [line])[-5:]
            m = re.search(r"progress\s*=\s*(\d+)%", line)
            if m and progress:
                progress(int(m.group(1)) / 100)
            if time.time() > deadline:
                proc.kill()
                raise RuntimeError("Whisper took too long")
        if proc.wait() != 0 or not base.with_suffix(".json").exists():
            raise RuntimeError("Whisper failed: " + "".join(tail).strip()[-300:])
        return parse_whisper(json.loads(base.with_suffix(".json").read_text(errors="replace")))


def run_parakeet(wav: Path, duration: float) -> list[dict]:
    if not PARAKEET.exists():
        raise RuntimeError("bin/parakeet is missing: run  sh setup.sh")
    proc = subprocess.run([str(PARAKEET), str(wav)], capture_output=True, text=True, timeout=max(600, duration))
    if proc.returncode != 0:
        raise RuntimeError("Parakeet failed: " + proc.stderr.strip()[-300:])
    return group_words(json.loads(proc.stdout)["words"])


def run_diarize(wav: Path, duration: float) -> dict:
    """Who speaks when: {"turns": [{"speaker", "s", "e", "q"}], "speakers": {id: voice print}}."""
    if not PARAKEET.exists():
        raise RuntimeError("bin/parakeet is missing: run  sh setup.sh")
    proc = subprocess.run([str(PARAKEET), "diarize", str(wav)], capture_output=True, text=True,
                          timeout=max(600, duration))
    if proc.returncode != 0:
        raise RuntimeError("speaker detection failed: " + proc.stderr.strip()[-300:])
    return json.loads(proc.stdout)


def transcribe(path: Path, language: str, duration: float, log=print, progress=None, prompt: str = "",
               speakers: bool = True) -> dict:
    """The whole clip -> a transcript (what transcripts.save stores). Raises NoSpeech."""
    src = audio_source(path)
    if not has_audio(src):
        raise NoSpeech("This clip has no sound track.")
    engine = engine_for(language)
    with tempfile.TemporaryDirectory(prefix="vf-transcribe-") as tmp:
        wav = Path(tmp) / "a.wav"
        t0 = time.time()
        extract(src, wav)
        x = read_wav(wav)
        log(f"sound read in {time.time() - t0:.1f}s ({len(x) / SR:.0f}s of audio)")
        if silent(x):
            raise NoSpeech("Nothing to hear: the sound is silent.")
        t1 = time.time()
        length = len(x) / SR
        if engine == "parakeet":
            segs = run_parakeet(wav, length)
            model = "parakeet-tdt-0.6b-v2"
        else:
            segs = run_whisper(wav, language, length, progress, prompt)
            model = WHISPER_MODEL.stem.removeprefix("ggml-")
        segs = clean(segs, loudness(x))
        log(f"{engine} took {time.time() - t1:.1f}s for {length:.0f}s of audio")
        who = None
        if speakers and segs:
            t2 = time.time()
            try:
                who = run_diarize(wav, length)
                log(f"speakers: {len({t['speaker'] for t in who['turns']})} found in {time.time() - t2:.1f}s")
            except Exception as e:  # a transcript without speakers beats none
                log(f"speakers skipped: {e}")
    if not segs:
        raise NoSpeech("No one is talking in this clip.")
    t = {"language": language, "engine": engine, "model": model, "created": time.time(),
         "edited": False, "seconds": round(time.time() - t1, 1), "segments": segs}
    if who and who.get("turns"):
        from .transcripts import with_speakers
        t = with_speakers(t, who["turns"], who.get("speakers") or {})
    return t
