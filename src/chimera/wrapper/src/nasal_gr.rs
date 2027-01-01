//! English /ŋ g ɹ/ when a short lead-in has squeezed the stop and glide.
//! Leave CHIMERA's IPA, note fit and syllable boundaries alone. Only the
//! native nasal and rhotic gesture releases change. All durations in seconds.
use chimera::anatomy::human::BodyMix;
use chimera::control::score::Gesture;
use chimera::phonetics::{PlannedSegment, inventory::phoneme};

// plan_song in the pinned engine scales dictionary onsets by this value.
const SUNG_ONSET: f64 = 0.8;
// Local listening choices. The stop and glide strengths taper to zero as
// the fitted consonant sequence reaches its ordinary length.
const R_TARGET: f64 = 1.45;
const MAX_NASAL_ADVANCE: f64 = 0.75;
const MAX_VOWEL_SHARE: f64 = 0.25;

pub(super) fn adapt(segments: &[PlannedSegment], gestures: &mut [Gesture], body: BodyMix) {
    let mut matches = segments
        .windows(4)
        .filter(|w| {
            w[0].ipa == "ŋ"
                && w[1].ipa == "g"
                && w[2].ipa == "ɹ"
                && w[3].kind == "vowel"
                && w.iter().all(|s| s.t1 > s.t0)
                && w.windows(2).all(|p| (p[0].t1 - p[1].t0).abs() < 1e-6)
        })
        .peekable();
    if matches.peek().is_none() {
        return;
    }
    let (Some(g), Some(r)) = (phoneme("g", body), phoneme("ɹ", body)) else {
        return;
    };
    let stop = SUNG_ONSET * g.dur;
    let glide = SUNG_ONSET * r.dur;

    // Find the existing per-phone gestures without assuming that the planner
    // emits the nasal, primary R and secondary R tracks in time order.
    let mut tracks: Vec<(f64, usize)> = gestures
        .iter()
        .enumerate()
        .filter_map(|(i, g)| matches!(g.label_str(), "velum" | "ɹ").then_some((g.t1, i)))
        .collect();
    tracks.sort_unstable_by(|a, b| a.0.total_cmp(&b.0));
    for w in matches {
        let (n, g, r, v) = (&w[0], &w[1], &w[2], &w[3]);
        let fitted_g = g.t1 - g.t0;
        let fitted_r = r.t1 - r.t0;
        let lost_g = stop - fitted_g;
        let lost_r = glide - fitted_r;
        if lost_g < 1e-6 || lost_r < 1e-6 {
            continue;
        }
        let lo = tracks.partition_point(|&(t, _)| t < n.t0);
        let hi = tracks.partition_point(|&(t, _)| t <= r.t1 + 1e-6);
        let local = &tracks[lo..hi];
        let Some(&(_, nose)) = local.iter().find(|&&(_, i)| {
            let a = &gestures[i];
            a.label_str() == "velum" && a.t0 <= n.t0 && a.t1 <= n.t1 && a.t1 > n.t0
        }) else {
            continue;
        };
        let is_r = |a: &Gesture| a.label_str() == "ɹ" && (a.t1 - r.t1).abs() < 1e-6 && a.t0 < r.t1;
        if !local.iter().any(|&(_, i)| is_r(&gestures[i])) {
            continue;
        }
        // The vent has both the release ramp and the physical lag. Start its
        // release earlier when these would otherwise outlast the G closure.
        let a = &mut gestures[nose];
        let advance = (2.0 * a.ramp_out - fitted_g)
            .max(0.0)
            .min(MAX_NASAL_ADVANCE * (n.t1 - n.t0))
            .min(1.2 * lost_g);
        a.t1 = (a.t1 - advance).max(a.t0);
        // Both tongue tracks may overlap the start of the vowel. A short
        // nucleus keeps at least three quarters free of the added plateau.
        let carry = (R_TARGET * glide - fitted_r)
            .max(0.0)
            .min(MAX_VOWEL_SHARE * (v.t1 - v.t0))
            .min(2.1 * lost_r);
        for &(_, i) in local {
            if is_r(&gestures[i]) {
                gestures[i].t1 += carry;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{State, prepare};
    use serde_json::{Value, json};

    fn plan(gap: f64, body: &Value, mode: &str, prior: &str) -> (Value, Vec<Gesture>) {
        let mut song = json!({
            "language":"en","body":body,"vibrato":10.0,"notes":[
                {"t":0.4,"dur":0.4,"midi":62,"syl":{"text":"test","onset":[],"nucleus":{"ipa":"ɪ"},"coda":[{"ipa":prior}],"wordEnd":true}},
                {"t":0.8,"dur":gap,"midi":65,"syl":{"text":"test","onset":[],"nucleus":{"ipa":"ɪ"},"coda":[],"melisma":true}},
                {"t":0.8+gap,"dur":0.35,"midi":67,"syl":{"text":"test","onset":[{"ipa":"g"},{"ipa":"ɹ"}],"nucleus":{"ipa":"eɪ"},"coda":[],"wordEnd":true}}
            ]
        });
        match mode {
            "off" => song["language"] = json!(""),
            "override" => song["articOffsets"] = json!({"velum":0.0}),
            "manual" => {
                song["gestures"] = json!([{"t0":1.1,"t1":1.2,"rampIn":0.01,"rampOut":0.01,"strength":1.0,"targets":{"jaw":1.1}}])
            }
            _ => (),
        };
        let mut s = State::default();
        let result = prepare(&mut s, &json!({"song":song})).unwrap();
        let p = s
            .song
            .unwrap()
            .phrases
            .into_iter()
            .find(|x| x.gestures.len() > 1)
            .unwrap();
        (result, p.gestures)
    }

    fn signature(g: &[Gesture]) -> Vec<u8> {
        serde_json::to_vec(g).unwrap()
    }

    #[test]
    fn fitted_score_is_preserved_and_only_target_releases_move() {
        for body in [
            json!({"female":1,"child":0}),
            json!({"female":0,"child":0}),
            json!({"female":0.4,"child":0}),
            json!({"female":0,"child":1}),
        ] {
            for gap in [0.10, 0.12, 0.15, 0.18, 0.20, 0.221, 0.222, 0.23, 0.30, 0.6] {
                let (reference, gs) = plan(gap, &body, "off", "ŋ");
                let (got, vs) = plan(gap, &body, "on", "ŋ");
                assert_eq!(reference, got);
                assert_eq!(gs.len(), vs.len());
                let mut moved = 0;
                for (g, v) in gs.iter().zip(&vs) {
                    assert!(v.t1 >= v.t0);
                    let mut restored = *v;
                    restored.t1 = g.t1;
                    assert_eq!(signature(&[*g]), signature(&[restored]));
                    if g.t1 == v.t1 {
                        continue;
                    }
                    moved += 1;
                    match g.label_str() {
                        "velum" => assert!(g.t1 > v.t1),
                        "ɹ" => assert!(v.t1 > g.t1 && v.t1 - g.t1 <= 0.35 * MAX_VOWEL_SHARE),
                        _ => panic!("unrelated gesture"),
                    }
                }
                if gap >= 0.23 {
                    assert_eq!(moved, 0);
                }
                if gap == 0.15 {
                    assert_eq!(moved, 3);
                }
            }
        }
    }

    #[test]
    fn manual_gestures_explicit_controls_and_other_contexts_are_untouched() {
        let body = json!({"female":1,"child":0});
        for prior in ["n", "m", "s"] {
            assert_eq!(
                signature(&plan(0.15, &body, "on", prior).1),
                signature(&plan(0.15, &body, "off", prior).1)
            );
        }
        for mode in ["override", "manual"] {
            assert_eq!(
                signature(&plan(0.15, &body, mode, "ŋ").1),
                signature(&plan(0.15, &body, "off", "ŋ").1)
            );
        }
    }
}
