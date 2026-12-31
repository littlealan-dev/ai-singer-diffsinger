"""SIG-246 PDF gate (2026-12-17): checks a MusicXML file against facts read from the PDF's
vectors, never against an answer file. The facts come from copyist (`sig246_facts`, local
build): music-font glyphs as SMuFL code points with exact positions, words, upright lines,
curves and staves.

Checks, each an error list:
- bars:   the PDF's bars (barlines found through the staves, system by system) against the
          file's measures, in order.
- heads:  per bar and staff, the noteheads printed (staff position and head type: whole, half,
          black) against the file's notes (written staff position from pitch, clef, key-free,
          octave lines; head type from the note type). Grace and cue notes count.
- lyrics: per system and staff, each lyric line printed under the staff (its words in order,
          a leading verse number "1." taken off as a label) against the file's verses over the
          same bars. A label inside a syllable, a wrong or missing syllable fails.
- text:   every other word printed in the music (directions, tempo, expressions, titles)
          must appear somewhere in the file's text.
- curves: per system, slurs, ties and lyric elision ties printed (curves) against the file's.
- ottava: per system and staff, octave signs printed (8va, 8vb, 15ma) against the file's
          octave-shift lines.

Usage: pdfgate.py FACTS.json FILE.musicxml [--verbose]
"""

import difflib
import itertools
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from fractions import Fraction

from lxml import etree

HEAD_KIND = {0xE0A2: "whole", 0xE0A3: "half", 0xE0A4: "black"}
BREVE = {0xE0A0, 0xE0A1}
OTTAVA = set(range(0xE510, 0xE51F))  # ottava, 8va, 8vb, 15ma, ... and their parts
REST = set(range(0xE4E0, 0xE4F0))
STEPS = "CDEFGAB"
TYPE_KIND = {"whole": "whole", "half": "half"}
UNSEEN_TYPES = {"breve", "long", "maxima"}
LAST_PAIRS = {}  # some PDFs draw these without a font glyph: not checked


def norm(t):
    t = unicodedata.normalize("NFC", t)
    return re.sub(r"[\W_]", "", t.lower())


