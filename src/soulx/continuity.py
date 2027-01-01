"""Detect and repair amplitude and phase discontinuities on a dry SoulX vocal before mixing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

try:
    from bottleneck import move_median
except ImportError:
    move_median = None

RATE = 24000
HOP = 480  # SoulX-Singer pitch guide, 20 ms
_STEP = HOP // 10
_CONTEXT = 3 * HOP  # 60 ms for anchors and protected vowel edges
_TAPER = 2 * HOP
_LEVEL_WINDOW = np.hanning(HOP + 1)
_LEVEL_WINDOW /= _LEVEL_WINDOW.sum()


@dataclass(frozen=True)
class Instability:
    """A group of harmonic flags on the plan timeline, in seconds.

    Component tuples contain one-based partial numbers observed anywhere
    in the group. The two sets may overlap or occur at different times.
    """

    start: float
    end: float
    peak: float
    harmonics: tuple[int, ...]
    amplitude_harmonics: tuple[int, ...] = ()
    phase_harmonics: tuple[int, ...] = ()


@dataclass
class _Analysis:
    carrier: np.ndarray
    envelopes: list[np.ndarray]  # Empty for verification-only scans.
    centers: np.ndarray
    typical: np.ndarray
    amplitude: np.ndarray
    phase: np.ndarray
    scores: np.ndarray
    shared_dynamics: np.ndarray

    @property
    def flags(self):
        return self.amplitude | self.phase


@dataclass
class _Patch:
    start: int
    stop: int
    delta: np.ndarray


def _groups(positions, gap):
    if len(positions):
        yield from np.split(positions, np.flatnonzero(np.diff(positions) > gap) + 1)


def _pitch_grid(size, f, hz, offset, radius):
    """The guide and eligible sample positions stay fixed throughout a repair."""
    margin = radius + _CONTEXT
    centers = np.arange(0, size, _STEP)
    centers = centers[(centers >= margin) & (centers + margin < size)]
    if not len(centers):
        return None

    # Prefix counts exclude windows that overlap a jump, rest or note change.
    lo = (offset + centers - margin) // HOP
    hi = np.minimum(len(f) - 1, (offset + centers + margin) // HOP + 1)
    unstable = np.r_[0, np.cumsum(abs(f / hz - 1) > 0.075)]
    leaps = np.r_[0, np.cumsum(abs(np.diff(f)) > 0.04 * hz)]
    centers = centers[(unstable[hi + 1] == unstable[lo]) & (leaps[hi] == leaps[lo])]
    if not len(centers):
        return None

    pitch = np.interp((np.arange(size) + offset) / HOP, np.arange(len(f)), f)
    carrier = np.exp((2j * np.pi / RATE) * np.cumsum(pitch))
    return carrier, centers


def _typical(amp, m, side):
    # move_median labels the right edge of each complete window.
    width = 2 * side + 1
    if move_median is not None:
        return move_median(amp, window=width, axis=1)[:, m + side]
    rolling = sliding_window_view(amp, width, axis=1)
    return np.median(rolling[:, m - side], axis=2)


def _sampled_envelopes(x, carrier, window, count):
    """Evaluate the same symmetric FIR only at the 2 ms verification points."""
    radius = len(window) // 2
    # Reuse the padded input and strided view across all harmonics.
    padded = np.zeros(len(x) + 2 * radius, dtype=complex)
    frames = sliding_window_view(padded, len(window))[::_STEP]
    z = np.empty((count, len(frames)), dtype=complex)
    base = carrier.conj()
    oscillator = base.copy()
    twice = 2 * x
    for row in z:
        np.multiply(twice, oscillator, out=padded[radius:-radius])
        np.einsum("ij,j->i", frames, window, out=row)
        oscillator *= base
    return z


def _full_envelopes(x, carrier, window, count):
    """Keep the original full-rate FFT and padding for synthesizing patches."""
    radius = len(window) // 2
    length = 1 << (len(x) + len(window) - 2).bit_length()
    kernel = np.fft.fft(window, length)
    base = carrier.conj()
    oscillator = base.copy()
    twice = 2 * x
    envelopes = []
    for _ in range(count):
        spectrum = np.fft.fft(twice * oscillator, length)
        spectrum *= kernel
        envelopes.append(np.fft.ifft(spectrum)[radius : radius + len(x)])
        oscillator *= base
    return envelopes


def _analyze(x, f, hz, offset, previous=None):
    """Follow pitch, including vibrato. Only individual harmonics trigger edits."""
    radius = round(2.3 * RATE / hz)
    # About four periods isolate a partial in the moving reference frame.
    count = min(8, int(3500 / hz))
    window = np.hanning(2 * radius + 1)
    window /= window.sum()
    if previous is None:
        grid = _pitch_grid(len(x), f, hz, offset, radius)
        if grid is None:
            return None
        carrier, centers = grid
        envelopes = _full_envelopes(x, carrier, window, count)
        z = np.stack([env[::_STEP] for env in envelopes])
    else:
        # The waveform changes on every check. Only the guide is reusable.
        carrier, centers = previous.carrier, previous.centers
        envelopes = []
        z = _sampled_envelopes(x, carrier, window, count)
    amp = np.abs(z)
    m = centers // _STEP
    side = _CONTEXT // _STEP
    half = HOP // (2 * _STEP)
    typical = _typical(amp, m, side)
    anchors = np.minimum(amp[:, m - side], amp[:, m + side])
    turn = np.abs(np.angle(z[:, m + half] * z[:, m - half].conj(), deg=True))
    loss = 1 - amp[:, m] / np.maximum(1e-12, typical)
    prominent = typical >= np.maximum(0.002, 0.15 * typical.max(axis=0))
    eligible = prominent & (anchors >= 0.3 * typical)
    amplitude = eligible & (loss > 0.25)
    phase = eligible & (turn > 36)
    # Score independently so a phase excursion on a rising partial cannot
    # cancel the contribution of a falling partial.
    scores = np.where(amplitude, loss, 0) + np.where(phase, turn / 180, 0)
    # A uniform gain change across stable partials can be deliberate tremolo.
    # Keep it visible to the detector, but do not flatten it during repair.
    spread = np.max(np.where(prominent, loss, -np.inf), axis=0) - np.min(
        np.where(prominent, loss, np.inf), axis=0
    )
    shared = (prominent.sum(axis=0) >= 2) & (spread < 0.05) & ~phase.any(axis=0)
    return _Analysis(
        carrier, envelopes, centers, typical, amplitude, phase, scores, shared
    )


def _windows(centers, reach):
    """Give adjacent windows on one partial a shared boundary if needed."""
    clusters = list(_groups(centers, _TAPER))
    for n, group in enumerate(clusters):
        a, b = int(group[0]), int(group[-1])
        left, right = a - reach, b + reach
        if n:
            left = max(left, (int(clusters[n - 1][-1]) + a) // 2)
        if n + 1 < len(clusters):
            right = min(right, (int(clusters[n + 1][0]) + b) // 2)
        yield left, right, a, b


def _phase_path(env, left_pad, right_pad):
    """Bridge the residual phase while following the pitch carrier."""
    # A half-hop shoulder limits the rotation introduced at each join.
    phase = np.angle(env[0]) + np.linspace(
        0, np.angle(env[-1] * env[0].conjugate()), len(env)
    )
    for pad, side in [(left_pad, slice(None)), (right_pad, slice(None, None, -1))]:
        n = min(HOP // 2, pad)
        taper = np.cos(np.linspace(0, np.pi / 2, n)) ** 2
        edge = phase[side][:n]
        edge += taper * np.unwrap(np.angle(env[side][:n] * np.exp(-1j * edge)))
    return phase


def _envelope(env, centers, amplitude, phase, typical, reach, strength):
    """Apply only the component changes requested for this harmonic."""
    amp = abs(env)
    angles = np.angle(env)
    for left, right, a, b in _windows(centers[amplitude], reach):
        left, right = max(left, 0), min(right, len(env) - 1)
        region = slice(left, right + 1)
        sel = amplitude & (centers >= a) & (centers <= b)
        target = np.interp(np.arange(left, right + 1), centers[sel], typical[sel])
        lift = strength * np.maximum(target - amp[region], 0)
        for pad, side in [(a - left, slice(None)), (right - b, slice(None, None, -1))]:
            n = min(_TAPER, pad)
            lift[side][:n] *= np.sin(np.linspace(0, np.pi / 2, n)) ** 2
        amp[region] += lift
    for left, right, a, b in _windows(centers[phase], reach):
        left, right = max(left, 0), min(right, len(env) - 1)
        angles[left : right + 1] = _phase_path(
            env[left : right + 1], a - left, right - b
        )
    return amp * np.exp(1j * angles) - env


def _proposals(analysis, strength, retry):
    reach = round(strength * _CONTEXT)
    for h, env in enumerate(analysis.envelopes):
        amplitude, phase = (
            analysis.amplitude[h] & ~analysis.shared_dynamics,
            analysis.phase[h],
        )
        flags = amplitude | phase
        if not flags.any():
            continue
        for n, (left, right, a, b) in enumerate(
            _windows(analysis.centers[flags], reach)
        ):
            key = (h + 1, n)
            if retry is not None and key not in retry:
                continue
            sel = (analysis.centers >= a) & (analysis.centers <= b)
            region = slice(left, right + 1)
            loc = analysis.centers[sel] - left
            # Keep each individual envelope inside this proposal, even if
            # another group on the same harmonic lies close by.
            delta = _envelope(
                env[region],
                loc,
                amplitude[sel],
                phase[sel],
                analysis.typical[h, sel],
                reach,
                strength,
            )
            delta[0] = delta[-1] = 0
            change = (delta * analysis.carrier[region] ** (h + 1)).real
            yield key, _Patch(left, right + 1, change)


def _level(x):
    # Center the Hann window on the same zero-padded grid as convolve(...,
    # "same")[::_STEP], without materializing the intervening 47 samples.
    power = np.pad(x * x, HOP // 2)
    frames = sliding_window_view(power, len(_LEVEL_WINDOW))[::_STEP]
    return np.sqrt(np.maximum(0, np.einsum("ij,j->i", frames, _LEVEL_WINDOW)))


def _guarded_patches(x, analysis, original_level):
    # Weaken only the proposals contributing to a new trough or a clip.
    # Rebuild each retry against the same input, without blending opposite
    # phases. All strengths share the same detected centers and envelopes.
    active = {}
    retry = None
    for strength in (1.0, 0.75, 0.5, 0.25):
        for idx, patch in _proposals(analysis, strength, retry):
            region = x[patch.start : patch.stop]
            if (
                np.min(original_level[patch.start // _STEP : patch.stop // _STEP])
                < 1e-6
            ):
                continue
            if np.dot(region[1:], region[:-1]) < 0.5 * np.dot(region, region):
                continue
            active[idx] = patch
        if not active:
            break
        y = x.copy()
        for patch in active.values():
            y[patch.start : patch.stop] += patch.delta
        bad = np.r_[
            np.flatnonzero(abs(y) >= 1),
            np.flatnonzero(_level(y) < 0.8 * original_level) * _STEP,
        ]
        if not len(bad):
            return y
        retry = {
            idx
            for idx, p in active.items()
            if np.any((bad >= p.start - HOP // 2) & (bad < p.stop + HOP // 2))
        }
        if not retry:
            return x
        for idx in retry:
            del active[idx]
    # Discard unresolved windows. Check the sum once more because the
    # rejected harmonics may have interacted with nearby accepted ones.
    if active:
        y = x.copy()
        for p in active.values():
            y[p.start : p.stop] += p.delta
        if np.max(abs(y)) < 1 and np.all(_level(y) >= 0.80 * original_level):
            return y
    return x


def _repair(x, analysis, f, hz, offset, pcm16, reference=None):
    # Evaluate candidates relative to the original signal. Revisit only
    # changed vowels, stopping on success, a guard rejection or no gain.
    original = _level(x)
    current = x
    for _ in range(3):  # One proposal and at most two residual refinements.
        candidate = _guarded_patches(current, analysis, original)
        if candidate is current:
            break
        # Validate the representation that will be played. A borderline
        # harmonic can move across the prominence floor during WAV export.
        preview = np.floor(candidate * 32768.0) / 32768.0 if pcm16 else candidate
        check = _analyze(preview, f, hz, offset, analysis)
        if check is not None and check.flags.any():
            # Only a residual needs full-rate envelopes and FFT scores
            # for another proposal. Reanalyze the same playback samples.
            check = _analyze(preview, f, hz, offset)
        if check is None or not check.flags.any():
            if reference is None or check is None:
                return candidate
            db = _reference_gain(x, original, candidate, reference)
            if db is None:
                return candidate
            return _guide_dynamics(
                candidate, db, original, f, hz, offset, pcm16, analysis
            )
        if check.scores.sum() >= analysis.scores.sum():
            break
        current, analysis = candidate, check
    return current


def _smooth(values, radius):
    window = np.hanning(2 * radius + 1)
    return np.convolve(
        np.pad(values, radius, mode="edge"), window / window.sum(), "valid"
    )


def _movement(level):
    # The level grid is spaced 2 ms apart. Reject individual cycles and slow
    # dynamics such as crescendos before comparing modulation in dB.
    db = 20 * np.log10(np.maximum(level, 1e-8))
    edge = HOP // (2 * _STEP)
    # Exclude the half RMS window that overlaps zero padding.
    db[:edge], db[-edge:] = db[edge], db[-edge - 1]
    fast = _smooth(db, 3 * HOP // _STEP)
    return fast - _smooth(fast, 10 * HOP // _STEP)


def _repeating(motion):
    # Check for at least three cycles of roughly 3-9 Hz oscillation. Skip
    # very small movements that would otherwise amplify numerical noise.
    v = motion[::5]  # 10 ms grid
    if np.mean(v * v) < 0.05**2:
        return 0.0
    score = 0.0
    for lag in range(11, min(33, len(v) // 3) + 1):
        a, b = v[lag:], v[:-lag]
        score = max(score, 2 * np.dot(a, b) / (np.dot(a, a) + np.dot(b, b) + 1e-12))
    return score


def _reference_gain(x, original_level, repaired, ref):
    """Return a bounded gain in dB, or None when motion is unreliable."""
    # Restrict the gain envelope to the interior of already repaired samples.
    # Taper on both sides so an isolated flag cannot cause a new gain step.
    edited = repaired != x
    idx = np.flatnonzero(np.diff(np.r_[False, edited, False])).reshape(-1, 2)
    grid = np.arange(0, len(x), _STEP)
    support = np.zeros(len(grid))
    for a, b in idx:
        # Leave a zero-gain grid point inside each edge. Otherwise linear
        # interpolation can start just before an off-grid patch.
        lo, hi = (a + _STEP - 1) // _STEP + 1, b // _STEP
        pos = grid[lo:hi]
        distance = np.minimum(pos - a, b - pos)
        support[lo:hi] = np.sin(np.minimum(distance / _TAPER, 1) * np.pi / 2) ** 2
    before = _level(ref.astype(float, copy=False))
    after = _level(repaired)
    if not support.any() or np.min(before) < 1e-6 or np.min(after) < 1e-6:
        return None
    source = _movement(before)
    target = _movement(after)
    # Estimate the correlation twice. The first pass may already have
    # flattened movement that was present in the original conversion.
    radius = 25 * HOP // _STEP  # half a second on either side
    power = _smooth(source**2, radius)

    def agreement(motion):
        energy = power * _smooth(motion**2, radius)
        return _smooth(source * motion, radius) / np.sqrt(energy + 1e-8)

    match = agreement(target)
    if _repeating(target) > 0.55:
        # A regular pulse can belong to the converted singer. Require
        # agreement on its timing before adjusting the depth.
        confidence = np.clip((match - 0.2) / 0.4, 0, 1)
    elif _repeating(source) > 0.55:
        match = np.maximum(match, agreement(_movement(original_level)))
        confidence = np.clip(match / 0.3, 0, 1)
    else:
        confidence = np.clip((match - 0.25) / 0.5, 0, 1)
    # Cap the adjustment even when local levels differ sharply. The source
    # contributes no waveform samples, pitch or spectral information.
    adjustment = np.clip((source - target) * 0.95, -1.25, 1.25)
    db = adjustment * _smooth(confidence, HOP // _STEP) * support
    if np.max(abs(db)) < 0.01:
        return None
    return np.interp(np.arange(len(x)), grid, db)


def _guide_dynamics(repaired, db, original_level, f, hz, offset, pcm16, analysis=None):
    """Apply gain only if the original safeguards and the OR scan still pass."""
    minimum = 0.8 * original_level
    for attempt in range(3):
        y = repaired * np.power(10.0, db / 20.0)
        if abs(y).max() >= 1 or np.any(_level(y) < minimum):
            return repaired
        preview = np.floor(y * 32768) / 32768 if pcm16 else y
        check = _analyze(preview, f, hz, offset, analysis)
        if check is None:
            return repaired
        if not check.flags.any():
            return y
        if attempt == 2:
            break
        # Restore the safe solution near any new flag. Cover the full
        # detection window and fade back to the guided gain on each side.
        margin = _CONTEXT + round(2.3 * RATE / hz)
        for group in _groups(check.centers[check.flags.any(axis=0)], 2 * margin):
            a, b = group[0] - margin, group[-1] + margin
            pos = np.arange(max(0, a - _TAPER), min(len(repaired), b + _TAPER + 1))
            distance = np.maximum(0, np.maximum(a - pos, pos - b))
            db[pos] *= np.sin(distance * (np.pi / 2 / _TAPER)) ** 2
    return repaired


def _valid_pcm(audio):
    return (
        audio.ndim == 1
        and audio.dtype in (np.float32, np.float64)
        and np.isfinite(audio).all()
        and np.all(np.abs(audio) <= 1)
    )


def _vowels(waveform, f0_hz, segments, sample_rate, offset_seconds):
    if sample_rate != RATE or not np.isfinite(offset_seconds) or offset_seconds < 0:
        raise ValueError("Expected 24 kHz SoulX audio with a nonnegative time offset")
    audio = np.asarray(waveform)
    f = np.asarray(f0_hz, dtype=float)
    if not _valid_pcm(audio):
        raise ValueError("Expected finite normalized mono float32 or float64 PCM")
    if (
        f.ndim != 1
        or not np.isfinite(f).all()
        or np.any((f < 0) | (f > RATE / 2))
        or abs(len(f) * HOP - len(audio)) > HOP
    ):
        raise ValueError("Expected aligned nonnegative 50 Hz pitch")
    last = 0
    for seg in segments:
        if seg["kind"] != "vowel":
            continue
        start, stop = float(seg["t0"]), float(seg["t1"])
        if not np.isfinite([start, stop]).all() or stop < start:
            raise ValueError("Bad vowel times")
        i, j = (
            max(0, round((start - offset_seconds) * RATE)),
            min(len(audio), round((stop - offset_seconds) * RATE)),
        )
        if i >= j:
            continue
        if i < last:
            raise ValueError("Overlapping or unordered vowels")
        last = j
        i += _CONTEXT
        j -= _CONTEXT
        if j - i < 8 * HOP:
            continue
        # Expand the pitch guide only within one vowel at a time.
        hz = float(np.median(f[i // HOP : j // HOP + 1]))
        if not 70 <= hz <= 1100:
            continue
        x = audio[i:j].astype(float)
        analysis = _analyze(x, f, hz, i)
        if analysis is not None and analysis.flags.any():
            yield i, x, analysis, f, hz


def detect_instabilities(
    waveform: np.ndarray,
    f0_hz: np.ndarray,
    segments: Iterable[Mapping],
    *,
    sample_rate: int,
    offset_seconds: float = 0.0,
) -> list[Instability]:
    """Group harmonic detections within 10 ms. A flag need not be audible."""
    events = []
    for start, _, analysis, _, _ in _vowels(
        waveform, f0_hz, segments, sample_rate, offset_seconds
    ):
        hits = np.flatnonzero(analysis.flags.any(axis=0))
        cuts = np.flatnonzero(np.diff(analysis.centers[hits]) > HOP // 2) + 1
        for group in np.split(hits, cuts):
            times = offset_seconds + (start + analysis.centers[group]) / RATE
            scores = analysis.scores[:, group].max(axis=0)
            orders = np.flatnonzero(analysis.flags[:, group].any(axis=1)) + 1
            events.append(
                Instability(
                    float(times[0]),
                    float(times[-1]),
                    float(times[scores.argmax()]),
                    tuple(map(int, orders)),
                    tuple(
                        (
                            1 + np.flatnonzero(analysis.amplitude[:, group].any(axis=1))
                        ).tolist()
                    ),
                    tuple(
                        (
                            1 + np.flatnonzero(analysis.phase[:, group].any(axis=1))
                        ).tolist()
                    ),
                )
            )
    return events


def repair_sustains(
    waveform: np.ndarray,
    f0_hz: np.ndarray,
    segments: Iterable[Mapping],
    *,
    sample_rate: int,
    offset_seconds: float = 0.0,
    pcm16: bool = False,
    reference: np.ndarray | None = None,
) -> np.ndarray:
    """Process a 24 kHz mono float waveform with a 50 Hz guide (Hz).

    The first pitch frame corresponds to the first audio sample. Segment
    t0/t1 are seconds on the original timeline. For split inference use
    the exact start of the chunk (including any overlap) as offset_seconds.
    Only the kind, t0 and t1 fields of the planner's segments are needed.
    Optionally supply reference, the dry CHIMERA waveform for precisely
    the same samples as the SoulX input. Only its relative volume contour
    inside already repaired regions is used. Omit it for harmonic repair alone.
    Set pcm16=True when exporting via SoundFile as 16-bit PCM to check
    candidates at playback precision. The returned samples remain floating point.
    Return a same-length copy with the same precision. Leave uncertain
    passages alone and reject invalid input rather than silently retiming it.
    """
    y = np.asarray(waveform).copy()
    if reference is not None:
        reference = np.asarray(reference)
        if reference.shape != y.shape or not _valid_pcm(reference):
            raise ValueError(
                "Expected an aligned 24 kHz mono float reference matching the take"
            )
    for start, x, analysis, f, hz in _vowels(
        waveform, f0_hz, segments, sample_rate, offset_seconds
    ):
        region = slice(start, start + len(x))
        ref = reference[region] if reference is not None else None
        y[region] = _repair(x, analysis, f, hz, start, pcm16, ref)
    return y
