"""Written voice IDs survive single-voice measures and staff splitting."""

from src.api.preprocess_sheet import _lane_layout_evidence, build_sheet
from src.api.score import parse_score
from src.api.sing_all_estimate import quote_facts
from src.api.voice_parts import LaneCounts, sheet_lane_counts
from src.musicxml.parser import parse_musicxml


_BACKUP = "<backup><duration>4</duration></backup>"


def _note(step, voice, *, staff=None, chord=False, duration=4, word=None):
    kind = "whole" if duration == 4 else "half"
    pitch = f"<pitch><step>{step}</step><octave>4</octave></pitch>" if step else "<rest/>"
    return (
        "<note>" + ("<chord/>" if chord else "") + pitch
        + f"<duration>{duration}</duration>"
        + (f"<voice>{voice}</voice>" if voice is not None else "")
        + f"<type>{kind}</type>"
        + (f"<staff>{staff}</staff>" if staff else "")
        + (f"<lyric><text>{word}</text></lyric>" if word else "")
        + "</note>"
    )


def _score_file(tmp_path, bars, *, numbers=None, two_staves=False):
    path = tmp_path / "choir.xml"
    attributes = (
        "<attributes><divisions>1</divisions>"
        "<time><beats>4</beats><beat-type>4</beat-type></time>"
        + ("<staves>2</staves><clef number='1'><sign>G</sign><line>2</line></clef>"
           "<clef number='2'><sign>F</sign><line>4</line></clef>" if two_staves else "")
        + "</attributes>"
    )
    measures = "".join(
        f'<measure number="{number}">' + (attributes if index == 0 else "") + notes + "</measure>"
        for index, (number, notes) in enumerate(zip(numbers or range(1, len(bars) + 1), bars, strict=True))
    )
    path.write_text(
        '<score-partwise version="4.0"><part-list><score-part id="P1">'
        "<part-name>Choir</part-name></score-part></part-list>"
        f'<part id="P1">{measures}</part></score-partwise>', encoding="utf-8",
    )
    return path


def _two_voices():
    return _note("G", "1", word="one") + _BACKUP + _note("C", "2")


def _chord(voice, steps, *, duration=4):
    return "".join(_note(step, voice, chord=index > 0, duration=duration,
                         word="song" if index == 0 else None)
                   for index, step in enumerate(steps))


def _voice_parts(score):
    return score["voice_part_signals"]["parts"][0]["voice_part_id_to_source_voice_id"]


def _voices_by_bar(part):
    voices = {}
    for note in part.notes:
        if not note.is_rest:
            voices.setdefault(note.measure_number, set()).add(note.voice)
    return voices


def _sheet(score):
    context = {"target": {"part_id": score["parts"][0]["part_id"]}}
    return build_sheet(score, context)


def _lane_slots(sheet, lane, bar, kind):
    return [slot for slot in sheet.slots if slot.kind == kind and lane.lane_id in slot.lane_ids
            and slot.start_measure <= bar <= slot.end_measure]


def _lane_options(sheet, lane, bar, kind):
    prefix = f"{lane.lane_id}|"
    options = [option for slot in _lane_slots(sheet, lane, bar, kind) for option in slot.options]
    for slot_id, option in sheet.fixed.items():
        if slot_id.startswith(prefix) and slot_id.endswith(f"|{kind}"):
            start, end = map(int, slot_id.split("|")[-2].split("-"))
            if start <= bar <= end:
                options.append(option)
    return options


def _layout(score):
    counts = sheet_lane_counts(score, part_index=0, staff_scope="1")
    shared = max(counts.peak, counts.real_voices)
    evidence = _lane_layout_evidence(score, 0, "1", counts.peak, shared, counts.most)
    voices = _voice_parts(score)
    return counts, {voices[key]: value for key, value in evidence["voices"].items()}


def test_parser_keeps_chord_voice_across_alternating_bars(tmp_path):
    score = parse_score(_score_file(tmp_path, [_two_voices(), _chord("1", "GE")]))
    second = [note for note in score["parts"][0]["notes"] if note["measure_number"] == 2]
    assert {note["voice"] for note in second} == {"1"}
    assert set(_voice_parts(score).values()) == {"1", "2"}


def test_parser_does_not_borrow_previous_bars_voice(tmp_path):
    path = _score_file(tmp_path, [_two_voices(), _note("E", "1"), _note("D", "2")])
    part, = parse_musicxml(path, lyrics_only=False).parts
    assert _voices_by_bar(part) == {1: {"1", "2"}, 2: {"1"}, 3: {"2"}}


def test_parser_recovers_voice_on_its_own_staff(tmp_path):
    first = (_note("G", "1", staff=1) + _BACKUP + _note("E", "2", staff=1) + _BACKUP
             + _note("C", "5", staff=2) + _BACKUP + _note("D", "6", staff=2))
    second = _note("A", "1", staff=1) + _BACKUP + _note("F", "5", staff=2)
    third = _note("G", "2", staff=1) + _BACKUP + _note("E", "6", staff=2)
    path = _score_file(tmp_path, [first, second, third], two_staves=True)
    upper, lower = parse_musicxml(path, lyrics_only=False).parts
    assert _voices_by_bar(upper) == {1: {"1", "2"}, 2: {"1"}, 3: {"2"}}
    assert _voices_by_bar(lower) == {1: {"5", "6"}, 2: {"5"}, 3: {"6"}}


