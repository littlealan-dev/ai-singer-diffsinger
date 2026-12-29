"""What isn't a difference (flags drawn as beams), and which bars a wrong lyric line names.

The printed page is a second score, engraved and read back like a PDF, with its lyrics put under it.
"""

import pytest

from src.backend.pdf_import.validate import validate
from src.backend.pdf_import.validate.engrave import render, svg_facts
from src.backend.pdf_import.validate.pdfgate import pdf_layout

# Four bars of 2/4 in two voices: (type, beam) of the notes in the upper one. The lower one is a half note.
EIGHTHS = [("eighth", "")] * 4
JOINED = [("eighth", "begin"), ("eighth", "end")] * 2
QUARTERS = [[("quarter", "")] * 2] * 4
LENGTHS = {"16th": 1, "eighth": 2, "quarter": 4, "half": 8}


def _score(bars, words=("",) * 4, lower=None):
    def note(kind, beam, step, voice, word=""):
        marks = f'<beam number="1">{beam}</beam>' if beam else ""
        marks += f"<lyric><syllabic>single</syllabic><text>{word}</text></lyric>" if word else ""
        stem = "up" if voice == 1 else "down"
        return (
            f"<note><pitch><step>{step}</step><octave>{5 if voice == 1 else 4}</octave></pitch>"
            f"<duration>{LENGTHS[kind]}</duration><voice>{voice}</voice><type>{kind}</type><stem>{stem}</stem>{marks}</note>"
        )

    measures = ""
    for i, (bar, word) in enumerate(zip(bars, words, strict=True)):
        measures += f'<measure number="{i + 1}">'
        if not i:
            measures += """<attributes><divisions>4</divisions><time><beats>2</beats><beat-type>4</beat-type></time>
                <clef><sign>G</sign><line>2</line></clef></attributes>"""
        measures += "".join(note(kind, beam, "C", 1, "" if n else word) for n, (kind, beam) in enumerate(bar))
        measures += "<backup><duration>8</duration></backup>"
        measures += "".join(note(kind, beam, "F", 2) for kind, beam in lower or [("half", "")])
        measures += "</measure>"
    return f"""<score-partwise version="4.0"><part-list><score-part id="P1"><part-name>Voice</part-name>
        </score-part></part-list><part id="P1">{measures}</part></score-partwise>"""


def _compare(tmp_path, printed, file, words=()):
    pdf, path = tmp_path / "printed.musicxml", tmp_path / "file.musicxml"
    pdf.write_text(printed)
    path.write_text(file)
    facts = svg_facts(render(str(pdf), {0}))
    (line,) = pdf_layout(facts)[0]
    base = line["staves"][0]["bottom"] + 40
    facts["pages"][0]["words"] = [
        [word, left + 20, left + 40, base, 12] for word, (left, _) in zip(words, line["bars"], strict=False)
    ]
    result = validate(facts, path)
    assert not result.p0, result.p0
    return result


@pytest.mark.parametrize("lower", [None, EIGHTHS])
def test_flags_drawn_as_beams_are_one_warning_for_the_whole_score(tmp_path, lower):
    flags = _score([EIGHTHS, EIGHTHS, [("quarter", "")] * 2, EIGHTHS], lower=lower)
    beams = _score([JOINED, JOINED, [("quarter", "")] * 2, JOINED], lower=lower)
    result = _compare(tmp_path, flags, beams)
    assert result.p1 == []
    (found,) = [p for p in result.p2 if p.category == "flags"]
    assert (found.bars, found.staves, found.page) == ([1, 2, 4], [1], None)
    assert found.detail == (
        "the PDF prints separate flags where the file has beams, on notes of the same length: staff 1 measures 1-2, 4"
    )
    result = _compare(tmp_path, beams, flags)
    assert result.p1 == []
    assert "prints beams where the file has separate flags" in result.p2[0].detail
    assert _compare(tmp_path, flags, flags).p2 == []


@pytest.mark.parametrize(
    "wrong",
    [
        [("eighth", "begin"), ("16th", "end"), ("eighth", "begin"), ("eighth", "end")],
        [("16th", ""), ("eighth", ""), ("eighth", ""), ("eighth", "")],
        [("eighth", "begin"), ("eighth", "end"), ("eighth", ""), ("quarter", "")],
    ],
)
def test_another_note_length_is_still_found(tmp_path, wrong):
    result = _compare(tmp_path, _score([EIGHTHS] * 4), _score([JOINED, wrong, JOINED, JOINED]))
    assert {b for p in result.p1 for b in p.bars} == {2}
    (found,) = [p for p in result.p2 if p.category == "flags"]
    assert found.bars == [1, 3, 4]


@pytest.mark.parametrize(
    ("printed", "sung", "bars"),
    [
        (("glo", "ri", "a", "men"), ("glo", "ro", "a", "men"), {(2,)}),
        (("1.glo", "ri", "a", "men"), ("glo", "ri", "a", "man"), {(4,)}),  # the verse's number is no syllable
        (("glo", "ri", "a", "men"), ("glo", "ri", "", "men"), {(3,)}),
    ],
)
def test_a_lyric_line_names_only_the_bars_that_differ(tmp_path, printed, sung, bars):
    result = _compare(tmp_path, _score(QUARTERS), _score(QUARTERS, sung), printed)
    assert {p.category for p in result.p1} == {"lyrics"}
    assert {tuple(p.bars) for p in result.p1} == bars


def test_a_verse_that_is_not_printed_names_the_bars_it_is_in(tmp_path):
    result = _compare(tmp_path, _score(QUARTERS), _score(QUARTERS, ("", "glo", "ri", "")))
    assert [(p.category, p.bars) for p in result.p1] == [("lyrics", [2, 3])]
