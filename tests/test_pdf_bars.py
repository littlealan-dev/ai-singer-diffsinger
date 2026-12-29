"""Small original scores and PDF facts, with no corpus dependency."""

import json
from copy import deepcopy

from lxml import etree

from src.backend.pdf_import.bars import facts_for_bars, trim_to_bars
from src.backend.pdf_import.validate import validate
from src.backend.pdf_import.validate.pdfgate import pdf_layout


def _score():
    measures = []
    for i, lyric in enumerate(("first", "second", "third", "fourth")):
        attrs = ""
        if i == 0:
            attrs = """<attributes><divisions>4</divisions><key><fifths>1</fifths></key>
                <time><beats>4</beats><beat-type>4</beat-type></time>
                <clef><sign>G</sign><line>2</line></clef></attributes>"""
        measures.append(f"""<measure number="{i}">{attrs}
            <direction><direction-type><words>word{lyric}</words></direction-type></direction>
            <note><pitch><step>E</step><octave>4</octave></pitch>
            <duration>16</duration><type>whole</type>
            <lyric><text>{lyric}</text></lyric></note></measure>""")
    return f"""<score-partwise version="4.0"><part-list><score-part id="P1">
        <part-name>Voice</part-name></score-part></part-list>
        <part id="P1">{"".join(measures)}</part></score-partwise>"""


def _facts():
    page = {
        "page": 1,
        "width": 520,
        "stem_w": 0.5,
        "bar_w": 1,
        "glyphs": [],
        "words": [],
        "vlines": [],
        "curves": [],
        "hlines": [],
        "beams": [],
        "diagonals": [],
    }
    for i, lyric in enumerate(("first", "second", "third", "fourth")):
        x = i * 100 + 60
        page["glyphs"].append([0xE0A2, x - 2, x + 2, 120, 20])
        page["words"].extend([[lyric, x - 2, x + 2, 140, 9], ["word" + lyric, x - 5, x + 5, 85, 9]])
        page["vlines"].append([x + 50, 100, 120, 1])
    page["words"].extend([["title", 50, 80, 20, 10], ["footnote", 70, 100, 410, 9]])
    staff = {"left": 10, "right": 410, "lines": [100, 105, 110, 115, 120]}
    return {"pages": [page], "systems": [{"page": 1, "staves": [staff]}]}


def test_identity_across_multiple_adjacent_ranges():
    xml = _score()
    facts = _facts()
    ranges = [(1, 2), (3, 4)]
    assert trim_to_bars(xml, ranges) == xml
    assert facts_for_bars(facts, {1: 1, 2: None, 3: 3, 4: 4}, ranges) is facts


def test_pickup_and_disjoint_ranges_restore_each_staff():
    xml = """<score-partwise><part id="P">
      <measure number="0" implicit="yes"><attributes><divisions>12</divisions>
      <key><fifths>1</fifths></key><time><beats>3</beats><beat-type>4</beat-type></time>
      <staves>2</staves><clef number="1"><sign>G</sign></clef>
      <clef number="2"><sign>F</sign></clef></attributes></measure>
      <measure number="1"><print/><note/></measure>
      <measure number="2"><attributes><key><fifths>-2</fifths></key>
      <clef number="2"><sign>C</sign></clef></attributes></measure>
      <measure number="3"><attributes><time><beats>2</beats><beat-type>4</beat-type></time></attributes></measure>
      <measure number="4"/></part></score-partwise>"""
    assert trim_to_bars(xml, [(1, 1)]).startswith("<?xml ")  # or the score preview refuses to draw it
    pickup = etree.fromstring(trim_to_bars(xml, [(1, 1)]))
    assert pickup.find("part/measure").get("implicit") == "yes"
    result = etree.fromstring(trim_to_bars(xml, [(2, 2), (4, 5)]))
    a, b, c = result.findall("part/measure")
    assert [m.get("number") for m in (a, b, c)] == ["1", "3", "4"]
    assert [el.tag for el in a] == ["print", "attributes", "note"]
    assert a.findtext("attributes/key/fifths") == "1"
    assert a.findtext("attributes/time/beats") == "3"
    assert b.findtext("attributes/key/fifths") == "-2"
    assert b.xpath("attributes/time/beats/text()") == ["2"]
    assert b.xpath("attributes/clef/sign/text()") == ["G", "C"]
    assert b.findtext("attributes/divisions") == "12"
    assert b.findtext("attributes/staves") == "2"
    assert c.find("attributes") is None


def test_unmatched_start_and_enclosed_pdf_bar():
    facts = _facts()
    # File bar 2 has no match. PDF bar 3 lies between selected PDF bars 2 and 4.
    line_up = {"1": 1, "2": None, "3": 2, "4": 4}
    subset = facts_for_bars(facts, line_up, [(2, 4)])
    assert [g[1] for g in subset["pages"][0]["glyphs"]] == [158, 258, 358]
    empty = facts_for_bars(facts, line_up, [(2, 2)])
    assert empty["systems"] == []
    assert [w[0] for w in empty["pages"][0]["words"]] == ["title", "footnote"]


