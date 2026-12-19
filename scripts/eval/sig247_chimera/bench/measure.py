#!/usr/bin/env python3
"""Pitch and timing checks for a render from bench/render.mjs (its .wav and .json).

Per written note, on the rendered audio (YIN f0, 5 ms hop):
  - pitch: median f0 over the note's middle (25 %..90 % of its length) → cents from the written
    pitch; nearest-semitone correct; mean absolute deviation of every frame (vibrato included)
  - landing: for notes that change pitch, how long after the written beat the f0 is first within
    50 cents of the new note and stays there for 25 ms
Planned vowel onsets (the engine's own segment timeline) are compared with the beats too.

  python measure.py <stem> [<stem> ...]      (stem = path without .wav/.json)
Needs numpy and soundfile (the repo's .venv310 has both).
"""
import json
import sys

import numpy as np
import soundfile as sf


def yin(x, fs, fmin=60.0, fmax=1100.0, hop_s=0.005, win_s=0.04, thresh=0.15):
    hop, w = int(fs * hop_s), int(fs * win_s)
    tau_min, tau_max = int(fs / fmax), int(fs / fmin)
    n = 1 + (len(x) - w - tau_max) // hop
    f0 = np.full(n, np.nan)
    times = (np.arange(n) * hop + w / 2) / fs
    for i in range(n):
        a = x[i * hop: i * hop + w + tau_max].astype(np.float64)
        if np.sqrt(np.mean(a[:w] ** 2)) < 1e-3:
            continue
        # difference function via FFT autocorrelation
        frame = a[:w]
        energy = np.concatenate([[0.0], np.cumsum(a ** 2)])
        e0 = energy[w] - energy[0]
        et = energy[np.arange(tau_max + 1) + w] - energy[np.arange(tau_max + 1)]
        nfft = 1 << int(np.ceil(np.log2(2 * len(a))))
        r = np.fft.irfft(np.fft.rfft(a, nfft) * np.conj(np.fft.rfft(frame, nfft)), nfft)[: tau_max + 1]
        d = e0 + et - 2 * r
        d[0] = 0
        cmnd = d * np.arange(tau_max + 1) / np.maximum(np.cumsum(d), 1e-12)
        cmnd[0] = 1
        cand = np.where(cmnd[tau_min:] < thresh)[0]
        if not len(cand):
            continue
        t = cand[0] + tau_min
        while t + 1 <= tau_max and cmnd[t + 1] < cmnd[t]:
            t += 1
        # octave-error correction: a strong 2nd or 3rd harmonic (F1 sitting on it) makes the first
        # dip under the threshold a fraction of the period; a clearly deeper dip at k·t is the period
        for k in (3, 2):
            lo, hi = k * t - 2, k * t + 3
            if hi <= tau_max:
                j = lo + int(np.argmin(cmnd[lo:hi]))
                if cmnd[t] > 0.04 and cmnd[j] < cmnd[t] - 0.04:
                    t = j
                    break
        if 1 <= t < tau_max:  # parabolic interpolation
            a_, b_, c_ = cmnd[t - 1], cmnd[t], cmnd[t + 1]
            den = a_ - 2 * b_ + c_
            t = t + (0.5 * (a_ - c_) / den if den != 0 else 0)
        f0[i] = fs / t
    return times, f0


def cents(f, midi):
    return 1200 * np.log2(f / (440.0 * 2 ** ((midi - 69) / 12)))


def measure(stem):
    rep = json.load(open(stem + ".json"))
    x, fs = sf.read(stem + ".wav")
    if x.ndim > 1:
        x = x.mean(axis=1)
    times, f0 = yin(x, fs)
    rows = []
    prev_midi = None
    for n in rep["notes"]:
        t, dur, midi = n["t"], n["dur"], n["midi"]
        a, b = t + max(0.06, 0.25 * dur), t + 0.9 * dur
        sel = (times >= a) & (times <= b) & ~np.isnan(f0)
        row = {"t": t, "midi": midi, "text": n["text"], "voiced": int(sel.sum())}
        if sel.sum() >= 3:
            c = cents(f0[sel], midi)
            med = float(np.median(c))
            row.update(median_cents=med, mad_cents=float(np.mean(np.abs(c))), nearest_ok=abs(med) < 50)
        if prev_midi is not None and midi != prev_midi:
            near = np.abs(cents(np.where(np.isnan(f0), 1.0, f0), midi)) < 50
            idx = np.where(times >= t - 0.15)[0]
            land = None
            run = 0
            for i in idx:
                if times[i] > t + dur:
                    break
                run = run + 1 if near[i] else 0
                if run * 0.005 >= 0.025:
                    land = times[i - run + 1] - t
                    break
            row["landing_s"] = land
        prev_midi = midi
        rows.append(row)
    # planned vowel onsets against the beats (non-melisma notes: the n-th planned vowel after a beat)
    vowels = [s for s in rep["segments"] if s["kind"] == "vowel"]
    onset_err = []
    for n in rep["notes"]:
        if n["melisma"]:
            continue
        near = [s["t0"] - n["t"] for s in vowels if abs(s["t0"] - n["t"]) < 0.25]
        if near:
            onset_err.append(min(near, key=abs))
    ok = [r for r in rows if "median_cents" in r]
    lands = [r["landing_s"] for r in rows if r.get("landing_s") is not None]
    missed = [r for r in rows if "landing_s" in r and r["landing_s"] is None]
    summary = {
        "stem": stem.split("/")[-1],
        "notes": len(rows),
        "measured": len(ok),
        "nearest_correct": sum(r["nearest_ok"] for r in ok),
        "mean_abs_median_cents": round(float(np.mean([abs(r["median_cents"]) for r in ok])), 2) if ok else None,
        "max_abs_median_cents": round(float(np.max([abs(r["median_cents"]) for r in ok])), 1) if ok else None,
        "mean_frame_mad_cents": round(float(np.mean([r["mad_cents"] for r in ok])), 2) if ok else None,
        "landing_mean_ms": round(1000 * float(np.mean(lands)), 1) if lands else None,
        "landing_p90_ms": round(1000 * float(np.percentile(lands, 90)), 1) if lands else None,
        "landing_missed": len(missed),
        "planned_vowel_onset_mean_abs_ms": round(1000 * float(np.mean(np.abs(onset_err))), 1) if onset_err else None,
        "planned_vowel_onset_max_ms": round(1000 * float(np.max(np.abs(onset_err))), 1) if onset_err else None,
        "audio_s": round(rep["seconds"], 2),
        "render_s": round(rep["timing"]["renderMs"] / 1000, 2),
        "realtime_x": round(rep["timing"]["realtimeFactor"], 2),
    }
    bad = [r for r in ok if abs(r["median_cents"]) >= 25]
    return summary, rows, bad


if __name__ == "__main__":
    out = []
    for stem in sys.argv[1:]:
        s, rows, bad = measure(stem)
        out.append(s)
        print(json.dumps(s))
        for r in bad:
            print(f"   off by {r['median_cents']:+.0f} c: t={r['t']:.2f} midi={r['midi']} '{r['text']}'")
        json.dump({"summary": s, "notes": rows}, open(stem + ".measure.json", "w"), indent=1)
