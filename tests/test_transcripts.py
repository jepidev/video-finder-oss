"""Transcripts (no models needed):  .venv/bin/python -m unittest tests.test_transcripts"""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from vf import store, transcribe, transcripts


def words(text, start=0.0, step=0.5):
    return [{"w": w, "s": round(start + i * step, 2), "e": round(start + i * step + 0.4, 2)}
            for i, w in enumerate(text.split())]


def transcript(*lines):
    segs, at = [], 0.0
    for line in lines:
        ws = words(line, at)
        segs.append({"s": ws[0]["s"], "e": ws[-1]["e"], "text": line, "words": ws})
        at = ws[-1]["e"] + 1
    return {"language": "fr", "engine": "whisper", "model": "large-v3-turbo", "created": 1.0, "edited": False,
            "segments": segs}


class EngineChoice(unittest.TestCase):
    def test_english_is_parakeet_everything_else_whisper(self):
        self.assertEqual(transcribe.engine_for("en"), "parakeet")
        for lang in ("fr", "es", "de", "ja"):
            self.assertEqual(transcribe.engine_for(lang), "whisper")

    def test_reads_whispers_language_line(self):
        out = "whisper_full_with_state: auto-detected language: fr (p = 0.941854)\n"
        self.assertEqual(transcribe.parse_detected(out), ("fr", 0.941854))
        self.assertIsNone(transcribe.parse_detected("nothing here"))

    def test_listens_where_people_talk(self):
        frames = [{"t": t, "sounds": {"speech": 0.9 if 100 <= t <= 125 else 0.0}} for t in range(0, 300, 5)]
        starts = transcribe.speech_windows(frames, 300)
        self.assertEqual(starts[0], 98.0)
        self.assertEqual(transcribe.speech_windows(frames, 20), [0.0])  # short clip: all of it
        self.assertEqual(transcribe.speech_windows([], 300), [0.0])

    def test_silence(self):
        self.assertTrue(transcribe.silent(np.zeros(16000 * 3, np.float32)))
        voice = (0.1 * np.sin(np.arange(16000 * 3) / 5)).astype(np.float32)
        self.assertFalse(transcribe.silent(voice))


class Segments(unittest.TestCase):
    def test_whisper_tokens_become_words(self):
        data = {"transcription": [{"offsets": {"from": 0, "to": 2000}, "text": " C'est juste clair", "tokens": [
            {"text": "[_BEG_]", "offsets": {"from": 0, "to": 0}},
            {"text": " C", "offsets": {"from": 20, "to": 70}},
            {"text": "'", "offsets": {"from": 70, "to": 140}},
            {"text": "est", "offsets": {"from": 220, "to": 360}},
            {"text": " juste", "offsets": {"from": 360, "to": 730}},
            {"text": " clair", "offsets": {"from": 730, "to": 2000}},
            {"text": "[_TT_100]", "offsets": {"from": 2000, "to": 2000}}]}]}
        segs = transcribe.parse_whisper(data)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "C'est juste clair")
        self.assertEqual([w["w"] for w in segs[0]["words"]], ["C'est", "juste", "clair"])
        self.assertEqual(segs[0]["words"][0], {"w": "C'est", "s": 0.02, "e": 0.36})
        self.assertEqual(segs[0]["words"][2]["e"], 2.0)

    def test_parakeet_words_become_lines(self):
        ws = words("Well hello there. This is my camera") + words("after a pause", start=10)
        segs = transcribe.group_words(ws)
        self.assertEqual([s["text"] for s in segs], ["Well hello there.", "This is my camera", "after a pause"])
        self.assertEqual((segs[2]["s"], segs[2]["e"]), (10.0, 11.4))
        long = transcribe.group_words(words(" ".join(["word"] * 40)))
        self.assertTrue(all(s["e"] - s["s"] <= 12.5 for s in long))

    def test_drops_invented_credits_over_quiet(self):
        segs = [{"s": 0, "e": 29, "text": "Thank you.", "words": []},
                {"s": 30, "e": 32, "text": "Merci.", "words": []},
                {"s": 33, "e": 35, "text": "On va au garage", "words": []}]
        quiet = np.full(40, -60.0)
        loud = quiet.copy()
        loud[30:33] = -20
        self.assertEqual([s["text"] for s in transcribe.clean(segs, quiet)], ["On va au garage"])
        self.assertEqual([s["text"] for s in transcribe.clean(segs, loud)], ["Merci.", "On va au garage"])
        loop = [{"s": i, "e": i + 1, "text": "C'est clair", "words": []} for i in range(5)]
        self.assertEqual(len(transcribe.clean(loop, loud)), 2)


