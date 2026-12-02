import json
import os
import plistlib
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import prep, toolkit


class PrepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        db = root / "master.sqlite"
        con = sqlite3.connect(db)
        con.execute("PRAGMA user_version=202")
        con.execute("CREATE TABLE asset (id INTEGER, artist TEXT, name TEXT, album TEXT, genre TEXT, key TEXT, bpm REAL,"
                    " length_sec REAL, format TEXT, color INTEGER, dj_play_count INTEGER, is_missing INTEGER,"
                    " type TEXT, time_added INTEGER, location_id INTEGER, portable_id TEXT)")
        con.execute("CREATE TABLE connection (location_id INTEGER, database_uri TEXT)")
        now = int(time.time())
        con.executemany("INSERT INTO asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (1, "A", "Song (Dirty)", "", "", "8A", 90, 200, "mp3", 0xFF9999, 3, 0, "audio", now, 2, "nope/a.mp3"),
            (2, "B", "Other", "", "", "", 95, 200, "mp3", 0, 0, 0, "audio", now - 40 * 86400, 2, "nope/b.mp3"),
        ])
        con.commit()
        con.close()
        self.env = mock.patch.dict(os.environ, {"APR_SERATO_DB": str(db), "APR_DJ_REPORTS": str(root / "reports"),
                                                "APR_DJ_INBOX": str(root / "no-inbox"), "APR_DJ_TOOLS_DIR": "",
                                                "APR_DJ_WANTED": str(root / "wanted.json"),
                                                "APR_DJ_SPOTIFY_SEEN": str(root / "seen.json"),
                                                "APR_SERATO_SPOTIFY_DB": str(root / "none.sqlite")})
        self.env.start()
        toolkit.reset_cache()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_report_survives_missing_pieces_and_is_saved(self):
        r = prep.run(analyse_limit=5)
        self.assertEqual(r["library"]["local_tracks"], 2)
        self.assertEqual(r["library"]["added_last_7_days"], 1)
        self.assertEqual(r["library"]["dirty_only_songs"], 0)   # needs 2+ versions to count
        self.assertIn("soulseek", r["errors"])                  # no scripts configured: section reported, not fatal
        self.assertEqual(r["analysed"], [])                     # files don't exist: nothing to analyse
        md = Path(r["report_file"]).read_text()
        self.assertIn("# DJ prep", md)
        self.assertIn("nothing in your library", md)
        self.assertEqual(prep.latest()["library"]["local_tracks"], 2)

    def test_plist_is_valid(self):
        data = plistlib.loads(prep.plist("/x/apr-dj", 5, 30, {"PATH": "/usr/bin"}).encode())
        self.assertEqual(data["ProgramArguments"], ["/x/apr-dj", "prep"])
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 5, "Minute": 30})


if __name__ == "__main__":
    unittest.main()
