"""The repair itself: the agent, its sandbox and its progress. It ends by saving its outcome.

It never touches the Song or the credits: the API does that from the outcome (`job.complete`). So the repair job's
image needs only this module and what it imports.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import threading
import time
from concurrent.futures import Future
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from google.cloud import firestore

from . import agent, sandbox
from .bars import chosen_part, facts_for_bars
from .budget import expected_cost, expected_seconds
from .logs import log_error, original
from .records import event, now, outcome_file, read

HEARTBEAT_SECONDS = 5
MAX_LOGGED = 100
MAX_NOTE = 300
MAX_NOTES = 500


def progress(files, record, stage, fraction, eta, spent=0):
    ref = files.ref(record["id"])

    @firestore.transactional
    def update(tx):
        current = read(ref, tx)
        if current["status"] != "repairing":
            return False
        if read(files.session(record), tx).get("activePdfImportId") != record["id"]:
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

    return update(files.db.transaction())


def live_file(record, version, kind="pdf"):
    """A checked version, as its PDF or its MusicXML. Every one is kept, for our own study."""
    return f"round_{record['round']}_check_{version}.{kind}"


class LiveRecord(agent.Live):
    """Saves each note and each checked version to the import at once. The app reads them as it polls.

    These are plain writes: in a transaction, one that meets the job's own progress update can be lost. One that
    arrives after the user stopped the repair changes nothing they see.
    """

    def __init__(self, files, record, draft):
        self.files = files
        self.record = record
        self.last_note = None
        self.notes = 0
        self.last_score = draft
        self.drawn = True
        self.version = 0
        self.submits = 0

    def _update(self, patch):
        self.files.ref(self.record["id"]).update(patch)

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
        self.files.put(self.record, live_file(self.record, self.version, "musicxml"), score)
        if engraved:
            self.files.put(self.record, live_file(self.record, self.version), engraved)
            self._update({"repair.liveScore": dict(version=self.version, at=now().isoformat())})

    def submitted(self, score):
        self.submits += 1
        self.files.put(self.record, f"round_{self.record['round']}_submit_{self.submits}.musicxml", score)


def _open_run(files, record, workdir):
    """Everything the agent needs: the PDF, the draft, the facts to check against, and its sandbox."""
    pdf = files.download(record, "source.pdf")
    path = workdir / "score.pdf"
    path.write_bytes(pdf)
    line_up = json.loads(files.download(record, "draft_gate.json"))["line_up"]
    facts = json.loads(files.download(record, "facts_full.json"))
    draft = files.download(record, "draft.musicxml")  # all of it, also when only some bars are chosen
    part = chosen_part(draft.decode("utf-8"), facts, line_up, record["chosenBars"])
    if part:  # `job.check_bars` made sure that the bars are matched
        facts = facts_for_bars(facts, line_up, record["chosenBars"])
    model = agent.gemini()
    started = time.monotonic()
    box = sandbox.open_sandbox()
    try:
        agent.prepare(box, pdf, draft)
        event(record, "sandbox_started", start_ms=round((time.monotonic() - started) * 1000))
        live = LiveRecord(files, record, draft)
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


async def _drive(files, record, run):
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
                    progress, files, record, run.stage, round(fraction, 3), eta, round(run.spent, 4)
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


def _keep_log(files, record, workdir):
    log = workdir / "agent_events.jsonl"
    if log.exists():
        files.put(record, f"agent_events_{record['round']}.json", log.read_bytes())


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


async def run(files, record):
    """One repair from start to end. Whatever happens in it, its outcome is saved."""
    work = None
    step = "load"
    try:
        with TemporaryDirectory() as directory:
            workdir = Path(directory)
            opened = asyncio.ensure_future(asyncio.to_thread(_open_run, files, record, workdir))
            try:
                work = await asyncio.shield(opened)
            except asyncio.CancelledError:
                (await opened).sandbox.close()
                raise
            step = "ai"
            try:
                ended = await _drive(files, record, work)
            finally:
                await asyncio.to_thread(work.sandbox.close)
                await asyncio.to_thread(_keep_log, files, record, workdir)
                event(record, "agent_ended", **_run_stats(work))  # also when the user stopped it
        step = "save"
        # From here on, Stop is too late.
        if not await asyncio.to_thread(progress, files, record, "saving", 0.95, 0, round(work.spent, 4)):
            raise agent.Stopped
        outcome = dict(
            status="done" if ended.passed else "round_ended",
            fixed=ended.fixed,
            reason=ended.reason,
            changes=ended.changes,
            doubts=ended.doubts,
            remaining=ended.remaining,
            check=_check_log(ended.validation),
        )
        if ended.passed or ended.fixed:
            name = "result.musicxml" if ended.passed else "score_so_far.musicxml"
            await asyncio.to_thread(files.put, record, name, ended.file)
    except agent.Stopped:
        outcome = dict(status="stopped")
    except Exception as exc:
        step = "sandbox" if isinstance(exc, sandbox.SandboxError) else step
        log_error("agent_error", exc, step=step)
        outcome = dict(status="failed", cause={"step": step, "message": original(exc)})
    outcome["stats"] = _run_stats(work)
    await asyncio.to_thread(_save_outcome, files, record, outcome)


def _save_outcome(files, record, outcome):
    files.put(record, outcome_file(record), json.dumps(outcome, ensure_ascii=False).encode())
    stamp = now().isoformat()
    files.ref(record["id"]).update({"repair.outcomeAt": stamp, "repair.heartbeatAt": stamp})
