"""Daily prep report: what came in, what needs attention, and new tracks analysed with cue proposals.

Run by hand (`apr-dj prep`) or nightly (`apr-dj prep --install-schedule`). Read-only towards the
library, Serato and downloads: it only writes the report and the analysis cache.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import analysis, cue_review, cues, loop, matching, serato, streaming, toolkit, versions


def reports_dir() -> Path:
    return Path(os.environ.get("APR_DJ_REPORTS", str(Path.home() / ".apr-dj/reports"))).expanduser()


def default_inbox() -> Path:
    return Path(os.environ.get("APR_DJ_INBOX", str(Path.home() / "Music/slskd/downloads"))).expanduser()


def _try(fn, *args, **kwargs) -> tuple[Any, str | None]:
    try:
        return fn(*args, **kwargs), None
    except Exception as exc:  # one failing section must not sink the whole report
        return None, f"{type(exc).__name__}: {exc}"


def worth_analysing(t: dict[str, Any]) -> bool:
    """Skip your own recordings, long DJ sets / mixes, and untagged files."""
    title = (t.get("title") or "").lower()
    if title.startswith("serato recording") or not (t.get("artist") or "").strip():
        return False
    return 60 <= (t.get("length_sec") or 0) <= 12 * 60


def pick_tracks_to_analyse(tracks: list[dict[str, Any]], con, limit: int, new_days: int = 30) -> list[dict[str, Any]]:
    """Newest additions first, then coloured tracks by play count; only files on disk, not yet analysed."""
    cutoff = time.time() - new_days * 86400
    new = sorted((t for t in tracks if (t.get("time_added") or 0) >= cutoff), key=lambda t: -(t.get("time_added") or 0))
    coloured = sorted((t for t in tracks if matching.COLORS.get(t.get("color") or 0, "other") in
                       ("red", "green", "blue", "cyan", "pink")), key=lambda t: -(t.get("plays") or 0))
    picked, seen = [], set()
    for t in new + coloured:
        if len(picked) >= limit or t["id"] in seen or t.get("is_missing") or not worth_analysing(t):
            continue
        seen.add(t["id"])
        info = serato.track_info(con, t["id"])
        if not info or not info["path"] or not Path(info["path"]).is_file():
            continue
        if analysis.load_raw(info["path"]) is not None:
            continue
        picked.append({**t, "path": info["path"], "reason": "new" if t in new else "coloured, most played"})
    return picked


SPOTIFY_NEW_CAP = 100


def soulseek_loop(local_tracks: list[dict[str, Any]], errors: dict[str, str], search_limit: int) -> dict[str, Any]:
    """Nightly, never downloads: refresh queued items, add new Spotify tracks you don't own, search a few."""
    out: dict[str, Any] = {}
    refreshed, err = _try(loop.refresh, False)
    if err:
        errors["wanted_refresh"] = err
    else:
        out["status_changes"] = refreshed["changes"]
    first_time = not streaming.seen_path().is_file()
    new, err = _try(streaming.missing, local_tracks, "", not first_time, True)
    if err:
        errors["spotify"] = err
    elif first_time:
        out["spotify"] = f"baseline set: {new['tracks_checked']} playlist tracks noted; new additions are picked up from tomorrow"
    elif new["missing"] > SPOTIFY_NEW_CAP:
        out["spotify"] = (f"{new['missing']} new playlist tracks you don't own: more than {SPOTIFY_NEW_CAP} in one night "
                          "looks like a bulk sync, so none were added (ask to add them if you want them)")
        out["spotify_new"] = [f"{t['artist']} - {t['title']}  ({t['playlist']})" for t in new["tracks"][:30]]
    else:
        added = loop.add(new["tracks"], source="spotify (new)")
        out["spotify"] = f"{new['missing']} new playlist tracks you don't own; {added['added']} added to the wanted list"
        out["spotify_new"] = [f"{t['artist']} - {t['title']}  ({t['playlist']})" for t in new["tracks"][:30]]
    if not err and new.get("new_playlists_baselined"):
        out["spotify"] += f"; {len(new['new_playlists_baselined'])} newly synced playlists noted as a baseline"
    if search_limit:
        searched, err = _try(loop.search, search_limit)
        if err:
            errors["wanted_search"] = err
        else:
            out["searched"] = searched["searched"]
    out["counts"] = loop.view(limit=1)["counts"]
    plan, err = _try(loop.ingest, "", True)
    if not err:
        out["ready_to_ingest"] = [p["to"] for p in plan["ingest"]]
    return out


