# SIG-246: real repair in local dev, round 1 (high-level spec)

> **Changed 2026-12-30:** the repair now runs in its own container, next to its sandbox, and no longer inside the backend. Set
> `PDF_IMPORT_JOB_TRANSPORT=docker` in `env/local.env` (`PDF_IMPORT_SANDBOX` is gone). `scripts/start_all_dev.sh` builds both images; by
> hand it is `scripts/build_pdf_import_images_local.sh`. The job's log is `logs/pdf_import_job.log`. See C3 in the
> [backend spec](sig-246-pdf-import-backend-spec.md).

Status: approved by Alan and built on 2026-12-25. Tested without Gemini, in the real container too (§7).
First real repair run by Alan on 2026-12-25 (Stille Nacht): it ended unfinished only because of false P1 findings, which
led to decision 4.

This is the first slice of phase B2 in `sig-246-pdf-import-backend-spec.md` ("the backend spec"). It replaces the
fake repair with the real agent on a developer's Mac. Where this document says nothing, the backend spec applies.

## 1. Goal

In local dev, **Fix It** runs the real agent on the PDF. If the agent finishes and its file opens (no P0),
it becomes the Song's score. If the budget or the time runs out first, the user gets an explanation in chat. If something was fixed, they
are charged the full quote and can download the unfinished score. No Google Cloud resource is created. Only the
Gemini calls leave the Mac.

## 2. Compared with the phase 0 tests

The agent is the one we tested last (prompt v2.5, 2026-12-19). What changes is where it runs.

| | Phase 0 tests | This slice | Production (later) |
|---|---|---|---|
| Agent loop | a script on the Mac | inside the local backend | Cloud Run Job |
| Sandbox | Google Agent Platform | **local Docker** | Google Agent Platform |
| Sandbox image and runner | `sandbox/Dockerfile`, `runner.py` | the same | the same |
| Model | Gemini 4 Neon, reasoning `high` | the same | the same |
| Prompt | v2.5 | the same, plus one line (Alan, 2026-12-26): transcribe what the PDF shows, don't assume, zoom in | v2.6 (adds rounds) |
| Tools | `run`, `look`, `engrave_check`, `submit` | the same | the same |
| Validator | `harness/validate.py` | the backend's port (SIG-252, merged) | the same |
| Budget | set by hand | from the quote: credits × $0.11 | the same |

None of the tests ran in Cloud Run. They used Google's sandbox, with the loop on the Mac.

## 3. Flow

```
Fix It
  reserve the credits, set status = repairing                       (built)
  if PDF_IMPORT_REPAIR_MODE == fake: today's fake repair            (built)

  start a Docker container from the sandbox image
  put score.pdf and score_by_fermata.musicxml into it
  loop:
      if the user pressed Stop:                       end = stopped
      if the time limit has passed:                   end = ran out
      if budget - spent <= $0.50:                     force one last submit
      call Gemini; add the call's cost to spent
      run the tool it asks for:
          run            a shell command in the container
          look           show the model a PNG from the container
          engrave_check  engrave the file and compare it with the PDF; the container draws it for the agent
          submit         validate the file against the PDF; only P0 is an error (decision 4)
                           no P0, nothing remaining  -> end = passed (also on the forced last submit)
                           no P0, something remaining, or a forced last submit with P0 -> end = ran out
                           P0                        -> the errors go back to the agent
  always delete the container

  passed:   save the score to the Song, charge the credits, status = done
  ran out:  see §3.1
  stopped:  release the credits, status = stopped
  crashed:  release the credits, status = failed

  passed or ran out: save what the last check found (P0, P1, P2) in the record's `checks`
```

**What the user sees meanwhile** (Alan, 2026-12-28). Our code saves it, not the agent:

```
run, look and engrave_check carry a `note`: one line the agent writes for the user
when the call arrives, before the tool runs:  add the note to the record's `repair.notes`
after engrave_check has made its PDF:
    the file changed since the last saved version  -> save the PDF as the next version, `repair.liveScore` = it
    it didn't change, or it can't be engraved      -> nothing
saving fails                                      -> log it; the repair goes on
```

`submit` has no note: its `changes` say what was done, and a missing note must not cost the final hand-in. The app reads
both as it polls (UI spec §5.3).

### 3.1 When the budget or the time runs out (Alan, 2026-12-25)

```
the file = the last one submitted, else the last one checked

if the agent listed changes and the file opens:     partly fixed
    charge the full quote
    keep the file as the "score so far"
else:                                               nothing fixed
    release the credits

either way:
    the Song's score does not change
    status = choosing, round 2
    the chat model writes a message
```

| | Partly fixed | Nothing fixed |
|---|---|---|
| Credits | charged | not charged |
| Download | **Download the score so far** on the card (MusicXML) | nothing to download |
| Chat message | that the budget (or time) ran out, what was fixed, what is left, what it cost, and that the file can be downloaded | that it ran out before anything was fixed, and that nothing was charged |

- This is the ending already agreed for the full feature (backend spec §8.8, 2026-12-19), and the card for it is
  already built. The one part left out is carrying on: **Fix It for round 2 is hidden** until resuming is built. The
  card offers the download and Cancel.
