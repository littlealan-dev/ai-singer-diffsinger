# Song ZIP: mixes made at download, not by Sing All

2026-12-05. Approved by Alan, 2026-12-05. §5 API fixed 2026-12-06 (SIG-239). Follows SIG-227 (Song ZIP from the player's takes).

Parent branch: `claude/song-zip-mixes-at-download`, from `claude/sig-227-song-zip` at `aecc64d`.
SIG-227 was reverted from local main until this change is ready (§12).

## 1. Problem

Sing All quotes, reserves and makes its own mixes from **its own takes only**. The Song ZIP then
builds its mixes from **the player's current takes**, which can come from several Sing Alls and from
parts sung one at a time in chat. The two sets differ whenever a Sing All doesn't sing every part, or
a part is sung or re-sung after it, so the Sing All's mixes can't be reused and the user pays twice.

Seen locally on 2026-12-05: Sing All #2 sang only soprano and alto (both modes, full mixes). It
charged 2 credits for two full mixes with soprano and alto only. Download zip then charged 2 more for
full mixes with all four parts (S/A from #2, T/B from #1).

The Sing All card's "Mixes" choice is also hard to follow: the zip took it from the latest finished
Sing All, which may not be the one the user remembers choosing it on.

## 2. Decisions (Alan, 2026-12-05)

| # | Question | Decision |
|---|---|---|
| 1 | Who makes and charges for the mixes | Only Download zip. Sing All makes none and its quote has no mixes line |
| 2 | The "Mixes" choice on the Sing All card | Removed. The zip decides from what the player has (§3) |
| 3 | Which modes get mixes | Each mode the player has a usable take in: lyrics, solfège or both |
| 4 | Part-dominant mixes | When the score has sounding instruments (an instrumental MIDI); otherwise full mixes only |
| 5 | Price | Unchanged: 1 credit per mix file made; a reused mix is free |

## 3. Behaviour

**Sing All quote and start**

```
quote lines  = takes + splits + instrumentals        # no "Mixes N files" line
total        = sum of those                           # Sing it · N cr
job items    = no "mixes" item, so nothing reserved, settled or refunded for mixes
job choices  = no "mixes" key
package step = makes no mixes: takes + instrumental MIDI + credits + README, zipped as today
```

Today's package step already plans mixes from `choices.mixes` (missing → "none"), so a new job makes
none without a special case.

**Song ZIP recipe** (`song_zip.py`), derived from the player instead of the latest Sing All's choices:

```
modes   = {mode of each usable take on the player}
mode    = "both" if modes == {lyrics, solfege} else the one mode
mixes   = "all"          # plan_mixes adds part mixes only when an instrument sounds
takes   = every usable take in those modes      # today: only the recipe Sing All's mode
```

| Player has | Instrumental MIDI with a sounding instrument | Mixes made (1 cr each unless reused) |
|---|---|---|
| lyrics takes only | no | Full mix (lyrics) |
| lyrics and solfège takes | no | Full mix (lyrics), Full mix (solfège) |
| lyrics takes only | yes | Full mix (lyrics) + one part-dominant mix per part |
| lyrics and solfège takes | yes | per mode: the full mix + one part-dominant mix per part |

- "Sounding instrument" is today's test: `any(sound is not None for sound in track_sounds(score))`
  on the current instrumental MIDI, with the player's instruments (below). The player's mute and
  volume of an instrument don't count: they never change the zip (SIG-227).
- **Instruments (Alan, 2026-12-30).** Each instrument is the one chosen in the player, else the
  score's. Changing any one of them quotes the zip again: its mixes are made again at the usual
  price, and an instrument used before is free. The MIDI file in the zip has the chosen instruments
  too, at no charge. A part with "Choose an instrument" sounds in the zip once one is chosen.
- The README's `Modes:` line uses the derived mode.
- The manifest keeps its `recipe: {mode, mixes}` key, now holding the derived values. A Song's
  existing export no longer matches and is rebuilt on the next click. Mix identity doesn't include
  the recipe, so its mixes are still reused and that rebuild is usually 0 credits.
- The legacy shortcut (serve an old Sing All's own ZIP unchanged) compares against the derived mode.
  A pre-change job's ZIP made with a narrower choice (lyrics only while the player has both, or full
  only while part mixes now apply) no longer matches and is rebuilt; its matching mixes are reused.

**Unchanged**

- Download zip still needs a finished Sing All on the Song (`blocked: no_package` hides the button),
  and still waits while one is singing or packaging.
- Mix identity, mix reuse (including mixes made by Sing Alls before this change), the quote, reserve,
  settle and release flow, and the button's "Download Zip (N cr)" label.
- The ZIP layout, folders and file names.

## 4. Stored jobs from before the change

The deploy runs under maintenance mode (§12), so no quote, page or Sing All is in flight across it.
Only stored data needs care:

- A finished Sing All from before the change keeps its mixes item, receipt and package. Its receipt
  and receipt email still show its mixes rows, and a retry of it carries its mixes item as today. So
  the mixes code in `sing_all.py`, `sing_all_runner.py`, `sing_all_store.py` and the receipt email
  stays.
- `GET /sing-all/jobs/{job_id}/download` still serves that job's own ZIP, now without mixes for a new
  job. The current UI doesn't call it.

## 5. API

Fixed 2026-12-06 (SIG-239). The backend task (SIG-240) and the UI task (SIG-241) build against
these shapes. Only the parts that change are new; everything not named here keeps today's shape.

### 5.1 `POST /sing-all/quote`

Request: `{songId: string, choices: SingAllChoices}`.

```ts
type SingAllChoices = {
  language?: string; solfegeOnly?: boolean; mode?: "lyrics" | "solfege" | "both";
  verse?: string; repeats?: boolean; rows?: SingAllRowChoice[]; styleNote?: string;
  // no "mixes"
};
```

- The backend never reads `choices.mixes`. A request that still carries it (any value) is
  accepted and the key is ignored; `422 invalid_mixes` no longer exists.

Response (`200`, not blocked by `already_running` / `no_voice_for_language`, which are unchanged):

```ts
type SingAllQuote = {
  quoteId: string;
  blocked: null | "free_plan" | "nothing_to_sing" | "not_enough_credits" | "style_unavailable";
  rows: SingAllRow[];
  voices: Array<{ id: string; name: string }>;
  options: {
    language: string;
    languages: Array<{ code: string; label: string | null }>;
    solfegeOnly: boolean;
    mode: "lyrics" | "solfege" | "both";
    verse: string;
    verses: string[];
    repeats: boolean;
    repeatsAvailable: boolean;
    // removed: mixes, mixFiles
  };
  lines: SingAllLine[];
  total: number;          // sum of the items' creditsReserved: takes + instrumentals
  balance: number;
  notes: SingAllNote[];
  style: { ... };        // unchanged
  choicesHash: string;
};

type SingAllLine =
  | { kind: "singing"; parts: number; takes: number; secondsEach: number; credits: number }
  | { kind: "preparing"; credits: number }
  | { kind: "instrumentals"; credits: number }
  | { kind: "total"; credits: number }
  | { kind: "balance"; before: number; after: number };
  // removed: { kind: "mixes"; files; credits }
```

Saved quote record (Firestore `sing_all_quotes`, not returned): `choices` is
`{rows, language, solfegeOnly, mode, verse, repeats}` with no `mixes` key, and `choicesHash` is
computed over that. `items` has no `type: "mixes"` item.

### 5.2 `POST /sing-all/jobs`

Request and response unchanged: `{quoteId}` → `SingAllProgress` (§5.4). The endpoint rebuilds the
items without a mixes item, so they equal the saved quote's `items`. The new job's `choices` has no
`mixes` key and its `items` no mixes item, so nothing is reserved, settled or released for mixes.

### 5.3 Retry: `GET` and `POST /sing-all/jobs/{job_id}/retry`

Shapes unchanged:

```ts
type SingAllRetryQuote = {
  jobId: string;
  takes: Array<{ rowId: string; name: string; mode: "lyrics" | "solfege"; voiceName: string; credits: number }>;
  instrumentals: number;
  mixes: null | { files: number; credits: number; included: boolean };
  total: number;
};
```

- A job made after this change has no mixes item, so its retry quote has `mixes: null` and the
  retry job has none.
- A stored job from before it keeps today's behaviour: the retry carries its mixes item
  (`included` when the first job paid for its mixes), and `choices.mixes` is copied as today.

### 5.4 Job reads: `GET /sing-all/jobs/{job_id}`, `GET /sing-all/active`, start and retry responses

`SingAllProgress` keeps its shape. The mixes fields stay for stored jobs:

| Field | Job from before the change | New job |
|---|---|---|
| `choices.mixes` | its stored choice: `"all"`, `"full"` or `"none"` | `"none"` (no stored key reads as "none", as today) |
| `package.mixes` | `{done, total}` of its mixes | `{done: 0, total: 0}` |
| `package.state` | `"mixing"` → `"zipping"` → `"done"` / `"failed"` | the same states; `"mixing"` lasts only until the zip step starts |
| `receipt[]` with `type: "mixes"` | its charged / refunded / included rows | none |

The card's existing `choices.mixes === "none"` handling (no Mixing step, the "zip couldn't be made"
message without a refund line) covers new jobs; no new field is needed.

### 5.5 `GET /songs/{session_id}/zip` and `POST /songs/{session_id}/zip`

Shapes unchanged:

```ts
type SongZipQuote = {
  state: "blocked" | "quote" | "building" | "ready" | "failed";
  blocked: "no_package" | "sing_all_running" | "no_takes" | null;
  manifest_hash: string | null;
  mixes_to_make: number;   // mixes in §3's plan that can't be reused
  credits: number;         // mixes_to_make × 1
  export_id: string | null;
  error: string | null;
};
```

- `mixes_to_make` and `credits` follow the derived recipe (§3). The request
  `{manifest_hash, credits}`, the `409` codes (`quote_changed` with the new quote,
  `not_enough_credits`, `reservation_failed`, the blocked codes) and
  `GET /songs/{session_id}/zip/{export_id}/download` are unchanged.
- The response does not list which modes or mix kinds the zip will hold. The button keeps its
  "Download Zip (N cr)" label and no tooltip (§10).

### 5.6 Song ZIP manifest (stored, hashed into `manifest_hash`)

```
recipe: {"mode": "lyrics" | "solfege" | "both",   # derived from the player's usable takes (§3)
         "mixes": "all"}                           # always; part mixes only when an instrument sounds
```

Every other manifest key and the mix identity are unchanged. The README's `Modes:` line uses
`recipe.mode`.

## 6. UI

- `SingAllCard.tsx`: remove the Mixes select and its `mixChoices` and `mixFiles` code; drop `mixes`
  from the customise fields and the quote request. Keep rendering a `mixes` receipt row, which old
  jobs still have.
- `analytics.ts`: drop `mixes` from the Sing All quote and customise events (the "mixes" field value).
- `api.ts`: `SingAllMixes`, `options.mixes` and `options.mixFiles` go from the quote types; the job
  and receipt types keep their mixes fields for old jobs.
- No change to the Download zip button: it already shows the zip's quote.
- The job view keeps its `choices.mixes` handling: a new job reads `"none"` (§5.4), so the card
  shows no Mixing step for it, and an old job shows its mixes as today.

## 7. Help text

`src/backend/config/app_help.md`:

- The Sing All card's options no longer list "Mixes".
- The zip paragraph: the zip has every sung take, a full mix for each mode sung, and, when the score
  has instruments, a part-dominant mix for each part, plus the README.
- The price table: "A mix file in Download zip | {mix_credits_per_file} per file | for each mix the
  zip has to make; a mix already made with the same takes is free". Remove the Sing All mix row.

## 8. Where

| File | Change |
|---|---|
| `src/backend/main.py` `get_sing_all_quote`, `start_sing_all` | Stop reading and validating `mixes`; no `add_mixes_item`; drop `mixes`/`mixFiles` from `options` and `normalized_choices` |
| `src/backend/sing_all.py` `add_mixes_item` | Remove: neither endpoint calls it any more (old jobs' items are already stored) |
| `src/backend/song_zip.py` `_prepare`, `_source_tracks`, `_build_inputs`, `_shortcut`, `_worker_inputs` | Derive mode and mixes from the player (§3); include every usable take in the derived modes |
| `ui/src/components/SingAllCard.tsx`, `ui/src/api.ts`, `ui/src/analytics.ts` | §6 |
| `src/backend/config/app_help.md` | §7 |

## 9. Tests

- Quote: no mixes line or item, the total is takes + instrumentals, `options` has no `mixes` or
  `mixFiles`.
- Start: a new quote starts with no mixes item and nothing reserved for mixes.
- Package: a new job makes no mixes and no mixes charge; a retry of a pre-change job carries its
  mixes item and makes them as today.
- Song ZIP, each row of §3's table: the mixes planned and the credits quoted.
- Song ZIP: the latest Sing All sang lyrics only, the player also has a solfège take sung in chat →
  the zip has both modes' takes and both full mixes.
- Song ZIP: Sing All #1 sang S/A/T/B, #2 re-sang S/A → full mixes made once at download with S/A from
  #2 and T/B from #1; a second download costs 0.
- Song ZIP: a pre-change Sing All's mixes whose take IDs match are reused at 0 credits.
- UI unit: the card has no Mixes select; analytics events have no `mixes`.
- e2e (`ui/e2e/specs/sing-all-backend.spec.ts`): the quote total without mixes; Download zip shows
  "(N cr)" for the mixes after Sing All finishes.

## 10. Not in this change

- The zip README's fixed folder list (it names part-dominant mixes and instrumentals even when the
  zip has none) and its unlabelled "as written" line: found in the same check, waiting on Alan.
- Download zip for a Song with no Sing All at all (only takes sung in chat): the button stays hidden
  (`no_package`), as today.
- Telling the user which mixes the zip will hold (a tooltip or a line under the button, e.g.
  "Full mixes (lyrics, solfège) and 8 part mixes"). It needs new fields on `GET /songs/{id}/zip`;
  left out so this change stays as approved. Ask Alan.

## 11. Open for review

None.

## 12. Deployment (Alan, 2026-12-05)

The backend and UI change together, so they deploy together under maintenance mode:

0. On main, revert the commit that reverted the SIG-227 merge, then merge this parent branch.
   (Merging alone would not bring SIG-227 back: git counts its commits as already merged.)
1. Turn on UI maintenance mode, so nobody but the allowlisted testers can use the main app.
2. Wait until no Sing All is singing or packaging, and no Song ZIP is building.
3. Deploy the backend (`build_cpu_backend_prod.sh`, then `deploy_backend_cpu_prod.sh`), then the UI
   (`deploy_frontend_prod.sh`).
4. As an allowlisted tester: quote a Sing All (no Mixes choice, no mixes line), sing one part, and
   download the zip ("Download Zip (N cr)", the mixes in it).
5. Turn off maintenance mode.

Nothing caters for a quote, page or job in flight across the deploy: steps 1–2 make sure there is none.
