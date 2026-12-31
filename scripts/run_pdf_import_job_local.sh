#!/usr/bin/env bash
# Runs one PDF repair in local dev: the job's container and its sandbox, side by side.
# The backend starts it (src/backend/pdf_import/local_job.py). In production Cloud Run and Google's sandbox do this.
# With PDF_IMPORT_SANDBOX=google the job asks Google for its sandbox, and only the job is started here.
#
#   job      reaches Gemini, this machine's emulators and backend, and the sandbox
#   sandbox  reaches nothing: its network has no way out, and it gets no settings
set -euo pipefail

IMPORT_ID="$1"
ROUND="$2"
NAME="sightsinger-pdf-${IMPORT_ID}-${ROUND}"
SANDBOX_IMAGE="${PDF_IMPORT_SANDBOX_IMAGE:-sightsinger-pdf-sandbox:local}"
JOB_IMAGE="${PDF_IMPORT_JOB_IMAGE:-sightsinger-pdf-job:local}"
# The sandbox ends by itself, whatever becomes of the job.
TTL_SECONDS=$(( ${PDF_IMPORT_MAX_WALL_SECONDS:-3600} + 600 ))

clean_up() {
  docker rm --force "${NAME}-job" "${NAME}-sandbox" >/dev/null 2>&1 || true
  docker network rm "${NAME}" >/dev/null 2>&1 || true
}
trap clean_up EXIT
clean_up

# From inside a container, this machine has another name.
from_container() { sed -E 's#(127\.0\.0\.1|localhost)#host.docker.internal#' <<<"$1"; }

LIMITS=(--init --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges --pids-limit 256)

echo "===== ${NAME} start $(date -u +%Y-%m-%dT%H:%M:%SZ) ====="
if [[ "${PDF_IMPORT_SANDBOX:-local}" == "google" ]]; then
  box=(
    --env PDF_IMPORT_SANDBOX --env PDF_IMPORT_SANDBOX_INSTANCE --env PDF_IMPORT_SANDBOX_TEMPLATE
    --env "GOOGLE_API_STUB_URL=$(from_container "${GOOGLE_API_STUB_URL}")"
  )
else
  box=(--env "PDF_IMPORT_SANDBOX_URL=http://sandbox:8080")
  docker network create --internal "${NAME}" >/dev/null
  docker run --detach --rm --name "${NAME}-sandbox" --network "${NAME}" --network-alias sandbox \
    "${LIMITS[@]}" --memory 4g --memory-swap 4g --cpus 2 \
    "${SANDBOX_IMAGE}" timeout --kill-after=10 "${TTL_SECONDS}" python /opt/runner/runner.py >/dev/null
fi

# Only what the job needs. Secrets go by name, so they are not on the command line.
settings=(
  --env "PDF_IMPORT_ID=${IMPORT_ID}"
  "${box[@]}"
  --env "PDF_IMPORT_API_URL=$(from_container "${PDF_IMPORT_API_URL}")"
  --env "FIRESTORE_EMULATOR_HOST=$(from_container "${FIRESTORE_EMULATOR_HOST}")"
  --env "STORAGE_EMULATOR_HOST=$(from_container "${STORAGE_EMULATOR_HOST}")"
  --env GOOGLE_CLOUD_PROJECT --env STORAGE_BUCKET --env APP_ENV
  --env LOG_JSON=0  # plain text in logs/pdf_import_job.log; the image's own setting is JSON
  --env PDF_IMPORT_JOB_TOKEN --env PDF_IMPORT_GEMINI_API_KEY
)
for name in PDF_IMPORT_AGENT_MODEL PDF_IMPORT_MAX_WALL_SECONDS PDF_IMPORT_RATE_VERSION; do
  if [[ -n "${!name:-}" ]]; then settings+=(--env "${name}"); fi
done
# A stand-in for Gemini, for tests.
if [[ -n "${PDF_IMPORT_TEST_GEMINI_URL:-}" ]]; then
  settings+=(--env "GOOGLE_GEMINI_BASE_URL=$(from_container "${PDF_IMPORT_TEST_GEMINI_URL}")")
fi

docker create --name "${NAME}-job" --network bridge --add-host host.docker.internal:host-gateway \
  "${LIMITS[@]}" --memory 2g --memory-swap 2g --cpus 1 "${settings[@]}" "${JOB_IMAGE}" >/dev/null
if [[ "${PDF_IMPORT_SANDBOX:-local}" != "google" ]]; then docker network connect "${NAME}" "${NAME}-job"; fi
status=0
docker start --attach "${NAME}-job" || status=$?
echo "===== ${NAME} end, exit code ${status} ====="
