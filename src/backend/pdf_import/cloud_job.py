"""Production: starts one execution of the repair job (a Cloud Run Job)."""

from __future__ import annotations

import os

from . import google_api


def start(record) -> str:
    """Returns once Google has accepted it. The deployed job has every other setting."""
    job = os.getenv("PDF_IMPORT_JOB", "").strip()
    if not job:
        raise RuntimeError("PDF_IMPORT_JOB is not set (projects/PROJECT/locations/REGION/jobs/NAME)")
    settings = [{"name": "PDF_IMPORT_ID", "value": record["id"]}]
    answer = google_api.call(
        "POST",
        f"https://run.googleapis.com/v2/{job}:run",
        {"overrides": {"containerOverrides": [{"env": settings}]}},
    )
    return str(answer.get("name", ""))
