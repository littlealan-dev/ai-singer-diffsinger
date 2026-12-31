"""One repair, then exit: what the repair job's container runs (Dockerfile.pdf-import-job).

The API starts it with PDF_IMPORT_ID. It saves how the repair ended, then calls the API, which finishes the import:
the score into the Song, the credits and the chat message. When that call never gets through, the API's clean-up
finishes the import from the saved outcome.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import time
from datetime import datetime

import httpx
from google.cloud import firestore

from src.mcp.logging_utils import configure_logging

from . import repair
from .logs import follow, log_error
from .records import Records, event, now, read

logger = logging.getLogger("src.backend.pdf_import.repair_job")  # also when run as __main__

# The API's answer can take minutes: it adds the score to the Song and asks the chat model for a message.
FINISH_SECONDS = 300
WAITS = (0, 5, 15, 45, 90, 180)


def claim(files, identifier):
    """The import, marked as started. None when there is nothing to do: a repair never runs twice."""
    ref = files.ref(identifier)

    @firestore.transactional
    def take(tx):
        record = read(ref, tx)
        if record.get("status") != "repairing" or record["repair"].get("jobStartedAt"):
            return None
        stamp = now().isoformat()
        mine = dict(
            jobStartedAt=stamp, heartbeatAt=stamp, execution=os.getenv("CLOUD_RUN_EXECUTION") or socket.gethostname()
        )
        tx.update(ref, {f"repair.{name}": value for name, value in mine.items()})
        record["repair"] |= mine
        return record

    return take(files.db.transaction())


def _headers(url):
    token = os.getenv("PDF_IMPORT_JOB_TOKEN")
    if token:  # local dev
        return {"X-PDF-Import-Job-Token": token}
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    return {"Authorization": f"Bearer {id_token.fetch_id_token(Request(), url)}"}


def tell_api(record):
    """Have the API finish the import. False when it can't be reached."""
    url = os.environ["PDF_IMPORT_API_URL"].rstrip("/")
    for number, wait in enumerate(WAITS, 1):
        time.sleep(wait)
        try:
            reply = httpx.post(
                f"{url}/internal/pdf-imports/{record['id']}/finish", headers=_headers(url), timeout=FINISH_SECONDS
            )
            if reply.is_success:
                return True
            problem = f"{reply.status_code} {reply.text[:200]}"
            # 409: another call is finishing it, and may still fail.
            if reply.is_client_error and reply.status_code not in (409, 429):
                logger.error("pdf_import_finish_refused %s", problem)
                return False
        except Exception as exc:
            log_error("finish_error", exc, logging.WARNING)
            problem = type(exc).__name__
        event(record, "finish_retried", attempt=number, problem=problem)
    return False


async def main() -> int:
    files = Records(os.environ["STORAGE_BUCKET"])
    identifier = os.environ["PDF_IMPORT_ID"]
    record = await asyncio.to_thread(claim, files, identifier)
    if record is None:
        logger.warning("pdf_import_job_not_needed %s", identifier)
        return 0
    follow(record)
    waited = now() - datetime.fromisoformat(record["repair"]["startedAt"])
    event(record, "job_started", wait_ms=round(waited.total_seconds() * 1000))
    await repair.run(files, record)
    return 0 if await asyncio.to_thread(tell_api, record) else 1


if __name__ == "__main__":
    configure_logging()
    sys.exit(asyncio.run(main()))
