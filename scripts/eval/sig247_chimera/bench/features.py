#!/usr/bin/env python3
"""Acoustic features of style renders, to check each style rule moves the sound the way it claims.

Over voiced frames (YIN from measure.py):
  centroid_hz     spectral centroid (brightness)
  ring_db         energy 2-4 kHz minus 0-2 kHz (singer's formant / twang)
  h1h2_db         first minus second harmonic (higher = breathier / laxer folds)
  aperiodicity    mean YIN dip (0 = perfectly periodic; breath noise, roughness, fry raise it)
  subharm_db      energy at f0/2 relative to f0 (period doubling, fry, growl)
  vib_cents       std of the f0 track around each note (vibrato and drift)
  voiced_pct      share of frames with a pitch (whisper → ~0)
  edge_*          the same at phrase edges (250 ms after each phrase starts, before it ends), with the
                  pitch deviation from the written note: fry onsets, sobs and falls live there

  python features.py <wav> [<wav> ...]
"""
import sys

import numpy as np
import soundfile as sf

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from measure import yin  # noqa: E402


def features(path):
    x, fs = sf.read(path)
    times, f0 = yin(x, fs)
    w = int(0.04 * fs)
    win = np.hanning(w)
    rows, rows_t = [], []
    for t, f in zip(times, f0):
        a = int(t * fs - w / 2)
        if a < 0 or a + w > len(x):
            continue
        seg = x[a:a + w]
        if np.sqrt(np.mean(seg ** 2)) < 3e-3:
            continue
        sp = np.abs(np.fft.rfft(seg * win, 8192)) ** 2
        fr = np.fft.rfftfreq(8192, 1 / fs)
        cen = float((fr * sp).sum() / sp.sum())
        lo = sp[(fr > 50) & (fr < 2000)].sum()
        hi = sp[(fr >= 2000) & (fr < 4000)].sum()
        row = {"voiced": not np.isnan(f), "centroid": cen, "ring": 10 * np.log10(hi / lo + 1e-12)}
        if not np.isnan(f):
            def band(h, fr=fr, sp=sp, f=f):
                k = (fr > f * h * 0.94) & (fr < f * h * 1.06)
                v = sp[k].max() if k.any() else sp[int(np.argmin(np.abs(fr - f * h)))]
                return 10 * np.log10(v + 1e-20)
            row.update(h1h2=band(1) - band(2), sub=band(0.5) - band(1), f0=f)
        rows.append(row)
        rows_t.append(t)
    v = [r for r in rows if r["voiced"]]
    # vibrato: f0 in cents around a 150 ms moving median
    fv = np.array([r["f0"] for r in v]) if v else np.array([])
    vib = float("nan")
    if len(fv) > 40:
        c = 1200 * np.log2(fv)
        k = 15
        med = np.array([np.median(c[max(0, i - k): i + k]) for i in range(len(c))])
        vib = float(np.std(c - med))
    # aperiodicity: YIN's dip at the chosen period, recomputed coarsely from the f0 track
    ap = []
    for t, f in zip(times, f0):
        if np.isnan(f):
            continue
        a = int(t * fs - w / 2)
        tau = int(round(fs / f))
        if a < 0 or a + w + tau > len(x):
            continue
        s0, s1 = x[a:a + w], x[a + tau:a + tau + w]
        ap.append(float(np.sum((s0 - s1) ** 2) / (np.sum(s0 ** 2) + np.sum(s1 ** 2) + 1e-12)))
    med = lambda k, src=v: float(np.median([r[k] for r in src])) if src else float("nan")
    # phrase onsets (first 250 ms after each phrase-start beat) and phrase ends (last 250 ms)
    onset = {"ap": [], "sub": [], "dev": []}
    try:
        import json
        rep = json.load(open(path[:-4] + ".json"))
        for n in rep["notes"]:
            for key, (a, b) in (("start", (n["t"] - 0.05, n["t"] + 0.25)), ("end", (n["t"] + n["dur"] - 0.3, n["t"] + n["dur"] - 0.05))):
                if not n.get("phrase" + key.capitalize()):
                    continue
                for r, t in zip(rows_t, rows):
                    if a <= r <= b and t["voiced"]:
                        onset["sub"].append(t["sub"])
                        onset["dev"].append(abs(1200 * np.log2(t["f0"] / (440 * 2 ** ((n["midi"] - 69) / 12)))))
    except FileNotFoundError:
        pass
    return {
        "file": path.split("/")[-1].replace(".wav", ""),
        "centroid_hz": round(med("centroid", rows)),
        "ring_db": round(med("ring", rows), 1),
        "h1h2_db": round(med("h1h2"), 1),
        "aperiodicity": round(float(np.median(ap)), 3) if ap else None,
        "subharm_db": round(med("sub"), 1),
        "vib_cents": round(vib, 1),
        "voiced_pct": round(100 * len(v) / max(1, len(rows))),
        "edge_subharm_db": round(float(np.median(onset["sub"])), 1) if onset["sub"] else None,
        "edge_pitch_dev_c": round(float(np.median(onset["dev"]))) if onset["dev"] else None,
    }


if __name__ == "__main__":
    keys = ["centroid_hz", "ring_db", "h1h2_db", "aperiodicity", "subharm_db", "vib_cents", "voiced_pct", "edge_subharm_db", "edge_pitch_dev_c"]
    print("file".ljust(34) + "".join(k.rjust(14) for k in keys))
    for p in sys.argv[1:]:
        f = features(p)
        print(f["file"].ljust(34) + "".join(str(f[k]).rjust(14) for k in keys))
