"""Recognise the versions of a song (clean, dirty, intro, instrumental, acapella, remix...)
from DJ-pool style titles, and group a library's tracks by song."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any, Iterable

# Order matters: the first kind that matches a tag wins for that tag.
KIND_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("acapella", re.compile(r"\b(?:a ?capp?ella|acap|acca?pella)\b")),
    ("instrumental", re.compile(r"\b(?:instrumental|inst|beat only)\b")),
    ("intro", re.compile(r"\b(?:intro|8 ?mix|clean ?8 ?mix|dirty ?8 ?mix|quick ?hitter|qh)\b")),
    ("remix", re.compile(r"\b(?:remix|rmx|refix|mashup|bootleg|rework|blend|flip|moombahton|vip)\b")),
    ("extended", re.compile(r"\b(?:extended|ext)\b")),
    ("edit", re.compile(r"\b(?:edit|short|redrum|transition)\b")),
]
CLEAN = re.compile(r"\b(?:clean|super clean|radio|c)\b")
DIRTY = re.compile(r"\b(?:dirty|explicit|raw|uncensored|e|x)\b")

FEAT = re.compile(r"[\(\[]\s*(?:feat|ft|featuring|with)\.?\s[^\)\]]*[\)\]]|\s(?:feat|ft|featuring)\.?\s.*$", re.I)
BRACKETS = re.compile(r"[\(\[]([^\)\]]*)[\)\]]?")
NOISE = re.compile(r"\+{2,}|\s-\s?dz$|\bbpm\s*\d+\b|\(sc\)|\[sc\]|\bofficial\b", re.I)


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def first_artist(artist: str) -> str:
    a = re.split(r",|;|&|/|\bfeat\b\.?|\bft\b\.?|\bfeaturing\b|\bx\b|\bvs\b\.?|\.\.", artist or "", flags=re.I)[0]
    return fold(a)


def parse_title(title: str, artist: str = "") -> dict[str, Any]:
    """Split a title into its core song name and version tags.

    'WELCOME TO ATLANTA (CLEAN8MIX)' -> core 'welcome to atlanta', kind 'intro', clean True
    """
    raw = NOISE.sub(" ", title or "")
    raw = FEAT.sub(" ", raw)
    tags = " ".join(BRACKETS.findall(raw))
    core = BRACKETS.sub(" ", raw)
    # "Artist - Title" inside the title field
    if " - " in core:
        left, right = core.split(" - ", 1)
        if artist and first_artist(left) and first_artist(left) in fold(artist):
            core = right
        elif any(p.search(fold(right)) for _, p in KIND_PATTERNS) or CLEAN.search(fold(right)) or DIRTY.search(fold(right)):
            core, tags = left, f"{tags} {right}"
    tag_text = fold(tags)
    # bare trailing words outside brackets, e.g. "Pimpin Instrumental", "Hot In Herre Clean"
    # ...but only when the brackets didn't already carry a tag: "Let's Get Dirty (Clean)" is a song called
    # "Let's Get Dirty", not a dirty version.
    core_f = fold(core)
    words = core_f.split()
    bracket_tagged = bool(tag_text) and (any(p.search(tag_text) for _, p in KIND_PATTERNS)
                                         or "clean" in tag_text or "dirty" in tag_text)
    while not bracket_tagged and len(words) > 1 and (any(p.fullmatch(words[-1]) for _, p in KIND_PATTERNS)
                                                     or words[-1] in {"clean", "dirty", "explicit"}):
        tag_text = f"{tag_text} {words.pop()}"
    core_f = " ".join(words)

    kind = next((k for k, p in KIND_PATTERNS if p.search(tag_text)), "original")
    clean = bool(CLEAN.search(tag_text)) or "clean" in tag_text
    dirty = bool(DIRTY.search(tag_text)) or "dirty" in tag_text
    return {"core": core_f, "kind": kind, "clean": clean and not dirty,
            "dirty": dirty and not clean, "tags": tag_text.strip()}


def version_label(p: dict[str, Any]) -> str:
    lyric = "clean" if p["clean"] else "dirty" if p["dirty"] else ""
    return " ".join(x for x in (p["kind"] if p["kind"] != "original" else "", lyric) if x) or "original"


def group_versions(tracks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group tracks (dicts with id, artist, title, ...) into songs with 2+ versions."""
    songs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for t in tracks:
        p = parse_title(t.get("title", ""), t.get("artist", ""))
        a = first_artist(t.get("artist", ""))
        if not p["core"] or not a:
            continue
        songs[(a, p["core"])].append({**t, "version": version_label(p), "kind": p["kind"],
                                      "clean": p["clean"], "dirty": p["dirty"]})
    out = []
    for (a, core), items in songs.items():
        if len(items) < 2:
            continue
        kinds = {i["kind"] for i in items}
        out.append({
            "song": core,
            "artist": a,
            "versions": sorted(items, key=lambda i: (i["kind"] != "original", i["version"])),
            "has_instrumental": "instrumental" in kinds,
            "has_acapella": "acapella" in kinds,
            "has_intro": "intro" in kinds,
            "has_clean": any(i["clean"] for i in items),
            "has_dirty": any(i["dirty"] for i in items),
        })
    out.sort(key=lambda g: (-len(g["versions"]), g["artist"], g["song"]))
    return out


FILTERS = {
    "instrumental": lambda g: g["has_instrumental"],
    "acapella": lambda g: g["has_acapella"],
    "intro": lambda g: g["has_intro"],
    "clean_and_dirty": lambda g: g["has_clean"] and g["has_dirty"],
    "dirty_only": lambda g: g["has_dirty"] and not g["has_clean"],   # no venue-safe edit yet
}
VERSION_FIELDS = ("id", "title", "version", "bpm", "key", "plays", "format", "is_missing")


def link_versions(tracks: Iterable[dict[str, Any]], query: str = "", only: str = "", limit: int = 30) -> dict[str, Any]:
    if only and only not in FILTERS:
        raise ValueError(f"only must be one of: {', '.join(FILTERS)}")
    groups = group_versions(tracks)
    summary = {"songs_with_versions": len(groups),
               "tracks_linked": sum(len(g["versions"]) for g in groups),
               **{f"songs_{k}": sum(1 for g in groups if f(g)) for k, f in FILTERS.items()}}
    q = fold(query)
    if q:
        groups = [g for g in groups if q in f"{g['artist']} {g['song']}"]
    if only:
        groups = [g for g in groups if FILTERS[only](g)]
    limit = max(1, min(int(limit), 200))
    return {
        "read_only": True,
        "summary": summary,
        "matches": len(groups),
        "songs": [{**{k: v for k, v in g.items() if k != "versions"},
                   "versions": [{k: v.get(k) for k in VERSION_FIELDS} for v in g["versions"]]}
                  for g in groups[:limit]],
    }
