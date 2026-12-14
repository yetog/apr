"""MCP entrypoint. The audio index is shared with the APR loopback API."""
from collections import Counter

from mcp.server import MCPServer

from . import (__version__, analysis, cue_review, cue_writer, cues, loop, mashup, matching, playlists, prep, serato,
               streaming, toolkit, versions)
from . import serato_insight as insight_mod
from .library import get_track_features as lookup, list_tracks as search, track_count

mcp = MCPServer("APR DJ Copilot")

CAPABILITIES = ["list_tracks", "get_track_features", "scan_duplicates", "intake_check", "soulseek_search",
                "soulseek_download", "soulseek_downloads", "link_versions", "analyze_structure",
                "propose_hot_cues", "harmonic_neighbors", "key_report", "mashup_candidates", "render_mashup",
                "prep_report", "spotify_playlists", "spotify_missing", "wanted_list", "wanted_add",
                "wanted_add_clean_versions", "wanted_search", "wanted_queue", "wanted_refresh",
                "soulseek_retry_failed", "ingest_downloads", "slskd_status", "write_hot_cues", "undo_hot_cues", "review_cues",
                "apply_cue_suggestions", "serato_insight", "scan_serato_insight", "make_playlist"]
# Serato's database is never modified, and no music file is deleted or has its audio changed. These are the only
# tools that write:
WRITES = {"write_hot_cues (dry_run=false)": "adds hot cues to EMPTY pads in an MP3's Serato tag (original tag backed "
                                            "up to ~/.apr-dj/cue-backups; undo_hot_cues restores it)",
          "apply_cue_suggestions (dry_run=false)": "the picked suggestions only: adds cues to free pads, nudges or "
                                                   "reuses a pad you chose (same backup + undo_hot_cues)",
          "make_playlist (dry_run=false)": "an .m3u file in ~/.apr-dj/playlists (drag it into Serato to make a crate)",
          "scan_serato_insight": "its cache, ~/.apr-dj/serato-insight.json",
          "soulseek_download / wanted_queue / wanted_refresh(retry)": "queue downloads in slskd",
          "ingest_downloads (dry_run=false)": "copies new files into ~/Music/DJ Library",
          "soulseek_retry_failed (dry_run=false)": "re-queues failed downloads from backups",
          "render_mashup": "new WAV in ~/.apr-dj/renders",
          "wanted_* / spotify_missing(add_to_wanted)": "~/.apr-dj/wanted.json",
          "prep_report (run=true)": "report files in ~/.apr-dj/reports"}


def _safe(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs)
    except toolkit.ToolkitError as exc:
        return {"error": "toolkit_unavailable", "detail": str(exc)}


@mcp.tool()
def health_check() -> dict:
    """Check local DJ Copilot status and read-only capabilities."""
    return {"name": "APR DJ Copilot", "version": __version__, "track_count": track_count(),
            "capabilities": CAPABILITIES,
            # read_only = Serato's database and the audio are never modified; WRITES lists every exception
            # (write_hot_cues edits an MP3's Serato cue tag, only when asked, with a backup)
            "read_only": True, "library_read_only": False, "writes": WRITES}


@mcp.tool()
def list_tracks(query: str = "", limit: int = 30) -> list[dict]:
    """Search indexed tracks by title, artist or album. Returns metadata only."""
    return search(query=query, limit=limit)


@mcp.tool()
def get_track_features(track_id: str) -> dict:
    """Look up indexed metadata. BPM/key may be null until analysis is added."""
    return lookup(track_id) or {"error": "track_not_found", "track_id": track_id}


@mcp.tool()
def scan_duplicates(roots: list[str], max_groups: int = 50) -> dict:
    """Read-only duplicate scan of music folders or drives: exact copies and the same song in
    different files. Marks the best-quality copy to keep. Never moves or deletes anything."""
    return _safe(toolkit.scan_duplicates, roots, max_groups)


