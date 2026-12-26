"""Draws a MusicXML file as a PDF, for the repair agent to look at. Runs in the sandbox.

    picture.py SCORE OUT.pdf --lines 0,5,10

--lines are the bars (0-based, in file order) that begin a line of music in the original PDF. Prints
{"pages": N, "no_font": ["...", ...]}: the characters that no installed font has. The PDF shows a box
for each of those. engrave.py, next to this file in the image, is the backend's own.
"""

import argparse
import json
import subprocess
import tempfile
import unicodedata
from pathlib import Path

from lxml import etree

MUSIC_FONT = "Leipzig"  # Verovio's, for the music signs it writes as text


def ranges(charset: str) -> list[tuple[int, int]]:
    """fontconfig's "20-7e a0 2669-266f" as pairs of first and last."""
    pairs = [part.partition("-") for part in charset.split()]
    return [(int(first, 16), int(last or first, 16)) for first, _, last in pairs]


def installed_fonts() -> list[tuple[str, list[tuple[int, int]]]]:
    command = ["fc-list", "--format", "%{family}|%{charset}\n"]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    fonts = [line.partition("|") for line in out.splitlines()]
    return [(family, ranges(charset)) for family, _, charset in fonts]


def written(svg: str) -> set[tuple[str, bool]]:
    """Each character the engraving writes as text, and whether it is in the music font."""
    found = set()

    def read(element, music):
        family = element.get("font-family")
        own = family == MUSIC_FONT if family else music
        found.update((c, own) for c in element.text or "")
        for child in element:
            read(child, own)
            found.update((c, own) for c in child.tail or "")

    for text in etree.fromstring(svg.encode(), etree.XMLParser(huge_tree=True)).iter("{*}text"):
        read(text, False)
    # Spaces, controls and joiners draw nothing.
    return {(c, music) for c, music in found if unicodedata.category(c) not in ("Zs", "Zl", "Zp", "Cc", "Cf")}


def without_font(svgs: list[str], fonts) -> list[str]:
    def covered(code, music):
        return any(
            first <= code <= last
            for family, charset in fonts
            if not music or family == MUSIC_FONT
            for first, last in charset
        )

    missing = {c for svg in svgs for c, music in written(svg) if not covered(ord(c), music)}
    return [f"{c} (U+{ord(c):04X})" for c in sorted(missing)]


def draw(score: Path, out: Path, lines: set[int]) -> dict:
    import engrave

    out.unlink(missing_ok=True)  # a failure must not leave the last file's picture
    out.parent.mkdir(parents=True, exist_ok=True)
    svgs = engrave.render(str(score), lines)
    pages = engrave.pages(svgs)
    with tempfile.TemporaryDirectory() as folder:
        files = [Path(folder) / f"{i}.svg" for i in range(len(pages))]
        for file, page in zip(files, pages, strict=True):
            file.write_text(page, encoding="utf-8")
        subprocess.run(["rsvg-convert", "--unlimited", "--format", "pdf", "--output", out, *files], check=True)
    return {"pages": len(pages), "no_font": without_font(svgs, installed_fonts())}


if __name__ == "__main__":
    options = argparse.ArgumentParser()
    options.add_argument("score", type=Path)
    options.add_argument("out", type=Path)
    options.add_argument("--lines", default="")
    args = options.parse_args()
    starts = {int(bar) for bar in args.lines.split(",") if bar}
    print(json.dumps(draw(args.score, args.out, starts), ensure_ascii=False))
