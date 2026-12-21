# Phase 1 · CHIMERA synthesis and internal Sing All integration

[SIG-249](https://linear.app/sightsinger/issue/SIG-249/specify-multi-engine-singer-selection-and-chimera-single-part) · Child of [SIG-247](https://linear.app/sightsinger/issue/SIG-247/evaluate-alternatives-to-the-diffsinger-singing-synthesis-engine) · Proposed design · Updated 20 December 2026

[Architecture](sig-249-multi-engine-architecture.md) · [Phase 0 contracts](sig-249-phase-0-singer-capabilities.md) · [Phase 2 deployment](sig-249-phase-2-chimera-deployment.md)

**Exit condition.** An internal singer can request one German or Ecclesiastical Latin part, inspect the exact voice changes and pitch, confirm, hear a synchronized take and request a revision. The CPU worker preserves existing ownership, cancellation and delivery. An isolated Sing All test must also demonstrate one mixed parent, independent settlement and synchronized playback and downloads. Production remains disabled.

## 1. Start with the pinned evaluation path

Use the [SIG-247 source snapshot](https://github.com/littlealan-dev/ai-singer-diffsinger/tree/00fc331084b9215268c7524f5e82c762d7da9db3/scripts/eval/sig247_chimera) as a reference. The feature branch starts from `main`. The evaluation assets live on the separate evaluation branch. During implementation bring over only the components below with their provenance and licenses.

| Component | Reuse | Adaptation owned by SightSinger |
| --- | --- | --- |
| `web/lyrics.js` | Word grouping, German and Ecclesiastical Latin rules, IPA syllables, punctuation and melismas | Verify reader coverage and report omissions before any audio. Keep language codes explicit. |
| `web/pipeline.js` | WASM calls, phrase boundaries, timing, range fitting and block reads | Replace the bench score input and style application with accepted notes and native controls. |
| `sing-wasm/src/lib.rs` | `prepare`, `plan_song`, `HumanVoice`, source patching, scheduling and `sw_render` | Include Phase 0 catalog, deterministic worker planning, target validation and timing diagnostics. |
| CHIMERA `ee2eb0281ac72d1f1dda711ede810908f28b05dc` | Upstream Rust dependency | Pin the revision. No upstream changes. |

Proposed package location is `src/chimera/` with a Node entry point, reader, compiled wrapper, version manifest and a Python adapter. Build the WASM with a locked toolchain and dependency graph. Pin Node and record digests for WASM, readers, projection and catalog. Include only required runtime files in the CPU image. The current `.dockerignore` excludes `scripts/`. Verify the packaged image works without the evaluation checkout, network downloads, DiffSinger models, an audio device or a GPU. Include the encoder and FFmpeg for MP3. Keep the evaluation UI, OSMD, `styles.js`, demo scores and language packs outside this image.

## 2. Resolve one accepted musical line

Use the snapshot that already passed the active target, original/derived part, lyric, repeat, duration and instrument checks. After the shared runner selects the lyrics, freeze the score and digest at dispatch. Project the take only in the CPU worker after verifying the score. Do not reread session MusicXML from a running worker.

1. Select the written score or call `expanded_score_for_synthesis` in `src/api/score.py` exactly once per projection. Honor `repeat_expansion_available` and existing legacy semantics. Never expand the projection again. Bind the chosen order and take the instrumental timeline from that order.
2. Match the exact parser `part_id` and approved lyric selection in the chosen representation. Apply `visible_notes` from `src/musicxml/hidden_notation.py`. Preserve the existing preprocessing decision for complex parts. Reject unresolved overlaps, unaccepted lyrics or multiple voices. The bench reader's highest-note shortcut would choose a different melody.
3. Keep occurrence IDs, selected-part note indexes, measure, original pitch, offset and duration in beats, lyric text, `syllabic`, `lyric_is_extended`, ties and phrase boundaries. For expanded passages use the ordered occurrence index. Preserve source IDs when supplied. Never invent source mappings for repeated measures.
4. Merge true contiguous same-pitch ties into one sung span and keep the constituent IDs. Preserve separately articulated repeated notes. A validated extended vowel changing pitch becomes a melisma. Preserve gaps and leading rests without creating syllables. Reject an ambiguous lyricless onset, orphan tie or lyricless continuation over a rest. Keep the selected verse and punctuation.
5. Convert time with the canonical quarter-note tempo map. Match `score_duration_seconds` including its initial 120 BPM when no earlier tempo is supplied. Integrate each interval as beats × 60 / BPM. For each note compute `start = T(offset)` and `duration = T(offset + length) − T(offset)`. Use absolute endpoints so rounding cannot accumulate. A two-beat note spanning one beat at 120 BPM and one at 60 lasts 1.5 s.
6. Enforce existing duration and finite-value checks again on the resolved timeline. Carry the score duration separately from the final sung note and any renderer padding. Keep both the unshifted melody and one immutable semitone shift.

### Pitch policy

`written` always yields zero. Under `fit`, use the template's MIDI bounds and all pitched notes in the selected line. Let m be the template midpoint and p the midpoint of the melody's min and max. Set `shift = 12 × floor((m − p) / 12 + 0.5)`. This matches JavaScript rounding, including negative ties. Apply the shift to vocal notes once. Leave accompaniment, tempo, body and lyric timing unchanged.

| Template | Soprano | Alto | Tenor | Bass | Child |
| --- | ---: | ---: | ---: | ---: | ---: |
| MIDI range | 60–81 | 55–74 | 48–69 | 40–62 | 60–79 |

Calculate the resulting range and out-of-template count in the worker. The template is an octave heuristic. Never clip individual notes. If a separately declared hard supported range would be exceeded, fail the take and release the hold. If no hard range is declared, make no claim of proven coverage. Quote the fit policy and template. The exact semitone change is determined at render time.

### Example projection

The first two notes below belong to a two-syllable word. Example IDs identify occurrences within this frozen projection. Times are seconds from score zero before renderer lead-in.

```json
{
  "projection_version": 1,
  "part_id": "P2",
  "language": "de",
  "expand_repeats": false,
  "pitch_policy": "written",
  "shift_semitones": 0,
  "notes": [
    {"id": "P2-0", "source_indices": [0], "measure": 1, "t": 0, "dur": 0.5, "midi": 66, "lyric": {"text": "Freu", "syllabic": "begin"}},
    {"id": "P2-1", "source_indices": [1], "measure": 1, "t": 0.5, "dur": 0.5, "midi": 66, "lyric": {"text": "de,", "syllabic": "end"}}
  ]
}
```

## 3. Plan and render

SIG-254 moves all take planning to the CPU worker. Quote and confirmation use the score duration and effective controls. After claiming the job, run one JS/WASM process per attempt. Prepare the song once and render from that same in-memory state. Validate the output against that invocation’s declared frame count. Set explicit byte, note, gesture, sample and wall-time limits from deployment settings. Validate the bounds against the existing duration cap in a packaged smoke test.

* Feed the projection's ordered lyric objects to `lyricsToSyllables` with the resolved body. The implementation must handle failure explicitly. The bench can substitute “ah”, fold syllables, extend a vowel or drop a symbol. Reject loss of requested text, unsupported phonemes, unmapped syllables, discarded IPA and unsupported script by failing the take with a diagnostic and releasing the reservation. Recognized ties and deliberate melismas remain valid. Classify reader diagnostics structurally before the bench can hide them in placeholder vowels.
* For each note preserve `wordEnd` and set `phraseEnd` at the end of a group, before a rest and after an eligible punctuation boundary. Preserve intentional reader pitch bends. Do not generate stylistic bends. Keep a per-occurrence mapping to syllables and segment times for later diagnostics.
* Add the lead to each projected start time once. Set `sampleRate=48000`, `body`, song `vibrato`, `source`, `bodyShape`, `articOffsets`, `articHold` and the prepared `notes` directly. Each note uses `t`, `dur`, shifted `midi` and `syl`. Initialize base pitch from the shifted first note. The wrapper supplies pressure 9 and tension 0.55 before the validated source patch. Both development singers default to 10 cents of held-vowel vibrato and zero background vibrato. Extra events and gestures default to empty. Preserve literal zero and false.
* Plan each phrase through `plan_song` at 60 BPM because the note times are already seconds. Inspect applicable targets and reject out-of-range edits before the wrapper can clamp. Retain planning, vowel calibration, coarticulation and scheduling in the pinned engine. A future pronunciation patch can modify selected syllables before planning or selected labeled gestures before scheduling. No correction pack runs in Phase 1.
* Render with `prepare` then repeated `sw_render` calls until the exact promised frame count is returned. Use a fresh isolated process per job initially. A suggested transport is one versioned JSON request on stdin, a private temporary mono float32 little-endian PCM file and a bounded JSON result on stdout. Drain diagnostics separately. The server owns all paths and process arguments. Send progress without logging lyrics. Terminate and reap the child on cancellation or timeout and remove only job-owned scratch files.
* Reject empty, silent, truncated, extra, non-finite or malformed audio, wrong rate or channels and out-of-budget results. Verify file length equals four times the declared frame count. Return a flat float array and `sample_rate` through the same success boundary as DiffSinger. Preserve the engine's output level. The evaluation WAV's peak normalization belongs only to the fixture comparison.

## 4. Dispatch, save and settle

| Step | Existing code | Phase 1 change |
| --- | --- | --- |
| Confirm | `src/backend/orchestrator.py` quote and synthesis branches | Recheck Phase 0 binding. Reserve once with existing billing components. Use later-turn confirmation for chat and the existing explicit start action for Sing All. |
| Snapshot | `_start_synthesis_job`, `_dispatch_synthesis_job` | Keep `jobKind="synthesis"`, job ID, input provenance, `scoreStoragePath` or inline score and `synthesisSpecJson`. Add a versioned CHIMERA snapshot only for this engine. |
| Select route | `src/backend/config/__init__.py`, `src/backend/job_dispatch.py` | Resolve CHIMERA before premium routing. Add `dispatchRoute="chimera"` with dedicated CPU URL, audience and queue. Use the same route in dispatch, worker checks, leases and retry. |
| Claim | `src/backend/main.py`, `src/backend/job_store.py` | Use the authenticated `/internal/synthesis-jobs/{job_id}` handler, caller validation, transactional claim, attempt limit and heartbeat. Check worker role against stored route and snapshot in the claim transaction before consuming an attempt. |
| Render | `run_dispatched_synthesis_job`, `_run_synthesis_job`, `_synthesize` | Select a CPU slot before DiffSinger default voice injection and `_gpu_render_slots`. Keep existing MIDI preparation and current-job checks. |
| Encode | `_render_and_save_audio`, `src/api/audio.py`, `src/backend/mcp_client.py` | Split the rendering and delivery portions at the waveform boundary. Use local `save_audio` on CPU. Both MCP synthesis and MCP audio saving can route to GPU. Preserve both existing calls for DiffSinger. |
| Publish | `_build_synthesis_voicebank_metadata`, `_build_synthesis_audio_track_metadata`, `_record_take_in_player` | Preserve track key, verse, lyric mode, repeat order, score freshness and current-take semantics. Append optional engine, controls version, pitch decision, reference job and origin metadata. Leave `voicebankStyle` absent on CHIMERA. |

**Snapshot.** Store the Phase 0 resolved configuration, render choices digest, engine and artifact revisions, the dispatched score digest, sample rate, timing policy, reference job and compact diagnostics. Keep the accepted score in its existing immutable job object. Derive the projection in memory during the render attempt. Avoid large Firestore documents. Never reload the current session score or rerun LLM interpretation on a retry. Use the pinned artifacts or fail visibly. Old jobs without CHIMERA metadata follow the legacy path.

**Routing.** Proposed configuration uses `CHIMERA_WORKER_URL`, `CHIMERA_WORKER_AUDIENCE`, `CHIMERA_TASKS_QUEUE` and a worker role of `chimera`. Reuse the configured synthesis dispatch mode, invoker, authentication, attempts and lease policy. An isolated inline test may call the same CPU adapter locally. Reject missing routing configuration before quoting. No CPU failure falls back to a premium or standard GPU. Bound concurrent CPU jobs independently and measure peak memory and real-time factor before sizing.

### Execute one mixed Sing All parent

Use `SING_ALL_SINGING_TRANSPORT=dispatch` for any parent with a CHIMERA take. Persist that decision on the parent. The existing `render_job` transport in `sing_all_render.run_parent` claims all children inside a GPU execution. If per-child dispatch is unavailable, block the combination before quoting. Leave DiffSinger-only deployments and the optional GPU batch transport intact.

1. **Freeze.** Follow the [Phase 0 quote contract](sig-249-phase-0-singer-capabilities.md). Keep one `singAllJobs` record with one item per billable take and stable `childJobId` values. Store each resolved singer, engine, controls, approved line and timing, price and selected route against its item. Reference each dispatched score by immutable path and digest. Keep one instrumental preparation and charge scope.
2. **Prepare.** Extend `SingAllRunner._start_take` to read the bound row and mode. Use the shared verse selection and reparse rules for both engines after score preparation. Never derive the CHIMERA performance from an unreviewed split or a different verse. Apply DiffSinger voice-color normalization and pronunciation patches only on DiffSinger rows. Use the bound CHIMERA payload for CPU rows. Never send a second LLM request to choose a singer on the worker.
3. **Dispatch.** Retain `_start_synthesis_job(parent=...)` with vocal-only billing. Persist `parentJobId`, `parentItemId` and the existing child ID. In `_dispatch_synthesis_job` choose `chimera` first. For DiffSinger use the existing premium policy with `sing_all_take=True`, which gives `premium` under `SYNTHESIS_PREMIUM_ROUTING=sing_all`. A queued child with a saved snapshot must reuse its route and input on redelivery. Never send the same child to two queues.
4. **Finish.** Validate parent membership and the stop state before work. Each worker renews its own lease, writes its own lossless stem, settles once and calls `_enqueue_sing_all_reconcile` on a terminal outcome. Use the existing reconciliation queue and API handler. A missed notification can be recovered by the sweep. A failed notification must not repeat synthesis or settlement.
5. **Collect.** Keep the parent's existing revision checks, receipt and progress flow. Accept completions in either order. Wait for all take items to reach terminal state before packaging successes. Preserve partial success, release failed holds and settle the instrumental item once according to existing rules. Stop propagates to both queues through child state. A user retry carries successful audio at zero credits and creates new IDs only for retried takes. Use the bound retry quote for the new reservations.

### Internal deployment required for Phase 1

Build the API and worker from one release manifest. The [deployment specification](sig-249-phase-2-chimera-deployment.md) defines the topology used in both environments. First run the isolated API and CPU worker with the existing local HTTP dispatch mode. Then repeat the same job through a private Cloud Run worker and Cloud Tasks queue in an isolated test project. Use that project's own identities, Firestore, storage and test credits. Keep production resources and the production manifest untouched.

* The API schedules the task using the CHIMERA route. The worker runs the existing backend with the CHIMERA role, GPU MCP disabled, the synthesis handler enabled and local encoding. Never call the GPU dispatcher from the CPU worker.
* Check transport authentication before accessing a job. Verify the route inside the transactional claim before incrementing the attempt count. A GPU worker must refuse a CHIMERA claim and vice versa. Check the plan and release digests before rendering.
* Demonstrate one full queue round trip, a stop, a duplicate delivery, a lost lease and an unavailable worker. Capture the observed queue delay, planning latency, CPU seconds, peak memory, settlement and player alignment. Keep the local emulator and cloud evidence separate. The cloud test proves the actual identity, routing and isolation properties.
* Record the candidate release and test evidence for Phase 2. An inline render or a matching fixture alone cannot establish production readiness.

## 5. Timeline and pricing

The bench starts score time zero 0.4 s into the file so anticipatory consonants can sound before the beat. It adds 0.6 s after the plan for release. Passing the raw file straight to the current player would delay a vocal by 400 ms. Dropping the entire lead could erase a pickup consonant.

Use the following proposed contract for the pilot.

* Keep the full dry render and record `sample_rate`, `render_frames`, `score_zero_frame`, `planned_end_frame` and `tail_frames` at the PCM boundary. For the reference settings the origin is 19,200 frames and the requested tail is 28,800 frames. Check the first planned onset fits the lead. If it falls outside the lead, stop with a timing diagnostic.
* Carry `score_zero_seconds` and `media_duration_seconds` through job `audioTrack`, `ui/src/api.ts`, `ui/src/player/tracks.ts` and `ScorePlayerEngine.tsx`. The default origin on older tracks is zero. For all simultaneously loaded tracks choose P as the largest origin. Start a file with origin O at transport time P−O and MIDI at P. Show score time as transport time minus P, clamped at zero during the lead. A seek to score time t uses file position t+O. A fresh Play from the beginning includes the lead. Use the same mapping on resume and track replacement. If the playback library cannot offset MIDI directly, shift the in-memory playback events by P once, leaving saved MIDI unchanged.
* Keep quote estimates on `selected_score_duration` and the existing instrumental entitlement rules. For settlement, use the actual planned vocal span in seconds from score zero through the rendered plan end, excluding the fixed renderer lead and tail. Count musical rests within that span. Derive the end from the plan and validated frames. Keep file length for media display. Never subtract measured silence, MP3 codec delay or the time of individual consonants.
* Pass this separate duration through the CHIMERA path of `_run_synthesis_job` into existing credit settlement. Expose media length separately on the CHIMERA job so playback retains the full file. Keep the original duration path for DiffSinger. If the plan exceeds the duration limit, fail the take and release its reservation. With a 60 s test unit, a 60 s plan in a 61 s file must settle at one vocal credit. Keep the WAV source when the configured output is MP3.

### Settlement uses the confirmed unit

The current `_settled_synthesis_breakdown` in `src/backend/credits.py` uses the global 30 s vocal unit through `calculate_synthesis_credit_breakdown`. Merely changing `estimate_synthesis_credits` or the quote would overcharge CHIMERA users at completion. Implement all of the following as one change.

* Pass the validated `CHIMERA_VOCAL_CREDIT_DURATION_SECONDS` value from the quote into `reserve_credits(pricing_unit_seconds=...)`. For Sing All preserve `item.unitSeconds` through `ReservationItem.pricing_unit_seconds` in `sing_all_store.create_job_with_reservations`. Persist the Phase 0 engine, pricing version and digest in both paths.
* Inside `settle_credits_and_complete_job` read the durable reservation before calculating the final breakdown. Check that the owner, take identity, engine, unit and digest agree across the reservation and job snapshot. Call the shared calculation with the reserved `pricingUnitSeconds` and measured billable duration. Never look up a fresh rate or apply the default `estimate_credits` helper to a CHIMERA take. Keep the single-part instrumental component on its own existing unit. A Sing All child settles vocals only.
* Use the same price for completion, receipt, ledger and duplicate responses. Write billable seconds, unit, pricing version, actual component credits and media duration in their respective records. A redelivery after a change of rate reads the committed result. Reject corrupt or conflicting price data before publication and flag for reconciliation. Restrict the historical 30 s fallback to legacy DiffSinger jobs.
* Preserve the existing atomic completion, reservation accounting and handling of differences between estimated and actual duration. A failed or stopped take follows the normal release path. A user-requested retry is a new authorization, distinct from delivery of the same task.

### Align every output on score zero

The present `sing_all_mix.balanced_mix` adds every stem at frame zero. In a local synthetic marker check, a raw CHIMERA file with its reference lead landed **400 ms late** relative to a zero-origin track. Placing both markers at frame 19,200 at 48 kHz yielded zero drift. This checks timing arithmetic only.

Use one alignment rule for `sing_all_package.py` and `song_zip.py` as well as the player. Choose the maximum origin `P` across the complete set of takes for the export, including carried takes. Keep that origin for all submixes and isolated stems in the same package. Convert each source origin to seconds using its own rate, resample to the common output rate `R`, then prepend `round((P − O) × R)` silent frames to a stem with origin `O`. Render accompaniment with `round(P × R)` leading frames. Preserve pickups and releases. Leave original job assets unchanged.

Use the aligned stems for loudness analysis, full and part mixes, and the WAV files actually written to the archive. Passing original bytes into `_write_archive` would bypass alignment. Retain score-relative source MIDI and document its offset to the aligned audio in the ZIP. Label singers and include approved engine-specific credits without attempting to open CHIMERA as a DiffSinger bank. Keep legacy zero-origin exports unchanged.

## 6. Failure, cancellation and recovery

| Condition | Required behavior |
| --- | --- |
| Unsupported text, ambiguous target, failed fit or invalid controls | Reject unsupported modes and invalid control values before reservation. Fail lyric, fit or planning errors in the worker and release the reservation through the existing finalizer. |
| Stop while queued, planning or rendering | Check job status between chunks and before encoding. Cancel the child process, discard partial data and execute the existing user-stop release once. |
| Stop races completion | Call `JobStore.pass_stop_point` atomically after final PCM validation and before encoding. If stop won, discard. Otherwise the existing too-late behavior applies. |
| Duplicate delivery, shutdown or lost lease | Only the current claim can publish or settle. Reuse the existing heartbeat and `release_job_for_retry` on eligible interruptions. Keep the same job ID, reservation and snapshot. Fence stale attempts before final writes. |
| Invalid bundle, timeout, bad PCM or lost required artifact | Fail with a structured stage and reason. Never publish partial audio. Reuse existing release and billing-reconciliation paths. Preserve the special handling for an optional instrumental upload. |
| A newer take became current | Finish the older job with its own immutable output. Respect `_is_current_job`, existing settled-player checks and source job IDs. Never replace newer active audio. |

Report queued, prepare, render and encode progress through `update_job_progress`. Use a monotonic fraction of rendered frames with bounded update frequency. Do not revive a terminal job. Carry plan and render times, sample count, artifact version, drift diagnostics, route, queue wait and failure code in operational logs. Keep raw lyrics, control conversations and waveform data out of logs.

## 7. Reproducible audio checks

These two compact cases reproduce the listening audit without external scores. Every row is [MIDI, quarter-note duration, lyric text, syllabic position]. Begin at beat zero in measure 1 and accumulate durations. Both cases use a **pure female body**. The current Alto template (G3–D5) keeps these excerpts at written pitch. The original Tenor template moves them down 12 semitones and remains a regression case. A separate written-pitch test must keep every note unchanged.

```json
[
  {
    "language": "de", "bpm": 112,
    "notes": [
      [66,1,"Freu","begin"],
      [66,1,"de,","end"],
      [67,1,"schö","begin"],
      [69,1,"ner","end"],
      [69,1,"Göt","begin"],
      [67,1,"ter","middle"],
      [66,1,"fun","middle"],
      [64,1,"ken,","end"],
      [62,1,"Toch","begin"],
      [62,1,"ter","end"],
      [64,1,"aus","single"],
      [66,1,"E","begin"],
      [66,1.5,"ly","middle"],
      [64,0.5,"si","middle"],
      [64,2,"um,","end"]
    ]
  },
  {
    "language": "la", "bpm": 96,
    "notes": [
      [67,1,"A","begin"],
      [67,2,"des","middle"],
      [62,1,"te","end"],
      [67,1,"fi","begin"],
      [69,2,"de","middle"],
      [62,2,"les,","end"],
      [71,1,"lae","begin"],
      [69,1,"ti","end"],
      [71,1,"tri","begin"],
      [72,1,"um","middle"],
      [71,2,"phan","middle"],
      [69,1,"tes;","end"]
    ]
  }
]
```

**Reproduction procedure**

1. Use the reader, pipeline helpers and `chimera_sing.wasm` from commit `00fc331084b9215268c7524f5e82c762d7da9db3`. The reference WASM SHA-256 is `a78a956ba169ec07c035db31c08e089a1d8ff79c437a891b4cae67cdd6b7d6ed`. Record new worker build digests separately.
2. Convert beats to seconds by multiplying by 60 and dividing by BPM. Subtract adjacent absolute times for durations. Use the body `{"female":1,"child":0}`. Run `lyricsToSyllables` with the specified language. Mark punctuation from `breathAfter` and the final note as phrase ends. Run `fitOctave` with the Alto range and repeat with the original Tenor range.
3. Call `prepare` with 0.4 s lead, 0.6 s tail, 48 kHz, `vibrato: 0` and the singing source defaults. No preset calculation, overrides or extra gestures. Read up to 32,768 frames at a time. Require zero reader warnings, unknown IPA, no-sound symbols and ignored marks.
4. For this comparison alone, run the evaluation helper `encodeWav(samples, 48000)` with its default normalization. Compare the entire WAV byte sequence against the hashes below. For a new encoder, compare dry PCM, plans and timing before encoding separately. Investigate differences before replacing a reference.

| Case | Frames | Reference WAV SHA-256 |
| --- | ---: | --- |
| German · Ode an die Freude A · Alto | 459429 | `0ef99c46637640f802746fef0264b51df5ab8789df8daacdbbdc343303d8e34d` |
| Ecclesiastical Latin · Adeste Fideles A · Alto | 528000 | `76bd4158111d8dae8425edf1ddc637cf56760486cf4ba9fdf98b30cabb1404be` |
| German · Ode an die Freude A · Tenor | 459429 | `a5676e9eec2cd7f16fbd0d3e8bbacd224f0b88f98af9a13dac6af12205a7ca72` |
| Ecclesiastical Latin · Adeste Fideles A · Tenor | 528000 | `120894e334e1b7264efb9503142e0682fac60c9c5f0cc61daf0c6e89af241b4a` |

The reference hashes come from the SIG-247 listening audit. The worker tests compare normalized audio for each excerpt and fit template.

## 8. Acceptance and handoff

| ID | Required evidence |
| --- | --- |
| P1-01 | Match both reference vectors. Prove a written-pitch request retains the original MIDI range. Verify a new brightness or breathiness value changes PCM while keeping the note, lyric and repeat projection unchanged. |
| P1-02 | Cover a pickup consonant, leading rest, selected verse, accepted derived part, hidden note, tie, melisma, crossing tempo change, repeated section, unavailable repeat order, overlap and missing lyric. Verify one planned occurrence per accepted event after explicit tie merging. |
| P1-03 | Submit a valid quote, revise one field, reject stale confirmation, then confirm the replacement. Assert exactly one reservation, one CPU dispatch and no GPU calls including audio save. Exercise both standard and premium-eligible users. Verify the legacy DiffSinger routes independently. |
| P1-04 | Assert origin math within one PCM frame. Test a CHIMERA take with an existing zero-origin track and MIDI. Score time zero aligns after the shared lead. Start, seek, resume and replace a take without accumulating delay. Confirm WAV and decoded MP3 behavior with a click fixture. |
| P1-05 | Exercise stop before, during and after rendering, a duplicate task, lost lease, shutdown, expired version, malformed PCM, hung process, failed artifact upload and settlement retry. Verify at most one settlement, no late publication and no orphan renderer. |
| P1-06 | Test the 30 s DiffSinger boundary and the 60 s CHIMERA test boundary, an already-paid accompaniment, vocal-only request and a newer active take. Ensure the player keeps its current take and replay uses the old snapshot even after a score edit. |
| P1-07 | Run a complete German and Latin part at written pitch in an isolated environment. Record CPU seconds per audio minute, time to first block, wall time, peak memory, cancellation latency, diction issues and synchronization. Compare to configured lease, timeout and memory budgets. Attach evidence for the pilot decision. |
| P1-08 | Use a test-only Spanish reader and four compatible lyric rows in one 61 s parent. Trace S and T to premium GPU, A and B to CPU. Verify exactly four child IDs, two deliveries per queue without retries, 10 reserved vocal credits and one shared accompaniment if due. Reject a mismatched claim and GPU-only batch mode. |
| P1-09 | Change the configured unit after reservation. A 60 s CHIMERA plan plus 1 s padding still settles at the accepted 60 s unit. Check both single and parented jobs, duplicate completion, a missing rate, legacy DiffSinger data and one financial result per item. |
| P1-10 | Reverse completion order, fail one CPU child, drop a notification and exercise cancellation and recovery. Carry paid tracks into a user retry. Verify the new quote, one retried child, no duplicate accompaniment, and a correct partial receipt. |
| P1-11 | Decode mixed-rate exports, full and part mixes, carried stems and ZIP WAVs. Verify common click timing within one PCM frame before lossy encoding, aligned MIDI, intact pickups, correct credits and no double lead on reopen. |

Extend `tests/test_backend_api.py`, `test_job_dispatch.py`, `test_premium_synthesis_worker.py`, `test_stop_synthesis_stages.py`, `test_credits.py`, `test_synthesis_pricing.py` and focused CPU, projection and player tests. Include `test_sing_all_runner.py`, `test_sing_all_reconcile.py`, `test_sing_all_retry.py`, `test_sing_all_mix.py`, `test_sing_all_package.py`, `test_song_zip.py` and `test_credits_multi_item.py`. For local stack tests use an isolated emulator project on verified free alternate ports. Stop only processes started for the test.

**Rollback.** Disable CHIMERA discovery and new reservations first. Invalidate pending CHIMERA confirmations. Drain queued jobs with the matching bundle or terminate and release through normal finalization. Preserve playable historical audio, origin metadata, billing records and DiffSinger service. Retire the CPU route only when its jobs are terminal. Phase 2 requires a separate release decision.
