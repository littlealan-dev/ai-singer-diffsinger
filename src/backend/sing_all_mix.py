"""Offline Sing All mix planning and rendering, independent of job storage."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import ffmpeg
import mido
import numpy as np
import pyloudnorm as pyln

from src.backend.reverb import DRY, ReverbSetting
from src.backend.reverb_audio import apply_room


VOCAL_REF_LUFS = -23.0
FULL_INSTRUMENTS_DB = -6.0
PART_DOMINANT_INSTRUMENTS_DB = -12.0
TARGET_LUFS = -16.0
PEAK_LIMIT_DB = -1.0
MAX_LIMITING_DB = 3.0
MAX_VOCAL_GAIN_DB = 12.0
MAX_INSTRUMENT_GAIN_DB = 18.0
RELEASE_TAIL_SECONDS = 1.0


@dataclass(frozen=True)
class Stem:
    name: str
    audio: np.ndarray


@dataclass(frozen=True)
class TrackSound:
    bank: int
    program: int


@dataclass(frozen=True)
class TakeRef:
    part_id: str
    part_name: str
    mode: Literal["lyrics", "solfege"]


@dataclass(frozen=True)
class PlannedMix:
    kind: Literal["full", "part"]
    mode: Literal["lyrics", "solfege"]
    part_id: str | None
    file_name: str


def _stereo(audio: np.ndarray) -> np.ndarray:
    data = np.asarray(audio, dtype=np.float32)
    if data.ndim == 1:
        return np.repeat(data[:, None], 2, axis=1)
    if data.ndim == 2 and data.shape[1] == 1:
        return np.repeat(data, 2, axis=1)
    if data.ndim == 2 and data.shape[1] == 2:
        return data
    raise ValueError("Audio must be mono or stereo.")


def lufs(audio: np.ndarray, sample_rate: int) -> float | None:
    """Measure stereo BS.1770 integrated loudness; silence and short clips have none."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive.")
    data = _stereo(audio)
    if data.shape[0] < int(np.ceil(0.4 * sample_rate)):
        return None
    try:
        result = float(pyln.Meter(sample_rate).integrated_loudness(data))
    except ValueError:
        return None
    return result if np.isfinite(result) else None


def vocal_gain_db(measured_lufs: float | None) -> float | None:
    """Return the reference-level gain for a measured vocal."""
    return None if measured_lufs is None else min(VOCAL_REF_LUFS - measured_lufs, MAX_VOCAL_GAIN_DB)


def limit(
    audio: np.ndarray, sample_rate: int, peak_db: float = PEAK_LIMIT_DB
) -> np.ndarray:
    """Apply ffmpeg's lookahead limiter without its automatic makeup gain."""
    data = _stereo(audio)
    if not len(data):
        return data.copy()
    threshold = float(10 ** (peak_db / 20))
    if not 0.0625 <= threshold <= 1:
        raise ValueError("peak_db is outside ffmpeg alimiter's supported range.")
    raw, _ = (
        ffmpeg.input("pipe:", format="f32le", ac=2, ar=sample_rate)
        .filter("alimiter", limit=threshold, level=0, latency=1)
        .output("pipe:", format="f32le", acodec="pcm_f32le", ac=2, ar=sample_rate)
        .run(input=data.tobytes(), capture_stdout=True, capture_stderr=True)
    )
    rendered = np.frombuffer(raw, dtype=np.float32).reshape((-1, 2))
    if len(rendered) < len(data):
        rendered = np.pad(rendered, ((0, len(data) - len(rendered)), (0, 0)))
    return np.clip(rendered[:len(data)], -threshold, threshold).astype(np.float32)


def _peak_db(audio: np.ndarray) -> float:
    peak = float(np.max(np.abs(audio), initial=0))
    return float(20 * np.log10(peak)) if peak else float("-inf")


