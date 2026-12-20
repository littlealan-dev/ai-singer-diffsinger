"""API integration uses only the scripted quote client and fake services."""

import asyncio

import pytest
import test_backend_api
import test_chimera
from test_backend_api import (
    _alto_verse_1_client,
    _message_only_payload,
    _wait_for_progress,
)
from test_chimera import SINGER, VECTORS, built, song

client = test_backend_api.client
singer = test_chimera.singer


@built
@pytest.mark.parametrize(
    "case", ["dispatch", "changed_control", "changed_rate", "render"]
)
def test_native_quote_and_confirm(client, singer, monkeypatch, case):
    test_client, app = client
    o = app.state.orchestrator
    o._cached_voicebank_details = [singer]
    o._cached_voicebank_ids = [SINGER]
    start = o._start_synthesis_job
    sid, model, started = _alto_verse_1_client(
        test_client,
        app,
        voicebank=SINGER,
        language="de",
        chimera={"controls": {"brightness": 0.2}},
    )
    state = asyncio.run(app.state.sessions.get_snapshot(sid, "test-user"))
    score = state["current_score"]["score"]
    example = song(VECTORS[0])
    part = next(p for p in score["parts"] if p["part_id"] == "Alto")
    part["notes"] = example["parts"][0]["notes"]
    score["tempos"] = example["tempos"]
    score["selected_lyric_selection"] = model._arguments["lyric_selection"]
    asyncio.run(
        app.state.sessions.set_score(sid, score, summary=state["score_summary"])
    )
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda *a, **kw: None,
    )

    def send(message):
        response = test_client.post(f"/sessions/{sid}/chat", json={"message": message})
        assert response.status_code == 200
        return response.json()

    shown = send("Sing the alto part in German")
    assert "brightness" in shown["message"] and "60 s per credit" in shown["message"]
    assert '"status": "quote_ready"' in model.tool_results[-1], model.tool_results[-1][
        :500
    ]
    quote = _message_only_payload(model.tool_results[-1])
    assert quote["render_choices"]["chimera"]["controls"]["brightness"] == 0.2
    if case == "changed_control":
        model._arguments["chimera"] = {"controls": {"brightness": 0.45}}
    if case == "changed_rate":
        monkeypatch.setenv("CHIMERA_VOCAL_CREDIT_DURATION_SECONDS", "45")
    if case == "render":
        o._start_synthesis_job = start
        previous = app.state.router.call_tool
        gpu = []

        def guard(name, args):
            if name in ("synthesize", "save_audio"):
                gpu.append(name)
                raise AssertionError(name)
            return previous(name, args)

        app.state.router.call_tool = guard
    reply = send("yes")
    if case.startswith("changed"):
        assert (
            not started and "synthesis_quote_refresh_required" in model.tool_results[-1]
        )
        return
    if case == "render":
        result = _wait_for_progress(
            test_client, reply["progress_url"], timeout_seconds=20
        )
        assert not gpu
        assert result["status"] == "done", result
        return
    assert "arguments" in started, (reply, model.tool_results[-1][:500])
    assert started["arguments"]["_chimera"]["pricingUnitSeconds"] == 60
