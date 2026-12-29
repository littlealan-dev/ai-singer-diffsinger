//! One PDF page as the reader sees it: the music font's glyphs at their places, the text's letters,
//! and the drawn lines, beams and curves. Coordinates are the page's, y growing downwards.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::rc::Rc;

use hayro_interpret::font::{Glyph as PdfGlyph, GlyphRun};
use hayro_interpret::hayro_cmap::BfString;
use hayro_interpret::kurbo::{Affine, BezPath, PathEl, Point, Rect, Shape};
use hayro_interpret::{
    interpret_page, BlendMode, ClipPath, Context, Device, DrawMode, DrawProps, Image, ImageData,
    ImageDrawProps, InterpreterCache, InterpreterSettings, SoftMask,
};

use crate::legacy::{self, Decoding, Family, Role};
use crate::lilypond;
use crate::mscore;
use crate::shapes;
use crate::smufl;

/// A music font's glyph: its code point, left edge, right edge, origin height (a notehead's
/// origin is its exact staff place) and size (only ever compared with other glyphs' sizes).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Glyph {
    pub code: u32,
    pub x0: f64,
    pub x1: f64,
    pub y: f64,
    pub size: f64,
}

/// A letter of the page's text: its left edge, its advance's end, its baseline and its font size.
/// `run` numbers the text-showing operation it came in (a word never spans two).
#[derive(Clone, Debug)]
pub struct Letter {
    pub ch: char,
    pub x0: f64,
    pub x1: f64,
    pub base: f64,
    pub size: f64,
    pub run: usize,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct HLine {
    pub x0: f64,
    pub x1: f64,
    pub y: f64,
    pub w: f64,
}

/// A vertical line: x, top, bottom, width.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct VLine {
    pub x: f64,
    pub y0: f64,
    pub y1: f64,
    pub w: f64,
}

/// A five-line staff: the heights of its lines, top to bottom, and its left and right ends.
#[derive(Clone, Debug, PartialEq)]
pub struct Staff {
    pub lines: [f64; 5],
    pub left: f64,
    pub right: f64,
    /// Where its lines stop and start again within it (a coda set apart on the line).
    pub breaks: Vec<(f64, f64)>,
}

impl Staff {
    pub fn top(&self) -> f64 {
        self.lines[0]
    }
    pub fn bottom(&self) -> f64 {
        self.lines[4]
    }
    /// The staff space: the distance between two lines.
    pub fn sp(&self) -> f64 {
        (self.lines[4] - self.lines[0]) / 4.0
    }
}

/// A filled shape with curved edges (a tie, a slur): its bounding box, and how high its two
/// ends stand (`ya` its left end's, `yb` its right end's: the leftmost and the rightmost of the
/// points its outline is drawn through).
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Curve {
    pub x0: f64,
    pub y0: f64,
    pub x1: f64,
    pub y1: f64,
    pub ya: f64,
    pub yb: f64,
}

impl Curve {
    pub(crate) fn of(p: &BezPath) -> Curve {
        let b = p.bounding_box();
        let (mut a, mut z) = (Point::new(f64::MAX, 0.0), Point::new(f64::MIN, 0.0));
        for el in p.elements() {
            let q = match *el {
                PathEl::MoveTo(q) | PathEl::LineTo(q) => q,
                PathEl::QuadTo(_, q) | PathEl::CurveTo(_, _, q) => q,
                PathEl::ClosePath => continue,
            };
            if q.x < a.x {
                a = q;
            }
            if q.x > z.x {
                z = q;
            }
        }
        Curve {
            x0: b.x0,
            y0: b.y0,
            x1: b.x1,
            y1: b.y1,
            ya: a.y,
            yb: z.y,
        }
    }

    /// Whether it arches upwards (a slur over its notes): its ends stand lower than its middle.
    pub fn over(&self) -> bool {
        (self.ya + self.yb) / 2.0 > (self.y0 + self.y1) / 2.0
    }

    /// Whether its two ends stand at one height (within a tenth of a staff space), as a tie's
    /// do: a slur between notes of two pitches slants, and so does the half of a slur that
    /// runs off a system's end.
    pub fn level(&self, sp: f64) -> bool {
        (self.ya - self.yb).abs() < 0.1 * sp
    }
}

#[derive(Clone, Debug, Default)]
pub struct Page {
    pub width: f64,
    pub glyphs: Vec<Glyph>,
    pub letters: Vec<Letter>,
    pub hlines: Vec<HLine>,
    pub vlines: Vec<VLine>,
    /// Filled shapes of straight edges only (beams), as their outline's points.
    pub polys: Vec<Vec<(f64, f64)>>,
    /// Filled shapes with curved edges (ties and slurs).
    pub curves: Vec<Curve>,
    /// Stroked lines neither level nor upright (hairpins, glissandos, a pedal's change), as
    /// (x0, y0, x1, y1, width) with x0 <= x1.
    pub diagonals: Vec<(f64, f64, f64, f64, f64)>,
    /// Guitar chord frames (a grid of strings and frets over the staff), as (x0, y0, x1, y1): their
    /// lines are no stems, their dots no ties, their numbers no fingering.
    pub frames: Vec<(f64, f64, f64, f64)>,
    /// The letter pairs the document shows kerned (`words::kerned_pairs`): None for a page
    /// read alone.
    pub kerned: Option<std::sync::Arc<std::collections::BTreeSet<crate::words::Kern>>>,
    /// The level lines stroked with a dash pattern (they are among `hlines` too): the line
    /// after `cresc.`, an ottava's.
    pub dashed: Vec<HLine>,
    /// The most common notehead size: a smaller head is a grace note. 0 when the page has no
    /// SMuFL noteheads (no music, or a music font this reader does not know).
    pub size: f64,
    /// The images drawn on the page, as the ink they leave: a program that prints its music
    /// font's glyphs as pictures (Musicnotes, Windows' Print to PDF) draws each glyph so.
    pub pictures: Vec<Picture>,
    /// Whether its noteheads are a tune book's shapes, read as the usual heads.
    pub shape_heads: bool,
}

/// An image as drawn: its box on the page and where it leaves ink.
#[derive(Clone, Debug, PartialEq)]
pub struct Picture {
    pub x0: f64,
    pub y0: f64,
    pub x1: f64,
    pub y1: f64,
    /// Its pixels across and down.
    pub w: usize,
    pub h: usize,
    /// Row by row from the top, left to right: whether the pixel is inked.
    pub ink: Vec<bool>,
}

impl Picture {
    /// The image's pixels (`luma`, `w` by `h`, row 0 its first) as drawn by `t` (from the unit
    /// square over the image to the page), when it is set upright: inked where `inked` says.
    pub(crate) fn of(
        t: Affine,
        w: usize,
        h: usize,
        inked: impl Fn(usize) -> bool,
    ) -> Option<Picture> {
        let [a, b, c, d, _, _] = t.as_coeffs();
        // (turned or skewed: not a glyph set upright)
        if b.abs() > 1e-6 || c.abs() > 1e-6 || w == 0 || h == 0 {
            return None;
        }
        let p0 = t * Point::new(0.0, 0.0);
        let p1 = t * Point::new(w as f64, h as f64);
        let (flip_x, flip_y) = (a < 0.0, d < 0.0);
        let mut ink = vec![false; w * h];
        for r in 0..h {
            for col in 0..w {
                let (rr, cc) = (
                    if flip_y { h - 1 - r } else { r },
                    if flip_x { w - 1 - col } else { col },
                );
                ink[rr * w + cc] = inked(r * w + col);
            }
        }
        Some(Picture {
            x0: p0.x.min(p1.x),
            y0: p0.y.min(p1.y),
            x1: p0.x.max(p1.x),
            y1: p0.y.max(p1.y),
            w,
            h,
            ink,
        })
    }
}

/// The pages of a PDF, read. An error when the file is not a PDF it can open.
/// Every font of a PDF as the reader takes it, a line a glyph: the font's key, what part the
/// reader gives the font (none: its glyphs are letters), the glyph's code, how often it is set,
/// its outline's signature, and the font and byte `shapes.rs` knows that signature as. For a
/// music font the reader does not know, or knows only in part.
pub fn fonts_as_taken(bytes: &[u8]) -> Result<String, String> {
    let pdf = hayro_syntax::Pdf::new(bytes.to_vec())
        .map_err(|e| format!("not a PDF it can open ({e:?})"))?;
    let cache = InterpreterCache::new();
    let named = Rc::new(lilypond::glyphs(&pdf));
    let mut devs = Vec::new();
    for page in pdf.pages().iter() {
        let (w, h) = page.render_dimensions();
        let t = Affine::new(page.initial_transform(true).as_coeffs());
        let mut ctx = Context::new(
            t,
            Rect::new(0.0, 0.0, w as f64, h as f64),
            &cache,
            pdf.xref(),
            InterpreterSettings::default(),
        );
        let mut dev = Collect {
            named: named.clone(),
            ..Collect::default()
        };
        interpret_page(page, &mut ctx, &mut dev);
        devs.push(dev);
    }
    let fonts = font_roles(devs.iter());
    let mut seen: BTreeMap<(u128, u32, u64), usize> = BTreeMap::new();
    for g in devs.iter().flat_map(|d| d.drawn.iter()) {
        *seen.entry((g.font, g.code, g.sig)).or_default() += 1;
    }
    let mut out = String::new();
    for ((font, code, sig), n) in seen {
        out.push_str(&format!(
            "font {font:x}\t{:?}\tcode {code}\t{n}\t0x{sig:016X}\t{:?}\n",
            fonts.get(&font),
            shapes::by_shape(sig)
        ));
    }
    Ok(out)
}

pub fn read_pages(bytes: &[u8]) -> Result<Vec<Page>, String> {
    let pdf = hayro_syntax::Pdf::new(bytes.to_vec())
        .map_err(|e| format!("not a PDF it can open ({e:?})"))?;
    let cache = InterpreterCache::new();
    let mut out = Vec::new();
    // LilyPond's glyphs, known by their names
    let named = Rc::new(lilypond::glyphs(&pdf));
    for page in pdf.pages().iter() {
        let (w, h) = page.render_dimensions();
        let t = Affine::new(page.initial_transform(true).as_coeffs());
        let mut ctx = Context::new(
            t,
            Rect::new(0.0, 0.0, w as f64, h as f64),
            &cache,
            pdf.xref(),
            InterpreterSettings::default(),
        );
        let mut dev = Collect {
            named: named.clone(),
            ..Collect::default()
        };
        interpret_page(page, &mut ctx, &mut dev);
        dev.off_the_page_dropped(w as f64, h as f64);
        out.push((dev, w as f64));
    }
    // what each font is, from all the pages
    let fonts = font_roles(out.iter().map(|(d, _)| d));
    let mut pages: Vec<Page> = out
        .into_iter()
        .map(|(mut dev, w)| {
            dev.sort_glyphs(&fonts);
            let outlines = std::mem::take(&mut dev.outlines);
            let mut pg = dev.into_page(w);
            // a music font drawn as bare outlines, on a page with none of a font: as pictures
            if pg.size == 0.0 && pg.pictures.is_empty() {
                pg.pictures
                    .extend(outlines.iter().filter_map(crate::pictures::of_outline));
            }
            // a music font drawn as pictures, one to a glyph
            crate::pictures::read(&mut pg);
            pg
        })
        .collect();
    // the kerning, from all the pages' text
    let kerned = std::sync::Arc::new(crate::words::kerned_pairs(&pages));
    for pg in &mut pages {
        pg.kerned = Some(kerned.clone());
    }
    Ok(pages)
}

/// A glyph as drawn, before its font is known for a music font or one of words.
struct Drawn {
    /// The font's key: its content's, or `TYPE3`.
    font: u128,
    code: u32,
    chars: Vec<char>,
    x0: f64,
    /// The right edge of its outline, and of its advance.
    x1_ink: f64,
    x1_adv: Option<f64>,
    y: f64,
    size: f64,
    run: usize,
    /// Its outline's height, in ems.
    high: f64,
    /// Its outline's signature (`signature`); 0 for a glyph with no outline to be had.
    sig: u64,
    /// For a glyph of a font known by its glyphs' names (LilyPond's): what it is, or None for
    /// one the reader has no use for.
    named: Option<Option<legacy::Sym>>,
}

/// An outline's signature: its on-curve points (each segment's end) to an eighth of a thousandth
/// of the em, sorted, hashed (FNV-1a). The same whichever way round and from whichever point a
/// contour is drawn, and whether its curves are quadratic or cubic.
fn signature(path: &BezPath) -> u64 {
    let mut pts: Vec<(i32, i32)> = path
        .elements()
        .iter()
        .filter_map(|e| match *e {
            PathEl::MoveTo(p)
            | PathEl::LineTo(p)
            | PathEl::QuadTo(_, p)
            | PathEl::CurveTo(_, _, p) => Some(p),
            PathEl::ClosePath => None,
        })
        .map(|p| ((p.x / 8.0).round() as i32, (p.y / 8.0).round() as i32))
        .collect();
    pts.sort();
    pts.dedup();
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for (x, y) in pts {
        for v in [x as u16, y as u16] {
            for b in v.to_le_bytes() {
                h = (h ^ b as u64).wrapping_mul(0x0100_0000_01b3);
            }
        }
    }
    h
}

/// The fonts whose glyphs are to be known by their outlines: a font of no part yet that sets
/// noteheads of a known shape (its codes renumbered, with no Unicode), a font whose codes name
/// other bytes than its outlines are (the Unicode of another font's encoding), and, beside such
/// a font, a companion most of whose glyphs are known.
fn shape_roles(by_font: &BTreeMap<u128, Vec<&Drawn>>, out: &mut Fonts) {
    let mut companions = Vec::new();
    for (&key, gs) in by_font {
        if key == TYPE3 {
            continue;
        }
        let coded = out.get(&key).copied();
        let (mut heads, mut known, mut differ) = (0, 0, 0);
        let mut capella = 0;
        for g in gs {
            let Some((role, byte)) = shapes::by_shape(g.sig) else {
                continue;
            };
            // (capella's outlines are known only in part: a font whose codes say its bytes
            // keeps them)
            if coded.is_some() && role == Role::Main(Family::Capella) {
                continue;
            }
            known += 1;
            if role == Role::Main(Family::Capella) {
                capella += usize::from(legacy::is_capella_head(byte));
            } else if matches!(role, Role::Main(_)) && legacy::is_head(byte) {
                heads += 1;
            }
            if let Some((_, d)) = coded {
                let uni = g.chars.first().map_or(0, |&c| c as u32);
                if d.byte(g.code, uni) != Some(byte) {
                    differ += 1;
                }
            }
        }
        let by_shape = match coded {
            None => heads.max(capella) >= 8 && known * 2 > gs.len(),
            Some(_) => known >= 8 && differ * 10 > known,
        };
        if by_shape {
            let family = match capella > heads {
                true => Family::Capella,
                false => Family::Either,
            };
            out.insert(key, (Role::Main(family), Decoding::Shape));
        } else if coded.is_none() && known >= 3 && known * 2 > gs.len() {
            companions.push(key);
        }
    }
    if out.values().any(|v| v.1 == Decoding::Shape) {
        for key in companions {
            out.insert(key, (Role::Special, Decoding::Shape));
        }
    }
}

