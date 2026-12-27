"""SIG-246 PDF gate (2026-12-17): checks a MusicXML file against facts read from the PDF's
vectors, never against an answer file. The facts come from copyist (`sig246_facts`, local
build): music-font glyphs as SMuFL code points with exact positions, words, upright lines,
curves and staves.

The bar alignment is local to a single validation. Only E1–E3 use the text and
head model here. Later checks use the rendered score.
"""

import difflib
import itertools
import re
import unicodedata
from collections import Counter, defaultdict
from fractions import Fraction

from lxml import etree

from .engrave import measure_rest_lengths
from .models import Problem

HEAD_KIND = {0xE0A2: "whole", 0xE0A3: "half", 0xE0A4: "black"}
BREVE = {0xE0A0, 0xE0A1}
OTTAVA = set(range(0xE510, 0xE51F))  # ottava, 8va, 8vb, 15ma, ... and their parts
REST = set(range(0xE4E0, 0xE4F0))
STEPS = "CDEFGAB"
TYPE_KIND = {"whole": "whole", "half": "half"}
UNSEEN_TYPES = {"breve", "long", "maxima"}


def norm(t):
    t = unicodedata.normalize("NFC", t)
    return re.sub(r"[\W_]", "", t.lower())


# ---------------------------------------------------------------- the PDF
def bar_edges(s, pg):
    """A line's staves, and the left and right of each stretch between its barlines."""
    staves = []
    for st in s["staves"]:
        ln = st["lines"]
        staves.append(
            {
                "top": ln[0],
                "bottom": ln[4],
                "sp": (ln[4] - ln[0]) / 4,
                "left": st["left"],
                "right": st["right"],
            }
        )
    sp = staves[0]["sp"]
    # barlines: upright lines from a staff's top line to a staff's bottom line (one staff or
    # several), with no notehead at either end (a stem ends at its note), at one x across
    # most staves. Some engravers draw them no wider than the stems.
    near = 0.2 * sp
    # (only the heads of this line can be at the end of an upright line that spans its staves)
    top = min(st["top"] for st in staves)
    bottom = max(st["bottom"] for st in staves)
    heads_pg = [g for g in pg["glyphs"] if g[0] in HEAD_KIND and top - sp < g[3] < bottom + sp]
    at = defaultdict(set)
    for x, y0, y1, _w in pg["vlines"]:
        if not any(abs(y0 - st["top"]) <= near for st in staves) or not any(
            abs(y1 - st["bottom"]) <= near for st in staves
        ):
            continue
        if any(
            abs((g[1] + g[2]) / 2 - x) < 0.8 * sp
            and (abs(g[3] - y0) < 0.6 * sp or abs(g[3] - y1) < 0.6 * sp)
            for g in heads_pg
        ):
            continue
        for i, st in enumerate(staves):
            if y0 <= st["top"] + near and y1 >= st["bottom"] - near and x > st["left"] + 1.0 * sp:
                at[round(x, 1)].add(i)
    xs = sorted(x for x, ss in at.items() if len(ss) * 2 > len(staves))
    merged = []
    for x in xs:  # double, final and repeat barlines are one
        if merged and x - merged[-1] < 1.2 * sp:
            merged[-1] = x
        else:
            merged.append(x)
    left = min(st["left"] for st in staves)
    right = max(st["right"] for st in staves)
    edges = [left] + merged
    if right - merged[-1] > 2 * sp if merged else True:
        edges.append(right + sp)
    return staves, left, right, edges


def _opening_rest(staves, page, left, right):
    """Some fonts leave only the short support line of a hanging whole rest in the vector facts."""
    # Require a common rest column on every staff, on its second line from
    # the top. Full staff lines, ledger lines and isolated strokes don't qualify.
    columns = []
    for staff in staves:
        sp = staff["sp"]
        centers = [
            (x0 + x1) / 2
            for x0, x1, y, _ in page.get("hlines", ())
            if left < x0 < x1 < right
            and 1.2 * sp <= x1 - x0 <= 2.15 * sp
            and abs(y - staff["top"] - sp) <= 0.15 * sp
        ]
        if not centers:
            return False
        columns.append(centers)
    tolerance = 0.5 * staves[0]["sp"]
    return any(
        all(any(abs(x - other) <= tolerance for other in row) for row in columns[1:])
        for x in columns[0]
    )


