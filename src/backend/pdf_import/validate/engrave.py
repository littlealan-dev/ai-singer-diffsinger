"""SIG-246 re-engraving (2026-12-17): renders a MusicXML file with Verovio and reads the result
into the same facts shape as copyist's `sig246_facts` gives for a PDF, so one reader's view
of both pages can be compared.

- render(xml_path, system_starts): SVG pages. system_starts, when given, are the measure
  indexes (0-based, file order) that begin a system: the file's own line and page breaks
  are dropped and these are used, so the rendered systems hold the same bars as the PDF's.
- svg_facts(svgs): {"pages": [...], "systems": [...]} with glyphs, vlines, curves, beams,
  diagonals and staves; each glyph also carries its staff (system-local index) when the
  renderer drew it inside a staff, and every system its measures' x ranges.
- pages(svgs): the same drawing cut into page-shaped SVGs, for the picture the agent looks at.

The sandbox image has a copy of this file (docker/pdf-import-sandbox/picture.py uses it), so it
imports nothing else of ours. After a change here, build that image again.
"""

import re
from fractions import Fraction
from pathlib import Path

from lxml import etree

SCALE = 1 / 30  # Verovio's units to about a PDF point (a staff space of 178 -> ~6)
XL = "{http://www.w3.org/1999/xlink}href"
SVG = "{http://www.w3.org/2000/svg}"
REPEAT_DOT = 0xE044
AUG_DOT = 0xE1E7
ELISION = 0xE551


def _meter_quarters(time):
    """Length in quarters, including additive meters. An unmetered bar has no fixed length."""
    beats = time.findall("beats")
    units = time.findall("beat-type")
    if not beats or len(beats) != len(units):
        return None
    try:
        return sum(
            Fraction(4 * sum(map(int, count.text.split("+"))), int(unit.text))
            for count, unit in zip(beats, units, strict=True)
        )
    except (AttributeError, ValueError, TypeError, ZeroDivisionError):
        return None


def measure_rest_lengths(part):
    """Yield marked rests and their verified length in quarters, or None for an uncertain length."""
    divisions = 1
    meters = {}
    for measure in part.findall("measure"):
        for el in measure:
            if el.tag == "attributes":
                divisions = Fraction(el.findtext("divisions") or divisions)
                for time in el.findall("time"):
                    staff = time.get("number")
                    if staff is None:
                        meters.clear()
                    meters[staff] = _meter_quarters(time)
            elif el.tag == "note" and el.find('rest[@measure="yes"]') is not None:
                length = meters.get(el.findtext("staff") or "1", meters.get(None))
                full = length and Fraction(el.findtext("duration") or 0) == divisions * length
                yield el, length if full else None


def _normalize_measure_rests(part):
    for note, length in measure_rest_lengths(part):
        written = note.find("type")
        if written is None:
            continue
        if length is not None:
            note.remove(written)
            for dot in note.findall("dot"):
                note.remove(dot)
        else:
            # Keep a short or uncertain rest visible at its written length.
            del note.find("rest").attrib["measure"]


def _breaks(xml_path, starts):
    tree = etree.parse(xml_path)
    root = tree.getroot()
    for pr in root.iter("print"):
        for a in ("new-system", "new-page"):
            if a in pr.attrib:
                del pr.attrib[a]
    # E4 counts logical measures. Expand multirests only in the engraving copy,
    # retaining every written measure and other measure-style instructions.
    for rest in root.findall(".//measure-style/multiple-rest"):
        style = rest.getparent()
        style.remove(rest)
        if not len(style):
            style.getparent().remove(style)
    for st in list(
        root.iter("stem")
    ):  # house style: the engraver chooses stem directions (two voices: up and down)
        if st.text in ("up", "down"):
            st.getparent().remove(st)
    for a in root.iter("accidental"):  # house style: an editorial accidental in brackets beside its note
        if a.get("editorial") == "yes":
            del a.attrib["editorial"]
            a.set("parentheses", "yes")
    # house style: a clef, key or time that restates the one in force isn't printed
    for part in root.findall("part"):
        _normalize_measure_rests(part)
        now = {}
        for m in part.findall("measure"):
            for at in m.findall("attributes"):
                for el in list(at):
                    if el.tag == "clef":
                        key = ("clef", el.get("number", "1"))
                        val = (
                            el.findtext("sign"),
                            el.findtext("line"),
                            el.findtext("clef-octave-change") or "0",
                        )
                    elif el.tag == "time":
                        key, val = (
                            ("time", el.get("number", "")),
                            (el.findtext("beats"), el.findtext("beat-type")),
                        )
                    elif el.tag == "key":
                        key, val = (
                            ("key", el.get("number", "")),
                            (el.findtext("fifths"), el.findtext("mode") or ""),
                        )
                    else:
                        continue
                    if now.get(key) == val and el.get("print-object") != "no":
                        at.remove(el)
                    now[key] = val
    if starts is not None:
        for part in root.findall("part"):
            for j, m in enumerate(part.findall("measure")):
                if j in starts and j > 0:
                    pr = m.find("print")
                    if pr is None:
                        pr = etree.Element("print")
                        m.insert(0, pr)
                    pr.set("new-system", "yes")
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode()


