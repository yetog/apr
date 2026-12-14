"""Write proposed hot cues into a track's `Serato Markers2` tag, where Serato DJ Pro 4 reads them (MP3 only).

Serato 4's database has no cue table: hot cues live in the file's ID3 GEOB frames, so writing a cue means rewriting the
file's tag (never its audio). Parsing and rebuilding the tag uses serato-tools (MIT,
https://github.com/bvandercar-vt/serato-tools); this module adds the safety rules:

- dry run by default: `plan` only says what would happen
- pads the DJ set are never changed, moved or deleted; mode "fill_empty" (default) only fills empty pads, and skips a
  proposal that lands within a beat of an existing cue; mode "untouched_only" skips any track that has a cue at all
- before the first write to a file, its original Serato cue tags are saved to ~/.apr-dj/cue-backups, so `undo`
  restores them byte for byte
- the file keeps its ID3 version (v2.3 stays v2.3)
- the legacy `Serato Markers_` tag is removed when writing (a stale copy hides Markers2 changes from Serato; Markers2
  holds everything it does), and the write is refused when the legacy tag has cues Markers2 lacks

Timing: analysis decodes with ffmpeg, which trims an MP3's LAME/Xing info frame and encoder delay. Serato counts both
as audio, so for files with that header Serato's clock runs 1152 samples + the encoder delay (~51 ms) ahead of ours.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

from mutagen.id3 import GEOB, ID3, ID3NoHeaderError

M2, M1 = "Serato Markers2", "Serato Markers_"
EMPTY_M2 = b"\x01\x01" + base64.b64encode(b"\x01\x01\x00").rstrip(b"=")
# Serato's own default pad colours, as seen on this library's pads
# the colours the user keeps (see the colour legend); values are what Serato's track colour picker stores
TRACK_COLORS = {"red": "ff9999", "green": "99ff99", "blue": "9999ff", "cyan": "99ffff", "pink": "ff99ff", "white": "ffffff"}
PAD_COLORS = {1: "cc0000", 2: "cc8800", 3: "0000cc", 4: "cccc00", 5: "00cc00", 6: "cc00cc", 7: "00cccc", 8: "8800cc"}
MODES = ("fill_empty", "untouched_only")
GRID_WARN_MS = 30


class CueWriteError(Exception):
    pass


def _require_serato_tools():
    try:
        from serato_tools.track_cues_v1 import TrackCuesV1
        from serato_tools.track_cues_v2 import TrackCuesV2
    except ImportError as exc:  # optional extra
        raise CueWriteError('Writing cues needs serato-tools: pip install -e ".[serato]"') from exc
    return TrackCuesV1, TrackCuesV2


def backup_root() -> Path:
    return Path(os.environ.get("APR_DJ_CUE_BACKUPS", str(Path.home() / ".apr-dj/cue-backups"))).expanduser()


def _backup_file(path: Path) -> Path:
    return backup_root() / (hashlib.sha1(str(path).encode()).hexdigest()[:24] + ".json")


# ── Reading ──────────────────────────────────────────────────────────────────

def _check_file(path: str | Path) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise CueWriteError(f"File not found (drive not mounted?): {p}")
    if p.suffix.lower() != ".mp3":
        raise CueWriteError(f"Only MP3 is supported for now, not {p.suffix or 'this file'}")
    return p.resolve()


def _tags(p: Path) -> ID3:
    try:
        return ID3(p)
    except ID3NoHeaderError:
        return ID3()


def _geob(tags: ID3, desc: str) -> bytes | None:
    f = tags.get(f"GEOB:{desc}")
    return bytes(f.data) if f is not None else None


def existing(path: str | Path) -> dict[str, Any]:
    """The hot cues a file already has (pads 1-8), from Markers2 and the legacy Markers_ tag."""
    TrackCuesV1, TrackCuesV2 = _require_serato_tools()
    p = _check_file(path)
    tags = _tags(p)
    raw2, raw1 = _geob(tags, M2), _geob(tags, M1)
    v2, color = [], None
    if raw2:
        color = (TrackCuesV2(raw2).get_track_color() or b"").hex() or None
        for c in TrackCuesV2(raw2)._from_entries().cues:  # noqa: SLF001 (serato-tools' grouped view)
            v2.append({"pad": c.index + 1, "ms": c.position, "name": c.name, "color": c.color.hex()})
    v1, legacy_error = [], None
    if raw1:
        try:
            slots = [e for e in TrackCuesV1(raw1).entries if isinstance(e, TrackCuesV1.Entry)]
        except ValueError as exc:  # can't tell which pads it holds, so plan() blocks writing
            slots, legacy_error = [], str(exc)
        for i, e in enumerate(slots[:5]):  # the first 5 slots are hot cues 1-5
            if e.type == TrackCuesV1.EntryType.CUE and e.start_position is not None:
                v1.append({"pad": i + 1, "ms": e.start_position})
    return {"legacy_error": legacy_error, "path": str(p), "id3_version": f"2.{tags.version[1]}" if tags.version else None,
            "has_markers2": raw2 is not None, "has_legacy": raw1 is not None, "cues": v2, "legacy_cues": v1,
            "track_color": color}


def decoder_offset_ms(path: str | Path) -> float:
    """Milliseconds to add to an ffmpeg-decoded time to get Serato's position (see module docstring)."""
    ffprobe = shutil.which("ffprobe") or next((c for c in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe")
                                               if Path(c).exists()), None)
    if not ffprobe:
        raise CueWriteError("ffprobe not found (comes with ffmpeg)")
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=start_time,sample_rate", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=60)
    stream = (json.loads(out.stdout or "{}").get("streams") or [{}])[0]
    start = float(stream.get("start_time") or 0)
    if start <= 0:  # no LAME/Xing gapless header: both decoders start at the first frame
        return 0.0
    rate = float(stream.get("sample_rate") or 44100)
    return round((1152 / rate + start) * 1000, 1)


