"""The Song ZIP with the player's instruments: its mixes, MIDI file, price and reuse."""

import asyncio
import io
import json
import zipfile
from pathlib import Path

import mido
import numpy as np
import pytest

from src.backend import sing_all_package as package
from src.backend.reverb import ReverbSetting
from src.backend.sing_all_mix import TrackSound, midi_with_sounds
from tests.test_song_zip import workspace  # noqa: F401 - pytest fixture

ROOT_NAME = "Practice - Sing All/"
PIANO, ORGAN, FLUTE, STRINGS = 0, 19, 73, 48


def _midi(*tracks):
    """One track for each (channel, program or None); each plays its own note."""
    midi = mido.MidiFile(type=1)
    midi.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=600000)]))
    for index, (channel, program) in enumerate(tracks):
        track = mido.MidiTrack([mido.MetaMessage("track_name", name=f"Track {index}")])
        if program is not None:
            # The score's MIDI names each program twice.
            track.append(mido.Message("program_change", channel=channel, program=program))
            track.append(mido.Message("program_change", channel=channel, program=program, time=5))
        track.append(mido.Message("control_change", channel=channel, control=7, value=90))
        track.append(mido.Message("note_on", channel=channel, note=60 + index, velocity=90, time=10))
        track.append(mido.Message("note_off", channel=channel, note=60 + index, time=480))
        midi.tracks.append(track)
    output = io.BytesIO()
    midi.save(file=output)
    return output.getvalue()


def _heard(data):
    """What a music program plays: each note with its time, channel and that channel's program."""
    programs, notes = {}, []
    events = []
    for index, track in enumerate(mido.MidiFile(file=io.BytesIO(data)).tracks):
        tick = 0
        for message in track:
            tick += message.time
            events.append((tick, index, message))
    for tick, _, message in sorted(events, key=lambda event: event[:2]):
        if message.type == "program_change":
            programs[message.channel] = message.program
        elif message.type == "note_on" and message.velocity:
            notes.append((message.note, tick, message.channel))
    return {note: (tick, "kit" if channel == 9 else "melodic", programs.get(channel))
            for note, tick, channel in notes}


def _part(key, program, **fields):
    return {"eligible": True, "raw_part_id": key, "playback_preset": {"bank": 0, "program": program}, **fields}


def _row(key, program, **fields):
    return {"rawPartId": key, "gmProgram": program, "muted": False, "volume": 0.65, "unassigned": False, **fields}


def _orchestra(w):
    """A piano on two staves, a second piano on the same channel, a flute and a part with no sound."""
    w.state.score_summary["performance_midi"] = {"instrumental_parts": [
        _part("piano", PIANO), _part("piano", PIANO), _part("piano-2", PIANO), _part("flute", FLUTE),
        {"eligible": True, "raw_part_id": "unknown", "program_source": "user_assignable"}]}
    source = _midi((1, PIANO), (1, PIANO), (1, PIANO), (2, FLUTE), (3, None))
    for repeats in (False, True):
        key = package._midi_key(repeats)
        path = w.directory / f"{key}.mid"
        path.write_bytes(source)
        w.state.files[key] = str(path)
    return source


async def _build(w):
    quote = await w.quote()
    status, _ = await w.start(quote)
    return quote, (await w.work(quote) if status == 202 else w.export(quote["export_id"]).get().to_dict())


def _zip_midi(record):
    with zipfile.ZipFile(record["zipPath"]) as archive:
        return archive.read(f"{ROOT_NAME}4 Instrumentals/Practice.mid")


def test_each_track_has_the_players_instrument_or_the_scores():
    summary = {"performance_midi": {"instrumental_parts": [
        _part("piano", PIANO), _part("piano", 7), _part("flute", FLUTE),
        {"eligible": False, "raw_part_id": "voice"},
        {"eligible": True, "raw_part_id": "drums", "percussion": True},
        {"eligible": True, "raw_part_id": "unknown", "program_source": "user_assignable"},
        {"eligible": True, "raw_part_id": "kit", "program_source": "user_assignable", "percussion": True}]}}
    score = [TrackSound(0, 0), TrackSound(0, 0), TrackSound(0, 73), TrackSound(128, 0), None, None]
    assert package.track_sounds(summary) == package.track_sounds(summary, []) == score
    unchanged = [_row("piano", PIANO), _row("flute", FLUTE), _row("drums", 0),
                 _row("unknown", 0, unassigned=True), _row("kit", 0, unassigned=True)]
    assert package.track_sounds(summary, unchanged) == score
    assert package.track_sounds(summary, [
        _row("piano", ORGAN), _row("drums", 40), _row("unknown", STRINGS), _row("kit", 16),
        _row("gone", 5), _row(None, 6)]) == [
        TrackSound(0, ORGAN), TrackSound(0, ORGAN), TrackSound(0, 73), TrackSound(128, 40),
        TrackSound(0, STRINGS), TrackSound(128, 16)]


