"""The Sing All quote route checks ownership and blocks before spending work."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.api.score import parse_score
from src.api.sing_all_estimate import quote_facts
from src.api.voice_parts import LaneCounts
from src.backend import main
from src.backend.session import SessionMusicXmlUnavailableError
from src.backend.sing_all_judgment import QuoteUnavailable, StyleUnavailable


class _Snapshot:
    def __init__(self, data):
        self.data = data

    def to_dict(self):
        return self.data


class _Db:
    def __init__(self, user):
        self.user = user

    def collection(self, name):
        assert name == "users"
        return self

    def document(self, name):
        assert name == "owner"
        return self

    def get(self):
        return _Snapshot(self.user)


def _route(monkeypatch, *, user, rows, style_fails=False, early_block=False):
    snapshot = {
        "song": {"id": "song-a"}, "score_id": "score-a",
        "current_score": {"score": {"parts": []}, "version": 1},
        "score_summary": {"parts": [], "duration_seconds": 59},
    }
    async def auth(request):
        return "owner"
    async def owned(sessions, song_id, user_id):
        assert (song_id, user_id) == ("song-a", "owner")
        return snapshot
    class _Orchestrator:
        async def _get_voicebank_details(self):
            return [{"id": "voice_a", "name": "Voice A", "languages": ["en"],
                     "voice_colors": [], "synthesis_control_defaults": {}}]
        async def _call_sing_all_quote(self, *args, **kwargs):
            raise AssertionError("stubbed judgment must avoid model")
    monkeypatch.setattr(main, "_get_user_id_or_401", auth)
    monkeypatch.setattr(main, "_get_snapshot_or_404", owned)
    monkeypatch.setattr(main, "get_firestore_client", lambda: _Db(user))
    monkeypatch.setattr(main, "quote_facts", lambda *args, **kwargs: {
        "rows": rows, "open_staffs": [], "notes": []})
    monkeypatch.setattr(main, "read_judgment", lambda *args: None)
    monkeypatch.setattr(main, "latest_judgment", lambda *args: None)
    monkeypatch.setattr(main, "save_judgment", lambda *args: None)
    monkeypatch.setattr(main, "read_style", lambda *args: None)
    monkeypatch.setattr(main, "save_style", lambda *args: None)
    monkeypatch.setattr(main, "get_instrumental_charge_state", lambda *args: "paid")
    monkeypatch.setattr(main, "save_quote", lambda *args: {"quoteId": "quote-a",
                                                              "choicesHash": "hash-a"})
    async def judgment(*args, **kwargs):
        return {"inputHash": "hash-a", "voices": {row["rowId"]: "voice_a" for row in rows},
                "roles": {}, "sounds": {}, "layouts": {}}
    monkeypatch.setattr(main, "quote_judgment", judgment)
    async def style(*args, **kwargs):
        if style_fails:
            raise StyleUnavailable("bad")
        return {"inputHash": "style-a", "controls": {}}
    monkeypatch.setattr(main, "style_judgment", style)
    async def snapshot_score(song_id, passed_snapshot):
        return passed_snapshot["current_score"]["score"]

    sessions = object() if early_block else SimpleNamespace(
        score_with_snapshot_musicxml=snapshot_score)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        sessions=sessions, orchestrator=_Orchestrator(), settings=main.app.state.settings)))
    endpoint = next(route.endpoint for route in main.app.routes
                    if getattr(route, "path", None) == "/sing-all/quote")
    return endpoint, request, snapshot


def _row():
    return {"rowId": "a", "sourcePartId": "P1", "partId": "P1",
            "name": "Made-up lead", "split": False, "hasWords": True,
            "note": None, "voice": None, "voicePicked": "recommended"}


def test_already_running_blocks_before_quote_or_model(monkeypatch):
    endpoint, request, _ = _route(
        monkeypatch, user={"activeSingAllJobId": "job-a"}, rows=[_row()], early_block=True)
    monkeypatch.setattr(main, "load_sing_all_job", lambda job_id: {
        "jobId": job_id, "uid": "owner", "sessionId": "another-song", "status": "running"})
    monkeypatch.setattr(main, "quote_facts", lambda *args, **kwargs: pytest.fail("facts read"))
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a"), request))
    assert result == {"blocked": "already_running", "activeJobId": "job-a",
                      "activeSongId": "another-song"}


def test_unsupported_language_blocks_without_model(monkeypatch):
    endpoint, request, _ = _route(monkeypatch, user={}, rows=[_row()], early_block=True)
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(
        songId="song-a", choices={"language": "ja"}), request))
    assert result == {"blocked": "no_voice_for_language", "language": "ja",
                      "supported": ["en"]}


_PAID = {"billing": {"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "active"}}


@pytest.mark.parametrize("user,rows,choices,blocked", [
    ({"billing": {"activePlanKey": "free"}, "credits": {"balance": 10}},
     [_row()], {}, "free_plan"),
    # No billing state yet counts as no paid plan.
    ({"credits": {"balance": 10}}, [_row()], {}, "free_plan"),
    ({**_PAID, "credits": {"balance": 10}}, [], {}, "nothing_to_sing"),
    ({**_PAID, "credits": {"balance": 1}}, [_row()], {}, "not_enough_credits"),
    ({**_PAID, "credits": {"balance": 10}}, [_row()], {"styleNote": "warmer lead"},
     "style_unavailable"),
])
def test_quote_blocked_values(monkeypatch, user, rows, choices, blocked):
    endpoint, request, _ = _route(
        monkeypatch, user=user, rows=rows,
        style_fails=blocked == "style_unavailable")
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(
        songId="song-a", choices=choices), request))
    assert result["blocked"] == blocked
    assert result["quoteId"] == "quote-a"


def test_solfege_only_forces_english_mode(monkeypatch):
    endpoint, request, _ = _route(
        monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(
        songId="song-a", choices={"language": "ja", "solfegeOnly": True,
                                  "mode": "lyrics"}), request))
    assert result["options"]["mode"] == "solfege"
    assert result["options"]["languages"] == [{"code": "en", "label": None}]
    assert result["lines"][0]["credits"] == 2


@pytest.mark.parametrize("choices,repeats", [({}, False), ({"repeats": True}, True), ({"repeats": False}, False)])
def test_sing_all_sings_in_written_order_unless_repeats_are_turned_on(monkeypatch, choices, repeats):
    endpoint, request, _ = _route(monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a", choices=choices), request))
    assert (result["options"]["repeats"], result["options"]["repeatsAvailable"]) == (repeats, True)


def test_quote_contract_labels_repeats_and_structured_notes(monkeypatch):
    endpoint, request, snapshot = _route(
        monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    snapshot["score_summary"].update(
        repeat_expansion_available=False, available_verses=["3", "1"],
        parts=[{"part_id": "P1", "part_name": "Lead"},
               {"part_id": "P2", "part_name": "Piano"}],
    )
    async def voices():
        return [
            {"id": "voice_a", "name": "Voice A", "languages": ["en", "zh"],
             "language_details": {"zh": {"label": "Mandarin Chinese"}}},
            {"id": "voice_b", "name": "Voice B", "languages": ["ja"]},
        ]
    request.app.state.orchestrator._get_voicebank_details = voices
    monkeypatch.setattr(main, "quote_facts", lambda *args, **kwargs: {
        "rows": [_row()], "open_staffs": [],
        "notes": ["P1:cannot_split_without_lyrics"],
        "instruments": [{"partId": "P2", "route": {"score_instrument_id": "instrument-a"}}],
    })
    async def judgment(*args, **kwargs):
        return {"inputHash": "hash-a", "voices": {"a": "voice_a"},
                "roles": {}, "layouts": {}, "sounds": {"instrument-a": None}}
    monkeypatch.setattr(main, "quote_judgment", judgment)
    monkeypatch.setattr(main, "summary_with_judged_instruments",
                        lambda summary, *args, **kwargs: summary)
    saved = []
    monkeypatch.setattr(main, "save_quote", lambda db, record:
                        (saved.append(record) or {"quoteId": "quote-a",
                                                  "choicesHash": "hash-a"}))
    result = asyncio.run(endpoint(main.SingAllQuoteRequest(
        songId="song-a", choices={"repeats": True}), request))
    assert result["voices"] == [{"id": "voice_a", "name": "Voice A"}]
    assert result["options"] == {
        "language": "en", "languages": [{"code": "en", "label": None},
                                        {"code": "ja", "label": None},
                                        {"code": "zh", "label": "Mandarin Chinese"}],
        "solfegeOnly": False, "mode": "lyrics", "verse": "1", "verses": ["1", "3"],
        "repeats": False, "repeatsAvailable": False,
    }
    assert result["notes"] == [
        {"code": "cannot_split_without_lyrics", "partId": "P1", "partName": "Lead"},
        {"code": "no_sound_chosen", "partId": "P2", "partName": "Piano"},
        {"code": "repeats_written_order", "partId": None, "partName": None},
    ]
    assert result["style"] == {"note": "", "controls": {}, "changes": {}}
    assert saved[0]["notes"] == result["notes"]
    assert saved[0]["choices"]["repeats"] is False


def test_quote_starts_job_with_only_takes_and_instrumentals(monkeypatch):
    user = {"credits": {"balance": 3}, "billing": {
        "activePlanKey": "solo_monthly", "billingInterval": "month",
        "stripeSubscriptionStatus": "active",
    }}
    quote_route, request, snapshot = _route(monkeypatch, user=user, rows=[_row()])
    snapshot["score_summary"]["performance_midi"] = {"instrumental_parts": [
        {"eligible": True, "raw_part_id": "piano", "program_source": "score",
         "playback_preset": {"bank": 0, "program": 0}}]}
    snapshot["score_summary"]["instrument_program_resolution"] = {
        "instrumental_score_instrument_ids": ["piano"],
        "unresolved_score_instrument_ids": [],
    }
    saved = {}
    jobs = []

    def save_quote(db, record):
        saved.update(record, quoteId="quote-a")
        return saved

    def reserve(job, **kwargs):
        jobs.append(job)
        return SimpleNamespace(status="reserved")

    async def auth(request):
        return "owner", ""

    async def enqueue(job_id):
        pass

    monkeypatch.setattr(main, "get_instrumental_charge_state", lambda *_: None)
    monkeypatch.setattr(main, "save_quote", save_quote)
    monkeypatch.setattr(main, "read_quote", lambda *args, **kwargs: saved)
    monkeypatch.setattr(main, "input_hash", lambda *_: "hash-a")
    monkeypatch.setattr(main, "_get_user_context_or_401", auth)
    monkeypatch.setattr(main, "create_job_with_reservations", reserve)
    request.app.state.orchestrator._enqueue_sing_all_reconcile = enqueue
    start_route = next(route.endpoint for route in main.app.routes
                       if getattr(route, "path", None) == "/sing-all/jobs")

    async def scenario():
        quote = await quote_route(main.SingAllQuoteRequest(
            songId="song-a", choices={"mixes": "all"}), request)
        assert quote["blocked"] is None
        assert quote["total"] == 3
        assert [line["kind"] for line in quote["lines"]] == [
            "singing", "instrumentals", "total", "balance"]
        assert {"mixes", "mixFiles"}.isdisjoint(quote["options"])
        assert set(saved["choices"]) == {"rows", "language", "solfegeOnly", "mode", "verse", "repeats"}
        assert quote["choicesHash"] == main.choices_hash(saved["choices"], saved["style"])
        assert {item["type"] for item in saved["items"]} == {"take", "instrumental"}

        progress = await start_route(main.SingAllJobRequest(quoteId="quote-a"), request)
        assert len(jobs) == 1
        assert "mixes" not in jobs[0]["choices"]
        assert {item["type"] for item in jobs[0]["items"]} == {"take", "instrumental"}
        assert progress["choices"]["mixes"] == "none"
        assert progress["package"] is None
        assert all(row["type"] != "mixes" for row in progress["receipt"])

    asyncio.run(scenario())


def test_failed_quote_call_returns_retryable_503(monkeypatch):
    endpoint, request, _ = _route(
        monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    async def failed(*args, **kwargs):
        raise QuoteUnavailable("quote_call_failed")
    monkeypatch.setattr(main, "quote_judgment", failed)
    with pytest.raises(main.HTTPException) as caught:
        asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a"), request))
    assert caught.value.status_code == 503
    assert caught.value.detail == {"code": "quote_unavailable"}


def test_rejected_instrument_assignments_return_retryable_503(monkeypatch):
    endpoint, request, _ = _route(
        monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    def rejected(*args, **kwargs):
        raise ValueError("invalid route")
    monkeypatch.setattr(main, "summary_with_judged_instruments", rejected)
    with pytest.raises(main.HTTPException) as caught:
        asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a"), request))
    assert caught.value.status_code == 503
    assert caught.value.detail == {"code": "quote_unavailable"}


def test_quote_one_model_call_then_cache_across_customise_and_score_change(monkeypatch):
    endpoint, request, snapshot = _route(
        monkeypatch, user={"credits": {"balance": 10}}, rows=[_row()])
    orchestrator = request.app.state.orchestrator
    async def voices():
        return [{"id": name, "name": name, "languages": ["en"]}
                for name in ("voice_a", "voice_b")]
    orchestrator._get_voicebank_details = voices
    calls = []
    async def model(question, *, response_schema, style=False):
        calls.append(question)
        assert style is False
        assert question["language"] == "en"
        return json.dumps({"voices": {"r1": "voice_a"}})
    orchestrator._call_sing_all_quote = model
    answer = {}
    monkeypatch.setattr(main, "quote_judgment", __import__(
        "src.backend.sing_all_judgment", fromlist=["quote_judgment"]).quote_judgment)
    monkeypatch.setattr(main, "read_judgment", lambda db, session, key: answer.get(key))
    monkeypatch.setattr(main, "latest_judgment", lambda db, session: next(iter(answer.values()), None))
    monkeypatch.setattr(main, "save_judgment", lambda db, session, value:
                        answer.__setitem__(value["inputHash"], value))
    first = asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a"), request))
    assert first["rows"][0]["voice"] == "voice_a"
    assert len(calls) == 1
    customise = {"rows": [{"rowId": "a", "include": True,
                           "voice": "voice_b", "voicePicked": "user"}], "mode": "both"}
    second = asyncio.run(endpoint(main.SingAllQuoteRequest(
        songId="song-a", choices=customise), request))
    assert second["rows"][0]["voice"] == "voice_b"
    assert len(calls) == 1
    snapshot["current_score"]["version"] = 2
    asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a"), request))
    assert len(calls) == 2


def test_quote_facts_receive_the_restored_snapshot_score(monkeypatch):
    endpoint, request, snapshot = _route(monkeypatch, user={}, rows=[_row()])
    payload = main.SingAllQuoteRequest(songId=snapshot["song"]["id"])
    restored = {"parts": [], "source_musicxml_path": "/restored/quote.xml"}
    restore = AsyncMock(return_value=restored)
    request.app.state.sessions.score_with_snapshot_musicxml = restore
    facts = Mock(wraps=main.quote_facts)
    monkeypatch.setattr(main, "quote_facts", facts)

    asyncio.run(endpoint(payload, request))

    assert facts.call_args.args[0] is restored
    restore.assert_awaited_once_with(payload.songId, snapshot)


def test_quote_returns_409_before_judgment_when_restoration_fails(monkeypatch):
    endpoint, request, snapshot = _route(monkeypatch, user={}, rows=[_row()])
    error = SessionMusicXmlUnavailableError(SessionMusicXmlUnavailableError.user_message)
    request.app.state.sessions.score_with_snapshot_musicxml = AsyncMock(side_effect=error)
    judgment = AsyncMock(wraps=main.quote_judgment)
    model = AsyncMock()
    save_quote = Mock(wraps=main.save_quote)
    save_judgment = Mock()
    request.app.state.orchestrator._call_sing_all_quote = model
    monkeypatch.setattr(main, "quote_judgment", judgment)
    monkeypatch.setattr(main, "save_quote", save_quote)
    monkeypatch.setattr(main, "save_judgment", save_judgment)

    with pytest.raises(main.HTTPException) as exc:
        asyncio.run(endpoint(main.SingAllQuoteRequest(songId=snapshot["song"]["id"]), request))

    assert exc.value.status_code == 409
    assert exc.value.detail == {"code": "session_score_unavailable", "message": str(error)}
    judgment.assert_not_awaited()
    model.assert_not_awaited()
    save_quote.assert_not_called()
    save_judgment.assert_not_called()


def test_quote_reads_real_split_evidence_from_the_restored_file(monkeypatch, tmp_path):
    endpoint, request, snapshot = _route(
        monkeypatch, user={**_PAID, "credits": {"balance": 10}}, rows=[])
    fixture = Path(__file__).parent / "fixtures" / "sa_chord_gaps_two_bars.xml"
    score = parse_score(fixture)
    snapshot["current_score"]["score"] = {
        **score, "source_musicxml_path": str(tmp_path / "missing.xml")}
    snapshot["score_summary"] = score["score_summary"]
    request.app.state.sessions.score_with_snapshot_musicxml = AsyncMock(
        return_value={**score, "source_musicxml_path": str(fixture)})
    monkeypatch.setattr("src.api.sing_all_estimate.sheet_lane_counts",
                        lambda *args, **kwargs: LaneCounts(peak=2, real_voices=2, most=4))
    captured = []

    def capture_facts(*args, **kwargs):
        facts = quote_facts(*args, **kwargs)
        captured.append(facts)
        return facts

    async def judgment(facts, *args, **kwargs):
        staff = facts["open_staffs"][0]
        return {
            "inputHash": "hash-a", "layouts": {staff["key"]: "shared"},
            "voices": {row["rowId"]: "voice_a" for row in staff["rows_if"]["shared"]},
            "roles": {}, "sounds": {},
        }

    monkeypatch.setattr(main, "quote_facts", capture_facts)
    monkeypatch.setattr(main, "quote_judgment", judgment)

    result = asyncio.run(endpoint(main.SingAllQuoteRequest(songId=snapshot["song"]["id"]), request))

    staffs = captured[0]["open_staffs"]
    assert len(staffs) == 1
    assert staffs[0]["evidence"]["score_xml"]
    assert result["blocked"] is None
    assert len(result["rows"]) == len(staffs[0]["rows_if"]["shared"])


@pytest.mark.parametrize("restore_fails", [False, True], ids=["restored-score", "restore-error"])
def test_start_uses_snapshot_musicxml_before_reserving(monkeypatch, restore_fails):
    quote_route, request, snapshot = _route(
        monkeypatch, user={**_PAID, "credits": {"balance": 10}}, rows=[_row()])
    saved = {}
    monkeypatch.setattr(main, "save_quote", lambda db, record: saved.update(
        record, quoteId="quote-a") or saved)
    monkeypatch.setattr(main, "input_hash", lambda *_: "hash-a")
    asyncio.run(quote_route(main.SingAllQuoteRequest(songId=snapshot["song"]["id"]), request))

    async def auth(request):
        return saved["uid"], ""

    monkeypatch.setattr(main, "_get_user_context_or_401", auth)
    monkeypatch.setattr(main, "read_quote", lambda *args, **kwargs: saved)
    reserve = Mock(return_value=SimpleNamespace(status="reserved"))
    monkeypatch.setattr(main, "create_job_with_reservations", reserve)
    request.app.state.orchestrator._enqueue_sing_all_reconcile = AsyncMock()
    start_route = next(route.endpoint for route in main.app.routes
                       if getattr(route, "path", None) == "/sing-all/jobs")
    payload = main.SingAllJobRequest(quoteId=saved["quoteId"])
    facts = Mock(wraps=main.quote_facts)
    monkeypatch.setattr(main, "quote_facts", facts)
    restored = {"parts": [], "source_musicxml_path": "/restored/start.xml"}
    error = SessionMusicXmlUnavailableError(SessionMusicXmlUnavailableError.user_message)
    restore = AsyncMock(return_value=restored, side_effect=error if restore_fails else None)
    request.app.state.sessions.score_with_snapshot_musicxml = restore

    if restore_fails:
        with pytest.raises(main.HTTPException) as exc:
            asyncio.run(start_route(payload, request))
        assert exc.value.status_code == 409
        assert exc.value.detail == {"code": "session_score_unavailable", "message": str(error)}
        facts.assert_not_called()
        reserve.assert_not_called()
    else:
        asyncio.run(start_route(payload, request))
        assert facts.call_args.args[0] is restored
        reserve.assert_called_once()
    restore.assert_awaited_once_with(saved["sessionId"], snapshot)
