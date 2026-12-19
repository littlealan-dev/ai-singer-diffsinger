#!/usr/bin/env python3
"""Write the SIG-247 listening-test scores: single part, single voice, solo melody, lyrics.

  en_o_come_all_ye_faithful.musicxml   soprano line of the SIG-247 attachment (verse 1 + refrain)
  la_adeste_fideles.musicxml           the same notes with the Latin text (ecclesiastical)
  de_ode_an_die_freude.musicxml        Beethoven / Schiller, first strophe, D major
  de_stille_nacht.musicxml             Gruber / Mohr, verse 1, C major (melody written from memory)

All tunes and texts are public domain.

  python3 make_scores.py <o-come-all-ye-faithful.mxl from SIG-247>
"""
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).parent
STEP = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
NAMES = ["C", "C", "D", "D", "E", "F", "F", "G", "G", "A", "A", "B"]
ALTER = [0, 1, 0, 1, 0, 0, 1, 0, 1, 0, 1, 0]
TYPES = {4: ("whole", 0), 3: ("half", 1), 2: ("half", 0), 1.5: ("quarter", 1), 1: ("quarter", 0), 0.75: ("eighth", 1), 0.5: ("eighth", 0), 0.25: ("16th", 0)}


def extract_soprano(mxl):
    """Top note of voice 1 in the first piano part, with verse-1 lyrics (as the original experiment)."""
    with zipfile.ZipFile(mxl) as z:
        root = ET.fromstring(z.read("score.xml"))
    part = [p for p in root.iter("part") if p.get("id") == "P1"][0]
    measures = []
    for m in part.findall("measure"):
        t, last, notes = 0, 0, {}
        for el in m:
            if el.tag == "backup":
                t -= int(el.findtext("duration"))
            elif el.tag == "forward":
                t += int(el.findtext("duration"))
            elif el.tag == "note":
                d = int(el.findtext("duration") or 0)
                if el.find("chord") is not None:
                    t -= last
                if el.findtext("voice") == "1" and el.find("pitch") is not None:
                    p = el.find("pitch")
                    midi = 12 * (int(p.findtext("octave")) + 1) + STEP[p.findtext("step")] + int(float(p.findtext("alter") or 0))
                    ly = el.find("lyric")
                    lyr = (ly.findtext("text"), ly.findtext("syllabic") or "single") if ly is not None else None
                    cur = notes.get(t)
                    if cur is None or midi > cur[0]:
                        notes[t] = (midi, d, lyr or (cur[2] if cur else None))
                    elif lyr and not cur[2]:
                        notes[t] = (cur[0], cur[1], lyr)
                last = d
                t += d
        measures.append([notes[k] for k in sorted(notes)])
    # fixes noted in SIG-247: the verse number in the first lyric, and verse 2's stray "ti" in m7
    m1 = measures[0][0]
    measures[0][0] = (m1[0], m1[1], ("O", "single"))
    m7 = measures[6]
    measures[6] = [m7[0], (m7[1][0], m7[1][1], None)] + m7[2:]
    return measures, 2  # divisions: eighth = 1


LATIN = (
    "A-des-te fi-de-les, lae-ti tri-um-phan-tes; ve-ni-te, ve-ni-te in Beth-le-hem. "
    "Na-tum vi-de-te Re-gem an-ge-lo-rum. Ve-ni-te a-do-re-mus, ve-ni-te a-do-re-mus, "
    "ve-ni-te a-do-re-mus Do-mi-num."
)


def syllables(text):
    out = []
    for word in text.split():
        parts = word.split("-")
        for i, p in enumerate(parts):
            kind = "single" if len(parts) == 1 else "begin" if i == 0 else "end" if i == len(parts) - 1 else "middle"
            out.append((p, kind))
    return out


def relyric(measures, text):
    syl = iter(syllables(text))
    out = [[(m, d, next(syl) if ly else None) for (m, d, ly) in meas] for meas in measures]
    left = list(syl)
    assert not left, left
    return out


def p(name, octave, alter=0):
    return 12 * (octave + 1) + STEP[name] + alter


def S(t, k="single"):
    return (t, k)


# Ode an die Freude, D major, 4/4, divisions 2 (eighth = 1)
FS4, G4, A4, E4, D4 = p("F", 4, 1), p("G", 4), p("A", 4), p("E", 4), p("D", 4)
ODE = [
    [(FS4, 2, S("Freu", "begin")), (FS4, 2, S("de,", "end")), (G4, 2, S("schö", "begin")), (A4, 2, S("ner", "end"))],
    [(A4, 2, S("Göt", "begin")), (G4, 2, S("ter", "middle")), (FS4, 2, S("fun", "middle")), (E4, 2, S("ken,", "end"))],
    [(D4, 2, S("Toch", "begin")), (D4, 2, S("ter", "end")), (E4, 2, S("aus")), (FS4, 2, S("E", "begin"))],
    [(FS4, 3, S("ly", "middle")), (E4, 1, S("si", "middle")), (E4, 4, S("um,", "end"))],
    [(FS4, 2, S("wir")), (FS4, 2, S("be", "begin")), (G4, 2, S("tre", "middle")), (A4, 2, S("ten", "end"))],
    [(A4, 2, S("feu", "begin")), (G4, 2, S("er", "middle")), (FS4, 2, S("trun", "middle")), (E4, 2, S("ken,", "end"))],
    [(D4, 2, S("Himm", "begin")), (D4, 2, S("li", "middle")), (E4, 2, S("sche,", "end")), (FS4, 2, S("dein"))],
    [(E4, 3, S("Hei", "begin")), (D4, 1, S("lig", "middle")), (D4, 4, S("tum!", "end"))],
]

