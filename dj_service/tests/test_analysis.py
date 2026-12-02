import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import analysis

BAR = 2.0  # 120 BPM, 4/4
RAW = {
    "worker_version": 2,
    "duration": 82.0,
    # 16 quiet intro bars, 16 loud chorus bars, 8 medium outro bars; vocals from bar 5
    "bar_energy": {"mix": [-20.0] * 16 + [-10.0] * 16 + [-15.0] * 8,
                   "drums": [-30.0] * 16 + [-14.0] * 16 + [-20.0] * 8,
                   "vocals": [-60.0] * 4 + [-18.0] * 36},
    "bpm": 120,
    "downbeats": [0.5 + BAR * i for i in range(40)],
    "segments": [
        {"start": 0.0, "end": 0.5, "label": "start"},
        {"start": 0.0, "end": 0.6, "label": "intro"},      # pickup before bar 1: must be dropped
        {"start": 0.5, "end": 32.5, "label": "intro"},     # 16 bars
        {"start": 32.6, "end": 64.5, "label": "chorus"},   # 16 bars, start slightly off-grid
        {"start": 64.5, "end": 80.5, "label": "outro"},    # 8 bars
    ],
}


class PhraseTests(unittest.TestCase):
    def test_sections_snap_to_bars(self):
        m = analysis.phrase_map(RAW, phrase_bars=8)
        self.assertEqual(m["bar_seconds"], 2.0)
        self.assertEqual([(s["label"], s["start_bar"], s["bars"]) for s in m["sections"]],
                         [("intro", 1, 16), ("chorus", 17, 16), ("outro", 33, 8)])
        self.assertEqual(m["sections"][1]["start"], 32.5)

    def test_phrases_every_n_bars_anchored_per_section(self):
        m = analysis.phrase_map(RAW, phrase_bars=8)
        self.assertEqual([p["bar"] for p in m["phrases"]], [1, 9, 17, 25, 33])
        self.assertEqual(analysis.summarize(RAW, 16)["shape"], "intro > chorus > outro")
        self.assertEqual([p["bar"] for p in analysis.phrase_map(RAW, 16)["phrases"]], [1, 17, 33])

    def test_energy_and_vocal_in(self):
        s = analysis.summarize(RAW)
        self.assertEqual(s["vocal_in_bar"], 5)
        self.assertEqual([x["energy"] for x in s["sections"]], [1.0, 10.0, 5.5])
        self.assertTrue(1 <= s["track_energy"] <= 10)

    def test_too_few_downbeats(self):
        self.assertEqual(analysis.phrase_map({"downbeats": [1.0]})["phrases"], [])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class AnalyzeFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.track = root / "Song.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        str(self.track)], check=True)
        self.fake_py = root / "fake-python"
        self.fake_py.write_text("#!/bin/sh\necho 'model noise'\necho '%s'\n" % json.dumps(RAW))
        self.fake_py.chmod(self.fake_py.stat().st_mode | stat.S_IEXEC)
        self.env = mock.patch.dict(os.environ, {"APR_DJ_ANALYSIS_PYTHON": str(self.fake_py),
                                                "APR_DJ_ANALYSIS_CACHE": str(root / "cache")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_analyze_caches_and_leaves_source_untouched(self):
        before = self.track.read_bytes()
        first = analysis.analyze_file(self.track)
        self.assertFalse(first["cached"])
        self.assertEqual(first["bpm"], 120)
        self.assertEqual(first["shape"], "intro > chorus > outro")
        second = analysis.analyze_file(self.track)
        self.assertTrue(second["cached"])
        self.assertEqual(self.track.read_bytes(), before)

    def test_rejects_non_audio_and_missing(self):
        with self.assertRaises(analysis.AnalysisError):
            analysis.analyze_file(Path(self.tmp.name) / "missing.mp3")
        txt = Path(self.tmp.name) / "notes.txt"
        txt.write_text("x")
        with self.assertRaises(analysis.AnalysisError):
            analysis.analyze_file(txt)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class CacheKeyTests(unittest.TestCase):
    def test_tag_changes_keep_the_key_audio_changes_do_not(self):
        import subprocess
        from mutagen.id3 import GEOB, ID3, TIT2
        with tempfile.TemporaryDirectory() as t:
            def make(name, freq):
                p = Path(t) / name
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=20",
                                "-c:a", "libmp3lame", str(p)], check=True)
                return p
            p, other = make("a.mp3", 220), make("b.mp3", 330)
            before = analysis.cache_key(p)
            tags = ID3(p)
            tags.add(TIT2(encoding=1, text="New title"))
            tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers2", data=b"\x01\x01" * 600))
            tags.save(p, v2_version=3)
            self.assertEqual(analysis.cache_key(p), before)          # cues/tags written: analysis kept
            self.assertNotEqual(analysis.cache_key(other), before)    # different audio
