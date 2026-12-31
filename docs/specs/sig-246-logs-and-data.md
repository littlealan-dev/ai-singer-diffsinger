# SIG-246 PDF import: logs, metrics and data dictionary

Status: **built 2026-12-30 (code only, nothing deployed)**, except what is marked **LATER**. Alan's decisions of the same day: original errors are logged, the agent's steps go to Cloud Logging as
they happen, every checked and submitted score is kept as MusicXML, files are kept 30 days, no alerts, no support script.
Follows the [backend spec](sig-246-pdf-import-backend-spec.md) §8 and §14.

## 1. What we can get for a support case

| What | Where |
|---|---|
| The uploaded PDF | `source.pdf` (§6), for 30 days: also after a refusal, a cancel, an expiry or an error on our side |
| The conversation | `sessions/{sessionId}.history`. Nothing deletes it, also when the Song is deleted |
| The agent's log | Cloud Logging, step by step as it happens; and `agent_events_{round}.json` in full, written when the agent ends |
| The agent's scores on the way | `round_{round}_check_{n}.musicxml` with its `.pdf`, and `round_{round}_submit_{n}.musicxml` |
| Why it was refused or failed | `fermata.refusalDetail`, or `error.step` and `error.message`, in the import's record and in the log |
| Which versions made it | `repair.versions` and `fermata.copyistRev` |
| The price and the credits | `pdfImportQuotes`, `credit_reservations`, `credit_ledger` |

To find a case: the user's ID, then the Song's, then the import's. In Cloud Logging, search for
`jsonPayload.job_id : "<import ID>"`.

## 2. Server logs

### 2.1 On every line

`job_id` = `pdf-import-{importId}-{round}`, the same ID as the credits use; `session_id` (the Song); `user_id` (hashed, as in
our other logs); and `event`, to filter by. The events of §2.2 also carry `importId`, `round`, `copyistRev`, `rateVersion`,
`sandboxImage` and `execution`.

The repair job's image has JSON logs on (`LOG_JSON=1`), so production needs no setting for it. Local dev turns it off:
`logs/pdf_import_job.log` is plain text, without the token counts of each AI call.

### 2.2 Events (`pdf_import_…`)

| Event | When | Fields |
|---|---|---|
| `rejected` | The user got an error from any PDF import request | `code`, `status`, `route`, the original error |
| `refused` | The PDF can't be used | `code`, `detail` (Fermata's own reason), `producer`, `pages` |
| `created` | The page picker can open | `pages`, `music_pages`, `bars`, `questions`, `read_ms`, `producer` |
| `quoted` | Each price shown | `bars`, `circled_bars`, `credits`, `budget_usd`, `blocked`, `whole_score` |
| `repair_started` | Convert, credits held | `credits`, `budget_usd`, `bars`, `circled_bars`, `model`, `prompt`, `build` |
| `job_started` | The repair job's container is running | `wait_ms` since Convert |
| `sandbox_started` | The sandbox is ready | `start_ms` |
| `step` | Each step of the agent (§6.1), as it happens | The step. A text over 8,000 characters is cut; the file has all of it |
| `agent_ended` | The agent stopped, for any reason | `spent_usd`, `model_calls`, `tokens`, `input_tokens`, `cached_tokens`, `output_tokens`, `checks`, `submits`, `wrapped_up` |
| `done` | The score is in the Song, and charged | `charged`, `budget_usd`, `wall_s`, `p0`–`p2`, the fields of `agent_ended` |
| `round_ended` | Out of budget or time, or the agent gave up | `fixed`, `reason`, `charged`, `itemsLeft`, the same |
| `failed` | An error; the credits go back | `reason`, `step` (`start`, `load`, `sandbox`, `ai`, `save`, `lost`), `message`, the same |
| `stopped` | Stopped | `by`: `user`, or `job` when the import had moved on |
| `cancelled`, `expired` | Never converted | `by` |
| `feedback` | A converted score was rated | `rating`, `commentLength`, `credits`, `planCredits`, `packCredits`. Never the text |

