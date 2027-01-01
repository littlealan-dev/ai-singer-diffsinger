from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from music21 import converter, midi, tempo

from src.musicxml.performance_midi import (
    PERFORMANCE_MIDI_VERSION,
    STAFF_POSITION_DRUM_KEYS,
    build_instrumental_performance_midis,
)


PIANO_REPEAT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1">
      <part-name>Piano</part-name>
      <score-instrument id="P1-I1"><instrument-name>Acoustic Grand Piano</instrument-name></score-instrument>
      <midi-instrument id="P1-I1"><midi-channel>1</midi-channel><midi-program>1</midi-program></midi-instrument>
    </score-part>
    <score-part id="P2"><part-name>Voice</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1"><attributes><divisions>1</divisions></attributes><direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>88</per-minute></metronome></direction-type><sound tempo="88"/></direction><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure>
    <measure number="2"><note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note><barline location="right"><repeat direction="backward"/></barline></measure>
  </part>
  <part id="P2">
    <measure number="1"><attributes><divisions>1</divisions></attributes><note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>sing</text></lyric></note></measure>
    <measure number="2"><note><pitch><step>D</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>now</text></lyric></note></measure>
  </part>
</score-partwise>"""


# Both endings are numbered 1, so music21 finds no played order for the repeat.
PIANO_DUPLICATE_ENDING_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1">
      <part-name>Piano</part-name>
      <score-instrument id="P1-I1"><instrument-name>Acoustic Grand Piano</instrument-name></score-instrument>
      <midi-instrument id="P1-I1"><midi-channel>1</midi-channel><midi-program>1</midi-program></midi-instrument>
    </score-part>
  </part-list>
  <part id="P1">
    <measure number="1"><attributes><divisions>1</divisions></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure>
    <measure number="2"><barline location="left"><ending number="1" type="start"/></barline><note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note><barline location="right"><ending number="1" type="stop"/><repeat direction="backward"/></barline></measure>
    <measure number="3"><barline location="left"><ending number="1" type="start"/></barline><note><pitch><step>E</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note><barline location="right"><ending number="1" type="discontinue"/></barline></measure>
  </part>
</score-partwise>"""


VOCAL_TEMPO_MAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1">
      <part-name>Piano</part-name>
      <score-instrument id="P1-I1"><instrument-name>Acoustic Grand Piano</instrument-name></score-instrument>
      <midi-instrument id="P1-I1"><midi-channel>1</midi-channel><midi-program>1</midi-program></midi-instrument>
    </score-part>
    <score-part id="P2"><part-name>Voice</part-name></score-part>
  </part-list>
  <part id="P1">
    <measure number="1"><attributes><divisions>1</divisions></attributes><note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure>
    <measure number="2"><note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure>
    <measure number="3"><note><pitch><step>E</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note></measure>
  </part>
  <part id="P2">
    <measure number="1"><attributes><divisions>1</divisions></attributes><direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>77</per-minute></metronome></direction-type><sound tempo="77"/></direction><note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>sing</text></lyric></note></measure>
    <measure number="2"><direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>112</per-minute></metronome></direction-type><sound tempo="112"/></direction><note><pitch><step>D</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>with</text></lyric></note></measure>
    <measure number="3"><direction placement="above"><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>165</per-minute></metronome></direction-type><sound tempo="165"/></direction><note><pitch><step>E</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type><lyric><text>music</text></lyric></note></measure>
  </part>
