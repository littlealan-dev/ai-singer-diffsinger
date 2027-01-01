import pytest

from scripts.eval.cantonese.audit_readings import audit
from src.chimera.cantonese import resolve_notes
from src.pronunciation.cantonese import matches, readings, resolve


def notes(*lyrics):
    return [
        {"t": i * 2, "dur": 0.5, "measure": i + 1, "lyric": {"text": s} if s else None}
        for i, s in enumerate(lyrics)
    ]


def test_reviewed_readings_are_not_global_substitutions():
    assert readings("已變淡") == ["ji5", "bin3", "taam5"]
    assert readings("鹹淡") == ["haam4", "taam5"]
    assert readings("心淡冷淡平淡淡忘") == [
        "sam1",
        "taam5",
        "laang5",
        "daam6",
        "ping4",
        "daam6",
        "daam6",
        "mong4",
    ]
    assert readings("鹹淡水") == ["haam4", "taam5", "seoi2"]
    assert readings("淡") == ["daam6"]
    assert resolve("鹹淡")[0].source == "reviewed"
    assert "haam4 daam6" in resolve("鹹淡")[0].alternatives


def test_rests_and_holds_do_not_change_words_or_timing():
    seq = notes("變", None, "淡，", "鹹", "淡")
    resolve_notes(seq)
    assert [n["lyric"]["text"] if n["lyric"] else None for n in seq] == [
        "bin3",
        None,
        "taam5，",
        "haam4",
        "taam5",
    ]
    assert [n["t"] for n in seq] == [0, 2, 4, 6, 8]


def test_explicit_jyutping_and_punctuation_are_boundaries():
    seq = notes("變", "daam6", "鹹。", "淡", "變", "nei5", "淡")
    resolve_notes(seq)
    assert [n["lyric"]["text"] for n in seq] == [
        "bin3",
        "daam6",
        "haam4。",
        "daam6",
        "bin3",
        "nei5",
        "daam6",
    ]


def test_dictionary_evidence_and_ambiguity():
    assert resolve("心淡")[0].source == "Words.hk+Rime"
    # Multiple legitimate readings: don't select whichever is first in an IME file.
    a = resolve("淡水", audit=True)[0]
    assert a.chosen == ("taam5", "seoi2")
    assert "daam6 seoi2" in a.alternatives and "multiple_readings" in a.flags
    assert "source_disagreement" in resolve("一唱一和")[0].flags
    assert "context_disagreement" in resolve("十九")[0].flags
    assert readings("十九") == ["sap6", "gau2"]
    assert "no_phrase" in resolve("淡", audit=True)[0].flags
    assert [m.text for m in matches("一剎那")] == ["一剎", "一剎那", "剎那"]


def test_dictionary_can_fill_a_missing_reading():
    assert readings("做𪃏") == ["zou6", "mui2"]
    assert resolve("做𪃏")[0].source == "Rime"
    assert "missing_reading" in resolve("𠀀", audit=True)[0].flags
    with pytest.raises(ValueError, match="measure 1"):
        resolve_notes(notes("𠀀"))


def test_local_player_only_updates_reviewed_readings():
    seq = [
        {"text": c, "lang": "yue", "lyric": {"text": jp}}
        for c, jp in zip("變淡鹹淡", ["bin3", "daam6", "haam4", "daam6"])
    ]
    seq.insert(1, {"text": "", "lang": "yue", "lyric": None})
    assert audit(seq)["syllables"] == 4
    assert seq[2]["lyric"]["text"] == "daam6"
    report = audit(seq, update=True)
    assert [d["note"] for d in report["changes"]] == [3, 5]
    assert seq[2]["lyric"]["text"] == seq[4]["lyric"]["text"] == "taam5"
    assert audit(seq, update=True)["changes"] == []
    seq[2]["lyric"]["text"] = "taam4"
    with pytest.raises(ValueError, match="note 3"):
        audit(seq, update=True)
