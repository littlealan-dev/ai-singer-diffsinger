"""Hong Kong Cantonese lyric readings, independent of score timing and synthesis."""

import gzip
import json
import re
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ToJyutping import get_jyutping_candidates, get_jyutping_list

ROOT = Path(__file__).parent
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af〇]")


@dataclass(frozen=True)
class Phrase:
    start: int
    text: str
    words_hk: tuple[str, ...]
    rime: tuple[str, ...]

    @property
    def options(self):
        return set(self.words_hk) | set(self.rime)


@dataclass(frozen=True)
class Decision:
    start: int
    text: str
    original: tuple[str | None, ...]
    chosen: tuple[str | None, ...]
    source: str
    alternatives: tuple[str, ...]
    flags: tuple[str, ...]


@lru_cache(maxsize=1)
def reviewed():
    entries = json.loads((ROOT / "yue_hk.json").read_text(encoding="utf-8"))
    for word, entry in entries.items():
        for reading in (entry["preferred"], *entry["alternatives"]):
            if len(reading.split()) != len(word) or not all(
                re.fullmatch("[a-z]+[1-6]", s) for s in reading.split()
            ):
                raise ValueError(f"Invalid reviewed Cantonese reading for {word}")
    return entries


@lru_cache(maxsize=1)
def _index():
    # Serialized order is UTF-8 lexicographic. Parse only matching rows in a worker.
    with gzip.open(ROOT / "yue.tsv.gz") as f:
        return tuple(f)


def matches(text):
    """All public phrase hits, including overlaps, for audit and resolution."""
    index = _index()
    for i in range(len(text) - 1):
        lo = 0
        for j in range(i + 2, len(text) + 1):
            word = text[i:j]
            key = word.encode()
            lo = bisect_left(index, key, lo)
            if lo == len(index) or not index[lo].startswith(key):
                break
            if index[lo].startswith(key + b"\t"):
                _, hk, rime = index[lo].decode().rstrip("\n").split("\t")
                yield Phrase(
                    i,
                    word,
                    tuple(hk.split(",")) if hk else (),
                    tuple(rime.split(",")) if rime else (),
                )


def _spans(text, hits):
    # Reserve reviewed phrases first, even when a longer IME entry overlaps one.
    reserved = set()
    choices = {}
    for i in range(len(text)):
        if i in reserved:
            continue
        for word in sorted(reviewed(), key=len, reverse=True):
            if text.startswith(word, i):
                choices[i] = word
                reserved.update(range(i, i + len(word)))
                break
    for hit in hits:  # increasing start, then increasing length
        if not any(i in reserved for i in range(hit.start, hit.start + len(hit.text))):
            choices[hit.start] = hit.text
    i = 0
    while i < len(text):
        word = choices.get(i, text[i])
        yield i, word
        i += len(word)


def resolve(text: str, *, audit=False) -> list[Decision]:
    """Resolve one Han phrase. A conflict is reviewable, never a silent dictionary vote."""
    if not text:
        return []
    base = get_jyutping_list(text)
    if [char for char, _ in base] != list(text):
        raise ValueError("Cantonese lyrics must align one character per syllable")
    originals = tuple(jp for _, jp in base)
    candidates = get_jyutping_candidates(text) if audit else None
    hits = list(matches(text))
    lookup = {(h.start, h.text): h for h in hits}
    decisions = []
    for i, word in _spans(text, hits):
        original = originals[i : i + len(word)]
        chosen = original
        source = "ToJyutping"
        flags = []
        hit = lookup.get((i, word))
        options = hit.options if hit else set()
        if word in reviewed():
            rule = reviewed()[word]
            chosen = tuple(rule["preferred"].split())
            options.update(rule["alternatives"])
            source = "reviewed"
        elif hit:
            if len(options) > 1:
                flags.append("multiple_readings")
            if hit.words_hk and hit.rime and set(hit.words_hk) != set(hit.rime):
                flags.append("source_disagreement")
            compatible = [
                tuple(jp.split())
                for jp in options
                if all(
                    not old or old == new
                    for old, new in zip(original, jp.split(), strict=True)
                )
            ]
            if not compatible:
                flags.append("context_disagreement")
            elif len(compatible) == 1:
                chosen = compatible[0]
                source = "+".join(
                    name
                    for name, values in (("Words.hk", hit.words_hk), ("Rime", hit.rime))
                    if " ".join(chosen) in values
                )
        else:
            flags.append("no_phrase")
            if candidates is not None:
                options.update(candidates[i][1] or ())
                if len(options) > 1:
                    flags.append("multiple_readings")
        if not all(chosen):
            flags.append("missing_reading")
        if all(original):
            options.add(" ".join(original))
        if all(chosen):
            options.discard(" ".join(chosen))
        decisions.append(
            Decision(
                i, word, original, chosen, source, tuple(sorted(options)), tuple(flags)
            )
        )
    return decisions


def readings(text: str) -> list[str | None]:
    return [jp for part in resolve(text) for jp in part.chosen]
