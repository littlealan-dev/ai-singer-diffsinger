"""Voice part analysis and preprocessing helpers for compact multi-voice scores."""

from __future__ import annotations

import bisect
import os
import re
import json
import hashlib
import math
import tempfile
import threading
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET
from src.api.voice_part_lint_rules import get_lint_rule_spec, get_postflight_validation_spec
from src.mcp.logging_utils import get_logger
from src.musicxml.lyric_syllables import join_syllables, note_syllables
from src.musicxml.part_reference import resolve_part_reference
from src.musicxml.solfege import GENERATED_LYRIC_NAME
from src.musicxml.hidden_notation import visible_notes

VOICE_PART_STATUSES = {
    "ready",
    "ready_with_warnings",
    "action_required",
    "error",
}
VALID_PLAN_ACTION_TYPES = {
    "split_voice_part",
    "propagate_lyrics",
    "duplicate_section_to_all_voice_parts",
}
VALID_SPLIT_SHARED_NOTE_POLICIES = {
    "duplicate_to_all",
    "assign_primary_only",
}
VALID_PROPAGATION_STRATEGIES = {
    "strict_onset",
    "overlap_best_match",
    "syllable_flow",
    "staff_line",
}
VALID_PROPAGATION_POLICIES = {
    "fill_missing_only",
    "replace_all",
    "preserve_existing",
}
VALID_TIMELINE_SECTION_MODES = {"rest", "derive"}
VALID_TIMELINE_DECISION_TYPES = {
    "EXTRACT_FROM_VOICE",
    "SPLIT_CHORDS_SELECT_NOTES",
    "COPY_UNISON_SECTION",
    "INSERT_RESTS",
    "DROP_NOTES_IF_NEEDED",
}
PUBLIC_TIMELINE_METHODS = {"trivial", "ranked"}
# Deprecated internal-only methods kept for compatibility with repair paths.
INTERNAL_TIMELINE_METHODS = {"A", "B"}
VALID_TIMELINE_METHODS = PUBLIC_TIMELINE_METHODS | INTERNAL_TIMELINE_METHODS
VALID_RANK_FALLBACKS = {"greedy", "skip"}
_ARTIFACT_LOCKS_GUARD = threading.Lock()
_ARTIFACT_LOCKS: Dict[str, threading.Lock] = {}
_TRANSFORM_ARTIFACT_INDEX: Dict[str, Dict[str, Any]] = {}
MUSICXML_APPEND_FAILED_ACTION = "musicxml_append_failed"

logger = get_logger(__name__)


class MusicXmlAppendError(Exception):
    """A derived lane could not be written into the source MusicXML."""
_DERIVED_STEM_SUFFIX_RE = re.compile(r"\.derived_[0-9a-f]{10}$")
# The parser (music21) names each staff of a multi-staff part "<part id>-Staff<n>".
_SPLIT_STAFF_PART_ID_RE = re.compile(r"-Staff(\d+)$")
_SOLFEGE_TOKENS = frozenset(
    {
        "do", "di", "ra", "re", "ri", "me", "mi", "fa", "fi", "se",
        "so", "sol", "si", "le", "la", "li", "te", "ti",
    }
)


def _lint_finding(
    rule: str,
    *,
    severity: str = "error",
    failing_attributes: Optional[Dict[str, Any]] = None,
    **payload: Any,
) -> Dict[str, Any]:
    spec = get_lint_rule_spec(rule)
    rendered_message = spec.message_template
    if spec.message_template:
        try:
            rendered_message = spec.message_template.format(**(failing_attributes or {}))
        except Exception:
            rendered_message = spec.message_template
    finding: Dict[str, Any] = {
        "rule": spec.code,
        "rule_name": spec.name,
        "rule_severity": spec.severity,
        "rule_domain": spec.domain,
        "rule_definition": spec.definition,
        "fail_condition": spec.fail_condition,
        "suggestion": spec.suggestion,
        "severity": severity,
        "message": rendered_message,
    }
    if failing_attributes:
        finding["failing_attributes"] = failing_attributes
    finding.update(payload)
    return finding


def _postflight_finding(
    rule: str,
    *,
    failing_attributes: Optional[Dict[str, Any]] = None,
    **payload: Any,
) -> Dict[str, Any]:
    spec = get_postflight_validation_spec(rule)
    rendered_message = spec.message_template
    if spec.message_template:
        try:
            rendered_message = spec.message_template.format(**(failing_attributes or {}))
        except Exception:
            rendered_message = spec.message_template
    finding: Dict[str, Any] = {
        "rule": spec.code,
        "rule_name": spec.name,
        "rule_definition": spec.definition,
        "fail_condition": spec.fail_condition,
        "suggestion": spec.suggestion,
        "severity": spec.severity,
        "domain": spec.domain,
        "message": rendered_message,
    }
    if failing_attributes:
        finding["failing_attributes"] = failing_attributes
    finding.update(payload)
    return finding


def _is_countable_sung_note(note: Dict[str, Any]) -> bool:
    """Return True when a note should participate in pre/postflight checks."""
    if note.get("is_rest"):
        return False
    duration = note.get("duration_beats")
    if duration is None:
        return True
    try:
        return float(duration) > 0.0
    except (TypeError, ValueError):
        return True


def _staff_scope_key(note: Dict[str, Any]) -> str:
    staff = note.get("staff")
    return str(staff).strip() if staff not in {None, ""} else "1"


def analyze_score_voice_parts(
    score: Dict[str, Any], *, verse_number: Optional[str | int] = None
) -> Dict[str, Any]:
    """Return multi-voice and missing-lyric signals for parsed score data."""
    parts = score.get("parts") or []
    all_sources = _collect_all_lyric_source_options(score)
    normalized_verse = _normalize_verse_number(verse_number)
    part_signals: List[Dict[str, Any]] = []
    analysis_parts: List[Dict[str, Any]] = []
    for idx, part in enumerate(parts):
        full = _analyze_part_voice_parts(part, idx)
        measure_coverage = _build_measure_lyric_coverage(part, full["voice_parts"])
        measure_spans = _build_voice_part_measure_spans(part, full["voice_parts"])
        voice_id_map = _build_voice_part_voice_id_map(full["voice_parts"])
        source_hints = _build_source_candidate_hints(
            score,
            target_part_index=idx,
            voice_parts=full["voice_parts"],
        )
        part_region_indices = _build_part_region_indices(part, full["voice_parts"])
        part_signals.append(
            {
                "part_index": full["part_index"],
                "part_id": full["part_id"],
                "part_name": full["part_name"],
                "multi_voice_part": full["multi_voice_part"],
                "has_same_voice_simultaneous_notes": full["has_same_voice_simultaneous_notes"],
                "missing_lyric_voice_parts": full["missing_lyric_voice_parts"],
                "has_missing_lyric_voice_parts": len(full["missing_lyric_voice_parts"]) > 0,
                # A voice without words needs a split only when the score has words to copy.
                "is_potentially_complex_for_preprocess": bool(full["multi_voice_part"])
                or (len(full["missing_lyric_voice_parts"]) > 0 and bool(all_sources)),
                "lyric_source_candidates": all_sources,
                "measure_lyric_coverage": measure_coverage,
                "voice_part_measure_spans": measure_spans,
                "voice_part_id_to_source_voice_id": voice_id_map,
                "source_candidate_hints": source_hints,
                "part_region_indices": part_region_indices,
                "verse_number": normalized_verse,
            }
        )
        analysis_parts.append(
            {
                "part_index": full["part_index"],
                "part_id": full["part_id"],
                "part_name": full["part_name"],
                "voice_parts": full["voice_parts"],
                "measure_lyric_coverage": measure_coverage,
                "voice_part_measure_spans": measure_spans,
                "voice_part_id_to_source_voice_id": voice_id_map,
                "section_source_candidate_hints": source_hints,
                "part_region_indices": part_region_indices,
            }
        )

    return {
        "analysis_version": "v2",
        "requested_verse_number": normalized_verse,
        "has_multi_voice_parts": any(p["multi_voice_part"] for p in part_signals),
        "has_missing_lyric_voice_parts": any(
            len(p["missing_lyric_voice_parts"]) > 0 for p in part_signals
        ),
        "has_lyric_sources": bool(all_sources),
        "parts": part_signals,
        "full_score_analysis": {
            "parts": analysis_parts,
            "status_taxonomy": sorted(VOICE_PART_STATUSES),
        },
    }


