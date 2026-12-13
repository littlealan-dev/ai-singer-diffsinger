"""Hidden notation (print-object="no") is kept in the parsed score, marked, and ignored."""

from __future__ import annotations

from copy import deepcopy
from xml.etree import ElementTree as ET

from src.api.preprocess_assembler import assemble_plan, first_option_choices
from src.api.preprocess_evidence import trim_musicxml
from src.api.preprocess_sheet import build_sheet
from src.api.score import _build_measure_chord_density, _build_measure_staff_voice_map
from src.api.voice_parts import preprocess_voice_parts
from src.musicxml.hidden_notation import is_hidden, visible_notes, xml_note_is_hidden
from tests.test_preprocess_sheet import _single_staff_score

_TYPES = {4: "whole", 2: "half", 1: "quarter"}


def _n(step, octave, duration, voice, *, chord=False, lyric=None, hidden=False):
    return (
        '<note' + (' print-object="no"' if hidden else '') + '>'
        + ('<chord/>' if chord else '')
        + f'<pitch><step>{step}</step><octave>{octave}</octave></pitch>'
        + f'<duration>{duration}</duration><voice>{voice}</voice><type>{_TYPES[duration]}</type>'
        + (f'<lyric><text>{lyric}</text></lyric>' if lyric else '') + '</note>'
    )


def _r(duration, voice, *, hidden):
    return (
        '<note' + (' print-object="no"' if hidden else '') + '><rest/>'
        + f'<duration>{duration}</duration><voice>{voice}</voice><type>{_TYPES[duration]}</type></note>'
    )


_BACKUP = '<backup><duration>4</duration></backup>'


def test_visible_notes_ignores_events_marked_hidden():
    notes = [{"pitch_midi": 60}, {"pitch_midi": 62, "is_hidden": True}, {"is_rest": True}]
    assert visible_notes(notes) == [{"pitch_midi": 60}, {"is_rest": True}]
    assert visible_notes(None) == []
    assert is_hidden(notes[1]) and not is_hidden(notes[0])
    assert xml_note_is_hidden(ET.fromstring('<note print-object="no"/>'))
    assert not xml_note_is_hidden(ET.fromstring('<note print-object="yes"/>'))


def test_parser_keeps_hidden_notes_rests_and_chord_members_marked(tmp_path):
    score = _single_staff_score(tmp_path, [
        # Bar 1: a printed C5 with a hidden chord member, over a hidden voice-2 rest.
        _n('C', 5, 4, '1', lyric='one') + _n('E', 4, 4, '1', chord=True, hidden=True)
        + _BACKUP + _r(4, '2', hidden=True),
        # Bar 2: a hidden note that carries a word, then a printed note without one.
        _n('G', 4, 2, '1', lyric='ghost', hidden=True) + _n('A', 4, 2, '1'),
    ])
    notes = score['parts'][0]['notes']
    hidden = [(note['measure_number'], note['is_rest'], note.get('pitch_step'))
              for note in notes if note.get('is_hidden')]
    assert sorted(hidden, key=str) == sorted([(1, False, 'E'), (1, True, None), (2, False, 'G')], key=str)
    printed = visible_notes(notes)
    c5, = [note for note in printed if note['measure_number'] == 1]
    assert (c5['pitch_step'], c5['lyric']) == ('C', 'one')
    # Only one chord member is printed: it is not a chord.
    assert c5['chord_group_id'] is None
    a4, = [note for note in printed if note['measure_number'] == 2]
    # The hidden word is not read, so the printed note after it holds nothing.
    assert a4['lyric'] is None
    assert all(not note.get('is_hidden') for note in printed)
    summary_part = score['score_summary']['parts'][0]
    assert summary_part['note_count'] == 2


def test_raw_voice_and_chord_counts_skip_hidden_notes(tmp_path):
    _single_staff_score(tmp_path, [
        _n('C', 5, 4, '1', lyric='one') + _n('E', 4, 4, '1', chord=True, hidden=True)
        + _BACKUP + _n('G', 4, 4, '2', hidden=True),
    ])
    xml_path = tmp_path / 'synthetic.xml'
    density, = _build_measure_chord_density(xml_path)
    assert density['measures'][0]['max_simultaneous_notes'] == 1
    voices, = _build_measure_staff_voice_map(xml_path)
    assert voices['measures'][0]['all_svs'] == [{'staff': '1', 'voice': '1'}]


def test_chooser_evidence_shows_hidden_notes_as_unprinted(tmp_path):
    score = _single_staff_score(tmp_path, [
        _n('C', 5, 4, '1', lyric='one') + _BACKUP + _r(4, '2', hidden=True),
    ])
    root = ET.fromstring(trim_musicxml(score, ['P1'], {1}))
    notes = [element for element in root.iter() if element.tag.rsplit('}', 1)[-1] == 'note']
    assert [note.get('print-object') for note in notes] == [None, 'no']


def _shared_stem_score(tmp_path, *, hidden):
    """Voice 2 writes only its own notes; elsewhere it is the lower chord note of voice 1.

    Bar 1 is the shape of "O Come, All Ye Faithful": the alto's notes on beats
    1 and 4 are inside voice 1's chords, and voice 2 fills those beats with rests.
    """
    return _single_staff_score(tmp_path, [
        _n('G', 4, 2, '1', lyric='come') + _n('D', 4, 2, '1', chord=True)
        + _n('D', 4, 1, '1', lyric='all')
        + _n('G', 4, 1, '1', lyric='ye') + _n('D', 4, 1, '1', chord=True)
        + _BACKUP
        + _r(2, '2', hidden=hidden) + _n('D', 4, 1, '2') + _r(1, '2', hidden=hidden),
        _n('A', 4, 4, '1', lyric='faith') + _n('E', 4, 4, '1', chord=True),
    ])


def _lanes(score):
    sheet = build_sheet(score, {'target': {'part_id': score['parts'][0]['part_id']}})
    plan = assemble_plan(sheet, first_option_choices(sheet), score=score)
    result = preprocess_voice_parts(deepcopy(score), request={'plan': plan})
    assert result['status'] == 'ready', result.get('section_quality_issues') or result
    parts = result['score']['parts']
    return [
        [(note['measure_number'], note['pitch_step'], note.get('lyric'))
         for note in parts[target['appended_part_ref']['part_index']]['notes']
         if not note.get('is_rest')]
        for target in result['targets']
    ]


def test_hidden_rests_do_not_hide_the_lower_voice_in_shared_chords(tmp_path):
    upper, lower = _lanes(_shared_stem_score(tmp_path, hidden=True))
    assert upper == [(1, 'G', 'come'), (1, 'D', 'all'), (1, 'G', 'ye'), (2, 'A', 'faith')]
    assert lower == [(1, 'D', 'come'), (1, 'D', 'all'), (1, 'D', 'ye'), (2, 'E', 'faith')]


def test_printed_rests_still_rest_the_lower_voice(tmp_path):
    _, lower = _lanes(_shared_stem_score(tmp_path, hidden=False))
    assert lower == [(1, 'D', 'all'), (2, 'E', 'faith')]
