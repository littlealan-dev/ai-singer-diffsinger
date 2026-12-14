"""The parent runner orders credit releases and durable transitions."""

import asyncio
import shutil
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from src.backend import sing_all_package, sing_all_runner


def _run_job(monkeypatch, job, children):
    record = deepcopy(job)
    events = []

    def load(_):
        return deepcopy(record)

    def apply(_, fields, *, expected_stage, expected_revision, expected_status="running",
              queue_email=False):
        assert record["status"] == expected_status
        assert (record["stage"], record["revision"]) == (expected_stage, expected_revision)
        events.append(("apply", fields.get("status"), fields.get("stage")))
        record.update(deepcopy(fields))
        record["revision"] += 1
        return True

    monkeypatch.setattr(sing_all_runner.sing_all_store, "load", load)
    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply", apply)
    def finish(job_id, fields, *, expected_stage, expected_revision, queue_email=False,
               expected_status="running"):
        assert (record["stage"], record["revision"]) == (expected_stage, expected_revision)
        events.append(("finish", fields["status"], fields["stage"]))
        record.update(deepcopy(fields))
        record["revision"] += 1
        events.extend([("clear", job_id), ("history", job_id)])
        return True
    monkeypatch.setattr(sing_all_runner.sing_all_store, "finish", finish)
    monkeypatch.setattr(sing_all_runner.sing_all_store, "clear_active",
                        lambda uid, job_id: events.append(("clear", job_id)))
    monkeypatch.setattr(sing_all_runner, "release_credits",
                        lambda uid, job_id: (events.append(("release", job_id))
                                             or SimpleNamespace(status="released")))
    async def start_package(*args):
        events.append(("start_package", args[0]))
        record["package"] = {"state": "done", "mixes": {"done": 0, "total": 0},
                             "stats": {"balance": {}}}
    monkeypatch.setattr(sing_all_package, "start_package", start_package)
    async def snapshot(*args):
        return {"current_score": {"version": 3, "score": {}}, "score_id": "score-a"}
    async def history(*args, **kwargs):
        events.append(("history", kwargs.get("sing_all_job_id")))
    async def balance(*args):
        events.append(("balance", args[0]))
    orchestrator = SimpleNamespace(
        _settings=SimpleNamespace(),
        _sessions=SimpleNamespace(get_snapshot=snapshot, append_history=history,
                                  set_sing_all_opening_balance=balance),
        _job_store=SimpleNamespace(get_job=lambda job_id: children.get(job_id)),
    )
    runner = sing_all_runner.SingAllRunner(orchestrator)
    asyncio.run(runner.reconcile(job["jobId"]))
    asyncio.run(runner.reconcile(job["jobId"]))
    return record, events


def _job(items, **extra):
    return {
        "jobId": "parent-a", "uid": "owner", "sessionId": "song-a",
        "scoreId": "score-a", "status": "running", "stage": "singing",
        "revision": 0, "instrumentalsPrepared": True, "items": items,
        **extra,
    }


def test_cancel_releases_every_hold_before_terminal_state_and_writes_one_history(monkeypatch):
    job = _job([
        {"itemId": "take:a:lyrics", "type": "take", "mode": "lyrics",
         "childJobId": "take-a", "status": "queued", "creditsReserved": 2},
        {"itemId": "instrumental", "type": "instrumental",
         "reservationId": "parent-a-instrumentals", "status": "queued",
         "creditsReserved": 1},
    ], cancelRequested=True)
    record, events = _run_job(monkeypatch, job, {})
    assert record["status"] == "cancelled"
    assert events[:3] == [
        ("release", "take-a"), ("release", "parent-a-instrumentals"),
        ("finish", "cancelled", "done"),
    ]
    assert events.count(("history", "parent-a")) == 1
    assert events.count(("clear", "parent-a")) == 1


def test_completed_child_is_counted_once_then_parent_finishes(monkeypatch):
    job = _job([{"itemId": "take:a:lyrics", "type": "take", "mode": "lyrics",
                "rowId": "a", "childJobId": "take-a", "status": "running", "creditsReserved": 2,
                "creditsCharged": 0}])
    record, events = _run_job(monkeypatch, job, {
        "take-a": {"status": "completed", "creditsCharged": 2}})
    assert record["status"] == "completed"
    assert record["items"][0]["creditsCharged"] == 2
    assert events.count(("history", "parent-a")) == 1
    assert events.count(("start_package", "parent-a")) == 1
    assert ("balance", "song-a") not in events
    assert not any(event[0] == "release" for event in events)