/// What stands for the Unicode of a glyph that has none.
const NO_UNICODE: char = '\0';

/// The key of a Type 3 font's glyphs, which have none of their own.
const TYPE3: u128 = 1;

/// A font's part and how its glyphs name their bytes.
type Fonts = HashMap<u128, (Role, Decoding)>;

/// The legacy music fonts among the fonts drawn with (`legacy.rs`): by name, or, for a font with
/// no name to go by, by what it sets.
fn font_roles<'d>(devs: impl Iterator<Item = &'d Collect> + Clone) -> Fonts {
    // (in the order of their keys: a PDF read twice is read the same)
    let mut by_font: BTreeMap<u128, Vec<&Drawn>> = BTreeMap::new();
    let mut names: HashMap<u128, &str> = HashMap::new();
    for d in devs {
        for g in d.drawn.iter().filter(|g| g.named.is_none()) {
            by_font.entry(g.font).or_default().push(g);
        }
        for (k, n) in &d.font_names {
            names.insert(*k, n);
        }
    }
    let mut out = Fonts::new();
    // a PDF with SMuFL noteheads is read as SMuFL
    let smufl = by_font.values().flatten().any(|g| {
        g.chars
            .first()
            .is_some_and(|&c| (0xE0A2..=0xE0A4).contains(&(c as u32)))
    });
    if smufl {
        return out;
    }
    // MuseScore's old font says what it is by its name, and its glyphs by their Unicode
    for (&key, gs) in &by_font {
        if let Some(f) = names.get(&key).and_then(|n| mscore::font_by_name(n)) {
            // (a PDF may hold the font with its glyphs drawn to another scale than its size
            // says: the black notehead's advance tells)
            let head = gs.iter().find_map(|g| {
                let adv = (g.x1_adv? - g.x0) / g.size;
                (g.chars.first() == Some(&mscore::HEAD) && g.size > 0.0).then_some(adv)
            });
            out.insert(key, (Role::MScore(f, mscore::em_of(head)), Decoding::Code));
        }
    }
    let heads_of = |gs: &[&Drawn], d: Decoding, is_head: fn(u8) -> bool| {
        gs.iter()
            .filter(|g| {
                let uni = g.chars.first().map_or(0, |&c| c as u32);
                d.byte(g.code, uni).is_some_and(is_head) && g.high < 0.5
            })
            .count()
    };
    // the music fonts first: their decoding is the companions' too
    let mut doc_decoding = None;
    let mut doc_heads = 0;
    let mut doc_family = Family::Either;
    let mut doc_capella = false;
    for (&key, gs) in &by_font {
        if key == TYPE3 || out.contains_key(&key) {
            continue;
        }
        let named = names.get(&key).and_then(|n| legacy::role_by_name(n));
        // (a font whose name says it has a layout of its own has its noteheads at its bytes)
        let its_head: fn(u8) -> bool = match named {
            Some(Role::Main(Family::NoteWorthy)) => legacy::is_noteworthy_head,
            Some(Role::Main(Family::Encore)) => legacy::is_encore_head,
            _ => legacy::is_head,
        };
        let (mut best, mut n) = legacy::DECODINGS
            .iter()
            .map(|&d| (d, heads_of(gs, d, its_head)))
            .max_by_key(|&(_, n)| n)
            .unwrap();
        // (Encore's font where its codes are its bytes: the Unicode a PDF writer then gives
        // its glyphs is of another encoding, and names a stem's piece a notehead)
        let coded = heads_of(gs, Decoding::Code, its_head);
        if named == Some(Role::Main(Family::Encore)) && coded >= 8 {
            (best, n) = (Decoding::Code, coded);
        }
        // a font with no name that sets more of the capella layout's noteheads than of Sonata's
        let capella = legacy::DECODINGS
            .iter()
            .map(|&d| (d, heads_of(gs, d, legacy::is_capella_head)))
            .max_by_key(|&(_, n)| n)
            .filter(|&(_, c)| named.is_none() && c > 2 * n);
        // nor one that sets more of NoteWorthy's (a printer driver renames the font it embeds)
        let noteworthy = legacy::DECODINGS
            .iter()
            .map(|&d| (d, heads_of(gs, d, legacy::is_noteworthy_head)))
            .max_by_key(|&(_, n)| n)
            .filter(|&(_, c)| named.is_none() && capella.is_none() && c > 2 * n);
        if let Some((d, c)) = capella.or(noteworthy) {
            (best, n) = (d, c);
        }
        let family = match named {
            Some(Role::Main(f)) => Some(f),
            Some(_) => None,
            // no name: a font a good part of whose glyphs are noteheads. Doremi's where a tall
            // G is its treble clef
            None => (n >= 8 && n * 8 >= gs.len()).then(|| {
                let doremi = gs.iter().any(|g| {
                    let uni = g.chars.first().map_or(0, |&c| c as u32);
                    best.byte(g.code, uni) == Some(0x47) && g.high > 1.0
                });
                if capella.is_some() {
                    Family::Capella
                } else if noteworthy.is_some() {
                    Family::NoteWorthy
                } else if doremi {
                    Family::Doremi
                } else {
                    Family::Either
                }
            }),
        };
        if let Some(f) = family {
            if n > 0 {
                out.insert(key, (Role::Main(f), best));
                // (the document's decoding and family are those of the font that sets the most
                // noteheads: its companions are read as that font's)
                if n > doc_heads {
                    doc_heads = n;
                    doc_decoding = Some(best);
                    doc_family = f;
                }
                doc_capella |= f == Family::Capella;
            }
        }
    }
    let Some(decoding) = doc_decoding else {
        shape_roles(&by_font, &mut out);
        return out;
    };
    for (&key, gs) in &by_font {
        if key == TYPE3 || out.contains_key(&key) {
            continue;
        }
        let private = gs
            .iter()
            .filter(|g| {
                g.chars
                    .first()
                    .is_some_and(|&c| (0xF000..=0xF0FF).contains(&(c as u32)))
            })
            .count();
        let d = if private * 2 > gs.len() {
            Decoding::Private
        } else {
            decoding
        };
        let role = match names.get(&key).and_then(|n| legacy::role_by_name(n)) {
            // (a second copy of the music font, with a few glyphs and no noteheads)
            Some(r) => Some(r),
            // no name, beside capella's font, which has no companions: that font at another
            // size (its small notes and clefs)
            None if private * 2 > gs.len() && doc_capella => Some(Role::Main(Family::Capella)),
            // no name: a symbol font beside the music font. Opus Special where it sets the dots
            // and small heads, else Opus Text (with Opus Special's dots, should it be that)
            None if private * 2 > gs.len() => {
                let byte = |g: &&Drawn| d.byte(g.code, g.chars.first().map_or(0, |&c| c as u32));
                let special = gs
                    .iter()
                    .filter(|g| {
                        matches!(byte(g), Some(0xAA | 0x99 | 0x7B | 0x7D))
                            || (matches!(byte(g), Some(0x65 | 0x66 | 0x45 | 0x46)) && g.high < 0.4)
                    })
                    .count();
                Some(if special * 2 > gs.len() {
                    Role::Special
                } else {
                    Role::Companion
                })
            }
            // no name, and plain codes: a second copy of the music font with a few glyphs and
            // no noteheads (its clefs, where a printer driver sets a font's other size apart),
            // where every glyph it sets is known by its outline as a music font's of that code.
            // A text font's `&` is no clef's outline
            None => {
                let known = |g: &&Drawn| {
                    let uni = g.chars.first().map_or(0, |&c| c as u32);
                    matches!(
                        shapes::by_shape(g.sig),
                        Some((Role::Main(_), b)) if d.byte(g.code, uni) == Some(b)
                    )
                };
                // or it sets nothing but that font's clefs, a tall one among them (an older
                // version of the font, whose outlines are in no table: no text font sets only
                // `&`, `?`, `B` and `V`, and its `&` is no taller than its letters)
                let clef = |g: &&Drawn| {
                    let uni = g.chars.first().map_or(0, |&c| c as u32);
                    d.byte(g.code, uni)
                        .and_then(|b| legacy::main_glyph(doc_family, b, g.high > 0.4))
                        .is_some_and(|sym| smufl::clef(sym.code).is_some())
                };
                let clefs = gs.iter().all(clef) && gs.iter().any(|g| g.high > 1.2);
                (!gs.is_empty() && (gs.iter().all(known) || clefs))
                    .then_some(Role::Main(doc_family))
            }
        };
        if let Some(r) = role {
            out.insert(key, (r, d));
        }
    }
    shape_roles(&by_font, &mut out);
    out
}

#[derive(Default)]
struct Collect {
    /// The glyphs known by their names (`lilypond::glyphs`), by the interpreter's key.
    named: Rc<HashMap<u128, Option<legacy::Sym>>>,
    drawn: Vec<Drawn>,
    font_names: HashMap<u128, String>,
    /// The 8s Sibelius sets by a clef an octave off, in its Opus Special font (`clefs_with_8`).
    eights: Vec<Letter>,
    glyphs: Vec<Glyph>,
    letters: Vec<Letter>,
    hlines: Vec<HLine>,
    vlines: Vec<VLine>,
    /// Upright lines drawn as thin filled rectangles (`upright_fill`).
    vfills: Vec<VLine>,
    /// The clip paths in force, innermost last, each as the box it and those outside it leave.
    clips: Vec<Rect>,
    polys: Vec<Vec<(f64, f64)>>,
    curves: Vec<Curve>,
    diagonals: Vec<(f64, f64, f64, f64, f64)>,
    dashed: Vec<HLine>,
    runs: usize,
    /// The closed straight-edged path stroked last, if nothing was drawn since (`Outlined`).
    outlined: Option<Outlined>,
    /// The upright line filled last, if nothing was drawn since: its box and its place in
    /// `vfills`. Some LilyPond PDFs fill a stem and then stroke the same box round it.
    filled_last: Option<(Rect, usize)>,
    pictures: Vec<Picture>,
    /// The small filled curved shapes, as drawn: on a page with no music font, a program that
    /// prints its font's glyphs as bare outlines draws each so (`pictures::of_outline`).
    outlines: Vec<BezPath>,
}

/// A closed straight-edged path as stroked: its box, the stroke's width, and how many level,
/// upright and other lines there were before its own. LilyPond draws a stem or a beam so and
/// then fills the same path (a box with rounded corners): the lines are then no lines of their
/// own but the shape's edge.
#[derive(Clone, Copy)]
struct Outlined {
    bbox: Rect,
    w: f64,
    lines: (usize, usize, usize),
}

/// A shape grown by `by` on every side: each corner moved out from the middle.
fn grown(pts: &mut [(f64, f64)], by: f64) {
    let n = pts.len().max(1) as f64;
    let cx = pts.iter().map(|q| q.0).sum::<f64>() / n;
    let cy = pts.iter().map(|q| q.1).sum::<f64>() / n;
    for q in pts.iter_mut() {
        q.0 += if q.0 < cx { -by } else { by };
        q.1 += if q.1 < cy { -by } else { by };
    }
}

/// A straight-edged shape cut to a box (a clip path's): what of it is drawn. Some programs draw
/// the short beam of a dotted pair as a whole beam, clipped to its end.
fn clipped(pts: Vec<(f64, f64)>, clip: &Rect) -> Vec<(f64, f64)> {
    let inside = pts
        .iter()
        .all(|&(x, y)| clip.x0 <= x && x <= clip.x1 && clip.y0 <= y && y <= clip.y1);
    if inside {
        return pts;
    }
    // one side of the box at a time: keep what lies within, cut the edges that cross
    let cut = |pts: Vec<(f64, f64)>, within: &dyn Fn((f64, f64)) -> f64| {
        let mut out = Vec::new();
        for (k, &a) in pts.iter().enumerate() {
            let b = pts[(k + 1) % pts.len()];
            let (da, db) = (within(a), within(b));
            if da >= 0.0 {
                out.push(a);
            }
            if (da >= 0.0) != (db >= 0.0) {
                let t = da / (da - db);
                out.push((a.0 + t * (b.0 - a.0), a.1 + t * (b.1 - a.1)));
            }
        }
        out
    };
    let pts = cut(pts, &|q| q.0 - clip.x0);
    let pts = cut(pts, &|q| clip.x1 - q.0);
    let pts = cut(pts, &|q| q.1 - clip.y0);
    cut(pts, &|q| clip.y1 - q.1)
}

/// A filled shape that is an upright line: a rectangle with level and upright sides, at least
/// four times as tall as wide. Some programs fill their stems and barlines so, where most stroke
/// them; a beam is never upright.
fn upright_fill(pts: &[(f64, f64)]) -> Option<VLine> {
    if !(4..=5).contains(&pts.len()) {
        return None;
    }
    let (mut x0, mut x1, mut y0, mut y1) = (f64::MAX, f64::MIN, f64::MAX, f64::MIN);
    for &(x, y) in pts {
        (x0, x1, y0, y1) = (x0.min(x), x1.max(x), y0.min(y), y1.max(y));
    }
    let (w, h) = (x1 - x0, y1 - y0);
    let e = 0.02 * w.max(0.5);
    let cornered = pts.iter().all(|&(x, y)| {
        ((x - x0).abs() < e || (x - x1).abs() < e) && ((y - y0).abs() < e || (y - y1).abs() < e)
    });
    (cornered && w > 0.0 && h >= 4.0 * w).then_some(VLine {
        x: (x0 + x1) / 2.0,
        y0,
        y1,
        w,
    })
}

