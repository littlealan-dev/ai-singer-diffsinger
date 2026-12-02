# Deploy SightSinger Custom Services Phase 1

The marketing repository deploys the Next.js code to `sightsinger-marketing-be`. The main SightSinger repository owns the Firestore rules. The existing Firebase Hosting catch-all serves the new public, admin, and API routes. Roll out the marketing release with intake paused while wiring up the resources below.

## Configure the marketing backend

| Environment variable | Value |
| --- | --- |
| `NEXT_PUBLIC_CUSTOM_SERVICES_ENABLED` | Build and runtime flag for the public page, menu, and sitemap entry. Defaults to `false` in `apphosting.yaml`. |
| `CUSTOM_SERVICES_PAUSED` | Runtime switch. Set to `true` to pause new requests while keeping admin review and scheduled processing available. |
| `CUSTOM_SERVICE_ADMIN_UIDS` | Comma-separated Firebase Auth UIDs for the approved owners. Start with the UID from **Firebase Console → Authentication → Users**. |
| `CUSTOM_SERVICE_BUCKET` | Name of the private requests bucket. |
| `CUSTOM_SERVICE_TURNSTILE_SECRET` | Secret for the widget configured by `NEXT_PUBLIC_TURNSTILE_SITE_KEY`. The marketing backend verifies the response and requires the canonical marketing hostname. |
| `CUSTOM_SERVICE_BREVO_API_KEY` | Brevo transactional API key. Store it and the Turnstile secret in Secret Manager and grant the App Hosting runtime service account access. |
| `CUSTOM_SERVICE_SENDER_EMAIL` | Verified Brevo sender address. |
| `CUSTOM_SERVICE_OWNER_EMAIL` | Private inbox for owner notifications. |
| `CUSTOM_SERVICE_REPLY_EMAIL` | Service inbox receiving replies to customer receipts. |
| `CUSTOM_SERVICE_SCHEDULER_AUDIENCE` | Exact OIDC audience for the Scheduler HTTP target. |
| `CUSTOM_SERVICE_SCHEDULER_SUBJECT` | Numeric `uniqueId` of the Scheduler service account. |
| `CUSTOM_SERVICE_CLOSED_RETENTION_DAYS` | Optional retention window. Defaults to 90 days after closing. Review the privacy policy and corresponding mailbox retention if changing it. |

`NEXT_PUBLIC_MARKETING_BASE_URL` must match the browser origin and the Turnstile hostname. Use separate settings and a separate bucket for any staging deployment. The Admin SDK uses the runtime identity. Grant it Firestore server access, Firebase Authentication permissions to mint and check sessions, bucket-scoped object permissions, and `iam.serviceAccounts.signBlob` for keyless signing. Confirm the IAM Service Account Credentials API is enabled.

## Prepare Cloud Storage and Firestore

Create a dedicated Cloud Storage bucket with uniform bucket-level access and public access prevention. Configure CORS for the approved marketing origin and browser `PUT` requests. For production, apply a bucket CORS configuration of this shape.

```json
[
  {
    "origin": ["https://sightsinger.app"],
    "method": ["PUT"],
    "responseHeader": ["Content-Type", "Cache-Control", "x-goog-content-length-range", "x-goog-if-generation-match"],
    "maxAgeSeconds": 3600
  }
]
```

Deploy the root repository’s Firestore rules and retain the default single-field indexes. The browser uploads one signed object at a time. Application cleanup removes abandoned uploads, expired rate-limit windows, and originals associated with closed requests after their retention period. Align bucket recovery settings, Brevo message retention, and the mailbox containing the owner notification with that policy.

## Schedule outbox dispatch and cleanup

Create a dedicated Cloud Scheduler calling identity. Set the app’s scheduler subject to the `uniqueId` from `gcloud iam service-accounts describe`. Schedule an authenticated `POST` every five minutes to `/api/internal/custom-services/dispatch` on the marketing Cloud Run service URL. Configure the exact same audience on Scheduler and the marketing backend. Grant the calling account the Cloud Run invoker role if required by service IAM. The route also verifies the OIDC token and its subject before processing any work. [Cloud Scheduler HTTP authentication](https://cloud.google.com/scheduler/docs/http-target-auth)

```sh
gcloud scheduler jobs create http custom-services-dispatch \
  --project="$SIGHTSINGER_PROJECT" \
  --location="$SIGHTSINGER_SCHEDULER_REGION" \
  --schedule='*/5 * * * *' \
  --uri="$SIGHTSINGER_MARKETING_RUN_URL/api/internal/custom-services/dispatch" \
  --http-method=POST \
  --oidc-service-account-email="$SIGHTSINGER_SCHEDULER_ACCOUNT" \
  --oidc-token-audience="$SIGHTSINGER_SCHEDULER_AUDIENCE" \
  --attempt-deadline=60s
```

Route Cloud Logging alerts for `custom_services_owner_notification_failed`, `custom_services_owner_notification_overdue`, and `custom_services_operation_failed` for `dispatch_custom_services` to the operator. Use **Run now** in Cloud Scheduler to process due work on demand. Retryable failures remain in the outbox. For a terminal failure, fix the cause, check the Brevo log for delivery, then requeue only the failed message if it is appropriate to resend. The private owner list remains the operational record when email delivery fails.

## Verify and enable

1. Confirm the legal operator identity, privacy contact, applicable lawful bases, transfer safeguards, and published retention criteria. Validate vendor settings and use controlled test inboxes before enabling production intake.
2. Exercise the workflow in staging. Submit a text-only request and a request with attachments. Verify both transactional messages, the owner notification `Reply-To`, the signed download and original bytes, private status updates, and the launch checks in the spec. Verify denied requests through the public Hosting domain and directly at the marketing origin.
3. After approval to launch, enable both the `NEXT_PUBLIC_CUSTOM_SERVICES_ENABLED` build flag and intake by setting `CUSTOM_SERVICES_PAUSED` to `false` for the release.
4. To pause live submissions, set `CUSTOM_SERVICES_PAUSED` to `true`. Keep the admin and Scheduler configuration in place so the owner can review submitted records and the worker can finish pending notifications.
