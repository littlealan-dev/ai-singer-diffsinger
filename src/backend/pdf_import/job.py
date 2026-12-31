"""The API's side of a repair: reserving and starting it, finishing it from the job's outcome, and the clean-up."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import HTTPException
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import credits
from src.mcp.logging_utils import clear_log_context
from src.musicxml.full_score import full_score_from_musicxml

from . import agent, cloud_job, local_job, repair, sandbox
from .bars import trim_to_bars
from .finish import end_round, finish
from .logs import follow, log_error, original
from .quote import check_quote
from .records import ImportErrorCode, encoded, event, now, outcome_file, read
from .store import busy, history, is_agent

logger = logging.getLogger(__name__)
_tasks = {}
FAKE_SECONDS = 20
MESSAGE_SECONDS = 30
STALE = timedelta(minutes=10)  # with no sign of life for this long, a repair is lost
WAIT_FOR_API = timedelta(minutes=30)  # how long a finished repair may wait for the API to be ready


def card_title(record):
    """What the card's title box showed before any edit, as usePdfImport.ts fills it."""
    title = (record.get("repair") or {}).get("title")
    if title is None:
        title = (record.get("draft") or {}).get("title")
    if title is None:
        title = re.sub(r"\.pdf$", "", record["file"]["name"], flags=re.IGNORECASE)
    return title[:120].strip()


class ImportStartGuard:
    """Check ownership and both concurrency limits before reserving anything."""

    def __init__(self, store, record, quote, title, producer):
        self.store = store
        self.ref = store.ref(record["id"])
        self.user = store.user(record)
        self.song = store.session(record)
        self.quote = quote
        self.title = title
        self.producer = producer
        self.shown_title = card_title(record)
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
        self.state = state = read(self.song, transaction)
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
            producer=self.producer,  # for Song Info: the request that finishes the repair has no user
            credits=q["credits"],
            budgetUsd=q["budgetUsd"],
            reservationId=self.reservation_id,
            execution="inline",  # a job writes its own name here
            spentUsd=0,
            stage="starting",
            fraction=0.0,
            etaSeconds=q["etaSeconds"],
            startedAt=stamp,
            heartbeatAt=stamp,
            stopRequested=False,
            notes=[],
            liveScore=None,
            versions=_versions(),
            # The result may only take the place of this score.
            replaces=dict(scoreId=self.state.get("scoreId"), version=self.state.get("currentScoreVersion")),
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
        song = dict(active, history=history(self.record, "repair_started"))
        if self.title != self.shown_title:  # the user renamed the Song on the card
            song.update(title=self.title, titleEdited=True)
        transaction.update(self.song, song)


def _versions():
    """What a support case needs to know about how the repair was made."""
    versions = {"build": os.getenv("BACKEND_BUILD_ID") or os.getenv("K_REVISION"), "model": "fake"}
    if is_agent():
        versions.update(
            model=agent.model_name(), prompt=agent.prompt_version(), sandboxImage=sandbox.image()
        )
    return versions


def payer(uid):
    return credits.without_expired_packs(uid, credits.get_user_record(uid))


def reserve(store, record, body, producer=""):
    if record["status"] != "choosing":
        raise ImportErrorCode(409, "import_not_choosing")
    quote = store.quote(body.get("quoteId"))
    title = check_quote(record, quote, body, now())
    if credits.start_block(payer(record["uid"]), quote["credits"]) == "free_plan":
        raise ImportErrorCode(402, "free_plan")
    guard = ImportStartGuard(store, record, quote, title, producer)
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
        guard.record,
        "repair_started",
        credits=quote["credits"],
        budget_usd=quote["budgetUsd"],
        bars=quote["bars"],
        circled_bars=quote["circledBars"],
        **guard.record["repair"]["versions"],
    )
    return guard.record


def _fake_result(store, record):
    """The draft, cut to the chosen bars: what the fake repair hands in."""
    return trim_to_bars(store.download(record, "draft.musicxml").decode("utf-8"), record["chosenBars"])


