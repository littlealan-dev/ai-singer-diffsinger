"""The API's side of the records: creating, ending and deleting imports, and their quotes."""

from __future__ import annotations

import os
import shutil
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import storage_client
from src.backend.sing_all import ACTIVE_JOB_STATUSES

from .records import ImportErrorCode, Records, encoded, event, now, prefix, read

FILES_LIFE = timedelta(days=30)  # after the import ended: as long as Cloud Logging keeps logs (Alan, 2026-12-30)
SONG_FILES = ("result.musicxml", "full_score.json")  # the Song uses these: they stay


def is_agent():
    return os.getenv("PDF_IMPORT_REPAIR_MODE", "fake") == "agent"


def ended(by):
    """What a record gets when it ends. `by`: user, replace, expiry, job, cleanup or reader."""
    stamp = now()
    return dict(endedAt=stamp.isoformat(), endedBy=by, filesDeleteAt=(stamp + FILES_LIFE).isoformat())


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
    """True while a Sing All, or a take, split or mix, runs in the record's Song."""
    parent = user.get("activeSingAllJobId")
    if parent:
        job = read(db.collection("singAllJobs").document(parent), tx)
        if job.get("sessionId") == record["sessionId"] and job.get("status") in ACTIVE_JOB_STATUSES:
            return True
    query = db.collection("jobs").where(filter=FieldFilter("sessionId", "==", record["sessionId"]))
    return any(doc.get("status") in {"queued", "running"} for doc in query.stream(transaction=tx))


class Store(Records):
    def __init__(self, settings):
        super().__init__(
            settings.storage_bucket if settings.backend_use_storage else None,
            Path(settings.data_dir) / "pdf-imports",
        )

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

    def create(self, record, replaces=None):
        """Open an import. The one it replaces, if any, is cancelled in the same write."""
        @firestore.transactional
        def persist(tx):
            cancel = None
            song = self.session(record)
            state = read(song, tx)
            if state.get("userId") != record["uid"]:
                raise ImportErrorCode(404, "import_not_found")
            active = state.get("activePdfImportId")
            # A PDF that was refused only says so in the chat; the one that is open stays open.
            if active and record["status"] != "refused":
                prior = read(self.ref(active), tx)
                if (
                    prior.get("status") == "choosing"
                    and prior["file"]["sha256"] == record["file"]["sha256"]
                    and prior["fermata"]["copyistRev"] == record["fermata"]["copyistRev"]
                ):
                    return prior
                if not replaces:
                    raise ImportErrorCode(409, "song_busy")
            if replaces and record["status"] != "refused":
                cancel = self.replace(replaces, state, tx)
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
            if cancel:
                cancel()
            tx.create(self.ref(record["id"]), encoded(record))
            tx.update(song, updates)
            return record

        return persist(self.db.transaction())

    def replace(self, expected, state, tx):
        """Another score takes the place of `expected`, whose pages are being chosen. Returns what writes that.

        Refused when the Song's import has moved on since the user chose Replace: converted, closed, or in another
        round. `state` is the Song, read in the same transaction as the new score's own write.
        """
        current = read(self.ref(expected["id"]), tx)
        if (
            state.get("activePdfImportId") != expected["id"]
            or current.get("status") != "choosing"
            or current["round"] != expected["round"]
        ):
            raise ImportErrorCode(409, "song_busy")
        return lambda: self._end(tx, current, "cancelled", "replace")

    def _end(self, tx, current, status, by, *, in_song=True):
        patch = dict(status=status, expiresAt=None, updatedAt=now().isoformat(), **ended(by))
        tx.update(self.ref(current["id"]), patch)
        if in_song:
            tx.update(
                self.session(current),
                dict(activePdfImportId=firestore.DELETE_FIELD, history=history(current | patch, status)),
            )
        return current | patch

    def end_choice(self, record, status, by):
        @firestore.transactional
        def end(tx):
            current = read(self.ref(record["id"]), tx)
            if current.get("status") != "choosing":
                if status == "expired":
                    return None
                raise ImportErrorCode(409, "import_not_choosing")
            state = read(self.session(current), tx)
            return self._end(tx, current, status, by, in_song=state.get("activePdfImportId") == current["id"])

        closed = end(self.db.transaction())
        if closed:
            event(closed, status, by=by)
            return closed
        return self.get(record["id"], record["uid"])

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
