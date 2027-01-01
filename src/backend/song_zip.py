"""Build an owner-scoped Song ZIP from the player's usable takes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import uniform
from time import sleep
from typing import Any

from google.api_core.exceptions import Aborted, AlreadyExists, FailedPrecondition, GoogleAPICallError
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import sing_all_package as package, songs, storage_client
from src.backend.credits import (
    ReservationItem, release_credits, reserve_credits_for_items, settle_mixes_reservation,
)
from src.backend.firebase_app import get_firestore_client
from src.backend.instrumental_midi_files import (
    INSTRUMENTAL_MIDI_STORAGE_PATH_KEYS, instrumental_midi_storage_prefix,
)
from src.backend.reverb import DRY, ReverbSetting, from_stored, of_player
from src.backend.reverb_audio import ROOM_UNAVAILABLE, RoomUnavailableError, require_room
from src.backend.sing_all import ACTIVE_JOB_STATUSES
from src.backend.sing_all_mix import (
    PlannedMix, Stem, TakeRef, TrackSound, midi_with_sounds, plan_mixes,
)
from src.backend.synthesis_pricing import MIX_CREDITS_PER_FILE

_STALE_AFTER = timedelta(minutes=10)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mix:
    plan: PlannedMix
    source_ids: tuple[str, ...]
    identity: str
    reusable_path: str | None


@dataclass(frozen=True)
class Build:
    manifest: str
    title: str
    readme: bytes
    takes: dict[str, package.PackageTake]
    midi: bytes | None
    score_sounds: list[TrackSound | None]
    sounds: list[TrackSound | None]
    mixes: list[Mix]
    recipe_job: dict
    score_version: int
    song_info: dict | None

    @property
    def hash(self) -> str:
        return _hash(self.manifest.encode())

    @property
    def mixes_to_make(self) -> int:
        return sum(mix.reusable_path is None for mix in self.mixes)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _export_ref(db, export_id: str):
    return db.collection("songZipExports").document(export_id)


def _mix_index(db, session_id: str):
    return db.collection("sessions").document(session_id).collection("zipMixes")


def _belongs(record: dict, session_id: str, uid: str) -> bool:
    return record.get("sessionId") == session_id and record.get("uid") == uid


def _under(path: Any, prefix: str, extension: str) -> bool:
    return (isinstance(path, str) and path.startswith(prefix)
            and path.endswith(extension) and ".." not in path.split("/"))


def _parent_jobs(db, session_id: str, uid: str) -> list[dict]:
    docs = (db.collection("singAllJobs").where(filter=FieldFilter("sessionId", "==", session_id))
            .where(filter=FieldFilter("uid", "==", uid)).stream())
    jobs = [{**doc.to_dict(), "jobId": doc.id} for doc in docs]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(jobs, key=lambda job: (
        job.get("endedAt") or job.get("createdAt") or oldest, job["jobId"]), reverse=True)


def _package_state(job: dict) -> str | None:
    return (job.get("package") or {}).get("state")


def _done_takes(job: dict):
    rows = {row.get("rowId"): row for row in job.get("rows") or []}
    for item in job.get("items") or []:
        if item.get("type") == "take" and item.get("status") == "done" and item.get("childJobId"):
            yield item, rows.get(item.get("rowId")) or {}


def _part_key(track: dict) -> str:
    return f"id:{track['partId']}" if track.get("partId") else f"index:{track.get('partIndex')}"


def _take_for_zip(track: dict, job: dict, parent_meta: package.PackageTake | None) -> package.PackageTake:
    mode = track.get("mode") or "lyrics"
    part_key = _part_key(track)
    verse = track.get("verseNumber")
    if parent_meta:
        return package.PackageTake(
            part_key, parent_meta.name, mode, parent_meta.voice, parent_meta.voice_name,
            parent_meta.verse, parent_meta.readme_name)
    return package.PackageTake(
        part_key, str(track.get("label") or part_key.replace(":", " ")), mode,
        str(job.get("voicebankId") or ""), str(job.get("voicebankName") or ""),
        str(verse) if verse is not None else "")


async def _current_midi(state, repeats: bool, orchestrator) -> bytes | None:
    if not package._has_instrument_parts(state.score_summary or {}):
        return None
    kind = "expanded" if repeats else "written"
    local_key = package._midi_key(repeats)
    if not state.files.get(local_key):
        return None
    settings = orchestrator._settings
    if settings.backend_use_storage:
        path = state.files.get(INSTRUMENTAL_MIDI_STORAGE_PATH_KEYS[kind])
        if not _under(path, instrumental_midi_storage_prefix(state.user_id, state.id), ".mid"):
            raise ValueError("missing_midi")
    job = {"uid": state.user_id, "sessionId": state.id, "choices": {"repeats": repeats}}
    with tempfile.TemporaryDirectory(prefix="song-zip-midi-") as scratch:
        path = await package._midi(job, {"files": state.files}, orchestrator, private_dir=Path(scratch))
        return await asyncio.to_thread(path.read_bytes)


def _mix_sources(plan: PlannedMix, manifest: dict) -> tuple[str, ...]:
    return tuple(take["source_job_id"] for take in manifest["takes"]
                 if take["mode"] == plan.mode
                 and (plan.kind == "full" or take["part_key"] == plan.part_id))


def _exports_dir(orchestrator, session_id: str, uid: str) -> str:
    if orchestrator._settings.backend_use_storage:
        return f"songZip/{uid}/{session_id}"
    return str(orchestrator._sessions.session_dir(session_id) / "songZip")


def _legacy_dir(orchestrator, job: dict) -> str:
    if orchestrator._settings.backend_use_storage:
        return f"singAll/{job['uid']}/{job['jobId']}"
    return str(orchestrator._sessions.session_dir(job["sessionId"]) / "singAll" / job["jobId"])


def _legacy_path(plan: PlannedMix, source_ids: tuple[str, ...], legacy: list[dict],
                 orchestrator) -> str | None:
    for job in legacy:
        inputs = [(item, str(row.get("partId") or item["rowId"]))
                  for item, row in _done_takes(job) if item["mode"] == plan.mode]
        legacy_part = None
        if plan.kind == "full":
            actual_ids = [item["childJobId"] for item, _ in inputs]
        else:
            # A legacy row can lack partId, in which case the old package used
            # rowId for its file metadata. The source job locates that row.
            legacy_part = next((part for item, part in inputs
                                if item["childJobId"] in source_ids), None)
            if not legacy_part:
                continue
            if plan.part_id.startswith("id:") and plan.part_id != f"id:{legacy_part}":
                continue
            actual_ids = [item["childJobId"] for item, part in inputs if part == legacy_part][:1]
        if sorted(actual_ids) != sorted(source_ids):
            continue
        kind = f"{plan.kind}_mix"
        for entry in job["package"].get("files") or []:
            part_matches = plan.kind == "full" or entry.get("partId") == legacy_part
            if (entry.get("kind") == kind and entry.get("mode") == plan.mode and part_matches):
                file_name = Path(entry["name"]).name
                return f"{_legacy_dir(orchestrator, job)}/mixes/{file_name}"
    return None


def _plan(db, state, orchestrator, manifest: dict, sources: dict[str, package.PackageTake],
          legacy: list[dict], score_sounds: list[TrackSound | None]) -> list[Mix]:
    takes = [TakeRef(take["part_key"], sources[take["source_job_id"]].name, take["mode"])
             for take in manifest["takes"]]
    planned = plan_mixes(takes, manifest["recipe"]["mixes"],
                         any(sound is not None for sound in manifest["sounds"]))
    origin = max((entry.get("origin", 0) for entry in manifest["takes"]), default=0)
    identities = []
    for plan in planned:
        ids = _mix_sources(plan, manifest)
        identity = _hash(_json({
            "v": 1, "kind": plan.kind, "mode": plan.mode, "part_key": plan.part_id,
            **({"origin": origin} if origin else {}),
            "source_job_ids": ids, "midi_sha256": manifest["midi_sha256"],
            "sounds": manifest["sounds"], "soundfont": manifest["soundfont"],
            "instruments_db": package._mix_level(plan.kind),
            # A dry mix has no such entry, so it keeps the identity it had before rooms.
            **({"reverb": manifest["reverb"]} if "reverb" in manifest else {}),
        }).encode())
        identities.append((plan, ids, identity))
    index = _mix_index(db, state.id)
    refs = [index.document(identity) for _, _, identity in identities]
    existing = {doc.id: doc.to_dict() for doc in db.get_all(refs)} if refs else {}
    base = _exports_dir(orchestrator, state.id, state.user_id)
    result = []
    for plan, ids, identity in identities:
        path = (existing.get(identity) or {}).get("path")
        if path != f"{base}/mixes/{identity}.mp3":
            # A Sing All package's own mixes are all dry, with the score's instruments.
            path = (None if origin or "reverb" in manifest or manifest["sounds"] != _stored_sounds(score_sounds)
                    else _legacy_path(plan, ids, legacy, orchestrator))
        result.append(Mix(plan, ids, identity, path))
    return result


def _source_metadata(parents: list[dict]) -> dict[str, package.PackageTake]:
    meta: dict[str, package.PackageTake] = {}
    for job in parents:
        for item, row in _done_takes(job):
            source_id = item["childJobId"]
            if source_id not in meta:
                meta[source_id] = package._package_take(item, row, (job.get("choices") or {}).get("verse", ""))
    return meta


def _source_tracks(tracks: list[tuple[dict, dict]], mode: str) -> dict[tuple[str, str], tuple[dict, dict]]:
    return {(track.get("mode") or "lyrics", _part_key(track)): (track, job)
            for track, job in tracks
            if mode == "both" or (track.get("mode") or "lyrics") == mode}


def _stored_sounds(sounds: list[TrackSound | None]) -> list[list[int] | None]:
    return [[sound.bank, sound.program] if sound else None for sound in sounds]


async def _build_inputs(db, state, repeats: bool, reverb: ReverbSetting, sounds: list[TrackSound | None],
                        source_tracks: dict, recipe_job: dict, parents: list[dict], orchestrator) -> Build:
    modes = {mode for mode, _ in source_tracks}
    recipe = {"mode": "both" if modes == {"lyrics", "solfege"} else next(iter(modes)),
              "mixes": "all"}
    midi = await _current_midi(state, repeats, orchestrator)
    score_sounds = package.track_sounds(state.score_summary or {}) if midi is not None else []
    if midi is None:
        sounds = []
    meta = _source_metadata(parents)
    legacy_order = {item["childJobId"]: i for i, (item, _) in enumerate(_done_takes(recipe_job))}
    entries = []
    sources = {}
    for (mode, part_key), (track, job) in sorted(source_tracks.items()):
        source_id = track["sourceJobId"]
        entries.append({"part_key": part_key, "mode": mode, "source_job_id": source_id,
                        **({"origin":track["scoreZeroSeconds"]} if track.get("scoreZeroSeconds") else {})})
        sources[source_id] = _take_for_zip(track, job, meta.get(source_id))
    sources = dict(sorted(sources.items(), key=lambda pair: legacy_order.get(pair[0], len(legacy_order))))
    readme = package._package_readme(state.title or songs.UNTITLED_SONG, state.song_info,
                                     recipe["mode"], repeats, list(sources.values()))
    title = package._safe_name(state.title or songs.UNTITLED_SONG)
    manifest = {
        "v": 1, "score_id": state.score_id, "repeats": repeats,
        "recipe": recipe,
        "takes": entries, "midi_sha256": _hash(midi) if midi is not None else None,
        "sounds": _stored_sounds(sounds),
        "soundfont": Path(orchestrator._settings.sing_all_soundfont_path).name,
        "readme_sha256": _hash(readme),
    }
    if reverb.active:
        manifest["reverb"] = reverb.stored()
    legacy = [job for job in parents if _package_state(job) == "done"
              and job.get("finalScoreVersion") == state.current_score_version
              and job.get("scoreId") == state.score_id
              and bool((job.get("choices") or {}).get("repeats")) == repeats]
    mixes = await asyncio.to_thread(_plan, db, state, orchestrator, manifest, sources, legacy, score_sounds)
    return Build(_json(manifest), title, readme, sources, midi, score_sounds, sounds, mixes,
                 recipe_job, state.current_score_version, state.song_info)


async def _prepare(session_id: str, uid: str, orchestrator) -> tuple[str | None, Build | None]:
    sessions = orchestrator._sessions
    state = await sessions.get_session(session_id, uid)
    if state.user_id != uid or state.song() is None:
        raise KeyError(session_id)
    db = get_firestore_client()
    parents = await asyncio.to_thread(_parent_jobs, db, session_id, uid)
    recipe_job = next((job for job in parents if _package_state(job) == "done"), None)
    if not recipe_job:
        return "no_package", None
    if any(job.get("status") in ACTIVE_JOB_STATUSES
           or _package_state(job) in {"mixing", "zipping"} for job in parents):
        return "sing_all_running", None
    player = await sessions.get_player(session_id, uid)
    jobs = await asyncio.to_thread(
        orchestrator._job_store.get_jobs,
        [track["sourceJobId"] for track in (player or {}).get("vocals") or []
         if track.get("sourceJobId")])
    eligible = list(songs.usable_vocals(
        player, score_id=state.score_id, score_summary=state.score_summary,
        jobs_by_id={key: job for key, job in jobs.items() if job.get("sessionId") == session_id
                    and job.get("userId") == uid}))
    source_tracks = _source_tracks(eligible, "both")
    if not source_tracks:
        return "no_takes", None
    # With rooms turned off the saved choice stays, and every mix is the dry one.
    reverb = of_player(player, state.score_id) if orchestrator._settings.reverb_enabled else DRY
    sounds = package.track_sounds(state.score_summary or {}, player.get("instruments"))
    return None, await _build_inputs(
        db, state, bool(player.get("repeats")), reverb, sounds, source_tracks, recipe_job, parents, orchestrator)


def _summary(blocked: str | None, export_id: str | None, build: Build | None,
             record: dict | None = None) -> dict:
    record = record or {}
    state = record.get("state") or ("blocked" if blocked else "quote")
    count = build.mixes_to_make if build else 0
    credits = count * MIX_CREDITS_PER_FILE
    if state == "building":
        count, credits = record["mixesToMake"], record["credits"]
    if state == "ready":
        count, credits = 0, 0
    return {"state": state, "blocked": blocked, "manifest_hash": build.hash if build else None,
            "mixes_to_make": count, "credits": credits, "export_id": export_id,
            "error": record.get("error")}


def _sweep(db, ref, session_id: str, uid: str) -> dict | None:
    record = ref.get().to_dict()
    if not record or not _belongs(record, session_id, uid):
        return None
    stale_before = _now() - _STALE_AFTER
    if record.get("state") == "building" and record["updatedAt"] < stale_before:
        _finish(db, ref, record, {"state": "failed", "error": "stale"}, stale_before=stale_before)
        record = ref.get().to_dict()
    return record if record and _belongs(record, session_id, uid) else None


def is_building(session_id: str, uid: str) -> bool:
    """True while one of the Song's ZIPs is being made. A build that died doesn't count."""
    query = (get_firestore_client().collection("songZipExports")
             .where(filter=FieldFilter("sessionId", "==", session_id))
             .where(filter=FieldFilter("state", "==", "building")))
    stale_before = _now() - _STALE_AFTER
    return any(_belongs(record, session_id, uid) and record["updatedAt"] >= stale_before
               for record in (doc.to_dict() for doc in query.stream()))


async def _quote_with_build(session_id: str, uid: str, orchestrator) -> tuple[dict, Build | None, dict | None]:
    blocked, build = await _prepare(session_id, uid, orchestrator)
    if not build:
        return _summary(blocked, None, None), None, None
    db = get_firestore_client()
    export_id = f"{session_id}-{build.hash[:32]}"
    record = await asyncio.to_thread(_sweep, db, _export_ref(db, export_id), session_id, uid)
    return _summary(None, export_id, build, record), build, record


async def quote(session_id: str, uid: str, orchestrator) -> dict:
    summary, _, _ = await _quote_with_build(session_id, uid, orchestrator)
    return summary


def _retry_credit_transaction(run):
    # The credit primitives return infra_error after Firestore exhausts its
    # transaction retries. Back off independently so competing requests do
    # not immediately repeat the same lock contention. The guard controls
    # every attempt, including retries after an unknown commit outcome.
    for maximum in (0.2, 0.4, 0.8):
        result = run()
        if result.status != "infra_error":
            return result
        sleep(uniform(maximum / 4, maximum))
    return run()


def _same_export(record: dict, expected: dict) -> bool:
    return (_belongs(record, expected["sessionId"], expected["uid"])
            and record.get("manifestHash") == expected["manifestHash"])


@dataclass(frozen=True)
class _StartExport:
    ref: Any
    record: dict

    def can_start(self, current: dict) -> bool:
        if current and not _same_export(current, self.record):
            return False
        return (current.get("state", "quote") in {"quote", "failed"}
                and current.get("attempt", 0) + 1 == self.record["attempt"])

    def read(self, transaction) -> str | None:
        current = self.ref.get(transaction=transaction).to_dict() or {}
        return None if self.can_start(current) else "export_busy"

    def write(self, transaction) -> None:
        transaction.set(self.ref, self.record)


def _start_free_export(db, guard: _StartExport) -> bool:
    @firestore.transactional
    def write(txn, update_time):
        if update_time is None:
            txn.create(guard.ref, guard.record)
        else:
            txn.update(guard.ref, guard.record, db.write_option(last_update_time=update_time))

    # Apply the same guard with a version precondition to avoid a read-lock
    # upgrade when there is no accounting transaction to participate in.
    for _ in range(5):
        snapshot = guard.ref.get()
        if not guard.can_start(snapshot.to_dict() or {}):
            return False
        try:
            write(db.transaction(), snapshot.update_time)
        except (AlreadyExists, FailedPrecondition):
            continue
        except ValueError as exc:
            if isinstance(exc.__cause__, Aborted):
                continue
            raise
        return True
    raise RuntimeError("Could not start Song ZIP export after concurrent writes.")


def _start_record(db, ref, export_id: str, record: dict, old: dict | None) -> tuple[dict, bool, str | None]:
    attempt = (old or {}).get("attempt", 0) + 1
    amount = record["credits"]
    reservation_id = f"song-zip-{export_id}-{attempt}" if amount else None
    current = {**record, "attempt": attempt, "downloads": (old or {}).get("downloads", 0),
               "reservationId": reservation_id}
    guard = _StartExport(ref, current)
    reserve_failed = False
    if reservation_id is None:
        if _start_free_export(db, guard):
            return current, True, None
    else:
        item = ReservationItem(reservation_id, amount, ("mixes",), job_kind="song_zip")
        result = _retry_credit_transaction(lambda: reserve_credits_for_items(
            record["uid"], [item], guard=guard, session_id=record["sessionId"]))
        if result.status == "reserved":
            return current, True, None
        if result.status not in {"refused", "infra_error"}:
            code = "not_enough_credits" if result.status == "insufficient_balance" else result.status
            return {}, False, code
        reserve_failed = result.status == "infra_error"

    # An exhausted accounting transaction can also race a successful commit.
    # Report the infrastructure error only if there is no winning attempt.
    latest = ref.get().to_dict()
    if not latest or not _same_export(latest, current) or (reserve_failed and guard.can_start(latest)):
        return {}, False, "infra_error"
    return latest, False, None


def _legacy_archive_matches(path: str, build: Build, orchestrator) -> bool:
    # Older records kept the title and choices but did not keep the Song info
    # they packaged. Read only the ZIP directory and README to prove equality.
    root = f"{build.title} - Sing All"
    settings = orchestrator._settings
    try:
        stream = (storage_client.get_bucket(settings.storage_bucket).blob(path).open("rb", chunk_size=65536)
                  if settings.backend_use_storage else Path(path).open("rb"))
        with stream, zipfile.ZipFile(stream) as archive:
            entry = archive.getinfo(f"{root}/README.txt")
            return entry.file_size == len(build.readme) and archive.read(entry) == build.readme
    except (KeyError, OSError, zipfile.BadZipFile, GoogleAPICallError):
        return False


def _shortcut(build: Build, orchestrator) -> tuple[str, list[dict]] | None:
    recipe = build.recipe_job
    choices = recipe["choices"]
    parent_ids = [item["childJobId"] for item, _ in _done_takes(recipe)]
    if sorted(parent_ids) != sorted(build.takes) or build.mixes_to_make:
        return None
    manifest = json.loads(build.manifest)
    if ("reverb" in manifest
            or build.sounds != build.score_sounds
            or bool(choices.get("repeats")) != manifest["repeats"]
            or recipe.get("scoreId") != manifest["score_id"]
            or recipe.get("finalScoreVersion") != build.score_version):
        return None
    path = recipe["package"].get("zipPath")
    if not _under(path, _legacy_dir(orchestrator, recipe) + "/", ".zip"):
        return None
    legacy_title = recipe.get("title") or package._safe_name(None)
    if (Path(path).name != f"{build.title} - Sing All.zip"
            or package._safe_name(legacy_title) != build.title):
        return None
    legacy_takes = [package._package_take(item, row, choices.get("verse", ""))
                    for item, row in _done_takes(recipe)]
    candidate = package._package_readme(
        legacy_title, build.song_info, manifest["recipe"]["mode"], manifest["repeats"], legacy_takes)
    if candidate != build.readme:
        return None
    mixes = []
    for mix in build.mixes:
        stored = _legacy_path(mix.plan, mix.source_ids, [recipe], orchestrator)
        if stored is None:
            return None
        mixes.append({"fileName": mix.plan.file_name, "identityHash": mix.identity,
                      "path": stored, "reused": True})
    return (path, mixes) if _legacy_archive_matches(path, build, orchestrator) else None


async def start_or_join(session_id: str, uid: str, manifest_hash: str, credits: int,
                        orchestrator) -> tuple[int, dict]:
    current, build, old = await _quote_with_build(session_id, uid, orchestrator)
    if not build:
        return 409, current
    if manifest_hash != current["manifest_hash"] or credits != current["credits"]:
        return 409, current
    if current["state"] in {"ready", "building"}:
        return 200, current
    if build.mixes_to_make:
        try:
            await asyncio.to_thread(require_room, _frozen_reverb(json.loads(build.manifest)))
        except RoomUnavailableError:
            return 409, {"code": ROOM_UNAVAILABLE}
    db = get_firestore_client()
    export_id = current["export_id"]
    ref = _export_ref(db, export_id)
    shortcut = await asyncio.to_thread(_shortcut, build, orchestrator)
    legacy_path, legacy_mixes = shortcut if shortcut else (None, [])
    now = _now()
    record, started, error = await asyncio.to_thread(_start_record, db, ref, export_id, {
        "uid": uid, "sessionId": session_id, "manifestHash": build.hash, "manifest": build.manifest,
        "state": "ready" if legacy_path else "building",
        "credits": current["credits"], "mixesToMake": current["mixes_to_make"],
        "zipPath": legacy_path, "files": build.recipe_job["package"].get("files") if legacy_path else [],
        "mixes": legacy_mixes, "error": None, "startedAt": now, "updatedAt": now,
        "legacySourceJobId": build.recipe_job["jobId"] if legacy_path else None,
    }, old)
    if error:
        return 409, {"code": error}
    if not started or legacy_path:
        return 200, _summary(None, export_id, build, record)
    try:
        await start_song_zip(export_id, orchestrator._settings)
    except Exception:
        await asyncio.to_thread(_finish, db, ref, record, {"state": "failed", "error": "dispatch_failed"})
        after = await asyncio.to_thread(lambda: ref.get().to_dict())
        return 202, _summary(None, export_id, build, after)
    return 202, _summary(None, export_id, build, record)


@dataclass(frozen=True)
class _FinishExport:
    ref: Any
    attempt: dict
    fields: dict
    indexes: list[tuple[Any, dict]] | None
    stale_before: datetime | None

    def read(self, transaction) -> str | None:
        current = self.ref.get(transaction=transaction).to_dict() or {}
        if (current.get("state") != "building"
                or not _same_export(current, self.attempt)
                or current.get("attempt") != self.attempt["attempt"]
                or current.get("reservationId") != self.attempt.get("reservationId")):
            return "export_superseded"
        if self.stale_before is not None and current["updatedAt"] >= self.stale_before:
            return "export_active"
        return None

    def write(self, transaction) -> None:
        for target, index in self.indexes or []:
            transaction.set(target, index)
        transaction.update(self.ref, {**self.fields, "updatedAt": _now()})


def _finish(db, ref, attempt: dict, fields: dict, indexes: list[tuple[Any, dict]] | None = None,
            *, stale_before: datetime | None = None) -> None:
    guard = _FinishExport(ref, attempt, fields, indexes, stale_before)
    reservation_id = attempt.get("reservationId")
    if reservation_id:
        if fields["state"] == "ready":
            actual_credits = len(indexes or []) * MIX_CREDITS_PER_FILE
            result = _retry_credit_transaction(lambda: settle_mixes_reservation(
                attempt["uid"], reservation_id, actual_credits, guard=guard))
            if result.status not in {"settled", "refused"}:
                _LOGGER.warning("Song ZIP settlement did not publish the export (%s).", result.status)
        else:
            result = _retry_credit_transaction(lambda: release_credits(
                attempt["uid"], reservation_id, guard=guard))
            if result.status not in {"released", "refused"}:
                _LOGGER.warning("Song ZIP reservation could not be released (%s).", result.status)
        return

    @firestore.transactional
    def finish(txn):
        if guard.read(txn) is None:
            guard.write(txn)

    finish(db.transaction())


async def _read_mix(path: str, settings) -> bytes:
    if settings.backend_use_storage:
        return await asyncio.to_thread(storage_client.download_bytes, settings.storage_bucket, path)
    return await asyncio.to_thread(Path(path).read_bytes)


async def _upload(path: Path, key: str, content_type: str, settings) -> None:
    if settings.backend_use_storage:
        await asyncio.to_thread(storage_client.upload_file, settings.storage_bucket, path, key, content_type)
    else:
        def copy():
            target = Path(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
            try:
                shutil.copyfile(path, temporary)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)

        await asyncio.to_thread(copy)


def _frozen_reverb(manifest: dict) -> ReverbSetting:
    """The room the user confirmed with the quote, whatever the player says by now."""
    return from_stored(manifest["reverb"]) if "reverb" in manifest else DRY


def _frozen_sounds(manifest: dict) -> list[TrackSound | None]:
    """The instruments the user confirmed with the quote, whatever the player says by now."""
    return [TrackSound(*sound) if sound else None for sound in manifest["sounds"]]


async def _worker_inputs(db, record: dict, orchestrator) -> tuple[Build, dict]:
    uid, sid = record["uid"], record["sessionId"]
    manifest = json.loads(record["manifest"])
    ids = [take["source_job_id"] for take in manifest["takes"]]
    if not ids:
        raise ValueError("no_takes")
    jobs = await asyncio.to_thread(orchestrator._job_store.get_jobs, ids)
    tracks = {}
    for take in manifest["takes"]:
        source_id = take["source_job_id"]
        job = jobs.get(source_id)
        if not job or job.get("sessionId") != sid or job.get("userId") != uid:
            raise ValueError("missing_wav")
        if job.get("status") != "completed" or not songs.is_take_job(job):
            raise ValueError("missing_wav")
        track = songs.take_entry(source_id, job)
        if take["part_key"] != _part_key(track) or take["mode"] != track["mode"]:
            raise ValueError("missing_wav")
        tracks[take["mode"], take["part_key"]] = track, job
    state = await orchestrator._sessions.get_session(sid, uid)
    if state.user_id != uid or not state.song():
        raise ValueError("song_not_found")
    parents = await asyncio.to_thread(_parent_jobs, db, sid, uid)
    recipe_job = next((job for job in parents if _package_state(job) == "done"), None)
    if not recipe_job:
        raise ValueError("no_package")
    build = await _build_inputs(db, state, manifest["repeats"], _frozen_reverb(manifest),
                                _frozen_sounds(manifest), tracks, recipe_job, parents, orchestrator)
    if build.hash != record["manifestHash"] or build.mixes_to_make > record["mixesToMake"]:
        raise ValueError("quote_changed")
    return build, jobs


def _touch(db, ref, attempt: dict) -> bool:
    """Record progress only while the worker still owns this export attempt."""
    @firestore.transactional
    def touch(txn):
        current = ref.get(transaction=txn).to_dict() or {}
        if (current.get("state") != "building"
                or not _same_export(current, attempt)
                or current.get("attempt") != attempt["attempt"]
                or current.get("reservationId") != attempt.get("reservationId")):
            return False
        txn.update(ref, {"updatedAt": _now()})
        return True

    return touch(db.transaction())


async def run_song_zip(export_id: str, orchestrator) -> None:
    db = get_firestore_client()
    ref = _export_ref(db, export_id)
    record = await asyncio.to_thread(lambda: ref.get().to_dict())
    if not record or record.get("state") != "building":
        return

    async def heartbeat() -> bool:
        if await asyncio.to_thread(_touch, db, ref, record):
            return True
        _LOGGER.warning("Song ZIP build superseded; stopping.")
        return False

    settings = orchestrator._settings
    indexes = []
    outputs = []
    try:
        build, jobs = await _worker_inputs(db, record, orchestrator)
        reverb = _frozen_reverb(json.loads(build.manifest))
        uid, sid = record["uid"], record["sessionId"]
        base = _exports_dir(orchestrator, sid, uid)
        with tempfile.TemporaryDirectory(prefix="song-zip-") as temporary:
            directory = Path(temporary)
            archive_takes = []
            origin = max((package.score_origin(j) for j in jobs.values()), default=0)
            needs_audio = {source_id for mix in build.mixes if mix.reusable_path is None
                           for source_id in mix.source_ids}
            vocals = {}
            for source_id, take in build.takes.items():
                child = {**jobs[source_id], "jobId": source_id}
                local, wav = await package._take_wav(child, record, orchestrator, directory)
                delay = origin - package.score_origin(child)
                archive_takes.append((take, await asyncio.to_thread(package.aligned_wav, wav, delay)))
                if source_id in needs_audio:
                    vocals[source_id] = await asyncio.to_thread(package._read_wav, local)
                if not await heartbeat():
                    return
            midi_path = None
            accompaniment = {}
            if build.midi is not None:
                midi_path = directory / "instruments.mid"
                midi = await asyncio.to_thread(midi_with_sounds, build.midi, build.score_sounds, build.sounds)
                await asyncio.to_thread(midi_path.write_bytes, midi)
            mix_files = []
            for mix in build.mixes:
                path = directory / f"{mix.identity}.mp3"
                if mix.reusable_path:
                    await asyncio.to_thread(path.write_bytes, await _read_mix(mix.reusable_path, settings))
                else:
                    rate = vocals[mix.source_ids[0]][1]
                    if rate not in accompaniment:
                        accompaniment[rate] = None
                        if midi_path and any(sound is not None for sound in build.sounds):
                            accompaniment[rate] = await asyncio.to_thread(
                                package.render_instruments, midi_path,
                                Path(settings.sing_all_soundfont_path), rate, build.sounds)
                            if not await heartbeat():
                                return
                    selected = []
                    for source_id in mix.source_ids:
                        audio, source_rate = vocals[source_id]
                        data = await asyncio.to_thread(package._resample, audio, source_rate, rate)
                        data = package.align_audio(data, rate, origin - package.score_origin(jobs[source_id]))
                        selected.append(Stem(build.takes[source_id].name, data))
                    instruments = accompaniment[rate]
                    if instruments is not None:
                        instruments = package.align_audio(instruments, rate, origin)
                    await package._write_mix(mix.plan, selected, instruments, rate, path, reverb)
                if not await heartbeat():
                    return
                mix_files.append((mix.plan, path))
                published = mix.reusable_path or f"{base}/mixes/{mix.identity}.mp3"
                if not mix.reusable_path:
                    await _upload(path, published, "audio/mpeg", settings)
                    target = _mix_index(db, sid).document(mix.identity)
                    indexes.append((target, {"path": published, "createdAt": _now(), "exportId": export_id}))
                outputs.append({"fileName": mix.plan.file_name, "identityHash": mix.identity,
                                "path": published, "reused": bool(mix.reusable_path)})
            zip_path = directory / "package.zip"
            files = await asyncio.to_thread(
                package._write_archive, zip_path, build.title, build.readme + package.timing_note(origin), archive_takes, mix_files, midi_path)
            if not await heartbeat():
                return
            zip_key = f"{base}/{export_id}/{build.title} - Sing All.zip"
            await _upload(zip_path, zip_key, "application/zip", settings)
        await asyncio.to_thread(_finish, db, ref, record,
                                {"state": "ready", "zipPath": zip_key, "files": files, "mixes": outputs},
                                indexes)
    except Exception as exc:
        known_errors = {"missing_wav", "missing_midi", "song_not_found", "no_package", "quote_changed",
                        ROOM_UNAVAILABLE}
        error = str(exc) if isinstance(exc, ValueError) and str(exc) in known_errors else "build_failed"
        _LOGGER.warning("Song ZIP build failed (%s, %s).", error, type(exc).__name__)
        await asyncio.to_thread(_finish, db, ref, record, {"state": "failed", "error": error})


async def start_song_zip(export_id: str, settings) -> None:
    await package._start_package(settings, "SONG_ZIP_EXPORT_ID", export_id, run_song_zip)


async def download(session_id: str, uid: str, export_id: str, orchestrator) -> tuple[int, dict]:
    sessions = orchestrator._sessions
    await sessions.get_song_row(session_id, uid)
    ref = _export_ref(get_firestore_client(), export_id)
    record = await asyncio.to_thread(lambda: ref.get().to_dict())
    if not record or not _belongs(record, session_id, uid):
        return 404, {"code": "export_not_found"}
    path = record.get("zipPath")
    legacy_id = record.get("legacySourceJobId")
    valid_path = _under(path, f"songZip/{uid}/{session_id}/", ".zip")
    if legacy_id and "/" not in legacy_id:
        valid_path = valid_path or _under(path, f"singAll/{uid}/{legacy_id}/", ".zip")
    settings = orchestrator._settings
    if record.get("state") != "ready" or not settings.backend_use_storage or not valid_path:
        return 409, {"code": "zip_unavailable"}
    file_name = Path(path).name
    url, expires = await asyncio.to_thread(
        storage_client.signed_download_url, settings.storage_bucket, path, file_name)
    try:
        await asyncio.to_thread(ref.update, {"downloads": firestore.Increment(1)})
    except GoogleAPICallError:
        _LOGGER.warning("Could not count Song ZIP download.")
    return 200, {"url": url, "file_name": file_name, "expires_at": expires.isoformat()}