@mcp.tool()
def intake_check(folder: str, use_wanted_list: bool = True, min_bitrate: int | None = None) -> dict:
    """Grade a folder of new downloads before ingest: bitrate, already in the library, and on the
    wanted list. Read-only: does not write intake_report.json or move files."""
    return _safe(toolkit.intake_check, folder, use_wanted_list, min_bitrate)


@mcp.tool()
def soulseek_search(artist: str, title: str, album: str = "", max_queries: int = 2) -> dict:
    """Dry-run Soulseek search through local slskd, ranked by the DJ's own quality and match rules.
    Never queues a download. Each query takes about 15-30 seconds."""
    return _safe(toolkit.soulseek_search, artist, title, album, max_queries)


@mcp.tool()
def link_versions(query: str = "", only: str = "", limit: int = 30) -> dict:
    """Group the Serato library's versions of each song: original, clean, dirty, intro, instrumental,
    acapella, remix, edit. Filter with query (artist or song) and only = instrumental | acapella | intro |
    clean_and_dirty | dirty_only. Reads a snapshot of the Serato library; never writes to it."""
    try:
        con = serato.snapshot()
        try:
            return versions.link_versions(serato.local_tracks(con), query, only, limit)
        finally:
            con.close()
    except (serato.SeratoError, ValueError) as exc:
        return {"error": "link_versions_failed", "detail": str(exc)}


class _InputError(ValueError):
    pass


def _resolve_path(serato_track_id: int | None, path: str = "") -> str:
    if serato_track_id is None:
        if not path:
            raise _InputError("Give serato_track_id or path")
        return path
    con = serato.snapshot()
    try:
        info = serato.track_info(con, int(serato_track_id))
    finally:
        con.close()
    if info is None:
        raise _InputError(f"Serato track {serato_track_id} not found")
    if not info["path"]:
        raise _InputError(f"Serato track {serato_track_id} is streaming or its drive isn't connected")
    return info["path"]


def _analyze(serato_track_id: int | None, path: str = "", keep_stems: bool = False,
             phrase_bars: int = 8) -> dict:
    """Resolve a Serato id or path and return the full analysis (including _raw)."""
    target, info = path, None
    if serato_track_id is not None:
        con = serato.snapshot()
        try:
            info = serato.track_info(con, int(serato_track_id))
        finally:
            con.close()
        if info is None:
            raise _InputError(f"Serato track {serato_track_id} not found")
        if not info["path"]:
            raise _InputError(f"Serato track {serato_track_id} is streaming or its drive isn't connected")
        target = info["path"]
    if not target:
        raise _InputError("Give serato_track_id or path")
    result = analysis.analyze_file(target, keep_stems=keep_stems, phrase_bars=phrase_bars)
    if info:
        result["serato"] = {k: info[k] for k in ("id", "artist", "title", "bpm", "key")}
        p = versions.parse_title(info["title"] or "", info["artist"] or "")
        result["serato"]["version"] = versions.version_label(p)
        result["_kind"] = p["kind"]
    return result


AUDIO_ERRORS = (analysis.AnalysisError, serato.SeratoError, _InputError)


def _library_tracks() -> list[dict]:
    con = serato.snapshot()
    try:
        return serato.local_tracks(con)
    finally:
        con.close()


@mcp.tool()
def analyze_structure(serato_track_id: int | None = None, path: str = "", phrase_bars: int = 8,
                      keep_stems: bool = False) -> dict:
    """BPM, bars, labelled sections (intro, verse, chorus, bridge, outro) with energy 1-10, DJ phrase
    starts, first vocal bar and a track energy estimate, for one track by Serato track id (from
    link_versions) or file path. First run takes 2-4 minutes per track; results are cached.
    keep_stems=True also saves vocals/drums/bass/other WAVs for mashups. The source file is only read."""
    try:
        return analysis.public(_analyze(serato_track_id, path, keep_stems, phrase_bars))
    except AUDIO_ERRORS as exc:
        return {"error": "analysis_failed", "detail": str(exc)}


