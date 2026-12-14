import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mutagen.id3 import GEOB, ID3

from dj_copilot import cue_review, cue_writer

try:
    from serato_tools.track_cues_v2 import TrackCuesV2
except ImportError:  # optional extra
    TrackCuesV2 = None


def analysis():
    """120 BPM, a beat every 0.5 s from 0.5 s, 14 bars: intro 1-4, verse 5-8, chorus 9-12, outro 13-14."""
    beats = [0.5 + 0.5 * i for i in range(56)]
    sections = [{"label": "intro", "start_bar": 1, "bars": 4, "energy": 3},
                {"label": "verse", "start_bar": 5, "bars": 4, "energy": 5},
                {"label": "chorus", "start_bar": 9, "bars": 4, "energy": 8},
                {"label": "outro", "start_bar": 13, "bars": 2, "energy": 4}]
    return {"bpm": 120, "bars": 14, "sections": sections, "vocal_in_bar": 5,
            "_raw": {"beats": beats, "downbeats": beats[::4], "beat_positions": [1, 2, 3, 4] * 14}}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and TrackCuesV2, "ffmpeg or serato-tools missing")
class CueReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"APR_DJ_CUE_BACKUPS": str(self.root / "backups"),
                                                "APR_DJ_CUE_LAYOUT": str(self.root / "none.json")})
        self.env.start()
        self.p_running = mock.patch.object(cue_writer, "serato_running", lambda: False)
        self.p_running.start()

    def tearDown(self):
        self.p_running.stop()
        self.env.stop()
        self.tmp.cleanup()

    def mp3(self, cues):
        p = self.root / "t.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=30",
                        "-c:a", "libmp3lame", "-write_xing", "0", str(p)], check=True)   # no decoder offset
        tag = TrackCuesV2(cue_writer.EMPTY_M2)

        def add(info):
            for pad, ms in cues:
                info.cues.append(TrackCuesV2.CueEntry(b"\x00", pad - 1, ms, b"\x00", b"\xcc\x00\x00", b"\x00\x00", ""))
            return info
        tag.modify_entries(add)
        tags = ID3()
        tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=cue_writer.M2, data=tag._raw_data))
        tags.save(p, v2_version=3)
        return p

    def test_review_reads_your_pads(self):
        # pad 1 on bar 1; pad 2 = same spot; pad 3 80 ms late on bar 5 (vocal in); pad 4 between beats (pickup)
        p = self.mp3([(1, 500), (2, 510), (3, 8580), (4, 12_750)])
        r = cue_review.review(analysis(), p)
        pads = {x["pad"]: x for x in r["your_pads"]}
        self.assertEqual(pads[1]["verdict"], "on the beat")
        self.assertEqual(pads[1]["where"], "bar 1, beat 1 (start of intro)")
        self.assertEqual(pads[2]["verdict"], "same spot as pad 1")
        self.assertEqual(pads[3]["verdict"], "80 ms late")
        self.assertEqual(pads[3]["matches"], "Vocal in")
        self.assertTrue(pads[4]["verdict"].startswith("between beats"))
        kinds = {(s["kind"], s["pad"]) for s in r["suggestions"]}
        self.assertIn(("nudge", 3), kinds)
        self.assertNotIn(("nudge", 4), kinds)                        # a pickup is left alone
        adds = [s for s in r["suggestions"] if s["kind"] == "add"]
        self.assertTrue(all(s["pad"] not in (1, 2, 3, 4) for s in adds))   # only free pads
        self.assertIn("First hook", [s["name"] for s in adds])

    def test_apply_only_picked_and_refuses_moved_pads(self):
        p = self.mp3([(1, 500), (3, 8580)])
        r = cue_review.review(analysis(), p)
        nudge = next(s for s in r["suggestions"] if s["kind"] == "nudge")
        add = next(s for s in r["suggestions"] if s["kind"] == "add" and s["name"] == "First hook")
        cue_review.apply(r, [nudge["id"], add["id"]])
        now = {c["pad"]: c for c in cue_writer.existing(p)["cues"]}
        self.assertEqual(now[3]["ms"], 8500)                         # nudged onto the beat
        self.assertEqual(now[1]["ms"], 500)                          # untouched
        self.assertEqual(now[add["pad"]]["name"], "First hook")
        self.assertEqual(len(now), 3)                                # nothing else written
        with self.assertRaises(cue_writer.CueWriteError):
            cue_review.apply(r, [nudge["id"]])                       # stale review: pad 3 moved since
        with self.assertRaises(ValueError):
            cue_review.apply(r, ["s99"])
        cue_writer.undo(p)
        self.assertEqual(sorted(c["ms"] for c in cue_writer.existing(p)["cues"]), [500, 8580])

    def test_duplicate_pad_reused_when_no_pad_is_free(self):
        p = self.mp3([(n, 500) if n in (1, 2) else (n, 500 + 2000 * n) for n in range(1, 9)])
        r = cue_review.review(analysis(), p)
        rep = [s for s in r["suggestions"] if s["kind"] == "replace"]
        self.assertEqual([s["pad"] for s in rep], [2])
        cue_review.apply(r, [rep[0]["id"]])
        pad2 = next(c for c in cue_writer.existing(p)["cues"] if c["pad"] == 2)
        self.assertEqual(pad2["name"], rep[0]["name"])
        self.assertEqual(pad2["ms"], rep[0]["to_ms"])


if __name__ == "__main__":
    unittest.main()
