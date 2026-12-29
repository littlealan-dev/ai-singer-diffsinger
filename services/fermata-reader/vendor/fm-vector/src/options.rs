//! A diagnostic, off unless `FMV_OPTIONS` is set: for each staff's bar left unread (and each
//! one named in `FMV_FLAGGED`, as a person would flag a bar read wrongly), the readings of it the
//! reader can make that fill the bar's time, for a person to choose from. They are the ways the
//! doubt that left it unread could be settled, found by the reader's own machinery: the reading
//! it had before a doubt or the columns set it aside, the time search's ways of parting the
//! staff into voices, the spacing solver's choices of starts (`spacing::all`), the ways of giving
//! out a dot two notes share (`dotways`), a tuplet's number given its notes, a dot by a note
//! given to it, a tie's accidental carried in. At most [`MOST`], the likeliest first: as read,
//! then what stands by the columns and the bar's spacing, with fewest changes to what was seen,
//! fewest blanks and fewest voices. Nothing here changes a reading.

use std::collections::BTreeMap;

use crate::columns::{self, Mark};
use crate::frac::Q;
use crate::spacing::{self, StaffIn};
use crate::staff::{Ev, Rest};

/// Options for one bar, at most.
pub const MOST: usize = 6;

/// Whether the diagnostic is on, or a review is being read (`review.rs`): what each staff's bar
/// was seen as is then kept.
pub fn on() -> bool {
    crate::review::on() || std::env::var_os("FMV_OPTIONS").is_some()
}

/// The staves' bars a person flagged (`FMV_FLAGGED`: `bar:staff` pairs, `,` between).
pub fn flagged() -> Vec<(i64, String)> {
    let Ok(v) = std::env::var("FMV_FLAGGED") else {
        return Vec::new();
    };
    (v.split(','))
        .filter_map(|p| {
            let (b, s) = p.trim().split_once(':')?;
            Some((b.parse().ok()?, s.to_string()))
        })
        .collect()
}

/// Another staff of the bar: its part, what was seen, and its reading where there is one.
pub type Other = (String, Vec<Ev>, Option<Vec<Vec<Ev>>>);

/// A note's start, length and accidentals (place, alteration) in a reading.
type Timed = (Q, Q, Vec<(i32, i32)>);

/// What the reader saw of a staff's bar and what it made of it, kept for its options.
#[derive(Clone, Debug)]
pub struct Seen {
    pub events: Vec<Ev>,
    /// Its reading before a doubt, a missing key or the columns set it aside.
    pub read: Result<Vec<Vec<Ev>>, String>,
    pub part: String,
    /// The bar's other staves: part, what was seen, and the reading where there is one.
    pub others: Vec<Other>,
    pub sp: f64,
    pub len: Q,
    pub right: f64,
    pub fifths: i32,
    pub beat: Q,
    /// The pitches tied into the bar, by place.
    pub ties_in: BTreeMap<i32, i32>,
    /// The accidentals of the staff's bar before, by place (a tie out of it carries them).
    pub signs_before: BTreeMap<i32, i32>,
}

/// One way of reading the bar.
struct Cand {
    voices: Vec<Vec<Ev>>,
    from: &'static str,
    /// As read (before the doubt).
    read: bool,
    /// Changes to what was seen (a dot given, a length changed).
    changes: u8,
    fit: u8,
    blanks: usize,
}

/// A tuplet group's number for an option's tuplet: apart from the reader's own (`staff::next_group`),
/// which the options leave alone.
fn group() -> usize {
    static NEXT: std::sync::atomic::AtomicUsize =
        std::sync::atomic::AtomicUsize::new(usize::MAX / 2);
    NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
}

/// A note's or rest's place on the page, as a key and a box.
fn key_of(e: &Ev) -> (i64, i64) {
    ((e.x * 10.0).round() as i64, (e.y() * 10.0).round() as i64)
}

fn box_of(e: &Ev, sp: f64) -> (f64, f64, f64, f64) {
    match &e.rest {
        Rest::Printed(g) => (g.x0, g.y - sp, g.x1, g.y + sp),
        _ if !e.heads.is_empty() => {
            let x0 = e.heads.iter().map(|h| h.x0).fold(f64::MAX, f64::min);
            let x1 = e.heads.iter().map(|h| h.x1).fold(f64::MIN, f64::max);
            let y0 = e.heads.iter().map(|h| h.y).fold(f64::MAX, f64::min);
            let y1 = e.heads.iter().map(|h| h.y).fold(f64::MIN, f64::max);
            (x0, y0 - 0.6 * sp, x1 + 0.8 * sp, y1 + 0.6 * sp)
        }
        _ => (e.x, 0.0, e.x, 0.0),
    }
}

