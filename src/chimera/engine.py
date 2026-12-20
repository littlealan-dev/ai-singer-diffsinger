"""Score projection and the bounded, offline CHIMERA planner and renderer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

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
    if (
        args.get("lyric_selection")
        and score.get("selected_lyric_selection") != args["lyric_selection"]
    ):
        raise ValueError("Load the selected verse before planning the take")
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
            if text and (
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
        "language": args["language"],
        "part_id": args["part_id"],
        "shift_semitones": shift,
        "pitch_policy": policy,
        "expand_repeats": bool(args.get("expand_repeats")),
        "pitch_range": [min(pitches) + shift, max(pitches) + shift],
        "outside": sum(not low <= n["midi"] <= high for n in notes),
    }


def frozen_projection(score, args):
    plan = args["_chimera"]
    projection = project(
        score, args, plan["fit_template"], plan["pitch_policy"], plan["limit"]
    )
    if digest(projection) != plan["projection"]:
        raise ValueError("CHIMERA score changed")
    return projection


def release_manifest():
    files = (
        WASM,
        ROOT / "worker.mjs",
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


async def _run(projection, controls, limit, expected=None, output=None, watch=None):
    payload = json.dumps(
        {
            "projection": projection,
            "controls": controls,
            "expected": expected,
            "limit": limit,
        },
        allow_nan=False,
        sort_keys=True,
    ).encode()
    if len(payload) > 2_000_000:
        raise ValueError("CHIMERA plan too large")
    cmd = ["node", "--max-old-space-size=256", str(ROOT / "worker.mjs"), str(WASM)]
    if output:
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
                await watch(output.stat().st_size // 4 if output.exists() else 0)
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


_planner = asyncio.Semaphore(1)


async def prepare(profile, score, args, *, limit=300, prior=None):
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
    request = validate(args.get("chimera", {}), schema())
    if bool(request.get("base_take_id")) != bool(prior):
        raise ValueError("Invalid reference take")
    policy = request.get("pitch_policy", (prior or {}).get("pitch_policy", "written"))
    controls, changes = resolve_controls(
        profile, request.get("controls", {}), (prior or {}).get("controls")
    )
    projection = project(score, args, profile["fit_template"], policy, limit)

    async def plan():
        async with _planner:
            return await _run(projection, controls, limit)

    try:
        result = await asyncio.wait_for(plan(), 5)
    except (OSError, TimeoutError) as exc:
        raise ValueError("CHIMERA planner unavailable. Retry later.") from exc
    return {
        "score_digest": score_digest(score),
        "engine": "chimera",
        "singer": profile["id"],
        "revision": revision(),
        "profile": digest(profile),
        "controls": controls,
        "pitch_policy": policy,
        "fit_template": profile["fit_template"],
        "shift": projection["shift_semitones"],
        "pitch_range": projection["pitch_range"],
        "outside": projection["outside"],
        "changes": changes,
        "projection": digest(projection),
        "plan": result,
        "base_take_id": request.get("base_take_id"),
        "limit": limit,
    }


async def render(score, args, watch=None):
    frozen = args["_chimera"]
    if frozen["revision"] != revision() or frozen["singer"] != args["voicebank"]:
        raise ValueError("CHIMERA version or singer changed")
    projection = args.get("_projection") or frozen_projection(score, args)
    if digest(projection) != frozen["projection"]:
        raise ValueError("CHIMERA projection changed")
    with tempfile.TemporaryDirectory(prefix="chimera-") as tmp:
        file = Path(tmp) / "voice.f32"
        plan = await asyncio.wait_for(
            _run(
                projection,
                frozen["controls"],
                frozen["limit"],
                frozen["plan"]["hash"],
                file,
                watch,
            ),
            600,
        )
        import numpy as np

        pcm = np.fromfile(file, dtype="<f4")
        if (
            plan != frozen["plan"]
            or len(pcm) != plan["render_frames"]
            or not np.isfinite(pcm).all()
        ):
            raise ValueError("Invalid CHIMERA frames")
        return {
            "waveform": pcm,
            "sample_rate": 48000,
            "billable_seconds": (len(pcm) - 48000) / 48000,
        }


def bind_price(plan, duration, credits, *, item_id, instrumental=0):
    from src.backend.synthesis_pricing import SYNTHESIS_PRICING_VERSION

    from .catalog import unit

    price = {
        "pricingUnitSeconds": unit(),
        "pricingVersion": SYNTHESIS_PRICING_VERSION,
        "engine": "chimera",
    }
    price["pricingDigest"] = digest(
        [price, item_id, round(duration * 1000), credits, instrumental]
    )
    return {**plan, **price}
