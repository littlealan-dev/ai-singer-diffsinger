# SIG-246 PDF import: backend (Fermata read, score repair agent, deployment)

Status: draft, 2026-12-18. Linear: SIG-246.
Companion: [sig-246-pdf-import-ui-spec.md](sig-246-pdf-import-ui-spec.md). The UI spec owns the UI–backend API
contract (its §6). This spec implements that contract and everything behind it.

This spec and the UI spec replace the SIG-244 draft (`docs/specs/sig-244-engraved-pdf-import-spec.md`, untracked in
the main checkout, 2026-12-15). What carries over from it: the credit pattern (reserve, settle, release), the
safety rules, and the telemetry. What changed since then:

- **Choosing what to fix** is new: the user ticks pages of the drawn draft, and the API gets their bars, never a PDF
  page number (D-U9). The draft preview has gone.
- **Fermata runs as its own Cloud Run service**, `fermata-reader`, not as a binary inside our images.
- **The repair runs in its own Cloud Run Job**, no longer in the preprocess worker.
- **Validation** uses the re-engrave comparison against the PDF, sorted into P0, P1 and P2. The old structural
  checks against Fermata's draft are gone.
- **The agent's budget** is a dollar budget with a wrap-up step, replacing the old call and token caps.
- **There is no "use the draft as is"** option (D2).

## 1. Goal

A user drops a digitally engraved PDF into the studio. Within a few seconds the backend:

1. reads the PDF with Fermata, a free rule-based reader;
2. checks Fermata's draft against the PDF with our validator, the same check as at submit (D15);
3. returns the draft and Fermata's doubtful spots ("questions"). The UI shows the PDF's own pages and circles those
   spots (D-U7). The check's problems aren't shown (D15, changed on 2026-12-29);
4. quotes a fixed credit price for the bars on the pages the user ticks (D-U9).

When the user presses **Convert**:

1. a score repair agent (an LLM with a sandbox) makes the MusicXML match the PDF;
2. our own code checks the result against the PDF;
3. a file that passes becomes the Song's score, and only then is the user charged.

## 2. What phase 0 established (scrap worktree `scrap-sig-246-phase0-poc-885c88`, `tmp/sig246/`)

| Fact | Evidence |
|---|---|
| Fermata alone is a good, free start: 91–98% of checks right, about 1 s per read | SIG-244; 10-score benchmark b10 |
| Fermata plus a Gemini 4 Neon agent reaches 99.8% over 10 scores, with 8 of them perfect | b10, then the b5 re-run, then b2e (`runs/*/REPORT.md`) |
| Model cost is about $2 per score. It tracks Fermata's **unread staff-bars** (r 0.88), not the total staff-bars (r 0.13). Fitted cost: **$0.86 + $0.21 per page + $0.033 per unread staff-bar** | b10 report |
| A per-job budget of 3× the fitted cost, with a $0.50 wrap-up reserve, was enough: every job stopped by itself at 30–62% of its budget | b5 re-run |
| With the current prompt, cost barely grows with page count. Refitted on each score's latest run: **$1.52 + $0.024 per circled bar**. This is the basis of the price (§11). | b5, b2e (2026-12-19) |
| **The wrap-up works live.** Obradors was run twice with a $1.50 budget. Both times the forced wrap-up call was a submit with a detailed `remaining` list, and spend stayed under the budget. With prompt v2.4 the agent had written no fix when the wrap-up came, so it handed back Fermata's draft (207/607). With v2.5 ("partial wins count") it wrote the whole file one call before the wrap-up and scored 607/607. Both wrap-up calls missed the prompt cache: $0.29 and $0.32 for 90–99k tokens. | b1p5, b1p5v25 (2026-12-19), with harness tests on a fake model |
| The Agent Platform custom container sandbox works: start in about 3 s from the warm pool, no internet, no credentials, about $0.03 per run | POC report |
| The custom container sandbox is still **Preview** | Platform release notes (POC report §"Platform go/no-go") |
| The P0/P1/P2 validation catches the real errors, but on scores it wasn't tuned on it raises false alarms and crashes once | `runs/b2e/VALIDATION_CHECKS.md`, `runs/b2e/heldout/REPORT.md` |

## 3. Scope

In:
- `POST` a PDF into a Song; the Fermata read; the questions for the UI; a quote for any set of bars.
- Convert: the credit reservation, the repair job, the agent, the sandbox, the validation, the commit to the Song,
  settlement or release, Stop, Cancel, expiry, and the restore on reload.
- A chat message written by the chat model when the job ends. No email (D7).
- The **full-detail parsed score** (`FullScore`, §12): built here and used by this feature. Moving the existing
  code onto it is a later story.
- Telemetry, the daily report section, the flag and the allowlist.

Out (separate stories):
- Scanned or photographed PDFs (Fermata refuses them), and PDFs that Fermata refuses outright.
- The "Doesn't match my PDF?" re-check after acceptance.
- Reading the PDF in the browser (WASM) for an instant preview.
- Moving synthesis and the performance planner onto `FullScore` (§12.4).

## 4. Architecture

```
        Google Cloud project sightsinger-app (us-east4)                                     │  Google services
                                                                                            │
 Browser ──HTTPS──► sightsinger-api  (Cloud Run service, CPU image)                         │
   │                  ├─ /pdf-imports endpoints (C2)                                        │
   │                  ├─ HTTP ─► fermata-reader (C1, Cloud Run service): read ~1 s          │
   │                  ├─ Firestore: pdfImports/{id}, quotes; GCS: source.pdf, review.json   │
   │                  └─ on Convert: reserve credits (C7), then start a job execution ─┐     │
   │                                                                                  ▼     │
   │                pdf-import-repair  (Cloud Run Job, one execution per Convert)  (C3)      │
   │                  ├─ GCS: the whole PDF's facts, from the reading (for C6)              │
   │                  ├─ agent loop: ADK + model adapter (C4) ──────────────────────────────┼──► Gemini API
   │                  │                                                                     │    (AI Studio key of gen-lang-client-0416786104)
   │                  ├─ SandboxClient (C5) ────────────────────────────────────────────────┼──► Agent Platform sandbox
   │                  │                                                                     │    (sightsinger-app, us-central1; our image, no egress, no creds)
   │                  ├─ validator P0/P1/P2 (C6), runs here, never in the sandbox           │
   │                  ├─ settle or release credits (C7); commit the score; FullScore (C8)   │
   │                  └─ chat message (chat model, main key) (C8)                           │
   └──polls GET /pdf-imports/{id} ◄── Firestore progress, heartbeat                         │
```

Three rules shape it:
- **Untrusted files are parsed where they can't reach anything.** The PDF is read by `fermata-reader`, a service
  with no permissions and no storage.
- **Untrusted code never runs where our credentials live.** The agent's commands run only in the sandbox. The job
  only copies two kinds of file out (a PNG to look at, MusicXML to check), and parses both as untrusted input.
- **The agent decides when the score is finished** (Alan, 2026-12-25). The validator (C6) only refuses a file that
  can't be used (P0). What else it finds (P1, P2) can be a false alarm: it is saved with the job for our own study,
  and blocks nothing. Code decides the charge.

## 5. Components

| # | Component | Where it runs | New code (proposed paths) |
|---|---|---|---|
| C1 | **Fermata reader**: `POST /read` and `POST /facts` | its own private Cloud Run service, `fermata-reader` | `services/fermata-reader/` (Rust, pinned copyist commit), `src/backend/pdf_import/fermata.py` (client) |
| C2 | **Import service**: endpoints, store, quote, trimming to the chosen bars | `sightsinger-api` | `src/backend/pdf_import/{api,store,quote,bars}.py` |
| C3 | **Repair job**: runs one Convert from start to end | Cloud Run Job `pdf-import-repair` | `src/backend/pdf_import/job.py`, `Dockerfile.pdf-import-job` |
| C4 | **Agent**: ADK loop, tools, prompt, budget, model adapter | inside C3 | `src/backend/pdf_import/{agent,agent_model,budget}.py`, `src/backend/config/system_prompt_pdf_import_agent.txt` |
| C5 | **Sandbox**: an interface plus the Agent Platform implementation, and the in-image runner | client in C3; runner in the sandbox | `src/backend/pdf_import/sandbox.py`, `docker/pdf-import-sandbox/{Dockerfile,runner.py}`, `scripts/setup_pdf_import_sandbox.py` |
| C6 | **Validator**: P0, P1 and P2 against the PDF | inside C3 (the `check` tool and the submit gate) | `src/backend/pdf_import/validate/` (ported from the harness, §9) |
| C7 | **Credits**: a fixed reservation, settlement and release | C2 reserves; C3 settles or releases | uses `credits.py` (§10) |
| C8 | **Finish**: commit to the Song, `FullScore`, chat message | inside C3 | `commit_score_file` (shared with upload), `src/backend/pdf_import/finish.py` |
| C9 | **FullScore**: the lossless parsed score | anywhere MusicXML is read | `src/musicxml/full_score.py` (§12) |

### C1. Fermata reader service (`fermata-reader`)

A small private Cloud Run service, and the only place Fermata runs on our servers. The API calls it at upload; the
repair job calls it for the validator's facts. Cloud Run owns its lifecycle (start, restart after a crash, scaling,
request timeout, memory limit), so our code manages no process, thread pool or restart (Alan, 2026-12-18).

- **Source:** `services/fermata-reader/`, the repo's first Rust code:
  - `Cargo.toml`, depending on `fermata-music/copyist` (`fm-vector`) at a **pinned git commit**;
  - `src/main.rs`, an axum server that grows out of phase 0's two local examples (`sig246_draft.rs`,
    `sig246_facts.rs`);
  - a `Dockerfile` with a Rust build stage and a `gcr.io/distroless/cc` runtime, running as non-root.

  Licence MIT/Apache-2.0, credited in `CREDITS.md`.
- **Endpoints:**

| Endpoint | Request | Response |
|---|---|---|
| `POST /read` | the PDF bytes (`application/pdf`, ≤ 20 MB) | `200` JSON with these fields: <br>• `refusal`: `null`, or `{reason}` <br>• `musicxml`, `fmn` <br>• `pages[]`: `{page, width_pt, height_pt, systems, bars:[{number, staff, bbox}]}` <br>• `unread[]`: `{bar, staff, reason}` <br>• `questions[]` and `latent[]`, in Fermata's own form: `{id, bar, bars, staves, kind, ask, why, page, spot, choices}` <br>• `stats`: `{ms, systems, bars, notes, syllables}` |
| `POST /facts` | the PDF bytes: the whole PDF, from the API at the reading (for the gate on the draft, D15). The job reuses these facts (§8.6). | `200` JSON: the PDF-side facts the validator compares against (bars, noteheads, lyric lines, text, signs, stems, beams), in the shape the harness's `pdfgate.py` and `engrave_check.py` read today |
| `GET /healthz` | – | `200` once the server is up (the Cloud Run startup probe) |

  - Every response carries `copyistRev` and `readerVersion`.
  - Fermata refusing a PDF is a normal `200` with `refusal` set.
  - Errors are `{code}`:
    - `400 not_pdf`;
    - `413 pdf_too_large`;
    - `500 read_crashed` (a caught panic);
    - `503 read_timeout`.
- **Limits inside the server:**
  - The request body is capped at 20 MB.
  - Each read runs on a blocking thread, one read per instance (concurrency 1).
  - A read that passes 25 s gets `503 read_timeout`, and the server then exits. Cloud Run starts a fresh instance,
    rather than leaving a stuck read running on this one.
  - An instance that goes over its memory limit is killed and replaced by Cloud Run.
- **The reader holds nothing.** It runs as its own service account with no roles. It reads no storage and keeps no
  files: the PDF comes in the request and the result goes back in the response.
- **Python client** (`src/backend/pdf_import/fermata.py`): one module, used by both the API and the job.
  - Two calls, `read(pdf_bytes) -> Review` and `facts(pdf_bytes) -> Facts`, both returning typed objects.
  - **Auth:** an ID token for the service URL, from the metadata server (`google.oauth2.id_token.fetch_id_token`).
    Locally there is no auth (`FERMATA_READER_AUTH=none`).
  - **Timeout and retry:** a 30 s timeout. One retry on a connection error, a timeout, `429`, `502` or `503`.
  - **When the retry fails too, it reports one of two outcomes:**
    - `read_timeout` or `read_crashed` both times → `FermataUnreadable`. The PDF itself is the problem, so the
      import is refused as `pdf_unreadable`.
    - anything else → `FermataUnavailable`. The service is the problem, so the API answers `503 reader_unavailable`
      with no record. The job backs off for up to 5 minutes, then fails as `job_failed` and the credits are released.
- **Version.** At any moment, one deployed revision serves both callers. The import stores the `copyistRev` it was
  read with. The job takes the draft from the stored `review.json` and re-reads only the facts. If the reader was
  redeployed in between, both revisions are logged. That does no harm, because both reads describe the same PDF.

