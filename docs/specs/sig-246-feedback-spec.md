# SIG-246: rate a converted score, and claim part of its credits

**Status: approved by Alan and built, 2026-12-31, on the branch `claude/sig-246-feedback`. Not deployed.** He added two
things to the draft: the percentage is a setting, and there is a deadline after which nobody can claim.

It adds to the [backend spec](sig-246-pdf-import-backend-spec.md), the [UI spec](sig-246-pdf-import-ui-spec.md) and the
[data dictionary](sig-246-logs-and-data.md).

## 1. What the user gets

![Mock-up](sig-246-reference/feedback-mockup.jpg)

Right after a PDF is converted, a form appears in the chat under the "Your score is ready" message:

1. **How do you rate the conversion?** A slider from 0 ("Unusable") to 100 ("100% accurate"), in steps of 1.
2. **Any feedback or suggestions?** Free text, optional, up to 1,000 characters.

The button says **Submit to claim 7 cr**. Any rating earns the same credits, so nobody gains by rating high.

## 2. The rules

```
offer    = round up (charged × PDF_IMPORT_FEEDBACK_PERCENT)        # made once, when the conversion is done
deadline = 30 days later, or the campaign's end if that comes first       # the campaign's end is read each time
claimed  = the offer, once, when the form is sent before the deadline
```

Production gives 30%. The mock-up and the examples in this document were made at 25%:

| Conversion cost | 25% | The user claims | At 30% |
|---|---|---|---|
| 21 cr | 5.25 | 6 cr | 7 cr |
| 24 cr | 6 | 6 cr | 8 cr |
| 26 cr | 6.5 | 7 cr | 8 cr |
| 30 cr | 7.5 | 8 cr | 9 cr |

| Case | What happens |
|---|---|
| Converted and charged | The form shows |
| Failed, stopped, refused, cancelled | No form: nothing was charged |
| Ran out of budget or time, partly converted | No form: the user has no finished score in the Song |
| Converted before this feature was live | No form: there is no offer |
| Sent twice, or from two tabs | The first one counts. The second answer shows the first rating, and adds no credits |
| Claimed in time, but the claim reaches the server after the deadline | Nothing is saved. The form keeps what was typed, says so, and the user may send it without credits |
| After the deadline | No credits any more. The form stays, with a plain **Submit**, and the rating is kept |
| The campaign has ended (`PDF_IMPORT_FEEDBACK_ENDS_AT`) | No credits for any conversion, old or new. The form stays, with a plain **Submit** |
| The Song has a newer score by then | The form still works: it is about that conversion |
| We change the percentage later | Offers already made keep their number of credits |
| We move the campaign's end | It counts at once for every conversion not rated yet. Moved later, credits come back for those within their 30 days |
| Claimed before the campaign ended | The user keeps the credits |

**It is a campaign, with one end for everybody.** `PDF_IMPORT_FEEDBACK_ENDS_AT` is not saved with the conversion: the
server reads it each time it shows the form, and again when a claim arrives. Only the number of credits and the 30 days
are saved with the conversion, so a changed percentage doesn't change what a user was shown.

### 2.1 Where the credits go

A conversion uses plan credits first, then Credit Packs. The claim first pays a negative balance, because a user with a
debt can't start anything. The rest goes back the other way, **last spent first**:

```
to debt  = the smaller of (claim, how far the plan balance is below 0)
to packs = the smaller of (what is left, what the packs paid), into the same packs, which keep their expiry date
to plan  = the rest

The packs are filled in the reverse of the order the conversion recorded, also when they expire on the same day.

A pack can't take its credits back when
  - it has expired, or
  - it was used up, and opening it again would leave the user with more than 5 packs
→ those credits go to the plan balance instead
```

| 26 cr were paid with | Claim of 7 cr goes to |
|---|---|
| 26 plan | 7 plan |
| 26 pack | 7 pack |
| 22 plan + 4 pack | 4 pack + 3 plan |
| 26 pack, expired since | 7 plan |

- **Why not always the plan balance?** It is reset every month, so credits bought in a pack would be lost at the next
  reset. And a user without a paid plan can only start a PDF or Sing All with pack credits: 7 credits in the free balance
  would not let them.
- **Why the limit of 5?** A user may be paying for a fifth pack at that moment. The purchase counts the open packs again
  when the payment arrives, and refuses a sixth. Opening an old pack in between would take the money and give no pack.
  So checkouts in progress count as packs here too.
- **Expired packs** count neither as a pack nor as credits, also when nothing has marked them as expired yet: the claim
  marks them. If a running job still holds credits in one, that pack stays as it is until the job ends.
- Plan credits claimed after a monthly reset are added to the new balance, and end at the next reset like the others.

## 3. The screen