/// A note as the measure compares readings: its start, staff place, alteration and length.
type Sound = (Q, i32, i32, Q);

/// A reading's notes as they sound, in order: which voice holds a note and the rests hidden
/// or shown between them are not heard. An accidental holds at its place to the bar's end.
fn sound(vs: &[Vec<Ev>], fifths: i32) -> Vec<Sound> {
    let mut notes: Vec<(Q, &Ev)> = Vec::new();
    for v in vs {
        let mut t = Q::ZERO;
        for e in v {
            if e.rest == Rest::None && e.grace.is_none() {
                notes.push((t, e));
            }
            t += e.takes();
        }
    }
    notes.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.x.total_cmp(&b.1.x)));
    let mut force: BTreeMap<i32, i32> = BTreeMap::new();
    let mut out = Vec::new();
    for (t, e) in notes {
        for (&p, &(a, _)) in &e.accs {
            force.insert(p, a);
        }
        for &p in &e.places {
            let alt = force
                .get(&p)
                .copied()
                .unwrap_or_else(|| crate::write::key_alter(fifths, p));
            out.push((t, p, alt, e.takes()));
        }
    }
    out.sort();
    out
}

/// Each note's and rest's start and length in a reading, and its pitches as altered, by place.
fn timing(vs: &[Vec<Ev>]) -> BTreeMap<(i64, i64), Timed> {
    let mut out = BTreeMap::new();
    for v in vs {
        let mut t = Q::ZERO;
        for e in v {
            if e.rest != Rest::Blank {
                let accs = e.accs.iter().map(|(&p, &(a, _))| (p, a)).collect();
                out.insert(key_of(e), (t, e.takes(), accs));
            }
            t += e.takes();
        }
    }
    out
}

