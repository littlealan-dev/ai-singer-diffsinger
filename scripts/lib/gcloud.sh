#!/usr/bin/env bash
# Shared by the PDF import's build and deploy scripts. Source it from a script in scripts/.
# DRY_RUN=1 prints every gcloud command and contacts nothing.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PROJECT="${GCP_PROJECT:-sightsinger-app}"
REGION="us-east4"
API_SA="sightsinger-cloud-run-sa@${PROJECT}.iam.gserviceaccount.com"
DRY_RUN="${DRY_RUN:-0}"
if [[ "${DRY_RUN}" != "0" && "${DRY_RUN}" != "1" ]]; then
  printf 'DRY_RUN must be 0 or 1.\n' >&2
  exit 1
fi

run_gcloud() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf 'gcloud'
    printf ' %q' "$@"
    printf '\n'
  else
    gcloud "$@"
  fi
}

# True when it exists. A dry run says no, so that it prints every step of a first set-up.
exists() {
  [[ "${DRY_RUN}" == "0" ]] && gcloud "$@" >/dev/null 2>&1
}

# A setting from env/prod.env, the one place for what the API and the repair job share.
env_value() {
  sed -n "s/^$1=//p" "${ENV_FILE:-${ROOT_DIR}/env/prod.env}" | tail -n 1
}

required_value() {
  local value
  value="$(env_value "$1")"
  if [[ -z "${value}" ]]; then
    printf '%s is not set in env/prod.env. %s\n' "$1" "${2:-}" >&2
    return 1
  fi
  printf '%s' "${value}"
}

service_account() {  # NAME DESCRIPTION
  if ! exists iam service-accounts describe "$1@${PROJECT}.iam.gserviceaccount.com" --project="${PROJECT}"; then
    run_gcloud iam service-accounts create "$1" --project="${PROJECT}" --display-name="$2"
  fi
}
