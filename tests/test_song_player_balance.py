"""Song vocal balance is applied when takes land in either session store."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src.backend import sing_all_store, songs
from src.backend.orchestrator import Orchestrator
from tests.test_score_job_history import upload, workspace  # noqa: F401
from tests.test_songs_backend import _create_session, _start_take, _upload_score, client  # noqa: F401


def take(score_id, part, gain, mode="lyrics", **extra):
    return {
        "scoreId": score_id, "jobKind": "synthesis", "status": "completed",
        "audioTrack": {"key": f"{part}:{mode}", "part_id": part, "mode": mode},
        "vocalGainDb": gain, **extra,
    }


def mix(score_id, *vocals):
    return songs.PlayerMix.model_validate({
        "score_id": score_id, "vocals": [
            {"muted": True, "solo": True, **vocal} for vocal in vocals
        ], "instruments": [], "bus": {"muted": False, "solo": False, "level_db": 0},
    })


async def tracks(store, sid):
    player = await store.get_player(sid, "owner")
    return {track["key"]: track for track in player["vocals"]}


def test_take_rebalances_mode_and_keeps_user_levels_on_resing(workspace):
    store, _, _ = workspace

    async def scenario():
        sid = (await store.create_session("owner")).id
        score, _ = await upload(store, sid)
        await store.record_take(sid, "lyrics-a", take(score, "A", 0))
        await store.record_take(sid, "solfege-a", take(score, "A", 10, "solfege"))
        await store.record_take(sid, "lyrics-b", take(score, "B", -6))
        player = await tracks(store, sid)
        assert player["B:lyrics"]["volume"] == pytest.approx(10 ** (-6 / 20))
        assert player["A:solfege"]["volume"] == 1.0
        await store.save_mix(sid, "owner", mix(score, {"key": "A:lyrics", "volume": 0.4}))
        await store.record_take(sid, "lyrics-a-new", take(score, "A", 6))
        await store.record_take(sid, "lyrics-b-new", take(score, "B", 2))
        await store.record_take(sid, "silent", take(score, "C", None))
        player = await tracks(store, sid)
        assert player["A:lyrics"]["volume"] == 0.4
        assert player["A:lyrics"]["volumeSetBy"] == "user"
        assert player["B:lyrics"]["volumeSetBy"] == "auto"
        assert player["B:lyrics"]["volume"] == pytest.approx(10 ** (-4 / 20))
        assert player["C:lyrics"]["volume"] == 1.0
        assert player["C:lyrics"]["vocalGainDb"] is None

    asyncio.run(scenario())


def test_legacy_balance_backfill_keeps_mixer_changes(workspace):
    store, _, _ = workspace

    async def scenario():
        sid = (await store.create_session("owner")).id
        score, _ = await upload(store, sid)
        for key in ("A", "B", "C", "D", "E", "F"):
            await store.record_take(sid, key, take(score, key, None))
        player = await store.get_player(sid, "owner")
        old_levels = [1.0, 10 ** (-6 / 20), 0.8, 1.0, 0.6, 1.0]
        for track, volume in zip(player["vocals"], old_levels):
            track.pop("volumeSetBy")
            track.pop("vocalGainDb")
            track["volume"] = volume
        if hasattr(store, "_player_ref"):
            store._player_ref(sid).set(player)
        else:
            store._sessions[sid].player = player
        await store.save_mix(sid, "owner", mix(score, {"key": "D:lyrics", "volume": 0.3}))
        await store.record_take(sid, "new", take(score, "G", 6), legacy={
            "A": (0, None), "B": (-6, old_levels[1]), "C": (-3, None),
            "D": (0, 0.3), "E": (None, None), "F": (0, None),
        })
        player = await tracks(store, sid)
        assert player["A:lyrics"]["volume"] == pytest.approx(10 ** (-6 / 20))
        assert player["B:lyrics"]["volumeSetBy"] == "auto"
        assert player["B:lyrics"]["volume"] == pytest.approx(10 ** (-12 / 20))
        assert player["C:lyrics"]["volumeSetBy"] == "user"
        assert player["C:lyrics"]["volume"] == 0.8
        assert player["D:lyrics"]["volumeSetBy"] == "user"
        assert player["D:lyrics"]["volume"] == 0.3
        assert player["E:lyrics"]["volume"] == 0.6
        with_volume = await store.get_player(sid, "owner")
        await store.save_mix(sid, "owner", mix(score, {"key": "A:lyrics"},
            {"key": "F:lyrics", "volume": player["F:lyrics"]["volume"]}))
        player = await tracks(store, sid)
        assert player["A:lyrics"]["volumeSetBy"] == "auto"
        assert player["A:lyrics"]["volume"] == with_volume["vocals"][0]["volume"]
        assert player["A:lyrics"]["muted"] and player["A:lyrics"]["solo"]
        assert player["F:lyrics"]["volumeSetBy"] == "auto"

    asyncio.run(scenario())


def test_measure_once_and_backfill_from_owned_package_and_individual_wav(workspace, monkeypatch):
    store, _, _ = workspace
    jobs = {}

    class MemoryJobs:
        def get_job(self, key):
            return dict(jobs[key])

        def get_jobs(self, keys):
            return {key: dict(jobs[key]) for key in keys}

        def update_job(self, key, **fields):
            jobs[key].update(fields)

    class TestOrchestrator:
        _record_take_in_player = Orchestrator._record_take_in_player

        async def _ensure_vocal_gain(self, key, job):
            return await Orchestrator._ensure_vocal_gain(self, key, job)

    async def scenario():
        sid = (await store.create_session("owner")).id
        score, _ = await upload(store, sid)
        path = store.session_dir(sid) / "voice.wav"
        rate = 8000
        sf.write(path, 0.07 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate), rate)
        for key in ("A", "B", "C"):
            record = take(score, key, None, userId="owner", sessionId=sid, outputPath=str(path))
            record.pop("vocalGainDb")
            jobs[key] = record
        jobs["A"]["parentJobId"] = "parent"
        await store.record_take(sid, "A", jobs["A"])
        await store.record_take(sid, "B", jobs["B"])
        old = await store.get_player(sid, "owner")
        for track in old["vocals"]:
            del track["volumeSetBy"], track["vocalGainDb"]
        if hasattr(store, "_player_ref"):
            store._player_ref(sid).set(old)
        else:
            store._sessions[sid].player = old
        package = {
            "uid": "owner", "sessionId": sid, "items": [
                {"type": "take", "status": "done", "mode": "lyrics", "childJobId": "A"}
            ], "package": {"stats": {"balances": [
                {"mode": "lyrics", "stats": {"vocals": [{"gain_db": -4}]}}
            ]}},
        }
        monkeypatch.setattr(sing_all_store, "load", lambda _: package)
        processor = TestOrchestrator()
        processor._sessions = store
        processor._job_store = MemoryJobs()
        processor._settings = SimpleNamespace(
            backend_use_storage=False, project_root=Path(store._project_root))
        from logging import getLogger

        processor._logger = getLogger(__name__)
        await processor._record_take_in_player(sid, "C")
        player = await tracks(store, sid)
        assert player["A:lyrics"]["vocalGainDb"] == -4
        assert player["B:lyrics"]["vocalGainDb"] == jobs["B"]["vocalGainDb"]
        assert player["C:lyrics"]["vocalGainDb"] == jobs["C"]["vocalGainDb"]
        assert isinstance(jobs["C"]["vocalGainDb"], float)
        path.unlink()
        await processor._record_take_in_player(sid, "C")
        assert (await tracks(store, sid)) == player
        jobs["D"] = take(score, "D", None, userId="owner", sessionId=sid,
                         outputPath=str(path))
        del jobs["D"]["vocalGainDb"]
        await processor._record_take_in_player(sid, "D")
        assert "vocalGainDb" in jobs["D"] and jobs["D"]["vocalGainDb"] is None
        assert (await tracks(store, sid))["D:lyrics"]["volume"] == 1

    asyncio.run(scenario())


def test_player_get_matches_workspace_and_hides_other_users_songs(client):
    test_client, app = client
    sid = _create_session(test_client)
    assert test_client.get(f"/songs/{sid}/player").status_code == 404
    assert _upload_score(test_client, sid).status_code == 200
    data = _start_take(app, sid, "balance-test-take", vocalGainDb=-2)
    asyncio.run(app.state.sessions.record_take(sid, "balance-test-take", data))
    response = test_client.get(f"/songs/{sid}/player")
    assert response.status_code == 200
    assert response.json() == test_client.get(f"/songs/{sid}/workspace").json()["player"]
    other = asyncio.run(app.state.sessions.create_session("other"))
    asyncio.run(upload(app.state.sessions, other.id))
    assert test_client.get(f"/songs/{other.id}/player").status_code == 404
