#!/usr/bin/env bash
# Start the Firebase emulators in the background. They are kept apart from
# start_all_dev.sh so the app can be restarted while they keep running.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${LOG_DIR}/firebase_dev.pid"
FIRESTORE_PID_FILE="${LOG_DIR}/firebase_dev.firestore.pid"
EMPTY_MARKER="${LOG_DIR}/firebase_dev.empty"
LOG_FILE="${LOG_DIR}/firebase_dev.log"
# Storage emulators keep uploaded files in TMPDIR and delete them when they stop. In the
# usual TMPDIR, any other emulator on this Mac would delete this one's files.
FILES_DIR="${ROOT_DIR}/data/emulator-files"
SAVES_DIR="${FIREBASE_DEV_SAVES_DIR:-${ROOT_DIR}/../emulator-backups}"
STARTUP_TIMEOUT_SECONDS="${FIREBASE_DEV_STARTUP_TIMEOUT_SECONDS:-120}"
PORTS=(4000 4400 4500 5002 8080 9099 9150 9199)

usage() {
  cat <<TEXT
Usage: scripts/start_firebase_dev.sh [--load SAVE | --empty]

  (no option)   Load the usual save, "on-exit".
  --load SAVE   Load another save: a name in emulator-backups, or a path.
  --empty       Start with no data.

Saves are in ${SAVES_DIR}
TEXT
}

save="on-exit"
empty=0
chosen=0
while (($#)); do
  case "$1" in
    --load)
      [[ -n "${2:-}" && "${2:-}" != --* ]] || { echo "--load needs the name or path of a save." >&2; exit 2; }
      save="$2"
      chosen=$((chosen + 1))
      shift 2
      ;;
    --empty) empty=1; chosen=$((chosen + 1)); shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done
if ((chosen > 1)); then
  echo "Use only one of --load and --empty." >&2
  exit 2
fi

# A plain name is a save in SAVES_DIR; anything with a slash is a path.
[[ "${save}" == */* ]] || save="${SAVES_DIR}/${save}"
if [[ "${empty}" == 0 && ! -f "${save}/firebase-export-metadata.json" ]]; then
  echo "No emulator save in ${save}. Nothing was started." >&2
  echo "Choose another with --load, or start with no data with --empty." >&2
  exit 1
fi

mkdir -p "${LOG_DIR}" "${FILES_DIR}"
# After a reboot the recorded pid can belong to another program, so check the command.
if [[ -f "${PID_FILE}" ]] && [[ "$(ps -o command= -p "$(cat "${PID_FILE}")" || true)" == *emulators:start* ]]; then
  echo "The Firebase emulators are already running (pid $(cat "${PID_FILE}"))."
  if ((chosen)); then
    echo "Your option was not applied. Run scripts/stop_firebase_dev.sh first." >&2
    exit 1
  fi
  exit 0
fi

busy=0
for port in "${PORTS[@]}"; do
  pid="$(lsof -nP -t -iTCP:"${port}" -sTCP:LISTEN 2>/dev/null | head -1 || true)"
  if [[ -n "${pid}" ]]; then
    echo "Port ${port} is in use by pid ${pid} ($(ps -o comm= -p "${pid}" || true))." >&2
    busy=1
  fi
done
if [[ "${busy}" == 1 ]]; then
  echo "Nothing was started. If these are emulators you started by hand, save their data before stopping them." >&2
  exit 1
fi

args=(emulators:start --project sightsinger-app --only auth,firestore,storage,apphosting,hosting)
if [[ "${empty}" == 1 ]]; then
  touch "${EMPTY_MARKER}"
  echo "Starting the Firebase emulators with no data."
else
  rm -f "${EMPTY_MARKER}"
  save="$(cd "${save}" && pwd)"
  args+=(--import "${save}")
  echo "Starting the Firebase emulators with ${save}."
fi

cd "${ROOT_DIR}"
# Job control gives the emulators their own process group, so the stop script can
# find a marketing server that outlives the CLI.
set -m
TMPDIR="${FILES_DIR}" nohup firebase "${args[@]}" >"${LOG_FILE}" 2>&1 </dev/null &
emulator_pid=$!
set +m
echo "${emulator_pid}" >"${PID_FILE}"
rm -f "${FIRESTORE_PID_FILE}"

deadline=$((SECONDS + STARTUP_TIMEOUT_SECONDS))
until grep -q "All emulators ready" "${LOG_FILE}"; do
  if ! kill -0 "${emulator_pid}" 2>/dev/null || ((SECONDS >= deadline)); then
    echo "The emulators did not start. Last lines of ${LOG_FILE}:" >&2
    tail -20 "${LOG_FILE}" >&2
    "${ROOT_DIR}/scripts/stop_firebase_dev.sh" --no-save >&2 || true
    exit 1
  fi
  sleep 0.5
done
# Firestore's Java leaves the group, and holds the data if the CLI dies.
pgrep -P "${emulator_pid}" -f firestore-emulator >"${FIRESTORE_PID_FILE}" || true

cat <<TEXT
Firebase emulators ready (pid ${emulator_pid}). Logs: ${LOG_FILE}
  Emulator UI     http://localhost:4000
  Marketing site  http://localhost:5002
The data is only in memory until you run scripts/stop_firebase_dev.sh.
TEXT
