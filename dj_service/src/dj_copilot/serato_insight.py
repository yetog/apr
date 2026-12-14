"""What Serato's own analysis already knows about a track, read from the tags it saves in the file. Read only.

Serato analyses every track it imports and stores the results in the MP3's ID3 tags:
- `Serato Overview`  240 columns of waveform across the whole track: an energy curve
- `Serato BeatGrid`  where the beats are (Serato's time, the time hot cues use)
- `Serato Autotags`  BPM and auto-gain (how much Serato turns the track up or down: a loudness hint)

From those this module finds, in seconds of Serato time:
- intro end (where the track first runs at full energy), breakdowns (sustained dips of 8+ bars), drops (the end of a
  breakdown) and outro start, each snapped to the nearest bar of Serato's grid
- an overall level (mean energy of the body of the track), comparable across tracks
- hot cue proposals for 4/4 dance tracks: Start, Mix in, Breakdown, Drop, Breakdown 2, Drop 2, Outro, Last 16

The overview is ~1-2 s per column, so boundaries are found to a column and then snapped to a bar. Vocals don't change
the curve much, so verse/hook boundaries in hip hop are NOT found here (the deep analysis does that).
"""
from __future__ import annotations

import statistics
from collections import Counter
from pathlib import Path
from typing import Any

ROWS = 240
FULL = 0.70        # at or above this share of the track's loud level = full energy
LOW = 0.55         # below this = a dip (between the two keeps the previous state)
MIN_BARS = 8       # a section shorter than this is merged into its neighbours
PHRASE = 8         # bars per phrase
PHRASE_SNAP = 2    # move a change onto the phrase line when it is this many bars or fewer away
DANCE_LAYOUT = ["Start", "Mix in", "Breakdown", "Drop", "Breakdown 2", "Drop 2", "Outro", "Last 16"]


class InsightError(Exception):
    pass


def _tags(path: Path):
    try:
        from serato_tools.track_autotags import TrackAutotags
        from serato_tools.track_beatgrid import TrackBeatgrid
        from serato_tools.track_waveform import TrackWaveform
    except ImportError as exc:  # optional extra
        raise InsightError("serato-tools is not installed: pip install 'dj-copilot[serato]'") from exc
    try:
        wave = TrackWaveform(str(path)).data
    except Exception as exc:  # noqa: BLE001
        raise InsightError(f"can't read Serato's waveform: {exc}") from exc
    if not wave:
        raise InsightError("Serato hasn't analysed this track yet (no overview): load or analyse it in Serato")
    try:
        auto = TrackAutotags(str(path))
        autogain, auto_bpm = auto.autogain, auto.bpm
    except Exception:  # noqa: BLE001
        autogain = auto_bpm = None
    try:
        grid = TrackBeatgrid(str(path))
        grid = grid if grid.entries else None
    except Exception:  # noqa: BLE001
        grid = None
    return wave, autogain, auto_bpm, grid


def _duration(path: Path) -> float:
    from mutagen.mp3 import MP3
    try:
        return float(MP3(str(path)).info.length)
    except Exception as exc:  # noqa: BLE001
        raise InsightError(f"can't read the track length: {exc}") from exc


def energy_curve(wave: list[bytearray]) -> list[float]:
    """One loudness value per overview column (the sum of its 16 bytes), lightly smoothed."""
    raw = [float(sum(r)) for r in wave]
    return [statistics.mean(raw[max(0, i - 1):i + 2]) for i in range(len(raw))]


def _states(e: list[float], ref: float) -> list[bool]:
    """True = full energy, with hysteresis so a curve hovering near the line doesn't flicker."""
    out, full = [], e[0] >= FULL * ref
    for v in e:
        if v >= FULL * ref:
            full = True
        elif v < LOW * ref:
            full = False
        out.append(full)
    return out


