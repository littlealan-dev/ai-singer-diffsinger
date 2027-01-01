//! English phrase-initial labiodentals. All time comes from the fitted plan.
//! The body-specific lip opening and voiced/voiceless targets stay native.
//! Constriction gain controls CHIMERA's own turbulent source before synthesis.
use chimera::anatomy::human::{ArticKey, BodyMix};
use chimera::control::score::{ControlKey, Gesture};
use chimera::phonetics::PlannedSegment;
use chimera::voice::human_voice::HumanVoice;

#[derive(Clone, Copy)]
struct Window {
    start: f64,
    end: f64,
    peak: f64,
    aspiration: f64,
}
pub(super) struct Frication {
    initial: f64,
    glottis: f64,
    windows: Vec<Window>,
    next: usize,
}
fn smooth(x: f64) -> f64 {
    let x = x.clamp(0., 1.);
    x * x * (3. - 2. * x)
}
impl Frication {
    pub(super) fn new(voice: &HumanVoice) -> Self {
        Self {
            initial: voice.airway.noise_gain.constriction,
            glottis: voice.airway.noise_gain.glottis,
            windows: Vec::new(),
            next: 0,
        }
    }

    pub(super) fn plan(
        &mut self,
        ss: &[PlannedSegment],
        gs: &mut [Gesture],
        body: BodyMix,
        mut prior_end: f64,
    ) {
        if body.child != 0.0 || !matches!(body.female, 0.0 | 1.0) {
            return;
        }
        // A phrase begins with its own breath. Avoid an all-pairs scan on long scores.
        let mut cursor = 0;
        for pair in ss.windows(2) {
            let (s, v) = (&pair[0], &pair[1]);
            let available = s.t0 - prior_end;
            prior_end = s.t1;
            let d = s.t1 - s.t0;
            if !matches!(s.ipa.as_str(), "f" | "v")
                || s.kind != "fricative"
                || v.kind != "vowel"
                || (s.t1 - v.t0).abs() > 1e-6
                || d <= 0.0
                || available <= 0.0
            {
                continue;
            }
            let Some(pos) = gs[cursor..].iter().position(|g| {
                g.label_str() == s.ipa
                    && (g.t1 - s.t1).abs() < 1e-6
                    && g.targets.get(ArticKey::Labiodental) == Some(1.0)
            }) else {
                continue;
            };
            let lip = cursor + pos;
            // Planner appends the corresponding laryngeal command after the oral
            // gesture, then the phrase breath. Do nothing on an unfamiliar layout.
            let is_f = s.ipa == "f";
            let source = if is_f {
                "voiceless"
            } else {
                "voiced frication"
            };
            let mut fold = None;
            let mut breath = None;
            for (i, g) in gs.iter().enumerate().skip(lip + 1) {
                if g.label_str() == "breath" {
                    if (g.t0 - s.t0).abs() < 1e-6 && g.targets.has(ControlKey::BREATH) {
                        breath = Some(i);
                    }
                    break;
                }
                if g.label_str() == source
                    && g.t0 <= s.t0
                    && g.t1 >= s.t1 - 1e-6
                    && g.targets.has(ControlKey::ABDUCTION)
                {
                    fold = Some(i);
                }
            }
            cursor = lip + 1;
            let (Some(fold), Some(breath)) = (fold, breath) else {
                continue;
            };
            let extra = 0.65 * d;
            let lead = (0.25 * d).min(gs[lip].ramp_in * 0.75);
            // Use only free lead-in. A short gap never takes time from prior material.
            let start = |i: usize| gs[i].t0 - gs[i].ramp_in - extra;
            if (start(lip) - lead).min(start(fold)).min(start(breath)) < s.t0 - available {
                continue;
            }
            gs[lip].t0 -= lead + extra;
            gs[lip].strength *= 4.0;
            gs[fold].t0 -= extra;
            gs[breath].t0 -= extra;
            // Empirical source multipliers from paired listening. They do not
            // scale the rendered sample or apply to the following vowel.
            let peak = match (body.female == 1., is_f) {
                (true, true) => 4.6,
                (false, true) => 3.25,
                (true, false) => 5.0,
                (false, false) => 4.0,
            };
            self.windows.push(Window {
                start: s.t0 - extra,
                end: s.t1,
                peak,
                aspiration: 1.,
            });
            cursor = breath + 1;
        }
    }

