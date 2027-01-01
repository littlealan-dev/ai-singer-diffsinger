# Apply singer-specific style controls in Sing All and chat

[SIG-257](https://linear.app/sightsinger/issue/SIG-257/sing-all-fails-to-apply-a-style-note-when-chimera-singers-are-selected) · Bug under [SIG-249](sig-249-multi-engine-architecture.md) · Proposed · 21 December 2026

**Outcome.** Applying “choir style, rounder sound” to the four German parts in *Ode to Joy* returns a reviewable quote. The user sees each singer’s actual parameter changes before confirming. Adding a singer or registering another engine requires no edits to the static style instructions.

## Reproduce the failure

1. On the local integration branch at `f66e704`, load `assets/test_data/Beethoven_-_Ode_to_Joy_9th_Symphony_CPDL_SJC.mxl` and request Sing All in German.
2. Keep CHIMERA Rehearsal · Female for Soprano and Alto and CHIMERA Rehearsal · Male for Tenor and Bajo.
3. Open Customize, enter `choir style, rounder sound` and press **Apply**.

The initial quote succeeded. At 00:49:46 and 00:51:52 UTC on 21 December, both Apply requests returned HTTP 200 from `POST /sing-all/quote`. The card displayed “The style couldn't be applied.” The backend maps a caught `StyleUnavailable` to `blocked = "style_unavailable"`. This occurs before synthesis.

### Evidence and confidence

- **Confirmed prompt mismatch.** [style_judgment](../../src/backend/sing_all_judgment.py#L432) appends CHIMERA instructions to a local prompt used for the cache key. The callback passes the question and schema. [The orchestrator](../../src/backend/orchestrator.py#L7211) rebuilds the static text independently. The captured dynamic payload contains the CHIMERA catalog, while the delivered static instructions demand DiffSinger fields on every row.
- **Likely request rejection.** The recorded Gemini `responseSchema` embeds a JSON Schema per CHIMERA row. It contains 16 occurrences of `additionalProperties` and 200 lowercase type names. The [v1beta discovery document](https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta) defines a narrower `Schema` with uppercase type enums. Both attempts ended before a usage record. The exception handler discarded the provider detail, so the remote status and cause remain unconfirmed.
- **Offline evidence.** Rebuilding the four rows reproduced the logged dynamic request and schema. A local schema check rejected the original shape. After in-memory conversion a mock reply produced four valid change summaries. This did not test provider acceptance or the musical quality of any settings.

## Where the application already knows the singer

| Flow | Existing point | Context to supply |
| --- | --- | --- |
| Sing All recommendations | [quote_judgment](../../src/backend/main.py#L1695) | Keep selection metadata, language, roles and range. No style call for a blank note. |
| Sing All Apply | [Apply](../../ui/src/components/SingAllCard.tsx#L348) resubmits the rows and note. [The endpoint](../../src/backend/main.py#L1704) materializes rows, applies user choices and checks compatibility before calling `style_judgment`. | In `style_judgment`, resolve the final `row.voice` values **before** hashing, schema generation and dispatch. Supply one full specification per distinct singer and reference it by ID from each row. |
| Ordinary chat, automatic selection | [Initial decision](../../src/backend/orchestrator.py#L7370) and [tool follow-up](../../src/backend/orchestrator.py#L7896) build context before the model picks a singer. | Include the specifications of all eligible candidates. The same reply can choose a singer and propose its controls in `prepare_synthesis_quote`. There is no intermediate selection event. |
| Ordinary chat, fixed singer or identified take | The UI selection is normalized before the decision, or the backend already knows the referenced take. | Include the selected singer’s complete specification and, for a revision, the take’s effective settings. If the singer is ambiguous, retain the candidate set. |

Keep the current call count, including the existing bounded retry for an invalid answer. Do not introduce another decision step, UI event or tool round trip. Leave preprocessing prompts free of style catalogs.

## Singer information and ownership

Reuse [get_voicebank_info](../../src/api/voicebank.py#L339) and [the orchestrator metadata cache](../../src/backend/orchestrator.py#L8516). Preserve eligibility gates. Resolve the effective controls through an engine provider keyed by the singer’s engine. Existing entries with no engine select DiffSinger. Share operations across engines while leaving each engine’s configuration and controls in its native shape.

| Provider operation | Contract |
| --- | --- |
| Resolve capabilities | Supply effective defaults, units, choices, technical limits, known singer restrictions, acoustic effects, writability and the expected reply shape. Distinguish unavailable values from zero and false. |
| Build reply schema | Constrain each row to its own singer and its permitted style fields. Keep fixed selections, pitch policy and take identity outside style edits. |
| Validate controls | Enforce the singer’s actual allowlist, types, limits and cross-field constraints on the server. |
| Describe changes | Compare against the singer’s effective defaults or the referenced take. Preserve the existing quote display and worker arguments. |

**DiffSinger.** Keep its existing manifest and control names unchanged. Use declared defaults, available colours, selection metadata and supported tool definitions. Identify application limits separately from creator recommendations. Only include singer-specific guidance supported by curated metadata. Do not infer undocumented ranges from a voicebank or scrape arbitrary text into prompts.

**CHIMERA.** Combine the [native catalog](../../src/chimera/catalog.py) with the selected profile’s body, defaults and restrictions. Support sparse per-control entries such as `"synthesis_controls": {"vibrato": {"default": 10}}` for CHIMERA alone. Continue reading existing `synthesis_control_defaults` and `synthesis_control_limits`. Reject conflicting declarations and limits beyond engine bounds. Keep existing singers’ effective values unchanged. A fixed body stays locked. Distinguish an unset articulator hold from a zero offset. Never allow both on the same articulator.

## Dynamic request and delivery

1. Keep static instructions generic. Ask the model to interpret the musical request relative to each singer’s settings, preserve unrelated values and comply with each row’s supplied contract. Remove the blanket DiffSinger field list from the style prompt and any conflicting inherited instructions. Move engine-specific guidance out of static text and hard-coded prompt branches into provider-supplied context.
2. Send the note, row IDs, part names and singer IDs plus a singer dictionary keyed by ID. The reproduction has four rows and two specifications. Repeated rows retain independent adjustments. For automatic chat selection, identical engine descriptions may be shared by reference provided all effective defaults and restrictions remain explicit.
3. Preserve the existing DiffSinger reply fields and nullable voice colour. CHIMERA rows return only `chimera.controls` with changed native values. For an unaffected CHIMERA row return `{"chimera":{"controls":{}}}`. Emit every required row exactly once. No named style preset or fixed mapping for “rounder”.
4. Build the actual prompt bundle once per attempt and pass it through to the LLM client. Compute the existing style cache key from the effective initial instructions, dynamic context, provider/model and schema version. Changing a singer, relevant default, limit, instruction or reply contract invalidates reuse. A corrective retry adds validation feedback without changing the original request’s cache identity.
5. Keep an internal validation schema. Convert a separate copy at the provider boundary. For Gemini’s current `responseSchema` path, recursively use supported fields and canonical type names. Preserve property names, required rows, numeric limits and choices. Verify the existing OpenAI conversion independently. Never weaken server validation to accommodate a provider.
6. On failure, distinguish transport, schema rejection, parsing and row validation in structured logs. Record provider, model, attempt, row count, exception class and safe status or field path when available. Exclude raw prompts, lyrics, user notes, keys and provider bodies. Keep the blocked card and preserve the draft for retry. Never silently quote the unstyled take as a successful Apply.

## Acceptance and regression coverage

Use local fixtures and mock providers. Inspect the outgoing request at the client boundary, including static text, dynamic context and serialized schema. A mock returning valid controls without checking its input cannot catch this regression.

- **Four CHIMERA rows.** Replay the reproduction through the quote endpoint. Assert two distinct singer definitions, four matching row keys, unchanged assignments and no style block. Check sample changes against the correct profile, including an explicit zero. Confirmation uses the quoted values.
- **Mixed and DiffSinger-only.** Verify colour choices, null colour, defaults and unchanged legacy quote behavior. In a mixed fixture reject cross-engine fields, unsupported controls, locked body changes and missing or extra rows. Test two profiles with different defaults and bounds. A singer change must rebuild the affected contract.
- **Ordinary chat.** Exercise automatic selection, manual selection and a referenced take. Verify the first decision can select a singer and propose style in one call. Confirm no additional call for a cache hit or blank Sing All style note.
- **Provider and failure paths.** Validate nested schemas for both adapters. Simulate a rejected request, invalid reply and successful corrective retry. Ensure logs are sanitized and failed replies are never cached. Verify changes to effective configuration invalidate the cached answer.
- **Scope.** Keep quoted duration, pricing, confirmation, worker routing, lyric planning and synthesis unchanged. No live model calls or deployment as part of this specification.

Extend the existing Sing All [judgment](../../tests/test_sing_all_judgment.py), [prompt](../../tests/test_sing_all_prompts.py), [endpoint](../../tests/test_sing_all_endpoints.py) and [CHIMERA](../../tests/test_chimera.py) tests alongside provider request tests.
