"""Song ZIP quote, reuse, worker and owner-only download contracts."""

import asyncio
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
import soundfile
from google.cloud import firestore

from src.backend import credits, main, sing_all_package as package, song_zip, songs
from src.backend.reverb import ReverbSetting
from src.backend.sing_all_mix import FULL_INSTRUMENTS_DB, Stem, balanced_mix


class Workspace:
    def __init__(self, db, directory):
        self.db = db
        self.directory = directory
        self.uid = f"song-zip-owner-{uuid4().hex}"
        self.sid = f"song-{uuid4().hex}"
        self.state = SimpleNamespace(
            id=self.sid, user_id=self.uid, song=lambda: {"title": "Practice"},
            title="Practice", song_info={}, score_id="score", current_score_version=3,
            files={}, score_summary={})
        # Dry, as these tests reuse a Sing All's own mixes; test_song_zip_reverb.py has the rooms.
        self.player = {"scoreId": "score", "vocals": [], "repeats": False,
                       "reverb": ReverbSetting(space="off").stored()}
        self.jobs = {}
        self.dispatched = []
        self.settings = SimpleNamespace(
            backend_use_storage=False, project_root=directory, reverb_enabled=True,
            storage_bucket="synthetic-bucket", sing_all_soundfont_path=directory / "gm.sf2")
        self.orchestrator = SimpleNamespace(
            _sessions=self, _settings=self.settings,
            _job_store=SimpleNamespace(get_jobs=self.get_jobs))

    async def get_session(self, sid, uid):
        if (sid, uid) != (self.sid, self.uid):
            raise PermissionError
        return self.state

    async def get_song_row(self, sid, uid):
        return (await self.get_session(sid, uid)).song()

    async def get_player(self, sid, uid):
        await self.get_session(sid, uid)
        return self.player

    def session_dir(self, _):
        return self.directory

    def get_jobs(self, ids):
        return {key: self.jobs[key] for key in ids if key in self.jobs}

    async def dispatch(self, export_id, _):
        self.dispatched.append(export_id)

    def take(self, name, part, *, mode="lyrics", verse="1", amplitude=0.07):
        key = uuid4().hex
        path = self.directory / f"{key}.wav"
        phase = np.arange(16000) * (2 * np.pi * (280 + 50 * len(self.jobs)) / 16000)
        soundfile.write(path, np.sin(phase) * amplitude, 16000)
        job = {
            "sessionId": self.sid, "userId": self.uid, "scoreId": "score",
            "status": "completed", "losslessOutputPath": str(path),
            "audioUrl": "available", "voicebankId": "synthetic", "voicebankName": "Synthetic",
            "audioTrack": {"part_id": part, "label": name, "mode": mode, "verse_number": verse,
                           "part_index": 0, "key": f"id:{part}:{mode}"},
        }
        self.jobs[key] = job
        songs.apply_take(self.player, key, job)
        return key

    def parent(self, take_ids, *, mode="lyrics", mixes="none", state="done",
               status="completed", repeats=False, version=3, part_ids=True):
        key = uuid4().hex
        take_items, rows = [], []
        for source_id in take_ids:
            track = self.jobs[source_id]["audioTrack"]
            row_id = track["part_id"]
            take_items.append({"type": "take", "status": "done", "mode": track["mode"],
                               "rowId": row_id, "childJobId": source_id})
            row = {"rowId": row_id, "partId": row_id, "name": track["label"],
                   "voice": "synthetic", "voiceName": "Synthetic"}
            if row not in rows:
                rows.append(row)
        folder = self.directory / "singAll" / key
        (folder / "mixes").mkdir(parents=True)
        package_files = []
        if mixes != "none":
            for use_mode in {item["mode"] for item in take_items}:
                mode_label = "solfège" if use_mode == "solfege" else use_mode
                filenames = [("full_mix", None, f"Full mix ({mode_label}).mp3")]
                if mixes == "all":
                    filenames.extend(("part_mix", row["partId"], f"{row['name']} ({mode_label}).mp3")
                                     for row in rows)
                for kind, pid, filename in filenames:
                    (folder / "mixes" / filename).write_bytes(b"original mix:" + filename.encode())
                    package_files.append({"name": "folder/" + filename, "mode": use_mode,
                                          "partId": pid, "kind": kind})
        record = {
            "sessionId": self.sid, "uid": self.uid, "scoreId": "score", "status": status,
            "title": "Practice", "createdAt": datetime.now(timezone.utc),
            "choices": {"mode": mode, "mixes": mixes, "repeats": repeats, "verse": "1"},
            "finalScoreVersion": version, "items": take_items, "rows": rows,
            "package": {"state": state, "files": package_files,
                        "zipPath": str(folder / "Practice - Sing All.zip")},
        }
        if not part_ids:
            for row in record["rows"]:
                row.pop("partId")
        self.db.collection("singAllJobs").document(key).set(record)
        return record

    def instruments(self):
        self.state.score_summary["performance_midi"] = {"instrumental_parts": [
            {"eligible": True, "raw_part_id": "piano", "playback_preset": {"bank": 0, "program": 0}}]}
        for repeats, content in ((False, b"written midi"), (True, b"expanded midi")):
            key = package._midi_key(repeats)
            path = self.directory / f"{key}.mid"
            path.write_bytes(content)
            self.state.files[key] = str(path)

    def export(self, export_id):
        return self.db.collection("songZipExports").document(export_id)

    async def quote(self):
        return await song_zip.quote(self.sid, self.uid, self.orchestrator)

    async def start(self, quote):
        return await song_zip.start_or_join(
            self.sid, self.uid, quote["manifest_hash"], quote["credits"], self.orchestrator)

    async def work(self, q):
        await song_zip.run_song_zip(q["export_id"], self.orchestrator)
        record = self.export(q["export_id"]).get().to_dict()
        assert record["state"] == "ready", record.get("error")
        return record


