//! The whole score, system by system: bars and barlines, key and time, every staff's chords in
//! their voices, ties, slurs, dynamics and marks, and the words; each system compiled after the
//! ones before it, so what is written always opens.

use std::collections::{BTreeMap, BTreeSet};

use crate::frac::Q;
use crate::jumps;
use crate::layout::{self, Kind, Part, System};
use crate::lyrics;
use crate::marks;
use crate::page::{Glyph, Page, Staff};
use crate::smufl;
use crate::staff::{read_staff_bar, voices_of, Ev, Res, Untaken};
use crate::write::write_voice_across;

/// A PDF read whole.
#[derive(Clone, Debug)]
#[cfg_attr(feature = "serde", derive(serde::Serialize, serde::Deserialize))]
pub struct Reading {
    /// The score as `.fmn` text (docs/transcribing.md).
    pub fmn: String,
    /// The score compiled.
    pub musicxml: String,
    pub systems: usize,
    pub bars: usize,
    pub notes: usize,
    pub syllables: usize,
    /// What was read only in part, said for the person (words left off a bar, ...).
    pub notices: Vec<String>,
    /// The staves' bars that could not be read: each is written as a bar's rest, for a person
    /// (or another reader) to fill in.
    pub unread: Vec<Unread>,
    /// With `FMV_OPTIONS` set, each unread (or flagged) staff's bar's options, a line of JSON
    /// each (`options.rs`); else none.
    pub options: Vec<String>,
    /// (what each staff's bar was seen as, kept for the options)
    #[cfg_attr(feature = "serde", serde(skip))]
    pub(crate) seen: BTreeMap<(i64, String), crate::options::Seen>,
    /// (where each staff's bar is, the system each bar is in, and, for a review, every note's
    /// place: `review.rs`)
    #[cfg_attr(feature = "serde", serde(skip))]
    pub(crate) places: BTreeMap<(i64, String), Place>,
    #[cfg_attr(feature = "serde", serde(skip))]
    pub(crate) bar_systems: BTreeMap<i64, usize>,
    #[cfg_attr(feature = "serde", serde(skip))]
    pub(crate) marks: Vec<crate::review::NoteMark>,
}

/// A staff's bar that could not be read.
#[derive(Clone, Debug, PartialEq)]
#[cfg_attr(feature = "serde", derive(serde::Serialize, serde::Deserialize))]
pub struct Unread {
    /// The bar's number as written in the score read.
    pub bar: i64,
    /// The staff, as the score names it (`P.2`).
    pub staff: String,
    pub why: String,
    /// Where the bar is and what was seen in it, for whoever reads it instead (a person, or a
    /// reader of its picture). None where the bar was lost before its place was known.
    pub place: Option<Place>,
    /// The same bar on the part's other staves (a piano's other hand), read or not, by staff: a
    /// note set between two staves, or beamed from one to the other, may have been given to
    /// either.
    pub beside: Vec<(String, Place)>,
}

/// A staff's bar on its page, and the notes and rests seen in it. Their pitches are sure (a
/// notehead's place on its staff); what could not be made out is how they share the bar's time.
#[derive(Clone, Debug, PartialEq)]
#[cfg_attr(feature = "serde", derive(serde::Serialize, serde::Deserialize))]
pub struct Place {
    /// The page, from 1.
    pub page: usize,
    /// The bar's left and right edges and the staff's top and bottom lines, in points from the
    /// page's top left.
    pub x0: f64,
    pub x1: f64,
    pub y0: f64,
    pub y1: f64,
    /// The bar's time, as beats and beat unit.
    pub time: (i64, i64),
    /// What stands in the bar, left to right: each chord or rest with its place across the bar
    /// (in staff spaces from its left edge), its noteheads' pitches as written on the staff
    /// (without their accidentals), its length by head, flags, beams and dots (in quarters), and
    /// its stem.
    pub seen: Vec<String>,
}

/// Why a PDF, or one of its systems, could not be read from its vectors.
#[derive(Clone, Debug, PartialEq)]
#[cfg_attr(feature = "serde", derive(serde::Serialize, serde::Deserialize))]
pub struct Refusal {
    /// The system (1-based) and its page (1-based), when one system is the reason.
    pub system: Option<(usize, usize)>,
    pub why: String,
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.system {
            Some((s, p)) => write!(f, "system {s} (page {p}): {}", self.why),
            None => f.write_str(&self.why),
        }
    }
}

impl std::error::Error for Refusal {}

fn refuse(why: impl Into<String>) -> Refusal {
    Refusal {
        system: None,
        why: why.into(),
    }
}

/// What carries from one system to the next.
#[derive(Default)]
struct Carry {
    fifths: i32,
    /// staff -> its own key (`None`: a signature that could not be made out).
    staff_keys: BTreeMap<String, Option<i32>>,
    /// The key the text so far has said for the score, and for each staff that has its own.
    said_key: Option<i32>,
    own_keys: BTreeMap<String, i32>,
    /// The score prints its key signature at every system's start.
    reprints: bool,
    time: (i64, i64),
    /// staff -> its own time, as the text so far leaves it (`times::Times`).
    staff_times: BTreeMap<String, (i64, i64)>,
    /// staff -> the sign its time is printed as (`common`, `cut`); the score's under no name.
    time_signs: BTreeMap<String, &'static str>,
    /// The score prints its time signatures on every staff, so a staff with none where
    /// another has one keeps its time.
    every_staff_times: bool,
    /// The score's top staff: its time is the score's.
    top: String,
    clef: BTreeMap<String, &'static str>,
    /// (staff, voice) -> {place: alteration} tied over the system's end.
    ties: BTreeMap<(String, usize), BTreeMap<i32, i32>>,
    /// staff -> slurs open over the system's end.
    slurs: BTreeMap<String, u32>,
    /// staff -> the stem of the note the last of them leaves (its voice).
    slur_stems: BTreeMap<String, Option<bool>>,
    /// A repeat's start at the end of the system before.
    starts_with: Option<&'static str>,
    next_bar: i64,
    /// Words: whether verse 1's last syllable is held on, and the places tied into a voice's next note.
    held: bool,
    lyric_ties: BTreeMap<String, BTreeSet<i32>>,
    /// Hairpins, the pedal and ottava lines open over the system's end.
    open: marks::Open,
    /// The ending whose bracket runs on over the system's end.
    ending: Option<String>,
    /// staff -> the notes of tuplets read on it in the systems before (the last few): an unmarked
    /// run shaped like one is that tuplet again ("simile").
    tupleted: BTreeMap<String, Vec<Ev>>,
    /// Whether a staff's bar that cannot be read is left as a rest (and listed here) or refuses
    /// the PDF.
    partial: bool,
    unread: Vec<Unread>,
    /// Every staff's bar read so far, by number and staff: its place.
    places: BTreeMap<(i64, String), Place>,
    /// (a system's first bar, staff) -> the alterations in force on the staff's places at the end
    /// of the bar before it: what a tie into the system from a note not found carries.
    altered: BTreeMap<(i64, String), BTreeMap<i32, i32>>,
    /// (a system's first bar, staff) -> the places of each voice's last note in the bar before
    /// it, where that bar was read with notes: the notes a tie into the system can come from.
    ended: BTreeMap<(i64, String), BTreeSet<i32>>,
    /// The bars that run on over a system's end (`longbars.rs`).
    runs: crate::longbars::RunsOn,
    /// Every staff's bar as it stood and was read, for the bars that stand again (`repeats.rs`).
    twins: crate::repeats::Twins,
    /// With `FMV_OPTIONS` set, what each staff's bar was seen as (`options.rs`).
    seen: BTreeMap<(i64, String), crate::options::Seen>,
    /// The system being read (0-based) and its page, the system of each bar, and for a review
    /// each note read (`review.rs`).
    system: usize,
    page: usize,
    bar_systems: BTreeMap<i64, usize>,
    marks: Vec<crate::review::NoteMark>,
}

/// Where a system ends inside a bar: notes or rests stand after its last barline, and the bar
/// goes on in the next system. The staves' end then closes a bar of its own here, as the
/// program that set it counts it; without it that music would be lost unseen.
fn open_end(staff_glyphs: &[Vec<Glyph>], groups: &[Vec<f64>], right: f64, sp: f64) -> Option<f64> {
    let last = *groups.last()?.last()?;
    let after = staff_glyphs.iter().flatten().any(|g| {
        (smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
            && g.x0 > last + sp
            && g.x1 < right
    });
    (after && right - last > 3.0 * sp).then_some(right)
}

/// A clef glyph's clef on its staff, by the line it is set on (`smufl::clef_on`).
fn clef_of(g: &Glyph, st: &Staff) -> Option<&'static str> {
    smufl::clef_on(g.code, (st.bottom() - g.y) / st.sp() + 1.0)
}

/// Where the music of a piece's first system starts, when something is set before it: an edition
/// of old music prints each voice's first notes in the source's own clef on a short staff before
/// the system (an incipit), or the voice's range as two noteheads before the clef. The system's
/// own clefs stand in a column, one on every staff; where a notehead or a rest stands before the
/// rightmost such column in the system's first third, what is before the column is not the
/// piece's music. An incipit's staves end before the system's begin and stand each alone, or in
/// the source's clefs: where a line joins the system's staves before those notes and every staff
/// has there the clef it has in the system, they are a first bar set apart, and music. A range's notes stand before their staff's first clef with no barline after them (a
/// line at a notehead is a stem, or the line joining the range's two notes): after a clef, or
/// with a barline, they are a first bar, and the clefs are said again after it. None where
/// nothing is before the clefs.
fn prefatory_end(
    pg: &Page,
    staff_glyphs: &[Vec<Glyph>],
    staves: &[Staff],
    left: f64,
    right: f64,
) -> Option<f64> {
    let sp = staves[0].sp();
    let clefs: Vec<Vec<f64>> = staff_glyphs
        .iter()
        .zip(staves)
        .map(|(gs, st)| {
            gs.iter()
                .filter(|g| clef_of(g, st).is_some() && g.x0 < left + (right - left) / 3.0)
                .map(|g| g.x0)
                .collect()
        })
        .collect();
    let column = clefs[0]
        .iter()
        .filter(|&&x| {
            clefs
                .iter()
                .all(|xs| xs.iter().any(|&o| (o - x).abs() < 1.0 * sp))
        })
        .cloned()
        .fold(f64::MIN, f64::max);
    if column == f64::MIN {
        return None;
    }
    let cut = column - 0.5 * sp;
    let mid = |g: &Glyph| (g.x0 + g.x1) / 2.0;
    let heads: Vec<&Glyph> = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| smufl::head(g.code).is_some())
        .collect();
    let first = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
        .map(mid)
        .filter(|&x| x < cut)
        .fold(f64::MAX, f64::min);
    if first == f64::MAX {
        return None;
    }
    let (top, bottom) = (staves[0].top(), staves[0].bottom());
    let broken = staves[0].breaks.iter().any(|&(a, b)| first < b && a < cut);
    if broken {
        // an incipit: staves of their own, each alone. A line that joins the system's staves
        // before those notes makes them the system's (a first bar set apart from the rest)
        let foot = staves[staves.len() - 1].bottom();
        let joined = pg.vlines.iter().any(|v| {
            left - 0.5 * sp <= v.x
                && v.x < first
                && v.y0 <= top + 0.4 * sp
                && v.y1 >= foot - 0.4 * sp
        });
        // (set apart, a first bar says the system's own clefs: an incipit joined by a bracket
        // has the source's, another clef than the system's on some staff, or none the reader
        // knows)
        let said_again = staff_glyphs.iter().zip(staves).all(|(gs, st)| {
            let clef_at = |from: f64, to: f64| {
                gs.iter()
                    .filter(|g| from <= g.x0 && g.x0 < to)
                    .filter_map(|g| Some((g.x0, clef_of(g, st)?)))
                    .max_by(|a, b| a.0.total_cmp(&b.0))
                    .map(|c| c.1)
            };
            let before = clef_at(f64::MIN, first);
            before.is_some() && before == clef_at(cut, column + sp)
        });
        // (a staff alone has no line to be joined by: its own clef said before the break makes
        // those notes a first bar, any other clef, or none, an incipit)
        if staves.len() == 1 {
            return (!said_again).then_some(cut);
        }
        return (!(joined && said_again)).then_some(cut);
    }
    // a voice's range: its notes stand before the staff's first clef, with no barline after them
    let from = staves[0]
        .breaks
        .iter()
        .map(|b| b.1)
        .filter(|&b| b <= first)
        .fold(left - 2.0 * sp, f64::max);
    let clef_before = clefs
        .iter()
        .any(|xs| xs.iter().any(|&x| from - 0.5 * sp <= x && x < first));
    let barred = pg.vlines.iter().any(|v| {
        first < v.x
            && v.x < cut
            && v.y0 <= top + 0.4 * sp
            && v.y1 >= bottom - 0.4 * sp
            && !heads
                .iter()
                .any(|h| h.x0 - 0.3 * sp <= v.x && v.x <= h.x1 + 0.3 * sp)
    });
    (!barred && !clef_before).then_some(cut)
}

/// The voices' ranges where an edition sets them after the clef and the signatures: on every
/// staff of the piece's first system, small noteheads with no stem, all at one place across the
/// staves, before the system's first note or rest of full size. Each staff's, to leave out. A
/// grace note has a stem, and a cue's notes do not stand at one place on every staff.
fn ranges_after_signatures(pg: &Page, staff_glyphs: &[Vec<Glyph>], sp: f64) -> Vec<Vec<Glyph>> {
    let none = vec![Vec::new(); staff_glyphs.len()];
    if pg.size <= 0.0 {
        return none;
    }
    let full = |g: &Glyph| g.size >= 0.8 * pg.size;
    let first = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| full(g) && (smufl::head(g.code).is_some() || smufl::rest(g.code).is_some()))
        .map(|g| g.x0)
        .fold(f64::MAX, f64::min);
    let stemmed = |h: &Glyph| {
        pg.vlines.iter().any(|v| {
            v.y1 - v.y0 > 2.0 * sp
                && h.x0 - 0.2 * sp <= v.x
                && v.x <= h.x1 + 0.2 * sp
                && v.y0 - 0.3 * sp <= h.y
                && h.y <= v.y1 + 0.3 * sp
        })
    };
    let small: Vec<Vec<Glyph>> = staff_glyphs
        .iter()
        .map(|gs| {
            gs.iter()
                .filter(|g| smufl::head(g.code).is_some() && !full(g) && g.x1 < first)
                .copied()
                .collect()
        })
        .collect();
    let xs: Vec<f64> = small.iter().flatten().map(|g| g.x0).collect();
    let (lo, hi) = xs
        .iter()
        .fold((f64::MAX, f64::MIN), |a, &x| (a.0.min(x), a.1.max(x)));
    let column = small.iter().all(|gs| !gs.is_empty()) && hi - lo < 1.5 * sp;
    if column && !small.iter().flatten().any(stemmed) {
        small
    } else {
        none
    }
}

/// The score's systems, where a PDF binds the score with its parts after it, and the page the
/// parts start on. The parts say the score's music again on fewer staves: after the last system
/// with all the score's staves, a system that is the first on its page and opens as a piece does
/// (a clef and a time signature before its first note) starts them, where what follows it is at
/// least as many systems as the score has (one part alone, or a last movement for fewer voices,
/// is shorter than the score and stays).
fn score_without_parts(pages: &[Page], systems: Vec<System>) -> (Vec<System>, Option<usize>) {
    let most = systems.iter().map(|s| s.staves.len()).max().unwrap_or(0);
    let Some(last_full) = systems.iter().rposition(|s| s.staves.len() == most) else {
        return (systems, None);
    };
    if most < 2 {
        return (systems, None);
    }
    let opens = |s: &System| {
        let st = &s.staves[0];
        let (sp, upto) = (st.sp(), st.left + 0.25 * (st.right - st.left));
        let on = |g: &&Glyph| g.x0 < upto && st.top() - sp < g.y && g.y < st.bottom() + sp;
        let gs = || pages[s.page].glyphs.iter().filter(on);
        gs().any(|g| smufl::is_time(g.code)) && gs().any(|g| clef_of(g, st).is_some())
    };
    let start = (last_full + 1..systems.len()).find(|&k| {
        systems[k - 1].page != systems[k].page
            && systems.len() - k > last_full
            && opens(&systems[k])
    });
    match start {
        Some(k) => {
            let page = systems[k].page;
            (systems.into_iter().take(k).collect(), Some(page))
        }
        None => (systems, None),
    }
}

/// rest (a clef changed at once is set after the staff's opening clef, before the first note).
fn opening_clef(gs: &[Glyph], st: &Staff, first_event: f64) -> Option<&'static str> {
    gs.iter()
        .filter(|g| g.x0 < first_event)
        .filter_map(|g| Some((g.x0, clef_of(g, st)?)))
        .max_by(|a, b| a.0.total_cmp(&b.0))
        .map(|c| c.1)
}

