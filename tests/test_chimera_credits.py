"""Exercise billing only against an isolated emulator on an alternate port."""

import json
import os
import uuid
from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore import Client

from src.backend import credits, firebase_app
from src.backend.job_store import JobStore, cpu_claim
from src.backend.synthesis_pricing import estimate_synthesis_credits
from src.chimera import catalog, engine

host = os.getenv("FIRESTORE_EMULATOR_HOST", "")
project = os.getenv("GCLOUD_PROJECT", "")
pytestmark = pytest.mark.skipif(
    not host.startswith("127.0.0.1:")
    or host.endswith(":8080")
    or not project.startswith("demo-chimera-")
    or not catalog.WASM.is_file(),
    reason="Requires the pinned WASM and an isolated demo-chimera-* Firestore emulator",
)


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("route", ["chimera", "standard", "premium"])
def test_native_claim_and_settle(parent, route, monkeypatch):
    kind = "chimera" if route == "chimera" else "chimera_soulx"
    key = kind.upper() + "_VOCAL_CREDIT_DURATION_SECONDS"
    monkeypatch.setenv(kind.upper() + "_ENABLED", "true")
    monkeypatch.setenv(kind.upper() + "_SING_ALL_ENABLED", "true")
    db = Client(project=project, credentials=AnonymousCredentials())
    monkeypatch.setattr(firebase_app, "_firestore_client", db)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("CHIMERA_ENABLED", "true")
    monkeypatch.setenv(key, "60")
    uid = uuid.uuid4().hex
    jid = uuid.uuid4().hex
    credits.get_or_create_credits(uid, "test@example.com")
    plan = engine.bind_price({"engine": kind}, 60, 1, item_id="P")
    fields = {
        k: plan[k]
        for k in ("engine", "pricingDigest", "pricingVersion", "pricingUnitSeconds")
    }
    context = {"session_id": "sid", "score_id": "score", "score_version_no": 1}
    if parent:
        from src.backend import sing_all_store

        monkeypatch.setenv("CHIMERA_SING_ALL_ENABLED", "true")
        db.collection("sessions").document("sid").set(
            {"userId": uid, "history": [], "scoreId": "score", "currentScoreVersion": 1}
        )
        item = dict(
            type="take",
            itemId="P",
            childJobId=jid,
            estimatedSeconds=60,
            unitSeconds=60,
            creditsReserved=1,
            chimeraPlan=plan,
            **fields,
        )
        parent_doc = {
            "jobId": uid,
            "uid": uid,
            "sessionId": "sid",
            "scoreId": "score",
            "items": [item],
            "quote": {"total": 1, "scoreVersion": 1},
        }
        monkeypatch.setenv(key, "45")
        assert (
            sing_all_store.create_job_with_reservations(parent_doc).status == "refused"
        )
        assert not db.collection("credit_reservations").document(jid).get().exists
        monkeypatch.setenv(key, "60")
        reserved = sing_all_store.create_job_with_reservations(parent_doc)
    else:
        estimate = estimate_synthesis_credits(
            vocal_duration_seconds=60,
            vocal_pricing_unit_seconds=60,
            vocal_part_id="P",
            expand_repeats=False,
            has_instrumental_parts=False,
            instrumental_charge_required=False,
            instrumental_charge_scope="none",
        )
        quote = credits.create_synthesis_quote(
            user_id=uid,
            render_choices={"chimera_plan": plan},
            estimate=estimate.to_dict(),
            **context,
        )
        reserved = credits.reserve_credits(
            uid,
            jid,
            1,
            job_kind="synthesis",
            quote_id=quote["quote_id"],
            render_choices_hash=quote["render_choices_hash"],
            billing_components=["vocal"],
            vocal_estimated_credits=1,
            **context,
        )
    assert reserved.status == "reserved"
    job = db.collection("jobs").document(jid)
    job.set(
        dict(
            userId=uid,
            sessionId="sid",
            status="queued",
            jobKind="synthesis",
            dispatchRoute=route,
            chimeraPlan=plan,
            synthesisSpecJson=json.dumps({"arguments": {"_chimera": plan}}),
            **fields,
        )
    )
    store = JobStore()

    def claim(role):
        return store.claim_dispatched_job(
            jid, worker_id="cpu", max_attempts=2, lease_seconds=60, synthesis_role=role
        )

    for wrong in {"standard", "premium", "chimera"} - {route}:
        assert claim(wrong).outcome == "wrong_route"
    assert "dispatchAttempt" not in job.get().to_dict()
    assert claim(route).attempt == 1
    assert claim(route).outcome == "busy"
    monkeypatch.setenv(key, "45")

    def settle():
        return credits.settle_credits_and_complete_job(
            uid, jid, "sid", 60, output_path="audio.wav", audio_url="/audio.wav"
        )

    token = cpu_claim.set((jid, "stale"))
    try:
        assert not store.pass_stop_point(jid, chimera_frames=61 * 48000)
        assert "renderFrames" not in job.get().to_dict()
        assert settle().status == "stale_claim"
        assert credits.release_credits(uid, jid).reason == "stale_claim"
    finally:
        cpu_claim.reset(token)
    token = cpu_claim.set((jid, "cpu"))
    try:
        assert store.pass_stop_point(jid, chimera_frames=61 * 48000)
        result = settle()
        assert result.status == "completed_and_settled"
        assert result.actual_credits == 1
        assert settle().status == "already_completed_and_settled"
    finally:
        cpu_claim.reset(token)
    assert job.get().to_dict()["status"] == "completed"


