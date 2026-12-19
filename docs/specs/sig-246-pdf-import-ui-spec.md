# SIG-246 PDF import: UI, and the UI–backend API

Status: draft, 2026-12-18. Linear: SIG-246.
Companion: [sig-246-pdf-import-backend-spec.md](sig-246-pdf-import-backend-spec.md) (the Fermata read, the repair
agent, deployment).
Design source: the round 3 prototype on branch `prototype/sig-246-pdf-import-b` (commit c44a881):
`ui/src/prototype/pdfImport/`, `ui/prototype/pdf-import.html`, fake data in `ui/public/prototype-data/pdf-import/`.
The feedback that led to it is in [sig-246-pdf-upload-ui-options.md](sig-246-pdf-upload-ui-options.md) §6.

This spec owns the API contract (§6). The backend spec implements it. The SIG-244 draft's UI (a draft preview
sheet, a banner and a flags list) is dropped.

## 1. What the user gets

The user drops a PDF score into the studio, the same way they add a MusicXML file. The studio then works like
this:

- **The score panel** shows the PDF's pages. Pages with music are already ticked. On each page, the spots the first
  reading wasn't sure of are circled in red, like a human reviewer's marks. Each circle has a short handwritten
  note.
- **The chat** shows a card in the style of the Sing All card: the song title and composer, what will be fixed, the
  price, and a **Fix It** button.
- **On Fix It**, the score is converted and checked, in about 10 minutes. The user may close the app; an email
  follows.
- **When it is done**, the score panel shows the new score, as if a MusicXML file had been uploaded. The chat asks
  which part to sing first.

**The PDF is gone after Fix It.** There is no side-by-side view and no "original PDF" switch (Alan, round 3).

## 2. The flow

| # | The user | Chat panel (left) | Score panel (right) |
|---|---|---|---|
| 1 | Drops a PDF anywhere on the studio, or picks one with "Choose a file" or **+** → "Add a score…" | User bubble "Added {file}". The card bubble, with the lead line "Opening your PDF in the score panel…" | Header "Opening your PDF…". One skeleton thumbnail per page (the count comes from the PDF, read locally) |
| 2 | Waits about 1 s (`POST` returns `choosing`) | Lead line: "I've opened your PDF in the score panel. Tick the pages you want as a score; I've already ticked the pages with music." The card shows its title, composer, table and **Fix It · N cr** | Header "Choose the pages · {file}". `PagePicker`: thumbnails with ticks, "N bars to check" red chips, a "No music found" label, Select all / Select none, and a review line |
| 3 | Ticks or unticks pages | The table (pages, bars, circled bars, time, total) and the button price update | Ticks change |
| 4 | Clicks a page | – | `PageViewer` opens inside the panel: the page at full width, with red circles. Hover or tap a circle for its handwritten note. ‹ › move between pages; Esc or ✕ closes. At 980 px wide or less, the viewer bar has its own **Fix It · N cr** |
| 5 | Edits the title (optional) | The title field in the card | – |
| 6 | Presses **Fix It** | The card turns into progress: "Fixing your score: checking all {bars} bars, starting with the {n} circled bars. About {m} min left. You can close SightSinger; I'll email you when it's ready." There is a progress bar and a **Stop** link. | Header "Converting your PDF…". The chosen pages, with a scan line moving down |
| 7 | Waits, or leaves and comes back | – | – |
| 8 | – | The card shows "✓ Fixed · {N} cr", or an unfinished ending if the budget ran out first (§2.1). Below it, the chat model's message, e.g. "Your score is ready… Which part would you like me to sing first?" | Header "Converted from PDF". The score, exactly as after a MusicXML upload |

- **Cancel** (a link on the card while choosing): the import is deleted and the studio returns to what it was
  before the drop.
- **Stop** (while fixing): the repair stops, nothing is charged, and the studio returns to what it was before.

### 2.1 When the budget runs out

Decided by Alan on 2026-12-19 (backend D4). The user never sees the agent's budget or its wrap-up (backend §8.6).
The card shows the usual progress until the job ends. Then:

| Ending | Score panel | Card | Credits | Chat message (written by the chat model) | Email |
|---|---|---|---|---|---|
| **Finished:** the checks pass and the agent reports nothing left | the new score | "✓ Fixed · N cr" | the quote is charged | as for any finished fix | "Your score is ready" |
| **Partly fixed:** the agent listed changes and its file opens | the partly fixed score | "Partly fixed · N cr", the bars left and **Fix the rest · M cr** | the quote is charged | the fix isn't finished because the budget ran out; what's left; would they like to fix the rest for M credits | "Your score is partly fixed" |
| **Nothing fixed:** no changes listed, or the file doesn't open | back to before | "Not fixed · nothing charged", the bars left and **Fix the rest · M cr** | none | the same, starting again from Fermata's file | "We couldn't finish your score" |

