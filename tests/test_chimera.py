"""No external services. WASM integration tests run after building the pinned wrapper."""

import asyncio
import hashlib
import io
import json
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.api.voicebank_cache import (
    get_enabled_manifest_voicebanks,
    get_manifest_voicebank_metadata,
)
from src.backend import sing_all, sing_all_package
from src.backend.orchestrator import Orchestrator
from src.backend.premium_routing import PremiumSynthesisRouting
from src.backend.synthesis_pricing import estimate_synthesis_credits
from src.chimera import catalog, choir, engine

SINGER = "chimera_female_rehearsal"
VECTORS = json.loads(
    Path(__file__).with_name("fixtures").joinpath("chimera_reference.json").read_text()
)
built = pytest.mark.skipif(
    not catalog.WASM.exists(), reason="Build src/chimera/wrapper before the audio tests"
)


@pytest.fixture
def singer(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("CHIMERA_ENABLED", "true")
    monkeypatch.setenv("CHIMERA_VOCAL_CREDIT_DURATION_SECONDS", "60")
    monkeypatch.setenv("VOICEBANK_MANIFEST_PATH", str(Path(__file__).parent/"fixtures/chimera_pilot.json"))
    return get_manifest_voicebank_metadata(SINGER)


def song(case):
    beat = 0
    notes = []
    for midi, duration, lyric, syllabic in case["notes"]:
        notes.append(
            {
                "offset_beats": beat,
                "duration_beats": duration,
                "pitch_midi": midi,
                "lyric": lyric,
                "syllabic": syllabic,
            }
        )
        beat += duration
    return {
        "parts": [{"part_id": "P", "notes": notes}],
        "tempos": [{"offset_beats": 0, "bpm": case["bpm"]}],
    }


def args(lang):
    return {
        "part_id": "P",
        "voicebank": SINGER,
        "language": lang,
        "chimera": {"pitch_policy": "fit"},
    }


def test_shared_capabilities(singer):
    from src.api.voicebank_cache import (
        resolve_voicebank_path,
        resolve_voicebank_text_path,
    )
    from src.backend.llm_prompt import build_prompt_bundle
    from src.backend.sing_all_judgment import check_style_reply, style_reply_schema

    profiles = [{**singer, "id": str(i)} for i in range(15)]
    for count in (1, 15):
        prompt = build_prompt_bundle(
            [], True, voicebank_details=profiles[:count]
        ).full_prompt_text
        assert prompt.count("engine_capabilities=") == 1
    assert (
        "engine_capabilities="
        not in build_prompt_bundle(
            [], True, voicebank_details=profiles, role="preprocess"
        ).full_prompt_text
    )
    rules = style_reply_schema([{"voice": SINGER, "rowId": "a"}], {SINGER: singer})
    for field, ok in [
        ({"brightness": 0.7}, True),
        ({"body": {"female": 0}}, False),
        ({"airiness": 0.5}, False),
    ]:
        reply = {"rows": {"a": {"chimera": {"controls": field}}}}
        assert bool(check_style_reply(reply, rules)) != ok
    for reader in (resolve_voicebank_path, resolve_voicebank_text_path):
        with pytest.raises(FileNotFoundError):
            reader(SINGER)


def test_rates(monkeypatch, singer):
    for secs, expected in [(1, 1), (30.001, 1), (60, 1), (60.001, 2), (120, 2)]:
        e = estimate_synthesis_credits(
            vocal_duration_seconds=secs,
            vocal_pricing_unit_seconds=catalog.unit(),
            vocal_part_id="P",
            expand_repeats=False,
            has_instrumental_parts=True,
            instrumental_charge_required=True,
            instrumental_charge_scope="score",
        )
        assert e.total_estimated_credits == expected + 1
        assert e.to_dict()["vocal_part"]["pricing_unit_seconds"] == 60
    for value in ["", "0", "-1", "true", "1.5"]:
        monkeypatch.setenv("CHIMERA_VOCAL_CREDIT_DURATION_SECONDS", value)
        assert not catalog.enabled()
        with pytest.raises(ValueError):
            catalog.unit()


def test_controls(singer):
    values, _ = catalog.resolve_controls(singer, {})
    assert (
        values["pressure"] == 9 and values["vibrato"] == 10 and len(catalog.ARTIC) == 17
    )
    for patch in [
        {"pressure": False},
        {"tension": -0.1},
        {"style": "neutral"},
        {"drift": 0},
        {"f0": 200},
        {"brightness": float("nan")},
    ]:
        with pytest.raises(ValueError):
            catalog.validate({"controls": patch}, catalog.schema())
    for patch in [
        {"body": {"female": 0}},
        {"articHold": {"jaw": 1}, "articOffsets": {"jaw": 0.1}},
    ]:
        with pytest.raises(ValueError):
            catalog.resolve_controls(singer, patch)
    assert (
        catalog.resolve_controls(singer, {"voiced": False, "brightness": 0})[0][
            "voiced"
        ]
        is False
    )


def test_projection():
    score = song(VECTORS[0])
    score["tempos"] = [{"offset_beats": 1, "bpm": 60}]
    notes = score["parts"][0]["notes"]
    notes[0].update(tie_type="start")
    notes[1].update(tie_type="stop", lyric=None)
    score["parts"][0]["notes"] = notes[:3]
    projection = engine.project(score, args("de"), "tenor", "written", 300)
    assert projection["notes"][0]["dur"] == 1.5
    assert projection["notes"][0]["source_indices"] == [0, 1]
    notes[2].update(offset_beats=1)
    with pytest.raises(ValueError):
        engine.project(score, args("de"), "tenor", "written", 300)


def test_plus_lyric_holds_the_syllable():
    """The parser writes "+" on a lyric-less note that holds the syllable before it."""

    def held(lyric, start):
        score = song(
            {"notes": [(67, 1, "Nacht,", "single"), (64, 1, lyric, None)], "bpm": 72}
        )
        score["parts"][0]["notes"][1].update(lyric_is_extended=True, offset_beats=start)
        return engine.project(score, args("de"), "tenor", "written", 300)

    projection = held("+", 1)
    assert [n["lyric"] for n in projection["notes"]] == [
        {"text": "Nacht,", "syllabic": "single"},
        None,
    ]
    assert projection == held("", 1)
    with pytest.raises(ValueError, match="Missing syllable"):
        held("+", 2)  # after a rest there is no syllable to hold


@built
def test_rehearsal_profiles(singer, monkeypatch):
    from src.api.voicebank import get_voicebank_info

    male = get_voicebank_info("chimera_male_rehearsal")
    assert male["profile_gender"] == "male"
    assert male["supported_gender_presentations"] == ["male"]
    assert male["languages"] == singer["languages"] == ["de", "la", "en"]
    assert male["language_details"] == singer["language_details"]
    assert singer["fit_template"] == "alto"
    assert catalog.RANGES[singer["fit_template"]] == (55, 74)
    assert male["fit_template"] == "bass"
    assert catalog.RANGES[male["fit_template"]] == (40, 62)
    monkeypatch.setenv("CHIMERA_SING_ALL_ENABLED", "true")
    eligible = {v["id"] for v in choir.voices(get_enabled_manifest_voicebanks())}
    assert {SINGER, male["id"]} <= eligible

    native = {k: spec[0] for k, spec in catalog.SOURCE.items()}
    assert native["vibrato"] == 35
    for profile, female in ((male, 0), (singer, 1)):
        settings = engine.resolve_settings(profile, {"language": "de"}, duration=1)
        assert settings["pitch_policy"] == "written"
        assert settings["controls"] == {
            **native,
            "vibrato": 10,
            "body": {"female": female, "child": 0},
        }

    monkeypatch.setenv("APP_ENV", "prod")
    assert not any(v.get("engine") == "chimera" for v in get_enabled_manifest_voicebanks())


@built
def test_chimera_pronunciation():
    subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("chimera_lyrics.test.mjs"))],
        check=True,
    )