@pytest.mark.parametrize(
    "case", ["render", "cancel", "invalid_lyrics", "combined", "conversion_error"]
)
def test_http_worker(monkeypatch, case):
    import asyncio
    import socket
    import tempfile
    from pathlib import Path

    import httpx
    import uvicorn
    from test_chimera import SINGER, VECTORS, args, song

    combined = case in ("combined", "conversion_error")
    if combined and not Path("baked_soulx/chimera_sing.wasm").exists():
        pytest.skip("Stage the local SoulX bundle for the composite worker test")

    from src.api.voicebank_cache import get_manifest_voicebank_metadata
    from src.backend import main

    db = Client(project=project, credentials=AnonymousCredentials())
    monkeypatch.setattr(firebase_app, "_firestore_client", db)
    monkeypatch.setattr(main, "create_llm_client", lambda settings: None)
    with (
        tempfile.TemporaryDirectory(dir=Path.cwd()) as directory,
        socket.socket() as listener,
    ):
        listener.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        for name, value in {
            "APP_ENV": "test",
            "VOICEBANK_MANIFEST_PATH": str(
                Path(__file__).parent / "fixtures/chimera_pilot.json"
            ),
            "CHIMERA_ENABLED": "true",
            "CHIMERA_VOCAL_CREDIT_DURATION_SECONDS": "60",
            "SESSION_STORE": "firestore",
            "BACKEND_USE_STORAGE": "false",
            "BACKEND_DATA_DIR": Path(directory).name,
            "SYNTHESIS_DISPATCH_MODE": "http",
            "SYNTHESIS_WORKER_URL": "http://unused.invalid",
            "SYNTHESIS_WORKER_TOKEN": uuid.uuid4().hex,
            "SYNTHESIS_WORKER_INVOKER_SERVICE_ACCOUNT": "",
            "CHIMERA_WORKER_URL": url,
            "SYNTHESIS_WORKER_ROLE": "chimera",
            "SYNTHESIS_WORKER_ENABLED": "true",
            "MCP_GPU_ENABLED": "false",
            "BACKEND_AUDIO_FORMAT": "wav",
        }.items():
            monkeypatch.setenv(name, value)
        if combined:
            monkeypatch.delenv("VOICEBANK_MANIFEST_PATH")
            monkeypatch.setenv("SYNTHESIS_WORKER_ROLE", "standard")
            monkeypatch.setenv("SYNTHESIS_WORKER_URL", url)
            monkeypatch.setenv("CHIMERA_SOULX_ENABLED", "true")
            monkeypatch.setenv("CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS", "60")
        app = main.create_app()
        worker = app.state.orchestrator
        if combined:

            async def convert(folder, controls, watch):
                assert controls["soulx"]["prompt_id"] == "vocalset-m8-v1"
                assert (folder / "voice.f32.segments").is_file()
                if case == "conversion_error":
                    raise RuntimeError("SVC unavailable")
                return folder / "voice.f32"

            monkeypatch.setattr(worker._gpu_render_slots, "convert", convert)
        worker._router.call_tool = Mock(
            side_effect=AssertionError("Unexpected MCP call")
        )
        monkeypatch.setenv("SYNTHESIS_WORKER_ROLE", "")
        monkeypatch.setenv("SYNTHESIS_WORKER_ENABLED", "false")
        api = main.create_app().state.orchestrator
        uid, jid = uuid.uuid4().hex, uuid.uuid4().hex
        credits.get_or_create_credits(uid, "test@example.com")

        async def run():
            sid = (await api._sessions.create_session(uid)).id
            request = args("la")
            score = song(VECTORS[1])
            if combined:
                request.update(language="de", voicebank="chimera_soulx_bass")
                score = song({"notes": [(52, 10, "Nacht", "single")], "bpm": 60})
            if case == "invalid_lyrics":
                # A valid letter sequence which the Latin reader cannot sing.
                score["parts"][0]["notes"][0]["lyric"] = "zzz"
                score["parts"][0]["notes"][0]["syllabic"] = "single"
            full = engine.resolve_settings(
                get_manifest_voicebank_metadata(request["voicebank"]),
                request,
                duration=10,
            )
            plan = engine.bind_price(full, 10, 1, item_id="P")
            request["_chimera"] = plan
            estimate = estimate_synthesis_credits(
                vocal_duration_seconds=10,
                vocal_pricing_unit_seconds=60,
                vocal_part_id="P",
                expand_repeats=False,
                has_instrumental_parts=False,
                instrumental_charge_required=False,
                instrumental_charge_scope="none",
            )
            context = {"session_id": sid, "score_id": "score", "score_version_no": 1}
            quote = credits.create_synthesis_quote(
                user_id=uid,
                render_choices={"chimera_plan": plan},
                estimate=estimate.to_dict(),
                **context,
            )
            assert (
                credits.reserve_credits(
                    uid,
                    jid,
                    1,
                    job_kind="synthesis",
                    quote_id=quote["quote_id"],
                    render_choices_hash=quote["render_choices_hash"],
                    billing_components=["vocal"],
                    vocal_estimated_credits=1,
                    **context,
                ).status
                == "reserved"
            )
            job = db.collection("jobs").document(jid)
            fields = {
                k: plan[k]
                for k in (
                    "engine",
                    "pricingDigest",
                    "pricingVersion",
                    "pricingUnitSeconds",
                )
            }
            job.set(
                dict(
                    userId=uid,
                    sessionId=sid,
                    status="queued",
                    audioTrack={"score_zero_seconds": 0.4, "engine": plan["engine"]},
                    chimeraPlan=plan,
                    **fields,
                )
            )
            dispatcher = (
                api._synthesis_dispatcher if combined else api._chimera_dispatcher
            )
            route = dispatcher.route
            config = uvicorn.Config(
                app, lifespan="off", log_level="error", access_log=False
            )
            server = uvicorn.Server(config)
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not server.started:
                    if serving.done():
                        await serving
                    await asyncio.sleep(0.01)
                async with httpx.AsyncClient() as client:
                    if not combined:
                        assert (await client.post(url + "/sessions")).status_code == 404
                    assert (await client.post(route.endpoint(jid))).status_code == 401
                    await api._dispatch_synthesis_job(
                        sid,
                        jid,
                        user_id=uid,
                        score=score,
                        arguments=request,
                        input_path=None,
                        output_storage_path=None,
                        billing_components=["vocal"],
                        originating_turn_id=None,
                    )
                    if case == "cancel":
                        for _ in range(120):
                            if job.get().to_dict().get("step") == "render":
                                break
                            await asyncio.sleep(0.05)
                        assert worker._job_store.stop_job(jid) == "stopped"
                    await asyncio.wait_for(asyncio.gather(*dispatcher._http_tasks), 25)
                    result = job.get().to_dict()
                    if case not in ("render", "combined"):
                        expected = "cancelled" if case == "cancel" else "failed"
                        assert result["status"] == expected, result.get("errorMessage")
                        assert (
                            "outputPath" not in result and "renderFrames" not in result
                        )
                        if case == "invalid_lyrics":
                            assert "no vowel" in result["errorMessage"]
                        assert (
                            db.collection("credit_reservations")
                            .document(jid)
                            .get()
                            .to_dict()["status"]
                            == "released"
                        )
                        return
                    assert worker._job_store.stop_job(jid) == "too_late"
                    assert result["status"] == "completed", result.get("errorMessage")
                    assert result["actualDurationSeconds"] == 10
                    assert result["renderFrames"] == 528000
                    assert result["plannedEndFrame"] == 499200
                    assert result["audioTrack"]["media_duration_seconds"] == 11
                    assert result["audioTrack"]["score_zero_seconds"] == 0.4
                    assert (Path.cwd() / result["outputPath"]).is_file()
                    duplicate = await client.post(
                        route.endpoint(jid),
                        headers={route.token_header: route.worker_token},
                    )
                    assert duplicate.json() == {"status": "finished"}
                    assert job.get().to_dict()["dispatchAttempt"] == 1
            finally:
                server.should_exit = True
                await serving

        asyncio.run(asyncio.wait_for(run(), 45))
        worker._router.call_tool.assert_not_called()