/// A level line drawn as a thin filled rectangle (as `upright_fill`, on its side): some programs
/// fill a staff's lines so, each a box 0.4 pt deep (a MuseScore 3 export, Qt's PDF writer).
fn level_fill(pts: &[(f64, f64)]) -> Option<HLine> {
    if !(4..=5).contains(&pts.len()) {
        return None;
    }
    let (mut x0, mut x1, mut y0, mut y1) = (f64::MAX, f64::MIN, f64::MAX, f64::MIN);
    for &(x, y) in pts {
        (x0, x1, y0, y1) = (x0.min(x), x1.max(x), y0.min(y), y1.max(y));
    }
    let (w, h) = (x1 - x0, y1 - y0);
    let e = 0.02 * h.max(0.5);
    let cornered = pts.iter().all(|&(x, y)| {
        ((x - x0).abs() < e || (x - x1).abs() < e) && ((y - y0).abs() < e || (y - y1).abs() < e)
    });
    // (thinner than a beam, which is filled too)
    (cornered && h > 0.0 && h <= 1.2 && w >= 8.0 * h).then_some(HLine {
        x0,
        x1,
        y: (y0 + y1) / 2.0,
        w: h,
    })
}

/// A line drawn as a bundle of hairlines, each beside the last: a printer driver that knows no
/// line widths (Windows' PostScript drivers, as Finale and NoteWorthy print through them) draws a
/// staff's line as eight strokes 0.06 wide, 0.06 apart. Lines of one length at one place that
/// touch, or all but, are one line as wide as the bundle. `(from, to, at, width)` each.
fn bundles(lines: Vec<(f64, f64, f64, f64)>) -> Vec<(f64, f64, f64, f64)> {
    let q = |v: f64| (v * 20.0).round() as i64;
    // (each with its place in the order drawn: a bundle stands where its first stroke did, and
    // every other line where it was)
    let mut by_place: Vec<(usize, (f64, f64, f64, f64))> = lines.into_iter().enumerate().collect();
    by_place.sort_by(|(_, a), (_, b)| {
        (q(a.0), q(a.1))
            .cmp(&(q(b.0), q(b.1)))
            .then(a.2.total_cmp(&b.2))
    });
    // (a bundle so far: where it was drawn, its ends, its first and last strokes' places, a
    // stroke's width)
    let mut out: Vec<(usize, f64, f64, f64, f64, f64)> = Vec::new();
    for (k, (from, to, at, w)) in by_place {
        match out.last_mut() {
            Some(b)
                if (b.1 - from).abs() < 0.05
                    && (b.2 - to).abs() < 0.05
                    && (at - b.4).abs() <= b.5.max(w) + 0.02 =>
            {
                b.0 = b.0.min(k);
                b.4 = at;
                b.5 = b.5.max(w);
            }
            _ => out.push((k, from, to, at, at, w)),
        }
    }
    out.sort_by_key(|b| b.0);
    out.into_iter()
        .map(|(_, from, to, first, last, w)| (from, to, (first + last) / 2.0, last - first + w))
        .collect()
}

/// A slanted line as stroked: its ends (the left first) and its width.
type Slant = (f64, f64, f64, f64, f64);

/// A filled shape of straight edges, as its outline's points.
type Outline = Vec<(f64, f64)>;

/// The level lines with each bundle of hairlines made one line, the slanted lines, and the
/// beams among them: where a driver draws a line as a bundle of strokes it draws a beam so too,
/// level or slanted, and a bundle over 1.2 thick is no line but a filled bar (as a level box
/// filled is a line up to 1.2 deep: `level_fill`). Those are given as shapes, as a beam filled
/// is, and are not among the lines. A line stroked thick in one piece stays the line it was.
fn bundled_beams(
    hlines: Vec<HLine>,
    diagonals: Vec<Slant>,
) -> (Vec<HLine>, Vec<Slant>, Vec<Outline>) {
    let mut beams = Vec::new();
    let bundled = bundled_h(hlines.clone());
    let level: Vec<HLine> = bundled
        .into_iter()
        .filter(|l| {
            let bar = l.w > 1.2 && !hlines.contains(l);
            if bar {
                let (y0, y1) = (l.y - l.w / 2.0, l.y + l.w / 2.0);
                beams.push(vec![(l.x0, y0), (l.x1, y0), (l.x1, y1), (l.x0, y1)]);
            }
            !bar
        })
        .collect();
    // slanted strokes of one length and one slant, each just under the last
    let q = |v: f64| (v * 20.0).round() as i64;
    let mut order: Vec<usize> = (0..diagonals.len()).collect();
    order.sort_by(|&a, &b| {
        let (a, b) = (diagonals[a], diagonals[b]);
        (q(a.0), q(a.2), q(a.3 - a.1))
            .cmp(&(q(b.0), q(b.2), q(b.3 - b.1)))
            .then(a.1.total_cmp(&b.1))
    });
    let mut taken = vec![false; diagonals.len()];
    let mut k = 0;
    while k < order.len() {
        let first = diagonals[order[k]];
        let mut n = k + 1;
        while n < order.len() {
            let (last, d) = (diagonals[order[n - 1]], diagonals[order[n]]);
            let same = (d.0 - first.0).abs() < 0.05
                && (d.2 - first.2).abs() < 0.05
                && ((d.3 - d.1) - (first.3 - first.1)).abs() < 0.05
                && (d.1 - last.1).abs() <= last.4.max(d.4) + 0.02;
            if !same {
                break;
            }
            n += 1;
        }
        let last = diagonals[order[n - 1]];
        if n - k >= 3 && last.1 - first.1 + first.4 > 1.2 {
            let h = first.4 / 2.0;
            beams.push(vec![
                (first.0, first.1 - h),
                (first.2, first.3 - h),
                (last.2, last.3 + h),
                (last.0, last.1 + h),
            ]);
            for &i in &order[k..n] {
                taken[i] = true;
            }
        }
        k = n;
    }
    let slanted = diagonals
        .into_iter()
        .zip(taken)
        .filter(|(_, t)| !t)
        .map(|(d, _)| d)
        .collect();
    (level, slanted, beams)
}

fn bundled_h(lines: Vec<HLine>) -> Vec<HLine> {
    bundles(lines.iter().map(|l| (l.x0, l.x1, l.y, l.w)).collect())
        .into_iter()
        .map(|(x0, x1, y, w)| HLine { x0, x1, y, w })
        .collect()
}

fn bundled_v(lines: Vec<VLine>) -> Vec<VLine> {
    bundles(lines.iter().map(|l| (l.y0, l.y1, l.x, l.w)).collect())
        .into_iter()
        .map(|(y0, y1, x, w)| VLine { x, y0, y1, w })
        .collect()
}

/// The stroked lines without those that only outline a filled upright line (a stem filled and
/// then stroked with a hairline is one stem, as wide as its fill), and the filled ones.
fn with_upright_fills(stroked: Vec<VLine>, fills: Vec<VLine>) -> Vec<VLine> {
    if fills.is_empty() {
        return stroked;
    }
    let mut out: Vec<VLine> = stroked
        .into_iter()
        .filter(|v| {
            !fills.iter().any(|f| {
                v.w < f.w
                    && (v.x - f.x).abs() < f.w / 2.0 + 0.1
                    && v.y0 > f.y0 - 0.5
                    && v.y1 < f.y1 + 0.5
            })
        })
        .collect();
    out.extend(fills);
    out
}

/// How much a transform scales lengths (its area scale's square root).
fn scale_of(t: &Affine) -> f64 {
    t.determinant().abs().sqrt()
}

impl Collect {
    /// A filled straight-edged shape of box `b`: an upright line or a shape, with the line
    /// stroked round it just before (`outlined`, the same path) taken into it.
    fn filled(&mut self, mut pts: Vec<(f64, f64)>, b: Rect, outlined: Option<Outlined>) {
        let edge = outlined.filter(|o| {
            (o.bbox.x0 - b.x0).abs() < 0.05
                && (o.bbox.x1 - b.x1).abs() < 0.05
                && (o.bbox.y0 - b.y0).abs() < 0.05
                && (o.bbox.y1 - b.y1).abs() < 0.05
        });
        let mut unstroke = |o: &Outlined| {
            self.hlines.truncate(o.lines.0);
            self.vlines.truncate(o.lines.1);
            self.diagonals.truncate(o.lines.2);
        };
        match (upright_fill(&pts), edge) {
            // a stem thinner than the line round it: one line, as wide as both
            (Some(v), Some(o)) if o.w >= v.w => {
                unstroke(&o);
                self.vfills.push(VLine {
                    x: v.x,
                    y0: v.y0 - o.w / 2.0,
                    y1: v.y1 + o.w / 2.0,
                    w: v.w + o.w,
                });
            }
            (Some(v), _) => {
                self.filled_last = Some((b, self.vfills.len()));
                self.vfills.push(v);
            }
            // a beam with a line round it (not a level line drawn as a thin box)
            (None, Some(o)) if b.height() > 2.0 * o.w || b.height() > b.width() => {
                unstroke(&o);
                grown(&mut pts, o.w / 2.0);
                self.polys.push(pts);
            }
            // a level line filled with nothing round it (with a line round it, that line is
            // already its lines)
            (None, None) => match level_fill(&pts) {
                Some(l) => self.hlines.push(l),
                None => self.polys.push(pts),
            },
            (None, Some(_)) => self.polys.push(pts),
        }
    }

    /// A closed path of box `b` stroked `w` wide just after an upright line of the same box was
    /// filled (`filled_last`): the line round that stem (LilyPond's blot, drawn after the fill
    /// where some versions draw it before), taken into it as [`Collect::filled`] takes one
    /// stroked first, so it is one stem and not two. Whether it was taken.
    fn stroked_round(&mut self, b: Rect, w: f64, filled_last: Option<(Rect, usize)>) -> bool {
        let Some((_, i)) = filled_last.filter(|(f, _)| {
            (f.x0 - b.x0).abs() < 0.05
                && (f.x1 - b.x1).abs() < 0.05
                && (f.y0 - b.y0).abs() < 0.05
                && (f.y1 - b.y1).abs() < 0.05
        }) else {
            return false;
        };
        let v = &mut self.vfills[i];
        if w < v.w {
            return false;
        }
        v.y0 -= w / 2.0;
        v.y1 += w / 2.0;
        v.w += w;
        true
    }

    /// Every glyph drawn, as a music glyph or as letters, by its font.
    fn sort_glyphs(&mut self, fonts: &Fonts) {
        let mut dots: Vec<Glyph> = Vec::new();
        // (the pieces of Encore's staves, an em each: a staff's line is its pieces end to end)
        let mut encore_staff: Vec<HLine> = Vec::new();
        let lily = self.drawn.iter().any(|g| g.named.is_some());
        let lily_heads = if lily { self.named_head_size() } else { 0.0 };
        for g in std::mem::take(&mut self.drawn) {
            if let Some(named) = g.named {
                let Some(sym) = named else { continue };
                let glyph = Glyph {
                    code: sym.code,
                    x0: g.x0,
                    x1: g.x1_ink,
                    y: g.y,
                    size: g.size,
                };
                match sym.code {
                    lilypond::DOT => dots.push(glyph),
                    c if (lilypond::DIGIT..lilypond::DIGIT + 10).contains(&c) => {
                        let (code, rise) = lilypond::digit(c - lilypond::DIGIT, g.size, lily_heads);
                        self.glyphs.push(Glyph {
                            code,
                            y: g.y - rise * g.size,
                            ..glyph
                        });
                    }
                    _ => self.glyphs.push(glyph),
                }
                continue;
            }
            let Some(&c) = g.chars.first() else { continue };
            let Some(&(role, decoding)) = fonts.get(&g.font) else {
                if c == NO_UNICODE {
                    continue;
                }
                if smufl::is_music(c as u32) {
                    self.glyphs.push(Glyph {
                        code: c as u32,
                        x0: g.x0,
                        x1: g.x1_ink,
                        y: g.y,
                        size: g.size,
                    });
                } else {
                    let x1 = g.x1_adv.unwrap_or(g.x0 + 0.5 * g.size);
                    for ch in g.chars {
                        self.letters.push(Letter {
                            ch,
                            x0: g.x0,
                            x1,
                            base: g.y,
                            size: g.size,
                            run: g.run,
                        });
                    }
                }
                continue;
            };
            // a legacy music font's glyph, as SMuFL's; what the reader has no use for is dropped
            let named = match (role, decoding) {
                (Role::MScore(..), _) => Some((role, 0)),
                (_, Decoding::Shape) => shapes::by_shape(g.sig),
                _ => decoding.byte(g.code, c as u32).map(|b| (role, b)),
            };
            let Some((role, byte)) = named else {
                continue;
            };
            // Encore sets the staff, the barlines and the stems as glyphs: lines here
            if let (Role::Main(Family::Encore), Some(line)) = (role, legacy::encore_line(byte)) {
                let (x, y, em) = (g.x0, g.y, g.size);
                // (as wide as the font draws them: a barline 0.025 em, a stem 0.018)
                let upright = |x: f64, y0: f64, y1: f64, w: f64| VLine { x, y0, y1, w };
                match line {
                    legacy::EncoreLine::Staff => encore_staff.extend((0..5).map(|k| HLine {
                        x0: x,
                        x1: x + 1.011 * em,
                        y: y - 0.25 * em * k as f64,
                        w: 0.018 * em,
                    })),
                    legacy::EncoreLine::Ledger => self.hlines.push(HLine {
                        x0: x,
                        x1: x + 0.5 * em,
                        y,
                        w: 0.018 * em,
                    }),
                    legacy::EncoreLine::Bar => {
                        let at = g.x1_ink - 0.0125 * em;
                        // (its ink reaches half a line's width past the staff's outer lines)
                        self.vlines
                            .push(upright(at, y - 1.009 * em, y + 0.009 * em, 0.025 * em));
                    }
                    legacy::EncoreLine::StemUp => {
                        let at = g.x1_ink - 0.009 * em;
                        self.vlines.push(upright(at, y - 0.259 * em, y, 0.018 * em));
                    }
                    legacy::EncoreLine::StemDown => {
                        let at = g.x1_ink - 0.009 * em;
                        self.vlines.push(upright(at, y, y + 0.259 * em, 0.018 * em));
                    }
                }
                continue;
            }
            let tall = g.high > 0.4;
            let sym = match role {
                Role::MScore(f, _) => mscore::glyph(f, c as u32),
                Role::Main(f) => legacy::main_glyph(f, byte, tall),
                Role::Special => legacy::special_glyph(byte, tall),
                Role::Marks => legacy::marks_glyph(byte, tall),
                Role::Companion => legacy::companion_glyph(byte, g.high),
                Role::Unread => None,
            };
            let Some(sym) = sym else {
                if let (Role::Special, legacy::SPECIAL_CLEF_8) = (role, byte) {
                    self.eights.push(Letter {
                        ch: '8',
                        x0: g.x0,
                        x1: g.x1_ink,
                        base: g.y,
                        size: g.size,
                        run: g.run,
                    });
                }
                continue;
            };
            let em = match role {
                Role::MScore(_, em) => em * g.size,
                _ => g.size,
            };
            let glyph = Glyph {
                code: sym.code,
                x0: g.x0 + sym.shift * em,
                x1: g.x1_ink,
                y: g.y - sym.rise * em,
                size: em * sym.scale,
            };
            if sym.code == legacy::DOT_BY_PLACE || sym.code == lilypond::DOT {
                dots.push(glyph);
            } else {
                self.glyphs.push(glyph);
            }
        }
        encore_staff.sort_by(|a, b| {
            ((a.y * 20.0).round() as i64)
                .cmp(&((b.y * 20.0).round() as i64))
                .then(a.x0.total_cmp(&b.x0))
        });
        let mut joined: Vec<HLine> = Vec::new();
        for l in encore_staff {
            match joined.last_mut() {
                Some(p) if (p.y - l.y).abs() < 0.05 && l.x0 <= p.x1 + 0.5 * l.w => {
                    p.x1 = p.x1.max(l.x1)
                }
                _ => joined.push(l),
            }
        }
        self.hlines.extend(joined);
        // a dot is an augmentation dot just right of a notehead, a rest or another such dot, at
        // its height or half a space off it; else a staccato dot
        dots.sort_by(|a, b| a.x0.total_cmp(&b.x0));
        let mut apart: Vec<Glyph> = Vec::new();
        for mut d in dots {
            let sp = d.size / 4.0;
            let beside = self.glyphs.iter().any(|g| {
                (smufl::head(g.code).is_some()
                    || smufl::rest(g.code).is_some()
                    || g.code == smufl::DOT)
                    && d.x0 > g.x1 - 0.2 * sp
                    && d.x0 < g.x1 + 1.6 * sp
                    && (d.y - g.y).abs() < 0.8 * sp
            });
            d.code = match (beside, d.code) {
                (true, _) => smufl::DOT,
                // (LilyPond's staccato dot is another glyph)
                (false, lilypond::DOT) => {
                    apart.push(d);
                    continue;
                }
                (false, _) => 0xE4A2,
            };
            self.glyphs.push(d);
        }
        // LilyPond's dot beside no note: a repeat sign's where it is one of a pair, one over the
        // other a space apart; else a note's dot all the same, set further off
        for d in &apart {
            let pair = apart
                .iter()
                .any(|e| lilypond::repeat_pair((d.x0, d.y), (e.x0, e.y), d.size / 4.0));
            self.glyphs.push(Glyph {
                code: if pair { 0xE044 } else { smufl::DOT },
                ..*d
            });
        }
        if lily {
            self.clefs_with_8(false);
            self.metronome_notes();
        }
        if !self.eights.is_empty() {
            self.clefs_with_8(true);
        }
        self.clefs_with_a_digit_8();
    }

