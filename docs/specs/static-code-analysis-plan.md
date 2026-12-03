# Static code analysis in CI — plan

Status: **implemented on branch `claude/static-analysis` in both repos, not merged or pushed** (2026-12-03). Report-only until `STATIC_CHECKS_MODE=enforce`; one-time setup in §4.7.
Date: 2026-12-03

Scope: the app repo `littlealan-dev/ai-singer-diffsinger` (Python `src/`, React/TS `ui/`, tests in `tests/` and `ui/e2e/`) and the marketing repo `littlealan-dev/sightsinger.app-marketing` (Next.js; checked out at `ai-singer-diffsinger/marketing/`, which is git-ignored by the app repo). Constraint: free tools or free tiers only.

---

## 1. What exists today

| Item | App repo | Marketing repo |
|---|---|---|
| GitHub visibility | **Public** | **Private** |
| Owner | personal account `littlealan-dev` (not an org) | same |
| GitHub Actions workflows on `main` | none (no `.github/` dir) | none. `solutions-checks.yml` exists only on `codex/custom-services-phase-1` (npm ci, `npm test`, `npm run build:prod`; runs took 1m24s–2m40s) |
| Other CI | Cloud Build configs (`cloudbuild.*.yaml`) build images only; `scripts/deploy_*_prod.sh` and `build_*_prod.sh` run no tests or linters | Firebase App Hosting builds and deploys from GitHub; no checks gate it |
| Python lint / format / types | none (no `pyproject.toml`, ruff, flake8, mypy or pyright config) | n/a |
| TS type check | `ui/tsconfig.json` is `strict`, but `npm run build` is `vite build`, which does **not** type-check. `tsc --noEmit` today: **0 errors** in 4 s | `next build` type-checks. `tsc --noEmit` today: **0 errors** in 1 s |
| ESLint / Prettier | none (no ESLint in `ui/package.json`) | `eslint` 9 and `eslint-config-next` installed, `"lint": "next lint"`, but **no ESLint config file** |
| Pre-commit hooks | none | none |
| GitHub secret scanning / push protection | **disabled** (free for public repos) | n/a (paid for private repos) |
| Dependabot alerts | **disabled** (API returns 404) | **disabled** |
| Dependabot security updates | disabled | disabled |
| Dependency pinning | `requirements.txt`: 31 lines, **0 `==` pins** (all `>=` ranges) | `package-lock.json` |
| Code size | Python: `src/` + `main.py` 130 files / 68.6k lines; `tests/` 141 files / 64.9k lines; 21 scripts. TS `ui/src` 54 files / 19.7k lines | TS/JS: 77 files, 9.3k TS lines |
| Activity (last 30 days) | 409 commits on all branches, 40 PRs | 20 commits, 13 on `main`, 1 PR |
| Runtime | prod images use `python:3.11-slim`; the local test venv is `.venv310` (3.10) | Node 22 in the existing workflow |

## 2. Free-tier facts that drive the design (checked 2026-12-03)