@mcp.tool()
def propose_hot_cues(serato_track_id: int | None = None, path: str = "") -> dict:
    """Propose up to 8 hot cues on real downbeats (default pads: 1 Start, 2 Vocal in, 3 First hook,
    4 Verse 2, 5 Breakdown, 6 Last hook, 7 Outro, 8 Last 16; change in ~/.apr-dj/cue_layout.json).
    Proposals only (times as decoded); write_hot_cues puts them on empty pads. Runs analysis first if needed."""
    try:
        a = _analyze(serato_track_id, path)
        return {"read_only": True, "file": a["file"], "serato": a.get("serato"), "bpm": a["bpm"],
                "shape": a["shape"], "pads": cues.propose(a, a["_raw"]["downbeats"])}
    except (*AUDIO_ERRORS, ValueError) as exc:
        return {"error": "cue_proposal_failed", "detail": str(exc)}


@mcp.tool()
def write_hot_cues(serato_track_id: int | None = None, path: str = "", dry_run: bool = True,
                   mode: str = "fill_empty", source: str = "analysis") -> dict:
    """Put the proposed hot cues (see propose_hot_cues) on a track's EMPTY pads, where Serato reads them (the MP3's
    Serato Markers2 tag). dry_run=true (default) only shows the plan: which pads get written, kept or skipped.
    Pads you set are never changed; a proposal within a beat of one of your cues is skipped; mode="untouched_only"
    skips any track that already has a cue. The original tag is backed up first: undo_hot_cues puts it back.
    Warns when Serato's beatgrid sits off the beat. MP3 only. Reload the track in Serato to see new pads.
    source="serato" uses Serato's own analysis instead (see serato_insight): instant, made for house/techno
    (Start, Mix in, Breakdown, Drop, Breakdown 2, Drop 2, Outro, Last 16, snapped to Serato's grid)."""
    if source == "serato":
        try:
            target = _resolve_path(serato_track_id, path)
            x = insight_mod.insight(target)
            off = cue_writer.decoder_offset_ms(target) / 1000  # plan() adds it back; these are already Serato time
            props = [{**c, "time": c["time"] - off} for c in x["cue_proposals"]]
            pl = cue_writer.plan(target, props, x["bpm"], None, mode=mode, duration=x["duration"])
            pl["shape"], pl["curve"] = x["shape"], x["curve"]
            if dry_run:
                return {"dry_run": True, **pl}
            return {"dry_run": False, **pl, "result": cue_writer.write(pl)}
        except (insight_mod.InsightError, cue_writer.CueWriteError, ValueError, _InputError) as exc:
            return {"error": "cue_write_failed", "detail": str(exc)}
    if source != "analysis":
        return {"error": "bad_source", "detail": 'source is "analysis" or "serato"'}
    try:
        a = _analyze(serato_track_id, path)
        raw = a["_raw"]
        pl = cue_writer.plan(a["path"], cues.propose(a, raw["downbeats"]), a["bpm"], raw.get("beats"), mode=mode,
                             duration=raw.get("duration"))
        pl["serato"] = a.get("serato")
        if dry_run:
            return {"dry_run": True, **pl}
        return {"dry_run": False, **pl, "result": cue_writer.write(pl)}
    except (*AUDIO_ERRORS, cue_writer.CueWriteError, ValueError) as exc:
        return {"error": "cue_write_failed", "detail": str(exc)}


@mcp.tool()
def serato_insight(serato_track_id: int | None = None, path: str = "") -> dict:
    """What Serato's own analysis (saved in the MP3's tags) says about a track, instantly and read-only: an energy
    curve, overall level (level_pct = where it sits in your library, once scan_serato_insight has run), intro end,
    breakdowns and drops, outro, snapped to bars of Serato's beatgrid, and hot cue proposals for dance tracks.
    Breakdowns show clearly in house/techno; hip hop verses/hooks don't show (analyze_structure finds those)."""
    try:
        x = insight_mod.insight(_resolve_path(serato_track_id, path))
        lib = insight_mod.load().get(x["path"])
        if lib and "level_pct" in lib:
            x["level_pct"] = lib["level_pct"]
        return x
    except (insight_mod.InsightError, _InputError) as exc:
        return {"error": "insight_failed", "detail": str(exc)}


