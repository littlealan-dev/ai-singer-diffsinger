"""Private PDF import files and Firestore state transitions."""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import storage_client
from src.backend.firebase_app import get_firestore_client
from src.backend.sing_all import ACTIVE_JOB_STATUSES

from .quote import ImportErrorCode

logger = logging.getLogger(__name__)

FILES_LIFE = timedelta(days=30)  # after the import ended: as long as Cloud Logging keeps logs (Alan, 2026-12-30)
SONG_FILES = ("result.musicxml", "full_score.json")  # the Song uses these: they stay


def now():
    return datetime.now(timezone.utc)


def is_agent():
    return os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") == "agent"


def ended(by):
    """What a record gets when it ends. `by`: user, replace, expiry, job, cleanup or reader."""
    stamp = now()
    return dict(endedAt=stamp.isoformat(), endedBy=by, filesDeleteAt=(stamp + FILES_LIFE).isoformat())


def event(record, name, **fields):
    context = dict(
        importId=record["id"],
        round=record["round"],
        copyistRev=(record.get("fermata") or {}).get("copyistRev"),
        rateVersion=record.get("rateVersion", os.getenv("PDF_IMPORT_RATE_VERSION", "2026-12-29")),
        sandboxImage=os.getenv("PDF_IMPORT_SANDBOX", "docker") if is_agent() else "fake",
        execution=(record.get("repair") or {}).get("execution"),
    )
    logger.info(
        "pdf_import_%s %s", name, json.dumps(context | fields), extra={"event": f"pdf_import_{name}"}
    )


def _ranges(data, encode):
    # Firestore rejects arrays of arrays. At the API boundary these are pairs.
    out = dict(data)
    for key in ("barRanges", "chosenBars"):
        if out.get(key):
            if encode:
                out[key] = [dict(first=a, last=b) for a, b in out[key]]
            else:
                out[key] = [[r["first"], r["last"]] for r in out[key]]
    if out.get("repair"):
        out["repair"] = _ranges(out["repair"], encode)
    return out


def encoded(data):
    return _ranges(data, True)


def read(ref, tx=None):
    return _ranges(ref.get(transaction=tx).to_dict() or {}, False)


def history(record, action, message=None):
    # The client replaces this context entry with the PDF card. The chat model's message is a normal entry.
    entry = dict(
        id=uuid4().hex,
        role="user" if action in ("created", "repair_started") else "assistant",
        content=f"pdf_import_{action}",
        timestamp=record["updatedAt"],
        pdfImportId=record["id"],
        pdfImportRound=record["round"],
    )
    # A finished score's card comes first. Any other card comes after the message that explains it.
    entries = [entry] if message is None else [entry, message] if action == "done" else [message, entry]
    return firestore.ArrayUnion(entries)


def busy(db, tx, record, user):
    parent = user.get("activeSingAllJobId")
    if parent:
        job = read(db.collection("singAllJobs").document(parent), tx)
        if job.get("sessionId") == record["sessionId"] and job.get("status") in ACTIVE_JOB_STATUSES:
            return True
    query = db.collection("jobs").where(filter=FieldFilter("sessionId", "==", record["sessionId"]))
    return any(doc.get("status") in {"queued", "running"} for doc in query.stream(transaction=tx))


