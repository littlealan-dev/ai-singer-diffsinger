#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The PDF repair's two images, when real repairs are on. Unchanged ones take a few seconds.
if grep -qsE '^(export )?PDF_IMPORT_REPAIR_MODE=agent' "${ROOT_DIR}/env/local.env"; then
  "${ROOT_DIR}/scripts/build_pdf_import_images_local.sh" \
    || echo "The PDF repair images were not built, so Convert will not start. Is Docker running?" >&2
fi
"${ROOT_DIR}/scripts/start_fermata_reader_dev.sh"
"${ROOT_DIR}/scripts/start_preprocess_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_premium_dev.sh"
"${ROOT_DIR}/scripts/start_backend_dev.sh"
"${ROOT_DIR}/scripts/start_share_dev.sh"
"${ROOT_DIR}/scripts/start_billing_backend_dev.sh"
"${ROOT_DIR}/scripts/start_frontend_dev.sh"
