"""Harmonic neighbours (what mixes out of a track) and mashup candidates, from the Serato library."""
from __future__ import annotations

from typing import Any

from . import keys, versions

COLORS = {0xFF9999: "red", 0x99FF99: "green", 0x9999FF: "blue", 0x99FFFF: "cyan", 0xFF99FF: "pink",
          0xFFFF99: "yellow", 0xFFBB99: "orange", 0xFFFFFF: "white", 0: None}


def enrich(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tracks:
        p = versions.parse_title(t.get("title") or "", t.get("artist") or "")
        out.append({**t, "camelot": keys.to_camelot(t.get("key")), "song": (versions.first_artist(t.get("artist") or ""), p["core"]),
                    "kind": p["kind"], "version": versions.version_label(p), "color_name": COLORS.get(t.get("color") or 0, "other")})
    return out


def _view(t: dict[str, Any], **extra) -> dict[str, Any]:
    return {"id": t["id"], "artist": t["artist"], "title": t["title"], "bpm": round(t["bpm"], 1) if t.get("bpm") else None,
            "key": t.get("key"), "camelot": t["camelot"], "version": t["version"], "color": t["color_name"],
            "plays": t.get("plays") or 0, **extra}


def key_report(tracks: list[dict[str, Any]]) -> dict[str, int]:
    rich = enrich(tracks)
    raw_camelot = sum(1 for t in rich if t["camelot"] and (t.get("key") or "")[:1].isdigit())
    return {"tracks": len(rich), "no_key": sum(1 for t in rich if not t.get("key")),
            "unparsed_key": sum(1 for t in rich if t.get("key") and not t["camelot"]),
            "camelot_notation": raw_camelot,
            "musical_notation": sum(1 for t in rich if t["camelot"]) - raw_camelot}


def neighbors(tracks: list[dict[str, Any]], track_id: int, bpm_tolerance_pct: float = 6.0,
              relations: tuple[str, ...] = ("same", "adjacent", "relative", "boost"), color: str = "",
              limit: int = 25) -> dict[str, Any]:
    rich = enrich(tracks)
    seed = next((t for t in rich if t["id"] == track_id), None)
    if seed is None:
        raise ValueError(f"Track {track_id} not found")
    if not seed["camelot"]:
        raise ValueError(f"Track {track_id} has no usable key ({seed.get('key')!r}); analyse it in Serato first")
    out = []
    for t in rich:
        if t["id"] == seed["id"] or t["song"] == seed["song"] or t.get("is_missing"):
            continue
        if t["kind"] in ("acapella", "instrumental") or (color and t["color_name"] != color):
            continue
        rel = keys.relation(seed["camelot"], t["camelot"])
        bm = keys.bpm_match(seed.get("bpm"), t.get("bpm"))
        if rel not in relations or bm is None or bm[0] > bpm_tolerance_pct:
            continue
        score = keys.RELATION_SCORE[rel] - 0.03 * bm[0] + min(t.get("plays") or 0, 50) / 500
        out.append((score, _view(t, relation=rel, bpm_diff_pct=round(bm[0], 1),
                                 tempo="half/double" if bm[1] != 1.0 else "same")))
    out.sort(key=lambda x: -x[0])
    seen, picked = set(), []
    for _, v in out:                      # one version per song
        song = (versions.first_artist(v["artist"]), versions.parse_title(v["title"], v["artist"])["core"])
        if song in seen:
            continue
        seen.add(song)
        picked.append(v)
        if len(picked) >= max(1, min(int(limit), 100)):
            break
    return {"read_only": True, "seed": _view(seed), "matches": len(picked), "neighbors": picked}


def mashup_candidates(tracks: list[dict[str, Any]], vocal_track_id: int, max_stretch_pct: float = 8.0,
                      max_semitones: int = 1, limit: int = 20) -> dict[str, Any]:
    """Beats (instrumentals you own) that a track's vocal can ride over: key-compatible after at most
    `max_semitones` of pitch shift, and within `max_stretch_pct` of tempo."""
    rich = enrich(tracks)
    seed = next((t for t in rich if t["id"] == vocal_track_id), None)
    if seed is None:
        raise ValueError(f"Track {vocal_track_id} not found")
    vocal_sources = [t for t in rich if t["song"] == seed["song"] and t["kind"] == "acapella"]
    out = []
    for t in rich:
        if t["kind"] != "instrumental" or t["song"] == seed["song"] or t.get("is_missing"):
            continue
        bm = keys.bpm_match(seed.get("bpm"), t.get("bpm"))
        if bm is None or bm[0] > max_stretch_pct or bm[1] != 1.0:
            continue
        semis, rel = keys.best_shift(seed["camelot"], t["camelot"], max_semitones)
        if rel is None:
            continue
        score = keys.RELATION_SCORE[rel] - 0.15 * abs(semis) - 0.04 * bm[0]
        out.append((score, _view(t, relation=rel, pitch_shift_semitones=semis, stretch_pct=round(bm[0], 1))))
    out.sort(key=lambda x: -x[0])
    return {"read_only": True, "vocal": _view(seed),
            "acapellas_owned": [_view(t) for t in vocal_sources],
            "vocal_source": "owned acapella" if vocal_sources else "vocal stem (separated at render time)",
            "beats": [v for _, v in out[:max(1, min(int(limit), 100))]]}
