#!/usr/bin/env bash
# Start everything needed to use the app locally: the Firebase emulators (with the
# marketing site), then every backend, worker and the UI (start_all_dev.sh).
#
# The emulators load and save this checkout's own data/emulators folder. The first
# start copies it from EMULATOR_SEED_DIR, which is only read, never written.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${LOG_DIR}/emulators_dev.pid"
LOG_FILE="${LOG_DIR}/emulators_dev.log"
DATA_DIR="${ROOT_DIR}/data/emulators"
# Storage emulators keep uploaded files in TMPDIR and delete them when they stop. In the
# usual TMPDIR, any other emulator on this Mac would delete this one's files.
FILES_DIR="${ROOT_DIR}/data/emulator-files"
SEED_DIR="${EMULATOR_SEED_DIR:-${ROOT_DIR}/../emulator-backups/on-exit}"
EMULATORS="auth,firestore,storage,apphosting"
STARTUP_TIMEOUT_SECONDS="${EMULATOR_STARTUP_TIMEOUT_SECONDS:-120}"
PORTS=(4000 4400 4500 5002 5173 8000 8001 8002 8003 8004 8005 8080 8091 9099 9150 9199)

mkdir -p "${LOG_DIR}" "${FILES_DIR}"

if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
  echo "Already running. Stop it first: scripts/stop_local.sh" >&2
  exit 1
fi

# Every checkout uses the same ports, so only one can run at a time.
busy=0
for port in "${PORTS[@]}"; do
  pid="$(lsof -nP -t -iTCP:"${port}" -sTCP:LISTEN 2>/dev/null | head -1 || true)"
  if [[ -n "${pid}" ]]; then
    folder="$(lsof -a -p "${pid}" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' || true)"
    echo "Port ${port} is in use by pid ${pid} (${folder:-unknown folder})." >&2
    busy=1
  fi
done
if [[ "${busy}" == 1 ]]; then
  echo "Stop those first. Nothing was started." >&2
  exit 1
fi

if [[ ! -d "${DATA_DIR}" && -f "${SEED_DIR}/firebase-export-metadata.json" ]]; then
  echo "Copying local emulator data from ${SEED_DIR}."
  mkdir -p "${ROOT_DIR}/data"
  # Copy under another name first, so a failed copy is never taken for the data.
  rm -rf "${DATA_DIR}.partial"
  cp -cR "${SEED_DIR}" "${DATA_DIR}.partial" 2>/dev/null || {
    rm -rf "${DATA_DIR}.partial"
    cp -R "${SEED_DIR}" "${DATA_DIR}.partial"
  }
  mv "${DATA_DIR}.partial" "${DATA_DIR}"
fi

args=(emulators:start --project sightsinger-app --only "${EMULATORS}" --export-on-exit "${DATA_DIR}")
if [[ -f "${DATA_DIR}/firebase-export-metadata.json" ]]; then
  args+=(--import "${DATA_DIR}")
fi

echo "Starting the Firebase emulators."
cd "${ROOT_DIR}"
# Job control gives the emulators their own process group, so stop_local.sh can
# find any child (Firestore's Java, the marketing server) that outlives the CLI.
set -m
TMPDIR="${FILES_DIR}" nohup firebase "${args[@]}" >"${LOG_FILE}" 2>&1 </dev/null &
emulator_pid=$!
set +m
echo "${emulator_pid}" >"${PID_FILE}"

deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
until grep -q "All emulators ready" "${LOG_FILE}"; do
  if ! kill -0 "${emulator_pid}" 2>/dev/null || ((SECONDS >= deadline)); then
    echo "The emulators did not start. Last lines of ${LOG_FILE}:" >&2
    tail -20 "${LOG_FILE}" >&2
    "${ROOT_DIR}/scripts/stop_local.sh" >&2 || true
    exit 1
  fi
  sleep 0.5
done
echo "Emulators ready (pid ${emulator_pid}). Logs: ${LOG_FILE}"

if ! "${ROOT_DIR}/scripts/start_all_dev.sh"; then
  echo "A service did not start, so everything is being stopped." >&2
  "${ROOT_DIR}/scripts/stop_local.sh" >&2 || true
  exit 1
fi

cat <<TEXT

Ready.
  App             http://localhost:5173/app
  Marketing site  http://localhost:5002
  Emulator UI     http://localhost:4000
Stop with: scripts/stop_local.sh
TEXT
