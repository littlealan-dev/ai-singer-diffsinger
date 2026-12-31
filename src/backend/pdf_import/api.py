"""Public PDF import contracts. Storage-only fields never enter these responses."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import asdict
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO, Literal
from uuid import uuid4

import pypdfium2 as pdfium
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from google.api_core.exceptions import NotFound
from lxml import etree
from pydantic import BaseModel, model_serializer, model_validator

from src.backend import credits
from src.backend.sing_all import available_balance_from_user
from src.mcp.logging_utils import set_log_context
from src.musicxml.full_score import full_score_from_musicxml

from . import fermata, feedback, job
from .finish import finish
from .logs import follow, log_error, original
from .places import page_map, staff_bars
from .quote import PdfImportQuote, PdfQuestion, make_quote, reading_questions
from .records import ImportErrorCode, encoded, event, now, prefix, read
from .repair import live_file
from .store import Store, ended
from .validate import Validation, long_rests, split_bars, validate
from .validate.marks import _pdfium_lock

logger = logging.getLogger(__name__)
MUSICXML = "application/vnd.recordare.musicxml+xml"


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


class PdfNote(BaseModel):
    at: str
    text: str


class LiveScore(BaseModel):
    version: int
    at: str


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
    # What the agent is doing, in its own words, in order.
    notes: list[PdfNote] = []
    liveScore: LiveScore | None = None


class PdfResult(BaseModel):
    scoreId: str
    bars: int
    parts: list[str]
    rounds: int
    charged: int


class PdfRoundSummary(BaseModel):
    round: int
    fixed: bool
    reason: Literal["budget", "time", "gave_up"]
    charged: int
    chargedSoFar: int
    itemsLeft: int


class ScoreSoFar(BaseModel):
    round: int


class PdfError(BaseModel):
    code: str


class PdfFeedback(BaseModel):
    """The rating form of a converted score. `credits`: what sending it gives now, or what it gave."""

    credits: int
    until: str | None
    rating: int | None


class FollowUp(BaseModel):
    """The chat model's message at the end. The Song's history holds it too."""

    id: str
    role: Literal["assistant"]
    content: str
    timestamp: str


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
    # Null for a fake repair, and when the chat model could not answer.
    followUp: FollowUp | None
    # False when no Convert can carry on from here: resuming the agent isn't built yet.
    canContinue: bool = True
    feedback: PdfFeedback | None

    @model_validator(mode="before")
    @classmethod
    def _feedback(cls, record):
        return record | {"feedback": feedback.view(record)}

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        value = handler(self)
        for question in value.get("questions", []):
            for optional in ("need", "why"):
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


def availability(uid, email):
    allow = {v.strip() for v in os.getenv("PDF_IMPORT_ALLOWLIST", "").split(",") if v.strip()}
    enabled = os.getenv("PDF_IMPORT_ENABLED", "").strip().lower() in {"1", "true", "yes"}
    return PdfImportAvailability(
        enabled=enabled
        and (
            not allow or uid in allow or (email or "").casefold() in {a.casefold() for a in allow if "@" in a}
        ),
        maxBytes=int(os.getenv("PDF_MAX_BYTES", 20 * 1024 * 1024)),
        maxPages=int(os.getenv("PDF_MAX_PAGES", 40)),
    )


def _inspect(path, max_pages):
    with _pdfium_lock:
        try:
            with pdfium.PdfDocument(path) as doc:
                count = len(doc)
                producer = doc.get_metadata_dict().get("Producer", "")
                # Log a known application family only, never arbitrary PDF metadata.
                family = next(
                    (
                        n
                        for n in ("MuseScore", "Finale", "Sibelius", "Dorico", "LilyPond")
                        if n.lower() in producer.lower()
                    ),
                    "other",
                )
                return count, family, "pdf_too_many_pages" if count > max_pages else None, None
        except pdfium.PdfiumError as exc:
            code = "pdf_encrypted" if exc.err_code == pdfium.raw.FPDF_ERR_PASSWORD else "pdf_unreadable"
            log_error("pdf_not_opened", exc, logging.WARNING, code=code)
            return 0, "unknown", code, original(exc)


def _gate(facts, draft, path):
    try:
        checked = validate(facts, draft, path)
        if not checked.p0:
            return checked
        logger.warning(
            "pdf_import_validation_failed p0=%d first=%s", len(checked.p0), [p.detail for p in checked.p0[:5]]
        )
        return Validation(p0=checked.p0)
    except Exception as exc:
        log_error("validation_failed", exc, logging.WARNING)
        return Validation()


def _read(record, path, limits):
    count, producer, refusal, detail = _inspect(path, limits.maxPages)
    record["file"].update(pageCount=count)
    record["fermata"]["producer"] = producer
    pdf = path.read_bytes()
    assets = {"source.pdf": pdf}
    if not refusal:
        try:
            review = fermata.read(pdf)
            assets["review.json"] = review.model_dump_json(by_alias=True).encode()
            record["fermata"].update(
                copyistRev=review.copyist_rev,
                readerVersion=review.reader_version,
                readMs=review.stats.ms,
                musicPages=review.music_pages,
                staffBars=review.staff_bars,
                unreadStaffBars=review.unread_staff_bars,
                reviewPath=prefix(record) + "review.json",
            )
            if review.refusal:
                detail = review.refusal.reason
                reason = detail.lower()
                refusal = (
                    "pdf_scanned"
                    if any(t in reason for t in ("no staves", "scan", "no vector"))
                    else "pdf_unreadable"
                )
            else:
                draft = path.with_name("draft.musicxml")
                draft.write_text(review.musicxml, encoding="utf-8")
                score = full_score_from_musicxml(draft)
                facts = long_rests.write_out(split_bars.join(fermata.facts(pdf)))
                gate = _gate(facts, draft, path)
                assets.update(
                    {
                        "draft.musicxml": draft.read_bytes(),
                        "facts_full.json": json.dumps(facts).encode(),
                        "draft_gate.json": json.dumps(asdict(gate)).encode(),
                        "pages.json": json.dumps(page_map(score, review)).encode(),
                    }
                )
                info = PdfDraftInfo(
                    **score.meta,
                    parts=[PdfPart(partId=p["id"], name=p["name"], staves=p["staves"]) for p in score.parts],
                )
                record.update(
                    draft=info.model_dump(),
                    barCount=len(score.measures),
                    staffBars=staff_bars(score, review),
                    questions=reading_questions(score, review),
                )
        except fermata.FermataUnavailable as exc:
            raise ImportErrorCode(503, "reader_unavailable") from exc
        except fermata.PdfTooLarge as exc:
            raise ImportErrorCode(413, "pdf_too_large") from exc
        except (ValueError, TypeError, KeyError, ArithmeticError, etree.XMLSyntaxError) as exc:
            log_error("pdf_not_read", exc, logging.WARNING)
            refusal, detail = "pdf_unreadable", original(exc)
    if refusal:
        record.update(status="refused", error=dict(code=refusal), expiresAt=None, **ended("reader"))
        record["fermata"].update(refusal=refusal, refusalDetail=detail)
    return assets


def _persist(store, record, assets):
    try:
        for name, data in assets.items():
            store.put(record, name, data)
        created = store.create(record)
    except Exception:
        # A transaction can succeed despite a lost reply. Never remove its files.
        if not store.ref(record["id"]).get().exists:
            store.delete_files(record)
        raise
    if created["id"] != record["id"]:
        store.delete_files(record)
        return created
    f = record["fermata"]
    if created["status"] == "refused":
        event(
            record,
            "refused",
            code=record["error"]["code"],
            detail=f["refusalDetail"],
            producer=f["producer"],
            pages=record["file"]["pageCount"],
        )
    else:
        event(
            record,
            "created",
            pages=record["file"]["pageCount"],
            music_pages=f["musicPages"],
            bars=record["barCount"],
            questions=len(record["questions"]),
            read_ms=f["readMs"],
            producer=f["producer"],
        )
    return created


def _keep_rejected(store, record, path, exc):
    """The reader or our code failed, so there is no import. Keep the PDF and the error for a support case."""
    try:
        record.update(status="rejected", expiresAt=None, **ended("reader"))
        record["error"] = {"code": getattr(exc, "code", "error"), "step": "read", "message": original(exc)}
        store.put(record, "source.pdf", path.read_bytes())
        store.ref(record["id"]).set(encoded(record))
    except Exception as failure:
        log_error("not_kept", failure)


def _get(store, identifier, uid):
    return job.refresh(store, store.get(identifier, uid))


def song_is_converting(settings, uid, session_id):
    store = Store(settings)
    active = (store.db.collection("users").document(uid).get().to_dict() or {}).get("activePdfImportId")
    record = read(store.ref(active)) if active else {}
    if record.get("sessionId") != session_id:
        return False
    return job.refresh(store, record)["status"] == "repairing"  # ends a repair whose server died


async def replace_choice(settings, identifier, uid):
    """Another score takes the place of the PDF whose pages are being chosen. A conversion is never stopped."""
    store = Store(settings)
    record = await asyncio.to_thread(_get, store, identifier, uid)
    if record["status"] == "choosing":
        try:
            record = await asyncio.to_thread(store.end_choice, record, "cancelled", "replace")
        except ImportErrorCode:  # Convert was pressed in another tab just now
            record = await asyncio.to_thread(store.get, identifier, uid)
    if record["status"] == "repairing":
        raise ImportErrorCode(409, "song_busy")


async def _body(request, code):
    try:
        data = await request.json()
    except (ValueError, UnicodeError) as exc:
        raise ImportErrorCode(400, code) from exc
    if not isinstance(data, dict):
        raise ImportErrorCode(400, code)
    return data


def register(app, authenticate, require_credits, get_session, work_running, commit, explain, require_job):
    router = APIRouter()

    @app.exception_handler(ImportErrorCode)
    async def error_response(request, exc):
        # Everything the user gets as an error, with what caused it.
        route = getattr(request.scope.get("route"), "path", "")
        level = logging.ERROR if exc.status >= 500 else logging.WARNING
        log_error("rejected", exc, level, code=exc.code, status=exc.status, method=request.method, route=route)
        return JSONResponse({"code": exc.code}, status_code=exc.status)

    @router.get("/pdf-imports/availability")
    async def available(request: Request) -> PdfImportAvailability:
        return availability(*await authenticate(request))

    async def context(request):
        uid, email = await authenticate(request)
        set_log_context(user_id=uid)
        limits = availability(uid, email)
        if not limits.enabled:
            raise ImportErrorCode(403, "pdf_import_disabled")
        return uid, email, limits, Store(request.app.state.settings)

    async def load(request, identifier):
        uid, _, _, store = await context(request)
        set_log_context(job_id=f"pdf-import-{identifier}")
        record = await asyncio.to_thread(_get, store, identifier, uid)
        follow(record)
        return store, record

    @router.post("/sessions/{session_id}/pdf-imports", status_code=201)
    async def create(
        request: Request,
        session_id: str,
        file: Annotated[UploadFile, File()],
        replace: Annotated[str, Form()] = "",
    ) -> PdfImport:
        uid, email, limits, store = await context(request)
        set_log_context(session_id=session_id)
        try:
            state = await get_session(request.app.state.sessions, session_id, uid)
        except HTTPException as exc:
            raise ImportErrorCode(404, "import_not_found") from exc
        try:
            await require_credits(uid, email)
        except HTTPException as exc:
            raise ImportErrorCode(402, "credits_locked") from exc

        async def refuse_if_busy():
            """The user stops the work, or waits for it. Replacing the score never stops it."""
            if await asyncio.to_thread(
                work_running, request.app.state.settings, request.app.state.job_store, uid, session_id
            ):
                raise ImportErrorCode(409, "song_busy")

        await refuse_if_busy()
        replacing = replace.strip().lower() == "true"
        prior = None
        if state.active_pdf_import_id:
            prior = await asyncio.to_thread(_get, store, state.active_pdf_import_id, uid)
            if prior["status"] != "choosing":
                prior = None
        with TemporaryDirectory(dir=store.root.parent) as directory:
            path = Path(directory) / "source.pdf"
            size, digest = await asyncio.to_thread(stage_pdf, file.file, path, limits.maxBytes)
            if prior and not replacing and prior["file"]["sha256"] != digest:
                raise ImportErrorCode(409, "song_busy")
            stamp = now()
            record = dict(
                id=uuid4().hex,
                uid=uid,
                sessionId=session_id,
                status="choosing",
                createdAt=stamp.isoformat(),
                updatedAt=stamp.isoformat(),
                expiresAt=(stamp + timedelta(hours=24)).isoformat(),
                round=1,
                chosenBars=None,
                questions=[],
                draft=None,
                repair=None,
                lastRound=None,
                rounds=[],
                scoreSoFar=None,
                result=None,
                error=None,
                followUp=None,
                resume=None,
                fermata=dict(copyistRev=None, refusal=None),
            )
            record["file"] = dict(
                name=Path(file.filename or "score.pdf").name,
                bytes=size,
                sha256=digest,
                path=prefix(record) + "source.pdf",
            )
            follow(record)
            try:
                assets = await asyncio.to_thread(_read, record, path, limits)
            except Exception as exc:
                if not isinstance(exc, ImportErrorCode):
                    log_error("read_error", exc)
                if getattr(exc, "status", 500) >= 500:
                    await asyncio.to_thread(_keep_rejected, store, record, path, exc)
                raise
        if (
            prior
            and prior["file"]["sha256"] == digest
            and prior["fermata"]["copyistRev"] == record["fermata"]["copyistRev"]
        ):
            return PdfImport.model_validate(prior)
        await refuse_if_busy()  # work may have started while the PDF was read
        if prior and record["status"] != "refused":
            if not replacing:
                raise ImportErrorCode(409, "song_busy")
            await replace_choice(request.app.state.settings, prior["id"], uid)
        return PdfImport.model_validate(await asyncio.to_thread(_persist, store, record, assets))

    @router.get("/pdf-imports/{identifier}")
    async def get_import(request: Request, identifier: str) -> PdfImport:
        _, record = await load(request, identifier)
        return PdfImport.model_validate(record)

    @router.post("/pdf-imports/{identifier}/quote")
    async def quote(request: Request, identifier: str) -> PdfImportQuote:
        store, record = await load(request, identifier)
        body = await _body(request, "bars_invalid")
        user = await asyncio.to_thread(job.payer, record["uid"])
        data = make_quote(record, body, uuid4().hex, available_balance_from_user(user), now())
        data["blocked"] = credits.start_block(user, data["credits"])
        await asyncio.to_thread(store.save_quote, data)
        event(
            record,
            "quoted",
            bars=data["bars"],
            circled_bars=data["circledBars"],
            credits=data["credits"],
            budget_usd=data["budgetUsd"],
            blocked=data["blocked"],
            whole_score=sum(last - first + 1 for first, last in data["barRanges"]) == record["barCount"],
        )
        return PdfImportQuote.model_validate(data)

    @router.post("/pdf-imports/{identifier}/repair")
    async def repair(request: Request, identifier: str) -> PdfImport:
        store, record = await load(request, identifier)
        body = await _body(request, "title_invalid")
        producer = getattr(request.state, "user_display_name", "")
        return PdfImport.model_validate(await job.start(store, record, body, commit, explain, producer))

    async def file(store, record, name, media_type):
        if record["status"] in ("expired", "cancelled"):
            raise ImportErrorCode(410, "import_expired")
        try:
            data = await asyncio.to_thread(store.download, record, name)
        except (FileNotFoundError, NotFound) as exc:
            raise ImportErrorCode(410, "import_expired") from exc
        return Response(data, media_type=media_type)

    @router.get("/pdf-imports/{identifier}/source.pdf")
    async def source(request: Request, identifier: str):
        return await file(*await load(request, identifier), "source.pdf", "application/pdf")

    @router.get("/pdf-imports/{identifier}/pages")
    async def pages(request: Request, identifier: str):
        return await file(*await load(request, identifier), "pages.json", "application/json")

    @router.get("/pdf-imports/{identifier}/live-score/{version}.pdf")
    async def live_score(request: Request, identifier: str, version: int):
        store, record = await load(request, identifier)
        live = (record.get("repair") or {}).get("liveScore")
        # Only while the agent works: a stopped repair is free, and leaves the user nothing.
        if record["status"] != "repairing" or not live or not 1 <= version <= live["version"]:
            raise ImportErrorCode(409, "nothing_to_download")
        return await file(store, record, live_file(record, version), "application/pdf")

    @router.get("/pdf-imports/{identifier}/score-so-far.musicxml")
    async def score_so_far(request: Request, identifier: str):
        store, record = await load(request, identifier)
        if record["status"] not in ("expired", "cancelled") and not record.get("scoreSoFar"):
            raise ImportErrorCode(409, "nothing_to_download")
        return await file(store, record, "score_so_far.musicxml", MUSICXML)

    @router.post("/pdf-imports/{identifier}/stop")
    async def stop(request: Request, identifier: str) -> PdfImport:
        store, record = await load(request, identifier)
        if record["status"] == "repairing":
            record = await asyncio.to_thread(partial(finish, store, record, "stopped", by="user"))
        return PdfImport.model_validate(record)

    @router.post("/pdf-imports/{identifier}/feedback")
    async def give_feedback(request: Request, identifier: str) -> PdfImport:
        store, record = await load(request, identifier)
        body = await _body(request, "feedback_invalid")
        return PdfImport.model_validate(await asyncio.to_thread(feedback.submit, store, record, body))

    @router.delete("/pdf-imports/{identifier}")
    async def cancel(request: Request, identifier: str) -> PdfImport:
        store, record = await load(request, identifier)
        return PdfImport.model_validate(await asyncio.to_thread(store.end_choice, record, "cancelled", "user"))

    @router.post("/internal/pdf-imports/sweep", include_in_schema=False)
    async def sweep(request: Request):
        """The clean-up, called every 10 minutes."""
        await require_job(request)
        return await job.sweep(Store(request.app.state.settings), commit, explain)

    @router.post("/internal/pdf-imports/{identifier}/finish", include_in_schema=False)
    async def finish_repair(request: Request, identifier: str):
        """The repair job has saved its outcome. 409 while another call is finishing the same repair."""
        await require_job(request)
        store = Store(request.app.state.settings)
        record = await asyncio.to_thread(read, store.ref(identifier))
        if not record:
            raise ImportErrorCode(404, "import_not_found")
        follow(record)
        if record["status"] == "repairing" and not record["repair"].get("outcomeAt"):
            raise ImportErrorCode(400, "no_outcome")
        if not await job.complete(store, record, commit, explain):
            raise ImportErrorCode(409, "already_finishing")
        return {"status": "done"}

    app.include_router(router)
