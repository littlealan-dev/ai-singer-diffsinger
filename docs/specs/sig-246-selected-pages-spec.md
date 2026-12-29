# SIG-246: fix only the ticked pages

**Status: approved by Alan and built, 2026-12-28. Not tried with the real AI yet (§10, 6).** It adds to the
[backend spec](sig-246-pdf-import-backend-spec.md) (§5, §8.4, §9) and the
[local repair HLD](sig-246-round1-local-repair-hld.md) (§8).

## 1. What the user gets

The user ticks some pages of the preview, for example pages 2–4 and 6–7, and presses Fix It. The Song then holds the
bars on those pages only:

- in one score, in order: the last bar of page 4 is followed by the first bar of page 6;
- with their printed bar numbers;
- with the title, the credits and the part names;
- starting with the clef, key, time signature and tempo in force there, even when they are printed on page 1.

## 2. Before this change

| Step | Before |
|---|---|
| Card, price | works: ticked pages become bar ranges, and only those bars are priced |
| Fix It with the real agent | refused (`whole_score_only`) unless every page is ticked |
| Draft for the agent | code cuts Fermata's MusicXML to the chosen bars. An earlier tempo is lost: the app sings at 120 |
| Prompt | says nothing about chosen bars |
| Check | works: it compares only the chosen bars. It lists other bars as extra, but only as a warning |
| Splitting a staff with two voices, after the import | **fails when the score's first bar isn't bar 1** (§6) |

## 3. The new flow

```
Fix It:
    if part of the score is chosen and the first check couldn't match its bars to the PDF:
        refuse, as today: only the whole score can be fixed          # none of the 23 test scores
    reserve the credits

job:
    into the sandbox: the whole PDF, and Fermata's whole draft       # the draft is no longer cut
    facts  = the PDF's facts for the chosen bars                     # built: facts_for_bars
    prompt = today's prompt, plus §4 when part of the score is chosen
    run the agent

the agent's file, at engrave_check and at submit:
    if part of the score is chosen and the file still holds the whole score (a count of bars, §5):
        refuse it: "This file has 67 bars. The task is bars 23–33 and 57–67: 22 bars."
    else:
        check it as today
```

- **Fermata's whole draft goes to the agent** (Alan, 2026-12-27), as it is when every page is ticked. The agent sees
  what comes before the chosen bars: the tempo, a key change, a held note.
- **It should cost little.** In 17 phase 0 runs, the agent printed about 6–26 KB of a draft and handled the rest with
  scripts. The drafts are 19–274 KB.
- **The agent makes the cut,** because it is the one that knows where a bar starts and ends after its fixes. Code can't
  cut a repaired file safely: the agent may have added a bar Fermata missed.
- **`trim_to_bars` stays for the fake repair only.**
- **No page number** goes to the server or the agent (D-U9). The draft marks where each line of the PDF starts, so the
  agent can find a bar on the page.

## 4. The prompt

One paragraph, only when part of the score is chosen. It goes after "Refer to the original PDF and fix Fermata's
MusicXML file…". Everything else in the prompt stays as it is.

> Only part of the score is wanted: bars {23–33 and 57–67}, which are measures {23–33 and 57–67} of each part in
> Fermata's file, counted from 1. Fermata's file holds the whole score. Your file holds these bars only, in this order
> and with their own bar numbers, from your first batch on. It also holds every word outside the music, such as the
> title, credits and footnotes. Each run of bars begins with the clef, key, time signature and tempo in force there,
> wherever the PDF prints them. "100% correct" is about this file.

- **Bars are named twice,** by printed number and by position. In 4 of the 23 test scores the two differ by one,
  because the first bar is a pickup, numbered 0. A PDF with two pieces can print the same number twice.
- **"From your first batch on"** matters when the budget runs out: the last file is the one the user gets.

## 5. The check

- **New: a file that still holds the whole score is refused** (§3). It is a count of bars, not a judgement about notes.
  Without it, the whole score would pass, because extra bars are only a warning.