def balanced_mix(
    vocals: list[Stem], instruments: np.ndarray | None,
    instruments_db: float, sample_rate: int, reverb: ReverbSetting = DRY,
) -> tuple[np.ndarray, dict]:
    """Balance stems, add the room, bring the mix toward the target, and limit its peaks."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive.")
    vocal_data = [_stereo(stem.audio) for stem in vocals]
    instrument_data = _stereo(instruments) if instruments is not None else None
    length = max(
        [len(data) for data in vocal_data] +
        ([len(instrument_data)] if instrument_data is not None else [0])
    )
    vocal_bus = np.zeros((length, 2), dtype=np.float32)
    vocal_stats: list[dict] = []
    for stem, data in zip(vocals, vocal_data):
        measured = lufs(data, sample_rate)
        gain_db = vocal_gain_db(measured)
        vocal_stats.append({
            "name": stem.name, "lufs": measured, "gain_db": gain_db,
            "dropped": gain_db is None,
        })
        if gain_db is not None:
            vocal_bus[:len(data)] += data * np.float32(10 ** (gain_db / 20))

    mix = vocal_bus.copy()
    instrument_stats = None
    if instrument_data is not None:
        padded = np.zeros_like(mix)
        padded[:len(instrument_data)] = instrument_data
        # A sample-wise threshold selects just the sung passages. The loudness
        # meter integrates those passages rather than a loud instrumental intro.
        sung = np.max(np.abs(vocal_bus), axis=1) > 10 ** (-50 / 20)
        selected = padded[sung] if int(np.count_nonzero(sung)) >= 3 * sample_rate else padded
        measured = lufs(selected, sample_rate)
        vocal_level = lufs(vocal_bus, sample_rate)
        gain_db = None if measured is None else (
            min(vocal_level + instruments_db - measured, MAX_INSTRUMENT_GAIN_DB)
            if vocal_level is not None else 0.0
        )
        instrument_stats = {"lufs": measured, "gain_db": gain_db}
        if gain_db is not None:
            mix += padded * np.float32(10 ** (gain_db / 20))

    mix = apply_room(mix, sample_rate, reverb)
    measured_mix = lufs(mix, sample_rate)
    limiting_db = 0.0
    if measured_mix is not None:
        gain_db = TARGET_LUFS - measured_mix
        overshoot = max(0.0, _peak_db(mix) + gain_db - PEAK_LIMIT_DB)
        if overshoot > MAX_LIMITING_DB:
            gain_db -= overshoot - MAX_LIMITING_DB
            limiting_db = MAX_LIMITING_DB
        else:
            limiting_db = overshoot
        mix *= np.float32(10 ** (gain_db / 20))
    result = limit(mix, sample_rate, PEAK_LIMIT_DB)
    return result, {
        "vocals": vocal_stats,
        "instruments": instrument_stats,
        "mix": {
            "lufs": lufs(result, sample_rate),
            "peak_db": _peak_db(result),
            "limiting_db": limiting_db,
        },
    }


def _note_tracks(midi: mido.MidiFile, sounds: list[TrackSound | None]) -> list[int]:
    """The indexes of the note-bearing tracks, one for each sound, in order."""
    note_tracks = [
        index for index, track in enumerate(midi.tracks)
        if any(message.type == "note_on" and message.velocity for message in track)
    ]
    if len(sounds) != len(note_tracks):
        raise ValueError(
            f"Expected {len(note_tracks)} sounds for note-bearing tracks, got {len(sounds)}."
        )
    return note_tracks


def midi_with_sounds(
    data: bytes, score_sounds: list[TrackSound | None], sounds: list[TrackSound | None],
) -> bytes:
    """The MIDI file with the player's instruments in place of the score's.

    Parts with the same instrument share a channel, and a channel has one
    program. So a changed track moves to a channel that no other part uses.
    """
    if sounds == score_sounds:
        return data
    midi = mido.MidiFile(file=io.BytesIO(data))
    changed = {
        index: sound
        for index, before, sound in zip(_note_tracks(midi, sounds), score_sounds, sounds)
        if sound is not None and sound != before
    }

    def channels_of(index: int) -> list[int]:
        return [message.channel for message in midi.tracks[index] if hasattr(message, "channel")]

    used = {channel for index in range(len(midi.tracks)) if index not in changed
            for channel in channels_of(index)}
    free = [channel for channel in range(16) if channel != 9 and channel not in used]
    moved: dict[tuple[int, int], int] = {}
    for index, sound in changed.items():
        old = channels_of(index)[0]
        if sound.bank == 128:
            channel = 9
        else:
            # The staves of one part stay together on one channel.
            key = (old, sound.program)
            if key not in moved:
                moved[key] = free.pop(0) if free else old
            channel = moved[key]
        track = mido.MidiTrack([mido.Message("program_change", channel=channel, program=sound.program)])
        waited = 0
        for message in midi.tracks[index]:
            waited += message.time
            if message.type == "program_change":
                continue
            fields = {"channel": channel} if hasattr(message, "channel") else {}
            track.append(message.copy(time=waited, **fields))
            waited = 0
        midi.tracks[index] = track
    output = io.BytesIO()
    midi.save(file=output)
    return output.getvalue()


def render_instruments(
    midi_path: Path, soundfont_path: Path, sample_rate: int,
    sounds: list[TrackSound | None],
) -> np.ndarray:
    """Render MIDI track events directly through an in-process FluidSynth."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive.")
    midi = mido.MidiFile(str(midi_path))
    note_tracks = _note_tracks(midi, sounds)
    if len(note_tracks) > 256:
        raise ValueError("FluidSynth supports at most 256 distinct track sounds.")
    for sound in sounds:
        if sound is not None and (sound.bank not in {0, 128} or not 0 <= sound.program <= 127):
            raise ValueError("TrackSound needs bank 0 or 128 and program 0–127.")

    events: list[tuple[int, int, mido.Message]] = []
    for track_index, track in enumerate(midi.tracks):
        tick = 0
        for message in track:
            tick += message.time
            events.append((tick, track_index, message))
    events.sort(key=lambda event: (event[0], event[1]))

    if all(sound is None for sound in sounds):
        # FluidSynth's 16-bit output is dithered, including when every track
        # is muted. Return exact silence with the same MIDI-clock length.
        tempo = 500_000
        tick = 0
        elapsed = 0.0
        for event_tick, _, message in events:
            elapsed += mido.tick2second(event_tick - tick, midi.ticks_per_beat, tempo)
            tick = event_tick
            if message.type == "set_tempo":
                tempo = message.tempo
        length = round(elapsed * sample_rate) + round(RELEASE_TAIL_SECONDS * sample_rate)
        return np.zeros((length, 2), dtype=np.float32)

    import fluidsynth  # Deliberately optional for the API and pure mix tests.

    # The MIDI's channel and program are not the player's chosen sound. Give
    # each note-bearing track a private channel so simultaneous tracks cannot
    # change each other's bank or program.
    track_sounds = dict(zip(note_tracks, sounds))
    percussion_track = next(
        (track for track in note_tracks if track_sounds[track] is not None
         and track_sounds[track].bank == 128), None
    )
    track_channels = {percussion_track: 9} if percussion_track is not None else {}
    available_channels = [channel for channel in range(256) if channel != 9]
    if percussion_track is None:
        available_channels.append(9)
    for track in note_tracks:
        if track not in track_channels:
            track_channels[track] = available_channels.pop(0)

    synth = fluidsynth.Synth(samplerate=sample_rate)
    output: list[np.ndarray] = []
    try:
        sfid = synth.sfload(str(soundfont_path))
        if sfid < 0:
            raise ValueError(f"Could not load soundfont: {soundfont_path}")
        for track_index, channel in track_channels.items():
            sound = track_sounds[track_index]
            if sound is not None:
                synth.program_select(channel, sfid, 0, 0)
                synth.bank_select(channel, sound.bank)
                synth.program_change(channel, sound.program)

        def pull(frames: int) -> None:
            while frames > 0:
                count = min(frames, 8192)
                output.append(
                    synth.get_samples(count).reshape((-1, 2)).astype(np.float32) / 32768
                )
                frames -= count

        tempo = 500_000
        tick = 0
        elapsed = 0.0
        cursor = 0
        for event_tick, track_index, message in events:
            elapsed += mido.tick2second(event_tick - tick, midi.ticks_per_beat, tempo)
            tick = event_tick
            position = round(elapsed * sample_rate)
            pull(position - cursor)
            cursor = position
            if message.type == "set_tempo":
                tempo = message.tempo
                continue
            if track_index not in track_channels or track_sounds[track_index] is None or message.is_meta:
                continue
            channel = track_channels[track_index]
            if message.type == "note_on":
                if message.velocity:
                    synth.noteon(channel, message.note, message.velocity)
                else:
                    synth.noteoff(channel, message.note)
            elif message.type == "note_off":
                synth.noteoff(channel, message.note)
            elif message.type == "control_change":
                synth.cc(channel, message.control, message.value)
            elif message.type == "pitchwheel":
                synth.pitch_bend(channel, message.pitch)
        pull(round(RELEASE_TAIL_SECONDS * sample_rate))
    finally:
        synth.delete()
    return np.concatenate(output, axis=0) if output else np.zeros((0, 2), dtype=np.float32)