def render(xml_path, system_starts=None, page_height=60000):
    import verovio

    # Importing it sets its resource path on that thread only, and another thread may have been first.
    verovio.setDefaultResourcePath(str(Path(verovio.__file__).resolve().parent / "data"))
    verovio.enableLog(verovio.LOG_OFF)
    tk = verovio.toolkit()
    tk.setOptions(
        {
            # one line: with no break to follow, "encoded" would wrap it where the renderer likes
            "breaks": "auto" if system_starts is None else "encoded" if any(system_starts) else "none",
            # Keep the original score staff numbers when silent staves disappear.
            "svgAdditionalAttribute": ["staff@n"],
            "pageWidth": 2400,
            "pageHeight": page_height,
            "adjustPageHeight": True,
            "header": "none",
            "footer": "none",
            "scale": 100,
        }
    )
    if not tk.loadData(_breaks(xml_path, system_starts)):
        raise ValueError("the renderer could not read the file")
    return [tk.renderToSVG(p) for p in range(1, tk.getPageCount() + 1)]


def pages(svgs):
    """The engraving on page-shaped pages, for the agent's picture: each long page is cut between lines of music."""
    facts = svg_facts(svgs)
    parts = []
    for pno, svg in enumerate(svgs, 1):
        outer_w = float(re.search(r'width="([\d.]+)px"', svg).group(1))
        vb = re.search(r'class="definition-scale"[^>]*viewBox="0 0 ([\d.]+) ([\d.]+)"', svg)
        width, height = float(vb.group(1)), float(vb.group(2))
        tops = [
            (st["staves"][0]["lines"][0] / SCALE, st["staves"][-1]["lines"][4] / SCALE)
            for st in facts["systems"]
            if st["page"] == pno
        ]
        cuts = [0.0] + [(tops[i][1] + tops[i + 1][0]) / 2 for i in range(len(tops) - 1)] + [height]
        page_h = width * 1.414
        start = 0
        while start < len(cuts) - 1:
            end = start + 1
            while end < len(cuts) - 1 and cuts[end + 1] - cuts[start] <= page_h:
                end += 1
            y0, h = cuts[start], cuts[end] - cuts[start]
            part = re.sub(
                r'(class="definition-scale"[^>]*viewBox=")0 0 [\d.]+ [\d.]+"',
                rf'\g<1>0 {y0} {width} {h}"',
                svg,
                count=1,
            )
            part = re.sub(
                r'(<svg[^>]*?)height="[\d.]+px"', rf'\g<1>height="{h * outer_w / width}px"', part, count=1
            )
            parts.append(part)
            start = end
    return parts


def _classes(el):
    return set((el.get("class") or "").split())


def _translate(el):
    m = re.search(r"translate\(([-\d.]+),\s*([-\d.]+)\)", el.get("transform") or "")
    if m:
        return float(m.group(1)), float(m.group(2))
    return float(el.get("x", 0)), float(el.get("y", 0))


