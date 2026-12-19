#!/usr/bin/env python3
"""Write <outdir>/index.html: every render of the evaluation set with a player, grouped, with its
pitch summary and style features. Open it straight from disk (file://)."""
import html
import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
GROUPS = [
    ("listening", "Listening set: neutral style, breaths at lyric punctuation", "Same tune in English and Latin; German on two tunes. Soprano = female body, tenor = male body."),
    ("pitch", "Straight tone (no vibrato): the pitch-accuracy renders", ""),
    ("styles", "Styles (rule-based, intensity 0.8)", "Same score, one style per render: compare each against neutral."),
    ("singers", "Singers: body presets and blends", "bass and tenor are the same male anatomy (identical audio); 'bigbass' is a larger anatomy set by parameters."),
    ("reference", "Reference: SIG-247 custom C++ prototype (SATB + piano mix)", "Not a like-for-like comparison: mixed with piano and reverb."),
]
measures = {}
for d in ("listening", "pitch", "singers"):
    f = out / d / "measure.jsonl"
    if f.exists():
        for line in f.read_text().splitlines():
            if line.startswith("{"):
                s = json.loads(line)
                measures[s["stem"]] = s
feat = {}
ft = out / "styles" / "features.txt"
if ft.exists():
    lines = ft.read_text().splitlines()
    keys = lines[0].split()[1:]
    for l in lines[1:]:
        p = l.split()
        feat[p[0]] = dict(zip(keys, p[1:]))
parts = ["<!doctype html><meta charset=utf-8><title>SIG-247 CHIMERA renders</title>",
         "<style>body{font:14px -apple-system,sans-serif;margin:24px;max-width:1100px}h2{margin-top:28px}"
         ".r{display:grid;grid-template-columns:300px 320px 1fr;gap:10px;align-items:center;border-bottom:1px solid #eee;padding:4px 0}"
         ".m{color:#666;font-size:12px}audio{width:320px;height:32px}</style>",
         "<h1>SIG-247 · CHIMERA evaluation renders</h1><p class=m>Dry mono, normalised to −1 dBFS. Rendered by "
         "scripts/eval/sig247_chimera (engine ee2eb02).</p>"]
for d, title, about in GROUPS:
    wavs = sorted((out / d).glob("*.wav")) if (out / d).exists() else []
    if not wavs:
        continue
    parts.append(f"<h2>{html.escape(title)}</h2><p class=m>{html.escape(about)}</p>")
    for w in wavs:
        stem = w.stem
        m = measures.get(stem)
        info = ""
        if m:
            info = f"{m['nearest_correct']}/{m['notes']} notes right · mean |error| {m['mean_abs_median_cents']} c (max {m['max_abs_median_cents']}) · pitch lands {m['landing_mean_ms']} ms after the beat"
        elif stem in feat:
            f = feat[stem]
            info = " · ".join(f"{k} {v}" for k, v in f.items())
        parts.append(f"<div class=r><div>{html.escape(stem)}</div><audio controls preload=none src='{d}/{w.name}'></audio><div class=m>{html.escape(info)}</div></div>")
(out / "index.html").write_text("\n".join(parts), encoding="utf-8")
print(out / "index.html")
