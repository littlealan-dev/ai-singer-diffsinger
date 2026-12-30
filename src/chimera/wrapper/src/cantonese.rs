//! Cantonese pronunciation adjustments after the singer has fitted the notes.
use super::NoteIn;
use chimera::anatomy::human::{ArticKey, BodyMix};
use chimera::control::score::{ControlKey, Gesture, Targets};
use chimera::phonetics::planner::vowel_artic;

/// On a fixed sung note use a slightly more central target for short /ɐ/
/// than for long /aː/. Use calibrated targets for the selected anatomy.
pub(super) fn adapt(gestures: &mut [Gesture], body: BodyMix) {
    let Some(center) = vowel_artic("ə", body) else {
        return;
    };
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

/// Cantonese checked /t/ into /l/. Both keep the tip at the same place.
/// Opening the side channel under pressure can sound like an affricate.
/// Ease breath during the seal and restore it as /l/ opens.
pub(super) fn link_t_l(notes: &[&NoteIn], gestures: &mut [Gesture]) {
    let mut root = 0;
    let mut cursor = 0;
    for (i, pair) in notes.windows(2).enumerate() {
        if pair[0].syl.melisma != Some(true) {
            root = i;
        }
        let previous = &notes[root].syl;
        let next = &pair[1].syl;
        if previous.phrase_end
            || pair[0].syl.phrase_end
            || next.melisma == Some(true)
            || !matches!(previous.coda.as_slice(), [t] if t.ipa == "t" && t.aspirated == Some(false))
            || !matches!(next.onset.as_slice(), [l] if l.ipa == "l")
        {
            continue;
        }

        // The pinned planner emits consonants in speech order. Match the
        // lateral to this beat and require the complete native gesture group.
        let beat = pair[1].t;
        while cursor < gestures.len()
            && (gestures[cursor].label_str() != "l" || gestures[cursor].t1 < beat - 1e-6)
        {
            cursor += 1;
        }
        if cursor == gestures.len() {
            break;
        }
        if cursor < 3 || (gestures[cursor].t1 - beat).abs() > 1e-6 {
            continue;
        }
        let [tip, tongue_body, air, lateral] = &mut gestures[cursor - 3..=cursor] else {
            continue;
        };
        if tip.label_str() != "t"
            || tongue_body.label_str() != "t"
            || air.label_str() != "aspiration"
            || !air.targets.has(ControlKey::ABDUCTION)
            || !tip.targets.has(ArticKey::TtY)
            || !lateral.targets.has(ArticKey::Lateral)
            || lateral.t0 <= tip.t0
            || lateral.ramp_in <= 0.0
        {
            continue;
        }

        // Give /l/ a little more voiced lead using 15% of the fitted
        // closed interval. On fast notes the ramps can already overlap.
        let closed = (lateral.t0 - lateral.ramp_in - tip.t0).max(0.0);
        lateral.t0 -= (0.15 * closed).min(lateral.ramp_in);
        let opening = (lateral.t0 - lateral.ramp_in).max(tip.t0);
        let attack = tip
            .ramp_in
            .min((lateral.t0 - tip.t0) * 0.5)
            .min((tip.t0 - pair[0].t).max(0.0));
        let targets = Targets::default().with(ControlKey::BREATH, 0.0);
        *air = Gesture::new(
            tip.t0,
            opening,
            attack,
            lateral.t0 - opening,
            tip.strength,
            targets,
        )
        .label("checked-t-l");
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{State, prepare};
    use serde_json::{Value, json};

    fn song(body: BodyMix, dur: f64) -> Value {
        json!({"song":{"language":"yue","body":body,"notes":[
            {"t":0.4,"dur":dur,"midi":60,"syl":{"text":"x","onset":[],"nucleus":{"ipa":"y"},
              "coda":[{"ipa":"t","aspirated":false,"shortRamp":true,"dur":0.097}]}},
            {"t":0.4+dur,"dur":dur,"midi":65,"syl":{"text":"y","onset":[{"ipa":"l"}],
              "nucleus":{"ipa":"ɔ"},"coda":[]}}
        ]}})
    }

    fn plan(input: &Value) -> (Value, Vec<Gesture>) {
        let mut state = State::default();
        let info = prepare(&mut state, input).unwrap();
        let gs = state
            .song
            .unwrap()
            .phrases
            .into_iter()
            .flat_map(|p| p.gestures)
            .collect();
        (info, gs)
    }

    fn native(input: &Value) -> (Value, Vec<Gesture>) {
        let mut input = input.clone();
        input["song"]["language"] = json!("");
        plan(&input)
    }

    #[test]
    fn fits_the_seal_to_the_body_and_tempo_and_preserves_the_score() {
        for body in [
            BodyMix::MALE,
            BodyMix::FEMALE,
            BodyMix::CHILD,
            BodyMix::new(0.35, 0.25),
        ] {
            for dur in [0.06, 0.10, 0.16, 0.25, 0.50, 1.2] {
                let input = song(body, dur);
                let (baseline, mut before) = native(&input);
                let (info, after) = plan(&input);
                assert_eq!(baseline, info);
                let i = before
                    .iter()
                    .position(|g| g.label_str() == "aspiration")
                    .unwrap();
                let air = &after[i];
                assert_eq!(air.label_str(), "checked-t-l");
                assert_eq!(air.targets.get(ControlKey::BREATH), Some(0.0));
                assert!(!air.targets.has(ControlKey::ABDUCTION));
                assert!(air.ramp_in >= 0.0 && air.t0 <= air.t1 && air.ramp_out > 0.0);
                assert!(air.t0 - air.ramp_in >= 0.4 - 1e-6);
                let lateral = &after[i + 1];
                assert_eq!(lateral.label_str(), "l");
                assert!((air.t1 + air.ramp_out - lateral.t0).abs() < 1e-6);
                assert!(lateral.t0 <= before[i + 1].t0);
                before[i] = air.clone();
                before[i + 1].t0 = lateral.t0;
                assert_eq!(json!(before), json!(after));
            }
        }
    }

    #[test]
    fn leaves_unrelated_sounds_breaks_and_direct_controls_alone() {
        for case in [
            "gap",
            "punctuation",
            "p",
            "k",
            "n",
            "s",
            "aspirated",
            "hold",
            "manual",
            "zh",
        ] {
            let mut input = song(BodyMix::FEMALE, 0.5);
            let s = &mut input["song"];
            match case {
                "gap" => s["notes"][1]["t"] = json!(1.2),
                "punctuation" => s["notes"][0]["syl"]["phraseEnd"] = json!(true),
                "p" | "k" => s["notes"][0]["syl"]["coda"][0]["ipa"] = json!(case),
                "n" | "s" => s["notes"][1]["syl"]["onset"][0]["ipa"] = json!(case),
                "aspirated" => s["notes"][0]["syl"]["coda"][0]["aspirated"] = json!(true),
                "hold" => s["articHold"] = json!({"velum":0.01}),
                "manual" => {
                    s["gestures"] = json!([Gesture::new(
                        0.7,
                        0.8,
                        0.02,
                        0.02,
                        1.,
                        Targets::default().with(ControlKey::BREATH, 0.5)
                    )])
                }
                _ => s["language"] = json!(case),
            }
            assert_eq!(json!(plan(&input).1), json!(native(&input).1), "{case}");
        }
    }

    #[test]
    fn finds_each_link_after_a_held_syllable_with_bass_profile_offsets() {
        let mut input = song(BodyMix::MALE, 0.5);
        let s = &mut input["song"];
        s["combinedSinger"] = json!(true);
        s["articOffsets"] = json!({"larynx":-0.5,"lipProt":0.1});
        let notes = s["notes"].as_array_mut().unwrap();
        notes[0]["dur"] = json!(0.25);
        notes.insert(
            1,
            json!({"t":0.65,"dur":0.25,"midi":62,"syl":{"text":"~","onset":[],
            "nucleus":{"ipa":"y"},"coda":[],"melisma":true}}),
        );
        let mut last = notes[2].clone();
        last["t"] = json!(1.4);
        notes[2]["syl"]["coda"] = notes[0]["syl"]["coda"].clone();
        notes.push(last);
        let (_, after) = plan(&input);
        assert_eq!(
            after
                .iter()
                .filter(|g| g.label_str() == "checked-t-l")
                .count(),
            2
        );
    }
}