| Fact | Effect on this plan | Source |
|---|---|---|
| Standard GitHub-hosted runners are **free in public repos**, and that usage doesn't count against the allowance | App repo CI minutes cost nothing | GitHub billing docs |
| GitHub Free, private repos: **$12/month** of included compute (≈ 2,000 Linux 2-core minutes at $0.006/min), 500 MB artifact storage, 10 GB cache per repo | Only the marketing repo spends allowance | GitHub billing docs |
| With **no payment method on file**, usage is **blocked** once the allowance is used up, not billed | Hard cost cap: keep no card on the account (or a $0 budget) | GitHub billing docs |
| Code scanning (CodeQL), secret scanning and dependency review are free on **public** repos. On private repos they need GitHub Code Security ($30) or Secret Protection ($19) per active committer per month on Team/Enterprise | CodeQL and GitHub secret scanning for the app repo only. Marketing uses CLI tools instead | third-party pricing summaries (consistent); GitHub's pricing page not fetched |
| Dependabot alerts and security updates are free on all repos | Turn on for both repos | as above |
| GitHub Free: protected branches and rulesets work on **public** repos only. Private repos need Pro ($4/month) | Required checks could block merges in the app repo, but they also reject direct pushes to the protected branch, so this setup uses none (S7). In marketing a failing check shows red only | GitHub plans docs (from memory; recheck before relying on it) |
| SonarQube Cloud Free: unlimited public projects. Private: **50k LOC per org**, **max 5 members**, main-branch analysis only, PRs analysed only when they target `main`, no custom quality gates or profiles | Fits both repos (marketing has 9.3k LOC), but adds little beyond the tools below. Optional | sonarsource.com pricing and docs |
| Semgrep **Community Edition** CLI is free (LGPL), single-file analysis, no contributor cap. The Semgrep AppSec Platform free tier is capped at 10 contributors / 10 private repos | Use the CE CLI for marketing. The platform is optional | third-party summaries of semgrep.dev pricing |
| Ruff, ESLint, `tsc`, gitleaks (CLI), OSV-Scanner, pip-audit, Bandit, basedpyright, mypy: all open source | No licence cost. Use the gitleaks **CLI**, not `gitleaks-action` (that action needs a licence key for org accounts; personal accounts are free today, but the CLI removes the question) | project licences |

## 3. Tool comparison (free options)

### 3.1 Python (app repo)

| Category | Options | Pick | Why |
|---|---|---|---|
| Lint | ruff, flake8 + plugins, pylint | **ruff** | One fast binary (<10 s for this repo). Its `S` rules port Bandit, so Bandit isn't needed separately |
| Format | ruff format, black | **none for now** | Formatting 133k lines would create a huge diff that conflicts with every open Codex branch. Leave for later |
| Types | mypy, pyright, basedpyright | **basedpyright (phase 3)** | Has a native baseline file (`--writebaseline`), so only new type errors fail. The code isn't typed yet, so expect a large baseline |
| SAST (security) | CodeQL, Semgrep CE, Bandit | **CodeQL** | Free because the repo is public; cross-file taint tracking, results in the GitHub Security tab, and PR annotations show only new alerts |
| Dependencies | Dependabot, dependency-review-action, pip-audit, OSV-Scanner | **Dependabot alerts + dependency-review (PR) + pip-audit (weekly)** | OSV-Scanner needs pinned versions, and `requirements.txt` has only `>=` ranges. pip-audit resolves the ranges the way the Docker build does |

### 3.2 TypeScript / React (app `ui/` and marketing)

| Category | Options | Pick | Why |
|---|---|---|---|
| Types | `tsc --noEmit` | **tsc** | Already installed; 0 errors today, so it can block PRs from day one |
| Lint | ESLint 9 (+ typescript-eslint, react-hooks), Biome, oxlint | **ESLint 9 flat config** | Standard choice, has Next and React plugins, and its **bulk suppressions** (`--suppress-all` → `eslint-suppressions.json`) baseline existing findings |
| SAST | CodeQL (app, public), Semgrep CE (both) | **CodeQL for app `ui/`, Semgrep CE for marketing** | CodeQL isn't free on the private marketing repo |
| Dependencies | Dependabot, `npm audit`, OSV-Scanner | **Dependabot + dependency-review (app) / OSV-Scanner (marketing)** | dependency-review is free only on public repos, and OSV-Scanner reads `package-lock.json` well |

### 3.3 Cross-cutting

| Category | Options | Pick | Why |
|---|---|---|---|
| Secrets | GitHub secret scanning + push protection, gitleaks, trufflehog | **GitHub secret scanning + push protection (app, free) + gitleaks CLI (both)** | GitHub catches provider-format keys and blocks them on push. gitleaks also catches generic tokens (see finding F2) and works on the private repo |
| Dashboard | SonarQube Cloud Free, GitHub Security tab | **GitHub Security tab** (SARIF upload). SonarQube Cloud optional (decision D5) | SARIF upload to code scanning is free on the public repo. On the private repo, results stay in the job log |

