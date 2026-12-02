"""Read-only access to the Serato DJ 4.x library (master.sqlite, schema 202).

Every read works on an in-memory snapshot taken with SQLite's backup API from a
read-only connection, so Serato's own file is never opened for writing.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_DB = Path.home() / "Library/Application Support/Serato/Library/master.sqlite"


class SeratoError(RuntimeError):
    pass


def library_path() -> Path:
    return Path(os.environ.get("APR_SERATO_DB", str(DEFAULT_DB))).expanduser()


def snapshot(path: Path | None = None) -> sqlite3.Connection:
    src_path = path or library_path()
    if not src_path.is_file():
        raise SeratoError(f"Serato library not found: {src_path}")
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        mem = sqlite3.connect(":memory:")
        src.backup(mem)
    finally:
        src.close()
    mem.row_factory = sqlite3.Row
    version = mem.execute("PRAGMA user_version").fetchone()[0]
    if version != 202:
        mem.close()
        raise SeratoError(f"Unsupported Serato library schema {version} (tested with 202)")
    return mem


def _volume_root(database_uri: str) -> str | None:
    # Same rule as serato-dj-mcp (src/paths.ts): root.sqlite = boot disk, location.sqlite = that drive.
    if database_uri.endswith("/_Serato_/Library/location.sqlite"):
        return database_uri[: -len("/_Serato_/Library/location.sqlite")]
    if database_uri.endswith("/root.sqlite"):
        return "/"
    return None


def track_info(con: sqlite3.Connection, asset_id: int) -> dict[str, Any] | None:
    """One track with its absolute file path (None when its drive isn't connected)."""
    row = con.execute(
        """SELECT a.id, a.artist, a.name AS title, a.bpm, a.key, a.portable_id, c.database_uri
           FROM asset a LEFT JOIN connection c ON c.location_id = a.location_id WHERE a.id = ?""",
        (asset_id,)).fetchone()
    if row is None:
        return None
    info = dict(row)
    root = _volume_root(info.pop("database_uri") or "")
    portable = info.pop("portable_id") or ""
    info["path"] = str(Path(root) / portable) if root and portable and not portable.startswith("streaming://") else None
    return info


def local_tracks(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Local audio files only (streaming entries skipped)."""
    rows = con.execute(
        """SELECT id, artist, name AS title, album, genre, key, bpm, length_sec, format,
                  color & 16777215 AS color, dj_play_count AS plays, is_missing, time_added
           FROM asset WHERE type = 'audio' AND IFNULL(format, '') <> 'streaming'"""
    ).fetchall()
    return [dict(r) for r in rows]
