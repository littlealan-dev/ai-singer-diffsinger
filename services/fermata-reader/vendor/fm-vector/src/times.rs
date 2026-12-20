//! Each staff's own time. A score mostly prints one time signature on every staff, but a staff
//! may be in a time of its own (a piano in 6/8 under a voice in 2/4): each staff's printed
//! signature is read, and a staff that prints none where another does keeps the time it had.
//! The score's time is its top staff's; the text says a staff's own where it differs
//! (`time P 6/8`), and each staff's bars are as long as its own time says.

use std::collections::BTreeMap;

use crate::frac::Q;
use crate::page::{Glyph, Staff};
use crate::read::{on_staff_for_time, time_of};
use crate::smufl;
use crate::staff::Res;

/// A time as read: its beats and beat unit.
pub type Time = (i64, i64);

/// What a system shows of its times.
pub struct Seen<'a> {
    pub staff_glyphs: &'a [Vec<Glyph>],
    pub staves: &'a [Staff],
    pub names: &'a [String],
    /// Where the system's first note or rest stands.
    pub first_event: f64,
    /// The bars' edges: the system's left, then each bar's right.
    pub edges: &'a [f64],
    /// The right edges of every staff's notes and rests.
    pub ev_x: &'a [f64],
    pub sp: f64,
    /// The page's notehead size (`on_staff_for_time`).
    pub size: f64,
}

/// A time printed as a sign: `common` (the C) or `cut` (the cut C); none where as numbers.
pub type Sign = Option<&'static str>;

/// A time as the format writes it: its sign's name, or its numbers.
pub fn said(t: Time, sign: Sign) -> String {
    match sign {
        Some(name) => name.to_string(),
        None => format!("{}/{}", t.0, t.1),
    }
}

/// What the systems before left.
pub struct Before<'a> {
    pub score: Time,
    pub staves: &'a BTreeMap<String, Time>,
    /// staff -> the sign its time is printed as, where it is (the score's under no name).
    pub signs: &'a BTreeMap<String, &'static str>,
    /// Whether the score has been seen to print a time signature on every staff.
    pub every: bool,
    /// The score's top staff.
    pub top: &'a str,
}

/// A system's times.
#[derive(Clone, Debug, PartialEq)]
pub struct Times {
    /// staff -> bar -> its time.
    pub at: Vec<Vec<Time>>,
    /// bar -> the score's time.
    pub score: Vec<Time>,
    /// Each staff's time before the system's first bar.
    pub before: Vec<Time>,
    pub every: bool,
    /// staff -> bar -> the sign its time is printed as; bar -> the score's.
    pub signs: Vec<Vec<Sign>>,
    pub score_signs: Vec<Sign>,
}

/// The time signature printed on staff `i` between `lo` and `hi`, if any.
fn printed(s: &Seen, i: usize, lo: f64, hi: f64) -> Option<Res<(Time, Sign)>> {
    let (top, bottom) = (s.staves[i].top(), s.staves[i].bottom());
    let ts: Vec<&Glyph> = s.staff_glyphs[i]
        .iter()
        // (on the staff: a multi-bar rest's count stands off it, in the same digits)
        .filter(|g| smufl::is_time(g.code) && lo <= g.x0 && g.x0 < hi)
        .filter(|g| on_staff_for_time(g, top, bottom, s.sp, s.size))
        .collect();
    let sign = (ts
        .iter()
        .find(|g| g.code == smufl::COMMON)
        .map(|_| "common"))
    .or_else(|| ts.iter().find(|g| g.code == smufl::CUT).map(|_| "cut"));
    (!ts.is_empty()).then(|| {
        time_of(&ts).map(|t| match sign {
            // the C and the cut C of old music say the beat, and its editions bar two wholes
            // under either: no bar of 4/4 or 2/2 holds a breve or two whole notes one after the
            // other, so where the system has such a bar the sign is 4/2, and written so
            Some(_) if holds_two_wholes(s) => ((4, 2), None),
            _ => (t, sign),
        })
    })
}

