"""Resolve singer settings in the API. Project, plan and render in the worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

from . import composite
from .catalog import (
    CATALOG,
    PIN,
    RANGES,
    ROOT,
    WASM,
    digest,
    resolve_controls,
    schema,
    validate,
)


def score_digest(score):
    """A worker can stage the same immutable score at a different local path."""
    return digest({k: v for k, v in score.items() if k != "source_musicxml_path"})


def project(score, args, template, policy, limit):
    from src.api.score import expanded_score_for_synthesis, score_duration_seconds
    from src.musicxml.hidden_notation import visible_notes

    if args.get("expand_repeats"):
        score = expanded_score_for_synthesis(score)
    parts = [p for p in score["parts"] if p["part_id"] == args["part_id"]]
    if len(parts) != 1 or not 0 < score_duration_seconds(score) <= limit:
        raise ValueError("Choose one supported part within the duration limit")
    tempos = sorted(
        (max(0, t["offset_beats"]), t["bpm"])
        for t in score.get("tempos", [])
        if t.get("bpm", 0) > 0
    )

    def seconds(beat):
        at, total, bpm = 0, 0, 120
        for pos, speed in tempos:
            if pos > beat:
                break
            total += (pos - at) * 60 / bpm
            at, bpm = pos, speed
        return total + (beat - at) * 60 / bpm

    cantonese = args["language"] in ("zh-yue", "yue")
    notes = []
    tie = False
    end = 0
    raw = parts[0]["notes"]
    visible = {id(n) for n in visible_notes(raw)}
    voices = set()
    indexed = ((i, n) for i, n in enumerate(raw) if id(n) in visible)
    for index, n in sorted(indexed, key=lambda x: x[1]["offset_beats"]):
        if n.get("is_rest"):
            continue
        start, dur, midi = n["offset_beats"], n["duration_beats"], n["pitch_midi"]
        measure = n.get("measure_number") or 1
        if n.get("voice") is not None:
            voices.add(n["voice"])
        if (
            len(voices) > 1
            or not math.isfinite(start)
            or not math.isfinite(dur)
            or start < end - 1e-6
            or not dur > 0
            or midi is None
            or not 0 <= midi <= 127
        ):
            raise ValueError(f"Prepare a single melodic line at measure {measure}")
        adjacent = bool(notes and abs(start - end) < 1e-6)
        kind = n.get("tie_type")
        text = (n.get("lyric") or "").strip()
        if text.startswith("+"):
            # The score's hold marker: no syllable of its own, the one before carries on.
            text = ""
        end = start + dur
        event = {
            "index": index,
            "source_id": n.get("id"),
            "tie": kind,
            "offset_beats": start,
            "duration_beats": dur,
            "extended": bool(n.get("lyric_is_extended")),
            "measure": measure,
            "midi": midi,
        }
        if tie or kind in ("stop", "continue"):
            if not (
                adjacent
                and tie
                and kind in ("stop", "continue")
                and notes[-1]["midi"] == midi
            ):
                raise ValueError(f"Invalid tie at measure {measure}")
            if text and text != (notes[-1]["lyric"] or {}).get("text"):
                raise ValueError(f"Conflicting tied lyric at measure {measure}")
            notes[-1]["dur"] = seconds(end) - notes[-1]["t"]
            notes[-1]["source_indices"].append(index)
            notes[-1]["events"].append(event)
        else:
            if not text and not (n.get("lyric_is_extended") and adjacent):
                raise ValueError(f"Missing syllable at measure {measure}")
            if text and not cantonese and (
                not re.fullmatch(
                    r"[A-Za-zÀ-ÖØ-öø-ÿŒœ\u0300-\u036f’'.,!?;:…()\- ]+", text
                )
                or not any(c.isalpha() for c in text)
            ):
                raise ValueError(f"Unsupported lyric at measure {measure}")
            notes.append(
                {
                    "id": f"{args['part_id']}-{index}",
                    "source_indices": [index],
                    "events": [event],
                    "measure": measure,
                    "t": seconds(start),
                    "dur": seconds(end) - seconds(start),
                    "midi": midi,
                    "lyric": {"text": text, "syllabic": n.get("syllabic") or "single"}
                    if text
                    else None,
                }
            )
        tie = kind in ("start", "continue")
    if not notes or tie or len(notes) > 5000:
        raise ValueError("Invalid note count or unfinished tie")
    if cantonese:
        from .cantonese import resolve_notes

        # Render the confirmed mode. Offline score probes may omit a quote.
        if "_chimera" in args:
            mode = args["_chimera"]["controls"].get("cantonese_mode", "non-tonal")
        else:
            mode = args.get("cantonese_mode", "non-tonal")
        resolve_notes(notes, mode)
    pitches = [n["midi"] for n in notes]
    low, high = RANGES[template]
    shift = (
        12 * math.floor((low + high - min(pitches) - max(pitches)) / 24 + 0.5)
        if policy == "fit"
        else 0
    )
    for n in notes:
        n["midi"] += shift
    for index, n in enumerate(notes):
        n["phrase_end"] = (
            index + 1 == len(notes) or notes[index + 1]["t"] > n["t"] + n["dur"] + 0.001
        )
    return {
        "projection_version": 1,
        "notes": notes,
        "score_duration_seconds": score_duration_seconds(score),
        "lyric_selection": args.get("lyric_selection"),
        "language": "yue" if cantonese else args["language"],
        "part_id": args["part_id"],
        "shift_semitones": shift,
        "pitch_policy": policy,
        "expand_repeats": bool(args.get("expand_repeats")),
        "pitch_range": [min(pitches) + shift, max(pitches) + shift],
        "outside": sum(not low <= n["midi"] <= high for n in notes),
    }


def release_manifest():
    files = (
        WASM,
        ROOT / "worker.mjs",
        ROOT / "cmudict.txt.gz",
        ROOT / "lyrics.mjs",
        ROOT / "engine.py",
        ROOT / "catalog.py",
    )
    return {
        "engine": PIN,
        "catalog": digest(CATALOG),
        "artifacts": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files
        },
    }


def revision():
    return digest(release_manifest())


async def _run(projection, controls, limit, output, watch=None):
    payload = json.dumps(
        {
            "projection": projection,
            "controls": controls,
            "limit": limit,
        },
        allow_nan=False,
        sort_keys=True,
    ).encode()
    if len(payload) > 2_000_000:
        raise ValueError("CHIMERA plan too large")
    binary = WASM
    if "soulx" in controls:
        from src.soulx.runtime import wasm

        binary = wasm()
    cmd = ["node", "--max-old-space-size=256", str(ROOT / "worker.mjs"), str(binary)]
    cmd.append(str(output))
    child = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "")},
    )
    task = asyncio.create_task(child.communicate(payload))
    try:
        while not task.done():
            await asyncio.wait([task], timeout=0.5)
            if watch and not task.done():
                frames = output.stat().st_size // 4 if output.exists() else 0
                # Progress is approximate until the worker finishes the real render.
                estimate = (projection["score_duration_seconds"] + 1) * 48000
                await watch(min(frames / estimate, 1.0))
        data, _ = task.result()
        if child.returncode or len(data) > 16384:
            raise ValueError("CHIMERA host failed")
        result = json.loads(data)
        if "error" in result:
            raise ValueError(result["error"])
        return result
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.wait()
        await asyncio.gather(task, return_exceptions=True)


def resolve_settings(profile, args, *, duration, limit=300, prior=None):
    """Freeze controls and engine version without inspecting notes or lyrics."""
    if not 0 < duration <= limit:
        raise ValueError("Choose a score within the duration limit")
    if args.get("language") not in profile["languages"] or args.get(
        "require_solfege_lyrics"
    ):
        raise ValueError("Choose a supported lyric language and mode")
    if any(
        k in args
        for k in (
            "voice_color",
            "voice_id",
            "articulation",
            "gender",
            "airiness",
            "clarity",
            "intensity",
        )
    ) or args.get("solfege_pronunciation_patch"):
        raise ValueError("Use only native CHIMERA controls for this singer")
    combined = profile.get("engine") == composite.ENGINE
    fields = (
        composite.schema(composite.effective(profile, args["language"]))
        if combined
        else schema()
    )
    request = validate(args.get("chimera", {}), fields)
    if bool(request.get("base_take_id")) != bool(prior):
        raise ValueError("Invalid reference take")
    policy = request.get("pitch_policy", (prior or {}).get("pitch_policy", "written"))
    patch = request.get("controls", {})
    previous = (prior or {}).get("controls")
    if combined:
        controls, changes = composite.resolve(
            profile, args["language"], patch, previous
        )
    else:
        controls, changes = resolve_controls(profile, patch, previous)
    return {
        "engine": profile["engine"],
        "singer": profile["id"],
        **({"language": args["language"]} if combined else {}),
        "revision": composite.revision() if combined else revision(),
        "profile": digest(profile),
        "controls": controls,
        "pitch_policy": policy,
        "fit_template": profile["fit_template"],
        "changes": changes,
        "base_take_id": request.get("base_take_id"),
        "limit": limit,
    }


async def render(score, args, watch=None, *, pool=None):
    frozen = args["_chimera"]
    combined = frozen["engine"] == composite.ENGINE
    if combined:
        from src.api.voicebank_cache import get_manifest_voicebank_metadata

        profile = get_manifest_voicebank_metadata(frozen["singer"])
        if (
            pool is None
            or digest(profile) != frozen["profile"]
            or frozen["language"] != args["language"]
            or profile["engine"] != composite.ENGINE
        ):
            raise ValueError("Composite singer or language mismatch")
    if (
        frozen["revision"] != (composite.revision() if combined else revision())
        or frozen["singer"] != args["voicebank"]
    ):
        raise ValueError("CHIMERA version or singer changed")
    projection = project(
        score, args, frozen["fit_template"], frozen["pitch_policy"], frozen["limit"]
    )
    with tempfile.TemporaryDirectory(prefix="chimera-") as tmp:
        file = Path(tmp) / "voice.f32"

        async def progress(fraction):
            await watch(0.45 * fraction)

        plan = await asyncio.wait_for(
            _run(
                projection,
                frozen["controls"],
                frozen["limit"],
                file,
                progress if combined and watch else watch,
            ),
            600,
        )
        import numpy as np

        if combined:
            if watch:
                await watch(0.5)
            file = await asyncio.wait_for(
                pool.convert(Path(tmp), frozen["controls"], watch), 1650
            )
            if watch:
                await watch(1.0)
        pcm = np.fromfile(file, dtype="<f4")
        if (
            len(pcm) != plan["render_frames"]
            or len(pcm) <= 48000
            or not np.isfinite(pcm).all()
        ):
            raise ValueError("Invalid CHIMERA frames")
        return {
            "waveform": pcm,
            "shift_semitones": projection["shift_semitones"],
            "pitch_range": projection["pitch_range"],
            "outside": projection["outside"],
            "sample_rate": 48000,
            "billable_seconds": (len(pcm) - 48000) / 48000,
        }


def bind_price(plan, duration, credits, *, item_id, instrumental=0):
    from src.backend.synthesis_pricing import SYNTHESIS_PRICING_VERSION

    from .catalog import unit

    engine = plan.get("engine", "chimera")
    price = {
        "pricingUnitSeconds": unit(engine),
        "pricingVersion": SYNTHESIS_PRICING_VERSION,
        "engine": engine,
    }
    price["pricingDigest"] = digest(
        [price, item_id, round(duration * 1000), credits, instrumental]
    )
    return {**plan, **price}
