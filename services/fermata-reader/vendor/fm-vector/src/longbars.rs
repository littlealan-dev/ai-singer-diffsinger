//! A bar that runs on over a system's end.
//!
//! A bar too long for its line (a cadenza, a bar of 12/4, a bar the engraver chose to break) is
//! printed in pieces: the system ends with no barline, inside the bar, and the next system goes
//! on with it (a system in the middle of such a bar has no barline at all). Each system is read
//! by itself, so each piece comes out as a bar of its own, short of its time. Here the pieces
//! are put together again: the text's bars of two pieces become one bar, staff by staff and
//! voice by voice, a tie over the break landing on the voice's next note as it does inside any
//! bar, and the bars after it are numbered on from it. The bar holds what its pieces hold: its
//! time's bar (a plain bar), less (`short`), or more (`free`).
//!
//! Two things are left as they were read (a bar to each system) rather than guessed at: a piece
//! that opens with a key, a time, a tempo or a repeat of its own, and a bar that does not compile
//! once joined. One thing is left unread: a note after the break, with no accidental of its own,
//! on a place the bar altered before the break. The programs that break a bar by splitting it in
//! two (MuseScore, Finale, Sibelius) mean the key's note there; a program that knows the bar as
//! one (Dorico) means the altered one; nothing on the page says which.

use std::collections::{BTreeMap, BTreeSet};

use crate::frac::Q;
use crate::read::{Place, Unread};
use crate::smufl;
use crate::staff::{voices_of, Ev, Rest};
use crate::write::{dur_token, key_alter, plain_lengths};

/// What the reader keeps of the bars that run on, from system to system.
#[derive(Default)]
pub struct RunsOn {
    /// The system before ended inside a bar.
    pub open: bool,
    /// The bars, as numbered when read, that go on with the bar before them.
    pub joins: Vec<i64>,
    /// Each bar as numbered when read: what it holds and what its time's bar holds, in quarters.
    pub lens: BTreeMap<i64, (Q, Q)>,
    /// How many systems had a barline through them, and how many none.
    pub barred: usize,
    pub barless: usize,
    /// The page of the system read last.
    pub page: Option<usize>,
}

/// Why a score with no barline in any system is refused.
pub const NO_BARLINES: &str = "no barlines found through its top staff";

/// Whether a system with no barline through it is one piece of a bar that runs on (its start,
/// with the next system going on, or its middle): it has notes or rests, and it is the score's
/// first system or stands on the page of the system before it or the next page (`page`: its
/// page's index). A bar runs on from a system to the next one on the page or to the next page's
/// first, so a barless system pages away from the system before (a book of prose with music
/// examples) has nothing to say it is a bar's piece: the score is refused there, as it was
/// before bars that run on were read, rather than read on through pages that are not a score.
/// Counted either way: a score with no barline in any of its systems is one whose barlines were
/// not found.
pub fn all_one_piece(
    runs: &mut RunsOn,
    barlines: usize,
    page: usize,
    staff_glyphs: &[Vec<crate::page::Glyph>],
) -> bool {
    match barlines {
        0 => runs.barless += 1,
        _ => runs.barred += 1,
    }
    let near = runs.page.is_none_or(|before| page <= before + 1);
    runs.page = Some(page);
    near && staff_glyphs
        .iter()
        .flatten()
        .any(|g| smufl::head(g.code).is_some() || smufl::rest(g.code).is_some())
}

/// The bars of a system that are pieces of a bar that runs on over a system's end: its first
/// where the system before ended inside a bar, its last where this one does.
pub fn pieces(continues: bool, ends_open: bool, bars: usize) -> BTreeSet<usize> {
    let first = continues.then_some(0);
    let last = ends_open.then(|| bars.saturating_sub(1));
    first
        .into_iter()
        .chain(last)
        .filter(|b| *b < bars)
        .collect()
}

/// What each voice of a staff holds, as a share of the staff's time's bar: the voices with
/// something in them (not a bar's rest alone, not blank time alone).
fn shares(voices: &[Vec<Ev>], len: Q) -> Vec<Q> {
    voices
        .iter()
        .filter(|v| {
            v.iter()
                .any(|e| e.rest != Rest::Bar && e.rest != Rest::Blank)
        })
        .map(|v| v.iter().map(|e| e.takes()).sum::<Q>() / len)
        .collect()
}

/// Why a piece's staves are not read where they do not agree.
pub const DISAGREE: &str = "a piece of a bar that runs on over a system's end: its staves do not agree how long the piece is";

/// A piece of a bar that runs on over a system's end, read by what its staves hold. A piece is
/// as long as the engraver made it, shorter than its time's bar or longer (a cadenza over three
/// systems), so its time does not say whether a staff was read rightly: the other staves do.
/// `voices`: each staff as read against its time's bar (`lens`). Where every staff was read and
/// all their voices hold the same, they stand. Else each staff is read again with no length to
/// fill (`evs`: its notes and rests), and that reading is taken where every voice of every staff
/// holds the same, one staff at least has notes, each staff's voices start together, and, with
/// only one staff to say how long the piece is, none of its time was filled in. Failing that,
/// the staves read as a whole bar of their time stand (the time vouches for them) and every
/// other staff is left unread.
pub fn as_its_staves_agree(
    voices: &mut [Result<Vec<Vec<Ev>>, String>],
    evs: &[Vec<Ev>],
    sp: f64,
    lens: &[Q],
    right: f64,
) {
    let read: Vec<Vec<Q>> = (voices.iter().zip(lens))
        .map(|(v, &len)| v.as_ref().map_or(Vec::new(), |vs| shares(vs, len)))
        .collect();
    let all: Vec<Q> = read.iter().flatten().copied().collect();
    if voices.iter().all(|v| v.is_ok()) && all.iter().all(|s| *s == all[0]) {
        return;
    }
    if let Some(again) = with_no_length_to_fill(evs, sp, lens, right) {
        for (v, new) in voices.iter_mut().zip(again) {
            *v = Ok(new);
        }
        return;
    }
    for (v, shares) in voices.iter_mut().zip(read) {
        if v.is_ok() && shares.iter().any(|s| *s != Q::ONE) {
            *v = Err(DISAGREE.to_string());
        }
    }
}

