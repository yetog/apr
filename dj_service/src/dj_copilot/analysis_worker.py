"""Runs inside the separate analysis environment (native arm64 Python + PyTorch + all-in-one-infer).

Usage: python analysis_worker.py <input.wav> <work_dir>
Prints one JSON object on the last stdout line. Never touches the source track: the caller passes a
temporary WAV copy. Stem separation runs on CPU (Demucs has an MPS device bug); the structure model
uses the Apple GPU when available.
"""
import contextlib
import json
import os
import sys
import time
from pathlib import Path


WORKER_VERSION = 2   # 2: adds per-bar loudness for the mix and each stem


def bar_rms_db(path: Path, downbeats: list) -> list:
    """Loudness (RMS, dBFS) of each bar, from one downbeat to the next."""
    import numpy as np
    import soundfile as sf
    audio, sr = sf.read(str(path), always_2d=True)
    mono = audio.mean(axis=1)
    edges = list(downbeats) + [len(mono) / sr]
    out = []
    for a, b in zip(edges, edges[1:]):
        chunk = mono[int(a * sr):int(b * sr)]
        rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
        out.append(round(20 * np.log10(rms + 1e-9), 1))
    return out


def main() -> None:
    wav, work = Path(sys.argv[1]), Path(sys.argv[2])
    try:
        import certifi  # python.org builds ship without a CA bundle; models download over HTTPS
        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    except ImportError:
        pass
    import torch
    import allin1_infer as allin1

    demix_dir, spec_dir, out_dir = work / "demix", work / "spec", work / "out"
    started = time.time()
    with contextlib.redirect_stdout(sys.stderr):
        allin1.get_stems([wav], demix_dir, device="cpu")
        stems_secs = time.time() - started
        device = "mps" if torch.backends.mps.is_available() else "cpu"
        try:
            result = allin1.analyze(wav, out_dir=out_dir, demix_dir=demix_dir, spec_dir=spec_dir,
                                    device=device, keep_byproducts=True, multiprocess=False, overwrite=True)
        except RuntimeError:
            device = "cpu"
            result = allin1.analyze(wav, out_dir=out_dir, demix_dir=demix_dir, spec_dir=spec_dir,
                                    device=device, keep_byproducts=True, multiprocess=False, overwrite=True)
    stems = sorted(str(p) for p in demix_dir.rglob("*.wav"))
    bar_energy = {"mix": bar_rms_db(wav, list(result.downbeats))}
    for s in stems:
        bar_energy[Path(s).stem] = bar_rms_db(Path(s), list(result.downbeats))
    print(json.dumps({
        "worker_version": WORKER_VERSION,
        "duration": round(__import__("soundfile").info(str(wav)).duration, 3),
        "bar_energy": bar_energy,
        "bpm": result.bpm,
        "beats": list(result.beats),
        "downbeats": list(result.downbeats),
        "beat_positions": list(result.beat_positions),
        "segments": [{"start": s.start, "end": s.end, "label": s.label} for s in result.segments],
        "stems": stems,
        "device": device,
        "seconds": {"stems": round(stems_secs, 1), "total": round(time.time() - started, 1)},
    }))


if __name__ == "__main__":
    main()
