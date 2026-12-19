# SIG-247 · CHIMERA singing test

A local page that sings a solo MusicXML melody with the [CHIMERA](https://github.com/jamesondh/chimera-vocal-synth)
physical airway model (engine commit `ee2eb02`, `main` on 2026-12-18; MIT), plus the bench that measured it. The evaluation
is in [docs/specs/sig-247-chimera-evaluation.md](../../../docs/specs/sig-247-chimera-evaluation.md).

## Use the page

```bash
scripts/eval/sig247_chimera/serve.sh
```

Open <http://127.0.0.1:8247/web/>, drop a `.musicxml` / `.xml` / `.mxl` (one part, one voice, with
lyrics), or click a test score, choose language, voice and style, then **Render & play**. Each render
stays in the list with a player and a WAV download, so styles can be compared by ear. The loaded score
is drawn in the **Score** card; while a render plays, or after you skip in its player, the measure it is
singing is boxed (a render of another score switches the preview back to that score). Stop the server
with Ctrl-C.

Rendering is offline, in a Web Worker, about 3× faster than real time at 48 kHz.

## What is here

| Path | What |
| -- | -- |
| `sing-wasm/` | Rust wrapper over the pinned engine: `plan_song` per phrase + `HumanVoice`, exactly the engine's `chimera render notes` path, exposed as an import-free wasm with a JSON call API. Adds style hooks: voice-wide source patch, timed source automation, articulator offsets on every planned gesture, held articulators, extra gestures, anatomy overrides. `examples/native.rs` renders the same request natively. |
| `web/musicxml.js` | Dependency-free MusicXML/MXL reader (one part, one voice; chords sing the top note; ties merge; tempo marks → seconds). |
| `web/lyrics.js` | Lyrics → one engine syllable per note: English, Turkish, Finnish, Spanish (the engine's three accent presets: Latin American, Rioplatense, Castilian) and Mandarin (Han characters through the engine's lexicon, or pinyin) through the engine's own front ends; ecclesiastical Latin, German, French (sung diction), Italian, Brazilian Portuguese and Cantonese (Han characters through ToJyutping's dictionary, or Jyutping) through rules written for this test, not reviewed by native speakers; or raw IPA per syllable. |
| `web/styles.js` | The style rules ("warm", "cry", "fry", …) → engine controls. |
| `web/pipeline.js` | Score → syllables → style → render; shared by the page's worker and the Node bench. The report lists when each written measure starts in the audio (`measures`), which the score preview follows. |
| `web/opensheetmusicdisplay.min.js` | The score preview: [OpenSheetMusicDisplay](https://github.com/opensheetmusicdisplay/opensheetmusicdisplay) 2.1.2 (BSD-3-Clause, `web/OSMD-LICENSE.txt`; bundles VexFlow, MIT), copied by `build.sh` from the app's `ui/` dependencies. |
| `build_cantonese_dict.py` | Exports ToJyutping's character and phrase dictionary (installed in `.venv310`) to `web/cantonese.txt.gz`; `build.sh` runs it. |
| `scores/` | Test scores (public domain). `make_scores.py` wrote the English, Latin and German ones from the SIG-247 attachment. `make_lang_scores.py` wrote the French, Italian and Mandarin ones (the song's opening, melody and words from the LilyPond scores on Wikipedia) and the Portuguese and Cantonese ones (no notated melody found: the text on a stepwise test tune). |
| `bench/` | `render.mjs` (Node render + report), `run_eval.sh` (the whole set), `measure.py` (pitch, landing time), `features.py` (style acoustics), `ipa_coverage.mjs`, `listening_index.py`. |

## Rebuild

Needs Rust with the `wasm32-unknown-unknown` target (`rustup target add wasm32-unknown-unknown`). It also copies
the engine's English and Mandarin dictionaries (and their licences) into `web/`, exports the Cantonese
one from ToJyutping in the repo's `.venv310`, and copies the score viewer from `ui/node_modules` (run
`npm install` in `ui/` first if it is missing).

```bash
scripts/eval/sig247_chimera/build.sh
```

```bash
scripts/eval/sig247_chimera/bench/run_eval.sh
```

The second writes the evaluation renders to `output/sig247_chimera/` (open its `index.html`). The
measurement scripts need numpy and soundfile (the repo's `.venv310` has them).