@mcp.tool()
def scan_serato_insight(folder: str = "", genre: str = "", time_budget_s: int = 240) -> dict:
    """Read Serato's analysis for every MP3 in the library (or those whose folder/genre contains the text given) into
    ~/.apr-dj/serato-insight.json: energy level, shape (breakdowns), intro/outro. Cached: re-runs only read new or
    changed files. The whole library takes about a minute. Then returns counts by shape."""
    con = serato.snapshot()
    try:
        tracks = playlists.library_tracks(con)
    finally:
        con.close()
    if folder:
        tracks = [t for t in tracks if folder.lower() in (t.get("path") or "").lower()]
    if genre:
        tracks = [t for t in tracks if genre.lower() in (t.get("genre") or "").lower()]
    res = insight_mod.scan(tracks, time_budget_s=time_budget_s)
    cache = insight_mod.load()
    picked = [cache[t["path"]] for t in tracks if t.get("path") in cache and "level" in cache[t["path"]]]
    res["shapes"] = dict(Counter(v["shape"] for v in picked).most_common())
    res["tracks_in_selection"] = len(picked)
    return res


@mcp.tool()
def make_playlist(name: str, colors: str = "", bpm_min: float | None = None, bpm_max: float | None = None,
                  genres: str = "", keys: str = "", folder: str = "", min_level_pct: int | None = None,
                  max_level_pct: int | None = None, order: str = "bpm", limit: int = 100, dry_run: bool = True,
                  overwrite: bool = False) -> dict:
    """Build a playlist from your library and save it as an .m3u you drag into Serato's crate panel (it becomes a
    crate). Filters: colors ("pink,red"), BPM range, genres ("house,techno": text in the genre tag), Camelot keys
    ("8A,9A"), folder text, and energy level percentile from Serato's analysis (needs scan_serato_insight).
    order: bpm | energy | camelot. dry_run=true (default) only lists it. Serato's database is never touched."""
    split = lambda s: [x.strip() for x in s.split(",") if x.strip()]  # noqa: E731
    con = serato.snapshot()
    try:
        tracks = playlists.library_tracks(con)
    finally:
        con.close()
    cache = insight_mod.load()
    for t in tracks:
        x = cache.get(t.get("path") or "")
        if x and "level_pct" in x:
            t["energy"], t["shape"] = x["level_pct"], x["shape"]
    if folder:
        tracks = [t for t in tracks if folder.lower() in (t.get("path") or "").lower()]
    if min_level_pct is not None or max_level_pct is not None:
        lo, hi = min_level_pct or 0, 100 if max_level_pct is None else max_level_pct
        tracks = [t for t in tracks if t.get("energy") is not None and lo <= t["energy"] <= hi]
    try:
        bpm = (bpm_min or 0, bpm_max or 999) if bpm_min or bpm_max else None
        picked = playlists.build(tracks, colors=split(colors) or None, bpm=bpm, genres=split(genres) or None,
                                 keys=split(keys) or None, order=order, limit=limit)
    except playlists.PlaylistError as exc:
        return {"error": "playlist_failed", "detail": str(exc)}
    rows = [{k: t.get(k) for k in ("artist", "title", "bpm", "camelot", "color_name", "energy")} for t in picked]
    if dry_run or not picked:
        return {"dry_run": True, "count": len(picked), "tracks": rows[:25],
                "note": "nothing matched" if not picked else "dry_run=false saves the .m3u"}
    try:
        f = playlists.write_m3u(name, picked, overwrite=overwrite)
    except playlists.PlaylistError as exc:
        return {"error": "playlist_failed", "detail": str(exc)}
    return {"dry_run": False, "count": len(picked), "file": str(f), "tracks": rows[:25],
            "next": "drag the .m3u from Finder onto Serato's crate panel"}