    /// LilyPond sets a metronome mark's note with the staff's own notehead (and a stem, a flag
    /// and a dot like any note's): a notehead with `=` right after it, level with it, is made
    /// the note SMuFL has for metronome marks, so that it is no note of the staff under it.
    fn metronome_notes(&mut self) {
        for k in 0..self.glyphs.len() {
            let g = self.glyphs[k];
            let Some(len) = smufl::head(g.code) else {
                continue;
            };
            let sp = g.size / 4.0;
            let marked = self.letters.iter().any(|l| {
                l.ch == '=' && l.x0 > g.x1 && l.x0 - g.x1 < 4.0 * sp && (l.base - g.y).abs() < sp
            });
            if !marked {
                continue;
            }
            // its flag: at the stem's end, up to four spaces over the head and just right of it
            let flag = self.glyphs.iter().position(|f| {
                smufl::flag(f.code).is_some()
                    && (f.x0 - g.x1).abs() < 0.5 * sp
                    && g.y - f.y > 2.0 * sp
                    && g.y - f.y < 4.5 * sp
            });
            self.glyphs[k].code = match (len.cmp(&crate::frac::Q::ONE), flag) {
                (std::cmp::Ordering::Greater, _) => 0xE1D3,
                (_, None) => 0xE1D5,
                (_, Some(f)) if smufl::flag(self.glyphs[f].code) == Some(1) => 0xE1D7,
                (_, Some(_)) => 0xE1D9,
            };
            if let Some(f) = flag {
                self.glyphs[f].code = 0;
            }
        }
        self.glyphs.retain(|g| g.code != 0);
    }

    /// The commonest size of the noteheads known by name; 0 with none.
    fn named_head_size(&self) -> f64 {
        let mut counts: HashMap<i64, usize> = HashMap::new();
        for g in &self.drawn {
            if let Some(Some(sym)) = g.named {
                if smufl::head(sym.code).is_some() {
                    *counts.entry((g.size * 4.0).round() as i64).or_default() += 1;
                }
            }
        }
        counts
            .into_iter()
            .max_by_key(|&(s, n)| (n, s))
            .map_or(0.0, |(s, _)| s as f64 / 4.0)
    }

    /// A music font's own small 8, centred under or over a clef: the clef an octave off, as
    /// capella sets a tenor's (its 8 is the digit it sets a tuplet's number with). The clef is
    /// made the one SMuFL has for it and the digit taken away. A time signature's 8 stands
    /// after the clef, not under it.
    fn clefs_with_a_digit_8(&mut self) {
        const EIGHTS: [u32; 3] = [0xE888, 0xE088, 0xED18];
        let mut taken = Vec::new();
        for d in 0..self.glyphs.len() {
            let eight = self.glyphs[d];
            if !EIGHTS.contains(&eight.code) {
                continue;
            }
            // (an 8 between a clef and the next staff's stands under the one and over the
            // other: it is the nearer one's)
            let nearest = (0..self.glyphs.len())
                .filter(|&k| {
                    let g = self.glyphs[k];
                    let sp = g.size / 4.0;
                    smufl::clef(g.code).is_some()
                        && eight.x1 - eight.x0 < g.x1 - g.x0
                        && ((eight.x0 + eight.x1) / 2.0 - (g.x0 + g.x1) / 2.0).abs() < 0.8 * sp
                        && lilypond::clef_with_8(g.code, (eight.y - g.y) / sp).is_some()
                })
                .min_by(|&a, &b| {
                    let off = |k: usize| (self.glyphs[k].y - eight.y).abs();
                    off(a).total_cmp(&off(b))
                });
            if let Some(k) = nearest {
                let g = self.glyphs[k];
                let below = (eight.y - g.y) / (g.size / 4.0);
                self.glyphs[k].code = lilypond::clef_with_8(g.code, below).unwrap_or(g.code);
                taken.push(d);
            }
        }
        for d in taken.into_iter().rev() {
            self.glyphs.remove(d);
        }
    }

    /// LilyPond sets the 8 of a clef an octave off (a tenor's treble clef) as a letter of the
    /// text font, centred under or over the clef: the clef is made the one SMuFL has for it and
    /// the letter taken away. Sibelius sets it in its Opus Special font, at the clef's size
    /// (`sibelius`: those 8s, `eights`).
    fn clefs_with_8(&mut self, sibelius: bool) {
        let letters = if sibelius {
            &mut self.eights
        } else {
            &mut self.letters
        };
        for g in self.glyphs.iter_mut() {
            if smufl::clef(g.code).is_none() {
                continue;
            }
            let sp = g.size / 4.0;
            let mid = (g.x0 + g.x1) / 2.0;
            let found = letters.iter().position(|l| {
                l.ch == '8'
                    && (sibelius || l.size < g.size)
                    && ((l.x0 + l.x1) / 2.0 - mid).abs() < 0.8 * sp
                    && lilypond::clef_with_8(g.code, (l.base - g.y) / sp).is_some()
            });
            if let Some(k) = found {
                let l = letters.remove(k);
                g.code = lilypond::clef_with_8(g.code, (l.base - g.y) / sp).unwrap_or(g.code);
            }
        }
    }

    /// What is drawn wholly off the page is not on it: a program may leave a neighbouring
    /// system's staves and notes past the page's edge (cut off by the page's box), where their
    /// lines would stand between this page's own.
    fn off_the_page_dropped(&mut self, width: f64, height: f64) {
        let on =
            |x0: f64, x1: f64, y0: f64, y1: f64| x1 > 0.0 && x0 < width && y1 > 0.0 && y0 < height;
        self.drawn
            .retain(|g| on(g.x0, g.x1_ink.max(g.x0), g.y, g.y));
        self.hlines.retain(|l| on(l.x0, l.x1, l.y, l.y));
        self.vlines.retain(|v| on(v.x, v.x, v.y0, v.y1));
        self.vfills.retain(|v| on(v.x, v.x, v.y0, v.y1));
        self.polys
            .retain(|p| p.iter().any(|&(x, y)| on(x, x, y, y)));
        self.curves.retain(|c| on(c.x0, c.x1, c.y0, c.y1));
        self.diagonals
            .retain(|d| on(d.0, d.2, d.1.min(d.3), d.1.max(d.3)));
    }

    fn into_page(mut self, width: f64) -> Page {
        // a clef, a key's or a time's sign set twice at one place (capella sets a small staff's so)
        // is one sign. A notehead set twice is two voices' on one note
        let mut seen: BTreeSet<(u32, i64, i64, i64)> = BTreeSet::new();
        let at = |v: f64| (v * 20.0).round() as i64;
        self.glyphs.retain(|g| {
            let sign = smufl::accidental(g.code).is_some()
                || smufl::clef(g.code).is_some()
                || smufl::is_time(g.code);
            !sign || seen.insert((g.code, at(g.x0), at(g.y), at(g.size)))
        });
        let stems = with_upright_fills(self.vlines.clone(), self.vfills.clone());
        let shape_heads = shape_heads_as_plain(&mut self.glyphs, &stems);
        let mut counts: HashMap<i64, usize> = HashMap::new();
        for g in self.glyphs.iter().filter(|g| smufl::head(g.code).is_some()) {
            *counts.entry(g.size.round() as i64).or_default() += 1;
        }
        let size = counts
            .into_iter()
            .max_by_key(|&(s, n)| (n, s))
            .map(|(s, _)| s as f64)
            .unwrap_or(0.0);
        // some programs draw a line twice (stroke and outline): once is enough
        let r = |v: f64| (v * 10.0).round() as i64;
        let all_vlines = bundled_v(with_upright_fills(self.vlines, self.vfills));
        let vset: BTreeSet<(i64, i64, i64, i64)> = all_vlines
            .iter()
            .map(|v| (r(v.x), r(v.y0), r(v.y1), r(v.w)))
            .collect();
        // and some draw a barline in pieces, a staff or a gap at a time: pieces that touch, on one
        // x and of one width, are one line
        let mut vlines: Vec<VLine> = Vec::new();
        for (x, y0, y1, w) in vset {
            let v = VLine {
                x: x as f64 / 10.0,
                y0: y0 as f64 / 10.0,
                y1: y1 as f64 / 10.0,
                w: w as f64 / 10.0,
            };
            let joins = vlines.iter_mut().rev().find(|p| {
                (p.x - v.x).abs() < 0.05
                    && (p.w - v.w).abs() < 0.05
                    && v.y0 <= p.y1 + 0.5
                    && v.y0 >= p.y0
            });
            match joins {
                Some(p) => p.y1 = p.y1.max(v.y1),
                None => vlines.push(v),
            }
        }
        // (lengths in points, for a page whose noteheads are their usual size: scaled with them)
        let frames = frames_of(&vlines, if size > 0.0 { size / 20.0 } else { 1.0 });
        let (hlines, diagonals, beams) = bundled_beams(self.hlines, self.diagonals);
        self.polys.extend(beams);
        // a filled shape as thin as a stem and as tall is a stem drawn as an outline (it is among
        // the upright lines too), and no beam on the stem it is
        if size > 0.0 {
            let sp = size / 4.0;
            self.polys.retain(|p| !upright_sliver(p, sp));
        }
        Page {
            frames,
            width,
            glyphs: self.glyphs,
            letters: self.letters,
            hlines,
            vlines,
            polys: self.polys,
            curves: self.curves,
            diagonals,
            dashed: self.dashed,
            kerned: None,
            size,
            pictures: self.pictures,
            shape_heads,
        }
    }
}

/// Shape-note heads (a tune book's: a triangle, a round, a square and a diamond head for fa, sol,
/// la and mi, or seven shapes) made the usual heads: a shape tells a singer the note's syllable,
/// which its place on the staff tells too, and its length is told as a usual head's is. A filled
/// one is a black head; an open one a half note's with a stem at its side, and a whole note's
/// with none. Whether any was.
fn shape_heads_as_plain(glyphs: &mut [Glyph], stems: &[VLine]) -> bool {
    let mut any = false;
    for g in glyphs
        .iter_mut()
        .filter(|g| (0xE1B0..=0xE1BF).contains(&g.code))
    {
        any = true;
        let w = g.x1 - g.x0;
        let stemmed = stems.iter().any(|v| {
            ((v.x - g.x0).abs() < 0.2 * w || (v.x - g.x1).abs() < 0.2 * w)
                && v.y0 <= g.y + 0.5 * w
                && v.y1 >= g.y - 0.5 * w
                && v.y1 - v.y0 > 1.5 * w
        });
        g.code = match (g.code % 2 == 1, stemmed) {
            (true, _) => 0xE0A4,
            (false, true) => 0xE0A3,
            (false, false) => 0xE0A2,
        };
    }
    any
}

/// Whether a filled shape is an upright sliver: at most 0.15 of a space wide and two spaces tall
/// or more.
fn upright_sliver(p: &[(f64, f64)], sp: f64) -> bool {
    let span = |k: usize| {
        let v = p.iter().map(|q| if k == 0 { q.0 } else { q.1 });
        v.clone().fold(f64::MIN, f64::max) - v.fold(f64::MAX, f64::min)
    };
    !p.is_empty() && span(0) <= 0.15 * sp && span(1) >= 2.0 * sp
}

