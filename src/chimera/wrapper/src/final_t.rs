//! English vowel + word-final /t/ before /n/ or /s/. The note fit, IPA and
//! tongue targets belong to CHIMERA. Only coordinate airflow on the approach
//! to a stop, and keep the existing nasal release when it is already clear.
use super::NoteIn;
use chimera::anatomy::human::ArticKey;
use chimera::control::articulators::{ArticulatorBank, artic_spec};
use chimera::control::score::{Blended, ControlKey, Gesture, GestureScore, N_CONTROL, Targets};
use chimera::phonetics::PlannedSegment;
use chimera::voice::human_airway::HumanAirway;
use chimera::voice::human_voice::HumanVoice;
use std::f64::consts::TAU;

// Mirror the pinned HumanVoice control tick (output samples) and base posture.
// A weight of two fully activates closure. Four gives a smooth half-ramp attack.
const CONTROL_STEP: f64 = 64.0;
const BASE_WEIGHT: f64 = 0.05;
const CLOSURE_WEIGHT: f64 = 4.0;

// Six time constants leave under 2% of a critically damped step unfinished.
fn warmup(dt: f64) -> i32 {
    (6.0 / (TAU * artic_spec(ArticKey::Jaw).hz * dt)).ceil() as i32
}

struct Contact {
    oral: f64,
    nasal: f64,
}

// Estimate the seal using the body's own tube geometry and area rate limits.
// Tip contact alone is too early. This short, local preview runs no audio
// samples and does not simulate contact forces from the whole preceding phrase.
fn predict(airway: &mut HumanAirway, score: &GestureScore, dt: f64, approach: f64, stop: &PlannedSegment) -> Contact {
    let mut bank = ArticulatorBank::new();
    let mut blend = [Blended::default(); N_CONTROL];
    let mut contact = Contact {
        oral: stop.t1,
        nasal: stop.t1,
    };
    // Settle on the preceding vowel for six jaw time constants. Reset the
    // area limiter's history at the start of each independent preview.
    let steps = ((stop.t1 - approach) / dt).ceil() as i32;
    for tick in -warmup(dt)..steps {
        let t = approach + f64::from(tick) * dt;
        score.blend_all(t, &mut blend);
        bank.step(dt, Some(&blend), BASE_WEIGHT);
        if tick < 0 {
            continue;
        }
        if bank.x.velum > 0.0 {
            contact.nasal = contact.nasal.min(t);
        }
        if contact.oral == stop.t1 {
            airway.apply(&bank.x, if tick == 0 { 0.0 } else { dt });
            if t >= stop.t0 && airway.or_areas.contains(&0.0) {
                contact.oral = t;
            }
        }
    }
    contact
}

fn reinforce(
    vowel: &PlannedSegment,
    stop: &PlannedSegment,
    nasal: bool,
    tip: &Gesture,
    contact: &Contact,
) -> Option<Gesture> {
    let duration = stop.t1 - stop.t0;
    // Limit the plateau lead to half a stop or half the final vowel segment.
    // Taper on squeezed notes and on early seals, without a duration cutoff.
    let lead = duration.min(stop.t0 - vowel.t0) * 0.5;
    let start = tip.t0.max(stop.t0 - lead);
    let attack = tip.ramp_in.min(start - vowel.t0);
    let delay = contact.oral - stop.t0;
    if attack <= 0.0 || tip.ramp_in <= 0.0 || delay <= 0.0 {
        return None;
    }
    // Before N, scale support by the open fraction of T and early nasal venting.
    // Before S, even a short opening can hiss. Keep full closure while the
    // fitted timing and predicted tongue contact bound the gesture.
    let amount = if nasal {
        let exposure = delay / duration;
        let leak = ((contact.oral - contact.nasal) / velum_tau()).clamp(0.0, 1.0);
        (exposure + (1.0 - exposure) * leak) * (delay.min(attack) / tip.ramp_in)
    } else {
        1.0
    };
    let release = tip.ramp_out.min(duration * 0.5);
    let end = contact.oral.min(stop.t1 - release);
    Some(
        Gesture::new(
            start,
            end,
            attack,
            release,
            CLOSURE_WEIGHT,
            Targets::default().with(ControlKey::CLOSURE, amount),
        )
        .label("en-t"),
    )
}

fn velum_tau() -> f64 {
    1.0 / (TAU * artic_spec(ArticKey::Velum).hz)
}