# Stille Nacht, C major, 6/8, divisions 4 (sixteenth = 1)
C4, D4n, E4n, F4, G4n, A4n, B4, C5, D5, E5, F5 = (p("C", 4), p("D", 4), p("E", 4), p("F", 4), p("G", 4), p("A", 4), p("B", 4), p("C", 5), p("D", 5), p("E", 5), p("F", 5))
STILLE = [
    [(G4n, 3, S("Stil", "begin")), (A4n, 1, S("le", "end")), (G4n, 2, S("Nacht,")), (E4n, 6, None)],
    [(G4n, 3, S("hei", "begin")), (A4n, 1, S("li", "middle")), (G4n, 2, S("ge", "end")), (E4n, 6, S("Nacht!"))],
    [(D5, 4, S("Al", "begin")), (D5, 2, S("les", "end")), (B4, 6, S("schläft,"))],
    [(C5, 4, S("ein", "begin")), (C5, 2, S("sam", "end")), (G4n, 6, S("wacht"))],
    [(A4n, 4, S("nur")), (A4n, 2, S("das")), (C5, 3, S("trau", "begin")), (B4, 1, S("te", "end")), (A4n, 2, S("hoch", "begin"))],
    [(G4n, 3, S("hei", "middle")), (A4n, 1, S("li", "middle")), (G4n, 2, S("ge", "end")), (E4n, 6, S("Paar."))],
    [(A4n, 4, S("Hol", "begin")), (A4n, 2, S("der", "end")), (C5, 3, S("Kna", "begin")), (B4, 1, S("be", "end")), (A4n, 2, S("im"))],
    [(G4n, 3, S("lo", "begin")), (A4n, 1, S("cki", "middle")), (G4n, 2, S("gen", "end")), (E4n, 6, S("Haar,"))],
    [(D5, 4, S("schlaf")), (D5, 2, S("in")), (F5, 3, S("himm", "begin")), (D5, 1, S("li", "middle")), (B4, 2, S("scher", "end"))],
    [(C5, 6, S("Ruh!")), (E5, 6, S("schlaf"))],
    [(C5, 3, S("in")), (G4n, 1, S("himm", "begin")), (E4n, 2, S("li", "middle")), (G4n, 3, S("scher", "end")), (F4, 1, None), (D4n, 2, None)],
    [(C4, 12, S("Ruh!"))],
]


def write(path, title, measures, divisions, beats, beat_type, fifths, bpm, pickup=False):
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 4.0 Partwise//EN" "http://www.musicxml.org/dtds/partwise.dtd">',
           '<score-partwise version="4.0">',
           f"  <work><work-title>{escape(title)}</work-title></work>",
           '  <part-list><score-part id="P1"><part-name>Voice</part-name></score-part></part-list>',
           '  <part id="P1">']
    for i, meas in enumerate(measures):
        attr = ' implicit="yes"' if (pickup and i == 0) else ""
        out.append(f'    <measure number="{i if pickup else i + 1}"{attr}>')
        if i == 0:
            out.append(f"      <attributes><divisions>{divisions}</divisions><key><fifths>{fifths}</fifths></key>"
                       f"<time><beats>{beats}</beats><beat-type>{beat_type}</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>")
            out.append(f'      <direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>{bpm}</per-minute></metronome></direction-type><sound tempo="{bpm}"/></direction>')
        for midi, dur, ly in meas:
            pc, octv = midi % 12, midi // 12 - 1
            q = dur / divisions
            typ, dots = TYPES[q]
            alter = f"<alter>{ALTER[pc]}</alter>" if ALTER[pc] else ""
            lyric = ""
            if ly:
                lyric = f'<lyric number="1"><syllabic>{ly[1]}</syllabic><text>{escape(ly[0])}</text></lyric>'
            out.append(f"      <note><pitch><step>{NAMES[pc]}</step>{alter}<octave>{octv}</octave></pitch><duration>{dur}</duration>"
                       f"<voice>1</voice><type>{typ}</type>{'<dot/>' * dots}{lyric}</note>")
        out.append("    </measure>")
    out += ["  </part>", "</score-partwise>", ""]
    path.write_text("\n".join(out), encoding="utf-8")
    print(path.name, sum(len(m) for m in measures), "notes")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sop, div = extract_soprano(sys.argv[1])
    write(HERE / "en_o_come_all_ye_faithful.musicxml", "O Come, All Ye Faithful (verse 1, soprano)", sop, div, 4, 4, 1, 96, pickup=True)
    write(HERE / "la_adeste_fideles.musicxml", "Adeste Fideles (verse 1, soprano)", relyric(sop, LATIN), div, 4, 4, 1, 96, pickup=True)
    write(HERE / "de_ode_an_die_freude.musicxml", "Ode an die Freude", ODE, 2, 4, 4, 2, 112)
    write(HERE / "de_stille_nacht.musicxml", "Stille Nacht (verse 1)", STILLE, 4, 6, 8, 0, 72)
