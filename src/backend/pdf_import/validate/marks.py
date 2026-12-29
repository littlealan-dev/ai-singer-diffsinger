"""SIG-246 E8+E9 (2026-12-18): every line and curve drawn on a page, read the same way from the
PDF and from Verovio's SVG, with no name given to any of them.

- pdf_pieces(pdf_path): {page: [piece]} from every path object pdfium sees (forms included).
- svg_pieces(svgs): {page: [piece]} from every path, polyline, polygon, line and rect in the SVG,
  each with the renderer's classes (used only to leave out the staff's own drawings).
- A piece: {"pts": [(x, y)...] on-curve and sampled curve points, page coordinates, y down;
  "curved": bool, "filled": bool, "dashed": bool, "w": stroke width, "cls": set()}.
- marks(pieces, sp): pieces that touch joined into marks, each described by its box and its
  rough shape: curved or straight; for straight, whether its ends meet at the left, the right
  or neither; solid or dashed.

The rule for curved: a curve segment whose control points stand more than a tenth of a staff
space off the line between its ends, or a chain of five or more short lines that bends more than
a quarter of a staff space (a curve drawn as many small lines).
"""

import ctypes
from threading import Lock
import math
import re

import pypdfium2 as pdfium
import pypdfium2.raw as pr
from lxml import etree

SVG = "{http://www.w3.org/2000/svg}"


def _bez(p0, p1, p2, p3, n=4):
    out = []
    for k in range(1, n + 1):
        t = k / n
        u = 1 - t
        out.append(
            (
                u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
                u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1],
            )
        )
    return out


def _off_line(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < 1e-9:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    return abs(dx * (a[1] - p[1]) - dy * (a[0] - p[0])) / n


def _piece(subpath, filled, stroked, w, dashed, cls, unit):
    """subpath: [("M"|"L"|"C", points...)] in page units. unit: what a tenth of a staff space is
    measured against later (kept as raw bend values here)."""
    pts, cbend = [], 0.0
    cur = None
    for op, *ps in subpath:
        if op == "M" or op == "L":
            cur = ps[0]
            pts.append(cur)
        elif op == "C" and cur is not None:
            c1, c2, end = ps
            cbend = max(cbend, _off_line(c1, cur, end), _off_line(c2, cur, end))
            pts.extend(_bez(cur, c1, c2, end))
            cur = end
    if len(pts) < 2:
        return None
    lines = sum(1 for op, *_ in subpath if op == "L")
    closed = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-3
    pbend = 0
    if lines >= 5 and not closed and not filled:  # an open chain of lines: how far it strays from its chord
        pbend = max(_off_line(p, pts[0], pts[-1]) for p in pts)
    elif (
        lines >= 8 and closed
    ):  # a closed outline of lines (a tie drawn as a lens): from the line between its tips
        a_, b_ = max(
            ((p, q) for i, p in enumerate(pts) for q in pts[i + 1 :]),
            key=lambda pq: math.hypot(pq[0][0] - pq[1][0], pq[0][1] - pq[1][1]),
        )
        bend = max(_off_line(p, a_, b_) for p in pts)
        if math.hypot(a_[0] - b_[0], a_[1] - b_[1]) >= 4 * bend:  # long and thin, not a box
            pbend = bend
    return {
        "pts": pts,
        "cbend": cbend,
        "pbend": pbend,
        "filled": filled,
        "stroked": stroked,
        "w": w,
        "dashed": dashed,
        "cls": cls,
    }


# ---------------------------------------------------------------- PDF
def _objs(count, get, parent=(1, 0, 0, 1, 0, 0)):
    for i in range(count()):
        o = get(i)
        m = pr.FS_MATRIX()
        pr.FPDFPageObj_GetMatrix(o, ctypes.byref(m))
        a, b, c, d, e, f = m.a, m.b, m.c, m.d, m.e, m.f
        A, B, C, D, E, F = parent
        M = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)
        t = pr.FPDFPageObj_GetType(o)
        if t == pr.FPDF_PAGEOBJ_FORM:
            yield from _objs(
                lambda o=o: pr.FPDFFormObj_CountObjects(o), lambda j, o=o: pr.FPDFFormObj_GetObject(o, j), M
            )
        elif t == pr.FPDF_PAGEOBJ_PATH:
            yield o, M


# PDFium calls must not overlap between requests.
_pdfium_lock = Lock()


def pdf_pieces(pdf_path):
    with _pdfium_lock, pdfium.PdfDocument(pdf_path) as pdf:
        return _read_pages(pdf)


