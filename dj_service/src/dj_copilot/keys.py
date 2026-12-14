"""Musical keys → Camelot, harmonic relations, and pitch shifts for mashups."""
from __future__ import annotations

import re

# Camelot number -> (minor tonic names, major tonic names)
_MINOR = {1: "G#m Abm", 2: "D#m Ebm", 3: "A#m Bbm", 4: "Fm", 5: "Cm", 6: "Gm", 7: "Dm", 8: "Am",
          9: "Em", 10: "Bm", 11: "F#m Gbm", 12: "C#m Dbm"}
_MAJOR = {1: "B Cb", 2: "F# Gb", 3: "Db C#", 4: "Ab G#", 5: "Eb D#", 6: "Bb A#", 7: "F", 8: "C",
          9: "G", 10: "D", 11: "A", 12: "E"}
NAME_TO_CAMELOT: dict[str, str] = {}
for n, names in _MINOR.items():
    for name in names.split():
        NAME_TO_CAMELOT[name.lower()] = f"{n}A"
for n, names in _MAJOR.items():
    for name in names.split():
        NAME_TO_CAMELOT[name.lower()] = f"{n}B"

# Pitch class (C=0) of each Camelot key's tonic, used for semitone shifts.
_PC = {"c": 0, "c#": 1, "db": 1, "d": 2, "d#": 3, "eb": 3, "e": 4, "f": 5, "f#": 6, "gb": 6, "g": 7,
       "g#": 8, "ab": 8, "a": 9, "a#": 10, "bb": 10, "b": 11, "cb": 11}


def to_camelot(key: str | None) -> str | None:
    """'10B', '4a', 'Em', 'F#m', 'Ebm', 'A minor', 'Db major', 'C' -> Camelot, else None."""
    if not key:
        return None
    k = key.strip().replace("♯", "#").replace("♭", "b")
    m = re.fullmatch(r"(\d{1,2})\s*([ABab])", k)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(1))}{m.group(2).upper()}"
    m = re.fullmatch(r"([A-Ga-g][#b]?)\s*(m|min|minor|maj|major|M)?", k)
    if not m:
        return None
    tonic, mode = m.group(1), m.group(2) or ""
    minor = mode in ("m", "min", "minor")
    name = tonic[0].upper() + tonic[1:].lower() + ("m" if minor else "")
    return NAME_TO_CAMELOT.get(name.lower())


def split(c: str) -> tuple[int, str]:
    return int(c[:-1]), c[-1]


def relation(a: str | None, b: str | None) -> str | None:
    """How b mixes out of a: same, adjacent (±1), relative (major/minor swap), boost (+2)."""
    if not a or not b:
        return None
    (na, la), (nb, lb) = split(a), split(b)
    step = (nb - na) % 12
    if la == lb:
        if step == 0:
            return "same"
        if step in (1, 11):
            return "adjacent"
        if step == 2:
            return "boost"
    elif step == 0:
        return "relative"
    return None


RELATION_SCORE = {"same": 1.0, "adjacent": 0.85, "relative": 0.8, "boost": 0.6}


def shift(c: str, semitones: int) -> str:
    """Camelot key after pitch-shifting by semitones (each semitone up = +7 on the wheel)."""
    n, letter = split(c)
    return f"{(n - 1 + 7 * semitones) % 12 + 1}{letter}"


def best_shift(vocal: str | None, beat: str | None, max_semitones: int = 2) -> tuple[int, str | None]:
    """Smallest pitch shift (semitones) that puts the vocal in a key that mixes with the beat."""
    if not vocal or not beat:
        return 0, None
    best = None
    for s in sorted(range(-max_semitones, max_semitones + 1), key=abs):
        rel = relation(beat, shift(vocal, s))
        if rel in ("same", "relative", "adjacent"):
            score = RELATION_SCORE[rel] - 0.1 * abs(s)
            if best is None or score > best[0]:
                best = (score, s, rel)
    return (best[1], best[2]) if best else (0, None)


def bpm_match(a: float | None, b: float | None) -> tuple[float, float] | None:
    """(percent difference, factor) allowing half/double time; None if either BPM unknown."""
    if not a or not b:
        return None
    options = [(abs(b * f - a) / a * 100, f) for f in (1.0, 2.0, 0.5)]
    return min(options)