@pytest.fixture
def workspace(monkeypatch, tmp_path, firestore_emulator):
    db = firestore.Client(project="demo-project")
    workspace = Workspace(db, tmp_path)
    monkeypatch.setattr(song_zip, "get_firestore_client", lambda: db)
    monkeypatch.setattr(credits, "get_firestore_client", lambda: db)
    db.collection("users").document(workspace.uid).set({"credits": {"balance": 100, "reserved": 0}})
    monkeypatch.setattr(song_zip, "start_song_zip", workspace.dispatch)
    monkeypatch.setattr(package, "_credit_file", lambda *_: ("character.txt", b"Name: Synthetic"))
    monkeypatch.setattr(package, "render_instruments",
                        lambda *_: np.full((16000, 2), 0.012, dtype=np.float32))
    monkeypatch.setattr(package, "write_mp3",
                        lambda audio, _, path: path.write_bytes(audio.astype(np.float32).tobytes()))
    return workspace


def test_cross_job_zip_reuses_only_matching_inputs_and_rebalances(workspace):
    w = workspace
    w.instruments()
    soprano = w.take("Soprano", "P1")
    alto = w.take("Alto", "P2", amplitude=0.15)
    w.parent([soprano, alto], mixes="all")
    tenor = w.take("Tenor", "P3", amplitude=0.03)
    bass = w.take("Bass", "P4")
    async def scenario():
        quote = await w.quote()
        assert quote["state"] == "quote" and quote["mixes_to_make"] == quote["credits"] == 3
        results = await asyncio.gather(w.start(quote), w.start(quote))
        assert sorted(status for status, _ in results) == [200, 202]
        assert w.dispatched == [quote["export_id"]]
        record = await w.work(quote)
        manifest = json.loads(record["manifest"])
        assert manifest["sounds"] == [[0, 0]]
        assert record["manifestHash"] == song_zip._hash(record["manifest"].encode())
        assert len(record["mixes"]) == 5
        with zipfile.ZipFile(record["zipPath"]) as archive:
            root = "Practice - Sing All/"
            ids = [soprano, alto, tenor, bass]
            for source_id in ids:
                job = w.jobs[source_id]
                assert archive.read(root + f"1 Solo vocals/{job['audioTrack']['label']} (lyrics).wav") == (
                    Path(job["losslessOutputPath"]).read_bytes())
            exported = archive.read(root + "3 Full mixes/Full mix (lyrics).mp3")
            stems = [Stem(w.jobs[source_id]["audioTrack"]["label"],
                          package._read_wav(Path(w.jobs[source_id]["losslessOutputPath"]))[0])
                     for source_id in ids]
            expected, _ = balanced_mix(stems, np.full((16000, 2), 0.012, dtype=np.float32),
                                       FULL_INSTRUMENTS_DB, 16000)
            np.testing.assert_allclose(np.frombuffer(exported, np.float32), expected.ravel())
            assert archive.read(root + "2 Part-dominant mixes/Soprano (lyrics).mp3") == (
                b"original mix:Soprano (lyrics).mp3")
        ready = await w.quote()
        assert ready["state"] == "ready" and ready["credits"] == 0
        assert (await w.start(ready))[0] == 200

        replacement = w.take("Tenor", "P3", amplitude=0.11)
        refreshed = await w.quote()
        assert refreshed["manifest_hash"] != quote["manifest_hash"] and refreshed["credits"] == 2
        assert (await w.start(quote))[0] == 409
        assert (await w.start(refreshed))[0] == 202
        changed = await w.work(refreshed)
        bass_mix = next(mix for mix in record["mixes"] if mix["fileName"].startswith("Bass"))
        with zipfile.ZipFile(changed["zipPath"]) as archive:
            assert archive.read(root + "1 Solo vocals/Tenor (lyrics).wav") == (
                Path(w.jobs[replacement]["losslessOutputPath"]).read_bytes())
            assert archive.read(root + "2 Part-dominant mixes/Bass (lyrics).mp3") == (
                Path(bass_mix["path"]).read_bytes())

        Path(w.state.files["instrumental_midi_original_path"]).write_bytes(b"new piano notes")
        w.state.current_score_version += 1
        edited = await w.quote()
        assert edited["manifest_hash"] != refreshed["manifest_hash"]
        assert edited["credits"] == 5

    asyncio.run(scenario())


