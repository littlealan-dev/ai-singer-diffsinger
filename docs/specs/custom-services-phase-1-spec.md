# SightSinger Solutions Phase 1 Specification

**Status** — Draft for review

Phase 1 launches a public **Solutions** page and a short request form. A customer can explain what they need, attach their score and supporting files, and submit as a guest. The owner receives a notification and opens a private request page to review the brief, download the originals, and update the follow-up status. The owner handles clarification, samples, quotes, payment links, and delivery from their email inbox.

## Public page and form

Add **Solutions** to the desktop and mobile marketing menus, linking to `/custom-services`. Give additional languages and voices their own service item alongside score conversion, part repair, pronunciation or style editing, and finished rehearsal tracks. The existing PDF upload FAQ can link here for customers who want their score converted for them. [Marketing navigation](../../marketing/app/components/menuItems.ts) · [PDF upload FAQ](../../marketing/app/lib/marketing-faqs.tsx)

The first section shows the **Solutions** headline, “Send us your score. We’ll take it from there.”, and quoted customer questions such as “Can you sing in Hebrew?” and “Can you make rehearsal tracks from a PDF?” The second section lists the services in short bullets, covering additional languages and voices, score transcription, part and lyric fixes, pronunciation and style, and finished tracks. Additional voices and languages are subject to availability and voicebank usage terms. The final section explains the three steps. Fill in the request form, wait for the quote, then pay and receive the finished files.

The second and third sections use a perspective effect as they scroll into view in browsers that support scroll-driven animations. Respect the visitor’s reduced-motion preference. Keep the footer docked to the bottom of the screen and the quote CTA visible at the top as the visitor scrolls.

**Request a custom quote** opens a dialog with the guest form. The dialog supports the close button and Escape, returns focus to the CTA when closed, and preserves the draft when reopened on the same page. Place a short privacy notice and policy link before the fields.

| Field | Required | Design and copy |
| --- | --- | --- |
| Services | Optional | Multiple choices with short labels. Score conversion & repair · Rehearsal tracks & demos · Additional languages & voices · Part splitting & lyric fixes · Pronunciation & style · Other / unsure. |
| Tell us what you need | Yes | Multiline free text for the deliverables, deadline, and any reference links. |
| Lyric language & pronunciation | Optional | Single-line free text. Example placeholder “Hebrew with a German pronunciation approximation.” Store the text as entered, including dialects, multiple languages, and pronunciation instructions. |
| Score & reference files | Optional | Multiple files, including scores, marked-up pages, lyrics, audio references, and existing renders. Show limits, filenames, upload progress, retry, and remove controls. |
| Permission to share files | When attaching files | “I have permission to share these files with SightSinger for this request.” |
| Your email | Yes | Address used for the receipt, follow-up, and quote. |

The button reads **Submit request**. Show field-level validation and keep the entered brief when an upload fails. Let the customer retry the file or remove it and submit. After the server saves the request, show **Request received**, the reference, and “We’ll follow up by email” in the same dialog. **Send another request** opens a blank form with a fresh verification challenge.

Proposed launch limits are 5,000 characters for the brief, 200 for lyric language and pronunciation, five files, 50 MiB per file, and 150 MiB total. Accept MusicXML/XML/MXL, PDF, common score images, MIDI, plain text lyrics, and common audio formats such as WAV, MP3, M4A, and FLAC. Display file limits before selection. Proprietary notation files and larger packages can be shared by link in the brief or arranged by email. Phase 1 accepts files for manual review, so it can accept formats Studio does not parse.

## Submission and private storage

Use Next.js server routes on the marketing backend. Firebase Auth is for owner access. Guest submission and upload grants use a server-verified Turnstile challenge and rate limits. Upload sessions have a shared limit of 300 per ten-minute window. Check the five-per-hour limit for the reply address before issuing upload grants and consume it only when finalizing a new request. Keep request creation independent of subscriptions and marketing opt-in.

