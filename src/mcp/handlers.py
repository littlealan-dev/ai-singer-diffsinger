from __future__ import annotations

"""MCP tool handlers that bridge JSON-RPC calls to backend APIs."""

import base64
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from src.api import (
    add_solfege_lyric_verse,
    get_voicebank_info,
    list_voicebanks,
    parse_score,
    preprocess_voice_parts,
    save_audio,
    synthesize,
    modify_solfege_settings,
    regenerate_solfege_verses,
)
from src.backend.progress import write_progress
from src.backend.job_store import JobStore
from src.backend.firebase_app import initialize_firebase_app
from src.api.voicebank_cache import (
    get_manifest_voicebank_metadata,
    resolve_manifest_synthesis_control_defaults,
)
from src.api.score import score_duration_seconds
from src.mcp.resolve import (
    resolve_optional_path,
    resolve_project_path,
    resolve_voicebank_id,
    resolve_voicebank_text_id,
)
from src.musicxml.hidden_notation import visible_notes


class InvalidMusicXmlError(ValueError):
    """Raised when parse_score cannot parse the supplied score artifact."""

    code = "invalid_musicxml"
    retryable = False
    user_message = (
        "Uploaded file is not valid MusicXML. Please export a MusicXML score and try again."
    )


def _strip_path(info: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of voicebank info without the filesystem path."""
    info = dict(info)
    info.pop("path", None)
    return info


def handle_parse_score(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle parse_score tool calls."""
    file_path = resolve_project_path(params["file_path"])
    return _parse_musicxml(file_path, params)


def handle_reparse(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle reparse tool calls for direct MCP usage."""
    file_path_param = params.get("file_path")
    if not isinstance(file_path_param, str) or not file_path_param.strip():
        raise ValueError("reparse requires file_path for direct MCP calls.")
    file_path = resolve_project_path(file_path_param)
    return _parse_musicxml(file_path, params)


def _parse_musicxml(file_path: Path, params: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize every parser exception to one non-retryable tool error."""
    try:
        return parse_score(
            file_path,
            part_id=params.get("part_id"),
            part_index=params.get("part_index"),
            verse_number=params.get("verse_number"),
            lyric_selection=params.get("lyric_selection"),
            expand_repeats=params.get("expand_repeats", False),
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "parse_score_invalid_musicxml path=%s error_type=%s error=%s",
            file_path,
            type(exc).__name__,
            exc,
        )
        raise InvalidMusicXmlError(InvalidMusicXmlError.user_message) from exc


def handle_add_solfege_lyric_verse(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle deterministic solfege verse generation."""
    source_path = resolve_project_path(params["source_musicxml_path"])
    output_path = resolve_project_path(params["output_musicxml_path"])
    return add_solfege_lyric_verse(
        source_path,
        output_path,
        part_ids=[str(part_id) for part_id in params["parts"]],
        settings=params.get("settings"),
    )


def handle_modify_solfege_settings(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle rewriting every generated solfege verse."""
    source_path = resolve_project_path(params["source_musicxml_path"])
    output_path = resolve_project_path(params["output_musicxml_path"])
    settings = dict(params.get("settings") or {})
    if params.get("system") is not None:
        settings["system"] = params["system"]
    if params.get("mode") is not None:
        settings["mode"] = params["mode"]
    return modify_solfege_settings(
        source_path,
        output_path,
        settings=settings,
        selected_verse_number=params.get("selected_verse_number"),
        selected_lyric_selection=params.get("selected_lyric_selection"),
    )


def handle_replace_birthday_name(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle writing a name into the Happy Birthday demo's placeholder."""
    from src.api.birthday_name import replace_birthday_name

    return replace_birthday_name(
        resolve_project_path(params["source_musicxml_path"]),
        resolve_project_path(params["output_musicxml_path"]),
        name=params.get("name"),
        sung_text=params.get("sung_text"),
        # The name check reads the voicebank's dictionary, not its models.
        voicebank_path=resolve_voicebank_text_id(params["voicebank"]),
        selected_verse_number=params.get("selected_verse_number"),
        selected_lyric_selection=params.get("selected_lyric_selection"),
    )


def handle_regenerate_solfege_verses(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle regenerating generated solfege verses after a part's notes changed."""
    return regenerate_solfege_verses(
        resolve_project_path(params["source_musicxml_path"]),
        resolve_project_path(params["output_musicxml_path"]),
        part_ids=list(params.get("part_ids") or []),
        settings=dict(params.get("settings") or {}),
        selected_verse_number=params.get("selected_verse_number"),
        selected_lyric_selection=params.get("selected_lyric_selection"),
    )


def handle_preprocess_voice_parts(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle preprocess_voice_parts tool calls."""
    score = params.get("score")
    if not isinstance(score, dict):
        raise ValueError("score is required and must be an object")
    request = params.get("request")
    if not isinstance(request, dict):
        return {
            "status": "action_required",
            "action": "preprocessing_plan_required",
            "code": "preprocessing_plan_required",
            "message": "preprocess_voice_parts requires request.plan as an object.",
        }

    if "voice_id" in params or "voice_id" in request:
        return {
            "status": "action_required",
            "action": "deprecated_voice_id_input",
            "code": "deprecated_voice_id_input",
            "message": (
                "Deprecated voice_id is not accepted for preprocess_voice_parts. "
                "Use request.plan.targets[].source.voice_part_id."
            ),
        }

    plan = request.get("plan")
    if not isinstance(plan, dict):
        return {
            "status": "action_required",
            "action": "preprocessing_plan_required",
            "code": "preprocessing_plan_required",
            "message": "preprocess_voice_parts requires request.plan as an object.",
        }

    return preprocess_voice_parts(score, request={"plan": plan})


def handle_save_audio(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle save_audio tool calls and return base64 audio."""
    output_path = resolve_project_path(params["output_path"])
    result = save_audio(
        params["waveform"],
        output_path,
        sample_rate=params.get("sample_rate", 44100),
        format=params.get("format", "mp3"),
        mp3_bitrate=params.get("mp3_bitrate", "256k"),
    )
    # Read the saved audio and return it inline as base64.
    audio_bytes = Path(result["path"]).read_bytes()
    return {
        "audio_base64": base64.b64encode(audio_bytes).decode("ascii"),
        "duration_seconds": result["duration_seconds"],
        "sample_rate": result["sample_rate"],
    }


def handle_synthesize(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle synthesize tool calls and wire optional progress updates."""
    score = params.get("score")
    lyric_selection = params.get("lyric_selection")
    if not isinstance(score, dict):
        raise ValueError("score is required and must be an object.")
    if not isinstance(lyric_selection, dict) or not all(
        isinstance(lyric_selection.get(key), str) for key in ("id", "number", "name")
    ):
        raise ValueError("synthesize requires lyric_selection with string id, number, and name.")
    if score.get("selected_lyric_selection") != lyric_selection:
        raise ValueError(
            "score does not match the requested lyric_selection; reparse the exact lyric line first."
        )
    expand_repeats = params.get("expand_repeats", False)
    if not isinstance(expand_repeats, bool):
        raise ValueError("expand_repeats must be a boolean.")
    voicebank_id = params["voicebank"]
    voicebank_metadata = get_manifest_voicebank_metadata(voicebank_id)
    pitch_expression = float(voicebank_metadata.get("pitch_expression", 1.0))
    control_defaults = resolve_manifest_synthesis_control_defaults(voicebank_id)
    airiness = params.get("airiness", control_defaults["airiness"])
    intensity = params.get("intensity", control_defaults.get("intensity", 0.5))
    clarity = params.get("clarity", control_defaults["clarity"])
    gender = params.get("gender", control_defaults["gender"])
    voicebank_path = resolve_voicebank_id(voicebank_id)
    part_index = _resolve_part_index(
        params.get("score", {}),
        part_id=params.get("part_id"),
        part_index=params.get("part_index"),
    )
    progress_path = params.get("progress_path")
    progress_job_id = params.get("progress_job_id")
    progress_callback = None
    stop_check = None
    pass_stop_point = None
    if progress_path:
        # File-based progress updates.
        resolved_progress = resolve_project_path(progress_path)

        def progress_callback(step: str, message: str, progress: float) -> None:
            write_progress(
                resolved_progress,
                {
                    "status": "running",
                    "step": step,
                    "message": message,
                    "progress": progress,
                    "job_id": progress_job_id,
                },
                expected_job_id=progress_job_id,
            )
    elif progress_job_id:
        # Firestore-backed progress updates.
        initialize_firebase_app()
        job_store = JobStore()

        def stop_check(stage: str) -> bool:
            try:
                job = job_store.get_job(progress_job_id)
                return bool(job and job.get("status") == "cancelled")
            except Exception:
                logging.getLogger(__name__).exception(
                    "synthesis_stop_check_failed stage=%s job_id=%s", stage, progress_job_id
                )
                return False

        def pass_stop_point() -> bool:
            try:
                if job_store.get_job(progress_job_id) is None:
                    return True
                return job_store.pass_stop_point(progress_job_id)
            except Exception:
                logging.getLogger(__name__).exception(
                    "synthesis_stop_point_failed job_id=%s", progress_job_id
                )
                return True

        def progress_callback(step: str, message: str, progress: float) -> None:
            job_store.update_job_progress(
                progress_job_id,
                status="running",
                step=step,
                message=message,
                progress=progress,
            )

    result = synthesize(
        params["score"],
        voicebank_path,
        part_index=part_index,
        voice_id=params.get("voice_id"),
        voice_part_id=params.get("voice_part_id"),
        allow_lyric_propagation=bool(params.get("allow_lyric_propagation", False)),
        source_voice_part_id=params.get("source_voice_part_id"),
        source_part_index=params.get("source_part_index"),
        language=params.get("language", "en"),
        voice_color=params.get("voice_color"),
        articulation=params.get("articulation", 0.0),
        airiness=airiness,
        intensity=intensity,
        clarity=clarity,
        gender=gender,
        pitch_expression=pitch_expression,
        solfege_pronunciation_patch=params.get(
            "solfege_pronunciation_patch", False
        ),
        require_solfege_lyrics=params.get("require_solfege_lyrics", False),
        expand_repeats=expand_repeats,
        device=device,
        progress_callback=progress_callback,
        stop_check=stop_check,
        pass_stop_point=pass_stop_point,
    )
    waveform = result.get("waveform")
    if hasattr(waveform, "tolist"):
        result = dict(result)
        result["waveform"] = waveform.tolist()
    return result


def _resolve_part_index(
    score: Dict[str, Any],
    *,
    part_id: Optional[str],
    part_index: Optional[int],
) -> int:
    """Resolve the target part index from score metadata."""
    parts = score.get("parts") or []
    if part_id is not None:
        for idx, part in enumerate(parts):
            if part.get("part_id") == part_id:
                return idx
        # Orchestration resolves parser-visible IDs to the active score's
        # execution index when the active score retains raw MusicXML IDs.
        if part_index is None:
            raise ValueError(f"part_id not found in score: {part_id}")
    if part_index is not None:
        return part_index
    for idx, part in enumerate(parts):
        notes = visible_notes(part.get("notes"))
        if any(note.get("lyric") for note in notes):
            return idx
    return 0


def handle_list_voicebanks(params: Dict[str, Any], device: str) -> Any:
    """Handle list_voicebanks tool calls."""
    search_path = params.get("search_path")
    resolved_search = resolve_optional_path(search_path)
    voicebanks = list_voicebanks(resolved_search) if resolved_search else list_voicebanks()
    return voicebanks


def handle_get_voicebank_info(params: Dict[str, Any], device: str) -> Dict[str, Any]:
    """Handle get_voicebank_info tool calls."""
    info = get_voicebank_info(params["voicebank"])
    return _strip_path(info)


def _calculate_score_duration(
    score: Dict[str, Any], *, expand_repeats: bool = False
) -> float:
    """Calculate default playback duration in seconds.

    Canonical parsed scores carry a precomputed linear-performance variant. The
    caller selects whether to estimate the written notation or played order.
    """
    if expand_repeats:
        expanded_score = score.get("expanded_score")
        if isinstance(expanded_score, dict):
            score = expanded_score
    return score_duration_seconds(score)


HANDLERS = {
    "parse_score": handle_parse_score,
    "reparse": handle_reparse,
    "add_solfege_lyric_verse": handle_add_solfege_lyric_verse,
    "modify_solfege_settings": handle_modify_solfege_settings,
    "regenerate_solfege_verses": handle_regenerate_solfege_verses,
    "replace_birthday_name": handle_replace_birthday_name,
    "preprocess_voice_parts": handle_preprocess_voice_parts,
    "save_audio": handle_save_audio,
    "synthesize": handle_synthesize,
    "list_voicebanks": handle_list_voicebanks,
    "get_voicebank_info": handle_get_voicebank_info,
}
