"""Vowel-specific resonance shaping between conversion and the existing sustain repair."""

import numpy as np

rate = 24000
from scipy.fft import irfft, rfft, rfftfreq
from scipy.ndimage import gaussian_filter1d
from scipy.signal import fftconvolve

# Reference blending amount, downward shift of the smoothed resonance curve,
# low-register weighting in dB. They never modify pitch guide or harmonic spacing.


def curve(w, ix, win, nfft, sigma):
    power = np.abs(rfft(win * w[ix], n=nfft, axis=1)) ** 2
    normalized = power / np.maximum(power.sum(axis=1, keepdims=True), 1e-14)
    return 10 * np.log10(
        gaussian_filter1d(np.median(normalized, axis=0), sigma) + 1e-11
    )


def kernel(x, ref, i, j, hz, amount, pull, slope):
    # Estimate a steady curve per sung vowel. Ignore unreliable outer cycles.
    half = round(np.clip(6 * rate / hz, 0.030 * rate, 0.060 * rate))
    nfft = 2 ** int(np.ceil(np.log2(2 * half)))
    inner = min(int((j - i) * 0.34), max(half, round(rate * 0.09)))
    at = np.arange(i + inner, j - inner, round(rate * 0.018))
    ix = at[:, None] + np.arange(-half, half)
    if ix.min() < 0 or ix.max() >= len(x) or len(ix) < 3:
        return None
    if min(np.mean(x[ix] ** 2), np.mean(ref[ix] ** 2)) < 1.0e-8:
        return None
    hz_per_bin = rate / nfft
    freq = rfftfreq(nfft, 1 / rate)
    win = np.hanning(2 * half)
    args = (ix, win, nfft, max(48, hz * 0.40) / hz_per_bin)
    original = curve(x, *args)
    target = curve(ref, *args)
    # Progressive blend. Keep upper consonant detail and singer identity.
    depth = np.interp(
        freq, [0, 330, 700, 1250, 2200, 3550], [1, 1, 0.64, 0.44, 0.20, 0]
    )
    restore = np.clip(target - original, -12.0, 12.0) * depth
    env = gaussian_filter1d(original, hz * 0.46 / hz_per_bin)
    shifted = np.interp(freq / (1 - pull), freq, env) - env
    weight = np.interp(
        freq, [0, 150, 370, 1200, 2400, 3700], [0, 0, 0.65, 0.8, 0.52, 0]
    )
    shelf = np.interp(
        freq, [0, 200, 450, 850, 1500, 3000, 4400], [1, 1, 0.49, -0.22, -0.42, -0.19, 0]
    )
    db = restore * amount + weight * np.clip(shifted, -8, 8) + shelf * slope
    # Avoid boosting subharmonic or background noise.
    db *= np.clip((freq / hz - 0.45) * 2.5, 0, 1)
    db = gaussian_filter1d(np.clip(db, -10, 12), 0.17 * hz / hz_per_bin)
    ir = np.fft.fftshift(irfft(10 ** (db / 20), nfft))
    span = round(0.024 * rate)
    filt = ir[nfft // 2 - span : nfft // 2 + span + 1] * np.hanning(2 * span + 1)
    return filt


def shape(x, ref, segs, guide, params):
    # Continuous transitions between adjacent vowels. Leave other phones unaltered.
    ranges = []
    for v in segs:
        if v["kind"] != "vowel":
            continue
        i = max(0, round(v["t0"] * rate))
        j = min(len(x), round(v["t1"] * rate))
        if j - i < 0.16 * rate:
            continue
        f0 = guide[round(i / 480) : round(j / 480)]
        if np.mean(f0 > 0) < 0.65:
            continue
        hz = float(np.median(f0[f0 > 0]))
        if not 65 <= hz <= 450:
            continue
        filt = kernel(x, ref, i, j, hz, *params)
        if filt is not None:
            ranges.append((i, j, hz, filt))
    z = x.copy()
    weight = np.zeros_like(z)
    for n, (i, j, hz, filt) in enumerate(ranges):
        pad = round(0.025 * rate)
        linked_left = n > 0 and ranges[n - 1][1] == i
        linked_right = n + 1 < len(ranges) and ranges[n + 1][0] == j
        a = i - pad if linked_left else i
        b = j + pad if linked_right else j
        r = np.arange(b - a)
        fade = min(round(0.048 * rate), int(0.27 * (j - i)))
        left = 2 * pad if linked_left else fade
        right = 2 * pad if linked_right else fade
        alpha = (
            np.sin(
                0.5 * np.pi * np.minimum(1, np.minimum(r / left, (b - a - r) / right))
            )
            ** 2
        )
        lo = max(0, a - len(filt))
        hi = min(len(x), b + len(filt))
        new = fftconvolve(x[lo:hi], filt, "same")[a - lo : b - lo]
        g = np.sqrt(np.dot(alpha, x[a:b] ** 2) / max(np.dot(alpha, new**2), 1.0e-14))
        z[a:b] += alpha * (np.clip(g, 0.38, 2.5) * new - x[a:b])
        weight[a:b] += alpha
    if np.max(weight) > 1 + 1.0e-6:
        raise ValueError("Overlapping vowel windows")
    if not np.isfinite(z).all():
        raise ValueError("Non-finite resonance output")
    return z