### C2. Import service (in the API)

- Implements the endpoints in UI spec §6.
- `bars.py` holds the function that trims the draft to the chosen bars, for the fake repair only, the one that limits
  the PDF's facts to the PDF bars lined up with them (§8.4), and the one that names the chosen bars for the agent.
- `quote.py` prices a set of bars (§11).
- `store.py` handles Firestore and GCS (§8).

### C3. Repair job

One Cloud Run Job execution per Convert. **Built 2026-12-30, in local Docker so far** (Alan, 2026-12-30):

| Part | Runs in | Does |
|---|---|---|
| `job.start` | API | Holds the credits and starts the job with the import's ID |
| `repair_job.py` → `repair.py` | **The job's own image** | Runs the agent and our check, saves progress, every score, the log and `outcome_{round}.json`. Then calls the API |
| `job.complete` | API | From that outcome: the score into the Song, the credits, the chat message |
| `job.sweep` | API; by hand for now, later every 10 min | Ends what was left behind (§8.9) |

```
the job, at its end:   POST /internal/pdf-imports/{id}/finish     up to 6 tries in 5.5 min
the API:
  if the import has ended (stopped, or finished before):  nothing to do → 200
  if another call is finishing it:                        409, the job asks again
  if this server is still starting:                       503, the job asks again
  else finish it from the outcome → 200
```

- **The image holds only what the job loads** (`Dockerfile.pdf-import-job`): the agent, the check, the record and file
  access, the log code. No credits, billing, chat or Song code. A test compares the list with the real imports.
- **A repair never runs twice.** The job marks the record as started, and a second start ends at once: a retry would begin a
  new AI budget, not knowing what the first one spent. So `--max-retries=0`.
- **Who may call:** the job's service account, by ID token (`PDF_IMPORT_JOB_SERVICE_ACCOUNT`), or a shared token in local dev.
- **Local dev:** `PDF_IMPORT_JOB_TRANSPORT=docker`. `scripts/run_pdf_import_job_local.sh` runs the job next to its sandbox, on
  a network of their own with no way out. Only the job has a second network, for Gemini, the emulators and the API.
- **On Google Cloud:** `PDF_IMPORT_JOB_TRANSPORT=cloud_run` starts one execution of `PDF_IMPORT_JOB`, with the import's
  ID as its only override (`cloud_job.py`). The start is not tried again: a refused start fails the import and gives
  the credits back.
- **Trying the Google route with no cloud:** `scripts/google_api_stub.py` stands in for both Google APIs, in their own
  formats, and starts our real two containers. `GOOGLE_API_STUB_URL` points the calls at it, with `APP_ENV=dev` only.
  The script's header lists the settings. Every container test runs on both routes.
- **Only a run against Google can show:** that the preview `execute` still works as in our trial, how long one command
  may run in one request, the real speed, and the permissions.
- **The clean-up has no schedule yet** (Alan, 2026-12-31): we watch, and run `scripts/clean_up_pdf_imports_prod.sh` by
  hand. Until someone does, a repair whose job died ends when its user opens the Song; if the job had saved its result,
  it stays "repairing", with the credits held.
- **Not done:** Sing All and the Song ZIP keep their own start calls (§7.2 has one shared by all three).
- A score can take more than one **round**; carrying on with the last round's conversation (§8.10) isn't built.

### C4. Agent

- **Framework:** Google ADK (Python), as in phase 0 (ADK 2.16.1 there).
- **Tools.** The model gets four tools. All of them are run by our job:

| Tool | Does | Limits |
|---|---|---|
| `run(command, timeout_s)` | Runs a shell command in the sandbox's `/workspace` | `timeout_s ≤ 120`; output cut to 16 KB with a note saying so |
| `look(path)` | Copies a PNG out of the sandbox and adds it to the next model request only | PNG only, ≤ 2000 px on a side (scaled down if larger), ≤ 8 MB |
| `check(path)` | Copies the file out and runs the validator (C6). Returns its P0, P1 and P2 lists. Then the sandbox draws the same file as a PDF for the agent to look at (C5). Never ends the run. | Output cut to 16 KB, the most important first |
| `submit(path, changes[], doubts[], remaining[])` | Runs the validator as the gate (§8.7). `doubts` are the agent's own: the places where, after looking at the PDF, it is still unsure what the PDF shows. The chat model passes them on to the user (§8.8). The check's findings are saved apart from them, in `checks`. Each `remaining` item is `{need, bars, staves, what, why}`. `need` is `fix` for something the agent knows is still wrong, or `check` for something it hasn't checked against the PDF yet. `bars` is a range such as "12–14", a list, "all", or empty for something about the whole score (a missing subtitle, the bar numbering, a final check of every bar); bars are counted from 1 in score order, as in Fermata's draft. `staves` is a list of staff numbers counted from the top of the system, or "all". The items become the next round's circles and its price (§8.10, §11). `what` and `why` are shown to the user in the circle's note. | Unlimited while budget remains |

- **Each tool result** also carries `spent_usd`, `budget_usd` and `seconds_left`.
- **Thought summaries** are logged (`include_thoughts=True`) and stripped from what goes back to the model, as in
  phase 0.
- **Prompt:** the final phase 0 prompt (v2.5: goals only, "use the PDF's vectors", re-engrave before you submit,
  "partial wins count": write fixes into the working file in batches of the agent's choosing, and at the wrap-up
  submit the working file as it is), plus one line (Alan, 2026-12-26): transcribe what the PDF shows, don't assume,
  and zoom in on what isn't clear,
  in `src/backend/config/system_prompt_pdf_import_agent.txt`. It names no score, font or engraver. Paths are
  `/workspace/input/score.pdf` and `/workspace/input/score_by_fermata.musicxml`.
- **When only part of the score is chosen** (D-U9), the agent still gets the whole PDF and Fermata's whole draft, uncut
  (Alan, 2026-12-27). One added paragraph (`system_prompt_pdf_import_agent_part.txt`) names the chosen bars and asks
  for a file with only those bars and every word outside the music (Alan, 2026-12-20). `engrave_check` and `submit`
  refuse a file that still holds the whole score. With every bar chosen, the default, nothing is added. All of it is in
  the [selected pages spec](sig-246-selected-pages-spec.md).
- **Prompt changes needed for rounds** (v2.6, worded by Alan before B2): `remaining` items use the bar numbering
  and staff numbers above, and `what` and `why` are written in plain words for a singer, because the user reads them.
  Each item says whether it is a known error to fix or a part not yet checked (`need`), and one change or check
  that applies to the whole score (the bar numbering, the credits, a final check of every bar) is one item with no
  bar. The next round's price depends on both (§11).
- **The next round** resumes the same agent: its saved conversation gets one more user turn, the round-start note
  (§8.10). If it can't be resumed, a fresh agent starts from the score so far, with a paragraph listing the items
  left. Alan words both before B2.
- **Model:** set by configuration only, resolved by `agent_model.py`. The adapter table is the same as the SIG-244
  draft §5.6: `gemini:`, `vertex-gemini:`, `vertex-claude:`, `anthropic:` and `openai:`. Each adapter must pass the
  conformance test (§15). Start value: `gemini:gemini-4-neon`, reasoning `high` (the b10/b5 setting).
- **Budget:** see §8.6.

### C5. Sandbox

**Interface.** C3 never calls a provider directly:

```
class Sandbox:
    def call(self, route, body, timeout) -> dict     # one request to the runner: all that differs between the two
    def put(self, path, data) -> None                # in pieces of 500 kB
    def get(self, path, max_bytes) -> bytes          # the same
    def run(self, command, timeout) -> dict          # stdout, stderr, returncode, duration_ms
    def close(self) -> None

def open_sandbox() -> Sandbox                        # picks the implementation from PDF_IMPORT_SANDBOX
```

