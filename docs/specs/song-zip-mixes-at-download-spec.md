# Song ZIP: mixes made at download, not by Sing All

2026-12-05. Approved by Alan, 2026-12-05. Follows SIG-227 (Song ZIP from the player's takes).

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
  on the current instrumental MIDI. The player's mute and volume of an instrument don't count:
  mixer-only changes never change the zip (SIG-227).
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

`POST /sing-all/quote`

- Request: `choices.mixes` is no longer read or validated (`invalid_mixes` goes).
- Response: `options.mixes` and `options.mixFiles` are removed. `lines` has no `{kind: "mixes"}` entry.
- The quote record's `choices` has no `mixes`; `items` has no mixes item.

`POST /sing-all/jobs`: rebuilds the items without a mixes item, so it still matches the saved quote.

Job reads (`sing_all.py` `progress`): `options.mixes` stays in the response for old jobs, and
reads "none" for new ones.

`GET /songs/{id}/zip`: unchanged shape. `mixes_to_make` and `credits` follow §3.

## 6. UI

- `SingAllCard.tsx`: remove the Mixes select and its `mixChoices` and `mixFiles` code; drop `mixes`
  from the customise fields and the quote request. Keep rendering a `mixes` receipt row, which old
  jobs still have.
- `analytics.ts`: drop `mixes` from the Sing All quote and customise events (the "mixes" field value).
- `api.ts`: `SingAllMixes`, `options.mixes` and `options.mixFiles` go from the quote types; the job
  and receipt types keep their mixes fields for old jobs.
- No change to the Download zip button: it already shows the zip's quote.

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
