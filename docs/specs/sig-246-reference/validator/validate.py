"""SIG-246 validation of the agent's MusicXML file (2026-12-18, Alan's categories in
runs/b2e/VALIDATION_CHECKS.md):

- P0, can't read or can't validate: not passed.
    G1 the file is well-formed XML; G2 music21 reads it; E4 Verovio draws as many bars as the
    file has (else the comparison may be off); the engrave check itself failing.
- P1, doesn't match the original PDF: not passed.
    E1 bars, E2 lyrics, E3 other words, E5/E6 signs and noteheads, E7 stems and beams
    (engrave_check: bars, lyrics, text, signs, stems, beams).
- P2, a warning only:
    G6 a voice longer than the time signature; G7 no voice fills a bar (first and last bars aside);
    E8+E9 lines and curves (engrave_check: marks), P2 until it holds up on scores it wasn't tuned
    on (Alan, 2026-12-18, after the held-out test in runs/b2e/heldout/REPORT.md).

Nothing is compared with Fermata's draft (G3-G5 dropped).

Usage: validate.py FACTS.json FILE.musicxml [--pdf SCORE.pdf]
"""

import json
import sys
from fractions import Fraction

from lxml import etree

import engrave_check
import gate

P1_KINDS = ("bars", "lyrics", "text", "signs", "stems", "beams")
P2_KINDS = ("marks",)  # E8+E9: a warning until it holds up on unseen scores


def bar_lengths(path):
    """G6 and G7: each voice's notes and rests against the time signature."""
    out = []
    for pid, staves, bars in gate._bars(path):
        for i, (num, expected, voices) in enumerate(bars):
            for (staff, voice), length in voices.items():
                if length > expected:
                    out.append(f"part {pid} bar {num} staff {staff} voice {voice}: {length} quarters, "
                               f"longer than the {expected} in the time signature")
            longest = max(voices.values(), default=Fraction(0))
            if longest < expected and i not in (0, len(bars) - 1):
                out.append(f"part {pid} bar {num}: no voice fills the bar ({longest} of {expected} quarters)")
    return out


def validate(facts_path, xml_path, pdf_path=None, pdf_out=None):
    """{"passed": bool, "P0": [...], "P1": {kind: [...]}, "P2": [...]}"""
    res = {"P0": [], "P1": {}, "P2": []}
    try:
        etree.parse(xml_path)
    except Exception as exc:
        res["P0"].append(f"G1: the file is not well-formed XML: {exc}")
    if not res["P0"]:
        try:
            import music21
            music21.converter.parse(xml_path)
        except Exception as exc:
            res["P0"].append(f"G2: music21 cannot read the file: {type(exc).__name__}: {exc}")
    if res["P0"]:
        res["passed"] = False
        return res
    try:
        res["P2"] = bar_lengths(xml_path)
    except Exception as exc:  # a warning check that can't run is not a reason to fail
        res["P2"] = [f"G6/G7 could not run: {type(exc).__name__}: {exc}"]
    try:
        errs = engrave_check.check(facts_path, xml_path, pdf_out, pdf_path=pdf_path)
    except Exception as exc:
        res["P0"].append(f"the engrave check could not run: {type(exc).__name__}: {exc}")
        res["passed"] = False
        return res
    res["P0"] += [f"E4: {e}" for e in errs.get("render", [])]
    res["P1"] = {k: list(errs[k]) for k in P1_KINDS if errs.get(k)}
    res["P2"] += [f"[{k}] {e}" for k in P2_KINDS for e in errs.get(k, [])]
    other = sorted(set(errs) - set(P1_KINDS) - set(P2_KINDS) - {"render"})
    for k in other:  # any kind not listed above still counts as a difference from the PDF
        if errs[k]:
            res["P1"][k] = list(errs[k])
    res["passed"] = not res["P0"] and not res["P1"]
    return res


def main():
    a = sys.argv[1:]
    pdf = a[a.index("--pdf") + 1] if "--pdf" in a else None
    res = validate(a[0], a[1], pdf_path=pdf)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    sys.exit(0 if res["passed"] else 1)


if __name__ == "__main__":
    main()