def _read_pages(pdf):
    out = {}
    for pno in range(len(pdf)):
        page = pdf[pno]
        H = page.get_height()
        pieces = []
        for o, M in _objs(
            lambda page=page: pr.FPDFPage_CountObjects(page.raw),
            lambda i, page=page: pr.FPDFPage_GetObject(page.raw, i),
        ):
            fm, st = ctypes.c_int(), ctypes.c_int()
            pr.FPDFPath_GetDrawMode(o, ctypes.byref(fm), ctypes.byref(st))
            wv = ctypes.c_float()
            pr.FPDFPageObj_GetStrokeWidth(o, ctypes.byref(wv))
            scale = math.sqrt(abs(M[0] * M[3] - M[1] * M[2])) or 1
            dashed = pr.FPDFPageObj_GetDashCount(o) > 0

            def tr(x, y, M=M, H=H):
                return (x * M[0] + y * M[2] + M[4], H - (x * M[1] + y * M[3] + M[5]))

            sub, pend = [], []
            n = pr.FPDFPath_CountSegments(o)
            for j in range(n):
                sg = pr.FPDFPath_GetPathSegment(o, j)
                x, y = ctypes.c_float(), ctypes.c_float()
                pr.FPDFPathSegment_GetPoint(sg, ctypes.byref(x), ctypes.byref(y))
                p = tr(x.value, y.value)
                kind = pr.FPDFPathSegment_GetType(sg)
                if kind == pr.FPDF_SEGMENT_MOVETO:
                    if len(sub) > 1:
                        pieces.append(
                            _piece(sub, fm.value != 0, bool(st.value), wv.value * scale, dashed, set(), 1)
                        )
                    sub, pend = [("M", p)], []
                elif kind == pr.FPDF_SEGMENT_LINETO:
                    sub.append(("L", p))
                elif kind == pr.FPDF_SEGMENT_BEZIERTO:
                    pend.append(p)
                    if len(pend) == 3:
                        sub.append(("C", *pend))
                        pend = []
                if pr.FPDFPathSegment_GetClose(sg) and sub:
                    sub.append(("L", sub[0][1]))
            if len(sub) > 1:
                pieces.append(_piece(sub, fm.value != 0, bool(st.value), wv.value * scale, dashed, set(), 1))
        out[pno + 1] = dedupe([p for p in pieces if p])
    return out


def dedupe(pieces):
    """One outline drawn twice (filled, then stroked round it) is one piece, filled."""
    seen = {}
    for p in pieces:
        key = tuple((round(x, 1), round(y, 1)) for x, y in p["pts"])
        if key in seen:
            seen[key]["filled"] = seen[key]["filled"] or p["filled"]
        else:
            seen[key] = p
    return list(seen.values())


# ---------------------------------------------------------------- SVG (Verovio)
def _classes(el):
    return set((el.get("class") or "").split())


def _parse_d(d, k):
    toks = re.findall(r"[MLCZmlcz]|-?\d+(?:\.\d+)?(?:e-?\d+)?", d or "")
    sub, subs, op, nums = [], [], None, []

    def flush():
        nonlocal nums
        if op in ("M", "L"):
            for i in range(0, len(nums) - 1, 2):
                sub.append((op if i == 0 or op == "L" else "L", (nums[i] * k, nums[i + 1] * k)))
        elif op == "C":
            for i in range(0, len(nums) - 5, 6):
                sub.append(
                    (
                        "C",
                        (nums[i] * k, nums[i + 1] * k),
                        (nums[i + 2] * k, nums[i + 3] * k),
                        (nums[i + 4] * k, nums[i + 5] * k),
                    )
                )
        nums = []

    for t in toks:
        if t in "MLCZmlcz":
            flush()
            if t in "Mm" and sub:
                subs.append(sub)
                sub = []
            if t in "Zz" and sub:
                sub.append(("L", sub[0][1]))
            op = t.upper()
        else:
            nums.append(float(t))
    flush()
    if sub:
        subs.append(sub)
    return subs


