#!/usr/bin/env bash
# Start the PDF reader (services/fermata-reader) in the background on port 8091.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${LOG_DIR}/fermata_reader_dev.pid"
LOG_FILE="${LOG_DIR}/fermata_reader_dev.log"
READER_PORT=8091
# The first start, and the first after a code change, compiles the reader.
STARTUP_TIMEOUT_SECONDS="${FERMATA_READER_STARTUP_TIMEOUT_SECONDS:-600}"

mkdir -p "${LOG_DIR}"

if [[ -f "${PID_FILE}" ]]; then
  existing_pid="$(cat "${PID_FILE}")"
  # After a reboot the recorded pid can belong to another program, so check the command.
  if [[ "$(ps -o command= -p "${existing_pid}" || true)" =~ fermata|cargo ]]; then
    echo "PDF reader already running (pid ${existing_pid})."
    exit 0
  fi
  rm -f "${PID_FILE}"
fi

if lsof -nP -iTCP:"${READER_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port ${READER_PORT} is already in use; refusing to start another PDF reader." >&2
  exit 1
fi

nohup "${ROOT_DIR}/scripts/run_fermata_reader_local.sh" >"${LOG_FILE}" 2>&1 </dev/null &
pid=$!
echo "${pid}" >"${PID_FILE}"
echo "Waiting for the PDF reader to become ready (pid ${pid}). It compiles first if its code changed."

deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
until curl -fs --max-time 1 "http://127.0.0.1:${READER_PORT}/healthz" >/dev/null 2>&1; do
  if ! kill -0 "${pid}" 2>/dev/null || ((SECONDS >= deadline)); then
    echo "The PDF reader did not start. Last lines of ${LOG_FILE}:" >&2
    tail -20 "${LOG_FILE}" >&2
    "${ROOT_DIR}/scripts/stop_fermata_reader_dev.sh" >&2 || true
    exit 1
  fi
  sleep 0.5
done
echo "PDF reader started (pid ${pid}). Logs: ${LOG_FILE}"
