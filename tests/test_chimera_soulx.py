"""Local composite singer contracts. Does not initialize an LLM or a GPU."""

import asyncio
import contextlib
import functools
import itertools
import json
import sys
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
from src.soulx.inference import HOP, LIMIT, RATE, Converter, chunks, finish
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


def sung(size, rests=()):
    """One held sound with silences between the given seconds."""
    edges = [0, *(t for rest in rests for t in rest), size]
    return [
        {"kind": "vowel", "t0": a, "t1": b}
        for a, b in zip(edges[::2], edges[1::2], strict=True)
    ]


def split(size, rests=(), cuts=()):
    """Check the rules for every split. Return (lead, start, end) in seconds."""
    pieces = list(chunks(round(size * RATE), sung(size, rests), cuts))
    assert pieces[0][:2] == (0, 0) and pieces[-1][2] == round(size * RATE)
    for (_, _, end), (lead, start, _) in itertools.pairwise(pieces):
        assert end == start and start - lead >= RATE // 2
    for lead, start, end in pieces:
        assert lead % HOP == start % HOP == 0 and lead <= start < end
        assert end - lead <= LIMIT < 30 * RATE
    return [tuple(round(x / RATE, 2) for x in piece) for piece in pieces]


def test_splits_prefer_rest_then_phrase_then_word_then_syllable():
    syllables = [[t / 2, "syllable"] for t in range(1, 90)]
    words = [[t, "word"] for t in range(3, 45, 4)]
    phrases = [[12.0, "phrase"], [21.0, "phrase"]]
    cuts = sorted(syllables + words + phrases)
    # A rest wins even if other breaks come later. Otherwise use the last one.
    assert split(45, [(14, 15), (17, 18)], cuts)[0] == (0, 0, 17.5)
    assert split(45, [], cuts)[0] == (0, 0, 21)
    assert split(45, [], sorted(syllables + words))[0] == (0, 0, 27)
    assert split(45, [], syllables)[0] == (0, 0, 28)
    assert split(45)[0] == (0, 0, 28)
    # A gap below 0.2 s is not a rest.
    assert split(45, [(14, 14.19)], phrases)[0] == (0, 0, 21)
    # A hyphenated word stays whole when a word start is in range.
    inside = [[20.0, "word"], [26.0, "syllable"]]
    assert split(45, [], inside)[0] == (0, 0, 20)


def test_split_limits():
    # Short takes stay whole, including those with a rest or punctuation.
    assert split(29.9, [(15, 16)], [[20.0, "phrase"]]) == [(0, 0, 29.9)]
    # The first rest comes too late. Previously this made a 35 s piece.
    assert split(45, [(34, 36)])[0] == (0, 0, 28)
    # Held notes, long silences and every length around the limit stay bounded.
    for size in (29.98, 30, 30.5, 31, 57.5, 58, 300):
        split(size)
    assert split(90, [(5, 80)])[0] == (0, 0, 28)
    # Cut where the next word starts, never after it.
    assert split(45, [], [[20.019, "word"]])[0] == (0, 0, 20)


def test_run_up_is_the_block_before():
    phrases = [[t, "phrase"] for t in (5.0, 10.0, 15.0, 29.0, 39.0)]
    assert split(57, [], phrases) == [(0, 0, 15), (10, 15, 39), (29, 39, 57)]
    # Rests bound a block too. Silence from the cut itself is no run-up.
    rests = [(13, 14), (19, 21), (38, 40)]
    assert split(49.9, rests) == [(0, 0, 20), (13.5, 20, 39), (20, 39, 49.9)]
    # When the block does not fit, start at its earliest word that does.
    words = [[float(t), "word"] for t in range(1, 50, 3)]
    assert split(50, [], [*words, [27.0, "phrase"]])[1] == (22, 27, 50)
    # Without any word start keep half a second.
    assert split(50, [], [[27.0, "phrase"]])[1] == (26.5, 27, 50)


class Tensor(np.ndarray):
    """The few tensor methods the assembly uses, without installing PyTorch."""

    float = cpu = lambda self: self
    numpy = lambda self: np.asarray(self)