def _segments(states: list[bool], min_rows: int) -> list[list]:
    """[[full?, first_row, end_row)] with segments shorter than min_rows merged away (shortest first)."""
    segs: list[list] = []
    for i, s in enumerate(states):
        if segs and segs[-1][0] == s:
            segs[-1][2] = i + 1
        else:
            segs.append([s, i, i + 1])
    while len(segs) > 1:
        k = min(range(len(segs)), key=lambda j: segs[j][2] - segs[j][1])
        if segs[k][2] - segs[k][1] >= min_rows:
            break
        # flip the short one; it joins its neighbours
        segs[k][0] = not segs[k][0]
        merged: list[list] = []
        for s in segs:
            if merged and merged[-1][0] == s[0]:
                merged[-1][2] = s[2]
            else:
                merged.append(list(s))
        segs = merged
    return segs


class _Grid:
    """Serato's beatgrid (or a plain BPM grid from 0 when there is none), with bars found by voting."""

    def __init__(self, grid, bpm: float):
        # with a Serato grid, phrases count from its first beat too: 83% of the user's hand-set house/techno cues
        # sit on a phrase start counted that way. Without a grid the phrase is voted from the energy changes.
        self.grid, self.bpm, self.phase = grid, bpm, 0
        self.phrase_phase: int | None = 0 if grid is not None else None

    def beat_at(self, t: float) -> float:
        if self.grid is not None:
            return self.grid.get_beat_position(t * 1000)
        return t * self.bpm / 60

    def time_of_beat(self, b: float, near: float) -> float:
        t = near
        for _ in range(3):  # beat position is near-linear in time: a couple of steps converge
            t += (b - self.beat_at(t)) * 60 / self.bpm
        return t

    def set_phase_from_cues(self, cue_ms: list[float]) -> None:
        """Bar 1 is where Serato's grid starts (true for 94% of the user's hand-cued house/techno). When the DJ's own
        cues agree on another beat of the bar (3+ cues on the beat, most on the same beat), follow them instead."""
        if self.grid is None:
            return
        on = [round(b) for b in (self.beat_at(ms / 1000) for ms in cue_ms) if abs(b - round(b)) <= 0.1]
        if len(on) >= 3:
            phase, n = Counter(b % 4 for b in on).most_common(1)[0]
            if n >= 0.75 * len(on):
                self.phase = phase

    def vote_phrase(self, times: list[float]) -> None:
        """Same idea one level up: which bar of 8 the energy changes favour. Needs 3+ changes to be trusted."""
        bars = [self.snap_bar(t)[1] for t in times]
        if self.grid is None and len(bars) >= 3:
            phase, n = Counter((b - 1) % PHRASE for b in bars).most_common(1)[0]
            if n >= 2:
                self.phrase_phase = phase

    def snap_bar(self, t: float) -> tuple[float, int]:
        b = self.beat_at(t)
        bar_beat = round((b - self.phase) / 4) * 4 + self.phase
        return max(0.0, self.time_of_beat(bar_beat, t)), int((bar_beat - self.phase) // 4) + 1

    def snap_phrase(self, t: float) -> tuple[float, int]:
        """Snap to the bar, then onto the 8-bar phrase when one is within PHRASE_SNAP bars (the overview's ~1 bar
        resolution puts a change a bar or two off the phrase it really starts)."""
        t_bar, bar = self.snap_bar(t)
        if self.phrase_phase is None:
            return t_bar, bar
        off = (bar - 1 - self.phrase_phase) % PHRASE
        delta = -off if off <= PHRASE // 2 else PHRASE - off
        if delta and abs(delta) <= PHRASE_SNAP and bar + delta >= 1:
            return max(0.0, self.time_of_beat(self.beat_at(t_bar) + 4 * delta, t_bar)), bar + delta
        return t_bar, bar


def insight(path: str | Path, bpm: float | None = None, cue_ms: list[float] | None = None) -> dict[str, Any]:
    """`cue_ms`: the DJ's existing hot cues (Serato ms), used to confirm where bar 1 is; read from the file if None."""
    p = Path(path).expanduser()
    if p.suffix.lower() != ".mp3":
        raise InsightError("MP3 only for now (Serato keeps these tags differently in other formats)")
    if not p.exists():
        raise InsightError(f"file not found: {p}")
    wave, autogain, auto_bpm, grid = _tags(p)
    if cue_ms is None:
        try:
            from . import cue_writer
            cue_ms = [c["ms"] for c in cue_writer.existing(p)["cues"]]
        except Exception:  # noqa: BLE001 - no cues readable just means none to follow
            cue_ms = []
    dur = _duration(p)
    if grid is not None:
        try:
            bpm = [x for x in grid.entries if hasattr(x, "bpm")][-1].bpm or bpm
        except (IndexError, AttributeError):
            pass
    bpm = bpm or auto_bpm
    if not bpm:
        raise InsightError("no BPM from Serato's grid or tags")

    e = energy_curve(wave)
    col_s = dur / len(e)
    ref = sorted(e)[int(0.9 * (len(e) - 1))] or 1.0
    bar_s = 4 * 60 / bpm
    min_rows = max(2, round(MIN_BARS * bar_s / col_s))
    segs = _segments(_states(e, ref), min_rows)
    full_segs = [s for s in segs if s[0]]
    if not full_segs:
        raise InsightError("the energy curve never reaches a steady level")

    g = _Grid(grid, bpm)
    first_full, last_full = full_segs[0], full_segs[-1]
    dips = [s for s in segs if not s[0] and first_full[1] < s[1] and s[2] <= last_full[2]]
    changes = [first_full[1] * col_s] + [t for s in dips for t in (s[1] * col_s, s[2] * col_s)]
    g.set_phase_from_cues(cue_ms or [])
    g.vote_phrase([t for t in changes if t > 0] + ([last_full[2] * col_s] if last_full[2] < len(e) - 1 else []))

    def mark(t: float) -> dict[str, Any]:
        st, bar = g.snap_phrase(t)
        return {"at": round(st, 2), "bar": bar}

    intro_end = mark(first_full[1] * col_s) if first_full[1] > 0 else None
    outro = mark(last_full[2] * col_s) if last_full[2] < len(e) - 1 else None
    breakdowns = [{"start": mark(s[1] * col_s), "drop": mark(s[2] * col_s),
                   "bars": round((s[2] - s[1]) * col_s / bar_s),
                   "depth": round(1 - statistics.mean(e[s[1]:s[2]]) / ref, 2)} for s in dips]

    body = e[first_full[1]:last_full[2]] or e
    out: dict[str, Any] = {
        "file": p.name, "path": str(p), "bpm": round(bpm, 2), "duration": round(dur, 1),
        "serato_grid": grid is not None, "autogain_db": autogain,
        "level": round(statistics.mean(body)),           # comparable across tracks; higher = denser/louder
        "dynamics": round(1 - statistics.mean(body) / ref, 2),  # 0 = flat wall of sound, higher = more ups and downs
        "intro_end": intro_end, "breakdowns": breakdowns, "outro_start": outro,
        "curve": sparkline(e),
    }
    out["shape"] = _shape(out)
    out["cue_proposals"] = dance_cues(out, g)
    if grid is None:
        out["note"] = "no Serato beatgrid: bars counted from the start of the file, so cues may be off the beat"
    return out


def _shape(x: dict[str, Any]) -> str:
    n = len(x["breakdowns"])
    big = [b for b in x["breakdowns"] if b["depth"] >= 0.4]
    if n == 0:
        return "steady (no breakdown)"
    return f"{n} breakdown{'s' if n > 1 else ''}" + (f", {len(big)} big" if big else "")


def dance_cues(x: dict[str, Any], g: _Grid) -> list[dict[str, Any]]:
    """Cue proposals in the propose_hot_cues shape ({pad, name, time, bar, reason}), time in SERATO seconds."""
    out: list[dict[str, Any]] = []
    bar = 4 * 60 / x["bpm"]

    def add(pad: int, m: dict[str, Any] | None, why: str):
        if m and all(abs(m["at"] - o["time"]) >= 4 * bar for o in out):  # 4+ bars from every other cue
            out.append({"pad": pad, "name": DANCE_LAYOUT[pad - 1], "time": m["at"], "bar": m["bar"], "reason": why})

    b0 = g.beat_at(0.0)  # first bar line at or after the start of the file
    first = g.phase + 4 * max(0, -(-(b0 - g.phase - 0.05) // 4))
    add(1, {"at": round(g.time_of_beat(first, 0.0), 2), "bar": int((first - g.phase) // 4) + 1},
        "first bar on Serato's grid")
    add(2, x["intro_end"], "where the track first runs at full energy")
    for i, b in enumerate(x["breakdowns"][:2]):
        add(3 + 2 * i, b["start"], f"energy drops for {b['bars']} bars")
        add(4 + 2 * i, b["drop"], "energy comes back in")
    add(7, x["outro_start"], "full energy ends")
    last16 = x["duration"] - 16 * 4 * 60 / x["bpm"]
    if last16 > 0:
        t, b = g.snap_phrase(last16)
        add(8, {"at": round(t, 2), "bar": b}, "16 bars before the end")
    return sorted(out, key=lambda c: c["pad"])


def sparkline(e: list[float], width: int = 60) -> str:
    blocks = " ▁▂▃▄▅▆▇█"
    step = len(e) / width
    vals = [statistics.mean(e[int(i * step):max(int((i + 1) * step), int(i * step) + 1)]) for i in range(width)]
    hi = max(vals) or 1
    return "".join(blocks[min(8, int(v / hi * 8))] for v in vals)


# ── Library scan ─────────────────────────────────────────────────────────────

def cache_file() -> Path:
    import os
    return Path(os.environ.get("APR_DJ_INSIGHT", str(Path.home() / ".apr-dj/serato-insight.json"))).expanduser()


KEEP = ("bpm", "duration", "level", "dynamics", "autogain_db", "shape", "intro_end", "breakdowns", "outro_start",
        "serato_grid", "curve")


def scan(tracks: list[dict[str, Any]], time_budget_s: float = 240) -> dict[str, Any]:
    """Read Serato's analysis for each track ({id, path, ...}); results cached in ~/.apr-dj/serato-insight.json by
    path, size and mtime, so a re-run only reads new or changed files. Stops after `time_budget_s` (run it again to
    carry on). Adds `level_pct`: where each track's level sits in the whole scanned library (0-100)."""
    import json
    import time
    f = cache_file()
    cache: dict[str, Any] = json.loads(f.read_text()) if f.exists() else {}
    start, read, failed, done = time.time(), 0, Counter(), 0
    for t in tracks:
        p = t.get("path")
        if not p or not p.lower().endswith(".mp3"):
            continue
        try:
            st = Path(p).stat()
        except OSError:  # drive not connected / file moved
            done += 1
            continue
        sig = [st.st_size, int(st.st_mtime)]
        if cache.get(p, {}).get("sig") == sig:
            done += 1
            continue
        if time.time() - start > time_budget_s:
            break
        try:
            x = insight(p, t.get("bpm"))
            cache[p] = {"sig": sig, "id": t.get("id"), **{k: x[k] for k in KEEP}}
        except InsightError as exc:
            cache[p] = {"sig": sig, "id": t.get("id"), "error": str(exc)[:120]}
            failed[str(exc)[:60]] += 1
        except Exception as exc:  # noqa: BLE001 - one odd file must not stop the scan
            cache[p] = {"sig": sig, "id": t.get("id"), "error": f"{type(exc).__name__}: {exc}"[:120]}
            failed[type(exc).__name__] += 1
        read += 1
        done += 1
    levels = sorted(v["level"] for v in cache.values() if "level" in v)
    if levels:
        import bisect
        for v in cache.values():
            if "level" in v:
                v["level_pct"] = round(100 * bisect.bisect_left(levels, v["level"]) / len(levels))
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache))
    tmp.replace(f)
    todo = sum(1 for t in tracks if (t.get("path") or "").lower().endswith(".mp3")) - done
    return {"read_now": read, "in_cache": sum(1 for v in cache.values() if "level" in v),
            "failed": dict(failed.most_common(5)), "remaining": max(0, todo), "file": str(f),
            "note": "run again to carry on" if todo > 0 else "library done"}


def load() -> dict[str, Any]:
    import json
    f = cache_file()
    return json.loads(f.read_text()) if f.exists() else {}
