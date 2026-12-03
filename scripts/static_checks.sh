#!/usr/bin/env bash
# Static code analysis for the app repo: one script for the pre-push hook, CI,
# Codex and the weekly report. See docs/specs/static-code-analysis-plan.md.
#
#   scripts/static_checks.sh local [--base REV]   working tree vs REV (default: merge-base with origin/main)
#   scripts/static_checks.sh pre-push             called by scripts/git-hooks/pre-push (refs on stdin)
#   scripts/static_checks.sh ci python|ui|secrets CI, HEAD vs $STATIC_BASE
#   scripts/static_checks.sh weekly               full-repo report; never fails
#
# Only NEW findings block (exit 1): ruff RUFF_BLOCK rules, ESLint errors, any tsc
# error, any gitleaks finding. RUFF_WARN rules and ESLint warnings are printed only.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"
REPORT="${ROOT_DIR}/scripts/static_checks/report.py"

# Blocking tier: definite bugs and high-severity security patterns.
RUFF_BLOCK="E9,F63,F7,F82,B006,B023,B025,S102,S202,S301,S307,S501,S506,S602,S605,S608,S701"
# Warning tier: the rest of pyflakes, bugbear, bandit and simplify.
RUFF_WARN="F,B,S,SIM"
RUFF_WARN_IGNORE="${RUFF_BLOCK},S311,S603,S607"

BLOCKED=0
NOTES=()

in_ci() { [[ "${GITHUB_ACTIONS:-}" == "true" ]]; }
note() { NOTES+=("$1"); echo "static-checks: $1" >&2; }
fail() { BLOCKED=1; note "BLOCK: $1"; }

# A missing tool fails in CI, where the workflow installs it, but only warns locally.
missing_tool() {
  if in_ci; then
    fail "$1 is not installed"
  else
    note "skipped $1 (not installed: $2)"
  fi
}

find_ruff() {
  if [[ -n "${RUFF:-}" ]]; then echo "${RUFF}"; return; fi
  if command -v ruff >/dev/null 2>&1; then command -v ruff; return; fi
  local candidate
  for candidate in .venv310/bin/ruff venv/bin/ruff .venv/bin/ruff; do
    if [[ -x "${candidate}" ]]; then echo "${ROOT_DIR}/${candidate}"; return; fi
  done
}

find_gitleaks() {
  if [[ -n "${GITLEAKS:-}" ]]; then echo "${GITLEAKS}"; return; fi
  command -v gitleaks 2>/dev/null || true
}

python_bin() {
  if [[ -x .venv310/bin/python ]]; then echo "${ROOT_DIR}/.venv310/bin/python"; else command -v python3; fi
}

default_base() {
  git merge-base HEAD origin/main 2>/dev/null || git rev-parse HEAD~1
}

changed_files() {  # changed_files BASE HEAD PATHSPEC...  (HEAD may be WORKTREE)
  local base="$1" head="$2"; shift 2
  if [[ "${head}" == "WORKTREE" ]]; then
    git diff --name-only --diff-filter=AMR "${base}" -- "$@"
  else
    git diff --name-only --diff-filter=AMR "${base}" "${head}" -- "$@"
  fi
}

check_python() {  # check_python BASE HEAD
  local ruff
  ruff="$(find_ruff)"
  if [[ -z "${ruff}" ]]; then
    missing_tool ruff "pip install -r requirements-dev.txt"
    return
  fi
  local py
  py="$(python_bin)"
  if ! "${py}" "${REPORT}" ruff-new --ruff "${ruff}" --base "$1" --head "$2" \
      --select "${RUFF_BLOCK}" --level error; then
    fail "new ruff findings in blocking rules"
  fi
  "${py}" "${REPORT}" ruff-new --ruff "${ruff}" --base "$1" --head "$2" \
    --select "${RUFF_WARN}" --ignore "${RUFF_WARN_IGNORE}" --level warning || true
}

