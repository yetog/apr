"""Read-only adapters over the DJ's own local Python scripts.

The scripts live outside this repository (set ``APR_DJ_TOOLS_DIR``). They are
loaded on demand and only their read-only helpers are called: nothing here
moves, deletes, downloads or writes report files. Anything the scripts print is
sent to stderr so it can never corrupt the MCP stdio stream.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

_modules: dict[str, ModuleType] = {}


class ToolkitError(RuntimeError):
    """A clear, user-facing reason the toolkit cannot run."""


def tools_dir() -> Path:
    raw = os.environ.get("APR_DJ_TOOLS_DIR", "").strip()
    if not raw:
        raise ToolkitError("APR_DJ_TOOLS_DIR is not set. Point it at the folder holding your DJ scripts.")
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise ToolkitError(f"APR_DJ_TOOLS_DIR does not exist: {path}")
    return path


def _quiet(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run fn with stdout redirected to stderr (MCP owns stdout)."""
    with contextlib.redirect_stdout(sys.stderr):
        return fn(*args, **kwargs)


def load_script(name: str) -> ModuleType:
    """Import <tools_dir>/<name>.py once, without running its CLI."""
    if name in _modules:
        return _modules[name]
    path = tools_dir() / f"{name}.py"
    if not path.is_file():
        raise ToolkitError(f"Script not found: {path.name} in APR_DJ_TOOLS_DIR")
    spec = importlib.util.spec_from_file_location(f"apr_user_{name}", path)
    if spec is None or spec.loader is None:
        raise ToolkitError(f"Could not load {path.name}")
    module = importlib.util.module_from_spec(spec)
    try:
        _quiet(spec.loader.exec_module, module)
    except ModuleNotFoundError as exc:
        raise ToolkitError(f"{path.name} needs the '{exc.name}' package. Install with: pip install -e '.[toolkit]'") from exc
    _modules[name] = module
    return module


def reset_cache() -> None:
    _modules.clear()


