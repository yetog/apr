"""Toolkit adapters, tested against stand-in scripts (the real ones live outside the repo)."""
import io
import os
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from dj_copilot import toolkit

FIND_DUPLICATES = '''
from pathlib import Path
def scan(roots):
    print("scanning")                       # must not reach MCP stdout
    out = []
    for r in roots:
        for p in sorted(Path(r).iterdir()):
            out.append({"path": p, "drive": Path(r).name, "rel": p.name, "artist": "A", "title": "Song",
                        "length": 200, "bitrate": 320 if p.suffix == ".mp3" else 0,
                        "size": p.stat().st_size, "fmt": p.suffix.lstrip(".")})
    return out
def group_duplicates(files):
    return [("Same song, different file", files)] if len(files) > 1 else []
def quality_rank(f):
    return (f["fmt"] == "flac", f["size"])
def where(g):
    return g[0]["drive"] + " only"
'''

INTAKE_CHECK = '''
from pathlib import Path
LIBRARY_ROOT = Path({lib!r})
DEFAULT_MISSING = Path({missing!r})
MIN_BITRATE = 300
AUDIO_EXTS = {{".mp3", ".flac"}}
def normalize(s): return s.lower().strip()
def get_audio_info(p):
    print("probing", p)
    return {{"bitrate": 128 if "low" in p.name else 320, "title": p.stem, "artist": "Artist", "album": "Album"}}
def build_library_index():
    return {{"owned song": str(LIBRARY_ROOT / "Artist" / "Owned Song.mp3")}}
def fuzzy_match(q, cands, threshold=0.8):
    return (q, 1.0) if q in cands else (None, 0.0)
def load_missing_tracks(p):
    return [{{"norm": "artist wanted song"}}]
def check_folder(*a, **k):
    raise AssertionError("must not be called: it writes intake_report.json")
'''

SEARCH = '''
import types
slskd_api = types.SimpleNamespace(SlskdClient=None)
SLSKD_URL = "http://localhost:5030"
API_KEY = "from-script"
def owned_in_library(artist, title): return False
def build_queries(artist, title, album): return [artist + " " + title, title]
def wildcard(q): return "*" + q[1:]
def run_search(client, q):
    print("searching", q)
    return client.search(q)
def pick_options(results, artist, title):
    return [{"username": r["username"], "file": {"size": 9_000_000, "length": 210}, "score": 0.9,
             "label": "MP3 320", "path": "Music/" + artist + "/" + title + ".mp3"} for r in results]
'''


class FakeClient:
    def __init__(self, answers):
        self.answers, self.queries, self.enqueued = answers, [], []
        self.transfers = mock.Mock(enqueue=lambda *a, **k: self.enqueued.append(a))

    def search(self, q):
        self.queries.append(q)
        return self.answers.pop(0) if self.answers else []


class ToolkitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.tools / "find_duplicates.py").write_text(FIND_DUPLICATES)
        (self.tools / "intake_check.py").write_text(textwrap.dedent(INTAKE_CHECK.format(
            lib=str(self.root / "library"), missing=str(self.root / "missing.txt"))))
        (self.tools / "search_and_download.py").write_text(SEARCH)
        self.env = mock.patch.dict(os.environ, {"APR_DJ_TOOLS_DIR": str(self.tools)})
        self.env.start()
        toolkit.reset_cache()

    def tearDown(self):
        self.env.stop()
        toolkit.reset_cache()
        self.tmp.cleanup()

    def stdout_of(self, fn, *args, **kwargs):
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = fn(*args, **kwargs)
        return result, buf.getvalue()

    def test_missing_tools_dir_is_a_clear_error(self):
        with mock.patch.dict(os.environ, {"APR_DJ_TOOLS_DIR": ""}):
            with self.assertRaises(toolkit.ToolkitError):
                toolkit.scan_duplicates([str(self.root)])

    def test_scan_duplicates_marks_keeper_and_changes_nothing(self):
        music = self.root / "music"
        music.mkdir()
        (music / "song.mp3").write_bytes(b"x" * 10)
        (music / "song.flac").write_bytes(b"y" * 50)
        before = {p.name: p.read_bytes() for p in music.iterdir()}
        result, out = self.stdout_of(toolkit.scan_duplicates, [str(music)])
        self.assertEqual(out, "")
        self.assertEqual(result["duplicate_groups"], 1)
        self.assertEqual(result["extra_copies"], 1)
        keep = [f for f in result["groups"][0]["files"] if f["keep"]]
        self.assertEqual(keep[0]["format"], "flac")
        self.assertEqual({p.name: p.read_bytes() for p in music.iterdir()}, before)

    def test_scan_rejects_missing_folder(self):
        with self.assertRaises(toolkit.ToolkitError):
            toolkit.scan_duplicates([str(self.root / "not-mounted")])

    def test_intake_check_grades_without_writing_report(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        for name in ("Wanted Song.mp3", "Owned Song.mp3", "low quality.mp3", "Random.mp3", "notes.txt"):
            (inbox / name).write_bytes(b"0")
        result, out = self.stdout_of(toolkit.intake_check, str(inbox))
        self.assertEqual(out, "")
        status = {t["file"]: t["status"] for t in result["tracks"]}
        self.assertEqual(status, {"Owned Song.mp3": "duplicate", "Random.mp3": "unexpected",
                                  "Wanted Song.mp3": "approved", "low quality.mp3": "low_quality"})
        owned = next(t for t in result["tracks"] if t["file"] == "Owned Song.mp3")
        self.assertEqual(owned["possible_duplicate"], str(Path("library") / "Artist" / "Owned Song.mp3"))
        self.assertEqual(sorted(p.name for p in inbox.iterdir()),
                         ["Owned Song.mp3", "Random.mp3", "Wanted Song.mp3", "low quality.mp3", "notes.txt"])

    def test_intake_without_wanted_list_approves_good_files(self):
        inbox = self.root / "inbox2"
        inbox.mkdir()
        (inbox / "Random.mp3").write_bytes(b"0")
        result = toolkit.intake_check(str(inbox), use_wanted_list=False)
        self.assertEqual(result["counts"]["approved"], 1)

    def test_soulseek_search_never_enqueues(self):
        client = FakeClient([[{"username": "peer1"}, {"username": "peer2"}]])
        result, out = self.stdout_of(toolkit.soulseek_search, "Artist", "Song", client=client)
        self.assertEqual(out, "")
        self.assertFalse(result["download_queued"])
        self.assertEqual([o["username"] for o in result["options"]], ["peer1", "peer2"])
        self.assertEqual(result["options"][0]["file"], "Artist/Song.mp3")
        self.assertEqual(client.queries, ["Artist Song"])
        self.assertEqual(client.enqueued, [])

    def test_soulseek_search_falls_back_and_respects_budget(self):
        client = FakeClient([[], [], []])
        result = toolkit.soulseek_search("Artist", "Song", max_queries=2, client=client)
        self.assertEqual(client.queries, ["Artist Song", "*rtist Song"])   # wildcard retry after zero peers
        self.assertEqual(result["options"], [])

    def test_slskd_key_prefers_env(self):
        sd = toolkit.load_script("search_and_download")
        with mock.patch.dict(os.environ, {"SLSKD_API_KEY": "env-key"}):
            self.assertEqual(toolkit._slskd_key(sd), ("env-key", "env"))
        with mock.patch.dict(os.environ, {"SLSKD_API_KEY": ""}), \
             mock.patch.object(Path, "home", return_value=self.root):
            key, source = toolkit._slskd_key(sd)
            self.assertEqual(key, "from-script")
            self.assertTrue(source.startswith("script"))

    def test_server_wraps_errors(self):
        from dj_copilot import server
        with mock.patch.dict(os.environ, {"APR_DJ_TOOLS_DIR": ""}):
            toolkit.reset_cache()
            self.assertEqual(server.intake_check("/tmp")["error"], "toolkit_unavailable")


if __name__ == "__main__":
    unittest.main()
