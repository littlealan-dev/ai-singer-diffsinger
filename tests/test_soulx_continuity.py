"""Deterministic tests for the conversion boundary. No models or services."""

import json

import numpy as np
import pytest
import soundfile as sf

from src.soulx.__main__ import main
from src.soulx.continuity import repair_sustains

RATE = 24000
VOWELS = [{"kind": "vowel", "t0": 0, "t1": 2}]


def _tone(hz=440, cents=25, slip=0.9):
    # Simulate two voiced frames crossing over, with a phase error on the
    # fundamental. Keep a coherent second partial throughout the transition.
    t = np.arange(2 * RATE) / RATE
    f0 = hz * 2 ** (cents / 1200 * np.sin(2 * np.pi * 5.75 * t))
    phase = 2 * np.pi * np.cumsum(f0) / RATE
    blend = 0.5 + 0.5 * np.sin(np.pi / 2 * np.clip((t - 1) / 0.022, -1, 1))
    wave = 0.32 * (
        (1 - blend) * np.cos(phase) + blend * np.cos(phase + slip * np.pi)
    ) + 0.08 * np.sin(2 * phase)
    return wave.astype(np.float32), f0[::480]


def _repair(x, f, segs=VOWELS, offset=0):
    return repair_sustains(x, f, segs, sample_rate=RATE, offset_seconds=offset)


@pytest.mark.parametrize("hz", [82.41, 147, 220, 440, 622, 880, 1047])
@pytest.mark.parametrize("cents", [0, 35])
def test_recovers_a_phase_cancellation_across_registers(hz, cents):
    x, f = _tone(hz, cents)
    original = x.copy()
    y = _repair(x, f)
    assert y.dtype == x.dtype and y.shape == x.shape and np.all(np.isfinite(y))
    assert abs(y).max() <= 1
    np.testing.assert_array_equal(x, original)
    np.testing.assert_array_equal(_repair(x, f), y)
    middle = slice(RATE - 100, RATE + 100)
    assert np.linalg.norm(y[middle]) > 1.7 * np.linalg.norm(x[middle])
    np.testing.assert_array_equal(y[: int(0.9 * RATE)], x[: int(0.9 * RATE)])
    np.testing.assert_array_equal(y[int(1.1 * RATE) :], x[int(1.1 * RATE) :])
    # Phase interpolation must not replace a dropout with a step.
    assert np.max(np.abs(np.diff(y))) < 1.25 * np.max(np.abs(np.diff(x)))


@pytest.mark.parametrize("hz", [110, 330, 660, 880])
def test_natural_vibrato_volume_modulation_and_fades_are_preserved(hz):
    x, f = _tone(hz, 35, slip=0)
    t = np.arange(x.size) / RATE
    for gain in (
        1,
        0.54 + 0.46 * np.sin(2 * np.pi * 5 * t),
        1 - 0.86 * np.exp(-(((t - 1) / 0.016) ** 2)),
        t / 2,
    ):
        a = x * gain
        np.testing.assert_array_equal(_repair(a, f), a)


def test_protects_breaks_attacks_consonants_and_uncertain_guides():
    x, f = _tone()
    for segs in (
        [],
        [{"kind": "fricative", "t0": 0, "t1": 2}],
        [{"kind": "vowel", "t0": 0.96, "t1": 1.06}],
        [{"kind": "vowel", "t0": 0, "t1": 1}, {"kind": "vowel", "t0": 1, "t1": 2}],
    ):
        np.testing.assert_array_equal(_repair(x, f, segs), x)
    for scale in [0, 1.15, 2.0]:
        jump = f.copy()
        jump[50:] *= scale
        np.testing.assert_array_equal(_repair(x, jump), x)
    rng = np.random.default_rng(42)
    for a in [
        np.zeros_like(x),
        x * 0.001,
        rng.normal(0, 0.02, x.size),
        np.clip(x * 3, -1, 1),
    ]:
        if np.any(np.abs(a) == 1):
            assert np.max(np.abs(_repair(a, f))) <= 1
        else:
            np.testing.assert_array_equal(_repair(a, f), a)
    x[RATE - 480 : RATE + 480] = 0
    np.testing.assert_array_equal(_repair(x, f), x)


