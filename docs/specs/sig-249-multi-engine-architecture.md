# SightSinger multi-engine singing architecture

[SIG-249](https://linear.app/sightsinger/issue/SIG-249/specify-multi-engine-singer-selection-and-chimera-single-part) · Child of [SIG-247](https://linear.app/sightsinger/issue/SIG-247/evaluate-alternatives-to-the-diffsinger-singing-synthesis-engine) · Proposed design · Updated 20 December 2026

**Each take gets its engine and vocal rate from the selected singer ID.** The manifest maps `voicebank` to `engine`. The backend selects the controls, pricing unit and worker. A single-part request creates one take. Sing All can combine different singers under one quote, one confirmation and one parent job.

| Read next | Deliverable | Exit |
| --- | --- | --- |
| [Phase 0 · Singer capabilities and quotes](sig-249-phase-0-singer-capabilities.md) | Singer resolution, per-take rates and quote contracts | Single and mixed quotes bind validated settings and prices. Legacy DiffSinger quotes remain valid. |
| [Phase 1 · Internal CHIMERA synthesis](sig-249-phase-1-chimera-synthesis.md) | CPU rendering, child routing, settlement and shared timing | A real single take plays in sync. An isolated mixed parent proves both routes, partial retry and aligned exports. |
| [Phase 2 · Deployment and controlled pilot](sig-249-phase-2-chimera-deployment.md) | Production services, pricing approval and independent rollout switches | Launch eligible single parts first. Verify mixed Sing All in staging and keep its public release separately gated. |

This design supersedes the earlier rollout's separate CHIMERA catalog, explicit engine selection and named style proposals. The historical [SIG-247 evaluation](https://github.com/littlealan-dev/ai-singer-diffsinger/tree/00fc331084b9215268c7524f5e82c762d7da9db3/scripts/eval/sig247_chimera) remains a reproducible comparison.

## What a singer experiences

> Sing the alto part in German. Make it warmer and a little more airy. Keep vibrato off.

1. SightSinger resolves the accepted alto line and lyric verse. It offers only eligible singers. A selected compatible singer remains selected.
2. The LLM chooses that singer's ID. For a CHIMERA singer it could propose brightness 0.25 → 0.20 and breathiness 0.15 → 0.23. These values illustrate a single interpretation. No preset, fixed phrase mapping or automatic change of pitch is involved.
3. The server validates the proposed values, preserves zero vibrato and prices the existing single-part request. The quote shows the voice, language, part, verse, changed controls, pitch decision, repeat order, duration and credits. The user can revise the request before confirming.
4. On a later confirmation turn, the server checks the presented quote and queues a single job. The chosen renderer supplies dry audio. The existing player, storage and credit lifecycle deliver the take.
5. “A little less airy than that take” starts from the referenced take's effective values. A new quote might change breathiness from 0.23 to 0.19 while preserving brightness 0.20. The original take, manifest defaults and every other singer stay unchanged.

## One choir, two renderers

Sing All already assigns a singer to each row and a child ID to each take. A take is one included row in one mode, for example Alto with lyrics. A row requested with both lyrics and solfège may produce two takes. Keep the current parent, score preparation, progress, stop, receipt and packaging flow.

```text
             Sing All card · one language · one score order
                                |
             per-row singer, controls, eligibility and price
                                |
             confirm -> reserve all items in one transaction
                                |
                      existing Sing All parent
                      /                       \
       Soprano, Tenor · DiffSinger      Alto, Bass · CHIMERA
           premium GPU queue             dedicated CPU queue
                  |                              |
              GPU worker                     CPU worker
                  \                              /
            per-child audio, timing and credit outcome
                                |
              sing-all-reconcile -> existing API runner
                                |
                 player, aligned mixes, stems and ZIP
```

The example assumes eligible singers for the same language and the current `sing_all` premium policy. Resolve each child independently. Workers may finish in any order. The parent collects results by child ID and packages successful takes after all requested takes reach a final state. A retry can reuse successful takes at zero additional vocal cost.

### What one credit buys

Keep the shared duration formula. For each positive vocal take, normalize the billable seconds to milliseconds, divide by that engine's seconds per credit and round up to at least one credit. Add the rounded amounts. Preserve separate accompaniment and mix rules.

| Vocal engine | Source of seconds per credit | Status |
| --- | --- | --- |
| DiffSinger | Existing `VOCAL_CREDIT_DURATION_SECONDS` | 30 s, standard and premium |
| CHIMERA | Proposed API setting `CHIMERA_VOCAL_CREDIT_DURATION_SECONDS` | **TBC**. Use 60 s only in examples and isolated tests. |

For a 61-second SATB excerpt, the two DiffSinger takes cost 3 credits each. At the illustrative CHIMERA rate, the other two cost 2 each. The vocal estimate is **10 credits**. With one newly chargeable accompaniment at 120 seconds per credit and no mixes, the total is **11 credits**.

The API owns the rates. Keep them outside singer profiles, `engine_capabilities`, LLM-writable fields and worker routing. Show the applicable rate on the quote. A changed rate before confirmation requires a fresh quote. After reservation the stored unit applies through settlement and transport retries. [Phase 0](sig-249-phase-0-singer-capabilities.md) defines this contract and the boundaries for new user-requested retries.

## Where the engines separate

```text
Upload / edit / prepare a line / accept the derived score
                       |
        singer ID + lyric line + musical choices
                       |
       manifest lookup and engine capabilities
                       |
         validate controls and pitch policy
                       |
       price -> present -> confirm -> reserve
                       |
            immutable job and score
              /                  \
   DiffSinger worker           CHIMERA CPU worker
   existing MCP pipeline       selected line in seconds
   bank phonemes               language reader and IPA
   duration, pitch, variance   song planner and gestures
   acoustic model, vocoder     HumanVoice physical model
              \                  /
           dry audio + timing + outcome
                       |
        encode, store, settle, publish to player
```

### Shared before rendering

Keep the current parsed score, active part or approved derived part, lyric selection, tempo events, rests, ties, melismas, repeat choice and instrumental assignments. Keep ownership, entitlement, quote presentation, reservation, job IDs, progress, cancellation and settlement in the backend. Each phase extends the current orchestrator at a small number of call sites.

The shared input stops at **musical intent**. The server snapshots the exact score and confirmed choices. Only CHIMERA needs a projection of that score into timed sung notes. DiffSinger keeps its current score payload and model-specific processing. A common phoneme alphabet, timing model or performance planner would add dependencies to this launch.

### Engine-specific operations

| Responsibility | DiffSinger | CHIMERA |
| --- | --- | --- |
| Singer identity | Existing bank ID and assets | Manifest ID, body blend and range metadata |
| Parameters | Existing flat controls, voice colors and bank defaults | Shared native definitions plus explicit profile and take overrides |
| Language | Existing dictionaries and bank checks | Reader and script coverage declared for the pinned runtime |
| Pronunciation | Existing bank adapters and phonemes | Reader → IPA syllables → optional future corrections → planner → optional targeted gesture edits |
| Execution | Standard or premium GPU route | Dedicated CPU route, pinned JS and Rust/WASM |
| Audio | Existing sample rate and timeline | 48 kHz mono with explicit score origin and render bounds |

Start with three small operations. `describe(engine)` supplies the shared catalog. `resolve(singer, choices, score)` runs server-side before pricing and again before reservation. `render(frozen_request, progress, stop)` runs only on the assigned worker. These are responsibilities that can stay in existing functions until a second implementation needs extraction.

### Shared after rendering

The success contract carries dry mono samples, sample rate, timing metadata and warnings. The other outcomes are `action_required`, stopped and failed. The common job flow owns encoding policy, lossless source retention, output paths, instrumental MIDI, credit finalization and current-take protection. Worker-specific code can encode locally to avoid a cross-worker waveform transfer. Preserve the existing DiffSinger return shape and player behavior.

## Deployment boundary

**Add one private Cloud Run CPU service and one Cloud Tasks queue.** The existing API remains the only singer-facing endpoint. It resolves the manifest, validates controls and prices the selected duration at the singer’s engine rate. A confirmed CHIMERA job goes to `chimera-synthesis-jobs` in `us-east4`, then to `sightsinger-chimera-worker`. The worker runs the pinned JS and Rust/WASM renderer inside the authenticated task request. It writes the take through the existing Firestore and Cloud Storage flow. The browser gets progress and finished audio through SightSinger. No model download or synthesis in the browser is required.

Resolve CHIMERA before applying premium policy to the remaining DiffSinger takes. The standard and premium DiffSinger queues keep their GPU routes. The new queue gives CPU rendering a separate concurrency limit, retry budget and rollback path. The API pins the bundle version. Only the CPU worker projects notes, phonemizes and plans the selected performance, once per render attempt. Both worker types notify the existing Sing All reconciliation queue for parented takes. Use per-take dispatch for any parent containing CHIMERA. The alternative GPU-only `render_job` transport cannot run this combination.

[Phase 1](sig-249-phase-1-chimera-synthesis.md) proves this arrangement in isolation. [Phase 2](sig-249-phase-2-chimera-deployment.md) defines the service diagram, identities, runtime settings, production rollout and recovery procedure. Production activation requires a separate release decision.

## Ownership and versioning

| Record | Source of truth | Rule |
| --- | --- | --- |
| Singer entry | Environment voicebank manifest | Stable ID, availability, engine, languages, range and explicit overrides. Missing engine on a legacy entry means `diffsinger`. |
| `engine_capabilities` | Backend catalog keyed by engine and version | Send each definition once. Keep the pinned runtime, units, limits and stage of application traceable. |
| Proposed adjustment | LLM tool arguments | Only requested choices. The server owns effective values, price, versions and routing. |
| Accepted render | Presented quote and immutable job snapshot | Bind all sound-affecting choices. A worker retry uses the same snapshot. A change of sound needs a new quote. |
| Vocal price | Server quote, then durable reservation for each take | Bind the engine, rate, pricing version, estimated duration and credits. The accepted rate survives configuration changes. |
| Completed take | Existing job and player metadata | Keep the score freshness signature separate from render identity. Preserve version and effective controls for a later comparison. |

**Compatibility.** Existing manifests, old jobs and unexpired DiffSinger quotes keep their wire shape. The flag-off path omits CHIMERA from discovery, prompts and tools. An explicit unknown engine, a disabled ID or an incompatible worker yields a visible error. Never substitute the default singer or silently change languages.

## Pilot boundary and evidence

Use German (`de`) and Ecclesiastical Latin (`la`) with one pure female body as the internal reference. Both development profiles start from written notes with 10 cents of held-vowel vibrato and zero background vibrato. A user may explicitly request whole-octave range fitting. The female rehearsal profile uses Alto fitting (G3–D5) for its preferred vocal tone. The template guides octave selection and leaves the body and pronunciation settings unchanged.

The [listening matrix](https://linear.app/sightsinger/document/sig-247-chimera-rehearsal-readiness-6fe2d42ed834) used short excerpts. At written pitch the female results were 80.5 for German and 83 for Latin. The higher Auto scores involved octave shifts. The test supports an internal rehearsal candidate. Full-length quality, limits by register, CPU cost and fluent review remain open. The [production manifest](../../env/voicebank_manifest.prod.json) at `33a7dca` enables DiffSinger for English, Spanish, Japanese, Thai and Mandarin. There is **no shared launch language** with the two proposed CHIMERA pilots. Use Spanish as an isolated mixed test after packaging a test reader and eligible profile. Keep the German and Latin pilot unchanged. A shared language needs independent approval for mixed use.

## Later pronunciation feedback

Keep stable references from a played occurrence to the selected note, syllable and planned segment. A future Italian double-R retry can identify only the matched spans, apply an approved language rule pack, then apply a take-local change before synthesis. Preserve the original notes, timing and unaffected words. Changes to durations belong before planning. Local gesture edits belong after planning and before scheduling.

A future attempt record can link the source and result jobs, changed spans, requested and applied values, rule version, diagnostics and rating. Keep any consented conversation data separate. A user preference changes one take. Promotion to a shared rule requires held-out material, regression checks, listening review, versioning and rollback. These phases leave conversation collection, automatic promotion and upstream engine changes out of scope. Phase 3 can open mixed Sing All to users after the Phase 2 checks and a separate release decision.
