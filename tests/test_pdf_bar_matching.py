"""Which bar of the PDF is which bar of the score: bars are counted by their barlines, not by their notes."""

from collections import Counter
from copy import deepcopy

import pytest

from src.backend.pdf_import.bars import facts_for_bars
from src.backend.pdf_import.validate import validate
from src.backend.pdf_import.validate.engrave import render, svg_facts
from src.backend.pdf_import.validate.pdfgate import line_up, pdf_layout
from src.backend.pdf_import.validate.split_bars import join

QUARTER, FLAT, G_CLEF, FOUR = 0xE0A4, 0xE260, 0xE050, 0xE084
TOPS = {1: (100, 160), 2: (260, 330)}  # two lines of two staves, five units a space
LEFT, RIGHT = 10, 310


def _bar(*places):
    return Counter((place, "black") for place in places)


SCORE = [_bar(0, 1), _bar(2, 3), _bar(4, 5), _bar(2, 3), _bar(6, 7)]


def test_bars_are_matched_in_order_whatever_notes_are_in_them():
    printed = [_bar(0), _bar(1, 2), _bar(3, 4, 5), _bar(6)]
    # the second bar misses a note and the last has as many as the third of the PDF
    written = [_bar(0), _bar(1), _bar(), _bar(3, 4, 5)]
    assert line_up(printed, written) == [(0, 0), (1, 1), (2, 2), (3, 3)]


@pytest.mark.parametrize("k", range(5))
def test_a_missing_or_extra_bar_is_found_by_its_notes(k):
    short = SCORE[:k] + SCORE[k + 1 :]
    pairs = [(i, i - (i > k)) for i in range(5) if i != k]
    assert line_up(SCORE, short) == pairs
    assert line_up(short, SCORE) == [(j, i) for i, j in pairs]
    # and still where some notes were read wrong in the other bars
    misread = [bar - _bar(1, 3, 6) for bar in short]
    assert line_up(SCORE, misread) == pairs


def _facts():
    """Two lines. The first has a barline at 160 and none at its end; the second, first bar's end at 90."""
    page = dict(page=1, width=400, stem_w=0.5, bar_w=1)
    page.update({k: [] for k in ("glyphs", "words", "vlines", "curves", "hlines", "beams", "diagonals")})
    notes = {1: (80, 120, 200, 250), 2: (60, 130, 200, 280)}
    lines, words = {1: (160,), 2: (90, RIGHT)}, {1: ("one", "two", "three", "four"), 2: ("five", "six", "", "")}
    for line, tops in TOPS.items():
        for i, top in enumerate(tops):
            page["glyphs"].append([G_CLEF, 12, 22, top + 15, 20])
            page["glyphs"].append([FLAT, 26, 30, top + 10, 20])  # the key signature
            page["vlines"] += [[x, top, top + 20, 1] for x in lines[line]]
            for x in notes[line]:
                page["glyphs"].append([QUARTER, x - 3, x + 3, top + 10, 20])
                page["vlines"].append([x + 3, top - 5, top + 10, 0.5])
        for x, word in zip(notes[line], words[line], strict=True):
            page["words"] += [[word, x - 8, x + 8, tops[0] + (35 if line == 1 else 40), 9]] if word else []
    staves = [
        [dict(left=LEFT, right=RIGHT, lines=[top + 5 * k for k in range(5)]) for top in tops]
        for tops in TOPS.values()
    ]
    return {"pages": [page], "systems": [{"page": 1, "staves": s} for s in staves]}


def _layout(facts):
    """Each bar's heads on the first staff and its words, line by line."""
    lines = []
    for s in pdf_layout(facts)[0]:
        inside = lambda w, bar: bar[0] <= (w[1] + w[2]) / 2 < bar[1]  # noqa: E731
        lines.append(
            [
                (len(s["heads"].get((i, 0), [])), " ".join(w[0] for w in s["words"] if inside(w, bar)))
                for i, bar in enumerate(s["bars"])
            ]
        )
    return lines


