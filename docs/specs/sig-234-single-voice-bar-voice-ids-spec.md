# SIG-234: keep written voice IDs in single-voice bars, without losing the one-line bar

Status: draft, 2026-12-04; updated 2026-12-12 with the lane-layout evidence and the Sing All quote (§1, §4d). Linear: SIG-234. Prerequisite of SIG-236 (Jev first).
Area: `src/musicxml/parser.py`, `src/api/preprocess_sheet.py`, the `_default` uses in `src/api/voice_parts.py`, and `src/api/sing_all_estimate.py`.
Planner v1 is scrapped (2026-12-04): v1-only uses of `_default` may be deleted, not kept.

## 1. The problem

A choir staff often writes two voices in some bars and one voice in others. In a one-voice bar the file still says which voice it is: every note carries `<voice>1</voice>`. music21 makes `Voice` containers only in bars with two or more voices. In a one-voice bar it puts the notes straight in the measure, and the parser loses the written ID. The notes land in a third bucket, `_default`:

| Bucket | What it holds (e.g. `the-lord-is-in-his-holy-temple.mxl`) | Label today |
|---|---|---|
| voice "1" | voice 1, from two-voice bars only | voice part 1 |
| `_default` | voice 1 from one-voice bars, as if it belonged to no voice | voice part 2 |
| voice "2" | voice 2 | voice part 3 |

Corpus: 8 of the 21 replay jobs have staves mixing explicit voices with `_default`, in 7 to 149 bars per staff.

Why it matters for SIG-236:
- These are the staves where Jev's `unison_default` answers are unsure or disagree with Gemini. Four jobs were unsure, at confidence 0.00–0.38 (job IDs in the Linear issue). On staves without `_default` bars, every answer was ≥ 0.44.
- Every per-bar `unison` question in the affected jobs falls on a `_default` bar.
- Alan's decision: Jev stays first for unison questions. After this fix, rerun Jev to see whether meaningful voice labels change its answers.

It also misleads the staff layout question: whether a staff's voices are `shared` or `separate`
singers. Both the planner's `lane_layout` slot and the Sing All quote ask it, and the quote pins
its answer for the split. The facts behind it skip `_default` notes (§4d), so voice 1 loses its
one-voice bars and a small voice 2 looks as big as voice 1.

Example: "O Come, All Ye Faithful" (a local test Song), women's staff, 23 bars. Voice 1 writes
soprano and alto as chords. Voice 2 writes the alto only where its rhythm differs, with hidden
rests elsewhere.

| Voice | What the quote is told | What the page shows |
|---|---|---|
| voice part 1 (voice 1) | 11 bars, 46 notes | all 23 bars |
| voice part 3 (voice 2) | 10 bars, 15 notes, none with words | the same |

The staff never sounds more than 2 notes at once. On 2026-12-12 one quote answered `shared` (2
parts) and a second answered `separate` (3 parts). The third part then held only voice 2's 15
notes, and the alto was split across two parts.

## 2. Cause

Parser, `_collect_part_events`:

```
own_voice = {note: Voice.id for every music21 Voice container}    # two-voice bars only
voice_of(note) = own_voice.get(note) or fallback_voice            # fallback: the whole part writes one voice
voice_key(note) = voice_of(note) or "_default"
```

`_build_raw_single_voice_fallback` recovers the ID only when the whole part uses a single voice. A part that alternates one-voice and two-voice bars gets nothing.

## 3. Today's one-line bar depends on the bug

The sheet treats `_default` notes as "the staff writes one line here, for every lane", in `preprocess_sheet.py` around line 1440:

```
one_line (for a lane) =
    no voice assignment, the lane has no native notes, signature density 1,
    and the staff's _default voice part has notes here, and it isn't the lane's own voice
one_line → top lane: derive from the staff line
           lower lanes: no mode question; one unison_default question per lane per staff,
                        plus a per-bar unison question where the bar has direction text
```

Fixing only the parser would relabel those notes as voice "1". The voice-2 lane would then be "not native, not one_line", and each such segment would ask a `mode` (derive | rest) question. The prompt answers that with rest unless a marking shows the voices joining. That gives more questions, and the wrong default for a choir staff that writes one shared line.

So the one-line bar has to be defined by what is written, not by the bucket name.

## 4. The change