def test_the_midi_file_changes_only_the_chosen_instruments():
    score = [TrackSound(0, PIANO)] * 3 + [TrackSound(0, FLUTE), None, TrackSound(128, 0)]
    source = _midi((1, PIANO), (1, PIANO), (1, PIANO), (2, FLUTE), (3, None), (9, 0))
    assert midi_with_sounds(source, score, list(score)) == source

    chosen = [TrackSound(0, ORGAN), TrackSound(0, ORGAN), TrackSound(0, PIANO), TrackSound(0, FLUTE),
              TrackSound(0, STRINGS), TrackSound(128, 40)]
    before, after = _heard(source), _heard(midi_with_sounds(source, score, chosen))
    assert {note: tick for note, (tick, *_) in after.items()} == {note: tick for note, (tick, *_) in before.items()}
    # The second piano shares the first one's channel in the score's file, and stays a piano.
    assert [after[note][1:] for note in sorted(after)] == [
        ("melodic", ORGAN), ("melodic", ORGAN), ("melodic", PIANO), ("melodic", FLUTE),
        ("melodic", STRINGS), ("kit", 40)]


def test_changing_every_instrument_of_a_large_score_keeps_each_ones_sound():
    programs = list(range(15))
    channels = [channel for channel in range(16) if channel != 9]
    source = _midi(*zip(channels, programs))
    chosen = [TrackSound(0, program + 50) for program in programs]
    after = _heard(midi_with_sounds(source, [TrackSound(0, program) for program in programs], chosen))
    assert [after[note][2] for note in sorted(after)] == [program + 50 for program in programs]


@pytest.mark.parametrize("key, program, sounds", [
    ("piano", ORGAN, [[0, ORGAN], [0, ORGAN], [0, PIANO], [0, FLUTE], None]),
    ("piano-2", ORGAN, [[0, PIANO], [0, PIANO], [0, ORGAN], [0, FLUTE], None]),
    ("flute", STRINGS, [[0, PIANO], [0, PIANO], [0, PIANO], [0, STRINGS], None]),
    ("unknown", STRINGS, [[0, PIANO], [0, PIANO], [0, PIANO], [0, FLUTE], [0, STRINGS]]),
])
def test_changing_any_one_instrument_makes_a_new_zip_and_changing_it_back_is_free(
        workspace, monkeypatch, key, program, sounds):  # noqa: F811
    w = workspace
    source = _orchestra(w)
    w.parent([w.take("Soprano", "P1"), w.take("Alto", "P2")])
    rows = [_row("piano", PIANO), _row("piano-2", PIANO), _row("flute", FLUTE), _row("unknown", 0, unassigned=True)]
    w.player["instruments"] = rows
    rendered = []

    def render(_path, _soundfont, _rate, used):
        rendered.append([[sound.bank, sound.program] if sound else None for sound in used])
        return np.full((16000, 2), 0.012, dtype=np.float32)

    monkeypatch.setattr(package, "render_instruments", render)

    async def scenario():
        first, record = await _build(w)
        assert first["credits"] == 3
        assert _zip_midi(record) == source

        # Volume, mute and solo are the mixer's only.
        w.player["instruments"] = [{**row, "volume": 0.1, "muted": True, "solo": True} for row in rows]
        assert (await w.quote())["state"] == "ready"

        w.player["instruments"] = [_row(key, program) if row["rawPartId"] == key else row for row in rows]
        changed, record = await _build(w)
        assert changed["credits"] == 3 and changed["manifest_hash"] != first["manifest_hash"]
        assert json.loads(record["manifest"])["sounds"] == rendered[-1] == sounds
        heard = _heard(_zip_midi(record))
        assert [heard[60 + index][2] for index, sound in enumerate(sounds) if sound] == [
            sound[1] for sound in sounds if sound]

        w.player["instruments"] = rows
        assert {name: (await w.quote())[name] for name in ("state", "credits")} == {"state": "ready", "credits": 0}

    asyncio.run(scenario())


def test_a_sing_alls_own_mixes_are_reused_only_with_the_scores_instruments(workspace):  # noqa: F811
    w = workspace
    _orchestra(w)
    w.parent([w.take("Soprano", "P1")], mixes="all")

    async def scenario():
        assert (await w.quote())["credits"] == 0
        w.player["instruments"] = [_row("flute", STRINGS)]
        assert (await w.quote())["credits"] == 2

    asyncio.run(scenario())


def test_choosing_the_only_instruments_sound_adds_the_part_mixes(workspace):  # noqa: F811
    w = workspace
    _orchestra(w)
    w.state.score_summary["performance_midi"]["instrumental_parts"] = [
        {"eligible": True, "raw_part_id": "unknown", "program_source": "user_assignable"}]
    Path(w.state.files[package._midi_key(False)]).write_bytes(_midi((1, None)))
    w.parent([w.take("Soprano", "P1")])

    async def scenario():
        assert (await w.quote())["credits"] == 1
        w.player["instruments"] = [_row("unknown", STRINGS)]
        assert (await w.quote())["credits"] == 2

    asyncio.run(scenario())


def test_a_change_after_the_quote_needs_a_new_quote_and_one_after_the_start_does_not(workspace):  # noqa: F811
    w = workspace
    _orchestra(w)
    w.parent([w.take("Soprano", "P1")])
    w.player["reverb"] = ReverbSetting(space="church", amount_percent=40).stored()

    async def scenario():
        old = await w.quote()
        w.player["instruments"] = [_row("flute", STRINGS)]
        status, answer = await w.start(old)
        assert status == 409 and answer["manifest_hash"] != old["manifest_hash"]
        assert (await w.start(answer))[0] == 202
        w.player["instruments"] = [_row("flute", ORGAN)]
        record = await w.work(answer)
        assert json.loads(record["manifest"])["sounds"][3] == [0, STRINGS]
        assert _heard(_zip_midi(record))[63][2] == STRINGS

    asyncio.run(scenario())
