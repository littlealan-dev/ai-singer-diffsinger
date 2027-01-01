"""Local composite singer contracts. Does not initialize an LLM or a GPU."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.api.voicebank import get_voicebank_info, list_voicebanks
from src.api.voicebank_cache import get_manifest_voicebank_metadata
from src.backend import sing_all, sing_all_judgment
from src.backend.orchestrator import Orchestrator
from src.backend.premium_routing import PremiumSynthesisRouting
from src.chimera import choir, composite, engine
from src.soulx.inference import chunks, finish
from src.soulx.runtime import RenderPool


@pytest.fixture(autouse=True)
def gated(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.delenv("VOICEBANK_MANIFEST_PATH", raising=False)
    monkeypatch.setenv("CHIMERA_SOULX_ENABLED", "true")
    monkeypatch.setenv("CHIMERA_SOULX_SING_ALL_ENABLED", "true")
    monkeypatch.setenv("CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS", "53")
    monkeypatch.setenv("CHIMERA_VOCAL_CREDIT_DURATION_SECONDS", "60")


def profile(part):
    return get_manifest_voicebank_metadata("chimera_soulx_" + part)


@pytest.mark.parametrize("language", ["en", "de", "zh-yue"])
def test_released_profiles(language, monkeypatch):
    profiles = [p for p in list_voicebanks() if p.get("engine") == composite.ENGINE]
    assert len(profiles) == 4
    for bank, reference in zip(profiles, ["f8", "f8", "m5", "m8"], strict=True):
        p = get_voicebank_info(bank["id"])
        plan = engine.resolve_settings(p, {"language": language}, duration=55)
        c = plan["controls"]
        assert plan["engine"] == composite.ENGINE and plan["language"] == language
        assert c["soulx"]["prompt_id"] == "vocalset-" + reference + "-v1"
        assert c["vibrato"] == (15 if reference == "m8" or language == "de" else 10)
        assert c["vowelRounding"]["amount"] == (1.55 if reference == "m8" else 0)
        if language == "zh-yue":
            assert p["language_details"][language]["romanization"] == "Jyutping"
            assert c["cantonese_mode"] == "non-tonal"
            assert c["articOffsets"] == {}
        else:
            assert "cantonese_mode" not in c
            if reference == "m8":
                assert c["articOffsets"] == {"larynx": -0.5, "lipProt": 0.1}
        if p["fit_template"] == "alto":
            assert c["body"]["female"] == (0.85 if language == "de" else 1)
        assert engine.bind_price(plan, 55, 2, item_id="P")["pricingUnitSeconds"] == 53
        with pytest.raises(ValueError):
            engine.resolve_settings(p, {"language": "la"}, duration=55)
    monkeypatch.delenv("CHIMERA_SOULX_ENABLED")
    assert not [b for b in list_voicebanks() if b.get("engine") == composite.ENGINE]


PATCH = {
    "vowelRounding": {"amount": 1.0},
    "dsp": {
        "resonance": {
            "reference_strength": 0.65,
            "envelope_shift_down_fraction": 0.08,
            "low_weight_db": 2.6,
        }
    },
}


@pytest.mark.parametrize("mode", ["non-tonal", "tonal"])
def test_cantonese_confirmed_mode_and_phrase_readings(mode):
    p = profile("bass")
    args = {
        "part_id": "B",
        "language": "zh-yue",
        "chimera": {"controls": {"cantonese_mode": mode}},
    }
    plan = engine.resolve_settings(p, args, duration=6)
    assert plan["controls"]["cantonese_mode"] == mode
    assert plan["changes"] == (
        {"cantonese_mode": ["non-tonal", "tonal"]} if mode == "tonal" else {}
    )
    # Worker uses the frozen choice even if the original style request is absent.
    args.pop("chimera")
    args["_chimera"] = plan
    notes = [
        {
            "offset_beats": i,
            "duration_beats": 1,
            "pitch_midi": 48,
            "lyric": text,
            "lyric_is_extended": not text,
        }
        for i, text in enumerate(
            ["海", "", "變", "淡，", "雪", "落", "gwong1", "kwong4"]
        )
    ]
    score = {"parts": [{"part_id": "B", "notes": notes}]}
    projection = engine.project(score, args, "bass", "written", 60)
    assert projection["language"] == "yue"
    sung = projection["notes"]
    assert [(n["lyric"] or {}).get("text") for n in sung] == [
        "hoi2",
        None,
        "bin3",
        "taam5，",
        "syut3",
        "lok6",
        "gwong1",
        "kwong4",
    ]
    assert all(n["midi"] == 48 and n["dur"] == 0.5 for n in sung)
    bends = {i: n["pitch"] for i, n in enumerate(sung) if "pitch" in n}
    expected = {
        0: [{"at": "start", "st": -2.32, "len": 0.18, "max": 0.120}],
        3: [{"at": "start", "st": -2.46, "len": 0.19, "max": 0.095}],
    }
    assert bends == (expected if mode == "tonal" else {})


def test_cantonese_mode_scoped_to_cantonese_and_retained_on_edits():
    p = profile("soprano")
    patch = {"cantonese_mode": "tonal"}
    for language in ("en", "de"):
        with pytest.raises(ValueError):
            composite.resolve(p, language, patch)
    with pytest.raises(ValueError):
        composite.resolve(p, "zh-yue", {"cantonese_mode": "auto"})
    controls, _ = composite.resolve(p, "zh-yue", patch)
    edited, _ = composite.resolve(p, "zh-yue", {"vibrato": 12}, controls)
    assert edited["cantonese_mode"] == "tonal"


def test_explicit_jyutping_in_tonal_mode():
    from src.chimera.cantonese import resolve_notes

    notes = [{"lyric": {"text": s}, "measure": 2} for s in ["hoi2,", "nei5", "daam6"]]
    resolve_notes(notes, "tonal")
    assert notes[0]["pitch"][0]["st"] == -2.32
    assert notes[1]["pitch"][0]["st"] == -2.46
    assert "pitch" not in notes[2]
    resolve_notes(notes, "non-tonal")
    assert all("pitch" not in n for n in notes)
    with pytest.raises(ValueError, match="Jyutping tone"):
        resolve_notes([{"lyric": {"text": "hoi"}, "measure": 3}], "tonal")


def test_cantonese_sing_all_style():
    p = composite.effective(profile("alto"), "zh-yue")
    rows = [{"rowId": "A", "partId": "A", "include": True, "voice": p["id"]}]
    banks = {p["id"]: p}

    async def fake(request, *, response_schema, style):
        row = response_schema["properties"]["rows"]["properties"]["A"]
        controls = row["properties"]["chimera"]["properties"]["controls"]
        assert controls["properties"]["cantonese_mode"]["enum"] == [
            "non-tonal",
            "tonal",
        ]
        return json.dumps(
            {"rows": {"A": {"chimera": {"controls": {"cantonese_mode": "tonal"}}}}}
        )

    result = asyncio.run(
        sing_all_judgment.style_judgment(
            "tonal Cantonese", rows, banks, prompt="mock", model="mock", call=fake
        )
    )
    changes = sing_all.style_changes(rows, result["controls"], banks)
    assert changes["A"]["native"]["cantonese_mode"] == "non-tonal → tonal"

    o = object.__new__(Orchestrator)
    o._settings = SimpleNamespace(synthesis_max_duration_seconds=300)
    item = dict(itemId="a", rowId="A", type="take", mode="lyrics", estimatedSeconds=6)
    asyncio.run(
        choir.bind_items(
            o,
            [item],
            rows,
            [p],
            result,
            {"parts": [{"part_id": "A"}]},
            "u",
            "s",
            "zh-yue",
        )
    )
    assert item["chimeraPlan"]["controls"]["cantonese_mode"] == "tonal"
    assert choir.refresh_retry({"jobId": "j", "finalScoreVersion": 1}, [item])
    assert item["chimeraPlan"]["controls"]["cantonese_mode"] == "tonal"


def test_edits_preserve_voice_and_base():
    bass = profile("bass")
    original, _ = composite.resolve(bass, "de", {})
    updated, delta = composite.resolve(bass, "de", PATCH, original)
    assert delta["dsp.resonance.low_weight_db"] == [5.0, 2.6]
    assert delta["vowelRounding.amount"] == [1.55, 1.0]
    assert original["soulx"] == updated["soulx"]
    assert original["dsp"]["continuity"] == updated["dsp"]["continuity"]
    assert original["dsp"]["resonance"]["low_weight_db"] == 5
    assert composite.resolve(bass, "de", {}, updated) == (updated, {})


@pytest.mark.parametrize(
    "patch",
    [
        {"soulx": {"pitch_shift": 3}},
        {"dsp": {"continuity": {"amplitude_loss_gt": 0.8}}},
        {"body": {"female": 1}},
        {"vowelRounding": {"amount": -1}},
        {"articHold": {"lipWidth": 0.2}},
        {"articHold": {"larynx": 0}},
        {"dsp": {"resonance": {"low_weight_db": True}}},
        {"dsp": {"resonance": {"low_weight_db": float("inf")}}},
        {"dsp": {"resonance": {"envelope_shift_down_fraction": 0.16}}},
        {"dsp": {"resonance": {"profile": "dark"}}},
    ],
)
def test_invalid_or_locked_edits(patch):
    with pytest.raises(ValueError):
        composite.resolve(profile("bass"), "en", patch)


def test_per_singer_limits():
    s = profile("alto")
    s["synthesis_control_limits"] = {
        "dsp": {"resonance": {"low_weight_db": {"min": 0, "max": 2}}}
    }
    with pytest.raises(ValueError):
        composite.resolve(s, "en", PATCH)


def test_mixed_style():
    p = profile("alto")
    p = dict(composite.effective(p, "de"), selected_language="de")
    rows = [
        {"rowId": "A", "include": True, "voice": p["id"]},
        {"rowId": "S", "include": True, "voice": "ds"},
    ]
    banks = {
        p["id"]: p,
        "ds": {"id": "ds", "voice_colors": [], "synthesis_control_defaults": {}},
    }

    async def fake(request, *, response_schema, style):
        assert request["rows"][0]["defaults"]["vibrato"] == 15
        assert request["rows"][0]["body"]["female"] == 0.85
        assert request["engine_capabilities"][composite.ENGINE]["controls"]["dsp"][
            "resonance"
        ]["low_weight_db"]["writable"]
        a = response_schema["properties"]["rows"]["properties"]["A"]["properties"][
            "chimera"
        ]["properties"]
        assert a["controls"]["type"] == "OBJECT"
        assert "additionalProperties" not in a["controls"]
        assert set(a) == {"controls"} and "soulx" not in a["controls"]["properties"]
        return json.dumps(
            {
                "rows": {
                    "A": {"chimera": {"controls": PATCH}},
                    "S": {
                        "voiceColor": None,
                        "clarity": 0,
                        "intensity": 0,
                        "gender": 0,
                        "airiness": 0,
                    },
                }
            }
        )

    res = asyncio.run(
        sing_all_judgment.style_judgment(
            "round", rows, banks, prompt="mock", model="mock", call=fake
        )
    )
    changes = sing_all.style_changes(rows, res["controls"], banks)
    assert changes["A"]["native"]["dsp.resonance.low_weight_db"] == "0 → 2.6"


@pytest.mark.parametrize("group", [True, False])
def test_tier_and_retry(group):
    p = profile("tenor")
    o = object.__new__(Orchestrator)
    o._settings = SimpleNamespace(
        backend_use_storage=False, synthesis_max_duration_seconds=300
    )
    o._premium_routing = PremiumSynthesisRouting("sing_all")

    def dispatcher(tier):
        return SimpleNamespace(
            mode="http", route=SimpleNamespace(variant=tier), dispatch=AsyncMock()
        )

    o._synthesis_dispatcher = dispatcher("standard")
    o._premium_synthesis_dispatcher = dispatcher("premium")
    o._chimera_dispatcher = None
    o._job_store = Mock()
    o._logger = Mock()
    args = {"part_id": "T", "language": "en", "voicebank": p["id"]}
    item = {
        "itemId": "t",
        "type": "take",
        "rowId": "T",
        "estimatedSeconds": 54,
        "mode": "lyrics",
    }
    asyncio.run(
        choir.bind_items(
            o,
            [item],
            [{"rowId": "T", "partId": "T", "voice": p["id"], "include": True}],
            [p],
            {},
            {"parts": [{"part_id": "T"}]},
            "u",
            "s",
            "en",
        )
    )
    assert item["creditsReserved"] == 2 and item["unitSeconds"] == 53
    assert choir.refresh_retry({"jobId": "j", "finalScoreVersion": 1}, [item])
    args["_chimera"] = item["chimeraPlan"]
    asyncio.run(
        o._dispatch_synthesis_job(
            "s",
            "j",
            user_id="u",
            score={},
            arguments=args,
            input_path=None,
            output_storage_path=None,
            billing_components=["vocal"],
            originating_turn_id=None,
            sing_all_take=group,
        )
    )
    assert o._job_store.update_job.call_args.kwargs["dispatchRoute"] == (
        "premium" if group else "standard"
    )


def test_exclusive_then_shared(monkeypatch):
    async def run(mixed):
        pool = RenderPool(4)
        seen = []

        async def take(i):
            async with pool.slot(i):
                seen.append(tuple(pool.active))
                await asyncio.sleep(0.01)

        await asyncio.gather(*(take(i) for i in (False, False, True, True)))
        assert seen[-1] == ((2, 2) if mixed else (0, 1))

    asyncio.run(run(False))
    monkeypatch.setenv("SOULX_RENDER_SLOTS", "2")
    monkeypatch.setenv("SOULX_MIXED_INFERENCE", "true")
    asyncio.run(run(True))


def test_timeline_and_dsp():
    segments = [
        {"kind": "vowel", "t0": 0, "t1": 22},
        {"kind": "vowel", "t0": 23, "t1": 44},
    ]
    assert list(chunks(45 * 24000, segments)) == [(0, 540000), (540000, 1080000)]
    assert list(chunks(45 * 24000, [])) == [(0, 1080000)]
    t = np.arange(24000) / 24000
    x = 0.2 * np.sin(2 * np.pi * 120 * t) + 0.15 * np.sin(2 * np.pi * 600 * t)
    f = np.full(50, 120.0)
    dsp = profile("bass")["synthesis_control_defaults"]["dsp"]
    y = finish(x, f, x, [{"kind": "vowel", "t0": 0.2, "t1": 0.8}], dsp)
    assert len(y) == len(x) and np.isfinite(y).all()
    assert np.array_equal(x[:4000], y[:4000]) and not np.allclose(x, y)
    with pytest.raises(ValueError):
        finish(x[:-2], f, x, [], dsp)