- `gemini_usage`, with role `pdf_import`: one line per AI call, so the daily cost section counts them.
- `finish_retried`: the job's "finish it" call to the API didn't get through. `attempt`, `problem`.
- `cleanup`: one line per clean-up run. `ended`, `finished`, `files_deleted`, `errors`.
- Never logged: keys and emails. Keys are removed from every error and step first.

### 2.3 The original error

**Every error is logged with its own message, what caused it, and where in the code.** Our short code is only added to it.
The user still gets our wording and the code, nothing else.

| Error | Before | Now |
|---|---|---|
| Fermata refuses the PDF | Its reason was in `review.json` only | In the log and the record, word for word |
| Fermata can't list what is printed (`/facts`) | The reader dropped the message | The reader sends it, and we keep it |
| Fermata crashes on a PDF | "internal panic" | The crash's message, in the reader's log with its place, and in ours |
| The reader is down or too slow | Nothing | Logged for each try |
| Our code fails on Fermata's answer | The cause was dropped | Logged and in the record |
| The first check of the draft fails | Only the type, or a count | The message, or the first 5 problems |
| Gemini, the sandbox, saving or charging fails | Only the type | The message, the step, and the record |

These messages can quote words from the score. The logs and records are private to us. The messages never go to the browser,
to Google Analytics or to the chat model.

## 3. Google Analytics events (from the browser)

They show what people **click and see**, through the app's existing `analytics.ts`:

`pdf_import_` + `dropped`, `pages_shown`, `viewer_opened`, `note_opened`, `convert_clicked` (was `fix_clicked`),
`topup_opened`, `upgrade_opened`, `cancelled`, `stopped`, `done_seen`, `round_seen`, `downloaded`, `feedback_shown`,
`feedback_closed`, `feedback_sent` (the rating, never the text), and, new,
`error_shown` with our `code` and the `step`: `upload`, `quote`, `action` (a button), `convert` or `feedback`.

## 4. Usage metrics

Two sources, because neither has everything:

| Source | Used for | Why |
|---|---|---|
| **Google Analytics** (§3) | The steps people take in the app, and where they leave | Only the browser sees a page opened or a paywall closed |
| **Our own records** (§5), in the daily report | Conversions, success, time, credits, cost and margin | Exact. Google Analytics misses people who block it, and must not get costs |

| Question | Metric | Source |
|---|---|---|
| Is it used? | Dropped a PDF → saw the pages → Convert → saw it done → downloaded | Google Analytics |
| | Users and conversions; sang the Song within 24 h | Records |
| Where do people stop? | Errors shown, Top up or Upgrade opened, cancelled | Google Analytics |
| | Refused, by reason and by program (MuseScore, Sibelius…) | Records |
| Does it work? | Done, partly fixed, nothing fixed, failed (by step), stopped | Records |
| Is it good? | Same PDF uploaded again within 24 h; what the final check still finds | Records |
| Is it fast? | Upload to pages, Convert to done: half of them, and 9 in 10, are faster than… | Records |
| Do we make money? | Credits charged; AI, sandbox and job cost; margin; cost per finished score | Records |

**LATER:** the 05:00 daily report gets a PDF section, once there is something in production to count. Test accounts are left
out.

**No alerts** (Alan, 2026-12-30). He limits the AI spend in Google AI Studio / Google Cloud.

## 5. Data dictionary: Firestore

### 5.1 `pdfImports/{importId}`: one per uploaded PDF

