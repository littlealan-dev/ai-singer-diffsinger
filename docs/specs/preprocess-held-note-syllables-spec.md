# A held note must not lose the rest of a word

Status: approved by Alan and built, 2026-12-26. He chose **join the text** over splitting the note.
Area: planner v2, the shared executor (`src/api/voice_parts.py`), and the voice. Related: SIG-186, SIG-235.
Tests: `tests/test_preprocess_held_note_syllables.py`. "Today" below means before this change.

## 1. What goes wrong

Stille Nacht, words borrowed from the top staff. All notes are right; only these syllables are lost, at
the same places in all three verses.

| | Top voice sings | Lower staff has | Lane gets today | Proposed |
|---|---|---|---|---|
| Bar 2 | dotted 8th "hei", 16th "li", 8th "ge" | quarter, 8th | hei, ge | heili, ge |
| Bar 10 | dotted quarter "R", dotted quarter "uh," | Bass: dotted half | R | Ruh, |

## 2. Cause

`_propagate_lyrics` walks over the **lane's notes** and gives each one at most **one** syllable. A
syllable that starts partway through a held note finds no note. It is only counted in
`dropped_source_lyrics`, which nothing acts on.

- All three `lyric_strategy` options lose the same syllables, and so do words on the lane's own staff
  (`staff_line`).
- The lyric check reports 100%, because it counts notes without words, not words without notes.

## 3. The rule

> **A split never changes the printed notes.** If a lane has started a word and is still holding that
> note when the word's next syllable starts, the syllable joins the text on that note.

**Check the notes first.** A note with two syllables is right only if the notes were copied correctly.
Otherwise it could hide a note that the split lost. So nothing is joined unless both are true:

```
1. every printed note of the split part (same start, same pitch) is in at least one new part
2. the held note has the same start, pitch and length as the printed note it was copied from

1 fails → join nothing in this part; report the bars where notes are missing
2 fails → don't join on this note; report its bar
```

Check 2 also covers a printed note that two parts should share: a singer who is printed as still holding
a note can't also sing another one. A syllable under a tied note needs no check: each note still has one
syllable.

```
words = the text line's syllables, grouped by their printed tags (begin, middle, end; or single)

for each word, for each of its syllables, in order:
    a lane note already has it                             → nothing to do
    the lane sings none of this word                       → leave it: the lane keeps holding
    a tied lane note without text starts on that beat      → write it under that note       (SIG-186)
    the lane still holds the note with the syllable before → JOIN it to that note's text
    otherwise (the lane rests, or it moved on)             → leave it
```

**There is no limit on the number of syllables.** Every remaining syllable of the word joins the note, as
long as the lane still holds it. A new word doesn't (section 6).

The text line is what the plan already chose: the staff, the verse, and one voice only where the plan
names one. The rule uses only beats, ties and syllable tags, never part names or the words themselves.

| Case | Today | Proposed |
|---|---|---|
| "hei-li-ge" over quarter, 8th | hei, ge | heili, ge |
| "R-uh," over a dotted half | R | Ruh, |
| "Al-le-lu-ia" over a whole note | Al | Alleluia |
| "hei-lig" over two tied notes | borrowed: hei, lig; own staff: hei, + | hei, lig in both; the tie stays |
| A new word starts while the lane holds | not sung | unchanged (section 6) |
| The lane rests when the syllable starts | not sung | unchanged |
| The lane holds "so" when "a-men" starts, and has a note for "men" | so, men | unchanged: joining two different words is another rule (1 place in the corpus) |
| The lane moved to another note of its own before the syllable starts | not sung | unchanged (0 places in the corpus) |
| No syllable tags in the file | not sung | unchanged; every word counts as whole |

## 4. How it is written

Synthesis re-reads the saved score file, so the file itself must say how many syllables the note has.
MusicXML has a standard form for this, and each syllable keeps its own tag:

```xml
<lyric><syllabic>begin</syllabic><text>hei</text><elision/><syllabic>middle</syllabic><text>li</text></lyric>
```

- **Score preview (OSMD):** already shows "heili-ge" and "Ruh,". No change needed.
- **Thumbnail (verovio):** shows "hei‿li-ge", the usual print sign. No change needed.
- **Our reader (`parser.py`):** gets the text right, but gives it the tag `composite`, which the voice
  doesn't know. It must return one normal tag for the whole note (begin + middle = begin, begin + end =
  single, middle + end = end) and the list of syllables.
- **Existing scores:** 7 of 232 score files already put several syllables on a note, always from two
  different words, as Italian does. None has one word's syllables on one note. So the new reading
  applies only to syllables of one word, and those 7 files are read as today.

## 5. The voice needs a small change

Today the voice expects one syllable per note. Checked with the real pronunciation step
(`syllable_alignment.align`, English dictionary, words of the same shape):

| | "hea-ven-ly" over quarter, 8th | "ho-ly" over one long note |
|---|---|---|
| Today | "healy" | "ho" |
| Joined text, voice unchanged | "ven" and "ly" both squeezed into the 8th | **"ly" is still lost** |
| Joined text, voice changed | each syllable at its own time | both syllables |

```
when singing a note that has several syllables of one word:
    sing them one after the other on that note, at the same pitch
    each later syllable starts when another part starts the same syllable during this note
        (that part must start the word's first joined syllable together with the note)
    if no part has the same words there → use a part with the same syllable tags there
    if there is none either → share the note's length equally
```

The second line is for verses 2 and 3. The new part has the verse-2 words, but the saved file is read
with the top staff's first verse, so the words differ and only the tags (begin, middle, end) match.