@pytest.mark.parametrize("both, instruments, expected_count", [
    (False, False, 1),
    (True, False, 2),
    (False, True, 3),
    (True, True, 5),
])
def test_zip_plans_mixes_from_player_takes(workspace, both, instruments, expected_count):
    w = workspace
    if instruments:
        w.instruments()
    soprano = w.take("Soprano", "P1", verse="2")
    tenor = w.take("Tenor", "P3")
    w.parent([tenor])
    if both:
        w.take("Alto", "P2", mode="solfege", verse="generated")
    w.player["repeats"] = True

    async def scenario():
        quote = await w.quote()
        assert quote["mixes_to_make"] == quote["credits"] == expected_count
        assert (await w.start(quote))[0] == 202
        record = await w.work(quote)
        mode = "both" if both else "lyrics"
        assert json.loads(record["manifest"])["recipe"] == {"mode": mode, "mixes": "all"}
        assert len(record["mixes"]) == expected_count
        with zipfile.ZipFile(record["zipPath"]) as archive:
            root = "Practice - Sing All/"
            names = set(archive.namelist())
            assert archive.read(root + "1 Solo vocals/Soprano (lyrics).wav") == (
                Path(w.jobs[soprano]["losslessOutputPath"]).read_bytes())
            assert root + "1 Solo vocals/Tenor (lyrics).wav" in names
            expected_mixes = {root + "3 Full mixes/Full mix (lyrics).mp3"}
            readme = archive.read(root + "README.txt").decode()
            assert f"Modes: {mode}\n" in readme
            assert "\nVerse:" not in readme
            assert "Soprano / Synthetic / lyrics / verse 2\n" in readme
            assert root + "5 Voicebank credits/Synthetic/character.txt" in names
            if both:
                assert root + "1 Solo vocals/Alto (solfège).wav" in names
                assert "Alto / Synthetic / solfège / verse generated\n" in readme
                expected_mixes.add(root + "3 Full mixes/Full mix (solfège).mp3")
            if instruments:
                assert archive.read(root + "4 Instrumentals/Practice.mid") == b"expanded midi"
                expected_mixes.update({
                    root + "2 Part-dominant mixes/Soprano (lyrics).mp3",
                    root + "2 Part-dominant mixes/Tenor (lyrics).mp3",
                })
                if both:
                    expected_mixes.add(root + "2 Part-dominant mixes/Alto (solfège).mp3")
            assert {name for name in names if name.endswith(".mp3")} == expected_mixes

    asyncio.run(scenario())