/// Guitar chord frames: four or more thin upright lines of one length, side by side at an even
/// spacing (the strings). `u` is the page's scale: a point where its noteheads are 20 wide.
fn frames_of(vlines: &[VLine], u: f64) -> Vec<(f64, f64, f64, f64)> {
    let mut by_span: HashMap<(i64, i64), Vec<&VLine>> = HashMap::new();
    for v in vlines
        .iter()
        .filter(|v| v.w < 0.6 * u && v.y1 - v.y0 > 4.0 * u)
    {
        by_span
            .entry(((v.y0 * 2.0).round() as i64, (v.y1 * 2.0).round() as i64))
            .or_default()
            .push(v);
    }
    let mut out = Vec::new();
    for vs in by_span.values_mut() {
        vs.sort_by(|a, b| a.x.total_cmp(&b.x));
        let mut run: Vec<&VLine> = Vec::new();
        let mut flush = |run: &mut Vec<&VLine>| {
            if run.len() >= 4 {
                out.push((
                    run[0].x - u,
                    run[0].y0 - u,
                    run.last().unwrap().x + u,
                    run[0].y1 + u,
                ));
            }
            run.clear();
        };
        for v in vs.iter() {
            let even = match run.as_slice() {
                [.., a, b] => ((v.x - b.x) - (b.x - a.x)).abs() < 0.5 * u,
                [b] => v.x - b.x < 8.0 * u,
                [] => true,
            };
            if !even
                || run
                    .last()
                    .is_some_and(|b| v.x - b.x > 8.0 * u || v.x - b.x < u)
            {
                flush(&mut run);
            }
            run.push(v);
        }
        flush(&mut run);
    }
    out
}

impl Page {
    /// The width that parts a stem from a barline: a barline is drawn at least this wide, a stem
    /// thinner. A thirteenth of a staff space, or more where the page's stems (its commonest
    /// upright lines of a stem's length) are drawn that wide or wider.
    pub fn barline_width(&self, sp: f64) -> f64 {
        (0.13 * sp).max(self.stem_width(sp) + 0.05)
    }

    /// The width of the page's commonest upright line of a stem's length; 0 with none.
    pub fn stem_width(&self, sp: f64) -> f64 {
        // (as long as a stem: a barline drawn staff by staff is as tall as the staff)
        let usual = self.commonest_width(|len| len > 2.0 * sp && len < 3.9 * sp);
        if usual > 0.0 {
            return usual;
        }
        // a page of chords alone has no stem so short: its stems are the lines longer than a
        // staff is tall, and shorter than two staves
        self.commonest_width(|len| len > 4.15 * sp && len < 8.0 * sp)
    }

    /// The commonest width of the page's upright lines whose length `is_stem` says yes to.
    fn commonest_width(&self, is_stem: impl Fn(f64) -> bool) -> f64 {
        let mut counts: BTreeMap<i64, usize> = BTreeMap::new();
        for v in self.vlines.iter().filter(|v| is_stem(v.y1 - v.y0)) {
            *counts.entry((v.w * 100.0).round() as i64).or_default() += 1;
        }
        counts
            .iter()
            .max_by_key(|(w, n)| (**n, -**w))
            .map_or(0.0, |(w, _)| *w as f64 / 100.0)
    }

    /// Whether a point stands in a guitar chord frame.
    pub fn in_frame(&self, x: f64, y: f64) -> bool {
        self.frames
            .iter()
            .any(|f| f.0 <= x && x <= f.2 && f.1 <= y && y <= f.3)
    }
}

impl<'a> Device<'a> for Collect {
    fn draw_path(&mut self, path: &BezPath, props: DrawProps<'a>, mode: &DrawMode) {
        let p = props.transform * path.clone();
        let outlined = self.outlined.take();
        let filled_last = self.filled_last.take();
        match mode {
            DrawMode::Stroke(sp) => {
                let w = sp.line_width as f64 * scale_of(&props.transform);
                let closed = matches!(p.elements().last(), Some(PathEl::ClosePath));
                if closed && self.stroked_round(p.bounding_box(), w, filled_last) {
                    return;
                }
                let before = (self.hlines.len(), self.vlines.len(), self.diagonals.len());
                let straight = !p
                    .elements()
                    .iter()
                    .any(|e| matches!(e, PathEl::CurveTo(..) | PathEl::QuadTo(..)));
                if straight && matches!(p.elements().last(), Some(PathEl::ClosePath)) {
                    self.outlined = Some(Outlined {
                        bbox: p.bounding_box(),
                        w,
                        lines: before,
                    });
                }
                let mut last = Point::ZERO;
                for el in p.elements() {
                    match *el {
                        PathEl::MoveTo(a) => last = a,
                        PathEl::LineTo(b) => {
                            let a = last;
                            if (a.y - b.y).abs() < 0.5 {
                                self.hlines.push(HLine {
                                    x0: a.x.min(b.x),
                                    x1: a.x.max(b.x),
                                    y: a.y,
                                    w,
                                });
                                if !sp.dash_array.is_empty() {
                                    self.dashed.extend(self.hlines.last());
                                }
                            } else if (a.x - b.x).abs() < 0.5 {
                                self.vlines.push(VLine {
                                    x: a.x,
                                    y0: a.y.min(b.y),
                                    y1: a.y.max(b.y),
                                    w,
                                });
                            } else {
                                let (p, q) = if a.x <= b.x { (a, b) } else { (b, a) };
                                self.diagonals.push((p.x, p.y, q.x, q.y, w));
                            }
                            last = b;
                        }
                        PathEl::QuadTo(_, b) | PathEl::CurveTo(_, _, b) => last = b,
                        PathEl::ClosePath => {}
                    }
                }
            }
            DrawMode::Fill(_) | DrawMode::FillAndStroke(..) => {
                let els = p.elements();
                if els
                    .iter()
                    .any(|e| matches!(e, PathEl::CurveTo(..) | PathEl::QuadTo(..)))
                {
                    let b = p.bounding_box();
                    if b.width() < 40.0 && b.height() < 40.0 {
                        self.outlines.push(p.clone());
                    }
                    self.curves.push(Curve::of(&p));
                    return;
                }
                // a glyph's many-sided outline, small (a sharp drawn in straight lines)
                let b = p.bounding_box();
                if els.len() > 8 && b.width() < 40.0 && b.height() < 40.0 {
                    self.outlines.push(p.clone());
                }
                // each closed part its own shape: some programs fill several beams as one path
                let parts: Vec<&[PathEl]> =
                    match els.iter().skip(1).any(|e| matches!(e, PathEl::MoveTo(_))) {
                        false => vec![els],
                        true => {
                            let mut parts = Vec::new();
                            let mut from = 0;
                            for (i, e) in els.iter().enumerate().skip(1) {
                                if matches!(e, PathEl::MoveTo(_)) {
                                    parts.push(&els[from..i]);
                                    from = i;
                                }
                            }
                            parts.push(&els[from..]);
                            parts
                        }
                    };
                let whole = parts.len() == 1;
                let mut outlined = outlined;
                for part in parts {
                    let lines = part
                        .iter()
                        .filter(|e| matches!(e, PathEl::LineTo(_)))
                        .count();
                    if lines < 3 {
                        continue;
                    }
                    let mut pts = Vec::new();
                    for el in part {
                        match *el {
                            PathEl::MoveTo(a) if pts.is_empty() => pts.push((a.x, a.y)),
                            PathEl::LineTo(b) => pts.push((b.x, b.y)),
                            _ => {}
                        }
                    }
                    if let Some(clip) = self.clips.last() {
                        pts = clipped(pts, clip);
                        if pts.len() < 3 {
                            continue;
                        }
                    }
                    let b = match whole {
                        true => p.bounding_box(),
                        false => BezPath::from_vec(part.to_vec()).bounding_box(),
                    };
                    self.filled(pts, b, outlined.take());
                }
            }
            DrawMode::Invisible => {}
        }
    }

    // hayro hands a rectangular path over as a rectangle (a horizontal beam, often): it is the
    // path it stands for
    fn draw_rect(&mut self, r: &Rect, props: DrawProps<'a>, mode: &DrawMode) {
        self.draw_path(&r.to_path(0.1), props, mode);
    }

    fn push_clip_path(&mut self, clip: &ClipPath) {
        let b = clip.path.bounding_box();
        let b = self.clips.last().map_or(b, |outer| outer.intersect(b));
        self.clips.push(b);
    }
    fn push_transparency_group(&mut self, _: f32, _: Option<SoftMask<'a>>, _: BlendMode) {}

    fn draw_glyph_run(&mut self, run: &GlyphRun<'_, 'a>, props: DrawProps<'a>, _: &DrawMode) {
        self.runs += 1;
        for g in run.glyphs() {
            let t = props.transform * g.transform();
            let chars: Vec<char> = match g.as_unicode() {
                Some(BfString::Char(c)) => vec![c],
                Some(BfString::String(s)) => s.chars().collect(),
                // (no Unicode to be had: a music font's glyph may yet be known by its outline)
                None => vec![NO_UNICODE],
            };
            if chars.is_empty() {
                continue;
            }
            let o = t * Point::ZERO;
            // the glyph space is a thousandth of the font size
            let size = scale_of(&t) * 1000.0;
            let mut sig = 0;
            let mut named = None;
            let (font, advance, ink) = match &**g {
                PdfGlyph::Outline(og) => {
                    if !self.named.is_empty() {
                        named = self.named.get(&og.identifier().cache_key()).copied();
                    }
                    // (a Type 1 font has no data to be had, so no name, but is known by its
                    // content as any other: two fonts of one size are two)
                    let font = og.font_key();
                    if let Some(d) = og.font_data() {
                        self.font_names
                            .entry(font)
                            .or_insert_with(|| d.postscript_name.unwrap_or_default());
                    }
                    let outline = og.outline();
                    sig = signature(&outline);
                    (
                        font,
                        og.advance_width().map(f64::from),
                        Some(outline.bounding_box()),
                    )
                }
                PdfGlyph::Type3(t3) => (TYPE3, t3.advance_width().map(f64::from), None),
            };
            let x1_adv = advance.map(|a| (t * Point::new(a, 0.0)).x);
            let x1_ink = match ink {
                Some(b) => (t * Point::new(b.x1, 0.0)).x,
                None => x1_adv.unwrap_or(o.x),
            };
            self.drawn.push(Drawn {
                font,
                code: g.char_code(),
                chars,
                x0: o.x,
                x1_ink,
                x1_adv,
                y: o.y,
                size,
                run: self.runs,
                high: ink.map_or(0.0, |b| b.height() / 1000.0),
                sig,
                named,
            });
        }
    }

    fn draw_image(&mut self, image: Image<'a, '_>, props: ImageDrawProps<'a>) {
        let t = props.transform;
        let mut got = None;
        match image {
            // a mask painted in the fill colour: inked where it lets the paint through
            Image::Stencil(s) => s.with_stencil(
                |m, _| {
                    let (w, h) = (m.width as usize, m.height as usize);
                    got = Picture::of(t, w, h, |i| m.data.get(i).is_some_and(|&v| v > 127));
                },
                None,
            ),
            // a picture: inked where it is dark, and not see-through
            Image::Raster(r) => r.with_rgba(
                |img, alpha| {
                    let (w, h) = (img.width() as usize, img.height() as usize);
                    let opaque = |i: usize| match &alpha {
                        Some(a) => a.data.get(i).is_some_and(|&v| v > 127),
                        None => true,
                    };
                    let dark = |i: usize| match &img {
                        ImageData::Rgb(d) => d
                            .data
                            .get(3 * i..3 * i + 3)
                            .is_some_and(|p| (p[0] as u32 + p[1] as u32 + p[2] as u32) < 3 * 128),
                        ImageData::Luma(d) => d.data.get(i).is_some_and(|&v| v < 128),
                    };
                    got = Picture::of(t, w, h, |i| opaque(i) && dark(i));
                },
                None,
            ),
        }
        self.pictures.extend(got);
    }
    fn pop_clip(&mut self) {
        self.clips.pop();
    }
    fn pop_transparency_group(&mut self) {}
}

/// How far a staff's gaps may differ and its lines still be evenly set: a tenth of a gap, and
/// 0.35 for a small staff's (a rehearsal piano's under a choir, its lines three apart), whose
/// heights are known to a tenth each.
fn even(gap: f64) -> f64 {
    (0.1 * gap).max(0.35)
}

/// Whether five rows of long lines start and end together, as a staff's lines do: the lines
/// drawn after held syllables under a voice's staff, one a verse and evenly set, are long too,
/// but each ends where its syllable does (and with the staff's top line under them made five).
fn same_ends(run: &[(f64, Vec<(f64, f64)>)], gap: f64) -> bool {
    let ends = |xs: &Vec<(f64, f64)>| {
        (
            xs.iter().map(|x| x.0).fold(f64::MAX, f64::min),
            xs.iter().map(|x| x.1).fold(f64::MIN, f64::max),
        )
    };
    let (l0, r0) = ends(&run[0].1);
    run.iter().all(|(_, xs)| {
        let (l, r) = ends(xs);
        (l - l0).abs() < gap && (r - r0).abs() < gap
    })
}

impl Page {
    /// A staff's ends with the short pieces of its lines that go on from them: a program may
    /// draw a staff's last bar (or its first) as lines of its own, too short to be found as a
    /// staff's. Taken only where all five lines go on from the same place.
    fn with_short_pieces(&self, ys: &[f64; 5], left: f64, right: f64, gap: f64) -> (f64, f64) {
        let pieces: Vec<Vec<&HLine>> = ys
            .iter()
            .map(|&y| {
                self.hlines
                    .iter()
                    .filter(|l| (l.y - y).abs() < 0.15 * gap && l.x1 - l.x0 > gap)
                    .collect()
            })
            .collect();
        let (mut left, mut right) = (left, right);
        loop {
            // each line's piece that starts at the end and goes on past it
            let on: Vec<f64> = pieces
                .iter()
                .filter_map(|row| {
                    row.iter()
                        .filter(|l| (l.x0 - right).abs() < 0.5 * gap && l.x1 > right + 0.5 * gap)
                        .map(|l| l.x1)
                        .reduce(f64::max)
                })
                .collect();
            if on.len() < 5 {
                break;
            }
            right = on.into_iter().fold(f64::MAX, f64::min);
        }
        loop {
            let on: Vec<f64> = pieces
                .iter()
                .filter_map(|row| {
                    row.iter()
                        .filter(|l| (l.x1 - left).abs() < 0.5 * gap && l.x0 < left - 0.5 * gap)
                        .map(|l| l.x0)
                        .reduce(f64::min)
                })
                .collect();
            if on.len() < 5 {
                break;
            }
            left = on.into_iter().fold(f64::MIN, f64::max);
        }
        (left, right)
    }