@pytest.mark.parametrize("repeats, publish_result, expected", [
    (False, None, True), (True, None, False), (False, True, True), (False, False, False),
])
def test_instrumental_preparation_records_midi_for_the_selected_order(
    monkeypatch, repeats, publish_result, expected,
):
    publication = {"source_signature": "example"} if publish_result is not None else None
    performance = {"has_instrumental_parts": True, "original_midi_available": True,
                   "expanded_midi_available": False}

    async def ensure_midi(*_args, **_kwargs):
        return {"performance_midi": performance}, publication

    async def publish_midi(*_args, **_kwargs):
        return publish_result

    fields = {}
    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply",
                        lambda _job_id, updates, **_kwargs: fields.update(updates))
    orchestrator = SimpleNamespace(
        _ensure_instrumental_midi_artifacts=ensure_midi,
        _finalize_instrumental_midi_files=lambda _publication: {},
        _upload_instrumental_midi_files=lambda *_args, **_kwargs: None,
        _publish_instrumental_midi_session_state=publish_midi,
    )
    job = _job([], choices={"repeats": repeats})
    asyncio.run(sing_all_runner.SingAllRunner(orchestrator)._prepare_instrumentals(
        job, {"current_score": {"version": 3}}))

    assert fields == {"instrumentalsPrepared": True, "instrumentalsAvailable": expected,
                      "finalScoreVersion": 3}


def test_instrumental_preparation_failure_refunds_and_ends_parent(monkeypatch):
    async def fail_prepare(_self, _job, _snapshot):
        raise RuntimeError("made-up MIDI preparation failure")

    monkeypatch.setattr(sing_all_runner.SingAllRunner, "_prepare_instrumentals", fail_prepare)
    job = _job([
        {"itemId": "take:a:lyrics", "type": "take", "mode": "lyrics",
         "childJobId": "take-a", "status": "queued", "creditsReserved": 2},
        {"itemId": "instrumental", "type": "instrumental",
         "reservationId": "parent-a-instrumentals", "status": "queued",
         "creditsReserved": 1},
    ], instrumentalsPrepared=False)
    record, events = _run_job(monkeypatch, job, {})
    assert (record["status"], record["endReason"]) == (
        "failed", "instrumental_failed")
    assert events[:3] == [
        ("release", "take-a"), ("release", "parent-a-instrumentals"),
        ("finish", "failed", "done"),
    ]


def test_solfege_tool_failure_marks_quoted_rows_skipped(monkeypatch, tmp_path):
    updates = []

    def fail_tool(*_args, **_kwargs):
        raise RuntimeError("made-up solfege tool failure")

    def apply(_job_id, fields, **_kwargs):
        updates.append(fields)
        return True

    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply", apply)
    orchestrator = SimpleNamespace(
        _sessions=SimpleNamespace(
            ensure_active_musicxml=lambda *_args: _async_value(tmp_path / "score.xml"),
            session_dir=lambda *_args: tmp_path,
        ),
        _router=SimpleNamespace(call_tool=fail_tool),
        _mcp_musicxml_path=str,
        _settings=SimpleNamespace(project_root=tmp_path),
    )
    job = _job([{"type": "take", "mode": "solfege", "rowId": "row-a", "status": "queued"}],
               rows=[{"rowId": "row-a", "partId": "P1"}], stage="solfege")
    runner = sing_all_runner.SingAllRunner(orchestrator)
    asyncio.run(runner._add_solfege(job, {}))
    assert updates == [{"solfegePrepared": True, "solfegeFailedRows": ["row-a"],
                        "solfegeSelections": {}}]


