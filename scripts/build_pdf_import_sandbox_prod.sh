#!/usr/bin/env bash
set -euo pipefail

# Build the image of the sandbox that the PDF repair agent works in (docker/pdf-import-sandbox). Agent Platform fetches
# it from an image folder in its own region, which this script creates the first time.
# Then run scripts/setup_pdf_import_sandbox.py with the image name printed at the end.
# DRY_RUN=1 prints the commands without contacting Google Cloud.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
SANDBOX_REGION="us-central1"
REPOSITORY="pdf-import"
# A name of its own per commit: a sandbox template keeps pointing at the image it was made from.
IMAGE="${SANDBOX_REGION}-docker.pkg.dev/${PROJECT}/${REPOSITORY}/sandbox:$(git -C "${ROOT_DIR}" rev-parse --short=12 HEAD)"

changed="$(git -C "${ROOT_DIR}" status --porcelain -- docker/pdf-import-sandbox src/backend/pdf_import/validate/engrave.py)"
if [[ -n "${changed}" ]]; then
  printf 'The image is named after the commit, and these files are not committed:\n%s\n' "${changed}" >&2
  if [[ "${DRY_RUN}" == "0" ]]; then exit 1; fi
fi

if ! exists artifacts repositories describe "${REPOSITORY}" --project="${PROJECT}" --location="${SANDBOX_REGION}"; then
  run_gcloud artifacts repositories create "${REPOSITORY}" \
    --project="${PROJECT}" --location="${SANDBOX_REGION}" --repository-format=docker \
    --description="The PDF import's sandbox"
fi

run_gcloud builds submit "${ROOT_DIR}" \
  --project="${PROJECT}" \
  --config="${ROOT_DIR}/cloudbuild.pdf-import-sandbox.yaml" \
  --ignore-file=.gcloudignore.pdf-import \
  --substitutions="_IMAGE=${IMAGE}"
printf '\nThe image: %s\n' "${IMAGE}"
