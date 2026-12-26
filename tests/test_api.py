"""
Tests for the SVS Backend API module.

Tests cover the core public APIs defined in api_design.md.
"""

import copy
import unittest
import tempfile
import zipfile
from pathlib import Path
import importlib
import json
import os
from unittest import mock

from src.api import (
    parse_score,
    modify_score,
    phonemize,
    align_phonemes_to_notes,
    list_voicebanks,
    get_voicebank_info,
    save_audio,
)
from src.api.phonemize import _find_dictionary, _resolve_dictionary_path
from src.api.inference import _load_stage_language_map
from src.api.voicebank import resolve_vocoder_model_path
from src.api.voicebank_cache import get_enabled_manifest_voicebanks
from src.api.synthesize import (
    _apply_coda_tail_durations,
    _build_slur_velocity_envelope,
    _normalize_dash_extensions,
)
from src.api.voice_parts import preprocess_voice_parts
from src.phonemizer import UnsupportedLyricTokenError


ROOT_DIR = Path(__file__).parent.parent
phonemize_api = importlib.import_module("src.api.phonemize")
VOICEBANKS_DIR = ROOT_DIR / "assets/voicebanks"
VOICEBANK_PATH = ROOT_DIR / "assets/voicebanks/Raine_Rena_2.01"
TEST_XML = ROOT_DIR / "assets/test_data/amazing-grace-satb-verse1.xml"
TEST_MULTI_VERSE_XML = ROOT_DIR / "assets/test_data/o-holy-night.xml"
TEST_JAPANESE_MXL = (
    ROOT_DIR
    / "assets/test_data/shortened-weight-of-the-world-from-nier-automata-japanese-lyrics.mxl"
)
OUTPUT_DIR = ROOT_DIR / "tests/output"


def _has_voicebank_fixtures() -> bool:
    return VOICEBANKS_DIR.is_dir() and any(VOICEBANKS_DIR.iterdir())


def test_japanese_dash_extension_requires_contiguous_lexical_note():
    notes = [
        {"voice": "1", "lyric_line_index": "1", "lyric": "は", "offset_beats": 0, "duration_beats": 1},
        {"voice": "1", "lyric_line_index": "1", "lyric": "−", "offset_beats": 1, "duration_beats": 1},
        {"voice": "1", "lyric_line_index": "1", "lyric": "−", "offset_beats": 2, "duration_beats": 1},
        {"voice": "1", "lyric_line_index": "1", "lyric": "−", "offset_beats": 4, "duration_beats": 1},
    ]

    normalized = _normalize_dash_extensions(notes)

    assert normalized[1]["lyric"] == "+"
    assert normalized[1]["lyric_is_extended"] is True
    assert normalized[2]["lyric"] == "+"
    assert normalized[3]["lyric"] == "−"
    assert notes[1]["lyric"] == "−"


def test_dash_extension_markers_include_underscore_hyphen_and_fullwidth_underscore():
    for marker in ("_", "‐", "＿"):
        notes = [
            {"voice": "1", "lyric_line_index": "1", "lyric": "long",
             "offset_beats": 0, "duration_beats": 1},
            {"voice": "1", "lyric_line_index": "1", "lyric": marker,
             "offset_beats": 1, "duration_beats": 1},
        ]
        normalized = _normalize_dash_extensions(notes)
        assert normalized[1]["lyric"] == "+"
        assert normalized[1]["lyric_is_extended"] is True
        assert notes[1]["lyric"] == marker