| State | What shows |
|---|---|
| Offer | "Tell us your score and feedback. Any rating gives you 7 credits back, until 30 Jan 2027." Without credits: "… It helps us improve." |
| Not rated yet | The slider's knob is grey, "Drag to rate", Submit off. No number is chosen for the user |
| Rated | The number, large, "/ 100"; Submit on |
| Sending | Submit off, so a double click sends once |
| Not sent (network, server) | "Couldn't send your feedback. Please try again." The rating and the text stay |
| The claim reaches the server after the deadline | Nothing is saved: "The time to claim credits is over. You can still send your rating." The rating and text stay, and the button becomes **Submit**. The server's clock decides, not the device's |
| Sent | One line: "✓ Thanks! 7 cr added · You rated 92 / 100". Without credits: "✓ Thanks for your feedback" |
| Closed with ✕ or Close | One line with a button: "Rate to claim 7 cr". It opens the form again, with what was typed |

- **Place:** after the chat model's message of that conversion, or after the "Converted" line when there is no message.
  Later chat goes below it. A Song with two conversions can have two forms.
- **Coming back later:** the form is there again, because the import's record says there is an open offer. The browser
  remembers that it was closed (`localStorage`, per import).
- **Slider:** the browser's own range input, so arrow keys (±1), Page Up / Down, touch and screen readers work. It is
  announced as "Accuracy, 92 out of 100".
- **Text box:** stops at 1,000 characters, with a counter. Text is at least 16 px, so iPhones don't zoom in.
- **Balance:** the credit counter at the top updates by itself, as it does after every charge.
- **Look:** the styles of the form for sung takes. That form doesn't change.

## 4. Deployment architecture

**No new service, job, bucket, secret, permission or outside company.** The form is part of the web app, one route is
added to the main API, and the data goes to the database we already use.

```
 Browser (web app, Firebase Hosting)
   │  form, slider, counter
   │
   │  POST /pdf-imports/{id}/feedback      signed in, HTTPS
   ▼
 sightsinger-api (Cloud Run, us-east4)
   │  1. who is it, and is it their import
   │  2. check the rating, clean the text
   │  3. one database transaction ─────────────┐
   │                                           ▼
   │                                 Firestore
   │                                   pdfImportFeedback/{id}   new: rating and text
   │                                   pdfImports/{id}          offer, and "claimed"
   │                                   users/{uid}              balance
   │                                   topup_packs/{packId}     pack credits
   │                                   credit_ledger/{…}        the line in the history
   │  4. one log line, without the text
   ▼
 Cloud Logging                       Browser → Google Analytics: rating and yes/no "wrote something"
```

| Part | Change | Deploy |
|---|---|---|
| `sightsinger-api` | The route; the offer, made when a conversion ends | Yes |
| Web app | The form | Yes |
| `env/prod.env` | The two settings below | With the API |
| Firestore rules | None: the browser can't read or write a collection the rules don't name | No |
| Firestore indexes | None | No |
| Repair job, sandbox, PDF reader | None: the API ends a conversion, not the job | No |
| Billing service, Sing All, voices | None | No |
| Marketing site | One sentence on the privacy page (§7) | With its next deploy |

**Order:** API first, then the web app.

| Combination | Result |
|---|---|
| New API, old web app | Offers are saved; no form yet |
| Old API, new web app (after a rollback) | No offer in the answer, so no form. Nothing breaks |

**The settings.** The percentage counts for new conversions only, the end date for all of them.

| Setting | Value | Effect |
|---|---|---|
| `PDF_IMPORT_FEEDBACK_PERCENT` | `30` (1 to 100) | The form, with a claim |
| | `0` | The form, with a plain **Submit** and no credits |
| | empty | No form |
| `PDF_IMPORT_FEEDBACK_ENDS_AT` | `2027-01-31T23:59:59Z` | The campaign's end: nobody can claim after it, also when the 30 days are not over |
| | empty | Only the 30 days |

The deploy script refuses a value it can't read. If one gets through, the API logs `feedback_setting`. A wrong
percentage shows no form, and a wrong end date a form without credits: neither stops a finished conversion.

## 5. API

### `POST /pdf-imports/{importId}/feedback`

```
{ "rating": 92, "comment": "Two slurs in the Tenor are missing at bar 31.", "claim": true, "appVersion": "2.3.0" }
```

The browser never sends the number of credits. `claim` says that the button promised some. Any rating that arrives in
time gets them. The answer is the import's record, with:

```
"feedback": { "credits": 7, "until": "2027-01-30T…", "rating": 92 }
```

Every answer about an import has the same field. `rating` is null until the form is sent. `credits` is 0 and `until` is
null once the deadline has passed. The whole field is null when there is no form. The text is never sent back.