def run(inbox: Path | None = None, analyse_limit: int = 10, budget_minutes: float = 60,
        search_limit: int = 8) -> dict[str, Any]:
    started = time.time()
    inbox = inbox or default_inbox()
    report: dict[str, Any] = {"date": datetime.now().strftime("%Y-%m-%d %H:%M"), "errors": {}}

    if inbox.is_dir():
        intake, err = _try(toolkit.intake_check, str(inbox))
        if err:
            report["errors"]["intake"] = err
        else:
            report["intake"] = {"folder": str(inbox), "counts": intake["counts"],
                                "approved": [f"{t['artist']} - {t['title']}" for t in intake["tracks"] if t["status"] == "approved"],
                                "duplicates": [f"{t['artist']} - {t['title']}  (have: {t['possible_duplicate']})"
                                               for t in intake["tracks"] if t["status"] == "duplicate"]}
    downloads, err = _try(toolkit.soulseek_downloads, "failed", 10)
    if err:
        report["errors"]["soulseek"] = err
    else:
        report["soulseek"] = downloads

    con, err = _try(serato.snapshot)
    if err:
        report["errors"]["serato"] = err
        return _finish(report, started)
    try:
        tracks = serato.local_tracks(con)
        report["loop"] = soulseek_loop(tracks, report["errors"], search_limit)
        week = time.time() - 7 * 86400
        lv = versions.link_versions(tracks, only="dirty_only", limit=15)
        report["library"] = {
            "local_tracks": len(tracks),
            "added_last_7_days": sum(1 for t in tracks if (t.get("time_added") or 0) >= week),
            "keys": matching.key_report(tracks),
            "dirty_only_songs": lv["summary"]["songs_dirty_only"],
            "dirty_only_examples": [f"{s['artist']} - {s['song']}" for s in lv["songs"]],
        }
        queue = pick_tracks_to_analyse(tracks, con, analyse_limit)
    finally:
        con.close()

    analysed = []
    for t in queue:
        if (time.time() - started) / 60 > budget_minutes:
            report["analysis_stopped"] = f"time budget of {budget_minutes} min reached"
            break
        res, err = _try(analysis.analyze_file, t["path"])
        if err:
            analysed.append({"track": f"{t['artist']} - {t['title']}", "error": err})
            continue
        pads = cues.propose(res, res["_raw"]["downbeats"])
        analysed.append({"id": t["id"], "track": f"{t['artist']} - {t['title']}", "why": t["reason"],
                         "bpm": res["bpm"], "serato_bpm": t.get("bpm"), "key": t.get("key"),
                         "energy": res.get("track_energy"), "shape": res["shape"],
                         "cues": [f"{p['pad']} {p['name']} @ bar {p['bar']} ({p['time']}s)" for p in pads if p["time"] is not None],
                         "cue_review": _cue_review(res, t["path"])})
    report["analysed"] = analysed
    return _finish(report, started)


def _cue_review(res: dict[str, Any], path: str) -> dict[str, Any] | None:
    """Review of the pads already set (MP3s with cues only). Suggestions only: nothing is written."""
    if not str(path).lower().endswith(".mp3"):
        return None
    r, err = _try(cue_review.review, res, path)
    if err:
        return {"error": err}
    if not r["your_pads"]:
        return {"summary": "no pads set yet", "suggestions": len(r["suggestions"])}
    return {"summary": r["summary"], "warning": r.get("warning"),
            "suggestions": [f"{s['id']} {s['kind']} pad {s['pad']}{' ' + s['name'] if s.get('name') else ''} "
                            f"@ {s['at']}s: {s['why']}" for s in r["suggestions"]]}


def _finish(report: dict[str, Any], started: float) -> dict[str, Any]:
    report["minutes"] = round((time.time() - started) / 60, 1)
    out = reports_dir()
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d")
    (out / f"{stamp}.json").write_text(json.dumps(report, indent=1))
    (out / f"{stamp}.md").write_text(to_markdown(report))
    (out / "latest.json").write_text(json.dumps(report, indent=1))
    report["report_file"] = str(out / f"{stamp}.md")
    return report


