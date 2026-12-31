#!/usr/bin/env bash
set -euo pipefail

# Refuses (enforce mode) or warns when CI is not green for this commit.
source "$(dirname "${BASH_SOURCE[0]}")/lib/require_green_ci.sh"
require_green_ci

# Deploy the PDF repair job (Cloud Run Job pdf-import-repair, us-east4): one execution per Convert. Deploying it runs
# nothing and costs nothing. Before it:
#   scripts/build_pdf_import_job_prod.sh         its image
#   scripts/setup_pdf_import_sandbox.py          the sandbox's names, into env/prod.env
#   the Gemini key of the PDF import project in Secret Manager, as pdf-import-agent-gemini-key (Alan adds it himself)
#
# The job has its own account, which this script creates, with only what a repair needs:
#   - the database and the files of the app; that one Gemini key;
#   - in the PDF import's own Google project: create, use and delete sandboxes.
# The API's account may start the job. DRY_RUN=1 prints the commands without contacting Google Cloud.
source "$(dirname "${BASH_SOURCE[0]}")/lib/gcloud.sh"
JOB="pdf-import-repair"
IMAGE="${PDF_IMPORT_JOB_IMAGE:-gcr.io/${PROJECT}/sightsinger-pdf-import-job:latest}"
KEY_SECRET="pdf-import-agent-gemini-key"
JOB_SA="pdf-import-job@${PROJECT}.iam.gserviceaccount.com"

setup="Run scripts/setup_pdf_import_sandbox.py first: it prints the line."
bucket="$(required_value STORAGE_BUCKET)"
api_url="$(required_value PDF_IMPORT_API_URL)"
instance="$(required_value PDF_IMPORT_SANDBOX_INSTANCE "${setup}")"
template="$(required_value PDF_IMPORT_SANDBOX_TEMPLATE "${setup}")"
sandbox_project="$(cut -d/ -f2 <<<"${instance}")"

if [[ "${DRY_RUN}" == "0" ]] && ! exists secrets versions describe latest --secret="${KEY_SECRET}" --project="${PROJECT}"; then
  printf 'The secret %s has no value yet, or you are not signed in to gcloud.\n' "${KEY_SECRET}" >&2
  exit 1
fi

service_account pdf-import-job "PDF repair job"
member="serviceAccount:${JOB_SA}"
run_gcloud projects add-iam-policy-binding "${PROJECT}" \
  --member="${member}" --role=roles/datastore.user --condition=None --format=none
run_gcloud storage buckets add-iam-policy-binding "gs://${bucket}" \
  --member="${member}" --role=roles/storage.objectAdmin
run_gcloud secrets add-iam-policy-binding "${KEY_SECRET}" --project="${PROJECT}" \
  --member="${member}" --role=roles/secretmanager.secretAccessor
# The second role lets its calls count as that project's, not this one's.
for role in roles/aiplatform.user roles/serviceusage.serviceUsageConsumer; do
  run_gcloud projects add-iam-policy-binding "${sandbox_project}" \
    --member="${member}" --role="${role}" --condition=None --format=none
done

settings="APP_ENV=prod,PROJECT_ID=${PROJECT},STORAGE_BUCKET=${bucket},PDF_IMPORT_API_URL=${api_url}"
settings+=",PDF_IMPORT_SANDBOX=google,PDF_IMPORT_SANDBOX_INSTANCE=${instance},PDF_IMPORT_SANDBOX_TEMPLATE=${template}"
for name in PDF_IMPORT_AGENT_MODEL PDF_IMPORT_MAX_WALL_SECONDS PDF_IMPORT_RATE_VERSION; do
  value="$(env_value "${name}")"
  if [[ -n "${value}" ]]; then settings+=",${name}=${value}"; fi
done

# No retries: a second run would start a new AI budget. 2 hours: a repair's 60 minutes, then telling the API.
run_gcloud run jobs deploy "${JOB}" \
  --project="${PROJECT}" \
  --region="${REGION}" \
  --image="${IMAGE}" \
  --service-account="${JOB_SA}" \
  --cpu=1 \
  --memory=2Gi \
  --tasks=1 \
  --max-retries=0 \
  --task-timeout=7200s \
  --set-env-vars="${settings}" \
  --set-secrets="PDF_IMPORT_GEMINI_API_KEY=${KEY_SECRET}:latest"

run_gcloud run jobs add-iam-policy-binding "${JOB}" \
  --project="${PROJECT}" --region="${REGION}" \
  --member="serviceAccount:${API_SA}" --role=roles/run.jobsExecutorWithOverrides

printf '\nThe job is ready: projects/%s/locations/%s/jobs/%s\n' "${PROJECT}" "${REGION}" "${JOB}"
printf 'It calls %s when a repair ends, so Convert works only once that API serves this version.\n' "${api_url}"
