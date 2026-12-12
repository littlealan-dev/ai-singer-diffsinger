"""Hidden notation: notes and rests the score marks ``print-object="no"``.

A singer reading the page never sees them, so they are kept in the parsed
score, marked ``is_hidden``, and every reader of a part's notes ignores them.
Read a part's notes through :func:`visible_notes`, and a raw MusicXML
``<note>`` through :func:`xml_note_is_hidden`.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional
from xml.etree import ElementTree


def is_hidden(note: Any) -> bool:
    """True for a parsed note or rest event the score does not print."""
    if isinstance(note, dict):
        return bool(note.get("is_hidden"))
    return bool(getattr(note, "is_hidden", False))


def visible_notes(notes: Optional[Iterable[Any]]) -> List[Any]:
    """The events of a part's notes list that the score prints."""
    return [note for note in notes or [] if not is_hidden(note)]


def xml_note_is_hidden(note: ElementTree.Element) -> bool:
    """True for a raw MusicXML ``<note>`` marked ``print-object="no"``."""
    return str(note.get("print-object") or "").strip().lower() == "no"