def test_parser_keeps_untagged_bar_distinct_from_tagged_bar(tmp_path):
    bars = [_two_voices(), _note("E", "1"), _note("D", None)]
    part, = parse_musicxml(_score_file(tmp_path, bars), lyrics_only=False).parts
    assert _voices_by_bar(part) == {1: {"1", "2"}, 2: {"1"}, 3: {None}}


def test_parser_maps_by_position_with_alphanumeric_bars(tmp_path):
    path = _score_file(tmp_path, [_two_voices(), _note("E", "2"), _note("D", "1")],
                       numbers=["1", "1a", "2"])
    part, = parse_musicxml(path, lyrics_only=False).parts
    assert [(note.pitch_step, note.voice) for note in part.notes if not note.is_rest] == [
        ("G", "1"), ("C", "2"), ("E", "2"), ("D", "1"),
    ]


def test_sheet_keeps_one_line_for_absent_voice(tmp_path):
    score = parse_score(_score_file(tmp_path, [_two_voices(), _note("E", "1", word="two")]))
    sheet = _sheet(score)
    ids = {voice: key for key, voice in _voice_parts(score).items()}
    lane = next(lane for lane in sheet.lanes if lane.source_voice_part_id == ids["2"])
    assert not _lane_options(sheet, lane, 2, "mode")
    assert _lane_slots(sheet, lane, 2, "unison_default")
    sources = _lane_options(sheet, lane, 2, "melody_source")
    assert [option.fields["melody_source"]["voice_part_id"] for option in sources] == [ids["1"]]


def test_written_rest_is_not_a_one_line_bar(tmp_path):
    score = parse_score(_score_file(tmp_path, [
        _two_voices(), _note("E", "1", word="two") + _BACKUP + _note(None, "2"),
        _note("F", "1", word="three"),
    ]))
    sheet = _sheet(score)
    ids = {voice: key for key, voice in _voice_parts(score).items()}
    lane = next(lane for lane in sheet.lanes if lane.source_voice_part_id == ids["2"])
    assert [option.option_id for option in _lane_options(sheet, lane, 2, "mode")] == ["rest"]
    assert not _lane_options(sheet, lane, 2, "one_line")
    assert _lane_options(sheet, lane, 3, "one_line")


def test_layout_and_quote_count_all_written_bars_and_pitch_range(tmp_path):
    first = _chord("1", "GE", duration=2) + _note("C", "2", duration=2)
    score = parse_score(_score_file(tmp_path, [first, _chord("1", "AG"),
                                              _chord("1", "BG"), _chord("1", "FE")]))
    counts, voices = _layout(score)
    assert counts == LaneCounts(peak=2, real_voices=2, most=3)
    assert {voice: info["bars"] for voice, info in voices.items()} == {"1": 4, "2": 1}
    staff, = quote_facts(score, score["score_summary"], [])["open_staffs"]
    assert sorted(info["bars"] for info in staff["evidence"]["voices"].values()) == [1, 4]
    assert [len(staff["rows_if"][layout]) for layout in ("shared", "separate")] == [2, 3]
    first_id = next(key for key, voice in _voice_parts(score).items() if voice == "1")
    first_voice = [row for row in staff["rows_if"]["separate"] if f":{first_id}:" in row["rowId"]]
    assert max(row["pitchRange"]["highest_midi"] for row in first_voice) == 71


def test_layout_counts_bigger_chord_in_written_single_voice(tmp_path):
    score = parse_score(_score_file(tmp_path, [_two_voices(), _chord("1", "AGE")]))
    counts, voices = _layout(score)
    assert counts == LaneCounts(peak=3, real_voices=2, most=4)
    assert voices["1"]["own_peak"] == 3


def test_layout_excludes_untagged_notes_from_written_voice_counts(tmp_path):
    score = parse_score(_score_file(tmp_path, [_two_voices(), _chord("1", "GE"), _chord(None, "AGE")]))
    counts, voices = _layout(score)
    assert set(voices) == {"1", "2"} and counts.real_voices == 2
    assert voices["1"]["bars"] == 2 and voices["1"]["own_peak"] == 2
    assert "_default" in _voice_parts(score).values()



def test_recovered_unpitched_event_does_not_break_chord_assignment(tmp_path):
    unpitched = _note("C", "1").replace(
        "<pitch><step>C</step><octave>4</octave></pitch>",
        "<unpitched><display-step>C</display-step><display-octave>4</display-octave></unpitched>",
    )
    score = parse_score(_score_file(tmp_path, [
        _two_voices(), unpitched, _chord("1", "GE") + _BACKUP + _note("C", "2"),
    ]))
    event, = [note for note in score["parts"][0]["notes"] if note["measure_number"] == 2]
    assert event["pitch_midi"] is None and event["voice"] == "1"
    sheet = _sheet(score)
    assert not sheet.issues and len(sheet.lanes) == 3
