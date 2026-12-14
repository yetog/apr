# APR DJ Copilot — Sprint 1

A **read-only** music index with two adapters:
- **MCP over stdio**, for compatible AI clients.
- **HTTP on 127.0.0.1:8765**, for the existing APR browser UI.

The actual Serato integration, beat detection, hot cues, track pairing and dual-deck preview are **not implemented yet**. Existing APR gesture playback stays untouched.

## First run (macOS)

From repository root:

```bash
cd dj_service
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
python -m unittest discover -s tests -v
```

Choose a **small folder of local audio you own**; do not select Serato's internal database:

```bash
apr-dj scan "$HOME/Music/DJ-Test"
apr-dj api
```

In a new terminal:

```bash
curl http://127.0.0.1:8765/api/health
curl "http://127.0.0.1:8765/api/tracks?q=beat"
```

To run the existing APR site in another terminal, from the repository root:

```bash
python3 -m http.server 8000
```

Open http://localhost:8000. A new small **DJ Copilot** status panel shows availability and indexed tracks. It is informational only and does not change audio playback.

For MCP, stop the API process only if you want, and run:

```bash
apr-dj mcp
```

MCP is a stdio protocol; it won't show a website or readable terminal chat. To inspect tool calls, use the MCP Inspector (requires Node.js):

```bash
npx @modelcontextprotocol/inspector .venv/bin/apr-dj mcp
```

Inspect and invoke `health_check`, `list_tracks`, and `get_track_features`. The Inspector launches its own web UI.

## Your own scripts as MCP tools (read-only)

Three tools wrap a DJ's existing Python scripts, which stay outside this repo:

| Tool | Wraps | What it does |
| --- | --- | --- |
| `scan_duplicates` | `find_duplicates.py` | Exact copies and same-song duplicates in the given folders; marks the copy to keep |
| `intake_check` | `intake_check.py` | Grades new downloads: bitrate, already owned, on the wanted list. Does not write `intake_report.json` |
| `soulseek_search` | `search_and_download.py` | Dry-run search through local slskd, ranked by the script's rules. Never queues a download |

Setup:

```bash
pip install -e ".[toolkit]"            # slskd-api (AGPL-3.0) + openpyxl, used by search_and_download.py
export APR_DJ_TOOLS_DIR="/path/to/your/scripts"
export SLSKD_API_KEY="..."             # or put it in ~/.apr-dj/slskd_api_key
claude mcp add apr-dj -e APR_DJ_TOOLS_DIR="$APR_DJ_TOOLS_DIR" -- "$PWD/.venv/bin/apr-dj" mcp
```

Script output is redirected to stderr so it cannot corrupt the MCP stream. Each Soulseek query takes 15–30 seconds.

## Serato versions and structure analysis

