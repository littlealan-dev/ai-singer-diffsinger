from __future__ import annotations

"""Session storage for scores, history, and audio outputs."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar
import asyncio
import json
import shutil
import uuid
import weakref
import copy
import hashlib
import secrets

from firebase_admin import firestore

from src.backend import reverb, songs
from src.backend.firebase_app import get_firestore_client
from src.backend.reverb import ReverbChange, ReverbSetting
from src.backend.score_thumbnail import stored_version as stored_thumbnail_version
from src.backend.storage_client import download_bytes, upload_bytes

_T = TypeVar("_T")

_UNCHANGED = object()


class SongBusyError(RuntimeError):
    """Work started in the Song while its new score was being read."""


class SessionMusicXmlUnavailableError(RuntimeError):
    """Raised when a session's active MusicXML cannot be recovered."""

    code = "session_score_unavailable"
    user_message = (
        "The active score could not be restored. Please re-upload the MusicXML file and try again."
    )


def _default_solfege_settings() -> Dict[str, Any]:
    return {"system": "movable_do", "mode": "major", "revision": 1}

def _utcnow() -> datetime:
    """Return current UTC time."""
    return datetime.now(timezone.utc)


def _new_history_entry(role: str, content: str, *, sing_all_job_id: str | None = None) -> Dict[str, str]:
    # Distinct turns must remain distinct under Firestore ArrayUnion equality.
    entry = {
        "id": uuid.uuid4().hex,
        "role": role,
        "content": content,
        "timestamp": _utcnow().isoformat(),
    }
    if sing_all_job_id:
        entry["singAllJobId"] = sing_all_job_id
    return entry


