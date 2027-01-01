"""Resolve Cantonese in score order, before the worker passes notes to WASM."""

import re

from src.pronunciation.cantonese import HAN, readings

# A missing text is a held note. One written syllable gets one lyric note.
TOKEN = re.compile(r"([a-zA-Z]+[1-6]?|.)([,;.:!?，。；：！？、]?)")


# Approach A already includes the reference intensity. CHIMERA fits len to
# the vowel duration and caps it at max seconds.
RISES = {
    "2": {"at": "start", "st": -2.32, "len": 0.18, "max": 0.120},
    "5": {"at": "start", "st": -2.46, "len": 0.19, "max": 0.095},
}


def resolve_notes(notes, mode="non-tonal"):
    """Resolve readings before assigning a single rise to each eligible attack."""
    if mode not in ("non-tonal", "tonal"):
        raise ValueError("Unsupported Cantonese mode")
    targets = []

    def flush():
        if not targets:
            return
        values = readings("".join(c for _, c, _ in targets))
        for (note, c, punctuation), reading in zip(targets, values, strict=True):
            if not reading:
                raise ValueError(f"No Jyutping for {c} at measure {note['measure']}")
            note["lyric"]["text"] = reading + punctuation
        targets.clear()

    # Musical rests and melismas do not necessarily end a lexical phrase.
    for n in notes:
        if n["lyric"] is None:
            continue
        token = TOKEN.fullmatch(n["lyric"]["text"])
        if token is None:
            raise ValueError(f"Expect one Cantonese syllable at measure {n['measure']}")
        char, mark = token.groups()
        if HAN.fullmatch(char):
            targets.append((n, char, mark))
        elif char.isascii() and char[0].isalpha():
            flush()
        else:
            raise ValueError(f"Invalid Cantonese lyric at measure {n['measure']}")
        if mark:
            flush()
    flush()

    for note in notes:
        note.pop("pitch", None)
        if mode == "non-tonal" or note["lyric"] is None:
            continue
        reading = TOKEN.fullmatch(note["lyric"]["text"]).group(1)
        if reading[-1] not in "123456":
            raise ValueError(f"Include a Jyutping tone at measure {note['measure']}")
        if reading[-1] in RISES:
            note["pitch"] = [RISES[reading[-1]].copy()]
