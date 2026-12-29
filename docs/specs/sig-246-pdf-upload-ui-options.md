# SIG-246: uploading a PDF score — 3 UI flow options (draft, 2026-12-18)

This document describes the options only. There's no mockup or prototype yet.

**Rule no. 1: simple to use.** A casual singer who has never used MIDI, MusicXML or a score editor should succeed on the first try.

**The flow must have:** upload → preview and choose the pages → see the quote for the AI fix → proceed.

**It must also:**
- fit today's SightSinger screen;
- carry over to a future mobile app and phone-sized screens.

---

## 1. Where SightSinger is today

| Part of the screen | What it does now |
|---|---|
| Studio Chat (left) | Drop a file here. Empty state: "Drop a MusicXML file here to begin" plus demo songs. Progress, quotes and results appear as chat messages. |
| Composer "+" menu | "Upload MusicXML… (.musicxml, .xml or .mxl)" and the demo songs |
| Score panel (right) | Shows the score with its player |
| New song or Replace dialog | Asked when a score is added to a Song that already has one |
| Credits header, paywall | All costs are in credits ("cr"). A blocked action opens the paywall. |
| Stop | One app-wide Stop for running work, with a refund note |
| Narrow screens | Below 980 px the two panels stack. There's no phone-specific layout yet. |

**What the PDF import adds** (from the SIG-246 benchmark):
- a quick draft made by code in seconds (Fermata/copyist);
- then the AI fix, which takes about 10 minutes and costs roughly $2 a score. Its cost grows with the number of pages and the number of bars the draft couldn't read.

So the quote can be worked out from the draft, before the user pays anything.

## 2. What other apps do

| App | Upload | Choosing pages | Cost shown before starting | Waiting | Checking the result |
|---|---|---|---|---|---|
| **Flat** (web and app) | Library → New → "Import PDF or photos". Camera on mobile, with automatic crop and flatten. | Put the pages in order | Yes: 1 credit per page, shown before the scan | Not described | Opens as an editable score; "press play" straight away. It asks only how each transposing part is printed. |
| **Soundslice** (web) | Create slice → "Start with a scanned image" → drag and drop | Every page shown as a preview, with "Select all" and "Select none" | No; a monthly page quota | About 1 min a page. A status list on the home page, plus an email when it's ready. | Yes/no questions on unsure notes ("does this notehead have a sharp?"), then the result with the original page below it, in sync |
| **PlayScore 2** (phone) | Camera first; PDF import on a paid tier | Choose the first and last page. Pages can be reordered, recaptured, cropped. | No; a subscription | None: playback starts almost at once | Listen and compare. Fixing notes means exporting to another editor. |
| **ScanScore** (desktop) | Import a file | A dialog to pick pages | Not described | Not described | Its own editor |
| **MuseScore** | File → Import PDF (an online Audiveris service) | None | Free | Often fails | You fix it yourself in the editor |
| **forScore** (iPad) | Camera, Photos, Files | A thumbnail grid: drag to reorder, × to remove | – | – | Only makes a PDF; no recognition |