class TestParseScore(unittest.TestCase):
    """Tests for parse_score API."""

    _primary_score_methods = {
        "test_parse_returns_dict",
        "test_parse_has_required_keys",
        "test_parse_extracts_title",
        "test_parse_extracts_notes",
        "test_parse_note_has_required_fields",
        "test_parse_exposes_voice_part_signals",
        "test_parse_exposes_extended_voice_part_signals",
        "test_preprocess_invalid_plan_returns_action_required",
    }

    def setUp(self):
        if self._testMethodName in self._primary_score_methods and not TEST_XML.exists():
            self.skipTest(f"Test score not found: {TEST_XML}")
    
    def test_parse_returns_dict(self):
        """parse_score should return a JSON-serializable dict."""
        score = parse_score(TEST_XML)
        self.assertIsInstance(score, dict)
        # Should be JSON-serializable
        json.dumps(score)
    
    def test_parse_has_required_keys(self):
        """Score dict should have title, tempos, parts, structure."""
        score = parse_score(TEST_XML)
        self.assertIn("title", score)
        self.assertIn("tempos", score)
        self.assertIn("parts", score)
        self.assertIn("structure", score)
        self.assertIn("voice_part_signals", score)
    
    def test_parse_extracts_title(self):
        """Should extract title from MusicXML."""
        score = parse_score(TEST_XML)
        self.assertIsNotNone(score["title"])
        self.assertIn("Amazing Grace", score["title"])
    
    def test_parse_extracts_notes(self):
        """Should extract notes from parts."""
        score = parse_score(TEST_XML)
        self.assertGreater(len(score["parts"]), 0)
        part = score["parts"][0]
        self.assertIn("notes", part)
        self.assertGreater(len(part["notes"]), 0)

    def test_japanese_dash_lyrics_normalize_to_extensions(self):
        if not TEST_JAPANESE_MXL.exists():
            self.skipTest(f"Test score not found: {TEST_JAPANESE_MXL}")

        score = parse_score(TEST_JAPANESE_MXL, verse_number="1")
        notes = score["parts"][0]["notes"]
        normalized = _normalize_dash_extensions(notes)
        dash_pairs = [
            (raw, prepared)
            for raw, prepared in zip(notes, normalized)
            if raw.get("lyric") == "−"
        ]

        self.assertTrue(dash_pairs)
        self.assertTrue(
            all(
                prepared.get("lyric") == "+"
                or raw.get("lyric_is_extended")
                or raw.get("tie_type") in {"continue", "stop"}
                for raw, prepared in dash_pairs
            )
        )
    
    def test_parse_note_has_required_fields(self):
        """Each note should have offset, duration, pitch, etc."""
        score = parse_score(TEST_XML)
        note = score["parts"][0]["notes"][0]
        self.assertIn("offset_beats", note)
        self.assertIn("duration_beats", note)
        self.assertIn("pitch_midi", note)
        self.assertIn("lyric", note)

    def test_parse_exposes_voice_part_signals(self):
        """parse_score should expose multi-voice and missing lyric signals."""
        score = parse_score(TEST_XML)
        signals = score.get("voice_part_signals")
        self.assertIsInstance(signals, dict)
        self.assertIn("has_multi_voice_parts", signals)
        self.assertIn("has_missing_lyric_voice_parts", signals)
        self.assertIn("parts", signals)
        self.assertTrue(signals["parts"])
        part_signal = signals["parts"][0]
        self.assertIn("multi_voice_part", part_signal)
        self.assertIn("missing_lyric_voice_parts", part_signal)
        self.assertIn("has_missing_lyric_voice_parts", part_signal)
        self.assertIn("is_potentially_complex_for_preprocess", part_signal)

    def test_parse_exposes_extended_voice_part_signals(self):
        """parse_score should expose analyzer extensions for planning."""
        score = parse_score(TEST_XML, verse_number=1)
        signals = score.get("voice_part_signals")
        self.assertEqual(signals.get("requested_verse_number"), "1")
        self.assertIn("full_score_analysis", signals)
        part_signal = signals["parts"][0]
        self.assertIn("measure_lyric_coverage", part_signal)
        self.assertIn("source_candidate_hints", part_signal)

    def test_parse_persists_selected_verse_number_default(self):
        """parse_score should persist deterministic selected_verse_number."""
        if not TEST_MULTI_VERSE_XML.exists():
            self.skipTest(f"Test score not found: {TEST_MULTI_VERSE_XML}")
        score = parse_score(TEST_MULTI_VERSE_XML)
        self.assertEqual(score.get("selected_verse_number"), "1")
        self.assertEqual(
            (score.get("score_summary") or {}).get("selected_verse_number"),
            "1",
        )
        self.assertEqual(
            (score.get("voice_part_signals") or {}).get("requested_verse_number"),
            "1",
        )

    def test_parse_persists_selected_verse_number_explicit(self):
        """parse_score should persist explicitly requested verse selection."""
        if not TEST_MULTI_VERSE_XML.exists():
            self.skipTest(f"Test score not found: {TEST_MULTI_VERSE_XML}")
        score = parse_score(TEST_MULTI_VERSE_XML, verse_number=2)
        self.assertEqual(score.get("selected_verse_number"), "2")
        self.assertEqual(
            (score.get("score_summary") or {}).get("selected_verse_number"),
            "2",
        )
        self.assertEqual(
            (score.get("voice_part_signals") or {}).get("requested_verse_number"),
            "2",
        )

    def test_preprocess_invalid_plan_returns_action_required(self):
        """Invalid preprocessing plan should produce action_required payload."""
        score = parse_score(TEST_XML)
        result = preprocess_voice_parts(score, plan={"targets": "invalid"})
        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("action"), "invalid_plan_payload")

    def test_parse_rejects_invalid_mxl_archive(self):
        """parse_score should reject corrupt .mxl inputs deterministically."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            mxl_path = Path(tmp_dir) / "invalid.mxl"
            mxl_path.write_bytes(b"not-a-zip-file")
            with self.assertRaisesRegex(ValueError, "Invalid MXL archive\\."):
                parse_score(mxl_path)

    def test_parse_rejects_oversized_mxl_archive(self):
        """parse_score should reject oversized decompressed .mxl payloads."""
        original = os.environ.get("BACKEND_MAX_MXL_UNCOMPRESSED_MB")
        os.environ["BACKEND_MAX_MXL_UNCOMPRESSED_MB"] = "1"
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                mxl_path = Path(tmp_dir) / "oversized.mxl"
                large_score = (
                    b"<score-partwise version='3.1'>"
                    + (b"A" * (1024 * 1024 + 1))
                    + b"</score-partwise>"
                )
                with zipfile.ZipFile(mxl_path, "w") as archive:
                    archive.writestr(
                        "META-INF/container.xml",
                        (
                            b"<?xml version='1.0' encoding='UTF-8'?>"
                            b"<container version='1.0' "
                            b"xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
                            b"<rootfiles><rootfile full-path='score.xml' "
                            b"media-type='application/vnd.recordare.musicxml+xml'/>"
                            b"</rootfiles></container>"
                        ),
                    )
                    archive.writestr("score.xml", large_score)
                with self.assertRaisesRegex(ValueError, "exceeds"):
                    parse_score(mxl_path)
        finally:
            if original is None:
                os.environ.pop("BACKEND_MAX_MXL_UNCOMPRESSED_MB", None)
            else:
                os.environ["BACKEND_MAX_MXL_UNCOMPRESSED_MB"] = original

    def test_parse_chord_density_ignores_grace_and_non_positive_duration_notes(self):
        """Chord density should ignore grace notes and duration<=0 artifacts."""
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
      </note>
      <note>
        <pitch><step>D</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
      </note>
      <note>
        <pitch><step>E</step><octave>5</octave></pitch>
        <duration>0</duration>
        <voice>1</voice>
        <type>eighth</type>
      </note>
      <note>
        <pitch><step>F</step><octave>5</octave></pitch>
        <duration>1</duration>
        <voice>1</voice>
        <type>quarter</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            xml_path = Path(tmp_dir) / "grace-density.xml"
            xml_path.write_text(xml, encoding="utf-8")
            score = parse_score(xml_path)
        density = score["voice_part_signals"]["measure_chord_density"]
        voice_part = next(part for part in density if part["part_id"] == "P1")
        measure_1 = next(m for m in voice_part["measures"] if m["measure_number"] == "1")
        self.assertEqual(measure_1["max_simultaneous_notes"], 1)


class TestDictionarySelection(unittest.TestCase):
    """Tests for language-aware dictionary resolution."""

    def test_find_dictionary_prefers_language_specific_over_generic(self):
        """English lookup should prefer dsdict-en.yaml when it exists."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "dsdur").mkdir()
            generic = root / "dsdur" / "dsdict.yaml"
            english = root / "dsdur" / "dsdict-en.yaml"
            generic.write_text("entries: []\n", encoding="utf-8")
            english.write_text("entries: []\n", encoding="utf-8")

            resolved = _find_dictionary(root, language="en")
            self.assertEqual(resolved, english.resolve())

    def test_find_dictionary_falls_back_to_generic_when_language_specific_missing(self):
        """Lookup should fall back to generic dsdict.yaml when needed."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "dsdur").mkdir()
            generic = root / "dsdur" / "dsdict.yaml"
            generic.write_text("entries: []\n", encoding="utf-8")

            resolved = _find_dictionary(root, language="en")
            self.assertEqual(resolved, generic.resolve())

    def test_resolve_dictionary_uses_manifest_path_without_discovery(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            configured = Path(tmp_dir) / "dsdur" / "dsdict-en.yaml"
            with mock.patch.object(
                phonemize_api,
                "resolve_manifest_phonemizer_dictionary",
                return_value=configured,
            ), mock.patch.object(phonemize_api, "_find_dictionary") as find_dictionary:
                resolved = _resolve_dictionary_path(Path(tmp_dir), language="en")

            self.assertEqual(resolved, configured)
            find_dictionary.assert_not_called()

    def test_resolve_dictionary_discovers_only_when_manifest_mapping_absent(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            discovered = Path(tmp_dir) / "dsdur" / "dsdict.yaml"
            with mock.patch.object(
                phonemize_api,
                "resolve_manifest_phonemizer_dictionary",
                return_value=None,
            ), mock.patch.object(
                phonemize_api,
                "_find_dictionary",
                return_value=discovered,
            ) as find_dictionary:
                resolved = _resolve_dictionary_path(Path(tmp_dir), language="en")

            self.assertEqual(resolved, discovered)
            find_dictionary.assert_called_once_with(Path(tmp_dir), language="en")


class TestLinguisticLanguageMapSelection(unittest.TestCase):
    """Tests for stage/global languages.json fallback."""

    def test_stage_language_map_falls_back_to_root_config(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            stage_dir = root / "dsdur"
            stage_dir.mkdir()
            languages = root / "languages.json"
            languages.write_text('{"other": 1, "en": 2}\n', encoding="utf-8")

            resolved = _load_stage_language_map(
                stage_dir,
                {},
                root,
                {"languages": "languages.json"},
            )

            self.assertEqual(resolved, {"other": 1, "en": 2})

    def test_find_dictionary_supports_non_english_suffix(self):
        """Hyphenated language codes should resolve dsdict-<lang>.yaml."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "dsdur").mkdir()
            yue = root / "dsdur" / "dsdict-zh-yue.yaml"
            generic = root / "dsdur" / "dsdict.yaml"
            yue.write_text("entries: []\n", encoding="utf-8")
            generic.write_text("entries: []\n", encoding="utf-8")

            resolved = _find_dictionary(root, language="zh-yue")
            self.assertEqual(resolved, yue.resolve())

    @staticmethod
    def _note(offset, duration, pitch, lyric, voice):
        return {
            "offset_beats": offset,
            "duration_beats": duration,
            "pitch_midi": pitch,
            "lyric": lyric,
            "syllabic": "single" if lyric else None,
            "lyric_is_extended": False,
            "is_rest": False,
            "voice": voice,
            "measure_number": 1,
        }

    def _propagate_soprano_words_to_alto(self, notes):
        score = {"parts": [{"part_id": "P1", "part_name": "SOPRANO ALTO", "notes": notes}]}
        return preprocess_voice_parts(
            score,
            part_index=0,
            voice_part_id="alto",
            allow_lyric_propagation=True,
            source_part_index=0,
            source_voice_part_id="soprano",
        )

    def test_preprocess_ready_with_warnings(self):
        """A printed word the copy misses (10 of 11 notes worded) gives ready_with_warnings."""
        notes = []
        for idx in range(10):
            notes.append(self._note(float(idx), 1.0, 64.0, f"L{idx}", "1"))
            if idx < 9:
                notes.append(self._note(float(idx), 1.0, 55.0, None, "2"))
        # Alto splits beat 9 in two; the second half sounds under the soprano's printed
        # word "L9" but starts on no soprano onset, so the copy leaves it without a word.
        notes.append(self._note(9.0, 0.5, 55.0, None, "2"))
        notes.append(self._note(9.5, 0.5, 57.0, None, "2"))

        result = self._propagate_soprano_words_to_alto(notes)

        self.assertEqual(result.get("status"), "ready_with_warnings")
        self.assertEqual(result["validation"]["missing_lyric_sung_note_count"], 1)
        self.assertEqual(result["validation"]["no_printed_words_ranges"], [])

    def test_preprocess_note_without_printed_word_is_not_a_copy_miss(self):
        """A note no part prints a word for is information, not a warning (SIG-188)."""
        notes = []
        for idx in range(10):
            notes.append(self._note(float(idx), 1.0, 64.0, f"L{idx}" if idx < 9 else None, "1"))
            notes.append(self._note(float(idx), 1.0, 55.0, None, "2"))

        result = self._propagate_soprano_words_to_alto(notes)

        self.assertEqual(result.get("status"), "ready")
        self.assertEqual(result["validation"]["lyric_coverage_ratio"], 1.0)
        self.assertEqual(
            result["validation"]["no_printed_words_ranges"], [{"start": 1, "end": 1}]
        )

    def test_preprocess_repair_loop(self):
        """Repair loop should retry and annotate output when enabled."""
        original = os.environ.get("VOICE_PART_REPAIR_LOOP_ENABLED")
        os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = "1"
        try:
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
                                "offset_beats": 0.5,
                                "duration_beats": 1.0,
                                "pitch_midi": 55.0,
                                "lyric": None,
                                "syllabic": None,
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
            self.assertIn("repair_loop", result.get("metadata", {}))
        finally:
            if original is None:
                os.environ.pop("VOICE_PART_REPAIR_LOOP_ENABLED", None)
            else:
                os.environ["VOICE_PART_REPAIR_LOOP_ENABLED"] = original


