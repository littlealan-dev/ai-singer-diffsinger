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


def _breve_rests():
    first, rests = _score(1).split('<measure number="2">')
    return (
        first + '<measure number="2"><attributes><time><beats>4</beats><beat-type>2</beat-type>'
        '</time></attributes>' + rests.replace("<duration>4", "<duration>8")
    )


def test_full_measure_rest_type_is_only_normalized_when_the_duration_fills_the_meter(tmp_path):
    from lxml import etree

    from src.backend.pdf_import.validate.engrave import _breaks

    # Two staves in 4/2. A breve fills the bar on either staff. In the next
    # bar only the upper staff changes to 4/4, so a breve there is too long.
    xml = _breve_rests().replace("</voice><staff>", "</voice><type>breve</type><staff>")
    xml = xml.replace(
        '<measure number="3">',
        '<measure number="3"><attributes><time number="1"><beats>4</beats><beat-type>4</beat-type>'
        '</time></attributes>',
    )
    path = tmp_path / "rest.musicxml"
    path.write_text(xml)
    tree = etree.fromstring(_breaks(path, {0}).encode())
    rests = tree.xpath("//note[rest]")
    assert [(n.find("rest").get("measure"), n.findtext("type")) for n in rests] == [
        ("yes", None), ("yes", None), (None, "breve"), ("yes", None),
    ]
    assert [n.findtext("duration") for n in rests] == ["8"] * 4
    assert path.read_text() == xml


def test_typed_breve_and_untyped_whole_measure_rest_compare_equally(tmp_path):
    from src.backend.pdf_import.validate.engrave import render, svg_facts

    path = tmp_path / "breve.musicxml"
    xml = _breve_rests()
    path.write_text(xml)
    printed = svg_facts(render(path, {0}))
    printed.pop("rendered")
    # The source uses a conventional whole-rest glyph, even in 4/2.
    for g in printed["pages"][0]["glyphs"]:
        if "mRest" in g[6]:
            g[0] = 0xE4E3
    path.write_text(xml.replace("</voice><staff>", "</voice><type>breve</type><staff>"))
    result = validate(printed, path)
    assert result.passed and not result.p1


def _opening_shapes():
    facts = _facts(lambda *_: {})
    page = facts["pages"][0]
    page["glyphs"] = [g for g in page["glyphs"] if g[1] > 110]
    for top in TOPS:
        page["glyphs"].append([0xE050, 18, 25, top + 15, 20])
        page["hlines"].append([65, 73, top + 5, 0.4])
    return facts


def test_opening_rest_supports_on_all_staves_keep_the_first_bar():
    facts = _opening_shapes()
    assert _bars(facts) == [3]
    cut = facts_for_bars(facts, {1: 1, 2: 2, 3: 3}, [(1, 1)])
    assert _bars(cut) == [1]
    assert cut["pages"][0]["hlines"] == facts["pages"][0]["hlines"]


@pytest.mark.parametrize("stroke", [None, [85, 93, 165, 0.4], [65, 73, 155, 0.4], [30, 98, 165, 0.4]])
def test_isolated_misaligned_ledger_or_long_lines_do_not_create_an_opening_rest(stroke):
    facts = _opening_shapes()
    lines = facts["pages"][0]["hlines"]
    lines.pop()
    if stroke:
        lines.append(stroke)
    assert _bars(facts) == [2]


def _silent_opening(beats=4, unit=4, duration=8, kind="whole", dots=0):
    attrs = f"""<attributes><divisions>2</divisions><time><beats>{beats}</beats>
        <beat-type>{unit}</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>"""
    bars = []
    for i, content in enumerate(('<rest measure="yes"/>', "A", "B"), 1):
        if i > 1:
            content = f"<pitch><step>{content}</step><octave>4</octave></pitch>"
        bars.append(f"""<measure number="{i}">{attrs if i == 1 else ""}
            <note>{content}<duration>{duration}</duration><type>{kind}</type>{"<dot/>" * dots}</note>
            </measure>""")
    return f"""<score-partwise version="4.0"><part-list><score-part id="P">
        <part-name>Voice</part-name></score-part></part-list>
        <part id="P">{"".join(bars)}</part></score-partwise>"""