@pytest.fixture
def convert(tmp_path, monkeypatch):
    fake = SimpleNamespace(
        manual_seed=lambda seed: None, inference_mode=contextlib.nullcontext
    )
    monkeypatch.setitem(sys.modules, "torch", fake)
    return functools.partial(assemble, tmp_path)


def assemble(tmp_path, segments, cuts, infer, size=45):
    """Run the take assembly with a stand-in for the SoulX model."""
    t = np.arange(size * 48000) / 48000
    (0.5 * np.sin(2 * np.pi * 220 * t)).astype("<f4").tofile(tmp_path / "voice.f32")
    (tmp_path / "voice.f32.segments").write_text(json.dumps(segments))
    (tmp_path / "voice.f32.cuts").write_text(json.dumps(cuts))
    converter = Converter.__new__(Converter)
    # Each sample of the wave is its own position in the take.
    wave = np.arange(size * RATE, dtype=float)[None].view(Tensor)
    guide = np.full((1, size * RATE // HOP), 220.0).view(Tensor)
    converter.prompts = {"voice": (None, None)}
    converter.load = lambda path: (wave, guide)
    converter.model = SimpleNamespace(infer=infer)
    svc = dict(
        seed=1, auto_shift=False, pitch_shift=0, n_steps=1, cfg=1.0, use_fp16=False
    )
    dsp = profile("tenor")["synthesis_control_defaults"]["dsp"]
    converter.run(tmp_path, "voice", svc, dsp)
    return np.fromfile(tmp_path / "finished.f32", "<f4")


def test_pieces_join_straight_at_their_own_time(convert, monkeypatch):
    monkeypatch.setattr("src.soulx.inference.finish", lambda raw, *_: raw)
    sent = []

    def infer(prompt, wave, _, guide, **settings):
        assert guide.shape[-1] * HOP == wave.shape[-1]
        sent.append((int(wave[0, 0]), wave.shape[-1]))
        # Alternate the sign by piece so that a blend would be visible.
        ramp = 0.2 + wave / (45 * RATE) / 2
        return ramp * (-1) ** (len(sent) - 1), 0

    cuts = [[10.0, "phrase"], [16.0, "word"], [20.0, "phrase"]]
    out = convert(sung(45), cuts, infer)[::2]
    assert sent == [(0, 20 * RATE), (16 * RATE, 29 * RATE)]
    assert len(out) == 45 * RATE
    ideal = 0.2 + np.arange(45 * RATE) / (45 * RATE) / 2
    ideal[20 * RATE :] *= -1
    # Compare away from the resampling filter. Nothing moved and nothing was mixed.
    keep = np.abs(np.arange(45 * RATE) - 20 * RATE) > 20
    keep[:20] = keep[-20:] = False
    assert np.allclose(out[keep], ideal[keep], atol=1e-3)


def test_one_gain_for_all_pieces_and_no_conversion_of_silence(convert):
    calls = []

    def infer(prompt, wave, _, guide, **settings):
        # Only the second piece is too loud.
        calls.append(wave.shape[-1])
        tone = np.sin(2 * np.pi * 220 * wave / RATE)
        return tone * (0.5 if len(calls) == 1 else 1.96), 0

    out = convert(sung(45, [(20, 22)]), [], infer)
    first, second = (np.abs(out[a * 48000 : (a + 1) * 48000]).max() for a in (5, 35))
    assert second < 1 and second / first == pytest.approx(1.96 / 0.5, rel=0.02)
    calls.clear()
    silent = [{"kind": "vowel", "t0": a, "t1": a + 2} for a in (1, 88)]
    convert(silent, [], infer, size=90)
    assert len(calls) == 2


def test_dsp():
    t = np.arange(24000) / 24000
    x = 0.2 * np.sin(2 * np.pi * 120 * t) + 0.15 * np.sin(2 * np.pi * 600 * t)
    f = np.full(50, 120.0)
    dsp = profile("bass")["synthesis_control_defaults"]["dsp"]
    y = finish(x, f, x, [{"kind": "vowel", "t0": 0.2, "t1": 0.8}], dsp)
    assert len(y) == len(x) and np.isfinite(y).all()
    assert np.array_equal(x[:4000], y[:4000]) and not np.allclose(x, y)
    with pytest.raises(ValueError):
        finish(x[:-2], f, x, [], dsp)