def _checked_dir(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise ToolkitError(f"Not a folder (or drive not mounted): {path}")
    return path.resolve()


# ── 1. Duplicate scan ────────────────────────────────────────────────────────

def scan_duplicates(roots: list[str], max_groups: int = 50) -> dict[str, Any]:
    """Find exact copies and same-song duplicates. Never changes any file."""
    if not roots:
        raise ToolkitError("Give at least one folder or drive to scan.")
    folders = [str(_checked_dir(r)) for r in roots]
    fd = load_script("find_duplicates")
    files = _quiet(fd.scan, folders)
    groups = _quiet(fd.group_duplicates, files)

    def wasted(g: list[dict]) -> int:
        keep = max(g, key=fd.quality_rank)
        return sum(f["size"] for f in g if f is not keep)

    groups.sort(key=lambda kg: wasted(kg[1]), reverse=True)
    max_groups = max(1, min(int(max_groups), 500))
    out = []
    for kind, g in groups[:max_groups]:
        keep = max(g, key=fd.quality_rank)
        out.append({
            "kind": kind,
            "where": fd.where(g),
            "reclaimable_mb": round(wasted(g) / 1e6, 1),
            "files": [{
                "keep": f is keep,
                "drive": f["drive"],
                "path": f["rel"],
                "artist": f["artist"],
                "title": f["title"],
                "format": f["fmt"],
                "bitrate_kbps": f["bitrate"],
                "length_s": f["length"],
                "size_mb": round(f["size"] / 1e6, 1),
            } for f in sorted(g, key=fd.quality_rank, reverse=True)],
        })
    return {
        "read_only": True,
        "roots": folders,
        "files_scanned": len(files),
        "duplicate_groups": len(groups),
        "extra_copies": sum(len(g) - 1 for _, g in groups),
        "reclaimable_gb": round(sum(wasted(g) for _, g in groups) / 1e9, 2),
        "groups_returned": len(out),
        "groups": out,
    }


# ── 2. Intake check ──────────────────────────────────────────────────────────

def intake_check(folder: str, use_wanted_list: bool = True, min_bitrate: int | None = None) -> dict[str, Any]:
    """Grade new downloads (quality, already owned, wanted) without writing intake_report.json."""
    root = _checked_dir(folder)
    ic = load_script("intake_check")
    min_bitrate = int(min_bitrate if min_bitrate is not None else ic.MIN_BITRATE)

    lib_index = _quiet(ic.build_library_index)
    lib_norms = list(lib_index)
    wanted = ic.load_missing_tracks(Path(ic.DEFAULT_MISSING)) if use_wanted_list else []
    wanted_norms = [t["norm"] for t in wanted]

    audio = sorted(p for p in root.rglob("*")
                   if p.is_file() and p.suffix.lower() in ic.AUDIO_EXTS and not p.name.startswith("._"))
    counts = {"approved": 0, "duplicate": 0, "low_quality": 0, "unexpected": 0}
    tracks = []
    for fp in audio:
        info = _quiet(ic.get_audio_info, fp)
        bitrate = info.get("bitrate", 0)
        title = (info.get("title") or fp.stem)
        artist = info.get("artist") or fp.parent.parent.name
        album = info.get("album") or fp.parent.name
        title = re.sub(r"^\d+\s+", "", title).strip()   # same as intake_check.py

        dup_key, dup_score = ic.fuzzy_match(ic.normalize(title), lib_norms, threshold=0.86)
        if wanted_norms:
            want_key, _ = ic.fuzzy_match(ic.normalize(f"{artist} {title}"), wanted_norms, threshold=0.72)
            is_wanted = want_key is not None
        else:
            is_wanted = True

        if bitrate < min_bitrate:
            status = "low_quality"
        elif dup_key is not None:
            status = "duplicate"
        elif wanted_norms and not is_wanted:
            status = "unexpected"
        else:
            status = "approved"
        counts[status] += 1

        dup_path = ""
        if dup_key:
            full = Path(lib_index[dup_key])
            dup_path = full.name
            for lib in getattr(ic, "OWNED_ROOTS", [ic.LIBRARY_ROOT]):
                if full.is_relative_to(Path(lib)):
                    dup_path = str(Path(Path(lib).name) / full.relative_to(Path(lib)))
                    break
        tracks.append({
            "file": str(fp.relative_to(root)),
            "status": status,
            "bitrate_kbps": bitrate,
            "artist": artist,
            "title": title,
            "album": album,
            "possible_duplicate": dup_path,
            "duplicate_score": round(dup_score, 3),
            "on_wanted_list": is_wanted if wanted_norms else None,
        })
    return {
        "read_only": True,
        "folder": str(root),
        "library_files_indexed": len(lib_index),
        "wanted_list_tracks": len(wanted),
        "min_bitrate_kbps": min_bitrate,
        "counts": counts,
        "tracks": tracks,
    }


# ── 3. Soulseek search (dry run) ─────────────────────────────────────────────

def _slskd_key(sd: ModuleType) -> tuple[str, str]:
    env = os.environ.get("SLSKD_API_KEY", "").strip()
    if env:
        return env, "env"
    key_file = Path.home() / ".apr-dj" / "slskd_api_key"
    if key_file.is_file():
        return key_file.read_text(encoding="utf-8").strip(), "file"
    key = getattr(sd, "API_KEY", "")
    if key:
        return key, "script (move it to SLSKD_API_KEY or ~/.apr-dj/slskd_api_key)"
    raise ToolkitError("No slskd API key. Set SLSKD_API_KEY or create ~/.apr-dj/slskd_api_key.")


def soulseek_search(artist: str, title: str, album: str = "", max_queries: int = 2,
                    max_options: int = 4, client: Any = None) -> dict[str, Any]:
    """Search Soulseek through local slskd and rank files with the DJ's own rules. Never queues a download."""
    if not artist.strip() or not title.strip():
        raise ToolkitError("Both artist and title are needed.")
    sd = load_script("search_and_download")
    key_source = "injected"
    if client is None:
        key, key_source = _slskd_key(sd)
        client = sd.slskd_api.SlskdClient(sd.SLSKD_URL, api_key=key)
    ensure_online(client)

    owned = bool(_quiet(sd.owned_in_library, artist, title))
    queries = sd.build_queries(artist, title, album)
    budget = max(1, min(int(max_queries), 4))
    tried: list[dict[str, Any]] = []
    options: list[dict] = []
    while queries and len(tried) < budget:
        q = queries.pop(0)
        results = _quiet(sd.run_search, client, q)
        options = sd.pick_options(results, artist, title)
        tried.append({"query": q, "peers_responded": len(results), "matches": len(options)})
        if options:
            break
        if not results and "*" not in q and sd.wildcard(q) != q:
            queries.insert(0, sd.wildcard(q))   # big artists are filtered server-side

    def show(o: dict) -> dict[str, Any]:
        f = o["file"]
        parts = o["path"].split("/")
        return {
            "username": o["username"],
            "file": "/".join(parts[-2:]),
            "quality": o["label"],
            "size_mb": round((f.get("size") or 0) / 1e6, 1),
            "length_s": f.get("length"),
            "score": o["score"],
            # what soulseek_download needs, exactly as the peer shared it
            "remote_path": f.get("filename", o["path"]),
            "size_bytes": f.get("size") or 0,
        }

    return {
        "read_only": True,
        "download_queued": False,
        "already_in_library": owned,
        "api_key_source": key_source,
        "queries": tried,
        "options": [show(o) for o in options[:max(1, min(int(max_options), 10))]],
    }


# ── 4. Soulseek downloads (writes: queues a transfer in slskd) ───────────────

def _client(client: Any = None) -> tuple[Any, ModuleType]:
    sd = load_script("search_and_download")
    if client is None:
        key, _ = _slskd_key(sd)
        client = sd.slskd_api.SlskdClient(sd.SLSKD_URL, api_key=key)
    return client, sd


class SlskdOffline(ToolkitError):
    """slskd is up but not logged in to the Soulseek network."""


OFFLINE_HINT = ("slskd isn't logged in to Soulseek right now (state: {state}). Common causes: the same username "
                "is logged in elsewhere (SoulseekQt, a phone app, another computer) and kicked it off, or slskd is "
                "reconnecting. Try again in a minute; see slskd_status.")


def slskd_status(client: Any = None) -> dict[str, Any]:
    client, _ = _client(client)
    server = client.server.state()
    try:
        version = client.application.state().get("version", {})
    except Exception:
        version = {}
    return {"logged_in": bool(server.get("isLoggedIn")), "state": server.get("state"),
            "version": version.get("current"), "latest": version.get("latest"),
            "update_available": version.get("isUpdateAvailable")}


def ensure_online(client: Any) -> None:
    """Refuse early with a clear reason instead of timing out against a disconnected slskd."""
    server_api = getattr(client, "server", None)
    if server_api is None or not hasattr(server_api, "state"):
        return                                   # test doubles / older clients
    state = server_api.state()
    if not state.get("isLoggedIn"):
        raise SlskdOffline(OFFLINE_HINT.format(state=state.get("state")))


def soulseek_download(username: str, remote_path: str, size_bytes: int, client: Any = None) -> dict[str, Any]:
    """Queue ONE file chosen from soulseek_search results. Lands in slskd's downloads folder;
    nothing enters the library until it passes intake_check and is ingested."""
    client, sd = _client(client)
    ensure_online(client)
    ext = Path(remote_path.replace("\\", "/")).suffix.lower()
    if ext not in sd.LOSSLESS_EXTS | sd.LOSSY_EXTS:
        raise ToolkitError(f"Not an audio file: {remote_path}")
    if not username.strip() or int(size_bytes) <= 0:
        raise ToolkitError("username and size_bytes (from soulseek_search) are required")
    _quiet(client.transfers.enqueue, username, [{"filename": remote_path, "size": int(size_bytes)}])
    return {"queued": True, "username": username, "file": "/".join(remote_path.replace("\\", "/").split("/")[-2:]),
            "size_mb": round(int(size_bytes) / 1e6, 1),
            "next": "check soulseek_downloads, then intake_check on the slskd downloads folder"}


def soulseek_downloads(state: str = "active", limit: int = 30, client: Any = None) -> dict[str, Any]:
    """Transfers in slskd: active (queued/in progress), completed, failed, or all."""
    client, sd = _client(client)
    groups = {"active": ("Queued", "Initializing", "InProgress", "Requested"),
              "completed": ("Succeeded",), "failed": sd.FAILED_STATES, "all": ("",)}
    if state not in groups:
        raise ToolkitError(f"state must be one of: {', '.join(groups)}")
    rows, counts = [], {"active": 0, "completed": 0, "failed": 0}
    for user in _quiet(client.transfers.get_all_downloads) or []:
        for d in user.get("directories", []):
            for f in d.get("files", []):
                st = f.get("state", "")
                for k in ("active", "completed", "failed"):
                    if any(s in st for s in groups[k]):
                        counts[k] += 1
                        break
                if any(s in st for s in groups[state]):
                    rows.append({"username": f.get("username", user.get("username")),
                                 "file": "/".join(str(f.get("filename", "")).replace("\\", "/").split("/")[-2:]),
                                 "state": st, "percent": round(f.get("percentComplete") or 0),
                                 "size_mb": round((f.get("size") or 0) / 1e6, 1),
                                 "requested": f.get("requestedAt") or f.get("enqueuedAt")})
    rows.sort(key=lambda r: r["requested"] or "", reverse=True)
    return {"counts": counts, "state": state, "transfers": rows[:max(1, min(int(limit), 200))]}
