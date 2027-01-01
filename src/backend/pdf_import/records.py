"""An import's record and files, as both the API and the repair job read and write them."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from src.backend import storage_client
from src.backend.firebase_app import get_firestore_client

logger = logging.getLogger(__name__)


class ImportErrorCode(Exception):
    """An error code the browser gets, with its HTTP status."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def now():
    return datetime.now(timezone.utc)


def event(record, name, **fields):
    repair = record.get("repair") or {}
    context = dict(
        importId=record["id"],
        round=record["round"],
        copyistRev=(record.get("fermata") or {}).get("copyistRev"),
        rateVersion=record.get("rateVersion", os.getenv("PDF_IMPORT_RATE_VERSION", "2026-12-29")),
        sandboxImage=(repair.get("versions") or {}).get("sandboxImage"),
        execution=repair.get("execution"),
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


def prefix(record):
    return f"users/{record['uid']}/sessions/{record['sessionId']}/pdf-imports/{record['id']}/"


def outcome_file(record):
    """How the round's repair ended, saved by the job for the API to finish the import from."""
    return f"outcome_{record['round']}.json"


class Records:
    def __init__(self, bucket, root=None):
        self.db = get_firestore_client()
        self.bucket = bucket
        self.root = root  # where files go without a bucket

    def ref(self, identifier):
        if not identifier or "/" in identifier:
            raise ImportErrorCode(404, "import_not_found")
        return self.db.collection("pdfImports").document(identifier)

    def session(self, record):
        return self.db.collection("sessions").document(record["sessionId"])

    def user(self, record):
        return self.db.collection("users").document(record["uid"])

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