/// A whole bar that holds more or less than its time with nothing printed to say so: an edition
/// of old music barred by its phrases, not its time, or a last note written as long as it is
/// held. Its time then vouches for no staff, and the staves vouch for each other as a piece's
/// do: where no staff with notes was read as its time's bar, the staves are read with no length
/// to fill, and that reading is taken where every voice of every staff holds the same, three
/// staves or more say so (two may be one part's two hands misread alike) and the bar is short of
/// twice its time. Whether it was.
pub fn free_as_its_staves_agree(
    voices: &mut [Result<Vec<Vec<Ev>>, String>],
    evs: &[Vec<Ev>],
    sp: f64,
    lens: &[Q],
    right: f64,
) -> bool {
    let noted = |v: &Result<Vec<Vec<Ev>>, String>| {
        v.as_ref()
            .is_ok_and(|vs| vs.iter().flatten().any(|e| e.is_note()))
    };
    if voices.iter().any(noted) || voices.iter().filter(|v| v.is_err()).count() < 3 {
        return false;
    }
    let Some(again) = with_no_length_to_fill(evs, sp, lens, right) else {
        return false;
    };
    let saying = again
        .iter()
        .filter(|vs| vs.iter().flatten().any(|e| e.is_note()))
        .count();
    if saying < 3 {
        return false;
    }
    // a bar of twice its time or more is as likely two bars whose barline was not seen, which
    // hold the same on every staff too: taken only where each voice is one note or rest (a last
    // note written as the long it is held)
    let share = (again.iter().zip(lens))
        .flat_map(|(vs, &len)| shares(vs, len))
        .max()
        .unwrap_or(Q::ONE);
    let one_each = again
        .iter()
        .flatten()
        .all(|v| v.iter().filter(|e| e.rest != Rest::Blank).count() <= 1);
    if share >= Q::int(2) && !one_each {
        return false;
    }
    for (v, new) in voices.iter_mut().zip(again) {
        *v = Ok(new);
    }
    true
}

fn with_no_length_to_fill(
    evs: &[Vec<Ev>],
    sp: f64,
    lens: &[Q],
    right: f64,
) -> Option<Vec<Vec<Vec<Ev>>>> {
    // (a length no piece reaches: the voices are then only asked to agree)
    let room = Q::int(64);
    let mut read = Vec::new();
    let mut held: Option<Q> = None;
    let mut saying = 0;
    for (staff, &len) in evs.iter().zip(lens) {
        let voices = voices_of(staff.clone(), sp, len * room, Some(right), true).ok()?;
        let timed: Vec<&Vec<Ev>> = voices
            .iter()
            .filter(|v| v.iter().any(|e| e.rest != Rest::Bar))
            .collect();
        for v in &timed {
            let share = v.iter().map(|e| e.takes()).sum::<Q>() / len;
            if share.is_zero() || share >= room / Q::int(2) || held.is_some_and(|h| h != share) {
                return None;
            }
            held = Some(share);
        }
        saying += usize::from(!timed.is_empty());
        let starts: Vec<f64> = timed
            .iter()
            .filter_map(|v| v.first().map(|e| e.x))
            .collect();
        let lo = starts.iter().copied().fold(f64::MAX, f64::min);
        if starts.iter().any(|&x| x - lo >= 2.0 * sp) {
            return None;
        }
        read.push(voices);
    }
    let noted = read.iter().flatten().flatten().any(|e| e.is_note());
    let filled = read
        .iter()
        .flatten()
        .flatten()
        .any(|e| e.rest == Rest::Blank);
    (noted && held.is_some() && (saying >= 2 || !filled)).then_some(read)
}

/// Why a staff's piece is not read.
pub const CARRIED: &str = "a bar that runs on from the system before: a note with no accidental of its own on a place the bar altered before the break (the altered note, or the key's: the page does not say)";

/// A staff's piece that goes on with the bar before the break, as read, or left unread where a
/// note of it could be read two ways: it stands on a place whose alteration in force at the
/// break (`altered`: place -> alteration) is not the key's, with no accidental printed on that
/// place since the break and no tie into it (`tied`: the places tied over the break).
pub fn sure(
    evs: &[Ev],
    altered: Option<&BTreeMap<i32, i32>>,
    tied: &BTreeSet<i32>,
    fifths: i32,
    voices: Result<Vec<Vec<Ev>>, String>,
) -> Result<Vec<Vec<Ev>>, String> {
    let (Ok(_), Some(altered)) = (&voices, altered) else {
        return voices;
    };
    let mut open: BTreeSet<i32> = altered
        .iter()
        .filter(|(p, a)| key_alter(fifths, **p) != **a)
        .map(|(p, _)| *p)
        .collect();
    let mut tied = tied.clone();
    let mut evs: Vec<&Ev> = evs.iter().filter(|e| e.is_note()).collect();
    evs.sort_by(|a, b| a.x.total_cmp(&b.x));
    for e in evs {
        for p in &e.places {
            if e.accs.contains_key(p) {
                open.remove(p);
            } else if open.contains(p) && !tied.remove(p) {
                return Err(CARRIED.to_string());
            }
        }
    }
    voices
}