## 4. What is built (branch `claude/static-analysis`, both repos)

### 4.1 Triggers

How code reaches `main` (last 30 days): app, 107 first-parent commits of which only 3 came from GitHub PRs (the rest are direct commits and local merges); marketing, 13 direct pushes, 0 merges. So the PR check is not the main gate: the last gate before prod is the **deploy guard** (app) or the **pre-push hook** (marketing, because App Hosting deploys every push to `main`).

| # | Trigger | Where | What runs | Gate? |
|---|---|---|---|---|
| T1 | `git push` (opt-in hook, `scripts/git-hooks/pre-push`) | your machine, ~10–30 s | ruff ratchet, `tsc`, ESLint on changed files, gitleaks on the pushed commits; marketing adds the OSV check when the lockfile changed | **refuses the push** on new blocking findings; bypass `git push --no-verify` or `SKIP_STATIC_CHECKS=1` |
| T2 | PR opened or updated, **any base branch** (Codex PRs into feature branches too) | GitHub Actions | app: `Static checks` (4 jobs) + `CodeQL`; marketing: `Static checks` (1 job) | red check; nothing blocks merges (no ruleset, see S7). On Codex PRs, the updated Codex prompt picks up a failed `Static checks` run and fixes it |
| T3 | push to `main` | GitHub Actions | same as T2 | can't block (already on `main`); red + email |
| T4 | `scripts/deploy_*_prod.sh` (app) | your machine, before `gcloud` | `scripts/lib/require_green_ci.sh`: is `Static checks` green for this exact commit, and are tracked files clean? | **refuses the deploy** in enforce mode; override `ALLOW_RED_CI=1`; `DRY_RUN=1` only reports |
| T5 | Mondays ~04:45 UTC | GitHub Actions | `Weekly audit` + CodeQL scheduled run: whole repo, full history | red run (email) for secrets or vulnerable dependencies; lint counts are information |
| T6 | Dependabot alert (after you enable it) | GitHub | security-update PR, which then goes through T2 | — |

One switch for the phases: repo variable `STATIC_CHECKS_MODE` (`report` when unset, `enforce`). It sets `continue-on-error` on the report-only CI steps and the deploy guard's mode. Set it separately in each repo.

### 4.2 Severity tiers

Only **new** findings count: compared with the PR's base commit (CI), the remote branch tip (hook) or the merge-base with `origin/main` (`local` mode). Old findings show up in the weekly report until fixed or accepted.

| Tier | Effect | App | Marketing |
|---|---|---|---|
| **Block** | ❌ check / refused push / refused deploy | `tsc` errors; ESLint `error` rules (`react-hooks/rules-of-hooks`, `@eslint/js` + `typescript-eslint` recommended); ruff `RUFF_BLOCK` = `E9,F63,F7,F82` (syntax, undefined names), `B006,B023,B025` (mutable defaults, loop-variable closures, duplicate except), `S102,S202,S301,S307,S501,S506,S602,S605,S608,S701` (exec, unsafe tar, pickle, eval, TLS off, unsafe YAML, shell injection, SQL strings, Jinja autoescape off); any gitleaks finding; new dependency vuln ≥ high (dependency-review); CodeQL ≥ high (repo setting) | `tsc` errors; ESLint errors (`next/core-web-vitals`, `next/typescript`); Semgrep `ERROR`; any gitleaks finding; new dependency vuln with CVSS ≥ 7.0 (OSV) |
| **Warn** | yellow annotation, check stays ✅ | ruff `RUFF_WARN` = rest of `F,B,S,SIM` (minus `S311,S603,S607`); ESLint `warn` rules (`exhaustive-deps`, `no-explicit-any`, `no-unused-vars`, …) | Semgrep `WARNING`/`INFO`; ESLint `warn` rules; new dependency vuln with CVSS < 7.0 |
| **Report** | weekly summary only | old findings; whole-repo ruff stats; `pip-audit`; `npm audit` | old findings; whole-repo Semgrep; OSV on the whole lockfile |

