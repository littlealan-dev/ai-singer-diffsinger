"""Native singing controls for the SIG-247 pinned wrapper. No style presets."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).parent
WASM = ROOT / "wrapper/target/wasm32-unknown-unknown/release/chimera_sing.wasm"
PIN = "ee2eb0281ac72d1f1dda711ede810908f28b05dc"
RANGES = {
    "soprano": (60, 81),
    "alto": (55, 74),
    "tenor": (48, 69),
    "bass": (40, 62),
    "child": (60, 79),
}
ARTIC = json.loads((ROOT / "articulators.json").read_text())
SOURCE = {
    # Singing default, minimum, maximum, native unit and effect.
    "pressure": (9, 2, 22, "cmH₂O lung pressure"),
    "tension": (0.55, 0, 1, "lax to pressed"),
    "breathiness": (0.15, 0, 1, "fold opening"),
    "brightness": (0.25, 0, 1, "sharper fold closure"),
    "fry": (0, 0, 1, "vocal fry"),
    "roughness": (0.1, 0, 1, "jitter and shimmer"),
    "voiced": (True, None, None, "false suppresses fold vibration"),
    "vibratoDepth": (0, 0, 120, "background vibrato, cents"),
    "vibratoRate": (6, 3.5, 7.5, "Hz"),
    "glide": (0.06, 0.005, 0.6, "seconds outside scored targets"),
    "vibrato": (35, 0, 80, "held vowel, cents"),
}
SHAPES = dict(
    zip(
        ("scale", "pharynx", "tongueRadius", "lipWidth", "foldLength", "openPhase"),
        zip(
            (1, 1, 2.25, 4.6, 1, 0),
            (0.9, 0.88, 2.2, 4.4, 0.67, 0.13),
            (0.74, 0.8, 2.15, 4, 0.35, 0.13),
        ),
    )
)
CATALOG = {
    "revision": PIN,
    "singing": {
        k: {
            "default": d,
            "min": a,
            "max": b,
            "description": s,
            "scope": "held vowel" if k == "vibrato" else "source",
            "writable": True,
            "bounds_source": "engine"
            if k
            in {"voiced", "brightness", "roughness", "fry", "breathiness", "tension"}
            else "engine UI",
            "unit": {
                "pressure": "cmH2O",
                "vibrato": "cents",
                "vibratoDepth": "cents",
                "vibratoRate": "Hz",
                "glide": "s",
                "voiced": "boolean",
            }.get(k, "fraction"),
            "type": "boolean" if k == "voiced" else "number",
        }
        for k, (d, a, b, s) in SOURCE.items()
    },
    "body": "female and child 0..1, locked unless singer supplies limits",
    "bodyShape_male_female_child": SHAPES,
    "bodyWeights": {
        "male": "(1-child)*(1-female)",
        "female": "(1-child)*female",
        "child": "child",
    },
    "gestureTargets": {
        "writable": False,
        "reason": "Requires timed events",
        "keys": [*ARTIC, "abduction", "closure", "breath", "f0", "vibrato"],
    },
    "articulators": ARTIC,
    "articHold": "Absolute target for whole take, omitted by default",
    "articOffsets": "Additive delta, default zero. Validated against every planned target and neutral.",
    "readOnly": {
        "bodyShape": "derived from body, override bounds unknown",
        "f0": "first shifted note in Hz",
        "drift": "5 cents, unknown bounds",
        "scoredGlide": "30 ms",
        "events": "articulators, abduction, closure, breath, f0, vibrato, bend and timed gestures are unavailable",
    },
}


def digest(data):
    return hashlib.sha256(
        json.dumps(
            data, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def unit(engine="chimera"):
    key = (
        "CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS"
        if engine == "chimera_soulx"
        else "CHIMERA_VOCAL_CREDIT_DURATION_SECONDS"
    )
    value = os.getenv(key, "")
    if not value.isascii() or not value.isdecimal() or len(value) > 9 or int(value) < 1:
        raise ValueError("CHIMERA vocal rate unavailable")
    return int(value)


@lru_cache(maxsize=1)
def _compatible(wasm, modified_ns):
    try:
        result = subprocess.run(
            ["node", str(ROOT / "worker.mjs"), str(wasm), "--catalog"],
            capture_output=True,
            check=True,
            timeout=3,
            env={"PATH": os.environ.get("PATH", "")},
        )
        info = json.loads(result.stdout)
        if info.get("englishFinalT") != 1:
            return False
        return info["engineRev"] == PIN and info["articulators"] == {
            key: {k: spec[k] for k in ("min", "max", "neutral")}
            for key, spec in ARTIC.items()
        }
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False


def enabled(*, sing_all=False, engine="chimera"):
    if engine == "chimera_soulx":
        if os.getenv("CHIMERA_SOULX_ENABLED", "").lower() != "true":
            return False
        if sing_all and (
            os.getenv("CHIMERA_SOULX_SING_ALL_ENABLED", "").lower() != "true"
            or os.getenv("SING_ALL_SINGING_TRANSPORT", "dispatch") != "dispatch"
        ):
            return False
        try:
            return bool(unit(engine))
        except ValueError:
            return False
    # Phases 0 and 1 are strictly internal. Production admission belongs to Phase 2.
    if os.getenv("APP_ENV", "").lower() not in {"local", "dev", "test", "development"}:
        return False
    if os.getenv("CHIMERA_ENABLED", "").lower() != "true" or not WASM.is_file():
        return False
    if sing_all and (
        os.getenv("CHIMERA_SING_ALL_ENABLED", "").lower() != "true"
        or os.getenv("SING_ALL_SINGING_TRANSPORT", "dispatch") != "dispatch"
    ):
        return False
    try:
        return bool(unit()) and _compatible(WASM, WASM.stat().st_mtime_ns)
    except (ValueError, OSError):
        return False


def schema(singers=None):
    if any(p.get("engine") == "chimera_soulx" for p in singers or []):
        from . import composite

        return composite.schema(singers[0] if len(singers) == 1 else None)

    def obj(props):
        return {"type": "object", "properties": props, "additionalProperties": False}

    def bounds(a, b):
        return {"type": "number", "minimum": a, "maximum": b}

    props = {
        k: bounds(a, b) if k != "voiced" else {"type": "boolean"}
        for k, (_, a, b, _) in SOURCE.items()
    }
    body = {}
    for key in ("female", "child"):
        limits = [
            s["synthesis_control_limits"]["body"][key]
            for s in singers or []
            if key in s.get("synthesis_control_limits", {}).get("body", {})
        ]
        if singers is None:
            body[key] = bounds(0, 1)
        elif limits:
            body[key] = bounds(
                min(rule["min"] for rule in limits), max(rule["max"] for rule in limits)
            )
    if body:
        props["body"] = obj(body)
    props["articHold"] = obj({k: bounds(v["min"], v["max"]) for k, v in ARTIC.items()})
    props["articOffsets"] = obj(
        {
            k: bounds(v["min"] - v["neutral"], v["max"] - v["neutral"])
            for k, v in ARTIC.items()
        }
    )
    return obj(
        {
            "pitch_policy": {"type": "string", "enum": ["written", "fit"]},
            "base_take_id": {"type": "string", "minLength": 1},
            "controls": obj(props),
        }
    )


def _number(v, a, b):
    if type(v) not in (int, float) or not math.isfinite(v) or not a <= v <= b:
        raise ValueError(f"Expected a finite number in [{a}, {b}]")
    return float(v) or 0.0


def validate(data, spec):
    if spec["type"] == "object":
        fields = spec["properties"]
        if (
            not isinstance(data, dict)
            or data.keys() - fields.keys()
            or set(spec.get("required", ())) - data.keys()
        ):
            raise ValueError("Unsupported CHIMERA controls")
        return {k: validate(v, fields[k]) for k, v in data.items()}
    if "enum" in spec and data not in spec["enum"]:
        raise ValueError("Unsupported control value")
    if spec["type"] == "integer" and type(data) is int:
        _number(data, spec["minimum"], spec["maximum"])
        return data
    if spec["type"] == "number":
        return _number(
            data, spec.get("minimum", -math.inf), spec.get("maximum", math.inf)
        )
    if spec["type"] == "boolean" and type(data) is bool:
        return data
    if (
        spec["type"] == "string"
        and isinstance(data, str)
        and data
        and data in spec.get("enum", [data])
    ):
        return data
    raise ValueError("Invalid CHIMERA control type or choice")


def flattened(data):
    for k, v in data.items():
        if isinstance(v, dict):
            for field, val in v.items():
                yield k + "." + field, val
        else:
            yield k, v


def merge(base, patch):
    return {
        **base,
        **{
            k: ({**base.get(k, {}), **v} if isinstance(v, dict) else v)
            for k, v in patch.items()
        },
    }


def resolve_controls(profile, request, base=None):
    fields = schema()["properties"]["controls"]
    request = validate(request, fields)
    defaults = validate(profile.get("synthesis_control_defaults", {}), fields)
    if "body" in defaults:
        raise ValueError("Use the singer body field")
    original = merge(
        {
            **{k: v[0] for k, v in SOURCE.items()},
            "body": validate(profile["body"], fields["properties"]["body"]),
        },
        defaults,
    )
    prior = base or original
    result = merge(prior, request)
    limits = profile.get("synthesis_control_limits", {})
    if not isinstance(limits, dict):
        raise ValueError("Invalid singer limits")  # noqa: TRY004 - invalid manifest value

    def check(groups, spec, values):
        for k, rule in groups.items():
            item = spec["properties"].get(k, {})
            if not isinstance(rule, dict) or k not in values:
                raise ValueError("Limits require an effective default")
            if item.get("type") == "object":
                check(rule, item, values[k])
            elif item.get("type") == "number" and set(rule) == {"min", "max"}:
                lo, hi = validate(rule["min"], item), validate(rule["max"], item)
                _number(values[k], lo, hi)
            else:
                raise ValueError("Invalid control limit")

    check(limits, fields, original)
    check(limits, fields, result)
    for key, value in result["body"].items():
        if key not in limits.get("body", {}) and value != original["body"][key]:
            raise ValueError("Singer body is fixed")
    if set(result.get("articHold", {})) & set(result.get("articOffsets", {})):
        raise ValueError("Choose either hold or offset per articulator")
    before = dict(flattened(prior))
    return result, {
        k: [before.get(k, 0 if k.startswith("articOffsets.") else None), v]
        for k, v in flattened(result)
        if before.get(k) != v
    }


def validate_profile(p):
    allowed = {
        "id",
        "name",
        "engine",
        "enabled",
        "profile_gender",
        "supported_gender_presentations",
        "languages",
        "language_details",
        "voice_colors",
        "body",
        "fit_template",
        "synthesis_control_defaults",
    } | {
        "synthesis_control_limits",
        "supported_range",
        "optimal_range",
        "selection_priority",
        "supported_voice_types",
        "profile_image",
        "selector_image",
    }
    if (
        set(p) - allowed
        or p.get("voice_colors", []) != []
        or p.get("fit_template") not in RANGES
    ):
        raise ValueError("Invalid CHIMERA singer fields or fit template")
    if not isinstance(p.get("name"), str) or not p["name"].strip():
        raise ValueError("Missing CHIMERA singer name")
    if (
        not isinstance(p.get("languages"), list)
        or not p["languages"]
        or not set(p["languages"]) <= {"de", "la", "es", "en"}
    ):
        raise ValueError("Missing CHIMERA reader")
    if len(set(p["languages"])) != len(p["languages"]) or set(
        p.get("language_details", {})
    ) != set(p["languages"]):
        raise ValueError("Invalid CHIMERA language metadata")
    if not isinstance(p.get("body"), dict) or set(p["body"]) != {"female", "child"}:
        raise ValueError("Invalid CHIMERA body")
    resolve_controls(p, {})
