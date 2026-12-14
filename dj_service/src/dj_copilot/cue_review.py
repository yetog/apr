"""Review the hot cues a DJ already set, against the beats and sections analysis found. Suggestions only.

For every pad that is set: which bar and beat it sits on, in which section, whether it starts a phrase, whether it is
the same spot as a proposed cue, whether it is off the beat, or a duplicate of another pad.
Then suggestions, each with an id the DJ picks from:
- add      a proposed moment no pad covers, on a free pad (the layout's own pad when it is free)
- nudge    move one of your pads onto the beat it is closest to (only when it is clearly off)
- replace  reuse a pad that duplicates another one for a missing moment
Nothing changes until `apply` is called with the chosen ids; moves are refused if the pad moved since the review.
"""
from __future__ import annotations

import bisect
from pathlib import Path
from typing import Any

from . import cue_writer, cues

ON_BEAT_MS = 35      # within this of a beat = on the beat (analysis beats are rounded to 10 ms)
OFF_BEAT_MS = 60     # further than this = worth a nudge
DUPLICATE_MS = 50
PICKUP_SHARE = 0.2   # further off than this share of a beat = probably on purpose, never nudged


def _locate(t: float, beats: list[float], positions: list[int], downbeats: list[float],
            sections: list[dict[str, Any]]) -> dict[str, Any]:
    """Where analysis time `t` (seconds) falls: nearest beat, bar, beat in bar, section, phrase start."""
    i = min(range(len(beats)), key=lambda k: abs(beats[k] - t))
    beat = beats[i]
    bar = bisect.bisect_right(downbeats, beat + 0.005)  # downbeats at or before this beat
    out: dict[str, Any] = {"beat_time": beat, "off_ms": round((t - beat) * 1000), "bar": bar or None,
                           "beat_in_bar": positions[i] if i < len(positions) else None}
    if bar:
        sec = next((s for s in sections if s["start_bar"] <= bar < s["start_bar"] + s["bars"]), None)
        if sec:
            out["section"] = sec["label"]
            into = bar - sec["start_bar"]
            out["phrase_start"] = out["beat_in_bar"] == 1 and into % 8 == 0
            out["section_start"] = out["beat_in_bar"] == 1 and into == 0
    return out


def _where(loc: dict[str, Any]) -> str:
    if not loc.get("bar"):
        return "before the first bar"
    s = f"bar {loc['bar']}, beat {loc['beat_in_bar']}"
    if loc.get("section"):
        s += f" ({'start of ' if loc.get('section_start') else ''}{loc['section']}"
        s += ", phrase start)" if loc.get("phrase_start") and not loc.get("section_start") else ")"
    return s