def test_a_bar_that_runs_over_the_lines_end_is_one_bar():
    facts = _facts()
    before = deepcopy(facts)
    assert _layout(facts) == [[(2, "one two"), (2, "three four")], [(1, "five"), (3, "six")]]

    whole = join(facts)
    assert facts == before
    assert _layout(whole) == [[(2, "one two"), (3, "three four five")], [(3, "six")]]
    first, second = pdf_layout(whole)[0]
    # the moved notes keep their place on both staves, their stems and their verse's baseline
    assert [h[0] for k in (0, 1) for h in first["heads"][1, k]] == [4] * 6
    assert {w[3] for w in first["words"]} == {135}
    stems = [v for v in whole["pages"][0]["vlines"] if v[3] == 0.5]
    assert sum(v[0] > RIGHT and v[1:3] == [top - 5, top + 10] for v in stems for top in TOPS[1]) == 2
    # the second line keeps its clef, its key signature and its barlines
    assert [g[0] for g in whole["pages"][0]["glyphs"] if g[1] < 40 and g[3] > 250] == [G_CLEF, FLAT] * 2
    assert second["bars"] == [(90, RIGHT)]
    assert join(whole) is whole


def test_the_notes_own_accidental_goes_with_it():
    facts = _facts()
    glyphs = facts["pages"][0]["glyphs"]
    glyphs += [[FLAT, 49, 54, 270, 20], [FLAT, 49, 54, 345, 20]]  # before the second line's first notes
    glyphs.append([FLAT, 189, 194, 110, 20])  # the upper staff's is given in the bar's first part already
    flats = [g for g in join(facts)["pages"][0]["glyphs"] if g[0] == FLAT and g[1] > 40]
    assert [(g[1] < RIGHT, g[3]) for g in flats] == [(True, 110), (False, 175)]


@pytest.mark.parametrize("change", ["barline", "time", "signature", "staves"])
def test_a_line_that_starts_a_bar_is_left_alone(change):
    facts = _facts()
    page, (first, second) = facts["pages"][0], facts["systems"]
    if change == "barline":  # the first line ends with one
        page["vlines"] += [[RIGHT, top, top + 20, 1] for top in TOPS[1]]
    elif change == "time":  # the second line opens with a time signature
        page["glyphs"] += [[FOUR, 38, 44, top + y, 20] for top in TOPS[2] for y in (5, 15)]
    elif change == "signature":  # after the first line's last barline, only the next time signature
        page["glyphs"] = [g for g in page["glyphs"] if not (g[1] > 160 and g[3] < 250)]
        page["glyphs"] += [[FOUR, 180, 186, top + y, 20] for top in TOPS[1] for y in (5, 15)]
    else:  # which staff would go on with which isn't printed
        second["staves"].pop()
    assert join(facts) is facts


def test_a_line_with_no_barline_is_the_middle_of_a_bar():
    facts = _facts()
    page = facts["pages"][0]
    page["vlines"] = [v for v in page["vlines"] if v[1] < 250 or v[3] == 0.5]  # none on the second line
    third = deepcopy(facts["systems"][1])
    for st in third["staves"]:
        st["lines"] = [y + 180 for y in st["lines"]]
    facts["systems"].append(third)
    for top in TOPS[2]:
        page["glyphs"] += [[QUARTER, x - 3, x + 3, top + 190, 20] for x in (60, 130)]
        page["vlines"] += [[x, top + 180, top + 200, 1] for x in (90, RIGHT)]
    assert [len(line) for line in _layout(facts)] == [2, 1, 2]
    whole = join(facts)
    assert [[heads for heads, _ in line] for line in _layout(whole)] == [[2, 2 + 4 + 1], [], [1]]


def test_chosen_bars_follow_the_whole_bar():
    whole = join(_facts())
    cut = facts_for_bars(whole, {1: 1, 2: 2, 3: 3}, [(2, 2)])
    assert [[heads for heads, _ in line] for line in _layout(cut)] == [[3]]
    assert [w[0] for w in cut["pages"][0]["words"]] == ["three", "four", "five"]


def _score(times):
    """A bar of quarters in each of these times, a new time signature wherever it changes."""
    measures, last = "", None
    for i, beats in enumerate(times, 1):
        time = f"<time><beats>{beats}</beats><beat-type>4</beat-type></time>" if beats != last else ""
        clef = "<clef><sign>G</sign><line>2</line></clef>" if i == 1 else ""
        measures += f'<measure number="{i}"><attributes><divisions>1</divisions>{time}{clef}</attributes>'
        note = "<note><pitch><step>{}</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note>"
        measures += "".join(note.format("FGAB"[(i + b) % 4]) for b in range(beats)) + "</measure>"
        last = beats
    return f"""<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>Voice</part-name>
        </score-part></part-list><part id="P1">{measures}</part></score-partwise>"""