def pdf_layout(facts):
    pages = {p["page"]: p for p in facts["pages"]}
    systems = []
    for si, s in enumerate(facts["systems"]):
        pg = pages[s["page"]]
        staves, left, right, edges = bar_edges(s, pg)
        sp = staves[0]["sp"]
        prev = facts["systems"][si - 1] if si > 0 else None
        band_lo = (
            staves[0]["top"] - 2.5 * sp if prev and prev["page"] == s["page"] else staves[0]["top"] - 8 * sp
        )
        nxt = facts["systems"][si + 1] if si + 1 < len(facts["systems"]) else None
        band_hi = (
            nxt["staves"][0]["lines"][0] - 2.5 * sp
            if nxt and nxt["page"] == s["page"]
            else staves[-1]["bottom"] + 25 * sp
        )
        if "band" in s:
            band_lo, band_hi = s["band"]
        glyphs = [g for g in pg["glyphs"] if band_lo <= g[3] <= band_hi and left - sp <= g[1] <= right + sp]

        def staff_of(y, staves=staves):
            best = None
            for i, st in enumerate(staves):
                d = (
                    0
                    if st["top"] - 0.5 * st["sp"] <= y <= st["bottom"] + 0.5 * st["sp"]
                    else min(abs(y - st["top"]), abs(y - st["bottom"]))
                )
                if best is None or d < best[0]:
                    best = (d, i)
            return best[1]

        bars = []
        for a, b in zip(edges, edges[1:], strict=False):
            long_rest = next((r for r in s.get("long_rests", ()) if a < r[0] and r[1] < b), None)
            inside = [g for g in glyphs if a <= (g[1] + g[2]) / 2 < b]
            if (
                (a == left or b == right + sp)
                and not long_rest
                and not any(g[0] in HEAD_KIND or g[0] in REST for g in inside)
                and (a != left or b == right + sp or not _opening_rest(staves, pg, a, b))
            ):
                continue  # opening signatures only, or a courtesy signature after the last barline
            # a long rest's bars, each with its share of the sign (long_rests.py)
            x0, x1, n = long_rest or (a, b, 1)
            cuts = [a, *(x0 + k * (x1 - x0) / n for k in range(1, n)), b]
            bars += zip(cuts, cuts[1:], strict=False)
        if "bar_spans" in s:
            bars = s["bar_spans"]
        # The first actual bar can follow an initial barline. Use its final
        # span, including after a partial selection, for both representations.
        opening_rest = False
        if bars:
            a, b = bars[0]
            codes = {g[0] for g in glyphs if a <= (g[1] + g[2]) / 2 < b}
            opening_rest = not any(0xE0A0 <= code <= 0xE0FF for code in codes) and (
                bool(codes & REST) or _opening_rest(staves, pg, a, b)
            )
        heads = defaultdict(list)  # (bar, staff) -> [(step, kind, x)]
        ottavas = Counter()
        for g in glyphs:
            cx = (g[1] + g[2]) / 2
            bi = next((k for k, (a, b) in enumerate(bars) if a <= cx < b), None)
            si_ = staff_of(g[3])
            st = staves[si_]
            if g[0] in OTTAVA:
                ottavas[si_] += (
                    1 if g[0] in (0xE510, 0xE511, 0xE512, 0xE513, 0xE514, 0xE515, 0xE516, 0xE517) else 0
                )
            if bi is None or g[0] in BREVE or g[0] not in HEAD_KIND and not 0xE0A0 <= g[0] <= 0xE0FF:
                continue
            step = round((st["bottom"] - g[3]) / (st["sp"] / 2))
            heads[(bi, si_)].append((step, HEAD_KIND.get(g[0], "other"), round(cx, 1), g[3]))
        # dedupe one head drawn twice at one place
        for k, v in heads.items():
            seen, out = set(), []
            for step, kind, x, y in v:
                key = (step, kind, round(x))
                if key not in seen:
                    seen.add(key)
                    out.append((step, kind, x, y))
            heads[k] = out
        words = [w for w in pg["words"] if band_lo <= w[3] <= band_hi]
        if "bar_spans" in s:
            words = [w for w in words if w[3] < band_hi and any(a <= (w[1] + w[2]) / 2 < b for a, b in bars)]
        curves = [
            c for c in pg["curves"] if band_lo <= (c[1] + c[3]) / 2 <= band_hi and c[0] > left + 0.5 * sp
        ]  # not the brace or a bracket's hooks at the left
        systems.append(
            {
                "i": si,
                "page": s["page"],
                "staves": staves,
                "bars": bars,
                "opening_rest": opening_rest,
                "heads": heads,
                "words": words,
                "curves": curves,
                "ottavas": ottavas,
                "band": (band_lo, band_hi),
                "cut": s.get("cut", False),
                "mark_bounds": s.get("mark_bounds"),
            }
        )
    # words outside every system band: titles, credits, footnotes
    if "range_starts" in facts:
        # A subset keeps all outside words, including footnotes underneath
        # the final line and words on pages with no selected music.
        inside = {id(w) for s in systems for w in s["words"]}
        return systems, [w for p in facts["pages"] for w in p["words"] if id(w) not in inside]
    loose = []
    for p in facts["pages"]:
        bands = [s["band"] for s in systems if s["page"] == p["page"]]
        last = max((hi for lo, hi in bands), default=1e9)
        # left out: the page's foot below its last system (publisher, licence, engraver notes)
        loose += [w for w in p["words"] if not any(lo <= w[3] <= hi for lo, hi in bands) and w[3] < last]
    return systems, loose


