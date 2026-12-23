"""Put a finished mix in a room, with the same room files the player uses (SIG-258)."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import oaconvolve, resample_poly

from src.backend.reverb import ReverbSetting

ROOMS_DIR = Path(__file__).resolve().parent / "reverb_rooms"
ROOM_UNAVAILABLE = "room_unavailable"


class RoomUnavailableError(ValueError):
    """The room can't be loaded. A mix that asked for it must fail, never come out dry."""

    def __init__(self) -> None:
        super().__init__(ROOM_UNAVAILABLE)


@lru_cache(maxsize=8)
def _room(version: str, space: str, rate: int) -> np.ndarray:
    """One room at a mix's rate, frames first. Its file is checked against the version's hashes."""
    folder = ROOMS_DIR / version
    try:
        files = json.loads((folder / "rooms.json").read_text(encoding="utf-8"))["rooms"][space]["files"]
        source_rate = rate if str(rate) in files else 48_000
        entry = files[str(source_rate)]
        path = folder / entry["file"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise RoomUnavailableError
        audio, _ = sf.read(str(path), dtype="float32", always_2d=True)
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        raise RoomUnavailableError from exc
    if source_rate != rate:
        # Another rate has more or fewer samples per second, so each one counts for less or more.
        divisor = int(np.gcd(rate, source_rate))
        audio = resample_poly(audio, rate // divisor, source_rate // divisor, axis=0) * (source_rate / rate)
    audio = np.asarray(audio, dtype=np.float32)
    audio.setflags(write=False)
    return audio


def require_room(setting: ReverbSetting) -> None:
    """Raise before any charge when the room a mix needs can't be loaded."""
    if setting.active:
        _room(setting.preset_version, setting.space, 48_000)


def apply_room(mix: np.ndarray, rate: int, setting: ReverbSetting) -> np.ndarray:
    """dry + amount x room, frames first and before any peak protection.

    Off or 0% returns the mix untouched. A room makes a mono mix stereo and adds its tail.
    """
    if not setting.active or not len(mix):
        return mix
    dry = mix[:, None] if mix.ndim == 1 else mix
    if dry.shape[1] == 1:
        dry = np.repeat(dry, 2, axis=1)
    if dry.shape[1] != 2:
        raise ValueError("A room needs a mono or stereo mix.")
    room = _room(setting.preset_version, setting.space, rate)
    wet = oaconvolve(dry, room, mode="full", axes=0) * (setting.amount_percent / 100)
    wet[:len(dry)] += dry
    return wet.astype(np.float32, copy=False)
