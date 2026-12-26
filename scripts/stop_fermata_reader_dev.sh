#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="${ROOT_DIR}/logs/fermata_reader_dev.pid"

if [[ ! -f "${PID_FILE}" ]]; then
  echo "No PID file found. PDF reader may not be running."
  exit 0
fi

pid="$(cat "${PID_FILE}")"
# After a reboot the recorded pid can belong to another program, so check the command.
if [[ "$(ps -o command= -p "${pid}" || true)" =~ fermata|cargo ]]; then
  kill "${pid}"
  # Wait for it, so a restart finds the port free.
  for _ in {1..50}; do
    kill -0 "${pid}" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "${pid}" 2>/dev/null; then
    echo "PDF reader (pid ${pid}) is still running." >&2
    exit 1
  fi
  echo "Stopped PDF reader (pid ${pid})."
else
  echo "PDF reader is not running."
fi

rm -f "${PID_FILE}"
