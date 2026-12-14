import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import serato_insight as si

BPM = 120.0          # 2 s per bar
DUR = 480.0          # 240 bars; the overview has 240 columns, so one column = one bar


def wave(levels):
    """An overview whose column i has loudness levels[i] (0-1)."""
    return [bytearray([int(v * 200)] * 16) for v in levels]


def techno():
    """Intro 32 bars at half energy, full to bar 128, 32-bar breakdown, full to bar 224, outro 16 bars."""
    return [0.4] * 32 + [1.0] * 96 + [0.2] * 32 + [1.0] * 64 + [0.3] * 16


class InsightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mp3 = Path(self.tmp.name) / "t.mp3"
        self.mp3.write_bytes(b"x")
        self.patches = [mock.patch.object(si, "_duration", lambda p: DUR)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_on(self, levels, autogain=0.5):
        with mock.patch.object(si, "_tags", lambda p: (wave(levels), autogain, BPM, None)):
            return si.insight(self.mp3)

    def test_finds_intro_breakdown_drop_outro_on_bars(self):
        x = self.run_on(techno())
        self.assertEqual(x["intro_end"]["bar"], 33)
        self.assertEqual(len(x["breakdowns"]), 1)
        b = x["breakdowns"][0]
        self.assertEqual((b["start"]["bar"], b["drop"]["bar"], b["bars"]), (129, 161, 32))
        self.assertAlmostEqual(b["start"]["at"], 256.0, delta=0.01)     # bar 129 at 2 s per bar
        self.assertEqual(x["outro_start"]["bar"], 225)
        self.assertEqual(x["shape"], "1 breakdown, 1 big")
        self.assertIn("note", x)                                          # no Serato grid

    def test_cue_proposals_follow_the_dance_layout(self):
        cues = {c["pad"]: (c["name"], c["bar"]) for c in self.run_on(techno())["cue_proposals"]}
        self.assertEqual(cues[1], ("Start", 1))
        self.assertEqual(cues[2], ("Mix in", 33))
        self.assertEqual(cues[3], ("Breakdown", 129))
        self.assertEqual(cues[4], ("Drop", 161))
        self.assertEqual(cues[7], ("Outro", 225))
        self.assertNotIn(8, cues)                                         # last 16 bars = the outro here
        self.assertNotIn(5, cues)                                         # only one breakdown

    def test_last16_kept_when_the_outro_is_long(self):
        lv = [0.4] * 32 + [1.0] * 176 + [0.3] * 32                       # 32-bar outro: last 16 is 16 bars later
        cues = {c["pad"]: c["bar"] for c in self.run_on(lv)["cue_proposals"]}
        self.assertEqual((cues[7], cues[8]), (209, 225))

    def test_short_dips_ignored_and_flat_track_is_steady(self):
        lv = [1.0] * 100 + [0.2] * 3 + [1.0] * 137                       # a 3-bar dip is not a breakdown
        x = self.run_on(lv)
        self.assertEqual(x["breakdowns"], [])
        self.assertEqual(x["shape"], "steady (no breakdown)")

    def test_off_phrase_change_snaps_to_phrase(self):
        # changes at bars 33 and 129 set the phrase; a drop found at bar 162 (1 bar late) lands on 161
        lv = [0.4] * 32 + [1.0] * 96 + [0.2] * 33 + [1.0] * 79
        x = self.run_on(lv)
        self.assertEqual([b["drop"]["bar"] for b in x["breakdowns"]], [161])

    def test_level_comparable_and_errors(self):
        loud, quiet = self.run_on([1.0] * 240), self.run_on([0.5] * 240)
        self.assertGreater(loud["level"], quiet["level"])
        with mock.patch.object(si, "_tags", side_effect=si.InsightError("Serato hasn't analysed")):
            with self.assertRaises(si.InsightError):
                si.insight(self.mp3)
        with self.assertRaises(si.InsightError):
            si.insight(Path(self.tmp.name) / "a.flac")

    def test_scan_caches_and_ranks(self):
        cache = Path(self.tmp.name) / "insight.json"
        other = Path(self.tmp.name) / "u.mp3"
        other.write_bytes(b"y")
        levels = {str(self.mp3): [1.0] * 240, str(other): [0.5] * 240}
        calls = []

        def tags(p):
            calls.append(p)
            return wave(levels[str(p)]), 0.0, BPM, None
        tracks = [{"id": 1, "path": str(self.mp3)}, {"id": 2, "path": str(other)}, {"id": 3, "path": "/gone.mp3"}]
        with mock.patch.dict(os.environ, {"APR_DJ_INSIGHT": str(cache)}), mock.patch.object(si, "_tags", tags):
            r = si.scan(tracks)
            self.assertEqual((r["read_now"], r["in_cache"], r["remaining"]), (2, 2, 0))
            r2 = si.scan(tracks)
            self.assertEqual(r2["read_now"], 0)                           # cached
            self.assertEqual(len(calls), 2)
            data = json.loads(cache.read_text())
        self.assertGreater(data[str(self.mp3)]["level_pct"], data[str(other)]["level_pct"])


if __name__ == "__main__":
    unittest.main()