class TestModifyScore(unittest.TestCase):
    """Tests for modify_score API."""

    def setUp(self):
        if not TEST_XML.exists():
            self.skipTest(f"Test score not found: {TEST_XML}")
    
    def test_modify_transposes_notes(self):
        """modify_score should be able to transpose notes."""
        score = parse_score(TEST_XML)
        original_pitch = score["parts"][0]["notes"][0]["pitch_midi"]
        
        # Note: RestrictedPython disallows augmented assignment (+=) for object items
        # So we use explicit assignment instead
        modify_score(score, """
for part in score['parts']:
    for note in part['notes']:
        if note['pitch_midi']:
            note['pitch_midi'] = note['pitch_midi'] + 12
        """)
        
        new_pitch = score["parts"][0]["notes"][0]["pitch_midi"]
        self.assertEqual(new_pitch, original_pitch + 12)

    
    def test_modify_sets_velocity(self):
        """modify_score should be able to set velocity."""
        score = parse_score(TEST_XML)
        
        modify_score(score, """
for part in score['parts']:
    for note in part['notes']:
        note['velocity'] = 0.8
        """)
        
        velocity = score["parts"][0]["notes"][0].get("velocity")
        self.assertEqual(velocity, 0.8)
    
    def test_modify_can_filter_parts(self):
        """modify_score should be able to filter parts."""
        score = parse_score(TEST_XML)
        
        modify_score(score, """
score['parts'] = [p for p in score['parts'] if 'SOPRANO' in (p.get('part_name') or '').upper()]
        """)
        
        self.assertGreater(len(score["parts"]), 0)
    
    def test_modify_syntax_error_raises(self):
        """Invalid code should raise SyntaxError."""
        score = parse_score(TEST_XML)
        with self.assertRaises(SyntaxError):
            modify_score(score, "this is not valid python!!!")


