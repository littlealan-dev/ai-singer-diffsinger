//! One staff of one bar: its chords and rests, their lengths and pitches, and its voices.

use std::collections::{BTreeMap, BTreeSet};

use crate::frac::Q;
use crate::page::{Glyph, Page, Staff, VLine};
use crate::smufl;

/// What the reader does not take: the system it is in is refused, with this reason.
#[derive(Clone, Debug, PartialEq)]
pub struct Untaken(pub String);

impl Untaken {
    pub fn new(why: impl Into<String>) -> Untaken {
        Untaken(why.into())
    }
}

pub type Res<T> = Result<T, Untaken>;

/// Tremolo strokes on a note.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Trem {
    /// On the note alone: slashes across its stem.
    Single(u8),
    /// The first of two notes alternating, the strokes between their stems: each is written at
    /// the length of the whole and takes half.
    Start(u8),
    /// The second of the two.
    Stop,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Rest {
    /// A note or chord.
    None,
    /// A printed rest glyph.
    Printed(Glyph),
    /// A rest alone in its bar: the whole bar's rest, whatever the time.
    Bar,
    /// Time a voice has with nothing printed (the program hid its rests).
    Blank,
}

/// A chord or a rest of one staff.
#[derive(Clone, Debug)]
pub struct Ev {
    pub heads: Vec<Glyph>,
    pub stem: Option<VLine>,
    /// Stem up, down, or none (a whole note, a rest).
    pub up: Option<bool>,
    pub x: f64,
    pub rest: Rest,
    pub dur: Q,
    pub beam_polys: BTreeSet<usize>,
    /// Staff places tied on to the next note.
    pub tied: BTreeSet<i32>,
    /// Staff places a tie lands on, from a note before it in whichever voice (`ties::settle`):
    /// a note reached by ties alone takes no syllable.
    pub landed: BTreeSet<i32>,
    /// Those of `tied` held over the notes that follow (`~~`): the tie lands on the staff's next
    /// note at the place, not on its voice's next note (`ties::settle`).
    pub held: BTreeSet<i32>,
    /// Those of `landed` a held tie lands on: the note takes the pitch the tie carries.
    pub held_in: BTreeSet<i32>,
    /// Those of `tied` whose curve ends by its heads, as a tie's does and a slur's does not.
    pub tie_close: BTreeSet<i32>,
    /// The curve each of `tied` was read from, by place: a number, which the note the curve
    /// ends by has among its `curve_ends`. A tie that lands on no note was a slur, from its
    /// note to that one (`ties::settle`).
    pub tie_curves: BTreeMap<i32, u32>,
    pub curve_ends: Vec<u32>,
    pub marks: Vec<&'static str>,
    pub dynamic: Option<String>,
    pub slur_open: u32,
    pub slur_close: u32,
    /// The staff place of each head, in the order of `heads`.
    pub place_of: Vec<i32>,
    /// The distinct places, low to high.
    pub places: Vec<i32>,
    /// Printed accidentals by place: (alteration, in parentheses).
    pub accs: BTreeMap<i32, (i32, bool)>,
    /// A grace note: `Some(slashed)`. It takes no time in its bar.
    pub grace: Option<bool>,
    /// A grace note after its note (a trill's closing notes), not before the next.
    pub grace_after: bool,
    /// The tuplets it is in, outermost first: (actual, normal, the group's number).
    pub tuplets: Vec<(u32, u32, usize)>,
    /// Marks written before its token and after it (`\ped`, `^"dolce"`, `\loco`).
    pub before: Vec<String>,
    pub after: Vec<String>,
    /// Fingering by place.
    pub fingers: BTreeMap<i32, u8>,
    /// Drawn on another staff of its part (a cross-staff note): that staff's number.
    pub on_staff: Option<u8>,
    /// A glissando line runs from it to the voice's next note.
    pub gliss: bool,
    pub tremolo: Option<Trem>,
    /// How many of its dots another voice's note at its place took too (one head with two
    /// stems, or two chords at one place): they may be that note's alone.
    pub dots_shared: u8,
    /// A chord with fewer dots than heads: not every note of it is dotted, so notes of two
    /// lengths (two voices') hang from its one stem, and its length is one of them only.
    pub dots_partial: bool,
    /// Tuplet numbers standing by it that no bracket or beam gave notes to: (actual, normal,
    /// the number's middle, whether it is this staff's: in its band and by its notes, not out
    /// between two staves). `tuplets::unnumbered` gives them their notes where the bar needs it.
    pub loose: Vec<(u32, u32, f64, bool)>,
    /// A small note with a syllable of a verse under it (`cues.rs`): sung, no grace note.
    pub sung_small: bool,
    /// What the reader was unsure of when it read it (`doubt.rs`).
    pub doubts: Vec<&'static str>,
}

impl Ev {
    pub(crate) fn new(heads: Vec<Glyph>, stem: Option<VLine>, up: Option<bool>) -> Ev {
        let x = heads.iter().map(|h| h.x0).fold(f64::MAX, f64::min);
        Ev {
            heads,
            stem,
            up,
            x: if x == f64::MAX { 0.0 } else { x },
            rest: Rest::None,
            dur: Q::ZERO,
            beam_polys: BTreeSet::new(),
            tied: BTreeSet::new(),
            landed: BTreeSet::new(),
            held: BTreeSet::new(),
            held_in: BTreeSet::new(),
            tie_close: BTreeSet::new(),
            tie_curves: BTreeMap::new(),
            curve_ends: Vec::new(),
            marks: Vec::new(),
            dynamic: None,
            slur_open: 0,
            slur_close: 0,
            place_of: Vec::new(),
            places: Vec::new(),
            accs: BTreeMap::new(),
            grace: None,
            grace_after: false,
            tuplets: Vec::new(),
            before: Vec::new(),
            after: Vec::new(),
            fingers: BTreeMap::new(),
            on_staff: None,
            gliss: false,
            tremolo: None,
            dots_shared: 0,
            dots_partial: false,
            loose: Vec::new(),
            sung_small: false,
            doubts: Vec::new(),
        }
    }

    /// Its length as printed: what it lasts, before its tuplets' ratios.
    pub fn written(&self) -> Q {
        let d = self
            .tuplets
            .iter()
            .fold(self.dur, |d, &(a, n, _)| d * Q::new(a as i64, n as i64));
        match self.tremolo {
            Some(Trem::Start(_) | Trem::Stop) => d * Q::int(2),
            _ => d,
        }
    }

    /// What it takes of its bar: nothing for a grace note.
    pub fn takes(&self) -> Q {
        if self.grace.is_some() {
            Q::ZERO
        } else {
            self.dur
        }
    }

    pub fn spacer(dur: Q, x: f64) -> Ev {
        let mut e = Ev::new(Vec::new(), None, None);
        e.rest = Rest::Blank;
        e.dur = dur;
        e.x = x;
        e
    }

    pub fn is_note(&self) -> bool {
        self.rest == Rest::None
    }

    pub fn right(&self) -> f64 {
        self.heads.iter().map(|h| h.x1).fold(f64::MIN, f64::max)
    }

    pub fn left(&self) -> f64 {
        self.heads.iter().map(|h| h.x0).fold(f64::MAX, f64::min)
    }

    /// Height: a rest's, or the mean of the heads'.
    pub fn y(&self) -> f64 {
        match &self.rest {
            Rest::Printed(g) => g.y,
            _ if !self.heads.is_empty() => {
                self.heads.iter().map(|h| h.y).sum::<f64>() / self.heads.len() as f64
            }
            _ => 0.0,
        }
    }
}

/// A filled shape's thickness where it is crossed halfway along: a beam's (a hairpin's or a
/// bracket's line, drawn filled, is thin; a hairpin's two lines drawn as one outline are two
/// thin bands).
pub fn poly_thickness(poly: &[(f64, f64)]) -> f64 {
    let lo = poly.iter().map(|p| p.0).fold(f64::MAX, f64::min);
    let hi = poly.iter().map(|p| p.0).fold(f64::MIN, f64::max);
    // (a little off the middle: through no corner, which two edges would both count)
    let x = lo + 0.4813 * (hi - lo);
    let mut hits = Vec::new();
    for i in 0..poly.len() {
        let (ax, ay) = poly[i];
        let (bx, by) = poly[(i + 1) % poly.len()];
        if ax != bx && ax.min(bx) <= x && x < ax.max(bx) {
            hits.push(ay + (by - ay) * (x - ax) / (bx - ax));
        }
    }
    // the bands the crossing passes through, inside and out by turns: the thickest
    hits.sort_by(f64::total_cmp);
    hits.chunks(2)
        .filter(|c| c.len() == 2)
        .map(|c| c[1] - c[0])
        .fold(0.0, f64::max)
}

/// A beam's middle height where it crosses x, or None when it does not reach x.
pub fn poly_y_at(poly: &[(f64, f64)], x: f64) -> Option<f64> {
    let lo = poly.iter().map(|p| p.0).fold(f64::MAX, f64::min);
    let hi = poly.iter().map(|p| p.0).fold(f64::MIN, f64::max);
    if !(lo - 1.0 <= x && x <= hi + 1.0) {
        return None;
    }
    let x = x.clamp(lo, hi);
    // where the outline's edges cross x (a sloped beam is higher at one end)
    let mut hits = Vec::new();
    for i in 0..poly.len() {
        let (ax, ay) = poly[i];
        let (bx, by) = poly[(i + 1) % poly.len()];
        if ax == bx {
            if (ax - x).abs() < 1e-6 {
                hits.push(ay);
                hits.push(by);
            }
        } else if ax.min(bx) <= x && x <= ax.max(bx) {
            hits.push(ay + (by - ay) * (x - ax) / (bx - ax));
        }
    }
    let ys: Vec<f64> = if hits.is_empty() {
        poly.iter().map(|p| p.1).collect()
    } else {
        hits
    };
    let a = ys.iter().cloned().fold(f64::MAX, f64::min);
    let b = ys.iter().cloned().fold(f64::MIN, f64::max);
    Some((a + b) / 2.0)
}

/// A grace note printed without a stem: a small head just before a full-size one (a guitar
/// part's slide or hammer-on into its note). It is read as a grace note of its head's length.
fn stemless_grace(h: &Glyph, heads: &[Glyph], sp: f64) -> bool {
    let full = 0.8 * 4.0 * sp;
    h.size < full
        && heads.iter().any(|n| {
            n.size >= full && n.x0 > h.x1 && n.x0 - h.x1 < 3.0 * sp && (n.y - h.y).abs() < 4.0 * sp
        })
}

/// A beam crossing a stem short of its tip whose two ends stand on the tips of other stems
/// stemmed the same way: another voice's beam (two voices stemmed one way, their beams one over
/// the other), not a second beam of this stem's. A stem's own second beam ends on stems whose
/// tips reach on past it, to the first.
fn beam_of_another(p: &[(f64, f64)], stem: &VLine, up: bool, stems: &[VLine], sp: f64) -> bool {
    let half = poly_thickness(p) / 2.0;
    // the stem's tip within the beam's band where it crosses
    let at_tip = |s: &VLine| {
        poly_y_at(p, s.x).is_some_and(|y| {
            let tip = if up { s.y0 } else { s.y1 };
            y - half - 0.15 * sp <= tip && tip <= y + half + 0.15 * sp
        })
    };
    let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
    let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
    let end_at = |x: f64| {
        stems
            .iter()
            .filter(|s| (s.x - x).abs() < 0.4 * sp && (s.x - stem.x).abs() > 0.3 * sp)
            .any(at_tip)
    };
    !at_tip(stem) && end_at(lo) && end_at(hi)
}

/// Whole notes in one column of which some are dotted and some not are two voices' notes: a
/// dotted chord dots every head, and whole notes have no stems to part the voices. The column
/// is split into the dotted notes and the others, where each dot is plainly one head's: at its
/// height (a head in a space) or half a space off it (a head on a line), with no other head of
/// the column within a space of the dot.
fn whole_notes_part_dotted(out: &mut Vec<Ev>, inside: &[Glyph], sp: f64) {
    for i in 0..out.len() {
        let c = &out[i];
        if !c.is_note() || c.stem.is_some() || c.heads.len() < 2 || c.dur < Q::int(4) {
            continue;
        }
        let right = c.right();
        let dots: Vec<&Glyph> = inside
            .iter()
            .filter(|g| g.code == smufl::DOT && 0.0 < g.x0 - right && g.x0 - right < 1.4 * sp)
            .collect();
        let first = dots.iter().map(|g| g.x0).fold(f64::MAX, f64::min);
        let mut dotted: BTreeSet<usize> = BTreeSet::new();
        let mut plain = true;
        for d in dots.iter().filter(|d| d.x0 - first < 0.3 * sp) {
            let by: Vec<usize> = (0..c.heads.len())
                .filter(|&k| (c.heads[k].y - d.y).abs() < 1.0 * sp)
                .collect();
            match by[..] {
                [k] if (c.heads[k].y - d.y).abs() < 0.7 * sp => {
                    dotted.insert(k);
                }
                [] => {}
                _ => plain = false,
            }
        }
        if !plain || dotted.is_empty() || dotted.len() == c.heads.len() {
            continue;
        }
        let part = |keep: bool| -> Vec<Glyph> {
            (0..c.heads.len())
                .filter(|k| dotted.contains(k) == keep)
                .map(|k| c.heads[k])
                .collect()
        };
        let mut other = c.clone();
        other.heads = part(false);
        other.x = other.heads.iter().map(|h| h.x0).fold(f64::MAX, f64::min);
        let mine = part(true);
        out[i].heads = mine;
        out[i].x = out[i].heads.iter().map(|h| h.x0).fold(f64::MAX, f64::min);
        out.push(other);
    }
}

/// A dot that a chord set just right of this one (another voice's, shifted) stands by, where this
/// chord's heads do not each have a dot in its column: the nearer chord's dot. (A dotted chord
/// dots every head.)
fn dot_of_nearer(
    chords: &[(f64, Vec<f64>)],
    right: f64,
    ys: &[f64],
    dot: &Glyph,
    inside: &[Glyph],
    sp: f64,
) -> bool {
    let nearer = chords.iter().any(|(r, hs)| {
        *r > right + 0.2 * sp
            && *r < right + 1.5 * sp
            && *r < dot.x0
            && hs.iter().any(|y| (dot.y - y).abs() < 0.8 * sp)
    });
    let each_dotted = ys.iter().all(|y| {
        inside.iter().any(|d| {
            d.code == smufl::DOT && (d.x0 - dot.x0).abs() < 0.3 * sp && (d.y - y).abs() < 0.8 * sp
        })
    });
    nearer && !each_dotted
}

/// The dots of a note whose head another voice's head touches on the right at its height (two
/// voices sounding one note, a quarter beside a half): its dots stand past that head, where
/// the program prints that note's dots too, one over the other. So only dots printed twice at
/// one place are counted: one printed once is the other note's alone.
fn dots_past_unison(mine: &[Glyph], heads: &[Glyph], inside: &[Glyph], sp: f64) -> usize {
    let beside = mine.iter().find_map(|h| {
        heads
            .iter()
            .find(|o| (o.y - h.y).abs() < 0.2 * sp && (o.x0 - h.x1).abs() < 0.3 * sp)
    });
    let Some(o) = beside else {
        return 0;
    };
    let dots: Vec<&Glyph> = inside
        .iter()
        .filter(|g| {
            g.code == smufl::DOT
                && 0.0 < g.x0 - o.x1
                && g.x0 - o.x1 < 1.4 * sp
                && (g.y - o.y).abs() < 0.8 * sp
        })
        .collect();
    let twice = |g: &Glyph| {
        dots.iter()
            .filter(|d| (d.x0 - g.x0).abs() < 0.1 * sp && (d.y - g.y).abs() < 0.1 * sp)
            .count()
            >= 2
    };
    let places: BTreeSet<i64> = dots
        .iter()
        .filter(|g| twice(g))
        .map(|g| (g.x0 / (0.3 * sp)).round() as i64)
        .collect();
    places.len().min(2)
}

/// A whole note set touching the right of another note's head at its place: two voices
/// sounding one note (a program sets the second beside the first). It sounds with that one: its
/// place.
fn unison_beside(out: &[Ev], h: &Glyph, sp: f64) -> Option<f64> {
    out.iter()
        .find(|c| {
            c.is_note()
                && c.heads
                    .iter()
                    .any(|o| (o.y - h.y).abs() < 0.2 * sp && (h.x0 - o.x1).abs() < 0.3 * sp)
        })
        .map(|c| c.x)
}

/// One head with a stem up from its right and a stem down from its left, both ending at it (a
/// short stem to a near beam too): a note both voices sound. A neighbour's stem passing the
/// head's edge runs on past it.
fn shared_head(h: &Glyph, up: &VLine, down: &VLine, sp: f64) -> bool {
    (up.y1 - h.y).abs() < 0.6 * sp && (down.y0 - h.y).abs() < 0.6 * sp
}

/// A stem wholly out past six spaces from the staff that one of the staff's heads hangs from (a
/// note far out on ledger lines, stemmed away from the staff).
fn stem_of_a_far_head(v: &VLine, heads: &[Glyph], sp: f64) -> bool {
    heads.iter().any(|h| {
        v.y0 - 0.6 * sp <= h.y
            && h.y <= v.y1 + 0.6 * sp
            && ((v.x - h.x0).abs() < 0.25 * sp || (v.x - h.x1).abs() < 0.25 * sp)
    })
}

/// The heads of one stem, and apart from them any set at another's height on the stem's other
/// side: two voices sounding one note, stemmed the same way, are printed as two heads side by
/// side on one stem (one voice's flag, the other's beam). The second is a note of its own.
fn unison_on_a_stem(hs: Vec<Glyph>, sp: f64) -> (Vec<Glyph>, Vec<Glyph>) {
    let twin = |h: &Glyph| {
        hs.iter()
            .any(|o| (o.y - h.y).abs() < 0.2 * sp && o.x0 < h.x0 - 0.5 * sp)
    };
    hs.iter().partition(|h| !twin(h))
}

/// Whether a small note stands in the column of a full-size one no longer than it (over or
/// under it, its head at the same place across the staff): it sounds with it, another voice's
/// note printed small (an alternative for the singer, a cue), and is no grace note, which stands
/// before the note it leads to. (A run of grace notes may start over another voice's note: they
/// are shorter than it.)
fn small_note_in_a_column(small: &[Ev], full: &[Ev], sp: f64) -> bool {
    small.iter().any(|c| {
        c.grace == Some(false)
            && full
                .iter()
                .any(|e| e.is_note() && e.dur <= c.dur && (e.left() - c.left()).abs() < 0.45 * sp)
    })
}

/// Whether a small note stands at the place of a full-size rest of its staff (over or under
/// it): it sounds where the other verse rests, a note of another verse's rhythm, and is no
/// grace note, which stands before the note it leads to.
fn small_note_by_a_rest(small: &[Ev], full: &[Ev], sp: f64) -> bool {
    small.iter().any(|c| {
        c.grace == Some(false)
            && c.stem.is_some()
            && full.iter().any(|e| match &e.rest {
                Rest::Printed(g) => {
                    (g.x0 - c.left()).abs() < 0.7 * sp
                        && c.heads.iter().all(|h| h.size < 0.8 * g.size)
                }
                _ => false,
            })
    })
}

/// Whether a small note of a quarter or longer stands well apart from the staff's next note
/// (three spaces clear, or no note after it): a grace note is set close before the note it
/// leads to, so this one has time of its own (an alternative rhythm printed small).
fn small_note_set_apart(small: &[Ev], all: &[Ev], sp: f64) -> bool {
    small.iter().any(|c| {
        let next = all
            .iter()
            .filter(|e| e.is_note() && e.left() > c.left() + 0.2 * sp)
            .map(|e| e.left())
            .fold(f64::MAX, f64::min);
        c.grace == Some(false) && c.dur >= Q::ONE && next - c.right() > 3.0 * sp
    })
}

/// Two heads at one place on one stem, side by side: two voices' notes in unison drawn on one
/// stem, and the stem tells the length of one of them only.
fn unison_on_one_stem(c: &Ev, sp: f64) -> bool {
    c.stem.is_some()
        && c.heads.iter().any(|h| {
            c.heads
                .iter()
                .any(|o| (o.y - h.y).abs() < 0.2 * sp && o.x0 - h.x0 > 0.5 * sp)
        })
}

/// Where a glyph stands, to tell it from the others.
fn head_key(h: &Glyph) -> (u64, u64) {
    (h.x0.to_bits(), h.y.to_bits())
}

/// The heads that hang from two stems: one head two voices sound.
fn heads_on_two_stems(out: &[Ev]) -> BTreeSet<(u64, u64)> {
    let mut seen = BTreeSet::new();
    let mut twice = BTreeSet::new();
    for h in out
        .iter()
        .filter(|e| e.stem.is_some())
        .flat_map(|e| &e.heads)
    {
        if !seen.insert(head_key(h)) {
            twice.insert(head_key(h));
        }
    }
    twice
}

/// Two notes at one place, stemmed otherwise (up and down, or one a whole note), that took the
/// same dots (`dots_taken`, by event): each is marked with how many dots it has, for the dots
/// may be the other's alone.
fn mark_shared_dots(out: &mut [Ev], dots_taken: &[Vec<(u64, u64)>], sp: f64) {
    for i in 0..out.len() {
        for j in 0..out.len() {
            let (a, b) = (&out[i], &out[j]);
            let pair = i != j
                && a.is_note()
                && b.is_note()
                && a.grace.is_none()
                && b.grace.is_none()
                && a.up != b.up
                && (a.x - b.x).abs() < 1.5 * sp
                && dots_taken[i].iter().any(|d| dots_taken[j].contains(d));
            if pair {
                let n = if (a.dur * Q::new(4, 7)).is_power_of_two() {
                    2
                } else {
                    1
                };
                out[i].dots_shared = n;
            }
        }
    }
}

/// The events of one staff between x = `l` and `r`, in order of place: chords and rests.
/// The note of `out` nearest `x` (with a stem, when `stemmed`), for a doubt about ink there.
fn nearest_note(out: &mut [Ev], x: f64, stemmed: bool) -> Option<&mut Ev> {
    out.iter_mut()
        .filter(|e| !e.heads.is_empty() && (!stemmed || e.stem.is_some()))
        .min_by(|a, b| (a.x - x).abs().total_cmp(&(b.x - x).abs()))
}

/// Ink of stems: a stem no head hangs from (`hung`: the stems some head took), and of those,
/// one standing where a head's own stem would, the head at its end, so that the head was hung
/// from another stem.
fn ink_stems(
    out: &mut [Ev],
    stems: &[VLine],
    hung: &BTreeSet<usize>,
    heads: &[Glyph],
    page: &[Glyph],
    sp: f64,
) {
    for (si, s) in stems.iter().enumerate() {
        if hung.contains(&si) {
            continue;
        }
        // a stem with a head at an end that is not this staff's: another staff's note
        let others = page.iter().any(|h| {
            smufl::head(h.code).is_some()
                && !heads.iter().any(|o| o.x0 == h.x0 && o.y == h.y)
                && ((s.x - h.x0).abs() < 0.25 * sp || (s.x - h.x1).abs() < 0.25 * sp)
                && ((h.y - s.y0).abs() < 0.6 * sp || (h.y - s.y1).abs() < 0.6 * sp)
        });
        if others {
            continue;
        }
        let at_end = heads.iter().find(|h| {
            smufl::head(h.code).is_some_and(|d| d < Q::int(4))
                && (((s.x - h.x1).abs() < 0.25 * sp && (h.y - s.y1).abs() < 0.6 * sp)
                    || ((s.x - h.x0).abs() < 0.25 * sp && (h.y - s.y0).abs() < 0.6 * sp))
        });
        let (doubt, x) = match at_end {
            Some(h) => (crate::doubt::INK_STEM_LEFT, h.x0),
            None => (crate::doubt::INK_STEM_BARE, s.x),
        };
        let holder = at_end.and_then(|h| {
            out.iter()
                .position(|e| e.heads.iter().any(|o| o.x0 == h.x0 && o.y == h.y))
        });
        let e = match holder {
            Some(k) => Some(&mut out[k]),
            None => nearest_note(&mut *out, x, false),
        };
        if let Some(e) = e {
            e.doubts.push(doubt);
        }
    }
}

/// Ink of beams and flags: a beam across two or more of the staff's notes' stems (in its band)
/// that no note took, and a flag on no stem of the page or on a note whose length took none.
fn ink_beams_flags(
    out: &mut [Ev],
    inside: &[Glyph],
    beams: &[(usize, &Vec<(f64, f64)>)],
    page_stems: &[VLine],
    slashes_on: &dyn Fn(&VLine) -> Vec<usize>,
    (top, bottom): (f64, f64),
    sp: f64,
) {
    let mut used: BTreeSet<usize> = BTreeSet::new();
    for e in out.iter() {
        used.extend(e.beam_polys.iter().copied());
        if let Some(s) = &e.stem {
            used.extend(slashes_on(s));
        }
    }
    for (i, p) in beams {
        if used.contains(i) {
            continue;
        }
        let ys = p.iter().map(|q| q.1);
        let (y0, y1) = ys.fold((f64::MAX, f64::MIN), |a, y| (a.0.min(y), a.1.max(y)));
        if y1 < top - 6.0 * sp || y0 > bottom + 6.0 * sp {
            continue;
        }
        // only the stems of this staff's notes: a beam across another staff's is that staff's
        let noted: Vec<VLine> = out.iter().filter_map(|e| e.stem).collect();
        let met: Vec<&VLine> = noted
            .iter()
            .filter(|s| {
                poly_y_at(p, s.x).is_some_and(|y| s.y0 - 0.6 * sp <= y && y <= s.y1 + 0.6 * sp)
            })
            .collect();
        if met.len() >= 2 {
            let x = met[0].x;
            if let Some(e) = nearest_note(&mut *out, x, true) {
                e.doubts.push(crate::doubt::INK_BEAM);
            }
        }
    }
    for g in inside.iter().filter(|g| smufl::flag(g.code).is_some()) {
        // the stems on the page with a tip at the flag
        let at = |v: &VLine| {
            (g.x0 - v.x).abs() < 0.5 * sp
                && ((g.y - v.y0).abs() < 1.0 * sp || (g.y - v.y1).abs() < 1.0 * sp)
        };
        let on: Vec<&VLine> = page_stems.iter().filter(|v| at(v)).collect();
        // unused: on no stem at all, or on one of this staff's notes that took no flag
        let unused = on.is_empty()
            || out.iter().any(|e| {
                e.grace.is_none()
                    && e.dur >= Q::ONE
                    && e.stem
                        .is_some_and(|s| on.iter().any(|v| v.x == s.x && v.y0 == s.y0))
            });
        if unused {
            if let Some(e) = nearest_note(&mut *out, g.x0, true) {
                e.doubts.push(crate::doubt::INK_FLAG);
            }
        }
    }
}

