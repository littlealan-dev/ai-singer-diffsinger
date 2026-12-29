#!/usr/bin/env bash
# Builds the sandbox image the PDF repair agent runs in, for local dev only. Nothing is pushed.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${PDF_IMPORT_SANDBOX_IMAGE:-sightsinger-pdf-sandbox:local}"

docker build -t "${IMAGE}" \
  --build-context "engraver=${ROOT_DIR}/src/backend/pdf_import/validate" \
  "${ROOT_DIR}/docker/pdf-import-sandbox"
echo "Built ${IMAGE}"