@built
@pytest.mark.parametrize("voice_id", [SINGER, "chimera_male_rehearsal"])
def test_english_worker_uses_adaptive_wrapper(singer, voice_id):
    profile = get_manifest_voicebank_metadata(voice_id)
    request = {**args("en"), "voicebank": voice_id}
    case = {
        "bpm": 110,
        "notes": [
            (64, 1, "Cut", "single"),
            (65, 0.25, "+", None),
            (62, 1, "now", "single"),
            (62, 1, "hot", "single"),
            (60, 1, "soup", "single"),
        ],
    }
    frozen = engine.resolve_settings(profile, request, duration=3)
    assert "cmudict.txt.gz" in engine.release_manifest()["artifacts"]
    score = song(case)
    score["parts"][0]["notes"][1]["lyric_is_extended"] = True
    result = asyncio.run(engine.render(score, {**request, "_chimera": frozen}))
    samples = result["waveform"]
    assert np.isfinite(samples).all()
    assert 0.01 < np.max(np.abs(samples)) < 1
    assert result["billable_seconds"] == pytest.approx(4.25 * 60 / 110, abs=1 / 48000)


@built
def test_english_demo_soprano_lyric_extends_zing(singer):
    from src.api.score import parse_score

    score = parse_score(Path("ui/public/demo-scores/amazing-grace.xml"), verse_number=1)
    request = {**args("en"), "part_id": score["parts"][0]["part_id"]}
    projection = engine.project(score, request, "alto", "written", 300)
    lyrics = [n["lyric"] for n in projection["notes"]]
    assert [lyric["text"] if lyric else None for lyric in lyrics[:6]] == [
        "A",
        None,
        "ma",
        "zing",
        None,
        None,
    ]
    assert lyrics[3]["syllabic"] == "end"


