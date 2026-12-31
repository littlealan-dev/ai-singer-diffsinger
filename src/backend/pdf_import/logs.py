"""What the import writes to the server's log. An error keeps its own words there, never in what the user gets."""

from __future__ import annotations

import json
import logging
import os
import re
import traceback

from src.mcp.logging_utils import set_log_context

logger = logging.getLogger(__name__)

MAX_ERROR = 2000
MAX_TRACE = 60_000
# Cloud Logging takes 256 KB in one entry. The agent's own file has every step in full.
MAX_STEP_TEXT = 8_000
MAX_STEP_ITEMS = 50
MAX_STEP = 100_000


def follow(record):
    """Every line from here on names this import, as credits do: pdf-import-{id}-{round}."""
    set_log_context(
        session_id=record["sessionId"], user_id=record["uid"], job_id=f"pdf-import-{record['id']}-{record['round']}"
    )


def _without_keys(text):
    for name in ("PDF_IMPORT_GEMINI_API_KEY", "GEMINI_API_KEY"):
        key = os.getenv(name, "").strip()
        if key:
            text = text.replace(key, "[key]")
    return re.sub(r"AIza[\w-]{30,}|(?<=Bearer )[\w.~+/=-]+", "[key]", text)


def original(exc):
    """The error in its own words, then what caused it."""
    found = []
    while exc is not None and len(found) < 5:
        found.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return _without_keys(" <- ".join(found))[:MAX_ERROR]


def log_error(name, exc, level=logging.ERROR, **fields):
    """The original error with its traceback."""
    trace = _without_keys("".join(traceback.format_exception(exc)))[-MAX_TRACE:]
    details = json.dumps(fields | {"error": original(exc)}, default=str, ensure_ascii=False)
    logger.log(level, "pdf_import_%s %s\n%s", name, details, trace, extra={"event": f"pdf_import_{name}"})


def _short(value):
    if isinstance(value, str) and len(value) > MAX_STEP_TEXT:
        return f"{value[:MAX_STEP_TEXT]}… [{len(value) - MAX_STEP_TEXT} more characters]"
    if isinstance(value, dict):
        return {key: _short(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        more = [f"[{len(value) - MAX_STEP_ITEMS} more]"] if len(value) > MAX_STEP_ITEMS else []
        return [_short(item) for item in value[:MAX_STEP_ITEMS]] + more
    return value


def log_step(data):
    """One step of the agent, as it happens, so that a container that dies doesn't take it along."""
    text = _without_keys(json.dumps(_short(data), default=str, ensure_ascii=False))[:MAX_STEP]
    logger.info("pdf_import_step %s", text, extra={"event": "pdf_import_step", "kind": data["kind"]})
