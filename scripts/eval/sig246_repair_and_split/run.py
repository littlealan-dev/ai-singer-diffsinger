"""Test only: one PDF repair that also writes a singable part for each voice.

It is the product's repair agent, with its sandbox image, tools, model and budget. Two things differ:
the prompt has one more section (prompt_split.txt), and the added parts (ids starting "split-") are
taken out before the file is compared with the PDF, then checked on their own.

    run.py IMPORT_DIR OUT_DIR [--budget 3.20]

IMPORT_DIR holds an import's source.pdf, draft.musicxml and facts_full.json. This is a paid run:
it needs PDF_IMPORT_GEMINI_API_KEY in the environment, and Docker running.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from fractions import Fraction
from pathlib import Path

from lxml import etree

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from src.backend.pdf_import import agent, sandbox  # noqa: E402
from src.backend.pdf_import.budget import max_seconds  # noqa: E402
from src.backend.pdf_import.validate import Problem  # noqa: E402

SPLIT = "split-"
BEFORE = "You have a budget of"
DONE = "1. **The file is 100% correct,** and its re-engraving matches the original PDF. Submit it."
DONE_SPLIT = (
    "1. **The file is 100% correct,** its re-engraving matches the original PDF, and each singer has their "
    "own part. Submit it."
)


def make_prompt(budget_usd: float, product=agent.make_prompt) -> str:
    text = product(budget_usd)
    assert text.count(BEFORE) == 1 and text.count(DONE) == 1, "the product's prompt has changed"
    section = (HERE / "prompt_split.txt").read_text(encoding="utf-8").strip()
    return text.replace(BEFORE, f"{section}\n\n{BEFORE}").replace(DONE, DONE_SPLIT)


def take_out(data: bytes) -> bytes:
    """The file without its added parts: what is compared with the PDF."""
    root = etree.fromstring(data)
    for element in root.xpath("part-list/score-part | part"):
        if (element.get("id") or "").startswith(SPLIT):
            element.getparent().remove(element)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


def bars(part) -> list[tuple[Fraction, list[tuple[Fraction, Fraction]], bool]]:
    """Each bar's length in quarters, its notes and rests as (start, end), and whether it has a chord."""
    found, divisions = [], 1
    for measure in part.findall("measure"):
        at = end = Fraction(0)
        spans, chord = [], False
        for element in measure:
            if element.tag == "attributes" and element.findtext("divisions"):
                divisions = int(element.findtext("divisions"))
            length = Fraction(element.findtext("duration") or 0) / divisions
            if element.tag == "backup":
                at -= length
            elif element.tag == "forward":
                at += length
            elif element.tag == "note" and element.find("grace") is None:
                if element.find("chord") is not None:
                    chord = True
                    continue
                spans.append((at, at + length))
                at += length
            end = max(end, at)
        found.append((end, spans, chord))
    return found


def check_split(data: bytes) -> tuple[list[str], list[str]]:
    """The added parts' names, and what makes one of them not singable."""
    root = etree.fromstring(data)
    names = {p.get("id"): p.findtext("part-name") or "" for p in root.findall("part-list/score-part")}
    parts = {p.get("id"): p for p in root.findall("part")}
    printed = [bars(p) for i, p in parts.items() if not i.startswith(SPLIT)]
    added = [i for i in names if i.startswith(SPLIT)]
    problems = [] if added else ["no part has an id that starts with split-"]
    for identifier in added:
        name = names[identifier] or identifier
        if identifier not in parts:
            problems.append(f"{name}: listed, but it has no music")
            continue
        own = bars(parts[identifier])
        if printed and len(own) != len(printed[0]):
            problems.append(f"{name}: {len(own)} bars, the transcribed parts have {len(printed[0])}")
        if parts[identifier].find(".//lyric") is None:
            problems.append(f"{name}: no words")
        for number, (_, spans, chord) in enumerate(own, 1):
            at = Fraction(0)
            clash = chord
            full = True
            for start, end in sorted(spans):
                clash |= start < at
                full &= start <= at
                at = max(at, end)
            length = max((p[number - 1][0] for p in printed if number <= len(p)), default=at)
            if clash:
                problems.append(f"{name}: bar {number} has more than one note at a time")
            if not full or at != length:
                problems.append(f"{name}: bar {number} is not full: {float(at)} of {float(length)} quarters")
    return [names[i] for i in added], problems


class SplitRun(agent.RepairRun):
    def _score(self, path, name):
        target = super()._score(path, name)
        full = target.with_name(f"full_{name}")
        full.write_bytes(target.read_bytes())
        try:
            target.write_bytes(take_out(full.read_bytes()))
        except etree.XMLSyntaxError as exc:
            raise ValueError(f"not well-formed XML: {exc}") from exc
        return target

    def _full(self, path: Path) -> bytes:
        return path.with_name(f"full_{path.name}").read_bytes()

    def _validate(self, path):
        found = super()._validate(path)
        found.p0.extend(Problem("split", [], [], None, line) for line in check_split(self._full(path))[1])
        return found

    def _check(self, score_path):
        reply = super()._check(score_path)
        if "differences" in reply:
            parts, problems = check_split(self._full(self._checked))
            reply["split_parts"] = {"parts": parts, "problems": problems[:40]}
            self._event("split_check", parts=parts, problems=problems)
        return reply

    def _picture(self, score_path, line_starts):
        printed = "check/printed.musicxml"  # like the comparison: without the added parts
        self.sandbox.put(printed, self._checked.read_bytes())
        return super()._picture(printed, line_starts)

    def _submitted(self, score_path, changes, doubts, remaining):
        reply = super()._submitted(score_path, changes, doubts, remaining)
        if self._submit and "accepted" in reply:
            self._submit["file"] = self._full(self.workdir / "submitted.musicxml")
        return reply

    def _outcome(self, timed_out):
        outcome = super()._outcome(timed_out)
        if not self._submit and self._checked:
            outcome.file = self._full(self._checked)
        return outcome


def main(argv=None, model=None) -> dict:
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("import_dir", type=Path)
    options.add_argument("out_dir", type=Path)
    options.add_argument("--budget", type=float, default=3.20)
    args = options.parse_args(argv)
    source = args.import_dir.resolve()
    out = args.out_dir.resolve()
    out.mkdir(parents=True)  # a new folder for each run
    os.environ.setdefault("PDF_IMPORT_SANDBOX", "docker")
    agent.make_prompt = make_prompt
    model = model or agent.gemini()
    facts = json.loads((source / "facts_full.json").read_text())
    sandbox.check_ready()
    started = time.monotonic()
    box = sandbox.open_sandbox(f"split-{int(time.time())}", max_seconds() + 600)
    try:
        agent.prepare(box, (source / "source.pdf").read_bytes(), (source / "draft.musicxml").read_bytes())
        run = SplitRun(box, model, facts, source / "source.pdf", out, args.budget)
        outcome = run.run()
    finally:
        box.close()
    if outcome.file:
        (out / "result.musicxml").write_bytes(outcome.file)
    found = outcome.validation
    summary = dict(
        passed=outcome.passed, reason=outcome.reason, seconds=round(time.monotonic() - started),
        cost_usd=round(run.spent, 4), model_calls=run.model_calls, tokens=run.tokens,
        findings={level: len(getattr(found, level)) for level in ("p0", "p1", "p2")} if found else None,
        parts=check_split(outcome.file)[0] if outcome.file else [],
        changes=outcome.changes, doubts=outcome.doubts, remaining=outcome.remaining,
    )
    (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    print(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


if __name__ == "__main__":
    main()