def _nums(s):
    return [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", s or "")]


def svg_facts(svgs):
    pages, systems = [], []
    for pno, svg in enumerate(svgs, 1):
        root = etree.fromstring(svg.encode())
        glyphs, vlines, curves, beams, diags, stems = [], [], [], [], [], []
        for sysg in root.iter(SVG + "g"):
            if "system" not in _classes(sysg):
                continue
            staff_lines = {}  # staff order in the measure -> (lines, left, right)
            staff_numbers = {}
            measures = []
            for meas in sysg.iter(SVG + "g"):
                if "measure" not in _classes(meas):
                    continue
                mx0, mx1 = 1e18, -1e18
                staves = [g for g in meas if isinstance(g.tag, str) and "staff" in _classes(g)]
                ys_all = []
                for k, stg in enumerate(staves):
                    ls = [p for p in stg if p.tag == SVG + "path"][:5]
                    if len(ls) < 5:
                        continue
                    pts = [_nums(p.get("d")) for p in ls]
                    ys = [p[1] for p in pts]
                    x0, x1 = min(p[0] for p in pts), max(p[2] for p in pts)
                    mx0, mx1 = min(mx0, x0), max(mx1, x1)
                    number = stg.get("data-n", "")
                    staff_numbers[k] = int(number) - 1 if number.isdecimal() else None
                    old = staff_lines.get(k)
                    staff_lines[k] = (ys, min(x0, old[1]) if old else x0, max(x1, old[2]) if old else x1)
                    ys_all.append(ys)
                measures.append({"n": meas.get("id"), "x0": mx0 * SCALE, "x1": mx1 * SCALE, "num": None})
                # every drawn thing in the measure, with the staff it sits in when inside one
                for k, stg in enumerate(staves):
                    _collect(stg, k, glyphs, vlines, curves, beams, diags, stems)
                for g in meas:
                    if isinstance(g.tag, str) and "staff" not in _classes(g):
                        _collect(g, None, glyphs, vlines, curves, beams, diags, stems)
            for el in sysg:  # the system's own lines (its start barline), and the pieces of slurs,
                # ties and hairpins carried over from the line before
                if (
                    isinstance(el.tag, str)
                    and el.tag == SVG + "g"
                    and not ({"measure", "label", "labelAbbr", "grpSym"} & _classes(el))
                    and ({"tie", "slur", "hairpin", "octave", "lv", "dir", "dynam"} & _classes(el))
                ):
                    _collect(el, None, glyphs, vlines, curves, beams, diags, stems)
                if isinstance(el.tag, str) and el.tag == SVG + "path":
                    p = _nums(el.get("d"))
                    if len(p) == 4 and abs(p[0] - p[2]) < 1:
                        vlines.append(
                            [
                                p[0] * SCALE,
                                min(p[1], p[3]) * SCALE,
                                max(p[1], p[3]) * SCALE,
                                float(el.get("stroke-width", 10)) * SCALE,
                            ]
                        )
            st = []
            for k in sorted(staff_lines):
                ys, x0, x1 = staff_lines[k]
                st.append({"lines": [y * SCALE for y in ys], "left": x0 * SCALE, "right": x1 * SCALE})
            if st:
                systems.append(
                    dict(
                        page=pno,
                        staves=st,
                        measures=measures,
                        staff_ids=[staff_numbers[k] for k in sorted(staff_lines)],
                    )
                )
        pages.append(
            {
                "page": pno,
                "width": 6000 * SCALE * 10,
                "stem_w": 0.5,
                "bar_w": 0.8,
                "glyphs": glyphs,
                "words": [],
                "vlines": vlines,
                "curves": curves,
                "hlines": [],
                "beams": beams,
                "diagonals": diags,
                "stems": stems,
            }
        )
    return {"pages": pages, "systems": systems, "rendered": True}


def _collect(el, staff, glyphs, vlines, curves, beams, diags, stems):
    """Everything drawn under el: music-font glyphs (with their kind's class), dots, upright
    lines, curves (slurs, ties), beams and hairpins."""
    stack = [(el, _classes(el))]
    while stack:
        node, inherited = stack.pop()
        for ch in node:
            if not isinstance(ch.tag, str):
                continue
            cls = inherited | _classes(ch)
            tag = ch.tag.replace(SVG, "")
            if tag == "use":
                m = re.match(r"#([0-9A-F]{4})-", ch.get(XL) or "")
                if m:
                    x, y = _translate(ch)
                    sc = _nums(
                        (re.search(r"scale\(([^)]*)\)", ch.get("transform") or "") or [None, "1"])[1] or "1"
                    )
                    size = (sc[0] if sc else 1) * 28
                    glyphs.append(
                        [
                            int(m.group(1), 16),
                            x * SCALE,
                            (x + 210 * size / 20.16) * SCALE,
                            y * SCALE,
                            size,
                            staff,
                            " ".join(sorted(cls)),
                        ]
                    )
            elif tag == "ellipse":
                code = REPEAT_DOT if "barLine" in cls else 0xE4A2 if "artic" in cls else AUG_DOT
                x, y = float(ch.get("cx", 0)), float(ch.get("cy", 0))
                glyphs.append(
                    [code, (x - 40) * SCALE, (x + 40) * SCALE, y * SCALE, 20, staff, " ".join(sorted(cls))]
                )
            elif tag == "tspan" and (ch.text or "").strip():
                for c in ch.text:
                    if 0xE000 <= ord(c) <= 0xF8FF:  # a music-font character inside text (an elision)
                        parent_text = ch
                        while parent_text is not None and parent_text.tag != SVG + "text":
                            parent_text = parent_text.getparent()
                        x = float(parent_text.get("x", 0)) if parent_text is not None else 0
                        y = float(parent_text.get("y", 0)) if parent_text is not None else 0
                        if ord(c) == ELISION:
                            curves.append(
                                [x * SCALE, y * SCALE, (x + 200) * SCALE, y * SCALE, y * SCALE, y * SCALE]
                            )
                        else:
                            glyphs.append(
                                [
                                    ord(c),
                                    x * SCALE,
                                    (x + 210) * SCALE,
                                    y * SCALE,
                                    20,
                                    staff,
                                    " ".join(sorted(cls)),
                                ]
                            )
            elif tag == "path":
                d = ch.get("d") or ""
                p = _nums(d)
                if "C" in d and ({"slur", "tie", "lv"} & cls):
                    xs, ys = p[0::2], p[1::2]
                    curves.append(
                        [
                            min(xs) * SCALE,
                            ys[0] * SCALE,
                            max(xs) * SCALE,
                            ys[-1] * SCALE,
                            min(ys) * SCALE,
                            max(ys) * SCALE,
                        ]
                    )
                elif len(p) == 4 and abs(p[0] - p[2]) < 1 and "stem" in cls:
                    stems.append(
                        [
                            p[0] * SCALE,
                            min(p[1], p[3]) * SCALE,
                            max(p[1], p[3]) * SCALE,
                            float(ch.get("stroke-width", 10)) * SCALE,
                        ]
                    )
                elif (
                    len(p) == 4
                    and abs(p[0] - p[2]) < 1
                    and not ({"stem", "ledgerLines"} & cls)
                    and "staff" not in _classes(ch.getparent())
                ):
                    vlines.append(
                        [
                            p[0] * SCALE,
                            min(p[1], p[3]) * SCALE,
                            max(p[1], p[3]) * SCALE,
                            float(ch.get("stroke-width", 10)) * SCALE,
                        ]
                    )
            elif tag == "polygon" and "beam" in cls:
                p = _nums(ch.get("points"))
                xs, ys = p[0::2], p[1::2]
                x0, x1 = min(xs), max(xs)
                yl = [y for x, y in zip(xs, ys, strict=False) if abs(x - x0) < 5] or ys
                yr = [y for x, y in zip(xs, ys, strict=False) if abs(x - x1) < 5] or ys
                beams.append(
                    [
                        x0 * SCALE,
                        x1 * SCALE,
                        min(ys) * SCALE,
                        max(ys) * SCALE,
                        sum(yl) / len(yl) * SCALE,
                        sum(yr) / len(yr) * SCALE,
                    ]
                )
            elif tag == "polyline" and "hairpin" in cls:
                p = _nums(ch.get("points"))
                pts = list(zip(p[0::2], p[1::2], strict=False))
                w = float(ch.get("stroke-width", 10)) * SCALE
                for (xa, ya), (xb, yb) in zip(pts, pts[1:], strict=False):
                    if xa > xb:
                        xa, ya, xb, yb = xb, yb, xa, ya
                    diags.append([xa * SCALE, ya * SCALE, xb * SCALE, yb * SCALE, w])
            stack.append((ch, cls))