@dataclass
class SessionState:
    """In-memory representation of a user session."""
    id: str
    user_id: Optional[str]
    created_at: datetime
    last_active_at: datetime
    history: List[Dict[str, str]] = field(default_factory=list)
    files: Dict[str, str] = field(default_factory=dict)
    original_score: Optional[Dict[str, Any]] = None
    original_score_path: Optional[str] = None
    preprocess_plan_history: List[Dict[str, Any]] = field(default_factory=list)
    preprocess_attempt_history: List[Dict[str, Any]] = field(default_factory=list)
    last_preprocess_plan: Optional[Dict[str, Any]] = None
    current_score: Optional[Dict[str, Any]] = None
    current_score_path: Optional[str] = None
    current_score_version: int = 0
    score_context_updated: bool = False
    score_summary: Optional[Dict[str, Any]] = None
    solfege_settings: Dict[str, Any] = field(default_factory=_default_solfege_settings)
    current_audio: Optional[Dict[str, Any]] = None
    score_id: Optional[str] = None
    current_job_id: Optional[str] = None
    job_history_schema_version: int = 2
    # A session becomes a Song at its first score upload.
    title: Optional[str] = None
    title_edited: bool = False
    song_info: Optional[Dict[str, Any]] = None
    song_created_at: Optional[datetime] = None
    song_listed: bool = False
    deleted_at: Optional[datetime] = None
    share_token: Optional[str] = None
    # The memory store's player record; Firestore keeps it in a subcollection.
    player: Optional[Dict[str, Any]] = None
    active_pdf_import_id: Optional[str] = None

    def song(self) -> Optional[Dict[str, Any]]:
        """The Song's identity, or None before the first upload."""
        if self.song_created_at is None:
            return None
        return {
            "id": self.id,
            "title": self.title or songs.UNTITLED_SONG,
            "title_edited": bool(self.title_edited),
            "created_at": songs.iso_time(self.song_created_at),
            "last_active_at": songs.iso_time(self.last_active_at),
        }

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of session state."""
        return {
            "id": self.id,
            "score_id": self.score_id,
            "current_job_id": self.current_job_id,
            "job_history_schema_version": self.job_history_schema_version,
            "user_id": self.user_id,
            "created_at": self.created_at.isoformat(),
            "last_active_at": self.last_active_at.isoformat(),
            "history": list(self.history),
            "files": dict(self.files),
            "original_score": dict(self.original_score) if self.original_score else None,
            "preprocess_plan_history": list(self.preprocess_plan_history),
            "preprocess_attempt_history": list(self.preprocess_attempt_history),
            "last_preprocess_plan": (
                dict(self.last_preprocess_plan)
                if self.last_preprocess_plan
                else None
            ),
            "current_score": self._score_snapshot(),
            "score_context_updated": self.score_context_updated,
            "score_summary": dict(self.score_summary) if self.score_summary else None,
            "solfege_settings": dict(self.solfege_settings),
            "current_audio": dict(self.current_audio) if self.current_audio else None,
            "song": self.song(),
            "song_info": songs.stored_song_info(self.song_info),
        }

    def _score_snapshot(self) -> Optional[Dict[str, Any]]:
        """Return score payload with version metadata."""
        if self.current_score is None:
            return None
        return {"score": self.current_score, "version": self.current_score_version}


class WorkspacePersistence:
    """Shared score and current-job persistence helpers."""

    async def score_with_snapshot_musicxml(self, session_id: str, snapshot: dict) -> dict:
        """Return a copy of the snapshot's score with its own version's local MusicXML path."""
        score = (snapshot.get("current_score") or {}).get("score")
        if not isinstance(score, dict):
            raise SessionMusicXmlUnavailableError(SessionMusicXmlUnavailableError.user_message)
        path = await asyncio.to_thread(
            _ensure_active_musicxml_path,
            project_root=self._project_root,
            session_dir=self.session_dir(session_id),
            files=dict(snapshot.get("files") or {}),
            backend_use_storage=self._backend_use_storage,
            storage_bucket=self._storage_bucket,
        )
        return {**score, "source_musicxml_path": str(path)}

    async def create_current_job(self, session_id: str, job_store, **fields) -> None:
        fields["session_id"] = session_id
        def create(data):
            return {"currentJobId": fields["job_id"]}, ("create", job_store, fields)
        await self._change_workspace(session_id, create)

    def _stage_score(self, session_id, user_id, score_id, version, score):
        directory = self.session_dir(session_id) / "scores" / str(score_id) / "versions" / str(version)
        directory.mkdir(parents=True, exist_ok=True)
        json_path = directory / "score.json"
        json_path.write_bytes(_serialize_score(score))
        source = score.get("source_musicxml_path")
        source_path = Path(source) if isinstance(source, str) else None
        if source_path and not source_path.is_absolute():
            source_path = self._project_root / source_path
        if source_path and source_path.is_file():
            xml_path = directory / "input.xml"
            shutil.copyfile(source_path, xml_path)
        else:
            if score_id:
                raise SessionMusicXmlUnavailableError("The score version has no recoverable MusicXML artifact.")
            xml_path = None
        storage_path = None
        if self._backend_use_storage:
            storage_path = _current_score_storage_path(user_id, session_id, version, score_id)
            _store_score_to_storage(self._storage_bucket, storage_path, score)
            if xml_path:
                upload_bytes(self._storage_bucket, xml_path.read_bytes(),
                             storage_path.rsplit("/", 1)[0] + "/input.xml", "application/xml")
        return storage_path

    async def commit_uploaded_score(self, session_id, *, busy=None, also=None, **fields):
        """Make a file the Song's score.

        `busy(transaction)` says whether work runs in the Song; it is asked in the write itself.
        `also(song, transaction)` returns what else to write with it (Firestore only).
        """
        change = await self.stage_uploaded_score(session_id, replaces_import=bool(also), **fields)
        await self._change_workspace(session_id, change, busy=busy, also=also)
        return 1

    async def stage_uploaded_score(self, session_id, *, score_id, score, summary, files,
                                   file_name=None, score_info=None, producer=None, replaces=None,
                                   replaces_import=False):
        """Store a score's files. The change it returns makes them the Song's score; until then nobody sees them.

        `replaces` is the score a PDF import was started on: {"scoreId", "version"}.
        `replaces_import`: the write that uses the change also ends the Song's open import.
        """
        snapshot = await self.get_snapshot(session_id, None)
        path = await asyncio.to_thread(
            self._stage_score, session_id, snapshot["user_id"], score_id, 1, score
        )
        def commit(data):
            song = songs.song_fields_at_upload(data, summary, file_name, self._now_value(),
                                               score_info=score_info, producer=producer)
            imported = files.get("pdf_import_id")
            if imported and data.get("activePdfImportId") != imported:
                raise ValueError("PDF import was replaced before commit")
            if replaces and (data.get("scoreId"), data.get("currentScoreVersion")) != (
                    replaces["scoreId"], replaces["version"]):
                raise ValueError("The Song's score changed before commit")
            if not imported and not replaces_import and data.get("activePdfImportId"):
                raise SongBusyError(session_id)
            player = {**songs.empty_player(snapshot["user_id"], score_id),
                      "reverb": reverb.DEFAULT_REVERB.stored()}
            return {
                **song,
                "jobHistorySchemaVersion": 2,
                "scoreId": score_id, "currentScoreVersion": 1,
                "currentScore": copy.deepcopy(score), "currentScorePath": path,
                "originalScore": copy.deepcopy(score), "originalScorePath": path,
                "scoreSummary": summary, "files": files, "currentAudio": None,
                "currentJobId": None, "scoreContextUpdated": True,
                "preprocessPlanHistory": [], "preprocessAttemptHistory": [],
                "lastPreprocessPlan": None, "lastSuccessfulPreprocessPlan": None,
                "solfegeSettings": _default_solfege_settings(),
            }, ("player", player)
        return commit

    async def _save_score(self, session_id, score, *, summary=_UNCHANGED,
                          baseline=False, solfege_settings=None):
        snapshot = await self.get_snapshot(session_id, None)
        score_id = snapshot.get("score_id")
        previous = (snapshot.get("current_score") or {}).get("version", 0)
        version = previous + 1
        source = score.get("source_musicxml_path")
        source_path = Path(source) if isinstance(source, str) else None
        if source_path and not source_path.is_absolute():
            source_path = self._project_root / source_path
        if score_id and (source_path is None or not source_path.is_file()):
            previous_score = (snapshot.get("current_score") or {}).get("score") or {}
            if source and source != previous_score.get("source_musicxml_path"):
                raise SessionMusicXmlUnavailableError("The transformed MusicXML artifact is missing.")
            score = copy.deepcopy(score)
            score["source_musicxml_path"] = str(await self.ensure_active_musicxml(session_id, None))
        path = await asyncio.to_thread(
            self._stage_score, session_id, snapshot["user_id"], score_id, version, score
        )
        files = dict(snapshot.get("files") or {})
        xml_path = self.session_dir(session_id) / "scores" / str(score_id) / "versions" / str(version) / "input.xml"
        if xml_path.is_file():
            files["musicxml_path"] = self._relative_path(xml_path)
            if path:
                files["active_musicxml_storage_path"] = path.rsplit("/", 1)[0] + "/input.xml"
        def publish(data):
            updates = {"currentScore": copy.deepcopy(score), "currentScorePath": path,
                       "currentScoreVersion": version, "files": files}
            if summary is not _UNCHANGED:
                updates["scoreSummary"] = copy.deepcopy(summary)
            if baseline:
                updates.update(originalScore=copy.deepcopy(score), originalScorePath=path)
            if solfege_settings is not None:
                updates["solfegeSettings"] = {
                    "system": solfege_settings["system"], "mode": solfege_settings["mode"],
                    "revision": int((data.get("solfegeSettings") or {}).get("revision") or 1) + 1,
                }
            return updates, None
        await self._change_workspace(session_id, publish)
        return version


_WORKSPACE_FIELDS = {
    "jobHistorySchemaVersion": "job_history_schema_version",
    "scoreId": "score_id", "currentJobId": "current_job_id",
    "currentScoreVersion": "current_score_version", "currentScore": "current_score",
    "currentScorePath": "current_score_path", "originalScore": "original_score",
    "originalScorePath": "original_score_path", "scoreSummary": "score_summary",
    "files": "files", "currentAudio": "current_audio", "scoreContextUpdated": "score_context_updated",
    "preprocessPlanHistory": "preprocess_plan_history", "preprocessAttemptHistory": "preprocess_attempt_history",
    "lastPreprocessPlan": "last_preprocess_plan", "solfegeSettings": "solfege_settings",
    "title": "title", "titleEdited": "title_edited", "songInfo": "song_info",
    "songCreatedAt": "song_created_at",
    "songListed": "song_listed", "deletedAt": "deleted_at",
}


class SessionStore(WorkspacePersistence):
    """Filesystem-backed in-memory session store."""
    def __init__(
        self,
        project_root: Path,
        sessions_dir: Path,
        ttl_seconds: int,
        max_sessions: int,
        *,
        backend_use_storage: bool = False,
        storage_bucket: str = "",
    ) -> None:
        """Initialize the store with TTL and storage paths."""
        self._project_root = project_root
        self._sessions_dir = sessions_dir
        self._ttl = timedelta(seconds=ttl_seconds)
        self._max_sessions = max_sessions
        self._backend_use_storage = backend_use_storage
        self._storage_bucket = storage_bucket
        self._sessions: Dict[str, SessionState] = {}
        self._lock = asyncio.Lock()
        self._shares: Dict[str, Dict[str, Any]] = {}

    async def _change_workspace(self, session_id, change, busy=None, also=None):
        async with self._lock:
            state = self._sessions[session_id]
            data = {key: copy.deepcopy(getattr(state, attr)) for key, attr in _WORKSPACE_FIELDS.items()}
            updates, job = change(data)
            if job and job[0] == "create":
                job[1].create_job(**job[2])
            if job and job[0] == "player":
                state.player = self._stamped_player(job[1])
            for key, value in updates.items():
                if key in _WORKSPACE_FIELDS:
                    setattr(state, _WORKSPACE_FIELDS[key], value)
            state.last_active_at = _utcnow()

    def session_dir(self, session_id: str) -> Path:
        """Return the session directory for a session ID."""
        return (self._sessions_dir / session_id).resolve()

    def progress_path(self, session_id: str) -> Path:
        """Return the progress.json path for a session."""
        return self.session_dir(session_id) / "progress.json"

    def _relative_path(self, path: Path) -> str:
        """Return a project-relative path string."""
        return str(path.relative_to(self._project_root))

    async def create_session(self, user_id: Optional[str]) -> SessionState:
        """Create and persist a new session record."""
        async with self._lock:
            self._evict_expired_locked()
            self._evict_overflow_locked()
            session_id = uuid.uuid4().hex
            now = _utcnow()
            state = SessionState(
                id=session_id,
                user_id=user_id,
                created_at=now,
                last_active_at=now,
            )
            self._sessions[session_id] = state
            session_dir = self.session_dir(session_id)
            session_dir.mkdir(parents=True, exist_ok=True)
            return state

    async def get_session(self, session_id: str, user_id: Optional[str]) -> SessionState:
        """Fetch a session, enforcing ownership and TTL."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None or state.deleted_at is not None:
                raise KeyError(session_id)
            if user_id and state.user_id and state.user_id != user_id:
                raise PermissionError(session_id)
            if self._is_expired(state):
                self._remove_session_locked(session_id)
                raise KeyError(session_id)
            state.last_active_at = _utcnow()
            return state

    async def get_snapshot(self, session_id: str, user_id: Optional[str]) -> Dict[str, Any]:
        """Return a snapshot of a session for API responses."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None or state.deleted_at is not None:
                raise KeyError(session_id)
            if user_id and state.user_id and state.user_id != user_id:
                raise PermissionError(session_id)
            if self._is_expired(state):
                self._remove_session_locked(session_id)
                raise KeyError(session_id)
            if self._backend_use_storage:
                self._hydrate_scores_locked(state)
            state.last_active_at = _utcnow()
            return state.snapshot()

    async def read_shared(self, session_id: str) -> SessionState:
        """Read a Song for a viewer without changing its activity or chat history."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None or state.deleted_at is not None or state.song_created_at is None:
                raise KeyError(session_id)
            shared = copy.deepcopy(state)
            shared.history = []
            if self._backend_use_storage:
                self._hydrate_scores_locked(shared)
            return shared

    async def get_share(self, token: str) -> Optional[Dict[str, Any]]:
        async with self._lock:
            return copy.deepcopy(self._shares.get(token))

    async def count_share_use(self, token: str, *, play: bool = False) -> None:
        async with self._lock:
            record = self._shares.get(token)
            if record is None:
                return
            field = "plays" if play else "views"
            record[field] = record.get(field, 0) + 1
            if not play:
                record["lastViewedAt"] = _utcnow()

    async def share_on(self, session_id: str, user_id: str) -> str:
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            if state.share_token:
                return state.share_token
            token = secrets.token_urlsafe(16)
            state.share_token = token
            self._shares[token] = {"sessionId": session_id, "ownerUid": user_id, "createdAt": _utcnow()}
            return token

    async def share_off(self, session_id: str, user_id: str) -> None:
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            if state.share_token:
                self._shares.pop(state.share_token, None)
                state.share_token = None

    async def append_history(
        self, session_id: str, role: str, content: str, *, sing_all_job_id: str | None = None
    ) -> Dict[str, str]:
        """Append a chat message to the session history."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            entry = _new_history_entry(role, content, sing_all_job_id=sing_all_job_id)
            state.history.append(entry)
            state.last_active_at = _utcnow()
            return dict(entry)

    async def set_file(self, session_id: str, key: str, path: Path) -> None:
        """Associate a file path with the session."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.files[key] = self._relative_path(path)
            state.last_active_at = _utcnow()

    async def set_metadata(self, session_id: str, key: str, value: str) -> None:
        """Store arbitrary metadata in the session file map."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.files[key] = value
            state.last_active_at = _utcnow()

    async def set_thumbnail_version(self, session_id: str, version: int) -> None:
        """Record which score version the Song's thumbnail shows, leaving its activity alone."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.files["thumbnail_version"] = str(version)

    async def ensure_active_musicxml(
        self, session_id: str, user_id: Optional[str], *, touch: bool = True
    ) -> Path:
        """Return the active MusicXML file, restoring it from storage when needed."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None or state.deleted_at is not None:
                raise KeyError(session_id)
            if user_id and state.user_id and state.user_id != user_id:
                raise PermissionError(session_id)
            if self._is_expired(state):
                self._remove_session_locked(session_id)
                raise KeyError(session_id)
            path = _ensure_active_musicxml_path(
                project_root=self._project_root,
                session_dir=self.session_dir(session_id),
                files=state.files if touch else dict(state.files),
                backend_use_storage=self._backend_use_storage,
                storage_bucket=self._storage_bucket,
            )
            if touch:
                state.last_active_at = _utcnow()
            return path

    async def set_score(self, session_id: str, score: Dict[str, Any], *,
                        summary: Any = _UNCHANGED, baseline: bool = False,
                        solfege_settings: Optional[Dict[str, Any]] = None) -> int:
        """Update the current score and increment its version."""
        return await self._save_score(session_id, score, summary=summary,
                                      baseline=baseline, solfege_settings=solfege_settings)

    async def mark_score_context_updated(self, session_id: str) -> None:
        """Mark that the next LLM decision must re-evaluate score-derived context."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.score_context_updated = True
            state.last_active_at = _utcnow()

    async def acknowledge_score_context_updated(self, session_id: str) -> None:
        """Clear the one-shot score-context update marker after LLM delivery."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.score_context_updated = False
            state.last_active_at = _utcnow()

    async def set_original_score(self, session_id: str, score: Dict[str, Any]) -> None:
        """Persist the original parsed score baseline for future replanning."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            if self._backend_use_storage:
                storage_path = _original_score_storage_path(state.user_id, session_id, state.score_id)
                _store_score_to_storage(self._storage_bucket, storage_path, score)
                state.original_score_path = storage_path
            state.original_score = score
            state.last_active_at = _utcnow()

    async def set_score_summary(self, session_id: str, summary: Optional[Dict[str, Any]]) -> None:
        """Attach a score summary to the session."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.score_summary = summary
            state.last_active_at = _utcnow()

    async def set_solfege_settings(
        self, session_id: str, settings: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Persist canonical solfege settings and increment their revision."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            revision = int(state.solfege_settings.get("revision") or 1) + 1
            state.solfege_settings = {
                "system": str(settings["system"]),
                "mode": str(settings["mode"]),
                "revision": revision,
            }
            state.last_active_at = _utcnow()
            return dict(state.solfege_settings)

    async def append_preprocess_plan(self, session_id: str, entry: Dict[str, Any]) -> None:
        """Append a generated preprocess plan entry for debugging."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.preprocess_plan_history.append(entry)
            state.last_active_at = _utcnow()

    async def append_preprocess_attempt_summary(
        self, session_id: str, entry: Dict[str, Any]
    ) -> None:
        """Append a lightweight preprocess attempt summary for debugging."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.preprocess_attempt_history.append(entry)
            state.last_active_at = _utcnow()

    async def set_last_preprocess_plan(
        self, session_id: str, plan: Optional[Dict[str, Any]]
    ) -> None:
        """Persist the latest preprocess plan for prompt context."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.last_preprocess_plan = plan
            state.last_active_at = _utcnow()

    async def set_audio(
        self,
        session_id: str,
        path: Path,
        duration_s: float,
        storage_path: Optional[str] = None,
    ) -> None:
        """Store audio output metadata for the session."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            state.current_audio = {
                "path": self._relative_path(path),
                "duration_s": duration_s,
            }
            if storage_path:
                state.current_audio["storage_path"] = storage_path
            state.last_active_at = _utcnow()

    def _now_value(self) -> datetime:
        return _utcnow()

    def _stamped_player(self, player: Dict[str, Any]) -> Dict[str, Any]:
        return {**copy.deepcopy(player), "updatedAt": _utcnow()}

    def _song_locked(self, session_id: str, user_id: Optional[str]) -> SessionState:
        """The caller's undeleted Song (caller holds the lock)."""
        state = self._sessions.get(session_id)
        if state is None or state.deleted_at is not None or state.song_created_at is None:
            raise KeyError(session_id)
        if user_id and state.user_id != user_id:
            raise PermissionError(session_id)
        return state

    @staticmethod
    def _state_song_fields(state: SessionState) -> Dict[str, Any]:
        return {
            "title": state.title, "songCreatedAt": state.song_created_at,
            "songInfo": state.song_info,
            "lastActiveAt": state.last_active_at, "currentJobId": state.current_job_id,
            "scoreId": state.score_id,
            "shareToken": state.share_token,
            "files": {"thumbnail_version": state.files.get("thumbnail_version")},
        }

    async def get_player(self, session_id: str, user_id: Optional[str], *, shared: bool = False) -> Optional[Dict[str, Any]]:
        """The session's player record, or None before its first upload."""
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None or state.deleted_at is not None:
                raise KeyError(session_id)
            if user_id and state.user_id and state.user_id != user_id:
                raise PermissionError(session_id)
            return copy.deepcopy(state.player)

    async def record_take(self, session_id: str, job_id: str, job: Dict[str, Any], *,
                          legacy: Optional["songs.LegacyVocalBalances"] = None) -> None:
        """Put a settled take in the Song's player record."""
        if not songs.is_take_job(job):
            return
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(session_id)
            player = copy.deepcopy(state.player) or songs.empty_player(state.user_id, state.score_id)
            if songs.record_balanced_take(player, job_id, job, legacy):
                player["revision"] = int(player.get("revision") or 0) + 1
                state.player = self._stamped_player(player)

    async def save_mix(self, session_id: str, user_id: str, mix: "songs.PlayerMix") -> int:
        """Save the owner's mixer and instrument choices; returns the new revision."""
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            if mix.score_id != state.score_id:
                raise songs.SongScoreChangedError(session_id)
            player = songs.player_for_score(copy.deepcopy(state.player), state.user_id, state.score_id)
            songs.apply_mix(player, mix)
            player["revision"] = int(player.get("revision") or 0) + 1
            state.player = self._stamped_player(player)
            return player["revision"]

    async def change_reverb(self, session_id: str, user_id: str,
                            change: ReverbChange) -> Optional[ReverbSetting]:
        """Change the Song's room or amount. None, and nothing saved, when a room must be named."""
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            player = songs.player_for_score(copy.deepcopy(state.player), state.user_id, state.score_id)
            setting = reverb.changed(reverb.from_stored(player.get("reverb")), change)
            if setting is not None and player.get("reverb") != setting.stored():
                player["reverb"] = setting.stored()
                player["revision"] = int(player.get("revision") or 0) + 1
                state.player = self._stamped_player(player)
            return setting

    async def rename_song(self, session_id: str, user_id: str, title: str) -> Dict[str, Any]:
        return await self.update_song(session_id, user_id, title=title)

    async def update_song(self, session_id: str, user_id: str, *, title: Optional[str] = None,
                          info: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Rename the Song and edit its info, in one change. Answers the Song row with its info."""
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            if title is not None:
                state.title = title
                state.title_edited = True
            if info:
                state.song_info = songs.song_info_with_edits(state.song_info, info)
            return _song_row_with_info(session_id, self._state_song_fields(state), state.player)

    async def delete_song(self, session_id: str, user_id: str) -> None:
        """Take the Song off the list. Its files, jobs and billing records stay."""
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            state.song_listed = False
            state.deleted_at = _utcnow()

    async def get_song_row(self, session_id: str, user_id: str) -> Dict[str, Any]:
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            return _song_row(session_id, self._state_song_fields(state), state.player)

    async def read_song_info(self, session_id: str, user_id: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """The Song's info fields and its player, with no activity write."""
        async with self._lock:
            state = self._song_locked(session_id, user_id)
            fields = {"title": state.title, "songInfo": state.song_info,
                      "scoreId": state.score_id, "scoreSummary": state.score_summary}
            return copy.deepcopy(fields), copy.deepcopy(state.player)

    async def list_songs(self, user_id: str, limit: int) -> List[Dict[str, Any]]:
        """The user's listed Songs, newest activity first."""
        async with self._lock:
            listed = [
                state for state in self._sessions.values()
                if state.user_id == user_id and state.song_listed and state.deleted_at is None
            ]
            listed.sort(key=lambda state: state.last_active_at, reverse=True)
            return [
                _song_row(state.id, self._state_song_fields(state), state.player)
                for state in listed[:limit]
            ]

    async def evict_expired(self) -> None:
        """Evict any sessions that have expired in memory."""
        async with self._lock:
            self._evict_expired_locked()

    async def cleanup_expired_on_disk(self) -> int:
        """Remove expired session folders from disk."""
        removed = 0
        ttl_seconds = int(self._ttl.total_seconds())
        now_ts = _utcnow().timestamp()
        if not self._sessions_dir.exists():
            return removed
        for entry in self._sessions_dir.iterdir():
            if not entry.is_dir():
                continue
            latest_mtime = self._latest_mtime(entry)
            if latest_mtime is None:
                continue
            age_seconds = now_ts - latest_mtime
            if age_seconds <= ttl_seconds:
                continue
            async with self._lock:
                self._remove_session_locked(entry.name)
            removed += 1
        return removed

    def _is_expired(self, state: SessionState) -> bool:
        """Return True if a session is past its TTL."""
        return _utcnow() - state.last_active_at > self._ttl

    def _evict_expired_locked(self) -> None:
        """Evict expired sessions (caller must hold lock)."""
        expired = [sid for sid, s in self._sessions.items() if self._is_expired(s)]
        for sid in expired:
            self._remove_session_locked(sid)

    def _evict_overflow_locked(self) -> None:
        """Evict oldest sessions until under max_sessions."""
        if self._max_sessions <= 0:
            return
        if len(self._sessions) <= self._max_sessions:
            return
        ordered = sorted(self._sessions.values(), key=lambda s: s.last_active_at)
        while len(self._sessions) > self._max_sessions and ordered:
            self._remove_session_locked(ordered.pop(0).id)

    def _remove_session_locked(self, session_id: str) -> None:
        """Remove session data and delete its directory (caller holds lock)."""
        self._sessions.pop(session_id, None)
        session_dir = self.session_dir(session_id)
        if session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)

    def _latest_mtime(self, session_dir: Path) -> Optional[float]:
        """Return the most recent mtime under a session directory."""
        try:
            latest = session_dir.stat().st_mtime
        except FileNotFoundError:
            return None
        for path in session_dir.rglob("*"):
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                continue
            if mtime > latest:
                latest = mtime
        return latest

    def _hydrate_scores_locked(self, state: SessionState) -> None:
        """Hydrate score payloads from object storage when pointer paths exist."""
        if state.original_score_path and state.original_score is None:
            state.original_score = _load_score_from_storage(
                self._storage_bucket, state.original_score_path
            )
        if state.current_score_path and state.current_score is None:
            state.current_score = _load_score_from_storage(
                self._storage_bucket, state.current_score_path
            )


