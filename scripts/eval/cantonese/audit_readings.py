"""Audit lyric runs against the offline dictionaries, before changing a local live score."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from src.pronunciation.cantonese import HAN, matches, resolve


def lyric_groups(notes):
    # Preserve held notes. Punctuation, explicit Jyutping and language changes
    # separate readings. A gap in the music does not force a linguistic break.
    chunk = []
    for i, row in enumerate(notes):
        if row.get("lang", "yue") == "yue":
            if row.get("lyric") is None and "han" not in row:
                continue
            char = row.get("han", row.get("text", ""))
            if HAN.fullmatch(char) and not row.get("explicit_jyutping"):
                chunk.append(i)
                continue
        if chunk:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def audit(notes, update=False):
    report = {"syllables": 0, "changes": [], "public_matches": [], "decisions": []}
    for group in lyric_groups(notes):
        report["syllables"] += len(group)
        text = "".join(notes[i].get("han", notes[i].get("text")) for i in group)
        for hit in matches(text):
            report["public_matches"].append(
                dict(**asdict(hit), note=group[hit.start] + 1)
            )
        for decision in resolve(text, audit=True):
            pos = group[decision.start]
            report["decisions"].append(dict(**asdict(decision), note=pos + 1))
            for j, chosen in enumerate(decision.chosen, decision.start):
                ix = group[j]
                row = notes[ix]
                old = row["jp"] if "jp" in row else row["lyric"]["text"]
                if old == chosen:
                    continue
                report["changes"].append(
                    {
                        "note": ix + 1,
                        "bar": row.get("bar", row.get("measure")),
                        "character": text[j],
                        "before": old,
                        "after": chosen,
                        "source": decision.source,
                    }
                )
                if update:
                    if (
                        not chosen
                        or decision.source != "reviewed"
                        or old != decision.original[j - decision.start]
                    ):
                        raise ValueError(
                            f"Review non-dictionary reading at note {ix + 1} before replacing it"
                        )
                    row["lyric"]["text"] = chosen
    return report


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "source", type=Path, help="Tokens JSON, melody JSON or live listening HTML"
    )
    cli.add_argument("report", type=Path)
    cli.add_argument(
        "--write-player",
        type=Path,
        help="Create a separate player with reviewed changes only",
    )
    args = cli.parse_args()
    raw = args.source.read_text(encoding="utf-8")
    if args.source.suffix == ".html":
        marker = "const notes="
        start = raw.index(marker) + len(marker)
        notes, size = json.JSONDecoder().raw_decode(raw[start:])
    else:
        if args.write_player:
            cli.error("--write-player requires an HTML source")
        source = json.loads(raw)
        notes = source if isinstance(source, list) else source["notes"]
    result = audit(notes, update=bool(args.write_player))
    args.report.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.write_player:
        payload = json.dumps(notes, ensure_ascii=False, separators=(",", ":")).replace(
            "</", "<\\/"
        )
        with args.write_player.open("x", encoding="utf-8") as f:
            f.write(raw[:start] + payload + raw[start + size :])
    print(result["syllables"], "syllables", len(result["changes"]), "changes")


if __name__ == "__main__":
    main()
