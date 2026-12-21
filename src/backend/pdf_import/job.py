"""B1 background repair. No agent, model calls or mail."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import credits
from src.musicxml.full_score import full_score_from_musicxml

from .bars import trim_to_bars
from .finish import finish
from .quote import ImportErrorCode, check_quote
from .store import busy, encoded, event, history, now, read

logger = logging.getLogger(__name__)
_tasks = {}
FAKE_SECONDS = 20


class ImportStartGuard:
    """Check ownership and both concurrency limits before reserving anything."""

    def __init__(self, store, record, quote, title):
        self.store = store
        self.ref = store.ref(record["id"])
        self.user = store.user(record)
        self.song = store.session(record)
        self.quote = quote
        self.title = title
        self.reservation_id = f"pdf-import-{record['id']}-{record['round']}"

    def read(self, transaction):
        self.record = read(self.ref, transaction)
        q = self.quote
        if (
            self.record.get("status") != "choosing"
            or self.record["round"] != q["round"]
            or self.record["uid"] != q["uid"]
            or datetime.fromisoformat(self.record["expiresAt"]) <= now()
        ):
            return "import_not_choosing"
        if datetime.fromisoformat(q["expiresAt"]) <= now():
            return "quote_expired"
        state = read(self.song, transaction)
        user = read(self.user, transaction)
        if (
            state.get("userId") != q["uid"]
            or state.get("activePdfImportId") != self.record["id"]
            or busy(self.store.db, transaction, self.record, user)
        ):
            return "song_busy"
        active = user.get("activePdfImportId")
        if active and read(self.store.ref(active), transaction).get("status") == "repairing":
            return "repair_active"
        return None

    def write(self, transaction):
        q = self.quote
        stamp = now().isoformat()
        repair = dict(
            attempt=q["round"],
            quoteId=q["quoteId"],
            barRanges=q["barRanges"],
            title=self.title,
            credits=q["credits"],
            budgetUsd=q["budgetUsd"],
            reservationId=self.reservation_id,
            execution="inline",
            sandbox=None,
            spentUsd=0,
            stage="starting",
            fraction=0.0,
            etaSeconds=q["etaSeconds"],
            startedAt=stamp,
            heartbeatAt=stamp,
            stopRequested=False,
        )
        patch = dict(
            status="repairing",
            updatedAt=stamp,
            expiresAt=None,
            chosenBars=q["barRanges"],
            repair=repair,
            rateVersion=q["rateVersion"],
        )
        self.record.update(patch)
        transaction.update(self.ref, encoded(patch))
        active = dict(activePdfImportId=self.record["id"])
        transaction.update(self.user, active)
        transaction.update(self.song, dict(active, history=history(self.record, "repair_started")))


def reserve(store, record, body):
    if record["status"] != "choosing":
        raise ImportErrorCode(409, "import_not_choosing")
    quote = store.quote(body.get("quoteId"))
    title = check_quote(record, quote, body, now())
    guard = ImportStartGuard(store, record, quote, title)
    item = credits.ReservationItem(
        guard.reservation_id, quote["credits"], billing_components=("pdf_import",), job_kind="pdf_import"
    )
    result = credits.reserve_credits_for_items(
        record["uid"], [item], guard=guard, session_id=record["sessionId"], reservation_ttl_seconds=3 * 3600
    )
    if result.status == "refused":
        raise ImportErrorCode(409, result.reason)
    if result.status in ("overdrafted", "expired", "insufficient_balance"):
        raise ImportErrorCode(402, "insufficient_credits")
    if result.status != "reserved":
        raise RuntimeError("Could not reserve PDF import credits")
    event(
        guard.record, "repair_started", credits=quote["credits"], budget_usd=quote["budgetUsd"], model="fake"
    )
    return guard.record


def _progress(store, record, stage, fraction, eta):
    ref = store.ref(record["id"])

    @firestore.transactional
    def update(tx):
        current = read(ref, tx)
        if current["status"] != "repairing":
            return False
        if read(store.session(record), tx).get("activePdfImportId") != record["id"]:
            return False
        stamp = now().isoformat()
        tx.update(
            ref,
            {
                "updatedAt": stamp,
                "repair.stage": stage,
                "repair.fraction": fraction,
                "repair.etaSeconds": eta,
                "repair.heartbeatAt": stamp,
            },
        )
        return True

    return update(store.db.transaction())


def _prepare(store, record, path):
    draft = store.download(record, "draft.musicxml").decode("utf-8")
    xml = trim_to_bars(draft, record["chosenBars"])
    path.write_text(xml, encoding="utf-8")
    score = full_score_from_musicxml(path)
    return dict(
        bars=len(score.measures),
        parts=[p["name"] for p in score.parts],
        rounds=record["round"],
        charged=record["repair"]["credits"],
        musicxmlPath=store.put(record, "result.musicxml", xml.encode()),
        fullScorePath=store.put(record, "full_score.json", score.to_json().encode()),
        changes=[],
        doubts=[],
        remaining=[],
        warnings=[],
    )


async def run_fake(store, record, commit):
    try:
        with TemporaryDirectory(dir=store.root.parent) as directory:
            path = Path(directory) / "score.xml"
            result = await asyncio.to_thread(_prepare, store, record, path)
            for index in range(FAKE_SECONDS):
                stage = "working" if index < FAKE_SECONDS * 0.85 else "checking"
                if not await asyncio.to_thread(
                    _progress, store, record, stage, index / FAKE_SECONDS, FAKE_SECONDS - index
                ):
                    await asyncio.to_thread(finish, store, record, "stopped")
                    return
                await asyncio.sleep(1)
            if not await asyncio.to_thread(_progress, store, record, "saving", 0.95, 0):
                await asyncio.to_thread(finish, store, record, "stopped")
                return
            response = await commit(
                record["sessionId"],
                record["uid"],
                path,
                record["repair"]["title"],
                {"pdf_import_id": record["id"], "full_score_path": result["fullScorePath"]},
            )
            result["scoreId"] = response["score_id"]
    except Exception as exc:
        logger.error("pdf_import_fake_error type=%s", type(exc).__name__)
        await asyncio.to_thread(finish, store, record, "failed", error="job_failed")
        return
    await asyncio.to_thread(finish, store, record, "done", result=result)


def _finished(task):
    _tasks.pop(task.get_name(), None)
    if not task.cancelled() and task.exception():
        logger.error("pdf_import_completion_error type=%s", type(task.exception()).__name__)


async def start(store, record, body, commit):
    running = await asyncio.to_thread(reserve, store, record, body)
    try:
        if (
            os.getenv("PDF_IMPORT_JOB_TRANSPORT", "inline") != "inline"
            or os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") != "fake"
        ):
            raise ValueError("Only inline fake repair is available until B2")
        task = asyncio.create_task(run_fake(store, running, commit), name=record["id"])
        _tasks[record["id"]] = task
        task.add_done_callback(_finished)
    except Exception:
        logger.error("pdf_import_start_error only inline fake transport is built until B2")
        return await asyncio.to_thread(finish, store, running, "failed", error="job_start_failed")
    return running


def refresh(store, record):
    clock = now()
    if record["status"] == "choosing" and datetime.fromisoformat(record["expiresAt"]) <= clock:
        return store.end_choice(record, "expired")
    if record["status"] == "repairing":
        cutoff = clock - timedelta(minutes=10)
        if datetime.fromisoformat(record["repair"]["heartbeatAt"]) < cutoff and record["id"] not in _tasks:
            return finish(store, record, "failed", error="job_failed", stale_before=cutoff)
    return record


def sweep(store):
    query = store.db.collection("pdfImports").where(
        filter=FieldFilter("status", "in", ["repairing", "choosing"])
    )
    for doc in query.stream():
        refresh(store, read(doc.reference))
