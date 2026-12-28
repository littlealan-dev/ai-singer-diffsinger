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
}
pub(super) struct Frication {
    initial: f64,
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
            });
            cursor = breath + 1;
        }
    }

    pub(super) fn update(&mut self, voice: &mut HumanVoice, t: f64) {
        if self.next == self.windows.len() {
            return;
        }
        while self.next < self.windows.len() && self.windows[self.next].end <= t {
            voice.airway.noise_gain.constriction = self.initial;
            self.next += 1;
        }
        if let Some(w) = self.windows.get(self.next).filter(|w| w.start <= t) {
            let u = (t - w.start) / (w.end - w.start);
            let gain = 1. + (w.peak - 1.) * smooth(u / 0.29) * smooth((1. - u) / 0.33);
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
}