def _result(store, record, path, xml: bytes, *, changes=(), doubts=()):
    path.write_bytes(xml)
    score = full_score_from_musicxml(path)
    return dict(
        bars=len(score.measures),
        parts=[p["name"] for p in score.parts],
        rounds=record["round"],
        charged=record["repair"]["credits"],
        musicxmlPath=store.put(record, "result.musicxml", xml),
        fullScorePath=store.put(record, "full_score.json", score.to_json().encode()),
        changes=list(changes),
        doubts=list(doubts),
        remaining=[],
    )


async def _commit(commit, record, path, result):
    response = await commit(
        record["sessionId"],
        record["uid"],
        path,
        # As if the user had uploaded this file: its name titles the Song when the score has no title.
        f"{Path(record['file']['name']).stem}.musicxml",
        {"pdf_import_id": record["id"], "full_score_path": result["fullScorePath"]},
        producer=record["repair"].get("producer", ""),
        replaces=record["repair"].get("replaces"),
    )
    result["scoreId"] = response["score_id"]


async def run_fake(store, record, commit):
    try:
        with TemporaryDirectory(dir=store.root.parent) as directory:
            path = Path(directory) / "score.xml"
            result = await asyncio.to_thread(
                lambda: _result(store, record, path, _fake_result(store, record).encode("utf-8"))
            )
            live = repair.LiveRecord(store, record, b"")
            for index in range(FAKE_SECONDS):
                if index % 4 == 0:
                    await asyncio.to_thread(live.note, f"Fake repair: this is note {index // 4 + 1}.")
                if index == FAKE_SECONDS // 2:  # the user's own PDF stands in for a checked version
                    await asyncio.to_thread(lambda: live.checked(b"fake", store.download(record, "source.pdf")))
                stage = "working" if index < FAKE_SECONDS * 0.85 else "checking"
                if not await asyncio.to_thread(
                    repair.progress, store, record, stage, index / FAKE_SECONDS, FAKE_SECONDS - index
                ):
                    await asyncio.to_thread(finish, store, record, "stopped")
                    return
                await asyncio.sleep(1)
            if not await asyncio.to_thread(repair.progress, store, record, "saving", 0.95, 0):
                await asyncio.to_thread(finish, store, record, "stopped")
                return
            await _commit(commit, record, path, result)
    except Exception as exc:
        log_error("fake_error", exc)
        cause = {"step": "fake", "message": original(exc)}
        await asyncio.to_thread(finish, store, record, "failed", error="job_failed", cause=cause)
        return
    await asyncio.to_thread(finish, store, record, "done", result=result)


async def _explain(explain, record, payload):
    """The chat model's message about how the repair ended, or None. Code never writes it."""
    for _ in range(2):
        try:
            text = await asyncio.wait_for(
                explain(record["sessionId"], record["uid"], payload), MESSAGE_SECONDS
            )
        except Exception as exc:
            log_error("message_error", exc, logging.WARNING)
            continue
        if text:
            return dict(id=uuid4().hex, role="assistant", content=text, timestamp=now().isoformat())
    return None


def _round_payload(record, outcome):
    fixed = outcome["fixed"]
    return dict(
        type="pdf_import_round_ended",
        ran_out_of=outcome["reason"],
        fixed_something=fixed,
        credits_charged=record["repair"]["credits"] if fixed else 0,
        changes=outcome["changes"][:40] if fixed else [],
        doubts=outcome["doubts"][:20] if fixed else [],
        still_to_do=outcome["remaining"][:40],
        can_download_unfinished_score=fixed,
        score_added_to_song=False,
        can_carry_on=False,
    )


def _result_payload(result):
    return dict(
        type="pdf_import_result",
        credits_charged=result["charged"],
        score_added_to_song=True,
        **{k: result[k][:40] if isinstance(result[k], list) else result[k]
           for k in ("bars", "parts", "changes", "doubts")},
    )


# ---- finishing a repair from its outcome ---------------------------------------------------


