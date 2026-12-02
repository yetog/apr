"""Keys, hot cues, harmonic matching and mashup rendering (synthetic audio, no model needed)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import analysis, cues, keys, mashup, matching


class KeyTests(unittest.TestCase):
    def test_to_camelot(self):
        for k, want in {"10B": "10B", "4a": "4A", "Em": "9A", "F#m": "11A", "Ebm": "2A", "G#m": "1A",
                        "C": "8B", "Db": "3B", "A minor": "8A", "Bb major": "6B", "": None, "xyz": None}.items():
            with self.subTest(k=k):
                self.assertEqual(keys.to_camelot(k), want)

    def test_relations(self):
        self.assertEqual(keys.relation("8A", "8A"), "same")
        self.assertEqual(keys.relation("8A", "9A"), "adjacent")
        self.assertEqual(keys.relation("8A", "7A"), "adjacent")
        self.assertEqual(keys.relation("12A", "1A"), "adjacent")
        self.assertEqual(keys.relation("8A", "8B"), "relative")
        self.assertEqual(keys.relation("8A", "10A"), "boost")
        self.assertIsNone(keys.relation("8A", "3B"))

    def test_shift_and_best_shift(self):
        self.assertEqual(keys.shift("8B", 1), "3B")    # C -> C#
        self.assertEqual(keys.shift("8B", -1), "1B")   # C -> B
        self.assertEqual(keys.best_shift("8A", "8A"), (0, "same"))
        semis, rel = keys.best_shift("3A", "8A")       # Bbm vocal over Am beat: down 1 semitone
        self.assertEqual((semis, rel), (-1, "same"))

    def test_bpm_match(self):
        self.assertEqual(keys.bpm_match(100, 100), (0.0, 1.0))
        self.assertEqual(keys.bpm_match(140, 70)[1], 2.0)
        self.assertIsNone(keys.bpm_match(None, 100))


SUMMARY = {
    "bars": 40, "vocal_in_bar": 5,
    "sections": [
        {"label": "intro", "start_bar": 1, "bars": 8, "energy": 2.0},
        {"label": "verse", "start_bar": 9, "bars": 8, "energy": 5.0},
        {"label": "chorus", "start_bar": 17, "bars": 8, "energy": 9.0},
        {"label": "verse", "start_bar": 25, "bars": 4, "energy": 4.0},
        {"label": "chorus", "start_bar": 29, "bars": 8, "energy": 9.5},
        {"label": "outro", "start_bar": 37, "bars": 4, "energy": 3.0},
    ],
}
DOWNBEATS = [1.0 + 2 * i for i in range(40)]


class CueTests(unittest.TestCase):
    def test_default_layout(self):
        pads = {p["pad"]: p for p in cues.propose(SUMMARY, DOWNBEATS, cues.DEFAULT_LAYOUT)}
        self.assertEqual(pads[1]["bar"], 1)
        self.assertEqual(pads[2]["bar"], 5)
        self.assertEqual(pads[3]["bar"], 17)
        self.assertEqual(pads[4]["bar"], 25)            # verse after the first chorus
        self.assertEqual(pads[5]["bar"], 25)            # breakdown == verse 2 here ...
        self.assertIsNone(pads[5]["time"])              # ... so it is left empty, not duplicated
        self.assertIn("same bar as pad 4", pads[5]["reason"])
        self.assertEqual(pads[6]["bar"], 29)
        self.assertEqual(pads[7]["bar"], 37)
        self.assertEqual(pads[8]["bar"], 40 - 16 + 1)   # also bar 25 -> left empty
        self.assertIsNone(pads[8]["time"])
        self.assertEqual(pads[3]["time"], DOWNBEATS[16])

    def test_custom_layout_file(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "layout.json"
            f.write_text('{"1": "start", "2": "drop"}')
            with mock.patch.dict(os.environ, {"APR_DJ_CUE_LAYOUT": str(f)}):
                pads = cues.propose(SUMMARY, DOWNBEATS)
            self.assertEqual([p["name"] for p in pads], ["Start", "Drop"])
            self.assertEqual(pads[1]["bar"], 29)       # biggest energy jump: short verse -> last chorus (+5.5)
            f.write_text('{"1": "nonsense"}')
            with mock.patch.dict(os.environ, {"APR_DJ_CUE_LAYOUT": str(f)}):
                with self.assertRaises(ValueError):
                    cues.load_layout()


LIB = [
    {"id": 1, "artist": "A", "title": "Seed Song (Clean)", "key": "Am", "bpm": 100, "color": 0xFF9999, "plays": 5},
    {"id": 2, "artist": "B", "title": "Same Key", "key": "8A", "bpm": 102, "color": 0x99FF99, "plays": 1},
    {"id": 3, "artist": "C", "title": "Relative", "key": "C", "bpm": 99, "color": 0xFF9999, "plays": 0},
    {"id": 4, "artist": "D", "title": "Clash", "key": "F#", "bpm": 100, "color": 0, "plays": 50},
    {"id": 5, "artist": "E", "title": "Too Fast", "key": "Am", "bpm": 120, "color": 0, "plays": 0},
    {"id": 6, "artist": "A", "title": "Seed Song (Dirty)", "key": "Am", "bpm": 100, "color": 0, "plays": 0},
    {"id": 7, "artist": "F", "title": "Beat (Instrumental)", "key": "Bbm", "bpm": 97, "color": 0, "plays": 0},
    {"id": 8, "artist": "G", "title": "Half Time", "key": "Em", "bpm": 50, "color": 0, "plays": 0},
    {"id": 9, "artist": "A", "title": "Seed Song [Acapella]", "key": "Am", "bpm": 100, "color": 0, "plays": 0},
]


class MatchingTests(unittest.TestCase):
    def test_neighbors(self):
        r = matching.neighbors(LIB, 1)
        ids = [n["id"] for n in r["neighbors"]]
        self.assertEqual(ids[0], 2)                     # same key ranks first
        self.assertIn(3, ids)                           # relative major
        self.assertIn(8, ids)                           # adjacent key, half time
        self.assertNotIn(4, ids)                        # key clash
        self.assertNotIn(5, ids)                        # 20% faster
        self.assertNotIn(6, ids)                        # same song, other version
        self.assertNotIn(7, ids)                        # instrumentals are not set neighbours
        self.assertEqual([n["id"] for n in matching.neighbors(LIB, 1, color="red")["neighbors"]], [3])

    def test_mashup_candidates(self):
        r = matching.mashup_candidates(LIB, 1)
        self.assertEqual([b["id"] for b in r["beats"]], [7])
        self.assertEqual(r["beats"][0]["pitch_shift_semitones"], 1)    # A minor vocal up 1 to B-flat minor
        self.assertEqual([a["id"] for a in r["acapellas_owned"]], [9])

    def test_key_report(self):
        r = matching.key_report(LIB + [{"id": 10, "artist": "H", "title": "X", "key": ""}])
        self.assertEqual(r["no_key"], 1)
        self.assertEqual(r["camelot_notation"], 1)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("rubberband"), "ffmpeg/rubberband not installed")
class RenderTests(unittest.TestCase):
    def tone(self, path, freq, seconds):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                        "-ac", "2", "-ar", "44100", str(path)], check=True)

    def test_render_aligns_bars_and_writes_only_new_file(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            vocal_file, beat_file = t / "vocal (Acapella).wav", t / "beat (Instrumental).wav"
            self.tone(vocal_file, 440, 24)
            self.tone(beat_file, 220, 24)
            before = vocal_file.read_bytes()

            def fake(path, bpm, bar):
                raw = {"bpm": bpm, "downbeats": [0.5 + bar * i for i in range(int(22 / bar))],
                       "segments": [{"start": 0.5, "end": 22, "label": "chorus"}], "source": {"duration": 24.0}}
                return {"file": Path(path).name, "path": str(path), "stems": [], **analysis.summarize(raw), "_raw": raw}

            vocal, beat = fake(vocal_file, 100, 2.4), fake(beat_file, 96, 2.5)
            with mock.patch.dict(os.environ, {"APR_DJ_RENDERS": str(t / "renders")}):
                r = mashup.render(vocal, beat, True, True, bars=4, vocal_key="Am", beat_key="Am")
            out = Path(r["file"])
            self.assertTrue(out.is_file() and out.parent == t / "renders")
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                        str(out)], capture_output=True, text=True).stdout)
            self.assertAlmostEqual(dur, 4 * 2.5, delta=0.1)   # 4 bars at the beat's tempo
            self.assertEqual(r["pitch_shift_semitones"], 0)
            self.assertAlmostEqual(r["tempo"]["vocal_stretch_pct"], 4.2, delta=0.1)
            self.assertEqual(vocal_file.read_bytes(), before)

    def test_missing_stems_is_clear_error(self):
        raw = {"bpm": 100, "downbeats": [0.5 + 2.4 * i for i in range(8)], "segments": [], "source": {"duration": 20}}
        res = {"file": "x.mp3", "path": "/nope/x.mp3", "stems": [], **analysis.summarize(raw), "_raw": raw}
        with self.assertRaises(mashup.MashupError):
            mashup.render(res, res, False, False, bars=2)


if __name__ == "__main__":
    unittest.main()
