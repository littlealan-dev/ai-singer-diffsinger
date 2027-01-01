"""Build the offline Sing All mixes and a downloadable ZIP for one parent."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ffmpeg
import numpy as np

from src.api import voicebank_cache
from src.backend import sing_all_store, songs
from src.backend.audio_mix import _read_audio
from src.backend.firebase_app import get_firestore_client
from src.backend.reverb import DRY, ReverbSetting
from src.backend.sing_all_mix import (
    FULL_INSTRUMENTS_DB, PART_DOMINANT_INSTRUMENTS_DB, Stem, TakeRef, _file_part_name,
    PlannedMix, TrackSound, balanced_mix, plan_mixes, render_instruments, write_mp3,
)
from src.backend.storage_client import download_bytes, upload_file


_package_tasks: set[asyncio.Task[None]] = set()


def _song_info_lines(raw: Any, voices: list[str]) -> list[str]:
    """The README's Song info: each filled field, the voices of this zip's takes, the license."""
    info = songs.stored_song_info(raw)
    license_name, license_url = songs.LICENSE_TEXT[info["license"]]
    lines = [f"{label}: {info[key]}" for label, key in (
        ("Subtitle", "subtitle"), ("Composer", "composer"), ("Lyrics by", "lyricist"),
        ("Arranger", "arranger"), ("Credits", "credits"), ("Produced by", "producer"),
    ) if info[key]]
    if voices:
        lines.append(f"Voices: {', '.join(voices)}")
    lines.append(f"License: {license_name}" + (f" ({license_url})" if license_url else ""))
    if info["scoreCopyright"]:
        lines.append(f"Score copyright: {info['scoreCopyright']}")
    if info["description"]:
        lines.extend(["Description:", info["description"]])
    return lines


def _safe_name(value: Any, *, fallback: str = "Song") -> str:
    name = "".join("-" if unicodedata.category(char) == "Cc" else char
                   for char in str(value or ""))
    name = re.sub(r'[\\/:*?"<>|]', "-", name)
    return name.strip(" .")[:80].strip(" .") or fallback


def track_sounds(score_summary: dict, instruments: list[dict] | None = None) -> list[TrackSound | None]:
    """Each MIDI track's sound: the player's saved instrument for its part, else the score's.

    ``instruments`` are the player's saved rows. As in the player, a part's staves share the
    first staff's row, and a part with no sound of its own is silent until one is chosen.
    """
    chosen = {row["rawPartId"]: int(row["gmProgram"]) for row in instruments or []
              if row.get("rawPartId") and row.get("gmProgram") is not None and not row.get("unassigned")}
    performance = score_summary.get("performance_midi") or {}
    first: dict[str, TrackSound | None] = {}
    sounds: list[TrackSound | None] = []
    for part in performance.get("instrumental_parts") or []:
        if not part.get("eligible"):
            continue
        key = str(part.get("raw_part_id") or part.get("part_index"))
        if key not in first:
            program = chosen.get(part.get("raw_part_id"))
            if part.get("program_source") == "user_assignable":
                first[key] = None if program is None else TrackSound(
                    bank=128 if part.get("percussion") else 0, program=program)
            else:
                preset = part.get("playback_preset") or {}
                first[key] = TrackSound(
                    bank=int(preset.get("bank") if preset.get("bank") is not None
                             else part.get("soundfont_bank") if part.get("soundfont_bank") is not None
                             else 128 if part.get("percussion") else 0),
                    program=int(program if program is not None
                                else preset.get("program") if preset.get("program") is not None
                                else part.get("midi_program") if part.get("midi_program") is not None
                                else 0),
                )
        sounds.append(first[key])
    return sounds


def _package_write(job_id: str, package: dict[str, Any]) -> None:
    # Replacing the package submap clears stale output fields on a retry while
    # leaving every parent field (including its revision and credits) intact.
    get_firestore_client().collection("singAllJobs").document(job_id).update({"package": package})


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    audio, rate = _read_audio(path)
    if audio.shape[1] == 1:
        audio = np.repeat(audio, 2, axis=1)
    if audio.shape[1] != 2 or rate <= 0:
        raise ValueError("invalid_wav")
    return audio, rate


def _resample(audio: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate == target_rate:
        return audio
    raw, _ = (ffmpeg.input("pipe:", format="f32le", ac=2, ar=source_rate)
              .output("pipe:", format="f32le", acodec="pcm_f32le", ac=2, ar=target_rate)
              .run(input=audio.astype(np.float32).tobytes(), capture_stdout=True,
                   capture_stderr=True))
    return np.frombuffer(raw, dtype=np.float32).reshape((-1, 2)).copy()


async def _take_wav(child: dict, job: dict, orchestrator: Any, work_dir: Path) -> tuple[Path, bytes]:
    stored = next((value for value in (
        child.get("losslessOutputPath"), child.get("outputPath"))
        if isinstance(value, str) and Path(value).suffix.lower() == ".wav"), None)
    if not isinstance(stored, str) or Path(stored).suffix.lower() != ".wav":
        raise ValueError("missing_wav")
    settings = orchestrator._settings
    if settings.backend_use_storage:
        from src.backend.songs import owned_job_path
        if owned_job_path(stored, user_id=job["uid"], session_id=job["sessionId"],
                          job_id=child["jobId"]) is None:
            raise ValueError("missing_wav")
        data = await asyncio.to_thread(download_bytes, settings.storage_bucket, stored)
    else:
        candidate = Path(stored)
        path = (candidate if candidate.is_absolute() else settings.project_root / candidate).resolve()
        if not path.is_relative_to(orchestrator._sessions.session_dir(job["sessionId"]).resolve()):
            raise ValueError("missing_wav")
        data = path.read_bytes()
    local = work_dir / f"take-{len(list(work_dir.glob('take-*')))}.wav"
    local.write_bytes(data)
    return local, data


def _midi_key(expanded: bool) -> str:
    return "instrumental_midi_expanded_path" if expanded else "instrumental_midi_original_path"


def _has_instrument_parts(score: dict) -> bool:
    return any(part.get("eligible")
               for part in (score.get("performance_midi") or {}).get("instrumental_parts") or [])


async def _midi(job: dict, snapshot: dict, orchestrator: Any, *,
                private_dir: Path | None = None) -> Path:
    files = snapshot.get("files") or {}
    expanded = bool((job.get("choices") or {}).get("repeats"))
    stored = files.get(_midi_key(expanded))
    if not isinstance(stored, str) or Path(stored).suffix.lower() not in {".mid", ".midi"}:
        raise ValueError("missing_midi")
    stored_path = Path(stored)
    session_dir = orchestrator._sessions.session_dir(job["sessionId"])
    path = session_dir / stored_path.name
    if private_dir is not None:
        settings = orchestrator._settings
        if settings.backend_use_storage:
            # Read the published object for this score, not a cached file with the same name.
            path = private_dir / stored_path.name
        else:
            path = (stored_path if stored_path.is_absolute() else
                    settings.project_root / stored_path).resolve()
            if not path.is_relative_to(session_dir.resolve()) or not path.is_file():
                raise ValueError("missing_midi")
            return path
    restored = await orchestrator.restore_instrumental_midi(
        user_id=job["uid"], session_id=job["sessionId"], files=files,
        kind="expanded" if expanded else "written", local_path=path)
    if not restored:
        raise ValueError("missing_midi")
    return path


def _credit_file(voice: str, voice_name: str) -> tuple[str, bytes]:
    engine = voicebank_cache.get_manifest_voicebank_metadata(voice).get("engine")
    if engine == "chimera_soulx":
        from src.chimera.catalog import ROOT
        return "CHIMERA-SoulX.txt", (ROOT / "CHIMERA-LICENSE").read_bytes() + b"\n" + (
            ROOT.parent / "soulx" / "NOTICES.txt").read_bytes()
    if engine == "chimera":
        from src.chimera.catalog import ROOT
        return "CHIMERA.txt", (ROOT / "CHIMERA-LICENSE").read_bytes()
    root = voicebank_cache._local_voicebanks_root()
    voice_dir = (root / voice).resolve()
    if not voice_dir.is_relative_to(root.resolve()) or "/" in voice or "\\" in voice:
        return "character.txt", f"Name: {voice_name}\n".encode()
    if voice_dir.is_dir():
        voice_dir = voicebank_cache.discover_voicebank_root(voice_dir) or voice_dir
    for extension in ("txt", "yaml"):
        path = voice_dir / f"character.{extension}"
        if path.is_file() and path.resolve().is_relative_to(root.resolve()):
            return path.name, path.read_bytes()
    try:
        text_dir = voicebank_cache.resolve_voicebank_text_path(voice)
        text_dir = voicebank_cache.discover_voicebank_root(text_dir) or text_dir
        for extension in ("txt", "yaml"):
            path = text_dir / f"character.{extension}"
            if path.is_file():
                return path.name, path.read_bytes()
    except Exception:
        pass
    return "character.txt", f"Name: {voice_name}\n".encode()


@dataclass(frozen=True)
class PackageTake:
    part_id: str
    name: str
    mode: str
    voice: str
    voice_name: str
    verse: str
    readme_name: str | None = None

    @property
    def mode_label(self) -> str:
        return "solfège" if self.mode == "solfege" else self.mode


def _package_voices(takes: list[PackageTake]) -> dict[str, str]:
    voices: dict[str, str] = {}
    for take in takes:
        if take.voice:
            voices.setdefault(take.voice, take.voice_name or take.voice)
    return voices


def _package_readme(title: str, song_info: Any, mode: str, repeats: bool,
                    takes: list[PackageTake]) -> bytes:
    verses = {take.verse for take in takes}
    shared_verse = len(verses) == 1
    lines = ["Sing All package", "1 Solo vocals: original WAV takes",
             "2 Part-dominant mixes: one voice ahead of instruments",
             "3 Full mixes: all voices and instruments",
             "4 Instrumentals: source MIDI", "5 Voicebank credits: voicebank authors",
             f"Title: {title}", *_song_info_lines(song_info, list(_package_voices(takes).values())),
             f"Modes: {mode}"]
    if shared_verse:
        lines.append(f"Verse: {next(iter(verses))}")
    lines.append("with repeats" if repeats else "as written")
    for take in takes:
        line = (f"Take: {take.readme_name or take.name} / "
                f"{take.voice_name or take.voice} / {take.mode_label}")
        lines.append(line if shared_verse else f"{line} / verse {take.verse}")
    return ("\n".join(lines) + "\n").encode()


def _package_take(item: dict, row: dict, verse: Any) -> PackageTake:
    part_id = str(row.get("partId") or item["rowId"])
    return PackageTake(part_id, str(row.get("name") or part_id), item["mode"],
                       str(row.get("voice") or ""), str(row.get("voiceName") or ""),
                       str(verse), str(row.get("name") or item["rowId"]))


def _write_archive(zip_file: Path, title: str, readme: bytes,
                   takes: list[tuple[PackageTake, bytes]],
                   mixes: list[tuple[PlannedMix, Path]], midi: Path | None) -> list[dict]:
    root = f"{title} - Sing All"
    files: list[dict] = []
    with zipfile.ZipFile(zip_file, "w") as archive:
        def add(name: str, data: bytes, kind: str, mode: str | None = None,
                part_id: str | None = None, *, stored: bool = False) -> None:
            archive.writestr(f"{root}/{name}", data,
                             compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
            files.append({"name": name, "kind": kind, "mode": mode, "partId": part_id})

        for take, original in takes:
            name = _file_part_name(take.name, take.part_id)
            add(f"1 Solo vocals/{name} ({take.mode_label}).wav", original,
                "solo", take.mode, take.part_id, stored=True)
        for mix, output in mixes:
            folder = "3 Full mixes" if mix.kind == "full" else "2 Part-dominant mixes"
            add(f"{folder}/{mix.file_name}", output.read_bytes(),
                "full_mix" if mix.kind == "full" else "part_mix",
                mix.mode, mix.part_id, stored=True)
        if midi:
            add(f"4 Instrumentals/{title}.mid", midi.read_bytes(), "midi")
        for voice, voice_name in sorted(_package_voices([take for take, _ in takes]).items()):
            credit_name, credit = _credit_file(voice, voice_name)
            add(f"5 Voicebank credits/{_safe_name(voice_name)}/{credit_name}", credit, "credits")
        add("README.txt", readme, "readme")
    return files


def _mix_level(kind: str) -> float:
    return FULL_INSTRUMENTS_DB if kind == "full" else PART_DOMINANT_INSTRUMENTS_DB


async def _write_mix(mix: PlannedMix, vocals: list[Stem], instruments: np.ndarray | None,
                     rate: int, path: Path, reverb: ReverbSetting = DRY) -> dict:
    audio, stats = await asyncio.to_thread(
        balanced_mix, vocals, instruments, _mix_level(mix.kind), rate, reverb)
    await asyncio.to_thread(write_mp3, audio, rate, path)
    return stats


def score_origin(job: dict) -> float:
    return float((job.get("audioTrack") or {}).get("score_zero_seconds") or 0)


def align_audio(audio: np.ndarray, rate: int, delay: float) -> np.ndarray:
    frames = round(delay * rate)
    return np.pad(audio, [(frames, 0)] + [(0, 0)] * (audio.ndim - 1)) if frames else audio


def aligned_wav(original: bytes, delay: float) -> bytes:
    if not delay:
        return original
    import io
    import soundfile as sf
    with sf.SoundFile(io.BytesIO(original)) as source:
        buf = io.BytesIO()
        data = align_audio(source.read(dtype="float32"), source.samplerate, delay)
        sf.write(buf, data, source.samplerate, format="WAV", subtype=source.subtype)
        return buf.getvalue()


def timing_note(origin: float) -> bytes:
    return f"Audio score zero is at {origin:g} s. Start the source MIDI there.\n".encode() if origin else b""


async def _decode_take(path: Path, rate: int | None) -> tuple[np.ndarray, int]:
    audio, source_rate = await asyncio.to_thread(_read_wav, path)
    target_rate = rate if rate is not None else source_rate
    return await asyncio.to_thread(_resample, audio, source_rate, target_rate), target_rate


async def run_package(job_id: str, orchestrator: Any) -> None:
    """Build one deterministic package; only the package submap is written."""
    package: dict[str, Any] = {}
    error_code = "package_failed"
    try:
        job = await asyncio.to_thread(sing_all_store.load, job_id)
        if not job:
            return
        takes = [item for item in job.get("items") or []
                 if item.get("type") == "take" and item.get("status") == "done"]
        if not takes:
            now = datetime.now(timezone.utc)
            package = {"state": "failed", "error": "no_takes",
                       "mixes": {"done": 0, "total": 0},
                       "startedAt": now, "updatedAt": now}
            await asyncio.to_thread(_package_write, job_id, package)
            return
        rows = {str(row.get("rowId")): row for row in job.get("rows") or []}
        snapshot = await orchestrator._sessions.get_snapshot(job["sessionId"], job["uid"])
        score = snapshot.get("score_summary") or {}
        has_instrument_parts = (
            job.get("instrumentalsAvailable") is not False and _has_instrument_parts(score)
        )
        sounds = track_sounds(score) if has_instrument_parts else []
        title = _safe_name(job.get("title"))
        root = f"{title} - Sing All"
        settings = orchestrator._settings
        base = (f"singAll/{job['uid']}/{job_id}" if settings.backend_use_storage else
                str(orchestrator._sessions.session_dir(job["sessionId"]) / "singAll" / job_id))
        with tempfile.TemporaryDirectory(prefix="sing-all-package-") as tmp:
            work_dir = Path(tmp)
            records: list[tuple[dict, dict, bytes, Stem]] = []
            rate: int | None = None
            children = {}
            for item in takes:
                children[item["childJobId"]] = await asyncio.to_thread(
                    orchestrator._job_store.get_job, item["childJobId"])
            origin = max(score_origin(child or {}) for child in children.values())
            for item in takes:
                child = children[item["childJobId"]]
                if not child:
                    raise ValueError("missing_wav")
                child = {**child, "jobId": item["childJobId"]}
                error_code = "missing_wav"
                local, original = await _take_wav(child, job, orchestrator, work_dir)
                audio, rate = await _decode_take(local, rate)
                delay = origin - score_origin(child)
                original = await asyncio.to_thread(aligned_wav, original, delay)
                audio = align_audio(audio, rate, delay)
                row = rows.get(str(item.get("rowId"))) or {}
                records.append((item, row, original, Stem(str(row.get("name") or item["rowId"]), audio)))
            assert rate is not None
            midi = await _midi(job, snapshot, orchestrator) if has_instrument_parts else None
            instruments = None
            if midi and any(sound is not None for sound in sounds):
                error_code = "render_failed"
                instruments = await asyncio.to_thread(
                    render_instruments, midi, Path(settings.sing_all_soundfont_path), rate, sounds)
            if instruments is not None:
                instruments = align_audio(instruments, rate, origin)
            refs = [TakeRef(str(row.get("partId") or item["rowId"]),
                            str(row.get("name") or item["rowId"]), item["mode"])
                    for item, row, _, _ in records]
            planned = plan_mixes(refs, (job.get("choices") or {}).get("mixes") or "none",
                                 any(sound is not None for sound in sounds))
            started = datetime.now(timezone.utc)
            package = {"state": "mixing", "mixes": {"done": 0, "total": len(planned)},
                       "startedAt": started, "updatedAt": started}
            await asyncio.to_thread(_package_write, job_id, package)
            error_code = "mix_failed"
            # The balance between the voices in each mode sung, mixes or not: the Song's
            # player opens each mode's tracks at it.
            balances = []
            for mode in ("lyrics", "solfege"):
                full_vocals = [stem for item, _, _, stem in records if item["mode"] == mode]
                if full_vocals:
                    _, balance = await asyncio.to_thread(
                        balanced_mix, full_vocals, instruments, FULL_INSTRUMENTS_DB, rate)
                    balances.append({"mode": mode, "stats": balance})
            mix_outputs: list[tuple[Any, Path]] = []
            mix_stats: list[dict] = []
            for mix in planned:
                selected = [stem for item, row, _, stem in records
                            if item["mode"] == mix.mode and
                            (mix.kind == "full" or str(row.get("partId") or item["rowId"]) == mix.part_id)]
                if mix.kind == "part":
                    selected = selected[:1]
                output = work_dir / mix.file_name
                stats = await _write_mix(mix, selected, instruments, rate, output)
                mix_outputs.append((mix, output))
                mix_stats.append({"file_name": mix.file_name, **stats})
                package["mixes"]["done"] += 1
                package["updatedAt"] = datetime.now(timezone.utc)
                await asyncio.to_thread(_package_write, job_id, package)
            package.update(state="zipping", updatedAt=datetime.now(timezone.utc))
            await asyncio.to_thread(_package_write, job_id, package)
            choices = job.get("choices") or {}
            archive_takes = [(_package_take(item, row, choices.get("verse", "")), original)
                             for item, row, original, _ in records]
            readme = _package_readme(
                job.get("title") or title, snapshot.get("song_info"), choices.get("mode", ""),
                bool(choices.get("repeats")), [take for take, _ in archive_takes])
            zip_file = work_dir / "package.zip"
            files = await asyncio.to_thread(
                _write_archive, zip_file, title, readme + timing_note(origin), archive_takes, mix_outputs, midi)
            error_code = "upload_failed"
            for mix, output in mix_outputs:
                path = f"{base}/mixes/{mix.file_name}"
                if settings.backend_use_storage:
                    await asyncio.to_thread(upload_file, settings.storage_bucket, output,
                                            path, "audio/mpeg")
                else:
                    target = Path(path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(output.read_bytes())
            zip_path = f"{base}/{root}.zip"
            if settings.backend_use_storage:
                await asyncio.to_thread(upload_file, settings.storage_bucket, zip_file,
                                        zip_path, "application/zip")
            else:
                target = Path(zip_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zip_file.read_bytes())
            package.update(state="done", zipPath=zip_path, files=files,
                           stats={"rate": rate, "mixes": mix_stats, "balances": balances},
                           updatedAt=datetime.now(timezone.utc))
            await asyncio.to_thread(_package_write, job_id, package)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) in {"no_takes", "missing_wav", "missing_midi"}:
            error_code = str(exc)
        package = {"state": "failed", "error": f"{error_code}:{type(exc).__name__}",
                   "mixes": package.get("mixes") or {"done": 0, "total": 0},
                   "startedAt": package.get("startedAt") or datetime.now(timezone.utc),
                   "updatedAt": datetime.now(timezone.utc)}
        await asyncio.to_thread(_package_write, job_id, package)
    finally:
        if package:
            # Waited for: in the package job the process ends right after this returns.
            await orchestrator._enqueue_sing_all_reconcile(job_id, wait=True)


async def _start_package(settings: Any, env_key: str, identifier: str, worker: Any) -> None:
    """Start an inline package task or one Cloud Run Job execution."""
    if settings.sing_all_package_transport == "inline":
        from src.backend.main import app
        task = asyncio.create_task(worker(identifier, app.state.orchestrator))
        _package_tasks.add(task)
        task.add_done_callback(_package_tasks.discard)
        return
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession

    def start() -> None:
        credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        response = AuthorizedSession(credentials).post(
            f"https://run.googleapis.com/v2/{settings.sing_all_package_job}:run",
            json={"overrides": {"containerOverrides": [{"env": [
                {"name": env_key, "value": identifier},
            ]}]}}, timeout=30)
        response.raise_for_status()

    await asyncio.to_thread(start)


async def start_package(job_id: str, settings: Any) -> None:
    await _start_package(settings, "SING_ALL_JOB_ID", job_id, run_package)


async def _main() -> None:
    from src.backend.main import app

    async with app.router.lifespan_context(app):
        export_id = os.environ.get("SONG_ZIP_EXPORT_ID")
        if export_id:
            from src.backend.song_zip import run_song_zip

            await run_song_zip(export_id, app.state.orchestrator)
        else:
            await run_package(os.environ["SING_ALL_JOB_ID"], app.state.orchestrator)


if __name__ == "__main__":
    asyncio.run(_main())
