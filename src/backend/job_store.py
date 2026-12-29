from __future__ import annotations

"""Firestore-backed job tracking helpers."""

from contextvars import ContextVar
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, Optional, Tuple

from firebase_admin import firestore

from src.backend.firebase_app import get_firestore_client
from src.backend.message_catalog import backend_message


logger = logging.getLogger(__name__)
_MUTABLE_PROGRESS_STATUSES = {"queued", "running"}

# Scoped to the running request. asyncio.to_thread copies this into transactions.
cpu_claim: ContextVar[tuple[str, str] | None] = ContextVar("cpu_claim", default=None)


def stale_cpu_claim(job_id: str, data: dict) -> bool:
    claim = cpu_claim.get()
    if claim is None or claim[0] != job_id:
        return False
    expires = data.get("leaseExpiresAt")
    return (data.get("leaseOwner") != claim[1] or not isinstance(expires, datetime)
            or expires <= datetime.now(timezone.utc) or data.get("status") != "running")


@dataclass(frozen=True)
class DispatchedJobClaim:
    """Outcome of a worker's attempt to take a dispatched job (any kind).

    outcome is one of:
    - "claimed": this worker owns the job for `attempt` until its lease expires
    - "wrong_route": this worker cannot serve the stored engine and route
    - "missing": no such job
    - "finished": the job is no longer queued or running
    - "busy": another worker holds an unexpired lease; retry later
    - "exhausted": the job already used every attempt it was allowed
    """

    outcome: str
    job: Dict[str, Any]
    attempt: int = 0


PreprocessClaim = DispatchedJobClaim