# ---------------------------------------------------------------- the file
def clef_bottom(sign, line, octave):
    base = {"G": 4 * 7 + 4, "F": 3 * 7 + 3, "C": 4 * 7 + 0}.get(sign)
    if base is None:
        return None
    return base - (line - 1) * 2 + 7 * octave


def _text(element):
    corpus = []
    for el in element.iter():
        if not isinstance(el.tag, str):
            continue
        if (
            el.text
            and el.text.strip()
            and el.tag
            not in (
                "divisions",
                "duration",
                "beats",
                "beat-type",
                "fifths",
                "step",
                "octave",
                "alter",
                "voice",
                "type",
                "staff",
                "line",
                "sign",
                "staves",
                "syllabic",
                "stem",
                "accidental",
            )
        ):
            corpus.append(el.text)
        if el.getparent() is not None and el.getparent().tag == "dynamics":
            corpus.append(el.tag if el.tag != "other-dynamics" else (el.text or ""))
    directions = {norm(w.text or "") for w in element.iter("words")} - {""}
    return " ".join(corpus), directions


def file_model(path):
    root = etree.parse(path).getroot()
    measures = []  # per index: {"staves": {gstaff: [notes]}, "lyrics": ..., ...}
    corpus, directions = _text(root)
    g0 = 0
    for part in root.findall("part"):
        full_rests = dict(measure_rest_lengths(part))
        divisions, nstaves = 1, 1
        clef = {}
        shift = defaultdict(int)
        for mi, m in enumerate(part.findall("measure")):
            while len(measures) <= mi:
                measures.append(
                    {
                        "notes": defaultdict(list),
                        "rest_lengths": {},
                        "lyrics": defaultdict(list),
                        "elisions": 0,
                        "ottavas": Counter(),
                        "number": m.get("number"),
                        "elements": [],
                    }
                )
            M = measures[mi]
            M["elements"].append(m)
            t, last = Fraction(0), Fraction(0)
            for el in m:
                if el.tag == "attributes":
                    divisions = Fraction(el.findtext("divisions") or divisions)
                    nstaves = int(el.findtext("staves") or nstaves)
                    for c in el.findall("clef"):
                        n = int(c.get("number", "1"))
                        clef[n] = clef_bottom(
                            c.findtext("sign"),
                            int(c.findtext("line") or 2),
                            int(c.findtext("clef-octave-change") or 0),
                        )
                elif el.tag == "backup":
                    t -= Fraction(el.findtext("duration")) / divisions
                elif el.tag == "forward":
                    t += Fraction(el.findtext("duration")) / divisions
                elif el.tag == "direction":
                    n = int(el.findtext("staff") or 1)
                    for o in el.iter("octave-shift"):
                        size = int(o.get("size", "8"))
                        k = 7 if size == 8 else 14 if size == 15 else 0
                        if o.get("type") == "down":  # 8va: printed lower than it sounds
                            shift[n] = -k
                            M["ottavas"][g0 + n - 1] += 1
                        elif o.get("type") == "up":  # 8vb
                            shift[n] = k
                            M["ottavas"][g0 + n - 1] += 1
                        elif o.get("type") == "stop":
                            shift[n] = 0
                elif el.tag == "note":
                    n = int(el.findtext("staff") or 1)
                    dur = Fraction(el.findtext("duration") or 0) / divisions
                    if el.find("chord") is not None:
                        on = last
                    else:
                        on = t
                        if el.find("grace") is None:
                            t += dur
                    last = on
                    gs = g0 + n - 1
                    for ly in el.findall("lyric"):
                        texts = [x.text or "" for x in ly.findall("text")]
                        M["elisions"] += max(0, len(texts) - 1)  # an elision tie between texts
                        M["lyrics"][(gs, ly.get("number", "1"))].append((on, "".join(texts)))
                    if full_rests.get(el) is not None:
                        M["rest_lengths"][gs] = full_rests[el]
                    if el.find("rest") is not None or el.find("pitch") is None:
                        continue
                    p = el.find("pitch")
                    d = int(p.findtext("octave")) * 7 + STEPS.index(p.findtext("step"))
                    bottom = clef.get(n)
                    if bottom is None:
                        continue
                    step = d + shift[n] - bottom
                    if (el.findtext("type") or "") in UNSEEN_TYPES:
                        continue
                    kind = TYPE_KIND.get(el.findtext("type") or "", "black")
                    nh = el.findtext("notehead")
                    if nh and nh not in ("normal",):
                        kind = "other"
                    M["notes"][gs].append((step, kind, on))
        g0 += nstaves
    return measures, g0, corpus, directions