Rule lists live in one place each: `scripts/static_checks.sh` (ruff), `ui/eslint.config.js`, `marketing/eslint.config.mjs`. Tightening = moving a rule up a tier.

### 4.3 Files

| Repo | File | Purpose |
|---|---|---|
| app | `scripts/static_checks.sh` | one entry point: `local [--base REV]`, `pre-push`, `ci python\|ui\|secrets`, `weekly` |
| app | `scripts/static_checks/report.py` | ruff "new findings" ratchet (same rule + message + source line text as base = old), ESLint JSON → annotations |
| app | `scripts/git-hooks/pre-push`, `scripts/install_git_hooks.sh` | the T1 hook; the installer is a dry run unless `--apply` |
| app | `scripts/lib/require_green_ci.sh` + 3 lines in each of the 12 `scripts/deploy_*prod*.sh` | T4 deploy guard |
| app | `ruff.toml`, `requirements-dev.txt` | ruff excludes and test-file ignores; pinned `ruff==0.17.6`, `pip-audit==2.10.1` |
| app | `ui/eslint.config.js`, `ui/package.json` (+lock) | ESLint 9.39 + typescript-eslint 8.73 + react-hooks 7.1 |
| app | `.gitleaks.toml`, `.gitleaksignore` | default rules; reviewed false positives by fingerprint |
| app | `.github/workflows/static-checks.yml` | T2/T3: jobs `python`, `ui`, `secrets`, `dependencies` (PR only) |
| app | `.github/workflows/codeql.yml`, `.github/codeql/codeql-config.yml` | CodeQL for `python`, `javascript-typescript`, `actions`; PR, `main`, weekly |
| app | `.github/workflows/weekly-audit.yml` | T5 |
| marketing | `scripts/static_checks.sh`, `scripts/static_checks/report.py` | `local`, `pre-push`, `ci types\|security`, `weekly`; ESLint/Semgrep annotations, OSV "new vulns" diff |
| marketing | `scripts/git-hooks/pre-push`, `scripts/install_git_hooks.sh` | T1 (the only pre-deploy gate) |
| marketing | `eslint.config.mjs`, `eslint-suppressions.json`, `package.json` (+lock) | ESLint flat config via `FlatCompat`; the 6 existing errors suppressed |
| marketing | `next.config.js` | `eslint.ignoreDuringBuilds: true`: `next build` ignores the suppressions file, so linting there would break App Hosting builds |
| marketing | `.gitleaks.toml`, `.gitleaksignore`, `.github/workflows/static-checks.yml`, `.github/workflows/weekly-audit.yml` | as for the app, one job per workflow to save minutes |

Pinned versions (each ≥ 2 weeks old on 2026-12-03): ruff 0.17.6, semgrep 1.185.0, pip-audit 2.10.1, gitleaks 8.30.1 and osv-scanner 2.7.1 (downloads checked against the release SHA-256), `actions/checkout` v7.0.1, `setup-python` v7.1.0, `setup-node` v7.1.0, `dependency-review-action` v5.0.1, `codeql-action` v4.39.3, all pinned to commit SHAs. Workflows use `permissions: contents: read` (plus `security-events: write` for CodeQL), `persist-credentials: false`, no secrets and no `pull_request_target`, because fork PRs run on the public repo.

### 4.4 Baseline measured on 2026-12-03 (`main` 0bdfeb9 / marketing `main` 7468b3e)

| Check | App | Marketing |
|---|---|---|
| `tsc --noEmit` | 0 | 0 |
| ESLint errors / warnings | 0 / 47 | 6 (suppressed) / 11 |
| ruff block tier | 9 (incl. 2 × F821: finding F9, a real bug, and F10, safe today) | — |
| ruff warn tier | 333 | — |
| Semgrep (TS/React/Next packs) | — (CodeQL instead) | 0 ERROR / 1 WARNING |
| gitleaks, full history | 3: 2 accepted in `.gitleaksignore`, 1 real (F11, keys since disabled) | 1, accepted (localStorage key name) |
| pip-audit (3 requirements files, 112 resolved) | 0 | — |
| `npm audit --omit=dev` (ui) | 17: 2 critical, 5 high, 10 moderate (F12) | — |
| OSV on lockfile | 18 packages | 31 packages, incl. `next` 15.2.8 with 36 advisories (F12) |

