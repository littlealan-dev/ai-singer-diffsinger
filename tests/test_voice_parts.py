from __future__ import annotations

import os
import shutil
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import src.api.voice_parts as voice_parts_module
from src.api import parse_score, synthesize
from src.musicxml.solfege import GENERATED_LYRIC_NAME
from src.api.voice_parts import (
    _analyze_part_voice_parts,
    _choose_notes_ranked,
    _choose_notes_trivial_ranked,
    _collect_derived_target_candidates,
    _copy_section_melody_into_target,
    _finalize_transform_result,
    _lint_finding,
    _merge_source_timeline_events_into_native_target,
    _normalize_materialized_musicxml_stem,
    _reviewable_action_required_from_finalized,
    _run_preflight_plan_lint,
    _validate_structural_singability,
    analyze_score_voice_parts,
    finalize_review_materialization,
    parse_voice_part_plan,
    prepare_score_for_voice_part,
    preprocess_voice_parts,
    synthesize_preflight_action_required,
    validate_voice_part_status,
)
from src.musicxml.parser import parse_musicxml_with_summary
from tests.test_preprocess_assembler import _satb_excerpt_score


ROOT_DIR = Path(__file__).parent.parent
TEST_XML = ROOT_DIR / "assets/test_data/amazing-grace-satb-verse1.xml"


