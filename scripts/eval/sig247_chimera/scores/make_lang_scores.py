#!/usr/bin/env python3
"""Write the SIG-247 language test scores: the opening of a public-domain song in each language the
page reads by its own rules or lexicon, melody and words as published.

Real melodies (notes and syllable placement from the LilyPond scores on Wikipedia, read 2026-12-17):
  fr_il_est_ne.musicxml   Il est né, le divin Enfant: the refrain (en.wikipedia.org, "Il est né, le divin Enfant")
  it_tu_scendi.musicxml   Tu scendi dalle stelle: the first strophe, ending on the song's closing cadence
                          (it.wikipedia.org, "Tu scendi dalle stelle")
  zh_mo_li_hua.musicxml   茉莉花: the first eight bars (zh.wikipedia.org, "茉莉花 (民歌)"), simplified characters

No notated melody found, so still a public-domain text on one stepwise test tune (pronunciation only):
  pt_ciranda.musicxml           Ciranda, cirandinha (Brazilian folk song)
  yue_yut_gwong_gwong.musicxml  月光光 (Cantonese nursery rhyme)

Tempos are chosen for clear words, not taken from the sources.

  python3 make_lang_scores.py
"""
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).parent
DIV = 2  # divisions per quarter: eighth 1, quarter 2, dotted quarter 3, half 4, dotted half 6
TYPES = {1: ("eighth", 0), 2: ("quarter", 0), 3: ("quarter", 1), 4: ("half", 0), 6: ("half", 1), 8: ("whole", 0)}

# Real melodies. Each bar is a list of notes "Pitch/duration" ("Bb4/2", "F#4/1", "r/2").
# A note starting with _ continues the previous syllable (a melisma, slurred); with = it is tied
# to the previous note. Every other note takes the next syllable of `lyrics` (LilyPond style:
# "--" joins a word's syllables, ‿ puts two syllables on one note).
REAL = [
    dict(name="fr_il_est_ne.musicxml", title="Il est né, le divin Enfant (refrain)", fifths=1, time=(2, 4), bpm=120,
         bars=["D4/2 G4/2", "G4/2 B4/1 G4/1", "D4/2 G4/2", "G4/4",
               "G4/2 G4/1 A4/1", "B4/2 C5/1 B4/1", "A4/2 G4/2", "A4/1 _F#4/1 D4/2",
               "D4/2 G4/2", "G4/2 B4/1 G4/1", "D4/2 G4/2", "G4/4",
               "G4/2 A4/2", "B4/2 C5/1 B4/1", "A4/2 D5/2", "G4/4"],
         lyrics="Il est né le di -- vin En -- fant, jou -- ez haut -- bois, ré -- son -- nez mu -- set -- tes! "
                "Il est né, le di -- vin En -- fant, chan -- tons tous son a -- vè -- ne -- ment!"),
    dict(name="it_tu_scendi.musicxml", title="Tu scendi dalle stelle (first strophe)", fifths=-3, time=(6, 8), bpm=90,
         pickup="Bb4/1",
         bars=["Bb4/2 C5/1 Bb4/2 Ab4/1", "Ab4/1 G4/4 F4/1", "G4/1 _Ab4/1 Bb4/1 Bb4/1 _Ab4/1 _G4/1", "F4/3 =F4/2 G4/1",
               "F4/2 G4/1 Ab4/2 G4/1", "F4/3 C5/3", "Bb4/1 _C5/1 Bb4/1 Ab4/1 _G4/1 _F4/1", "Eb4/6"],
         lyrics="Tu scen -- di dal -- le stel -- le, o Re del Cie -- lo, e vie -- ni‿in u -- na grot -- ta,‿al fred -- do‿e‿al ge -- lo."),
    dict(name="zh_mo_li_hua.musicxml", title="茉莉花 (first eight bars)", fifths=0, time=(2, 2), bpm=88,
         bars=["E4/2 E4/1 G4/1 A4/1 _C5/1 C5/1 A4/1", "G4/2 G4/1 _A4/1 G4/2 r/2",
               "E4/2 E4/1 G4/1 A4/1 _C5/1 C5/1 A4/1", "G4/2 G4/1 _A4/1 G4/2 r/2",
               "G4/2 G4/2 G4/2 E4/1 _G4/1", "A4/2 A4/2 G4/4",
               "E4/2 D4/1 _E4/1 G4/2 E4/1 _D4/1", "C4/2 C4/1 _D4/1 C4/4"],
         lyrics="好 一 朵 美 丽 的 茉 莉 花， 好 一 朵 美 丽 的 茉 莉 花， 芬 芳 美 丽 满 枝 桠， 又 香 又 白 人 人 夸。"),
]

# No notated melody found: the text on a stepwise test tune over C4-A4, (degree, octave, quarters).
TEST_TUNE = [(0, 4, 1), (2, 4, 1), (4, 4, 1), (4, 4, 1), (5, 4, 1), (4, 4, 1), (2, 4, 2), (3, 4, 1), (1, 4, 1), (2, 4, 1), (0, 4, 1), (1, 4, 2), (4, 4, 2)]
TEST = [
    dict(name="pt_ciranda.musicxml", title="Ciranda, cirandinha (text on a test tune)",
         words="Ci-ran-da, ci-ran-di-nha, va-mos to-dos ci-ran-dar! Va-mos dar a mei-a vol-ta, vol-ta e mei-a va-mos dar."),
    dict(name="yue_yut_gwong_gwong.musicxml", title="月光光 (text on a test tune)",
         words="月 光 光， 照 地 堂， 蝦 仔 你 乖 乖 瞓 落 床， 聽 朝 阿 媽 要 趕 插 秧 囉， 阿 爺 睇 牛 佢 上 山 崗。"),
]