- This happens only inside synthesis. The score, its file and its note count don't change.
- In Stille Nacht the lookup finds one clear start for each of the 3 joined notes.
- "Ruh," has one vowel, so it is sung as one held syllable.

## 6. Not in this change

- **Whole new words under a held note.** Two singers wouldn't always agree: of 12 such lane notes in the
  corpus, 8 should keep holding, 2 belong on the next note and 2 should be sung inside. This should
  become a chooser question in SIG-235. Its draft (§11) needs an option that sings the word, because
  every option it offers now drops it.
- The SIG-235 questions, and planner v1.

**SIG-186 is the same problem** with the hold printed as tied notes, so it is fixed here. A tied note
gets a syllable that completes its word, and keeps holding when the other voice starts a new word.

## 7. What changes in existing scores

Measured offline on the 40 replay jobs (37 build a sheet), first-option answers, no LLM, old code
against new:

| | Lane notes | Jobs |
|---|---|---|
| Syllable joined to a held note | 7 | 3 |
| Tied note gets its syllable (SIG-186) | 12 | 4 |
| **Any change** | 19 of about 7,700 | **6 (4 different scores)** |

The proposal said 13 tied notes. The prototype also changed one where a *new* word starts, which section
6 leaves alone. The built rule leaves it alone too.

- No job's status changes. No lane note changes its start, pitch, length or tie.
- **The note check never blocks a right join here.** No printed note is lost in the 37 jobs, and all 10
  joined notes (7 here, 3 in Stille Nacht) are exact copies.
- **It catches mistakes.** On Stille Nacht and the 3 jobs with joins, I removed each printed note that only
  one new part sings, one at a time (320 notes). No syllable was ever joined afterwards. 318 were
  reported. In the other 2 the removed note was the held note itself, so there was nothing left to join.
  A held note made too long was refused and reported 10 of 10 times.
- All 19 are words on the lane's own staff. The borrowed case isn't in the corpus; its evidence is the
  Stille Nacht score, where every word is now complete in all three verses.
- 19 of the 21 broken words are fixed. The other 2 stay as they were, by the rule: a lane that holds "so"
  when "a-men" starts, and a new word that starts over a tied note.
- The real pronunciation step sings "heavenly" and "alleluia" at the top voice's times. German is not
  tested: the German dictionary tried (Keiro_Revenant) has no entry for "heilige", which is a separate
  problem.
- Rendered with the real voice engine (Keiro_Revenant): the Stille Nacht Bass with made-up English words.
  The old code sings "beau-ful" and "kind", the new code "beautiful" and "kindness", at the same length.

## 8. Where it goes in the split pipeline

The chooser and the plan don't change: no new question, no new plan field, no prompt change.

```
build_sheet → chooser → assemble_plan                          as today
_run_preflight_plan_lint: is the PLAN complete?                as today
for each new part (_build_timeline_lane):
    pick the notes, section by section                         as today
    _propagate_lyrics: one syllable per note                   as today
    _enforce_non_overlapping_sequence: clean up overlaps       as today
when ALL new parts have their notes (_place_held_syllables):
    were the NOTES copied? (check 1 and 2 in section 3)        NEW
    join the lost syllables (section 3)                        NEW
for each new part (_execute_timeline_sections):
    _validate_transformed_notes, then save                     CHANGED: can write several syllables on a note
later:
    parse_score reads the file                                 CHANGED: reads them back
    align_phonemes_to_notes sings it                           CHANGED: sings them in turn
```

- **What today's checks cover.** The plan checks make sure that every sung bar is claimed by a visible
  part, and that there are enough parts for the thickest chord (`same_clef_claim_coverage`,
  `complete_split_source_underclaimed`, `complete_split_duplicate_rank`,
  `complete_split_scope_lane_count_mismatch`). They run before the split, on the plan. After it, the
  app checks words, overlaps and that each part exists. Nothing compares the copied notes with the
  printed ones; only the offline script `prove_sheet_construction.py` does, for chords.
- **Why after all parts have their notes:** a printed note missing from one part may be in another, so
  the check needs all of them. Each part used to be saved before the next one was built, so the saving
  moved to the end.
- **Why after the clean-up:** the clean-up can still shorten or drop notes.
- **Why not inside `_propagate_lyrics`:** that step sees one section at a time, and a word can cross two
  sections. The new step reads the text line uncut.
- **Reports:** a joined syllable leaves the section's `dropped_source_lyrics` list, so that list then
  shows only what is really lost. A join refused by the note check goes to the split result's `warnings`
  (`held_syllables_not_joined`, with the bars) and to the log. It does not fail the split.
- **Who gets it:** splits asked for in chat and Sing All run the same job, so both do.
- **Existing Songs:** a part that is already split keeps its text until it is split again.
- **Release:** the voice and reader changes go live before the split change. In the other order, a new
  split would be sung with "li" late until they follow.

## 9. The change

| File | Change |
|---|---|
| `src/musicxml/lyric_syllables.py` | new: the list of syllables on a note, and joining one more |
| `src/api/voice_parts.py` | the note check and the join step (section 8); parts are saved after both; the file writer writes several syllables on a note |
| `src/musicxml/parser.py`, `src/api/score.py` | read several syllables of one word on one note |
| `src/api/synthesize.py` | sing them one after the other (section 5) |
| `tests/test_preprocess_held_note_syllables.py` | the cases in section 3, the note check, four syllables on a note, "notes unchanged", saving and re-reading, and the voice |
| `scripts/replay/prove_sheet_construction.py` | a joined note is right when its first syllable is the printed one |
