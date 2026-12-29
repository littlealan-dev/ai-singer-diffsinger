//! Keep TRAP distinct from DRESS and the start of FACE distinct from FLEECE.
//! Only the adult English profiles were auditioned. Keep the score, syllables,
//! segment boundaries and off-glide as planned by the pinned engine.
use chimera::anatomy::human::BodyMix;
use chimera::control::score::{ControlKey, Gesture};
use chimera::phonetics::{PlannedSegment, planner::vowel_artic};

// Listening choice between the body's calibrated /e/ and /ɛ/.
const FACE_OPENING: f64 = 0.55;

pub(super) fn adapt(segments: &[PlannedSegment], gestures: &mut [Gesture], body: BodyMix) {
    if body.child != 0.0 || !matches!(body.female, 0.0 | 1.0) {
        return;
    }
    let mut trap = None;
    let mut face = None;
    for g in gestures {
        let (shape, amount) = match g.label_str() {
            "æ" => (trap.get_or_insert_with(|| vowel_artic("æ̞", body)), 1.0),
            "e" => {
                // In English the planner expands /eɪ/ to adjacent /e/ and /i/.
                // Never change an isolated /e/ or the /i/ portion.
                let i = segments.partition_point(|s| s.t0 < g.t0 - 1e-6);
                let Some([a, b]) = segments.get(i..i + 2) else {
                    continue;
                };
                if a.ipa != "e"
                    || b.ipa != "i"
                    || (g.t0 - a.t0).abs() > 1e-6
                    || (g.t1 - a.t1).abs() > 1e-6
                    || (a.t1 - b.t0).abs() > 1e-6
                {
                    continue;
                }
                (
                    face.get_or_insert_with(|| vowel_artic("ɛ", body)),
                    FACE_OPENING,
                )
            }
            _ => continue,
        };
        let Some(shape) = shape else { continue };
        let initial = g.targets;
        for (key, from) in initial.iter() {
            if let ControlKey::Artic(k) = key {
                if let Some(to) = shape.get(k) {
                    g.targets.set(key, from + amount * (to - from));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{State, prepare};
    use serde_json::{Value, json};
    fn render(
        ipa: &str,
        body: BodyMix,
        dur: f64,
        lang: &str,
        manual: bool,
    ) -> (Value, Vec<Gesture>) {
        let mut song = json!({"combinedSinger":true,"language":lang,"body":body,"notes":[{"midi":65,"t":0.4,"dur":dur,
            "syl":{"text":"test","onset":[],"nucleus":{"ipa":ipa},"coda":[],"wordEnd":true}}]});
        if manual {
            song["articOffsets"] = json!({"jaw":0.0});
        }
        let mut s = State::default();
        let data = prepare(&mut s, &json!({"song":song})).unwrap();
        (data, s.song.unwrap().phrases.remove(0).gestures)
    }
    #[test]
    fn changes_only_expected_adult_vowel_targets() {
        for body in [
            BodyMix::MALE,
            BodyMix::FEMALE,
            BodyMix::CHILD,
            BodyMix {
                female: 0.5,
                child: 0.0,
            },
        ] {
            for dur in [0.15, 0.6, 1.2] {
                for ipa in ["æ", "eɪ", "ɛ", "i", "e", "aɪ"] {
                    let (r, b) = render(ipa, body, dur, "de", false);
                    let (s, a) = render(ipa, body, dur, "en", false);
                    assert_eq!(r, s);
                    assert_eq!(b.len(), a.len());
                    let mut n = 0;
                    for (before, after) in b.iter().zip(&a) {
                        let mut restored = *after;
                        if serde_json::to_vec(before).unwrap() != serde_json::to_vec(after).unwrap()
                        {
                            assert!(matches!((ipa, after.label_str()), ("æ", "æ") | ("eɪ", "e")));
                            restored.targets = before.targets;
                            n += 1;
                        }
                        assert_eq!(
                            serde_json::to_vec(before).unwrap(),
                            serde_json::to_vec(&restored).unwrap()
                        );
                    }
                    let expected =
                        body.child == 0.0 && body.female != 0.5 && matches!(ipa, "æ" | "eɪ");
                    assert_eq!(n, expected as usize, "{ipa} {dur}");
                }
            }
        }
    }
    #[test]
    fn leave_explicit_articulation_alone() {
        for ipa in ["æ", "eɪ"] {
            let a = render(ipa, BodyMix::FEMALE, 0.6, "de", true);
            let b = render(ipa, BodyMix::FEMALE, 0.6, "en", true);
            assert_eq!(
                serde_json::to_vec(&a).unwrap(),
                serde_json::to_vec(&b).unwrap()
            );
        }
    }
}
