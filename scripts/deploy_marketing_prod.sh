#!/usr/bin/env bash
# Deploys the marketing site to production. App Hosting deploys every push to
# the marketing repo's main, so this script runs the static checks and the
# unit tests first, and pushes only if they all pass.
#
#   scripts/deploy_marketing_prod.sh            check, confirm, push
#   scripts/deploy_marketing_prod.sh --yes      check, push without asking
#   DRY_RUN=1 scripts/deploy_marketing_prod.sh  check only, never push
#
# What it pushes is exactly the commit it checked: local main as it was when the
# checks started. Uncommitted changes to tracked files abort the deploy, since
# the checks would see code that the push leaves out.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
: "${MARKETING_DIR:=${ROOT_DIR}/marketing}"
: "${DRY_RUN:=0}"
REMOTE=origin
BRANCH=main

ASSUME_YES=0
for arg in "$@"; do
  case "${arg}" in
    --yes|-y) ASSUME_YES=1 ;;
    *) echo "usage: $0 [--yes]   (DRY_RUN=1 to check without pushing)" >&2; exit 2 ;;
  esac
done

say() { echo "deploy-marketing: $1" >&2; }
abort() { say "ABORT: $1"; exit 1; }

if [[ "${DRY_RUN}" != "1" && "${ASSUME_YES}" != "1" && ! -t 0 ]]; then
  abort "no terminal to confirm on; pass --yes to push without asking"
fi

cd "${MARKETING_DIR}"
[[ -x scripts/static_checks.sh ]] || abort "no scripts/static_checks.sh in ${MARKETING_DIR}"

current="$(git branch --show-current)"
[[ "${current}" == "${BRANCH}" ]] || abort "on branch '${current}', not ${BRANCH}"

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  git status --short --untracked-files=no >&2
  abort "uncommitted changes to tracked files; commit or discard them first"
fi

# The pre-push hook skips a check whose tool is missing; a deploy must not.
[[ -x node_modules/.bin/tsc ]] || abort "node_modules is missing; run npm ci"
for tool in gitleaks osv-scanner; do
  command -v "${tool}" >/dev/null 2>&1 || abort "${tool} is not installed (brew install ${tool})"
done
command -v semgrep >/dev/null 2>&1 || say "note: semgrep is not installed, so the Semgrep check is skipped (CI still runs it)"

say "fetching ${REMOTE}/${BRANCH}"
git fetch --quiet "${REMOTE}" "${BRANCH}"
remote_sha="$(git rev-parse "${REMOTE}/${BRANCH}")"
local_sha="$(git rev-parse HEAD)"

if [[ "${local_sha}" == "${remote_sha}" ]]; then
  say "nothing to deploy: local ${BRANCH} is the same as ${REMOTE}/${BRANCH}"
  exit 0
fi
git merge-base --is-ancestor "${remote_sha}" "${local_sha}" \
  || abort "${REMOTE}/${BRANCH} has commits that local ${BRANCH} does not; pull or rebase first"

count="$(git rev-list --count "${remote_sha}..${local_sha}")"
say "${count} commit(s) to deploy:"
git log --oneline "${remote_sha}..${local_sha}" >&2

say "running the static checks (tsc, ESLint, Semgrep, secrets, dependencies) against ${REMOTE}/${BRANCH}"
if ! scripts/static_checks.sh local --base "${REMOTE}/${BRANCH}"; then
  abort "static checks failed; nothing was pushed"
fi

say "running the unit tests (npm test)"
if ! npm test; then
  abort "unit tests failed; nothing was pushed"
fi

[[ "$(git rev-parse HEAD)" == "${local_sha}" ]] || abort "HEAD moved while the checks and tests ran; run the deploy again"

if [[ "${DRY_RUN}" == "1" ]]; then
  say "DRY_RUN=1: checks and tests passed; would push ${local_sha:0:7} to ${REMOTE}/${BRANCH}"
  exit 0
fi

if [[ "${ASSUME_YES}" != "1" ]]; then
  read -r -p "Push ${count} commit(s) to ${REMOTE}/${BRANCH} and deploy to production? [y/N] " reply
  [[ "${reply}" =~ ^[Yy]$ ]] || abort "not confirmed; nothing was pushed"
fi

# The checks above already cover the pre-push hook's, so skip it. Push the
# checked commit, not whatever HEAD is now; a moved remote rejects the push.
say "pushing ${local_sha:0:7} to ${REMOTE}/${BRANCH}"
git push --no-verify "${REMOTE}" "${local_sha}:refs/heads/${BRANCH}"
say "pushed. App Hosting is now building the rollout:"
say "  https://console.firebase.google.com/project/sightsinger-app/apphosting"
