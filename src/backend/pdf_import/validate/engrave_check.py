"""SIG-246 engrave check (2026-12-17): re-engraves a MusicXML file and compares the engraving
with the original PDF, sign by sign. Page layout never counts: the file is rendered with the
PDF's own line breaks (bars per line, lines per page), so bar n on line k is compared with bar
n on line k, whatever the file's own breaks are.

Both pages go through one reader (copyist's facts for the PDF, engrave.svg_facts for the
rendering) and then through pdfgate.pdf_layout, so both are seen the same way. Checks:

- bars:    every printed bar has a measure and every measure a printed bar (pdfgate).
- signs:   per bar and staff, every music-font sign: noteheads, accidentals, clefs, key and
           time signatures and rests at their staff positions; dots, flags, articulations,
           fermatas, dynamics, ornaments, tuplet numbers, repeat dots, segno and coda by kind.
           The same staff positions in the same left-to-right order.
- beams:   per bar and staff, the number of beam lines.
- flags:   a flag on one page and a beam on the other, on notes of the same length, are the same
           notes drawn another way: one P2 finding names every such bar. Lengths are compared by
           the tails on each stem (its beam lines and its flag's strokes).
- stems:   per bar, staff and note column, the number of stems (not their direction).
- marks:   per line and staff, every other drawn line and curve, none named (hairpins, slurs,
           ties, octave lines, brackets...): the same rough shape (curved or straight; where a
           straight mark's ends meet; dashed) from about the same note column to about the same
           note column (one column either way), both ways.
- signs between lines: dynamics, tempo notes and other signs not on a note, per gap between lines.
- lyrics, text: the printed lyric lines and words against the file (pdfgate).

House-style differences between engravers are not errors: which side stems go, where a rest
or dynamic sits up or down, a sign drawn above or below, one head or two for a unison.

"""

from collections import Counter, defaultdict
from fractions import Fraction
from functools import cache

from . import engrave, marks as mk, pdfgate
from .models import Problem

# ---------------------------------------------------------------- what a sign is
DYN_LETTERS = {
    0xE520: "p",
    0xE521: "m",
    0xE522: "f",
    0xE523: "r",
    0xE524: "s",
    0xE525: "z",
    0xE526: "n",
    0xE527: "pppppp",
    0xE528: "ppppp",
    0xE529: "pppp",
    0xE52A: "ppp",
    0xE52B: "pp",
    0xE52C: "mp",
    0xE52D: "mf",
    0xE52E: "pf",
    0xE52F: "ff",
    0xE530: "fff",
    0xE531: "ffff",
    0xE532: "fffff",
    0xE533: "ffffff",
    0xE534: "fp",
    0xE535: "fz",
    0xE536: "sf",
    0xE537: "sfp",
    0xE538: "sfpp",
    0xE539: "sfz",
    0xE53A: "sfzp",
    0xE53B: "sffz",
    0xE53C: "rf",
    0xE53D: "rfz",
}
OTTAVA_NUM = {
    0xE510: "8",
    0xE511: "8",
    0xE512: "8",
    0xE513: "8",
    0xE514: "15",
    0xE515: "15",
    0xE516: "15",
    0xE517: "22",
    0xE518: "22",
    0xE519: "22",
    0xE51A: "8",
    0xE51B: "8",
    0xE51C: "8",
    0xE51D: "15",
    0xE51E: "22",
}
NAMES = {
    0xE0A2: "whole head",
    0xE0A3: "half head",
    0xE0A4: "black head",
    0xE050: "G clef",
    0xE062: "F clef",
    0xE05C: "C clef",
    0xE052: "G clef 8vb",
    0xE260: "flat",
    0xE261: "natural",
    0xE262: "sharp",
    0xE263: "double sharp",
    0xE264: "double flat",
    0xE1E7: "dot",
    0xE044: "repeat dot",
    0xE047: "segno",
    0xE048: "coda",
    0xE4C0: "fermata",
    0xE4A0: "accent",
    0xE4A2: "staccato",
    0xE4A4: "tenuto",
    0xE4AC: "marcato",
    0xE4CE: "breath mark",
    0xE240: "8th flag",
    0xE242: "16th flag",
    0xE244: "32nd flag",
    0xE4E3: "whole rest",
    0xE4E4: "half rest",
    0xE4E5: "quarter rest",
    0xE4E6: "8th rest",
    0xE4E7: "16th rest",
    0xE4E8: "32nd rest",
    0xE08A: "common time",
    0xE08B: "cut time",
}


def sign(code):
    """(kind, label, has a staff position) for a music-font code, or None for what isn't compared
    (braces, brackets, ledger and staff pieces, noteheads of a kind drawn otherwise)."""
    c = code
    if 0xE000 <= c <= 0xE03F:
        return None  # braces, brackets, staff and ledger pieces, barlines: the layout's
    if 0xECA0 <= c <= 0xECBF:  # a metronome mark's note: the same as the plain note
        c = 0xE1E7 if c == 0xECB7 else 0xE1D0 + (c - 0xECA0)
    if 0xE0A0 <= c <= 0xE0FF:
        if c in pdfgate.BREVE:
            return "breve head", c, True  # compared only when the PDF draws breves as characters
        return "head", c, True
    if 0xE050 <= c <= 0xE07F:
        return (
            "clef",
            {0xE07A: 0xE050, 0xE07B: 0xE05C, 0xE07C: 0xE062}.get(c, c),
            True,
        )  # a clef change is smaller
    if 0xE080 <= c <= 0xE09F:
        return "time", c, True
    if 0xE260 <= c <= 0xE2FF:
        return "accidental", c, True
    if 0xE4E0 <= c <= 0xE4FF:
        return "rest", c, False
    if c == 0xE1E7:
        return "dot", c, False
    if 0xE240 <= c <= 0xE25F:
        return "flag", c & ~1, False  # up and down flags are one sign
    if 0xE4A0 <= c <= 0xE4BF:
        return "articulation", c & ~1, False  # above and below are one sign
    if 0xE4C0 <= c <= 0xE4DF:
        return "fermata/breath", c & ~1 if c < 0xE4CE else c, False
    if c in DYN_LETTERS:
        return "dynamic", c, False
    if c in OTTAVA_NUM:
        return "octave sign", OTTAVA_NUM[c], False  # 8, 8va, 8vb: the number; its line is a drawing
    if 0xE040 <= c <= 0xE04F:
        return "repeat/segno/coda", c, False
    if 0xE880 <= c <= 0xE88F:
        return "tuplet number", c, False
    if c in WAVY:
        return "wavy line", 0, False  # a run of wavy pieces is one line (joined in read)
    if 0xE560 <= c <= 0xE5FF:
        return "ornament", c, False
    if 0xE1D0 <= c <= 0xE1EF:
        return "tempo note", c & ~1 if c < 0xE1E7 else c, False  # up and down stems are one sign
    return "other", c, False  # every other music-font character, by its code


FREE = ("dynamic", "tempo note", "other", "octave sign")  # signs not drawn on a note
WAVY = set(range(0xEAA0, 0xEB10)) | {0xE59D, 0xE59E}  # multi-segment lines: trill and glissando wiggles
SMALL = 0x100000  # added to a grace or cue note's head code


def label(kind, code, step):
    if isinstance(code, int) and code >= SMALL:
        return "small " + label(kind, code - SMALL, step)
    if kind == "dynamic" or isinstance(code, str):
        name = code if kind != "octave sign" else f"octave sign {code}"
    else:
        name = NAMES.get(code) or f"U+{code:04X}"
    return name + (f"@{step}" if step is not None else "")