class Matching(unittest.TestCase):
    def setUp(self):
        self.t = transcript("Bon ben là on s'en va au Garage.", "C'est l'été, il fait chaud", "On a mangé des crêpes")
        self.toks = transcripts.tokens(self.t)

    def test_accents_case_and_apostrophes_fold(self):
        self.assertEqual(transcripts.fold("C'est DÉJÀ l’été, Œuf!"), ["c", "est", "deja", "l", "ete", "oeuf"])

    def test_phrase(self):
        kind, t, line, _ = transcripts.find(self.toks, "on s'en va au garage")
        self.assertEqual((kind, line), ("phrase", 0))
        self.assertEqual(t, self.t["segments"][0]["words"][3]["s"])  # starts at "on"
        self.assertEqual(transcripts.find(self.toks, "c'est l'ete")[0:3:2], ("phrase", 1))
        self.assertEqual(transcripts.find(self.toks, "CREPE")[0:3:2], ("phrase", 2))  # plural, accents

    def test_all_words_when_not_in_a_row(self):
        kind, t, line, span = transcripts.find(self.toks, "garage chaud")
        self.assertEqual(kind, "words")
        self.assertEqual(line, 0)
        self.assertIsNone(transcripts.find(self.toks, "garage neige"))

    def test_phrase_ranks_before_words(self):
        a, b = ("words", 1.0, 0, 3), ("phrase", 9.0, 2, 2)
        self.assertEqual(sorted([a, b], key=transcripts.rank)[0], b)

    def test_spoken_queries(self):
        q = transcripts.spoken_query
        self.assertEqual(q('"on va au garage"'), ("on va au garage", "", "words"))
        self.assertEqual(q("“on va au garage” sony"), ("on va au garage", "sony", "words"))
        self.assertEqual(q("dit on va au garage"), ("on va au garage", "", "words"))
        self.assertEqual(q("says hello world"), ("hello world", "", "words"))
        self.assertEqual(q('cat in:"summer trip"'), (None, 'cat in:"summer trip"', None))
        self.assertEqual(q("dog at the beach"), (None, "dog at the beach", None))

    def test_only_real_words_boost_picture_searches(self):
        self.assertTrue(transcripts.worth_boosting("garage"))
        self.assertFalse(transcripts.worth_boosting("on va"))


class Corrections(unittest.TestCase):
    def test_same_word_count_keeps_word_times(self):
        t = transcript("on va au garaje")
        t2 = transcripts.edit(t, 0, "on va au garage")
        self.assertEqual([w["s"] for w in t2["segments"][0]["words"]], [w["s"] for w in t["segments"][0]["words"]])
        self.assertEqual(t2["segments"][0]["words"][3]["w"], "garage")
        self.assertTrue(t2["edited"] and t2["segments"][0]["edited"])
        self.assertFalse(t["edited"])  # the original isn't changed

    def test_other_word_count_spreads_over_the_line(self):
        t = transcript("on va au garaje")
        s, e = t["segments"][0]["s"], t["segments"][0]["e"]
        t2 = transcripts.edit(t, 0, "  on  s'en va au garage ")
        seg = t2["segments"][0]
        self.assertEqual(seg["text"], "on s'en va au garage")
        self.assertEqual((seg["s"], seg["e"]), (s, e))
        ws = seg["words"]
        self.assertEqual(len(ws), 5)
        self.assertEqual(ws[0]["s"], s)
        self.assertAlmostEqual(ws[-1]["e"], e, places=1)
        self.assertTrue(all(a["e"] <= b["s"] + 0.01 for a, b in zip(ws, ws[1:])))

    def test_search_reads_the_correction(self):
        t2 = transcripts.edit(transcript("on va au garaje"), 0, "on va au garage")
        self.assertEqual(transcripts.find(transcripts.tokens(t2), "au garage")[0], "phrase")


