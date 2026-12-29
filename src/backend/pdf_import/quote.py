"""Map reading questions to written bars and price the first repair round."""

from __future__ import annotations

import math
import os
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from src.musicxml.full_score import FullScore

from .budget import expected_seconds
from .fermata import FermataReview
from .places import Staff, doubtful_staves, places, printed_staves, score_staves, staff_names


class ImportErrorCode(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class PdfQuestion(BaseModel):
    id: str
    kind: str
    bar: str | None
    bars: list[str]
    barIndexes: list[int]
    staves: list[Staff]
    need: Literal["fix", "check"] | None = None
    why: str | None = None  # the PDF reader's own explanation, word for word


class Rule(BaseModel):
    baseCredits: int
    barsPerCredit: int
    circledBarsPerCredit: int
    rateVersion: str


class PdfImportQuote(BaseModel):
    quoteId: str
    barRanges: list[tuple[int, int]]
    bars: int  # each chosen bar once on every staff that is printed
    circledBars: int
    credits: int
    rule: Rule
    balance: int
    etaSeconds: int
    expiresAt: str


def reading_questions(score: FullScore, review: FermataReview) -> list[dict]:
    """The reader's own doubts: the bars it couldn't read, and those it read but isn't sure of."""
    indexes = defaultdict(list)
    for m in score.measures:
        indexes[m["number"]].append(m["index"])
    staves = score_staves(score)
    found = places(review)
    names = staff_names(score, found)
    lines = defaultdict(list)
    for place in found:
        lines[place.line].append(place.number)
    line_bars = {(p.page, p.number): lines[p.line] for p in found}

    questions = []
    for q in review.questions:
        labels = q.bars or [q.bar]
        doubtful = [names[s] for s in q.staves if s in names]
        if q.kind == "part":  # `staves` lists the voices it may be; the spot is the staff that is printed
            labels = line_bars.get((q.page + 1, q.bar), labels)
            doubtful = doubtful_staves(found, names, q.page + 1, q.spot)
        bars = sorted({i for n in labels for i in indexes[n]})
        if not bars:
            continue  # there is no bar to circle
        questions.append(
            PdfQuestion(
                id=q.id,
                kind=q.kind,
                bar=labels[0],
                bars=labels,
                barIndexes=bars,
                staves=doubtful or staves,
                why=q.why or None,
            )
        )
    return _dump(_on_paper(questions, printed_staves(score, found, names)))


def _on_paper(questions, printed):
    """Circle only what the PDF shows: a line may leave out staves that are silent there."""
    kept = []
    for q in questions:
        if q.staves and q.barIndexes and any(printed.get(i) for i in q.barIndexes):
            shown = set().union(*(printed.get(i, set()) for i in q.barIndexes))
            q.staves = [s for s in q.staves if (s.partId, s.staff) in shown]
            if not q.staves:
                continue
        kept.append(q)
    return kept


def _dump(questions):
    return [q.model_dump(exclude_none=True) | {"bar": q.bar} for q in questions]


def _chosen(ranges, count):
    if not isinstance(ranges, list) or not ranges:
        raise ImportErrorCode(400, "bars_invalid")
    end = 0
    chosen = set()
    for pair in ranges:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(type(n) is not int for n in pair)
            or not end < pair[0] <= pair[1] <= count
        ):
            raise ImportErrorCode(400, "bars_invalid")
        start, end = pair
        chosen.update(range(start, end + 1))
    return chosen


def make_quote(record: dict, body: dict, quote_id: str, balance: int, now: datetime) -> dict:
    """Build the persisted quote. Only the PdfImportQuote projection goes to the UI."""
    if record["status"] != "choosing":
        raise ImportErrorCode(409, "import_not_choosing")
    if record["round"] != 1:
        if "barRanges" in body:
            raise ImportErrorCode(400, "bars_invalid")
        # TODO: backend spec §8.10 — price saved rounds when resume is available.
        raise ImportErrorCode(409, "import_not_choosing")
    ranges = body.get("barRanges")
    chosen = _chosen(ranges, record["barCount"])
    circled = {
        (i, s.partId, s.staff)
        for q in map(PdfQuestion.model_validate, record["questions"])
        for i in chosen.intersection(q.barIndexes)
        for s in q.staves
    }
    bars = sum(record["staffBars"][i - 1] for i in chosen)
    rule = Rule(
        baseCredits=int(os.getenv("PDF_IMPORT_BASE_CREDITS", "20")),
        barsPerCredit=int(os.getenv("PDF_IMPORT_BARS_PER_CREDIT", "20")),
        circledBarsPerCredit=int(os.getenv("PDF_IMPORT_CIRCLED_BARS_PER_CREDIT", "1")),
        rateVersion=os.getenv("PDF_IMPORT_RATE_VERSION", "2026-12-29"),
    )
    credits = (
        rule.baseCredits
        + math.ceil(bars / rule.barsPerCredit)
        + math.ceil(len(circled) / rule.circledBarsPerCredit)
    )
    budget = Decimal(os.getenv("PDF_IMPORT_BUDGET_USD_PER_CREDIT", "0.11")) * credits
    fake = os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") == "fake"
    quote = PdfImportQuote(
        quoteId=quote_id,
        barRanges=ranges,
        bars=bars,
        circledBars=len(circled),
        credits=credits,
        rule=rule,
        balance=balance,
        etaSeconds=20 if fake else expected_seconds(float(budget)),
        expiresAt=(now + timedelta(minutes=30)).isoformat(),
    )
    return dict(
        quote.model_dump(mode="json"),
        importId=record["id"],
        uid=record["uid"],
        round=record["round"],
        budgetUsd=float(budget),
        rateVersion=rule.rateVersion,
        createdAt=now.isoformat(),
    )


def check_quote(record: dict, quote: dict | None, body: dict, now: datetime) -> str:
    if (
        not quote
        or quote["importId"] != record["id"]
        or quote["uid"] != record["uid"]
        or quote["round"] != record["round"]
        or quote["quoteId"] != body.get("quoteId")
        or datetime.fromisoformat(quote["expiresAt"]) <= now
    ):
        raise ImportErrorCode(409, "quote_expired")
    if type(body.get("credits")) is not int or body["credits"] != quote["credits"]:
        raise ImportErrorCode(409, "quote_changed")
    title = body.get("title")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
        raise ImportErrorCode(400, "title_invalid")
    return title.strip()
