"""Public PDF import contracts. Storage-only fields never enter these responses."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import BaseModel, model_serializer

from .quote import ImportErrorCode, PdfQuestion


class PdfImportAvailability(BaseModel):
    enabled: bool
    maxBytes: int
    maxPages: int


class PdfFile(BaseModel):
    name: str
    bytes: int
    pageCount: int


class PdfPart(BaseModel):
    partId: str
    name: str
    staves: int


class PdfDraftInfo(BaseModel):
    title: str | None
    composer: str | None
    lyricist: str | None
    parts: list[PdfPart]


class PdfRepair(BaseModel):
    attempt: int
    barRanges: list[tuple[int, int]]
    title: str
    credits: int
    stage: Literal["starting", "working", "checking", "saving"]
    fraction: float
    etaSeconds: int | None
    startedAt: str
    stopRequested: bool


class PdfResult(BaseModel):
    scoreId: str
    bars: int
    parts: list[str]
    rounds: int
    charged: int


class PdfRoundSummary(BaseModel):
    round: int
    fixed: bool
    charged: int
    chargedSoFar: int
    itemsLeft: int


class ScoreSoFar(BaseModel):
    round: int


class PdfError(BaseModel):
    code: str


class PdfImport(BaseModel):
    id: str
    sessionId: str
    status: Literal["choosing", "repairing", "done", "refused", "failed", "stopped", "cancelled", "expired"]
    createdAt: str
    updatedAt: str
    expiresAt: str | None
    round: int
    file: PdfFile
    chosenBars: list[tuple[int, int]] | None
    questions: list[PdfQuestion]
    draft: PdfDraftInfo | None
    repair: PdfRepair | None
    lastRound: PdfRoundSummary | None
    scoreSoFar: ScoreSoFar | None
    result: PdfResult | None
    error: PdfError | None
    # Fake repair does not generate a chat-model message.
    followUp: None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        value = handler(self)
        for question in value.get("questions", []):
            for optional in ("need", "category"):
                if question.get(optional) is None:
                    question.pop(optional, None)
        return value


def stage_pdf(source: BinaryIO, path: Path, max_bytes: int) -> tuple[int, str]:
    """Stream into a request-owned temporary directory before calling the reader."""
    digest = hashlib.sha256()
    size = 0
    with path.open("xb") as target:
        while chunk := source.read(min(1024 * 1024, max_bytes - size + 1)):
            size += len(chunk)
            if size > max_bytes:
                raise ImportErrorCode(413, "pdf_too_large")
            target.write(chunk)
            digest.update(chunk)
    with path.open("rb") as staged:
        if staged.read(4) != b"%PDF":
            raise ImportErrorCode(400, "not_pdf")
    return size, digest.hexdigest()