- No spots are circled after a partly fixed round: what the validator finds is only saved (decision 4). The agent's
  own list of what is left goes into the chat message, because prompt v2.5 reports it as plain text, without bar numbers the UI could circle.
- **The backend writes no chat text.** It hands the facts to the chat model through the existing message-only
  follow-up. The same step writes the message when a repair passes or crashes.

## 4. What gets built

| Piece | Where | From |
|---|---|---|
| Agent loop, tools, budget, wrap-up | `src/backend/pdf_import/agent.py`, `budget.py` | phase 0 `harness/agent.py` |
| Prompt v2.5 | `src/backend/config/system_prompt_pdf_import_agent.txt` | `harness/prompt_v2.md` |
| Sandbox interface and its `docker` version | `src/backend/pdf_import/sandbox.py` | new, small. The fake one is in the tests only: it runs commands directly on the Mac |
| Sandbox image and build script | `docker/pdf-import-sandbox/`, `scripts/build_pdf_import_images_local.sh` | phase 0 `sandbox/` |
| Real mode in the job | `src/backend/pdf_import/job.py` | next to the fake one |
| Run-out ending: charge or release, score so far, its download | `finish.py`, `api.py` | new, as in backend spec §8.8 |
| Chat message at the end | `finish.py`, using the orchestrator's message-only follow-up | new use of an existing step |
| Hide Fix It in round 2 (the record's new `canContinue` is false); say "time" instead of "budget" when the time limit ended the round | `ui/src/components/pdfImport/` | small change |
| One new library, Google ADK | `requirements-pdf-import-agent.txt` | the phase 0 version. Not in `requirements.txt`: it would force a newer FastAPI and Starlette on the whole backend |

The card already shows progress, Stop, the reason a round ended, and the download button.

**Settings in `env/local.env`:** `PDF_IMPORT_REPAIR_MODE=agent`, `PDF_IMPORT_SANDBOX=docker`, and the Gemini key of the
PDF import project under its own name, so chat keeps its own key. Alan puts the key in himself. With any of these
missing, or Docker not running, Fix It fails at once with a clear log line, and the credits are released.

## 5. Safety

The agent runs code that the model writes, on input from an unknown PDF.

- **The container** gets no network, no keys, none of the Mac's folders and a non-root user. It has limits on memory
  (4 GB), CPUs (2) and processes. It deletes itself after the time limit, even if the backend dies.
- **No network means no open port.** The backend talks to the runner through `docker exec`.
- **Only these files come out:** PNG for `look`, MusicXML for `engrave_check` and `submit`. Both are size-checked. With them comes the check's
  own PDF of the score, which our `picture.py` makes and the user sees (at most 10 MB).
- **Before the first run, and after a change to `docker/pdf-import-sandbox/` or `validate/engrave.py`:** start Docker and
  run `scripts/build_pdf_import_images_local.sh`.
- **Docker isolates less than Google's sandbox,** so the `docker` version refuses to start unless `APP_ENV=dev`.

## 6. Cost and time

| | Stille Nacht (19 circled bars) |
|---|---|
| Expected Gemini cost | about $2 ($1.52 + $0.024 per circled bar, backend spec §2) |
| Budget | $3.20 (32 credits); one last call can go slightly over |
| Time | the last two test runs took about 7 minutes each; slower when the Mac is busy |

**Every Fix It in this mode is a paid run.** Set `PDF_IMPORT_REPAIR_MODE=fake` for UI work.

## 7. Tests

1. **Without Gemini** (`tests/test_pdf_import_agent.py`, passing)**:** a scripted fake model drives the loop with the fake sandbox. It covers pass, fail then pass,
   Stop, crash, and the budget and the time running out, each both partly fixed and with nothing fixed. Each case
   checks the credits, the status, the download and the facts given to the chat model.
2. **Real Docker** (`SIG246_DOCKER=1`, passing)**:** files in and out, no network, limits, container removed at the end,
   one whole repair with the scripted model, and the agent's picture (`tests/test_pdf_import_picture.py`): no boxes on a
   score with every sign the engraver writes as text.
3. **One paid run on Stille Nacht, only after Alan's yes.** Alan then checks the score in the studio.

## 8. Not in this slice

- Carrying on in round 2 and later: resuming the agent, and the lower price.
- The card coming back after a crash (the repair ends as failed).
- The Cloud Run Job, the cloud sandbox and everything in production.

Choosing only some bars came later: see the [selected pages spec](sig-246-selected-pages-spec.md). Fix It is refused
(`whole_score_only`) only when the first check couldn't match the chosen bars to the PDF.

## 9. Decisions

| # | Question | Answer |
|---|---|---|
| 1 | When the budget runs out | Charge, explain it to the user, and let them download the unfinished MusicXML, if there is one (Alan, 2026-12-25) |
| 2 | Time limit for one repair | 60 minutes (Alan, 2026-12-25) |
| 3 | Credits when it runs out and **nothing** was fixed | Not charged. Decided on 2026-12-19 (backend spec §8.8) and kept here; to be confirmed |
| 4 | What blocks a repaired score | Only P0. P1 and P2 are saved in the import's record for our own study: not shown, not given to the chat model, and the agent isn't asked to accept or dispute them. If the agent itself lists something still to do, the score is not finished (Alan, 2026-12-25) |