def syllables(lyrics):
    """LilyPond-style lyrics → [(text, syllabic)]."""
    toks = lyrics.split()
    out, i = [], 0
    while i < len(toks):
        word = [toks[i]]
        while i + 2 < len(toks) and toks[i + 1] == "--":
            word.append(toks[i + 2])
            i += 2
        i += 1
        for j, s in enumerate(word):
            out.append((s, "single" if len(word) == 1 else "begin" if j == 0 else "end" if j == len(word) - 1 else "middle"))
    return out


def pitch_xml(p):
    step, rest = p[0], p[1:]
    alter = {"#": 1, "b": -1}.get(rest[0], 0) if rest[0] in "#b" else 0
    octave = rest[-1]
    return f"<pitch><step>{step}</step>{f'<alter>{alter}</alter>' if alter else ''}<octave>{octave}</octave></pitch>"


def lyric_xml(text, syllabic):
    parts = text.split("‿")
    inner = "<elision>‿</elision>".join(f"<text>{escape(p)}</text>" for p in parts)
    return f'<lyric number="1"><syllabic>{syllabic}</syllabic>{inner}</lyric>'


def write(name, title, fifths, time, bpm, measures):
    """measures: [[(pitch|None, dur, lyric|None, syllabic, notations)]]; the first may be a pickup."""
    beats, unit = time
    full = beats * DIV * 4 // unit
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<score-partwise version="3.1">', f"<work><work-title>{escape(title)}</work-title></work>",
           '<part-list><score-part id="P1"><part-name>Voice</part-name></score-part></part-list>', '<part id="P1">']
    pickup = sum(n[1] for n in measures[0]) < full
    for mi, m in enumerate(measures):
        num = mi if pickup else mi + 1
        implicit = ' implicit="yes"' if pickup and mi == 0 else ""
        out.append(f'<measure number="{num}"{implicit}>')
        if mi == 0:
            out.append(f'<attributes><divisions>{DIV}</divisions><key><fifths>{fifths}</fifths></key><time><beats>{beats}</beats><beat-type>{unit}</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>')
            out.append(f'<direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>{bpm}</per-minute></metronome></direction-type><sound tempo="{bpm}"/></direction>')
        for p, dur, lyr, syl, nots in m:
            typ, dots = TYPES[dur]
            if p is None:
                out.append(f'<note><rest/><duration>{dur}</duration><voice>1</voice><type>{typ}</type>{"<dot/>" * dots}</note>')
                continue
            ties = "".join(f'<tie type="{t}"/>' for t in ("stop", "start") if f"tie-{t}" in nots)
            nt = "".join(f'<tied type="{t}"/>' for t in ("stop", "start") if f"tie-{t}" in nots)
            nt += "".join(f'<slur type="{t}" number="1"/>' for t in ("stop", "start") if f"slur-{t}" in nots)
            out.append(f'<note>{pitch_xml(p)}<duration>{dur}</duration>{ties}<voice>1</voice><type>{typ}</type>{"<dot/>" * dots}'
                       f'{f"<notations>{nt}</notations>" if nt else ""}{lyric_xml(lyr, syl) if lyr else ""}</note>')
        out.append("</measure>")
    out += ["</part>", "</score-partwise>"]
    (HERE / name).write_text("\n".join(out) + "\n", encoding="utf-8")


def real(name, title, fifths, time, bpm, bars, lyrics, pickup=None):
    syls = iter(syllables(lyrics))
    measures = []
    notes = []  # every note, to mark slurs and ties on its neighbours
    for bar in ([pickup] if pickup else []) + bars:
        m = []
        for tok in bar.split():
            mark = tok[0] if tok[0] in "_=" else ""
            p, d = tok.lstrip("_=").split("/")
            n = [None if p == "r" else p, int(d), None, None, set()]
            if p != "r" and not mark:
                n[2], n[3] = next(syls)
            if mark:
                prev = notes[-1]
                kind = "slur" if mark == "_" else "tie"
                if f"{kind}-stop" in prev[4]:
                    prev[4].discard(f"{kind}-stop")  # a longer melisma: one slur over it all
                else:
                    prev[4].add(f"{kind}-start")
                n[4].add(f"{kind}-stop")
            m.append(n)
            notes.append(n)
        measures.append(m)
    left = list(syls)
    assert not left, f"{name}: {len(left)} syllables without a note: {left}"
    write(name, title, fifths, time, bpm, measures)


def test_tune(name, title, words, bpm=96):
    syls = []
    for w in words.split():
        ps = w.split("-")
        syls += [(p, "single" if len(ps) == 1 else "begin" if j == 0 else "end" if j == len(ps) - 1 else "middle") for j, p in enumerate(ps)]
    measures, cur, used = [], [], 0
    for k, (text, sy) in enumerate(syls):
        deg, octv, q = TEST_TUNE[k % len(TEST_TUNE)]
        dur = q * DIV
        if used + dur > 4 * DIV:
            if used < 4 * DIV:
                cur.append((None, 4 * DIV - used, None, None, set()))
            measures.append(cur)
            cur, used = [], 0
        cur.append((f"{'CDEFGAB'[deg]}{octv}", dur, text, sy, set()))
        used += dur
    if used < 4 * DIV:
        cur.append((None, 4 * DIV - used, None, None, set()))
    measures.append(cur)
    write(name, title, 0, (4, 4), bpm, measures)


for s in REAL:
    real(**s)
for s in TEST:
    test_tune(**s)
