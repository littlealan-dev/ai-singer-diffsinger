"""After a split, each new part has exactly the bar numbers of its source part."""

import copy
from xml.etree import ElementTree

import pytest

from src.api import parse_score, preprocess_voice_parts
from src.api.preprocess_assembler import assemble_plan, first_option_choices
from src.api.preprocess_sheet import build_sheet
from src.api.voice_parts import _normalize_timeline_sections, source_bars


def _bar(number, first, empty=False):
    signs = (
        "<attributes><divisions>1</divisions><time><beats>2</beats><beat-type>4</beat-type></time></attributes>"
        if first else ""
    )
    if empty:
        return f'<measure number="{number}">{signs}<forward><duration>2</duration></forward></measure>'
    words = f"<lyric><syllabic>single</syllabic><text>w{number}</text></lyric>"
    voices = [
        f"<note><pitch><step>{step}</step><octave>4</octave></pitch><duration>2</duration>"
        f"<voice>{voice}</voice><type>half</type>{text}</note>"
        for voice, step, text in ((1, "G", words), (2, "E", ""))
    ]
    return f'<measure number="{number}">{signs}{"<backup><duration>2</duration></backup>".join(voices)}</measure>'


def _score(tmp_path, numbers, empty=()):
    bars = "".join(_bar(n, i == 0, n in empty) for i, n in enumerate(numbers))
    path = tmp_path / "score.musicxml"
    path.write_text(
        '<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>SA</part-name></score-part>'
        f'</part-list><part id="P1">{bars}</part></score-partwise>',
        encoding="utf-8",
    )
    return parse_score(path)


def _split(score):
    """Split the staff with the planner's first options. No AI."""
    target = {"target": {"part_index": 0, "part_id": score["parts"][0]["part_id"]}}
    sheet = build_sheet(copy.deepcopy(score), target)
    plan = assemble_plan(sheet, first_option_choices(sheet), score=score)
    return preprocess_voice_parts(copy.deepcopy(score), plan=plan)


@pytest.mark.parametrize(
    "numbers, empty",
    [
        ([1, 2, 3, 4], ()),
        ([9, 10, 11], ()),
        ([23, 24, 25, 57, 58], ()),
        ([0, 1, 2], ()),
        ([1, 2, 3], (1,)),
    ],
    ids=["whole score", "an excerpt", "two ranges", "a pickup numbered 0", "nothing written in bar 1"],
)
def test_each_new_part_has_the_bars_of_its_source_part(tmp_path, numbers, empty):
    score = _score(tmp_path, numbers, empty)
    assert source_bars(score, 0) == numbers
    result = _split(score)
    assert result["status"] == "ready", result
    root = ElementTree.parse(result["modified_musicxml_path"]).getroot()
    new = [part for part in root.findall("part") if part.get("id") != "P1"]
    assert len(new) == 2
    for part, step in zip(new, "GE", strict=True):
        bars = part.findall("measure")
        assert [bar.get("number") for bar in bars] == [str(n) for n in numbers]
        sung = {int(bar.get("number")): bar for bar in bars if bar.find("note/pitch") is not None}
        assert list(sung) == [n for n in numbers if n not in empty]
        for number, bar in sung.items():
            assert bar.findtext("note/pitch/step") == step
            assert bar.findtext("note/lyric/text") == f"w{number}"  # also in the pickup


@pytest.mark.parametrize(
    "ranges, code, named",
    [
        ([(23, 25), (57, 58)], None, None),
        ([(23, 24), (57, 58)], "non_contiguous_sections", "missing: 25"),
        ([(23, 25)], "non_contiguous_sections", "missing: 57-58"),
        ([(23, 26), (57, 58)], "non_contiguous_sections", "not in the part: 26"),
        ([(23, 58)], "non_contiguous_sections", "not in the part: 26-56"),
        ([(1, 25), (57, 58)], "non_contiguous_sections", "not in the part: 1-22"),
        ([(23, 25), (25, 25), (57, 58)], "overlapping_sections", "sections[1]"),
    ],
)
def test_a_plan_must_cover_each_source_bar_once_and_no_other(tmp_path, ranges, code, named):
    score = _score(tmp_path, [23, 24, 25, 57, 58])
    sections = [{"start_measure": a, "end_measure": b, "mode": "rest"} for a, b in ranges]
    _, error = _normalize_timeline_sections(
        sections, target_ref={"part_index": 0}, score=score, field_name="sections"
    )
    assert (error or {}).get("code") == code
    if named:
        assert named in error["message"]


def test_a_score_read_before_parts_kept_their_bars_uses_bar_1_to_the_last_bar_with_music(tmp_path):
    score = _score(tmp_path, [1, 2, 3], empty=(1,))
    del score["parts"][0]["measure_numbers"]
    assert source_bars(score, 0) == [1, 2, 3]
