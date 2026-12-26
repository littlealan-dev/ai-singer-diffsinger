"""A lane that holds a note must not lose the rest of a word it has started.

These tests fail on today's code: see docs/specs/preprocess-held-note-syllables-spec.md.
They check only that no syllable is lost, not how the held note is written.
Synthetic scores and made-up words.
"""

from __future__ import annotations

from copy import deepcopy

import pytest

from src.api import parse_score
from src.api.preprocess_assembler import assemble_plan, first_option_choices
from src.api.preprocess_sheet import build_sheet
from src.api.voice_parts import preprocess_voice_parts

TYPES = {1: ("16th", 0), 2: ("eighth", 0), 3: ("eighth", 1), 4: ("quarter", 0),
         6: ("quarter", 1), 12: ("half", 1)}


def _note(sixteenths: int, step: str, octave: int, *, voice: int = 1, chord: bool = False,
          text: str | None = None, syllabic: str = "single", tie: str | None = None) -> str:
    kind, dots = TYPES[sixteenths]
    lyric = f"<lyric><syllabic>{syllabic}</syllabic><text>{text}</text></lyric>" if text else ""
    return (f"<note>{'<chord/>' if chord else ''}<pitch><step>{step}</step><octave>{octave}</octave></pitch>"
            f"<duration>{sixteenths}</duration>{f'<tie type={chr(34)}{tie}{chr(34)}/>' if tie else ''}"
            f"<voice>{voice}</voice><type>{kind}</type>{'<dot/>' * dots}{lyric}</note>")


def _score(tmp_path, *parts: tuple[str, str]) -> dict:
    """One 6/8 bar per part; parts are (name, notes)."""
    names = "".join(f'<score-part id="P{i}"><part-name>{name}</part-name></score-part>'
                    for i, (name, _) in enumerate(parts, 1))
    bodies = "".join(
        f'<part id="P{i}"><measure number="1"><attributes><divisions>4</divisions>'
        '<time><beats>6</beats><beat-type>8</beat-type></time>'
        f'<clef><sign>G</sign><line>2</line></clef></attributes>{notes}</measure></part>'
        for i, (_, notes) in enumerate(parts, 1))
    path = tmp_path / "synthetic.xml"
    path.write_text(f'<score-partwise version="3.1"><part-list>{names}</part-list>{bodies}</score-partwise>',
                    encoding="utf-8")
    return parse_score(path)


def _lane_texts(score: dict, target: str, strategy: str | None = None) -> list[list[str | None]]:
    """Split the target part offline and return each lane's words, in order."""
    sheet = build_sheet(score, {"target": {"part_id": target}})
    choices = first_option_choices(sheet)
    if strategy is not None:
        slots = [slot for slot in sheet.slots if slot.kind == "lyric_strategy"]
        assert slots
        choices.update({slot.slot_id: strategy for slot in slots})
    result = preprocess_voice_parts(
        deepcopy(score), request={"plan": assemble_plan(sheet, choices, score=score)})
    assert result["status"] == "ready"
    return [
        [note.get("lyric") for note in
         result["score"]["parts"][target_result["appended_part_ref"]["part_index"]]["notes"]
         if not note.get("is_rest")]
        for target_result in result["targets"]
    ]


@pytest.mark.parametrize("strategy", ["strict_onset", "overlap_best_match", "syllable_flow"])
def test_borrowed_middle_syllable_inside_a_held_note(tmp_path, strategy):
    # Top: dotted eighth "no", 16th "ra", eighth "li", dotted quarter "ven". Lower: quarter, eighth, dotted quarter.
    score = _score(
        tmp_path,
        ("Upper", _note(3, "A", 4, text="no", syllabic="begin") + _note(1, "B", 4, text="ra", syllabic="middle")
         + _note(2, "A", 4, text="li", syllabic="end") + _note(6, "F", 4, text="ven")),
        ("Lower", "".join(_note(length, "D", 4) + _note(length, "D", 3, chord=True) for length in (4, 2, 6))),
    )
    for texts in _lane_texts(score, "Lower", strategy):
        assert "".join(text or "" for text in texts) == "noraliven"


@pytest.mark.parametrize("strategy", ["strict_onset", "overlap_best_match", "syllable_flow"])
def test_borrowed_last_syllable_inside_a_held_note(tmp_path, strategy):
    # Top: two dotted quarters "lu", "mo". Lower: voice 1 moves with it, voice 2 holds a dotted half.
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu", syllabic="begin") + _note(6, "B", 4, text="mo", syllabic="end")),
        ("Lower", _note(6, "F", 3) + _note(6, "D", 4) + "<backup><duration>12</duration></backup>"
         + _note(12, "B", 2, voice=2)),
    )
    for texts in _lane_texts(score, "Lower", strategy):
        assert "".join(text or "" for text in texts) == "lumo"


def test_same_staff_last_syllable_inside_a_held_note(tmp_path):
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu", syllabic="begin") + _note(6, "B", 4, text="mo", syllabic="end")
         + "<backup><duration>12</duration></backup>" + _note(12, "F", 4, voice=2)),
    )
    for texts in _lane_texts(score, "Upper"):
        assert "".join(text or "" for text in texts) == "lumo"


def test_same_staff_last_syllable_on_a_tied_note(tmp_path):
    # SIG-186: the same hold, written as two tied notes.
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu", syllabic="begin") + _note(6, "B", 4, text="mo", syllabic="end")
         + "<backup><duration>12</duration></backup>" + _note(6, "F", 4, voice=2, tie="start")
         + _note(6, "F", 4, voice=2, tie="stop")),
    )
    for texts in _lane_texts(score, "Upper"):
        assert "".join(text or "" for text in texts) == "lumo"