/// The ways what was seen may be taken otherwise, each with how many changes it makes.
fn variants(events: &[Ev], seen: &Seen) -> Vec<(Vec<Ev>, u8, &'static str)> {
    let sp = seen.sp;
    let mut out: Vec<(Vec<Ev>, u8, &'static str)> = vec![(events.to_vec(), 0, "as seen")];
    // a dot two voices' notes share: each way of giving it out
    if let Some(ways) = crate::dotways::ways(events, sp) {
        out.extend(ways.into_iter().map(|w| (w, 0, "dots given out")));
    }
    let timed = |e: &Ev| e.grace.is_none() && e.rest != Rest::Blank;
    for (k, e) in events.iter().enumerate() {
        // a dot by it that nothing took: its own
        if e.doubts.contains(&crate::doubt::DOT_UNCLAIMED) && timed(e) {
            let mut evs = events.to_vec();
            evs[k].dur = e.dur * Q::new(3, 2);
            out.push((evs, 0, "the dot its"));
            // or the note's before it, at its height
            if let Some(j) = (0..k)
                .rev()
                .find(|&j| events[j].is_note() && timed(&events[j]))
            {
                let mut evs = events.to_vec();
                evs[j].dur = events[j].dur * Q::new(3, 2);
                out.push((evs, 1, "the dot the note's before"));
            }
        }
        // an accidental by it that nothing took: a note's beside it (in its column, a step or
        // two from its heads), on that note's place
        if e.doubts.contains(&crate::doubt::SIGN_UNCLAIMED) {
            for (j, f) in events.iter().enumerate() {
                if !f.is_note() || (f.x - e.x).abs() > 2.0 * sp {
                    continue;
                }
                for &p in &f.places {
                    if !e.places.iter().any(|q| (p - q).abs() <= 2) {
                        continue;
                    }
                    for alt in [-1, 0, 1] {
                        let mut evs = events.to_vec();
                        evs[j].accs.insert(p, (alt, false));
                        out.push((evs, 0, "the accidental a note's beside"));
                    }
                }
            }
        }
        // a tie into it from a bar not read: the accidental that bar had on its place
        if e.doubts.contains(&crate::doubt::TIE_ENDS) {
            let mut evs = events.to_vec();
            let mut any = false;
            for p in &e.places {
                if let (false, Some(&a)) = (e.accs.contains_key(p), seen.signs_before.get(p)) {
                    evs[k].accs.insert(*p, (a, false));
                    any = true;
                }
            }
            if any {
                out.push((evs, 0, "the tie's accidental carried"));
            }
        }
        // a tuplet's number no notes were given to: the run of as many like notes under it
    }
    // tuplets' numbers no notes were given to: each the run of notes under it that its number
    // of like units fills, every choice of runs together
    let numbers: Vec<(u32, u32, f64)> = (events.iter())
        .flat_map(|e| e.loose.iter().map(|&(a, n, mid, _)| (a, n, mid)))
        .collect();
    if !numbers.is_empty() && numbers.len() <= 4 {
        let runs: Vec<Vec<Vec<usize>>> = (numbers.iter())
            .map(|&(a, _, mid)| runs_under(events, a as usize, mid, sp))
            .collect();
        let mut ways: Vec<Vec<Option<usize>>> = vec![Vec::new()];
        for r in &runs {
            ways = (ways.into_iter())
                .flat_map(|w| {
                    (0..r.len()).map(Some).chain([None]).map(move |c| {
                        let mut w = w.clone();
                        w.push(c);
                        w
                    })
                })
                .take(64)
                .collect();
        }
        for w in ways.iter().filter(|w| w.iter().any(|c| c.is_some())) {
            let mut evs = events.to_vec();
            let mut taken: Vec<usize> = Vec::new();
            for (k, c) in w.iter().enumerate() {
                let Some(c) = c else { continue };
                let run = &runs[k][*c];
                if run.iter().any(|j| taken.contains(j)) {
                    continue;
                }
                taken.extend(run);
                let (a, n, _) = numbers[k];
                let group = group();
                for &j in run {
                    evs[j].dur = evs[j].dur * Q::new(n as i64, a as i64);
                    evs[j].tuplets.push((a, n, group));
                }
            }
            for e in evs.iter_mut() {
                e.loose.clear();
            }
            out.push((evs, 0, "the tuplet's notes"));
        }
    }
    // a head two notes hold (one head with two stems, or a note set again on another's head):
    // one note's only
    for (i, a) in events.iter().enumerate() {
        for (j, b) in events.iter().enumerate() {
            let shared: Vec<usize> = (a.heads.iter().enumerate())
                .filter(|(_, h)| b.heads.iter().any(|g| g.x0 == h.x0 && g.y == h.y))
                .map(|(k, _)| k)
                .collect();
            if i == j || shared.is_empty() || !a.is_note() || !b.is_note() {
                continue;
            }
            let mut evs = events.to_vec();
            if shared.len() == a.heads.len() {
                evs.remove(i);
            } else {
                let keep: Vec<usize> = (0..a.heads.len()).filter(|k| !shared.contains(k)).collect();
                evs[i].heads = keep.iter().map(|&k| a.heads[k]).collect();
                evs[i].place_of = keep
                    .iter()
                    .filter_map(|&k| a.place_of.get(k).copied())
                    .collect();
                let mut places = evs[i].place_of.clone();
                places.sort();
                places.dedup();
                evs[i].places = places;
            }
            out.push((evs, 1, "a head one note's"));
        }
    }
    // small notes in time
    if events.iter().any(|e| e.grace.is_some()) {
        let mut evs = events.to_vec();
        for e in evs.iter_mut() {
            e.grace = None;
        }
        out.push((evs, 1, "small notes in time"));
    }
    out
}

/// Runs of notes or rests one after another (by place), stemmed one way and in no tuplet, that
/// stand under a tuplet's number at `mid` and fill `a` like units (three eighths: three eighths,
/// a quarter and an eighth, ...).
fn runs_under(events: &[Ev], a: usize, mid: f64, sp: f64) -> Vec<Vec<usize>> {
    let mut out = Vec::new();
    for up in [Some(true), Some(false), None] {
        let mut order: Vec<usize> = (0..events.len())
            .filter(|&k| events[k].grace.is_none() && events[k].rest != Rest::Blank)
            .filter(|&k| events[k].tuplets.is_empty() && events[k].takes() > Q::ZERO)
            .filter(|&k| events[k].up == up || events[k].up.is_none())
            .collect();
        order.sort_by(|&p, &q| events[p].x.total_cmp(&events[q].x));
        order.dedup_by(|p, q| (events[*p].x - events[*q].x).abs() < 0.3 * sp);
        for i in 0..order.len() {
            let mut total = Q::ZERO;
            for j in i..order.len().min(i + a) {
                total += events[order[j]].written();
                let (l, r) = (events[order[i]].x, events[order[j]].x + sp);
                let unit = total / Q::int(a as i64);
                if unit.is_power_of_two() && l - 1.5 * sp <= mid && mid <= r + 1.5 * sp {
                    let run: Vec<usize> = order[i..=j].to_vec();
                    if !out.contains(&run) {
                        out.push(run);
                    }
                }
            }
        }
    }
    out.truncate(8);
    out
}

/// (the earlier rule: runs of `a` like notes)
#[allow(dead_code)]
fn runs_of_like(events: &[Ev], a: usize, mid: f64, sp: f64) -> Vec<Vec<usize>> {
    let mut order: Vec<usize> = (0..events.len())
        .filter(|&k| events[k].grace.is_none() && events[k].rest != Rest::Blank)
        .filter(|&k| events[k].tuplets.is_empty())
        .collect();
    order.sort_by(|&p, &q| events[p].x.total_cmp(&events[q].x));
    let mut out = Vec::new();
    if a < 2 || order.len() < a {
        return out;
    }
    for w in order.windows(a) {
        let d = events[w[0]].dur;
        let (l, r) = (events[w[0]].x, events[w[a - 1]].x + sp);
        let apart = w
            .windows(2)
            .all(|p| events[p[1]].x - events[p[0]].x > 0.3 * sp);
        if w.iter().all(|&k| events[k].dur == d) && apart && l - sp <= mid && mid <= r + sp {
            out.push(w.to_vec());
        }
    }
    out
}

/// More changes, where the bar has too few readings: one note's length a dot longer or shorter,
/// and three like notes beamed together a triplet.
fn lengths(events: &[Ev]) -> Vec<(Vec<Ev>, u8, &'static str)> {
    let mut out = Vec::new();
    for (k, e) in events.iter().enumerate() {
        if e.grace.is_some() || e.rest == Rest::Blank || e.dur.is_zero() {
            continue;
        }
        let w = e.written();
        let mut evs = events.to_vec();
        if w.is_power_of_two() {
            evs[k].dur = e.dur * Q::new(3, 2);
            out.push((evs, 1, "a dot not seen"));
        } else {
            evs[k].dur = e.dur * Q::new(2, 3);
            out.push((evs, 1, "a dot not its"));
        }
    }
    // three notes on one beam, of one length and in no tuplet
    let mut beams: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    for (k, e) in events.iter().enumerate() {
        if e.is_note() && e.tuplets.is_empty() && e.grace.is_none() {
            if let Some(&p) = e.beam_polys.iter().next() {
                beams.entry(p).or_default().push(k);
            }
        }
    }
    // a beam's notes of one length, as many as a tuplet has (3, 5, 6, 7, 9, 12; and in a
    // compound time 2, 4 and 8 in the time of 3, 3 and 6): that tuplet
    let mut tuplets: Vec<(&Vec<usize>, i64, i64)> = Vec::new();
    for ks in beams.values() {
        if !ks.iter().all(|&k| events[k].dur == events[ks[0]].dur) {
            continue;
        }
        let n = ks.len() as i64;
        let normals: &[i64] = match n {
            2 => &[3],
            3 => &[2],
            4 => &[3],
            5..=7 => &[4],
            8 => &[6],
            9 | 12 => &[8],
            _ => &[],
        };
        tuplets.extend(normals.iter().map(|&m| (ks, n, m)));
    }
    let tupleted = |which: &[&(&Vec<usize>, i64, i64)]| {
        let mut evs = events.to_vec();
        for (ks, n, normal) in which {
            let group = group();
            for &k in ks.iter() {
                evs[k].dur = evs[k].dur * Q::new(*normal, *n);
                evs[k].tuplets.push((*n as u32, *normal as u32, group));
            }
        }
        evs
    };
    // (every such beam at once, where a bar has several: a run of triplets, unmarked)
    let like: Vec<&(&Vec<usize>, i64, i64)> = (tuplets.iter())
        .filter(|t| t.1 > t.2 && (t.1, t.2) == (tuplets[0].1, tuplets[0].2))
        .collect();
    if like.len() > 1 {
        out.insert(0, (tupleted(&like), 1, "tuplets not marked"));
    }
    for t in &tuplets {
        out.push((tupleted(&[t]), 1, "a tuplet not marked"));
    }
    // notes in a tuplet inside another: in one of them only
    let nested: Vec<usize> = (0..events.len())
        .filter(|&k| events[k].tuplets.len() > 1)
        .collect();
    if !nested.is_empty() {
        for keep in 0..2 {
            let mut evs = events.to_vec();
            for &k in &nested {
                let ts = evs[k].tuplets.clone();
                let mut d = evs[k].written();
                let t = ts[if keep == 0 { 0 } else { ts.len() - 1 }];
                d = d * Q::new(t.1 as i64, t.0 as i64);
                evs[k].dur = d;
                evs[k].tuplets = vec![t];
            }
            out.push((evs, 1, "one tuplet, not two"));
        }
    }
    // a note's length misread by a flag or a beam: half or twice it (after the rest: the
    // likeliest come first)
    for (k, e) in events.iter().enumerate() {
        if !e.is_note() || e.grace.is_some() || e.dur.is_zero() {
            continue;
        }
        for by in [Q::new(1, 2), Q::int(2)] {
            let mut evs = events.to_vec();
            evs[k].dur = e.dur * by;
            out.push((evs, 1, "a length misread"));
        }
    }
    out
}

/// A reading's lines as the format writes them, its marks and lines across bars left off (the
/// notes alone are asked about), or None where it cannot be written or does not fill the bar.
fn lines(
    vs: &[Vec<Ev>],
    name: &str,
    seen: &Seen,
    check_len: bool,
    slurs: bool,
) -> Option<Vec<String>> {
    let plain: Vec<Vec<Ev>> = (vs.iter())
        .map(|v| {
            (v.iter())
                .map(|e| {
                    let mut e = e.clone();
                    e.before.clear();
                    e.after.clear();
                    e.dynamic = None;
                    if !slurs {
                        e.slur_open = 0;
                        e.slur_close = 0;
                    }
                    e.tied.clear();
                    e.held.clear();
                    e.tie_close.clear();
                    e.gliss = false;
                    e.marks.clear();
                    e.fingers.clear();
                    e
                })
                .collect()
        })
        .collect();
    if check_len
        && plain
            .iter()
            .any(|v| v.iter().map(|e| e.takes()).sum::<Q>() != seen.len)
    {
        return None;
    }
    let mut printed: Vec<(Q, i32, i32)> = Vec::new();
    for v in &plain {
        let mut t = Q::ZERO;
        for e in v {
            printed.extend(e.accs.iter().map(|(&p, &(a, _))| (t, p, a)));
            t += e.takes();
        }
    }
    printed.sort_by_key(|a| a.0);
    let mut out = Vec::new();
    for (vi, v) in plain.iter().enumerate() {
        let (line, _) = crate::write::write_voice_across(
            v,
            seen.fifths,
            &printed,
            &BTreeMap::new(),
            &seen.ties_in,
            seen.beat,
            None,
        )
        .ok()?;
        out.push(match vi {
            0 => format!("{name}: {line}"),
            _ => format!("{name}/{}: {line}", vi + 1),
        });
    }
    Some(out)
}

/// A reading's lines as [`of`] writes its options.
pub fn lines_of(vs: &[Vec<Ev>], name: &str, seen: &Seen) -> Option<Vec<String>> {
    lines(vs, name, seen, false, false)
}

/// [`lines_of`] with the reading's slurs kept: a read bar's slurs run on into the bars beside it,
/// and a rewrite of it without them would leave theirs open (`review.rs`).
pub fn lines_slurred(vs: &[Vec<Ev>], name: &str, seen: &Seen) -> Option<Vec<String>> {
    lines(vs, name, seen, false, true)
}

/// A bar's options: each reading's lines and where it came from, and the box (page points)
/// round what they disagree on.
pub struct Options {
    pub choices: Vec<(Vec<String>, &'static str)>,
    pub spot: Option<(f64, f64, f64, f64)>,
    /// Each choice's reading.
    pub readings: Vec<Vec<Vec<Ev>>>,
}

struct Ctx<'a> {
    others: &'a [Mark],
    sp: f64,
    len: Q,
    right: f64,
}

impl Ctx<'_> {
    fn add(
        &self,
        cands: &mut Vec<Cand>,
        voices: Vec<Vec<Ev>>,
        from: &'static str,
        read: bool,
        changes: u8,
    ) {
        let fit = spacing::fit(&voices, self.others, self.sp, self.len, self.right);
        let blanks = voices
            .iter()
            .flatten()
            .filter(|e| e.rest == Rest::Blank)
            .count();
        cands.push(Cand {
            voices,
            from,
            read,
            changes,
            fit,
            blanks,
        });
    }
}

