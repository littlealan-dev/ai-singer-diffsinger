#!/usr/bin/env bash
# Stop what start_local.sh started. The apps stop first; then the emulators save
# their data to data/emulators and exit.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="${ROOT_DIR}/logs/emulators_dev.pid"
LOG_FILE="${ROOT_DIR}/logs/emulators_dev.log"
STOP_TIMEOUT_SECONDS="${EMULATOR_STOP_TIMEOUT_SECONDS:-120}"
failed=0

# One service that fails to stop must not keep the others running.
for name in frontend backend share synthesis_worker synthesis_worker_premium preprocess_worker billing_backend fermata_reader; do
  "${ROOT_DIR}/scripts/stop_${name}_dev.sh" || failed=1
done

if [[ ! -f "${PID_FILE}" ]]; then
  echo "The emulators were not started by start_local.sh."
  exit "${failed}"
fi

pid="$(cat "${PID_FILE}")"
if kill -0 "${pid}" 2>/dev/null; then
  echo "Saving emulator data and stopping the emulators (pid ${pid})."
  # Only the CLI gets the signal: Firestore must stay up until its data is saved.
  kill -INT "${pid}"
  deadline=$((SECONDS + STOP_TIMEOUT_SECONDS))
  while kill -0 "${pid}" 2>/dev/null; do
    if ((SECONDS >= deadline)); then
      echo "The emulators are still running after ${STOP_TIMEOUT_SECONDS}s. They were left alone, so no data is lost." >&2
      echo "See logs/emulators_dev.log, then run this script again." >&2
      exit 1
    fi
    sleep 0.5
  done
fi

# Anything left in the process group is a child the CLI failed to stop.
if kill -TERM -- "-${pid}" 2>/dev/null; then
  echo "Stopped emulator children that outlived the CLI."
fi

# The CLI can fail to save and still exit, so look for its own success message.
# Emulators that never became ready had nothing to save.
if grep -q "All emulators ready" "${LOG_FILE}" 2>/dev/null && ! grep -q "Export complete" "${LOG_FILE}"; then
  firestore="$(lsof -nP -t -iTCP:8080 -sTCP:LISTEN 2>/dev/null | head -1 || true)"
  {
    echo
    echo "WARNING: THE SAVE FAILED. Everything since the last start is not saved."
    [[ ! -d "${ROOT_DIR}/data/emulators" ]] || echo "Your last good save is unchanged: data/emulators"
    if [[ -n "${firestore}" ]]; then
      echo "Firestore (pid ${firestore}, port 8080) still holds your database in memory."
      echo "Do not stop it or restart the Mac before its data is exported."
    fi
    echo "The error is at the end of ${LOG_FILE}"
  } >&2
  # Keep the pid file while there is data to rescue, so this warning comes back.
  [[ -n "${firestore}" ]] || rm -f "${PID_FILE}"
  exit 1
fi
rm -f "${PID_FILE}"
echo "Emulators stopped."
exit "${failed}"
