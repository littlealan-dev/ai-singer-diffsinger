#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

"${ROOT_DIR}/scripts/start_fermata_reader_dev.sh"
"${ROOT_DIR}/scripts/start_preprocess_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_premium_dev.sh"
"${ROOT_DIR}/scripts/start_backend_dev.sh"
"${ROOT_DIR}/scripts/start_share_dev.sh"
"${ROOT_DIR}/scripts/start_billing_backend_dev.sh"
"${ROOT_DIR}/scripts/start_frontend_dev.sh"