### 4a. Parser: recover the written voice per bar and staff

```
raw map, built once from the raw MusicXML (read_musicxml_content):
    for each <part>, each <measure> by POSITION (not number; numbers can be alphanumeric, SIG-221),
    each staff (<staff>, default 1):
        written = distinct <voice> texts among that staff's <note> elements in that measure
                  (notes, chord members and rests; <forward>/<backup> ignored)
        if len(written) == 1: single_voice[(part, position, staff)] = that voice

voice_of(note) =
    own_voice.get(note)                                        # a Voice container: as today
    or single_voice.get((part, position of note's measure, note's staff))
    or None                                                    # genuinely untagged: stays "_default"
```

- This replaces `_build_raw_single_voice_fallback`. A part that writes one voice throughout is the case where every bar has a single voice.
- Remove the old fallback, and its by-part-name lookup, once both callers (`parser.py` lines ~118 and ~166) use the new map.
- Map music21 parts and `PartStaff`s to raw part ids and staves the same way the old fallback did.
- Measure position must count the same measures in music21 and in the raw part. Include pickup and implicit measures. Repeats are not expanded at this stage.
- A note in a bar the map doesn't cover keeps today's behaviour, falling back to `_default`. Such a bar has zero or several written voices without music21 containers, or no `<voice>` at all.

### 4b. Sheet: the one-line bar comes from what is written

```
written_voices(staff, bar) = voices with any note or rest on this staff in this bar

one_line (for a lane whose own voice is v), in a bar where:
    no voice assignment, the lane has no native notes,
    the lane's voice v writes nothing in the bar (no notes, no rests),
    exactly one voice w writes the bar, and w != v
    (or, as today, the staff's _default bucket has notes here: genuinely untagged music)

staff line for that bar = voice w's voice part      (today: the _default voice part)
```

Everything downstream of `one_line` stays as today:
- the top lane derives the line;
- lower lanes get no `mode` question;
- `unison_default` is asked once per lower lane per staff, and per-bar `unison` where the bar has direction text;
- the prompt is unchanged.

A voice-2 rest written in the bar makes two written voices. The bar is then not one-line, and the voice-2 lane rests as written.

`staff_line_id`, which today is `_voice_part_ids(...).get("_default")`, becomes per bar. The builder must follow every place that reads it, including `melody_source` options for one-line bars and `_separate_voice_assignment`'s default-voice fallback.

### 4c. Inventory every `_default` use

`src/api/voice_parts.py` and `src/api/preprocess_sheet.py` have about 20 uses of `_default`. Classify each in the PR description:

| Class | Meaning | Action |
|---|---|---|
| one-line bar | "a single line the whole staff sings" | move to the 4b written-voices rule |
| untagged music | notes with no written voice at all | keep |
| v1 only | used only by planner v1 paths | delete or leave untouched; no v1 tests to keep |

Examples to check:
- `default_voice_measures` / `UNASSIGNED_SOURCE` regions (voice_parts.py ~270–320);
- the `_default` exclusion in lane building (preprocess_sheet.py 563, 579);
- the executor's shared-note handling (voice_parts.py 275, 2627, 4620, 5566, 5757–5773);
- the staff layout facts in §4d.

### 4d. Staff layout facts: count voice 1's one-voice bars as voice 1

Three readers build the facts for the `shared` / `separate` question, and each skips `_default`
notes today:

| Reader | What it gives | Use of `_default` |
|---|---|---|
| `sheet_lane_counts` (voice_parts.py ~2941) | `real_voices` and `most`: lanes if shared or separate, and whether the question is asked | skips `_default` notes |
| `_lane_layout_evidence` (preprocess_sheet.py ~1435) | per-voice `bars`, `notes`, `own_peak`, `notes_with_words` | skips `_default` notes |
| `_range_for_lane` (sing_all_estimate.py ~48) | each Sing All row's pitch range, for the `separate` layout | puts `_default` notes in their own pool, outside the lane's voice |

Their consumers:
- the planner v2 `lane_layout` slot (`build_sheet`);
- the Sing All quote: `sing_all_estimate` builds `open_staffs` with `evidence` and `rows_if`, and
  `sing_all_judgment` asks the quote model. The runner pins the answer as `lane_layouts`, so the
  split chooser never sees the question.

