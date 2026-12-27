"""A printed long rest (one sign with a number) counts as that many bars of the PDF."""

from copy import deepcopy

import pytest

from src.backend.pdf_import.bars import facts_for_bars, trim_to_bars
from src.backend.pdf_import.validate import validate
from src.backend.pdf_import.validate.long_rests import write_out
from src.backend.pdf_import.validate.pdfgate import pdf_layout

TOPS = (100, 160)  # two staves, five units a space
LEFT, RIGHT = 10, 310  # barlines at 110, 210 and 310; the long rest is between the last two


def _facts(sign, number=(), rest=0xE4E3):
    """Three stretches between barlines: a note, a rest (as the glyph `rest`, or as a shape: None),
    and a long rest drawn by `sign` on each staff."""
    page = dict(page=1, width=400, stem_w=0.5, bar_w=1, words=[], curves=[], hlines=[], beams=[], diagonals=[])
    page.update(glyphs=[], vlines=[])
    for i, top in enumerate(TOPS):
        page["glyphs"].append([0xE0A2, 57, 63, top + 20, 20])
        page["glyphs"] += [[rest, 157, 163, top + 5, 20]] if rest else []
        page["vlines"] += [[x, top, top + 20, 1] for x in (110, 210, RIGHT)]
        for kind, items in sign(top, i).items():
            page[kind] += items
    for kind, item in number:
        page[kind].append(item)
    lines = [dict(left=LEFT, right=RIGHT, lines=[top + 5 * k for k in range(5)]) for top in TOPS]
    return {"pages": [page], "systems": [{"page": 1, "staves": lines}]}


def _thick(top, _i=0):
    """A thick bar along the middle line, with a short stroke at each end."""
    strokes = [[x, top + 5, top + 15, 1] for x in (225, 295)]
    return dict(beams=[[225, 295, top + 8, top + 12, top + 10, top + 10]], vlines=strokes)


def _digits(text, base, y=95, centre=260):
    left = centre - 4 * len(text)
    return [("glyphs", [base + int(c), left + 8 * k, left + 8 * k + 7, y, 20]) for k, c in enumerate(text)]


def _score(rest_bars):
    def staff(i, note):
        return f"<note>{note}<duration>4</duration><voice>{i}</voice>{{}}<staff>{i}</staff></note>"

    pitches = {1: "<pitch><step>E</step><octave>4</octave></pitch>", 2: "<pitch><step>G</step><octave>2</octave></pitch>"}
    whole = "<type>whole</type>"
    back = "<backup><duration>4</duration></backup>"
    sung = back.join(staff(i, pitches[i]).format(whole) for i in (1, 2))
    rest = back.join(staff(i, '<rest measure="yes"/>').format("") for i in (1, 2))
    attributes = """<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>
        <staves>2</staves><clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef></attributes>"""
    bars = [attributes + sung, rest] + [rest] * rest_bars
    measures = "".join(f'<measure number="{i}">{bar}</measure>' for i, bar in enumerate(bars, 1))
    return f"""<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>Piano</part-name>
        </score-part></part-list><part id="P1">{measures}</part></score-partwise>"""


def _bars(facts):
    return [len(s["bars"]) for s in pdf_layout(facts)[0]]


def _found(facts):
    return [r[2] for s in facts["systems"] for r in s.get("long_rests", ())]


def _line_up(facts, path):
    """The check's pairing, and what it finds in the bars from the third on."""
    result = validate(facts, path)
    assert not result.p0, result.p0
    return result.line_up, [p for p in result.p1 if p.category == "bars" or any(b > 2 for b in p.bars)]


def test_each_bar_of_a_long_rest_has_its_partner_in_the_pdf(tmp_path):
    path = tmp_path / "score.musicxml"
    path.write_text(_score(3))
    # a "3" over each staff, in the font's tuplet digits
    facts = _facts(_thick, _digits("3", 0xE880) + _digits("3", 0xE880, y=155))
    before = deepcopy(facts)

    pairs, problems = _line_up(facts, path)
    assert list(pairs.values()).count(None) == 2  # the sign is one bar of the PDF
    assert problems

    written = write_out(facts)
    assert facts == before
    assert _bars(written) == [5]
    page = written["pages"][0]
    assert not page["beams"] and [v[0] for v in page["vlines"]] == [110, 210, RIGHT] * 2
    assert [g[0] for g in page["glyphs"]] == [0xE0A2, 0xE4E3] * 2 + [0xE4E3] * 6
    assert _line_up(written, path) == ({1: 1, 2: 2, 3: 3, 4: 4, 5: 5}, [])
    assert write_out(written) is written

    # one bar too few in the score is still found
    path.write_text(_score(2))
    assert [p.category for p in _line_up(written, path)[1]].count("bars")