/// The words that start the lines saying something of the bar, not a voice's notes or words.
const SAYS: [&str; 9] = [
    "key", "time", "tempo", "barline", "jump", "ending", "clef", "drum", "staff",
];

/// A bar's block of the text, taken apart.
#[derive(Debug, Default, PartialEq)]
struct Block {
    number: i64,
    /// After `bar N`: `pickup`, `short`, `free`, `system`.
    flags: Vec<String>,
    /// The lines that say something of the bar (`key 1 major`, `barline final`).
    says: Vec<String>,
    /// Its voices' lines in order: (staff, voice, tokens).
    voices: Vec<(String, usize, String)>,
    /// Their words: (whose: `V` or `V/2`, the label: `lyrics`, `lyrics2 lang=en`, tokens).
    words: Vec<(String, String, String)>,
}

fn parse_block(lines: &[&str]) -> Option<Block> {
    let mut head = lines.first()?.split_whitespace();
    if head.next() != Some("bar") {
        return None;
    }
    let mut block = Block {
        number: head.next()?.parse().ok()?,
        flags: head.map(str::to_string).collect(),
        ..Block::default()
    };
    for l in &lines[1..] {
        let first = l.split_whitespace().next().unwrap_or("");
        if SAYS.contains(&first) {
            block.says.push(l.to_string());
            continue;
        }
        let (who, toks) = match l.split_once(": ") {
            Some(x) => x,
            None => (l.strip_suffix(':')?, ""),
        };
        if let Some((whose, label)) = who.split_once(" lyrics") {
            let label = format!("lyrics{label}");
            block
                .words
                .push((whose.to_string(), label, toks.to_string()));
        } else if who.contains(' ') {
            return None;
        } else {
            let (staff, voice) = match who.split_once('/') {
                Some((s, v)) => (s, v.parse().ok()?),
                None => (who, 1),
            };
            block
                .voices
                .push((staff.to_string(), voice, toks.to_string()));
        }
    }
    Some(block)
}

/// A line's tokens, split at the spaces outside its quoted words (`^"con moto"`) and not taken
/// by a backslash (`to\ the`).
fn tokens(line: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let (mut start, mut quoted, mut escaped) = (None, false, false);
    for (k, c) in line.char_indices() {
        if c.is_whitespace() && !quoted && !escaped {
            if let Some(s) = start.take() {
                out.push(&line[s..k]);
            }
        } else if start.is_none() {
            start = Some(k);
        }
        quoted ^= c == '"' && !escaped;
        escaped = c == '\\' && !escaped;
    }
    if let Some(s) = start {
        out.push(&line[s..]);
    }
    out
}

/// How many of a voice's notes are sung: its notes and chords, but for grace notes and a note a
/// tie lands on.
fn sung_notes(line: &str, tied_in: bool) -> usize {
    let (mut n, mut tied, mut chord) = (0, tied_in, false);
    for t in tokens(line) {
        let is_note = {
            let mut cs = t.chars();
            matches!(cs.next(), Some('a'..='g'))
                && cs
                    .find(|c| !matches!(c, 's' | 'f' | 'n'))
                    .is_some_and(|c| c.is_ascii_digit())
        };
        if chord || t.starts_with('<') {
            chord = !t.contains('>');
        } else if !is_note {
            continue;
        }
        if chord {
            continue;
        }
        if !tied {
            n += 1;
        }
        tied = ties_on(t);
    }
    n
}

/// Whether a note's token ends with a tie to the voice's next note (`c5/4~`, not `c5/4~~`).
fn ties_on(token: &str) -> bool {
    let after = token.rsplit('/').next().unwrap_or("");
    after.contains('~') && !after.contains("~~")
}

/// A voice's line with no tie out of its last note or chord: the bar after it rests.
fn untied(line: &str) -> String {
    let Some((who, toks)) = line.split_once(": ") else {
        return line.to_string();
    };
    let mut last = None;
    let mut chord = false;
    for t in tokens(toks) {
        let at = t.as_ptr() as usize - toks.as_ptr() as usize;
        let note = {
            let mut cs = t.chars();
            matches!(cs.next(), Some('a'..='g'))
                && cs
                    .find(|c| !matches!(c, 's' | 'f' | 'n'))
                    .is_some_and(|c| c.is_ascii_digit())
        };
        if !chord && (note || t.starts_with('<')) {
            last = Some(at);
        }
        if chord || t.starts_with('<') {
            chord = !t.contains('>');
        }
    }
    match last {
        Some(at) => format!("{who}: {}{}", &toks[..at], toks[at..].replace('~', "")),
        None => line.to_string(),
    }
}

/// Time with nothing in it (`s`) or rests (`r`), `len` quarters long.
fn filler(len: Q, what: &str) -> Option<String> {
    let lens = plain_lengths(len).ok()?;
    let toks: Option<Vec<String>> = lens
        .into_iter()
        .map(|l| dur_token(l).ok().map(|d| format!("{what}/{d}")))
        .collect();
    Some(toks?.join(" "))
}

