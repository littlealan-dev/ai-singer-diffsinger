#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"
python_bin="${PYTHON_BIN:-${ROOT_DIR}/.venv310/bin/python}"
if ! "${python_bin}" -m src.chimera.release >/dev/null; then
  echo "Check Node and run sh src/chimera/build.sh before starting CHIMERA." >&2
  exit 1
fi
export BACKEND_DEV_NAME=chimera_worker_dev
export BACKEND_EXTRA_ENV_FILE="${ROOT_DIR}/env/chimera-worker.dev.env"
exec "${ROOT_DIR}/scripts/start_backend_dev.sh"
