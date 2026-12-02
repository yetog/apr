import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dj_copilot import loop, streaming, toolkit


def option(user, n=0):
    return {"username": user, "file": f"A/song{n}.flac", "quality": "FLAC", "size_mb": 30.0, "length_s": 200,
            "score": 1.1 - n / 10, "remote_path": f"Music\\A\\song{n}.flac", "size_bytes": 30_000_000}


class FakeSlskd:
    def __init__(self):
        self.enqueued, self.states, self.offline = [], {}, set()
        outer = self

        class Transfers:
            def enqueue(self, user, files):
                if user in outer.offline:
                    raise RuntimeError('500 Server Error: "The wait timed out after 5000 milliseconds"')
                outer.enqueued.append((user, files[0]["filename"]))

            def get_all_downloads(self):
                return [{"username": u, "directories": [{"files": [{"filename": f, "state": s}]}]}
                        for (u, f), s in outer.states.items()]
        self.transfers = Transfers()


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"APR_DJ_WANTED": str(self.root / "wanted.json"),
                                                "APR_DJ_LIBRARY_DEST": str(self.root / "DJ Library"),
                                                "APR_DJ_INGEST_LOG": str(self.root / "ingest_log.txt")})
        self.env.start()
        self.slskd = FakeSlskd()
        # download goes through toolkit.soulseek_download -> _client(client): give it our fake
        self.p_client = mock.patch.object(toolkit, "_client", lambda client=None: (self.slskd, mock.Mock(
            LOSSLESS_EXTS={".flac"}, LOSSY_EXTS={".mp3"})))
        self.p_client.start()

    def tearDown(self):
        self.p_client.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_add_is_idempotent(self):
        self.assertEqual(loop.add([{"artist": "A", "title": "Song"}], "test")["added"], 1)
        self.assertEqual(loop.add([{"artist": "A", "title": "Song"}], "test")["already_listed"], 1)
        self.assertEqual(loop.view()["counts"]["wanted"], 1)

    def test_search_queue_refresh_retry(self):
        loop.add([{"artist": "A", "title": "Song"}, {"artist": "B", "title": "Owned"}, {"artist": "C", "title": "Gone"}], "t")
        results = {"Song": {"already_in_library": False, "options": [option("p1", 0), option("p2", 1)]},
                   "Owned": {"already_in_library": True, "options": []},
                   "Gone": {"already_in_library": False, "options": []}}
        with mock.patch.object(toolkit, "soulseek_search", lambda a, t, al, max_queries, client: results[t]):
            r = loop.search(limit=10)
        self.assertEqual({s["key"]: s["status"] for s in r["searched"]},
                         {"A — Song": "found", "B — Owned": "owned", "C — Gone": "not_found"})
        self.assertEqual(self.slskd.enqueued, [])                       # searching never downloads

        q = loop.queue(["A — Song", "B — Owned"])
        self.assertEqual([x["queued"] for x in q["results"]], [True, False])
        self.assertEqual(self.slskd.enqueued, [("p1", "Music\\A\\song0.flac")])

        self.slskd.states[("p1", "Music\\A\\song0.flac")] = "Completed, Errored"
        r = loop.refresh(retry=False)
        self.assertEqual(r["changes"][0]["now"], "failed")
        self.assertEqual(len(self.slskd.enqueued), 1)                  # no retry unless asked
        r = loop.refresh(retry=True)
        self.assertEqual(r["changes"][0]["now"], "re-queued")
        self.assertEqual(self.slskd.enqueued[-1], ("p2", "Music\\A\\song1.flac"))
        self.slskd.states[("p2", "Music\\A\\song1.flac")] = "Completed, Succeeded"
        self.assertEqual(loop.refresh()["changes"][0]["now"], "downloaded")

    def test_offline_slskd_refuses_early_with_reason(self):
        self.slskd.server = mock.Mock(state=lambda: {"isLoggedIn": False, "state": "Disconnecting"})
        loop.add([{"artist": "A", "title": "Song"}], "t")
        state = loop.load()
        state["items"]["A — Song"].update(status="found", options=[option("p1")], chosen=0)
        loop.save(state)
        with self.assertRaises(toolkit.SlskdOffline) as ctx:
            loop.queue(["A — Song"])
        self.assertIn("logged in elsewhere", str(ctx.exception))
        self.assertEqual(self.slskd.enqueued, [])
        self.assertEqual(loop.view()["counts"]["found"], 1)

    def test_search_stops_cleanly_when_refused(self):
        loop.add([{"artist": "A", "title": "One"}, {"artist": "B", "title": "Two"}], "t")

        def refuse(*a, **k):
            raise RuntimeError("409 Client Error: Conflict for url: http://localhost:5030/api/v0/searches")
        with mock.patch.object(toolkit, "soulseek_search", refuse):
            r = loop.search(limit=5)
        self.assertIn("409", r["stopped"])
        self.assertEqual(r["searched"], [])
        self.assertEqual(loop.view()["counts"]["wanted"], 2)          # nothing lost, retried later

    def test_queue_skips_offline_peer(self):
        loop.add([{"artist": "A", "title": "Song"}], "t")
        results = {"already_in_library": False, "options": [option("gone", 0), option("p2", 1)]}
        with mock.patch.object(toolkit, "soulseek_search", lambda *a, **k: results):
            loop.search()
        self.slskd.offline.add("gone")
        r = loop.queue(["A — Song"])["results"][0]
        self.assertTrue(r["queued"])
        self.assertEqual(r["from"], "p2")
        self.assertEqual(r["skipped_unreachable"][0]["username"], "gone")
        self.slskd.offline.add("p2")
        loop.add([{"artist": "B", "title": "Other"}], "t")
        with mock.patch.object(toolkit, "soulseek_search", lambda *a, **k: results):
            loop.search()
        self.assertFalse(loop.queue(["B — Other"])["results"][0]["queued"])
        self.assertEqual(loop.view()["counts"]["found"], 1)        # still found, can be retried later

    def test_ingest_dry_run_then_copy(self):
        inbox = self.root / "downloads" / "Album Dir"
        inbox.mkdir(parents=True)
        (inbox / "01 Song.flac").write_bytes(b"audio")
        (inbox / "02 Owned.flac").write_bytes(b"audio")
        loop.add([{"artist": "A", "title": "Song"}], "t")
        report = {"counts": {}, "tracks": [
            {"file": "Album Dir/01 Song.flac", "status": "unexpected", "artist": "A", "title": "Song", "album": "LP",
             "possible_duplicate": ""},
            {"file": "Album Dir/02 Owned.flac", "status": "duplicate", "artist": "A", "title": "Owned", "album": "LP",
             "possible_duplicate": "DJ Library/A/Owned.mp3"}]}
        with mock.patch.object(toolkit, "intake_check", lambda folder: report):
            plan = loop.ingest(str(self.root / "downloads"))
            self.assertTrue(plan["dry_run"])
            self.assertEqual([p["to"] for p in plan["ingest"]], [str(Path("DJ Library/A/LP/01 Song.flac"))])
            self.assertFalse((self.root / "DJ Library").exists())        # dry run wrote nothing
            loop.ingest(str(self.root / "downloads"), dry_run=False)
        self.assertEqual((self.root / "DJ Library/A/LP/01 Song.flac").read_bytes(), b"audio")
        self.assertTrue((inbox / "01 Song.flac").exists())               # original kept
        self.assertFalse((self.root / "DJ Library/A/LP/02 Owned.flac").exists())
        self.assertEqual(loop.view()["counts"]["ingested"], 1)
        self.assertIn("ADDED", (self.root / "ingest_log.txt").read_text())
        # running again never makes "_1" copies of what is already there
        report["tracks"][0]["status"] = "approved"
        with mock.patch.object(toolkit, "intake_check", lambda folder: report):
            again = loop.ingest(str(self.root / "downloads"), dry_run=False)
        self.assertEqual(again["ingest"], [])
        self.assertEqual(again["skipped"][0]["why"], "already ingested")
        self.assertFalse((self.root / "DJ Library/A/LP/01 Song_1.flac").exists())

    def test_ingest_matches_queued_file_despite_artist_tags(self):
        inbox = self.root / "downloads" / "Crate Gang"
        inbox.mkdir(parents=True)
        (inbox / "Unk - Walk It Out (Wingman) (Clean - 80bpm).mp3").write_bytes(b"audio")
        loop.add([{"artist": "DJ Unk", "title": "Walk It Out (Clean)"}], "t")
        state = loop.load()
        opt = option("p1")
        opt["remote_path"] = "Music\\Crate Gang\\Unk - Walk It Out (Wingman) (Clean - 80bpm).mp3"
        state["items"]["DJ Unk — Walk It Out (Clean)"].update(status="downloaded", options=[opt], chosen=0)
        loop.save(state)
        report = {"counts": {}, "tracks": [{"file": "Crate Gang/Unk - Walk It Out (Wingman) (Clean - 80bpm).mp3",
                                            "status": "unexpected", "artist": "Unk",
                                            "title": "Walk It Out (Wingman) (Clean - 80bpm)", "album": "Crate Gang",
                                            "possible_duplicate": ""}]}
        with mock.patch.object(toolkit, "intake_check", lambda folder: report):
            plan = loop.ingest(str(self.root / "downloads"))
        self.assertEqual(plan["ingest"][0]["apr_key"], "DJ Unk — Walk It Out (Clean)")


