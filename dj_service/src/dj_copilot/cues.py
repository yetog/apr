"""Hot-cue proposals from structure analysis. Proposals only: nothing is written to files or Serato.

Pad layout is configurable in ~/.apr-dj/cue_layout.json, e.g. {"1": "start", "2": "vocal_in", ...}.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

DEFAULT_LAYOUT = {1: "start", 2: "vocal_in", 3: "first_hook", 4: "verse_2",
                  5: "breakdown", 6: "last_hook", 7: "outro", 8: "last_16"}
NAMES = {"start": "Start", "vocal_in": "Vocal in", "first_hook": "First hook", "verse_2": "Verse 2",
         "breakdown": "Breakdown", "last_hook": "Last hook", "outro": "Outro", "last_16": "Last 16",
         "first_verse": "First verse", "drop": "Drop", "bridge": "Bridge"}
HOOKS = ("chorus",)


def layout_path() -> Path:
    return Path(os.environ.get("APR_DJ_CUE_LAYOUT", str(Path.home() / ".apr-dj/cue_layout.json"))).expanduser()


def load_layout() -> dict[int, str]:
    p = layout_path()
    if p.is_file():
        data = json.loads(p.read_text())
        layout = {int(k): v for k, v in data.items() if 1 <= int(k) <= 8}
        unknown = [v for v in layout.values() if v not in RULES]
        if unknown:
            raise ValueError(f"Unknown cue rules in {p}: {unknown}. Known: {sorted(RULES)}")
        return layout
    return dict(DEFAULT_LAYOUT)


# Each rule returns (bar, reason) or None. `a` = analysis summary, `db` = downbeat count.

def _sections(a, label=None):
    return [s for s in a["sections"] if label is None or s["label"] == label]


def _rule_start(a):
    return 1, "first downbeat"


def _rule_vocal_in(a):
    return (a["vocal_in_bar"], "first bar with a clear vocal") if a.get("vocal_in_bar") else None


def _rule_first_hook(a):
    h = [s for s in a["sections"] if s["label"] in HOOKS]
    return (h[0]["start_bar"], "first chorus") if h else None


def _rule_last_hook(a):
    h = [s for s in a["sections"] if s["label"] in HOOKS]
    if len(h) < 2:
        return None
    # start of the last run of back-to-back choruses
    last = h[-1]
    for s in reversed(h[:-1]):
        if s["start_bar"] + s["bars"] == last["start_bar"]:
            last = s
        else:
            break
    return last["start_bar"], "last chorus"


def _rule_first_verse(a):
    v = _sections(a, "verse")
    return (v[0]["start_bar"], "first verse") if v else None


def _rule_verse_2(a):
    """Second verse = first verse that starts after a chorus."""
    seen_hook = False
    for s in a["sections"]:
        if s["label"] in HOOKS:
            seen_hook = True
        elif s["label"] == "verse" and seen_hook:
            return s["start_bar"], "first verse after the first chorus"
    return None


def _rule_breakdown(a):
    hooks = [s for s in a["sections"] if s["label"] in HOOKS]
    if not hooks:
        return None
    after = [s for s in a["sections"] if s["start_bar"] > hooks[0]["start_bar"]
             and s["label"] not in ("outro", *HOOKS) and s.get("energy") is not None]
    for s in after:
        if s["label"] in ("bridge", "break", "inst", "solo"):
            return s["start_bar"], f"{s['label']} section"
    if after:
        low = min(after, key=lambda s: s["energy"])
        return low["start_bar"], f"lowest-energy section after the first chorus ({low['label']}, energy {low['energy']})"
    return None


def _rule_bridge(a):
    b = _sections(a, "bridge")
    return (b[0]["start_bar"], "bridge") if b else None


def _rule_drop(a):
    secs = [s for s in a["sections"] if s.get("energy") is not None]
    jumps = [(b["energy"] - p["energy"], b) for p, b in zip(secs, secs[1:])]
    if not jumps:
        return None
    gain, s = max(jumps, key=lambda j: j[0])
    return (s["start_bar"], f"biggest energy jump (+{round(gain, 1)})") if gain > 0 else None


def _rule_outro(a):
    o = _sections(a, "outro")
    return (o[0]["start_bar"], "outro start") if o else None


def _rule_last_16(a):
    bars = a["bars"]
    return (max(1, bars - 16 + 1), "16 bars before the end") if bars > 24 else None


RULES: dict[str, Callable[[dict], tuple[int, str] | None]] = {
    "start": _rule_start, "vocal_in": _rule_vocal_in, "first_hook": _rule_first_hook,
    "last_hook": _rule_last_hook, "first_verse": _rule_first_verse, "verse_2": _rule_verse_2,
    "breakdown": _rule_breakdown, "bridge": _rule_bridge, "drop": _rule_drop, "outro": _rule_outro,
    "last_16": _rule_last_16,
}


def propose(summary: dict[str, Any], downbeats: list[float], layout: dict[int, str] | None = None) -> list[dict[str, Any]]:
    layout = layout or load_layout()
    used: dict[int, int] = {}
    pads = []
    for pad in sorted(layout):
        rule = layout[pad]
        hit = RULES[rule](summary)
        entry: dict[str, Any] = {"pad": pad, "name": NAMES.get(rule, rule), "rule": rule}
        if not hit or not (1 <= hit[0] <= len(downbeats)):
            entry.update(time=None, reason="not found in this track")
        elif hit[0] in used:
            entry.update(time=None, bar=hit[0], reason=f"same bar as pad {used[hit[0]]}")
        else:
            bar, reason = hit
            used[bar] = pad
            section = next((s["label"] for s in summary["sections"]
                            if s["start_bar"] <= bar < s["start_bar"] + s["bars"]), None)
            entry.update(time=round(downbeats[bar - 1], 3), bar=bar, section=section, reason=reason)
        pads.append(entry)
    return pads