**Lessons for SightSinger:**
1. **One entry point** that accepts the file as it is, with no format choice for the user.
2. **Thumbnails with "select all" are the standard way to choose pages.** A first-and-last-page range is simpler on a phone.
3. **Show the cost before starting** (Flat), in the app's own unit.
4. **A long wait needs a way to leave and come back,** plus a notification (Soundslice's email).
5. **People trust the result when they can hear it and see it next to the original** (Soundslice's side-by-side view, PlayScore's instant playback).
6. **Nobody makes a casual user edit notes.** SightSinger shouldn't either: the AI fixes the score, and the user only chooses and confirms.

## 3. The three options

### Option A — "In the chat": the import happens in Studio Chat

1. **Upload.** The user drops a PDF on the chat, or picks it from "+" → "Add a score (PDF or MusicXML)".
2. **Preview and pages.** A card appears in the chat:
   - a strip of page thumbnails, with the music pages ticked and the cover and text-only pages unticked;
   - the chat model says in a sentence what it found. For example: "6 pages, 4 with music: a choir piece for SATB and piano."
3. **Quote.** The same card shows the price ("Fix with AI · 42 cr · about 10 min"). The chat model explains it, and the user can ask questions in their own words ("why so much?", "only the soprano part?").
4. **Proceed.** The user presses the card's button or replies "yes". Progress shows as a chat message with Stop. When it's done, the score loads in the score panel, as an upload does today.

| For | Against |
|---|---|
| Fits today's screen best. It reuses the chat's quote, progress and Stop, and the rule that the chat model asks the user. | Picking pages inside a chat bubble is cramped, especially on a phone. |
| A phone app that is chat-first works the same way. | A user who doesn't think of "chatting" with the app may not find it. |
| Questions about the cost are answered in the user's own words. | Hard to change pages after the card has scrolled up. |

### Option B — "Import sheet": one step-by-step sheet, then back to the studio

1. **Upload.** "+" → "Add a score", or drop the file anywhere. A sheet opens: a centred panel on desktop, full screen on a phone.
2. **Pages.** A grid of page thumbnails (2 across on a phone, 4–5 on desktop):
   - music pages are ticked, others greyed and unticked;
   - "Select all" and "Select none";
   - tap a page to see it large.
   - If the PDF holds several pieces (a songbook), it asks "Which piece?" first, with one choice per title found.
3. **Check and quote.** One summary screen:
   - the title, the parts found (e.g. "Soprano, Alto, Tenor, Bass, Piano") and the number of pages;
   - the price and time: "AI fix · 42 cr · about 10 min".
   - A sticky bottom bar holds the price and the "Start" button, the same on desktop and phone.
4. **Proceed.** The sheet closes. The Song appears in the Songs list with "Converting…", and progress shows in the chat with Stop. The user can leave; an email (or, later, a push notification) says when it's ready.

| For | Against |
|---|---|
| The most predictable for a first-time user. It works like Flat and Soundslice, and each screen asks one thing. | A new piece of UI that the chat doesn't own. The quote is code-made text, unlike the rest of the app. |
| Moves to a phone unchanged: a full-screen sheet, thumb-sized ticks, a bottom bar. | Up to three screens before anything happens. |
| Page choice and price sit side by side, so unticking a page visibly lowers the price. | The draft isn't shown, so the user pays before hearing anything. |

### Option C — "Draft first": hear a quick draft at once, then pay to have it fixed

1. **Upload.** Same entry as B.
2. **Instant draft.** In seconds the quick draft (made by code, free) opens in the score panel:
   - the original PDF page is beside it on desktop, or a "Score / Original" toggle on a phone;
   - a strip of pages on top lets the user drop pages they don't want;
   - bars the draft couldn't read are lightly shaded.
3. **Quote.** A banner on the score: "Quick draft. Some bars may be wrong (shaded). Fix everything with AI · 42 cr · about 10 min."
4. **Proceed.** "Fix with AI" starts the job, with progress in the chat. When it ends, the fixed score replaces the draft in place, and the changed bars flash once.

| For | Against |
|---|---|
| The user hears their own song within seconds, which shows the feature is real before they pay (PlayScore's strength). | A wrong-sounding draft may put casual users off, or make them think the app is bad. |
| The side-by-side view builds trust, as in Soundslice. | Two states of one score (draft, then fixed), and a question for each action: does Sing work on the draft? |
| The shaded bars explain the price: more unread bars cost more. | The most to build: a PDF viewer, draft rendering, shading, and the replace-in-place. |
| | Side by side doesn't fit a phone, so it needs the toggle. |

## 4. Comparison

| | A: In the chat | B: Import sheet | C: Draft first |
|---|---|---|---|
| Right on the first try, for a casual user | Medium | **High** | Medium (the draft may confuse) |
| Fit with today's screen | **Best** | Good: a sheet over the studio | Good, but changes the score panel |
| Phone | Medium: a cramped card | **Best** | Medium: needs the toggle |
| Trust before paying | Low | Low | **High** |
| Build effort | Low | Medium | High |

**My suggestion: B first, with one piece of C later.**
- B is the safest first version for casual users, and it moves straight to a phone.
- Once the import works, C's "hear the draft" can go inside B's check screen as a small "Listen to a quick preview" button, without making the draft the main path.
- A's strength, asking about the cost in your own words, still works in B: the chat stays open behind the sheet.

## 5. Decisions any option needs

1. **One entry point:**
   - "+" → "Add a score", which accepts PDF and MusicXML in one picker. The word "MusicXML" moves to the small print.
   - The empty state reads "Drop a score (PDF or MusicXML) here".
   - On a phone: "Share → SightSinger" from Files, Mail or the browser. The camera comes later.
2. **Which PDFs:**
   - The benchmark used PDFs made by notation software.
   - A scanned page or a phone photo has no vectors, and the pipeline hasn't been tested on one.
   - Open question: refuse it, with a plain reason ("This PDF is a photo of paper. We can read PDFs made by music software."), or accept it at a higher price?
3. **More than one piece in a PDF.** One Song per piece, so the user picks one (B) or is asked (A).
4. **New song or replace.** The existing dialog appears after the quote is accepted, not before upload. This keeps the first steps simple.
5. **The wait:**
   - Progress in the chat, with Stop and a refund for stopped work.
   - The Song shows "Converting…" in the Songs list.
   - An email now, a push notification in the app later.
   - The user can close the tab.
6. **The result:**
   - The score loads with the original PDF available behind an "Original" button.
   - Any bars the AI is unsure of (its `remaining` list) are marked, and the chat model explains them.
   - No note editing is asked of the user.
7. **Cost:**
   - Shown in credits, like everything else.
   - Unticking pages updates the price at once.
   - Not enough credits → the existing paywall, opened from the Start button.
8. **Mobile from the start:**
   - every step fits 360 px wide;
   - tap targets of 44 px or more;
   - the main action in a bottom bar;
   - no hover-only tooltips;
   - no drag and drop needed.

## Sources

- [Flat: scan and import sheet music from a PDF or photo](https://help.flat.io/en/music-notation-software/omr/)
- [Soundslice: starting the import](https://www.soundslice.com/help/en/creating/pdf-import/343/starting-the-import/), [reviewing](https://www.soundslice.com/help/en/creating/pdf-import/344/reviewing/), [the results page](https://www.soundslice.com/help/en/creating/pdf-import/345/the-results-page/)
- [PlayScore 2 review, Sound on Sound](https://www.soundonsound.com/reviews/playscore-2) and its [App Store listing](https://apps.apple.com/gb/app/playscore-2/id1449591118)
- [ScanScore: multipage import](https://scanscore.zendesk.com/hc/en-us/articles/12283474823442-Multipage-Import-How-can-I-import-a-score-with-several-pages)
- [MuseScore forum: PDF import](https://musescore.org/en/node/301061)
- [forScore: Scan](https://forscore.co/documentation/scan)

## 6. Live prototype of option B (2026-12-18)

On branch `prototype/sig-246-pdf-import-b`. It uses fake data and no backend.

- **Run it:** `npm --prefix ui run dev -- --port 5181`, then open http://localhost:5181/prototype/pdf-import.html.
  - `?v=b1` shows the red circles; `?v=b2` shows the sticky notes.
  - The bar at the top switches between them, and Restart starts again.
- **Fake data:** "Minuit, chrétiens" (CPDL), 6 pages, plus a made-up concert-programme cover with no music.
  - The 22 marks are Fermata's real questions for that PDF, from `questions.json`, at their real positions.
  - The plain-language text, the prices and the timings are made up.
- **Flow:**
  1. "Choose a file" or "+" → "Add a score…" (any file loads the sample), or the sample link.
  2. Reading (thumbnails fill in).
  3. Choose the pages, all on one screen: the song title and composer, the original PDF pages with music pages pre-ticked and a mark count on each, and a bottom bar with pages, bars, the balance and **Fix It · N cr**.
  4. Tap a page to see it large, with the marks. Hover on desktop, or tap on a phone, to read a mark's explanation.
  5. Start with **Fix It · N cr**: progress in the chat, with the PDF shown while the AI works.
  6. Done: each chosen page of the PDF beside the same bars of the new score (OSMD, from the agent's b5 file), with the PDF's line breaks. "Score only" shows the whole score.
- **Files:**
  - `ui/prototype/pdf-import.html`;
  - `ui/src/prototype/pdfImport/`;
  - `ui/public/prototype-data/pdf-import/`.
- **Seen while testing:**
  - On a dense page on a phone, B.2's sticky notes (9 on the last page) cover some of the music.
  - B.1's circles sit around the music and cover nothing, but a line-wide circle (a "which voice?" mark) is large.

### Feedback round 1 (2026-12-18)

Alan prefers B.1 (circles): it should feel like a person has reviewed the score and left notes on what to fix.

- The marks (page chips, the summary line, the explanation cards) use Kalam, a plain handwriting font, with the titles in red ink.
- The "Check and start" step is gone. Title and composer are now on the pages screen, and "Parts found" was dropped.
- "Continue" became **Fix It · N cr**, with "You have 120 cr / N left after" next to it.

### Feedback round 2 (2026-12-18)

- Only the reviewer's notes (the cards that open from a circle) are handwritten. The pages screen is back in the normal font, because the app wrote that text, not the reviewer.
- The page zoom screen has the same **Fix It · N cr** bar, so you don't need to go back to start.
- After the fix, the score panel shows **Side by side** by default. It has one row per page: your PDF page, then the same bars as SightSinger read them. The fake result has the PDF's line breaks, and the score is drawn at about the PDF's scale, so each line holds the same bars. When the panel is narrower than 560px (on a phone), the two sit one above the other.
- **Seen while testing:** at 1440px with the chat open, each side is only about 375px wide, so both are small.

### Feedback round 3 (2026-12-18): the import moves into the studio

- **Removed:** the side-by-side comparison, the original PDF view and its switch. After the fix, the score panel shows only the score.
- **New layout:** no pop-up sheet, the import happens in the studio itself, like Sing All.
  - **Score panel:** after an upload it shows the page picker, with thumbnails, ticks and circle counts. Tapping a page opens it large inside the panel, with the circles and the reviewer's notes. On a phone, the large page opens full screen.
  - **Chat:** it says "I've opened your PDF in the score panel…" and shows a card that looks like the Sing All card (it reuses `SingAllCard.css`). The card has:
    - "PDF to score", with the song title (editable) and the composer;
    - pages, bars, the number of circled spots, the time, and the Fix total;
    - "You have 120 cr · 73 left after", the **Fix It · N cr** button, the email note and Cancel.
  - **After Fix It:** the card shows the progress, then "Fixed · N cr". The score panel shows the chosen pages being worked on, then the score.
  - **Fix It on the large page:** it appears there only when the layout stacks (980px wide or less), because the chat card is then out of view.
- **Seen while testing on a phone:** the stacked studio puts the chat card above the page picker, so it's a long scroll. The mobile app will need its own layout for this.