class SpotifyTests(unittest.TestCase):
    def test_missing_and_seen(self):
        with tempfile.TemporaryDirectory() as t:
            db = Path(t) / "spotify.sqlite"
            con = sqlite3.connect(db)
            con.execute("PRAGMA user_version=202")
            con.executescript("""
                CREATE TABLE container (id INTEGER, name TEXT, type INTEGER);
                CREATE TABLE container_asset (id INTEGER, container_id INTEGER, space_asset_id INTEGER, list_order INTEGER);
                CREATE TABLE space_asset (id INTEGER, asset_id INTEGER, space_id INTEGER);
                CREATE TABLE asset (id INTEGER, portable_id TEXT, artist TEXT, name TEXT, album TEXT, bpm REAL, key TEXT);
            """)
            con.execute("INSERT INTO container VALUES (1, ?, 17)", ("Spring 2026\U00105e8a1",))
            con.executemany("INSERT INTO asset VALUES (?,?,?,?,?,?,?)", [
                (1, "streaming://spotify/1", "50 Cent", "Candy Shop", "", 98, "F#m"),
                (2, "streaming://spotify/2", "Leven Kali", "LET IT RAIN", "", 116, "8A")])
            con.executemany("INSERT INTO space_asset VALUES (?,?,1)", [(1, 1), (2, 2)])
            con.executemany("INSERT INTO container_asset VALUES (?,1,?,?)", [(1, 1, 0), (2, 2, 1)])
            con.commit()
            con.close()
            local = [{"artist": "50 CENT", "title": "Candy Shop (Clean)"}]
            with mock.patch.dict(os.environ, {"APR_SERATO_SPOTIFY_DB": str(db),
                                              "APR_DJ_SPOTIFY_SEEN": str(Path(t) / "seen.json")}):
                r = streaming.missing(local, "spring")
                self.assertEqual([x["title"] for x in r["tracks"]], ["LET IT RAIN"])   # Candy Shop owned (clean)
                self.assertEqual(r["tracks"][0]["playlist"], "Spring 2026")
                streaming.missing(local, mark_seen=True)
                self.assertEqual(streaming.missing(local, only_new=True)["missing"], 0)

                # Serato syncs a whole new playlist overnight: noted as a baseline, nothing counted as new
                con = sqlite3.connect(db)
                con.execute("INSERT INTO container VALUES (2, ?, 17)", ("Club Mix\U00105e8a2",))
                con.execute("INSERT INTO asset VALUES (3,'streaming://spotify/3','Disclosure','Omen','',124,'5A')")
                con.execute("INSERT INTO space_asset VALUES (3,3,1)")
                con.execute("INSERT INTO container_asset VALUES (3,2,3,0)")
                # ...and one track is added to a playlist we already know
                con.execute("INSERT INTO asset VALUES (4,'streaming://spotify/4','Leven Kali','Do U Wrong','',100,'8A')")
                con.execute("INSERT INTO space_asset VALUES (4,4,1)")
                con.execute("INSERT INTO container_asset VALUES (4,1,4,2)")
                con.commit()
                con.close()
                r = streaming.missing(local, only_new=True, mark_seen=True)
                self.assertEqual([x["title"] for x in r["tracks"]], ["Do U Wrong"])
                self.assertEqual(r["new_playlists_baselined"], ["Club Mix"])
                self.assertEqual(streaming.missing(local, only_new=True)["missing"], 0)

    def test_old_seen_format_is_migrated_without_a_flood(self):
        with tempfile.TemporaryDirectory() as t:
            seen = Path(t) / "seen.json"
            seen.write_text('["streaming://spotify/1"]')            # old format: ids only
            with mock.patch.dict(os.environ, {"APR_DJ_SPOTIFY_SEEN": str(seen)}):
                state = streaming.load_seen_state()
                self.assertIsNone(state["playlists"])
                streaming.save_seen(state["tracks"], {"Spring 2026"})
                self.assertEqual(streaming.load_seen_state()["playlists"], {"Spring 2026"})


if __name__ == "__main__":
    unittest.main()
