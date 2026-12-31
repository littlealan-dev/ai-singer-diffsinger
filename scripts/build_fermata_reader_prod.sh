#!/usr/bin/env bash
set -euo pipefail

# Build the PDF reader's image (services/fermata-reader). It doesn't depend on any other image.
# DRY_RUN=1 prints the command without building.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
IMAGE="${FERMATA_READER_IMAGE:-gcr.io/${PROJECT}/fermata-reader:latest}"

run_gcloud builds submit "${ROOT_DIR}/services/fermata-reader" \
  --project="${PROJECT}" \
  --config="${ROOT_DIR}/cloudbuild.fermata-reader.yaml" \
  --substitutions="_IMAGE=${IMAGE}"
