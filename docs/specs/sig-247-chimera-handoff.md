# SIG-247 · CHIMERA handoff: what we did, where it is, how to rerun it

19 December 2026. This file is for an agent that will run a listening audit loop on CHIMERA (render,
listen, change one thing, render again). It reuses the test bench, scores and renders from the
SIG-247 evaluation. The full findings are in
[sig-247-chimera-evaluation.md](sig-247-chimera-evaluation.md).

**What is in git.** The code, the built page (wasm, dictionaries, score viewer) and these two
documents are on branch `claude/sig-247-chimera-eval` of
`github.com/littlealan-dev/ai-singer-diffsinger`. The test scores (`scores/*.musicxml`) and all
audio (`output/sig247_chimera/`, the SIG-247 inputs) are not in git. They exist only on Alan's Mac,
under `/Users/alanchan/antigravity/`, and an agent on another machine needs them copied over. The
French, Italian, Mandarin, Portuguese and Cantonese scores can be regenerated with
`scores/make_lang_scores.py`. `scores/make_scores.py` needs the SIG-247 attachment.

## 1. What CHIMERA is

- [CHIMERA](https://github.com/jamesondh/chimera-vocal-synth) is a Rust engine (MIT licence) that
  simulates the lungs, vocal folds, airway and articulators.
- It sings from notes plus IPA syllables. It uses no recordings and no trained weights.
- It has three calibrated bodies: man, woman and child. Other voices are blends of these.
- SightSinger uses DiffSinger today. SIG-247 asks whether an IPA-driven engine could add languages
  and singers without licensing a new voicebank for each one.

## 2. What we did

| Step | What | Result |
| -- | -- | -- |
| 1 | Built a thin Rust wrapper over the engine. It compiles to WebAssembly and has a JSON call API. The sound comes from the engine's own song path (`plan_song` + `HumanVoice`), the same as `chimera render notes`. Our code synthesises nothing. | `scripts/eval/sig247_chimera/sing-wasm/` |
| 2 | Wrote a MusicXML reader and lyrics → IPA syllables for 11 languages. Six use the engine's own front ends; six use rules written for this test, with no native-speaker review. | `web/musicxml.js`, `web/lyrics.js` |
| 3 | Wrote style rules that map named styles (warm, bright, breathy, belt, fry, cry, whisper, growl, operatic, straight) to physiology: larynx height, lips, fold tension, breathiness, pressure, vibrato. | `web/styles.js` |
| 4 | Built a local test page: load a score, pick language, voice and style, render in the browser, A/B the renders. It shows the score with the current measure boxed. | `web/index.html`, `serve.sh` |
| 5 | Built a Node bench that renders the same pipeline headless, plus Python measurements: pitch, landing time and style acoustics. | `bench/` |
| 6 | Rendered the evaluation set (section 5) and measured it. | `output/sig247_chimera/` |
| 7 | Moved the engine pin to `main` ee2eb02 (18 Dec), which added Spanish. All 51 test renders were byte-identical to the old pin 7580c2d, so every number in the report still holds. | `sing-wasm/Cargo.toml` |

### Measured results

| Measure | Result |
| -- | -- |
| Pitch | 838 of 838 measured notes are on the right pitch. In Straight mode (no vibrato) the mean error is 1.1–2.1 cents. With 35-cent vibrato, the note medians are 3.8–5.1 cents off. |
| Timing | Each vowel is planned on the beat, and its onset consonants come before the beat. The pitch reaches the new note 8–28 ms after the beat on average. |
| Speed | 3.4× faster than real time as wasm (browser or Node) and 5.0× natively, at 48 kHz on one M2 core. Peak memory is about 14 MB natively. |
| Styles | All nine styles move the measured acoustics the way their rule intends (report, "Expression"). Whether they *sound* that way has not been judged by ear. |
| IPA coverage | Latin, French, Italian, Spanish, English and Mandarin are complete. German lacks ʏ (and so ɔʏ); our rules sing y and ɔɪ instead. Cantonese is 37 of 51 symbols. |

### Not done yet

- **Word recognition:** no Whisper run on the singing and no listener test. In the author's own
  logs, Whisper misses 27–37 % of words in CHIMERA's *spoken* sentences. This is the main risk.
- **Next to DiffSinger:** no side-by-side renders. The same scores have not been rendered in
  SightSinger.
- **Blind tests:** naturalness and singer identification have not been tested.
- **Bass and alto bodies:** none calibrated. Bass uses the same body as tenor.

## 3. Where everything is

| What | Absolute path | Notes |
| -- | -- | -- |
| Evaluation report | `/Users/alanchan/antigravity/ai-singer-diffsinger/docs/specs/sig-247-chimera-evaluation.md` | Findings, method and numbers. |
| Test bench, page and wrapper | `/Users/alanchan/antigravity/ai-singer-diffsinger/scripts/eval/sig247_chimera/` | Has its own `README.md`. |
| Test scores | `…/scripts/eval/sig247_chimera/scores/` | See section 4. |
| Evaluation renders | `/Users/alanchan/antigravity/ai-singer-diffsinger/output/sig247_chimera/` | 150 MB. Open `index.html` straight from disk. See section 5. |
| Reference: the earlier custom prototype | `…/output/sig247_chimera/reference/sig247-custom-prototype-o-come-satb-piano.wav` | The SATB-with-piano copy from the Linear issue. |
| SIG-247 inputs | `/Users/alanchan/antigravity/sig-247-chimera-eval/inputs/` | `o-come-all-ye-faithful.mxl`, `ocome/score.xml` and `custom-baseline-listening-copy.wav` from the issue. |
| Engine source, exact pinned version | `~/.cargo/git/checkouts/chimera-vocal-synth-dbf6b5fc436c3e00/ee2eb02/` | Cargo's copy at the pin. The wasm is built from this. Read-only: Cargo owns it. |
| Engine git clone | `/Users/alanchan/antigravity/sig-247-chimera-eval/vendor/chimera-vocal-synth/` | A full clone at 7580c2d, 31 commits behind `origin/main`. Use it to read docs and history, or to fork. It is not what the page runs. |
| Engine's own hill-climb guide and log | `…/vendor/chimera-vocal-synth/docs/hill-climb/README.md`, `log.md` | See section 8. |
| Tune the Angels (reference only) | `/Users/alanchan/antigravity/sig-247-chimera-eval/vendor/tune-the-angels-plugin/` | Its style rules are worth reading. Not used: its JUCE binaries are AGPLv3. |
| Linear issue | SIG-247, "Evaluate alternatives to the DiffSinger singing synthesis engine" | Criteria, targets, candidate engines. |

### Inside the bench folder

| Path | What |
| -- | -- |
| `sing-wasm/src/lib.rs` | The wrapper. Calls: `version`, `loadDict`, `loadMandarin`, `lyrics`, `ipaSyllable`, `skipped`, `known`, `prepare`, then streamed rendering. Style hooks: voice-wide source patch, timed source automation, articulator offsets on every planned gesture, held articulators, extra gestures, anatomy overrides (`scale`, `pharynx`, `tongueRadius`, `lipWidth`, `foldLength`, `openPhase`). |
| `sing-wasm/examples/native.rs` | Renders a dumped song request natively, for speed checks. |
| `sing-wasm/Cargo.toml` | Engine pin: `rev = "ee2eb0281ac72d1f1dda711ede810908f28b05dc"`. |
| `web/pipeline.js` | Score → syllables → style → render. Used by both the page and the Node bench. Defines the voice presets (section 6). |
| `web/musicxml.js` | Reads MusicXML/MXL: one part, one voice. Chords sing the top note, ties merge, tempo marks become seconds. |
| `web/lyrics.js` | Lyrics → one IPA syllable per note, per language. |
| `web/styles.js` | Style rules. `BASE_SOURCE` holds the defaults: pressure 9, tension 0.55, breathiness 0.15, brightness 0.25, roughness 0.1, vibrato rate 6 Hz. |
| `web/chimera_sing.wasm` | The built engine plus wrapper. |
| `web/*.txt.gz` | Dictionaries: English (CMUdict), Mandarin and Cantonese. Their licences sit next to them. |
| `bench/render.mjs` | Headless render: writes a WAV plus a JSON report. |
| `bench/run_eval.sh` | Renders the whole evaluation set, then measures it. |
| `bench/measure.py` | Pitch per note (YIN) and landing time after the beat. |
| `bench/features.py` | Style acoustics: centroid, 2–4 kHz ring, H1−H2, aperiodicity, subharmonics, vibrato, voiced %, and the same at phrase edges. |
| `bench/ipa_coverage.mjs` | Which IPA symbols the engine sings, per language. |
| `bench/listening_index.py` | Writes the renders' `index.html`. |
| `build.sh` | Rebuilds the wasm and copies the dictionaries and the score viewer. |
| `serve.sh` | Serves the page at http://127.0.0.1:8247/web/ with no caching. |

## 4. Test scores

All are in `scripts/eval/sig247_chimera/scores/`. Each is a single part, single voice with lyrics,
and all are public domain.

| File | Language (`lang=`) | Song | Source |
| -- | -- | -- | -- |
| `en_o_come_all_ye_faithful.musicxml` | English (`en`) | O Come, All Ye Faithful | SIG-247 attachment (`make_scores.py`) |
| `la_adeste_fideles.musicxml` | Latin, ecclesiastical (`la`) | Adeste Fideles: the same tune | SIG-247 attachment |
| `de_ode_an_die_freude.musicxml` | German (`de`) | Ode an die Freude | written for this test |
| `de_stille_nacht.musicxml` | German (`de`) | Stille Nacht | written for this test |
| `fr_il_est_ne.musicxml` | French, sung diction (`fr`) | Il est né, le divin Enfant (refrain) | melody and words from the LilyPond score on Wikipedia (`make_lang_scores.py`) |
| `it_tu_scendi.musicxml` | Italian (`it`) | Tu scendi dalle stelle (first strophe) | same |
| `zh_mo_li_hua.musicxml` | Mandarin (`zh`) | 茉莉花 Mo Li Hua (first eight bars) | same |
| `pt_ciranda.musicxml` | Brazilian Portuguese (`pt`) | Ciranda cirandinha (text) | no notated melody found: the text on a stepwise test tune |
| `yue_yut_gwong_gwong.musicxml` | Cantonese (`yue`) | 月光光 (text) | same: a stepwise test tune |

Spanish (`es`, `es-rioplatense`, `es-castellano`) has no score in the folder. The one used to test
it, `es_pollitos.musicxml` (Los pollitos dicen), is in a temporary session folder that may be
cleared. Turkish (`tr`), Finnish (`fi`) and raw IPA (`ipa`) are wired up but have no test score.

## 5. The evaluation renders

All are in `output/sig247_chimera/`. Each render has three files with the same stem:

- `<stem>.wav`: the audio, normalised to −1 dBFS;
- `<stem>.json`: the render report: notes, planned segments, timing, warnings, unsupported IPA;
- `<stem>.measure.json`: the pitch and timing measurements. The `styles/` renders don't have this
  file; `styles/features.txt` has their acoustics instead.

| Folder | Renders | Settings |
| -- | -- | -- |
| `listening/` | 8: `en_o_come`, `la_adeste`, `de_ode`, `de_stille_nacht` × `soprano`, `tenor` | neutral style, 35-cent vibrato |
| `pitch/` | 5: `*_straight` | Straight (no vibrato), for pitch accuracy |
| `styles/` | 22: Stille Nacht soprano and O Come tenor × 11 styles | intensity 0.8. Compare each against `*_neutral`. |
| `singers/` | 6: `de_ode_` × soprano, alto, tenor, bass, child, bigbass | neutral |
| `reference/` | the earlier custom-prototype SATB render | for comparison |
| `ipa_coverage.txt`, `index.html` | coverage table and the listening page | |

These were rendered at engine 7580c2d. They are byte-identical at the current pin ee2eb02, so they
can be used as the baseline.

## 6. How to render and measure

The commands run from the repo root, `/Users/alanchan/antigravity/ai-singer-diffsinger`. They need
Node, and the Python measurement scripts use the repo's `.venv310`, which has numpy and soundfile.

**One render:**

```bash
node scripts/eval/sig247_chimera/bench/render.mjs scripts/eval/sig247_chimera/scores/de_stille_nacht.musicxml /path/to/out/stille_soprano lang=de voice=soprano style=warm intensity=0.6
```

The options:

| Option | Values |
| -- | -- |
| `lang` | `en`, `la`, `de`, `fr`, `it`, `pt`, `es`, `es-rioplatense`, `es-castellano`, `zh`, `yue`, `ipa`, `tr`, `fi` |
| `voice` | `soprano` (woman's body), `alto` (85 % woman), `tenor` (man), `bass` (man, the same body as tenor), `child`, `bigbass` (man scaled ×1.1, experimental) |
| `style` | `neutral`, `straight`, `warm`, `bright`, `breathy`, `belt`, `fry`, `cry`, `whisper`, `growl`, `operatic` |
| `intensity` | 0 to 1; 0.7 by default |
| `transpose` | `auto` (into the voice's range) or a number of semitones |
| `bpm` | overrides the score's tempo |
| `sampleRate` | in Hz; 48000 by default |
| `vibrato` | depth in cents; overrides the style's own (35 in neutral) |
| `dump` | `dump=<file>` also writes the song request, for `native.rs` |

**Check the language first.** After any render, open its `.json` and check that `lang` is the one
you asked for. An earlier bug in `run_eval.sh` dropped the `lang=` option, so German was silently
sung with English rules. The bug is fixed, but the check costs nothing.

**The whole evaluation set**, into a new folder so the baseline stays intact:

```bash
scripts/eval/sig247_chimera/bench/run_eval.sh /path/to/new/outdir
```

**Measure:**

```bash
.venv310/bin/python scripts/eval/sig247_chimera/bench/measure.py /path/to/out/stille_soprano
```

```bash
.venv310/bin/python scripts/eval/sig247_chimera/bench/features.py /path/to/out/*.wav
```

```bash
.venv310/bin/python scripts/eval/sig247_chimera/bench/listening_index.py /path/to/new/outdir
```

`measure.py` takes stems: paths without `.wav` or `.json`.

**Rebuild the wasm** after changing `sing-wasm/` or the engine pin. Rust is installed, but
`~/.cargo/bin` is not on PATH:

```bash
PATH="$HOME/.cargo/bin:$PATH" scripts/eval/sig247_chimera/build.sh
```

**The page**, for listening in a browser:

```bash
scripts/eval/sig247_chimera/serve.sh
```

Open http://127.0.0.1:8247/web/. Alan usually runs this server himself in his terminal: if port
8247 is already in use, the page is already up.

## 7. What a listening loop can change, and where

| To change | Where | Needs an engine fork? |
| -- | -- | -- |
| How a word is turned into IPA: a vowel choice, a consonant, liaison, elision | `web/lyrics.js` (the six rule-based languages) | No |
| Style rules: what "warm", "cry" and the others do to the voice | `web/styles.js` | No |
| A voice preset: body blend, range, anatomy scaling | `VOICES` in `web/pipeline.js` | No |
| Voice-wide source settings: pressure, tension, breathiness, brightness, roughness, vibrato | the style's `source`, or `BASE_SOURCE` in `web/styles.js` | No |
| One articulator for one vowel, e.g. rounder lips on "o" | Today the wrapper offsets every planned gesture alike. A per-vowel offset is a small change in `sing-wasm/src/lib.rs` (the planner labels each vowel gesture with its IPA). Then rebuild. | No, a wrapper change |
| A vowel or consonant target table | the engine's `phonetics/*.generated.json`, regenerated with `chimera calibrate`, never edited by hand | Yes |
| A missing sound (ʏ, ɵ), a fourth body for bass or alto, the voice source, airway physics | engine source | Yes: fork, then point `sing-wasm/Cargo.toml` at the fork |

Articulator ranges, for reference: lip protrusion runs from −0.2 to 1.5, and larynx height from
−1.6 to 1.6. The woman's "o" already has a lip protrusion of 1.4.

## 8. The engine author's own improvement loop

`docs/hill-climb/README.md` in the engine clone describes a loop that a listening audit can copy.

The rules for each run:

- **One change:** one hypothesis and one change per run.
- **Physical cause first:** before changing anything, name the physical cause and give a source
  (literature or anatomy) for the right value. A constant tuned until a number looks right is not
  a fix.
- **Real voices decide:** a change is kept only if the deciding judge says it is better than the
  best run so far, and the guard judges show no regression against the batch's starting point.
  For batch 3 the judges are:
  - deciding: real speakers (the TSP corpus);
  - guards: Whisper's word error rate, a real singer (the CSD dataset), speed (≤ 10 % slower) and
    the tests.
- **Off limits:** no changes to the judges, no EQ or output filtering, and no special cases for
  one song or one measured value.
- **The log:** keep every experiment, reverted ones too, so nobody retries an idea.

What happened in the author's batches so far:

| Batch | Deciding judge | Outcome when the owner listened |
| -- | -- | -- |
| 1 | the real singer | clearly better: he preferred it 7 to 0 |
| 2 | Whisper's word error rate | the score fell 4 points, but he could barely hear the difference |
| 3 (current) | the real speakers | in progress |

Batch 3's targets are female sibilants that are too quiet and too dull, /dʒ z/ too short, nasals
too long, and /ð v/ 7–11 dB too loud. Those are about speech. They are likely to matter for sung
words too.

Their judges need datasets that are not on this machine: CSD in `~/datasets/csd`, TSP in
`~/datasets/tsp`, and the ASR setup in `tools/asr`. Our bench measures pitch, timing and acoustics
only. It has no intelligibility or naturalness judge.

## 9. Known weak points to listen for

- **Consonants:** fricatives, bursts and sibilants are the author's known weak point, and the likely
  reason word recognition is low.
- **Register:** there is no chest/head register model, so no register flips or chest/head colour.
  Growl is noise plus a constriction, not vibrating false folds.
- **Bass and alto:** bass uses the tenor's body. Alto is 85 % of the woman's body. `bigbass` is
  scaled but its vowels are uncalibrated.
- **German:** ʏ is sung as y, and ɔʏ as ɔɪ.
- **Cantonese:** ɵ is sung as ø, kʷ as k + w, and the final stops are released.
- **Lyric rules:** the rules for Latin, German, French, Italian, Portuguese and Cantonese have had
  no native-speaker review.
- **Short vowels:** the German "lig" in *Heiligtum* (Ode, male voices) has a 111 ms vowel, too
  short to measure its pitch.
