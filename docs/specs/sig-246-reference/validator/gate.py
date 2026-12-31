"""Final gate for the POC (a stand-in for spec §4.3/§5.5, not the real module).

Errors if: the XML doesn't parse (lxml, music21); part or staff count differs
from the draft; bar count differs from the draft; a voice is longer than its
bar; or no voice fills a bar (the pickup and the last bar may be short). A
second voice may be partial. A bar split at a system break, numbered "N" +
"Nb", is checked as one bar.
"""

import re
from fractions import Fraction

from lxml import etree


def _bars(path):
    root = etree.parse(path).getroot()
    parts = []
    for part in root.findall("part"):
        divisions, beats, beat_type, staves = 1, 4, 4, 1
        bars = []  # (number, expected, {voice: length})
        for m in part.findall("measure"):
            a = m.find("attributes")
            if a is not None:
                divisions = int(a.findtext("divisions") or divisions)
                if a.find("time") is not None:
                    beats = int(a.findtext("time/beats"))
                    beat_type = int(a.findtext("time/beat-type"))
                staves = int(a.findtext("staves") or staves)
            # per-voice end time, following the <backup>/<forward> cursor
            voices, t, base = {}, Fraction(0), Fraction(0)
            for el in m:
                if el.tag == "backup":
                    t -= Fraction(int(el.findtext("duration")), divisions)
                elif el.tag == "forward":
                    t += Fraction(int(el.findtext("duration")), divisions)
                    v = ("*", el.findtext("voice") or "1")
                    voices[v] = max(voices.get(v, 0), t)
                elif el.tag == "note":
                    if el.find("chord") is not None or el.find("grace") is not None:
                        continue
                    t += Fraction(int(el.findtext("duration") or 0), divisions)
                    v = (el.findtext("staff") or "1", el.findtext("voice") or "1")
                    voices[v] = max(voices.get(v, 0), t)
            # a <forward> belongs to its voice whatever the staff
            for (staff, voice) in [k for k in voices if k[0] == "*"]:
                end = voices.pop((staff, voice))
                same = [k for k in voices if k[1] == voice]
                for k in same or [("1", voice)]:
                    voices[k] = max(voices.get(k, 0), end)
            num = re.match(r"\d+", m.get("number") or "")
            key = num.group(0) if num else m.get("number")
            if bars and bars[-1][0] == key:  # second piece of a split bar
                prev = bars[-1][2]
                for v, d in voices.items():
                    prev[v] = prev.get(v, 0) + d
            else:
                bars.append((key, Fraction(beats * 4, beat_type), voices))
        parts.append((part.get("id"), staves, bars))
    return parts


def check(path, draft_path):
    errors = []
    try:
        etree.parse(path)
    except Exception as exc:
        return [f"XML does not parse: {exc}"]
    try:
        import music21

        music21.converter.parse(path)
    except Exception as exc:
        errors.append(f"music21 cannot read the score: {type(exc).__name__}: {exc}")
    cand, draft = _bars(path), _bars(draft_path)
    if len(cand) != len(draft):
        errors.append(f"{len(cand)} parts, draft has {len(draft)}")
    for (pid, staves, bars), (_, dstaves, dbars) in zip(cand, draft):
        if staves != dstaves:
            errors.append(f"part {pid}: {staves} staves, draft has {dstaves}")
        if len(bars) != len(dbars):
            errors.append(f"part {pid}: {len(bars)} bars, draft has {len(dbars)}")
        for i, (num, expected, voices) in enumerate(bars):
            for (staff, voice), length in voices.items():
                if length > expected:
                    errors.append(
                        f"part {pid} bar {num} staff {staff} voice {voice}: "
                        f"{length} quarters, longer than the {expected} in the time signature"
                    )
            longest = max(voices.values(), default=Fraction(0))
            if longest < expected and i not in (0, len(bars) - 1):
                errors.append(f"part {pid} bar {num}: no voice fills the bar ({longest} of {expected} quarters)")
    return errors


if __name__ == "__main__":
    import sys

    errs = check(sys.argv[1], sys.argv[2])
    print("\n".join(errs) if errs else "gate passed")
