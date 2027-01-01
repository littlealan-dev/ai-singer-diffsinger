//! SIG-247 evaluation wrapper: render a prepared solo score offline with the CHIMERA engine.
//!
//! This is the engine's own `chimera render notes` path (plan_song per phrase, then HumanVoice
//! rendering in 128-sample blocks), exposed to JavaScript as an import-free wasm module so the
//! drag-and-drop page and the Node bench run exactly the same code. It adds only what a host has to
//! own anyway:
//!   - notes timed in seconds (bpm 60, so one beat is one second): tempo maps stay in the host;
//!   - phrases scheduled just in time (the gesture score holds 16 384 gestures);
//!   - style hooks: a voice-wide source patch, timed source automation (`events`), articulator
//!     offsets applied to every planned gesture (`articOffsets`), held articulators the planner
//!     never sets (`articHold`), and extra gestures (`gestures`).
//!
//! JSON calls: `sw_call(ptr, len)` with `{"fn": ..., ...}`; the result is read with
//! `sw_result_ptr`/`sw_result_len`. `sw_render(n)` renders the next n samples of the prepared song.

use chimera::anatomy::human::{ArticKey, BodyMix, NEUTRAL};
use chimera::control::articulators::ARTIC_SPECS;
use chimera::control::score::{ControlKey, Gesture, Targets};
use chimera::phonetics::english::EnglishG2P;
use chimera::phonetics::inventory::phoneme;
use chimera::phonetics::mandarin::MandarinLexicon;
use chimera::phonetics::planner::{expand, is_vowel};
use chimera::phonetics::sing::{SongOptions, SungNote, midi_to_hz, plan_song};
use chimera::phonetics::spanish::{SpanishG2P, dialect_preset};
use chimera::phonetics::syllables::{Lang, lyrics_in};
use chimera::phonetics::{Segment, Syllable, ipa};
use chimera::voice::human_voice::{HumanVoice, SourcePatch, oversample_for};
use serde::Deserialize;
use serde_json::{Value, json};
use std::cell::RefCell;
use std::collections::BTreeMap;

mod final_t;
mod nasal_gr;
mod english_fv;
mod english_th;
mod english_vowels;
mod nasal_h;
mod cantonese;

const BLOCK: usize = 128;
/// a phrase is scheduled this long before its first gesture is due (s)
const SCHEDULE_AHEAD: f64 = 1.5;

#[derive(Deserialize)]
struct NoteIn {
    t: f64,
    dur: f64,
    midi: f64,
    syl: Syllable,
}

