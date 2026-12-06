"""Summarize: Claude Haiku reads a clip's transcript and writes what it's about, in two or three
sentences, plus topic tags in English and French (the clip page's Summarize button). The same
summary can come from a Claude agent through the MCP server (vf/mcp_server.py: save_summary),
on the user's subscription instead of the API key; both land in the transcript's `summary`.

Uses the Ask Claude key and model (vf/ask.py). Nothing runs at search time: search reads the
saved summary and tags (vf/transcripts.py).
"""
import json
import time

from . import ask, transcripts

# What both writers are told (the MCP tool's docstring says the same).
GUIDE = """Summarize what this video is ABOUT, from its transcript.
- 2 or 3 sentences, in the same language as the video (French stays French).
- Say what is talked about: the topic, story or message, the places and things named. Don't narrate it line by line.
- Never assume who is filming, who is holding the camera, or that the library's owner is there; don't invent a narrator or presenter. Name people only from evidence: names said in the transcript ("on entend Sam et Léa…", "Sam and Léa talk about…"), or the faces seen in the video when they're listed (seen is not the same as speaking or filming). Unsure: stay neutral ("Des amis discutent…", "Someone explains…").
- Don't call it a vlog unless it clearly is one (someone addressing a camera/audience).
- Most clips are ordinary moments and conversations: summarize them as they are.
- A few are a script read to camera, with false starts, flubs and the same line taken again ("(3 takes)" marks lines that were repeated). Only when you see that: summarize the message of the script, never the retakes, and add a few words saying it's a scripted piece to camera with several takes.
- Tags: 5 to 10 topics someone would search for, each one in English AND in French (e.g. "road trip", "voyage en voiture", "car repair", "réparation auto"). Lower case. Only for a script read in several takes, also "script", "texte lu", "retakes", "plusieurs prises"."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "tags"],
          "properties": {"summary": {"type": "string"},
                         "tags": {"type": "array", "items": {"type": "string"}}}}
CHARS = 60000  # ~15k tokens of transcript: plenty for Haiku, cheap (long recordings are thinned)


class NoKey(Exception):
    pass


class SummaryError(Exception):
    """Short enough to show as-is."""


def prompt(t: dict, faces: list[str] = ()) -> str:
    seen = f"Faces seen in the video (recognized, not necessarily speaking or filming): {', '.join(faces)}.\n" if faces else ""
    names = [v["name"] for v in (t.get("speakers") or {}).values() if v.get("name")]
    voices = f"Voices the user identified in it: {', '.join(names)}.\n" if names else ""
    return (f"Language of the video: {t.get('language') or 'unknown'}.\n{seen}{voices}\n"
            f"Transcript (time, line; retakes collapsed):\n{transcripts.compact_text(t, CHARS)}")


def summarize(t: dict, faces: list[str] = ()) -> tuple[dict, dict]:
    """(summary text, tags) as {"summary", "tags"}, and usage; raises NoKey / SummaryError."""
    import anthropic

    key = ask.api_key()
    if not key:
        raise NoKey()
    client = anthropic.Anthropic(api_key=key, max_retries=1)
    try:
        msg = client.with_options(timeout=60).messages.create(
            model=ask.MODEL, max_tokens=1024,
            system=GUIDE + "\n\nAnswer with JSON: {\"summary\": \"...\", \"tags\": [\"...\"]}.",
            output_config={"effort": ask.EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": prompt(t, faces)}])
    except anthropic.AuthenticationError:
        raise SummaryError("The Claude API key was refused: set it again in Video Finder's Settings.")
    except anthropic.RateLimitError:
        raise SummaryError("Claude is rate limited right now: try again in a minute.")
    except anthropic.APITimeoutError:
        raise SummaryError("Claude took too long to answer.")
    except anthropic.APIConnectionError:
        raise SummaryError("Couldn't reach Claude: is the Mac online?")
    except anthropic.APIStatusError as e:
        raise SummaryError(f"Claude API error {e.status_code}.")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    try:
        data = json.loads(text)
        assert isinstance(data.get("summary"), str) and data["summary"].strip()
    except (ValueError, AssertionError, AttributeError):
        raise SummaryError("Claude's summary couldn't be read.")
    return data, {"input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens,
                  "cost_usd": round(ask.cost_usd(msg.usage), 6)}


def log_usage(clip: str, usage: dict | None, seconds: float, error: str | None = None):
    row = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "q": f"summary: {clip}", "model": ask.MODEL,
           "seconds": round(seconds, 2), **(usage or {})}
    if error:
        row["error"] = error
    try:
        ask.USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ask.USAGE_LOG, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