| Answer | When |
|---|---|
| 200 | Saved; or already sent before, with the first rating |
| 400 `feedback_invalid` | The rating isn't a whole number from 0 to 100, or the text is too long or not text |
| 401 / 404 | Not signed in / not this user's import |
| 409 `feedback_offer_expired` | `claim` is true, but there are no credits to claim any more. Nothing is saved |
| 409 `feedback_closed` | Not converted, or converted without a form |
| 503 `feedback_unavailable` | The database didn't answer. Trying again is safe |

### What the transaction does

```
read   feedback, import, its quote, user, credit reservation, the packs, checkouts in progress
if feedback exists       → return it, write nothing
if no offer              → 409
after the deadline       → `claim`: 409, save nothing. Else: save the rating, 0 credits
split the offer between packs and plan (§2.1)
write  feedback, import, user balance, packs, credit history       # all of them, or none
```

The feedback's ID is the import's ID, so the database itself can't hold two for one conversion. If two requests race, one
transaction runs again and finds the first one's feedback.

What each side paid comes from the conversion's own `credit_reservations` record (`reservedMonthlyCredits`,
`reservedTopupPacks`). A finished conversion is always charged exactly what was held, so it is also what was spent.

## 6. Data dictionary

### 6.1 New: `pdfImportFeedback/{importId}`, one per conversion rated

| Field | Type | Required | Meaning | Example |
|---|---|---|---|---|
| `importId` | text | yes | The import; the same as the record's ID | `a1b2…` |
| `uid` | text | yes | Who sent it | – |
| `sessionId` | text | yes | The Song | – |
| `rating` | whole number, 0–100 | yes | 0 = unusable, 100 = 100% accurate | `92` |
| `comment` | text, up to 1,000 | yes, may be empty | What the user wrote, as plain text | `"Two slurs…"` |
| `commentLength` | whole number | yes | To count comments without reading them | `48` |
| `createdAt` | time | yes | When it was sent | – |
| `creditsCharged` | whole number | yes | What the conversion cost | `26` |
| `creditsClaimed` | whole number | yes | What was given; 0 when the setting is 0 | `7` |
| `bars` | whole number | yes | Bars in the finished score | `48` |
| `circledBars` | whole number | yes | Bars in doubt before the conversion | `12` |
| `doubts` | whole number | yes | Doubts the AI itself listed at the end | `1` |
| `model`, `prompt`, `copyistRev` | text | when known | Which AI model, prompt and reader made the score | – |
| `appVersion` | text | when known | Version of the web app | `2.3.0` |

The last rows are copied from the import and its price quote (`circledBars`), so ratings can be compared by size,
model and version without opening each import. No email, name, file name, title, IP address or browser details.

### 6.2 Changed: `pdfImports/{importId}`