- **The new quote, M,** uses the same rule as the first one, counting the bars the agent reported as left in place
  of the circled bars: "30 credits, plus 1 for every 2 bars left" (backend §11). A bar on two staves counts twice.
- **Fix the rest** works like Fix It. The card turns into progress, and the job starts from the partly fixed score
  (or from Fermata's file).
- **The offer lasts 7 days,** and only while the Song's score is this one. After that the button goes, and the card
  keeps its first line.

**While it runs:**
- The progress bar reaches 95% once spend passes the cost fit (half the budget), and stays there until the end.
- "About {m} min left" counts down and stays at "About 1 min left" if the job runs long.
- The wrap-up shows nothing new. `stage` is `checking` while the last file is checked, then `saving`.

**Example: Obradors with a $1.50 budget** (the live tests of 2026-12-19, backend §2). In the product, Obradors would
be quoted 48 credits with a $4.80 budget, and it normally costs about $3.05. So this shows what a user would see if a
score like it ran out of budget.

With prompt v2.5 (run b1p5v25):
1. **Fix It:** the card reads "Fixing your score: checking all 22 bars, starting with the 35 circled bars. About {m}
   min left…".
2. **About 7 minutes of progress.** With this budget, the bar passes 95% about half way and stays there.
3. **At $1.15 the budget runs low.** The agent is told to stop. It submits its file with 5 changes, 2 doubts and
   3 items left. The user sees no change.
4. **The ending:** the agent listed changes and its file opens, so the score is **partly fixed**.
   - The checks found one problem: in bar 20 of the piano's lower staff, the clef change is probably placed late.
   - The 3 items left include "final re-check of all 22 bars, all staves, not run", so all 66 staff-bars count, and
     the new quote is 30 + 33 = **63 credits**.
5. **The user sees:**
   - the score in the panel: all 607 notes, lyrics and slurs match the reference;
   - the card "Partly fixed · 48 cr", "Bars left to fix: 66" and **Fix the rest · 63 cr**;
   - the chat model's message, for example: "Your score is ready, but I ran out of budget before I could finish
     checking it, so it may still have mistakes. Bar 20 of the piano's left hand may change clef in the wrong place,
     I didn't re-check the slurs and tuplet brackets in the piano arpeggios, and I didn't run a final check of the
     whole score against the PDF. I can fix the rest for 63 credits. Would you like me to?"

With prompt v2.4 (run b1p5):
- The agent listed no changes and submitted Fermata's file unchanged, so **nothing was fixed**: nothing is charged,
  and the score panel goes back to before.
- Its 8 items left include "renumber all 22 bars", so all 66 staff-bars count, plus 1 for the missing credits text:
  67, so the new quote is 30 + 34 = **64 credits**.
- The card reads "Not fixed · nothing charged", "Bars left to fix: 67" and **Fix the rest · 64 cr**.
- The chat model says nothing was fixed before the budget ran out, lists the 8 items (the missing piano arpeggios in
  18 bars, 5 lyric elisions, the vocal beams…) and offers to fix it for 64 credits.

**Both offers are higher than the first quote of 48 credits,** because each time the agent listed one item that
covers every bar. That is open point D14 in the backend spec.

## 3. UI states

The UI state comes from the local upload state plus the import's `status` (§6.2). There is no second state machine
on the client.

| UI stage | When | Chat card | Score panel |
|---|---|---|---|
| `reading` | the PDF is dropped and the `POST` is in flight | lead line only, with a spinner | skeletons |
| `pages` | `status = choosing` | full card, Fix It enabled when ≥ 1 page is ticked and the quote is loaded | `PagePicker` (+ `PageViewer`) |
| `working` | `status = repairing` | progress, Stop | scan view |
| `done` | `status = done` | "✓ Fixed · N cr" | the committed score |
| `unfinished` | `status = unfinished` | "Partly fixed · N cr" or "Not fixed · nothing charged"; while the offer lasts, the bars left and **Fix the rest · M cr** (§5.2) | the partly fixed score, or back to before |
| `refused` | `status = refused`, or the `POST` failed | the reason (§6.4), and "Upload a MusicXML file instead" | back to before |
| `ended` | `failed`, `stopped`, `cancelled` or `expired` | one line by status (§6.4). For `failed`, the chat model's message follows | back to before |

"Back to before" means whatever the score panel showed before the drop: the empty studio, or the Song's existing
score.

## 4. Layout

- **Desktop (above 980 px):** the chat is on the left and the score panel on the right, as in the studio today. The
  viewer opens inside the score panel (absolutely positioned over the picker) and keeps the panel's size. Fix It is
  on the card only.
- **980 px or less:** the viewer bar gets its own Fix It button (the same component, the same quote), so the user
  can fix without going back to the chat.
- **640 px or less:** the viewer opens as a full-screen sheet (fixed position). Notes open as a bottom drawer, not a
  floating card.
- **Touch:** tap a circle to open its note; tap elsewhere to close it. There is no hover.
- Copy at all widths is the same.

## 5. Components

### 5.1 Studio integration (`MainApp.tsx`)

- **Accepting PDFs.** The file input's `accept` becomes `.musicxml,.xml,.mxl,.pdf` when `pdfImport.enabled` (§6.1).
  The "+" menu item reads "Add a score… · PDF, .musicxml, .xml or .mxl". The drop zone accepts the same types.
- **Routing.** `handleUpload` sends a `.pdf` (by MIME type or extension) to `startPdfImport(file)` and everything
  else to today's upload. Checks done before any request:
  - the existing `creditsLocked` → paywall check;
  - the existing "this replaces the current score" confirmation, when the Song already has a score;
  - the size: over `maxBytes` → the `pdf_too_large` copy (§6.4).
- **Song without a session yet.** As with upload, `ensureSession()` runs first.
- **Shared score loading.** When an import reaches `done`, the studio loads the score exactly as after an upload:
  - set the Song;
  - fetch the score XML and summary;
  - reset the instrument, mix and audio state;
  - navigate to `/app/song/{id}` if the Song is new.

  Today this sits inline in `handleUpload` (lines about 5355–5410). Move it into one function,
  `applyCommittedScore(sessionId, response)`, called by both upload and import. The import calls it with the
  `GET /sessions/{id}/score` result. This removes the copy instead of making a second one.
- **The score panel's content** is a choice made in one place:
  1. an import in `reading`, `pages` or `working` → `PdfImportPanel`;
  2. otherwise → today's score preview, or the empty studio.
- **The panel header** shows the import's text: "Opening your PDF…", "Choose the pages · {file}",
  "Converting your PDF…", or "Converted from PDF" (once done, until the next upload).
- **Score actions while an import is open.** While an import is choosing or repairing, the actions that use the
  Song's score are disabled, with the tooltip "Finish or cancel the PDF import first". This covers singing, Sing
  All, the part picker and score edits from the chat (D-U3). The chat itself stays open.

### 5.2 Chat card: `PdfImportCard`

- **Pattern.** The card follows `SingAllCard`:
  - it sits in an assistant bubble with the class `sing-all-inline-bubble`;
  - it uses the `sing-all-card sing-all-inline` classes;
  - it shows once, at the first chat entry carrying `pdfImportId` (§6.5).
- **Shared building blocks.** The card reuses the parts it has in common with `SingAllCard`: the table, the credit
  line, the primary button and the muted note. Those parts are copied in at most one more place; if a third card
  ever needs them, move them into a shared component then (rule of three).

Contents in `pages`:

```
PDF to score
[ editable title  ]  by {composer}                     # from import.draft; the title is required, ≤ 120 characters
┌───────────────────┬──────────┐
│ Pages             │ 2–7      │                       # pageRanges(): "2–5, 7"
│ Bars              │ 42       │                       # the sum of pages[].bars over the ticked pages
│ Circled bars      │ 24       │                       # the sum of pages[].circledBars over the ticked pages
│ Time              │ ~10 min  │                       # quote.etaSeconds
│ Fix total         │ 42 cr    │                       # quote.credits
└───────────────────┴──────────┘
30 credits, plus 1 for every 2 circled bars.           # from quote.rule (§6.2), never hard-coded
Page 1 has no music, so it isn't ticked.               # only when a non-music page exists
You have 120 cr · 78 left after      [ Fix It · 42 cr ]
I'll email you when it's done. If you stop it, unused credits come back.      Cancel
```

- **The price rule line** shows how the price is made: "{baseCredits} credits, plus 1 for every
  {circledBarsPerCredit} circled bars." The numbers come from `quote.rule`, so the line always agrees with the
  server. A **circled bar** is one bar on one staff inside a red circle. A circle around a whole system counts every
  bar on every staff in it (backend §11).
- **The quote.** The UI never computes a price. Each selection change calls `POST …/quote`, debounced by 300 ms, and
  drops any reply that doesn't match the current selection. While the quote loads, the button reads
  "Fix It · …" and is disabled.
- **Not enough credits.** When `quote.credits > quote.balance`, the button becomes **Top up** and opens the existing
  top-up flow (as `SingAllCard`'s `onTopUp` does). The line reads "You have {balance} cr · {credits} needed".
- **Fix It** sends `POST …/repair {quoteId, credits, title}`. The errors are handled as in §6.4.
- **In `working`:** the progress text from §2 step 6. The bar width is `repair.fraction`, and "About {m} min left"
  comes from `repair.etaSeconds`, rounded up to whole minutes, at least 1. A **Stop** link sends `POST …/stop`; it
  asks first: "Stop fixing? Nothing will be charged."
- **In `done`:** "✓ Fixed · {result.charged} cr".
- **In `unfinished`:**
  - The first line is "Partly fixed · {result.charged} cr", or "Not fixed · nothing charged" when
    `result.charged == 0`.
  - While `continueOffer` is set, a table follows ("Bars left to fix: {staffBarsLeft}", "Fix the rest:
    {credits} cr"), then the rule line "{baseCredits} credits, plus 1 for every {circledBarsPerCredit} bars left.",
    the credit line and **Fix the rest · {credits} cr**.
  - **Fix the rest** sends `POST …/continue {quoteId, credits}`, and the card turns into progress as after Fix It.
    Not enough credits → **Top up**, as for Fix It.
  - Once the offer has lapsed, only the first line stays.
- **In `refused` and `ended`:** one line of copy by code (§6.4). The card shows no price.

### 5.3 Score panel: `PdfImportPanel`

- **`Reading`:** one skeleton thumbnail per page, shown in the panel.
- **`PagePicker`:**
  - a grid of page thumbnails, each with a checkbox, the page number, the "N bars to check" red-ring chip (N is
    `page.circledBars`; shown when it is above 0), and "No music found" on pages without music;
  - **Select all / Select none**;
  - the review line: "{n} circled bars to check on the ticked pages · click a page to see them";
  - clicking the thumbnail opens the viewer; the checkbox only toggles.
- **The default selection** is every page with `music = true`. Pages without music can be ticked, and are priced
  like any page.
- **`PageViewer`:**
  - the page rendered at the panel's width;
  - one red ellipse per circle (§5.4), each a `<button>` whose `aria-label` is the note's title;
  - the bar holds ‹ ›, "Page n of N", the page's tick, ✕, and Fix It at 980 px or less;
  - a hint, "Tap a circle to see what I'll check";
  - keyboard: ← → move between pages, Esc closes.
- **`Working`:** the ticked pages, small, with a scan line animation (CSS only). With reduced motion, the scan line
  is replaced by a still progress bar.

### 5.4 Circles and their notes

**Placement.** Each `question` has `boxes` in PDF points, measured from the top-left of the page (§6.2). The viewer
draws them like this:
1. Scale by `renderWidth / page.widthPt`.
2. Merge the boxes of one question that overlap vertically into one ellipse. Two systems get two ellipses.
3. Pad each ellipse by 8 px on each side and 6 px above and below, and tilt it by ±0.6° (alternating, as in the
   prototype) so it looks hand-drawn.

**The note.** It uses the Kalam font, in `--pi-red-ink` for its title. The handwriting font is used only here (round 2).
The title starts with the bar, then the staff when one staff is named:
- "Bar {bar}" when the question covers one bar, "Bars {first}–{last}" when it covers more;
- then ", {partName}" when the question names one staff of a one-staff part;
- or ", {partName}, upper staff" / ", lower staff" when the part has two staves.

The UI words the note from `kind` only. It never shows Fermata's own `ask`/`why` text, which is technical and
English-only (backend D5).

| `kind` | Title (after the bar and staff) | Note |
|---|---|---|
| `part` | "which voice is this?" | "This line shows only some of the singers' staves, and the page doesn't say which voice they belong to. The AI will work out which voice each staff is, from the lines before and after." |
| `rest-or-longer` | "bar not filled" | "The notes here don't fill the whole bar. Usually a rest is printed small or hidden, or a note is held longer. The AI will check which." |
| `ink` | "something not read" | "Something printed here (a stem, a dot or a small sign) isn't in the first reading. The AI will look again at what's printed." |
| `other` | "rhythm doesn't add up" | "As first read, the notes in this bar add up to more or less than a full bar. The AI will read the rhythm again, note by note." |
| any new kind | "to check" | "The first reading wasn't sure about this spot. The AI will check it against the page." |

The B.2 sticky-note style stays in the prototype only. The product ships the circles (B.1).

### 5.5 Rendering the PDF

- **pdf.js** (`pdfjs-dist`, Apache-2.0), loaded on first use with a dynamic `import()`. Its worker is bundled by
  Vite (`?url`). Nothing is added to the main bundle.
- **Page count first.** On drop, pdf.js opens the local `File` and gives the page count within milliseconds, so the
  skeletons are right before the server answers.
- **Thumbnails:** rendered one page at a time, at 2× the thumbnail's CSS size, at most 400 px wide.
- **The viewer:** renders the open page at the panel's width × `devicePixelRatio` (capped at 2). It re-renders 200 ms
  after a resize, and keeps at most 3 rendered pages.
- **After a reload or on another device,** where the local file is gone, the bytes come from
  `GET /pdf-imports/{id}/source` (§6.1).
- **The client never parses music.** All bars, questions and page facts come from the server.

### 5.6 Reload, other tabs and other devices

**On opening a Song,** the workspace response (§6.5) gives `song.activePdfImportId`. When set, the UI fetches the
import:
- `choosing` → `pages`; the selection starts again at the default;
- `repairing` → `working`, with polling;
- terminal → no panel.

**The chat history** shows the user bubble "Added {file.name}" and the card, once, at the first entry with that
`pdfImportId`. A finished card shows its end line from the import's status.

**Another tab or device:** both poll the same record; there is no push.
- Fix It in one tab makes the other tab's next quote request return `import_not_choosing`. That tab then re-fetches
  and shows `working`.
- An expired import (24 h) shows the `expired` line, and the studio is back to before.

### 5.7 Copy, translation and accessibility

- **The copy** in this spec is the English source. It goes into the UI's message catalog like other studio copy.
  Error copy is keyed by `code` (§6.4). The chat model writes only the follow-up message at the end.
- **The circles** are buttons with labels.
- **The note** is a `role="dialog"` popover on desktop and a drawer on touch. Focus moves to it, and Esc returns
  focus.
- **Ticks** are real checkboxes, labelled "Page {n}".
- **Progress** has `aria-live="polite"` and updates at most once a minute.

## 6. UI–backend API

### 6.1 Endpoints

All of them sit behind the existing auth (Firebase ID token, App Check). Errors are JSON `{"code": …}` with the
status shown (§6.4).

| Method and path | Request | Response | Notes |
|---|---|---|---|
| `GET /pdf-imports/availability` | – | `PdfImportAvailability` | Feature flag and limits for this user |
| `POST /sessions/{sessionId}/pdf-imports` | multipart: `file` (the PDF), `replace` (`"true"` when the user confirmed replacing the score) | `201 PdfImport` with `status` `choosing` or `refused` | About 1 s (Fermata). A refused PDF is still a record (`201`), so it shows in the history. |
| `GET /pdf-imports/{importId}` | – | `PdfImport` | Polled while `repairing` (§6.6) |
| `GET /pdf-imports/{importId}/source` | – | `application/pdf` bytes | For pdf.js after a reload. `410 import_expired` once the files are gone. |
| `POST /pdf-imports/{importId}/quote` | `{pages: number[]}` (1-based, ascending, no repeats) | `PdfImportQuote` | Cheap; no model call. Valid for 30 min. |
| `POST /pdf-imports/{importId}/repair` | `{quoteId: string, credits: number, title: string}` | `PdfImport` with `status = repairing` | `credits` must equal the quote's. The server re-checks everything. |
| `POST /pdf-imports/{importId}/continue` | `{quoteId: string, credits: number}` | `PdfImport` with `status = repairing` | "Fix the rest". Only while `unfinished` with a `continueOffer`; `credits` must equal the offer's. |
| `POST /pdf-imports/{importId}/stop` | – | `PdfImport` | Sent while `repairing`. Once the import is terminal, it returns the record unchanged. |
| `DELETE /pdf-imports/{importId}` | – | `PdfImport` with `status = cancelled` | Only while `choosing` |

### 6.2 Types (TypeScript, in `ui/src/api.ts`)

```ts
export type PdfImportAvailability = {
  enabled: boolean;              // PDF_IMPORT_ENABLED and the allowlist, for this user
  maxBytes: number;              // 20 MB
  maxPages: number;              // pages read (40)
  maxChosenPages: number;        // pages fixed in one go (12)
};

export type PdfImportStatus =
  | "choosing" | "repairing" | "done" | "unfinished"
  | "refused" | "failed" | "stopped" | "cancelled" | "expired";

export type PdfImport = {
  id: string;
  sessionId: string;
  status: PdfImportStatus;
  createdAt: string;             // ISO 8601
  updatedAt: string;
  expiresAt: string | null;      // while choosing: createdAt + 24 h
  file: { name: string; bytes: number; pageCount: number };
  pages: PdfPage[];              // [] when refused
  questions: PdfQuestion[];      // [] when refused
  draft: PdfDraftInfo | null;    // null when refused
  repair: PdfRepair | null;      // set from Fix It on
  result: PdfResult | null;      // set when done or unfinished
  continueOffer: PdfContinueOffer | null;      // while unfinished and the offer lasts
  error: { code: PdfImportErrorCode } | null;   // set when refused or failed
  followUp: WorkspaceMessage | null;            // the chat model's message at the end (§6.5)
};

export type PdfPage = {
  page: number;                  // 1-based
  widthPt: number;               // PDF points (1/72 in)
  heightPt: number;
  music: boolean;                // at least one bar read on the page
  firstBar: string | null;       // printed bar numbers, e.g. "1", "12a"
  lastBar: string | null;
  bars: number;                  // bars that start on this page
  questions: number;             // circles on this page
  circledBars: number;           // bars on each staff inside this page's circles; prices the fix (§5.2)
};

export type PdfQuestionKind = "part" | "rest-or-longer" | "ink" | "other" | (string & {});

export type PdfQuestion = {
  id: string;
  page: number;                  // 1-based
  kind: PdfQuestionKind;
  bar: string;                   // the first bar, as printed
  bars: string[];
  staves: { partId: string; partName: string; staff: number; staffCount: number }[];
  boxes: [number, number, number, number][];   // [x0, y0, x1, y1] in PDF points, origin top-left, y down
};

export type PdfDraftInfo = {
  title: string | null;
  composer: string | null;
  lyricist: string | null;
  parts: { partId: string; name: string; staves: number }[];
};

export type PdfRepair = {
  attempt: number;
  pages: number[];
  title: string;
  credits: number;               // reserved
  stage: "starting" | "working" | "checking" | "saving";
  fraction: number;              // 0..0.95 while running; the UI shows it as is
  etaSeconds: number | null;
  startedAt: string;
  stopRequested: boolean;
};

export type PdfResult = {
  finished: boolean;             // false when the budget ran out first (§2.1)
  scoreId: string | null;        // null when nothing was committed (unfinished, nothing fixed)
  bars: number;
  parts: string[];
  charged: number;               // credits charged; 0 when nothing was fixed
};

export type PdfContinueOffer = {
  quoteId: string;
  staffBarsLeft: number;         // staff-bars the agent reported as left (backend §11)
  credits: number;               // rule.baseCredits + ceil(staffBarsLeft / rule.circledBarsPerCredit)
  rule: { baseCredits: number; circledBarsPerCredit: number; rateVersion: string };
  startFrom: "result" | "draft"; // the partly fixed score, or Fermata's file when nothing was fixed
  balance: number;               // the user's spendable credits now
  etaSeconds: number;
  expiresAt: string;             // 7 days, and only while the Song's score is this import's result
};

export type PdfImportQuote = {
  quoteId: string;
  pages: number[];
  bars: number;
  circledBars: number;
  credits: number;               // rule.baseCredits + ceil(circledBars / rule.circledBarsPerCredit)
  rule: { baseCredits: number; circledBarsPerCredit: number; rateVersion: string };
  balance: number;               // the user's spendable credits now
  etaSeconds: number;
  expiresAt: string;
};
```

- **What the client doesn't get:** Fermata's draft MusicXML, its `ask`/`why`/`choices`, the agent's budget and
  spend, the validation results, and the unread staff-bar counts (telemetry only; the price uses `circledBars`).
- **One source for these types.** The backend's Pydantic models are the source. A contract test compares their
  exported JSON schema with these types (backend §15).

### 6.3 Server rules the UI relies on

| Rule | So the UI can… |
|---|---|
| `POST …/pdf-imports` ends in `choosing` or `refused`, never in between | treat the `POST` reply as final for `reading` |
| A quote is for exactly the pages sent. Its `credits` never change, and the repair charges at most that. | show the quote's credits as the price, with no client maths |
| `repair` refuses a stale or changed quote (`quote_expired`, `quote_changed`) | re-quote and show the new price; never charge silently |
| Credits are charged only when a score is committed: one that passed the checks, or one the agent partly fixed before the budget ran out (backend D4). Stopping charges nothing. | say "If you stop it, unused credits come back" |
| A terminal record never changes again. `followUp` is set in the same write that makes the status `done`, `unfinished` or `failed` (`null` if the chat model failed) | stop polling at the first `done`, `unfinished` or terminal reply; poll again only after Fix the rest |
| One `choosing` or `repairing` import per Song, and one `repairing` per user | show one card per Song |
| A choosing import expires 24 h after it is created | show `expiresAt` nowhere; just handle `expired` |

### 6.4 Codes and their copy

| Code | HTTP | When | UI copy (English source) |
|---|---|---|---|
| `pdf_import_disabled` | 403 | the flag is off for this user | (the PDF option isn't offered) |
| `not_pdf` | 400 | not a PDF by its bytes | "That file isn't a PDF. Add a PDF, or a .musicxml, .xml or .mxl file." |
| `pdf_too_large` | 413 | over `maxBytes` | "This PDF is over {maxBytes/1 MB} MB. Try the pages you need as a smaller PDF." |
| `song_busy` | 409 | the Song is singing or has another import, and `replace` wasn't set | the existing "busy" copy for uploads |
| `credits_locked` | 402 | the existing upload rule | the existing paywall |
| `reader_unavailable` | 503 | the PDF reader service can't be reached (no record is made) | "I couldn't open PDFs just now. Try again in a minute." |
| refused `pdf_scanned` | 201 | no printed music vectors (a scan or a photo) | "This PDF is a scan or a photo. I can read PDFs made by notation software (MuseScore, Sibelius, Finale, Dorico…). If you have the MusicXML, add that instead." |
| refused `pdf_unreadable` | 201 | Fermata can't read it | "I couldn't read the music in this PDF. If you have the MusicXML, add that instead." |
| refused `pdf_encrypted` | 201 | password-protected | "This PDF is password-protected. Remove the password and add it again." |
| refused `pdf_too_many_pages` | 201 | over `maxPages` | "This PDF has more than {maxPages} pages. Try a PDF of just the piece you want." |
| `pages_invalid` | 400 | empty selection, out of range, or over `maxChosenPages` | "Choose up to {maxChosenPages} pages." (the UI blocks the other cases first) |
| `import_not_choosing` | 409 | quote, repair or cancel after the import moved on | none: re-fetch the import and show its state |
| `quote_expired`, `quote_changed` | 409 | a stale quote | none: re-quote; the button shows the new price |
| `title_invalid` | 400 | empty, or over 120 characters | "Give the score a title." |
| `insufficient_credits` | 402 | the balance fell since the quote | the button becomes Top up (§5.2) |
| `repair_active` | 409 | this user already has a repair running | "You already have a score being fixed. You can fix this one when it's done." |
| `import_not_found` | 404 | wrong user or id | the studio drops the card |
| `import_expired` | 410 | the source is gone | the `expired` line |
| status `unfinished`, charged | – | the budget ran out after the agent fixed part of the score | "Partly fixed · {N} cr" and the offer (§5.2), then the chat model's message |
| status `unfinished`, not charged | – | the budget ran out before the agent fixed anything | "Not fixed · nothing charged" and the offer (§5.2), then the chat model's message |
| `offer_expired` | 409 | Fix the rest after the offer lapsed | none: re-fetch the import; the button goes |
| `score_changed` | 409 | Fix the rest after the Song's score was replaced or edited | "This score has changed since, so I can't continue that fix. Add the PDF again to start over." |
| failed `job_failed`, `job_start_failed` | – | the repair crashed or didn't start; nothing charged | "Something went wrong while fixing your score. Nothing was charged." |
| status `stopped` | – | the user stopped it | "Stopped. Nothing was charged." |
| status `cancelled` | – | the user cancelled while choosing | "Cancelled." |
| status `expired` | – | 24 h with no Fix It | "This PDF import has expired. Add the PDF again to continue." |

These lines are UI copy for fixed outcomes. Anything that needs judgement or a question to the user comes from the
chat model, through `followUp`.

### 6.5 Changes to existing responses

- **`GET /songs/{songId}/workspace`:**
  - `song.activePdfImportId?: string`, set while an import is choosing or repairing.
  - `WorkspaceMessage.pdfImportId?: string`. The backend writes entries for create, Fix It and the end, each
    carrying the import's id. Their text is context for the chat model, the same as Sing All's entries. The chat
    shows the user bubble and the card once, at the first entry, in place of their text.
- **The follow-up message.** It is a normal assistant `WorkspaceMessage`, with no `pdfImportId`. It is also returned
  as `PdfImport.followUp`, so the polling tab shows it at once. The UI adds it to the chat once (by `id`); a reload
  finds it in the history.
- **`GET /sessions/{id}/score`** and the score summary don't change. A finished import is read with them, as after
  an upload.

### 6.6 Polling

- **Only while `repairing`.** Use the studio's existing back-off, `progressPollDelayMs` (1.2 s, 2.4 s, 4.8 s, then
  every 5 s, with its failure retry). It moves into a shared helper, because this is its second user.
- **Stop** at the first `done`, `unfinished` or terminal reply. Fix the rest starts polling again.
- **On `done`:** call `applyCommittedScore` (§5.1), then add `followUp`.
- **On `unfinished`:** call `applyCommittedScore` only when `result.scoreId` is set (partly fixed); otherwise the
  panel goes back to before. Then add `followUp`.
- **While `choosing`:** no polling. The UI refetches on window focus, so a Fix It in another tab shows up.

## 7. Analytics (the UI's existing `analytics.ts`)

| Event | Fields |
|---|---|
| `pdf_import_dropped` | `bytes`, `pages` |
| `pdf_import_pages_shown` | `pages`, `music_pages`, `questions`, `circled_bars` |
| `pdf_import_viewer_opened` | `page` |
| `pdf_import_note_opened` | `kind` |
| `pdf_import_fix_clicked` | `pages`, `circled_bars`, `credits`, `title_edited` |
| `pdf_import_topup_opened` | `needed` |
| `pdf_import_cancelled` | – |
| `pdf_import_stopped` | `fraction` |
| `pdf_import_done_seen` | `charged` |
| `pdf_import_unfinished_seen` | `charged`, `staff_bars_left`, `credits` |
| `pdf_import_continue_clicked` | `staff_bars_left`, `credits` |

No file names and no titles are logged.

## 8. Tests

**Playwright e2e** (`ui/e2e`), against a mocked API:
- the drop gives skeletons, then the picker with the default ticks;
- unticking a page re-quotes, and the price changes;
- the viewer opens, the circles sit at the scaled boxes, the note opens with the copy for each `kind`;
- Fix It at 980 px and at 640 px;
- Top up;
- Cancel;
- working → done → the score shown and the follow-up added once;
- working → unfinished, both kinds: the first line, the offer, Fix the rest → working again; `offer_expired` and
  `score_changed`; the offer gone after it lapses;
- every refusal code;
- `quote_changed` re-quotes;
- a reload during `working` resumes the card and the panel;
- `expired`.

**Against dev with the fake repair** (backend phase B1): one full pass with a real PDF from the corpus.

**Visual check** at 1280, 980, 768 and 375 px, against the prototype.

## 9. UI tasks

| Phase | Tasks | Needs |
|---|---|---|
| U1 | `PdfImportCard`, `PdfImportPanel`, `PagePicker`, `PageViewer`, the note wording, pdf.js loading; `applyCommittedScore` and the shared polling helper; the §6.2 types and the API client; e2e tests on a mocked API | this spec |
| U2 | Wire to dev: the availability check, create, quote, repair with the fake repair, stop, cancel, the workspace restore | backend B1 |
| U3 | Real repair on dev: progress, the `followUp`, the email link opening the Song; the `unfinished` card and Fix the rest | backend B2 |
| U4 | Launch behind the flag; the copy into the message catalog | backend B3 |

The prototype code under `ui/src/prototype/pdfImport/` is a reference, not production code. Rebuild the components
inside the studio, and don't ship `/prototype/pdf-import.html`.

## 10. Decisions for Alan

| # | Question | Recommendation |
|---|---|---|
| D-U1 | The chat lines "Opening your PDF…" and "I've opened your PDF…": who writes them? | **UI copy, shown as the card's lead line**, so they are instant and free. The chat model writes only the end message. |
| D-U2 | The price as pages change | **Ask the server each time** (debounced). Pricing logic lives in one place. |
| D-U3 | Score actions while an import is open | **Disable them**, with a tooltip. Two scores in play is confusing, and the commit replaces the score anyway. |
| D-U4 | Non-adjacent pages (e.g. 2, 3, 5) | **Allowed** (backend D9). The table shows "2–3, 5". |
| D-U5 | After `failed`: offer "Try again" with the stored PDF? | **Not in v1.** The user adds the PDF again. Revisit if the daily report shows failures. |
| D-U6 | Show the P2 warnings (lines and curves) anywhere? | **No.** The chat model may mention them in its follow-up; there is no list in the UI. |
| D-U7 | Accept the "Fix the rest" offer by replying in chat, as well as with the button? | **Button only in v1.** The chat model's message points to it. Accepting in chat would need a new chat tool that spends credits. |