def test_zip_mixes_new_soprano_and_alto_with_earlier_tenor_and_bass(workspace):
    w = workspace
    names = ["Soprano", "Alto", "Tenor", "Bass"]
    first = [w.take(name, f"P{index}") for index, name in enumerate(names, 1)]
    w.parent(first)
    second = [w.take(name, f"P{index}", amplitude=0.1)
              for index, name in enumerate(names[:2], 1)]
    w.parent(second)

    async def scenario():
        quote = await w.quote()
        assert quote["mixes_to_make"] == quote["credits"] == 1
        assert (await w.start(quote))[0] == 202
        record = await w.work(quote)
        with zipfile.ZipFile(record["zipPath"]) as archive:
            root = "Practice - Sing All/"
            ids = second + first[2:]
            for name, source_id in zip(names, ids, strict=True):
                assert archive.read(root + f"1 Solo vocals/{name} (lyrics).wav") == (
                    Path(w.jobs[source_id]["losslessOutputPath"]).read_bytes())
            audio = archive.read(root + "3 Full mixes/Full mix (lyrics).mp3")
            stems = [Stem(name, package._read_wav(Path(w.jobs[source_id]["losslessOutputPath"]))[0])
                     for name, source_id in zip(names, ids, strict=True)]
            expected, _ = balanced_mix(stems, None, FULL_INSTRUMENTS_DB, 16000)
            np.testing.assert_allclose(np.frombuffer(audio, np.float32), expected.ravel())
        ready = await w.quote()
        assert ready["state"] == "ready" and ready["credits"] == 0

    asyncio.run(scenario())


def test_legacy_zip_shortcut_requires_matching_title_and_readme(workspace):
    w = workspace
    take = w.take("Soprano", "P1")
    parent = w.parent([take], mixes="full")
    original = Path(parent["package"]["zipPath"])
    readme = package._package_readme(
        "Practice", {}, "lyrics", False,
        [package.PackageTake("P1", "Soprano", "lyrics", "synthetic", "Synthetic", "1")])
    with zipfile.ZipFile(original, "w") as archive:
        archive.writestr("Practice - Sing All/README.txt", readme)

    async def scenario():
        quote = await w.quote()
        assert (await w.start(quote))[0] == 200
        assert not w.dispatched
        record = w.export(quote["export_id"]).get().to_dict()
        assert record["zipPath"] == str(original)
        assert json.loads(record["manifest"])["recipe"] == {"mode": "lyrics", "mixes": "all"}
        assert len(record["mixes"]) == 1 and record["mixes"][0]["reused"]
        w.state.song_info = {"composer": "Example Composer"}
        changed = await w.quote()
        assert changed["credits"] == 0 and changed["export_id"] != quote["export_id"]
        assert (await w.start(changed))[0] == 202
        record = await w.work(changed)
        with zipfile.ZipFile(record["zipPath"]) as archive:
            assert b"Composer: Example Composer" in archive.read("Practice - Sing All/README.txt")

    asyncio.run(scenario())


def test_failure_stale_retry_and_blocked_states(workspace):
    w = workspace

    async def scenario():
        q = await w.quote()
        assert q["blocked"] == "no_package" and (await w.start(q))[0] == 409
        w.parent([])
        active = w.parent([], state="zipping", status="running")
        assert (await w.quote())["blocked"] == "sing_all_running"
        parents = list(w.db.collection("singAllJobs").where(
            filter=firestore.FieldFilter("sessionId", "==", w.sid)).stream())
        for doc in parents:
            if doc.to_dict() == active:
                doc.reference.delete()
        q = await w.quote()
        assert q["blocked"] == "no_takes" and (await w.start(q))[0] == 409
        source = w.take("Soprano", "P1")
        q = await w.quote()
        assert (await w.start(q))[0] == 202
        ref = w.export(q["export_id"])
        ref.update({"updatedAt": datetime.now(timezone.utc) - timedelta(minutes=11)})
        assert (await w.quote())["error"] == "stale"
        retry = await w.quote()
        assert (await w.start(retry))[0] == 202
        wav = Path(w.jobs[source]["losslessOutputPath"])
        audio = wav.read_bytes()
        wav.unlink()
        await song_zip.run_song_zip(q["export_id"], w.orchestrator)
        failed = await w.quote()
        assert failed["state"] == "failed"
        wav.write_bytes(audio)
        assert (await w.start(failed))[0] == 202
        assert (await w.work(q))["attempt"] == 3

    asyncio.run(scenario())