| Field | Type | Meaning |
|---|---|---|
| `id`, `uid`, `sessionId` | text | The import, its owner, its Song |
| `status` | text | `choosing`, `repairing`, `done`, `refused`, `failed`, `stopped`, `cancelled`, `expired`; `rejected`: an error on our side while reading, never shown in the app |
| `createdAt`, `updatedAt`, `expiresAt` | time | `expiresAt` only while choosing: 24 h, or 7 days after a round ran out |
| `endedAt`, `endedBy` | time, text | When it ended, and by what: `user`, `replace`, `expiry`, `reader`, `job`, `cleanup` |
| `filesDeleteAt`, `filesDeletedAt` | time | When its files will be, or were, deleted (§7) |
| `usage[]` | list | One per round: the fields of `agent_ended` (§2.2). A stopped round has none; its cost is in `repair.spentUsd` |
| `round` | number | 1, then 2 after a round that ran out |
| `file` | object | `name`, `bytes`, `sha256`, `pageCount`, `path` |
| `fermata` | object | `copyistRev`, `readerVersion`, `producer`, `readMs`, `musicPages`, `staffBars`, `unreadStaffBars`, `reviewPath`, `refusal` |
| `fermata.refusalDetail` | text | Fermata's reason, word for word, or the original error |
| `draft` | object | `title`, `composer`, `lyricist`, `parts[]` |
| `barCount`, `staffBars[]` | numbers | Bars in the draft; staves printed at each bar, for the price |
| `questions[]` | list | The bars in doubt: `id`, `kind`, `bar`, `bars`, `barIndexes`, `staves`, `why` |
| `chosenBars` | list | The bars the user chose, as ranges |
| `repair` | object | The running or last conversion, below |
| `rounds[]`, `lastRound` | list, object | Rounds that ran out: `round`, `fixed`, `reason`, `charged`, `chargedSoFar`, `itemsLeft` |
| `checks[]` | list | The final check: `counts` and up to 100 findings of each level |
| `scoreSoFar` | object | `round`: an unfinished score can be downloaded |
| `result` | object | `scoreId`, `bars`, `parts`, `charged`, `rounds`, `musicxmlPath`, `fullScorePath`, `changes[]`, `doubts[]`, `remaining[]` |
| `error` | object | `code`, `step`, `message` (the original error, never sent to the browser) |
| `followUp` | object | The chat message at the end |
| `feedbackOffer`, `feedbackGiven` | object | The rating form's offer (`credits`, `percent`, `until`), and what was sent (`rating`, `credits`, `at`) |
| `rateVersion` | text | The price rule used |
| `canContinue`, `resume` | – | For carrying on in a later round; not built |

**`repair`**