def grid_check(path: Path, beats: list[float], offset_ms: float) -> dict[str, Any] | None:
    """How far Serato's beatgrid sits from the beats analysis heard (after the decoder offset)."""
    try:
        from serato_tools.track_beatgrid import TrackBeatgrid
        g = TrackBeatgrid(str(path))
        if not g.entries:
            return {"status": "no_grid"}
        bpm = [e for e in g.entries if hasattr(e, "bpm")][-1].bpm
        offs = []
        for b in beats[8:-8]:
            pos = g.get_beat_position(b * 1000 + offset_ms)
            offs.append((pos - round(pos)) * 60000 / bpm)
        if len(offs) < 8:
            return None
        med, spread = statistics.median(offs), statistics.pstdev(offs)
        ok = abs(med) <= GRID_WARN_MS and spread <= GRID_WARN_MS
        return {"status": "ok" if ok else "check_grid", "serato_bpm": round(bpm, 2), "dynamic": g.is_dynamic,
                "median_offset_ms": round(med, 1), "spread_ms": round(spread, 1)}
    except Exception:  # noqa: BLE001 - a grid we can't read just means no warning
        return None


# ── Planning ─────────────────────────────────────────────────────────────────

def plan(path: str | Path, proposals: list[dict[str, Any]], bpm: float, beats: list[float] | None = None,
         mode: str = "fill_empty", duration: float | None = None) -> dict[str, Any]:
    """What writing `proposals` (from cues.propose) would do. Writes nothing."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    cur = existing(path)
    p = Path(cur["path"])
    offset = decoder_offset_ms(p)
    beat_ms = 60000 / bpm if bpm else 500
    mine = {c["pad"]: c for c in cur["cues"]}
    for c in cur["legacy_cues"]:
        mine.setdefault(c["pad"], {**c, "name": "", "legacy_only": True})
    pads = []
    for prop in proposals:
        pad = prop["pad"]
        row = {"pad": pad, "name": prop["name"], "bar": prop.get("bar")}
        ms = None if prop.get("time") is None else int(round(prop["time"] * 1000 + offset))
        near = None if ms is None else next((c for c in sorted(mine.values(), key=lambda c: c["pad"])
                                             if abs(c["ms"] - ms) < beat_ms), None)
        if pad in mine:
            row.update(action="keep", why="your cue", yours_at=round(mine[pad]["ms"] / 1000, 2))
        elif mode == "untouched_only" and mine:
            row.update(action="skip", why="track already has cues (mode untouched_only)")
        elif ms is None:
            row.update(action="skip", why=prop.get("reason", "not found"))
        elif duration and ms >= duration * 1000:
            row.update(action="skip", why="past the end of the track")
        elif near:
            row.update(action="skip", why=f"within a beat of your pad {near['pad']}")
        else:
            row.update(action="write", time=round(ms / 1000, 3), ms=ms, color=PAD_COLORS[pad],
                       section=prop.get("section"), reason=prop.get("reason"))
        pads.append(row)
    legacy_extra = [c for c in cur["legacy_cues"]
                    if not any(c["pad"] == m["pad"] and abs(c["ms"] - m["ms"]) <= 5 for m in cur["cues"])]
    out = {"file": p.name, "path": str(p), "mode": mode, "decoder_offset_ms": offset, "id3_version": cur["id3_version"],
           "pads": pads, "writes": sum(r["action"] == "write" for r in pads)}
    if legacy_extra:
        out["blocked"] = ("the legacy Serato Markers_ tag has cues Markers2 doesn't (pads "
                          f"{[c['pad'] for c in legacy_extra]}); load the track in Serato once, then try again")
    if cur.get("legacy_error"):
        out["blocked"] = f"the legacy Serato Markers_ tag can't be read ({cur['legacy_error']}); load the track in Serato once"
    if cur["id3_version"] == "2.2":
        out["blocked"] = "ID3 v2.2 tag: re-save the file's tags in Serato or a tag editor first"
    if beats:
        g = grid_check(p, beats, offset)
        if g:
            out["serato_grid"] = g
            if g["status"] == "check_grid":
                out["warning"] = (f"Serato's beatgrid sits ~{g['median_offset_ms']:+.0f} ms from the beat (spread "
                                  f"{g['spread_ms']} ms). Cues go on the real beat, so with quantize on they may "
                                  "snap; fix the grid in Serato first.")
    return out


# ── Writing ──────────────────────────────────────────────────────────────────

def serato_running() -> bool:
    try:
        return subprocess.run(["pgrep", "-x", "Serato DJ Pro"], capture_output=True).returncode == 0
    except OSError:
        return False


def _save(tags: ID3, p: Path, major: int) -> None:
    tags.save(p, v2_version=3 if major == 3 else 4, v23_sep="/")


def write(the_plan: dict[str, Any]) -> dict[str, Any]:
    """Apply a plan from `plan()`: add its "write" pads to the file's Markers2 tag."""
    if the_plan.get("blocked"):
        raise CueWriteError(the_plan["blocked"])
    todo = [r for r in the_plan["pads"] if r["action"] == "write"]
    if not todo:
        return {"written": 0, "file": the_plan["file"], "note": "nothing to write"}
    out = apply(the_plan["path"], adds=[{k: r[k] for k in ("pad", "ms", "name", "color")} for r in todo])
    out["pads"] = [{k: r[k] for k in ("pad", "name", "time")} for r in todo]
    return out