def test_cut_at_barlines_keeps_outside_words_and_original_coordinates():
    facts = _facts()
    page = facts["pages"][0]
    for x in (60, 160, 260, 360):
        page["glyphs"].append([0xE4C0, x, x + 4, 90, 20])
        page["beams"].append([x, x + 20, 100, 110, 100, 110])
        page["vlines"].append([x, 100, 111, 0.5])
        page["curves"].append([x, 115, x + 10, 118, 113, 118])
        page["hlines"].append([x, x + 5, 130, 1])
        page["diagonals"].append([x, 90, x + 10, 95, 1])
    facts["pages"].append(dict(page, page=2, words=[["credits", 12, 45, 40, 10]]))
    before = deepcopy(facts)
    cut = facts_for_bars(facts, {1: 1, 2: 2, 3: 3, 4: 4}, [(2, 2), (4, 4)])
    assert facts == before
    page, credits = cut["pages"]
    assert credits["words"][0][0] == "credits"
    assert [w[0] for w in page["words"]] == [
        "second",
        "wordsecond",
        "fourth",
        "wordfourth",
        "title",
        "footnote",
    ]
    assert [g[1] for g in page["glyphs"]] == [158, 358, 160, 360]
    for key in ("beams", "curves", "hlines", "diagonals"):
        assert [item[0] for item in page[key]] == [160, 360]
    assert [v[0] for v in page["vlines"] if v[3] == 0.5] == [160, 360]
    systems, _ = pdf_layout(json.loads(json.dumps(cut)))
    assert systems[0]["bars"] == [[110, 210], [310, 410]]


def test_partial_engraving_ignores_carried_signatures_and_checks_each_bar(tmp_path):
    ranges = [(2, 2), (4, 4)]
    facts = facts_for_bars(_facts(), {1: 1, 2: 2, 3: 3, 4: 4}, ranges)
    xml = trim_to_bars(_score(), ranges)
    path = tmp_path / "partial.musicxml"
    path.write_text(xml)
    result = validate(facts, path)
    assert not result.p0
    assert result.line_up == {1: 1, 2: 2}
    assert [p.category for p in result.p1] == ["words", "words"], result.p1
    assert all(not p.bars for p in result.p1)
    assert "footnote" in result.p1[-1].detail

    # Leave the joined lyrics unchanged and move each direction to the other bar.
    changed = xml.replace(">second<", ">secondfo<").replace(">fourth<", ">urth<")
    changed = (
        changed.replace("wordsecond", "tmp").replace("wordfourth", "wordsecond").replace("tmp", "wordfourth")
    )
    path.write_text(changed)
    result = validate(facts, path)
    assert not result.p0
    assert {tuple(p.bars) for p in result.p1 if p.category == "lyrics"} == {(1,), (2,)}
    assert any("wordsecond" in p.detail for p in result.p1)
    assert any("wordfourth" in p.detail for p in result.p1)


def test_rereading_pdf_does_not_move_marks_from_an_omitted_system():
    from src.backend.pdf_import.validate import engrave_check, marks

    facts = _facts()
    page = facts["pages"][0]
    lower = deepcopy(facts["systems"][0])
    lower["staves"][0]["lines"] = [300, 305, 310, 315, 320]
    facts["systems"].append(lower)
    page["vlines"].extend([[x, 300, 320, 1] for x in (110, 210, 310, 410)])
    page["glyphs"].extend([[0xE0A2, x - 2, x + 2, 320, 20] for x in (60, 160, 260, 360)])
    mapping = {i: i for i in range(1, 9)}
    for bar in (2, 6):
        cut = facts_for_bars(facts, mapping, [(bar, bar)])
        # The optional PDF path reader sees the original page, including
        # the other system and unselected bars at the same height.
        cut["pieces"] = {
            1: [
                marks._piece([("M", (x, y)), ("L", (x + 30, y + 10))], False, True, 1, False, set(), 1)
                for y in (125, 325)
                for x in (40, 140)
            ]
        }
        systems, _ = engrave_check.read(cut)
        assert len(systems[0]["marks"]) == 1


def test_partial_selection_keeps_only_insertions_owned_by_selected_anchors():
    # Each case uses the same four printed measures. Include JSON keys,
    # consecutive gaps, extra draft measures and disjoint selections.
    for mapping, ranges, expected in [
        ({"1": 3, "2": 4}, [(1, 1)], [1, 2, 3]),
        ({1: 1, 2: 2, 3: None}, [(2, 2)], [2, 3, 4]),
        ({1: 1, 2: None, 3: 3, 4: 4}, [(1, 1)], [1, 2]),
        ({1: 1, 2: 2, 3: 4}, [(1, 1), (3, 3)], [1, 4]),
        ({1: None, 2: 2, 3: 4}, [(2, 2)], [1, 2, 3]),
    ]:
        cut = facts_for_bars(_facts(), mapping, ranges)
        assert [g[1] for g in cut["pages"][0]["glyphs"]] == [100 * i - 42 for i in expected]
