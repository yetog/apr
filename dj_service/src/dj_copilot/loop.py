"""The Soulseek loop: wanted list → search → (you pick) → download → intake → ingest into DJ Library.

State lives in ~/.apr-dj/wanted.json. Statuses:
  wanted → found | not_found | owned → queued → downloaded | failed → ingested
Searching is read-only; queueing, retrying and ingesting each need an explicit call (dry runs by default).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import toolkit, versions

STATUSES = ("wanted", "found", "not_found", "owned", "queued", "downloaded", "failed", "ingested")


def wanted_path() -> Path:
    return Path(os.environ.get("APR_DJ_WANTED", str(Path.home() / ".apr-dj/wanted.json"))).expanduser()


def library_dest() -> Path:
    return Path(os.environ.get("APR_DJ_LIBRARY_DEST", str(Path.home() / "Music/DJ Library"))).expanduser()


def ingest_log() -> Path:
    return Path(os.environ.get("APR_DJ_INGEST_LOG", str(Path.home() / "Music/ingest_log.txt"))).expanduser()


def key_of(artist: str, title: str) -> str:
    return f"{artist.strip()} — {title.strip()}"


def _match_key(artist: str, title: str) -> tuple[str, str]:
    return versions.first_artist(artist), versions.fold(re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title))


def load() -> dict[str, Any]:
    f = wanted_path()
    return json.loads(f.read_text()) if f.is_file() else {"items": {}}


def save(state: dict[str, Any]) -> None:
    f = wanted_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(f)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── Wanted list ──────────────────────────────────────────────────────────────

def add(tracks: Iterable[dict[str, Any]], source: str) -> dict[str, Any]:
    state = load()
    added = skipped = 0
    for t in tracks:
        k = key_of(t["artist"], t["title"])
        if k in state["items"]:
            skipped += 1
            continue
        state["items"][k] = {"artist": t["artist"].strip(), "title": t["title"].strip(), "album": t.get("album") or "",
                             "source": source, "added": _now(), "status": "wanted", "options": [], "chosen": None}
        added += 1
    save(state)
    return {"added": added, "already_listed": skipped, "total": len(state["items"])}


def view(status: str = "", limit: int = 50) -> dict[str, Any]:
    items = load()["items"]
    counts = {s: 0 for s in STATUSES}
    for it in items.values():
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    rows = [{"key": k, "status": it["status"], "source": it["source"],
             "options": [{"n": i, **{f: o[f] for f in ("username", "file", "quality", "size_mb", "score")}}
                         for i, o in enumerate(it["options"])] if it["status"] == "found" else len(it["options"]),
             **({"note": it["note"]} if it.get("note") else {})}
            for k, it in items.items() if not status or it["status"] == status]
    return {"counts": counts, "status_filter": status or "all", "items": rows[:max(1, min(int(limit), 500))]}


def remove(keys: list[str]) -> dict[str, Any]:
    state = load()
    gone = [k for k in keys if state["items"].pop(k, None) is not None]
    save(state)
    return {"removed": gone}


# ── Search (read-only on Soulseek) ───────────────────────────────────────────

def search(limit: int = 5, keys: list[str] | None = None, client: Any = None) -> dict[str, Any]:
    """Search Soulseek for `wanted` items (about 15-30 s each). Stores up to 4 ranked options per item."""
    state = load()
    todo = [k for k, it in state["items"].items() if it["status"] == "wanted" and (not keys or k in keys)]
    done, stopped = [], None
    for k in todo[:max(1, min(int(limit), 25))]:
        it = state["items"][k]
        try:
            res = toolkit.soulseek_search(it["artist"], it["title"], it["album"], max_queries=2, client=client)
        except toolkit.ToolkitError:
            raise
        except Exception as exc:
            # slskd/Soulseek refusing searches (409, errors) usually means throttling: stop, try later.
            stopped = f"stopped at {k}: {str(exc)[:160]}"
            it["note"] = "search failed, will retry"
            save(state)
            break
        it.pop("note", None)
        it["searched"] = _now()
        if res["already_in_library"]:
            it["status"] = "owned"
        elif res["options"]:
            it["status"], it["options"], it["chosen"] = "found", res["options"], 0
        else:
            it["status"] = "not_found"
        done.append({"key": k, "status": it["status"], "best": res["options"][0]["quality"] if res["options"] else None})
        save(state)          # keep progress if a later search fails
    return {"searched": done, "still_wanted": len(todo) - len(done),
            **({"stopped": stopped, "hint": "Soulseek may be throttling searches; the nightly run will try again"}
               if stopped else {})}


# ── Queue / refresh / retry (writes: queues transfers in slskd) ─────────────

def queue(keys: list[str], option: int = 0, client: Any = None) -> dict[str, Any]:
    state = load()
    out = []
    for k in keys:
        it = state["items"].get(k)
        if not it or it["status"] not in ("found", "failed") or not it["options"]:
            out.append({"key": k, "queued": False, "why": f"status is {it['status'] if it else 'not listed'}"})
            continue
        n = option if it["status"] == "found" else (it["chosen"] or 0)
        if n >= len(it["options"]):
            out.append({"key": k, "queued": False, "why": "no such option"})
            continue
        # A peer that went offline since the search can't be reached: fall through to the next backup.
        unreachable = []
        for m in range(n, len(it["options"])):
            o = it["options"][m]
            try:
                toolkit.soulseek_download(o["username"], o["remote_path"], o["size_bytes"], client=client)
            except toolkit.ToolkitError:
                raise
            except Exception as exc:
                unreachable.append({"username": o["username"], "error": str(exc)[:160]})
                continue
            it.update(status="queued", chosen=m, queued=_now())
            out.append({"key": k, "queued": True, "from": o["username"], "file": o["file"], "quality": o["quality"],
                        **({"skipped_unreachable": unreachable} if unreachable else {})})
            break
        else:
            out.append({"key": k, "queued": False, "why": "every option's peer was unreachable",
                        "unreachable": unreachable})
    save(state)
    return {"results": out}


def _transfer_index(client: Any) -> dict[tuple[str, str], dict[str, Any]]:
    client, _ = toolkit._client(client)
    idx = {}
    for user in client.transfers.get_all_downloads() or []:
        for d in user.get("directories", []):
            for f in d.get("files", []):
                idx[(f.get("username", user.get("username")), f.get("filename"))] = f
    return idx


def refresh(retry: bool = False, client: Any = None) -> dict[str, Any]:
    """Update queued items from slskd. With retry=True, a failed item moves to its next backup option."""
    state = load()
    transfers = _transfer_index(client)
    changes = []
    for k, it in state["items"].items():
        if it["status"] not in ("queued", "failed") or it["chosen"] is None:
            continue
        o = it["options"][it["chosen"]]
        t = transfers.get((o["username"], o["remote_path"]))
        st = (t or {}).get("state", "")
        if "Succeeded" in st:
            it["status"] = "downloaded"
            changes.append({"key": k, "now": "downloaded"})
        elif any(s in st for s in ("Errored", "Rejected", "TimedOut", "Cancelled", "Failed")) or it["status"] == "failed":
            if retry and it["chosen"] + 1 < len(it["options"]):
                it["chosen"] += 1
                nxt = it["options"][it["chosen"]]
                toolkit.soulseek_download(nxt["username"], nxt["remote_path"], nxt["size_bytes"], client=client)
                it.update(status="queued", queued=_now())
                changes.append({"key": k, "now": "re-queued", "from": nxt["username"], "after": st or "failed"})
            elif it["status"] != "failed":
                it["status"], it["note"] = "failed", st
                changes.append({"key": k, "now": "failed", "why": st,
                                "backups_left": len(it["options"]) - it["chosen"] - 1})
    save(state)
    return {"changes": changes, "counts": view(limit=1)["counts"]}


def retry_legacy(dry_run: bool = True, stalled_hours: float = 24, client: Any = None) -> dict[str, Any]:
    """Run the DJ's own retry logic (search_and_download.py --retry-failed) over its progress file."""
    client, sd = toolkit._client(client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sd.retry_failed(client, stalled_hours, dry_run)
    return {"dry_run": dry_run, "report": [l.strip() for l in buf.getvalue().splitlines() if l.strip()]}


# ── Ingest into DJ Library (writes: copies files) ────────────────────────────

def _sanitize(name: str) -> str:   # same rules as the DJ's ingest.py
    name = name.strip().replace("/", "_").replace("\\", "_").replace(":", " -")
    return re.sub(r'[<>"|?*]', "_", name).strip(". ") or "Unknown"


def _unique(dest: Path) -> Path:
    i, cand = 1, dest
    while cand.exists():
        cand = dest.parent / f"{dest.stem}_{i}{dest.suffix}"
        i += 1
    return cand


def ingest(folder: str = "", dry_run: bool = True, include_unexpected: bool = False) -> dict[str, Any]:
    """Copy approved downloads into DJ Library/Artist/Album/. Approved = good bitrate, not already owned, and
    on your wanted list (APR's or missing_tracks.txt); include_unexpected=True also takes other good files.
    Originals stay in the downloads folder (slskd keeps sharing them). Nothing is deleted."""
    src = Path(folder).expanduser() if folder else Path.home() / "Music/slskd/downloads"
    report = toolkit.intake_check(str(src))
    state = load()
    open_items = {k: it for k, it in state["items"].items() if it["status"] in ("queued", "downloaded", "found", "wanted")}
    # Strongest link: the exact file we queued for an item.
    by_file = {}
    for k, it in open_items.items():
        if it.get("chosen") is not None and it.get("options"):
            name = it["options"][it["chosen"]]["remote_path"].replace("\\", "/").rsplit("/", 1)[-1]
            by_file[name.lower()] = k

    def match(artist: str, title: str, filename: str) -> str | None:
        if filename.lower() in by_file:
            return by_file[filename.lower()]
        a, t = _match_key(artist, title)
        for k, it in open_items.items():
            wa, wt = _match_key(it["artist"], it["title"])
            if wt == t and wa and a and (wa in a or a in wa):      # "DJ Unk" vs "Unk"
                return k
        return None

    dest_root = library_dest()
    plan, skipped = [], []
    for t in report["tracks"]:
        source = src / t["file"]
        apr_key = match(t["artist"], t["title"], source.name)
        ok_status = t["status"] == "approved" or (t["status"] == "unexpected" and (apr_key or include_unexpected))
        if not ok_status:
            skipped.append({"file": t["file"], "why": t["status"],
                            **({"have": t["possible_duplicate"]} if t["possible_duplicate"] else {})})
            continue
        artist = _sanitize(t["artist"] or source.parent.parent.name)
        album = _sanitize(t["album"] or source.parent.name)
        target = dest_root / artist / album / source.name
        if target.exists() and target.stat().st_size == source.stat().st_size:
            skipped.append({"file": t["file"], "why": "already ingested", "have": str(target.relative_to(dest_root.parent))})
            continue
        dest = _unique(target)
        plan.append({"file": t["file"], "to": str(dest.relative_to(dest_root.parent)), "apr_key": apr_key,
                     "_src": source, "_dest": dest})
    if not dry_run:
        with open(ingest_log(), "a", encoding="utf-8") as log:
            log.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] === APR ingest started: {src} ===\n")
            for p in plan:
                p["_dest"].parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p["_src"], p["_dest"])
                log.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ADDED: {p['_src']}  →  {p['_dest']}\n")
                if p["apr_key"] in state["items"]:
                    state["items"][p["apr_key"]].update(status="ingested", ingested=_now(), path=str(p["_dest"]))
        save(state)
    return {"dry_run": dry_run, "from": str(src), "to": str(dest_root), "counts": report["counts"],
            "ingest": [{k: v for k, v in p.items() if not k.startswith("_")} for p in plan],
            "skipped": skipped[:100], "skipped_total": len(skipped),
            "next": "Serato picks new files up when DJ Library is in its watched/added folders; otherwise drag them in."}