@built
def test_gated_discovery(singer, monkeypatch):
    assert singer in get_enabled_manifest_voicebanks()
    assert not choir.voices([singer])
    monkeypatch.setenv("APP_ENV", "prod")
    assert not catalog.enabled()
    assert singer not in get_enabled_manifest_voicebanks()


@built
@pytest.mark.parametrize(
    "case,frames,template,shift,sha",
    [
        (
            VECTORS[0],
            459429,
            "alto",
            0,
            "0ef99c46637640f802746fef0264b51df5ab8789df8daacdbbdc343303d8e34d",
        ),
        (
            VECTORS[1],
            528000,
            "alto",
            0,
            "76bd4158111d8dae8425edf1ddc637cf56760486cf4ba9fdf98b30cabb1404be",
        ),
        (
            VECTORS[0],
            459429,
            "tenor",
            -12,
            "a5676e9eec2cd7f16fbd0d3e8bbacd224f0b88f98af9a13dac6af12205a7ca72",
        ),
        (
            VECTORS[1],
            528000,
            "tenor",
            -12,
            "120894e334e1b7264efb9503142e0682fac60c9c5f0cc61daf0c6e89af241b4a",
        ),
    ],
)
def test_reference_audio(case, frames, template, shift, sha, singer):
    # Keep the original Tenor recordings as independent regression cases.
    if template == "tenor":
        singer = {**singer, "fit_template": template}
    score = song(case)
    request = args(case["language"])
    # The archived Alto and Tenor recordings used straight tone.
    request["chimera"]["controls"] = {"vibrato": 0}
    frozen = engine.resolve_settings(singer, request, duration=10)
    assert frozen["controls"]["vibrato"] == 0
    assert "plan" not in frozen and "projection" not in frozen
    result = asyncio.run(engine.render(score, {**request, "_chimera": frozen}))
    assert result["shift_semitones"] == shift
    samples = result["waveform"].astype(np.float64)
    assert len(samples) == frames
    wav = io.BytesIO()
    with wave.open(wav, "wb") as out:
        out.setparams((1, 2, 48000, 0, "NONE", ""))
        out.writeframes(
            (samples * (0.891 / max(abs(samples))) * 32767).astype("<i2").tobytes()
        )
    assert hashlib.sha256(wav.getvalue()).hexdigest() == sha
    assert result["billable_seconds"] == pytest.approx(frames / 48000 - 1)


