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
from .validate import Validation


class ImportErrorCode(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class Staff(BaseModel):
    partId: str
    partName: str
    staff: int
    staffCount: int


class PdfQuestion(BaseModel):
    id: str
    kind: str
    bar: str | None
    bars: list[str]
    barIndexes: list[int]
    staves: list[Staff]
    need: Literal["fix", "check"] | None = None
    category: str | None = None
    beforeBar: bool | None = None  # insertion before the first matched measure
    why: str | None = None  # the PDF reader's own explanation, word for word


class Rule(BaseModel):
    baseCredits: int
    circledBarsPerCredit: int
    rateVersion: str


class PdfImportQuote(BaseModel):
    quoteId: str
    barRanges: list[tuple[int, int]]
    bars: int
    circledBars: int
    credits: int
    rule: Rule
    balance: int
    etaSeconds: int
    expiresAt: str


def _staff_bars(q: PdfQuestion):
    return {(i, s.partId, s.staff) for i in q.barIndexes for s in q.staves}


def _system_bars(review: FermataReview):
    # A place has one box per staff. Its horizontal extent repeats across
    # the staves, and the next system starts back at the left margin.
    systems = {}
    for page in review.pages:
        current = []
        previous = None
        for box in page.bars:
            pos = (box.number, box.bbox[0], box.bbox[2])
            if pos == previous:
                continue
            if previous and pos[1] < previous[2] - 0.5:
                current = []
            current.append(box.number)
            systems[page.page - 1, box.number] = current
            previous = pos
    return systems


def _missing_bars(gate):
    # The gate also emits a total-count diagnostic. Each unpaired PDF
    # bar has a page, whereas the total and extra file bars do not.
    remaining = sum(p.category == "bars" and not p.bars and p.page is not None for p in gate.p1)
    previous_pdf = 0
    previous_file = None
    for file_index, pdf_index in sorted(gate.line_up.items()):
        if pdf_index is None:
            continue  # extra file bars already have their own whole-bar questions
        for _ in range(pdf_index - previous_pdf - 1):
            yield previous_file or file_index, previous_file is None
            remaining -= 1
        previous_pdf, previous_file = pdf_index, file_index
    # No following match reveals the trailing gap. Each remaining PDF
    # diagnostic is an insertion, regardless of extra bars elsewhere.
    for _ in range(remaining):
        yield previous_file or 1, previous_file is None


def _staves(score: FullScore) -> list[Staff]:
    return [
        Staff(partId=part["id"], partName=part["name"], staff=num, staffCount=part["staves"])
        for part in score.parts
        for num in range(1, part["staves"] + 1)
    ]


def reading_questions(score: FullScore, review: FermataReview, gate: Validation) -> list[dict]:
    """Only return card fields. Gate details stay private."""
    indexes = defaultdict(list)
    for m in score.measures:
        indexes[m["number"]].append(m["index"])
    staves = _staves(score)
    aliases = {}
    parts = {part["id"]: part for part in score.parts}
    for staff in staves:
        part = parts[staff.partId]
        for name in (part["id"], part["name"], part["abbreviation"]):
            if name:
                aliases.setdefault(name, staff)
                aliases[f"{name}.{staff.staff}"] = staff

    systems = _system_bars(review)
    # Reader labels can differ from MusicXML ids. Infer unknown names
    # from the vertical order on a complete system.
    for page in review.pages:
        place = defaultdict(list)
        for box in page.bars:
            place[box.number].append(box)
        for boxes in place.values():
            if len(boxes) == len(staves):
                for box, staff in zip(sorted(boxes, key=lambda b: b.bbox[1]), staves, strict=True):
                    aliases.setdefault(box.staff, staff)

    questions = []
    covered = set()
    for q in review.questions:
        labels = q.bars or [q.bar]
        if q.kind == "part":
            labels = systems.get((q.page, q.bar), labels)
        bars = sorted({i for n in labels for i in indexes[n]})
        named = [aliases[s] for s in q.staves if s in aliases]
        item = PdfQuestion(
            id=q.id,
            kind=q.kind,
            bar=labels[0],
            bars=labels,
            barIndexes=bars,
            staves=staves if q.kind == "part" else named or staves,
            why=q.why or None,
        )
        questions.append(item)
        covered.update(_staff_bars(item))
    return _dump(questions + _gate_questions(score, gate, covered))


def _dump(questions):
    return [q.model_dump(exclude_none=True) | {"bar": q.bar} for q in questions]


def _gate_questions(score, gate, covered):
    numbers = {m["index"]: m["number"] for m in score.measures}
    staves = _staves(score)
    questions = []
    outside = False
    for j, p in enumerate(gate.p1):
        if p.category == "bars" and not p.bars:
            continue
        if not p.bars:
            if outside:
                continue
            outside = True
        labels = [numbers[i] for i in p.bars]
        named = [staves[s - 1] for s in p.staves if 1 <= s <= len(staves)]
        item = PdfQuestion(
            id=f"check-{j}",
            kind="check",
            need="fix",
            category=p.category,
            bar=labels[0] if labels else None,
            bars=labels,
            barIndexes=p.bars,
            staves=(named or staves) if labels else [],
        )
        if labels and _staff_bars(item) <= covered:
            continue
        questions.append(item)
    for j, (i, before) in enumerate(_missing_bars(gate)):
        # Each insertion costs one spot, including one before the first bar.
        questions.append(
            PdfQuestion(
                id=f"check-missing-{j}",
                kind="check",
                need="fix",
                category="bars",
                bar=numbers[i],
                bars=[numbers[i]],
                barIndexes=[i],
                beforeBar=True if before else None,
                staves=[],
            )
        )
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
    spots = set()
    missing = 0
    outside = False
    for raw in record["questions"]:
        q = PdfQuestion.model_validate(raw)
        if not q.barIndexes:
            outside = True
        elif not q.staves:
            missing += int(bool(chosen.intersection(q.barIndexes)))
        else:
            spots.update(spot for spot in _staff_bars(q) if spot[0] in chosen)
    count = len(spots) + missing + int(outside)
    rule = Rule(
        baseCredits=int(os.getenv("PDF_IMPORT_BASE_CREDITS", "25")),
        circledBarsPerCredit=int(os.getenv("PDF_IMPORT_CIRCLED_BARS_PER_CREDIT", "3")),
        rateVersion=os.getenv("PDF_IMPORT_RATE_VERSION", "2026-12-20"),
    )
    credits = rule.baseCredits + math.ceil(count / rule.circledBarsPerCredit)
    budget = Decimal(os.getenv("PDF_IMPORT_BUDGET_USD_PER_CREDIT", "0.10")) * credits
    fake = os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") == "fake"
    quote = PdfImportQuote(
        quoteId=quote_id,
        barRanges=ranges,
        bars=len(chosen),
        circledBars=count,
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