def apply(path: str | Path, adds: list[dict[str, Any]] = (), moves: list[dict[str, Any]] = (),
          track_color: str | None = None) -> dict[str, Any]:
    """Change the file's Markers2 cues and/or its track colour.

    adds:  [{pad, ms, name, color}] onto pads that are empty now.
    moves: [{pad, from_ms, to_ms, name?, color?}] for an existing cue, only when the DJ picked that change; refused
           unless the pad still sits at from_ms (so a cue moved by hand since the review is never overwritten).
    track_color: one of TRACK_COLORS' hex values (the colour Serato's track colour picker stores), e.g. "ff99ff".
    """
    _, TrackCuesV2 = _require_serato_tools()
    adds, moves = list(adds), list(moves)
    if track_color is not None:
        track_color = track_color.lower().lstrip("#")
        if track_color not in TRACK_COLORS.values():
            raise CueWriteError(f"{track_color} is not a Serato track colour; use one of {sorted(TRACK_COLORS)}")
    if not adds and not moves and track_color is None:
        return {"written": 0, "note": "nothing to write"}
    p = _check_file(path)
    tags = _tags(p)
    major = tags.version[1] if tags.version else 4
    if major == 2:
        raise CueWriteError("ID3 v2.2 tag: re-save the file's tags in Serato or a tag editor first")
    raw2, raw1 = _geob(tags, M2), _geob(tags, M1)

    # re-check against the file as it is now (it may have changed since the plan or review)
    now = {c.index + 1: c.position for c in TrackCuesV2(raw2 or EMPTY_M2)._from_entries().cues}  # noqa: SLF001
    clash = [a["pad"] for a in adds if a["pad"] in now]
    if clash:
        raise CueWriteError(f"pads {clash} were set since the plan was made; plan again")
    changed = [m["pad"] for m in moves if m["pad"] not in now or abs(now[m["pad"]] - m["from_ms"]) > 2]
    if changed:
        raise CueWriteError(f"pads {changed} changed since the review; review again")
    if len({a["pad"] for a in adds} | {m["pad"] for m in moves}) != len(adds) + len(moves):
        raise CueWriteError("one change per pad")

    backup = _backup_file(p)
    if not backup.exists():  # keep the oldest original, never overwrite it
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(json.dumps({
            "path": str(p), "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "id3_major": major,
            M2: base64.b64encode(raw2).decode() if raw2 is not None else None,
            M1: base64.b64encode(raw1).decode() if raw1 is not None else None}, indent=1))

    tag = TrackCuesV2(raw2 or EMPTY_M2)
    by_pad = {m["pad"]: m for m in moves}

    def change(info):
        for c in info.cues:
            m = by_pad.get(c.index + 1)
            if m:
                c.position = int(m["to_ms"])
                if m.get("name") is not None:
                    c.name = m["name"]
                if m.get("color"):
                    c.color = bytes.fromhex(m["color"])
        for a in adds:
            info.cues.append(TrackCuesV2.CueEntry(b"\x00", a["pad"] - 1, int(a["ms"]), b"\x00",
                                                  bytes.fromhex(a["color"]), b"\x00\x00", a["name"]))
        info.cues.sort(key=lambda c: c.index)
        if track_color is not None:
            col = bytes.fromhex(track_color)
            info = dataclasses.replace(info, color=dataclasses.replace(info.color, color=col) if info.color
                                       else TrackCuesV2.ColorEntry(b"\x00", col))
        return info
    tag.modify_entries(change)
    new_raw = tag._raw_data  # noqa: SLF001 - serato-tools keeps the serialized tag here
    TrackCuesV2(new_raw)  # parse it back before it goes anywhere near the file

    tags.delall(f"GEOB:{M2}")
    tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=M2, data=new_raw))
    tags.delall(f"GEOB:{M1}")
    _save(tags, p, major)
    out = {"written": len(adds) + len(moves), "added": len(adds), "moved": len(moves), "file": p.name,
           "backup": str(backup), "undo": "undo_hot_cues restores the original tags"}
    if track_color is not None:
        out["track_color"] = next(k for k, v in TRACK_COLORS.items() if v == track_color)
    if serato_running():
        out["note"] = "Serato is open: re-load the track on a deck (or restart Serato) to see the change"
    return out


def undo(path: str | Path) -> dict[str, Any]:
    """Put back the Serato cue tags a file had before APR first wrote to it."""
    p = _check_file(path)
    backup = _backup_file(p)
    if not backup.exists():
        raise CueWriteError(f"No cue backup for {p.name}: APR never wrote cues to it")
    saved = json.loads(backup.read_text())
    tags = _tags(p)
    for desc in (M2, M1):
        tags.delall(f"GEOB:{desc}")
        if saved.get(desc) is not None:
            tags.add(GEOB(encoding=0, mime="application/octet-stream", desc=desc,
                          data=base64.b64decode(saved[desc])))
    _save(tags, p, saved.get("id3_major", 4))
    backup.rename(backup.with_suffix(f".restored-{int(time.time())}.json"))
    return {"restored": p.name, "from": saved["saved_at"]}
