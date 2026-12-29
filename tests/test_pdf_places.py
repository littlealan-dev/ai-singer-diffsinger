"""Where the draft's bars are on the PDF's pages, and which staves a doubt is about."""

import json

from src.backend.pdf_import.fermata import FermataReview
from src.backend.pdf_import.places import page_map, staff_bars
from src.backend.pdf_import.quote import reading_questions
from src.musicxml.full_score import FullScore

PARTS = [("P1", "Soprano", "S"), ("P2", "Alto", "A"), ("P3", "Piano", "Pno.")]


def score(*numbers):
    parts = [dict(id=i, name=n, abbreviation=a, staves=2 if i == "P3" else 1) for i, n, a in PARTS]
    return FullScore("example", {}, parts, [dict(index=k, number=n) for k, n in enumerate(numbers, 1)], [])


def line(top, numbers, staves):
    """One line of music: 100 pt a bar, 40 pt a staff."""
    return [
        dict(number=n, staff=staff, bbox=[50 + 100 * i, top + 40 * s, 150 + 100 * i, top + 40 * s + 20])
        for i, n in enumerate(numbers)
        for s, staff in enumerate(staves)
    ]


def review(*pages, questions=()):
    return FermataReview.model_validate(
        dict(
            copyistRev="example", readerVersion="1", musicxml="", fmn="", refusal=None, latent=[], unread=[],
            pages=[
                dict(page=i, width_pt=600, height_pt=800, systems=1, bars=bars) for i, bars in enumerate(pages, 1)
            ],
            questions=[
                dict(id="q", ask="", why="", choices=[], **q) for q in questions
            ],
            stats=dict(ms=1, systems=1, bars=1, notes=1, syllables=1),
        )
    )


FULL = ["Soprano", "Alto", "Piano", "Piano.2"]


def test_a_bar_is_on_its_page_and_line_with_the_staves_printed_there():
    found = page_map(
        score("1", "2", "3", "4"),
        review(line(100, "12", FULL), [], line(100, "3", ["A", "Piano", "Piano.2"]) + line(400, "4", FULL)),
    )
    json.dumps(found)
    first, empty, last = found["pages"]
    assert (first["page"], first["width"], first["height"]) == (1, 600, 800)
    assert [(b["bar"], b["label"], b["line"]) for b in first["bars"]] == [(1, "1", 0), (2, "2", 0)]
    assert first["bars"][1]["staves"][0] == dict(staff=1, x=150, y=100, w=100, h=20)
    assert empty["bars"] == []  # a page without music
    assert [(b["bar"], b["line"], [s["staff"] for s in b["staves"]]) for b in last["bars"]] == [
        (3, 1, [2, 3, 4]), (4, 2, [1, 2, 3, 4]),
    ]


def test_a_bar_is_counted_on_the_staves_printed_there():
    read = review(line(100, "125", FULL) + line(400, "6", ["Alto", "Piano", "Piano.2"]))
    assert staff_bars(score("1", "2", "3", "4", "5", "6"), read) == [4, 4, 4, 4, 4, 3]


def test_the_bars_of_a_long_rest_share_its_box():
    (page,) = page_map(score("1", "2", "3", "4", "5"), review(line(100, "125", FULL)))["pages"]
    assert [(b["bar"], b["staves"][0]["x"], b["staves"][0]["w"]) for b in page["bars"]] == [
        (1, 50, 100), (2, 150, 33.3), (3, 183.3, 33.3), (4, 216.7, 33.3), (5, 250, 100),
    ]


def test_every_bar_keeps_a_place_when_the_numbers_do_not_match():
    (page,) = page_map(score("1", "2", "3"), review(line(100, "78", FULL)))["pages"]
    assert sorted(b["bar"] for b in page["bars"]) == [1, 2, 3]


def test_a_staff_in_doubt_is_the_only_one_circled():
    """The line shows one voice and the piano, and the page doesn't say which voice it is."""

    def circled(spot):
        doubt = dict(kind="part", bar="3", bars=["3"], staves=["Soprano", "Alto"], page=0, spot=spot)
        read = review(line(100, "12", FULL) + line(400, "34", ["Alto", "Piano", "Piano.2"]), questions=[doubt])
        (q,) = reading_questions(score("1", "2", "3", "4"), read)
        return q["barIndexes"], [(s["partName"], s["staff"]) for s in q["staves"]]

    assert circled([[55, 401, 140, 419]]) == ([3, 4], [("Alto", 1)])
    # Without a place on the page, every staff the line shows.
    assert circled([]) == ([3, 4], [("Alto", 1), ("Piano", 1), ("Piano", 2)])