def test_solfege_leaves_out_takes_skipped_after_a_failed_split(monkeypatch, tmp_path):
    """A part whose split failed has no part and skipped takes; the other parts still get solfège."""
    updates, calls = [], []

    def tool(_name, args):
        calls.append(args["parts"])
        return {"completed_targets": [{"part_id": "Women 1", "lyric_selection": {"verse": "solfege"}}]}

    def apply(_job_id, fields, **_kwargs):
        updates.append(fields)
        return True

    async def persist(_session_id, _result):
        return None

    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply", apply)
    orchestrator = SimpleNamespace(
        _sessions=SimpleNamespace(
            ensure_active_musicxml=lambda *_args: _async_value(tmp_path / "score.xml"),
            session_dir=lambda *_args: tmp_path,
        ),
        _router=SimpleNamespace(call_tool=tool),
        _mcp_musicxml_path=str,
        _persist_solfege_result=persist,
        _settings=SimpleNamespace(project_root=tmp_path),
    )
    job = _job([
        {"type": "take", "mode": "solfege", "rowId": "women-1", "status": "queued"},
        {"type": "take", "mode": "solfege", "rowId": "men-1", "status": "skipped",
         "reason": "split_failed"},
    ], rows=[{"rowId": "women-1", "partId": "Women 1"}, {"rowId": "men-1", "partId": None}],
        stage="solfege")
    asyncio.run(sing_all_runner.SingAllRunner(orchestrator)._add_solfege(job, {}))
    assert calls == [["Women 1"]]
    assert updates == [{"solfegePrepared": True, "solfegeFailedRows": [],
                        "solfegeSelections": {"Women 1": {"verse": "solfege"}}}]


def test_solfege_runs_the_real_tool_and_prepares_every_row(monkeypatch):
    """The other solfège tests stub the tool; this one calls it, so its arguments must match."""
    from src.mcp.tools import call_tool

    root = Path(__file__).resolve().parent.parent
    work = root / "tests" / "output" / f"sing-all-solfege-{uuid4().hex}"
    work.mkdir(parents=True)
    source = work / "score.xml"
    shutil.copy(root / "tests/fixtures/late_first_tempo.musicxml", source)
    updates, persisted = [], []

    def apply(_job_id, fields, **_kwargs):
        updates.append(fields)
        return True

    async def persist(_session_id, result):
        persisted.append(result)

    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply", apply)
    orchestrator = SimpleNamespace(
        _sessions=SimpleNamespace(
            ensure_active_musicxml=lambda *_args: _async_value(source),
            session_dir=lambda *_args: work,
        ),
        _router=SimpleNamespace(call_tool=lambda name, args: call_tool(name, args, "cpu")),
        _mcp_musicxml_path=lambda path: str(Path(path).relative_to(root)),
        _persist_solfege_result=persist,
        _settings=SimpleNamespace(project_root=root),
    )
    job = _job([{"type": "take", "mode": "solfege", "rowId": "row-a", "status": "queued"}],
               rows=[{"rowId": "row-a", "partId": "Soprano"}], stage="solfege")
    try:
        asyncio.run(sing_all_runner.SingAllRunner(orchestrator)._add_solfege(
            job, {"solfege_settings": {"system": "movable_do", "mode": "major", "revision": 1}}))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    assert len(updates) == 1
    assert updates[0]["solfegeFailedRows"] == []
    assert updates[0]["solfegePrepared"] is True
    assert set(updates[0]["solfegeSelections"]) == {"Soprano"}
    assert isinstance(updates[0]["solfegeSelections"]["Soprano"], dict)
    assert len(persisted) == 1


def test_lyrics_take_uses_lowest_numbered_line_when_verse_is_absent():
    selected = []

    async def normalize(args):
        return args

    async def start(_session_id, _score, args, **_kwargs):
        selected.append(args["lyric_selection"])

    async def reparse(*_args, **_kwargs):
        raise AssertionError("The selected line is already loaded")

    orchestrator = SimpleNamespace(
        _normalize_synthesize_voice_color=normalize,
        _start_synthesis_job=start,
        _reparse_score=reparse,
    )
    job = _job([{"itemId": "take:row-a:lyrics", "type": "take", "mode": "lyrics",
                 "rowId": "row-a", "childJobId": "take-a"}],
               rows=[{"rowId": "row-a", "partId": "P1", "voice": "voice_a"}],
               choices={"verse": "3", "language": "en", "repeats": False})
    line_two = {"number": "2", "name": "Made-up second verse"}
    line_ten = {"number": "10", "name": "Made-up tenth verse"}
    snapshot = {
        "score_summary": {"parts": [{"part_id": "P1", "lyric_selections": [line_ten, line_two]}]},
        "current_score": {"score": {"selected_lyric_selection": line_two}},
    }
    runner = sing_all_runner.SingAllRunner(orchestrator)
    asyncio.run(runner._start_take(job, {"itemId": "take:row-a:lyrics"}, snapshot))
    assert selected == [line_two]


