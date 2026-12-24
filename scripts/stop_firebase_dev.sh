#!/usr/bin/env bash
# Save the data of the emulators started by start_firebase_dev.sh, then stop them.
# If the save fails they keep running, because the data is only in their memory.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${LOG_DIR}/firebase_dev.pid"
FIRESTORE_PID_FILE="${LOG_DIR}/firebase_dev.firestore.pid"
EMPTY_MARKER="${LOG_DIR}/firebase_dev.empty"
SAVES_DIR="${FIREBASE_DEV_SAVES_DIR:-${ROOT_DIR}/../emulator-backups}"
STOP_TIMEOUT_SECONDS="${FIREBASE_DEV_STOP_TIMEOUT_SECONDS:-60}"
HUB_PORT=4400

usage() {
  cat <<TEXT
Usage: scripts/stop_firebase_dev.sh [--save SAVE | --no-save]

  (no option)   Save to the usual save, "on-exit", then stop.
  --save SAVE   Save somewhere else: a name in emulator-backups, or a path.
  --no-save     Stop and lose everything changed since the start.

A save that is replaced is kept once, as SAVE.previous.
After "start_firebase_dev.sh --empty" you must choose one of the options.

Saves are in ${SAVES_DIR}
TEXT
}

save="on-exit"
no_save=0
chosen=0
while (($#)); do
  case "$1" in
    --save)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || { echo "--save needs a name or path." >&2; exit 2; }
      save="${2%/}"
      chosen=$((chosen + 1))
      shift 2
      ;;
    --no-save) no_save=1; chosen=$((chosen + 1)); shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done
if ((chosen > 1)); then
  echo "Use only one of --save and --no-save." >&2
  exit 2
fi

if [[ ! -f "${PID_FILE}" ]]; then
  echo "No Firebase emulators started by start_firebase_dev.sh are running."
  exit 0
fi
pid="$(cat "${PID_FILE}")"

# After a reboot the recorded pid can belong to another program, so check the command.
is_running() { [[ "$(ps -o command= -p "${pid}" || true)" == *emulators:start* ]]; }

# The pid of our Firestore, if it is still running. It is not in the CLI's group.
firestore_pid() {
  local java
  java="$(cat "${FIRESTORE_PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${java}" && "$(ps -o command= -p "${java}" || true)" == *firestore-emulator* ]]; then
    echo "${java}"
  fi
}

still_running() {
  echo "The emulators are still running, so no data is lost." >&2
  exit 1
}

if ! is_running && [[ "${no_save}" == 0 ]] && [[ -n "$(firestore_pid)" ]]; then
  echo "The Firebase CLI died, but Firestore (port 8080) still holds its data in memory." >&2
  echo "This script cannot save it. Export it by hand first, or use --no-save to lose it." >&2
  exit 1
fi

if is_running && [[ "${no_save}" == 0 ]]; then
  if [[ -f "${EMPTY_MARKER}" && "${chosen}" == 0 ]]; then
    echo "These emulators were started with no data, so the usual save is not replaced by default." >&2
    echo "Choose --save SAVE or --no-save." >&2
    still_running
  fi

  [[ "${save}" == */* ]] || save="${SAVES_DIR}/${save}"
  if [[ -e "${save}" && ! -f "${save}/firebase-export-metadata.json" ]]; then
    echo "${save} exists and is not an emulator save, so it is not replaced." >&2
    still_running
  fi
  mkdir -p "$(dirname "${save}")"
  save="$(cd "$(dirname "${save}")" && pwd)/$(basename "${save}")"

  # Another project's emulators could hold the port, and theirs is the wrong data.
  if [[ "$(lsof -nP -t -iTCP:"${HUB_PORT}" -sTCP:LISTEN 2>/dev/null | head -1 || true)" != "${pid}" ]]; then
    echo "Port ${HUB_PORT} does not belong to these emulators, so their data cannot be saved." >&2
    still_running
  fi

  echo "Saving to ${save}."
  # Save under another name first, so a failed save never replaces a good one.
  partial="${save}.partial"
  rm -rf "${partial}"
  mkdir "${partial}"
  body="$(python3 -c 'import json, sys; print(json.dumps({"path": sys.argv[1], "initiatedBy": "stop_firebase_dev.sh"}))' "${partial}")"
  if ! reply="$(curl -sS --fail-with-body -X POST -H "Content-Type: application/json" \
    -d "${body}" "http://127.0.0.1:${HUB_PORT}/_admin/export" 2>&1)" ||
    [[ ! -f "${partial}/firebase-export-metadata.json" ]]; then
    echo "${reply}" >&2
    echo "The save failed. See ${LOG_DIR}/firebase_dev.log." >&2
    rm -rf "${partial}"
    still_running
  fi
  if [[ -e "${save}" ]]; then
    rm -rf "${save}.previous"
    mv "${save}" "${save}.previous"
  fi
  mv "${partial}" "${save}"
  echo "Saved."
fi

if is_running; then
  echo "Stopping the Firebase emulators (pid ${pid})."
  kill -INT "${pid}"
  deadline=$((SECONDS + STOP_TIMEOUT_SECONDS))
  while is_running; do
    if ((SECONDS >= deadline)); then
      echo "They are still running after ${STOP_TIMEOUT_SECONDS}s. See ${LOG_DIR}/firebase_dev.log." >&2
      exit 1
    fi
    sleep 0.5
  done
fi

# Stop any child that outlived the CLI, or it keeps its port.
leftover="$(firestore_pid) $(pgrep -g "${pid}" -f 'npm|next' || true)"
if [[ -n "${leftover// /}" ]]; then
  kill -TERM ${leftover} 2>/dev/null || true
  echo "Stopped emulator children that outlived the CLI."
fi
rm -f "${PID_FILE}" "${FIRESTORE_PID_FILE}" "${EMPTY_MARKER}"
echo "Firebase emulators stopped."