- **`google`** (`GoogleSandbox`; phase 0's, Preview): a sandbox from a `SandboxEnvironmentTemplate`. Each call is an HTTP
  POST, forwarded by the platform to our runner's `/exec`, `/put` or `/get` on the template's port. It calls the REST
  API (`v1beta1`, the version of our trial) and needs no SDK.
- **`local`** (`HttpSandbox`, the default): the container beside the job.
- **When Google is busy** (429), a call is tried again up to four times. When the answer is unclear (no answer, 5xx),
  everything is tried again except two: a command, which may have run, and the creation, which could leave two running.
  The agent is told that the command may have run, if the sandbox still answers. If it doesn't, the repair fails.
- **The end:** the job deletes its sandbox. If the job dies, Google ends it after the time limit plus 10 minutes.
- **Another host, if ever needed.** Because the runner protocol is ours, any host that runs our image and forwards
  HTTP to its port fits behind this interface. Nothing else is built now (D3).

**Sandbox image** (`docker/pdf-import-sandbox/Dockerfile`, from phase 0's `sandbox/Dockerfile`):
- `python:3.11-slim-bookworm`, poppler-utils, librsvg2-bin;
- fonts: DejaVu, Noto CJK (Chinese, Japanese, Korean), and Leipzig, Verovio's music font, taken from Verovio when
  the image is built;
- pinned with hashes: music21, verovio, pypdfium2, lxml, opencv-python-headless, pillow, numpy;
- `runner.py`: about 100 lines of standard-library Python, serving `/exec`, `/put` and `/get`;
- `picture.py` and a copy of the validator's `engrave.py`: they draw the agent's file (below);
- `USER appuser` (uid 1000), `WORKDIR /workspace`.
- Licences: pypdfium2 (Apache-2.0/BSD), verovio (LGPL, run as a separate program), music21 (BSD). No PyMuPDF
  (AGPL). The sandbox has no Fermata: phase 0 gave the agent Fermata's draft, and it never needed the reader.

**The picture the agent looks at** (Alan, 2026-12-26). `check` does two separate things with the agent's file:

```
job:      MusicXML -> Verovio -> SVG -> compared with the PDF by rules -> the list of differences
sandbox:  MusicXML -> Verovio -> SVG -> rsvg-convert -> /workspace/check/engraved.pdf
```

- **Why the sandbox draws it:** the file and the fonts are already there, so nothing large is sent in, and the
  picture is the same on every machine. The comparison stays in the job, out of the agent's reach, and is the same
  one `submit` runs.
- **Same line breaks as the PDF:** the job passes the bars that begin a line.
- **Verovio runs twice,** so both sides need the same version. A test compares the image's pin with the backend's.
- **Fonts:** Verovio writes some signs as text (tempo notes, the flats and sharps of chord symbols, the tie between
  two joined syllables). Without its font they came out as boxes, and the agent missed a wrong tempo.
- **A character that no font has** still shows as a box. The agent is told which ones, and it is logged as
  `pdf_import_picture_no_font`.
- **If the picture can't be made,** the agent still gets the list of differences (`pdf_import_picture_failed`).

### C6. Validator

The port of `harness/validate.py`, `engrave.py`, `engrave_check.py`, `marks.py` and the facts readers, as decided
by Alan (`VALIDATION_CHECKS.md`). Details are in §9.

### C7–C8. Credits and finish

See §10 and §8.8.

## 6. Options considered for deployment

### 6.1 Where Fermata runs

| Option | For | Against | Verdict |
|---|---|---|---|
| **Its own Cloud Run service (`fermata-reader`)** | Cloud Run owns starting, restarting, scaling, the timeout and the memory limit; our code makes one HTTP call. One deployed version serves both the API and the job. The untrusted PDF is parsed away from the API, by a service with no permissions. The API and job images don't change, and neither build needs Rust. | One more service, deploy script and IAM grant. Tens of milliseconds per call. A cold start on the first read after idle, unless one instance stays warm. | **Chosen** (Alan, 2026-12-18) |
| A binary in the API and job images, run as a one-shot subprocess per read | No new service | Our code would own the timeout, the memory limit and stuck processes (nothing in the backend runs subprocesses today). The two copies can drift between deploys. Untrusted parsing happens inside the API container. | No (Alan, 2026-12-18) |
| A Python module built from the Rust code (PyO3), inside the API | No process at all; a plain call | No hard timeout or memory limit: one bad PDF can hang a thread or take down the API instance that other users are on. It still needs a thread pool to keep the event loop free. | No |
| WASM inside the API (wasmtime) | Hard time and memory limits, in-process | An extra build target and glue code; slower than native | No |
| In the browser (WASM) | Instant, no server CPU | The quote must come from data the client can't change, and the job needs the read anyway | Later, as a preview speed-up only |
| Only in the repair job | API stays thin | The user would wait for a job start (≥ 30 s) before seeing pages and circles | No |

### 6.2 Where the agent loop runs

| Option | For | Against | Verdict |
|---|---|---|---|
| **A Cloud Run Job, one execution per Convert** | Runs for hours, not capped at 30 min. One execution per import keeps the work isolated. Has its own image, so the API and preprocess images stay small. `sing_all_package.py` and `song_zip.py` already use this pattern. | Takes 10–30 s to start, which is invisible in a 10-minute job. Executions count against the Cloud Run Jobs quota. | **Chosen** |
| Preprocess worker via Cloud Tasks (the SIG-244 draft §5.8) | Reuses a worker | The 30-minute Cloud Tasks deadline cuts long scores short. ADK and Verovio would bloat the preprocess image. It would compete with preprocess jobs for capacity. | No |
| Agent Runtime (Agent Platform) | Managed ADK hosting | Still needs our Firestore, credit and commit code; another platform to run | No |

### 6.3 Where the agent's code runs (the sandbox)

| Option | For | Against | Verdict |
|---|---|---|---|
| **Agent Platform custom container sandbox** | Proven in phase 0 and three benchmarks. gVisor in a Google tenant project, no egress, no credentials. Billed to GCP, so the Google for Startups credits may cover it. | **Preview.** The runner protocol is undocumented. Requests are capped at about 2 MB (chunking handles it). | **Chosen for dev and prod, in Preview** (Alan, 2026-12-18, D3) |
| Agent Platform GA Shell sandbox, with our libraries in a snapshot used as a golden image | GA | Untested: can a snapshot carry our Python packages? | Not now; an option if Preview causes trouble |
| Claude Managed Agents | Managed sandbox | Forces a Claude model; not on GFS credits; a second vendor for this feature | Not now; an option if Preview causes trouble |
| Our own sandbox on Cloud Run | Full control | Untrusted code in a Cloud Run container can reach the metadata server and our service account's token unless it runs in a separate service. Routing one import to one instance isn't guaranteed. We would own the isolation. | No |

**Running on Preview: what that means and how we handle it**
- Preview has no SLA, and the service may change or be withdrawn with notice.
- The runner protocol isn't documented, so `scripts/setup_pdf_import_sandbox.py test` runs one `/exec`, `/put` and `/get`
  round trip on a real sandbox. Run it before each deploy of the job.
- **If sandbox creation fails,** the job releases the credits and fails with `job_failed`, so the user isn't charged. The
  daily report shows the sandbox failure rate (§14).
- **Watch the platform's release notes** for the custom-container sandbox changing stage or terms.
- **A switch to another host** goes behind the `Sandbox` interface (C5), without touching the agent.

## 7. Deployment

### 7.1 What runs where

| Item | Kind | Project / region | Image | Started by | Size and scaling | Identity |
|---|---|---|---|---|---|---|
| `sightsinger-api` | Cloud Run service (existing) | sightsinger-app / us-east4 | `sightsinger-cpu-backend` (unchanged) | users | unchanged | existing API service account |
| `fermata-reader` | **Cloud Run service (new)** | sightsinger-app / us-east4 | `fermata-reader:latest` | the API (read and facts at upload), with ID tokens; `--no-allow-unauthenticated` | 1 vCPU, 2 GiB, concurrency 1, `--timeout=30s`; min 0 / max 10 instances: it starts fast, and min 1 would cost money while idle (`FERMATA_READER_MIN_INSTANCES`). | new SA `fermata-reader@sightsinger-app`, no roles |
| `pdf-import-repair` | **Cloud Run Job (new)** | sightsinger-app / us-east4 | `sightsinger-pdf-import-job` | the API, via `run.googleapis.com/v2/…:run` with `PDF_IMPORT_ID` in env (the Sing All package pattern) | 1 vCPU, 2 GiB (the check of the longest test score, 332 bars, takes 4 s and 287 MB), `--task-timeout=7200s`, `--max-retries=0`, parallelism 1 | new SA `pdf-import-job@sightsinger-app` |
| Sandbox instance and template | Agent Platform (new) | sightsinger-app / us-central1 | `pdf-import/sandbox:<commit>` in Artifact Registry there | created per Convert by the job | 2 CPU, 4 GiB, TTL = wall cap + 10 min | none inside; the sandbox service agent pulls the image |
| Gemini for the agent | API | gen-lang-client-0416786104 | – | the job | key spend cap set in AI Studio | AI Studio key in Secret Manager |

- **Everything on Google Cloud is in `sightsinger-app`** (Alan, 2027-01-01). Only the Gemini key belongs to another
  project, gen-lang-client-0416786104, so the AI's cost shows on its own. The sandbox's cost is the billing report's
  Agent Platform line: nothing else in the app uses that service.
- **Region:** the job stays in us-east4, beside Firestore and the bucket. The sandbox stays in us-central1. Only the
  inputs (PDF ≤ 20 MB) and small outputs cross regions.

### 7.2 Images and scripts

| Script (new unless marked) | Does |
|---|---|
| `scripts/build_fermata_reader_prod.sh`, `deploy_fermata_reader_prod.sh` | The reader's image; then the service with the §7.1 settings. A later version gets no traffic at first; the script prints how to try it and promote it. |
| `Dockerfile` (existing CPU backend) | **Unchanged.** The API reaches Fermata over HTTP. It is still built and deployed with `build_cpu_backend_prod.sh` and `deploy_backend_cpu_prod.sh` (never the GPU-era scripts). |
| `Dockerfile.pdf-import-job` | **Built.** Only the files the job loads, and `requirements-pdf-import-job.txt`. Entry point: `python -m src.backend.pdf_import.repair_job`. `scripts/build_pdf_import_images_local.sh` builds it for local dev. |
| `scripts/build_pdf_import_job_prod.sh`, `deploy_pdf_import_job_prod.sh` | The job's image; then its account, that account's roles (§7.3), the job, and the API's right to start it. It reads the shared settings from `env/prod.env`. |
| `scripts/build_pdf_import_sandbox_prod.sh` | The sandbox's image, named after the commit, into the folder `pdf-import` in Artifact Registry (us-central1). |
| `scripts/setup_pdf_import_sandbox.py` | `create IMAGE`: the instance (once), a template from the image, the right for the sandbox service agent to fetch it (the agent exists only after the first template), one sandbox tried and deleted, and the names for `env/prod.env`. Also `test`, `list` and `delete-template`: an old template stays until the API and the job run with the new one. |
| `scripts/clean_up_pdf_imports_prod.sh` | The clean-up (§8.9), by hand |
| `scripts/deploy_backend_cpu_prod.sh` (existing) | Also merges `env/prod.private.env`, which is not in git, for the allowlist. It stops when PDF import is on with no allowlist (that opens it to everyone) or with a setting missing. |

- **One shared starter for Cloud Run Job executions.** `sing_all_package._start_package` already starts the Sing All
  package and the Song ZIP. PDF import would be its third caller, so it moves to `src/backend/cloud_run_jobs.py` as
  `start_job_execution(job_name, env)`, and all three call it (rule of three).
- **`deployment_architecture.md`** gets the new service and the new job.
- **Pinned dependencies with hashes:** ADK and LiteLLM. LiteLLM 1.82.7 and 1.82.8 on PyPI
  shipped malicious code, so pin a safe version or leave it out until a non-Gemini adapter is needed.

### 7.3 IAM and secrets

| Grant | To | Why |
|---|---|---|
| `roles/run.invoker` on `fermata-reader` | API service account | Call the reader. The job doesn't: it reuses the facts from the reading. |
| none | `fermata-reader` SA | The reader reads nothing and calls nothing |
| Permission to run `pdf-import-repair` with overrides (the same role the API has on `sing-all-package`) | API service account | Start an execution per Convert |
| `roles/datastore.user`; Storage object admin on the app bucket; Secret Manager accessor on the one secret below | `pdf-import-job` SA | Read and write the import record and its files, and call Gemini. The API does the credits, the Song and the chat message |
| `roles/aiplatform.user` and `roles/serviceusage.serviceUsageConsumer` on sightsinger-app | `pdf-import-job` SA | Create, run and delete sandboxes, with the calls counted for the sandbox's project |
| `roles/artifactregistry.reader` on the sandbox image repo | the sandbox service agent of that project | Pull the image (grant after the first template exists) |

One secret, in Secret Manager (sightsinger-app): `pdf-import-agent-gemini-key`, the AI Studio key of gen-lang-client-0416786104.
The job gets it as `PDF_IMPORT_GEMINI_API_KEY`. The API has no use for it.

Nothing inside the sandbox holds a key: no network, no credentials, and the metadata server is unreachable (all
checked in phase 0).

### 7.4 Settings (env)

| Setting | API | Job | Start value |
|---|---|---|---|
| `PDF_IMPORT_ENABLED`, `PDF_IMPORT_ALLOWLIST` | ✓ | | off in prod; test accounts only |
| `FERMATA_READER_URL`, `FERMATA_READER_AUTH` (`id_token` or `none`), `FERMATA_READER_TIMEOUT_SECONDS` | ✓ | | the service URL, `id_token`, 30 |
| `PDF_MAX_BYTES`, `PDF_MAX_PAGES` | ✓ | | 20 MB, 40 |
| `PDF_IMPORT_JOB` (full job resource name), `PDF_IMPORT_JOB_TRANSPORT` (`cloud_run`; local dev: `docker` or `inline`) | ✓ | | like `SING_ALL_PACKAGE_*` |
| `PDF_IMPORT_SANDBOX` (`local` or `google`), `PDF_IMPORT_SANDBOX_INSTANCE`, `_TEMPLATE` (full names, with project and region) | ✓ (for its records) | ✓ | `google`; sightsinger-app, us-central1 |
| `PDF_IMPORT_AGENT_MODEL`, `PDF_IMPORT_AGENT_REASONING`, `PDF_IMPORT_GEMINI_API_KEY` (from the secret) | | ✓ | `gemini:gemini-4-neon`, `high` |
| `PDF_IMPORT_WRAPUP_RESERVE_USD` | | ✓ | 0.50 |
| `PDF_IMPORT_RESUME_MAX_BYTES`, `PDF_IMPORT_RESUME_MAX_TOKENS` (§8.10) | | ✓ | 200 MB, 400k (B0 measures both) |
| `PDF_IMPORT_MAX_WALL_SECONDS` | | ✓ | 3600 (phase B0 sets it from the measured p95) |
| `PDF_IMPORT_BASE_CREDITS`, `PDF_IMPORT_RESUME_BASE_CREDITS`, `PDF_IMPORT_BARS_PER_CREDIT`, `PDF_IMPORT_CIRCLED_BARS_PER_CREDIT`, `PDF_IMPORT_BUDGET_USD_PER_CREDIT`, `PDF_IMPORT_RATE_VERSION` (§11) | ✓ | | 20, 15, 20, 1, 0.11, `2026-12-29` |
| `PDF_IMPORT_FEEDBACK_PERCENT`, `PDF_IMPORT_FEEDBACK_ENDS_AT` ([feedback spec](sig-246-feedback-spec.md)) | ✓ | | 30; `2027-01-31T23:59:59Z` |
| `PDF_IMPORT_REPAIR_MODE` (`agent` or `fake`) | | ✓ | `fake` in dev until B2, so the UI can be built against it |

### 7.5 Environments

- **Local dev:**
  - The reader runs on the laptop: `scripts/run_fermata_reader_local.sh` (`cargo run --release` in
    `services/fermata-reader`, port 8091), with `FERMATA_READER_URL=http://localhost:8091` and
    `FERMATA_READER_AUTH=none`. It joins the local setup steps for a new worktree.
  - The repair runs inline in the API process (`PDF_IMPORT_JOB_TRANSPORT=inline`), as the Sing All package does locally.
  - It uses `PDF_IMPORT_REPAIR_MODE=fake` or the dev sandbox template. Creating cloud resources for dev needs
    Alan's yes each time.
- **Prod:** everything in §7.1, behind `PDF_IMPORT_ENABLED` and the allowlist until launch.
- **Templates:** dev and prod use different templates in sightsinger-app, and both carry the same image tag.

### 7.6 Cost per Convert (list prices; GFS credits may cover the Google parts)

| Part | Estimate |
|---|---|
| Model | about $2 on average, capped at the job budget (quoted credits × $0.11, §11) |
| Sandbox | about $0.03 (phase 0: 544 s at 2 vCPU and 4 GiB). Warm-pool charges for a standing template are **unknown**: check them in B0. |
| Job compute | about $0.04 (2 vCPU and 4 GiB for about 15 min at Cloud Run Jobs list price). Confirm on the billing report. |
| Fermata reader | about 1 s of 1 vCPU per read. In prod, one warm instance on top (its idle cost to be checked on the billing report in B0). |

## 8. Data and flows

### 8.1 Firestore: `pdfImports/{importId}`

```
uid, sessionId, status, createdAt, updatedAt, expiresAt          # while choosing: 24 h after create in round 1, 7 days after the last round ended later
round     1, 2, …                                                # the round being chosen, run, or last run (§8.10)
file      {name, bytes, sha256, pageCount, path}                 # path: GCS source.pdf
fermata   {copyistRev, readerVersion, readMs, refusal, reviewPath, musicPages, staffBars, unreadStaffBars}
          # musicPages, staffBars, unreadStaffBars: telemetry only. The user ticks the PDF's pages, but the UI sends
          # only their bars (UI spec §5.3, §5.5; D-U9)
chosenBars [[first, last], …] | null   # round 1's chosen bars, in the draft's score order from 1; set at its Convert
questions [{id, kind, bar, bars, barIndexes, staves:[{partId, partName, staff, staffCount}], need, what, why}]
staffBars [n, …]                       # how many staves the PDF prints in each bar of the draft, for the quote (§11)
          # bars: as printed, for the note's title; barIndexes: score order from 1, for placing the circle
          # (UI spec §5.4). No boxes here: they are in pages.json.
          # staves: only the ones in doubt. For a "part" question, the staves of the part Fermata isn't sure of, not
          # every staff of the line; a staff the PDF doesn't print on that line is left out (Alan, 2026-12-28)
          # Round 1: Fermata's questions (D15). Later rounds: the agent's items left, kind "agent", with its need (fix or check),
          # what and why (§8.10)
draft     {title, composer, lyricist, parts:[{partId, name, staves}]}   # from FullScore of the draft (§12)
repair    {attempt, quoteId, barRanges, title, credits, reservationId, execution, sandbox,
           budgetUsd, spentUsd, startedAt, heartbeatAt, stage, fraction, etaSeconds, stopRequested,
           notes: [{at, text}], liveScore: {version, at} | null}      # the agent's notes and its last checked version (§8.6)
rounds    [{round, credits, charged, spentUsd, ending, changes[], doubts[], remaining[]}]   # one per ended round
checks    [{round, counts: {p0, p1, p2}, p0[], p1[], p2[]}]   # what the final check found, for our own study; at most
          # 100 of each level, counts has the real numbers. Never sent to the UI or the chat model (Alan, 2026-12-25)
scoreSoFar {round, musicxmlPath} | null                       # from the last round that fixed something
resume    {round, sessionPath, workspacePath, workspaceBytes, model, promptVersion, conversationTokens} | null
result    {scoreId, musicxmlPath, fullScorePath, bars, parts, charged,
           changes[], doubts[], remaining[]}          # set when done; charged = all rounds
error     {code, detail}
followUp  {id, role, content, timestamp} | null                 # the chat model's end message (§8.8)
```

- **Quotes** live in `pdfImportQuotes/{quoteId}`:
  `{importId, uid, barRanges, bars, circledBars, credits, budgetUsd, rateVersion, createdAt, expiresAt (+30 min)}`.
  `barRanges` are the chosen bars, in the draft's score order; `bars` counts each of them once on every staff that is
  printed (§11).
  A later round's quote adds `round`, `fixBars`, `checkSpots` and `resume` (true when the saved agent can be resumed),
  and its `circledBars` is `fixBars + checkSpots` (§11).
- **The session** gets `activePdfImportId` while an import is choosing or repairing.
- **Chat entries.** Session messages carrying `pdfImportId` are written at create, at Convert and at the end, the same
  way Sing All's `singAllJobId` entries are. Their text is context for the chat model. The chat shows the card once,
  at the first of them.
- **The API view.** `GET /pdf-imports/{id}` returns the UI spec §6.2 shape: the record minus `uid`, paths,
  `fermata`, the quote and reservation ids, the budget and spend, `resume`, the paths in `scoreSoFar`, `checks`, and the result's `changes`/`doubts`/
  `remaining`. The workspace response adds `song.activePdfImportId` and `pdfImportId` on messages (UI spec §6.5).
  `GET /pdf-imports/availability` is in UI spec §6.1.

### 8.2 GCS: `users/{uid}/sessions/{sid}/pdf-imports/{importId}/`

```
source.pdf  review.json  draft.musicxml  draft_gate.json  facts_full.json  pages.json  (written at the reading, §8.4)
round_{round}_check_{version}.musicxml, .pdf   # each version the agent checked, and as the check engraved it
round_{round}_submit_{n}.musicxml   # each file the agent handed in
runs/{attempt}/events.jsonl  looks/{n}.png  submits/{n}.musicxml  validation/{n}.json
runs/{attempt}/session.json.gz  workspace.tar.gz  score_so_far.musicxml   # saved when a round runs out (§8.10)
outcome_{round}.json   # how the round ended, for the API to finish the import from
result.musicxml  full_score.json
```

### 8.3 Status machine

```
POST ─► choosing ──(Convert)──► repairing ──┬──► done
  │      ▲     │                           ├──► failed, stopped     (round 1)
  │      │     │                           │
  │      └─────┼───── next round ◄─────────┘    the budget ran out (any round); or, from round 2,
  │            │                                a stop or a crash (the same round again)
  │            ├─(Cancel)─► cancelled
  │            └─(expiry)─► expired
  └─► refused
```

Terminal statuses: `refused`, `done`, `failed`, `stopped`, `cancelled`, `expired`. A terminal record never changes
again. A round that runs out of budget doesn't end the import: it goes back to `choosing` as the next round (§8.10).

### 8.4 Create (in the API)

```
create_import(session, file, replace):
    feature flag + allowlist, existing auth, owner check, _require_active_credits
    if anything runs in the Song, also with replace: 409 song_busy        # same rule as upload; asked again
                                                                          # after the reading, and in the write
    a PDF whose pages are being chosen, and not replace: 409 song_busy
                                                                          # with replace: it is cancelled only in the
                                                                          # write that opens the new one (§8.8)
    stream to temp; > PDF_MAX_BYTES → 413 pdf_too_large
    not %PDF → 400 not_pdf
    encrypted, > PDF_MAX_PAGES → record status refused with code pdf_encrypted / pdf_too_many_pages
    store source.pdf
    review = fermata.read(pdf)                                   # C1 client (HTTP): 30 s, one retry
        FermataUnavailable → 503 reader_unavailable (no record; the UI asks the user to try again)
        FermataUnreadable  → refused pdf_unreadable
    review.refusal → refused: no vector music on any page → pdf_scanned, else pdf_unreadable
    draft = review.musicxml; parse it with FullScore (§12); fails → refused pdf_unreadable
    facts = long_rests.write_out(split_bars.join(fermata.facts(pdf))) → facts_full.json   # C1, all pages; §9
    gate = validate(draft, pdf, facts).p1 → draft_gate.json       # C6, §9; about 2 s for the largest score (Adam)
        a crash in the check → log it, and go on without it
    counts = musicPages, staffBars, unreadStaffBars from the review → fermata (telemetry)
    questions = questions_from_review(review)  # Fermata's questions only (not `latent`); staves mapped to
                                               # {partId, partName, staff, staffCount}; bars → barIndexes
                                               # a question about no known bar is left out. The gate's problems
                                               # aren't circled (D15)
    staffBars = how many staves the PDF prints in each bar (§11)
    write the record (status choosing, round 1, expiresAt now + 24 h), the card message, session.activePdfImportId
    return the record
```

- Fermata's `why` is sent to the UI, which shows it word for word (UI spec §5.4). Its `ask` and `choices` stay in
  `review.json` for the agent and for debugging. The gate's `detail` text stays in
  `draft_gate.json` the same way.
- **The API image runs the validator** at the reading, so it gets the validator's dependencies (Verovio and the
  facts readers), not only the job image.
- **`pages.json`** says where each bar of the draft is printed: its PDF page, its line, and its box on every staff that
  line shows, from Fermata's reading. The UI gets it with the PDF (`GET …/pages`, `GET …/source.pdf`, UI spec §6.1)
  and draws the circles on the PDF's own pages (D-U7).
- **Same file again:** a choosing import of the same user and Song with the same `sha256` and `copyistRev` is
  returned as is.

**Limiting to the chosen bars:** two functions in `bars.py`, used by the job. The agent gets the whole PDF (D-U9) and
the whole draft: `trim_to_bars` is what the fake repair hands in.

```
trim_to_bars(draft, barRanges):
    draft_subset = the draft's measures in the chosen ranges, in order; when every bar is chosen, the draft as is;
                   the first kept measure of each range gets the clef, key and time signature in force at that point
    return draft_subset                         # its bar i is the i-th chosen bar of the draft

facts_for_bars(facts_full, draft_gate, barRanges):
    when every bar is chosen: facts_full as is
    else the music of the chosen bars only, and every word outside the music (Alan, 2026-12-20):
        the PDF bars that the reading's check lined up with the chosen bars (§9), with any PDF bar the check
            couldn't line up that sits between two of them
        everything printed in a line of music goes with the bar whose span across the line holds it: noteheads,
            stems, beams, signs, lyric syllables and other words; where a PDF line holds chosen and unchosen bars,
            it is cut at the bar line
        words outside the music (a title, credits, footnotes) are in no bar: all of them are kept, whatever is
            chosen
```

### 8.5 Quote and Convert (in the API)

```
quote(import, barRanges):
    import is choosing
    round 1: barRanges = [[first, last], …] in the draft's score order from 1: at least one, ascending, not
             overlapping, within the draft (else 400 bars_invalid)
    from round 2: no barRanges (else 400 bars_invalid): the round carries on with round 1's chosen bars
    counts = bars: the chosen bars, on every staff that is printed; circledBars over the chosen bars (§11)          # this round's circles
    base = BASE_CREDITS + ceil(counts.bars / BARS_PER_CREDIT)                # 20 + 1 for every 20 bars
    from round 2: base = RESUME_BASE_CREDITS (15) if the saved agent can be resumed (§8.10), else BASE_CREDITS;
                  counts.circledBars = fixBars + checkSpots (§11)
    credits = base + ceil(counts.circledBars / CIRCLED_BARS_PER_CREDIT)      # §11; later rounds have their own rate
    budgetUsd = credits × BUDGET_USD_PER_CREDIT
    store pdfImportQuotes/{quoteId}; return it with the user's balance, blocked (credits.start_block), etaSeconds and the rule (base, bars per credit, circled bars per credit)

repair(import, quoteId, credits, title):
    the quote is this import's, unexpired (else 409 quote_expired), and credits == quote.credits (else 409 quote_changed)
    title: trimmed, 1–120 characters (else 400 title_invalid)
           different from what the card showed → the user renamed the Song: title, titleEdited (in guard.write)
    reserve_credits_for_items(uid, [ReservationItem(f"pdf-import-{importId}-{round}", credits,
            billing_components=("pdf_import",), job_kind="pdf_import")],
            guard=ImportStartGuard, reservation_ttl_seconds=3 h)
        guard.read : the import is still choosing (else 409 import_not_choosing); the Song has no other running work
                     (else 409 song_busy); the user has no other repairing import (else 409 repair_active)
        guard.write: status repairing; repair{attempt: round, barRanges, …, budgetUsd: quote.budgetUsd};
                     round 1: chosenBars = quote.barRanges; session.activePdfImportId
    no active paid plan and no Credit Pack credits → 402 free_plan
    insufficient balance → 402 insufficient_credits
    start_job_execution(PDF_IMPORT_JOB, {"PDF_IMPORT_ID": importId})       # §7.2
        failure to start → release, back to choosing with error job_start_failed (§8.8)
    return the record

```

### 8.6 The job (C3)

As built, the job ends by saving its outcome; what follows the agent below runs in the API (C3).

```
main(importId):
    rec = load; if rec.status is terminal: exit 0                   # idempotent on a retry
    heartbeat every 30 s: repair.heartbeatAt, stage, fraction, etaSeconds
    facts = facts_for_bars(facts_full.json, draft_gate.json, rec.chosenBars) # §8.4: no reader call
    if PDF_IMPORT_REPAIR_MODE == fake:
        result = trim_to_bars(draft, rec.chosenBars) after 20 s of fake progress; go to finish
    budget = rec.repair.budgetUsd − rec.repair.spentUsd             # fixed at Convert (§11); spend survives a retry
    sandbox = create_sandbox(ttl = MAX_WALL + 600)
    try:
        round 1: put score.pdf and score_by_fermata.musicxml, both whole, into /workspace/input/
        later rounds: restore the saved agent and its workspace, or start fresh (§8.10)
        outcome = run_agent(sandbox, budget, facts, stop = lambda: rec.repair.stopRequested)
        if the round ran out (§8.8): save_round(sandbox, outcome)              # §8.10, before the sandbox goes
    finally:
        sandbox.delete()
    finish(outcome)                                                  # §8.8
```

**Budget and wrap-up.** The budget comes from the quote (§11): the quoted credits × $0.11, fixed at Convert. The
wrap-up rule below was tested live on 2026-12-19 (§2) and with a fake model in phase 0's harness.
- After each model response, the job adds up the response's token usage times the model's list price. That is
  `spentUsd`, and it is persisted every 30 s.
- **The wrap-up starts** when `budget − spent ≤ WRAPUP_RESERVE` ($0.50), or when one call has already taken spend
  past the budget. From then on, every model request carries a note: stop working, submit the working file as it is,
  and list in `remaining` what is still left to do.
- **The wrap-up call must be a submit:** function calling mode `ANY`, with `submit` the only allowed function.
  - Nothing else in the request changes: every tool stays declared, and the reasoning level stays `high`.
  - The other tools refuse if called ("the budget is nearly used up: submit now").
  - The agent still picks the file and writes its own `changes`, `doubts` and `remaining`.
- **The agent always gets one wrap-up turn,** even when a single call has jumped past the budget. The hard stop (no
  new model call) applies only when `spent ≥ budget` and the wrap-up turn has been given. So spend can pass the
  budget by that one call (§11).
- **The wrap-up call may cost full price.** Both live wrap-up calls missed the prompt cache: $0.29 and $0.32 for
  90–99k tokens, which would be up to about $0.70 at the largest prompts seen (216k tokens). **Accepted (Alan,
  2026-12-19):** the quote doesn't change, only this job's cost. Tune it later; the daily report tracks it (§14).
- **The run also ends** when the wall cap passes, with no wrap-up turn.
- **The candidate** is the last file submitted. If none was submitted, it is the last file `check`ed. If neither
  exists, there is no candidate (§8.8).
- **The agent's last answer is kept in full** in the job's result, for the chat model's message (§8.8):
  - the last submit's `changes`, `doubts` and `remaining`;
  - the last model reply: its text, its tool calls with their arguments, the finish reason and any error. This
    keeps the answer when the wrap-up reply is text, or a submit whose file can't be read;
  - the error and traceback if the run stopped on one.

**Progress for the UI:**
- `stage`: `starting` (before the first model call), `working`, `checking` (inside `check` or `submit`), or `saving`
  (from finish onwards).
- `fraction = min(0.95, max(spent / expected_cost, elapsed / expected_wall))`, where `expected_cost = budgetUsd ÷ 2` (the cost
  fit, §11) and `expected_wall` comes from phase 0's timings.
- `etaSeconds = expected_wall − elapsed`, at least 30 s while working.
- The UI shows these as they are, without its own maths.

**Stop:** `/stop` sets `repair.stopRequested`. The job checks it before each model call and inside long tool calls.
On a stop it ends the run, deletes the sandbox and releases this round's credits. In round 1 the status becomes
`stopped`. From round 2 the import goes back to `choosing` for the same round, as it was when the round started
(§8.10).

### 8.7 Submit gate and `check`

```
validate(file, pdf_subset, facts) → {p0[], p1[], p2[]}         # C6, §9

check(path):  copy out (≤ 5 MB) → validate → return all three lists to the agent; nothing ends
submit(path, changes, doubts, remaining):
    copy out → validate
    p0 non-empty → return it to the agent as errors; the run goes on (while budget lasts)
    else → end the run: finished if `remaining` is empty, else ran out (§8.8)
    either way, the last submit's p0, p1 and p2 are saved in the record's `checks` (§8.1)
```

- **P1 doesn't block** (Alan, 2026-12-25). The check has false alarms: on Stille Nacht it refused a correct score for
  sixteenth-note flags that Fermata's font table lacks. The agent sees the same findings through `check` before it
  submits, and its judgement stands. It isn't asked to accept or dispute them.

### 8.8 Finish (C8)

| Outcome | Score | Credits | Status | Chat message (written by the chat model) |
|---|---|---|---|---|
| passed: a submit passed P0, and its `remaining` is empty | commit | settle this round's quote | `done` | from the result payload: bars, parts, changes, doubts |
| **ran out, partly fixed:** the run ended any other way (budget, wall cap, the agent stopped without a passing submit, or a passing submit still listed `remaining`); the last submit listed `changes`; the candidate passes P0 | **none:** the Song's score doesn't change (Alan, 2026-12-19); the candidate becomes the score so far | settle this round's quote | `choosing`, round + 1 (§8.10) | from the round payload |
| **ran out, nothing fixed:** as above, but no `changes` were listed, the candidate fails P0, or there is no candidate | none; the score so far doesn't change | release | `choosing`, round + 1 (§8.10) | from the round payload, `charged: 0` |
| stopped | none | release this round's | round 1: `stopped`; later: `choosing`, the same round | none (the user did it) |
| the job crashed and its retry crashed too, or it didn't start | none | release (the reservation TTL is the backstop) | `choosing`, the same round, with `error` set (`job_failed` or `job_start_failed`), in every round (Alan, 2026-12-23, UI spec D-U5) | from the failure payload: the error code, that nothing was charged, and that Convert on the card tries again. The chat model explains it and suggests what to do |

- **When the budget runs out** (D4, decided by Alan on 2026-12-19), the import goes back to page choosing as the
  next round. The user sees the same screen, the same card with a reason section, and the same Convert
  (UI spec §2.1).
  - **Charged when the agent fixed something:** the last submit listed `changes` and its file opens (passes P0).
    This rests on the agent's word, by Alan's choice. Nothing is committed to the Song until a round finishes, so a
    user can pay for a round whose file isn't in their Song yet. They can download it (UI spec §5.2).
  - **The next round's circles** are the agent's `remaining` items. Fixes are priced by the staff-bar and checks
    count 1 each, from a base of 15 credits when the agent can be resumed (§11).
  - **Convert resumes the same agent,** with its conversation and working files (§8.10).
  - **The chat payload** is `pdf_import_round_ended`: the round, `charged` this round and in all, the agent's last
    answer (§8.6), the number of circles and the price of the default next round. The chat model says
    that the budget ran out, what was fixed, what's left (circled on the pages), that Convert carries on, and, when
    something was fixed, that the score so far can be downloaded.
  - **What the user sees,** step by step, with the two Obradors test runs as examples: UI spec §2.1.
- **Commit** happens only when a round passes. It goes through `commit_score_file(session_id, uid, path, display_name, extra_files)`, the second half of
  today's `/upload`, moved into one function. It has two callers today (upload and this job), and moving it keeps
  one path that stores, parses and commits.
  - `display_name` is the PDF's file name, ending in `.musicxml`: the import loads the repaired score exactly as if
    the user had uploaded it.
  - **The Song's title and Song Info** follow one rule for every field, the same for an upload and an import (Alan,
    2026-12-25):

    ```
    if the user edited the field before:  keep it
    else:                                 fill it again from the repaired score
          (title: the score's, else the file name; producer: the user's account name)
    ```

    Changing the "Song title" box counts as an edit: Convert then renames the Song at once, as the header does.
  - `extra_files` adds `pdf_import_id`.