| Field | Meaning |
|---|---|
| `attempt`, `quoteId`, `barRanges`, `title` | What was asked for |
| `credits`, `budgetUsd`, `reservationId` | The price, the AI budget and the held credits |
| `stage`, `fraction`, `etaSeconds` | Progress on screen |
| `startedAt`, `heartbeatAt` | The heartbeat is written every 5 s |
| `spentUsd` | AI cost so far |
| `notes[]` | The AI's notes to the user, up to 500 |
| `liveScore` | `version`, `at`: the last checked version |
| `stopRequested` | Set by Stop |
| `execution`, `jobStartedAt` | The job run's name, and when it started. A repair with a start time never starts again |
| `outcomeAt`, `finishingAt` | When the job saved how it ended, and when the API began to finish it |
| `result`, `producer` | Set by the API for finishing: the score it added, and the user's name for Song Info |
| `versions` | `model`, `prompt` (a hash of its text), `sandboxImage`, `build` (the API's revision) |

### 5.2 `pdfImportQuotes/{quoteId}`: every price shown

`importId`, `uid`, `round`, `barRanges`, `bars`, `circledBars`, `credits`, `rule` (`baseCredits`, `barsPerCredit`,
`circledBarsPerCredit`, `rateVersion`), `rateVersion`, `budgetUsd`, `balance` at that moment, `blocked`, `etaSeconds`,
`createdAt`, `expiresAt` (30 minutes).

### 5.3 `pdfImportFeedback/{importId}`: one per rated conversion

The rating, the user's text and what the claim gave: [feedback spec](sig-246-feedback-spec.md) §6.1. Kept for good.

### 5.4 Records shared with other features

| Record | What it holds for an import |
|---|---|
| `sessions/{sessionId}` | `activePdfImportId` while one is open; chat entries with `pdfImportId` and `pdfImportRound` |
| `users/{uid}` | `activePdfImportId` while converting; the balance |
| `credit_reservations/pdf-import-{importId}-{round}` | `status` (`pending`, `settled`, `released`), `estimatedCredits`, `actualCredits`, the split between plan and pack credits, `expiresAt` (3 h), `settledAt` / `releasedAt` |
| `credit_ledger/{reserve,settle,release}_pdf-import-{importId}-{round}` | `type`, `amount`, `balanceAfter`, plan and pack credits used, `createdAt` |
| `credit_ledger/feedback_credit_pdf-import-{importId}` | The credits a rating gave back, and to which plan or packs |

## 6. Data dictionary: Storage

Folder: `users/{uid}/sessions/{sessionId}/pdf-imports/{importId}/`

| File | What it is | Written |
|---|---|---|
| `source.pdf` | The user's PDF | Upload, also when refused |
| `review.json` | The reader's full answer | Upload |
| `draft.musicxml` | The first draft | Upload |
| `facts_full.json` | What is printed in the PDF, for the check | Upload |
| `draft_gate.json` | The check of the draft, and how its bars match the PDF | Upload |
| `pages.json` | Where the bars and circles are on each page | Upload |
| `agent_events_{round}.json` | The AI's full log, one line per event (§6.1) | When the agent ends |
| `round_{round}_check_{n}.musicxml` | Each version the agent had checked, if it changed the score | During |
| `round_{round}_check_{n}.pdf` | Its picture, the one on screen. Missing if it couldn't be drawn | During |
| `round_{round}_submit_{n}.musicxml` | Each file the agent handed in, also a rejected one | During |
| `outcome_{round}.json` | How the run ended, for the API to finish it | End of the job |
| `score_so_far.musicxml` | The unfinished score the user can download | Ran out, partly fixed |
| `result.musicxml`, `full_score.json` | The finished score | Done |

### 6.1 `agent_events_{round}.json`

Every line has `kind`, `t` (seconds) and `spent_usd`.

| `kind` | Adds |
|---|---|
| `start` | `budget_usd`, the whole `prompt` |
| `model` | `n`, `usage` (tokens), `text`, `thought` (summary), `calls` with their arguments, `finish`, `error` |
| `run` | `command`, `stdout`, `stderr`, `exit_code` |
| `look` | `path`, `size` |
| `engrave_check` | `by_kind`, the `first` 20 differences, or why it failed |
| `submit` | `errors`, `warnings`, `changes`, `doubts`, `remaining` |
| `wrap_up`, `budget_used_up`, `time_limit` | – |
| `end` | `passed`, `reason`, `changes`, `doubts`, `remaining` |

## 7. How long we keep it

| Data | Kept |
|---|---|
| Everything in the import's folder but the next line | **30 days** after the import ended, however it ended |
| `result.musicxml`, `full_score.json` | For good: the Song uses them |
| The conversation, `pdfImports`, quotes, credits | For good. The record holds the original error, so a case older than 30 days still has its cause |
| Cloud logs | 30 days, as for every other module |

- A cancelled or expired import's files are out of the user's reach at once.
- A file that is too large or isn't a PDF is not kept, only logged.
- The clean-up (`POST /internal/pdf-imports/sweep`) does the deleting. Alan, 2026-12-31: by hand for now
  (`scripts/clean_up_pdf_imports_prod.sh`). **LATER:** a Cloud Scheduler job every 10 minutes. Until then, files are kept
  longer than 30 days unless someone runs it.

## 8. Deleting a Song

- Deleting only hides the Song. Its files stay, PDFs included. This is intended (Alan, 2026-12-30).
- A Song can't be deleted while anything runs in it: a take, a part split, a mix, Sing All, a PDF conversion or a ZIP.
  The server answers 409 `work_running`, and My Songs turns its Delete button off.
- Choosing pages is not running work. A conversion or a ZIP whose server died stops counting after 10 minutes.