@pytest.mark.parametrize(
    "number",
    [
        [("words", ["24", 252, 268, 95, 12])],
        _digits("24", 0xE080),
        _digits("24", 0x30, y=195),  # under the lower staff only
        # drawn twice, for weight
        [d for d in _digits("24", 0xF030) for d in (d, (d[0], [d[1][0], d[1][1] + 0.5, *d[1][2:]]))],
    ],
)
def test_the_number_is_read_in_any_font_and_may_be_large(number, tmp_path):
    facts = write_out(_facts(_thick, number))
    assert _found(facts) == [24]
    assert _bars(facts) == [26]  # each narrower than the space between two barlines
    path = tmp_path / "score.musicxml"
    path.write_text(_score(24))
    assert _line_up(facts, path) == ({i: i for i in range(1, 27)}, [])


def test_no_rest_is_added_where_the_engraver_draws_rests_as_shapes(tmp_path):
    facts = write_out(_facts(_thick, _digits("3", 0xE880), rest=None))
    assert _bars(facts) == [5]
    assert [g[0] for g in facts["pages"][0]["glyphs"]] == [0xE0A2] * 2
    path = tmp_path / "score.musicxml"
    path.write_text(_score(3))
    assert _line_up(facts, path)[1] == []


def test_old_style_rests_count_when_they_add_up_to_the_number():
    def rests(top, _i):
        return dict(glyphs=[[0xE4E1, 245, 250, top + 10, 20], [0xE4E2, 258, 263, top + 10, 20], [0xE4E3, 270, 276, top + 5, 20]])

    assert _found(write_out(_facts(rests, _digits("7", 0xE080)))) == [7]
    other = _facts(rests, _digits("6", 0xE080))
    assert write_out(other) is other


def _on_one_staff(top, i):
    return {} if i else _thick(top)


def _beam_through_the_middle(top, _i):
    return dict(_thick(top), glyphs=[[0xE0A4, x - 3, x + 3, top + 25, 20] for x in (222, 292)])


def _on_the_top_line(top, _i):
    return dict(beams=[[225, 295, top - 2, top + 2, top, top]])


@pytest.mark.parametrize(
    ("sign", "number"),
    [
        (_thick, []),
        (_thick, _digits("3", 0xE880, centre=230)),  # not centred on the sign
        (_on_one_staff, _digits("3", 0xE880)),
        (_beam_through_the_middle, _digits("3", 0xE880)),
        (_on_the_top_line, _digits("3", 0xE880)),
    ],
)
def test_other_signs_are_left_alone(sign, number):
    facts = _facts(sign, number)
    assert write_out(facts) is facts


def test_a_selection_can_cut_through_a_long_rest(tmp_path):
    facts = write_out(_facts(_thick, _digits("3", 0xE880)))
    ranges = [(2, 4)]
    path = tmp_path / "part.musicxml"
    path.write_text(trim_to_bars(_score(3), ranges))
    cut = facts_for_bars(facts, {i: i for i in range(1, 6)}, ranges)
    assert _bars(cut) == [3]
    assert _line_up(cut, path) == ({1: 1, 2: 2, 3: 3}, [])


def test_multirest_display_does_not_hide_written_measures_from_e4(tmp_path):
    path = tmp_path / "rest.musicxml"
    xml = _score(3).replace(
        '<measure number="3">',
        '<measure number="3"><attributes><measure-style><multiple-rest>3</multiple-rest>'
        '</measure-style></attributes>',
    )
    path.write_text(xml)
    facts = write_out(_facts(_thick, _digits("3", 0xE880)))
    assert _line_up(facts, path) == ({i: i for i in range(1, 6)}, [])
    assert path.read_text() == xml
    # The number on the sign does not supply measures absent from the file.
    path.write_text(xml.split('<measure number="5">')[0] + "</part></score-partwise>")
    result = validate(facts, path)
    assert result.passed
    assert any(p.category == "bars" for p in result.p1)
