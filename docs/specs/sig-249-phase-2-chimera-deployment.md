# Phase 2 · CHIMERA deployment and controlled pilot

[SIG-249](https://linear.app/sightsinger/issue/SIG-249/specify-multi-engine-singer-selection-and-chimera-single-part) · Child of [SIG-247](https://linear.app/sightsinger/issue/SIG-247/evaluate-alternatives-to-the-diffsinger-singing-synthesis-engine) · Proposed design · 20 December 2026

[Architecture](sig-249-multi-engine-architecture.md) · [Phase 0 contracts](sig-249-phase-0-singer-capabilities.md) · [Phase 1 integration](sig-249-phase-1-chimera-synthesis.md)

**Deploy the renderer as a private, request-driven CPU service in Cloud Run.** Add one Cloud Tasks queue. Keep singer selection, conversation, pricing, job ownership, progress and playback in SightSinger. The same topology runs first in an isolated Phase 1 environment. Phase 2 introduces the production resources, a separately approved CHIMERA vocal rate and a single-part pilot. Rehearse mixed Sing All in staging. Keep its production gate off until a separate release decision.

This is a deployment proposal based on the repository at `33a7dca` and the SIG-249 contracts. The existing resource names below come from deployment configuration. Verify actual revisions, capacity, permissions and traffic before rollout. No live cloud settings were inspected or changed.

## 1. What runs where

```text
Browser / Firebase Hosting
    |  chat, singer ID, confirmation, stop, job progress, playback
    v
sightsinger-api  ·  existing CPU Cloud Run service  ·  us-east4
    |  LLM + manifest + catalog + bounded dry plan + quote
    |  confirm -> reserve -> persist frozen inputs -> enqueue each take ID
    |
    +-- line preparation -> preprocess-jobs -> existing preprocess worker
    |
    +-- diffsinger ------> synthesis-jobs ---------> standard GPU  (us-east4)
    |                 or   synthesis-jobs-premium -> premium GPU   (us-central1)
    |
    +-- chimera ---------> chimera-synthesis-jobs  (new, us-east4)
                               |  authenticated HTTP POST
                               v
                      sightsinger-chimera-worker  (new, us-east4)
                      Python job handler -> Node -> Rust/WASM
                      dry mono PCM -> local WAV / FFmpeg -> upload

For Sing All, both GPU and CPU workers notify the same parent
    workers -> sing-all-reconcile -> API runner -> existing package job

API and workers use the existing environment's shared services
    Firestore       sessions, quotes, reservations, jobs, leases, player state
    Cloud Storage   immutable inputs, audio, lossless source and MIDI artifacts
```

**Route each take before premium selection.** With the current `sing_all` policy, a parent can send DiffSinger takes to `synthesis-jobs-premium` and CHIMERA takes to `chimera-synthesis-jobs`. A standalone CHIMERA request also uses the CPU queue. Leave DiffSinger-only routing intact. If the CPU route is unavailable, refuse affected new quotes and keep independent GPU work available. The browser has no worker credential or worker endpoint. There is no additional public API, browser WASM bundle, GPU allocation or separately deployed Node service.

The implementation references are [the CPU API overlay](https://github.com/littlealan-dev/ai-singer-diffsinger/blob/33a7dca/env/prod.api-cpu.env), [synthesis queue setup](https://github.com/littlealan-dev/ai-singer-diffsinger/blob/33a7dca/scripts/setup_synthesis_tasks_prod.sh), [dispatcher](https://github.com/littlealan-dev/ai-singer-diffsinger/blob/33a7dca/src/backend/job_dispatch.py) and [GPU rollout runbook](https://github.com/littlealan-dev/ai-singer-diffsinger/blob/33a7dca/docs/runbooks/gpu-synthesis-worker-rollout.md). Use these over the repository's earlier single-service MVP diagram.

## 2. Build and distribute a matched release

| Artifact | Contents | Deployment |
| --- | --- | --- |
| Versioned CHIMERA bundle | Pinned score projection, German and Ecclesiastical Latin readers, Rust wrapper WASM, generated catalog, Node entry point, dependency locks and licenses | Build once in CI. Publish immutable digests for the planner, reader, WASM and catalog. |
| CPU API image | Current Python API, manifest, catalog, pinned Node and the matching bundle in plan mode | API-only build target. Keep the shared preprocess image small. A plan never calls the sample renderer or reserves credits. |
| CPU synthesis image | Current job lifecycle and CPU dependencies, same Node and bundle, Python adapter, libsndfile and FFmpeg | One service process, one active renderer subprocess per instance initially. No CUDA, GPU MCP, voicebank archives or external model fetch. |
| Existing web app and player | Singer selection, quote changes, optional audio-origin metadata and timeline mapping from Phase 1 | Ship backward-compatible playback support before enabling any new singer. Old tracks default to zero origin. |

Use the existing Cloud Build and image registry workflow. Proposed files are `Dockerfile.chimera-worker`, `cloudbuild.chimera.yaml`, `scripts/build_chimera_prod.sh`, `scripts/setup_chimera_tasks_prod.sh`, `scripts/deploy_chimera_worker_prod.sh` and `env/prod.chimera-worker.env`. Extend the CPU API build and deploy scripts to select the matched API target. Keep worker dependencies under `src/chimera/`. The current CPU base lacks Node and FFmpeg, and the existing Docker upload filters exclude evaluation assets. Check both Cloud Build upload and Docker build contexts. Never copy the developer's `output/`, a local Cargo checkout or secret files into the image.

Record the Git commit, approved vocal unit and pricing version, two image digests, catalog and bundle digests, upstream revision, manifest revision, worker URL, queue path and previous serving revisions in the release record. Pin images by digest. Preflight the packaged images against the two [Phase 1 audio fixtures](sig-249-phase-1-chimera-synthesis.md). Reject incompatible artifacts. A mismatch must leave DiffSinger discovery and playback available.

**Quote planning budget.** On the API, limit dry planning to one child per instance initially, with a proposed 5 s wall-clock budget including admission. For a mixed quote, apply the time budget to the complete set of CHIMERA plans and validate total input size before spawning. A timeout yields no partial quote or hold. Kill and reap overdue children. Return a retryable planning error without charging. Measure this alongside concurrent ordinary uploads and DiffSinger chats. If planning times out under realistic load, review the budget or design before expanding the pilot. The worker validates the same plan after claiming the job. No synchronous API-to-renderer RPC sits on the quote path.

## 3. Route, configuration and access

Use the existing API region and storage configuration. The pilot queue path is `projects/sightsinger-app/locations/us-east4/queues/chimera-synthesis-jobs`. Substitute the isolated project's own values during rehearsal. Discover the worker's default HTTPS service URL after creation and use that URL for both the base target and OIDC audience. Append the job path only to the HTTP target.

| Setting | CPU API | CHIMERA worker |
| --- | --- | --- |
| `CHIMERA_ENABLED` | New admission switch, false until the route passes checks | Independent of serving already accepted jobs |
| `CHIMERA_WORKER_URL`, `CHIMERA_WORKER_AUDIENCE` | Dedicated service URL and audience | Same expected service identity for caller verification |
| `CHIMERA_TASKS_QUEUE` | Full CHIMERA queue path | No permission to enqueue synthesis |
| `CHIMERA_VOCAL_CREDIT_DURATION_SECONDS` | New positive integer, 60 only in test examples. Production TBC. | Read the confirmed unit from the reservation. No worker-side rate setting. |
| `SING_ALL_SINGING_TRANSPORT` | Require `dispatch` for any CHIMERA parent | Never start a GPU render execution |
| `SING_ALL_RECONCILE_DISPATCH_MODE` | Existing `cloud_tasks` | `cloud_tasks` for parent notifications |
| `SING_ALL_RECONCILE_URL`, `SING_ALL_RECONCILE_TASKS_QUEUE`, `SING_ALL_RECONCILE_INVOKER_SERVICE_ACCOUNT` | Existing API, reconciliation queue and invoker | Same environment and invoker as the existing synthesis workers |
| `SYNTHESIS_WORKER_ROLE` | No worker role | New value `chimera`. Omission keeps legacy worker behavior. |
| `SYNTHESIS_WORKER_ENABLED` | false | true |
| `SYNTHESIS_DISPATCH_MODE` | `cloud_tasks` | `inline` for execution of claimed requests, no nested synthesis dispatch |
| `SYNTHESIS_WORKER_INVOKER_SERVICE_ACCOUNT` | Existing task invoker | Same expected, verified caller |
| `SYNTHESIS_PREMIUM_ROUTING` | Existing DiffSinger policy | `off` |
| `MCP_GPU_ENABLED` | false | false |
| `SESSION_STORE`, `BACKEND_USE_STORAGE` | `firestore`, true | `firestore`, true in the same environment |
| `LLM_PROVIDER` | Existing provider | `none`. Return structured errors for the API to explain. |

Extend `Settings` and `JobRoute` for the new keys. Keep the standard `SYNTHESIS_WORKER_URL`, audience and queue on the API pointing at DiffSinger. Use the CHIMERA route's own expected audience in `_require_worker_caller` when the worker role is `chimera`. Reuse `jobKind="synthesis"` and persist `dispatchRoute="chimera"`. The worker role must guard the dispatch endpoint and reject unrelated application routes. Test a fresh process with the worker overlay. A missing LLM, GPU or bank must never trigger a model load during worker startup.

### Identities and network

* **API runtime.** Verify queue enqueue permission and `iam.serviceAccounts.actAs` on the task invoker. Keep the existing same-project task identity, `sightsinger-preprocess-invoker` in production. Confirm Cloud Tasks can mint the OIDC token. [Google's authenticated task setup](https://docs.cloud.google.com/tasks/docs/creating-http-target-tasks) and [OIDC identity requirements](https://docs.cloud.google.com/tasks/docs/reference/rest/v2/OidcToken) describe the bindings.
* **Task invoker.** Grant `roles/run.invoker` on the CHIMERA service. Use IAM authentication, deny anonymous invocation, and use internal ingress with the same project's Cloud Tasks queue and default `run.app` endpoint. Check both the platform authorization and the backend's verified caller email and audience. Keep shared developer tokens local. [Cloud Run task invocation](https://docs.cloud.google.com/run/docs/triggering/using-tasks), [internal ingress](https://docs.cloud.google.com/run/docs/securing/ingress) and [audience rules](https://docs.cloud.google.com/run/docs/authenticating/service-to-service) apply.
* **Worker runtime.** Use a dedicated runtime identity such as `sightsinger-chimera-runtime`. Grant only the backend data operations needed for job claims, sessions, progress, reservation finalization, player records and job-owned storage. Check ownership in application code before every job-scoped read or write. No deployment, queue administration, chat-provider credentials or model-bucket access. For Sing All, grant the worker enqueue access on the existing `sing-all-reconcile` queue and `iam.serviceAccounts.actAs` on its configured task invoker. Verify authenticated delivery to the API's `/internal/sing-all/reconcile` endpoint using the [existing queue setup](../../scripts/setup_sing_all_reconcile_tasks_prod.sh). Deny worker submission to either engine's synthesis queues. Test these operations in staging.
* **Deployment identity.** Build, publish, configure services and provision the queue through the existing gated deployment workflow. Support `DRY_RUN=1`, redact merged environments and review changes before applying them. A production rollout requires its own approval.

### Approve and change the vocal rate

Use the [Phase 0 billing contract](sig-249-phase-0-singer-capabilities.md). The API setting is the source of the CHIMERA unit. Record `approvedRateDigest` in the server-only pilot policy as a release check over the engine, pricing version and unit. This digest checks configuration across API revisions. The quote's `pricingDigest` separately binds the actual billable items.

* **Before admission**, measure cost per successful vocal minute including planning, CPU, storage and retries. Record the approved rate and pricing version. Missing or invalid configuration or a policy mismatch disables new CHIMERA pricing only. No implicit 30 s fallback and no production default of 60 s.
* **To change price**, prepare the API revision with the new setting, verify a test quote, then activate the matching policy digest. Only matching revisions admit work. Recheck the digest inside the reservation transaction. Refresh affected unconfirmed single, parent and retry quotes. Require renewed consent.
* **After reservation**, workers settle at the original unit even across deploys and rollbacks. Keep compatible readers until all accepted jobs finish. A rate change requires no new renderer image or voicebank edit. Inspect the quoted, reserved and settled units on test receipts.

## 4. Follow one confirmed take

1. The server resolves a singer, validates controls and the plan, and presents the quote. Chat confirmation on a later turn or an explicit Sing All start rechecks eligibility, price and choices. Reserve a single job or all parent items in one transaction. Persist the snapshot for each child before dispatch.
2. Use the existing `sessions/{uid}/{sessionId}/jobs/{jobId}/` prefix for `score.json`, a proposed `projection.json` and output artifacts. Record the immutable paths and digests in `synthesisSpecJson`. The Cloud Tasks request is `POST /internal/synthesis-jobs/{job_id}` with body `{}`. The task name is `synthesis-{job_id}` within the dedicated queue. The queue carries no lyrics, media, user conversation or mutable settings.
3. After authentication, verify job kind and route in the claim transaction. Load only owned inputs, verify frozen versions, then re-plan. A duplicate with a live lease gets the existing busy response. A completed or cancelled job acknowledges without rerendering. An unexpected route cannot consume an attempt.
4. The worker runs Node and WASM offline, observes stop and lease state, validates PCM, passes the atomic stop point and encodes locally. Use attempt-owned staging outputs. Only the current lease holder may finalize the job's output, MIDI and credit transaction. A stale process must never overwrite the winner's objects.
5. Retain `output.wav` or `output.mp3` with `source.wav` for an MP3 take. Publish the existing progress and settled player state, including score origin and full media length. Keep the active-take guard. Acknowledge success only after durable completion or another terminal outcome. Preserve separate measured musical duration for settlement as specified in Phase 1.

Transport delivery can repeat. An HTTP timeout can leave a process running. A task name alone cannot ensure exactly one charge. Fence final writes with the job, worker and current attempt. [Cloud Tasks delivery behavior](https://docs.cloud.google.com/tasks/docs/common-pitfalls) and [Cloud Run timeouts](https://docs.cloud.google.com/run/docs/configuring/request-timeout) explain these failure modes.

### Mixed parent completion

Reuse `sing-all-reconcile` in `us-east4` and the API sweep. Send the parent ID after a child succeeds, fails or stops. Handle duplicate and reordered notifications. Keep the existing package job and deploy its origin-aware stem alignment and CHIMERA credit metadata before opening the parent gate. Include the Song ZIP export path. No additional coordinator or synthesis queue is required for mixed jobs.

Track queue wait and lease progress per child. The current `sing_all.decide` sweep treats 20 minutes without a completed take as stuck under `dispatch`. A CPU backlog or redelivery can cross that threshold. Before enabling mixed parents, require the sweep to check the child's live lease, pending delivery, attempt budget and reservation window. Reconcile expired attempts individually. Preserve healthy siblings and already settled audio. Verify cancellation, partial receipts and retry with a deliberately slow CPU child.

## 5. Capacity and failure budgets

These are **starting settings for a load test**. Production capacity still needs measurement. Use Cloud Run [request-based billing](https://docs.cloud.google.com/run/docs/configuring/billing-settings) and [scale from zero](https://docs.cloud.google.com/run/docs/configuring/min-instances). Keep the request open while the job runs.

| Control | Proposed initial value | Reason to measure |
| --- | --- | --- |
| Worker | 1 vCPU, 2 GiB, concurrency 1, min 0, max 2 | One blocking render per process. Check heartbeat latency, CPU saturation, memory and cold starts. |
| Dedicated queue | 2 concurrent dispatches, 10 delivery attempts, 30–120 s backoff, 2 doublings | Match the two render slots. Transport retries also cover busy leases and startup failures. |
| Job claim | Existing 3-attempt default, 90 s lease, heartbeat every 30 s | A busy response consumes no new claim. Verify live settings on both API and worker. |
| Duration | Preserve the current 300 s score limit or a lower configured environment cap | This limits musical time. Validate the slowest supported material before expanding. |
| Deadline chain | Stop rendering by 600 s from request start, finish cleanup and finalization by 780 s, Cloud Run timeout 900 s, existing HTTP task deadline 1,800 s | Leave time for upload, settlement and failure handling. Recheck against the remaining reservation lifetime on every attempt. |

Use a per-job scratch limit and stream PCM in blocks. At 48 kHz mono, 301 seconds of float32 takes 57,792,000 bytes before encoder buffers, temporary files or Python and Node overhead. Budget file writes as memory and trap termination to stop and reap children. [Cloud Run's container contract](https://docs.cloud.google.com/run/docs/container-contract) describes the writable filesystem and shutdown behavior. The [Cloud Tasks HTTP deadline](https://docs.cloud.google.com/tasks/docs/reference/rest/v2/projects.locations.queues.tasks) caps an attempt at 30 minutes.

**Delivery failure.** If enqueue fails, use the existing dispatch failure and release path. Never re-render on the API. On interrupted work, reuse the snapshot under a new claim only while attempts and reservation time remain. On an expired lease, the old attempt loses publication rights. If the remaining reservation window cannot cover the next attempt and cleanup, terminate safely and release. Do not rely on expiry to reconcile a job.

**Undelivered work.** A bad audience, missing invoker or exhausted queue can prevent a handler from ever claiming a reserved job. Alert on queued age, expired running leases and reservations without a matching active job. Require a recovery check before pilot entry. Implement the existing `ReservationGuard` protocol for this route to re-read route, lease, terminal state and reservation ownership in the release transaction. Fail and release a stranded job only after ruling out a live owner and pending delivery. Mark indeterminate settlement for reconciliation. Never issue a second charge to repair it.

**Sizing decision.** Load-test cold and warm instances with short excerpts, complete parts and a 300 s stress score. Test simultaneous CHIMERA and DiffSinger requests. Measure voice-minutes rendered per wall minute, p95 queue wait and plan latency, render time divided by audio duration, peak RSS including scratch, retry rate and cost per successful voice-minute. Include API planning, workers, storage, queue and failed attempts. A local laptop benchmark cannot establish Cloud Run cost. With two slots the estimated throughput is two divided by mean occupied seconds per take, in takes per second. Increase instances and queue concurrency together only after identifying the bottleneck.

## 6. Roll out without exposing unfinished work

Use the existing `CHIMERA_ENABLED` proposal as the outer deployment gate. Add an API-owned, server-only pilot policy in `app_config/chimera` with `mode` equal to `off`, `allowlist` or `opt_in`, allowed user IDs, enabled singer IDs, enabled languages, the approved bundle digest and `approvedRateDigest`. Missing, unreadable or mismatched policy disables new CHIMERA work. Keep this independent of maintenance and premium-routing lists.

Keep the global manifest and opt-in state separate. Persist opt-in as a user preference, default false, and provide an opt-out in the picker. Filter after shared catalog caching on the authenticated request. Use the same check for the picker, LLM context, tool enums, direct ID requests, quote creation and confirmation. Read fresh eligibility before reservation. Make the check part of the reservation boundary so revocation wins a race with confirmation. Public opt-in requires an explicit user choice. An eligible user who has not opted in sees the existing default behavior. A revoked user can still play completed takes. Access changes do not silently switch the singer or revoke already accepted renders.

**Separate Sing All gate.** Add `singAllEnabled` (default false) and `singAllLanguages` (default empty) to that policy. In addition to ordinary eligibility, require an approved language, a compatible reader for every selected mode, working per-child dispatch and a compatible package revision. A mixed parent also requires the same language on each selected DiffSinger bank. Apply this rule at row discovery, quote, confirmation and user retry. Disabling the gate blocks new CHIMERA parents while keeping eligible single parts, DiffSinger-only parents and playback available.

The current production DiffSinger set and the proposed `de` and `la` profiles have no language in common. Use a test-only Spanish reader and profile in an isolated project, plus compatible DiffSinger singers. Keep test resources, prices and language permissions out of production. Opening mixed Sing All later requires a shared language with full-part listening approval.

| Order | Action | Pass condition |
| --- | --- | --- |
| 1 · Rehearse | In an isolated cloud project, deploy the same API and CPU worker images, queue, identity bindings and storage layout with test credits. Use Phase 1's fixtures and complete parts. | Record real authentication, timing, failure recovery, resource usage and exact versions. No production writes. |
| 2 · Prepare production | After release approval, record serving revisions, queue settings and rollback targets. Deploy the compatible player and server-side manifest readers with admission off. Verify model-only filtering, hidden CHIMERA rows in Sing All and backward-compatible quote, worker and settlement readers. | Existing DiffSinger quotes, synthesis and playback pass. No CHIMERA ID is discoverable. |
| 3 · Install worker | Create the dedicated queue paused. Deploy the private worker, confirm its service URL and audience, verify IAM and startup probe. Validate artifact digests, JS/WASM preparation, local WAV/MP3 encoding and cleanup on startup or in a release smoke test. | A wrong audience or an anonymous caller cannot claim a job. The approved route can process a controlled test delivery. Resume only the new queue for that delivery. |
| 4 · Install API | Deploy the matched CPU API revision with zero traffic and a test tag. Verify `/readyz`, catalog, dry planning, routing and the old GPU paths. Promote the compatible revision with the pilot policy still off. | API and worker match the approved release. No public opt-in yet. |
| 5 · Internal cohort | Approve the production unit, verify both digests, enable the outer flag on compatible API revisions and allowlist test users. Expose only the pure female rehearsal singer for `de` and Ecclesiastical `la`. Use written pitch and zero vibrato initially. | Quote, confirm, stop, replay and revise real parts. Verify one reservation and one settlement or release. Check a nonmember sees no new singer. |
| 6 · Opt-in pilot | Review the evidence below and explicitly approve each language. Expand access through policy. Keep the standard singer defaults and `singAllEnabled=false` in production. | Operation is reversible without rebuilding an image. Additional languages and automatic engine selection remain separate decisions. |
| 7 · Mixed rehearsal in staging | Enable the parent gate only in the isolated environment. Run the Phase 1 SATB case, retry a failed take and disable the gate mid-job. | Capture CPU and premium GPU traces, receipts and aligned exports. Review separately for Phase 3. |

For an incompatible runtime upgrade, set policy off, invalidate unconfirmed CHIMERA quotes and drain the old queue before replacing the worker. Stage a matched API and worker pair, then reopen. Do not split incompatible worker revisions randomly across the same queue. Keep earlier images and configuration for the rollback window.

## 7. Release gates and rollback

P2-01 through P2-07 gate the single-part pilot. P2-08 gates a future mixed release. A missing shared-language approval must not delay an otherwise eligible single-part launch.

| ID | Evidence required before expanding access |
| --- | --- |
| P2-01 · Isolation | A disabled, unlisted or unentitled caller cannot discover, quote or confirm the singer. Test direct calls, a stale quote and a cached LLM context. No public worker route. |
| P2-02 · Routing | Trace one job from each engine. A CHIMERA take invokes one CPU renderer and zero GPU calls, including encoding. A misplaced task cannot claim another route. Standard and premium DiffSinger decisions remain unchanged. |
| P2-03 · Audio | Both Phase 1 reference cases pass. Audition at least one unfamiliar full part per language at written pitch with a fluent reviewer. Use the [SIG-247 listening rubric](https://linear.app/sightsinger/document/sig-247-chimera-rehearsal-readiness-6fe2d42ed834), including the 75-point threshold and criterion floors. Verify no lost words or unsolicited octave shifts. |
| P2-04 · Playback | Check vocal entry versus piano, pickup consonants, repeated sections, resume, seek, old takes and MP3 source retention. Verify origin-aware playback and exports or keep an incompatible delivery surface unavailable for the pilot. |
| P2-05 · Recovery | Demonstrate duplicate delivery, timed-out renderer, expired lease, stop during rendering, failed upload, failed invocation and rollback with queued work. Every accepted test job ends with one financial outcome and at most one published take. |
| P2-06 · Operating budget | Record cold and warm traces, memory headroom, cost and agreed latency thresholds. Run two concurrent maximum-duration jobs plus queued work. Verify no out-of-memory exit, missed lease renewal, deadline breach or material regression to the API or DiffSinger. |
| P2-07 · Pricing | Validate an invalid rate, a stale API revision, a revised pending quote and a queued take spanning a price change. Prove that estimate, reservation, completion and receipt use the correct engine unit. Require explicit production pricing approval before live admission. |
| P2-08 · Mixed staging | Demonstrate one quote, two premium GPU takes, two CPU takes, authenticated parent notifications, a dropped notification, a slow live lease, partial recovery and aligned package audio. Check rate and permission isolation. Prove the production parent gate can remain off. |

**Watch the pilot.** Correlate by parent and child job ID, route, revision, digest, language, stage and attempt. Alert on mismatched pricing units, stalled parents and rejected reconciliation calls. Separate queue wait, dry planning, rendering, encoding, upload and settlement. Track queue age, claim failures, HTTP 401/403/429/5xx counts, CPU and memory, cancellations, release failures, player sync reports and ratings. Exclude raw lyrics, conversations, tokens and waveform data. Alert on an oldest waiting job over five minutes, repeated authorization failures, missing heartbeats or a rising failure rate. These are proposed pilot thresholds to tune with staging evidence.

**Disable immediately** on a wrong singer, unconfirmed pitch change, cross-user exposure, double settlement, repeated audio corruption or an unresolved billing inconsistency.

1. For an isolated Sing All problem, set `singAllEnabled=false` and invalidate pending CHIMERA parent and retry quotes. For a renderer or pricing incident set the CHIMERA policy to `off`. Block affected quotes and reservations, expire pending confirmations and verify DiffSinger still works. Keep playback and origin metadata available.
2. If the current worker is healthy, drain previously accepted jobs. If unsafe, pause only `chimera-synthesis-jobs`, stop affected running work through the guarded job flow and classify every outstanding reservation. Keep reconciliation and packaging active for existing parents. Preserve settled GPU siblings and original rates. Pausing dispatch alone cannot cancel a running request.
3. Restore a compatible API and worker pair by recorded image digest. Recheck the queue, leases and reservation ledger. Resume only jobs whose frozen bundle is available. Resolve incompatible jobs through the terminal release path. Never purge the queue as a substitute for reconciliation.
4. Test a restricted take and both existing GPU routes. Reopen only after review. Retain completed recordings, billing evidence and the compatible player.

**Exit.** Attach the release record, measurements, listening decisions, acceptance results and rollback drill to SIG-249. Deployment remains a separate operation. The CHIMERA rate is independently configurable and awaits approval. Public mixed Sing All, conversational data collection and changes to CHIMERA upstream remain outside this release.