class VoicePartFlowTests(unittest.TestCase):
    def test_synthesize_preflight_handles_malformed_target_signals(self) -> None:
        score = {
            "parts": [{"part_id": "Alto", "part_name": "Alto", "notes": []}],
            "score_summary": {"parts": [{"part_id": "Alto"}]},
            "voice_part_signals": {"parts": [
                {"part_index": "invalid", "part_id": "Alto"},
            ]},
        }
        result = synthesize_preflight_action_required(score, part_index=0)
        self.assertEqual(result["action"], "preprocessing_required")
        self.assertEqual(result["reason"], "complexity_signal_unavailable_without_derived_target")

        score["voice_part_signals"]["parts"] = [
            {"part_index": 0, "part_id": "Soprano", "multi_voice_part": False}
        ]
        result = synthesize_preflight_action_required(score, part_index=0)
        self.assertEqual(result["action"], "preprocessing_required")
        self.assertEqual(result["reason"], "complexity_signal_inconsistent_with_target")

    def test_solfege_requirement_checks_all_eligible_lyric_onsets(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Alto",
                    "notes": [
                        {"lyric": lyric, "is_rest": False}
                        for lyric in ["do", "re", "mi", "fa", *(["lyrics"] * 16)]
                    ],
                }
            ]
        }

        result = synthesize_preflight_action_required(
            score,
            part_index=0,
            require_solfege_lyrics=True,
        )

        assert result is not None
        assert result["action"] == "solfege_lyrics_required"
        diagnostics = result["diagnostics"]["solfege"]
        assert diagnostics["eligible_token_count"] == 20
        assert diagnostics["recognized_solfege_token_count"] == 4
        assert diagnostics["lyric_mode"] == "not_solfege"

    def test_solfege_requirement_accepts_user_authored_whole_tokens(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Alto",
                    "notes": [
                        {"lyric": lyric, "is_rest": False}
                        for lyric in ["Do,", "re", "mi", "fa", "sol", "la"]
                    ],
                }
            ]
        }

        result = synthesize_preflight_action_required(
            score,
            part_index=0,
            require_solfege_lyrics=True,
        )

        assert result is not None
        assert result["action"] == "preprocessing_required"
        assert result["diagnostics"]["solfege"]["lyric_mode"] == "user_solfege"

    def test_synthesize_returns_action_required_for_complex_raw_part(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = synthesize(
            score,
            "missing_voicebank_path",
            part_index=0,
            voice_part_id="alto",
        )
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "preprocessing_required")
        self.assertEqual(result.get("code"), "preprocessing_required")
        self.assertEqual(
            result.get("reason"),
            "complex_score_multi_voice_and_missing_lyrics_without_derived_target",
        )
        failed_rules = result.get("failed_validation_rules") or []
        self.assertIn("complexity_signal.multi_voice_part", failed_rules)
        self.assertIn("complexity_signal.missing_lyric_voice_parts", failed_rules)
        self.assertIn("derived_detection.index_delta_not_met", failed_rules)
        self.assertIn("derived_detection.transform_metadata_not_found", failed_rules)
        diagnostics = result.get("diagnostics") or {}
        self.assertEqual(diagnostics.get("input_part_index"), 0)
        self.assertTrue(diagnostics.get("part_index_in_range"))
        self.assertFalse(diagnostics.get("is_derived_target"))
        self.assertTrue(diagnostics.get("voice_part_signals_present"))
        self.assertTrue(diagnostics.get("signal_parts_present"))
        self.assertTrue(diagnostics.get("target_signal_found"))
        self.assertTrue(diagnostics.get("has_multi_voice_part_signal"))
        self.assertTrue(diagnostics.get("has_missing_lyric_voice_parts_signal"))

    def test_synthesize_requires_preprocess_even_when_propagation_enabled(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = synthesize(
            score,
            "missing_voicebank_path",
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
        )
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "preprocessing_required")

    def test_synthesize_preflight_reports_invalid_part_index(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = synthesize(
            score,
            "missing_voicebank_path",
            part_index=999,
            voice_part_id="alto",
        )
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "preprocessing_required")
        self.assertEqual(result.get("reason"), "target_part_not_found_for_preflight")
        self.assertIn(
            "input_validation.part_index_out_of_range",
            result.get("failed_validation_rules") or [],
        )

    def test_prepare_score_propagates_lyrics_when_confirmed(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = prepare_score_for_voice_part(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )
        self.assertEqual(result.get("status"), "ready")
        transformed = result["score"]
        notes = transformed["parts"][0]["notes"]
        self.assertTrue(any(note.get("lyric") for note in notes if not note.get("is_rest")))
        self.assertIn("voice_part_transforms", transformed)

    def test_synthesize_preflight_guides_derived_target_when_preprocessed(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        prep = prepare_score_for_voice_part(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )
        self.assertEqual(prep.get("status"), "ready")
        transformed = prep["score"]

        result = synthesize(
            transformed,
            "missing_voicebank_path",
            part_index=0,  # Intentionally raw/original part.
            voice_part_id="alto",
        )
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "preprocessing_required")
        self.assertEqual(
            result.get("reason"),
            "preprocessed_score_without_derived_target_selection",
        )
        failed_rules = result.get("failed_validation_rules") or []
        self.assertIn(
            "derived_detection.derived_target_not_selected_after_preprocess",
            failed_rules,
        )
        diagnostics = result.get("diagnostics") or {}
        self.assertTrue(diagnostics.get("preprocessed_score_detected"))
        suggested = diagnostics.get("suggested_derived_targets_for_input_part") or []
        self.assertTrue(suggested)
        self.assertTrue(any(isinstance(item.get("part_index"), int) for item in suggested))
        self.assertIn("targeted the original complex part", str(result.get("message") or ""))


class VoicePartAnalysisAndPlanTests(unittest.TestCase):
    def test_derived_target_candidates_exclude_hidden_default_lane(self) -> None:
        score = {
            "parts": [
                {"part_id": "P1", "part_name": "Women", "notes": []},
                {
                    "part_id": "P_VISIBLE",
                    "part_name": "Women - voice part 1 (Derived)",
                    "notes": [],
                },
            ],
            "voice_part_transforms": {
                "visible": {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 1",
                    "source_voice_part_id": "voice part 1",
                    "source_part_index": 0,
                    "appended_part_ref": {
                        "part_id": "P_VISIBLE",
                        "part_name": "Women - voice part 1 (Derived)",
                        "part_index": 1,
                    },
                },
                "hidden": {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 2",
                    "source_voice_part_id": "voice part 2",
                    "source_part_index": 0,
                    "appended_part_ref": {
                        "part_id": "P_HIDDEN",
                        "part_name": "voice part 2 (Derived)",
                        "part_index": 2,
                        "hidden_default_lane": True,
                    },
                },
            },
        }

        candidates = _collect_derived_target_candidates(score)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].get("target_voice_part_id"), "voice part 1")

    def test_normalize_materialized_musicxml_stem_strips_trailing_derived_suffixes(self) -> None:
        self.assertEqual(_normalize_materialized_musicxml_stem("score"), "score")
        self.assertEqual(
            _normalize_materialized_musicxml_stem("score.derived_b97c72611a"),
            "score",
        )
        self.assertEqual(
            _normalize_materialized_musicxml_stem(
                "score.derived_b97c72611a.derived_9fe0c01f3e"
            ),
            "score",
        )

    def test_materialized_derived_parts_reparse_with_matching_part_count(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <staves>2</staves>
        <clef number="1"><sign>G</sign><line>2</line></clef>
        <clef number="2"><sign>F</sign><line>4</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
        <staff>1</staff>
        <lyric><text>la</text></lyric>
      </note>
      <backup><duration>1</duration></backup>
      <note>
        <pitch><step>A</step><octave>4</octave></pitch>
        <duration>1</duration>
        <voice>2</voice>
        <type>quarter</type>
        <staff>1</staff>
      </note>
      <backup><duration>1</duration></backup>
      <note>
        <pitch><step>C</step><octave>3</octave></pitch>
        <duration>4</duration>
        <voice>5</voice>
        <type>whole</type>
        <staff>2</staff>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "two-staff.xml"
            source_path.write_text(xml, encoding="utf-8")
            score = parse_score(source_path, verse_number=1)

            result = preprocess_voice_parts(
                score=score,
                request={
                    "plan": {
                        "targets": [
                            {
                                "target": {
                                    "part_index": 0,
                                    "voice_part_id": "voice part 2",
                                },
                                "actions": [
                                    {
                                        "type": "propagate_lyrics",
                                        "source_priority": [
                                            {
                                                "part_index": 0,
                                                "voice_part_id": "voice part 1",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                },
            )

            self.assertEqual(result.get("status"), "ready")
            current_parts = result["score"]["parts"]
            derived_path = Path(result["modified_musicxml_path"])
            _, summary = parse_musicxml_with_summary(derived_path)
            tree = ET.parse(derived_path)

        self.assertEqual(len(summary["parts"]), len(current_parts))
        derived_summary_parts = [
            part for part in summary["parts"] if part.get("is_derived_part")
        ]
        self.assertEqual(len(derived_summary_parts), 2)
        self.assertEqual(
            [part["part_index"] for part in derived_summary_parts],
            [2, 3],
        )

        root = tree.getroot()
        derived_xml_parts = [
            part
            for part in root.findall("part")
            if str(part.get("id") or "").startswith("P_DERIVED_")
        ]
        self.assertEqual(len(derived_xml_parts), 2)
        for part in derived_xml_parts:
            for staves in part.findall(".//staves"):
                self.assertEqual(staves.text, "1")
            self.assertFalse(part.findall(".//clef[@number='2']"))

    def test_chord_split_derived_parts_keep_ties_that_still_connect(self) -> None:
        def note(step, octave, duration, note_type, *, chord=False, tie=None, lyric=None):
            ties = "".join(f'<tie type="{t}"/>' for t in (tie or []))
            tied = "".join(f'<tied type="{t}"/>' for t in (tie or []))
            return (
                "<note>"
                + ("<chord/>" if chord else "")
                + f"<pitch><step>{step}</step><octave>{octave}</octave></pitch>"
                + f"<duration>{duration}</duration>{ties}<voice>1</voice><type>{note_type}</type>"
                + (f"<notations>{tied}</notations>" if tied else "")
                + (
                    f'<lyric number="1"><syllabic>single</syllabic><text>{lyric}</text></lyric>'
                    if lyric
                    else ""
                )
                + "</note>"
            )

        measures = [
            # A chord tied over the barline in both notes.
            note("E", 5, 8, "whole", tie=["start"], lyric="la")
            + note("C", 5, 8, "whole", chord=True, tie=["start"]),
            note("E", 5, 4, "half", tie=["stop"])
            + note("C", 5, 4, "half", chord=True, tie=["stop"])
            + note("G", 4, 2, "quarter", tie=["start"], lyric="la")
            + note("G", 4, 2, "quarter", tie=["stop"]),
            # Only the upper chord note is tied on: the lower lane would join F4 to A4.
            note("A", 4, 4, "half", tie=["start"], lyric="la")
            + note("F", 4, 4, "half", chord=True)
            + note("A", 4, 4, "half", tie=["stop"]),
        ]
        body = "".join(
            f'<measure number="{number}">'
            + (
                "<attributes><divisions>2</divisions><key><fifths>0</fifths></key>"
                "<time><beats>4</beats><beat-type>4</beat-type></time>"
                "<clef><sign>G</sign><line>2</line></clef></attributes>"
                if number == 1
                else ""
            )
            + content
            + "</measure>"
            for number, content in enumerate(measures, start=1)
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1">'
            '<part-list><score-part id="P1"><part-name>Women</part-name></score-part></part-list>'
            f'<part id="P1">{body}</part></score-partwise>'
        )

        def lane(rank_index):
            source = {"part_id": "Women", "voice_part_id": "voice part 1"}
            return {
                "source": source,
                "output": {"mode": "append_new_derived_lane"},
                "split_coverage": "complete",
                "sections": [
                    {
                        "start_measure": 1,
                        "end_measure": 3,
                        "mode": "derive",
                        "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                        "method": "ranked",
                        "rank_index": rank_index,
                        "rank_fallback": "greedy",
                        "melody_source": source,
                        "lyric_source": source,
                        "lyric_strategy": "strict_onset",
                        "lyric_policy": "replace_all",
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "tied-chords.xml"
            source_path.write_text(xml, encoding="utf-8")
            score = parse_score(source_path, verse_number=1)
            result = preprocess_voice_parts(
                score=score,
                request={"plan": {"targets": [lane(0), lane(1)]}},
            )
            self.assertEqual(result.get("status"), "ready", result)
            root = ET.parse(result["modified_musicxml_path"]).getroot()
            reparsed = parse_score(result["modified_musicxml_path"], verse_number=1)

        def written_ties(part):
            return [
                (
                    n.findtext("pitch/step") + n.findtext("pitch/octave"),
                    [t.get("type") for t in n.findall("tie")],
                    [t.get("type") for t in n.findall("notations/tied")],
                )
                for n in part.iter("note")
                if n.find("rest") is None
            ]

        upper, lower = [
            part for part in root.findall("part") if part.get("id", "").startswith("P_DERIVED_")
        ]
        self.assertEqual(
            written_ties(upper),
            [
                ("E5", ["start"], ["start"]),
                ("E5", ["stop"], ["stop"]),
                ("G4", ["start"], ["start"]),
                ("G4", ["stop"], ["stop"]),
                ("A4", ["start"], ["start"]),
                ("A4", ["stop"], ["stop"]),
            ],
        )
        self.assertEqual(
            written_ties(lower),
            [
                ("C5", ["start"], ["start"]),
                ("C5", ["stop"], ["stop"]),
                ("G4", ["start"], ["start"]),
                ("G4", ["stop"], ["stop"]),
                ("F4", [], []),
                # Its source tie began on A4 in the upper lane, so nothing joins it here.
                ("A4", [], []),
            ],
        )
        lower_reparsed = [
            (n["pitch_step"] + str(n["pitch_octave"]), n.get("tie_type"))
            for n in reparsed["parts"][-1]["notes"]
            if not n.get("is_rest")
        ]
        self.assertEqual(
            lower_reparsed,
            [("C5", "start"), ("C5", "stop"), ("G4", "start"), ("G4", "stop"), ("F4", None), ("A4", None)],
        )

    def test_trivial_chord_split_maps_rank_to_rank_when_counts_match(self) -> None:
        grouped = {
            (1, 0.0): [
                {"pitch_midi": 60.0},
                {"pitch_midi": 67.0},
            ],
            (1, 1.0): [
                {"pitch_midi": 62.0},
                {"pitch_midi": 69.0},
            ],
        }
        upper = _choose_notes_trivial_ranked(
            grouped,
            target_voice_rank=0,
            target_voice_part_count=2,
            split_selector="upper",
        )
        lower = _choose_notes_trivial_ranked(
            grouped,
            target_voice_rank=1,
            target_voice_part_count=2,
            split_selector="lower",
        )
        self.assertEqual([int(n["pitch_midi"]) for n in upper], [67, 69])
        self.assertEqual([int(n["pitch_midi"]) for n in lower], [60, 62])

    def test_trivial_chord_split_falls_back_when_counts_mismatch(self) -> None:
        grouped = {
            (1, 0.0): [
                {"pitch_midi": 52.0},
                {"pitch_midi": 60.0},
                {"pitch_midi": 67.0},
            ],
        }
        picked_upper = _choose_notes_trivial_ranked(
            grouped,
            target_voice_rank=0,
            target_voice_part_count=2,
            split_selector="upper",
        )
        picked_lower = _choose_notes_trivial_ranked(
            grouped,
            target_voice_rank=0,
            target_voice_part_count=2,
            split_selector="lower",
        )
        self.assertEqual(int(picked_upper[0]["pitch_midi"]), 67)
        self.assertEqual(int(picked_lower[0]["pitch_midi"]), 52)

    def test_ranked_chord_split_selects_requested_top_down_rank(self) -> None:
        grouped = {
            (1, 0.0): [
                {"pitch_midi": 52.0},
                {"pitch_midi": 60.0},
                {"pitch_midi": 67.0},
            ],
            (1, 1.0): [
                {"pitch_midi": 55.0},
                {"pitch_midi": 62.0},
                {"pitch_midi": 69.0},
            ],
        }
        middle = _choose_notes_ranked(
            grouped,
            rank_index=1,
            rank_fallback="greedy",
        )
        self.assertEqual([int(n["pitch_midi"]) for n in middle], [60, 62])

    def test_ranked_chord_split_uses_greedy_fallback_when_rank_missing(self) -> None:
        grouped = {
            (1, 0.0): [
                {"pitch_midi": 52.0},
                {"pitch_midi": 60.0},
                {"pitch_midi": 67.0},
            ],
            (1, 1.0): [
                {"pitch_midi": 55.0},
                {"pitch_midi": 48.0},
            ],
        }
        picked = _choose_notes_ranked(
            grouped,
            rank_index=2,
            rank_fallback="greedy",
        )
        self.assertEqual([int(n["pitch_midi"]) for n in picked], [52, 48])

    def test_ranked_chord_split_skips_when_rank_missing(self) -> None:
        grouped = {
            (1, 0.0): [
                {"pitch_midi": 52.0},
                {"pitch_midi": 60.0},
                {"pitch_midi": 67.0},
            ],
            (1, 1.0): [
                {"pitch_midi": 55.0},
                {"pitch_midi": 48.0},
            ],
        }
        picked = _choose_notes_ranked(
            grouped,
            rank_index=2,
            rank_fallback="skip",
        )
        self.assertEqual([int(n["pitch_midi"]) for n in picked], [52])

    def test_ranked_chord_split_single_note_follows_shared_note_policy(self) -> None:
        grouped = {(1, 0.0): [{"pitch_midi": 55.0}]}
        for fallback in ("greedy", "skip"):
            def pitches(rank_index: int, duplicate_singletons: bool) -> list[int]:
                return [int(n["pitch_midi"]) for n in _choose_notes_ranked(
                    grouped,
                    rank_index=rank_index,
                    rank_fallback=fallback,
                    duplicate_singletons=duplicate_singletons,
                )]
            # A unison: every lane sings it, or only the top lane; the fallback never decides.
            self.assertEqual(pitches(1, True), [55], fallback)
            self.assertEqual(pitches(1, False), [], fallback)
            self.assertEqual(pitches(0, False), [55], fallback)

    def test_preprocess_rejects_deprecated_public_method_b(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "B",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "invalid_section_mode")
        self.assertEqual(result.get("code"), "invalid_section_mode")

    def test_lint_findings_include_registry_metadata_and_failing_attributes(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        finding = next(
            (f for f in findings if f.get("rule") == "same_part_target_completeness"),
            None,
        )
        self.assertIsNotNone(finding)
        self.assertEqual(finding.get("rule_name"), "Same-Part Target Completeness")
        self.assertIn("When one non-default sibling lane", finding.get("rule_definition", ""))
        self.assertIn("Include all required same-part sibling targets", finding.get("suggestion", ""))
        self.assertIsInstance(finding.get("failing_attributes"), dict)

    def test_lint_rejects_derived_part_source_for_original_target(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        derived_part_index = len(score["parts"])
        derived_part = deepcopy(score["parts"][0])
        derived_part["part_id"] = "P_DERIVED_FAKE"
        derived_part["part_name"] = "Women - voice part 1 (Derived)"
        score["parts"].append(derived_part)
        score["voice_part_transforms"] = {
            "fake": {
                "target_voice_part_id": "soprano",
                "source_part_index": 0,
                "source_voice_part_id": "soprano",
                "appended_part_ref": {
                    "part_index": derived_part_index,
                    "part_id": "P_DERIVED_FAKE",
                    "part_name": "Women - voice part 1 (Derived)",
                },
            }
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 1, "voice_part_id": "tenor"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": derived_part_index,
                                "voice_part_id": "soprano",
                            },
                            "lyric_source": {
                                "part_index": derived_part_index,
                                "voice_part_id": "soprano",
                            },
                        }
                    ],
                }
            ]
        }

        lint = _run_preflight_plan_lint(score, plan)

        self.assertFalse(lint.get("ok"))
        findings = lint.get("findings") or []
        derived_source_findings = [
            finding
            for finding in findings
            if finding.get("rule") == "derived_part_source_for_original_target"
        ]
        self.assertEqual(
            {finding.get("source_kind") for finding in derived_source_findings},
            {"melody_source", "lyric_source"},
        )
        self.assertTrue(
            all(
                finding.get("source_part_index") == derived_part_index
                for finding in derived_source_findings
            )
        )

    def test_lint_rejects_generated_solfege_lyric_source(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        for note in score["parts"][0]["notes"]:
            if note.get("lyric"):
                note["lyric_name"] = GENERATED_LYRIC_NAME
        plan = {
            "targets": [
                {
                    "target": {"part_index": 1, "voice_part_id": "tenor"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": 1,
                                "voice_part_id": "tenor",
                            },
                            "lyric_source": {
                                "part_index": 0,
                                "voice_part_id": "soprano",
                            },
                        }
                    ],
                }
            ]
        }

        lint = _run_preflight_plan_lint(score, plan)

        self.assertFalse(lint.get("ok"))
        findings = lint.get("findings") or []
        generated_findings = [
            finding
            for finding in findings
            if finding.get("rule") == "generated_solfege_lyric_source"
        ]
        self.assertEqual(len(generated_findings), 1)
        finding = generated_findings[0]
        self.assertEqual(
            finding["selected_lyric_source"]["stats"][
                "generated_solfege_lyric_note_count"
            ],
            4,
        )
        self.assertEqual(
            finding["failing_attributes"]["generated_lyric_name"],
            GENERATED_LYRIC_NAME,
        )

    def test_source_candidate_hints_exclude_generated_solfege_lyrics(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        for note in score["parts"][0]["notes"]:
            if note.get("lyric"):
                note["lyric_name"] = GENERATED_LYRIC_NAME

        signals = analyze_score_voice_parts(score, verse_number="2")

        part_signals = signals.get("parts") or []
        all_candidates = [
            candidate
            for part in part_signals
            for candidate in part.get("lyric_source_candidates", [])
        ]
        self.assertFalse(
            any(
                candidate.get("source_part_index") == 0
                and candidate.get("source_voice_part_id") == "soprano"
                for candidate in all_candidates
            )
        )
        ranked_sources = [
            source
            for part in part_signals
            for hint in part.get("source_candidate_hints", [])
            for source in hint.get("ranked_sources", [])
        ]
        self.assertFalse(
            any(
                source.get("part_index") == 0
                and source.get("voice_part_id") == "soprano"
                for source in ranked_sources
            )
        )

    def test_lint_findings_use_structured_details_and_templated_message(self) -> None:
        finding = _lint_finding(
            "mixed_region_requires_sections",
            details={
                "region_statuses": ["RESOLVED", "UNASSIGNED_SOURCE"],
                "has_unassigned": True,
            },
            failing_attributes={
                "region_statuses": ["RESOLVED", "UNASSIGNED_SOURCE"],
                "has_unassigned": True,
            },
        )
        self.assertIsInstance(finding.get("details"), dict)
        self.assertEqual(finding["details"]["region_statuses"], ["RESOLVED", "UNASSIGNED_SOURCE"])
        self.assertIn("['RESOLVED', 'UNASSIGNED_SOURCE']", finding.get("message", ""))

    def test_preflight_rejects_trivial_method_when_chord_size_mismatch(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 72.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 69.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 65.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "2",
                            "pitch_midi": 55.0,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
            ]
        }
        lint_result = _run_preflight_plan_lint(score, plan)
        self.assertFalse(lint_result.get("ok"))
        self.assertTrue(
            any(
                finding.get("rule")
                == "trivial_method_requires_equal_chord_voice_part_count"
                for finding in (lint_result.get("findings") or [])
            )
        )

    def test_preflight_allows_trivial_method_when_chord_size_matches(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 72.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 69.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "2",
                            "pitch_midi": 55.0,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
            ]
        }
        lint_result = _run_preflight_plan_lint(score, plan)
        failing_rules = {
            finding.get("rule") for finding in (lint_result.get("findings") or [])
        }
        self.assertNotIn(
            "trivial_method_requires_equal_chord_voice_part_count",
            failing_rules,
        )

    def test_preflight_allows_trivial_method_when_local_chord_size_matches_despite_extra_voice_elsewhere(
        self,
    ) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 72.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 1,
                            "is_rest": False,
                            "voice": "1",
                            "pitch_midi": 69.0,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "measure_number": 2,
                            "is_rest": False,
                            "voice": "2",
                            "pitch_midi": 55.0,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "trivial",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                },
            ]
        }
        lint_result = _run_preflight_plan_lint(score, plan)
        failing_rules = {
            finding.get("rule") for finding in (lint_result.get("findings") or [])
        }
        self.assertNotIn(
            "trivial_method_requires_equal_chord_voice_part_count",
            failing_rules,
        )

    def test_same_part_cross_voice_chord_split_preserves_native_target_notes(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 5.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 66.0,
                            "lyric": "one",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 6.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "two",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 7.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 66.0,
                            "lyric": "three",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 7.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": "three",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 8.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 66.0,
                            "lyric": "four",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 8.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": "four",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 5.0,
                            "duration_beats": 2.0,
                            "pitch_midi": 62.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 7.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 8.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 3,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "ranked",
                            "rank_index": 0,
                            "rank_fallback": "greedy",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_policy": "replace_all",
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 3,
                            "mode": "derive",
                            "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                            "method": "ranked",
                            "rank_index": 1,
                            "rank_fallback": "greedy",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_policy": "replace_all",
                        }
                    ],
                },
            ]
        }

        result = preprocess_voice_parts(score, plan=plan)

        self.assertIn(result.get("status"), {"ready", "ready_with_warnings"})
        alto_part = next(
            part
            for part in result["score"]["parts"]
            if str(part.get("part_name") or "").endswith(" - alto (Derived)")
        )
        alto_notes = [
            note
            for note in sorted(
                alto_part["notes"],
                key=lambda row: (
                    float(row.get("offset_beats") or 0.0),
                    float(row.get("duration_beats") or 0.0),
                    float(row.get("pitch_midi") or 0.0),
                ),
            )
            if int(note.get("measure_number") or 0) == 3 and not note.get("is_rest")
        ]
        self.assertEqual(
            [
                (
                    float(note["offset_beats"]),
                    float(note["duration_beats"]),
                    float(note["pitch_midi"]),
                )
                for note in alto_notes
            ],
            [
                (5.0, 2.0, 62.0),
                (7.0, 1.0, 62.0),
                (8.0, 1.0, 62.0),
            ],
        )

    def test_same_part_cross_voice_merge_copies_source_rest_into_target_silence(self) -> None:
        source_notes = [
            {
                "offset_beats": 37.0,
                "duration_beats": 2.0,
                "pitch_midi": 62.0,
                "pitch_step": "D",
                "pitch_octave": 4,
                "lyric": "Him,",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
            {
                "offset_beats": 39.0,
                "duration_beats": 1.0,
                "pitch_midi": None,
                "lyric": None,
                "syllabic": None,
                "lyric_is_extended": False,
                "is_rest": True,
                "voice": "1",
                "measure_number": 1,
            },
            {
                "offset_beats": 40.0,
                "duration_beats": 1.0,
                "pitch_midi": 62.0,
                "pitch_step": "D",
                "pitch_octave": 4,
                "lyric": "Keep",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
            {
                "offset_beats": 40.0,
                "duration_beats": 1.0,
                "pitch_midi": 57.0,
                "pitch_step": "A",
                "pitch_octave": 3,
                "lyric": "Keep",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
        ]
        working_notes = [
            {
                "offset_beats": 37.0,
                "duration_beats": 2.0,
                "pitch_midi": 62.0,
                "pitch_step": "D",
                "pitch_octave": 4,
                "lyric": None,
                "syllabic": None,
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "2",
                "measure_number": 1,
            },
        ]
        copied_count = _merge_source_timeline_events_into_native_target(
            working_notes=working_notes,
            source_notes=source_notes,
            target_voice="2",
            start_measure=1,
            end_measure=1,
            method="ranked",
            split_selector="lower",
            rank_index=1,
            rank_fallback="greedy",
        )

        self.assertEqual(copied_count, 1)
        measure_events = [
            note
            for note in sorted(
                working_notes,
                key=lambda row: (
                    float(row.get("offset_beats") or 0.0),
                    float(row.get("pitch_midi") or -1.0),
                ),
            )
            if int(note.get("measure_number") or 0) == 1
        ]
        self.assertEqual(
            [
                (
                    float(note["offset_beats"]),
                    float(note["duration_beats"]),
                    "REST" if note.get("is_rest") else float(note["pitch_midi"]),
                )
                for note in measure_events
            ],
            [
                (37.0, 2.0, 62.0),
                (39.0, 1.0, "REST"),
                (40.0, 1.0, 57.0),
            ],
        )

    def test_same_part_cross_voice_merge_can_preserve_same_source_lyrics(self) -> None:
        source_notes = [
            {
                "offset_beats": 40.0,
                "duration_beats": 1.0,
                "pitch_midi": 62.0,
                "pitch_step": "D",
                "pitch_octave": 4,
                "lyric": "Keep",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
            {
                "offset_beats": 40.0,
                "duration_beats": 1.0,
                "pitch_midi": 57.0,
                "pitch_step": "A",
                "pitch_octave": 3,
                "lyric": "Keep",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
        ]
        working_notes = []

        copied_count = _merge_source_timeline_events_into_native_target(
            working_notes=working_notes,
            source_notes=source_notes,
            target_voice="2",
            start_measure=1,
            end_measure=1,
            method="ranked",
            split_selector="lower",
            rank_index=1,
            rank_fallback="greedy",
            preserve_source_lyrics=True,
        )

        self.assertEqual(copied_count, 1)
        self.assertEqual(working_notes[0].get("lyric"), "Keep")
        self.assertEqual(working_notes[0].get("syllabic"), "single")

    def test_same_part_cross_voice_merge_keeps_native_rest_protected(self) -> None:
        source_notes = [
            {
                "offset_beats": 39.0,
                "duration_beats": 1.0,
                "pitch_midi": 57.0,
                "lyric": "Fill",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "1",
                "measure_number": 1,
            },
        ]
        working_notes = [
            {
                "offset_beats": 39.0,
                "duration_beats": 1.0,
                "pitch_midi": None,
                "lyric": None,
                "syllabic": None,
                "lyric_is_extended": False,
                "is_rest": True,
                "voice": "2",
                "measure_number": 1,
            },
        ]
        copied_count = _merge_source_timeline_events_into_native_target(
            working_notes=working_notes,
            source_notes=source_notes,
            target_voice="2",
            start_measure=1,
            end_measure=1,
            method="ranked",
            split_selector="lower",
            rank_index=0,
            rank_fallback="greedy",
        )
        self.assertEqual(copied_count, 0)
        measure_events = [
            note
            for note in working_notes
            if int(note.get("measure_number") or 0) == 1
            and float(note.get("offset_beats") or 0.0) == 39.0
        ]
        self.assertEqual(len(measure_events), 1)
        self.assertTrue(measure_events[0].get("is_rest"))

    def test_same_part_copy_unison_preserves_native_two_beat_target_note(self) -> None:
        source_score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "MEN",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "top",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "up",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "per",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "fill",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 2.0,
                            "pitch_midi": 60.0,
                            "lyric": "own",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "3",
                            "measure_number": 3,
                        },
                    ],
                }
            ]
        }
        working_notes = [
            {
                "offset_beats": 0.0,
                "duration_beats": 2.0,
                "pitch_midi": 60.0,
                "lyric": "own",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": "3",
                "measure_number": 3,
            }
        ]

        copied_count = _copy_section_melody_into_target(
            working_notes=working_notes,
            source_score=source_score,
            target_voice="3",
            target_part_index=0,
            source_part_index=0,
            source_voice_part_id="voice part 2",
            start_measure=3,
            end_measure=3,
        )

        self.assertEqual(copied_count, 1)
        self.assertEqual(
            [
                (
                    float(note["offset_beats"]),
                    float(note["duration_beats"]),
                    float(note["pitch_midi"]),
                    note.get("lyric"),
                )
                for note in sorted(
                    working_notes,
                    key=lambda row: float(row.get("offset_beats") or 0.0),
                )
                if not note.get("is_rest")
            ],
            [
                (0.0, 2.0, 60.0, "own"),
                (2.0, 1.0, 67.0, None),
            ],
        )

    def test_same_part_copy_unison_keeps_copied_lyric_as_propagation_fallback(self) -> None:
        source_score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "MEN",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "top",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "fallback",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 3,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "3",
                            "measure_number": 3,
                        },
                    ],
                }
            ]
        }
        working_notes = []

        copied_count = _copy_section_melody_into_target(
            working_notes=working_notes,
            source_score=source_score,
            target_voice="3",
            target_part_index=0,
            source_part_index=0,
            source_voice_part_id="voice part 2",
            start_measure=3,
            end_measure=3,
            preserve_source_lyrics=True,
        )

        self.assertEqual(copied_count, 1)
        self.assertEqual(working_notes[0].get("lyric"), "fallback")
        self.assertEqual(working_notes[0].get("syllabic"), "single")

    def test_parse_score_note_events_include_extended_fact_fields(self) -> None:
        score = parse_score(TEST_XML, verse_number=1)
        note = next(
            n
            for p in score["parts"]
            for n in p.get("notes", [])
            if not n.get("is_rest")
        )
        self.assertIn("staff", note)
        self.assertIn("chord_group_id", note)
        self.assertIn("lyric_line_index", note)

    def test_analyze_includes_coverage_map_and_verse_metadata(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        signals = score["voice_part_signals"]
        self.assertEqual(signals.get("requested_verse_number"), "1")
        self.assertIn("full_score_analysis", signals)
        part_signal = signals["parts"][0]
        self.assertIn("measure_lyric_coverage", part_signal)
        self.assertTrue(part_signal["measure_lyric_coverage"])
        measure_row = part_signal["measure_lyric_coverage"][0]
        self.assertIn("measure_number", measure_row)
        self.assertIn("voice_parts", measure_row)

    def test_analyze_includes_source_candidates_hints(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        part_signal = score["voice_part_signals"]["parts"][0]
        self.assertIn("source_candidate_hints", part_signal)
        hints = part_signal["source_candidate_hints"]
        self.assertTrue(hints)
        hint = hints[0]
        self.assertIn("target_voice_part_id", hint)
        self.assertIn("ranked_sources", hint)

    def test_parse_score_includes_structured_measure_direction_entries(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1">
      <part-name>Choir</part-name>
    </score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <key><fifths>0</fifths></key>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <direction placement="above">
        <direction-type>
          <words>Choir in Unison</words>
        </direction-type>
        <staff>1</staff>
      </direction>
      <note>
        <pitch><step>C</step><octave>4</octave></pitch>
        <duration>4</duration>
        <type>whole</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            xml_path = Path(tmpdir) / "annotation-test.xml"
            xml_path.write_text(xml, encoding="utf-8")
            score = parse_score(xml_path, verse_number=1)
        annotations = score["voice_part_signals"]["measure_annotations"]
        self.assertTrue(annotations)
        first_part = annotations[0]
        self.assertEqual(first_part.get("part_id"), "P1")
        self.assertTrue(first_part.get("measures"))
        first_measure = first_part["measures"][0]
        self.assertIn("Choir in Unison", first_measure.get("directions", []))
        entries = first_measure.get("direction_entries", [])
        self.assertTrue(entries)
        self.assertEqual(entries[0].get("text"), "Choir in Unison")
        self.assertEqual(entries[0].get("staff"), "1")
        self.assertEqual(entries[0].get("placement"), "above")

    def test_parse_score_includes_measure_chord_density(self) -> None:
        score = parse_score(TEST_XML, verse_number=1)
        density = score["voice_part_signals"]["measure_chord_density"]
        self.assertTrue(density)
        first_part = density[0]
        self.assertIn("part_id", first_part)
        self.assertTrue(first_part.get("measures"))
        first_measure = first_part["measures"][0]
        self.assertIn("measure_number", first_measure)
        self.assertIn("max_simultaneous_notes", first_measure)

    def test_same_voice_chords_mark_part_complex_for_preprocess(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Soprano</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
        <lyric><text>la</text></lyric>
      </note>
      <note>
        <chord/>
        <pitch><step>E</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
        <lyric><text>la</text></lyric>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            xml_path = Path(tmpdir) / "same-voice-chord.xml"
            xml_path.write_text(xml, encoding="utf-8")
            score = parse_score(xml_path, verse_number=1)
        part_signal = score["voice_part_signals"]["parts"][0]
        self.assertTrue(part_signal["multi_voice_part"])
        self.assertTrue(part_signal["has_same_voice_simultaneous_notes"])
        self.assertEqual(part_signal["part_region_indices"]["chord_regions"], [{"start": 1, "end": 1}])

    def test_parse_score_ignores_grace_and_zero_duration_in_voice_part_region_checks(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Voice</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <grace slash="yes"/>
        <pitch><step>C</step><octave>5</octave></pitch>
        <voice>1</voice>
        <type>eighth</type>
        <lyric><text>la</text></lyric>
      </note>
      <note>
        <pitch><step>D</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
        <lyric><text>la</text></lyric>
      </note>
      <note>
        <pitch><step>E</step><octave>5</octave></pitch>
        <duration>0</duration>
        <voice>1</voice>
        <type>eighth</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            xml_path = Path(tmpdir) / "voice-grace-check.xml"
            xml_path.write_text(xml, encoding="utf-8")
            score = parse_score(xml_path, verse_number=1)
        part_signal = score["voice_part_signals"]["parts"][0]
        self.assertFalse(part_signal["multi_voice_part"])
        self.assertEqual(part_signal["part_region_indices"]["chord_regions"], [])

    def test_structural_singability_ignores_non_positive_duration_notes(self) -> None:
        transformed_notes = [
            {
                "offset_beats": 1.0,
                "duration_beats": 1.0,
                "pitch_midi": 62.0,
                "is_rest": False,
                "measure_number": 1,
            },
            {
                "offset_beats": 1.0,
                "duration_beats": 0.0,
                "pitch_midi": 64.0,
                "is_rest": False,
                "measure_number": 1,
            },
        ]
        structural = _validate_structural_singability(transformed_notes)
        self.assertFalse(structural["hard_fail"])
        self.assertEqual(structural["max_simultaneous_notes"], 1)
        self.assertEqual(structural["simultaneous_conflict_count"], 0)
        self.assertEqual(structural["overlap_conflict_count"], 0)

    def test_status_taxonomy_alignment(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        taxonomy = score["voice_part_signals"]["full_score_analysis"]["status_taxonomy"]
        self.assertIn("ready", taxonomy)
        self.assertIn("ready_with_warnings", taxonomy)
        self.assertIn("action_required", taxonomy)
        self.assertIn("error", taxonomy)
        self.assertTrue(validate_voice_part_status("ready_with_warnings"))
        self.assertFalse(validate_voice_part_status("not_a_status"))

    def test_preprocess_normalizes_deprecated_voice_id(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = preprocess_voice_parts(score, part_index=0, voice_id="soprano")
        self.assertEqual(result.get("status"), "ready")
        metadata = result.get("metadata", {})
        self.assertIn("deprecated_inputs", metadata)
        self.assertIn("voice_id", metadata.get("deprecated_inputs", []))

    def test_plan_parser_accepts_copy_all_verses(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "actions": [
                        {"type": "split_voice_part", "split_shared_note_policy": "duplicate_to_all"},
                        {
                            "type": "propagate_lyrics",
                            "verse_number": "1",
                            "copy_all_verses": True,
                            "strategy": "strict_onset",
                            "policy": "fill_missing_only",
                            "source_priority": [
                                {"part_index": 0, "voice_part_id": "soprano"},
                            ],
                            "section_overrides": [
                                {
                                    "start_measure": 1,
                                    "end_measure": 2,
                                    "source": {"part_index": 0, "voice_part_id": "soprano"},
                                    "strategy": "strict_onset",
                                    "policy": "fill_missing_only",
                                }
                            ],
                        },
                    ],
                }
            ]
        }
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertTrue(parsed.get("ok"))
        target = parsed["plan"]["targets"][0]
        action = next(a for a in target["actions"] if a["type"] == "propagate_lyrics")
        self.assertTrue(action["copy_all_verses"])
        self.assertEqual(action["section_overrides"][0]["precedence"], 0)

    def test_plan_parser_rejects_unknown_action(self) -> None:
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "actions": [{"type": "explode_voice_part"}],
                }
            ]
        }
        parsed = parse_voice_part_plan(plan)
        self.assertFalse(parsed.get("ok"))
        self.assertEqual(parsed["error"]["action"], "unknown_plan_action_type")

    def test_plan_parser_rejects_invalid_override_range(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "actions": [
                        {"type": "split_voice_part"},
                        {
                            "type": "propagate_lyrics",
                            "source_priority": [{"part_index": 0, "voice_part_id": "soprano"}],
                            "section_overrides": [
                                {
                                    "start_measure": 5,
                                    "end_measure": 4,
                                    "source": {"part_index": 0, "voice_part_id": "soprano"},
                                }
                            ],
                        },
                    ],
                }
            ]
        }
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertFalse(parsed.get("ok"))
        self.assertEqual(parsed["error"]["action"], "invalid_section_override")

    def test_preprocess_plan_executes_and_propagates(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "actions": [
                        {"type": "split_voice_part"},
                        {
                            "type": "propagate_lyrics",
                            "source_priority": [{"part_index": 0, "voice_part_id": "soprano"}],
                        },
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "ready")
        transformed_notes = result["score"]["parts"][0]["notes"]
        self.assertTrue(any(note.get("lyric") for note in transformed_notes if not note.get("is_rest")))

    def test_preprocess_plan_invalid_payload_action_required(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        result = preprocess_voice_parts(score, plan={"targets": "not-a-list"})
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "invalid_plan_payload")

    def test_plan_parser_accepts_timeline_sections(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                    "verse_number": "1",
                    "copy_all_verses": False,
                }
            ]
        }
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertTrue(parsed.get("ok"))
        target = parsed["plan"]["targets"][0]
        self.assertIn("sections", target)
        self.assertEqual(target["sections"][0]["mode"], "derive")

    def test_plan_parser_rejects_timeline_sections_non_contiguous(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 2,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                }
            ]
        }
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertFalse(parsed.get("ok"))
        self.assertEqual(parsed["error"]["action"], "non_contiguous_sections")

    def test_plan_parser_starts_coverage_at_the_parts_first_bar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            score = _satb_excerpt_score(Path(directory))
        section = {
            "start_measure": 33,
            "end_measure": 34,
            "mode": "derive",
            "lyric_source": {"part_index": 0, "voice_part_id": "voice part 1"},
        }
        plan = {"targets": [{
            "target": {"part_index": 0, "voice_part_id": "voice part 2"},
            "sections": [section],
        }]}
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertTrue(parsed["ok"], parsed)

        section["start_measure"] = 1
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertTrue(parsed["ok"], parsed)

        section["start_measure"] = 34
        parsed = parse_voice_part_plan(plan, score=score)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["error"]["action"], "non_contiguous_sections")
        self.assertIn("at or before measure 33", parsed["error"]["message"])

    def test_preprocess_plan_executes_timeline_sections(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertNotEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertFalse(
            any(f.get("rule") == "lyric_source_without_target_notes" for f in findings)
        )
        metadata = result.get("metadata", {})
        self.assertEqual(metadata.get("plan_mode"), "timeline_sections")

    def test_preflight_guard_requires_all_same_part_sibling_targets(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        max_measure = max(
            int(note.get("measure_number") or 0)
            for note in score["parts"][0]["notes"]
            if int(note.get("measure_number") or 0) > 0
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": max_measure,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(f.get("rule") == "same_part_target_completeness" for f in findings)
        )

    def test_preflight_lint_flags_rest_on_native_target_notes(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "la",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 65.0,
                            "lyric": "la",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 2,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 56.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 2,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {"start_measure": 1, "end_measure": 2, "mode": "rest"},
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(f.get("rule") == "no_rest_when_target_has_native_notes" for f in findings)
        )

    def test_preflight_lint_flags_invented_target_voice_part(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Solo",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "la",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 2"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }

        result = preprocess_voice_parts(score, plan=plan)

        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        finding = next(f for f in findings if f.get("rule") == "invented_target_voice_part")
        self.assertEqual(finding.get("target_voice_part_id"), "voice part 2")
        self.assertEqual(
            finding.get("failing_attributes", {}).get("available_voice_part_ids"),
            ["voice part 1"],
        )

    def test_preflight_lint_flags_same_part_claim_coverage(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 2,
                        },
                    ],
                }
            ]
        }
        # voice part 1 has native singing only in measure 1; measure 2 singing is in sibling line.
        # A rest at measure 2 should not hit rule 2, but should fail group claim coverage.
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        },
                        {"start_measure": 2, "end_measure": 2, "mode": "rest"},
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(f.get("rule") == "same_clef_claim_coverage" for f in findings)
        )

    def test_preflight_lint_hidden_default_lane_does_not_satisfy_claim_coverage(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Men",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 2,
                        },
                    ],
                }
            ]
        }
        analysis = _analyze_part_voice_parts(score["parts"][0], 0)
        voice_parts = analysis.get("voice_parts") or []
        visible_id = next(
            vp["voice_part_id"]
            for vp in voice_parts
            if str(vp.get("source_voice_id") or "") != "_default"
        )
        hidden_id = next(
            vp["voice_part_id"]
            for vp in voice_parts
            if str(vp.get("source_voice_id") or "") == "_default"
        )
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": visible_id},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": visible_id},
                        },
                        {"start_measure": 2, "end_measure": 2, "mode": "rest"},
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": hidden_id},
                    "sections": [
                        {"start_measure": 1, "end_measure": 1, "mode": "rest"},
                        {
                            "start_measure": 2,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": hidden_id},
                        }
                    ],
                },
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(any(f.get("rule") == "same_clef_claim_coverage" for f in findings))

    def test_single_default_lane_satisfies_claim_coverage(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Solo",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 65.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 2,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }

        result = preprocess_voice_parts(score, plan=plan)

        self.assertNotEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertFalse(any(f.get("rule") == "same_clef_claim_coverage" for f in findings))

    def test_single_default_lane_preprocess_appends_visible_derived_part(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Solo",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }

        result = preprocess_voice_parts(score, plan=plan)

        self.assertEqual(result.get("status"), "ready")
        self.assertFalse(result.get("hidden_default_lane"))
        self.assertEqual(len(result["score"]["parts"]), 2)
        self.assertEqual(result["appended_part_ref"].get("part_index"), 1)

    def test_default_lane_with_siblings_is_not_materialized_as_visible_part(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Women",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        transformed_part = {
            **score["parts"][0],
            "part_name": "voice part 2",
            "notes": [score["parts"][0]["notes"][1]],
        }

        result = _finalize_transform_result(
            score,
            part_index=0,
            target_voice_part_id="voice part 2",
            source_voice_part_id="voice part 2",
            source_part_index=0,
            transformed_part=transformed_part,
            propagated=False,
            status="ready",
            validation={},
            target_source_voice_id="_default",
        )

        self.assertTrue(result.get("hidden_default_lane"))
        appended_ref = result.get("appended_part_ref") or {}
        self.assertFalse(appended_ref)
        self.assertEqual(len(result.get("score", {}).get("parts", [])), 1)

    def test_hidden_default_lane_ignores_stale_cached_musicxml_artifact(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Women",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        transformed_part = {
            **score["parts"][0],
            "part_name": "voice part 2",
            "notes": [score["parts"][0]["notes"][1]],
        }
        transform_payload = {
            "part_index": 0,
            "target_voice_part_id": "voice part 2",
            "source_voice_part_id": "voice part 2",
            "source_part_index": 0,
            "propagated": False,
            "notes": transformed_part["notes"],
        }
        transform_hash = voice_parts_module.hashlib.sha256(
            voice_parts_module.json.dumps(
                transform_payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        artifact_key = f"{voice_parts_module._compute_score_fingerprint(score)}:{transform_hash}"
        stale_path = Path(tempfile.gettempdir()) / "stale-hidden-derived.xml"
        stale_path.write_text("<score-partwise/>", encoding="utf-8")
        voice_parts_module._TRANSFORM_ARTIFACT_INDEX[artifact_key] = {
            "transform_id": "stale",
            "transform_hash": transform_hash,
            "score_fingerprint": voice_parts_module._compute_score_fingerprint(score),
            "appended_part_ref": {"part_id": "STALE", "part_index": 99},
            "modified_musicxml_path": str(stale_path),
        }
        try:
            result = _finalize_transform_result(
                score,
                part_index=0,
                target_voice_part_id="voice part 2",
                source_voice_part_id="voice part 2",
                source_part_index=0,
                transformed_part=transformed_part,
                propagated=False,
                status="ready",
                validation={},
                target_source_voice_id="_default",
            )
        finally:
            voice_parts_module._TRANSFORM_ARTIFACT_INDEX.pop(artifact_key, None)

        self.assertTrue(result.get("hidden_default_lane"))
        self.assertIsNone(result.get("modified_musicxml_path"))
        self.assertFalse(result.get("reused_transform"))
        self.assertEqual(len(result.get("score", {}).get("parts", [])), 1)

    def test_finalize_result_scrubs_hidden_derived_part_from_returned_score(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Women",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "",
                            "measure_number": 1,
                        },
                    ],
                },
                {
                    "part_id": "P_HIDDEN",
                    "part_name": "voice part 2 (Derived)",
                    "notes": [],
                },
            ]
        }
        transformed_part = {
            **score["parts"][0],
            "part_name": "voice part 1",
            "notes": [score["parts"][0]["notes"][0]],
        }

        result = _finalize_transform_result(
            score,
            part_index=0,
            target_voice_part_id="voice part 1",
            source_voice_part_id="voice part 1",
            source_part_index=0,
            transformed_part=transformed_part,
            propagated=False,
            status="ready",
            validation={},
            target_source_voice_id="1",
        )

        part_names = [
            str(part.get("part_name") or "")
            for part in result.get("score", {}).get("parts", [])
        ]
        self.assertNotIn("voice part 2 (Derived)", part_names)

    def test_preflight_lint_flags_underclaimed_same_part_chord_source(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Men",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 72.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "voice part 1"},
                        }
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 2"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "voice part 2"},
                        }
                    ],
                },
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        finding = next(
            f
            for f in findings
            if f.get("rule") == "same_part_chord_source_underclaimed_by_visible_targets"
        )
        self.assertEqual(finding["missing_ranges"], [{"start": 1, "end": 1}])

    def test_preflight_lint_flags_weak_lyric_source_with_better_alternative(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "be",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "+",
                            "syllabic": None,
                            "lyric_is_extended": True,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "+",
                            "syllabic": None,
                            "lyric_is_extended": True,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "+",
                            "syllabic": None,
                            "lyric_is_extended": True,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "God",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "the",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "Fa",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "ther",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                            "lyric_source": {"part_index": 0, "voice_part_id": "soprano"},
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        finding = next(
            (f for f in findings if f.get("rule") == "weak_lyric_source_with_better_alternative"),
            None,
        )
        self.assertIsNotNone(finding)
        self.assertEqual(
            finding.get("suggested_lyric_source", {}).get("voice_part_id"),
            "alto",
        )

    def test_preflight_lint_flags_cross_staff_lyric_source_with_stronger_local_alternative(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Choir A",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "pitch_hz": 261.6,
                            "pitch_step": "C",
                            "pitch_alter": 0,
                            "pitch_octave": 4,
                            "lyric": "local",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 61.0,
                            "pitch_hz": 277.2,
                            "pitch_step": "C",
                            "pitch_alter": 1,
                            "pitch_octave": 4,
                            "lyric": "words",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "pitch_hz": 293.7,
                            "pitch_step": "D",
                            "pitch_alter": 0,
                            "pitch_octave": 4,
                            "lyric": "stay",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 63.0,
                            "pitch_hz": 311.1,
                            "pitch_step": "D",
                            "pitch_alter": 1,
                            "pitch_octave": 4,
                            "lyric": "here",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        }
                    ],
                },
                {
                    "part_id": "P2",
                    "part_name": "Choir B",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 65.0,
                            "pitch_hz": 349.2,
                            "pitch_step": "F",
                            "pitch_alter": 0,
                            "pitch_octave": 4,
                            "lyric": "cross",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 66.0,
                            "pitch_hz": 370.0,
                            "pitch_step": "F",
                            "pitch_alter": 1,
                            "pitch_octave": 4,
                            "lyric": "+",
                            "syllabic": None,
                            "lyric_is_extended": True,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "pitch_hz": 392.0,
                            "pitch_step": "G",
                            "pitch_alter": 0,
                            "pitch_octave": 4,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 68.0,
                            "pitch_hz": 415.3,
                            "pitch_step": "G",
                            "pitch_alter": 1,
                            "pitch_octave": 4,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "tie_type": None,
                            "voice": "1",
                            "staff": "1",
                            "chord_group_id": None,
                            "lyric_line_index": "1",
                            "measure_number": 1,
                        }
                    ],
                },
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "voice part 1"},
                            "lyric_source": {"part_index": 1, "voice_part_id": "voice part 1"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(
                f.get("rule") == "cross_staff_lyric_source_with_stronger_local_alternative"
                for f in findings
            )
        )

    def test_preflight_lint_flags_cross_staff_weak_lyric_source_with_better_alternative(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Target",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                    ],
                },
                {
                    "part_id": "P2",
                    "part_name": "Donor",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "full",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "word",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "lyric",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 67.0,
                            "lyric": "line",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "cross",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "+",
                            "syllabic": None,
                            "lyric_is_extended": True,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 2.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 3.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                    ],
                },
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "voice part 1"},
                            "lyric_source": {"part_index": 1, "voice_part_id": "voice part 2"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "replace_all",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        finding = next(
            (
                f
                for f in findings
                if f.get("rule") == "cross_staff_weak_lyric_source_with_better_alternative"
            ),
            None,
        )
        self.assertIsNotNone(finding)
        self.assertEqual(
            finding.get("suggested_lyric_source", {}).get("voice_part_id"),
            "voice part 1",
        )

    def test_preflight_lint_flags_lyric_source_without_target_notes(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 2,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": "src",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "alto"},
                            "lyric_strategy": "overlap_best_match",
                            "lyric_policy": "fill_missing_only",
                        },
                        {
                            "start_measure": 2,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "soprano"},
                        },
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 2,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "alto"},
                        }
                    ],
                },
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(f.get("rule") == "lyric_source_without_target_notes" for f in findings)
        )

    def test_preflight_lint_flags_melody_source_without_lyric_source(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Solo",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": "src",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {
                                "part_index": 0,
                                "voice_part_id": "voice part 1",
                            },
                        }
                    ],
                }
            ]
        }

        result = preprocess_voice_parts(score, plan=plan)

        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertTrue(
            any(
                f.get("rule") == "melody_source_requires_lyric_source"
                for f in findings
            )
        )

    def test_preflight_allows_lyric_only_when_target_notes_exist(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": "src",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "alto"},
                            "lyric_strategy": "overlap_best_match",
                            "lyric_policy": "fill_missing_only",
                        },
                    ],
                },
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "melody_source": {"part_index": 0, "voice_part_id": "alto"},
                            "lyric_source": {"part_index": 0, "voice_part_id": "alto"},
                        }
                    ],
                },
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertNotEqual(result.get("action"), "plan_lint_failed")
        findings = result.get("lint_findings") or []
        self.assertFalse(
            any(f.get("rule") == "lyric_source_without_target_notes" for f in findings)
        )

    def test_section_results_include_dropped_source_lyrics_diagnostics(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Lead",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": "God",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": None,
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "be",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": None,
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 2"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "voice part 1"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "fill_missing_only",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertIn(result.get("status"), {"ready", "ready_with_warnings"})
        section_results = (result.get("metadata") or {}).get("section_results") or []
        self.assertTrue(section_results)
        first = section_results[0]
        self.assertEqual(first.get("source_lyric_candidates_count"), 2)
        self.assertEqual(first.get("mapped_source_lyrics_count"), 1)
        self.assertEqual(first.get("dropped_source_lyrics_count"), 1)
        dropped = first.get("dropped_source_lyrics") or []
        self.assertTrue(any(item.get("lyric") == "be" for item in dropped))

    def test_section_results_include_zero_dropped_when_fully_mapped(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Lead",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 60.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": "God",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": None,
                            "measure_number": 1,
                        },
                    ],
                }
            ]
        }
        plan = {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 2"},
                    "sections": [
                        {
                            "start_measure": 1,
                            "end_measure": 1,
                            "mode": "derive",
                            "lyric_source": {"part_index": 0, "voice_part_id": "voice part 1"},
                            "lyric_strategy": "strict_onset",
                            "lyric_policy": "fill_missing_only",
                        }
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(score, plan=plan)
        self.assertIn(result.get("status"), {"ready", "ready_with_warnings"})
        section_results = (result.get("metadata") or {}).get("section_results") or []
        self.assertTrue(section_results)
        first = section_results[0]
        self.assertEqual(first.get("source_lyric_candidates_count"), 1)
        self.assertEqual(first.get("mapped_source_lyrics_count"), 1)
        self.assertEqual(first.get("dropped_source_lyrics_count"), 0)
        self.assertEqual(first.get("dropped_source_lyrics"), [])


class VoicePartPropagationStrategyTests(unittest.TestCase):
    def _note(
        self,
        *,
        offset: float,
        duration: float,
        pitch: float,
        voice: str,
        measure: int,
        lyric: str | None = None,
        is_rest: bool = False,
    ) -> dict:
        return {
            "offset_beats": offset,
            "duration_beats": duration,
            "pitch_midi": pitch,
            "lyric": lyric,
            "syllabic": "single" if lyric else None,
            "lyric_is_extended": False,
            "is_rest": is_rest,
            "voice": voice,
            "measure_number": measure,
        }

    def test_split_shared_note_policy_assign_primary_only(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        self._note(offset=0.0, duration=1.0, pitch=60.0, voice="1", measure=1, lyric="A"),
                        self._note(offset=0.0, duration=1.0, pitch=60.0, voice="2", measure=1),
                        self._note(offset=1.0, duration=1.0, pitch=65.0, voice="1", measure=1, lyric="B"),
                        self._note(offset=1.0, duration=1.0, pitch=55.0, voice="2", measure=1),
                    ],
                }
            ]
        }
        duplicate_result = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            split_shared_note_policy="duplicate_to_all",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )
        primary_only_result = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            split_shared_note_policy="assign_primary_only",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )
        duplicate_notes = [n for n in duplicate_result["score"]["parts"][0]["notes"] if not n.get("is_rest")]
        primary_notes = [n for n in primary_only_result["score"]["parts"][0]["notes"] if not n.get("is_rest")]
        self.assertGreater(len(duplicate_notes), len(primary_notes))

    def test_deterministic_split_output(self) -> None:
        score = parse_score(TEST_XML, part_index=0, verse_number=1)
        first = preprocess_voice_parts(score, part_index=0, voice_part_id="soprano")
        second = preprocess_voice_parts(score, part_index=0, voice_part_id="soprano")
        first_offsets = [n["offset_beats"] for n in first["score"]["parts"][0]["notes"]]
        second_offsets = [n["offset_beats"] for n in second["score"]["parts"][0]["notes"]]
        self.assertEqual(first_offsets, second_offsets)

    def test_overlap_best_match_tie_break(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        self._note(offset=0.0, duration=1.0, pitch=62.0, voice="1", measure=1, lyric="A"),
                        self._note(offset=0.25, duration=1.0, pitch=63.0, voice="1", measure=1, lyric="B"),
                        self._note(offset=0.5, duration=1.0, pitch=57.0, voice="2", measure=1),
                    ],
                }
            ]
        }
        result = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
            propagation_strategy="overlap_best_match",
        )
        notes = [n for n in result["score"]["parts"][0]["notes"] if not n.get("is_rest")]
        self.assertEqual(notes[0].get("lyric"), "B")

    def test_syllable_flow_phrase_boundary(self) -> None:
        original = os.environ.get("VOICE_PART_SYLLABLE_FLOW_ENABLED")
        os.environ["VOICE_PART_SYLLABLE_FLOW_ENABLED"] = "1"
        try:
            score = {
                "parts": [
                    {
                        "part_id": "P1",
                        "part_name": "SOPRANO ALTO",
                        "notes": [
                            self._note(offset=0.0, duration=1.0, pitch=64.0, voice="1", measure=1, lyric="I"),
                            self._note(offset=1.0, duration=1.0, pitch=64.0, voice="1", measure=1, lyric="sing"),
                            self._note(offset=4.0, duration=1.0, pitch=64.0, voice="1", measure=2, lyric="now"),
                            self._note(offset=0.0, duration=1.0, pitch=55.0, voice="2", measure=1),
                            self._note(offset=1.0, duration=1.0, pitch=55.0, voice="2", measure=1),
                            self._note(offset=4.0, duration=1.0, pitch=55.0, voice="2", measure=2),
                        ],
                    }
                ]
            }
            result = preprocess_voice_parts(
                score,
                part_index=0,
                voice_part_id="alto",
                allow_lyric_propagation=True,
                source_part_index=0,
                source_voice_part_id="soprano",
                propagation_strategy="syllable_flow",
            )
            notes = [n for n in result["score"]["parts"][0]["notes"] if not n.get("is_rest")]
            self.assertEqual([n.get("lyric") for n in notes], ["I", "sing", "now"])
        finally:
            if original is None:
                os.environ.pop("VOICE_PART_SYLLABLE_FLOW_ENABLED", None)
            else:
                os.environ["VOICE_PART_SYLLABLE_FLOW_ENABLED"] = original

    def test_verse_number_and_copy_all_verses(self) -> None:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        self._note(offset=0.0, duration=1.0, pitch=64.0, voice="1", measure=1, lyric="1.Hal"),
                        self._note(offset=1.0, duration=1.0, pitch=64.0, voice="1", measure=1, lyric="2.le"),
                        self._note(offset=0.0, duration=1.0, pitch=55.0, voice="2", measure=1),
                        self._note(offset=1.0, duration=1.0, pitch=55.0, voice="2", measure=1),
                    ],
                }
            ]
        }
        verse1_only = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
            verse_number="1",
            copy_all_verses=False,
        )
        copy_all = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
            verse_number="1",
            copy_all_verses=True,
        )
        copy_all_lyrics = [
            n.get("lyric")
            for n in copy_all["score"]["parts"][0]["notes"]
            if not n.get("is_rest")
        ]
        self.assertEqual(verse1_only.get("status"), "action_required")
        self.assertEqual(verse1_only.get("action"), "validation_failed_needs_review")
        self.assertEqual(copy_all_lyrics, ["1.Hal", "2.le"])

    def test_validation_failed_review_result_preserves_finalized_score_payload(self) -> None:
        finalized_payload = {
            "status": "ready",
            "score": {"title": "Derived", "source_musicxml_path": "/tmp/derived.xml"},
            "modified_musicxml_path": "/tmp/derived.xml",
            "part_index": 0,
        }
        result = _reviewable_action_required_from_finalized(
            finalized_payload,
            action="validation_failed_needs_review",
            message="Lyric propagation did not meet minimum coverage.",
            validation={"missing_lyric_sung_note_count": 4},
        )
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "validation_failed_needs_review")
        self.assertEqual(result.get("score"), finalized_payload["score"])
        self.assertEqual(result.get("modified_musicxml_path"), "/tmp/derived.xml")

    def test_note_the_score_prints_no_word_for_is_reported_not_missing(self) -> None:
        notes = []
        for idx in range(10):
            notes.append(
                self._note(
                    offset=float(idx),
                    duration=1.0,
                    pitch=64.0,
                    voice="1",
                    measure=1 + (idx // 4),
                    lyric=f"A{idx}" if idx < 9 else None,
                )
            )
            notes.append(
                self._note(
                    offset=float(idx),
                    duration=1.0,
                    pitch=55.0,
                    voice="2",
                    measure=1 + (idx // 4),
                )
            )
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": notes,
                }
            ]
        }
        result = preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )
        # The soprano prints no word on its last note, so the alto's last note
        # can't get one: it is reported, not counted as a copying miss.
        self.assertEqual(result.get("status"), "ready")
        self.assertEqual(result.get("warnings") or [], [])
        self.assertEqual(result["validation"]["lyric_coverage_ratio"], 1.0)
        self.assertEqual(result["validation"]["missing_lyric_sung_note_count"], 0)
        self.assertEqual(result["validation"]["no_printed_words_note_count"], 1)
        self.assertEqual(result["validation"]["no_printed_words_ranges"], [{"start": 3, "end": 3}])
        self.assertEqual(result["validation"]["lyric_exempt_note_count"], 0)