/// Whether a system has a bar of two wholes: a breve (a note, or a rest), or on one staff two
/// whole notes one after the other between two barlines.
fn holds_two_wholes(s: &Seen) -> bool {
    let breve = |g: &Glyph| g.code == 0xE0A0 || g.code == 0xE4E2;
    if s.staff_glyphs.iter().flatten().any(breve) {
        return true;
    }
    s.staff_glyphs.iter().any(|gs| {
        s.edges.windows(2).any(|e| {
            let mut xs: Vec<f64> = gs
                .iter()
                .filter(|g| g.code == 0xE0A2 && e[0] < g.x0 && g.x0 < e[1])
                .map(|g| g.x0)
                .collect();
            xs.sort_by(f64::total_cmp);
            xs.windows(2).any(|w| w[1] - w[0] > 1.5 * s.sp)
        })
    }) || holds_more_in_open_heads(s)
}

/// Or a bar in which two staves each have whole and half notes, one after the other, of two
/// wholes together (a whole and two halves; four halves): what a bar of 4/2 holds. Less says
/// nothing, for on one staff two voices' notes may stand at three places in a bar of four
/// quarters (a whole, and a half entering on its second beat); a system of one staff says it
/// alone. Heads within a space and a half of the one before are a chord's, or two voices' on
/// one beat, and count once, as the longer.
fn holds_more_in_open_heads(s: &Seen) -> bool {
    let over = |gs: &Vec<Glyph>, e: &[f64]| {
        let mut heads: Vec<(f64, i64)> = gs
            .iter()
            .filter(|g| e[0] < g.x0 && g.x0 < e[1])
            .filter_map(|g| match g.code {
                0xE0A2 => Some((g.x0, 4)),
                0xE0A3 => Some((g.x0, 2)),
                _ => None,
            })
            .collect();
        heads.sort_by(|a, b| a.0.total_cmp(&b.0));
        let mut held = 0;
        let mut last: Option<(f64, i64)> = None;
        for (x, q) in heads {
            match last {
                Some((at, was)) if x - at <= 1.5 * s.sp => held += (q - was).max(0),
                _ => held += q,
            }
            last = Some((
                x,
                q.max(last.filter(|l| x - l.0 <= 1.5 * s.sp).map_or(0, |l| l.1)),
            ));
        }
        held >= 8
    };
    let need = s.staff_glyphs.len().min(2);
    s.edges
        .windows(2)
        .any(|e| s.staff_glyphs.iter().filter(|gs| over(gs, e)).count() >= need)
}

/// Each staff's time through a system. A signature at the system's start stands before its first
/// note; one inside it after the last note of the bar before (perhaps before a repeat's barline)
/// and before the bar's first note. Until the score has printed a signature on every staff at
/// once, the top staff's is every staff's (a lead sheet's large signature is printed once).
pub fn read(s: &Seen, was: &Before) -> Res<Times> {
    let n = s.names.len();
    let bars = s.edges.len().saturating_sub(1);
    let before: Vec<Time> = (s.names.iter())
        .map(|name| was.staves.get(name).copied().unwrap_or(was.score))
        .collect();
    // (a staff with no time of its own so far has the score's, and its sign)
    let mut now: Vec<(Time, Sign)> = (s.names.iter().zip(&before))
        .map(|(name, t)| {
            let whose = match was.staves.contains_key(name) {
                true => name.as_str(),
                false => "",
            };
            (*t, was.signs.get(whose).copied())
        })
        .collect();
    let mut score = (was.score, was.signs.get("").copied());
    let mut every = was.every;
    let mut out = Times {
        at: vec![Vec::new(); n],
        score: Vec::new(),
        before,
        every,
        signs: vec![Vec::new(); n],
        score_signs: Vec::new(),
    };
    for b in 0..bars {
        let (lo, hi) = if b == 0 {
            (f64::MIN, s.first_event)
        } else {
            let within = |a: f64, z: f64| s.ev_x.iter().copied().filter(move |&x| a < x && x < z);
            (
                within(s.edges[b - 1], s.edges[b]).fold(s.edges[b - 1], f64::max),
                within(s.edges[b], s.edges[b + 1]).fold(s.edges[b + 1], f64::min),
            )
        };
        let mut found: Vec<Option<(Time, Sign)>> = Vec::new();
        for i in 0..n {
            found.push(match printed(s, i, lo, hi) {
                Some(t) if i == 0 => Some(t?),
                // (one that cannot be made out on a lower staff is as the top staff's)
                Some(t) => t.ok().or(found[0]),
                None => None,
            });
        }
        every |= n > 1 && found.iter().all(|f| f.is_some());
        if !every {
            if let Some(t) = found[0] {
                now.fill(t);
                score = t;
            }
        } else {
            for (i, f) in found.iter().enumerate() {
                now[i] = f.unwrap_or(now[i]);
            }
            let alike =
                (found.iter()).all(|f| f.is_some() && f.map(|t| t.0) == found[0].map(|t| t.0));
            if s.names[0] == was.top {
                score = now[0];
            } else if alike {
                // (the top staff is not printed here: a signature on every staff is the score's)
                score = now[0];
            }
        }
        for (i, t) in now.iter().enumerate() {
            out.at[i].push(t.0);
            out.signs[i].push(t.1);
        }
        out.score.push(score.0);
        out.score_signs.push(score.1);
    }
    out.every = every;
    Ok(out)
}