def to_markdown(r: dict[str, Any]) -> str:
    L = [f"# DJ prep — {r['date']}", ""]
    if "intake" in r:
        c = r["intake"]["counts"]
        L += ["## New downloads", f"{c['approved']} ready to ingest · {c['duplicate']} already owned · "
              f"{c['low_quality']} low quality · {c['unexpected']} not on the wanted list", ""]
        L += [f"- {x}" for x in r["intake"]["approved"][:25]] + [""]
    if "soulseek" in r:
        c = r["soulseek"]["counts"]
        L += ["## Soulseek", f"{c['active']} downloading · {c['completed']} done · {c['failed']} failed", ""]
        L += [f"- failed: {t['file']} ({t['username']})" for t in r["soulseek"]["transfers"]] + [""]
    if "loop" in r:
        lp = r["loop"]
        c = lp.get("counts", {})
        L += ["## Wanted list", " · ".join(f"{v} {k.replace('_', ' ')}" for k, v in c.items() if v), ""]
        if lp.get("spotify"):
            L += [f"Spotify: {lp['spotify']}", ""] + [f"- {x}" for x in lp.get("spotify_new", [])] + [""]
        found = [s for s in lp.get("searched", []) if s["status"] == "found"]
        if found:
            L += ["Found on Soulseek, waiting for your OK (ask: \"show my found wanted tracks\"):"]
            L += [f"- {s['key']} — best: {s['best']}" for s in found] + [""]
        for ch in lp.get("status_changes", []):
            L.append(f"- {ch['key']}: {ch['now']}" + (f" ({ch.get('why')})" if ch.get("why") else ""))
        if lp.get("ready_to_ingest"):
            L += ["", f"{len(lp['ready_to_ingest'])} downloads ready to copy into DJ Library (ask: \"ingest my downloads\"):"]
            L += [f"- {x}" for x in lp["ready_to_ingest"][:20]]
        L.append("")
    if "library" in r:
        lib = r["library"]
        L += ["## Library", f"{lib['local_tracks']} tracks · {lib['added_last_7_days']} added this week · "
              f"{lib['keys']['no_key']} without a key · {lib['dirty_only_songs']} songs with no clean version", ""]
        L += [f"- dirty only: {x}" for x in lib["dirty_only_examples"]] + [""]
    if r.get("analysed"):
        L += ["## Analysed overnight", ""]
        for a in r["analysed"]:
            if "error" in a:
                L.append(f"- **{a['track']}** — failed: {a['error']}")
                continue
            L.append(f"- **{a['track']}** ({a['why']}) — {a['bpm']} BPM (Serato {a['serato_bpm']}), key {a['key']}, "
                     f"energy {a['energy']}  \n  {a['shape']}  \n  Cues: " + "; ".join(a["cues"]))
            cr = a.get("cue_review")
            if cr and isinstance(cr.get("suggestions"), list):
                L.append(f"  Your pads: {cr['summary']}" + (f". {cr['warning']}" if cr.get("warning") else ""))
                L += [f"  - {x}" for x in cr["suggestions"]]
        L.append("")
    if any((a.get("cue_review") or {}).get("suggestions") for a in r.get("analysed", [])):
        L += ['_Cue suggestions change nothing until you pick them: "apply cue suggestions s1, s3 on <track>"._', ""]
    if r.get("analysis_stopped"):
        L += [f"_{r['analysis_stopped']}_", ""]
    if r["errors"]:
        L += ["## Problems", *[f"- {k}: {v}" for k, v in r["errors"].items()], ""]
    L.append(f"_Took {r['minutes']} min. Nothing was downloaded, and nothing in your library or Serato was changed._")
    return "\n".join(L)


def latest() -> dict[str, Any] | None:
    f = reports_dir() / "latest.json"
    return json.loads(f.read_text()) if f.is_file() else None


# ── Nightly schedule (macOS launchd) ─────────────────────────────────────────

LABEL = "com.apr-dj.prep"


def plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def plist(executable: str, hour: int, minute: int, env: dict[str, str]) -> str:
    env_xml = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in env.items())
    log = Path.home() / ".apr-dj/prep.log"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array><string>{executable}</string><string>prep</string></array>
<key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hour}</integer><key>Minute</key><integer>{minute}</integer></dict>
<key>EnvironmentVariables</key><dict>{env_xml}</dict>
<key>StandardOutPath</key><string>{log}</string><key>StandardErrorPath</key><string>{log}</string>
<key>LowPriorityIO</key><true/><key>Nice</key><integer>10</integer>
</dict></plist>
"""