def test_a_signature_after_the_barline_is_not_compared_as_the_bar(tmp_path):
    path = tmp_path / "score.musicxml"
    path.write_text(_score([4, 4, 3, 3]))
    # the second line opens in 3/4, so the first one ends with that signature, after its last barline
    result = validate(svg_facts(render(str(path), {0, 2})), path)
    assert not result.p0, result.p0
    assert result.line_up == {1: 1, 2: 2, 3: 3, 4: 4}
    assert [p for p in result.p1 if p.bars] == []


def test_decimal_divisions_durations_and_voice_cursor_are_exact(tmp_path):
    from fractions import Fraction

    from src.backend.pdf_import.validate import gate, pdfgate

    # A second voice backs up one bar, waits three beats, then sings on beat four.
    original = _score([4, 4, 4]).replace(
        "</measure>",
        "<backup><duration>4</duration></backup><forward><duration>3</duration><voice>2</voice></forward>"
        "<note><pitch><step>E</step><octave>4</octave></pitch><duration>1</duration>"
        "<voice>2</voice><type>quarter</type></note></measure>",
    )
    path = tmp_path / "voice.musicxml"
    path.write_text(original)
    facts = svg_facts(render(path, {0}))
    decimal = original.replace("<divisions>1</divisions>", "<divisions>1.5</divisions>")
    for beats in (1, 3, 4):
        decimal = decimal.replace(f"<duration>{beats}</duration>", f"<duration>{beats * 1.5}</duration>")
    path.write_text(decimal)
    measures, *_ = pdfgate.file_model(path)
    assert measures[1]["notes"][0][-1][2] == Fraction(3)
    assert gate.part_bars(path)[0][2][1][2]["1", "2"] == Fraction(4)
    result = validate(facts, path)
    assert not result.p0 and not result.p2


def test_fewer_file_staves_preserve_the_matching_lower_staff(tmp_path):
    # The printed top line was omitted altogether. Its notes need a finding,
    # while the remaining lower line matches the single part in the file.
    path = tmp_path / "one.musicxml"
    path.write_text(_score([4]))
    facts = svg_facts(render(path, {0}))
    system = facts["systems"][0]
    lower = system["staves"][0]
    upper = dict(lower, lines=[y - 100 for y in lower["lines"]])
    system["staves"].insert(0, upper)
    page = facts["pages"][0]
    page["vlines"] += [[x, y0 - 100, y1 - 100, w] for x, y0, y1, w in page["vlines"]]
    page["glyphs"].append([QUARTER, 80, 86, upper["lines"][0], 20, 0, "notehead"])
    result = validate(facts, path)
    assert result.passed
    assert [(p.category, p.bars) for p in result.p1] == [("notes", [1])]


@pytest.mark.parametrize("middle_sounds", [False, True])
def test_condensed_middle_staff_preserves_score_staff_numbers(tmp_path, monkeypatch, middle_sounds):
    from lxml import etree

    from src.backend.pdf_import.validate import engrave

    def score(middle, bottom):
        root = etree.fromstring(_score([4]))
        template = root.find("part")
        for number, pitch in ((2, middle), (3, bottom)):
            part = deepcopy(template)
            part.set("id", f"P{number}")
            definition = deepcopy(root.find("part-list/score-part"))
            definition.set("id", part.get("id"))
            root.find("part-list").append(definition)
            for note in part.findall("measure/note"):
                if pitch:
                    note.find("pitch/step").text = pitch
                else:
                    note.replace(note.find("pitch"), etree.Element("rest"))
            root.append(part)
        return etree.tostring(root)

    path = tmp_path / "choir.musicxml"
    path.write_bytes(score("D" if middle_sounds else None, "B"))
    printed = svg_facts(render(path, {0}))
    path.write_bytes(score(None, "A"))
    # Simulate Verovio omitting staff 2 without depending on layout heuristics.
    svg = etree.fromstring(render(path, {0})[0].encode())
    for staff in svg.xpath('//*[@class="staff" and @data-n="2"]'):
        staff.getparent().remove(staff)
    condensed = [etree.tostring(svg, encoding="unicode")]
    assert svg_facts(condensed)["systems"][0]["staff_ids"] == [0, 2]
    monkeypatch.setattr(engrave, "render", lambda *args: condensed)
    result = validate(printed, path)
    assert result.passed
    assert result.line_up == {1: 1}
    assert [(p.category, p.staves) for p in result.p1] == (
        ([("notes", [2])] if middle_sounds else []) + [("signs", [3])]
    )
