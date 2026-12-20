#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Read local overrides only for this check. Each launcher loads its own environment.
if (
  source "${ROOT_DIR}/env/dev.env"
  if [[ -f "${ROOT_DIR}/env/local.env" ]]; then
    source "${ROOT_DIR}/env/local.env"
  fi
  [[ "${CHIMERA_ENABLED:-false}" == true ]]
); then
  "${ROOT_DIR}/scripts/start_chimera_worker_dev.sh"
fi

"${ROOT_DIR}/scripts/start_preprocess_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_dev.sh"
"${ROOT_DIR}/scripts/start_synthesis_worker_premium_dev.sh"
"${ROOT_DIR}/scripts/start_backend_dev.sh"
"${ROOT_DIR}/scripts/start_share_dev.sh"
"${ROOT_DIR}/scripts/start_billing_backend_dev.sh"
"${ROOT_DIR}/scripts/start_frontend_dev.sh"