/// The clefs before a system's first note or rest, in order, each with where it stands.
fn clefs_before(gs: &[Glyph], st: &Staff, first_event: f64) -> Vec<(f64, &'static str)> {
    let mut clefs: Vec<(f64, &'static str)> = gs
        .iter()
        .filter(|g| g.x0 < first_event)
        .filter_map(|g| Some((g.x0, clef_of(g, st)?)))
        .collect();
    clefs.sort_by(|a, b| a.0.total_cmp(&b.0));
    clefs
}

pub(crate) fn time_of(ts: &[&Glyph]) -> Res<(i64, i64)> {
    if ts.iter().any(|g| g.code == smufl::COMMON) {
        return Ok((4, 4));
    }
    if ts.iter().any(|g| g.code == smufl::CUT) {
        return Ok((2, 2));
    }
    let mut ys: Vec<i64> = ts
        .iter()
        .map(|g| g.y.round() as i64)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    ys.sort();
    if ys.len() < 2 {
        return Err(Untaken::new("a time signature it cannot make out"));
    }
    let mut sorted: Vec<&&Glyph> = ts.iter().collect();
    sorted.sort_by(|a, b| a.x0.total_cmp(&b.x0));
    let digits = |y: i64| -> String {
        sorted
            .iter()
            .filter(|g| g.y.round() as i64 == y)
            .filter_map(|g| smufl::time_digit(g.code))
            .map(|d| char::from_digit(d, 10).unwrap())
            .collect()
    };
    let (n, d) = (digits(ys[0]), digits(*ys.last().unwrap()));
    match (n.parse(), d.parse()) {
        (Ok(n), Ok(d)) if n > 0 && d > 0 => Ok((n, d)),
        _ => Err(Untaken::new("a time signature it cannot make out")),
    }
}

/// Whether a time signature's digit stands on the staff (from `top` to `bottom`): within half a
/// space of it. A lead sheet's large time signature, its digits set larger than the noteheads
/// (`size`: the page's notehead size), reaches under the staff: its lower digit a space further.
pub(crate) fn on_staff_for_time(g: &Glyph, top: f64, bottom: f64, sp: f64, size: f64) -> bool {
    let large = g.size > 1.15 * size;
    top - 0.5 * sp < g.y && g.y < bottom + if large { 1.5 * sp } else { 0.5 * sp }
}

/// A digit, in whatever font it is set: a time signature's, a tuplet's, a symbol font's, a text's.
fn any_digit(c: u32) -> Option<u32> {
    match c {
        0x30..=0x39 => Some(c - 0x30),
        0xF030..=0xF039 => Some(c - 0xF030),
        0xE880..=0xE889 => Some(c - 0xE880),
        _ => smufl::time_digit(c),
    }
}

/// A multi-bar rest's count: the number centred on its sign (from `x0` to `x1`), over one of the
/// staves or else under one. Its place says what it is, not its font.
fn rest_count(pg: &Page, staves: &[Staff], (x0, x1): (f64, f64), sp: f64) -> Option<i64> {
    let glyphs = pg.glyphs.iter().map(|g| (g.x0, g.x1, g.y, g.code));
    let letters = (pg.letters.iter()).map(|l| (l.x0, l.x1, l.base, l.ch as u32));
    // each digit's left, right, height and value
    let mut digits: Vec<(f64, f64, f64, u32)> = glyphs
        .chain(letters)
        .filter(|d| x0 < d.0 && d.1 < x1)
        .filter_map(|d| any_digit(d.3).map(|n| (d.0, d.1, d.2, n)))
        .collect();
    digits.sort_by(|a, b| a.0.total_cmp(&b.0));
    // the digits side by side are one number
    let mut numbers: Vec<Vec<(f64, f64, f64, u32)>> = Vec::new();
    for d in digits {
        let level = |n: &[(f64, f64, f64, u32)]| (d.2 - n[0].2).abs() < 0.3 * sp;
        let last = |n: &[(f64, f64, f64, u32)]| n[n.len() - 1];
        match numbers.iter_mut().find(|n| level(n) && d.0 - last(n).1 < 0.7 * sp) {
            // (a digit drawn twice, for weight)
            Some(n) if d.0 - last(n).0 < 0.3 * sp => {}
            Some(n) => n.push(d),
            None => numbers.push(vec![d]),
        }
    }
    let off = |n: &[(f64, f64, f64, u32)]| ((n[0].0 + n[n.len() - 1].1 - x0 - x1) / 2.0).abs();
    let centred = |from: f64, to: f64| {
        numbers
            .iter()
            .filter(|n| from < n[0].2 && n[0].2 < to && n.len() <= 3 && off(n) < sp)
            .min_by(|a, b| off(a).total_cmp(&off(b)))
            .map(|n| n.iter().fold(0, |v, d| v * 10 + d.3 as i64))
    };
    let over = |st: &Staff| centred(st.top() - 5.0 * sp, st.top() + 0.5 * sp);
    let under = |st: &Staff| centred(st.bottom() - 0.5 * sp, st.bottom() + 5.0 * sp);
    (staves.iter().find_map(over)).or_else(|| staves.iter().find_map(under))
}

/// A multi-bar rest in the old style: rests of four, two and one bars side by side, alone in the
/// bar (from `l` to `r`). Their left and right edges, and the bars they add up to.
fn old_style_rest(gs: &[Glyph], (l, r): (f64, f64)) -> Option<((f64, f64), i64)> {
    let mut span = (f64::MAX, f64::MIN);
    let mut bars = 0;
    for g in gs.iter().filter(|g| l < g.x0 && g.x1 < r) {
        bars += match g.code {
            0xE4E1 => 4,
            0xE4E2 => 2,
            0xE4E3 => 1,
            c if any_digit(c).is_some() => continue,
            _ => return None,
        };
        span = (span.0.min(g.x0), span.1.max(g.x1));
    }
    (bars > 1).then_some((span, bars))
}

/// A multi-bar rest's bars on a staff: a thick bar along its middle line, more than four spaces
/// long (between short strokes at its ends), drawn as a filled shape or as one thick line. Their
/// left and right edges.
fn multi_rests(pg: &Page, st: &Staff, sp: f64) -> Vec<(f64, f64)> {
    let mid = (st.top() + st.bottom()) / 2.0;
    let shapes = pg.polys.iter().filter(|p| p.len() == 4).map(|p| {
        let x0 = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
        let x1 = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
        let y0 = p.iter().map(|q| q.1).fold(f64::MAX, f64::min);
        let y1 = p.iter().map(|q| q.1).fold(f64::MIN, f64::max);
        (x0, y0, x1, y1)
    });
    let lines = (pg.hlines.iter()).map(|h| (h.x0, h.y - h.w / 2.0, h.x1, h.y + h.w / 2.0));
    shapes
        .chain(lines)
        .filter_map(|(x0, y0, x1, y1)| {
            (x1 - x0 > 4.0 * sp
                && y1 - y0 > 0.5 * sp
                && y1 - y0 < 1.5 * sp
                && ((y0 + y1) / 2.0 - mid).abs() < 0.5 * sp
                && st.left < x0
                && x1 < st.right
                && !stemmed(pg, (x0, y0, x1, y1), sp))
            .then_some((x0, x1))
        })
        .collect()
}

/// Whether a stem ends at a shape (its box given): an upright line that meets it and runs on well
/// past it above or below. Such a shape is a beam through the middle of the staff (low notes
/// stemmed up), not a multi-bar rest, whose end strokes reach a space either side.
fn stemmed(pg: &Page, (x0, y0, x1, y1): (f64, f64, f64, f64), sp: f64) -> bool {
    pg.vlines.iter().any(|v| {
        x0 - 0.2 * sp <= v.x
            && v.x <= x1 + 0.2 * sp
            && v.y0 <= y1 + 0.2 * sp
            && v.y1 >= y0 - 0.2 * sp
            && (y0 - v.y0).max(v.y1 - y1) > 1.0 * sp
    })
}

fn bar_len(t: (i64, i64)) -> Q {
    Q::new(4 * t.0, t.1)
}

/// Read a PDF's pages whole, or say why not.
///
/// `max_unread`: the share of the staves' bars that may be left unread, each as a bar's rest,
/// before the PDF is refused for the first of them (0: any bar unread refuses it).
pub fn read(pages: &[Page], max_unread: f64) -> Result<Reading, Refusal> {
    // twice, where the first pass left a bar unread that stands again in a bar it read
    // (`repeats.rs`): the second reads such a bar as its twins were read
    let twins = crate::repeats::Twins::default();
    let first = read_pass(pages, max_unread, &twins);
    if !twins.again() {
        return first.map(with_options);
    }
    match (read_pass(pages, max_unread, &twins), first) {
        (Ok(second), Ok(first)) if second.unread.len() > first.unread.len() => Ok(first),
        (Ok(second), _) => Ok(second),
        (Err(_), first) => first,
    }
    .map(with_options)
}

/// The options of the reading's unread and flagged staves' bars (`options.rs`), where asked for.
fn with_options(mut r: Reading) -> Reading {
    // (a review makes its questions of what was seen itself: `review.rs`)
    if crate::review::on() {
        return r;
    }
    let seen = std::mem::take(&mut r.seen);
    if !crate::options::on() {
        return r;
    }
    let none = || crate::options::Options {
        choices: Vec::new(),
        spot: None,
        readings: Vec::new(),
    };
    for u in &r.unread {
        let s = seen.get(&(u.bar, u.staff.clone()));
        let opts = s.map_or_else(none, |s| crate::options::of(s, &u.staff, None));
        let line = crate::options::json(u.bar, &u.staff, &u.why, u.place.as_ref(), s, &opts);
        r.options.push(line);
    }
    // (a bar flagged as read wrongly: its reading as given is no option)
    for (bar, staff) in crate::options::flagged() {
        let s = seen.get(&(bar, staff.clone()));
        let opts = s.map_or_else(none, |s| {
            let given =
                (s.read.as_ref().ok()).and_then(|vs| crate::options::lines_of(vs, &staff, s));
            let mut opts = crate::options::of(s, &staff, given.as_deref());
            opts.without("as read");
            opts
        });
        let line = crate::options::json(bar, &staff, "flagged", None, s, &opts);
        r.options.push(line);
    }
    r
}

/// One pass of [`read`] over the pages.
fn read_pass(
    pages: &[Page],
    max_unread: f64,
    twins: &crate::repeats::Twins,
) -> Result<Reading, Refusal> {
    let (systems, parts_from) = score_without_parts(pages, layout::systems(pages));
    if systems.is_empty() {
        return Err(refuse("it has no staves drawn as lines: it is not a notation program's PDF (a scan, or a picture)"));
    }
    if systems.iter().any(|s| pages[s.page].size == 0.0) {
        return Err(refuse(
            "its music font is not one whose glyphs this reader knows (its music drawn as pictures or bare outlines, or a font with no table here)",
        ));
    }
    let parts = layout::parts(pages, &systems);
    let all_names: Vec<String> = parts.iter().flat_map(Part::staff_names).collect();
    let shown = layout::systems_parts(pages, &systems, &parts);
    let short = crate::shown::short(pages, &systems, &parts);
    // the staves' bars of parts a short system does not tell apart: unread, and counted apart
    // from the bars that could not be read
    let mut untold: Vec<Unread> = Vec::new();
    // the staves a tie or slur runs on from, out of the system just read
    let mut went_on: BTreeSet<String> = BTreeSet::new();
    let mut header = String::new();
    let (title, composer) =
        layout::title_and_composer(&pages[systems[0].page], &systems[0].staves[0]);
    header.push_str(&format!(
        "title: {}\n",
        title.unwrap_or_else(|| "Untitled".into())
    ));
    if let Some(c) = composer {
        header.push_str(&format!("composer: {c}\n"));
    }
    header.push('\n');
    for p in &parts {
        let opt = match p.kind {
            Kind::Voice => " voice",
            Kind::Piano => " piano",
            Kind::Other => "",
        };
        header.push_str(&format!(
            "part {} \"{}\"{opt}\n",
            p.id,
            p.name.replace('"', "'")
        ));
    }
    let mut voice_staves: BTreeSet<String> = parts
        .iter()
        .filter(|p| p.kind == Kind::Voice)
        .map(|p| p.id.clone())
        .collect();
    if voice_staves.is_empty() {
        // no voice part: an easy-piano song sets the words between the piano's staves, under the
        // tune. Taken when most systems have words there, not the odd "legato"
        for p in parts.iter().filter(|p| p.kind == Kind::Piano) {
            let top = &p.staff_names()[0];
            let Some(at) = all_names.iter().position(|n| n == top) else {
                continue;
            };
            let full: Vec<&System> = systems
                .iter()
                .filter(|s| s.staves.len() == all_names.len())
                .collect();
            let worded = full
                .iter()
                .filter(|s| {
                    let st = &s.staves[at];
                    lyrics::band(&pages[s.page], st, s.staves.get(at + 1), st.left, st.right).len()
                        >= 4
                })
                .count();
            if !full.is_empty() && 2 * worded > full.len() {
                voice_staves.insert(top.clone());
            }
        }
    }

    // (asks whether the text so far compiles, from where it last stood: `fm_transcribe::Checker`)
    let mut checker = fm_transcribe::Checker::new();
    let mut carry = Carry {
        time: (4, 4),
        next_bar: 1,
        partial: max_unread > 0.0,
        top: all_names.first().cloned().unwrap_or_default(),
        twins: twins.clone(),
        ..Carry::default()
    };
    let mut staff_bars = 0;
    // the system (and its page) of the first bar left unread
    let mut first_unread: Option<(usize, usize)> = None;
    let mut done = String::new();
    let mut notices = Vec::new();
    if let Some(page) = parts_from {
        notices.push(format!(
            "left out: the parts bound after the score (from page {})",
            page + 1
        ));
    }
    if pages.iter().any(|pg| pg.shape_heads) {
        notices.push("shape-note heads are given as the usual heads".to_string());
    }
    if pages.iter().any(|pg| !pg.tablatures().is_empty()) {
        notices.push("left out: the tablature (its staves of six lines)".to_string());
    }
    let mut total_bars = 0;
    let last_system = systems.len() - 1;
    for (si, sys) in systems.iter().enumerate() {
        let at = |why: String| Refusal {
            system: Some((si + 1, sys.page + 1)),
            why,
        };
        // (fewer staves: what the page says of which parts they are, `shown.rs`)
        let told = {
            let before = |name: &str| carry.clef.get(name).copied();
            let goes_on = |name: &str| went_on.contains(name);
            short.tell(si, &parts, &before, &goes_on, shown[si].as_ref())
        };
        let names: Vec<String> = match all_names.len().checked_sub(sys.staves.len()) {
            // fewer staves: the top ones left out (a voice not printed while it rests), or the
            // parts its staves' shapes and printed names say
            Some(skip) => match told.as_ref().map(|t| &t.parts).or(shown[si].as_ref()) {
                Some(shown) => (shown.iter())
                    .flat_map(|&j| parts[j].staff_names())
                    .collect(),
                None => all_names[skip..].to_vec(),
            },
            None => {
                return Err(at(format!(
                    "it has {} staves where the score's parts have {}",
                    sys.staves.len(),
                    all_names.len()
                )))
            }
        };
        let first_piece = si == 0;
        // the band over the system: from the system above on its page, or the page's top
        let ceiling = si
            .checked_sub(1)
            .map(|p| &systems[p])
            .filter(|p| p.page == sys.page)
            .and_then(|p| p.staves.last())
            .map_or(0.0, |s| s.bottom());
        let floor = next_system_top(&systems, si);
        let sung: BTreeSet<usize> = (0..names.len())
            .filter(|&i| voice_staves.contains(&names[i]))
            .collect();
        carry.system = si;
        carry.page = sys.page;
        let mut read = read_system(
            &pages[sys.page],
            sys,
            &names,
            &mut carry,
            first_piece,
            si == last_system,
            ceiling,
            floor,
            &sung,
        )
        .map_err(|u| at(u.0))?;
        // the parts the page does not tell apart here: their bars are left as rests
        // (a short system whose staves fit no choice of the parts at all: which parts it shows
        // is not known, so none of its bars is told)
        let fits_none = sys.staves.len() < all_names.len() && told.is_none() && shown[si].is_none();
        let doubted: Vec<usize> = match fits_none {
            true => (0..parts.len()).collect(),
            false => told.map(|t| t.doubted).unwrap_or_default(),
        };
        let why = |staff: &str| match fits_none {
            true => crate::shown::why_unfit(staff),
            false => crate::shown::why(staff, &doubted, &parts),
        };
        let clefs_before = carry.clef.clone();
        if !doubted.is_empty() {
            let staves: Vec<String> = (doubted.iter())
                .flat_map(|&j| parts[j].staff_names())
                .collect();
            let bars = read.leave_untold(&staves, &carry.unread);
            if !carry.partial && !bars.is_empty() {
                return Err(at(why(&staves[0])));
            }
            carry
                .unread
                .retain(|u| !(bars.contains(&u.bar) && staves.contains(&u.staff)));
            for &bar in &bars {
                untold.extend(staves.iter().map(|staff| Unread {
                    bar,
                    staff: staff.clone(),
                    why: format!("bar {bar}, {}", why(staff)),
                    place: None,
                    beside: Vec::new(),
                }));
            }
        }
        notices.append(&mut read.notices);
        if first_piece {
            header.push_str(&format!(
                "\nkey {} major\ntime {}\n",
                read.fifths,
                crate::times::said(read.time, read.time_sign)
            ));
            for (name, clef) in names.iter().zip(&read.clefs) {
                header.push_str(&format!("clef {name} {clef}\n"));
            }
            done = header.clone();
        }
        // (words at the end of the system before whose line of dashes begins in this one)
        crate::dashes::open_late(&mut done, &mut carry.open.dashes_late);
        // the jumps and endings over it, on their bars
        let edges: Vec<(f64, f64)> = read.bars.iter().map(|b| (b.left, b.right)).collect();
        let marks = jumps::marks(
            &pages[sys.page],
            sys,
            &edges,
            ceiling,
            carry.ending.as_deref(),
        );
        carry.ending = marks.runs_on.clone();
        for (b, name) in marks.jumps {
            read.bars[b].jumps.push(name);
        }
        for (b, nums) in marks.endings {
            read.bars[b].ending = Some(nums);
        }
        // the notes first: a system whose notes compile is kept
        let notes_text = read.text(&BTreeMap::new());
        let mut check = |done: &str, text: &str| -> Result<(), String> {
            match checker.check(done, text) {
                Ok(()) => Ok(()),
                Err(msg) => {
                    // a tie or slur into the next system lands when that system is there
                    let open = ["never lands", "never ends", "is never closed"]
                        .iter()
                        .any(|w| msg.contains(w));
                    // a hairpin or an ottava line may run on over several systems
                    let runs_on = msg.contains("is never closed")
                        && (msg.contains("hairpin")
                            || msg.contains("ottava")
                            || msg.contains("line of dashes"));
                    // a slur the reading has running off the system's end, from whichever of
                    // its bars (or through the whole of it, from a system before)
                    let slur_on = msg.contains("never ends")
                        && (read.slurs_out.iter().chain(&read.slurs_in_left)).any(|(n, k)| {
                            let staff = match n.contains('.') {
                                true => n.clone(),
                                false => format!("{n}.1"),
                            };
                            *k > 0 && msg.contains(&format!("a slur in {staff}/"))
                        });
                    if open
                        && si != last_system
                        && (runs_on || slur_on || msg.contains(&format!("bar {}", read.last_bar)))
                    {
                        Ok(())
                    } else {
                        Err(msg)
                    }
                }
            }
        };
        // a curve run off the system before that its next system does not take up as a tie (no
        // note there at its place) was a slur's or a mark's: the tie goes
        // and a slur or tie that pairs with nothing (a curve misread) is taken out, and said
        let mut tries = 0;
        let first = read.last_bar - read.bars.len() as i64 + 1;
        let mut notes_text = notes_text;
        // (and, reading in part, lines that pair with nothing are left out a system at a time,
        // and a staff's bar the compiler will not have is left as a rest)
        let mut blanked: Vec<Unread> = Vec::new();
        // (as many as the system has staves' bars: a bar as written compiles or goes unread,
        // and how much of a PDF may go unread is said for the whole of it)
        let most = (read.bars.len() * names.len()).max(8);
        while let Err(e) = check(&done, &notes_text) {
            if tries >= 48 + most {
                break;
            }
            tries += 1;
            let all = format!("{done}\n{notes_text}");
            if unties_last(&mut done, &e, first, &all) {
                continue;
            }
            if let Some(what) = crate::dashes::mend(&mut done, &mut notes_text, &e) {
                notices.push(format!("left out: {what}"));
                continue;
            }
            // (lines the mender does not settle in a few tries go out a system at a time)
            let stuck =
                carry.partial && tries > 6 && (e.contains("hairpin") || e.contains("ottava"));
            if let Some(what) = stuck
                .then(|| without_lines_or_bars(&mut done, &mut notes_text, &e, &mut blanked))
                .flatten()
            {
                notices.push(format!("left out: {what} (system {})", si + 1));
            } else if let Some(what) = unpair(&mut done, &mut notes_text, &e) {
                notices.push(format!("left out: {what}"));
            } else if !carry.partial {
                break;
            } else if let Some(what) =
                without_lines_or_bars(&mut done, &mut notes_text, &e, &mut blanked)
            {
                notices.push(format!("left out: {what} (system {})", si + 1));
            } else if let Some(u) = blank_bar(&mut notes_text, &e).filter(|_| blanked.len() < most)
            {
                blanked.push(u);
            } else if let Some(mut us) =
                blank_named(&mut done, &mut notes_text, &e).filter(|_| blanked.len() < most)
            {
                blanked.append(&mut us);
            } else if let Some(u) =
                blank_line(&done, &mut notes_text, &e).filter(|_| blanked.len() < most)
            {
                blanked.push(u);
            } else {
                break;
            }
        }
        check(&done, &notes_text).map_err(|e| {
            #[cfg(not(target_arch = "wasm32"))]
            if let Ok(p) = std::env::var("FMV_REFUSED") {
                let _ = std::fs::write(p, format!("{done}\n{notes_text}"));
            }
            at(format!(
                "its bars as read do not compile: {}",
                e.lines().last().unwrap_or("")
            ))
        })?;
        // then the words, where they fit
        let words = place_words(
            &pages[sys.page],
            sys,
            &names,
            &read,
            &voice_staves,
            &mut carry,
        );
        let mut text = notes_text;
        if !words.is_empty() {
            let mut with = read.text(&words);
            // the bars left as rests in the notes are left so with their words, and the marks
            // left out of the notes are left out again. Nothing more is left unread for the
            // words' sake: words that still do not fit are left out, and the notes kept.
            for u in &blanked {
                rest_staff_bar(&mut with, &u.bar.to_string(), |base| base == u.staff);
            }
            let mut tries = 0;
            while let Err(e) = check(&done, &with) {
                tries += 1;
                // (as the notes were: lines the mender does not settle in a few tries go out)
                let stuck =
                    carry.partial && tries > 6 && (e.contains("hairpin") || e.contains("ottava"));
                let mended = tries <= 48
                    && (crate::dashes::mend(&mut done, &mut with, &e).is_some()
                        || (stuck
                            && without_lines_or_bars(&mut done, &mut with, &e, &mut blanked)
                                .is_some())
                        || unpair(&mut done, &mut with, &e).is_some()
                        || (carry.partial
                            && without_lines_or_bars(&mut done, &mut with, &e, &mut blanked)
                                .is_some()));
                if !mended {
                    break;
                }
            }
            match check(&done, &with) {
                Ok(()) => text = with,
                Err(e) => notices.push(format!(
                    "the words of system {} were left out: they did not fit its notes ({})",
                    si + 1,
                    e.lines().last().unwrap_or("")
                )),
            }
        }
        carry.unread.append(&mut blanked);
        done.push('\n');
        done.push_str(&text);
        total_bars += read.bars.len();
        staff_bars += read.bars.len() * names.len();
        if first_unread.is_none() && !carry.unread.is_empty() {
            first_unread = Some((si + 1, sys.page + 1));
        }
        went_on = (read.ties_out.iter())
            .filter(|(_, places)| !places.is_empty())
            .map(|(k, _)| k.0.clone())
            .chain(
                read.slurs_out
                    .iter()
                    .filter(|(_, &n)| n > 0)
                    .map(|(k, _)| k.clone()),
            )
            .collect();
        read.commit(&mut carry, &names);
        // (a doubted part's clef stays the one it was last surely left in)
        for name in doubted.iter().flat_map(|&j| parts[j].staff_names()) {
            match clefs_before.get(&name) {
                Some(c) => carry.clef.insert(name, c),
                None => carry.clef.remove(&name),
            };
        }
    }
    // (no barline in any system: they were not found, and the score is not one long bar)
    if carry.runs.barred == 0 {
        return Err(Refusal {
            system: Some((1, systems[0].page + 1)),
            why: crate::longbars::NO_BARLINES.to_string(),
        });
    }
    let mut unread: Vec<Unread> = Vec::new();
    for u in std::mem::take(&mut carry.unread) {
        if !unread.iter().any(|o| o.bar == u.bar && o.staff == u.staff) {
            unread.push(u);
        }
    }
    carry
        .twins
        .close(|bar, staff| unread.iter().any(|u| u.bar == bar && u.staff == staff));
    notices.extend(carry.twins.said());
    if unread.len() as f64 > max_unread * staff_bars as f64 {
        return Err(Refusal {
            system: first_unread,
            why: format!(
                "{} (and {} more of its {} staves' bars)",
                unread[0].why,
                unread.len() - 1,
                staff_bars
            ),
        });
    }
    unread.retain(|u| !untold.iter().any(|o| o.bar == u.bar && o.staff == u.staff));
    unread.append(&mut untold);
    // a bar that ran on over a system's end, read a piece to each system, is one bar
    let compiles = |text: &str| fm_transcribe::compile(text).is_ok();
    let places = &mut carry.places;
    total_bars -= crate::longbars::join(&mut done, &mut carry.runs, &mut unread, places, compiles);
    for u in unread.iter_mut() {
        u.place = carry.places.get(&(u.bar, u.staff.clone())).cloned();
        let part = |s: &str| s.split('.').next().unwrap_or(s).to_string();
        u.beside = carry
            .places
            .range((u.bar, String::new())..(u.bar + 1, String::new()))
            .filter(|((_, st), _)| *st != u.staff && part(st) == part(&u.staff))
            .map(|((_, st), p)| (st.clone(), p.clone()))
            .collect();
    }
    for u in &unread {
        notices.push(format!("not read, left as a rest: {}", u.why));
    }
    // a repeat whose endings' numbers and words disagree: taken as judged likelier, said
    if let Ok((settled, found)) = fm_transcribe::settle_repeats_by_words(&done) {
        if settled != done && fm_transcribe::compile(&settled).is_ok() {
            for w in found.iter().filter(|w| w.judged != w.said) {
                notices.push(format!(
                    "bar {}: the repeat is taken {} times, a verse of bar {} each time, not {} \
                     as its endings are numbered",
                    w.bar, w.judged, w.target, w.said
                ));
            }
            done = settled;
        }
    }
    let compiled = fm_transcribe::compile(&done)
        .map_err(|e| refuse(format!("the score as read does not compile: {e:#}")))?;
    Ok(Reading {
        fmn: done,
        musicxml: compiled.musicxml,
        systems: systems.len(),
        bars: total_bars.max(compiled.bars),
        notes: compiled.notes,
        syllables: compiled.syllables,
        notices,
        unread,
        options: Vec::new(),
        seen: std::mem::take(&mut carry.seen),
        places: std::mem::take(&mut carry.places),
        bar_systems: std::mem::take(&mut carry.bar_systems),
        marks: std::mem::take(&mut carry.marks),
    })
}

/// Each staff's key through a system (`key::keys`), from what the system before left.
#[allow(clippy::too_many_arguments)]
fn system_keys(
    staff_glyphs: &[Vec<Glyph>],
    staves: &[Staff],
    first_event: f64,
    edges: &[f64],
    clef_runs: &[Vec<(f64, &'static str)>],
    names: &[String],
    carry: &Carry,
    first_piece: bool,
) -> crate::key::Keys {
    let carried: Vec<Option<i32>> = names
        .iter()
        .map(|n| {
            carry
                .staff_keys
                .get(n)
                .copied()
                .unwrap_or(Some(carry.fifths))
        })
        .collect();
    // (a clef changed at once stands after the staff's opening clef and its signature, which
    // is set for the opening clef: up to that second clef the staff is in its first)
    let openings: Vec<Vec<(f64, &'static str)>> = (staff_glyphs.iter().zip(staves))
        .map(|(gs, st)| clefs_before(gs, st, first_event))
        .collect();
    let clef_bottom = |i: usize, x: f64| {
        let run = &clef_runs[i];
        let opening = match &openings[i][..] {
            [first, second, ..] if x < second.0 => Some(first.1),
            _ => None,
        };
        smufl::clef_bottom(opening.unwrap_or_else(|| {
            run.iter()
                .rev()
                .find(|(cx, _)| *cx < x)
                .map_or(run[0].1, |c| c.1)
        }))
    };
    crate::key::keys(
        staff_glyphs,
        staves,
        first_event,
        edges,
        &clef_bottom,
        &carried,
        carry.reprints,
        first_piece,
    )
}

/// The notes tied into a staff's bar, as {place: alteration}, whichever of its voices each was
/// tied from (the voices are numbered bar by bar, and a tie may land in another); the ties of
/// voices the bar no longer has are done with.
fn ties_into(
    ties: &mut BTreeMap<(String, usize), BTreeMap<i32, i32>>,
    staff: &str,
    voices: usize,
) -> BTreeMap<i32, i32> {
    let mut into = BTreeMap::new();
    for ((name, _), tied) in ties.iter().rev() {
        if name == staff {
            into.extend(tied.iter().map(|(p, a)| (*p, *a)));
        }
    }
    ties.retain(|(name, voice), _| name != staff || *voice <= voices);
    into
}

/// Whether a curve between two heads at one height (its left edge and its top and bottom; `from`
/// the head it leaves) ends by them, as a tie does: its nearer edge, where its two ends are, is
/// within 0.8 of a staff space of the heads' middle (a slur over the same two notes stands
/// further off its heads); it starts at its head, not by a later note; and where it starts over
/// or under the head it is clear of it. A tie that passes over later notes of its voice is taken
/// only from such a curve (`ties::settle`).
fn curve_ends_by((x0, y0, y1): (f64, f64, f64), from: &Glyph, sp: f64) -> bool {
    let off = (y0 - from.y).abs().min((y1 - from.y).abs());
    let after = x0 - from.x1;
    off < 0.8 * sp && after < 0.5 * sp && (after > -0.1 * sp || off > 0.5 * sp)
}

/// Whether a curve's right end is at a head: just before it, or over its left part.
fn ends_at(x1: f64, h: &Glyph, sp: f64) -> bool {
    let d = h.x0 - x1;
    -1.5 * sp < d && d < 0.8 * sp
}

/// Whether a curve (its left and right edges, its top and bottom) is a tie that leaves a note
/// and lands on none, the note left to ring: it starts as a tie does by one of the note's heads
/// ([`curve_ends_by`]), is flat and of the two staff spaces such a tie is drawn at (a tie to a
/// note is as long as the way there, a slur rises or falls with its notes), and no head stands
/// at its height where it ends (`lands`). Not a small note's: its slur to the note it leads to
/// is as short.
fn rings_on(
    (x0, x1, y0, y1): (f64, f64, f64, f64),
    e: &Ev,
    lands: &dyn Fn(&Glyph) -> bool,
    sp: f64,
) -> bool {
    let cy = (y0 + y1) / 2.0;
    let head = (e.heads.iter()).min_by(|p, q| (p.y - cy).abs().total_cmp(&(q.y - cy).abs()));
    let Some(head) = head.filter(|_| e.grace.is_none()) else {
        return false;
    };
    let (wide, high) = ((x1 - x0) / sp, (y1 - y0) / sp);
    curve_ends_by((x0, y0, y1), head, sp)
        && (1.95..2.05).contains(&wide)
        && high < 0.65
        && !lands(head)
}

/// A curve starts by a head of a chord whose heads stand on both sides of the stem (a second in
/// it): just after a head at its own height, though short of the chord's right edge.
fn starts_by_a_head(x0: f64, cy: f64, heads: &[Glyph], sp: f64) -> bool {
    heads.iter().any(|h| {
        let d = x0 - h.x1;
        (h.y - cy).abs() < 1.6 * sp && -1.2 * sp < d && d < 1.5 * sp
    })
}

/// How far a slur's end at `x` stands from a note across the staff. The end stands over (or
/// under) the middle of the note's heads or, where the slur is on the side the stem points to
/// (`over` and stemmed up, or under and stemmed down), anywhere between that and the stem:
/// nothing there, else the way to the nearer of the two.
fn slur_end_beside(e: &Ev, x: f64, over: bool) -> f64 {
    let mid = (e.left() + e.right()) / 2.0;
    let stem = (e.stem.as_ref())
        .filter(|_| e.up == Some(over))
        .map_or(mid, |s| s.x);
    (mid.min(stem) - x).max(x - mid.max(stem)).max(0.0)
}

/// How far a slur's end at height `y` is from where the slur meets a note: a slur over its
/// notes meets a note at its top (its highest head, or its stem's end), one under them at its
/// foot. Of two voices' notes at one beat the slur's is the one its end is nearer.
fn slur_end_outside(e: &Ev, y: f64, over: bool) -> f64 {
    let ys = (e.heads.iter().map(|h| h.y)).chain(e.stem.iter().flat_map(|s| [s.y0, s.y1]));
    let at = match over {
        true => ys.fold(f64::MAX, f64::min),
        false => ys.fold(f64::MIN, f64::max),
    };
    (y - at).abs()
}

/// Whether a head stands on the other side of a curve than a tie's own head does: a tie that
/// arches upwards stands over its head, one that hangs stands under it.
fn across_the_curve(c: &crate::page::Curve, h: &Glyph, sp: f64) -> bool {
    match c.over() {
        true => h.y < c.ya - 0.2 * sp,
        false => h.y > c.ya + 0.2 * sp,
    }
}

/// A curve ends by a head of such a chord: just before a head at its own height, though past
/// the chord's left edge.
fn ends_by_a_head(x1: f64, cy: f64, heads: &[Glyph], sp: f64) -> bool {
    heads.iter().any(|h| {
        let d = h.x0 - x1;
        (h.y - cy).abs() < 1.6 * sp && -1.5 * sp < d && d < 0.8 * sp
    })
}

/// The score's key at each bar of a system: the one most of its staves are in, the key before
/// where none is known.
fn common_keys(keys: &crate::key::Keys, before: i32) -> Vec<i32> {
    let mut now = before;
    (0..keys.at[0].len())
        .map(|b| {
            now = keys.common(b).unwrap_or(now);
            now
        })
        .collect()
}

/// One system read: its bars' heads and staves' lines, ready to be written.
struct SystemRead {
    fifths: i32,
    /// The key from each bar on (the one most staves are in), each staff's key after the system,
    /// and whether a signature stands at its start after the score's first.
    bar_keys: Vec<i32>,
    keys_out: Vec<Option<i32>>,
    /// What the text before the system has said of the keys: the score's, each staff's own.
    key_said: i32,
    own_keys: Vec<Option<i32>>,
    reprints: bool,
    time: (i64, i64),
    /// The sign the system's first time is printed as (`common`, `cut`), where it is.
    time_sign: crate::times::Sign,
    /// Each staff's time before the system, and whether the score prints its time signatures
    /// on every staff.
    times_before: Vec<(i64, i64)>,
    every_staff_times: bool,
    names: Vec<String>,
    clefs: Vec<&'static str>,
    clef_changes: Vec<Option<&'static str>>,
    bars: Vec<BarRead>,
    last_bar: i64,
    ends_with_start: Option<&'static str>,
    slurs_out: BTreeMap<String, u32>,
    slur_stems: BTreeMap<String, Option<bool>>,
    slurs_in_left: BTreeMap<String, u32>,
    ties_out: BTreeMap<(String, usize), BTreeMap<i32, i32>>,
    /// staff -> the places tied over the system's end, from whichever of its voices.
    tied_over: BTreeMap<String, BTreeSet<i32>>,
    opens_with: Option<&'static str>,
    prev_time: (i64, i64),
    /// Each staff's clef at the system's end (a clef changed inside it).
    end_clefs: Vec<&'static str>,
    notices: Vec<String>,
}

struct BarRead {
    number: i64,
    pickup: bool,
    short: bool,
    /// A piece of a bar that runs on over a system's end, longer than its time's bar.
    free: bool,
    time: (i64, i64),
    /// Each staff's own time; and the signs they are printed as, the score's and each staff's.
    times: Vec<(i64, i64)>,
    time_sign: crate::times::Sign,
    time_signs: Vec<crate::times::Sign>,
    /// Each staff's own key as the bar starts (`None`: not made out), and the key a signature
    /// inside the bar turns it to.
    keys: Vec<Option<i32>>,
    key_changes: Vec<Option<i32>>,
    end: Option<&'static str>,
    start_before: Option<&'static str>,
    /// Per staff: its voices' lines (`V: ...`, `V/2: ...`) and the upper voice's events.
    staves: Vec<(Vec<String>, Vec<Ev>)>,
    left: f64,
    right: f64,
    /// Its jumps (`segno`, `to-coda`, `ds-al-coda`, ...) and its ending's numbers.
    jumps: Vec<&'static str>,
    ending: Option<String>,
    /// Its tempo mark, as the format's `tempo` line takes it.
    tempo: Option<String>,
    /// How many bars it stands for: a multi-bar rest's count, else one.
    rests: i64,
}

impl SystemRead {
    /// The system's bars as text; `words`: (bar index, staff name) -> its lyric lines.
    fn text(&self, words: &BTreeMap<(usize, String), Vec<String>>) -> String {
        let mut out = Vec::new();
        let mut key_lines = self.key_lines().0;
        for (b, bar) in self.bars.iter().enumerate() {
            let mut head = format!("bar {}", bar.number);
            if bar.pickup {
                head.push_str(" pickup");
            }
            if bar.short {
                head.push_str(" short");
            }
            if bar.free {
                head.push_str(" free");
            }
            if b == 0 {
                head.push_str(" system");
            }
            let mut lines = vec![head];
            lines.append(&mut key_lines[b]);
            let before = if b > 0 {
                self.bars[b - 1].time
            } else {
                self.prev_time
            };
            if bar.time != before {
                let time = crate::times::said(bar.time, bar.time_sign);
                lines.push(format!("time {time}"));
            }
            let staves_before = match b {
                0 => &self.times_before,
                _ => &self.bars[b - 1].times,
            };
            lines.extend(crate::times::own_lines(
                &self.names,
                (&bar.times, &bar.time_signs),
                staves_before,
                bar.time,
                bar.time != before,
            ));
            if let Some(t) = &bar.tempo {
                lines.push(format!("tempo {t}"));
            }
            if let Some(s) = bar.start_before {
                lines.push(format!("barline {s}"));
            }
            if let Some(e) = bar.end.filter(|_| bar.rests == 1) {
                lines.push(format!("barline {e}"));
            }
            if !bar.jumps.is_empty() {
                lines.push(format!("jump {}", bar.jumps.join(" ")));
            }
            if let Some(n) = &bar.ending {
                lines.push(format!("ending {n}"));
            }
            if b == 0 {
                if let Some(s) = self.opens_with {
                    lines.push(format!("barline {s}"));
                }
            }
            for (i, (staff_lines, _)) in bar.staves.iter().enumerate() {
                if b == 0 {
                    if let Some(c) = self.clef_changes[i] {
                        let name = staff_lines[0].split(':').next().unwrap_or("").to_string();
                        lines.push(format!("clef {name} {c}"));
                    }
                }
                for l in staff_lines {
                    lines.push(l.clone());
                    let name = l.split(':').next().unwrap_or("");
                    if !name.contains('/') {
                        if let Some(ws) = words.get(&(b, name.to_string())) {
                            lines.extend(ws.iter().cloned());
                        }
                    }
                }
            }
            out.push(lines.join("\n"));
            // the rest of a multi-bar rest
            for k in 1..bar.rests {
                let mut lines = vec![format!("bar {}", bar.number + k)];
                if let Some(e) = bar.end.filter(|_| k == bar.rests - 1) {
                    lines.push(format!("barline {e}"));
                }
                for (staff_lines, _) in &bar.staves {
                    lines.extend(staff_lines.iter().cloned());
                }
                out.push(lines.join("\n"));
            }
        }
        out.join("\n\n") + "\n"
    }

    /// The lines that say the keys, bar by bar: the score's (the key most staves are in) where
    /// it changes, and a staff's or a part's own beside it (`key P.2 0 major`). Then what the
    /// text has said after the system (the score's key, each staff's own), and whether the
    /// score's was said in it.
    fn key_lines(&self) -> (Vec<Vec<String>>, i32, Vec<Option<i32>>, bool) {
        let say = |who: Option<&str>, k: i32| match who {
            Some(name) => format!("key {name} {k} major"),
            None => format!("key {k} major"),
        };
        let (mut score, mut own) = (self.key_said, self.own_keys.clone());
        let mut said = false;
        let mut out = Vec::new();
        for (b, bar) in self.bars.iter().enumerate() {
            let before = score;
            // (a staff whose key is not made out keeps its own, or goes with the score: its bar
            // is not read)
            let common = self.bar_keys.get(b).copied().unwrap_or(score);
            let want: Vec<i32> = (0..own.len())
                .map(|i| (bar.keys.get(i).copied().flatten()).unwrap_or(own[i].unwrap_or(common)))
                .collect();
            out.push(crate::times::lines_for(
                &self.names,
                &want,
                common,
                (&mut score, &mut own),
                &say,
            ));
            said |= score != before;
            for (i, k) in bar.key_changes.iter().enumerate() {
                own[i] = k.or(own[i]);
            }
        }
        (out, score, own, said)
    }

    /// The bars of `staves` left as bars' rests, with nothing carried out of them: staves the
    /// page does not tell apart in this system (`shown.rs`). A bar in which each of them that is
    /// shown rests throughout (as read, and not listed in `unread`) is kept: there every part
    /// they may be rests, shown or not. The numbers of the bars left.
    fn leave_untold(&mut self, staves: &[String], unread: &[Unread]) -> Vec<i64> {
        let mut numbers = Vec::new();
        for bar in self.bars.iter_mut() {
            let span = bar.number..bar.number + bar.rests.max(1);
            let sounds = self.names.iter().enumerate().any(|(i, name)| {
                staves.contains(name)
                    && (bar.staves[i].1.iter().any(|e| !e.heads.is_empty())
                        || (unread.iter()).any(|u| &u.staff == name && span.contains(&u.bar)))
            });
            if !sounds {
                continue;
            }
            numbers.extend(span);
            for (i, name) in self.names.iter().enumerate() {
                if staves.contains(name) {
                    let (n, d) = bar.times[i];
                    let rest = bar_rest(Q::new(4 * n, d), bar.left);
                    bar.staves[i] = (vec![format!("{name}: R")], vec![rest]);
                }
            }
        }
        self.slurs_out.retain(|k, _| !staves.contains(k));
        self.slur_stems.retain(|k, _| !staves.contains(k));
        self.slurs_in_left.retain(|k, _| !staves.contains(k));
        self.ties_out.retain(|k, _| !staves.contains(&k.0));
        self.tied_over.retain(|k, _| !staves.contains(k));
        numbers
    }

    fn commit(&self, carry: &mut Carry, names: &[String]) {
        let (_, score, own, said) = self.key_lines();
        carry.said_key = Some(score);
        if said {
            carry.own_keys.clear();
        }
        for (n, k) in names.iter().zip(own) {
            match k {
                Some(k) => carry.own_keys.insert(n.clone(), k),
                None => carry.own_keys.remove(n),
            };
        }
        carry.fifths = self.bar_keys.last().copied().unwrap_or(self.fifths);
        for (n, k) in names.iter().zip(&self.keys_out) {
            carry.staff_keys.insert(n.clone(), *k);
        }
        carry.reprints |= self.reprints;
        // (the score's time said anew is every staff's again, those not printed here too)
        let said = (self.bars.iter()).fold((false, self.prev_time), |(said, was), b| {
            (said || b.time != was, b.time)
        });
        if said.0 {
            carry.staff_times.clear();
            carry.time_signs.clear();
        }
        carry.time = self.bars.last().map(|b| b.time).unwrap_or(carry.time);
        if let Some(last) = self.bars.last() {
            for (n, t) in names.iter().zip(&last.times) {
                carry.staff_times.insert(n.clone(), *t);
            }
            let signs = (names.iter().cloned()).zip(last.time_signs.iter().copied());
            for (n, sign) in signs.chain([(String::new(), last.time_sign)]) {
                match sign {
                    Some(sign) => carry.time_signs.insert(n, sign),
                    None => carry.time_signs.remove(&n),
                };
            }
        }
        carry.every_staff_times = self.every_staff_times;
        for (n, c) in names.iter().zip(&self.end_clefs) {
            carry.clef.insert(n.clone(), c);
        }
        carry.ties = self.ties_out.clone();
        let mut slurs = self.slurs_in_left.clone();
        for (k, v) in &self.slurs_out {
            *slurs.entry(k.clone()).or_default() += v;
        }
        carry.slurs = slurs;
        for (k, v) in &self.slur_stems {
            carry.slur_stems.insert(k.clone(), *v);
        }
        carry.starts_with = self.ends_with_start;
        carry.next_bar = self.last_bar + 1;
    }
}

/// Dynamics' letters, in order of place, as words: each letter joins the word it follows close
/// on at its height (two dynamics one over the other, as two staves' are, are two words).
fn dynamic_words(letters: Vec<&Glyph>, sp: f64) -> Vec<Vec<&Glyph>> {
    let mut words: Vec<Vec<&Glyph>> = Vec::new();
    for g in letters {
        match words.iter_mut().rev().find(|w| {
            g.x0 - w.last().unwrap().x1 < 0.3 * sp && (g.y - w.last().unwrap().y).abs() < 0.5 * sp
        }) {
            Some(w) => w.push(g),
            None => words.push(vec![g]),
        }
    }
    words
}

/// A bar's events with its duplets (a 2, read as 2 in the time of 3) read as plain notes: in
/// simple time a 2 after triplets marks notes no longer in threes. None when it has none.
fn without_duplets(evs: &[Ev]) -> Option<Vec<Ev>> {
    if !evs
        .iter()
        .any(|e| e.tuplets.iter().any(|t| (t.0, t.1) == (2, 3)))
    {
        return None;
    }
    Some(
        evs.iter()
            .cloned()
            .map(|mut e| {
                let n = e.tuplets.len();
                e.tuplets.retain(|t| (t.0, t.1) != (2, 3));
                for _ in e.tuplets.len()..n {
                    e.dur = e.dur * Q::new(2, 3);
                }
                e
            })
            .collect(),
    )
}

/// Whether the wide lines through a system's top staff (at `xs`) are its barlines: one stands
/// past its first note and before its end. Not where the only one past the first note is the
/// system's opening repeat sign, nor its closing double or final barline (where the bars are
/// drawn as thin as the stems and the piece or a verse ends with a thick line: Finale's
/// Cancionero Medinaceli, whose two systems so ended were each read as one bar).
fn bars_drawn_wide(xs: &[f64], left: f64, right: f64, first_event: f64, sp: f64) -> bool {
    xs.iter()
        .any(|&x| x - left > 3.0 * sp && x >= first_event && x < right - 2.5 * sp)
}

/// Why a staff's bar is not read beside a barline it alone has not.
const LONE_UNBARRED: &str = "its staff alone has no barline where the system's other staves have one (a voice barred by itself)";

/// Barlines drawn as thin as the stems: at one place across the system, lines that each run from
/// a staff's top line to a staff's bottom line, end to end, and between them cross every staff
/// (one line through the system, or one for the voice's staff and one for the piano's two). A
/// stem ends where its notes are. The system's last barline, at its staves' right end, must be
/// among them: where it is not, these are not its barlines.
fn full_height_lines(pg: &Page, staves: &[Staff], sp: f64, left: f64, right: f64) -> Vec<f64> {
    // (three tenths of a space: Encore's barlines, set as glyphs from the system's foot up, end
    // short of a top staff set a little off the glyphs' grid, and a printer driver may draw a
    // staff's barline a quarter of a space off its lines)
    let near = 0.3 * sp;
    let at_top = |y: f64| staves.iter().any(|s| (s.top() - y).abs() <= near);
    let at_bottom = |y: f64| staves.iter().any(|s| (s.bottom() - y).abs() <= near);
    let mut by_x: BTreeMap<i64, Vec<&crate::page::VLine>> = BTreeMap::new();
    for v in pg.vlines.iter().filter(|v| {
        // (the closing barline may stand a little past the staff lines' end)
        at_top(v.y0) && at_bottom(v.y1) && left - 0.2 * sp <= v.x && v.x <= right + 0.4 * sp
    }) {
        by_x.entry((v.x * 10.0).round() as i64).or_default().push(v);
    }
    // (a small staff's piece of a barline may be drawn a tenth of a point off the others')
    let mut merged: BTreeMap<i64, Vec<&crate::page::VLine>> = BTreeMap::new();
    let mut last: Option<i64> = None;
    for (x, vs) in by_x {
        let at = match last {
            Some(l) if x - l <= 2 => l,
            _ => x,
        };
        merged.entry(at).or_default().extend(vs);
        last = Some(at);
    }
    let by_x = merged;
    // (a stem has its notehead at it: stems of one length on every staff at one place, each
    // from its staff's top line to the bottom one, are a chord's)
    let stem = |v: &crate::page::VLine| {
        pg.glyphs.iter().any(|g| {
            smufl::head(g.code).is_some()
                && g.x0 - 0.3 * sp <= v.x
                && v.x <= g.x1 + 0.3 * sp
                && v.y0 - sp <= g.y
                && g.y <= v.y1 + sp
        })
    };
    // (in a system of four staves or more one may go without: a voice in long notes, a cantus
    // firmus, whose staff an edition leaves unbarred where a note is held through)
    let spared = usize::from(staves.len() >= 4);
    let xs: Vec<f64> = by_x
        .into_iter()
        .filter(|(_, vs)| {
            let crossed = staves
                .iter()
                .filter(|s| {
                    vs.iter()
                        .any(|v| v.y0 <= s.top() + near && s.bottom() - near <= v.y1)
                })
                .count();
            !vs.iter().any(|v| stem(v)) && crossed + spared >= staves.len()
        })
        .map(|(x, _)| x as f64 / 10.0)
        .collect();
    // (or, where the staff runs on a little past its last barline, nothing but a change of key,
    // time or clef announced for the next system stands after it: no note, no rest)
    let announces = |last: f64| {
        let (top, bottom) = (staves[0].top(), staves[staves.len() - 1].bottom());
        right - last < 10.0 * sp
            && !pg.glyphs.iter().any(|g| {
                g.x0 > last
                    && g.x0 < right
                    && top - 4.0 * sp < g.y
                    && g.y < bottom + 4.0 * sp
                    && (smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
            })
            && pg.glyphs.iter().any(|g| {
                g.x0 > last
                    && g.x0 < right
                    && top - sp < g.y
                    && g.y < bottom + sp
                    && (smufl::accidental(g.code).is_some()
                        || smufl::is_time(g.code)
                        || smufl::clef(g.code).is_some())
            })
    };
    if xs.iter().any(|x| (x - right).abs() <= 0.5 * sp)
        || xs
            .last()
            .is_some_and(|&last| xs.len() >= 2 && announces(last))
    {
        xs
    } else {
        Vec::new()
    }
}

/// Barlines an edition of old music sets outside the staves, so that no line cuts a long note:
/// at one place across the system, a line through each gap between two staves, from the upper
/// staff's bottom line to the lower's top line (Mensurstriche), or on every staff a tick that
/// stands on its top line. Looked for only where the system has no barline through its staves
/// but its last. A stem ends at its notes, not on a staff's outer line on every staff at once.
fn barlines_outside(pg: &Page, staves: &[Staff], sp: f64, left: f64, right: f64) -> Vec<f64> {
    let near = 0.15 * sp;
    let inside = |v: &&crate::page::VLine| left + 3.0 * sp < v.x && v.x <= right + 0.4 * sp;
    let mut between: BTreeMap<i64, BTreeSet<usize>> = BTreeMap::new();
    let mut ticks: BTreeMap<i64, BTreeSet<usize>> = BTreeMap::new();
    for v in pg.vlines.iter().filter(inside) {
        let x = (v.x * 10.0).round() as i64;
        for (i, s) in staves.iter().enumerate() {
            if let Some(next) = staves.get(i + 1) {
                if (v.y0 - s.bottom()).abs() <= near && (v.y1 - next.top()).abs() <= near {
                    between.entry(x).or_default().insert(i);
                }
            }
            let rise = s.top() - v.y0;
            if (v.y1 - s.top()).abs() <= near && rise > 1.0 * sp && rise < 5.0 * sp {
                ticks.entry(x).or_default().insert(i);
            }
        }
    }
    let gaps = staves.len() - 1;
    let all = |m: BTreeMap<i64, BTreeSet<usize>>, n: usize| -> Vec<f64> {
        m.into_iter()
            .filter(|(_, at)| n > 0 && at.len() == n)
            .map(|(x, _)| x as f64 / 10.0)
            .collect()
    };
    let lines = all(between, gaps);
    if lines.is_empty() {
        all(ticks, staves.len())
    } else {
        lines
    }
}

/// Barlines drawn thinner than the stems (capella's): the lines thinner than the page's stems that
/// run from a staff's top line to a staff's bottom line through every staff of the system. No stem
/// is thinner than the stems, so these are told from them where `full_height_lines` cannot be
/// (a thick closing barline is there too, and the width test finds only that).
fn thinner_than_stems(pg: &Page, staves: &[Staff], sp: f64, left: f64, right: f64) -> Vec<f64> {
    let stem = pg.stem_width(sp);
    let near = 0.15 * sp;
    let at_top = |y: f64| staves.iter().any(|s| (s.top() - y).abs() <= near);
    let at_bottom = |y: f64| staves.iter().any(|s| (s.bottom() - y).abs() <= near);
    let mut by_x: BTreeMap<i64, Vec<&crate::page::VLine>> = BTreeMap::new();
    for v in pg.vlines.iter().filter(|v| {
        v.w < stem - 0.04
            && at_top(v.y0)
            && at_bottom(v.y1)
            && left - 0.2 * sp <= v.x
            && v.x <= right + 0.4 * sp
    }) {
        by_x.entry((v.x * 10.0).round() as i64).or_default().push(v);
    }
    by_x.into_iter()
        .filter(|(_, vs)| {
            staves.iter().all(|s| {
                vs.iter()
                    .any(|v| v.y0 <= s.top() + near && s.bottom() - near <= v.y1)
            })
        })
        .map(|(x, _)| x as f64 / 10.0)
        .collect()
}

/// Whether a glyph is a notehead well out past a staff's outer line `edge` (`dir` -1 above, 1
/// below), further than the staff's ledger lines there reach: it is not that staff's.
fn other_systems_head(pg: &Page, h: &Glyph, edge: f64, dir: f64, sp: f64) -> bool {
    if smufl::head(h.code).is_none() || (h.y - edge) * dir < 3.0 * sp {
        return false;
    }
    // its ledger lines, each about a space past the one before (some programs set them off the
    // staff's spacing)
    let mut at = edge;
    while let Some(l) = pg.hlines.iter().find(|l| {
        let past = (l.y - at) * dir;
        0.5 * sp < past
            && past < 1.5 * sp
            && l.x0 <= h.x0 + 0.3 * sp
            && l.x1 >= h.x1 - 0.3 * sp
            && l.x1 - l.x0 < 6.0 * sp
    }) {
        at = l.y;
    }
    // the last ledger, or the staff's edge: its own head is on it or just past it
    (h.y - at) * dir >= 0.75 * sp
}

/// The top of the system after `si` on its page, or 0 when it is the page's last.
fn next_system_top(systems: &[System], si: usize) -> f64 {
    systems
        .get(si + 1)
        .filter(|n| n.page == systems[si].page)
        .and_then(|n| n.staves.first())
        .map_or(0.0, |s| s.top())
}

/// The bottom of the last staff's band: six spaces under it, but no lower than halfway to the
/// system below on the page (a high note of that system's first staff is that staff's).
fn last_staff_ceiling(bottom: f64, sp: f64, floor: f64) -> f64 {
    let hi = bottom + 6.0 * sp;
    if floor > bottom {
        hi.min((bottom + floor) / 2.0)
    } else {
        hi
    }
}

/// The top of the first staff's band: six spaces over it, but no higher than halfway to the
/// system above on the page (a low note of that system's last staff, on ledger lines, is
/// that staff's).
fn first_staff_floor(top: f64, sp: f64, ceiling: f64) -> f64 {
    let lo = top - 6.0 * sp;
    if ceiling > 0.0 && ceiling < top {
        lo.max((ceiling + top) / 2.0)
    } else {
        lo
    }
}

/// The foot of a system's last staff's band: 6 spaces under it, or halfway to the next staff
/// down the page when that is nearer (a system set close above the next one: a note over the
/// next system's top staff is that staff's).
fn band_floor(pg: &Page, last: &Staff, sp: f64) -> f64 {
    let below = pg
        .staves()
        .iter()
        .map(|s| s.top())
        .filter(|&t| t > last.bottom() + 0.5 * sp)
        .fold(f64::MAX, f64::min);
    (last.bottom() + 6.0 * sp).min((last.bottom() + below) / 2.0)
}

/// What a staff's voices hold of a bar: its longest voice's time; none where it only rests
/// through the bar.
fn held_by(voices: &[Vec<Ev>]) -> Option<Q> {
    voices
        .iter()
        .filter(|v| v.iter().any(|e| e.rest != crate::staff::Rest::Bar))
        .map(|v| v.iter().map(|e| e.takes()).sum::<Q>())
        .max()
}

/// A bar that may be short (a score's first or last), read so: where one staff's notes fill the
/// whole bar, the bar is not short, and each staff read as shorter (some of its rests hidden) is
/// read again as in any other bar: its voices fill the bar or it is left unread. Where the bar is
/// short and the staves with notes agree how long it is (and one staff more, of notes or rests),
/// a staff of rests alone that rests for less has rests hidden too: it rests through the bar.
fn not_short_where_filled(voices: &mut BarVoices, evs: &[Vec<Ev>], sp: f64, len: Q, right: f64) {
    let noted = |vs: &Vec<Vec<Ev>>| vs.iter().flatten().any(|e| e.is_note());
    let lengths: BTreeSet<Q> = voices
        .iter()
        .filter_map(|v| v.as_ref().ok())
        .filter(|vs| noted(vs))
        .filter_map(|vs| held_by(vs))
        .collect();
    let Some(&longest) = lengths.iter().next_back() else {
        return;
    };
    // (agreed: by every staff with notes, and by two staves at least)
    let as_long =
        |v: &Result<Vec<Vec<Ev>>, String>| v.as_ref().is_ok_and(|vs| held_by(vs) == Some(longest));
    let agreed = lengths.len() == 1 && voices.iter().filter(|v| as_long(v)).count() >= 2;
    for (v, ev) in voices.iter_mut().zip(evs) {
        let shorter = v.as_ref().is_ok_and(|vs| {
            held_by(vs).is_some_and(|h| h < longest) && (longest == len || !noted(vs))
        });
        if shorter && (longest == len || agreed) {
            *v = voices_of(ev.clone(), sp, longest, Some(right), false).map_err(|e| e.0);
        }
    }
}

/// Whether a staff's voices were filled out with blank time (rests the program hid).
fn padded(voices: &[Vec<Ev>]) -> bool {
    let blank = |e: &Ev| e.rest == crate::staff::Rest::Blank;
    voices.iter().flatten().any(blank)
}

/// A bar shorter than its time where some staff has two voices, one with rests hidden: the bar's
/// length is what two staves at least, each a single line of notes and rests, both hold; and it
/// is the bar's if every staff then reads as a whole bar of that length with nothing over. The
/// staves' voices so read.
fn short_as_its_lines_say(
    evs: &[Vec<Ev>],
    sp: f64,
    len: Q,
    right: f64,
) -> Option<Vec<Vec<Vec<Ev>>>> {
    let lines: Vec<Q> = evs
        .iter()
        .filter_map(|ev| voices_of(ev.clone(), sp, len, Some(right), true).ok())
        .filter(|vs| vs.len() == 1 && vs[0].iter().any(|e| e.is_note()) && !padded(vs))
        .filter_map(|vs| held_by(&vs))
        .collect();
    let short = *lines.first()?;
    if lines.len() < 2 || lines.iter().any(|&l| l != short) || short >= len {
        return None;
    }
    let read: Vec<Vec<Vec<Ev>>> = evs
        .iter()
        .map(|ev| voices_of(ev.clone(), sp, short, Some(right), false).ok())
        .collect::<Option<_>>()?;
    let whole = read.iter().all(|vs| held_by(vs).is_none_or(|h| h == short));
    whole.then_some(read)
}

/// A note whose head another voice shares is printed without its dot by some programs (the
/// other voice's note has none). Where such a note is beamed to the next note of its voice and
/// the voice was given blank time between the two, half the note's length, the time is the
/// note's dot: no rest hides inside a beam. So too where the blank time was put after the second
/// note, and that note stands well right of what the staff's other voice has at the time it was
/// given, and nowhere else than what it has half the first note's length later.
fn dots_hidden_under_a_beam(voices: &mut [Vec<Ev>], sp: f64) {
    let blank = |e: &Ev| e.rest == crate::staff::Rest::Blank;
    let same = |a: &Glyph, b: &Glyph| a.x0 == b.x0 && a.y == b.y;
    // where the other voices have something printed at a time
    let others_at = |vs: &[Vec<Ev>], vi: usize, at: Q| -> Vec<f64> {
        let mut xs = Vec::new();
        for v in (vs.iter().enumerate()).filter(|(vj, _)| *vj != vi) {
            let mut t = Q::ZERO;
            for e in v.1 {
                if t == at && !blank(e) && e.grace.is_none() {
                    xs.push(e.x);
                }
                t += e.takes();
            }
        }
        xs
    };
    for vi in 0..voices.len() {
        let (mut k, mut t) = (0, Q::ZERO);
        while k + 2 < voices[vi].len() {
            let a = &voices[vi][k];
            let half = a.dur / Q::int(2);
            let dotless =
                a.is_note() && a.grace.is_none() && a.tuplets.is_empty() && a.dur.is_power_of_two();
            let shared = (voices.iter().enumerate())
                .filter(|(vj, _)| *vj != vi)
                .flat_map(|(_, v)| v.iter())
                .any(|o| o.heads.iter().any(|h| a.heads.iter().any(|g| same(g, h))));
            let beamed =
                |b: &Ev| b.is_note() && a.beam_polys.intersection(&b.beam_polys).next().is_some();
            let (m, n) = (&voices[vi][k + 1], &voices[vi][k + 2]);
            // the note, blank time, the note beamed to it
            let between = blank(m) && m.dur == half && beamed(n);
            // the note, the note beamed to it, blank time: the second note's place says when
            let after = beamed(m) && blank(n) && n.dur == half && {
                let now = others_at(voices, vi, t + a.dur);
                let then = others_at(voices, vi, t + a.dur + half);
                now.iter().any(|x| m.x - x > 0.8 * sp)
                    && then.iter().all(|x| (m.x - x).abs() < 0.8 * sp)
            };
            t += a.takes();
            if dotless && shared && (between || after) {
                voices[vi][k].dur += half;
                voices[vi].remove(if between { k + 1 } else { k + 2 });
                t += half;
            }
            k += 1;
        }
    }
}

/// A bar's rest standing for a staff's bar: one left unread, or with nothing in it.
fn bar_rest(len: Q, x: f64) -> Ev {
    let mut rest = Ev::spacer(len, x);
    rest.rest = crate::staff::Rest::Bar;
    rest
}

/// Staff `i`'s band of the page, top and bottom: halfway to the staves either side, and for a
/// system's outer staves six spaces out or halfway to the system beside.
fn staff_band(
    pg: &Page,
    mine: &[Staff],
    i: usize,
    sp: f64,
    ceiling: f64,
    floor: f64,
) -> (f64, f64) {
    let lo = if i == 0 {
        first_staff_floor(mine[0].top(), sp, ceiling)
    } else {
        (mine[i - 1].bottom() + mine[i].top()) / 2.0
    };
    let hi = if i + 1 == mine.len() {
        last_staff_ceiling(mine[i].bottom(), sp, floor).min(band_floor(pg, &mine[i], sp))
    } else {
        (mine[i].bottom() + mine[i + 1].top()) / 2.0
    };
    (lo, hi)
}

/// The heads out past a system's outer staff's band (`band` its limit, `dir` -1 above the staff's
/// top line `edge`, 1 below its bottom line) that the staff's ledger lines reach, a line to each
/// space all the way: they are the staff's however far out (a low bass note seven lines under),
/// and are added to its glyphs with their accidentals and dots.
fn past_band(
    pg: &Page,
    edge: f64,
    dir: f64,
    band: f64,
    sides: (f64, f64),
    sp: f64,
    glyphs: &mut Vec<Glyph>,
) {
    let heads: Vec<Glyph> = pg
        .glyphs
        .iter()
        .filter(|h| {
            smufl::head(h.code).is_some()
                && sides.0 <= h.x0
                && h.x0 <= sides.1
                && (h.y - band) * dir > 0.0
                && (h.y - edge) * dir >= 3.0 * sp
                && (h.y - edge) * dir < 16.0 * sp
                && !other_systems_head(pg, h, edge, dir, sp)
        })
        .copied()
        .collect();
    for h in heads {
        let goes = |g: &Glyph| {
            let off = if g.code == smufl::DOT { 0.7 } else { 0.3 };
            (g.y - h.y).abs() < off * sp
                && g.x0 > h.x0 - 4.0 * sp
                && g.x0 < h.x1 + 2.0 * sp
                && (g.x0 == h.x0 && g.code == h.code
                    || smufl::accidental(g.code).is_some()
                    || g.code == smufl::DOT)
        };
        for g in pg.glyphs.iter().filter(|g| goes(g)) {
            if !glyphs
                .iter()
                .any(|o| o.code == g.code && o.x0 == g.x0 && o.y == g.y)
            {
                glyphs.push(*g);
            }
        }
    }
}

/// What stands in a staff's bar that was read as holding nothing, if anything does: a notehead
/// or a rest in the staff's `band` between the bar's two `sides` that no other staff's bar
/// (`theirs`) took, or a stem through the staff's lines that is none of theirs. A bar with any of
/// these is not empty: something of it was passed over (a head out past the ledger lines, a rest
/// far off the staff, a head of a shape not known).
fn left_in_empty_bar(
    pg: &Page,
    staff: &Staff,
    band: (f64, f64),
    sides: (f64, f64),
    sp: f64,
    theirs: &[&Ev],
) -> Option<&'static str> {
    let (l, r) = sides;
    // any notehead, note or rest of the music font, known or not
    let of_a_note = |c: u32| {
        smufl::head(c).is_some()
            || smufl::rest(c).is_some()
            || (0xE0A0..=0xE21F).contains(&c)
            || (0xE4E0..=0xE4FF).contains(&c)
    };
    let taken = |g: &Glyph| {
        theirs.iter().any(|e| {
            e.heads.iter().any(|h| h.x0 == g.x0 && h.y == g.y)
                || matches!(&e.rest, crate::staff::Rest::Printed(p) if p.x0 == g.x0 && p.y == g.y)
        })
    };
    let inside = |g: &&Glyph| l < g.x0 && g.x0 < r && band.0 <= g.y && g.y <= band.1;
    if pg
        .glyphs
        .iter()
        .filter(inside)
        .any(|g| of_a_note(g.code) && !taken(g))
    {
        return Some("a notehead or a rest stands in it");
    }
    let line_w = pg.barline_width(sp);
    let stem = pg.vlines.iter().any(|v| {
        l + 0.3 * sp < v.x
            && v.x < r - 0.3 * sp
            && v.w < line_w
            && v.y1 - v.y0 > 1.2 * sp
            && v.y0 < staff.bottom()
            && v.y1 > staff.top()
            && !pg.in_frame(v.x, (v.y0 + v.y1) / 2.0)
            && !theirs
                .iter()
                .any(|e| e.stem.is_some_and(|s| s.x == v.x && s.y0 == v.y0))
    });
    stem.then_some("a stem stands in it")
}

/// Whether nothing of a note is printed on a staff where a voice of it was read as having
/// blank time: no beam that is none of the bar's notes', and no accidental standing clear of
/// the note after it. (A beam or a sharp with no note under it is a note that was not read.)
fn nothing_where_blank(
    pg: &Page,
    staff: &Staff,
    voice: &[Ev],
    sides: (f64, f64),
    sp: f64,
    theirs: &[&Ev],
) -> bool {
    let (top, bottom) = (staff.top() - 3.0 * sp, staff.bottom() + 3.0 * sp);
    let blank = |e: &Ev| e.rest == crate::staff::Rest::Blank;
    (0..voice.len()).filter(|&k| blank(&voice[k])).all(|k| {
        let before = voice[..k]
            .iter()
            .rev()
            .find(|e| !blank(e) && e.grace.is_none());
        let after = voice[k + 1..].iter().find(|e| !blank(e));
        let x0 = before.map_or(sides.0, |e| e.x + 1.5 * sp);
        let x1 = after.map_or(sides.1, |e| e.x);
        let beam = pg.polys.iter().enumerate().any(|(n, poly)| {
            let xs = poly.iter().map(|p| p.0);
            let (lo, hi) = xs.fold((f64::MAX, f64::MIN), |a, x| (a.0.min(x), a.1.max(x)));
            let y = poly.iter().map(|p| p.1).sum::<f64>() / poly.len().max(1) as f64;
            lo.max(x0) + 0.5 * sp < hi.min(x1)
                && top < y
                && y < bottom
                && !theirs.iter().any(|e| e.beam_polys.contains(&n))
        });
        let sign = pg.glyphs.iter().any(|g| {
            smufl::accidental(g.code).is_some()
                && x0 < g.x0
                && g.x1 < x1 - 4.5 * sp
                && top < g.y
                && g.y < bottom
        });
        !beam && !sign
    })
}

/// Whether a notehead or a rest of the music font stands in a staff's `band` between the bar's
/// `sides` that none of the bar's events (`theirs`) took: a note the solver was not given. (An
/// augmentation dot is no note's head: a solved bar's dotted notes have them.)
fn head_passed_over(pg: &Page, band: (f64, f64), sides: (f64, f64), theirs: &[&Ev]) -> bool {
    let of_a_note = |c: u32| {
        c != 0xE1E7
            && (smufl::head(c).is_some()
                || smufl::rest(c).is_some()
                || (0xE0A0..=0xE21F).contains(&c)
                || (0xE4E0..=0xE4FF).contains(&c))
    };
    let taken = |g: &Glyph| {
        theirs.iter().any(|e| {
            e.heads.iter().any(|h| h.x0 == g.x0 && h.y == g.y)
                || matches!(&e.rest, crate::staff::Rest::Printed(p) if p.x0 == g.x0 && p.y == g.y)
        })
    };
    let inside = |g: &&Glyph| sides.0 < g.x0 && g.x0 < sides.1 && band.0 <= g.y && g.y <= band.1;
    (pg.glyphs.iter())
        .filter(inside)
        .any(|g| of_a_note(g.code) && !taken(g))
}

/// A bar's unread staves solved by `spacing::solve`, where a read staff's notes fill the bar (its
/// length is then sure), every staff is in the score's time, and nothing printed in a solved
/// staff's bar was passed over. One entry a staff: its voices if solved.
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
fn spaced(
    pg: &Page,
    mine: &[Staff],
    names: &[String],
    events: &[Vec<Ev>],
    voices: &BarVoices,
    own: &[Option<(i64, i64)>],
    sp: f64,
    (len, sides, (ceiling, floor)): (Q, (f64, f64), (f64, f64)),
) -> Vec<Option<Vec<Vec<Ev>>>> {
    let none = vec![None; voices.len()];
    let full = voices.iter().any(|v| {
        v.as_ref()
            .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()) && !padded(vs))
    });
    if !full || voices.iter().all(|v| v.is_ok()) || own.iter().any(|t| t.is_some()) {
        return none;
    }
    let parts: Vec<&str> = (names.iter())
        .map(|n| n.split('.').next().unwrap_or(n))
        .collect();
    let staves: Vec<crate::spacing::StaffIn> = (0..voices.len())
        .map(|i| crate::spacing::StaffIn {
            part: parts[i],
            events: &events[i],
            read: voices[i].as_ref().ok().map(|v| &v[..]),
        })
        .collect();
    let mut solved = crate::spacing::solve(&staves, sp, len, sides.1);
    // (a dot two voices' notes share: solved once for each way it may be given out)
    if matches!(solved, Err(e) if e == crate::spacing::UNSURE) {
        if let Some(one) = crate::dotways::solve(&staves, sp, len, sides.1) {
            solved = Ok(one);
        }
    }
    let Ok(mut solved) = solved else {
        return none;
    };
    let theirs: Vec<&Ev> = events.iter().flatten().collect();
    for (i, vs) in solved.iter_mut().enumerate() {
        let band = staff_band(pg, mine, i, sp, ceiling, floor);
        let clean = |vs: &Vec<Vec<Ev>>| {
            !head_passed_over(pg, band, sides, &theirs)
                && (vs.iter()).all(|v| nothing_where_blank(pg, &mine[i], v, sides, sp, &theirs))
        };
        if vs.as_ref().is_some_and(|vs| !clean(vs)) {
            return none;
        }
    }
    solved
}

/// An empty staff's bar, held so far as a bar's rest, made blank time of the bar's length
/// (where the format has lengths for it).
fn blank_if_bar_rest(voices: &mut [Vec<Ev>], len: Q) {
    let [v] = voices else { return };
    let [e] = &mut v[..] else { return };
    if e.rest == crate::staff::Rest::Bar && crate::write::plain_lengths(len).is_ok() {
        e.rest = crate::staff::Rest::Blank;
        e.dur = len;
    }
}

#[allow(clippy::too_many_arguments)]
fn read_system(
    pg: &Page,
    sys: &System,
    names: &[String],
    carry: &mut Carry,
    first_piece: bool,
    last_piece: bool,
    ceiling: f64,
    floor: f64,
    sung: &BTreeSet<usize>,
) -> Res<SystemRead> {
    let mine = &sys.staves;
    let sp = mine[0].sp();
    let mut left = mine.iter().map(|s| s.left).fold(f64::MAX, f64::min);
    let right = mine.iter().map(|s| s.right).fold(f64::MIN, f64::max);
    let top0 = mine[0].top();
    let bot0 = mine[0].bottom();
    // each staff's glyphs: its own band, halfway to the staves either side
    let staff_glyphs: Vec<Vec<Glyph>> = (0..mine.len())
        .map(|i| {
            let lo = if i == 0 {
                first_staff_floor(mine[0].top(), sp, ceiling)
            } else {
                (mine[i - 1].bottom() + mine[i].top()) / 2.0
            };
            let hi = if i + 1 == mine.len() {
                last_staff_ceiling(mine[i].bottom(), sp, floor).min(band_floor(pg, &mine[i], sp))
            } else {
                (mine[i].bottom() + mine[i + 1].top()) / 2.0
            };
            pg.glyphs
                .iter()
                .filter(|g| lo <= g.y && g.y <= hi && left - 2.0 * sp <= g.x0 && g.x0 <= right + sp)
                .copied()
                .collect()
        })
        .collect();
    let mut staff_glyphs = staff_glyphs;
    // what an edition of old music sets before the piece's first clefs is not its music
    let prefatory = first_piece
        .then(|| prefatory_end(pg, &staff_glyphs, mine, left, right))
        .flatten();
    if let Some(cut) = prefatory {
        for gs in staff_glyphs.iter_mut() {
            gs.retain(|g| (g.x0 + g.x1) / 2.0 >= cut);
        }
        left = cut;
    }
    if first_piece {
        let ranges = ranges_after_signatures(pg, &staff_glyphs, sp);
        for (gs, out) in staff_glyphs.iter_mut().zip(&ranges) {
            gs.retain(|g| !out.contains(g));
        }
    }
    // a note between two staves is the staff's whose ledger lines reach it (halfway is only a
    // guess): it goes there with its accidentals and dots
    // a head out past the system's outer staves that no ledger line of theirs reaches, toward
    // the system beside on the page, is that system's
    let last = mine.len() - 1;
    if ceiling > 0.0 {
        staff_glyphs[0].retain(|g| !other_systems_head(pg, g, mine[0].top(), -1.0, sp));
    }
    if floor > 0.0 {
        staff_glyphs[last].retain(|g| !other_systems_head(pg, g, mine[last].bottom(), 1.0, sp));
    }
    for i in 0..mine.len().saturating_sub(1) {
        let (above, below) = (mine[i].bottom(), mine[i + 1].top());
        let ledgers_reach = |h: &Glyph, from: f64, dir: f64| -> bool {
            let mut k = 1;
            loop {
                let y = from + dir * k as f64 * sp;
                let found = pg.hlines.iter().any(|l| {
                    (l.y - y).abs() < 0.15 * sp
                        && l.x0 <= h.x0 + 0.3 * sp
                        && l.x1 >= h.x1 - 0.3 * sp
                        && l.x1 - l.x0 < 4.0 * sp
                });
                if !found {
                    break;
                }
                k += 1;
            }
            // the last ledger, or the staff's edge: the head on it or just past it
            let edge = from + dir * (k - 1) as f64 * sp;
            (h.y - edge) * dir < 0.75 * sp && ledgers_end_at_a_head(pg, h, edge, k, sp)
        };
        let gap = |h: &Glyph| above + 0.6 * sp < h.y && h.y < below - 0.6 * sp;
        let heads: Vec<(usize, Glyph)> = [i, i + 1]
            .iter()
            .flat_map(|&s| {
                staff_glyphs[s]
                    .iter()
                    .filter(|g| smufl::head(g.code).is_some() && gap(g))
                    .map(move |g| (s, *g))
            })
            .collect();
        for (from_staff, h) in heads {
            let up = ledgers_reach(&h, above, 1.0);
            let down = ledgers_reach(&h, below, -1.0);
            let to = match (up, down) {
                (true, false) => i,
                (false, true) => i + 1,
                _ => continue,
            };
            if to == from_staff {
                continue;
            }
            // (a dot a half space off: its head is on a line)
            let goes = |g: &Glyph| {
                let off = if g.code == smufl::DOT { 0.7 } else { 0.3 };
                (g.y - h.y).abs() < off * sp
                    && g.x0 > h.x0 - 4.0 * sp
                    && g.x0 < h.x1 + 2.0 * sp
                    && (g.x0 == h.x0 && g.code == h.code
                        || smufl::accidental(g.code).is_some()
                        || g.code == smufl::DOT)
            };
            let moved: Vec<Glyph> = staff_glyphs[from_staff]
                .iter()
                .filter(|g| goes(g))
                .copied()
                .collect();
            staff_glyphs[from_staff].retain(|g| !goes(g));
            staff_glyphs[to].extend(moved);
        }
    }
    above_system(pg, &mine[0], ceiling, &mut staff_glyphs[0]);
    // a head out past an outer staff's band on ledger lines that reach it from the staff
    let band = staff_band(pg, mine, 0, sp, ceiling, floor).0;
    let sides = (left - 2.0 * sp, right + sp);
    past_band(
        pg,
        mine[0].top(),
        -1.0,
        band,
        sides,
        sp,
        &mut staff_glyphs[0],
    );
    let band = staff_band(pg, mine, last, sp, ceiling, floor).1;
    past_band(
        pg,
        mine[last].bottom(),
        1.0,
        band,
        sides,
        sp,
        &mut staff_glyphs[last],
    );
    let first_event = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
        .map(|g| g.x0)
        .chain(multi_rests(pg, &mine[0], sp).into_iter().map(|m| m.0))
        .fold(right, f64::min);
    // barlines: thick or thin lines through the top staff
    let line_w = pg.barline_width(sp);
    let mut xs: Vec<f64> = pg
        .vlines
        .iter()
        .filter(|v| {
            v.w >= line_w
                && v.y0 <= top0 + 0.4 * sp
                && v.y1 >= bot0 - 0.4 * sp
                && left - 0.2 * sp <= v.x
                && v.x <= right + 0.2 * sp
        })
        .map(|v| (v.x * 10.0).round() / 10.0)
        .collect();
    // (and where some are drawn wide, a repeat's or an ending's, the plain ones between them
    // may still be as thin as the stems)
    xs.extend(full_height_lines(pg, mine, sp, left, right));
    xs.extend(thinner_than_stems(pg, mine, sp, left, right));
    if !bars_drawn_wide(&xs, left, right, first_event, sp) {
        xs.extend(barlines_outside(pg, mine, sp, left, right));
    }
    xs.sort_by(f64::total_cmp);
    xs.dedup();
    let mut groups: Vec<Vec<f64>> = Vec::new();
    for x in xs {
        match groups.last_mut() {
            Some(g) if x - g.last().unwrap() < 2.5 * sp => g.push(x),
            _ => groups.push(vec![x]),
        }
    }
    // a barline before the first note is the system's opening (a repeat's start after the key)
    let opening: Vec<Vec<f64>> = groups
        .iter()
        .filter(|g| g.last().unwrap() - left > 3.0 * sp && *g.last().unwrap() < first_event)
        .cloned()
        .collect();
    let groups: Vec<Vec<f64>> = groups
        .into_iter()
        .filter(|g| g.last().unwrap() - left > 3.0 * sp && *g.last().unwrap() >= first_event)
        .collect();
    // a barline that only closes a break in the lines (the coda's start, set apart) ends no bar
    let mut groups = groups;
    let mut k = 1;
    while k < groups.len() {
        let (from, to) = (*groups[k - 1].last().unwrap(), groups[k][0]);
        if mine[0]
            .breaks
            .iter()
            .any(|&(a, b)| a < from + 1.0 * sp && b > to - 1.0 * sp)
        {
            groups.remove(k);
        } else {
            k += 1;
        }
    }
    // (a system with no barline at all is a piece of a bar that runs on over its end)
    let continues = carry.runs.open;
    if !crate::longbars::all_one_piece(&mut carry.runs, groups.len(), sys.page, &staff_glyphs)
        && groups.is_empty()
    {
        return Err(Untaken::new(crate::longbars::NO_BARLINES));
    }
    carry.runs.open = match groups.is_empty() {
        true => Some(right),
        false => open_end(&staff_glyphs, &groups, right, sp),
    }
    .map(|end| groups.push(vec![end]))
    .is_some();
    let mut edges = vec![left];
    edges.extend(groups.iter().map(|g| g[0]));
    let mut styles: Vec<(Option<&'static str>, Option<&'static str>)> = Vec::new();
    for g in opening.iter().chain(groups.iter()) {
        let ws: Vec<(f64, f64)> = pg
            .vlines
            .iter()
            .filter(|v| {
                g.contains(&((v.x * 10.0).round() / 10.0)) && (v.y0 - top0).abs() <= 0.4 * sp
            })
            .map(|v| (v.w, v.x))
            .collect();
        let thick: Vec<f64> = ws
            .iter()
            .filter(|(w, _)| *w > 0.3 * sp)
            .map(|(_, x)| *x)
            .collect();
        let thin: Vec<f64> = ws
            .iter()
            .filter(|(w, _)| *w <= 0.3 * sp)
            .map(|(_, x)| *x)
            .collect();
        let dots: Vec<f64> = pg
            .glyphs
            .iter()
            .filter(|d| {
                smufl::is_repeat_dot(d.code)
                    && (d.x0 - g[0]).abs() < 2.5 * sp
                    && top0 - sp < d.y
                    && d.y < bot0 + sp
            })
            .map(|d| d.x0)
            .collect();
        let max = |v: &[f64]| v.iter().cloned().fold(f64::MIN, f64::max);
        let min = |v: &[f64]| v.iter().cloned().fold(f64::MAX, f64::min);
        let (mut end, mut start) = (None, None);
        if !thick.is_empty() && !dots.is_empty() && min(&dots) < min(&thick) {
            end = Some("repeat-end");
        }
        if !thick.is_empty() && !dots.is_empty() && max(&dots) > max(&thick) {
            start = Some("repeat-start");
        }
        if end.is_none() {
            if !thick.is_empty() && !thin.is_empty() && max(&thick) > max(&thin) {
                if dots.is_empty() {
                    end = Some("final");
                }
            } else if thin.len() >= 2 && thick.is_empty() {
                end = Some("double");
            }
        }
        styles.push((end, start));
    }
    let opens_with = if opening.is_empty() {
        None
    } else {
        styles[0].1
    };
    let styles = styles[opening.len()..].to_vec();

    // clefs, key and time at the system's start
    let mut clefs = Vec::new();
    let mut clef_changes = Vec::new();
    for (i, gs) in staff_glyphs.iter().enumerate() {
        let clef = match (
            opening_clef(gs, &mine[i], first_event),
            carry.clef.get(&names[i]),
        ) {
            (Some(c), _) => c,
            (None, Some(c)) => c,
            (None, None) => return Err(Untaken::new("a staff with no clef at the start")),
        };
        // a clef other than the one before, or a staff's first that is not the format's default
        let before = carry.clef.get(&names[i]).copied();
        let change = match before {
            Some(b) => (b != clef).then_some(clef),
            None if !first_piece => Some(clef),
            None => None,
        };
        clefs.push(clef);
        clef_changes.push(change);
    }
    let g0 = &staff_glyphs[0];
    // the key signature: the accidentals before the first note, set evenly one after another;
    // one after a wider gap is the first note's own. A lone one beside a note at its height is
    // the note's.
    let mut before: Vec<&Glyph> = g0
        .iter()
        .filter(|g| smufl::accidental(g.code).is_some() && g.x0 < first_event && g.y < bot0 + sp)
        .collect();
    before.sort_by(|a, b| a.x0.total_cmp(&b.x0));
    let beside_note = |g: &Glyph| crate::key::beside_note(g, g0, 3.0, sp);
    let mut sig: Vec<&Glyph> = Vec::new();
    for g in before {
        let gap = sig.last().map(|p| g.x0 - p.x0);
        let step = if sig.len() >= 2 {
            Some(sig[1].x0 - sig[0].x0)
        } else {
            None
        };
        let fits = match (gap, step) {
            (None, _) => true,
            (Some(d), Some(s)) => d < 1.5 * s && d < 2.0 * sp,
            (Some(d), None) => d < 1.6 * sp,
        };
        if !fits {
            break;
        }
        sig.push(g);
    }
    if sig.len() == 1 && beside_note(sig[0]) {
        sig.clear();
    }
    // where the system's clefs, key and time end
    let opening_end = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| {
            g.x0 < first_event
                && (smufl::clef(g.code).is_some()
                    || smufl::is_time(g.code)
                    || sig.iter().any(|s| (s.x0 - g.x0).abs() < 0.3 * sp))
        })
        .map(|g| g.x1 + 0.1)
        .fold(f64::MIN, f64::max)
        .max(left);
    let ev_x: Vec<f64> = staff_glyphs
        .iter()
        .flatten()
        .filter(|g| smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
        .map(|g| g.x1)
        .collect();
    // each staff's own time, bar by bar, and the score's
    let times = crate::times::read(
        &crate::times::Seen {
            staff_glyphs: &staff_glyphs,
            staves: mine,
            names,
            first_event,
            edges: &edges,
            ev_x: &ev_x,
            sp,
            size: pg.size,
        },
        &crate::times::Before {
            score: carry.time,
            staves: &carry.staff_times,
            signs: &carry.time_signs,
            every: carry.every_staff_times,
            top: &carry.top,
        },
    )?;
    let bar_times = &times.score;
    let len_of = |i: usize, b: usize| bar_len(times.at[i][b]);
    // (each staff's own time where it is not the bar's: the unnumbered tuplets leave it be)
    let own: Vec<Vec<Option<(i64, i64)>>> = (0..groups.len())
        .map(|b| {
            (times.at.iter())
                .map(|t| Some(t[b]).filter(|t| *t != bar_times[b]))
                .collect()
        })
        .collect();
    let first_number = if first_piece { 1 } else { carry.next_bar };
    if continues {
        carry.runs.joins.push(first_number);
    }

    // clefs changed inside the system: each staff's clef from where it stands on
    let mut clef_runs: Vec<Vec<(f64, &'static str)>> = Vec::new();
    let mut clef_marks: Vec<(usize, f64, &'static str)> = Vec::new();
    for (i, gs) in staff_glyphs.iter().enumerate() {
        let mut run = vec![(f64::MIN, clefs[i])];
        let mut inner: Vec<&Glyph> = gs
            .iter()
            .filter(|g| clef_of(g, &mine[i]).is_some() && g.x0 > first_event)
            .collect();
        inner.sort_by(|a, b| a.x0.total_cmp(&b.x0));
        for g in inner {
            let c = clef_of(g, &mine[i]).unwrap();
            if c != run.last().unwrap().1 {
                run.push((g.x0, c));
                clef_marks.push((i, g.x1, c));
            }
        }
        clef_runs.push(run);
    }
    let end_clefs: Vec<&'static str> = clef_runs.iter().map(|r| r.last().unwrap().1).collect();
    // each staff's own key, bar by bar; a signature inside the system is no note's accidentals
    let keys = system_keys(
        &staff_glyphs,
        mine,
        first_event,
        &edges,
        &clef_runs,
        names,
        carry,
        first_piece,
    );
    for (gs, sig) in staff_glyphs.iter_mut().zip(&keys.inner) {
        gs.retain(|g| {
            !sig.iter()
                .any(|s| s.code == g.code && s.x0 == g.x0 && s.y == g.y)
        });
    }
    let opening_end = opening_end.max(keys.opening_end);
    let bar_keys = common_keys(&keys, carry.fifths);
    let fifths = bar_keys[0];
    // every staff's every bar
    let mut per_bar: Vec<Vec<Vec<Ev>>> = vec![Vec::new(); groups.len()];
    // how many bars each bar stands for: a multi-bar rest's count, else one
    let mut rests_of: Vec<i64> = vec![1; groups.len()];
    let multis: Vec<Vec<(f64, f64)>> = mine.iter().map(|st| multi_rests(pg, st, sp)).collect();
    // the staves' bars with nothing read in them, each with its left and right
    let mut empties: BTreeMap<(usize, usize), (f64, f64)> = BTreeMap::new();
    for b in 0..groups.len() {
        let l = if b > 0 {
            edges[b]
        } else {
            // after the clef, key and time: the first note's own accidental is the bar's
            first_event - 0.5 * sp
        }
        .min(if b == 0 { opening_end } else { f64::MAX });
        let r = edges[b + 1];
        // a multi-bar rest across every staff: that many bars' rests, as the number over or
        // under it says
        let mut multi: Vec<(f64, f64)> = multis
            .iter()
            .filter_map(|ms| ms.iter().find(|m| l < m.0 && m.1 < r).copied())
            .collect();
        if multi.is_empty() {
            // (the old style's signs are other rests too: only where they add up to the number)
            multi = staff_glyphs
                .iter()
                .filter_map(|gs| old_style_rest(gs, (l, r)))
                .map(|((x0, x1), bars)| ((x0 - 2.0 * sp, x1 + 2.0 * sp), bars))
                .filter(|&(span, bars)| rest_count(pg, mine, span, sp) == Some(bars))
                .map(|(span, _)| span)
                .collect();
        }
        if multi.len() == mine.len() {
            let (x0, x1) = multi[0];
            let count = rest_count(pg, mine, (x0, x1), sp);
            if count.is_none() {
                let why = format!(
                    "bar {}: a multi-bar rest without its count",
                    first_number + b as i64
                );
                if !carry.partial {
                    return Err(Untaken(why));
                }
                // (that bar alone is unread: one bar's rest until someone reads its number)
                carry.unread.extend(names.iter().map(|name| Unread {
                    bar: first_number + b as i64,
                    staff: name.clone(),
                    why: why.clone(),
                    place: None,
                    beside: Vec::new(),
                }));
            }
            let n = count.unwrap_or(1);
            if n < 1 {
                return Err(Untaken(format!(
                    "bar {}: a multi-bar rest of no bars",
                    first_number + b as i64
                )));
            }
            rests_of[b] = n;
            for i in 0..mine.len() {
                let mut rest = Ev::spacer(len_of(i, b), x0);
                rest.rest = crate::staff::Rest::Bar;
                per_bar[b].push(vec![rest]);
            }
            continue;
        }
        for (i, st) in mine.iter().enumerate() {
            let bar_name = |e: Untaken| {
                Untaken(format!(
                    "bar {}, {}: {}",
                    first_number + b as i64,
                    names[i],
                    e.0
                ))
            };
            // (by its own staff space: a system may set a small staff, a cue's or an
            // instrument's, above full-sized ones; the system's, when they differ only by the
            // rounding of where the lines were drawn)
            let sp = match (st.sp() / mine[0].sp() - 1.0).abs() > 0.1 {
                true => st.sp(),
                false => mine[0].sp(),
            };
            let ev = read_staff_bar(pg, &staff_glyphs[i], st, l, r, sp, &clef_runs[i])
                .and_then(|ev| match ev.is_empty() {
                    true => Err(Untaken::new("a staff with nothing on it")),
                    false => Ok(ev),
                })
                .map_err(bar_name);
            // (whether it is empty is settled below, when the other staves' bars are read)
            let ev = match ev {
                Err(e) if e.0.ends_with("a staff with nothing on it") => {
                    empties.insert((b, i), (l, r));
                    Ok(vec![bar_rest(bar_len(bar_times[b]), l)])
                }
                ev => ev,
            };
            match ev {
                Ok(ev) => per_bar[b].push(ev),
                Err(e) if carry.partial => {
                    carry.unread.push(Unread {
                        bar: first_number + b as i64,
                        staff: names[i].clone(),
                        why: e.0,
                        place: None,
                        beside: Vec::new(),
                    });
                    let mut rest = Ev::spacer(len_of(i, b), l);
                    rest.rest = crate::staff::Rest::Bar;
                    per_bar[b].push(vec![rest]);
                }
                Err(e) => return Err(e),
            }
        }
    }

    // a staff with nothing in a bar (its rest hidden: a piano's hands on one staff, a part that
    // waits) has an empty bar, if nothing of its own was passed over there
    for (&(b, i), &(l, r)) in empties.clone().iter() {
        let band = staff_band(pg, mine, i, sp, ceiling, floor);
        let others = (0..mine.len()).filter(|&j| j != i);
        let theirs: Vec<&Ev> = others.flat_map(|j| per_bar[b][j].iter()).collect();
        if let Some(what) = left_in_empty_bar(pg, &mine[i], band, (l, r), sp, &theirs) {
            empties.remove(&(b, i));
            let why = format!(
                "bar {}, {}: a staff with nothing read on it ({what})",
                first_number + b as i64,
                names[i]
            );
            if !carry.partial {
                return Err(Untaken(why));
            }
            carry.unread.push(Unread {
                bar: first_number + b as i64,
                staff: names[i].clone(),
                why,
                place: None,
                beside: Vec::new(),
            });
        }
    }

    cross_staff(&mut per_bar, names);

    // ties and slurs: the filled curves
    let mut slurs_in = BTreeMap::new();
    for n in names {
        if let Some(&k) = carry.slurs.get(n) {
            slurs_in.insert(n.clone(), k);
        }
    }
    let mut slurs_out: BTreeMap<String, u32> = BTreeMap::new();
    let mut slur_stems: BTreeMap<String, Option<bool>> = BTreeMap::new();
    let bot_last = mine.last().unwrap().bottom();
    let mut curve_doubts: Vec<(usize, usize, usize, &'static str)> = Vec::new();
    let mut curve_no = 0u32;
    let mut ties_found: Vec<(String, i32, i32)> = Vec::new();
    #[allow(clippy::type_complexity)]
    let mut ties_failed: Vec<((usize, usize), (usize, usize), usize)> = Vec::new();
    // the flat curves from the system before that end at a note: (staff, note, right end, top
    // and bottom)
    #[allow(clippy::type_complexity)]
    let mut ties_in: Vec<(usize, (usize, usize), (f64, f64, f64))> = Vec::new();
    for c in &pg.curves {
        if !(left - sp < c.x0
            && c.x0 < right + sp
            && top0 - 6.0 * sp < c.y0
            && c.y0 < bot_last + 6.0 * sp)
        {
            continue;
        }
        let cy = (c.y0 + c.y1) / 2.0;
        if pg.in_frame((c.x0 + c.x1) / 2.0, cy) {
            continue; // a guitar frame's dot
        }
        // the staff whose noteheads stand nearest the curve's two ends
        let reach = |i: usize| -> f64 {
            let hs: Vec<&Glyph> = per_bar
                .iter()
                .flat_map(|bar| bar[i].iter())
                .filter(|e| e.is_note())
                .flat_map(|e| e.heads.iter())
                .collect();
            if hs.is_empty() {
                return 1e18;
            }
            // (each end at its own height; an end at the system's edge is by no note: the
            // curve runs on over it)
            [
                (c.x0, c.ya, c.x0 < first_event - sp),
                (c.x1, c.yb, c.x1 > right - sp),
            ]
            .iter()
            .filter(|e| !e.2)
            .map(|&(x, y, _)| {
                hs.iter()
                    .map(|h| (h.x0 - x).abs() + (h.y - y).abs())
                    .fold(f64::MAX, f64::min)
            })
            .sum()
        };
        let si = (0..mine.len())
            .min_by(|&a, &b| reach(a).total_cmp(&reach(b)))
            .unwrap();
        // the staff's notes as (bar, index), in order
        let notes: Vec<(usize, usize)> = (0..groups.len())
            .flat_map(|b| (0..per_bar[b][si].len()).map(move |k| (b, k)))
            .filter(|&(b, k)| per_bar[b][si][k].is_note())
            .collect();
        if notes.is_empty() {
            continue;
        }
        let ev = |t: (usize, usize)| -> &Ev { &per_bar[t.0][si][t.1] };
        let near_y = |e: &Ev| e.heads.iter().any(|h| (h.y - cy).abs() < 2.2 * sp);
        // of two voices' notes at one end (stemmed up and down at one beat), the one with a head
        // nearer the curve's height
        // (a tie that arches upwards stands over its head, one that hangs under it: a head on
        // the curve's other side is not the one it ties)
        let aside = |h: &Glyph| {
            (h.y - cy).abs()
                + if across_the_curve(c, h, sp) {
                    3.0 * sp
                } else {
                    0.0
                }
        };
        let dy = |t: (usize, usize)| ev(t).heads.iter().map(aside).fold(f64::MAX, f64::min);
        let a_all: Vec<(usize, usize)> = notes
            .iter()
            .copied()
            .filter(|&t| {
                let d = c.x0 - ev(t).right();
                (-1.2 * sp < d && d < 1.5 * sp && near_y(ev(t)))
                    || starts_by_a_head(c.x0, cy, &ev(t).heads, sp)
            })
            .collect();
        let a_x = a_all.iter().map(|&t| ev(t).x).fold(f64::MIN, f64::max);
        // (of two at one height, two voices' unison set side by side: the one it starts by)
        // (and of those, one with a head by the curve that no tie has left yet: the ties of
        // two voices' notes a third apart stand over their heads, the lower by the upper head)
        let free = |t: (usize, usize)| {
            let e = ev(t);
            (e.heads.iter().zip(&e.place_of))
                .any(|(h, p)| !e.tied.contains(p) && (h.y - cy).abs() < 1.6 * sp)
        };
        // (or a chord's tie that reaches past another voice's notes set after it)
        let tied_from =
            crate::ties::start_of_a_tie(&a_all, &notes, ev, (c.x0, c.x1, cy, c.y1 - c.y0), sp);
        let a = a_all
            .iter()
            .copied()
            .filter(|&t| match tied_from {
                Some(x) => (ev(t).x - x).abs() < 1.0 * sp,
                None => ev(t).x > a_x - 1.0 * sp,
            })
            .min_by(|&p, &q| {
                free(q).cmp(&free(p)).then(dy(p).total_cmp(&dy(q))).then(
                    (c.x0 - ev(p).right())
                        .abs()
                        .total_cmp(&(c.x0 - ev(q).right()).abs()),
                )
            });
        let b_all: Vec<(usize, usize)> = notes
            .iter()
            .copied()
            .filter(|&t| {
                let d = ev(t).left() - c.x1;
                (-1.5 * sp < d && d < 0.8 * sp && near_y(ev(t)))
                    || ends_by_a_head(c.x1, cy, &ev(t).heads, sp)
            })
            .collect();
        let b_x = b_all.iter().map(|&t| ev(t).x).fold(f64::MAX, f64::min);
        let bnext = b_all
            .iter()
            .copied()
            // (within a head's width: the other voice's note of a second is set beside)
            .filter(|&t| ev(t).x < b_x + 1.3 * sp)
            .min_by(|&p, &q| dy(p).total_cmp(&dy(q)));
        // a slur: from the note at its left end to the note at its right. Its end stands over
        // (or under) the middle of its note's heads or, on the side its stem is, between
        // that and the stem: the note is the one the end is by across the staff
        let over = c.over();
        let beside = |p: (usize, usize), x: f64| slur_end_beside(ev(p), x, over);
        // of two voices' notes at one end, the one the end is nearer in height: a slur over its
        // notes meets a note at its top (its highest head, or its stem's end), one under them at
        // its foot
        let outside = |p: (usize, usize), y: f64| slur_end_outside(ev(p), y, over);
        // (one from the system before: the voice it left, by its note's stem, where that is known)
        let name = names[si].clone();
        let incoming = c.x0 < first_event - sp;
        let from_stem = carry.slur_stems.get(&name).copied().flatten();
        let unlike_from =
            |p: (usize, usize)| incoming && from_stem.is_some() && ev(p).up != from_stem;
        let best_r = (notes.iter().map(|&p| beside(p, c.x1))).fold(f64::MAX, f64::min);
        let rights = notes
            .iter()
            .copied()
            .filter(|&p| beside(p, c.x1) < best_r + 0.5 * sp)
            .min_by(|&p, &q| {
                unlike_from(p)
                    .cmp(&unlike_from(q))
                    .then(outside(p, c.yb).total_cmp(&outside(q, c.yb)))
                    .then(beside(p, c.x1).total_cmp(&beside(q, c.x1)))
            })
            .unwrap();
        let best = (notes.iter().map(|&p| beside(p, c.x0))).fold(f64::MAX, f64::min);
        let lefts = notes
            .iter()
            .copied()
            .filter(|&p| beside(p, c.x0) < best + 0.5 * sp)
            .min_by(|&p, &q| {
                outside(p, c.ya)
                    .total_cmp(&outside(q, c.ya))
                    .then(beside(p, c.x0).total_cmp(&beside(q, c.x0)))
            })
            .unwrap();
        // a tie that lands on no note (laissez vibrer): the note is left to ring (`-lv`)
        if let Some(a) = a {
            let later = notes.iter().any(|&u| ev(u).x > ev(a).x + 0.5 * sp);
            let lands = |h: &Glyph| {
                (notes.iter().filter(|&&u| u != a))
                    .flat_map(|&u| ev(u).heads.iter())
                    .any(|o| (o.y - h.y).abs() < 0.2 * sp && ends_at(c.x1, o, sp))
            };
            let within = c.x1 < right - 2.0 * sp && later;
            if within && rings_on((c.x0, c.x1, c.y0, c.y1), ev(a), &lands, sp) {
                let marks = &mut per_bar[a.0][si][a.1].marks;
                if !marks.contains(&"-lv") {
                    marks.push("-lv");
                }
                continue;
            }
        }
        // a tie: to the next note on that staff, at the same place
        if let Some(a) = a {
            // one running off the system's end is a tie only if its two ends stand at one
            // height (a slur's first half rises or falls to the system's end; a long tie
            // arches as high as a slur) and it passes over no other note of its voice (one
            // stemmed the other way is the other voice's, and so is any with a stem where
            // the tied note has none: a whole note's voice has no other note in its bar)
            let other_voice = |u: (usize, usize)| {
                matches!((ev(a).up, ev(u).up), (Some(p), Some(q)) if p != q)
                    || (ev(a).up.is_none() && ev(u).up.is_some())
            };
            let runs_off = c.x1 > right - 2.0 * sp
                && c.level(sp)
                && !notes.iter().any(|&u| {
                    let x = ev(u).x;
                    x > ev(a).x + 0.5 * sp && x < c.x1 - sp && !other_voice(u)
                });
            if bnext.is_some() || runs_off {
                // the head nearest its height not tied already (a chord's ties lie close); one
                // running on into the next system takes the nearest (the voices there unknown)
                let tied_already =
                    |k: usize| bnext.is_some() && ev(a).tied.contains(&ev(a).place_of[k]);
                // (a flat curve to a chord that has not the nearest head's note, but has the
                // note of a head little further from it: that head's tie, drawn past its
                // neighbour's)
                let flat = c.y1 - c.y0 < 1.5 * sp;
                let goes_on = |h: &Glyph| {
                    flat && (h.y - cy).abs() < 1.4 * sp
                        && bnext.is_some_and(|bn| {
                            bn != a && ev(bn).heads.iter().any(|o| (o.y - h.y).abs() < 0.2 * sp)
                        })
                };
                let (hk, ha) = ev(a)
                    .heads
                    .iter()
                    .enumerate()
                    .min_by(|p, q| {
                        tied_already(p.0)
                            .cmp(&tied_already(q.0))
                            .then(goes_on(q.1).cmp(&goes_on(p.1)))
                            .then(aside(p.1).total_cmp(&aside(q.1)))
                    })
                    .unwrap();
                let hy = ha.y;
                let next = notes
                    .iter()
                    .copied()
                    .filter(|&u| {
                        (u.0, ev(u).x) > (a.0, ev(a).x)
                            && u != a
                            && ev(u).heads.iter().any(|h| (h.y - hy).abs() < 0.2 * sp)
                    })
                    .min_by(|&p, &q| {
                        (p.0, ev(p).x)
                            .partial_cmp(&(q.0, ev(q).x))
                            .unwrap()
                            .then((Some(p) != bnext).cmp(&(Some(q) != bnext)))
                    });
                let is_tie = match bnext {
                    None => true,
                    // (a tie's two ends stand at one height: a curve that slants is a slur's)
                    Some(bn) => {
                        bn != a
                            && ev(bn).heads.iter().any(|h| (h.y - hy).abs() < 0.2 * sp)
                            && next == Some(bn)
                            && c.level(sp)
                    }
                };
                if is_tie {
                    if let Some(bn) = bnext.filter(|bn| bn.0 > a.0) {
                        curve_doubts.push((bn.0, si, bn.1, crate::doubt::TIE_ENDS));
                    }
                    let place = ev(a).place_of[hk];
                    // (its ends lie by the heads, as a tie's do: a slur's stand off them)
                    if curve_ends_by((c.x0, c.y0, c.y1), ha, sp) {
                        per_bar[a.0][si][a.1].tie_close.insert(place);
                    }
                    per_bar[a.0][si][a.1].tied.insert(place);
                    // (should the tie land on no note, the curve is a slur's to the note it
                    // ends by)
                    if let Some(bn) = bnext.filter(|_| c.x1 - c.x0 >= 1.2 * sp) {
                        curve_no += 1;
                        (per_bar[a.0][si][a.1].tie_curves).insert(place, curve_no);
                        per_bar[bn.0][si][bn.1].curve_ends.push(curve_no);
                    }
                    continue;
                }
            }
        }
        // (a flat curve that ends at a head and is no tie as read: was it one?)
        if let Some(bn) = bnext.filter(|_| c.y1 - c.y0 < 1.5 * sp) {
            let carried = |p: i32| {
                (carry.ties.iter()).any(|((n, _), t)| *n == names[si] && t.contains_key(&p))
            };
            // (a tie into the system whose note the system before did not leave tied: its place
            // as the bar before left it)
            // (a tie's end lies by its head, at its height and before it: a slur's over it)
            let by_head = |k: &usize| {
                let h = &ev(bn).heads[*k];
                (h.y - cy).abs() < 1.3 * sp && (c.x1 < h.x0 + 0.3 * sp || c.y1 - c.y0 < 0.8 * sp)
            };
            // (the curves into one chord are held against its heads together, after the loop;
            // before a system's first chord a tie's stub may be short)
            if c.x0 < first_event - sp || (a.is_none() && c.x0 < first_event - 0.5 * sp) {
                ties_in.push((si, bn, (c.x1, c.y0, c.y1)));
            }
            let why = crate::doubt::of_curve(
                (c.x0 < first_event - sp).then_some(&carried),
                a.map(ev),
                ev(bn),
                cy,
                sp,
            );
            curve_doubts.extend(why.map(|w| (bn.0, si, bn.1, w)));
            // (from a chord with other notes tied: one of its ties was not read)
            if let (Some(a), Some(crate::doubt::TIE_FAILED)) = (a, why) {
                ties_failed.push((a, bn, si));
            }
            // (a tie's end by its head: its note's pitch is the note's before it)
            let k = crate::doubt::ends_by(ev(bn), cy, sp).filter(by_head);
            if k.is_some() && a.is_none_or(|a| a.0 < bn.0) {
                curve_doubts.push((bn.0, si, bn.1, crate::doubt::TIE_ENDS));
            }
        }
        // a small note's curve to a note of full size is the slur of a grace note to the note
        // it leads to, never a tie: the note at the curve's right end or, where the curve is too
        // short to reach one, the next (small notes all through are a part printed small)
        if ev(lefts).grace.is_some() && !incoming && c.x1 < right - sp {
            let at = notes.iter().position(|&p| p == lefts).unwrap();
            let next = (notes.get(at + 1).copied())
                .filter(|&p| p.0 == lefts.0 && ev(p).left() - c.x1 < 2.0 * sp);
            let to = Some(rights).filter(|&r| r != lefts).or(next);
            if let Some(to) = to.filter(|&t| ev(t).grace.is_none()) {
                per_bar[lefts.0][si][lefts.1].slur_open += 1;
                per_bar[to.0][si][to.1].slur_close += 1;
                continue;
            }
        }
        if c.x1 - c.x0 < 1.2 * sp {
            continue; // a mark too small to be a slur
        }
        if incoming {
            // (a level curve to a note the system before left tied is that tie's second half)
            let e = ev(rights);
            let tied_in = c.level(sp)
                && (e.heads.iter().zip(&e.place_of)).any(|(h, p)| {
                    (h.y - cy).abs() < 1.6 * sp
                        && (carry.ties.iter())
                            .any(|((n, _), t)| *n == names[si] && t.contains_key(p))
                });
            if tied_in {
                continue;
            }
            // it comes from the system before (else it is a tie's second half)
            if let Some(k) = slurs_in.get_mut(&name).filter(|k| **k > 0) {
                *k -= 1;
                per_bar[rights.0][si][rights.1].slur_close += 1;
            }
            continue;
        }
        if c.x1 > right - sp {
            slur_stems.insert(name.clone(), ev(lefts).up);
            per_bar[lefts.0][si][lefts.1].slur_open += 1;
            *slurs_out.entry(name).or_default() += 1; // it goes on into the next system
            continue;
        }
        // an end that stands by a note of the part's other staff, and by no note of its own
        // or much nearer the other's in height, is that note's: a slur from one staff of a
        // piano to the other
        let part_of = |n: &str| n.split('.').next().unwrap_or(n).to_string();
        let all = &per_bar;
        let across = |(x, y): (f64, f64), own: (usize, usize)| -> (usize, (usize, usize)) {
            let own_off = match beside(own, x) < 0.75 * sp {
                true => outside(own, y),
                false => f64::MAX,
            };
            let by = |&(j, (b, k)): &(usize, (usize, usize))| {
                let e = &all[b][j][k];
                (slur_end_beside(e, x, over), slur_end_outside(e, y, over))
            };
            (0..mine.len())
                .filter(|&j| j != si && part_of(&names[j]) == part_of(&names[si]))
                .flat_map(|j| {
                    (0..groups.len())
                        .flat_map(move |b| (0..all[b][j].len()).map(move |k| (j, (b, k))))
                })
                .filter(|&(j, (b, k))| all[b][j][k].is_note())
                .filter(|t| by(t).0 < 0.25 * sp && by(t).1 < 2.5 * sp)
                .filter(|t| by(t).1 + 1.0 * sp < own_off)
                .min_by(|p, q| by(p).1.total_cmp(&by(q).1))
                .unwrap_or((si, own))
        };
        let (sl, lefts) = across((c.x0, c.ya), lefts);
        let (sr, rights) = across((c.x1, c.yb), rights);
        if (sl, lefts) == (sr, rights) {
            continue;
        }
        per_bar[lefts.0][sl][lefts.1].slur_open += 1;
        per_bar[rights.0][sr][rights.1].slur_close += 1;
    }
    // a tie into the system whose note the system before did not leave tied: its place as the
    // bar before left it. The curves into one chord take its heads in order of height (the
    // ties of a close chord stand off their heads, each nearer its neighbour's than its own)
    for (n, &(si, bn, _)) in ties_in.iter().enumerate() {
        if ties_in[..n].iter().any(|t| (t.0, t.1) == (si, bn)) {
            continue;
        }
        let into: Vec<(f64, f64, f64)> = (ties_in.iter())
            .filter(|t| (t.0, t.1) == (si, bn))
            .map(|t| t.2)
            .collect();
        let e = &per_bar[bn.0][si][bn.1];
        let cys: Vec<f64> = into.iter().map(|c| (c.1 + c.2) / 2.0).collect();
        let ys: Vec<f64> = e.heads.iter().map(|h| h.y).collect();
        let before = carry.altered.get(&(first_number, names[si].clone()));
        let ended = carry.ended.get(&(first_number, names[si].clone()));
        for (c, k) in into
            .iter()
            .zip(crate::ties::heads_in_order(&cys, &ys, 1.5 * sp))
        {
            let Some(k) = k.filter(|k| !e.accs.contains_key(&e.place_of[*k])) else {
                continue;
            };
            // (a tie's end lies by its head, at its height and before it: a slur's over it)
            let (h, cy) = (&e.heads[k], (c.1 + c.2) / 2.0);
            let by_head =
                (h.y - cy).abs() < 1.3 * sp && (c.0 < h.x0 + 0.3 * sp || c.2 - c.1 < 0.8 * sp);
            let p = e.place_of[k];
            let carried =
                (carry.ties.iter()).any(|((n, _), t)| *n == names[si] && t.contains_key(&p));
            // (a tie joins two notes of one pitch: where no voice of the bar before ended on
            // this one, the curve is a slur's)
            let from = ended.is_none_or(|s| s.contains(&p));
            if let Some(a) = before
                .and_then(|b| b.get(&p))
                .filter(|_| by_head && !carried && from)
            {
                ties_found.push((names[si].clone(), p, *a));
            }
        }
    }
    for (b, i, k, why) in curve_doubts {
        per_bar[b][i][k].doubts.push(why);
    }
    for (a, bn, i) in ties_failed {
        if !per_bar[a.0][i][a.1].tied.is_empty() {
            per_bar[bn.0][i][bn.1]
                .doubts
                .push(crate::doubt::TIE_PARTIAL);
        }
    }

    // dynamics: on the nearest chord of the staff above them
    let left_out: Vec<String> = Vec::new();
    let dyn_glyphs: Vec<Glyph> = {
        let mut v: Vec<Glyph> = staff_glyphs
            .iter()
            .flatten()
            .filter(|g| smufl::dynamic_text(g.code).is_some())
            .copied()
            .collect();
        v.sort_by(|a, b| a.x0.total_cmp(&b.x0).then(a.y.total_cmp(&b.y)));
        v.dedup();
        v
    };
    for i in 0..mine.len() {
        let mine_dyn: Vec<&Glyph> = dyn_glyphs
            .iter()
            .filter(|g| {
                (0..mine.len())
                    .filter(|&j| mine[j].top() < g.y)
                    .max()
                    .unwrap_or(0)
                    == i
            })
            .collect();
        for w in dynamic_words(mine_dyn, sp) {
            let text: String = w
                .iter()
                .filter_map(|g| smufl::dynamic_text(g.code))
                .collect();
            let x = (w[0].x0 + w.last().unwrap().x1) / 2.0;
            // (whatever its letters: the format writes any run of p m f s z r n)
            if let Some((b, k)) = (0..groups.len())
                .flat_map(|b| (0..per_bar[b][i].len()).map(move |k| (b, k)))
                .min_by(|&(b, k), &(c, l)| {
                    (per_bar[b][i][k].x + 0.6 * sp - x)
                        .abs()
                        .total_cmp(&(per_bar[c][i][l].x + 0.6 * sp - x).abs())
                })
            {
                per_bar[b][i][k].dynamic = Some(text);
            }
        }
        // fermatas and articulations: on the staff's nearest note
        for g in &staff_glyphs[i] {
            let mark = if let Some(f) = smufl::fermata(g.code) {
                f
            } else if let Some(a) = smufl::articulation(g.code).or(smufl::ornament(g.code)) {
                a
            } else {
                continue;
            };
            let cx = (g.x0 + g.x1) / 2.0;
            let all: Vec<(usize, usize)> = (0..groups.len())
                .flat_map(|b| (0..per_bar[b][i].len()).map(move |k| (b, k)))
                .collect();
            let notes: Vec<(usize, usize)> = all
                .iter()
                .copied()
                .filter(|&(b, k)| per_bar[b][i][k].is_note() && per_bar[b][i][k].grace.is_none())
                .collect();
            // (a staff of rests alone keeps a fermata, on a rest; an articulation or an ornament
            // is a note's, and one read over rests alone is a misreading: the compiler now
            // writes what a whole bar's rest carries, so it is left out here)
            if notes.is_empty() && smufl::fermata(g.code).is_none() {
                continue;
            }
            let pool = if notes.is_empty() { &all } else { &notes };
            // (an arpeggio's line stands before its chord, past the chord's accidentals: the
            // first notes right of it, never the note before)
            let arpeggio = smufl::is_arpeggio(g.code);
            let after: Vec<(usize, usize)> = pool
                .iter()
                .copied()
                .filter(|&(b, k)| {
                    let x = per_bar[b][i][k].x;
                    arpeggio && x > cx - 0.3 * sp && x < cx + 5.0 * sp
                })
                .collect();
            if arpeggio && after.is_empty() {
                continue;
            }
            let pool = if arpeggio { &after } else { pool };
            if let Some(&(b, k)) = pool.iter().min_by(|&&(b, k), &&(c, l)| {
                (per_bar[b][i][k].x + 0.6 * sp - cx)
                    .abs()
                    .total_cmp(&(per_bar[c][i][l].x + 0.6 * sp - cx).abs())
            }) {
                // one mark of a kind (an arpeggio is drawn as a chain of wiggles)
                if !per_bar[b][i][k].marks.contains(&mark) {
                    per_bar[b][i][k].marks.push(mark);
                }
            }
        }
    }

    // the marks that are not notes: clefs changed, hairpins, words, chord symbols, the pedal, ...
    let bar_edges: Vec<(f64, f64)> = (0..groups.len())
        .map(|b| (if b > 0 { edges[b] } else { left }, edges[b + 1]))
        .collect();
    let msys = marks::Sys {
        pg,
        staves: mine,
        names,
        bars: &bar_edges,
        sp,
        right,
        first_event,
        ceiling,
        floor,
        sung,
    };
    for &(i, x, c) in &clef_marks {
        marks::put(&mut per_bar, &msys, i, x, format!("\\clef:{c}"));
    }
    crate::cues::mark_sung(pg, mine, sung, &mut per_bar, left, right);
    let placed = marks::place(&msys, &mut per_bar, &mut carry.open);
    let notices = left_out;

    // the voices, and the bars as text
    let mut bars = Vec::new();
    // (each staff's bar as it stands now: what a bar that stands again is known by)
    let snaps: Vec<Vec<crate::repeats::Snap>> = (0..groups.len())
        .map(|b| {
            let of = |(i, evs): (usize, &Vec<Ev>)| {
                let top = mine.get(i).map_or(0.0, |st| st.top());
                crate::repeats::snap(evs, sp, top, len_of(i, b))
            };
            per_bar[b].iter().enumerate().map(of).collect()
        })
        .collect();
    // every bar's voices first: a tie is kept only where its voice's next note has its place
    let mut all_voices: Vec<BarVoices> = (0..groups.len())
        .map(|b| {
            let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
            per_bar[b]
                .iter()
                .enumerate()
                .map(|(i, ev)| {
                    let len = len_of(i, b);
                    voices_of(ev.clone(), sp, len, Some(edges[b + 1]), may_be_short)
                        .map_err(|e| e.0)
                })
                .collect()
        })
        .collect();
    let judged_first = crate::judge::stamps(&all_voices);
    // a first or last bar that a staff's notes fill is not short: a staff read as shorter there
    // (its rests hidden) is read as any bar's
    for b in 0..groups.len() {
        if (first_piece && b == 0) || (last_piece && b == groups.len() - 1) {
            let (len, right) = (bar_len(bar_times[b]), edges[b + 1]);
            not_short_where_filled(&mut all_voices[b], &per_bar[b], sp, len, right);
        }
    }
    // a staff whose notes beamed with the other staff's are read there
    for b in 0..groups.len() {
        let len = bar_len(bar_times[b]);
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        for i in 0..mine.len() {
            if all_voices[b][i].is_err() {
                let read = |evs| voices_of(evs, sp, len, Some(edges[b + 1]), may_be_short);
                if let Some((evs, voices)) = without_the_notes_gone(&per_bar[b][i], read, len) {
                    per_bar[b][i] = evs;
                    all_voices[b][i] = Ok(voices);
                }
            }
        }
    }
    // a rest out between two staves of one part may be either's: where a staff's bar does not
    // add up, its rests in the gap go to the staff beside, if both then do
    let part = |n: &str| n.split('.').next().unwrap_or(n).to_string();
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        for i in 0..mine.len() {
            if all_voices[b][i].is_ok() {
                continue;
            }
            let len = len_of(i, b);
            for j in [i.wrapping_sub(1), i + 1] {
                if j >= mine.len() || part(&names[i]) != part(&names[j]) {
                    continue;
                }
                if len_of(j, b) != len {
                    continue; // (each staff in its own time: a rest of one is not the other's)
                }
                let toward_j = |y: f64| {
                    if j < i {
                        y < mine[i].top() - 2.0 * sp && y > mine[j].bottom()
                    } else {
                        y > mine[i].bottom() + 2.0 * sp && y < mine[j].top()
                    }
                };
                let (gone, kept): (Vec<Ev>, Vec<Ev>) =
                    per_bar[b][i].iter().cloned().partition(|e| {
                        matches!(e.rest, crate::staff::Rest::Printed(_)) && toward_j(e.y())
                    });
                if gone.is_empty() || kept.is_empty() {
                    continue;
                }
                let mut there = per_bar[b][j].clone();
                there.extend(gone);
                there.sort_by(|a, b| a.x.total_cmp(&b.x));
                let here_v = voices_of(kept.clone(), sp, len, Some(edges[b + 1]), may_be_short);
                let there_v = voices_of(there.clone(), sp, len, Some(edges[b + 1]), may_be_short);
                if let (Ok(h), Ok(t)) = (here_v, there_v) {
                    per_bar[b][i] = kept;
                    per_bar[b][j] = there;
                    all_voices[b][i] = Ok(h);
                    all_voices[b][j] = Ok(t);
                    break;
                }
            }
        }
    }
    // tuplets with no number where the reader looks for one: a bare number over notes no one
    // beam joins, a beam of three, a run set as a tuplet marked before on the staff was
    // ("simile"), or one the other staves' columns show
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        if all_voices[b].iter().all(|v| v.is_ok()) {
            continue;
        }
        let len = bar_len(bar_times[b]);
        let seen: Vec<Vec<Ev>> = (0..mine.len())
            .map(|i| {
                let before = carry.tupleted.get(&names[i]).into_iter().flatten();
                let here = (0..=b).flat_map(|c| per_bar[c][i].iter());
                before
                    .chain(here)
                    .filter(|e| !e.tuplets.is_empty())
                    .cloned()
                    .collect()
            })
            .collect();
        let bar = crate::tuplets::Bar {
            names,
            own_time: &own[b],
            seen: &seen,
            sp,
            len,
            right: Some(edges[b + 1]),
            short: may_be_short,
        };
        crate::tuplets::unnumbered_in_bar(&mut per_bar[b], &mut all_voices[b], &bar);
    }
    // (the blank time a note beamed with the part's other staff left on its own, as long as
    // the note is in the tuplet since found for it)
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
        let (bar, read) = (&mut per_bar[b], &mut all_voices[b]);
        let right = Some(edges[b + 1]);
        crate::between::blanks_as_their_notes(bar, read, names, sp, &lens, right, may_be_short);
    }
    // a 2 over notes in simple time, after triplets, that says they are plain again
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        for i in 0..mine.len() {
            let len = len_of(i, b);
            let simple = times.at[i][b].0 % 3 != 0 || times.at[i][b].1 < 8;
            if simple && all_voices[b][i].is_err() {
                if let Some(plain) = without_duplets(&per_bar[b][i]) {
                    if let Ok(v) =
                        voices_of(plain.clone(), sp, len, Some(edges[b + 1]), may_be_short)
                    {
                        per_bar[b][i] = plain;
                        all_voices[b][i] = Ok(v);
                    }
                }
            }
        }
    }
    // a dot two voices' notes at one place share may be one's alone
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        for i in 0..mine.len() {
            let len = len_of(i, b);
            if all_voices[b][i].is_err() {
                if let Some((evs, voices)) = crate::staff::dots_of_one_voice(
                    &per_bar[b][i],
                    sp,
                    len,
                    Some(edges[b + 1]),
                    may_be_short,
                ) {
                    per_bar[b][i] = evs;
                    all_voices[b][i] = Ok(voices);
                }
            }
        }
    }
    // one figure passing between a part's two staves, one of which at least does not read alone
    for b in 0..groups.len() {
        let len = bar_len(bar_times[b]);
        for i in 0..mine.len().saturating_sub(1) {
            let j = i + 1;
            if part(&names[i]) != part(&names[j])
                || (all_voices[b][i].is_ok() && all_voices[b][j].is_ok())
            {
                continue;
            }
            let both = crate::staff::passed_between_staves(&per_bar[b][i], &per_bar[b][j], sp, len);
            if let Some([upper, lower]) = both {
                all_voices[b][i] = Ok(upper);
                all_voices[b][j] = Ok(lower);
            }
        }
    }
    // a voice passing between a part's two staves beside their own voices
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        // (a first or last bar only where a staff's notes fill it: it is then not short)
        let full = all_voices[b].iter().any(|v| {
            v.as_ref()
                .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()) && !padded(vs))
        });
        if !may_be_short || full {
            let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
            let (len, right) = (&lens, Some(edges[b + 1]));
            crate::passing::between_staves(&per_bar[b], &mut all_voices[b], names, sp, len, right);
        }
        // (and one in tuplets shared between the two staves: in a bar that may be short, only
        // where nothing is made up to fill it)
        let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
        let how = (Some(edges[b + 1]), may_be_short && !full);
        let (bar, read) = (&mut per_bar[b], &mut all_voices[b]);
        crate::between::tuplets_between(bar, read, names, sp, &lens, how);
    }
    // a staff's one voice whose rests the program hid, timed by the other staves' columns,
    // where nothing printed in its bar was passed over
    for b in 0..groups.len() {
        let full = all_voices[b].iter().any(|v| {
            v.as_ref()
                .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()) && !padded(vs))
        });
        // (the bar's length is sure where a staff's notes fill it)
        if !full {
            continue;
        }
        for i in 0..mine.len() {
            if all_voices[b][i].is_ok() || own[b][i].is_some() {
                continue;
            }
            let others: Vec<crate::columns::Mark> = (0..mine.len())
                .filter(|&j| j != i)
                .filter_map(|j| all_voices[b][j].as_ref().ok())
                .flat_map(|vs| crate::columns::columns(&crate::columns::marks(vs)))
                .collect();
            let len = bar_len(bar_times[b]);
            let Some(vs) = crate::passing::hidden_rests(&per_bar[b][i], &others, sp, len) else {
                continue;
            };
            let band = staff_band(pg, mine, i, sp, ceiling, floor);
            let sides = (if b > 0 { edges[b] } else { opening_end }, edges[b + 1]);
            let theirs: Vec<&Ev> = per_bar[b].iter().flatten().collect();
            if left_in_empty_bar(pg, &mine[i], band, sides, sp, &theirs).is_none()
                && nothing_where_blank(pg, &mine[i], &vs[0], sides, sp, &theirs)
            {
                all_voices[b][i] = Ok(vs);
            }
        }
    }
    // a voice of rests alone, as printed, beside one that fills the bar
    for (b, voices) in all_voices.iter_mut().enumerate() {
        for (i, v) in voices.iter_mut().enumerate().filter(|(_, v)| v.is_err()) {
            // (a pickup or a last bar may be short: its first voice then says how long)
            let short = (first_piece && b == 0) || (last_piece && b + 1 == groups.len());
            if let Some(read) = crate::staff::rests_apart(&per_bar[b][i], sp, len_of(i, b), short) {
                *v = Ok(read);
            }
        }
    }
    // a bar shorter than its time with no new time signature printed (a 2/4 bar in 4/4): where
    // a staff's bar does not add up, the bar is short if every staff then fills one shorter
    // length, two of them at least, one with notes (a staff of printed rests alone holds them)
    let mut short_bars: BTreeSet<usize> = BTreeSet::new();
    for b in 0..groups.len() {
        if all_voices[b].iter().all(|v| v.is_ok()) {
            continue;
        }
        // a staff whose notes fill the whole bar says the bar is not short
        // (one filled out with time that is not printed says nothing)
        let full = all_voices[b].iter().any(|v| {
            v.as_ref()
                .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()) && !padded(vs))
        });
        if full {
            continue;
        }
        let tried: Vec<Res<Vec<Vec<Ev>>>> = per_bar[b]
            .iter()
            .enumerate()
            .map(|(i, ev)| voices_of(ev.clone(), sp, len_of(i, b), Some(edges[b + 1]), true))
            .collect();
        let Ok(tried) = tried.into_iter().collect::<Res<Vec<_>>>() else {
            continue;
        };
        // (where a staff was read as full only by time that is not printed, the short reading
        // must need none)
        let noted_ok = |v: &Result<Vec<Vec<Ev>>, String>| {
            v.as_ref()
                .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()))
        };
        if all_voices[b].iter().any(noted_ok) && tried.iter().any(|vs| padded(vs)) {
            continue;
        }
        // each staff's length: its longest voice's, a bar's rest none (as a share of its own
        // time's bar: staves in different times agree in proportion)
        let lengths: Vec<Option<Q>> = tried
            .iter()
            .enumerate()
            .map(|(i, vs)| {
                vs.iter()
                    .filter(|v| v.iter().any(|e| e.is_note()))
                    .map(|v| v.iter().map(|e| e.takes()).sum::<Q>())
                    .max()
                    .or_else(|| rests_held(vs))
                    .map(|h| h / len_of(i, b))
            })
            .collect();
        // a staff's voices sound together from the bar's start: two read one after the other
        // (a run, then a held chord) are one voice misread, not a short bar
        let together = tried.iter().all(|vs| {
            let starts: Vec<f64> = vs
                .iter()
                .filter(|v| v.iter().any(|e| e.is_note()))
                .filter_map(|v| v.first().map(|e| e.x))
                .collect();
            let lo = starts.iter().copied().fold(f64::MAX, f64::min);
            starts.iter().all(|&x| x - lo < 2.0 * sp)
        });
        let held: Vec<Q> = lengths.iter().flatten().copied().collect();
        let noted = tried
            .iter()
            .filter(|vs| vs.iter().flatten().any(|e| e.is_note()))
            .count();
        if together
            && noted >= 1
            && held.len() >= 2
            && held
                .iter()
                .all(|&h| h == held[0] && h < Q::ONE && !h.is_zero())
        {
            short_bars.insert(b);
            for (i, v) in tried.into_iter().enumerate() {
                all_voices[b][i] = Ok(v);
            }
        } else if let Some(read) = (own[b].iter().all(|t| t.is_none()))
            // (staves each in its own time have no one length to fall short of)
            .then(|| bar_len(bar_times[b]))
            .and_then(|len| short_as_its_lines_say(&per_bar[b], sp, len, edges[b + 1]))
        {
            short_bars.insert(b);
            all_voices[b] = read.into_iter().map(Ok).collect();
        }
    }
    // a piece of a bar that runs on over a system's end holds what its staves agree it holds
    for b in crate::longbars::pieces(continues, carry.runs.open, groups.len()) {
        let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
        let (read, evs) = (&mut all_voices[b], &per_bar[b]);
        crate::longbars::as_its_staves_agree(read, evs, sp, &lens, edges[b + 1]);
        short_bars.insert(b);
    }
    // a staff that alone goes without a barline the system's other staves have (four staves or
    // more: `full_height_lines`) is barred by itself, a voice in long notes set to another
    // measure: the bars on either side of that barline are not its bars, and are left unread
    if mine.len() >= 4 {
        let through = |i: usize, x: f64| {
            pg.vlines.iter().any(|v| {
                (v.x - x).abs() < 0.15 * sp
                    && v.y0 <= mine[i].top() + 0.3 * sp
                    && v.y1 >= mine[i].bottom() - 0.3 * sp
            })
        };
        for k in 1..edges.len() {
            let with: Vec<usize> = (0..mine.len()).filter(|&i| through(i, edges[k])).collect();
            if with.len() + 1 != mine.len() {
                continue;
            }
            let lone = (0..mine.len()).find(|i| !with.contains(i)).unwrap();
            for b in [k - 1, k] {
                if let Some(bar) = all_voices.get_mut(b) {
                    bar[lone] = Err(LONE_UNBARRED.to_string());
                }
            }
        }
    }
    // a whole bar that holds what its staves agree it holds, not what its time says
    let mut free_bars: BTreeSet<usize> = BTreeSet::new();
    for b in 0..groups.len() {
        if short_bars.contains(&b) || own[b].iter().any(|t| t.is_some()) {
            continue;
        }
        let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
        let (read, evs) = (&mut all_voices[b], &per_bar[b]);
        if crate::longbars::free_as_its_staves_agree(read, evs, sp, &lens, edges[b + 1]) {
            short_bars.insert(b);
            free_bars.insert(b);
        }
    }
    for i in 0..mine.len() {
        let kept = carry.tupleted.entry(names[i].clone()).or_default();
        kept.extend(
            (0..groups.len())
                .flat_map(|b| per_bar[b][i].iter())
                .filter(|e| !e.tuplets.is_empty())
                .cloned(),
        );
        let over = kept.len().saturating_sub(64);
        kept.drain(..over);
    }
    let judged_mid = crate::judge::stamps(&all_voices);
    // (with `FMV_OPTIONS`: each staff's reading before the columns set it aside)
    let options_on = crate::options::on();
    let before_columns = match options_on {
        true => all_voices.clone(),
        false => Vec::new(),
    };
    // a staff's bar whose notes do not stand in the columns its starts say is misread: it is
    // timed again by the other staves' columns, or left unread
    // (and a staff's bar not read that stands again in bars that were is read as they were,
    // where the columns then say nothing against it: `repeats.rs`)
    let mut twinned: BTreeMap<(usize, usize), i64> = BTreeMap::new();
    for (b, voices) in all_voices.iter_mut().enumerate() {
        let now: Vec<crate::times::Time> = times.at.iter().map(|t| t[b]).collect();
        let scales = crate::times::scales(&now);
        let read =
            crate::repeats::held_by_columns(&carry.twins, names, &snaps[b], voices, sp, &scales);
        twinned.extend(read.into_iter().map(|(i, twin)| ((b, i), twin)));
    }
    // (a staff the columns left unread: a voice passing between it and the part's other staff)
    for b in 0..groups.len() {
        let may_be_short = (first_piece && b == 0) || (last_piece && b == groups.len() - 1);
        let misread = |v: &Result<Vec<Vec<Ev>>, String>| {
            v.as_ref()
                .is_err_and(|e| e.starts_with(crate::columns::MISREAD))
        };
        if !may_be_short && all_voices[b].iter().any(misread) {
            let lens: Vec<Q> = (0..mine.len()).map(|i| len_of(i, b)).collect();
            let (len, right) = (&lens, Some(edges[b + 1]));
            crate::passing::between_staves(&per_bar[b], &mut all_voices[b], names, sp, len, right);
            let (bar, read) = (&mut per_bar[b], &mut all_voices[b]);
            crate::between::tuplets_between(bar, read, names, sp, len, (right, false));
        }
    }
    // a bar still unread, solved from where its notes stand among the read staves' columns
    for b in 0..groups.len() {
        let solved = spaced(pg, mine, names, &per_bar[b], &all_voices[b], &own[b], sp, {
            let sides = (if b > 0 { edges[b] } else { opening_end }, edges[b + 1]);
            (bar_len(bar_times[b]), sides, (ceiling, floor))
        });
        for (i, vs) in solved.into_iter().enumerate() {
            if let Some(vs) = vs {
                all_voices[b][i] = Ok(vs);
            }
        }
    }
    crate::ties::settle(&mut all_voices, names);
    for voices in all_voices.iter_mut().flatten().flatten() {
        dots_hidden_under_a_beam(voices, sp);
    }
    let mut ties = carry.ties.clone();
    for (name, place, alter) in ties_found {
        ties.entry((name, 1))
            .or_default()
            .entry(place)
            .or_insert(alter);
    }
    // the pitches the ties held over what follows (`~~`) carry out of the bar before, by staff
    let mut held_over: BTreeMap<String, BTreeMap<i32, i32>> = BTreeMap::new();
    let mut tied_over: BTreeMap<String, BTreeSet<i32>> = BTreeMap::new();
    let mut number = first_number;
    let nb = groups.len();
    for b in 0..nb {
        let may_be_short =
            (first_piece && b == 0) || (last_piece && b == nb - 1) || short_bars.contains(&b);
        let r = edges[b + 1];
        let mut voices_per_staff = Vec::new();
        // (a staff with no key known is not read either)
        let readable: BarVoices = (0..all_voices[b].len())
            .map(|i| crate::key::known(keys.at[i][b], all_voices[b][i].clone()))
            .collect();
        let lost_with = lost_with_the_other_staff(&readable, &per_bar[b], names);
        crate::spacing::trace(number, names, &per_bar[b], &readable, sp, len_of(0, b), r);
        let mut bar_doubts = crate::doubt::of_bar(&per_bar[b], &readable, sp);
        for (i, ds) in bar_doubts.iter_mut().enumerate() {
            // (a tie into the bar from a bar that was not read)
            let before = |u: &Unread| u.bar == number - 1 && u.staff == names[i];
            let tied_in = |e: &&Ev| e.doubts.contains(&crate::doubt::TIE_ENDS);
            let into: Vec<i32> = (per_bar[b][i].iter().filter(tied_in))
                .flat_map(|e| e.places.iter().filter(|p| !e.accs.contains_key(p)).copied())
                .collect();
            if !into.is_empty() && carry.unread.iter().any(before) {
                ds.push(crate::doubt::TIE_FROM_UNREAD);
                // (and the bar not read has an accidental on the tied note's place)
                let signed = |p: &i32| per_bar[b - 1][i].iter().any(|e| e.accs.contains_key(p));
                if b > 0 && into.iter().any(signed) {
                    ds.push(crate::doubt::TIE_FROM_UNREAD_SIGNED);
                }
            }
        }
        let mut judged = Vec::new();
        let mut first_read: Vec<Result<Vec<Vec<Ev>>, String>> = Vec::new();
        for (i, v) in std::mem::take(&mut all_voices[b]).into_iter().enumerate() {
            let len = len_of(i, b);
            if options_on {
                first_read.push(match (&v, &before_columns[b][i]) {
                    (Err(_), Ok(was)) => Ok(was.clone()),
                    _ => v.clone(),
                });
            }
            let v = crate::key::known(keys.at[i][b], v);
            let v = crate::doubt::sure(&per_bar[b][i], &bar_doubts[i], v);
            // (a piece that goes on with the bar before the system's end)
            let v = match continues && b == 0 {
                true => crate::longbars::sure(
                    &per_bar[b][i],
                    carry.altered.get(&(number, names[i].clone())),
                    &(ties.iter().filter(|((n, _), _)| *n == names[i]))
                        .flat_map(|(_, t)| t.keys().copied())
                        .collect(),
                    keys.at[i][b].unwrap_or(fifths),
                    v,
                ),
                false => v,
            };
            if let (true, Ok(vs)) = (crate::judge::traced(), &v) {
                let before = |u: &Unread| u.bar == number - 1 && u.staff == names[i];
                let after = all_voices.get(b + 1).is_some_and(|n| n[i].is_err());
                let bar = crate::judge::Bar {
                    evs: &per_bar[b][i],
                    of_bar: &bar_doubts[i],
                    read: &readable,
                    staff: i,
                    names,
                    sp,
                    len,
                    edges: (edges[b], r),
                    at: (b, nb),
                    may_be_short,
                    unread_about: (carry.unread.iter().any(before), after),
                    first: &judged_first[b][i],
                    mid: &judged_mid[b][i],
                };
                judged.push((i, crate::judge::features(&bar, vs)));
            }
            let v = rests_only(&per_bar[b][i], v, len, edges[b]);
            let v = v.map_err(|e| Untaken(format!("bar {number}, {}: {}", names[i], e)));
            let v = match lost_with.contains(&i) {
                true => v.and(Err(Untaken(format!(
                    "bar {number}, {}: its notes are beamed with the part's other staff's, whose bar could not be read",
                    names[i]
                )))),
                false => v,
            };
            let v = match v {
                Ok(v) => v,
                Err(e) if carry.partial => {
                    carry.unread.push(Unread {
                        bar: number,
                        staff: names[i].clone(),
                        why: e.0,
                        place: None,
                        beside: Vec::new(),
                    });
                    let mut rest = Ev::spacer(len, edges[b]);
                    rest.rest = crate::staff::Rest::Bar;
                    // (an ottava line that starts or ends in it still does)
                    let marks = per_bar[b][i]
                        .iter()
                        .flat_map(|e| e.before.iter().chain(&e.after));
                    rest.before = ottava_marks_kept(marks.map(String::as_str));
                    vec![vec![rest]]
                }
                Err(e) => return Err(e),
            };
            voices_per_staff.push(v);
        }
        // what the bar holds, as a share of each staff's own time's bar
        let held: Q = voices_per_staff
            .iter()
            .enumerate()
            .flat_map(|(i, vs)| vs.iter().map(move |v| (i, v)))
            .filter(|(_, v)| v.iter().all(|e| e.rest != crate::staff::Rest::Bar))
            // (a grace note takes no time of the bar)
            .map(|(i, v)| v.iter().map(|e| e.takes()).sum::<Q>() / len_of(i, b))
            .max()
            .unwrap_or(Q::ONE);
        let len = Q::ONE;
        let pickup = first_piece && b == 0 && held < len;
        if pickup {
            number = 0;
            // (the staves' bars left unread so far, all of this first system, were listed as
            // numbered from 1)
            for u in carry.unread.iter_mut() {
                u.bar -= 1;
            }
        }
        for (i, f) in &judged {
            crate::judge::trace(number, &names[*i], f);
        }
        let short = !pickup && may_be_short && held < len;
        // an empty staff's bar is blank time, as long as the bar
        for (i, vs) in voices_per_staff.iter_mut().enumerate() {
            let listed = |u: &Unread| u.bar == number && u.staff == names[i];
            if empties.contains_key(&(b, i)) && !carry.unread.iter().any(listed) {
                let whole = len_of(i, b);
                blank_if_bar_rest(vs, if pickup || short { held * whole } else { whole });
            }
        }
        // the pedal's marks, into the voices as read
        let pedals: Vec<&marks::PedalMark> = placed.pedals.iter().filter(|m| m.bar == b).collect();
        let unread_here =
            |i: usize| (carry.unread.iter()).any(|u| u.bar == number && u.staff == names[i]);
        marks::write_pedals(&mut voices_per_staff, &pedals, &unread_here, 0.8 * sp);
        let mut staves = Vec::new();
        let printed_by_staff = printed_on_each_staff(&voices_per_staff, names);
        for (i, vs) in voices_per_staff.into_iter().enumerate() {
            let name = &names[i];
            let len = len_of(i, b);
            let beat = if times.at[i][b].1 == 8 && times.at[i][b].0 % 3 == 0 {
                Q::new(3, 2)
            } else {
                Q::ONE
            };
            let (printed, printed_on) = &printed_by_staff[i];
            // a bar the format cannot write (a length it has no note for) is left unread
            let unwritable = vs.iter().enumerate().find_map(|(vi, v)| {
                let tied = ties.get(&(name.clone(), vi + 1));
                let none = BTreeMap::new();
                write_voice_across(
                    v,
                    fifths,
                    printed,
                    printed_on,
                    tied.unwrap_or(&none),
                    beat,
                    None,
                )
                .err()
            });
            let vs = match unwritable {
                Some(e) if carry.partial => {
                    carry.unread.push(Unread {
                        bar: number,
                        staff: name.clone(),
                        why: format!("bar {number}, {name}: {}", e.0),
                        place: None,
                        beside: Vec::new(),
                    });
                    let mut rest = Ev::spacer(len, edges[b]);
                    rest.rest = crate::staff::Rest::Bar;
                    let marks = vs
                        .iter()
                        .flatten()
                        .flat_map(|e| e.before.iter().chain(&e.after));
                    rest.before = ottava_marks_kept(marks.map(String::as_str));
                    vec![vec![rest]]
                }
                _ => vs,
            };
            if b + 1 == nb {
                tied_over.insert(name.clone(), crate::ties::over_the_end(&vs));
            }
            carry.twins.note(name, number, &snaps[b][i], &vs);
            let listed = |u: &Unread| u.bar == number && u.staff == *name;
            if let Some(twin) = twinned
                .get(&(b, i))
                .filter(|_| !carry.unread.iter().any(listed))
            {
                carry.twins.say(format!(
                    "bar {number}, {name}: read as bar {twin}, where the same notes stand the same way"
                ));
            }
            if options_on {
                let seen = crate::options::Seen {
                    events: per_bar[b][i].clone(),
                    read: first_read[i].clone(),
                    part: name.split('.').next().unwrap_or(name).to_string(),
                    others: (0..per_bar[b].len())
                        .filter(|&j| j != i)
                        .map(|j| {
                            let part = names[j].split('.').next().unwrap_or(&names[j]);
                            let read = readable[j].as_ref().ok().cloned();
                            (part.to_string(), per_bar[b][j].clone(), read)
                        })
                        .collect(),
                    sp,
                    len,
                    right: r,
                    fifths: keys.at[i][b].unwrap_or(fifths),
                    beat,
                    ties_in: (1..=4)
                        .filter_map(|k| ties.get(&(name.clone(), k)))
                        .flat_map(|t| t.iter().map(|(&p, &a)| (p, a)))
                        .collect(),
                    signs_before: match b {
                        0 => BTreeMap::new(),
                        _ => (per_bar[b - 1][i].iter())
                            .flat_map(|e| e.accs.iter().map(|(&p, &(a, _))| (p, a)))
                            .collect(),
                    },
                };
                carry.seen.insert((number, name.clone()), seen);
                if crate::review::on() {
                    let fifths = keys.at[i][b].unwrap_or(fifths);
                    let marks = crate::review::marks_of(&vs, number, name, carry.page, fifths);
                    carry.marks.extend(marks);
                }
            }
            let mut lines = Vec::new();
            let tied_in = ties_into(&mut ties, name, vs.len());
            let held_in = held_over.remove(name).unwrap_or_default();
            // a key signature inside the bar: from the note after it on, in each voice
            let change = keys.mid[i][b].map(|(x, k)| (crate::write::key_change_at(&vs, x), k));
            for (vi, v) in vs.iter().enumerate() {
                let key = (name.clone(), vi + 1);
                let change = change.map(|((at, voice), fifths)| crate::write::KeyChange {
                    at,
                    fifths,
                    say: voice == vi,
                });
                let (line, tied_on, held_on) = crate::write::write_voice_held(
                    v,
                    keys.at[i][b].unwrap_or(fifths),
                    printed,
                    printed_on,
                    &tied_in,
                    &held_in,
                    beat,
                    change,
                )?;
                held_over.entry(name.clone()).or_default().extend(held_on);
                lines.push(format!(
                    "{name}{}: {line}",
                    if vi == 0 {
                        String::new()
                    } else {
                        format!("/{}", vi + 1)
                    }
                ));
                ties.insert(key, tied_on);
            }
            if b + 1 == nb {
                let left = crate::doubt::in_force(printed, &tied_in);
                carry.altered.insert((number + 1, name.clone()), left);
                match crate::ties::last_places(&vs) {
                    Some(s) => carry.ended.insert((number + 1, name.clone()), s),
                    None => carry.ended.remove(&(number + 1, name.clone())),
                };
            }
            staves.push((lines, vs.into_iter().next().unwrap_or_default()));
        }
        for (i, name) in names.iter().enumerate().take(mine.len()) {
            let place = Place {
                page: sys.page + 1,
                x0: if b > 0 { edges[b] } else { left },
                x1: r,
                y0: mine[i].top(),
                y1: mine[i].bottom(),
                time: times.at[i][b],
                seen: seen_in(&per_bar[b][i], edges[b], sp),
            };
            carry.places.insert((number, name.clone()), place);
            carry.bar_systems.insert(number, carry.system);
        }
        let whole = bar_len(bar_times[b]);
        carry.runs.lens.insert(number, (held * whole, whole));
        bars.push(BarRead {
            number,
            pickup,
            short,
            free: held > len
                && (free_bars.contains(&b)
                    || crate::longbars::pieces(continues, carry.runs.open, nb).contains(&b)),
            time: bar_times[b],
            times: times.at.iter().map(|t| t[b]).collect(),
            time_sign: times.score_signs[b],
            time_signs: times.signs.iter().map(|t| t[b]).collect(),
            keys: keys.at.iter().map(|k| k[b]).collect(),
            key_changes: (keys.mid.iter()).map(|m| m[b].map(|(_, k)| k)).collect(),
            end: styles[b].0,
            start_before: if b > 0 { styles[b - 1].1 } else { None },
            staves,
            left: if b > 0 { edges[b] } else { left },
            right: r,
            jumps: Vec::new(),
            ending: None,
            tempo: placed.tempos.iter().find(|t| t.0 == b).map(|t| t.1.clone()),
            rests: rests_of[b],
        });
        number += rests_of[b];
    }
    let mut slurs_in_left = BTreeMap::new();
    for (k, v) in slurs_in {
        if v > 0 {
            slurs_in_left.insert(k, v);
        }
    }
    let first_bar_start = if bars.is_empty() {
        None
    } else {
        carry.starts_with
    };
    Ok(SystemRead {
        fifths,
        bar_keys,
        keys_out: keys.out,
        // (the score's first system has its key in the header)
        key_said: match first_piece {
            true => fifths,
            false => carry.said_key.unwrap_or(carry.fifths),
        },
        own_keys: match first_piece {
            true => vec![None; names.len()],
            false => (names.iter())
                .map(|n| carry.own_keys.get(n).copied())
                .collect(),
        },
        reprints: !first_piece && keys.at_start,
        time: bar_times[0],
        time_sign: times.score_signs[0],
        prev_time: if first_piece {
            bar_times[0]
        } else {
            carry.time
        },
        // (the score's first system says its times in its first bar)
        times_before: match first_piece {
            true => vec![bar_times[0]; names.len()],
            false => times.before.clone(),
        },
        every_staff_times: times.every,
        names: names.to_vec(),
        clefs,
        clef_changes,
        end_clefs,
        notices,
        last_bar: number - 1,
        ends_with_start: styles.last().and_then(|s| s.1),
        slurs_out,
        slur_stems,
        slurs_in_left,
        ties_out: ties,
        tied_over,
        opens_with: opens_with.or(first_bar_start),
        bars,
    })
}