def svg_pieces(svgs, scale):
    out = {}
    for pno, svg in enumerate(svgs, 1):
        root = etree.fromstring(svg.encode())
        pieces = []
        stack = [(root, set())]
        while stack:
            node, inh = stack.pop()
            for ch in node:
                if not isinstance(ch.tag, str):
                    continue
                tag = ch.tag.replace(SVG, "")
                cls = inh | _classes(ch)
                if tag in ("g", "svg"):
                    stack.append((ch, cls))
                    continue
                if tag in (
                    "use",
                    "text",
                    "tspan",
                    "ellipse",
                    "circle",
                    "defs",
                    "symbol",
                    "desc",
                    "title",
                    "style",
                ):
                    continue
                parent_cls = _classes(ch.getparent())
                if tag == "path" and "staff" in parent_cls:
                    cls = cls | {"staff line"}
                filled = (ch.get("fill") not in (None, "none")) and tag != "line"
                stroked = ch.get("stroke") not in (None, "none") or tag in ("line", "polyline")
                w = float(ch.get("stroke-width") or 0) * scale
                dashed = bool(ch.get("stroke-dasharray"))
                if tag == "path":
                    if ch.get("fill") is None and ch.get("stroke") is None:
                        filled = True  # SVG's default: filled black
                    for sub in _parse_d(ch.get("d"), scale):
                        if len(sub) > 1:
                            pieces.append(_piece(sub, filled, stroked, w, dashed, cls, scale))
                elif tag in ("polyline", "polygon"):
                    v = [float(t) for t in re.findall(r"-?\d+(?:\.\d+)?", ch.get("points") or "")]
                    pts = [(v[i] * scale, v[i + 1] * scale) for i in range(0, len(v) - 1, 2)]
                    sub = [("M", pts[0])] + [("L", p) for p in pts[1:]] if pts else []
                    if tag == "polygon" and pts:
                        sub.append(("L", pts[0]))
                        filled = ch.get("fill") != "none"
                    if len(sub) > 1:
                        pieces.append(_piece(sub, filled, stroked, w, dashed, cls, scale))
                elif tag == "line":
                    a = (float(ch.get("x1", 0)) * scale, float(ch.get("y1", 0)) * scale)
                    b = (float(ch.get("x2", 0)) * scale, float(ch.get("y2", 0)) * scale)
                    pieces.append(_piece([("M", a), ("L", b)], False, True, w, dashed, cls, scale))
                elif tag == "rect":
                    x, y = float(ch.get("x", 0)) * scale, float(ch.get("y", 0)) * scale
                    rw, rh = float(ch.get("width", 0)) * scale, float(ch.get("height", 0)) * scale
                    pts = [(x, y), (x + rw, y), (x + rw, y + rh), (x, y + rh), (x, y)]
                    pieces.append(
                        _piece(
                            [("M", pts[0])] + [("L", p) for p in pts[1:]], True, False, 0, dashed, cls, scale
                        )
                    )
        out[pno] = [p for p in pieces if p]
    return out


# ---------------------------------------------------------------- pieces into marks
def box(p):
    xs = [q[0] for q in p["pts"]]
    ys = [q[1] for q in p["pts"]]
    return min(xs), min(ys), max(xs), max(ys)


def area(p):
    pts = p["pts"]
    return abs(sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1] for i in range(len(pts)))) / 2


def is_curved(p, sp):
    x0, y0, x1, y1 = box(p)
    return p["cbend"] > 0.1 * sp or p["pbend"] > 0.25 * sp


def _dir(p, at_start):
    """The direction a piece leaves one of its ends."""
    pts = p["pts"]
    a = pts[0] if at_start else pts[-1]
    for q in pts[1:] if at_start else pts[-2::-1]:
        if math.hypot(q[0] - a[0], q[1] - a[1]) > 1e-6:
            return (q[0] - a[0], q[1] - a[1])
    return (0.0, 0.0)


def _angle(u, v):
    nu, nv = math.hypot(*u), math.hypot(*v)
    if nu < 1e-9 or nv < 1e-9:
        return 0.0
    c = max(-1.0, min(1.0, (u[0] * v[0] + u[1] * v[1]) / (nu * nv)))
    return math.degrees(math.acos(c))