def test_offset_uses_the_same_samples_and_ignores_lyrics():
    x, f = _tone()
    segments = [
        {"kind": "vowel", "t0": 0.1, "t1": 2},
        {"kind": "vowel", "t0": 29.1075, "t1": 31.1075, "ipa": "any"},
        {"kind": "vowel", "t0": 31.2, "t1": 32},
    ]
    np.testing.assert_array_equal(_repair(x, f, segments, 29.1075), _repair(x, f))


def test_rejects_invalid_inputs_before_rendering():
    x, f = _tone()
    for a in [x[None], x.astype(int), x * 4, np.full_like(x, np.nan)]:
        with pytest.raises(ValueError):
            _repair(a, f)
    for bad in [f[:-2], f[None], -f, np.full_like(f, np.inf)]:
        with pytest.raises(ValueError):
            _repair(x, bad)
    with pytest.raises(ValueError):
        repair_sustains(x, f, VOWELS, sample_rate=48000)
    with pytest.raises(ValueError):
        _repair(x, f, VOWELS + VOWELS)
    with pytest.raises(ValueError):
        _repair(x, f, [{"kind": "vowel", "t0": 0.9, "t1": 0.1}])


def test_cli_preserves_original_and_refuses_overwrite(tmp_path):
    x, f = _tone()
    src, guide, plan, dest = [
        tmp_path / n for n in ("input.wav", "f0.npy", "plan.json", "after.wav")
    ]
    sf.write(src, x, RATE, subtype="FLOAT")
    np.save(guide, f)
    plan.write_text(json.dumps({"segments": VOWELS}))
    args = list(map(str, (src, guide, plan, dest)))
    main(args)
    out, sr = sf.read(dest)
    assert sr == RATE
    np.testing.assert_array_equal(out, _repair(x, f))
    with pytest.raises(FileExistsError):
        main(args[:-1] + [str(src)])
    np.testing.assert_array_equal(sf.read(src)[0], x)