/// The words under each voice's staff, as lyric lines by (bar, staff name).
fn place_words(
    pg: &Page,
    sys: &System,
    names: &[String],
    read: &SystemRead,
    voices: &BTreeSet<String>,
    carry: &mut Carry,
) -> BTreeMap<(usize, String), Vec<String>> {
    let mut out: BTreeMap<(usize, String), Vec<String>> = BTreeMap::new();
    for (i, name) in names.iter().enumerate() {
        if !voices.contains(name) {
            continue;
        }
        let staff: &Staff = &sys.staves[i];
        let sp = staff.sp();
        let (x0, x1) = (read.bars[0].left, read.bars.last().unwrap().right);
        let lines = lyrics::verse_lines(lyrics::band(pg, staff, sys.staves.get(i + 1), x0, x1), sp);
        // the sung notes: the upper voice's notes not reached by a tie
        #[derive(Clone, Copy, PartialEq)]
        enum K {
            Sung,
            Tied,
            Rest,
        }
        let mut kinds: Vec<(usize, K)> = Vec::new();
        let mut sung_x = Vec::new();
        // (a note a tie lands on takes none, whichever voice the tie came from: `ties::settle`
        // marked them; into the system's first note, the ties the system before left)
        let mut tie_in = carry.lyric_ties.get(name).cloned().unwrap_or_default();
        for (b, bar) in read.bars.iter().enumerate() {
            for e in &bar.staves[i].1 {
                if e.grace.is_some() {
                    continue; // a grace note takes no syllable
                }
                if !e.is_note() {
                    kinds.push((b, K::Rest));
                    tie_in.clear();
                    continue;
                }
                if crate::ties::tied_into(e, &tie_in) {
                    kinds.push((b, K::Tied));
                } else {
                    kinds.push((b, K::Sung));
                    sung_x.push((e.left() + e.right()) / 2.0);
                }
                tie_in.clear();
            }
        }
        let over = read.tied_over.get(name).cloned().unwrap_or_default();
        carry.lyric_ties.insert(name.clone(), over);
        // verse lines with words on few notes are stray marks, when there are others
        let syl_lines: Vec<Vec<lyrics::Syl>> = lines
            .iter()
            .map(|l| lyrics::syllables(l, sp))
            .filter(|s| !s.is_empty())
            .collect();
        let keep: Vec<&Vec<lyrics::Syl>> = syl_lines
            .iter()
            .filter(|s| s.len() > 2 || syl_lines.len() == 1)
            .collect();
        for (vi, syls) in keep.iter().enumerate() {
            let at = lyrics::align(syls, &sung_x, sp);
            let by_note: BTreeMap<usize, &lyrics::Syl> = syls
                .iter()
                .zip(&at)
                .filter_map(|(s, a)| a.map(|a| (a, s)))
                .collect();
            let mut held = if vi == 0 { carry.held } else { false };
            let mut j = 0;
            let mut per_bar: BTreeMap<usize, Vec<String>> = BTreeMap::new();
            let mut prev_bar: Option<usize> = None;
            for &(b, k) in &kinds {
                // the words go back to a repeat's start: nothing is held over its end
                if let Some(pb) = prev_bar.filter(|&pb| pb != b) {
                    if read.bars[pb]
                        .end
                        .is_some_and(|e| e == "repeat-end" || e == "final")
                    {
                        held = false;
                    }
                }
                prev_bar = Some(b);
                match k {
                    K::Rest => held = false,
                    K::Tied => {}
                    K::Sung => {
                        let tok = match by_note.get(&j) {
                            Some(s) => {
                                held = true;
                                lyrics::clean(&s.text) + if s.cont { "-" } else { "" }
                            }
                            None if held => "_".into(),
                            None => "*".into(),
                        };
                        per_bar.entry(b).or_default().push(tok);
                        j += 1;
                    }
                }
            }
            if vi == 0 {
                carry.held = held;
            }
            let label = if vi == 0 {
                format!("{name} lyrics")
            } else {
                format!("{name} lyrics{}", vi + 1)
            };
            for (b, toks) in per_bar {
                if toks.iter().any(|t| t != "_" && t != "*") {
                    out.entry((b, name.clone()))
                        .or_default()
                        .push(format!("{label}: {}", toks.join(" ")));
                }
            }
        }
    }
    out
}

