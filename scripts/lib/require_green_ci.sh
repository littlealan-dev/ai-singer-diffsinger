#!/usr/bin/env bash
# Deploy gate (T4 in docs/specs/static-code-analysis-plan.md), sourced by the
# scripts/deploy_*_prod.sh scripts:
#
#   source "$(dirname "${BASH_SOURCE[0]}")/lib/require_green_ci.sh"
#   require_green_ci
#
# Checks that the "Static checks" workflow passed for the exact commit being
# deployed and that no tracked file has uncommitted changes.
#   mode report  (default): print the problems, deploy anyway.
#   mode enforce          : refuse, unless ALLOW_RED_CI=1 or DRY_RUN=1.
# The mode is STATIC_CI_GATE if set, else the repo variable STATIC_CHECKS_MODE,
# the same switch the CI jobs use.

require_green_ci() {
  local repo="littlealan-dev/ai-singer-diffsinger"
  local root mode sha short status problems=""
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  mode="${STATIC_CI_GATE:-}"
  if [[ -z "${mode}" ]]; then
    mode="$(gh variable get STATIC_CHECKS_MODE -R "${repo}" 2>/dev/null || true)"
  fi
  [[ "${mode}" == "enforce" ]] || mode="report"

  sha="$(git -C "${root}" rev-parse HEAD)"
  short="${sha:0:8}"
  if [[ -n "$(git -C "${root}" status --porcelain --untracked-files=no 2>/dev/null || true)" ]]; then
    problems="${problems}  - tracked files have uncommitted changes (CI did not check them)\n"
  fi
  status="$(gh run list -R "${repo}" --commit "${sha}" --workflow static-checks.yml --limit 1 \
    --json status,conclusion \
    --jq 'if length == 0 then "" else .[0] | "\(.status)/\(.conclusion)" end' 2>/dev/null || true)"
  case "${status}" in
    completed/success) ;;
    "") problems="${problems}  - no Static checks run for ${short} (not pushed yet, or gh not signed in)\n" ;;
    *) problems="${problems}  - Static checks for ${short}: ${status}\n" ;;
  esac

  if [[ -z "${problems}" ]]; then
    echo "CI gate: Static checks passed for ${short}." >&2
    return 0
  fi
  printf 'CI gate (%s mode) for %s:\n%b' "${mode}" "${short}" "${problems}" >&2
  if [[ "${mode}" != "enforce" ]]; then
    echo "CI gate: report mode, continuing." >&2
    return 0
  fi
  if [[ "${ALLOW_RED_CI:-0}" == "1" ]]; then
    echo "CI gate: ALLOW_RED_CI=1, DEPLOYING ANYWAY." >&2
    return 0
  fi
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    echo "CI gate: would refuse this deploy (DRY_RUN=1, continuing)." >&2
    return 0
  fi
  echo "CI gate: refusing to deploy. Fix CI, or override with ALLOW_RED_CI=1." >&2
  return 1
}