- `link_versions` groups every local Serato track by song and labels each version (original, clean, dirty, intro, instrumental, acapella, remix, edit). It reads an in-memory snapshot of `master.sqlite` (schema 202); Serato's file is never opened for writing.
- `analyze_structure` returns BPM, bars, labelled sections and phrase starts for one track (by Serato id or path). It uses [all-in-one-infer](https://github.com/openmirlab/all-in-one-infer) (MIT) in a **separate native arm64 environment**, because PyTorch needs native Apple Silicon Python:

```bash
uv venv --python /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 ~/.apr-dj/analysis
VIRTUAL_ENV=~/.apr-dj/analysis uv pip install all-in-one-infer torchaudio demucs-infer certifi
```

The track is decoded to a temporary WAV with ffmpeg (the original is only read). Stem separation runs on CPU (Demucs has an Apple GPU bug); the structure model uses the GPU. About 2–4 minutes per track the first time, instantly after that (cache: `~/.apr-dj/analysis-cache`).

## Hot cues, harmonic matching and mashup previews

| Tool | What it does | Writes |
| --- | --- | --- |
| `propose_hot_cues` | 8 pads on real downbeats. Default: 1 Start, 2 Vocal in, 3 First hook, 4 Verse 2, 5 Breakdown, 6 Last hook, 7 Outro, 8 Last 16. Change with `~/.apr-dj/cue_layout.json`, e.g. `{"1": "start", "2": "drop"}` (rules: start, vocal_in, first_hook, first_verse, verse_2, breakdown, bridge, drop, last_hook, outro, last_16) | Nothing |
| `write_hot_cues` | Puts those cues on the track's **empty** pads, in the MP3's `Serato Markers2` tag where Serato 4 reads them. `dry_run=true` (default) shows the plan. Your pads are never changed; a proposal within a beat of one of your cues is skipped; `mode="untouched_only"` skips any track that already has a cue. Warns when Serato's beatgrid sits off the beat. MP3 only; needs `pip install -e ".[serato]"` ([serato-tools](https://github.com/bvandercar-vt/serato-tools), MIT) | The MP3's Serato cue tag (never the audio); original tag backed up to `~/.apr-dj/cue-backups` |
| `undo_hot_cues` | Puts back the exact cue tags the file had before APR first wrote to it | The same tag |
| `review_cues` | For tracks you already cued: each pad's bar, beat and section, whether it matches a detected moment, is slightly off the beat, sits between beats (likely a pickup, left alone) or duplicates another pad. Suggestions with ids: add a missing moment on a free pad, nudge a slightly-off pad, reuse a duplicate pad. The nightly report lists them for the tracks it analysed | Nothing |
| `apply_cue_suggestions` | Writes only the ids you pick (`"s1,s3"`, or `"adds"`); dry run by default; a pad moved since the review is refused | The MP3's Serato cue tag, same backup and undo |
| `serato_insight` | Reads Serato's own analysis from the MP3 tags: energy curve, level vs your library, intro, breakdowns and drops snapped to Serato's grid, dance cue proposals | Nothing |
| `scan_serato_insight` | The same for the whole library (about a minute), cached; counts by shape | `~/.apr-dj/serato-insight.json` |
| `make_playlist` | Filters by colour, BPM, genre, key, folder and energy level; dry run lists it, otherwise saves an `.m3u` to drag into Serato as a crate | `~/.apr-dj/playlists` |
| `harmonic_neighbors` | What mixes out of a track: Camelot same / adjacent / relative / +2 boost, BPM tolerance with half/double time, optional colour filter | Nothing |
| `key_report` | How keys are stored across the library (missing, unparseable, Camelot vs musical) | Nothing |
| `mashup_candidates` | Instrumentals you own that a vocal fits over, with the pitch shift and stretch needed; lists acapellas you own | Nothing |
| `render_mashup` | Bar-accurate preview: vocal phrase over beat phrase, stretched with rubberband (R3), pitch-shifted to a compatible key | New WAV in `~/.apr-dj/renders` only |

`analyze_structure` also reports energy 1–10 per section, a track energy estimate and the first vocal bar.

How cue writing works, and what was checked on this library:

- Serato DJ Pro 4's `master.sqlite` has no cue table: hot cues live in each file's `Serato Markers2` ID3 frame.
- Timing: ffmpeg (used for analysis) skips an MP3's LAME/Xing info frame and encoder delay; Serato doesn't. For those
  files cues are shifted by 1152 samples + the delay (~51 ms). After that shift, analysed beats sit 0–2 ms from a good
  Serato grid. Cues go on the beat analysis heard, not snapped to Serato's grid, because some grids are 100+ ms off
  (the plan warns when they are).
- The file keeps its ID3 version (v2.3 stays v2.3); the audio decodes bit-identical before and after.
- The legacy `Serato Markers_` frame is removed on write (a stale one hides Markers2 changes from Serato); the write is
  refused if it holds cues Markers2 doesn't, or can't be read.
- serato-tools re-encodes all 210 real tags sampled to the same entries (26 differ only in base64 padding/tag size).

## Spotify and the Soulseek loop

Serato syncs your Spotify playlists into `spotify.sqlite`; APR reads a snapshot of it, so **no Spotify login is needed**. Serato records when it synced a track, not when you added it, so "new" means "not seen by APR before" (`~/.apr-dj/spotify_seen.json`).

| Tool | What it does | Writes |
| --- | --- | --- |
| `spotify_playlists`, `spotify_missing` | Your synced playlists; tracks you don't own in any version (checks Serato **and** your folders) | Wanted list, if `add_to_wanted` |
| `wanted_list`, `wanted_add`, `wanted_add_clean_versions` | The wanted list (`~/.apr-dj/wanted.json`): wanted → found / not found / owned → queued → downloaded / failed → ingested | Wanted list |
| `wanted_search` | Searches Soulseek with your ranking rules and stores up to 4 options per track | Nothing on Soulseek |
| `wanted_queue`, `wanted_refresh(retry)` | Download your pick; follow progress; on failure move to the next backup | Queues downloads |
| `soulseek_retry_failed` | Your script's own retry over its history (dry run by default) | Queues downloads |
| `ingest_downloads` | Copies approved downloads into `~/Music/DJ Library/Artist/Album` (dry run by default; originals kept, logged to `~/Music/ingest_log.txt`) | New files in DJ Library |

The nightly prep refreshes download status, adds new Spotify tracks you don't own to the wanted list, searches up to 8 of them and lists what's ready to ingest. **It never downloads or copies**: you approve those.

## Under the hood

`library.py` is the **shared service** backed by SQLite. `server.py` translates requests from AI clients into Python calls; `api.py` translates localhost browser requests into the same Python calls. The browser does not directly connect to the MCP stdio server.

The index is created at `~/.apr-dj/library.sqlite3` unless `APR_DJ_DB` is set. File paths are stored locally but **not included** in API/MCP track responses. No original audio files are written or moved. Re-scanning updates index entries, but doesn't purge entries whose files went missing.

## Security

This feature is opt-in. Do not expose port 8765 to a public network or reverse proxy. The API binds to localhost and only allows browser CORS origins on port 8000. It accepts GET/OPTIONS only. Keep private music files and SQLite indexes out of Git. Do not index arbitrary paths from remote inputs.

## Learning exercises

1. Compare `health_check` called through MCP Inspector with `GET /api/health`.
2. Add a new local test track and re-run `apr-dj scan`; watch the count change.
3. Read `server.py` and observe how the `@mcp.tool()` decorator exposes an ordinary Python function.
4. Add one metadata field to `library.py`, update tests, and inspect its output.

## Next sprint

See [the full DJ Copilot plan](../docs/DJ_COPILOT_PLAN.md): beat grids, phrase segmentation, cue proposals, and eventually mashup suggestions and Serato export.