/// Notes beamed with a part's other staff (a run passing from one hand's staff to the other's):
/// they are the voice's of the staff where most of the beam's notes stand, drawn on the other.
/// Where they stand, the other staff has time with nothing written.
fn cross_staff(per_bar: &mut [Vec<Vec<Ev>>], names: &[String]) {
    let part_of = |n: &str| n.split('.').next().unwrap_or(n).to_string();
    let number_of = |n: &str| n.split('.').nth(1).and_then(|k| k.parse::<u8>().ok());
    for bar in per_bar.iter_mut() {
        for a in 0..names.len() {
            for b in a + 1..names.len() {
                if part_of(&names[a]) != part_of(&names[b]) {
                    continue;
                }
                let (Some(na), Some(nb)) = (number_of(&names[a]), number_of(&names[b])) else {
                    continue;
                };
                // the beams the two staves' notes share
                let beams_a: BTreeSet<usize> = bar[a]
                    .iter()
                    .flat_map(|e| e.beam_polys.iter().copied())
                    .collect();
                let shared: BTreeSet<usize> = bar[b]
                    .iter()
                    .flat_map(|e| e.beam_polys.iter().copied())
                    .filter(|p| beams_a.contains(p))
                    .collect();
                if shared.is_empty() {
                    continue;
                }
                let on = |e: &Ev| e.is_note() && !e.beam_polys.is_disjoint(&shared);
                let in_a = bar[a].iter().filter(|e| on(e)).count();
                let in_b = bar[b].iter().filter(|e| on(e)).count();
                // home: the staff with more of the beam's notes (the upper on a tie)
                let (home, away, away_no) = if in_a >= in_b { (a, b, nb) } else { (b, a, na) };
                let mut moved = Vec::new();
                for e in bar[away].iter_mut() {
                    if on(e) {
                        let blank = Ev::spacer(e.dur, e.x);
                        let mut m = std::mem::replace(e, blank);
                        m.on_staff = Some(away_no);
                        moved.push(m);
                    }
                }
                stemmed_as_their_beam(&bar[home], &mut moved);
                bar[home].extend(moved);
                bar[home].sort_by(|p, q| p.x.total_cmp(&q.x));
            }
        }
    }
}