/// The readings the reader's machinery makes of one way of taking what was seen.
fn solve(ctx: &Ctx, seen: &Seen, evs: &[Ev], changes: u8, cands: &mut Vec<Cand>) {
    let (sp, len, right) = (ctx.sp, ctx.len, ctx.right);
    if let Ok(vs) = crate::staff::voices_of(evs.to_vec(), sp, len, Some(right), false) {
        ctx.add(cands, vs, "the rules", false, changes);
    }
    let mut staves: Vec<StaffIn> = vec![StaffIn {
        part: &seen.part,
        events: evs,
        read: None,
    }];
    staves.extend(seen.others.iter().map(|o| StaffIn {
        part: &o.0,
        events: &o.1,
        read: o.2.as_deref(),
    }));
    for (vs, _) in spacing::all(&staves, &[0], sp, len, right, 8) {
        ctx.add(cands, vs, "the spacing solver", false, changes);
    }
    // (with the part's other staves not read: a line may pass between them)
    let mates: Vec<usize> = (1..staves.len())
        .filter(|&j| staves[j].read.is_none() && staves[j].part == seen.part)
        .collect();
    if !mates.is_empty() {
        let unread: Vec<usize> = [0].into_iter().chain(mates).collect();
        for (vs, _) in spacing::all(&staves, &unread, sp, len, right, 8) {
            ctx.add(cands, vs, "the spacing solver, both staves", false, changes);
        }
    }
    for vs in crate::staff::ways_by_search(evs, sp, len, 8) {
        ctx.add(cands, vs, "the time search", false, changes);
    }
}

