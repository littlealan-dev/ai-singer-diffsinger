# SIG-247 · CHIMERA evaluation (physical airway model)

16 December 2026 · engine [CHIMERA](https://github.com/jamesondh/chimera-vocal-synth) at commit
`7580c2d` (15 Dec 2026), MIT · hardware Apple M2 (4 performance + 4 efficiency cores), macOS 15.5

## In short

| Question | Answer |
| -- | -- |
| Does it sing the written notes? | **Yes.** All 838 measured notes land on the right pitch. In Straight mode the mean error is **1.1–2.1 cents** (target < 10). |
| Is it fast and cheap? | **Yes.** It renders **3.4× faster than real time in the browser** (WebAssembly, one core, 48 kHz) and 5.0× natively, using about 14 MB of memory. Server cost would be well under $0.001 per voice-minute. In the browser it costs nothing. |
| Can it sing Latin, German and more? | **Yes, from IPA.** Every Latin, French, Italian, Spanish and English sound is available. German lacks only **ʏ** (and so ɔʏ). The page sings English, Latin, German, French, Italian, Brazilian Portuguese, Mandarin and Cantonese, and since 2026-12-18 Spanish through the engine's own front end (newer than the engine evaluated here; three accents: Latin American, Rioplatense, Castilian). The rules for the six rule-based languages are 56–392 lines each. |
| Can it make many singers? | **Only a few so far.** There are three calibrated bodies (man, woman, child) and blends between them. Bass and tenor are the same body. A truly new anatomy needs one calibration run per body. |
| Can it do "warmer", "cry", "fry"? | **Yes, by rule.** Each style maps to vocal physiology the engine simulates. All nine styles tested move the sound measurably in the intended direction. See [Expression](#expression-who-turns-sing-it-warmer-into-engine-input). |
| Is it intelligible and natural? | **Unknown. This is the main risk.** No listener test has been run. The author's own logs show Whisper misses **27–37 % of words** in CHIMERA's *spoken* sentences, against 2.7 % on the real speakers. |
| Can we use it? | **Yes.** The core crate is MIT, with three small MIT/Apache dependencies. Tune the Angels is not needed; its JUCE/AGPL terms never touch us. |

**Recommendation:** go to Alan's listening decision. The engineering criteria pass, apart from
singer variety. The decision now rests on how it sounds next to DiffSinger. Do not commit to it
before a word-recognition test.

## How to try it

```bash
scripts/eval/sig247_chimera/serve.sh
```

Open <http://127.0.0.1:8247/web/>. Drop a single-part, single-voice MusicXML or MXL file, or click
one of the four test scores. Choose language, voice and style, then **Render & play**. Every render
stays listed with a player and a WAV download, so you can A/B them. Manual sliders override the
style once ticked, and the "effective controls" panel shows exactly what the engine received.

All the evaluation renders are in `output/sig247_chimera/index.html`. Open it straight from disk.
It holds the listening set, the Straight-mode pitch set, every style and every singer, plus the
custom-prototype listening copy from the Linear issue for comparison.

Code: `scripts/eval/sig247_chimera/` ([README](../../scripts/eval/sig247_chimera/README.md)).
All sound comes from the engine's own song path, the same planner and voice as
`chimera render notes`. Our code reads the score, turns lyrics into IPA syllables and applies the
style rules. It does not synthesise anything itself.

## Criteria from SIG-247

| SIG-247 criterion | Target | Result | Status |
| -- | -- | -- | -- |
| Every written note correct | all | **All 838 measured notes right** (8 listening, 5 Straight, 6 singer renders). One note could not be measured in the low male *Ode* renders (tenor twice, bass, big bass): "lig" in *Heiligtum* has a 111 ms vowel, and voiceless "ç t" fill the rest of the eighth note. Its pitch still arrived within 21 ms. | ✅ |
| Mean absolute pitch error, Straight mode | < 10 cents | **1.11–2.05 cents** (note medians), max 9.1. Frame by frame 3.4–7.5 cents. | ✅ |
| Pitch error with vibrato (as the prototype reported) | — | Note medians 3.8–5.1 cents. Frame by frame 19–22 cents with 35-cent vibrato; the prototype measured 10–12 cents on its own vibrato. | info |
| Vowel onset error | < 20 ms | **Planned onsets: 0 ms.** The engine puts each vowel on the beat and starts onset consonants before it. Pitch reaches the new note **8–28 ms** after the beat (mean); p90 is 49–67 ms. Acoustic vowel onsets were not measured; that needs a phone aligner. | ✅ planned · ⚠ acoustic unmeasured |
| English word recognition | > 90 % | **Not measured.** Speech evidence (above) suggests it would fail today. | ❓ main risk |
| Singer identification | > 90 % | **Not measured.** Man, woman and child should be easy to tell apart. Finer distinctions need new bodies (see [Singers](#singers)). | ❓ |
| Naturalness, sustained vowels, transitions | blind test | **Not run.** The renders are ready in the listening index. | ❓ Alan |
| Faster than real time | > 1× | **3.4×** browser wasm · **5.0×** native (48 kHz, one core). 5.9× / 9.0× at 32 kHz. | ✅ |
| CPU, memory, cost per rendered minute, named hardware | measure | **12 CPU-s per minute** native, 17.5 in wasm (M2 P-core). **14 MB** peak memory native. About **$0.0003–0.0006 per voice-minute** on Cloud Run (estimate). **$0** when rendered in the user's browser. | ✅ |
| Effort to add a singer | measure | Within the blend space: a preset (2 blend weights + range), minutes. A new anatomy: 6 numbers, plus recalibrating the sound targets for that body for clean vowels (a code change and an automated fit). | ⚠ |
| Effort to add a new sound | measure | A vowel: add one row of reference formants, run `chimera calibrate`, rebuild. A consonant: the same, plus noise tuning. Not tried. A new language's letter-to-sound rules took 56 lines for Latin, 75 Italian, 112 Brazilian Portuguese, 126 German and 392 French (irregular spelling, liaison), plus native review. Mandarin needed only the engine's own lexicon loaded; Cantonese took 85 lines of Jyutping-to-IPA rules plus an existing open dictionary (ToJyutping). | ✅ |
| Score and IPA integration | test | Notes + IPA syllables go straight into the engine's song planner: onset, nucleus, coda, melisma and diphthongs. The engine ships a MusicXML-to-notes tool, but it syllabifies with the English dictionary only. Ours (in the page) handles any language through IPA. | ✅ |
| Flag unsupported symbols | test | The engine reports unknown symbols, symbols with no sound yet, and ignored marks. The page lists them on each render. | ✅ |
| Offline throughput | test | Fully offline: no network, no GPU, no model download. One voice per core, so SATB renders as 4 parallel jobs. | ✅ |
| Separate the core from the plugin's JUCE terms | check | We use only the `chimera` core crate (MIT). Tune the Angels source is MIT, but its JUCE binaries are AGPLv3. We use neither. | ✅ |
| English, Latin, German excerpts | render | *O Come, All Ye Faithful* (en), *Adeste Fideles* (la), *Ode an die Freude* and *Stille Nacht* (de); soprano and tenor each. | ✅ |
| Cantonese IPA | later | 37 of 51 symbols today. Tone letters are not needed when the written pitch rules. Missing: ɵ, kʷ, unreleased p̚ t̚ k̚, syllabic ŋ̍. | later |
| Licence and provenance | check | See [Licence and maturity](#licence-and-maturity). No recordings or trained weights. | ✅ |
| Next to DiffSinger, Alan by ear | listen | Not rendered here. Render the same four files from `scripts/eval/sig247_chimera/scores/` in SightSinger. | ❓ Alan |

## Capability ceiling

What the model *could* do and what it does *today*.

| Area | Today | Ceiling and limits |
| -- | -- | -- |
| Pitch | Exact: a parametric glottis follows the score with a 30 ms glide. | No limit for choir repertoire. Ornaments (scoops, falls, trills) are just pitch curves. |
| Vowels | About 30 calibrated vowel targets (English, French front-rounded, Mandarin, Finnish and others). | Any vowel a human tract makes, once its formants are given and calibrated. ʏ and ɵ are not yet calibrated. |
| Consonants | A calibrated table; the planner times onsets before the beat. | Fricative and burst realism depends on noise-source tuning. The author lists it as a known limit, and it is the likely reason speech recognition is weak. |
| Voice source | Breathiness, tension, pressure (loudness), fry, roughness, vibrato, drift. | **No register mechanism**: no modelled chest/head switch, no yodel break. The folds are a parametric pulse, not a self-oscillating two-mass model. Growl is noise plus a constriction; the false folds do not vibrate at f0/2. These cap "real" growl, flips and register colour. |
| Airway | Full branched tract: larynx height, epilarynx, false folds, tongue, lips, velum (nasality). | Twang, cover, nasal and lowered-larynx sounds are physically meaningful, which is why the style rules work. |
| Bodies | Man, woman, child, and continuous blends. | Any size or shape once calibrated. Today only these three are calibrated. |
| Who controls it | Someone must write targets for every gesture. The engine's planner does this for speech and song from syllables. | **The real ceiling is control, not physics.** Natural phrasing, crescendos and onsets need a performance plan. Physics alone does not give it (see below). |

## Expression: who turns "sing it warmer" into engine input?

Three layers, each with a different owner:

```text
request: "sing the second verse warmer, and use a bit of vocal fry at the starts"

1. INTERPRET   words → {style, intensity, where}           owner: chat LLM (or a menu)
               → [{style:"warm", intensity:0.6, scope:verse 2},
                  {style:"fry",  intensity:0.4, scope:phrase starts}]
               ambiguous word ("cry" = Estill quality or sobbing?) → the LLM asks the user

2. MAP         style → physiology                          owner: code, fixed rules from voice science
               k = intensity 0..1
               warm(k) = larynx −0.7k, lip rounding +0.25k, brightness 0.25→0.10, tension 0.55→0.48,
                         breathiness 0.15→0.22, vibrato 35→45 cents
               fry(k)  = at each phrase start: fry 0.85k from 80 ms before the beat to ≤280 ms after,
                         scoop up from −2.5k semitones; on phrase-final notes: fry 0.7k in the last 200 ms
               phrase start = first note, or after a rest, or after a word ending in , ; . : ! ?

3. SOUND       physiology → audio                          owner: the engine's physics
```

Is it rule-based, AI, or research? All three, one per layer:

| Layer | Approach | Status |
| -- | -- | -- |
| Map named styles to physiology | **Rules.** Voice science already names these qualities by what the larynx and tract do (Sundberg on the lowered larynx and the singer's formant; Estill and Complete Vocal Technique on twang, cry, sob and belt). Tune the Angels does the same in its `tuning.rs`. Ours is `web/styles.js`. | **Works now.** It is deterministic and testable. |
| Interpret free wording ("tender", "like a lullaby") | **LLM, structured output only:** it picks from the named styles, an intensity from 0 to 1, and where it applies. It never writes physics numbers. It asks when the word is ambiguous. | **Straightforward.** It is the same pattern as today's chat tools. |
| A specific singer's nuance, natural phrasing, emotion learned from recordings | Fit engine controls to audio: inversion, analysis-by-synthesis, differentiable simulation. CHIMERA's author already hill-climbs parameters against recordings, at small scale. | **Research.** No known recipe turns a recording into articulator trajectories reliably. |

Measured effect of each rule at intensity 0.8, compared with the neutral render. The soprano sang
*Stille Nacht* (German); the tenor sang *O Come* (English).

| Style | Physiology (rule) | Soprano | Tenor | Moves as claimed? |
| -- | -- | -- | -- | -- |
| warm | lower larynx, rounder lips, darker source, laxer folds, slower and wider vibrato | centroid 861→826 Hz, H1−H2 +1.4 dB | centroid 597→544 Hz, ring −2.9 dB | ✅ darker |
| bright | narrow epilarynx (twang), raise larynx, spread lips | ring +5.3 dB, centroid +18 % | ring +6.4 dB, centroid +26 % | ✅ |
| breathy | folds apart, lower pressure, lax | H1−H2 +2.6 dB, centroid −10 % | H1−H2 +3.8 dB, centroid −14 % | ✅ |
| belt | high pressure and tension, raised larynx, open jaw, some twang | centroid +78 %, ring +10.6 dB | centroid +75 %, ring +12.5 dB | ✅ |
| fry | fry at phrase starts and ends, scoop into the first note | phrase-edge pitch 175 cents off (neutral 21) | 158 (neutral 19) | ✅ at the edges only |
| cry (sob) | breathier, rougher, raised larynx, catch before the vowel, scoops, falls at phrase ends | edge pitch 128 cents, aperiodicity 2.2×, subharmonics +5.6 dB | 127 cents, aperiodicity 2.3× | ✅ |
| growl | false-fold constriction, high roughness | aperiodicity 5.7×, subharmonics +10.5 dB | 5×, +8.7 dB | ✅ noise growl only (see ceiling) |
| operatic | lowered larynx + narrow epilarynx (singer's formant), more pressure, 80-cent vibrato | ring +3.8 dB, vibrato up | ring +5.2 dB, vibrato 21→78 cents | ✅ |
| whisper | folds not vibrating | 0 % voiced | 0 % voiced | ✅ |

The numbers prove only that each rule moves the sound the intended way. Whether it *sounds* warm,
crying or fried is for the ear.

## Pitch and timing evidence

| Render | Notes | Right | Mean error | Max | Frame error | Pitch arrival after beat (mean / p90) |
| -- | -- | -- | -- | -- | -- | -- |
| O Come, soprano, Straight | 62 | 62 | 1.17 c | 4.1 | 3.4 c | 18 / 58 ms |
| O Come, tenor, Straight | 62 | 62 | 1.38 c | 7.9 | 3.4 c | 21 / 60 ms |
| Adeste, soprano, Straight | 62 | 62 | 1.11 c | 4.0 | 3.9 c | 18 / 65 ms |
| Ode, soprano, Straight | 30 | 30 | 1.27 c | 4.5 | 3.4 c | 15 / 52 ms |
| Stille Nacht, soprano, Straight | 46 | 46 | 2.05 c | 9.1 | 7.5 c | 8 / 50 ms |
| Listening set (neutral, 35 c vibrato), 8 renders | 400 | 399 measured, all right | 3.8–5.1 c | 21.3 | 19–22 c | 10–26 / 50–67 ms |

Method: YIN pitch (5 ms hop, with octave correction), the median over 25–90 % of each note,
compared with the written pitch (`bench/measure.py`).

## Speed, memory, cost

*O Come* soprano, 51.6 s of audio, one thread on an M2 performance core:

| Build | Sample rate | × real time | CPU-s per rendered minute | Peak memory |
| -- | -- | -- | -- | -- |
| WebAssembly (browser / Node) | 48 kHz | 3.43 | 17.5 | ~110 MB (Node process) |
| Native | 48 kHz | 5.02 | 12.0 | 13.8 MB |
| WebAssembly | 32 kHz | 5.87 | 10.2 | — |
| Native | 32 kHz | 9.01 | 6.7 | 10.5 MB |

- **Cost estimate:** Cloud Run lists about $0.000024 per vCPU-second. Assuming a cloud vCPU is up to 2× slower than an M2 core, that is 12–24 CPU-s, or **$0.0003–0.0006 per voice-minute**; SATB is four voices. This is not measured on Cloud Run.
- **Browser rendering** puts the cost on the user's machine. A 3-minute SATB piece takes about 3.5 minutes on one core, or about 1 minute on four workers.
- The engine oversamples internally (96 kHz inside for 48 kHz out), so 32 kHz output is nearly 2× faster.

## IPA coverage

Engine's own `skipped_ipa` over each language's inventory (`bench/ipa_coverage.mjs`):

| Inventory | Sung as written | Missing |
| -- | -- | -- |
| Latin (ecclesiastical) | 35 / 35 | — |
| German | 50 / 52 | ʏ, ɔʏ (no sound yet). Our German rules use y and ɔɪ instead. |
| French | 37 / 37 | — |
| Italian | 34 / 34 | — |
| Spanish | 30 / 30 | — |
| English (General American) | 44 / 44 | — |
| Portuguese (Brazilian) | 38 / 44 | Nasalised glides j̃ w̃ (mark ignored). In mãe and pão they are sung as plain j w after the nasal vowel. |
| Mandarin (pinyin IPA) | 35 / 35 | — |
| Cantonese | 37 / 51 | ɵ, ɵy (no sound) · kʷ, kʷʰ (ʷ unknown) · p̚ t̚ k̚ (mark ignored, so they would be released) · ŋ̍ (mark ignored) · tone letters (not needed for singing). The page sings ɵ as ø, kʷ as k + w, the final stops released, and 唔 m / 五 ng as ə + nasal. |

The engine has its own letter-to-sound front ends for English (CMUdict + rules), Turkish, Finnish,
Korean, Japanese kana, Russian and Mandarin. Six languages use rules written for this test
(`web/lyrics.js`). **None has had native review.**
- **Latin:** ecclesiastical.
- **German:** vowel length, final devoicing, ich/ach-Laut, glottal stops and ʁ.
- **French** (added 17 Dec): classical sung diction. Mute e is sung when it has its own note; the r is rolled; liaison follows the usual short words and verb endings, plus enchaînement (il‿est → i.lɛ).
- **Italian** (added 17 Dec): unaccented e and o are sung closed; double consonants are long.
- **Brazilian Portuguese** (added 17 Dec): final -e and -o are sung i and u; t and d before i become tʃ and dʒ; the strong r is [x]; l at the end of a syllable is [w].
- **Cantonese** (added 17 Dec): Han characters (traditional or simplified) are read through ToJyutping's dictionary, or the lyric is written in Jyutping; the Jyutping becomes IPA by rule. The table above lists what the engine lacks.

French, Italian and Portuguese turn two vowels in one sung syllable into a diphthong. Mandarin reads
Han characters a phrase at a time through the engine's own lexicon, so a character with two
readings gets the right one (银行 yín háng), and it also reads numbered or marked pinyin. The
engine applies no lexical tone in singing: the written pitch rules. All four languages rendered a
short test song with every note right (1.4–1.5 cents mean), no unsupported symbols, and 26/26
test phrases transcribed as expected. English, Latin and German renders were byte-identical
before and after the change.

Cantonese reads a phrase at a time, the way ToJyutping does: at each character the longest
dictionary entry starting there wins, so 銀行 is ngan4 hong4 and 行走 hang4 zau2. On 157
characters of test text it chose the same reading as ToJyutping every time. All 2,245 Jyutping
syllables in the dictionary convert to IPA the engine sings without warnings. A traditional
nursery rhyme (月光光) rendered 31/31 notes right (2.1 cents mean), with no unsupported symbols.
The tone number is not sung, as with Mandarin: the written melody sets the pitch. In Cantopop that
melody is normally written to fit the tones anyway.

Two fallbacks for lyrics that don't give a note exactly one vowel apply to every rule-based
language:
- **A note with no vowel at the start of a word** (j-e, ch-œur): its consonants start the next syllable, which is held over both notes.
- **Two full vowels on one note:** sung as one of the engine's diphthongs when the second vowel is on the same side of the mouth (ciao → tʃaʊ, a+e → aɪ, o+e → oi). Other pairs keep the first vowel, with a warning.

Neither fallback changed the English, Latin, German, French, Italian, Portuguese or Mandarin test
renders.

## Singers

| Voice | Body | Notes right (*Ode*) |
| -- | -- | -- |
| Soprano | woman | 30 / 30 |
| Alto | 85 % woman | 30 / 30 |
| Tenor | man | 29 / 29 measured |
| Bass | man (same as tenor) | 29 / 29 measured |
| Child | child | 30 / 30 |
| "Big bass" (experiment) | man × 1.1 size, longer pharynx, 1.2× fold length | 29 / 29 measured |

The engine calibrates every vowel and consonant target separately for each of its three bodies,
then blends them. "Big bass" scales the male body without recalibrating. It still sings every note,
but its vowels have not been checked against bass formant data. A real bass, a mezzo or a boy
treble needs a fourth calibrated body: a small code change, plus the engine's automated fit, plus
listening.

## Licence and maturity

| Item | Licence / source | Note |
| -- | -- | -- |
| CHIMERA core (`chimera` crate) | MIT | Dependencies: libm, serde, smallvec (MIT/Apache-2.0). Pin to a commit. |
| CMUdict (English) | BSD-style | Bundled by the engine. Licence copied to `web/CMUDICT-LICENSE.txt`. |
| Mandarin lexicon (pinyin-data, phrase-pinyin-data) | MIT | Bundled by the engine, built from Unihan readings without CC-CEDICT. Licence copied to `web/MANDARIN-PINYIN-LICENSE.txt`. |
| Cantonese dictionary (ToJyutping 3.2.0, CanCLID) | BSD-2-Clause | Already a dependency of this repo (requirements.txt). Exported by `build_cantonese_dict.py` to `web/cantonese.txt.gz`. Licence copied to `web/CANTONESE-JYUTPING-LICENSE.txt`. The package does not say where its dictionary data came from: check before any product use. |
| Vowel and consonant targets | Published formant means (Hillenbrand et al. 1995; Zee & Lee 2001; Finnish studies) | Facts, not recordings. No trained weights anywhere. |
| Tune the Angels | Source MIT · JUCE binaries AGPLv3 | Not used. Its style rules are worth reading for ideas, with attribution. |
| Project maturity | Started 5 Nov 2026; 506 commits: 349 from one author, 40 from the project's agent bot, the rest from a few contributors | Very young and fast-moving. Expect API churn. Vendor a pinned copy, and plan to maintain a fork. |

## Risks

1. **Intelligibility and naturalness.** This is the deciding risk. Consonants are the weak point in the author's own speech tests.
2. **Singer variety.** Today there are three calibrated bodies. Every new voice type needs calibration work.
3. **No register model.** Chest/head colour, flips and true growl are beyond the current glottis.
4. **A single maintainer and a brand-new codebase.**
5. **Our Latin and German rules are unreviewed.** German ʏ, and Cantonese ɵ and unreleased stops, are not yet available.

## Proposed next steps (not started; each needs approval)

1. **Alan listens.** Use `output/sig247_chimera/index.html` and the page. Render the same four scores in SightSinger with DiffSinger, and compare them with the custom-prototype copy.
2. **If that is a "maybe": a word-recognition proxy.** Run Whisper on dry solos (CHIMERA vs DiffSinger), then a small blind listener test against the > 90 % target.
3. **Calibrate ʏ and ɵ.** Add formant references and run `chimera calibrate`, for German and later Cantonese.
4. **Calibrate a fourth body for bass and alto** before any singer-identification test.

## Test notes

- **A bench bug found and fixed while writing this report.** The bench runner's `shift` dropped the first render option (`lang=`), so the first batch of Latin and German renders was sung with the English rules. That batch also produced two false findings: misses on the fast notes of *Stille Nacht* (English consonant clusters, not the pitch glide), and "big bass loses a note" (the German "lig" is unmeasurable in every low male render, so it is a measuring limit, not the anatomy). The runner is fixed, and every number above comes from the corrected re-render.
- The test scores (`scores/`) come from the SIG-247 attachment (O Come / Adeste) or were written for this test (*Ode*, *Stille Nacht*). All are public domain.
- The token budget for this evaluation session was not tracked.