- **A new score never stops running work** (Alan, 2026-12-31): the user stops it, or waits for it. PDF, MusicXML and
  demo scores are refused while a take, split, mix, Sing All, conversion or ZIP runs in the Song.
- **Replacing an open import is one write** (PR review, 2026-12-31). An open import may hold a score so far the user
  paid for, so it stays until the new score is safe. The same for a PDF and for MusicXML or MXL:

  ```
  1. read the new file and store it under new names; the old import still works
  2. one database transaction:
       if the old import isn't open any more, isn't `choosing`, or is in another round: 409, nothing changes
       the old import is `cancelled`
       PDF: the new import is created and is the Song's open one
       MusicXML, MXL: the new score is the Song's, and no import is open
  ```
- **A Sing All and an import never share a Song.** Each one's start checks for the other inside its own reservation
  transaction, a retry too, so the one that loses holds no credits. Chat tools that sing or change the score, and the
  solfège settings, are refused with `pdf_import_open` while an import is open.
- **Commit check:** Convert writes down the Song's score id and version (`repair.replaces`). The commit's transaction
  refuses when they have changed, or when the import is no longer the Song's open one. The import then fails, and its
  credits go back.
- **The score and the charge are one write** (Alan, 2026-12-31). File storage and the database share no transaction, so
  the files come first and nobody sees them until the database points at them:

  ```
  1. store the score's files, in a new folder
  2. ask the chat model for its message (it is shown the score that is about to go in)
  3. one database transaction:
       the Song's record points at the new score (title, Song Info and an empty player with it)
       the credits are charged
       the import is `done`, with its result
       the message joins the chat
  ```

  | What goes wrong | Result |
  | --- | --- |
  | 1 fails, or 3 is refused (the Song's score changed, or the record can't be stored) | `failed`, nothing charged |
  | 3 never reaches the database | nothing changed; the next try does all of it again |
  | 3 is written, but its answer is lost | the next try finds the import `done` and stops |
