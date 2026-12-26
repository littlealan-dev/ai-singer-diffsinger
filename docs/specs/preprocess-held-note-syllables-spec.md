# A held note must not lose the rest of a word

Status: proposal, 2026-12-26. Waiting for Alan's approval. No product code changed.
Area: planner v2, the shared executor (`src/api/voice_parts.py`). Related: SIG-186, SIG-235.
Failing test: `tests/test_preprocess_held_note_syllables.py` (8 cases, all fail today).

## 1. What goes wrong

Stille Nacht, words borrowed from the top staff:

| | Top voice sings | Lower staff has | Lane gets today | A singer sings |
|---|---|---|---|---|
| Bar 2 | dotted 8th "hei", 16th "li", 8th "ge" | quarter, 8th | hei, ge | hei-li-ge |
| Bar 10 | dotted quarter "R", dotted quarter "uh," | Bass: dotted half | R | Ruh, |

Verses 2 and 3 lose the syllables at the same places.

## 2. Cause

The executor walks over the **lane's notes** and gives each one at most **one** syllable. Nothing walks
over the **syllables** to check that each one found a note.

```
_propagate_lyrics:
    for each lane note:
        strict_onset         the syllable that starts on this note's beat
        overlap_best_match   the one syllable that overlaps this note best
        syllable_flow        runs as strict_onset (its flag is off in every env file)
        staff_line           the syllable on this beat, else "+"        # words on the lane's own staff
        copy that one syllable
    a syllable no note took → counted in dropped_source_lyrics, which nothing acts on
```

- "li" starts at beat 0.75 of a one-beat note, so no lane note starts there.
- On the real score, the offline plan uses `strict_onset`. The other two strategies lose the same
  syllables, so no answer to the `lyric_strategy` question can save them.
- The lyric check reports 100% coverage, because it counts notes without words, not words without notes.
- The bug isn't limited to borrowed words. `staff_line` loses syllables the same way.

## 3. The rule

> **A singer never sings a broken word.** If a lane sings one syllable of a word, it sings the others
> too, each when the text voice sings it.

```
words = the text line's syllables, grouped by their printed tags (begin, middle, end; or single)

for each word:
    if the lane sings none of its syllables → leave the lane as it is
    for each syllable the lane is missing:
        lane rests at that beat                   → leave it
        a tied lane note starts on that beat      → that note takes the syllable     (SIG-186)
        the beat is inside a held lane note       → split the note there; the new note
                                                    keeps the pitch and takes the syllable
```

The text line is what the plan already chose: the donor staff or the lane's own staff, the requested
verse, and one voice only where the plan names one. The rule uses only beats, ties and syllable tags,
never part names or the words themselves.

## 4. Cases

| Case | Today | Proposed |
|---|---|---|
| One syllable inside: "hei-li-ge" over quarter, 8th | hei, ge | hei, li, ge (dotted 8th, 16th, 8th) |
| Several inside: "Al-le-lu-ia" over a whole note | Al | Al, le, lu, ia on four notes |
| Last syllable inside: "R-uh," over a dotted half | R | R, uh, on two dotted quarters |
| First syllable inside: the lane holds "so", "a-men" starts under the hold, and the lane has a note for "men" | so, men | so, a, men |
| **A whole new word inside**, none of it on a lane note | not sung; the lane holds | unchanged (section 6) |
| The lane rests when the syllable starts | not sung | unchanged |
| The text voice rests inside the held note | nothing to add | unchanged |
| Syllable on the start of a tied note | borrowed: sung; own staff: "+" | sung in both |
| Syllable inside a tied note | lost | that note is split; ties to the notes before and after stay, none into the new syllable |
| Melisma: the text voice's "+" starts inside | nothing to add | unchanged; "+" isn't a syllable |
| Several verses | each loses its own syllables | each verse is read on its own, so its splits can differ |
| Two different texts in the bar | the chosen voice only | the chosen voice only |
| No syllable tags in the file | not sung; the lane holds | unchanged; every word counts as whole |