#[derive(Deserialize)]
struct EventIn {
    t: f64,
    #[serde(default)]
    source: SourcePatch,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct SongIn {
    #[serde(default)]
    language: String,
    #[serde(default)]
    combined_singer: bool,
    #[serde(default)]
    vowel_rounding: Option<f64>,
    #[serde(default = "default_fs")]
    sample_rate: f64,
    #[serde(default)]
    body: BodyMix,
    #[serde(default = "default_vibrato")]
    vibrato: f64,
    #[serde(default)]
    source: SourcePatch,
    #[serde(default)]
    artic_offsets: BTreeMap<String, f64>,
    #[serde(default)]
    artic_hold: BTreeMap<String, f64>,
    notes: Vec<NoteIn>,
    #[serde(default)]
    events: Vec<EventIn>,
    #[serde(default)]
    gestures: Vec<Gesture>,
    #[serde(default = "default_tail")]
    tail: f64,
    /// anatomy overrides on top of the body blend (a new singer by parameters): scale, pharynx,
    /// tongueRadius, lipWidth, foldLength, openPhase. Vowel targets stay the blend's calibration.
    #[serde(default)]
    body_shape: BTreeMap<String, f64>,
}

fn default_fs() -> f64 {
    48000.0
}
fn default_vibrato() -> f64 {
    35.0
}
fn default_tail() -> f64 {
    0.5
}

struct Phrase {
    at: f64,
    gestures: Vec<Gesture>,
}

struct Prepared {
    voice: HumanVoice,
    frication: english_fv::Frication,
    fs: f64,
    phrases: Vec<Phrase>,
    next_phrase: usize,
    events: Vec<(f64, SourcePatch)>,
    next_event: usize,
    total: usize,
    done: usize,
    buf: Vec<f32>,
}

#[derive(Default)]
struct State {
    result: Vec<u8>,
    g2p: EnglishG2P,
    zh: MandarinLexicon,
    song: Option<Prepared>,
}

thread_local! {
    static STATE: RefCell<State> = RefCell::new(State::default());
}

type Res = Result<Value, String>;

fn arg<T: serde::de::DeserializeOwned>(req: &Value, key: &str) -> Result<T, String> {
    serde_json::from_value(req.get(key).cloned().unwrap_or(Value::Null)).map_err(|e| format!("{key}: {e}"))
}

fn artic_key(name: &str) -> Result<ArticKey, String> {
    ArticKey::from_name(name).ok_or_else(|| format!("unknown articulator {name}; one of {:?}", ArticKey::NAMES))
}

fn clamp_artic(k: ArticKey, x: f64) -> f64 {
    let s = ARTIC_SPECS[k.index()];
    x.clamp(s.min, s.max)
}

/// One sung syllable from IPA text ("ˈdɔ", "mi", "num"): onset consonants, the first vowel (with a
/// following vowel merged when the pair is a diphthong the engine knows), coda consonants.
fn ipa_syllable(text: &str, body: BodyMix) -> Result<(Syllable, Vec<String>), String> {
    let segs: Vec<Segment> = ipa::tokenize_ipa(text).into_iter().filter(|s| s.ipa != "_").collect();
    let mut notes = Vec::new();
    let mut onset = Vec::new();
    let mut nucleus: Option<Segment> = None;
    let mut coda = Vec::new();
    for s in segs {
        let v = is_vowel(&s.ipa, body);
        match (&mut nucleus, v) {
            (None, false) => onset.push(s),
            (None, true) => nucleus = Some(s),
            (Some(n), true) if coda.is_empty() => {
                let joined = format!("{}{}", n.ipa, s.ipa);
                if expand(&joined).is_some() {
                    n.ipa = joined;
                } else {
                    notes.push(format!("{text}: second vowel {} dropped (not a diphthong the engine knows)", s.ipa));
                }
            }
            (Some(_), true) => notes.push(format!("{text}: vowel {} after the coda dropped", s.ipa)),
            (Some(_), false) => coda.push(s),
        }
    }
    let nucleus = nucleus.ok_or_else(|| format!("{text}: no vowel"))?;
    Ok((Syllable { text: text.to_string(), onset, nucleus, coda, ..Default::default() }, notes))
}

fn prepare(st: &mut State, req: &Value) -> Res {
    let song: SongIn = arg(req, "song")?;
    if song.notes.is_empty() {
        return Err("no notes".into());
    }
    let fs = song.sample_rate;
    let body = song.body;
    let mut anatomy = body.body();
    for (k, v) in &song.body_shape {
        match k.as_str() {
            "scale" => anatomy.scale = *v,
            "pharynx" => anatomy.pharynx = *v,
            "tongueRadius" => anatomy.tongue_radius = *v,
            "lipWidth" => anatomy.lip_width = *v,
            "foldLength" => anatomy.fold_length = *v,
            "openPhase" => anatomy.open_phase = *v,
            _ => return Err(format!("bodyShape: unknown {k}")),
        }
    }
    let mut voice = HumanVoice::new(fs, anatomy, oversample_for(fs));
    // as `render notes` starts its voice, then the style's voice-wide patch
    voice.set_source(&SourcePatch { f0: Some(midi_to_hz(song.notes[0].midi)), voiced: Some(true), pressure: Some(9.0), tension: Some(0.55), ..Default::default() });
    voice.set_source(&song.source);

    let offsets: Vec<(ArticKey, f64)> = song.artic_offsets.iter().map(|(k, v)| Ok((artic_key(k)?, *v))).collect::<Result<_, String>>()?;
    let holds: Vec<(ArticKey, f64)> = song.artic_hold.iter().map(|(k, v)| Ok((artic_key(k)?, *v))).collect::<Result<_, String>>()?;
    if holds.iter().any(|(k, v)| *v != clamp_artic(*k, *v)) {
        return Err("held target exceeds its range".into());
    }
    let shift = |g: &mut Gesture| {
        for (k, off) in &offsets {
            let key = ControlKey::Artic(*k);
            if let Some(x) = g.targets.get(key) {
                g.targets.set(key, clamp_artic(*k, x + off));
            }
        }
    };

    // Inspect the raw targets before applying offsets. Never silently clip a user edit.
    for (key, off) in &offsets {
        if holds.iter().any(|(held, _)| held == key) {
            return Err("cannot offset a held target".into());
        }
        let x = NEUTRAL.get(*key) + off;
        if x != clamp_artic(*key, x) {
            return Err("offset exceeds the resting range".into());
        }
    }
    let style = if !holds.is_empty() || !offsets.is_empty() {
        let mut t = Targets::default();
        for (k, off) in &offsets {
            t.set(ControlKey::Artic(*k), clamp_artic(*k, NEUTRAL.get(*k) + off));
        }
        for (k, v) in &holds {
            t.set(ControlKey::Artic(*k), clamp_artic(*k, *v));
        }
        Some(Gesture::new(0.0, f64::INFINITY, 0.05, 0.2, 1.0, t).label("style"))
    } else { None };
    // The worker owns these English transitions. Respect direct gesture
    // automation and explicit velum controls from other wrapper callers.
    let adapt_t = song.language == "en" && song.gestures.is_empty()
        && !song.artic_hold.contains_key("velum") && !song.artic_offsets.contains_key("velum");
    // Leave explicit articulation in the caller's hands. The combined bass
    // uses calibrated throat and lip offsets alongside pronunciation corrections.
    let adapt_english = adapt_t && song.artic_offsets.is_empty()
        && song.artic_hold.is_empty() && song.body_shape.is_empty();
    let profile_offsets = song.combined_singer && song.artic_hold.is_empty()
        && song.artic_offsets.keys().all(|k| matches!(k.as_str(), "larynx" | "lipProt"));
    let adapt_combined = adapt_t && profile_offsets;
    let mut matched = vec![false; offsets.len()];
    let mut count = 0usize;
    let mut earliest = f64::INFINITY;
    // phrases: notes that touch (no rest between them)
    let mut groups: Vec<Vec<&NoteIn>> = Vec::new();
    for n in &song.notes {
        match groups.last_mut() {
            Some(g) if n.t <= g.last().map_or(0.0, |p| p.t + p.dur) + 1e-3 => g.push(n),
            _ => groups.push(vec![n]),
        }
    }
    let mut phrases = Vec::new();
    let mut segments = Vec::new();
    let mut end = 0.0f64;
    let mut skipped = ipa::SkippedIpa::default();
    let mut all_ipa = String::new();
    let mut frication = english_fv::Frication::new(&voice);
    for g in &groups {
        let notes: Vec<SungNote> = g.iter().map(|n| SungNote { midi: n.midi, beats: n.dur, syl: n.syl.clone() }).collect();
        for n in g {
            for s in n.syl.onset.iter().chain(std::iter::once(&n.syl.nucleus)).chain(n.syl.coda.iter()) {
                // a vowel the planner knows (calibrated, or a diphthong it expands) is sung as
                // written, even when its key carries a mark the IPA reader would not take (Mandarin
                // u̠ aʊ̠ are calibrated under the retraction mark)
                if is_vowel(&s.ipa, body) {
                    continue;
                }
                if phoneme(&s.ipa, body).is_none() {
                    all_ipa.push_str(&s.ipa);
                    all_ipa.push(' ');
                }
            }
        }
        let plan = plan_song(&notes, &SongOptions { body, bpm: 60.0, t0: g[0].t, vibrato: song.vibrato });
        let mut gestures = plan.gestures;
        if gestures.len() + 1 > 16_384 {
            return Err("phrase exceeds gesture capacity".into());
        }
        for gesture in &gestures {
            for (i, (key, delta)) in offsets.iter().enumerate() {
                if let Some(value) = gesture.targets.get(ControlKey::Artic(*key)) {
                    matched[i] = true;
                    if value + delta != clamp_artic(*key, value + delta) {
                        return Err("offset exceeds a planned target range".into());
                    }
                }
            }
        }
        gestures.iter_mut().for_each(&shift);
        if song.combined_singer && song.language == "de" && song.gestures.is_empty() {
            nasal_h::adapt(g, &plan.segments, &mut gestures);
        }
        if adapt_t {
            final_t::adapt(g, &plan.segments, &mut gestures, &mut voice, style);
            if gestures.len() + 1 > 16_384 {
                return Err("phrase exceeds gesture capacity".into());
            }
        }
        if song.language == "yue" && song.gestures.is_empty() && holds.is_empty() {
            // The combined bass uses throat and lip offsets, independent of /t/ → /l/.
            if offsets.is_empty() || profile_offsets {
                cantonese::link_t_l(g, &mut gestures);
            }
            if offsets.is_empty() {
                frication.cantonese(&plan.segments, body, g);
                cantonese::adapt(&mut gestures, body);
            }
        }
        if adapt_english || adapt_combined {
            nasal_gr::adapt(&plan.segments, &mut gestures, body);
            if song.combined_singer {
                english_th::adapt(&mut gestures, body);
                english_vowels::adapt(&plan.segments, &mut gestures, body);
            }
            frication.plan(&plan.segments, &mut gestures, body, end);
        }
        if let Some(amount) = song.vowel_rounding.filter(|a| *a > 0.0) {
            // Round spread vowels only. Preserve timing, jaw and tongue.
            let width = artic_key("lipWidth")?;
            let proj = artic_key("lipProt")?;
            for seg in plan.segments.iter().filter(|s| s.kind == "vowel") {
                let Some(v) = chimera::phonetics::planner::vowel_artic(&seg.ipa, body) else { continue };
                let Some(w) = v.get(width).filter(|w| *w >= 0.45) else { continue };
                let dur = seg.t1 - seg.t0;
                let edge = (dur * 0.25).min(0.084);
                let mut targets = Targets::default();
                for (key, val) in [(width, w * 0.21), (proj, (v.get(proj).unwrap_or(0.) + 0.87).min(1.35))] {
                    let value = val + offsets.iter().find(|(k,_)| *k == key).map_or(0., |(_,d)| *d);
                    if clamp_artic(key, value) != value { return Err("rounding exceeds articulation range".into()); }
                    targets.set(ControlKey::Artic(key), value);
                }
                gestures.push(Gesture::new(seg.t0+edge, seg.t1-edge, edge, edge,
                    amount*(dur/0.36).min(1.), targets).label("round"));
            }
            if gestures.len() + 1 > 16_384 { return Err("phrase exceeds gesture capacity".into()); }
        }
        count += gestures.len();
        if count > 200_000 { return Err("gesture budget exceeded".into()); }
        let first = gestures.iter().map(|x| x.t0 - x.ramp_in).fold(f64::INFINITY, f64::min);
        earliest = earliest.min(first);
        for s in &plan.segments {
            segments.push(json!({ "ipa": s.ipa, "t0": s.t0, "t1": s.t1, "kind": s.kind, "stress": s.stress }));
        }
        end = end.max(plan.end);
        phrases.push(Phrase { at: first.min(g[0].t), gestures });
    }
    if matched.contains(&false) { return Err("offset has no matching target".into()); }
    let sk = ipa::skipped_ipa(&all_ipa);
    skipped.unknown = sk.unknown;
    skipped.no_sound = sk.no_sound;
    skipped.ignored_marks = sk.ignored_marks;

    // style gestures: held articulators and the offsets' resting posture over the whole song,
    // plus whatever the host adds
    let mut extra: Vec<Gesture> = song.gestures.clone();
    extra.iter_mut().for_each(&shift);
    if let Some(mut g) = style {
        g.t1 = end + song.tail;
        extra.push(g);
    }
    if !extra.is_empty() {
        phrases.push(Phrase { at: 0.0, gestures: extra });
    }
    phrases.sort_by(|a, b| a.at.total_cmp(&b.at));

    let mut events: Vec<(f64, SourcePatch)> = song.events.into_iter().map(|e| (e.t, e.source)).collect();
    events.sort_by(|a, b| a.0.total_cmp(&b.0));
    let total = ((end + song.tail) * fs).round() as usize;
    let n_phrases = groups.len();
    st.song = Some(Prepared { voice, frication, fs, phrases, next_phrase: 0, events, next_event: 0, total, done: 0, buf: vec![0.0; 1 << 16] });
    Ok(json!({
        "samples": total, "earliest": earliest, "gestures": count,
        "sampleRate": fs,
        "seconds": total as f64 / fs,
        "phrases": n_phrases,
        "segments": segments,
        "skipped": { "unknown": skipped.unknown, "noSound": skipped.no_sound, "ignoredMarks": skipped.ignored_marks },
    }))
}

fn dispatch(st: &mut State, req: &Value) -> Res {
    let name = req.get("fn").and_then(Value::as_str).ok_or("missing fn")?;
    match name {
        "articulators" => {
            let mut fields = serde_json::Map::new();
            for (i, name) in ArticKey::NAMES.iter().enumerate() {
                let spec = ARTIC_SPECS[i];
                fields.insert((*name).into(), json!({
                    "min": spec.min, "max": spec.max, "neutral": NEUTRAL.get(artic_key(name)?)
                }));
            }
            Ok(Value::Object(fields))
        }
        "version" => Ok(json!({ "englishFinalT": 1, "wrapper": env!("CARGO_PKG_VERSION"), "engineRev": "ee2eb0281ac72d1f1dda711ede810908f28b05dc" })),
        "loadDict" => {
            st.g2p.load_dict(&arg::<String>(req, "text")?);
            Ok(json!(true))
        }
        // the Mandarin lexicon the engine ships ("字<TAB>zhong1", "银行<TAB>yin2 hang2"): without it
        // Han characters are skipped (pinyin with tones reads without it)
        "loadMandarin" => {
            st.zh.load(&arg::<String>(req, "text")?);
            Ok(json!(st.zh.is_loaded()))
        }
        // lyrics through the engine's own front ends (English CMUdict + rules, Turkish, Spanish,
        // Finnish; pinyin, Han characters, Korean, Russian and kana by script). Spanish reads words
        // with its own G2P in a dialect preset (`dialect`: neutro, the default; rioplatense; castellano),
        // as the engine's own wasm does.
        "lyrics" => {
            let text: String = arg(req, "text")?;
            let lang: Lang = arg::<Option<Lang>>(req, "lang")?.unwrap_or_default();
            let syls = if lang == Lang::Es {
                let mut es = SpanishG2P::new();
                if let Some(name) = arg::<Option<String>>(req, "dialect")? {
                    es.set_dialect(dialect_preset(&name).ok_or_else(|| format!("unknown Spanish dialect {name:?} (neutro, rioplatense, castellano)"))?);
                }
                lyrics_in(&text, &es, &st.zh, lang)
            } else {
                lyrics_in(&text, &st.g2p, &st.zh, lang)
            };
            serde_json::to_value(syls).map_err(|e| e.to_string())
        }
        "sungCodaDuration" => {
            let body: BodyMix = arg::<Option<BodyMix>>(req, "body")?.unwrap_or_default();
            let ipa: String = arg(req, "ipa")?;
            let phone = phoneme(&ipa, body).ok_or_else(|| format!("unknown consonant {ipa}"))?;
            // Match the pinned plan_song coda scale before its short-note fitting pass.
            Ok(json!(phone.dur * 0.8))
        }
        "ipaSyllable" => {
            let body: BodyMix = arg::<Option<BodyMix>>(req, "body")?.unwrap_or_default();
            let (syl, notes) = ipa_syllable(&arg::<String>(req, "text")?, body)?;
            Ok(json!({ "syl": syl, "notes": notes }))
        }
        "skipped" => serde_json::to_value(ipa::skipped_ipa(&arg::<String>(req, "text")?)).map_err(|e| e.to_string()),
        "known" => Ok(json!({ "symbols": ipa::known_ipa_symbols() })),
        "prepare" => prepare(st, req),
        _ => Err(format!("unknown fn {name}")),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn sw_alloc(n: usize) -> *mut u8 {
    let mut v = vec![0u8; n.max(1)];
    let p = v.as_mut_ptr();
    std::mem::forget(v);
    p
}

/// # Safety
/// `p` must come from `sw_alloc(n)`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sw_free(p: *mut u8, n: usize) {
    drop(unsafe { Vec::from_raw_parts(p, n.max(1), n.max(1)) });
}

/// # Safety
/// `ptr..ptr+len` must be readable.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sw_call(ptr: *const u8, len: usize) -> u32 {
    let bytes = unsafe { core::slice::from_raw_parts(ptr, len) };
    STATE.with(|s| {
        let mut st = s.borrow_mut();
        let out = match serde_json::from_slice::<Value>(bytes) {
            Err(e) => Err(format!("bad request: {e}")),
            Ok(req) => dispatch(&mut st, &req),
        };
        let (code, v) = match out {
            Ok(v) => (0, v),
            Err(e) => (1, json!({ "error": e })),
        };
        st.result = serde_json::to_vec(&v).unwrap_or_else(|_| b"{\"error\":\"unserialisable\"}".to_vec());
        code
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn sw_result_ptr() -> *const u8 {
    STATE.with(|s| s.borrow().result.as_ptr())
}

#[unsafe(no_mangle)]
pub extern "C" fn sw_result_len() -> usize {
    STATE.with(|s| s.borrow().result.len())
}

/// Render up to `n` (≤ 65 536) more samples of the prepared song. Returns the buffer's address;
/// `sw_rendered()` says how many were written (0 when the song is done).
#[unsafe(no_mangle)]
pub extern "C" fn sw_render(n: usize) -> *const f32 {
    STATE.with(|s| {
        let mut st = s.borrow_mut();
        let Some(p) = st.song.as_mut() else { return core::ptr::null() };
        let n = n.min(p.buf.len()).min(p.total - p.done);
        let mut i = 0;
        while i < n {
            let t = p.done as f64 / p.fs;
            while p.next_phrase < p.phrases.len() && p.phrases[p.next_phrase].at <= t + SCHEDULE_AHEAD {
                p.voice.schedule(&p.phrases[p.next_phrase].gestures);
                p.next_phrase += 1;
            }
            while p.next_event < p.events.len() && p.events[p.next_event].0 <= t {
                p.voice.set_source(&p.events[p.next_event].1);
                p.next_event += 1;
            }
            let m = BLOCK.min(n - i);
            p.frication.update(&mut p.voice, (p.done as f64 + 0.5 * m as f64) / p.fs);
            p.voice.render(&mut p.buf[i..i + m]);
            i += m;
            p.done += m;
        }
        LAST.with(|l| *l.borrow_mut() = n);
        p.buf.as_ptr()
    })
}

thread_local! {
    static LAST: RefCell<usize> = const { RefCell::new(0) };
}

#[unsafe(no_mangle)]
pub extern "C" fn sw_rendered() -> usize {
    LAST.with(|l| *l.borrow())
}