fn delay_nasal(g: &mut Gesture, stop: &PlannedSegment, contact: &Contact) {
    // Aim for one velum time constant of simultaneous closure, bounded
    // by the stop's end. A sufficient natural seal needs no adjustment.
    let tau = velum_tau();
    let opening = (contact.oral + tau).min(stop.t1);
    let delay = (opening - contact.nasal).max(0.0);
    let slide = delay.min((g.t1 - g.t0).max(0.0));
    g.t0 += slide;
    // A compressed N may have less plateau than the requested shift. Fit
    // the rest into its attack, retaining at least one response time. Keep
    // its target, peak end and release intact so N can still sound.
    let remaining = delay - slide;
    if remaining > 0.0 && g.ramp_in > tau {
        // The velum itself still needs a response time to follow the target.
        // Scale the attack by the fraction of usable lead that remains.
        let fraction = (remaining / (g.ramp_in - tau)).min(1.0);
        g.ramp_in = (g.ramp_in * (1.0 - fraction)).max(tau);
    }
}

pub(super) fn adapt(
    notes: &[&NoteIn],
    segments: &[PlannedSegment],
    gestures: &mut Vec<Gesture>,
    voice: &mut HumanVoice,
    style: Option<Gesture>,
) {
    let mut index = 0;
    let mut root = 0;
    let mut airway = None;
    let mut order = Vec::new();
    let mut active: Vec<usize> = Vec::new();
    let mut cursor = 0;
    // The renderer hasn't scheduled anything yet. Reuse its empty fixed-size
    // score as scratch rather than allocating a second 16K-gesture buffer.
    let score = &mut voice.score;
    debug_assert_eq!(score.size(), 0);
    for window in segments.windows(3) {
        let [vowel, stop, next] = window else { continue };
        if stop.ipa != "t" || vowel.kind != "vowel" || !matches!(next.ipa.as_str(), "n" | "s") {
            continue;
        }
        while index + 1 < notes.len() && notes[index + 1].t <= stop.t0 + 1e-6 {
            index += 1;
            if notes[index].syl.melisma != Some(true) {
                root = index;
            }
        }
        // A melisma carries the root syllable’s coda to its final note.
        let Some(following) = notes.get(index + 1) else { break };
        let previous = &notes[root].syl;
        if !previous.word_end
            || previous.phrase_end
            || notes[index].syl.phrase_end
            || previous.coda.len() != 1
            || previous.coda[0].ipa != "t"
            || following.syl.melisma == Some(true)
            || following.syl.onset.first().is_none_or(|p| p.ipa != next.ipa)
            || next.t1 > following.t + 1e-3
            || (stop.t1 - next.t0).abs() > 1e-3
            || stop.t1 <= stop.t0
        {
            continue;
        }

        // The planner emits several overlapping tracks in different orders.
        // Sweep only the native gestures near each transition, once per phrase.
        let onset = |i: usize| gestures[i].t0 - gestures[i].ramp_in;
        if order.is_empty() {
            order.extend(0..gestures.len());
            order.sort_by(|&a, &b| onset(a).total_cmp(&onset(b)));
        }
        while cursor < order.len() && onset(order[cursor]) < stop.t1 {
            active.push(order[cursor]);
            cursor += 1;
        }
        let Some(tip) = active.iter().map(|&i| gestures[i]).find(|g| {
            g.label_str() == "t" && g.targets.get(ArticKey::TtY).is_some() && g.t0 <= stop.t0 && g.t1 >= stop.t0
        }) else {
            continue;
        };
        let approach = tip.t0 - tip.ramp_in;
        let dt = CONTROL_STEP / voice.fs_out;
        let start = approach - f64::from(warmup(dt)) * dt;
        active.retain(|&i| gestures[i].end() >= start);
        let airway = airway.get_or_insert_with(|| HumanAirway::new(voice.fs, voice.airway.body));
        if let Some(g) = style {
            score.add(g);
        }
        for &i in &active {
            score.add(gestures[i]);
        }
        let contact = predict(airway, score, dt, approach, stop);
        score.clear();
        if let Some(g) = reinforce(vowel, stop, next.ipa == "n", &tip, &contact) {
            gestures.push(g);
        }
        if next.ipa == "n"
            && let Some(&i) = active.iter().find(|&&i| {
                let g = &gestures[i];
                g.label_str() == "velum" && g.t0 <= next.t0 && g.end() >= next.t0 && g.t1 <= next.t1
            })
        {
            delay_nasal(&mut gestures[i], stop, &contact);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{State, prepare};
    use chimera::anatomy::human::BodyMix;
    use serde_json::json;

    fn transition(body: BodyMix, bpm: f64, next: &str, enabled: bool) -> (Vec<Gesture>, f64, f64, f64, f64) {
        // T falls on a held sixteenth, as in the old 108/110 BPM discontinuity.
        let beat = 60.0 / bpm;
        let req = json!({"song": {
            "language": if enabled {"en"} else {""}, "body": body,
            "notes": [
                {"t":0.4, "dur":beat, "midi":62, "syl":{"text":"x","onset":[],"nucleus":{"ipa":"ʌ"},
                  "coda":[{"ipa":"t"}],"wordEnd":true}},
                {"t":0.4+beat, "dur":beat/4.0, "midi":64, "syl":{"text":"~","onset":[],"nucleus":{"ipa":"ʌ"},
                  "coda":[],"melisma":true}},
                {"t":0.4+beat*1.25, "dur":beat, "midi":65, "syl":{"text":"y","onset":[{"ipa":next}],
                  "nucleus":{"ipa":"a"},"coda":[],"wordEnd":true}}
            ]
        }});
        let mut state = State::default();
        let plan = prepare(&mut state, &req).unwrap();
        let segments = plan["segments"].as_array().unwrap();
        let i = segments.iter().position(|s| s["ipa"] == "t").unwrap();
        let start = segments[i - 1]["t0"].as_f64().unwrap();
        let end = segments[i]["t1"].as_f64().unwrap();
        let prepared = state.song.unwrap();
        let gestures = prepared.phrases.into_iter().next().unwrap().gestures;
        assert_eq!(prepared.voice.score.size(), 0);
        assert_eq!(plan["gestures"], gestures.len());
        (
            gestures,
            start,
            end,
            segments[i]["t0"].as_f64().unwrap(),
            segments[i + 1]["t1"].as_f64().unwrap(),
        )
    }

    #[test]
    fn constrained_to_final_vowel_and_stop_across_tempos() {
        for body in [BodyMix::MALE, BodyMix::FEMALE, BodyMix::CHILD, BodyMix::new(0.35, 0.25)] {
            for onset in ["n", "s"] {
                let mut amounts = vec![];
                let mut durations = vec![];
                for bpm in [
                    60., 80., 90., 100., 108., 110., 112., 114., 115., 116., 120., 130., 150., 180.,
                ] {
                    let (gs, lo, hi, ..) = transition(body, bpm, onset, true);
                    let mut adjustments = gs.iter().filter(|g| g.label_str() == "en-t");
                    let g = adjustments.next().expect("missing closure");
                    assert!(adjustments.next().is_none());
                    assert!(g.t0 - g.ramp_in >= lo - 1e-9 && g.t0 <= g.t1 && g.end() <= hi + 1e-9);
                    let amount = g.targets.get(ControlKey::CLOSURE).unwrap();
                    assert!(amount > 0.0 && amount <= 1.0);
                    amounts.push(amount);
                    durations.push(g.end() - (g.t0 - g.ramp_in));
                    if onset == "n" {
                        let v = gs.iter().find(|g| g.label_str() == "velum").unwrap();
                        assert!(v.t0 <= v.t1);
                    }
                }
                if onset == "s" {
                    assert!(amounts.iter().all(|&amount| amount == 1.0));
                    assert!(durations.last().unwrap() < &durations[0]);
                } else {
                    assert!((amounts[4] - amounts[5]).abs() < 0.15);
                    assert!(amounts.last().unwrap() < &amounts[0]);
                }
            }
        }
    }

    #[test]
    fn anatomy_changes_coordination_without_moving_the_release() {
        let mut shifts = Vec::new();
        for body in [BodyMix::MALE, BodyMix::FEMALE, BodyMix::CHILD] {
            let velum = |enable| {
                transition(body, 100., "n", enable)
                    .0
                    .into_iter()
                    .find(|g| g.label_str() == "velum")
                    .unwrap()
            };
            let (a, b) = (velum(false), velum(true));
            assert!(b.t0 > a.t0);
            assert_eq!(a.t1, b.t1);
            assert_eq!(a.ramp_out, b.ramp_out);
            assert_eq!(a.targets.get(ArticKey::Velum), b.targets.get(ArticKey::Velum));
            shifts.push(b.t0 - a.t0);
        }
        assert!(shifts.iter().any(|d| (d - shifts[0]).abs() > 1e-6), "{shifts:?}");
    }

    #[test]
    fn airway_seals_then_reopens_for_n_even_on_a_short_note() {
        for body in [BodyMix::MALE, BodyMix::FEMALE, BodyMix::CHILD] {
            for bpm in [100., 110., 150., 180.] {
                let (gestures, _, end, start, next_end) = transition(body, bpm, "n", true);
                let mut voice = HumanVoice::new(48_000., body.body(), 2);
                voice.schedule(&gestures);
                let mut sealed = false;
                let mut reopened = false;
                // Inspect the actual synthesizer on each native control tick.
                let mut block = [0.0; CONTROL_STEP as usize];
                while voice.clock < next_end {
                    let t = voice.clock;
                    voice.render(&mut block);
                    let port = voice.airway.frame.as_ref().unwrap().velum_port;
                    if (start..end).contains(&t) {
                        sealed |= voice.airway.or_areas.contains(&0.0) && port == 0.0;
                    }
                    if t >= end {
                        reopened |= port > 0.0;
                    }
                }
                assert!(
                    sealed && reopened,
                    "{body:?} {bpm} BPM, seal {sealed}, release {reopened}"
                );
            }
        }
    }
}