    /// Five-line staves, top to bottom.
    pub fn staves(&self) -> Vec<Staff> {
        self.staves_and_tablatures().0
    }

    /// The staves of six lines (a lute's or a guitar's tablature: its lines are strings, and
    /// what stands on them frets, not notes), each its top and bottom line, top to bottom.
    pub fn tablatures(&self) -> Vec<(f64, f64)> {
        self.staves_and_tablatures().1
    }

    fn staves_and_tablatures(&self) -> (Vec<Staff>, Vec<(f64, f64)>) {
        let mut rows: Vec<(f64, Vec<(f64, f64)>)> = Vec::new();
        let mut long: Vec<&HLine> = self
            .hlines
            .iter()
            .filter(|l| l.x1 - l.x0 > 0.07 * self.width)
            .collect();
        long.sort_by(|a, b| a.y.total_cmp(&b.y));
        for l in long {
            let y = (l.y * 10.0).round() / 10.0;
            // one height for a line drawn in pieces
            match rows.last_mut() {
                Some((ry, xs)) if y - *ry < 0.0002 * self.width => xs.push((l.x0, l.x1)),
                _ => rows.push((y, vec![(l.x0, l.x1)])),
            }
        }
        // the staves across the page first, from its long rows alone: a short staff set beside
        // one (an incipit, the source's clef and first notes before the first system) has its
        // lines at heights of their own, between the staff's, and with them in the rows no five
        // are evenly spaced. Then the rest as they come (a short last system), but none that
        // stands at the height of a staff already found: that is the short staff beside it
        let extent = |xs: &[(f64, f64)]| {
            xs.iter().map(|x| x.1).fold(f64::MIN, f64::max)
                - xs.iter().map(|x| x.0).fold(f64::MAX, f64::min)
        };
        let longest = rows.iter().map(|r| extent(&r.1)).fold(0.0, f64::max);
        let (long_rows, short_rows): (Vec<_>, Vec<_>) = rows
            .into_iter()
            .partition(|r| extent(&r.1) >= 0.5 * longest);
        let (mut out, mut tabs) = self.staves_of_rows(&long_rows);
        let mut left_over = Vec::new();
        let mut used = vec![false; long_rows.len()];
        // (the long rows no staff took go on with the short ones)
        for (k, r) in long_rows.iter().enumerate() {
            used[k] = out.iter().any(|st| st.lines.contains(&r.0))
                || tabs.iter().any(|t| t.0 <= r.0 && r.0 <= t.1);
        }
        left_over.extend(
            long_rows
                .iter()
                .zip(&used)
                .filter(|(_, u)| !**u)
                .map(|(r, _)| r.clone()),
        );
        left_over.extend(short_rows);
        left_over.sort_by(|a, b| a.0.total_cmp(&b.0));
        let (more, more_tabs) = self.staves_of_rows(&left_over);
        let beside = |top: f64, bottom: f64| {
            out.iter()
                .map(|o: &Staff| (o.top(), o.bottom()))
                .chain(tabs.iter().cloned())
                .any(|o| top <= o.1 && o.0 <= bottom)
        };
        let more: Vec<Staff> = more
            .into_iter()
            .filter(|st| !beside(st.top(), st.bottom()))
            .collect();
        let more_tabs: Vec<(f64, f64)> = more_tabs
            .into_iter()
            .filter(|t| !beside(t.0, t.1))
            .collect();
        out.extend(more);
        tabs.extend(more_tabs);
        out.sort_by(|a, b| a.top().total_cmp(&b.top()));
        tabs.sort_by(|a, b| a.0.total_cmp(&b.0));
        (out, tabs)
    }

    /// The five-line staves among rows of long lines (each a height and its pieces' ends), and
    /// the six-line ones (tablature), which are no staves of notes.
    #[allow(clippy::type_complexity)]
    fn staves_of_rows(&self, rows: &[(f64, Vec<(f64, f64)>)]) -> (Vec<Staff>, Vec<(f64, f64)>) {
        let mut out = Vec::new();
        let mut tabs = Vec::new();
        let mut i = 0;
        while i + 5 <= rows.len() {
            let run = &rows[i..i + 5];
            // six lines evenly set, ending together: a tablature
            if let Some(six) = rows.get(i..i + 6) {
                let gaps: Vec<f64> = (0..5).map(|j| six[j + 1].0 - six[j].0).collect();
                let lo = gaps.iter().cloned().fold(f64::MAX, f64::min);
                let hi = gaps.iter().cloned().fold(f64::MIN, f64::max);
                if lo > 0.0 && lo < 0.03 * self.width && hi - lo < even(lo) && same_ends(six, lo) {
                    tabs.push((six[0].0, six[5].0));
                    i += 6;
                    continue;
                }
            }
            let gaps: Vec<f64> = (0..4).map(|j| run[j + 1].0 - run[j].0).collect();
            let lo = gaps.iter().cloned().fold(f64::MAX, f64::min);
            let hi = gaps.iter().cloned().fold(f64::MIN, f64::max);
            if lo > 0.0 && lo < 0.03 * self.width && hi - lo < even(lo) && same_ends(run, lo) {
                let xs = run.iter().flat_map(|(_, xs)| xs.iter());
                let left = xs.clone().map(|x| x.0).fold(f64::MAX, f64::min);
                let right = xs.map(|x| x.1).fold(f64::MIN, f64::max);
                let ys = [run[0].0, run[1].0, run[2].0, run[3].0, run[4].0];
                let (left, right) = self.with_short_pieces(&ys, left, right, lo);
                // the top line's pieces, short ones too (a line drawn bar by bar has short bars)
                let mut top: Vec<(f64, f64)> = self
                    .hlines
                    .iter()
                    .filter(|l| (l.y - run[0].0).abs() < 0.15 * lo && l.x1 - l.x0 > 1.0 * lo)
                    .map(|l| (l.x0, l.x1))
                    .collect();
                top.sort_by(|a, b| a.0.total_cmp(&b.0));
                let mut breaks = Vec::new();
                let mut reach = f64::MIN;
                for (x0, x1) in top {
                    if reach > f64::MIN && x0 - reach > 2.0 * lo {
                        breaks.push((reach, x0));
                    }
                    reach = reach.max(x1);
                }
                out.push(Staff {
                    lines: [run[0].0, run[1].0, run[2].0, run[3].0, run[4].0],
                    left,
                    right,
                    breaks,
                });
                i += 5;
            } else {
                i += 1;
            }
        }
        (out, tabs)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_curve_keeps_the_heights_of_its_two_ends() {
        // a crescent that arches upwards, its left end at 20 and its right at 18
        let mut p = BezPath::new();
        p.move_to((10.0, 20.0));
        p.curve_to((14.0, 16.0), (26.0, 14.0), (30.0, 18.0));
        p.curve_to((26.0, 15.0), (14.0, 17.0), (10.0, 20.0));
        p.close_path();
        let c = Curve::of(&p);
        assert!((c.x0 - 10.0).abs() < 1e-9 && (c.x1 - 30.0).abs() < 1e-9);
        assert_eq!((c.ya, c.yb), (20.0, 18.0));
        // its ends stand lower than the middle of its box, and 2 apart
        assert!(c.over());
        assert!(!c.level(1.0));
        // one that hangs from level ends
        let mut p = BezPath::new();
        p.move_to((10.0, 20.0));
        p.curve_to((14.0, 24.0), (26.0, 24.0), (30.0, 20.0));
        p.curve_to((26.0, 25.0), (14.0, 25.0), (10.0, 20.0));
        let c = Curve::of(&p);
        assert_eq!((c.ya, c.yb), (20.0, 20.0));
        assert!(!c.over());
        assert!(c.level(1.0));
    }

    /// The part of one font that sets `heads` of a notehead character and `letters` of a tall one.
    fn role_of(name: Option<&str>, head: char, heads: usize, letters: usize) -> Option<Role> {
        const KEY: u128 = 1 << 40;
        let glyph = |c: char, high: f64| Drawn {
            font: KEY,
            code: 1,
            chars: vec![c],
            x0: 0.0,
            x1_ink: 1.0,
            x1_adv: None,
            y: 0.0,
            size: 1.0,
            run: 0,
            high,
            sig: 0,
            named: None,
        };
        let mut d = Collect::default();
        d.drawn.extend((0..heads).map(|_| glyph(head, 0.2)));
        d.drawn.extend((0..letters).map(|_| glyph('k', 0.7)));
        if let Some(n) = name {
            d.font_names.insert(KEY, n.to_string());
        }
        font_roles(std::iter::once(&d)).get(&KEY).map(|r| r.0)
    }

    #[test]
    fn two_type_1_fonts_of_one_size_are_two_fonts() {
        // the same letter 20 large in two of the PDF standard's Type 1 fonts
        let objects = [
            "<</Type/Catalog/Pages 2 0 R>>",
            "<</Type/Pages/Kids[3 0 R]/Count 1>>",
            "<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R\
             /Resources<</Font<</A 5 0 R/B 6 0 R>>>>>>",
            "<</Length 56>>stream\n\
             BT /A 20 Tf 20 100 Td (H) Tj /B 20 Tf 40 0 Td (H) Tj ET \nendstream",
            "<</Type/Font/Subtype/Type1/BaseFont/Times-Roman>>",
            "<</Type/Font/Subtype/Type1/BaseFont/Courier>>",
        ];
        let mut pdf = "%PDF-1.4\n".to_string();
        let mut table = "0000000000 65535 f \n".to_string();
        for (i, o) in objects.iter().enumerate() {
            table += &format!("{:010} 00000 n \n", pdf.len());
            pdf += &format!("{} 0 obj\n{o}\nendobj\n", i + 1);
        }
        let at = pdf.len();
        pdf += &format!("xref\n0 7\n{table}trailer<</Size 7/Root 1 0 R>>\nstartxref\n{at}\n%%EOF");
        let taken = fonts_as_taken(pdf.as_bytes()).unwrap();
        let fonts: BTreeSet<&str> = taken.lines().filter_map(|l| l.split('\t').next()).collect();
        assert_eq!(fonts.len(), 2, "{taken}");
    }

    #[test]
    fn a_noteworthy_font_with_no_name_is_known_by_its_noteheads() {
        let noteworthy = Some(Role::Main(Family::NoteWorthy));
        assert_eq!(role_of(None, 'k', 8, 0), noteworthy);
        assert_eq!(role_of(Some("TTC9o00"), 'k', 8, 56), noteworthy);
        // too few noteheads, or too few among its glyphs
        assert_eq!(role_of(None, 'k', 7, 0), None);
        assert_eq!(role_of(None, 'k', 8, 57), None);
        // the letters of a font of words stand too high for noteheads
        assert_eq!(role_of(None, 'k', 0, 100), None);
        // Sonata's black notehead, with no name and with one
        assert_eq!(role_of(None, '\u{f0cf}', 8, 0), Some(Role::Main(Family::Either)));
        assert_eq!(role_of(Some("Maestro"), '\u{f0cf}', 8, 0), Some(Role::Main(Family::Maestro)));
        // capella's
        assert_eq!(role_of(None, '\u{f0e5}', 8, 0), Some(Role::Main(Family::Capella)));
    }

    #[test]
    fn a_small_staff_s_lines_known_to_a_tenth_are_a_staff() {
        // a rehearsal piano's staff: its lines 3.12, 3.24, 3.0 and 3.24 apart as drawn
        let ys = [330.96, 334.08, 337.32, 340.32, 343.56];
        let pg = Page {
            width: 595.0,
            hlines: ys
                .iter()
                .map(|&y| HLine {
                    x0: 88.6,
                    x1: 552.6,
                    y,
                    w: 0.24,
                })
                .collect(),
            ..Page::default()
        };
        assert_eq!(pg.staves().len(), 1);
    }

    #[test]
    fn six_lines_evenly_set_are_a_tablature_and_no_staff() {
        // a staff of five lines, and under it a lute's six strings
        let line = |y: f64| HLine {
            x0: 70.0,
            x1: 500.0,
            y,
            w: 0.5,
        };
        let mut hlines: Vec<HLine> = (0..5).map(|k| line(100.0 + 6.0 * k as f64)).collect();
        hlines.extend((0..6).map(|k| line(200.0 + 7.0 * k as f64)));
        let pg = Page {
            width: 600.0,
            hlines,
            ..Page::default()
        };
        let staves = pg.staves();
        assert_eq!(staves.len(), 1);
        assert_eq!(staves[0].top(), 100.0);
        assert_eq!(pg.tablatures(), vec![(200.0, 235.0)]);
    }

    #[test]
    fn lines_after_held_syllables_over_a_staff_are_no_staff_with_its_top_line() {
        // four verses' lines after a held syllable, a staff's space apart, end where the
        // syllables do; the piano's staff under them starts a space under the last
        let line = |x0: f64, x1: f64, y: f64| HLine { x0, x1, y, w: 0.5 };
        let mut hlines = vec![
            line(300.0, 380.0, 100.0),
            line(310.0, 370.0, 109.0),
            line(305.0, 390.0, 118.0),
            line(300.0, 350.0, 127.0),
        ];
        for k in 0..5 {
            hlines.push(line(70.0, 500.0, 136.0 + 9.0 * k as f64));
        }
        let pg = Page {
            width: 600.0,
            hlines,
            ..Page::default()
        };
        let staves = pg.staves();
        assert_eq!(staves.len(), 1);
        assert_eq!(staves[0].top(), 136.0);
        assert_eq!(staves[0].bottom(), 172.0);
    }

    #[test]
    fn a_staff_s_last_bar_drawn_as_short_lines_of_its_own_is_the_staff_s() {
        // each line from 70 to 500, and on from 500 to 530 (a bar too short to be found alone)
        let mut hlines = Vec::new();
        for k in 0..5 {
            let y = 100.0 + 5.0 * k as f64;
            hlines.push(HLine {
                x0: 70.0,
                x1: 500.0,
                y,
                w: 0.5,
            });
            hlines.push(HLine {
                x0: 500.0,
                x1: 530.0,
                y,
                w: 0.5,
            });
        }
        // a ledger line level with nothing of the staff's, and a short line on one line only
        hlines.push(HLine {
            x0: 530.0,
            x1: 540.0,
            y: 100.0,
            w: 0.5,
        });
        let pg = Page {
            width: 600.0,
            hlines,
            ..Page::default()
        };
        let staves = pg.staves();
        assert_eq!(staves.len(), 1);
        assert_eq!((staves[0].left, staves[0].right), (70.0, 530.0));
        assert!(staves[0].breaks.is_empty());
    }

    #[test]
    fn a_staff_s_lines_stopped_and_started_again_are_a_break() {
        // a coda set apart on the line: each line drawn from 70 to 150, and again from 170
        let mut hlines = Vec::new();
        for k in 0..5 {
            let y = 100.0 + 3.4 * k as f64;
            hlines.push(HLine {
                x0: 70.0,
                x1: 150.0,
                y,
                w: 0.5,
            });
            hlines.push(HLine {
                x0: 170.0,
                x1: 570.0,
                y,
                w: 0.5,
            });
        }
        let pg = Page {
            width: 600.0,
            hlines,
            ..Page::default()
        };
        let st = pg.staves();
        assert_eq!(st.len(), 1);
        assert_eq!((st[0].left, st[0].right), (70.0, 570.0));
        assert_eq!(st[0].breaks, vec![(150.0, 170.0)]);
    }

    #[test]
    fn a_page_of_chords_alone_has_its_stems_width_from_their_long_stems() {
        // stems 0.7 wide and 26 long (a chord of three and its stem), barlines 0.8 wide and
        // as tall as the staff: no line is of a single note's stem's length
        let line = |x: f64, y0: f64, y1: f64, w: f64| VLine { x, y0, y1, w };
        let mut vlines: Vec<VLine> = (0..6)
            .map(|k| line(80.0 + 16.0 * k as f64, 118.0, 144.0, 0.7))
            .collect();
        vlines.extend((0..3).map(|k| line(160.0 + 100.0 * k as f64, 113.0, 133.0, 0.8)));
        let pg = Page {
            vlines,
            ..Page::default()
        };
        assert_eq!(pg.stem_width(5.0), 0.7);
        assert!((pg.barline_width(5.0) - 0.75).abs() < 1e-9);
        // with a stem of the usual length on the page, that is the width
        let mut pg = pg;
        pg.vlines.push(line(300.0, 120.0, 137.0, 0.5));
        assert_eq!(pg.stem_width(5.0), 0.5);
    }

    #[test]
    fn what_is_drawn_off_the_page_is_not_on_it() {
        // a staff's line on the page, and one of a system left past its left edge
        let line = |x0: f64, x1: f64, y: f64| HLine { x0, x1, y, w: 0.4 };
        let mut dev = Collect {
            hlines: vec![line(67.0, 567.0, 151.0), line(-127.5, -29.1, 152.9)],
            vlines: vec![
                VLine {
                    x: 100.0,
                    y0: 10.0,
                    y1: 30.0,
                    w: 0.5,
                },
                VLine {
                    x: -40.0,
                    y0: 10.0,
                    y1: 30.0,
                    w: 0.5,
                },
                VLine {
                    x: 100.0,
                    y0: 800.0,
                    y1: 830.0,
                    w: 0.5,
                },
            ],
            ..Collect::default()
        };
        let mut on = drawn(7, 0xCF, 0.26);
        (on.x0, on.x1_ink, on.y) = (100.0, 106.0, 150.0);
        let mut off = drawn(7, 0xCF, 0.26);
        (off.x0, off.x1_ink, off.y) = (-60.0, -54.0, 150.0);
        dev.drawn.extend([on, off]);
        dev.off_the_page_dropped(595.0, 792.0);
        assert_eq!(dev.hlines, vec![line(67.0, 567.0, 151.0)]);
        assert_eq!(dev.vlines.len(), 1);
        assert_eq!(dev.drawn.len(), 1);
    }

    #[test]
    fn a_shape_stroked_round_and_then_filled_is_one_shape() {
        let h = |x0: f64, x1: f64, y: f64| HLine { x0, x1, y, w: 0.4 };
        let v = |x: f64, y0: f64, y1: f64| VLine { x, y0, y1, w: 0.4 };
        // LilyPond's stem: a box 0.25 wide and 15 tall, stroked 0.4 wide and then filled
        let mut dev = Collect {
            hlines: vec![
                h(71.0, 583.0, 111.4),
                h(113.25, 113.5, 115.0),
                h(113.25, 113.5, 130.0),
            ],
            vlines: vec![v(113.25, 115.0, 130.0), v(113.5, 115.0, 130.0)],
            ..Collect::default()
        };
        let stem = Rect::new(113.25, 115.0, 113.5, 130.0);
        let round = Some(Outlined {
            bbox: stem,
            w: 0.4,
            lines: (1, 0, 0),
        });
        let corners = |r: Rect| vec![(r.x0, r.y1), (r.x1, r.y1), (r.x1, r.y0), (r.x0, r.y0)];
        dev.filled(corners(stem), stem, round);
        // the staff's line is kept, the stem's own edge is gone, and the stem is 0.65 wide
        assert_eq!(dev.hlines, vec![h(71.0, 583.0, 111.4)]);
        assert!(dev.vlines.is_empty());
        assert_eq!(dev.vfills.len(), 1);
        assert!((dev.vfills[0].w - 0.65).abs() < 1e-9 && (dev.vfills[0].x - 113.375).abs() < 1e-9);
        // its beam: a level box 69 long and 2 thick, whose edge would be a long line in the staff
        let beam = Rect::new(147.7, 130.4, 216.4, 132.4);
        dev.hlines
            .extend([h(147.7, 216.4, 130.4), h(147.7, 216.4, 132.4)]);
        let round = Some(Outlined {
            bbox: beam,
            w: 0.4,
            lines: (1, 0, 0),
        });
        dev.filled(corners(beam), beam, round);
        assert_eq!(dev.hlines.len(), 1);
        let ys: Vec<f64> = dev.polys[0].iter().map(|q| q.1).collect();
        assert!((ys.iter().cloned().fold(f64::MAX, f64::min) - 130.2).abs() < 1e-9);
        assert!((ys.iter().cloned().fold(f64::MIN, f64::max) - 132.6).abs() < 1e-9);
        // a staff's line drawn as a thin box with a line round it stays the lines it was, and a
        // shape with nothing stroked round it (or another path) is itself
        let line = Rect::new(70.0, 100.0, 500.0, 100.3);
        dev.hlines
            .extend([h(70.0, 500.0, 100.0), h(70.0, 500.0, 100.3)]);
        let round = Some(Outlined {
            bbox: line,
            w: 0.2,
            lines: (1, 0, 0),
        });
        dev.filled(corners(line), line, round);
        assert_eq!(dev.hlines.len(), 3);
        dev.filled(corners(beam), beam, round);
        assert_eq!(dev.hlines.len(), 3);
        assert_eq!(dev.polys[2], corners(beam));
    }

    #[test]
    fn a_thick_bundle_of_strokes_is_a_beam_level_or_slanted() {
        // a level beam as eight strokes 0.24 wide and 0.24 apart; a slanted one; a staff's line
        // (two strokes) stays a line; a line stroked 1.9 wide in one piece stays a line
        let h = |x0: f64, x1: f64, y: f64, w: f64| HLine { x0, x1, y, w };
        let mut hlines: Vec<HLine> = (0..8)
            .map(|k| h(190.1, 208.8, 243.6 + 0.24 * k as f64, 0.24))
            .collect();
        hlines.extend([h(44.9, 567.2, 292.16, 0.24), h(44.9, 567.2, 292.40, 0.24)]);
        hlines.push(h(300.0, 340.0, 500.0, 1.9));
        let slants: Vec<Slant> = (0..8)
            .map(|k| {
                (
                    194.0,
                    76.9 + 0.24 * k as f64,
                    212.7,
                    75.0 + 0.24 * k as f64,
                    0.24,
                )
            })
            .chain([(400.0, 90.0, 430.0, 80.0, 0.5)])
            .collect();
        let (level, slanted, beams) = bundled_beams(hlines, slants);
        assert_eq!(level.len(), 2);
        assert!(level.iter().any(|l| (l.w - 0.48).abs() < 1e-9));
        assert!(level.iter().any(|l| l.w == 1.9));
        assert_eq!(slanted, vec![(400.0, 90.0, 430.0, 80.0, 0.5)]);
        assert_eq!(beams.len(), 2);
        assert!(beams.iter().all(|b| b.len() == 4));
    }

    #[test]
    fn a_stem_drawn_as_an_outline_is_no_beam() {
        // a stem 0.5 wide and 14.4 tall where a space is 4.3; a beam's end is wider than tall
        let stem = [
            (313.2, 120.6),
            (313.7, 120.6),
            (313.7, 135.0),
            (313.2, 135.0),
        ];
        let beam = [
            (300.0, 120.0),
            (320.0, 118.0),
            (320.0, 120.2),
            (300.0, 122.2),
        ];
        assert!(upright_sliver(&stem, 4.3));
        assert!(!upright_sliver(&beam, 4.3));
        assert!(!upright_sliver(&[], 4.3));
    }

    #[test]
    fn shape_note_heads_are_the_usual_heads() {
        let g = |code: u32, x0: f64| Glyph {
            code,
            x0,
            x1: x0 + 6.0,
            y: 100.0,
            size: 20.0,
        };
        // a filled triangle, an open square with a stem at its right, an open round with none,
        // and a usual black head
        let mut glyphs = vec![
            g(0xE1B5, 10.0),
            g(0xE1B2, 30.0),
            g(0xE1B0, 50.0),
            g(0xE0A4, 70.0),
        ];
        let stems = [VLine {
            x: 35.8,
            y0: 80.0,
            y1: 100.0,
            w: 0.5,
        }];
        assert!(shape_heads_as_plain(&mut glyphs, &stems));
        let codes: Vec<u32> = glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE0A4, 0xE0A3, 0xE0A2, 0xE0A4]);
        assert!(!shape_heads_as_plain(&mut glyphs, &stems));
    }

