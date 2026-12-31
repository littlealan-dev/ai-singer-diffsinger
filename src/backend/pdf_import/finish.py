"""Finalize an import in the reservation transaction, including its workspace card."""

from __future__ import annotations

from datetime import datetime, timedelta

from google.cloud import firestore

from src.backend import credits

from . import feedback
from .records import encoded, event, now, read
from .store import ended, history

ROUND_LIFE = timedelta(days=7)


class NotWritten(RuntimeError):
    """The end of an import may not have reached the database. The next try finds out."""


def settle_fixed_reservation(uid, reservation_id, amount, guard):
    return credits._settle_reservation_credits(
        uid, reservation_id, amount, at_most_estimate=True, guard=guard
    )


class _EndGuard:
    def __init__(
        self, store, record, status, patch, action, message, *,
        stale_before=None, check=None, usage=None, by="job", prepare=None,
    ):
        self.ref = store.ref(record["id"])
        self.song = store.session(record)
        self.user = store.user(record)
        self.status = status
        self.patch = patch
        self.action = action
        self.message = message
        self.stale_before = stale_before
        self.check = check
        self.usage = usage
        self.by = by
        self.prepare = prepare
        self.problem = None

    def read(self, transaction):
        self.record = read(self.ref, transaction)
        if self.record.get("status") != "repairing":
            return "already_ended"
        repair = self.record["repair"]
        if self.stale_before and datetime.fromisoformat(repair["heartbeatAt"]) >= self.stale_before:
            return "live"
        self.session = read(self.song, transaction)
        self.profile = read(self.user, transaction)
        if (
            self.status == "stopped"
            and repair["stage"] == "saving"
            and self.session.get("activePdfImportId") == self.record["id"]
        ):
            return "saving"
        if self.prepare:
            try:
                self.write_song = self.prepare(transaction)
            except (KeyError, ValueError) as exc:  # the Song is gone, or has another score now
                self.problem = exc
                return "score_refused"
        return None

    def write(self, transaction):
        patch = dict(expiresAt=None, result=None, error=None, followUp=self.message)
        patch |= self.patch | dict(status=self.status, updatedAt=now().isoformat())
        if self.status == "stopped":
            patch["repair"] = dict(self.record["repair"], stopRequested=True)
        if self.status != "choosing":
            patch |= ended(self.by)
        if self.usage:
            patch["usage"] = [*self.record.get("usage", []), dict(round=self.record["round"], **self.usage)]
        if self.check:
            # What the final check found, one entry per round: for our own study, never sent to the UI.
            patch["checks"] = [*self.record.get("checks", []), dict(round=self.record["round"], **self.check)]
        if self.prepare:
            self.write_song()
        self.record.update(patch)
        transaction.update(self.ref, encoded(patch))
        if self.profile.get("activePdfImportId") == self.record["id"]:
            transaction.update(self.user, {"activePdfImportId": firestore.DELETE_FIELD})
        if self.session:
            updates = dict(history=history(self.record, self.action, self.message))
            # A new round keeps the import open.
            if self.status != "choosing" and self.session.get("activePdfImportId") == self.record["id"]:
                updates["activePdfImportId"] = firestore.DELETE_FIELD
            transaction.update(self.song, updates)


def finish(
    store, record, status, *, result=None, error=None, cause=None, message=None, stale_before=None,
    stats=None, check=None, by="job", prepare=None,
):
    """End the import: `done` charges the quote, every other status releases it.

    `prepare(transaction)` returns what writes the converted score to the Song. It is part of the same write as the
    charge and the status, so all of them happen or none does.
    `cause` is the original error, {step, message}. It stays on the server: the user gets only the code.
    """
    if record["status"] != "repairing":
        return record
    patch = dict(result=result, error={"code": error} | (cause or {}) if error else None)
    if status == "done":
        patch["feedbackOffer"] = feedback.offer(result["charged"])
    guard = _EndGuard(
        store, record, status, patch, status, message,
        stale_before=stale_before, check=check, usage=stats, by=by, prepare=prepare,
    )
    if _close(record, guard, charge=status == "done"):
        fields = _stats(record, stats, check)
        if status == "done":
            fields["charged"] = record["repair"]["credits"]
        elif error:
            fields.update(reason=error, **(cause or {}))
        else:
            fields["by"] = by
        event(guard.record, status, **fields)
    return guard.record


def end_round(store, record, *, fixed, reason, remaining, message=None, stats=None, check=None, by="job"):
    """The budget or the time ran out: back to choosing as the next round (backend spec §8.8).

    The Song's score doesn't change. The round is charged only when it fixed something, and then the
    caller has already stored its file as the score so far. `remaining` is what the agent says is left:
    it has no bars to circle yet. With nothing fixed, the same draft is shown with the same circles.
    """
    questions = [] if fixed else record["questions"]
    charged = record["repair"]["credits"] if fixed else 0
    before = record.get("lastRound") or {}
    summary = dict(
        round=record["round"],
        fixed=fixed,
        reason=reason,
        charged=charged,
        chargedSoFar=before.get("chargedSoFar", 0) + charged,
        itemsLeft=len(remaining) if fixed else len(questions),
    )
    patch = dict(
        round=record["round"] + 1,
        questions=questions,
        lastRound=summary,
        rounds=[*record.get("rounds", []), summary],
        expiresAt=(now() + ROUND_LIFE).isoformat(),
        # Nothing can carry on from a round yet: the agent isn't saved (backend spec §8.10).
        canContinue=False,
    )
    if fixed:
        patch["scoreSoFar"] = dict(round=record["round"])
    guard = _EndGuard(store, record, "choosing", patch, "round_ended", message, check=check, usage=stats, by=by)
    if _close(record, guard, charge=fixed):
        event(guard.record, "round_ended", **summary, **_stats(record, stats, check))
    return guard.record


def _close(record, guard, *, charge):
    """Settle or release the round's credits in the transaction that writes its end."""
    uid, repair = record["uid"], record["repair"]
    if charge:
        outcome = settle_fixed_reservation(uid, repair["reservationId"], repair["credits"], guard)
    else:
        outcome = credits.release_credits(uid, repair["reservationId"], guard=guard)
    if outcome.status == "refused":
        if guard.problem:
            raise guard.problem
        return False
    if outcome.reason == "invalid_data":
        raise ValueError("The database can't store this score")
    if outcome.status not in ("settled", "released"):
        # Do not declare success or release again on an ambiguous transaction.
        raise NotWritten(f"PDF import reservation completion: {outcome.status}")
    return True


def _stats(record, stats, check=None):
    repair = record["repair"]
    seconds = (now() - datetime.fromisoformat(repair["startedAt"])).total_seconds()
    return dict(spent_usd=0, budget_usd=repair["budgetUsd"], wall_s=round(seconds)) | (stats or {}) | (
        dict(check["counts"]) if check else {}
    )
