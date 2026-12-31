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

- **The score panel** shows the PDF's own pages, and the user ticks the ones to turn into a score (Alan, 2026-12-28;
  until then it showed Fermata's MusicXML drawn by OSMD, whose pages didn't match the PDF's). Every page with music
  is ticked to start. The server gets the bars on the ticked pages, never a PDF page number (D-U9). The spots the first reading couldn't read or
  wasn't sure of are circled in red, like a human reviewer's marks. Each circle has a short
  handwritten note.
- **The chat** shows a card in the style of the Sing All card: the song title and composer, what will be fixed, the
  price, and a **Convert** button.
- **On Convert**, the score is converted and checked, in about 10 minutes. The user may close the app. If they
  leave it open in a background tab, it chimes when the repair ends, as for Sing All (§5.3).
- **When it is done**, the score panel shows the new score, as if a MusicXML file had been uploaded. The chat asks
  whether to Sing All, or which part and verse to sing first.
- **If the budget runs out first,** the studio goes back to choosing pages, as a new round. The score panel shows the
  score so far, with the spots still left circled, and the same card's Convert carries on where the AI stopped
  (§2.1).

**The PDF is gone after Convert.** There is no side-by-side view and no "original PDF" switch (Alan, round 3).

## 2. The flow

| # | The user | Chat panel (left) | Score panel (right) |
|---|---|---|---|
| 1 | Drops a PDF anywhere on the studio, or picks one with "Choose a file" or **+** → "Add a score…" | User bubble "Added {file}". The card bubble, with the lead line "Opening your PDF in the score panel…" | Header "Opening your PDF…". Three skeleton thumbnails, until the score is drawn |
| 2 | Waits a few seconds (`POST` returns `choosing`) | Lead line: "I've opened your PDF in the score panel. Tick the pages you want as a score; they're all ticked to start." The card shows its title, composer, table and **Convert · N cr** | Header "Choose the pages · {file}". `PagePicker`: thumbnails with ticks, "N bars in doubt" red chips, Select all / Select none, and a review line |
| 3 | Ticks or unticks pages | The table (pages, bars, bars in doubt, time, total) and the button price update | Ticks change |
| 4 | Clicks a page | – | `PageViewer` opens inside the panel: the page at full width, with red circles. Hover or tap a circle for its handwritten note. ‹ › move between pages; Esc or ✕ closes. At 980 px wide or less, the viewer bar has its own **Convert · N cr** |
| 5 | Edits the title (optional) | The title field in the card | – |
| 6 | Presses **Convert** | The card turns into progress: "Converting your PDF: checking all {bars} bars, starting with the {n} bars in doubt. About {m} min left. You can close this page. Your score will be here when you come back." There is a progress bar and a **Stop** link. | Header "Converting your PDF…". The chosen pages, with a scan line moving down |
| 7 | Waits, or leaves and comes back | – | – |
| 8 | – | The card shows "✓ Converted · {N} cr". (If the budget ran out first, the studio goes back to step 2 as the next round, §2.1.) Below it, the chat model's message, e.g. "Your score is ready… Shall I Sing All, or which part and verse would you like first?" | Header "Converted from PDF". The score, exactly as after a MusicXML upload |

- **Cancel** (a link on the card while choosing): the import is deleted and the studio returns to what it was
  before the drop. From round 2, it asks first and reminds the user to download the score so far (§5.2).
- **Stop** (while converting): the repair stops, and nothing is charged for this round. In round 1 the studio returns to
  what it was before. From round 2 it goes back to the page choice as it was when this round started.

### 2.1 When the budget runs out: the next round

Decided by Alan on 2026-12-19 (backend D4). It isn't a new flow: the import goes back to step 2 as the next round,
and the user fixes the rest with the same screen, the same card and the same Convert.

**How a round ends.** The user never sees the agent's budget or its wrap-up (backend §8.6). The card shows the usual
progress until the job ends. Then:

| Ending | Credits | The Song's score | Next |
|---|---|---|---|
| **Finished:** the checks pass and the agent reports nothing left | this round's quote | the new score is committed | `done` (step 8) |
| **Partly fixed:** the agent listed changes and its file opens | this round's quote | **unchanged** (Alan, 2026-12-19); the score so far can be downloaded | the next round, showing the agent's file |
| **Nothing fixed:** no changes listed, or the file doesn't open | none | unchanged | the next round, showing the same pages as before |

The score is committed only when a round finishes. Each round that fixes something is charged.

**What round 2 changes** (and every round after it):

| | Round 1 | From round 2 |
|---|---|---|
| Score panel pages | the PDF's own pages | the **score so far:** the agent's last file, drawn by OSMD in the app's page layout. While no round has fixed anything, the PDF's own pages again. |
| Circles | the spots Fermata couldn't read or wasn't sure of | the spots the agent reported as left, each one still to fix or not checked yet. What the final check finds is only saved, not circled (Alan, 2026-12-25). One with no bar (a missing subtitle) is circled in the title area of the first page with music. |
| Notes | Fermata's own explanation (§5.4) | "still to fix" or "not checked yet", then the agent's own words: what's left and why. |
| Ticks | every page, changeable | locked: the round carries on with round 1's bars (§5.3) |
| Card | title, table, rule line, Convert | the same, with a reason section on top; the table counts bars to fix and spots to check (§5.2) |
| Price | 20 + 1 for every 20 bars, each counted on every staff that is printed, + 1 for each bar in doubt | 15 + 1 for every 3 bars to fix or spots to check (backend §11). A spot to check counts 1 however many bars it covers. 20 instead of 15 when the saved agent can't be resumed. |
| Convert | starts the agent | **resumes the same agent,** with its conversation and working files, so it doesn't read the PDF again (backend §8.10) |
| Cancel | deletes the import | asks first, and reminds the user to download the score so far (§5.2) |
| Expires | 24 h after the drop | 7 days after the round ended |
| Score actions (sing, Sing All…) | none: the studio acts as if the Song had no score (D-U3) | the same, for up to 7 days; Cancel brings the replaced score back |

**While it runs:**
- The progress bar reaches 95% once spend passes the cost fit (half the budget), and stays there until the end.
- "About {m} min left" counts down and stays at "About 1 min left" if the job runs long.
- The wrap-up shows nothing new. `stage` is `checking` while the last file is checked, then `saving`.

