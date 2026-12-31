#!/usr/bin/env bash
set -euo pipefail

# Refuses (enforce mode) or warns when CI is not green for this commit.
source "$(dirname "${BASH_SOURCE[0]}")/lib/require_green_ci.sh"
require_green_ci

# Deploy the PDF reader (Cloud Run service fermata-reader, us-east4). Build the image first with
# scripts/build_fermata_reader_prod.sh.
#
# It is private: only the API's account may call it. Its own account may do nothing.
# DEPLOY_TRAFFIC=none (default): the new revision gets no traffic, only a "next" tag with its own URL. The very first
#   deploy takes the traffic at once: Cloud Run asks for that, and nothing calls the reader yet.
# DEPLOY_TRAFFIC=all: all traffic at once.
# DRY_RUN=1 prints the commands without contacting Google Cloud.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
SERVICE="fermata-reader"
IMAGE="${FERMATA_READER_IMAGE:-gcr.io/${PROJECT}/fermata-reader:latest}"
MIN_INSTANCES="${FERMATA_READER_MIN_INSTANCES:-0}"
DEPLOY_TRAFFIC="${DEPLOY_TRAFFIC:-none}"
if [[ "${DEPLOY_TRAFFIC}" != "none" && "${DEPLOY_TRAFFIC}" != "all" ]]; then
  printf 'DEPLOY_TRAFFIC must be none or all.\n' >&2
  exit 1
fi

service_account "${SERVICE}" "PDF reader: no permissions"

deploy_args=(
  run deploy "${SERVICE}"
  --project="${PROJECT}"
  --region="${REGION}"
  --image="${IMAGE}"
  --service-account="${SERVICE}@${PROJECT}.iam.gserviceaccount.com"
  --no-allow-unauthenticated
  --cpu=1
  --memory=2Gi
  # It reads one PDF at a time and answers "busy" to a second.
  --concurrency=1
  --min-instances="${MIN_INSTANCES}"
  --max-instances=10
  --timeout=30s
  --startup-probe='httpGet.path=/healthz,initialDelaySeconds=0,periodSeconds=1,timeoutSeconds=1,failureThreshold=30'
)
held=0
if [[ "${DEPLOY_TRAFFIC}" == "none" ]] \
  && exists run services describe "${SERVICE}" --project="${PROJECT}" --region="${REGION}"; then
  held=1
  deploy_args+=(--no-traffic --tag=next)
fi
run_gcloud "${deploy_args[@]}"
if [[ "${DEPLOY_TRAFFIC}" == "all" ]]; then
  run_gcloud run services update-traffic "${SERVICE}" --project="${PROJECT}" --region="${REGION}" --to-latest
fi
run_gcloud run services add-iam-policy-binding "${SERVICE}" \
  --project="${PROJECT}" --region="${REGION}" \
  --member="serviceAccount:${API_SA}" --role=roles/run.invoker

number="${GCP_PROJECT_NUMBER:-373752827978}"
url="https://${SERVICE}-${number}.${REGION}.run.app"
tagged="${url}"
if [[ "${held}" == "1" ]]; then tagged="https://next---${SERVICE}-${number}.${REGION}.run.app"; fi
# Not /healthz: Google keeps that path for itself outside the service.
printf '\nCheck it with a real PDF (200, and a JSON reading):\n'
printf '  curl -s -o /dev/null -w "%%{http_code}\\n" -H "Authorization: Bearer $(gcloud auth print-identity-token)" -H "Content-Type: application/pdf" --data-binary @services/fermata-reader/testdata/endings.pdf %s/read\n' "${tagged}"
if [[ "${held}" == "1" ]]; then
  printf 'Then send all traffic to it:\n'
  printf '  gcloud run services update-traffic %s --project=%s --region=%s --to-latest\n' "${SERVICE}" "${PROJECT}" "${REGION}"
fi
printf 'env/prod.env needs FERMATA_READER_URL=%s\n' "${url}"
