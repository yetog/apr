import base64
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mutagen.id3 import GEOB, ID3, TIT2

from dj_copilot import cue_writer

try:
    from serato_tools.track_cues_v2 import TrackCuesV2
except ImportError:  # optional extra
    TrackCuesV2 = None


# a valid legacy Serato Markers_ tag: version, 0 slots, white track colour
LEGACY = b"\x02\x05" + b"\x00\x00\x00\x00" + b"\x07\x7f\x7f\x7f"


def proposals(times):
    names = ["Start", "Vocal in", "First hook", "Verse 2", "Breakdown", "Last hook", "Outro", "Last 16"]
    return [{"pad": i + 1, "name": names[i], "time": t, "bar": i + 1, "reason": "test"} for i, t in enumerate(times)]


def markers2(cues):
    """A Markers2 tag holding `cues` = [(pad, ms)], as Serato would write it."""
    tag = TrackCuesV2(cue_writer.EMPTY_M2)

    def add(info):
        for pad, ms in cues:
            info.cues.append(TrackCuesV2.CueEntry(b"\x00", pad - 1, ms, b"\x00", b"\xcc\x00\x00", b"\x00\x00", ""))
        return info
    tag.modify_entries(add)
    return tag._raw_data


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and TrackCuesV2, "ffmpeg or serato-tools missing")
class CueWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"APR_DJ_CUE_BACKUPS": str(self.root / "backups")})
        self.env.start()
        self.p_running = mock.patch.object(cue_writer, "serato_running", lambda: False)
        self.p_running.start()

    def tearDown(self):
        self.p_running.stop()
        self.env.stop()
        self.tmp.cleanup()

    def mp3(self, name="t.mp3", xing=True, cues=(), id3=3):
        p = self.root / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=30",
                        "-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "1" if xing else "0", str(p)], check=True)
        tags = ID3()
        tags.add(TIT2(encoding=1, text="Test Song"))
        if cues:
            tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=cue_writer.M2, data=markers2(cues)))
            tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=cue_writer.M1, data=LEGACY))
        tags.save(p, v2_version=id3)
        return p

    def audio_md5(self, p):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a", "-f", "md5", "-"],
                              capture_output=True, text=True).stdout

    def test_decoder_offset(self):
        self.assertAlmostEqual(cue_writer.decoder_offset_ms(self.mp3("x.mp3", xing=True)), 51.2, delta=1)
        self.assertEqual(cue_writer.decoder_offset_ms(self.mp3("n.mp3", xing=False)), 0.0)

    def test_fill_empty_keeps_your_pads_and_undo_restores(self):
        p = self.mp3(cues=[(1, 500), (2, 10_000)])
        original_m2 = bytes(ID3(p)["GEOB:" + cue_writer.M2].data)
        audio = self.audio_md5(p)
        # pad 1/2 yours; pad 3 lands 0.2 s from your pad 2 (bpm 120 → beat 0.5 s); pad 4 past the end
        pl = cue_writer.plan(p, proposals([1.0, 4.0, 9.75, 40.0, 20.0]), bpm=120, duration=30)
        actions = {r["pad"]: (r["action"], r.get("why", "")) for r in pl["pads"]}
        self.assertEqual(actions[1][0], "keep")
        self.assertEqual(actions[2][0], "keep")
        self.assertEqual(actions[3], ("skip", "within a beat of your pad 2"))
        self.assertEqual(actions[4], ("skip", "past the end of the track"))
        self.assertEqual(actions[5][0], "write")
        self.assertAlmostEqual(pl["pads"][4]["ms"], 20_000 + pl["decoder_offset_ms"], delta=1)
        self.assertTrue(ID3(p).get("GEOB:" + cue_writer.M1))           # plan wrote nothing

        res = cue_writer.write(pl)
        self.assertEqual(res["written"], 1)
        now = cue_writer.existing(p)
        self.assertEqual([(c["pad"], c["ms"]) for c in now["cues"]][:2], [(1, 500), (2, 10_000)])
        self.assertEqual(now["cues"][2]["pad"], 5)
        self.assertEqual(now["cues"][2]["name"], "Breakdown")
        self.assertFalse(now["has_legacy"])                              # stale legacy tag removed
        self.assertEqual(ID3(p).version[:2], (2, 3))                     # ID3 version kept
        self.assertEqual(str(ID3(p)["TIT2"]), "Test Song")
        self.assertEqual(self.audio_md5(p), audio)                       # audio untouched

        cue_writer.undo(p)
        tags = ID3(p)
        self.assertEqual(bytes(tags["GEOB:" + cue_writer.M2].data), original_m2)
        self.assertEqual(bytes(tags["GEOB:" + cue_writer.M1].data), LEGACY)
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.undo(p)                                           # backup used up

    def test_backup_keeps_the_first_original(self):
        p = self.mp3(cues=[(1, 500)])
        original = bytes(ID3(p)["GEOB:" + cue_writer.M2].data)
        cue_writer.write(cue_writer.plan(p, proposals([1.0, 5.0]), bpm=120))
        cue_writer.write(cue_writer.plan(p, proposals([1.0, 5.0, 12.0]), bpm=120))
        self.assertEqual(len(cue_writer.existing(p)["cues"]), 3)
        cue_writer.undo(p)
        self.assertEqual(bytes(ID3(p)["GEOB:" + cue_writer.M2].data), original)

    def test_track_without_tags_gets_cues(self):
        p = self.mp3(id3=4)
        res = cue_writer.write(cue_writer.plan(p, proposals([1.0, 5.0]), bpm=120))
        self.assertEqual(res["written"], 2)
        self.assertEqual(ID3(p).version[:2], (2, 4))
        cue_writer.undo(p)
        self.assertIsNone(ID3(p).get("GEOB:" + cue_writer.M2))

    def test_untouched_only_skips_cued_tracks(self):
        p = self.mp3(cues=[(1, 500)])
        pl = cue_writer.plan(p, proposals([1.0, 5.0]), bpm=120, mode="untouched_only")
        self.assertEqual(pl["writes"], 0)
        self.assertEqual(cue_writer.write(pl)["written"], 0)
        with self.assertRaises(ValueError):
            cue_writer.plan(p, proposals([1.0]), bpm=120, mode="overwrite")

    def test_pad_set_after_plan_is_refused(self):
        p = self.mp3()
        pl = cue_writer.plan(p, proposals([1.0, 5.0]), bpm=120)
        tags = ID3(p)
        tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=cue_writer.M2, data=markers2([(2, 7000)])))
        tags.save(p, v2_version=3)
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.write(pl)
        self.assertEqual([c["ms"] for c in cue_writer.existing(p)["cues"]], [7000])

    def test_legacy_only_cues_block_the_write(self):
        p = self.mp3()
        fake = {"path": str(p), "id3_version": "2.3", "has_markers2": False, "has_legacy": True, "cues": [],
                "legacy_cues": [{"pad": 3, "ms": 4000}]}
        with mock.patch.object(cue_writer, "existing", lambda path: fake):
            pl = cue_writer.plan(p, proposals([1.0, 2.0, 8.0]), bpm=120)
        self.assertEqual(pl["pads"][2]["action"], "keep")                 # legacy pad counts as yours
        self.assertIn("legacy", pl["blocked"])
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.write(pl)

    def test_unreadable_legacy_tag_blocks(self):
        p = self.mp3()
        tags = ID3(p)
        tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=cue_writer.M1, data=b"\x02\x05junk"))
        tags.save(p, v2_version=3)
        pl = cue_writer.plan(p, proposals([1.0]), bpm=120)
        self.assertIn("legacy", pl["blocked"])
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.write(pl)

    def test_track_color_keeps_cues_and_undo_restores(self):
        p = self.mp3(cues=[(1, 500), (3, 9000)])
        original_m2 = bytes(ID3(p)["GEOB:" + cue_writer.M2].data)
        audio = self.audio_md5(p)
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.apply(p, track_color="123456")                    # not a Serato track colour
        res = cue_writer.apply(p, track_color="FF99FF")
        self.assertEqual(res["track_color"], "pink")
        now = cue_writer.existing(p)
        self.assertEqual(now["track_color"], "ff99ff")
        self.assertEqual([(c["pad"], c["ms"]) for c in now["cues"]], [(1, 500), (3, 9000)])
        self.assertEqual(self.audio_md5(p), audio)
        cue_writer.apply(p, track_color="99ffff")                        # recolour replaces, never duplicates
        self.assertEqual(cue_writer.existing(p)["track_color"], "99ffff")
        cue_writer.undo(p)
        self.assertEqual(bytes(ID3(p)["GEOB:" + cue_writer.M2].data), original_m2)

    def test_track_color_on_untagged_file(self):
        p = self.mp3(id3=4)
        cue_writer.apply(p, track_color="ff9999")
        self.assertEqual(cue_writer.existing(p)["track_color"], "ff9999")
        self.assertEqual(cue_writer.existing(p)["cues"], [])

    def test_only_mp3(self):
        f = self.root / "a.flac"
        f.write_bytes(b"x")
        with self.assertRaises(cue_writer.CueWriteError):
            cue_writer.existing(f)


if __name__ == "__main__":
    unittest.main()