# ---------------------------------------------------------------- the PDF
def pdf_layout(facts):
    pages = {p["page"]: p for p in facts["pages"]}
    systems = []
    for si, s in enumerate(facts["systems"]):
        pg = pages[s["page"]]
        staves = []
        for st in s["staves"]:
            ln = st["lines"]
            staves.append({"top": ln[0], "bottom": ln[4], "sp": (ln[4] - ln[0]) / 4, "left": st["left"], "right": st["right"]})
        sp = staves[0]["sp"]
        barw = pg["bar_w"]
        # barlines: upright lines from a staff's top line to a staff's bottom line (one staff or
        # several), with no notehead at either end (a stem ends at its note), at one x across
        # most staves. Some engravers draw them no wider than the stems.
        near = 0.2 * sp
        heads_pg = [g for g in pg["glyphs"] if g[0] in HEAD_KIND]
        at = defaultdict(set)
        for x, y0, y1, w in pg["vlines"]:
            if not any(abs(y0 - st["top"]) <= near for st in staves) or not any(abs(y1 - st["bottom"]) <= near for st in staves):
                continue
            if any(abs((g[1] + g[2]) / 2 - x) < 0.8 * sp and (abs(g[3] - y0) < 0.6 * sp or abs(g[3] - y1) < 0.6 * sp) for g in heads_pg):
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
        prev = facts["systems"][si - 1] if si > 0 else None
        band_lo = (prev["staves"][-1]["lines"][4] + 0.01 if False else staves[0]["top"] - 2.5 * sp) if prev and prev["page"] == s["page"] else staves[0]["top"] - 8 * sp
        nxt = facts["systems"][si + 1] if si + 1 < len(facts["systems"]) else None
        band_hi = (nxt["staves"][0]["lines"][0] - 2.5 * sp if nxt and nxt["page"] == s["page"]
                   else staves[-1]["bottom"] + 25 * sp)
        glyphs = [g for g in pg["glyphs"] if band_lo <= g[3] <= band_hi and left - sp <= g[1] <= right + sp]

        def staff_of(y, staves=staves):
            best = None
            for i, st in enumerate(staves):
                d = 0 if st["top"] - 0.5 * st["sp"] <= y <= st["bottom"] + 0.5 * st["sp"] else min(abs(y - st["top"]), abs(y - st["bottom"]))
                if best is None or d < best[0]:
                    best = (d, i)
            return best[1]

        edges = [left] + merged
        if right - merged[-1] > 2 * sp if merged else True:
            edges.append(right + sp)
        bars = []
        for a, b in zip(edges, edges[1:]):
            inside = [g for g in glyphs if a <= (g[1] + g[2]) / 2 < b]
            if (a == left or b == right + sp) and not any(g[0] in HEAD_KIND or g[0] in REST for g in inside):
                continue  # clef and key before the first barline, a courtesy signature after the last
            bars.append((a, b))
        heads = defaultdict(list)  # (bar, staff) -> [(step, kind, x)]
        ottavas = Counter()
        for g in glyphs:
            cx = (g[1] + g[2]) / 2
            bi = next((k for k, (a, b) in enumerate(bars) if a <= cx < b), None)
            si_ = staff_of(g[3])
            st = staves[si_]
            if g[0] in OTTAVA:
                ottavas[si_] += 1 if g[0] in (0xE510, 0xE511, 0xE512, 0xE513, 0xE514, 0xE515, 0xE516, 0xE517) else 0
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
        curves = [c for c in pg["curves"] if band_lo <= (c[1] + c[3]) / 2 <= band_hi
                  and c[0] > left + 0.5 * sp]  # not the brace or a bracket's hooks at the left
        systems.append({"i": si, "page": s["page"], "staves": staves, "bars": bars, "heads": heads, "words": words,
                        "curves": curves, "ottavas": ottavas, "band": (band_lo, band_hi)})
    # words outside every system band: titles, credits, footnotes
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


def file_model(path):
    root = etree.parse(path).getroot()
    measures = []  # per index: {"staves": {gstaff: [notes]}, "lyrics": ..., ...}
    corpus = []
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.text and el.text.strip() and el.tag not in ("divisions", "duration", "beats", "beat-type", "fifths",
                                                           "step", "octave", "alter", "voice", "type", "staff", "line",
                                                           "sign", "staves", "syllabic", "stem", "accidental"):
            corpus.append(el.text)
        if el.getparent() is not None and el.getparent().tag == "dynamics":
            corpus.append(el.tag if el.tag != "other-dynamics" else (el.text or ""))
    directions = {norm(w.text or "") for w in root.iter("words")} - {""}
    g0 = 0
    spans, open_ = [], {}
    for part in root.findall("part"):
        divisions, nstaves = 1, 1
        clef = {}
        shift = defaultdict(int)
        for mi, m in enumerate(part.findall("measure")):
            while len(measures) <= mi:
                measures.append({"notes": defaultdict(list), "lyrics": defaultdict(list), "elisions": 0, "ottavas": Counter(),
                                 "number": m.get("number")})
            M = measures[mi]
            t, last = Fraction(0), Fraction(0)
            for el in m:
                if el.tag == "attributes":
                    divisions = int(el.findtext("divisions") or divisions)
                    nstaves = int(el.findtext("staves") or nstaves)
                    for c in el.findall("clef"):
                        n = int(c.get("number", "1"))
                        clef[n] = clef_bottom(c.findtext("sign"), int(c.findtext("line") or 2), int(c.findtext("clef-octave-change") or 0))
                elif el.tag == "backup":
                    t -= Fraction(int(el.findtext("duration")), divisions)
                elif el.tag == "forward":
                    t += Fraction(int(el.findtext("duration")), divisions)
                elif el.tag == "direction":
                    n = int(el.findtext("staff") or 1)
                    for o in el.iter("octave-shift"):
                        size = int(o.get("size", "8"))
                        k = 7 if size == 8 else 14 if size == 15 else 0
                        if o.get("type") == "down":    # 8va: printed lower than it sounds
                            shift[n] = -k
                            M["ottavas"][g0 + n - 1] += 1
                        elif o.get("type") == "up":    # 8vb
                            shift[n] = k
                            M["ottavas"][g0 + n - 1] += 1
                        elif o.get("type") == "stop":
                            shift[n] = 0
                elif el.tag == "note":
                    n = int(el.findtext("staff") or 1)
                    dur = Fraction(int(el.findtext("duration") or 0), divisions)
                    if el.find("chord") is not None:
                        on = last
                    else:
                        on = t
                        if el.find("grace") is None:
                            t += dur
                    last = on
                    gs = g0 + n - 1
                    pitch_key = (el.findtext("pitch/step"), el.findtext("pitch/octave"), n)
                    for nt in el.iter("slur", "tied"):
                        k = ("slur", g0, nt.get("number", "1")) if nt.tag == "slur" else ("tie", g0, pitch_key)
                        if nt.get("type") == "start":
                            open_.setdefault(k, []).append(mi)
                        elif nt.get("type") == "stop" and open_.get(k):
                            a_ = open_[k].pop()
                            if nt.tag == "tied" and mi - a_ > 1:  # a tie joins neighbours: a lost one stays put
                                spans.append((a_, a_))
                                spans.append((mi, mi))
                            else:
                                spans.append((a_, mi))
                        elif nt.get("type") == "continue":
                            pass
                    for ly in el.findall("lyric"):
                        texts = [x.text or "" for x in ly.findall("text")]
                        M["elisions"] += max(0, len(texts) - 1)  # an elision tie between texts
                        M["lyrics"][(gs, ly.get("number", "1"))].append((on, "".join(texts)))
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
    for k, starts in open_.items():  # a slur or tie never stopped: its own bar
        spans += [(a, a) for a in starts]
    return measures, g0, " ".join(corpus), spans, directions