/// The accidentals printed in a bar, as (onset, place, alteration) in order of onset: for each
/// staff, those on the staff itself, and those on each of its part's staves by number. A note
/// drawn on its part's other staff (`Ev::on_staff`) is printed there, whichever staff's voice
/// it is read in.
#[allow(clippy::type_complexity)]
fn printed_on_each_staff(
    voices: &[Vec<Vec<Ev>>],
    names: &[String],
) -> Vec<(Vec<(Q, i32, i32)>, BTreeMap<u8, Vec<(Q, i32, i32)>>)> {
    let part = |n: &str| n.split('.').next().unwrap_or(n).to_string();
    let number = |n: &str| n.split('.').nth(1).and_then(|k| k.parse::<u8>().ok());
    let mut on: Vec<Vec<(Q, i32, i32)>> = vec![Vec::new(); voices.len()];
    for (i, vs) in voices.iter().enumerate() {
        for v in vs {
            let mut t = Q::ZERO;
            for e in v {
                let drawn = e
                    .on_staff
                    .and_then(|n| {
                        let name = format!("{}.{n}", part(&names[i]));
                        names.iter().take(voices.len()).position(|m| *m == name)
                    })
                    .unwrap_or(i);
                on[drawn].extend(e.accs.iter().map(|(&p, &(a, _))| (t, p, a)));
                t += e.takes();
            }
        }
    }
    for list in on.iter_mut() {
        list.sort_by_key(|a| a.0);
    }
    (0..voices.len())
        .map(|i| {
            let others: BTreeMap<u8, Vec<(Q, i32, i32)>> = (0..voices.len())
                .filter(|&j| j != i && part(&names[j]) == part(&names[i]))
                .filter_map(|j| number(&names[j]).map(|n| (n, on[j].clone())))
                .collect();
            (on[i].clone(), others)
        })
        .collect()
}

/// Ledger lines run from a staff out to the furthest head of a chord and no further: a run of
/// `k - 1` of them that ends at `edge` with no head of `h`'s chord there (staves a whole number
/// of spaces apart: the other staff's ledger lines stand where this one's would) is not this
/// staff's.
fn ledgers_end_at_a_head(pg: &Page, h: &Glyph, edge: f64, k: usize, sp: f64) -> bool {
    k == 1
        || pg.glyphs.iter().any(|g| {
            smufl::head(g.code).is_some()
                && (g.x0 - h.x0).abs() < 1.5 * sp
                && (g.y - edge).abs() < 0.75 * sp
        })
}

/// Notes drawn on a part's other staff (`moved`), beamed with notes of this one (`home`): a
/// beam between two staves has the lower staff's stems up to it and the upper's down, so their
/// stems do not say their voice. They are of the voice of the notes they are beamed with, and
/// are given those notes' stems' way where those agree (the stem kept at the head's same edge,
/// so the note's column is where it was).
fn stemmed_as_their_beam(home: &[Ev], moved: &mut [Ev]) {
    for m in moved.iter_mut() {
        let ways: BTreeSet<bool> = home
            .iter()
            .filter(|e| e.is_note() && !e.beam_polys.is_disjoint(&m.beam_polys))
            .filter_map(|e| e.up)
            .collect();
        let (Some(&way), 1) = (ways.first(), ways.len()) else {
            continue;
        };
        if m.up.is_some_and(|u| u != way) {
            let w = m.heads.iter().map(|h| h.x1 - h.x0).fold(0.0, f64::max);
            if let Some(s) = m.stem.as_mut() {
                s.x += if way { w } else { -w };
            }
            m.up = Some(way);
        }
    }
}

/// A staff's bar some of whose notes are read on the part's other staff (`cross_staff`), which
/// left blank time where they stand: where the bar does not read so, what is left of it read
/// alone, if that fills it with nothing unseen (the notes taken away were another voice's
/// passing through); with nothing left, the staff has the bar blank.
fn without_the_notes_gone(
    evs: &[Ev],
    read: impl Fn(Vec<Ev>) -> Res<Vec<Vec<Ev>>>,
    len: Q,
) -> Option<(Vec<Ev>, Vec<Vec<Ev>>)> {
    let blank = |e: &Ev| e.rest == crate::staff::Rest::Blank;
    if !evs.iter().any(blank) {
        return None;
    }
    let kept: Vec<Ev> = evs.iter().filter(|e| !blank(e)).cloned().collect();
    if kept.is_empty() {
        let all = vec![Ev::spacer(len, evs[0].x)];
        return Some((all.clone(), vec![all]));
    }
    let voices = read(kept.clone()).ok()?;
    // (with time unseen in what is left, the notes gone may have been its own voice's)
    if voices.iter().flatten().any(blank) {
        return None;
    }
    Some((kept, voices))
}