def test_download_owner_ready_storage_prefix_and_counter(workspace, monkeypatch):
    w = workspace
    w.parent([w.take("Soprano", "P1")])

    async def scenario():
        quote = await w.quote()
        await w.start(quote)
        export_id = quote["export_id"]
        ref = w.export(export_id)
        assert (await song_zip.download(w.sid, w.uid, export_id, w.orchestrator))[0] == 409
        with pytest.raises(PermissionError):
            await song_zip.download(w.sid, "another-owner", export_id, w.orchestrator)
        w.settings.backend_use_storage = True
        ref.update({"state": "ready", "zipPath": "outside/file.zip"})
        assert (await song_zip.download(w.sid, w.uid, export_id, w.orchestrator))[0] == 409
        path = f"songZip/{w.uid}/{w.sid}/{export_id}/Practice - Sing All.zip"
        ref.update({"zipPath": path})
        signed = []
        expires = datetime.now(timezone.utc)
        def sign(bucket, key, filename):
            signed.append((bucket, key, filename))
            return "https://example.test/download", expires
        monkeypatch.setattr(song_zip.storage_client, "signed_download_url", sign)
        status, payload = await song_zip.download(w.sid, w.uid, export_id, w.orchestrator)
        assert status == 200 and payload == {
            "url": "https://example.test/download", "expires_at": expires.isoformat(),
            "file_name": "Practice - Sing All.zip"}
        assert signed == [(w.settings.storage_bucket, path, "Practice - Sing All.zip")]
        assert ref.get().to_dict()["downloads"] == 1
        assert (await song_zip.download(w.sid, w.uid, "no-export", w.orchestrator))[0] == 404

    asyncio.run(scenario())


def test_quote_and_post_routes_map_blocked_and_changed_quotes(workspace, monkeypatch):
    w = workspace
    app = main.app
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(orchestrator=w.orchestrator)))
    endpoints = {route.name: route.endpoint for route in app.routes if hasattr(route, "endpoint")}

    async def owner(_):
        return w.uid

    monkeypatch.setattr(main, "_get_user_id_or_401", owner)

    async def scenario():
        payload = main.SongZipRequest(manifest_hash="0" * 64, credits=0)
        blocked = await endpoints["start_song_zip"](w.sid, payload, req)
        assert blocked.status_code == 409 and json.loads(blocked.body)["code"] == "no_package"
        w.parent([w.take("Soprano", "P1")])
        quote = await endpoints["get_song_zip"](w.sid, req)
        changed = await endpoints["start_song_zip"](w.sid, payload, req)
        assert changed.status_code == 409
        assert json.loads(changed.body)["quote"] == quote
        not_found = await endpoints["get_song_zip"]("another-song", req)
        assert not_found.status_code == 404

    asyncio.run(scenario())



def test_quote_filters_out_changed_signatures_and_supports_part_index(workspace):
    w = workspace
    w.instruments()
    invalid = w.take("Old soprano", "P1")
    w.player["vocals"][0]["takeSignature"] = "original notes"
    w.state.score_summary["parts"] = [{"part_id": "P1", "take_signature": "edited notes"}]
    w.parent([invalid])
    fallback = w.take("Unnumbered bass", "P2")
    w.parent([fallback], mixes="all", part_ids=False)
    audio_track = w.jobs[fallback]["audioTrack"]
    audio_track.update(part_id=None, part_index=4, key="index:4:lyrics")
    w.player["vocals"].pop()
    songs.apply_take(w.player, fallback, w.jobs[fallback])

    async def scenario():
        quote = await w.quote()
        assert (await w.start(quote))[0] == 202
        record = await w.work(quote)
        assert quote["credits"] == 0
        assert all(mix["reused"] for mix in record["mixes"])
        assert json.loads(record["manifest"])["takes"] == [
            {"part_key": "index:4", "mode": "lyrics", "source_job_id": fallback}]
        with zipfile.ZipFile(record["zipPath"]) as archive:
            assert archive.read("Practice - Sing All/1 Solo vocals/Unnumbered bass (lyrics).wav") == (
                Path(w.jobs[fallback]["losslessOutputPath"]).read_bytes())
            assert all("Old soprano" not in name for name in archive.namelist())

    asyncio.run(scenario())