/// One piece's tokens for a voice of the joined bar: its own; rests for its bar's rest (`R`)
/// where the other piece has notes; blank time where it has no such voice.
fn piece_tokens(own: Option<&str>, len: Q, other_rests: bool) -> Option<String> {
    // (blank time alone was filled in as long as the time's bar, not the piece)
    let blank = |toks: &str| tokens(toks).iter().all(|t| t.starts_with("s/"));
    match own {
        None => filler(len, "s"),
        Some(toks) if blank(toks) => filler(len, "s"),
        Some(toks) if tokens(toks).contains(&"R") => {
            if other_rests {
                return Some(toks.to_string());
            }
            let rests = filler(len, "r")?;
            let out: Vec<&str> = tokens(toks)
                .into_iter()
                .map(|t| if t == "R" { rests.as_str() } else { t })
                .collect();
            Some(out.join(" "))
        }
        Some(toks) => Some(toks.to_string()),
    }
}

/// Two pieces of one bar as one block: `a` before the system's end and `b` after it, each
/// holding `lens` quarters, in a time whose bar holds `whole`; `unread`: the staves either was
/// not read on, which rest the joined bar. None where `b` opens with something of its own.
fn joined(
    a: &Block,
    b: &Block,
    lens: (Q, Q),
    whole: Q,
    unread: &BTreeSet<String>,
    with_words: bool,
) -> Option<Vec<String>> {
    let mut says = a.says.clone();
    let mut clefs: BTreeMap<String, String> = BTreeMap::new();
    for l in &b.says {
        let ws: Vec<&str> = l.split_whitespace().collect();
        match ws[..] {
            ["barline", end] if end != "repeat-start" => says.push(l.clone()),
            ["jump", ..] if !l.contains("segno") && !l.contains(" coda") => says.push(l.clone()),
            ["ending", ..] if says.contains(l) => {}
            ["ending", ..] => says.push(l.clone()),
            // (a clef at the system's start that is not the one the staff was in: a change in
            // the bar, before the piece's first note)
            ["clef", staff, clef] => {
                clefs.insert(staff.to_string(), clef.to_string());
            }
            _ => return None,
        }
    }
    let total = lens.0 + lens.1;
    // (a score that opens inside a bar that runs on: a pickup if the whole of it is short, else
    // the score's first bar)
    let pickup = a.flags.iter().any(|f| f == "pickup");
    let mut head = match pickup && total >= whole {
        true => format!("bar {}", b.number),
        false => format!("bar {}", a.number),
    };
    if pickup && total < whole {
        head.push_str(" pickup");
    } else if total < whole {
        head.push_str(" short");
    } else if total > whole {
        head.push_str(" free");
    }
    if a.flags.iter().any(|f| f == "system") {
        head.push_str(" system");
    }
    let mut out = vec![head];
    out.append(&mut says);
    let mut staves: Vec<&str> = Vec::new();
    for (s, _, _) in a.voices.iter().chain(&b.voices) {
        if !staves.contains(&s.as_str()) {
            staves.push(s);
        }
    }
    for staff in staves {
        if unread.contains(staff) {
            out.push(format!("{staff}: R"));
            continue;
        }
        let of = |bl: &'_ Block, v: usize| -> Option<String> {
            (bl.voices.iter())
                .find(|(s, n, _)| s == staff && *n == v)
                .map(|(_, _, t)| t.clone())
        };
        let numbers: BTreeSet<usize> = (a.voices.iter().chain(&b.voices))
            .filter(|(s, _, _)| s == staff)
            .map(|(_, v, _)| *v)
            .collect();
        for v in numbers {
            let (ta, tb) = (of(a, v), of(b, v));
            let rests = |t: &Option<String>| t.as_deref().is_some_and(|t| tokens(t).contains(&"R"));
            let both_rest = rests(&ta) && rests(&tb);
            let who = match v {
                1 => staff.to_string(),
                _ => format!("{staff}/{v}"),
            };
            let line = if both_rest {
                ta.clone()?
            } else {
                let first = piece_tokens(ta.as_deref(), lens.0, false)?;
                let mut second = piece_tokens(tb.as_deref(), lens.1, false)?;
                if let Some(c) = clefs.get(staff).filter(|_| v == 1) {
                    second = format!("\\clef:{c} {second}");
                }
                format!("{first} {second}")
            };
            out.push(format!("{who}: {line}"));
            if !with_words {
                continue;
            }
            // its words, verse by verse: where only one piece has a verse, the other's sung
            // notes have nothing under them
            let verse = |label: &str| label.split_whitespace().next().unwrap_or("").to_string();
            let mut verses: Vec<(String, String)> = Vec::new();
            for (whose, label, _) in a.words.iter().chain(&b.words) {
                if *whose == who && !verses.iter().any(|(v, _)| *v == verse(label)) {
                    verses.push((verse(label), label.clone()));
                }
            }
            for (key, label) in verses {
                let side = |bl: &Block, toks: &Option<String>, tied_in: bool| -> String {
                    let found = (bl.words.iter())
                        .find(|(whose, label, _)| *whose == who && verse(label) == key);
                    match found {
                        Some((_, _, t)) => t.clone(),
                        None => {
                            // as many as another verse of it has, else as its notes are
                            let other = bl.words.iter().find(|(whose, _, _)| *whose == who);
                            let n = match other {
                                Some((_, _, t)) => tokens(t).len(),
                                None => toks.as_deref().map_or(0, |t| sung_notes(t, tied_in)),
                            };
                            vec!["*"; n].join(" ")
                        }
                    }
                };
                // (a tie over the break lands on the second piece's first note)
                let tied =
                    (ta.as_deref()).is_some_and(|t| tokens(t).last().is_some_and(|l| ties_on(l)));
                let words = format!("{} {}", side(a, &ta, false), side(b, &tb, tied));
                out.push(format!("{who} {label}: {}", words.trim()));
            }
        }
    }
    Some(out)
}