- **`FullScore`:** the job writes `full_score.json` beside the score before the transaction (§12).
- **The chat message.** Per the rule that code never writes chat text, the job hands a payload
  (`pdf_import_result` or `pdf_import_failed`) to the chat model through the existing message-only follow-up
  (`_decide_message_only_followup_with_llm`). The model's reply is appended to the session as an assistant message.
  On success (Alan, 2026-12-25) the message:
  1. sums up what was fixed;
  2. says the agent's `doubts`, if any, for the user to compare with their PDF;
  3. asks whether to Sing All, or which part and verse to sing first.
- **Order of the final writes:** the score's files (on success) → the chat model's message (30 s timeout, one retry) →
  **one** write that sets the terminal status (or the next round's `choosing` state), `result` or `error`, and
  `followUp` (`null` if the model failed). On success the same write puts the score into the Song.
  So the UI's first terminal poll already holds the message (UI spec §6.3).
- **No email** (Alan, 2026-12-29). An open tab chimes instead (UI spec §5.3).

- **While an import is open, the Song has no score** (Alan, 2026-12-23, UI spec D-U3). After Replace, the old score stays
  stored until the commit, but a chat turn gets no score summary and no score tools, only a note that a PDF import is
  open. Without this, "sing the soprano" would sing the score being replaced, and its job would make Convert `song_busy`.

### 8.9 Expiry, cancel and stuck jobs

- **Cancel** (`DELETE` while choosing): status `cancelled`. The files are out of the user's reach at once, and
  deleted 30 days later (Alan, 2026-12-30). Clear `activePdfImportId`. From round 2, the UI first reminds the user to download
  the score so far (UI spec §5.2).
- **Expiry:** a choosing import older than 24 h is marked `expired`; its files are deleted 30 days later. This happens lazily
  on `GET`, and in the daily cleanup that already sweeps old jobs.
- **Later rounds** expire 7 days after the last round ended, the same way, with the saved agent and the score so
  far.
- **Stuck jobs:** a repairing import whose `heartbeatAt` is more than 10 min old. With an `outcomeAt`, the repair is done
  and only the API was missing: the clean-up finishes it as usual. Without one, it is handled as a crash (§8.8) and the
  credits are released, by the clean-up or by the user's next `GET`.
- **The clean-up** is `POST /internal/pdf-imports/sweep`, by hand for now, later every 10 minutes. It also expires choices and deletes files that are
  due.

### 8.10 Rounds: saving and resuming the agent

**Why resume.** The agent's state is its conversation (what it learnt from the PDF) and its working files: scripts
such as `extract_notes.py`, the vector data it pulled out, the working MusicXML. A fresh agent would read the PDF
again: in the Obradors v2.5 run, $1.15 of $1.46 went on that before the first fix was written. The sandbox can't
wait for the user (about $0.21 an hour, and a Job runs at most 2 hours), so each round has its own sandbox, and the
state goes through storage.

```
save_round(sandbox, outcome):                                    # in the job, when a round runs out (§8.8)
    if the round fixed something:
        scoreSoFar = the candidate → score_so_far.musicxml; the UI draws it with OSMD (UI spec §5.5). It holds
                     only the chosen bars, counted from 1
    items = the last submit's `remaining`; with no submit, the `remaining` of the last submit call the model made
            (§8.6); with none at all, the round's circles stay as they were
    the validator's findings add no circles: they are saved in `checks` (Alan, 2026-12-25)
    questions = one circle per item, with its bars in score order (barIndexes) and staves; the UI places it on
                OSMD's drawing of the score so far; while no round has fixed anything, on Fermata's whole draft,
                with the result's bar i mapped back to the i-th chosen bar; an item with no bar → the title
                area
    fixBars, checkSpots = the items' counts (§11): fix items' staff-bars, each counted once; 1 for a fix with no
                bar or a check
    save the agent: the ADK session's events (thought signatures included) → session.json.gz
                    a tar of /workspace, copied out in 1 MB chunks (≤ PDF_IMPORT_RESUME_MAX_BYTES) → workspace.tar.gz
    write: status choosing, round + 1, questions, scoreSoFar, resume, rounds += this round,
           expiresAt now + 7 days, followUp

start of round N ≥ 2 (in the job):
    if resume is usable (both files there, the same model and prompt version, conversationTokens ≤ PDF_IMPORT_RESUME_MAX_TOKENS):
        new sandbox; put workspace.tar.gz and unpack it into /workspace
        load the ADK session; add one user turn, the round-start note: a new round with a budget of $X; the
            wrap-up is over, carry on; the user saw these spots circled and chose to fix them: …; same goal and rules
        spend and the wrap-up start again from zero against this round's budget
    else (fresh start; telemetry says why):
        new sandbox; put score.pdf and score_so_far.musicxml (Fermata's draft if no round fixed anything);
        the prompt plus a paragraph listing the items left
```

- **The bars stay the same** in every round: the bars chosen in round 1. The picker locks its ticks (UI spec §5.3).
- **A stop or a crash from round 2** puts back the state saved at the end of the round before: the score so far,
  the circles and the saved agent. Nothing from the stopped round is kept.
- **The cost of resuming:** the first call reads the saved conversation without the cache, at $3 per million
  tokens. The conversation grows with the round's spend, so this is about $0.49 after a $3.00 round and $0.74 after
  Obradors' $4.80 (§11). b1p5v25's 99k-token wrap-up call cost $0.32. Later calls hit the cache again.
- **The conversation grows each round.** Past `PDF_IMPORT_RESUME_MAX_TOKENS` the next round starts fresh.
- **Untested:** reloading a Gemini conversation, thought signatures included, in a new process. B0 tests it, with
  Alan's go-ahead for the LLM spend: Obradors at $1.50, save, then resume with another $1.50. It checks that the
  first resumed call is accepted, that the agent carries on from its files without reading the PDF again, the cost
  of that call, and the size of `workspace.tar.gz`.

## 9. Validator (C6)

Built from the harness, keeping Alan's decisions in `VALIDATION_CHECKS.md`:

| Category | Checks | Effect |
|---|---|---|
| **P0**, can't read or can't validate | G1 well-formed XML; G2 music21 reads it; E4 Verovio draws as many bars as the file has; the check itself crashing | blocks the file |
| **P1**, doesn't match the PDF | E1 bars; E2 lyric lines; E3 other words; E5 every music-font sign; E6 noteheads; E7 stems and beams | shown to the agent by `check`; saved in the record's `checks`; doesn't block (Alan, 2026-12-25). In Fermata's draft they aren't circled (D15) |
| **P2**, a warning | G6 a voice longer than the time signature; G7 no voice fills a bar (first and last bar aside); E8+E9 lines and curves; flags drawn as beams, or beams as flags, on notes of the same length | shown to the agent by `check`; saved in the record's `checks`; doesn't block |

- **Nothing is compared with Fermata's draft.**
- **Each problem is returned as data:** `{category, bars, staves, page, detail}`. `category` is the check: `bars`
  (E1), `lyrics` (E2), `words` (E3), `signs` (E5), `notes` (E6) or `stems` (E7). `bars` counts from 1 in score
  order, like the agent's items, not by the file's own bar numbers: Fermata's Obradors draft numbers its first bar
  "0". A lyric line that differs names only the bars whose printed syllables aren't the file's, or the whole line
  when no single bar differs (Alan, 2026-12-26); a word missing from the file names none.
  `detail` is for the agent and the logs only; the user never sees it (UI spec §5.4).
- **The engraving** is made by Verovio with the PDF's own line breaks, so layout never counts. A score of one line
  stays on one line.
- **A flag and a beam are the same note length** (Alan, 2026-12-26). Fermata's draft beams notes that the PDF prints
  with separate flags. That was a wrong circle on almost every bar of the Chinese hymn. So the check counts the tails
  on each stem, and Fermata's code stays as it is:

  ```
  tails of a stem = the beam lines it meets + its flag's strokes      # eighth 1, 16th 2, …

  same tails on every note column of the staff-bar → no `signs` or `stems` problem for its flags and beams;
                                                     the bar goes into one P2 finding, `flags`
  different tails, or a flag on no stem            → a P1 problem, as before
  ```

  `flags` is one line for the whole score ("the PDF prints separate flags where the file has beams, on notes of the
  same length: staff 1 measures 2-3, 6-7, …"), first among the warnings, so the agent can still match the PDF. A
  second line covers the other direction.
- **A printed long rest counts as its number of bars** (Alan, 2026-12-26). The PDF prints several bars of rest as one
  sign with a number; Fermata's draft holds that many bars. So the PDF's facts are written out the same way before
  anything uses them. The rule for what is a long rest is the reader's own: on every staff of the line, a thick bar
  along the middle line, or old-style rests that add up to the number, with a number centred on it.
- **Bars are matched by counting barlines, never by their number of notes** (Alan, 2026-12-27). Matching by note
  counts paired PDF bar 26 of the Matthews score with bar 38 of the draft, and circled twelve correct bars whole.

  ```
  same number of bars on both sides → PDF bar k is the file's bar k, whatever notes are in them
  different numbers                 → a bar is missing or extra; the notes themselves (their places on the staff)
                                      say which one, the order kept → a `bars` problem that names it
  ```

  - **A bar ends at a barline, not where its line ends.** A line that ends with no barline ends inside a bar, and
    the next line goes on with it up to its first barline. The PDF's facts are put together that way before anything
    uses them, so the chosen bars and the repair get the whole bar too. The rule is the reader's own; a line that
    opens with a time signature starts a bar. An accidental printed again after the break isn't a second one.
  - **A signature printed after a line's last barline** (a warning of the next line's) is not compared as that bar.

**Must be done before launch (phase B0):**
1. Fix the crash on Matthews (an index error in `beam_counts`). A crash is P0, so today a correct file fails.
2. Judge the remaining held-out alarms: Stainer (stems), Gonzaga and Mouton (signs), Tosti, Ingalls, Burleigh, and
   Adam's reference file. Each one is either a fixed rule (fixed for both sides alike, never per score) or a
   reference that differs from the PDF.
3. Make the 30 reference files (10 tuned plus 20 held out) a regression suite: every reference must pass against its
   own PDF, and the seeded errors must be caught (§15). The reference files are for testing the validator only, and
   are never given to the agent.
4. Known false alarm that can't be fixed: a mark MusicXML can't hold (Sullivan's footnote pointer, Palestrina's range
   sign). Those are E8+E9, which is P2, so they don't block.
5. **A selection that is part of the score** (D-U9). The check compares only the PDF bars lined up with the chosen
   bars (`facts_for_bars`, §8.4).
   - The first chosen bar may not print a time signature, but the agent's file carries one. The validator must not
     count, as "in the file but not printed", the clef, key and time signature in force at the first kept bar.
   - Only the chosen bars' music is checked (Alan, 2026-12-20). Lyric lines and other words in the music are
     compared bar by bar where a PDF line is cut, not as a whole line.
   - Words outside the music (a title, credits, footnotes) are always checked, all of them, whatever is chosen
     (Alan, 2026-12-20).
   - Extra bars are a warning, but a file that still holds the whole score is refused (P0), by a count of its bars
     ([selected pages spec](sig-246-selected-pages-spec.md), §5).

Speed: about 2 s for the largest score (Adam), locally.

## 10. Credits (C7)

This is the fixed-amount pattern from the Song ZIP export, unchanged from the SIG-244 draft §4.5:
- **Reserve** on Convert (§8.5), with job kind and billing component `pdf_import`.
- **Settle** with `settle_fixed_reservation`, a thin public wrapper over `_settle_reservation_credits`
  (`at_most_estimate=True`), like `settle_mixes_reservation`. Wrap it; don't copy it.
- **Each round** is its own reservation, `pdf-import-{importId}-{round}`.
- **Release** on failure or stop, and when a round fixed nothing.
- **Settle** a round that fixed something, as for `done`, though its file isn't committed yet (D4).
- **Reservation TTL:** 3 h, which outlasts the 2 h task timeout plus start-up and one retry.
- **Billing history label:** "Score import (PDF)".
- **Idempotent:** a terminal import, or an ended round, never touches credits again.

## 11. Pricing and the agent's budget

Decided by Alan on 2026-12-29 (D1). The quote is fixed at Convert. It never changes during the repair, and there is no
refund: that idea is postponed until after launch
([sig-246-credit-refund-draft.md](sig-246-credit-refund-draft.md)).

```
credits   = BASE_CREDITS + ceil(bars / BARS_PER_CREDIT) + ceil(circledBars / CIRCLED_BARS_PER_CREDIT)
          # 20 + 1 for every 20 bars + 1 for each circled bar
budgetUsd = credits × BUDGET_USD_PER_CREDIT                              # $0.11 of model spend per credit
```

- **Bars** are the chosen bars, each counted once on every staff the PDF prints there. A staff that a line leaves out
  doesn't count. The agent checks every bar of every staff, and a bar of a six-part motet is six times the work of a
  bar of a melody. Bar numbers alone would price both the same.
- **Circled bars** are the bars Fermata itself doubts: the ones it couldn't read, and the ones it read but isn't sure of
  (such as "a stem no head hangs from"). Each chosen bar on each staff inside a red circle counts once, however many
  circles it is in; a circle's bars outside the chosen bars don't count.
  - This is the number the card shows, so users can check their price.
- **What the gate finds in the draft** (words, signs, stems, missing bars) is neither circled nor priced (Alan,
  2026-12-29). It has false alarms, and its circles didn't follow the cost. The agent still
  gets these findings from its own check of the draft and of its file, `engrave_check` (§8.6). At the reading, the gate
  still matches the draft's bars to the PDF's (§8.4).
- **The card says:** "20 credits, plus 1 for every 20 bars and 1 for each circled bar. A bar counts once on each staff."
- **There is no separate minimum.** The smallest quote is 21 credits, with a $2.31 budget. A hidden minimum budget was
  considered and dropped (Alan, 2026-12-27): the fixed cost of a repair belongs in the quote.

**What the values are based on:**

| Input | Value | Source |
|---|---|---|
| Repairs | 21 real ones on 11 scores | phase 0 (b10, b5, b2e) and four local repairs of 25 and 26 December |
| Cost | model spend at the prices from 12 January 2027 ($3.75 per 1M new input tokens, $0.15 cached, $15 output) + $0.07 for the sandbox and the job | used from launch, with no switch-over date in the code |
| Credit value | $0.130 | Average net revenue per paid credit: Alan's 14 Nov figure, £0.10278 at $1.26/£. It is a floor: Solo lists at $0.233 a credit. |
| Target | 100% profit on average | Alan, 2026-12-27 |
| Budget per credit | $0.11 | room for hard runs |

**The price before and now,** over the 21 repairs. "Before" is 20 + 1 for every 5 bar numbers + 1 for every 3 circled
bars, with the gate's problems circled too (2026-12-27):

| | Before | Now |
|---|---|---|
| Profit, average | 113% | 137% |
| Profit, lowest | 15% | 48% |
| Repairs that would reach the wrap-up ($0.50 left, §8.6) | 1 (Adam's $5.54 run) | 0 |

**14 of the repairs at these values** (the latest run of each phase 0 score, and the four local ones):

| Score | Bars | Circled bars | Credits | Revenue | Cost | Budget | Budget left | Profit |
|---|---|---|---|---|---|---|---|---|
| Liu, local repair | 48 | 3 | 26 | $3.38 | $1.25 | $2.86 | $1.68 | 170% |
| Stille Nacht, local repair 1 | 24 | 15 | 37 | $4.81 | $1.59 | $4.07 | $2.55 | 202% |
| Stille Nacht, local repair 2 | 24 | 15 | 37 | $4.81 | $1.33 | $4.07 | $2.81 | 262% |
| Stille Nacht, local repair 3 | 24 | 15 | 37 | $4.81 | $1.19 | $4.07 | $2.95 | 303% |
| Ave de Fátima | 18 | 2 | 23 | $2.99 | $1.55 | $2.53 | $1.05 | 93% |
| Aoi kotori | 116 | 12 | 38 | $4.94 | $1.63 | $4.18 | $2.62 | 203% |
| Vásquez | 208 | 18 | 49 | $6.37 | $2.20 | $5.39 | $3.26 | 190% |
| Adam | 165 | 40 | 69 | $8.97 | $4.74 | $7.59 | $2.92 | 89% |
| Sullivan | 268 | 1 | 35 | $4.55 | $1.89 | $3.85 | $2.03 | 141% |
| Weelkes | 444 | 1 | 44 | $5.72 | $1.57 | $4.84 | $3.34 | 265% |
| Kapsperger | 90 | 10 | 35 | $4.55 | $2.04 | $3.85 | $1.88 | 123% |
| Liu | 48 | 3 | 26 | $3.38 | $2.18 | $2.86 | $0.75 | 55% |
| Obradors | 65 | 35 | 59 | $7.67 | $3.41 | $6.49 | $3.15 | 125% |
| Fauré | 228 | 0 | 32 | $4.16 | $2.81 | $3.52 | $0.78 | 48% |
| **All 14** | | | **547** | **$71.11** | $29.38 | | | **142%** |

- **None of the 21 repairs would have reached the wrap-up** ($0.50 left, §8.6). "Budget left" counts model spend only.
- **A false alarm costs the user** one credit and shows a wrong circle.
- **Revenue covers the whole budget.** At the smallest quote, 21 credits earn $2.73, against $2.31 of budget and $0.07.
  - A job can pass its budget by its last calls (§8.6): a dear call that jumps past the reserve, then a wrap-up call at
    full price. On the smallest quotes that could lose up to about $0.50. No recorded repair came near it.
- **Priced on list cost, not on what the GFS credits pay** (SIG-244 D7). Then a model change, or the end of the
  credits, doesn't break the margin.
- **The values depend on each other.** If the credit value, the model's price or what is circled changes, work them
  all out again. Every change gets a new `rateVersion`, which the quote and the events carry.
- **What isn't measured yet:**
  - **Long scores.** None over 76 bar numbers has been repaired, so their price is an extrapolation: 101 credits for
    Toro Nagashi (332 bar numbers, 1,212 bars on its staves, 20 circled) and 267 for Yu Jia Ao (117 bar numbers, 621
    bars, 215 circled).
  - **The current agent on most scores.** Ten of the 14 repairs are from phase 0, and none ran since the check was
    fixed on 2026-12-26 and 27. Fewer false circles may make a repair cheaper.
- **The daily report watches** (§14):
  - the margin per import;
  - the cost per usable score;
  - the share of jobs that reach the wrap-up.

**Later rounds** (Alan, 2026-12-19 and 2026-12-20; D14). Each item the agent leaves says whether it is a known
error (`fix`) or a part it hasn't checked against the PDF yet (`check`) (C4). Only fixes are counted by the bar, and
a round that resumes the saved agent starts from a lower base, because the PDF has already been read:

```
fixBars    = the staff-bars that fix items name, each counted once
             + 1 for each fix item with no bar (a missing subtitle, the bar numbering)
checkSpots = 1 for each check item, whatever bars it names
base       = RESUME_BASE_CREDITS (15) when the saved agent can be resumed (§8.10)
             BASE_CREDITS (20) when it can't: a fresh agent reads the PDF again
credits    = base + ceil((fixBars + checkSpots) / 3)                             # 15 + 1 for every 3
budgetUsd  = credits × BUDGET_USD_PER_CREDIT
```

- **There is no cap** (Alan, 2026-12-20). A later round can cost more than round 1 when more is left to fix.
- **Why a check counts 1:** one engrave check compares the whole file with the PDF sign by sign, however many bars
  it covers. A fix costs work in each bar. A fix to the whole score (the bar numbering, the credits) is one edit.
- **Whether the agent can be resumed** is known at the quote: the saved files are there, the model and prompt version
  are the current ones, and the conversation is within `PDF_IMPORT_RESUME_MAX_TOKENS`. If the restore then fails in
  the job, a fresh agent works on the 15-base budget. It reaches the wrap-up sooner, and the round is free if it
  fixes nothing.
- **Not refitted on 2026-12-27 or 2026-12-29.** Later rounds aren't built yet. Before they are, set the 15 and the 1
  for every 3 again (round 1 now charges 1 for each circled bar), and decide whether a fresh agent also pays for
  length, as in round 1.

**How 15 was set** (2026-12-20, at $3.00 per 1M new input tokens, $0.10 of budget per credit, and a round 1 price of
25 + 1 for every 3 circled bars). Round 1's base paid for a fixed cost of $1.27, mostly reading the PDF before the
first fix: in the runs where the agent wrote its fixes at the end, 60–70% of the spend came before the first write.
A resumed round doesn't read the PDF again. Its fixed cost is the first call, which reads the saved conversation
without the cache, plus the final check and submit:

| Input | Value | Source |
|---|---|---|
| Conversation size | 17k tokens + 46k per $1 spent | fit over all 785 calls of the 19 phase 0 runs (b10, b5, b2e, b1p5, b1p5v25). b1p5v25 ended at 99k tokens after $1.46; Adam (b5) at 215k after $4.29 |
| The first resumed call | conversation × $3.00 per 1M tokens, plus about $0.03 of output | Gemini list price, no cache |
| Final check and submit | $0.15 median, $0.33 at the 75th percentile | spend after the last write to the working file, 18 runs |

A round that runs out has spent its budget, so its conversation size follows from round 1's price:

| Round 1 | Conversation | First resumed call | Fixed cost of the resumed round |
|---|---|---|---|
| 25 cr ($2.50), the smallest | 132k | $0.43 | $0.58 |
| 35 cr ($3.50) | 178k | $0.56 | $0.71 |
| 44 cr ($4.40), Obradors | 219k | $0.69 | $0.84 |
| at the 400k cap | 400k | $1.23 | $1.38 |
| 86 cr ($8.60), Adam | 413k, over the cap | – | starts fresh, from 25 |

- **Same method as round 1:** the budget is 2× the fixed cost. Over the 9 phase 0 scores that would
  resume (Adam would start fresh), the mean fixed cost is $0.76, so the base budget is $1.52, or 15 credits ($1.50).
- **$1.50 covers the fixed cost alone of each of them,** and of a conversation at the 400k cap ($1.38).
- **The rate per circled bar was round 1's at the time,** 1 credit for every 3. Each call in a resumed round reads the whole
  conversation from the cache ($0.15 per 1M tokens), so it costs about $0.01–0.03 more than an average call of
  round 1. B0's resume test measures this; if it matters, later rounds get their own rate, with a new `rateVersion`.

**The Obradors tests** (UI spec §2.1), as if round 1 had been quoted 44 credits. The counts below still include the
final check's problems, which are no longer circled or priced (Alan, 2026-12-25):
- **After the v2.5 run: 17 credits.** The agent's 3 items left were checks (a final check of every bar, the piano's
  slurs and tuplet brackets, the trill lines and hairpins), and the gate found 1 problem, the notes of bar 20 on
  staff 3 (a clef change placed late): 15 + ceil((1 + 3) / 3). Its $1.70 budget leaves about $0.51 after the first
  call ($0.69) and before the wrap-up reserve ($0.50), for the engrave check, the bar 20 clef and the submit.
- **After the v2.4 run: about 36 credits.** Its 8 items were all fixes. The bar numbering and the credits have no
  bar (2); the vocal beams, lyrics, trill and hairpins name 13 staff-bars; the piano arpeggios and the bars 11–12
  and 21–22 name 44. The gate found 74 problems on the file, which was Fermata's draft: most fall on staff-bars the
  agent named; two lyric lines add bars 8 and 14 on the voice, and the missing words (subtitle, "OpenScore (CC0)")
  add 1: 15 + ceil((59 + 2 + 1) / 3) = 36. Round 1 fixed nothing in that run, so it wasn't charged.

## 12. FullScore: the full-detail parsed score (C9)

### 12.1 Why

`parse_score` (`src/api/score.py`, via `src/musicxml/parser.py`) builds what synthesis needs:

- **`NoteEvent`:** pitch, duration, lyric, syllabic, tie, voice, staff, measure;
- **`TempoEvent`:** bpm;
- the title.

It drops:
- **marks:** dynamics, hairpins, slurs, articulations, fermatas, breath marks and ornaments;
- **text:** text directions (*cresc.*, *rit.*, "Solo"), tempo text, credits beyond the title, part abbreviations;
- **structure:** repeats and endings as written, octave lines, rehearsal marks, and layout hints.

A PDF import transcribes all of that, and phase 0 checks it against the page, so a lossy parse would throw the work
away. The performance planner (another Linear story) needs the same detail.

### 12.2 What it holds (schema version 1)

```
FullScore
  schema_version, source_sha256
  meta        title, subtitle, composer, lyricist, arranger, rights, credits[{text, page, kind}]
  parts[]     id, name, abbreviation, name_hidden, instrument{name, midi_program}, staves
  measures[]  index (written order), number (printed), implicit, new_system, new_page
              attributes[]   {staff, clef, key{fifths, mode}, time{beats, beat_type, symbol}, transpose}
              barlines       {left, right, repeat{direction, times}, ending{numbers, type}}
              directions[]   {part, staff, offset, placement, kind, …}
                  kind: dynamic{value} | wedge{type, id} | words{text, style} |
                        metronome{unit, dots, per_minute} | tempo_text{text} | rehearsal{text} |
                        segno | coda | octave_shift{size, type, id} | pedal{type}
              events[]       {part, staff, voice, offset, duration (fractions of a quarter), kind: note|rest|chord_member,
                              pitch{step, alter, octave, accidental}, type, dots, tuplet{actual, normal},
                              grace, cue, hidden, tie{start, stop},
                              slurs[{number, type, placement}], articulations[], ornaments[],
                              fermata, breath, technical[], notehead, stem, beams[],
                              lyrics[{verse, name, text, syllabic, extend, elision}]}
  spanners    resolved start/stop pairs for slurs, wedges, ties and octave shifts, by event reference
```

- **Parsed with lxml straight from MusicXML.** Not music21, which normalises some markings away and is slow.
- `full_score_from_musicxml(path) → FullScore`, and `FullScore.to_json()`, which is stable and versioned.
- **Hidden notation** (`print-object="no"`) is kept and flagged, matching `hidden_notation.py`.
- **Lossless for music and text:** MusicXML → FullScore → (its facts) must equal MusicXML → (its facts) on every
  test file. Layout, fonts and positions are kept only as hints (`new_system`, `new_page`), so the "lossless" claim
  covers music and text, not engraving.

### 12.3 Use in this feature

- **At create:** title, composer, lyricist and parts for the card come from the FullScore of Fermata's draft
  (`draft` on the record).
- **At finish:** the result's bars, parts and verses for the chat payload, and `full_score.json` stored beside the
  committed score.
- **Existing behaviour doesn't change.** Synthesis and the planner still read `parse_score` as today.

### 12.4 Moving the existing code onto it (separate stories)

| Step | What changes | Touches |
|---|---|---|
| 1 | `parse_score` builds its `NoteEvent`s from FullScore, so there is one parser. Golden tests compare the old and new output, byte for byte, on the test corpus first. | `src/musicxml/parser.py`, `src/api/score.py` |
| 2 | Consumers that need more than notes read FullScore directly | by `["notes"]` reads: `voice_parts.py` (41), `preprocess_sheet.py` (31), `synthesize.py` (5), `sing_all.py` (4), `syllable_alignment.py` (4), `pipeline.py` (3), `orchestrator.py`, `sing_all_estimate.py`, `preprocess_chooser.py`, `mcp/handlers.py`, `preprocess_evidence.py`; and `birthday_name.py`, `solfege.py`, `sing_all_runner.py` by parser calls |
| 3 | Synthesis uses dynamics, hairpins, breath marks, fermatas and tempo text | synthesis and the performance planner (its own story) |

- **Risk:** step 1 sits on the path every take uses. It needs a byte-for-byte equality test of `NoteEvent` output
  on all fixtures before it switches.
- **Why it's split out:** this feature only adds FullScore, and the change to what synthesis reads is a story of its
  own.

## 13. Limits and safety

| Limit | Value |
|---|---|
| `PDF_MAX_BYTES` | 20 MB |
| `PDF_MAX_PAGES` (read) | 40 (a concert programme may be long) |
| Pages repaired | the whole PDF, up to `PDF_MAX_PAGES` (D-U9). No cap on chosen pages (D17) |
| Active imports per Song | 1. One repairing import per user, like Sing All. |
| Choosing import lifetime | 24 h in round 1; 7 days after the last round ended from round 2 (§8.9); its files are deleted 30 days after that |
| Saved agent | the workspace ≤ `PDF_IMPORT_RESUME_MAX_BYTES`, the conversation ≤ `PDF_IMPORT_RESUME_MAX_TOKENS`; past either, the next round starts fresh |
| Source PDF after `done` | D8 |

- **The PDF is untrusted.** Fermata parses it in its own service (C1). That service has no permissions and stores no
  files. It caps the request body, ends a read at 25 s, and runs under a memory limit. A crash costs one instance,
  which Cloud Run replaces.
- **The agent's code is untrusted.** It runs only in the sandbox: gVisor, no internet, no credentials, a
  per-command timeout and a TTL.
- **Only two kinds of file** leave the sandbox (PNG for `look`, MusicXML for `check`/`submit`). Both are
  size-checked and parsed as untrusted.
- **Text printed in the PDF** can reach the model. It can at most spoil that one repair: the tools are fixed, and
  its file is only ever parsed as a score.
- **Copyright:** an uploaded PDF is the user's material, handled like an uploaded MusicXML file.

## 14. Telemetry and daily report

As built: [logs and data](sig-246-logs-and-data.md), which replaces the list of events below.

**Events** (one log line each, prefixed `pdf_import_`):
- `created{pages, music_pages, questions, read_ms, producer}`, `refused{code, producer}`;
- `quoted{bars, circled_bars, credits, budget_usd}`, `repair_started{credits, budget_usd, model}`;
- `submit{n, p0, p1, p2}`, `check{n, p0, p1, p2}`;
- `done{charged, spent_usd, budget_usd, wrapped_up, sandbox_s, wall_s, model_calls, tokens, changes, doubts, remaining, p0, p1, p2}`;
- `round_ended{round, fixed, charged, changes, items_left, circled_bars, next_credits}`;
- `round_started{round, start: resume|fresh, reason, conversation_tokens, workspace_bytes, first_call_usd}`;
- `failed{reason, spent_usd}`, `stopped{spent_usd}`, `cancelled`, `expired`.

Every event also carries `copyistRev`, `rateVersion`, the sandbox image tag and the job execution.

**The daily report** (the 05:00 preprocess v2 report) gets a "PDF import" section, test accounts excluded:
- created, refused by code and by producer;
- quoted, Convert, done, failed, stopped;
- rounds that ran out (partly fixed and nothing fixed); imports by number of rounds; the credits from later rounds;
- imports cancelled or expired after a charged round, and whether the score so far was downloaded;
- resumed and fresh starts, and the cost of the first resumed call;
- credits charged; model, sandbox and job cost; wall time p50/p90;
- **cost per usable score** = all repair spend (failed included) ÷ `done`;
- **margin per import** = credits × $0.130 ÷ (model + sandbox + job cost), by circled-bar band and by page count;
- the share of jobs that reached the wrap-up;
- the wrap-up call's cost and cached tokens, and the spend over budget, to tune the forced submit later (§8.6);
- P1 and P2 findings per done import (from `checks`);
- sandbox create failures, as a count and a rate (the custom container sandbox is Preview, §6.3);
- re-uploads or chat edits of that Song within 24 h, as a proxy for "still wrong".

## 15. Tests

- **Fermata client:**
  - parsing the `/read` JSON for a scan refusal, an unreadable refusal and a normal read;
  - the counts: pages with music, staff-bars and unread staff-bars;
  - the question mapping: staff names, printed bars and score-order bar indexes;
- **The reading:** only Fermata's questions are circled, never the gate's problems; a question about no known bar is
  left out; a crash in the check doesn't stop the import;
  - the retry, and the split between unavailable and unreadable.
- **Reader service** (Rust tests in `services/fermata-reader`):
  - a golden read of two corpus PDFs;
  - the body cap, `not_pdf` and a refusal;
  - the timeout exit.
- **`trim_to_bars` and `facts_for_bars`:** every bar chosen gives the draft and the facts as they are; a pickup; the
  attributes carried into the first kept bar of each range; two ranges; a range whose first bar the check couldn't
  line up; a PDF line holding chosen and unchosen bars, cut at the bar line (notes, signs, lyrics, words); words
  outside the music always kept.
- **Quote:**
  - circled bars: a `part` question counts every bar of its line, on the staff in doubt;
  - a circle partly inside the chosen bars counts only its chosen bars;
  - bars: each once on every staff that is printed, so a line that leaves staves out counts fewer;
  - the base, the bars and the two roundings up;
  - `budgetUsd = credits × 0.11`;
  - an empty selection, overlapping or out-of-range bars, bars sent from round 2, expiry, `quote_changed`.
- **Rounds:**
  - the two endings when a round runs out: settle when the last submit listed changes and its file passes P0,
    release when not; nothing committed either way;
  - the next round's circles: items with score-order bar indexes, for the score so far, and for the whole draft
    after a round that fixed nothing (mapped back from the trimmed draft); an item with no bar; "all"; overlaps counted once; no items at all, so the circles stay;
  - the quote from round 2: no bars sent; fix items counted by the staff-bar, each once; a check or a fix with
    no bar counted 1; base 15 when the agent can be resumed, 20 when it can't;
  - the final check's findings: saved in `checks`, not circled, not in the API or the chat payload;
  - resume with a fake model: the session saved and loaded with its thought signatures, the workspace restored, the
    round-start note added once, spend and the wrap-up reset; the fresh start when the files are missing, the model
    or prompt changed, or the token or size cap is passed;
  - a stop and a crash in round 2: back to the state at the end of round 1;
  - expiry after 7 days, and cancel, both deleting the saved agent and the score so far;
  - the score-so-far download only after a charged round.
- **Status machine and credits:** reserve, then settle on success; release on failure, stop and replace; an
  idempotent job retry; spend carried over on a retry; insufficient credits. These follow the Song ZIP tests.
- **Validator regression suite:** the 30 reference files, each against its own PDF, must pass (P0 and P1 empty).
  The seeded-error files must be caught as P1 or P2, as listed in the held-out report.
- **Agent, with a fake model and a fake sandbox:**
  - a submit that passes;
  - a failed submit, then fixed;
  - the wrap-up at the reserve: the request keeps every tool and the reasoning level, and forces `submit`;
  - one call jumping past the budget still gets its wrap-up turn, then the hard stop;
  - a text reply at the wrap-up: the text is kept in full, and the last `check`ed file is the candidate;
  - a model API error: the error and traceback are kept, and the last `check`ed file is the candidate;
  - a wrap-up submit whose file can't be read: its arguments (`remaining`) are kept, then the hard stop;
  - phase 0's `harness/test_wrapup.py` covers the five cases above and can be the model for these tests;
  - a submit with P1 findings only: finished, committed and charged, with the findings saved;
  - a stop mid-run;
  - the sandbox always deleted, including after an exception.
- **Sandbox runner contract (live, no model):** create a sandbox from the dev template; run one `/exec`, `/put` and
  `/get` round trip, including a file over 1 MB in chunks; then delete the sandbox. This runs before each deploy of the
  job, because the runner protocol is undocumented and in Preview. It uses no LLM, but it does create a cloud sandbox.
- **Conformance (opt-in, live):** one tiny task per allowed adapter against the dev template. It must call `run`,
  `look`, `check` and `submit`; the image must reach the model; usage must be counted; the reasoning level must
  apply. Live runs use real LLM spend, so each run needs Alan's go-ahead.
- **API contract:** a test of the response shapes against the UI spec's TypeScript types (a JSON schema exported
  from the Pydantic models).

