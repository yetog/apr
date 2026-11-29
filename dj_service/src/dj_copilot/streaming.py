"""Spotify playlists as synced by Serato (spotify.sqlite, read-only snapshot). No Spotify login needed.

Serato stores the time *it synced* a track, not when it was added on Spotify, so "new" means
"not seen by APR before": the seen set lives in ~/.apr-dj/spotify_seen.json.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from . import serato, versions

PLAYLIST_TYPE = 17


def spotify_db() -> Path:
    return Path(os.environ.get("APR_SERATO_SPOTIFY_DB", str(serato.library_path().with_name("spotify.sqlite")))).expanduser()


def seen_path() -> Path:
    return Path(os.environ.get("APR_DJ_SPOTIFY_SEEN", str(Path.home() / ".apr-dj/spotify_seen.json"))).expanduser()


def clean_name(name: str) -> str:
    # Serato appends a private-use character plus an index: "Spring 2026\U00105e8a1"
    return "".join(ch for ch in name.split("\U00105e8a")[0]).strip()


def playlists(con) -> list[dict[str, Any]]:
    rows = con.execute(
        """SELECT c.id, c.name, COUNT(ca.id) AS tracks FROM container c
           LEFT JOIN container_asset ca ON ca.container_id = c.id
           WHERE c.type = ? GROUP BY c.id ORDER BY c.name""", (PLAYLIST_TYPE,)).fetchall()
    return [{"id": r["id"], "name": clean_name(r["name"]), "tracks": r["tracks"]} for r in rows]


def playlist_tracks(con, name: str = "") -> list[dict[str, Any]]:
    """Tracks of playlists whose name contains `name` (all playlists if empty), de-duplicated."""
    rows = con.execute(
        """SELECT a.id, a.portable_id, a.artist, a.name AS title, a.album, a.bpm, a.key, c.name AS playlist
           FROM container_asset ca JOIN container c ON c.id = ca.container_id
           JOIN space_asset sa ON sa.id = ca.space_asset_id JOIN asset a ON a.id = sa.asset_id
           WHERE c.type = ? ORDER BY c.id, ca.list_order""", (PLAYLIST_TYPE,)).fetchall()
    out, seen = [], set()
    needle = name.strip().lower()
    for r in rows:
        pl = clean_name(r["playlist"])
        if needle and needle not in pl.lower():
            continue
        if r["portable_id"] in seen:
            continue
        seen.add(r["portable_id"])
        out.append({**dict(r), "playlist": pl})
    return out


def owned_index(local_tracks: list[dict[str, Any]]) -> set[tuple[str, str]]:
    idx = set()
    for t in local_tracks:
        p = versions.parse_title(t.get("title") or "", t.get("artist") or "")
        idx.add((versions.first_artist(t.get("artist") or ""), p["core"]))
    return idx


def is_owned(track: dict[str, Any], owned: set[tuple[str, str]]) -> bool:
    p = versions.parse_title(track.get("title") or "", track.get("artist") or "")
    return (versions.first_artist(track.get("artist") or ""), p["core"]) in owned


def _disk_check():
    """Files on disk that Serato may not know about, via the DJ's own owned_in_library (DJ Library +
    PioneerDJ folders). Falls back to 'not owned' when the scripts aren't configured."""
    from . import toolkit
    try:
        sd = toolkit.load_script("search_and_download")
    except toolkit.ToolkitError:
        return lambda artist, title: False

    def check(artist: str, title: str) -> bool:
        clean = re.sub(r"\s*\[(?:E|C)\]\s*$", "", title)     # Spotify's explicit/clean markers
        return bool(toolkit._quiet(sd.owned_in_library, artist, clean))
    return check


def load_seen() -> set[str]:
    f = seen_path()
    return set(json.loads(f.read_text())) if f.is_file() else set()


def save_seen(ids: set[str]) -> None:
    f = seen_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(sorted(ids)))


def missing(local_tracks: list[dict[str, Any]], playlist: str = "", only_new: bool = False,
            mark_seen: bool = False) -> dict[str, Any]:
    """Playlist tracks you don't own locally (matched by artist + song, any version)."""
    con = serato.snapshot(spotify_db())
    try:
        tracks = playlist_tracks(con, playlist)
    finally:
        con.close()
    owned = owned_index(local_tracks)
    on_disk = _disk_check()
    seen = load_seen()
    out = []
    for t in tracks:
        if only_new and t["portable_id"] in seen:
            continue
        if not is_owned(t, owned) and not on_disk(t["artist"] or "", t["title"] or ""):
            out.append({"artist": t["artist"], "title": t["title"], "album": t["album"], "playlist": t["playlist"],
                        "bpm": t["bpm"], "key": t["key"], "spotify": t["portable_id"]})
    if mark_seen:
        save_seen(seen | {t["portable_id"] for t in tracks})
    return {"playlist_filter": playlist or "(all)", "tracks_checked": len(tracks), "missing": len(out),
            "only_new": only_new, "tracks": out}