## 5. How to write it: split the note, don't join the text

I ran both ways through the real pronunciation step (`syllable_alignment.align`, English voicebank
dictionary), with English words of the same shape:

| | "hea-ven-ly" over quarter, 8th | "ho-ly" over one long note |
|---|---|---|
| Today | sings "healy" | only "ho" is left |
| Joined text ("heaven" + "ly"; "holy") | all syllables, but "ven" and "ly" are both squeezed into the 8th | **"ly" is still lost**: a word on a single note is cut to one syllable |
| Split note | right, with the top voice's timing | right |

- **Split** needs no change to synthesis. Each new note copies the text voice's syllable **and its tag**
  unchanged, so the word is put back together as it is for the top voice.
- **Joined** would write "heili" (`begin`) + "ge" (`end`), and "Ruh," (`single`). It also needs a change
  to the pronunciation step, and the note can't say when "li" starts.
- Split is also how editions print it. In an SATB edition of this song, Tenor and Bass have dotted
  8th, 16th, 8th on repeated notes for "Hei-li-ge", while its piano part has quarter, 8th.
- The cost: the part shows more notes than the printed staff (Bass 42 → 44). Pitches and total length
  don't change.
- "R" and "uh," are one syllable typed as two. Code can't know that, so the Bass shows two notes, as the
  top voice does. It sounds as one held "Ruh": a second note with no new vowel only lengthens the first.

## 6. Whole new words: leave them for now

Two singers wouldn't always agree here, so code shouldn't decide. The corpus has 12 such lane notes, in
3 different scores:

| Score | Lane notes | What a singer would do |
|---|---|---|
| Lane holds its last word while the other voice sings the next line | 8 | keep holding (today is right) |
| Lane holds; the word is sung by other voices of the same rhythm on their next note | 2 (one score, two jobs) | sing it on the next note, not inside |
| Lane moves with the text voice, which fits a second short word into the beat | 2 (one score, two jobs) | sing it inside |

Proposal: keep today's behaviour here, and make it a chooser question when SIG-235 is built.

## 7. SIG-186 and SIG-235

- **SIG-186: same problem, fix together.** A hold can be written as one long note or as tied notes, and
  that shouldn't change the words. This rule also answers its open question. The tied notes that
  complete a word get their syllable; the tied notes where the other voice starts a whole new word
  keep holding.
- **SIG-235: separate change, but its draft (§11) needs one correction.** It lists a "dropped word" as a
  chooser question. Every option it offers drops the word, and options with equal results are merged,
  so nothing would be asked and the word would still be lost. With this rule, a broken word is settled by code.
  A whole new word needs an option that sings it.

This fix doesn't have to wait for SIG-235: it runs after whichever fitting rule the plan names.

## 8. What changes in existing scores

Measured offline with a throwaway prototype on the 40 replay jobs (37 build a sheet), first-option
answers, no LLM:

| | Lane notes | Jobs |
|---|---|---|
| Held note split, words on the lane's own staff | 8 | 4 |
| Tied note gets its syllable (SIG-186) | 13 | 4 |
| Held note split, borrowed words | 0 | 0 |
| **Any change** | 21 of about 7,700 | **7 (5 different scores)** |

- No job's status changes.
- The borrowed case that started this isn't in the corpus. Its evidence is the Stille Nacht score: 3 lane
  notes per verse, all fixed by the prototype.
- With the prototype on, the 8 new test cases pass, and the existing split tests give the same results
  as without it.

## 9. If approved: the change

| File | Change |
|---|---|
| `src/api/voice_parts.py` | one step after the fitting rules, for all of them. It groups words **before** cutting to the section's bars, so a word across two sections stays whole. A split recalculates note length, dots and ties. |
| `tests/test_preprocess_held_note_syllables.py` | add the cases in section 4 and the exact notes expected |
| `scripts/replay/prove_sheet_construction.py` | expect a syllable on a tied note that completes a word (its reading check expects "+" there today) |

Out of scope: whole new words, the SIG-235 questions, and planner v1's prompts and plans.