/// The options for staff `name`'s bar, as `seen`; a reading given as `not` (one a person said
/// is wrong) is left out.
pub fn of(seen: &Seen, name: &str, not: Option<&[String]>) -> Options {
    let (sp, len, right) = (seen.sp, seen.len, seen.right);
    let others: Vec<Mark> = (seen.others.iter())
        .filter_map(|o| o.2.as_ref())
        .flat_map(|vs| columns::columns(&columns::marks(vs)))
        .collect();
    let ctx = Ctx {
        others: &others,
        sp,
        len,
        right,
    };
    let mut cands: Vec<Cand> = Vec::new();
    if let Ok(vs) = &seen.read {
        ctx.add(&mut cands, vs.clone(), "as read", true, 0);
    }
    let vars = variants(&seen.events, seen);
    for (evs, changes, _) in vars.iter().take(24) {
        solve(&ctx, seen, evs, *changes, &mut cands);
    }
    // (too few: lengths as seen changed)
    if cands.len() < 3 {
        for (evs, changes, _) in lengths(&seen.events).iter().take(32) {
            solve(&ctx, seen, evs, *changes, &mut cands);
        }
    }
    // (none still: a length changed besides the doubt settled)
    if cands.is_empty() {
        for (base, changes, _) in vars.iter().filter(|v| v.1 == 0).skip(1).take(6) {
            for (evs, more, _) in lengths(base).iter().take(32) {
                solve(&ctx, seen, evs, changes + more, &mut cands);
            }
        }
    }
    // the likeliest first: as read where its columns allow, then by fit, changes, blanks, voices
    cands.sort_by_key(|c| {
        (
            !(c.read && c.fit < 2),
            c.fit == 2,
            c.changes,
            c.fit,
            c.blanks,
            c.voices.len(),
        )
    });
    let mut choices: Vec<(Vec<String>, &'static str)> = Vec::new();
    let mut kept: Vec<&Cand> = Vec::new();
    // (readings that sound alike engrave alike: one is kept, and none like the reading a
    // person said is wrong)
    let mut sounds: Vec<Vec<Sound>> = Vec::new();
    let fills =
        |vs: &Vec<Vec<Ev>>| (vs.iter()).all(|v| v.iter().map(|e| e.takes()).sum::<Q>() == seen.len);
    if let (Some(_), Ok(vs)) = (not, &seen.read) {
        sounds.push(sound(vs, seen.fifths));
    }
    for c in &cands {
        let Some(ls) = lines(&c.voices, name, seen, !c.read, false) else {
            continue;
        };
        if choices.iter().any(|(o, _)| *o == ls) || not.is_some_and(|n| n == ls) {
            continue;
        }
        let heard = sound(&c.voices, seen.fifths);
        if sounds.contains(&heard) {
            continue;
        }
        // (a reading as read that does not fill the bar stands for no other)
        if fills(&c.voices) {
            sounds.push(heard);
        }
        choices.push((ls, c.from));
        kept.push(c);
        if choices.len() == MOST {
            break;
        }
    }
    // the spot: what the options time or alter otherwise
    let timings: Vec<_> = kept.iter().map(|c| timing(&c.voices)).collect();
    let mut spot: Option<(f64, f64, f64, f64)> = None;
    for e in seen.events.iter().filter(|e| e.rest != Rest::Blank) {
        let k = key_of(e);
        let first = timings.first().and_then(|t| t.get(&k));
        if timings.len() > 1 && timings.iter().any(|t| t.get(&k) != first) {
            let b = box_of(e, sp);
            spot = Some(match spot {
                None => b,
                Some(s) => (s.0.min(b.0), s.1.min(b.1), s.2.max(b.2), s.3.max(b.3)),
            });
        }
    }
    let readings = kept.iter().map(|c| c.voices.clone()).collect();
    Options {
        choices,
        spot,
        readings,
    }
}

impl Options {
    /// The choices but those from `from` (a flagged bar's reading as given).
    pub fn without(&mut self, from: &str) {
        let keep: Vec<bool> = self.choices.iter().map(|c| c.1 != from).collect();
        let mut k = keep.iter();
        self.choices.retain(|_| *k.next().unwrap_or(&true));
        let mut k = keep.iter();
        self.readings.retain(|_| *k.next().unwrap_or(&true));
    }
}

/// A length in plain words: "quarter", "dotted half", "eighth (in a tuplet)".
pub fn length_words(d: Q) -> String {
    let plain = [
        (Q::int(8), "double whole"),
        (Q::int(4), "whole"),
        (Q::int(2), "half"),
        (Q::ONE, "quarter"),
        (Q::new(1, 2), "eighth"),
        (Q::new(1, 4), "16th"),
        (Q::new(1, 8), "32nd"),
        (Q::new(1, 16), "64th"),
    ];
    for (q, w) in plain {
        if d == q {
            return w.into();
        }
        if d == q * Q::new(3, 2) {
            return format!("dotted {w}");
        }
        if d == q * Q::new(7, 4) {
            return format!("double-dotted {w}");
        }
    }
    // (a tuplet's note: the plain length it is written as)
    for (q, w) in plain {
        if d < q && d * Q::int(2) > q {
            return format!("{w} (in a tuplet)");
        }
    }
    format!("{} quarters", d.to_f64())
}

/// A pitch in plain letters: `C5`, `F#4`, `Bb3`.
pub fn pitch_words(place: i32, alt: i32) -> String {
    let name = crate::write::pitch_name(place, 0);
    let (letter, octave) = name.split_at(1);
    let acc = match alt {
        -2 => "bb",
        -1 => "b",
        1 => "#",
        2 => "x",
        _ => "",
    };
    format!("{}{acc}{octave}", letter.to_uppercase())
}

/// A start in a bar as its beat: "beat 2", "beat 2.5".
fn beat_words(t: Q, beat: Q) -> String {
    let b = t.to_f64() / beat.to_f64() + 1.0;
    match (b - b.round()).abs() < 1e-6 {
        true => format!("beat {}", b.round()),
        false => format!("beat {}", (b * 100.0).round() / 100.0),
    }
}

/// Each choice of `opts` in short plain words: what it does with the notes the choices time
/// otherwise ("A4 a half on beat 3; C5 a quarter on beat 1"), the first few of them.
pub fn labels(seen: &Seen, opts: &Options) -> Vec<String> {
    let timings: Vec<_> = opts.readings.iter().map(|vs| timing(vs)).collect();
    let mut differ: Vec<&Ev> = (seen.events.iter())
        .filter(|e| e.rest != Rest::Blank)
        .filter(|e| {
            let k = key_of(e);
            let first = timings.first().and_then(|t| t.get(&k));
            timings.iter().any(|t| t.get(&k) != first)
        })
        .collect();
    differ.sort_by(|a, b| a.x.total_cmp(&b.x));
    (opts.choices.iter().zip(&timings).zip(&opts.readings))
        .map(|((c, t), vs)| {
            let mut said: Vec<String> = Vec::new();
            for e in differ.iter().take(3) {
                let what = match (e.rest != Rest::None, e.places.first()) {
                    (false, Some(&p)) => {
                        let alt = (e.accs.get(&p).map(|a| a.0))
                            .unwrap_or_else(|| crate::write::key_alter(seen.fifths, p));
                        let top = pitch_words(p, alt);
                        match e.places.len() {
                            1 => top,
                            n => format!("the {n}-note chord on {top}"),
                        }
                    }
                    _ => "the rest".into(),
                };
                said.push(match t.get(&key_of(e)) {
                    Some((start, dur, _)) => {
                        let len = length_words(*dur);
                        let a = if len.starts_with('e') { "an" } else { "a" };
                        format!("{what} {a} {len} on {}", beat_words(*start, seen.beat))
                    }
                    None => format!("{what} left out"),
                });
            }
            if differ.len() > 3 {
                said.push("...".into());
            }
            let voices = match vs.len() {
                0 | 1 => String::new(),
                n => format!("{n} voices: "),
            };
            match (said.is_empty(), c.1) {
                (true, "as read") => "As read".into(),
                (true, _) => format!("{}{}", voices, "as the bar's spacing says"),
                (false, _) => format!("{voices}{}", said.join("; ")),
            }
        })
        .collect()
}

/// JSON's string escapes.
fn json_str(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// One bar's options as a line of JSON: the bar, staff and why, the bar's place (page, x0, x1, y0,
/// y1, in points), the spot, and each option's lines and source.
pub fn json(
    bar: i64,
    staff: &str,
    why: &str,
    place: Option<&crate::read::Place>,
    seen: Option<&Seen>,
    opts: &Options,
) -> String {
    let place = place.map_or("null".to_string(), |p| {
        format!(
            "[{},{:.1},{:.1},{:.1},{:.1}]",
            p.page, p.x0, p.x1, p.y0, p.y1
        )
    });
    let spot = opts.spot.map_or("null".to_string(), |s| {
        format!("[{:.1},{:.1},{:.1},{:.1}]", s.0, s.1, s.2, s.3)
    });
    let choices: Vec<String> = (opts.choices.iter())
        .map(|(ls, from)| {
            let ls: Vec<String> = ls.iter().map(|l| json_str(l)).collect();
            format!(
                "{{\"lines\":[{}],\"from\":{}}}",
                ls.join(","),
                json_str(from)
            )
        })
        .collect();
    format!(
        "{{\"bar\":{bar},\"staff\":{},\"why\":{},\"place\":{place},\"spot\":{spot},\"seen\":{},\"sp\":{:.2},\"options\":[{}]}}",
        json_str(staff),
        json_str(why),
        seen.is_some(),
        seen.map_or(0.0, |s| s.sp),
        choices.join(",")
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::page::Glyph;

    fn note(x: f64, dur: Q) -> Ev {
        let g = Glyph {
            code: 0xE0A4,
            x0: x,
            x1: x + 1.2,
            y: 10.0,
            size: 4.0,
        };
        let mut e = Ev::new(vec![g], None, Some(true));
        e.dur = dur;
        e
    }

    fn seen(events: Vec<Ev>, read: Result<Vec<Vec<Ev>>, String>) -> Seen {
        Seen {
            events,
            read,
            part: "P1".into(),
            others: Vec::new(),
            sp: 1.0,
            len: Q::int(4),
            right: 16.0,
            fifths: 0,
            beat: Q::ONE,
            ties_in: BTreeMap::new(),
            signs_before: BTreeMap::new(),
        }
    }

    #[test]
    fn the_reading_as_read_comes_first_and_a_flagged_one_is_left_out() {
        let evs: Vec<Ev> = [0.0, 4.0, 8.0, 12.0].map(|x| note(x, Q::ONE)).to_vec();
        let s = seen(evs.clone(), Ok(vec![evs]));
        let got = of(&s, "P1", None);
        assert!(!got.choices.is_empty() && got.choices.len() <= MOST);
        assert_eq!(got.choices[0].1, "as read");
        let first = got.choices[0].0.clone();
        let flagged = of(&s, "P1", Some(&first));
        assert!(flagged.choices.iter().all(|(ls, _)| *ls != first));
    }

    #[test]
    fn a_bar_three_quarters_short_of_its_time_gets_options_that_fill_it() {
        // a dotted half's dot lost: a half and a quarter in a bar of four, unread
        let evs = vec![note(0.0, Q::int(2)), note(10.0, Q::ONE)];
        let s = seen(evs, Err("the notes do not add up to the time".into()));
        let got = of(&s, "P1", None);
        assert!(!got.choices.is_empty());
        assert!(got.choices.len() <= MOST);
        // (each fills the bar: a lengthened note or a rest the solver puts in)
        assert!(got.choices.iter().all(|(_, from)| *from != "as read"));
    }
    #[test]
    fn readings_that_differ_in_voices_and_hidden_rests_alone_sound_alike() {
        let blank = |x: f64| {
            let mut e = note(x, Q::int(2));
            e.rest = Rest::Blank;
            e.heads.clear();
            e.places.clear();
            e
        };
        let mut a = note(0.0, Q::int(2));
        a.places = vec![30];
        let mut b = note(8.0, Q::int(2));
        b.places = vec![32];
        let one = vec![vec![a.clone(), b.clone()]];
        let two = vec![vec![a.clone(), blank(8.0)], vec![blank(0.0), b.clone()]];
        assert_eq!(sound(&one, 0), sound(&two, 0));
        // a sharp holds to the bar's end
        a.accs.insert(30, (1, false));
        let mut c = b.clone();
        c.places = vec![30];
        assert_eq!(sound(&[vec![a, c]], 0)[1].2, 1);
        // the same notes later are not alike
        let late = vec![vec![blank(0.0), b]];
        assert_ne!(sound(&one, 0), sound(&late, 0));
    }
    #[test]
    fn unmarked_triplets_on_two_beams_are_tried_together_and_a_length_halved() {
        let mut evs = Vec::new();
        for (beam, x0) in [(1, 0.0), (2, 8.0)] {
            for k in 0..3 {
                let mut e = note(x0 + 2.0 * k as f64, Q::new(1, 2));
                e.beam_polys.insert(beam);
                evs.push(e);
            }
        }
        let ways = lengths(&evs);
        let both = (ways.iter())
            .find(|w| w.2 == "tuplets not marked")
            .expect("both beams at once");
        assert!(both
            .0
            .iter()
            .all(|e| e.dur == Q::new(1, 3) && e.tuplets.len() == 1));
        assert_eq!(
            ways.iter().filter(|w| w.2 == "a tuplet not marked").count(),
            2
        );
        let halved = ways.iter().filter(|w| w.2 == "a length misread").count();
        assert_eq!(halved, 12);
    }
}