pub fn read_staff_bar(
    pg: &Page,
    glyphs: &[Glyph],
    staff: &Staff,
    l: f64,
    r: f64,
    sp: f64,
    clefs: &[(f64, &'static str)],
) -> Res<Vec<Ev>> {
    let (top, bottom) = (staff.top(), staff.bottom());
    let inside: Vec<Glyph> = glyphs
        .iter()
        .filter(|g| l < g.x0 && g.x0 < r)
        .copied()
        .collect();
    let heads: Vec<Glyph> = inside
        .iter()
        .filter(|g| smufl::head(g.code).is_some())
        .copied()
        .collect();
    let line_w = pg.barline_width(sp);
    let stems: Vec<VLine> = pg
        .vlines
        .iter()
        .filter(|v| {
            l < v.x
                && v.x < r
                && v.w < line_w
                && !pg.in_frame(v.x, (v.y0 + v.y1) / 2.0)
                && v.y1 - v.y0 > 1.2 * sp
                && ((v.y1 > top - 6.0 * sp && v.y0 < bottom + 6.0 * sp)
                    || stem_of_a_far_head(v, &heads, sp))
        })
        .copied()
        .collect();
    // stem index -> its heads, each with the side it hangs from (up, down, or set across)
    let mut chords: BTreeMap<usize, Vec<(Glyph, Option<bool>)>> = BTreeMap::new();
    let mut loose = Vec::new();
    for h in &heads {
        // a whole note has no stem (one beside another note's stem is not on it)
        if smufl::head(h.code).is_some_and(|d| d >= Q::int(4)) {
            loose.push(*h);
            continue;
        }
        let (x0, x1) = (h.x0, h.x1);
        // the stem it hangs from, with its side; and any stem up or down from it
        let mut best: Option<(usize, Option<bool>)> = None;
        let (mut up_s, mut down_s): (Option<usize>, Option<usize>) = (None, None);
        for (si, s) in stems.iter().enumerate() {
            if !(s.y0 - 0.6 * sp <= h.y && h.y <= s.y1 + 0.6 * sp) {
                continue;
            }
            // (set close, a head may touch the stem of the note beside it)
            if crate::stems::of_another(h, s, &heads, &stems, sp) {
                continue;
            }
            if (s.x - x1).abs() < 0.25 * sp && s.y0 < h.y - 0.3 * sp {
                best = Some((si, Some(true))); // up: from the head's right
                up_s = Some(si);
            } else if (s.x - x0).abs() < 0.25 * sp && s.y1 > h.y + 0.3 * sp {
                best = Some((si, Some(false))); // down: from its left
                down_s = Some(si);
            } else if best.is_none()
                && ((s.x - x0).abs() < 0.25 * sp || (s.x - x1).abs() < 0.25 * sp)
            {
                best = Some((si, None)); // a head set to the other side of the stem (a second)
            }
        }
        match (up_s, down_s, best) {
            (Some(u), Some(d), _)
                if (h.y - stems[u].y0 > 2.5 * sp && stems[d].y1 - h.y > 2.5 * sp)
                    || shared_head(h, &stems[u], &stems[d], sp) =>
            {
                // one head, a stem up and a stem down: a note both voices sound
                chords.entry(u).or_default().push((*h, Some(true)));
                chords.entry(d).or_default().push((*h, Some(false)));
            }
            // a stem down from its left, and past its right the next head's stem down, running
            // on far below it (close heads in a run, stemmed down): its own
            (Some(u), Some(d), _) if stems[u].y1 - h.y > 2.0 * sp => {
                chords.entry(d).or_default().push((*h, Some(false)));
            }
            (_, _, Some((si, side))) => chords.entry(si).or_default().push((*h, side)),
            _ => loose.push(*h),
        }
    }
    let hung: BTreeSet<usize> = chords.keys().copied().collect();
    let mut out: Vec<Ev> = Vec::new();
    for (si, hs) in chords {
        let s = stems[si];
        // up when the stem runs on further above the heads than below them (a head set to the
        // stem's other side, a second, hangs from the wrong side for its own guess)
        let hi = hs.iter().map(|(h, _)| h.y).fold(f64::MAX, f64::min);
        let lo = hs.iter().map(|(h, _)| h.y).fold(f64::MIN, f64::max);
        let up = match (
            hs.iter().all(|(_, u)| *u == Some(true)),
            hs.iter().all(|(_, u)| *u == Some(false)),
        ) {
            (true, _) => true,
            (_, true) => false,
            _ => hi - s.y0 > s.y1 - lo,
        };
        // heads of two kinds on one stem (a half note and a quarter, two voices drawn on one
        // stem): a note of each kind
        // (by length: a program's alternate black head is a black head)
        let mut kinds: BTreeMap<String, Vec<Glyph>> = BTreeMap::new();
        for (h, _) in hs {
            let len = smufl::head(h.code)
                .map(|q| q.to_string())
                .unwrap_or_default();
            kinds.entry(len).or_default().push(h);
        }
        for (_, hs) in kinds {
            let (hs, beside) = unison_on_a_stem(hs, sp);
            let first = Ev::new(hs, Some(s), Some(up));
            if !beside.is_empty() {
                let mut second = Ev::new(beside, Some(s), Some(up));
                second.x = first.x;
                out.push(second);
            }
            out.push(first);
        }
    }
    loose.sort_by(|a, b| a.x0.total_cmp(&b.x0));
    for h in loose {
        // stemless: whole notes
        if smufl::head(h.code).is_none_or(|d| d < Q::int(4)) && !stemless_grace(&h, &heads, sp) {
            return Err(Untaken::new("a notehead without its stem"));
        }
        if let Some(c) = out.iter_mut().find(|c| {
            // one chord: whole notes side by side (a second sets a head beside the others),
            // not two at one place
            c.stem.is_none()
                && (c.x - h.x0).abs() < 2.0 * sp
                && !c.heads.iter().any(|o| (o.y - h.y).abs() < 0.2 * sp)
        }) {
            c.heads.push(h);
        } else {
            let mut e = Ev::new(vec![h], None, None);
            if let Some(x) = unison_beside(&out, &h, sp) {
                e.x = x;
            }
            out.push(e);
        }
    }
    ink_stems(&mut out, &stems, &hung, &heads, &pg.glyphs, sp);
    // grace notes: smaller heads, slashed when a stroke crosses the stem
    for c in out.iter_mut() {
        // a music font is set four staff spaces to the em: a head well under that is a grace
        // note's (a small staff's heads are small with it)
        if !c.heads.is_empty() && c.heads.iter().all(|h| h.size < 0.8 * 4.0 * sp) {
            let slashed = c.stem.is_some_and(|st| {
                pg.diagonals.iter().any(|d| {
                    d.0 < st.x
                        && st.x < d.2
                        && d.2 - d.0 < 1.6 * sp
                        && d.1.min(d.3) < st.y1
                        && d.1.max(d.3) > st.y0
                })
            });
            c.grace = Some(slashed);
        }
    }
    // lengths: the head, then flags or beams
    let beams: Vec<(usize, &Vec<(f64, f64)>)> = pg
        .polys
        .iter()
        .enumerate()
        .filter(|(_, p)| {
            let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
            let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
            // a beam may run over the barline, joining notes either side of it: a thin
            // four-sided shape, thin at both its ends
            let thin_at = |x: f64| {
                let ys: Vec<f64> = p
                    .iter()
                    .filter(|q| (q.0 - x).abs() < 0.3 * sp)
                    .map(|q| q.1)
                    .collect();
                let (a, b) = ys
                    .iter()
                    .fold((f64::MAX, f64::MIN), |a, &y| (a.0.min(y), a.1.max(y)));
                ys.len() >= 2 && b - a < 1.0 * sp
            };
            let over_barline = p.len() <= 5 && lo < r && hi > l && thin_at(lo) && thin_at(hi);
            // (a hairpin's line, drawn filled, is a hairline)
            ((l - 2.0 * sp < lo && hi < r + 2.0 * sp) || over_barline)
                && poly_thickness(p) > 0.2 * sp
        })
        // half a tuplet's bracket, drawn filled: it stops at its number, level with it
        .filter(|(_, p)| {
            let (lo, hi) = p
                .iter()
                .fold((f64::MAX, f64::MIN), |a, q| (a.0.min(q.0), a.1.max(q.0)));
            let (top, bot) = p
                .iter()
                .fold((f64::MAX, f64::MIN), |a, q| (a.0.min(q.1), a.1.max(q.1)));
            // (a beam is thicker than a bracket's line, its number by it or not)
            poly_thickness(p) > 0.35 * sp
                || !pg.glyphs.iter().any(|g| {
                    let y = g.y - 0.5 * sp;
                    smufl::is_tuplet_digit(g.code)
                        && top - 0.8 * sp < y
                        && y < bot + 0.8 * sp
                        && ((g.x0 - hi > -0.2 * sp && g.x0 - hi < 1.5 * sp)
                            || (lo - g.x1 > -0.2 * sp && lo - g.x1 < 1.5 * sp))
                })
        })
        .collect();
    // a tremolo's slash: short, across one stem and no other, on the stem's length
    let slashes_on = |stem: &VLine| -> Vec<usize> {
        beams
            .iter()
            .filter(|(_, p)| {
                let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
                let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
                hi - lo < 2.2 * sp
                    && lo < stem.x - 0.3 * sp
                    && hi > stem.x + 0.3 * sp
                    && poly_y_at(p, stem.x).is_some_and(|y| stem.y0 < y && y < stem.y1)
                    && !stems.iter().any(|s| {
                        (s.x - stem.x).abs() > 0.2 * sp
                            && lo < s.x
                            && s.x < hi
                            && poly_y_at(p, s.x)
                                .is_some_and(|y| s.y0 - 0.3 * sp < y && y < s.y1 + 0.3 * sp)
                    })
            })
            .map(|(i, _)| *i)
            .collect()
    };
    let two_stemmed = heads_on_two_stems(&out);
    for c in out.iter_mut() {
        let kinds: BTreeSet<u32> = c.heads.iter().map(|h| h.code).collect();
        if kinds.len() > 1 {
            return Err(Untaken::new("noteheads of two kinds on one stem"));
        }
        let slashes = c.stem.as_ref().map(slashes_on).unwrap_or_default();
        if !slashes.is_empty() && c.grace.is_none() {
            c.tremolo = Some(Trem::Single(slashes.len().min(4) as u8));
        }
        let mut base = smufl::head(*kinds.iter().next().unwrap()).unwrap();
        // (a half note's head with a second stem: the other voice's note, of its stem's length)
        let hollow_shared = base == Q::int(2)
            && c.grace.is_none()
            && c.heads.iter().all(|h| two_stemmed.contains(&head_key(h)));
        if let (Some(stem), true) = (c.stem, base == Q::ONE || hollow_shared) {
            let tip = if c.up == Some(true) { stem.y0 } else { stem.y1 };
            // the page's, not the staff's band: a flag hangs at the stem's tip, which may reach
            // past the band's edge halfway to the next staff
            // (flags added to the flag stand at the tip, the flag itself a space in for each)
            let added = added_flags(pg, &stem, c.up == Some(true), sp);
            let reach = 0.6 * sp + 1.1 * sp * added as f64;
            let mut n = pg
                .glyphs
                .iter()
                .filter(|g| {
                    (g.x0 - stem.x).abs() < 0.4 * sp
                        && ((g.y - tip).abs() < 0.6 * sp
                            || (added > 0 && inward(&stem, c.up == Some(true), g.y).abs() < reach)
                            || flag_set_in(g, &stem, c.up == Some(true), sp))
                })
                .filter_map(|g| smufl::flag(g.code))
                .max()
                .unwrap_or(0);
            if n > 0 {
                n += added;
            }
            let mut crossing = BTreeSet::new();
            for (i, p) in beams.iter().filter(|(i, _)| !slashes.contains(i)) {
                if let Some(y) = poly_y_at(p, stem.x) {
                    if stem.y0 - 0.6 * sp <= y
                        && y <= stem.y1 + 0.6 * sp
                        && (y - tip).abs() < 3.5 * sp
                        && !beam_of_another(p, &stem, c.up == Some(true), &stems, sp)
                    {
                        crossing.insert(*i);
                    }
                }
            }
            if !crossing.is_empty() {
                n = n.max(crossing.len() as u32);
                c.beam_polys = crossing;
            }
            if base == Q::ONE || n > 0 {
                base = Q::new(1, 1 << n);
            }
        }
        c.dur = base;
    }
    ink_beams_flags(
        &mut out,
        &inside,
        &beams,
        &pg.vlines,
        &slashes_on,
        (top, bottom),
        sp,
    );
    // rests
    for g in &inside {
        if let Some(d) = smufl::rest(g.code) {
            // (a half or whole rest of a third voice may hang a little further out)
            let out_to = if d >= Q::int(2) { 4.6 } else { 4.0 };
            if top - out_to * sp <= g.y && g.y <= bottom + out_to * sp {
                let mut c = Ev::new(Vec::new(), None, None);
                c.rest = Rest::Printed(*g);
                c.x = g.x0;
                c.dur = d;
                out.push(c);
            }
        }
    }
    whole_notes_part_dotted(&mut out, &inside, sp);
    // dots: right of the rightmost head (or the rest), before the next head, up to two
    let chords_now: Vec<(f64, Vec<f64>)> = out
        .iter()
        .filter(|c| c.is_note())
        .map(|c| (c.right(), c.heads.iter().map(|h| h.y).collect()))
        .collect();
    let mut dots_taken: Vec<Vec<(u64, u64)>> = Vec::new();
    let hollow = |c: &Ev| {
        c.heads
            .iter()
            .any(|h| smufl::head(h.code) == Some(Q::int(2)))
    };
    // (a dot of a head far out on ledger lines may stand past the staff's band)
    let dots_about: Vec<Glyph> = (pg.glyphs.iter())
        .filter(|g| g.code == smufl::DOT && l < g.x0 && g.x0 < r)
        .copied()
        .collect();
    let said = crate::doubt::dots_by_column(&out, &heads, &dots_about, sp);
    let mut all_taken: Vec<(u64, u64)> = Vec::new();
    let mut partial: Vec<(usize, Vec<f64>)> = Vec::new();
    for (ci, c) in out.iter_mut().enumerate() {
        let (right, ys) = match &c.rest {
            Rest::Printed(g) => (g.x1, vec![g.y]),
            _ => (c.right(), c.heads.iter().map(|h| h.y).collect()),
        };
        // the next head at the dot's height (another voice's note lower down, just after this
        // one, does not stand between it and its dot)
        let next = |y: f64| {
            heads
                .iter()
                .filter(|h| h.x0 > right - 0.1 * sp && (h.y - y).abs() < 1.0 * sp)
                .map(|h| h.x0)
                .fold(1e18, f64::min)
        };
        let its_dots: Vec<&Glyph> = inside
            .iter()
            .filter(|g| {
                g.code == smufl::DOT
                    && 0.0 < g.x0 - right
                    && g.x0 - right < 1.4 * sp
                    && g.x0 < next(g.y)
                    && ys.iter().any(|y| (g.y - y).abs() < 0.8 * sp)
                    && !dot_of_nearer(&chords_now, right, &ys, g, &inside, sp)
            })
            .collect();
        // (a dot by a half note's head is the half note's: the voice that shares the head on a
        // beamed or flagged stem has its stem's length)
        let its_dots = match c.is_note() && c.dur < Q::ONE && hollow(c) {
            true => Vec::new(),
            false => its_dots,
        };
        dots_taken.push(its_dots.iter().map(|g| head_key(g)).collect());
        // (a dotted chord dots every head, each dot in a space of its own)
        let first = its_dots.iter().map(|g| g.x0).fold(f64::MAX, f64::min);
        let in_first = its_dots.iter().filter(|g| g.x0 - first < 0.3 * sp).count();
        c.dots_partial = c.heads.len() >= 2 && in_first > 0 && in_first < c.heads.len();
        let mut ds: Vec<i64> = its_dots
            .iter()
            .map(|g| g.x0.round() as i64)
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        ds.sort();
        let mut merged: Vec<i64> = Vec::new();
        for d in ds {
            if merged.last().is_none_or(|m| (d - m) as f64 > 0.3 * sp) {
                merged.push(d);
            }
        }
        let dots = match merged.len() {
            0 if c.is_note() => dots_past_unison(&c.heads, &heads, &inside, sp),
            n => n.min(2),
        };
        // (notes set side by side at one start: what their one column of dots says)
        all_taken.extend(its_dots.iter().map(|g| head_key(g)));
        all_taken.extend(said[ci].taken.iter().copied());
        c.doubts.extend(said[ci].doubt);
        let dots = said[ci].dots.unwrap_or(dots);
        if said[ci].dots.is_some() {
            c.dots_partial = false;
            // (a dot by a head two stems hang from, both notes took: it may be one's only)
            *dots_taken.last_mut().unwrap() = said[ci].shared.clone();
        }
        let (mut add, mut step) = (Q::ZERO, c.dur / Q::int(2));
        for _ in 0..dots {
            add += step;
            step = step / Q::int(2);
        }
        c.dur += add;
        if merged.is_empty() && said[ci].shared.is_empty() {
            dots_taken.last_mut().unwrap().clear();
        }
        // (every dot by the chord, taken or not: one left to another chord says nothing sure)
        let by: Vec<f64> = (dots_about.iter())
            .filter(|g| 0.0 < g.x0 - right && g.x0 - right < 1.4 * sp)
            .filter(|g| ys.iter().any(|y| (g.y - y).abs() < 0.8 * sp))
            .map(|g| g.y)
            .collect();
        if c.dots_partial && dots == 1 && merged.len() == 1 && by.len() == its_dots.len() {
            partial.push((ci, by));
        }
    }
    mark_shared_dots(&mut out, &dots_taken, sp);
    crate::dotways::part_by_dots(&mut out, &partial, sp);
    let others: Vec<Glyph> = (pg.glyphs.iter())
        .filter(|g| smufl::head(g.code).is_some() && l - 4.0 * sp < g.x0 && g.x0 < r)
        .filter(|g| !heads.iter().any(|h| head_key(h) == head_key(g)))
        .copied()
        .collect();
    crate::doubt::unclaimed_dots(&mut out, &inside, &others, &all_taken, (top, bottom), sp);
    // an alternating tremolo: strokes between two neighbouring notes' stems (or whole notes'
    // heads), on neither, as long as most of the way between them; the two take half their written length each
    let on_stem: BTreeSet<usize> = out
        .iter()
        .flat_map(|e| e.beam_polys.iter().copied())
        .collect();
    let mut order: Vec<usize> = (0..out.len())
        .filter(|&i| out[i].is_note() && out[i].grace.is_none())
        .collect();
    order.sort_by(|&a, &b| out[a].x.total_cmp(&out[b].x));
    // (neighbours in order, then each note and the next stemmed its way: two voices each
    // with a tremolo of their own between their notes)
    let pairs: Vec<(usize, usize, bool)> = (order.windows(2).map(|w| (w[0], w[1], true)))
        .chain(same_way_neighbours(&out, &order, sp).map(|(a, b)| (a, b, false)))
        .collect();
    for (a, b, neighbours) in pairs {
        // (of two voices' notes at the first one's place, the one as long as the second and
        // stemmed its way: a tremolo's two notes are written alike)
        let a = match neighbours {
            true => tremolo_first(&out, &order, a, b, sp),
            false => a,
        };
        if out[a].tremolo.is_some() || out[b].tremolo.is_some() {
            continue;
        }
        // (a whole note's head stands for the stem it has not: its right edge, or its left)
        let edge = |e: &Ev, right: bool| -> Option<VLine> {
            e.stem.or_else(|| {
                (e.dur >= Q::int(4)).then(|| VLine {
                    x: if right { e.right() } else { e.left() },
                    y0: e.y() - 3.0 * sp,
                    y1: e.y() + 3.0 * sp,
                    w: 0.0,
                })
            })
        };
        let (Some(sa), Some(sb)) = (edge(&out[a], true), edge(&out[b], false)) else {
            continue;
        };
        if sb.x - sa.x < 1.5 * sp {
            continue;
        }
        let strokes = beams
            .iter()
            .filter(|(i, p)| {
                let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
                let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
                let (y0, y1) = p
                    .iter()
                    .fold((f64::MAX, f64::MIN), |a, q| (a.0.min(q.1), a.1.max(q.1)));
                !on_stem.contains(i)
                    && lo > sa.x - 0.6 * sp
                    && hi < sb.x + 0.6 * sp
                    // (or short, midway between the stems: between quarters or shorter notes)
                    && (hi - lo > 0.4 * (sb.x - sa.x)
                        || (hi - lo > 0.7 * sp
                            && ((lo + hi) / 2.0 - (sa.x + sb.x) / 2.0).abs() < 0.4 * sp))
                    && y1 - y0 < 0.6 * (hi - lo) + 1.0 * sp
                    && y0 > sa.y0.min(sb.y0) - 0.5 * sp
                    && y1 < sa.y1.max(sb.y1) + 0.5 * sp
                    // touching no stem but its two notes' (a beam of the staff above or below)
                    && !pg.vlines.iter().any(|v| {
                        (v.x - sa.x).abs() > 0.2 * sp
                            && (v.x - sb.x).abs() > 0.2 * sp
                            && lo - 0.2 * sp < v.x
                            && v.x < hi + 0.2 * sp
                            && poly_y_at(p, v.x.clamp(lo, hi))
                                .is_some_and(|y| v.y0 - 0.5 * sp < y && y < v.y1 + 0.5 * sp)
                    })
            })
            .count();
        // (a tremolo's two notes are written alike, each at the length of the whole: one
        // stroke between a quarter and a half is something else's, an arpeggio's arrow; two
        // or more are a tremolo's to a note not found, on the part's other staff)
        if strokes > 0 && out[a].dur != out[b].dur {
            if strokes > 1 {
                out[a].doubts.push(crate::doubt::TREMOLO_UNLIKE);
            }
            continue;
        }
        if strokes > 0 {
            out[a].tremolo = Some(Trem::Start(strokes.min(4) as u8));
            out[b].tremolo = Some(Trem::Stop);
            out[a].dur = out[a].dur / Q::int(2);
            out[b].dur = out[b].dur / Q::int(2);
        }
    }
    // pitches: the place on the staff, counted from the bottom line, by the clef the head stands
    // after
    let base_at = |x: f64| {
        let c = clefs
            .iter()
            .rev()
            .find(|(cx, _)| *cx < x)
            .map_or(clefs[0].1, |c| c.1);
        smufl::clef_bottom(c)
    };
    let mut accs: Vec<Glyph> = inside
        .iter()
        .filter(|g| smufl::accidental(g.code).is_some())
        .copied()
        .collect();
    let parens: Vec<Glyph> = inside
        .iter()
        .filter(|g| smufl::is_paren(g.code))
        .copied()
        .collect();
    for c in out.iter_mut() {
        c.place_of = c
            .heads
            .iter()
            .map(|h| base_at(h.x0) + ((bottom - h.y) / (sp / 2.0)).round() as i32)
            .collect();
        c.places = c
            .place_of
            .iter()
            .copied()
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
    }
    // (a unison split in two, each note with its own sign: the signs in the order of the heads)
    let unison_signs = crate::unison::split_unison_signs(&out, &mut accs, sp);
    for (ci, c) in out.iter_mut().enumerate() {
        for (hi, h) in c.heads.clone().iter().enumerate() {
            let given = unison_signs.iter().find(|u| (u.0, u.1) == (ci, hi));
            if let Some(&(_, _, g)) = given {
                let cautious = parens
                    .iter()
                    .any(|p| (p.y - h.y).abs() < 0.6 * sp && (p.x0 - g.x0).abs() < 1.5 * sp);
                c.accs.insert(
                    c.place_of[hi],
                    (smufl::accidental(g.code).unwrap(), cautious),
                );
                continue;
            }
            let mine: Vec<usize> = (0..accs.len())
                .filter(|&k| {
                    (accs[k].y - h.y).abs() < 0.3 * sp
                        // (set touching its head: a hair over it)
                        && h.x0 - accs[k].x1 >= -0.1 * sp
                        && h.x0 - accs[k].x1 < 4.0 * sp
                })
                .collect();
            if let Some(&k) = mine
                .iter()
                .max_by(|&&a, &&b| accs[a].x1.total_cmp(&accs[b].x1))
            {
                let g = accs.remove(k);
                let cautious = parens
                    .iter()
                    .any(|p| (p.y - h.y).abs() < 0.6 * sp && (p.x0 - g.x0).abs() < 1.5 * sp);
                c.accs.insert(
                    c.place_of[hi],
                    (smufl::accidental(g.code).unwrap(), cautious),
                );
            }
        }
    }
    // (a sign in parentheses of the text font is a suggestion said in words, not the note's)
    let in_words = |g: &Glyph| {
        pg.letters.iter().any(|c| {
            (c.base - g.y).abs() < 1.5 * sp
                && ((c.ch == '(' && (g.x0 - c.x1).abs() < 0.6 * sp)
                    || (c.ch == ')' && (c.x0 - g.x1).abs() < 0.6 * sp))
        })
    };
    let mut said = Vec::new();
    accs.retain(|g| {
        let words = in_words(g);
        if words {
            said.push(*g);
        }
        !words
    });
    editorial_signs(&mut out, &mut accs, &inside, bottom, sp);
    accs.append(&mut said);
    crate::doubt::unclaimed_signs(&mut out, &accs, sp);
    if out.iter().any(|c| unison_on_one_stem(c, sp)) {
        return Err(Untaken::new("two heads at one place on one stem"));
    }
    out.sort_by(|a, b| a.x.total_cmp(&b.x).then((!a.is_note()).cmp(&!b.is_note())));
    place_tuplets(pg, &inside, staff, l, r, sp, &mut out);
    Ok(out)
}

/// An editorial accidental (musica ficta) is printed over its note, above the staff, not
/// before it: a sign left unclaimed, above the top line, centred over a head and the nearest
/// head there, is that head's. The head above all the chord's others takes it; one the chord
/// has a sign for already doesn't. Not a sign under the staff (figured bass), or one over an
/// ornament or articulation (a trill's). An edition sets these signs small as often as not
/// (Sibelius's, in its text font): a small one is a note's where no ornament or articulation
/// stands anywhere about it, nor a grace note: an ornament's own sign is small too, set beside or
/// under it, and so is a grace note's.
fn editorial_signs(out: &mut [Ev], accs: &mut Vec<Glyph>, inside: &[Glyph], bottom: f64, sp: f64) {
    let top = bottom - 4.0 * sp;
    let marks: Vec<&Glyph> = inside
        .iter()
        .filter(|m| (0xE4A0..=0xE4FF).contains(&m.code) || (0xE560..=0xE5FF).contains(&m.code))
        .collect();
    accs.retain(|g| {
        if g.y >= top - 0.5 * sp {
            return true;
        }
        let mid = (g.x0 + g.x1) / 2.0;
        // the heads it stands over, by how far
        let mut under: Vec<(f64, usize, usize)> = Vec::new();
        for (ci, c) in out.iter().enumerate() {
            if !c.is_note() || c.grace.is_some() {
                continue;
            }
            for (hi, h) in c.heads.iter().enumerate() {
                let off = h.y - g.y;
                if ((h.x0 + h.x1) / 2.0 - mid).abs() < 0.6 * sp && sp <= off && off < 6.0 * sp {
                    under.push((off, ci, hi));
                }
            }
        }
        under.sort_by(|a, b| a.0.total_cmp(&b.0));
        let Some(&(_, ci, hi)) = under.first() else {
            return true;
        };
        let h = out[ci].heads[hi];
        let between = marks
            .iter()
            .any(|m| ((m.x0 + m.x1) / 2.0 - mid).abs() < 1.0 * sp && g.y < m.y && m.y < h.y);
        // (or a grace note: its sign is small, and the note may not have taken it)
        let about = marks
            .iter()
            .any(|m| ((m.x0 + m.x1) / 2.0 - mid).abs() < 2.5 * sp && (m.y - g.y).abs() < 2.5 * sp)
            || out.iter().any(|c| {
                c.grace.is_some()
                    && c.heads
                        .iter()
                        .any(|n| ((n.x0 + n.x1) / 2.0 - mid).abs() < 4.0 * sp)
            });
        if between || (g.size < 0.85 * h.size && about) {
            return true;
        }
        let c = &mut out[ci];
        let outer = c.heads.iter().all(|h| h.y >= c.heads[hi].y);
        let place = c.place_of[hi];
        if !outer || c.accs.contains_key(&place) {
            return true;
        }
        c.accs
            .insert(place, (smufl::accidental(g.code).unwrap(), false));
        false
    });
}

/// A tuplet's number as printed (`3`, `5`, `3:2`): its actual and normal notes. A number alone
/// stands for the power of two below it (3 in the time of 2, 5 of 4, 7 of 4), or for half again
/// as many when it is one (2 in the time of 3, 4 of 6).
pub fn tuplet_ratio(text: &str) -> Option<(u32, u32)> {
    let (a, n) = match text.split_once(':') {
        Some((a, n)) => (a.trim().parse().ok()?, Some(n.trim().parse().ok()?)),
        None => (text.trim().parse::<u32>().ok()?, None),
    };
    if !(2..=32).contains(&a) {
        return None;
    }
    let n = n.unwrap_or_else(|| {
        if a.is_power_of_two() {
            a * 3 / 2
        } else {
            1 << (31 - a.leading_zeros())
        }
    });
    (n > 0).then_some((a, n))
}

static NEXT_GROUP: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(1);

/// A new tuplet group's number.
pub(crate) fn next_group() -> usize {
    NEXT_GROUP.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
}

/// A tuplet's number: its text, left and right edges, and the height of its middle.
struct Number {
    text: String,
    x0: f64,
    x1: f64,
    y: f64,
    /// Set in the band of the staff beside (between the two): this staff's only if near its notes.
    borrowed: bool,
}

/// A tuplet's notes: its ratio, their indices, how wide it is, and how far its number stands
/// from them.
type Group = ((u32, u32), Vec<usize>, f64, f64);

/// Tuplets: a number over or under its notes, set in the music font or as text, in the bracket
/// it breaks or on the beam of its notes. Each of its notes lasts its ratio of what it shows.
fn place_tuplets(
    pg: &Page,
    inside: &[Glyph],
    staff: &Staff,
    l: f64,
    r: f64,
    sp: f64,
    out: &mut [Ev],
) {
    let mut nums: Vec<Number> = Vec::new();
    let digit = |g: &Glyph| smufl::is_tuplet_digit(g.code) || g.code == 0xE88A;
    // how far from the staff a number may stand: 7 spaces, or past its notes' stems and beams
    // where they reach farther (notes high on ledger lines, stemmed down below the staff)
    let (reach_top, reach_bottom) = out.iter().fold(
        (staff.top() - 7.0 * sp, staff.bottom() + 7.0 * sp),
        |(lo, hi), e| {
            let ys = e.stem.iter().flat_map(|s| [s.y0, s.y1]).chain([e.y()]);
            ys.fold((lo, hi), |(lo, hi), y| {
                (lo.min(y - 3.0 * sp), hi.max(y + 3.0 * sp))
            })
        },
    );
    let mine = |g: &Glyph| {
        inside
            .iter()
            .any(|h| h.x0 == g.x0 && h.y == g.y && h.code == g.code)
    };
    let mut ds: Vec<(&Glyph, bool)> = inside
        .iter()
        .filter(|g| digit(g))
        .map(|g| (g, false))
        .collect();
    // a number between two staves may be either's
    ds.extend(
        pg.glyphs
            .iter()
            .filter(|g| digit(g) && l < g.x0 && g.x0 < r && !mine(g))
            .filter(|g| g.y > reach_top && g.y < reach_bottom)
            .map(|g| (g, true)),
    );
    ds.sort_by(|a, b| a.0.x0.total_cmp(&b.0.x0));
    for (g, borrowed) in ds {
        let ch = if g.code == 0xE88A {
            ':'
        } else {
            char::from_digit(g.code - 0xE880, 10).unwrap_or('?')
        };
        match nums.last_mut() {
            Some(n)
                if (g.y - 0.5 * sp - n.y).abs() < 0.3 * sp
                    && g.x0 - n.x1 < 0.4 * sp
                    && g.x0 > n.x0 =>
            {
                n.text.push(ch);
                n.x1 = g.x1;
            }
            _ => nums.push(Number {
                text: ch.to_string(),
                x0: g.x0,
                x1: g.x1,
                y: g.y - 0.5 * sp,
                borrowed,
            }),
        }
    }
    let words = crate::words::words_of(pg);
    for w in &words {
        let cx = (w.x0 + w.x1) / 2.0;
        // a number run on with other text is a chord symbol's (C7/E) or a word's (not with much
        // smaller text: a lyric beside a bracket's number)
        let joined = words.iter().any(|v| {
            !std::ptr::eq(v, w)
                && v.size > 0.5 * w.size
                && (v.base - w.base).abs() < 0.6 * w.size
                && (v.x0 - w.x1).max(w.x0 - v.x1) < 0.3 * w.size
        });
        if joined {
            continue;
        }
        if !(l < cx && cx < r)
            || w.base < reach_top
            || w.base > reach_bottom
            || w.size > 2.5 * sp
            || w.text.len() > 5
        {
            continue;
        }
        // (a digit that is no ratio, a 1 or a 0, is kept too: it tells fingering)
        if w.text.chars().all(|c| c.is_ascii_digit() || c == ':') && !w.text.starts_with(':') {
            nums.push(Number {
                text: w.text.clone(),
                x0: w.x0,
                x1: w.x1,
                y: w.base - 0.35 * w.size,
                borrowed: false,
            });
        }
    }
    nums.retain(|n| !by_frame(pg, n, sp));
    // each number's notes; the widest group first (an outer tuplet holds the inner)
    let mut groups: Vec<Group> = Vec::new();
    // notes whose voice is not the one their stem says (turned in a tuplet of the other's)
    let mut turned: Vec<(usize, bool, usize)> = Vec::new();
    // the numbers standing on a beam: (beam, text, left edge, height)
    let mut on_beam: Vec<(usize, String, f64, f64)> = Vec::new();
    // each group's beam, where it is a beam's
    let mut group_beam: Vec<Option<usize>> = Vec::new();
    // the numbers that group nothing (no bracket, and no beam whose notes they divide), and each
    // group's number's middle
    let mut loose: Vec<(u32, u32, f64, bool)> = Vec::new();
    let mut group_cx: Vec<(f64, bool)> = Vec::new();
    for n in nums {
        let ratio = tuplet_ratio(&n.text);
        let span = tuplet_span(pg, &n, l, r, sp, out);
        if let (Some(ratio), None) = (ratio, &span) {
            // (this staff's own: not out between two staves, where it may be the other's, and
            // by some note of this one)
            let cx = (n.x0 + n.x1) / 2.0;
            let by = out.iter().filter(|e| e.grace.is_none()).any(|e| {
                let ys = e.stem.iter().flat_map(|s| [s.y0, s.y1]).chain([e.y()]);
                (e.x + 0.6 * sp - cx).abs() < 4.0 * sp
                    && ys.into_iter().any(|y| (y - n.y).abs() < 3.0 * sp)
            });
            loose.push((ratio.0, ratio.1, cx, by && !n.borrowed));
        }
        let mut pending: Vec<(usize, bool)> = Vec::new();
        if let Some((_, Some(b))) = span {
            on_beam.push((b, n.text.clone(), n.x0, n.y));
        }
        let Some(ratio) = ratio else {
            continue;
        };
        let Some((span, beam)) = span else {
            continue;
        };
        // on a beam, its notes (and rests among them), not another voice's beside them
        let mut members: Vec<usize> = (0..out.len())
            .filter(|&i| out[i].grace.is_none() && span.0 <= out[i].x && out[i].x <= span.1)
            .filter(|&i| {
                beam.is_none_or(|b| {
                    if out[i].is_note() {
                        out[i].beam_polys.contains(&b)
                    } else {
                        // a rest between them; one at an end is another voice's
                        span.0 + 0.6 * sp < out[i].x && out[i].x < span.1 - 0.6 * sp
                    }
                })
            })
            .collect();
        if beam.is_none() && hooked_away(pg, &n, staff, (span.0 + 1.2 * sp, span.1 - 0.1 * sp), sp)
        {
            continue;
        }
        if beam.is_none() {
            members = beamed_out_of(out, &members, span);
        }
        // two voices under it: the notes whose stems point to the number
        let ups = members.iter().filter(|&&i| out[i].up == Some(true)).count();
        let downs = members
            .iter()
            .filter(|&&i| out[i].up == Some(false))
            .count();
        // (two voices sound together: an up stem and a down at one place, or a head apart; a lone
        // note with its stem turned is one voice's)
        let together = members.iter().any(|&i| {
            members.iter().any(|&j| {
                out[i].up == Some(true)
                    && out[j].up == Some(false)
                    && (out[i].x - out[j].x).abs() < 1.6 * sp
            })
        }) || members.iter().any(|&i| rest_on(out, &members, i, sp));
        if ups > 0 && downs > 0 && together {
            let heads_y = members
                .iter()
                .filter(|&&i| out[i].is_note())
                .map(|&i| out[i].y())
                .sum::<f64>()
                / (ups + downs) as f64;
            let want = n.y < heads_y;
            // a rest is the voice on its side of the heads; a note stemmed away, unbeamed, with
            // none of the other voice beside it is this voice's, its stem turned
            let all = members.clone();
            let partnered = |i: usize| {
                all.iter().any(|&j| {
                    out[j].is_note()
                        && out[j].up.is_some()
                        && out[j].up != out[i].up
                        && (out[j].x - out[i].x).abs() < 1.6 * sp
                })
            };
            members.retain(|&i| match out[i].up {
                // (a beamed note's beam says its voice)
                Some(u) => {
                    u == want
                        || (!partnered(i)
                            && !rest_on(out, &all, i, sp)
                            && out[i].beam_polys.is_empty())
                }
                None => out[i].is_note() || (out[i].y() < heads_y) == want,
            });
            pending.extend(
                members
                    .iter()
                    .copied()
                    .filter(|&i| out[i].up == Some(!want))
                    .map(|i| (i, want)),
            );
        }
        drop_held_beside(out, &mut members, n.y, sp);
        // a rest at a note's place is the other voice's, if the note is the nearer the number
        let near = |i: usize| (out[i].y() - n.y).abs();
        let all = members.clone();
        members.retain(|&i| {
            out[i].is_note()
                || !all.iter().any(|&j| {
                    out[j].is_note() && (out[j].x - out[i].x).abs() < 0.5 * sp && near(j) < near(i)
                })
        });
        if members.is_empty() {
            continue;
        }
        // how far the number stands from its notes: their heads or stem ends
        let gap = members
            .iter()
            .flat_map(|&i| {
                let e = &out[i];
                let mut ys = vec![e.y()];
                if let Some(st) = &e.stem {
                    ys.extend([st.y0, st.y1]);
                }
                ys
            })
            .map(|y| (y - n.y).abs())
            .fold(f64::MAX, f64::min);
        if n.borrowed && gap > 2.5 * sp {
            continue;
        }
        // (a note is turned only by a group that is kept)
        turned.extend(pending.into_iter().map(|(i, u)| (i, u, groups.len())));
        groups.push((ratio, members, span.1 - span.0, gap));
        group_beam.push(beam);
        group_cx.push(((n.x0 + n.x1) / 2.0, n.borrowed));
    }
    // fingering: digits side by side on one beam, at one height, not all one number (a tuplet
    // has one number to its beam, or the same again over each of its parts: 3 3)
    let fingered = |b: usize| {
        let here: Vec<&(usize, String, f64, f64)> = on_beam.iter().filter(|o| o.0 == b).collect();
        here.iter().any(|a| {
            here.iter()
                .any(|c| a.1 != c.1 && (a.3 - c.3).abs() < 1.0 * sp && (a.2 - c.2).abs() > 0.8 * sp)
        })
    };
    let mut keep: Vec<bool> = group_beam
        .iter()
        .map(|b| b.is_none_or(|b| !fingered(b)))
        .collect();
    // a tuplet holds its number of one note value: what its notes show, the tuplets inside it
    // taken, divides by its number into a power of two (five eighths, or a quarter and an eighth
    // under 3; not one half rest under 3, nor four eighths under 5)
    for g in 0..groups.len() {
        let (ratio, members, _, _) = &groups[g];
        let shown: Q = members
            .iter()
            .map(|&i| {
                groups
                    .iter()
                    .enumerate()
                    .filter(|&(h, gh)| {
                        h != g
                            && keep[h]
                            && gh.1.contains(&i)
                            && gh.1.len() < members.len()
                            && gh.1.iter().all(|j| members.contains(j))
                    })
                    .fold(out[i].dur, |d, (_, gh)| {
                        d * Q::new(gh.0 .1 as i64, gh.0 .0 as i64)
                    })
            })
            .sum();
        // (one note alone may be a tuplet in a bracket of its own, not on a beam)
        let few = members.len() < 2 && (group_beam[g].is_some() || !out[members[0]].is_note());
        if few || !(shown / Q::int(ratio.0 as i64)).is_power_of_two() {
            if keep[g] && group_beam[g].is_some() {
                loose.push((ratio.0, ratio.1, group_cx[g].0, !group_cx[g].1));
            }
            keep[g] = false;
        }
    }
    for n in loose {
        let near = |e: &Ev| (e.x + 0.6 * sp - n.2).abs();
        if let Some(e) = out
            .iter_mut()
            .filter(|e| e.grace.is_none())
            .min_by(|a, b| near(a).total_cmp(&near(b)))
        {
            e.loose.push(n);
        }
    }
    // (each kept group's place among the groups first found)
    let mut ids: Vec<usize> = (0..groups.len()).filter(|&g| keep[g]).collect();
    let groups: Vec<Group> = groups
        .into_iter()
        .zip(keep)
        .filter(|g| g.1)
        .map(|g| g.0)
        .collect();
    // one number to a group of notes: of two over the same notes with one ratio (another staff's
    // number between the staves), the nearer
    let mut keep = vec![true; groups.len()];
    for a in 0..groups.len() {
        for b in 0..groups.len() {
            let (ga, gb) = (&groups[a], &groups[b]);
            if a != b
                && ga.0 == gb.0
                && ga.1.iter().any(|i| gb.1.contains(i))
                && (gb.3 < ga.3 || (gb.3 == ga.3 && b < a))
            {
                keep[a] = false;
            }
        }
    }
    let mut kept = keep.iter();
    ids.retain(|_| *kept.next().unwrap_or(&false));
    let mut groups: Vec<_> = groups
        .into_iter()
        .zip(keep)
        .filter(|g| g.1)
        .map(|g| g.0)
        .collect();
    groups.sort_by(|a, b| b.2.total_cmp(&a.2));
    for (i, up, g) in turned {
        if ids.contains(&g) {
            out[i].up = Some(up);
        }
    }
    for (ratio, members, _, _) in groups {
        let id = NEXT_GROUP.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        for i in members {
            let e = &mut out[i];
            e.tuplets.push((ratio.0, ratio.1, id));
            e.dur = e.dur * Q::new(ratio.1 as i64, ratio.0 as i64);
        }
    }
}

/// A stemmed note of `members` with a printed rest at its place: two voices, the rest the other's.
fn rest_on(out: &[Ev], members: &[usize], i: usize, sp: f64) -> bool {
    out[i].is_note()
        && out[i].up.is_some()
        && members.iter().any(|&j| {
            matches!(out[j].rest, Rest::Printed(_)) && (out[j].x - out[i].x).abs() < 0.6 * sp
        })
}

/// Under a tuplet's number at the ends of its notes' stems, a note with no stem (a whole note)
/// struck with one of them is another voice's, held through the tuplet: not one of its notes;
/// and so is a rest standing a space or more past their heads, away from the number. A note with
/// no stem struck with a rest left among its notes is the other voice's too: the tuplet starts
/// (or ends) with that rest.
fn drop_held_beside(out: &[Ev], members: &mut Vec<usize>, num_y: f64, sp: f64) {
    let stemmed: Vec<usize> = members
        .iter()
        .copied()
        .filter(|&i| out[i].is_note() && out[i].stem.is_some())
        .collect();
    let toward = |e: &Ev| match e.up {
        Some(true) => num_y < e.y(),
        Some(false) => num_y > e.y(),
        None => false,
    };
    if stemmed.is_empty() || !stemmed.iter().all(|&i| toward(&out[i])) {
        return;
    }
    let ys = stemmed
        .iter()
        .flat_map(|&i| out[i].heads.iter().map(|h| h.y).chain([out[i].y()]));
    let (top, bottom) = ys.fold((f64::MAX, f64::MIN), |(a, b), y| (a.min(y), b.max(y)));
    let above = num_y < top;
    members.retain(|&i| {
        let e = &out[i];
        e.is_note()
            || !matches!(e.rest, Rest::Printed(_))
            || if above {
                e.y() < bottom + 1.0 * sp
            } else {
                e.y() > top - 1.0 * sp
            }
    });
    let rests: Vec<usize> = members
        .iter()
        .copied()
        .filter(|&i| matches!(out[i].rest, Rest::Printed(_)))
        .collect();
    members.retain(|&i| {
        !(out[i].is_note()
            && out[i].stem.is_none()
            && stemmed
                .iter()
                .chain(&rests)
                .any(|&j| (out[j].x - out[i].x).abs() < 1.0 * sp))
    });
}

/// The stretch of the bar a tuplet's number covers: its bracket's, or its beam's notes'.
/// On a beam, the beam too.
fn tuplet_span(
    pg: &Page,
    n: &Number,
    l: f64,
    r: f64,
    sp: f64,
    out: &[Ev],
) -> Option<((f64, f64), Option<usize>)> {
    let cx = (n.x0 + n.x1) / 2.0;
    // a bracket: lines at the number's middle (level, or sloped with its notes), broken for it
    // or under it
    // (or filled: a thin shape with its hook, which is no note's beam)
    let beams: std::collections::BTreeSet<usize> = out
        .iter()
        .flat_map(|e| e.beam_polys.iter().copied())
        .collect();
    let filled = pg.polys.iter().enumerate().filter_map(|(i, p)| {
        if beams.contains(&i) {
            return None;
        }
        let (x0, x1) = p
            .iter()
            .fold((f64::MAX, f64::MIN), |a, q| (a.0.min(q.0), a.1.max(q.0)));
        let (lo, hi) = p
            .iter()
            .fold((f64::MAX, f64::MIN), |a, q| (a.0.min(q.1), a.1.max(q.1)));
        // its height at each end (sloped with its notes); the hook is at the outer end
        let end = |at: f64| {
            let ys: Vec<f64> = p
                .iter()
                .filter(|q| (q.0 - at).abs() < 0.3 * sp)
                .map(|q| q.1)
                .collect();
            ys.iter().sum::<f64>() / ys.len().max(1) as f64
        };
        // (short halves, sloped with the beam and hooked, are not much longer than high)
        (hi - lo < 1.5 * sp && x1 - x0 >= sp && x1 - x0 > 1.2 * (hi - lo))
            .then(|| (x0, end(x0), x1, end(x1)))
    });
    let segs = pg
        .hlines
        .iter()
        .map(|h| (h.x0, h.y, h.x1, h.y))
        .chain(
            pg.diagonals
                .iter()
                .filter(|d| (d.3 - d.1).abs() < 0.5 * (d.2 - d.0))
                .map(|d| (d.0, d.1, d.2, d.3)),
        )
        .chain(filled);
    let mut span: Option<(f64, f64)> = None;
    for (x0, y0, x1, y1) in segs {
        if x1 - x0 < 0.5 * sp || x1 - x0 > r - l + 2.0 * sp {
            continue;
        }
        // a chord box's fret, its strings crossing it, is no bracket (its fret number beside it)
        let level = |x: f64| y0 + (y1 - y0) * ((x - x0) / (x1 - x0)).clamp(0.0, 1.0);
        let crossed = pg
            .vlines
            .iter()
            .filter(|v| {
                x0 + 0.3 * sp < v.x
                    && v.x < x1 - 0.3 * sp
                    && v.y0 < level(v.x) - 0.2 * sp
                    && v.y1 > level(v.x) + 0.2 * sp
            })
            .count();
        if crossed >= 3 {
            continue;
        }
        // its height where it meets the number
        let at = |x: f64| y0 + (y1 - y0) * ((x - x0) / (x1 - x0)).clamp(0.0, 1.0);
        let meets = if x1 > n.x0 - 1.0 * sp && x1 < n.x1 + 0.5 * sp {
            Some(y1)
        } else if x0 < n.x1 + 1.0 * sp && x0 > n.x0 - 0.5 * sp {
            Some(y0)
        } else if x0 < n.x0 && x1 > n.x1 {
            Some(at(cx))
        } else {
            None
        };
        if meets.is_some_and(|y| (y - n.y).abs() < 0.8 * sp) {
            span = Some(match span {
                Some((a, b)) => (a.min(x0), b.max(x1)),
                None => (x0, x1),
            });
        }
    }
    if let Some((a, b)) = span {
        // (its notes' heads start inside it: the next note's, just past its end, is not one; its
        // first stemmed up, its stem where the bracket starts, its head a head's width before)
        let head_w = out
            .iter()
            .flat_map(|e| e.heads.iter())
            .map(|h| h.x1 - h.x0)
            .fold(0.0, f64::max);
        return Some(((a - (1.2 * sp).max(head_w + 0.1 * sp), b + 0.1 * sp), None));
    }
    if let Some((a, b)) = hooked_bracket(pg, n, sp) {
        return Some(((a - 1.2 * sp, b + 0.1 * sp), None));
    }
    // the beam it stands on: the notes the beam nearest it joins
    let dist = |b: usize| -> f64 {
        let p = &pg.polys[b];
        let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
        let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
        if cx < lo - 0.5 * sp || cx > hi + 0.5 * sp {
            return 1e9;
        }
        poly_y_at(p, cx.clamp(lo, hi)).map_or(1e9, |by| (by - n.y).abs())
    };
    // beyond the beam from its notes' heads (over a beam over them, or under one under them)
    let beyond = |b: usize| -> bool {
        let p = &pg.polys[b];
        let lo = p.iter().map(|q| q.0).fold(f64::MAX, f64::min);
        let hi = p.iter().map(|q| q.0).fold(f64::MIN, f64::max);
        let heads: Vec<f64> = out
            .iter()
            .filter(|e| e.beam_polys.contains(&b))
            .map(|e| e.y())
            .collect();
        let Some(by) = poly_y_at(p, cx.clamp(lo, hi)) else {
            return false;
        };
        let hy = heads.iter().sum::<f64>() / heads.len().max(1) as f64;
        (n.y - by) * (by - hy) > 0.0
    };
    let mut near: Vec<usize> = out
        .iter()
        .filter(|e| e.is_note())
        .flat_map(|e| e.beam_polys.iter().copied())
        .filter(|&b| dist(b) < 3.0 * sp || (dist(b) < 4.5 * sp && beyond(b)))
        .collect();
    near.sort();
    near.dedup();
    // of beams one over another (a 16th's under an eighth's), the one whose notes it is centred
    // over, nearer first; and of those the first whose notes its number divides (three 16ths
    // under 3, not with the eighth after them on the same first beam)
    let off = |b: usize| {
        let on: Vec<&Ev> = out.iter().filter(|e| e.beam_polys.contains(&b)).collect();
        let lo = on.iter().map(|e| e.x).fold(f64::MAX, f64::min);
        let hi = on.iter().map(|e| e.right()).fold(f64::MIN, f64::max);
        ((lo + hi) / 2.0 - cx).abs() + 0.3 * dist(b)
    };
    near.sort_by(|&a, &b| off(a).total_cmp(&off(b)));
    let divides = |b: usize| {
        tuplet_ratio(&n.text).is_some_and(|(a, _)| {
            let shown: Q = out
                .iter()
                .filter(|e| e.grace.is_none() && e.beam_polys.contains(&b))
                .map(|e| e.dur)
                .sum();
            (shown / Q::int(a as i64)).is_power_of_two()
        })
    };
    let beam = near
        .iter()
        .copied()
        .find(|&b| divides(b))
        .or(near.first().copied())?;
    let xs: Vec<f64> = out
        .iter()
        .filter(|e| e.beam_polys.contains(&beam))
        .map(|e| e.x)
        .collect();
    Some((
        (
            xs.iter().cloned().fold(f64::MAX, f64::min) - 0.1 * sp,
            xs.iter().cloned().fold(f64::MIN, f64::max) + 0.1 * sp,
        ),
        Some(beam),
    ))
}

/// A bracket's notes less those at its ends beamed only to notes outside it: a head just
/// past the bracket's end (or before its start) that begins (or ends) the next group's beam.
fn beamed_out_of(out: &[Ev], members: &[usize], span: (f64, f64)) -> Vec<usize> {
    let inside = |j: usize| span.0 <= out[j].x && out[j].x <= span.1;
    members
        .iter()
        .copied()
        .filter(|&i| {
            let mates: Vec<usize> = (0..out.len())
                .filter(|&j| {
                    j != i
                        && out[j]
                            .beam_polys
                            .iter()
                            .any(|b| out[i].beam_polys.contains(b))
                })
                .collect();
            mates.is_empty() || mates.iter().any(|&j| inside(j))
        })
        .collect()
}

/// A bracket out between two staves whose hooks turn away from this staff (up, over it; down,
/// under it): it is the other staff's notes' bracket.
fn hooked_away(pg: &Page, n: &Number, staff: &Staff, ends: (f64, f64), sp: f64) -> bool {
    let over = n.y < staff.top();
    if !over && n.y < staff.bottom() {
        return false;
    }
    // the bracket's line ends: where its hooks meet it
    let line_ends: Vec<(f64, f64)> = pg
        .hlines
        .iter()
        .flat_map(|h| [(h.x0, h.y), (h.x1, h.y)])
        .chain(pg.diagonals.iter().flat_map(|d| [(d.0, d.1), (d.2, d.3)]))
        .filter(|e| (e.1 - n.y).abs() < 1.5 * sp)
        .collect();
    // each hook's end at the bracket: its bottom (the hook turned up) or its top
    let turned: Vec<bool> = pg
        .vlines
        .iter()
        .filter(|v| {
            ((v.x - ends.0).abs() < 0.3 * sp || (v.x - ends.1).abs() < 0.3 * sp)
                && (0.3 * sp..1.6 * sp).contains(&(v.y1 - v.y0))
        })
        .filter_map(|v| {
            let meets = |y: f64| {
                line_ends
                    .iter()
                    .any(|e| (e.0 - v.x).abs() < 0.3 * sp && (e.1 - y).abs() < 0.3 * sp)
                    || (line_ends.is_empty() && (y - n.y).abs() < 0.4 * sp)
            };
            match (meets(v.y0), meets(v.y1)) {
                (false, true) => Some(true),
                (true, false) => Some(false),
                _ => None,
            }
        })
        .collect();
    !turned.is_empty() && turned.iter().all(|&up| up == over)
}

/// A guitar chord frame's fret number: beside its top left corner, no tuplet's.
fn by_frame(pg: &Page, n: &Number, sp: f64) -> bool {
    pg.frames.iter().any(|f| {
        n.x1 > f.0 - 1.5 * sp && n.x0 < f.0 + 0.3 * sp && n.y > f.1 - 1.5 * sp && n.y < f.3
    })
}

/// A bracket too short for its lines to show: only its hooks, one each side of its number and
/// close to it, their ends level with its middle (a tuplet over one or two notes).
fn hooked_bracket(pg: &Page, n: &Number, sp: f64) -> Option<(f64, f64)> {
    let hooks: Vec<&VLine> = pg
        .vlines
        .iter()
        .filter(|v| {
            let len = v.y1 - v.y0;
            (0.4 * sp..1.6 * sp).contains(&len)
                && v.w < 0.3 * sp
                && !pg.in_frame(v.x, (v.y0 + v.y1) / 2.0)
                && ((v.y0 - n.y).abs() < 0.4 * sp || (v.y1 - n.y).abs() < 0.4 * sp)
        })
        .collect();
    // both hooks turned the same way (from the number toward the notes)
    let down = |v: &VLine| (v.y0 - n.y).abs() < (v.y1 - n.y).abs();
    let left = hooks
        .iter()
        .filter(|v| v.x < n.x0 + 0.1 * sp && v.x > n.x0 - 1.5 * sp)
        .max_by(|a, b| a.x.total_cmp(&b.x))?;
    let right = hooks
        .iter()
        .filter(|v| v.x > n.x1 - 0.1 * sp && v.x < n.x1 + 1.5 * sp && down(v) == down(left))
        .min_by(|a, b| a.x.total_cmp(&b.x))?;
    Some((left.x, right.x))
}

fn total(evs: &[Ev]) -> Q {
    evs.iter().map(|e| e.takes()).sum()
}

/// The first note of a tremolo between two notes, the second being `b`: `a`, or the note of
/// another voice at `a`'s place that is as long as `b` where `a` is not, stemmed `b`'s way
/// before one that is not.
/// Each stemmed note (in `order`, by x) and the next note right of it stemmed its way.
fn same_way_neighbours<'a>(
    out: &'a [Ev],
    order: &'a [usize],
    sp: f64,
) -> impl Iterator<Item = (usize, usize)> + 'a {
    order.iter().enumerate().filter_map(move |(k, &a)| {
        let up = out[a].up?;
        out[a].stem?;
        let b = order[k + 1..]
            .iter()
            .copied()
            .find(|&b| out[b].x > out[a].x + 0.5 * sp && out[b].up == Some(up))?;
        Some((a, b))
    })
}