class FirestoreSessionStore(WorkspacePersistence):
    """Firestore-backed session store."""
    def __init__(
        self,
        project_root: Path,
        sessions_dir: Path,
        ttl_seconds: int,
        max_sessions: int,
        *,
        backend_use_storage: bool = False,
        storage_bucket: str = "",
    ) -> None:
        """Initialize Firestore-backed sessions."""
        self._project_root = project_root
        self._sessions_dir = sessions_dir
        self._ttl = timedelta(seconds=ttl_seconds)
        self._max_sessions = max_sessions
        self._backend_use_storage = backend_use_storage
        self._storage_bucket = storage_bucket
        self._collection = "sessions"
        self._client = get_firestore_client()
        # One lock per session, held while that session's blocking calls run in
        # a thread; a lock no coroutine holds is dropped.
        self._session_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
            weakref.WeakValueDictionary()
        )

    def session_dir(self, session_id: str) -> Path:
        """Return the session directory for a session ID."""
        return (self._sessions_dir / session_id).resolve()

    def progress_path(self, session_id: str) -> Path:
        """Return the progress.json path for a session."""
        return self.session_dir(session_id) / "progress.json"

    def _relative_path(self, path: Path) -> str:
        """Return a project-relative path string."""
        return str(path.relative_to(self._project_root))

    def _doc_ref(self, session_id: str):
        """Return the Firestore document reference for a session."""
        return self._client.collection(self._collection).document(session_id)

    async def _change_workspace(self, session_id, change, busy=None, also=None):
        def run():
            @firestore.transactional
            def commit(txn):
                self.prepare_change(session_id, change, txn, busy=busy, also=also)()
            commit(self._client.transaction())
        await asyncio.to_thread(run)

    def prepare_change(self, session_id, change, txn, busy=None, also=None) -> Callable[[], None]:
        """Read what a change needs. Call the result to write it, once the transaction has read everything."""
        doc_ref = self._doc_ref(session_id)
        snapshot = doc_ref.get(transaction=txn)
        if not snapshot.exists:
            raise KeyError(session_id)
        if busy and busy(txn):
            raise SongBusyError(session_id)
        data = snapshot.to_dict() or {}
        updates, job = change(data)
        write_also = also(data, txn) if also else None
        job_ref = None
        if job and job[0] == "create":
            fields = job[2]
            job_ref = self._client.collection(job[1].collection).document(fields["job_id"])
            if job_ref.get(transaction=txn).exists:
                raise ValueError("The job ID has already been used.")

        def write():
            if self._backend_use_storage:
                for field in ("currentScore", "originalScore"):
                    if updates.get(field) is not None:
                        updates[field] = firestore.DELETE_FIELD
            if updates:
                txn.update(doc_ref, {**updates, "lastActiveAt": firestore.SERVER_TIMESTAMP})
            if job and job[0] == "create":
                txn.set(job_ref, job[1].build_job_payload(**job[2]))
            if job and job[0] == "player":
                txn.set(self._player_ref(session_id), self._stamped_player(job[1]))
            if write_also:
                write_also()

        return write

    def _state_from_doc(self, session_id: str, data: Dict[str, Any]) -> SessionState:
        """Convert Firestore document data into SessionState."""
        created_at = data.get("createdAt")
        if not isinstance(created_at, datetime):
            created_at = _utcnow()
        last_active = data.get("lastActiveAt")
        if not isinstance(last_active, datetime):
            last_active = created_at
        return SessionState(
            id=session_id,
            user_id=data.get("userId"),
            created_at=created_at,
            last_active_at=last_active,
            history=list(data.get("history") or []),
            active_pdf_import_id=data.get("activePdfImportId"),
            files=dict(data.get("files") or {}),
            original_score=(
                data.get("originalScore") if not self._backend_use_storage else None
            ),
            original_score_path=data.get("originalScorePath"),
            preprocess_plan_history=list(data.get("preprocessPlanHistory") or []),
            preprocess_attempt_history=list(data.get("preprocessAttemptHistory") or []),
            last_preprocess_plan=(
                data.get("lastPreprocessPlan")
                if data.get("lastPreprocessPlan") is not None
                else data.get("lastSuccessfulPreprocessPlan")
            ),
            current_score=(
                data.get("currentScore") if not self._backend_use_storage else None
            ),
            current_score_path=data.get("currentScorePath"),
            current_score_version=int(data.get("currentScoreVersion") or 0),
            score_context_updated=bool(data.get("scoreContextUpdated", False)),
            score_summary=data.get("scoreSummary"),
            solfege_settings=dict(data.get("solfegeSettings") or _default_solfege_settings()),
            current_audio=data.get("currentAudio"),
            score_id=data.get("scoreId"),
            current_job_id=data.get("currentJobId"),
            job_history_schema_version=int(data.get("jobHistorySchemaVersion") or 1),
            title=data.get("title"),
            title_edited=bool(data.get("titleEdited", False)),
            song_info=data.get("songInfo") if isinstance(data.get("songInfo"), dict) else None,
            song_created_at=(
                data.get("songCreatedAt") if isinstance(data.get("songCreatedAt"), datetime) else None
            ),
            song_listed=bool(data.get("songListed", False)),
            deleted_at=data.get("deletedAt") if isinstance(data.get("deletedAt"), datetime) else None,
            share_token=data.get("shareToken"),
        )

    async def _run_session_io(self, session_id: str, work: Callable[[], _T]) -> _T:
        """Run one session's blocking Firestore and Storage calls off the event loop.

        Work on one session stays in order; other sessions never wait for it.
        """
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        async with lock:
            return await asyncio.to_thread(work)

    def _update(self, session_id: str, fields: Dict[str, Any]) -> None:
        self._doc_ref(session_id).update(
            {**fields, "lastActiveAt": firestore.SERVER_TIMESTAMP}
        )

    def _read_owned(self, session_id: str, user_id: Optional[str], *, touch: bool = True,
                    field_paths: Optional[List[str]] = None) -> Dict[str, Any]:
        """Read a session document, enforcing ownership, and mark it active."""
        doc = self._doc_ref(session_id).get(field_paths=field_paths)
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not doc.exists or data.get("deletedAt"):
            raise KeyError(session_id)
        if user_id and data.get("userId") and data.get("userId") != user_id:
            raise PermissionError(session_id)
        if touch:
            self._update(session_id, {})
        return data

    async def read_shared(self, session_id: str) -> SessionState:
        """Read only public Song fields, with no activity write."""
        fields = ["userId", "createdAt", "lastActiveAt", "deletedAt", "songCreatedAt",
                  "title", "songInfo", "scoreId", "scoreSummary", "files", "currentScore",
                  "currentScorePath", "currentScoreVersion", "shareToken"]
        def run() -> SessionState:
            data = self._read_owned(session_id, None, touch=False, field_paths=fields)
            if not data.get("songCreatedAt"):
                raise KeyError(session_id)
            state = self._state_from_doc(session_id, data)
            if self._backend_use_storage and state.current_score_path:
                state.current_score = _load_score_from_storage(self._storage_bucket, state.current_score_path)
            return state
        return await self._run_session_io(session_id, run)

    async def get_share(self, token: str) -> Optional[Dict[str, Any]]:
        def run() -> Optional[Dict[str, Any]]:
            doc = self._client.collection("shares").document(token).get()
            return (doc.to_dict() or {}) if doc.exists else None
        return await asyncio.to_thread(run)

    async def count_share_use(self, token: str, *, play: bool = False) -> None:
        fields = {"plays": firestore.Increment(1)} if play else {
            "views": firestore.Increment(1), "lastViewedAt": firestore.SERVER_TIMESTAMP,
        }
        await asyncio.to_thread(
            self._client.collection("shares").document(token).update, fields,
        )

    async def share_on(self, session_id: str, user_id: str) -> str:
        def run() -> str:
            ref = self._doc_ref(session_id)
            @firestore.transactional
            def commit(txn) -> str:
                data = self._owned_song(ref.get(transaction=txn), session_id, user_id)
                if data.get("shareToken"):
                    return data["shareToken"]
                token = secrets.token_urlsafe(16)
                share_ref = self._client.collection("shares").document(token)
                txn.update(ref, {"shareToken": token})
                txn.set(share_ref, {"sessionId": session_id, "ownerUid": user_id,
                                    "createdAt": firestore.SERVER_TIMESTAMP})
                return token
            return commit(self._client.transaction())
        return await self._run_session_io(session_id, run)

    async def share_off(self, session_id: str, user_id: str) -> None:
        def run() -> None:
            ref = self._doc_ref(session_id)
            @firestore.transactional
            def commit(txn) -> None:
                data = self._owned_song(ref.get(transaction=txn), session_id, user_id)
                token = data.get("shareToken")
                if token:
                    txn.update(ref, {"shareToken": firestore.DELETE_FIELD})
                    txn.delete(self._client.collection("shares").document(token))
            commit(self._client.transaction())
        await self._run_session_io(session_id, run)

    async def create_session(self, user_id: Optional[str]) -> SessionState:
        """Create a new session document and local directory."""
        session_id = uuid.uuid4().hex
        now = _utcnow()
        payload = {
            "userId": user_id,
            "jobHistorySchemaVersion": 2,
            "scoreId": None,
            "currentJobId": None,
            "createdAt": firestore.SERVER_TIMESTAMP,
            "lastActiveAt": firestore.SERVER_TIMESTAMP,
            "history": [],
            "files": {},
            "originalScore": None,
            "originalScorePath": None,
            "preprocessPlanHistory": [],
            "preprocessAttemptHistory": [],
            "lastPreprocessPlan": None,
            "currentScore": None,
            "currentScorePath": None,
            "currentScoreVersion": 0,
            "scoreContextUpdated": False,
            "scoreSummary": None,
            "solfegeSettings": _default_solfege_settings(),
            "currentAudio": None,
        }

        def run() -> None:
            self._doc_ref(session_id).set(payload)
            self.session_dir(session_id).mkdir(parents=True, exist_ok=True)

        await self._run_session_io(session_id, run)
        return SessionState(
            id=session_id,
            user_id=user_id,
            created_at=now,
            last_active_at=now,
        )

    async def get_session(self, session_id: str, user_id: Optional[str]) -> SessionState:
        """Fetch a session by ID, enforcing ownership and TTL."""
        def run() -> SessionState:
            return self._state_from_doc(session_id, self._read_owned(session_id, user_id))

        return await self._run_session_io(session_id, run)

    async def get_snapshot(self, session_id: str, user_id: Optional[str], change=None) -> Dict[str, Any]:
        """Return a snapshot of a session for API responses: with `change`, as it will be after that change."""
        def run() -> Dict[str, Any]:
            data = self._read_owned(session_id, user_id)
            if change:
                data = {**data, **change(data)[0]}
            state = self._state_from_doc(session_id, data)
            if self._backend_use_storage:
                if state.original_score_path:
                    state.original_score = _load_score_from_storage(
                        self._storage_bucket, state.original_score_path
                    )
                if state.current_score_path:
                    state.current_score = _load_score_from_storage(
                        self._storage_bucket, state.current_score_path
                    )
            return state.snapshot()

        return await self._run_session_io(session_id, run)

    async def append_history(
        self, session_id: str, role: str, content: str, *, sing_all_job_id: str | None = None
    ) -> Dict[str, str]:
        """Append a chat entry to Firestore history."""
        entry = _new_history_entry(role, content, sing_all_job_id=sing_all_job_id)
        await self._run_session_io(
            session_id,
            lambda: self._update(session_id, {"history": firestore.ArrayUnion([entry])}),
        )
        return dict(entry)

    async def set_file(self, session_id: str, key: str, path: Path) -> None:
        """Associate a file path with the session in Firestore."""
        relative = self._relative_path(path)
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {f"files.{key}": relative})
        )

    async def set_metadata(self, session_id: str, key: str, value: str) -> None:
        """Store metadata in the session files map."""
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {f"files.{key}": value})
        )

    async def set_thumbnail_version(self, session_id: str, version: int) -> None:
        """Record which score version the Song's thumbnail shows, leaving lastActiveAt alone:
        a render must not move the Song up My songs."""
        await self._run_session_io(
            session_id,
            lambda: self._doc_ref(session_id).update({"files.thumbnail_version": str(version)}),
        )

    async def ensure_active_musicxml(
        self, session_id: str, user_id: Optional[str], *, touch: bool = True
    ) -> Path:
        """Return the active MusicXML file, restoring it from storage when needed."""
        def run() -> Path:
            doc = self._doc_ref(session_id).get(
                field_paths=["userId", "deletedAt", "files"] if not touch else None
            )
            data = (doc.to_dict() or {}) if doc.exists else {}
            if not doc.exists or data.get("deletedAt"):
                raise KeyError(session_id)
            if user_id and data.get("userId") and data.get("userId") != user_id:
                raise PermissionError(session_id)
            files = dict(data.get("files") or {})
            path = _ensure_active_musicxml_path(
                project_root=self._project_root,
                session_dir=self.session_dir(session_id),
                files=files,
                backend_use_storage=self._backend_use_storage,
                storage_bucket=self._storage_bucket,
            )
            updates: Dict[str, Any] = {}
            restored_path = files.get("musicxml_path")
            persisted_path = (data.get("files") or {}).get("musicxml_path")
            if restored_path != persisted_path:
                updates["files.musicxml_path"] = restored_path
            if touch:
                self._update(session_id, updates)
            return path

        return await self._run_session_io(session_id, run)

    async def set_score(self, session_id: str, score: Dict[str, Any], *,
                        summary: Any = _UNCHANGED, baseline: bool = False,
                        solfege_settings: Optional[Dict[str, Any]] = None) -> int:
        """Update the score and increment its version in Firestore."""
        return await self._save_score(session_id, score, summary=summary,
                                      baseline=baseline, solfege_settings=solfege_settings)

    async def mark_score_context_updated(self, session_id: str) -> None:
        """Mark that the next LLM decision must re-evaluate score-derived context."""
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {"scoreContextUpdated": True})
        )

    async def acknowledge_score_context_updated(self, session_id: str) -> None:
        """Clear the one-shot score-context update marker after LLM delivery."""
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {"scoreContextUpdated": False})
        )

    async def set_original_score(self, session_id: str, score: Dict[str, Any]) -> None:
        """Persist the original parsed score baseline in Firestore."""
        def run() -> None:
            if not self._backend_use_storage:
                self._update(session_id, {"originalScore": score})
                return
            data = self._doc_ref(session_id).get().to_dict() or {}
            user_id = self._require_user_id(data, session_id)
            storage_path = _original_score_storage_path(user_id, session_id, data.get("scoreId"))
            _store_score_to_storage(self._storage_bucket, storage_path, score)
            self._update(
                session_id,
                {
                    "originalScorePath": storage_path,
                    "originalScoreStorage": "gcs",
                    "originalScoreByteSize": len(_serialize_score(score)),
                    "originalScore": firestore.DELETE_FIELD,
                },
            )

        await self._run_session_io(session_id, run)

    async def set_score_summary(self, session_id: str, summary: Optional[Dict[str, Any]]) -> None:
        """Update the score summary in Firestore."""
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {"scoreSummary": summary})
        )

    async def set_solfege_settings(
        self, session_id: str, settings: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Persist canonical solfege settings and atomically increment their revision."""
        def run() -> Dict[str, Any]:
            doc_ref = self._doc_ref(session_id)
            transaction = self._client.transaction()

            @firestore.transactional
            def _update(txn):
                snapshot = doc_ref.get(transaction=txn)
                if not snapshot.exists:
                    raise KeyError(session_id)
                data = snapshot.to_dict() or {}
                current = data.get("solfegeSettings") or _default_solfege_settings()
                next_settings = {
                    "system": str(settings["system"]),
                    "mode": str(settings["mode"]),
                    "revision": int(current.get("revision") or 1) + 1,
                }
                txn.update(
                    doc_ref,
                    {
                        "solfegeSettings": next_settings,
                        "lastActiveAt": firestore.SERVER_TIMESTAMP,
                    },
                )
                return next_settings

            return dict(_update(transaction))

        return await self._run_session_io(session_id, run)

    async def append_preprocess_plan(self, session_id: str, entry: Dict[str, Any]) -> None:
        """Append a generated preprocess plan entry in Firestore for debugging."""
        await self._run_session_io(
            session_id,
            lambda: self._update(
                session_id, {"preprocessPlanHistory": firestore.ArrayUnion([entry])}
            ),
        )

    async def append_preprocess_attempt_summary(
        self, session_id: str, entry: Dict[str, Any]
    ) -> None:
        """Append a preprocess attempt summary in Firestore for debugging."""
        await self._run_session_io(
            session_id,
            lambda: self._update(
                session_id, {"preprocessAttemptHistory": firestore.ArrayUnion([entry])}
            ),
        )

    async def set_last_preprocess_plan(
        self, session_id: str, plan: Optional[Dict[str, Any]]
    ) -> None:
        """Persist the latest preprocess plan in Firestore."""
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {"lastPreprocessPlan": plan})
        )

    async def set_audio(
        self,
        session_id: str,
        path: Path,
        duration_s: float,
        storage_path: Optional[str] = None,
    ) -> None:
        """Store audio output metadata for the session."""
        payload = {
            "path": self._relative_path(path),
            "duration_s": duration_s,
        }
        if storage_path:
            payload["storage_path"] = storage_path
        await self._run_session_io(
            session_id, lambda: self._update(session_id, {"currentAudio": payload})
        )

    def _now_value(self) -> Any:
        return firestore.SERVER_TIMESTAMP

    def _stamped_player(self, player: Dict[str, Any]) -> Dict[str, Any]:
        return {**player, "updatedAt": firestore.SERVER_TIMESTAMP}

    def _player_ref(self, session_id: str):
        """The Song's player record: sessions/{id}/player/current."""
        return self._doc_ref(session_id).collection("player").document("current")

    @staticmethod
    def _owned_song(snapshot, session_id: str, user_id: Optional[str]) -> Dict[str, Any]:
        """The caller's undeleted Song's data, from a session snapshot."""
        data = (snapshot.to_dict() or {}) if snapshot.exists else {}
        if not snapshot.exists or data.get("deletedAt") or not data.get("songCreatedAt"):
            raise KeyError(session_id)
        if user_id and data.get("userId") != user_id:
            raise PermissionError(session_id)
        return data

    async def get_player(self, session_id: str, user_id: Optional[str], *, shared: bool = False) -> Optional[Dict[str, Any]]:
        """The session's player record, or None before its first upload."""
        def run() -> Optional[Dict[str, Any]]:
            doc = self._doc_ref(session_id).get(
                field_paths=["userId", "deletedAt"] if shared else None
            )
            data = (doc.to_dict() or {}) if doc.exists else {}
            if not doc.exists or data.get("deletedAt"):
                raise KeyError(session_id)
            if user_id and data.get("userId") and data.get("userId") != user_id:
                raise PermissionError(session_id)
            player = self._player_ref(session_id).get()
            return (player.to_dict() or {}) if player.exists else None

        return await self._run_session_io(session_id, run)

    async def record_take(self, session_id: str, job_id: str, job: Dict[str, Any], *,
                          legacy: Optional["songs.LegacyVocalBalances"] = None) -> None:
        """Put a settled take in the Song's player record, in one transaction."""
        if not songs.is_take_job(job):
            return

        def run() -> None:
            session_ref, player_ref = self._doc_ref(session_id), self._player_ref(session_id)

            @firestore.transactional
            def commit(txn):
                session = session_ref.get(transaction=txn)
                if not session.exists:
                    raise KeyError(session_id)
                data = session.to_dict() or {}
                current = player_ref.get(transaction=txn)
                player = (current.to_dict() or {}) if current.exists else songs.empty_player(
                    data.get("userId"), data.get("scoreId")
                )
                if songs.record_balanced_take(player, job_id, job, legacy):
                    player["revision"] = int(player.get("revision") or 0) + 1
                    txn.set(player_ref, self._stamped_player(player))

            commit(self._client.transaction())

        await self._run_session_io(session_id, run)

    async def save_mix(self, session_id: str, user_id: str, mix: "songs.PlayerMix") -> int:
        """Save the owner's mixer and instrument choices; returns the new revision."""
        def run() -> int:
            session_ref, player_ref = self._doc_ref(session_id), self._player_ref(session_id)

            @firestore.transactional
            def commit(txn) -> int:
                data = self._owned_song(session_ref.get(transaction=txn), session_id, user_id)
                if mix.score_id != data.get("scoreId"):
                    raise songs.SongScoreChangedError(session_id)
                current = player_ref.get(transaction=txn)
                player = songs.player_for_score(
                    current.to_dict() if current.exists else None, data.get("userId"), data.get("scoreId"))
                songs.apply_mix(player, mix)
                player["revision"] = int(player.get("revision") or 0) + 1
                txn.set(player_ref, self._stamped_player(player))
                return player["revision"]

            return commit(self._client.transaction())

        return await self._run_session_io(session_id, run)

    async def change_reverb(self, session_id: str, user_id: str,
                            change: ReverbChange) -> Optional[ReverbSetting]:
        """Change the Song's room or amount. None, and nothing saved, when a room must be named."""
        def run() -> Optional[ReverbSetting]:
            session_ref, player_ref = self._doc_ref(session_id), self._player_ref(session_id)

            @firestore.transactional
            def commit(txn) -> Optional[ReverbSetting]:
                data = self._owned_song(session_ref.get(transaction=txn), session_id, user_id)
                current = player_ref.get(transaction=txn)
                player = songs.player_for_score(
                    current.to_dict() if current.exists else None, data.get("userId"), data.get("scoreId"))
                setting = reverb.changed(reverb.from_stored(player.get("reverb")), change)
                if setting is not None and player.get("reverb") != setting.stored():
                    player["reverb"] = setting.stored()
                    player["revision"] = int(player.get("revision") or 0) + 1
                    txn.set(player_ref, self._stamped_player(player))
                return setting

            return commit(self._client.transaction())

        return await self._run_session_io(session_id, run)

    async def rename_song(self, session_id: str, user_id: str, title: str) -> Dict[str, Any]:
        return await self.update_song(session_id, user_id, title=title)

    async def update_song(self, session_id: str, user_id: str, *, title: Optional[str] = None,
                          info: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Rename the Song and edit its info, in one transaction. Answers the Song row with its info."""
        def run() -> Dict[str, Any]:
            session_ref, player_ref = self._doc_ref(session_id), self._player_ref(session_id)

            @firestore.transactional
            def commit(txn) -> Dict[str, Any]:
                data = self._owned_song(session_ref.get(transaction=txn), session_id, user_id)
                player = player_ref.get(transaction=txn)
                changes: Dict[str, Any] = {}
                if title is not None:
                    changes.update(title=title, titleEdited=True)
                if info:
                    changes["songInfo"] = songs.song_info_with_edits(data.get("songInfo"), info)
                if changes:
                    txn.update(session_ref, changes)
                return _song_row_with_info(
                    session_id, {**data, **changes},
                    (player.to_dict() or {}) if player.exists else None,
                )

            return commit(self._client.transaction())

        return await self._run_session_io(session_id, run)

    async def delete_song(self, session_id: str, user_id: str) -> None:
        """Take the Song off the list. Its files, jobs and billing records stay."""
        def run() -> None:
            session_ref = self._doc_ref(session_id)

            @firestore.transactional
            def commit(txn) -> None:
                self._owned_song(session_ref.get(transaction=txn), session_id, user_id)
                txn.update(session_ref, {"songListed": False, "deletedAt": firestore.SERVER_TIMESTAMP})

            commit(self._client.transaction())

        await self._run_session_io(session_id, run)

    async def get_song_row(self, session_id: str, user_id: str) -> Dict[str, Any]:
        def run() -> Dict[str, Any]:
            data = self._owned_song(self._doc_ref(session_id).get(), session_id, user_id)
            player = self._player_ref(session_id).get()
            return _song_row(session_id, data, (player.to_dict() or {}) if player.exists else None)

        return await self._run_session_io(session_id, run)

    async def read_song_info(self, session_id: str, user_id: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """The Song's info fields and its player, read without the chat or the score, with no activity write."""
        fields = ["userId", "deletedAt", "songCreatedAt", "title", "songInfo", "scoreId", "scoreSummary"]

        def run() -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
            data = self._owned_song(self._doc_ref(session_id).get(field_paths=fields), session_id, user_id)
            player = self._player_ref(session_id).get()
            return data, (player.to_dict() or {}) if player.exists else None

        return await self._run_session_io(session_id, run)

    async def list_songs(self, user_id: str, limit: int) -> List[Dict[str, Any]]:
        """The user's listed Songs, newest activity first, without loading any history or score."""
        def run() -> List[Dict[str, Any]]:
            # Two equality filters need no composite index.
            query = (
                self._client.collection(self._collection)
                .where("userId", "==", user_id)
                .where("songListed", "==", True)
                .select(["title", "songCreatedAt", "lastActiveAt", "currentJobId", "scoreId", "deletedAt", "shareToken",
                         "files.thumbnail_version"])
            )
            listed = [(doc.id, doc.to_dict() or {}) for doc in query.stream()]
            listed = [(sid, data) for sid, data in listed if not data.get("deletedAt")]
            listed.sort(key=lambda item: _time_sort_key(item[1].get("lastActiveAt")), reverse=True)
            listed = listed[:limit]
            players: Dict[str, Dict[str, Any]] = {}
            if listed:
                refs = [self._player_ref(sid) for sid, _ in listed]
                for snapshot in self._client.get_all(refs, field_paths=["scoreId", "vocals"]):
                    if snapshot.exists:
                        players[snapshot.reference.parent.parent.id] = snapshot.to_dict() or {}
            return [_song_row(sid, data, players.get(sid)) for sid, data in listed]

        return await asyncio.to_thread(run)

    async def evict_expired(self) -> None:
        """Firestore-backed sessions rely on TTL policies; no-op here."""
        return

    async def cleanup_expired_on_disk(self) -> int:
        """No-op for Firestore-backed sessions."""
        return 0

    def _require_user_id(self, data: Dict[str, Any], session_id: str) -> str:
        """Return the session user id or fail loudly."""
        user_id = data.get("userId")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError(f"Missing userId for storage-backed session {session_id}.")
        return user_id


def _time_sort_key(value: Any) -> float:
    return value.timestamp() if isinstance(value, datetime) else 0.0


def _song_row(session_id: str, data: Dict[str, Any], player: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A My songs row, before its status: {id, title, created_at, last_active_at, current_job_id, track_count}."""
    tracks = (player or {}).get("vocals") or []
    holds_this_score = bool(player) and player.get("scoreId") == data.get("scoreId")
    return {
        "id": session_id,
        "title": data.get("title") or songs.UNTITLED_SONG,
        "created_at": songs.iso_time(data.get("songCreatedAt")),
        "last_active_at": songs.iso_time(data.get("lastActiveAt")),
        "current_job_id": data.get("currentJobId"),
        "track_count": len(tracks) if holds_this_score else 0,
        "shared": bool(data.get("shareToken")),
        # The score version its thumbnail was made from: the row fetches /songs/{id}/thumbnail.png.
        "thumbnail_version": stored_thumbnail_version(data.get("files")),
    }


def _song_row_with_info(session_id: str, data: Dict[str, Any], player: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A Song row with its info, the voices from the player's tracks for the current score."""
    tracks = (player or {}).get("vocals") or []
    holds_this_score = bool(player) and player.get("scoreId") == data.get("scoreId")
    return {**_song_row(session_id, data, player), "info": songs.song_info_response(
        data.get("songInfo"), title=data.get("title"),
        voices=songs.voice_names(tracks) if holds_this_score else [],
    )}


def _serialize_score(score: Dict[str, Any]) -> bytes:
    """Serialize a score payload to UTF-8 JSON bytes."""
    return json.dumps(score, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _load_score_from_storage(bucket_name: str, path: str) -> Dict[str, Any]:
    """Load and deserialize a score payload from object storage."""
    raw = download_bytes(bucket_name, path)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Stored score payload is not a JSON object: {path}")
    return data


def _store_score_to_storage(bucket_name: str, path: str, score: Dict[str, Any]) -> int:
    """Serialize and upload a score payload to object storage."""
    payload = _serialize_score(score)
    upload_bytes(bucket_name, payload, path, "application/json")
    return len(payload)


def _original_score_storage_path(user_id: Optional[str], session_id: str, score_id: Optional[str] = None) -> str:
    """Build the storage path for the original parsed score."""
    if not user_id:
        raise ValueError(f"Missing userId for storage-backed session {session_id}.")
    if score_id:
        return f"sessions/{user_id}/{session_id}/scores/{score_id}/baselines/{uuid.uuid4().hex}.json"
    return f"sessions/{user_id}/{session_id}/scores/original.json"


def _current_score_storage_path(user_id: Optional[str], session_id: str, version: int, score_id: Optional[str] = None) -> str:
    """Build the storage path for the current score version."""
    if not user_id:
        raise ValueError(f"Missing userId for storage-backed session {session_id}.")
    if score_id:
        return f"sessions/{user_id}/{session_id}/scores/{score_id}/versions/{version}/score.json"
    return f"sessions/{user_id}/{session_id}/scores/current.v{version}.json"


def _ensure_active_musicxml_path(
    *,
    project_root: Path,
    session_dir: Path,
    files: Dict[str, Any],
    backend_use_storage: bool,
    storage_bucket: str,
) -> Path:
    """Return a local active score, hydrating only the exact stored artifact.

    With storage, the local copy sits at the stored object's path inside the
    session folder (where _stage_score writes versions/N/input.xml). Stored
    versions never change, so a file found there is that version. The recorded
    musicxml_path is not trusted: another instance may have recorded a path
    that holds an older version on this disk.
    """
    storage_path = _active_musicxml_storage_path(files, project_root)
    if backend_use_storage and storage_bucket and storage_path:
        suffix = Path(storage_path).suffix.lower()
        if suffix not in {".xml", ".mxl"}:
            raise SessionMusicXmlUnavailableError(SessionMusicXmlUnavailableError.user_message)
        destination = stored_musicxml_local_path(session_dir, storage_path)
        if not destination.is_file():
            try:
                data = download_bytes(storage_bucket, storage_path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary_path = destination.with_suffix(f"{suffix}.tmp")
                temporary_path.write_bytes(data)
                temporary_path.replace(destination)
            except Exception as exc:
                raise SessionMusicXmlUnavailableError(
                    SessionMusicXmlUnavailableError.user_message
                ) from exc
        files["musicxml_path"] = str(destination.relative_to(project_root))
        return destination

    local_path = _session_musicxml_local_path(project_root, session_dir, files.get("musicxml_path"))
    if local_path is not None and local_path.is_file():
        return local_path
    raise SessionMusicXmlUnavailableError(SessionMusicXmlUnavailableError.user_message)


def stored_musicxml_local_path(session_dir: Path, storage_path: str) -> Path:
    """Return where this session keeps its local copy of one stored MusicXML object.

    sessions/<user>/<session>/scores/<score>/versions/<n>/input.xml maps to
    <session_dir>/scores/<score>/versions/<n>/input.xml; a path outside that
    layout gets a name derived from the whole object path.
    """
    session_root = session_dir.resolve()
    marker = f"/{session_dir.name}/"
    if marker in f"/{storage_path}":
        relative = f"/{storage_path}".split(marker, 1)[1]
        candidate = (session_root / relative).resolve()
        try:
            candidate.relative_to(session_root)
            return candidate
        except ValueError:
            pass
    digest = hashlib.sha256(storage_path.encode("utf-8")).hexdigest()[:16]
    return session_root / "stored" / f"{digest}{Path(storage_path).suffix.lower()}"


def _session_musicxml_local_path(
    project_root: Path, session_dir: Path, path_value: Any
) -> Optional[Path]:
    """Resolve an active MusicXML path only when it remains within its session."""
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    path = Path(path_value)
    if not path.is_absolute():
        path = project_root / path
    try:
        resolved = path.resolve()
        resolved.relative_to(session_dir.resolve())
    except ValueError:
        return None
    return resolved


def _active_musicxml_storage_path(files: Dict[str, Any], project_root: Path) -> Optional[str]:
    """Return the exact active artifact's object path, with a safe legacy fallback."""
    active_path = files.get("active_musicxml_storage_path")
    if isinstance(active_path, str) and active_path.strip():
        return active_path
    if _session_musicxml_path_is_original_upload(files, project_root):
        legacy_path = files.get("musicxml_storage_path")
        if isinstance(legacy_path, str) and legacy_path.strip():
            return legacy_path
    return None


def _session_musicxml_path_is_original_upload(files: Dict[str, Any], project_root: Path) -> bool:
    """Return True when the active path is the original upload or its MXL canonical XML."""
    musicxml_path = _resolve_path_identity(files.get("musicxml_path"), project_root)
    uploaded_path = _resolve_path_identity(files.get("uploaded_musicxml_path"), project_root)
    if musicxml_path is None or uploaded_path is None:
        return False
    if musicxml_path == uploaded_path:
        return True
    return (
        uploaded_path.suffix.lower() == ".mxl"
        and musicxml_path.suffix.lower() in {".xml", ".musicxml"}
        and musicxml_path.parent == uploaded_path.parent
        and musicxml_path.stem == uploaded_path.stem
    )


def _resolve_path_identity(path_value: Any, project_root: Path) -> Optional[Path]:
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    path = Path(path_value)
    if not path.is_absolute():
        path = project_root / path
    return path.resolve(strict=False)