After 4a, voice 1's one-voice bars carry voice "1" and are counted under it in all three, with no
change to these readers. Notes that are still `_default` are genuinely untagged and stay excluded,
as today. Check each reader against the 4c classes, and don't reintroduce a `_default` pool for
written voices.

Expected effect:
- `voices` shows each written voice's full bar and note counts. In the example above, voice 1 has
  23 bars.
- `real_voices` doesn't change where the voice also writes in a two-voice bar, since it was already
  counted from those bars.
- `own_peak`, and with it `most`, can rise where a one-voice bar has a bigger chord than any
  two-voice bar. Then `lanes_if_separate` rises, and the question can appear on a staff that had
  none. §6 reports this.
- The pitch ranges of the `separate` rows include the one-voice bars.

The quote prompt and the chooser prompt are unchanged.

## 5. Tests (synthetic scores only)

- **Parser, alternating bars:** a staff with bar 1 in voices 1 and 2, and bar 2 with only `<voice>1</voice>` (chords). Bar 2's notes get voice "1", and the staff has two voice parts, not three.
- **Parser, no neighbour leak:** a one-voice bar right after a two-voice bar takes its own written ID, not the previous bar's voice 2.
- **Parser, two staves:** a part with voices 1–2 on staff 1 and 5–6 on staff 2. A one-voice bar on staff 2 gets voice 5 or 6 as written.
- **Parser, untagged:** a bar whose notes have no `<voice>` stays `_default`.
- **Parser, alphanumeric measure numbers:** the map uses position, so a score numbered "1, 1a, 2" still maps correctly.
- **Sheet, one-line kept:** on the alternating staff, the voice-2 lane in bar 2 is one-line. It has no `mode` slot, its `unison_default` slot is present, and its `melody_source` there is voice 1's part.
- **Sheet, written rest:** bar 2 with an explicit voice-2 rest is not one-line, and the voice-2 lane rests.
- **Layout facts, alternating staff:** voice 1 writes two-note chords in every bar. Voice 2 writes
  its own notes in bar 1 only, and bars 2–4 have one voice.
  - `_lane_layout_evidence` gives voice 1 `bars` = 4 and voice 2 `bars` = 1.
  - `sheet_lane_counts` gives `real_voices` = 2.
  - The Sing All `open_staffs` evidence for the staff shows the same counts.
  - The voice-1 row of `rows_if["separate"]` has a range that includes bars 2–4.
- **Layout facts, bigger chord in a one-voice bar:** a three-note chord in a one-voice bar raises
  voice 1's `own_peak` to 3, and `most` follows.
- **Layout facts, untagged:** notes with no `<voice>` still don't count toward any voice.

## 6. Verification on the replay corpus (offline, no LLM)

Build the v2 sheets for all 21 jobs before and after, and report per job:
- voice-part buckets per staff. Expect no `_default` bucket on the 8 affected jobs' staves, unless notes are genuinely untagged;
- open slots by kind. Expect `unison_default` on the same lanes as before, no new `mode` slots on former `_default` bars, and the total not higher;
- lanes per staff. Expect no change, as the Holy Temple measurement found (women 2 lines, men 3);
- layout facts per staff: `lanes_if_shared`, `lanes_if_separate`, and `voices` with bars and notes.
  Expect voice 1's bars to grow on the affected staves, and list every staff where
  `lanes_if_separate` changes or the layout question appears or disappears;
- the Sing All estimate for each job: the `open_staffs` keys and the row counts of `rows_if`.
  Expect them to match the layout facts.

Also run the "O Come, All Ye Faithful" score (the local test Song, outside the corpus; its path is in the Linear issue) offline.
Expect voice 1 with 23 bars in the layout facts. Then ask the Sing All quote 5 times on it and
report the `shared` / `separate` answers. Expect `shared` in every run.

Then rerun Jev, 3 runs, on the 8 affected jobs. This is Alan's test: do clearer voice labels change Jev's `unison_default` answers and their confidence? Compare with the 2026-12-04 runs (`runs/jev-main-2026-12-04-run{1,2,3}`).

## 7. Out of scope

- The octave-doubling policy for three-note chords on the men's staff (bars 15–16 of Holy Temple): SIG-226 research.
- Gate thresholds for unison answers: SIG-236, after this rerun.
