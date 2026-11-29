import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import serato, versions


def label(title, artist=""):
    p = versions.parse_title(title, artist)
    return p["core"], versions.version_label(p)


class ParseTests(unittest.TestCase):
    def test_dj_pool_tags(self):
        cases = {
            "MAGIC STICK (CLEAN8MIX)": ("magic stick", "intro clean"),
            "SOUTHERN HOSPITALITY (DIRTY8MIX)": ("southern hospitality", "intro dirty"),
            "Candy Shop (feat. Olivia) [Acapella Clean]": ("candy shop", "acapella clean"),
            "Pimpin (Instrumental)": ("pimpin", "instrumental"),
            "Stay Real [E]": ("stay real", "dirty"),
            "HEY PAPI (RADIO EDIT CLEAN)": ("hey papi", "edit clean"),
            "WHAT HAPPENED TO VIRGIL [CLEAN]  +++++++++++++++": ("what happened to virgil", "clean"),
            "TOP BACK REMIX CLEAN": ("top back", "remix clean"),
            "Bounce With Me": ("bounce with me", "original"),
        }
        for title, want in cases.items():
            with self.subTest(title=title):
                self.assertEqual(label(title), want)

    def test_artist_prefix_in_title_is_removed(self):
        self.assertEqual(label("Lil Mosey - Blueberry Faygo [OFFICIAL INSTRUMENTAL]", "Lil Mosey"),
                         ("blueberry faygo", "instrumental"))
        self.assertEqual(label("Wu Tang Clan - CREAM (Dirty8Mix) [BPM 90]", "WU TANG CLAN"),
                         ("cream", "intro dirty"))

    def test_title_word_is_not_a_tag_when_brackets_tag_it(self):
        self.assertEqual(label("Let's Get Dirty (Clean)"), ("lets get dirty", "clean"))
        self.assertEqual(label("LETS GET DIRTY (DIRTY8MIX)"), ("lets get dirty", "intro dirty"))
        self.assertEqual(label("HOT IN HERRE CLEAN"), ("hot in herre", "clean"))
        self.assertEqual(label("Intro"), ("intro", "original"))

    def test_first_artist(self):
        self.assertEqual(versions.first_artist("Chris Brown ft. Lil Wayne"), "chris brown")
        self.assertEqual(versions.first_artist("TRAVIS PORTER..TYGA"), "travis porter")


class GroupTests(unittest.TestCase):
    TRACKS = [
        {"id": 1, "artist": "50 Cent", "title": "Candy Shop (Clean)"},
        {"id": 2, "artist": "50 CENT", "title": "Candy Shop (Instrumental)"},
        {"id": 3, "artist": "50 Cent ft. Olivia", "title": "Candy Shop [Acapella Clean]"},
        {"id": 4, "artist": "Ludacris", "title": "Move Bitch (Dirty)"},
        {"id": 5, "artist": "Ludacris", "title": "Move Bitch (Intro - Dirty)"},
        {"id": 6, "artist": "Solo Artist", "title": "Only One Version"},
    ]

    def test_groups_and_filters(self):
        r = versions.link_versions(self.TRACKS)
        self.assertEqual(r["summary"]["songs_with_versions"], 2)
        self.assertEqual(r["summary"]["songs_dirty_only"], 1)
        candy = next(s for s in r["songs"] if s["song"] == "candy shop")
        self.assertTrue(candy["has_instrumental"] and candy["has_acapella"])
        self.assertEqual(versions.link_versions(self.TRACKS, only="dirty_only")["songs"][0]["song"], "move bitch")
        self.assertEqual(versions.link_versions(self.TRACKS, query="ludacris")["matches"], 1)
        with self.assertRaises(ValueError):
            versions.link_versions(self.TRACKS, only="bogus")


class SeratoSnapshotTests(unittest.TestCase):
    def make_db(self, root, version=202):
        db = Path(root) / "master.sqlite"
        con = sqlite3.connect(db)
        con.execute(f"PRAGMA user_version={version}")
        con.execute("CREATE TABLE asset (id INTEGER, artist TEXT, name TEXT, album TEXT, genre TEXT, key TEXT,"
                    " bpm REAL, length_sec REAL, format TEXT, color INTEGER, dj_play_count INTEGER,"
                    " is_missing INTEGER, type TEXT, time_added INTEGER)")
        con.executemany("INSERT INTO asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (1, "A", "Song (Clean)", "", "", "8A", 90, 200, "mp3", 0xFFFF9999, 3, 0, "audio", 0),
            (2, "B", "Stream", "", "", "", 0, 200, "streaming", 0, 0, 0, "audio", 0),
        ])
        con.commit()
        con.close()
        return db

    def test_snapshot_reads_local_tracks_and_leaves_file_unchanged(self):
        with tempfile.TemporaryDirectory() as t:
            db = self.make_db(t)
            before = db.read_bytes()
            with mock.patch.dict(os.environ, {"APR_SERATO_DB": str(db)}):
                con = serato.snapshot()
                rows = serato.local_tracks(con)
                con.close()
            self.assertEqual([r["title"] for r in rows], ["Song (Clean)"])
            self.assertEqual(rows[0]["color"], 0xFF9999)
            self.assertEqual(db.read_bytes(), before)

    def test_unknown_schema_refused(self):
        with tempfile.TemporaryDirectory() as t:
            db = self.make_db(t, version=150)
            with self.assertRaises(serato.SeratoError):
                serato.snapshot(db)


if __name__ == "__main__":
    unittest.main()
