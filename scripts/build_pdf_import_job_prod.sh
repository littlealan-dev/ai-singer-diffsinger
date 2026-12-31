#!/usr/bin/env bash
set -euo pipefail

# Build the PDF repair job's image (Dockerfile.pdf-import-job). It doesn't depend on any other image. The job and the
# API share a record, so build both from the same commit. DRY_RUN=1 prints the command without building.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
IMAGE="${PDF_IMPORT_JOB_IMAGE:-gcr.io/${PROJECT}/sightsinger-pdf-import-job:latest}"

run_gcloud builds submit "${ROOT_DIR}" \
  --project="${PROJECT}" \
  --config="${ROOT_DIR}/cloudbuild.pdf-import-job.yaml" \
  --ignore-file=.gcloudignore.pdf-import \
  --substitutions="_IMAGE=${IMAGE}"