def _claim_finish(store, record):
    """One at a time: the job's call, its retries and the clean-up can meet. None when another one is at it."""
    ref = store.ref(record["id"])

    @firestore.transactional
    def claim(tx):
        current = read(ref, tx)
        if current["status"] != "repairing" or current["round"] != record["round"]:
            return current
        at = current["repair"].get("finishingAt")
        if at and datetime.fromisoformat(at) > now() - STALE:
            return None
        stamp = now().isoformat()
        tx.update(ref, {"repair.finishingAt": stamp, "repair.heartbeatAt": stamp})
        return current

    return claim(store.db.transaction())


def _score_added(store, record):
    """The id of the score this import gave its Song, or None. The Song gets both in one write."""
    song = read(store.session(record))
    return song["scoreId"] if (song.get("files") or {}).get("pdf_import_id") == record["id"] else None


async def _add_to_song(store, record, commit, outcome):
    added = await asyncio.to_thread(_score_added, store, record)  # by an earlier try
    xml = await asyncio.to_thread(store.download, record, "result.musicxml")
    with TemporaryDirectory(dir=store.root.parent) as directory:
        path = Path(directory) / "score.xml"
        result = await asyncio.to_thread(
            partial(_result, store, record, path, xml, changes=outcome["changes"], doubts=outcome["doubts"])
        )
        if added:
            result["scoreId"] = added
        else:
            await _commit(commit, record, path, result)
    return result


async def complete(store, record, commit, explain, by="job"):
    """Finish a repair from the outcome its job saved. False while another call is doing it."""
    record = await asyncio.to_thread(_claim_finish, store, record)
    if record is None:
        return False
    if record["status"] != "repairing":  # stopped, or finished before
        return True
    try:
        await _complete(store, record, commit, explain, by)
    except BaseException:
        await asyncio.to_thread(store.ref(record["id"]).update, {"repair.finishingAt": None})
        raise
    return True


async def _complete(store, record, commit, explain, by):
    outcome = json.loads(await asyncio.to_thread(store.download, record, outcome_file(record)))
    status, cause = outcome["status"], outcome.get("cause")
    ending = dict(stats=outcome["stats"], check=outcome.get("check"), by=by)
    if status == "stopped":
        await asyncio.to_thread(partial(finish, store, record, "stopped", **ending))
        return
    if status == "done":
        try:
            result = await _add_to_song(store, record, commit, outcome)
        except Exception as exc:
            waited = now() - datetime.fromisoformat(record["repair"]["outcomeAt"])
            if isinstance(exc, HTTPException) and exc.status_code == 503 and waited < WAIT_FOR_API:
                raise  # this server is still starting: the job or the clean-up tries again
            if await asyncio.to_thread(_score_added, store, record):
                raise  # the Song has the score, so this is no failure: the next try finishes the rest
            log_error("agent_error", exc, step="save")
            status, cause = "failed", {"step": "save", "message": original(exc)}
    if status == "failed":
        payload = dict(type="pdf_import_failed", code="job_failed", credits_charged=0, score_added_to_song=False)
        message = await _explain(explain, record, payload)
        await asyncio.to_thread(
            partial(finish, store, record, "failed", error="job_failed", cause=cause, message=message, **ending)
        )
    elif status == "done":
        message = await _explain(explain, record, _result_payload(result))
        await asyncio.to_thread(partial(finish, store, record, "done", result=result, message=message, **ending))
    else:
        message = await _explain(explain, record, _round_payload(record, outcome))
        ended = {k: outcome[k] for k in ("fixed", "reason", "remaining")}
        await asyncio.to_thread(partial(end_round, store, record, message=message, **ended, **ending))


# ---- starting one ----------------------------------------------------------------------------


def check_bars(store, record, body):
    """Part of the score can be repaired only when the first check matched its bars to the PDF."""
    if record["status"] != "choosing":  # `reserve` says why it can't start
        return
    quote = store.quote(body.get("quoteId"))
    ranges = quote.get("barRanges") if quote else None
    if not ranges or sum(last - first + 1 for first, last in ranges) == record["barCount"]:
        return
    line_up = json.loads(store.download(record, "draft_gate.json"))["line_up"]
    if not all(any(line_up.get(str(i)) for i in range(first, last + 1)) for first, last in ranges):
        raise ImportErrorCode(400, "whole_score_only")