fn tremolo_first(out: &[Ev], order: &[usize], a: usize, b: usize, sp: f64) -> usize {
    let unlike = |k: usize| (out[k].dur != out[b].dur, out[k].up != out[b].up);
    order
        .iter()
        .copied()
        .filter(|&k| k != b && (out[k].x - out[a].x).abs() < 0.6 * sp)
        .filter(|&k| out[k].tremolo.is_none() && unlike(k) < unlike(a))
        .min_by_key(|&k| unlike(k))
        .unwrap_or(a)
}

const TWO_VOICES: &str =
    "two voices that do not each fill the bar (a voice entering later, or an unseen rest)";

/// Dots two voices' notes at one place both took (`Ev::dots_shared`: one head with two stems and
/// a dot, a dotted quarter and a quarter in unison): where the bar does not read with both
/// dotted, each such pair is tried with the dots one note's alone. The bar so read, if one way
/// only of giving out the dots fills its voices.
pub fn dots_of_one_voice(
    events: &[Ev],
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Option<(Vec<Ev>, Vec<Vec<Ev>>)> {
    let mut pairs: Vec<(usize, usize)> = Vec::new();
    for i in 0..events.len() {
        for j in i + 1..events.len() {
            let (a, b) = (&events[i], &events[j]);
            if a.dots_shared > 0
                && b.dots_shared > 0
                && a.up != b.up
                && (a.x - b.x).abs() < 1.5 * sp
                && !pairs
                    .iter()
                    .any(|p| [p.0, p.1].iter().any(|k| *k == i || *k == j))
            {
                pairs.push((i, j));
            }
        }
    }
    if pairs.is_empty() || pairs.len() > 4 {
        return None;
    }
    let undotted = |e: &Ev| match e.dots_shared {
        2 => e.dur * Q::new(4, 7),
        _ => e.dur * Q::new(2, 3),
    };
    // each pair: both dotted (0), the first alone (1), the second alone (2). First as two
    // voices by their stems; then, with the dots given out and so sure, as more voices too
    // (`voices_by_a_full_one`), both dotted among the ways
    let ways = 3usize.pow(pairs.len() as u32);
    for sure in [false, true] {
        let mut found: Option<(Vec<Ev>, Vec<Vec<Ev>>)> = None;
        for way in (if sure { 0 } else { 1 })..ways {
            let mut evs = events.to_vec();
            let mut w = way;
            for &(i, j) in &pairs {
                match w % 3 {
                    1 => evs[j].dur = undotted(&events[j]),
                    2 => evs[i].dur = undotted(&events[i]),
                    _ => {}
                }
                if sure {
                    (evs[i].dots_shared, evs[j].dots_shared) = (0, 0);
                }
                w /= 3;
            }
            if let Ok(voices) = voices_of(evs.clone(), sp, bar_len, right, short) {
                if found.is_some() {
                    return None;
                }
                found = Some((evs, voices));
            }
        }
        if found.is_some() {
            return found;
        }
    }
    None
}

/// One voice, or two (notes sounding at once that are not one chord). In two, the upper voice
/// has the stems up (or, unstemmed, stands higher), the lower the stems down. `short`: the bar may
/// hold less than `bar_len` (a pickup, or a last bar), when its voices agree.
pub fn voices_of(
    events: Vec<Ev>,
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Res<Vec<Vec<Ev>>> {
    // small notes after every note of the bar: a resting voice's cue notes if the bar reads so,
    // else the closing notes of the note before them
    voices_with(events.clone(), sp, bar_len, right, short, false).or_else(|e| {
        let trailing = events.iter().any(|g| {
            g.grace.is_some()
                && !events
                    .iter()
                    .any(|n| n.grace.is_none() && n.rest != Rest::Blank && n.x > g.x)
        });
        if trailing {
            voices_with(events, sp, bar_len, right, short, true).map_err(|_| e)
        } else {
            Err(e)
        }
    })
}

fn voices_with(
    events: Vec<Ev>,
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
    after: bool,
) -> Res<Vec<Vec<Ev>>> {
    // grace notes take no time: the voices are found without them, and each goes before the
    // note it leads to
    let (graces, timed): (Vec<Ev>, Vec<Ev>) =
        events.iter().cloned().partition(|e| e.grace.is_some());
    let untimed = voices_untimed(timed.clone(), sp, bar_len, right, short)
        .or_else(|e| turned_tail(&timed, sp, bar_len, right, short).ok_or(e));
    // a dotted small note is no grace note: a voice set small, in time of its own
    let untimed = match graces.iter().any(|g| !g.dur.is_power_of_two()) {
        true => Err(Untaken::new(TWO_VOICES)),
        false => untimed,
    };
    let first = untimed.and_then(|mut voices| {
        for g in graces.iter().cloned() {
            let gy = g.y();
            let best = (0..voices.len())
                .filter_map(|v| {
                    voices[v]
                        .iter()
                        .position(|e| e.x > g.x && e.rest != Rest::Blank && !e.grace_after)
                        .map(|k| (v, k, (voices[v][k].x - g.x) + (voices[v][k].y() - gy).abs()))
                })
                .min_by(|a, b| a.2.total_cmp(&b.2));
            match best {
                Some((v, k, _)) => voices[v].insert(k, g),
                None if after => after_last(&mut voices, g)?,
                None => return Err(Untaken::new("a grace note after the bar's last note")),
            }
        }
        Ok(voices)
    });
    // (nor is a small note set over or under a full-size one, or well apart from the next)
    let in_time = small_note_in_a_column(&graces, &timed, sp)
        || small_note_set_apart(&graces, &events, sp)
        || small_note_by_a_rest(&graces, &timed, sp)
        || graces.iter().any(|g| g.sung_small);
    let first = match in_time {
        true => first.and(Err(Untaken::new(TWO_VOICES))),
        false => first,
    };
    match first {
        // small notes that the bar needs the time of (or that lead to nothing) are cue notes,
        // not grace notes
        Err(e) if !graces.is_empty() => {
            // a cue note is another part's: its stem does not say which voice it is in
            let cued: Vec<Ev> = events
                .iter()
                .cloned()
                .map(|mut e| {
                    if e.grace.take().is_some() {
                        e.up = None;
                    }
                    e
                })
                .collect();
            if let Ok(v) = voices_untimed(cued, sp, bar_len, right, short) {
                return Ok(v);
            }
            // else small notes in time of their own: a voice set small, stemmed its own way,
            // that starts with the bar (not a turn's notes after a held one)
            let first_x = events.iter().map(|e| e.x).fold(f64::MAX, f64::min);
            let small_from = graces.iter().map(|e| e.x).fold(f64::MAX, f64::min);
            if small_from - first_x > 1.0 * sp {
                return Err(e);
            }
            let small: Vec<Ev> = events
                .into_iter()
                .map(|mut e| {
                    e.grace = None;
                    e
                })
                .collect();
            voices_untimed(small, sp, bar_len, right, short).map_err(|_| e)
        }
        Err(e) => voices_set_beside(&events, sp, bar_len, right, short)
            .or_else(|| voices_by_time(&events, sp, bar_len, short))
            .or_else(|| voices_by_a_full_one(&events, sp, bar_len, short))
            .or_else(|| voices_by_place(&events, sp, bar_len, short))
            .ok_or(e),
        r => r,
    }
}

/// A grace note after every note of the bar: the closing notes of the note before it (a trill's
/// Nachschlag), in the voice whose last note it stands nearest, after that note and any closing
/// notes already set after it.
fn after_last(voices: &mut [Vec<Ev>], mut g: Ev) -> Res<()> {
    let gy = g.y();
    let best = (0..voices.len())
        .filter_map(|v| {
            let k = voices[v]
                .iter()
                .rposition(|e| e.grace.is_none() && e.rest != Rest::Blank && e.x < g.x)?;
            let e = &voices[v][k];
            e.is_note()
                .then(|| (v, k, (g.x - e.x) + (e.y() - gy).abs()))
        })
        .min_by(|a, b| a.2.total_cmp(&b.2));
    let Some((v, k, _)) = best else {
        return Err(Untaken::new("a grace note after the bar's last note"));
    };
    let mut at = k + 1;
    while at < voices[v].len() && voices[v][at].grace_after && voices[v][at].x < g.x {
        at += 1;
    }
    g.grace_after = true;
    voices[v].insert(at, g);
    Ok(())
}

/// Two to four voices found by time where the stems do not part them (two voices stemmed one
/// way, a third with its own stems, a whole note held under both): each note in turn, left to
/// right, goes to a voice whose notes so far end where it starts, stemmed as that voice's are
/// (and with the notes it shares a beam with);
/// what starts later stands further right, and notes starting together stand within a few spaces
/// of each other (a voice's column set beside another's, past its dots). A rest may stand for
/// several voices at once. Every voice must fill the bar; of the ways that do, the one whose
/// voices cross least in height, upper voice first.
fn voices_by_time(events: &[Ev], sp: f64, bar_len: Q, short: bool) -> Option<Vec<Vec<Ev>>> {
    voices_by_search(events, sp, bar_len, short, false)
}

/// Two voices found by place where neither the stems nor `voices_by_time` part them (one voice
/// whose stems turn in the bar, beside a whole note or a voice of longer notes): every note and
/// rest printed, each voice filling the bar, notes that stand in one column starting together
/// and no others. Read so only where every such way starts each note at the same time (which
/// voice a note is of may then be open; when it sounds is not); not in a bar that may be short,
/// nor with small notes or a dot that may be another note's.
fn voices_by_place(events: &[Ev], sp: f64, bar_len: Q, short: bool) -> Option<Vec<Vec<Ev>>> {
    let unsure = |e: &Ev| e.rest == Rest::Blank || e.dots_shared > 0 || e.dots_partial;
    if short || events.iter().any(unsure) {
        return None;
    }
    voices_by_search(events, sp, bar_len, false, true)
}

fn voices_by_search(
    events: &[Ev],
    sp: f64,
    bar_len: Q,
    short: bool,
    by_place: bool,
) -> Option<Vec<Vec<Ev>>> {
    if events.iter().any(|e| e.grace.is_some()) || events.len() > 40 {
        return None;
    }
    let mut evs = events.to_vec();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    for k in 2..=(if by_place { 3 } else { 4 }) {
        let mut s = TimeSearch {
            evs: &evs,
            k,
            sp,
            bar_len,
            short,
            t: vec![Q::ZERO; k],
            dir: vec![None; k],
            used: vec![false; k],
            assign: Vec::new(),
            found: Vec::new(),
            nodes: 0,
            by_place,
            starts: Vec::new(),
            found_starts: Vec::new(),
        };
        s.walk(0, Q::ZERO, evs.first()?.x);
        // (by place: only where the search ran to its end and every way starts each note alike)
        if by_place
            && (s.nodes > 200_000
                || s.found.len() >= 64
                || s.found_starts.windows(2).any(|w| w[0] != w[1]))
        {
            return None;
        }
        let best = s
            .found
            .iter()
            .min_by_key(|a| crossings(&evs, a, k))
            .cloned();
        if let Some(a) = best {
            let mut voices: Vec<Vec<Ev>> = vec![Vec::new(); k];
            for (e, &mask) in evs.iter().zip(&a) {
                let mut first = true;
                for (v, voice) in voices.iter_mut().enumerate() {
                    if mask >> v & 1 == 1 {
                        // a rest standing for several voices: the others' time is blank
                        voice.push(if first {
                            e.clone()
                        } else {
                            Ev::spacer(e.dur, e.x)
                        });
                        first = false;
                    }
                }
            }
            let height = |v: &Vec<Ev>| {
                let ys: Vec<f64> = v.iter().filter(|e| e.is_note()).map(|e| e.y()).collect();
                ys.iter().sum::<f64>() / ys.len().max(1) as f64
            };
            voices.sort_by(|a, b| height(a).total_cmp(&height(b)));
            return Some(voices);
        }
    }
    None
}

/// Every way the time search finds of parting a staff's bar into voices that each fill it with
/// what is printed (by stems, then by place), fewest voices and crossings first: the readings a
/// person may choose from where the rules found none or more than one (`options.rs`).
pub fn ways_by_search(events: &[Ev], sp: f64, bar_len: Q, want: usize) -> Vec<Vec<Vec<Ev>>> {
    let mut out: Vec<Vec<Vec<Ev>>> = Vec::new();
    if events.iter().any(|e| e.grace.is_some()) || events.len() > 40 || events.is_empty() {
        return out;
    }
    let mut evs = events.to_vec();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    for k in 2..=3 {
        for by_place in [false, true] {
            let mut s = TimeSearch {
                evs: &evs,
                k,
                sp,
                bar_len,
                short: false,
                t: vec![Q::ZERO; k],
                dir: vec![None; k],
                used: vec![false; k],
                assign: Vec::new(),
                found: Vec::new(),
                nodes: 0,
                by_place,
                starts: Vec::new(),
                found_starts: Vec::new(),
            };
            s.walk(0, Q::ZERO, evs[0].x);
            let mut found = s.found.clone();
            found.sort_by_key(|a| crossings(&evs, a, k));
            for a in found {
                let mut voices: Vec<Vec<Ev>> = vec![Vec::new(); k];
                for (e, &mask) in evs.iter().zip(&a) {
                    let mut first = true;
                    for (v, voice) in voices.iter_mut().enumerate() {
                        if mask >> v & 1 == 1 {
                            voice.push(match first {
                                true => e.clone(),
                                false => Ev::spacer(e.dur, e.x),
                            });
                            first = false;
                        }
                    }
                }
                let height = |v: &Vec<Ev>| {
                    let ys: Vec<f64> = v.iter().filter(|e| e.is_note()).map(|e| e.y()).collect();
                    ys.iter().sum::<f64>() / ys.len().max(1) as f64
                };
                voices.sort_by(|a, b| height(a).total_cmp(&height(b)));
                out.push(voices);
                if out.len() >= want {
                    return out;
                }
            }
        }
    }
    out
}

/// Three or four voices where the stems part only two (a held note, a moving voice and an
/// inner one that enters late): the notes stemmed one way, with some of the rests, are one
/// voice that fills the bar with what is printed, and every other note stands at the place of
/// one of that voice's notes or rests, so starts with it, and ends where another of them starts
/// or with the bar. Those notes are as many more voices
/// as sound at once, each with blank time before and after its notes. Read so only where each
/// way of choosing the full voice that does this starts every note alike; not in a bar that
/// may be short, nor with small notes.
fn voices_by_a_full_one(events: &[Ev], sp: f64, bar_len: Q, short: bool) -> Option<Vec<Vec<Ev>>> {
    // (nor with a dot that may be another note's: the lengths are then not sure)
    let unsure =
        |e: &Ev| e.grace.is_some() || e.rest == Rest::Blank || e.dots_shared > 0 || e.dots_partial;
    if short || events.iter().any(unsure) {
        return None;
    }
    let mut evs = events.to_vec();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    let rests: Vec<usize> = (0..evs.len()).filter(|&i| !evs[i].is_note()).collect();
    if rests.len() > 6 {
        return None;
    }
    // (set a head's width aside of the note it starts with, for the second or unison between)
    let aside = |e: &Ev, f: &Ev| {
        e.is_note()
            && f.is_note()
            && (e.x - f.x).abs() < 1.7 * sp
            && e.heads
                .iter()
                .any(|p| f.heads.iter().any(|q| (p.y - q.y).abs() < 0.6 * sp))
    };
    // (each note's start, by its index, and the voices)
    type Reading = (Vec<(usize, Q)>, Vec<Vec<Ev>>);
    let mut found: Option<Reading> = None;
    for up in [true, false] {
        for way in 0..1u32 << rests.len() {
            let in_full = |i: usize| match rests.iter().position(|&r| r == i) {
                Some(k) => way >> k & 1 == 1,
                None => evs[i].up == Some(up),
            };
            let full: Vec<usize> = (0..evs.len()).filter(|&i| in_full(i)).collect();
            let others: Vec<usize> = (0..evs.len()).filter(|&i| !in_full(i)).collect();
            let length: Q = full.iter().map(|&i| evs[i].takes()).sum();
            let apart = full
                .windows(2)
                .all(|w| evs[w[1]].x - evs[w[0]].x >= 0.6 * sp);
            if length != bar_len
                || !apart
                || !full.iter().any(|&i| evs[i].is_note())
                || !others.iter().any(|&i| evs[i].is_note())
            {
                continue;
            }
            // each note's start: the full voice's by its lengths, the others' by its places
            let mut starts: Vec<(usize, Q)> = Vec::new();
            let mut t = Q::ZERO;
            for &i in &full {
                starts.push((i, t));
                t += evs[i].takes();
            }
            let clock = starts.clone();
            let placed = others.iter().all(|&i| {
                let e = &evs[i];
                let at = clock
                    .iter()
                    .filter(|&&(f, _)| (evs[f].x - e.x).abs() < 0.6 * sp || aside(e, &evs[f]))
                    .min_by(|a, b| {
                        (evs[a.0].x - e.x)
                            .abs()
                            .total_cmp(&(evs[b.0].x - e.x).abs())
                    })
                    .map(|&(_, t)| t);
                // (and it ends where the full voice goes on, or with the bar: a length read
                // too long, by a dot that is another note's, ends between its places)
                let ends_at = |end: Q| end == bar_len || clock.iter().any(|&(_, t)| t == end);
                match at {
                    Some(t) if ends_at(t + e.takes()) => {
                        starts.push((i, t));
                        true
                    }
                    _ => false,
                }
            });
            if !placed {
                continue;
            }
            // the other voices: each note to the first whose notes so far have ended
            let mut voices: Vec<(Vec<Ev>, Q)> = Vec::new();
            let mut order: Vec<(usize, Q)> = starts[full.len()..].to_vec();
            order.sort_by(|a, b| a.1.cmp(&b.1).then(evs[a.0].y().total_cmp(&evs[b.0].y())));
            let mut fits = true;
            for (i, at) in order {
                let e = &evs[i];
                let k = match voices.iter().position(|v| v.1 <= at) {
                    Some(k) => k,
                    None => {
                        voices.push((Vec::new(), Q::ZERO));
                        voices.len() - 1
                    }
                };
                let v = &mut voices[k];
                if at > v.1 {
                    fits &= gap_writable(at - v.1);
                    v.0.push(Ev::spacer(at - v.1, e.x - 0.01));
                }
                v.0.push(e.clone());
                v.1 = at + e.takes();
            }
            for v in voices.iter_mut() {
                if v.1 < bar_len {
                    fits &= gap_writable(bar_len - v.1);
                    let x = v.0.last().map_or(0.0, |e| e.x + 0.01);
                    v.0.push(Ev::spacer(bar_len - v.1, x));
                }
            }
            // (a voice of rests alone is not looked for here, where the rests are given out to
            // fill the voices: `rests_apart` reads a printed one; a staff has four voices)
            let noted = voices.iter().all(|v| v.0.iter().any(|e| e.is_note()));
            if !fits || !noted || voices.len() > 3 {
                continue;
            }
            starts.retain(|&(i, _)| evs[i].is_note());
            starts.sort();
            match &found {
                Some((s, _)) if *s != starts => return None,
                Some(_) => {}
                None => {
                    let mut all = vec![full.iter().map(|&i| evs[i].clone()).collect()];
                    all.extend(voices.into_iter().map(|v| v.0));
                    found = Some((starts, all));
                }
            }
        }
    }
    let mut voices = found?.1;
    let height = |v: &Vec<Ev>| {
        let ys: Vec<f64> = v.iter().filter(|e| e.is_note()).map(|e| e.y()).collect();
        ys.iter().sum::<f64>() / ys.len().max(1) as f64
    };
    voices.sort_by(|a, b| height(a).total_cmp(&height(b)));
    Some(voices)
}

/// Pairs of notes starting together in two voices whose heights cross the voices' order by
/// mean height.
fn crossings(evs: &[Ev], assign: &[u8], k: usize) -> usize {
    let voice = |i: usize| (0..k).find(|&v| assign[i] >> v & 1 == 1).unwrap_or(0);
    let mean = |v: usize| {
        let ys: Vec<f64> = (0..evs.len())
            .filter(|&i| voice(i) == v && evs[i].is_note())
            .map(|i| evs[i].y())
            .collect();
        ys.iter().sum::<f64>() / ys.len().max(1) as f64
    };
    // each event's start in its voice
    let mut onset = vec![Q::ZERO; evs.len()];
    let mut t = vec![Q::ZERO; k];
    for i in 0..evs.len() {
        onset[i] = t[voice(i)];
        for (w, tw) in t.iter_mut().enumerate() {
            if assign[i] >> w & 1 == 1 {
                *tw += evs[i].takes();
            }
        }
    }
    let means: Vec<f64> = (0..k).map(mean).collect();
    let mut n = 0;
    for i in 0..evs.len() {
        for j in 0..evs.len() {
            let (vi, vj) = (voice(i), voice(j));
            if evs[i].is_note()
                && evs[j].is_note()
                && vi != vj
                && onset[i] == onset[j]
                && means[vi] < means[vj]
                && evs[i].y() > evs[j].y()
            {
                n += 1;
            }
        }
    }
    n
}

struct TimeSearch<'a> {
    evs: &'a [Ev],
    k: usize,
    sp: f64,
    bar_len: Q,
    short: bool,
    /// Each voice's time so far, its notes' stem (once it has a note), whether it has a note.
    t: Vec<Q>,
    dir: Vec<Option<Option<bool>>>,
    used: Vec<bool>,
    /// Each event's voices so far, as a bit mask.
    assign: Vec<u8>,
    found: Vec<Vec<u8>>,
    nodes: usize,
    /// By place alone (`voices_by_place`): a voice's stems may turn, and notes start together
    /// just where they stand in one column. Each event's start so far, and those of each way found.
    by_place: bool,
    starts: Vec<Q>,
    found_starts: Vec<Vec<Q>>,
}

impl TimeSearch<'_> {
    /// From event `i` on: `last` the start of the event before, `group_x` where the events
    /// starting then begin.
    fn walk(&mut self, i: usize, last: Q, group_x: f64) {
        self.nodes += 1;
        if self.nodes > 200_000 || self.found.len() >= 64 {
            return;
        }
        if i == self.evs.len() {
            let end = self.t[0];
            let full = self.t.iter().all(|&t| t == end)
                && (end == self.bar_len || (self.short && end < self.bar_len && !end.is_zero()));
            if full && self.used.iter().all(|&u| u) {
                self.found.push(self.assign.clone());
                self.found_starts.push(self.starts.clone());
            }
            return;
        }
        let e = &self.evs[i];
        let k = self.k;
        // the voices it may go to: a note to one, a rest to any set starting together
        let masks: Vec<u8> = if e.is_note() {
            (0..k).map(|v| 1u8 << v).collect()
        } else {
            (1..1u8 << k).collect()
        };
        for mask in masks {
            let vs: Vec<usize> = (0..k).filter(|&v| mask >> v & 1 == 1).collect();
            let start = self.t[vs[0]];
            if vs.iter().any(|&v| self.t[v] != start) || start < last {
                continue;
            }
            if start == last && e.x - group_x > 4.5 * self.sp {
                continue;
            }
            if start + e.takes() > self.bar_len {
                continue;
            }
            if self.by_place && i > 0 {
                // in one column with the event before it, and only then, it starts with it
                let beside = e.x - self.evs[i - 1].x < 0.6 * self.sp;
                let together = start == last;
                if beside != together || (together && e.x - group_x > 1.7 * self.sp) {
                    continue;
                }
            }
            if e.is_note() {
                let v = vs[0];
                if !self.by_place && self.dir[v].is_some_and(|d| d != e.up) {
                    continue;
                }
                // notes on one beam are one voice's
                let split = (0..i).any(|j| {
                    self.assign[j] != mask
                        && self.evs[j].is_note()
                        && !self.evs[j].beam_polys.is_disjoint(&e.beam_polys)
                });
                if split {
                    continue;
                }
                // voices not yet begun are alike: the first of them only
                if !self.used[v] && (0..v).any(|w| !self.used[w] && self.t[w] == self.t[v]) {
                    continue;
                }
            }
            let saved: Vec<(Q, Option<Option<bool>>, bool)> = vs
                .iter()
                .map(|&v| (self.t[v], self.dir[v], self.used[v]))
                .collect();
            for &v in &vs {
                self.t[v] += e.takes();
                if e.is_note() {
                    self.dir[v] = Some(e.up);
                    self.used[v] = true;
                }
            }
            self.assign.push(mask);
            self.starts.push(start);
            let gx = if start == last { group_x } else { e.x };
            self.walk(i + 1, start, gx);
            self.assign.pop();
            self.starts.pop();
            for (&v, &(t, d, u)) in vs.iter().zip(&saved) {
                self.t[v] = t;
                self.dir[v] = d;
                self.used[v] = u;
            }
        }
    }
}

