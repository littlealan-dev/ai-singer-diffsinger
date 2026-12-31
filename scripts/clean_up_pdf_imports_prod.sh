#!/usr/bin/env bash
set -euo pipefail

# The PDF import's clean-up, by hand, until it has a schedule. The API then
#   - ends repairs whose job has gone silent for 10 minutes, and gives their credits back;
#   - finishes repairs whose job saved its result but could not reach the API;
#   - deletes the files of imports that ended 30 days ago.
# It prints how many of each. Running it when there is nothing to do does no harm.
#
# The API takes this call only from the repair job's account, so you sign in as that account for one call. That needs,
# once: gcloud iam service-accounts add-iam-policy-binding pdf-import-job@sightsinger-app.iam.gserviceaccount.com \
#         --project=sightsinger-app --member=user:YOUR_ADDRESS --role=roles/iam.serviceAccountTokenCreator
# DRY_RUN=1 prints the commands without contacting Google Cloud.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
api_url="$(required_value PDF_IMPORT_API_URL)"
token_args=(
  auth print-identity-token --include-email --audiences="${api_url}"
  --impersonate-service-account="pdf-import-job@${PROJECT}.iam.gserviceaccount.com"
)
if [[ "${DRY_RUN}" == "1" ]]; then
  run_gcloud "${token_args[@]}"
  printf 'curl -X POST %s/internal/pdf-imports/sweep\n' "${api_url}"
  exit 0
fi
token="$(gcloud "${token_args[@]}")"
# From stdin, so the token is not on the command line.
printf 'header = "Authorization: Bearer %s"\n' "${token}" \
  | curl --fail-with-body --silent --show-error --max-time 300 --config - -X POST "${api_url}/internal/pdf-imports/sweep"
printf '\n'