class TestPhonemize(unittest.TestCase):
    """Tests for phonemize API."""
    
    @classmethod
    def setUpClass(cls):
        if not VOICEBANK_PATH.exists():
            raise unittest.SkipTest(f"Voicebank not found at {VOICEBANK_PATH}")
        try:
            import nltk
            nltk.data.find("corpora/cmudict")
        except Exception:
            raise unittest.SkipTest("cmudict not available for g2p_en")
    
    def test_phonemize_returns_dict(self):
        """phonemize should return a dict with required keys."""
        result = phonemize(["hello", "world"], VOICEBANK_PATH)
        self.assertIsInstance(result, dict)
        self.assertIn("phonemes", result)
        self.assertIn("phoneme_ids", result)
        self.assertIn("language_ids", result)
        self.assertIn("word_boundaries", result)
    
    def test_phonemize_produces_phonemes(self):
        """phonemize should produce phoneme sequences."""
        result = phonemize(["amazing"], VOICEBANK_PATH)
        self.assertGreater(len(result["phonemes"]), 0)
        self.assertEqual(len(result["phonemes"]), len(result["phoneme_ids"]))
    
    def test_phonemize_word_boundaries_match(self):
        """Word boundaries should match input word count."""
        result = phonemize(["hello", "world", "test"], VOICEBANK_PATH)
        self.assertEqual(len(result["word_boundaries"]), 3)