- **How it counts:**

  ```
  whole = the bars in the whole draft or in the whole PDF, whichever is fewer
  most  = the chosen bars, with any bar among them that Fermata missed
  refuse when the file has at least `whole` bars, and more than `most`
  ```

  In the draft of this spec it was "as many bars as the whole PDF". Weelkes shows why that isn't enough: the draft has
  74 bars and the PDF 75, so the whole draft would have passed. Checked on the 23 test scores with six selections each:
  the whole draft is refused in 137 of 138, and a file with the right bars is never refused. In the last one, all bars
  but one are chosen and the bar Fermata missed is among them, so a correct file has as many bars as the whole draft.
- **A few extra bars stay a warning,** like every other difference (Alan, 2026-12-25). The agent sees each one listed.
- **A tempo carried to the start of each run is no problem:** tested on "The Long Day Closes", the check finds no new
  difference, and the app sings at 66 instead of 120.

## 6. A split part has exactly the bars of its source part

Before the app sings a staff that holds two voices, or one whose words are printed on another staff, it splits it. The
planner writes a list for that: which bars each voice sings, and which are rests. A staff with one voice and its own
words is sung as it is, so this section isn't about it.

**The rule before** (SIG-6, 14 February 2026): the list runs from bar 1 to the part's last bar, with no bar left out. An
LLM wrote these lists then, and could skip bars by mistake. The design gives no reason for the 1. An excerpt that
starts at bar 23 stopped with "Gap in target span".

**The new rule** (Alan, 2026-12-28): after a split, each new part has exactly the bar numbers of its source part. No
holes, no overlaps, and no other bars.

```
source bars = the bar numbers of the source part, as they stand in the score file
              e.g. 23–33 and 57–67, or 0–21 when the pickup is numbered 0

before the split:  every source bar is in the list exactly once, as sing or rest
                   and the list has no other bar
after the split:   each new part in the written file has the same bar numbers, in the same order
otherwise:         refuse; a wrong list is answered with the bars that are missing or not in the part
```

| Source part | Before | New rule |
|---|---|---|
| Bars 1–24 | 1–24 | 1–24 |
| Bars 9–24 | refused | 9–24 |
| Bars 23–33 and 57–67 | refused | 23–33 and 57–67 |
| Pickup numbered 0, then 1–23 | 1–23: bar 0 is left out of the list | 0–23 |
| Nothing written in bar 1, not even a rest | refused | from bar 1, like every other bar |

- **It fixes the pickup bar.** With the hymn numbered from 0, the second voice lost its words in bar 0. Now it keeps
  them. In 4 of the 23 test scores the pickup is numbered 0.
- **A bar with nothing written, not even a rest,** gets the question that every later bar like it already got: rest, or
  copy another part. Before, a pickup numbered 0 was never asked about.
- **The bar numbers come from the score file,** not from the notes. The app keeps them for each part when it reads the
  score. A score read before this change has no such list, and uses bar 1 (or 0) to its last bar with music until it is
  read again.
- **It applies to every split,** not only to PDFs. `main` has the old rule.

Checked by splitting every staff, also those that don't need it. No AI: the test always takes the planner's first
option.

| | Before | New rule |
|---|---|---|
| The Long Day Closes, bars 23–33 and 57–67 | all 4 staves fail (only the bass needs a split) | all 4 split |
| Chinese hymn (Liu), bars 9–24 | both staves fail | both split |
| Chinese hymn (Liu), bars 5–8 and 17–24 | both staves fail | both split |
| Stille Nacht, bars 5–12 | both staves fail | both split |
| Obradors, bars 7–21 | all 3 staves fail | all 3 split |
| Minuit, chrétiens, bars 5–38 | the 3 vocal staves fail | all 3 split (the piano needs the LLM either way) |
| All 23 whole scores, 84 parts | | 82 the same; 1 more splits (a piano staff in Happy Birthday); 1 differs |

Wherever a split was made, the new parts had exactly the bars of the source part. The one that differs is the voice in
Obradors: its pickup bar is empty while the piano plays, and the test's first option copies the piano. In the app the
LLM answers that question, and this voice needs no split.