/// Takes out the tie that a compile error says finds no note in the next bar, where that bar is
/// `first` (a new system's first) and the tie is in the text before it.
fn unties_last(done: &mut String, msg: &str, first: i64, all: &str) -> bool {
    let Some(at) = msg.find("the tie from bar ") else {
        return false;
    };
    let rest = &msg[at + "the tie from bar ".len()..];
    let Some((from, rest)) = rest.split_once(" wants ") else {
        return false;
    };
    let Some((pitch, _)) = rest.split_once(" next") else {
        return false;
    };
    if from.parse::<i64>().ok() != Some(first - 1) {
        return false;
    }
    // the voice: the label of the line the error names
    let Some(line_no) = msg
        .split("line ")
        .nth(1)
        .and_then(|t| t.split(':').next())
        .and_then(|t| t.trim().parse::<usize>().ok())
    else {
        return false;
    };
    let Some(label) = all
        .lines()
        .nth(line_no.saturating_sub(1))
        .and_then(|l| l.split_once(':'))
        .map(|(a, _)| a.trim().to_string())
    else {
        return false;
    };
    // the bar's block, the voice's line in it, and the last tie on that pitch there
    let mut in_bar = false;
    let mut offset = 0;
    let mut target: Option<(usize, String)> = None;
    for line in done.split_inclusive('\n') {
        let t = line.trim_end();
        if let Some(n) = t.strip_prefix("bar ") {
            in_bar = n.split_whitespace().next() == Some(from);
        } else if in_bar && t.split_once(':').is_some_and(|(a, _)| a.trim() == label) {
            target = Some((offset, line.to_string()));
        }
        offset += line.len();
    }
    let Some((start, line)) = target else {
        return false;
    };
    let mut cut = None;
    for (i, _) in line.match_indices(pitch) {
        // the pitch whole (not the end of another), then its tie in the same token
        let before = line[..i].chars().last();
        if before.is_some_and(|c| c.is_ascii_alphanumeric()) {
            continue;
        }
        let tail = &line[i + pitch.len()..];
        let token_end = tail.find([' ', '>']).unwrap_or(tail.len());
        if let Some(k) = tail[..token_end.max(tail.find(' ').unwrap_or(tail.len()))]
            .find('~')
            .filter(|&k| !tail[..k].contains(' '))
        {
            cut = Some(i + pitch.len() + k);
        }
    }
    let Some(k) = cut else {
        return false;
    };
    done.replace_range(start + k..start + k + 1, "");
    true
}

/// The byte ranges of a text's lines, without their line ends.
fn line_spans(s: &str) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut at = 0;
    for l in s.split_inclusive('\n') {
        out.push((at, at + l.trim_end_matches(['\n', '\r']).len()));
        at += l.len();
    }
    out
}

/// A system's hairpins, or its ottava lines, taken out where the compiler says one of them
/// pairs with nothing and nothing nearer mends it; from the bar the message names in the text
/// before, where this system has none. What was taken out, for the notice.
fn without_lines(done: &mut String, text: &mut String, msg: &str) -> Option<&'static str> {
    let (what, marks): (_, &[&str]) = if msg.contains("hairpin") {
        ("its hairpins", &["\\<", "\\>", "\\!"])
    } else if msg.contains("ottava") {
        ("its ottava lines", &OTTAVA_MARKS)
    } else {
        return None;
    };
    let hairpin = msg.contains("hairpin");
    // (a mark is a token of its own on a voice's line)
    let strip = |s: &mut String, from_bar: Option<&str>| -> bool {
        let mut out = String::with_capacity(s.len());
        let mut cut = false;
        let mut on = from_bar.is_none();
        for line in s.split_inclusive('\n') {
            if let Some(n) = line.strip_prefix("bar ") {
                if Some(n.split_whitespace().next().unwrap_or("")) == from_bar {
                    on = true;
                }
            }
            if !on || !line.contains('\\') {
                out.push_str(line);
                continue;
            }
            let body = line.trim_end_matches(['\n', '\r']);
            // (not inside quoted words)
            let mut quoted = false;
            let kept: Vec<&str> = body
                .split(' ')
                .filter(|t| {
                    // (a hairpin's mark may have its number: `\\<2`, `\\!2`)
                    let plain = t.trim_end_matches(|c: char| hairpin && c.is_ascii_digit());
                    let is = !quoted && marks.contains(&plain);
                    if t.matches('"').count() % 2 == 1 {
                        quoted = !quoted;
                    }
                    cut |= is;
                    !is
                })
                .collect();
            out.push_str(&kept.join(" "));
            out.push_str(&line[body.len()..]);
        }
        *s = out;
        cut
    };
    if strip(text, None) {
        return Some(what);
    }
    let from: String = msg
        .split("from bar ")
        .nth(1)?
        .chars()
        .take_while(|c| c.is_ascii_digit() || *c == '-')
        .collect();
    strip(done, Some(&from)).then_some(what)
}

const OTTAVA_MARKS: [&str; 5] = ["\\8va", "\\8vb", "\\15ma", "\\15mb", "\\loco"];

/// The ottava marks among a bar's marks that a bar left as a rest keeps, so that a line over
/// the bars before it still ends in it and one over the bars after it still starts: all of them
/// in order, but for a line that both starts and ends in the bar.
fn ottava_marks_kept<'a>(marks: impl Iterator<Item = &'a str>) -> Vec<String> {
    let mut kept: Vec<String> = Vec::new();
    for m in marks.filter(|m| OTTAVA_MARKS.contains(m)) {
        if m == "\\loco" && kept.last().is_some_and(|l| l != "\\loco") {
            kept.pop();
        } else {
            kept.push(m.to_string());
        }
    }
    kept
}

/// The staff's bar the compiler will not have (a voice of it longer or shorter than the bar),
/// left as a bar's rest: its first voice's line rests, its other voices' and its words' lines go.
fn blank_bar(text: &mut String, msg: &str) -> Option<Unread> {
    // "bar 12 (line 40): P.1/2 lasts ...", "bar 12: V.1/1 lasts ..."
    let at = msg.find(" lasts ")?;
    let voice = msg[..at].rsplit(' ').next()?;
    let (part_staff, _) = voice.rsplit_once('/')?;
    let (part, staff) = part_staff.rsplit_once('.')?;
    let bar: String = msg[..at]
        .rsplit("bar ")
        .next()?
        .chars()
        .take_while(|c| c.is_ascii_digit() || *c == '-')
        .collect();
    let number: i64 = bar.parse().ok()?;
    let staff = rest_staff_bar(text, &bar, |base| {
        base == part_staff || (staff == "1" && base == part)
    })?;
    Some(Unread {
        bar: number,
        staff,
        why: format!("bar {number}, {}: {}", part_staff, &msg[at + 1..]),
        place: None,
        beside: Vec::new(),
    })
}

/// The last mending of a system the compiler will not have: the bar its message names (the bar
/// a tie or a slur that pairs with nothing is from) left as a rest, in the staff the message
/// names or, if it names none, in every staff; in this system's text, or in the text before.
/// The staves' bars left so, or None if the message names no bar that is there.
fn blank_named(done: &mut String, text: &mut String, msg: &str) -> Option<Vec<Unread>> {
    let number = |key: &str| -> Option<String> {
        let at = msg.rfind(key)? + key.len();
        let n: String = msg[at..]
            .chars()
            .take_while(|c| c.is_ascii_digit() || *c == '-')
            .collect();
        (!n.is_empty()).then_some(n)
    };
    let bar = number("from bar ").or_else(|| number("bar "))?;
    // the voice as the compiler names it: `P.2/2`, or `V.1/1` for a part of one staff
    let voice = msg
        .split(|c: char| c.is_whitespace() || c == ',' || c == ':')
        .find(|w| {
            w.contains('/')
                && w.rsplit('/')
                    .next()
                    .is_some_and(|v| v.parse::<u8>().is_ok())
        });
    let staff: Option<(&str, &str)> = voice.and_then(|v| v.rsplit_once('/')).and_then(|(ps, _)| {
        ps.rsplit_once('.')
            .map(|(p, st)| (ps, if st == "1" { p } else { ps }))
    });
    let why = msg.lines().last().unwrap_or(msg);
    for target in [text, done] {
        let before = target.clone();
        // (every staff of the bar, one at a time, when the message names none)
        let staves: Vec<String> = match staff {
            Some((a, b)) if a == b => vec![a.to_string()],
            Some((a, b)) => vec![a.to_string(), b.to_string()],
            None => staves_of_bar(target, &bar),
        };
        let mut lost: Vec<Unread> = Vec::new();
        for st in staves {
            if let Some(name) = rest_staff_bar(target, &bar, |base| base == st) {
                lost.push(Unread {
                    bar: bar.parse().unwrap_or(0),
                    why: format!("bar {bar}, {name}: {why}"),
                    staff: name,
                    place: None,
                    beside: Vec::new(),
                });
            }
        }
        if *target != before {
            return Some(lost);
        }
    }
    None
}

/// The staff's bar on the line the compiler names where it names no bar ("line 144: P.2: ...:
/// a tremolo's second note is a note, not a rest"), left as a bar's rest: whatever the compiler
/// will not have of a bar as written, the bar goes unread rather than the score. Only a line of
/// this system's text (`done` is the text before it, a line break between them).
fn blank_line(done: &str, text: &mut String, msg: &str) -> Option<Unread> {
    let last = msg.lines().last().unwrap_or(msg);
    let at = last.find("line ")? + 5;
    let n: usize = (last[at..].chars())
        .take_while(|c| c.is_ascii_digit())
        .collect::<String>()
        .parse()
        .ok()?;
    let k = n.checked_sub(done.split('\n').count() + 1)?;
    let lines: Vec<&str> = text.split('\n').collect();
    let (label, _) = lines.get(k)?.split_once(':')?;
    let base = label
        .split_whitespace()
        .next()?
        .split('/')
        .next()?
        .to_string();
    let bar = (lines[..k].iter().rev())
        .find_map(|l| l.strip_prefix("bar "))?
        .split_whitespace()
        .next()?
        .to_string();
    let staff = rest_staff_bar(text, &bar, |b| b == base)?;
    Some(Unread {
        bar: bar.parse().ok()?,
        why: format!("bar {bar}, {staff}: {last}"),
        staff,
        place: None,
        beside: Vec::new(),
    })
}

/// A staff's bar that holds printed rests alone and could not be timed (rests that do not add
/// up to the bar: the others are hidden, or the bar is short) is read as what it is, a bar with
/// no note: a bar's rest. Where its rests stand in the bar is not said; nothing sounds in it.
fn rests_only(
    events: &[Ev],
    read: Result<Vec<Vec<Ev>>, String>,
    len: Q,
    x: f64,
) -> Result<Vec<Vec<Ev>>, String> {
    let printed = |e: &Ev| matches!(e.rest, crate::staff::Rest::Printed(_)) && e.heads.is_empty();
    if read.is_ok() || events.is_empty() || !events.iter().all(printed) {
        return read;
    }
    let mut rest = Ev::spacer(len, x);
    rest.rest = crate::staff::Rest::Bar;
    let marks = events.iter().flat_map(|e| e.before.iter().chain(&e.after));
    rest.before = ottava_marks_kept(marks.map(String::as_str));
    Ok(vec![vec![rest]])
}

/// The staves that have a line in bar `bar` of `text`, by their names, in order.
fn staves_of_bar(text: &str, bar: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut in_bar = false;
    for line in text.lines() {
        if let Some(n) = line.strip_prefix("bar ") {
            in_bar = n.split_whitespace().next() == Some(bar);
            continue;
        }
        let Some((label, _)) = line.split_once(':').filter(|_| in_bar) else {
            continue;
        };
        let base = label.split('/').next().unwrap_or("");
        if !label.contains(' ') && !out.iter().any(|o| o == base) {
            out.push(base.to_string());
        }
    }
    out
}

/// Bar `bar`'s lines of the staff `mine` knows (by the name before the voice's number) left as a
/// bar's rest: its first voice's line rests, its other voices' and its words' lines go. The
/// staff's name as written, or None if the bar has none of it.
fn rest_staff_bar(text: &mut String, bar: &str, mine: impl Fn(&str) -> bool) -> Option<String> {
    let mut out = String::with_capacity(text.len());
    let mut in_bar = false;
    let mut rested = false;
    let mut name = None;
    // (its first voice's ottava marks stay: a line that starts or ends in the bar still does)
    let mut kept_at: Option<(usize, Vec<String>)> = None;
    for line in text.split_inclusive('\n') {
        if let Some(n) = line.strip_prefix("bar ") {
            in_bar = n.split_whitespace().next() == Some(bar);
            out.push_str(line);
            continue;
        }
        let Some((label, body)) = line.split_once(':').filter(|_| in_bar) else {
            out.push_str(line);
            continue;
        };
        // "P.1", "P.1/2", "P.1 lyrics", "V/2 lyrics[2]"
        let voice_label = label.split_whitespace().next().unwrap_or("");
        let base = voice_label.split('/').next().unwrap_or("");
        if !mine(base) {
            out.push_str(line);
        } else if !rested && !label.contains("lyrics") {
            rested = true;
            name = Some(base.to_string());
            out.push_str(&format!("{base}: "));
            kept_at = Some((out.len(), ottava_marks_kept(body.split_whitespace())));
            out.push_str("R\n");
        }
    }
    let staff = name?;
    if let Some((at, kept)) = kept_at.filter(|k| !k.1.is_empty()) {
        out.insert_str(at, &format!("{} ", kept.join(" ")));
    }
    *text = out;
    Some(staff)
}

/// The staves' bars that stand under an ottava line in `text` (from bar `from` on, if given), as
/// (bar, staff): from each line's start to its end, a line that only ends there from the text's
/// start, one that does not end there to the text's end.
fn bars_under_ottavas(text: &str, from: Option<&str>) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    let mut bars: Vec<&str> = Vec::new();
    let mut open: BTreeSet<&str> = BTreeSet::new();
    let mut on = from.is_none();
    for line in text.lines() {
        if let Some(n) = line.strip_prefix("bar ") {
            let n = n.split_whitespace().next().unwrap_or("");
            on |= Some(n) == from;
            if on {
                bars.push(n);
            }
            continue;
        }
        let Some((label, body)) = line.split_once(':').filter(|_| on && !bars.is_empty()) else {
            continue;
        };
        if label.contains(' ') {
            continue; // (a line of words)
        }
        let base = label.split('/').next().unwrap_or("");
        let bar = bars[bars.len() - 1];
        let mut under = open.contains(base);
        for t in body.split(' ').filter(|t| OTTAVA_MARKS.contains(t)) {
            if t == "\\loco" {
                if !open.remove(base) && !under {
                    // (it began in the text before)
                    out.extend(bars.iter().map(|b| (b.to_string(), base.to_string())));
                }
            } else {
                open.insert(base);
            }
            under = true;
        }
        if under {
            out.push((bar.to_string(), base.to_string()));
        }
    }
    out.sort();
    out.dedup();
    out
}

/// [`without_lines`], and where what goes are ottava lines, the staves' bars under them left as
/// rests and listed in `lost`: their notes are printed an octave or two from where they sound,
/// and without the line they would be written at the wrong pitch.
fn without_lines_or_bars(
    done: &mut String,
    text: &mut String,
    msg: &str,
    lost: &mut Vec<Unread>,
) -> Option<&'static str> {
    let ottava = msg.contains("ottava") && !msg.contains("hairpin");
    let before = text.clone();
    let from: String = msg
        .split("from bar ")
        .nth(1)
        .unwrap_or("")
        .chars()
        .take_while(|c| c.is_ascii_digit() || *c == '-')
        .collect();
    let under = |t: &str, from: Option<&str>| match ottava {
        true => bars_under_ottavas(t, from),
        false => Vec::new(),
    };
    let (in_text, in_done) = (under(text, None), under(done, Some(&from)));
    let what = without_lines(done, text, msg)?;
    let (target, bars) = if *text != before {
        (text, in_text)
    } else {
        (done, in_done)
    };
    for (bar, staff) in bars {
        if let Some(name) = rest_staff_bar(target, &bar, |base| base == staff) {
            lost.push(Unread {
                bar: bar.parse().unwrap_or(0),
                why: format!("bar {bar}, {name}: under an ottava line that pairs with no other"),
                staff: name,
                place: None,
                beside: Vec::new(),
            });
        }
    }
    Some(what)
}

/// What stands in a staff's bar, left to right, in words (`Place::seen`).
fn seen_in(evs: &[Ev], left: f64, sp: f64) -> Vec<String> {
    let mut order: Vec<&Ev> = evs
        .iter()
        .filter(|e| e.rest != crate::staff::Rest::Blank)
        .collect();
    order.sort_by(|a, b| a.x.total_cmp(&b.x));
    order
        .iter()
        .map(|e| {
            let at = (e.x - left) / sp;
            let what = match &e.rest {
                crate::staff::Rest::None => {
                    let names: Vec<String> = e
                        .places
                        .iter()
                        .map(|&p| crate::write::pitch_name(p, 0))
                        .collect();
                    let stem = match e.up {
                        Some(true) => "stem up",
                        Some(false) => "stem down",
                        None => "no stem",
                    };
                    let small = if e.grace.is_some() { ", small" } else { "" };
                    let tup = if e.tuplets.is_empty() {
                        String::new()
                    } else {
                        format!(", under a {}", e.tuplets[0].0)
                    };
                    format!("{} {stem}{small}{tup}", names.join(" "))
                }
                crate::staff::Rest::Bar => "a bar's rest".to_string(),
                _ => "rest".to_string(),
            };
            format!("{at:.1}: {what}, {} quarter(s)", e.written())
        })
        .collect()
}

/// The span of the line of voice `voice` (as the compiler names it: `P.1/2`) in bar `bar`.
fn voice_line(s: &str, bar: &str, voice: &str) -> Option<(usize, usize)> {
    let (part_staff, v) = voice.rsplit_once('/')?;
    let (part, staff) = part_staff.rsplit_once('.')?;
    let tail = if v == "1" {
        String::new()
    } else {
        format!("/{v}")
    };
    let mut labels = vec![format!("{part}.{staff}{tail}")];
    if staff == "1" {
        labels.push(format!("{part}{tail}"));
    }
    let mut in_bar = false;
    for (a, b) in line_spans(s) {
        let t = &s[a..b];
        if let Some(n) = t.strip_prefix("bar ") {
            in_bar = n.split_whitespace().next() == Some(bar);
        } else if in_bar
            && t.split_once(':')
                .is_some_and(|(l, _)| labels.iter().any(|w| w == l.trim()))
        {
            return Some((a, b));
        }
    }
    None
}

/// Where in bar `bar` the marks starting with one of `pats` stand on a staff's lines (the
/// compiler names a staff `P.1`; a part of one staff is written `P`).
fn staff_marks(s: &str, bar: &str, staff: &str, pats: &[&str]) -> Vec<usize> {
    let (part, st) = staff.rsplit_once('.').unwrap_or((staff, "1"));
    let mut out = Vec::new();
    let mut in_bar = false;
    for (a, b) in line_spans(s) {
        let t = &s[a..b];
        if let Some(n) = t.strip_prefix("bar ") {
            in_bar = n.split_whitespace().next() == Some(bar);
            continue;
        }
        let Some((label, _)) = t.split_once(':') else {
            continue;
        };
        let base = label.trim().split('/').next().unwrap_or("");
        if in_bar && (base == staff || (st == "1" && base == part)) {
            for q in marks_in(t, '\\') {
                if pats.iter().any(|p| t[q..].starts_with(p)) {
                    out.push(a + q);
                }
            }
        }
    }
    out
}

/// The byte offsets of a char in a voice line's notes, outside quoted words.
fn marks_in(line: &str, c: char) -> Vec<usize> {
    let start = line.find(':').map_or(0, |k| k + 1);
    let mut quoted = false;
    let mut out = Vec::new();
    for (i, ch) in line.char_indices().skip_while(|&(i, _)| i < start) {
        if ch == '"' {
            quoted = !quoted;
        } else if ch == c && !quoted {
            out.push(i);
        }
    }
    out
}

/// The last tie in a voice line on `pitch` (or on any pitch, `None`), taken out: the edited line.
fn untie_in(line: &str, pitch: Option<&str>) -> Option<String> {
    let start = line.find(':').map_or(0, |k| k + 1);
    let mut best: Option<String> = None;
    // the tokens, a chord's spaces inside one: (start, token)
    let mut toks: Vec<(usize, &str)> = Vec::new();
    let (mut chord, mut from) = (false, start);
    let bytes = line.as_bytes();
    for i in start..=line.len() {
        let c = bytes.get(i).copied().unwrap_or(b' ');
        if c == b'<' && (i == 0 || bytes[i - 1] != b'\\') {
            chord = true;
        } else if c == b'>' && chord {
            chord = false;
        } else if c == b' ' && !chord {
            if i > from {
                toks.push((from, &line[from..i]));
            }
            from = i + 1;
        }
    }
    for (a, tok) in toks {
        if !tok.contains('~') || tok.starts_with('"') {
            continue;
        }
        // the token's pitches: (offset in the token, name, its own tie)
        // (a chord's pitches run to its '>'; an accent `->` after the length is no chord's end)
        let slash = tok.find('/').unwrap_or(tok.len());
        let notes_end = match tok.find('<') {
            Some(c) if c < slash => tok[c..].find('>').map_or(slash, |k| c + k + 1),
            _ => slash,
        };
        let body = &tok[..notes_end];
        let mut pitches: Vec<(usize, &str, bool)> = Vec::new();
        let mut k = 0;
        for part in body.split([' ', '<', '>']) {
            let off = body[k..].find(part).map_or(k, |f| k + f);
            k = off + part.len();
            let part = part.rsplit(':').next().unwrap_or(part);
            let name = part.trim_end_matches(['~', '!', '?']);
            if !name.is_empty()
                && name
                    .chars()
                    .next()
                    .is_some_and(|c| ('a'..='g').contains(&c))
            {
                let off = off + body[off..].find(name).unwrap_or(0);
                pitches.push((off, name, part.contains('~')));
            }
        }
        let whole = tok[notes_end..].find('~').map(|k| notes_end + k);
        let hit = match pitch {
            None => !pitches.is_empty(),
            Some(p) => pitches.iter().any(|q| q.1 == p && (q.2 || whole.is_some())),
        };
        if !hit {
            continue;
        }
        let mut t = tok.to_string();
        // (a tie held over what follows is `~~`: both go, or stay, together)
        let run = |t: &str, k: usize| t[k..].chars().take_while(|c| *c == '~').count();
        match pitch {
            None => t = t.replace('~', ""),
            Some(p) => {
                if let Some(w) = whole {
                    // the chord's tie: its other pitches keep theirs
                    let mark = "~".repeat(run(&t, w));
                    t.replace_range(w..w + mark.len(), "");
                    for q in pitches.iter().rev().filter(|q| q.1 != p && !q.2) {
                        t.insert_str(q.0 + q.1.len(), &mark);
                    }
                } else if let Some(q) = pitches.iter().find(|q| q.1 == p && q.2) {
                    // (its tie after the mark of a printed accidental: `bf2!~`)
                    let k = q.0 + q.1.len();
                    let k = k + t[k..].chars().take_while(|c| "!?".contains(*c)).count();
                    let n = run(&t, k);
                    t.replace_range(k..k + n, "");
                }
            }
        }
        if t == tok {
            continue;
        }
        best = Some(format!(
            "{}{}{}",
            &line[..a],
            t,
            &line[(a + tok.len()).min(line.len())..]
        ));
    }
    best
}

/// The number written after a hairpin's mark at `k` (`\<2`, `\!2`: "2"; plain: none).
fn mark_number(s: &str, k: usize) -> String {
    (s[k + 2..].chars())
        .take_while(|c| c.is_ascii_digit())
        .collect()
}

/// A compile error naming a slur or a tie that does not pair: that mark taken out of the
/// system's text, or of the text before it. What was taken out, or None.
fn unpair(done: &mut String, text: &mut String, msg: &str) -> Option<String> {
    let num_after = |key: &str| -> Option<String> {
        let k = msg.find(key)? + key.len();
        Some(
            msg[k..]
                .chars()
                .take_while(|c| c.is_ascii_digit())
                .collect(),
        )
    };
    let line_no: Option<usize> = msg
        .split(", line ")
        .nth(1)
        .and_then(|t| t.split(':').next())
        .and_then(|t| t.trim().parse().ok());
    // the line the error names, as (in the text before, start, end)
    let named = |done: &str, text: &str| -> Option<(bool, usize, usize)> {
        let all = format!("{done}\n{text}");
        let spans = line_spans(&all);
        let (a, b) = *spans.get(line_no?.checked_sub(1)?)?;
        let split = done.len() + 1;
        if a >= split {
            Some((false, a - split, b - split))
        } else if b <= done.len() {
            Some((true, a, b))
        } else {
            None
        }
    };
    let label_of = |done: &str, text: &str| -> Option<String> {
        let (d, a, b) = named(done, text)?;
        let s = if d { done } else { text };
        Some(s[a..b].split_once(':')?.0.trim().to_string())
    };
    // a voice named by its line's label, as the compiler names voices
    let voice_of = |label: &str| -> String {
        let (staff, v) = label.split_once('/').unwrap_or((label, "1"));
        if staff.contains('.') {
            format!("{staff}/{v}")
        } else {
            format!("{staff}.1/{v}")
        }
    };
    let edit = |s: &mut String, span: (usize, usize), f: &dyn Fn(&str) -> Option<String>| -> bool {
        match f(&s[span.0..span.1]) {
            Some(new) => {
                s.replace_range(span.0..span.1, &new);
                true
            }
            None => false,
        }
    };
    let in_either = |done: &mut String,
                     text: &mut String,
                     bar: &str,
                     voice: &str,
                     f: &dyn Fn(&str) -> Option<String>|
     -> bool {
        if let Some(sp) = voice_line(text, bar, voice) {
            return edit(text, sp, f);
        }
        if let Some(sp) = voice_line(done, bar, voice) {
            return edit(done, sp, f);
        }
        false
    };
    if let Some(k) = msg.find(": a hairpin opens on ") {
        // the hairpin before is closed where the new one opens
        let bar: String = msg[..k].rsplit(' ').next()?.to_string();
        let rest = &msg[k + ": a hairpin opens on ".len()..];
        let (staff, rest) = rest.split_once(" while one from bar ")?;
        let from: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
        // (of the hairpins of the number the message names: `close it with \!2`)
        let nth: String = (msg.split("close it with \\!").nth(1).unwrap_or(""))
            .chars()
            .take_while(|c| c.is_ascii_digit())
            .collect();
        let pick = |s: &str, v: Vec<usize>| -> Option<usize> {
            let v: Vec<usize> = (v.into_iter())
                .filter(|&k| mark_number(s, k) == nth)
                .collect();
            if from == bar {
                v.get(1).copied()
            } else {
                v.first().copied()
            }
        };
        let opens = ["\\<", "\\>"];
        let close = format!("\\!{nth} ");
        if let Some(k) = pick(text, staff_marks(text, &bar, staff, &opens)) {
            text.insert_str(k, &close);
        } else {
            let k = pick(done, staff_marks(done, &bar, staff, &opens))?;
            done.insert_str(k, &close);
        }
        return Some(format!("a hairpin's end (bar {bar})"));
    }
    if let Some(at) = msg.find(" closes no hairpin on ") {
        // "bar 12: \! closes no hairpin on P.1", or `\!2` for a second hairpin's end
        let k = msg[..at].rfind(": \\!")?;
        let nth = &msg[k + 4..at];
        let bar: String = msg[..k].rsplit(' ').next()?.to_string();
        let staff = msg[at + " closes no hairpin on ".len()..].trim();
        let cut = |s: &mut String| -> bool {
            let ends = staff_marks(s, &bar, staff, &["\\!"]);
            match ends.into_iter().find(|&k| mark_number(s, k) == nth) {
                Some(k) => {
                    // (with its number, and the space after it)
                    let end = k + 2 + nth.len();
                    let end = end + usize::from(s[end..].starts_with(' '));
                    s.replace_range(k..end, "");
                    true
                }
                None => false,
            }
        };
        return (cut(text) || cut(done))
            .then(|| format!("a hairpin's end with no start (bar {bar})"));
    }
    if msg.contains("a slur ends that never began") {
        let (d, a, b) = named(done, text)?;
        let s = if d { &mut *done } else { &mut *text };
        let k = *marks_in(&s[a..b], ')').first()?;
        s.replace_range(a + k..a + k + 1, "");
        return Some(format!(
            "a slur's end with no start (bar {})",
            num_after("bar ")?
        ));
    }
    if let Some(k) = msg.find("a slur in ") {
        let rest = &msg[k + "a slur in ".len()..];
        let (voice, rest) = rest.split_once(" from bar ")?;
        let bar: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
        let f = |l: &str| -> Option<String> {
            let k = *marks_in(l, '(').last()?;
            let mut l = l.to_string();
            l.replace_range(k..k + 1, "");
            Some(l)
        };
        return in_either(done, text, &bar, voice, &f)
            .then(|| format!("a slur with no end (bar {bar})"));
    }
    if let Some(k) = msg.find("a tie on ") {
        let rest = &msg[k + "a tie on ".len()..];
        let (pitch, rest) = rest.split_once(" in ")?;
        let (voice, rest) = rest.split_once(" from bar ")?;
        let bar: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
        let pitch = pitch.to_string();
        let f = move |l: &str| untie_in(l, Some(&pitch));
        return in_either(done, text, &bar, voice, &f)
            .then(|| format!("a tie that lands nowhere (bar {bar})"));
    }
    if let Some(from) = num_after("the tie from bar ") {
        let pitch = msg
            .split(" wants ")
            .nth(1)?
            .split(" next")
            .next()?
            .to_string();
        let voice = voice_of(&label_of(done, text)?);
        let f = move |l: &str| untie_in(l, Some(&pitch));
        return in_either(done, text, &from, &voice, &f)
            .then(|| format!("a tie to another note (bar {from})"));
    }
    if let Some(from) = num_after("a tie from bar ") {
        let voice = voice_of(&label_of(done, text)?);
        let f = |l: &str| untie_in(l, None);
        return in_either(done, text, &from, &voice, &f)
            .then(|| format!("a tie to a rest (bar {from})"));
    }
    None
}

/// The staves whose bar is lost with another's: a staff's notes beamed with its part's other
/// staff are read there (`cross_staff`), and when that staff's bar cannot be read, this one's
/// is not the rests left behind either.
fn lost_with_the_other_staff(
    voices: &BarVoices,
    evs: &[Vec<Ev>],
    names: &[String],
) -> BTreeSet<usize> {
    let mut lost = BTreeSet::new();
    for (i, v) in voices.iter().enumerate() {
        if v.is_ok() {
            continue;
        }
        let part = names[i].split('.').next().unwrap_or("");
        for n in evs[i].iter().filter_map(|e| e.on_staff) {
            let from = format!("{part}.{n}");
            lost.extend(names.iter().position(|name| *name == from));
        }
    }
    lost
}

use crate::ties::BarVoices;

/// Whether ledger lines from a staff's edge at `from`, going `dir` (1 down, -1 up), reach a
/// head: it is on the last of them or just past it.
fn ledgers_reach(pg: &Page, h: &Glyph, from: f64, dir: f64, sp: f64) -> bool {
    let mut k = 1;
    while pg.hlines.iter().any(|l| {
        (l.y - (from + dir * k as f64 * sp)).abs() < 0.15 * sp
            && l.x0 <= h.x0 + 0.3 * sp
            && l.x1 >= h.x1 - 0.3 * sp
            && l.x1 - l.x0 < 4.0 * sp
    }) {
        k += 1;
    }
    (h.y - (from + dir * (k - 1) as f64 * sp)) * dir < 0.75 * sp
}

/// Notes over a system's first staff that are the system above's: low notes of its last staff
/// (at `ceiling`), on ledger lines hanging from it that do not reach this staff. They are left
/// out with their dots and accidentals.
fn above_system(pg: &Page, staff: &Staff, ceiling: f64, glyphs: &mut Vec<Glyph>) {
    let sp = staff.sp();
    let top = staff.top();
    if ceiling <= 0.0 {
        return;
    }
    let theirs: Vec<Glyph> = glyphs
        .iter()
        .filter(|h| {
            smufl::head(h.code).is_some()
                && h.y < top - 0.6 * sp
                && h.y > ceiling + 0.6 * sp
                && ledgers_reach(pg, h, ceiling, 1.0, sp)
                && !ledgers_reach(pg, h, top, -1.0, sp)
        })
        .copied()
        .collect();
    glyphs.retain(|g| {
        !theirs.iter().any(|h| {
            let off = if g.code == smufl::DOT { 0.7 } else { 0.3 };
            (g.y - h.y).abs() < off * sp
                && g.x0 > h.x0 - 4.0 * sp
                && g.x0 < h.x1 + 2.0 * sp
                && (g.x0 == h.x0 && g.code == h.code
                    || smufl::accidental(g.code).is_some()
                    || g.code == smufl::DOT)
        })
    });
}