@mcp.tool()
def review_cues(serato_track_id: int | None = None, path: str = "") -> dict:
    """Review the hot cues already set on a track: each pad's bar, beat and section, whether it matches a detected
    moment, sits off the beat (or between beats, likely a pickup: left alone) or duplicates another pad. Then
    suggestions with ids: add a missing moment on a free pad, nudge a slightly-off pad onto the beat, or reuse a
    duplicate pad. Nothing is written; apply_cue_suggestions writes only the ids you pick. MP3 only."""
    try:
        a = _analyze(serato_track_id, path)
        r = cue_review.review(a, a["path"])
        r["serato"] = a.get("serato")
        return r
    except (*AUDIO_ERRORS, cue_writer.CueWriteError, ValueError) as exc:
        return {"error": "cue_review_failed", "detail": str(exc)}


@mcp.tool()
def apply_cue_suggestions(ids: str, serato_track_id: int | None = None, path: str = "", dry_run: bool = True) -> dict:
    """Write the review_cues suggestions you picked, by id (e.g. "s1,s3"; "adds" = every add). Re-runs the review
    first, so ids refer to the track as it is now; a pad you moved since is refused, never overwritten.
    dry_run=true (default) shows exactly what would change. Backup + undo_hot_cues as for write_hot_cues."""
    try:
        a = _analyze(serato_track_id, path)
        r = cue_review.review(a, a["path"])
        wanted = [i.strip() for i in ids.split(",") if i.strip()]
        if wanted == ["adds"]:
            wanted = [s["id"] for s in r["suggestions"] if s["kind"] == "add"]
        picked = [s for s in r["suggestions"] if s["id"] in wanted]
        if dry_run:
            unknown = sorted(set(wanted) - {s["id"] for s in picked})
            return {"dry_run": True, "file": r["file"], "would_apply": picked,
                    **({"unknown_ids": unknown} if unknown else {})}
        return {"dry_run": False, "file": r["file"], "result": cue_review.apply(r, wanted)}
    except (*AUDIO_ERRORS, cue_writer.CueWriteError, ValueError) as exc:
        return {"error": "apply_failed", "detail": str(exc)}


@mcp.tool()
def undo_hot_cues(serato_track_id: int | None = None, path: str = "") -> dict:
    """Restore a track's Serato cue tags to exactly what they were before write_hot_cues first changed them."""
    try:
        target = path
        if serato_track_id is not None:
            con = serato.snapshot()
            try:
                info = serato.track_info(con, int(serato_track_id))
            finally:
                con.close()
            target = (info or {}).get("path") or ""
        if not target:
            return {"error": "undo_failed", "detail": "Give serato_track_id (on a connected drive) or path"}
        return cue_writer.undo(target)
    except (serato.SeratoError, cue_writer.CueWriteError) as exc:
        return {"error": "undo_failed", "detail": str(exc)}


@mcp.tool()
def harmonic_neighbors(serato_track_id: int, bpm_tolerance_pct: float = 6.0, relations: str = "same,adjacent,relative,boost",
                       color: str = "", limit: int = 25) -> dict:
    """Tracks in the Serato library that mix out of this one: Camelot same key, adjacent (+/-1), relative
    (major/minor) or energy boost (+2), within bpm_tolerance_pct (half/double time allowed). Optional
    color filter (red, green, blue, cyan, pink). One version per song; acapellas/instrumentals skipped."""
    try:
        rel = tuple(r.strip() for r in relations.split(",") if r.strip())
        return matching.neighbors(_library_tracks(), int(serato_track_id), bpm_tolerance_pct, rel, color, limit)
    except (serato.SeratoError, ValueError) as exc:
        return {"error": "neighbors_failed", "detail": str(exc)}


@mcp.tool()
def key_report() -> dict:
    """How keys are stored across the Serato library: missing, unparseable, Camelot vs musical notation."""
    try:
        return matching.key_report(_library_tracks())
    except serato.SeratoError as exc:
        return {"error": "key_report_failed", "detail": str(exc)}


