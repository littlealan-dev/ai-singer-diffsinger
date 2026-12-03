#!/usr/bin/env bash
# Point git at scripts/git-hooks for this repo (all its worktrees share the setting).
# Dry run by default; pass --apply to change the git config.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
current="$(git -C "${ROOT_DIR}" config --get core.hooksPath || true)"
echo "core.hooksPath now: ${current:-<unset>} -> scripts/git-hooks"
if [[ "${1:-}" != "--apply" ]]; then
  echo "Dry run. Re-run with --apply to set it."
  exit 0
fi
git -C "${ROOT_DIR}" config core.hooksPath scripts/git-hooks
echo "Done. Tools the hook uses: ruff (pip install -r requirements-dev.txt), gitleaks (brew install gitleaks)."
