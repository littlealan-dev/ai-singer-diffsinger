"""API integration uses only the scripted quote client and fake services."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
    from src.chimera import engine

    project = Mock(wraps=engine.project)
    run = AsyncMock(wraps=engine._run)
    monkeypatch.setattr(engine, "project", project)
    monkeypatch.setattr(engine, "_run", run)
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
    assert "Written pitch" in shown["message"]
    assert "brightness" in shown["message"] and "60 s per credit" in shown["message"]
    assert '"status": "quote_ready"' in model.tool_results[-1], model.tool_results[-1][
        :500
    ]
    quote = _message_only_payload(model.tool_results[-1])
    assert quote["render_choices"]["chimera"]["controls"]["brightness"] == 0.2
    project.assert_not_called()
    run.assert_not_called()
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
    if case != "render":
        project.assert_not_called()
        run.assert_not_called()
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
        project.assert_called_once()
        run.assert_awaited_once()
        return
    assert "arguments" in started, (reply, model.tool_results[-1][:500])
    assert started["arguments"]["_chimera"]["pricingUnitSeconds"] == 60


@built
@pytest.mark.parametrize("loaded", [None, "1", "2"], ids=["fresh", "same", "different"])
@pytest.mark.parametrize("combined", [False, True])
def test_sing_all_verse_at_dispatch(singer, monkeypatch, tmp_path, loaded, combined):
    """SIG-254: quote and confirm without loading lyrics or planning a take."""
    from test_sing_all_quote import _route, _row

    from src.api.score import parse_score
    from src.backend import main
    from src.backend.orchestrator import Orchestrator
    from src.backend.sing_all_runner import SingAllRunner
    from src.chimera import engine

    monkeypatch.setenv("CHIMERA_SING_ALL_ENABLED", "true")
    if combined:
        from src.api.voicebank_cache import get_manifest_voicebank_metadata

        monkeypatch.delenv("VOICEBANK_MANIFEST_PATH")
        monkeypatch.setenv("CHIMERA_SOULX_ENABLED", "true")
        monkeypatch.setenv("CHIMERA_SOULX_SING_ALL_ENABLED", "true")
        monkeypatch.setenv("CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS", "60")
        singer = get_manifest_voicebank_metadata("chimera_soulx_alto")
    xml = tmp_path / "two-verses.musicxml"
    xml.write_text("""<score-partwise version="3.1">
      <part-list><score-part id="P1"><part-name>Solo</part-name></score-part></part-list>
      <part id="P1"><measure number="1">
        <attributes><divisions>1</divisions></attributes>
        <note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration>
          <lyric number="1"><text>Nacht</text></lyric>
          <lyric number="2"><text>Licht</text></lyric>
        </note>
      </measure></part></score-partwise>""")
    score = parse_score(xml)
    if loaded:
        lines = score["score_summary"]["parts"][0]["lyric_selections"]
        line = next(line for line in lines if line["number"] == loaded)
        score = parse_score(
            xml, lyric_selection={k: line[k] for k in ("id", "number", "name")}
        )
    summary = score.pop("score_summary")
    first = summary["parts"][0]["lyric_selections"][0]
    assert first["sample"] == ["Nacht"] and not first["is_generated_solfege"]

    user = {
        "credits": {"balance": 3},
        "billing": {
            "activePlanKey": "solo_monthly",
            "billingInterval": "month",
            "stripeSubscriptionStatus": "active",
        },
    }
    pid = summary["parts"][0]["part_id"]
    row = dict(_row(), partId=pid, sourcePartId=pid)
    quote_route, request, snapshot = _route(monkeypatch, user=user, rows=[row])
    snapshot.update(current_score={"score": score, "version": 1}, score_summary=summary)
    original = deepcopy(snapshot)
    saved, jobs = {}, []

    def save_quote(db, record):
        saved.update(record, quoteId="quote-a")
        return saved

    async def set_score(sid, value, *, summary, baseline):
        snapshot.update(
            current_score={"score": value, "version": 2}, score_summary=summary
        )

    def parse(name, args):
        assert name == "parse_score"
        return parse_score(**args)

    monkeypatch.setattr(main, "save_quote", save_quote)
    monkeypatch.setattr(main, "read_quote", lambda *a, **kw: saved)
    monkeypatch.setattr(main, "input_hash", lambda *_: "hash-a")
    monkeypatch.setattr(
        main, "_get_user_context_or_401", AsyncMock(return_value=("owner", ""))
    )
    monkeypatch.setattr(
        main,
        "create_job_with_reservations",
        lambda job, **kw: jobs.append(job) or SimpleNamespace(status="reserved"),
    )
    monkeypatch.setattr(
        engine, "project", Mock(side_effect=AssertionError("early projection"))
    )
    monkeypatch.setattr(
        engine, "_run", AsyncMock(side_effect=AssertionError("early planner"))
    )
    o = object.__new__(Orchestrator)
    request.app.state.orchestrator = o
    o._settings = SimpleNamespace(
        project_root=tmp_path / "project",
        synthesis_max_duration_seconds=300,
        backend_use_storage=False,
    )
    o._sessions = request.app.state.sessions
    o._sessions.get_snapshot = AsyncMock(return_value=snapshot)
    o._sessions.ensure_active_musicxml = AsyncMock(return_value=xml)
    o._sessions.set_score = set_score
    o._sessions.mark_score_context_updated = AsyncMock()
    o._router = SimpleNamespace(call_tool=Mock(side_effect=parse))
    o._get_voicebank_details = AsyncMock(return_value=[singer])
    o._enqueue_sing_all_reconcile = AsyncMock()
    o._build_synthesis_voicebank_metadata = AsyncMock(return_value={})
    o._capture_job_input = AsyncMock(return_value=(None, None, {}))
    o._job_store = Mock()
    o._job_store.get_job.return_value = None
    o._logger = Mock()
    o._synthesis_dispatcher = SimpleNamespace(mode="http")
    o._chimera_dispatcher = SimpleNamespace(
        mode="http", route=SimpleNamespace(variant="chimera"), dispatch=AsyncMock()
    )
    if combined:
        from src.backend.premium_routing import PremiumSynthesisRouting

        o._premium_routing = PremiumSynthesisRouting("sing_all")
        o._premium_synthesis_dispatcher = SimpleNamespace(
            mode="http", route=SimpleNamespace(variant="premium"), dispatch=AsyncMock()
        )
        o._chimera_dispatcher = None
    start_route = next(
        route.endpoint
        for route in main.app.routes
        if getattr(route, "path", None) == "/sing-all/jobs"
    )

    async def scenario():
        choices = {
            "language": "de",
            "verse": "1",
            "rows": [
                {
                    "rowId": "a",
                    "voice": singer["id"],
                    "voicePicked": "user",
                    "include": True,
                }
            ],
        }
        quote = await quote_route(
            main.SingAllQuoteRequest(songId="song-a", choices=choices), request
        )
        assert quote["blocked"] is None and quote["total"] == 1
        assert quote["lines"][0]["rates"][0]["pitchPolicy"] == "written"
        await start_route(main.SingAllJobRequest(quoteId=quote["quoteId"]), request)
        assert snapshot == original
        o._router.call_tool.assert_not_called()
        job = jobs[0]
        item = job["items"][0]
        assert item["engine"] == singer["engine"] and item["unitSeconds"] == 60
        assert "plan" not in item["chimeraPlan"]
        await SingAllRunner(o)._start_take(job, {"itemId": item["itemId"]}, snapshot)
        dispatcher = (
            o._premium_synthesis_dispatcher if combined else o._chimera_dispatcher
        )
        dispatcher.dispatch.assert_awaited_once_with(item["childJobId"])
        engine.project.assert_not_called()
        engine._run.assert_not_awaited()
        spec = json.loads(o._job_store.update_job.call_args.kwargs["synthesisSpecJson"])
        assert spec["arguments"]["lyric_selection"]["id"] == first["id"]
        assert spec["score"]["parts"][0]["notes"][0]["lyric"] == "Nacht"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", [None, "non-tonal", "tonal"])
def test_soulx_quote_and_confirm(client, monkeypatch, mode):
    from src.api.voicebank_cache import get_manifest_voicebank_metadata
    from src.chimera import engine

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("CHIMERA_SOULX_ENABLED", "true")
    monkeypatch.setenv("CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS", "53")
    monkeypatch.delenv("VOICEBANK_MANIFEST_PATH", raising=False)
    test_client, app = client
    o = app.state.orchestrator
    voice = "chimera_soulx_alto"
    o._cached_voicebank_details = [get_manifest_voicebank_metadata(voice)]
    o._cached_voicebank_ids = [voice]
    o._chimera_dispatcher = None
    monkeypatch.setattr(
        engine, "project", Mock(side_effect=AssertionError("early planning"))
    )
    edits = {
        "vowelRounding": {"amount": 0.6},
        "dsp": {"resonance": {"low_weight_db": 2.6}},
    }
    language = "zh-yue" if mode else "de"
    if mode == "tonal":
        edits["cantonese_mode"] = mode
    sid, model, started = _alto_verse_1_client(
        test_client, app, voicebank=voice, language=language, chimera={"controls": edits}
    )

    def send(message):
        response = test_client.post(f"/sessions/{sid}/chat", json={"message": message})
        assert response.status_code == 200
        return response.json()

    msg = send(f"Rounder alto in {mode} Cantonese" if mode else "Rounder alto in German")
    if mode:
        assert "| Cantonese mode |" in msg["message"]
        assert ("non-tonal → tonal" if mode == "tonal" else "non-tonal") in msg["message"]
    assert (
        "dsp.resonance.low_weight_db" in msg["message"]
        and "53 s per credit" in msg["message"]
    )
    assert _message_only_payload(model.tool_results[-1])["native_summary"]["changes"][
        "vowelRounding.amount"
    ] == [0, 0.6]
    send("yes")
    frozen = started["arguments"]["_chimera"]
    assert frozen["language"] == language
    assert frozen["controls"].get("cantonese_mode") == mode
    assert (
        frozen["controls"]["vibrato"] == (10 if mode else 15)
        and frozen["controls"]["dsp"]["resonance"]["low_weight_db"] == 2.6
    )
    assert frozen["engine"] == "chimera_soulx"
    engine.project.assert_not_called()
