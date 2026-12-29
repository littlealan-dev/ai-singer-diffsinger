//! Keep voiced English TH distinct from D at an utterance start and after
//! obstruents. The planner substitutes a dental stop target there. Reuse its
//! native fricative tongue position for that body, with all timing intact.
use chimera::anatomy::human::{
    ArticKey::{TtX, TtY},
    BodyMix,
};
use chimera::control::score::Gesture;
use chimera::phonetics::inventory::{dental_closure, phoneme};

pub(super) fn adapt(gestures: &mut [Gesture], body: BodyMix) {
    if body.child != 0.0 || !matches!(body.female, 0.0 | 1.0) {
        return;
    }
    let stop = dental_closure();
    let mut calibration = None;
    for g in gestures {
        if g.label_str() != "ð"
            || g.targets.get(TtX) != stop.get(TtX)
            || g.targets.get(TtY) != stop.get(TtY)
        {
            continue;
        }
        let Some((x, y)) = *calibration.get_or_insert_with(|| {
            let fricative = phoneme("ð", body)?.targets;
            Some((fricative.get(TtX)?, fricative.get(TtY)?))
        }) else {
            continue;
        };
        g.targets.set(TtX, x).set(TtY, y);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{State, prepare};
    use serde_json::{Value, json};
    fn planned(
        body: BodyMix,
        dur: f64,
        prior: &str,
        ipa: &str,
        mode: &str,
    ) -> (Value, Vec<Gesture>) {
        let mut notes = vec![];
        if prior != "start" {
            let coda = if prior == "vowel" {
                json!([])
            } else {
                json!([{"ipa":prior}])
            };
            notes.push(json!({"t":0.4,"dur":dur,"midi":62,"syl":{"text":"x","onset":[],"nucleus":{"ipa":"i"},"coda":coda,"wordEnd":true}}));
        }
        notes.push(json!({"t":0.4+dur*notes.len() as f64,"dur":dur,"midi":65,"syl":{"text":"y","onset":[{"ipa":ipa}],"nucleus":{"ipa":"o"},"coda":[],"wordEnd":true}}));
        let mut song = json!({"combinedSinger":true,"language":"en","body":body,"notes":notes});
        match mode {
            "off" => song["language"] = json!("de"),
            "offset" => song["articOffsets"] = json!({"ttY":0.0}),
            "manual" => {
                song["gestures"] = json!([{"t0":0.42,"t1":0.48,"rampIn":0.01,"rampOut":0.01,"strength":1,"targets":{"jaw":1.0}}])
            }
            _ => {}
        }
        let mut state = State::default();
        let plan = prepare(&mut state, &json!({"song":song})).unwrap();
        let phrase = state
            .song
            .unwrap()
            .phrases
            .into_iter()
            .find(|p| p.gestures.len() > 1)
            .unwrap();
        (plan, phrase.gestures)
    }
    #[test]
    fn only_the_stop_like_voiced_th_tongue_target_changes() {
        for body in [BodyMix::MALE, BodyMix::FEMALE] {
            for dur in [0.15, 0.32, 0.65, 1.2] {
                for prior in ["start", "p", "d", "s", "tʃ", "n", "vowel"] {
                    let (p, mut gs) = planned(body, dur, prior, "ð", "off");
                    let (q, after) = planned(body, dur, prior, "ð", "on");
                    assert_eq!(p, q);
                    let native = phoneme("ð", body).unwrap().targets;
                    let mut moved = 0;
                    for g in &mut gs {
                        if g.label_str() == "ð" && !matches!(prior, "vowel" | "n") {
                            assert_eq!(g.targets.get(TtY), dental_closure().get(TtY));
                            g.targets
                                .set(TtX, native.get(TtX).unwrap())
                                .set(TtY, native.get(TtY).unwrap());
                            moved += 1;
                        }
                    }
                    assert_eq!(moved, usize::from(!matches!(prior, "vowel" | "n")));
                    assert_eq!(
                        serde_json::to_vec(&gs).unwrap(),
                        serde_json::to_vec(&after).unwrap(),
                        "{prior} {dur}"
                    );
                }
            }
        }
    }
    #[test]
    fn controls_and_untested_bodies_are_unchanged() {
        for (body, ipa, mode) in [
            (BodyMix::CHILD, "ð", "on"),
            (
                BodyMix {
                    female: 0.5,
                    child: 0.0,
                },
                "ð",
                "on",
            ),
            (BodyMix::FEMALE, "ð", "offset"),
            (BodyMix::MALE, "ð", "manual"),
            (BodyMix::FEMALE, "θ", "on"),
            (BodyMix::MALE, "d", "on"),
            (BodyMix::FEMALE, "l", "on"),
            (BodyMix::MALE, "t̪", "on"),
        ] {
            let (_, b) = planned(body, 0.48, "start", ipa, "off");
            let (_, a) = planned(body, 0.48, "start", ipa, mode);
            assert_eq!(
                serde_json::to_vec(&b).unwrap(),
                serde_json::to_vec(&a).unwrap(),
                "{ipa} {mode}"
            );
        }
    }
}