@dataclass
class JobStore:
    """CRUD helpers for Firestore job documents."""
    collection: str = "jobs"
    _client: Optional[firestore.Client] = field(default=None, init=False, repr=False)

    def _ensure_client(self) -> None:
        """Lazily initialize the Firestore client."""
        if self._client is None:
            self._client = get_firestore_client()

    @staticmethod
    def build_job_payload(
        *,
        job_id: str,
        user_id: str,
        session_id: str,
        status: str,
        input_path: Optional[str] = None,
        render_type: Optional[str] = None,
        originating_turn_id: Optional[str] = None,
        voicebank_metadata: Optional[Dict[str, Any]] = None,
        audio_track: Optional[Dict[str, Any]] = None,
        expand_repeats: Optional[bool] = None,
        provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a new job record with initial metadata."""
        payload: Dict[str, Any] = {
            "userId": user_id,
            "sessionId": session_id,
            "status": status,
            "createdAt": firestore.SERVER_TIMESTAMP,
            "updatedAt": firestore.SERVER_TIMESTAMP,
        }
        if input_path:
            payload["inputPath"] = input_path
        if render_type:
            payload["renderType"] = render_type
        if originating_turn_id:
            payload["originatingTurnId"] = originating_turn_id
        if voicebank_metadata:
            payload.update(voicebank_metadata)
        if audio_track:
            payload["audioTrack"] = audio_track
        if expand_repeats is not None:
            payload["expandRepeats"] = bool(expand_repeats)
        if provenance:
            payload.update(provenance)
        return payload

    def create_job(self, **fields: Any) -> None:
        payload = self.build_job_payload(**fields)
        self._ensure_client()
        self._client.collection(self.collection).document(fields["job_id"]).create(payload)

    def update_job(self, job_id: str, **fields: Any) -> None:
        """Update a job record with new fields and a fresh timestamp."""
        payload = dict(fields)
        immutable = {
            "userId",
            "sessionId",
            "inputPath",
            "scoreId",
            "scoreVersionNo",
            "inputSha256",
            "inputFileName",
            "scoreTitle",
            "demoSongId",
            "provenanceStatus",
            "originatingTurnId",
            "expandRepeats",
        }
        if immutable.intersection(payload):
            raise ValueError("Job input provenance may only be set at creation.")
        payload["updatedAt"] = firestore.SERVER_TIMESTAMP
        self._ensure_client()
        self._client.collection(self.collection).document(job_id).set(payload, merge=True)

    def update_job_progress(
        self,
        job_id: str,
        *,
        status: str,
        step: str,
        message: str,
        progress: float,
    ) -> bool:
        """Update progress only while the job remains mutable."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _transactional_update(transaction) -> bool:
            snapshot = job_ref.get(transaction=transaction)
            if not snapshot.exists:
                logger.warning("job_progress_update_missing job_id=%s", job_id)
                return False
            current_status = str((snapshot.to_dict() or {}).get("status") or "")
            if stale_cpu_claim(job_id, snapshot.to_dict() or {}):
                return False
            if current_status not in _MUTABLE_PROGRESS_STATUSES:
                logger.info(
                    "job_progress_update_skipped job_id=%s current_status=%s",
                    job_id,
                    current_status or "missing",
                )
                return False
            transaction.set(
                job_ref,
                {
                    "status": status,
                    "step": step,
                    "message": message,
                    "progress": progress,
                    "updatedAt": firestore.SERVER_TIMESTAMP,
                },
                merge=True,
            )
            return True

        try:
            return _transactional_update(transaction)
        except Exception:
            logger.exception("job_progress_update_failed job_id=%s", job_id)
            raise

    def stop_job(self, job_id: str) -> str:
        """Atomically stop an active job before its publication point."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _stop(transaction) -> str:
            snapshot = job_ref.get(transaction=transaction)
            data = (snapshot.to_dict() or {}) if snapshot.exists else {}
            if data.get("status") not in _MUTABLE_PROGRESS_STATUSES or data.get("pastStopPoint"):
                return "too_late"
            transaction.set(
                job_ref,
                {
                    "status": "cancelled",
                    "cancelledBy": "user",
                    "step": "cancelled",
                    "message": backend_message("job.stopped"),
                    "progress": 1.0,
                    "stoppedAt": firestore.SERVER_TIMESTAMP,
                    "updatedAt": firestore.SERVER_TIMESTAMP,
                },
                merge=True,
            )
            return "stopped"

        return _stop(transaction)

    def pass_stop_point(self, job_id: str, *, chimera_frames: int | None = None) -> bool:
        """Atomically commit to finishing, or observe that Stop won."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _pass(transaction) -> bool:
            snapshot = job_ref.get(transaction=transaction)
            data = (snapshot.to_dict() or {}) if snapshot.exists else {}
            if not snapshot.exists or data.get("status") == "cancelled" or stale_cpu_claim(job_id, data):
                return False
            fields = {"pastStopPoint": True, "updatedAt": firestore.SERVER_TIMESTAMP}
            if chimera_frames is not None:
                # Record the actual render under the same lease and cancellation guard.
                fields.update(
                    renderFrames=chimera_frames,
                    plannedEndFrame=chimera_frames - 28800,
                    audioTrack={"media_duration_seconds": chimera_frames / 48000},
                )
            transaction.set(job_ref, fields, merge=True)
            return True

        return _pass(transaction)

    def list_session_jobs(self, *, user_id: str, session_id: str) -> list[Tuple[str, Dict[str, Any]]]:
        """Return every job owned by one session, oldest first."""
        self._ensure_client()
        assert self._client is not None
        docs = (
            self._client.collection(self.collection)
            .where("userId", "==", user_id)
            .where("sessionId", "==", session_id)
            .stream()
        )
        jobs = [(doc.id, doc.to_dict() or {}) for doc in docs]
        # Sorted here: ordering in the query would need a composite index.
        jobs.sort(key=lambda item: _created_sort_key(item[1]))
        return jobs

    def list_active_jobs(self, *, user_id: str, session_id: str) -> list[Tuple[str, Dict[str, Any]]]:
        """Return queued and running jobs owned by one session."""
        return [
            (job_id, data)
            for job_id, data in self.list_session_jobs(user_id=user_id, session_id=session_id)
            if data.get("status") in _MUTABLE_PROGRESS_STATUSES
        ]

    def get_jobs(self, job_ids: list[str]) -> Dict[str, Dict[str, Any]]:
        """Read several jobs by ID in one batch; missing ones are left out."""
        unique_ids = list(dict.fromkeys(job_id for job_id in job_ids if job_id))
        if not unique_ids:
            return {}
        self._ensure_client()
        assert self._client is not None
        refs = [self._client.collection(self.collection).document(job_id) for job_id in unique_ids]
        return {
            snapshot.id: snapshot.to_dict() or {}
            for snapshot in self._client.get_all(refs)
            if snapshot.exists
        }

    def claim_dispatched_job(
        self,
        job_id: str,
        *,
        worker_id: str,
        lease_seconds: float,
        max_attempts: int,
        synthesis_role: Optional[str] = None,
    ) -> DispatchedJobClaim:
        """Take a queued (or lease-expired) dispatched job for one worker attempt.

        A worker that dies without releasing the job leaves it running; once
        its lease expires, the next dispatch takes it over as a new attempt.
        """
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _claim(transaction) -> DispatchedJobClaim:
            snapshot = job_ref.get(transaction=transaction)
            if not snapshot.exists:
                return DispatchedJobClaim("missing", {})
            data = snapshot.to_dict() or {}
            if synthesis_role is None and data.get("engine") in ("chimera","chimera_soulx"):
                return DispatchedJobClaim("wrong_route", data)
            if synthesis_role is not None:
                cpu = synthesis_role == "chimera"
                try:
                    spec = json.loads(data.get("synthesisSpecJson") or "{}")
                    plan = spec.get("arguments", {}).get("_chimera")
                except (TypeError, ValueError, AttributeError):
                    return DispatchedJobClaim("wrong_route", data)
                engine = data.get("engine","diffsinger")
                combined = engine == "chimera_soulx"
                if (engine not in ("diffsinger","chimera","chimera_soulx")
                        or (combined and data.get("dispatchRoute") != (synthesis_role or "standard"))
                        or (cpu or combined) != isinstance(plan, dict)
                        or (plan is not None and (not isinstance(plan,dict) or plan.get("engine") != engine
                                     or plan != data.get("chimeraPlan")
                                     or not plan.get("pricingDigest")
                                     or plan.get("pricingDigest") != data.get("pricingDigest")))
                        or data.get("jobKind") != "synthesis"
                        or cpu != (data.get("dispatchRoute") == "chimera")
                        or cpu != (data.get("engine") == "chimera")):
                    return DispatchedJobClaim("wrong_route", data)
            status = str(data.get("status") or "")
            if status not in _MUTABLE_PROGRESS_STATUSES:
                return DispatchedJobClaim("finished", data)
            now = datetime.now(timezone.utc)
            lease_expires_at = data.get("leaseExpiresAt")
            if (
                status == "running"
                and isinstance(lease_expires_at, datetime)
                and lease_expires_at > now
            ):
                return DispatchedJobClaim("busy", data)
            attempt = int(data.get("dispatchAttempt") or 0) + 1
            if attempt > max_attempts:
                return DispatchedJobClaim("exhausted", data, attempt=attempt - 1)
            transaction.set(
                job_ref,
                {
                    "status": "running",
                    "dispatchAttempt": attempt,
                    "leaseOwner": worker_id,
                    "leaseExpiresAt": now + timedelta(seconds=lease_seconds),
                    "updatedAt": firestore.SERVER_TIMESTAMP,
                },
                merge=True,
            )
            claimed = dict(data)
            claimed.update(
                {"status": "running", "dispatchAttempt": attempt, "leaseOwner": worker_id}
            )
            return DispatchedJobClaim("claimed", claimed, attempt=attempt)

        return _claim(transaction)

    def renew_job_lease(
        self, job_id: str, *, worker_id: str, lease_seconds: float
    ) -> bool:
        """Extend this worker's lease; False when the job is no longer its to run."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _renew(transaction) -> bool:
            snapshot = job_ref.get(transaction=transaction)
            data = (snapshot.to_dict() or {}) if snapshot.exists else {}
            if data.get("status") != "running" or data.get("leaseOwner") != worker_id:
                return False
            transaction.set(
                job_ref,
                {
                    "leaseExpiresAt": datetime.now(timezone.utc)
                    + timedelta(seconds=lease_seconds)
                },
                merge=True,
            )
            return True

        return _renew(transaction)

    def release_job_for_retry(
        self, job_id: str, *, worker_id: str, message: str
    ) -> bool:
        """Put an interrupted job back in the queue so the next dispatch can take it."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _release(transaction) -> bool:
            snapshot = job_ref.get(transaction=transaction)
            data = (snapshot.to_dict() or {}) if snapshot.exists else {}
            if data.get("status") != "running" or data.get("leaseOwner") != worker_id:
                return False
            transaction.set(
                job_ref,
                {
                    "status": "queued",
                    "message": message,
                    "leaseOwner": firestore.DELETE_FIELD,
                    "leaseExpiresAt": firestore.DELETE_FIELD,
                    "pastStopPoint": firestore.DELETE_FIELD,
                    "updatedAt": firestore.SERVER_TIMESTAMP,
                },
                merge=True,
            )
            return True

        return _release(transaction)

    def fail_job_if_active(
        self, job_id: str, *, message: str, error: str, job_kind: str
    ) -> bool:
        """Mark a still queued or running job failed; leave a finished one alone."""
        self._ensure_client()
        assert self._client is not None
        job_ref = self._client.collection(self.collection).document(job_id)
        transaction = self._client.transaction()

        @firestore.transactional
        def _fail(transaction) -> bool:
            snapshot = job_ref.get(transaction=transaction)
            data = (snapshot.to_dict() or {}) if snapshot.exists else {}
            if str(data.get("status") or "") not in _MUTABLE_PROGRESS_STATUSES:
                return False
            transaction.set(
                job_ref,
                {
                    "status": "failed",
                    "step": "error",
                    "message": message,
                    "errorMessage": message,
                    "error": error,
                    "progress": 1.0,
                    "jobKind": job_kind,
                    "updatedAt": firestore.SERVER_TIMESTAMP,
                },
                merge=True,
            )
            return True

        return _fail(transaction)

    def get_latest_job_by_session(
        self, *, user_id: str, session_id: str
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Return the most recent job for a user/session pair."""
        self._ensure_client()
        query = (
            self._client.collection(self.collection)
            .where("userId", "==", user_id)
            .where("sessionId", "==", session_id)
            .order_by("updatedAt", direction=firestore.Query.DESCENDING)
            .limit(1)
        )
        docs = list(query.stream())
        if not docs:
            return None
        doc = docs[0]
        data = doc.to_dict() or {}
        return doc.id, data

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Return a job's data by ID alone (for workers and dispatchers)."""
        self._ensure_client()
        doc = self._client.collection(self.collection).document(job_id).get()
        return (doc.to_dict() or {}) if doc.exists else None

    def get_job_by_id(
        self, *, job_id: str, user_id: str, session_id: str
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Return one job when it belongs to the requested user/session."""
        self._ensure_client()
        doc = self._client.collection(self.collection).document(job_id).get()
        if not doc.exists:
            return None
        data = doc.to_dict() or {}
        if data.get("userId") != user_id or data.get("sessionId") != session_id:
            return None
        return doc.id, data

    def get_latest_job_for_session(self, *, session_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Return the newest job for a verified session-scoped test diagnostic."""
        self._ensure_client()
        query = (
            self._client.collection(self.collection)
            .where("sessionId", "==", session_id)
            .order_by("updatedAt", direction=firestore.Query.DESCENDING)
            .limit(1)
        )
        docs = list(query.stream())
        if not docs:
            return None
        doc = docs[0]
        return doc.id, doc.to_dict() or {}

    # Line-preparation names, kept for existing callers.
    claim_preprocess_job = claim_dispatched_job
    renew_preprocess_lease = renew_job_lease
    release_preprocess_job_for_retry = release_job_for_retry


def _created_sort_key(data: Dict[str, Any]) -> float:
    created = data.get("createdAt")
    if isinstance(created, datetime):
        return created.timestamp()
    if isinstance(created, str):
        try:
            return datetime.fromisoformat(created).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def build_progress_payload(job_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize job data into a progress payload for clients."""
    raw_status = data.get("status", "idle")
    status = raw_status
    if raw_status == "completed":
        status = "done"
    elif raw_status in {"failed", "cancelled", "credit_reconciliation_required"}:
        status = "error"
    if raw_status == "cancelled" and data.get("cancelledBy") == "user":
        status = "stopped"
    billing = data.get("billing") if isinstance(data.get("billing"), dict) else {}
    payload: Dict[str, Any] = {
        "status": status,
        "step": data.get("step"),
        "message": data.get("message"),
        "progress": data.get("progress"),
        "audio_url": data.get("audioUrl"),
        "error": data.get("errorMessage"),
        "warning": data.get("warningMessage"),
        "job_id": job_id,
        "score_id": data.get("scoreId"),
        "score_version_no": data.get("scoreVersionNo"),
        "result_score_ref": data.get("resultScoreRef"),
        "job_kind": data.get("jobKind"),
        "review_required": data.get("reviewRequired"),
        "action_required": data.get("actionRequired"),
        "details": data.get("details"),
        "audio_track": data.get("audioTrack"),
        # The repeat setting this take was rendered with. The player plays the
        # instrumental MIDI in the same order, so the two stay in sync.
        "expand_repeats": data.get("expandRepeats"),
        "feedback": data.get("feedback"),
        "actual_duration_seconds": data.get("actualDurationSeconds"),
        "consumed_credits": data.get("consumedCredits"),
        "required_credits": billing.get("requiredCredits"),
        "billable_duration_seconds": billing.get("billableDurationSeconds"),
        "billing": billing or None,
        "credit_breakdown": data.get("creditBreakdown"),
        "performance_midi": data.get("performanceMidi"),
        # True only when this job actually wrote MIDI files. Billing cannot
        # answer this: a revision of an already-paid score regenerates MIDI
        # while charging no instrumental credits. The stored paths stay server
        # side; the client only needs the yes/no.
        "performance_midi_published": bool(data.get("performanceMidiPaths")),
        "updated_at": data.get("updatedAt"),
    }
    if raw_status == "credit_reconciliation_required":
        payload.pop("audio_url", None)
    return {key: value for key, value in payload.items() if value is not None}