check_ui() {  # check_ui BASE HEAD — runs on the checked-out files
  if ! command -v node >/dev/null 2>&1; then
    missing_tool node "install Node.js"
    return
  fi
  if [[ ! -x ui/node_modules/.bin/tsc ]]; then
    missing_tool "ui/node_modules" "npm ci --prefix ui"
    return
  fi
  if ! (cd ui && ./node_modules/.bin/tsc --noEmit -p .); then
    fail "TypeScript errors in ui/"
  fi
  local files=() file
  while IFS= read -r file; do
    files+=("${file#ui/}")
  done < <(changed_files "$1" "$2" 'ui/src/*.ts' 'ui/src/*.tsx')
  if [[ ${#files[@]} -eq 0 ]]; then
    return
  fi
  local py
  py="$(python_bin)"
  if ! (cd ui && ./node_modules/.bin/eslint --format json "${files[@]}" || true) \
      | "${py}" "${REPORT}" eslint --root ui --prefix ui; then
    fail "new ESLint errors in ui/"
  fi
}

check_secrets() {  # check_secrets BASE HEAD — scans the commits in BASE..HEAD
  local gitleaks
  gitleaks="$(find_gitleaks)"
  if [[ -z "${gitleaks}" ]]; then
    missing_tool gitleaks "brew install gitleaks"
    return
  fi
  local head="$2"
  [[ "${head}" == "WORKTREE" ]] && head="HEAD"
  if [[ -z "$(git rev-list "$1..${head}" 2>/dev/null | head -1)" ]]; then
    return
  fi
  if ! "${gitleaks}" git --no-banner --redact --log-level warn --log-opts="$1..${head}" .; then
    fail "possible secret in commits $1..${head} (rotate it first if real)"
  fi
}

run_all() {  # run_all BASE HEAD
  echo "static-checks: base $(git rev-parse --short "$1"), head $2" >&2
  check_python "$1" "$2"
  if [[ -n "$(changed_files "$1" "$2" ui/)" ]] || ! in_ci; then
    check_ui "$1" "$2"
  fi
  check_secrets "$1" "$2"
}

finish() {
  if [[ ${BLOCKED} -ne 0 ]]; then
    echo "static-checks: FAILED. Fix the blocking findings above." >&2
    exit 1
  fi
  echo "static-checks: passed" >&2
}

mode="${1:-local}"
shift || true
case "${mode}" in
  local)
    base=""
    if [[ "${1:-}" == "--base" ]]; then base="$(git merge-base HEAD "$2")"; fi
    run_all "${base:-$(default_base)}" WORKTREE
    finish
    ;;
  pre-push)
    zero="0000000000000000000000000000000000000000"
    refs=()
    while IFS= read -r line; do refs+=("${line}"); done
    for line in ${refs[@]+"${refs[@]}"}; do
      read -r local_ref local_sha remote_ref remote_sha <<<"${line}"
      [[ "${local_sha}" == "${zero}" ]] && continue   # branch deletion
      if [[ "${remote_sha}" == "${zero}" ]] || ! git cat-file -e "${remote_sha}^{commit}" 2>/dev/null; then
        base="$(git merge-base "${local_sha}" origin/main 2>/dev/null || git rev-parse "${local_sha}~1")"
      else
        base="${remote_sha}"
      fi
      echo "static-checks: checking ${local_ref} -> ${remote_ref}" >&2
      if [[ "${local_sha}" == "$(git rev-parse HEAD)" ]]; then
        run_all "${base}" "${local_sha}" </dev/null
      else
        # Not the checked-out branch: only commit-based checks are meaningful.
        check_python "${base}" "${local_sha}" </dev/null
        check_secrets "${base}" "${local_sha}" </dev/null
      fi
    done
    finish
    ;;
  ci)
    base="${STATIC_BASE:-}"
    if [[ -z "${base}" ]] || ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
      base="$(git rev-parse HEAD~1)"
    fi
    case "${1:-}" in
      python) check_python "${base}" HEAD ;;
      ui) check_ui "${base}" HEAD ;;
      secrets) check_secrets "${base}" HEAD ;;
      *) echo "usage: $0 ci python|ui|secrets" >&2; exit 2 ;;
    esac
    finish
    ;;
  weekly)
    # Full-repo report, Markdown on stdout. Exit 1 (a red run, so GitHub emails)
    # only for secrets or vulnerable dependencies; lint counts are information.
    red=0
    ruff="$(find_ruff)"
    echo "## Ruff (whole repo)"
    echo '```'
    "${ruff}" check --no-cache --select "${RUFF_BLOCK}" --statistics --exit-zero . || true
    echo "--- warning tier"
    "${ruff}" check --no-cache --select "${RUFF_WARN}" --ignore "${RUFF_WARN_IGNORE}" --statistics --exit-zero . || true
    echo '```'
    echo "## ESLint (ui/src)"
    echo '```'
    (cd ui && ./node_modules/.bin/eslint src) || true
    echo '```'
    echo "## gitleaks (full history)"
    echo '```'
    "$(find_gitleaks)" git --no-banner --no-color --redact --log-level warn . 2>&1 || red=1
    echo '```'
    echo "## pip-audit (requirements files)"
    echo '```'
    pip-audit -r requirements.txt -r requirements-billing.txt -r requirements-share.txt \
      --progress-spinner off 2>&1 || red=1
    echo '```'
    echo "## npm audit (ui, production deps, high and above)"
    echo '```'
    npm audit --prefix ui --omit=dev --audit-level=high 2>&1 || red=1
    echo '```'
    exit "${red}"
    ;;
  *)
    echo "usage: $0 local [--base REV] | pre-push | ci python|ui|secrets | weekly" >&2
    exit 2
    ;;
esac