/// A bar's length in a time, in quarters.
pub fn bar_len(t: Time) -> Q {
    Q::new(4 * t.0, t.1)
}

/// The lines that say each staff's own time in a bar: `names` the staves in order, `now` each
/// one's time in the bar and `before` in the bar before, `score` the score's time and whether
/// the bar says it anew (`said`: the score's line makes every staff's time the score's again,
/// so a staff that keeps its own says it again). A part whose staves are all in one time says
/// it once (`time P 6/8`), else each staff its own (`time P.2 6/8`).
pub fn own_lines(
    names: &[String],
    (now, signs): (&[Time], &[Sign]),
    before: &[Time],
    score: Time,
    said: bool,
) -> Vec<String> {
    let sign = |i: usize| signs.get(i).copied().flatten();
    let part = |n: &str| n.split('.').next().unwrap_or(n).to_string();
    let needs = |i: usize| match said {
        true => now[i] != score,
        false => now[i] != before[i],
    };
    let mut lines = Vec::new();
    let mut i = 0;
    while i < names.len() {
        let p = part(&names[i]);
        let end = (i..names.len())
            .find(|&j| part(&names[j]) != p)
            .unwrap_or(names.len());
        if (i..end).any(needs) {
            if (i..end).all(|j| now[j] == now[i]) {
                lines.push(format!("time {p} {}", self::said(now[i], sign(i))));
            } else {
                for j in (i..end).filter(|&j| needs(j)) {
                    lines.push(format!("time {} {}", names[j], self::said(now[j], sign(j))));
                }
            }
        }
        i = end;
    }
    lines
}

/// What the text has said of something each staff has (its key): the score's, and each staff's
/// own where it has one. The lines a bar needs for every staff to have what it should
/// (`want`), `common` being what most have: nothing where each has it already; the score's line
/// where that is no longer `common` (it makes every staff's the score's again), then the own
/// lines of those that differ; else only the own lines of those that changed. A part whose
/// staves all want one thing says it once. `say`: a line for the score (`None`) or for a part
/// or staff by name.
pub fn lines_for<T: Copy + PartialEq>(
    names: &[String],
    want: &[T],
    common: T,
    (score, own): (&mut T, &mut [Option<T>]),
    say: &dyn Fn(Option<&str>, T) -> String,
) -> Vec<String> {
    let part = |n: &str| n.split('.').next().unwrap_or(n).to_string();
    let has = |i: usize, score: T, own: &[Option<T>]| own[i].unwrap_or(score);
    let mut lines = Vec::new();
    if (0..names.len()).all(|i| has(i, *score, own) == want[i]) {
        return lines;
    }
    // (said again where every staff changes to it from a key of its own: one line for all)
    let all_change = (0..names.len()).all(|i| want[i] == common && has(i, *score, own) != common);
    if common != *score || all_change {
        lines.push(say(None, common));
        *score = common;
        own.fill(None);
    }
    let mut i = 0;
    while i < names.len() {
        let p = part(&names[i]);
        let end = (i..names.len())
            .find(|&j| part(&names[j]) != p)
            .unwrap_or(names.len());
        if (i..end).any(|j| has(j, *score, own) != want[j]) {
            if (i..end).all(|j| want[j] == want[i]) {
                lines.push(say(Some(&p), want[i]));
                own[i..end].fill(Some(want[i]));
            } else {
                for j in i..end {
                    if has(j, *score, own) != want[j] {
                        lines.push(say(Some(&names[j]), want[j]));
                        own[j] = Some(want[j]);
                    }
                }
            }
        }
        i = end;
    }
    lines
}

