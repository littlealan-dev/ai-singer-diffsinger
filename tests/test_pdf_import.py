"""B1 PDF import tests use local fixtures and fake repair only."""

from datetime import datetime, timedelta, timezone

import pytest

from src.backend.pdf_import.fermata import FermataReview
from src.backend.pdf_import.quote import (
    ImportErrorCode,
    PdfImportQuote,
    check_quote,
    make_quote,
    reading_questions,
)
from src.backend.pdf_import.validate import Problem, Validation
from src.musicxml.full_score import FullScore

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _record(**changes):
    return dict(id="import", uid="owner", status="choosing", round=1, barCount=4, questions=[]) | changes


def _review():
    def question(kind, number):
        return dict(
            id=kind,
            kind=kind,
            bar=number,
            bars=[number],
            staves=["Keys.2"],
            ask="private",
            why="private",
            page=0,
            spot=[],
            choices=[],
        )

    return FermataReview.model_validate(
        dict(
            copyistRev="example",
            readerVersion="1",
            musicxml="",
            fmn="",
            refusal=None,
            pages=[
                dict(
                    page=1,
                    width_pt=600,
                    height_pt=800,
                    systems=2,
                    bars=[
                        dict(number=str(i), staff=f"Keys.{s}", bbox=[x, y + s * 25, x + 100, y + s * 25 + 20])
                        for i in range(4)
                        for s in (1, 2)
                        for x, y in [(i % 2 * 100, i // 2 * 200)]
                    ],
                )
            ],
            questions=[question("part", "0"), question("ink", "2")],
            latent=[question("other", "3")],
            unread=[],
            stats=dict(ms=10, systems=2, bars=4, notes=4, syllables=1),
        )
    )


def _score():
    return FullScore(
        "example",
        {},
        [dict(id="P1", name="Keys", abbreviation="K", staves=2)],
        [dict(index=i + 1, number=str(i)) for i in range(4)],
        [],
    )


def test_circles_use_score_order_and_hide_private_details():
    gate = Validation(
        p1=[
            Problem("notes", [3], [2], 1, "overlap"),
            Problem("lyrics", [3, 4], [2], 1, "private"),
            Problem("signs", [4], [2], 1, "same staff-bar"),
            Problem("words", [], [], 1, "private"),
            Problem("words", [], [], 1, "private"),
        ]
    )
    questions = reading_questions(_score(), _review(), gate)
    assert [q["kind"] for q in questions] == ["part", "ink", "check", "check", "check"]
    assert questions[0]["barIndexes"] == [1, 2] and questions[0]["bars"] == ["0", "1"]
    assert len(questions[0]["staves"]) == 2
    assert questions[1]["staves"] == [dict(partId="P1", partName="Keys", staff=2, staffCount=2)]
    assert questions[2]["need"] == "fix" and questions[2]["category"] == "lyrics"
    assert questions[-1]["bar"] is None and questions[-1]["barIndexes"] == []
    assert "private" not in str(questions)
    record = _record(questions=questions)
    # Four staff-bars on the first system, two on the second and one title.
    for ranges, spots, cost in [([[1, 4]], 7, 28), ([[2, 2], [4, 4]], 4, 27), ([[3, 3]], 2, 26)]:
        quote = make_quote(record, {"barRanges": ranges}, "example", 50, NOW)
        assert quote["circledBars"] == spots and quote["credits"] == cost
        assert quote["budgetUsd"] == cost / 10
        assert quote["bars"] == sum(b - a + 1 for a, b in ranges)
        assert set(PdfImportQuote.model_validate(quote).model_dump(mode="json")) == {
            "quoteId",
            "barRanges",
            "bars",
            "circledBars",
            "credits",
            "rule",
            "balance",
            "etaSeconds",
            "expiresAt",
        }
        assert quote["rule"] == dict(baseCredits=25, circledBarsPerCredit=3, rateVersion="2026-12-20")


def test_unaligned_bars_are_paired_before_charging():
    review = _review()
    review.questions = []
    gate = Validation(
        line_up={1: 1, 2: None, 3: 3, 4: 5},
        p1=[
            Problem("bars", [], [], None, "totals"),
            Problem("bars", [], [], 1, "missing"),
            Problem("bars", [2], [], None, "extra"),
            Problem("bars", [], [], 1, "missing"),
        ],
    )
    questions = reading_questions(_score(), review, gate)
    assert len(questions) == 2
    quote = make_quote(_record(questions=questions), {"barRanges": [[1, 4]]}, "example", 50, NOW)
    assert quote["circledBars"] == 3


@pytest.mark.parametrize(
    "ranges",
    [None, [], [[1, 2], [2, 3]], [[0, 3]], [[1, 5]], [[4, 3]], [[3, 4], [1, 2]], [[True, 2]], [[1, 2, 3]]],
)
def test_invalid_bars(ranges):
    with pytest.raises(ImportErrorCode, match="bars_invalid") as exc:
        make_quote(_record(), {"barRanges": ranges}, "example", 50, NOW)
    assert exc.value.status == 400


def test_round_two_does_not_accept_round_one_quotes():
    with pytest.raises(ImportErrorCode, match="bars_invalid"):
        make_quote(_record(round=2), {"barRanges": [[1, 2]]}, "example", 50, NOW)
    with pytest.raises(ImportErrorCode, match="import_not_choosing"):
        make_quote(_record(round=2), {}, "example", 50, NOW)


def test_repair_requires_current_quote_matching_credits_and_title():
    record = _record()
    quote = make_quote(record, {"barRanges": [[1, 2]]}, "example", 40, NOW)
    assert quote["credits"] == 25
    body = dict(quoteId="example", credits=25, title="  Example  ")
    assert check_quote(record, quote, body, NOW) == "Example"
    with pytest.raises(ImportErrorCode, match="quote_expired"):
        check_quote(record, quote, body, NOW + timedelta(minutes=30))
    with pytest.raises(ImportErrorCode, match="quote_expired"):
        check_quote(dict(record, id="another"), quote, body, NOW)
    with pytest.raises(ImportErrorCode, match="quote_changed"):
        check_quote(record, quote, dict(body, credits=24), NOW)
    for title in ("   ", "a" * 121, None):
        with pytest.raises(ImportErrorCode, match="title_invalid"):
            check_quote(record, quote, dict(body, title=title), NOW)


def test_public_import_contract_hides_server_fields():
    from src.backend.pdf_import.api import PdfImport, PdfImportAvailability

    availability = PdfImportAvailability(enabled=True, maxBytes=20 * 1024 * 1024, maxPages=40)
    assert set(availability.model_dump()) == {"enabled", "maxBytes", "maxPages"}
    stamp = NOW.isoformat()
    qs = reading_questions(_score(), _review(), Validation(p1=[Problem("words", [], [], 1, "private")]))
    doc = _record(
        sessionId="song",
        createdAt=stamp,
        updatedAt=stamp,
        expiresAt=stamp,
        file=dict(name="example.pdf", bytes=250, pageCount=1, path="private", sha256="private"),
        chosenBars=None,
        questions=qs,
        fermata={"reviewPath": "private"},
        draft=dict(
            title="Example", composer=None, lyricist=None, parts=[dict(partId="P1", name="Keys", staves=2)]
        ),
        repair=None,
        lastRound=None,
        scoreSoFar=None,
        result=None,
        error=None,
        followUp=None,
    )
    expected = {
        "id",
        "sessionId",
        "status",
        "createdAt",
        "updatedAt",
        "expiresAt",
        "round",
        "file",
        "chosenBars",
        "questions",
        "draft",
        "repair",
        "lastRound",
        "scoreSoFar",
        "result",
        "error",
        "followUp",
    }
    assert set(PdfImport.model_json_schema()["properties"]) == expected
    choosing = PdfImport.model_validate(doc).model_dump(mode="json")
    assert set(choosing) == expected
    assert choosing["file"] == {"name": "example.pdf", "bytes": 250, "pageCount": 1}
    assert choosing["draft"] == doc["draft"]
    assert choosing["questions"] == qs
    regular = {"id", "kind", "bar", "bars", "barIndexes", "staves"}
    assert set(qs[0]) == regular
    assert set(qs[-1]) == regular | {"need", "category"} and qs[-1]["bar"] is None
    assert set(qs[0]["staves"][0]) == {"partId", "partName", "staff", "staffCount"}
    repair = dict(
        attempt=1,
        barRanges=[[1, 2]],
        title="Example",
        credits=27,
        stage="saving",
        fraction=0.95,
        etaSeconds=0,
        startedAt=stamp,
        stopRequested=False,
    )
    result = dict(scoreId="score", bars=2, parts=["Keys"], rounds=1, charged=27)
    doc.update(
        status="done",
        expiresAt=None,
        chosenBars=[[1, 2]],
        repair=dict(repair, budgetUsd=2.7, reservationId="private", quoteId="private"),
        result=dict(result, musicxmlPath="private", fullScorePath="private", changes=[]),
    )
    done = PdfImport.model_validate(doc).model_dump(mode="json")
    assert set(done) == expected
    assert done["repair"] == repair and done["result"] == result
    assert done["chosenBars"] == [[1, 2]] and done["followUp"] is None
    assert "private" not in str(done)


def test_stage_pdf_limits_bytes_and_checks_the_header(tmp_path):
    import hashlib
    from io import BytesIO

    from src.backend.pdf_import.api import stage_pdf

    content = b"%PDF-1.4"
    path = tmp_path / "source.pdf"
    assert stage_pdf(BytesIO(content), path, len(content)) == (
        len(content),
        hashlib.sha256(content).hexdigest(),
    )
    assert path.read_bytes() == content
    large = BytesIO(content + b"extra")
    with pytest.raises(ImportErrorCode, match="pdf_too_large") as exc:
        stage_pdf(large, tmp_path / "large.pdf", len(content))
    assert exc.value.status == 413 and large.tell() == len(content) + 1
    with pytest.raises(ImportErrorCode, match="not_pdf") as exc:
        stage_pdf(BytesIO(b"invalid"), tmp_path / "invalid.pdf", len(content))
    assert exc.value.status == 400
