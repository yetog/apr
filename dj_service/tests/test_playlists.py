import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import playlists


class PlaylistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.music = self.root / "music"
        self.music.mkdir()
        self.out = self.root / "playlists"
        self.env = mock.patch.dict(os.environ, {"APR_DJ_PLAYLISTS": str(self.out)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def track(self, i, bpm, color=0xFF99FF, genre="House", key="8A", energy=None, exists=True, **kw):
        p = self.music / f"t{i}.mp3"
        if exists:
            p.write_bytes(b"x")
        t = {"id": i, "artist": f"Artist {i}", "title": f"Song {i}", "genre": genre, "key": key, "bpm": bpm,
             "length_sec": 200.4, "format": "mp3", "color": color, "plays": 0, "is_missing": 0, "path": str(p)}
        if energy is not None:
            t["energy"] = energy
        t.update(kw)
        return t

    def lib(self):
        return [self.track(1, 124, energy=0.9),
                self.track(2, 120, energy=0.4, key="9B"),
                self.track(3, 128, color=0xFF9999, genre="Techno"),
                self.track(4, 95, genre="Hip Hop/Rap", key="8A"),
                self.track(5, 122, exists=False),
                self.track(6, 126, path=None),
                self.track(7, 125, is_missing=1),
                self.track(8, 121, format="streaming")]

    def test_filters(self):
        got = playlists.build(self.lib(), colors=["Pink"], bpm=(118, 130), genres=["house"])
        self.assertEqual([t["id"] for t in got], [2, 1])            # ordered by bpm; gone/missing/streaming skipped
        self.assertEqual(got[0]["color_name"], "pink")
        self.assertEqual([t["id"] for t in playlists.build(self.lib(), keys=["8a"])], [4, 1, 3])
        self.assertEqual([t["id"] for t in playlists.build(self.lib(), genres=["TECHNO", "hip hop"])], [4, 3])
        self.assertEqual(len(playlists.build(self.lib(), limit=2)), 2)

    def test_orders(self):
        lib = self.lib()
        self.assertEqual([t["id"] for t in playlists.build(lib, order="energy")][:2], [2, 1])   # energy first
        self.assertEqual([t["id"] for t in playlists.build(lib, colors=["red"], order="energy")], [3])  # falls back
        self.assertEqual([t["id"] for t in playlists.build(lib, order="camelot")], [4, 1, 3, 2])

    def test_bad_arguments(self):
        with self.assertRaises(playlists.PlaylistError):
            playlists.build(self.lib(), colors=["purple"])
        with self.assertRaises(playlists.PlaylistError):
            playlists.build(self.lib(), order="random")
        with self.assertRaises(playlists.PlaylistError):
            playlists.build(self.lib(), bpm=(130, 120))

    def test_write_m3u(self):
        tracks = playlists.build(self.lib(), colors=["pink"], genres=["house"])
        p = playlists.write_m3u("Pink / House: 120+", tracks)
        self.assertEqual(p.parent, self.out)
        self.assertNotIn("/", p.name.replace(".m3u", "").replace(" ", ""))
        lines = p.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertEqual(lines[1], "#EXTINF:200,Artist 2 - Song 2")
        self.assertEqual(lines[2], str(Path(tracks[0]["path"]).resolve()))
        self.assertEqual(len(lines), 1 + 2 * len(tracks))
        with self.assertRaises(playlists.PlaylistError):
            playlists.write_m3u("Pink / House: 120+", tracks)            # no silent overwrite
        playlists.write_m3u("Pink / House: 120+", tracks[:1], overwrite=True)
        self.assertEqual(len(p.read_text().splitlines()), 3)

    def test_write_refuses_serato_and_music_folders(self):
        tracks = playlists.build(self.lib())
        with self.assertRaises(playlists.PlaylistError):
            playlists.write_m3u("x", tracks, folder=self.root / "_Serato_" / "Subcrates")
        with self.assertRaises(playlists.PlaylistError):
            playlists.write_m3u("x", tracks, folder=self.music)
        with self.assertRaises(playlists.PlaylistError):
            playlists.write_m3u("x", [])
        with self.assertRaises(playlists.PlaylistError):
            playlists.write_m3u("///", tracks)
        self.assertFalse((self.root / "_Serato_").exists())


if __name__ == "__main__":
    unittest.main()