class Saving(unittest.TestCase):
    """Through the folder index the way analyses write it: lock, local copy, push."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.nas = root / "nas" / "2025-06-04-shoot"
        self.nas.mkdir(parents=True)
        cache = root / "cache"
        self.patches = [mock.patch.object(store, "CACHE", cache),
                        mock.patch.object(transcripts, "PENDING", root / "transcripts-pending.json")]
        for p in self.patches:
            p.start()
        # An existing index with a clip in it (that must stay as it is).
        local = store.cache_path(self.nas)
        local.parent.mkdir(parents=True)
        db = store.connect(local)
        db.execute("INSERT INTO clips (file, size) VALUES ('C0001.MP4', 1)")
        db.commit()
        db.close()
        store.push(self.nas, local)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def nas_rows(self):
        return transcripts.load_db(self.nas / store.DB_NAME)

    def test_round_trip(self):
        t, written = transcripts.save(str(self.nas), "C0001.MP4", transcript("on va au garage"))
        self.assertTrue(written)
        got = self.nas_rows()["C0001.MP4"]
        self.assertEqual(got["segments"], t["segments"])
        self.assertEqual((got["language"], got["engine"], got["edited"]), ("fr", "whisper", False))
        self.assertEqual(transcripts.pending(str(self.nas)), {})
        db = sqlite3.connect(self.nas / store.DB_NAME)
        self.assertEqual(db.execute("SELECT file FROM clips").fetchall(), [("C0001.MP4",)])  # untouched
        self.assertEqual(db.execute("SELECT text FROM transcripts").fetchone()[0], "on va au garage")
        db.close()
        self.assertFalse((self.nas / store.LOCK_NAME).exists())

    def test_edit_round_trip(self):
        t, _ = transcripts.save(str(self.nas), "C0001.MP4", transcript("on va au garaje", "il fait beau"))
        t2, written = transcripts.save(str(self.nas), "C0001.MP4", transcripts.edit(t, 0, "on va au garage"))
        self.assertTrue(written)
        got = self.nas_rows()["C0001.MP4"]
        self.assertTrue(got["edited"])
        self.assertEqual(got["segments"][0]["text"], "on va au garage")
        self.assertTrue(got["segments"][0]["edited"])
        self.assertNotIn("edited", got["segments"][1])
        self.assertEqual(got["segments"][0]["s"], t["segments"][0]["s"])

    def test_waits_while_another_mac_has_the_folder(self):
        (self.nas / store.LOCK_NAME).write_text(f"studio-mac:123 {time.time()}")
        t, written = transcripts.save(str(self.nas), "C0001.MP4", transcript("on va au garage"))
        self.assertFalse(written)
        self.assertEqual(self.nas_rows(), {})
        self.assertIn("C0001.MP4", transcripts.pending(str(self.nas)))
        # Reads count it as saved meanwhile.
        local = store.cache_path(self.nas)
        self.assertEqual(transcripts.load_all([(local, str(self.nas))])[(local.stem, "C0001.MP4")]["segments"],
                         t["segments"])
        (self.nas / store.LOCK_NAME).unlink()
        self.assertEqual(transcripts.flush_all(), 0)
        self.assertIn("C0001.MP4", self.nas_rows())
        self.assertEqual(transcripts.pending(str(self.nas)), {})


if __name__ == "__main__":
    unittest.main()


class SpokenLayer(unittest.TestCase):
    """Routing and topic matching (summaries + tags), no API calls."""

    def setUp(self):
        t = transcript("So yeah the car broke down last week", "and honestly it was a relief", "now I'm building my own thing")
        self.t = transcripts.with_summary(t, "the user raconte la panne de sa voiture et son nouveau projet.",
                                          ["breakdown", "panne", "Car repair", "réparation auto"], "test")
        self.toks, self.index = transcripts.tokens(self.t), transcripts.topic_index(self.t)

    def test_routing_english_and_french(self):
        for q, want in [("video where I talk about my breakdown story", "my breakdown story"),
                        ("clips where I say I'm tired", "I'm tired"),
                        ("videos about the garage", "the garage"),
                        ("vidéo où je parle de ma panne", "ma panne"),
                        ("où je dis que je suis fatigué", "je suis fatigué"),
                        ("je parle du garage", "garage")]:
            text, rest, mode = transcripts.spoken_query(q)
            self.assertEqual((text, mode), (want, "about"), q)
        self.assertEqual(transcripts.spoken_query("people talking at a table")[2], None)
        self.assertEqual(transcripts.spoken_query("talking head")[2], None)

    def test_breakdown_story_finds_it(self):
        for q in ("my breakdown story", "it broke down", "panne", "car repair", "reparation auto"):
            h = transcripts.match(self.toks, self.index, q, "about")
            self.assertIsNotNone(h, q)
        self.assertIsNone(transcripts.match(self.toks, self.index, "wedding cake", "about"))

    def test_picture_search_only_takes_clear_cases(self):
        self.assertIsNotNone(transcripts.match(self.toks, self.index, "breakdown", "mixed"))           # a tag
        self.assertIsNotNone(transcripts.match(self.toks, self.index, "building my own", "mixed"))  # said in a row
        self.assertIsNone(transcripts.match(self.toks, self.index, "relief week", "mixed"))         # only scattered words

    def test_summary_goes_stale_after_a_correction(self):
        self.assertFalse(transcripts.summary_of(self.t)["stale"])
        t2 = transcripts.edit(self.t, 1, "and honestly it was a big relief")
        self.assertTrue(transcripts.summary_of(t2)["stale"])
        self.assertEqual(t2["segments"][1]["orig"], "and honestly it was a relief")
        self.assertEqual(transcripts.summary_of(self.t)["tags"][2], "car repair")  # lower case

    def test_retakes_collapse_but_conversation_stays(self):
        lines = ["So the reason I", "So the reason I sold it was money.", "Um, okay.",
                 "So the reason I sold it was the money.", "Oui.", "Oui.", "Ok ok.", "Ok ok.", "Next point."]
        out = transcripts.collapse_retakes([{"s": i, "text": x} for i, x in enumerate(lines)])
        self.assertEqual([(s["text"], s.get("takes")) for s in out],
                         [("Um, okay.", None), ("So the reason I sold it was the money.", 3), ("Oui.", None),
                          ("Oui.", None), ("Ok ok.", None), ("Ok ok.", None), ("Next point.", None)])

    def test_long_transcripts_keep_their_end(self):
        import random
        rnd = random.Random(1)
        vocab = "chat chien maison soleil pluie route vélo lac montagne café ami travail film musique".split()
        t = transcript(*[" ".join(rnd.choice(vocab) for _ in range(6)) + f" {i}" for i in range(400)])
        text = transcripts.compact_text(t, limit=2000)
        self.assertLess(len(text), 2600)
        self.assertIn("every", text.splitlines()[0])
        self.assertGreaterEqual(int(text.splitlines()[-1].split()[-1]), 380)  # the end is there, not cut off

    @unittest.skipUnless(__import__("vf.ask", fromlist=["x"]).api_key(), "no Claude API key")
    def test_claude_summary(self):
        from vf import summarize
        data, usage = summarize.summarize(self.t)
        self.assertTrue(data["summary"] and data["tags"])


class Corrections(unittest.TestCase):
    def setUp(self):
        from vf import corrections
        self.c = corrections
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.p = mock.patch.object(corrections, "PENDING", self.base / "pending.jsonl")
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def fix(self, original, corrected, s=0.0, path="/v/a.MP4", lang="fr"):
        clip = {"id": "x:1", "path": path}
        seg = {"s": s, "e": s + 2, "text": original}
        return self.c.record(clip, seg, corrected, {"language": lang, "engine": "whisper", "model": "m"}, base=self.base)

    def test_word_fixes(self):
        self.assertEqual(self.c.word_fixes("on va au garaje, ok", "On va au garage, ok!"), [("on", "On"), ("garaje", "garage")])
        self.assertEqual(self.c.word_fixes("c'est à quebec", "c'est à Québec"), [("quebec", "Québec")])
        self.assertEqual(self.c.word_fixes("bon ben là", "bon ben là."), [])

    def test_log_round_trip_keeps_the_model_text(self):
        self.fix("on va au garaje", "on va au garage")
        rows = self.c.read_log(self.base)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["original"], rows[0]["corrected"], rows[0]["language"]),
                         ("on va au garaje", "on va au garage", "fr"))
        # Corrected again later: the model's text is still the original.
        seg = {"s": 0.0, "e": 2.0, "text": "on va au garage", "orig": "on va au garaje"}
        self.c.record({"id": "x:1", "path": "/v/a.MP4"}, seg, "on s'en va au garage", {"language": "fr"}, base=self.base)
        last = self.c.latest(self.c.read_log(self.base))
        self.assertEqual(len(last), 1)
        self.assertEqual(last[0]["original"], "on va au garaje")
        self.assertEqual(len((self.base / self.c.LOG_NAME).read_text().splitlines()), 2)  # append-only

    def test_vocabulary(self):
        self.fix("j'ai vu Alix hier", "j'ai vu Alex hier", 0)
        self.fix("Alix est là", "Alex est là", 5)
        self.fix("on va à st glinglin", "on va à Saint-Glinglin", 9)
        v = self.c.vocabulary(self.c.read_log(self.base), "fr")
        self.assertTrue(v.startswith("Alex"))
        self.assertIn("Saint-Glinglin", v)
        self.assertEqual(self.c.vocabulary(self.c.read_log(self.base), "en"), "")
        self.assertLessEqual(len(self.c.vocabulary([{"language": "fr", "original": "a", "corrected": "x" * 40 + f" w{i}",
                                                     "path": str(i), "s": 0} for i in range(100)], "fr")), self.c.PROMPT_CHARS)

    def test_rule_after_two_fixes(self):
        self.fix("j'ai vu Alix hier", "j'ai vu Alex hier", 0)
        self.assertEqual(self.c.read_rules(self.base), [])
        self.fix("Alix est là", "Alex est là", 5)
        rules = self.c.read_rules(self.base)
        self.assertEqual([(r["from"], r["to"], r["count"]) for r in rules], [("Alix", "Alex", 2)])
        # Turned off by the user: stays off when rules are re-derived.
        self.c.set_rule("fr", "alix", enabled=False, base=self.base)
        self.fix("salut Alix", "salut Alex", 9)
        self.assertEqual([(r["count"], r["enabled"]) for r in self.c.read_rules(self.base)], [(3, False)])

    def test_rules_apply_whole_words_any_case_and_accents(self):
        rules = [{"language": "fr", "from": "garaje", "to": "garage", "enabled": True},
                 {"language": "fr", "from": "st glinglin", "to": "Saint-Glinglin", "enabled": True},
                 {"language": "fr", "from": "alix", "to": "Alex", "enabled": False},
                 {"language": "en", "from": "go", "to": "gone", "enabled": True}]
        t = transcript("Garaje, on va au GARAJE près de St Glinglin", "garajex Alix go")
        out = self.c.apply_rules(t, rules)
        self.assertEqual(out["segments"][0]["text"], "Garage, on va au GARAGE près de Saint-Glinglin")
        self.assertEqual(out["segments"][1]["text"], "garajex Alix go")  # not a whole word, off, other language
        auto = [w for w in out["segments"][0]["words"] if w.get("auto")]
        self.assertEqual([(w["w"], w["auto"]) for w in auto],
                         [("Garage,", "Garaje,"), ("GARAGE", "GARAJE"), ("Saint-Glinglin", "St Glinglin")])
        self.assertEqual(auto[2]["s"], t["segments"][0]["words"][7]["s"])
        accented = transcript("on mange à Garàje")
        self.assertEqual(self.c.apply_rules(accented, rules)["segments"][0]["text"], "on mange à Garage")

    def test_nas_away_keeps_it_here(self):
        self.c.record({"id": "x:1", "path": "/v/a.MP4"}, {"s": 0, "e": 1, "text": "a b"}, "a c", {"language": "fr"},
                      base=self.base / "missing")
        self.assertTrue((self.base / "pending.jsonl").exists())
        self.assertTrue(self.c.flush(self.base))
        self.assertEqual(len(self.c.read_log(self.base)), 1)
        self.assertFalse((self.base / "pending.jsonl").exists())

    def test_stats(self):
        self.fix("a b c", "a b d", 0)
        self.fix("a b c", "a b e", 10, lang="en")
        st = self.c.stats(self.base)
        self.assertEqual(st["corrections"], 2)
        self.assertAlmostEqual(st["languages"]["fr"]["hours"], 2 / 3600, places=3)


class Speakers(unittest.TestCase):
    def test_lines_split_where_the_speaker_changes(self):
        seg = {"s": 0.0, "e": 4.0, "text": "salut ça va oui très bien merci", "words": [
            {"w": w, "s": i * 0.5, "e": i * 0.5 + 0.45} for i, w in enumerate("salut ça va oui très bien merci".split())]}
        turns = [{"speaker": "A", "s": 0.0, "e": 1.4}, {"speaker": "B", "s": 1.3, "e": 4.0}]
        out = transcripts.assign_speakers([seg], turns)
        self.assertEqual([(s["speaker"], s["text"]) for s in out], [("A", "salut ça va"), ("B", "oui très bien merci")])
        self.assertEqual((out[1]["s"], out[1]["e"]), (1.5, 3.45))

    def test_overlap_goes_to_the_dominant_speaker_and_blips_are_ignored(self):
        ws = [{"w": f"w{i}", "s": float(i), "e": i + 0.9} for i in range(6)]
        seg = {"s": 0.0, "e": 5.9, "text": " ".join(w["w"] for w in ws), "words": ws}
        turns = [{"speaker": "A", "s": 0.0, "e": 6.0}, {"speaker": "B", "s": 2.0, "e": 2.3}]  # B: a short "ouais"
        self.assertEqual([s["speaker"] for s in transcripts.assign_speakers([seg], turns)], ["A"])

    def test_numbered_by_appearance_with_voice_prints(self):
        t = transcript("bonjour tout le monde", "allo")
        turns = [{"speaker": "X", "s": 0, "e": 1.9}, {"speaker": "Y", "s": 2.5, "e": 4}]
        t2 = transcripts.with_speakers(t, turns, {"X": [0.1] * 256, "Y": [0.2] * 256})
        self.assertEqual([s["speaker"] for s in t2["segments"]], ["S1", "S2"])
        self.assertEqual(len(t2["speakers"]["S2"]["embedding"]), 256)
        named = transcripts.name_speaker(t2, "S2", "Max")
        self.assertEqual(transcripts.lines_of(named, "max")["segments"][0]["text"], "allo")
        self.assertIsNone(transcripts.lines_of(named, "Alex"))
        with self.assertRaises(KeyError):
            transcripts.name_speaker(t2, "S9", "x")

    def test_who_talks_queries(self):
        self.assertEqual(transcripts.speaker_query("video where Max talks about the garage"), ("Max", "the garage"))
        self.assertEqual(transcripts.speaker_query("où Léa parle du garage"), ("Léa", "garage"))
        self.assertIsNone(transcripts.speaker_query("where I talk about my breakdown"))
        self.assertIsNone(transcripts.speaker_query("dog at the beach"))


class EnglishPlurals(unittest.TestCase):
    def test_oes_and_ies(self):
        from vf.transcripts import key
        self.assertEqual(key("tornadoes"), key("tornado"))
        self.assertEqual(key("stories"), key("story"))
        self.assertEqual(key("garages"), key("garage"))
        self.assertEqual(key("shoes"), key("shoe"))
