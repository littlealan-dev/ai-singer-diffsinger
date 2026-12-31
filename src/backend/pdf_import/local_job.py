"""Local dev only: starts the repair job's container, where production starts a Cloud Run Job."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import agent, google_api, sandbox

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "run_pdf_import_job_local.sh"
LOG = ROOT / "logs" / "pdf_import_job.log"
IMAGE = "sightsinger-pdf-job:local"


def _check(bucket) -> None:
    if os.getenv("APP_ENV") != "dev":
        raise RuntimeError("PDF_IMPORT_JOB_TRANSPORT=docker is for local dev only (APP_ENV=dev)")
    if not bucket:
        raise RuntimeError("the job needs BACKEND_USE_STORAGE=true: it can't see this machine's folders")
    for name in ("PDF_IMPORT_API_URL", "PDF_IMPORT_JOB_TOKEN"):
        if not os.getenv(name):
            raise RuntimeError(f"{name} is not set (scripts/start_backend_dev.sh sets it)")
    agent.api_key()
    images = [os.getenv("PDF_IMPORT_JOB_IMAGE", IMAGE)]
    if sandbox.on_google():
        sandbox.check_ready()
        if not google_api.stub():
            raise RuntimeError("the job's container has no Google login: set GOOGLE_API_STUB_URL (scripts/google_api_stub.py)")
    else:
        images.append(sandbox.image())
    for image in images:
        done = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if done.returncode:
            raise RuntimeError(
                f"{image}: {done.stderr.strip()[-300:]}. "
                "Start Docker, and build the images with scripts/build_pdf_import_images_local.sh"
            )


def start(record, bucket) -> None:
    """Returns at once. The container outlives this server, as the cloud's does."""
    _check(bucket)
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("ab") as log:
        subprocess.Popen(
            [str(SCRIPT), record["id"], str(record["round"])],
            env=dict(os.environ, STORAGE_BUCKET=bucket),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
