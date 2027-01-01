"""A lane that holds a note must not lose the rest of a word it has started.

The missing syllable joins the held note's text, and the printed notes stay as they
are: see docs/specs/preprocess-held-note-syllables-spec.md. Synthetic scores and
made-up words.
"""

from __future__ import annotations

from copy import deepcopy
import importlib
from pathlib import Path

import pytest

from src.api import parse_score, voice_parts
from src.api.preprocess_assembler import assemble_plan, first_option_choices
from src.api.preprocess_sheet import build_sheet
from src.api.voice_parts import preprocess_voice_parts

# "src.api.synthesize" is also the name of a function exported by the package.
synthesize = importlib.import_module("src.api.synthesize")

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


def _split(score: dict, target: str, strategy: str | None = None) -> dict:
    """Split the target part offline."""
    sheet = build_sheet(score, {"target": {"part_id": target}})
    choices = first_option_choices(sheet)
    if strategy is not None:
        slots = [slot for slot in sheet.slots if slot.kind == "lyric_strategy"]
        assert slots
        choices.update({slot.slot_id: strategy for slot in slots})
    result = preprocess_voice_parts(
        deepcopy(score), request={"plan": assemble_plan(sheet, choices, score=score)})
    assert result["status"] == "ready"
    return result


def _lanes(result: dict) -> list[list[dict]]:
    return [
        [note for note in
         result["score"]["parts"][target_result["appended_part_ref"]["part_index"]]["notes"]
         if not note.get("is_rest")]
        for target_result in result["targets"]
    ]


def _lane_texts(score: dict, target: str, strategy: str | None = None) -> list[list[str | None]]:
    """Split the target part offline and return each lane's words, in order."""
    return [[note.get("lyric") for note in lane] for lane in _lanes(_split(score, target, strategy))]


def _held_last_syllable(tmp_path) -> dict:
    """Top: "lu-mo" on two dotted quarters. Lower: voice 1 moves with it, voice 2 holds a dotted half."""
    return _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu", syllabic="begin") + _note(6, "B", 4, text="mo", syllabic="end")),
        ("Lower", _note(6, "F", 3) + _note(6, "D", 4) + "<backup><duration>12</duration></backup>"
         + _note(12, "B", 2, voice=2)),
    )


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
    for texts in _lane_texts(_held_last_syllable(tmp_path), "Lower", strategy):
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


def test_joining_keeps_the_printed_notes(tmp_path):
    score = _held_last_syllable(tmp_path)
    upper, lower = _lanes(_split(score, "Lower"))

    def notes_only(notes):
        return sorted((n["offset_beats"], n["duration_beats"], n["pitch_midi"]) for n in notes)

    assert notes_only(upper + lower) == notes_only(score["parts"][1]["notes"])
    assert [n["lyric"] for n in upper] == ["lu", "mo"]
    [held] = lower
    assert (held["lyric"], held["syllabic"]) == ("lumo", "single")
    assert held["lyric_syllables"] == [["lu", "begin"], ["mo", "end"]]


def _four_syllables(tmp_path) -> dict:
    top = "".join(_note(length, "A", 4, text=text, syllabic=syllabic) for length, text, syllabic in
                  ((2, "la", "begin"), (2, "ru", "middle"), (2, "mi", "middle"), (6, "ta", "end")))
    lower = "".join(_note(length, "D", 4) for length in (2, 2, 2, 6))
    return _score(
        tmp_path, ("Upper", top),
        ("Lower", lower + "<backup><duration>12</duration></backup>" + _note(12, "B", 2, voice=2)))


def test_any_number_of_syllables_can_join_one_note(tmp_path):
    result = _split(_four_syllables(tmp_path), "Lower")
    assert [[n["lyric"] for n in lane] for lane in _lanes(result)] == [["la", "ru", "mi", "ta"], ["larumita"]]
    sections = result["metadata"]["section_results"]
    assert sum(section["dropped_source_lyrics_count"] for section in sections) == 0
    assert sum(section["mapped_source_lyrics_count"] for section in sections) == 4


def test_joined_syllables_survive_the_saved_file(tmp_path):
    result = _split(_four_syllables(tmp_path), "Lower")
    saved = Path(result["modified_musicxml_path"])
    assert saved.read_text(encoding="utf-8").count("<elision") == 3
    held = parse_score(saved)["parts"][-1]["notes"][0]
    assert (held["lyric"], held["syllabic"], held["duration_beats"]) == ("larumita", "single", 3.0)
    assert held["lyric_syllables"] == [["la", "begin"], ["ru", "middle"], ["mi", "middle"], ["ta", "end"]]


def _break_lane(monkeypatch, change) -> None:
    """Make the split copy the notes of the lane that holds one note, or its sibling, wrongly."""
    build = voice_parts._build_timeline_lane

    def broken(score, target_entry):
        lane = build(score, target_entry)
        change(lane.notes)
        return lane

    monkeypatch.setattr(voice_parts, "_build_timeline_lane", broken)