def _build_part_region_indices(
    part: Dict[str, Any], voice_parts: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    notes = visible_notes(part.get("notes"))
    by_voice_part_id = {str(vp["voice_part_id"]): str(vp["source_voice_id"]) for vp in voice_parts}
    bars = _part_bars(part)

    # Regions where multiple notes start at the same offset for the same source voice.
    chord_measures: set[int] = set()
    grouped: Dict[Tuple[str, int, float], int] = {}
    staff_grouped: Dict[Tuple[str, int, float], int] = {}
    for note in notes:
        if not _is_countable_sung_note(note):
            continue
        voice = _voice_key(note.get("voice"))
        measure = int(note.get("measure_number") or 0)
        if not _has_bar(note):
            continue
        offset = round(float(note.get("offset_beats") or 0.0), 6)
        key = (voice, measure, offset)
        grouped[key] = grouped.get(key, 0) + 1
        staff_key = (_staff_scope_key(note), measure, offset)
        staff_grouped[staff_key] = staff_grouped.get(staff_key, 0) + 1
    for (_, measure, _), count in grouped.items():
        if count > 1:
            chord_measures.add(measure)

    source_density_by_voice: Dict[str, Dict[int, int]] = {}
    for (voice, measure, _), count in grouped.items():
        if count <= 0:
            continue
        density = source_density_by_voice.setdefault(voice, {})
        density[measure] = max(density.get(measure, 0), count)

    staff_density: Dict[str, Dict[int, int]] = {}
    for (staff_scope, measure, _), count in staff_grouped.items():
        density = staff_density.setdefault(staff_scope, {})
        density[measure] = max(density.get(measure, 0), count)

    default_voice_measures = sorted(
        {
            int(note.get("measure_number") or 0)
            for note in notes
            if _is_countable_sung_note(note)
            and _voice_key(note.get("voice")) == "_default"
            and _has_bar(note)
        }
    )

    per_voice_regions: Dict[str, List[Dict[str, Any]]] = {}
    for voice_part_id, source_voice in by_voice_part_id.items():
        active = sorted(
            {
                int(note.get("measure_number") or 0)
                for note in notes
                if _is_countable_sung_note(note)
                and _voice_key(note.get("voice")) == source_voice
                and _has_bar(note)
            }
        )
        active_set = set(active)
        regions: List[Dict[str, Any]] = []
        for rng in _collapse_measure_ranges([m for m in bars if m not in active_set]):
            regions.append(
                {
                    "status": "NO_MUSIC",
                    "start_measure": rng["start"],
                    "end_measure": rng["end"],
                }
            )
        source_density = source_density_by_voice.get(source_voice, {})
        needs_split = [m for m in active if source_density.get(m, 0) > 1]
        for rng in _collapse_measure_ranges(needs_split):
            regions.append(
                {
                    "status": "NEEDS_SPLIT",
                    "start_measure": rng["start"],
                    "end_measure": rng["end"],
                }
            )
        unassigned = [m for m in active if source_voice == "_default" or m in default_voice_measures]
        for rng in _collapse_measure_ranges(sorted(set(unassigned))):
            regions.append(
                {
                    "status": "UNASSIGNED_SOURCE",
                    "start_measure": rng["start"],
                    "end_measure": rng["end"],
                }
            )
        resolved = [m for m in active if m not in set(needs_split) and m not in set(unassigned)]
        for rng in _collapse_measure_ranges(resolved):
            regions.append(
                {
                    "status": "RESOLVED",
                    "start_measure": rng["start"],
                    "end_measure": rng["end"],
                }
            )
        regions.sort(key=lambda row: (int(row["start_measure"]), int(row["end_measure"]), str(row["status"])))
        per_voice_regions[voice_part_id] = regions

    return {
        "part_span": {
            "start_measure": bars[0] if bars else 0,
            "end_measure": bars[-1] if bars else 0,
        },
        "chord_regions": _collapse_measure_ranges(sorted(chord_measures)),
        "default_voice_regions": _collapse_measure_ranges(default_voice_measures),
        "target_resolution_by_voice_part": per_voice_regions,
        "source_voice_chord_density": {
            voice_part_id: {
                "has_same_voice_simultaneous_notes": any(count > 1 for count in source_density_by_voice.get(source_voice, {}).values()),
                "max_simultaneous_notes_by_measure": {
                    str(measure): count
                    for measure, count in sorted(source_density_by_voice.get(source_voice, {}).items())
                    if count > 1
                },
                "chord_ranges": _collapse_measure_ranges(
                    sorted(measure for measure, count in source_density_by_voice.get(source_voice, {}).items() if count > 1)
                ),
            }
            for voice_part_id, source_voice in by_voice_part_id.items()
        },
        "staff_scope_simultaneous_density": {
            staff_scope: {
                "max_simultaneous_notes": max(measure_density.values(), default=0),
                "max_simultaneous_notes_by_measure": {
                    str(measure): count
                    for measure, count in sorted(measure_density.items())
                    if count > 1
                },
                "simultaneous_ranges": _collapse_measure_ranges(
                    sorted(measure for measure, count in measure_density.items() if count > 1)
                ),
            }
            for staff_scope, measure_density in sorted(staff_density.items())
        },
    }


def _build_voice_part_measure_spans(
    part: Dict[str, Any], voice_parts: Sequence[Dict[str, Any]]
) -> Dict[str, List[Dict[str, int]]]:
    spans: Dict[str, List[Dict[str, int]]] = {}
    notes = visible_notes(part.get("notes"))
    for vp in voice_parts:
        voice_part_id = str(vp["voice_part_id"])
        voice_id = vp["source_voice_id"]
        selected = _select_part_notes_for_voice(notes, voice_id)
        measures = sorted(
            {
                int(note.get("measure_number") or 0)
                for note in selected
                if _has_bar(note)
            }
        )
        spans[voice_part_id] = _collapse_measure_ranges(measures)
    return spans


def _build_voice_part_voice_id_map(
    voice_parts: Sequence[Dict[str, Any]]
) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for vp in voice_parts:
        mapping[str(vp["voice_part_id"])] = str(vp["source_voice_id"])
    return mapping


def _collapse_measure_ranges(measures: Sequence[int]) -> List[Dict[str, int]]:
    if not measures:
        return []
    ranges: List[Dict[str, int]] = []
    start = measures[0]
    prev = measures[0]
    for measure in measures[1:]:
        if measure == prev + 1:
            prev = measure
            continue
        ranges.append({"start": start, "end": prev})
        start = measure
        prev = measure
    ranges.append({"start": start, "end": prev})
    return ranges


def preprocess_voice_parts(
    score: Dict[str, Any],
    *,
    request: Optional[Dict[str, Any]] = None,
    plan: Optional[Dict[str, Any]] = None,
    part_index: int = 0,
    voice_id: Optional[str] = None,
    voice_part_id: Optional[str] = None,
    allow_lyric_propagation: bool = False,
    source_voice_part_id: Optional[str] = None,
    source_part_index: Optional[int] = None,
    split_shared_note_policy: str = "duplicate_to_all",
    propagation_strategy: str = "strict_onset",
    propagation_policy: str = "fill_missing_only",
    verse_number: Optional[str | int] = "1",
    copy_all_verses: bool = False,
    section_overrides: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Preprocess score voice parts before synthesis.

    This is the primary entrypoint for voice-part preprocessing. It accepts
    either direct args (backward-compatible path) or a `request` payload with
    a normalized plan contract.
    """
    request_payload = request or {}
    if request is not None and not isinstance(request, dict):
        return _action_required(
            "invalid_plan_payload",
            "request must be an object.",
            code="invalid_plan_payload",
        )
    if request is not None:
        if "voice_id" in request_payload:
            return _action_required(
                "deprecated_voice_id_input",
                (
                    "Deprecated request.voice_id is not accepted. "
                    "Use request.plan.targets[].source.voice_part_id."
                ),
                code="deprecated_voice_id_input",
            )
        if "plan" not in request_payload and plan is None:
            return _action_required(
                "preprocessing_plan_required",
                "preprocess_voice_parts requires request.plan as an object.",
                code="preprocessing_plan_required",
            )

    if request_payload:
        if "part_index" in request_payload:
            part_index = int(request_payload.get("part_index", part_index))
        voice_id = request_payload.get("voice_id", voice_id)
        voice_part_id = request_payload.get("voice_part_id", voice_part_id)
        if "allow_lyric_propagation" in request_payload:
            allow_lyric_propagation = bool(
                request_payload.get("allow_lyric_propagation")
            )
        source_voice_part_id = request_payload.get(
            "source_voice_part_id", source_voice_part_id
        )
        if "source_part_index" in request_payload:
            source_part_raw = request_payload.get("source_part_index")
            source_part_index = (
                int(source_part_raw) if source_part_raw is not None else None
            )
        split_shared_note_policy = str(
            request_payload.get("split_shared_note_policy", split_shared_note_policy)
        )
        propagation_strategy = str(
            request_payload.get("propagation_strategy", propagation_strategy)
        )
        propagation_policy = str(
            request_payload.get("propagation_policy", propagation_policy)
        )
        verse_number = request_payload.get("verse_number", verse_number)
        copy_all_verses = bool(request_payload.get("copy_all_verses", copy_all_verses))
        if "section_overrides" in request_payload:
            section_overrides = request_payload.get("section_overrides") or []
        if "plan" in request_payload:
            plan = request_payload.get("plan")

    if plan is not None:
        parsed = parse_voice_part_plan(plan, score=score)
        if not parsed["ok"]:
            return parsed["error"]
        resolved = _resolve_plan_output_lanes(score, parsed["plan"])
        if not resolved["ok"]:
            return resolved["error"]
        try:
            result = _execute_preprocess_plan(score, resolved["plan"])
        except MusicXmlAppendError as exc:
            return _musicxml_append_error(exc)
        # Return the canonical plan that passed parsing so callers can retain an
        # authoritative execution record separately from the model's raw request.
        result["execution_plan"] = deepcopy(resolved["plan"])
        return result

    normalized_voice_part_id = _normalize_voice_part_id(
        voice_part_id=voice_part_id,
        voice_id=voice_id,
    )
    if split_shared_note_policy not in VALID_SPLIT_SHARED_NOTE_POLICIES:
        return _action_required(
            "invalid_plan_enum",
            f"Invalid split_shared_note_policy: {split_shared_note_policy}",
            code="invalid_plan_enum",
        )
    if propagation_strategy not in VALID_PROPAGATION_STRATEGIES:
        return _action_required(
            "invalid_plan_enum",
            f"Invalid propagation_strategy: {propagation_strategy}",
            code="invalid_plan_enum",
        )
    if propagation_policy not in VALID_PROPAGATION_POLICIES:
        return _action_required(
            "invalid_plan_enum",
            f"Invalid propagation_policy: {propagation_policy}",
            code="invalid_plan_enum",
        )
    try:
        result = _prepare_score_for_voice_part_legacy(
            score,
            part_index=part_index,
            voice_part_id=normalized_voice_part_id,
            allow_lyric_propagation=allow_lyric_propagation,
            source_voice_part_id=source_voice_part_id,
            source_part_index=source_part_index,
            split_shared_note_policy=split_shared_note_policy,
            propagation_strategy=propagation_strategy,
            propagation_policy=propagation_policy,
            verse_number=verse_number,
            copy_all_verses=copy_all_verses,
            section_overrides=section_overrides,
            printed_index=_build_printed_lyric_index(score),
        )
    except MusicXmlAppendError as exc:
        return _musicxml_append_error(exc)
    if voice_id and not voice_part_id and result.get("status") in {"ready", "action_required"}:
        metadata = result.setdefault("metadata", {})
        metadata["deprecated_inputs"] = ["voice_id"]
        metadata["deprecated_action"] = "deprecated_voice_id_input"
    return result


def prepare_score_for_voice_part(
    score: Dict[str, Any],
    *,
    part_index: int = 0,
    voice_id: Optional[str] = None,
    voice_part_id: Optional[str] = None,
    allow_lyric_propagation: bool = False,
    source_voice_part_id: Optional[str] = None,
    source_part_index: Optional[int] = None,
    split_shared_note_policy: str = "duplicate_to_all",
    propagation_strategy: str = "strict_onset",
    propagation_policy: str = "fill_missing_only",
    verse_number: Optional[str | int] = "1",
    copy_all_verses: bool = False,
    section_overrides: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compatibility wrapper for legacy callers.

    Returns either:
    - {"status": "ready", "score": transformed_score, "part_index": part_index}
    - {"status": "action_required", ...}
    """
    return preprocess_voice_parts(
        score,
        part_index=part_index,
        voice_id=voice_id,
        voice_part_id=voice_part_id,
        allow_lyric_propagation=allow_lyric_propagation,
        source_voice_part_id=source_voice_part_id,
        source_part_index=source_part_index,
        split_shared_note_policy=split_shared_note_policy,
        propagation_strategy=propagation_strategy,
        propagation_policy=propagation_policy,
        verse_number=verse_number,
        copy_all_verses=copy_all_verses,
        section_overrides=section_overrides,
    )


def parse_voice_part_plan(
    plan: Any, *, score: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Validate and normalize AI planning payload for voice-part preprocessing."""
    if not isinstance(plan, dict):
        return _plan_error("invalid_plan_payload", "Plan payload must be an object.")

    raw_targets = plan.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        return _plan_error(
            "invalid_plan_payload",
            "Plan payload must include a non-empty targets list.",
        )

    normalized_targets: List[Dict[str, Any]] = []
    for target_idx, raw_target in enumerate(raw_targets):
        if not isinstance(raw_target, dict):
            return _plan_error(
                "invalid_plan_payload",
                f"targets[{target_idx}] must be an object.",
            )
        raw_source_ref = raw_target.get("source", raw_target.get("target"))
        target_ref, error = _normalize_voice_ref(
            raw_source_ref,
            field_name=f"targets[{target_idx}].source",
            allow_voice_id=True,
            score=score,
        )
        if error is not None:
            return {"ok": False, "error": error}

        raw_sections = raw_target.get("sections")
        if raw_sections is not None:
            sections, sections_error = _normalize_timeline_sections(
                raw_sections,
                target_ref=target_ref,
                score=score,
                field_name=f"targets[{target_idx}].sections",
            )
            if sections_error is not None:
                return {"ok": False, "error": sections_error}
            normalized_targets.append(
                {
                    # target is retained internally while callers use source. This keeps
                    # the existing section executor focused on musical source selection.
                    "target": target_ref,
                    "source": target_ref,
                    "output": _normalize_output_lane_request(raw_target.get("output")),
                    "split_coverage": _normalize_split_coverage(raw_target.get("split_coverage")),
                    "uses_derived_lane_contract": any(
                        key in raw_target for key in ("source", "output", "split_coverage")
                    ),
                    "sections": sections,
                    "verse_number": _normalize_verse_number(
                        raw_target.get("verse_number", "1")
                    ),
                    "copy_all_verses": bool(raw_target.get("copy_all_verses", False)),
                    "split_shared_note_policy": str(
                        raw_target.get("split_shared_note_policy", "duplicate_to_all")
                    ).strip(),
                    "confidence": raw_target.get("confidence"),
                    "notes": raw_target.get("notes"),
                }
            )
            continue

        raw_actions = raw_target.get("actions")
        if not isinstance(raw_actions, list) or not raw_actions:
            return _plan_error(
                "invalid_plan_payload",
                (
                    f"targets[{target_idx}] must include either a non-empty sections list "
                    "or a non-empty actions list."
                ),
            )
        normalized_actions: List[Dict[str, Any]] = []
        for action_idx, raw_action in enumerate(raw_actions):
            if not isinstance(raw_action, dict):
                return _plan_error(
                    "invalid_plan_payload",
                    f"targets[{target_idx}].actions[{action_idx}] must be an object.",
                )
            action_type = str(raw_action.get("type") or "").strip()
            if action_type not in VALID_PLAN_ACTION_TYPES:
                return _plan_error(
                    "unknown_plan_action_type",
                    (
                        f"Unsupported action type '{action_type}' at "
                        f"targets[{target_idx}].actions[{action_idx}]."
                    ),
                )
            if action_type == "split_voice_part":
                split_policy = str(
                    raw_action.get("split_shared_note_policy", "duplicate_to_all")
                ).strip()
                if split_policy not in VALID_SPLIT_SHARED_NOTE_POLICIES:
                    return _plan_error(
                        "invalid_plan_enum",
                        f"Invalid split_shared_note_policy: {split_policy}",
                    )
                normalized_actions.append(
                    {
                        "type": "split_voice_part",
                        "split_shared_note_policy": split_policy,
                    }
                )
                continue
            if action_type == "duplicate_section_to_all_voice_parts":
                start_measure = raw_action.get("start_measure")
                end_measure = raw_action.get("end_measure")
                if not isinstance(start_measure, int) or not isinstance(end_measure, int):
                    return _plan_error(
                        "invalid_plan_payload",
                        f"targets[{target_idx}].actions[{action_idx}].start_measure/end_measure must be integers.",
                    )
                if start_measure > end_measure:
                    return _plan_error(
                        "invalid_plan_payload",
                        f"targets[{target_idx}].actions[{action_idx}].start_measure cannot exceed end_measure.",
                    )
                source_ref, source_error = _normalize_voice_ref(
                    raw_action.get("source"),
                    field_name=(
                        f"targets[{target_idx}].actions[{action_idx}].source"
                    ),
                    allow_voice_id=False,
                    score=score,
                )
                if source_error is not None:
                    return {"ok": False, "error": source_error}
                normalized_actions.append(
                    {
                        "type": "duplicate_section_to_all_voice_parts",
                        "start_measure": int(start_measure),
                        "end_measure": int(end_measure),
                        "source": source_ref,
                    }
                )
                continue

            strategy = str(raw_action.get("strategy", "strict_onset")).strip()
            policy = str(raw_action.get("policy", "fill_missing_only")).strip()
            if strategy not in VALID_PROPAGATION_STRATEGIES:
                return _plan_error(
                    "invalid_plan_enum",
                    f"Invalid propagation strategy: {strategy}",
                )
            if policy not in VALID_PROPAGATION_POLICIES:
                return _plan_error(
                    "invalid_plan_enum",
                    f"Invalid propagation policy: {policy}",
                )
            raw_sources = raw_action.get("source_priority") or []
            if not isinstance(raw_sources, list):
                return _plan_error(
                    "invalid_plan_payload",
                    (
                        f"targets[{target_idx}].actions[{action_idx}].source_priority "
                        "must be a list."
                    ),
                )
            normalized_sources: List[Dict[str, Any]] = []
            for source_idx, raw_source in enumerate(raw_sources):
                source_ref, source_error = _normalize_voice_ref(
                    raw_source,
                    field_name=(
                        f"targets[{target_idx}].actions[{action_idx}]"
                        f".source_priority[{source_idx}]"
                    ),
                    allow_voice_id=False,
                    score=score,
                )
                if source_error is not None:
                    return {"ok": False, "error": source_error}
                normalized_sources.append(source_ref)
            overrides, overrides_error = _normalize_section_overrides(
                raw_action.get("section_overrides") or [],
                target_ref=target_ref,
                score=score,
                field_name=f"targets[{target_idx}].actions[{action_idx}].section_overrides",
            )
            if overrides_error is not None:
                return {"ok": False, "error": overrides_error}
            normalized_actions.append(
                {
                    "type": "propagate_lyrics",
                    "verse_number": _normalize_verse_number(
                        raw_action.get("verse_number", "1")
                    ),
                    "copy_all_verses": bool(raw_action.get("copy_all_verses", False)),
                    "source_priority": normalized_sources,
                    "strategy": strategy,
                    "policy": policy,
                    "section_overrides": overrides,
                }
            )

        normalized_targets.append(
            {
                "target": target_ref,
                "source": target_ref,
                "output": _normalize_output_lane_request(raw_target.get("output")),
                "split_coverage": _normalize_split_coverage(raw_target.get("split_coverage")),
                "uses_derived_lane_contract": any(
                    key in raw_target for key in ("source", "output", "split_coverage")
                ),
                "actions": normalized_actions,
                "confidence": raw_target.get("confidence"),
                "notes": raw_target.get("notes"),
            }
        )

    for target_idx, target in enumerate(normalized_targets):
        output = target.get("output") or {}
        mode = output.get("mode")
        if mode not in {"append_new_derived_lane", "update_existing_derived_lane"}:
            return _plan_error(
                "invalid_output_lane",
                f"targets[{target_idx}].output.mode must create or update a derived lane.",
            )
        if mode == "update_existing_derived_lane" and not output.get("derived_lane_id"):
            return _plan_error(
                "invalid_output_lane",
                f"targets[{target_idx}].output.derived_lane_id is required when updating a lane.",
            )
        if target.get("split_coverage") not in {"complete", "selective"}:
            return _plan_error(
                "invalid_split_coverage",
                f"targets[{target_idx}].split_coverage must be complete or selective.",
            )

    return {"ok": True, "plan": {"targets": normalized_targets}}


def _normalize_output_lane_request(raw_output: Any) -> Dict[str, Any]:
    """Normalize executor-owned derived-lane intent without accepting caller names."""
    if raw_output is None:
        return {"mode": "append_new_derived_lane"}
    if not isinstance(raw_output, dict):
        return {"mode": "invalid"}
    mode = str(raw_output.get("mode") or "").strip()
    normalized: Dict[str, Any] = {"mode": mode}
    lane_id = raw_output.get("derived_lane_id")
    if isinstance(lane_id, str) and lane_id.strip():
        normalized["derived_lane_id"] = lane_id.strip()
    slot = raw_output.get("slot")
    if type(slot) is int and slot > 0:
        normalized["slot"] = slot
    return normalized


def _normalize_split_coverage(value: Any) -> str:
    normalized = str(value or "selective").strip().lower()
    return normalized if normalized in {"complete", "selective"} else "invalid"


def _resolve_plan_output_lanes(score: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    """Allocate stable derived-lane identities before linting or materialization."""
    resolved = deepcopy(plan)
    used_slots: Dict[tuple[int, str], set[int]] = {}
    known_lanes: Dict[str, Dict[str, Any]] = {}
    transforms = score.get("voice_part_transforms")
    if isinstance(transforms, dict):
        for value in transforms.values():
            if not isinstance(value, dict):
                continue
            lane = value.get("derived_lane")
            if not isinstance(lane, dict):
                continue
            lane_id = str(lane.get("derived_lane_id") or "").strip()
            source = lane.get("source") or {}
            part_index = source.get("part_index")
            voice_part_id = str(source.get("voice_part_id") or "").strip()
            slot = lane.get("slot")
            if lane_id:
                known_lanes[lane_id] = dict(lane)
            if isinstance(part_index, int) and voice_part_id and isinstance(slot, int):
                used_slots.setdefault((part_index, voice_part_id), set()).add(slot)

    allocated_ids: set[str] = set()
    for target_idx, target in enumerate(resolved.get("targets") or []):
        if not bool(target.get("uses_derived_lane_contract")):
            continue
        source = target.get("source") or target.get("target") or {}
        part_index = int(source["part_index"])
        voice_part_id = str(source["voice_part_id"])
        key = (part_index, voice_part_id)
        output = dict(target.get("output") or {})
        mode = output.get("mode")
        if mode == "update_existing_derived_lane":
            lane_id = str(output.get("derived_lane_id") or "")
            lane = known_lanes.get(lane_id)
            if lane is None:
                return {
                    "ok": False,
                    "error": _action_required(
                        "derived_lane_not_found",
                        "The requested derived lane is not available in the current score.",
                        derived_lane_id=lane_id,
                    ),
                }
            if lane.get("source") != {"part_index": part_index, "voice_part_id": voice_part_id}:
                return {
                    "ok": False,
                    "error": _action_required(
                        "derived_lane_source_mismatch",
                        "The requested derived lane does not belong to this source voice.",
                        derived_lane_id=lane_id,
                    ),
                }
            resolved_lane = dict(lane)
        else:
            slots = used_slots.setdefault(key, set())
            requested_slot = output.get("slot")
            if isinstance(requested_slot, int):
                slot = requested_slot
                if slot in slots:
                    return {
                        "ok": False,
                        "error": _action_required(
                            "derived_lane_slot_taken",
                            "The requested derived lane slot is already occupied.",
                            target_index=target_idx,
                            slot=slot,
                        ),
                    }
            else:
                slot = 1
                while slot in slots:
                    slot += 1
            slots.add(slot)
            lane_id = derived_lane_id(part_index, voice_part_id, slot)
            resolved_lane = {
                "derived_lane_id": lane_id,
                "source": {"part_index": part_index, "voice_part_id": voice_part_id},
                "slot": slot,
            }
        lane_id = str(resolved_lane["derived_lane_id"])
        if lane_id in allocated_ids:
            return {
                "ok": False,
                "error": _action_required(
                    "duplicate_derived_lane",
                    "A preprocess plan cannot update the same derived lane more than once.",
                    derived_lane_id=lane_id,
                    target_index=target_idx,
                ),
            }
        allocated_ids.add(lane_id)
        target["output"] = {**output, **resolved_lane}

    _allocate_derived_lane_display_names(score, resolved)
    return {"ok": True, "plan": resolved}


def _allocate_derived_lane_display_names(
    score: Dict[str, Any], plan: Dict[str, Any]
) -> None:
    """Assign executor-owned, stable display names to newly allocated lanes.

    A lane name describes its source.  Its per-source slot is only shown when
    that source produces more than one lane; it must never rename another
    source voice just because both happen to use slot one.
    """
    reserved_names = {
        str(part.get("part_name") or "").strip()
        for part in (score.get("parts") or [])
        if isinstance(part, dict) and str(part.get("part_name") or "").strip()
    }
    pending: List[Dict[str, Any]] = []
    for target in plan.get("targets") or []:
        if not isinstance(target, dict) or not bool(target.get("uses_derived_lane_contract")):
            continue
        output = target.get("output")
        if not isinstance(output, dict) or not str(output.get("derived_lane_id") or "").strip():
            continue
        existing_name = str(output.get("display_name") or "").strip()
        if existing_name:
            reserved_names.add(existing_name)
            continue
        source = output.get("source") or {}
        part_index = source.get("part_index")
        voice_part_id = str(source.get("voice_part_id") or "").strip()
        if not isinstance(part_index, int) or not voice_part_id:
            continue
        pending.append(
            {
                "output": output,
                "part_index": part_index,
                "voice_part_id": voice_part_id,
                "slot": output.get("slot"),
            }
        )

    base_counts: Dict[str, int] = {}
    for item in pending:
        base_name = _derived_lane_display_name_base(
            score,
            part_index=item["part_index"],
            voice_part_id=item["voice_part_id"],
            slot=item["slot"],
        )
        item["base_name"] = base_name
        base_counts[base_name] = base_counts.get(base_name, 0) + 1

    allocated_names: set[str] = set()
    for item in pending:
        base_name = str(item["base_name"])
        requires_source_qualifier = (
            base_counts[base_name] > 1 or f"{base_name} (Derived)" in reserved_names
        )
        if requires_source_qualifier:
            base_name = _derived_lane_display_name_base(
                score,
                part_index=item["part_index"],
                voice_part_id=item["voice_part_id"],
                slot=item["slot"],
                include_source_part_id=True,
            )
        candidate = f"{base_name} (Derived)"
        if candidate in reserved_names or candidate in allocated_names:
            candidate = _with_derived_lane_collision_suffix(
                candidate,
                reserved_names | allocated_names,
            )
        item["output"]["display_name"] = candidate
        allocated_names.add(candidate)


def _derived_lane_display_name_base(
    score: Dict[str, Any],
    *,
    part_index: int,
    voice_part_id: str,
    slot: Any,
    include_source_part_id: bool = False,
) -> str:
    parts = score.get("parts") or []
    source_part = (
        parts[part_index]
        if 0 <= part_index < len(parts) and isinstance(parts[part_index], dict)
        else {}
    )
    source_part_name = str(source_part.get("part_name") or "").strip()
    source_part_id = str(source_part.get("part_id") or "").strip()
    if not source_part_name or re.match(
        r"^voice\s+part\s+\d+$", source_part_name, re.IGNORECASE
    ):
        source_part_name = source_part_id or f"Part {part_index + 1}"
    if include_source_part_id and source_part_id:
        source_part_name = f"{source_part_name} [{source_part_id}]"

    output_voice_label = voice_part_id
    if isinstance(slot, int) and slot > 1:
        output_voice_label = f"{output_voice_label} - split {slot}"
    return f"{source_part_name} - {output_voice_label}"


def _with_derived_lane_collision_suffix(name: str, reserved_names: set[str]) -> str:
    stem = name.removesuffix(" (Derived)")
    suffix = 2
    while True:
        candidate = f"{stem} - lane {suffix} (Derived)"
        if candidate not in reserved_names:
            return candidate
        suffix += 1


def _lane_id_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "voice"


def derived_lane_id(part_index: int, voice_part_id: str, slot: int) -> str:
    """A split lane's stable id: its source part, its source voice part and its slot."""
    return f"dl:p{part_index}:source:{_lane_id_slug(voice_part_id)}:slot:{slot}"


def validate_voice_part_status(status: str) -> bool:
    return status in VOICE_PART_STATUSES


def _prepare_score_for_voice_part_legacy(
    score: Dict[str, Any],
    *,
    part_index: int = 0,
    voice_part_id: Optional[str] = None,
    allow_lyric_propagation: bool = False,
    source_voice_part_id: Optional[str] = None,
    source_part_index: Optional[int] = None,
    split_shared_note_policy: str = "duplicate_to_all",
    propagation_strategy: str = "strict_onset",
    propagation_policy: str = "fill_missing_only",
    verse_number: Optional[str | int] = "1",
    copy_all_verses: bool = False,
    section_overrides: Optional[Sequence[Dict[str, Any]]] = None,
    derived_lane: Optional[Dict[str, Any]] = None,
    printed_index: Sequence[Tuple[float, float]],
) -> Dict[str, Any]:
    parts = score.get("parts") or []
    if not parts:
        return _action_required(
            "missing_score_parts", "Score has no parts to synthesize."
        )
    if part_index < 0 or part_index >= len(parts):
        return _action_required(
            "invalid_part_index",
            f"part_index {part_index} is out of range.",
            part_index=part_index,
        )

    source_score = deepcopy(score)
    part = source_score["parts"][part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    voice_parts = analysis["voice_parts"]
    if not voice_parts:
        return _action_required(
            "missing_voice_parts",
            "No voiced note events were found in the selected part.",
            part_index=part_index,
        )

    target = _resolve_target_voice_part(
        voice_parts,
        voice_id=None,
        voice_part_id=voice_part_id,
    )
    if target is None:
        return _action_required(
            "target_voice_part_not_found",
            "Requested voice part was not found in the selected part.",
            part_index=part_index,
            voice_part_options=[vp["voice_part_id"] for vp in voice_parts],
        )

    target_voice = target["source_voice_id"]
    voice_priority = {
        str(vp["source_voice_id"]): idx for idx, vp in enumerate(voice_parts)
    }
    selected_notes = _select_part_notes_for_voice(
        visible_notes(part.get("notes")),
        target_voice,
        split_shared_note_policy=split_shared_note_policy,
        voice_priority=voice_priority,
    )
    selected_notes = _enforce_non_overlapping_sequence(selected_notes)
    transformed_part = dict(part)
    transformed_part["_source_part_index"] = part_index
    transformed_part["_source_part_id"] = part.get("part_id")
    transformed_part["_raw_source_part_id"] = part.get("raw_part_id")
    transformed_part["_source_part_name"] = part.get("part_name")
    transformed_part["notes"] = selected_notes
    transformed_part["part_name"] = target["voice_part_id"]

    if _part_has_any_lyric(selected_notes) and not allow_lyric_propagation:
        if derived_lane is None:
            source_score["parts"][part_index] = transformed_part
        return _finalize_transform_result(
            source_score,
            part_index=part_index,
            target_voice_part_id=target["voice_part_id"],
            source_voice_part_id=None,
            source_part_index=part_index,
            transformed_part=transformed_part,
            propagated=False,
            status="ready",
            validation={
                "lyric_coverage_ratio": 1.0,
                "source_alignment_ratio": 1.0,
                "missing_lyric_sung_note_count": 0,
                "lyric_exempt_note_count": 0,
                "unresolved_measures": [],
            },
            source_musicxml_path=_resolve_source_musicxml_path(score),
            target_source_voice_id=target_voice,
            derived_lane=derived_lane,
        )

    same_part_source_options = [
        _make_source_option(part_index, vp["voice_part_id"])
        for vp in voice_parts
        if vp["source_voice_id"] != target_voice and vp["lyric_note_count"] > 0
    ]
    global_source_options = _collect_global_lyric_source_options(
        source_score, exclude_part_index=part_index
    )
    seen_sources = set()
    source_options: List[Dict[str, Any]] = []
    for option in same_part_source_options + global_source_options:
        key = (int(option["source_part_index"]), str(option["source_voice_part_id"]))
        if key in seen_sources:
            continue
        seen_sources.add(key)
        source_options.append(option)
    if not source_options:
        return _action_required(
            "missing_lyrics_no_source",
            (
                f"Voice part '{target['voice_part_id']}' has no lyrics and no lyric source "
                "voice part is available in this score."
            ),
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=[],
        )

    if not allow_lyric_propagation:
        return _action_required(
            "confirm_lyric_propagation",
            (
                f"Voice part '{target['voice_part_id']}' has no lyrics. "
                "Choose a source voice part and explicitly confirm lyric propagation."
            ),
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=source_options,
        )

    if source_part_index is None or not source_voice_part_id:
        return _action_required(
            "select_source_voice_part",
            (
                "Select a source lyric identifier with both source_part_index "
                "and source_voice_part_id."
            ),
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=source_options,
        )

    source_meta: Optional[Dict[str, Any]] = None
    source_notes: Optional[List[Dict[str, Any]]] = None
    source_part_used = source_part_index
    option_match = _match_source_option(
        source_options,
        source_part_index=source_part_index,
        source_voice_part_id=source_voice_part_id,
    )
    if option_match is None:
        return _action_required(
            "invalid_source_voice_part",
            "Selected source lyric identifier is invalid.",
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=source_options,
        )

    if source_part_index < 0 or source_part_index >= len(source_score["parts"]):
        return _action_required(
            "invalid_source_part_index",
            f"source_part_index {source_part_index} is out of range.",
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=source_options,
        )
    source_part = source_score["parts"][source_part_index]
    source_analysis = _analyze_part_voice_parts(source_part, source_part_index)
    source_meta = _find_voice_part_by_id(source_analysis["voice_parts"], source_voice_part_id)
    if source_meta is not None and source_meta["lyric_note_count"] > 0:
        source_notes = _select_part_notes_for_voice(
            visible_notes(source_part.get("notes")), source_meta["source_voice_id"]
        )

    if source_meta is None or source_notes is None:
        return _action_required(
            "invalid_source_voice_part",
            "Selected source voice part is invalid for lyric propagation.",
            part_index=part_index,
            target_voice_part=target["voice_part_id"],
            source_voice_part_options=source_options,
        )

    propagated_notes, _ = _propagate_lyrics(
        target_notes=selected_notes,
        source_notes=source_notes,
        strategy=propagation_strategy,
        policy=propagation_policy,
        verse_number=_normalize_verse_number(verse_number),
        copy_all_verses=copy_all_verses,
        measure_range=None,
    )
    overrides = section_overrides or []
    for override in overrides:
        override_source = override.get("source") or {}
        override_part_index = override_source.get("part_index")
        override_voice_part_id = override_source.get("voice_part_id")
        start_measure = override.get("start_measure")
        end_measure = override.get("end_measure")
        if not isinstance(override_part_index, int) or not isinstance(
            override_voice_part_id, str
        ):
            continue
        if not isinstance(start_measure, int) or not isinstance(end_measure, int):
            continue
        override_source_notes = _resolve_source_notes(
            source_score,
            source_part_index=override_part_index,
            source_voice_part_id=override_voice_part_id,
        )
        if override_source_notes is None:
            continue
        propagated_notes, _ = _propagate_lyrics(
            target_notes=propagated_notes,
            source_notes=override_source_notes,
            strategy=str(override.get("strategy") or propagation_strategy),
            policy=str(override.get("policy") or propagation_policy),
            verse_number=_normalize_verse_number(verse_number),
            copy_all_verses=copy_all_verses,
            measure_range=(
                start_measure,
                end_measure,
            ),
        )
    propagated_notes = _enforce_non_overlapping_sequence(propagated_notes)

    validation = _validate_transformed_notes(
        transformed_notes=propagated_notes,
        source_notes=source_notes,
        printed_index=printed_index,
    )
    status = "ready"
    warnings: List[Dict[str, Any]] = []
    if validation["missing_lyric_sung_note_count"] > 0:
        if validation["lyric_coverage_ratio"] >= 0.90:
            impacted_ranges = _collapse_measure_ranges(validation["unresolved_measures"][:10])
            status = "ready_with_warnings"
            warnings.append(
                {
                    "code": "partial_lyric_coverage",
                    "rule_name": get_postflight_validation_spec("partial_lyric_coverage").name,
                    "missing_note_count": validation["missing_lyric_sung_note_count"],
                    "lyric_coverage_ratio": validation["lyric_coverage_ratio"],
                    "unresolved_measures": validation["unresolved_measures"][:10],
                    "impacted_ranges": impacted_ranges,
                    "rule_metadata": _postflight_finding(
                        "partial_lyric_coverage",
                        failing_attributes={
                            "missing_lyric_sung_note_count": validation["missing_lyric_sung_note_count"],
                            "lyric_coverage_ratio": validation["lyric_coverage_ratio"],
                        },
                        impacted_measures=validation["unresolved_measures"][:10],
                        impacted_ranges=impacted_ranges,
                    ),
                }
            )
        else:
            impacted_ranges = _collapse_measure_ranges(validation.get("unresolved_measures") or [])
            transformed_part["notes"] = propagated_notes
            if derived_lane is None:
                source_score["parts"][part_index] = transformed_part
            return _action_required(
                "validation_failed_needs_review",
                "Lyric propagation did not meet minimum coverage.",
                part_index=part_index,
                target_voice_part=target["voice_part_id"],
                validation=validation,
                failed_validation_rules=[
                    _postflight_finding(
                        "validation_failed_needs_review",
                        failing_attributes={
                            "missing_lyric_sung_note_count": validation["missing_lyric_sung_note_count"],
                            "lyric_coverage_ratio": validation["lyric_coverage_ratio"],
                            "word_lyric_coverage_ratio": validation["word_lyric_coverage_ratio"],
                        },
                        impacted_measures=validation.get("unresolved_measures") or [],
                        impacted_ranges=impacted_ranges,
                    )
                ],
                review_materialization=_build_review_materialization_payload(
                    score=source_score,
                    part_index=part_index,
                    target_voice_part_id=target["voice_part_id"],
                    source_voice_part_id=source_meta["voice_part_id"],
                    source_part_index=source_part_used,
                    transformed_part=transformed_part,
                    propagated=True,
                    validation=validation,
                    warnings=warnings,
                    source_musicxml_path=_resolve_source_musicxml_path(score),
                    target_source_voice_id=target_voice,
                ),
            )
    transformed_part["notes"] = propagated_notes
    if derived_lane is None:
        source_score["parts"][part_index] = transformed_part
    return _finalize_transform_result(
        source_score,
        part_index=part_index,
        target_voice_part_id=target["voice_part_id"],
        source_voice_part_id=source_meta["voice_part_id"],
        source_part_index=source_part_used,
        transformed_part=transformed_part,
        propagated=True,
        status=status,
        warnings=warnings,
        validation=validation,
        source_musicxml_path=_resolve_source_musicxml_path(score),
        target_source_voice_id=target_voice,
        derived_lane=derived_lane,
    )


def _analyze_part_voice_parts(part: Dict[str, Any], part_index: int) -> Dict[str, Any]:
    notes = visible_notes(part.get("notes"))
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    simultaneous_counts: Dict[Tuple[str, int, float], int] = {}
    for note in notes:
        if not _is_countable_sung_note(note):
            continue
        key = _voice_key(note.get("voice"))
        buckets.setdefault(key, []).append(note)
        measure = int(note.get("measure_number") or 0)
        if _has_bar(note):
            offset = round(float(note.get("offset_beats") or 0.0), 6)
            chord_key = (key, measure, offset)
            simultaneous_counts[chord_key] = simultaneous_counts.get(chord_key, 0) + 1

    has_same_voice_simultaneous_notes = any(count > 1 for count in simultaneous_counts.values())

    voice_parts: List[Dict[str, Any]] = []
    part_name = str(part.get("part_name") or "").upper()
    ranked = sorted(
        buckets.items(),
        key=lambda item: (-_avg_pitch(item[1]), item[0]),
    )
    assigned_names = _assign_voice_part_names(part_name, [voice for voice, _ in ranked])
    for idx, (voice, voice_notes) in enumerate(ranked):
        lyric_count = sum(1 for note in voice_notes if _has_lyric(note))
        voice_parts.append(
            {
                "source_voice_id": voice,
                "voice_part_id": assigned_names[idx],
                "note_count": len(voice_notes),
                "lyric_note_count": lyric_count,
                "missing_lyrics": lyric_count == 0,
                "avg_pitch_midi": round(_avg_pitch(voice_notes), 3),
            }
        )

    missing = [vp["voice_part_id"] for vp in voice_parts if vp["missing_lyrics"]]
    source_options = [vp["voice_part_id"] for vp in voice_parts if vp["lyric_note_count"] > 0]
    return {
        "part_index": part_index,
        "part_id": part.get("part_id"),
        "part_name": part.get("part_name"),
        "multi_voice_part": len(voice_parts) > 1 or has_same_voice_simultaneous_notes,
        "has_same_voice_simultaneous_notes": has_same_voice_simultaneous_notes,
        "voice_part_count": len(voice_parts),
        "missing_lyric_voice_parts": missing,
        "missing_lyric_voice_part_count": len(missing),
        "lyric_source_candidates": source_options,
        "voice_parts": voice_parts,
    }


def _assign_voice_part_names(part_name_upper: str, ordered_voice_ids: Sequence[str]) -> List[str]:
    count = len(ordered_voice_ids)
    if count == 2 and "SOPRANO" in part_name_upper and "ALTO" in part_name_upper:
        return ["soprano", "alto"]
    if count == 2 and "TENOR" in part_name_upper and "BASS" in part_name_upper:
        return ["tenor", "bass"]
    return [f"voice part {idx + 1}" for idx in range(count)]


def _resolve_target_voice_part(
    voice_parts: Sequence[Dict[str, Any]],
    *,
    voice_id: Optional[str],
    voice_part_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    if voice_part_id:
        return _find_voice_part_by_id(voice_parts, voice_part_id)
    if voice_id:
        voice_text = str(voice_id).strip().lower()
        direct = next(
            (
                vp
                for vp in voice_parts
                if str(vp["source_voice_id"]).strip().lower() == voice_text
            ),
            None,
        )
        if direct is not None:
            return direct
        named = _find_voice_part_by_id(voice_parts, voice_text)
        if named is not None:
            return named
    return voice_parts[0] if voice_parts else None


def _execute_preprocess_plan(score: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    targets = plan.get("targets") or []
    if not targets:
        return _action_required(
            "invalid_plan_payload",
            "Plan must contain at least one target.",
            code="invalid_plan_payload",
        )

    lint_result = _run_preflight_plan_lint(score, plan)
    if not lint_result.get("ok"):
        return _action_required(
            "plan_lint_failed",
            "Preflight plan lint failed. Adjust plan sections before execution.",
            code="plan_lint_failed",
            lint_findings=lint_result.get("findings", []),
            phase="preprocess_repair_planning",
            failure_origin="plan",
            repair_scope=_build_plan_repair_scope(score, plan, lint_result.get("findings") or []),
        )

    # Multi-target plans execute sequentially and carry forward transformed score.
    original_score = deepcopy(score)
    working_score = deepcopy(score)
    last_result: Optional[Dict[str, Any]] = None
    materialization_steps: List[Dict[str, Any]] = []
    target_outputs: List[Dict[str, Any]] = []
    pending_review_steps: List[Dict[str, Any]] = []
    pending_review_warnings: List[Dict[str, Any]] = []
    pending_review_validations: List[Dict[str, Any]] = []
    pending_review_failed_rules: List[Dict[str, Any]] = []
    pending_review_messages: List[str] = []
    pending_review_section_results: List[Dict[str, Any]] = []
    original_parts = deepcopy(original_score.get("parts") or [])
    # Where the input score prints words, before any target writes copied lyrics.
    printed_index = _build_printed_lyric_index(original_score)
    explicit_targets_by_part: Dict[int, set[str]] = {}
    for target_entry in targets:
        target_ref = target_entry.get("target") or {}
        part_index = target_ref.get("part_index")
        voice_part_id = target_ref.get("voice_part_id")
        if isinstance(part_index, int) and isinstance(voice_part_id, str) and voice_part_id.strip():
            explicit_targets_by_part.setdefault(part_index, set()).add(voice_part_id.strip())

    # Every lane gets its notes before the first one is saved: whether a printed
    # note was lost shows only when all the lanes of its part are known.
    timeline_lanes = [_prebuild_timeline_lane(original_score, target) for target in targets]
    _place_held_syllables(original_score, targets, timeline_lanes)

    for target_entry, timeline_lane in zip(targets, timeline_lanes, strict=True):
        target_input_score = deepcopy(working_score)
        current_parts = target_input_score.get("parts") or []
        extra_parts = (
            [deepcopy(part) for part in current_parts[len(original_parts) :]]
            if len(current_parts) > len(original_parts)
            else []
        )
        # Keep canonical source parts stable across targets so later targets can
        # still reference original lyric/melody sources from the same input score.
        target_input_score["parts"] = [deepcopy(part) for part in original_parts] + extra_parts
        result = _execute_single_preprocess_target(
            target_input_score, target_entry, printed_index=printed_index, lane=timeline_lane
        )
        target_outputs.append(_build_preprocess_target_output(result))
        if result.get("status") not in {"ready", "ready_with_warnings"}:
            if (
                result.get("status") == "action_required"
                and result.get("action") == "validation_failed_needs_review"
                and isinstance(result.get("review_materialization"), dict)
            ):
                review_payload = dict(result["review_materialization"])
                if isinstance(review_payload.get("steps"), list):
                    for step in review_payload.get("steps") or []:
                        if isinstance(step, dict):
                            materialization_steps.append(dict(step))
                            pending_review_steps.append(dict(step))
                else:
                    materialization_steps.append(review_payload)
                    pending_review_steps.append(review_payload)
                pending_review_warnings.extend(
                    [dict(item) for item in (result.get("warnings") or []) if isinstance(item, dict)]
                )
                validation = result.get("validation")
                if isinstance(validation, dict):
                    pending_review_validations.append(validation)
                pending_review_failed_rules.extend(
                    [dict(item) for item in (result.get("failed_validation_rules") or []) if isinstance(item, dict)]
                )
                if isinstance(result.get("message"), str) and result["message"].strip():
                    pending_review_messages.append(result["message"].strip())
                pending_review_section_results.extend(
                    [dict(item) for item in (result.get("section_results") or []) if isinstance(item, dict)]
                )
                last_result = result
                continue
            return result
        target_ref = target_entry["target"]
        working_score = result.get("score", working_score)
        last_result = result
        ready_materialization = _build_review_materialization_payload_from_result(result)
        if isinstance(ready_materialization, dict):
            materialization_steps.append(ready_materialization)

        # Also generate sibling derived parts from the same part (same staff/clef
        # scope in current model) so downstream tools can reason across sibling
        # lines without extra user roundtrips.
        sibling_result = _generate_same_part_voice_part_derivations(
            source_score=original_score,
            target_score=working_score,
            part_index=int(target_ref["part_index"]),
            primary_voice_part_id=str(target_ref["voice_part_id"]),
            initial_source_musicxml_path=result.get("modified_musicxml_path"),
            explicit_target_voice_part_ids=explicit_targets_by_part.get(
                int(target_ref["part_index"]), set()
            ),
        )
        if sibling_result is not None:
            if sibling_result.get("status") not in {"ready", "ready_with_warnings"}:
                return sibling_result
            working_score = sibling_result.get("score", working_score)
            last_result["score"] = working_score
            if sibling_result.get("modified_musicxml_path"):
                last_result["modified_musicxml_path"] = sibling_result.get(
                    "modified_musicxml_path"
                )
            metadata = last_result.setdefault("metadata", {})
            metadata["generated_same_part_voice_parts"] = True
            target_outputs.append(_build_preprocess_target_output(sibling_result))
            sibling_materialization = _build_review_materialization_payload_from_result(
                sibling_result
            )
            if isinstance(sibling_materialization, dict):
                materialization_steps.append(sibling_materialization)

    if last_result is None:
        return _action_required(
            "invalid_plan_payload",
            "Plan must contain at least one target.",
            code="invalid_plan_payload",
        )

    if pending_review_steps:
        merged_validation = _merge_target_output_validations(target_outputs)
        merged_unresolved = sorted(
            {
                int(measure)
                for target_output in target_outputs
                for validation in [target_output.get("validation")]
                if isinstance(validation, dict)
                for measure in (validation.get("unresolved_measures") or [])
            }
        )
        merged_failed_rules = _merge_target_output_issues(target_outputs)
        merged_warnings = _merge_target_output_warnings(target_outputs)
        action_required_result = _action_required(
            "validation_failed_needs_review",
            pending_review_messages[-1]
            if pending_review_messages
            else "Lyric propagation did not meet minimum coverage.",
            part_index=last_result.get("part_index"),
            target_voice_part=last_result.get("target_voice_part"),
            validation=merged_validation,
            section_results=pending_review_section_results,
            failing_ranges=_collapse_measure_ranges(merged_unresolved),
            failed_validation_rules=merged_failed_rules or pending_review_failed_rules,
            review_materialization=_build_review_materialization_bundle(
                base_score=working_score,
                steps=materialization_steps or pending_review_steps,
                warnings=merged_warnings or pending_review_warnings,
                validation=merged_validation,
                metadata={
                    "plan_applied": True,
                    "plan_mode": "timeline_sections",
                    "target_count": len(targets),
                    "section_results": pending_review_section_results,
                },
            ),
        )
        action_required_result["targets"] = target_outputs
        if merged_warnings:
            action_required_result["warnings"] = merged_warnings
        if isinstance(last_result, dict) and isinstance(last_result.get("repair_loop"), dict):
            action_required_result["repair_loop"] = dict(last_result["repair_loop"])
        return _cleanup_hidden_derived_outputs(
            action_required_result,
            source_score=original_score,
        )

    final_result = dict(last_result)
    final_result["targets"] = target_outputs
    merged_validation = _merge_target_output_validations(target_outputs)
    if merged_validation:
        final_result["validation"] = merged_validation
    merged_warnings = _merge_target_output_warnings(target_outputs)
    if merged_warnings:
        final_result["warnings"] = merged_warnings
    merged_failed_rules = _merge_target_output_issues(target_outputs)
    if merged_failed_rules:
        final_result["failed_validation_rules"] = merged_failed_rules
    lane_findings = _validate_final_derived_lanes(
        working_score,
        plan=plan,
        target_outputs=target_outputs,
    )
    if lane_findings:
        return _action_required(
            "postflight_validation_failed",
            "Prepared score did not contain the expected distinct derived lanes.",
            code="postflight_validation_failed",
            phase="preprocess_postflight_repair",
            failure_origin="executor",
            findings=lane_findings,
            targets=target_outputs,
        )
    return _cleanup_hidden_derived_outputs(
        final_result,
        source_score=original_score,
    )


def _build_plan_repair_scope(
    score: Dict[str, Any], plan: Dict[str, Any], findings: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """Tell the planner what may change while preserving a full-score plan."""
    finding = next((item for item in findings if isinstance(item, dict)), {})
    part_index = finding.get("part_index")
    source_voice_part_id = finding.get("source_voice_part_id") or finding.get("target_voice_part_id")
    ranges = finding.get("missing_ranges") or []
    bars = source_bars(score, part_index) if isinstance(part_index, int) else []
    if not bars:
        bars = [
            int(section.get(edge) or 0)
            for target in plan.get("targets") or []
            for section in (target.get("sections") or []) if isinstance(section, dict)
            for edge in ("start_measure", "end_measure")
        ] or [0]
    scope: Dict[str, Any] = {
        "require_complete_full_song_plan": True,
        "preserve_outside_repair_scope": True,
        "plan_duration": {"start_measure": min(bars), "end_measure": max(bars)},
    }
    if isinstance(part_index, int) and isinstance(source_voice_part_id, str) and source_voice_part_id:
        scope["source"] = {"part_index": part_index, "voice_part_id": source_voice_part_id}
    if isinstance(ranges, list) and ranges:
        scope["ranges"] = ranges
    return scope


def _validate_final_derived_lanes(
    score: Dict[str, Any], *, plan: Dict[str, Any], target_outputs: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Verify materialization did not collapse distinct executor-owned outputs."""
    expected = [
        str((target.get("output") or {}).get("derived_lane_id") or "").strip()
        for target in (plan.get("targets") or [])
        if isinstance(target, dict)
    ]
    expected = [lane_id for lane_id in expected if lane_id]
    actual_by_lane: Dict[str, Dict[str, Any]] = {}
    for output in target_outputs:
        lane = output.get("derived_lane")
        ref = output.get("appended_part_ref")
        if isinstance(lane, dict) and isinstance(ref, dict):
            lane_id = str(lane.get("derived_lane_id") or "").strip()
            if lane_id:
                actual_by_lane[lane_id] = ref
    parts_by_id = {
        str(part.get("part_id") or "").strip()
        for part in (score.get("parts") or [])
        if isinstance(part, dict)
    }
    findings: List[Dict[str, Any]] = []
    part_ids: set[str] = set()
    for lane_id in expected:
        ref = actual_by_lane.get(lane_id)
        part_id = str((ref or {}).get("part_id") or "").strip()
        if not ref or not part_id or part_id not in parts_by_id:
            findings.append({"code": "missing_derived_lane", "derived_lane_id": lane_id})
            continue
        if part_id in part_ids:
            findings.append({"code": "aliased_derived_lane", "derived_lane_id": lane_id, "part_id": part_id})
        part_ids.add(part_id)
    return findings


def _run_preflight_plan_lint(score: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    targets = plan.get("targets") or []
    findings.extend(_lint_existing_target_voice_parts(score, targets))
    findings.extend(_lint_same_part_target_completeness(score, targets))
    derived_part_indices = _derived_part_indices(score)
    by_part_claims: Dict[int, set[int]] = {}
    by_part_has_timeline_targets: Dict[int, bool] = {}
    visible_same_part_source_claims: Dict[tuple[int, str, int], set[str]] = {}
    visible_same_part_source_ranks: Dict[tuple[int, str, int], set[int]] = {}
    complete_split_sources: set[tuple[int, str]] = set()
    complete_scope_lanes: Dict[tuple[int, str], set[str]] = {}

    for target_idx, target_entry in enumerate(targets):
        target = target_entry.get("target") or {}
        part_index = int(target.get("part_index", -1))
        target_voice_part_id = str(target.get("voice_part_id") or "")
        output = target_entry.get("output") or {}
        output_lane_id = str(output.get("derived_lane_id") or "").strip()
        claim_lane_id = output_lane_id or f"legacy:target:{target_idx}:{target_voice_part_id}"
        if target_entry.get("split_coverage") == "complete" and target_voice_part_id:
            complete_split_sources.add((part_index, target_voice_part_id))
        sections = target_entry.get("sections") or []
        
        # Guard: Complex scores (chords or mixed regions) require sections.
        if not sections and 0 <= part_index < len(score.get("parts", [])):
            part = score["parts"][part_index]
            analysis = _analyze_part_voice_parts(part, part_index)
            regions = _build_part_region_indices(part, analysis["voice_parts"])
            
            # Aggregate statuses across all regions in this part to detect complexity.
            all_statuses = set()
            for vp_regions_list in regions.get("target_resolution_by_voice_part", {}).values():
                for r in vp_regions_list:
                    all_statuses.add(r["status"])
            
            has_chords = len(regions.get("chord_regions", [])) > 0
            has_split_need = "NEEDS_SPLIT" in all_statuses
            has_unassigned = "UNASSIGNED_SOURCE" in all_statuses or len(regions.get("default_voice_regions", [])) > 0
            
            # Rule 1: Chords or explicit SPLIT needs require sections.
            if has_chords or has_split_need:
                findings.append(
                    _lint_finding(
                        "plan_requires_sections",
                        target_index=target_idx,
                        part_index=part_index,
                        target_voice_part_id=target_voice_part_id,
                        details={
                            "has_chords": has_chords,
                            "has_split_need": has_split_need,
                            "reason": "complexity_requires_sections",
                        },
                        failing_attributes={
                            "has_chords": has_chords,
                            "has_split_need": has_split_need,
                        },
                    )
                )
            # Rule 2: Mixed region qualities (some resolved, some unassigned) require sections to explicitly handle transitions.
            elif "RESOLVED" in all_statuses and has_unassigned:
                findings.append(
                    _lint_finding(
                        "mixed_region_requires_sections",
                        target_index=target_idx,
                        part_index=part_index,
                        target_voice_part_id=target_voice_part_id,
                        details={
                            "region_statuses": sorted(all_statuses),
                            "has_unassigned": has_unassigned,
                            "reason": "mixed_region_qualities_require_sections",
                        },
                        failing_attributes={
                            "region_statuses": sorted(all_statuses),
                            "has_unassigned": has_unassigned,
                        },
                    )
                )

        if not sections:
            continue
        by_part_has_timeline_targets[part_index] = True
        target_is_visible = not _is_hidden_default_lane(
            score=score,
            part_index=part_index,
            target_voice_part_id=target_voice_part_id,
        )
        if (
            target_entry.get("split_coverage") == "complete"
            and target_is_visible
            and target_voice_part_id
        ):
            for staff_scope in _source_voice_staff_scopes(
                score,
                part_index=part_index,
                source_voice_part_id=target_voice_part_id,
            ):
                complete_scope_lanes.setdefault((part_index, staff_scope), set()).add(
                    claim_lane_id
                )

        contiguous_error = _lint_sections_contiguous_no_gaps(sections, source_bars(score, part_index))
        if contiguous_error is not None:
            findings.append(
                _lint_finding(
                    "section_timeline_contiguous_no_gaps",
                    target_index=target_idx,
                    part_index=part_index,
                    target_voice_part_id=target_voice_part_id,
                    details=contiguous_error,
                    failing_attributes=contiguous_error,
                )
            )

        native_sung_measures = _native_sung_measures_for_target(
            score,
            part_index=part_index,
            target_voice_part_id=target_voice_part_id,
        )
        for section in sections:
            start = int(section["start_measure"])
            end = int(section["end_measure"])
            if section.get("mode") == "derive":
                decision_type = str(section.get("decision_type") or "EXTRACT_FROM_VOICE")
                method = str(section.get("method") or "trivial")
                melody_source = section.get("melody_source") or {}
                lyric_source = section.get("lyric_source") or {}
                melody_source_part = melody_source.get("part_index")
                lyric_source_part = lyric_source.get("part_index")
                lyric_source_voice_part_id = (
                    str(lyric_source.get("voice_part_id")).strip()
                    if isinstance(lyric_source.get("voice_part_id"), str)
                    else None
                )
                target_is_derived = part_index in derived_part_indices
                for source_kind, source_part in (
                    ("melody_source", melody_source_part),
                    ("lyric_source", lyric_source_part),
                ):
                    if (
                        not target_is_derived
                        and isinstance(source_part, int)
                        and source_part != part_index
                        and source_part in derived_part_indices
                    ):
                        findings.append(
                            _lint_finding(
                                "derived_part_source_for_original_target",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                source_kind=source_kind,
                                source_part_index=source_part,
                                failing_attributes={
                                    "source_kind": source_kind,
                                    "source_part_index": source_part,
                                    "target_part_index": part_index,
                                },
                            )
                        )
                if (
                    decision_type == "SPLIT_CHORDS_SELECT_NOTES"
                    and method == "trivial"
                    and isinstance(melody_source_part, int)
                    and isinstance(melody_source.get("voice_part_id"), str)
                ):
                    target_lane_count = _count_trivial_split_target_lanes_for_section(
                        targets,
                        part_index=part_index,
                        start_measure=start,
                        end_measure=end,
                        source_part_index=melody_source_part,
                        source_voice_part_id=str(melody_source["voice_part_id"]),
                    )
                    mismatch = _trivial_method_chord_size_mismatch_details(
                        score,
                        source_part_index=melody_source_part,
                        source_voice_part_id=str(melody_source["voice_part_id"]),
                        start_measure=start,
                        end_measure=end,
                        target_lane_count=target_lane_count,
                    )
                    if mismatch["mismatch_count"] > 0:
                        findings.append(
                            _lint_finding(
                                "trivial_method_requires_equal_chord_voice_part_count",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                details=mismatch,
                                failing_attributes={
                                    "method": method,
                                    "decision_type": decision_type,
                                    "source_part_index": melody_source_part,
                                    "source_voice_part_id": str(melody_source["voice_part_id"]),
                                    "target_lane_count": target_lane_count,
                                    "expected_simultaneous_note_count": mismatch.get("expected_simultaneous_note_count"),
                                },
                            )
                        )
                melody_source_voice_part_id = (
                    str(melody_source.get("voice_part_id")).strip()
                    if isinstance(melody_source.get("voice_part_id"), str)
                    else None
                )
                if (
                    target_is_visible
                    and isinstance(melody_source_part, int)
                    and melody_source_part == part_index
                    and melody_source_voice_part_id
                ):
                    for measure in range(start, end + 1):
                        claim_key = (part_index, melody_source_voice_part_id, measure)
                        visible_same_part_source_claims.setdefault(claim_key, set()).add(
                            claim_lane_id
                        )
                        if (
                            decision_type == "SPLIT_CHORDS_SELECT_NOTES"
                            and method == "ranked"
                            and isinstance(section.get("rank_index"), int)
                        ):
                            visible_same_part_source_ranks.setdefault(claim_key, set()).add(
                                int(section["rank_index"])
                            )
                if (
                    isinstance(melody_source_part, int)
                    and melody_source_part != part_index
                    and _part_has_sung_material_in_range(
                        score, part_index=part_index, start_measure=start, end_measure=end
                    )
                ):
                    findings.append(
                        _lint_finding(
                            "cross_staff_melody_source_when_local_available",
                            target_index=target_idx,
                            part_index=part_index,
                            target_voice_part_id=target_voice_part_id,
                            section={"start_measure": start, "end_measure": end},
                            source_part_index=melody_source_part,
                            failing_attributes={
                                "source_part_index": melody_source_part,
                                "target_part_index": part_index,
                            },
                        )
                    )
                target_sung_note_count = _target_sung_note_count_for_section(
                    score=score,
                    target_part_index=part_index,
                    target_voice_part_id=target_voice_part_id,
                    start_measure=start,
                    end_measure=end,
                    melody_source_part_index=(
                        melody_source_part if isinstance(melody_source_part, int) else None
                    ),
                    melody_source_voice_part_id=melody_source_voice_part_id,
                )
                if isinstance(lyric_source_part, int) and lyric_source_voice_part_id:
                    generated_stats = _generated_solfege_lyric_stats_for_voice_part_range(
                        score=score,
                        part_index=lyric_source_part,
                        voice_part_id=lyric_source_voice_part_id,
                        start_measure=start,
                        end_measure=end,
                    )
                    if int(generated_stats["generated_solfege_lyric_note_count"]) > 0:
                        findings.append(
                            _lint_finding(
                                "generated_solfege_lyric_source",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                selected_lyric_source={
                                    "part_index": lyric_source_part,
                                    "voice_part_id": lyric_source_voice_part_id,
                                    "stats": generated_stats,
                                },
                                failing_attributes={
                                    "source_part_index": lyric_source_part,
                                    "source_voice_part_id": lyric_source_voice_part_id,
                                    "generated_solfege_lyric_note_count": generated_stats[
                                        "generated_solfege_lyric_note_count"
                                    ],
                                    "generated_lyric_name": GENERATED_LYRIC_NAME,
                                },
                            )
                        )
                if (
                    section.get("lyric_strategy") != "staff_line"
                    and "lyric_source_line" not in section
                    and isinstance(lyric_source_part, int)
                    and lyric_source_part != part_index
                    and lyric_source_voice_part_id
                ):
                    chosen_voice_part_id = lyric_source_voice_part_id
                    chosen_stats = _lyric_stats_for_voice_part_range(
                        score=score,
                        part_index=lyric_source_part,
                        voice_part_id=chosen_voice_part_id,
                        start_measure=start,
                        end_measure=end,
                        target_sung_note_count=target_sung_note_count,
                    )
                    alternative = _best_same_part_word_lyric_source_for_range(
                        score=score,
                        part_index=part_index,
                        start_measure=start,
                        end_measure=end,
                        exclude_voice_part_id="",
                        target_sung_note_count=target_sung_note_count,
                    )
                    if (
                        alternative is not None
                        and _is_cross_staff_lyric_source_with_stronger_local_alternative(
                            selected_stats=chosen_stats,
                            local_alternative_stats=alternative["stats"],
                        )
                    ):
                        findings.append(
                            _lint_finding(
                                "cross_staff_lyric_source_with_stronger_local_alternative",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                source_part_index=lyric_source_part,
                                selected_lyric_source={
                                    "part_index": lyric_source_part,
                                    "voice_part_id": chosen_voice_part_id,
                                    "stats": chosen_stats,
                                },
                                suggested_lyric_source={
                                    "part_index": part_index,
                                    "voice_part_id": alternative["voice_part_id"],
                                    "stats": alternative["stats"],
                                },
                                failing_attributes={
                                    "selected_source_part_index": lyric_source_part,
                                    "selected_voice_part_id": chosen_voice_part_id,
                                    "selected_word_lyric_note_count": chosen_stats.get("word_lyric_note_count"),
                                    "selected_word_lyric_coverage_ratio": chosen_stats.get("word_lyric_coverage_ratio"),
                                    "suggested_source_part_index": part_index,
                                    "suggested_voice_part_id": alternative["voice_part_id"],
                                    "suggested_word_lyric_note_count": alternative["stats"].get("word_lyric_note_count"),
                                    "suggested_word_lyric_coverage_ratio": alternative["stats"].get("word_lyric_coverage_ratio"),
                                    "target_sung_note_count": target_sung_note_count,
                                },
                            )
                        )
                    donor_alternative = _best_same_part_word_lyric_source_for_range(
                        score=score,
                        part_index=lyric_source_part,
                        start_measure=start,
                        end_measure=end,
                        exclude_voice_part_id=chosen_voice_part_id,
                        target_sung_note_count=target_sung_note_count,
                    )
                    if (
                        donor_alternative is not None
                        and _is_cross_staff_weak_lyric_source_with_better_alternative(
                            selected_stats=chosen_stats,
                            donor_alternative_stats=donor_alternative["stats"],
                        )
                    ):
                        findings.append(
                            _lint_finding(
                                "cross_staff_weak_lyric_source_with_better_alternative",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                source_part_index=lyric_source_part,
                                selected_lyric_source={
                                    "part_index": lyric_source_part,
                                    "voice_part_id": chosen_voice_part_id,
                                    "stats": chosen_stats,
                                },
                                suggested_lyric_source={
                                    "part_index": lyric_source_part,
                                    "voice_part_id": donor_alternative["voice_part_id"],
                                    "stats": donor_alternative["stats"],
                                },
                                failing_attributes={
                                    "selected_source_part_index": lyric_source_part,
                                    "selected_source_voice_part_id": chosen_voice_part_id,
                                    "selected_word_lyric_note_count": chosen_stats.get("word_lyric_note_count"),
                                    "selected_word_lyric_coverage_ratio": chosen_stats.get("word_lyric_coverage_ratio"),
                                    "suggested_source_part_index": lyric_source_part,
                                    "suggested_source_voice_part_id": donor_alternative["voice_part_id"],
                                    "suggested_word_lyric_note_count": donor_alternative["stats"].get("word_lyric_note_count"),
                                    "suggested_word_lyric_coverage_ratio": donor_alternative["stats"].get("word_lyric_coverage_ratio"),
                                    "target_sung_note_count": target_sung_note_count,
                                },
                            )
                        )
                if (
                    section.get("lyric_strategy") != "staff_line"
                    and "lyric_source_line" not in section
                    and isinstance(lyric_source_part, int)
                    and lyric_source_part == part_index
                    and lyric_source_voice_part_id
                ):
                    chosen_voice_part_id = lyric_source_voice_part_id
                    chosen_stats = _lyric_stats_for_voice_part_range(
                        score=score,
                        part_index=part_index,
                        voice_part_id=chosen_voice_part_id,
                        start_measure=start,
                        end_measure=end,
                        target_sung_note_count=target_sung_note_count,
                    )
                    if (
                        chosen_stats["word_lyric_note_count"] == 0
                        and chosen_stats["extension_lyric_note_count"] > 0
                    ):
                        alternative = _best_same_part_word_lyric_source_for_range(
                            score=score,
                            part_index=part_index,
                            start_measure=start,
                            end_measure=end,
                            exclude_voice_part_id=chosen_voice_part_id,
                            target_sung_note_count=target_sung_note_count,
                        )
                        if alternative is not None and alternative["stats"]["word_lyric_note_count"] > 0:
                            findings.append(
                                _lint_finding(
                                    "extension_only_lyric_source_with_word_alternative",
                                    target_index=target_idx,
                                    part_index=part_index,
                                    target_voice_part_id=target_voice_part_id,
                                    section={"start_measure": start, "end_measure": end},
                                    selected_lyric_source={
                                        "part_index": part_index,
                                        "voice_part_id": chosen_voice_part_id,
                                        "stats": chosen_stats,
                                    },
                                    suggested_lyric_source={
                                        "part_index": part_index,
                                        "voice_part_id": alternative["voice_part_id"],
                                        "stats": alternative["stats"],
                                    },
                                    failing_attributes={
                                        "selected_voice_part_id": chosen_voice_part_id,
                                        "selected_word_lyric_note_count": chosen_stats.get("word_lyric_note_count"),
                                        "selected_extension_lyric_note_count": chosen_stats.get("extension_lyric_note_count"),
                                        "suggested_voice_part_id": alternative["voice_part_id"],
                                        "suggested_word_lyric_note_count": alternative["stats"].get("word_lyric_note_count"),
                                    },
                                )
                            )
                    if chosen_stats["lyric_note_count"] == 0:
                        alternative = _best_same_part_word_lyric_source_for_range(
                            score=score,
                            part_index=part_index,
                            start_measure=start,
                            end_measure=end,
                            exclude_voice_part_id=chosen_voice_part_id,
                            target_sung_note_count=target_sung_note_count,
                        )
                        if alternative is not None and alternative["stats"]["word_lyric_note_count"] > 0:
                            findings.append(
                                _lint_finding(
                                    "empty_lyric_source_with_word_alternative",
                                    target_index=target_idx,
                                    part_index=part_index,
                                    target_voice_part_id=target_voice_part_id,
                                    section={"start_measure": start, "end_measure": end},
                                    selected_lyric_source={
                                        "part_index": part_index,
                                        "voice_part_id": chosen_voice_part_id,
                                        "stats": chosen_stats,
                                    },
                                    suggested_lyric_source={
                                        "part_index": part_index,
                                        "voice_part_id": alternative["voice_part_id"],
                                        "stats": alternative["stats"],
                                    },
                                    failing_attributes={
                                        "selected_voice_part_id": chosen_voice_part_id,
                                        "selected_lyric_note_count": chosen_stats.get("lyric_note_count"),
                                        "suggested_voice_part_id": alternative["voice_part_id"],
                                        "suggested_word_lyric_note_count": alternative["stats"].get("word_lyric_note_count"),
                                    },
                                )
                            )
                    alternative = _best_same_part_word_lyric_source_for_range(
                        score=score,
                        part_index=part_index,
                        start_measure=start,
                        end_measure=end,
                        exclude_voice_part_id=chosen_voice_part_id,
                        target_sung_note_count=target_sung_note_count,
                    )
                    if (
                        alternative is not None
                        and _is_weak_word_lyric_source_with_better_alternative(
                            selected_stats=chosen_stats,
                            alternative_stats=alternative["stats"],
                        )
                    ):
                        findings.append(
                            _lint_finding(
                                "weak_lyric_source_with_better_alternative",
                                target_index=target_idx,
                                part_index=part_index,
                                target_voice_part_id=target_voice_part_id,
                                section={"start_measure": start, "end_measure": end},
                                selected_lyric_source={
                                    "part_index": part_index,
                                    "voice_part_id": chosen_voice_part_id,
                                    "stats": chosen_stats,
                                },
                                suggested_lyric_source={
                                    "part_index": part_index,
                                    "voice_part_id": alternative["voice_part_id"],
                                    "stats": alternative["stats"],
                                },
                                failing_attributes={
                                    "selected_voice_part_id": chosen_voice_part_id,
                                    "selected_word_lyric_note_count": chosen_stats.get("word_lyric_note_count"),
                                    "selected_word_lyric_coverage_ratio": chosen_stats.get("word_lyric_coverage_ratio"),
                                    "suggested_voice_part_id": alternative["voice_part_id"],
                                    "suggested_word_lyric_note_count": alternative["stats"].get("word_lyric_note_count"),
                                    "suggested_word_lyric_coverage_ratio": alternative["stats"].get("word_lyric_coverage_ratio"),
                                },
                            )
                        )
                has_lyric_source = isinstance(lyric_source_part, int)
                has_melody_source = isinstance(melody_source_part, int)
                if has_melody_source and not has_lyric_source:
                    findings.append(
                        _lint_finding(
                            "melody_source_requires_lyric_source",
                            target_index=target_idx,
                            part_index=part_index,
                            target_voice_part_id=target_voice_part_id,
                            section={"start_measure": start, "end_measure": end},
                            details={
                                "reason": "melody_source_requires_lyric_source",
                                "decision_type": decision_type,
                                "method": method,
                                "melody_source": {
                                    "part_index": melody_source_part,
                                    "voice_part_id": melody_source_voice_part_id,
                                },
                                "has_melody_source": has_melody_source,
                                "has_lyric_source": has_lyric_source,
                            },
                            failing_attributes={
                                "decision_type": decision_type,
                                "method": method,
                                "melody_source_part_index": melody_source_part,
                                "melody_source_voice_part_id": melody_source_voice_part_id,
                                "has_melody_source": has_melody_source,
                                "has_lyric_source": has_lyric_source,
                            },
                        )
                    )
                if has_lyric_source and not has_melody_source:
                    target_measures = set(range(start, end + 1))
                    if not (target_measures & native_sung_measures):
                        findings.append(
                        _lint_finding(
                            "lyric_source_without_target_notes",
                            target_index=target_idx,
                            part_index=part_index,
                            target_voice_part_id=target_voice_part_id,
                            section={"start_measure": start, "end_measure": end},
                            details={
                                "reason": "lyric_source_without_target_notes",
                                "has_lyric_source": has_lyric_source,
                                "has_melody_source": has_melody_source,
                                "native_sung_measure_overlap": False,
                            },
                            failing_attributes={
                                "has_lyric_source": has_lyric_source,
                                "has_melody_source": has_melody_source,
                                "native_sung_measure_overlap": False,
                            },
                            )
                        )
            if section.get("mode") != "derive":
                rest_hit = [m for m in range(start, end + 1) if m in native_sung_measures]
                if rest_hit:
                    findings.append(
                        _lint_finding(
                            "no_rest_when_target_has_native_notes",
                            target_index=target_idx,
                            part_index=part_index,
                            target_voice_part_id=target_voice_part_id,
                            section={"start_measure": start, "end_measure": end},
                            overlap_ranges=_collapse_measure_ranges(rest_hit),
                            failing_attributes={
                                "mode": section.get("mode"),
                                "overlap_measure_count": len(rest_hit),
                            },
                        )
                    )
            else:
                if target_is_visible:
                    claim_set = by_part_claims.setdefault(part_index, set())
                    for measure in range(start, end + 1):
                        claim_set.add(measure)

    # Group-level claim coverage for each part with timeline targets.
    for part_index in sorted(by_part_has_timeline_targets.keys()):
        source_measures = _part_sung_measures(score, part_index=part_index)
        claimed = by_part_claims.get(part_index, set())
        missing = sorted(m for m in source_measures if m not in claimed)
        if missing:
            findings.append(
                _lint_finding(
                    "same_clef_claim_coverage",
                    part_index=part_index,
                    missing_ranges=_collapse_measure_ranges(missing),
                    failing_attributes={
                        "missing_measure_count": len(missing),
                    },
                )
            )

    for (part_index, staff_scope), lane_ids in sorted(complete_scope_lanes.items()):
        density_by_measure = _staff_scope_measure_max_simultaneous_notes(
            score,
            part_index=part_index,
            staff_scope=staff_scope,
        )
        lane_counts = sheet_lane_counts(
            score,
            part_index=part_index,
            staff_scope=staff_scope,
        )
        minimum = lane_counts.peak
        maximum = lane_counts.most
        if minimum <= 0 or minimum <= len(lane_ids) <= maximum:
            continue
        peak_measures = [
            measure
            for measure, count in density_by_measure.items()
            if count == minimum
        ]
        findings.append(
            _lint_finding(
                "complete_split_scope_lane_count_mismatch",
                part_index=part_index,
                staff_scope=staff_scope,
                missing_ranges=_collapse_measure_ranges(sorted(peak_measures)),
                failing_attributes={
                    "staff_scope": staff_scope,
                    "maximum_simultaneous_note_count": minimum,
                    "minimum_lane_count": minimum,
                    "maximum_lane_count": maximum,
                    "visible_derived_lane_count": len(lane_ids),
                    "visible_derived_lane_ids": sorted(lane_ids),
                },
            )
        )

    for part_index, source_voice_part_id in sorted(complete_split_sources):
        source_density_by_measure = _source_voice_measure_max_simultaneous_notes(
            score,
            part_index=part_index,
            source_voice_part_id=source_voice_part_id,
        )
        failing_measures: List[int] = []
        duplicate_rank_measures: List[int] = []
        source_density_details: Dict[int, int] = {}
        visible_claim_details: Dict[int, int] = {}
        rank_details: Dict[int, List[int]] = {}
        visible_lane_ids: set[str] = set()
        for measure, required_count in sorted(source_density_by_measure.items()):
            if required_count <= 1:
                continue
            claim_key = (part_index, source_voice_part_id, measure)
            claimers = visible_same_part_source_claims.get(claim_key, set())
            ranks = visible_same_part_source_ranks.get(claim_key, set())
            claim_count = len(claimers)
            if claim_count < required_count:
                failing_measures.append(measure)
                source_density_details[measure] = required_count
                visible_claim_details[measure] = claim_count
                visible_lane_ids.update(claimers)
            if ranks and len(ranks) < min(required_count, claim_count):
                duplicate_rank_measures.append(measure)
                rank_details[measure] = sorted(ranks)
        common_payload = {
            "source_voice_part_id": source_voice_part_id,
            "source_max_simultaneous_notes_by_measure": source_density_details,
            "visible_output_lane_count_by_measure": visible_claim_details,
            "visible_output_lane_ids": sorted(visible_lane_ids),
        }
        if failing_measures:
            findings.append(
                _lint_finding(
                    "complete_split_source_underclaimed",
                    part_index=part_index,
                    source_voice_part_id=source_voice_part_id,
                    missing_ranges=_collapse_measure_ranges(failing_measures),
                    failing_attributes=common_payload,
                )
            )
        if duplicate_rank_measures:
            findings.append(
                _lint_finding(
                    "complete_split_duplicate_rank",
                    part_index=part_index,
                    source_voice_part_id=source_voice_part_id,
                    missing_ranges=_collapse_measure_ranges(duplicate_rank_measures),
                    failing_attributes={**common_payload, "rank_indices_by_measure": rank_details},
                )
            )

    # Preserve the existing compact-staff safeguard for native sibling voices.
    # The complete-split rules above cover same-source chords; this rule covers
    # a plan that only addresses some of a multi-voice staff.
    legacy_source_keys = {
        (part_index, source_voice_part_id)
        for part_index, source_voice_part_id, _measure in visible_same_part_source_claims
    }
    for part_index, source_voice_part_id in sorted(legacy_source_keys):
        if (part_index, source_voice_part_id) in complete_split_sources:
            continue
        parts = score.get("parts") or []
        if part_index < 0 or part_index >= len(parts) or not isinstance(parts[part_index], dict):
            continue
        analysis = _analyze_part_voice_parts(parts[part_index], part_index)
        if int(analysis.get("voice_part_count") or 0) <= 1:
            continue
        density_by_measure = _source_voice_measure_max_simultaneous_notes(
            score,
            part_index=part_index,
            source_voice_part_id=source_voice_part_id,
        )
        failing_measures: List[int] = []
        source_density_details: Dict[int, int] = {}
        visible_claim_details: Dict[int, int] = {}
        visible_lane_ids: set[str] = set()
        for measure, required_count in sorted(density_by_measure.items()):
            if required_count <= 1:
                continue
            claimers = visible_same_part_source_claims.get(
                (part_index, source_voice_part_id, measure), set()
            )
            if len(claimers) >= required_count:
                continue
            failing_measures.append(measure)
            source_density_details[measure] = required_count
            visible_claim_details[measure] = len(claimers)
            visible_lane_ids.update(claimers)
        if failing_measures:
            findings.append(
                _lint_finding(
                    "same_part_chord_source_underclaimed_by_visible_targets",
                    part_index=part_index,
                    source_voice_part_id=source_voice_part_id,
                    missing_ranges=_collapse_measure_ranges(failing_measures),
                    failing_attributes={
                        "source_max_simultaneous_notes_by_measure": source_density_details,
                        "visible_target_count_by_measure": visible_claim_details,
                        "visible_target_lane_ids": sorted(visible_lane_ids),
                    },
                )
            )

    return {"ok": len(findings) == 0, "findings": findings}


def _derived_part_indices(score: Dict[str, Any]) -> set[int]:
    """Return indices for visible parts appended by previous preprocessing."""
    indices: set[int] = set()
    parts = score.get("parts") or []
    transforms = score.get("voice_part_transforms")
    if isinstance(transforms, dict):
        for value in transforms.values():
            if not isinstance(value, dict):
                continue
            appended_ref = value.get("appended_part_ref")
            if not isinstance(appended_ref, dict):
                continue
            if bool(appended_ref.get("hidden_default_lane")):
                continue
            part_index = appended_ref.get("part_index")
            if isinstance(part_index, int):
                indices.add(part_index)
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        part_id = str(part.get("part_id") or "").strip()
        part_name = str(part.get("part_name") or "").strip()
        if part_id.startswith("P_DERIVED_") or "(Derived)" in part_name:
            indices.add(idx)
    return indices


def _lint_existing_target_voice_parts(
    score: Dict[str, Any], targets: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    parts = score.get("parts") or []
    for target_idx, target_entry in enumerate(targets):
        target = target_entry.get("target") or {}
        try:
            part_index = int(target.get("part_index", -1))
        except (TypeError, ValueError):
            continue
        target_voice_part_id = str(target.get("voice_part_id") or "").strip()
        if not target_voice_part_id or part_index < 0 or part_index >= len(parts):
            continue
        analysis = _analyze_part_voice_parts(parts[part_index], part_index)
        available_voice_part_ids = [
            str(vp.get("voice_part_id") or "")
            for vp in (analysis.get("voice_parts") or [])
            if str(vp.get("voice_part_id") or "")
        ]
        if target_voice_part_id not in available_voice_part_ids:
            findings.append(
                _lint_finding(
                    "invented_target_voice_part",
                    target_index=target_idx,
                    part_index=part_index,
                    target_voice_part_id=target_voice_part_id,
                    available_voice_part_ids=available_voice_part_ids,
                    failing_attributes={
                        "target_voice_part_id": target_voice_part_id,
                        "available_voice_part_ids": available_voice_part_ids,
                    },
                )
            )
    return findings


def _lint_same_part_target_completeness(
    score: Dict[str, Any], targets: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    parts = score.get("parts") or []
    timeline_targets_by_part: Dict[int, set[str]] = {}
    for target_entry in targets:
        sections = target_entry.get("sections") or []
        if not sections:
            continue
        target = target_entry.get("target") or {}
        part_index = int(target.get("part_index", -1))
        voice_part_id = str(target.get("voice_part_id") or "")
        if part_index < 0 or not voice_part_id:
            continue
        timeline_targets_by_part.setdefault(part_index, set()).add(voice_part_id)

    for part_index, actual_targets in sorted(timeline_targets_by_part.items()):
        if part_index < 0 or part_index >= len(parts):
            continue
        analysis = _analyze_part_voice_parts(parts[part_index], part_index)
        expected_targets = {
            str(vp.get("voice_part_id") or "")
            for vp in (analysis.get("voice_parts") or [])
            if str(vp.get("source_voice_id") or "") != "_default"
        }
        expected_targets = {vp for vp in expected_targets if vp}
        # Guard is meaningful only when there are sibling split lines.
        if len(expected_targets) <= 1:
            continue
        missing = sorted(expected_targets - actual_targets)
        if missing:
            findings.append(
                _lint_finding(
                    "same_part_target_completeness",
                    part_index=part_index,
                    expected_voice_part_ids=sorted(expected_targets),
                    actual_voice_part_ids=sorted(actual_targets),
                    missing_voice_part_ids=missing,
                    failing_attributes={
                        "expected_voice_part_ids": sorted(expected_targets),
                        "actual_voice_part_ids": sorted(actual_targets),
                    },
                )
            )
    return findings


def _lint_sections_contiguous_no_gaps(
    sections: Sequence[Dict[str, Any]], bars: Sequence[int]
) -> Optional[Dict[str, Any]]:
    """Each section starts at the source part's next bar: 57 after 33 when the score has no bars between."""
    if not sections:
        return None
    prev_end: Optional[int] = None
    for idx, section in enumerate(sections):
        start = int(section["start_measure"])
        end = int(section["end_measure"])
        if start > end:
            return {
                "issue": "invalid_range",
                "section_index": idx,
                "start_measure": start,
                "end_measure": end,
            }
        expected = None if prev_end is None else next((bar for bar in bars if bar > prev_end), prev_end + 1)
        if expected is not None and start != expected:
            return {
                "issue": "gap_or_overlap",
                "section_index": idx,
                "expected_start_measure": expected,
                "actual_start_measure": start,
                "previous_end_measure": prev_end,
            }
        prev_end = end
    return None


def _trivial_method_chord_size_mismatch_details(
    score: Dict[str, Any],
    *,
    source_part_index: int,
    source_voice_part_id: str,
    start_measure: int,
    end_measure: int,
    target_lane_count: int,
) -> Dict[str, Any]:
    parts = score.get("parts") or []
    if source_part_index < 0 or source_part_index >= len(parts):
        return {
            "reason": "source_part_out_of_range",
            "source_part_index": source_part_index,
            "source_voice_part_id": source_voice_part_id,
            "expected_simultaneous_note_count": 0,
            "target_lane_count": target_lane_count,
            "mismatch_count": 0,
            "mismatch_examples": [],
        }
    source_part = parts[source_part_index]
    source_notes = _resolve_source_notes_allow_lyricless(
        score,
        source_part_index=source_part_index,
        source_voice_part_id=source_voice_part_id,
    )
    if source_notes is None:
        return {
            "reason": "source_voice_part_not_found",
            "source_part_index": source_part_index,
            "source_voice_part_id": source_voice_part_id,
            "expected_simultaneous_note_count": 0,
            "target_lane_count": target_lane_count,
            "mismatch_count": 0,
            "mismatch_examples": [],
        }

    grouped: Dict[Tuple[int, float], int] = {}
    for note in source_notes:
        if (not _is_countable_sung_note(note)) or not _note_in_measure_range(
            note, (start_measure, end_measure)
        ):
            continue
        measure = int(note.get("measure_number") or 0)
        offset = round(float(note.get("offset_beats") or 0.0), 6)
        key = (measure, offset)
        grouped[key] = grouped.get(key, 0) + 1

    expected_simultaneous_note_count = max(grouped.values(), default=0)
    mismatch_examples: List[Dict[str, Any]] = []
    if expected_simultaneous_note_count > 1 and target_lane_count != expected_simultaneous_note_count:
        for (measure, offset), chord_note_count in sorted(grouped.items()):
            if chord_note_count == expected_simultaneous_note_count:
                mismatch_examples.append(
                    {
                        "measure_number": measure,
                        "offset_beats": offset,
                        "chord_note_count": chord_note_count,
                        "expected_simultaneous_note_count": expected_simultaneous_note_count,
                        "target_lane_count": target_lane_count,
                    }
                )

    mismatch_measures = sorted({int(item["measure_number"]) for item in mismatch_examples})
    return {
        "reason": "trivial_method_section_simultaneous_note_mismatch",
        "source_part_index": source_part_index,
        "source_voice_part_id": source_voice_part_id,
        "expected_simultaneous_note_count": expected_simultaneous_note_count,
        "target_lane_count": target_lane_count,
        "message": (
            "Trivial chord splitting requires the target lane count to match the "
            "maximum simultaneous note count in the source section."
        ),
        "mismatch_count": 1 if mismatch_examples else 0,
        "mismatch_ranges": _collapse_measure_ranges(mismatch_measures),
        "mismatch_examples": mismatch_examples[:8],
    }


def _count_trivial_split_target_lanes_for_section(
    targets: Sequence[Dict[str, Any]],
    *,
    part_index: int,
    start_measure: int,
    end_measure: int,
    source_part_index: int,
    source_voice_part_id: str,
) -> int:
    lane_ids: set[str] = set()
    for target_entry in targets:
        target = target_entry.get("target") or {}
        if int(target.get("part_index", -1)) != part_index:
            continue
        target_voice_part_id = str(target.get("voice_part_id") or "").strip()
        if not target_voice_part_id:
            continue
        for section in target_entry.get("sections") or []:
            if section.get("mode") != "derive":
                continue
            if str(section.get("decision_type") or "EXTRACT_FROM_VOICE") != "SPLIT_CHORDS_SELECT_NOTES":
                continue
            if int(section.get("start_measure", -1)) != start_measure:
                continue
            if int(section.get("end_measure", -1)) != end_measure:
                continue
            melody_source = section.get("melody_source") or {}
            if int(melody_source.get("part_index", -1)) != source_part_index:
                continue
            if str(melody_source.get("voice_part_id") or "").strip() != source_voice_part_id:
                continue
            lane_ids.add(target_voice_part_id)
            break
    return len(lane_ids)


def _native_sung_measures_for_target(
    score: Dict[str, Any], *, part_index: int, target_voice_part_id: str
) -> set[int]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return set()
    part = parts[part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    voice_parts = analysis.get("voice_parts") or []
    target = _find_voice_part_by_id(voice_parts, target_voice_part_id)
    if target is None:
        return set()
    source_voice = str(target.get("source_voice_id") or "")
    selected = _select_part_notes_for_voice(visible_notes(part.get("notes")), source_voice)
    return {
        int(note.get("measure_number") or 0)
        for note in selected
        if _is_countable_sung_note(note) and _has_bar(note)
    }


def _part_sung_measures(score: Dict[str, Any], *, part_index: int) -> set[int]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return set()
    notes = visible_notes(parts[part_index].get("notes"))
    return {
        int(note.get("measure_number") or 0)
        for note in notes
        if _is_countable_sung_note(note) and _has_bar(note)
    }


def _part_has_sung_material_in_range(
    score: Dict[str, Any], *, part_index: int, start_measure: int, end_measure: int
) -> bool:
    measures = _part_sung_measures(score, part_index=part_index)
    return any(start_measure <= m <= end_measure for m in measures)


def _part_has_word_lyric_in_range(
    score: Dict[str, Any], *, part_index: int, start_measure: int, end_measure: int
) -> bool:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return False
    notes = visible_notes(parts[part_index].get("notes"))
    for note in notes:
        if not _is_countable_sung_note(note):
            continue
        measure = int(note.get("measure_number") or 0)
        if measure < start_measure or measure > end_measure:
            continue
        lyric = str(note.get("lyric") or "").strip()
        if lyric and not lyric.startswith("+"):
            return True
    return False


def _source_voice_measure_max_simultaneous_notes(
    score: Dict[str, Any], *, part_index: int, source_voice_part_id: str
) -> Dict[int, int]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return {}
    part = parts[part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    target = _find_voice_part_by_id(analysis.get("voice_parts") or [], source_voice_part_id)
    if target is None:
        return {}
    source_voice = str(target.get("source_voice_id") or "")
    selected = _select_part_notes_for_voice(visible_notes(part.get("notes")), source_voice)
    grouped: Dict[tuple[int, float], int] = {}
    for note in selected:
        if not _is_countable_sung_note(note):
            continue
        measure = int(note.get("measure_number") or 0)
        if not _has_bar(note):
            continue
        onset = float(note.get("offset_beats") or 0.0)
        key = (measure, onset)
        grouped[key] = grouped.get(key, 0) + 1
    per_measure: Dict[int, int] = {}
    for (measure, _onset), count in grouped.items():
        per_measure[measure] = max(per_measure.get(measure, 0), count)
    return per_measure


def _source_voice_staff_scopes(
    score: Dict[str, Any], *, part_index: int, source_voice_part_id: str
) -> set[str]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return set()
    part = parts[part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    source = _find_voice_part_by_id(
        analysis.get("voice_parts") or [], source_voice_part_id
    )
    if source is None:
        return set()
    source_voice = str(source.get("source_voice_id") or "")
    return {
        _staff_scope_key(note)
        for note in (visible_notes(part.get("notes")))
        if _is_countable_sung_note(note)
        and _voice_key(note.get("voice")) == source_voice
    }


@dataclass(frozen=True)
class LaneCounts:
    peak: int
    real_voices: int
    most: int


def part_lane_counts(
    score: Dict[str, Any], *, part_index: int
) -> Dict[str, LaneCounts]:
    """Return lane bounds for each staff with countable sung notes in a part."""
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return {}
    scopes = {
        _staff_scope_key(note)
        for note in (visible_notes(parts[part_index].get("notes")))
        if _is_countable_sung_note(note)
    }
    return {
        scope: sheet_lane_counts(score, part_index=part_index, staff_scope=scope)
        for scope in sorted(scopes)
    }


def sheet_lane_counts(
    score: Dict[str, Any], *, part_index: int, staff_scope: str
) -> LaneCounts:
    """Return the allowed complete-split lane bounds for one staff scope."""
    density_by_measure = _staff_scope_measure_max_simultaneous_notes(
        score, part_index=part_index, staff_scope=staff_scope
    )
    peak = max(density_by_measure.values(), default=0)
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return LaneCounts(peak=peak, real_voices=0, most=peak)

    by_voice_onset: Dict[tuple[str, int, float], int] = {}
    for note in (visible_notes(parts[part_index].get("notes"))):
        if not _is_countable_sung_note(note) or _staff_scope_key(note) != staff_scope:
            continue
        measure = int(note.get("measure_number") or 0)
        if not _has_bar(note):
            continue
        voice = _voice_key(note.get("voice"))
        if voice == "_default":
            continue
        onset = round(float(note.get("offset_beats") or 0.0), 6)
        key = (voice, measure, onset)
        by_voice_onset[key] = by_voice_onset.get(key, 0) + 1

    voice_peaks: Dict[str, int] = {}
    for (voice, _measure, _onset), count in by_voice_onset.items():
        voice_peaks[voice] = max(voice_peaks.get(voice, 0), count)
    return LaneCounts(
        peak=peak,
        real_voices=len(voice_peaks),
        most=max(peak, sum(voice_peaks.values())),
    )


def _staff_scope_measure_max_simultaneous_notes(
    score: Dict[str, Any], *, part_index: int, staff_scope: str
) -> Dict[int, int]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return {}
    grouped: Dict[tuple[int, float], int] = {}
    for note in (visible_notes(parts[part_index].get("notes"))):
        if not _is_countable_sung_note(note) or _staff_scope_key(note) != staff_scope:
            continue
        measure = int(note.get("measure_number") or 0)
        if not _has_bar(note):
            continue
        onset = round(float(note.get("offset_beats") or 0.0), 6)
        key = (measure, onset)
        grouped[key] = grouped.get(key, 0) + 1
    per_measure: Dict[int, int] = {}
    for (measure, _onset), count in grouped.items():
        per_measure[measure] = max(per_measure.get(measure, 0), count)
    return per_measure


def _resolved_derived_lane(target_entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    output = target_entry.get("output")
    if not isinstance(output, dict):
        return None
    if not str(output.get("derived_lane_id") or "").strip():
        return None
    return output


@dataclass(frozen=True)
class _SectionLyricLine:
    """The text line that one section of a lane reads its words from."""

    syllables: List[Dict[str, Any]]  # in singing order, not cut to the section's bars
    own_staff: bool
    voice: Optional[str]
    measure_range: Tuple[int, int]
    section_index: int


@dataclass
class _TimelineLane:
    """One lane with its notes and words, before it is checked and saved."""

    part_index: int
    target_voice_part_id: str
    target_voice: str
    split_shared_note_policy: str
    notes: List[Dict[str, Any]]
    source_notes: List[Dict[str, Any]]
    section_results: List[Dict[str, Any]]
    propagated: bool
    first_source_ref: Optional[Dict[str, Any]]
    lyric_lines: List[_SectionLyricLine]
    warnings: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class _HeldSyllable:
    """A syllable of a word the lane is singing, and the lane note that must sing it."""

    syllable: Dict[str, Any]
    note: Dict[str, Any]
    joins: bool  # False when a tied note without text starts on the syllable's beat
    section_index: int


def _source_part_indices(target_entry: Dict[str, Any], key: str) -> set[int]:
    """The parts a lane's sections read their notes (melody_source) or words (lyric_source) from."""
    return {
        int(section[key]["part_index"])
        for section in target_entry.get("sections") or []
        if isinstance(section.get(key), dict)
    }


def _prebuild_timeline_lane(
    score: Dict[str, Any], target_entry: Dict[str, Any]
) -> Optional[_TimelineLane]:
    """Build a lane ahead of saving, or return None to leave it to the save step.

    The save step reports a lane that can't be built, and it is the only one that
    sees the lanes saved before it, should a lane read from one of those.
    """
    if not target_entry.get("sections"):
        return None
    read_parts = (
        _source_part_indices(target_entry, "melody_source")
        | _source_part_indices(target_entry, "lyric_source")
    )
    if any(index >= len(score.get("parts") or []) for index in read_parts):
        return None
    lane = _build_timeline_lane(score, target_entry)
    return lane if isinstance(lane, _TimelineLane) else None


def _place_held_syllables(
    score: Dict[str, Any],
    targets: Sequence[Dict[str, Any]],
    lanes: Sequence[Optional[_TimelineLane]],
) -> None:
    """Give each lane the rest of a word it has started and is still holding.

    A split never changes the printed notes, so a syllable that starts while the
    lane holds a note joins that note's text. A note with several syllables could
    also hide a printed note that the split lost. So a syllable joins only when
    every printed note of the part is in one of its lanes, and the held note has
    the start, pitch and length it is printed with.
    """
    by_part: Dict[int, List[Tuple[Dict[str, Any], Optional[_TimelineLane]]]] = {}
    for target_entry, lane in zip(targets, lanes, strict=True):
        by_part.setdefault(int(target_entry["target"]["part_index"]), []).append((target_entry, lane))
    for part_index, part_targets in by_part.items():
        part_lanes = [lane for _, lane in part_targets if lane is not None]
        if len(part_lanes) < len(part_targets):
            continue
        held_by_lane = [_find_held_syllables(lane) for lane in part_lanes]
        if not any(held_by_lane):
            continue
        lost_notes = _printed_notes_not_copied(score, part_index, part_lanes)
        for (target_entry, _), lane, held_syllables in zip(
            part_targets, part_lanes, held_by_lane, strict=True
        ):
            printed = {
                _note_signature(note)
                for index in {part_index} | _source_part_indices(target_entry, "melody_source")
                for note in visible_notes(score["parts"][index].get("notes"))
            }
            refused: List[_HeldSyllable] = []
            for held in held_syllables:
                if not held.joins:
                    _copy_lyric_fields(held.note, held.syllable)
                elif lost_notes or _note_signature(held.note) not in printed:
                    refused.append(held)
                    continue
                else:
                    join_syllables(held.note, held.syllable)
                _count_syllable_as_sung(lane.section_results[held.section_index], held.syllable)
            if refused:
                lane.warnings.append(
                    _held_syllables_not_joined_warning(part_index, lane, refused, lost_notes)
                )


def _find_held_syllables(lane: _TimelineLane) -> List[_HeldSyllable]:
    """Find the syllables a lane drops while it is still singing their word.

    For each word of the text line, in order:
        a lane note already has the syllable                   -> nothing to do
        the lane has not sung an earlier syllable of the word  -> leave it: the lane keeps holding
        a tied lane note without text starts on that beat      -> that note sings it
        the lane still holds the note with the syllable before -> it joins that note
        otherwise (the lane rests, or it moved on)             -> leave it
    """
    found: List[_HeldSyllable] = []
    sung = [note for note in lane.notes if _is_countable_sung_note(note)]
    for line in lane.lyric_lines:
        words = [
            note for note in line.syllables
            if _lyric_kind(note) == "word"
            and not _is_generated_solfege_lyric(note)
            and (line.voice is None or _voice_key(note.get("voice")) == line.voice)
        ]
        staves = {_staff_scope_key(note) for note in sung} if line.own_staff else {None}
        for staff in sorted(staves, key=str):
            syllable_at: Dict[float, Dict[str, Any]] = {}
            for note in words:
                if staff is None or _staff_scope_key(note) == staff:
                    syllable_at.setdefault(round(float(note.get("offset_beats") or 0.0), 6), note)
            lane_note_at = {
                round(float(note.get("offset_beats") or 0.0), 6): note
                for note in sung
                if staff is None or _staff_scope_key(note) == staff
            }
            singing: Optional[Dict[str, Any]] = None  # the lane note with the word's latest syllable
            word_goes_on = False
            for beat, syllable in sorted(syllable_at.items(), key=lambda item: item[0]):
                tag = str(syllable.get("syllabic") or "single").strip().lower()
                if not (word_goes_on and tag in {"middle", "end"}):
                    singing = None
                word_goes_on = tag in {"begin", "middle"}
                note = lane_note_at.get(beat)
                if (
                    note is not None
                    and _lyric_kind(note) == "word"
                    and note.get("lyric") == syllable.get("lyric")
                ):
                    singing = note
                    continue
                if singing is None or not _note_in_measure_range(syllable, line.measure_range):
                    continue
                if note is not None:
                    if note.get("tie_type") not in {"stop", "continue"} or _lyric_kind(note) == "word":
                        continue
                    singing = note
                else:
                    held_until = float(singing.get("offset_beats") or 0.0) + float(
                        singing.get("duration_beats") or 0.0
                    )
                    if beat >= held_until - 1e-6:
                        continue
                found.append(
                    _HeldSyllable(
                        syllable=syllable,
                        note=singing,
                        joins=note is None,
                        section_index=line.section_index,
                    )
                )
    return found


def _printed_notes_not_copied(
    score: Dict[str, Any], part_index: int, lanes: Sequence[_TimelineLane]
) -> List[Dict[str, Any]]:
    """Return the part's printed notes whose start and pitch are in none of its lanes."""
    def start_and_pitch(note: Dict[str, Any]) -> Tuple[float, float]:
        start, _, pitch = _note_signature(note)
        return start, pitch

    copied = {
        start_and_pitch(note)
        for lane in lanes for note in lane.notes if _is_countable_sung_note(note)
    }
    return [
        note for note in visible_notes(score["parts"][part_index].get("notes"))
        if _is_countable_sung_note(note) and start_and_pitch(note) not in copied
    ]


def _count_syllable_as_sung(section_result: Dict[str, Any], syllable: Dict[str, Any]) -> None:
    """Move a syllable from a section's dropped words to its sung ones."""
    dropped = section_result["dropped_source_lyrics"]
    still_dropped = [
        item for item in dropped
        if (item["offset_beats"], item["lyric"])
        != (float(syllable.get("offset_beats") or 0.0), syllable.get("lyric"))
    ]
    section_result["dropped_source_lyrics"] = still_dropped
    section_result["dropped_source_lyrics_count"] = len(still_dropped)
    section_result["mapped_source_lyrics_count"] += len(dropped) - len(still_dropped)


def _held_syllables_not_joined_warning(
    part_index: int,
    lane: _TimelineLane,
    refused: Sequence[_HeldSyllable],
    lost_notes: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Report syllables left out because the lane's notes do not match the printed ones."""
    wrong_notes = list(lost_notes) or [held.note for held in refused]
    warning = {
        "code": "held_syllables_not_joined",
        "reason": "printed_notes_not_copied" if lost_notes else "held_note_changed",
        "note_measures": sorted({int(note.get("measure_number") or 0) for note in wrong_notes}),
        "note_count": len(wrong_notes),
        "syllable_measures": sorted(
            {int(held.syllable.get("measure_number") or 0) for held in refused}
        ),
        "syllable_count": len(refused),
    }
    logger.warning(
        "held_syllables_not_joined part_index=%s lane=%s details=%s",
        part_index, lane.target_voice_part_id, warning,
    )
    return warning


def _execute_single_preprocess_target(
    score: Dict[str, Any],
    target_entry: Dict[str, Any],
    *,
    printed_index: Sequence[Tuple[float, float]],
    lane: Optional[_TimelineLane] = None,
) -> Dict[str, Any]:
    target_ref = target_entry["target"]
    sections = target_entry.get("sections") or []
    if sections:
        return _execute_timeline_sections(
            score, target_entry, printed_index=printed_index, lane=lane
        )
    actions = target_entry.get("actions") or []
    split_action = next((action for action in actions if action["type"] == "split_voice_part"), None)
    duplicate_actions = [
        action for action in actions if action["type"] == "duplicate_section_to_all_voice_parts"
    ]
    propagate_action = next(
        (action for action in actions if action["type"] == "propagate_lyrics"),
        None,
    )
    if split_action is None and propagate_action is None and not duplicate_actions:
        return _action_required(
            "invalid_plan_payload",
            "Plan target requires split_voice_part and/or propagate_lyrics action.",
            code="invalid_plan_payload",
        )

    if duplicate_actions:
        for duplicate_action in duplicate_actions:
            duplicate_result = _duplicate_section_to_all_voice_parts(
                score,
                target_part_index=target_ref["part_index"],
                source_part_index=duplicate_action["source"]["part_index"],
                source_voice_part_id=duplicate_action["source"]["voice_part_id"],
                start_measure=duplicate_action["start_measure"],
                end_measure=duplicate_action["end_measure"],
            )
            if duplicate_result is not None:
                return duplicate_result

    source_priority = []
    if propagate_action is not None:
        source_priority = propagate_action.get("source_priority") or []
    source_ref = source_priority[0] if source_priority else None
    split_policy = (split_action or {}).get("split_shared_note_policy", "duplicate_to_all")
    propagation_strategy = (
        (propagate_action or {}).get("strategy", "strict_onset")
    )
    propagation_policy = (
        (propagate_action or {}).get("policy", "fill_missing_only")
    )
    verse_number = (propagate_action or {}).get("verse_number", "1")
    copy_all_verses = bool((propagate_action or {}).get("copy_all_verses", False))
    section_overrides = (propagate_action or {}).get("section_overrides") or []

    result = _prepare_score_for_voice_part_legacy(
        score,
        part_index=target_ref["part_index"],
        voice_part_id=target_ref["voice_part_id"],
        allow_lyric_propagation=propagate_action is not None,
        source_voice_part_id=(
            source_ref["voice_part_id"] if isinstance(source_ref, dict) else None
        ),
        source_part_index=(
            source_ref["part_index"] if isinstance(source_ref, dict) else None
        ),
        split_shared_note_policy=split_policy,
        propagation_strategy=propagation_strategy,
        propagation_policy=propagation_policy,
        verse_number=verse_number,
        copy_all_verses=copy_all_verses,
        section_overrides=section_overrides,
        derived_lane=_resolved_derived_lane(target_entry),
        printed_index=printed_index,
    )
    if (
        _feature_flag_enabled("VOICE_PART_REPAIR_LOOP_ENABLED")
        and result.get("status") == "action_required"
        and result.get("action") == "validation_failed_needs_review"
        and propagate_action is not None
    ):
        repair_attempts: List[Dict[str, Any]] = []
        candidate_strategies = [
            strategy_name
            for strategy_name in ["overlap_best_match", "syllable_flow", "strict_onset"]
            if strategy_name != propagation_strategy
        ]
        max_retries = _env_int("VOICE_PART_REPAIR_MAX_RETRIES", 2)
        for attempt_index, strategy_name in enumerate(
            candidate_strategies[:max_retries], start=1
        ):
            retry_result = _prepare_score_for_voice_part_legacy(
                score,
                part_index=target_ref["part_index"],
                voice_part_id=target_ref["voice_part_id"],
                allow_lyric_propagation=True,
                source_voice_part_id=(
                    source_ref["voice_part_id"] if isinstance(source_ref, dict) else None
                ),
                source_part_index=(
                    source_ref["part_index"] if isinstance(source_ref, dict) else None
                ),
                split_shared_note_policy=split_policy,
                propagation_strategy=strategy_name,
                propagation_policy=propagation_policy,
                verse_number=verse_number,
                copy_all_verses=copy_all_verses,
                section_overrides=section_overrides,
                derived_lane=_resolved_derived_lane(target_entry),
                printed_index=printed_index,
            )
            repair_attempts.append(
                {
                    "attempt": attempt_index,
                    "strategy": strategy_name,
                    "status": retry_result.get("status"),
                    "action": retry_result.get("action"),
                    "validation": _summarize_validation_issues(
                        retry_result.get("validation") or {}
                    ),
                }
            )
            if retry_result.get("status") in {"ready", "ready_with_warnings"}:
                metadata = retry_result.setdefault("metadata", {})
                metadata["repair_loop"] = {
                    "attempted": True,
                    "attempt_count": attempt_index,
                    "resolved_with_strategy": strategy_name,
                    "attempts": repair_attempts,
                }
                return retry_result
        result["repair_loop"] = {
            "attempted": True,
            "attempt_count": len(repair_attempts),
            "attempts": repair_attempts,
            "escalated": True,
            "summary": _summarize_validation_issues(result.get("validation") or {}),
        }

    if result.get("status") in {"ready", "ready_with_warnings", "action_required"}:
        metadata = result.setdefault("metadata", {})
        metadata["plan_applied"] = True
        metadata["section_overrides_received"] = len(section_overrides)
        metadata["split_shared_note_policy"] = split_policy
    return result


def _generate_same_part_voice_part_derivations(
    *,
    source_score: Dict[str, Any],
    target_score: Dict[str, Any],
    part_index: int,
    primary_voice_part_id: str,
    initial_source_musicxml_path: Optional[str] = None,
    explicit_target_voice_part_ids: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    source_parts = source_score.get("parts") or []
    target_parts = target_score.get("parts") or []
    if part_index < 0 or part_index >= len(source_parts) or part_index >= len(target_parts):
        return None
    part = source_parts[part_index]
    target_part = target_parts[part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    voice_parts = analysis.get("voice_parts") or []
    if len(voice_parts) <= 1:
        return None

    # Chain materialization by reusing latest output path as next source.
    current_score = deepcopy(target_score)
    source_musicxml_path = (
        str(initial_source_musicxml_path)
        if isinstance(initial_source_musicxml_path, str) and initial_source_musicxml_path
        else _resolve_source_musicxml_path(current_score)
    )
    last_result: Optional[Dict[str, Any]] = None
    for vp in voice_parts:
        vp_id = str(vp.get("voice_part_id") or "")
        source_voice_id = str(vp.get("source_voice_id") or "")
        # For grouped generation, focus on split lines (exclude _default unison lane)
        # so requesting one line per staff yields the expected SATB-style siblings.
        if source_voice_id == "_default":
            continue
        if not vp_id or vp_id == primary_voice_part_id:
            continue
        if explicit_target_voice_part_ids and vp_id in explicit_target_voice_part_ids:
            continue
        voice_priority = {
            str(item.get("source_voice_id")): idx for idx, item in enumerate(voice_parts)
        }
        selected_notes = _select_part_notes_for_voice(
            visible_notes(part.get("notes")),
            source_voice_id,
            split_shared_note_policy="duplicate_to_all",
            voice_priority=voice_priority,
        )
        vp_text = vp_id.lower()
        prefer_high = (
            "voice part 1" in vp_text or "soprano" in vp_text or "tenor" in vp_text
        )
        selected_notes = _enforce_non_overlapping_sequence(
            selected_notes, prefer_high=prefer_high
        )
        transformed_part = dict(target_part)
        transformed_part["_source_part_index"] = part_index
        transformed_part["_source_part_id"] = target_part.get("part_id")
        transformed_part["_raw_source_part_id"] = target_part.get("raw_part_id")
        transformed_part["_source_part_name"] = target_part.get("part_name")
        transformed_part["notes"] = selected_notes
        transformed_part["part_name"] = vp_id

        current_score["source_musicxml_path"] = source_musicxml_path
        result = _finalize_transform_result(
            current_score,
            part_index=part_index,
            target_voice_part_id=vp_id,
            source_voice_part_id=None,
            source_part_index=part_index,
            transformed_part=transformed_part,
            propagated=False,
            status="ready",
            validation={
                "lyric_coverage_ratio": 1.0 if _part_has_any_lyric(selected_notes) else 0.0,
                "source_alignment_ratio": 1.0,
                "missing_lyric_sung_note_count": 0,
                "lyric_exempt_note_count": 0,
                "unresolved_measures": [],
            },
            source_musicxml_path=source_musicxml_path,
            target_source_voice_id=source_voice_id,
        )
        if result.get("status") not in {"ready", "ready_with_warnings"}:
            return result
        current_score = result.get("score", current_score)
        source_musicxml_path = result.get("modified_musicxml_path") or source_musicxml_path
        last_result = result

    if last_result is None:
        return None
    return last_result


def _build_timeline_lane(
    score: Dict[str, Any], target_entry: Dict[str, Any]
) -> _TimelineLane | Dict[str, Any]:
    """Pick one lane's notes and words, section by section; or return why it can't be done."""
    target_ref = target_entry["target"]
    part_index = int(target_ref["part_index"])
    target_voice_part_id = str(target_ref["voice_part_id"])
    verse_number = _normalize_verse_number(target_entry.get("verse_number", "1"))
    copy_all_verses = bool(target_entry.get("copy_all_verses", False))
    split_shared_note_policy = str(
        target_entry.get("split_shared_note_policy", "duplicate_to_all")
    ).strip()

    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return _action_required(
            "invalid_part_index",
            f"part_index {part_index} is out of range.",
            part_index=part_index,
        )

    source_score = deepcopy(score)
    part = source_score["parts"][part_index]
    analysis = _analyze_part_voice_parts(part, part_index)
    voice_parts = analysis["voice_parts"]
    if not voice_parts:
        return _action_required(
            "missing_voice_parts",
            "No voiced note events were found in the selected part.",
            part_index=part_index,
        )

    target_meta = _resolve_target_voice_part(
        voice_parts,
        voice_id=None,
        voice_part_id=target_voice_part_id,
    )
    if target_meta is None:
        return _action_required(
            "target_voice_part_not_found",
            "Requested voice part was not found in the selected part.",
            part_index=part_index,
            voice_part_options=[vp["voice_part_id"] for vp in voice_parts],
        )
    target_voice = str(target_meta["source_voice_id"])
    voice_priority = {
        str(vp["source_voice_id"]): idx for idx, vp in enumerate(voice_parts)
    }
    working_notes = _select_part_notes_for_voice(
        visible_notes(part.get("notes")),
        target_voice,
        split_shared_note_policy=split_shared_note_policy,
        voice_priority=voice_priority,
    )
    source_notes_for_validation: List[Dict[str, Any]] = []
    section_results: List[Dict[str, Any]] = []
    section_quality_issues: List[Dict[str, Any]] = []
    propagated = False
    first_source_ref: Optional[Dict[str, Any]] = None
    lyric_lines: List[_SectionLyricLine] = []

    for section in target_entry.get("sections") or []:
        start_measure = int(section["start_measure"])
        end_measure = int(section["end_measure"])
        mode = str(section["mode"])
        decision_type = str(section.get("decision_type") or "EXTRACT_FROM_VOICE")
        method = str(section.get("method") or "trivial")
        before_lyric_count = _count_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        before_word_lyric_count = _count_word_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        before_extension_lyric_count = _count_extension_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        copied_note_count = 0
        propagation_diag: Optional[Dict[str, Any]] = None

        if mode == "rest":
            working_notes = [
                dict(note)
                for note in working_notes
                if not _note_in_measure_range(note, (start_measure, end_measure))
            ]
            working_notes.extend(
                _build_section_rest_notes(
                    source_score=source_score,
                    part_index=part_index,
                    target_voice=target_voice,
                    start_measure=start_measure,
                    end_measure=end_measure,
                )
            )
        else:
            melody_source = section.get("melody_source")
            if isinstance(melody_source, dict):
                if decision_type == "SPLIT_CHORDS_SELECT_NOTES":
                    copied_note_count = _split_chords_select_notes_into_target(
                        working_notes=working_notes,
                        source_score=source_score,
                        target_voice=target_voice,
                        target_voice_rank=int(voice_priority.get(target_voice, 0)),
                        target_voice_part_count=len(voice_parts),
                        target_part_index=part_index,
                        source_part_index=int(melody_source["part_index"]),
                        source_voice_part_id=str(melody_source["voice_part_id"]),
                        start_measure=start_measure,
                        end_measure=end_measure,
                        method=method,
                        split_selector=str(section.get("split_selector") or "upper"),
                        rank_index=int(section.get("rank_index") or 0),
                        rank_fallback=str(section.get("rank_fallback") or "greedy"),
                        split_shared_note_policy=str(
                            section.get("split_shared_note_policy") or split_shared_note_policy
                        ),
                        preserve_source_lyrics=_should_preserve_copied_melody_lyrics(
                            melody_source, section.get("lyric_source")
                        ),
                    )
                else:
                    copied_note_count = _copy_section_melody_into_target(
                        working_notes=working_notes,
                        source_score=source_score,
                        target_voice=target_voice,
                        target_part_index=part_index,
                        source_part_index=int(melody_source["part_index"]),
                        source_voice_part_id=str(melody_source["voice_part_id"]),
                        start_measure=start_measure,
                        end_measure=end_measure,
                        preserve_source_lyrics=_should_preserve_copied_melody_lyrics(
                            melody_source, section.get("lyric_source")
                        ),
                    )
            lyric_source = section.get("lyric_source")
            if isinstance(lyric_source, dict):
                source_line = section.get("lyric_source_line")
                line_voice: Optional[str] = None
                own_voice_exception = False
                uncut_source_notes: Optional[List[Dict[str, Any]]] = None
                if (
                    not isinstance(melody_source, dict)
                    and not _has_sung_note_in_measure_range(
                        working_notes,
                        start_measure=start_measure,
                        end_measure=end_measure,
                    )
                ):
                    return _action_required(
                        "lyric_source_without_target_notes",
                        (
                            "Section uses lyric_source without melody_source, but target lane "
                            "has no notes in this range."
                        ),
                        part_index=part_index,
                        target_voice_part=target_voice_part_id,
                        section_start_measure=start_measure,
                        section_end_measure=end_measure,
                    )
                if section.get("lyric_strategy") == "staff_line":
                    source_part_index = int(lyric_source["part_index"])
                    source_parts = source_score.get("parts") or []
                    source_part = (source_parts[source_part_index]
                                   if 0 <= source_part_index < len(source_parts) else None)
                    source_voice_parts = (_analyze_part_voice_parts(source_part, source_part_index)["voice_parts"]
                                          if source_part is not None else [])
                    source_meta = _find_voice_part_by_id(
                        source_voice_parts,
                        str(lyric_source["voice_part_id"]),
                    )
                    if isinstance(source_line, dict) and source_line["voice_part_id"] is not None:
                        line_meta = _find_voice_part_by_id(
                            source_voice_parts, source_line["voice_part_id"]
                        )
                        if line_meta is None:
                            source_meta = None
                        else:
                            line_voice = str(line_meta["source_voice_id"])
                            own_voice_exception = (
                                source_line["voice_part_id"] == lyric_source["voice_part_id"]
                            )
                    staves = {_staff_scope_key(note) for note in working_notes
                              if _is_countable_sung_note(note)}
                    override_source_notes = (
                        [note for note in visible_notes(source_part.get("notes"))
                         if _is_countable_sung_note(note) and _staff_scope_key(note) in staves]
                        if source_meta is not None else None
                    )
                elif isinstance(source_line, dict) and isinstance(source_line.get("staff"), str):
                    uncut_source_notes = _resolve_staff_lyric_source_notes(
                        source_score,
                        source_part_index=int(lyric_source["part_index"]),
                        staff=source_line["staff"],
                        source_voice_part_id=source_line.get("voice_part_id"),
                        verse_number=verse_number,
                        copy_all_verses=copy_all_verses,
                    )
                    override_source_notes = (
                        [note for note in uncut_source_notes
                         if _note_in_measure_range(note, (start_measure, end_measure))]
                        if uncut_source_notes is not None else None
                    )
                else:
                    override_source_notes = _resolve_source_notes(
                        source_score,
                        source_part_index=int(lyric_source["part_index"]),
                        source_voice_part_id=str(lyric_source["voice_part_id"]),
                    )
                if override_source_notes is None:
                    return _action_required(
                        "invalid_section_source",
                        (
                            "Selected section lyric source is invalid for lyric propagation."
                        ),
                        part_index=part_index,
                        target_voice_part=target_voice_part_id,
                        section_start_measure=start_measure,
                        section_end_measure=end_measure,
                    )
                if first_source_ref is None:
                    first_source_ref = {
                        "part_index": int(lyric_source["part_index"]),
                        "voice_part_id": str(lyric_source["voice_part_id"]),
                    }
                source_notes_for_validation.extend(override_source_notes)
                propagated = True
                lyric_lines.append(
                    _SectionLyricLine(
                        syllables=[
                            item["note"]
                            for item in _build_source_timeline(
                                uncut_source_notes or override_source_notes,
                                verse_number=verse_number,
                                copy_all_verses=copy_all_verses,
                            )
                        ],
                        own_staff=section.get("lyric_strategy") == "staff_line",
                        voice=line_voice,
                        measure_range=(start_measure, end_measure),
                        section_index=len(section_results),
                    )
                )
                working_notes, propagation_diag = _propagate_lyrics(
                    target_notes=working_notes,
                    source_notes=override_source_notes,
                    strategy=str(section.get("lyric_strategy") or "strict_onset"),
                    policy=str(section.get("lyric_policy") or "fill_missing_only"),
                    verse_number=verse_number,
                    copy_all_verses=copy_all_verses,
                    measure_range=(start_measure, end_measure),
                    line_voice=line_voice,
                    own_voice_exception=own_voice_exception,
                )

        after_lyric_count = _count_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        after_word_lyric_count = _count_word_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        after_extension_lyric_count = _count_extension_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        section_missing = _count_missing_lyric_sung_notes_in_range(
            working_notes, start_measure, end_measure
        )
        copied_word_lyric_count = max(0, after_word_lyric_count - before_word_lyric_count)
        copied_extension_lyric_count = max(
            0, after_extension_lyric_count - before_extension_lyric_count
        )
        section_results.append(
            {
                "section_mode": mode,
                "decision_type": decision_type,
                "method": method,
                "start_measure": start_measure,
                "end_measure": end_measure,
                "copied_note_count": copied_note_count,
                "copied_lyric_count": max(0, after_lyric_count - before_lyric_count),
                "copied_word_lyric_count": copied_word_lyric_count,
                "copied_extension_lyric_count": copied_extension_lyric_count,
                "missing_lyric_sung_note_count": section_missing,
                "source_lyric_candidates_count": (
                    int(propagation_diag.get("source_lyric_candidates_count", 0))
                    if isinstance(propagation_diag, dict)
                    else 0
                ),
                "mapped_source_lyrics_count": (
                    int(propagation_diag.get("mapped_source_lyrics_count", 0))
                    if isinstance(propagation_diag, dict)
                    else 0
                ),
                "dropped_source_lyrics_count": (
                    int(propagation_diag.get("dropped_source_lyrics_count", 0))
                    if isinstance(propagation_diag, dict)
                    else 0
                ),
                "dropped_source_lyrics": (
                    list(propagation_diag.get("dropped_source_lyrics") or [])
                    if isinstance(propagation_diag, dict)
                    else []
                ),
            }
        )
        lyric_source = section.get("lyric_source")
        if (
            mode == "derive"
            and section.get("lyric_strategy") != "staff_line"
            and copied_note_count > 0
            and isinstance(lyric_source, dict)
            and isinstance(lyric_source.get("part_index"), int)
            and isinstance(lyric_source.get("voice_part_id"), str)
        ):
            source_stats = _lyric_stats_for_voice_part_range(
                score=source_score,
                part_index=int(lyric_source["part_index"]),
                voice_part_id=str(lyric_source["voice_part_id"]),
                start_measure=start_measure,
                end_measure=end_measure,
            )
            target_stats = _lyric_stats_for_notes_range(
                working_notes,
                start_measure=start_measure,
                end_measure=end_measure,
            )
            if (
                source_stats["word_lyric_note_count"] > 0
                and target_stats["word_lyric_note_count"] == 0
                and target_stats["extension_lyric_note_count"] > 0
            ):
                section_quality_issues.append(
                    {
                        "code": "extension_only_output_with_word_source_available",
                        "start_measure": start_measure,
                        "end_measure": end_measure,
                        "decision_type": decision_type,
                        "method": method,
                        "lyric_source": {
                            "part_index": int(lyric_source["part_index"]),
                            "voice_part_id": str(lyric_source["voice_part_id"]),
                        },
                        "source_stats": source_stats,
                        "target_stats": target_stats,
                    }
                )

    if section_quality_issues:
        return _action_required(
            "section_lyric_quality_failed",
            "Section-level lyric quality check failed. Selected lyric sources produced extension-only output where words are available.",
            part_index=part_index,
            target_voice_part=target_voice_part_id,
            section_quality_issues=section_quality_issues,
            section_results=section_results,
        )

    working_notes.sort(
        key=lambda row: (
            int(row.get("measure_number") or 0),
            float(row.get("offset_beats") or 0.0),
            float(row.get("pitch_midi") or 0.0),
        )
    )
    vp_text = str(target_voice_part_id).lower()
    prefer_high = "voice part 1" in vp_text or "soprano" in vp_text or "tenor" in vp_text
    working_notes = _enforce_non_overlapping_sequence(
        working_notes, prefer_high=prefer_high
    )
    return _TimelineLane(
        part_index=part_index,
        target_voice_part_id=target_voice_part_id,
        target_voice=target_voice,
        split_shared_note_policy=split_shared_note_policy,
        notes=working_notes,
        source_notes=source_notes_for_validation,
        section_results=section_results,
        propagated=propagated,
        first_source_ref=first_source_ref,
        lyric_lines=lyric_lines,
    )


def _execute_timeline_sections(
    score: Dict[str, Any],
    target_entry: Dict[str, Any],
    *,
    allow_repair: bool = True,
    printed_index: Sequence[Tuple[float, float]],
    lane: Optional[_TimelineLane] = None,
) -> Dict[str, Any]:
    """Check one lane and save it into the score. Builds the lane unless it is given."""
    if lane is None:
        built = _build_timeline_lane(score, target_entry)
        if not isinstance(built, _TimelineLane):
            return built
        lane = built
    derived_lane = _resolved_derived_lane(target_entry)
    part_index = lane.part_index
    target_voice_part_id = lane.target_voice_part_id
    working_notes = lane.notes
    section_results = lane.section_results
    first_source_ref = lane.first_source_ref
    source_score = deepcopy(score)
    part = source_score["parts"][part_index]
    transformed_part = dict(part)
    transformed_part["_source_part_index"] = part_index
    transformed_part["_source_part_id"] = part.get("part_id")
    transformed_part["_raw_source_part_id"] = part.get("raw_part_id")
    transformed_part["_source_part_name"] = part.get("part_name")
    transformed_part["notes"] = [dict(note) for note in working_notes]
    transformed_part["part_name"] = target_voice_part_id

    validation = _validate_transformed_notes(
        transformed_notes=working_notes,
        source_notes=lane.source_notes,
        printed_index=printed_index,
    )
    structural = validation.get("structural") or {}
    if structural.get("hard_fail"):
        failing_ranges = _collapse_measure_ranges(
            structural.get("structural_unresolved_measures") or []
        )
        if (
            allow_repair
            and _feature_flag_enabled("VOICE_PART_REPAIR_LOOP_ENABLED")
            and failing_ranges
        ):
            patched_entry = deepcopy(target_entry)
            for section in patched_entry.get("sections") or []:
                s_start = int(section["start_measure"])
                s_end = int(section["end_measure"])
                overlaps = any(
                    not (s_end < region["start"] or s_start > region["end"])
                    for region in failing_ranges
                )
                if not overlaps:
                    continue
                # Deprecated internal-only repair fallback. Public plans cannot request B.
                section["method"] = "B"
                section["lyric_policy"] = "replace_all"
                section["lyric_strategy"] = "syllable_flow"
                if section.get("mode") == "derive":
                    section["decision_type"] = "SPLIT_CHORDS_SELECT_NOTES"
                    if section.get("melody_source") is None:
                        section["melody_source"] = {
                            "part_index": part_index,
                            "voice_part_id": target_voice_part_id,
                        }
                    vp_text = str(target_voice_part_id).lower()
                    section["split_selector"] = (
                        "upper" if "voice part 1" in vp_text or "soprano" in vp_text or "tenor" in vp_text else "lower"
                    )
            retry = _execute_timeline_sections(
                score, patched_entry, allow_repair=False, printed_index=printed_index
            )
            meta = retry.setdefault("metadata", {})
            meta["repair_loop"] = {
                "attempted": True,
                "attempt_count": 1,
                "reason": "structural_validation_failed",
                "failing_ranges": failing_ranges,
            }
            return retry
        return _action_required(
            "structural_validation_failed",
            "Derived section output is not synthesis-safe (monophony/overlap checks failed).",
            part_index=part_index,
            target_voice_part=target_voice_part_id,
            validation=validation,
            section_results=section_results,
            failing_ranges=failing_ranges,
            failed_validation_rules=[
                _postflight_finding(
                    "structural_validation_failed",
                    failing_attributes={
                        "max_simultaneous_notes": structural.get("max_simultaneous_notes"),
                        "simultaneous_conflict_count": structural.get("simultaneous_conflict_count"),
                        "overlap_conflict_count": structural.get("overlap_conflict_count"),
                    },
                    impacted_measures=structural.get("structural_unresolved_measures") or [],
                    impacted_ranges=failing_ranges,
                )
            ],
        )
    status = "ready"
    warnings: List[Dict[str, Any]] = list(lane.warnings)
    if validation["missing_lyric_sung_note_count"] > 0:
        if validation["lyric_coverage_ratio"] >= 0.90:
            status = "ready_with_warnings"
            warnings.append(
                {
                    "code": "partial_lyric_coverage",
                    "missing_note_count": validation["missing_lyric_sung_note_count"],
                    "lyric_coverage_ratio": validation["lyric_coverage_ratio"],
                    "unresolved_measures": validation["unresolved_measures"][:10],
                }
            )
        else:
            failing_ranges = _collapse_measure_ranges(validation.get("unresolved_measures") or [])
            return _action_required(
                "validation_failed_needs_review",
                "Lyric propagation did not meet minimum coverage.",
                part_index=part_index,
                target_voice_part=target_voice_part_id,
                validation=validation,
                section_results=section_results,
                failing_ranges=failing_ranges,
                failed_validation_rules=[
                    _postflight_finding(
                        "validation_failed_needs_review",
                        failing_attributes={
                            "missing_lyric_sung_note_count": validation["missing_lyric_sung_note_count"],
                            "lyric_coverage_ratio": validation["lyric_coverage_ratio"],
                            "word_lyric_coverage_ratio": validation["word_lyric_coverage_ratio"],
                        },
                        impacted_measures=validation.get("unresolved_measures") or [],
                        impacted_ranges=failing_ranges,
                    )
                ],
                review_materialization={
                    **_build_review_materialization_payload(
                        score=source_score,
                        part_index=part_index,
                        target_voice_part_id=target_voice_part_id,
                        source_voice_part_id=(
                            str(first_source_ref["voice_part_id"]) if first_source_ref else None
                        ),
                        source_part_index=(
                            int(first_source_ref["part_index"]) if first_source_ref else part_index
                        ),
                        transformed_part=transformed_part,
                        propagated=lane.propagated,
                        validation=validation,
                        warnings=warnings,
                        source_musicxml_path=_resolve_source_musicxml_path(score),
                        target_source_voice_id=lane.target_voice,
                    ),
                    "metadata": {
                        "plan_applied": True,
                        "plan_mode": "timeline_sections",
                        "section_count": len(target_entry.get("sections") or []),
                        "split_shared_note_policy": lane.split_shared_note_policy,
                        "section_results": section_results,
                    },
                },
            )
    min_word_ratio = _env_float("VOICE_PART_MIN_WORD_LYRIC_COVERAGE_RATIO", 0.15)
    warn_floor_ratio = _env_float("VOICE_PART_MIN_WORD_LYRIC_WARN_FLOOR_RATIO", 0.75)
    if (
        validation["source_word_lyric_note_count"] > 0
        and validation["word_lyric_coverage_ratio"] < min_word_ratio
    ):
        if validation["word_lyric_coverage_ratio"] >= max(0.0, min_word_ratio * warn_floor_ratio):
            status = "ready_with_warnings"
            warnings.append(
                {
                    "code": "low_word_lyric_coverage",
                    "rule_name": get_postflight_validation_spec("low_word_lyric_coverage").name,
                    "word_lyric_coverage_ratio": validation["word_lyric_coverage_ratio"],
                    "min_required_word_lyric_coverage_ratio": min_word_ratio,
                    "extension_lyric_ratio": validation["extension_lyric_ratio"],
                    "rule_metadata": _postflight_finding(
                        "low_word_lyric_coverage",
                        failing_attributes={
                            "word_lyric_coverage_ratio": validation["word_lyric_coverage_ratio"],
                            "min_required_word_lyric_coverage_ratio": min_word_ratio,
                            "extension_lyric_ratio": validation["extension_lyric_ratio"],
                        },
                        impacted_measures=validation.get("unresolved_measures") or [],
                        impacted_ranges=_collapse_measure_ranges(
                            validation.get("unresolved_measures") or []
                        ),
                    ),
                }
            )
        else:
            return _action_required(
                "word_lyric_coverage_too_low",
                "Word-lyric coverage is too low. Output is dominated by extension-only lyrics.",
                part_index=part_index,
                target_voice_part=target_voice_part_id,
                validation=validation,
                min_required_word_lyric_coverage_ratio=min_word_ratio,
                section_results=section_results,
                failed_validation_rules=[
                    _postflight_finding(
                        "word_lyric_coverage_too_low",
                        failing_attributes={
                            "word_lyric_coverage_ratio": validation["word_lyric_coverage_ratio"],
                            "min_required_word_lyric_coverage_ratio": min_word_ratio,
                            "extension_lyric_ratio": validation["extension_lyric_ratio"],
                        },
                        impacted_measures=validation.get("unresolved_measures") or [],
                        impacted_ranges=_collapse_measure_ranges(
                            validation.get("unresolved_measures") or []
                        ),
                    )
                ],
            )

    result = _finalize_transform_result(
        source_score,
        part_index=part_index,
        target_voice_part_id=target_voice_part_id,
        source_voice_part_id=(
            str(first_source_ref["voice_part_id"]) if first_source_ref else None
        ),
        source_part_index=(
            int(first_source_ref["part_index"]) if first_source_ref else part_index
        ),
        transformed_part=transformed_part,
        propagated=lane.propagated,
        status=status,
        warnings=warnings,
        validation=validation,
        source_musicxml_path=_resolve_source_musicxml_path(score),
        target_source_voice_id=lane.target_voice,
        derived_lane=derived_lane,
    )
    if result.get("status") in {"ready", "ready_with_warnings", "action_required"}:
        metadata = result.setdefault("metadata", {})
        metadata["plan_applied"] = True
        metadata["plan_mode"] = "timeline_sections"
        metadata["section_count"] = len(target_entry.get("sections") or [])
        metadata["split_shared_note_policy"] = lane.split_shared_note_policy
        metadata["section_results"] = section_results
    return result


def _split_chords_select_notes_into_target(
    *,
    working_notes: List[Dict[str, Any]],
    source_score: Dict[str, Any],
    target_voice: str,
    target_voice_rank: int,
    target_voice_part_count: int,
    target_part_index: int,
    source_part_index: int,
    source_voice_part_id: str,
    start_measure: int,
    end_measure: int,
    method: str,
    split_selector: str,
    rank_index: int,
    rank_fallback: str,
    split_shared_note_policy: str,
    preserve_source_lyrics: bool = False,
) -> int:
    source_notes = _resolve_source_notes_allow_lyricless(
        source_score,
        source_part_index=source_part_index,
        source_voice_part_id=source_voice_part_id,
    )
    if source_notes is None:
        return 0
    source_voice_id: Optional[str] = None
    source_parts = source_score.get("parts") or []
    if 0 <= source_part_index < len(source_parts):
        source_analysis = _analyze_part_voice_parts(
            source_parts[source_part_index], source_part_index
        )
        source_meta = _find_voice_part_by_id(
            source_analysis.get("voice_parts") or [],
            source_voice_part_id,
        )
        if source_meta is not None:
            source_voice_id = str(source_meta.get("source_voice_id") or "")

    native_target_events = [
        note
        for note in working_notes
        if _note_in_measure_range(note, (start_measure, end_measure))
        and _is_voice_timeline_event(note)
    ]
    merge_chord_notes_into_native_target = (
        source_part_index == target_part_index
        and bool(source_voice_id)
        and source_voice_id != target_voice
        and bool(native_target_events)
    )
    if merge_chord_notes_into_native_target:
        return _merge_source_timeline_events_into_native_target(
            working_notes=working_notes,
            source_notes=source_notes,
            target_voice=target_voice,
            start_measure=start_measure,
            end_measure=end_measure,
            method=method,
            split_selector=split_selector,
            rank_index=rank_index,
            rank_fallback=rank_fallback,
            split_shared_note_policy=split_shared_note_policy,
            preserve_source_lyrics=preserve_source_lyrics,
        )

    grouped: Dict[Tuple[int, float], List[Dict[str, Any]]] = {}
    copied_rests: List[Dict[str, Any]] = []
    for note in source_notes:
        if not _note_in_measure_range(note, (start_measure, end_measure)):
            continue
        if note.get("is_rest"):
            rest_note = dict(note)
            rest_note["voice"] = target_voice
            rest_note["lyric"] = None
            rest_note["syllabic"] = None
            rest_note["lyric_is_extended"] = False
            copied_rests.append(rest_note)
            continue
        key = (
            int(note.get("measure_number") or 0),
            round(float(note.get("offset_beats") or 0.0), 6),
        )
        grouped.setdefault(key, []).append(note)
    chosen: List[Dict[str, Any]] = []
    previous_pitch: Optional[float] = None
    selection_grouped = grouped
    if method == "B":
        # Deprecated internal-only method retained for compatibility with repair paths.
        chosen = _choose_notes_dp(selection_grouped, split_selector=split_selector)
    elif method == "ranked":
        chosen = _choose_notes_ranked(
            selection_grouped,
            rank_index=rank_index,
            rank_fallback=rank_fallback,
            duplicate_singletons=split_shared_note_policy == "duplicate_to_all",
        )
    elif method == "trivial":
        chosen = _choose_notes_trivial_ranked(
            selection_grouped,
            target_voice_rank=target_voice_rank,
            target_voice_part_count=target_voice_part_count,
            split_selector=split_selector,
        )
    else:
        # Deprecated internal-only method retained for compatibility with repair paths.
        for key in sorted(selection_grouped):
            candidates = selection_grouped[key]
            selected = _choose_note_rule_based(
                candidates,
                split_selector=split_selector,
                previous_pitch=previous_pitch,
            )
            if selected is None:
                continue
            chosen.append(selected)
            previous_pitch = float(selected.get("pitch_midi") or 0.0)
    copied: List[Dict[str, Any]] = list(copied_rests)
    for note in chosen:
        new_note = dict(note)
        new_note["voice"] = target_voice
        if not preserve_source_lyrics:
            new_note["lyric"] = None
            new_note["syllabic"] = None
            new_note["lyric_is_extended"] = False
        copied.append(new_note)
    copied = _enforce_non_overlapping_sequence(
        copied,
        prefer_high=str(split_selector).lower() in {"upper", "high", "tenor"},
    )
    kept = [
        dict(note)
        for note in working_notes
        if not _note_in_measure_range(note, (start_measure, end_measure))
    ]
    kept.extend(copied)
    working_notes[:] = kept
    return len([note for note in copied if not note.get("is_rest")])


def _merge_source_timeline_events_into_native_target(
    *,
    working_notes: List[Dict[str, Any]],
    source_notes: Sequence[Dict[str, Any]],
    target_voice: str,
    start_measure: int,
    end_measure: int,
    method: str,
    split_selector: str,
    rank_index: int,
    rank_fallback: str,
    split_shared_note_policy: str = "duplicate_to_all",
    preserve_source_lyrics: bool = False,
) -> int:
    protected = [
        dict(note)
        for note in working_notes
        if _note_in_measure_range(note, (start_measure, end_measure))
        and _is_voice_timeline_event(note)
    ]
    occupied = [dict(note) for note in protected]
    source_by_onset: Dict[Tuple[int, float], List[Dict[str, Any]]] = {}
    for source_note in source_notes:
        if not _note_in_measure_range(source_note, (start_measure, end_measure)):
            continue
        if not _is_voice_timeline_event(source_note):
            continue
        key = (
            int(source_note.get("measure_number") or 0),
            round(float(source_note.get("offset_beats") or 0.0), 6),
        )
        source_by_onset.setdefault(key, []).append(source_note)

    added: List[Dict[str, Any]] = []
    previous_pitch: Optional[float] = None
    for key in sorted(source_by_onset):
        events = source_by_onset[key]
        if any(
            _notes_overlap_same_measure(event, existing)
            for event in events
            for existing in occupied
        ):
            continue
        selected = _choose_voice_timeline_event(
            events,
            method=method,
            split_selector=split_selector,
            rank_index=rank_index,
            rank_fallback=rank_fallback,
            previous_pitch=previous_pitch,
            duplicate_singletons=split_shared_note_policy == "duplicate_to_all",
        )
        if selected is None:
            continue
        copied = _copy_timeline_event_to_target_voice(
            selected,
            target_voice,
            preserve_source_lyrics=preserve_source_lyrics,
        )
        if any(_notes_overlap_same_measure(copied, existing) for existing in occupied):
            continue
        added.append(copied)
        occupied.append(copied)
        if not copied.get("is_rest"):
            previous_pitch = float(copied.get("pitch_midi") or 0.0)

    working_notes.extend(added)
    return len([note for note in added if not note.get("is_rest")])


def _is_voice_timeline_event(note: Dict[str, Any]) -> bool:
    try:
        duration = float(note.get("duration_beats") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0.0:
        return False
    return bool(note.get("is_rest")) or _is_countable_sung_note(note)


def _copy_timeline_event_to_target_voice(
    event: Dict[str, Any],
    target_voice: str,
    *,
    preserve_source_lyrics: bool = False,
) -> Dict[str, Any]:
    copied = dict(event)
    copied["voice"] = target_voice
    if not preserve_source_lyrics:
        copied["lyric"] = None
        copied["syllabic"] = None
        copied["lyric_is_extended"] = False
    return copied


def _choose_voice_timeline_event(
    events: Sequence[Dict[str, Any]],
    *,
    method: str,
    split_selector: str,
    rank_index: int,
    rank_fallback: str,
    previous_pitch: Optional[float],
    duplicate_singletons: bool = True,
) -> Optional[Dict[str, Any]]:
    if not events:
        return None
    if len(events) == 1:
        # A single note in a ranked split is a unison: every lane sings it, or only the top lane.
        if (
            not duplicate_singletons
            and str(method or "").strip().lower() == "ranked"
            and int(rank_index) > 0
            and not events[0].get("is_rest")
        ):
            return None
        return dict(events[0])
    unknown_position_rest = next(
        (
            event
            for event in events
            if event.get("is_rest") and _timeline_event_rank_position(event) is None
        ),
        None,
    )
    if unknown_position_rest is not None:
        return dict(unknown_position_rest)
    if str(method or "").strip().lower() == "ranked":
        return _choose_ranked_timeline_event(
            events,
            rank_index=rank_index,
            rank_fallback=rank_fallback,
        )
    selected = _choose_note_rule_based(
        [event for event in events if not event.get("is_rest")],
        split_selector=split_selector,
        previous_pitch=previous_pitch,
    )
    if selected is not None:
        return selected
    return _choose_ranked_timeline_event(
        events,
        rank_index=rank_index,
        rank_fallback=rank_fallback,
    )


def _choose_ranked_timeline_event(
    events: Sequence[Dict[str, Any]], *, rank_index: int, rank_fallback: str
) -> Optional[Dict[str, Any]]:
    ranked = [
        (float(rank_position), idx, event)
        for idx, event in enumerate(events)
        if (rank_position := _timeline_event_rank_position(event)) is not None
    ]
    if not ranked:
        return dict(events[0]) if events else None
    ranked.sort(key=lambda row: row[0], reverse=True)
    rank = max(0, int(rank_index))
    if rank < len(ranked):
        return dict(ranked[rank][2])
    fallback = str(rank_fallback or "greedy").strip().lower()
    if fallback == "skip":
        return None
    return dict(ranked[-1][2])


def _timeline_event_rank_position(event: Dict[str, Any]) -> Optional[float]:
    if event.get("is_rest"):
        return _rest_visual_rank_position(event)
    try:
        return float(event.get("pitch_midi"))
    except (TypeError, ValueError):
        return None


def _rest_visual_rank_position(event: Dict[str, Any]) -> Optional[float]:
    step = (
        event.get("display_step")
        or event.get("rest_display_step")
        or event.get("pitch_step")
    )
    octave = (
        event.get("display_octave")
        or event.get("rest_display_octave")
        or event.get("pitch_octave")
    )
    if step is None or octave is None:
        return None
    step_index = {"C": 0, "D": 1, "E": 2, "F": 3, "G": 4, "A": 5, "B": 6}.get(
        str(step).strip().upper()
    )
    if step_index is None:
        return None
    try:
        octave_index = int(octave)
    except (TypeError, ValueError):
        return None
    return float((octave_index * 7) + step_index)


def _choose_notes_ranked(
    grouped: Dict[Tuple[int, float], List[Dict[str, Any]]],
    *,
    rank_index: int,
    rank_fallback: str,
    duplicate_singletons: bool = False,
) -> List[Dict[str, Any]]:
    """Choose a fixed top-down rank at each onset with deterministic fallback."""
    chosen: List[Dict[str, Any]] = []
    rank = max(0, int(rank_index))
    fallback = str(rank_fallback or "greedy").strip().lower()
    if fallback not in VALID_RANK_FALLBACKS:
        fallback = "greedy"
    for key in sorted(grouped):
        ordered = sorted(
            grouped[key],
            key=lambda n: float(n.get("pitch_midi") or 0.0),
            reverse=True,
        )
        if len(ordered) == 1:
            # A single note is a unison: every lane sings it, or only the top lane.
            # rank_fallback is for chords too thin to reach this lane, not for unisons.
            if duplicate_singletons or rank == 0:
                chosen.append(dict(ordered[0]))
            continue
        if rank < len(ordered):
            chosen.append(dict(ordered[rank]))
            continue
        if fallback == "skip":
            continue
        chosen.append(dict(ordered[-1]))
    return chosen


def _choose_note_rule_based(
    candidates: Sequence[Dict[str, Any]],
    *,
    split_selector: str,
    previous_pitch: Optional[float],
) -> Optional[Dict[str, Any]]:
    if not candidates:
        return None
    reverse = str(split_selector).lower() in {"upper", "high", "tenor"}
    ordered = sorted(
        candidates, key=lambda n: float(n.get("pitch_midi") or 0.0), reverse=reverse
    )
    if previous_pitch is None:
        return dict(ordered[0])
    return dict(
        min(
            ordered,
            key=lambda n: (
                abs(float(n.get("pitch_midi") or 0.0) - previous_pitch),
                -float(n.get("pitch_midi") or 0.0) if reverse else float(n.get("pitch_midi") or 0.0),
            ),
        )
    )


def _choose_notes_dp(
    grouped: Dict[Tuple[int, float], List[Dict[str, Any]]], *, split_selector: str
) -> List[Dict[str, Any]]:
    slots = sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    if not slots:
        return []
    prefer_high = str(split_selector).lower() in {"upper", "high", "tenor"}
    dp: List[Dict[int, Tuple[float, Optional[int]]]] = []
    candidates_per_slot: List[List[Dict[str, Any]]] = []
    for _, candidates in slots:
        ordered = sorted(candidates, key=lambda n: float(n.get("pitch_midi") or 0.0))
        candidates_per_slot.append(ordered)
    for t, cands in enumerate(candidates_per_slot):
        layer: Dict[int, Tuple[float, Optional[int]]] = {}
        for j, cand in enumerate(cands):
            pitch = float(cand.get("pitch_midi") or 0.0)
            extreme_cost = (-0.05 * pitch) if prefer_high else (0.05 * pitch)
            if t == 0:
                layer[j] = (extreme_cost, None)
                continue
            best = (10**9, None)
            for i, (prev_cost, _) in dp[t - 1].items():
                prev_pitch = float(candidates_per_slot[t - 1][i].get("pitch_midi") or 0.0)
                leap = abs(pitch - prev_pitch)
                leap_cost = leap * (1.5 if leap > 7 else 1.0)
                cost = prev_cost + leap_cost + extreme_cost
                if cost < best[0]:
                    best = (cost, i)
            layer[j] = best
        dp.append(layer)
    last_idx = min(dp[-1], key=lambda idx: dp[-1][idx][0])
    out_indices = [last_idx]
    for t in range(len(dp) - 1, 0, -1):
        _, parent = dp[t][out_indices[-1]]
        out_indices.append(0 if parent is None else parent)
    out_indices.reverse()
    return [dict(candidates_per_slot[t][idx]) for t, idx in enumerate(out_indices)]


def _choose_notes_trivial_ranked(
    grouped: Dict[Tuple[int, float], List[Dict[str, Any]]],
    *,
    target_voice_rank: int,
    target_voice_part_count: int,
    split_selector: str,
) -> List[Dict[str, Any]]:
    """Use direct rank mapping when chord size equals voice-part count; otherwise fallback."""
    chosen: List[Dict[str, Any]] = []
    previous_pitch: Optional[float] = None
    rank = max(0, int(target_voice_rank))
    voice_count = max(1, int(target_voice_part_count))
    for key in sorted(grouped):
        candidates = grouped[key]
        if len(candidates) == voice_count:
            ordered = sorted(
                candidates,
                key=lambda n: float(n.get("pitch_midi") or 0.0),
                reverse=True,
            )
            idx = min(rank, len(ordered) - 1)
            selected = dict(ordered[idx])
        else:
            selected = _choose_note_rule_based(
                candidates,
                split_selector=split_selector,
                previous_pitch=previous_pitch,
            )
            if selected is None:
                continue
        chosen.append(selected)
        previous_pitch = float(selected.get("pitch_midi") or 0.0)
    return chosen


def _enforce_non_overlapping_sequence(
    notes: Sequence[Dict[str, Any]], *, prefer_high: bool = True
) -> List[Dict[str, Any]]:
    if not notes:
        return []
    ordered_all = sorted(
        [dict(note) for note in notes],
        key=lambda n: (
            int(n.get("measure_number") or 0),
            float(n.get("offset_beats") or 0.0),
            float(n.get("pitch_midi") or 0.0),
        ),
    )
    # Enforce one note per onset: keep lyric-bearing note first, then higher pitch.
    by_start: Dict[float, List[Dict[str, Any]]] = {}
    for note in ordered_all:
        start = round(float(note.get("offset_beats") or 0.0), 6)
        by_start.setdefault(start, []).append(note)
    ordered: List[Dict[str, Any]] = []
    for start in sorted(by_start):
        candidates = by_start[start]
        if prefer_high:
            chosen = max(
                candidates,
                key=lambda n: (
                    1 if _has_lyric(n) else 0,
                    float(n.get("pitch_midi") or 0.0),
                ),
            )
        else:
            chosen = min(
                candidates,
                key=lambda n: (
                    0 if _has_lyric(n) else 1,
                    float(n.get("pitch_midi") or 0.0),
                ),
            )
        ordered.append(chosen)

    out: List[Dict[str, Any]] = []
    for idx, note in enumerate(ordered):
        start = float(note.get("offset_beats") or 0.0)
        duration = max(0.0, float(note.get("duration_beats") or 0.0))
        end = start + duration
        if idx + 1 < len(ordered):
            next_start = float(ordered[idx + 1].get("offset_beats") or 0.0)
            if next_start > start:
                end = min(end, next_start)
        clipped = max(0.0, end - start)
        if clipped <= 0.0:
            continue
        note["duration_beats"] = clipped
        out.append(note)
    return out


def _copy_section_melody_into_target(
    *,
    working_notes: List[Dict[str, Any]],
    source_score: Dict[str, Any],
    target_voice: str,
    target_part_index: int,
    source_part_index: int,
    source_voice_part_id: str,
    start_measure: int,
    end_measure: int,
    preserve_source_lyrics: bool = False,
) -> int:
    source_notes = _resolve_source_notes_allow_lyricless(
        source_score,
        source_part_index=source_part_index,
        source_voice_part_id=source_voice_part_id,
    )
    if source_notes is None:
        return 0
    source_voice_id: Optional[str] = None
    source_parts = source_score.get("parts") or []
    if 0 <= source_part_index < len(source_parts):
        source_analysis = _analyze_part_voice_parts(
            source_parts[source_part_index], source_part_index
        )
        source_meta = _find_voice_part_by_id(
            source_analysis.get("voice_parts") or [],
            source_voice_part_id,
        )
        if source_meta is not None:
            source_voice_id = str(source_meta.get("source_voice_id") or "")

    native_target_events = [
        note
        for note in working_notes
        if _note_in_measure_range(note, (start_measure, end_measure))
        and _is_voice_timeline_event(note)
    ]
    if (
        source_part_index == target_part_index
        and bool(source_voice_id)
        and source_voice_id != target_voice
        and bool(native_target_events)
    ):
        return _merge_source_timeline_events_into_native_target(
            working_notes=working_notes,
            source_notes=source_notes,
            target_voice=target_voice,
            start_measure=start_measure,
            end_measure=end_measure,
            method="trivial",
            split_selector="lower",
            rank_index=0,
            rank_fallback="greedy",
            preserve_source_lyrics=preserve_source_lyrics,
        )

    copied: List[Dict[str, Any]] = []
    for source_note in source_notes:
        if not _note_in_measure_range(source_note, (start_measure, end_measure)):
            continue
        note = dict(source_note)
        note["voice"] = target_voice
        if not preserve_source_lyrics:
            note["lyric"] = None
            note["syllabic"] = None
            note["lyric_is_extended"] = False
        copied.append(note)

    kept = [
        dict(note)
        for note in working_notes
        if not _note_in_measure_range(note, (start_measure, end_measure))
    ]
    kept.extend(copied)
    working_notes[:] = kept
    return len([note for note in copied if not note.get("is_rest")])


def _resolve_source_notes_allow_lyricless(
    score: Dict[str, Any],
    *,
    source_part_index: int,
    source_voice_part_id: str,
) -> Optional[List[Dict[str, Any]]]:
    parts = score.get("parts") or []
    if source_part_index < 0 or source_part_index >= len(parts):
        return None
    source_part = parts[source_part_index]
    source_analysis = _analyze_part_voice_parts(source_part, source_part_index)
    source_meta = _find_voice_part_by_id(
        source_analysis["voice_parts"], source_voice_part_id
    )
    if source_meta is None:
        return None
    return _select_part_notes_for_voice(
        visible_notes(source_part.get("notes")),
        source_meta["source_voice_id"],
    )


def _build_section_rest_notes(
    *,
    source_score: Dict[str, Any],
    part_index: int,
    target_voice: str,
    start_measure: int,
    end_measure: int,
) -> List[Dict[str, Any]]:
    parts = source_score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return []
    part_notes = visible_notes(parts[part_index].get("notes"))
    by_measure: Dict[int, List[Dict[str, Any]]] = {}
    for note in part_notes:
        measure = int(note.get("measure_number") or 0)
        if measure < start_measure or measure > end_measure:
            continue
        by_measure.setdefault(measure, []).append(note)

    rests: List[Dict[str, Any]] = []
    for measure in range(start_measure, end_measure + 1):
        rows = by_measure.get(measure) or []
        if not rows:
            continue
        starts = [float(row.get("offset_beats") or 0.0) for row in rows]
        ends = [
            float(row.get("offset_beats") or 0.0)
            + max(0.0, float(row.get("duration_beats") or 0.0))
            for row in rows
        ]
        start = min(starts)
        end = max(ends)
        duration = max(0.0, end - start)
        if duration <= 0.0:
            continue
        rests.append(
            {
                "offset_beats": start,
                "duration_beats": duration,
                "pitch_midi": None,
                "pitch_hz": None,
                "lyric": None,
                "syllabic": None,
                "lyric_is_extended": False,
                "is_rest": True,
                "tie_type": None,
                "voice": target_voice,
                "staff": None,
                "chord_group_id": None,
                "lyric_line_index": None,
                "measure_number": measure,
            }
        )
    return rests


def _count_lyric_sung_notes_in_range(
    notes: Sequence[Dict[str, Any]], start_measure: int, end_measure: int
) -> int:
    return sum(
        1
        for note in notes
        if (
            _is_countable_sung_note(note)
            and _note_in_measure_range(note, (start_measure, end_measure))
            and _has_lyric(note)
        )
    )


def _lyric_stats_for_notes_range(
    notes: Sequence[Dict[str, Any]],
    *,
    start_measure: int,
    end_measure: int,
) -> Dict[str, float | int]:
    sung = [
        note
        for note in notes
        if _is_countable_sung_note(note) and _note_in_measure_range(note, (start_measure, end_measure))
    ]
    word = sum(1 for note in sung if _lyric_kind(note) == "word")
    extension = sum(1 for note in sung if _lyric_kind(note) == "extension")
    empty = sum(1 for note in sung if _lyric_kind(note) == "empty")
    lyric = word + extension
    total = max(1, len(sung))
    return {
        "sung_note_count": len(sung),
        "lyric_note_count": lyric,
        "word_lyric_note_count": word,
        "extension_lyric_note_count": extension,
        "empty_lyric_note_count": empty,
        "word_lyric_coverage_ratio": round(float(word) / float(total), 4),
        "extension_lyric_ratio": round(float(extension) / float(total), 4),
    }


def _lyric_stats_for_voice_part_range(
    *,
    score: Dict[str, Any],
    part_index: int,
    voice_part_id: str,
    start_measure: int,
    end_measure: int,
    target_sung_note_count: Optional[int] = None,
) -> Dict[str, float | int]:
    source_notes = _resolve_source_notes_allow_lyricless(
        score,
        source_part_index=part_index,
        source_voice_part_id=voice_part_id,
    )
    if source_notes is None:
        return {
            "sung_note_count": 0,
            "target_sung_note_count": int(target_sung_note_count or 0),
            "lyric_note_count": 0,
            "word_lyric_note_count": 0,
            "extension_lyric_note_count": 0,
            "empty_lyric_note_count": 0,
            "word_lyric_coverage_ratio": 0.0,
            "extension_lyric_ratio": 0.0,
        }
    stats = _lyric_stats_for_notes_range(
        source_notes,
        start_measure=start_measure,
        end_measure=end_measure,
    )
    effective_target_sung = max(1, int(target_sung_note_count or 0))
    stats["target_sung_note_count"] = int(target_sung_note_count or 0)
    stats["source_sung_note_count"] = int(stats.get("sung_note_count") or 0)
    stats["word_lyric_coverage_ratio"] = round(
        float(stats.get("word_lyric_note_count") or 0) / float(effective_target_sung),
        4,
    )
    stats["extension_lyric_ratio"] = round(
        float(stats.get("extension_lyric_note_count") or 0) / float(effective_target_sung),
        4,
    )
    return stats


def _generated_solfege_lyric_stats_for_voice_part_range(
    *,
    score: Dict[str, Any],
    part_index: int,
    voice_part_id: str,
    start_measure: int,
    end_measure: int,
) -> Dict[str, int | str]:
    source_notes = _resolve_source_notes_allow_lyricless(
        score,
        source_part_index=part_index,
        source_voice_part_id=voice_part_id,
    )
    if source_notes is None:
        return {
            "generated_lyric_name": GENERATED_LYRIC_NAME,
            "generated_solfege_lyric_note_count": 0,
            "source_sung_note_count": 0,
        }
    sung = [
        note
        for note in source_notes
        if _is_countable_sung_note(note)
        and _note_in_measure_range(note, (start_measure, end_measure))
    ]
    generated = [
        note
        for note in sung
        if _is_generated_solfege_lyric(note)
    ]
    return {
        "generated_lyric_name": GENERATED_LYRIC_NAME,
        "generated_solfege_lyric_note_count": len(generated),
        "source_sung_note_count": len(sung),
    }


def _best_same_part_word_lyric_source_for_range(
    *,
    score: Dict[str, Any],
    part_index: int,
    start_measure: int,
    end_measure: int,
    exclude_voice_part_id: str,
    target_sung_note_count: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return None
    analysis = _analyze_part_voice_parts(parts[part_index], part_index)
    candidates = analysis.get("voice_parts") or []
    best: Optional[Dict[str, Any]] = None
    for candidate in candidates:
        voice_part_id = str(candidate.get("voice_part_id") or "").strip()
        source_voice_id = str(candidate.get("source_voice_id") or "").strip()
        if (
            not voice_part_id
            or voice_part_id == exclude_voice_part_id
            or source_voice_id == "_default"
        ):
            continue
        stats = _lyric_stats_for_voice_part_range(
            score=score,
            part_index=part_index,
            voice_part_id=voice_part_id,
            start_measure=start_measure,
            end_measure=end_measure,
            target_sung_note_count=target_sung_note_count,
        )
        if best is None:
            best = {"voice_part_id": voice_part_id, "stats": stats}
            continue
        best_stats = best["stats"]
        current_rank = (
            int(stats["word_lyric_note_count"]),
            float(stats["word_lyric_coverage_ratio"]),
            -int(stats["extension_lyric_note_count"]),
        )
        best_rank = (
            int(best_stats["word_lyric_note_count"]),
            float(best_stats["word_lyric_coverage_ratio"]),
            -int(best_stats["extension_lyric_note_count"]),
        )
        if current_rank > best_rank:
            best = {"voice_part_id": voice_part_id, "stats": stats}
    return best


def _is_weak_word_lyric_source_with_better_alternative(
    *,
    selected_stats: Dict[str, float | int],
    alternative_stats: Dict[str, float | int],
) -> bool:
    selected_target_sung = int(selected_stats.get("target_sung_note_count") or 0)
    selected_lyric = int(selected_stats.get("lyric_note_count") or 0)
    selected_word = int(selected_stats.get("word_lyric_note_count") or 0)
    alternative_word = int(alternative_stats.get("word_lyric_note_count") or 0)
    selected_ratio = float(selected_stats.get("word_lyric_coverage_ratio") or 0.0)
    alternative_ratio = float(alternative_stats.get("word_lyric_coverage_ratio") or 0.0)

    if selected_target_sung <= 0 or selected_lyric <= 0:
        return False
    if selected_word <= 0 or alternative_word <= selected_word:
        return False

    min_ratio = _env_float("VOICE_PART_WEAK_LYRIC_SOURCE_MAX_WORD_RATIO", 0.35)
    min_ratio_delta = _env_float("VOICE_PART_WEAK_LYRIC_SOURCE_MIN_RATIO_DELTA", 0.25)
    min_word_delta = _env_int("VOICE_PART_WEAK_LYRIC_SOURCE_MIN_WORD_DELTA", 2)

    return (
        selected_ratio < min_ratio
        and alternative_ratio >= (selected_ratio + min_ratio_delta)
        and alternative_word >= (selected_word + min_word_delta)
    )


def _is_cross_staff_lyric_source_with_stronger_local_alternative(
    *,
    selected_stats: Dict[str, float | int],
    local_alternative_stats: Dict[str, float | int],
) -> bool:
    selected_target_sung = int(selected_stats.get("target_sung_note_count") or 0)
    selected_word = int(selected_stats.get("word_lyric_note_count") or 0)
    local_word = int(local_alternative_stats.get("word_lyric_note_count") or 0)
    selected_ratio = float(selected_stats.get("word_lyric_coverage_ratio") or 0.0)
    local_ratio = float(local_alternative_stats.get("word_lyric_coverage_ratio") or 0.0)

    if selected_target_sung <= 0:
        return False
    if local_word <= selected_word:
        return False

    min_local_ratio = _env_float("VOICE_PART_CROSS_STAFF_LOCAL_MIN_WORD_RATIO", 0.5)
    min_ratio_delta = _env_float("VOICE_PART_CROSS_STAFF_LOCAL_MIN_RATIO_DELTA", 0.35)
    min_word_delta = _env_int("VOICE_PART_CROSS_STAFF_LOCAL_MIN_WORD_DELTA", 3)

    return (
        local_ratio >= min_local_ratio
        and local_ratio >= (selected_ratio + min_ratio_delta)
        and local_word >= (selected_word + min_word_delta)
    )


def _is_cross_staff_weak_lyric_source_with_better_alternative(
    *,
    selected_stats: Dict[str, float | int],
    donor_alternative_stats: Dict[str, float | int],
) -> bool:
    selected_target_sung = int(selected_stats.get("target_sung_note_count") or 0)
    selected_word = int(selected_stats.get("word_lyric_note_count") or 0)
    alternative_word = int(donor_alternative_stats.get("word_lyric_note_count") or 0)
    selected_ratio = float(selected_stats.get("word_lyric_coverage_ratio") or 0.0)
    alternative_ratio = float(donor_alternative_stats.get("word_lyric_coverage_ratio") or 0.0)

    if selected_target_sung <= 0:
        return False
    if alternative_word <= selected_word:
        return False

    min_ratio = _env_float("VOICE_PART_CROSS_STAFF_DONOR_MIN_WORD_RATIO", 0.6)
    min_ratio_delta = _env_float("VOICE_PART_CROSS_STAFF_DONOR_MIN_RATIO_DELTA", 0.3)
    min_word_delta = _env_int("VOICE_PART_CROSS_STAFF_DONOR_MIN_WORD_DELTA", 3)

    return (
        alternative_ratio >= min_ratio
        and alternative_ratio >= (selected_ratio + min_ratio_delta)
        and alternative_word >= (selected_word + min_word_delta)
    )


def _count_word_lyric_sung_notes_in_range(
    notes: Sequence[Dict[str, Any]], start_measure: int, end_measure: int
) -> int:
    return sum(
        1
        for note in notes
        if (
            _is_countable_sung_note(note)
            and _note_in_measure_range(note, (start_measure, end_measure))
            and _lyric_kind(note) == "word"
        )
    )


def _target_sung_note_count_for_section(
    *,
    score: Dict[str, Any],
    target_part_index: int,
    target_voice_part_id: str,
    start_measure: int,
    end_measure: int,
    melody_source_part_index: Optional[int],
    melody_source_voice_part_id: Optional[str],
) -> int:
    source_part_index = (
        melody_source_part_index
        if isinstance(melody_source_part_index, int)
        else target_part_index
    )
    source_voice_part_id = (
        melody_source_voice_part_id.strip()
        if isinstance(melody_source_voice_part_id, str) and melody_source_voice_part_id.strip()
        else target_voice_part_id
    )
    source_notes = _resolve_source_notes_allow_lyricless(
        score,
        source_part_index=source_part_index,
        source_voice_part_id=source_voice_part_id,
    ) or []
    return sum(
        1
        for note in source_notes
        if (
            _is_countable_sung_note(note)
            and _note_in_measure_range(note, (start_measure, end_measure))
        )
    )


def _count_extension_lyric_sung_notes_in_range(
    notes: Sequence[Dict[str, Any]], start_measure: int, end_measure: int
) -> int:
    return sum(
        1
        for note in notes
        if (
            _is_countable_sung_note(note)
            and _note_in_measure_range(note, (start_measure, end_measure))
            and _lyric_kind(note) == "extension"
        )
    )


def _count_missing_lyric_sung_notes_in_range(
    notes: Sequence[Dict[str, Any]], start_measure: int, end_measure: int
) -> int:
    return sum(
        1
        for note in notes
        if (
            _is_countable_sung_note(note)
            and _note_in_measure_range(note, (start_measure, end_measure))
            and not _has_lyric(note)
        )
    )


def _has_sung_note_in_measure_range(
    notes: Sequence[Dict[str, Any]],
    *,
    start_measure: int,
    end_measure: int,
) -> bool:
    return any(
        _is_countable_sung_note(note)
        and _note_in_measure_range(note, (start_measure, end_measure))
        for note in notes
    )


def _duplicate_section_to_all_voice_parts(
    score: Dict[str, Any],
    *,
    target_part_index: int,
    source_part_index: int,
    source_voice_part_id: str,
    start_measure: int,
    end_measure: int,
) -> Optional[Dict[str, Any]]:
    parts = score.get("parts") or []
    if target_part_index < 0 or target_part_index >= len(parts):
        return _action_required(
            "invalid_part_index",
            f"part_index {target_part_index} is out of range.",
            part_index=target_part_index,
        )
    if source_part_index < 0 or source_part_index >= len(parts):
        return _action_required(
            "invalid_source_part_index",
            f"source_part_index {source_part_index} is out of range.",
            part_index=target_part_index,
        )
    if source_part_index != target_part_index:
        return _action_required(
            "invalid_plan_payload",
            "duplicate_section_to_all_voice_parts must use a source within the same part.",
            part_index=target_part_index,
        )
    target_part = parts[target_part_index]
    analysis = _analyze_part_voice_parts(target_part, target_part_index)
    source_meta = _find_voice_part_by_id(analysis["voice_parts"], source_voice_part_id)
    if source_meta is None:
        return _action_required(
            "invalid_source_voice_part",
            "Selected source voice part is invalid for duplication.",
            part_index=target_part_index,
        )
    source_voice_id = source_meta["source_voice_id"]
    voice_ids = [vp["source_voice_id"] for vp in analysis["voice_parts"]]
    target_voice_ids = [vid for vid in voice_ids if vid != source_voice_id]
    notes = visible_notes(target_part.get("notes"))
    selected_source_notes = [
        dict(note)
        for note in notes
        if not note.get("is_rest")
        and _voice_key(note.get("voice")) == source_voice_id
        and start_measure <= int(note.get("measure_number") or 0) <= end_measure
    ]
    if not selected_source_notes:
        return None

    for target_voice_id in target_voice_ids:
        has_existing = any(
            _voice_key(note.get("voice")) == target_voice_id
            and start_measure <= int(note.get("measure_number") or 0) <= end_measure
            for note in notes
        )
        if has_existing:
            continue
        for note in selected_source_notes:
            new_note = dict(note)
            new_note["voice"] = target_voice_id
            notes.append(new_note)
    notes.sort(
        key=lambda row: (
            int(row.get("measure_number") or 0),
            float(row.get("offset_beats") or 0.0),
            float(row.get("pitch_midi") or 0.0),
        )
    )
    return None


def _find_voice_part_by_id(
    voice_parts: Sequence[Dict[str, Any]], voice_part_id: str
) -> Optional[Dict[str, Any]]:
    key = str(voice_part_id).strip().lower()
    for vp in voice_parts:
        if str(vp["voice_part_id"]).strip().lower() == key:
            return vp
    return None


def _select_part_notes_for_voice(
    notes: Sequence[Dict[str, Any]],
    voice_key: str,
    *,
    split_shared_note_policy: str = "duplicate_to_all",
    voice_priority: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    for note in notes:
        note_voice = _voice_key(note.get("voice"))
        if note.get("is_rest"):
            if note_voice == voice_key:
                selected.append(dict(note))
            continue
        if note_voice == voice_key:
            selected.append(dict(note))

    if split_shared_note_policy != "assign_primary_only" or not voice_priority:
        return selected

    by_signature: Dict[Tuple[float, float, float], List[str]] = {}
    for note in notes:
        if note.get("is_rest"):
            continue
        sig = _note_signature(note)
        by_signature.setdefault(sig, []).append(_voice_key(note.get("voice")))

    filtered: List[Dict[str, Any]] = []
    for note in selected:
        if note.get("is_rest"):
            filtered.append(note)
            continue
        sig = _note_signature(note)
        voices = by_signature.get(sig, [])
        if len(voices) <= 1:
            filtered.append(note)
            continue
        primary_voice = min(
            set(voices),
            key=lambda value: (int(voice_priority.get(value, 10**9)), value),
        )
        if _voice_key(note.get("voice")) == primary_voice:
            filtered.append(note)
    return filtered


def _propagate_lyrics(
    *,
    target_notes: Sequence[Dict[str, Any]],
    source_notes: Sequence[Dict[str, Any]],
    strategy: str,
    policy: str,
    verse_number: Optional[str],
    copy_all_verses: bool,
    measure_range: Optional[Tuple[int, int]],
    line_voice: Optional[str] = None,
    own_voice_exception: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    effective_strategy = strategy
    if strategy == "syllable_flow" and not _feature_flag_enabled(
        "VOICE_PART_SYLLABLE_FLOW_ENABLED"
    ):
        effective_strategy = "strict_onset"

    source_timeline = _build_source_timeline(
        source_notes,
        verse_number=verse_number,
        copy_all_verses=copy_all_verses,
    )
    if strategy == "staff_line":
        source_timeline = [item for item in source_timeline
                           if _lyric_kind(item["note"]) == "word"
                           and not _is_generated_solfege_lyric(item["note"])]
    if measure_range is not None and strategy != "staff_line":
        source_timeline = [
            item
            for item in source_timeline
            if _note_in_measure_range(item["note"], measure_range)
        ]

    source_by_offset: Dict[float, List[Dict[str, Any]]] = {}
    for item in source_timeline:
        source_by_offset.setdefault(item["start"], []).append(item)
    staff_words: Dict[str, Dict[float, Dict[str, Any]]] = {}
    whole_staff_words: Dict[str, Dict[float, List[Dict[str, Any]]]] = {}
    if strategy == "staff_line":
        for item in source_timeline:
            staff = _staff_scope_key(item["note"])
            whole_staff_words.setdefault(staff, {}).setdefault(item["start"], []).append(item)
            if line_voice is None or _voice_key(item["note"].get("voice")) == line_voice:
                staff_words.setdefault(staff, {}).setdefault(item["start"], item)
    first_word_offset = {staff: min(words) for staff, words in whole_staff_words.items()}

    syllable_tokens = source_timeline
    syllable_index = 0
    phrase_boundaries = _detect_phrase_boundaries(target_notes)
    matched_source_indices: set[int] = set()
    target_note_count_in_range = 0
    target_note_attempted_count = 0
    target_note_matched_count = 0

    out: List[Dict[str, Any]] = []
    for note_idx, note in enumerate(target_notes):
        copied = dict(note)
        if copied.get("is_rest"):
            out.append(copied)
            continue
        if not _note_in_measure_range(copied, measure_range):
            out.append(copied)
            continue
        target_note_count_in_range += 1
        if not _should_apply_policy(copied, policy):
            out.append(copied)
            continue
        target_note_attempted_count += 1

        source_item: Optional[Dict[str, Any]] = None
        if effective_strategy == "strict_onset":
            key = round(float(copied.get("offset_beats") or 0.0), 6)
            candidates = source_by_offset.get(key, [])
            source_item = candidates[0] if candidates else None
        elif effective_strategy == "staff_line":
            key = round(float(copied.get("offset_beats") or 0.0), 6)
            staff = _staff_scope_key(copied)
            words = staff_words.get(staff, {})
            earlier = staff in first_word_offset and first_word_offset[staff] < key
            tied = str(copied.get("tie_type") or "").strip() in {"stop", "continue"}
            if tied and _lyric_kind(copied) == "word" and not _is_generated_solfege_lyric(copied):
                source_item = next((item for item in source_by_offset.get(key, [])
                                    if _staff_scope_key(item["note"]) == staff
                                    and _voice_key(item["note"].get("voice")) ==
                                    _voice_key(copied.get("voice"))), None)
            phrase_start = False
            if not tied:
                source_item = words.get(key)
                phrase_start = source_item is None and _starts_after_rest(target_notes, note_idx)
                if phrase_start and own_voice_exception and line_voice is not None:
                    whole_beat = whole_staff_words.get(staff, {}).get(key, [])
                    if len({str(item["note"].get("lyric") or "").casefold()
                            for item in whole_beat}) == 1 and whole_beat:
                        source_item = whole_beat[0]
            # A rest ends the previous word, so a note after it can't carry it on ("+").
            if source_item is None and earlier and not phrase_start:
                copied.pop("lyric", None)
                copied.pop("syllabic", None)
                copied.pop("lyric_is_extended", None)
                copied.pop("lyric_name", None)
                copied["lyric"] = "+"
                copied["syllabic"] = None
                copied["lyric_is_extended"] = True
                target_note_matched_count += 1
        elif effective_strategy == "overlap_best_match":
            source_item = _choose_overlap_best_match(copied, source_timeline)
        elif effective_strategy == "syllable_flow":
            if note_idx in phrase_boundaries:
                syllable_index = min(syllable_index, len(syllable_tokens))
            if syllable_index < len(syllable_tokens):
                source_item = syllable_tokens[syllable_index]
                if syllable_index < len(syllable_tokens) - 1:
                    syllable_index += 1
        if source_item is not None:
            _copy_lyric_fields(copied, source_item["note"])
            matched_source_indices.add(int(source_item.get("source_index", -1)))
            target_note_matched_count += 1
        out.append(copied)

    diagnostic_timeline = (
        [item for item in source_timeline
         if (measure_range is None or _note_in_measure_range(item["note"], measure_range))
         and (line_voice is None or _voice_key(item["note"].get("voice")) == line_voice)]
        if strategy == "staff_line" else source_timeline
    )
    dropped_source_lyrics: List[Dict[str, Any]] = []
    for item in diagnostic_timeline:
        source_index = int(item.get("source_index", -1))
        if source_index in matched_source_indices:
            continue
        src_note = item.get("note") or {}
        dropped_source_lyrics.append(
            {
                "source_index": source_index,
                "measure_number": int(src_note.get("measure_number") or 0),
                "offset_beats": float(src_note.get("offset_beats") or 0.0),
                "duration_beats": float(src_note.get("duration_beats") or 0.0),
                "lyric": src_note.get("lyric"),
                "syllabic": src_note.get("syllabic"),
                "lyric_is_extended": bool(src_note.get("lyric_is_extended")),
            }
        )

    diagnostics = {
        "strategy": effective_strategy,
        "source_lyric_candidates_count": len(diagnostic_timeline),
        "target_note_count_in_range": target_note_count_in_range,
        "target_note_attempted_count": target_note_attempted_count,
        "target_note_matched_count": target_note_matched_count,
        "mapped_source_lyrics_count": len(matched_source_indices),
        "dropped_source_lyrics_count": len(dropped_source_lyrics),
        "dropped_source_lyrics": dropped_source_lyrics,
    }
    return out, diagnostics


def _resolve_staff_lyric_source_notes(
    score: Dict[str, Any],
    *,
    source_part_index: int,
    staff: str,
    source_voice_part_id: Optional[str],
    verse_number: Optional[str],
    copy_all_verses: bool,
) -> Optional[List[Dict[str, Any]]]:
    """Read one note per beat from a named donor staff, optionally by voice.

    No filter by lyric kind: an extender line reaches the fitting rule as it
    does from a voice source, and becomes the lane's hold ("+").
    """
    parts = score.get("parts") or []
    if not 0 <= source_part_index < len(parts):
        return None
    source_part = parts[source_part_index]
    source_voice: Optional[str] = None
    if source_voice_part_id is not None:
        voice_parts = _analyze_part_voice_parts(source_part, source_part_index)["voice_parts"]
        source_meta = _find_voice_part_by_id(voice_parts, source_voice_part_id)
        if source_meta is None:
            return None
        source_voice = str(source_meta["source_voice_id"])

    def rank(note: Dict[str, Any]) -> Tuple[bool, bool]:
        # Prefer text in the requested verse, then a word over an extender line.
        in_verse = _has_lyric(note) and _lyric_matches_requested_verse(
            str(note["lyric"]),
            verse_number=verse_number,
            copy_all_verses=copy_all_verses,
        )
        return in_verse, _lyric_kind(note) == "word"

    by_onset: Dict[float, Dict[str, Any]] = {}
    for note in visible_notes(source_part.get("notes")):
        if (
            not _is_countable_sung_note(note)
            or _staff_scope_key(note) != staff
            or (source_voice is not None and _voice_key(note.get("voice")) != source_voice)
            or _is_generated_solfege_lyric(note)
        ):
            continue
        onset = round(float(note.get("offset_beats") or 0.0), 6)
        kept = by_onset.get(onset)
        if kept is None or rank(note) > rank(kept):
            by_onset[onset] = note
    return list(by_onset.values())


def _resolve_source_notes(
    score: Dict[str, Any],
    *,
    source_part_index: int,
    source_voice_part_id: str,
) -> Optional[List[Dict[str, Any]]]:
    parts = score.get("parts") or []
    if source_part_index < 0 or source_part_index >= len(parts):
        return None
    source_part = parts[source_part_index]
    source_analysis = _analyze_part_voice_parts(source_part, source_part_index)
    source_meta = _find_voice_part_by_id(
        source_analysis["voice_parts"], source_voice_part_id
    )
    if source_meta is None or source_meta["lyric_note_count"] <= 0:
        return None
    return _select_part_notes_for_voice(
        visible_notes(source_part.get("notes")),
        source_meta["source_voice_id"],
    )


def _build_printed_lyric_index(score: Dict[str, Any]) -> List[Tuple[float, float]]:
    """Return the merged beat spans in which an original part sounds a printed word or hold.

    Build it from the score before any lane is prepared: a lane that replaces its
    own part writes copied lyrics back into the score, and those are not printed.
    """
    derived = _derived_part_indices(score)
    spans: List[Tuple[float, float]] = []
    for index, part in enumerate(score.get("parts") or []):
        if not isinstance(part, dict) or index in derived or part.get("is_derived_part"):
            continue
        for note in visible_notes(part.get("notes")):
            if (
                _is_countable_sung_note(note)
                and _has_lyric(note)
                and not _is_generated_solfege_lyric(note)
            ):
                start = float(note.get("offset_beats") or 0.0)
                spans.append((start, start + float(note.get("duration_beats") or 0.0)))
    merged: List[Tuple[float, float]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _printed_at(index: Sequence[Tuple[float, float]], onset: float) -> bool:
    """Return whether a printed word or hold is sounding at this beat (span ends are exclusive)."""
    position = bisect.bisect_right(index, (onset, math.inf)) - 1
    return position >= 0 and onset < index[position][1]


def _validate_transformed_notes(
    *,
    transformed_notes: Sequence[Dict[str, Any]],
    source_notes: Sequence[Dict[str, Any]],
    printed_index: Sequence[Tuple[float, float]],
) -> Dict[str, Any]:
    sung_notes = [note for note in transformed_notes if _is_countable_sung_note(note)]
    exempt_notes = [note for note in sung_notes if bool(note.get("lyric_exempt"))]
    # A lane note with no lyric is a copying miss only when the score prints a word
    # or hold over it somewhere (or it continues a tie). Where nothing is printed it
    # cannot get words, so it leaves both coverage ratios and is reported instead.
    missing_notes: List[Dict[str, Any]] = []
    unprinted_notes: List[Dict[str, Any]] = []
    for note in sung_notes:
        if _has_lyric(note) or note in exempt_notes:
            continue
        if note.get("tie_type") in {"stop", "continue"} or _printed_at(
            printed_index, float(note.get("offset_beats") or 0.0)
        ):
            missing_notes.append(note)
        else:
            unprinted_notes.append(note)
    word_notes = [note for note in sung_notes if _lyric_kind(note) == "word" and note not in exempt_notes]
    extension_notes = [
        note for note in sung_notes if _lyric_kind(note) == "extension" and note not in exempt_notes
    ]
    effective_total = max(1, len(sung_notes) - len(exempt_notes))
    covered_total = max(1, len(sung_notes) - len(exempt_notes) - len(unprinted_notes))
    lyric_coverage_ratio = round(
        float(covered_total - len(missing_notes)) / float(covered_total), 4
    )
    word_lyric_coverage_ratio = round(float(len(word_notes)) / float(covered_total), 4)
    extension_lyric_ratio = round(float(len(extension_notes)) / float(effective_total), 4)
    source_offsets = {
        round(float(note.get("offset_beats") or 0.0), 6)
        for note in source_notes
        if _is_countable_sung_note(note) and _has_lyric(note)
    }
    source_word_note_count = sum(
        1 for note in source_notes if _is_countable_sung_note(note) and _lyric_kind(note) == "word"
    )
    aligned_notes = 0
    lyric_notes = 0
    for note in sung_notes:
        if not _has_lyric(note):
            continue
        lyric_notes += 1
        key = round(float(note.get("offset_beats") or 0.0), 6)
        if key in source_offsets:
            aligned_notes += 1
    source_alignment_ratio = round(
        float(aligned_notes) / float(max(1, lyric_notes)), 4
    )
    unresolved_measures = sorted(
        {
            int(note.get("measure_number") or 0)
            for note in missing_notes
            if _has_bar(note)
        }
    )
    unprinted_measures = sorted(
        {
            int(note.get("measure_number") or 0)
            for note in unprinted_notes
            if _has_bar(note)
        }
    )
    structural = _validate_structural_singability(transformed_notes)
    return {
        "lyric_coverage_ratio": lyric_coverage_ratio,
        "word_lyric_coverage_ratio": word_lyric_coverage_ratio,
        "extension_lyric_ratio": extension_lyric_ratio,
        "word_lyric_note_count": len(word_notes),
        "extension_lyric_note_count": len(extension_notes),
        "source_word_lyric_note_count": source_word_note_count,
        "source_alignment_ratio": source_alignment_ratio,
        "missing_lyric_sung_note_count": len(missing_notes),
        "lyric_exempt_note_count": len(exempt_notes),
        "unresolved_measures": unresolved_measures,
        "no_printed_words_note_count": len(unprinted_notes),
        "no_printed_words_ranges": _collapse_measure_ranges(unprinted_measures),
        "structural": structural,
    }


def _validate_structural_singability(
    transformed_notes: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    overlap_epsilon = 1e-5
    sung = [note for note in transformed_notes if _is_countable_sung_note(note)]
    if not sung:
        return {
            "hard_fail": False,
            "max_simultaneous_notes": 0,
            "simultaneous_conflict_count": 0,
            "overlap_conflict_count": 0,
            "structural_unresolved_measures": [],
        }
    starts: Dict[int, List[Dict[str, Any]]] = {}
    intervals: List[Tuple[float, float, int]] = []
    for note in sung:
        start = float(note.get("offset_beats") or 0.0)
        duration = float(note.get("duration_beats") or 0.0)
        end = start + max(0.0, duration)
        measure = int(note.get("measure_number") or 0)
        start_bucket = int(round(start / overlap_epsilon))
        starts.setdefault(start_bucket, []).append(note)
        intervals.append((start, end, measure))
    simultaneous_conflicts = [bucket for bucket, notes in starts.items() if len(notes) > 1]
    intervals.sort(key=lambda row: (row[0], row[1]))
    active_ends: List[Tuple[float, int]] = []
    max_active = 0
    overlap_conflicts = 0
    overlap_measures: List[int] = []
    for start, end, measure in intervals:
        active_ends = [
            (active_end, active_measure)
            for active_end, active_measure in active_ends
            if active_end > (start + overlap_epsilon)
        ]
        if active_ends:
            overlap_conflicts += 1
            if measure >= 0:
                overlap_measures.append(measure)
        active_ends.append((end, measure))
        if len(active_ends) > max_active:
            max_active = len(active_ends)
    unresolved = sorted(
        {
            int(note.get("measure_number") or 0)
            for bucket in simultaneous_conflicts
            for note in starts.get(bucket, [])
            if _has_bar(note)
        }
        | set(overlap_measures)
    )
    hard_fail = bool(simultaneous_conflicts or overlap_conflicts)
    return {
        "hard_fail": hard_fail,
        "max_simultaneous_notes": max_active,
        "simultaneous_conflict_count": len(simultaneous_conflicts),
        "overlap_conflict_count": overlap_conflicts,
        "structural_unresolved_measures": unresolved,
    }


def _summarize_validation_issues(validation: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "lyric_coverage_ratio": validation.get("lyric_coverage_ratio"),
        "missing_lyric_sung_note_count": validation.get("missing_lyric_sung_note_count"),
        "unresolved_measures": (validation.get("unresolved_measures") or [])[:10],
    }


def _build_source_timeline(
    notes: Sequence[Dict[str, Any]],
    *,
    verse_number: Optional[str],
    copy_all_verses: bool,
) -> List[Dict[str, Any]]:
    timeline: List[Dict[str, Any]] = []
    for idx, note in enumerate(notes):
        if (not _is_countable_sung_note(note)) or not _has_lyric(note):
            continue
        lyric = str(note.get("lyric") or "")
        if not _lyric_matches_requested_verse(
            lyric,
            verse_number=verse_number,
            copy_all_verses=copy_all_verses,
        ):
            continue
        start = round(float(note.get("offset_beats") or 0.0), 6)
        duration = float(note.get("duration_beats") or 0.0)
        end = round(start + duration, 6)
        lyric_confidence = 1.0 if not bool(note.get("lyric_is_extended")) else 0.5
        timeline.append(
            {
                "note": note,
                "source_index": idx,
                "start": start,
                "end": end,
                "duration": max(duration, 0.0001),
                "lyric_confidence": lyric_confidence,
            }
        )
    timeline.sort(key=lambda item: (item["start"], item["source_index"]))
    return timeline


def _choose_overlap_best_match(
    target_note: Dict[str, Any], source_timeline: Sequence[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    target_start = float(target_note.get("offset_beats") or 0.0)
    target_duration = max(float(target_note.get("duration_beats") or 0.0), 0.0001)
    target_end = target_start + target_duration
    onset_window_beats = max(target_duration, 1.0)

    scored: List[Tuple[float, float, float, int, Dict[str, Any]]] = []
    for item in source_timeline:
        overlap_start = max(target_start, float(item["start"]))
        overlap_end = min(target_end, float(item["end"]))
        overlap_duration = max(0.0, overlap_end - overlap_start)
        if overlap_duration <= 0:
            continue
        overlap_ratio = overlap_duration / target_duration
        onset_delta = abs(target_start - float(item["start"]))
        onset_proximity = max(0.0, 1.0 - (onset_delta / onset_window_beats))
        score = (0.7 * overlap_ratio) + (0.3 * onset_proximity)
        scored.append(
            (
                score,
                float(item["lyric_confidence"]),
                -onset_delta,
                -int(item["source_index"]),
                item,
            )
        )
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][-1]


def _detect_phrase_boundaries(target_notes: Sequence[Dict[str, Any]]) -> set[int]:
    boundaries: set[int] = set()
    last_note_end: Optional[float] = None
    for idx, note in enumerate(target_notes):
        if not _is_countable_sung_note(note):
            continue
        start = float(note.get("offset_beats") or 0.0)
        duration = float(note.get("duration_beats") or 0.0)
        if duration >= 4.0:
            boundaries.add(idx + 1)
        if last_note_end is not None and start - last_note_end >= 1.0:
            boundaries.add(idx)
        last_note_end = start + duration
    return boundaries


def _starts_after_rest(target_notes: Sequence[Dict[str, Any]], note_idx: int) -> bool:
    """The lane's first sung note, or one with a rest or a gap before it."""
    if note_idx > 0 and target_notes[note_idx - 1].get("is_rest"):
        return True
    for previous_idx in range(note_idx - 1, -1, -1):
        previous = target_notes[previous_idx]
        if _is_countable_sung_note(previous):
            previous_end = (float(previous.get("offset_beats") or 0.0)
                            + float(previous.get("duration_beats") or 0.0))
            start = round(float(target_notes[note_idx].get("offset_beats") or 0.0), 6)
            return previous_end < start - 1e-6
    return True


def _copy_lyric_fields(target_note: Dict[str, Any], source_note: Dict[str, Any]) -> None:
    target_note["lyric"] = source_note.get("lyric")
    target_note["syllabic"] = source_note.get("syllabic")
    target_note["lyric_is_extended"] = bool(source_note.get("lyric_is_extended"))
    if source_note.get("lyric_syllables"):
        target_note["lyric_syllables"] = source_note["lyric_syllables"]
    else:
        target_note.pop("lyric_syllables", None)
    lyric_name = source_note.get("lyric_name")
    if isinstance(lyric_name, str) and lyric_name.strip():
        target_note["lyric_name"] = lyric_name.strip()
    else:
        target_note.pop("lyric_name", None)


def _same_voice_ref(left: Any, right: Any) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    try:
        left_part = int(left.get("part_index"))
        right_part = int(right.get("part_index"))
    except (TypeError, ValueError):
        return False
    return left_part == right_part and str(left.get("voice_part_id") or "").strip() == str(
        right.get("voice_part_id") or ""
    ).strip()


def _should_preserve_copied_melody_lyrics(melody_source: Any, lyric_source: Any) -> bool:
    if not isinstance(melody_source, dict):
        return False
    return isinstance(lyric_source, dict) or _same_voice_ref(melody_source, lyric_source)


def _should_apply_policy(note: Dict[str, Any], policy: str) -> bool:
    if policy == "replace_all":
        return True
    if policy in {"fill_missing_only", "preserve_existing"}:
        return not _has_lyric(note)
    return not _has_lyric(note)


def _note_in_measure_range(
    note: Dict[str, Any], measure_range: Optional[Tuple[int, int]]
) -> bool:
    if measure_range is None:
        return True
    start_measure, end_measure = measure_range
    measure = int(note.get("measure_number") or 0)
    return start_measure <= measure <= end_measure


def _notes_overlap_same_measure(
    left: Dict[str, Any], right: Dict[str, Any], *, epsilon: float = 1e-6
) -> bool:
    left_measure = int(left.get("measure_number") or 0)
    right_measure = int(right.get("measure_number") or 0)
    if left_measure != right_measure:
        return False
    left_start = float(left.get("offset_beats") or 0.0)
    right_start = float(right.get("offset_beats") or 0.0)
    left_end = left_start + max(0.0, float(left.get("duration_beats") or 0.0))
    right_end = right_start + max(0.0, float(right.get("duration_beats") or 0.0))
    return left_start < (right_end - epsilon) and right_start < (left_end - epsilon)


def _note_signature(note: Dict[str, Any]) -> Tuple[float, float, float]:
    return (
        round(float(note.get("offset_beats") or 0.0), 6),
        round(float(note.get("duration_beats") or 0.0), 6),
        round(float(note.get("pitch_midi") or 0.0), 6),
    )


def _feature_flag_enabled(name: str) -> bool:
    raw_value = str(os.environ.get(name, "")).strip().lower()
    return raw_value in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return float(default)
    try:
        parsed = float(str(raw_value).strip())
    except (TypeError, ValueError):
        return float(default)
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _env_int(name: str, default: int) -> int:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return int(default)
    try:
        parsed = int(str(raw_value).strip())
    except (TypeError, ValueError):
        return int(default)
    return max(0, parsed)


def _lyric_matches_requested_verse(
    lyric: str,
    *,
    verse_number: Optional[str],
    copy_all_verses: bool,
) -> bool:
    if copy_all_verses:
        return True
    if verse_number is None:
        return True
    parsed_verse = _extract_verse_from_lyric(lyric)
    if parsed_verse is None:
        return True
    return parsed_verse == str(verse_number)


def _persist_transform_metadata(
    score: Dict[str, Any],
    *,
    part_index: int,
    target_voice_part_id: str,
    source_voice_part_id: Optional[str],
    source_part_index: Optional[int] = None,
    transformed_part: Dict[str, Any],
    propagated: bool,
    score_fingerprint: Optional[str] = None,
    transform_hash: Optional[str] = None,
    transform_id: Optional[str] = None,
    appended_part_ref: Optional[Dict[str, Any]] = None,
    modified_musicxml_path: Optional[str] = None,
    derived_lane: Optional[Dict[str, Any]] = None,
) -> None:
    cache = score.setdefault("voice_part_transforms", {})
    key_score = score_fingerprint or "-"
    key_hash = transform_hash or "-"
    key = (
        f"part:{part_index}|target:{target_voice_part_id}"
        f"|source_part:{source_part_index if source_part_index is not None else part_index}"
        f"|source:{source_voice_part_id or '-'}"
        f"|score:{key_score}|hash:{key_hash}"
    )
    cache[key] = {
        "part_index": part_index,
        "target_voice_part_id": target_voice_part_id,
        "source_voice_part_id": source_voice_part_id,
        "source_part_index": source_part_index if source_part_index is not None else part_index,
        "propagated_lyrics": propagated,
        "score_fingerprint": score_fingerprint,
        "transform_hash": transform_hash,
        "transform_id": transform_id,
        "appended_part_ref": appended_part_ref,
        "modified_musicxml_path": modified_musicxml_path,
        "derived_lane": dict(derived_lane) if isinstance(derived_lane, dict) else None,
        "part": transformed_part,
    }


def _finalize_transform_result(
    score: Dict[str, Any],
    *,
    part_index: int,
    target_voice_part_id: str,
    source_voice_part_id: Optional[str],
    source_part_index: Optional[int],
    transformed_part: Dict[str, Any],
    propagated: bool,
    status: str,
    warnings: Optional[List[Dict[str, Any]]] = None,
    validation: Optional[Dict[str, Any]] = None,
    source_musicxml_path: Optional[str] = None,
    target_source_voice_id: Optional[str] = None,
    allow_reuse: bool = True,
    derived_lane: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    resolved_lane = dict(derived_lane) if isinstance(derived_lane, dict) else None
    derived_lane_id = str((resolved_lane or {}).get("derived_lane_id") or "").strip()
    score_fingerprint = _compute_score_fingerprint(score)
    transform_payload = {
        "part_index": part_index,
        "target_voice_part_id": target_voice_part_id,
        "source_voice_part_id": source_voice_part_id,
        "source_part_index": source_part_index if source_part_index is not None else part_index,
        "propagated": propagated,
        "notes": visible_notes(transformed_part.get("notes")),
        "derived_lane_id": derived_lane_id or None,
    }
    transform_hash = hashlib.sha256(
        json.dumps(
            transform_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    transform_id = f"vp:part{part_index}:{target_voice_part_id}:{transform_hash[:12]}"
    derived_part_id = _unused_derived_part_id(
        score,
        _derived_part_id(hashlib.sha256(derived_lane_id.encode("utf-8")).hexdigest())
        if derived_lane_id
        else _derived_part_id(transform_hash),
    )
    derived_part_name = str((resolved_lane or {}).get("display_name") or "").strip()
    if not derived_part_name:
        derived_part_name = _build_derived_part_name(
            score=score,
            part_index=part_index,
            target_voice_part_id=target_voice_part_id,
            source_part_name=str(transformed_part.get("_source_part_name") or "").strip() or None,
        )
    hidden_default_lane = (
        _is_hidden_default_lane(
            score=score,
            part_index=part_index,
            target_voice_part_id=target_voice_part_id,
        )
        or (
            str(target_source_voice_id or "") == "_default"
            and _has_non_default_sibling_voice_parts(score, part_index)
        )
    )

    # Materialized MusicXML belongs to its source session directory. Include
    # that path in the process-wide cache key so equivalent uploads cannot
    # return a derived file owned by a different session.
    source_artifact_key = (
        str(Path(source_musicxml_path).resolve()) if source_musicxml_path else "memory"
    )
    artifact_key = f"{source_artifact_key}:{score_fingerprint}:{transform_hash}:{derived_lane_id or '-'}"
    lock_key = artifact_key
    appended_part_ref: Optional[Dict[str, Any]] = None
    modified_musicxml_path: Optional[str] = None
    reused_transform = False

    with _get_artifact_lock(lock_key):
        existing = (
            _TRANSFORM_ARTIFACT_INDEX.get(artifact_key)
            if allow_reuse and not hidden_default_lane
            else None
        )
        if existing:
            existing_path = existing.get("modified_musicxml_path")
            if isinstance(existing_path, str) and existing_path and Path(existing_path).exists():
                appended_part_ref = dict(existing.get("appended_part_ref") or {})
                modified_musicxml_path = existing_path
                reused_transform = True

        if not hidden_default_lane and not reused_transform and source_musicxml_path:
            materialized = _materialize_transformed_part(
                source_musicxml_path=source_musicxml_path,
                transformed_part=transformed_part,
                part_id=derived_part_id,
                part_name=derived_part_name,
                transform_hash=transform_hash,
            )
            if materialized.get("status") != "ready":
                # Without the lane in the MusicXML, saving this score would keep
                # a version whose JSON and MusicXML disagree.
                raise MusicXmlAppendError(
                    str(materialized.get("message") or "failed to write the derived part")
                )
            appended_part_ref = materialized.get("appended_part_ref")
            modified_musicxml_path = materialized.get("modified_musicxml_path")

        if hidden_default_lane:
            modified_musicxml_path = None
            reused_transform = False
            appended_part_ref = {
                "part_id": derived_part_id,
                "part_name": derived_part_name,
                "part_index": part_index,
                "hidden_default_lane": True,
            }
        elif appended_part_ref is None:
            appended_part_ref = {
                "part_id": derived_part_id,
                "part_name": derived_part_name,
            }
        if not hidden_default_lane:
            appended_part_ref = _ensure_derived_part_in_score(
                score,
                transformed_part=transformed_part,
                appended_part_ref=appended_part_ref,
            )
        _TRANSFORM_ARTIFACT_INDEX[artifact_key] = {
            "transform_id": transform_id,
            "transform_hash": transform_hash,
            "score_fingerprint": score_fingerprint,
            "appended_part_ref": appended_part_ref,
            "modified_musicxml_path": modified_musicxml_path,
        }

    _persist_transform_metadata(
        score,
        part_index=part_index,
        target_voice_part_id=target_voice_part_id,
        source_voice_part_id=source_voice_part_id,
        source_part_index=source_part_index,
        transformed_part=transformed_part,
        propagated=propagated,
        score_fingerprint=score_fingerprint,
        transform_hash=transform_hash,
        transform_id=transform_id,
        appended_part_ref=appended_part_ref,
        modified_musicxml_path=modified_musicxml_path,
        derived_lane=resolved_lane,
    )
    if isinstance(modified_musicxml_path, str) and modified_musicxml_path:
        score["source_musicxml_path"] = modified_musicxml_path

    result: Dict[str, Any] = {
        "status": status,
        "score": score,
        "part_index": int(appended_part_ref.get("part_index", part_index)),
        "transform_id": transform_id,
        "score_fingerprint": score_fingerprint,
        "transform_hash": transform_hash,
        "appended_part_ref": appended_part_ref,
        "modified_musicxml_path": modified_musicxml_path,
        "reused_transform": reused_transform,
        "hidden_default_lane": hidden_default_lane,
        "derived_lane": resolved_lane,
    }
    if warnings:
        result["warnings"] = warnings
    if validation:
        result["validation"] = validation
    return _cleanup_hidden_derived_outputs(result)


def _get_artifact_lock(lock_key: str) -> threading.Lock:
    with _ARTIFACT_LOCKS_GUARD:
        lock = _ARTIFACT_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _ARTIFACT_LOCKS[lock_key] = lock
        return lock


def _compute_score_fingerprint(score: Dict[str, Any]) -> str:
    canonical = {
        "title": score.get("title"),
        "tempos": score.get("tempos"),
        "parts": score.get("parts"),
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def _derived_part_id(transform_hash: str) -> str:
    return f"P_DERIVED_{transform_hash[:10].upper()}"


def _unused_derived_part_id(score: Dict[str, Any], base_id: str) -> str:
    """The id for a new split part: its lane's id, unless another part already has it.

    The id comes from the lane, so splitting the same lane again finds the part this
    score's split records say it made, and replaces it. A part that already has the id
    but no record here (one in an uploaded score that SightSinger split before) is a
    part of its own: the new one takes the next free id, so neither overwrites the other.
    """
    transforms = score.get("voice_part_transforms")
    for transform in (transforms.values() if isinstance(transforms, dict) else []):
        ref = transform.get("appended_part_ref") if isinstance(transform, dict) else None
        if isinstance(ref, dict) and ref.get("part_id") == base_id:
            return base_id
    taken = {
        str(part.get(key))
        for part in score.get("parts") or []
        if isinstance(part, dict)
        for key in ("part_id", "raw_part_id")
        if part.get(key)
    }
    candidate, number = base_id, 2
    while candidate in taken:
        candidate, number = f"{base_id}_{number}", number + 1
    return candidate


def _build_derived_part_name(
    *, score: Dict[str, Any], part_index: int, target_voice_part_id: str,
    source_part_name: Optional[str] = None,
) -> str:
    parts = score.get("parts") or []
    resolved_source_part_name = str(source_part_name or "").strip()
    source_part_id = ""
    if 0 <= part_index < len(parts):
        if not resolved_source_part_name:
            resolved_source_part_name = str(parts[part_index].get("part_name") or "").strip()
        source_part_id = str(parts[part_index].get("part_id") or "").strip()
    if resolved_source_part_name and not re.match(r"^voice\s+part\s+\d+$", resolved_source_part_name, re.IGNORECASE):
        return f"{resolved_source_part_name} - {target_voice_part_id} (Derived)"
    if source_part_id:
        return f"{source_part_id} - {target_voice_part_id} (Derived)"
    return f"Part {part_index + 1} - {target_voice_part_id} (Derived)"


def _is_hidden_default_lane(
    *, score: Dict[str, Any], part_index: int, target_voice_part_id: str
) -> bool:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return False
    analysis = _analyze_part_voice_parts(parts[part_index], part_index)
    target_meta = _find_voice_part_by_id(analysis.get("voice_parts") or [], target_voice_part_id)
    if target_meta is None:
        return False
    if str(target_meta.get("source_voice_id") or "") != "_default":
        return False
    sibling_voice_parts = [
        vp
        for vp in (analysis.get("voice_parts") or [])
        if str(vp.get("source_voice_id") or "") != "_default"
    ]
    return bool(sibling_voice_parts)


def _has_non_default_sibling_voice_parts(score: Dict[str, Any], part_index: int) -> bool:
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return False
    analysis = _analyze_part_voice_parts(parts[part_index], part_index)
    return any(
        str(vp.get("source_voice_id") or "") != "_default"
        for vp in (analysis.get("voice_parts") or [])
    )


def _hidden_derived_part_identifiers(score: Dict[str, Any]) -> Dict[str, set[str]]:
    """Identify helper lanes: a staff's shared line while that staff has other voices.

    Every lane made by a transform has a record, so a part with a record is a
    helper only if its record says so (``recorded_part_ids`` vs ``part_ids``).
    Names and voice-part labels are kept for parts without a record (older
    sessions): a name built from the part name is the same on every staff of
    a two-staff part, so it can't tell a helper from a real lane.
    """
    part_ids: set[str] = set()
    recorded_part_ids: set[str] = set()
    part_names: set[str] = set()
    voice_part_ids: set[str] = set()
    hidden_lanes: set[tuple[int, str]] = set()
    for part_index, part in enumerate(score.get("parts") or []):
        analysis = _analyze_part_voice_parts(part, part_index)
        for voice_part in analysis.get("voice_parts") or []:
            voice_part_id = str(voice_part.get("voice_part_id") or "").strip()
            if voice_part_id and _is_hidden_default_lane(
                score=score,
                part_index=part_index,
                target_voice_part_id=voice_part_id,
            ):
                hidden_lanes.add((part_index, voice_part_id))

    transforms = score.get("voice_part_transforms")
    if isinstance(transforms, dict):
        for value in transforms.values():
            if not isinstance(value, dict):
                continue
            appended_ref = value.get("appended_part_ref")
            if not isinstance(appended_ref, dict):
                continue
            part_id = str(appended_ref.get("part_id") or "").strip()
            if part_id:
                recorded_part_ids.add(part_id)
            try:
                lane = (int(value.get("part_index")), str(value.get("target_voice_part_id") or "").strip())
            except (TypeError, ValueError):
                lane = None
            if not bool(appended_ref.get("hidden_default_lane")) and lane not in hidden_lanes:
                continue
            part_name = str(appended_ref.get("part_name") or "").strip()
            if part_id:
                part_ids.add(part_id)
            if part_name:
                part_names.add(part_name)
            target_voice_part_id = str(value.get("target_voice_part_id") or "").strip()
            if target_voice_part_id:
                voice_part_ids.add(target_voice_part_id)

    for part_index, voice_part_id in hidden_lanes:
        voice_part_ids.add(voice_part_id)
        part_names.add(
            _build_derived_part_name(
                score=score,
                part_index=part_index,
                target_voice_part_id=voice_part_id,
            )
        )

    return {
        "part_ids": part_ids,
        "recorded_part_ids": recorded_part_ids,
        "part_names": part_names,
        "voice_part_ids": voice_part_ids,
    }


def _matches_hidden_derived_part(
    part_id: str, part_name: str, hidden_derived_parts: Dict[str, set[str]]
) -> bool:
    if part_id and part_id in hidden_derived_parts.get("recorded_part_ids", set()):
        return part_id in hidden_derived_parts.get("part_ids", set())
    return (
        part_id in hidden_derived_parts.get("part_ids", set())
        or part_name in hidden_derived_parts.get("part_names", set())
        or _part_name_matches_hidden_voice_part_id(
            part_name,
            hidden_derived_parts.get("voice_part_ids", set()),
        )
    )


def _cleanup_hidden_derived_outputs(
    result: Dict[str, Any],
    *,
    source_score: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Final guardrail: remove hidden/helper derived lanes from returned outputs."""
    cleaned = dict(result)
    result_score = cleaned.get("score")
    hidden = _merge_hidden_derived_identifiers(
        _hidden_derived_part_identifiers(source_score or {}),
        _hidden_derived_part_identifiers(result_score if isinstance(result_score, dict) else {}),
    )
    if not any(values for key, values in hidden.items() if key != "recorded_part_ids"):
        return cleaned

    if isinstance(result_score, dict):
        _remove_hidden_derived_parts_from_score(result_score, hidden)

    modified_path = cleaned.get("modified_musicxml_path")
    if isinstance(modified_path, str) and modified_path.strip():
        _remove_hidden_derived_parts_from_musicxml_path(modified_path, hidden)
    _remove_hidden_refs_from_result_payload(cleaned, hidden)
    return cleaned


def _merge_hidden_derived_identifiers(
    *items: Dict[str, set[str]]
) -> Dict[str, set[str]]:
    merged: Dict[str, set[str]] = {
        "part_ids": set(),
        "recorded_part_ids": set(),
        "part_names": set(),
        "voice_part_ids": set(),
    }
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in merged:
            merged[key].update(
                str(value).strip()
                for value in item.get(key, set())
                if str(value).strip()
            )
    return merged


def _remove_hidden_derived_parts_from_score(
    score: Dict[str, Any],
    hidden_derived_parts: Dict[str, set[str]],
) -> None:
    parts = score.get("parts")
    if not isinstance(parts, list):
        return
    score["parts"] = [
        part
        for part in parts
        if not (
            isinstance(part, dict)
            and _matches_hidden_derived_part(
                str(part.get("part_id") or "").strip(),
                str(part.get("part_name") or "").strip(),
                hidden_derived_parts,
            )
        )
    ]


def _remove_hidden_refs_from_result_payload(
    result: Dict[str, Any],
    hidden_derived_parts: Dict[str, set[str]],
) -> None:
    appended_ref = result.get("appended_part_ref")
    if isinstance(appended_ref, dict) and _appended_ref_matches_hidden(
        appended_ref, hidden_derived_parts
    ):
        result.pop("appended_part_ref", None)

    appended_refs = result.get("appended_part_refs")
    if isinstance(appended_refs, list):
        visible_refs = [
            ref
            for ref in appended_refs
            if not (
                isinstance(ref, dict)
                and _appended_ref_matches_hidden(ref, hidden_derived_parts)
            )
        ]
        if visible_refs:
            result["appended_part_refs"] = visible_refs
            if not isinstance(result.get("appended_part_ref"), dict):
                result["appended_part_ref"] = visible_refs[-1]
        else:
            result.pop("appended_part_refs", None)

    targets = result.get("targets")
    if isinstance(targets, list):
        result["targets"] = [
            target
            for target in targets
            if not (
                isinstance(target, dict)
                and bool(target.get("hidden_default_lane"))
            )
        ]


def _appended_ref_matches_hidden(
    appended_ref: Dict[str, Any],
    hidden_derived_parts: Dict[str, set[str]],
) -> bool:
    if bool(appended_ref.get("hidden_default_lane")):
        return True
    return _matches_hidden_derived_part(
        str(appended_ref.get("part_id") or "").strip(),
        str(appended_ref.get("part_name") or "").strip(),
        hidden_derived_parts,
    )


def _remove_hidden_derived_parts_from_musicxml_path(
    path: str,
    hidden_derived_parts: Dict[str, set[str]],
) -> None:
    try:
        tree = ET.parse(path)
    except Exception:
        return
    root = tree.getroot()
    ns = _xml_namespace(root.tag)
    q = lambda tag: f"{{{ns}}}{tag}" if ns else tag
    _remove_hidden_derived_parts_from_musicxml(
        root,
        q=q,
        hidden_derived_parts=hidden_derived_parts,
    )
    try:
        tree.write(path, encoding="utf-8", xml_declaration=True)
    except Exception:
        return


def _resolve_source_musicxml_path(score: Dict[str, Any]) -> Optional[str]:
    raw_path = score.get("source_musicxml_path")
    if isinstance(raw_path, str) and raw_path.strip():
        return raw_path
    return None


def _ensure_derived_part_in_score(
    score: Dict[str, Any],
    *,
    transformed_part: Dict[str, Any],
    appended_part_ref: Dict[str, Any],
) -> Dict[str, Any]:
    parts = score.setdefault("parts", [])
    part_id = str(appended_part_ref.get("part_id") or "").strip()
    part_name = str(
        appended_part_ref.get("part_name")
        or transformed_part.get("part_name")
        or "Derived Voice Part"
    )
    if not part_id:
        part_id = _derived_part_id(
            hashlib.sha256(
                json.dumps(transformed_part, sort_keys=True, separators=(",", ":")).encode(
                    "utf-8"
                )
            ).hexdigest()
        )
    derived_part = {
        "part_id": part_id,
        "part_name": part_name,
        "notes": [dict(note) for note in visible_notes(transformed_part.get("notes"))],
    }
    if transformed_part.get("measure_numbers"):
        derived_part["measure_numbers"] = list(transformed_part["measure_numbers"])

    existing_index = next(
        (idx for idx, part in enumerate(parts) if str(part.get("part_id")) == part_id),
        None,
    )
    if existing_index is None:
        parts.append(derived_part)
        existing_index = len(parts) - 1
    else:
        parts[existing_index] = derived_part

    out = dict(appended_part_ref)
    out["part_id"] = part_id
    out["part_name"] = part_name
    out["part_index"] = existing_index
    return out


def _materialize_transformed_part(
    *,
    source_musicxml_path: str,
    transformed_part: Dict[str, Any],
    part_id: str,
    part_name: str,
    transform_hash: str,
) -> Dict[str, Any]:
    source_path = Path(source_musicxml_path)
    if not source_path.exists():
        return {
            "status": "error",
            "action": "musicxml_append_failed",
            "message": f"source MusicXML does not exist: {source_musicxml_path}",
        }
    try:
        tree = ET.parse(source_path)
    except Exception as exc:
        return {
            "status": "error",
            "action": "musicxml_append_failed",
            "message": f"failed to parse source MusicXML: {exc}",
        }
    root = tree.getroot()
    ns = _xml_namespace(root.tag)
    q = lambda tag: f"{{{ns}}}{tag}" if ns else tag

    part_list = root.find(q("part-list"))
    if part_list is None:
        part_list = ET.Element(q("part-list"))
        root.insert(0, part_list)
    if part_list.find(f"{q('score-part')}[@id='{part_id}']") is None:
        score_part = ET.SubElement(part_list, q("score-part"), {"id": part_id})
        ET.SubElement(score_part, q("part-name")).text = part_name

    existing_part = root.find(f"{q('part')}[@id='{part_id}']")
    if existing_part is not None:
        root.remove(existing_part)
    derived_part = ET.SubElement(root, q("part"), {"id": part_id})

    source_parts = root.findall(q("part"))
    raw_source_part_id = _resolve_raw_source_part_id(
        source_musicxml_path=source_musicxml_path,
        transformed_part=transformed_part,
    )
    reference_part = _resolve_reference_part_for_transformed(
        source_parts=source_parts,
        transformed_part=transformed_part,
        derived_part_id=part_id,
        raw_source_part_id=raw_source_part_id,
    )
    divisions = _resolve_divisions(reference_part, q) if reference_part is not None else 1
    _append_transformed_measures(
        derived_part,
        transformed_notes=visible_notes(transformed_part.get("notes")),
        divisions=divisions,
        reference_part=reference_part,
        source_staff=_source_staff_number(transformed_part, raw_source_part_id),
        q=q,
    )
    if reference_part is not None:
        source_numbers, new_numbers = (
            [measure.get("number") for measure in part.findall(q("measure"))]
            for part in (reference_part, derived_part)
        )
        if new_numbers != source_numbers:
            return {
                "status": "error",
                "action": "musicxml_append_failed",
                "message": f"the bars of {part_id} are not those of its source part",
            }

    output_stem = _normalize_materialized_musicxml_stem(source_path.stem)
    output_path = source_path.with_name(f"{output_stem}.derived_{transform_hash[:10]}.xml")
    try:
        tree.write(output_path, encoding="utf-8", xml_declaration=True)
    except Exception:
        temp_dir = Path(tempfile.gettempdir())
        output_path = temp_dir / f"{source_path.stem}.derived_{transform_hash[:10]}.xml"
        tree.write(output_path, encoding="utf-8", xml_declaration=True)

    return {
        "status": "ready",
        "modified_musicxml_path": str(output_path),
        "appended_part_ref": {
            "part_id": part_id,
            "part_name": part_name,
        },
    }


def _normalize_materialized_musicxml_stem(stem: str) -> str:
    """Strip trailing .derived_<hash> segments to avoid double-derived filenames."""
    normalized = stem
    while True:
        updated = _DERIVED_STEM_SUFFIX_RE.sub("", normalized)
        if updated == normalized:
            return normalized
        normalized = updated


def _remove_hidden_derived_parts_from_musicxml(
    root: ET.Element,
    *,
    q: Any,
    hidden_derived_parts: Dict[str, set[str]],
) -> None:
    hidden_ids = {
        str(value).strip()
        for value in hidden_derived_parts.get("part_ids", set())
        if str(value).strip()
    }
    hidden_names = {
        str(value).strip()
        for value in hidden_derived_parts.get("part_names", set())
        if str(value).strip()
    }
    hidden_voice_part_ids = {
        str(value).strip()
        for value in hidden_derived_parts.get("voice_part_ids", set())
        if str(value).strip()
    }
    if not hidden_ids and not hidden_names and not hidden_voice_part_ids:
        return

    removed_ids: set[str] = set()
    part_list = root.find(q("part-list"))
    if part_list is not None:
        for score_part in list(part_list.findall(q("score-part"))):
            part_id = str(score_part.get("id") or "").strip()
            part_name = str(score_part.findtext(q("part-name")) or "").strip()
            if _matches_hidden_derived_part(part_id, part_name, hidden_derived_parts):
                if part_id:
                    removed_ids.add(part_id)
                part_list.remove(score_part)

    for part_node in list(root.findall(q("part"))):
        part_id = str(part_node.get("id") or "").strip()
        if part_id in removed_ids or _matches_hidden_derived_part(part_id, "", hidden_derived_parts):
            root.remove(part_node)


def _part_name_matches_hidden_voice_part_id(
    part_name: str, hidden_voice_part_ids: set[str]
) -> bool:
    """Match only legacy bare helper names, never another part's derived lane.

    Voice-part labels such as ``voice part 2`` are local to a source part.  The
    broader suffix match previously treated ``Soprano - voice part 2
    (Derived)`` as the hidden default lane of an unrelated Piano part.
    Source-qualified generated names are tracked through ``part_names`` above;
    this fallback is solely for older bare names such as ``voice part 2
    (Derived)``.
    """
    normalized_name = re.sub(r"\s+", " ", str(part_name or "")).strip().lower()
    if not normalized_name.endswith("(derived)"):
        return False
    for voice_part_id in hidden_voice_part_ids:
        normalized_voice = re.sub(r"\s+", " ", str(voice_part_id or "")).strip().lower()
        if normalized_voice and normalized_name == f"{normalized_voice} (derived)":
            return True
    return False


def _resolve_reference_part_for_transformed(
    *,
    source_parts: Sequence[ET.Element],
    transformed_part: Dict[str, Any],
    derived_part_id: str,
    raw_source_part_id: Optional[str],
) -> Optional[ET.Element]:
    if raw_source_part_id:
        for candidate in source_parts:
            if candidate.get("id") == raw_source_part_id:
                return candidate
    transformed_part_id = str(transformed_part.get("part_id") or "").strip()
    if transformed_part_id:
        for candidate in source_parts:
            if candidate.get("id") == transformed_part_id:
                return candidate
    source_part_index = transformed_part.get("_source_part_index")
    if isinstance(source_part_index, int) and 0 <= source_part_index < len(source_parts):
        candidate = source_parts[source_part_index]
        if candidate.get("id") != derived_part_id:
            return candidate
    for candidate in source_parts:
        if candidate.get("id") != derived_part_id:
            return candidate
    return None


def _resolve_raw_source_part_id(
    *, source_musicxml_path: str, transformed_part: Dict[str, Any]
) -> Optional[str]:
    """Resolve parser-facing source metadata before reading raw MusicXML parts."""
    raw_source_part_id = str(
        transformed_part.get("_raw_source_part_id")
        or transformed_part.get("raw_part_id")
        or ""
    ).strip()
    if raw_source_part_id:
        return raw_source_part_id
    source_part_id = str(transformed_part.get("_source_part_id") or "").strip()
    try:
        if source_part_id:
            return resolve_part_reference(
                part_id=source_part_id, source_path=source_musicxml_path
            ).raw_part_id
    except (OSError, ValueError, ET.ParseError):
        return None
    return None


def _xml_namespace(tag: str) -> Optional[str]:
    if tag.startswith("{") and "}" in tag:
        return tag[1 : tag.index("}")]
    return None


def _resolve_divisions(reference_part: ET.Element, q: Any) -> int:
    for measure in reference_part.findall(q("measure")):
        attributes = measure.find(q("attributes"))
        if attributes is None:
            continue
        divisions_node = attributes.find(q("divisions"))
        if divisions_node is None or not divisions_node.text:
            continue
        try:
            value = int(divisions_node.text)
            if value > 0:
                return value
        except Exception:
            continue
    return 1


def _derived_lane_tie_types(
    transformed_notes: Sequence[Dict[str, Any]],
) -> Dict[int, Tuple[str, ...]]:
    """Return the MusicXML tie types to write for each note, keyed by id(note).

    A note keeps the tie it carried in the source only where the derived lane
    still connects it: the neighbouring sung note must have the same pitch,
    touch it, and carry the matching half of the tie. Splitting a chord can
    pair a tied note with a different one, and that tie would join two pitches.
    """
    sung = sorted(
        (note for note in transformed_notes if not note.get("is_rest")),
        key=lambda note: (
            int(note.get("measure_number") or 0),
            float(note.get("offset_beats") or 0.0),
        ),
    )

    def connected(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
        first_end = float(first.get("offset_beats") or 0.0) + float(
            first.get("duration_beats") or 0.0
        )
        return (
            first.get("tie_type") in {"start", "continue"}
            and second.get("tie_type") in {"stop", "continue"}
            and first.get("pitch_midi") is not None
            and first.get("pitch_midi") == second.get("pitch_midi")
            and abs(first_end - float(second.get("offset_beats") or 0.0)) <= 1e-6
        )

    tie_types: Dict[int, Tuple[str, ...]] = {}
    for index, note in enumerate(sung):
        types: List[str] = []
        if index > 0 and connected(sung[index - 1], note):
            types.append("stop")
        if index + 1 < len(sung) and connected(note, sung[index + 1]):
            types.append("start")
        if types:
            tie_types[id(note)] = tuple(types)
    return tie_types


def _reference_measure_length_beats(
    measure: ET.Element, q: Any, divisions: int, nominal_beats: float
) -> float:
    """Use the source bar's length as the parser reads it.

    That is its written length, including an unmarked pickup, except that a
    bar holding only one rest typed whole (or marked as a measure rest) lasts
    its full time signature: music21 stretches that rest, so the notes in later
    bars sit where the stretched bar ends.
    """
    notes = measure.findall(q("note"))
    if len(notes) == 1 and notes[0].find(q("rest")) is not None:
        rest = notes[0]
        rest_type = (rest.findtext(q("type")) or "").strip()
        marked = rest.find(q("rest")).get("measure") == "yes" and rest_type in {"", "whole", "breve"}
        plain_whole = (
            rest_type in {"whole", "breve"}
            and rest.find(q("dot")) is None
            and rest.find(q("time-modification")) is None
        )
        if marked or plain_whole:
            return nominal_beats
    cursor = 0
    end = 0
    for child in measure:
        if child.tag == q("note"):
            if child.find(q("chord")) is not None or child.find(q("grace")) is not None:
                continue
            cursor += int(child.findtext(q("duration")) or 0)
        elif child.tag == q("forward"):
            cursor += int(child.findtext(q("duration")) or 0)
        elif child.tag == q("backup"):
            cursor -= int(child.findtext(q("duration")) or 0)
        end = max(end, cursor)
    written_beats = end / float(divisions)
    return written_beats if written_beats > 0 else nominal_beats


def _reference_bar_lengths(
    reference_measures: Sequence[ET.Element], q: Any, divisions: int
) -> List[float]:
    """Return each source bar's length in beats, counted in the source's own divisions."""
    current_time = {"beats": 4, "beat_type": 4}
    current_divisions = divisions
    lengths: List[float] = []
    for measure in reference_measures:
        attributes = measure.find(q("attributes"))
        _update_time_signature(attributes, q, current_time)
        if attributes is not None:
            source_divisions = attributes.findtext(q("divisions"))
            if source_divisions and source_divisions.isdigit() and int(source_divisions) > 0:
                current_divisions = int(source_divisions)
        nominal_beats = float(current_time["beats"]) * (4.0 / float(current_time["beat_type"]))
        lengths.append(
            _reference_measure_length_beats(measure, q, current_divisions, nominal_beats)
        )
    return lengths


def _derived_lane_divisions(
    reference_divisions: int,
    transformed_notes: Sequence[Dict[str, Any]],
    bar_lengths: Sequence[float],
) -> int:
    """Return the fewest divisions per quarter that count every lane length exactly.

    A lane can hold notes from a part written in finer divisions than the part
    it is laid over, so the reference part's divisions are only the floor.
    """
    values = list(bar_lengths)
    for note in transformed_notes:
        values.append(float(note.get("offset_beats") or 0.0))
        values.append(float(note.get("duration_beats") or 1.0))
    divisions = reference_divisions
    for value in values:
        # music21 keeps offsets as fractions up to this denominator.
        divisions = math.lcm(divisions, Fraction(value).limit_denominator(65535).denominator)
    return divisions


def _append_gap_rests(
    measure_node: ET.Element, *, gap_beats: float, divisions: int, q: Any
) -> None:
    """Fill a silent interval with rests whose types match exact durations."""
    remaining = int(round(gap_beats * divisions))
    if remaining <= 0:
        return
    choices: List[Tuple[int, str, int]] = []
    for name, base in (
        ("whole", 4.0), ("half", 2.0), ("quarter", 1.0),
        ("eighth", 0.5), ("16th", 0.25), ("32nd", 0.125),
        ("64th", 0.0625), ("128th", 0.03125),
    ):
        for dots in range(4):
            beats = base * sum(0.5**n for n in range(dots + 1))
            duration = int(round(beats * divisions))
            if duration > 0 and abs(duration / divisions - beats) <= 1e-9:
                choices.append((duration, name, dots))
    choices.sort(key=lambda choice: (-choice[0], choice[2]))
    while remaining > 0:
        choice = next((item for item in choices if item[0] <= remaining), None)
        rest_node = ET.SubElement(measure_node, q("note"))
        ET.SubElement(rest_node, q("rest"))
        if choice is None:
            # Tuplet subdivisions can be exact in divisions without a plain
            # note type. MusicXML still parses the exact duration.
            ET.SubElement(rest_node, q("duration")).text = str(remaining)
            ET.SubElement(rest_node, q("voice")).text = "1"
            return
        duration, name, dots = choice
        ET.SubElement(rest_node, q("duration")).text = str(duration)
        ET.SubElement(rest_node, q("voice")).text = "1"
        ET.SubElement(rest_node, q("type")).text = name
        for _ in range(dots):
            ET.SubElement(rest_node, q("dot"))
        remaining -= duration


def _append_transformed_measures(
    part_node: ET.Element,
    *,
    transformed_notes: Sequence[Dict[str, Any]],
    divisions: int,
    reference_part: Optional[ET.Element],
    q: Any,
    source_staff: int = 1,
) -> None:
    by_measure: Dict[int, List[Dict[str, Any]]] = {}
    for note in transformed_notes:
        measure = int(note.get("measure_number") or 0)
        by_measure.setdefault(measure, []).append(note)
    tie_types_by_note = _derived_lane_tie_types(transformed_notes)
    reference_measures = (
        [m for m in reference_part.findall(q("measure"))] if reference_part is not None else []
    )
    if reference_measures:
        ordered_measures = reference_measures
    else:
        ordered_measures = [
            ET.Element(q("measure"), {"number": str(num)})
            for num in sorted(by_measure)
        ]
    bar_lengths = _reference_bar_lengths(reference_measures, q, divisions)
    divisions = _derived_lane_divisions(divisions, transformed_notes, bar_lengths)

    bar_start = 0.0
    for idx, ref_measure in enumerate(ordered_measures):
        measure_number = ref_measure.attrib.get("number") or str(idx + 1)
        measure_int = int(measure_number) if measure_number.isdigit() else idx + 1
        measure_attributes = {"number": str(measure_number)}
        if ref_measure.get("implicit") == "yes":
            measure_attributes["implicit"] = "yes"
        measure_node = ET.SubElement(part_node, q("measure"), measure_attributes)

        ref_attributes = ref_measure.find(q("attributes"))
        attributes = (
            _single_staff_attributes_copy(ref_attributes, q, source_staff)
            if ref_attributes is not None
            else ET.Element(q("attributes"))
        )
        # Every lane duration is counted in the lane's own divisions, written
        # once in its first bar. A source change of divisions would rescale them.
        for divisions_node in attributes.findall(q("divisions")):
            attributes.remove(divisions_node)
        if idx == 0:
            divisions_node = ET.Element(q("divisions"))
            divisions_node.text = str(divisions)
            attributes.insert(0, divisions_node)
        if len(attributes):
            measure_node.append(attributes)

        # Without a source part, every bar holds lane notes, which set its length below.
        bar_length = bar_lengths[idx] if reference_measures else 4.0
        bar_end = bar_start + bar_length
        notes = sorted(
            by_measure.get(measure_int, []),
            key=lambda row: (float(row.get("offset_beats") or 0.0), float(row.get("pitch_midi") or 0.0)),
        )
        if not reference_measures and notes:
            # The lane alone cannot tell where absent earlier bars started.
            bar_start = float(notes[0].get("offset_beats") or 0.0)
            # Its end is unknown too, so do not fill trailing silence.
            bar_end = max(
                float(note.get("offset_beats") or 0.0)
                + float(note.get("duration_beats") or 1.0)
                for note in notes
            )
            bar_length = bar_end - bar_start
        if not notes:
            duration_beats = bar_length
            duration_div = max(1, int(round(duration_beats * float(divisions))))
            rest_node = ET.SubElement(measure_node, q("note"))
            ET.SubElement(rest_node, q("rest"))
            ET.SubElement(rest_node, q("duration")).text = str(duration_div)
            ET.SubElement(rest_node, q("voice")).text = "1"
            rest_type = _duration_to_type(duration_beats)
            ET.SubElement(rest_node, q("type")).text = rest_type
            for _ in range(_coerce_dot_count(None)):
                ET.SubElement(rest_node, q("dot"))
            bar_start = bar_end
            continue

        cursor = bar_start
        for note in notes:
            note_start = float(note.get("offset_beats") or 0.0)
            if note_start - cursor > 1e-6:
                _append_gap_rests(
                    measure_node, gap_beats=note_start - cursor, divisions=divisions, q=q
                )
            note_node = ET.SubElement(measure_node, q("note"))
            duration_beats = float(note.get("duration_beats") or 1.0)
            if note.get("is_rest"):
                ET.SubElement(note_node, q("rest"))
            else:
                pitch_node = ET.SubElement(note_node, q("pitch"))
                step = str(note.get("pitch_step") or "").strip()
                alter_raw = note.get("pitch_alter")
                octave_raw = note.get("pitch_octave")
                if step and octave_raw is not None:
                    alter = int(alter_raw) if alter_raw is not None else 0
                    octave = int(octave_raw)
                else:
                    step, alter, octave = _midi_to_pitch_components(
                        float(note.get("pitch_midi") or 60.0)
                    )
                ET.SubElement(pitch_node, q("step")).text = step
                if alter != 0:
                    ET.SubElement(pitch_node, q("alter")).text = str(alter)
                ET.SubElement(pitch_node, q("octave")).text = str(octave)
            duration_div = max(
                1, int(round(duration_beats * float(divisions)))
            )
            ET.SubElement(note_node, q("duration")).text = str(duration_div)
            tie_types = tie_types_by_note.get(id(note), ())
            for tie_type in tie_types:
                ET.SubElement(note_node, q("tie"), {"type": tie_type})
            ET.SubElement(note_node, q("voice")).text = "1"
            note_type = _duration_to_type(duration_beats)
            ET.SubElement(note_node, q("type")).text = note_type
            for _ in range(_coerce_dot_count(note.get("dot_count"))):
                ET.SubElement(note_node, q("dot"))
            if tie_types:
                notations_node = ET.SubElement(note_node, q("notations"))
                for tie_type in tie_types:
                    ET.SubElement(notations_node, q("tied"), {"type": tie_type})
            lyric = note.get("lyric")
            if isinstance(lyric, str) and lyric.strip():
                lyric_attributes: Dict[str, str] = {}
                lyric_line_index = note.get("lyric_line_index")
                if lyric_line_index is not None and str(lyric_line_index).strip():
                    lyric_attributes["number"] = str(lyric_line_index).strip()
                lyric_name = note.get("lyric_name")
                if isinstance(lyric_name, str) and lyric_name.strip():
                    lyric_attributes["name"] = lyric_name.strip()
                lyric_node = ET.SubElement(note_node, q("lyric"), lyric_attributes)
                for position, (text, tag) in enumerate(note_syllables(note)):
                    if position:
                        ET.SubElement(lyric_node, q("elision"))
                    syllabic = str(tag or "").strip().lower()
                    if syllabic in {"single", "begin", "middle", "end"}:
                        ET.SubElement(lyric_node, q("syllabic")).text = syllabic
                    ET.SubElement(lyric_node, q("text")).text = text
                if bool(note.get("lyric_is_extended")):
                    ET.SubElement(lyric_node, q("extend"))
            cursor = max(cursor, note_start + duration_beats)
        if bar_end - cursor > 1e-6:
            _append_gap_rests(
                measure_node, gap_beats=bar_end - cursor, divisions=divisions, q=q
            )
        bar_start = bar_end


def _source_staff_number(
    transformed_part: Dict[str, Any], raw_source_part_id: Optional[str]
) -> int:
    """Return which staff of its raw MusicXML part the source part was, from 1."""
    source_part_id = str(transformed_part.get("_source_part_id") or "").strip()
    if not source_part_id or source_part_id == (raw_source_part_id or ""):
        return 1
    match = _SPLIT_STAFF_PART_ID_RE.search(source_part_id)
    return int(match.group(1)) if match else 1


def _single_staff_attributes_copy(
    attributes: ET.Element, q: Any, source_staff: int = 1
) -> ET.Element:
    """Copy measure attributes while forcing derived singing parts to one staff.

    Staff-numbered attributes (clef, staff-details, ...) are kept only for the
    staff the derived part was taken from, which becomes its only staff.
    """
    copied = ET.fromstring(ET.tostring(attributes))
    for staves in list(copied.findall(q("staves"))):
        staves.text = "1"

    for child in list(copied):
        number = child.get("number")
        if number is None:
            continue
        try:
            staff_number = int(str(number).strip())
        except ValueError:
            continue
        if staff_number != source_staff:
            copied.remove(child)
        else:
            child.attrib.pop("number", None)
    return copied


def _update_time_signature(
    attributes: Optional[ET.Element], q: Any, current_time: Dict[str, int]
) -> None:
    if attributes is None:
        return
    time_node = attributes.find(q("time"))
    if time_node is None:
        return
    beats_node = time_node.find(q("beats"))
    beat_type_node = time_node.find(q("beat-type"))
    if beats_node is not None and beats_node.text and beats_node.text.strip().isdigit():
        current_time["beats"] = int(beats_node.text.strip())
    if (
        beat_type_node is not None
        and beat_type_node.text
        and beat_type_node.text.strip().isdigit()
    ):
        current_time["beat_type"] = int(beat_type_node.text.strip())


def _midi_to_pitch_components(midi: float) -> Tuple[str, int, int]:
    midi_int = int(round(midi))
    octave = (midi_int // 12) - 1
    classes = [
        ("C", 0),
        ("C", 1),
        ("D", 0),
        ("D", 1),
        ("E", 0),
        ("F", 0),
        ("F", 1),
        ("G", 0),
        ("G", 1),
        ("A", 0),
        ("A", 1),
        ("B", 0),
    ]
    step, alter = classes[midi_int % 12]
    return step, alter, octave


def _duration_to_type(duration_beats: float) -> str:
    if duration_beats >= 4.0:
        return "whole"
    if duration_beats >= 2.0:
        return "half"
    if duration_beats >= 1.0:
        return "quarter"
    if duration_beats >= 0.5:
        return "eighth"
    return "16th"


def _coerce_dot_count(value: Any) -> int:
    try:
        return max(0, min(3, int(value)))
    except (TypeError, ValueError):
        return 0


def _collect_global_lyric_source_options(
    score: Dict[str, Any], *, exclude_part_index: int
) -> List[Dict[str, Any]]:
    options: List[Dict[str, Any]] = []
    seen = set()
    parts = score.get("parts") or []
    for idx, part in enumerate(parts):
        if idx == exclude_part_index:
            continue
        analysis = _analyze_part_voice_parts(part, idx)
        for vp in analysis["voice_parts"]:
            if vp["lyric_note_count"] <= 0:
                continue
            if _voice_part_has_generated_solfege_lyrics(part, vp):
                continue
            key = (idx, str(vp["voice_part_id"]))
            if key in seen:
                continue
            seen.add(key)
            options.append(_make_source_option(idx, str(vp["voice_part_id"])))
    return options


def _collect_all_lyric_source_options(score: Dict[str, Any]) -> List[Dict[str, Any]]:
    options: List[Dict[str, Any]] = []
    seen = set()
    parts = score.get("parts") or []
    for idx, part in enumerate(parts):
        analysis = _analyze_part_voice_parts(part, idx)
        for vp in analysis["voice_parts"]:
            if vp["lyric_note_count"] <= 0:
                continue
            if _voice_part_has_generated_solfege_lyrics(part, vp):
                continue
            key = (idx, str(vp["voice_part_id"]))
            if key in seen:
                continue
            seen.add(key)
            options.append(_make_source_option(idx, str(vp["voice_part_id"])))
    return options


def _build_measure_lyric_coverage(
    part: Dict[str, Any], voice_parts: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    by_source_voice = {
        str(vp["source_voice_id"]): vp["voice_part_id"] for vp in voice_parts
    }
    per_measure: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for note in visible_notes(part.get("notes")):
        if not _is_countable_sung_note(note):
            continue
        measure = int(note.get("measure_number") or 0)
        source_voice = _voice_key(note.get("voice"))
        voice_part_id = by_source_voice.get(source_voice)
        if voice_part_id is None:
            continue
        measure_bucket = per_measure.setdefault(measure, {})
        stats = measure_bucket.setdefault(
            voice_part_id,
            {
                "voice_part_id": voice_part_id,
                "sung_note_count": 0,
                "lyric_note_count": 0,
                "word_lyric_note_count": 0,
                "extension_lyric_note_count": 0,
                "empty_lyric_note_count": 0,
                "verses_present": [],
            },
        )
        stats["sung_note_count"] += 1
        lyric_kind = _lyric_kind(note)
        if lyric_kind == "word":
            stats["word_lyric_note_count"] += 1
            stats["lyric_note_count"] += 1
            verse = _extract_verse_from_lyric(note.get("lyric"))
            if verse and verse not in stats["verses_present"]:
                stats["verses_present"].append(verse)
        elif lyric_kind == "extension":
            stats["extension_lyric_note_count"] += 1
            stats["lyric_note_count"] += 1
        else:
            stats["empty_lyric_note_count"] += 1

    rows: List[Dict[str, Any]] = []
    for measure in sorted(per_measure):
        voice_stats = []
        for voice_part_id in sorted(per_measure[measure]):
            stats = per_measure[measure][voice_part_id]
            sung = int(stats["sung_note_count"])
            lyric = int(stats["lyric_note_count"])
            word_lyric = int(stats["word_lyric_note_count"])
            extension_lyric = int(stats["extension_lyric_note_count"])
            empty_lyric = int(stats["empty_lyric_note_count"])
            ratio = float(lyric) / float(sung) if sung > 0 else 0.0
            word_ratio = float(word_lyric) / float(sung) if sung > 0 else 0.0
            extension_ratio = float(extension_lyric) / float(sung) if sung > 0 else 0.0
            voice_stats.append(
                {
                    "voice_part_id": voice_part_id,
                    "sung_note_count": sung,
                    "lyric_note_count": lyric,
                    "word_lyric_note_count": word_lyric,
                    "extension_lyric_note_count": extension_lyric,
                    "empty_lyric_note_count": empty_lyric,
                    "lyric_coverage_ratio": round(ratio, 4),
                    "word_lyric_coverage_ratio": round(word_ratio, 4),
                    "extension_lyric_ratio": round(extension_ratio, 4),
                    "verses_present": sorted(stats["verses_present"]),
                }
            )
        rows.append({"measure_number": measure, "voice_parts": voice_stats})
    return rows


def _build_source_candidate_hints(
    score: Dict[str, Any],
    *,
    target_part_index: int,
    voice_parts: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    parts = score.get("parts") or []
    if target_part_index < 0 or target_part_index >= len(parts):
        return []

    target_part = parts[target_part_index]
    measure_min, measure_max = _get_measure_span(visible_notes(target_part.get("notes")))
    hints: List[Dict[str, Any]] = []
    for target_voice in voice_parts:
        target_notes = _select_part_notes_for_voice(
            visible_notes(target_part.get("notes")),
            target_voice["source_voice_id"],
        )
        target_offsets = {
            round(float(note.get("offset_beats") or 0.0), 6)
            for note in target_notes
            if _is_countable_sung_note(note)
        }
        ranked_sources: List[Dict[str, Any]] = []
        for candidate in _collect_all_lyric_source_options(score):
            source_part_index = int(candidate["source_part_index"])
            source_voice_part_id = str(candidate["source_voice_part_id"])
            source_part = parts[source_part_index]
            source_analysis = _analyze_part_voice_parts(source_part, source_part_index)
            source_meta = _find_voice_part_by_id(
                source_analysis["voice_parts"], source_voice_part_id
            )
            if source_meta is None or source_meta["lyric_note_count"] <= 0:
                continue
            source_notes = _select_part_notes_for_voice(
                visible_notes(source_part.get("notes")),
                source_meta["source_voice_id"],
            )
            lyric_offsets = {
                round(float(note.get("offset_beats") or 0.0), 6)
                for note in source_notes
                if _is_countable_sung_note(note) and _has_lyric(note)
            }
            if not lyric_offsets:
                continue
            if target_offsets:
                overlap_ratio = len(target_offsets & lyric_offsets) / len(target_offsets)
            else:
                overlap_ratio = 0.0
            source_lyric_density = (
                float(source_meta["lyric_note_count"]) / float(source_meta["note_count"])
                if source_meta["note_count"] > 0
                else 0.0
            )
            rank_score = (0.7 * overlap_ratio) + (0.3 * source_lyric_density)
            ranked_sources.append(
                {
                    "part_index": source_part_index,
                    "voice_part_id": source_voice_part_id,
                    "rank_score": round(rank_score, 4),
                    "overlap_ratio": round(overlap_ratio, 4),
                    "lyric_density": round(source_lyric_density, 4),
                }
            )
        ranked_sources.sort(
            key=lambda row: (
                -float(row["rank_score"]),
                int(row["part_index"]),
                str(row["voice_part_id"]),
            )
        )
        hints.append(
            {
                "target_voice_part_id": target_voice["voice_part_id"],
                "start_measure": measure_min,
                "end_measure": measure_max,
                "ranked_sources": ranked_sources[:6],
            }
        )
    return hints


def _has_bar(note: Dict[str, Any]) -> bool:
    """The note is in a numbered bar. A pickup is often numbered 0."""
    number = note.get("measure_number")
    return number is not None and int(number) >= 0


def _part_bars(part: Dict[str, Any]) -> List[int]:
    """The bar numbers of a part, in order. After a split, each new part must have exactly these."""
    numbers = {int(number) for number in part.get("measure_numbers") or () if int(number) >= 0}
    if numbers:
        return sorted(numbers)
    # A score read before parts kept their bar numbers: bar 1 (or 0) to the last bar with music.
    with_notes = {int(note["measure_number"]) for note in visible_notes(part.get("notes")) if _has_bar(note)}
    return list(range(min(with_notes | {1}), max(with_notes) + 1)) if with_notes else []


def source_bars(score: Optional[Dict[str, Any]], part_index: int) -> List[int]:
    """The bar numbers that a plan for this part must cover."""
    parts = (score or {}).get("parts") or []
    return _part_bars(parts[part_index]) if 0 <= part_index < len(parts) else []


def _wrong_bars(bars: Sequence[int], sections: Sequence[Dict[str, Any]]) -> str:
    """Names the source bars missing from the sections, and the bars that aren't in the source."""
    if not bars:
        return ""  # nothing to compare with
    planned = {bar for s in sections for bar in range(s["start_measure"], s["end_measure"] + 1)}
    found = {"missing": sorted(set(bars) - planned), "not in the part": sorted(planned - set(bars))}
    return "; ".join(
        f"{kind}: " + ", ".join(
            str(r["start"]) if r["start"] == r["end"] else f"{r['start']}-{r['end']}"
            for r in _collapse_measure_ranges(numbers)
        )
        for kind, numbers in found.items() if numbers
    )


def _get_measure_span(notes: Sequence[Dict[str, Any]]) -> Tuple[int, int]:
    measures = sorted(
        int(note.get("measure_number") or 0)
        for note in notes
        if _has_bar(note)
    )
    if not measures:
        return 0, 0
    return measures[0], measures[-1]


def _make_source_option(source_part_index: int, source_voice_part_id: str) -> Dict[str, Any]:
    return {
        "source_part_index": source_part_index,
        "source_voice_part_id": source_voice_part_id,
    }


def _voice_part_has_generated_solfege_lyrics(
    part: Dict[str, Any], voice_part: Dict[str, Any]
) -> bool:
    notes = _select_part_notes_for_voice(
        visible_notes(part.get("notes")),
        str(voice_part.get("source_voice_id") or ""),
    )
    return any(
        _is_countable_sung_note(note)
        and _has_lyric(note)
        and _is_generated_solfege_lyric(note)
        for note in notes
    )


def _match_source_option(
    options: Sequence[Dict[str, Any]],
    *,
    source_part_index: int,
    source_voice_part_id: str,
) -> Optional[Dict[str, Any]]:
    for option in options:
        if (
            int(option.get("source_part_index", -1)) == int(source_part_index)
            and str(option.get("source_voice_part_id", "")).strip().lower()
            == str(source_voice_part_id).strip().lower()
        ):
            return option
    return None


def _normalize_section_overrides(
    raw_overrides: Any,
    *,
    target_ref: Dict[str, Any],
    score: Optional[Dict[str, Any]],
    field_name: str,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if raw_overrides is None:
        return [], None
    if not isinstance(raw_overrides, list):
        return [], _plan_error(
            "invalid_plan_payload",
            f"{field_name} must be a list.",
        )["error"]

    target_part_index = int(target_ref["part_index"])
    part_span = _resolve_part_measure_span(score, target_part_index)
    normalized: List[Dict[str, Any]] = []
    for idx, raw_override in enumerate(raw_overrides):
        if not isinstance(raw_override, dict):
            return [], _plan_error(
                "invalid_section_override",
                f"{field_name}[{idx}] must be an object.",
            )["error"]
        start_measure = raw_override.get("start_measure")
        end_measure = raw_override.get("end_measure")
        if not isinstance(start_measure, int) or not isinstance(end_measure, int):
            return [], _plan_error(
                "invalid_section_override",
                f"{field_name}[{idx}] start_measure/end_measure must be integers.",
            )["error"]
        if start_measure > end_measure:
            return [], _plan_error(
                "invalid_section_override",
                f"{field_name}[{idx}] start_measure cannot exceed end_measure.",
            )["error"]
        if part_span is not None:
            span_start, span_end = part_span
            if start_measure < span_start or end_measure > span_end:
                return [], _plan_error(
                    "invalid_section_override",
                    (
                        f"{field_name}[{idx}] range {start_measure}-{end_measure} is out of "
                        f"bounds for target part ({span_start}-{span_end})."
                    ),
                )["error"]
        source_ref, source_error = _normalize_voice_ref(
            raw_override.get("source"),
            field_name=f"{field_name}[{idx}].source",
            allow_voice_id=False,
            score=score,
        )
        if source_error is not None:
            return [], source_error
        strategy = str(raw_override.get("strategy", "strict_onset")).strip()
        policy = str(raw_override.get("policy", "fill_missing_only")).strip()
        if strategy not in VALID_PROPAGATION_STRATEGIES:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{field_name}[{idx}] strategy is invalid: {strategy}",
            )["error"]
        if policy not in VALID_PROPAGATION_POLICIES:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{field_name}[{idx}] policy is invalid: {policy}",
            )["error"]
        normalized.append(
            {
                "start_measure": int(start_measure),
                "end_measure": int(end_measure),
                "source": source_ref,
                "strategy": strategy,
                "policy": policy,
                "precedence": idx,
            }
        )
    return normalized, None


def _normalize_timeline_sections(
    raw_sections: Any,
    *,
    target_ref: Dict[str, Any],
    score: Optional[Dict[str, Any]],
    field_name: str,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not isinstance(raw_sections, list) or not raw_sections:
        return [], _plan_error(
            "invalid_plan_payload",
            f"{field_name} must be a non-empty list.",
        )["error"]

    target_part_index = int(target_ref["part_index"])
    normalized: List[Dict[str, Any]] = []
    prev_end: Optional[int] = None
    for idx, raw_section in enumerate(raw_sections):
        section_name = f"{field_name}[{idx}]"
        if not isinstance(raw_section, dict):
            return [], _plan_error(
                "invalid_plan_payload",
                f"{section_name} must be an object.",
            )["error"]
        start_measure = raw_section.get("start_measure")
        end_measure = raw_section.get("end_measure")
        if not isinstance(start_measure, int) or not isinstance(end_measure, int):
            return [], _plan_error(
                "invalid_section_range",
                f"{section_name} start_measure/end_measure must be integers.",
            )["error"]
        if start_measure < 0 or end_measure < 0:
            return [], _plan_error(
                "invalid_section_range",
                f"{section_name} start_measure/end_measure must be >= 0.",
            )["error"]
        if start_measure > end_measure:
            return [], _plan_error(
                "invalid_section_range",
                f"{section_name} start_measure cannot exceed end_measure.",
            )["error"]
        if prev_end is not None and start_measure <= prev_end:
            return [], _plan_error(
                "overlapping_sections",
                f"{section_name} overlaps with the previous section.",
            )["error"]
        mode = str(raw_section.get("mode") or "").strip().lower()
        if mode not in VALID_TIMELINE_SECTION_MODES:
            return [], _plan_error(
                "invalid_section_mode",
                f"{section_name} mode must be one of: {sorted(VALID_TIMELINE_SECTION_MODES)}.",
            )["error"]

        decision_type = str(
            raw_section.get("decision_type") or "EXTRACT_FROM_VOICE"
        ).strip()
        if decision_type not in VALID_TIMELINE_DECISION_TYPES:
            return [], _plan_error(
                "invalid_section_mode",
                f"{section_name} decision_type is invalid: {decision_type}",
            )["error"]
        method = str(raw_section.get("method") or "trivial").strip()
        if method not in PUBLIC_TIMELINE_METHODS:
            return [], _plan_error(
                "invalid_section_mode",
                f"{section_name} method is invalid: {method}. Allowed methods: {sorted(PUBLIC_TIMELINE_METHODS)}.",
            )["error"]
        raw_rank_index = raw_section.get("rank_index", 0)
        try:
            rank_index = int(raw_rank_index)
        except (TypeError, ValueError):
            return [], _plan_error(
                "invalid_plan_enum",
                f"{section_name} rank_index must be an integer.",
            )["error"]
        if rank_index < 0:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{section_name} rank_index must be >= 0.",
            )["error"]
        rank_fallback = str(raw_section.get("rank_fallback") or "greedy").strip().lower()
        if rank_fallback not in VALID_RANK_FALLBACKS:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{section_name} rank_fallback is invalid: {rank_fallback}",
            )["error"]
        # Who sings a single note in these bars; overrides the target's policy.
        section_shared_note_policy = raw_section.get("split_shared_note_policy")
        if section_shared_note_policy is not None:
            section_shared_note_policy = str(section_shared_note_policy).strip()
            if section_shared_note_policy not in VALID_SPLIT_SHARED_NOTE_POLICIES:
                return [], _plan_error(
                    "invalid_plan_enum",
                    f"{section_name} split_shared_note_policy is invalid: {section_shared_note_policy}",
                )["error"]
            if decision_type != "SPLIT_CHORDS_SELECT_NOTES" or method != "ranked":
                return [], _plan_error(
                    "invalid_plan_payload",
                    (
                        f"{section_name} split_shared_note_policy applies only to "
                        "SPLIT_CHORDS_SELECT_NOTES sections with method ranked."
                    ),
                )["error"]

        melody_raw = raw_section.get("melody_source")
        lyric_raw = raw_section.get("lyric_source")
        melody_source = None
        lyric_source = None

        if mode == "rest":
            if melody_raw is not None or lyric_raw is not None:
                return [], _plan_error(
                    "invalid_plan_payload",
                    f"{section_name} rest mode cannot include source fields.",
                )["error"]
        else:
            if melody_raw is None and lyric_raw is None:
                return [], _plan_error(
                    "empty_section_source",
                    f"{section_name} derive mode must include melody_source and/or lyric_source.",
                )["error"]
            if melody_raw is not None:
                melody_source, melody_error = _normalize_voice_ref(
                    melody_raw,
                    field_name=f"{section_name}.melody_source",
                    allow_voice_id=False,
                    score=score,
                )
                if melody_error is not None:
                    return [], _plan_error(
                        "malformed_section_source",
                        f"{section_name}.melody_source is invalid.",
                    )["error"]
            if lyric_raw is not None:
                lyric_source, lyric_error = _normalize_voice_ref(
                    lyric_raw,
                    field_name=f"{section_name}.lyric_source",
                    allow_voice_id=False,
                    score=score,
                )
                if lyric_error is not None:
                    return [], _plan_error(
                        "malformed_section_source",
                        f"{section_name}.lyric_source is invalid.",
                    )["error"]

        strategy = str(raw_section.get("lyric_strategy", "strict_onset")).strip()
        policy = str(raw_section.get("lyric_policy", "fill_missing_only")).strip()
        if strategy not in VALID_PROPAGATION_STRATEGIES:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{section_name} lyric_strategy is invalid: {strategy}",
            )["error"]
        if policy not in VALID_PROPAGATION_POLICIES:
            return [], _plan_error(
                "invalid_plan_enum",
                f"{section_name} lyric_policy is invalid: {policy}",
            )["error"]
        has_source_line = "lyric_source_line" in raw_section
        source_line = raw_section.get("lyric_source_line")
        source_line_invalid = False
        if has_source_line:
            source_line_invalid = (
                not isinstance(source_line, dict)
                or set(source_line) != {"staff", "voice_part_id"}
                or (source_line["voice_part_id"] is not None
                    and (not isinstance(source_line["voice_part_id"], str)
                         or not source_line["voice_part_id"]))
            )
            if not source_line_invalid:
                staff = source_line["staff"]
                if staff is None:
                    source_line_invalid = strategy != "staff_line"
                else:
                    source_line_invalid = (
                        not isinstance(staff, str) or not staff
                        or strategy not in {"strict_onset", "overlap_best_match", "syllable_flow"}
                        or lyric_source is None
                        or not any(_staff_scope_key(note) == staff for note in
                                   (visible_notes(score["parts"][lyric_source["part_index"]].get("notes"))))
                    )
        if source_line_invalid:
            return [], _plan_error(
                "malformed_section_source",
                f"{section_name}.lyric_source_line is invalid.",
            )["error"]
        normalized_section = {
            "start_measure": int(start_measure),
            "end_measure": int(end_measure),
            "mode": mode,
            "decision_type": decision_type,
            "method": method,
            "rank_index": rank_index,
            "rank_fallback": rank_fallback,
            "melody_source": melody_source,
            "lyric_source": lyric_source,
            "lyric_strategy": strategy,
            "lyric_policy": policy,
        }
        if has_source_line:
            normalized_section["lyric_source_line"] = dict(source_line)
        if section_shared_note_policy is not None:
            normalized_section["split_shared_note_policy"] = section_shared_note_policy
        normalized.append(normalized_section)
        prev_end = end_measure

    wrong_bars = _wrong_bars(source_bars(score, target_part_index), normalized)
    if wrong_bars:
        return [], _plan_error(
            "non_contiguous_sections",
            f"{field_name} must cover each bar of the source part once, and no other bar: {wrong_bars}.",
        )["error"]
    return normalized, None


def _resolve_part_measure_span(
    score: Optional[Dict[str, Any]], part_index: int
) -> Optional[Tuple[int, int]]:
    if not score:
        return None
    parts = score.get("parts") or []
    if part_index < 0 or part_index >= len(parts):
        return None
    return _get_measure_span(visible_notes(parts[part_index].get("notes")))


def _normalize_voice_ref(
    raw_ref: Any,
    *,
    field_name: str,
    allow_voice_id: bool,
    score: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    if not isinstance(raw_ref, dict):
        return {}, _plan_error(
            "invalid_plan_target_ref",
            f"{field_name} must be an object.",
        )["error"]

    raw_part_id = raw_ref.get("part_id")
    raw_part_index = raw_ref.get("part_index")
    part_id: Optional[str] = None
    if isinstance(raw_part_id, str) and raw_part_id.strip():
        if not isinstance(score, dict):
            return {}, _plan_error(
                "invalid_plan_target_ref",
                f"{field_name}.part_id requires the active parsed score.",
            )["error"]
        try:
            reference = resolve_part_reference(part_id=raw_part_id, score=score)
        except ValueError as exc:
            return {}, _plan_error("invalid_plan_target_ref", str(exc))["error"]
        raw_part_index = reference.parser_part_index
        part_id = reference.parser_part_id
    elif isinstance(raw_part_index, int) and not isinstance(raw_part_index, bool):
        # Internal and legacy compatibility. Public MCP plans use part_id.
        if isinstance(score, dict):
            parts = score.get("parts") or []
            if 0 <= raw_part_index < len(parts) and isinstance(parts[raw_part_index], dict):
                part_id = str(parts[raw_part_index].get("part_id") or "").strip() or None
    else:
        return {}, _plan_error(
            "invalid_plan_target_ref",
            f"{field_name}.part_id must be an exact parser-visible part ID.",
        )["error"]

    voice_part_id = raw_ref.get("voice_part_id")
    if not isinstance(voice_part_id, str) or not voice_part_id.strip():
        if allow_voice_id:
            raw_voice_id = raw_ref.get("voice_id")
            if isinstance(raw_voice_id, str) and raw_voice_id.strip():
                voice_part_id = raw_voice_id
            else:
                return {}, _plan_error(
                    "invalid_plan_target_ref",
                    f"{field_name}.voice_part_id is required.",
                )["error"]
        else:
            return {}, _plan_error(
                "invalid_plan_target_ref",
                f"{field_name}.voice_part_id is required.",
            )["error"]

    normalized = {
        "part_index": int(raw_part_index),
        "voice_part_id": str(voice_part_id).strip(),
    }
    if part_id:
        normalized["part_id"] = part_id
    return normalized, None


def _plan_error(action: str, message: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "error": _action_required(action, message, code=action),
    }


def _musicxml_append_error(exc: MusicXmlAppendError) -> Dict[str, Any]:
    """Report a lane that could not be written; no score is returned to save."""
    return {
        "status": "error",
        "action": MUSICXML_APPEND_FAILED_ACTION,
        "message": str(exc),
    }


def _action_required(action: str, message: str, **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "status": "action_required",
        "action": action,
        "message": message,
    }
    payload.update(extra)
    return payload


def _reviewable_action_required_from_finalized(
    finalized_result: Dict[str, Any],
    *,
    action: str,
    message: str,
    **extra: Any,
) -> Dict[str, Any]:
    """Convert a finalized transform result into an action_required review payload."""
    payload = _action_required(action, message, **extra)
    for key in (
        "score",
        "part_index",
        "transform_id",
        "score_fingerprint",
        "transform_hash",
        "appended_part_ref",
        "modified_musicxml_path",
        "reused_transform",
        "hidden_default_lane",
        "warnings",
        "validation",
        "metadata",
    ):
        if key in finalized_result:
            payload[key] = finalized_result[key]
    return payload


def _build_review_materialization_payload(
    *,
    score: Dict[str, Any],
    part_index: int,
    target_voice_part_id: str,
    source_voice_part_id: Optional[str],
    source_part_index: Optional[int],
    transformed_part: Dict[str, Any],
    propagated: bool,
    validation: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[Dict[str, Any]]] = None,
    source_musicxml_path: Optional[str] = None,
    target_source_voice_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Capture the data needed to materialize a reviewable candidate later."""
    return {
        "score": score,
        "part_index": part_index,
        "target_voice_part_id": target_voice_part_id,
        "source_voice_part_id": source_voice_part_id,
        "source_part_index": source_part_index,
        "transformed_part": transformed_part,
        "propagated": propagated,
        "status": "ready",
        "warnings": warnings or [],
        "validation": validation or {},
        "source_musicxml_path": source_musicxml_path,
        "target_source_voice_id": target_source_voice_id,
    }


def _build_review_materialization_payload_from_result(
    result: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Reconstruct deferred materialization data from a finalized target result."""
    score = result.get("score")
    transform_id = result.get("transform_id")
    if not isinstance(score, dict) or not isinstance(transform_id, str) or not transform_id:
        return None
    transforms = score.get("voice_part_transforms") or {}
    if not isinstance(transforms, dict):
        return None
    for value in transforms.values():
        if not isinstance(value, dict):
            continue
        if str(value.get("transform_id") or "") != transform_id:
            continue
        transformed_part = value.get("part")
        if not isinstance(transformed_part, dict):
            return None
        target_source_voice_id = None
        source_voice_part_id = value.get("source_voice_part_id")
        source_part_index = value.get("source_part_index")
        target_voice_part_id = value.get("target_voice_part_id")
        part_index = value.get("part_index")
        # Recover the raw source voice id from the transformed part when available.
        if isinstance(transformed_part.get("_source_voice_id"), str):
            target_source_voice_id = transformed_part.get("_source_voice_id")
        return _build_review_materialization_payload(
            score=score,
            part_index=int(part_index),
            target_voice_part_id=str(target_voice_part_id),
            source_voice_part_id=(
                str(source_voice_part_id) if isinstance(source_voice_part_id, str) else None
            ),
            source_part_index=(
                int(source_part_index) if isinstance(source_part_index, int) else None
            ),
            transformed_part=transformed_part,
            propagated=bool(value.get("propagated_lyrics")),
            validation=result.get("validation") if isinstance(result.get("validation"), dict) else {},
            warnings=[dict(item) for item in (result.get("warnings") or []) if isinstance(item, dict)],
            source_musicxml_path=result.get("modified_musicxml_path")
            or score.get("source_musicxml_path"),
            target_source_voice_id=target_source_voice_id,
        )
    return None


def _merge_validation_payloads(validations: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge per-target validation payloads into a candidate-level summary."""
    if not validations:
        return {}

    total_word = 0
    total_extension = 0
    total_missing = 0
    total_exempt = 0
    total_source_word = 0
    alignment_values: List[float] = []
    unresolved_measures: set[int] = set()
    total_unprinted = 0
    unprinted_measures: set[int] = set()
    structural_measures: set[int] = set()
    max_simultaneous = 0
    simultaneous_conflicts = 0
    overlap_conflicts = 0
    hard_fail = False

    for validation in validations:
        if not isinstance(validation, dict):
            continue
        total_word += int(validation.get("word_lyric_note_count") or 0)
        total_extension += int(validation.get("extension_lyric_note_count") or 0)
        total_missing += int(validation.get("missing_lyric_sung_note_count") or 0)
        total_exempt += int(validation.get("lyric_exempt_note_count") or 0)
        total_source_word += int(validation.get("source_word_lyric_note_count") or 0)
        if isinstance(validation.get("source_alignment_ratio"), (int, float)):
            alignment_values.append(float(validation["source_alignment_ratio"]))
        for measure in validation.get("unresolved_measures") or []:
            unresolved_measures.add(int(measure))
        total_unprinted += int(validation.get("no_printed_words_note_count") or 0)
        for measure_range in validation.get("no_printed_words_ranges") or []:
            unprinted_measures.update(
                range(int(measure_range["start"]), int(measure_range["end"]) + 1)
            )
        structural = validation.get("structural") or {}
        if isinstance(structural, dict):
            hard_fail = hard_fail or bool(structural.get("hard_fail"))
            max_simultaneous = max(
                max_simultaneous, int(structural.get("max_simultaneous_notes") or 0)
            )
            simultaneous_conflicts += int(structural.get("simultaneous_conflict_count") or 0)
            overlap_conflicts += int(structural.get("overlap_conflict_count") or 0)
            for measure in structural.get("structural_unresolved_measures") or []:
                structural_measures.add(int(measure))

    total_sung = total_word + total_extension + total_missing
    return {
        "lyric_coverage_ratio": (
            float(total_word + total_extension) / float(total_sung) if total_sung else 1.0
        ),
        "word_lyric_coverage_ratio": (
            float(total_word) / float(total_sung) if total_sung else 1.0
        ),
        "extension_lyric_ratio": (
            float(total_extension) / float(total_sung) if total_sung else 0.0
        ),
        "word_lyric_note_count": total_word,
        "extension_lyric_note_count": total_extension,
        "source_word_lyric_note_count": total_source_word,
        "source_alignment_ratio": (
            sum(alignment_values) / len(alignment_values) if alignment_values else 1.0
        ),
        "missing_lyric_sung_note_count": total_missing,
        "lyric_exempt_note_count": total_exempt,
        "unresolved_measures": sorted(unresolved_measures),
        "no_printed_words_note_count": total_unprinted,
        "no_printed_words_ranges": _collapse_measure_ranges(sorted(unprinted_measures)),
        "structural": {
            "hard_fail": hard_fail,
            "max_simultaneous_notes": max_simultaneous,
            "simultaneous_conflict_count": simultaneous_conflicts,
            "overlap_conflict_count": overlap_conflicts,
            "structural_unresolved_measures": sorted(structural_measures),
        },
    }


def _normalize_issue_rule_keys(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize mixed rule metadata keys from lint/postflight payloads."""
    normalized = dict(entry)
    if "rule_severity" not in normalized and "severity" in normalized:
        normalized["rule_severity"] = normalized.get("severity")
    if "rule_domain" not in normalized and "domain" in normalized:
        normalized["rule_domain"] = normalized.get("domain")
    return normalized


def _extract_issue_entries_from_target_result(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect normalized issue entries from one target result payload."""
    issue_entries: List[Dict[str, Any]] = []
    failed_rules = result.get("failed_validation_rules")
    if isinstance(failed_rules, list):
        for entry in failed_rules:
            if isinstance(entry, dict):
                issue_entries.append(_normalize_issue_rule_keys(entry))
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        for entry in warnings:
            if not isinstance(entry, dict):
                continue
            rule_metadata = entry.get("rule_metadata")
            if isinstance(rule_metadata, dict):
                issue_entries.append(_normalize_issue_rule_keys(rule_metadata))
    lint_findings = result.get("lint_findings")
    if isinstance(lint_findings, list):
        for entry in lint_findings:
            if isinstance(entry, dict):
                issue_entries.append(_normalize_issue_rule_keys(entry))
    return issue_entries


def _count_impacted_measures_for_issues(
    issues: Sequence[Dict[str, Any]],
    *,
    severity: str,
    domain: Optional[str] = None,
) -> int:
    """Return union-count of impacted measures for one severity/domain bucket."""
    impacted: set[int] = set()
    for issue in issues:
        if str(issue.get("rule_severity") or "") != severity:
            continue
        if domain is not None and str(issue.get("rule_domain") or "") != domain:
            continue
        issue_measures = issue.get("impacted_measures")
        if isinstance(issue_measures, list):
            for measure in issue_measures:
                if isinstance(measure, int):
                    impacted.add(measure)
        issue_ranges = issue.get("impacted_ranges")
        if isinstance(issue_ranges, list):
            for item in issue_ranges:
                if not isinstance(item, dict):
                    continue
                start = item.get("start")
                end = item.get("end")
                if isinstance(start, int) and isinstance(end, int) and start <= end:
                    impacted.update(range(start, end + 1))
    return len(impacted)


def _has_structural_p0_issue(issues: Sequence[Dict[str, Any]]) -> bool:
    """Return True if any issue is structural P0."""
    return any(
        str(issue.get("rule_severity") or "") == "P0"
        and str(issue.get("rule_domain") or "") == "STRUCTURAL"
        for issue in issues
    )


def _classify_target_quality_from_issues(issues: Sequence[Dict[str, Any]]) -> int:
    """Return per-target quality class 3/2/1 from normalized issues."""
    structural_p1_measures = _count_impacted_measures_for_issues(
        issues, severity="P1", domain="STRUCTURAL"
    )
    lyric_p1_measures = _count_impacted_measures_for_issues(
        issues, severity="P1", domain="LYRIC"
    )
    p2_measures = _count_impacted_measures_for_issues(issues, severity="P2")
    if structural_p1_measures > 0 or lyric_p1_measures > 0:
        return 1
    if p2_measures > 0:
        return 2
    return 3


def _build_preprocess_target_output(result: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize one target result for multi-target candidate aggregation."""
    issues = _extract_issue_entries_from_target_result(result)
    structural_p1_measures = _count_impacted_measures_for_issues(
        issues, severity="P1", domain="STRUCTURAL"
    )
    lyric_p1_measures = _count_impacted_measures_for_issues(
        issues, severity="P1", domain="LYRIC"
    )
    p2_measures = _count_impacted_measures_for_issues(issues, severity="P2")
    visible = not bool(result.get("hidden_default_lane"))
    review_required = (
        str(result.get("status") or "") == "action_required"
        and str(result.get("action") or "") == "validation_failed_needs_review"
    )
    target_output: Dict[str, Any] = {
        "status": result.get("status"),
        "action": result.get("action"),
        "code": result.get("code"),
        "message": result.get("message"),
        "part_index": result.get("part_index"),
        "target_voice_part_id": result.get("target_voice_part"),
        "derived_lane": result.get("derived_lane"),
        "transform_id": result.get("transform_id"),
        "appended_part_ref": result.get("appended_part_ref"),
        "hidden_default_lane": bool(result.get("hidden_default_lane")),
        "visible": visible,
        "review_required": review_required,
        "structurally_valid": not _has_structural_p0_issue(issues),
        "quality_class": _classify_target_quality_from_issues(issues),
        "structural_p1_measures": structural_p1_measures,
        "lyric_p1_measures": lyric_p1_measures,
        "p2_measures": p2_measures,
        "issues": issues,
    }
    for key in (
        "validation",
        "warnings",
        "section_results",
        "failing_ranges",
        "failed_validation_rules",
        "modified_musicxml_path",
    ):
        value = result.get(key)
        if value is not None:
            target_output[key] = value
    return target_output


def _merge_target_output_warnings(target_outputs: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collect warnings from visible targets for top-level compatibility."""
    merged: List[Dict[str, Any]] = []
    for target in target_outputs:
        if not bool(target.get("visible", True)):
            continue
        warnings = target.get("warnings")
        if isinstance(warnings, list):
            merged.extend(dict(item) for item in warnings if isinstance(item, dict))
    return merged


def _merge_target_output_issues(target_outputs: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collect issue entries from visible targets for top-level compatibility."""
    merged: List[Dict[str, Any]] = []
    for target in target_outputs:
        if not bool(target.get("visible", True)):
            continue
        issues = target.get("issues")
        if isinstance(issues, list):
            merged.extend(dict(item) for item in issues if isinstance(item, dict))
    return merged


def _merge_target_output_validations(target_outputs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge visible target validations for top-level compatibility."""
    validations: List[Dict[str, Any]] = []
    for target in target_outputs:
        if not bool(target.get("visible", True)):
            continue
        validation = target.get("validation")
        if isinstance(validation, dict):
            validations.append(validation)
    return _merge_validation_payloads(validations)


def _build_review_materialization_bundle(
    *,
    base_score: Dict[str, Any],
    steps: Sequence[Dict[str, Any]],
    warnings: Optional[List[Dict[str, Any]]] = None,
    validation: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Capture a multi-target review candidate for deferred materialization."""
    return {
        "base_score": base_score,
        "steps": list(steps),
        "warnings": list(warnings or []),
        "validation": dict(validation or {}),
        "metadata": dict(metadata or {}),
    }


def finalize_review_materialization(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Materialize a deferred reviewable candidate into a finalized transform result."""
    steps = payload.get("steps")
    if isinstance(steps, list):
        running_score = deepcopy(payload.get("base_score") or {})
        last_result: Optional[Dict[str, Any]] = None
        appended_refs: List[Dict[str, Any]] = []
        for raw_step in steps:
            if not isinstance(raw_step, dict):
                continue
            step = dict(raw_step)
            step["score"] = running_score
            if isinstance(running_score, dict) and running_score.get("source_musicxml_path"):
                step["source_musicxml_path"] = running_score.get("source_musicxml_path")
            step_result = _finalize_transform_result(
                step["score"],
                part_index=int(step["part_index"]),
                target_voice_part_id=str(step["target_voice_part_id"]),
                source_voice_part_id=step.get("source_voice_part_id"),
                source_part_index=step.get("source_part_index"),
                transformed_part=dict(step["transformed_part"]),
                propagated=bool(step.get("propagated")),
                status=str(step.get("status") or "ready"),
                warnings=list(step.get("warnings") or []),
                validation=dict(step.get("validation") or {}),
                source_musicxml_path=step.get("source_musicxml_path"),
                target_source_voice_id=step.get("target_source_voice_id"),
                allow_reuse=False,
            )
            running_score = step_result.get("score", running_score)
            appended_ref = step_result.get("appended_part_ref")
            if isinstance(appended_ref, dict):
                appended_refs.append(appended_ref)
            last_result = step_result

        if last_result is None:
            return {"score": running_score}

        finalized = dict(last_result)
        finalized["score"] = running_score
        if appended_refs:
            finalized["appended_part_refs"] = appended_refs
            finalized["appended_part_ref"] = appended_refs[-1]
        if payload.get("warnings"):
            finalized["warnings"] = payload.get("warnings")
        if payload.get("validation"):
            finalized["validation"] = payload.get("validation")
        if payload.get("metadata"):
            metadata = finalized.setdefault("metadata", {})
            metadata.update(dict(payload["metadata"]))
        return _cleanup_hidden_derived_outputs(
            finalized,
            source_score=payload.get("base_score") if isinstance(payload.get("base_score"), dict) else None,
        )

    finalized = _finalize_transform_result(
        payload["score"],
        part_index=int(payload["part_index"]),
        target_voice_part_id=str(payload["target_voice_part_id"]),
        source_voice_part_id=payload.get("source_voice_part_id"),
        source_part_index=payload.get("source_part_index"),
        transformed_part=dict(payload["transformed_part"]),
        propagated=bool(payload.get("propagated")),
        status=str(payload.get("status") or "ready"),
        warnings=list(payload.get("warnings") or []),
        validation=dict(payload.get("validation") or {}),
        source_musicxml_path=payload.get("source_musicxml_path"),
        target_source_voice_id=payload.get("target_source_voice_id"),
    )
    return _cleanup_hidden_derived_outputs(
        finalized,
        source_score=payload.get("score") if isinstance(payload.get("score"), dict) else None,
    )


def build_infeasible_anchor_action_required(
    *,
    error: Exception,
    part_index: Optional[int] = None,
    voice_id: Optional[str] = None,
    voice_part_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a user-facing action_required payload for timing infeasibility."""
    details: Dict[str, Any] = {"raw_error": str(error)}
    to_payload = getattr(error, "to_payload", None)
    if callable(to_payload):
        payload = to_payload()
        if isinstance(payload, dict):
            details.update(payload)
    if part_index is not None:
        details["part_index"] = int(part_index)
    if voice_id:
        details["voice_id"] = str(voice_id)
    if voice_part_id:
        details["voice_part_id"] = str(voice_part_id)
    return _action_required(
        "infeasible_anchor_budget",
        (
            "Timing allocation is infeasible for at least one lyric group "
            "(phoneme count exceeds available anchor frames)."
        ),
        code="infeasible_anchor_budget",
        **details,
    )


def build_preprocessing_required_action(
    *,
    part_index: int,
    reason: str,
    failed_validation_rules: Optional[List[str]] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
    message: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a user-facing action_required payload for line-preparation requirements."""
    payload = _action_required(
        "preprocessing_required",
        message
        or (
            "This part needs to be split into a clean singing line before synthesis. "
            "Prepare the derived part first, then synthesize that derived part."
        ),
        code="preprocessing_required",
        part_index=int(part_index),
        reason=reason,
    )
    if failed_validation_rules:
        payload["failed_validation_rules"] = list(failed_validation_rules)
    if diagnostics:
        payload["diagnostics"] = dict(diagnostics)
    return payload


def _collect_derived_target_candidates(score: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect derived target refs from persisted transform metadata."""
    transforms = score.get("voice_part_transforms")
    if not isinstance(transforms, dict) or not transforms:
        return []
    parts = score.get("parts") or []
    candidates: List[Dict[str, Any]] = []
    seen: set[Tuple[Any, ...]] = set()
    for value in transforms.values():
        if not isinstance(value, dict):
            continue
        appended_ref = value.get("appended_part_ref")
        if not isinstance(appended_ref, dict):
            continue
        if bool(appended_ref.get("hidden_default_lane")):
            continue
        part_index = appended_ref.get("part_index")
        if not isinstance(part_index, int):
            continue
        part_id = str(appended_ref.get("part_id") or "").strip()
        part_name = str(appended_ref.get("part_name") or "").strip()
        if (not part_id or not part_name) and 0 <= part_index < len(parts):
            part = parts[part_index]
            if not part_id:
                part_id = str(part.get("part_id") or "").strip()
            if not part_name:
                part_name = str(part.get("part_name") or "").strip()
        target_voice_part_id = str(value.get("target_voice_part_id") or "").strip()
        source_part_index = value.get("source_part_index")
        source_voice_part_id = str(value.get("source_voice_part_id") or "").strip()
        key = (
            part_index,
            part_id,
            part_name,
            target_voice_part_id,
            source_part_index if isinstance(source_part_index, int) else None,
            source_voice_part_id,
        )
        if key in seen:
            continue
        seen.add(key)
        candidate: Dict[str, Any] = {
            "part_index": part_index,
            "part_id": part_id or None,
            "part_name": part_name or None,
            "target_voice_part_id": target_voice_part_id or None,
        }
        if isinstance(source_part_index, int):
            candidate["source_part_index"] = source_part_index
        if source_voice_part_id:
            candidate["source_voice_part_id"] = source_voice_part_id
        candidates.append(candidate)
    candidates.sort(
        key=lambda c: (
            int(c.get("part_index", -1)),
            str(c.get("target_voice_part_id") or ""),
            str(c.get("part_id") or ""),
        )
    )
    return candidates


def part_needs_split_signal(signal: Dict[str, Any], has_lyric_sources: bool) -> bool:
    """Use the synthesizer's complexity signals for a raw singing part."""
    missing = signal.get("missing_lyric_voice_parts")
    return bool(signal.get("multi_voice_part")) or (
        bool(has_lyric_sources) and isinstance(missing, list) and bool(missing)
    )


def synthesize_preflight_action_required(
    score: Dict[str, Any],
    *,
    part_index: int,
    require_solfege_lyrics: bool = False,
) -> Optional[Dict[str, Any]]:
    """Return action_required when a complex raw part is synthesized without preprocessing."""
    parts = score.get("parts") or []
    diagnostics: Dict[str, Any] = {
        "input_part_index": int(part_index),
        "parts_count": len(parts),
    }
    if part_index < 0 or part_index >= len(parts):
        diagnostics["part_index_in_range"] = False
        return build_preprocessing_required_action(
            part_index=part_index,
            reason="target_part_not_found_for_preflight",
            failed_validation_rules=["input_validation.part_index_out_of_range"],
            diagnostics=diagnostics,
        )
    diagnostics["part_index_in_range"] = True

    part = parts[part_index]
    diagnostics["part_type"] = type(part).__name__
    part_id = str(part.get("part_id") or "").strip()
    part_name = str(part.get("part_name") or "").strip()
    derived_by_marker = part_id.startswith("P_DERIVED_") or "(Derived)" in part_name
    diagnostics["part_id"] = part_id
    diagnostics["part_name"] = part_name
    if require_solfege_lyrics:
        solfege_diagnostics = _selected_part_solfege_diagnostics(part)
        diagnostics["solfege"] = solfege_diagnostics
        if not solfege_diagnostics["is_solfege"]:
            return _action_required(
                "solfege_lyrics_required",
                "The requested solfege verse is not active for this part.",
                code="solfege_lyrics_required",
                part_index=int(part_index),
                reason="selected_verse_is_not_solfege",
                diagnostics=diagnostics,
            )
    diagnostics["derived_by_marker"] = bool(derived_by_marker)
    if derived_by_marker:
        return None

    score_summary = score.get("score_summary") if isinstance(score.get("score_summary"), dict) else {}
    summary_parts = score_summary.get("parts") if isinstance(score_summary, dict) else None
    original_part_count = len(summary_parts) if isinstance(summary_parts, list) and summary_parts else len(parts)
    diagnostics["score_summary_present"] = isinstance(score_summary, dict) and bool(score_summary)
    diagnostics["summary_parts_present"] = isinstance(summary_parts, list)
    diagnostics["summary_parts_count"] = len(summary_parts) if isinstance(summary_parts, list) else 0
    diagnostics["original_part_count"] = int(original_part_count)

    transforms = score.get("voice_part_transforms") if isinstance(score.get("voice_part_transforms"), dict) else {}
    derived_by_transform = False
    diagnostics["voice_part_transforms_present"] = isinstance(transforms, dict)
    diagnostics["voice_part_transforms_count"] = len(transforms) if isinstance(transforms, dict) else 0
    derived_target_candidates = _collect_derived_target_candidates(score)
    diagnostics["derived_target_candidates"] = derived_target_candidates
    suggested_for_input_part = [
        candidate
        for candidate in derived_target_candidates
        if candidate.get("source_part_index") == int(part_index)
    ]
    diagnostics["suggested_derived_targets_for_input_part"] = suggested_for_input_part
    if isinstance(transforms, dict):
        for value in transforms.values():
            if not isinstance(value, dict):
                continue
            appended_ref = value.get("appended_part_ref")
            if not isinstance(appended_ref, dict):
                continue
            appended_part_index = appended_ref.get("part_index")
            appended_part_id = str(appended_ref.get("part_id") or "").strip()
            if (isinstance(appended_part_index, int) and appended_part_index == part_index) or (
                part_id and appended_part_id and appended_part_id == part_id
            ):
                derived_by_transform = True
                break

    derived_by_index_delta = part_index >= original_part_count
    is_derived_target = derived_by_index_delta or derived_by_transform or derived_by_marker
    diagnostics["derived_by_index_delta"] = bool(derived_by_index_delta)
    diagnostics["derived_by_transform_metadata"] = bool(derived_by_transform)
    diagnostics["is_derived_target"] = bool(is_derived_target)
    if is_derived_target:
        return None

    signals = score.get("voice_part_signals") if isinstance(score.get("voice_part_signals"), dict) else {}
    signal_parts = signals.get("parts") if isinstance(signals, dict) else None
    diagnostics["voice_part_signals_present"] = isinstance(signals, dict) and bool(signals)
    diagnostics["signal_parts_present"] = isinstance(signal_parts, list)
    diagnostics["signal_parts_count"] = len(signal_parts) if isinstance(signal_parts, list) else 0
    if not isinstance(signal_parts, list):
        return build_preprocessing_required_action(
            part_index=part_index,
            reason="complexity_signal_unavailable_without_derived_target",
            failed_validation_rules=["complexity_signal.parts_missing"],
            diagnostics=diagnostics,
        )

    signal = None
    for item in signal_parts:
        if not isinstance(item, dict):
            continue
        try:
            signal_index = int(item.get("part_index", -1))
        except (TypeError, ValueError):
            continue
        if signal_index == part_index:
            signal = item
            break
    if not isinstance(signal, dict):
        return build_preprocessing_required_action(
            part_index=part_index,
            reason="complexity_signal_unavailable_without_derived_target",
            failed_validation_rules=["complexity_signal.target_part_signal_missing"],
            diagnostics=diagnostics,
        )
    diagnostics["target_signal_found"] = True
    signal_part_id = str(signal.get("part_id") or "").strip()
    if signal_part_id and part_id and signal_part_id != part_id:
        diagnostics["signal_part_id"] = signal_part_id
        return build_preprocessing_required_action(
            part_index=part_index,
            reason="complexity_signal_inconsistent_with_target",
            failed_validation_rules=["complexity_signal.target_part_id_mismatch"],
            diagnostics=diagnostics,
            message="The selected part could not be checked against the score analysis. Refresh the score and select the part again.",
        )

    missing = signal.get("missing_lyric_voice_parts")
    has_multi_voice = bool(signal.get("multi_voice_part"))
    has_missing_lyric_voice_parts = isinstance(missing, list) and len(missing) > 0
    diagnostics["missing_lyric_voice_parts"] = (
        list(missing) if isinstance(missing, list) else missing
    )
    diagnostics["has_multi_voice_part_signal"] = bool(has_multi_voice)
    diagnostics["has_missing_lyric_voice_parts_signal"] = bool(has_missing_lyric_voice_parts)
    # Missing words call for a split only when the score has words to copy; a
    # single line with no words anywhere gets solfege instead. Older signals lack the field.
    has_lyric_sources = bool(signals.get("has_lyric_sources", True))
    diagnostics["has_lyric_sources_signal"] = has_lyric_sources
    has_missing_lyric_voice_parts = has_missing_lyric_voice_parts and has_lyric_sources
    preprocess_required = part_needs_split_signal(signal, has_lyric_sources)
    preprocessed_score_detected = bool(
        (isinstance(transforms, dict) and len(transforms) > 0)
        or len(parts) > int(original_part_count)
    )
    diagnostics["preprocessed_score_detected"] = preprocessed_score_detected
    diagnostics["preprocess_required"] = bool(preprocess_required)
    if not preprocess_required:
        return None

    failed_rules: List[str] = []
    if has_multi_voice:
        failed_rules.append("complexity_signal.multi_voice_part")
    if has_missing_lyric_voice_parts:
        failed_rules.append("complexity_signal.missing_lyric_voice_parts")
    if not derived_by_index_delta:
        failed_rules.append("derived_detection.index_delta_not_met")
    if not derived_by_transform:
        failed_rules.append("derived_detection.transform_metadata_not_found")
    if preprocessed_score_detected and suggested_for_input_part:
        failed_rules.append("derived_detection.derived_target_not_selected_after_preprocess")

    if has_multi_voice and has_missing_lyric_voice_parts:
        reason = "complex_score_multi_voice_and_missing_lyrics_without_derived_target"
    elif has_multi_voice:
        reason = "complex_score_multi_voice_without_derived_target"
    else:
        reason = "complex_score_missing_lyrics_without_derived_target"
    message = (
        "This part needs to be split into a clean singing line before synthesis. "
        "Prepare the derived part first, then synthesize that derived part."
    )
    if preprocessed_score_detected and suggested_for_input_part:
        reason = "preprocessed_score_without_derived_target_selection"
        message = (
            "A prepared derived part already exists for this score, but synthesis targeted "
            "the original complex part. Retry synthesis using the derived part selection. "
            "Only rebuild the derived part if the user asked for revisions."
        )

    return build_preprocessing_required_action(
        part_index=part_index,
        reason=reason,
        failed_validation_rules=failed_rules,
        diagnostics=diagnostics,
        message=message,
    )


def _selected_part_solfege_diagnostics(part: Dict[str, Any]) -> Dict[str, Any]:
    """Classify the active lyric verse for one target part without sampling."""
    eligible_tokens: List[str] = []
    generated_marker_count = 0
    for note in visible_notes(part.get("notes")):
        if not isinstance(note, dict) or bool(note.get("is_rest")):
            continue
        if bool(note.get("lyric_is_extended")):
            continue
        if str(note.get("tie_type") or "").strip() in {"stop", "continue"}:
            continue
        raw_lyric = note.get("lyric")
        if not isinstance(raw_lyric, str) or raw_lyric.lstrip().startswith("+"):
            continue
        if str(note.get("lyric_name") or "").strip() == GENERATED_LYRIC_NAME:
            generated_marker_count += 1
        token = _normalize_solfege_token(raw_lyric)
        if token:
            eligible_tokens.append(token)

    recognized_count = sum(token in _SOLFEGE_TOKENS for token in eligible_tokens)
    eligible_count = len(eligible_tokens)
    coverage = recognized_count / eligible_count if eligible_count else 0.0
    if generated_marker_count:
        # A generated marker proves provenance only for the lyric events the
        # parser actually selected. It must still cover every eligible onset.
        is_solfege = (
            eligible_count > 0
            and generated_marker_count == eligible_count
            and recognized_count == eligible_count
        )
        lyric_mode = "generated_solfege" if is_solfege else "not_solfege"
    elif eligible_count <= 4:
        lyric_mode = (
            "user_solfege" if eligible_count and recognized_count == eligible_count else "not_solfege"
        )
        is_solfege = lyric_mode == "user_solfege"
    else:
        is_solfege = recognized_count >= 4 and coverage >= 0.8
        lyric_mode = "user_solfege" if is_solfege else "not_solfege"
    return {
        "is_solfege": is_solfege,
        "lyric_mode": lyric_mode,
        "generated_marker_count": generated_marker_count,
        "eligible_token_count": eligible_count,
        "recognized_solfege_token_count": recognized_count,
        "coverage": coverage,
    }


def _normalize_solfege_token(value: str) -> str:
    """Normalize a lyric onset for exact, whole-token solfege matching."""
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    start = 0
    end = len(normalized)
    while start < end and unicodedata.category(normalized[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(normalized[end - 1]).startswith("P"):
        end -= 1
    return normalized[start:end].strip()


def _normalize_voice_part_id(
    *, voice_part_id: Optional[str], voice_id: Optional[str]
) -> Optional[str]:
    if isinstance(voice_part_id, str) and voice_part_id.strip():
        return voice_part_id
    if isinstance(voice_id, str) and voice_id.strip():
        return voice_id
    return None


def _normalize_verse_number(raw_verse_number: Optional[str | int]) -> Optional[str]:
    if raw_verse_number is None:
        return None
    text = str(raw_verse_number).strip()
    return text or None


def _extract_verse_from_lyric(raw_lyric: Any) -> Optional[str]:
    if not isinstance(raw_lyric, str):
        return None
    match = re.match(r"^\s*(\d+)\.", raw_lyric)
    if match:
        return match.group(1)
    return None


def _voice_key(raw: Any) -> str:
    if raw is None:
        return "_default"
    text = str(raw).strip()
    return text if text else "_default"


def _avg_pitch(notes: Sequence[Dict[str, Any]]) -> float:
    pitches = [float(note["pitch_midi"]) for note in notes if note.get("pitch_midi") is not None]
    if not pitches:
        return float("-inf")
    return sum(pitches) / len(pitches)


def _has_lyric(note: Dict[str, Any]) -> bool:
    lyric = note.get("lyric")
    return isinstance(lyric, str) and lyric.strip() != ""


def _lyric_kind(note: Dict[str, Any]) -> str:
    lyric = note.get("lyric")
    if not isinstance(lyric, str):
        return "empty"
    text = lyric.strip()
    if not text:
        return "empty"
    if text.startswith("+") or bool(note.get("lyric_is_extended")):
        return "extension"
    return "word"


def _is_generated_solfege_lyric(note: Dict[str, Any]) -> bool:
    return str(note.get("lyric_name") or "").strip() == GENERATED_LYRIC_NAME


def _part_has_any_lyric(notes: Sequence[Dict[str, Any]]) -> bool:
    return any(_has_lyric(note) for note in notes if _is_countable_sung_note(note))