    #[test]
    fn a_line_drawn_as_a_bundle_of_hairlines_is_one_line() {
        // a staff's line as a PostScript driver prints it: eight strokes 0.06 wide, 0.06 apart;
        // the staff's next line 4.7 under it is another; a short line at the same height is not
        // of the bundle
        let h = |x0: f64, x1: f64, y: f64| HLine { x0, x1, y, w: 0.06 };
        let mut lines: Vec<HLine> = (0..8)
            .map(|k| h(45.1, 546.8, 456.0 + 0.06 * k as f64))
            .collect();
        lines.extend((0..8).map(|k| h(45.1, 546.8, 461.1 + 0.06 * k as f64)));
        lines.push(h(100.0, 110.0, 456.2));
        let got = bundled_h(lines);
        assert_eq!(got.len(), 3);
        let top = got.iter().find(|l| l.x1 > 500.0 && l.y < 458.0).unwrap();
        assert!((top.y - 456.21).abs() < 1e-9 && (top.w - 0.48).abs() < 1e-9);
        // two lines of all but one length, far apart, are two (stems of two chords alike)
        let v = |x: f64, y0: f64| VLine {
            x,
            y0,
            y1: 40.0,
            w: 0.5,
        };
        assert_eq!(bundled_v(vec![v(300.0, 10.02), v(100.0, 10.03)]).len(), 2);
        // lines apart stay apart, and a line alone is as it was
        let apart = vec![h(0.0, 100.0, 10.0), h(0.0, 100.0, 14.0)];
        assert_eq!(bundled_h(apart.clone()).len(), 2);
        assert_eq!(bundled_h(vec![apart[0]]), vec![apart[0]]);
    }

    #[test]
    fn a_staff_line_filled_as_a_thin_box_is_a_line() {
        // a MuseScore 3 export (Qt's PDF writer): each of a staff's lines a box 0.41 deep, filled
        let mut dev = Collect::default();
        let line = Rect::new(71.43, 86.16, 538.31, 86.57);
        let corners = |r: Rect| {
            vec![
                (r.x0, r.y0),
                (r.x1, r.y0),
                (r.x1, r.y1),
                (r.x0, r.y1),
                (r.x0, r.y0),
            ]
        };
        dev.filled(corners(line), line, None);
        assert_eq!(dev.hlines.len(), 1);
        assert!(
            (dev.hlines[0].y - 86.365).abs() < 1e-9
                && dev.hlines[0].x0 == 71.43
                && dev.hlines[0].x1 == 538.31
        );
        assert!(dev.polys.is_empty());
        // a beam, level but thicker, stays a shape
        let beam = Rect::new(147.7, 130.4, 216.4, 132.4);
        dev.filled(corners(beam), beam, None);
        assert_eq!(dev.hlines.len(), 1);
        assert_eq!(dev.polys.len(), 1);
    }

    #[test]
    fn a_stem_filled_and_then_stroked_round_is_one_stem() {
        // LilyPond 2.11's stem (Mutopia's Invention 8): `re f`, then the same box `re S` 0.4 wide
        let mut dev = Collect::default();
        let stem = Rect::new(147.564, 113.352, 147.813, 133.488);
        let corners = |r: Rect| vec![(r.x0, r.y1), (r.x1, r.y1), (r.x1, r.y0), (r.x0, r.y0)];
        dev.filled(corners(stem), stem, None);
        let last = dev.filled_last.take();
        assert!(dev.stroked_round(stem, 0.4, last));
        assert_eq!(dev.vfills.len(), 1);
        assert!(dev.vlines.is_empty());
        let v = &dev.vfills[0];
        assert!(
            (v.w - 0.649).abs() < 1e-9
                && (v.y0 - 113.152).abs() < 1e-9
                && (v.y1 - 133.688).abs() < 1e-9
        );
        // another box stroked, or a stroke with nothing filled just before, is a line of its own
        dev.filled(corners(stem), stem, None);
        let last = dev.filled_last.take();
        assert!(!dev.stroked_round(Rect::new(160.0, 113.352, 160.25, 133.488), 0.4, last));
        assert!(!dev.stroked_round(stem, 0.4, None));
        // a hairline round a wider fill leaves the fill as it was
        let last = Some((stem, 1));
        assert!(!dev.stroked_round(stem, 0.1, last));
        assert!((dev.vfills[1].w - 0.249).abs() < 1e-9);
    }

