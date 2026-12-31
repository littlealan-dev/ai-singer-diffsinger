#!/usr/bin/env bash
# Builds the PDF import's two images, for local dev only: the repair job, and the sandbox its agent works in.
# Nothing is pushed. With nothing changed it takes a few seconds.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SANDBOX="${PDF_IMPORT_SANDBOX_IMAGE:-sightsinger-pdf-sandbox:local}"
JOB="${PDF_IMPORT_JOB_IMAGE:-sightsinger-pdf-job:local}"

docker build --quiet -t "${SANDBOX}" \
  --build-context "engraver=${ROOT_DIR}/src/backend/pdf_import/validate" \
  "${ROOT_DIR}/docker/pdf-import-sandbox"
echo "Built ${SANDBOX}"
docker build --quiet -t "${JOB}" -f "${ROOT_DIR}/Dockerfile.pdf-import-job" "${ROOT_DIR}"
echo "Built ${JOB}"