@built
def test_mixed_routes(singer, monkeypatch, tmp_path):
    path = tmp_path / "singers.json"
    data = json.loads(Path("tests/fixtures/chimera_pilot.json").read_text())
    row = next(v for v in data["voicebanks"] if v["id"] == SINGER)
    row.update(
        languages=["es"], language_details={"es": {"label": "Spanish", "aliases": []}}
    )
    path.write_text(json.dumps(data))
    monkeypatch.setenv("VOICEBANK_MANIFEST_PATH", str(path))
    singer = get_manifest_voicebank_metadata(SINGER)
    monkeypatch.setenv("CHIMERA_SING_ALL_ENABLED", "true")
    o = object.__new__(Orchestrator)
    o._settings = SimpleNamespace(
        synthesis_max_duration_seconds=300, backend_use_storage=False
    )
    o._logger = Mock()
    o._job_store = Mock()
    o._premium_routing = PremiumSynthesisRouting("sing_all")

    def dispatcher(name):
        return SimpleNamespace(
            route=SimpleNamespace(variant=name), mode="http", dispatch=AsyncMock()
        )

    o._premium_synthesis_dispatcher = dispatcher("premium")
    o._synthesis_dispatcher = dispatcher("standard")
    o._chimera_dispatcher = dispatcher("chimera")
    selection = {"id": "l", "number": "1", "name": "Verse 1"}
    score = song({"notes": [(60, 122, "la", "single")], "bpm": 120})
    score["selected_lyric_selection"] = selection
    score["parts"] = [dict(score["parts"][0], part_id=p) for p in "SATB"]
    rows = [
        {
            "rowId": p,
            "sourcePartId": p,
            "partId": p,
            "include": True,
            "hasWords": True,
            "voice": SINGER if p in "AB" else "dummy",
        }
        for p in "SATB"
    ]
    summary = {
        "parts": [{"part_id": p, "lyric_selections": [selection]} for p in "SATB"]
    }
    items = sing_all.build_items(
        rows, mode="lyrics", duration_seconds=61, instrumental_charge_required=True
    )
    asyncio.run(
        choir.bind_items(o, items, rows, [singer], {}, summary, "uid", "sid", "es")
    )
    assert [i["creditsReserved"] for i in items] == [3, 2, 3, 2, 1]
    for take in items[:4]:
        arguments = (
            {
                "part_id": take["rowId"],
                "language": "es",
                "voicebank": SINGER,
                "lyric_selection": selection,
                "_chimera": take["chimeraPlan"],
            }
            if choir.is_native(take)
            else {}
        )
        asyncio.run(
            o._dispatch_synthesis_job(
                "sid",
                take["rowId"],
                user_id="uid",
                score=score,
                arguments=arguments,
                input_path=None,
                output_storage_path=None,
                billing_components=["vocal"],
                originating_turn_id=None,
                sing_all_take=True,
            )
        )
    assert [
        c.args[0] for c in o._premium_synthesis_dispatcher.dispatch.await_args_list
    ] == ["S", "T"]
    assert [c.args[0] for c in o._chimera_dispatcher.dispatch.await_args_list] == [
        "A",
        "B",
    ]
    o._synthesis_dispatcher.dispatch.assert_not_awaited()
    quote = {
        "uid": "uid",
        "sessionId": "sid",
        "scoreId": "score",
        "scoreVersion": 1,
        "quoteId": "quote",
        "choicesHash": sing_all.choices_hash({}, {}, items),
        "choices": {},
        "judgment": {},
        "items": items,
        "rows": rows,
        "total": 11,
    }
    parent = sing_all.job_from_quote(quote, title="Example", job_id="parent")
    parent["finalScoreVersion"] = 1
    assert len({t["childJobId"] for t in parent["items"][:4]}) == 4
    for t in parent["items"][:4]:
        t["status"] = "failed" if t["rowId"] == "A" else "done"
    retry = sing_all.retry_items(parent, job_id="new", instrumental_required=False)
    old = choir.refresh_retry(parent, retry)
    assert len(retry) == 4 and sum(t.get("carried", False) for t in retry) == 3
    assert sing_all.retry_quote(parent, retry)["total"] == 2
    monkeypatch.setenv("CHIMERA_VOCAL_CREDIT_DURATION_SECONDS", "45")
    assert choir.refresh_retry(parent, retry) != old
    assert sing_all.retry_quote(parent, retry)["total"] == 2
    monkeypatch.setenv("SING_ALL_SINGING_TRANSPORT", "render_job")
    with pytest.raises(ValueError):
        choir.refresh_retry(parent, retry)