/// A staff of printed rests alone (a half rest in a short bar): what they hold, its longest
/// voice's; none where a rest stands for the whole bar or time is unprinted.
fn rests_held(vs: &[Vec<Ev>]) -> Option<Q> {
    let printed = |e: &Ev| matches!(e.rest, crate::staff::Rest::Printed(_));
    (!vs.is_empty() && vs.iter().flatten().all(printed))
        .then(|| {
            vs.iter()
                .map(|v| v.iter().map(|e| e.takes()).sum::<Q>())
                .max()
        })
        .flatten()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::page::{HLine, Letter};

    fn staff(top: f64) -> Staff {
        Staff {
            lines: [top, top + 1.0, top + 2.0, top + 3.0, top + 4.0],
            left: 0.0,
            right: 100.0,
            breaks: Vec::new(),
        }
    }

    #[test]
    fn a_short_flat_tie_that_reaches_no_head_leaves_its_note_to_ring() {
        let head = |x: f64, y: f64| Glyph {
            code: 0xE0A4,
            x0: x,
            x1: x + 1.2,
            y,
            size: 4.0,
        };
        let note = Ev::new(vec![head(10.0, 20.0)], None, Some(true));
        let nothing = |_: &Glyph| false;
        // two spaces long from the head's middle, 0.73 under it and 0.54 deep
        let curve = (10.6, 12.6, 20.73, 21.27);
        assert!(rings_on(curve, &note, &nothing, 1.0));
        // one that reaches a head at its height is a tie to it; a longer one, or one that
        // rises, is a slur; a small note's is its slur to its note
        assert!(!rings_on(curve, &note, &|_| true, 1.0));
        assert!(!rings_on((10.6, 14.0, 20.73, 21.27), &note, &nothing, 1.0));
        assert!(!rings_on((10.6, 12.6, 19.9, 21.27), &note, &nothing, 1.0));
        let mut small = note.clone();
        small.grace = Some(false);
        assert!(!rings_on(curve, &small, &nothing, 1.0));
        // where the curve ends: just before a head, or over its left part
        assert!(ends_at(12.6, &head(12.9, 20.0), 1.0) && !ends_at(12.6, &head(14.5, 20.0), 1.0));
    }

    #[test]
    fn a_ties_curve_ends_by_its_heads_and_a_slurs_stands_off_them() {
        // a head 1.2 wide at x 10, y 20 (a staff space of 1)
        let head = Glyph {
            code: 0xE0A4,
            x0: 10.0,
            x1: 11.2,
            y: 20.0,
            size: 4.0,
        };
        // a tie over the head: from its middle, 0.73 above; one inside a chord: from just
        // after the head, at its height
        assert!(curve_ends_by((10.6, 18.3, 19.27), &head, 1.0));
        assert!(curve_ends_by((11.4, 19.9, 20.6), &head, 1.0));
        // a slur stands 0.9 off; a curve that starts by the next note is not this head's; one
        // drawn through the head is no tie
        assert!(!curve_ends_by((10.6, 17.5, 19.1), &head, 1.0));
        assert!(!curve_ends_by((12.4, 18.3, 19.27), &head, 1.0));
        assert!(!curve_ends_by((10.6, 18.7, 19.98), &head, 1.0));
    }

    #[test]
    fn a_slurs_end_is_by_the_note_whose_middle_or_stem_it_stands_at() {
        // two notes set close (sixteenths), both stemmed up, the stem at the head's right edge
        let note = |x: f64, stem: Option<crate::page::VLine>, up: Option<bool>| {
            let head = Glyph {
                code: 0xE0A4,
                x0: x,
                x1: x + 1.2,
                y: 20.0,
                size: 4.0,
            };
            Ev::new(vec![head], stem, up)
        };
        let stem = |x: f64| {
            Some(crate::page::VLine {
                x,
                y0: 16.5,
                y1: 20.0,
                w: 0.1,
            })
        };
        let first = note(10.0, stem(11.2), Some(true));
        let second = note(11.8, stem(13.0), Some(true));
        // a slur over them that starts just past the first's stem is nearer the first
        let (a, b) = (
            slur_end_beside(&first, 11.3, true),
            slur_end_beside(&second, 11.3, true),
        );
        assert!((a - 0.1).abs() < 1e-9 && (b - 1.1).abs() < 1e-9 && a < b);
        // between the middle (10.6) and the stem: right at the note
        assert_eq!(slur_end_beside(&first, 10.9, true), 0.0);
        // a slur under an up stem has only the middle to stand at
        assert!((slur_end_beside(&first, 11.2, false) - 0.6).abs() < 1e-9);
        // a note with no stem: the middle only
        let bare = note(10.0, None, None);
        assert!((slur_end_beside(&bare, 11.2, true) - 0.6).abs() < 1e-9);
        assert_eq!(slur_end_beside(&bare, 10.6, false), 0.0);
    }

    #[test]
    fn of_two_voices_notes_a_slurs_end_takes_the_one_it_is_nearer_in_height() {
        let head = |y: f64| Glyph {
            code: 0xE0A4,
            x0: 10.0,
            x1: 11.2,
            y,
            size: 4.0,
        };
        let stem = |y0: f64, y1: f64| {
            Some(crate::page::VLine {
                x: 11.2,
                y0,
                y1,
                w: 0.1,
            })
        };
        let up = Ev::new(vec![head(20.0)], stem(16.5, 20.0), Some(true));
        let down = Ev::new(vec![head(22.0)], stem(22.0, 25.5), Some(false));
        // over: the end at 16.0 meets the up-stem note's stem end, 0.5 off, not the other's head
        let (a, b) = (
            slur_end_outside(&up, 16.0, true),
            slur_end_outside(&down, 16.0, true),
        );
        assert!((a - 0.5).abs() < 1e-9 && (b - 6.0).abs() < 1e-9);
        // under: the end at 26.0 meets the down-stem note's stem end
        let (a, b) = (
            slur_end_outside(&down, 26.0, false),
            slur_end_outside(&up, 26.0, false),
        );
        assert!((a - 0.5).abs() < 1e-9 && (b - 6.0).abs() < 1e-9);
    }

    #[test]
    fn a_ties_head_is_on_the_curves_own_side() {
        let head = |y: f64| Glyph {
            code: 0xE0A4,
            x0: 10.0,
            x1: 11.2,
            y,
            size: 4.0,
        };
        // a curve that arches up stands over its head: one above its end is across it
        let over = crate::page::Curve {
            x0: 10.0,
            y0: 17.0,
            x1: 20.0,
            y1: 18.0,
            ya: 18.0,
            yb: 18.0,
        };
        assert!(over.over());
        assert!(!across_the_curve(&over, &head(18.7), 1.0));
        assert!(across_the_curve(&over, &head(17.0), 1.0));
        // one that hangs stands under its head
        let hung = crate::page::Curve {
            x0: 10.0,
            y0: 22.0,
            x1: 20.0,
            y1: 23.0,
            ya: 22.0,
            yb: 22.0,
        };
        assert!(!hung.over());
        assert!(!across_the_curve(&hung, &head(21.3), 1.0));
        assert!(across_the_curve(&hung, &head(23.0), 1.0));
    }

    fn rect(x0: f64, y0: f64, x1: f64, y1: f64) -> Vec<(f64, f64)> {
        vec![(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    }

    #[test]
    fn a_slur_or_tie_that_pairs_with_nothing_is_taken_out() {
        let mut done = "title: t".to_string();
        // a slur's end with no start: the line the error names (the text's lines follow the
        // text before)
        let mut text = "bar 1\nP: c4/4 d4/4) e4/2\n".to_string();
        let what = unpair(
            &mut done,
            &mut text,
            "bar 1, line 3: a slur ends that never began",
        );
        assert!(what.is_some());
        assert_eq!(text, "bar 1\nP: c4/4 d4/4 e4/2\n");
        // a slur with no end: the last start in the voice's line of its bar
        let mut text = "bar 2\nP.1: c4/4( d4/4( e4/2)\nP.1/2: c4/1\n".to_string();
        unpair(
            &mut done,
            &mut text,
            "a slur in P.1/1 from bar 2 never ends",
        )
        .unwrap();
        assert_eq!(text, "bar 2\nP.1: c4/4( d4/4 e4/2)\nP.1/2: c4/1\n");
        // a chord's tie on one pitch: the others keep theirs
        let mut text = "bar 3\nP.1: r/2 <a3 cs4>/2~\n".to_string();
        unpair(
            &mut done,
            &mut text,
            "a tie on a3 in P.1/1 from bar 3 never lands",
        )
        .unwrap();
        assert_eq!(text, "bar 3\nP.1: r/2 <a3 cs4~>/2\n");
        // an accent after the length is no chord's end
        let mut text = "bar 4\nP.1/2: gs4/2-> a4!/2~->\n".to_string();
        unpair(
            &mut done,
            &mut text,
            "a tie on a4 in P.1/2 from bar 4 never lands",
        )
        .unwrap();
        assert_eq!(text, "bar 4\nP.1/2: gs4/2-> a4!/2->\n");
        // a tie into another voice, from the system before
        let mut before = "bar 5\nP: <c4 e4~>/1\n".to_string();
        let mut text = "bar 6 system\nP: d4/1\n".to_string();
        let msg = "bar 6, line 5: the tie from bar 5 wants e4 next, and this note is d4";
        unpair(&mut before, &mut text, msg).unwrap();
        assert_eq!(before, "bar 5\nP: <c4 e4>/1\n");
        // a hairpin opened over one still open: the first is closed where the second opens
        let mut text = "bar 7\nP.1: \\< c4/2 \\> d4/2\n".to_string();
        let msg = "bar 7: a hairpin opens on P.1 while one from bar 7 is open (close it with \\!)";
        unpair(&mut done, &mut text, msg).unwrap();
        assert_eq!(text, "bar 7\nP.1: \\< c4/2 \\! \\> d4/2\n");
        let mut text = "bar 8\nP.1: c4/2 \\! d4/2\n".to_string();
        unpair(&mut done, &mut text, "bar 8: \\! closes no hairpin on P.1").unwrap();
        assert_eq!(text, "bar 8\nP.1: c4/2 d4/2\n");
        // what it cannot place it leaves
        let mut text = "bar 9\nP: c4/1\n".to_string();
        assert!(unpair(
            &mut done,
            &mut text,
            "a slur in Q.1/1 from bar 9 never ends"
        )
        .is_none());
    }

    #[test]
    fn a_system_set_close_over_the_next_ends_its_band_halfway() {
        // staves at 10 and 24 (a space apart): the first's band would reach 6 under its foot (20),
        // past the next one's top; it stops halfway (19)
        let line = |y: f64| crate::page::HLine {
            x0: 0.0,
            x1: 90.0,
            y,
            w: 0.1,
        };
        let pg = Page {
            width: 100.0,
            hlines: [10.0, 24.0]
                .iter()
                .flat_map(|&t| (0..5).map(move |k| line(t + k as f64)))
                .collect(),
            ..Page::default()
        };
        assert_eq!(band_floor(&pg, &staff(10.0), 1.0), 19.0);
        // alone on its page: six spaces
        let alone = Page {
            hlines: pg.hlines[..5].to_vec(),
            ..pg.clone()
        };
        assert_eq!(band_floor(&alone, &staff(10.0), 1.0), 20.0);
    }

    #[test]
    fn a_page_with_thick_stems_parts_barlines_by_them() {
        let v = |w: f64, len: f64| crate::page::VLine {
            x: 0.0,
            y0: 0.0,
            y1: len,
            w,
        };
        // stems 0.14 spaces wide, barlines 0.16: the stems are the commonest stem-long lines
        let mut lines: Vec<_> = (0..20).map(|_| v(0.7, 17.0)).collect();
        lines.extend((0..6).map(|_| v(0.8, 20.0)));
        let pg = Page {
            vlines: lines,
            ..Page::default()
        };
        assert!((pg.barline_width(5.0) - 0.75).abs() < 1e-9);
        // thin stems: a thirteenth of a space
        let pg = Page {
            vlines: (0..20).map(|_| v(0.4, 17.0)).collect(),
            ..Page::default()
        };
        assert!((pg.barline_width(5.0) - 0.65).abs() < 1e-9);
    }

    #[test]
    fn a_bar_the_compiler_will_not_have_is_left_as_a_rest() {
        let mut text =
            "bar 4\nV: c5/4 d5 e5\nV lyrics: la la la\nP.1: c4/1\nP.1/2: e3/2 g3\nP.2: c3/1\nbar 5\nP.1: d4/1\n"
                .to_string();
        let msg = "bar 4 (line 9): P.1/2 lasts 3 quarter(s), the bar 4 quarter(s) (4/4)";
        let u = blank_bar(&mut text, msg).unwrap();
        assert_eq!((u.bar, u.staff.as_str()), (4, "P.1"));
        assert_eq!(
            text,
            "bar 4\nV: c5/4 d5 e5\nV lyrics: la la la\nP.1: R\nP.2: c3/1\nbar 5\nP.1: d4/1\n"
        );
        // a part of one staff, its words with it
        let msg = "bar 4: V.1/1 lasts 3 quarter(s), other voices 4 quarter(s)";
        let u = blank_bar(&mut text, msg).unwrap();
        assert_eq!((u.bar, u.staff.as_str()), (4, "V"));
        assert!(text.starts_with("bar 4\nV: R\nP.1: R\n"));
        assert!(blank_bar(&mut text, "bar 9: a slur ends that never began").is_none());
    }

    #[test]
    fn a_line_the_compiler_will_not_have_and_names_no_bar_for_is_left_as_a_rest() {
        let done = "title x\nbar 3\nP.1: c4/1";
        let mut text = "bar 4\nP.1: c4/1\nP.2: c3/2-trem1= s/2\nbar 5\nP.1: d4/1\n".to_string();
        let msg = "line 6: P.2: c3/2-trem1= s/2: a tremolo's second note is a note, not a rest";
        let u = blank_line(done, &mut text, msg).unwrap();
        assert_eq!((u.bar, u.staff.as_str()), (4, "P.2"));
        assert_eq!(text, "bar 4\nP.1: c4/1\nP.2: R\nbar 5\nP.1: d4/1\n");
        // (a line of the text before is not this system's to rest)
        assert!(blank_line(done, &mut text, "line 3: P.1: c4/1: no").is_none());
    }

    #[test]
    fn a_bar_of_rests_alone_that_do_not_add_up_is_a_bar_s_rest() {
        let rest = |x: f64| {
            let mut e = Ev::spacer(Q::new(1, 2), x);
            e.rest = crate::staff::Rest::Printed(Glyph {
                code: 0xE4E6,
                x0: x,
                x1: x + 1.0,
                y: 0.0,
                size: 4.0,
            });
            e
        };
        let evs = vec![rest(0.0), rest(12.0)];
        let read = rests_only(&evs, Err("no".to_string()), Q::int(3), 0.0).unwrap();
        assert_eq!((read.len(), read[0].len()), (1, 1));
        assert_eq!(read[0][0].rest, crate::staff::Rest::Bar);
        // (not a bar with a note in it, nor one with nothing at all)
        let mut with = evs.clone();
        with.push(Ev::new(
            vec![Glyph {
                code: 0xE0A4,
                x0: 6.0,
                x1: 7.2,
                y: 0.0,
                size: 4.0,
            }],
            None,
            Some(true),
        ));
        assert!(rests_only(&with, Err("no".to_string()), Q::int(3), 0.0).is_err());
        assert!(rests_only(&[], Err("no".to_string()), Q::int(3), 0.0).is_err());
    }

    #[test]
    fn a_staff_whose_notes_went_to_one_that_cannot_be_read_is_not_read_either() {
        let names = ["V".to_string(), "P.1".to_string(), "P.2".to_string()];
        // the upper staff's note was read on the lower (beamed with its notes), which fails
        let mut moved = Ev::spacer(Q::ONE, 5.0);
        moved.on_staff = Some(1);
        let evs = vec![Vec::new(), vec![Ev::spacer(Q::ONE, 5.0)], vec![moved]];
        let voices: BarVoices = vec![Ok(Vec::new()), Ok(Vec::new()), Err("no".into())];
        let lost = lost_with_the_other_staff(&voices, &evs, &names);
        assert_eq!(lost.into_iter().collect::<Vec<_>>(), [1]);
        // read, it takes nothing with it
        let voices: BarVoices = vec![Ok(Vec::new()), Ok(Vec::new()), Ok(Vec::new())];
        assert!(lost_with_the_other_staff(&voices, &evs, &names).is_empty());
    }

    #[test]
    fn notes_after_a_system_s_last_barline_are_a_bar_that_ends_with_the_staves() {
        let g = |code: u32, x0: f64| Glyph {
            code,
            x0,
            x1: x0 + 1.2,
            y: 22.0,
            size: 4.0,
        };
        // barlines at 40 and 70, the staves end at 100: a note at 80 is in a bar with no
        // barline of its own
        let groups = vec![vec![40.0], vec![70.0]];
        let open = vec![vec![g(0xE0A4, 20.0), g(0xE0A4, 50.0), g(0xE0A4, 80.0)]];
        assert_eq!(open_end(&open, &groups, 100.0, 1.0), Some(100.0));
        // the last barline at the staves' end, or only a clef after it: no bar more
        let closed = vec![vec![g(0xE0A4, 20.0), g(0xE0A4, 50.0), g(0xE050, 72.0)]];
        assert_eq!(open_end(&closed, &groups, 100.0, 1.0), None);
        let groups = vec![vec![40.0], vec![99.5, 100.0]];
        assert_eq!(open_end(&open, &groups, 100.0, 1.0), None);
    }

    #[test]
    fn a_staff_opens_in_the_last_clef_before_its_first_note() {
        let g = |code: u32, x0: f64, y: f64| Glyph {
            code,
            x0,
            x1: x0 + 2.0,
            y,
            size: 4.0,
        };
        // the staff's lines at 20 to 24: a bass clef on its fourth line, then a treble clef on
        // its second, both before the first note at 12; a clef after it is a change inside
        let st = staff(20.0);
        let gs = [
            g(0xE062, 1.0, 21.0),
            g(0xE050, 6.0, 23.0),
            g(0xE0A4, 12.0, 22.0),
            g(0xE062, 30.0, 21.0),
        ];
        assert_eq!(opening_clef(&gs, &st, 12.0), Some("treble"));
        assert_eq!(opening_clef(&gs[..1], &st, 12.0), Some("bass"));
        assert_eq!(opening_clef(&gs[2..], &st, 12.0), None);
        // (the signature between the two is set for the first)
        let both = clefs_before(&gs, &st, 12.0);
        assert_eq!((both[0].1, both[1].1, both.len()), ("bass", "treble", 2));
        // a C clef is the clef of the line it is set on
        assert_eq!(clef_of(&g(0xE05C, 1.0, 22.0), &st), Some("alto"));
        assert_eq!(clef_of(&g(0xE05C, 1.0, 21.0), &st), Some("tenor"));
        assert_eq!(clef_of(&g(0xE05C, 1.0, 24.0), &st), Some("soprano"));
    }

    #[test]
    fn a_bar_left_as_a_rest_keeps_the_ottava_lines_that_start_or_end_in_it() {
        let kept = |t: &str| ottava_marks_kept(t.split(' ')).join(" ");
        assert_eq!(kept("c4/4 \\loco d4/2."), "\\loco");
        assert_eq!(kept("\\loco c4/2 \\8va d4/2"), "\\loco \\8va");
        // one that starts and ends in the bar is over nothing now
        assert_eq!(kept("c4/4 \\8va d4/4 \\loco e4/2"), "");
        assert_eq!(kept("\\p c4/1 ^\"a\""), "");
        let mut text = "bar 4\nP.1: c4/2 \\loco d4/4\nP.1/2: e3/2 g3\nP.2: c3/1\n".to_string();
        let msg = "bar 4 (line 9): P.1/1 lasts 3 quarter(s), the bar 4 quarter(s) (4/4)";
        assert!(blank_bar(&mut text, msg).is_some());
        assert_eq!(text, "bar 4\nP.1: \\loco R\nP.2: c3/1\n");
    }

    #[test]
    fn the_bars_under_ottava_lines_left_out_are_left_as_rests() {
        // the line from bar 1 never ends: its mark goes, and the bars it was over are not read
        let mut done =
            "bar 1\nV: c5/1\nP.1: c5/2 \\8va d5/2\nP.2: c3/1\nbar 2\nV: c5/1\nP.1: e5/1\nP.2: c3/1\n"
                .to_string();
        let mut text = "bar 3\nV: c5/1\nP.1: \\8va c5/1\nP.2: c3/1\n".to_string();
        let msg =
            "bar 3: an ottava opens on P.1 while the one from bar 1 is open (close it with \\loco)";
        let mut lost = Vec::new();
        assert!(without_lines_or_bars(&mut done, &mut text, msg, &mut lost).is_some());
        assert_eq!(text, "bar 3\nV: c5/1\nP.1: R\nP.2: c3/1\n");
        assert_eq!(lost.len(), 1);
        assert_eq!((lost[0].bar, lost[0].staff.as_str()), (3, "P.1"));
        let msg = "an ottava on P.1 from bar 1 is never closed (\\loco)";
        assert!(without_lines_or_bars(&mut done, &mut text, msg, &mut lost).is_some());
        assert_eq!(
            done,
            "bar 1\nV: c5/1\nP.1: R\nP.2: c3/1\nbar 2\nV: c5/1\nP.1: R\nP.2: c3/1\n"
        );
        assert_eq!(lost.len(), 3);
        // a line that only ends here began in the text before: every bar up to its end
        let text = "bar 7\nP.1: c5/1\nP.2: c3/1\nbar 8\nP.1: c5/2 \\loco d5/2\nP.2: \\8vb c3/2 \\loco d3\nbar 9\nP.1: c5/1\n";
        let under = bars_under_ottavas(text, None);
        let pairs: Vec<(&str, &str)> = under
            .iter()
            .map(|(b, s)| (b.as_str(), s.as_str()))
            .collect();
        assert_eq!(pairs, [("7", "P.1"), ("8", "P.1"), ("8", "P.2")]);
        // hairpins left out take no bars with them
        let mut done = "bar 1\nP.1: \\< c4/1\n".to_string();
        let mut text = "bar 2\nP.1: c4/2 \\> d4/2 \\!\n".to_string();
        let msg = "bar 2: a hairpin opens on P.1 while one from bar 1 is open (close it with \\!)";
        let mut lost = Vec::new();
        assert!(without_lines_or_bars(&mut done, &mut text, msg, &mut lost).is_some());
        assert!(lost.is_empty());
        assert_eq!(text, "bar 2\nP.1: c4/2 d4/2\n");
    }

    #[test]
    fn a_tie_after_a_printed_accidental_s_mark_is_taken_out_too() {
        let line = "P.2/2: cs4/4 \\sf <bf2!~ f3!~ d4>/8";
        assert_eq!(
            untie_in(line, Some("bf2")).as_deref(),
            Some("P.2/2: cs4/4 \\sf <bf2! f3!~ d4>/8")
        );
        // none on that pitch: nothing to take out
        assert_eq!(untie_in(line, Some("d4")), None);
    }

    #[test]
    fn a_bar_whose_tie_the_format_cannot_carry_is_left_as_a_rest() {
        // a tie from a staff's second voice that lands in no voice: its bar, in the text before
        let mut done = "bar 63\nP.1: c5/1\nP.2: c3/1\nP.2/2: e3/2 g3~\n".to_string();
        let mut text = "bar 64\nP.1: c5/1\nP.2: <c3 g3>/1\n".to_string();
        let msg = "a tie on g3 in P.2/2 from bar 63 never lands";
        let lost = blank_named(&mut done, &mut text, msg).unwrap();
        assert_eq!(done, "bar 63\nP.1: c5/1\nP.2: R\n");
        assert_eq!(text, "bar 64\nP.1: c5/1\nP.2: <c3 g3>/1\n");
        assert_eq!(lost.len(), 1);
        assert_eq!((lost[0].bar, lost[0].staff.as_str()), (63, "P.2"));
        // already a rest: nothing more to leave out
        assert!(blank_named(&mut done, &mut text, msg).is_none());
        // a message that names a bar and no staff: every staff of the bar
        let lost = blank_named(
            &mut done,
            &mut text,
            "bar 64: internal: a mark out of place",
        )
        .unwrap();
        assert_eq!(text, "bar 64\nP.1: R\nP.2: R\n");
        assert_eq!(lost.len(), 2);
        // one that names no bar: nothing
        assert!(blank_named(&mut done, &mut text, "internal: a mark out of place").is_none());
    }

    #[test]
    fn a_numbered_hairpin_is_mended_whole() {
        // an end with no start goes with its number
        let mut done = String::new();
        let mut text = "bar 3\nP.1: c5/2 \\!2 d5/2\n".to_string();
        let msg = "bar 3: \\!2 closes no hairpin on P.1";
        assert!(unpair(&mut done, &mut text, msg).is_some());
        assert_eq!(text, "bar 3\nP.1: c5/2 d5/2\n");
        // (the plain one's end is not the numbered one's)
        let mut text = "bar 3\nP.1: \\< c5/2 \\! \\!2 d5/2\n".to_string();
        let msg = "bar 3: \\!2 closes no hairpin on P.1";
        assert!(unpair(&mut done, &mut text, msg).is_some());
        assert_eq!(text, "bar 3\nP.1: \\< c5/2 \\! d5/2\n");
        // and one opened over another of its number is closed by that number first
        let mut text = "bar 3\nP.1: \\< \\<2 c5/2 \\<2 d5/2 \\!2 \\!\n".to_string();
        let msg = "bar 3: a hairpin opens on P.1 while one from bar 3 is open (close it with \\!2)";
        assert!(unpair(&mut done, &mut text, msg).is_some());
        assert_eq!(text, "bar 3\nP.1: \\< \\<2 c5/2 \\!2 \\<2 d5/2 \\!2 \\!\n");
    }

    #[test]
    fn hairpins_that_pair_with_nothing_are_left_out_of_their_system() {
        let mut done = "bar 1\nP.1: \\< c4/1\n".to_string();
        let mut text = "bar 2\nP.1: c4/2 \\> d4/2 \\!\nP.2: ^\"a \\< b\" c3/1\n".to_string();
        let msg = "bar 2: a hairpin opens on P.1 while one from bar 1 is open (close it with \\!)";
        assert_eq!(
            without_lines(&mut done, &mut text, msg),
            Some("its hairpins")
        );
        // (words are left as they are)
        assert_eq!(text, "bar 2\nP.1: c4/2 d4/2\nP.2: ^\"a \\< b\" c3/1\n");
        // none in this system: from the bar named, in the text before
        let msg = "a hairpin on P.1 from bar 1 is never closed (\\!)";
        assert_eq!(
            without_lines(&mut done, &mut text, msg),
            Some("its hairpins")
        );
        assert_eq!(done, "bar 1\nP.1: c4/1\n");
        assert!(without_lines(&mut done, &mut text, msg).is_none());
        assert!(without_lines(&mut done, &mut text, "bar 2: a slur ends").is_none());
    }

    #[test]
    fn a_multi_bar_rest_is_a_thick_bar_on_the_middle_line() {
        let pg = Page {
            polys: vec![
                rect(20.0, 11.5, 40.0, 12.5), // on the middle line: a multi-bar rest
                rect(50.0, 9.5, 60.0, 10.5),  // on the top line
                rect(62.0, 11.6, 64.0, 12.4), // too short: a half or whole rest
                vec![(70.0, 11.5), (80.0, 12.0), (70.0, 12.5)], // no rectangle
            ],
            ..Page::default()
        };
        assert_eq!(multi_rests(&pg, &staff(10.0), 1.0), vec![(20.0, 40.0)]);
        // or it is one thick line; a staff's own middle line is thin
        let line = |w: f64| HLine {
            x0: 20.0,
            x1: 40.0,
            y: 12.0,
            w,
        };
        let pg = Page {
            hlines: vec![line(0.2), line(1.0)],
            ..Page::default()
        };
        assert_eq!(multi_rests(&pg, &staff(10.0), 1.0), vec![(20.0, 40.0)]);
        // a beam is thinner and stands off the middle line
        let pg = Page {
            polys: vec![rect(20.0, 4.0, 40.0, 4.5)],
            ..Page::default()
        };
        assert!(multi_rests(&pg, &staff(10.0), 1.0).is_empty());
    }

    #[test]
    fn a_multi_bar_rest_s_count_is_the_number_centred_on_it_in_any_font() {
        let glyph = |code: u32, x0: f64, y: f64| Glyph {
            code,
            x0,
            x1: x0 + 1.5,
            y,
            size: 4.0,
        };
        let letter = |ch: char, x0: f64, base: f64| Letter {
            ch,
            x0,
            x1: x0 + 1.5,
            base,
            size: 4.0,
            run: 0,
        };
        // the staff from 10 to 14, its rest from 20 to 40
        let count = |glyphs: Vec<Glyph>, letters: Vec<Letter>| {
            let pg = Page {
                glyphs,
                letters,
                ..Page::default()
            };
            rest_count(&pg, &[staff(10.0)], (20.0, 40.0), 1.0)
        };
        // a time signature's digit, a tuplet's, a symbol font's; and letters'
        for code in [0xE083, 0xE883, 0xF033] {
            assert_eq!(count(vec![glyph(code, 29.2, 8.0)], vec![]), Some(3));
        }
        let twelve = vec![letter('1', 28.5, 9.0), letter('2', 30.0, 9.0)];
        assert_eq!(count(vec![], twelve.clone()), Some(12));
        // under the staff, where none is over it
        assert_eq!(count(vec![], vec![letter('7', 29.2, 17.0)]), Some(7));
        let both = vec![letter('7', 29.2, 17.0), letter('4', 29.2, 9.0)];
        assert_eq!(count(vec![], both), Some(4));
        // not the bar's number at its left, a tempo's off its middle, one of the system above
        let others = vec![
            letter('5', 20.5, 8.5),
            letter('9', 33.0, 7.0),
            letter('0', 34.5, 7.0),
            letter('8', 29.2, 2.0),
        ];
        assert_eq!(count(vec![], others.clone()), None);
        assert_eq!(count(vec![], [others, twelve].concat()), Some(12));
    }

    #[test]
    fn an_old_style_multi_bar_rest_is_rests_alone_in_their_bar() {
        let g = |code: u32, x0: f64| Glyph {
            code,
            x0,
            x1: x0 + 1.0,
            y: 12.0,
            size: 4.0,
        };
        let (four, two, one) = (0xE4E1, 0xE4E2, 0xE4E3);
        let gs = [g(four, 20.0), g(two, 22.0), g(one, 24.0), g(0xE087, 22.0)];
        assert_eq!(old_style_rest(&gs, (10.0, 40.0)), Some(((20.0, 25.0), 7)));
        // a bar's rest is one bar; and rests among notes are the bar's own
        assert_eq!(old_style_rest(&[g(one, 20.0)], (10.0, 40.0)), None);
        assert_eq!(old_style_rest(&[g(two, 20.0), g(0xE0A4, 24.0)], (10.0, 40.0)), None);
        assert_eq!(old_style_rest(&gs, (30.0, 40.0)), None);
    }

    #[test]
    fn a_multi_bar_rest_writes_its_bars() {
        let mut rest = Ev::spacer(Q::int(4), 20.0);
        rest.rest = crate::staff::Rest::Bar;
        let bar = BarRead {
            number: 3,
            pickup: false,
            short: false,
            free: false,
            time: (4, 4),
            times: vec![(4, 4)],
            time_sign: None,
            time_signs: vec![None],
            keys: vec![Some(0)],
            key_changes: vec![None],
            end: Some("double"),
            start_before: None,
            staves: vec![(vec!["P: R".to_string()], vec![rest])],
            left: 0.0,
            right: 100.0,
            jumps: Vec::new(),
            ending: None,
            tempo: None,
            rests: 3,
        };
        let sys = SystemRead {
            fifths: 0,
            bar_keys: Vec::new(),
            keys_out: Vec::new(),
            key_said: 0,
            own_keys: vec![None],
            reprints: false,
            time: (4, 4),
            time_sign: None,
            prev_time: (4, 4),
            times_before: vec![(4, 4)],
            every_staff_times: false,
            names: vec!["P".to_string()],
            clefs: vec!["treble"],
            clef_changes: vec![None],
            end_clefs: vec!["treble"],
            notices: Vec::new(),
            last_bar: 5,
            ends_with_start: None,
            slurs_out: BTreeMap::new(),
            slur_stems: BTreeMap::new(),
            slurs_in_left: BTreeMap::new(),
            ties_out: BTreeMap::new(),
            tied_over: BTreeMap::new(),
            opens_with: None,
            bars: vec![bar],
        };
        assert_eq!(
            sys.text(&BTreeMap::new()),
            "bar 3 system\nP: R\n\nbar 4\nP: R\n\nbar 5\nbarline double\nP: R\n"
        );
    }

    #[test]
    fn a_doubted_staff_s_bars_are_left_where_it_sounds() {
        // a voice the page does not tell from another: its bars with notes are left as rests,
        // a bar it rests through is kept (both voices rest there), and so is the piano's
        let mut note = Ev::spacer(Q::int(4), 20.0);
        note.heads.push(glyph(0xE0A2, 19.0, 21.0, 5.0));
        let rest = Ev::spacer(Q::int(4), 20.0);
        let bar = |number: i64, v: Ev| BarRead {
            number,
            pickup: false,
            short: false,
            free: false,
            time: (4, 4),
            times: vec![(4, 4); 2],
            time_sign: None,
            time_signs: vec![None; 2],
            keys: vec![Some(0); 2],
            key_changes: vec![None; 2],
            end: None,
            start_before: None,
            staves: vec![
                (vec!["V: c5/1".to_string()], vec![v]),
                (vec!["P.1: c5/1".to_string()], vec![note.clone()]),
            ],
            left: 0.0,
            right: 100.0,
            jumps: Vec::new(),
            ending: None,
            tempo: None,
            rests: 1,
        };
        let mut sys = SystemRead {
            fifths: 0,
            bar_keys: Vec::new(),
            keys_out: Vec::new(),
            key_said: 0,
            own_keys: vec![None; 2],
            reprints: false,
            time: (4, 4),
            time_sign: None,
            prev_time: (4, 4),
            times_before: vec![(4, 4); 2],
            every_staff_times: false,
            names: ["V", "P.1"].map(String::from).to_vec(),
            clefs: vec!["treble"; 2],
            clef_changes: vec![None; 2],
            end_clefs: vec!["treble"; 2],
            notices: Vec::new(),
            last_bar: 3,
            ends_with_start: None,
            slurs_out: BTreeMap::from([("V".to_string(), 1)]),
            slur_stems: BTreeMap::new(),
            slurs_in_left: BTreeMap::new(),
            ties_out: BTreeMap::new(),
            tied_over: BTreeMap::new(),
            opens_with: None,
            bars: vec![bar(1, note.clone()), bar(2, rest.clone()), bar(3, rest)],
        };
        // bar 3's rest stands for notes that could not be read
        let unread = vec![Unread {
            bar: 3,
            staff: "V".to_string(),
            why: String::new(),
            place: None,
            beside: Vec::new(),
        }];
        assert_eq!(sys.leave_untold(&["V".to_string()], &unread), [1, 3]);
        assert_eq!(sys.bars[0].staves[0].0, ["V: R"]);
        assert_eq!(sys.bars[1].staves[0].0, ["V: c5/1"]);
        assert_eq!(sys.bars[0].staves[1].0, ["P.1: c5/1"]);
        assert!(sys.slurs_out.is_empty());
    }

    #[test]
    fn a_staff_in_its_own_time_says_so_and_again_after_the_scores() {
        // a piano in 6/8 under a voice that turns from 6/8 to 2/4 in the system's second bar
        let bar = |number: i64, time: (i64, i64)| BarRead {
            number,
            pickup: false,
            short: false,
            free: false,
            time,
            times: vec![time, (6, 8), (6, 8)],
            time_sign: None,
            time_signs: vec![None; 3],
            keys: vec![Some(0); 3],
            key_changes: vec![None; 3],
            end: None,
            start_before: None,
            staves: ["V: R", "P.1: R", "P.2: R"]
                .iter()
                .map(|l| (vec![l.to_string()], Vec::new()))
                .collect(),
            left: 0.0,
            right: 100.0,
            jumps: Vec::new(),
            ending: None,
            tempo: None,
            rests: 1,
        };
        let sys = SystemRead {
            fifths: 0,
            bar_keys: Vec::new(),
            keys_out: Vec::new(),
            key_said: 0,
            own_keys: vec![None; 3],
            reprints: false,
            time: (6, 8),
            time_sign: None,
            prev_time: (6, 8),
            times_before: vec![(6, 8); 3],
            every_staff_times: true,
            names: ["V", "P.1", "P.2"].map(String::from).to_vec(),
            clefs: vec!["treble"; 3],
            clef_changes: vec![None; 3],
            end_clefs: vec!["treble"; 3],
            notices: Vec::new(),
            last_bar: 3,
            ends_with_start: None,
            slurs_out: BTreeMap::new(),
            slur_stems: BTreeMap::new(),
            slurs_in_left: BTreeMap::new(),
            ties_out: BTreeMap::new(),
            tied_over: BTreeMap::new(),
            opens_with: None,
            bars: vec![bar(1, (6, 8)), bar(2, (2, 4)), bar(3, (2, 4))],
        };
        let text = sys.text(&BTreeMap::new());
        assert_eq!(
            text,
            "bar 1 system\nV: R\nP.1: R\nP.2: R\n\nbar 2\ntime 2/4\ntime P 6/8\nV: R\nP.1: R\nP.2: R\n\n\
             bar 3\nV: R\nP.1: R\nP.2: R\n"
        );
        // and the compiler takes each staff's bars at their own length
        let head = "part V \"Voice\" voice\npart P \"Piano\" piano\n\nkey 0 major\ntime 6/8\n";
        let notes = text.replace("P 6/8\nV: R\nP.1: R", "P 6/8\nV: c5/2\nP.1: c5/2.");
        fm_transcribe::compile(&format!("{head}\n{notes}")).unwrap();
        // the systems after know what each staff is in
        let mut carry = Carry::default();
        sys.commit(&mut carry, &sys.names);
        assert_eq!(carry.time, (2, 4));
        assert_eq!(carry.staff_times["P.2"], (6, 8));
        assert!(carry.every_staff_times);
    }

    #[test]
    fn a_tie_the_next_system_does_not_take_up_is_taken_out() {
        let mut done = "bar 31\nP.1: c5/4 a4/2.~\nP.1/2: a4/8 c4/8~ c4/4 <a3 c4>/4\n".to_string();
        let all = format!("{done}\nbar 32 system\nP.1: f4/2 a4/8 g4/8 f4/4\n");
        let msg = "bar 32, line 6: the tie from bar 31 wants a4 next, and this note is f4";
        assert!(unties_last(&mut done, msg, 32, &all));
        assert_eq!(
            done,
            "bar 31\nP.1: c5/4 a4/2.\nP.1/2: a4/8 c4/8~ c4/4 <a3 c4>/4\n"
        );
        // a tie from further back is not the new system's to take out
        assert!(!unties_last(&mut done, msg, 33, &all));
    }

    fn glyph(code: u32, x0: f64, x1: f64, y: f64) -> Glyph {
        Glyph {
            code,
            x0,
            x1,
            y,
            size: 4.0,
        }
    }

    #[test]
    fn a_staffs_band_stops_halfway_to_the_system_beside() {
        // six spaces out, or halfway to the next system on the page when that is nearer
        assert_eq!(first_staff_floor(100.0, 1.0, 0.0), 94.0);
        assert_eq!(first_staff_floor(100.0, 1.0, 92.0), 96.0);
        assert_eq!(first_staff_floor(100.0, 1.0, 80.0), 94.0);
        assert_eq!(last_staff_ceiling(104.0, 1.0, 0.0), 110.0);
        assert_eq!(last_staff_ceiling(104.0, 1.0, 112.0), 108.0);
    }

    #[test]
    fn a_head_past_the_ledgers_toward_another_system_is_not_the_staffs() {
        // a staff's top line at 100: a head 4 spaces over it on ledger lines is its own, one
        // with none (the low note of the system above) is not
        let ledger = |y: f64| crate::page::HLine {
            x0: 9.5,
            x1: 12.0,
            y,
            w: 0.1,
        };
        let pg = Page {
            // set off the staff's spacing a little, as some programs draw them
            hlines: vec![ledger(98.8), ledger(97.8), ledger(96.8), ledger(95.8)],
            ..Page::default()
        };
        let high = glyph(0xE0A4, 10.0, 11.2, 95.9);
        assert!(!other_systems_head(&pg, &high, 100.0, -1.0, 1.0));
        let stray = glyph(0xE0A4, 20.0, 21.2, 95.9);
        assert!(other_systems_head(&pg, &stray, 100.0, -1.0, 1.0));
        // near the staff it is the staff's: its ledgers may be drawn some other way
        let near = glyph(0xE0A4, 20.0, 21.2, 98.0);
        assert!(!other_systems_head(&pg, &near, 100.0, -1.0, 1.0));
        // below a staff whose bottom line is at 104
        let low = glyph(0xE0A4, 20.0, 21.2, 109.0);
        assert!(other_systems_head(&pg, &low, 104.0, 1.0, 1.0));
    }

    #[test]
    fn two_dynamics_one_over_the_other_are_two_words() {
        // mf over mf, their letters sorted by place: m, m, f, f
        let gs = [
            glyph(0xE521, 10.0, 11.0, 50.0),
            glyph(0xE521, 10.1, 11.1, 40.0),
            glyph(0xE522, 11.0, 12.0, 50.0),
            glyph(0xE522, 11.1, 12.1, 40.0),
        ];
        let words = dynamic_words(gs.iter().collect(), 1.0);
        assert_eq!(words.len(), 2);
        assert!(words.iter().all(|w| w.len() == 2 && w[0].y == w[1].y));
        // apart, two words
        let gs = [
            glyph(0xE520, 10.0, 11.0, 50.0),
            glyph(0xE522, 13.0, 14.0, 50.0),
        ];
        assert_eq!(dynamic_words(gs.iter().collect(), 1.0).len(), 2);
    }

    #[test]
    fn a_closing_thick_line_alone_does_not_make_the_bars_wide() {
        // a system from 0 to 100, its first note at 10, a staff space 1
        assert!(bars_drawn_wide(&[40.0, 99.5], 0.0, 100.0, 10.0, 1.0));
        // its final barline's thick line, and nothing else wide: its bars are the thin lines
        assert!(!bars_drawn_wide(&[99.5], 0.0, 100.0, 10.0, 1.0));
        // an opening repeat sign, before the first note: the same
        assert!(!bars_drawn_wide(&[8.0, 99.5], 0.0, 100.0, 10.0, 1.0));
    }

    #[test]
    fn a_staff_alone_has_an_incipit_where_its_clef_is_not_said_before_the_break() {
        // a staff at 10 from 0 to 100, its lines broken from 20 to 27, a treble clef at 30
        let g = |code: u32, x: f64, y: f64| Glyph {
            code,
            x0: x,
            x1: x + 1.2,
            y,
            size: 4.0,
        };
        let mut st = [staff(10.0)];
        st[0].breaks = vec![(20.0, 27.0)];
        let end = |gs: Vec<Glyph>| prefatory_end(&Page::default(), &[gs], &st, 0.0, 100.0);
        let (clef, head) = (|x: f64| g(0xE050, x, 13.0), |x: f64| g(0xE0A4, x, 12.0));
        // a note before the break under no clef the reader knows (the source's): an incipit
        assert_eq!(end(vec![head(15.0), clef(30.0), head(40.0)]), Some(29.5));
        // under the staff's own clef, said again after the break: a first bar set apart
        assert_eq!(
            end(vec![clef(2.0), head(15.0), clef(30.0), head(40.0)]),
            None
        );
    }

    #[test]
    fn what_stands_before_the_first_clefs_is_an_incipit_or_a_range_not_the_music() {
        // two staves at 10 and 20 (a space is 1), from 0 to 100; a treble clef on each at 30
        let g = |code: u32, x: f64, y: f64| Glyph {
            code,
            x0: x,
            x1: x + 1.2,
            y,
            size: 4.0,
        };
        let v = |x: f64, y0: f64, y1: f64| crate::page::VLine { x, y0, y1, w: 0.1 };
        let clef = |x: f64, top: f64| g(0xE050, x, top + 3.0);
        let head = |x: f64, top: f64| g(0xE0A4, x, top + 2.0);
        let staves = [staff(10.0), staff(20.0)];
        let end =
            |pg: &Page, gs: &[Vec<Glyph>], st: &[Staff]| prefatory_end(pg, gs, st, 0.0, 100.0);
        // each voice's range, two noteheads before its clef: the music starts at the clefs
        let range = vec![
            vec![head(26.0, 10.0), clef(30.0, 10.0), head(40.0, 10.0)],
            vec![head(26.0, 20.0), clef(30.0, 20.0), head(40.0, 20.0)],
        ];
        assert_eq!(end(&Page::default(), &range, &staves), Some(29.5));
        // nothing before the clefs: nothing to leave out
        let plain = vec![
            vec![clef(30.0, 10.0), head(40.0, 10.0)],
            vec![clef(30.0, 20.0), head(40.0, 20.0)],
        ];
        assert_eq!(end(&Page::default(), &plain, &staves), None);
        // a first bar, its own clefs before it and a barline after, then the clefs said again
        let bar = vec![
            vec![
                clef(2.0, 10.0),
                head(15.0, 10.0),
                clef(30.0, 10.0),
                head(40.0, 10.0),
            ],
            vec![
                clef(2.0, 20.0),
                head(15.0, 20.0),
                clef(30.0, 20.0),
                head(40.0, 20.0),
            ],
        ];
        let barred = Page {
            vlines: vec![v(25.0, 10.0, 24.0)],
            ..Page::default()
        };
        assert_eq!(end(&barred, &bar, &staves), None);
        // an incipit: the staves' lines stop at 20 and start again at 27, each staff alone
        let mut broken = [staff(10.0), staff(20.0)];
        broken[0].breaks = vec![(20.0, 27.0)];
        broken[1].breaks = vec![(20.0, 27.0)];
        let incipit = vec![
            vec![head(12.0, 10.0), clef(30.0, 10.0), head(40.0, 10.0)],
            vec![head(12.0, 20.0), clef(30.0, 20.0), head(40.0, 20.0)],
        ];
        let lines = Page {
            vlines: vec![v(20.0, 10.0, 14.0), v(20.0, 20.0, 24.0)],
            ..Page::default()
        };
        assert_eq!(end(&lines, &incipit, &broken), Some(29.5));
        // a line joining the staves before those notes, and no clef the reader knows there: an
        // incipit under a bracket
        let joined = Page {
            vlines: vec![v(0.0, 10.0, 24.0), v(20.0, 10.0, 24.0)],
            ..Page::default()
        };
        assert_eq!(end(&joined, &incipit, &broken), Some(29.5));
        // joined, and each staff in the system's own clef before those notes: a first bar set
        // apart, and music
        let apart = vec![
            vec![
                clef(2.0, 10.0),
                head(12.0, 10.0),
                clef(30.0, 10.0),
                head(40.0, 10.0),
            ],
            vec![
                clef(2.0, 20.0),
                head(12.0, 20.0),
                clef(30.0, 20.0),
                head(40.0, 20.0),
            ],
        ];
        assert_eq!(end(&joined, &apart, &broken), None);
        // joined, in another clef on one staff (the source's): an incipit
        let bass = |x: f64, top: f64| g(0xE062, x, top + 1.0);
        let source = vec![
            vec![
                clef(2.0, 10.0),
                head(12.0, 10.0),
                clef(30.0, 10.0),
                head(40.0, 10.0),
            ],
            vec![
                bass(2.0, 20.0),
                head(12.0, 20.0),
                clef(30.0, 20.0),
                head(40.0, 20.0),
            ],
        ];
        assert_eq!(end(&joined, &source, &broken), Some(29.5));
    }

    #[test]
    fn barlines_set_between_the_staves_or_as_ticks_over_them_are_barlines() {
        // three staves at 10, 30 and 50, from 0 to 100
        let v = |x: f64, y0: f64, y1: f64| crate::page::VLine { x, y0, y1, w: 0.1 };
        let staves = [staff(10.0), staff(30.0), staff(50.0)];
        // lines through both gaps at 40 and 70; at 55 through one gap only (a stem, a bracket)
        let between = Page {
            vlines: vec![
                v(40.0, 14.0, 30.0),
                v(40.0, 34.0, 50.0),
                v(70.0, 14.0, 30.0),
                v(70.0, 34.0, 50.0),
                v(55.0, 14.0, 30.0),
            ],
            ..Page::default()
        };
        assert_eq!(
            barlines_outside(&between, &staves, 1.0, 0.0, 100.0),
            vec![40.0, 70.0]
        );
        // a tick on every staff's top line at 60; a stem down to the top line of one staff
        let ticks = Page {
            vlines: vec![
                v(60.0, 7.0, 10.0),
                v(60.0, 27.0, 30.0),
                v(60.0, 47.0, 50.0),
                v(80.0, 7.5, 10.0),
            ],
            ..Page::default()
        };
        assert_eq!(
            barlines_outside(&ticks, &staves, 1.0, 0.0, 100.0),
            vec![60.0]
        );
        assert!(barlines_outside(&Page::default(), &staves, 1.0, 0.0, 100.0).is_empty());
    }

    #[test]
    fn thin_barlines_are_the_lines_from_the_top_staff_to_the_bottom() {
        // a piano's two staves at 10 and 20, ending at 100; a stem ends where its notes are
        let v = |x: f64, y0: f64, y1: f64| crate::page::VLine { x, y0, y1, w: 0.1 };
        let mut pg = Page {
            vlines: vec![
                v(30.0, 10.0, 24.0),
                v(40.0, 8.0, 13.5),
                v(50.0, 12.0, 24.0),
                v(100.0, 10.0, 24.0),
            ],
            ..Page::default()
        };
        let staves = [staff(10.0), staff(20.0)];
        assert_eq!(
            full_height_lines(&pg, &staves, 1.0, 0.0, 100.0),
            vec![30.0, 100.0]
        );
        // a line for each staff at one place is a barline too (a voice's staff over a piano's)
        pg.vlines.extend([v(70.0, 10.0, 14.0), v(70.0, 20.0, 24.0)]);
        assert_eq!(
            full_height_lines(&pg, &staves, 1.0, 0.0, 100.0),
            vec![30.0, 70.0, 100.0]
        );
        // with no line at the staves' end, these are not the barlines
        assert!(full_height_lines(&pg, &staves, 1.0, 0.0, 90.0).is_empty());
    }

    #[test]
    fn a_staff_may_run_on_past_its_last_barline_to_announce_a_key() {
        // barlines at 30 and 92, the staff's lines on to 100: three sharps for the next system
        // stand after the last barline
        let v = |x: f64, y0: f64, y1: f64| crate::page::VLine { x, y0, y1, w: 0.1 };
        let mut pg = Page {
            vlines: vec![v(30.0, 10.0, 24.0), v(92.0, 10.0, 24.0)],
            glyphs: vec![glyph(0xE262, 94.0, 95.0, 10.0)],
            ..Page::default()
        };
        let staves = [staff(10.0), staff(20.0)];
        assert_eq!(
            full_height_lines(&pg, &staves, 1.0, 0.0, 100.0),
            vec![30.0, 92.0]
        );
        // a note after the last line: these are stems, or the barline is not found
        pg.glyphs.push(glyph(0xE0A4, 96.0, 97.2, 12.0));
        assert!(full_height_lines(&pg, &staves, 1.0, 0.0, 100.0).is_empty());
        // nothing after it: no reason for the staff to run on
        pg.glyphs.clear();
        assert!(full_height_lines(&pg, &staves, 1.0, 0.0, 100.0).is_empty());
    }

    #[test]
    fn a_large_time_signature_reaches_under_the_staff() {
        // a staff from 10 to 14, noteheads of size 4: digits of size 5 at 11 and 15
        let mut low = glyph(0xE084, 3.0, 4.0, 15.0);
        assert!(!on_staff_for_time(&low, 10.0, 14.0, 1.0, 4.0));
        low.size = 5.0;
        assert!(on_staff_for_time(&low, 10.0, 14.0, 1.0, 4.0));
        low.y = 16.0;
        assert!(!on_staff_for_time(&low, 10.0, 14.0, 1.0, 4.0));
        let ts = [glyph(0xE083, 3.0, 4.0, 11.0), glyph(0xE084, 3.0, 4.0, 15.0)];
        assert_eq!(time_of(&ts.iter().collect::<Vec<_>>()).unwrap(), (3, 4));
    }

    #[test]
    fn lines_thinner_than_the_stems_are_barlines() {
        // stems 0.24 wide, barlines 0.12 (a voice's staff at 10, a piano's at 20 and 30), and a
        // thick closing line: the width test finds only that one
        let v = |x: f64, y0: f64, y1: f64, w: f64| crate::page::VLine { x, y0, y1, w };
        let pg = Page {
            vlines: vec![
                v(22.0, 7.0, 10.5, 0.24),
                v(26.0, 13.0, 16.5, 0.24),
                v(28.0, 21.0, 24.5, 0.24),
                // a stem as long as the staff is high is no barline: it is as wide as the stems
                v(34.0, 10.0, 14.0, 0.24),
                v(40.0, 10.0, 14.0, 0.12),
                v(40.0, 20.0, 34.0, 0.12),
                // through the piano only: a line of its own
                v(60.0, 20.0, 34.0, 0.12),
                v(100.3, 10.0, 34.0, 0.12),
            ],
            ..Page::default()
        };
        let staves = [staff(10.0), staff(20.0), staff(30.0)];
        assert_eq!(
            thinner_than_stems(&pg, &staves, 1.0, 0.0, 100.0),
            vec![40.0, 100.3]
        );
    }

    #[test]
    fn a_beam_through_the_middle_of_the_staff_is_no_multi_bar_rest() {
        // low notes stemmed up: their beam lies on the middle line, a stem at each end running
        // on down to its note
        let v = |x: f64, y0: f64, y1: f64| crate::page::VLine { x, y0, y1, w: 0.1 };
        let mut pg = Page {
            polys: vec![rect(20.0, 11.6, 25.0, 12.4)],
            vlines: vec![v(20.0, 11.6, 15.0), v(25.0, 11.6, 14.5)],
            ..Page::default()
        };
        assert!(multi_rests(&pg, &staff(10.0), 1.0).is_empty());
        // a multi-bar rest's end strokes reach a space over and under the middle line
        pg.vlines = vec![v(20.0, 11.0, 13.0), v(25.0, 11.0, 13.0)];
        assert_eq!(multi_rests(&pg, &staff(10.0), 1.0), vec![(20.0, 25.0)]);
    }

    fn ev(x: f64, dur: Q, grace: bool) -> Ev {
        let mut e = Ev::new(vec![glyph(0xE0A4, x, x + 1.2, 12.0)], None, Some(true));
        e.dur = dur;
        if grace {
            e.grace = Some(false);
        }
        e
    }

    #[test]
    fn an_unread_bar_says_what_was_seen_in_it() {
        // a chord, a small note and a rest, as set: said left to right, pitches as written
        let mut chord = ev(6.0, Q::int(2), false);
        chord.places = vec![28, 30];
        let mut small = ev(3.0, Q::new(1, 2), true);
        small.places = vec![32];
        let mut rest = printed_rest(9.0, Q::ONE);
        rest.x = 9.0;
        let seen = seen_in(&[chord, small, rest], 2.0, 1.0);
        assert_eq!(
            seen,
            vec![
                "1.0: g4 stem up, small, 1/2 quarter(s)",
                "4.0: c4 e4 stem up, 2 quarter(s)",
                "7.0: rest, 1 quarter(s)",
            ]
        );
    }

    #[test]
    fn a_two_after_triplets_in_simple_time_is_plain_notes() {
        // two sixteenths under a 2, read as 2 in the time of 3
        let mut a = ev(0.0, Q::new(3, 8), false);
        a.tuplets.push((2, 3, 7));
        let mut b = ev(2.0, Q::new(3, 8), false);
        b.tuplets.push((2, 3, 7));
        let plain = without_duplets(&[a, b]).unwrap();
        assert!(plain
            .iter()
            .all(|e| e.dur == Q::new(1, 4) && e.tuplets.is_empty()));
        assert!(without_duplets(&[ev(0.0, Q::ONE, false)]).is_none());
    }

    fn printed_rest(x: f64, dur: Q) -> Ev {
        let g = Glyph {
            code: 0xE4E4,
            x0: x,
            x1: x + 1.0,
            y: 2.0,
            size: 1.0,
        };
        let mut e = Ev::new(Vec::new(), None, None);
        e.rest = crate::staff::Rest::Printed(g);
        e.dur = dur;
        e
    }

    #[test]
    fn a_staff_of_printed_rests_holds_their_length() {
        // a half rest alone says the bar is two beats long; a bar's rest says nothing
        assert_eq!(
            rests_held(&[vec![printed_rest(5.0, Q::int(2))]]),
            Some(Q::int(2))
        );
        let mut bar = printed_rest(5.0, Q::int(4));
        bar.rest = crate::staff::Rest::Bar;
        assert_eq!(rests_held(&[vec![bar]]), None);
    }

    #[test]
    fn a_low_note_of_the_system_above_is_not_this_one_s() {
        // the system above's last staff ends at 100; this one's first begins at 108. A dotted
        // head on the second ledger line under the one above is its; a head over this staff,
        // with no ledgers, is this one's
        let ledger = |y: f64| crate::page::HLine {
            x0: 9.7,
            x1: 11.5,
            y,
            w: 0.1,
        };
        let head = |x: f64, y: f64| Glyph {
            code: 0xE0A4,
            x0: x,
            x1: x + 1.2,
            y,
            size: 4.0,
        };
        let dot = Glyph {
            code: smufl::DOT,
            x0: 11.6,
            x1: 11.9,
            y: 101.8,
            size: 4.0,
        };
        let pg = Page {
            width: 600.0,
            hlines: vec![ledger(101.0), ledger(102.0)],
            ..Page::default()
        };
        let mut glyphs = vec![head(10.0, 102.0), dot, head(20.0, 107.0)];
        above_system(&pg, &staff(108.0), 100.0, &mut glyphs);
        assert_eq!(glyphs.len(), 1);
        assert_eq!(glyphs[0].x0, 20.0);
    }

    #[test]
    fn a_tie_lands_in_whichever_voice_and_a_voice_gone_leaves_none() {
        let mut ties: BTreeMap<(String, usize), BTreeMap<i32, i32>> = BTreeMap::new();
        ties.insert(("P.1".into(), 1), [(30, 0)].into_iter().collect());
        ties.insert(("P.1".into(), 2), [(28, -1)].into_iter().collect());
        ties.insert(("P.2".into(), 1), [(20, 1)].into_iter().collect());
        // the staff's bar has one voice now: both ties land in it, and the second voice's is done
        let into = ties_into(&mut ties, "P.1", 1);
        assert_eq!(into, [(28, -1), (30, 0)].into_iter().collect());
        assert!(!ties.contains_key(&("P.1".to_string(), 2)));
        assert!(ties.contains_key(&("P.2".to_string(), 1)));
    }

    #[test]
    fn a_staff_with_nothing_in_its_bar_is_empty_unless_something_was_passed_over() {
        // a staff at 100 to 104, its band 94 to 110, the bar from x 10 to 40
        let st = staff(100.0);
        let empty = |pg: &Page, theirs: &[&Ev]| {
            left_in_empty_bar(pg, &st, (94.0, 110.0), (10.0, 40.0), 1.0, theirs)
        };
        assert_eq!(empty(&Page::default(), &[]), None);
        // an accidental, a dynamic or a clef is no note; a head in the next bar is not here
        let pg = Page {
            glyphs: vec![
                glyph(0xE262, 20.0, 21.0, 102.0),
                glyph(0xE0A4, 50.0, 51.2, 102.0),
            ],
            ..Page::default()
        };
        assert_eq!(empty(&pg, &[]), None);
        // a head no staff took (out past where the staff reads), or one of a shape not known
        let low = glyph(0xE0A4, 20.0, 21.2, 109.5);
        let pg = Page {
            glyphs: vec![low],
            ..Page::default()
        };
        assert!(empty(&pg, &[]).is_some());
        let pg_odd = Page {
            glyphs: vec![glyph(0xE0DB, 20.0, 21.2, 102.0)],
            ..Page::default()
        };
        assert!(empty(&pg_odd, &[]).is_some());
        // the same head read by the staff below (its ledger lines reach it) is that staff's
        let stem = crate::page::VLine {
            x: 21.2,
            y0: 103.0,
            y1: 109.5,
            w: 0.05,
        };
        let theirs = Ev::new(vec![low], Some(stem), Some(true));
        assert_eq!(empty(&pg, &[&theirs]), None);
        // a stem through the staff's lines that is no other staff's note's
        let pg = Page {
            glyphs: vec![low],
            vlines: vec![stem],
            ..Page::default()
        };
        assert!(empty(&pg, &[]).is_some());
        assert_eq!(empty(&pg, &[&theirs]), None);
        // a rest hung far off the staff
        let pg = Page {
            glyphs: vec![glyph(0xE4E5, 20.0, 21.0, 109.0)],
            ..Page::default()
        };
        assert!(empty(&pg, &[]).is_some());
    }

    #[test]
    fn an_empty_staffs_bar_is_blank_time_of_the_bars_length() {
        let mut voices = vec![vec![bar_rest(Q::int(4), 10.0)]];
        // a pickup of a quarter: blank for a quarter
        blank_if_bar_rest(&mut voices, Q::ONE);
        assert_eq!(voices[0][0].rest, crate::staff::Rest::Blank);
        assert_eq!(voices[0][0].dur, Q::ONE);
        // a length with no notes to write it stays a bar's rest
        let mut voices = vec![vec![bar_rest(Q::int(4), 10.0)]];
        blank_if_bar_rest(&mut voices, Q::new(1, 3));
        assert_eq!(voices[0][0].rest, crate::staff::Rest::Bar);
    }

    #[test]
    fn a_head_past_the_band_on_the_staffs_ledger_lines_is_the_staffs() {
        // a staff's bottom line at 104, its band to 108 (a system close below): a head on the
        // seventh ledger line under it, a flat before it, and a head as far out with no lines
        let ledger = |y: f64| crate::page::HLine {
            x0: 19.5,
            x1: 22.0,
            y,
            w: 0.1,
        };
        let low = glyph(0xE0A3, 20.0, 21.2, 111.0);
        let flat = glyph(0xE260, 18.5, 19.4, 111.0);
        let stray = glyph(0xE0A4, 40.0, 41.2, 111.0);
        let pg = Page {
            glyphs: vec![low, flat, stray],
            hlines: (1..=7).map(|k| ledger(104.0 + k as f64)).collect(),
            ..Page::default()
        };
        let mut glyphs = Vec::new();
        past_band(&pg, 104.0, 1.0, 108.0, (0.0, 100.0), 1.0, &mut glyphs);
        assert_eq!(glyphs.len(), 2);
        assert!(glyphs.iter().any(|g| g.code == 0xE0A3));
        assert!(glyphs.iter().any(|g| g.code == 0xE260));
        // and none twice
        past_band(&pg, 104.0, 1.0, 108.0, (0.0, 100.0), 1.0, &mut glyphs);
        assert_eq!(glyphs.len(), 2);
        // over the top staff the same
        let mut glyphs = Vec::new();
        past_band(&pg, 118.0, -1.0, 114.0, (0.0, 100.0), 1.0, &mut glyphs);
        assert!(glyphs.is_empty());
    }

    fn note_at(x: f64, dur: Q, up: bool) -> Ev {
        let mut e = Ev::new(vec![glyph(0xE0A4, x, x + 1.2, 10.0)], None, Some(up));
        e.dur = dur;
        e
    }

    fn rest_at(x: f64, dur: Q) -> Ev {
        let mut e = Ev::new(Vec::new(), None, None);
        e.rest = crate::staff::Rest::Printed(glyph(0xE4E5, x, x + 1.0, 10.0));
        e.dur = dur;
        e.x = x;
        e
    }

    fn read_short(evs: &[Vec<Ev>], len: Q) -> BarVoices {
        evs.iter()
            .map(|ev| voices_of(ev.clone(), 1.0, len, Some(40.0), true).map_err(|e| e.0))
            .collect()
    }

    #[test]
    fn a_last_bar_one_staff_fills_is_not_short_for_the_others() {
        // 4/4: the right hand's four quarters fill the bar; the left has a half rest at the
        // third beat and nothing printed before it
        let full: Vec<Ev> = (0..4)
            .map(|k| note_at(10.0 * k as f64, Q::ONE, true))
            .collect();
        let evs = vec![full, vec![rest_at(20.0, Q::int(2))]];
        let mut voices = read_short(&evs, Q::int(4));
        assert_eq!(held_by(voices[1].as_ref().unwrap()), Some(Q::int(2)));
        not_short_where_filled(&mut voices, &evs, 1.0, Q::int(4), 40.0);
        // it rests through the bar
        assert_eq!(held_by(voices[1].as_ref().unwrap()), None);
        assert_eq!(held_by(voices[0].as_ref().unwrap()), Some(Q::int(4)));
    }

    #[test]
    fn a_short_bars_staff_of_fewer_rests_rests_through_it() {
        // a last bar of one quarter in 4/4: the voice's quarter rest, the left hand's eighth
        // chord and eighth rest, and the right hand's eighth rest alone under the second eighth
        let half = Q::new(1, 2);
        let evs = vec![
            vec![rest_at(0.0, Q::ONE)],
            vec![rest_at(5.0, half)],
            vec![note_at(0.0, half, false), rest_at(5.0, half)],
        ];
        let mut voices = read_short(&evs, Q::int(4));
        not_short_where_filled(&mut voices, &evs, 1.0, Q::int(4), 40.0);
        assert_eq!(held_by(voices[0].as_ref().unwrap()), Some(Q::ONE));
        assert_eq!(held_by(voices[1].as_ref().unwrap()), None);
        assert_eq!(held_by(voices[2].as_ref().unwrap()), Some(Q::ONE));
        // with no second staff as long as the notes', nothing says which is right
        let evs = vec![evs[1].clone(), evs[2].clone()];
        let mut voices = read_short(&evs, Q::int(4));
        not_short_where_filled(&mut voices, &evs, 1.0, Q::int(4), 40.0);
        assert_eq!(held_by(voices[0].as_ref().unwrap()), Some(half));
    }

    #[test]
    fn a_bar_two_single_lines_make_short_is_short_for_two_voices_too() {
        // 3/4 with no 2/4 printed: the voice sings two quarters, the left hand plays a quarter
        // and rests one, the right hand has a half note under two quarters
        let line = vec![note_at(0.0, Q::ONE, true), note_at(10.0, Q::ONE, true)];
        let left = vec![note_at(0.0, Q::ONE, false), rest_at(10.0, Q::ONE)];
        let two = vec![
            note_at(0.0, Q::int(2), false),
            note_at(0.0, Q::ONE, true),
            note_at(10.0, Q::ONE, true),
        ];
        let evs = vec![line.clone(), two.clone(), left];
        let read = short_as_its_lines_say(&evs, 1.0, Q::int(3), 40.0).unwrap();
        assert!(read.iter().all(|vs| held_by(vs) == Some(Q::int(2))));
        assert_eq!(read[1].len(), 2);
        // one line alone does not say so, nor do lines that fill the bar
        assert!(short_as_its_lines_say(&[line.clone(), two], 1.0, Q::int(3), 40.0).is_none());
        let evs = vec![line.clone(), line];
        assert!(short_as_its_lines_say(&evs, 1.0, Q::int(2), 40.0).is_none());
    }

    #[test]
    fn a_shared_heads_dot_is_the_blank_time_under_its_beam() {
        let (e8, s16) = (Q::new(1, 2), Q::new(1, 4));
        let beamed = |x: f64, y: f64, dur: Q, up: bool, beam: usize| {
            let mut e = Ev::new(vec![glyph(0xE0A4, x, x + 1.2, y)], None, Some(up));
            e.dur = dur;
            e.beam_polys.insert(beam);
            e
        };
        // one head at x 0 for both voices: a sixteenth of the lower (beam 1), an eighth of the
        // upper, beamed (beam 2) to a sixteenth at x 9, three sixteenths on; no dot is printed
        let lower = vec![
            beamed(0.0, 10.0, s16, false, 1),
            beamed(3.0, 12.0, s16, false, 1),
            beamed(6.0, 13.0, s16, false, 1),
            beamed(9.0, 14.0, s16, false, 1),
        ];
        let upper = |gap_first: bool| {
            let (a, b) = (
                beamed(0.0, 10.0, e8, true, 2),
                beamed(9.0, 8.0, s16, true, 2),
            );
            match gap_first {
                true => vec![a, Ev::spacer(s16, 8.9), b],
                false => vec![a, b, Ev::spacer(s16, 9.1)],
            }
        };
        // blank time between the two beamed notes: the first's dot
        let mut voices = vec![upper(true), lower.clone()];
        dots_hidden_under_a_beam(&mut voices, 1.0);
        assert_eq!(voices[0].len(), 2);
        assert_eq!(voices[0][0].dur, Q::new(3, 4));
        // blank time after the second, which stands over the lower voice's fourth sixteenth and
        // three spaces right of its third: the dot again
        let mut voices = vec![upper(false), lower.clone()];
        dots_hidden_under_a_beam(&mut voices, 1.0);
        assert_eq!(voices[0].len(), 2);
        assert_eq!(voices[0][0].dur, Q::new(3, 4));
        // set over the third sixteenth, it is where it was read, and a rest is hidden after it
        let mut voices = vec![upper(false), lower.clone()];
        voices[0][1].x = 6.0;
        voices[0][1].heads[0].x0 = 6.0;
        dots_hidden_under_a_beam(&mut voices, 1.0);
        assert_eq!(voices[0].len(), 3);
        // a head of its own (not the other voice's too) has its dot printed if it has one
        let mut voices = vec![upper(true), lower];
        voices[0][0].heads[0].y = 6.0;
        dots_hidden_under_a_beam(&mut voices, 1.0);
        assert_eq!(voices[0].len(), 3);
    }

    #[test]
    fn a_tie_starts_by_its_own_head_of_a_chord_with_a_second() {
        // heads on both sides of the stem: c4 at 0 to 1.2, d4 at 1.2 to 2.4; the c's tie starts
        // just past its head, well short of the chord's right edge, 1.4 spaces under it
        let heads = [glyph(0xE0A4, 0.0, 1.2, 10.0), glyph(0xE0A4, 1.2, 2.4, 9.5)];
        assert!(starts_by_a_head(0.7, 11.4, &heads, 1.0));
        assert!(!starts_by_a_head(0.7, 13.0, &heads, 1.0));
        assert!(ends_by_a_head(0.9, 9.5, &heads, 1.0));
        assert!(!ends_by_a_head(4.0, 9.5, &heads, 1.0));
    }

    #[test]
    fn a_note_beamed_from_the_other_staff_is_stemmed_as_its_beam_s_notes() {
        let mut home = ev(0.0, Q::new(1, 2), false);
        home.up = Some(false);
        home.beam_polys.insert(3);
        let mut moved = ev(4.0, Q::new(1, 2), false);
        moved.stem = Some(crate::page::VLine {
            x: 5.2,
            y0: 0.0,
            y1: 12.0,
            w: 0.1,
        });
        moved.beam_polys.insert(3);
        moved.on_staff = Some(2);
        let mut all = vec![moved.clone()];
        stemmed_as_their_beam(std::slice::from_ref(&home), &mut all);
        assert_eq!(all[0].up, Some(false));
        // (its column where it was: the head's left edge)
        let column = crate::columns::column_x;
        assert!((column(&all[0]) - column(&moved)).abs() < 1e-9);
        // beamed with notes stemmed both ways, it keeps its own
        let mut other = home.clone();
        other.up = Some(true);
        let mut all = vec![moved];
        stemmed_as_their_beam(&[home, other], &mut all);
        assert_eq!(all[0].up, Some(true));
    }

    #[test]
    fn a_staff_whose_beamed_notes_are_read_on_the_other_is_read_without_them() {
        let alone = |evs: Vec<Ev>| -> Res<Vec<Vec<Ev>>> { Ok(vec![evs]) };
        let evs = vec![
            ev(0.0, Q::int(2), false),
            Ev::spacer(Q::new(1, 2), 1.0),
            ev(4.0, Q::int(2), false),
        ];
        let (kept, voices) = without_the_notes_gone(&evs, alone, Q::int(4)).unwrap();
        assert_eq!((kept.len(), voices[0].len()), (2, 2));
        // nothing of its own: the bar blank
        let gone = vec![Ev::spacer(Q::new(1, 2), 1.0), Ev::spacer(Q::new(1, 2), 3.0)];
        let (kept, _) = without_the_notes_gone(&gone, alone, Q::int(4)).unwrap();
        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0].dur, Q::int(4));
        // what is left read only with time unseen: not told
        let padded = |mut evs: Vec<Ev>| -> Res<Vec<Vec<Ev>>> {
            evs.push(Ev::spacer(Q::ONE, 9.0));
            Ok(vec![evs])
        };
        assert!(without_the_notes_gone(&evs, padded, Q::int(4)).is_none());
        // and a staff none of whose notes went has nothing to leave out
        assert!(without_the_notes_gone(&evs[..1], alone, Q::int(4)).is_none());
    }

    #[test]
    fn ledger_lines_that_run_on_past_a_chord_are_the_other_staff_s() {
        let pg = Page {
            glyphs: vec![glyph(0xE0A4, 5.0, 6.2, 13.0)],
            ..Page::default()
        };
        let h = pg.glyphs[0];
        // three ledger lines down to the head at 13
        assert!(ledgers_end_at_a_head(&pg, &h, 13.0, 4, 1.0));
        // from the other side they would run on two lines past it, to 11
        assert!(!ledgers_end_at_a_head(&pg, &h, 11.0, 3, 1.0));
        // a head by the staff's edge with no ledger line
        assert!(ledgers_end_at_a_head(&pg, &h, 20.0, 1, 1.0));
    }

    #[test]
    fn an_accidental_holds_on_the_staff_it_is_printed_on() {
        let names = ["V".to_string(), "P.1".to_string(), "P.2".to_string()];
        // the upper staff's voice: a sharp on a note drawn on the lower staff, then a flat
        let mut drawn_below = ev(0.0, Q::ONE, false);
        drawn_below.accs.insert(30, (1, false));
        drawn_below.on_staff = Some(2);
        let mut own = ev(4.0, Q::ONE, false);
        own.accs.insert(32, (-1, false));
        let mut lower = ev(0.0, Q::ONE, false);
        lower.accs.insert(20, (1, false));
        let voices = vec![
            vec![Vec::new()],
            vec![vec![drawn_below, own]],
            vec![vec![lower]],
        ];
        let by_staff = printed_on_each_staff(&voices, &names);
        assert_eq!(by_staff[1].0, vec![(Q::ONE, 32, -1)]);
        assert_eq!(by_staff[2].0, vec![(Q::ZERO, 30, 1), (Q::ZERO, 20, 1)]);
        assert_eq!(by_staff[1].1[&2], by_staff[2].0);
        assert_eq!(by_staff[2].1[&1], by_staff[1].0);
        assert!(by_staff[0].1.is_empty());
    }

    #[test]
    fn a_solved_bar_with_a_head_no_event_took_is_not_taken() {
        let glyph = |code: u32, x0: f64| Glyph {
            code,
            x0,
            x1: x0 + 1.2,
            y: 12.0,
            size: 4.0,
        };
        let note = Ev::new(vec![glyph(0xE0A4, 5.0)], None, Some(true));
        let theirs = [&note];
        let (band, sides) = ((8.0, 16.0), (0.0, 40.0));
        // the note's head and its dot: nothing passed over
        let pg = Page {
            glyphs: vec![glyph(0xE0A4, 5.0), glyph(0xE1E7, 6.6)],
            ..Page::default()
        };
        assert!(!head_passed_over(&pg, band, sides, &theirs));
        // a second head no event took
        let pg = Page {
            glyphs: vec![glyph(0xE0A4, 5.0), glyph(0xE0A4, 20.0)],
            ..Page::default()
        };
        assert!(head_passed_over(&pg, band, sides, &theirs));
        // (past the bar's side it is another bar's)
        assert!(!head_passed_over(&pg, band, (0.0, 15.0), &theirs));
    }
}
