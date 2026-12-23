"""Generate the room sounds (stereo impulse responses) of the score player's Reverb (SIG-258).

Every room is synthesised here from a fixed seed: no recording is used, so nothing needs a
licence. The player and the server read the same bytes. They are written twice, once where the
website serves them and once where the backend package reads them; tests check both copies.

    python scripts/reverb/generate_rooms.py [--out DIR]

A room = pre-delay + a few early reflections + a dense tail. The tail is noise split into
frequency bands, each fading at its own rate: in a real room the treble dies first.

v1 was approved by ear on 2026-12-23 and is frozen: tests/test_reverb.py pins it. To retune a room,
add a new version.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

VERSION = "v1"
MASTER_RATE = 48_000
RATES = (48_000, 44_100)
ROOT = Path(__file__).resolve().parents[2]
DESTINATIONS = (ROOT / "src" / "backend" / "reverb_rooms" / VERSION, ROOT / "ui" / "public" / "reverb" / VERSION)

# Band centres, and how long each band rings compared with the room's stated decay.
BANDS_HZ = np.array([125, 250, 500, 1000, 2000, 4000, 8000, 16000], dtype=float)


@dataclass(frozen=True)
class Room:
    seed: int
    decay_seconds: float        # time for the middle of the range (500-1000 Hz) to fall by 60 dB
    pre_delay_seconds: float
    early_seconds: float        # how long the separate reflections last
    early_count: int
    early_share: float          # share of the room's energy in those reflections
    build_seconds: float        # how long the dense tail takes to reach full level
    wet_gain_db: float          # energy of the whole room at 100%, next to the direct sound
    band_decay: tuple[float, ...]
    band_level_db: tuple[float, ...]


ROOMS = {
    "studio": Room(2581, 0.55, 0.009, 0.040, 14, 0.42, 0.006, -4.0,
                   (0.90, 0.95, 1.00, 1.00, 0.92, 0.80, 0.62, 0.45),
                   (-9, -4, -1, 0, 0, -1, -4, -10)),
    "concert_hall": Room(2582, 1.85, 0.024, 0.085, 22, 0.24, 0.022, -2.0,
                         (1.10, 1.06, 1.00, 1.00, 0.88, 0.66, 0.42, 0.26),
                         (-10, -4, 0, 0, -1, -3, -7, -14)),
    "church": Room(2583, 3.05, 0.036, 0.110, 24, 0.15, 0.035, -1.0,
                   (1.08, 1.06, 1.00, 1.00, 0.82, 0.56, 0.32, 0.18),
                   (-11, -5, 0, 0, -1, -4, -9, -17)),
    "cathedral": Room(2584, 4.90, 0.055, 0.150, 26, 0.08, 0.060, 0.0,
                      (1.06, 1.05, 1.00, 1.00, 0.76, 0.46, 0.25, 0.14),
                      (-12, -6, 0, 0, -2, -5, -11, -20)),
}


def _band_weights(freqs: np.ndarray) -> np.ndarray:
    """One smooth weight per band; at every frequency their squares add up to 1."""
    position = np.interp(np.log2(np.maximum(freqs, 1.0)), np.log2(BANDS_HZ), np.arange(len(BANDS_HZ)))
    distance = np.abs(position[None, :] - np.arange(len(BANDS_HZ))[:, None])
    return np.where(distance < 1, np.cos(np.minimum(distance, 1) * np.pi / 2), 0.0)


def _low_cut(freqs: np.ndarray) -> np.ndarray:
    """Keep rumble out of the room: gentle below 110 Hz, nothing at 0 Hz."""
    ratio = (freqs / 110.0) ** 4
    return ratio / (1 + ratio)


def _tail(room: Room, rng: np.random.Generator, frames: int) -> np.ndarray:
    freqs = np.fft.rfftfreq(frames, 1 / MASTER_RATE)
    weights = _band_weights(freqs) * _low_cut(freqs)
    seconds = np.arange(frames) / MASTER_RATE
    tail = np.zeros((frames, 2))
    for channel in range(2):
        spectrum = np.fft.rfft(rng.standard_normal(frames))
        for band, weight in enumerate(weights):
            decay = room.decay_seconds * room.band_decay[band]
            noise = np.fft.irfft(spectrum * weight, n=frames)
            tail[:, channel] += (noise * 10 ** (room.band_level_db[band] / 20)
                                 * 10 ** (-3 * seconds / decay))
    build = np.minimum(seconds / room.build_seconds, 1.0)
    return tail * np.sin(build * np.pi / 2)[:, None] ** 2


def _early(room: Room, rng: np.random.Generator, frames: int) -> np.ndarray:
    """Separate reflections, closer together as time goes on, each from its own side."""
    early = np.zeros((frames, 2))
    steps = (np.arange(room.early_count) + rng.uniform(0.1, 0.9, room.early_count)) / room.early_count
    for index, step in enumerate(np.sort(steps)):
        seconds = room.early_seconds * step ** 0.8
        level = 10 ** (-0.6 * step) * (1 if index == 0 else rng.choice((-1.0, 1.0)))
        side = rng.uniform(-1, 1)
        # The far ear hears it up to 0.6 ms later and a little quieter.
        for channel, sign in enumerate((-1, 1)):
            away = max(0.0, -sign * side)
            start = int(round((seconds + 0.0006 * away) * MASTER_RATE))
            early[start, channel] += level * (1 - 0.35 * away)
    # Walls take some treble: a short symmetric smoothing, which keeps each reflection's time.
    kernel = np.array([0.06, 0.24, 0.40, 0.24, 0.06])
    return np.stack([np.convolve(early[:, c], kernel, mode="same") for c in range(2)], axis=1)


def generate(room: Room) -> np.ndarray:
    """The room at the master rate, frames first, pre-delay included."""
    rng = np.random.Generator(np.random.PCG64(room.seed))
    pre_delay = round(room.pre_delay_seconds * MASTER_RATE)
    # Long enough for the slowest band to fall by more than 60 dB.
    frames = round(room.decay_seconds * max(room.band_decay) * 1.08 * MASTER_RATE)
    early, tail = _early(room, rng, frames), _tail(room, rng, frames)
    early /= np.sqrt(np.sum(early ** 2, axis=0))
    tail /= np.sqrt(np.sum(tail ** 2, axis=0))
    wet = np.sqrt(room.early_share) * early + np.sqrt(1 - room.early_share) * tail
    fade = round(0.08 * frames)
    wet[-fade:] *= np.cos(np.linspace(0, np.pi / 2, fade))[:, None] ** 2
    # The same energy left and right, so a room never pulls the mix to one side.
    wet *= np.sqrt(10 ** (room.wet_gain_db / 10) / np.sum(wet ** 2, axis=0))
    return np.concatenate([np.zeros((pre_delay, 2)), wet])


def at_rate(master: np.ndarray, rate: int) -> np.ndarray:
    """The same room at another rate. Its level is per sample, so it scales with the spacing."""
    if rate == MASTER_RATE:
        return master
    divisor = int(np.gcd(rate, MASTER_RATE))
    return resample_poly(master, rate // divisor, MASTER_RATE // divisor, axis=0) * (MASTER_RATE / rate)


def write_rooms(destinations: tuple[Path, ...]) -> dict:
    manifest = {
        "version": VERSION,
        "provenance": "Generated by scripts/reverb/generate_rooms.py from fixed seeds. No recordings.",
        "channels": ["left", "right"],
        "rooms": {},
    }
    for destination in destinations:
        destination.mkdir(parents=True, exist_ok=True)
    for space, room in ROOMS.items():
        master = generate(room)
        files = {}
        for rate in RATES:
            name = f"{space}-{rate}.wav"
            for destination in destinations:
                # No PEAK chunk or timestamp is written for PCM, so the bytes are repeatable.
                sf.write(str(destination / name), at_rate(master, rate), rate, subtype="PCM_24")
            data = (destinations[0] / name).read_bytes()
            files[str(rate)] = {
                "file": name, "frames": sf.info(str(destinations[0] / name)).frames,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        manifest["rooms"][space] = {
            "seed": room.seed, "decay_seconds": room.decay_seconds,
            "pre_delay_seconds": room.pre_delay_seconds, "wet_gain_db": room.wet_gain_db,
            "files": files,
        }
    text = json.dumps(manifest, indent=2) + "\n"
    for destination in destinations:
        (destination / "rooms.json").write_text(text, encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, help="write here instead of the two app folders")
    chosen = parser.parse_args().out
    result = write_rooms((chosen,) if chosen else DESTINATIONS)
    for space, entry in result["rooms"].items():
        print(space, {rate: item["frames"] for rate, item in entry["files"].items()})