def review(a: dict[str, Any], path: str | Path) -> dict[str, Any]:
    """`a` = analysis result (with `_raw`) for the file at `path`."""
    raw = a["_raw"]
    beats, downbeats, positions = raw["beats"], raw["downbeats"], raw.get("beat_positions") or []
    if len(beats) < 8:
        raise ValueError("too few beats found to review cues")
    cur = cue_writer.existing(path)
    offset = cue_writer.decoder_offset_ms(cur["path"])
    beat_ms = 60000 / a["bpm"] if a.get("bpm") else 500
    proposals = [p for p in cues.propose(a, downbeats) if p.get("time") is not None]

    mine = sorted(cur["cues"], key=lambda c: c["pad"])
    pads, nudges, duplicates = [], [], []
    for c in mine:
        t = (c["ms"] - offset) / 1000  # Serato time -> analysis time
        row = {"pad": c["pad"], "name": c["name"], "at": round(c["ms"] / 1000, 2)}
        dup = next((o for o in mine if o["pad"] < c["pad"] and abs(o["ms"] - c["ms"]) <= DUPLICATE_MS), None)
        if t < beats[0] - beat_ms / 2000:
            row.update(where="before the first beat", verdict="load point")
        else:
            loc = _locate(t, beats, positions, downbeats, a["sections"])
            row["where"] = _where(loc)
            match = next((p for p in proposals if abs(p["time"] - t) * 1000 < beat_ms / 2), None)
            if match:
                row["matches"] = match["name"]
            if abs(loc["off_ms"]) <= ON_BEAT_MS:
                row["verdict"] = "on the beat"
            elif abs(loc["off_ms"]) > PICKUP_SHARE * beat_ms:
                # a quarter beat or more off is more likely a deliberate pickup (a vocal before the beat) than a slip
                row["verdict"] = (f"between beats ({abs(loc['off_ms'])} ms {'after' if loc['off_ms'] > 0 else 'before'} "
                                  "the beat; a pickup? left alone)")
            elif abs(loc["off_ms"]) > OFF_BEAT_MS:
                row["verdict"] = f"{abs(loc['off_ms'])} ms {'late' if loc['off_ms'] > 0 else 'early'}"
                if not dup:
                    nudges.append({"pad": c["pad"], "from_ms": c["ms"], "to_ms": int(round(loc["beat_time"] * 1000 + offset)),
                                   "why": f"pad {c['pad']} is {row['verdict']}; nudge it onto {row['where']}"})
            else:
                row["verdict"] = f"close ({abs(loc['off_ms'])} ms {'late' if loc['off_ms'] > 0 else 'early'})"
        if dup:
            row["verdict"] = f"same spot as pad {dup['pad']}"
            duplicates.append(c["pad"])
        pads.append(row)

    # moments no pad covers
    covered = [(c["ms"] - offset) / 1000 for c in mine]
    missing = [p for p in proposals if not any(abs(p["time"] - t) * 1000 < beat_ms for t in covered)]
    taken = {c["pad"] for c in mine}
    free = [n for n in range(1, 9) if n not in taken]
    spare_dups = list(duplicates)
    suggestions: list[dict[str, Any]] = []
    for p in missing:
        ms = int(round(p["time"] * 1000 + offset))
        if p["pad"] in free:
            pad = p["pad"]
        elif free:
            pad = free[0]
        elif spare_dups:
            pad = spare_dups.pop(0)
            prev = next(c for c in mine if c["pad"] == pad)
            suggestions.append({"kind": "replace", "pad": pad, "name": p["name"], "at": round(ms / 1000, 2),
                                "from_ms": prev["ms"], "to_ms": ms, "color": cue_writer.PAD_COLORS[pad],
                                "why": f"pad {pad} repeats another pad; use it for {p['name']} ({p['reason']})"})
            continue
        else:
            continue
        free.remove(pad)
        suggestions.append({"kind": "add", "pad": pad, "name": p["name"], "at": round(ms / 1000, 2), "ms": ms,
                            "color": cue_writer.PAD_COLORS[pad], "why": f"no pad on {p['name']} ({p['reason']})"})
    for n in nudges:
        suggestions.append({"kind": "nudge", "pad": n["pad"], "at": round(n["to_ms"] / 1000, 3),
                            "from_ms": n["from_ms"], "to_ms": n["to_ms"], "why": n["why"]})
    for i, s in enumerate(suggestions, 1):
        s["id"] = f"s{i}"

    on = sum(1 for r in pads if r.get("verdict") == "on the beat")
    between = sum(1 for r in pads if str(r.get("verdict", "")).startswith("between beats"))
    out = {"file": Path(cur["path"]).name, "path": cur["path"], "bpm": a["bpm"], "decoder_offset_ms": offset,
           "your_pads": pads, "suggestions": suggestions,
           "summary": (f"{len(pads)} pads set, {on} on the beat, {len(nudges)} slightly off, {between} between beats, "
                       f"{len(duplicates)} duplicate; {len(missing)} moments without a pad")}
    grid = cue_writer.grid_check(Path(cur["path"]), beats, offset)
    if grid:
        out["serato_grid"] = grid
        if grid["status"] == "check_grid":
            out["warning"] = (f"Serato's beatgrid sits ~{grid['median_offset_ms']:+.0f} ms from the beat: fix the grid "
                              "before trusting quantize")
    if not mine:
        out["note"] = "no pads set yet: write_hot_cues fills all of them"
    return out


def apply(the_review: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """Write only the suggestions picked by id."""
    by_id = {s["id"]: s for s in the_review["suggestions"]}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise ValueError(f"unknown suggestion ids {unknown}; this review has {sorted(by_id)}")
    picked = [by_id[i] for i in ids]
    adds = [{k: s[k] for k in ("pad", "ms", "name", "color")} for s in picked if s["kind"] == "add"]
    moves = [{"pad": s["pad"], "from_ms": s["from_ms"], "to_ms": s["to_ms"],
              **({"name": s["name"], "color": s["color"]} if s["kind"] == "replace" else {})}
             for s in picked if s["kind"] in ("nudge", "replace")]
    out = cue_writer.apply(the_review["path"], adds=adds, moves=moves)
    out["applied"] = [f"{s['id']}: {s['kind']} pad {s['pad']}" for s in picked]
    return out
