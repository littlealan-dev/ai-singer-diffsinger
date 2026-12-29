//! German word-final /n/ into word-initial /h/. Early aspiration can
//! devoice the nasal while the tongue still seals the mouth. Releasing
//! that seal into full aspiration sounds like an additional stop.
use super::NoteIn;
use chimera::control::score::{ControlKey, Gesture};
use chimera::phonetics::PlannedSegment;

pub(super) fn adapt(notes: &[&NoteIn], segments: &[PlannedSegment], gestures: &mut [Gesture]) {
    // Both the segment track and the planner's /h/ gestures are in speech
    // order. Other gesture tracks overlap them and need not be sorted.
    let mut breaths = gestures
        .iter_mut()
        .filter(|g| g.label_str() == "h" && g.targets.has(ControlKey::ABDUCTION))
        .peekable();
    let mut note = 0;
    for window in segments.windows(3) {
        let [n, h, vowel] = window else { continue };
        if n.ipa != "n"
            || h.ipa != "h"
            || vowel.kind != "vowel"
            || (n.t1 - h.t0).abs() > 1e-6
            || (h.t1 - vowel.t0).abs() > 1e-6
            || n.t0 >= n.t1
            || h.t0 >= h.t1
        {
            continue;
        }
        // On a melisma the word ends on the last held note. Exclude
        // breaths, internal syllables and onsets with other consonants.
        while note + 1 < notes.len() && notes[note + 1].t < h.t1 - 1e-3 {
            note += 1;
        }
        let Some(next) = notes.get(note + 1) else { break };
        let prev = &notes[note].syl;
        if !prev.word_end
            || prev.phrase_end
            || (next.t - h.t1).abs() > 1e-3
            || next.syl.melisma == Some(true)
            || next.syl.onset.len() != 1
            || next.syl.onset[0].ipa != "h"
        {
            continue;
        }
        while breaths.peek().is_some_and(|g| g.t1 <= h.t0) {
            breaths.next();
        }
        let Some(g) = breaths.peek_mut() else { break };
        if g.t1 > h.t1 || g.t0 >= h.t0 {
            continue;
        }
        // Spend the fitted /h/ window on one gradual opening from the
        // nasal release. Keep the native peak, release and vowel timing.
        // On fast notes the attack can overlap the nasal, but never
        // make it faster than the native attack just to fit the window.
        g.t0 = g.t1;
        g.ramp_in = g.ramp_in.max(g.t1 - h.t0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{BodyMix, State, prepare};
    use serde_json::{Value, json};

    fn song(body: BodyMix, dur: f64) -> Value {
        json!({"song": {"combinedSinger":true,"language":"de", "body":body, "notes":[
            {"t":0.4, "dur":dur, "midi":60, "syl":{"text":"x","onset":[], "nucleus":{"ipa":"a"},
                "coda":[{"ipa":"n"}],"wordEnd":true}},
            {"t":0.4+dur, "dur":dur, "midi":63, "syl":{"text":"y","onset":[{"ipa":"h"}],
                "nucleus":{"ipa":"u"},"coda":[],"wordEnd":true}}
        ]}})
    }

    fn plan(input: &Value) -> (Value, Vec<Gesture>) {
        let mut state = State::default();
        let info = prepare(&mut state, input).unwrap();
        let gestures = state
            .song
            .unwrap()
            .phrases
            .into_iter()
            .flat_map(|p| p.gestures)
            .collect();
        (info, gestures)
    }

    fn unadjusted(input: &Value) -> (Value, Vec<Gesture>) {
        let mut native = input.clone();
        native["song"]["language"] = json!("");
        plan(&native)
    }

    #[test]
    fn adapts_only_the_attack_across_bodies_and_note_lengths() {
        for body in [BodyMix::MALE, BodyMix::FEMALE, BodyMix::CHILD, BodyMix::new(0.35, 0.25)] {
            for dur in [0.06, 0.10, 0.12, 0.15, 0.25, 0.5, 1.2] {
                let input = song(body, dur);
                let (info, after) = plan(&input);
                let (native, mut before) = unadjusted(&input);
                assert_eq!(info, native);
                let onset = info["segments"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|s| s["ipa"] == "h")
                    .unwrap();
                let start = onset["t0"].as_f64().unwrap();
                let i = before.iter().position(|g| g.label_str() == "h").unwrap();
                let g = &after[i];
                assert!(g.t0 > before[i].t0 && g.t0 <= g.t1);
                assert!(g.ramp_in >= before[i].ramp_in);
                if g.t1 - start >= before[i].ramp_in {
                    assert!((g.t0 - g.ramp_in - start).abs() < 1e-9);
                } else {
                    assert_eq!(g.ramp_in, before[i].ramp_in);
                }
                before[i].t0 = g.t0;
                before[i].ramp_in = g.ramp_in;
                // Unset controls contain NaN. Compare the serialized gestures
                // so two unset targets count as the same.
                assert_eq!(json!(before), json!(after));
            }
        }
    }

    #[test]
    fn leaves_breaks_other_languages_explicit_gestures_and_real_stops_alone() {
        for case in [
            "rest",
            "breath",
            "internal",
            "stop",
            "other nasal",
            "other onset",
            "automation",
            "en",
            "la",
        ] {
            let mut input = song(BodyMix::FEMALE, 0.5);
            let song = &mut input["song"];
            match case {
                "rest" => song["notes"][1]["t"] = json!(1.1),
                "breath" => song["notes"][0]["syl"]["phraseEnd"] = json!(true),
                "internal" => song["notes"][0]["syl"]["wordEnd"] = json!(false),
                "stop" => song["notes"][0]["syl"]["coda"] = json!([{"ipa":"n"},{"ipa":"t"}]),
                "other nasal" => song["notes"][0]["syl"]["coda"][0]["ipa"] = json!("m"),
                "other onset" => song["notes"][1]["syl"]["onset"][0]["ipa"] = json!("s"),
                "automation" => {
                    song["gestures"] = json!([Gesture::new(
                        0.8,
                        0.9,
                        0.01,
                        0.01,
                        1.,
                        crate::Targets::default().with(ControlKey::ABDUCTION, 0.1)
                    )])
                }
                _ => song["language"] = json!(case),
            }
            assert_eq!(json!(plan(&input).1), json!(unadjusted(&input).1), "{case}");
        }
    }

    #[test]
    fn selects_matching_gestures_across_holds_and_multiple_words() {
        let mut input = song(BodyMix::MALE, 0.5);
        let notes = input["song"]["notes"].as_array_mut().unwrap();
        notes[0]["syl"]["onset"] = json!([{"ipa":"h"}]);
        notes[0]["dur"] = json!(0.25);
        notes.insert(
            1,
            json!({"t":0.65,"dur":0.25,"midi":61,"syl":{"text":"~","onset":[],
            "nucleus":{"ipa":"a"},"coda":[],"melisma":true,"wordEnd":true}}),
        );
        notes[2]["syl"]["coda"] = json!([{"ipa":"n"}]);
        let mut last = notes[2].clone();
        last["t"] = json!(1.4);
        notes.push(last);
        let attacks = |gs: Vec<Gesture>| {
            gs.into_iter()
                .filter(|g| g.label_str() == "h")
                .map(|g| g.t0)
                .collect::<Vec<_>>()
        };
        let a = attacks(unadjusted(&input).1);
        let b = attacks(plan(&input).1);
        assert_eq!(a.len(), 3);
        assert_eq!(a[0], b[0]);
        assert!(a[1] < b[1] && a[2] < b[2]);
    }
}