/// Two voices stemmed one way, the second's notes set a little right of the first's where they
/// sound together (a program shifts one voice's column so the heads do not collide): a note whose
/// head touches or overlaps the head of a note before it, stemmed the same way and on no beam with
/// it, sounds with that note. The bar read again so, if that fills it.
fn voices_set_beside(
    events: &[Ev],
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Option<Vec<Vec<Ev>>> {
    if events.iter().any(|e| e.grace.is_some()) {
        return None;
    }
    let mut evs = events.to_vec();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    let mut moved = false;
    for k in 1..evs.len() {
        let e = &evs[k];
        if !e.is_note() || e.up.is_none() {
            continue;
        }
        let with = evs[..k].iter().rev().find(|f| {
            f.is_note()
                && f.up == e.up
                && e.x - f.x > 0.6 * sp
                && e.left() < f.right() + 0.3 * sp
                && f.beam_polys.is_disjoint(&e.beam_polys)
        });
        if let Some(x) = with.map(|f| f.x) {
            evs[k].x = x;
            moved = true;
        }
    }
    if !moved {
        return None;
    }
    voices_untimed(evs, sp, bar_len, right, short).ok()
}

/// Unbeamed notes ending the bar with nothing of the other voice beside them, stemmed the other
/// voice's way (a chord turned for room, a line passing between the registers): where the stems split
/// the bar into voices that do not fill it, a run of them at the end is tried in the other
/// voice, the shortest run first.
fn turned_tail(
    events: &[Ev],
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Option<Vec<Vec<Ev>>> {
    // (two voices by their stems to begin with)
    let stems = |up: bool| events.iter().any(|e| e.is_note() && e.up == Some(up));
    if !(stems(true) && stems(false)) {
        return None;
    }
    let mut order: Vec<usize> = (0..events.len()).collect();
    order.sort_by(|&a, &b| events[a].x.total_cmp(&events[b].x));
    // (unbeamed: a beamed note's beam says its voice)
    let lone = |i: usize| {
        events[i].is_note()
            && events[i].up.is_some()
            && events[i].beam_polys.is_empty()
            && !(0..events.len()).any(|j| j != i && (events[j].x - events[i].x).abs() < 1.5 * sp)
    };
    for k in 1..order.len() {
        let tail = &order[order.len() - k..];
        if !lone(tail[0]) {
            break;
        }
        for up in [true, false] {
            if tail.iter().all(|&j| events[j].up == Some(up)) {
                continue;
            }
            let mut evs = events.to_vec();
            for &j in tail {
                evs[j].up = Some(up);
            }
            if let Ok(v) = voices_untimed(evs, sp, bar_len, right, short) {
                return Some(v);
            }
        }
    }
    None
}

/// A printed whole rest alone in a bar of another length than four quarters: the whole bar's
/// rest, in a first or last bar too (which may be short: its length is the other staves' to say,
/// not four quarters).
fn whole_rest_alone(events: &[Ev], bar_len: Q) -> bool {
    matches!(events, [e] if matches!(e.rest, Rest::Printed(_)) && e.dur == Q::int(4))
        && bar_len != Q::int(4)
}

/// A note's height for telling the voices apart by height: its own, or, drawn on the part's
/// other staff (far off, beamed with this staff's notes), that of the notes it is beamed with.
fn height_in_voice(e: &Ev, events: &[Ev]) -> f64 {
    if e.on_staff.is_none() {
        return e.y();
    }
    let ys: Vec<f64> = events
        .iter()
        .filter(|o| o.is_note() && o.on_staff.is_none() && !o.beam_polys.is_disjoint(&e.beam_polys))
        .map(|o| o.y())
        .collect();
    match ys.is_empty() {
        true => e.y(),
        false => ys.iter().sum::<f64>() / ys.len() as f64,
    }
}

fn voices_untimed(
    mut events: Vec<Ev>,
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Res<Vec<Vec<Ev>>> {
    let at_once = |events: &[Ev]| {
        (0..events.len()).any(|i| {
            (i + 1..events.len()).any(|j| {
                (events[i].x - events[j].x).abs() < 0.6 * sp
                    && (events[i].is_note() || events[j].is_note())
            })
        })
    };
    let together = at_once(&events);
    // a whole rest standing over or under a note of one voice that fills the bar: the other
    // voice rests through the bar
    if together {
        let whole = events
            .iter()
            .position(|e| !e.is_note() && e.dur == Q::int(4) && e.rest != Rest::Blank);
        if let Some(w) = whole {
            let mut rest_of = events.clone();
            let mut rest = rest_of.remove(w);
            if !at_once(&rest_of)
                && total(&rest_of) == bar_len
                && rest_of.iter().any(|e| e.is_note())
            {
                let rest_y = rest.y();
                rest.rest = Rest::Bar;
                let rest_low =
                    rest_y > rest_of.iter().map(|e| e.y()).sum::<f64>() / rest_of.len() as f64;
                return Ok(if rest_low {
                    vec![rest_of, vec![rest]]
                } else {
                    vec![vec![rest], rest_of]
                });
            }
        }
    }
    if !together {
        let t = total(&events);
        if whole_rest_alone(&events, bar_len) {
            events[0].rest = Rest::Bar;
            return Ok(vec![events]);
        }
        if t == bar_len || (short && t < bar_len && !t.is_zero()) {
            return Ok(vec![events]);
        }
        if events.len() == 1 && !events[0].is_note() {
            events[0].rest = Rest::Bar; // a whole rest alone is the whole bar's rest, in any time
            return Ok(vec![events]);
        }
        // two voices that never sound at once where they start (stems up and down, or a held
        // note beside stemmed ones): split as two
        let ups = events.iter().any(|e| e.is_note() && e.up == Some(true));
        let downs = events.iter().any(|e| e.is_note() && e.up == Some(false));
        let bare = events.iter().any(|e| e.is_note() && e.up.is_none());
        // a whole rest beside notes that fill the bar: the other voice rests through it
        let whole_rest = events
            .iter()
            .position(|e| !e.is_note() && e.dur == Q::int(4) && e.rest != Rest::Blank);
        if let Some(w) = whole_rest {
            let mut rest = events.remove(w);
            if total(&events) == bar_len && events.iter().any(|e| e.is_note()) {
                let rest_y = rest.y();
                rest.rest = Rest::Bar;
                let rest_low =
                    rest_y > events.iter().map(|e| e.y()).sum::<f64>() / events.len() as f64;
                return Ok(if rest_low {
                    vec![events, vec![rest]]
                } else {
                    vec![vec![rest], events]
                });
            }
            events.insert(w, rest);
        }
        if !((ups && downs) || (bare && (ups || downs))) {
            return Err(Untaken::new("a bar whose notes do not add up to the time"));
        }
    }
    let notes: Vec<f64> = events
        .iter()
        .filter(|e| e.is_note())
        .map(|e| height_in_voice(e, &events))
        .collect();
    let mid = notes.iter().sum::<f64>() / notes.len() as f64;
    // a stemmed note's voice is its stem's; a rest's or a stemless note's is a guess by its
    // height, tried the other way too where the guess does not fill both voices
    // (every stem one way, with two voices sounding together: the stems do not tell them apart,
    // and the heights are the guess)
    let one_way = events
        .iter()
        .filter(|e| e.is_note())
        .all(|e| e.up == Some(true))
        || events
            .iter()
            .filter(|e| e.is_note())
            .all(|e| e.up == Some(false));
    let by_stem = |e: &Ev| e.is_note() && e.up.is_some() && !(one_way && together);
    let guess: Vec<bool> = events
        .iter()
        .map(|e| match (by_stem(e), e.up) {
            (true, Some(u)) => u,
            _ => height_in_voice(e, &events) < mid,
        })
        .collect();
    let free: Vec<usize> = (0..events.len())
        .filter(|&i| !by_stem(&events[i]))
        .collect();
    let stemless = free.len().min(10);
    let free = with_solo_ends(free, &events, sp, together, short);
    let free = &free[..free.len().min(10)];
    let mut flips: Vec<u32> = (0..1u32 << free.len()).collect();
    // (the notes alone moved only where the stems and heights do not do)
    flips.sort_by_key(|m| (m >> stemless != 0, m.count_ones()));
    let mut first_err = None;
    for m in flips {
        let mut upper = guess.clone();
        for (k, &i) in free.iter().enumerate() {
            if m >> k & 1 == 1 {
                upper[i] = !upper[i];
            }
        }
        let (mut v1, mut v2): (Vec<Ev>, Vec<Ev>) = (Vec::new(), Vec::new());
        for (e, &u) in events.iter().zip(&upper) {
            if u {
                v1.push(e.clone())
            } else {
                v2.push(e.clone())
            }
        }
        if v1.iter().all(|e| !e.is_note()) || v2.iter().all(|e| !e.is_note()) {
            continue; // a voice of rests alone is not this search's (`rests_apart`)
        }
        match fill_two(v1, v2, sp, bar_len, right, short) {
            Ok(v) => {
                let moved: Vec<&Ev> = (stemless..free.len())
                    .filter(|&k| m >> k & 1 == 1)
                    .map(|k| &events[free[k]])
                    .collect();
                if moved_where_silent(&v, &moved) {
                    return Ok(v);
                }
                first_err.get_or_insert(Untaken::new(TWO_VOICES));
            }
            Err(e) => {
                first_err.get_or_insert(e);
            }
        }
    }
    Err(first_err.unwrap_or_else(|| Untaken::new(TWO_VOICES)))
}

/// The notes a bar starts or ends with where nothing sounds with them (one voice alone, before
/// two part or after they meet again): their stems need not say their voice, for the voice
/// alone there may be stemmed either way. Added to `free`, after it, where the voices split
/// by stems do not fill the bar. Where no notes sound at once anywhere in the bar, the runs
/// stemmed one way that it starts and ends with. Not in a bar that may be short.
fn with_solo_ends(
    mut free: Vec<usize>,
    events: &[Ev],
    sp: f64,
    together: bool,
    short: bool,
) -> Vec<usize> {
    // a bar that may be short: its length is the voices', which would then not be told
    if short {
        return free;
    }
    let alone = |i: usize| {
        (0..events.len()).all(|j| {
            j == i
                || (events[i].x - events[j].x).abs() >= 0.6 * sp
                || !(events[i].is_note() || events[j].is_note())
        })
    };
    let mut order: Vec<usize> = (0..events.len()).collect();
    order.sort_by(|&a, &b| events[a].x.total_cmp(&events[b].x));
    let notes: Vec<usize> = order
        .iter()
        .cloned()
        .filter(|&i| events[i].is_note())
        .collect();
    let (Some(&first), Some(&last)) = (notes.first(), notes.last()) else {
        return free;
    };
    // (with nothing at once: a run stemmed one way up to a note stemmed the other)
    let run = |ids: &mut dyn Iterator<Item = usize>, end: usize| -> Vec<usize> {
        let way = events[end].up;
        let mut got = Vec::new();
        for i in ids {
            if !alone(i) {
                break;
            }
            if !together && events[i].is_note() && events[i].up != way {
                let turns = matches!((way, events[i].up), (Some(a), Some(b)) if a != b);
                return if turns { got } else { Vec::new() };
            }
            got.push(i);
        }
        if together {
            got
        } else {
            Vec::new()
        }
    };
    let mut solo = run(&mut order.iter().cloned(), first);
    solo.extend(run(&mut order.iter().rev().cloned(), last));
    for i in solo {
        if events[i].is_note() && !free.contains(&i) {
            free.push(i);
        }
    }
    free
}

/// Notes moved from the voice their stems say to the other (a voice alone, stemmed the other
/// way): only where the voice they leave has nothing printed while they sound, and sounds
/// from the bar's start or to its end.
fn moved_where_silent(voices: &[Vec<Ev>], moved: &[&Ev]) -> bool {
    let spans = |v: &[Ev]| -> Vec<(Q, Q)> {
        let mut t = Q::ZERO;
        v.iter()
            .map(|e| {
                let s = (t, t + e.takes());
                t += e.takes();
                s
            })
            .collect()
    };
    for (a, va) in voices.iter().enumerate() {
        let sa = spans(va);
        for (e, &(t0, t1)) in va.iter().zip(&sa) {
            if !moved.iter().any(|m| m.x == e.x && m.y() == e.y()) {
                continue;
            }
            for (b, vb) in voices.iter().enumerate() {
                if b == a {
                    continue;
                }
                let sb = spans(vb);
                let busy = vb.iter().zip(&sb).any(|(o, &(u0, u1))| {
                    o.rest != Rest::Blank && u0 < t1.max(t0 + Q::new(1, 64)) && t0 < u1
                });
                // and that voice sounds on from the bar's start, or on to its end (it ends
                // before the voice alone, or enters after it), not between two stretches alone
                let blank = |e: Option<&Ev>| e.is_some_and(|e| e.rest == Rest::Blank);
                if busy || (blank(vb.first()) && blank(vb.last())) {
                    return false;
                }
            }
        }
    }
    true
}

/// A voice of rests alone, where that is what is printed: some of the bar's printed rests stand
/// in the columns of notes or rests that, without them, are one voice filling the bar. Those
/// rests are a second voice (the format writes it: `s/4 r/16 r/16 r/8`), each starting with the
/// note or rest of the first voice it stands under or over, or where the rest apart before it
/// ends (and then standing where the first voice's columns have that moment); the time before,
/// between and after them is blank. Read so only where one choice of rests does this; not
/// with small notes or lengths that are not sure. In a bar that may be short (`short`: a
/// pickup, a last bar) the first voice may hold less than the bar, and the rests apart must
/// then last just as long as it does, from its start, with no blank time. No rest is made
/// up: a voice of rests the reader would invent to fill a bar is not this. (Tried last, where
/// a staff's bar reads no other way: a rest under a staff's first note may be the voice's that
/// passes to the part's other staff.)
pub fn rests_apart(events: &[Ev], sp: f64, bar_len: Q, short: bool) -> Option<Vec<Vec<Ev>>> {
    let unsure = |e: &Ev| {
        e.grace.is_some()
            || matches!(e.rest, Rest::Blank | Rest::Bar)
            || e.dots_shared > 0
            || e.dots_partial
    };
    if events.iter().any(unsure) || !events.iter().any(|e| e.is_note()) {
        return None;
    }
    let whole = bar_len;
    let mut evs = events.to_vec();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    let rests: Vec<usize> = (0..evs.len()).filter(|&i| !evs[i].is_note()).collect();
    if rests.is_empty() || rests.len() > 8 {
        return None;
    }
    let one_column = |a: &Ev, b: &Ev| (a.x - b.x).abs() < 0.5 * sp;
    // each reading found: where its rests apart start and what they last, and its voices
    type Apart = (Vec<(Q, Q)>, Vec<Vec<Ev>>);
    let mut found: Vec<Apart> = Vec::new();
    for mask in 1..1u32 << rests.len() {
        let apart: Vec<usize> = (0..rests.len())
            .filter(|k| mask >> k & 1 == 1)
            .map(|k| rests[k])
            .collect();
        let main: Vec<usize> = (0..evs.len()).filter(|i| !apart.contains(i)).collect();
        // the first voice: one after another, each in a column of its own, filling the bar
        let mut starts: Vec<Q> = Vec::new();
        let mut t = Q::ZERO;
        for &i in &main {
            starts.push(t);
            t += evs[i].takes();
        }
        let beside = main.windows(2).any(|w| one_column(&evs[w[0]], &evs[w[1]]));
        // (a short bar: as long as its first voice)
        let bar_len = match short {
            true if t < whole => t,
            _ => whole,
        };
        if t != bar_len || beside || !main.iter().any(|&i| evs[i].is_note()) {
            continue;
        }
        // the rests apart, each where its column says, or after the one before it
        let mut voice: Vec<Ev> = Vec::new();
        let mut placed: Vec<(Q, Q)> = Vec::new();
        let mut end = Q::ZERO;
        let mut fits = true;
        for &i in &apart {
            let e = &evs[i];
            let under = (0..main.len()).find(|&k| one_column(&evs[main[k]], e));
            let at = match under {
                Some(k) => starts[k],
                // (one in no column of the first voice's follows the rest apart before it,
                // and stands between the columns around that moment)
                None if !voice.is_empty()
                    && (0..main.len()).all(|k| {
                        let x = evs[main[k]].x;
                        starts[k] != end && (starts[k] < end) == (x < e.x)
                    }) =>
                {
                    end
                }
                None => {
                    fits = false;
                    break;
                }
            };
            if at < end || (at > end && !gap_writable(at - end)) {
                fits = false;
                break;
            }
            if at > end {
                voice.push(Ev::spacer(at - end, e.x - 0.01));
            }
            voice.push(e.clone());
            placed.push((at, e.takes()));
            end = at + e.takes();
        }
        if !fits || end > bar_len || (end < bar_len && !gap_writable(bar_len - end)) {
            continue;
        }
        let blank = end < bar_len || voice.iter().any(|e| e.rest == Rest::Blank);
        if bar_len < whole && blank {
            continue;
        }
        if end < bar_len {
            let x = voice.last().map_or(0.0, |e| e.x + 0.01);
            voice.push(Ev::spacer(bar_len - end, x));
        }
        // (two rests of one length in one column are either's: one reading)
        if !found.iter().any(|f| f.0 == placed) {
            let first = main.iter().map(|&i| evs[i].clone()).collect();
            found.push((placed, vec![first, voice]));
        }
    }
    match found.len() {
        1 => found.pop().map(|f| f.1),
        _ => None,
    }
}

/// Time a voice may be left blank before its next note: lengths a rest could be written in (no
/// sixth of a beat between a straight eighth and a triplet's note it stands beside).
fn gap_writable(gap: Q) -> bool {
    crate::write::plain_lengths(gap).is_ok()
}

/// Whether a note stands right of the full voice's note at `xa` because their heads would
/// collide at one place: a second or a unison between them.
fn set_beside(full: &[Ev], xa: f64, e: &Ev) -> bool {
    full.iter().filter(|f| f.x == xa && f.is_note()).any(|f| {
        f.heads.iter().any(|p| {
            e.heads
                .iter()
                .any(|q| (p.y - q.y).abs() < 0.6 * (p.x1 - p.x0))
        })
    })
}

/// Two voices as split: each fills the bar, or one does and the other's notes stand with its
/// notes (a program hides a voice's rests).
fn fill_two(
    mut v1: Vec<Ev>,
    mut v2: Vec<Ev>,
    sp: f64,
    bar_len: Q,
    right: Option<f64>,
    short: bool,
) -> Res<Vec<Vec<Ev>>> {
    v1.sort_by(|a, b| a.x.total_cmp(&b.x));
    v2.sort_by(|a, b| a.x.total_cmp(&b.x));
    let full_len = if short {
        // (a short bar is no longer than the time)
        total(&v1).max(total(&v2)).min(bar_len)
    } else {
        bar_len
    };
    if total(&v1) != full_len || total(&v2) != full_len {
        // time the other's notes by the notes of the full one they stand with, and fill what
        // is left with blank time
        if !short && total(&v1) < full_len && total(&v2) < full_len {
            return by_columns(&v1, &v2, sp, full_len);
        }
        let v1_full = total(&v1) == full_len;
        let (full, short_v) = if v1_full { (&v1, &v2) } else { (&v2, &v1) };
        if total(full) != full_len || total(short_v) > full_len {
            return Err(Untaken::new(TWO_VOICES));
        }
        let mut onsets = Vec::new();
        let mut t = Q::ZERO;
        for e in full {
            onsets.push((e.x, t));
            t += e.takes();
        }
        let mut anchors = onsets.clone();
        if let Some(r) = right {
            anchors.push((r, full_len));
        }
        let mut padded: Vec<Ev> = Vec::new();
        let mut now = Q::ZERO;
        // the voice's notes from here on, set one after another to end with the bar, where each
        // then stands between the full voice's notes either side of it (spacing is not even:
        // under a long note the guess by place falls between the grid's points)
        let bracket = |x: f64| -> Option<(Q, Q)> {
            anchors
                .windows(2)
                .find(|w| w[0].0 <= x + 0.5 * sp && x < w[1].0)
                .map(|w| (w[0].1, w[1].1))
        };
        let end_aligned = |k: usize, now: Q| -> Option<Q> {
            let rest: Q = short_v[k..].iter().map(|e| e.takes()).sum();
            let start = full_len - rest;
            if start < now {
                return None;
            }
            let mut t = start;
            for e in &short_v[k..] {
                let (ta, tb) = bracket(e.x)?;
                if t < ta || t >= tb {
                    return None;
                }
                t += e.takes();
            }
            Some(start)
        };
        let mut aligned = false;
        for (k, e) in short_v.iter().enumerate() {
            if aligned {
                padded.push(e.clone());
                now += e.takes();
                continue;
            }
            // with a note of the full voice: at its place, or a head's width beside it (a
            // second, or a stem down set left of a stem up)
            let mut at = onsets
                .iter()
                .filter(|&&(x, t)| (x - e.x).abs() < 1.5 * sp && t >= now && gap_writable(t - now))
                .min_by(|a, b| (a.0 - e.x).abs().total_cmp(&(b.0 - e.x).abs()))
                .map(|&(_, t)| t);
            if at.is_none() {
                // between two of the full voice's notes: by its place between them, on its own grid
                for w in anchors.windows(2) {
                    let ((xa, ta), (xb, tb)) = (w[0], w[1]);
                    if xa < e.x && e.x < xb {
                        let guess = ta.to_f64() + (tb - ta).to_f64() * (e.x - xa) / (xb - xa);
                        // straight on from the voice's note before, where that is near
                        // (the voice's first note: only where it is set beside the full
                        // voice's note for the second or unison between them)
                        // (not at that note's own start where it stands clear of it: what
                        // starts with a note stands in its column, or just beside it)
                        if (k > 0 || set_beside(full, xa, e))
                            && (ta < now || (ta == now && e.x - xa < 2.2 * sp))
                            && now < tb
                            && (guess - now.to_f64()).abs() <= 0.5 * (tb - ta).to_f64()
                        {
                            at = Some(now);
                            break;
                        }
                        let grid = e.takes().min(Q::new(1, 2));
                        let snap = grid * Q::int((guess / grid.to_f64()).round() as i64);
                        if (guess - snap.to_f64()).abs() < 0.3 * grid.to_f64()
                            && ta < snap
                            && snap < tb
                        {
                            at = Some(snap);
                        }
                        break;
                    }
                }
            }
            let at = match at {
                Some(a) if a >= now => a,
                _ => match end_aligned(k, now) {
                    Some(a) => {
                        aligned = true;
                        a
                    }
                    // left of the full voice's first note: with the bar's start
                    None if !short
                        && now.is_zero()
                        && e.is_note()
                        && onsets
                            .first()
                            .is_some_and(|&(x, _)| e.x < x && x - e.x < 2.0 * sp) =>
                    {
                        Q::ZERO
                    }
                    None => return Err(Untaken::new(TWO_VOICES)),
                },
            };
            if at > now {
                padded.push(Ev::spacer(at - now, e.x));
            }
            padded.push(e.clone());
            now = at + e.takes();
        }
        if now > full_len {
            return Err(Untaken::new(TWO_VOICES));
        }
        if now < full_len {
            let x = padded.last().map(|e| e.x + 0.01).unwrap_or(0.0);
            padded.push(Ev::spacer(full_len - now, x));
        }
        if v1_full {
            v2 = padded;
        } else {
            v1 = padded;
        }
    }
    Ok(vec![v1, v2])
}

/// Two voices neither of which fills the bar, each with time where nothing of it is printed (a
/// voice entering later, or resting unseen while the other moves): the two are timed together,
/// left to right, each place starting where the first of the notes sounding before it ends; what
/// a voice then leaves untold is blank time. Read so only where the two together fill the bar
/// exactly and neither voice's notes overlap.
fn by_columns(v1: &[Ev], v2: &[Ev], sp: f64, bar_len: Q) -> Res<Vec<Vec<Ev>>> {
    let mut all: Vec<(usize, &Ev)> = v1
        .iter()
        .map(|e| (0, e))
        .chain(v2.iter().map(|e| (1, e)))
        .collect();
    all.sort_by(|a, b| a.1.x.total_cmp(&b.1.x));
    // the places: what stands at one x, or, of the two voices, notes a head's width apart a step
    // or less apart in height (a second, or a stem down set left of a stem up)
    let mut cols: Vec<Vec<(usize, &Ev)>> = Vec::new();
    for (v, e) in all {
        let joins = cols.last().is_some_and(|c| {
            c.iter().any(|&(w, f)| {
                let dx = (f.x - e.x).abs();
                dx < 0.6 * sp
                    || (w != v
                        && dx < 1.5 * sp
                        && f.is_note()
                        && e.is_note()
                        && (f.y() - e.y()).abs() < 1.0 * sp)
            })
        });
        match cols.last_mut() {
            Some(c) if joins => {
                if c.iter().any(|&(w, _)| w == v) {
                    return Err(Untaken::new(TWO_VOICES)); // one voice twice at one place
                }
                c.push((v, e));
            }
            _ => cols.push(vec![(v, e)]),
        }
    }
    let mut voices: Vec<Vec<Ev>> = vec![Vec::new(), Vec::new()];
    let mut now = [Q::ZERO, Q::ZERO];
    let mut t = Q::ZERO;
    let mut end = Q::ZERO;
    for c in &cols {
        for &(v, e) in c {
            if t < now[v] {
                return Err(Untaken::new(TWO_VOICES)); // the voice's note before still sounds
            }
            if t > now[v] {
                voices[v].push(Ev::spacer(t - now[v], e.x - 0.01));
            }
            voices[v].push(e.clone());
            now[v] = t + e.takes();
            end = end.max(now[v]);
        }
        t = match now.iter().filter(|&&n| n > t).min() {
            Some(&n) => n,
            None => return Err(Untaken::new(TWO_VOICES)),
        };
    }
    if end != bar_len {
        return Err(Untaken::new(TWO_VOICES));
    }
    for v in 0..2 {
        if now[v] < bar_len {
            let x = voices[v].last().map(|e| e.x + 0.01).unwrap_or(0.0);
            voices[v].push(Ev::spacer(bar_len - now[v], x));
        }
    }
    Ok(voices)
}

/// One figure passing between a part's two staves with no rests printed (the right hand plays,
/// then the left): each staff's notes have gaps that only the other staff's explain. Read so
/// only where the two staves' notes and rests, taken together left to right, follow one
/// another and fill the bar exactly: each place starts where the one before it ends, and each
/// staff has blank time where the other plays. A longer note at a place of the figure (a
/// quarter held under its sixteenths, on one head with the figure's note or set beside it) is
/// a second voice of its staff, held from there. Each staff's voices, the figure's first. Not
/// with small notes.
pub fn passed_between_staves(a: &[Ev], b: &[Ev], sp: f64, bar_len: Q) -> Option<[Vec<Vec<Ev>>; 2]> {
    let plain = |evs: &[Ev]| {
        evs.iter().any(|e| e.is_note() && e.on_staff.is_none())
            && evs.iter().all(|e| e.grace.is_none() && e.rest != Rest::Bar)
    };
    if !plain(a) || !plain(b) {
        return None;
    }
    // (blank time as read is where a note beamed with the other staff's is read there)
    let mut all: Vec<(usize, &Ev)> = a
        .iter()
        .map(|e| (0, e))
        .chain(b.iter().map(|e| (1, e)))
        .filter(|(_, e)| e.rest != Rest::Blank)
        .collect();
    all.sort_by(|p, q| p.1.x.total_cmp(&q.1.x));
    // the places: what stands at one x, or a note set a head's width aside for the second or
    // unison between it and a note there
    let aside = |e: &Ev, f: &Ev| {
        e.is_note()
            && f.is_note()
            && e.heads
                .iter()
                .any(|p| f.heads.iter().any(|q| (p.y - q.y).abs() < 0.6 * sp))
    };
    let mut places: Vec<Vec<(usize, &Ev)>> = Vec::new();
    for (v, e) in all {
        let joins = places.last().is_some_and(|pl| {
            let x = pl[0].1.x;
            e.x - x < 0.6 * sp || (e.x - x < 1.5 * sp && pl.iter().any(|(_, f)| aside(e, f)))
        });
        match places.last_mut() {
            Some(pl) if joins => pl.push((v, e)),
            // (what starts later stands clear of what starts before it)
            Some(pl) if e.x - pl[0].1.x < 1.0 * sp => return None,
            _ => places.push(vec![(v, e)]),
        }
    }
    // each staff's figure and its held notes: the voice so far, and what it has run to
    let mut figure: [(Vec<Ev>, Q); 2] = [(Vec::new(), Q::ZERO), (Vec::new(), Q::ZERO)];
    let mut held: [(Vec<Ev>, Q); 2] = [(Vec::new(), Q::ZERO), (Vec::new(), Q::ZERO)];
    let put = |voice: &mut (Vec<Ev>, Q), e: &Ev, at: Q| -> Option<()> {
        if at < voice.1 || at + e.takes() > bar_len {
            return None;
        }
        if at > voice.1 {
            gap_writable(at - voice.1).then_some(())?;
            voice.0.push(Ev::spacer(at - voice.1, e.x - 0.01));
        }
        voice.0.push(e.clone());
        voice.1 = at + e.takes();
        Some(())
    };
    let mut t = Q::ZERO;
    for pl in &places {
        // the figure's note or rest here is the shortest; of one staff, one of it and one held
        let len = pl.iter().map(|(_, e)| e.takes()).min()?;
        for v in 0..2 {
            let short = pl.iter().filter(|(w, e)| *w == v && e.takes() == len);
            let long = pl.iter().filter(|(w, e)| *w == v && e.takes() != len);
            if short.clone().count() > 1 || long.clone().count() > 1 {
                return None;
            }
            for (_, e) in short {
                put(&mut figure[v], e, t)?;
            }
            for (_, e) in long {
                e.is_note().then_some(())?;
                put(&mut held[v], e, t)?;
            }
        }
        t += len;
    }
    if t != bar_len {
        return None;
    }
    let mut out: [Vec<Vec<Ev>>; 2] = [Vec::new(), Vec::new()];
    for v in 0..2 {
        for voice in [&mut figure[v], &mut held[v]] {
            if voice.0.is_empty() {
                continue;
            }
            if voice.1 < bar_len {
                gap_writable(bar_len - voice.1).then_some(())?;
                let x = voice.0.last().map_or(0.0, |e| e.x + 0.01);
                voice.0.push(Ev::spacer(bar_len - voice.1, x));
            }
            out[v].push(std::mem::take(&mut voice.0));
        }
        // (a staff that fills the bar alone would have been read alone)
        if !out[v].iter().flatten().any(|e| e.rest == Rest::Blank) {
            return None;
        }
    }
    Some(out)
}

/// How far into a stem from its tip (the end away from its notes) a height is; negative past it.
fn inward(stem: &VLine, up: bool, y: f64) -> f64 {
    if up {
        y - stem.y0
    } else {
        stem.y1 - y
    }
}

/// The flags added to a stem's flag (`smufl::is_added_flag`): those set on the stem from its tip
/// inwards, a space apart. Sibelius sets one just past the tip, over a 16th's flag; Finale sets
/// them at the tip and its eighth's flag inside them.
/// A flag of three or more (a 32nd's, a 64th's) set in from its stem's tip: a program that
/// lengthens the stem for each flag past the second hangs the glyph a space in for each.
fn flag_set_in(g: &Glyph, stem: &VLine, up: bool, sp: f64) -> bool {
    let d = inward(stem, up, g.y);
    smufl::flag(g.code).is_some_and(|k| k >= 3 && d > 0.0 && d < (0.6 + 0.9 * (k - 2) as f64) * sp)
}

fn added_flags(pg: &Page, stem: &VLine, up: bool, sp: f64) -> u32 {
    pg.glyphs
        .iter()
        .filter(|g| {
            let at = inward(stem, up, g.y);
            smufl::is_added_flag(g.code)
                && (g.x0 - stem.x).abs() < 0.4 * sp
                && -0.6 * sp < at
                && at < 3.6 * sp
        })
        .count() as u32
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::page::{HLine, Letter};

    #[test]
    fn a_sloped_beam_is_met_where_it_crosses() {
        // a beam falling from y 704 at x 274.7 to 710 at x 309.5, 2.4 thick
        let p = vec![
            (274.7, 704.2),
            (309.5, 710.3),
            (309.5, 712.7),
            (274.7, 706.6),
            (274.7, 704.2),
        ];
        let y = poly_y_at(&p, 309.3).unwrap();
        assert!((y - 711.4).abs() < 0.2, "{y}");
        assert!(poly_y_at(&p, 400.0).is_none());
    }

    fn note(x: f64, y: f64, dur: Q, up: bool) -> Ev {
        let g = Glyph {
            code: 0xE0A4,
            x0: x,
            x1: x + 1.2,
            y,
            size: 1.0,
        };
        let mut e = Ev::new(vec![g], None, Some(up));
        e.dur = dur;
        e
    }

    #[test]
    fn a_sign_printed_over_a_note_outside_the_staff_is_its_own() {
        // staff lines 0 to 4 (bottom 4), a space 1: a sharp over a note on the top line; a
        // natural under a note below the staff (figured bass, say: not its); a sharp above the
        // staff over no note
        let sp = 1.0;
        let sign = |code: u32, x: f64, y: f64| Glyph {
            code,
            x0: x,
            x1: x + 0.8,
            y,
            size: 1.0,
        };
        let mut out = vec![
            note(10.0, 0.0, Q::ONE, true),
            note(20.0, 5.0, Q::ONE, false),
        ];
        out[0].place_of = vec![8];
        out[1].place_of = vec![-2];
        let mut accs = vec![
            sign(0xE262, 10.2, -2.0),
            sign(0xE261, 20.2, 7.5),
            sign(0xE262, 30.0, -2.0),
        ];
        editorial_signs(&mut out, &mut accs, &[], 4.0, sp);
        assert_eq!(out[0].accs.get(&8), Some(&(1, false)));
        assert!(out[1].accs.is_empty());
        assert_eq!(accs.len(), 2);
        // a sign inside the staff is left as it was (a sign before a note, or none of its)
        let mut out = vec![note(10.0, 2.0, Q::ONE, true)];
        out[0].place_of = vec![4];
        let mut accs = vec![sign(0xE262, 10.2, 0.5)];
        editorial_signs(&mut out, &mut accs, &[], 4.0, sp);
        assert!(out[0].accs.is_empty());
        assert_eq!(accs.len(), 1);
    }

    #[test]
    fn a_sign_over_a_trill_or_a_small_one_or_over_a_chord_s_inner_head_is_not_editorial() {
        let sp = 1.0;
        let sign = |x: f64, y: f64, size: f64| Glyph {
            code: 0xE262,
            x0: x,
            x1: x + 0.8,
            y,
            size,
        };
        let head = |x: f64| {
            let mut e = note(x, 0.0, Q::ONE, true);
            e.place_of = vec![8];
            e
        };
        // a trill between the sharp and the note: the trill's
        let trill = Glyph {
            code: 0xE566,
            x0: 10.0,
            x1: 11.2,
            y: -1.5,
            size: 1.0,
        };
        let mut out = vec![head(10.0)];
        let mut accs = vec![sign(10.2, -3.0, 1.0)];
        editorial_signs(&mut out, &mut accs, &[trill], 4.0, sp);
        assert!(out[0].accs.is_empty());
        // a sharp at a small size beside a trill: the trill's
        let beside = Glyph {
            x0: 8.0,
            x1: 9.2,
            y: -2.2,
            ..trill
        };
        let mut accs = vec![sign(10.2, -2.0, 0.6)];
        editorial_signs(&mut out, &mut accs, &[beside], 4.0, sp);
        assert!(out[0].accs.is_empty());
        // a small sharp with nothing about it: the note's, as an edition sets it
        let mut alone = vec![head(10.0)];
        let mut accs = vec![sign(10.2, -2.0, 0.6)];
        editorial_signs(&mut alone, &mut accs, &[], 4.0, sp);
        assert_eq!(alone[0].accs.get(&8), Some(&(1, false)));
        assert!(accs.is_empty());
        // a head that has its own sign keeps it
        out[0].accs.insert(8, (0, false));
        let mut accs = vec![sign(10.2, -2.0, 1.0)];
        editorial_signs(&mut out, &mut accs, &[], 4.0, sp);
        assert_eq!(out[0].accs.get(&8), Some(&(0, false)));
        assert_eq!(accs.len(), 1);
    }

    #[test]
    fn a_whole_rest_alone_is_the_bars_rest_in_a_first_or_last_bar_too() {
        // 9/8, a bar that may be short: the whole rest is not four quarters of it
        let len = Q::new(9, 2);
        let v = voices_of(vec![rest(10.0, 2.0, Q::int(4))], 1.0, len, None, true).unwrap();
        assert_eq!(v[0][0].rest, Rest::Bar);
        assert!(whole_rest_alone(&[rest(10.0, 2.0, Q::int(4))], len));
        // a half rest alone in a bar that may be short is what it says, and in 4/4 a whole rest
        // is four quarters
        assert!(!whole_rest_alone(&[rest(10.0, 2.0, Q::int(2))], len));
        assert!(!whole_rest_alone(&[rest(10.0, 2.0, Q::int(4))], Q::int(4)));
    }

    #[test]
    fn a_small_note_under_a_full_one_or_set_apart_is_no_grace_note() {
        let small = |x: f64, dur: Q| {
            let mut e = note(x, 12.0, dur, false);
            e.grace = Some(false);
            e
        };
        let (q, e8) = (Q::ONE, Q::new(1, 2));
        let full = [note(0.0, 8.0, q, true), note(10.0, 8.0, q, true)];
        // a small quarter under the second quarter (its head a little aside): sung with it
        assert!(small_note_in_a_column(&[small(10.2, q)], &full, 1.0));
        // a small eighth set before the second quarter leads to it
        assert!(!small_note_in_a_column(&[small(8.3, e8)], &full, 1.0));
        // the first of a run of small sixteenths over a bass eighth is shorter than it
        let bass = [note(0.0, 14.0, e8, true)];
        assert!(!small_note_in_a_column(
            &[small(0.2, Q::new(1, 4))],
            &bass,
            1.0
        ));
        // a slashed one is a grace note wherever it stands
        let mut slashed = small(10.2, q);
        slashed.grace = Some(true);
        assert!(!small_note_in_a_column(&[slashed], &full, 1.0));

        // a small quarter four spaces clear of the next note has time of its own
        let all = [full[0].clone(), small(4.0, q), full[1].clone()];
        assert!(small_note_set_apart(&[small(4.0, q)], &all, 1.0));
        // close before its note it is a grace note; an eighth is one even set apart
        let all = [full[0].clone(), small(8.0, q), full[1].clone()];
        assert!(!small_note_set_apart(&[small(8.0, q)], &all, 1.0));
        let all = [full[0].clone(), small(4.0, e8), full[1].clone()];
        assert!(!small_note_set_apart(&[small(4.0, e8)], &all, 1.0));
    }

    #[test]
    fn a_bar_with_a_small_note_under_a_full_one_has_two_voices() {
        // three quarters stemmed up, and under the second a small quarter stemmed down: the
        // singer's other note, not a grace note before the third
        let mut alt = note(10.2, 12.0, Q::ONE, false);
        alt.grace = Some(false);
        let evs = vec![
            note(0.0, 8.0, Q::ONE, true),
            note(10.0, 8.0, Q::ONE, true),
            alt,
            note(20.0, 8.0, Q::ONE, true),
        ];
        // the small note is in time, at the second quarter: never a grace note dropped out
        // of the bar's time
        let v = voices_of(evs, 1.0, Q::int(3), Some(30.0), false).unwrap();
        let small: Vec<&Ev> = v.iter().flatten().filter(|e| e.y() == 12.0).collect();
        assert_eq!(small.len(), 1);
        assert_eq!(small[0].grace, None);
        assert_eq!(small[0].takes(), Q::ONE);
    }

    #[test]
    fn two_heads_at_one_height_either_side_of_a_stem_are_two_notes() {
        let head = |x0: f64, y: f64| Glyph {
            code: 0xE0A4,
            x0,
            x1: x0 + 1.2,
            y,
            size: 4.0,
        };
        // g3 left of the stem and g3 right of it: two voices in unison
        let (first, second) = unison_on_a_stem(vec![head(0.0, 10.0), head(1.2, 10.0)], 1.0);
        assert_eq!((first.len(), second.len()), (1, 1));
        assert_eq!(second[0].x0, 1.2);
        // a second (the next step, set across the stem) is one chord
        let (first, second) = unison_on_a_stem(vec![head(0.0, 10.0), head(1.2, 9.5)], 1.0);
        assert_eq!((first.len(), second.len()), (2, 0));
    }

    #[test]
    fn a_stem_far_from_the_staff_is_kept_for_the_head_it_holds() {
        // a head eight spaces under the staff, stemmed down from its left
        let h = Glyph {
            code: 0xE0A3,
            x0: 20.0,
            x1: 21.2,
            y: 112.0,
            size: 4.0,
        };
        let stem = |x: f64| VLine {
            x,
            y0: 112.2,
            y1: 115.0,
            w: 0.1,
        };
        assert!(stem_of_a_far_head(&stem(20.05), &[h], 1.0));
        assert!(!stem_of_a_far_head(&stem(30.0), &[h], 1.0));
    }

    #[test]
    fn a_note_beside_its_unison_takes_the_dot_printed_twice_past_it() {
        let glyph = |code: u32, x0: f64, x1: f64| Glyph {
            code,
            x0,
            x1,
            y: 10.0,
            size: 4.0,
        };
        // a quarter's head, a half's head touching its right, and past it a dot
        let quarter = glyph(0xE0A4, 0.0, 1.2);
        let half = glyph(0xE0A3, 1.3, 2.5);
        let dot = glyph(smufl::DOT, 3.0, 3.4);
        let heads = [quarter, half];
        // printed twice: one is the quarter's
        assert_eq!(
            dots_past_unison(&[quarter], &heads, &[quarter, half, dot, dot], 1.0),
            1
        );
        // printed once: the half's alone
        assert_eq!(
            dots_past_unison(&[quarter], &heads, &[quarter, half, dot], 1.0),
            0
        );
        // and no head beside the half: none
        assert_eq!(dots_past_unison(&[half], &heads, &[dot, dot], 1.0), 0);
    }

    #[test]
    fn a_voice_whose_rests_are_hidden_is_filled_with_blank_time() {
        // upper: a quarter then four sixteenths; lower: three sixteenths after a hidden one
        let q = Q::new(1, 4);
        let ev = vec![
            note(0.0, 10.0, Q::ONE, true),
            note(0.0, 10.0, q, false),
            note(2.0, 12.0, q, false),
            note(4.0, 12.0, q, false),
            note(6.0, 12.0, q, false),
            note(8.0, 10.0, q, true),
            note(10.0, 10.0, q, true),
            note(12.0, 10.0, q, true),
            note(14.0, 10.0, q, true),
        ];
        let v = voices_of(ev, 1.0, Q::int(2), Some(16.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert_eq!(total(&v[1]), Q::int(2));
        assert_eq!(v[1].last().unwrap().rest, Rest::Blank);
    }

    #[test]
    fn rests_that_stand_in_another_voices_columns_are_a_voice_of_rests_alone() {
        let r = |x: f64, dur: Q| {
            let mut e = Ev::new(Vec::new(), None, None);
            e.rest = Rest::Printed(Glyph {
                code: 0xE4E5,
                x0: x,
                x1: x + 1.0,
                y: 2.0,
                size: 1.0,
            });
            (e.dur, e.x) = (dur, x);
            e
        };
        let sixteenth = Q::new(1, 4);
        // 2/4: eight sixteenths, and under the fifth a sixteenth rest, then another under the
        // sixth and an eighth rest under the seventh: a hidden quarter rest, then those
        let notes: Vec<Ev> = (0..8)
            .map(|k| note(4.0 * k as f64, 0.0, sixteenth, true))
            .collect();
        let mut evs = notes.clone();
        evs.extend([
            r(16.0, sixteenth),
            r(20.0, sixteenth),
            r(24.0, Q::new(1, 2)),
        ]);
        let voices = rests_apart(&evs, 1.0, Q::int(2), false).unwrap();
        assert_eq!(voices.len(), 2);
        assert!(voices[0].iter().all(|e| e.is_note()) && voices[0].len() == 8);
        let lower: Vec<(bool, Q)> = (voices[1].iter())
            .map(|e| (e.rest == Rest::Blank, e.dur))
            .collect();
        let want = [
            (true, Q::ONE),
            (false, sixteenth),
            (false, sixteenth),
            (false, Q::new(1, 2)),
        ];
        assert_eq!(lower, want);
        // a rest the first voice needs is its own: a dotted quarter, an eighth and two eighth
        // rests in 6/8, with a third eighth rest under the first note
        let evs = vec![
            note(0.0, 0.0, Q::new(3, 2), false),
            r(0.2, Q::new(1, 2)),
            note(8.0, 0.0, Q::new(1, 2), false),
            r(12.0, Q::new(1, 2)),
            r(16.0, Q::new(1, 2)),
        ];
        let voices = rests_apart(&evs, 1.0, Q::int(3), false).unwrap();
        assert_eq!((voices[0].len(), voices[1].len()), (4, 2));
        assert!(voices[1][1].rest == Rest::Blank && voices[1][1].dur == Q::new(5, 2));
        // no rest is made up, and none is set apart that stands in no column of the notes':
        // a bar a quarter short stays unread, and so does one with a rest between two columns
        assert!(rests_apart(&notes[..6], 1.0, Q::int(2), false).is_none());
        let mut between = notes.clone();
        between.push(r(18.0, sixteenth));
        assert!(rests_apart(&between, 1.0, Q::int(2), false).is_none());
        // (a bar its first voice fills reads the same where it might have been short)
        assert!(rests_apart(&evs, 1.0, Q::int(3), true).is_some());
        // a pickup: an eighth, and the other voice's eighth rest under it, in a bar of 2/4
        let h = Q::new(1, 2);
        let pickup = vec![note(0.0, 6.0, h, false), rest(0.0, 2.0, h)];
        assert!(rests_apart(&pickup, 1.0, Q::int(2), false).is_none());
        let voices = rests_apart(&pickup, 1.0, Q::int(2), true).unwrap();
        assert_eq!((total(&voices[0]), total(&voices[1])), (h, h));
        // (not where the rests apart would leave blank time in the short bar)
        let longer = vec![
            note(0.0, 6.0, h, false),
            note(3.0, 6.0, h, false),
            rest(3.0, 2.0, h),
        ];
        assert!(rests_apart(&longer, 1.0, Q::int(2), true).is_none());
    }

    fn rest(x: f64, y: f64, dur: Q) -> Ev {
        let g = Glyph {
            code: 0xE4E5,
            x0: x,
            x1: x + 1.0,
            y,
            size: 1.0,
        };
        let mut e = Ev::new(Vec::new(), None, None);
        e.rest = Rest::Printed(g);
        e.dur = dur;
        e.x = x;
        e
    }

    fn whole(x: f64, y: f64) -> Ev {
        let mut e = note(x, y, Q::int(4), true);
        e.up = None;
        e.stem = None;
        e
    }

    #[test]
    fn a_rest_goes_to_the_voice_it_fills() {
        // a held whole note over quarters and rests in turn: the rests stand higher than the
        // quarters but are theirs
        let ev = vec![
            whole(0.0, 6.0),
            rest(0.1, 8.0, Q::ONE),
            note(3.0, 9.0, Q::ONE, false),
            rest(6.0, 8.0, Q::ONE),
            note(9.0, 9.0, Q::ONE, false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(12.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert_eq!(v[0].len(), 1);
        assert_eq!(total(&v[1]), Q::int(4));
    }

    #[test]
    fn a_voice_entering_under_a_long_note_ends_with_the_bar() {
        // two eighths and a dotted half over two quarters set in after two hidden beats: by
        // place the first quarter falls nearer 1.8 beats than 2
        let ev = vec![
            note(2.18, 3.0, Q::new(1, 2), true),
            note(8.08, 3.5, Q::new(1, 2), true),
            note(13.97, 3.5, Q::int(3), true),
            note(20.61, 5.27, Q::int(1), false),
            note(29.46, 7.03, Q::int(1), false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(38.4), false).unwrap();
        let lens: Vec<Q> = v[1].iter().map(|e| e.dur).collect();
        assert_eq!(lens, vec![Q::int(2), Q::int(1), Q::int(1)]);
        assert_eq!(v[1][0].rest, Rest::Blank);
    }

    #[test]
    fn two_voices_that_meet_again_end_the_bar_as_one() {
        // a half over two quarters; then one voice, its chords stemmed up and then down
        let ev = vec![
            note(0.0, 6.0, Q::int(2), true),
            note(0.5, 9.0, Q::ONE, false),
            note(3.0, 9.5, Q::ONE, false),
            note(6.0, 5.0, Q::ONE, true),
            note(9.0, 4.0, Q::ONE, false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(12.0), false).unwrap();
        // (which voice writes the last notes may go either way: when each note sounds may not)
        let mut sounds: Vec<(Q, Q)> = Vec::new();
        for voice in &v {
            assert_eq!(total(voice), Q::int(4));
            let mut at = Q::ZERO;
            for e in voice {
                if e.is_note() {
                    sounds.push((at, e.dur));
                }
                at += e.dur;
            }
        }
        sounds.sort();
        let q = Q::ONE;
        assert_eq!(
            sounds,
            vec![
                (Q::ZERO, q),
                (Q::ZERO, Q::int(2)),
                (q, q),
                (Q::int(2), q),
                (Q::int(3), q)
            ]
        );
    }

    #[test]
    fn one_voice_that_parts_into_two_starts_the_bar_alone() {
        // an eighth and two sixteenths stemmed down, then a dotted half stemmed up over two
        // quarters entering a beat after it; nothing sounds at once where it starts
        let s = Q::new(1, 4);
        let ev = vec![
            note(1.3, 7.0, Q::new(1, 2), false),
            note(4.1, 6.5, s, false),
            note(5.9, 5.5, s, false),
            note(7.8, 5.5, Q::int(3), true),
            note(10.4, 9.0, Q::ONE, false),
            note(14.5, 7.0, Q::ONE, false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(19.2), false).unwrap();
        assert_eq!(v[0].len(), 4);
        assert_eq!(total(&v[0]), Q::int(4));
        let lens: Vec<Q> = v[1].iter().map(|e| e.dur).collect();
        assert_eq!(lens, vec![Q::int(2), Q::ONE, Q::ONE]);
        assert_eq!(v[1][0].rest, Rest::Blank);
    }

    #[test]
    fn a_note_is_moved_from_its_stem_s_voice_only_where_that_voice_is_silent() {
        let a = note(0.0, 5.0, Q::int(2), true);
        let b = note(4.0, 5.0, Q::int(2), true);
        let c = note(0.0, 9.0, Q::int(2), false);
        let blank = Ev::spacer(Q::int(2), 4.0);
        let gap = Ev::spacer(Q::ONE, 0.0);
        let d = note(1.0, 9.0, Q::ONE, false);
        let end = Ev::spacer(Q::int(2), 2.0);
        // `b` sounds where the lower voice is blank
        let quiet = [vec![a.clone(), b.clone()], vec![c.clone(), blank.clone()]];
        assert!(moved_where_silent(&quiet, &[&b]));
        // where the lower voice has a note
        let busy = [
            vec![a.clone(), b.clone()],
            vec![c, note(4.0, 9.0, Q::int(2), false)],
        ];
        assert!(!moved_where_silent(&busy, &[&b]));
        // where the lower voice sounds only between two stretches of the upper one alone
        let between = [vec![a, b.clone()], vec![gap, d, end]];
        assert!(!moved_where_silent(&between, &[&b]));
    }

    #[test]
    fn straight_eighths_beside_a_triplet_go_straight_on() {
        // above: three triplet quarters and a half; below: two eighths (the second beside the
        // triplet's second note), a quarter rest, two eighths, and a beat with nothing
        let t = Q::new(2, 3);
        let h = Q::new(1, 2);
        let upper = vec![
            note(0.0, 3.0, t, true),
            note(4.0, 3.0, t, true),
            note(8.0, 3.0, t, true),
            note(12.0, 3.0, Q::int(2), true),
        ];
        let lower = vec![
            note(0.0, 7.0, h, false),
            note(3.8, 7.0, h, false),
            rest(6.0, 7.0, Q::ONE),
            note(12.0, 7.0, h, false),
            note(13.5, 7.0, h, false),
        ];
        let v = fill_two(upper, lower, 1.0, Q::int(4), Some(20.0), false).unwrap();
        let lens: Vec<Q> = v[1].iter().map(|e| e.dur).collect();
        assert_eq!(lens, vec![h, h, Q::ONE, h, h, Q::ONE]);
        assert_eq!(v[1][5].rest, Rest::Blank);
    }

    #[test]
    fn a_held_note_and_a_low_rest_under_a_tuplet_s_number_are_not_its() {
        // a number below three quarters stemmed down to it: the whole note struck with the first,
        // and the rest beside them standing above their heads, are the other voice's
        let stemmed = |x: f64| {
            let mut e = note(x, 10.0, Q::ONE, false);
            e.stem = Some(VLine {
                x: x + 1.0,
                y0: 10.0,
                y1: 13.5,
                w: 0.1,
            });
            e
        };
        let out = vec![
            whole(0.0, 6.0),
            stemmed(0.1),
            stemmed(4.0),
            rest(6.0, 6.0, Q::ONE),
            stemmed(8.0),
        ];
        let mut members = vec![0, 1, 2, 3, 4];
        drop_held_beside(&out, &mut members, 15.0, 1.0);
        assert_eq!(members, vec![1, 2, 4]);
        // a rest among the heads is the tuplet's
        let mut out = out;
        out[3] = rest(6.0, 10.5, Q::ONE);
        let mut members = vec![1, 2, 3, 4];
        drop_held_beside(&out, &mut members, 15.0, 1.0);
        assert_eq!(members, vec![1, 2, 3, 4]);
    }

    #[test]
    fn a_whole_rest_over_a_note_is_the_other_voice_resting() {
        // a half rest and two quarters, the upper voice's whole rest standing over the first
        let ev = vec![
            rest(0.0, 8.0, Q::int(2)),
            note(6.0, 8.0, Q::int(1), false),
            rest(6.2, 2.0, Q::int(4)),
            note(10.0, 9.0, Q::int(1), false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(14.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert_eq!(v[0].len(), 1);
        assert_eq!(v[0][0].rest, Rest::Bar);
        assert_eq!(total(&v[1]), Q::int(4));
        // the rest under the notes is the lower voice's
        let ev = vec![
            rest(0.0, 8.0, Q::int(2)),
            note(6.0, 8.0, Q::int(1), false),
            rest(6.2, 14.0, Q::int(4)),
            note(10.0, 9.0, Q::int(1), false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(14.0), false).unwrap();
        assert_eq!(v[1][0].rest, Rest::Bar);
    }

    #[test]
    fn a_whole_rest_beside_notes_is_the_other_voice_resting() {
        let ev = vec![
            note(0.0, 8.0, Q::int(2), false),
            rest(4.0, 4.0, Q::int(4)),
            note(8.0, 8.0, Q::int(2), false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(12.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert_eq!(v[0][0].rest, Rest::Bar);
        assert_eq!(total(&v[1]), Q::int(4));
    }

    #[test]
    fn a_stem_down_set_beside_its_chord_starts_with_it() {
        // the lower voice's half, a head's width left of the upper's first quarter, then a
        // dotted quarter's worth straight on
        let ev = vec![
            note(-1.2, 9.0, Q::new(3, 2), false),
            note(0.0, 6.0, Q::ONE, true),
            note(3.0, 6.0, Q::ONE, true),
            note(4.0, 9.0, Q::ONE, false),
            note(6.0, 6.0, Q::ONE, true),
            note(9.0, 6.0, Q::ONE, true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(12.0), false).unwrap();
        assert_eq!(total(&v[1]), Q::int(4));
        // the dotted quarter, the quarter straight after it, then blank time
        assert_eq!(v[1][1].dur, Q::ONE);
        assert_eq!(v[1][2].rest, Rest::Blank);
    }

    #[test]
    fn grace_notes_take_no_time_and_lead_to_their_note() {
        let mut g = note(-1.0, 6.0, Q::new(1, 2), true);
        g.grace = Some(true);
        let ev = vec![
            g,
            note(0.0, 6.0, Q::int(2), true),
            note(4.0, 6.0, Q::int(2), true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(8.0), false).unwrap();
        assert_eq!(v.len(), 1);
        assert_eq!(v[0][0].grace, Some(true));
        assert_eq!(total(&v[0]), Q::int(4));
    }

    #[test]
    fn small_notes_the_bar_needs_are_cue_notes() {
        let mut a = note(0.0, 6.0, Q::int(2), true);
        a.grace = Some(false);
        let ev = vec![a, note(4.0, 6.0, Q::int(2), true)];
        let v = voices_of(ev, 1.0, Q::int(4), Some(8.0), false).unwrap();
        assert_eq!(total(&v[0]), Q::int(4));
        assert!(v[0].iter().all(|e| e.grace.is_none()));
    }

    #[test]
    fn a_bracket_drawn_filled_makes_its_notes_a_tuplet() {
        // three eighths under a "3" between two halves of a bracket, each a filled shape with its
        // hook at the outer end
        let staff = Staff {
            lines: [20.0, 21.0, 22.0, 23.0, 24.0],
            left: 0.0,
            right: 30.0,
            breaks: Vec::new(),
        };
        let three = Glyph {
            code: 0xE883,
            x0: 13.5,
            x1: 14.5,
            y: 17.5,
            size: 1.0,
        };
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            polys: vec![
                vec![
                    (9.0, 17.6),
                    (9.0, 16.8),
                    (13.2, 16.8),
                    (13.2, 17.1),
                    (9.3, 17.1),
                    (9.3, 17.6),
                ],
                vec![
                    (14.8, 16.8),
                    (19.0, 16.8),
                    (19.0, 17.6),
                    (18.7, 17.6),
                    (18.7, 17.1),
                    (14.8, 17.1),
                ],
            ],
            ..Page::default()
        };
        let half = Q::new(1, 2);
        let mut out = vec![
            note(10.0, 22.0, half, true),
            note(14.0, 21.5, half, true),
            note(18.0, 21.0, half, true),
        ];
        place_tuplets(&pg, &[three], &staff, 0.0, 30.0, 1.0, &mut out);
        for e in &out {
            assert_eq!(e.dur, Q::new(1, 3));
            assert_eq!(e.written(), half);
        }
    }

    #[test]
    fn two_voices_stemmed_one_way_are_told_apart_by_height() {
        // every stem down: above, a rest, three eighths and two quarters; below, a half and two
        // quarters, sounding with them
        let h = Q::new(1, 2);
        let ev = vec![
            note(0.0, 14.0, Q::int(2), false),
            rest(0.0, 8.0, h),
            note(2.0, 8.0, h, false),
            note(4.0, 8.0, h, false),
            note(6.0, 8.0, h, false),
            note(8.0, 8.0, Q::ONE, false),
            note(8.0, 14.0, Q::ONE, false),
            note(12.0, 8.0, Q::ONE, false),
            note(12.0, 14.0, Q::ONE, false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(16.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert!(v[0].iter().filter(|e| e.is_note()).all(|e| e.y() < 10.0));
        assert!(v[1].iter().all(|e| e.y() > 10.0));
        assert_eq!(total(&v[0]), Q::int(4));
        assert_eq!(total(&v[1]), Q::int(4));
    }

    #[test]
    fn a_small_note_after_the_last_is_the_resting_voice_s_cue() {
        // the voice sings a half and two quarters; the other rests, then has a small eighth
        // (stemmed up, as the other part's) at the end
        let h = Q::new(1, 2);
        let mut cue = note(7.0, 6.0, h, true);
        cue.grace = Some(false);
        let ev = vec![
            note(0.0, 6.0, Q::int(2), true),
            rest(0.0, 10.0, Q::int(2)),
            note(4.0, 6.0, Q::ONE, true),
            rest(4.0, 10.0, Q::ONE),
            note(6.0, 6.0, Q::ONE, true),
            rest(6.0, 10.0, h),
            cue,
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(10.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert!(v.iter().flatten().all(|e| e.grace.is_none()));
        assert_eq!(total(&v[0]), Q::int(4));
        assert_eq!(total(&v[1]), Q::int(4));
    }

    #[test]
    fn a_small_note_at_a_rest_s_place_is_no_grace_note() {
        // a quarter rest with a small eighth over it (another verse's note), then a quarter
        let h = Q::new(1, 2);
        let mut small = note(0.2, 6.0, h, true);
        small.heads[0].size = 0.6;
        small.grace = Some(false);
        small.stem = Some(VLine {
            x: 1.0,
            y0: 2.5,
            y1: 6.0,
            w: 0.1,
        });
        let full = [rest(0.0, 10.0, Q::ONE), note(4.0, 6.0, Q::ONE, true)];
        assert!(small_note_by_a_rest(&[small.clone()], &full, 1.0));
        // (not one before a note with no rest there, nor one a rest's own size)
        assert!(!small_note_by_a_rest(&[small.clone()], &full[1..], 1.0));
        let mut far = small.clone();
        far.heads[0].x0 += 3.0;
        far.heads[0].x1 += 3.0;
        assert!(!small_note_by_a_rest(&[far], &full, 1.0));
        small.heads[0].size = 1.0;
        assert!(!small_note_by_a_rest(&[small], &full, 1.0));
    }

    #[test]
    fn a_voice_whose_stems_turn_beside_a_whole_note_is_found_by_place() {
        // 4/4: a whole note, and eight eighths over it whose stems turn down after the fifth
        let h = Q::new(1, 2);
        let mut whole = note(0.0, 12.0, Q::int(4), true);
        whole.up = None;
        let mut ev = vec![whole];
        ev.extend((0..8).map(|k| note(0.1 + 3.0 * k as f64, 6.0, h, k < 5)));
        assert!(voices_by_time(&ev, 1.0, Q::int(4), false).is_none());
        let v = voices_of(ev.clone(), 1.0, Q::int(4), Some(30.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert_eq!((v[0].len(), v[1].len()), (8, 1));
        assert!(v.iter().all(|voice| total(voice) == Q::int(4)));
        // a note that stands in no column but would have to start with another: not read
        let mut off = ev.clone();
        off.push(note(13.5, 9.0, Q::int(2), false));
        off[0].dur = Q::int(2);
        assert!(voices_by_place(&off, 1.0, Q::int(4), false).is_none());
        // nor in a bar that may be short, nor with a dot that may be another note's
        assert!(voices_by_place(&ev, 1.0, Q::int(4), true).is_none());
        ev[3].dots_partial = true;
        assert!(voices_by_place(&ev, 1.0, Q::int(4), false).is_none());
    }

    #[test]
    fn a_note_clear_of_the_full_voice_s_note_does_not_start_with_it() {
        // 3/4: three quarters below; above, after an eighth not printed, three eighths, and
        // after another a last one that stands three spaces right of the third quarter
        let h = Q::new(1, 2);
        let ev = |last: f64| {
            let mut ev: Vec<Ev> = [0.0, 6.0, 12.0]
                .iter()
                .map(|&x| note(x, 9.0, Q::ONE, false))
                .collect();
            ev.extend([3.0, 6.0, 9.0, last].map(|x| note(x, 2.0, h, true)));
            ev
        };
        let starts = |v: &[Ev]| -> Vec<Q> {
            let mut t = Q::ZERO;
            let mut out = Vec::new();
            for e in v {
                if e.is_note() {
                    out.push(t);
                }
                t += e.takes();
            }
            out
        };
        let v = voices_of(ev(15.0), 1.0, Q::int(3), Some(18.0), false).unwrap();
        let upper = v.iter().find(|v| v.iter().any(|e| e.up == Some(true)));
        assert_eq!(
            starts(upper.unwrap()),
            vec![h, Q::ONE, Q::new(3, 2), Q::new(5, 2)]
        );
        // set just beside the quarter (for a second, or a flag), it starts with it
        let v = voices_of(ev(13.7), 1.0, Q::int(3), Some(18.0), false).unwrap();
        let upper = v.iter().find(|v| v.iter().any(|e| e.up == Some(true)));
        assert_eq!(
            starts(upper.unwrap()),
            vec![h, Q::ONE, Q::new(3, 2), Q::int(2)]
        );
    }

    #[test]
    fn a_tuplet_ratio_is_read_from_its_number() {
        assert_eq!(tuplet_ratio("3"), Some((3, 2)));
        assert_eq!(tuplet_ratio("5"), Some((5, 4)));
        assert_eq!(tuplet_ratio("6"), Some((6, 4)));
        assert_eq!(tuplet_ratio("2"), Some((2, 3)));
        assert_eq!(tuplet_ratio("3:2"), Some((3, 2)));
    }

    fn head(code: u32, x: f64, y: f64) -> Glyph {
        Glyph {
            code,
            x0: x,
            x1: x + 1.2,
            y,
            size: 4.0,
        }
    }

    fn band(x0: f64, x1: f64, y: f64, thick: f64) -> Vec<(f64, f64)> {
        vec![
            (x0, y),
            (x1, y - 1.0),
            (x1, y - 1.0 + thick),
            (x0, y + thick),
        ]
    }

    fn stem(x: f64, y0: f64, y1: f64) -> VLine {
        VLine { x, y0, y1, w: 0.1 }
    }

    /// A quarter stemmed up at x 5, with `more` ink beside it, read as one staff's bar.
    fn read_with(more: Vec<Glyph>, more_stems: Vec<VLine>) -> Vec<Ev> {
        let mut glyphs = vec![head(0xE0A4, 5.0, 22.0)];
        glyphs.extend(more);
        let mut vlines = vec![stem(6.2, 18.5, 22.0)];
        vlines.extend(more_stems);
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines,
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap()
    }

    fn ink(evs: &[Ev]) -> Vec<&'static str> {
        (evs.iter())
            .flat_map(|e| e.doubts.iter().copied())
            .filter(|d| {
                d.starts_with("a ")
                    && (d.contains("stem") || d.contains("flag") || d.contains("beam"))
            })
            .collect()
    }

    #[test]
    fn ink_a_note_uses_is_no_doubt() {
        assert!(ink(&read_with(Vec::new(), Vec::new())).is_empty());
        // a flag at its stem's tip is the note's: an eighth
        let evs = read_with(vec![head(0xE240, 6.2, 18.5)], Vec::new());
        assert_eq!(evs[0].dur, Q::new(1, 2));
        assert!(ink(&evs).is_empty(), "{:?}", ink(&evs));
    }

    #[test]
    fn a_stem_no_head_hangs_from_is_a_doubt_on_the_bar() {
        let evs = read_with(Vec::new(), vec![stem(15.0, 18.0, 21.5)]);
        assert_eq!(ink(&evs), vec![crate::doubt::INK_STEM_BARE]);
    }

    #[test]
    fn a_stem_with_another_staffs_head_at_its_end_is_not_this_staffs() {
        // the head is on the page, not among this staff's glyphs
        let glyphs = vec![head(0xE0A4, 5.0, 22.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: vec![glyphs[0], head(0xE0A4, 13.8, 26.0)],
            vlines: vec![stem(6.2, 18.5, 22.0), stem(15.0, 22.5, 26.0)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let evs = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ink(&evs).is_empty(), "{:?}", ink(&evs));
    }

    #[test]
    fn a_flag_on_no_stem_is_a_doubt_on_the_bar() {
        let evs = read_with(vec![head(0xE240, 15.0, 19.0)], Vec::new());
        assert_eq!(evs[0].dur, Q::ONE);
        assert_eq!(ink(&evs), vec![crate::doubt::INK_FLAG]);
    }

    #[test]
    fn a_whole_note_touching_another_at_its_place_is_a_unison() {
        // two whole heads at one place, the second set against the first's right: two voices
        // holding one note, at one time
        let glyphs = vec![head(0xE0A2, 5.0, 22.0), head(0xE0A2, 6.25, 22.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 2);
        assert_eq!(ev[0].x, ev[1].x);
        let v = voices_of(ev, 1.0, Q::int(4), Some(30.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert!(v.iter().all(|v| total(v) == Q::int(4)));
        // two whole notes a bar of 8 apart are one after the other
        let apart = vec![head(0xE0A2, 5.0, 22.0), head(0xE0A2, 15.0, 22.0)];
        let pg = Page {
            glyphs: apart.clone(),
            ..pg
        };
        let ev = read_staff_bar(&pg, &apart, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev[0].x != ev[1].x);
    }

    fn rect(x0: f64, x1: f64, y0: f64, y1: f64) -> Vec<(f64, f64)> {
        vec![(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    }

    #[test]
    fn a_beam_ending_on_other_stems_is_their_voices() {
        // voice A's stems at 10 and 20 end at 10; voice B's at 11 and 21 end at 11, its beam
        // just under A's
        let stems = vec![
            stem(10.0, 10.0, 18.0),
            stem(11.0, 11.0, 19.0),
            stem(20.0, 10.0, 18.0),
            stem(21.0, 11.0, 19.0),
        ];
        let b_beam = rect(11.0, 21.0, 11.0, 11.5);
        assert!(beam_of_another(&b_beam, &stems[2], true, &stems, 1.0));
        assert!(!beam_of_another(&b_beam, &stems[1], true, &stems, 1.0));
        // A's own second beam: its stems reach on past it
        let second = rect(10.0, 20.0, 10.75, 11.25);
        let a_only = vec![stems[0], stems[2]];
        assert!(!beam_of_another(&second, &stems[2], true, &a_only, 1.0));
    }

    #[test]
    fn a_dot_by_a_chord_set_nearer_is_that_chords() {
        // an upper chord (heads 18, 19) and a lower one set right of it (21, 22), dots in one
        // column at 20.5 and 21.5: the lower chord's
        let dot = |y: f64| Glyph {
            code: smufl::DOT,
            x0: 7.5,
            x1: 7.8,
            y,
            size: 4.0,
        };
        let inside = vec![dot(20.5), dot(21.5)];
        let chords = vec![(6.0, vec![18.0, 19.0]), (7.0, vec![21.0, 22.0])];
        assert!(dot_of_nearer(
            &chords,
            6.0,
            &[18.0, 19.0],
            &inside[0],
            &inside,
            1.0
        ));
        assert!(!dot_of_nearer(
            &chords,
            7.0,
            &[21.0, 22.0],
            &inside[0],
            &inside,
            1.0
        ));
    }

    #[test]
    fn flags_added_to_a_flag_are_counted_along_the_stem() {
        // a stem down from 10 to 15 (its tip at 15). Finale's 32nd: the eighth's flag two
        // spaces in, two added flags at the tip and a space in
        let st = stem(6.0, 10.0, 15.0);
        let mut pg = Page {
            glyphs: vec![
                head(0xE241, 6.0, 13.0),
                head(0xE251, 6.0, 14.0),
                head(0xE251, 6.0, 15.0),
                // another stem's, and one by this stem's notes
                head(0xE251, 9.0, 15.0),
                head(0xE251, 6.0, 10.2),
            ],
            ..Page::default()
        };
        assert_eq!(added_flags(&pg, &st, false, 1.0), 2);
        assert_eq!(inward(&st, false, 13.0), 2.0);
        // Sibelius's: one just past the tip of a stem up
        pg.glyphs = vec![head(0xE242, 6.0, 10.0), head(0xE250, 6.0, 9.75)];
        assert_eq!(added_flags(&pg, &st, true, 1.0), 1);
        assert_eq!(added_flags(&pg, &st, false, 1.0), 0);
    }

    #[test]
    fn voices_set_beside_each_other_are_timed_together() {
        // a quarter rest, then two voices stemmed up, the lower's chords a head's width right
        // of the upper's: eighth, eighth, quarter, quarter each
        let h = Q::new(1, 2);
        let ev = vec![
            rest(1.6, 22.0, Q::ONE),
            note(5.7, 18.8, h, true),
            note(6.4, 21.0, h, true),
            note(9.8, 18.8, h, true),
            note(11.2, 21.0, h, true),
            note(14.1, 18.0, Q::ONE, true),
            note(14.8, 20.0, Q::ONE, true),
            note(18.9, 19.0, Q::ONE, true),
            note(20.3, 20.0, Q::ONE, true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(23.0), false).unwrap();
        assert_eq!(v.len(), 2);
        assert!(v.iter().all(|v| total(v) == Q::int(4)));
        assert!(v[0].iter().filter(|e| e.is_note()).all(|e| e.y() < 20.0));
    }

    #[test]
    fn voices_one_way_are_found_by_their_time() {
        // two voices stemmed up, the lower's notes set well right past the upper's dots and
        // flags: dotted quarter, eighth, half each
        let ev = vec![
            note(1.6, 20.5, Q::new(3, 2), true),
            note(4.5, 21.0, Q::new(3, 2), true),
            note(9.9, 20.5, Q::new(1, 2), true),
            note(13.0, 22.5, Q::new(1, 2), true),
            note(16.0, 20.5, Q::int(2), true),
            note(18.0, 22.5, Q::int(2), true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(22.0), false).unwrap();
        assert_eq!(v.len(), 2);
        let xs: Vec<Vec<f64>> = v.iter().map(|v| v.iter().map(|e| e.x).collect()).collect();
        assert_eq!(xs, vec![vec![1.6, 9.9, 16.0], vec![4.5, 13.0, 18.0]]);
        // a third voice: a whole note held under two stemmed voices, set right past their dots
        let ev = vec![
            note(3.2, 23.5, Q::new(3, 2), false),
            note(3.2, 22.5, Q::new(3, 2), true),
            whole(7.0, 23.5),
            note(18.0, 23.0, Q::new(1, 2), false),
            note(18.0, 22.0, Q::new(1, 2), true),
            note(23.5, 22.5, Q::int(2), false),
            note(23.5, 21.5, Q::ONE, true),
            note(30.0, 21.0, Q::ONE, true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(34.0), false).unwrap();
        assert_eq!(v.len(), 3);
        assert!(v.iter().all(|v| total(v) == Q::int(4)));
        // notes that start later and stand further left fit no voices
        let ev = vec![
            note(1.0, 20.0, Q::int(2), true),
            note(9.0, 21.0, Q::int(2), true),
            note(12.0, 22.0, Q::int(4), true),
        ];
        assert!(voices_of(ev, 1.0, Q::int(4), Some(16.0), false).is_err());
    }

    #[test]
    fn a_note_left_of_the_full_voices_first_starts_the_bar() {
        // a half stemmed down set left of a dotted quarter stemmed up; the lower voice's beat
        // after its half hidden, then a quarter rest
        let h = Q::new(1, 2);
        let ev = vec![
            note(1.6, 23.0, Q::int(2), false),
            note(3.2, 24.5, Q::new(3, 2), true),
            note(8.2, 25.0, h, true),
            note(12.1, 25.5, h, true),
            note(17.1, 24.5, h, true),
            rest(21.2, 26.0, Q::ONE),
            note(21.2, 23.0, h, true),
            note(25.9, 22.5, h, true),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(30.0), false).unwrap();
        assert_eq!(v.len(), 2);
        let low = &v[1];
        assert_eq!(low[0].dur, Q::int(2));
        assert_eq!(low[1].rest, Rest::Blank);
    }

    #[test]
    fn a_half_rest_hangs_a_little_further_out() {
        let glyphs = vec![Glyph {
            code: 0xE4E4,
            x0: 5.0,
            x1: 6.0,
            y: 28.3,
            size: 4.0,
        }];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 1);
        // a quarter rest there is not this staff's
        let q = vec![Glyph {
            code: 0xE4E5,
            ..glyphs[0]
        }];
        let ev = read_staff_bar(&pg, &q, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.is_empty());
    }

    #[test]
    fn strokes_between_two_notes_are_a_tremolo() {
        // two half notes, three thick strokes floating between their stems: each half note
        // takes a quarter
        let glyphs = vec![head(0xE0A3, 5.0, 22.0), head(0xE0A3, 15.0, 23.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(6.2, 15.0, 22.0), stem(16.2, 16.0, 23.0)],
            polys: vec![
                band(7.0, 15.4, 17.0, 0.5),
                band(7.0, 15.4, 18.0, 0.5),
                band(7.0, 15.4, 19.0, 0.5),
            ],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 2);
        assert_eq!(ev[0].tremolo, Some(Trem::Start(3)));
        assert_eq!(ev[1].tremolo, Some(Trem::Stop));
        assert_eq!(ev[0].dur, Q::ONE);
        assert_eq!(ev[0].written(), Q::int(2));
        // a hairline (a hairpin drawn filled) is no stroke
        let thin = Page {
            polys: vec![band(7.0, 15.4, 17.0, 0.05)],
            ..pg.clone()
        };
        let ev = read_staff_bar(&thin, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.iter().all(|e| e.tremolo.is_none() && e.dur == Q::int(2)));
        // nor are strokes between a half and a dotted half: a tremolo's notes are written alike
        let mut unlike = glyphs.clone();
        unlike.push(Glyph {
            code: smufl::DOT,
            x0: 16.7,
            x1: 17.1,
            y: 22.5,
            size: 4.0,
        });
        let mixed = Page {
            glyphs: unlike.clone(),
            ..pg.clone()
        };
        let ev = read_staff_bar(&mixed, &unlike, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.iter().all(|e| e.tremolo.is_none()));
        assert_eq!((ev[0].dur, ev[1].dur), (Q::int(2), Q::int(3)));
        // (three of them are a tremolo's all the same, its other note not this one: in doubt)
        assert!(ev[0].doubts.contains(&crate::doubt::TREMOLO_UNLIKE));
        assert!(crate::doubt::KEPT.contains(&crate::doubt::TREMOLO_UNLIKE));
        let one = Page {
            polys: vec![band(7.0, 15.4, 17.0, 0.5)],
            ..mixed.clone()
        };
        let ev = read_staff_bar(&one, &unlike, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.iter().all(|e| e.tremolo.is_none()));
        // (no tremolo's doubt: but a stroke across two stems that nothing takes is ink unused)
        let doubts: Vec<&str> = ev.iter().flat_map(|e| e.doubts.iter().copied()).collect();
        assert_eq!(doubts, vec![crate::doubt::INK_BEAM]);
        // a stroke touching a third stem (another staff's beam) is none either
        let crossed = Page {
            vlines: vec![
                stem(6.2, 15.0, 22.0),
                stem(16.2, 16.0, 23.0),
                stem(11.0, 10.0, 17.0),
            ],
            polys: vec![band(7.0, 15.4, 17.0, 0.5)],
            ..pg.clone()
        };
        let ev = read_staff_bar(&crossed, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.iter().all(|e| e.tremolo.is_none()));
    }

    #[test]
    fn short_strokes_midway_between_two_quarters_are_a_tremolo() {
        // two quarter notes, their stems ten apart, and three short strokes floating midway
        // between the stems (a third of the way long): each quarter takes an eighth
        let glyphs = vec![head(0xE0A4, 5.0, 22.0), head(0xE0A4, 15.0, 23.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(6.2, 15.0, 22.0), stem(16.2, 16.0, 23.0)],
            polys: vec![
                band(9.6, 12.8, 17.0, 0.5),
                band(9.6, 12.8, 18.0, 0.5),
                band(9.6, 12.8, 19.0, 0.5),
            ],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev[0].tremolo, Some(Trem::Start(3)));
        assert_eq!(ev[1].tremolo, Some(Trem::Stop));
        assert_eq!(ev[0].dur, Q::new(1, 2));
        assert_eq!(ev[1].dur, Q::new(1, 2));
        // as short but off to one side (by the first stem): no tremolo
        let aside = Page {
            polys: vec![band(7.6, 10.8, 17.0, 0.5)],
            ..pg.clone()
        };
        let ev = read_staff_bar(&aside, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert!(ev.iter().all(|e| e.tremolo.is_none() && e.dur == Q::ONE));
    }

    #[test]
    fn two_voices_each_with_a_tremolo_of_their_own() {
        // two half notes stemmed up and two stemmed down under them, at the same places;
        // three strokes between the up stems over the heads, three between the down stems
        // under them: each voice's pair is a tremolo, each note taking a quarter
        let glyphs = vec![
            head(0xE0A3, 5.0, 21.0),
            head(0xE0A3, 15.0, 21.0),
            head(0xE0A3, 5.0, 23.0),
            head(0xE0A3, 15.0, 23.0),
        ];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![
                stem(6.2, 15.0, 21.0),
                stem(16.2, 15.0, 21.0),
                stem(5.0, 23.0, 29.0),
                stem(15.0, 23.0, 29.0),
            ],
            polys: vec![
                band(7.5, 13.0, 16.0, 0.5),
                band(7.5, 13.0, 17.0, 0.5),
                band(7.5, 13.0, 18.0, 0.5),
                band(6.5, 12.0, 26.0, 0.5),
                band(6.5, 12.0, 27.0, 0.5),
                band(6.5, 12.0, 28.0, 0.5),
            ],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 4);
        for e in &ev {
            let first = e.x < 10.0;
            assert_eq!(
                e.tremolo,
                Some(if first { Trem::Start(3) } else { Trem::Stop })
            );
            assert_eq!(e.dur, Q::ONE);
        }
    }

    #[test]
    fn a_32nd_s_flag_set_in_from_its_stem_s_tip_is_its_flag() {
        // a stem down from 22 to 26; the 32nd's flag (down) hangs 0.8 in from the tip
        let st = stem(5.0, 22.0, 26.0);
        let flag = |code: u32, y: f64| Glyph {
            code,
            x0: 5.0,
            x1: 6.0,
            y,
            size: 1.0,
        };
        assert!(flag_set_in(&flag(0xE245, 25.2), &st, false, 1.0));
        // an eighth's or a 16th's hangs at the tip, and nothing hangs two spaces in
        assert!(!flag_set_in(&flag(0xE241, 25.2), &st, false, 1.0));
        assert!(!flag_set_in(&flag(0xE243, 25.2), &st, false, 1.0));
        assert!(!flag_set_in(&flag(0xE245, 24.0), &st, false, 1.0));
        let glyphs = vec![head(0xE0A4, 5.0, 22.0), flag(0xE245, 25.2)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![st],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev[0].dur, Q::new(1, 8));
    }

    #[test]
    fn a_tremolo_s_first_note_is_the_one_written_like_its_second() {
        // a dotted half chord, stem up, and under it a half note, stem down, at one place; then
        // a half note, stem down: strokes between the two stems down are those two notes'
        let chord = note(0.0, 20.0, Q::int(3), true);
        let first = note(0.0, 24.0, Q::int(2), false);
        let second = note(8.0, 26.0, Q::int(2), false);
        let out = vec![chord, first, second];
        assert_eq!(tremolo_first(&out, &[0, 1, 2], 0, 2, 1.0), 1);
        assert_eq!(tremolo_first(&out, &[0, 1, 2], 1, 2, 1.0), 1);
        // with no other note at its place, the note before the second is the first
        assert_eq!(tremolo_first(&out[1..], &[0, 1], 0, 1, 1.0), 0);
    }

    #[test]
    fn a_slash_across_one_stem_is_a_tremolo_not_a_beam() {
        let glyphs = vec![head(0xE0A4, 5.0, 22.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(6.2, 16.0, 22.0)],
            polys: vec![band(5.4, 7.0, 18.5, 0.5), band(5.4, 7.0, 19.5, 0.5)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev[0].tremolo, Some(Trem::Single(2)));
        assert_eq!(ev[0].dur, Q::ONE);
    }

    #[test]
    fn heads_of_two_kinds_on_one_stem_are_two_notes() {
        // a half note and a quarter on one stem; and a whole note beside the stem is not on it
        let glyphs = vec![
            head(0xE0A3, 5.0, 21.0),
            head(0xE0A4, 5.0, 23.0),
            head(0xE0A2, 6.3, 24.0),
        ];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(6.2, 16.0, 23.0)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        let mut lens: Vec<Q> = ev.iter().map(|e| e.dur).collect();
        lens.sort();
        assert_eq!(lens, vec![Q::ONE, Q::int(2), Q::int(4)]);
        assert!(ev
            .iter()
            .find(|e| e.dur == Q::int(4))
            .unwrap()
            .stem
            .is_none());
    }

    #[test]
    fn grace_notes_after_the_bar_s_last_note_close_it() {
        // a whole note and two small notes after it: its closing notes
        let mut w = note(2.0, 22.0, Q::int(4), true);
        w.up = None;
        let mut a = note(20.0, 22.5, Q::new(1, 4), true);
        a.grace = Some(false);
        let mut b = note(22.0, 22.0, Q::new(1, 4), true);
        b.grace = Some(false);
        // (where a cue note reading fails: here the small notes would read as one)
        let v = voices_with(vec![w, b, a], 1.0, Q::int(4), Some(30.0), false, true).unwrap();
        assert_eq!(v.len(), 1);
        assert_eq!(v[0].len(), 3);
        assert!(v[0][0].grace.is_none());
        assert!(v[0][1..].iter().all(|e| e.grace_after));
        assert!(v[0][1].x < v[0][2].x);
    }

    fn staff_at_20() -> Staff {
        Staff {
            lines: [20.0, 21.0, 22.0, 23.0, 24.0],
            left: 0.0,
            right: 30.0,
            breaks: Vec::new(),
        }
    }

    fn digit(ch: char, x: f64, base: f64, run: usize) -> Letter {
        Letter {
            ch,
            x0: x,
            x1: x + 0.6,
            base,
            size: 1.0,
            run,
        }
    }

    /// Four eighths on one beam over the staff (stems up), the beam the page's first shape.
    fn four_beamed() -> (Vec<Ev>, Vec<(f64, f64)>) {
        let half = Q::new(1, 2);
        let mut out: Vec<Ev> = [10.0, 13.0, 16.0, 19.0]
            .iter()
            .map(|&x| note(x, 22.0, half, true))
            .collect();
        for e in &mut out {
            e.beam_polys.insert(0);
        }
        let beam = vec![(10.0, 17.0), (20.2, 17.0), (20.2, 17.5), (10.0, 17.5)];
        (out, beam)
    }

    #[test]
    fn fingering_over_a_beam_is_no_tuplet() {
        // 5 2 over the first two of four beamed eighths: fingers, not a 5:4 and a 2:3
        let (mut out, beam) = four_beamed();
        let pg = Page {
            width: 600.0,
            polys: vec![beam],
            letters: vec![digit('5', 10.0, 16.0, 1), digit('2', 13.0, 16.0, 2)],
            ..Page::default()
        };
        place_tuplets(&pg, &[], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out
            .iter()
            .all(|e| e.tuplets.is_empty() && e.dur == Q::new(1, 2)));
    }

    #[test]
    fn a_number_its_notes_do_not_divide_by_is_no_tuplet() {
        // a 3 over four beamed eighths: four eighths are no three of one value
        let (mut out, beam) = four_beamed();
        let three = Glyph {
            code: 0xE883,
            x0: 14.5,
            x1: 15.5,
            y: 16.2,
            size: 1.0,
        };
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            polys: vec![beam],
            ..Page::default()
        };
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out.iter().all(|e| e.tuplets.is_empty()));
    }

    #[test]
    fn a_chord_box_fret_is_no_bracket() {
        // a fret number 3 beside a chord box whose top fret, crossed by its strings, meets it
        // at its height: the eighths under it stay eighths
        let half = Q::new(1, 2);
        let mut out = vec![
            note(15.0, 22.0, half, true),
            note(16.5, 22.0, half, true),
            note(18.0, 22.0, half, true),
        ];
        let three = Glyph {
            code: 0xE883,
            x0: 13.5,
            x1: 14.5,
            y: 10.0,
            size: 1.0,
        };
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            hlines: vec![HLine {
                x0: 14.8,
                x1: 19.0,
                y: 9.5,
                w: 0.1,
            }],
            vlines: [15.6, 16.5, 17.4, 18.3]
                .iter()
                .map(|&x| VLine {
                    x,
                    y0: 9.0,
                    y1: 13.0,
                    w: 0.1,
                })
                .collect(),
            ..Page::default()
        };
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out.iter().all(|e| e.tuplets.is_empty()));
    }

    #[test]
    fn a_small_head_with_no_stem_before_a_note_is_a_grace_note() {
        // a small black head, no stem, then a quarter
        let small = Glyph {
            code: 0xE0A4,
            x0: 3.0,
            x1: 3.8,
            y: 21.0,
            size: 2.8,
        };
        let glyphs = vec![small, head(0xE0A4, 5.0, 22.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(6.2, 18.0, 22.0)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 2);
        assert_eq!(ev[0].grace, Some(false));
        assert_eq!(ev[1].grace, None);
        // a full-size head with no stem is still refused
        let glyphs = vec![head(0xE0A4, 3.0, 21.0), head(0xE0A4, 5.0, 22.0)];
        let pg = Page {
            glyphs: glyphs.clone(),
            ..pg
        };
        assert!(read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).is_err());
    }

    fn three_at(x: f64, y: f64) -> Glyph {
        Glyph {
            code: 0xE883,
            x0: x,
            x1: x + 1.0,
            y,
            size: 1.0,
        }
    }

    fn hook(x: f64, y0: f64, y1: f64) -> VLine {
        VLine { x, y0, y1, w: 0.1 }
    }

    #[test]
    fn a_bracket_of_hooks_alone_makes_its_one_note_a_tuplet() {
        // a dotted quarter under a 3 with only the bracket's hooks drawn either side of it, then
        // a quarter after it, outside
        let three = three_at(13.5, 17.5);
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            vlines: vec![hook(13.0, 17.0, 17.8), hook(15.0, 17.0, 17.8)],
            ..Page::default()
        };
        let mut out = vec![
            note(13.3, 22.0, Q::new(3, 2), true),
            note(18.0, 22.0, Q::ONE, true),
        ];
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert_eq!(out[0].dur, Q::ONE);
        assert_eq!(out[0].tuplets.len(), 1);
        assert_eq!(out[1].dur, Q::ONE);
        assert!(out[1].tuplets.is_empty());
    }

    #[test]
    fn a_note_past_a_bracket_s_end_beamed_on_is_the_next_group_s() {
        // three eighths under a bracketed 3; the next group's first head starts just inside the
        // bracket's end, beamed to notes past it
        let three = three_at(13.5, 17.5);
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            hlines: vec![
                HLine {
                    x0: 6.0,
                    x1: 13.0,
                    y: 17.0,
                    w: 0.1,
                },
                HLine {
                    x0: 15.0,
                    x1: 19.0,
                    y: 17.0,
                    w: 0.1,
                },
            ],
            ..Page::default()
        };
        let half = Q::new(1, 2);
        let mut out: Vec<Ev> = [7.0, 11.0, 15.0, 18.9, 22.0, 25.0]
            .iter()
            .enumerate()
            .map(|(k, &x)| {
                let mut e = note(x, 22.0, half, true);
                e.beam_polys.insert(usize::from(k >= 3));
                e
            })
            .collect();
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out[..3].iter().all(|e| e.dur == Q::new(1, 3)));
        assert!(out[3..]
            .iter()
            .all(|e| e.dur == half && e.tuplets.is_empty()));
    }

    #[test]
    fn a_chord_frame_s_fret_number_is_no_tuplet() {
        let pg = Page {
            width: 600.0,
            frames: vec![(10.0, 5.0, 16.0, 9.0)],
            ..Page::default()
        };
        let num = |x0: f64, y: f64| Number {
            text: "4".into(),
            x0,
            x1: x0 + 1.0,
            y,
            borrowed: false,
        };
        assert!(by_frame(&pg, &num(9.0, 5.5), 1.0));
        assert!(!by_frame(&pg, &num(20.0, 5.5), 1.0));
        assert!(!by_frame(&pg, &num(9.0, 12.0), 1.0));
    }

    #[test]
    fn a_bracket_hooked_away_from_the_staff_is_the_other_staff_s() {
        // a bracket over the staff at 20: hooked up, it holds notes above; hooked down, these
        let lines = vec![
            HLine {
                x0: 5.0,
                x1: 13.0,
                y: 17.0,
                w: 0.1,
            },
            HLine {
                x0: 15.0,
                x1: 19.0,
                y: 17.0,
                w: 0.1,
            },
        ];
        let n = Number {
            text: "3".into(),
            x0: 13.5,
            x1: 14.5,
            y: 17.0,
            borrowed: false,
        };
        let up = Page {
            width: 600.0,
            hlines: lines.clone(),
            vlines: vec![hook(5.0, 16.2, 17.0), hook(19.0, 16.2, 17.0)],
            ..Page::default()
        };
        let down = Page {
            width: 600.0,
            hlines: lines,
            vlines: vec![hook(5.0, 17.0, 17.8), hook(19.0, 17.0, 17.8)],
            ..Page::default()
        };
        assert!(hooked_away(&up, &n, &staff_at_20(), (5.0, 19.0), 1.0));
        assert!(!hooked_away(&down, &n, &staff_at_20(), (5.0, 19.0), 1.0));
    }

    #[test]
    fn a_short_last_bar_holds_no_more_than_its_time() {
        // a last bar (it may be short): above, a rest, two quarters and a rest; below, a dotted
        // half and a quarter. The first rest, standing low, is the upper voice's all the same:
        // given to the lower it would make that voice five beats long
        let ev = vec![
            rest(0.0, 3.0, Q::ONE),
            note(0.0, 5.5, Q::int(3), false),
            note(3.0, 0.0, Q::ONE, true),
            note(6.0, 0.0, Q::ONE, true),
            rest(9.0, -1.0, Q::ONE),
            note(9.0, 2.0, Q::ONE, false),
        ];
        let v = voices_of(ev, 1.0, Q::int(4), Some(12.0), true).unwrap();
        assert_eq!(total(&v[0]), Q::int(4));
        assert_eq!(total(&v[1]), Q::int(4));
        assert!(v[1].iter().all(|e| e.is_note()));
    }

    #[test]
    fn two_voices_each_resting_unseen_are_timed_together() {
        // a quarter stemmed up, then a half rest under the third beat; quarters stemmed down on
        // beats two, three and four: each voice leaves a beat unprinted
        let ev = vec![
            note(0.0, 8.0, Q::ONE, true),
            note(4.0, 2.0, Q::ONE, false),
            note(8.0, 1.5, Q::ONE, false),
            rest(8.0, 10.0, Q::int(2)),
            note(12.0, 1.0, Q::ONE, false),
        ];
        let v = voices_of(ev.clone(), 1.0, Q::int(4), Some(16.0), false).unwrap();
        let lens = |v: &[Ev]| -> Vec<(Q, bool)> {
            v.iter().map(|e| (e.dur, e.rest == Rest::Blank)).collect()
        };
        assert_eq!(
            lens(&v[0]),
            vec![(Q::ONE, false), (Q::ONE, true), (Q::int(2), false)]
        );
        assert_eq!(
            lens(&v[1]),
            vec![
                (Q::ONE, true),
                (Q::ONE, false),
                (Q::ONE, false),
                (Q::ONE, false)
            ]
        );
        // with nothing from the third beat on, the two do not fill the bar: no reading
        assert!(voices_of(ev[..3].to_vec(), 1.0, Q::int(4), Some(16.0), false).is_err());
    }

    #[test]
    fn a_last_note_stemmed_the_other_way_ends_its_voice() {
        // above, three quarters; below, a half and a half rest; and on the fourth beat, alone, a
        // chord stemmed down that only the upper voice has room for
        let ev = vec![
            note(0.0, 2.0, Q::ONE, true),
            note(0.0, 8.0, Q::int(2), false),
            note(3.0, 2.0, Q::ONE, true),
            note(6.0, 3.0, Q::ONE, true),
            rest(6.0, 9.0, Q::int(2)),
            note(9.0, 1.0, Q::ONE, false),
        ];
        let v = voices_of(ev.clone(), 1.0, Q::int(4), Some(12.0), false).unwrap();
        assert_eq!(total(&v[0]), Q::int(4));
        assert_eq!(v[0].last().unwrap().x, 9.0);
        assert_eq!(v[1].len(), 2);
        // a beamed note's beam says its voice: it is not turned (`voices_by_place` may still
        // read the bar, where the notes' places leave one way only)
        let mut beamed = ev;
        beamed[5].beam_polys.insert(0);
        assert!(turned_tail(&beamed, 1.0, Q::int(4), Some(12.0), false).is_none());
    }

    /// A "3" over or under the staff, between the two halves of a filled bracket from x 9 to 19.
    fn bracketed_three(y: f64, below: bool) -> (Glyph, Page) {
        let three = Glyph {
            code: 0xE883,
            x0: 13.5,
            x1: 14.5,
            y: y + 0.5,
            size: 1.0,
        };
        // each half's hook at its outer end, toward the notes
        let (a, b) = if below {
            (y - 0.8, y - 0.2)
        } else {
            (y + 0.6, y - 0.2)
        };
        let pg = Page {
            width: 600.0,
            glyphs: vec![three],
            polys: vec![
                vec![
                    (9.0, a),
                    (9.0, b),
                    (13.2, b),
                    (13.2, b + 0.3),
                    (9.3, b + 0.3),
                    (9.3, a),
                ],
                vec![
                    (14.8, b),
                    (19.0, b),
                    (19.0, a),
                    (18.7, a),
                    (18.7, b + 0.3),
                    (14.8, b + 0.3),
                ],
            ],
            ..Page::default()
        };
        (three, pg)
    }

    #[test]
    fn a_number_that_is_no_tuplet_turns_no_stems() {
        // a 3 under the staff over a half stemmed down and three chords stemmed up: its notes
        // (the half and the two chords beside no other voice's) are no three of one value, so
        // it is no tuplet, and the chords keep their stems
        let (three, pg) = bracketed_three(28.0, true);
        let mut out = vec![
            note(10.0, 22.0, Q::ONE, true),
            note(10.0, 23.0, Q::int(2), false),
            note(14.0, 22.0, Q::ONE, true),
            note(18.0, 22.0, Q::ONE, true),
        ];
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out.iter().all(|e| e.tuplets.is_empty()));
        assert_eq!(out[2].up, Some(true));
        assert_eq!(out[3].up, Some(true));
    }

    #[test]
    fn a_rest_over_the_other_voice_s_note_starts_the_tuplet() {
        // a bracketed 3 over an eighth rest and two eighths; under the rest, the lower voice's
        // half: the rest is the tuplet's, the half is not
        let (three, pg) = bracketed_three(17.0, false);
        let half = Q::new(1, 2);
        let mut out = vec![
            rest(10.0, 21.0, half),
            note(10.0, 23.5, Q::int(2), false),
            note(13.0, 22.0, half, true),
            note(16.0, 22.0, half, true),
        ];
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert_eq!(out[1].dur, Q::int(2));
        for i in [0, 2, 3] {
            assert_eq!(out[i].dur, Q::new(1, 3));
        }
    }

    #[test]
    fn a_tuplet_starting_with_a_rest_under_a_whole_note_is_the_rest_and_its_notes() {
        // a bracketed 3 under a quarter rest and two quarters stemmed down to it; struck with the
        // rest, the upper voice's whole note: the rest and the quarters are the tuplet, the whole
        // note is held through it
        let (three, pg) = bracketed_three(28.0, true);
        let down = |x: f64| {
            let mut e = note(x, 23.0, Q::ONE, false);
            e.stem = Some(VLine {
                x,
                y0: 23.0,
                y1: 26.5,
                w: 0.1,
            });
            e
        };
        let mut out = vec![
            whole(9.6, 20.0),
            rest(10.0, 23.0, Q::ONE),
            down(14.0),
            down(18.0),
        ];
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert_eq!(out[0].dur, Q::int(4));
        assert!(out[0].tuplets.is_empty());
        for i in [1, 2, 3] {
            assert_eq!(out[i].dur, Q::new(2, 3));
        }
    }

    #[test]
    fn close_heads_stemmed_down_are_each_on_its_own_stem() {
        // two quarters stemmed down a head's width apart: the first head's right edge meets the
        // second's stem, which runs on far below it, but its own stem is the one at its left
        let glyphs = vec![head(0xE0A4, 5.0, 23.0), head(0xE0A4, 6.4, 22.0)];
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![stem(5.05, 23.2, 27.0), stem(6.4, 22.2, 27.0)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let ev = read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(ev.len(), 2);
        assert!(ev.iter().all(|e| e.up == Some(false) && e.heads.len() == 1));
    }

    #[test]
    fn a_wide_head_stemmed_up_where_its_bracket_starts_is_in_it() {
        // a quarter and an eighth under a bracketed 3, the quarter's stem (at its wide head's
        // right) where the bracket starts
        let (three, pg) = bracketed_three(17.0, false);
        let wide = |x: f64, dur: Q| {
            let mut e = note(x, 22.0, dur, true);
            e.heads[0].x1 = x + 1.6;
            e
        };
        let mut out = vec![wide(7.4, Q::ONE), wide(14.0, Q::new(1, 2))];
        place_tuplets(&pg, &[three], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert_eq!(out[0].dur, Q::new(2, 3));
        assert_eq!(out[1].dur, Q::new(1, 3));
    }

    #[test]
    fn a_lyric_beside_a_bracket_s_number_does_not_make_it_a_word() {
        // the 3 set as text, a small syllable just left of it on about its line
        let (_, mut pg) = bracketed_three(17.0, false);
        pg.glyphs.clear();
        pg.letters = vec![
            Letter {
                ch: 's',
                x0: 12.4,
                x1: 12.7,
                base: 17.6,
                size: 0.3,
                run: 2,
            },
            Letter {
                ch: 'o',
                x0: 12.7,
                x1: 13.0,
                base: 17.6,
                size: 0.3,
                run: 2,
            },
            Letter {
                ch: 'n',
                x0: 13.0,
                x1: 13.3,
                base: 17.6,
                size: 0.3,
                run: 2,
            },
            digit('3', 13.5, 17.35, 1),
        ];
        let half = Q::new(1, 2);
        let mut out = vec![
            note(10.0, 22.0, half, true),
            note(14.0, 21.5, half, true),
            note(18.0, 21.0, half, true),
        ];
        place_tuplets(&pg, &[], &staff_at_20(), 0.0, 30.0, 1.0, &mut out);
        assert!(out.iter().all(|e| e.dur == Q::new(1, 3)));
    }

    /// A half note's head with a stem down, and a stem up from it beamed to a second note;
    /// `dotted` sets a dot by the head.
    fn half_shared_with_an_eighth(dotted: bool) -> Vec<Ev> {
        let mut glyphs = vec![head(0xE0A3, 5.0, 23.0), head(0xE0A4, 8.0, 22.0)];
        if dotted {
            glyphs.push(Glyph {
                code: smufl::DOT,
                x0: 6.6,
                x1: 7.0,
                y: 22.5,
                size: 4.0,
            });
        }
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: glyphs.clone(),
            vlines: vec![
                stem(5.0, 23.0, 26.5),
                stem(6.2, 19.5, 23.0),
                stem(9.2, 19.5, 22.0),
            ],
            polys: vec![rect(6.2, 9.2, 19.5, 20.0)],
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap()
    }

    #[test]
    fn a_half_note_s_head_on_a_second_beamed_stem_is_the_other_voice_s_eighth() {
        let lens = |ev: &[Ev]| -> Vec<(Q, Option<bool>)> {
            let mut l: Vec<(Q, Option<bool>)> = ev.iter().map(|e| (e.dur, e.up)).collect();
            l.sort();
            l
        };
        let eighth = Q::new(1, 2);
        assert_eq!(
            lens(&half_shared_with_an_eighth(false)),
            vec![
                (eighth, Some(true)),
                (eighth, Some(true)),
                (Q::int(2), Some(false))
            ]
        );
        // a dot by the head is the half note's
        assert_eq!(
            lens(&half_shared_with_an_eighth(true)),
            vec![
                (eighth, Some(true)),
                (eighth, Some(true)),
                (Q::int(3), Some(false))
            ]
        );
    }

    #[test]
    fn a_dot_two_voices_share_is_one_voice_s_where_only_that_fills_the_bar() {
        // one head with a stem up and a stem down and a dot, in a bar of two quarters: the
        // upper voice goes on with two eighths, the lower with one
        let shared = |up: bool| {
            let mut e = note(0.0, 22.0, Q::new(3, 2), up);
            e.dots_shared = 1;
            e
        };
        let eighth = Q::new(1, 2);
        let events = vec![
            shared(true),
            shared(false),
            note(4.0, 21.0, eighth, true),
            note(7.0, 21.0, eighth, true),
            note(7.0, 24.0, eighth, false),
        ];
        assert!(voices_of(events.clone(), 1.0, Q::int(2), None, false).is_err());
        let (evs, voices) = dots_of_one_voice(&events, 1.0, Q::int(2), None, false).unwrap();
        assert_eq!((evs[0].dur, evs[1].dur), (Q::ONE, Q::new(3, 2)));
        assert!(voices.iter().all(|v| total(v) == Q::int(2)));
        // with no pair of notes that share a dot there is nothing to try
        assert!(dots_of_one_voice(&events[2..], 1.0, Q::int(2), None, false).is_none());
    }

    #[test]
    fn one_figure_passing_between_two_staves_is_timed_as_one() {
        let sixteenth = Q::new(1, 4);
        let run = |xs: &[f64], y: f64| -> Vec<Ev> {
            xs.iter().map(|&x| note(x, y, sixteenth, true)).collect()
        };
        // the upper staff plays two sixteenths, then the lower two, and again
        let upper = run(&[0.0, 2.0, 8.0, 10.0], 10.0);
        let lower = run(&[4.0, 6.0, 12.0, 14.0], 40.0);
        let [a, b] = passed_between_staves(&upper, &lower, 1.0, Q::int(2)).unwrap();
        let (a, b) = (a[0].clone(), b[0].clone());
        let shape =
            |v: &[Ev]| -> Vec<(Q, bool)> { v.iter().map(|e| (e.dur, e.is_note())).collect() };
        let half = Q::new(1, 2);
        assert_eq!(
            shape(&a),
            vec![
                (sixteenth, true),
                (sixteenth, true),
                (half, false),
                (sixteenth, true),
                (sixteenth, true),
                (half, false)
            ]
        );
        assert_eq!(shape(&b)[0], (half, false));
        assert_eq!(total(&b), Q::int(2));
        // a bar they do not fill between them: notes are missing, or sound together
        assert!(passed_between_staves(&upper, &lower, 1.0, Q::int(3)).is_none());
        // a quarter of the lower staff held from its first sixteenth, on one head with it: a
        // second voice of that staff
        let mut with_held = lower.clone();
        with_held.push(note(4.0, 40.0, Q::ONE, false));
        let [_, b] = passed_between_staves(&upper, &with_held, 1.0, Q::int(2)).unwrap();
        assert_eq!(b.len(), 2);
        assert_eq!(
            shape(&b[1]),
            vec![(half, false), (Q::ONE, true), (half, false)]
        );
        // two notes of one staff at one place, as long as each other: not one figure
        let mut twice = lower.clone();
        twice.push(note(4.0, 42.0, sixteenth, false));
        assert!(passed_between_staves(&upper, &twice, 1.0, Q::int(2)).is_none());
    }

    #[test]
    fn a_voice_s_first_note_clear_of_the_full_voice_s_does_not_start_with_it() {
        // a whole note, and eighths of another voice that enter two spaces right of it
        let whole = vec![note(0.0, 30.0, Q::int(4), false)];
        let late = vec![
            note(2.1, 20.0, Q::new(1, 2), true),
            note(4.1, 20.0, Q::new(1, 2), true),
        ];
        let read = fill_two(late, whole.clone(), 1.0, Q::int(4), Some(24.0), false);
        assert!(read.is_ok_and(|v| v[0][0].rest == Rest::Blank));
        // set right of it for the second between them, it does
        let beside = vec![
            note(2.1, 29.5, Q::new(1, 2), true),
            note(4.1, 29.5, Q::new(1, 2), true),
        ];
        let read = fill_two(beside, whole, 1.0, Q::int(4), Some(24.0), false).unwrap();
        assert!(read[0][0].is_note());
    }

    #[test]
    fn a_note_drawn_on_the_other_staff_is_as_high_as_the_notes_it_is_beamed_with() {
        let mut home = note(0.0, 22.0, Q::new(1, 2), false);
        home.beam_polys.insert(1);
        let mut moved = note(2.0, 60.0, Q::new(1, 2), false);
        moved.beam_polys.insert(1);
        moved.on_staff = Some(2);
        let events = vec![home, moved];
        assert_eq!(height_in_voice(&events[1], &events), 22.0);
        assert_eq!(height_in_voice(&events[0], &events), 22.0);
    }

    #[test]
    fn notes_held_at_a_full_voice_s_places_are_more_voices() {
        // the upper voice has an eighth, an eighth rest, a quarter, a dotted eighth, a sixteenth
        // and a quarter; under its first quarter a half note stemmed down enters, and under
        // its dotted eighth a quarter stemmed down too, while the half still sounds
        let eighth = Q::new(1, 2);
        let events = vec![
            note(1.0, 20.0, eighth, true),
            rest(4.0, 21.0, eighth),
            note(7.0, 20.0, Q::ONE, true),
            note(7.0, 26.0, Q::int(2), false),
            note(11.0, 20.0, Q::new(3, 4), true),
            note(11.0, 23.0, Q::ONE, false),
            note(14.0, 20.0, Q::new(1, 4), true),
            note(17.0, 20.0, Q::ONE, true),
        ];
        assert!(voices_untimed(events.clone(), 1.0, Q::int(4), None, false).is_err());
        let voices = voices_of(events.clone(), 1.0, Q::int(4), None, false).unwrap();
        assert_eq!(voices.len(), 3);
        let shape =
            |v: &[Ev]| -> Vec<(Q, bool)> { v.iter().map(|e| (e.dur, e.is_note())).collect() };
        assert_eq!(
            shape(&voices[1]),
            vec![(Q::int(2), false), (Q::ONE, true), (Q::ONE, false)]
        );
        assert_eq!(
            shape(&voices[2]),
            vec![(Q::ONE, false), (Q::int(2), true), (Q::ONE, false)]
        );
        // a held note that ends between the full voice's places was read too long
        let mut long = events.clone();
        long[5].dur = Q::new(1, 2);
        assert!(voices_by_a_full_one(&long, 1.0, Q::int(4), false).is_none());
        // and one whose dot may be another note's is not sure of its length
        let mut unsure = events;
        unsure[3].dots_partial = true;
        assert!(voices_by_a_full_one(&unsure, 1.0, Q::int(4), false).is_none());
    }

    #[test]
    fn a_chord_with_fewer_dots_than_heads_is_marked() {
        // a second on one stem with one dot: one of its notes is dotted, not both
        let dot = |y: f64| Glyph {
            code: smufl::DOT,
            x0: 7.8,
            x1: 8.2,
            y,
            size: 4.0,
        };
        let read = |dots: &[f64]| -> Vec<Ev> {
            let mut glyphs = vec![head(0xE0A4, 5.0, 22.0), head(0xE0A4, 6.2, 21.5)];
            glyphs.extend(dots.iter().map(|&y| dot(y)));
            let pg = Page {
                width: 600.0,
                size: 4.0,
                glyphs: glyphs.clone(),
                vlines: vec![stem(6.2, 18.5, 22.0)],
                ..Page::default()
            };
            let clefs = [(f64::MIN, "treble")];
            read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap()
        };
        let one = read(&[21.5]);
        assert_eq!((one.len(), one[0].dots_partial), (1, true));
        let both = read(&[21.5, 22.5]);
        assert!(!both[0].dots_partial);
        assert_eq!(both[0].dur, Q::new(3, 2));
        assert!(!read(&[])[0].dots_partial);
    }

    #[test]
    fn whole_notes_of_which_one_is_dotted_are_two_voices() {
        // three whole notes in a column, a dot by the top one alone (a head in a space)
        let glyphs = vec![
            head(0xE0A2, 5.0, 19.5),
            head(0xE0A2, 5.0, 21.0),
            head(0xE0A2, 5.0, 23.0),
        ];
        let right = glyphs[0].x1;
        let dot = |y: f64| Glyph {
            code: smufl::DOT,
            x0: right + 0.5,
            x1: right + 0.9,
            y,
            size: 4.0,
        };
        let read = |dots: &[f64]| -> Vec<Ev> {
            let mut glyphs = glyphs.clone();
            glyphs.extend(dots.iter().map(|&y| dot(y)));
            let pg = Page {
                width: 600.0,
                size: 4.0,
                glyphs: glyphs.clone(),
                ..Page::default()
            };
            let clefs = [(f64::MIN, "treble")];
            read_staff_bar(&pg, &glyphs, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap()
        };
        let mut two = read(&[19.5]);
        two.sort_by_key(|e| e.heads.len());
        assert_eq!(two.len(), 2);
        assert_eq!((two[0].heads.len(), two[0].dur), (1, Q::int(6)));
        assert_eq!((two[1].heads.len(), two[1].dur), (2, Q::int(4)));
        // every head dotted, or none: one chord
        assert_eq!(read(&[19.5, 20.5, 22.5]).len(), 1);
        assert_eq!(read(&[]).len(), 1);
        // a dot between two heads a third apart may be either's: left as it was
        let pg_glyphs = vec![head(0xE0A2, 5.0, 21.0), head(0xE0A2, 5.0, 22.0)];
        let mut with = pg_glyphs.clone();
        with.push(dot(21.5));
        let pg = Page {
            width: 600.0,
            size: 4.0,
            glyphs: with.clone(),
            ..Page::default()
        };
        let clefs = [(f64::MIN, "treble")];
        let one = read_staff_bar(&pg, &with, &staff_at_20(), 0.0, 30.0, 1.0, &clefs).unwrap();
        assert_eq!(one.len(), 1);
    }

    #[test]
    fn the_time_search_gives_each_way_of_parting_a_staff_into_voices() {
        // a whole note over four quarters, all stemmed up and at one height: by stems alone the
        // rules cannot part them, the search can
        let mut evs = vec![note(0.0, 10.0, Q::int(4), true)];
        evs.extend([0.0, 4.0, 8.0, 12.0].map(|x| note(x, 14.0, Q::ONE, false)));
        let ways = ways_by_search(&evs, 1.0, Q::int(4), 4);
        assert!(!ways.is_empty());
        assert!(ways.len() <= 4);
        for vs in &ways {
            for v in vs {
                assert_eq!(v.iter().map(|e| e.takes()).sum::<Q>(), Q::int(4));
            }
        }
        assert!(ways.iter().any(|vs| vs.len() == 2));
    }
}