`POST /api/custom-services/uploads` allocates file slots and issues short-lived signed `PUT` requests. Each signature binds one object key, the upload content type, a byte-size bound, and a create-only generation precondition. The browser sends the bytes directly to Cloud Storage. Before accepting the manifest, the server checks object existence, the recorded generation, the actual size, and that the filename and declared type are consistent with the accepted formats. Serve originals as downloads and treat user-supplied files and links as untrusted material. Keep files and external links out of automated parsing and execution in this phase. [Cloud Storage signed URLs](https://cloud.google.com/storage/docs/access-control/signed-urls) · [Cloud Storage upload headers](https://cloud.google.com/storage/docs/xml-api/reference-headers)

`POST /api/custom-services/requests` verifies the submission token and creates the request and both email outbox entries in one Firestore transaction. It returns the same reference after a duplicate click or a lost response. A text-only request follows the same submission flow with zero file slots. If a selected file is missing, return a file-level error and let the customer retry or explicitly remove it before submitting. Clean up abandoned uploads after expiry and a grace period. The cleanup job must check the upload session state and preserve every object referenced by a finalized request.

Keep request and outbox collections server-only under Firestore rules. Store plain text and escape it in both the owner interface and email. Exclude briefs, filenames, customer addresses, object URLs, and private request details from analytics and application logs. Before launch, set retention for closed requests and disclose how request data and files are used in the privacy notice. A proposed starting policy is to remove a closed request and its files after 90 days, with earlier deletion on request where applicable. Align bucket recovery settings and mailbox retention with the published policy.

## Phase 1 data model

### Entity relationship diagram

```mermaid
erDiagram
    UPLOAD_SESSION |o..o| SERVICE_REQUEST : "shares request ID on submission"
    UPLOAD_SESSION ||--o{ UPLOAD_SLOT : "embeds"
    SERVICE_REQUEST ||--o{ REQUEST_ATTACHMENT : "embeds"
    SERVICE_REQUEST ||..|{ MAIL_OUTBOX : "queues two emails"
    UPLOAD_SLOT |o..o| STORAGE_OBJECT : "reserves key for"
    REQUEST_ATTACHMENT |o..|| STORAGE_OBJECT : "pins one generation of"

    UPLOAD_SESSION {
        string requestId PK
        string state
        timestamp expiresAt
    }
    UPLOAD_SLOT {
        string fileId
        string objectKey
        integer reservedSizeBytes
    }
    SERVICE_REQUEST {
        string requestId PK
        timestamp createdAt
        string status
    }
    REQUEST_ATTACHMENT {
        string fileId
        string objectKey
        string objectGeneration
    }
    MAIL_OUTBOX {
        string messageId PK
        string requestId FK
        string kind
        string state
    }
    STORAGE_OBJECT {
        string bucketName PK
        string objectKey PK
        string generation PK
    }
```

`SERVICE_REQUEST`, `UPLOAD_SESSION`, and `MAIL_OUTBOX` are Firestore collections. Attachments and slots are embedded arrays. Each finalized request creates exactly two outbox documents, one for the owner notification and one for the customer receipt. Guest requests can have zero attachments. The upload session can be removed after its replay window and cleanup are complete. A stored object can exist before submission and becomes a request attachment only when the request saves its key and generation.

### Data dictionary

**Mandatory** fields are present on every record of that type. **Conditional** fields are required in the stated case. **Optional** fields are omitted when there is no value. Timestamps use server-generated Firestore timestamps unless marked as Cloud Storage metadata. Firestore document IDs are path keys. Array items have IDs unique within their parent. The application enforces the relationships in the ERD.

#### Service request

Firestore path `customServiceRequests/{requestId}`

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `requestId` | String, document ID | Mandatory | Server-generated opaque ID. Also the customer-facing reference and the ID used in the private owner route. |
| `createdAt` | Timestamp | Mandatory | Time the request was finalized. Used to sort the owner list. |
| `replyEmail` | String | Mandatory | Validated customer reply address. Used for the customer receipt and the owner notification’s `Reply-To`. |
| `brief` | String | Mandatory | Original multiline request, up to 5,000 characters. Can include deadlines, links, scope, and special requirements. |
| `lyricLanguage` | String | Optional | Original single-line language and pronunciation instructions, up to 200 characters. Example is `Hebrew with a German pronunciation approximation`. |
| `serviceCategories` | Array of enums | Mandatory, defaults to `[]` | Selected form options. Allowed values are `score_conversion_or_repair`, `rehearsal_tracks_or_vocal_demo`, `additional_language_or_voice`, `part_splitting_or_missing_lyrics`, `pronunciation_or_style`, and `other_or_unsure`. |
| `source` | Enum | Mandatory | Where the request originated. Phase 1 uses `marketing`. |
| `status` | Enum | Mandatory, defaults to `new` | Follow-up status set by the owner. Allowed values are `new`, `in_review`, `awaiting_customer`, and `closed`. |
| `closedAt` | Timestamp | Conditional when `status` is `closed` | Time the owner closed the request. Starts the retention period. Clear it if the request is reopened. |
| `purgingAt` | Timestamp | Optional | Set by the worker when retention cleanup starts. Locks the request against edits while its attachments and mail records are removed. |
| `attachmentPermissionVersion` | String | Conditional when attachments exist | Version of the permission statement the customer affirmed. Presence with `attachmentPermissionConfirmedAt` records the affirmative answer. |
| `attachmentPermissionConfirmedAt` | Timestamp | Conditional when attachments exist | Server time when the affirmative statement was recorded during submission. |
| `attachments` | Array of attachment maps | Mandatory, defaults to `[]` | Manifest of finalized originals, with up to five entries. The owner page uses this list to resolve downloads. |

#### Request attachment

Embedded in `customServiceRequests/{requestId}.attachments[]`

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `fileId` | String | Mandatory | Server-generated ID inherited from the allocated upload slot. Unique within the request. |
| `objectKey` | String | Mandatory | Private object key `requests/{requestId}/{fileId}` in the configured requests bucket. |
| `objectGeneration` | String | Mandatory | Exact Cloud Storage generation, recorded as a decimal string to preserve precision. Used to resolve the original on download and deletion. |
| `originalName` | String | Mandatory | Customer’s filename, stored as text. Used for display and as the basis for a safe download filename. |
| `sizeBytes` | Integer | Mandatory | Actual object size from Cloud Storage, validated against the reserved size and launch limits. |
| `contentType` | String | Mandatory | Content type recorded on the uploaded object and checked against the upload slot. Treated as declared metadata. |

#### Upload session

Firestore path `customServiceUploadSessions/{requestId}`

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `requestId` | String, document ID | Mandatory | Reserved when the session starts. Becomes the service request ID on successful finalization. |
| `submissionTokenHash` | String | Mandatory | Hash of the random token used to authorize this guest submission and its retries. The raw token stays with the submitting client. |
| `state` | Enum | Mandatory, defaults to `open` | Allowed values are `open`, `finalized`, and `expired`. Finalization updates the state in the same Firestore transaction that creates the request and outbox entries. |
| `expiresAt` | Timestamp | Mandatory | Deadline for first-time finalization and upper bound for new upload grants. Cleanup acts after expiry and a grace period. A finalized session can return its existing reference during the replay window. |
| `slots` | Array of upload slot maps | Mandatory, defaults to `[]` | Server-issued file reservations. Text-only submissions start with an empty array. |

#### Upload slot

Embedded in `customServiceUploadSessions/{requestId}.slots[]`

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `fileId` | String | Mandatory | Server-generated file ID. The client uses it to select which uploaded files to include on submission. |
| `objectKey` | String | Mandatory | Server-assigned key `requests/{requestId}/{fileId}` bound to the signed upload. |
| `originalName` | String | Mandatory | Filename supplied when requesting the slot. Reused in the attachment manifest after finalization. |
| `reservedSizeBytes` | Integer | Mandatory | Positive declared file size in bytes. Used to set the signed upload bound and enforce per-file and total limits. |
| `contentType` | String | Mandatory | Accepted upload content type bound to the signature. |

An unused slot can remain recorded until cleanup, including when the visitor removes a file before submitting. After the deadline and grace period, cleanup transactionally moves an `open` session to `expired` before deleting its objects. For a `finalized` session, cleanup removes only keys absent from the request’s attachment manifest. Delete the upload session after the replay window and file cleanup have both finished.

#### Mail outbox entry

Firestore path `customServiceMailOutbox/{messageId}`

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `messageId` | String, document ID | Mandatory | Stable key `{requestId}__{kind}`. Prevents duplicate queue entries when submission is retried. |
| `requestId` | String | Mandatory | Reference to the finalized request. The worker reads the brief and reply address from that record when composing the message. |
| `kind` | Enum | Mandatory | `owner_notification` or `customer_receipt`. Determines template and addressing. |
| `state` | Enum | Mandatory, defaults to `pending` | `pending`, `sending`, `sent`, or `failed`. `sent` means Brevo accepted the message. `failed` means delivery processing reached a terminal error. |
| `createdAt` | Timestamp | Mandatory | Time the message was queued. Used to monitor ageing pending messages. |
| `attempts` | Integer | Mandatory, defaults to `0` | Count of send attempts started. Increment when a worker claims the message for an attempt. |
| `nextAttemptAt` | Timestamp | Conditional when `state` is `pending` | Earliest time the message can be claimed. Initially equals `createdAt` and moves forward on a retry. |
| `leaseId` | String | Conditional when `state` is `sending` | Unique token for the current claim. The worker must match it when saving the send result. |
| `leaseExpiresAt` | Timestamp | Conditional when `state` is `sending` | When a subsequent worker can reclaim an interrupted attempt. |
| `sentAt` | Timestamp | Conditional when `state` is `sent` | Time the worker recorded Brevo acceptance. |
| `providerMessageId` | String | Optional | Brevo message identifier when returned after acceptance. Used for troubleshooting. |
| `lastError` | String | Optional | Sanitised error code from the latest failed attempt. Clear it on successful send. |

Remove the outbox entries when purging their associated closed request. The request detail page reads notification status from the owner notification entry.

#### Cloud Storage object

Private requests bucket with public access prevention and bucket-level IAM. The fields below describe the object identity and Cloud Storage metadata used by Phase 1.

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `bucketName` | String | Mandatory | Bucket selected by server configuration. Part of the object identity. |
| `objectKey` | String | Mandatory | Generated Cloud Storage object name `requests/{requestId}/{fileId}`. Part of the object identity. |
| `generation` | String representation of a 64-bit integer | Mandatory | Storage-assigned object generation. Part of the object identity and recorded in the finalized attachment. |
| `sizeBytes` | Integer | Mandatory | Cloud Storage size metadata, read on finalization. |
| `contentType` | String | Mandatory | Content type metadata set by the signed upload. |
| File content | Binary | Mandatory | Original score, reference, or other attachment bytes. |

#### Rate limit window

Firestore path `customServiceRateLimits/{windowId}`. The intake endpoints maintain these short-lived counters independently of the request relationships in the ERD.

| Field | Type | Presence | Description |
| --- | --- | --- | --- |
| `windowId` | String, document ID | Mandatory | Key for the global upload-session window or the hashed reply address and its submission window. |
| `count` | Integer | Mandatory | Count of reserved sessions or newly finalized requests in the window. Replaying a finalized request does not increment this count. |
| `expiresAt` | Timestamp | Mandatory | End of the window. The worker removes expired counters. |

## Email notifications and owner review

### Messages

- **Owner notification.** Use the subject `SightSinger Solutions request received — {request ID}`. Include submission time, reply email, selected services, lyric language and pronunciation, the brief, and filenames with sizes. Use a verified SightSinger sender and the validated customer email as `Reply-To`, so replying from the owner’s inbox addresses the customer and keeps the request reference in the subject. The **Open request** button links to `/admin/custom-service-requests/{requestId}` on the marketing domain. The files stay in Cloud Storage and require owner sign-in to download.
- **Customer receipt.** Include the request reference and that SightSinger will follow up by email. Use the service inbox as the reply address. Keep the receipt short and exclude the submitted brief, files, and owner link. The receipt is transactional and does not subscribe the customer to a mailing list.

Use Brevo’s transactional API. Follow the existing Sing All pattern of saving outbox entries alongside the business record, then delivering them with retries. A Cloud Scheduler job calls a dedicated worker route on the marketing backend approximately every five minutes. The route verifies the Google OIDC token, its expected audience, and the configured scheduler service account. Each run claims a bounded batch with expiring leases and retries transient errors with backoff. Save Brevo’s message ID on acceptance, record terminal failures, and alert on stuck or failed owner notifications. If the provider accepts a send but the response is lost, a retry can produce a duplicate email with the same reference. [Sing All mail outbox](../../src/backend/sing_all_mail.py) · [Brevo transactional email](https://developers.brevo.com/reference/send-transac-email) · [Cloud Scheduler HTTP authentication](https://cloud.google.com/scheduler/docs/http-target-auth)

### What the owner does after receiving the email

1. Click **Open request** and sign in with the existing SightSinger account if prompted. Once the server authorizes the account, return to the same request. An account without access sees **Access denied** and can switch accounts.
2. Read the original brief and lyric-language field. Click **Download** next to each file you need. Each download rechecks the owner’s authorization and issues a short-lived URL for that exact file generation. An expired URL can be refreshed by clicking **Download** again.
3. Return to the **Solutions request received** email in your inbox and click **Reply**. Use that thread to clarify requirements and send the quote or sample. Check the terms for any proposed offline voice before quoting. If the customer accepts, send a unique Stripe payment link manually, verify payment, and deliver by email or private link.
4. Update **Follow-up status** on the private request detail screen. Use **In review** while assessing the job, **Awaiting customer** after emailing a question or quote that needs a response, and **Closed** when the request is finished or has been declined. New submissions start at **New**. Saving the status updates the request record and its row in the owner list.

The owner-only list at `/admin/custom-service-requests` shows newest first, with the request reference, submission date, reply email, category, follow-up status, and any owner notification failure. If the notification is delayed or missed, open the request from the list and use the reply address and reference shown there to start an email from your inbox.

### Server authorization on every admin request

- **Owner session.** After a fresh Google or email-link sign-in, a same-origin session endpoint verifies the Firebase ID token, checks that its authentication time is within five minutes, and checks its UID against the server-only `CUSTOM_SERVICE_ADMIN_UIDS` allowlist. If those checks pass, it issues an eight-hour Firebase session cookie. Use an `HttpOnly`, `Secure`, `SameSite=Lax` cookie named `__session`, which Firebase Hosting forwards to the marketing backend. Validate the request origin on session creation and other state-changing requests. Only accept a known same-site admin path as the post-sign-in destination. [Firebase session cookies](https://firebase.google.com/docs/auth/admin/manage-cookies) · [Firebase Hosting cookie forwarding](https://firebase.google.com/docs/hosting/manage-cache#using_cookies)
- **Authorization per request.** Every protected page render, admin API handler, and server action must run the same server-side guard. This covers direct page links, list and detail reads, client navigation and prefetch requests, status updates, and download requests. Verify the Firebase session cookie, including revocation, and check the verified UID against the current allowlist before any private data read, write, or download URL issuance. Apply the guard at the server entry point for each operation. UI visibility and initial session creation do not grant subsequent access.
- **Deny by default.** Missing, invalid, expired, or revoked credentials send a page visitor to sign-in or return `401` from an API. A signed-in account outside the allowlist receives **Access denied** or `403` without request data or file metadata. An empty or invalid allowlist denies all admin access. Removing a UID from the active configuration blocks that UID on subsequent requests, including with an existing session.
- **Protect responses and attachments.** Render the admin pages dynamically and return `Cache-Control: private, no-store` for private pages and API responses. Exclude admin pages from search indexing. The email link identifies the request and carries no credentials. The download handler checks the allowlist, resolves the file from the request’s stored manifest, and issues a short-lived URL for its recorded generation. An already issued Cloud Storage URL can be used until it expires.

## Phase 1 deployment changes

| Component | Change |
| --- | --- |
| Marketing Next.js / Firebase App Hosting | Deploy to the existing `sightsinger-marketing-be` backend. Add the public page, shared navigation, sitemap entry, private owner views with follow-up status editing, intake/admin APIs, and scheduler route. Use the existing Firebase sign-in and the existing Turnstile widget with server verification on intake. Configure `CUSTOM_SERVICE_ADMIN_UIDS` in the server runtime and update the marketing privacy copy. |
| Firebase Hosting and DNS | The existing marketing catch-all routes the new paths to the marketing backend. Verify public and private route behaviour at `sightsinger.app`, including sign-in return and cache headers. The current routing needs no planned rewrite or DNS change. |
| Firestore | Add the server-owned requests, upload sessions, mail outbox, and rate-limit collections. Use Firestore’s single-field indexes for the owner list, due work, and expired records. Verify direct client access is denied. Give the marketing runtime the required server access. |
| Cloud Storage and IAM | Create the private requests bucket in the selected production region. Configure browser upload CORS for approved site origins, the runtime service identity, keyless signing permission, and storage retention. Use a separate bucket so these policies are scoped to request uploads. |
| Cloud Scheduler and monitoring | Create the authenticated dispatch and cleanup schedule. Configure the scheduler identity, expected audience, monitoring for aged pending notifications or terminal failures, and an operator rerun procedure. Deploy the route in the marketing service. |
| Brevo and Secret Manager | Configure a verified sender, owner inbox, service reply address, and runtime access to a transactional API key and Turnstile secret. Test both emails against controlled inboxes before enabling public intake. |

Phase 1 deploys through the marketing backend and its Google Cloud dependencies. Studio’s SPA and orchestration, the synthesis and part-preparation workers, and Stripe billing are later-phase integration points. [Hosting topology](../runbooks/single-domain-hosting.md) · [Firebase deployment config](../../firebase.json) · [Marketing runtime config](../../marketing/apphosting.yaml)

### Rollout and launch checks

Provision storage, IAM, secrets, Firestore indexes, and the scheduler identity first. Deploy with public submission and the menu entry disabled until owner access and email have been exercised in a controlled environment. Enable the form and navigation together. Use the intake switch to pause new submissions if needed while preserving the owner’s access and notification processing.

Use the [Phase 1 deployment runbook](../runbooks/custom-services-phase-1.md) to configure App Hosting, Cloud Storage, the scheduler, and email.

- Scroll through the three sections on desktop and mobile. Verify the footer stays at the bottom and the CTA can open the dialog from every section. Check that reduced motion shows the content without the perspective effect. Verify keyboard focus stays in the dialog, Escape returns focus to the CTA, and reopening preserves an entered brief.
- Submit as a guest with just an email and brief, then submit with multiple files and `Hebrew with a German pronunciation approximation`. Check the receipt, owner notification, and exact text and original files in the owner view.
- From a controlled owner inbox, reply to the request notification and check that the reply goes to the submitting customer. Set the request to **Awaiting customer** in the admin screen, reload the page, and verify the saved status in the request detail and owner list. Only the submission creates email outbox entries.
- Try an oversized file, an interrupted upload, a repeat submission, and an abandoned session. Confirm the customer can recover, one finalized request exists, and cleanup preserves accepted originals.
- Force a temporary Brevo failure. Confirm the request appears in the owner list, retries can recover, and a terminal owner notification failure is visible.
- Open the owner list and a forwarded request link while signed out and with a non-owner account. Call the list, detail, status update, and download endpoints directly in both cases. Confirm the server denies access to all of them without exposing request or file metadata. Repeat with an expired or revoked session and with an existing session whose UID has been removed from the active allowlist. Verify the status is unchanged and no download URL is issued.
- Confirm that an allowlisted owner returns to the requested page after sign-in through `sightsinger.app`, can download and update status, and can obtain a fresh link after a previous download URL expires. Check that private page and API responses are served with `private, no-store`.
- For local checks, use an isolated Firebase test project on unused alternate ports. Stop only emulator processes started for those checks. Test signed URLs, CORS, Scheduler authentication, and Brevo with controlled cloud resources before production launch.

## Subsequent phases

| Phase | Outcome |
| --- | --- |
| **2. Studio referrals** | Offer a contextual button that opens the request dialog directly from chat when users ask for hands-off help or have a confirmed capability gap. Add an upload-screen entry for a PDF or a persistent file-specific parse problem. Use structured diagnostics for unresolved split and lyric coverage, and chat intent for requested finish work. Keep temporary errors and billing issues on their normal paths. Let the customer review any proposed brief and explicitly choose files to carry over. This phase affects the Studio SPA and assistant/backend routing. |
| **3. Assisted triage** | Derive reliable score facts where available and suggest **Small**, **Medium**, **Complex**, or **Needs review**, with reasons and up to two clarification questions. Review the results internally first. Once quotes and actual effort provide a baseline, optionally show customers complexity and owner-configured reference price and turnaround bands. The owner still confirms scope, usage terms, and the actual quote. |
| **4. Quote and payment tracking** | Record quote versions, scope, sample approval, revisions, voice terms, and customer acceptance. Create a one-time Stripe payment link for the accepted quote and reconcile payment with signed, repeat-safe webhooks that verify the quote and payment status. The owner continues to check and deliver the finished files. |

Phase 1 is ready to launch once customers can submit reliably and the owner can retrieve a request and its originals independently of email delivery.