class TestAlignPhonemesToNotes(unittest.TestCase):
    """Tests for align_phonemes_to_notes API."""

    @classmethod
    def setUpClass(cls):
        if not TEST_XML.exists():
            raise unittest.SkipTest(f"Test score not found: {TEST_XML}")
        if not VOICEBANK_PATH.exists():
            raise unittest.SkipTest(f"Voicebank not found at {VOICEBANK_PATH}")

    def test_align_returns_required_keys(self):
        """align_phonemes_to_notes should return timing + phoneme inputs."""
        score = parse_score(TEST_XML)
        result = align_phonemes_to_notes(
            score,
            VOICEBANK_PATH,
            voice_id="soprano",
            include_phonemes=True,
        )

        self.assertIn("phoneme_ids", result)
        self.assertIn("phonemes", result)
        self.assertIn("language_ids", result)
        self.assertIn("word_boundaries", result)
        self.assertIn("word_durations", result)
        self.assertIn("word_pitches", result)
        self.assertIn("note_durations", result)
        self.assertIn("note_pitches", result)
        self.assertIn("note_rests", result)

    def test_align_lengths_are_consistent(self):
        """Returned arrays should align on expected dimensions."""
        score = parse_score(TEST_XML)
        result = align_phonemes_to_notes(score, VOICEBANK_PATH, voice_id="soprano")

        self.assertEqual(len(result["phoneme_ids"]), len(result["language_ids"]))
        self.assertEqual(len(result["word_boundaries"]), len(result["word_durations"]))
        self.assertEqual(len(result["word_boundaries"]), len(result["word_pitches"]))
        self.assertEqual(len(result["note_durations"]), len(result["note_pitches"]))
        self.assertEqual(len(result["note_durations"]), len(result["note_rests"]))
        self.assertEqual(sum(result["word_boundaries"]), len(result["phoneme_ids"]))


    def test_english_dash_and_underscore_lyrics_align_as_extensions(self):
        score = parse_score(TEST_XML)
        reference_note = score["parts"][0]["notes"][6]
        self.assertEqual(reference_note["lyric"], "+")
        self.assertTrue(reference_note["lyric_is_extended"])
        expected = align_phonemes_to_notes(
            score, VOICEBANK_PATH, voice_id="soprano", language="en"
        )
        for marker in ("-", "_", "—"):
            with self.subTest(marker=marker):
                changed = copy.deepcopy(score)
                changed_note = changed["parts"][0]["notes"][6]
                changed_note["lyric"] = marker
                changed_note["lyric_is_extended"] = False
                actual = align_phonemes_to_notes(
                    changed, VOICEBANK_PATH, voice_id="soprano", language="en"
                )
                for key in (
                    "phoneme_ids", "word_boundaries", "word_durations",
                    "note_durations", "note_rests",
                ):
                    self.assertEqual(actual[key], expected[key], key)

    def test_english_dash_without_previous_note_still_rejected(self):
        fixture = ROOT_DIR / "tests/fixtures/lyric_dash_melisma.musicxml"
        score = copy.deepcopy(parse_score(fixture, verse_number="1"))
        first_note = score["parts"][0]["notes"][0]
        self.assertEqual(first_note["lyric"], "long")
        first_note["lyric"] = "-"
        first_note["lyric_is_extended"] = False
        with self.assertRaises(UnsupportedLyricTokenError) as caught:
            align_phonemes_to_notes(
                score, VOICEBANK_PATH, language="en"
            )
        self.assertEqual(caught.exception.reason, "no_pronounceable_lyric_after_cleanup")

    def test_dash_melisma_fixture_aligns_in_english_and_portuguese(self):
        fixture = ROOT_DIR / "tests/fixtures/lyric_dash_melisma.musicxml"
        score = parse_score(fixture, verse_number="1")
        lyrics = [note["lyric"] for note in score["parts"][0]["notes"]]
        self.assertEqual(
            lyrics, ["long", "-", "er,", "Na-", "-", "sceu", "_", "glo"]
        )
        portuguese_voicebank = VOICEBANKS_DIR / "Diffsinger LIEE Immortal Idol (JubiLIEE 2025)"
        for language, voicebank in (
            ("en", VOICEBANK_PATH),
            ("pt", portuguese_voicebank),
        ):
            with self.subTest(language=language):
                if not voicebank.exists():
                    self.skipTest(f"Voicebank not found at {voicebank}")
                result = align_phonemes_to_notes(
                    score, voicebank, language=language
                )
                self.assertTrue(result["phoneme_ids"])