### 4.5 Verified locally

| Test | Result |
|---|---|
| injected `eval(undefined_name)` + unused import into `src/backend/songs.py` | 2 blocking (S307, F821) + 1 warning (F401), exit 1 |
| shifted `src/backend/main.py` by one line (its 2 old F821 move) | 0 new, exit 0 |
| injected a conditional hook call in a `ui/src` component | 1 blocking ESLint error, exit 1 |
| marketing scratch clone: added `lodash@4.17.15` to the lockfile | 3 blocking (CVSS ≥ 7) + 2 warnings |
| marketing scratch clone: copied a `dangerouslySetInnerHTML` line | 1 new Semgrep warning; the original stays "old" |
| pre-push simulation, empty stdin, tools missing (PATH stripped), all under macOS `/bin/bash` 3.2 | pass / pass / tools skipped with install hints, no false block |
| deploy guard in report, enforce, enforce + `ALLOW_RED_CI=1` | continue / refuse (exit 1) / continue |
| `weekly` mode end to end | report written, exit 1 (gitleaks F11 + npm audit F12), as designed |
| marketing `npm run build:prod`, `ui` `vite build` | both pass; Next prints "Skipping linting" |
| workflow YAML | parses. **actionlint was not run** (its download was blocked here); the first real run on GitHub is the remaining check |

### 4.6 Follow-up when something fails

| Where | Who sees it | Follow-up |
|---|---|---|
| T1 hook | you, in the terminal | fix and push again; false positive → `--no-verify`, then add it to the right ignore file in the next commit |
| T2, Codex PR | PR checks; the review job | Codex fixes it on the PR branch (prompt updated); merge only when green |
| T3, `main` red | email + ❌ on the commit | fix-forward on `main`; the deploy guard holds app deploys until green. Marketing is already deploying: fix forward or roll back in App Hosting |
| T4 refused | you | wait for or fix CI, or `ALLOW_RED_CI=1` |
| T5 weekly red | email; run summary | per finding: **fix** (PR or Codex task), **accept** (`.gitleaksignore` / ESLint suppression / CodeQL dismiss, each with a reason) or **ticket** (Linear) |
| secret found | any | **rotate first**, then remove; public history keeps it |

How to accept a false positive, per tool: ruff `# noqa: CODE  reason`; ESLint `// eslint-disable-next-line rule -- reason`; Semgrep `// nosemgrep: rule-id`; gitleaks: the fingerprint in `.gitleaksignore` with a comment; CodeQL: dismiss in the Security tab with a reason; OSV: an `osv-scanner.toml` `[[IgnoredVulns]]` entry with `reason` and an expiry.

### 4.7 One-time setup for you (not done by me)

| # | Step | Where |
|---|---|---|
| S1 | Merge `claude/static-analysis` into `main` in both repos and push (the workflows only exist on GitHub after that) | git |
| S2 | App repo: enable Dependabot alerts, Dependabot security updates, secret scanning, push protection (F1) | Settings → Code security |
| S3 | App repo: code scanning check-run failure threshold: security "High or higher", standard "None" | Settings → Code security → Code scanning |
| S4 | Marketing repo: enable Dependabot alerts and security updates | Settings → Code security |
| S5 | Optional hook, per machine: `scripts/install_git_hooks.sh --apply` in each repo; `.venv310/bin/pip install -r requirements-dev.txt`; `brew install gitleaks osv-scanner` | terminal |
| S6 | After 1–2 weeks of report mode: set repo variable `STATIC_CHECKS_MODE=enforce` in each repo | Settings → Secrets and variables → Actions → Variables |
| S7 | **Skip: no ruleset on `main`.** Required status checks also reject direct pushes: GitHub accepts a push to `main` only if that exact commit already passed the checks elsewhere, and here the checks run after the push. A bypass for you would switch the rule off, and Codex never merges into `main`, so it would protect nothing. The pre-push hook (T1) and the deploy guard (T4, enforce mode) are the gates | — |
| S8 | Update the Codex task automation prompt (the full text is in the hand-over) | Codex app |