class VoicePartRepairLoopTests(unittest.TestCase):
    def _make_score(self, *, target_offset: float, tenor_word: bool = False) -> dict:
        score = {
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "SOPRANO ALTO",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "A",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": target_offset,
                            "duration_beats": 1.0,
                            "pitch_midi": 55.0,
                            "lyric": None,
                            "syllabic": None,
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "2",
                            "measure_number": 1 if target_offset < 4 else 4,
                        },
                    ],
                }
            ]
        }
        if tenor_word:
            score["parts"].append(
                {
                    "part_id": "P2",
                    "part_name": "TENOR",
                    "notes": [
                        {
                            "offset_beats": target_offset,
                            "duration_beats": 1.0,
                            "pitch_midi": 50.0,
                            "lyric": "B",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1 if target_offset < 4 else 4,
                        }
                    ],
                }
            )
        return score

    def test_repair_loop_retry_success(self) -> None:
        original = os.environ.get("VOICE_PART_REPAIR_LOOP_ENABLED")
        os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = "1"
        try:
            score = self._make_score(target_offset=0.5)
            plan = {
                "targets": [
                    {
                        "target": {"part_index": 0, "voice_part_id": "alto"},
                        "actions": [
                            {"type": "split_voice_part"},
                            {
                                "type": "propagate_lyrics",
                                "strategy": "strict_onset",
                                "source_priority": [
                                    {"part_index": 0, "voice_part_id": "soprano"}
                                ],
                            },
                        ],
                    }
                ]
            }
            result = preprocess_voice_parts(score, plan=plan)
            self.assertEqual(result.get("status"), "ready")
            repair_loop = result.get("metadata", {}).get("repair_loop", {})
            self.assertTrue(repair_loop.get("attempted"))
            self.assertEqual(repair_loop.get("attempt_count"), 1)
        finally:
            if original is None:
                os.environ.pop("VOICE_PART_REPAIR_LOOP_ENABLED", None)
            else:
                os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = original

    def test_no_repair_where_the_score_prints_no_words(self) -> None:
        original = os.environ.get("VOICE_PART_REPAIR_LOOP_ENABLED")
        os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = "1"
        try:
            # Nothing in the score prints a word at beat 10, so no repair can add one.
            score = self._make_score(target_offset=10.0)
            result = preprocess_voice_parts(score, plan=self._alto_from_soprano_plan())
            self.assertEqual(result.get("status"), "ready", result)
            self.assertFalse((result.get("metadata", {}).get("repair_loop") or {}).get("attempted"))
            self.assertEqual(
                result["validation"]["no_printed_words_ranges"], [{"start": 4, "end": 4}]
            )
        finally:
            if original is None:
                os.environ.pop("VOICE_PART_REPAIR_LOOP_ENABLED", None)
            else:
                os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = original

    def _alto_from_soprano_plan(self) -> dict:
        return {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "alto"},
                    "actions": [
                        {"type": "split_voice_part"},
                        {
                            "type": "propagate_lyrics",
                            "strategy": "strict_onset",
                            "source_priority": [
                                {"part_index": 0, "voice_part_id": "soprano"}
                            ],
                        },
                    ],
                }
            ]
        }

    def test_repair_loop_escalation_after_retries(self) -> None:
        original = os.environ.get("VOICE_PART_REPAIR_LOOP_ENABLED")
        os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = "1"
        try:
            # The tenor prints a word at the alto's beat, but the plan copies from
            # the soprano: a genuine copying miss that no repair here can fix.
            score = self._make_score(target_offset=10.0, tenor_word=True)
            result = preprocess_voice_parts(score, plan=self._alto_from_soprano_plan())
            self.assertEqual(result.get("status"), "action_required")
            self.assertEqual(result.get("action"), "validation_failed_needs_review")
            repair_loop = result.get("repair_loop", {})
            self.assertTrue(repair_loop.get("attempted"))
            self.assertTrue(repair_loop.get("escalated"))
        finally:
            if original is None:
                os.environ.pop("VOICE_PART_REPAIR_LOOP_ENABLED", None)
            else:
                os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = original


class VoicePartMaterializeAndPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._output_dir = ROOT_DIR / "tests/output/voice_parts_materialize"
        cls._output_dir.mkdir(parents=True, exist_ok=True)
        cls._score_copy = cls._output_dir / TEST_XML.name
        shutil.copyfile(TEST_XML, cls._score_copy)

    def _run_alto_preprocess(self):
        score = parse_score(self._score_copy, part_index=0, verse_number=1)
        return preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )

    def test_materialize_append_modified_musicxml(self) -> None:
        result = self._run_alto_preprocess()
        self.assertIn(result.get("status"), {"ready", "ready_with_warnings"})
        modified_path = result.get("modified_musicxml_path")
        self.assertIsInstance(modified_path, str)
        self.assertTrue(Path(modified_path).exists())
        part_ref = result.get("appended_part_ref", {})
        self.assertTrue(str(part_ref.get("part_id", "")).startswith("P_DERIVED_"))
        root = ET.parse(modified_path).getroot()
        part_id = part_ref["part_id"]
        score_part_nodes = root.findall(f".//score-part[@id='{part_id}']")
        part_nodes = root.findall(f".//part[@id='{part_id}']")
        self.assertTrue(score_part_nodes)
        self.assertTrue(part_nodes)
        self.assertGreaterEqual(int(result["part_index"]), 1)

    def test_derived_part_keeps_the_clef_of_the_staff_it_was_taken_from(self) -> None:
        fixture = ROOT_DIR / "tests/fixtures/split/satb_two_bars.xml"
        clefs = {}
        for part_index in (0, 1):
            with tempfile.TemporaryDirectory() as temp_dir:
                source_path = Path(temp_dir) / fixture.name
                shutil.copyfile(fixture, source_path)
                result = preprocess_voice_parts(
                    parse_score(source_path, verse_number=1),
                    part_index=part_index,
                    voice_part_id="voice part 2",
                    allow_lyric_propagation=True,
                    source_part_index=0,
                    source_voice_part_id="voice part 1",
                )
                self.assertEqual(result.get("status"), "ready", result)
                root = ET.parse(result["modified_musicxml_path"]).getroot()
                part_id = result["appended_part_ref"]["part_id"]
                derived = root.find(f"part[@id='{part_id}']")
                clefs[part_index] = [
                    (clef.findtext("sign"), clef.findtext("line"), clef.get("number"))
                    for clef in derived.iter("clef")
                ]
                self.assertEqual([s.text for s in derived.iter("staves")], ["1"])

        # Staff 1 (soprano/alto) is treble; staff 2 (tenor/bass) is bass.
        self.assertEqual(clefs[0], [("G", "2", None)])
        self.assertEqual(clefs[1], [("F", "4", None)])

    def test_missing_source_musicxml_returns_error_without_score(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / TEST_XML.name
            shutil.copyfile(TEST_XML, source_path)
            score = parse_score(source_path, part_index=0, verse_number=1)
            # As on a worker whose disk lacks the file another instance parsed.
            source_path.unlink()
            result = preprocess_voice_parts(
                score,
                part_index=0,
                voice_part_id="alto",
                allow_lyric_propagation=True,
                source_part_index=0,
                source_voice_part_id="soprano",
            )

        self.assertEqual(result.get("status"), "error", result)
        self.assertEqual(result.get("action"), "musicxml_append_failed")
        self.assertIn("does not exist", result.get("message", ""))
        self.assertNotIn("score", result)
        self.assertNotIn("modified_musicxml_path", result)

    def test_missing_source_musicxml_returns_error_for_plan_request(self) -> None:
        notes = "".join(
            f'<measure number="{number}">'
            + (
                "<attributes><divisions>1</divisions><key><fifths>0</fifths></key>"
                "<time><beats>4</beats><beat-type>4</beat-type></time>"
                "<clef><sign>G</sign><line>2</line></clef></attributes>"
                if number == 1
                else ""
            )
            + "<note><pitch><step>E</step><octave>5</octave></pitch><duration>4</duration>"
            "<voice>1</voice><type>whole</type>"
            '<lyric number="1"><syllabic>single</syllabic><text>la</text></lyric></note>'
            "<note><chord/><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration>"
            "<voice>1</voice><type>whole</type></note>"
            "</measure>"
            for number in (1, 2)
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1">'
            '<part-list><score-part id="P1"><part-name>Women</part-name></score-part></part-list>'
            f'<part id="P1">{notes}</part></score-partwise>'
        )

        def lane(rank_index):
            source = {"part_id": "Women", "voice_part_id": "voice part 1"}
            return {
                "source": source,
                "output": {"mode": "append_new_derived_lane"},
                "split_coverage": "complete",
                "sections": [
                    {
                        "start_measure": 1,
                        "end_measure": 2,
                        "mode": "derive",
                        "decision_type": "SPLIT_CHORDS_SELECT_NOTES",
                        "method": "ranked",
                        "rank_index": rank_index,
                        "rank_fallback": "greedy",
                        "melody_source": source,
                        "lyric_source": source,
                        "lyric_strategy": "strict_onset",
                        "lyric_policy": "replace_all",
                    }
                ],
            }

        plan = {"targets": [lane(0), lane(1)]}
        # Separate folders: a derived file left next to the control's source
        # would be reused instead of written.
        with tempfile.TemporaryDirectory() as present_dir, tempfile.TemporaryDirectory() as missing_dir:
            present_path = Path(present_dir) / "chords.xml"
            present_path.write_text(xml, encoding="utf-8")
            present = preprocess_voice_parts(
                score=parse_score(present_path, verse_number=1), request={"plan": plan}
            )
            missing_path = Path(missing_dir) / "chords.xml"
            missing_path.write_text(xml, encoding="utf-8")
            score = parse_score(missing_path, verse_number=1)
            missing_path.unlink()
            missing = preprocess_voice_parts(score=score, request={"plan": plan})

        self.assertEqual(present.get("status"), "ready", present)
        self.assertEqual(missing.get("status"), "error", missing)
        self.assertEqual(missing.get("action"), "musicxml_append_failed")
        self.assertNotIn("score", missing)

    def test_materialize_preserves_syllabic_lyric_grouping(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list><score-part id="P1"><part-name>Solo</part-name></score-part></part-list>
  <part id="P1"><measure number="1">
    <attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><voice>1</voice><type>quarter</type><lyric number="1" name="Verse 1"><syllabic>begin</syllabic><text>ho</text></lyric></note>
    <note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><voice>1</voice><type>quarter</type><lyric number="1" name="Verse 1"><syllabic>end</syllabic><text>ly</text></lyric></note>
  </measure></part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "syllabic-source.xml"
            source_path.write_text(xml, encoding="utf-8")
            score = parse_score(source_path, verse_number=1)
            result = _finalize_transform_result(
                score,
                part_index=0,
                target_voice_part_id="voice part 1",
                source_voice_part_id="voice part 1",
                source_part_index=0,
                transformed_part={**score["parts"][0]},
                propagated=False,
                status="ready",
                validation={},
                source_musicxml_path=str(source_path),
                target_source_voice_id="1",
                allow_reuse=False,
            )
            reparsed = parse_score(result["modified_musicxml_path"], verse_number=1)

        derived_part = next(
            part for part in reparsed["parts"] if "(Derived)" in str(part.get("part_name"))
        )
        lyric_notes = [note for note in derived_part["notes"] if note.get("lyric")]
        self.assertEqual(
            [(note.get("lyric"), note.get("syllabic")) for note in lyric_notes],
            [("ho", "begin"), ("ly", "end")],
        )
        self.assertTrue(all(note.get("lyric_name") == "Verse 1" for note in lyric_notes))

    def test_materialize_preserves_dotted_note_notation(self) -> None:
        source_path = self._output_dir / "dotted-source.xml"
        source_path.write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Solo</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>2</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>5</octave></pitch>
        <duration>3</duration>
        <voice>1</voice>
        <type>quarter</type>
        <dot/>
        <lyric><text>Dot</text></lyric>
      </note>
      <note>
        <pitch><step>D</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>eighth</type>
      </note>
    </measure>
    <measure number="2">
      <note>
        <pitch><step>E</step><octave>5</octave></pitch>
        <duration>6</duration>
        <voice>1</voice>
        <type>half</type>
        <dot/>
        <lyric><text>Long</text></lyric>
      </note>
    </measure>
  </part>
</score-partwise>
""",
            encoding="utf-8",
        )
        score = parse_score(source_path, part_index=0, verse_number=1)
        transformed_part = {
            **score["parts"][0],
            "notes": [
                note
                for note in score["parts"][0]["notes"]
                if not note.get("is_rest") and note.get("lyric")
            ],
        }

        result = _finalize_transform_result(
            score,
            part_index=0,
            target_voice_part_id="voice part 1",
            source_voice_part_id="voice part 1",
            source_part_index=0,
            transformed_part=transformed_part,
            propagated=False,
            status="ready",
            validation={},
            source_musicxml_path=str(source_path),
            target_source_voice_id="1",
            allow_reuse=False,
        )

        modified_path = result.get("modified_musicxml_path")
        self.assertIsInstance(modified_path, str)
        root = ET.parse(str(modified_path)).getroot()
        part_id = result["appended_part_ref"]["part_id"]
        derived_part = root.find(f"./part[@id='{part_id}']")
        self.assertIsNotNone(derived_part)
        measure_1_note = derived_part.find("./measure[@number='1']/note")
        measure_2_note = derived_part.find("./measure[@number='2']/note")
        self.assertIsNotNone(measure_1_note)
        self.assertIsNotNone(measure_2_note)
        self.assertEqual(measure_1_note.findtext("type"), "quarter")
        self.assertIsNotNone(measure_1_note.find("dot"))
        self.assertEqual(measure_2_note.findtext("type"), "half")
        self.assertIsNotNone(measure_2_note.find("dot"))

    def test_materialize_uses_raw_source_part_after_staff_expansion(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Piano</part-name></score-part>
    <score-part id="P2"><part-name>Other</part-name></score-part>
  </part-list>
  <part id="P1"><measure number="1"><attributes><divisions>1</divisions><staves>2</staves><time><beats>4</beats><beat-type>4</beat-type></time><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes><note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><staff>1</staff></note><backup><duration>1</duration></backup><note><pitch><step>C</step><octave>3</octave></pitch><duration>1</duration><type>quarter</type><staff>2</staff><lyric><text>low</text></lyric></note></measure></part>
  <part id="P2"><measure number="1"><attributes><divisions>7</divisions><time><beats>3</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes><note><pitch><step>D</step><octave>4</octave></pitch><duration>7</duration><type>quarter</type></note></measure></part>
</score-partwise>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "staff-expanded-reference.xml"
            source_path.write_text(xml, encoding="utf-8")
            score = parse_score(source_path, verse_number=1)
            self.assertEqual(score["parts"][1]["part_id"], "P1-Staff2")
            transformed_part = {
                **score["parts"][1],
                "_source_part_index": 1,
                "_source_part_id": "P1-Staff2",
                "_source_part_name": "Piano",
            }
            result = _finalize_transform_result(
                score,
                part_index=1,
                target_voice_part_id="voice part 1",
                source_voice_part_id="voice part 1",
                source_part_index=1,
                transformed_part=transformed_part,
                propagated=False,
                status="ready",
                validation={},
                source_musicxml_path=str(source_path),
                target_source_voice_id="1",
                allow_reuse=False,
            )
            root = ET.parse(result["modified_musicxml_path"]).getroot()

        derived_id = result["appended_part_ref"]["part_id"]
        attributes = root.find(f"./part[@id='{derived_id}']/measure/attributes")
        self.assertIsNotNone(attributes)
        self.assertEqual(attributes.findtext("divisions"), "1")
        self.assertEqual(attributes.findtext("time/beats"), "4")

    def test_golden_musicxml_deterministic_appended_id(self) -> None:
        first = self._run_alto_preprocess()
        second = self._run_alto_preprocess()
        self.assertEqual(first["transform_id"], second["transform_id"])
        self.assertEqual(
            first["appended_part_ref"]["part_id"],
            second["appended_part_ref"]["part_id"],
        )
        first_path = Path(first["modified_musicxml_path"])
        second_path = Path(second["modified_musicxml_path"])
        self.assertEqual(first_path, second_path)
        self.assertEqual(first["transform_hash"], second["transform_hash"])

    def test_fingerprint_idempotent_reuse(self) -> None:
        first = self._run_alto_preprocess()
        second = self._run_alto_preprocess()
        self.assertEqual(first["score_fingerprint"], second["score_fingerprint"])
        self.assertEqual(first["transform_hash"], second["transform_hash"])
        self.assertTrue(bool(second.get("reused_transform")))

    def test_e2e_idempotent_reuse(self) -> None:
        first = self._run_alto_preprocess()
        second = self._run_alto_preprocess()
        self.assertEqual(first["transform_id"], second["transform_id"])
        self.assertTrue(bool(second.get("reused_transform")))

    def test_materialization_does_not_reuse_another_source_directory(self) -> None:
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first_source = Path(first_dir) / TEST_XML.name
            second_source = Path(second_dir) / TEST_XML.name
            shutil.copyfile(TEST_XML, first_source)
            shutil.copyfile(TEST_XML, second_source)

            first = preprocess_voice_parts(
                parse_score(first_source, part_index=0, verse_number=1),
                part_index=0,
                voice_part_id="alto",
                allow_lyric_propagation=True,
                source_part_index=0,
                source_voice_part_id="soprano",
            )
            second = preprocess_voice_parts(
                parse_score(second_source, part_index=0, verse_number=1),
                part_index=0,
                voice_part_id="alto",
                allow_lyric_propagation=True,
                source_part_index=0,
                source_voice_part_id="soprano",
            )

        self.assertFalse(bool(first.get("reused_transform")))
        self.assertFalse(bool(second.get("reused_transform")))
        self.assertNotEqual(first["modified_musicxml_path"], second["modified_musicxml_path"])

    def test_concurrency_lock_best_effort(self) -> None:
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(2)

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                results.append(self._run_alto_preprocess())
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=20.0)
        t2.join(timeout=20.0)
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["transform_id"], results[1]["transform_id"])
        self.assertTrue(Path(results[0]["modified_musicxml_path"]).exists())

    def test_finalize_review_materialization_bundle_materializes_all_steps(self) -> None:
        score = parse_score(self._score_copy, part_index=0, verse_number=1)
        women_part = score["parts"][0]
        women_notes = women_part.get("notes") or []
        soprano_notes = [dict(note) for note in women_notes if str(note.get("voice")) == "1"]
        alto_notes = [dict(note) for note in women_notes if str(note.get("voice")) == "2"]

        bundle = {
            "base_score": score,
            "steps": [
                {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 1",
                    "source_voice_part_id": "voice part 1",
                    "source_part_index": 0,
                    "transformed_part": {
                        **dict(women_part),
                        "part_name": "voice part 1",
                        "notes": soprano_notes,
                    },
                    "propagated": True,
                    "status": "ready",
                    "validation": {},
                    "source_musicxml_path": str(self._score_copy),
                    "target_source_voice_id": "1",
                },
                {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 2",
                    "source_voice_part_id": "voice part 2",
                    "source_part_index": 0,
                    "transformed_part": {
                        **dict(women_part),
                        "part_name": "voice part 2",
                        "notes": alto_notes,
                    },
                    "propagated": True,
                    "status": "ready",
                    "validation": {},
                    "source_musicxml_path": str(self._score_copy),
                    "target_source_voice_id": "2",
                },
            ],
        }

        result = finalize_review_materialization(bundle)
        self.assertEqual(result.get("status"), "ready")
        score_after = result.get("score") or {}
        derived_names = [str(part.get("part_name") or "") for part in score_after.get("parts") or []]
        self.assertTrue(any(name.endswith("voice part 1 (Derived)") for name in derived_names))
        self.assertTrue(any(name.endswith("voice part 2 (Derived)") for name in derived_names))
        appended_refs = result.get("appended_part_refs") or []
        self.assertEqual(len(appended_refs), 2)
        modified_musicxml_path = result.get("modified_musicxml_path")
        self.assertTrue(isinstance(modified_musicxml_path, str) and modified_musicxml_path)
        root = ET.parse(str(modified_musicxml_path)).getroot()
        score_parts = root.findall("./part-list/score-part")
        score_part_names = [sp.findtext("part-name") or "" for sp in score_parts]
        self.assertTrue(any(name.endswith("voice part 1 (Derived)") for name in score_part_names))
        self.assertTrue(any(name.endswith("voice part 2 (Derived)") for name in score_part_names))

    def test_finalize_review_materialization_bundle_scrubs_hidden_default_lane(self) -> None:
        score = {
            "source_musicxml_path": None,
            "parts": [
                {
                    "part_id": "P1",
                    "part_name": "Women",
                    "notes": [
                        {
                            "offset_beats": 0.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 64.0,
                            "lyric": "Sing",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "1",
                            "measure_number": 1,
                        },
                        {
                            "offset_beats": 1.0,
                            "duration_beats": 1.0,
                            "pitch_midi": 62.0,
                            "lyric": "All",
                            "syllabic": "single",
                            "lyric_is_extended": False,
                            "is_rest": False,
                            "voice": "_default",
                            "measure_number": 1,
                        },
                    ],
                }
            ],
        }
        source_part = score["parts"][0]
        visible_note = dict(source_part["notes"][0])
        hidden_note = dict(source_part["notes"][1])
        bundle = {
            "base_score": score,
            "steps": [
                {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 1",
                    "source_voice_part_id": "voice part 1",
                    "source_part_index": 0,
                    "transformed_part": {
                        **dict(source_part),
                        "part_name": "voice part 1",
                        "notes": [visible_note],
                    },
                    "propagated": True,
                    "status": "ready",
                    "validation": {},
                    "source_musicxml_path": None,
                    "target_source_voice_id": "1",
                },
                {
                    "part_index": 0,
                    "target_voice_part_id": "voice part 2",
                    "source_voice_part_id": "voice part 2",
                    "source_part_index": 0,
                    "transformed_part": {
                        **dict(source_part),
                        "part_name": "voice part 2",
                        "notes": [hidden_note],
                    },
                    "propagated": True,
                    "status": "ready",
                    "validation": {},
                    "source_musicxml_path": None,
                    "target_source_voice_id": "_default",
                },
            ],
        }

        result = finalize_review_materialization(bundle)

        score_after = result.get("score") or {}
        derived_names = [str(part.get("part_name") or "") for part in score_after.get("parts") or []]
        self.assertTrue(any(name.endswith("voice part 1 (Derived)") for name in derived_names))
        self.assertFalse(any(name.endswith("voice part 2 (Derived)") for name in derived_names))
        appended_refs = result.get("appended_part_refs") or []
        self.assertEqual(len(appended_refs), 1)
        self.assertFalse(any(bool(ref.get("hidden_default_lane")) for ref in appended_refs))


    def test_two_staff_part_keeps_a_real_lane_named_like_another_staffs_helper(self) -> None:
        def note(offset: float, pitch: float, voice: str, measure: int) -> dict:
            return {
                "offset_beats": offset,
                "duration_beats": 1.0,
                "pitch_midi": pitch,
                "lyric": "la",
                "syllabic": "single",
                "lyric_is_extended": False,
                "is_rest": False,
                "voice": voice,
                "measure_number": measure,
            }

        # Both staves carry the part's name. Staff 1's voice part 3 is voice 2,
        # a real singer; staff 2's voice part 3 is its shared line, a helper.
        score = {
            "source_musicxml_path": None,
            "parts": [
                {
                    "part_id": "P1-Staff1",
                    "part_name": "Choir",
                    "notes": [note(0.0, 72.0, "1", 1), note(0.0, 67.0, "2", 1), note(4.0, 70.0, "_default", 2)],
                },
                {
                    "part_id": "P1-Staff2",
                    "part_name": "Choir",
                    "notes": [note(0.0, 55.0, "5", 1), note(0.0, 50.0, "6", 1), note(4.0, 48.0, "_default", 2)],
                },
            ],
        }

        def step(part_index: int, voice_part_id: str, voice: str) -> dict:
            part = score["parts"][part_index]
            return {
                "part_index": part_index,
                "target_voice_part_id": voice_part_id,
                "source_voice_part_id": voice_part_id,
                "source_part_index": part_index,
                "transformed_part": {
                    **dict(part),
                    "part_name": voice_part_id,
                    "notes": [dict(n) for n in part["notes"] if n["voice"] == voice],
                },
                "propagated": True,
                "status": "ready",
                "validation": {},
                "source_musicxml_path": None,
                "target_source_voice_id": voice,
            }

        result = finalize_review_materialization(
            {
                "base_score": score,
                "steps": [
                    step(0, "voice part 1", "1"),
                    step(0, "voice part 3", "2"),
                    step(1, "voice part 1", "5"),
                    step(1, "voice part 2", "6"),
                    step(1, "voice part 3", "_default"),
                ],
            }
        )

        score_after = result.get("score") or {}
        derived = [
            part for part in score_after.get("parts") or []
            if str(part.get("part_name") or "").endswith("(Derived)")
        ]
        self.assertEqual(len(derived), 4)
        self.assertEqual(
            sum(1 for part in derived if part["part_name"] == "Choir - voice part 3 (Derived)"), 1
        )
        refs = result.get("appended_part_refs") or []
        self.assertEqual(len(refs), 4)
        self.assertFalse(any(bool(ref.get("hidden_default_lane")) for ref in refs))

        # The MusicXML removal follows the same records.
        hidden = voice_parts_module._hidden_derived_part_identifiers(score_after)
        root = ET.fromstring(
            "<score-partwise><part-list>"
            + "".join(
                f'<score-part id="{part["part_id"]}"><part-name>{part["part_name"]}</part-name></score-part>'
                for part in score_after["parts"]
            )
            + "</part-list>"
            + "".join(f'<part id="{part["part_id"]}"/>' for part in score_after["parts"])
            + "</score-partwise>"
        )
        voice_parts_module._remove_hidden_derived_parts_from_musicxml(
            root, q=lambda tag: tag, hidden_derived_parts=hidden
        )
        self.assertEqual(
            [node.get("id") for node in root.findall("part")],
            [part["part_id"] for part in score_after["parts"]],
        )

    def test_part_without_a_record_named_like_a_helper_is_still_removed(self) -> None:
        hidden = {
            "part_ids": set(),
            "recorded_part_ids": {"P_RECORDED"},
            "part_names": {"Choir - voice part 2 (Derived)"},
            "voice_part_ids": {"voice part 2"},
        }
        score = {
            "parts": [
                {"part_id": "P_OLD", "part_name": "Choir - voice part 2 (Derived)", "notes": []},
                {"part_id": "P_BARE", "part_name": "voice part 2 (Derived)", "notes": []},
                {"part_id": "P_RECORDED", "part_name": "Choir - voice part 2 (Derived)", "notes": []},
            ]
        }

        voice_parts_module._remove_hidden_derived_parts_from_score(score, hidden)

        self.assertEqual([part["part_id"] for part in score["parts"]], ["P_RECORDED"])



def _one_staff_score(tmp_dir: str, name: str, voices: dict[str, list[tuple[str, str | None]]],
                     *, second_part_words: bool = False) -> dict:
    """One part, one staff, whole notes in 4/4; each voice is a list of (pitch step, word or None)."""
    bars = []
    for number in range(1, len(next(iter(voices.values()))) + 1):
        notes = []
        for index, (voice, line) in enumerate(voices.items()):
            if index:
                notes.append("<backup><duration>4</duration></backup>")
            step, word = line[number - 1]
            lyric = f'<lyric number="1"><syllabic>single</syllabic><text>{word}</text></lyric>' if word else ""
            notes.append(f"<note><pitch><step>{step}</step><octave>4</octave></pitch><duration>4</duration>"
                         f"<voice>{voice}</voice><type>whole</type>{lyric}</note>")
        attributes = ("<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>"
                      "<clef><sign>G</sign><line>2</line></clef></attributes>") if number == 1 else ""
        bars.append(f'<measure number="{number}">{attributes}{"".join(notes)}</measure>')
    parts = [("P1", "Tenor", "".join(bars))]
    part_list = '<score-part id="P1"><part-name>Tenor</part-name></score-part>'
    if second_part_words:
        sung = "".join(
            f'<measure number="{n}">' + ("<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>"
                                         "<clef><sign>G</sign><line>2</line></clef></attributes>" if n == 1 else "")
            + '<note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice><type>whole</type>'
              '<lyric number="1"><syllabic>single</syllabic><text>la</text></lyric></note></measure>'
            for n in range(1, len(bars) + 1)
        )
        parts.append(("P2", "Soprano", sung))
        part_list += '<score-part id="P2"><part-name>Soprano</part-name></score-part>'
    xml = ('<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1">'
           f"<part-list>{part_list}</part-list>"
           + "".join(f'<part id="{pid}">{body}</part>' for pid, _, body in parts)
           + "</score-partwise>")
    path = Path(tmp_dir) / f"{name}.xml"
    path.write_text(xml, encoding="utf-8")
    return parse_score(path, part_index=0, verse_number=1)


class LyriclessComplexityTests(unittest.TestCase):
    """A voice without words needs a split only when the score has words a split could copy."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_one_line_without_lyrics_in_a_score_without_lyrics_is_simple(self) -> None:
        score = _one_staff_score(self._tmp, "solo", {"1": [("C", None), ("D", None)]})
        signals = score["voice_part_signals"]
        self.assertFalse(signals["has_lyric_sources"])
        self.assertTrue(signals["parts"][0]["has_missing_lyric_voice_parts"])
        self.assertFalse(signals["parts"][0]["is_potentially_complex_for_preprocess"])
        self.assertIsNone(synthesize_preflight_action_required(score, part_index=0))

    def test_one_line_without_lyrics_beside_a_part_with_lyrics_still_needs_preparation(self) -> None:
        score = _one_staff_score(self._tmp, "beside", {"1": [("C", None), ("D", None)]},
                                 second_part_words=True)
        signals = score["voice_part_signals"]
        self.assertTrue(signals["has_lyric_sources"])
        self.assertTrue(signals["parts"][0]["is_potentially_complex_for_preprocess"])
        result = synthesize_preflight_action_required(score, part_index=0)
        self.assertIsNotNone(result)
        self.assertEqual(result["reason"], "complex_score_missing_lyrics_without_derived_target")

    def test_two_voices_without_lyrics_still_need_preparation_for_the_voices_only(self) -> None:
        score = _one_staff_score(self._tmp, "two", {"1": [("E", None), ("F", None)],
                                                    "2": [("C", None), ("D", None)]})
        signals = score["voice_part_signals"]
        self.assertFalse(signals["has_lyric_sources"])
        self.assertTrue(signals["parts"][0]["is_potentially_complex_for_preprocess"])
        result = synthesize_preflight_action_required(score, part_index=0)
        self.assertIsNotNone(result)
        self.assertEqual(result["reason"], "complex_score_multi_voice_without_derived_target")
        self.assertNotIn("complexity_signal.missing_lyric_voice_parts", result["failed_validation_rules"])

    def test_signals_without_the_field_keep_the_old_rule(self) -> None:
        score = _one_staff_score(self._tmp, "old", {"1": [("C", None), ("D", None)]})
        score["voice_part_signals"].pop("has_lyric_sources")
        result = synthesize_preflight_action_required(score, part_index=0)
        self.assertIsNotNone(result)
        self.assertEqual(result["reason"], "complex_score_missing_lyrics_without_derived_target")


def _beat_note(start: float, end: float, lyric: str | None, *, measure: int = 1, **extra) -> dict:
    return {
        "offset_beats": start,
        "duration_beats": end - start,
        "pitch_midi": 60.0,
        "lyric": lyric,
        "is_rest": False,
        "measure_number": measure,
        **extra,
    }


class NoPrintedWordsTests(unittest.TestCase):
    """A lane note the score prints no word for is reported, not a copying miss (SIG-188)."""

    def test_printed_index_merges_spans_and_skips_unprinted_sources(self) -> None:
        score = {
            "parts": [
                {"part_id": "Soprano", "part_name": "Soprano", "notes": [
                    _beat_note(0, 1, "la"), _beat_note(1, 2, "+"), _beat_note(5, 6, "lo"),
                    _beat_note(12, 13, "do", lyric_name=GENERATED_LYRIC_NAME),
                ]},
                {"part_id": "Alto", "part_name": "Alto", "notes": [
                    _beat_note(0.5, 3, "li"), _beat_note(6, 8, None), _beat_note(8, 10, "lu"),
                ]},
                {"part_id": "P_DERIVED_ABC", "part_name": "Soprano - voice part 1 (Derived)",
                 "notes": [_beat_note(20, 21, "copied")]},
            ]
        }
        index = voice_parts_module._build_printed_lyric_index(score)

        self.assertEqual(index, [(0, 3), (5, 6), (8, 10)])
        cases = {1: True, 3.5: False, 5: True, 6: False, 6.5: False, -1: False, 12.5: False, 20.5: False}
        for onset, printed in cases.items():
            with self.subTest(onset=onset):
                self.assertIs(voice_parts_module._printed_at(index, onset), printed)
        self.assertFalse(voice_parts_module._printed_at([], 0.0))

    def test_one_printed_word_in_six_notes_is_full_coverage(self) -> None:
        # The score prints one word, on note 1; notes 2-6 have nothing printed over them.
        source = [_beat_note(i, i + 1, "la" if i == 0 else None, measure=1 + i // 4) for i in range(6)]
        lane = [dict(note) for note in source]
        validation = voice_parts_module._validate_transformed_notes(
            transformed_notes=lane,
            source_notes=source,
            printed_index=voice_parts_module._build_printed_lyric_index(
                {"parts": [{"part_id": "S", "part_name": "S", "notes": source}]}
            ),
        )

        self.assertEqual(validation["lyric_coverage_ratio"], 1.0)
        self.assertEqual(validation["word_lyric_coverage_ratio"], 1.0)
        self.assertEqual(validation["missing_lyric_sung_note_count"], 0)
        self.assertEqual(validation["unresolved_measures"], [])
        self.assertEqual(validation["no_printed_words_note_count"], 5)
        self.assertEqual(validation["no_printed_words_ranges"], [{"start": 1, "end": 2}])

    def test_merge_sums_unprinted_notes_and_unions_their_bars(self) -> None:
        merged = voice_parts_module._merge_validation_payloads([
            {"word_lyric_note_count": 3, "missing_lyric_sung_note_count": 1,
             "no_printed_words_note_count": 2, "no_printed_words_ranges": [{"start": 1, "end": 1}]},
            {"word_lyric_note_count": 2, "missing_lyric_sung_note_count": 0,
             "no_printed_words_note_count": 3, "no_printed_words_ranges": [{"start": 2, "end": 3}]},
        ])

        self.assertEqual(merged["no_printed_words_note_count"], 5)
        self.assertEqual(merged["no_printed_words_ranges"], [{"start": 1, "end": 3}])
        # Unprinted notes stay out of the merged ratio: 5 words over 5 + 1 missing.
        self.assertAlmostEqual(merged["lyric_coverage_ratio"], 5 / 6)

    def test_printed_index_is_built_once_from_the_input_score(self) -> None:
        notes = [
            {"offset_beats": float(i), "duration_beats": 1.0, "pitch_midi": 64.0, "lyric": f"A{i}",
             "syllabic": "single", "lyric_is_extended": False, "is_rest": False, "voice": "1",
             "measure_number": 1}
            for i in range(4)
        ] + [
            {"offset_beats": float(i), "duration_beats": 1.0, "pitch_midi": 55.0, "lyric": None,
             "syllabic": None, "lyric_is_extended": False, "is_rest": False, "voice": "2",
             "measure_number": 1}
            for i in range(4)
        ]
        score = {"parts": [{"part_id": "P1", "part_name": "SOPRANO ALTO", "notes": notes}]}
        plan = {"targets": [
            {"target": {"part_index": 0, "voice_part_id": voice},
             "actions": [{"type": "split_voice_part"},
                         {"type": "propagate_lyrics", "strategy": "strict_onset",
                          "source_priority": [{"part_index": 0, "voice_part_id": "soprano"}]}]}
            for voice in ("soprano", "alto")
        ]}
        built_from = []
        real = voice_parts_module._build_printed_lyric_index

        def recording(score_arg):
            built_from.append(deepcopy(score_arg["parts"]))
            return real(score_arg)

        with patch.object(voice_parts_module, "_build_printed_lyric_index", side_effect=recording):
            preprocess_voice_parts(deepcopy(score), plan=plan)

        # One index for both lanes, built before the first lane copied any lyrics.
        self.assertEqual(len(built_from), 1)
        self.assertEqual(built_from[0], score["parts"])


if __name__ == "__main__":
    unittest.main()