def test_a_lost_note_stops_the_join_and_is_reported(tmp_path, monkeypatch):
    def lose_the_second_note(notes):
        if len(notes) == 2:
            notes.pop()

    _break_lane(monkeypatch, lose_the_second_note)
    result = _split(_held_last_syllable(tmp_path), "Lower")
    assert [[n["lyric"] for n in lane] for lane in _lanes(result)] == [["lu"], ["lu"]]
    [warning] = [w for w in result["warnings"] if w["code"] == "held_syllables_not_joined"]
    assert (warning["reason"], warning["note_measures"], warning["note_count"]) == (
        "printed_notes_not_copied", [1], 1)


def test_a_held_note_copied_with_another_length_is_not_joined(tmp_path, monkeypatch):
    def shorten_the_held_note(notes):
        if len(notes) == 1:
            notes[0]["duration_beats"] = 2.0

    _break_lane(monkeypatch, shorten_the_held_note)
    result = _split(_held_last_syllable(tmp_path), "Lower")
    assert [n["lyric"] for n in _lanes(result)[1]] == ["lu"]
    [warning] = [w for w in result["warnings"] if w["code"] == "held_syllables_not_joined"]
    assert warning["reason"] == "held_note_changed"


def test_a_new_word_does_not_join_a_held_note(tmp_path):
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu") + _note(6, "B", 4, text="mo")),
        ("Lower", _note(6, "F", 3) + _note(6, "D", 4) + "<backup><duration>12</duration></backup>"
         + _note(12, "B", 2, voice=2)),
    )
    assert _lane_texts(score, "Lower") == [["lu", "mo"], ["lu"]]


def test_a_tied_note_keeps_holding_when_a_new_word_starts(tmp_path):
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu") + _note(6, "B", 4, text="mo", syllabic="begin")
         + "<backup><duration>12</duration></backup>" + _note(6, "F", 4, voice=2, tie="start")
         + _note(6, "F", 4, voice=2, tie="stop")),
    )
    assert _lane_texts(score, "Upper") == [["lu", "mo"], ["lu", "+"]]


def test_a_resting_lane_does_not_get_the_syllable(tmp_path):
    rest = "<note><rest/><duration>6</duration><voice>2</voice><type>quarter</type><dot/></note>"
    score = _score(
        tmp_path,
        ("Upper", _note(6, "A", 4, text="lu", syllabic="begin") + _note(6, "B", 4, text="mo", syllabic="end")
         + "<backup><duration>12</duration></backup>" + _note(6, "F", 4, voice=2) + rest),
    )
    lanes = _lanes(_split(score, "Upper"))
    assert [n["lyric"] for n in lanes[1] if n["pitch_midi"] == 65.0] == ["lu"]


def test_an_elision_between_two_words_is_read_as_before(tmp_path):
    lyric = ("<lyric><syllabic>end</syllabic><text>co</text><elision> </elision>"
             "<syllabic>single</syllabic><text>e</text></lyric>")
    note = _note(12, "A", 4, text="co e").replace(
        "<lyric><syllabic>single</syllabic><text>co e</text></lyric>", lyric)
    [parsed] = _score(tmp_path, ("Upper", note))["parts"][0]["notes"]
    assert (parsed["lyric"], parsed["syllabic"]) == ("co e", "composite")
    assert "lyric_syllables" not in parsed


def _sung(beat: float, beats: float, text: str, syllabic: str | None, **fields) -> dict:
    return {"offset_beats": beat, "duration_beats": beats, "pitch_midi": 60.0, "lyric": text,
            "syllabic": syllabic, "tie_type": None, "is_rest": False, **fields}


@pytest.mark.parametrize(("other_part", "beats"), [
    # Another voice starts "mo" on beat 1.5: the held note's "mo" starts there too.
    ([_sung(0, 1.5, "lu", "begin"), _sung(1.5, 0.5, "mo", "end")], [(0, 1.5), (1.5, 0.5)]),
    # The other part was read as another verse: the same places in the word decide.
    ([_sung(0, 1.5, "ta", "begin"), _sung(1.5, 0.5, "ri", "end")], [(0, 1.5), (1.5, 0.5)]),
    # Nobody else sings the word: the syllables share the note equally.
    ([_sung(0, 1.5, "ta", "single"), _sung(1.5, 0.5, "ri", "single")], [(0, 1.0), (1.0, 1.0)]),
    # The other voice starts the word later, so its times don't fit this note.
    ([_sung(0.5, 0.5, "lu", "begin"), _sung(1.0, 1.0, "mo", "end")], [(0, 1.0), (1.0, 1.0)]),
])
def test_the_voice_sings_joined_syllables_in_turn(other_part, beats):
    held = _sung(0, 2, "lumo", "single", lyric_syllables=[["lu", "begin"], ["mo", "end"]], tie_type="stop")
    before = deepcopy(held)
    score = {"parts": [{"notes": [held]}, {"notes": other_part}]}
    first, second = synthesize._sing_syllables_in_turn([held], score)
    assert [(n["offset_beats"], n["duration_beats"]) for n in (first, second)] == beats
    assert [(n["lyric"], n["syllabic"], n["tie_type"], n["pitch_midi"]) for n in (first, second)] == [
        ("lu", "begin", "stop", 60.0), ("mo", "end", None, 60.0)]
    assert held == before


def test_the_voice_leaves_other_notes_alone():
    notes = [_sung(0, 1, "lu", "begin"), _sung(1, 1, "+", None), _sung(2, 1, "mo", "end")]
    assert synthesize._sing_syllables_in_turn(notes, {"parts": [{"notes": notes}]}) == notes