@mcp.tool()
def mashup_candidates(vocal_track_id: int, max_stretch_pct: float = 8.0, max_semitones: int = 1,
                      limit: int = 20) -> dict:
    """Instrumentals you own that this track's vocal could ride over: key-compatible after at most
    max_semitones of pitch shift and within max_stretch_pct of tempo. Also lists acapellas you own."""
    try:
        return matching.mashup_candidates(_library_tracks(), int(vocal_track_id), max_stretch_pct, max_semitones, limit)
    except (serato.SeratoError, ValueError) as exc:
        return {"error": "mashup_candidates_failed", "detail": str(exc)}


@mcp.tool()
def render_mashup(vocal_track_id: int, beat_track_id: int, vocal_bar: int | None = None,
                  beat_bar: int | None = None, bars: int = 16, pitch_semitones: int | None = None,
                  vocal_gain_db: float = 0.0) -> dict:
    """Rough-render a preview WAV: `bars` bars of vocal (default: from the first chorus) over `bars` bars
    of beat (default: first section after the intro). Uses the vocal stem (or the file itself if it is an
    acapella) and the drums+bass+other stems (or the file itself if it is an instrumental). Vocal is
    stretched to the beat bar-for-bar and pitch-shifted to a compatible key unless pitch_semitones is
    given. Writes only a new file in ~/.apr-dj/renders. First use of a track takes several minutes."""
    try:
        con = serato.snapshot()
        try:
            vinfo = serato.track_info(con, int(vocal_track_id))
            binfo = serato.track_info(con, int(beat_track_id))
        finally:
            con.close()
        if not vinfo or not binfo:
            return {"error": "track_not_found"}
        v_kind = versions.parse_title(vinfo["title"] or "", vinfo["artist"] or "")["kind"]
        b_kind = versions.parse_title(binfo["title"] or "", binfo["artist"] or "")["kind"]
        vocal = _analyze(vocal_track_id, keep_stems=v_kind != "acapella")
        beat = _analyze(beat_track_id, keep_stems=b_kind != "instrumental")
        result = mashup.render(vocal, beat, v_kind == "acapella", b_kind == "instrumental", vocal_bar, beat_bar,
                               bars, pitch_semitones, vinfo["key"], binfo["key"], vocal_gain_db)
        result["vocal"]["serato"] = f"{vinfo['artist']} - {vinfo['title']}"
        result["beat"]["serato"] = f"{binfo['artist']} - {binfo['title']}"
        if v_kind == "acapella":
            result["warnings"].append("Beat grid of an acapella file is less reliable (no drums to track)")
        return result
    except (*AUDIO_ERRORS, mashup.MashupError) as exc:
        return {"error": "render_failed", "detail": str(exc)}


@mcp.tool()
def soulseek_download(username: str, remote_path: str, size_bytes: int) -> dict:
    """Queue ONE file in slskd, using username, remote_path and size_bytes from a soulseek_search option.
    The file lands in the slskd downloads folder; run intake_check before anything enters the library.
    Ask the DJ before queueing."""
    return _safe(toolkit.soulseek_download, username, remote_path, size_bytes)


@mcp.tool()
def slskd_status() -> dict:
    """Is slskd logged in to Soulseek right now, and is an update available? Check this first when
    searches or downloads fail: the same username logged in elsewhere (e.g. SoulseekQt) kicks slskd off."""
    return _safe(toolkit.slskd_status)


@mcp.tool()
def soulseek_downloads(state: str = "active", limit: int = 30) -> dict:
    """slskd transfers by state: active (queued or downloading), completed, failed, or all."""
    return _safe(toolkit.soulseek_downloads, state, limit)


@mcp.tool()
def prep_report(run: bool = False) -> dict:
    """The daily prep report (new downloads, failed Soulseek transfers, library health, tracks analysed
    overnight with cue proposals). By default returns the latest saved report. run=true makes a fresh
    quick report now without overnight analysis."""
    if run:
        return prep.run(analyse_limit=0, search_limit=0)
    return prep.latest() or {"error": "no_report_yet", "detail": "Run `apr-dj prep` or schedule it nightly."}


# ── Spotify (via Serato's synced copy) and the Soulseek loop ────────────────

LOOP_ERRORS = (toolkit.ToolkitError, serato.SeratoError, ValueError, OSError)