def _finished(task):
    _tasks.pop(task.get_name(), None)
    if not task.cancelled() and task.exception():
        log_error("completion_error", task.exception())


async def _repair_here(store, record, commit, explain):
    """The job's work in this process, for the tests."""
    await repair.run(store, record)
    await complete(store, read(store.ref(record["id"])), commit, explain)


async def start(store, record, body, commit, explain, producer=""):
    if is_agent():
        await asyncio.to_thread(check_bars, store, record, body)
    running = await asyncio.to_thread(reserve, store, record, body, producer)
    try:
        mode = os.getenv("PDF_IMPORT_REPAIR_MODE", "fake")
        transport = os.getenv("PDF_IMPORT_JOB_TRANSPORT", "inline")
        if transport not in ("cloud_run", "docker", "inline"):
            raise ValueError("PDF_IMPORT_JOB_TRANSPORT must be cloud_run, docker or inline")
        if mode == "fake":
            work = run_fake(store, running, commit)
        elif mode != "agent":
            raise ValueError("PDF_IMPORT_REPAIR_MODE must be fake or agent")
        elif transport == "docker":
            await asyncio.to_thread(local_job.start, running, store.bucket)
            return running
        elif transport == "cloud_run":
            await asyncio.to_thread(cloud_job.start, running)
            return running
        else:
            agent.api_key()
            await asyncio.to_thread(sandbox.check_ready)
            work = _repair_here(store, running, commit, explain)
        task = asyncio.create_task(work, name=record["id"])
        _tasks[record["id"]] = task
        task.add_done_callback(_finished)
    except Exception as exc:
        log_error("start_error", exc)
        cause = {"step": "start", "message": original(exc)}
        return await asyncio.to_thread(
            partial(finish, store, running, "failed", error="job_start_failed", cause=cause)
        )
    return running


# ---- the clean-up ----------------------------------------------------------------------------


def _lost(record):
    """A repair whose job shows no sign of life any more."""
    return (
        record["status"] == "repairing"
        and datetime.fromisoformat(record["repair"]["heartbeatAt"]) < now() - STALE
        and record["id"] not in _tasks
    )


def refresh(store, record):
    if record["status"] == "choosing" and datetime.fromisoformat(record["expiresAt"]) <= now():
        return store.end_choice(record, "expired", "expiry")
    # One that saved its outcome is finished from it, by `sweep`.
    if _lost(record) and not record["repair"].get("outcomeAt"):
        cause = {"step": "lost", "message": f"no sign of life since {record['repair']['heartbeatAt']}"}
        return finish(
            store, record, "failed", error="job_failed", cause=cause, stale_before=now() - STALE, by="cleanup"
        )
    return record


async def sweep(store, commit, explain):
    """Every 10 minutes: end what was left behind, and delete the files of imports that ended 30 days ago."""
    imports = store.db.collection("pdfImports")
    counts = dict(ended=0, finished=0, files_deleted=0, errors=0)

    async def tidy(record):
        fresh = await asyncio.to_thread(refresh, store, record)
        if fresh["status"] != record["status"]:
            counts["ended"] += 1
        elif _lost(fresh) and await complete(store, fresh, commit, explain, by="cleanup"):
            counts["finished"] += 1

    async def delete(record):
        await asyncio.to_thread(store.delete_old_files, record)
        counts["files_deleted"] += 1

    open_ones = imports.where(filter=FieldFilter("status", "in", ["repairing", "choosing"]))
    old_ones = imports.where(filter=FieldFilter("filesDeleteAt", "<=", now().isoformat()))
    for query, work in ((open_ones, tidy), (old_ones, delete)):
        for doc in await asyncio.to_thread(lambda q=query: list(q.stream())):
            try:
                record = await asyncio.to_thread(read, doc.reference)
                follow(record)
                await work(record)
            except Exception as exc:
                counts["errors"] += 1
                log_error("sweep_error", exc, importId=doc.id)
    clear_log_context()
    logger.info("pdf_import_cleanup %s", json.dumps(counts), extra={"event": "pdf_import_cleanup"})
    return counts
