# SightSinger multi-engine singing architecture

[SIG-249](https://linear.app/sightsinger/issue/SIG-249/specify-multi-engine-singer-selection-and-chimera-single-part) · Child of [SIG-247](https://linear.app/sightsinger/issue/SIG-247/evaluate-alternatives-to-the-diffsinger-singing-synthesis-engine) · Proposed design · Updated 20 December 2026

**A singer ID selects the renderer.** Keep the existing picker, single-part chat, quote and take lifecycle. Add `engine` to the singer manifest. The backend derives the engine from the selected `voicebank`, tells the LLM which parameters apply and gives exactly one renderer the confirmed score and controls.

| Read next | Deliverable | Exit |
| --- | --- | --- |
| [Phase 0 · Singer capabilities and quotes](sig-249-phase-0-singer-capabilities.md) | Shared discovery, direct controls and a bound request | An offline quote can be confirmed against a test renderer. Existing DiffSinger quotes remain valid. |
| [Phase 1 · Internal CHIMERA synthesis](sig-249-phase-1-chimera-synthesis.md) | Real CPU rendering of a single accepted part | An internal user can hear, stop and retry a take in sync with the score. |
| [Phase 2 · Deployment and controlled pilot](sig-249-phase-2-chimera-deployment.md) | Production topology, release gates and rollback | A verified CPU route can be opened to an opt-in cohort and independently disabled. |

This design supersedes the earlier rollout's separate CHIMERA catalog, explicit engine selection and named style proposals. The historical [SIG-247 evaluation](https://github.com/littlealan-dev/ai-singer-diffsinger/tree/00fc331084b9215268c7524f5e82c762d7da9db3/scripts/eval/sig247_chimera) remains a reproducible comparison.

## What a singer experiences

> Sing the alto part in German. Make it warmer and a little more airy. Keep vibrato off.

1. SightSinger resolves the accepted alto line and lyric verse. It offers only eligible singers. A selected compatible singer remains selected.
2. The LLM chooses that singer's ID. For a CHIMERA singer it could propose brightness 0.25 → 0.20 and breathiness 0.15 → 0.23. These values illustrate a single interpretation. No preset, fixed phrase mapping or automatic change of pitch is involved.
3. The server validates the proposed values, preserves zero vibrato and prices the existing single-part request. The quote shows the voice, language, part, verse, changed controls, pitch decision, repeat order, duration and credits. The user can revise the request before confirming.
4. On a later confirmation turn, the server checks the presented quote and queues a single job. The chosen renderer supplies dry audio. The existing player, storage and credit lifecycle deliver the take.
5. “A little less airy than that take” starts from the referenced take's effective values. A new quote might change breathiness from 0.23 to 0.19 while preserving brightness 0.20. The original take, manifest defaults and every other singer stay unchanged.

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

**Add one private Cloud Run CPU service and one Cloud Tasks queue.** The existing API remains the only singer-facing endpoint. It resolves the manifest, runs a bounded planning check and shows the quote. A confirmed CHIMERA job goes to `chimera-synthesis-jobs` in `us-east4`, then to `sightsinger-chimera-worker`. The worker runs the pinned JS and Rust/WASM renderer inside the authenticated task request. It writes the take through the existing Firestore and Cloud Storage flow. The browser gets progress and finished audio through SightSinger. No model download or synthesis in the browser is required.

The standard and premium DiffSinger queues keep their GPU routes. The new queue gives CPU rendering a separate concurrency limit, retry budget and rollback path. The API and worker share one versioned planner bundle so a confirmed plan can be checked again at execution.

[Phase 1](sig-249-phase-1-chimera-synthesis.md) proves this arrangement in isolation. [Phase 2](sig-249-phase-2-chimera-deployment.md) defines the service diagram, identities, runtime settings, production rollout and recovery procedure. Production activation requires a separate release decision.

## Ownership and versioning

| Record | Source of truth | Rule |
| --- | --- | --- |
| Singer entry | Environment voicebank manifest | Stable ID, availability, engine, languages, range and explicit overrides. Missing engine on a legacy entry means `diffsinger`. |
| `engine_capabilities` | Backend catalog keyed by engine and version | Send each definition once. Keep the pinned runtime, units, limits and stage of application traceable. |
| Proposed adjustment | LLM tool arguments | Only requested choices. The server owns effective values, price, versions and routing. |
| Accepted render | Presented quote and immutable job snapshot | Bind all sound-affecting choices. A worker retry uses the same snapshot. A change of sound needs a new quote. |
| Completed take | Existing job and player metadata | Keep the score freshness signature separate from render identity. Preserve version and effective controls for a later comparison. |

**Compatibility.** Existing manifests, old jobs and unexpired DiffSinger quotes keep their wire shape. The flag-off path omits CHIMERA from discovery, prompts and tools. An explicit unknown engine, a disabled ID or an incompatible worker yields a visible error. Never substitute the default singer or silently change languages.

## Pilot boundary and evidence

Use German (`de`) and Ecclesiastical Latin (`la`) with one pure female body as the internal reference. Start from written notes with both vibrato depths zero. A user may explicitly request whole-octave range fitting. The Tenor fit template produced strong listening results with this anatomy. Selecting it does not change the body or imply that the singer covers a validated tenor range.

The [listening matrix](https://linear.app/sightsinger/document/sig-247-chimera-rehearsal-readiness-6fe2d42ed834) used short excerpts. At written pitch the female results were 80.5 for German and 83 for Latin. The higher Auto scores involved octave shifts. The test supports an internal rehearsal candidate. Full-length quality, limits by register, CPU cost and fluent review remain open. The other languages and profiles remain evaluation data.

## Later pronunciation feedback

Keep stable references from a played occurrence to the selected note, syllable and planned segment. A future Italian double-R retry can identify only the matched spans, apply an approved language rule pack, then apply a take-local change before synthesis. Preserve the original notes, timing and unaffected words. Changes to durations belong before planning. Local gesture edits belong after planning and before scheduling.

A future attempt record can link the source and result jobs, changed spans, requested and applied values, rule version, diagnostics and rating. Keep any consented conversation data separate. A user preference changes one take. Promotion to a shared rule requires held-out material, regression checks, listening review, versioning and rollback. Phases 0–1 introduce no conversation collection, automatic promotion, multi-part CHIMERA, new pricing model or upstream engine patch.