def test_detects_an_isolated_partial_without_an_overall_volume_dip():
    from src.soulx.continuity import detect_instabilities

    t = np.arange(2 * RATE) / RATE
    phase = 2 * np.pi * 220 * t
    blend = np.clip((t - 0.985) / 0.03, 0, 1)
    # Most energy stays in the fundamental, while H3 changes polarity.
    x = 0.6 * np.cos(phase) + 0.16 * np.cos(3 * phase) * (1 - 2 * blend)
    f = np.full(100, 220.0)
    flags = detect_instabilities(x, f, VOWELS, sample_rate=RATE)
    assert len(flags) == 1
    assert flags[0].harmonics == (3,)
    assert flags[0].peak == pytest.approx(1, abs=0.004)
    assert not detect_instabilities(_repair(x, f), f, VOWELS, sample_rate=RATE)
    np.testing.assert_array_equal(_repair(x, f)[: RATE // 2], x[: RATE // 2])
    shifted = [{"kind": "vowel", "t0": 10, "t1": 12}]
    assert detect_instabilities(x, f, shifted, sample_rate=RATE, offset_seconds=10)[
        0
    ].peak == pytest.approx(11, abs=0.004)


@pytest.mark.parametrize("failure", ["trough", "clip", "unrecoverable"])
def test_strength_retry_is_local_and_preserves_other_patches(monkeypatch, failure):
    from src.soulx import continuity as c

    x, _ = _tone(hz=330, cents=0, slip=0)
    original = x.astype(float)
    attempts = []
    left, right = slice(4800, 9600), slice(14400, 19200)

    def proposals(analysis, strength, retry):
        assert analysis is token
        attempts.append((strength, retry))
        if retry is None:
            yield (1, 0), c._Patch(left.start, left.stop, 0.02 * original[left])
        if failure == "unrecoverable":
            amount = -1
        elif failure == "trough":
            amount = -0.35 * strength
        else:
            amount = 2.5 * strength
        yield (2, 0), c._Patch(right.start, right.stop, amount * original[right])

    token = object()
    monkeypatch.setattr(c, "_proposals", proposals)
    y = c._guarded_patches(original, token, c._level(original))
    assert attempts[0] == (1.0, None)
    assert all(keys == {(2, 0)} for _, keys in attempts[1:])
    assert np.max(abs(y)) <= 1
    assert np.all(c._level(y) >= 0.8 * c._level(original))
    np.testing.assert_allclose(y[left], original[left] * 1.02)
    if failure == "unrecoverable":
        assert [s for s, _ in attempts] == [1, 0.75, 0.5, 0.25]
        np.testing.assert_array_equal(y[right], original[right])
    else:
        assert 1 < len(attempts) <= 4
        assert not np.array_equal(y[right], original[right])
    np.testing.assert_array_equal(
        y[left.stop : right.start], original[left.stop : right.start]
    )


def test_residual_pass_finds_a_second_slip_and_is_bounded(monkeypatch):
    from src.soulx import continuity as c

    x, guide = _tone(220, 0)
    x = np.tile(x, 2)
    guide = np.tile(guide, 2)
    segs = [{"kind": "vowel", "t0": 0, "t1": 4}]
    original = c._guarded_patches
    passes = []

    def partial_repair(signal, analysis, reference):
        y = original(signal, analysis, reference)
        passes.append(len(signal))
        # Leave a real second event for the residual check.
        if len(passes) == 1:
            y[len(y) // 2 :] = signal[len(y) // 2 :]
        return y

    monkeypatch.setattr(c, "_guarded_patches", partial_repair)
    result = _repair(x, guide, segs)
    assert len(passes) == 2
    assert not c.detect_instabilities(result, guide, segs, sample_rate=RATE)


@pytest.mark.parametrize("loss,turn", [(True, False), (False, True), (True, True)])
def test_independent_or_flags_and_repair(loss, turn):
    from src.soulx.continuity import detect_instabilities

    t = np.arange(2 * RATE) / RATE
    phase = 2 * np.pi * 220 * t
    gain = 1 - loss * 0.46 * np.exp(-(((t - 1) / 0.014) ** 2))
    rotation = turn * 0.6 * (1 + np.tanh((t - 1) / 0.009))
    x = 0.36 * np.cos(phase) + 0.2 * gain * np.cos(2 * phase + rotation)
    guide = np.full(100, 220.0)
    (flag,) = detect_instabilities(x, guide, VOWELS, sample_rate=RATE)
    assert flag.amplitude_harmonics == ((2,) if loss else ())
    assert flag.phase_harmonics == ((2,) if turn else ())
    assert flag.peak == pytest.approx(1, abs=0.004)
    repaired = repair_sustains(x, guide, VOWELS, sample_rate=RATE, pcm16=True)
    packed = np.floor(repaired * 32768) / 32768
    assert not detect_instabilities(packed, guide, VOWELS, sample_rate=RATE)
    np.testing.assert_array_equal(x[: RATE // 2], repaired[: RATE // 2])
    np.testing.assert_array_equal(x[-RATE // 2 :], repaired[-RATE // 2 :])


def test_amplitude_and_phase_paths_preserve_the_other_component():
    from src.soulx import continuity as c

    # Complex envelope of a single partial, independent of the carrier.
    t = np.linspace(-1, 1, 2881)
    z = (1 - 0.50 * np.exp(-((t / 0.20) ** 2))) * np.exp(1j * 0.8 * np.tanh(t / 0.06))
    yes = np.array([True])
    no = ~yes

    def adjust(amplitude, phase):
        return z + c._envelope(
            z, np.array([1440]), amplitude, phase, np.ones(1), 1440, 1.0
        )

    lifted = adjust(yes, no)
    rotated = adjust(no, yes)
    np.testing.assert_allclose(np.angle(lifted / z), 0, atol=1e-12)
    np.testing.assert_allclose(abs(rotated), abs(z), atol=1e-12)
    assert abs(lifted[1440]) == pytest.approx(1)
    assert max(abs(rotated - z)) > 0.1
    np.testing.assert_allclose(
        adjust(yes, yes), rotated / abs(rotated) * abs(lifted), atol=1e-12
    )


def test_pcm16_cli_validates_the_exported_take(tmp_path):
    x, guide = _tone(330, 35)
    src = tmp_path / "input.wav"
    sf.write(src, x, RATE, subtype="FLOAT")
    np.save(tmp_path / "guide.npy", guide)
    (tmp_path / "plan.json").write_text(json.dumps({"segments": VOWELS}))
    out = tmp_path / "output.wav"
    main(
        [
            str(src),
            str(tmp_path / "guide.npy"),
            str(tmp_path / "plan.json"),
            str(out),
            "--pcm16",
        ]
    )
    assert sf.info(out).subtype == "PCM_16"
    y, _ = sf.read(out)
    result = repair_sustains(x, guide, VOWELS, sample_rate=RATE, pcm16=True)
    np.testing.assert_array_equal(y, np.floor(result * 32768) / 32768)


def _pulsed_tone(hz, depth, slip=0):
    x, f = _tone(hz, cents=25, slip=slip)
    pulse = np.cos(2 * np.pi * 5 * np.arange(len(x)) / RATE)
    return x * 10 ** (depth * pulse / 20), f


@pytest.mark.parametrize(
    "hz, depth, converted", [(110, -0.9, -0.35), (440, -0.35, -1), (880, 0.9, 0.35)]
)
def test_reference_restores_relative_dynamics_only_where_repaired(hz, depth, converted):
    from src.soulx.continuity import detect_instabilities

    ref, _ = _pulsed_tone(hz, depth)
    x, f = _pulsed_tone(hz, converted, slip=0.9)
    baseline = _repair(x, f)
    guided = repair_sustains(x, f, VOWELS, sample_rate=RATE, reference=ref)

    # Use short-term RMS relative to the rest of the note, independently
    # of the wrapper's envelope estimator. Both dips and crests matter.
    def level(a):
        # Taper to avoid cutting a 110 Hz cycle at different phases.
        center = a[RATE - 480 : RATE + 480]
        power = np.average(center**2, weights=np.hanning(len(center)))
        return 10 * np.log10(power / np.mean(a**2))

    assert abs(level(guided) - level(ref)) < abs(level(baseline) - level(ref))
    np.testing.assert_array_equal(guided[baseline == x], x[baseline == x])
    np.testing.assert_array_equal(np.signbit(guided), np.signbit(baseline))
    assert np.all(abs(guided) <= abs(baseline) * 10 ** (1.25 / 20))
    assert not detect_instabilities(guided, f, VOWELS, sample_rate=RATE)
    # A different reference loudness and a shifted chunk must give the
    # same contour. The reference is local to the supplied chunk.
    quiet = repair_sustains(
        x,
        f,
        [{"kind": "vowel", "t0": 7, "t1": 9}],
        sample_rate=RATE,
        offset_seconds=7,
        reference=ref / 8,
    )
    np.testing.assert_allclose(quiet, guided, atol=1e-12)


def test_reference_cannot_trigger_repairs_or_override_conflicting_tremolo():
    x, f = _pulsed_tone(330, 1, slip=0.9)
    baseline = _repair(x, f)
    opposing, _ = _pulsed_tone(330, -1)
    for ref in (np.zeros_like(x), opposing):
        y = repair_sustains(x, f, VOWELS, sample_rate=RATE, reference=ref)
        np.testing.assert_array_equal(y, baseline)
    clean, _ = _pulsed_tone(330, -0.5)
    np.testing.assert_array_equal(
        repair_sustains(clean, f, VOWELS, sample_rate=RATE, reference=opposing), clean
    )


def test_reference_validated_even_without_eligible_vowels():
    x, f = _tone()
    for invalid in (
        x[1:],
        x[:, None],
        x.astype(np.int16),
        np.full_like(x, np.nan),
        np.full_like(x, 1.1),
    ):
        with pytest.raises(ValueError, match="reference"):
            repair_sustains(x, f, [], sample_rate=RATE, reference=invalid)


def test_reference_guard_discards_local_gain_near_a_residual_flag(monkeypatch):
    from types import SimpleNamespace

    from src.soulx import continuity as c

    x, f = _tone(220, 0, slip=0)
    calls = []

    def scan(signal, *args):
        calls.append(signal)
        return SimpleNamespace(
            centers=np.array([RATE]), flags=np.array([[len(calls) == 1]])
        )

    monkeypatch.setattr(c, "_analyze", scan)
    guided = c._guide_dynamics(x, np.ones(len(x)), c._level(x), f, 220, 0, True)
    assert len(calls) == 2
    np.testing.assert_array_equal(calls[1], np.floor(guided * 32768) / 32768)
    center = slice(RATE - 1200, RATE + 1200)
    np.testing.assert_array_equal(guided[center], x[center])
    assert np.linalg.norm(guided[: RATE // 2]) > np.linalg.norm(x[: RATE // 2])


def test_reference_cli_checks_sample_rate_and_matches_api(tmp_path):
    x, f = _pulsed_tone(330, -0.4, slip=0.9)
    ref, _ = _pulsed_tone(330, -1)
    src, control, guide, plan, out = [
        tmp_path / name
        for name in ("input.wav", "reference.wav", "pitch.npy", "plan.json", "out.wav")
    ]
    sf.write(src, x, RATE, subtype="FLOAT")
    np.save(guide, f)
    plan.write_text(json.dumps({"segments": VOWELS}))
    args = list(map(str, (src, guide, plan, out, "--reference", control, "--pcm16")))
    sf.write(control, ref, 48000, subtype="FLOAT")
    with pytest.raises(SystemExit):
        main(args)
    assert not out.exists()
    sf.write(control, ref, RATE, subtype="FLOAT")
    main(args)
    y = repair_sustains(
        x.astype("float32"),
        f,
        VOWELS,
        sample_rate=RATE,
        reference=ref.astype("float32"),
        pcm16=True,
    )
    assert not np.array_equal(y, _repair(x.astype("float32"), f))
    np.testing.assert_array_equal(sf.read(out)[0], np.floor(y * 32768) / 32768)


def test_reference_gain_interpolation_stays_inside_off_grid_patches():
    from src.soulx import continuity as c

    ref, _ = _pulsed_tone(220, 1)
    repaired, _ = _pulsed_tone(220, 0.5)
    original = repaired.copy()
    # Misalign both edges with the 2 ms gain grid.
    original[12011:28267] *= 0.8
    gain = c._reference_gain(original, c._level(original), repaired, ref)
    assert gain is not None and np.max(abs(gain)) > 0.05
    np.testing.assert_array_equal(gain[original == repaired], 0)


@pytest.mark.parametrize("size", [3840, 3841, 3887, 24013])
def test_level_matches_full_convolution_at_both_edges_and_between_hops(size):
    from src.soulx import continuity as c

    x = np.random.default_rng(19).uniform(-1, 1, size)
    x[0], x[-1] = 1, -1
    window = np.hanning(481)
    expected = np.sqrt(np.convolve(x * x, window / window.sum(), "same")[::48])
    np.testing.assert_allclose(c._level(x), expected, rtol=1e-13, atol=1e-14)


def test_moving_median_matches_centered_windows_with_gaps(monkeypatch):
    from src.soulx import continuity as c

    a = np.random.default_rng(17).random((8, 207))
    a[0] = np.arange(a.shape[1])
    a[1, 38:120] = 0
    m = np.array([30, 31, 66, 79, 133, 175, 176])
    expected = np.stack([np.median(a[:, j - 30 : j + 31], axis=1) for j in m], axis=1)
    np.testing.assert_array_equal(c._typical(a, m, 30), expected)
    monkeypatch.setattr(c, "move_median", None)
    np.testing.assert_array_equal(c._typical(a, m, 30), expected)


@pytest.mark.parametrize("hz", [70, 147, 330, 622, 1100])
def test_verification_fir_matches_full_harmonics_at_every_grid_point(hz):
    from src.soulx import continuity as c

    size = 9379
    x = np.random.default_rng(19).uniform(-1, 1, size)
    pitch = hz * (1 + 0.01 * np.sin(np.arange(size) * (2 * np.pi * 5.5 / RATE)))
    carrier = np.exp((2j * np.pi / RATE) * np.cumsum(pitch))
    window = np.hanning(2 * round(2.3 * RATE / hz) + 1)
    window /= window.sum()
    count = min(8, int(3500 / hz))
    expected = np.stack(c._full_envelopes(x, carrier, window, count))[:, ::48]
    actual = c._sampled_envelopes(x, carrier, window, count)
    np.testing.assert_allclose(actual, expected, atol=2e-14, rtol=1e-13)


@pytest.mark.parametrize("pcm16", [False, True])
def test_verification_reuses_only_pitch_and_recomputes_all_flags(pcm16):
    from src.soulx import continuity as c

    clean, f = _tone(220, slip=0)
    damaged, _ = _tone(220)
    f[16:18] = 0
    i, j = 1491, len(clean) - 1507
    previous = c._analyze(clean[i:j].astype(float), f, 220, i)
    y = damaged[i:j].astype(float)
    if pcm16:
        y = np.floor(y * 32768) / 32768
    full = c._analyze(y, f, 220, i)
    check = c._analyze(y, f, 220, i, previous)
    assert check.carrier is previous.carrier and not check.envelopes
    assert full.flags.any() and not previous.flags.any()
    for key in ("centers", "amplitude", "phase", "shared_dynamics"):
        np.testing.assert_array_equal(getattr(check, key), getattr(full, key))
    np.testing.assert_allclose(check.scores, full.scores, atol=1e-12, rtol=1e-11)
