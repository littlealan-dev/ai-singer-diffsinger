//! Cantonese vowel contrast on a fixed sung note. The song supplies duration,
//! so use a slightly more central target for short /ɐ/ than for long /aː/.
//! Use calibrated targets for the selected anatomy, preserving the planner's
//! duration, transitions and the articulators it did not assign.
use chimera::anatomy::human::BodyMix;
use chimera::control::score::{ControlKey, Gesture};
use chimera::phonetics::planner::vowel_artic;

pub(super) fn adapt(gestures: &mut [Gesture], body: BodyMix) {
    let Some(center) = vowel_artic("ə", body) else { return };
    for g in gestures {
        // For eon/eot the IPA parser uses ø. Lower and centralize this
        // rounded vowel to distinguish it from the high front vowel /y/.
        let amount = match g.label_str() {
            "ɐ" => 0.44,
            "ø" => 0.70,
            _ => continue,
        };
        let initial = g.targets;
        for (key, from) in initial.iter() {
            if let ControlKey::Artic(k) = key {
                if let Some(to) = center.get(k) {
                    g.targets.set(key, from + amount * (to - from));
                }
            }
        }
    }
}