async def _async_value(value):
    return value


def test_completed_split_maps_the_visible_derived_lane_to_quoted_row():
    async def snapshot(*args):
        return {}
    orchestrator = SimpleNamespace(
        _sessions=SimpleNamespace(get_snapshot=snapshot),
        _job_store=SimpleNamespace(get_job=lambda job_id: {
            "status": "completed", "reviewRequired": True, "actionRequired": None}),
    )
    runner = sing_all_runner.SingAllRunner(orchestrator)
    job = _job([{"itemId": "split:P1", "type": "split", "sourcePartId": "P1",
                "childJobId": "split-a", "status": "running"}])
    job["rows"] = [{"rowId": "P1:staff1:V1:slot1", "sourcePartId": "P1",
                    "laneId": "dl:p0:source:v1:slot:1", "split": True, "voice": "voice_a"}]
    state = {"current_score": {"score": {
        "parts": [{"part_id": "P1"}, {"part_id": "P2"}],
        "voice_part_transforms": {"a": {
            "part_index": 0, "target_voice_part_id": "V1",
            "source_part_index": 0, "source_voice_part_id": "V1",
            "derived_lane": {"derived_lane_id": "dl:p0:source:v1:slot:1", "slot": 1,
                             "source": {"part_index": 0, "voice_part_id": "V1"}},
            "appended_part_ref": {"part_index": 1, "part_id": "P2"},
        }},
    }}, "score_summary": {"parts": [
        {"part_index": 0, "part_id": "P1"},
        {"part_index": 1, "part_id": "P2", "part_name": "Made-up harmony"},
    ]}}
    children = asyncio.run(runner._children(job, state))
    assert children["split-a"]["parts"] == [
        {"laneKey": "P1:staff1:V1:slot1", "partId": "P2", "name": "Made-up harmony"}]
    assert children["split-a"]["reviewRequired"] is False


def test_a_staff_with_borrowed_lyrics_matches_its_own_rows():
    """A two-staff part: the bottom staff has no words and borrows the top staff's.

    Its lanes' lyric source is part 0, voice 1, for both voices; the lane's own source
    says which staff and voice each lane was split from.
    """
    runner = sing_all_runner.SingAllRunner(SimpleNamespace(_job_store=SimpleNamespace(
        get_job=lambda child_id: {"status": "completed", "reviewRequired": False})))
    job = _job([{"itemId": "split:low", "type": "split", "sourcePartId": "P1-Staff2",
                 "childJobId": "split-low", "status": "running"}])
    job["rows"] = [{"rowId": f"P1-Staff2:staff1:voice part {voice}:slot1",
                    "laneId": f"dl:p1:source:voice-part-{voice}:slot:1",
                    "sourcePartId": "P1-Staff2", "split": True, "voice": "voice_a"}
                   for voice in (1, 2)]
    transforms = {f"low-{voice}": {
        "part_index": 1, "target_voice_part_id": f"voice part {voice}",
        "source_part_index": 0, "source_voice_part_id": "voice part 1",
        "derived_lane": {"derived_lane_id": f"dl:p1:source:voice-part-{voice}:slot:1",
                         "slot": 1, "source": {"part_index": 1,
                                               "voice_part_id": f"voice part {voice}"}},
        "appended_part_ref": {"part_index": 1 + voice, "part_id": f"P-low-{voice}"},
    } for voice in (1, 2)}
    state = {"current_score": {"score": {
        "parts": [{"part_id": "P1-Staff1"}, {"part_id": "P1-Staff2"},
                  {"part_id": "P-low-1"}, {"part_id": "P-low-2"}],
        "voice_part_transforms": transforms,
    }}, "score_summary": {"parts": [
        {"part_index": 0, "part_id": "P1-Staff1"}, {"part_index": 1, "part_id": "P1-Staff2"},
        {"part_index": 2, "part_id": "P-low-1", "part_name": "Made-up low 1"},
        {"part_index": 3, "part_id": "P-low-2", "part_name": "Made-up low 2"},
    ]}}
    children = asyncio.run(runner._children(job, state))
    assert sorted((part["laneKey"], part["partId"]) for part in children["split-low"]["parts"]) == [
        ("P1-Staff2:staff1:voice part 1:slot1", "P-low-1"),
        ("P1-Staff2:staff1:voice part 2:slot1", "P-low-2"),
    ]