def join(pieces, sp):
    """Pieces that touch (an end of one within 0.3 staff space of a point of the other) are one
    mark; so are short straight pieces in one line with gaps under a staff space (a dashed line
    drawn as dashes)."""
    n = len(pieces)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ends = [(p["pts"][0], p["pts"][-1]) for p in pieces]
    boxes = [box(p) for p in pieces]
    order = sorted(range(n), key=lambda i: boxes[i][0])
    for a_i, i in enumerate(order):
        bi = boxes[i]
        for j in order[a_i + 1 :]:
            bj = boxes[j]
            if bj[0] > bi[2] + 1.0 * sp:
                break
            if bj[1] > bi[3] + 1.0 * sp or bi[1] > bj[3] + 1.0 * sp:
                continue
            ci, cj = is_curved(pieces[i], sp), is_curved(pieces[j], sp)
            if ci or cj:  # a curve drawn in pieces: any touch
                touch = any(
                    math.hypot(e[0] - q[0], e[1] - q[1]) < 0.3 * sp for e in ends[i] for q in pieces[j]["pts"]
                ) or any(
                    math.hypot(e[0] - q[0], e[1] - q[1]) < 0.3 * sp for e in ends[j] for q in pieces[i]["pts"]
                )
            else:  # straight pieces: ends that meet at an angle (a hairpin's tip, a bracket's corner),
                # not two marks that only run into each other end to end, nor two upright hooks side by side
                touch = False
                up = lambda b: b[3] - b[1] > b[2] - b[0]
                if up(bi) and up(bj):
                    continue
                for si_, e in ((True, ends[i][0]), (False, ends[i][1])):
                    for sj_, f in ((True, ends[j][0]), (False, ends[j][1])):
                        u, v = _dir(pieces[i], si_), _dir(pieces[j], sj_)
                        upright = abs(u[1]) > abs(u[0]) and abs(v[1]) > abs(v[0])  # two hooks side by side
                        if (
                            math.hypot(e[0] - f[0], e[1] - f[1]) < 0.3 * sp
                            and _angle(u, v) < 120
                            and not upright
                        ):
                            touch = True
            dash = False
            if not touch and not is_curved(pieces[i], sp) and not is_curved(pieces[j], sp):
                (a0, a1), (b0, b1) = ends[i], ends[j]
                la, lb = math.hypot(a1[0] - a0[0], a1[1] - a0[1]), math.hypot(b1[0] - b0[0], b1[1] - b0[1])
                par = (
                    _angle((a1[0] - a0[0], a1[1] - a0[1]), (b1[0] - b0[0], b1[1] - b0[1]))
                    if la > 0 and lb > 0
                    else 90
                )
                if la < 1.0 * sp and lb < 1.0 * sp and la > 0 and lb > 0 and min(par, 180 - par) < 20:
                    gap = min(math.hypot(e[0] - q[0], e[1] - q[1]) for e in ends[i] for q in ends[j])
                    col = (
                        _off_line(b0, a0, a1) < 0.3 * sp and _off_line(b1, a0, a1) < 0.3 * sp
                    )  # in line, or along a gentle curve
                    dash = gap < 2.0 * sp and col
            if not touch and not dash and not ci and not cj:
                # a hairpin running on to the next line: two lines one above the other that don't meet,
                # at least one sloping (two level lines are two verses' extenders, not a hairpin)
                (a0, a1), (b0, b1) = ends[i], ends[j]
                ov = min(bi[2], bj[2]) - max(bi[0], bj[0])
                short = min(bi[2] - bi[0], bj[2] - bj[0])
                lying = lambda e0, e1: abs(e1[0] - e0[0]) > 3 * abs(e1[1] - e0[1])
                slope = max(abs(a1[1] - a0[1]), abs(b1[1] - b0[1]))
                if (
                    short > 1.5 * sp
                    and ov > 0.8 * short
                    and lying(a0, a1)
                    and lying(b0, b1)
                    and slope > 0.1 * sp
                    and 0.2 * sp < abs((bi[1] + bi[3]) / 2 - (bj[1] + bj[3]) / 2) < 1.6 * sp
                ):
                    touch = True
            if touch or dash:
                parent[find(i)] = find(j)
                if dash:
                    pieces[i]["dash_joined"] = pieces[j]["dash_joined"] = True
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(pieces[i])
    return list(groups.values())


def describe(group, sp):
    pts = [q for p in group for q in p["pts"]]
    x0, x1 = min(q[0] for q in pts), max(q[0] for q in pts)
    y0, y1 = min(q[1] for q in pts), max(q[1] for q in pts)
    curved = any(is_curved(p, sp) for p in group)
    if not curved and any(p.get("dash_joined") for p in group) and len(group) >= 3:  # dashes along a curve
        a_, b_ = min(pts), max(pts)
        curved = max(_off_line(q, a_, b_) for q in pts) > 0.25 * sp
    meet = "none"
    if not curved and x1 - x0 > 1.0 * sp:
        # where the ends meet, from the lying lines only (a bracket's upright hooks don't count:
        # "<" and ">" differ, a bracket with or without hooks doesn't)
        lying = [
            q
            for p in group
            for a_, b_ in zip(p["pts"], p["pts"][1:], strict=False)
            if abs(b_[0] - a_[0]) >= abs(b_[1] - a_[1])
            for q in (a_, b_)
        ] or pts
        left = [q[1] for q in lying if q[0] <= x0 + 0.5 * sp]
        right = [q[1] for q in lying if q[0] >= x1 - 0.5 * sp]
        left, right = left or [0], right or [0]
        ls, rs = max(left) - min(left), max(right) - min(right)
        if ls < 0.3 * sp and rs > 0.5 * sp:
            meet = "left"
        elif rs < 0.3 * sp and ls > 0.5 * sp:
            meet = "right"
    dashed = any(p["dashed"] or p.get("dash_joined") for p in group)
    shape = (
        ("curved" if curved else "straight")
        + ("" if curved else f", ends meet {meet}")
        + (", dashed" if dashed else "")
    )
    return {"x0": x0, "x1": x1, "y0": y0, "y1": y1, "shape": shape, "n": len(group)}