def test_shared_origin():
    original = np.ones((48000, 2))
    assert sing_all_package.align_audio(original, 48000, 0) is original
    delayed = sing_all_package.align_audio(original, 48000, 0.4)
    assert np.flatnonzero(delayed[:, 0])[0] == 19200


def test_mixed_export_and_cache(monkeypatch, tmp_path):
    import soundfile as sf
    from test_sing_all_package import _fixture, _zip

    from src.backend import song_zip

    _job, o, writes, _, wavs = _fixture(monkeypatch, tmp_path)
    o._job_store.get_job("second")["audioTrack"] = {"score_zero_seconds": 0.4}
    for i, (name, rate) in enumerate((("first", 44100), ("second", 48000))):
        data = np.zeros(rate * 2)
        data[int(rate * (0.1 + 0.4 * i))] = 0.75
        sf.write(wavs[name], data, rate)
    asyncio.run(sing_all_package.run_package("parent", o))
    with _zip(writes) as archive:
        for name in archive.namelist():
            if name.endswith(".wav"):
                wave_data, rate = sf.read(io.BytesIO(archive.read(name)))
                assert np.argmax(np.abs(wave_data)) == rate // 2
            elif name.endswith(".mp3"):
                mixed, rate = sf.read(io.BytesIO(archive.read(name)), always_2d=True)
                assert abs(int(np.argmax(np.abs(mixed[:, 0]))) - rate // 2) < 10
        assert b"0.4 s" in archive.read("Song-Title - Sing All/README.txt")
    db = Mock()
    db.get_all.return_value = []
    state = SimpleNamespace(id="song", user_id="owner")
    sources = {
        "first": SimpleNamespace(name="Soprano"),
        "second": SimpleNamespace(name="Alto"),
    }
    sounds = [song_zip.TrackSound(bank=0, program=1)]
    manifest = {
        "takes": [
            {"mode": "lyrics", "part_key": k, "source_job_id": k} for k in sources
        ],
        "recipe": {"mixes": "all"},
        "sounds": song_zip._stored_sounds(sounds),
        "soundfont": "test",
        "midi_sha256": "test",
    }

    def keys():
        return [
            mix.identity
            for mix in song_zip._plan(db, state, o, manifest, sources, [], sounds)
        ]

    before = keys()
    manifest["takes"][1]["origin"] = 0.4
    assert before and set(before).isdisjoint(keys())


def test_selected_line():
    score = song(VECTORS[0])
    request = args("de")
    score["repeat_expansion_available"] = False
    with pytest.raises(ValueError):
        engine.project(
            score, {**request, "expand_repeats": True}, "tenor", "written", 300
        )
    part = score["parts"][0]
    notes = part["notes"]
    notes.insert(0, {"is_hidden": True, "offset_beats": 0})
    notes[2].update(lyric=None, lyric_is_extended=True)
    for note in notes:
        note["offset_beats"] += 2
    projection = engine.project(score, request, "tenor", "written", 300)
    assert projection["notes"][0]["source_indices"] == [1]
    assert projection["notes"][0]["t"] == pytest.approx(120 / VECTORS[0]["bpm"])
    assert projection["notes"][1]["lyric"] is None
    notes[2]["lyric_is_extended"] = False
    with pytest.raises(ValueError, match="Missing syllable"):
        engine.project(score, request, "tenor", "written", 300)


@built
def test_written_controls_and_reference(singer):
    o = object.__new__(Orchestrator)
    o._settings = SimpleNamespace(synthesis_max_duration_seconds=300)
    o._chimera_dispatcher = Mock()
    o._job_store = Mock()
    score = song({"notes": [(60, 2, "la", "single")], "bpm": 120})
    req = {**args("la"), "chimera": {"controls": {"pressure": 10}}}

    def plan(request):
        return asyncio.run(o._resolve_native_take(request, score, "s", "u", duration=1))

    a = plan(req)
    score["source_musicxml_path"] = "/worker/score.xml"
    assert plan(req) == a
    o._sessions = SimpleNamespace(
        get_snapshot=AsyncMock(
            return_value={"score_id": "score", "current_score": {"version": 1}}
        )
    )
    o._job_store.get_job.return_value = {
        "userId": "u",
        "sessionId": "s",
        "status": "completed",
        "scoreId": "score",
        "scoreVersionNo": 1,
        "chimeraPlan": a,
    }
    change = {
        **req,
        "chimera": {"base_take_id": "prior", "controls": {"brightness": 0.65}},
    }
    b = plan(change)
    assert a["identity"] == b["identity"]
    assert b["pitch_policy"] == "written"
    assert b["controls"]["pressure"] == 10 and b["changes"] == {
        "brightness": [0.25, 0.65]
    }

    def sound(request, p):
        return asyncio.run(engine.render(score, {**request, "_chimera": p}))["waveform"]

    assert not np.array_equal(sound(req, a), sound(change, b))
    o._job_store.get_job.return_value["userId"] = "foreign"
    with pytest.raises(ValueError):
        plan(change)
    with pytest.raises(ValueError):
        plan({**req, "engine": "diffsinger"})
    with pytest.raises(ValueError):
        sound(req, {**a, "revision": "expired"})


@built
def test_stored_score_reaches_the_worker(singer, monkeypatch):
    """Dispatch saves only the selected score. The worker derives the projection."""
    store = {}

    def upload_bytes(bucket_name, data, dest_path, content_type=None):
        assert isinstance(data, bytes) and isinstance(dest_path, str)
        store[(bucket_name, dest_path)] = data

    monkeypatch.setattr("src.backend.orchestrator.upload_bytes", upload_bytes)
    monkeypatch.setattr(
        "src.backend.orchestrator.download_bytes",
        lambda bucket, path: store[(bucket, path)],
    )
    o = object.__new__(Orchestrator)
    o._settings = SimpleNamespace(
        synthesis_max_duration_seconds=300,
        backend_use_storage=True,
        storage_bucket="bucket",
    )
    o._logger = Mock()
    o._job_store = Mock()
    o._synthesis_tasks = {}
    o._synthesis_dispatcher = Mock()
    o._chimera_dispatcher = SimpleNamespace(
        route=SimpleNamespace(
            variant="chimera", lease_seconds=90, max_dispatch_attempts=3
        ),
        mode="http",
        dispatch=AsyncMock(),
    )
    score = song({"notes": [(60, 2, "la", "single")], "bpm": 120})
    request = args("la")
    request["_chimera"] = asyncio.run(
        o._resolve_native_take(request, score, "s", "u", duration=1)
    )
    asyncio.run(
        o._dispatch_synthesis_job(
            "s",
            "job",
            user_id="u",
            score=score,
            arguments=request,
            input_path=None,
            output_storage_path=None,
            billing_components=["vocal"],
            originating_turn_id=None,
        )
    )
    spec = json.loads(o._job_store.update_job.call_args.kwargs["synthesisSpecJson"])
    assert spec["scoreStoragePath"] == "sessions/u/s/jobs/job/score.json"
    assert len(store) == 1
    assert "projectionStoragePath" not in spec and "projection" not in spec
    assert spec["scoreDigest"] == engine.score_digest(score)
    ran = {}

    async def run(_session_id, _score, arguments, _job_id, _user_id, **_kw):
        assert _score == score
        ran.update(arguments)

    o._run_synthesis_job = run
    o._renew_job_lease_until_cancelled = AsyncMock()
    job = {
        "sessionId": "s",
        "userId": "u",
        "dispatchRoute": "chimera",
        "engine": "chimera",
        "chimeraPlan": request["_chimera"],
        "synthesisSpecJson": json.dumps(spec),
    }
    asyncio.run(o.run_dispatched_synthesis_job("job", job, attempt=1, worker_id="w"))
    assert ran == request


@built
def test_cancel_and_reap(monkeypatch, singer):
    processes = []
    create = asyncio.create_subprocess_exec

    async def observed(*args, **kw):
        child = await create(*args, **kw)
        processes.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observed)
    score = song(VECTORS[1])
    request = args("la")

    async def run():
        native = engine.resolve_settings(singer, request, duration=10)

        async def stop(_):
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await engine.render(score, {**request, "_chimera": native}, stop)

    asyncio.run(run())
    assert len(processes) == 1 and all(
        child.returncode is not None for child in processes
    )
