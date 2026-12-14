"""Rough-render a mashup preview: a vocal phrase from one track over a beat phrase from another.

Bar-accurate: both phrases are cut on analysed downbeats, the vocal is stretched to exactly the beat's
length with rubberband (R3 engine, formants kept when pitch-shifting), then mixed with ffmpeg.
Only new files are written, under ~/.apr-dj/renders. Source tracks are only read.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import analysis, keys


class MashupError(RuntimeError):
    pass


def renders_dir() -> Path:
    return Path(os.environ.get("APR_DJ_RENDERS", str(Path.home() / ".apr-dj/renders"))).expanduser()


def _tool(name: str) -> str:
    for c in (shutil.which(name), f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
        if c and Path(c).exists():
            return c
    raise MashupError(f"{name} not found")


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise MashupError(f"{Path(cmd[0]).name} failed: {(proc.stderr or '').strip().splitlines()[-1:]}")


def default_vocal_bar(summary: dict[str, Any]) -> int:
    hooks = [s for s in summary["sections"] if s["label"] == "chorus"]
    if hooks:
        return hooks[0]["start_bar"]
    return summary.get("vocal_in_bar") or 1


def default_beat_bar(summary: dict[str, Any]) -> int:
    body = [s for s in summary["sections"] if s["label"] not in ("intro", "start")]
    return body[0]["start_bar"] if body else 1


def _window(downbeats: list[float], bar: int, bars: int, track_end: float) -> tuple[float, float, int]:
    if not 1 <= bar <= len(downbeats):
        raise MashupError(f"Bar {bar} is outside the track (1-{len(downbeats)})")
    end_index = bar - 1 + bars
    end = downbeats[end_index] if end_index < len(downbeats) else track_end
    return downbeats[bar - 1], end, min(bars, len(downbeats) - bar + 1)


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:40] or "track"


def render(vocal: dict[str, Any], beat: dict[str, Any], vocal_is_acapella: bool, beat_is_instrumental: bool,
           vocal_bar: int | None = None, beat_bar: int | None = None, bars: int = 16,
           pitch_semitones: int | None = None, vocal_key: str | None = None, beat_key: str | None = None,
           vocal_gain_db: float = 0.0) -> dict[str, Any]:
    """vocal / beat = analysis.analyze_file results (with _raw); stems must exist unless the file
    itself is an acapella / instrumental."""
    ffmpeg, rubberband = _tool("ffmpeg"), _tool("rubberband")
    vsum, bsum = vocal, beat
    vraw, braw = vocal["_raw"], beat["_raw"]
    vocal_bar = vocal_bar or default_vocal_bar(vsum)
    beat_bar = beat_bar or default_beat_bar(bsum)
    bars = max(1, min(int(bars), 64))

    v_end_track = vraw.get("source", {}).get("duration") or (vraw["downbeats"][-1] + vsum["bar_seconds"])
    b_end_track = braw.get("source", {}).get("duration") or (braw["downbeats"][-1] + bsum["bar_seconds"])
    v0, v1, vbars = _window(vraw["downbeats"], vocal_bar, bars, v_end_track)
    b0, b1, bbars = _window(braw["downbeats"], beat_bar, bars, b_end_track)
    if vbars != bbars:
        bars = min(vbars, bbars)
        v0, v1, _ = _window(vraw["downbeats"], vocal_bar, bars, v_end_track)
        b0, b1, _ = _window(braw["downbeats"], beat_bar, bars, b_end_track)

    warnings = []
    if pitch_semitones is None:
        v_c, b_c = keys.to_camelot(vocal_key), keys.to_camelot(beat_key)
        pitch_semitones, rel = keys.best_shift(v_c, b_c, max_semitones=2)
        if v_c and b_c and rel is None:
            warnings.append(f"Keys {vocal_key} and {beat_key} don't mix within 2 semitones; vocal left in its key")
        elif not (v_c and b_c):
            warnings.append("Missing key for one track; no pitch shift applied")
    stretch_pct = round(((b1 - b0) / (v1 - v0) - 1) * 100, 1)
    if abs(stretch_pct) > 8:
        warnings.append(f"Vocal stretched {stretch_pct}%: expect audible artefacts")

    def stems_of(result: dict[str, Any], names: tuple[str, ...]) -> list[str]:
        found = [s for s in result["stems"] if Path(s).stem in names]
        if len(found) != len(names):
            raise MashupError(f"Stems missing for {result['file']}: run analyze_structure with keep_stems=true")
        return found

    vocal_inputs = [vocal["path"]] if vocal_is_acapella else stems_of(vocal, ("vocals",))
    beat_inputs = [beat["path"]] if beat_is_instrumental else stems_of(beat, ("drums", "bass", "other"))

    out_dir = renders_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{_slug(Path(vocal['file']).stem)}__over__{_slug(Path(beat['file']).stem)}__{time.strftime('%Y%m%d-%H%M%S')}"
    out = out_dir / f"{name}.wav"
    fade = min(bsum["bar_seconds"] or 1.0, 2.0)
    with tempfile.TemporaryDirectory(prefix="apr-mashup-") as tmp:
        tmp = Path(tmp)
        vcut, vfit, bcut = tmp / "v.wav", tmp / "v_fit.wav", tmp / "b.wav"

        def cut(inputs: list[str], start: float, end: float, dest: Path) -> None:
            args = [ffmpeg, "-v", "error", "-nostdin", "-y"]
            for i in inputs:
                args += ["-ss", f"{start:.4f}", "-to", f"{end:.4f}", "-i", i]
            if len(inputs) > 1:
                args += ["-filter_complex", f"amix=inputs={len(inputs)}:normalize=0"]
            _run(args + ["-ac", "2", "-ar", "44100", str(dest)])

        cut(vocal_inputs, v0, v1, vcut)
        cut(beat_inputs, b0, b1, bcut)
        rb = [rubberband, "-q", "-3", "-D", f"{b1 - b0:.4f}"]
        if pitch_semitones:
            rb += ["-p", str(pitch_semitones), "-F"]
        _run(rb + [str(vcut), str(vfit)])
        _run([ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(bcut), "-i", str(vfit), "-filter_complex",
              f"[1:a]volume={vocal_gain_db}dB[v];[0:a][v]amix=inputs=2:normalize=0:duration=first,"
              f"afade=t=in:d={fade:.2f},afade=t=out:st={max(0.0, b1 - b0 - fade):.2f}:d={fade:.2f},"
              "alimiter=limit=0.9", "-ar", "44100", str(out)])
    return {
        "file": str(out),
        "seconds": round(b1 - b0, 1),
        "bars": bars,
        "vocal": {"from": vocal["file"], "source": "acapella file" if vocal_is_acapella else "vocal stem",
                  "bars": f"{vocal_bar}-{vocal_bar + bars - 1}", "start": round(v0, 2)},
        "beat": {"from": beat["file"], "source": "instrumental file" if beat_is_instrumental else "drums+bass+other stems",
                 "bars": f"{beat_bar}-{beat_bar + bars - 1}", "start": round(b0, 2)},
        "tempo": {"vocal_bpm": vsum["bpm"], "beat_bpm": bsum["bpm"], "vocal_stretch_pct": stretch_pct},
        "pitch_shift_semitones": pitch_semitones,
        "warnings": warnings,
    }
