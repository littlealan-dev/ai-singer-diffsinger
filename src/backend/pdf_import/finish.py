"""Finalize an import in the reservation transaction, including its workspace card."""

from __future__ import annotations

from datetime import datetime

from google.cloud import firestore

from src.backend import credits

from .store import encoded, event, history, now, read


def settle_fixed_reservation(uid, reservation_id, amount, guard):
    return credits._settle_reservation_credits(
        uid, reservation_id, amount, at_most_estimate=True, guard=guard
    )


class _EndGuard:
    def __init__(self, store, record, status, result, error, *, stale_before=None):
        self.ref = store.ref(record["id"])
        self.song = store.session(record)
        self.user = store.user(record)
        self.status = status
        self.result = result
        self.error = error
        self.stale_before = stale_before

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
        return None

    def write(self, transaction):
        stamp = now().isoformat()
        patch = dict(
            status=self.status,
            updatedAt=stamp,
            expiresAt=None,
            result=self.result,
            error={"code": self.error} if self.error else None,
            followUp=None,
        )
        if self.status == "stopped":
            patch["repair"] = dict(self.record["repair"], stopRequested=True)
        self.record.update(patch)
        transaction.update(self.ref, encoded(patch))
        if self.profile.get("activePdfImportId") == self.record["id"]:
            transaction.update(self.user, {"activePdfImportId": firestore.DELETE_FIELD})
        if self.session:
            updates = dict(history=history(self.record, self.status))
            if self.session.get("activePdfImportId") == self.record["id"]:
                updates["activePdfImportId"] = firestore.DELETE_FIELD
            transaction.update(self.song, updates)


def finish(store, record, status, *, result=None, error=None, stale_before=None):
    if record["status"] != "repairing":
        return record
    guard = _EndGuard(store, record, status, result, error, stale_before=stale_before)
    repair = record["repair"]
    uid, rid = record["uid"], repair["reservationId"]
    if status == "done":
        outcome = settle_fixed_reservation(uid, rid, repair["credits"], guard)
    else:
        outcome = credits.release_credits(uid, rid, guard=guard)
    if outcome.status == "refused":
        return guard.record
    if outcome.status not in ("settled", "released"):
        # Do not declare success or release again on an ambiguous transaction.
        raise RuntimeError(f"PDF import reservation completion: {outcome.status}")
    if status == "done":
        seconds = (now() - datetime.fromisoformat(repair["startedAt"])).total_seconds()
        event(
            guard.record,
            status,
            charged=repair["credits"],
            spent_usd=0,
            budget_usd=repair["budgetUsd"],
            wrapped_up=False,
            sandbox_s=0,
            wall_s=seconds,
            model_calls=0,
            tokens=0,
            changes=0,
            doubts=0,
            remaining=0,
            warnings=0,
        )
    elif error:
        event(guard.record, status, reason=error, spent_usd=0)
    else:
        event(guard.record, status, spent_usd=0)
    return guard.record
