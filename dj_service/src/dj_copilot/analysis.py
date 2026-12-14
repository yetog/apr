"""Track structure analysis: BPM, beats, bars, labelled sections and DJ phrases.

The heavy model runs in a separate native environment (``APR_DJ_ANALYSIS_PYTHON``, default
``~/.apr-dj/analysis/bin/python``) via ``analysis_worker.py``. The source file is only read: ffmpeg
decodes it to a temporary WAV. Results are cached by path + size + modification time.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".aif", ".aiff", ".ogg"}
WORKER = Path(__file__).with_name("analysis_worker.py")
WORKER_VERSION = 2   # keep in step with analysis_worker.WORKER_VERSION


class AnalysisError(RuntimeError):
    pass


def analysis_python() -> Path:
    return Path(os.environ.get("APR_DJ_ANALYSIS_PYTHON", str(Path.home() / ".apr-dj/analysis/bin/python"))).expanduser()


def cache_root() -> Path:
    return Path(os.environ.get("APR_DJ_ANALYSIS_CACHE", str(Path.home() / ".apr-dj/analysis-cache"))).expanduser()


def _ffmpeg() -> str:
    for candidate in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if candidate and Path(candidate).exists():
            return candidate
    raise AnalysisError("ffmpeg not found")


def _native_prefix() -> list[str]:
    """On Apple Silicon, a process running under Rosetta starts universal binaries as x86_64 too.
    Force the analysis Python to run natively so it can load arm64 PyTorch."""
    if sys.platform == "darwin" and Path("/usr/bin/arch").exists():
        try:
            translated = subprocess.run(["/usr/sbin/sysctl", "-in", "sysctl.proc_translated"],
                                        capture_output=True, text=True, timeout=5).stdout.strip() == "1"
        except (OSError, subprocess.SubprocessError):
            translated = False
        if translated or platform.machine() == "arm64":
            return ["/usr/bin/arch", "-arm64"]
    return []


def _legacy_key(path: Path) -> str:
    st = path.stat()
    return hashlib.sha256(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:24]


def cache_key(path: Path) -> str:
    """Fingerprint of the audio, not the tags: writing cues or colours (or Serato saving its own tags) changes the
    file's size and time but not its audio, and must not throw away a 3-minute analysis. Skips an ID3v2 tag at the
    start and an ID3v1 tag at the end, then hashes the audio length and three 64 KB samples. Copies share it."""
    size = path.stat().st_size
    start, end, chunk = 0, size, 65536
    with open(path, "rb") as f:
        head = f.read(10)
        if len(head) == 10 and head[:3] == b"ID3":
            s = head[6:10]
            start = 10 + ((s[0] & 0x7F) << 21 | (s[1] & 0x7F) << 14 | (s[2] & 0x7F) << 7 | (s[3] & 0x7F))
            start += 10 if head[5] & 0x10 else 0  # footer
        if end - start > 128:
            f.seek(end - 128)
            if f.read(3) == b"TAG":
                end -= 128
        h = hashlib.sha256(str(end - start).encode())
        span = max(0, end - start - chunk)
        for frac in (0.2, 0.5, 0.8):
            f.seek(start + int(span * frac))
            h.update(f.read(min(chunk, end - start)))
    return "a" + h.hexdigest()[:23]


def _cache_folder(src: Path) -> Path:
    """The cache folder for a file; moves an analysis cached under the old (path + time) key to the new one."""
    folder = cache_root() / cache_key(src)
    if not folder.exists():
        legacy = cache_root() / _legacy_key(src)
        if legacy.is_dir():
            legacy.rename(folder)
    return folder


# ── Phrasing (pure; tested without the model) ────────────────────────────────

def _nearest_bar(downbeats: list[float], t: float) -> int:
    return min(range(len(downbeats)), key=lambda i: abs(downbeats[i] - t))


def phrase_map(raw: dict[str, Any], phrase_bars: int = 8) -> dict[str, Any]:
    """Bars (1-based), sections with bar numbers, and phrase starts every `phrase_bars` bars,
    re-anchored at each section start so phrases line up with the song's structure."""
    downbeats = [float(x) for x in raw.get("downbeats", [])]
    phrase_bars = max(1, int(phrase_bars))
    if len(downbeats) < 2:
        return {"bars": len(downbeats), "bar_seconds": None, "sections": [], "phrases": []}
    bar_seconds = statistics.median(b - a for a, b in zip(downbeats, downbeats[1:]))
    sections, phrases = [], []
    for seg in raw.get("segments", []):
        if seg["label"] in ("start", "end") or seg["end"] - seg["start"] < bar_seconds / 2:
            continue
        first = _nearest_bar(downbeats, seg["start"])
        bars_in = [i for i, d in enumerate(downbeats) if seg["start"] - bar_seconds / 2 <= d < seg["end"] - bar_seconds / 2]
        if not bars_in:          # pickup before the first downbeat, or a sliver between two bars
            continue
        sections.append({"label": seg["label"], "start": round(downbeats[first], 2), "end": round(seg["end"], 2),
                         "start_bar": first + 1, "bars": len(bars_in)})
        for n, i in enumerate(range(first, first + len(bars_in), phrase_bars)):
            if i < len(downbeats):
                phrases.append({"bar": i + 1, "time": round(downbeats[i], 2), "section": seg["label"],
                                "phrase_in_section": n + 1})
    return {"bars": len(downbeats), "bar_seconds": round(bar_seconds, 3),
            "first_downbeat": round(downbeats[0], 2), "sections": sections, "phrases": phrases}


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, x))