## 16. Phases and backend tasks

| Phase | Tasks | Done when |
|---|---|---|
| **B0. Before the build** (part done in phase 0) | The validator items in §9; check the template warm-pool cost and the GFS credits on the billing report; freeze prompt v2.5 and the wall cap from measured p95; measure long scores with no circles (8–12 pages) and a long PDF with a small part chosen (D17), and refit §11's cost fit on the current prompt; test resuming a saved agent and measure its size (§8.10) | each item has its result; §11's values hold, or Alan has agreed new ones |
| **B1. Read and quote** | C1 `fermata-reader` service (code, image, deploy script) and its client; C2 endpoints, store, quote, cancel, expiry; FullScore v1 (§12.2–12.3, draft facts only); the shared `commit_score_file`; `PDF_IMPORT_REPAIR_MODE=fake` with the job's finish path | the UI can be built against dev with a fake repair |
| **B2. Repair** | C3 job (image, deploy scripts, `cloud_run_jobs.start_job_execution`); rounds: the endings when a round runs out or crashes (B1 ends a round-1 crash as `failed`; change it to `choosing`), no score for the chat model while an import is open (§8.8), saving and resuming the agent, the score so far, the next round's circles (§8.8, §8.10); C4 agent; C5 sandbox client, sandbox image and setup script; C6 validator port; C7 settle and release; C8 finish (commit, `full_score.json`, chat message); stop and stuck-job handling | an end-to-end Convert on dev passes the 10-score benchmark at ≥ 99% (Alan's go-ahead needed for the LLM runs) |
| **B3. Launch** | telemetry and the daily report section; prod template and job; allowlist testing; then the flag on | Alan's launch call |