</score-partwise>"""


PERCUSSION_ROUTE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="3.1">
  <part-list>
    <score-part id="P1">
      <part-name>Drumset</part-name>
      <score-instrument id="P1-I36"><instrument-name>Acoustic Bass Drum</instrument-name></score-instrument>
      <score-instrument id="P1-I38"><instrument-name>Acoustic Snare</instrument-name></score-instrument>
      <score-instrument id="P1-I42"><instrument-name>Closed Hi-Hat</instrument-name></score-instrument>
      <midi-instrument id="P1-I36"><midi-channel>10</midi-channel><midi-unpitched>37</midi-unpitched></midi-instrument>
      <midi-instrument id="P1-I38"><midi-channel>10</midi-channel><midi-unpitched>39</midi-unpitched></midi-instrument>
      <midi-instrument id="P1-I42"><midi-channel>10</midi-channel><midi-unpitched>43</midi-unpitched></midi-instrument>
    </score-part>
  </part-list>
  <part id="P1">
    <measure number="1">
      <attributes><divisions>1</divisions></attributes>
      <note><unpitched><display-step>F</display-step><display-octave>4</display-octave></unpitched><duration>1</duration><type>quarter</type><instrument id="P1-I36"/></note>
      <note><unpitched><display-step>C</display-step><display-octave>5</display-octave></unpitched><duration>1</duration><type>quarter</type><instrument id="P1-I38"/></note>
      <note><unpitched><display-step>G</display-step><display-octave>5</display-octave></unpitched><duration>1</duration><type>quarter</type><instrument id="P1-I42"/></note>
    </measure>
  </part>
</score-partwise>"""


@pytest.mark.parametrize("has_lyrics", [True, False])
def test_vocal_role_overrides_oboe_preset_in_both_midi_orders(tmp_path: Path, has_lyrics: bool) -> None:
    xml = PIANO_REPEAT_XML.replace(
        '<score-part id="P2"><part-name>Voice</part-name></score-part>',
        '''<score-part id="P2"><part-name>Voice</part-name>
        <score-instrument id="P2-I1"><instrument-name>Stimme</instrument-name>
        <instrument-sound>voice.vocals</instrument-sound></score-instrument>
        <midi-instrument id="P2-I1"><midi-channel>2</midi-channel>
        <midi-program>69</midi-program></midi-instrument></score-part>''',
    )
    if not has_lyrics:
        xml = xml.replace('<lyric><text>sing</text></lyric>', '').replace('<lyric><text>now</text></lyric>', '')
    source = tmp_path / "vocal-oboe.musicxml"
    source.write_text(xml, encoding="utf-8")
    written, expanded = tmp_path / "written.mid", tmp_path / "expanded.mid"
    result = build_instrumental_performance_midis(
        source, original_output_path=written, expanded_output_path=expanded,
    )
    piano, vocal = result["instrumental_parts"]
    assert piano["eligible"] is True
    assert vocal["eligible"] is False
    assert vocal["midi_program"] == 68  # Preserve preset facts; do not rewrite source.
    assert "explicitly declares a vocal part" in vocal["diagnostic"]
    assert source.read_text(encoding="utf-8") == xml
    # The source notes/lyrics remain available to vocal synthesis.
    original = converter.parse(str(source))
    assert len(original.parts[1].recurse().notes) == 2
    assert bool(original.parts[1].recurse().notes[0].lyrics) is has_lyrics
    for path, expected_notes in [(written, 2), (expanded, 4)]:
        mf = midi.MidiFile()
        mf.open(str(path))
        mf.read()
        mf.close()
        assert [event.data for track in mf.tracks for event in track.events
                if event.type == midi.MetaEvents.SEQUENCE_TRACK_NAME] == [b"Piano"]
        assert sum(1 for track in mf.tracks for event in track.events
                   if event.type == midi.ChannelVoiceMessages.NOTE_ON and event.velocity > 0) == expected_notes