## 7. What doesn't change

- **Price and budget:** 20 + 1 for every 5 chosen bars + 1 for every 3 circled chosen bars; $0.11 per credit.
- **The card, the bar ranges, the stored record.** One text changes, for the rare refusal in §3: "I can only fix the
  whole score of this PDF. Tick every page."
- **Budget or time runs out:** charged if something was fixed, and the unfinished file can be downloaded. If the
  agent's last file still holds the whole score, it counts as nothing fixed: no charge, nothing to download.
- **Words outside the music:** all of them, whatever is ticked (Alan, 2026-12-20).

## 8. Known limits

- **Half a repeat:** when only one end of a repeat is ticked, or a *D.C.* without its *Fine*, the agent still writes
  what is printed. The app sings the score in written order, and refuses "with repeats", as it does today for any
  score whose repeats it can't follow.
- **A note held over from the bar before** starts without its word. In the test drafts, 60 of 1,045 staves at the start
  of a line begin with one.
- **The other pages later:** that is a new import, with its own price. Joining two imports into one score isn't planned.
- **A long PDF with a small part ticked:** the cost of finding the bars isn't measured (D17). The budget still ends the
  run in time.

## 9. What was built

| Piece | Where |
|---|---|
| Whole draft into the sandbox | `job.py` |
| The paragraph of §4 | `system_prompt_pdf_import_agent_part.txt`, added by `agent.py` |
| Refuse a file that holds the whole score | `bars.py` counts; `agent.py`, in `engrave_check` and `submit` |
| Allow part of a score; refuse only when a chosen run of bars has no match | `job.py` (`_check_bars`), `copy.ts` |
| A split part has exactly the bars of its source part (§6) | `src/musicxml/parser.py`; `src/api/`: `voice_parts.py`, `voice_part_lint_rules.py`, `preprocess_sheet.py`, `preprocess_assembler.py` |
| Allow bar 0 in the tool's plan | `src/mcp/tools.py` |
| Backend spec §5, §8.4, §9; HLD §8; the bar rule in the SIG-6 docs | `docs/specs/` |

## 10. Tests

No real AI, except the last one.

1. **Job, with the scripted model:** the sandbox gets the whole draft; the prompt has the paragraph only when part of
   the score is chosen, with both ways of naming the bars; one range, two ranges, a pickup bar.
2. **Whole file handed in:** refused by both tools, with the counts; accepted when every page is ticked; accepted when
   Fermata missed a bar and the agent added it.
3. **Bars not matched:** Fix It is refused before any credits are reserved.
4. **Splitting:** an excerpt from bar 23, one with a gap, a pickup numbered 0, and a part with nothing written in bar 1:
   the new parts have the source's bars. A list with a hole, an overlap or an unknown bar is refused, and names the
   bars. Whole scores give the same result as before.
5. **Browser:** tick 2 of 4 pages, Fix It, and the Song opens with those bars and their numbers (fake repair).
6. **One paid run, only on Alan's yes:** a score of several pages with a printed tempo, page 1 not ticked and two
   separate ranges. Look at the bars, the tempo, the credits, and what it cost to find the bars.

## 11. Decisions

| # | Question | Decision |
|---|---|---|
| 1 | What does the agent get? | **Decided (Alan, 2026-12-27):** Fermata's whole draft, uncut |
| 2 | What does it hand back? | The chosen bars only, as decided on 2026-12-20 |
| 3 | The paragraph in §4 | Approved as written (Alan, 2026-12-28) |
| 4 | A file that still holds the whole score | Approved (Alan, 2026-12-28): refuse it and tell the agent (§5) |
| 5 | Show the carried tempo in the score? | Approved (Alan, 2026-12-28): yes, so singers see it, although the PDF prints it earlier |
| 6 | Which bars must a split part have? | **Decided (Alan, 2026-12-28):** exactly those of its source part (§6) |
| 7 | Where is the new split rule built? | Approved (Alan, 2026-12-28): in this change: excerpts can't be split without it |