/// The text with each bar that runs on over a system's end made one bar of its pieces, and the
/// bars after numbered on from it; the unread staves' bars and the bars' places renumbered with
/// them. A join the compiler will not have is tried without the bar's words, then left as it
/// was read. `check`: whether a text compiles. Returns how many bars were joined.
pub fn join(
    text: &mut String,
    runs: &mut RunsOn,
    unread: &mut Vec<Unread>,
    places: &mut BTreeMap<(i64, String), Place>,
    check: impl Fn(&str) -> bool,
) -> usize {
    let mut joins = std::mem::take(&mut runs.joins);
    joins.sort();
    joins.dedup();
    let mut done = 0;
    // (from the last: the pieces before keep their numbers until their turn)
    for &second in joins.iter().rev() {
        let first = second - 1;
        let (Some(&(la, whole)), Some(&(lb, _))) = (runs.lens.get(&first), runs.lens.get(&second))
        else {
            continue;
        };
        let lines: Vec<&str> = text.lines().collect();
        let starts = |n: i64| {
            let head = format!("bar {n}");
            lines
                .iter()
                .position(|l| *l == head || l.starts_with(&format!("{head} ")))
        };
        let (Some(at_a), Some(at_b)) = (starts(first), starts(second)) else {
            continue;
        };
        let end_of = |from: usize| {
            (from + 1..lines.len())
                .find(|&k| lines[k].is_empty() || lines[k].starts_with("bar "))
                .unwrap_or(lines.len())
        };
        let (end_a, end_b) = (end_of(at_a), end_of(at_b));
        // (the two blocks one after the other, a blank line between)
        if at_b < end_a || lines[end_a..at_b].iter().any(|l| !l.is_empty()) {
            continue;
        }
        let (Some(a), Some(b)) = (
            parse_block(&lines[at_a..end_a]),
            parse_block(&lines[at_b..end_b]),
        ) else {
            continue;
        };
        let lost: BTreeSet<String> = unread
            .iter()
            .filter(|u| u.bar == first || u.bar == second)
            .map(|u| u.staff.clone())
            .collect();
        // (the bar before the joined one: a tie out of it into a staff that now rests goes)
        let before = (0..at_a).rev().find(|&k| lines[k].starts_with("bar "));
        let renumbered = |block: Vec<String>, keeps_first: bool| -> String {
            let mut out: Vec<String> = lines[..at_a].iter().map(|l| l.to_string()).collect();
            for l in out.iter_mut().skip(before.unwrap_or(at_a)) {
                let staff = l.split([':', '/', ' ']).next().unwrap_or("");
                if lost.contains(staff) && !l.contains(" lyrics") {
                    *l = untied(l);
                }
            }
            out.extend(block);
            for l in &lines[end_b..] {
                let n = l
                    .strip_prefix("bar ")
                    .and_then(|r| r.split_whitespace().next())
                    .and_then(|n| n.parse::<i64>().ok());
                match n {
                    Some(n) if n > second && keeps_first => {
                        let rest = &l[4 + n.to_string().len()..];
                        out.push(format!("bar {}{rest}", n - 1));
                    }
                    _ => out.push(l.to_string()),
                }
            }
            out.join("\n") + "\n"
        };
        // (a pickup that grew to a whole bar takes the second piece's number, and the bars after
        // keep theirs)
        let keeps_first = !(a.flags.iter().any(|f| f == "pickup") && la + lb >= whole);
        let tried = [true, false].into_iter().find_map(|with_words| {
            let block = joined(&a, &b, (la, lb), whole, &lost, with_words)?;
            Some(renumbered(block, keeps_first)).filter(|t| check(t))
        });
        let Some(new) = tried else {
            continue;
        };
        *text = new;
        done += 1;
        if !keeps_first {
            runs.lens.remove(&first);
            runs.lens.insert(second, (la + lb, whole));
            for u in unread.iter_mut().filter(|u| u.bar == first) {
                if let Some(rest) = u.why.strip_prefix(&format!("bar {first},")) {
                    u.why = format!("bar {second},{rest}");
                }
                u.bar = second;
            }
            let mut seen: BTreeSet<(i64, String)> = BTreeSet::new();
            unread.retain(|u| seen.insert((u.bar, u.staff.clone())));
            let old = std::mem::take(places);
            for ((bar, staff), place) in old {
                places.entry((bar.max(second), staff)).or_insert(place);
            }
            continue;
        }
        // the joined bar holds both pieces; what came after it is numbered one less
        let later: Vec<(i64, (Q, Q))> = runs
            .lens
            .range(second + 1..)
            .map(|(k, v)| (*k, *v))
            .collect();
        runs.lens.retain(|k, _| *k < second);
        runs.lens.insert(first, (la + lb, whole));
        runs.lens.extend(later.into_iter().map(|(k, v)| (k - 1, v)));
        let moved = |bar: i64| if bar >= second { bar - 1 } else { bar };
        for u in unread.iter_mut() {
            let now = moved(u.bar);
            if now != u.bar {
                if let Some(rest) = u.why.strip_prefix(&format!("bar {},", u.bar)) {
                    u.why = format!("bar {now},{rest}");
                }
                u.bar = now;
            }
        }
        // (a staff unread in either piece is unread once, in the joined bar)
        let mut seen: BTreeSet<(i64, String)> = BTreeSet::new();
        unread.retain(|u| seen.insert((u.bar, u.staff.clone())));
        let old = std::mem::take(places);
        for ((bar, staff), place) in old {
            // (the joined bar's place: its first piece's)
            places.entry((moved(bar), staff)).or_insert(place);
        }
    }
    done
}

#[cfg(test)]
mod tests {
    use super::*;