# ---------------------------------------------------------------- one page, read
def read(facts):
    """pdf_layout's systems, each with its signs, beams and hairpins per (bar, staff)."""
    systems, loose = pdfgate.pdf_layout(facts)
    pages = {p["page"]: p for p in facts["pages"]}

    def dist(s, y):
        return min(
            0 if st["top"] <= y <= st["bottom"] else min(abs(y - st["top"]), abs(y - st["bottom"]))
            for st in s["staves"]
        )

    # (remembered: every line asks it of the same signs, and our own drawing is one page of all the lines)
    @cache
    def owner(page, y):  # the line whose staves are nearest: a sign far above a staff is still its own
        cands = [s for s in systems if s["page"] == page]
        return min(cands, key=lambda s: dist(s, y))["i"] if cands else None

    head_w = {}  # a page's usual notehead width: a head much narrower is a grace or cue note
    for pno, pg in pages.items():
        ws = sorted(g[2] - g[1] for g in pg["glyphs"] if 0xE0A0 <= g[0] <= 0xE0FF)
        head_w[pno] = ws[len(ws) // 2] if ws else 0
    # signs not drawn on a note, set clearly apart from every staff (a pedal mark under a line,
    # a tempo mark over the next): which line they belong to is the engraver's spacing, so they
    # are compared per gap between two lines, not per bar. Gap k lies above line k.
    gap_of = {}  # id of the glyph -> gap index
    for s in systems:
        s["gap_above"] = Counter()
    if systems:
        systems[-1]["gap_below"] = Counter()
    for pno, pg in pages.items():
        here = sorted((c for c in systems if c["page"] == pno), key=lambda c: c["staves"][0]["top"])
        if not here:
            continue
        sp0 = here[0]["staves"][0]["sp"]
        for g in pg["glyphs"]:
            sk = sign(g[0])
            if sk is None or sk[0] not in FREE:
                continue
            if any(
                st["top"] - 2.5 * sp0 <= g[3] <= st["bottom"] + 2.5 * sp0 for c in here for st in c["staves"]
            ):
                continue  # near a staff: compared in its bar
            if any(c["staves"][0]["top"] < g[3] < c["staves"][-1]["bottom"] for c in here):
                continue  # between the staves of one line: that line's
            below = [c for c in here if c["staves"][0]["top"] > g[3]]
            k = below[0]["i"] if below else here[-1]["i"] + 1
            gap_of[id(g)] = k
            letters = DYN_LETTERS[g[0]] if sk[0] == "dynamic" else [sk[1]]
            for ch in letters:
                key = (sk[0], ch, None, None)
                if k < len(systems):
                    systems[k]["gap_above"][key] += 1
                else:
                    systems[-1]["gap_below"][key] += 1
    for s in systems:
        pg = pages[s["page"]]
        staves = s["staves"]
        sp = staves[0]["sp"]
        lo, hi = s["band"]
        left = min(st["left"] for st in staves)
        right = max(st["right"] for st in staves)

        def bar_of(x, s=s, left=left, sp=sp):
            k = next((k for k, (a, b) in enumerate(s["bars"]) if a <= x < b), None)
            if k is None and s["bars"] and left - sp <= x < s["bars"][0][0]:
                k = 0  # the line's opening clef, key and time, before a first barline some engravers draw
            return k

        def staves_of(y, hint=None, staves=staves, sp=sp):
            """The staff a sign belongs to, then the one it may belong to instead: a sign
            between two staves (a dynamic, a cross-staff note) may be either's."""
            if hint is not None and hint < len(staves):
                near = [hint]
            else:
                near = sorted(
                    range(len(staves)),
                    key=lambda idx: (
                        0
                        if staves[idx]["top"] - 0.5 * sp <= y <= staves[idx]["bottom"] + 0.5 * sp
                        else min(abs(y - staves[idx]["top"]), abs(y - staves[idx]["bottom"]))
                    ),
                )[:1]
            k = near[0]
            st = staves[k]
            if y < st["top"] - 1.0 * st["sp"] and k > 0:
                near.append(k - 1)
            elif y > st["bottom"] + 1.0 * st["sp"] and k + 1 < len(staves):
                near.append(k + 1)
            return near

        top = min(st["top"] for st in staves)
        bottom = max(st["bottom"] for st in staves)
        s["signature_glyphs"] = set()
        items = defaultdict(list)  # bar -> [(kind, code, positioned, x, y, [staves])]
        ott = Counter()
        seen = set()
        page_heads = [((h[1] + h[2]) / 2, h[3]) for h in pg["glyphs"] if 0xE0A0 <= h[0] <= 0xE0FF]

        def owner_of(g, page_heads=page_heads, sp=sp, s=s):
            """An articulation or fermata belongs to the note it sits on, even when it's nearer the next line."""
            if 0xE4A0 <= g[0] <= 0xE4DF:
                cx_ = (g[1] + g[2]) / 2
                hs = [
                    (abs(y_ - g[3]), y_)
                    for x_, y_ in page_heads
                    if abs(x_ - cx_) < 1.0 * sp and abs(y_ - g[3]) < 6 * sp
                ]
                if hs:
                    return owner(s["page"], min(hs)[1])
            return owner(s["page"], g[3])

        for g in pg["glyphs"]:
            if id(g) in gap_of:
                continue  # compared per gap between lines
            # (the cheap test first: most of the page is too far from this line to be its own)
            if not (top - 12 * sp < g[3] < bottom + 12 * sp and left - sp <= g[1] <= right + sp):
                continue
            if not (dist(s, g[3]) < 12 * sp and owner_of(g) == s["i"]):
                continue
            hint = None  # where a sign is drawn decides its staff, on both pages (cross-staff notes)
            sg = sign(g[0])
            # A wavy line is drawn as a run of pieces. Only its first piece counts.
            if (
                sg is not None
                and sg[0] == "wavy line"
                and any(
                    h is not g
                    and h[0] in WAVY
                    and abs(h[3] - g[3]) < 0.5 * sp
                    and 0 <= g[1] - h[2] < 1.0 * sp
                    for h in pg["glyphs"]
                )
            ):
                continue
            if sg is None:
                continue
            if facts.get("rendered") and "mRest" in (g[6] if len(g) > 6 else "").split():
                sg = (
                    "bar rest",
                    0,
                    False,
                )  # a full-bar rest of no written type: the renderer chose its glyph
            cx = (g[1] + g[2]) / 2
            if sg[0] == "flag" and cx < left:  # some engravers draw a bracket's hooks with flag glyphs
                continue
            key = (g[0], round(cx / (0.3 * sp)), round(g[3] / (0.3 * sp)))
            if key in seen:  # one sign drawn twice at one place
                continue
            seen.add(key)
            bi = bar_of(cx)
            if bi is None:
                continue
            if sg[0] == "dynamic":  # "pp" is one glyph to one engraver, two "p" to another
                for ch in DYN_LETTERS[g[0]]:
                    items[bi].append(("dynamic", ch, False, cx, g[3], staves_of(g[3], hint)))
                continue
            if g[0] in (0xE26A, 0xE26B):  # a cautionary accidental's brackets: the accidental counts
                continue
            if g[0] == 0xE4A2 and not facts.get("rendered"):
                # some engravers print a note's dot and a repeat's dots with the staccato sign:
                # beside a head (to its right, on its line or space) it's a dot; at a barline a repeat
                hx = [
                    ((h[1] + h[2]) / 2, h[3])
                    for h in pg["glyphs"]
                    if 0xE0A0 <= h[0] <= 0xE0FF and abs(h[3] - g[3]) < 3 * sp
                ]
                if not any(
                    abs(cx - x_) < 0.8 * sp for x_, y_ in hx
                ):  # a staccato sits over or under its head
                    if any(
                        abs(cx - a) < 1.5 * sp or abs(cx - b) < 1.5 * sp for a, b in s["bars"]
                    ) and not any(
                        0.5 * sp < cx - x_ < 3.0 * sp and abs(g[3] - y_) <= 0.6 * sp for x_, y_ in hx
                    ):
                        sg = ("repeat/segno/coda", 0xE044, False)
                    else:
                        sg = ("dot", 0xE1E7, False)
            if sg[0] == "head" and g[2] - g[1] < 0.8 * head_w[s["page"]]:
                sg = ("head", sg[1] + SMALL, True)
            if facts.get("rendered") and {"clef", "keySig", "meterSig"}.intersection(g[6].split()):
                s["signature_glyphs"].add((bi, cx, sg[0], sg[1]))
            items[bi].append((sg[0], sg[1], sg[2], cx, g[3], staves_of(g[3], hint)))
        beams = defaultdict(list)
        boxes = defaultdict(list)
        for b in pg.get("beams", []):
            x0, x1, y0, y1, yl, yr = b[:6]
            thick = (y1 - y0) - abs(yr - yl)  # a beam is about half a space thick; an extender line is thin
            if (
                owner(s["page"], (y0 + y1) / 2) != s["i"]
                or x1 - x0 < 0.6 * sp
                or y1 - y0 > x1 - x0
                or not 0.25 * sp <= thick <= 0.8 * sp
            ):
                continue
            bi = bar_of((x0 + x1) / 2)
            if bi is not None:
                # a beam is its notes' staff: the staff of the nearest head under its span
                # follow the stems that meet the beam to their other end: the heads there are its notes
                def yat(x_, yl=yl, yr=yr, x0=x0, x1=x1):
                    return yl + (yr - yl) * min(1, max(0, (x_ - x0) / max(x1 - x0, 1e-6)))

                ends = []
                for vx, vy0, vy1, _vw in pg["vlines"]:
                    if x0 - 0.3 * sp <= vx <= x1 + 0.3 * sp and vy1 - vy0 > 1.5 * sp:
                        if abs(vy0 - yat(vx)) < 0.6 * sp:
                            ends.append((vx, vy1))
                        elif abs(vy1 - yat(vx)) < 0.6 * sp:
                            ends.append((vx, vy0))
                hs = (
                    [
                        (min(abs(hy - ey) + abs(hx - ex) for ex, ey in ends), sts[0])
                        for kind, code, pos, hx, hy, sts in items.get(bi, [])
                        if kind == "head" and x0 - 1.0 * sp <= hx <= x1 + 1.0 * sp
                    ]
                    if ends
                    else []
                )
                if not hs:
                    hs = [
                        (abs(yat(hx) - hy), sts[0])
                        for kind, code, pos, hx, hy, sts in items.get(bi, [])
                        if kind == "head" and x0 - 1.0 * sp <= hx <= x1 + 1.0 * sp
                    ]
                st_ = [min(hs)[1]] if hs else staves_of((y0 + y1) / 2)
                beams[bi].append(((y0 + y1) / 2, st_))
                boxes[bi].append((x0, x1, st_, yl, yr))
        # hairpins: two slanted lines meeting at one end
        diags = [
            d
            for d in pg.get("diagonals", [])
            if owner(s["page"], (d[1] + d[3]) / 2) == s["i"]
            and dist(s, (d[1] + d[3]) / 2) < 12 * sp
            and d[2] - d[0] > 0.9 * sp
        ]  # a hairpin squeezed between two notes can be short
        pins, used = [], set()
        for i, a in enumerate(diags):
            for j, b in enumerate(diags):
                if j <= i or i in used or j in used:
                    continue
                if (
                    abs(a[0] - b[0]) < 0.5 * sp
                    and abs(a[1] - b[1]) < 0.3 * sp
                    and abs(a[3] - b[3]) > 0.3 * sp
                ):
                    pins.append(("crescendo", a, b))  # closed end on the left
                elif (
                    abs(a[2] - b[2]) < 0.5 * sp
                    and abs(a[3] - b[3]) < 0.3 * sp
                    and abs(a[1] - b[1]) > 0.3 * sp
                ):
                    pins.append(("diminuendo", a, b))
                else:
                    continue
                used |= {i, j}
        hair = []
        for kind, a, b in pins:
            y = (a[1] + a[3] + b[1] + b[3]) / 4
            hair.append((kind, staves_of(y), min(a[0], b[0]), max(a[2], b[2])))
        if facts.get("rendered"):  # the renderer's slurs and ties, a line's first piece included
            s["curves"] = [c for c in pg["curves"] if owner(s["page"], (c[4] + c[5]) / 2) == s["i"]]
        # stems: an upright line with one end at a notehead (the page's thin lines; a barline's ends
        # are the staff's, not a head's). Each is kept with the head it starts from.
        heads_here = [
            (bi_, x_, y_, sts_[0])
            for bi_, its in items.items()
            for kind, code, pos, x_, y_, sts_ in its
            if kind == "head"
        ]
        stems_at = defaultdict(list)
        for vx, vy0, vy1, _vw in list(pg["vlines"]) + list(pg.get("stems", [])):
            if vy1 - vy0 < 1.5 * sp or owner(s["page"], (vy0 + vy1) / 2) != s["i"]:
                continue
            if any(abs(vx - a) < 0.3 * sp or abs(vx - b) < 0.3 * sp for a, b in s["bars"]):
                continue
            near = [
                (
                    min(abs(vy0 - y_), abs(vy1 - y_)) + abs(abs(vx - x_) - 0.6 * sp),
                    bi_,
                    x_,
                    st_,
                    abs(vy1 - y_) < abs(vy0 - y_),
                )
                for bi_, x_, y_, st_ in heads_here
                if abs(vx - x_) <= 0.9 * sp and min(abs(vy0 - y_), abs(vy1 - y_)) <= 0.6 * sp
            ]
            if near:
                _, bi_, x_, st_, up = min(near)
                stems_at[bi_].append((vx, vy0, vy1, x_, st_, up))
        s["signs"], s["beams_at"], s["hairpins"], s["ottava_at"], s["beam_boxes"] = (
            items,
            beams,
            hair,
            ott,
            boxes,
        )
        s["stems_at"] = stems_at
        s["marks"] = line_marks(s, facts, heads_here, stems_at, owner, staves_of, sp, left)
    return systems, loose


# ---------------------------------------------------------------- comparing two readings
def step_on(st, y):
    return round((st["bottom"] - y) / (st["sp"] / 2))


def bar_signs(sysm, bi, mapping):
    """{(kind, code, step or None, staff in the file's numbering): count} for one bar, each sign
    with the staves it may belong to: [(key options)]."""
    out = []
    for kind, code, positioned, x, y, sts in sysm["signs"].get(bi, []):
        if sts[0] not in mapping:
            continue
        opts = []
        for k in sts:
            if k not in mapping:
                continue
            st = sysm["staves"][k]
            opts.append((kind, code, step_on(st, y) if positioned else None, mapping[k]))
        if opts:
            out.append((opts, x))
    return out


def _without_equivalent_rests(printed, rendered, lengths):
    """Match a bar rest printed at its literal duration, including its own dots.

    Only a lone rest on a silent staff owns the dots unambiguously. Leave
    mixed voices and conventional whole-rest signs for the usual comparison.
    """
    if not lengths:
        return printed
    candidates = {o[0][3] for o, _ in rendered if o[0][0] == "bar rest"} & lengths.keys()
    matched = set()
    for staff in candidates:
        signs = [(o[0][0], o[0][1], x) for o, x in printed if o[0][3] == staff]
        rests = [(code, x) for kind, code, x in signs if kind == "rest"]
        if len(rests) != 1 or any(kind in ("head", "breve head") for kind, _, _ in signs):
            continue
        code, x = rests[0]
        dots = [dx for kind, _, dx in signs if kind == "dot"]
        if not 0xE4E0 <= code <= 0xE4ED or any(dx <= x for dx in dots):
            continue
        # SMuFL rests run from maxima to 1024th, halving at each step.
        value = Fraction(32, 2 ** (code - 0xE4E0)) * (2 - Fraction(1, 2 ** len(dots)))
        if value == lengths[staff]:
            matched.add(staff)
    return [(o, x) for o, x in printed if o[0][3] not in matched or o[0][0] not in ("rest", "dot")]


def match(printed, rendered):
    """Pairs printed signs with rendered ones: first those on the same staff by both readings,
    then those either reading may put on the neighbouring staff. Returns the leftovers."""
    P = [list(o) for o, x in printed]
    R = [list(o) for o, x in rendered]
    used_r = set()
    left = []
    for opts in P:
        k = next((i for i, r in enumerate(R) if i not in used_r and r[0] == opts[0]), None)
        if k is None:
            left.append(opts)
        else:
            used_r.add(k)
    still = []
    for opts in left:
        k = next((i for i, r in enumerate(R) if i not in used_r and set(r) & set(opts)), None)
        if k is None:
            still.append(opts[0])
        else:
            used_r.add(k)
    return Counter(still), Counter(R[i][0] for i in range(len(R)) if i not in used_r)


RANK = {0xE0A2: 3, 0xE0A3: 2, 0xE0A4: 1}


def unison(items, sp):
    """Two voices on one note at one moment: one engraver prints one head (the hollow one where
    a half and a quarter meet), another two side by side. Both become one head here."""
    out, heads = [], []
    for opts, x in items:
        if opts[0][0] != "head":
            out.append((opts, x))
            continue
        twin = next(
            (
                h
                for h in heads
                if h[0][0][3] == opts[0][3]
                and h[0][0][2] == opts[0][2]
                and h[0][0][1] < SMALL
                and opts[0][1] < SMALL  # a grace note beside its main note is no unison
                and abs(h[1] - x) < (2.0 if h[0][0][1] != opts[0][1] else 1.4) * sp
            ),
            None,
        )  # hollow + black sit side by side
        if twin is None:
            heads.append([opts, x])
        elif RANK.get(opts[0][1], 0) > RANK.get(twin[0][0][1], 0):
            twin[0] = opts
    return out + [(o, x) for o, x in heads]


def beam_counts(sysm, bi, p):
    """Left to right, for each note column on staff p: how many beam lines reach it (0 for an
    unbeamed note). A beam drawn in pieces or whole counts the same."""
    sp = sysm["staves"][p]["sp"]
    cols = []
    for x, y, small in sorted(
        (x, y, code >= SMALL)
        for kind, code, pos, x, y, sts in sysm["signs"].get(bi, [])
        if kind == "head" and sts[0] == p
    ):
        if (
            cols and x - cols[-1][0] < 1.3 * sp and small == cols[-1][3]
        ):  # a chord, or a unison side by side (a grace note is its own)
            cols[-1][1] = x
            cols[-1][2].append(y)
            continue
        cols.append([x, x, [y], small])
    bs = [b for b in sysm["beam_boxes"].get(bi, []) if b[2][0] == p]  # the nearest staff only
    out = []
    for xa, xb, hy, small in cols:
        # a stem goes up from the column's right edge or down from its left edge; a beam reaches
        # the column if it spans the stem on its own side (a short stub ending nearby doesn't)
        ys = []
        for b in bs:
            ymid = (b[3] + b[4]) / 2
            e = (0.45 if small else 0.6) * sp  # half a head: a grace note's is smaller
            for xs in (xb + e,) if ymid < min(hy) else (xa - e,) if ymid > max(hy) else (xa - e, xb + e):
                if b[0] - 0.2 * sp <= xs <= b[1] + 0.2 * sp:
                    t = min(1, max(0, (xs - b[0]) / (b[1] - b[0]))) if b[1] > b[0] else 0
                    ys.append(b[3] + (b[4] - b[3]) * t)
                    break
        levels = []
        for y in sorted(ys):  # pieces of one beam line drawn over each other are one line
            if levels and y - levels[-1] < 0.4 * sp:
                continue
            levels.append(y)
        out.append(len(levels))
    return out


def tail_counts(sysm, bi):
    """{staff: for each note column with short notes, left to right, the tails of its stems}. A stem's
    tails are the beam lines it meets and its flag's strokes: 1 for an eighth and 2 for a 16th,
    whichever way they are drawn. None if a flag is on no stem: the lengths can't be compared."""
    sp = sysm["staves"][0]["sp"]
    stems = []  # [x, tip, up, staff, x of its head, tails]
    for vx, y0, y1, hx, st, up in sysm["stems_at"].get(bi, []):
        if any(abs(o[0] - vx) < 0.2 * sp and o[2:4] == [up, st] for o in stems):
            continue  # one stem drawn twice, or in two pieces
        ys = []
        for x0, x1, _sts, yl, yr in sysm["beam_boxes"].get(bi, []):
            if x0 - 0.2 * sp <= vx <= x1 + 0.2 * sp:
                y = yl + (yr - yl) * min(1, max(0, (vx - x0) / max(x1 - x0, 1e-6)))
                # a beam over a neighbour's stem doesn't meet this one; pieces of one line are one
                if y0 - 0.6 * sp <= y <= y1 + 0.6 * sp and all(abs(y - o) >= 0.4 * sp for o in ys):
                    ys.append(y)
        stems.append([vx, y0 if up else y1, up, st, hx, len(ys)])
    for kind, code, _pos, x, y, _sts in sysm["signs"].get(bi, []):
        if kind != "flag":
            continue
        off = [(abs(x - 0.5 * sp - o[0]), abs(o[1] - y)) for o in stems]  # a flag is a space wide
        near = [(dx + dy, n) for n, (dx, dy) in enumerate(off) if dx < 0.6 * sp and dy < 2 * sp]
        if not near:
            return None
        stems[min(near)[1]][5] += (code - 0xE240) // 2 + 1
    cols = {p: [] for p in range(len(sysm["staves"]))}
    for _x, _tip, _up, st, hx, n in sorted(stems, key=lambda o: o[4]):
        if n and cols[st] and hx - cols[st][-1][0] < 1.3 * sp:
            cols[st][-1][1].append(n)
        elif n:
            cols[st].append([hx, [n]])
    return {p: [sorted(tails) for _, tails in c] for p, c in cols.items()}


STRUCTURE = {
    "staff line",
    "barLine",
    "stem",
    "ledgerLines",
    "grpSym",
    "syl",
}  # the renderer's own names for them
# ("syl": a lyric syllable's hyphen or extender; the PDF side leaves out lines on a row of words)


def line_marks(s, facts, heads_here, stems_at, owner, staves_of, sp, left):
    """E8+E9: the line's drawn marks, none named: pieces that are the staff's own (staff lines,
    barlines, stems, ledger lines, beams, braces), or a sign drawn as a shape, are left out; the
    rest are joined where they touch and described by place and rough shape."""
    pieces = (
        (facts.get("pieces") or {}).get(s["page"]) or (facts.get("pieces") or {}).get(str(s["page"])) or []
    )
    staves = s["staves"]
    head_pts = [(x_, y_) for bi_, x_, y_, st_ in heads_here]
    stem_xs = [(vx, vy0, vy1) for v in stems_at.values() for vx, vy0, vy1, *_ in v]
    pg = next(q for q in facts["pages"] if q["page"] == s["page"])
    glyphs = pg["glyphs"]
    words = pg.get("words", [])
    keep = []
    for p in pieces:
        if p["cls"] & STRUCTURE or ("beam" in p["cls"] and p["filled"]):
            continue
        x0, y0, x1, y1 = mk.box(p)
        if owner(s["page"], (y0 + y1) / 2) != s["i"] or x1 < left + 0.3 * sp:
            continue  # another line's, or the brace and brackets at the line's start
        if s["mark_bounds"] is not None:
            top, bottom = s["mark_bounds"]
            y = (y0 + y1) / 2
            if (top is not None and y <= top) or (bottom is not None and y > bottom):
                continue
            if not any(a <= (x0 + x1) / 2 < b for a, b in s["bars"]):
                continue
        w, h = x1 - x0, y1 - y0
        curved = mk.is_curved(p, sp)
        if not curved and w < 0.8 * sp and h > 1.5 * sp:  # upright: a stem, a barline (a final one is thick)
            if any(
                abs((x0 + x1) / 2 - vx) < 0.3 * sp and min(y1, b) - max(y0, a) > 0.5 * h
                for vx, a, b in stem_xs
            ):
                continue
            if any(
                y0 <= st["top"] + 0.2 * sp and y1 >= st["bottom"] - 0.2 * sp for st in staves
            ):  # crosses a whole staff
                continue
            if any(
                abs((x0 + x1) / 2 - x_) < 0.9 * sp and min(abs(y0 - y_), abs(y1 - y_)) < 0.6 * sp
                for x_, y_ in head_pts
            ):
                continue
            if any(
                g[1] - 0.3 * sp <= (x0 + x1) / 2 <= g[2] + 0.3 * sp
                and min(abs(y0 - g[3]), abs(y1 - g[3])) < 0.6 * sp
                for g in glyphs
                if (sign(g[0]) or ("",))[0] in ("tempo note", "head", "breve head")
            ):  # a stem drawn apart from its sign's head (a tempo note)
                continue
        if not curved and h < 0.4 * sp and w > 0.3 * sp:  # level: a staff line or a ledger line
            yc = (y0 + y1) / 2
            if any(
                st["left"] - sp <= x0
                and x1 <= st["right"] + sp
                and any(abs(yc - (st["top"] + k * st["sp"])) < 0.2 * sp for k in range(5))
                for st in staves
            ):
                continue
            # a ledger line: outside a staff, with a head at it or further out from that staff
            st_ = min(staves, key=lambda st: min(abs(yc - st["top"]), abs(yc - st["bottom"])))
            if (
                w < 3 * sp
                and (yc < st_["top"] - 0.3 * sp or yc > st_["bottom"] + 0.3 * sp)
                and any(
                    abs(x_ - (x0 + x1) / 2) < 1.5 * sp
                    and (y_ <= yc + 0.6 * sp if yc < st_["top"] else y_ >= yc - 0.6 * sp)
                    and abs(y_ - yc) < 6 * sp
                    for x_, y_ in head_pts
                )
            ):
                continue
        if (
            not curved
            and max(w, h) < 1.8 * sp
            and any(  # a short line across a stem (a grace note's slash)
                x0 - 0.1 * sp <= vx <= x1 + 0.1 * sp and min(y1, b) - max(y0, a) > 0.2 * sp
                for vx, a, b in stem_xs
            )
        ):
            continue
        if (
            not curved
            and max(w, h) < 1.5 * sp
            and any(  # a stroke at a head's side (a breve drawn with bars)
                abs(x_ - (x0 + x1) / 2) < 1.5 * sp and y0 >= y_ - 1.0 * sp and y1 <= y_ + 1.0 * sp
                for x_, y_ in head_pts
            )
        ):
            continue
        # A beam is a filled band about half a space thick (area / width).
        if p["filled"] and w >= 0.6 * sp and 0.3 * sp <= mk.area(p) / w <= 0.8 * sp and h < w:
            continue
        if p["filled"] and max(w, h) < 2 * sp and mk.area(p) > 0.5 * w * h:
            continue  # a solid sign drawn as a shape (a rest, a breve), not a thin tie: signs are E5's
        keep.append(p)
    # a mark's ends are placed at (bar, note column in that bar, columns in that bar): the note
    # columns are the mark's staff's heads, a chord's taken as one; a bar with no notes has one column
    # (counted two ways, both kept: across all staves, and on the mark's own staff)
    cols_in = defaultdict(list)
    for bi_, k, x_ in sorted((bi_, k, x_) for bi_, x_, y_, k in heads_here):
        if (
            not cols_in[(bi_, k)] or x_ - cols_in[(bi_, k)][-1] > 1.3 * sp
        ):  # as head_order: a chord's seconds and a shared note's heads side by side
            cols_in[(bi_, k)].append(x_)
    for bi_, x_ in sorted((bi_, x_) for bi_, x_, y_, k in heads_here):
        if not cols_in[(bi_, None)] or x_ - cols_in[(bi_, None)][-1] > 0.6 * sp:
            cols_in[(bi_, None)].append(x_)

    def place(x, k):
        bars_ = s["bars"]
        bi_ = min(
            range(len(bars_)),
            key=lambda i: (
                0 if bars_[i][0] <= x <= bars_[i][1] else min(abs(x - bars_[i][0]), abs(x - bars_[i][1]))
            ),
        )
        cs = cols_in.get((bi_, k)) or [(bars_[bi_][0] + bars_[bi_][1]) / 2]
        return (bi_, min(range(len(cs)), key=lambda i: abs(cs[i] - x)), len(cs))

    out = []
    for group in mk.join(keep, sp):
        d = mk.describe(group, sp)
        if d["shape"].startswith("straight, ends meet none") and d["y1"] - d["y0"] < 0.3 * sp:
            continue  # a level line with no hook, solid or dashed: a lyric extender or hyphen, a rule under the music,
            # a "cresc. - - -" or octave sign's line (lyrics are E2's, the words E3's, the octave sign E5's)
        if d["x0"] < left and any(
            d["y0"] <= st["top"] + 0.2 * sp and d["y1"] >= st["bottom"] - 0.2 * sp for st in staves
        ):
            continue  # the brace or bracket that starts the line
        lying_y = [
            q[1]
            for p in group
            for a_, b_ in zip(p["pts"], p["pts"][1:], strict=False)
            if abs(b_[0] - a_[0]) > abs(b_[1] - a_[1])
            for q in (a_, b_)
        ]
        if d["shape"].startswith("straight") and any(  # closed round the word: lines above and below it
            d["x0"] - 0.2 * sp <= w_[1]
            and w_[2] <= d["x1"] + 0.2 * sp
            and d["y0"] <= w_[3] <= d["y1"] + 0.2 * sp
            and any(y_ < w_[3] - 0.5 * sp for y_ in lying_y)
            and any(y_ > w_[3] - 0.3 * sp for y_ in lying_y)
            for w_ in words
        ):
            continue  # a box round a word (a rehearsal mark, a bar number): the word is E3's
        st_ = staves_of((d["y0"] + d["y1"]) / 2)[0]
        sts = {st_}
        for i in range(len(staves) - 1):  # between two staves: either one's
            if d["y0"] >= staves[i]["bottom"] - 0.2 * sp and d["y1"] <= staves[i + 1]["top"] + 0.2 * sp:
                sts |= {i, i + 1}
        if not s["bars"]:
            continue
        d.update(
            staff=st_,
            staves=sts,
            a=place(d["x0"], st_),
            b=place(d["x1"], st_),
            la=place(d["x0"], None),
            lb=place(d["x1"], None),
        )
        if any(
            o["shape"] == d["shape"] and all(abs(o[k] - d[k]) < 0.3 * sp for k in ("x0", "x1", "y0", "y1"))
            for o in out
        ):
            continue  # one mark drawn twice (filled, then outlined)
        out.append(d)
    return out


def col_dist(e, f):
    """How many note columns apart two placed ends are: within a bar, or across one barline."""
    (j1, k1, n1), (j2, k2, n2) = e, f
    if j1 is None or j2 is None:
        return 99
    if j1 == j2:
        return abs(k1 - k2)
    if j2 == j1 + 1:
        return (n1 - 1 - k1) + k2 + 1
    if j1 == j2 + 1:
        return (n2 - 1 - k2) + k1 + 1
    return 99


def match_marks(pm, rm):
    """E8+E9: a PDF mark matches an engraving mark of the same shape, on the same staff (either
    staff for a mark between two), with both ends within one note column. Returns the unmatched
    marks of each side."""
    left = list(rm)
    miss = []
    for m in sorted(pm, key=lambda m: m["x0"]):
        best = None
        for r in left:
            da = min(col_dist(r["a"], m["a"]), col_dist(r["la"], m["la"]))
            db = min(col_dist(r["b"], m["b"]), col_dist(r["lb"], m["lb"]))
            if r["shape"] == m["shape"] and r["staves"] & m["staves"] and da <= 1 and db <= 1:
                cost = da + db + (0 if r["staff"] == m["staff"] else 0.5)
                if best is None or cost < best[0]:
                    best = (cost, r)
        if best:
            left.remove(best[1])
        else:
            miss.append(m)
    return miss, left


def stem_counts(sysm, bi, p):
    """Left to right, for each note column on staff p: how many stems it has (0 for a whole note,
    1 for a chord in one voice, 2 for two voices with stems up and down)."""
    sp = sysm["staves"][p]["sp"]
    cols = []
    for x, y, small in sorted(
        (x, y, code >= SMALL)
        for kind, code, pos, x, y, sts in sysm["signs"].get(bi, [])
        if kind == "head" and sts[0] == p
    ):
        if cols and x - cols[-1][1] < 1.3 * sp and small == cols[-1][2]:
            cols[-1][1] = x
            cols[-1][3].append(y)
            continue
        cols.append([x, x, small, [y]])
    out = []
    for xa, xb, _small, hys in cols:
        got = []  # one stem drawn twice, or in two pieces end to end in one straight line, is one;
        # up and down stems (from the two sides of the heads) are two
        for vx, y0, y1, hx, st, up in sorted(sysm.get("stems_at", {}).get(bi, []), key=lambda t: t[1]):
            if not (st == p and xa - 0.1 <= hx <= xb + 0.1):
                continue
            for g in got:  # g: [x, top, bottom, up]
                ov = min(y1, g[2]) - max(y0, g[1])
                joint = (max(y0, g[1]) + min(y1, g[2])) / 2  # where two pieces end to end meet
                at_head = any(
                    abs(joint - hy) < 0.5 * sp for hy in hys
                )  # up and down stems meet at their heads

                def inner(a, b, hys=hys):
                    return (
                        sum(1 for hy in hys if abs(a - hy) < 0.6 * sp or abs(b - hy) < 0.6 * sp) >= 2
                        and any(abs(a - hy) < 0.6 * sp for hy in hys)
                        and any(abs(b - hy) < 0.6 * sp for hy in hys)
                    )

                chord_piece = inner(y0, y1) or inner(
                    g[1], g[2]
                )  # a piece between two heads of a chord: part of its stem
                if abs(vx - g[0]) < 0.4 * sp and (
                    ov > 0.5 * sp or (ov > -0.5 * sp and (up == g[3] or not at_head or chord_piece))
                ):
                    g[1], g[2] = min(g[1], y0), max(g[2], y1)
                    break
            else:
                got.append([vx, y0, y1, up])
        out.append(len(got))
    return out


def head_order(sysm, bi, p, staff_idx):
    """The left-to-right order of a staff's head positions in one bar, chords as sets."""
    hs = sorted(
        (x, step_on(sysm["staves"][p], y))
        for kind, code, pos, x, y, sts in sysm["signs"].get(bi, [])
        if kind == "head" and sts[0] == p
    )
    cols = []
    sp = sysm["staves"][p]["sp"]
    for x, st in hs:
        if cols and x - cols[-1][0] < 1.3 * sp:  # a chord's second sits beside its neighbour
            cols[-1][1].add(st)
        else:
            cols.append([x, {st}])
    return [frozenset(c[1]) for c in cols]


def _staff_pairs(printed, rendered, bars, staff_ids, nstaff):
    """PDF-local -> SVG-local staff, in order, for one pair of systems."""
    np, nr = len(printed["staves"]), len(rendered["staves"])
    if np == nr:
        return {p: p for p in range(np)}
    if np == nstaff and nr < np and staff_ids is not None:
        # The PDF shows every staff. Verovio kept their original numbers even
        # where it hid a silent staff in the middle of this system.
        return {staff: r for r, staff in enumerate(staff_ids)}

    # Either side may have fewer visible staves. Pair the smaller set with
    # the ordered subset of the larger one sharing the most noteheads.
    def heads(system, side):
        rows = [Counter() for _ in system["staves"]]
        for i, pair in enumerate(bars):
            for kind, code, _, _, y, sts in system["signs"].get(pair[side], []):
                if kind == "head":
                    k = sts[0]
                    rows[k][i, code, step_on(system["staves"][k], y)] += 1
        return rows

    small, large = heads(printed, 0), heads(rendered, 1)
    if np > nr:
        small, large = large, small
    # best[i] holds the best match for the first i small rows so far.
    best = [(0, ())] + [None] * len(small)
    for j, row in enumerate(large):
        for i in range(min(j + 1, len(small)), 0, -1):
            score, indices = best[i - 1]
            score += (small[i - 1] & row).total()
            if best[i] is None or score > best[i][0]:
                best[i] = (score, (*indices, j))
    chosen = best[-1][1]
    return dict(enumerate(chosen)) if np < nr else {p: r for r, p in enumerate(chosen)}


def check(facts, xml_path, pdf_path, result):
    """Adds what differs to result. Returns the bars (0-based, file order) that begin a line in the PDF."""
    pairs, measures, nstaff = pdfgate.check(facts, xml_path, result)
    pfacts = facts
    if pdf_path:
        pfacts = dict(facts, pieces=mk.pdf_pieces(pdf_path))
    psys, _ = read(pfacts)
    # some engravers draw rests as shapes, not music-font signs: then rests aren't compared
    # (per kind of rest: Weelkes' whole rests and Vásquez's breve rests are shapes)
    rests_seen = {g[0] for p in pfacts["pages"] for g in p["glyphs"] if 0xE4E0 <= g[0] <= 0xE4FF}
    ottavas_seen = any(g[0] in OTTAVA_NUM for p in pfacts["pages"] for g in p["glyphs"])
    tuplets_seen = any(
        0xE880 <= g[0] <= 0xE88F for p in pfacts["pages"] for g in p["glyphs"]
    )  # else printed as words
    breves_seen = any(
        g[0] in pdfgate.BREVE for p in pfacts["pages"] for g in p["glyphs"]
    )  # else drawn as shapes
    # a kind some engravers draw as shapes or words: compared only when this PDF draws it as characters
    tempo_seen = any(
        0xE1D0 <= g[0] <= 0xE1E6 or 0xECA0 <= g[0] <= 0xECBF for p in pfacts["pages"] for g in p["glyphs"]
    )  # else in a text font
    shown_kinds = {
        "tuplet number": tuplets_seen,
        "breve head": breves_seen,
        "octave sign": ottavas_seen,
        "tempo note": tempo_seen,
    }

    bar_diffs = []  # (line, where, staff, missing, extra): emitted at the end
    gap_diffs = {}  # gap index -> (where, missing, extra)
    flagged = defaultdict(set)  # staff -> measures where the PDF has flags and the file beams
    beamed = defaultdict(set)  # and the other way round

    def gap_cmp(k, where, pc, rc):
        pc = Counter({key: n for key, n in pc.items() if comparable([key])})
        rc = Counter({key: n for key, n in rc.items() if comparable([key])})
        gap_diffs[k] = (where, pc - rc, rc - pc)

    def comparable(o):
        k = o[0][0]
        if k == "rest":
            return o[0][1] in rests_seen
        return shown_kinds.get(k, True)

    starts = sorted({min(j for bi, j in v) for v in pairs.values() if v})
    svgs = engrave.render(xml_path, set(starts))
    rfacts = engrave.svg_facts(svgs)
    rfacts["pieces"] = mk.svg_pieces(svgs, engrave.SCALE)
    rsys, _ = read(rfacts)
    # rendered bars to file measures: the renderer draws every measure, in order, and says where
    rbar_of = {}
    j0 = 0
    for r, fs in zip(rsys, rfacts["systems"], strict=False):
        ms = fs["measures"]
        for bi, (a, b) in enumerate(r["bars"]):
            c = (a + b) / 2
            k = next((k for k, m in enumerate(ms) if m["x0"] <= c < m["x1"]), None)
            if k is not None:
                rbar_of[(r["i"], bi)] = j0 + k
        j0 += len(ms)
    j = j0
    if j != len(measures):
        result.p0.append(
            Problem(
                "render",
                [],
                [],
                None,
                f"E4: the rendering shows {j} bars for the file's {len(measures)} measures; "
                f"the comparison may be off",
            )
        )
    m_to_r = {}
    for r, jj in rbar_of.items():
        m_to_r.setdefault(jj, r)  # the bar itself, not the next line's signature printed after its barline
    for s in psys:
        bars = pairs.get(s["i"], [])
        if not bars:
            continue
        # A PDF line may span several rendered systems with different hidden
        # staves. Keep local geometry indices separate from score staff IDs.
        rs_list = [m_to_r.get(jj) for bi, jj in bars]
        by_line = defaultdict(list)
        for (bi, _), r in zip(bars, rs_list, strict=True):
            if r:
                by_line[r[0]].append((bi, r[1]))
        mappings = {}
        for line, aligned in by_line.items():
            ids = rfacts["systems"][line]["staff_ids"]
            # Fall back to local order and head matching if the renderer
            # omitted staff numbers or did not give an ordered subset.
            if any(k is None or not 0 <= k < nstaff for k in ids) or ids != sorted(set(ids)):
                ids = None
            matched = _staff_pairs(s, rsys[line], aligned, ids, nstaff)
            rmap = dict(enumerate(ids if ids is not None else range(len(rsys[line]["staves"]))))
            mappings[line] = matched, {p: rmap[rp] for p, rp in matched.items()}, rmap
        for (bi, jj), r in zip(bars, rs_list, strict=True):
            if not r:
                continue
            rsm = rsys[r[0]]
            matched, pmap, rmap = mappings[r[0]]
            shown = set(pmap.values())
            # A silent staff may disappear. Printed music on an unmatched
            # staff is a discrepancy, not a reason to stop checking the file.
            for p in range(len(s["staves"])):
                if p not in matched and any(
                    kind in ("head", "breve head") and sts[0] == p
                    for kind, _, _, _, _, sts in s["signs"].get(bi, [])
                ):
                    result.p1.append(
                        Problem(
                            "notes",
                            [jj + 1],
                            [p + 1] if len(s["staves"]) == nstaff else [],
                            s["page"],
                            f"measure {measures[jj]['number']}: PDF staff {p + 1} has notes but no rendered staff",
                        )
                    )
            ps = bar_signs(s, bi, pmap)
            rr = [(o, x) for o, x in bar_signs(rsm, r[1], rmap) if o[0][3] in shown]
            ps = _without_equivalent_rests(ps, rr, measures[jj]["rest_lengths"])
            ps = [(o, x) for o, x in ps if comparable(o)]
            rr = [(o, x) for o, x in rr if comparable(o)]
            sp_ = s["staves"][0]["sp"]
            missing, extra = match(unison(ps, sp_), unison(rr, rsm["staves"][0]["sp"]))
            # If the draft skipped a silent opening bar, its system signatures
            # move to the next bar. Only cancel signs actually printed there
            # in the omitted opening, never accidentals belonging to notes.
            skipped_opening = s["opening_rest"] and bi > 0 and bi == bars[0][0]
            if skipped_opening or jj in pfacts.get("range_starts", ()):
                # Verovio restates the signature at a selection boundary.
                # Exempt only surplus rendered signature glyphs. Accidentals
                # attached to notes, and missing printed signs, still count.
                implied = Counter(
                    opts[0] for opts, x in rr if (r[1], x, *opts[0][:2]) in rsm["signature_glyphs"]
                )
                if skipped_opening and jj not in pfacts.get("range_starts", ()):
                    implied &= Counter(opts[0] for opts, _ in bar_signs(s, 0, pmap))
                extra -= implied
            # house style: a dot or a rest shared by two voices, or printed for each
            for k in list(missing):
                if k[0] in ("dot", "rest") and any(o[0] == k for o, x in rr):
                    del missing[k]
            for k in list(extra):
                if k[0] in ("dot", "rest") and any(o[0] == k for o, x in ps):
                    del extra[k]

            bar_rests = {o[0][3] for o, x in rr if o[0][0] == "bar rest"}
            for k in list(missing):  # the PDF's whole or breve rest for a full bar: the file's full-bar rest
                if k[0] == "rest" and k[1] in (0xE4E2, 0xE4E3) and k[3] in bar_rests:
                    del missing[k]
            for k in list(extra):
                if k[0] == "bar rest":
                    del extra[k]

            def twin(items, k, sp):  # a unison printed as two heads side by side, the same note
                xs = sorted(x for o, x in items if o[0] == k)
                return any(b - a < 2.0 * sp for a, b in zip(xs, xs[1:], strict=False))

            for k in list(missing):  # one reading merged the twins, the other didn't
                if k[0] == "head" and twin(ps, k, sp_) and any(o[0] == k for o, x in rr):
                    del missing[k]
            for k in list(extra):
                if k[0] == "head" and twin(rr, k, rsm["staves"][0]["sp"]) and any(o[0] == k for o, x in ps):
                    del extra[k]
            # flags on one page, beams on the other, on notes of the same length
            pt, rt = tail_counts(s, bi), tail_counts(rsm, r[1])
            alike = {pmap[p] for p, rp in matched.items() if pt and rt and pt[p] == rt[rp]}
            for side, drawn in ((missing, flagged), (extra, beamed)):
                for k in list(side):
                    if k[0] == "flag" and (k[3] in alike or alike == shown):
                        drawn[k[3]].add(jj)
                        del side[k]
            where = f"measure {measures[jj]['number']} (PDF page {s['page']} line {s['i'] + 1} bar {bi + 1})"
            by_staff = defaultdict(lambda: [Counter(), Counter()])
            for k, n in missing.items():
                by_staff[k[3]][0][k] += n
            for k, n in extra.items():
                by_staff[k[3]][1][k] += n
            for k, (mi, ex) in sorted(by_staff.items()):
                bar_diffs.append((s["i"], jj, where, k, mi, ex))
            # order: the same heads, left to right
            for p, rp in matched.items():
                k = pmap[p]
                if any(kk[3] == k for kk in list(missing) + list(extra)):
                    continue
                po = head_order(s, bi, p, k)
                ro = head_order(rsm, r[1], rp, k)
                if po != ro and Counter(po) == Counter(ro):
                    result.p1.append(
                        Problem(
                            "notes",
                            [jj + 1],
                            [k + 1],
                            s["page"],
                            f"{where} staff {k + 1}: the notes are in another order than printed",
                        )
                    )
            for p, rp in matched.items():
                k = pmap[p]
                bp = beam_counts(s, bi, p)
                br = beam_counts(rsm, r[1], rp)
                same_heads = Counter(head_order(s, bi, p, k)) == Counter(head_order(rsm, r[1], rp, k))
                sp_s, sr = stem_counts(s, bi, p), stem_counts(rsm, r[1], rp)
                if sp_s != sr and len(sp_s) == len(sr) and same_heads:
                    result.p1.append(
                        Problem(
                            "stems",
                            [jj + 1],
                            [k + 1],
                            s["page"],
                            f"measure {measures[jj]['number']} staff {k + 1} (PDF page {s['page']} line {s['i'] + 1} "
                            f"bar {bi + 1}): stems per note printed {sp_s}, the file's {sr}",
                        )
                    )
                if bp != br and len(bp) == len(br) and same_heads and k not in alike:
                    result.p1.append(
                        Problem(
                            "stems",
                            [jj + 1],
                            [k + 1],
                            s["page"],
                            f"measure {measures[jj]['number']} staff {k + 1} (PDF page {s['page']} line {s['i'] + 1} "
                            f"bar {bi + 1}): beams per note printed {bp}, the file's {br}",
                        )
                    )
        # per line: hairpins, curves, octave signs
        rlines = sorted(by_line)
        if len(rlines) == 1 and pdf_path:  # E8+E9: lines and curves, none named
            rl = rlines[0]
            matched, pmap, rmap = mappings[rl]
            visible = set(matched.values())
            pj = dict(bars)  # both sides' bars as file measures
            to_j = lambda e, f: (f(e[0]), e[1], e[2])
            pm = [
                dict(
                    m,
                    staff=pmap[m["staff"]],
                    staves={pmap[k] for k in m["staves"] if k in pmap},
                    a=to_j(m["a"], pj.get),
                    b=to_j(m["b"], pj.get),
                    la=to_j(m["la"], pj.get),
                    lb=to_j(m["lb"], pj.get),
                )
                for m in s["marks"]
                if m["staff"] in pmap
            ]

            def rj(bi, rl=rl):
                return rbar_of.get((rl, bi))

            rm = [
                dict(
                    m,
                    staff=rmap[m["staff"]],
                    staves={rmap[k] for k in m["staves"]},
                    a=to_j(m["a"], rj),
                    b=to_j(m["b"], rj),
                    la=to_j(m["la"], rj),
                    lb=to_j(m["lb"], rj),
                )
                for m in rsys[rl]["marks"]
                if m["staves"] & visible
            ]
            miss, extra = match_marks(pm, rm)
            num = lambda e: measures[e[0]]["number"] if e[0] is not None else "?"
            for side, ms in (("printed but not in the file", miss), ("in the file but not printed", extra)):
                for m in ms:
                    a_, b_ = m["a"], m["b"]
                    span = (
                        f"measure {num(a_)}, from note column {a_[1] + 1} to {b_[1] + 1}"
                        if a_[0] == b_[0]
                        else f"from measure {num(a_)} note column {a_[1] + 1} to measure {num(b_)} note column {b_[1] + 1}"
                    )
                    ends = [e[0] + 1 for e in (a_, b_) if e[0] is not None]
                    span_bars = list(range(min(ends), max(ends) + 1)) if ends else []
                    result.p2.append(
                        Problem(
                            "marks",
                            span_bars,
                            [m["staff"] + 1],
                            s["page"],
                            f"[marks] staff {m['staff'] + 1} {span} (PDF page {s['page']} line {s['i'] + 1}): "
                            f"a {m['shape']} line {side}",
                        )
                    )
        # signs set apart between two lines: compared per gap, above this line
        if rlines:
            gap_cmp(
                s["i"],
                f"between PDF lines {s['i']} and {s['i'] + 1} (page {s['page']})"
                if s["i"]
                else f"above the first line (page {s['page']})",
                s["gap_above"],
                rsys[rlines[0]]["gap_above"],
            )
    if psys and rsys:
        gap_cmp(
            len(psys),
            "below the last line",
            psys[-1].get("gap_below", Counter()),
            rsys[-1].get("gap_below", Counter()),
        )
    # a sign not on a note that one page draws near the staff and the other further out, in the gap
    # next to that line: the same sign. Pair them up before reporting.
    for line, _jj, _where, _k, mi, ex in bar_diffs:
        for g in (line, line + 1):
            if g not in gap_diffs:
                continue
            _, gmi, gex = gap_diffs[g]
            for mine, theirs in ((mi, gex), (ex, gmi)):
                for key in list(mine):
                    if key[0] in FREE:
                        gk = (key[0], key[1], None, None)
                        n = min(mine[key], theirs[gk])
                        if n:
                            mine[key] -= n
                            theirs[gk] -= n
                mine += Counter()  # drop the zeros
                theirs += Counter()
    for line, jj, where, k, mi, ex in bar_diffs:
        if mi or ex:
            result.p1.append(
                Problem(
                    "signs",
                    [jj + 1],
                    [k + 1],
                    psys[line]["page"],
                    f"{where} staff {k + 1}: printed but not in the file "
                    f"[{', '.join(_fmt(mi))}]; in the file but not printed [{', '.join(_fmt(ex))}]",
                )
            )
    ways = (("separate flags", "beams", flagged), ("beams", "separate flags", beamed))
    result.p2[:0] = [  # first of the warnings: one line for the whole score
        Problem(
            "flags",
            sorted({jj + 1 for js in drawn.values() for jj in js}),
            sorted(k + 1 for k in drawn),
            None,
            f"the PDF prints {printed} where the file has {has}, on notes of the same length: "
            + "; ".join(f"staff {k + 1} measures {_ranges(js, measures)}" for k, js in sorted(drawn.items())),
        )
        for printed, has, drawn in ways
        if drawn
    ]
    for g, (where, mi, ex) in sorted(gap_diffs.items()):
        if mi or ex:
            result.p1.append(
                Problem(
                    "signs",
                    [],
                    [],
                    psys[min(g, len(psys) - 1)]["page"],
                    f"{where}: printed but not in the file [{', '.join(_fmt(mi))}]; "
                    f"in the file but not printed [{', '.join(_fmt(ex))}]",
                )
            )
    return starts


def _ranges(js, measures):
    """The measures' own numbers: 2-3, 6, 9-15."""
    runs = []
    for j in sorted(js):
        if runs and j == runs[-1][1] + 1:
            runs[-1][1] = j
        else:
            runs.append([j, j])
    name = lambda j: str(measures[j]["number"])
    return ", ".join(name(a) if a == b else f"{name(a)}-{name(b)}" for a, b in runs)


def _fmt(c):
    return [
        label(k[0], k[1], k[2]) + (f" x{n}" if n > 1 else "")
        for k, n in sorted(c.items(), key=lambda kv: str(kv[0]))
    ]
