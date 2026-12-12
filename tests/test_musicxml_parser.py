from __future__ import annotations

import unittest
from pathlib import Path
import tempfile

from src.musicxml import parse_musicxml
from src.musicxml.part_reference import resolve_part_reference
from src.musicxml.parser import parse_musicxml_with_summary


TEST_XML = (
    Path(__file__).resolve().parents[1]
    / "assets"
    / "test_data"
    / "amazing-grace-satb-verse1.xml"
)
TEST_CHRISTMAS_MXL = (
    Path(__file__).resolve().parents[1]
    / "assets"
    / "test_data"
    / "all-i-want-for-christmas-is-you-mariah-carey.mxl"
)
TEST_SOLFEGE_MXL = (
    Path(__file__).resolve().parents[1]
    / "assets"
    / "test_data"
    / "amazing-grace-solfege.mxl"
)


def _three_soprano_score(part_names: tuple[str, str, str] = ("Soprano",) * 3) -> str:
    pitches = ("C", "D", "E")
    part_list = "\n".join(
        f'    <score-part id="P{index}"><part-name>{name}</part-name></score-part>'
        for index, name in enumerate(part_names, start=1)
    )
    parts = "\n".join(
        f'''  <part id="P{index}"><measure number="1">
    <attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time></attributes>
    <note><pitch><step>{pitch}</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note>
  </measure></part>'''
        for index, pitch in enumerate(pitches, start=1)
    )
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
{part_list}
  </part-list>
{parts}
</score-partwise>'''


class MusicXmlParserTests(unittest.TestCase):
    def test_same_named_sopranos_have_unique_ids_in_parser_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "three-sopranos.xml"
            path.write_text(_three_soprano_score(), encoding="utf-8")
            parsed = parse_musicxml(path, lyrics_only=False)
            summarized, summary = parse_musicxml_with_summary(path, lyrics_only=False)

        expected_ids = ["Soprano", "Soprano (2)", "Soprano (3)"]
        expected_raw_ids = ["P1", "P2", "P3"]
        for score in (parsed, summarized):
            self.assertEqual([part.part_id for part in score.parts], expected_ids)
            self.assertEqual([part.raw_part_id for part in score.parts], expected_raw_ids)
            self.assertEqual([part.part_name for part in score.parts], ["Soprano"] * 3)
        self.assertEqual([part["part_id"] for part in summary["parts"]], expected_ids)
        self.assertEqual([part["raw_part_id"] for part in summary["parts"]], expected_raw_ids)

    def test_selects_second_same_named_soprano_by_unique_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "three-sopranos.xml"
            path.write_text(_three_soprano_score(), encoding="utf-8")
            selected = parse_musicxml(path, part_id="Soprano (2)", lyrics_only=False)

        self.assertEqual(len(selected.parts), 1)
        self.assertEqual(selected.parts[0].part_id, "Soprano (2)")
        self.assertEqual(selected.parts[0].raw_part_id, "P2")
        self.assertEqual([note.pitch_midi for note in selected.parts[0].notes], [62.0])

    def test_duplicate_name_skips_an_existing_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "reserved-suffix.xml"
            path.write_text(
                _three_soprano_score(("Soprano", "Soprano", "Soprano (2)")),
                encoding="utf-8",
            )
            parsed = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(
            [part.part_id for part in parsed.parts],
            ["Soprano", "Soprano (3)", "Soprano (2)"],
        )

    def test_ambiguous_stored_summary_part_id_is_rejected(self) -> None:
        score = {"parts": [
            {"part_id": "Soprano", "raw_part_id": "P1"},
            {"part_id": "Soprano", "raw_part_id": "P2"},
        ]}
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            resolve_part_reference(part_id="Soprano", score=score)

    def test_summary_includes_duration_weighted_part_pitch_range(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list><score-part id="P1"><part-name>Part 1</part-name></score-part></part-list>
  <part id="P1"><measure number="1">
    <attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note>
    <note><pitch><step>E</step><octave>4</octave></pitch><duration>6</duration><type>whole</type><dot/></note>
    <note><pitch><step>G</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note>
  </measure></part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "weighted-range.xml"
            path.write_text(xml, encoding="utf-8")
            _, summary = parse_musicxml_with_summary(path)

        pitch_range = summary["parts"][0]["pitch_range"]
        self.assertEqual(
            pitch_range,
            {
                "lowest_midi": 60.0,
                "highest_midi": 67.0,
                "lowest_note": "C4",
                "highest_note": "G4",
                "tessitura_low_midi": 60.0,
                "tessitura_center_midi": 64.0,
                "tessitura_high_midi": 67.0,
                "tessitura_low_note": "C4",
                "tessitura_center_note": "E4",
                "tessitura_high_note": "G4",
                "method": "duration_weighted_p10_p50_p90_quarter_length",
            },
        )

    def test_summary_allows_unpitched_percussion_without_pitch_range(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list><score-part id="P1"><part-name>Drumset</part-name></score-part></part-list>
  <part id="P1"><measure number="1">
    <attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time></attributes>
    <note><unpitched><display-step>C</display-step><display-octave>5</display-octave></unpitched><duration>1</duration><type>quarter</type></note>
  </measure></part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "unpitched-percussion.xml"
            path.write_text(xml, encoding="utf-8")
            _, summary = parse_musicxml_with_summary(path)

        self.assertEqual(summary["parts"][0]["note_count"], 1)
        self.assertIsNone(summary["parts"][0]["pitch_range"])

    def test_summary_includes_bounded_lyric_samples_per_part_and_verse(self) -> None:
        _, summary = parse_musicxml_with_summary(TEST_SOLFEGE_MXL)
        soprano = next(part for part in summary["parts"] if part["part_id"] == "Soprano")

        verses = {
            entry["verse_number"]: entry["sample"]
            for entry in soprano["lyric_verses"]
        }
        self.assertEqual(list(verses), ["1", "2", "3"])
        self.assertTrue(all(len(sample) <= 20 for sample in verses.values()))
        self.assertEqual(
            verses["3"][:6],
            ["sol", "doh", "mi", "re", "doh", "mi"],
        )
        self.assertEqual(len(verses["3"]), 20)
        self.assertNotIn("+", verses["3"])

    def test_parse_basic(self) -> None:
        score = parse_musicxml(TEST_XML)
        self.assertEqual(score.title, "Amazing Grace— How Sweet the Sound")
        self.assertEqual(len(score.parts), 2)
        self.assertGreater(len(score.tempos), 0)
        self.assertEqual(score.tempos[0].bpm, 120.0)
        self.assertEqual(score.parts[0].part_name, "SOPRANO ALTO")

    def test_offsets_use_absolute_beats(self) -> None:
        score = parse_musicxml(TEST_XML)
        part = score.parts[0]
        offsets = [event.offset_beats for event in part.notes]
        self.assertTrue(all(b >= a for a, b in zip(offsets, offsets[1:])))
        self.assertGreater(offsets[-1], offsets[0])

    def test_lyrics_only_filters_primary_part(self) -> None:
        score = parse_musicxml(TEST_XML, lyrics_only=True)
        part = score.parts[0]
        self.assertGreater(len(part.notes), 0)
        self.assertEqual(part.notes[0].lyric, "1.A")
        self.assertTrue(all(event.lyric is not None for event in part.notes))

    def test_strips_redundant_whitespace_separated_verse_label(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list><score-part id="P1"><part-name>Voice</part-name></score-part></part-list>
  <part id="P1"><measure number="1">
    <attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
    <note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration><type>whole</type>
      <lyric number="1"><text>1.&#160;每</text></lyric>
    </note>
  </measure></part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "numbered-chinese-lyric.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(score.parts[0].notes[0].lyric, "每")

    def test_slur_notes_use_plus_marker(self) -> None:
        score = parse_musicxml(TEST_XML, lyrics_only=True)
        part = score.parts[0]
        slur_notes = [event for event in part.notes if event.lyric == "+"]
        self.assertTrue(slur_notes)
        for event in slur_notes:
            self.assertTrue(event.lyric_is_extended)
        ing_notes = [
            event for event in part.notes
            if event.lyric and event.lyric.lower() == "ing"
        ]
        self.assertTrue(ing_notes)
        ing_note = ing_notes[0]
        ing_end = ing_note.offset_beats + ing_note.duration_beats
        matches = [
            event for event in part.notes
            if event.lyric == "+"
            and event.voice == ing_note.voice
            and abs(event.offset_beats - ing_end) < 1e-6
        ]
        self.assertTrue(matches)

    def test_lyrics_only_keeps_non_lyric_parts(self) -> None:
        score = parse_musicxml(TEST_XML, lyrics_only=True, part_index=1)
        part = score.parts[0]
        self.assertGreater(len(part.notes), 0)
        self.assertTrue(any(event.lyric is None for event in part.notes))

    def test_tie_type_extraction(self) -> None:
        score = parse_musicxml(TEST_XML)
        part = score.parts[0]
        tie_types = [event.tie_type for event in part.notes if event.tie_type is not None]
        self.assertTrue(tie_types)
        self.assertIn("start", tie_types)

    def test_dot_count_extraction(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Voice</part-name></score-part>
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
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "dotted.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(score.parts[0].notes[0].dot_count, 1)

    def test_keep_rests_includes_rest_events(self) -> None:
        score = parse_musicxml(TEST_XML, keep_rests=True)
        part = score.parts[0]
        self.assertTrue(any(event.is_rest for event in part.notes))
        offsets = [event.offset_beats for event in part.notes]
        self.assertTrue(all(b >= a for a, b in zip(offsets, offsets[1:])))

    def test_keep_rests_false_excludes_rests(self) -> None:
        score = parse_musicxml(TEST_XML, keep_rests=False)
        part = score.parts[0]
        self.assertFalse(any(event.is_rest for event in part.notes))

    def test_tempo_offsets_use_absolute_beats_in_mxl(self) -> None:
        score = parse_musicxml(TEST_CHRISTMAS_MXL)
        tempos = list(score.tempos)
        self.assertGreaterEqual(len(tempos), 2)
        self.assertAlmostEqual(tempos[0].offset_beats, 0.0, places=6)
        self.assertAlmostEqual(tempos[0].bpm, 69.0, places=6)
        tempo_148 = [event for event in tempos if abs(event.bpm - 148.0) < 1e-6]
        self.assertTrue(tempo_148, "Expected a 148 BPM tempo event.")
        self.assertAlmostEqual(tempo_148[0].offset_beats, 40.0, places=6)

    def test_harmony_symbols_do_not_become_note_events(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 2.0 Partwise//EN" "http://www.musicxml.org/dtds/partwise.dtd">
<score-partwise version="2.0">
  <part-list>
    <score-part id="P1">
      <part-name>Voice</part-name>
    </score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <harmony>
        <root><root-step>C</root-step></root>
        <kind text="">major</kind>
      </harmony>
      <note>
        <pitch><step>C</step><octave>4</octave></pitch>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
        <lyric><text>Hello</text></lyric>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "harmony-symbol.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(len(score.parts), 1)
        notes = [event for event in score.parts[0].notes if not event.is_rest]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].pitch_midi, 60.0)
        self.assertEqual(notes[0].lyric, "Hello")

    def test_raw_xml_voice_fallback_applies_when_music21_voice_context_missing(self) -> None:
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
        <pitch><step>C</step><octave>4</octave></pitch>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
        <lyric><text>la</text></lyric>
      </note>
    </measure>
    <measure number="2">
      <note>
        <rest/>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "single-voice.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, keep_rests=True, lyrics_only=False)

        self.assertEqual(len(score.parts), 1)
        voices = {event.voice for event in score.parts[0].notes}
        self.assertEqual(voices, {"1"})

    def test_raw_xml_voice_fallback_skips_multi_voice_parts(self) -> None:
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
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>4</octave></pitch>
        <duration>2</duration>
        <voice>1</voice>
        <type>half</type>
      </note>
      <backup><duration>2</duration></backup>
      <note>
        <pitch><step>E</step><octave>3</octave></pitch>
        <duration>2</duration>
        <voice>2</voice>
        <type>half</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "multi-voice.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, keep_rests=False, lyrics_only=False)

        self.assertEqual(len(score.parts), 1)
        voices = {event.voice for event in score.parts[0].notes}
        self.assertEqual(voices, {"1", "2"})

    def test_single_voice_bar_does_not_take_an_earlier_bars_voice(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Bass</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>F</sign><line>4</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>3</octave></pitch>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
      </note>
    </measure>
    <measure number="2">
      <note>
        <pitch><step>D</step><octave>3</octave></pitch>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
      </note>
      <backup><duration>4</duration></backup>
      <note>
        <rest/>
        <duration>4</duration>
        <voice>2</voice>
        <type>whole</type>
      </note>
    </measure>
    <measure number="3">
      <note>
        <pitch><step>E</step><octave>3</octave></pitch>
        <duration>4</duration>
        <voice>1</voice>
        <type>whole</type>
      </note>
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "stray-voice-rest.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, keep_rests=True, lyrics_only=False)

        voices = {
            (event.measure_number, event.is_rest): event.voice
            for event in score.parts[0].notes
        }
        # Bar 3 has no voice of its own in music21; it must not borrow bar 2's
        # voice 2 (the stray rest), which made one sung line look like two.
        self.assertEqual(voices[(2, False)], "1")
        self.assertEqual(voices[(2, True)], "2")
        self.assertEqual(voices[(1, False)], "1")
        self.assertEqual(voices[(3, False)], "1")

    def test_note_under_another_voices_held_syllable_extends_it(self) -> None:
        def note(step: str, octave: int, duration: int, voice: str, kind: str, lyric: str = "") -> str:
            text = (
                f"<lyric number=\"1\"><syllabic>single</syllabic><text>{lyric}</text></lyric>"
                if lyric else ""
            )
            return (
                f"<note><pitch><step>{step}</step><octave>{octave}</octave></pitch>"
                f"<duration>{duration}</duration><voice>{voice}</voice><type>{kind}</type>{text}</note>"
            )

        backup = "<backup><duration>4</duration></backup>"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Women</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      {note("E", 5, 4, "1", "whole", "la")}{backup}{note("C", 5, 2, "2", "half")}{note("B", 4, 2, "2", "half")}
    </measure>
    <measure number="2">
      {note("E", 5, 2, "1", "half", "da")}{note("D", 5, 2, "1", "half", "di")}{backup}{note("C", 5, 1, "2", "quarter")}{note("B", 4, 1, "2", "quarter")}{note("A", 4, 1, "2", "quarter")}{note("G", 4, 1, "2", "quarter")}
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "held-syllable.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, keep_rests=True, lyrics_only=False)

        voice_two = {
            event.offset_beats: event.lyric
            for event in score.parts[0].notes
            if event.voice == "2"
        }
        # Voice 1 holds a syllable over voice 2's later notes ("+"); where
        # voice 1 starts a syllable with voice 2, the note is left for the
        # lane to read that word.
        self.assertEqual(
            voice_two,
            {0.0: None, 2.0: "+", 4.0: None, 5.0: "+", 6.0: None, 7.0: "+"},
        )

    def test_note_after_its_own_rest_does_not_carry_on_a_held_syllable(self) -> None:
        def note(step: str, octave: int, voice: str, lyric: str = "", duration: int = 1) -> str:
            text = (
                f"<lyric number=\"1\"><syllabic>single</syllabic><text>{lyric}</text></lyric>"
                if lyric else ""
            )
            kind = {1: "quarter", 4: "whole"}[duration]
            return (
                f"<note><pitch><step>{step}</step><octave>{octave}</octave></pitch>"
                f"<duration>{duration}</duration><voice>{voice}</voice><type>{kind}</type>{text}</note>"
            )

        rest = "<note><rest/><duration>1</duration><voice>2</voice><type>quarter</type></note>"
        gap = "<forward><duration>1</duration><voice>2</voice></forward>"
        backup = "<backup><duration>4</duration></backup>"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Women</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      {note("E", 5, "1", "la", 4)}{backup}{note("C", 5, "2")}{rest}{note("B", 4, "2")}{note("A", 4, "2")}
    </measure>
    <measure number="2">
      {note("E", 5, "1", "da", 4)}{backup}{gap}{note("G", 4, "2")}{note("F", 4, "2")}{note("E", 4, "2")}
    </measure>
  </part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "rest-under-held-syllable.xml"
            path.write_text(xml, encoding="utf-8")
            score = parse_musicxml(path, keep_rests=True, lyrics_only=False)

        voice_two = {
            event.offset_beats: event.lyric
            for event in score.parts[0].notes
            if event.voice == "2" and not event.is_rest
        }
        # Voice 1 holds "la" and "da" over the whole bar. A rest (beat 1) or a
        # gap (beat 4) in voice 2 ends its word, so the note after it has none;
        # the notes that follow voice 2's own note still carry it on ("+").
        self.assertEqual(
            voice_two,
            {0.0: None, 2.0: None, 3.0: "+", 5.0: None, 6.0: "+", 7.0: "+"},
        )

    def test_lyric_selection_maps_derived_parts_after_staff_expansion(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1"><part-name>Soprano</part-name></score-part>
    <score-part id="P2"><part-name>Piano</part-name></score-part>
    <score-part id="P_DERIVED_1"><part-name>Soprano - voice part 1 (Derived)</part-name></score-part>
    <score-part id="P_DERIVED_2"><part-name>Soprano - voice part 2 (Derived)</part-name></score-part>
  </part-list>
  <part id="P1"><measure number="1"><attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>source</text></lyric></note></measure></part>
  <part id="P2"><measure number="1"><attributes><divisions>1</divisions><staves>2</staves><time><beats>1</beats><beat-type>4</beat-type></time><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type><staff>1</staff></note><backup><duration>1</duration></backup><note><pitch><step>C</step><octave>3</octave></pitch><duration>1</duration><type>quarter</type><staff>2</staff><lyric><text>piano</text></lyric></note></measure></part>
  <part id="P_DERIVED_1"><measure number="1"><attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes><note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>high</text></lyric></note></measure></part>
  <part id="P_DERIVED_2"><measure number="1"><attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes><note><pitch><step>B</step><octave>3</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>low</text></lyric></note></measure></part>
</score-partwise>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "derived-with-piano.xml"
            path.write_text(xml, encoding="utf-8")
            _parsed, summary = parse_musicxml_with_summary(path)
            derived_index = next(
                index
                for index, part in enumerate(summary["parts"])
                if part["part_name"] == "Soprano - voice part 2 (Derived)"
            )
            selection = summary["parts"][derived_index]["lyric_selections"][0]
            selected = parse_musicxml(path, lyric_selection=selection, lyrics_only=False)
            reference = resolve_part_reference(
                source_path=path, part_id=summary["parts"][derived_index]["part_id"]
            )
            with self.assertRaises(ValueError):
                resolve_part_reference(source_path=path, part_id="P_DERIVED_2")

        self.assertEqual(summary["parts"][derived_index]["raw_part_id"], "P_DERIVED_2")
        self.assertEqual(selected.parts[derived_index].raw_part_id, "P_DERIVED_2")
        self.assertEqual(selection["number"], "1")
        self.assertEqual(
            [event.lyric for event in selected.parts[derived_index].notes], ["low"]
        )
        self.assertEqual(reference.raw_part_id, "P_DERIVED_2")
        self.assertEqual(reference.raw_part_index, 3)
        self.assertEqual(reference.parser_part_index, derived_index)

    def test_part_reference_maps_expanded_part_without_unique_name(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P5"><part-name>Keyboard</part-name></score-part>
    <score-part id="P9"><part-name>Keyboard</part-name></score-part>
  </part-list>
  <part id="P5"><measure number="1"><attributes><divisions>1</divisions><staves>2</staves><time><beats>1</beats><beat-type>4</beat-type></time><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes><note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><staff>1</staff></note><backup><duration>1</duration></backup><note><pitch><step>C</step><octave>3</octave></pitch><duration>1</duration><type>quarter</type><staff>2</staff></note></measure></part>
  <part id="P9"><measure number="1"><attributes><divisions>1</divisions><time><beats>1</beats><beat-type>4</beat-type></time></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure></part>
</score-partwise>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "duplicate-names.xml"
            path.write_text(xml, encoding="utf-8")
            parsed = parse_musicxml(path, lyrics_only=False)
            expanded_index = next(
                index
                for index, part in enumerate(parsed.parts)
                if part.part_id != "P5" and part.part_id.startswith("P5")
            )
            reference = resolve_part_reference(
                source_path=path, part_id=parsed.parts[expanded_index].part_id
            )

        self.assertEqual(reference.raw_part_id, "P5")
        self.assertEqual(reference.parser_part_index, expanded_index)

    def test_title_is_the_printed_title_not_the_hidden_work_title(self) -> None:
        """A file made from another score's file can keep that score's <work-title>, while the
        title box on its page shows the real title. The singer sees the printed one."""
        def xml(credits: str) -> str:
            return f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <work><work-title>Another Made-up Tune</work-title></work>
  {credits}
  <part-list><score-part id="P1"><part-name>Voice</part-name></score-part></part-list>
  <part id="P1"><measure number="1"><attributes><divisions>1</divisions></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure></part>
</score-partwise>"""

        printed = ("<credit page='1'><credit-type>title</credit-type>"
                   "<credit-words>Made-up Tune</credit-words></credit>")
        for credits, title in ((printed, "Made-up Tune"), ("", "Another Made-up Tune")):
            with self.subTest(title=title), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "titled.xml"
                path.write_text(xml(credits), encoding="utf-8")
                parsed = parse_musicxml(path, lyrics_only=False)
                score_data, summary = parse_musicxml_with_summary(path, lyrics_only=False)

                self.assertEqual(parsed.title, title)
                self.assertEqual(score_data.title, title)
                self.assertEqual(summary["title"], title)

    def test_duplicate_part_names_keep_distinct_raw_musicxml_ids(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P10"><part-name>Drumset</part-name></score-part>
    <score-part id="P11"><part-name>Drumset</part-name></score-part>
  </part-list>
  <part id="P10"><measure number="1"><attributes><divisions>1</divisions></attributes><note><unpitched><display-step>C</display-step><display-octave>5</display-octave></unpitched><duration>1</duration><type>quarter</type></note></measure></part>
  <part id="P11"><measure number="1"><attributes><divisions>1</divisions></attributes><note><unpitched><display-step>D</display-step><display-octave>5</display-octave></unpitched><duration>1</duration><type>quarter</type></note></measure></part>
</score-partwise>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "duplicate-drumsets.xml"
            path.write_text(xml, encoding="utf-8")
            parsed = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(
            [part.raw_part_id for part in parsed.parts],
            ["P10", "P11"],
        )
        self.assertEqual(
            [part.part_id for part in parsed.parts],
            ["Drumset", "Drumset (2)"],
        )

    def test_unnamed_parts_keep_raw_musicxml_ids(self) -> None:
        for with_instrument in (True, False):
            with self.subTest(with_instrument=with_instrument), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "unnamed-parts.xml"
                path.write_text(unnamed_parts_xml(with_instrument=with_instrument), encoding="utf-8")
                parsed = parse_musicxml(path, lyrics_only=False)
                _, summary = parse_musicxml_with_summary(path, lyrics_only=False)

                self.assertEqual([part.raw_part_id for part in parsed.parts], ["P1", "P2"])
                self.assertEqual([part["raw_part_id"] for part in summary["parts"]], ["P1", "P2"])
                self.assertEqual([len(part["lyric_selections"]) for part in summary["parts"]], [1, 1])
                # Named and identified as the score viewer labels them, not after
                # the instrument or by a per-run music21 object ID.
                for parts in (
                    [(part.part_id, part.part_name) for part in parsed.parts],
                    [(part["part_id"], part["part_name"]) for part in summary["parts"]],
                ):
                    self.assertEqual(parts, [("Instr. P1", "Instr. P1"), ("Instr. P2", "Instr. P2")])

    def test_unnamed_two_staff_part_keeps_its_staff_ids(self) -> None:
        def staff_note(step: str, octave: int, staff: int) -> str:
            return (
                f"<note><pitch><step>{step}</step><octave>{octave}</octave></pitch>"
                f"<duration>4</duration><voice>{staff}</voice><type>whole</type>"
                f"<staff>{staff}</staff></note>"
            )

        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1"><part-list>'
            '<score-part id="P1"><part-name/></score-part></part-list><part id="P1">'
            '<measure number="1"><attributes><divisions>1</divisions>'
            "<time><beats>4</beats><beat-type>4</beat-type></time><staves>2</staves>"
            '<clef number="1"><sign>G</sign><line>2</line></clef>'
            '<clef number="2"><sign>F</sign><line>4</line></clef></attributes>'
            f'{staff_note("C", 5, 1)}<backup><duration>4</duration></backup>{staff_note("C", 3, 2)}'
            "</measure></part></score-partwise>"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "unnamed-two-staff.xml"
            path.write_text(xml, encoding="utf-8")
            parsed = parse_musicxml(path, lyrics_only=False)

        self.assertEqual(
            [(part.part_id, part.raw_part_id, part.part_name) for part in parsed.parts],
            [("P1-Staff1", "P1", "Instr. P1"), ("P1-Staff2", "P1", "Instr. P1")],
        )


def unnamed_parts_xml(*, with_instrument: bool) -> str:
    """Two parts with an empty part name, as some exporters write them."""

    def score_part(part_id: str) -> str:
        instrument = (
            f'<score-instrument id="{part_id}-I1"><instrument-name>Piano</instrument-name>'
            "</score-instrument>"
            if with_instrument
            else ""
        )
        return f'<score-part id="{part_id}"><part-name/>{instrument}</score-part>'

    def part(part_id: str, step: str) -> str:
        return (
            f'<part id="{part_id}"><measure number="1"><attributes><divisions>1</divisions>'
            "<time><beats>1</beats><beat-type>4</beat-type></time></attributes>"
            f"<note><pitch><step>{step}</step><octave>4</octave></pitch><duration>1</duration>"
            '<type>quarter</type><lyric number="1"><text>la</text></lyric></note></measure></part>'
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1"><part-list>'
        f'{score_part("P1")}{score_part("P2")}</part-list>{part("P1", "C")}{part("P2", "E")}'
        "</score-partwise>"
    )


if __name__ == "__main__":
    unittest.main()