def vocal_bars(raw: dict[str, Any]) -> list[int]:
    """1-based bars where the vocal stem is clearly present."""
    voc = (raw.get("bar_energy") or {}).get("vocals") or []
    if not voc:
        return []
    floor = max(max(voc) - 18.0, -45.0)
    return [i + 1 for i, db in enumerate(voc) if db >= floor]


def energy_profile(raw: dict[str, Any], sections: list[dict[str, Any]]) -> dict[str, Any]:
    """Track energy 1-10 (estimate from loudness, drum weight and tempo) + energy 1-10 per section
    relative to the track's own quietest and loudest bars."""
    be = raw.get("bar_energy") or {}
    mix, drums = be.get("mix") or [], be.get("drums") or []
    if not mix:
        return {"track_energy": None}
    loud = statistics.median(mix)
    drum_weight = statistics.median(d - m for d, m in zip(drums, mix)) if drums else -8.0
    tempo = float(raw.get("bpm") or 100)
    score = 0.4 * _clip01((loud + 22) / 14) + 0.4 * _clip01((drum_weight + 12) / 9) + 0.2 * _clip01((tempo - 70) / 60)
    # Percentiles, not min/max: a silent fade-out bar would otherwise squash every section to ~10.
    ranked = sorted(mix)
    lo, hi = ranked[int(0.10 * (len(ranked) - 1))], ranked[int(0.95 * (len(ranked) - 1))]
    for s in sections:
        bars = mix[s["start_bar"] - 1: s["start_bar"] - 1 + s["bars"]]
        s["energy"] = round(1 + 9 * _clip01((statistics.mean(bars) - lo) / ((hi - lo) or 1)), 1) if bars else None
    return {"track_energy": round(1 + 9 * score, 1), "loudness_db": round(loud, 1),
            "drum_weight_db": round(drum_weight, 1)}


def summarize(raw: dict[str, Any], phrase_bars: int = 8) -> dict[str, Any]:
    out = {"bpm": raw.get("bpm"), **phrase_map(raw, phrase_bars), "phrase_bars": phrase_bars}
    labels = [s["label"] for s in out["sections"]]
    out["shape"] = " > ".join(labels)
    out.update(energy_profile(raw, out["sections"]))
    vb = vocal_bars(raw)
    out["vocal_in_bar"] = vb[0] if vb else None
    out["vocal_bars"] = len(vb)
    return out


def load_raw(path: str | Path) -> dict[str, Any] | None:
    """Cached raw analysis for a file, if any (current worker version only)."""
    src = Path(path).expanduser().resolve()
    f = _cache_folder(src) / "result.json"
    if f.is_file():
        raw = json.loads(f.read_text())
        if raw.get("worker_version", 1) >= WORKER_VERSION:
            return raw
    return None


# ── Running the model ────────────────────────────────────────────────────────

def analyze_file(path: str | Path, keep_stems: bool = False, phrase_bars: int = 8,
                 timeout: int = 1200) -> dict[str, Any]:
    src = Path(path).expanduser()
    if not src.is_file():
        raise AnalysisError(f"File not found (drive not mounted?): {src}")
    if src.suffix.lower() not in AUDIO_EXTS:
        raise AnalysisError(f"Not an audio file: {src.name}")
    src = src.resolve()
    folder = _cache_folder(src)
    result_file = folder / "result.json"
    if result_file.is_file():
        raw = json.loads(result_file.read_text())
        stems_dir = folder / "stems"
        fresh = raw.get("worker_version", 1) >= WORKER_VERSION
        if fresh and (not keep_stems or stems_dir.is_dir()):
            return _response(src, raw, phrase_bars, cached=True, stems_dir=stems_dir)

    py = analysis_python()
    if not py.exists():
        raise AnalysisError(f"Analysis environment missing: {py}. See dj_service/README.md (structure analysis).")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="apr-analysis-") as tmp:
        wav = Path(tmp) / "track.wav"
        subprocess.run([_ffmpeg(), "-v", "error", "-nostdin", "-y", "-i", str(src), "-ac", "2", "-ar", "44100", str(wav)],
                       check=True, timeout=300)
        proc = subprocess.run([*_native_prefix(), str(py), str(WORKER), str(wav), str(Path(tmp) / "work")],
                              capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()[-3:]
            raise AnalysisError("Analysis failed: " + " | ".join(tail))
        raw = json.loads(proc.stdout.strip().splitlines()[-1])
        stems_dir = folder / "stems"
        if keep_stems:
            stems_dir.mkdir(exist_ok=True)
            for s in raw.get("stems", []):
                shutil.move(s, stems_dir / Path(s).name)
    raw.pop("stems", None)
    raw["source"] = {"name": src.name, "size": src.stat().st_size, "duration": raw.get("duration")}
    result_file.write_text(json.dumps(raw))
    return _response(src, raw, phrase_bars, cached=False, stems_dir=folder / "stems")


def _response(src: Path, raw: dict[str, Any], phrase_bars: int, cached: bool, stems_dir: Path) -> dict[str, Any]:
    stems = sorted(str(p) for p in stems_dir.glob("*.wav")) if stems_dir.is_dir() else []
    return {"read_only_source": True, "file": src.name, "path": str(src), "cached": cached,
            **summarize(raw, phrase_bars), "stems": stems, "timing_seconds": raw.get("seconds"),
            "_raw": raw}


def public(result: dict[str, Any]) -> dict[str, Any]:
    """Drop the raw arrays (beats, per-bar energy) before sending to an AI client."""
    return {k: v for k, v in result.items() if not k.startswith("_")}