## 5. CI minutes budget

### App repo (public): $0

Standard runners are free in public repos and don't use the allowance. Wall-time estimate per PR push: python-lint ≈ 0.5 min, ui-types ≈ 1.5 min (mostly `npm ci`), ui-lint ≈ 1.5 min, secrets ≈ 0.5 min, dependency review ≈ 0.5 min, CodeQL ≈ 8–15 min for Python + 3–5 min for TS (estimated, not measured). These run in parallel, so feedback takes about 15 min, bounded by CodeQL. The fast checks report within ~2 min. GitHub Free allows 20 concurrent jobs.

Volume: ~40 PRs/month × ~4 pushes ≈ 160 runs, plus ~30 main pushes, plus 4 weekly runs. Cost: $0.

### Marketing repo (private): the only billed one

Allowance: $12/month ≈ 2,000 Linux 2-core minutes, shared by all private repos on the account. The existing `solutions` job is the baseline.

| Item | Billed min/run | Runs/month (est.) | Min/month |
|---|---|---|---|
| `solutions` (existing) | 3 | 25 (≈ 13 main pushes + ~12 PR pushes) | 75 |
| `static` (new, one job; `npm ci` + Semgrep install dominate) | 3 | 25 | 75 |
| `weekly-audit` | 4 | 4.3 | 17 |
| SonarQube Cloud scan (only if D5 = yes) | 2 | 25 | 50 |
| **Total** | | | **≈ 170–220 (≈ 9–11% of 2,000)** |

Headroom: about 9× today's activity. At 5× activity, usage is ~1,000 min (50%). If the account has no payment method, an overrun blocks runs instead of billing.

Other private repos on the account share the same $12. I only measured these two repos; check *Settings → Billing → Usage* for others.

## 6. Problems found (not fixed, per AGENTS.md, unless marked)

