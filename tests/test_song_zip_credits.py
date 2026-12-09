"""Firestore accounting for Song ZIP quotes, retries and concurrent export updates."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import credits, main, song_zip
from tests.test_song_zip import workspace


def _account(w):
    return w.db.collection("users").document(w.uid)


def _balance(w):
    data = _account(w).get().to_dict()["credits"]
    return data["balance"], data["reserved"]


def _reservations(w):
    docs = w.db.collection("credit_reservations").where(filter=FieldFilter("userId", "==", w.uid)).stream()
    return {doc.id: doc.to_dict() for doc in docs}


def _ledger(w):
    docs = w.db.collection("credit_ledger").where(filter=FieldFilter("userId", "==", w.uid)).stream()
    return {doc.id: doc.to_dict() for doc in docs}


def _one_mix(w):
    take = w.take("Soprano", "P1")
    w.parent([take], mixes="full", version=2)
    return take


def test_concurrent_three_credit_build_charges_once(workspace, monkeypatch):
    w = workspace
    w.instruments()
    soprano, alto = w.take("Soprano", "P1"), w.take("Alto", "P2")
    w.parent([soprano, alto], mixes="all")
    w.take("Tenor", "P3")
    w.take("Bass", "P4")
    _account(w).update({"credits.balance": 3})

    async def scenario():
        q = await w.quote()
        assert q["mixes_to_make"] == q["credits"] == 3
        assert _balance(w) == (3, 0) and not _reservations(w)
        outcomes = await asyncio.gather(w.start(q), w.start(q))
        assert sorted(status for status, _ in outcomes) == [200, 202]
        export_id = q["export_id"]
        hold = f"song-zip-{export_id}-1"
        assert w.dispatched == [export_id]
        assert _balance(w) == (3, 3)
        reservations = _reservations(w)
        assert list(reservations) == [hold]
        assert reservations[hold]["status"] == "pending" and reservations[hold]["jobKind"] == "song_zip"
        assert list(_ledger(w)) == [f"reserve_{hold}"]

        result = await w.work(q)
        assert result["reservationId"] == hold
        assert _balance(w) == (0, 0)
        assert _reservations(w)[hold]["actualCredits"] == 3
        assert {row["type"] for row in _ledger(w).values()} == {"reserve", "settle"}
        # Both the hold and the charge name the Song the zip was made for.
        assert {row.get("sessionId") for row in _ledger(w).values()} == {w.sid}

        ready = await w.quote()
        assert ready["state"] == "ready" and ready["credits"] == 0
        assert (await w.start(ready))[0] == 200
        w.settings.backend_use_storage = True
        valid = f"songZip/{w.uid}/{w.sid}/{export_id}/Practice - Sing All.zip"
        w.export(export_id).update({"zipPath": valid})
        monkeypatch.setattr(song_zip.storage_client, "signed_download_url",
                            lambda *_: ("https://example.test/zip", datetime.now(timezone.utc)))
        for _ in range(2):
            assert (await song_zip.download(w.sid, w.uid, export_id, w.orchestrator))[0] == 200
        assert w.export(export_id).get().to_dict()["downloads"] == 2
        assert len(_ledger(w)) == 2 and _balance(w) == (0, 0)

    asyncio.run(scenario())


def test_stale_quote_and_insufficient_balance_do_not_reserve(workspace, monkeypatch):
    w = workspace
    _one_mix(w)
    endpoint = next(route.endpoint for route in main.app.routes if route.name == "start_song_zip")
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(orchestrator=w.orchestrator)))

    async def owner(_):
        return w.uid

    monkeypatch.setattr(main, "_get_user_id_or_401", owner)

    async def scenario():
        q = await w.quote()
        assert q["credits"] == 1
        changed_cost = main.SongZipRequest(manifest_hash=q["manifest_hash"], credits=0)
        result = await endpoint(w.sid, changed_cost, req)
        assert result.status_code == 409 and json.loads(result.body)["code"] == "quote_changed"
        assert not w.export(q["export_id"]).get().exists
        assert not _reservations(w)
        _account(w).update({"credits.balance": 0})
        matched = main.SongZipRequest(manifest_hash=q["manifest_hash"], credits=1)
        result = await endpoint(w.sid, matched, req)
        assert result.status_code == 409 and json.loads(result.body)["code"] == "not_enough_credits"
        assert not w.export(q["export_id"]).get().exists
        assert not _reservations(w) and not _ledger(w) and not w.dispatched

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["worker", "dispatch", "stale"])
def test_failed_attempt_releases_then_retry_charges_once(workspace, monkeypatch, failure):
    w = workspace
    source = _one_mix(w)

    async def fail_dispatch(*_):
        raise RuntimeError("synthetic dispatch failure")

    async def scenario():
        q = await w.quote()
        export_id = q["export_id"]
        if failure == "dispatch":
            monkeypatch.setattr(song_zip, "start_song_zip", fail_dispatch)
        assert (await w.start(q))[0] == 202
        first_id = f"song-zip-{export_id}-1"
        if failure == "worker":
            path = Path(w.jobs[source]["losslessOutputPath"])
            audio = path.read_bytes()
            path.unlink()
            await song_zip.run_song_zip(export_id, w.orchestrator)
            path.write_bytes(audio)
        elif failure == "stale":
            w.export(export_id).update({"updatedAt": datetime.now(timezone.utc) - timedelta(minutes=11)})
        else:
            monkeypatch.setattr(song_zip, "start_song_zip", w.dispatch)

        failed = await w.quote()
        assert failed["state"] == "failed"
        assert _reservations(w)[first_id]["status"] == "released"
        assert _balance(w) == (100, 0)
        assert (await w.start(failed))[0] == 202
        result = await w.work(q)
        assert result["attempt"] == 2
        assert result["reservationId"] == f"song-zip-{export_id}-2"
        assert _balance(w) == (99, 0)
        assert _reservations(w)[result["reservationId"]]["actualCredits"] == 1
        assert _ledger(w)[f"release_{first_id}"]["amount"] == 0

    asyncio.run(scenario())


def test_ready_settlement_racing_stale_sweep_is_atomic(workspace):
    w = workspace
    _one_mix(w)

    async def scenario():
        q = await w.quote()
        await w.start(q)
        ref = w.export(q["export_id"])
        ref.update({"updatedAt": datetime.now(timezone.utc) - timedelta(minutes=11)})
        attempt = ref.get().to_dict()
        index = w.db.collection("sessions").document(w.sid).collection("zipMixes").document("test-mix")
        await asyncio.gather(
            asyncio.to_thread(song_zip._finish, w.db, ref, attempt, {"state": "ready", "zipPath": "test.zip"},
                              [(index, {"path": "test.mp3"})]),
            asyncio.to_thread(song_zip._sweep, w.db, ref, w.sid, w.uid),
        )
        export = ref.get().to_dict()
        reservation = _reservations(w)[attempt["reservationId"]]
        outcome = export["state"], reservation["status"]
        assert outcome in {("ready", "settled"), ("failed", "released")}
        assert index.get().exists == (outcome[0] == "ready")
        assert _balance(w) == ((99, 0) if outcome[0] == "ready" else (100, 0))
        if outcome[0] == "failed":
            await song_zip.run_song_zip(q["export_id"], w.orchestrator)
            assert _balance(w) == (100, 0)
            retry = await w.quote()
            await w.start(retry)
            await asyncio.to_thread(
                song_zip._finish, w.db, ref, attempt, {"state": "ready", "zipPath": "stale.zip"},
                [(index, {"path": "stale.mp3"})])
            assert not index.get().exists and _balance(w) == (100, 1)
            assert (await w.work(retry))["attempt"] == 2
        else:
            assert (await w.start(await w.quote()))[0] == 200
        assert _balance(w) == (99, 0)
        assert sum(row["type"] == "settle" for row in _ledger(w).values()) == 1

    asyncio.run(scenario())


def test_worker_frees_unused_hold_when_mix_becomes_reusable(workspace):
    w = workspace
    _one_mix(w)

    async def scenario():
        q, build, _ = await song_zip._quote_with_build(w.sid, w.uid, w.orchestrator)
        await w.start(q)
        assert _balance(w) == (100, 1)
        mix = build.mixes[0]
        path = w.directory / "songZip" / "mixes" / f"{mix.identity}.mp3"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"reusable mix")
        song_zip._mix_index(w.db, w.sid).document(mix.identity).set({"path": str(path)})
        result = await w.work(q)
        assert result["mixes"][0]["reused"]
        assert _reservations(w)[result["reservationId"]]["actualCredits"] == 0
        assert _balance(w) == (100, 0)

    asyncio.run(scenario())


def test_zero_credit_build_creates_no_hold(workspace):
    w = workspace
    w.parent([w.take("Soprano", "P1")], mixes="full")

    async def scenario():
        q = await w.quote()
        assert q["credits"] == 0 and (await w.start(q))[0] == 202
        record = await w.work(q)
        assert record["reservationId"] is None
        assert json.loads(record["manifest"])["recipe"] == {"mode": "lyrics", "mixes": "all"}
        assert len(record["mixes"]) == 1 and record["mixes"][0]["reused"]
        assert _balance(w) == (100, 0)
        assert not _reservations(w) and not _ledger(w)

    asyncio.run(scenario())


def test_credit_guard_refusal_does_not_touch_hold_or_ledger(workspace):
    w = workspace
    assert credits.reserve_credits(w.uid, "guard-probe", 3).status == "reserved"

    class Refuse:
        def read(self, _):
            return "test_refusal"

        def write(self, _):
            pytest.fail("Refused guard must leave all records unchanged")

    missing = credits.settle_mixes_reservation(w.uid, "missing-probe", 3, guard=Refuse())
    assert (missing.status, missing.reason) == ("refused", "test_refusal")
    result = credits.settle_mixes_reservation(w.uid, "guard-probe", 3, guard=Refuse())
    assert (result.status, result.reason) == ("refused", "test_refusal")
    result = credits.release_credits(w.uid, "guard-probe", guard=Refuse())
    assert (result.status, result.reason) == ("refused", "test_refusal")
    assert _balance(w) == (100, 3)
    assert _reservations(w)["guard-probe"]["status"] == "pending"
    assert list(_ledger(w)) == ["reserve_guard-probe"]


def test_guarded_settlement_rejects_amount_above_reserved(workspace):
    w = workspace
    hold = f"probe-{w.sid}"
    assert credits.reserve_credits(w.uid, hold, 1).status == "reserved"

    def reject_write(_):
        pytest.fail("An over-budget settlement must not publish the export")

    guard = SimpleNamespace(read=lambda _: None, write=reject_write)
    result = credits.settle_mixes_reservation(w.uid, hold, 2, guard=guard)
    assert result.status == "reconciliation_required"
    assert _balance(w) == (100, 1)
    assert _reservations(w)[hold]["status"] == "pending"
    assert list(_ledger(w)) == [f"reserve_{hold}"]




def test_long_song_zip_stays_live_as_each_step_completes(workspace, monkeypatch):
    w = workspace
    w.instruments()
    soprano, alto = w.take("Soprano", "P1"), w.take("Alto", "P2")
    w.parent([soprano, alto], mixes="all")
    w.take("Tenor", "P3")
    w.take("Bass", "P4")
    clock = SimpleNamespace(now=datetime(2026, 12, 4, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(song_zip, "_now", lambda: clock.now)
    started_at = clock.now
    observed = []
    quotes = []
    original_take = song_zip.package._take_wav
    original_instruments = song_zip.package.render_instruments
    original_write_mix = song_zip.package._write_mix
    original_read_mix = song_zip._read_mix
    original_archive = song_zip.package._write_archive
    original_upload = song_zip._upload

    async def scenario():
        quote = await w.quote()
        assert quote["credits"] == 3
        assert (await w.start(quote))[0] == 202
        export = w.export(quote["export_id"])

        def advance(stage):
            observed.append((stage, export.get().to_dict()["updatedAt"], clock.now))
            clock.now += timedelta(minutes=4)

        async def take(*args):
            advance("take")
            quotes.append(await w.quote())
            return await original_take(*args)

        def accompaniment(*args):
            advance("accompaniment")
            return original_instruments(*args)

        async def write_mix(*args):
            advance("new mix")
            quotes.append(await w.quote())
            return await original_write_mix(*args)

        async def read_mix(*args):
            advance("reused mix")
            return await original_read_mix(*args)

        def write_archive(*args):
            advance("archive")
            return original_archive(*args)

        async def upload(path, key, content_type, settings):
            if content_type == "application/zip":
                observed.append(("zip upload", export.get().to_dict()["updatedAt"], clock.now))
            await original_upload(path, key, content_type, settings)

        monkeypatch.setattr(song_zip.package, "_take_wav", take)
        monkeypatch.setattr(song_zip.package, "render_instruments", accompaniment)
        monkeypatch.setattr(song_zip.package, "_write_mix", write_mix)
        monkeypatch.setattr(song_zip, "_read_mix", read_mix)
        monkeypatch.setattr(song_zip.package, "_write_archive", write_archive)
        monkeypatch.setattr(song_zip, "_upload", upload)

        record = await w.work(quote)
        assert clock.now - started_at > timedelta(minutes=10)
        assert sorted(stage for stage, _, _ in observed) == sorted(
            ["take"] * 4 + ["accompaniment"] + ["new mix"] * 3 + ["reused mix"] * 2
            + ["archive", "zip upload"])
        for stage, last_progress, expected in observed:
            assert last_progress == expected, stage
        assert all(item["state"] == "building" for item in quotes)
        assert _balance(w) == (97, 0)
        reservation = _reservations(w)[record["reservationId"]]
        assert reservation["status"] == "settled" and reservation["actualCredits"] == 3
        assert sorted(entry["type"] for entry in _ledger(w).values()) == ["reserve", "settle"]

    asyncio.run(scenario())


def test_heartbeat_stops_worker_after_stale_sweep_releases_hold(workspace, monkeypatch, caplog):
    w = workspace
    take = w.take("Soprano", "P1")
    w.take("Alto", "P2")
    w.parent([take], mixes="full", version=2)
    clock = SimpleNamespace(now=datetime(2026, 12, 4, 16, tzinfo=timezone.utc))
    monkeypatch.setattr(song_zip, "_now", lambda: clock.now)
    original_take = song_zip.package._take_wav
    original_finish = song_zip._finish
    finishes = []
    fetched = 0

    async def read_take(*args):
        nonlocal fetched
        fetched += 1
        if fetched == 2:
            # The worker stopped after the first take long enough for a quote
            # on another request to commit the stale sweep.
            clock.now += timedelta(minutes=11)
            stale = await w.quote()
            assert (stale["state"], stale["error"]) == ("failed", "stale")
        return await original_take(*args)

    def finish(db, ref, attempt, fields, *args, **kwargs):
        finishes.append((fields["state"], fields.get("error")))
        return original_finish(db, ref, attempt, fields, *args, **kwargs)

    async def mix(*_):
        pytest.fail("The superseded worker should stop before rendering or publishing a mix")

    monkeypatch.setattr(song_zip.package, "_take_wav", read_take)
    monkeypatch.setattr(song_zip, "_finish", finish)
    monkeypatch.setattr(song_zip.package, "_write_mix", mix)

    async def scenario():
        quote = await w.quote()
        assert (await w.start(quote))[0] == 202
        assert _balance(w) == (100, 1)
        await song_zip.run_song_zip(quote["export_id"], w.orchestrator)
        record = w.export(quote["export_id"]).get().to_dict()
        assert record["state"] == "failed" and record["error"] == "stale"
        assert record["zipPath"] is None
        assert finishes == [("failed", "stale")]
        assert _reservations(w)[record["reservationId"]]["status"] == "released"
        assert sorted(entry["type"] for entry in _ledger(w).values()) == ["release", "reserve"]
        assert _balance(w) == (100, 0)
        assert "Song ZIP build superseded; stopping." in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize("changes", [{"attempt": 2}, {"reservationId": "another-attempt-hold"}])
def test_heartbeat_cannot_touch_superseded_attempt(workspace, monkeypatch, changes):
    w = workspace
    w.parent([w.take("Soprano", "P1")], mixes="none")

    async def scenario():
        quote = await w.quote()
        assert (await w.start(quote))[0] == 202
        ref = w.export(quote["export_id"])
        attempt = ref.get().to_dict()
        ref.update(changes)
        after = ref.get().to_dict()
        monkeypatch.setattr(song_zip, "_now", lambda: after["updatedAt"] + timedelta(minutes=2))
        assert not song_zip._touch(w.db, ref, attempt)
        assert ref.get().to_dict() == after

    asyncio.run(scenario())