def _loop(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs)
    except LOOP_ERRORS as exc:
        return {"error": f"{fn.__name__}_failed", "detail": str(exc)}


@mcp.tool()
def spotify_playlists() -> dict:
    """Spotify playlists as synced by Serato (no Spotify login needed), with track counts."""
    def run():
        con = serato.snapshot(streaming.spotify_db())
        try:
            pls = streaming.playlists(con)
        finally:
            con.close()
        return {"playlists": pls, "note": "Serato updates these when it runs with Spotify connected."}
    return _loop(run)


@mcp.tool()
def spotify_missing(playlist: str = "", only_new: bool = False, add_to_wanted: bool = False, limit: int = 100) -> dict:
    """Tracks in your Spotify playlists (name contains `playlist`; empty = all) that you don't own locally
    in any version. only_new = not seen by APR before. add_to_wanted puts them on the wanted list."""
    def run():
        r = streaming.missing(_library_tracks(), playlist, only_new)
        if add_to_wanted:
            r["wanted"] = loop.add(r["tracks"], source=f"spotify:{playlist or 'all'}")
        r["tracks"] = r["tracks"][:max(1, min(int(limit), 1000))]
        return r
    return _loop(run)


@mcp.tool()
def wanted_list(status: str = "", limit: int = 50) -> dict:
    """The wanted list with counts per status (wanted, found, not_found, owned, queued, downloaded, failed,
    ingested). Items with status 'found' include their numbered Soulseek options."""
    return _loop(loop.view, status, limit)


@mcp.tool()
def wanted_add(tracks: list[dict], source: str = "manual") -> dict:
    """Add tracks to the wanted list: [{"artist": ..., "title": ..., "album": optional}]."""
    return _loop(loop.add, tracks, source)


@mcp.tool()
def wanted_add_clean_versions() -> dict:
    """Add a clean version of every song you only own dirty versions of."""
    def run():
        tracks = _library_tracks()
        lv = versions.link_versions(tracks, only="dirty_only", limit=200)
        by_id = {t["id"]: t for t in tracks}
        todo = []
        for s in lv["songs"]:
            t = by_id[s["versions"][0]["id"]]
            core = versions.parse_title(t["title"] or "", t["artist"] or "")["core"]
            todo.append({"artist": (t["artist"] or "").strip(), "title": f"{core.title()} (Clean)"})
        return {**loop.add(todo, source="clean versions"), "songs": [f"{x['artist']} - {x['title']}" for x in todo]}
    return _loop(run)


@mcp.tool()
def wanted_search(limit: int = 5, keys: list[str] | None = None) -> dict:
    """Search Soulseek for wanted items (15-30 s each, max 25 per call). Read-only: stores ranked options
    to review with wanted_list(status="found"). Nothing is downloaded."""
    return _loop(loop.search, limit, keys)


@mcp.tool()
def wanted_queue(keys: list[str], option: int = 0) -> dict:
    """Download chosen wanted items (keys from wanted_list) using option n (default best). Ask the DJ first."""
    return _loop(loop.queue, keys, option)


@mcp.tool()
def wanted_refresh(retry: bool = False) -> dict:
    """Update queued items from slskd (downloaded / failed). retry=True re-queues failed items from their
    next backup option (this downloads: ask first)."""
    return _loop(loop.refresh, retry)


@mcp.tool()
def soulseek_retry_failed(dry_run: bool = True, stalled_hours: float = 24) -> dict:
    """Retry failed or stuck downloads from your search_and_download.py history using its backup sources.
    dry_run=true only reports the plan; false re-queues (ask first)."""
    return _loop(loop.retry_legacy, dry_run, stalled_hours)


@mcp.tool()
def ingest_downloads(folder: str = "", dry_run: bool = True, include_unexpected: bool = False) -> dict:
    """Copy approved downloads (good bitrate, not owned, on a wanted list) into ~/Music/DJ Library/Artist/Album.
    dry_run=true (default) shows the plan; false copies. Originals are kept; nothing is deleted."""
    return _loop(loop.ingest, folder, dry_run, include_unexpected)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