def _file_part_name(part_name: str, part_id: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", part_name).strip(" .")
    return name or part_id


def plan_mixes(
    takes: list[TakeRef], mixes: Literal["all", "full", "none"],
    instruments_sound: bool,
) -> list[PlannedMix]:
    """Plan full mixes, then each distinct part for lyrics before solfège."""
    if mixes not in {"all", "full", "none"}:
        raise ValueError("mixes must be all, full, or none.")
    if mixes == "none":
        return []
    plan: list[PlannedMix] = []
    for mode in ("lyrics", "solfege"):
        in_mode = [take for take in takes if take.mode == mode]
        if not in_mode:
            continue
        file_mode = "solfège" if mode == "solfege" else mode
        plan.append(PlannedMix("full", mode, None, f"Full mix ({file_mode}).mp3"))
        if mixes == "all" and instruments_sound:
            seen: set[str] = set()
            for take in in_mode:
                if take.part_id in seen:
                    continue
                seen.add(take.part_id)
                name = _file_part_name(take.part_name, take.part_id)
                plan.append(PlannedMix("part", mode, take.part_id, f"{name} ({file_mode}).mp3"))
    return plan


def write_mp3(audio: np.ndarray, sample_rate: int, path: Path) -> None:
    """Encode an already balanced stereo mix through ffmpeg."""
    data = _stereo(audio)
    path.parent.mkdir(parents=True, exist_ok=True)
    (
        ffmpeg.input("pipe:", format="f32le", ac=2, ar=sample_rate)
        .output(str(path), acodec="libmp3lame", audio_bitrate="192k", format="mp3")
        .overwrite_output()
        .run(input=data.tobytes(), capture_stdout=True, capture_stderr=True)
    )