class TestSynthesizeActions(unittest.TestCase):
    """Tests for synthesize action-required conversion."""

    def test_duration_limit_returns_action_required_before_alignment(self):
        synthesize_module = importlib.import_module("src.api.synthesize")
        score = {
            "score_summary": {"duration_seconds": 1},
            "tempos": [{"offset_beats": 0, "bpm": 120}],
            "parts": [
                {
                    "part_id": "P1",
                    "notes": [
                        {"offset_beats": 0, "duration_beats": 602, "lyric": "la"}
                    ],
                }
            ],
        }

        with mock.patch.dict(
            os.environ,
            {"SYNTHESIS_MAX_DURATION_SECONDS": "300"},
            clear=False,
        ), mock.patch.object(
            synthesize_module,
            "synthesize_preflight_action_required",
            return_value=None,
        ), mock.patch.object(
            synthesize_module,
            "align_phonemes_to_notes",
            side_effect=AssertionError("alignment must not run"),
        ):
            result = synthesize_module.synthesize(
                score,
                Path("/tmp/test-voicebank"),
                part_index=0,
            )

        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("code"), "synthesis_duration_limit_exceeded")
        self.assertEqual(result.get("reason"), "estimated_duration_exceeds_limit")
        self.assertEqual(
            result.get("failed_validation_rules"),
            ["resource_limit.score_duration_exceeds_maximum"],
        )
        diagnostics = result.get("diagnostics") or {}
        self.assertGreater(diagnostics.get("estimated_duration_seconds", 0), 300)
        self.assertEqual(diagnostics.get("max_duration_seconds"), 300.0)

    def test_unsupported_lyric_token_returns_action_required(self):
        """Unsupported lyric tokens should not surface as generic exceptions."""
        synthesize_module = importlib.import_module("src.api.synthesize")
        score = {"parts": [{"part_id": "P1", "part_name": "Solo", "notes": []}]}
        unsupported = UnsupportedLyricTokenError(
            token="Прийдіте",
            language="en",
            reason="non_latin_lyrics_for_english_g2p",
            unsupported_character="П",
            unsupported_character_name="CYRILLIC CAPITAL LETTER PE",
            unsupported_script="Cyrillic",
        )

        with mock.patch.object(
            synthesize_module,
            "synthesize_preflight_action_required",
            return_value=None,
        ), mock.patch.object(
            synthesize_module,
            "load_voicebank_config",
            return_value={"sample_rate": 44100, "hop_size": 512},
        ), mock.patch.object(
            synthesize_module,
            "resolve_manifest_pitch_expression",
            return_value=0.0,
        ), mock.patch.object(
            synthesize_module,
            "resolve_default_voice_color",
            return_value=None,
        ), mock.patch.object(
            synthesize_module,
            "resolve_voice_color_speaker",
            return_value=None,
        ), mock.patch.object(
            synthesize_module,
            "align_phonemes_to_notes",
            side_effect=unsupported,
        ):
            result = synthesize_module.synthesize(
                score,
                Path("/tmp/test-voicebank"),
                part_index=0,
                voice_id="voice-1",
            )

        self.assertEqual(result.get("status"), "action_required")
        self.assertEqual(result.get("code"), "unsupported_lyric_language")
        self.assertEqual(result.get("error_message"), unsupported.error_message)
        diagnostics = result.get("diagnostics") or {}
        self.assertEqual(diagnostics.get("token"), "Прийдіте")
        self.assertEqual(diagnostics.get("unsupported_script"), "Cyrillic")

    def test_dictionary_miss_returns_invalid_lyric_action_required(self):
        """A real alignment miss should identify the lyric in the synthesis result."""
        synthesize_module = importlib.import_module("src.api.synthesize")
        token = "未知"
        score = {
            "parts": [
                {
                    "part_id": "P_DERIVED_SOLO",
                    "part_name": "Solo",
                    "notes": [
                        {
                            "offset_beats": 0,
                            "duration_beats": 1,
                            "pitch_midi": 60,
                            "lyric": token,
                            "syllabic": "single",
                        }
                    ],
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            voicebank = Path(tmp_dir)
            (voicebank / "dsconfig.yaml").write_text("use_lang_id: false\n", encoding="utf-8")
            (voicebank / "phonemes.json").write_text('{"SP": 0, "AP": 1}', encoding="utf-8")
            duration_dir = voicebank / "dsdur"
            duration_dir.mkdir()
            (duration_dir / "dsdict-ja.yaml").write_text("entries: []\n", encoding="utf-8")

            result = synthesize_module.synthesize(score, voicebank, language="ja")

        self.assertEqual(result["status"], "action_required")
        self.assertEqual(result["action"], "invalid_lyric_token")
        self.assertEqual(result["reason"], "missing_from_voicebank_dictionary")
        self.assertEqual(result["diagnostics"]["token"], token)
        self.assertEqual(result["diagnostics"]["language"], "ja")


class TestVoicebankAPIs(unittest.TestCase):
    """Tests for list_voicebanks and get_voicebank_info APIs."""

    _filesystem_voicebank_methods = {
        "test_list_voicebanks",
        "test_list_voicebanks_has_required_fields",
        "test_list_voicebanks_with_explicit_search_path_uses_filesystem",
    }

    def setUp(self):
        if self._testMethodName in self._filesystem_voicebank_methods and not _has_voicebank_fixtures():
            self.skipTest(f"Voicebank fixtures not found under {VOICEBANKS_DIR}")
    
    def test_list_voicebanks(self):
        """list_voicebanks should return a list."""
        voicebanks = list_voicebanks(ROOT_DIR / "assets/voicebanks")
        self.assertIsInstance(voicebanks, list)
        self.assertGreater(len(voicebanks), 0)
    
    def test_list_voicebanks_has_required_fields(self):
        """Each voicebank info should have id, name, path."""
        voicebanks = list_voicebanks(ROOT_DIR / "assets/voicebanks")
        vb = voicebanks[0]
        self.assertIn("id", vb)
        self.assertIn("name", vb)
        self.assertIn("path", vb)

    def test_list_voicebanks_only_returns_enabled_manifest_voicebanks(self):
        voicebanks = list_voicebanks()
        ids = {entry["id"] for entry in voicebanks}
        self.assertEqual(
            ids,
            {entry["id"] for entry in get_enabled_manifest_voicebanks()},
        )

    def test_list_voicebanks_with_explicit_search_path_uses_filesystem(self):
        voicebanks = list_voicebanks(ROOT_DIR / "assets/voicebanks")
        self.assertGreater(len(voicebanks), 0)
        self.assertTrue(all("path" in entry for entry in voicebanks))

    def test_get_voicebank_info_errors_for_voicebank_missing_from_manifest(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            manifest_path = Path(tmp_dir) / "voicebank_manifest.dev.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "generated_at": "2026-03-27T00:00:00Z",
                        "voicebanks": [],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "APP_ENV": "dev",
                    "VOICEBANK_MANIFEST_PATH": str(manifest_path),
                },
                clear=False,
            ):
                with self.assertRaisesRegex(FileNotFoundError, "Voicebank not declared in manifest"):
                    get_voicebank_info("MissingBank")

    def test_list_voicebanks_discovers_nested_root_for_custom_search_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            search_root = Path(tmp_dir)
            nested_root = search_root / "NestedBank" / "configs"
            nested_root.mkdir(parents=True, exist_ok=True)
            (nested_root / "dsconfig.yaml").write_text("sample_rate: 44100\n", encoding="utf-8")
            (nested_root / "character.yaml").write_text("name: Nested Bank\n", encoding="utf-8")

            voicebanks = list_voicebanks(search_root)

        self.assertEqual(len(voicebanks), 1)
        self.assertEqual(voicebanks[0]["id"], "NestedBank")
        self.assertEqual(voicebanks[0]["name"], "Nested Bank")
        self.assertEqual(voicebanks[0]["path"], str(Path("NestedBank") / "configs"))
    
    def test_get_voicebank_info(self):
        """get_voicebank_info should return capabilities."""
        if not VOICEBANK_PATH.exists():
            self.skipTest(f"Voicebank not found at {VOICEBANK_PATH}")
        
        info = get_voicebank_info(VOICEBANK_PATH)
        self.assertIn("name", info)
        self.assertIn("has_pitch_model", info)
        self.assertIn("has_variance_model", info)
        self.assertIn("sample_rate", info)
        self.assertIn("voice_colors", info)
        self.assertIn("default_voice_color", info)
        voice_colors = info.get("voice_colors") or []
        if voice_colors:
            color_names = [entry.get("name") for entry in voice_colors]
            self.assertIn(info.get("default_voice_color"), color_names)

    def test_get_voicebank_info_includes_manifest_profile_and_selection_metadata(self):
        if not VOICEBANK_PATH.exists():
            self.skipTest(f"Voicebank not found at {VOICEBANK_PATH}")

        with tempfile.TemporaryDirectory() as tmp_dir:
            manifest_path = Path(tmp_dir) / "voicebank_manifest.dev.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "generated_at": "2026-03-27T00:00:00Z",
                        "voicebanks": [
                            {
                                "id": "Raine_Rena_2.01",
                                "enabled": True,
                                "storage_object": "assets/voicebanks/Raine_Rena_2.01.tar.gz",
                                "name": "Raine Rena",
                                "path_hint": "Raine_Rena_2.01",
                                "languages": [],
                                "language_details": {
                                    "zh": {
                                        "label": "Mandarin Chinese",
                                        "romanization": "Pinyin",
                                    }
                                },
                                "has_duration_model": True,
                                "has_pitch_model": True,
                                "has_variance_model": True,
                                "speakers": [],
                                "voice_colors": [],
                                "default_voice_color": None,
                                "sample_rate": 44100,
                                "hop_size": 512,
                                "use_lang_id": True,
                                "profile_gender": "female",
                                "supported_range": "A2 - C6",
                                "optimal_range": "C3 - G5",
                                "supported_voice_types": ["alto", "tenor"],
                                "supported_gender_presentations": ["female"],
                                "selection_priority": 10,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"VOICEBANK_MANIFEST_PATH": str(manifest_path)}):
                info = get_voicebank_info("Raine_Rena_2.01")

        self.assertEqual(info["profile_gender"], "female")
        self.assertEqual(info["supported_range"], "A2 - C6")
        self.assertEqual(info["optimal_range"], "C3 - G5")
        self.assertEqual(info["supported_voice_types"], ["alto", "tenor"])
        self.assertEqual(info["supported_gender_presentations"], ["female"])
        self.assertEqual(info["selection_priority"], 10)
        self.assertEqual(
            info["language_details"]["zh"],
            {"label": "Mandarin Chinese", "romanization": "Pinyin"},
        )

    def test_get_voicebank_info_includes_manifest_metadata_for_nested_voicebank_path(self):
        nested_voicebank_path = ROOT_DIR / "assets/voicebanks/Katyusha_v170/configs"
        if not nested_voicebank_path.exists():
            self.skipTest(f"Voicebank not found at {nested_voicebank_path}")

        with tempfile.TemporaryDirectory() as tmp_dir:
            manifest_path = Path(tmp_dir) / "voicebank_manifest.dev.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "generated_at": "2026-03-27T00:00:00Z",
                        "voicebanks": [
                            {
                                "id": "Katyusha_v170",
                                "enabled": True,
                                "storage_object": "assets/voicebanks/Katyusha_v170.tar.gz",
                                "name": "Katyusha v170",
                                "path_hint": "Katyusha_v170/configs",
                                "languages": [],
                                "has_duration_model": True,
                                "has_pitch_model": True,
                                "has_variance_model": True,
                                "speakers": [],
                                "voice_colors": [],
                                "default_voice_color": None,
                                "sample_rate": 44100,
                                "hop_size": 512,
                                "use_lang_id": True,
                                "profile_gender": "female",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"VOICEBANK_MANIFEST_PATH": str(manifest_path)}):
                info = get_voicebank_info(nested_voicebank_path)

        self.assertEqual(info["profile_gender"], "female")

    def test_resolve_vocoder_model_path_uses_shared_assets(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            voicebank_root = root / "assets" / "voicebanks" / "SharedVocoderBank"
            shared_vocoder_dir = root / "assets" / "vocoders" / "pc_nsf_hifigan_44.1k"
            voicebank_root.mkdir(parents=True, exist_ok=True)
            shared_vocoder_dir.mkdir(parents=True, exist_ok=True)
            (voicebank_root / "dsconfig.yaml").write_text(
                "sample_rate: 44100\nvocoder: pc_nsf_hifigan_44.1k_hop512_128bin_2025.02\n",
                encoding="utf-8",
            )
            shared_model = shared_vocoder_dir / "pc_nsf_hifigan_44.1k_hop512_128bin_2025.02.onnx"
            shared_model.write_bytes(b"onnx")

            with mock.patch("src.api.voicebank._project_root", return_value=root):
                resolved = resolve_vocoder_model_path(voicebank_root)

            self.assertEqual(resolved, shared_model.resolve())


class TestSlurVelocityEnvelope(unittest.TestCase):
    """Tests for the slur velocity envelope helper."""

    def test_slur_group_peaks_match_reference(self):
        note_durations = [10, 8, 6, 12]
        slur_groups = [[1, 2, 3]]
        reference_peak = 1.2
        attack_frames = 3

        envelope = _build_slur_velocity_envelope(
            note_durations,
            slur_groups,
            reference_peak=reference_peak,
            attack_frames=attack_frames,
            baseline=1.0,
        )

        note_starts = [0, 10, 18, 24]
        for idx in slur_groups[0]:
            start = note_starts[idx]
            self.assertAlmostEqual(envelope[start], reference_peak, places=6)

        self.assertEqual(envelope[note_starts[0]], 1.0)
        self.assertLessEqual(max(envelope), reference_peak + 1e-6)


class TestCodaTailDurations(unittest.TestCase):
    """Tests for coda tail duration adjustment."""

    def test_coda_tail_steals_from_vowel(self):
        durations = [5, 4, 3]
        coda_tails = [{"vowel_idx": 1, "coda_start": 2, "coda_len": 1, "tail_frames": 2}]
        adjusted = _apply_coda_tail_durations(durations, coda_tails, tail_frames=2)

        self.assertEqual(sum(adjusted), sum(durations))
        self.assertEqual(adjusted[2], 2)
        self.assertEqual(adjusted[1], 5)


class TestSaveAudio(unittest.TestCase):
    """Tests for save_audio API."""
    
    def setUp(self):
        OUTPUT_DIR.mkdir(exist_ok=True)
        self.output_file = OUTPUT_DIR / "test_output.wav"
        if self.output_file.exists():
            self.output_file.unlink()
    
    def test_save_audio_creates_file(self):
        """save_audio should create a WAV file."""
        import numpy as np
        waveform = np.sin(np.linspace(0, 100, 44100)).tolist()  # 1 second sine wave
        
        result = save_audio(waveform, self.output_file, sample_rate=44100)
        
        self.assertTrue(Path(result["path"]).exists())
        self.assertGreater(result["duration_seconds"], 0)
    
    def test_save_audio_returns_metadata(self):
        """save_audio should return path, duration, sample_rate."""
        import numpy as np
        waveform = np.zeros(44100).tolist()
        
        result = save_audio(waveform, self.output_file, sample_rate=44100)
        
        self.assertIn("path", result)
        self.assertIn("duration_seconds", result)
        self.assertIn("sample_rate", result)


if __name__ == "__main__":
    unittest.main()