/// How much longer the top staff's bar is than staff `i`'s: a start on staff `i`, times this, is
/// where it stands in the top staff's time (a beat of one against a beat of the other).
pub fn scales(times: &[Time]) -> Vec<Q> {
    (times.iter())
        .map(|t| bar_len(times[0]) / bar_len(*t))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn staff(top: f64) -> Staff {
        Staff {
            lines: [0.0, 10.0, 20.0, 30.0, 40.0].map(|y| top + y),
            left: 0.0,
            right: 400.0,
            breaks: Vec::new(),
        }
    }

    fn digit(d: u32, x: f64, y: f64) -> Glyph {
        Glyph {
            code: 0xE080 + d,
            x0: x,
            x1: x + 8.0,
            y,
            size: 10.0,
        }
    }

    fn sig(n: u32, d: u32, x: f64, top: f64) -> Vec<Glyph> {
        vec![digit(n, x, top + 10.0), digit(d, x, top + 30.0)]
    }

    fn seen<'a>(
        glyphs: &'a [Vec<Glyph>],
        staves: &'a [Staff],
        names: &'a [String],
        edges: &'a [f64],
    ) -> Seen<'a> {
        Seen {
            staff_glyphs: glyphs,
            staves,
            names,
            first_event: 60.0,
            edges,
            ev_x: &[100.0, 250.0],
            sp: 10.0,
            size: 10.0,
        }
    }

    #[test]
    fn a_staff_with_no_signature_where_another_changes_keeps_its_time() {
        // every staff opens in 6/8; in the second bar the voice alone turns to 2/4
        let staves = [staff(0.0), staff(100.0), staff(200.0)];
        let names: Vec<String> = ["V", "P.1", "P.2"].map(String::from).to_vec();
        let mut glyphs: Vec<Vec<Glyph>> =
            (0..3).map(|i| sig(6, 8, 30.0, 100.0 * i as f64)).collect();
        glyphs[0].extend(sig(2, 4, 210.0, 0.0));
        let edges = [0.0, 200.0, 400.0];
        let none = BTreeMap::new();
        let was = Before {
            score: (4, 4),
            staves: &none,
            signs: &BTreeMap::new(),
            every: false,
            top: "V",
        };
        let t = read(&seen(&glyphs, &staves, &names, &edges), &was).unwrap();
        assert!(t.every);
        assert_eq!(t.score, vec![(6, 8), (2, 4)]);
        assert_eq!(t.at[0], vec![(6, 8), (2, 4)]);
        assert_eq!(t.at[1], vec![(6, 8), (6, 8)]);
        assert_eq!(t.at[2], vec![(6, 8), (6, 8)]);
        // the score's line makes every staff's time 2/4, so the piano says its own again
        assert_eq!(
            own_lines(
                &names,
                (&[(2, 4), (6, 8), (6, 8)], &[]),
                &[(6, 8); 3],
                (2, 4),
                true
            ),
            vec!["time P 6/8"]
        );
        // and says nothing while nothing changes
        let held = [(2, 4), (6, 8), (6, 8)];
        assert!(own_lines(&names, (&held, &[]), &held, (2, 4), false).is_empty());
        // a bar of the piano's is three quarters against the voice's two
        assert_eq!(scales(&held), vec![Q::ONE, Q::new(2, 3), Q::new(2, 3)]);
    }

    #[test]
    fn a_signature_printed_once_is_every_staffs() {
        // a lead sheet's large signature on the top staff alone: the other staves take it
        let staves = [staff(0.0), staff(100.0)];
        let names: Vec<String> = ["P.1", "P.2"].map(String::from).to_vec();
        let glyphs = vec![sig(3, 4, 30.0, 0.0), Vec::new()];
        let edges = [0.0, 400.0];
        let none = BTreeMap::new();
        let was = Before {
            score: (4, 4),
            staves: &none,
            signs: &BTreeMap::new(),
            every: false,
            top: "P.1",
        };
        let t = read(&seen(&glyphs, &staves, &names, &edges), &was).unwrap();
        assert!(!t.every);
        assert_eq!(t.at, vec![vec![(3, 4)], vec![(3, 4)]]);
    }

    #[test]
    fn a_staff_in_its_own_key_says_so_once() {
        let names: Vec<String> = ["V", "P.1", "P.2"].map(String::from).to_vec();
        let say = |who: Option<&str>, k: i32| match who {
            Some(n) => format!("key {n} {k} major"),
            None => format!("key {k} major"),
        };
        // the score in three flats, the piano's lower staff printed with none
        let (mut score, mut own) = (-3, vec![None; 3]);
        let want = [-3, -3, 0];
        let lines = lines_for(&names, &want, -3, (&mut score, &mut own), &say);
        assert_eq!(lines, vec!["key P.2 0 major"]);
        // nothing more while nothing changes
        assert!(lines_for(&names, &want, -3, (&mut score, &mut own), &say).is_empty());
        // the score turns to two sharps, the lower staff keeps its own: it says so again
        let want = [2, 2, 0];
        let lines = lines_for(&names, &want, 2, (&mut score, &mut own), &say);
        assert_eq!(lines, vec!["key 2 major", "key P.2 0 major"]);
        assert_eq!((score, own.clone()), (2, vec![None, None, Some(0)]));
        // every staff changed inside a bar (`\\key:1` on each line): each has its own, and
        // the bars after say nothing
        own.fill(Some(1));
        assert!(lines_for(&names, &[1, 1, 1], 1, (&mut score, &mut own), &say).is_empty());
        // every staff back to the score's key: its line, once
        let lines = lines_for(&names, &[2, 2, 2], 2, (&mut score, &mut own), &say);
        assert_eq!(lines, vec!["key 2 major"]);
        assert_eq!(own, vec![None; 3]);
        // one staff alone back to it: its own line, the others' staves print nothing new
        own[0] = Some(0);
        let lines = lines_for(&names, &[2, 2, 2], 2, (&mut score, &mut own), &say);
        assert_eq!(lines, vec!["key V 2 major"]);
        // a transposing part in a key of its own
        let names: Vec<String> = ["Cl", "P.1", "P.2"].map(String::from).to_vec();
        let (mut score, mut own) = (0, vec![None; 3]);
        let lines = lines_for(&names, &[2, 0, 0], 0, (&mut score, &mut own), &say);
        assert_eq!(lines, vec!["key Cl 2 major"]);
    }

    #[test]
    fn a_cut_c_over_a_system_with_a_breve_is_four_two() {
        // the cut C on one staff; a breve rest in the system: two wholes to the bar, as editions
        // of old music bar it. With no breve the sign is 2/2 as ever
        let staves = [staff(0.0)];
        let names: Vec<String> = ["V"].map(String::from).to_vec();
        let g = |code: u32, x: f64| Glyph {
            code,
            x0: x,
            x1: x + 8.0,
            y: 20.0,
            size: 10.0,
        };
        let edges = [0.0, 200.0];
        let none = BTreeMap::new();
        let was = Before {
            score: (4, 4),
            staves: &none,
            signs: &BTreeMap::new(),
            every: false,
            top: "V",
        };
        let plain = vec![vec![g(smufl::CUT, 30.0), g(0xE0A2, 80.0)]];
        let t = read(&seen(&plain, &staves, &names, &edges), &was).unwrap();
        assert_eq!((t.score[0], t.score_signs[0]), ((2, 2), Some("cut")));
        let old = vec![vec![g(smufl::CUT, 30.0), g(0xE4E2, 80.0)]];
        let t = read(&seen(&old, &staves, &names, &edges), &was).unwrap();
        assert_eq!((t.score[0], t.score_signs[0]), ((4, 2), None));
        assert_eq!(said(t.score[0], t.score_signs[0]), "4/2");
        // a whole note and two half notes one after the other are a bar of two wholes; a whole
        // note with a half note at its place and another after it is not
        let more = vec![vec![
            g(smufl::CUT, 30.0),
            g(0xE0A2, 80.0),
            g(0xE0A3, 120.0),
            g(0xE0A3, 160.0),
        ]];
        let t = read(&seen(&more, &staves, &names, &edges), &was).unwrap();
        assert_eq!(t.score[0], (4, 2));
        let chord = vec![vec![
            g(smufl::CUT, 30.0),
            g(0xE0A2, 80.0),
            g(0xE0A3, 81.0),
            g(0xE0A3, 140.0),
        ]];
        let t = read(&seen(&chord, &staves, &names, &edges), &was).unwrap();
        assert_eq!(t.score[0], (2, 2));
    }

    #[test]
    fn a_time_printed_as_a_sign_is_said_by_its_name() {
        // the C on both staves, then the cut C on both in the second bar
        let staves = [staff(0.0), staff(100.0)];
        let names: Vec<String> = ["P.1", "P.2"].map(String::from).to_vec();
        let sign = |code: u32, x: f64, top: f64| Glyph {
            code,
            x0: x,
            x1: x + 8.0,
            y: top + 20.0,
            size: 10.0,
        };
        let glyphs: Vec<Vec<Glyph>> = [0.0, 100.0]
            .iter()
            .map(|&top| vec![sign(smufl::COMMON, 30.0, top), sign(smufl::CUT, 210.0, top)])
            .collect();
        let edges = [0.0, 200.0, 400.0];
        let none = BTreeMap::new();
        let was = Before {
            score: (4, 4),
            staves: &none,
            signs: &BTreeMap::new(),
            every: false,
            top: "P.1",
        };
        let t = read(&seen(&glyphs, &staves, &names, &edges), &was).unwrap();
        assert_eq!(t.score, vec![(4, 4), (2, 2)]);
        assert_eq!(t.score_signs, vec![Some("common"), Some("cut")]);
        assert_eq!(said(t.score[0], t.score_signs[0]), "common");
        assert_eq!(said(t.score[1], t.score_signs[1]), "cut");
        assert_eq!(said((3, 4), None), "3/4");
        // the system after is in the cut C still, though it prints nothing
        let signs: BTreeMap<String, &'static str> = [(String::new(), "cut")].into_iter().collect();
        let was = Before {
            score: (2, 2),
            staves: &none,
            signs: &signs,
            every: true,
            top: "P.1",
        };
        let t = read(
            &seen(&[Vec::new(), Vec::new()], &staves, &names, &edges),
            &was,
        )
        .unwrap();
        assert_eq!(t.score_signs, vec![Some("cut"), Some("cut")]);
        assert_eq!(t.signs[1], vec![Some("cut"), Some("cut")]);
    }

    #[test]
    fn one_staff_of_a_part_in_its_own_time_says_so_alone() {
        let names: Vec<String> = ["V", "P.1", "P.2"].map(String::from).to_vec();
        assert_eq!(
            own_lines(
                &names,
                (&[(2, 4), (2, 4), (6, 8)], &[]),
                &[(2, 4); 3],
                (2, 4),
                false
            ),
            vec!["time P.2 6/8"]
        );
    }
}
