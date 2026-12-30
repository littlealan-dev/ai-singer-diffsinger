"""Background repair: the fake one, and the real agent in local dev."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import asdict
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import credits
from src.musicxml.full_score import full_score_from_musicxml

from . import agent, sandbox
from .bars import chosen_part, facts_for_bars, trim_to_bars
from .budget import expected_cost, expected_seconds, max_seconds
from .finish import end_round, finish
from .logs import follow, log_error, original
from .quote import ImportErrorCode, check_quote
from .store import busy, encoded, event, history, is_agent, now, read

logger = logging.getLogger(__name__)
_tasks = {}
FAKE_SECONDS = 20
HEARTBEAT_SECONDS = 5
MESSAGE_SECONDS = 30
MAX_LOGGED = 100
MAX_NOTE = 300
MAX_NOTES = 500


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

    def __init__(self, store, record, quote, title):
        self.store = store
        self.ref = store.ref(record["id"])
        self.user = store.user(record)
        self.song = store.session(record)
        self.quote = quote
        self.title = title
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
            notes=[],
            liveScore=None,
            versions=_versions(),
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


def reserve(store, record, body):
    if record["status"] != "choosing":
        raise ImportErrorCode(409, "import_not_choosing")
    quote = store.quote(body.get("quoteId"))
    title = check_quote(record, quote, body, now())
    if credits.start_block(payer(record["uid"]), quote["credits"]) == "free_plan":
        raise ImportErrorCode(402, "free_plan")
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
        guard.record,
        "repair_started",
        credits=quote["credits"],
        budget_usd=quote["budgetUsd"],
        bars=quote["bars"],
        circled_bars=quote["circledBars"],
        **guard.record["repair"]["versions"],
    )
    return guard.record


def _progress(store, record, stage, fraction, eta, spent=0):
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
                "repair.spentUsd": spent,
                "repair.heartbeatAt": stamp,
            },
        )
        return True

    return update(store.db.transaction())


def live_file(record, version, kind="pdf"):
    """A checked version, as its PDF or its MusicXML. Every one is kept, for our own study."""
    return f"round_{record['round']}_check_{version}.{kind}"


class LiveRecord(agent.Live):
    """Saves each note and each checked version to the import at once. The app reads them as it polls.

    These are plain writes: in a transaction, one that meets the job's own progress update can be lost. One that
    arrives after the user stopped the repair changes nothing they see.
    """

    def __init__(self, store, record, draft):
        self.store = store
        self.record = record
        self.last_note = None
        self.notes = 0
        self.last_score = draft
        self.drawn = True
        self.version = 0
        self.submits = 0

    def _update(self, patch):
        self.store.ref(self.record["id"]).update(patch)

    def note(self, text):
        text = " ".join(str(text).split())[:MAX_NOTE]
        if not text or text == self.last_note or self.notes >= MAX_NOTES:
            return
        entry = dict(at=now().isoformat(), text=text)
        self._update({"repair.notes": firestore.ArrayUnion([entry])})
        self.last_note = text
        self.notes += 1

    def checked(self, score, engraved):
        if score == self.last_score and (self.drawn or not engraved):
            return
        self.version += 1
        self.last_score, self.drawn = score, bool(engraved)
        self.store.put(self.record, live_file(self.record, self.version, "musicxml"), score)
        if engraved:
            self.store.put(self.record, live_file(self.record, self.version), engraved)
            self._update({"repair.liveScore": dict(version=self.version, at=now().isoformat())})

    def submitted(self, score):
        self.submits += 1
        self.store.put(self.record, f"round_{self.record['round']}_submit_{self.submits}.musicxml", score)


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
    )
    result["scoreId"] = response["score_id"]


async def run_fake(store, record, commit):
    try:
        with TemporaryDirectory(dir=store.root.parent) as directory:
            path = Path(directory) / "score.xml"
            result = await asyncio.to_thread(
                lambda: _result(store, record, path, _fake_result(store, record).encode("utf-8"))
            )
            live = LiveRecord(store, record, b"")
            for index in range(FAKE_SECONDS):
                if index % 4 == 0:
                    await asyncio.to_thread(live.note, f"Fake repair: this is note {index // 4 + 1}.")
                if index == FAKE_SECONDS // 2:  # the user's own PDF stands in for a checked version
                    await asyncio.to_thread(lambda: live.checked(b"fake", store.download(record, "source.pdf")))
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
            await _commit(commit, record, path, result)
    except Exception as exc:
        log_error("fake_error", exc)
        cause = {"step": "fake", "message": original(exc)}
        await asyncio.to_thread(finish, store, record, "failed", error="job_failed", cause=cause)
        return
    await asyncio.to_thread(finish, store, record, "done", result=result)


# ---- the real agent ----------------------------------------------------------------------


def _open_run(store, record, workdir):
    """Everything the agent needs: the PDF, the draft, the facts to check against, and its sandbox."""
    pdf = store.download(record, "source.pdf")
    path = workdir / "score.pdf"
    path.write_bytes(pdf)
    line_up = json.loads(store.download(record, "draft_gate.json"))["line_up"]
    facts = json.loads(store.download(record, "facts_full.json"))
    draft = store.download(record, "draft.musicxml")  # all of it, also when only some bars are chosen
    part = chosen_part(draft.decode("utf-8"), facts, line_up, record["chosenBars"])
    if part:  # `_check_bars` made sure that the bars are matched
        facts = facts_for_bars(facts, line_up, record["chosenBars"])
    model = agent.gemini()
    started = time.monotonic()
    box = sandbox.open_sandbox(f"{record['id']}-{record['round']}", max_seconds() + 600)
    try:
        agent.prepare(box, pdf, draft)
        event(record, "sandbox_started", start_ms=round((time.monotonic() - started) * 1000))
        live = LiveRecord(store, record, draft)
        return agent.RepairRun(box, model, facts, path, workdir, record["repair"]["budgetUsd"], part, live)
    except BaseException:
        box.close()
        raise


def _on_thread(work):
    """Run blocking work for up to an hour. A daemon thread, so that the backend can still shut down."""
    future = Future()
    context = contextvars.copy_context()  # the log lines' import, song and user

    def target():
        try:
            future.set_result(context.run(work))
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=target, name="pdf-repair", daemon=True).start()
    return asyncio.wrap_future(future)


async def _drive(store, record, run):
    """Wait for the agent, reporting its progress. Raises agent.Stopped when the import has moved on."""
    budget = record["repair"]["budgetUsd"]
    expected = expected_seconds(budget)
    work = _on_thread(run.run)
    try:
        while True:
            fraction = min(0.95, max(run.spent / expected_cost(budget), run.seconds() / expected))
            eta = max(30, round(expected - run.seconds()))
            try:
                live = await asyncio.to_thread(
                    _progress, store, record, run.stage, round(fraction, 3), eta, round(run.spent, 4)
                )
            except Exception as exc:
                # One missed heartbeat is no reason to throw away a paid run.
                log_error("heartbeat_error", exc, logging.WARNING)
                live = True
            if not live:
                await asyncio.to_thread(run.stop)
                return await work
            done, _ = await asyncio.wait({work}, timeout=HEARTBEAT_SECONDS)
            if done:
                return work.result()
    finally:
        if not work.done():
            # The backend is shutting down, or this failed: end the model call and the sandbox.
            run.stop()


def _keep_log(store, record, workdir):
    log = workdir / "agent_events.jsonl"
    if log.exists():
        store.put(record, f"agent_events_{record['round']}.json", log.read_bytes())


def _run_stats(run):
    if run is None:
        return {}
    return dict(
        spent_usd=round(run.spent, 4),
        model_calls=run.model_calls,
        tokens=run.tokens,
        input_tokens=run.input_tokens,
        cached_tokens=run.cached_tokens,
        output_tokens=run.output_tokens,
        checks=run.checks,
        submits=run.submits,
        wrapped_up=run.wrapping,
    )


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
    repair = record["repair"]
    return dict(
        type="pdf_import_round_ended",
        ran_out_of=outcome.reason,
        fixed_something=outcome.fixed,
        credits_charged=repair["credits"] if outcome.fixed else 0,
        changes=outcome.changes[:40] if outcome.fixed else [],
        doubts=outcome.doubts[:20] if outcome.fixed else [],
        still_to_do=outcome.remaining[:40],
        can_download_unfinished_score=outcome.fixed,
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


def _check_log(validation):
    """The final check's findings, saved with the job for our own study and shown to nobody.

    The import's document holds at most 1 MiB, so long lists are cut there: `counts` has the real
    numbers, and the round's agent_events file has every line.
    """
    if validation is None:
        return None
    levels = {level: getattr(validation, level) for level in ("p0", "p1", "p2")}
    return dict(
        counts={level: len(problems) for level, problems in levels.items()},
        **{level: [asdict(p) for p in problems[:MAX_LOGGED]] for level, problems in levels.items()},
    )


async def run_agent(store, record, commit, explain):
    run = None
    step = "load"
    try:
        with TemporaryDirectory(dir=store.root.parent) as directory:
            workdir = Path(directory)
            opened = asyncio.ensure_future(asyncio.to_thread(_open_run, store, record, workdir))
            try:
                run = await asyncio.shield(opened)
            except asyncio.CancelledError:
                (await opened).sandbox.close()
                raise
            step = "ai"
            try:
                outcome = await _drive(store, record, run)
            finally:
                await asyncio.to_thread(run.sandbox.close)
                await asyncio.to_thread(_keep_log, store, record, workdir)
                event(record, "agent_ended", **_run_stats(run))  # also when the user stopped it
            step = "save"
            stats = _run_stats(run)
            # From here on, Stop is too late.
            if not await asyncio.to_thread(_progress, store, record, "saving", 0.95, 0, stats["spent_usd"]):
                raise agent.Stopped
            if outcome.passed:
                path = workdir / "score.xml"
                result = await asyncio.to_thread(
                    lambda: _result(
                        store, record, path, outcome.file,
                        changes=outcome.changes, doubts=outcome.doubts,
                    )
                )
                await _commit(commit, record, path, result)
            elif outcome.fixed:
                await asyncio.to_thread(store.put, record, "score_so_far.musicxml", outcome.file)
    except agent.Stopped:
        await asyncio.to_thread(lambda: finish(store, record, "stopped", stats=_run_stats(run)))
        return
    except Exception as exc:
        step = "sandbox" if isinstance(exc, sandbox.SandboxError) else step
        log_error("agent_error", exc, step=step)
        cause = {"step": step, "message": original(exc)}
        payload = dict(type="pdf_import_failed", code="job_failed", credits_charged=0, score_added_to_song=False)
        message = await _explain(explain, record, payload)
        await asyncio.to_thread(
            lambda: finish(
                store, record, "failed", error="job_failed", cause=cause, message=message, stats=_run_stats(run)
            )
        )
        return
    check = _check_log(outcome.validation)
    if outcome.passed:
        message = await _explain(explain, record, _result_payload(result))
        await asyncio.to_thread(
            lambda: finish(store, record, "done", result=result, message=message, stats=stats, check=check)
        )
        return
    message = await _explain(explain, record, _round_payload(record, outcome))
    await asyncio.to_thread(
        lambda: end_round(
            store, record, fixed=outcome.fixed, reason=outcome.reason,
            remaining=outcome.remaining, message=message, stats=stats, check=check,
        )
    )


def _check_bars(store, record, body):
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


async def start(store, record, body, commit, explain):
    if is_agent():
        await asyncio.to_thread(_check_bars, store, record, body)
    running = await asyncio.to_thread(reserve, store, record, body)
    try:
        if os.getenv("PDF_IMPORT_JOB_TRANSPORT", "inline") != "inline":
            raise ValueError("only the inline transport is built")
        if is_agent():
            agent.api_key()
            await asyncio.to_thread(sandbox.check_ready)
            work = run_agent(store, running, commit, explain)
        elif os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") == "fake":
            work = run_fake(store, running, commit)
        else:
            raise ValueError("PDF_IMPORT_REPAIR_MODE must be fake or agent")
        task = asyncio.create_task(work, name=record["id"])
        _tasks[record["id"]] = task
        task.add_done_callback(_finished)
    except Exception as exc:
        log_error("start_error", exc)
        cause = {"step": "start", "message": original(exc)}
        return await asyncio.to_thread(finish, store, running, "failed", error="job_start_failed", cause=cause)
    return running


def refresh(store, record):
    clock = now()
    if record["status"] == "choosing" and datetime.fromisoformat(record["expiresAt"]) <= clock:
        return store.end_choice(record, "expired", "expiry")
    if record["status"] == "repairing":
        cutoff = clock - timedelta(minutes=10)
        if datetime.fromisoformat(record["repair"]["heartbeatAt"]) < cutoff and record["id"] not in _tasks:
            cause = {"step": "lost", "message": f"no sign of life since {record['repair']['heartbeatAt']}"}
            return finish(
                store, record, "failed", error="job_failed", cause=cause, stale_before=cutoff, by="cleanup"
            )
    return record


def sweep(store):
    """End what was left behind, and delete the files of imports that ended 30 days ago."""
    imports = store.db.collection("pdfImports")
    open_ones = imports.where(filter=FieldFilter("status", "in", ["repairing", "choosing"]))
    old_ones = imports.where(filter=FieldFilter("filesDeleteAt", "<=", now().isoformat()))
    for query, work in ((open_ones, partial(refresh, store)), (old_ones, store.delete_old_files)):
        for doc in query.stream():
            try:
                record = read(doc.reference)
                follow(record)
                work(record)
            except Exception as exc:  # noqa: BLE001 - one that can't be ended doesn't keep the others
                log_error("sweep_error", exc, importId=doc.id)