def test_builds_written_and_expanded_instrumental_midis() -> None:
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source = root / "score.musicxml"
        source.write_text(PIANO_REPEAT_XML)
        written = root / "written.mid"
        expanded = root / "expanded.mid"

        result = build_instrumental_performance_midis(
            source,
            original_output_path=written,
            expanded_output_path=expanded,
        )

        assert result["has_instrumental_parts"] is True
        assert result["original_midi_available"] is True
        assert result["expanded_midi_available"] is True
        assert written.read_bytes().startswith(b"MThd")
        assert expanded.read_bytes().startswith(b"MThd")
        assert written.read_bytes() != expanded.read_bytes()
        for midi_path in (written, expanded):
            midi_score = converter.parse(str(midi_path))
            tempos = list(midi_score.recurse().getElementsByClass(tempo.MetronomeMark))
            assert tempos[0].getQuarterBPM() == 88
        piano, voice = result["instrumental_parts"]
        assert piano["eligible"] is True
        assert piano["midi_program"] == 0
        assert voice["eligible"] is False
        assert "lyrics" in voice["diagnostic"]


def test_keeps_written_midi_when_repeats_cannot_be_expanded() -> None:
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source = root / "score.musicxml"
        source.write_text(PIANO_DUPLICATE_ENDING_XML)
        written = root / "written.mid"
        expanded = root / "expanded.mid"

        result = build_instrumental_performance_midis(
            source,
            original_output_path=written,
            expanded_output_path=expanded,
        )

        assert result["original_midi_available"] is True
        assert result["expanded_midi_available"] is False
        assert result["diagnostic"] is None
        assert written.read_bytes().startswith(b"MThd")
        assert not expanded.exists()


def test_preserves_per_note_musicxml_percussion_routes() -> None:
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source = root / "drumset.musicxml"
        source.write_text(PERCUSSION_ROUTE_XML, encoding="utf-8")
        written = root / "written.mid"
        build_instrumental_performance_midis(
            source,
            original_output_path=written,
            expanded_output_path=root / "expanded.mid",
        )

        midi_file = midi.MidiFile()
        midi_file.open(str(written))
        midi_file.read()
        midi_file.close()

    note_pitches = [
        event.pitch
        for track in midi_file.tracks
        for event in track.events
        if event.type == midi.ChannelVoiceMessages.NOTE_ON
        and event.velocity > 0
        and event.channel == 10
    ]
    assert note_pitches == [36, 38, 42]


DRUM_KIT = '<midi-instrument id="D-I1"><midi-channel>10</midi-channel></midi-instrument>'


def _drum_pitches(tmp_path: Path, notes, *, declaration: str = "", attributes: str = "") -> list[int]:
    """The MIDI keys a drum part plays. Each note is (place, notehead, its instrument)."""
    score_notes = "".join(
        f"<note><unpitched><display-step>{place[0]}</display-step><display-octave>{place[1]}</display-octave>"
        "</unpitched><duration>1</duration>"
        + (f'<instrument id="{instrument_id}"/>' if instrument_id else "")
        + "<type>quarter</type>"
        + (f"<notehead>{notehead}</notehead>" if notehead else "")
        + "</note>"
        for place, notehead, instrument_id in notes
    )
    source = tmp_path / "drums.musicxml"
    source.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="4.0">'
        '<part-list><score-part id="D"><part-name>Drum Set</part-name>'
        '<score-instrument id="D-I1"><instrument-name>Drum Set</instrument-name></score-instrument>'
        f'{declaration}</score-part></part-list><part id="D"><measure number="1">'
        f"<attributes><divisions>1</divisions><time><beats>{len(notes)}</beats><beat-type>4</beat-type></time>"
        f"<clef><sign>percussion</sign></clef>{attributes}</attributes>"
        f"{score_notes}</measure></part></score-partwise>",
        encoding="utf-8",
    )
    output = tmp_path / "drums.mid"
    result = build_instrumental_performance_midis(
        source, original_output_path=output, expanded_output_path=tmp_path / "drums-expanded.mid"
    )
    assert result["original_midi_available"] is True
    midi_file = midi.MidiFile()
    midi_file.open(str(output))
    midi_file.read()
    midi_file.close()
    played = [
        event for track in midi_file.tracks for event in track.events
        if event.type == midi.ChannelVoiceMessages.NOTE_ON and event.velocity > 0
    ]
    if any(event.pitch in STAFF_POSITION_DRUM_KEYS.values() for event in played):
        # Another program plays the downloaded MIDI as drums on this channel only.
        assert {event.channel for event in played} == {10}
    return [event.pitch for event in played]