    // Cantonese /f/ and aspirated /kʷ/ use different airway noise sources.
    // Both windows come from the fitted plan and end before the vowel.
    pub(super) fn cantonese(
        &mut self,
        ss: &[PlannedSegment],
        body: BodyMix,
        notes: &[&crate::NoteIn],
    ) {
        for (i, s) in ss.iter().enumerate() {
            // k + rounded medial occurs in both gw and kw. Tie the release
            // to the fitted syllable and check the original stop's aspiration.
            if s.ipa == "k" && s.kind == "stop" {
                let Some(m) = ss
                    .get(i + 1)
                    .filter(|m| m.ipa == "u̠" && (m.t0 - s.t1).abs() < 1e-6)
                else {
                    continue;
                };
                let at = notes.partition_point(|n| n.t < m.t1 - 1e-6);
                let Some(n) = notes.get(at).filter(|n| (n.t - m.t1).abs() < 1e-6) else {
                    continue;
                };
                let Some(k) = n
                    .syl
                    .onset
                    .first()
                    .filter(|k| k.ipa == "k" && k.aspirated == Some(true))
                else {
                    continue;
                };
                let Some(vot) = k.vot.filter(|v| *v > 0.) else {
                    continue;
                };
                // The planner scales the on-glide and aspiration together on
                // short notes. Stop boosting before its voiced portion.
                // MEDIAL_GLIDE in the pinned CHIMERA sing.rs, also used by lyrics.mjs.
                const MEDIAL: f64 = 0.050;
                const KW_PEAK: f64 = 7.0;
                let span = (m.t1 - m.t0) * vot / (MEDIAL + vot);
                let lead = (span * 0.28).min((s.t1 - s.t0) * 0.5);
                if span > 0. && lead > 0. {
                    self.windows.push(Window {
                        start: s.t1 - lead,
                        end: s.t1 + span,
                        peak: KW_PEAK,
                        aspiration: KW_PEAK,
                    });
                }
            }
            if s.ipa == "f" && s.kind == "fricative" && s.t1 > s.t0 {
                self.windows.push(Window {
                    start: s.t0,
                    end: s.t1,
                    peak: 3.25 + 1.35 * body.female,
                    aspiration: 1.,
                });
            }
        }
    }