| New field | Type | Meaning |
|---|---|---|
| `feedbackOffer` | object | `credits`, `percent`, `until` (the 30 days, without the campaign's end). Written in the same transaction that ends the conversion |
| `feedbackGiven` | object | `rating`, `credits`, `at`. Written with the feedback; for the "Thanks!" line |

### 6.3 New kind of line in `credit_ledger`

ID `feedback_credit_pdf-import-{importId}`: one per conversion.

| Field | Type | Meaning |
|---|---|---|
| `userId`, `sessionId` | text | The user, the Song |
| `type` | text | `feedback_credit` |
| `jobId` | text | `pdf-import-{importId}-{round}`: the same ID as the charge |
| `amount` | whole number | Credits added, `7` |
| `planCredits`, `packCredits` | whole numbers | How it was split |
| `packs[]` | list | `packId`, `credits` for each pack |
| `balanceAfter`, `topupRemainingAfter` | whole numbers | Plan balance and pack credits afterwards |
| `createdAt` | time | – |

With an offer of 0 credits, no line is written.

### 6.4 Changed values in shared records

| Record | Change |
|---|---|
| `users/{uid}` | `credits.balance`, `credits.overdrafted`, and the `topupCredits` totals |
| `topup_packs/{packId}` | `creditsRemaining` goes up. A used-up pack becomes `active` again, without `exhaustedAt` |
| `credit_reservations/…` | Not changed: it stays the record of what the conversion cost |

### 6.5 How long we keep it

For good, like the import's record: we compare ratings between versions. Deleted by hand when a user asks for their data
to be deleted.

## 7. Safety and privacy

| Risk | What stops it |
|---|---|
| HTML or a script in the text | It is stored as text. The app never shows it again; anything that does must print it as text, never as HTML |
| A database command in the text | Firestore has no query language to break into: the text is only ever a value |
| Instructions to the AI in the text | It is never added to the chat's history or to any prompt. If an AI reads feedback for a report later, it gets it as quoted data, with no tools that change anything |
| A formula, if we export to a spreadsheet | Text starting with `=`, `+`, `-` or `@` gets a `'` in front. No export is built now |
| Hidden control characters | Removed. Text pasted from Word can contain them, so refusing it would stop an honest user |
| Very long text | 1,000 characters, checked in the browser and again on the server |
| Claiming twice, or for someone else's PDF | One record per import; only the owner's sign-in works |
| Asking for more credits | The browser sends no amount. The server reads the saved offer |
| Many requests | One feedback per paid conversion, so there is nothing to flood |

**Logs and Google Analytics never get the text.**

**Privacy page:** it covered the chat and the PDFs, but not a feedback form. Added: "If you rate a converted
score, we keep your rating and comments to improve SightSinger." The terms (§19, Feedback) already let us use it.

## 8. Measuring it

| Where | Event | Fields |
|---|---|---|
| Server log | `pdf_import_feedback` | `rating`, `commentLength`, `credits`, `planCredits`, `packCredits`, and the usual import fields |
| Server log | `pdf_import_rejected` | As for every PDF import error |
| Google Analytics | `pdf_import_feedback_shown` | `credits` |
| Google Analytics | `pdf_import_feedback_closed` | `rated` (yes/no) |
| Google Analytics | `pdf_import_feedback_sent` | `rating`, `has_comment`, `credits` |

**LATER,** in the daily report's PDF section: how many conversions were rated, the middle rating and the lowest ones, the
rating by model and by number of bars, credits given back, and the new comments. Test accounts are left out.

**Read ratings with care.** The credits bring in more ratings, but also some made only to claim. A slider moved once and
left at a random place looks like a real rating. Comments and the low ratings tell more than the average.

## 9. What it costs us

- At most 30% of the income of a conversion, plus rounding (under 1 credit each).
- On our 14 real conversions, at the price before the last change, profit would go from about 134% to about 64% if
  everybody claims. A rough guide.
- A conversion that uses its whole AI budget would lose money after a claim: about $0.52 on 26 credits.
- The percentage lowers it or turns it off for new conversions, and the end date stops it for all of them. That needs an
  API deploy, no code change.
- The postponed [credit refund](sig-246-credit-refund-draft.md) would come on top. If it is ever built, the claim must be
  30% of what is left after the refund.

## 10. Decisions (Alan, 2026-12-31)

| # | Question | Decided |
|---|---|---|
| 1 | Rounding, 30 days, credits back to the kind they were paid with | As in §2, from the mock-up discussion |
| 2 | A used-up pack when the user already has 5 packs | The credits go to the plan balance (§2.1) |
| 3 | A form after a partly converted round | No |
| 4 | Hidden control characters | Remove them instead of refusing the text |
| 5 | The sentence on the privacy page | Add it |
| 6 | Mention the percentage on the pricing and FAQ pages | No: we can then change it freely |
| 7 | When | Its own branch, merged after the 2.3.0 one, live before PDF import opens to everyone |
| 8 | The percentage | A setting. 25 at first; 30 for production, decided later the same day |
| 9 | Overall deadline | A setting: the end of 31 January 2027, UTC |

## 11. Build and test plan

**Build**

1. `src/backend/pdf_import/finish.py`: save the offer when a conversion is done.
2. `src/backend/pdf_import/feedback.py`: check the input, and the transaction. It reuses the text clean-up of
   `src/backend/feedback.py`, with its own limit.
3. `src/backend/credits.py` and `billing_topup.py`: give credits back, beside the functions that take them.
4. `src/backend/pdf_import/api.py`: the route, and the `feedback` field.
5. `ui/src/components/pdfImport/PdfFeedback.tsx`: the form; `api.ts`, `analytics.ts`, and its place in `MainApp.tsx`.
6. The data dictionary, the two PDF import specs, and the privacy page.

**Test** (emulators and fake conversions only: no AI, no real payment)

| Area | Cases |
|---|---|
| Amount | 21, 24, 26, 30 credits; 25%, 0%, not set, wrong; the setting changed after the offer; the end date before, within and after the 30 days |
| Where it goes | Every row of §2.1; two packs; an expired pack; a used-up pack with 4 packs, 5 packs, and a checkout in progress; a negative balance |
| Once only | Sent twice; two at the same time; the database fails in the middle, then again |
| Who | Another user; no offer; after the deadline; a PDF that isn't converted |
| Input | −1, 0, 100, 101, 50.5, `"92"`, true, nothing; 1,000 and 1,001 characters; emoji, Chinese, line breaks, HTML, control characters |
| Leaks | The text is in no log line, no answer, no chat history and no prompt |
| Browser | Form after a conversion, send, "Thanks!" and the new balance; close, open again, reload; keyboard only; phone width |

**Go live:** API, then the web app, for Alan's account only while PDF import is limited to it. One real rating, and check
the record, the balance and the credit history. Then it opens with PDF import.