@pytest.mark.parametrize("declaration", ["", DRUM_KIT], ids=["no kit declared", "kit declared"])
@pytest.mark.parametrize("instrument_id", ["D-I1", None], ids=["named", "unnamed"])
def test_drums_without_numbers_are_read_from_the_staff(tmp_path, declaration, instrument_id) -> None:
    notes = [
        (place, head, instrument_id)
        for place, head in [("G5", "x"), ("C5", "x"), ("F4", None), ("C5", "normal"), ("B4", None), ("G4", None)]
    ]
    assert _drum_pitches(tmp_path, notes, declaration=declaration) == [42, 37, 36, 38, 45, 41]


def test_a_place_with_no_known_drum_keeps_music21s_sound(tmp_path) -> None:
    pitches = _drum_pitches(tmp_path, [("F4", None, None), ("C6", "x", None)], declaration=DRUM_KIT)
    assert pitches[0] == 36
    assert pitches[1] not in STAFF_POSITION_DRUM_KEYS.values()


def test_one_line_percussion_is_not_read_as_a_drum_kit(tmp_path) -> None:
    one_line = "<staff-details><staff-lines>1</staff-lines></staff-details>"
    assert 35 not in _drum_pitches(tmp_path, [("E4", None, None)], declaration=DRUM_KIT, attributes=one_line)


def test_the_scores_own_drum_numbers_win_and_the_staff_fills_the_rest(tmp_path) -> None:
    declaration = (
        '<score-instrument id="D-I2"><instrument-name>Cowbell</instrument-name></score-instrument>'
        + DRUM_KIT
        + '<midi-instrument id="D-I2"><midi-channel>10</midi-channel><midi-unpitched>57</midi-unpitched></midi-instrument>'
    )
    notes = [("F4", None, "D-I2"), ("F4", None, "D-I1"), ("C5", None, None)]
    assert _drum_pitches(tmp_path, notes, declaration=declaration) == [56, 36, 38]


def test_one_numbered_instrument_plays_notes_that_do_not_name_it(tmp_path) -> None:
    tambourine = (
        '<midi-instrument id="D-I1"><midi-channel>10</midi-channel><midi-unpitched>55</midi-unpitched></midi-instrument>'
    )
    assert _drum_pitches(tmp_path, [("F4", None, None), ("C5", None, None)], declaration=tambourine) == [54, 54]


def test_performance_midi_version_rebuilds_unassigned_drum_track() -> None:
    assert PERFORMANCE_MIDI_VERSION == 10


def test_preserves_vocal_owned_tempo_map_in_instrumental_midi() -> None:
    """The instrumental export must not fall back to the MIDI 120 BPM default."""
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source = root / "vocal-tempo.musicxml"
        source.write_text(VOCAL_TEMPO_MAP_XML, encoding="utf-8")
        written = root / "written.mid"
        build_instrumental_performance_midis(
            source,
            original_output_path=written,
            expanded_output_path=root / "expanded.mid",
        )

        midi_file = midi.MidiFile()
        midi_file.open(str(written))
        midi_file.read()
        midi_file.close()

    absolute_tick = 0
    tempo_events = []
    for delta, event in zip(midi_file.tracks[0].events[::2], midi_file.tracks[0].events[1::2]):
        absolute_tick += delta.time
        if event.type == midi.MetaEvents.SET_TEMPO:
            tempo_events.append(
                (absolute_tick, round(60_000_000 / int.from_bytes(event.data, byteorder="big")))
            )
    assert tempo_events == [(0, 77), (10080, 112), (20160, 165)]