# ---------------------------------------------------------------- the checks
def check(facts_path, xml_path):
    facts = json.load(open(facts_path))
    systems, loose = pdf_layout(facts)
    measures, nstaff, corpus, spans, directions = file_model(xml_path)
    ncorpus = norm(corpus)
    errors = defaultdict(list)

    # bars: the PDF's bars in reading order against the file's measures, aligned by their
    # head counts (all staves together, so systems that leave out resting staves align too)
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
            if p_ == l_ or p_ == h_:
                continue
            if all(l_[k] <= p_[k] <= h_[k] for k in set(p_) | set(h_)):
                continue
            return False
        return True

    a = [sum(len(v) for kk, v in s["heads"].items() if kk[0] == bi) for s, bi in pdf_bars]
    b = [sum(sum(c.values()) for c in fh) for fh in fheads]
    if len(pdf_bars) != len(measures):
        errors["bars"].append(f"the PDF has {len(pdf_bars)} bars, the file {len(measures)}")
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    pairs = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        n = min(i2 - i1, j2 - j1)
        pairs += list(zip(range(i1, i1 + n), range(j1, j1 + n)))
        for i in range(i1 + n, i2):
            s, bi = pdf_bars[i]
            errors["bars"].append(f"PDF page {s['page']} system {s['i'] + 1} bar {bi + 1} has no measure in the file")
        for j in range(j1 + n, j2):
            errors["bars"].append(f"file measure {measures[j]['number']} has no bar in the PDF")
    sys_pairs = defaultdict(list)
    for i, j in pairs:
        s, bi = pdf_bars[i]
        sys_pairs[s["i"]].append((bi, j))
    sys_measures = {k: [j for bi, j in v] for k, v in sys_pairs.items()}
    global LAST_PAIRS
    LAST_PAIRS = dict(sys_pairs)  # PDF line -> [(bar in the line, file measure)], for engrave_check

    # which file staves each system shows: the order-kept choice whose heads agree best
    for s in systems:
        ns = len(s["staves"])
        best = None
        for combo in itertools.combinations(range(nstaff), ns):
            agree = sum(agrees(Counter((h[0], h[1]) for h in s["heads"].get((bi, p), [])), franges[j][f])
                        for bi, j in sys_pairs.get(s["i"], []) for p, f in enumerate(combo))
            if best is None or agree > best[0]:
                best = (agree, combo)
            if ns == nstaff:
                break
        s["map"] = list(best[1]) if best else list(range(ns))
    for s in systems:
        for bi, j in sys_pairs.get(s["i"], []):
            M = measures[j]
            shown = set(s["map"])
            # a head between two staves counts for whichever of the two the file puts it on
            hl = [list(s["heads"].get((bi, p), [])) for p in range(len(s["map"]))]
            for p in range(len(s["map"]) - 1):
                for src, dst in ((p, p + 1), (p + 1, p)):
                    want = fheads[j][s["map"][dst]] - Counter((h[0], h[1]) for h in hl[dst])
                    have = Counter((h[0], h[1]) for h in hl[src])
                    spare = have - fheads[j][s["map"][src]]
                    for h in list(hl[src]):
                        if spare[(h[0], h[1])] <= 0 or not (h[0] < 0 if src < dst else h[0] > 8):
                            continue
                        st2 = round((s["staves"][dst]["bottom"] - h[3]) / (s["staves"][dst]["sp"] / 2))
                        if want[(st2, h[1])] > 0:
                            hl[src].remove(h)
                            hl[dst].append((st2, h[1], h[2], h[3]))
                            spare[(h[0], h[1])] -= 1
                            want[(st2, h[1])] -= 1
            phs = [Counter((h[0], h[1]) for h in v) for v in hl]
            for p, k in enumerate(s["map"]):
                ph = +phs[p]
                fc = fheads[j][k]
                if not agrees(ph, franges[j][k]):
                    errors["heads"].append(
                        f"measure {M['number']} staff {k + 1} (PDF page {s['page']} system {s['i'] + 1} bar {bi + 1}): "
                        f"printed heads not in the file {fmt(ph - fc)}; file notes not printed {fmt(fc - ph)}")
            for k in range(nstaff):
                if k not in shown and fheads[j][k]:
                    errors["heads"].append(f"measure {M['number']} staff {k + 1}: the file has notes on a staff "
                                           f"the PDF leaves out of system {s['i'] + 1}")

    any_ottava = any(s["ottavas"] for s in systems)
    # lyrics and other words, system by system
    for s in systems:
        js = sys_measures.get(s["i"], [])
        if not js:
            continue
        verses = defaultdict(str)  # (staff, number) -> text over this system's bars
        for j in js:
            for (gs, num), items in measures[j]["lyrics"].items():
                for on, txt in sorted(items, key=lambda x: x[0]):
                    verses[(gs, num)] += txt
        used = set()
        pending = defaultdict(list)   # staff -> lyric errors, settled by the letters test below
        printed = defaultdict(str)    # staff -> every lyric line printed under it, labels off
        lines = defaultdict(list)
        for w in s["words"]:
            lines[round(w[3])].append(w)
        for base, ws in sorted(lines.items()):
            ws.sort(key=lambda w: w[1])
            text = "".join(w[0] for w in ws)
            # under which staff: the nearest staff above the line; a line within a staff's
            # height (a part's label, a direction on the staff) is not a lyric line
            inside = any(st["top"] - 1.0 * st["sp"] <= base <= st["bottom"] + 1.0 * st["sp"] for st in s["staves"])
            above = [s["map"][k] for k, st in enumerate(s["staves"]) if st["bottom"] < base]
            if inside or not above:  # in a staff, or over the first staff (title, tempo): other words
                for w in ws:
                    nw = norm(w[0])
                    if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
                        errors["text"].append(f"PDF page {s['page']} system {s['i'] + 1}: '{w[0]}' is not in the file")
                continue
            label = re.match(r"^\s*(\d+)\.", text)
            body = norm(text[label.end():] if label else text)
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
                b2 = norm(t2[l2.end():] if l2 else t2)
                if any(norm(v) == b2 for v in verses.values()) and not any(norm(v) == body for v in verses.values()):
                    body, text = b2, t2
            if not body:
                continue
            def own(v, label=label):  # a file that writes the printed verse number into the first syllable prints the same
                lv = re.match(r"^\s*(\d+)\.", v)
                return v[lv.end():] if lv and label and lv.group(1) == label.group(1) else v
            cands = {key: norm(own(v)) for key, v in verses.items() if (not above or key[0] in (above[-1], above[-1] + 1))}
            match = sorted((key for key, v in cands.items() if v == body and key not in used),
                           key=lambda key: (key[0] != above[-1], key))  # the staff just above first
            if body and any(difflib.SequenceMatcher(None, v, body).ratio() >= 0.6 or body in v for v in cands.values()):
                printed[above[-1]] += body
            if match:
                used.add(match[0])
                continue
            # a lyric line that differs, or a line of other words
            best = max(cands.items(), key=lambda kv: difflib.SequenceMatcher(None, kv[1], body).ratio(), default=None)
            if best and difflib.SequenceMatcher(None, best[1], body).ratio() >= 0.6:
                used.add(best[0])
                pending[above[-1]].append(
                    f"PDF page {s['page']} system {s['i'] + 1}, lyric line '{text.strip()}' (label {label.group(0) if label else '-'}): "
                    f"the file's staff {best[0][0] + 1} verse {best[0][1]} reads '{verses[best[0]]}'")
            else:
                for w in ws:
                    nw = norm(w[0])
                    if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
                        errors["text"].append(f"PDF page {s['page']} system {s['i'] + 1}: '{w[0]}' is not in the file")
        for key, v in verses.items():
            if norm(v) and key not in used:
                pending[key[0]].append(
                    f"PDF page {s['page']} system {s['i'] + 1}: the file's staff {key[0] + 1} verse {key[1]} '{v}' matches no printed line")
        # a syllable printed between two verse lines can be read into either: where the lines
        # don't pair up one to one, the letters under the staff must still be the file's letters
        for st_, errs in pending.items():
            mine = "".join(norm(v) for key, v in verses.items() if key[0] == st_)
            if Counter(mine) != Counter(printed.get(st_, "")):
                errors["lyrics"] += errs
        # curves: slurs, ties and elision ties
        sysof = {j: si2 for si2, jj in sys_measures.items() for j in jj}
        here = s["i"]
        fcurves = sum(measures[j]["elisions"] for j in js) + sum(
            1 for a_, b_ in spans if a_ in sysof and b_ in sysof and sysof[a_] <= here <= sysof[b_])
        if len(s["curves"]) > fcurves:  # the reader may miss a curve drawn as a stroke: fewer is not checked
            errors["curves"].append(f"PDF page {s['page']} system {s['i'] + 1}: {len(s['curves'])} curves printed, "
                                    f"the file starts {fcurves} slurs, ties and elisions there")
        fo = Counter()
        for j in js:
            fo.update(measures[j]["ottavas"])
        for p, k in enumerate(s["map"]):
            if not any_ottava:  # the reader sees no octave sign in this PDF: not checked
                break
            if s["ottavas"].get(p, 0) != fo.get(k, 0):
                errors["ottava"].append(f"PDF page {s['page']} system {s['i'] + 1} staff {k + 1}: "
                                        f"{s['ottavas'].get(p, 0)} octave signs printed, the file starts {fo.get(k, 0)} octave lines")
    for w in loose:
        nw = norm(w[0])
        if nw and not nw.isdigit() and nw not in ncorpus and not re.search(r"www\.|https?:", w[0]):
            errors["text"].append(f"PDF page text '{w[0]}' is not in the file")
    return errors


def fmt(c):
    return "[" + ", ".join(f"{k[1]}@{k[0]}" + (f"x{n}" if n > 1 else "") for k, n in sorted(c.items())) + "]"


if __name__ == "__main__":
    errs = check(sys.argv[1], sys.argv[2])
    print({k: len(v) for k, v in errs.items()})
    if "--verbose" in sys.argv:
        for k, v in errs.items():
            for e in v:
                print(f"[{k}] {e}")
