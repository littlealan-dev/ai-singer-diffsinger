"""Composite singer settings shared by the API and GPU worker. No inference imports."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from .catalog import ARTIC, PIN, RANGES, ROOT, SOURCE, digest, validate

ENGINE = "chimera_soulx"
PACKAGE = ROOT.parent / "soulx"
INDEX = json.loads((PACKAGE / "bundle.json").read_text())
PROMPTS = {
    f"vocalset-{p.stem}-v1": p.name
    for p in map(Path, INDEX["sha256"])
    if p.parent.name == "prompts"
}


def capabilities():
    from src.api.voicebank_cache import get_engine_capabilities

    return get_engine_capabilities(ENGINE)


def revision():
    # The lightweight API ships the release index, never the weights.
    files = [
        ROOT / f
        for f in (
            "worker.mjs",
            "lyrics.mjs",
            "cmudict.txt.gz",
            "engine.py",
            "catalog.py",
            "composite.py",
            "cantonese.py",
        )
    ]
    files += sorted(PACKAGE.glob("*.py"))
    files += [
        ROOT.parent / "pronunciation" / name
        for name in ("cantonese.py", "yue_hk.json", "yue.tsv.gz")
    ]
    return digest(
        [
            INDEX,
            capabilities(),
            [hashlib.sha256(p.read_bytes()).hexdigest() for p in files],
        ]
    )


def merge(original, patch):
    result = copy.deepcopy(original)
    for key, value in patch.items():
        result[key] = (
            merge(result.get(key, {}), value) if isinstance(value, dict) else value
        )
    return result


def leaves(data, prefix=""):
    for key, value in data.items():
        if isinstance(value, dict):
            yield from leaves(value, prefix + key + ".")
        else:
            yield prefix + key, value


def effective(profile, language):
    if language not in profile["languages"]:
        raise ValueError("Unsupported singer language")
    result = merge(profile, profile["language_overrides"].get(language, {}))
    result["selected_language"] = language
    return result


def _fields(caps, profile):
    language = (profile or {}).get("selected_language")
    return {
        k: spec
        for k, spec in caps["controls"].items()
        if not language or spec.get("language", language) == language
    }


def _schema(fields, limits, *, public):
    props = {}
    if not isinstance(limits, dict) or limits.keys() - fields.keys():
        raise ValueError("Unknown control limit")
    for k, spec in fields.items():
        bound = limits.get(k, {})
        if "type" not in spec:
            nested = _schema(spec, bound, public=public)
            if nested["properties"]:
                props[k] = nested
            continue
        if not spec["writable"] and public:
            if bound:
                raise ValueError("Cannot unlock a fixed control")
            continue
        item = {"type": spec["type"], "description": spec["description"]}
        if "enum" in spec:
            item["enum"] = spec["enum"]
        if bound and (set(bound) != {"min", "max"} or "min" not in spec):
            raise ValueError("Invalid singer limit")
        if "min" in spec:
            lo, hi = bound.get("min", spec["min"]), bound.get("max", spec["max"])
            if not spec["min"] <= lo <= hi <= spec["max"]:
                raise ValueError("Invalid singer bounds")
            item.update(minimum=lo, maximum=hi)
        props[k] = item
    return {"type": "object", "additionalProperties": False, "properties": props}


def schema(profile=None, caps=None):
    c = caps or capabilities()
    limits = profile.get("synthesis_control_limits", {}) if profile else {}
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "pitch_policy": {"type": "string", "enum": c["pitch_policy"]["enum"]},
            "base_take_id": {"type": "string", "minLength": 1},
            "controls": _schema(_fields(c, profile), limits, public=True),
        },
    }


def defaults(fields):
    return {
        k: (defaults(v) if "type" not in v else v["default"]) for k, v in fields.items()
    }


def resolve(profile, language, patch, base=None, caps=None):
    c = caps or capabilities()
    p = effective(profile, language)
    fields = _fields(c, p)
    rules = schema(p, c)["properties"]["controls"]
    edits = validate(patch, rules)
    start = merge(defaults(fields), p["synthesis_control_defaults"])
    start["body"] = p["body"]
    # Unset anatomy inherits the body blend. Omitted offsets allow absolute holds.
    for key in ("articOffsets", "articHold", "bodyShape"):
        start[key] = p["synthesis_control_defaults"].get(key, {})
    prior = base if base is not None else start
    result = merge(prior, edits)
    check = validate(
        result, _schema(fields, p.get("synthesis_control_limits", {}), public=False)
    )
    if result.keys() != fields.keys() or check != result:
        raise ValueError("Incomplete or invalid singer")
    if result["articHold"].keys() & result["articOffsets"].keys():
        raise ValueError("Choose either hold or offset per articulator")
    if (
        result["vowelRounding"]["amount"]
        and {"lipProt", "lipWidth"} & result["articHold"].keys()
    ):
        raise ValueError("Disable vowel rounding before holding lip shape")
    before = dict(leaves(prior))
    changes = {}
    for k, v in leaves(result):
        old = before.get(k, 0 if k.startswith("articOffsets.") else None)
        if old != v:
            changes[k] = [old, v]
    return result, changes


def validate_profile(p, c):
    if (
        not isinstance(c, dict)
        or c.get("chimera_revision") != PIN
        or c.get("soulx_revision") != INDEX["soulx_revision"]
        or c.get("runtime", {}).get("bundle") != INDEX["bundle"]
        or p.get("fit_template") not in RANGES
        or p.get("voice_colors") != []
        or not p.get("languages")
        or not set(p["languages"]) <= {"en", "de", "zh-yue"}
        or set(p["language_details"]) != set(p["languages"])
        or p["language_overrides"].keys() - set(p["languages"])
    ):
        raise ValueError("Invalid composite profile or release")
    fields = c["controls"]
    public = _schema(fields, {}, public=True)["properties"]
    if (
        set(public)
        != set(SOURCE)
        | {"articHold", "articOffsets", "dsp", "vowelRounding", "cantonese_mode"}
        or fields["cantonese_mode"].get("language") != "zh-yue"
        or fields["cantonese_mode"].get("type") != "string"
        or fields["cantonese_mode"].get("enum") != ["non-tonal", "tonal"]
        or set(public["dsp"]["properties"]) != {"resonance"}
        or set(public["dsp"]["properties"]["resonance"]["properties"])
        != {"reference_strength", "envelope_shift_down_fraction", "low_weight_db"}
        or set(public["vowelRounding"]["properties"]) != {"amount"}
        or any(
            set(public[k]["properties"]) != set(ARTIC)
            for k in ("articHold", "articOffsets")
        )
    ):
        raise ValueError("Unsupported composite capabilities")
    for lang in p["languages"]:
        if set(p["language_overrides"].get(lang, {})) - {
            "synthesis_control_defaults",
            "body",
            "synthesis_control_limits",
        }:
            raise ValueError("Invalid language override")
        settings, _ = resolve(p, lang, {}, caps=c)
        if (
            set(settings["body"]) != {"female", "child"}
            or settings["soulx"]["prompt_id"] not in PROMPTS
        ):
            raise ValueError("Missing body or VocalSet reference")
        svc = settings["soulx"]
        if (
            svc["auto_shift"]
            or svc["pitch_shift"]
            or svc["use_fp16"]
            or settings["dsp"]["continuity"]
            != {
                "revision": "round19",
                "operator": "OR",
                "phase_rotation_degrees_gt": 36,
                "amplitude_loss_gt": 0.25,
            }
            or settings["dsp"]["reference_gain"] <= 0
        ):
            raise ValueError("Unsupported conversion recipe")


def public_catalog():
    c = capabilities()
    return {key: c[key] for key in ("controls", "pitch_policy")}
