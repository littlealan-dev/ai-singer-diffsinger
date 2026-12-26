"""Several syllables of one word under one note.

MusicXML writes them as one ``<lyric>`` with an ``<elision/>`` between the
syllables, each with its own ``<syllabic>``. A parsed note keeps the joined text
in ``lyric``, one ``syllabic`` for the whole note, and the syllables themselves
in ``lyric_syllables`` as ``[text, syllabic]`` pairs. A note with one syllable
has no ``lyric_syllables``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

_STARTS_WORD = {"single", "begin"}
_ENDS_WORD = {"single", "end"}


def joined_syllabic(tags: Sequence[Optional[str]]) -> Optional[str]:
    """One syllabic for syllables sung in a row, or None if they are not one word."""
    if any(tag not in {"begin", "middle"} for tag in tags[:-1]):
        return None
    if any(tag not in {"middle", "end"} for tag in tags[1:]):
        return None
    starts, ends = tags[0] in _STARTS_WORD, tags[-1] in _ENDS_WORD
    if starts:
        return "single" if ends else "begin"
    return "end" if ends else "middle"


def note_syllables(note: Dict[str, Any]) -> List[List[Optional[str]]]:
    """The note's ``[text, syllabic]`` pairs, in singing order (one pair for most notes).

    The stored pairs count only while they still spell the note's lyric, so code
    that writes a new ``lyric`` does not have to clear them.
    """
    lyric = str(note.get("lyric") or "")
    pairs = [list(pair) for pair in note.get("lyric_syllables") or []]
    if len(pairs) > 1 and "".join(str(text) for text, _ in pairs) == lyric:
        return pairs
    return [[lyric, note.get("syllabic")]]


def join_syllables(note: Dict[str, Any], following: Dict[str, Any]) -> None:
    """Put the next syllable(s) of the word, sung by ``following``, under ``note`` too."""
    pairs = note_syllables(note) + note_syllables(following)
    note["lyric"] = "".join(str(text) for text, _ in pairs)
    note["syllabic"] = joined_syllabic([tag for _, tag in pairs])
    note["lyric_syllables"] = pairs