    pub(super) fn update(&mut self, voice: &mut HumanVoice, t: f64) {
        if self.next == self.windows.len() {
            return;
        }
        while self.next < self.windows.len() && self.windows[self.next].end <= t {
            voice.airway.noise_gain.constriction = self.initial;
            voice.airway.noise_gain.glottis = self.glottis;
            self.next += 1;
        }
        if let Some(w) = self.windows.get(self.next).filter(|w| w.start <= t) {
            let u = (t - w.start) / (w.end - w.start);
            let envelope = smooth(u / 0.29) * smooth((1. - u) / 0.33);
            let gain = 1. + (w.peak - 1.) * envelope;
            voice.airway.noise_gain.glottis = self.glottis * (1. + (w.aspiration - 1.) * envelope);
            voice.airway.noise_gain.constriction = self.initial * gain;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Prepared, State, prepare};
    use serde_json::{Value, json};
    fn plan(
        ipa: &str,
        body: BodyMix,
        lang: &str,
        t: f64,
        dur: f64,
        mode: &str,
    ) -> (Value, Prepared) {
        let mut song = json!({"language":lang,"body":body,"notes":[{"t":t,"dur":dur,"midi":64,"syl":{"text":"test","onset":[{"ipa":ipa}],"nucleus":{"ipa":"o"},"coda":[],"wordEnd":true}}]});
        match mode{
   "manual"=>song["articOffsets"]=json!({"labiodental":0.0}),
   "held"=>song["articHold"]=json!({"jaw":0.7}),
   "interior"=>song["notes"].as_array_mut().unwrap().insert(0,json!({"t":0.15,"dur":t-0.15,"midi":62,"syl":{"text":"test","onset":[],"nucleus":{"ipa":"a"},"coda":[{"ipa":"m"}],"wordEnd":true}})),
   "second"=>{let mut note=song["notes"][0].clone();note["t"]=json!(t+dur+0.7);song["notes"].as_array_mut().unwrap().push(note);},
   _=>{}
  }
        let mut st = State::default();
        let info = prepare(&mut st, &json!({"song":song})).unwrap();
        (info, st.song.unwrap())
    }
    #[test]
    fn controls_and_short_gaps_are_untouched() {
        for (ipa, body, lang, t, mode) in [
            ("f", BodyMix::FEMALE, "de", 0.4, ""),
            ("v", BodyMix::CHILD, "en", 0.4, ""),
            (
                "f",
                BodyMix {
                    female: 0.4,
                    child: 0.0,
                },
                "en",
                0.4,
                "",
            ),
            ("f", BodyMix::MALE, "en", 0.4, "manual"),
            ("v", BodyMix::MALE, "en", 0.4, "held"),
            ("f", BodyMix::FEMALE, "en", 0.4, "interior"),
            ("f", BodyMix::MALE, "en", 0.15, ""),
            ("s", BodyMix::MALE, "en", 0.4, ""),
            ("θ", BodyMix::FEMALE, "en", 0.4, ""),
            ("z", BodyMix::FEMALE, "en", 0.4, ""),
        ] {
            let (_, p) = plan(ipa, body, lang, t, 0.5, mode);
            assert!(p.frication.windows.is_empty(), "{ipa} {mode}");
        }
    }
    #[test]
    fn two_entries_keep_target_and_release_then_restore_gain() {
        for body in [BodyMix::MALE, BodyMix::FEMALE] {
            for ipa in ["f", "v"] {
                for dur in [0.15, 0.3, 0.7, 1.2] {
                    let (a, mut p) = plan(ipa, body, "en", 0.4, dur, "second");
                    let (b, off) = plan(ipa, body, "de", 0.4, dur, "second");
                    for key in ["samples", "segments", "gestures", "phrases"] {
                        assert_eq!(a[key], b[key]);
                    }
                    assert_eq!(p.frication.windows.len(), 2);
                    let initial = p.voice.airway.noise_gain.constriction;
                    for (i, w) in p.frication.windows.clone().into_iter().enumerate() {
                        assert!(w.start >= 0.0 && w.start < w.end);
                        for (left, right) in
                            p.phrases[i].gestures.iter().zip(&off.phrases[i].gestures)
                        {
                            assert_eq!(left.t1, right.t1);
                            assert_eq!(
                                serde_json::to_vec(&left.targets).unwrap(),
                                serde_json::to_vec(&right.targets).unwrap()
                            );
                        }
                        p.frication.update(&mut p.voice, w.start);
                        assert_eq!(p.voice.airway.noise_gain.constriction, initial);
                        p.frication.update(&mut p.voice, (w.start + w.end) / 2.);
                        assert_eq!(p.voice.airway.noise_gain.constriction, initial * w.peak);
                        p.frication.update(&mut p.voice, w.end);
                        assert_eq!(p.voice.airway.noise_gain.constriction, initial);
                    }
                }
            }
        }
    }
    #[test]
    fn cantonese_kw_only_raises_noise_during_the_fitted_release() {
        for body in [BodyMix::MALE, BodyMix::FEMALE] {
            for dur in [0.15, 0.55] {
                let mut notes = Vec::new();
                for (i, kw) in [false, true, false, true].into_iter().enumerate() {
                    let lag = if kw { 0.098 } else { 0.015 };
                    let mut onset = vec![json!({"ipa":"k","aspirated":kw,"vot":lag})];
                    let explicit = i >= 2;
                    if explicit {
                        onset.push(json!({"ipa":"u̠","dur":0.050 + lag}));
                    }
                    notes.push(json!({
                        "t":0.4 + i as f64 * dur,"dur":dur,"midi":60,
                        "syl":{"text":"probe","onset":onset,
                               "voiceLag":if explicit {0.0} else {lag},
                               "onsetShare":0.55,
                               "nucleus":{"ipa":if explicit {"ɐ"} else {"u̠ɔ"}},
                               "coda":[],"wordEnd":true}
                    }));
                }
                let mut st = State::default();
                let info = prepare(
                    &mut st,
                    &json!({"song":{
                        "language":"yue","body":body,"notes":notes
                    }}),
                )
                .unwrap();
                let mut p = st.song.unwrap();
                let original = p.voice.airway.noise_gain;
                let medials: Vec<_> = info["segments"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .filter(|s| s["ipa"] == "u̠")
                    .collect();
                assert_eq!(medials.len(), 4);
                assert_eq!(p.frication.windows.len(), 2);
                for (w, i) in p.frication.windows.clone().iter().zip([1, 3]) {
                    let release = medials[i]["t0"].as_f64().unwrap();
                    let vowel = medials[i]["t1"].as_f64().unwrap();
                    assert!(w.start < release && release < w.end && w.end < vowel);
                    p.frication.update(&mut p.voice, (w.start + w.end) / 2.);
                    assert!(p.voice.airway.noise_gain.glottis > original.glottis);
                    assert!(p.voice.airway.noise_gain.constriction > original.constriction);
                    p.frication.update(&mut p.voice, w.end);
                    assert_eq!(p.voice.airway.noise_gain.glottis, original.glottis);
                    assert_eq!(
                        p.voice.airway.noise_gain.constriction,
                        original.constriction
                    );
                }
            }
        }
    }
}