    fn named(code: u32, x0: f64, y: f64, size: f64) -> Drawn {
        let mut g = drawn(80, 0, 0.26);
        (g.x0, g.x1_ink, g.y, g.size) = (x0, x0 + 0.33 * size, y, size);
        g.named = Some(Some(legacy::Sym {
            code,
            scale: 1.0,
            rise: 0.0,
            shift: 0.0,
        }));
        g
    }

    fn letter(ch: char, x0: f64, base: f64, size: f64) -> Drawn {
        let mut g = drawn(44, 0, 0.5);
        (g.chars, g.x0, g.y, g.size) = (vec![ch], x0, base, size);
        g.x1_adv = Some(x0 + 0.5 * size);
        g
    }

    #[test]
    fn glyphs_known_by_their_names_are_read_as_smufl_s() {
        let mut dev = Collect::default();
        // twelve noteheads 20 large; a time signature's 3 on the middle line and an 8 on the
        // bottom one (the staff from 100 to 120); a fingering's 3, small; a brace (nothing)
        dev.drawn
            .extend((0..12).map(|k| named(0xE0A4, 100.0 + 20.0 * k as f64, 110.0, 20.0)));
        dev.drawn
            .push(named(lilypond::DIGIT + 3, 80.0, 110.0, 20.0));
        dev.drawn
            .push(named(lilypond::DIGIT + 8, 80.0, 120.0, 20.0));
        dev.drawn
            .push(named(lilypond::DIGIT + 3, 140.0, 95.0, 11.0));
        let mut brace = named(0, 60.0, 110.0, 20.0);
        brace.named = Some(None);
        dev.drawn.push(brace);
        // a dot beside the first notehead, a repeat sign's pair by the barline, and a dot set
        // well off its note
        dev.drawn.push(named(lilypond::DOT, 109.0, 107.5, 20.0));
        dev.drawn.push(named(lilypond::DOT, 390.0, 107.5, 20.0));
        dev.drawn.push(named(lilypond::DOT, 390.0, 112.5, 20.0));
        dev.drawn.push(named(lilypond::DOT, 372.0, 107.5, 20.0));
        let fonts = font_roles([&dev].into_iter());
        assert!(fonts.is_empty());
        dev.sort_glyphs(&fonts);
        let at = |code: u32| -> Vec<(f64, f64)> {
            let mut v: Vec<(f64, f64)> = (dev.glyphs.iter())
                .filter(|g| g.code == code)
                .map(|g| (g.x0, g.y))
                .collect();
            v.sort_by(|a, b| a.partial_cmp(b).unwrap());
            v
        };
        assert_eq!(at(0xE0A4).len(), 12);
        // the time signature's digits, raised a space to where SMuFL's stand
        assert_eq!(at(0xE083), vec![(80.0, 105.0)]);
        assert_eq!(at(0xE088), vec![(80.0, 115.0)]);
        assert_eq!(at(0xED13), vec![(140.0, 95.0)]);
        assert_eq!(at(smufl::DOT), vec![(109.0, 107.5), (372.0, 107.5)]);
        assert_eq!(at(0xE044), vec![(390.0, 107.5), (390.0, 112.5)]);
        assert_eq!(dev.glyphs.len(), 12 + 3 + 4);
        assert!(dev.letters.is_empty());
    }

    #[test]
    fn a_metronome_mark_s_note_is_no_note_of_the_staff() {
        // a notehead with its flag and `= 64` after it over the staff, and a note of the staff
        let mut dev = Collect::default();
        dev.drawn.push(named(0xE0A4, 107.7, 96.1, 16.4));
        dev.drawn.push(named(0xE240, 113.1, 82.0, 16.4));
        dev.drawn.push(letter('=', 119.6, 98.4, 10.1));
        dev.drawn.push(letter('6', 128.6, 98.4, 10.1));
        dev.drawn.push(named(0xE0A4, 129.7, 131.7, 18.4));
        dev.sort_glyphs(&Fonts::new());
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE1D7, 0xE0A4]);
        assert_eq!(dev.letters.len(), 2);
    }

    #[test]
    fn an_8_under_a_clef_is_the_clef_s() {
        // a treble clef on the line at 131.7 (a space is 4.6), an italic 8 under it; and a
        // bar's number 8 over another clef's left end, which is not its
        let mut dev = Collect::default();
        let mut clef = named(0xE050, 66.0, 131.7, 18.4);
        clef.x1_ink = 78.0;
        let mut second = named(0xE050, 66.0, 331.7, 18.4);
        second.x1_ink = 78.0;
        dev.drawn.extend([clef, second]);
        dev.drawn.push(letter('8', 69.5, 150.0, 9.0));
        dev.drawn.push(letter('8', 62.0, 300.0, 9.0));
        dev.sort_glyphs(&Fonts::new());
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE052, 0xE050]);
        assert_eq!(dev.letters.len(), 1);
    }

    #[test]
    fn a_music_font_s_digit_8_under_a_clef_is_the_clef_s() {
        // capella: a treble clef on the line at 189.4 (a space is 4.2) and its font's small 8
        // centred under it; a clef with none; an 8 of a time signature after a clef, not under
        let mut dev = Collect::default();
        let g = |code: u32, x0: f64, x1: f64, y: f64| Glyph {
            code,
            x0,
            x1,
            y,
            size: 16.8,
        };
        dev.glyphs.extend([
            g(0xE050, 96.2, 106.6, 189.4),
            g(0xE888, 98.3, 103.9, 202.4),
            g(0xE050, 96.2, 106.6, 97.1),
            g(0xE050, 96.2, 106.6, 289.4),
            g(0xE088, 115.0, 120.0, 293.0),
        ]);
        dev.clefs_with_a_digit_8();
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE052, 0xE050, 0xE050, 0xE088]);
    }

    #[test]
    fn an_8_between_two_clefs_is_the_nearer_one_s() {
        // a tenor's treble clef on the line at 250 with its 8 under it, and the bass clef of the
        // next staff on the line at 276: the 8 stands over that clef too, but nearer the first
        let mut dev = Collect::default();
        let g = |code: u32, x0: f64, x1: f64, y: f64| Glyph {
            code,
            x0,
            x1,
            y,
            size: 16.0,
        };
        dev.glyphs.extend([
            g(0xE050, 96.0, 106.0, 250.0),
            g(0xE888, 99.0, 103.0, 262.0),
            g(0xE062, 96.0, 107.0, 276.0),
        ]);
        dev.clefs_with_a_digit_8();
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE052, 0xE062]);
    }

    #[test]
    fn sibelius_s_8_under_a_clef_is_the_clef_s() {
        // a treble clef on the line at 131.7 (a space is 3.6), Opus Special's 8 under it at the
        // clef's own size; and another clef with none
        let mut dev = Collect::default();
        let clef = |y: f64| Glyph {
            code: 0xE050,
            x0: 66.0,
            x1: 78.0,
            y,
            size: 14.5,
        };
        dev.glyphs.extend([clef(131.7), clef(331.7)]);
        dev.eights.push(Letter {
            ch: '8',
            x0: 70.0,
            x1: 74.0,
            base: 147.0,
            size: 14.5,
            run: 0,
        });
        dev.clefs_with_8(true);
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, vec![0xE052, 0xE050]);
        assert!(dev.eights.is_empty());
    }

    #[test]
    fn a_thin_upright_filled_rectangle_is_a_line() {
        // a stem 0.24 wide and 15 tall, filled
        let stem = [(10.0, 30.0), (10.24, 30.0), (10.24, 15.0), (10.0, 15.0)];
        let v = upright_fill(&stem).unwrap();
        assert!((v.x - 10.12).abs() < 1e-9 && (v.w - 0.24).abs() < 1e-9);
        assert_eq!((v.y0, v.y1), (15.0, 30.0));
        // a level beam, a sloped one and a square are shapes
        assert!(upright_fill(&[(0.0, 0.0), (20.0, 0.0), (20.0, 2.0), (0.0, 2.0)]).is_none());
        assert!(upright_fill(&[(0.0, 0.0), (1.0, 3.0), (1.0, 13.0), (0.0, 10.0)]).is_none());
        assert!(upright_fill(&[(0.0, 0.0), (2.0, 0.0), (2.0, 2.0), (0.0, 2.0)]).is_none());
        // the hairline stroked round a filled stem is that stem; a stem elsewhere is kept
        let line = |x: f64, y0: f64, y1: f64, w: f64| VLine { x, y0, y1, w };
        let all = with_upright_fills(
            vec![line(10.24, 15.0, 30.0, 0.12), line(40.0, 15.0, 30.0, 0.12)],
            vec![v],
        );
        assert_eq!(all, vec![line(40.0, 15.0, 30.0, 0.12), v]);
    }

    #[test]
    fn a_shape_is_cut_to_its_clip() {
        // a beam from 0 to 30, sloping from 10 to 13, clipped to its last 6: the short beam of
        // a dotted pair
        let beam = vec![(0.0, 10.0), (30.0, 13.0), (30.0, 15.0), (0.0, 12.0)];
        let cut = clipped(beam.clone(), &Rect::new(24.0, 0.0, 31.0, 100.0));
        let xs: Vec<f64> = cut.iter().map(|q| q.0).collect();
        assert_eq!(xs.iter().cloned().fold(f64::MAX, f64::min), 24.0);
        assert_eq!(xs.iter().cloned().fold(f64::MIN, f64::max), 30.0);
        assert!(cut
            .iter()
            .any(|q| (q.0 - 24.0).abs() < 1e-9 && (q.1 - 12.4).abs() < 1e-9));
        assert!(cut
            .iter()
            .any(|q| (q.0 - 24.0).abs() < 1e-9 && (q.1 - 14.4).abs() < 1e-9));
        // within its clip a shape is itself; outside it nothing is drawn
        assert_eq!(
            clipped(beam.clone(), &Rect::new(-1.0, 0.0, 31.0, 100.0)),
            beam
        );
        assert!(clipped(beam, &Rect::new(40.0, 0.0, 50.0, 100.0)).is_empty());
    }

    fn drawn(font: u128, byte: u8, high: f64) -> Drawn {
        Drawn {
            font,
            code: 5,
            chars: vec![char::from_u32(0xF000 + byte as u32).unwrap()],
            x0: 0.0,
            x1_ink: 1.0,
            x1_adv: Some(1.0),
            y: 0.0,
            size: 20.0,
            run: 0,
            high,
            sig: 0,
            named: None,
        }
    }

    #[test]
    fn a_font_whose_codes_say_nothing_is_known_by_its_outlines() {
        // a notehead's outline, one way round in quadratic curves and the other in cubic
        let mut a = BezPath::new();
        a.move_to((112.0, -130.0));
        a.quad_to((64.0, -130.0), (32.0, -107.5));
        a.quad_to((0.0, -85.0), (0.0, -43.0));
        a.line_to((342.0, 44.0));
        a.close_path();
        let mut b = BezPath::new();
        b.move_to((342.0, 44.0));
        b.line_to((0.0, -43.0));
        b.curve_to((0.0, -70.0), (10.0, -90.0), (32.0, -107.5));
        b.curve_to((50.0, -120.0), (80.0, -130.0), (112.0, -130.0));
        b.close_path();
        assert_eq!(signature(&a), signature(&b));
        b.line_to((500.0, 0.0));
        assert_ne!(signature(&a), signature(&b));
        // a font renumbered from 33 up, no Unicode: its noteheads' outlines are Sibelius's
        let (head, clef) = (0xCB90_0F35_019C_D6D1, 0x19DF_1AD5_F989_C437);
        assert_eq!(
            shapes::by_shape(head),
            Some((Role::Main(Family::Opus), 0xCF))
        );
        let mut dev = Collect::default();
        for _ in 0..12 {
            let mut g = drawn(77, 0, 0.26);
            (g.code, g.chars, g.sig) = (40, vec!['('], head);
            dev.drawn.push(g);
        }
        let mut g = drawn(77, 0, 1.7);
        (g.code, g.chars, g.sig) = (35, vec!['#'], clef);
        dev.drawn.push(g);
        let fonts = font_roles([&dev].into_iter());
        assert_eq!(fonts.get(&77).map(|f| f.1), Some(Decoding::Shape));
        dev.sort_glyphs(&fonts);
        let codes: Vec<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes.iter().filter(|&&c| c == 0xE0A4).count(), 12);
        assert!(codes.contains(&0xE050));
    }

    #[test]
    fn a_font_with_no_name_is_known_by_its_noteheads() {
        // capella's: black noteheads at 0xE5, a clef at `A`; beside it the same font smaller
        let mut dev = Collect::default();
        dev.drawn
            .extend((0..20).map(|_| drawn(80, 0xE5, 0.26)));
        dev.drawn.push(drawn(80, 0x41, 1.7));
        dev.drawn.push(drawn(52, 0x70, 0.44));
        let fonts = font_roles([&dev].into_iter());
        let main = (Role::Main(Family::Capella), Decoding::Private);
        assert_eq!(fonts.get(&80), Some(&main));
        assert_eq!(fonts.get(&52), Some(&main));
        dev.sort_glyphs(&fonts);
        let codes: BTreeSet<u32> = dev.glyphs.iter().map(|g| g.code).collect();
        assert_eq!(codes, BTreeSet::from([0xE0A4, 0xE050, 0xE520]));
        // Sonata's layout: noteheads at 0xCF, where 0xE4 is an eighth rest
        let mut dev = Collect::default();
        dev.drawn
            .extend((0..20).map(|_| drawn(80, 0xCF, 0.26)));
        dev.drawn
            .extend((0..9).map(|_| drawn(80, 0xE4, 0.45)));
        let fonts = font_roles([&dev].into_iter());
        let either = (Role::Main(Family::Either), Decoding::Private);
        assert_eq!(fonts.get(&80), Some(&either));
    }

    #[test]
    fn a_chord_frame_is_found_on_a_page_drawn_large() {
        // six strings 80 long, 17.5 apart, 2 wide: a frame where noteheads are 100 wide, not
        // where they are 20
        let vlines: Vec<VLine> = (0..6)
            .map(|k| VLine {
                x: 400.0 + 17.5 * k as f64,
                y0: 3000.0,
                y1: 3080.0,
                w: 2.0,
            })
            .collect();
        assert_eq!(frames_of(&vlines, 5.0).len(), 1);
        assert!(frames_of(&vlines, 1.0).is_empty());
    }
}