class Store:
    def __init__(self, settings):
        self.db = get_firestore_client()
        self.bucket = settings.storage_bucket if settings.backend_use_storage else None
        self.root = Path(settings.data_dir) / "pdf-imports"

    def ref(self, identifier):
        if not identifier or "/" in identifier:
            raise ImportErrorCode(404, "import_not_found")
        return self.db.collection("pdfImports").document(identifier)

    def session(self, record):
        return self.db.collection("sessions").document(record["sessionId"])

    def user(self, record):
        return self.db.collection("users").document(record["uid"])

    def get(self, identifier, uid):
        data = read(self.ref(identifier))
        if data.get("uid") != uid:
            raise ImportErrorCode(404, "import_not_found")
        return data

    def quote(self, identifier):
        if not isinstance(identifier, str) or not identifier or "/" in identifier:
            return None
        return read(self.db.collection("pdfImportQuotes").document(identifier))

    def save_quote(self, quote):
        @firestore.transactional
        def persist(tx):
            record = read(self.ref(quote["importId"]), tx)
            if record.get("status") != "choosing" or record["round"] != quote["round"]:
                raise ImportErrorCode(409, "import_not_choosing")
            tx.create(self.db.collection("pdfImportQuotes").document(quote["quoteId"]), encoded(quote))

        persist(self.db.transaction())

    def create(self, record):
        @firestore.transactional
        def persist(tx):
            song = self.session(record)
            state = read(song, tx)
            if state.get("userId") != record["uid"]:
                raise ImportErrorCode(404, "import_not_found")
            active = state.get("activePdfImportId")
            if active:
                prior = read(self.ref(active), tx)
                if (
                    prior.get("status") == "choosing"
                    and prior["file"]["sha256"] == record["file"]["sha256"]
                    and prior["fermata"]["copyistRev"] == record["fermata"]["copyistRev"]
                ):
                    return prior
                raise ImportErrorCode(409, "song_busy")
            if busy(self.db, tx, record, read(self.user(record), tx)):
                raise ImportErrorCode(409, "song_busy")
            updates = {"history": history(record, "created")}
            if not state.get("songCreatedAt"):
                updates.update(
                    songCreatedAt=firestore.SERVER_TIMESTAMP,
                    songListed=True,
                    titleEdited=False,
                    title=(record.get("draft") or {}).get("title") or "Untitled",
                )
            if record["status"] == "choosing":
                updates["activePdfImportId"] = record["id"]
            tx.create(self.ref(record["id"]), encoded(record))
            tx.update(song, updates)
            return record

        return persist(self.db.transaction())

    def end_choice(self, record, status, by):
        @firestore.transactional
        def end(tx):
            ref = self.ref(record["id"])
            current = read(ref, tx)
            if current.get("status") != "choosing":
                if status == "expired":
                    return None
                raise ImportErrorCode(409, "import_not_choosing")
            song = self.session(current)
            state = read(song, tx)
            patch = dict(status=status, expiresAt=None, updatedAt=now().isoformat(), **ended(by))
            tx.update(ref, patch)
            if state.get("activePdfImportId") == current["id"]:
                tx.update(
                    song,
                    dict(activePdfImportId=firestore.DELETE_FIELD, history=history(current | patch, status)),
                )
            return current | patch

        closed = end(self.db.transaction())
        if closed:
            event(closed, status, by=by)
            return closed
        return self.get(record["id"], record["uid"])

    def put(self, record, name, data):
        key = prefix(record) + name
        if self.bucket:
            mime = {".pdf": "application/pdf", ".musicxml": "application/vnd.recordare.musicxml+xml"}.get(
                Path(name).suffix, "application/json"
            )
            storage_client.upload_bytes(self.bucket, data, key, mime)
        else:
            path = self.root / record["id"] / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return key

    def download(self, record, name):
        if self.bucket:
            return storage_client.download_bytes(self.bucket, prefix(record) + name)
        return (self.root / record["id"] / name).read_bytes()

    def delete_files(self, record, keep=()):
        if self.bucket:
            for blob in storage_client.list_blobs(self.bucket, prefix(record)):
                if Path(blob.name).name not in keep:
                    storage_client.delete_blob(self.bucket, blob.name)
        elif keep:
            for path in (self.root / record["id"]).glob("*"):
                if path.name not in keep:
                    path.unlink()
        else:
            shutil.rmtree(self.root / record["id"], ignore_errors=True)

    def delete_old_files(self, record):
        self.delete_files(record, keep=SONG_FILES)
        self.ref(record["id"]).update(
            {"filesDeleteAt": firestore.DELETE_FIELD, "filesDeletedAt": now().isoformat()}
        )


def prefix(record):
    return f"users/{record['uid']}/sessions/{record['sessionId']}/pdf-imports/{record['id']}/"
