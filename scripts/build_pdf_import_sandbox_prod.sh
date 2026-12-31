#!/usr/bin/env bash
set -euo pipefail

# Build the image of the sandbox that the PDF repair agent works in (docker/pdf-import-sandbox), and put it in the PDF
# import's own Google project, where Agent Platform fetches it. Cloud Build runs in the app's project, as for every other
# image, so this script also creates the image folder there and lets Cloud Build write to it.
# Then run scripts/setup_pdf_import_sandbox.py with the image name printed at the end.
# DRY_RUN=1 prints the commands without contacting Google Cloud.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
SANDBOX_PROJECT="${PDF_IMPORT_SANDBOX_PROJECT:-gen-lang-client-0416786104}"
SANDBOX_REGION="us-central1"
REPOSITORY="pdf-import"
# A name of its own per commit: a sandbox template keeps pointing at the image it was made from.
IMAGE="${SANDBOX_REGION}-docker.pkg.dev/${SANDBOX_PROJECT}/${REPOSITORY}/sandbox:$(git -C "${ROOT_DIR}" rev-parse --short=12 HEAD)"

changed="$(git -C "${ROOT_DIR}" status --porcelain -- docker/pdf-import-sandbox src/backend/pdf_import/validate/engrave.py)"
if [[ -n "${changed}" ]]; then
  printf 'The image is named after the commit, and these files are not committed:\n%s\n' "${changed}" >&2
  if [[ "${DRY_RUN}" == "0" ]]; then exit 1; fi
fi

if ! exists artifacts repositories describe "${REPOSITORY}" --project="${SANDBOX_PROJECT}" --location="${SANDBOX_REGION}"; then
  run_gcloud artifacts repositories create "${REPOSITORY}" \
    --project="${SANDBOX_PROJECT}" --location="${SANDBOX_REGION}" --repository-format=docker \
    --description="The PDF import's sandbox"
fi
if [[ "${DRY_RUN}" == "1" ]]; then
  builder="<Cloud Build's account in ${PROJECT}>"
else
  builder="$(gcloud builds get-default-service-account --project="${PROJECT}" --format='value(serviceAccountEmail)')"
  builder="${builder##*/}"
fi
run_gcloud artifacts repositories add-iam-policy-binding "${REPOSITORY}" \
  --project="${SANDBOX_PROJECT}" --location="${SANDBOX_REGION}" \
  --member="serviceAccount:${builder}" --role=roles/artifactregistry.writer

run_gcloud builds submit "${ROOT_DIR}" \
  --project="${PROJECT}" \
  --config="${ROOT_DIR}/cloudbuild.pdf-import-sandbox.yaml" \
  --ignore-file=.gcloudignore.pdf-import \
  --substitutions="_IMAGE=${IMAGE}"
printf '\nThe image: %s\n' "${IMAGE}"