| # | Finding | Impact | Suggested fix |
|---|---|---|---|
| F1 | The app repo is **public**, and GitHub secret scanning, push protection and Dependabot alerts are all **disabled** | Free protections are off on code anyone can read | S2 |
| F2 | `env/dev.env` contained a literal dev `BACKEND_PLAYBACK_TOKEN_VALUE` | Checked 2026-12-03: differs from the prod secret, so prod was not exposed | **Done:** moved to the git-ignored `env/local.env` (commit 5265055 on `codex/custom-services-phase-1`) |
| F3 | `ui` build (`vite build`) never type-checks | A TS error would ship silently | **Covered:** `tsc` now runs in T1/T2/T3 |
| F4 | `requirements.txt` has no pins. Prod images resolve the newest versions at build time | Builds can't be reproduced, a bad upstream release can break prod without a code change, and audit results drift | A lock file (`uv pip compile` or pip-tools) used by the Dockerfiles. Separate decision |
| F5 | Marketing had ESLint installed but no config | `npm run lint` did nothing useful | **Covered:** ESLint flat config + suppressions |
| F6 | The app repo is public. Prod env files (`env/prod*.env`), Firestore rules and internal docs are readable by anyone | Mostly Secret Manager names, not values | Decide whether it should be public (D1) |
| F7 | Local tests run on Python 3.10 (`.venv310`). Prod runs 3.11 | Version-specific behaviour is untested | CI uses 3.11; a 3.11 local venv is a separate change |
| F8 | `GET /sessions/{id}/audio` streamed any storage path signed into a playback token | With the key, any object in the bucket was readable | **Done:** 403 unless the path is the session's own job file (commit 7d3eae8 on `codex/custom-services-phase-1`) |
| F9 | `src/backend/main.py:2898` uses `log`, which is not defined, in the `except` of the stopped-job credit release | When the release fails, the handler raises `NameError` and `mark_reservation_reconciliation_required` never runs: the reservation is left unreconciled | Use the module's logger; add a test that forces the release to fail |
| F10 | `src/backend/orchestrator.py:2684`: a lambda inside `except SynthesisActionRequired as exc` uses `exc` (ruff F821, because Python unbinds `exc` when the block ends) | **Safe today:** `_await_billing_finalization` calls the lambda at once in `asyncio.create_task(operation())`, still inside the block. It would break only if that helper started deferring the call | Optional: bind `payload = exc.payload` before the lambda, so the old finding goes away |
| F11 | An ElevenLabs API key (`sk_…`, 51 chars) is in commit `ddc1f96` (2026-03-13) on `feature/elevenlabs-hackathon`, which is pushed to the **public** repo | Anyone can use it until it is revoked | **Done 2026-12-03:** all ElevenLabs keys disabled; fingerprint added to `.gitleaksignore`. Optional: delete the remote branch (copies may already exist) |
| F12 | Known-vulnerable dependencies: ui prod deps 2 critical + 5 high (`npm audit`; OSV adds `react-router` 7.11.0, `vite` 5.4.21, …); marketing `next` 15.2.8 with 36 advisories (CVSS up to 9.5), `undici`, `tar`, `node-forge` | Exposure depends on which code paths use them; `next` is the marketing site's server | Upgrade in separate PRs, starting with `next` (marketing) and the ui criticals; Dependabot security PRs (S2/S4) will propose most of them |
| F13 | `iconv-lite` and `safer-buffer` were stale entries in the marketing lockfile; `npm install` pruned them | None found: build passes | Included in the marketing commit; mentioned so the lock diff isn't a surprise |

## 7. Decisions

Taken with the recommended defaults when implementing (change any of them by asking):

| # | Decision | Taken |
|---|---|---|
| D2 | Phase 0 measurement | done locally (tools in a scratch folder, nothing installed on the system) |
| D3 | Marketing merge blocking | red check only, no GitHub Pro |
| D4 | CodeQL on every PR | yes, failing only per the S3 threshold |
| D5 | SonarQube Cloud | skipped |
| D8 | Dependabot | security updates only, no `dependabot.yml` version updates |
| D10 | Ruff formatter | not now |

Still open for you:

| # | Decision | Recommendation |
|---|---|---|
| D1 | Keep the app repo public? | your call; the setup assumes public (free CodeQL, secret scanning, minutes) |
| D6 | Python type checking (basedpyright with a baseline) | phase 3, after enforce mode settles |
| D7 | `pytest` / Node tests in CI | separate plan (needs the Firestore emulator and bundled assets) |
| D9 | Fix F9–F12 | F11 now (revoke), then F9 (small, real bug), then F12; F10 optional |
| D11 | Marketing: switch App Hosting to manual rollouts so CI can gate prod too | only if the pre-push hook proves not enough |

## 8. Out of scope / not now

- Container image scanning (Trivy on `gcr.io/sightsinger-app/*`).
- Python type checking (D6) and CI tests (D7).
- Pre-commit hooks (the pre-push hook covers the same ground at push time).

## Sources

- GitHub Actions billing: https://docs.github.com/en/billing/concepts/product-billing/github-actions
- SonarQube Cloud plans: https://www.sonarsource.com/plans-and-pricing/sonarcloud/ and https://docs.sonarsource.com/sonarqube-cloud/administering-sonarcloud/managing-subscription/subscription-plans/
- GitHub Advanced Security pricing (third-party summaries): https://sasttools.com/github-advanced-security-pricing/ , https://craci.com/compare/github-advanced-security
- Semgrep CE vs platform (third-party summaries): https://appsecsanta.com/semgrep , https://dev.to/rahulxsingh/semgrep-pricing-in-2026-open-source-vs-team-vs-enterprise-costs-3dic