def _printed(path, xml):
    from src.backend.pdf_import.validate.engrave import render, svg_facts

    path.write_text(xml)
    printed = svg_facts(render(path, {0}))
    printed.pop("rendered")
    return printed


@pytest.mark.parametrize("meter", [
    (2, 4, 4, "half", 0), (3, 4, 6, "half", 1), (6, 8, 6, "half", 1),
    (3, 2, 12, "whole", 1), (7, 8, 7, "half", 2), (3, 8, 3, "quarter", 1),
])
def test_written_and_conventional_rests_match_but_wrong_duration_does_not(tmp_path, meter):
    path = tmp_path / "rest.musicxml"
    xml = _silent_opening(*meter)
    # Engrave a literal rest independently of the measure-rest normalization.
    printed = _printed(path, xml.replace(' measure="yes"', ""))
    path.write_text(xml)
    result = validate(printed, path)
    assert result.passed and not result.p1
    conventional = _printed(path, xml)
    for glyph in conventional["pages"][0]["glyphs"]:
        if "mRest" in glyph[6]:
            glyph[0] = 0xE4E3
    result = validate(conventional, path)
    assert result.passed and not result.p1
    glyphs = printed["pages"][0]["glyphs"]
    rest = next(g for g in glyphs if 0xE4E0 <= g[0] <= 0xE4ED)
    rest[0] += 1  # a rest of half the correct duration, retaining its dots
    result = validate(printed, path)
    assert result.passed and [(p.category, p.bars) for p in result.p1] == [("signs", [1])]
    rest[0] -= 1
    if meter[-1] and meter[3] != "whole":
        glyphs.remove(min((g for g in glyphs if g[0] == 0xE1E7), key=lambda g: g[1]))
        assert any(p.category == "signs" and p.bars == [1] for p in validate(printed, path).p1)


@pytest.mark.parametrize("shape", [False, True])
def test_skipped_silent_opening_and_restored_partial_selection(tmp_path, shape):
    path = tmp_path / "opening.musicxml"
    xml = _silent_opening()
    printed = _printed(path, xml)
    if shape:
        page = printed["pages"][0]
        rest = next(g for g in page["glyphs"] if g[0] == 0xE4E3)
        page["glyphs"].remove(rest)
        lines = printed["systems"][0]["staves"][0]["lines"]
        x, sp = (rest[1] + rest[2]) / 2, lines[1] - lines[0]
        page["hlines"].append([x - 0.8 * sp, x + 0.8 * sp, lines[1], 0.1 * sp])
    draft = trim_to_bars(xml, [(2, 3)])
    path.write_text(draft)
    result = validate(printed, path)
    assert result.passed and result.line_up == {1: 2, 2: 3}
    assert [p.category for p in result.p1] == ["bars", "bars"]

    # A real key change still counts when the opening signatures move.
    path.write_text(draft.replace("<time>", "<key><fifths>1</fifths></key><time>"))
    assert any("sharp" in p.detail for p in validate(printed, path).p1)

    # Choosing just the first draft bar pays for the preceding insertion.
    # Keep that same bar in the PDF check both before and after restoration.
    cut = facts_for_bars(printed, result.line_up, [(1, 1)])
    path.write_text(trim_to_bars(draft, [(1, 1)]))
    assert [p.category for p in validate(cut, path).p1] == ["bars", "bars"]
    path.write_text(trim_to_bars(xml, [(1, 2)]))
    repaired = validate(cut, path)
    assert repaired.passed and not repaired.p1 and repaired.line_up == {1: 1, 2: 2}


def test_a_note_on_another_staff_rules_out_a_silent_opening():
    facts = _opening_shapes()
    facts["pages"][0]["glyphs"].extend([[0xE4E3, 60, 65, 105, 20], [0xE0A2, 60, 65, 180, 20]])
    assert not pdf_layout(facts)[0][0]["opening_rest"]