def test_concurrent_reconcile_starts_one_solfege_transform(monkeypatch):
    record = _job([{
        "itemId": "take:a:solfege", "type": "take", "rowId": "a",
        "mode": "solfege", "childJobId": "take-a", "status": "queued",
        "creditsReserved": 2,
    }], stage="solfege")
    record["rows"] = [{"rowId": "a", "partId": "P1", "voice": "example-voice"}]
    record["choices"] = {"verse": 1}
    transforms = []

    def load(_job_id):
        return deepcopy(record)

    def apply(_job_id, fields, *, expected_stage, expected_revision, expected_status="running",
              queue_email=False):
        if (record["stage"] != expected_stage
                or record["revision"] != expected_revision):
            return False
        record.update(deepcopy(fields))
        record["revision"] += 1
        return True

    monkeypatch.setattr(sing_all_runner.sing_all_store, "load", load)
    monkeypatch.setattr(sing_all_runner.sing_all_store, "apply", apply)

    async def snapshot(*_args):
        return {"score_id": "score-a", "current_score": {"version": 1, "score": {}}}

    runner = sing_all_runner.SingAllRunner(SimpleNamespace(
        _sessions=SimpleNamespace(get_snapshot=snapshot),
        _job_store=SimpleNamespace(get_job=lambda _job_id: None),
    ))

    async def add_solfege(job, _snapshot):
        transforms.append(job["revision"])
        await asyncio.sleep(0.01)
        assert apply(job["jobId"], {"solfegePrepared": True},
                     expected_stage="solfege", expected_revision=job["revision"])

    async def start_take(_job, _action, _snapshot):
        return None

    runner._add_solfege = add_solfege
    runner._start_take = start_take

    async def run_concurrently():
        await asyncio.gather(runner.reconcile(record["jobId"]),
                             runner.reconcile(record["jobId"]))

    asyncio.run(run_concurrently())
    assert len(transforms) == 1
    assert record["solfegePrepared"] is True
    assert record["stage"] == "singing"


def test_reading_stage_uses_restored_snapshot_score_for_quote_facts(monkeypatch):
    restored = {"source_musicxml_path": "/restored/runner.xml"}
    restore = AsyncMock(return_value=restored)
    voices = AsyncMock(return_value=[])
    runner = sing_all_runner.SingAllRunner(SimpleNamespace(
        _sessions=SimpleNamespace(score_with_snapshot_musicxml=restore),
        _get_voicebank_details=voices,
        _settings=SimpleNamespace(preprocess_chooser_evidence_max_chars=1000),
    ))
    facts = Mock(return_value={"rows": []})
    monkeypatch.setattr(sing_all_runner, "quote_facts", facts)
    snapshot = {"score_id": "score-a", "current_score": {"score": {"selected_verse_number": "1"}}}
    job = _job([], choices={"verse": "1", "rows": []}, judgment={})

    async def score_states():
        for inactive_job in (job, {**job, "stage": "reading", "cancelRequested": True}):
            state = await runner._score_state(inactive_job, snapshot)
            assert state["verse"] == "1"
            assert "rows" not in state
        restore.assert_not_awaited()
        facts.assert_not_called()
        return await runner._score_state({**job, "stage": "reading"}, snapshot)

    state = asyncio.run(score_states())

    assert state["rows"] == []
    assert facts.call_args.args[0] is restored
    restore.assert_awaited_once_with(job["sessionId"], snapshot)