    fn q(n: i64) -> Q {
        Q::int(n)
    }

    fn block(text: &str) -> Block {
        parse_block(&text.lines().collect::<Vec<_>>()).unwrap()
    }

    #[test]
    fn two_pieces_of_a_bar_are_one_bar_voice_by_voice() {
        let a = block("bar 7 short\nV: c5/4 d5/4~\nV lyrics: one two\nP.1: <c4 e4>/2\nP.1/2: c4/4 r/4\nP.2: c3/2");
        let b = block("bar 8 short system\nbarline double\nV: d5/2\nP.1: e4/4 f4/4\nP.2: R");
        let out = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(
            out,
            [
                "bar 7",
                "barline double",
                "V: c5/4 d5/4~ d5/2",
                "V lyrics: one two",
                "P.1: <c4 e4>/2 e4/4 f4/4",
                // a voice only the first piece has is blank through the second
                "P.1/2: c4/4 r/4 s/2",
                // a piece's bar rest is rests as long as the piece
                "P.2: c3/2 r/2",
            ]
        );
    }

    #[test]
    fn a_bar_longer_than_its_time_is_free_and_a_shorter_one_short() {
        let a = block("bar 3 short system\nP.1: c5/2.");
        let b = block("bar 4 short system\nP.1: d5/2");
        let out = joined(&a, &b, (q(3), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(out, ["bar 3 free system", "P.1: c5/2. d5/2"]);
        let out = joined(&a, &b, (q(3), q(2)), q(6), &BTreeSet::new(), true).unwrap();
        assert_eq!(out[0], "bar 3 short system");
    }

    #[test]
    fn a_staff_unread_in_either_piece_rests_the_joined_bar() {
        let a = block("bar 3 short\nV: c5/2\nV lyrics: la\nP.1: R");
        let b = block("bar 4 short system\nV: d5/2\nV lyrics: la\nP.1: e4/2");
        let lost = BTreeSet::from(["P.1".to_string()]);
        let out = joined(&a, &b, (q(2), q(2)), q(4), &lost, true).unwrap();
        assert_eq!(out, ["bar 3", "V: c5/2 d5/2", "V lyrics: la la", "P.1: R"]);
    }

    #[test]
    fn a_piece_that_opens_with_a_key_or_a_time_of_its_own_is_left_a_bar() {
        let a = block("bar 3 short\nV: c5/2");
        for says in [
            "key 2 major",
            "time 3/4",
            "barline repeat-start",
            "jump segno",
        ] {
            let b = block(&format!("bar 4 short system\n{says}\nV: d5/2"));
            assert_eq!(
                joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true),
                None
            );
        }
    }

    #[test]
    fn a_score_that_opens_inside_a_bar_that_runs_on_has_no_pickup_unless_the_whole_is_short() {
        let a = block("bar 0 pickup system\nV: c5/2");
        let b = block("bar 1 short system\nV: d5/2");
        let out = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(out, ["bar 1 system", "V: c5/2 d5/2"]);
        let out = joined(&a, &b, (q(2), q(2)), q(6), &BTreeSet::new(), true).unwrap();
        assert_eq!(out[0], "bar 0 pickup system");
        // the bars after keep their numbers where the pickup became bar 1
        let mut text =
            "bar 0 pickup system\nV: c5/2\n\nbar 1 short system\nV: d5/2\n\nbar 2\nV: R\n"
                .to_string();
        let mut runs = RunsOn {
            joins: vec![1],
            lens: BTreeMap::from([(0, (q(2), q(4))), (1, (q(2), q(4))), (2, (q(4), q(4)))]),
            ..RunsOn::default()
        };
        let mut lost = vec![unread(0, "V"), unread(2, "V")];
        join(
            &mut text,
            &mut runs,
            &mut lost,
            &mut BTreeMap::new(),
            |_| true,
        );
        assert_eq!(text, "bar 1 system\nV: R\n\nbar 2\nV: R\n");
        assert_eq!((lost[0].bar, lost[1].bar), (1, 2));
    }

    #[test]
    fn a_new_clef_after_the_break_is_a_change_in_the_bar() {
        let a = block("bar 3 short\nP.2: c3/2");
        let b = block("bar 4 short system\nclef P.2 treble\nP.2: d5/2");
        let out = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(out, ["bar 3", "P.2: c3/2 \\clef:treble d5/2"]);
    }

    #[test]
    fn a_verse_only_one_piece_has_leaves_the_others_notes_bare() {
        // (the note the tie lands on and the grace note take no word)
        let a = block("bar 3 short\nV: c5/4~ c5/8 g:e5/16 d5/8 <c5 e5>/4");
        let b = block("bar 4 short system\nV: d5/2\nV lyrics: la\nV lyrics2 lang=en: lo");
        let out = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(out[2], "V lyrics: * * * la");
        assert_eq!(out[3], "V lyrics2 lang=en: * * * lo");
        let bare = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), false).unwrap();
        assert_eq!(bare.len(), 2);
        // (and a tie over the break lands on a note with no word)
        let a = block(
            "bar 3 short
V: c5/2~
V lyrics: la",
        );
        let b = block(
            "bar 4 short system
V: c5/4 d5/4",
        );
        let out = joined(&a, &b, (q(2), q(2)), q(4), &BTreeSet::new(), true).unwrap();
        assert_eq!(out[2], "V lyrics: la *");
    }

    #[test]
    fn a_tie_into_a_staff_the_joined_bar_rests_is_taken_out() {
        assert_eq!(
            untied("P.1: c4/4~ <e4~ g4>/2~ \\!"),
            "P.1: c4/4~ <e4 g4>/2 \\!"
        );
        assert_eq!(untied("P.1: c4/4~ r/4"), "P.1: c4/4 r/4");
        let mut text =
            "bar 1 system\nV: c5/1~\nP.1: c4/1~\n\nbar 2 short\nV: c5/2\nP.1: c4/2\n\nbar 3 short system\nV: R\nP.1: d4/2\n".to_string();
        let mut runs = RunsOn {
            joins: vec![3],
            lens: BTreeMap::from([(2, (q(2), q(4))), (3, (q(2), q(4)))]),
            ..RunsOn::default()
        };
        let mut lost = vec![unread(3, "V")];
        join(
            &mut text,
            &mut runs,
            &mut lost,
            &mut BTreeMap::new(),
            |_| true,
        );
        assert_eq!(
            text,
            "bar 1 system\nV: c5/1\nP.1: c4/1~\n\nbar 2\nV: R\nP.1: c4/2 d4/2\n"
        );
        assert_eq!((lost.len(), lost[0].bar), (1, 2));
    }

    #[test]
    fn tokens_keep_quoted_words_whole() {
        assert_eq!(
            tokens("^\"con R moto\" R to\\ the x"),
            ["^\"con R moto\"", "R", "to\\ the", "x"]
        );
    }

    fn unread(bar: i64, staff: &str) -> Unread {
        Unread {
            bar,
            staff: staff.into(),
            why: format!("bar {bar}, {staff}: a bar whose notes do not add up to the time"),
            place: None,
            beside: Vec::new(),
        }
    }

    #[test]
    fn the_text_s_pieces_are_joined_and_the_bars_after_numbered_on() {
        let mut text = "title: x\n\nbar 1 system\nV: c5/1\n\nbar 2 short\nV: c5/2\n\nbar 3 short system\nV: d5/4\n\nbar 4 short system\nV: e5/4\n\nbar 5\nV: R\n".to_string();
        let mut runs = RunsOn {
            open: false,
            joins: vec![3, 4],
            lens: (1..=5)
                .map(|n| (n, (q([4, 2, 1, 1, 4][n as usize - 1]), q(4))))
                .collect(),
            ..RunsOn::default()
        };
        let mut lost = vec![unread(5, "V")];
        let mut places = BTreeMap::new();
        let n = join(&mut text, &mut runs, &mut lost, &mut places, |_| true);
        assert_eq!(n, 2);
        assert_eq!(
            text,
            "title: x\n\nbar 1 system\nV: c5/1\n\nbar 2\nV: c5/2 d5/4 e5/4\n\nbar 3\nV: R\n"
        );
        assert_eq!(lost[0].bar, 3);
        assert!(lost[0].why.starts_with("bar 3, V:"));
        assert_eq!(runs.lens[&2], (q(4), q(4)));
    }

    #[test]
    fn a_join_the_compiler_will_not_have_is_left_as_read() {
        let before = "bar 1 short system\nV: c5/2\n\nbar 2 short system\nV: d5/2\n".to_string();
        let mut text = before.clone();
        let mut runs = RunsOn {
            open: false,
            joins: vec![2],
            lens: BTreeMap::from([(1, (q(2), q(4))), (2, (q(2), q(4)))]),
            ..RunsOn::default()
        };
        let n = join(
            &mut text,
            &mut runs,
            &mut Vec::new(),
            &mut BTreeMap::new(),
            |_| false,
        );
        assert_eq!((n, text), (0, before));
    }

    fn timed(x: f64, quarters: i64) -> Ev {
        let mut e = note(x, 3, None);
        e.dur = q(quarters);
        e.up = None;
        e
    }

    #[test]
    fn a_whole_bar_holds_what_three_staves_agree_it_holds() {
        let lens = [q(4), q(4), q(4)];
        let err =
            || Err::<Vec<Vec<Ev>>, String>("a bar whose notes do not add up to the time".into());
        let free = |evs: &[Vec<Ev>], voices: &mut [Result<Vec<Vec<Ev>>, String>]| {
            free_as_its_staves_agree(voices, evs, 1.0, &lens, 100.0)
        };
        // six quarters under a C on each of three staves: the bar is six quarters long
        let six = vec![timed(10.0, 4), timed(60.0, 2)];
        let mut voices = vec![err(), err(), err()];
        assert!(free(&[six.clone(), six.clone(), six.clone()], &mut voices));
        assert!(voices.iter().all(|v| v.is_ok()));
        // two staves alone do not vouch for each other, and a staff of five quarters disagrees
        let mut voices = vec![err(), err()];
        assert!(!free_as_its_staves_agree(
            &mut voices,
            &[six.clone(), six.clone()],
            1.0,
            &lens[..2],
            100.0
        ));
        let five = vec![timed(10.0, 4), timed(60.0, 1)];
        let mut voices = vec![err(), err(), err()];
        assert!(!free(&[six.clone(), six.clone(), five], &mut voices));
        // a staff whose notes fill the time says the bar is its time's
        let mut voices = vec![Ok(vec![vec![timed(10.0, 4)]]), err(), err()];
        assert!(!free(
            &[vec![timed(10.0, 4)], six.clone(), six.clone()],
            &mut voices
        ));
        // twice the time in many notes is as likely two bars with a barline not seen; in one
        // note to a staff it is a last note held long
        let two_bars = vec![timed(10.0, 4), timed(50.0, 2), timed(70.0, 2)];
        let mut voices = vec![err(), err(), err()];
        assert!(!free(
            &[two_bars.clone(), two_bars.clone(), two_bars],
            &mut voices
        ));
        let long = vec![timed(10.0, 8)];
        let mut voices = vec![err(), err(), err()];
        assert!(free(&[long.clone(), long.clone(), long], &mut voices));
    }

    #[test]
    fn a_piece_is_as_long_as_its_staves_agree_it_is() {
        let lens = [q(4), q(4)];
        let ok = |evs: &[Ev]| Ok::<_, String>(vec![evs.to_vec()]);
        let err =
            || Err::<Vec<Vec<Ev>>, String>("a bar whose notes do not add up to the time".into());
        // two staves of six quarters in 4/4: neither fills its time's bar, both agree
        let six = vec![timed(10.0, 4), timed(60.0, 2)];
        let evs = vec![six.clone(), six.clone()];
        let mut voices = vec![err(), err()];
        as_its_staves_agree(&mut voices, &evs, 1.0, &lens, 100.0);
        let held = |v: &Result<Vec<Vec<Ev>>, String>| shares(v.as_ref().unwrap(), q(4));
        assert_eq!(
            (held(&voices[0]), held(&voices[1])),
            (vec![Q::new(3, 2)], vec![Q::new(3, 2)])
        );
        // one of six quarters and one of five: neither is read
        let evs = vec![six.clone(), vec![timed(10.0, 4), timed(60.0, 1)]];
        let mut voices = vec![ok(&six), err()];
        as_its_staves_agree(&mut voices, &evs, 1.0, &lens, 100.0);
        assert_eq!(voices[0].clone().unwrap_err(), DISAGREE);
        assert!(voices[1].is_err());
        // a staff that fills its time's bar stands beside one that could not be read
        let four = vec![timed(10.0, 4)];
        let evs = vec![four.clone(), vec![timed(10.0, 4), timed(60.0, 1)]];
        let mut voices = vec![ok(&four), err()];
        as_its_staves_agree(&mut voices, &evs, 1.0, &lens, 100.0);
        assert!(voices[0].is_ok() && voices[1].is_err());
        // staves read and agreeing are left as they were read
        let mut voices = vec![ok(&six), ok(&six)];
        as_its_staves_agree(&mut voices, &[Vec::new(), Vec::new()], 1.0, &lens, 100.0);
        assert!(voices.iter().all(|v| v.is_ok()));
    }

    #[test]
    fn a_barless_system_is_a_piece_only_next_to_the_system_before() {
        let head = crate::page::Glyph {
            code: 0xE0A4,
            x0: 10.0,
            x1: 11.2,
            y: 10.0,
            size: 4.0,
        };
        let noted = vec![vec![head]];
        let runs = &mut RunsOn::default();
        // a score's first system, then one on its page, then the next page's
        assert!(all_one_piece(runs, 0, 4, &noted));
        assert!(all_one_piece(runs, 0, 4, &noted));
        assert!(all_one_piece(runs, 0, 5, &noted));
        // pages away from the system before (a book's music example): not a bar's piece
        assert!(!all_one_piece(runs, 0, 20, &noted));
        // nor a system with nothing in it
        assert!(!all_one_piece(runs, 0, 20, &[Vec::new()]));
        assert_eq!((runs.barred, runs.barless), (0, 5));
        all_one_piece(runs, 3, 21, &noted);
        assert_eq!(runs.barred, 1);
    }

    #[test]
    fn the_pieces_of_a_system_are_its_first_and_last_bars() {
        assert_eq!(pieces(true, true, 3), BTreeSet::from([0, 2]));
        assert_eq!(pieces(false, true, 1), BTreeSet::from([0]));
        assert_eq!(pieces(true, false, 4), BTreeSet::from([0]));
        assert!(pieces(false, false, 4).is_empty());
    }

    fn note(x: f64, place: i32, acc: Option<i32>) -> Ev {
        let mut e = Ev::new(Vec::new(), None, Some(true));
        e.x = x;
        e.dur = Q::ONE;
        e.places = vec![place];
        e.place_of = vec![place];
        if let Some(a) = acc {
            e.accs.insert(place, (a, false));
        }
        e
    }

    #[test]
    fn a_bare_note_where_the_bar_was_altered_before_the_break_is_not_read() {
        let altered = BTreeMap::from([(3, 1)]);
        let none = BTreeSet::new();
        let read = |evs: &[Ev], tied: &BTreeSet<i32>| {
            sure(evs, Some(&altered), tied, 0, Ok(vec![evs.to_vec()]))
        };
        // on another place, or with its own accidental: read
        assert!(read(&[note(1.0, 4, None)], &none).is_ok());
        assert!(read(&[note(1.0, 3, Some(0)), note(2.0, 3, None)], &none).is_ok());
        // bare on the altered place: either reading may be meant
        assert_eq!(read(&[note(1.0, 3, None)], &none).unwrap_err(), CARRIED);
        // tied over the break it is the altered note; the next one bare is in doubt again
        let tied = BTreeSet::from([3]);
        assert!(read(&[note(1.0, 3, None)], &tied).is_ok());
        assert!(read(&[note(1.0, 3, None), note(2.0, 3, None)], &tied).is_err());
        // an alteration that is the key's own leaves nothing in doubt (F sharp in G)
        let fs = (0..12).find(|p| key_alter(1, *p) == 1).unwrap();
        let altered = BTreeMap::from([(fs, 1)]);
        assert!(sure(
            &[note(1.0, fs, None)],
            Some(&altered),
            &none,
            1,
            Ok(Vec::new())
        )
        .is_ok());
        // a system that goes on with no bar has nothing carried
        assert!(sure(&[note(1.0, 3, None)], None, &none, 0, Ok(Vec::new())).is_ok());
    }
}
