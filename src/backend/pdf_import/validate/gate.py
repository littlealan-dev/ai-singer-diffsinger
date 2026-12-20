"""Voice lengths for G6 and G7, combining split bars as in phase 0."""

import re
from fractions import Fraction

from lxml import etree


def part_bars(path):
    root = etree.parse(path).getroot()
    parts = []
    for part in root.findall("part"):
        divisions, beats, beat_type, staves = 1, 4, 4, 1
        bars = []  # (number, expected, {voice: length})
        for index, m in enumerate(part.findall("measure"), 1):
            a = m.find("attributes")
            if a is not None:
                divisions = int(a.findtext("divisions") or divisions)
                if a.find("time") is not None:
                    beats = int(a.findtext("time/beats"))
                    beat_type = int(a.findtext("time/beat-type"))
                staves = int(a.findtext("staves") or staves)
            # per-voice end time, following the <backup>/<forward> cursor
            voices, t = {}, Fraction(0)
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
            for staff, voice in [k for k in voices if k[0] == "*"]:
                end = voices.pop((staff, voice))
                same = [k for k in voices if k[1] == voice]
                for k in same or [("1", voice)]:
                    voices[k] = max(voices.get(k, 0), end)
            num = re.match(r"\d+", m.get("number") or "")
            key = num.group(0) if num else m.get("number")
            if bars and bars[-1][0] == key:  # second piece of a split bar
                bars[-1][3].append(index)
                prev = bars[-1][2]
                for v, d in voices.items():
                    prev[v] = prev.get(v, 0) + d
            else:
                bars.append((key, Fraction(beats * 4, beat_type), voices, [index]))
        parts.append((part.get("id"), staves, bars))
    return parts