**Example: Obradors with a $1.50 budget** (the live tests of 2026-12-19, backend §2). It was written before
2026-12-25, when the final check's problems were still circled and priced; they no longer are. Its prices are those of
2026-12-20 (25 + 1 for every 3 circled bars); at today's, Obradors is 59 credits. In the product, Obradors would
be quoted 44 credits with a $4.40 budget, and it normally costs about $3.05. So this shows what a user would see if a
score like it ran out of budget.

With prompt v2.5 (run b1p5v25):
1. **Convert:** the card reads "Converting your PDF: checking all 22 bars, starting with the 57 circled bars. About {m}
   min left…".
2. **About 7 minutes of progress.** With this budget, the bar passes 95% about half way and stays there.
3. **At $1.15 the budget runs low.** The agent is told to stop. It submits its file with 5 changes, 2 doubts and
   3 items left. The user sees no change.
4. **The round ends partly fixed:** 44 credits are charged, and the Song's score doesn't change.
5. **Round 2. The score panel** shows the agent's file, drawn by OSMD: all 607 notes, lyrics and slurs match the
   reference. Its 3 items left are circled:
   - the whole score, not checked yet: "final check of the re-engraving against the PDF not run" (circled in
     page 1's title area, as prompt v2.6 asks for a check of every bar);
   - bars 1–10 and 13–20, piano, not checked yet: "cross-staff slurs, tuplet brackets and hidden rests";
   - bars 12 and 22, piano right hand, and bars 21–22, voice, not checked yet: "trill lines and hairpins".

   The final check found one problem the agent didn't list, circled too: bar 20, piano lower staff, still to fix,
   "the notes here aren't where the page prints them" (a clef change placed late). So round 2 has 1 bar to fix and
   3 spots to check: 15 + ceil(4 / 3) = **17 credits** (backend §11).
6. **The card** gets its reason section: "Not finished yet. I ran out of budget before I finished. Round 1 converted part
   of the score · 44 cr charged. 3 spots are left; I've circled them on the pages." with **Download the score so
   far**, then the table (1 bar to fix, 3 spots to check) and **Convert · 17 cr**.
7. **The chat model's message,** for example: "I ran out of budget before I could finish your score. So far I've added
   the 18 bars of piano arpeggios that were missing, fixed the lyrics in bars 7, 9, 13 and 17, and fixed the vocal
   beams and the hairpins. That round cost 44 credits. I haven't yet checked the piano's slurs and tuplet brackets,
   the trill lines in bars 12 and 22, or the whole score against the PDF; I've circled those. Press Convert and I'll
   carry on where I stopped. You can download the score so far from the card."
8. **Convert** resumes the agent with its conversation and files. Its first call reads the saved conversation without
   the cache: $0.32 for this test's 99k tokens, about $0.69 after a real 44-credit round (backend §8.10). That leaves
   about $0.51 of the $1.70 budget before the wrap-up, for the engrave check, the bar 20 clef and the submit.

With prompt v2.4 (run b1p5):
- The agent listed no changes and submitted Fermata's file unchanged, so **nothing was fixed**: nothing is charged.
- Round 2 shows Fermata's draft again, with the agent's 8 items circled, all still to fix. The missing subtitle and credits and the
  bar numbering are about the whole score, so both sit in page 1's title area and count 1 each. The others name 57
  staff-bars (the vocal beams, lyrics, trill and hairpins, and the piano arpeggios). The final check's 74 problems
  on Fermata's file mostly fall on those; two lyric lines add bars 8 and 14 on the voice, and the missing words add
  one more title-area circle. Round 2 costs 15 + ceil(62 / 3) = **about 36 credits**.
- The reason section reads "Round 1 made no progress, so nothing was charged.", with no Download.
- Convert resumes the agent, which has already read the PDF's vectors ($1.00 of work in that run).

**Round 2 starts from 15 credits, not 20,** because the resumed agent doesn't read the PDF again: the base is set from
the run logs (backend §11, D14). There is no cap: a round with more left to fix than round 1 costs more.

## 3. UI states

The UI state comes from the local upload state plus the import's `status` (§6.2). There is no second state machine
on the client.

| UI stage | When | Chat card | Score panel |
|---|---|---|---|
| `reading` | the PDF is dropped and the `POST` is in flight | lead line only, with a spinner | skeletons |
| `pages` | `status = choosing`, any round | full card, Convert enabled when ≥ 1 page is ticked and the quote is loaded; from round 2, with the reason section | `PagePicker` (+ `PageViewer`): the PDF's pages, or the score so far |
| `working` | `status = repairing` | the agent's notes, progress, Stop | the agent's last checked score, as a PDF; before there is one, the chosen pages |
| `done` | `status = done` | "✓ Converted · N cr" | the committed score |
| `refused` | `status = refused`, or the `POST` failed | the reason (§6.4), and "Upload a MusicXML file instead" | back to before |
| `ended` | `failed`, `stopped`, `cancelled` or `expired` | one line by status (§6.4) | back to before |

A crash never ends the import, in any round (D-U5): it returns to `pages` as the round started, with `error` set, and the
chat model's message explains it. A stop returns to `pages` from round 2; in round 1 it ends the import.

"Back to before" means whatever the score panel showed before the drop: the empty studio, or the Song's existing
score.

## 4. Layout

- **Desktop (above 980 px):** the chat is on the left and the score panel on the right, as in the studio today. The
  viewer opens inside the score panel (absolutely positioned over the picker) and keeps the panel's size. Convert is
  on the card only.
- **980 px or less:** the viewer bar gets its own Convert button (the same component, the same quote), so the user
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
- **Not while the Song is busy** (Alan, 2026-12-31): while anything is read, sung, split, mixed, converted, zipped,
  stopped or saved in the Song, no score can be added to it, of any kind. The menu, the file input, the demo songs, Replace and
  both drop areas share one rule and one tooltip: "Stop the current task or wait for it to finish before uploading a new
  score." New Song stays open.
- **Song without a session yet.** As with upload, `ensureSession()` runs first.
- **One way to change state: reload the Song.** Whenever an import starts, ends or changes round, the studio opens the
  Song again from the server, in place (`openSong(songId, { inPlace: true })`). The score, the chat, the follow-up
  message and the title then all come from the workspace, as after a page reload. There is no second path that builds
  the same state from an import's reply. A new Song also navigates to `/app/song/{id}`.
- **The score panel's content** is a choice made in one place:
  1. an import in `reading`, `pages` or `working` → `PdfImportPanel`;
  2. otherwise → today's score preview, or the empty studio.
- **The panel header** shows the import's text: "Opening your PDF…", "Choose the pages · {file}",
  "Converting your PDF…", or "Converted from PDF" (once done, until the next upload).
- **No existing score while an import is open** (D-U3). While an import is reading, choosing or repairing, the studio
  acts as if the Song had no score: no player, part picker, Sing All or score edits. After Replace, the server keeps the
  replaced score until the new one is committed, and the studio shows it again if the import is refused, stopped,
  cancelled or expired. The chat stays open; the backend tells the chat model that a PDF import is open and gives it no
  score, so it can't sing the replaced one (backend §8.8).

### 5.2 Chat card: `PdfImportCard`

- **Pattern.** The card follows `SingAllCard`:
  - it sits in an assistant bubble with the class `sing-all-inline-bubble`;
  - it uses the `sing-all-card sing-all-inline` classes;
  - it shows once per round, at the round's first chat entry carrying `pdfImportId` (§6.5). An earlier round's
    card shrinks to one line: "Round 1 · partly converted · 44 cr" or "Round 1 · no progress · not charged".
- **Shared building blocks.** The card reuses the parts it has in common with `SingAllCard`: the table, the credit
  line, the primary button and the muted note. Those parts are copied in at most one more place; if a third card
  ever needs them, move them into a shared component then (rule of three).

Contents in `pages`:

```
Not finished yet                                       # from round 2 only: the reason section
I ran out of budget before I finished.
Round 1 converted part of the score · 44 cr charged    # or "Round 1 made no progress, so nothing was charged."
3 spots are left. I've circled them on the pages.
[ Download the score so far ]                          # only when import.scoreSoFar is set
───────────────────────────────
PDF to score
[ editable title  ]  by {composer}                     # from import.draft; the title is required, ≤ 120 characters
┌───────────────────┬──────────┐
│ Pages             │ 2–7      │                       # pageRanges() of the ticked pages: "2–5, 7"
│ Bars on all staves│ 168      │                       # quote.bars: the bars on the ticked pages, each once per staff
│ Bars in doubt     │ 17       │                       # quote.circledBars: the circled bars on the ticked pages
                                                       # from round 2, two rows instead: Bars to fix (quote.fixBars)
                                                       # and Spots to check (quote.checkSpots)
│ Time              │ ~10 min  │                       # quote.etaSeconds
│ Total             │ 46 cr    │                       # quote.credits
└───────────────────┴──────────┘
20 credits, plus 1 for every 20 bars and 1 for         # from quote.rule (§6.2), never hard-coded
each bar in doubt. A bar counts once on each staff.    # from round 2: "15 credits, plus 1 for every 3 bars to fix
                                                       # or spots to check."
You have 120 cr · 74 left after      [ Convert · 46 cr ]
If you stop it, unused credits come back.                                    Cancel
```

- **The reason section** (from round 2) comes from `import.lastRound` (§6.2). Its lines are UI copy; the chat
  model's message above the card explains in its own words. After a crash, in any round, it shows the crash
  line from §6.4 instead.
- **Download the score so far** fetches `GET …/score-so-far.musicxml` and saves it as "{title} (not finished).musicxml".
- **The price rule line** shows how the price is made: "{baseCredits} credits, plus 1 for every
  {barsPerCredit} bars and 1 for each bar in doubt. A bar counts once on each staff." The numbers come from `quote.rule`,
  so the line always agrees with the server. The **bars** are the ones on the ticked pages, each counted once on every
  staff the PDF prints there. A **bar in doubt** is one bar on one staff inside a red circle (backend §11 calls it a circled bar).
- **From round 2,** the table shows **Bars to fix** and **Spots to check** instead of Bars in doubt, and the rule line
  reads "{baseCredits} credits, plus 1 for every {circledBarsPerCredit} bars to fix or spots to check." A bar to fix is
  one bar on one staff inside a circle that is still to fix; a fix with no bar counts as 1. A spot to check counts 1
  however many bars it covers.
- **The quote.** The UI never computes a price. Each selection change calls `POST …/quote` with the ticked pages'
  bars, debounced by 300 ms, and drops any reply that doesn't match the current selection.
  - **The bars sent** are each ticked page's first and last bar (§5.5), as score-order ranges,
    with ranges that touch merged: pages 2, 3 and 5 send `[[8, 18], [26, 30]]`.
  - **From round 2** the request is `{}`: the round carries on with round 1's bars. While the quote loads, the button reads
  "Convert · …" and is disabled.
- **No plan and no pack.** `quote.blocked` follows the same rule as Sing All (`credits.start_block`). With no active paid
  plan and no Credit Pack credits left it is `free_plan`, and the button becomes **Upgrade to convert**.
- **Not enough credits.** When `quote.blocked` is `not_enough_credits`, the button becomes **Top up** and opens the existing
  top-up flow (as `SingAllCard`'s `onTopUp` does). The line reads "You have {balance} cr · {credits} needed".
- **Convert** sends `POST …/repair {quoteId, credits, title}`. A changed title renames the Song; an unchanged one is
  only what Fermata read, so the repaired score's own title replaces it at the end (backend spec §8.8). The errors are handled as in §6.4.
- **Cancel from round 2** asks first, over the page choice, which stays as it is behind the dialog:
  "Cancel this PDF import? The score so far isn't in your Song. Download it first if you want to keep it."
  with **Download**, **Cancel import** and **Keep it**. Without a score so far, it asks "Cancel this PDF import?"
  with **Cancel import** and **Keep it**.
- **In `working`:** the progress text from §2 step 6. The bar width is `repair.fraction`, and "About {m} min left"
  comes from `repair.etaSeconds`, rounded up to whole minutes, at least 1. A **Stop** link sends `POST …/stop`; it
  asks first: "Stop converting? Nothing will be charged." From round 2: "Stop this round? Nothing will be charged for it,
  and you'll be back where it started."
- **In `done`:** "✓ Converted · {result.charged} cr", where `result.charged` covers all rounds. After more than one
  round: "✓ Converted in {rounds} rounds · {result.charged} cr".
- **In `refused` and `ended`:** one line of copy by code (§6.4). The card shows no price.

**After a finished conversion,** `PdfFeedback` shows the rating form under the chat model's message:
[feedback spec](sig-246-feedback-spec.md) §3.

### 5.3 Score panel: `PdfImportPanel`

- **`Reading`:** three skeleton thumbnails, shown in the panel until the record, the PDF and its page map are in.
- **`PagePicker`:**
  - a grid of page thumbnails: the PDF's pages (§5.5), in their own shape and with their own numbers. Each has a
    checkbox, the page number, "Bars a–b", and the "N bars in doubt" red-ring chip, shown when N is above 0;
  - a PDF page where Fermata found no music, such as a programme's cover, says "No music". It has no bars, so it
    can't be ticked; the agent still gets the whole PDF;
  - **N, a page's bars in doubt,** is counted by the UI: the staff-bars inside the circles on that page, from the
    questions' `barIndexes` and staves, each counted once, plus 1 for an item with no bar (from round 2). A bar sits on one page,
    so the pages' counts add up to the import's. The quote counts the same way over the ticked pages. The card
    shows the quote's;
  - **Select all / Select none**;
  - the review line: "{n} bars in doubt on the ticked pages for AI to fix · click a page to see them";
  - clicking the thumbnail opens the viewer; the checkbox only toggles.
  - a ticked page has a purple outline. An unticked one only loses the tick and the outline: its picture stays as
    clear as the others (Alan, 2026-12-27).
- **The default selection** is every page with music.
- **From round 2:**
  - the thumbnails are the score so far's pages when `scoreSoFar` is set, all ticked: it holds only the chosen bars.
    Otherwise the PDF's pages again, with the pages holding `chosenBars` ticked;
  - the ticks are locked, with the tooltip "This round carries on with the pages you chose";
    Select all / Select none are hidden;
  - the chip reads "N spots left" and the review line "{n} spots left for AI to fix · click a page to see them".
- **`PageViewer`:**
  - the page at the panel's width, at most 760 px. A PDF's page is drawn again at each size, so it stays sharp;
  - **− / + zoom** (Alan, 2026-12-27): 50% to 300% of that width, with the size shown between them (not at 640 px or
    less). It makes the whole page bigger or smaller, like a PDF viewer. The page is not laid out again, unlike the
    studio's zoom, so the bars, the page numbers and the circles stay as they are. The middle of the view stays put,
    and the size stays while moving between pages;
  - one red ellipse per circle (§5.4), each a `<button>` whose `aria-label` is the note's title;
  - the bar holds ‹ ›, "Page n of N", the zoom, the page's tick, ✕, and Convert at 980 px or less;
  - a hint, "Tap a circle to see what I'll check";
  - keyboard: ← → move between pages, Esc closes.
- **`Working`** (Alan, 2026-12-28): each time the agent checks its file and the file has changed, the check's own PDF
  of it (`repair.liveScore`, §6.1) is shown here, all its pages, under "Your score so far · Work in progress ·
  updated 2 min ago". It is for looking only. It is engraved with the PDF's line breaks, but its pages may break
  elsewhere. One that can't be loaded leaves the last one up. Before there is one: the ticked pages, small, with a
  scan line animation (CSS only). The scan line runs over the score so far too (Alan, 2026-12-29). With reduced
  motion, the scan line is replaced by a still progress bar.
- **The agent's notes** are in the chat card while it works (Alan, 2026-12-29): the latest one, with a dropdown button.
  Opened, it shows every earlier note in a box four lines high with a scroll bar: in the order they came, each with its
  time into the repair (m:ss), the newest at the bottom. The box follows the newest note, unless the user has scrolled
  up. They are the agent's own words (`repair.notes`). They never enter the chat history, and go when the repair ends.
- **The chime** (Alan, 2026-12-29): there is no email. When a repair that this tab saw running ends, however it ends,
  the tab plays Sing All's chime once, unless its Song is in sight. In a background tab the title is also marked with
  "●" until the user comes back (`noticeInBackground`).
- **From another Song** (Alan, 2026-12-29: in progress, done or failed is enough; no progress bar, no stage): a button at
  the top of the page says "PDF to score · In progress", then "Done" or "Failed", and opens the import's Song. My songs
  says the same under the Song's title, and "Sing All · …" for a Sing All (`ui/src/jobMarks.ts`).
  - **Failed** covers a crash and a round that ran out of budget, also one that fixed something: the card explains it.
    For a Sing All it is only `failed`; `partial` says Done, and its card lists what is missing.
  - A repair the user stopped or cancelled says nothing.
  - Done and Failed stay until the Song is opened or deleted. The browser remembers the jobs it saw running
    (`localStorage`, per user), so they outlive a reload. Another browser shows them once the Song is opened there.

### 5.4 Circles and their notes

**Placement.** Each `question` names its bars in score order (`barIndexes`, from 1) and its staves (§6.2). The
viewer places it like this:
1. For each bar and staff, take that bar's box on that staff, on its page. On the PDF's pages, the server gives it
   (`GET …/pages`), from Fermata's reading. For the score so far, it comes from OSMD's layout (`GraphicSheet.MeasureList`, one
   graphical measure per staff). Its height is the staff's
   (`ParentStaffLine.StaffHeight`, from the top line): the measure's own box grows with its content.
2. Merge the boxes of one question on the same system into one ellipse. Two systems get two ellipses.
3. Pad each ellipse by 8 px on each side and 6 px above and below, and tilt it by ±0.6° (alternating, as in the
   prototype) so it looks hand-drawn.

**The note.** It uses the Kalam font, in `--pi-red-ink` for its title. The handwriting font is used only here (round 2).
The title starts with the bar, then the staff when one staff is named:
- "Bar {bar}" when the question covers one bar, "Bars {first}–{last}" when it covers more;
- then ", {partName}" when the question names one staff of a one-staff part;
- or ", {partName}, upper staff" / ", lower staff" when the part has two staves.

That is the whole title. The note is Fermata's own explanation (`why`), word for word, so that we can't misread it
(Alan, 2026-12-25; it replaces our own wording per `kind`, which was too broad: `other` is also Fermata's kind for
anything that fits no other). It can sound technical, and it is English only. Fermata's `ask` isn't shown: it asks the
user a question the card has no way to answer. If `why` is missing, the note says "The first reading wasn't sure about
this spot. The AI will check it against the page."

**From round 2,** the circles are the agent's items left (`kind: "agent"`):
- The title is made the same way, from `bars` and `staves`, then ": still to fix" (`need: "fix"`) or ": not checked
  yet" (`need: "check"`). An item with no bar sits in the title area of the first page with music, and its title starts "The whole score".
- The note shows `what`, then `why`, as the agent wrote them. The prompt asks for plain words a singer understands
  (backend C4). This is the only place the UI shows the agent's own text; it isn't translated in v1.

What our own check finds in Fermata's draft is never shown (Alan, 2026-12-29; backend D15).

The B.2 sticky-note style stays in the prototype only. The product ships the circles (B.1).

### 5.5 Drawing the pages

- **PDF.js** (`pdfjs-dist`, Apache-2.0) draws the PDF's pages (`GET …/source.pdf`) and the agent's checked versions
  (`GET …/live-score/{version}.pdf`). It is loaded with a dynamic `import()`, only when a PDF is imported.
  - **The legacy build,** which also runs on older tablets and phones.
  - **A page is drawn when it comes near the view,** at its size on the screen, and again when that size changes.
  - **Fonts a PDF names but doesn't hold:** PDF.js loads its own from `/pdfjs/…` (`vite.config.ts` puts them there).
- **Where the bars are** on the PDF's pages comes from the server (`GET …/pages`): Fermata's boxes, one per bar and
  staff, for the bars of its draft. The bars of a long rest share the sign's box, each its own part of the width.
- **OSMD** (`opensheetmusicdisplay`, already used by the app's score view) draws the score so far, from round 2 on. It
  is loaded with a dynamic `import()`, as the player does.
  - **What it draws:** `GET …/score-so-far.musicxml`, when `scoreSoFar` is set (§6.1).
  - **The whole file, as the app lays out a score's pages** (`player/score.tsx`), with the same OSMD options. The
    pages are OSMD's: their number, the bars per line and the lines per page needn't match the PDF (Alan,
    2026-12-20). OSMD ignores the file's `new-system` and `new-page`.
    - **bars per line:** the zoom is 60% (Alan, 2026-12-27: the bars were too big and a page held too few). That is
      the size of printed music, a staff 6 mm tall on A4. Over the 23 test scores, a score takes as many pages as
      its PDF has pages of music (median 1.0×, at most 2.2×); the share page's fitted zoom, used before, took 2.3×.
      A score whose lines couldn't hold 3 bars at 60% uses the share page's `fitPageZoom`, down to 45%;
    - **lines per page:** A4 portrait pages (`applyPageLayoutZoom`), so OSMD starts a page where an A4 page is
      full. Adam's draft (6 PDF pages of music) makes 6 pages.
  - **Drawn once per file.** OSMD draws the file at a fixed width of 800 px. Each page's SVG (with OSMD's own
    `viewBox`, which carries the zoom), its first and last bar, and its bars' boxes (§5.4) are kept. The thumbnail
    is the page's SVG scaled down; the viewer shows it at the panel's width. Nothing is drawn again until the file
    changes (the next round).
  - **Bars folded into one rest sign all count** (Alan, 2026-12-26). OSMD draws bars that rest in every part as one
    sign with their number over it, and keeps a box for the first of them only. The page holds all of them, and each
    gets its share of the sign's box, so a circle on the third of 3 bars sits on the sign's last third.
  - **OSMD draws some notation less well than the PDF** (cross-staff arpeggios, uncommon tuplets, trill lines).
    Finished Songs are already shown by OSMD, so the user sees the same drawing they'll get.
- **The client doesn't read music itself.** Each page's bars come from the server or from OSMD; the circles come from
  the server.

### 5.6 Reload, other tabs and other devices

**On opening a Song,** the workspace response (§6.5) gives `song.activePdfImportId`. When set, the UI fetches the
import:
- `choosing` → `pages`; the selection starts again at the default;
- `repairing` → `working`, with polling;
- terminal → no panel.

**The chat history** shows the user bubble "Added {file.name}" and the card, once, at the first entry with that
`pdfImportId`. A finished card shows its end line from the import's status.

**Another tab or device:** both poll the same record; there is no push.
- Convert in one tab makes the other tab's next quote request return `import_not_choosing`. That tab then re-fetches
  and shows `working`.
- An expired import (24 h in round 1, 7 days after a later round ended) shows the `expired` line, and the studio is
  back to before.
- Several reads of one import can overlap, and answer in any order. An ended import never opens again, so once the UI
  has seen the end, it drops an answer that still says `choosing` or `repairing`.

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
| `POST /sessions/{sessionId}/pdf-imports` | multipart: `file` (the PDF), `replace` (`"true"` when the user confirmed replacing the score) | `201 PdfImport` with `status` `choosing` or `refused` | A few seconds (Fermata, then the check against the PDF). A refused PDF is still a record (`201`), so it shows in the history. |
| `GET /pdf-imports/{importId}` | – | `PdfImport` | Polled while `repairing` (§6.6) |
| `POST /pdf-imports/{importId}/quote` | Round 1: `{barRanges: [number, number][]}`, the ticked pages' bars in score order from 1, ascending, not overlapping (§5.2). From round 2: `{}`. | `PdfImportQuote` | Cheap; no model call. Valid for 30 min. No PDF page number (D-U9). |
| `POST /pdf-imports/{importId}/repair` | `{quoteId: string, credits: number, title: string}` | `PdfImport` with `status = repairing` | `credits` must equal the quote's. The server re-checks everything. |
| `GET /pdf-imports/{importId}/source.pdf` | – | PDF | The user's file, for PDF.js to draw (§5.5). `410 import_expired` once the files are gone. |
| `GET /pdf-imports/{importId}/pages` | – | `PdfImportPages` | Where each bar of the draft is printed in the PDF (§5.4, §5.5). `410` as above. |
| `GET /pdf-imports/{importId}/live-score/{version}.pdf` | – | PDF | A version the agent has checked (`repair.liveScore`, §5.3). Only while `repairing`; otherwise `409 nothing_to_download`. |
| `GET /pdf-imports/{importId}/score-so-far.musicxml` | – | MusicXML, `Content-Disposition: attachment` | For OSMD to draw (§5.5) and for Download. Only while `scoreSoFar` is set, which means a round was charged (`409 nothing_to_download` otherwise; the UI offers Download only then). |
| `POST /pdf-imports/{importId}/stop` | – | `PdfImport` | Sent while `repairing`. Once the import is terminal, it returns the record unchanged. |
| `DELETE /pdf-imports/{importId}` | – | `PdfImport` with `status = cancelled` | Only while `choosing` |

### 6.2 Types (TypeScript, in `ui/src/api.ts`)

```ts
export type PdfImportAvailability = {
  enabled: boolean;              // PDF_IMPORT_ENABLED and the allowlist, for this user
  maxBytes: number;              // 20 MB
  maxPages: number;              // PDF pages read (40)
};

export type PdfImportStatus =
  | "choosing" | "repairing" | "done"
  | "refused" | "failed" | "stopped" | "cancelled" | "expired";

export type PdfImport = {
  id: string;
  sessionId: string;
  status: PdfImportStatus;
  createdAt: string;             // ISO 8601
  updatedAt: string;
  expiresAt: string | null;      // while choosing: createdAt + 24 h in round 1; 7 days after the last round ended later
  round: number;                 // 1, 2, …: the round being chosen, run, or last run (§2.1)
  file: { name: string; bytes: number; pageCount: number };
  chosenBars: [number, number][] | null;      // round 1's bars, in the draft's score order; set at its Convert
  questions: PdfQuestion[];      // [] when refused; round 1: Fermata's and the check's; from round 2, the agent's
                                 // items left and the check's
  draft: PdfDraftInfo | null;    // null when refused
  repair: PdfRepair | null;      // set from Convert on
  lastRound: PdfRoundSummary | null;           // from round 2: how the round before ended
  scoreSoFar: { round: number } | null;        // set once a round has fixed something (§5.3, §5.5)
  result: PdfResult | null;      // set when done
  error: { code: PdfImportErrorCode } | null;   // set when refused, or back in choosing after a crash
  followUp: WorkspaceMessage | null;            // the chat model's message at the end (§6.5)
};

export type PdfQuestionKind = "part" | "rest-or-longer" | "ink" | "other" | "agent" | (string & {});

export type PdfQuestion = {
  id: string;
  kind: PdfQuestionKind;
  bar: string | null;            // the first bar, as printed; null for an agent item about the whole score
  bars: string[];                // as printed, for the note's title
  barIndexes: number[];          // score order from 1, for placing the circle (§5.4)
  staves: { partId: string; partName: string; staff: number; staffCount: number }[];
  need?: "fix" | "check";        // kind "agent": known to be wrong, or not checked yet
  what?: string;                 // kind "agent" only: what's left, in the agent's words
  why?: string;                  // kind "agent": why it wasn't done; the PDF reader's kinds: its own explanation, word for word
};

export type PdfDraftInfo = {
  title: string | null;
  composer: string | null;
  lyricist: string | null;
  parts: { partId: string; name: string; staves: number }[];
};

export type PdfRepair = {
  attempt: number;               // the round
  barRanges: [number, number][]; // the chosen bars, in the draft's score order
  title: string;
  credits: number;               // reserved
  stage: "starting" | "working" | "checking" | "saving";
  fraction: number;              // 0..0.95 while running; the UI shows it as is
  etaSeconds: number | null;
  startedAt: string;
  stopRequested: boolean;
  notes: { at: string; text: string }[];             // the agent's own lines on what it is doing, in order
  liveScore: { version: number; at: string } | null; // the last version it checked, as a PDF
};

export type PdfImportPages = {
  pages: {
    page: number;                // the PDF's, from 1
    width: number;               // sizes and boxes in PDF points, from the top left
    height: number;
    bars: {                      // [] on a page without music
      bar: number;               // the draft's score order from 1
      label: string;             // as printed
      line: number;              // its line of music, counted through the PDF
      staves: { staff: number; x: number; y: number; w: number; h: number }[]; // staff: through the score, from 1
    }[];
  }[];
};

export type PdfResult = {
  scoreId: string;
  bars: number;
  parts: string[];
  rounds: number;
  charged: number;               // credits charged over all rounds
};

export type PdfRoundSummary = {
  round: number;                 // the round that ended
  fixed: boolean;                // the agent listed changes and its file opens
  charged: number;               // this round's credits; 0 when nothing was fixed
  chargedSoFar: number;          // all rounds so far
  itemsLeft: number;             // what the agent says is left; the same circles when nothing was fixed
};

export type PdfImportQuote = {
  quoteId: string;
  barRanges: [number, number][]; // round 1: as sent; from round 2: round 1's
  bars: number;                  // the chosen bars, each counted once on every staff that is printed
  circledBars: number;           // from round 2: fixBars + checkSpots
  fixBars?: number;              // from round 2: staff-bars the agent says are still to fix, plus 1
                                 // for each fix with no bar
  checkSpots?: number;           // from round 2: 1 for each spot not checked yet
  credits: number;               // rule.baseCredits + ceil(bars / rule.barsPerCredit)
                                 // + ceil(circledBars / rule.circledBarsPerCredit)
  rule: {
    baseCredits: number;
    barsPerCredit?: number;      // round 1 only: later rounds don't charge for length
    circledBarsPerCredit: number;
    rateVersion: string;
  };
  balance: number;               // the user's spendable credits now
  etaSeconds: number;
  expiresAt: string;
};
```

- **What the client doesn't get:** Fermata's `ask`/`choices`, the check's `detail` text, the agent's budget and
  spend, the validation results, the saved agent, and the unread staff-bar counts (telemetry only; the price uses `circledBars`).
- **One source for these types.** The backend's Pydantic models are the source. A contract test compares their
  exported JSON schema with these types (backend §15).

### 6.3 Server rules the UI relies on

| Rule | So the UI can… |
|---|---|
| `POST …/pdf-imports` ends in `choosing` or `refused`, never in between | treat the `POST` reply as final for `reading` |
| From round 2, a quote names no bars (else `bars_invalid`): the round carries on with round 1's | send `{}` |
| A quote is for exactly the bars sent. Its `credits` never change, and the repair charges at most that. | show the quote's credits as the price, with no client maths |
| `repair` refuses a stale or changed quote (`quote_expired`, `quote_changed`) | re-quote and show the new price; never charge silently |
| Each round is charged when it fixes something, though the score is committed only when a round finishes (backend D4). Stopping charges nothing for that round. | say "If you stop it, unused credits come back" |
| A terminal record never changes again. `followUp` is set in the same write that makes the status `done` or `failed`, or that starts the next round (`null` if the chat model failed) | stop polling at the first reply that isn't `repairing` |
| One `choosing` or `repairing` import per Song, and one `repairing` per user | show one card per Song |
| A choosing import expires 24 h after it is created in round 1, and 7 days after the last round ended later | show `expiresAt` nowhere; just handle `expired` |

### 6.4 Codes and their copy

| Code | HTTP | When | UI copy (English source) |
|---|---|---|---|
| `pdf_import_disabled` | 403 | the flag is off for this user | (the PDF option isn't offered) |
| `not_pdf` | 400 | not a PDF by its bytes | "That file isn't a PDF. Add a PDF, or a .musicxml, .xml or .mxl file." |
| `pdf_too_large` | 413 | over `maxBytes` | "This PDF is over {maxBytes/1 MB} MB. Try the pages you need as a smaller PDF." |
| `song_busy` | 409 | anything runs in the Song, or it has another import and `replace` wasn't set | the existing "busy" copy for uploads |
| `credits_locked` | 402 | the existing upload rule | the existing paywall |
| `reader_unavailable` | 503 | the PDF reader service can't be reached (no record is made) | "I couldn't open PDFs just now. Try again in a minute." |
| refused `pdf_scanned` | 201 | no printed staff lines (not a score, a scan or a photo) | "I couldn't find sheet music in this PDF. I can't read scans or photos. Try another PDF, or upload a MusicXML file instead." |
| refused `pdf_unreadable` | 201 | Fermata can't read it | "I couldn't read the music in this PDF. If you have the MusicXML, add that instead." |
| refused `pdf_encrypted` | 201 | password-protected | "This PDF is password-protected. Remove the password and add it again." |
| refused `pdf_too_many_pages` | 201 | over `maxPages` | "This PDF has more than {maxPages} pages. Try a PDF of just the piece you want." |
| `bars_invalid` | 400 | no bars, bars out of range or overlapping, or bars sent from round 2 | none: the UI blocks these first (Convert is disabled with no page ticked) |
| `import_not_choosing` | 409 | quote, repair or cancel after the import moved on | none: re-fetch the import and show its state |
| `quote_expired`, `quote_changed` | 409 | a stale quote | none: re-quote; the button shows the new price |
| `title_invalid` | 400 | empty, or over 120 characters | "Give the score a title." |
| `insufficient_credits` | 402 | the balance fell since the quote | the button becomes Top up (§5.2) |
| `free_plan` | 402 | no paid plan and no pack credits left since the quote | the button becomes Upgrade to convert (§5.2) |
| `repair_active` | 409 | this user already has a repair running | "You already have a PDF being converted. You can convert this one when it's done." |
| `import_not_found` | 404 | wrong user or id | the studio drops the card |
| `import_expired` | 410 | the source is gone | the `expired` line |
| `choosing`, round ≥ 2 | – | the budget ran out | the card's reason section (§5.2), after the chat model's message |
| `choosing`, `error` `job_failed` or `job_start_failed` | – | the repair crashed or didn't start, in any round; nothing charged for it | in the reason section: "Something went wrong while converting your PDF. Nothing was charged for this round." The chat model's message above explains it and suggests what to do (D-U5) |
| status `failed` | – | not used by a crash any more (D-U5); kept for old records | "Something went wrong while converting your PDF. Nothing was charged." |
| status `stopped` | – | the user stopped round 1 | "Stopped. Nothing was charged." |
| status `cancelled` | – | the user cancelled while choosing | "Cancelled." |
| status `expired` | – | 24 h with no Convert | "This PDF import has expired. Add the PDF again to continue." |

These lines are UI copy for fixed outcomes. Anything that needs judgement or a question to the user comes from the
chat model, through `followUp`.

### 6.5 Changes to existing responses

- **`GET /songs/{songId}/workspace`:**
  - `song.activePdfImportId?: string`, set while an import is choosing or repairing.
  - `WorkspaceMessage.pdfImportId?: string`. The backend writes entries for create, each Convert, each round's end and
    the end, each carrying the import's id (and `pdfImportRound`). Their text is context for the chat model, the same as Sing All's entries. The chat
    shows the user bubble once, at the first entry, and the card at each round's first entry, in place of their
    text.
- **The follow-up message.** It is a normal assistant `WorkspaceMessage`, with no `pdfImportId`. It is also returned
  as `PdfImport.followUp`. The UI doesn't read that field: it reloads the Song when the round ends (§5.1), and finds the
  message in the history, once.
- **`GET /sessions/{id}/score`** and the score summary don't change. A finished import is read with them, as after
  an upload.

### 6.6 Polling

- **Only while `repairing`.** Use the studio's existing back-off, `progressPollDelayMs` (1.2 s, 2.4 s, 4.8 s, then
  every 5 s, with its failure retry). It moves into a shared helper, because this is its second user.
- **Stop** at the first reply that isn't `repairing`. The next Convert starts polling again.
- **On `done`, or any other end:** reload the Song (§5.1). The score and the follow-up message come with it.
- **On `choosing` after `repairing`** (the next round, or a crash in round 1): reload the Song, show the card again, and load the
  pages again, since the score so far may have changed.
- **While `choosing`:** no polling. The UI refetches on window focus, so a Convert in another tab shows up.

## 7. Analytics (the UI's existing `analytics.ts`)

| Event | Fields |
|---|---|
| `pdf_import_dropped` | `bytes`, `pages` |
| `pdf_import_pages_shown` | `pages`, `music_pages`, `questions`, `circled_bars` |
| `pdf_import_viewer_opened` | `page` |
| `pdf_import_note_opened` | `kind` |
| `pdf_import_convert_clicked` | `round`, `pages`, `circled_bars`, `credits`, `title_edited` |
| `pdf_import_topup_opened` | `needed` |
| `pdf_import_cancelled` | `round`, `downloaded` |
| `pdf_import_stopped` | `fraction` |
| `pdf_import_done_seen` | `charged` |
| `pdf_import_round_seen` | `round`, `fixed`, `charged`, `items_left` |
| `pdf_import_downloaded` | `round` |
| `pdf_import_error_shown` | `step` (`upload`, `quote`, `action`, `convert`), `code` |

No file names and no titles are logged.

## 8. Tests

**Playwright e2e** (`ui/e2e`), against a mocked API:
- the drop gives skeletons, then the picker with the default ticks;
- unticking a page re-quotes, and the price changes;
- the drawing: the PDF's own pages, each with its bars; a page without music can't be ticked; the circled bars per page add up to the import's;
- the quote request: the ticked pages' bars as merged ranges; `{}` from round 2;
- the viewer opens, the circles sit on their bars and staves, one ellipse per system, the note opens with
  Fermata's `why`;
- zooming the viewer from 50% to 300%: the page's width changes and it is drawn sharp; its bars and circles don't move;
- while it works: the agent's latest note in the card, the earlier ones in its dropdown, and each new checked version in the panel;
- Convert at 980 px and at 640 px;
- Top up;
- Cancel;
- working → done → the score shown and the follow-up added once;
- working → round 2, partly fixed and nothing fixed: the reason section, the score so far's pages or the draft's, the
  agent's circles and notes ("still to fix" and "not checked yet"), an item with no bar in page 1's title area, the
  locked ticks, the Bars to fix and Spots to check rows and the round-2 rule line, Download, Convert →
  working; Cancel in round 2 with the download reminder; Stop in round 2 → back to round 2's start;
- every refusal code;
- `quote_changed` re-quotes;
- a crash in round 1: the card comes back with the crash line under the follow-up, and Convert works again;
- Replace: no player or part picker while the import is open, and the replaced score is back after Cancel;
- a reload during `working` resumes the card and the panel;
- `expired`.

**Against dev with the fake repair** (backend phase B1): one full pass with a real PDF from the corpus.

**Visual check** at 1280, 980, 768 and 375 px, against the prototype.

## 9. UI tasks

| Phase | Tasks | Needs |
|---|---|---|
| U1 | `PdfImportCard`, `PdfImportPanel`, `PagePicker`, `PageViewer`, the note wording, drawing the pages; reloading the Song in place and the shared polling helper; the §6.2 types and the API client; e2e tests on a mocked API | this spec |
| U2 | Wire to dev: the availability check, create, quote, repair with the fake repair, stop, cancel, the workspace restore | backend B1 |
| U3 | Real repair on dev: progress, the `followUp`, the chime; rounds: the reason section, the score so far's pages, the agent's notes, Download and the Cancel reminder | backend B2 |
| U4 | Launch behind the flag; the copy into the message catalog | backend B3 |

The prototype code under `ui/src/prototype/pdfImport/` is a reference, not production code. Rebuild the components
inside the studio, and don't ship `/prototype/pdf-import.html`.

## 10. Decisions for Alan

| # | Question | Recommendation |
|---|---|---|
| D-U1 | The chat lines "Opening your PDF…" and "I've opened your PDF…": who writes them? | **Decided (Alan, 2026-12-23):** fixed UI copy, shown as the card's lead line: a drop has no chat message, so no model call. When a round ends, the chat model's message introduces the card instead. Corrections typed in the chat ("the lyrics in bar 12 are wrong") come after launch. |
| D-U2 | The price as pages change | **Decided (Alan, 2026-12-23):** ask the server after each change (debounced). Pricing logic lives in one place. |
| D-U3 | The Song's score while an import is open | **Decided (Alan, 2026-12-23):** there is no existing score. "New song or replace?" is asked first: a new Song has none, and after Replace the studio acts as if the Song had none (§5.1). The replaced score comes back only if the import ends without a new one, as after a failed Replace today. |
| D-U4 | Non-adjacent pages (e.g. 2, 3, 5) | **Decided (Alan, 2026-12-23):** allowed (backend D9). The table shows "2–3, 5", and the quote gets two bar ranges. |
| D-U5 | The repair crashes in round 1: offer a retry with the stored PDF? | **Decided (Alan, 2026-12-23):** yes, and not as a bare "Try again": the error goes to the chat model, which explains it and suggests what to do, as for other errors. The card comes back in round 1 with nothing charged, and its Convert is the retry. |
| D-U6 | Show the P2 warnings (lines and curves) anywhere? | **Decided (Alan, 2026-12-23):** no. The chat model may mention them in its follow-up; there is no list in the UI. |
| D-U7 | What round 1's page picker shows | **Changed (Alan, 2026-12-28): the PDF's own pages.** OSMD's pages were confusing: some scores gave many more pages than the PDF, some just one. **First decision (Alan, 2026-12-20), no longer in force: Fermata's draft, drawn by OSMD** in the app's page layout; the pages are OSMD's, and the user ticks those (Alan: "If there are 3 pages, then treat it as 3 separate pages. There is no requirement to keep the same page no. as the original"); the score so far from round 2, drawn the same way (§5.5). It shows the user the PDF was read, even where it still has mistakes. The prototype draws Adam's Fermata draft this way. |
| D-U9 | What the quote and the repair take | **Decided (Alan, 2026-12-20): the ticked bars only.** No PDF page number in the API, the job or the price. The PDF stays the source: the agent gets all of it and transcribes the chosen bars, and the check compares the result with the PDF's bars lined up with them (backend §8.4, §9). The quote takes the ticked pages' bars (§5.2) and counts the circled bars inside them (backend §11). Still so now that the PDF's own pages are shown (D-U7). |
| D-U10 | Which spots are circled in round 1 | **Decided (Alan, 2026-12-29): only the ones Fermata itself reports.** What our check finds in the draft (words, signs, stems, missing bars) is no longer circled, counted or explained in a note: it has false alarms. The agent still runs the same check itself (backend D15). |
| D-U8 | Cancel from round 2 | **Decided (Alan, 2026-12-20):** a dialog over the page choice reminds the user to download the score so far, with Download, Cancel import and Keep it (§5.2). |
