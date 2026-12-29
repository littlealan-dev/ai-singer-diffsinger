"""Phase 0 checks for MusicXML readability, voice lengths and engraving."""

from fractions import Fraction
from pathlib import Path

from lxml import etree

from src.musicxml.full_score import full_score_from_musicxml

from . import engrave_check, gate
from .models import Problem, Validation


def bar_lengths(path: Path) -> list[Problem]:
    warnings = []
    offset = 0
    for pid, staves, bars in gate.part_bars(path):
        for i, (num, expected, voices, indices) in enumerate(bars):
            for (staff, voice), length in voices.items():
                if length > expected:
                    detail = (
                        f"part {pid} bar {num} staff {staff} voice {voice}: {length} quarters, "
                        f"longer than the {expected} in the time signature"
                    )
                    warnings.append(Problem("voice_too_long", indices, [offset + int(staff)], None, detail))
            longest = max(voices.values(), default=Fraction(0))
            if longest < expected and i not in (0, len(bars) - 1):
                detail = f"part {pid} bar {num}: no voice fills the bar ({longest} of {expected} quarters)"
                warnings.append(
                    Problem(
                        "bar_not_filled", indices, list(range(offset + 1, offset + staves + 1)), None, detail
                    )
                )
        offset += staves
    return warnings


def validate(facts: dict, musicxml_path: Path, pdf_path: Path | None = None) -> Validation:
    """Check a draft or repair. The original PDF enables the optional line and curve check."""
    result = Validation()
    # The same reader used at commit must also accept a paid, partial submission.
    # In particular, zero written and zero rendered measures would otherwise pass E4.
    try:
        full_score_from_musicxml(musicxml_path)
    except etree.XMLSyntaxError as exc:
        result.p0.append(Problem("xml", [], [], None, f"G1: the file is not well-formed XML: {exc}"))
        return result
    except Exception as exc:
        detail = f"FullScore cannot read the file: {type(exc).__name__}: {exc}"
        result.p0.append(Problem("full_score", [], [], None, detail))
        return result
    try:
        import music21

        music21.converter.parse(str(musicxml_path))
    except Exception as exc:
        detail = f"G2: music21 cannot read the file: {type(exc).__name__}: {exc}"
        result.p0.append(Problem("music21", [], [], None, detail))
        return result
    try:
        result.p2 = bar_lengths(musicxml_path)
    except Exception as exc:
        detail = f"G6/G7 could not run: {type(exc).__name__}: {exc}"
        result.p2.append(Problem("bar_not_filled", [], [], None, detail))
    try:
        engraving = Validation()
        engrave_check.check(facts, musicxml_path, pdf_path, engraving)
    except Exception as exc:
        detail = f"the engrave check could not run: {type(exc).__name__}: {exc}"
        result.p0.append(Problem("engraving", [], [], None, detail))
    else:
        result.p0.extend(engraving.p0)
        result.p1.extend(engraving.p1)
        result.p2.extend(engraving.p2)
    result.line_up = engraving.line_up
    return result
