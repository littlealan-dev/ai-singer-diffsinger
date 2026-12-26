"""Printed long rests, written out: one sign with a number stands for that many bars of rest.

The PDF reader gives the score that many bars, each with its rest, so the facts from the PDF
that the checks compare it with are given the same. The rule for what is a long rest is the
reader's own (fm-vector, read.rs: multi_rests, old_style_rest and rest_count): on every staff of
the line, in a bar with no note, either
- a thick bar along the middle line, more than four spaces long; or
- old-style rests of four, two and one bars side by side, which add up to the number;
with a number centred over or under it, in any font.
"""

from .pdfgate import HEAD_KIND, bar_edges

WHOLE_REST = 0xE4E3
REST_BARS = {0xE4E1: 4, 0xE4E2: 2, WHOLE_REST: 1}
ZEROS = (0x30, 0xF030, 0xE080, 0xE880)  # the digit 0 of a text, a symbol font, a time signature, a tuplet


def _digit(code):
    return next((str(code - zero) for zero in ZEROS if 0 <= code - zero <= 9), None)


def _numbers(pg, x0, x1, sp):
    """The numbers between x0 and x1, each with its place and the glyphs or words that make it up."""
    pieces = [(_digit(g[0]), g) for g in pg["glyphs"] if _digit(g[0])]
    pieces += [(w[0], w) for w in pg["words"] if w[0].isascii() and w[0].isdigit()]
    numbers = []
    for text, item in sorted(pieces, key=lambda p: p[1][1]):
        _, left, right, y = item[:4]
        if not (x0 < left and right < x1):
            continue
        # digits side by side are one number
        n = next((n for n in numbers if abs(y - n["y"]) < 0.3 * sp and left - n["right"] < 0.7 * sp), None)
        if n is None:
            numbers.append(dict(text=text, left=left, right=right, y=y, items=[item]))
            continue
        if left - n["items"][-1][1] >= 0.3 * sp:  # (else one digit drawn twice, for weight)
            n.update(text=n["text"] + text, right=right)
        n["items"].append(item)
    return [n for n in numbers if len(n["text"]) <= 3]


def _sign(staff, pg, inside, a, b, sp):
    """A staff's long rest between two barlines: its left and right, the bars its shape alone says
    (a thick bar's: none), and the items it is drawn with."""
    middle = (staff["top"] + staff["bottom"]) / 2
    shapes = [(s[0], s[1], min(s[2:]), max(s[2:]), s) for s in pg.get("beams", ())]
    shapes += [(h[0], h[1], h[2] - h[3] / 2, h[2] + h[3] / 2, h) for h in pg.get("hlines", ())]
    for x0, x1, y0, y1, shape in shapes:
        long = a < x0 and x1 < b and x1 - x0 > 4 * sp
        if long and 0.5 * sp < y1 - y0 < 1.5 * sp and abs((y0 + y1) / 2 - middle) < 0.5 * sp:
            strokes = [  # the short upright strokes at its ends
                v
                for v in pg["vlines"]
                if x0 - 0.2 * sp <= v[0] <= x1 + 0.2 * sp and staff["top"] < v[1] and v[2] < staff["bottom"]
            ]
            return x0, x1, None, [shape, *strokes]
    rests = [g for g in inside if g[0] in REST_BARS and staff["top"] - sp < g[3] < staff["bottom"] + sp]
    bars = sum(REST_BARS[g[0]] for g in rests)
    if bars > 1:
        return min(g[1] for g in rests), max(g[2] for g in rests), bars, rests
    return None


def _long_rest(staves, pg, a, b, sp):
    """The long rest between two barlines: its left, right and count, and the items it is drawn with."""
    top, bottom = staves[0]["top"] - 5 * sp, staves[-1]["bottom"] + 5 * sp
    inside = [g for g in pg["glyphs"] if a <= (g[1] + g[2]) / 2 < b and top < g[3] < bottom]
    if any(g[0] in HEAD_KIND for g in inside):
        return None
    signs = [_sign(st, pg, inside, a, b, sp) for st in staves]
    if not all(signs):
        return None
    x0, x1, bars, _ = signs[0]
    aside = 2 * sp if bars else 0  # the old-style rests can be narrower than their number
    numbers = []
    for n in _numbers(pg, x0 - aside, x1 + aside, sp):
        over = any(st["top"] - 5 * sp < n["y"] < st["top"] + 0.5 * sp for st in staves)
        under = any(st["bottom"] - 0.5 * sp < n["y"] < st["bottom"] + 5 * sp for st in staves)
        off = abs(n["left"] + n["right"] - x0 - x1) / 2
        if off < sp and (over or under):
            numbers.append((not over, off, n))
    if not numbers:
        return None
    text = min(numbers, key=lambda n: n[:2])[2]["text"]
    if int(text) < 1 or bars not in (None, int(text)):
        return None
    drawn = [item for sign in signs for item in sign[3]]
    drawn += [item for _, _, n in numbers if n["text"] == text for item in n["items"]]
    return x0, x1, int(text), drawn


def write_out(facts):
    """The facts with each long rest as its bars' whole rests, and its place on its line, which
    `pdf_layout` cuts into that many bars. The facts given are left as they are."""
    pages = {p["page"]: p for p in facts["pages"]}
    # Some engravers draw whole rests as shapes, and then rests aren't compared: none is added.
    shown = any(g[0] == WHOLE_REST for p in facts["pages"] for g in p["glyphs"])
    drawn, rests = set(), {}
    systems = []
    for s in facts["systems"]:
        pg = pages[s["page"]]
        staves, _, _, edges = bar_edges(s, pg)
        sp = staves[0]["sp"]
        found = []
        for a, b in zip(edges, edges[1:], strict=False):
            sign = _long_rest(staves, pg, a, b, sp)
            if sign is None:
                continue
            x0, x1, count, items = sign
            found.append([x0, x1, count])
            drawn.update(map(id, items))
            added = rests.setdefault(s["page"], [])
            for st in staves if shown else ():
                for k in range(count):
                    x = x0 + (k + 0.5) * (x1 - x0) / count
                    y = st["top"] + st["sp"]  # a whole rest hangs from the second line
                    added.append([WHOLE_REST, x - 0.5 * sp, x + 0.5 * sp, y, 4 * sp])
        systems.append(dict(s, long_rests=found) if found else s)
    if not rests:
        return facts
    written = []
    for pg in facts["pages"]:
        if pg["page"] in rests:
            pg = {k: [i for i in v if id(i) not in drawn] if isinstance(v, list) else v for k, v in pg.items()}
            pg["glyphs"] += rests[pg["page"]]
        written.append(pg)
    return dict(facts, pages=written, systems=systems)
