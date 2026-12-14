"""Playlists as .m3u files the DJ drags into Serato (Serato 4 keeps crates in its database, which APR never writes).

`library_tracks` reads the Serato library (read-only snapshot) with file paths; `build` filters and orders;
`write_m3u` writes an extended M3U into ~/.apr-dj/playlists (APR_DJ_PLAYLISTS), never into Serato's folders
or next to the music.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import keys as keymod, serato
from .matching import COLORS

ORDERS = ("bpm", "energy", "camelot")
COLOR_NAMES = {v: k for k, v in COLORS.items() if v}


class PlaylistError(ValueError):
    pass


def library_tracks(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Local tracks from the Serato snapshot, each with its absolute `path` (None when its drive isn't connected)."""
    out = []
    for t in serato.local_tracks(con):
        info = serato.track_info(con, t["id"]) or {}
        out.append({**t, "path": info.get("path")})
    return out


def _camelot_sort(c: str | None) -> tuple[int, str]:
    if not c:
        return (99, "")
    m = re.match(r"(\d+)([AB])", c)
    return (int(m.group(1)), m.group(2)) if m else (99, c)


def build(tracks: list[dict[str, Any]], *, colors: list[str] | None = None, bpm: tuple[float, float] | None = None,
          genres: list[str] | None = None, keys: list[str] | None = None, order: str = "bpm",
          limit: int | None = None, check_files: bool = True) -> list[dict[str, Any]]:
    """Tracks matching every given filter, ordered. keys: Camelot codes, e.g. ["8A", "9A"].

    colors: names from matching.COLORS (red, green, blue, cyan, pink, ...); bpm: (lo, hi) inclusive;
    genres: case-insensitive substrings of the genre tag; order: bpm | energy (falls back to bpm) | camelot.
    Tracks without a path, flagged missing, or whose file is gone are skipped.
    """
    if order not in ORDERS:
        raise PlaylistError(f"order must be one of {ORDERS}")
    want_colors = None
    if colors:
        unknown = [c for c in colors if c.lower() not in COLOR_NAMES]
        if unknown:
            raise PlaylistError(f"unknown colours {unknown}; use {sorted(COLOR_NAMES)}")
        want_colors = {COLOR_NAMES[c.lower()] for c in colors}
    if bpm and bpm[0] > bpm[1]:
        raise PlaylistError("bpm range is (low, high)")
    want_genres = [g.lower() for g in genres or [] if g.strip()]
    want_keys = {k.upper() for k in keys or []}

    picked = []
    for t in tracks:
        p = t.get("path")
        if not p or t.get("is_missing") or (t.get("format") or "").lower() == "streaming":
            continue
        if want_colors is not None and (t.get("color") or 0) not in want_colors:
            continue
        if bpm and not (t.get("bpm") and bpm[0] <= t["bpm"] <= bpm[1]):
            continue
        if want_genres and not any(g in (t.get("genre") or "").lower() for g in want_genres):
            continue
        cam = keymod.to_camelot(t.get("key"))
        if want_keys and (cam or "").upper() not in want_keys:
            continue
        if check_files and not Path(p).is_file():
            continue
        picked.append({**t, "camelot": cam, "color_name": COLORS.get(t.get("color") or 0, "other")})

    if order == "camelot":
        picked.sort(key=lambda t: (_camelot_sort(t["camelot"]), t.get("bpm") or 0))
    elif order == "energy" and any(t.get("energy") is not None for t in picked):
        picked.sort(key=lambda t: (t.get("energy") is None, t.get("energy") or 0, t.get("bpm") or 0))
    else:
        picked.sort(key=lambda t: (t.get("bpm") is None, t.get("bpm") or 0))
    return picked[:limit] if limit else picked


def playlist_root() -> Path:
    return Path(os.environ.get("APR_DJ_PLAYLISTS", str(Path.home() / ".apr-dj/playlists"))).expanduser()


def _safe_name(name: str) -> str:
    s = re.sub(r"[^\w\-. ()&+]", "_", name, flags=re.UNICODE).strip(" ._")
    s = re.sub(r"\s+", " ", s)[:100]
    if not s:
        raise PlaylistError("playlist name is empty")
    return s


def _forbidden(folder: Path, tracks: list[dict[str, Any]]) -> str | None:
    f = folder.resolve()
    if "_Serato_" in f.parts:
        return "refusing to write inside a _Serato_ folder"
    music_dirs = {Path(t["path"]).resolve().parent for t in tracks if t.get("path")}
    if f in music_dirs:
        return "refusing to write next to the music files"
    return None


def write_m3u(name: str, tracks: list[dict[str, Any]], folder: str | Path | None = None,
              overwrite: bool = False) -> Path:
    """Write an extended M3U (UTF-8, absolute paths) and return its path."""
    if not tracks:
        raise PlaylistError("no tracks to write")
    root = Path(folder).expanduser() if folder else playlist_root()
    why = _forbidden(root, tracks)
    if why:
        raise PlaylistError(why)
    root.mkdir(parents=True, exist_ok=True)
    out = root / f"{_safe_name(name)}.m3u"
    if out.exists() and not overwrite:
        raise PlaylistError(f"{out.name} already exists (pass overwrite=True to replace it)")
    lines = ["#EXTM3U"]
    for t in tracks:
        secs = int(round(t.get("length_sec") or 0)) or -1
        who = " - ".join(x for x in (t.get("artist") or "", t.get("title") or "") if x)
        lines.append(f"#EXTINF:{secs},{who.replace(chr(10), ' ')}")
        lines.append(str(Path(t["path"]).resolve()))
    tmp = out.with_suffix(".m3u.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(out)
    return out