## 17. Decisions for Alan

| # | Question | Recommendation |
|---|---|---|
| D1 | The price and the agent's budget | **Decided (Alan, 2026-12-19):** 30 credits + 1 for every 2 circled bars; the budget is the quoted credits × $0.10 (§11). Long scores with no circles are measured in B0. **Refit 2026-12-20** when the gate's problems joined the circles (D15): 25 credits + 1 for every 3 circled bars, the same method. **Changed (Alan, 2026-12-27):** 20 credits + 1 for every 5 bars + 1 for every 3 circled bars, with a budget of $0.11 per credit and the Gemini price from 12 January 2027 used from launch (§11). **Changed (Alan, 2026-12-29):** 20 credits + 1 for every 20 bars, counted on every staff that is printed, + 1 for each circled bar; the same budget. Refunding what a repair didn't need is postponed until after launch. |
| D2 | Offer "use Fermata's draft as is" for free? | **No, not in v1.** The agreed flow has one action, Convert. A free draft is 2–9% wrong, and the user would find that out while singing. |
| D3 | The sandbox at paid launch, while custom containers are Preview | **Decided (Alan, 2026-12-18): launch on the custom container sandbox in Preview.** How Preview risk is handled is under §6.3. |
| D4 | The budget runs out before the agent finishes | **Decided (Alan, 2026-12-19):** the import goes back to page choosing as the next round: the same screen with the score so far and the agent's items left circled, the same card with a reason section, the same Convert, which resumes the same agent (§8.8, §8.10). If the last submit listed `changes` and its file opens, this round's quote is charged; else nothing is. Nothing is committed to the Song until a round finishes; the user can download the score so far. This replaces "charged only for a checked score". |
| D5 | Wording of the circle notes | **Fermata's own explanation (`why`), word for word** (UI spec §5.4; Alan, 2026-12-25). Before, the UI worded them from `kind`, which was too broad and could misstate the problem. The check's problems had their own wording, by `category`, until they stopped being circled on 2026-12-29 (D15). |
| D6 | The message when the job ends | Written **by the chat model** from the result payload (one extra call), per the chat-text rule |
| D7 | Email when the job ends | **No** (Alan, 2026-12-29). The browser tab chimes, like Sing All (UI spec §5.3). Before, it was to be sent through Brevo. |
| D8 | Keep the source PDF after `done`? | **Keep it 30 days, not shown in the UI**, for support and a future re-check, then delete it. Deleting the Song only hides it: the files stay for the 30 days (Alan, 2026-12-30). |
| D9 | Allow non-adjacent pages (e.g. 2, 3, 5)? | **Yes.** The quote gets one bar range per run of ticked pages, and the chosen bars are read as one score, in order. |
| D10 | FullScore scope | **Build it in B1**, used for the card's facts and the result, and stored. Moving `parse_score` and synthesis onto it is its own story (§12.4). |
| D11 | Where the agent loop runs | **A Cloud Run Job** (§6.2), replacing the preprocess-worker plan in the SIG-244 draft |
| D12 | Free-plan users | **Same rule as other credit features:** allowed when their credits cover the quote, else the paywall |
| D13 | The wrap-up call misses the prompt cache when the submit is forced | **Decided (Alan, 2026-12-19): force the submit and pay full price.** The quote doesn't change. Tune it later from the daily report (§8.6, §14). |
| D14 | A later round counted every staff-bar the agent listed as left. In both Obradors tests, one item covered every bar, so round 2 would have cost 63–64 credits, more than round 1 (48). | **Decided (Alan, 2026-12-20):** each item is a `fix` or a `check`; fixes count by the staff-bar, a check or a fix with no bar counts 1; a round that resumes the saved agent starts from a lower base, measured from the run logs; no cap (§11). After the D15 refit: 15 credits + 1 for every 3 (it was 15 + 1 for every 2). Obradors' round 2: 17 credits (v2.5 run) or about 36 (v2.4 run). |
| D15 | Circle the gate's P1 problems too? In the Obradors v2.5 run, the gate at the wrap-up found a clef change in bar 20 that the agent didn't list: the agent writes its list in the same call that submits, so it can't include what the gate then finds. | **Decided (Alan, 2026-12-20):** yes, and the quote counts them. At the reading, the gate's problems on Fermata's draft are circled with Fermata's questions (§8.4); at each round end, the gate's problems on the score so far (§8.10). **Changed (Alan, 2026-12-25):** only at the reading. At a round's end they are saved in `checks` and not circled, because the check has false alarms. Round 1's price was fitted again for this (§11, D1). **Changed (Alan, 2026-12-29):** not at the reading either. Only Fermata's own doubts are circled and priced; the agent still runs the same check itself, with `engrave_check`. |
| D16 | Round 1's quote: also run the gate on Fermata's draft at the reading, and circle and price its problems? | **Decided (Alan, 2026-12-20): yes,** as part of D15. Refit from the phase 0 runs and the current validator's results on the 10 drafts: 25 + 1 for every 3 circled bars. Obradors: 57 circled bars, 44 credits. The price was replaced on 2026-12-27 and 2026-12-29 (D1). **Dropped (Alan, 2026-12-29)** with D15: the check's problems are no longer circled or priced. |
| D17 | The 12-page cap on what is repaired. It was a cap on the PDF pages the user chose; the agent now gets the whole PDF (up to 40 pages), and the user chooses bars (D-U9). | **Decided (Alan, 2026-12-20): drop it.** The budget still caps the spend: a long PDF with a small part chosen reaches the wrap-up sooner, so it loses accuracy, not money. B0 measures one (a concert programme with one piece chosen); if reading the unchosen pages costs too much, the job gives the agent only the PDF pages that hold the chosen bars, worked out from the reading's line-up, with no page number in the API. |
