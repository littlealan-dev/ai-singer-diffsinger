# Phase 0 · Singer capabilities and quote contracts

[SIG-249](https://linear.app/sightsinger/issue/SIG-249/specify-multi-engine-singer-selection-and-chimera-single-part) · Child of [SIG-247](https://linear.app/sightsinger/issue/SIG-247/evaluate-alternatives-to-the-diffsinger-singing-synthesis-engine) · Proposed design · Updated 20 December 2026

[Architecture](sig-249-multi-engine-architecture.md) · [Phase 1](sig-249-phase-1-chimera-synthesis.md) · [Phase 2](sig-249-phase-2-chimera-deployment.md)

**Exit condition.** In an isolated test environment, the same chat request can select either engine, produce a verifiable quote and hand a frozen request to a test double. A Sing All fixture can bind multiple engines, different rates and per-row controls in one confirmation. No CHIMERA job can consume live credits or reach a GPU worker. No pilot singer appears in production.

## 1. Extend the existing manifest

Use the existing version 1 `voicebanks[]` list in `env/voicebank_manifest.{dev,prod}.json`. Introduce a discriminated reader before applying bank-specific validations. The following is a proposed test fixture. Production needs no new entry in this phase.

```json
{
  "id": "chimera_female_rehearsal",
  "name": "CHIMERA Rehearsal · Female",
  "engine": "chimera",
  "enabled": true,
  "profile_gender": "female",
  "supported_gender_presentations": ["female"],
  "languages": ["de", "la"],
  "language_details": {
    "de": {"label": "German", "aliases": ["Deutsch"]},
    "la": {"label": "Ecclesiastical Latin", "aliases": ["Church Latin"]}
  },
  "voice_colors": [],
  "body": {"female": 1, "child": 0},
  "fit_template": "alto",
  "synthesis_control_defaults": {"vibrato": 10}
}
```

* Preserve stable unique IDs, boolean `enabled`, normalized languages, names, images, role, gender presentation, priority and supported/optimal range semantics. A fit template never establishes a supported role or pitch range. Leave unverified claims out. An explicitly chosen eligible singer can sing a selected part without an inferred role match.
* An absent `engine` resolves to `diffsinger`. Accept explicit `diffsinger` or `chimera`. Reject null, misspellings, duplicate IDs and cross-engine fields before installation. Never reassign an existing ID to another engine.
* DiffSinger retains its storage, colors, speaker embeddings, pronunciation adapters, dictionaries, pitch expression and default validation. CHIMERA requires a body and nonempty languages backed by the selected reader. Require empty/absent colors and no default color, suffix, bank archive or learned model fields.
* Add optional `synthesis_control_limits` with the same key structure as controls and inclusive `min` and `max` leaves. A singer may narrow a defined numeric interval. A minimum equal to the maximum locks a value. Body weights are fixed by the profile unless a mix interval is explicitly configured. A narrower interval must contain its effective default. Reject unknown keys, invalid numbers, reversed intervals or defaults outside the interval. Missing limits inherit.
* Proposed switch `CHIMERA_ENABLED=false` by default. An entry is available only when enabled, the deployment allows it, and the matching runtime catalog and route are available. Phase 0 uses an isolated fake route. Use a deployment-level switch so cached catalogs cannot expose a singer across users. If availability differs by user later, filter after global caching and before every ID check.

**Discovery.** Filter the same eligible set for `/api/voicebanks`, MCP list/info, tool enums and LLM metadata. Keep disabled entries inaccessible even through direct ID lookup. Keep a separate DiffSinger-only selection for model baking, text packs, local bank discovery and birthday-name dictionary checks. Reject forged CHIMERA requests on those model-only paths. For Sing All, additionally require the separate server-side gate defined in [Phase 2](sig-249-phase-2-chimera-deployment.md) at discovery, quote, start and user retry. Keep all-DiffSinger jobs working with the gate off. The existing default voicebank remains unchanged.

## 2. Generate one catalog per engine version

Expose a read-only `catalog` call from the SightSinger Rust wrapper. Read the same public constants as [CHIMERA's upstream catalog](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/crates/chimera-wasm/src/api.rs#L226). The evaluation wrapper currently returns `unknown fn catalog`. The upstream pin is `ee2eb0281ac72d1f1dda711ede810908f28b05dc`. Make the compiled version and catalog come from the same build.

Generate a small versioned JSON artifact at build time. Include engine revision, wrapper revision, reader and control policy versions, defaults, bodies, target limits and exposed operations. Supplement engine data with documented UI bounds and the singing initialization below. Verify a deterministic digest against the packaged runtime in CI and on worker startup. A mismatch closes CHIMERA availability. The backend reads the artifact without launching WASM per chat. Keep per-vowel tables and raw gesture schedules available to the adapter outside the prompt.

### Dynamic LLM context

Send `engine_capabilities` once alongside the existing singer details. Keep the existing selected-bank override. A compact, deliberately partial example follows.

```json
{
  "engine_capabilities": {
    "diffsinger": {
      "controls": {
        "airiness": {"type": "number", "min": -100, "max": 100, "default": 0, "effect": "Higher adds breathiness through BREC"}
      }
    },
    "chimera": {
      "catalog_version": "ee2eb02-p1",
      "controls": {
        "breathiness": {"type": "number", "min": 0, "max": 1, "default": 0.15, "unit": "ratio", "bounds_source": "engine", "scope": "source", "writable": true, "effect": "Higher increases air leakage"},
        "pressure": {"type": "number", "min": 2, "max": 22, "default": 9, "unit": "cmH2O", "bounds_source": "ui", "scope": "source", "writable": true, "effect": "Higher increases breath pressure"},
        "vibrato": {"type": "number", "min": 0, "max": 80, "default": 35, "unit": "cents", "bounds_source": "sing_ui", "scope": "song", "writable": true, "effect": "Depth on held vowels"},
        "drift": {"type": "number", "min": null, "max": null, "default": 5, "unit": "cents", "bounds_source": "unknown", "scope": "source", "writable": false, "effect": "Slow pitch variation"}
      },
      "articulators": {
        "larynx": {"neutral": 0, "min": -1.6, "max": 1.6, "unit": "cm", "default_offset": 0, "bounds_source": "engine", "effect": "Positive raises the larynx"}
      }
    }
  },
  "voicebanks": [
    {
      "id": "chimera_female_rehearsal",
      "engine": "chimera",
      "languages": ["de", "la"],
      "body": {"female": 1, "child": 0},
      "fit_template": "alto",
      "voice_colors": [],
      "synthesis_control_defaults": {"vibrato": 10}
    }
  ]
}
```

Each definition supplies type, unit or enum, default or derivation, bounds and evidence, effect of increasing/decreasing, scope, write support and any interaction. Provide the effective values and narrower limits for the selected singer and current take as sparse differences from the catalog. Other singers need only ID, selection metadata and overrides. Keep the full catalog out of the preprocess role. Sing All style requests need only the controls of selected singers, shared once per engine. Test prompt size with one and fifteen profiles.

Build DiffSinger definitions from the existing MCP schema and its defaults. Retain the current top-level `voice_color`, `airiness`, `intensity`, `clarity`, `gender` and `articulation` arguments, including omission behavior and singer-specific colors. A tool field describing OpenUtau must never become a CHIMERA instruction.

### Complete source and song reference for the pinned build

[Voice source](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/crates/chimera/src/voice/human_voice.rs#L17) · [Play controls](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/src/ui/components/VoiceControls.tsx#L27) · [Sing controls](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/src/ui/components/SingPanel.tsx#L120)

| Wire key | Singing default | Interval or type | Meaning and application |
| --- | --- | --- | --- |
| `pressure` | 9 | 2–22 cmH₂O, UI | Lung pressure. Generic source starts at 7.2. |
| `tension` | 0.55 | 0–1, documented | Lax to pressed. Generic source starts at 0.5. |
| `breathiness` | 0.15 | 0–1, documented | Higher opens the folds further. |
| `brightness` | 0.25 | 0–1, documented | Higher sharpens fold closure. |
| `fry` | 0 | 0–1, documented | Vocal fry amount. |
| `roughness` | 0.1 | 0–1, documented | Jitter, shimmer and period doubling. |
| `voiced` | true | Boolean | False suppresses fold vibration. Show this consequence explicitly. |
| `drift` | 5 cents | Unknown | Slow pitch variation persists with vibrato off. |
| `vibratoDepth` | 0 | 0–120 cents, Play UI | Background source vibrato. |
| `vibratoRate` | 6 | 3.5–7.5 Hz, Sing UI | Modulation rate when depth is present. |
| `glide` | 0.06 s | 0.005–0.6 s, UI | Source pitch glide outside scored targets. |
| `f0` | First note in Hz | 40–1100 Hz, Play UI | Generic source starts at 110 Hz. Derive from the score after fitting. |
| `vibrato` | 35 cents, dev profiles 10 | 0–80 cents, Sing UI | Held-vowel target. Send zero explicitly for straight tone. |

The five normalized domains are documented by the engine. The UI intervals are proposed input limits for an internal pilot. Neither source establishes quality throughout the interval. `f0` is score-owned during a song. The separate scored glide is 30 ms with a 30 ms floor. Report scored glide, bend, bend glide, free tongue-tip mode and direct breath gate as unavailable for direct edits until the wrapper implements their distinct semantics. Never substitute `glide` for scored glide. For “no vibrato”, resolve both depths to zero and leave drift alone unless separately requested.

### Anatomy and articulation

The body controls `female` and `child` each span 0–1. For values f and c, the weights for male, female and child are (1−c)(1−f), (1−c)f and c. Use the engine's body blend and calibrated vowel targets. Derive body dimensions before applying explicit dimension overrides.

| Body | scale | pharynx | tongueRadius (cm) | lipWidth (cm) | foldLength | openPhase |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Male | 1 | 1 | 2.25 | 4.6 | 1 | 0 |
| Female | 0.9 | 0.88 | 2.2 | 4.4 | 0.67 | 0.13 |
| Child | 0.74 | 0.8 | 2.15 | 4 | 0.35 | 0.13 |

The six independent `bodyShape` fields have no complete upstream override intervals. Publish their actual values with unknown bounds. Direct overrides leave the vowel table calibrated to the body mix. The pilot's pure female body is fixed in its singer profile. Other profiles can explicitly allow bounded mix adjustments. The evaluation UI's default Alto is an 85% female blend. The listening matrix explicitly supplied pure bodies.

[Articulator specs](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/crates/chimera/src/control/articulators.rs#L24) give absolute limits for all bodies. Neutral is the reference posture. The resting tongue tip follows the jaw and tongue body dynamically.

| Key | Effect | Unit | Neutral | Min | Max |
| --- | --- | --- | ---: | ---: | ---: |
| `jaw` | Jaw opening | cm | 0.6 | -0.1 | 2.6 |
| `tbX` | Tongue body X | cm | 2.9 | 1 | 4.8 |
| `tbY` | Tongue body Y | cm | 6.85 | 4.8 | 9.2 |
| `ttX` | Tongue tip X | cm | 6.45 | 3.5 | 8 |
| `ttY` | Tongue tip Y | cm | 7.3 | 5 | 10.8 |
| `ttCurl` | Retroflex curl | normalized | 0 | 0 | 1 |
| `root` | Tongue root advance | cm | 0 | -1 | 1 |
| `lipAp` | Lip aperture | cm | 0.7 | -0.4 | 2.4 |
| `lipProt` | Lip protrusion | cm | 0.2 | -0.2 | 1.5 |
| `lipWidth` | Lip spread | normalized | 0.5 | 0 | 1 |
| `labiodental` | Lower lip against upper teeth | normalized | 0 | 0 | 1 |
| `velum` | Velopharyngeal port area | cm² | -0.15 | -0.25 | 1.4 |
| `larynx` | Larynx height | cm | 0 | -1.6 | 1.6 |
| `epilarynx` | Epilarynx narrowing | normalized | 0 | 0 | 1 |
| `ventricular` | False fold narrowing | normalized | 0 | 0 | 1 |
| `lateral` | Lateral channel opening | normalized | 0 | 0 | 1 |
| `dorsum` | Tongue dorsum depression | normalized | 0 | 0 | 1 |

An omitted hold leaves the target alone. An offset defaults to zero. For each planned value x and limits [a,b], an acceptable offset d satisfies a ≤ x+d ≤ b. Intersect those intervals across affected targets, including the resting posture used by the wrapper. Validate static bounds at quotation. The worker checks the affected targets while planning the render. Reject clipping, contradictory offset/hold pairs and edits with no applicable target. If the worker cannot realize the offset, fail the take and release its reservation. Keep `bodyShape.lipWidth` distinct from normalized articulator `lipWidth`.

### Control availability

Expose the entire inventory to the model. Generate writable fields only when supported by the selected profile, wrapper and validation policy. Known numeric domains, declared enums and explicit constraints make controls eligible. Unknown bounds, fixed profile values and score-derived keys carry reasons for being read-only. The proposed catalog supports source and held-vowel adjustments without a preset. An available hold or offset requires target validation. For optional timed source events and gestures, expose the 17 targets plus `abduction`, `closure`, `breath`, `f0` and `vibrato` with their scopes. Their time, ramp, strength and speed depend on a planned event. Reserve span-specific writes for the later pronunciation phase. No arbitrary gesture JSON, executable expressions or new upstream controls.

## 3. Resolve a request and present a quote

Add one optional `chimera` object to `prepare_synthesis_quote`, the preserved future synthesis request in `start_preprocess_voice_part_workflow`, and the default role's `synthesize` input. The orchestration layer consumes it before any MCP worker call. Leave the DiffSinger worker contract intact.

**Example quote arguments.** In this test score `P2` is the approved alto line. Copy the actual lyric object from the part. The illustration assumes the singer has already been selected in the UI.

```json
{
  "voicebank": "chimera_female_rehearsal",
  "part_id": "P2",
  "language": "de",
  "lyric_selection": {"id": "verse-1", "number": "1", "name": "Verse 1"},
  "expand_repeats": false,
  "chimera": {
    "pitch_policy": "written",
    "controls": {
      "brightness": 0.20,
      "breathiness": 0.23,
      "vibratoDepth": 0,
      "vibrato": 0
    }
  }
}
```

| Field | Contract |
| --- | --- |
| `voicebank` | Existing exact singer ID. No LLM-supplied engine, artifact version, credit amount or worker route. |
| `chimera.pitch_policy` | `written` by default or `fit` by explicit request. The worker computes the actual integer semitone shift. |
| `chimera.base_take_id` | Optional reference for a relative change. Resolve an owned, completed take on the same score version, part, lyric, language, order, singer and compatible control version. Require disambiguation if necessary. |
| `chimera.controls` | Optional sparse object of absolute native values. Map the 12 source keys to `source` and `vibrato` to the song. Keep `body`, `bodyShape`, `articOffsets` and `articHold` as named subobjects with enumerated keys when writable. |
| Existing flags | Keep verse selection, instrument assignments, UI override consent and repeat semantics. Accept only supported lyric modes. Return an actionable result for a generated solfège line without a compatible reader. |

**Schema generation.** Use closed objects with explicit properties from the catalog. Apply singer-specific validation server-side even if an LLM provider can only represent the union of several singers' fields. For one take reject arguments from another engine, unknown keys, invalid units, non-finite values, nulls, strings posing as numbers, booleans posing as numbers and out-of-range values. Never silently clamp. Keep numeric zero and boolean false. An omitted key inherits. To reset a value, explicitly send the effective profile default.

**Example generated JSON Schema.** This is the source and song portion of the rehearsal profile's `chimera` tool argument. Generate it from the catalog for quote, confirmation and preparation. When an articulator is writable, add closed `articOffsets` or `articHold` objects under `controls` using the applicable target rules above. Keep conditional checks in the server resolver.

```json
{
  "type": "object",
  "additionalProperties": false,
  "properties": {
    "pitch_policy": {"type": "string", "enum": ["written", "fit"]},
    "base_take_id": {"type": "string", "minLength": 1},
    "controls": {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "pressure": {"type": "number", "minimum": 2, "maximum": 22},
        "tension": {"type": "number", "minimum": 0, "maximum": 1},
        "brightness": {"type": "number", "minimum": 0, "maximum": 1},
        "breathiness": {"type": "number", "minimum": 0, "maximum": 1},
        "fry": {"type": "number", "minimum": 0, "maximum": 1},
        "roughness": {"type": "number", "minimum": 0, "maximum": 1},
        "voiced": {"type": "boolean"},
        "vibratoDepth": {"type": "number", "minimum": 0, "maximum": 120},
        "vibratoRate": {"type": "number", "minimum": 3.5, "maximum": 7.5},
        "glide": {"type": "number", "minimum": 0.005, "maximum": 0.6},
        "vibrato": {"type": "number", "minimum": 0, "maximum": 80}
      }
    }
  }
}
```

**Resolution order**

1. Use the current authorization, active target, complex-part, verse and lyric checks. A complex original still needs the existing preparation and user review. Carry proposed changes through that workflow, then resolve them again for the accepted part.
2. Apply the UI singer choice and existing `confirmed_voicebank_override` rules. Resolve the final ID against current eligibility, then check language and reader support. Never trust a model's engine choice. An unsupported forced choice stops with supported alternatives.
3. Resolve engine singing defaults → singer overrides → compatible reference take if requested → explicit changes. For a relative take preserve its pitch policy unless explicitly changed. Defer computing the shift to the worker. A new request without a reference starts from the profile. A conversational adjustment never updates the manifest.
4. Compare effective settings with the reference. Recheck required relationships such as both vibrato depths. Validate the language, pitch policy, duration and static parameter limits before pricing and again at confirmation. Reserve lyric processing and planning for the worker.
5. Add a server-owned CHIMERA block to the canonical render choices **only for CHIMERA**. Include engine, pinned runtime and reader revisions, capability and profile digests, body, full effective controls, pitch policy, fit template if used, plus the referenced job ID when applicable. The digest covers the accepted musical input and any automatic choices. Keep the existing part, language, bank, lyric, repeats, solfège and instrument fields. Bind the existing score ID and version through the quote.
6. Normalize finite numbers to the declared type, including negative zero. Sort maps using the existing `canonical_render_choices_hash`. Omission and an explicit default yield one identity when the resulting sound and reference are identical. Exclude display labels, translations and fresh timestamps. Do not insert new keys into the legacy DiffSinger hash.
7. Calculate the vocal estimate with the resolved engine's unit and apply the existing instrumental rules. Return `quote_ready` with the usual `render_choices` plus a display summary of effective settings, changed values and the pitch policy. Keep a separate, replayable projection of accepted tool inputs for the LLM. Never ask it to author or copy server-only fields into a tool call.

### Confirmation behavior

Generate the CHIMERA control rows from the validated server summary. The LLM may describe intent and localize labels. The server renders the actual values and units. Extend structured quote validation and the offline presenter. Keep the six existing DiffSinger style fields and the replacement and confirmation notices. Show the server-priced vocal unit and amount.

| Illustrative rows in the quote | Display |
| --- | --- |
| Voice and part | CHIMERA Rehearsal · Female, Alto, verse 1 |
| Diction | German |
| Brightness | 0.25 → 0.20 |
| Breathiness | 0.15 → 0.23 |
| Vibrato | Off, both depths 0 cents |
| Pitch and repeats | As written, 0 semitones, written order |
| Vocal estimate, example rate only | 61 s at 60 s per credit → 2 credits |

The full table also shows the existing score-based duration estimate, credit breakdown and balance. Show the target template for fit. The user confirms only a successfully presented quote on a later turn. The model sends that `quote_id` and the same public arguments using the existing score injection path. Validate the owner, session, active presented ID, presentation turn, expiry, score version, UI selection, eligibility and render hash before reservation. A changed value or version returns `synthesis_quote_refresh_required` and a fresh confirmation. Unsupported or revoked choices return `action_required`. Neither path queues audio or reserves credits. Do not authorize an older quote after a failed edit.

### Vocal pricing contract

Use one server function to resolve seconds per credit from the validated engine, then pass that unit to the existing duration arithmetic. Proposed setting `CHIMERA_VOCAL_CREDIT_DURATION_SECONDS` is a positive integer in the API settings. **60 s is a test value. Production is TBC.** An absent, zero, negative, fractional or invalid setting makes new CHIMERA quotes unavailable. Preserve DiffSinger's existing `VOCAL_CREDIT_DURATION_SECONDS = 30`. Selecting a premium GPU changes no rate. The LLM, singer manifest, client and worker cannot supply or override a rate. A higher seconds-per-credit value lowers the charge for longer takes.

For a positive billable take use `max(1, ceil(normalized_seconds / unit_seconds))` with the existing 1 ms precision. Validate finite, positive durations before quoting. Apply the minimum once per billable take. Failed, skipped, released and previously paid carried takes add no new vocal charge. Keep the existing zero-duration settlement behavior for legacy jobs. Price each take independently, including two modes on one row. Sum the rounded credits. Keep instrumental pricing at 120 seconds per credit once per eligible scope. Preserve separate mix and export pricing.

| Billable seconds per take | DiffSinger at 30 s | CHIMERA at 60 s, illustrative |
| ---: | ---: | ---: |
| 1 | 1 | 1 |
| 30 | 1 | 1 |
| 30.001 | 2 | 1 |
| 60 | 2 | 1 |
| 60.001 | 3 | 2 |
| 61 | 3 | 2 |
| 120 | 4 | 2 |

**Price binding.** Keep sound identity independent of price. Compute a server-owned `pricingDigest` over the ordered billable items and total. Include stable item identity, component scope and credits. For each vocal take include engine, seconds per credit, pricing version and estimated milliseconds. Include the applicable unit even if rounding yields an unchanged total. Sort by stable item ID. Omit newly generated child IDs. Store the price alongside the immutable quote and compare it independently of the render or choices hash.

| Boundary | Required data and check |
| --- | --- |
| Estimate | Add optional `voicebank` to `GET /sessions/{session_id}/synthesis-estimate`. Resolve it as in chat. Omitted legacy selection retains the DiffSinger estimate. Pass the resolved unit into `estimate_synthesis_credits` and `calculate_synthesis_credit_breakdown`. Emit the actual `vocal_part.pricing_unit_seconds`. |
| Single quote | Extend `create_synthesis_quote` to persist `engine`, `vocalPricingUnitSeconds` and `pricingDigest` alongside `pricingVersion`, duration and component credits. Generate the display from saved values. |
| Sing All | Store `engine`, `unitSeconds`, `pricingVersion`, `estimatedSeconds` and `creditsReserved` on each take. Bind the full item list and price digest to the parent quote. Show units and subtotals per row or engine, the grand total and remaining balance. |
| Confirm and reserve | Recompute with current eligibility, price and choices. Compare against the presented record before creating any hold. Recheck the approved policy in the reservation transaction. Any affected change requires a new quote and consent, even at equal totals. |
| Reservation and job | Carry the vocal unit as `pricingUnitSeconds` with engine, pricing version and digest on each reservation and in the matching snapshot. Store any instrumental component separately. The durable reservation governs settlement. |

Unexpired legacy DiffSinger quotes without the new fields retain their existing hash and 30-second rate. Allow that interpretation only for known legacy DiffSinger records. Reject missing or inconsistent price data for new CHIMERA records. A change to the CHIMERA rate cannot invalidate a DiffSinger-only quote.

### Sing All quote and confirmation

1. Keep the existing card, one language, verse and repeat order, `rows[].voice` selection and one explicit start action. Resolve each included row by ID. A requested unavailable singer must produce an actionable choice. Never silently replace a user's selection. Only recommend singers eligible for that row. Use an isolated Spanish fixture with both engines for testing.
2. Generate the style schema per selected row ID. DiffSinger keeps `voiceColor`, `airiness`, `clarity`, `gender` and `intensity`. A CHIMERA row uses the validated `chimera` shape above. Resolve sparse changes against that singer's defaults. Bind row, engine, catalog revision and singer to style caches. Display the exact changes and pitch policy on the card. Revalidate and rebuild affected rows after any singer change.
3. Expand included rows to `take:{rowId}:{mode}` using `build_items`. Bind each to the accepted musical line, verse, mode, effective controls and price. Use the shared duration and the engine’s credit unit. The runner loads the verse before dispatch even on a fresh upload or when another verse was previously selected. Only the worker plans the take (SIG-254). For a pending split, require preparation and review first. Reject unsupported solfège, including automatic substitution for a wordless row. Suggest an eligible singer or supported mode and require an explicit choice. Preserve existing DiffSinger-only preparation.
4. Extend `choices_hash` for CHIMERA-containing parents with the validated per-take choices. On `POST /sing-all/jobs` re-materialize from the saved quote and recheck content, eligibility, available routes, styles and price digest. Return `quote_changed` before reserving anything on a mismatch. Reuse `job_from_quote` and `create_job_with_reservations` for one parent and one transaction with per-take holds. Keep the card's confirmation flow separate from chat's later-turn check.
5. Transport retries retain the existing reservation. A user-requested retry creates a new parent. Carry successful takes at zero. For failed CHIMERA takes recheck eligibility and price at the current rate. Bind the displayed retry quote ID, score version, attempted items and price digest to the retry start. Reject changes between preview and start. Retain existing DiffSinger retry amounts and paid mix rules.

## 4. Implementation map

| Area | Existing anchors | Change |
| --- | --- | --- |
| Catalog and eligibility | `src/api/voicebank_cache.py`, `src/api/voicebank.py`, `src/backend/main.py` | Discriminate entries and share filtering. Preserve list and info compatibility. Invalidate process caches on a deployment/catalog revision. |
| Build consumers | `scripts/bake_voicebanks.py`, `scripts/build_voicebank_text_packs.py`, `missing_baked_voicebanks` | Process only DiffSinger assets. Verify existing production checks remain strict. |
| Tools and prompt | `src/mcp/tools.py`, `src/backend/llm_prompt.py`, `src/backend/config/system_prompt.txt` | Emit the catalog once, preserve selected singer metadata and describe native units. Keep color and OpenUtau instructions scoped to DiffSinger. |
| Orchestration | `src/backend/orchestrator.py` | Extend `_get_voicebank_details`, ID enums, `_build_preprocess_workflow_planning_context`, `_quote_synthesis`, the confirmation branch and `_synthesis_render_choices`. Route before DiffSinger color normalization. |
| Quotes | `src/backend/credits.py`, `src/backend/quote_presentation.py` | Preserve existing quote storage and consent checks. Separate canonical values from the model's public replay fields and display changes. |
| Pricing | `src/backend/synthesis_pricing.py`, `src/backend/config/__init__.py`, `src/backend/credits.py`, `src/backend/main.py` | Resolve the engine unit once per item. Carry it into the single estimate, quote, reservation and completion. |
| Sing All | `src/backend/sing_all.py`, `sing_all_judgment.py`, `sing_all_store.py`, `main.py`, `ui/src/components/SingAllCard.tsx`, `ui/src/api.ts` | Extend row schemas, `build_items`, `quote_lines`, card and retry display. Validate the entire quote before reserving. |

## 5. Acceptance tests

| ID | Test and expected result |
| --- | --- |
| P0-01 | Load the actual dev and production manifests. Compare flag-off discovery, schema, prompt and canonical DiffSinger quote hashes to fixtures from `33a7dca`. Cover a color bank and Qixuan's partial defaults. An outstanding legacy quote still confirms. |
| P0-02 | Reject duplicate IDs, unknown engines, unsupported language readers, invalid limits, disabled IDs and cross-engine fields. A mixed manifest passes asset checks without a CHIMERA archive. |
| P0-03 | Compare the generated artifact with the pinned Rust constants, 12 source fields, 17 articulators and three bodies. Verify zero overrides, the 9 and 0.55 singing defaults, per-singer narrowing and unknown bounds. A runtime mismatch hides only CHIMERA. |
| P0-04 | With 15 fixture profiles, shared definitions occur once. A forced language mismatch cannot silently change singers. A CHIMERA ID cannot enter a model-only reader or a gated-off Sing All job, including via direct calls and retries. |
| P0-05 | Replay the German example through direct and prepared-part paths. Check numeric rows and both vibrato depths. Reject an omitted, added or altered quote row. Confirm only on a later turn. |
| P0-06 | Vary one choice at a time, including pitch policy, control, UI selection, reader version and score version. Verify requote or action required, zero reservation and zero dispatch. Reordered keys and equivalent defaults produce identical canonical choices. |
| P0-07 | Resolve a relative request against an owned take. Preserve other values. Reject missing, ambiguous, foreign or incompatible references. A fresh request reverts to profile defaults. |
| P0-08 | Force failure in confirmation, stale availability or disabled rollout. The fake renderer records zero unconfirmed calls. Valid single confirmation produces exactly one frozen request. |
| P0-09 | Exercise every rate boundary above, two positive short takes, invalid settings, unchanged DiffSinger estimates and a second CHIMERA test setting of 45 s. A 60 s take changes from 1 to 2. Reject forged price or engine fields. |
| P0-10 | Quote four 61 s lyric takes, two per engine. Assert 10 vocal credits, 11 with one unpaid accompaniment and no mixes. Verify per-row controls, changed singer, unsupported mode, pending split and one card confirmation. |
| P0-11 | Change the unit between quote and start, including a 1 s example with equal totals. Require renewed consent and zero holds. Repeat on the retry card. Preserve all-DiffSinger legacy quotes. |

Extend `tests/test_voicebank_cache.py`, `test_bake_voicebanks.py`, `test_mcp_tools_schema.py`, `test_llm_prompt.py`, `test_language_selection.py`, `test_quote_presentation.py`, `test_credits.py` and `test_backend_api.py`. Include focused catalog and resolver tests. Include `test_synthesis_pricing.py`, `test_sing_all_price.py`, `test_sing_all_quote.py`, `test_sing_all_retry.py` and existing Sing All guard tests. Disable the flag and restart catalog readers to roll back this phase.