# ---------------------------------------------------------------- the checks
def line_up(printed, written):
    """Which PDF bar (its place in `printed`) is which bar of the file: the first is the first, the
    second the second, and so on, whatever notes are in them. Only when one side has more bars is a bar
    missing or extra, and then the notes themselves (their places on the staff) say which one: the order
    kept, the bars paired are those most alike."""
    n, m = len(printed), len(written)
    if n == m:
        return [(i, i) for i in range(n)]

    def unlike(a, b):  # 0: the same notes, 1: none in common
        total = a.total() + b.total()
        return 1 - 2 * (a & b).total() / total if total else 0

    # the cheapest way through both, a bar left without a partner costing as much as two bars with
    # nothing in common
    apart = [[unlike(a, b) for b in written] for a in printed]
    cost = [[i + j for j in range(m + 1)] for i in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            paired = cost[i - 1][j - 1] + apart[i - 1][j - 1]
            cost[i][j] = min(paired, cost[i - 1][j] + 1, cost[i][j - 1] + 1)
    pairs = []
    i, j = n, m
    while i and j:
        if cost[i][j] == cost[i - 1][j - 1] + apart[i - 1][j - 1]:
            i, j = i - 1, j - 1
            pairs.append((i, j))
        elif cost[i][j] == cost[i - 1][j] + 1:
            i -= 1
        else:
            j -= 1
    return pairs[::-1]


def check(facts, xml_path, result):
    systems, loose = pdf_layout(facts)
    measures, nstaff, corpus, directions = file_model(xml_path)
    ncorpus = norm(corpus)
    problems = result.p1

    # bars: the PDF's bars in reading order against the file's measures
    pdf_bars = [(s, bi) for s in systems for bi in range(len(s["bars"]))]

    def file_heads(M, k):
        # two voices on one pitch at one moment share a head when the heads are alike; a
        # hollow and a black head are printed side by side. Some engravers print alike heads
        # side by side too: so a range, shared (fewest) to all apart (most).
        notes = M["notes"].get(k, [])
        most = Counter((st, kind) for st, kind, on in notes)
        rank = {"whole": 3, "half": 2, "black": 1, "other": 0}
        shared = {}
        for st, kind, on in notes:  # one head for all voices, the hollow one where they differ
            if (st, on) not in shared or rank[kind] > rank[shared[(st, on)]]:
                shared[(st, on)] = kind
        fewest = Counter((st, kind) for (st, on), kind in shared.items())
        return fewest, most

    franges = [[file_heads(M, k) for k in range(nstaff)] for M in measures]
    fheads = [[r[0] for r in fr] for fr in franges]

    def agrees(ph, fr):
        # per staff place: the printed heads are all voices sharing (fewest), all apart (most),
        # or in between, kind by kind
        lo, hi = fr
        for st in {k[0] for k in ph} | {k[0] for k in hi}:
            p_ = Counter({k[1]: n for k, n in ph.items() if k[0] == st})
            l_ = Counter({k[1]: n for k, n in lo.items() if k[0] == st})
            h_ = Counter({k[1]: n for k, n in hi.items() if k[0] == st})
            if p_ in (l_, h_):
                continue
            if all(l_[k] <= p_[k] <= h_[k] for k in set(p_) | set(h_)):
                continue
            return False
        return True

    if len(pdf_bars) != len(measures):
        problems.append(
            Problem("bars", [], [], None, f"the PDF has {len(pdf_bars)} bars, the file {len(measures)}")
        )
    pairs = line_up(
        # (all staves together: some lines leave out the staves that rest)
        [
            Counter(h[:2] for (b, _), heads in s["heads"].items() if b == bi for h in heads)
            for s, bi in pdf_bars
        ],
        [sum(fh, Counter()) for fh in fheads],
    )
    for i in sorted(set(range(len(pdf_bars))) - {i for i, _ in pairs}):
        s, bi = pdf_bars[i]
        problems.append(
            Problem(
                "bars",
                [],
                [],
                s["page"],
                f"PDF page {s['page']} system {s['i'] + 1} bar {bi + 1} has no measure in the file",
            )
        )
    for j in sorted(set(range(len(measures))) - {j for _, j in pairs}):
        problems.append(
            Problem("bars", [j + 1], [], None, f"file measure {measures[j]['number']} has no bar in the PDF")
        )
    sys_pairs = defaultdict(list)
    for i, j in pairs:
        s, bi = pdf_bars[i]
        sys_pairs[s["i"]].append((bi, j))
    result.line_up = dict.fromkeys(range(1, len(measures) + 1))
    result.line_up.update({j + 1: i + 1 for i, j in pairs})

    # which file staves each system shows: the order-kept choice whose heads agree best
    for s in systems:
        ns = len(s["staves"])
        best = None
        for combo in itertools.combinations(range(nstaff), ns):
            agree = sum(
                agrees(Counter((h[0], h[1]) for h in s["heads"].get((bi, p), [])), franges[j][f])
                for bi, j in sys_pairs.get(s["i"], [])
                for p, f in enumerate(combo)
            )
            if best is None or agree > best[0]:
                best = (agree, combo)
            if ns == nstaff:
                break
        s["map"] = list(best[1]) if best else list(range(ns))

    for s in systems:
        spans = {j: s["bars"][bi] for bi, j in sys_pairs.get(s["i"], [])}
        if not spans:
            continue
        if not s["cut"]:
            _check_text(s, s["words"], spans, measures, ncorpus, directions, problems)
            continue
        # When a system is cut, compare the PDF and file over the same
        # individual bars, so words moved between bars cannot pass.
        for j, (left, right) in spans.items():
            words = [w for w in s["words"] if left <= (w[1] + w[2]) / 2 < right]
            parts = [_text(el) for el in measures[j]["elements"]]
            local_text = norm(" ".join(text for text, _ in parts))
            local_directions = set().union(*(dirs for _, dirs in parts))
            _check_text(s, words, {j: (left, right)}, measures, local_text, local_directions, problems)

    word_pages = {id(w): p["page"] for p in facts["pages"] for w in p["words"]}
    for w in loose:
        nw = norm(w[0])
        if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
            problems.append(
                Problem("words", [], [], word_pages[id(w)], f"PDF page text '{w[0]}' is not in the file")
            )
    return dict(sys_pairs), measures, nstaff


def _check_text(s, words, spans, measures, ncorpus, directions, problems):
    """spans: this system's bars, {file measure: (left, right) in the PDF}, in order."""

    def sung(j, key):
        items = measures[j]["lyrics"].get(key, [])
        return "".join(txt for _on, txt in sorted(items, key=lambda x: x[0]))

    verses = defaultdict(str)  # (staff, number) -> text over this system's bars
    for j in spans:
        for key in measures[j]["lyrics"]:
            verses[key] += sung(j, key)
    used = set()
    pending = defaultdict(list)  # staff -> (bars, lyric error), settled by the letters test below
    printed = defaultdict(str)  # staff -> every lyric line printed under it, labels off
    lines = defaultdict(list)
    for w in words:
        lines[round(w[3])].append(w)
    for base, ws in sorted(lines.items()):
        ws.sort(key=lambda w: w[1])
        text = "".join(w[0] for w in ws)
        # under which staff: the nearest staff above the line; a line within a staff's
        # height (a part's label, a direction on the staff) is not a lyric line
        inside = any(
            st["top"] - 1.0 * st["sp"] <= base <= st["bottom"] + 1.0 * st["sp"] for st in s["staves"]
        )
        above = [s["map"][k] for k, st in enumerate(s["staves"]) if st["bottom"] < base]
        if inside or not above:  # in a staff, or over the first staff (title, tempo): other words
            for w in ws:
                nw = norm(w[0])
                if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
                    problems.append(
                        Problem(
                            "words",
                            [],
                            [],
                            s["page"],
                            f"PDF page {s['page']} system {s['i'] + 1}: '{w[0]}' is not in the file",
                        )
                    )
            continue
        label = re.match(r"^\s*(\d+)\.", text)
        body = norm(text[label.end() :] if label else text)
        # a direction printed on the line ("a tempo") is the file's direction, not a syllable
        kept = ws
        for k_ in (1, 2, 3, 4):  # a whole direction at the line's end or start
            if len(ws) > k_ and norm("".join(w[0] for w in ws[-k_:])) in directions:
                kept = ws[:-k_]
                break
            if len(ws) > k_ and norm("".join(w[0] for w in ws[:k_])) in directions:
                kept = ws[k_:]
                break
        if len(kept) < len(ws):
            t2 = "".join(w[0] for w in kept)
            l2 = re.match(r"^\s*(\d+)\.", t2)
            b2 = norm(t2[l2.end() :] if l2 else t2)
            if any(norm(v) == b2 for v in verses.values()) and not any(
                norm(v) == body for v in verses.values()
            ):
                body, text = b2, t2
        if not body:
            continue

        def own(
            v, label=label
        ):  # a file that writes the printed verse number into the first syllable prints the same
            lv = re.match(r"^\s*(\d+)\.", v)
            return v[lv.end() :] if lv and label and lv.group(1) == label.group(1) else v

        cands = {
            key: norm(own(v))
            for key, v in verses.items()
            if (not above or key[0] in (above[-1], above[-1] + 1))
        }
        match = sorted(
            (key for key, v in cands.items() if v == body and key not in used),
            key=lambda key: (key[0] != above[-1], key),
        )  # the staff just above first
        if body and any(
            difflib.SequenceMatcher(None, v, body).ratio() >= 0.6 or body in v for v in cands.values()
        ):
            printed[above[-1]] += body
        if match:
            used.add(match[0])
            continue
        # a lyric line that differs, or a line of other words
        best = max(
            cands.items(), key=lambda kv: difflib.SequenceMatcher(None, kv[1], body).ratio(), default=None
        )
        if best and difflib.SequenceMatcher(None, best[1], body).ratio() >= 0.6:
            used.add(best[0])
            wrong = []  # the bars whose printed syllables aren't the file's
            for j, (left, right) in spans.items():
                here = "".join(w[0] for w in kept if left <= (w[1] + w[2]) / 2 < right)
                if norm(own(here)) != norm(own(sung(j, best[0]))):
                    wrong.append(j)
            detail = (
                f"PDF page {s['page']} system {s['i'] + 1}, lyric line '{text.strip()}' (label {label.group(0) if label else '-'}): "
                f"the file's staff {best[0][0] + 1} verse {best[0][1]} reads '{verses[best[0]]}'"
            )
            pending[above[-1]].append((wrong, detail))
        else:
            for w in ws:
                nw = norm(w[0])
                if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
                    problems.append(
                        Problem(
                            "words",
                            [],
                            [],
                            s["page"],
                            f"PDF page {s['page']} system {s['i'] + 1}: '{w[0]}' is not in the file",
                        )
                    )
    for key, v in verses.items():
        if norm(v) and key not in used:
            detail = f"PDF page {s['page']} system {s['i'] + 1}: the file's staff {key[0] + 1} verse {key[1]} '{v}' matches no printed line"
            pending[key[0]].append(([j for j in spans if norm(sung(j, key))], detail))
    # a syllable printed between two verse lines can be read into either: where the lines
    # don't pair up one to one, the letters under the staff must still be the file's letters
    for st_, errs in pending.items():
        mine = "".join(norm(v) for key, v in verses.items() if key[0] == st_)
        if Counter(mine) != Counter(printed.get(st_, "")):
            problems.extend(  # no bar to blame: the whole line
                Problem("lyrics", [j + 1 for j in wrong or spans], [st_ + 1], s["page"], detail)
                for wrong, detail in errs
            )
