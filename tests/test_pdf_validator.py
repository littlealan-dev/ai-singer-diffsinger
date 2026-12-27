"""Compare the public results against the original phase 0 command."""

import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from src.backend.pdf_import.validate import validate

HARNESS = Path(__file__).resolve().parents[1] / "docs/specs/sig-246-reference/validator"
SCORES = ("02", "03", "06", "08", "09", "12", "15", "16", "17", "19")


def _expected(report):
    counts = Counter()
    for message in report["P0"]:
        category = {"G1": "xml", "G2": "music21", "E4": "render"}.get(message.split(":")[0], "engraving")
        counts["p0", category] += 1
    for kind, messages in report["P1"].items():
        for message in messages:
            category = {"text": "words", "beams": "stems"}.get(kind, kind)
            if message.endswith("the notes are in another order than printed"):
                category = "notes"
            counts["p1", category] += 1
    for message in report["P2"]:
        if message.startswith("[marks]"):
            category = "marks"
        elif "longer than the" in message:
            category = "voice_too_long"
        else:
            category = "bar_not_filled"
        counts["p2", category] += 1
    return counts


@pytest.mark.parametrize("score", SCORES)
def test_phase_zero_parity(score, record_property):
    if not os.getenv("SIG246_ROOT") or not os.getenv("SIG246_CORPUS"):
        pytest.skip("Set SIG246_ROOT and SIG246_CORPUS for phase 0 draft checks")
    root = Path(os.environ["SIG246_ROOT"])
    (draft,) = (root / "drafts").glob(f"{score}_*/draft.musicxml")
    name = draft.parent.name
    facts_path = root / "facts" / f"{name}.json"
    (pdf,) = Path(os.environ["SIG246_CORPUS"]).glob(f"*/{name}.pdf")
    command = [sys.executable, "-B", "validate.py", str(facts_path), str(draft), "--pdf", str(pdf)]
    run = subprocess.run(command, cwd=HARNESS, capture_output=True, check=False, timeout=90)
    reference = json.loads(run.stdout)
    assert run.returncode == int(not reference["passed"])
    facts = json.loads(facts_path.read_text())
    start = time.perf_counter()
    result = validate(facts, draft, pdf)
    record_property("validation_seconds", time.perf_counter() - start)
    actual = Counter(
        (level, problem.category) for level in ("p0", "p1", "p2") for problem in getattr(result, level)
    )
    expected = _expected(reference)
    # A flag drawn as a beam used to be a sign and a beam problem per bar; now one warning names them all.
    redrawn = [("p1", "signs"), ("p1", "stems")]
    fewer = [expected.pop(k, 0) - actual.pop(k, 0) for k in redrawn]
    assert min(fewer) >= 0 and bool(max(fewer)) == bool(actual.pop(("p2", "flags"), 0))
    if score == "03":
        # Six aligned whole rests drawn as shapes open the score. The
        # reference harness skipped them, as did the 74-measure draft.
        assert actual.pop(("p1", "bars")) == 2
        assert result.line_up == {i: i + 1 for i in range(1, 75)}
        assert not any(p.category == "signs" for p in result.p1)  # no displaced signatures
    if score == "15":
        # Phase 0 matched bars by their number of notes. 21 bars of this score found no partner, though both
        # sides have the same number: they were called missing, and the words of two whole lines went unread.
        assert expected.pop(("p1", "bars")) == 42 and not actual["p1", "bars"]
        assert actual.pop(("p1", "words")) > expected.pop(("p1", "words"))
        for kind in (("p1", "lyrics"), ("p2", "marks")):
            assert actual.pop(kind) < expected.pop(kind)
    assert actual == expected
    assert not result.p0
    assert result.passed == (not reference["P0"])  # P1 no longer fails a file (Alan, 2026-12-25)
    assert "pieces" not in facts
    assert result.line_up
    assert all(1 <= b <= len(result.line_up) for p in result.p1 + result.p2 for b in p.bars)
    assert all(s >= 1 for p in result.p1 + result.p2 for s in p.staves)
    assert all(not p.bars for p in result.p1 if p.category == "words")
    if score == "08":
        first = [p for p in result.p1 if p.detail.startswith("measure 0 ")]
        assert first and all(p.bars == [1] for p in first)
        # a lyric line names only the bars whose words differ
        assert {len(p.bars) for p in result.p1 if p.category == "lyrics"} == {1}


def test_invalid_xml_is_p0(tmp_path):
    path = tmp_path / "bad.musicxml"
    path.write_text("<score-partwise>")
    result = validate({}, path)
    assert not result.passed
    assert result.p0[0].category == "xml"
    assert result.p0[0].detail.startswith("G1:")
    assert not result.p1 and not result.p2


@pytest.mark.parametrize("remaining", [[], ["finish verse two"]])
def test_empty_submission_cannot_finish_or_count_as_a_paid_partial_repair(tmp_path, remaining):
    from unittest.mock import Mock

    from src.backend.pdf_import.agent import RepairRun

    sandbox = Mock()
    sandbox.get.return_value = b"""<score-partwise version="4.0">
        <part-list><score-part id="P1"><part-name>Voice</part-name></score-part></part-list>
        <part id="P1"/></score-partwise>"""
    run = RepairRun(sandbox, None, {"pages": [], "systems": []}, None, tmp_path, 1)
    try:
        reply = run._submitted("out.musicxml", ["edited lyrics"], [], remaining)
        outcome = run._outcome(False)
    finally:
        run.log.close()
    assert not reply["accepted"]
    assert not outcome.passed and not outcome.fixed
    assert outcome.validation.p0[0].category == "full_score"
    assert "No measures" in reply["errors"][0]
