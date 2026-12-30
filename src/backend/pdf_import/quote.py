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
from .places import Staff, bar_places, doubtful_staves, mapped_boxes, occurrence, places, score_staves, staff_names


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
    blocked: Literal["free_plan", "not_enough_credits"] | None = None  # credits.start_block
    etaSeconds: int
    expiresAt: str


def _visible_runs(bars, doubtful, visible):
    """A question pairs every bar with every listed staff. Split at gaps and changes of staff."""
    wanted = {(s.partId, s.staff) for s in doubtful}
    runs = []
    run = []
    for i in sorted(set(bars)):
        rows = wanted & visible[i]
        if not rows:
            continue
        if not run or i != run[-1] + 1 or rows != runs[-1][0]:
            run = []
            runs.append((rows, run))
        run.append(i)
    return runs


def reading_questions(score: FullScore, review: FermataReview) -> list[dict]:
    """The reader's own doubts: the bars it couldn't read, and those it read but isn't sure of."""
    found = places(review)
    names = staff_names(score, found)
    staves = score_staves(score)
    printed = {i: found[k] for i, k in enumerate(bar_places(score, found), 1)}
    labels = {m["index"]: m["number"] for m in score.measures}
    indexes = defaultdict(list)
    lines = defaultdict(list)
    visible = {}
    for i, place in printed.items():
        indexes[labels[i]].append(i)
        lines[place.line].append(i)
        visible[i] = {(s.partId, s.staff) for _, s in mapped_boxes(place, names)}

    questions = []
    for q in review.questions:
        page = q.page + 1  # questions use zero-based pages
        anchor = occurrence(indexes[q.bar], printed, page, q.spot)
        if anchor is None:
            continue
        doubtful = [names[s] for s in q.staves if s in names]
        if q.kind == "part":
            # The voices in q.staves are alternatives. The spot identifies the printed row of this system.
            bars = lines[printed[anchor].line]
            if q.spot:
                doubtful = doubtful_staves([printed[i] for i in bars], names, q.spot)
            elif doubtful:
                # A part question without a spot applies to the printed system as a whole.
                doubtful = staves
        else:
            bars = []
            for label in q.bars or [q.bar]:
                # Follow an explicit run from its resolved start, including across a page turn.
                if label == q.bar and not bars:
                    i = anchor
                elif bars and labels.get(bars[-1] + 1) == label:
                    i = bars[-1] + 1
                else:
                    i = occurrence(indexes[label], printed, page, q.spot)
                if i is not None:
                    bars.append(i)

        groups = _visible_runs(bars, doubtful, visible)
        for rows, group in groups:
            question = PdfQuestion(
                id=q.id if len(groups) == 1 else f"{q.id}:{group[0]}",
                kind=q.kind,
                bar=labels[group[0]],
                bars=[labels[i] for i in group],
                barIndexes=group,
                staves=[s for s in staves if (s.partId, s.staff) in rows],
                why=q.why or None,
            )
            questions.append(question.model_dump(exclude_none=True))
    return questions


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
