"""Compile local Words.hk JSON and Rime words YAML exports into a reproducible offline index."""

import argparse
import gzip
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

from ToJyutping.Jyutping import regex

HAN_WORD = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af〇]{2,}"
)


def build(hk, rime, target):
    # Separate columns retain provenance. A single syllable must align with each Hanzi.
    records = defaultdict(lambda: (set(), set()))

    def add(word, value, column):
        if not HAN_WORD.fullmatch(word):
            return
        parts = value.split()
        if len(parts) != len(word) or not all(
            regex.fullmatch(s) and s[-1] in "123456" for s in parts
        ):
            return
        records[word][column].add(" ".join(parts))

    for word, readings in json.loads(hk.read_text(encoding="utf-8")).items():
        for jp in readings:
            add(word.removesuffix("*"), jp, 0)
    # The payload following Rime's YAML header consists of tab-separated records.
    _, end, body = rime.read_text(encoding="utf-8").partition("\n...\n")
    if not end:
        raise ValueError("Missing Rime dictionary header")
    for line in body.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            add(parts[0], parts[1], 1)
    counts = [sum(bool(pair[i]) for pair in records.values()) for i in (0, 1)]
    if not all(counts):
        raise ValueError("No usable phrases for one or both sources")
    with (
        target.open("wb") as raw,
        gzip.GzipFile(
            filename="", fileobj=raw, mode="wb", mtime=0, compresslevel=9
        ) as out,
    ):
        for word, (a, b) in sorted(records.items()):
            out.write(
                f"{word}\t{','.join(sorted(a))}\t{','.join(sorted(b))}\n".encode()
            )
    print(f"{len(records)} phrases, {counts[0]} Words.hk, {counts[1]} Rime")
    for path in (hk, rime, target):
        print(hashlib.sha256(path.read_bytes()).hexdigest(), path.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("hk", "rime", "target"):
        parser.add_argument(arg, type=Path)
    build(**vars(parser.parse_args()))
