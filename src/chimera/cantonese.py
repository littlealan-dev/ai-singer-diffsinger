"""Resolve Cantonese in score order, before the worker passes notes to WASM."""

import re

# A missing text is a held note. One written syllable gets one lyric note.
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af〇]")
TOKEN = re.compile(r"([a-zA-Z]+[1-6]?|.)([,;.:!?，。；：！？、]?)")


def resolve_notes(notes, mode="non-tonal"):
    """Keep the dictionary tones available. Only the written MIDI supplies pitch."""
    if mode != "non-tonal":
        raise ValueError("Only non-tonal Cantonese is available")
    targets = []

    def flush():
        if not targets:
            return
        from ToJyutping import get_jyutping_list

        values = get_jyutping_list("".join(c for _, c, _ in targets))
        for (note, c, punctuation), (char, reading) in zip(targets, values, strict=True):
            if c != char or not reading:
                raise ValueError(f"No Jyutping for {c} at measure {note['measure']}")
            note["lyric"]["text"] = reading + punctuation
        targets.clear()

    end = 0
    for n in notes:
        if n["t"] > end + 0.001:
            flush()
        end = n["t"] + n["dur"]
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
