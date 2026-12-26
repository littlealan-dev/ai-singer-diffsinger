"""
Score parsing and modification APIs.
"""

import dataclasses
import hashlib
import json
import math
import logging
from xml.etree import ElementTree
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from src.mcp.logging_utils import get_logger, summarize_payload
from src.musicxml.io import read_musicxml_content

logger = get_logger(__name__)

# Try to import RestrictedPython for sandboxing, fall back to unsafe exec
try:
    from RestrictedPython import compile_restricted
    from RestrictedPython.Guards import safe_builtins
    HAS_RESTRICTED_PYTHON = True
except ImportError:
    HAS_RESTRICTED_PYTHON = False
    logger.warning("RestrictedPython not installed. modify_score will use unsafe exec.")

from src.musicxml.parser import (
    RepeatExpansionError,
    build_performance_measure_map,
    parse_musicxml_with_summary,
)
from src.api.voice_parts import analyze_score_voice_parts
from src.musicxml.instrument_programs import build_instrument_program_summary
from src.musicxml.demo_songs import read_demo_song_id
from src.musicxml.hidden_notation import visible_notes, xml_note_is_hidden


def parse_score(
    file_path: Union[str, Path],
    *,
    part_id: Optional[str] = None,
    part_index: Optional[int] = None,
    verse_number: Optional[str | int] = None,
    lyric_selection: Optional[Dict[str, str]] = None,
    expand_repeats: bool = False,
) -> Dict[str, Any]:
    """
    Parse a MusicXML file into a JSON-serializable score dict.
    
    Args:
        file_path: Path to MusicXML file (.xml or .mxl)
        part_id: Specific part ID to extract (deprecated; full score is always parsed)
        part_index: Specific part index to extract (deprecated; full score is always parsed)
        verse_number: Lyric verse number to select (optional)
        expand_repeats: Compatibility option that selects the expanded score as
            the top-level return value. Normal upload and reparse flows leave
            this False so the top-level score remains suitable for notation
            preview; in either case both parse variants are prepared.
        
    Returns:
        Score as a JSON-serializable dict with structure:
        {
            "title": str | None,
            "tempos": [...],
            "parts": [{"part_id": ..., "part_name": ..., "notes": [...]}],
            "score_summary": {...}
        }
    """
    if logger.isEnabledFor(logging.DEBUG):
        # Avoid heavy payload logs unless debug is enabled.
        logger.debug(
            "parse_score input=%s",
            summarize_payload(
                {
                    "file_path": str(file_path),
                    "part_id": part_id,
                    "part_index": part_index,
                    "verse_number": verse_number,
                    "lyric_selection": lyric_selection,
                    "expand_repeats": expand_repeats,
                }
            ),
        )
    original_score = _parse_score_variant(
        file_path,
        part_id=part_id,
        part_index=part_index,
        verse_number=verse_number,
        lyric_selection=lyric_selection,
        expand_repeats=False,
    )
    try:
        expanded_score: Optional[Dict[str, Any]] = _parse_score_variant(
            file_path,
            part_id=part_id,
            part_index=part_index,
            verse_number=verse_number,
            lyric_selection=lyric_selection,
            expand_repeats=True,
        )
    except RepeatExpansionError as exc:
        if expand_repeats:
            raise
        # The written score parsed, so the score stays usable in written
        # order. Only singing it with repeats is unavailable.
        logger.warning(
            "repeat_expansion_unavailable path=%s error_type=%s error=%s",
            file_path,
            type(exc.__cause__ or exc).__name__,
            exc.__cause__ or exc,
        )
        expanded_score = None
        _mark_repeat_expansion_unavailable(original_score)

    # Keep the canonical (notation) score and its linear performance score
    # together. This happens while the upload/reupload is parsed, allowing
    # later duration estimation and synthesis to use the same played order
    # without mutating the score preview or reparsing the source file.
    _attach_variant_durations(original_score, expanded_score)
    _attach_performance_measure_map(original_score, Path(file_path))
    _attach_score_signatures(original_score)
    if expanded_score is None:
        result = original_score
    elif expand_repeats:
        expanded_score["original_score"] = original_score
        result = expanded_score
    else:
        original_score["expanded_score"] = expanded_score
        result = original_score

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("parse_score output=%s", summarize_payload(result))
    return result


def _attach_performance_measure_map(score: Dict[str, Any], source_path: Path) -> None:
    """Expose the played-order-to-notation map used by the OSMD score player."""
    summary = score.get("score_summary")
    if not isinstance(summary, dict):
        return
    try:
        summary["performance_measure_map"] = build_performance_measure_map(source_path)
    except Exception as exc:
        # This visual aid must never make a valid score unavailable for preview
        # or synthesis. Playback still works if an unusual score lacks a map.
        logger.warning("performance_measure_map_failed path=%s error=%s", source_path, exc)


def _attach_score_signatures(score: Dict[str, Any]) -> None:
    """Expose the signatures that tell when derived audio no longer matches the score.

    ``timing_signature`` covers what every part shares: the played-order
    measure map, so tempo, measure lengths and repeat structure. A part's
    ``take_signature`` adds its own musical content, so a take records exactly
    what it was sung from. Selecting another lyric line or adding a solfege
    line changes neither.
    """
    summary = score.get("score_summary")
    if not isinstance(summary, dict):
        return
    timing = _signature_of(summary.get("performance_measure_map") or {})
    summary["timing_signature"] = timing
    for part in summary.get("parts") or []:
        if isinstance(part, dict) and part.get("part_signature"):
            part["take_signature"] = _signature_of([timing, part["part_signature"]])


def _signature_of(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _mark_repeat_expansion_unavailable(score: Dict[str, Any]) -> None:
    """Record that this score has no played order, for synthesis and the UI.

    The score itself carries the flag because uploads store the summary apart
    from the score that synthesis receives.
    """
    score["repeat_expansion_available"] = False
    summary = score.get("score_summary")
    if isinstance(summary, dict):
        summary["repeat_expansion_available"] = False


def _attach_variant_durations(
    original_score: Dict[str, Any], expanded_score: Optional[Dict[str, Any]]
) -> None:
    """Expose both cached playback durations from each parsed score variant."""
    original_summary = original_score.get("score_summary")
    if expanded_score is None:
        if isinstance(original_summary, dict):
            original_duration = score_duration_seconds(original_score)
            if original_duration > 0:
                original_summary["duration_seconds"] = original_duration
        return
    expanded_summary = expanded_score.get("score_summary")
    if not isinstance(original_summary, dict) or not isinstance(expanded_summary, dict):
        return
    original_duration = score_duration_seconds(original_score)
    expanded_duration = score_duration_seconds(expanded_score)
    if original_duration > 0:
        original_summary["duration_seconds"] = original_duration
    if expanded_duration > 0:
        expanded_summary["duration_seconds"] = expanded_duration
        original_summary["expanded_duration_seconds"] = expanded_duration
    if original_duration > 0:
        expanded_summary["original_duration_seconds"] = original_duration


def score_duration_seconds(score: Dict[str, Any]) -> float:
    """Return a duration from parsed notes and tempo marks.

    Music21's ``secondsMap`` is based on written offsets and therefore cannot
    reliably describe a score whose repeat/navigation structure has been
    expanded into a new played order. The parsed note offsets are canonical for
    both representations.
    """
    max_beats = 0.0
    for part in score.get("parts", []):
        if not isinstance(part, dict):
            continue
        for note in visible_notes(part.get("notes")):
            if not isinstance(note, dict):
                continue
            offset = note.get("offset_beats")
            duration = note.get("duration_beats")
            if isinstance(offset, (int, float)) and isinstance(duration, (int, float)):
                max_beats = max(max_beats, float(offset) + float(duration))
    if max_beats <= 0:
        return 0.0

    tempo_events: List[tuple[float, float]] = []
    for tempo in score.get("tempos", []):
        if not isinstance(tempo, dict):
            continue
        offset = tempo.get("offset_beats")
        bpm = tempo.get("bpm")
        if isinstance(offset, (int, float)) and isinstance(bpm, (int, float)) and bpm > 0:
            tempo_events.append((max(0.0, float(offset)), float(bpm)))
    tempo_events.sort()

    total_seconds = 0.0
    current_beat = 0.0
    current_bpm = 120.0
    for tempo_offset, tempo_bpm in tempo_events:
        if tempo_offset > current_beat:
            end_beat = min(tempo_offset, max_beats)
            total_seconds += (end_beat - current_beat) * (60.0 / current_bpm)
            current_beat = end_beat
        current_bpm = tempo_bpm
        if current_beat >= max_beats:
            break
    if current_beat < max_beats:
        total_seconds += (max_beats - current_beat) * (60.0 / current_bpm)
    return total_seconds


def _parse_score_variant(
    file_path: Union[str, Path],
    *,
    part_id: Optional[str],
    part_index: Optional[int],
    verse_number: Optional[str | int],
    lyric_selection: Optional[Dict[str, str]],
    expand_repeats: bool,
) -> Dict[str, Any]:
    """Parse one immutable score representation without attaching variants."""
    # Delegate parsing to the MusicXML adapter, keeping rests for alignment.
    score_data, score_summary = parse_musicxml_with_summary(
        file_path,
        part_id=None,
        part_index=None,
        verse_number=verse_number,
        lyric_selection=lyric_selection,
        lyrics_only=False,
        keep_rests=True,
        expand_repeats=expand_repeats,
    )
    
    selected_verse_number = (
        lyric_selection.get("number")
        if isinstance(lyric_selection, dict)
        and isinstance(lyric_selection.get("number"), str)
        else _resolve_selected_verse_number(
            requested_verse_number=verse_number,
            score_summary=score_summary,
        )
    )

    # Convert dataclass to dict for JSON serialization.
    score_dict = dataclasses.asdict(score_data)
    _strip_empty_lyric_fields(score_dict)
    
    # Add structure placeholder (to be populated when parser supports it).
    score_dict["structure"] = {
        "repeats": [],
        "endings": [],
        "jumps": [],
    }
    score_dict["score_summary"] = score_summary
    score_dict["selected_verse_number"] = selected_verse_number
    score_dict["selected_lyric_selection"] = lyric_selection
    score_dict["source_musicxml_path"] = str(Path(file_path).resolve())
    if part_id is not None or part_index is not None:
        score_dict["requested_part_id"] = part_id
        score_dict["requested_part_index"] = part_index
    if isinstance(score_summary, dict):
        score_summary["selected_verse_number"] = selected_verse_number
        score_summary["instrument_program_resolution"] = build_instrument_program_summary(
            Path(file_path),
            score_summary.get("parts") if isinstance(score_summary.get("parts"), list) else [],
        )
        demo_song = read_demo_song_id(Path(file_path))
        if demo_song is not None:
            score_summary["demo_song"] = demo_song
    score_dict["voice_part_signals"] = analyze_score_voice_parts(
        score_dict,
        verse_number=selected_verse_number,
    )
    score_dict["voice_part_signals"]["measure_staff_voice_map"] = _build_measure_staff_voice_map(
        Path(file_path)
    )
    score_dict["voice_part_signals"]["measure_chord_density"] = _build_measure_chord_density(
        Path(file_path)
    )
    score_dict["voice_part_signals"]["measure_annotations"] = _build_measure_annotations(
        Path(file_path)
    )
    
    return score_dict


def expanded_score_for_synthesis(score: Dict[str, Any]) -> Dict[str, Any]:
    """Return the precomputed linear performance score when available.

    Upload/reupload parsing stores the expanded score alongside the canonical
    notation score. Scores created by older callers may not have that variant,
    so they remain usable as-is rather than unexpectedly reparsing their source.
    A score whose repeats could not be expanded is never sung in written order
    in place of the requested repeats.
    """
    if score.get("repeat_expansion_available") is False:
        raise RepeatExpansionError(
            "This score's repeat marks can't be followed, so it can only be "
            "sung in written order. Turn off With Repeats and try again."
        )
    expanded_score = score.get("expanded_score")
    return expanded_score if isinstance(expanded_score, dict) else score


def _strip_empty_lyric_fields(score_dict: Dict[str, Any]) -> None:
    """Keep the rare lyric fields without adding null fields to normal notes."""
    for part in score_dict.get("parts") or []:
        if not isinstance(part, dict):
            continue
        for note in part.get("notes") or []:
            if not isinstance(note, dict):
                continue
            for field in ("lyric_name", "lyric_syllables"):
                if note.get(field) is None:
                    note.pop(field, None)


def _resolve_selected_verse_number(
    *, requested_verse_number: Optional[str | int], score_summary: Optional[Dict[str, Any]]
) -> Optional[str]:
    """Resolve deterministic selected verse number for parse output."""
    if requested_verse_number is not None:
        requested = str(requested_verse_number).strip()
        if requested:
            return requested
    if isinstance(score_summary, dict):
        available_verses = score_summary.get("available_verses")
        if isinstance(available_verses, list):
            for candidate in available_verses:
                text = str(candidate).strip()
                if text:
                    return text
    return None


def _read_musicxml_content(path: Path) -> str:
    """Read MusicXML content from .xml or .mxl files."""
    return read_musicxml_content(path)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _build_measure_staff_voice_map(path: Path) -> List[Dict[str, Any]]:
    """Build per-measure staff/voice presence and lyric attachment map."""
    content = _read_musicxml_content(path)
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"Invalid MusicXML: {exc}") from exc

    part_name_by_id: Dict[str, Optional[str]] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) != "score-part":
            continue
        part_id = elem.attrib.get("id")
        if not part_id:
            continue
        part_name = None
        for child in elem:
            if _local_tag(child.tag) == "part-name":
                part_name = (child.text or "").strip() or None
                break
        part_name_by_id[part_id] = part_name

    def _sv_sort_key(staff: str, voice: str) -> tuple:
        def _num_or_str(value: str) -> Union[int, str]:
            return int(value) if value.isdigit() else value
        return (_num_or_str(staff), _num_or_str(voice))

    def _sv_list(values: set[tuple[str, str]]) -> List[Dict[str, str]]:
        return [
            {"staff": staff, "voice": voice}
            for staff, voice in sorted(values, key=lambda sv: _sv_sort_key(sv[0], sv[1]))
        ]

    def _note_has_lyric(note_elem: ElementTree.Element) -> bool:
        for child in note_elem:
            if _local_tag(child.tag) != "lyric":
                continue
            for lyric_child in child.iter():
                tag = _local_tag(lyric_child.tag)
                if tag == "text" and (lyric_child.text or "").strip():
                    return True
                if tag in {"syllabic", "extend", "elision", "humming", "laughing"}:
                    return True
        return False

    parts: List[Dict[str, Any]] = []
    for part in root.iter():
        if _local_tag(part.tag) != "part":
            continue
        part_id = part.attrib.get("id")
        measures: List[Dict[str, Any]] = []
        measure_index = 0
        for measure in part:
            if _local_tag(measure.tag) != "measure":
                continue
            measure_index += 1
            measure_number = measure.attrib.get("number") or str(measure_index)
            all_svs: set[tuple[str, str]] = set()
            lyric_svs: set[tuple[str, str]] = set()
            for note in measure:
                if _local_tag(note.tag) != "note":
                    continue
                is_rest = any(_local_tag(child.tag) == "rest" for child in note)
                if is_rest or xml_note_is_hidden(note):
                    continue
                voice = "1"
                staff = "1"
                for child in note:
                    tag = _local_tag(child.tag)
                    if tag == "voice" and child.text:
                        voice = child.text.strip() or voice
                    elif tag == "staff" and child.text:
                        staff = child.text.strip() or staff
                all_svs.add((staff, voice))
                if _note_has_lyric(note):
                    lyric_svs.add((staff, voice))
            measures.append(
                {
                    "measure_number": measure_number,
                    "all_svs": _sv_list(all_svs),
                    "lyric_svs": _sv_list(lyric_svs),
                }
            )
        parts.append(
            {
                "part_id": part_id,
                "part_name": part_name_by_id.get(part_id),
                "measures": measures,
            }
        )
    return parts


def _build_measure_annotations(path: Path) -> List[Dict[str, Any]]:
    """Extract measure-level direction words (annotations) per part.

    Returns both legacy `directions: [str, ...]` and structured entries:
    `direction_entries: [{text, staff, voice, placement, offset_divisions}, ...]`.
    """
    content = _read_musicxml_content(path)
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"Invalid MusicXML: {exc}") from exc

    part_name_by_id: Dict[str, Optional[str]] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) != "score-part":
            continue
        part_id = elem.attrib.get("id")
        if not part_id:
            continue
        part_name = None
        for child in elem:
            if _local_tag(child.tag) == "part-name":
                part_name = (child.text or "").strip() or None
                break
        part_name_by_id[part_id] = part_name

    parts: List[Dict[str, Any]] = []
    for part in root.iter():
        if _local_tag(part.tag) != "part":
            continue
        part_id = part.attrib.get("id")
        measures: List[Dict[str, Any]] = []
        measure_index = 0
        for measure in part:
            if _local_tag(measure.tag) != "measure":
                continue
            measure_index += 1
            measure_number = measure.attrib.get("number") or str(measure_index)
            directions: List[str] = []
            direction_entries: List[Dict[str, Any]] = []
            for child in measure:
                if _local_tag(child.tag) != "direction":
                    continue
                placement = (child.attrib.get("placement") or "").strip() or None
                direction_staff = None
                direction_voice = None
                direction_offset = None
                for direct_child in child:
                    direct_tag = _local_tag(direct_child.tag)
                    if direct_tag == "staff":
                        value = (direct_child.text or "").strip()
                        direction_staff = value or None
                    elif direct_tag == "voice":
                        value = (direct_child.text or "").strip()
                        direction_voice = value or None
                    elif direct_tag == "offset":
                        value = (direct_child.text or "").strip()
                        if value:
                            direction_offset = value
                for direction_type in child:
                    if _local_tag(direction_type.tag) != "direction-type":
                        continue
                    for direction_child in direction_type:
                        if _local_tag(direction_child.tag) != "words":
                            continue
                        text = (direction_child.text or "").strip()
                        if text:
                            directions.append(text)
                            direction_entries.append(
                                {
                                    "text": text,
                                    "staff": direction_staff,
                                    "voice": direction_voice,
                                    "placement": placement,
                                    "offset_divisions": direction_offset,
                                }
                            )
            if directions:
                measures.append(
                    {
                        "measure_number": measure_number,
                        "directions": directions,
                        "direction_entries": direction_entries,
                    }
                )
        parts.append(
            {
                "part_id": part_id,
                "part_name": part_name_by_id.get(part_id),
                "measures": measures,
            }
        )
    return parts


def _build_measure_chord_density(path: Path) -> List[Dict[str, Any]]:
    """Build per-measure maximum simultaneous note counts per part."""
    content = _read_musicxml_content(path)
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"Invalid MusicXML: {exc}") from exc

    part_name_by_id: Dict[str, Optional[str]] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) != "score-part":
            continue
        part_id = elem.attrib.get("id")
        if not part_id:
            continue
        part_name = None
        for child in elem:
            if _local_tag(child.tag) == "part-name":
                part_name = (child.text or "").strip() or None
                break
        part_name_by_id[part_id] = part_name

    parts: List[Dict[str, Any]] = []
    for part in root.iter():
        if _local_tag(part.tag) != "part":
            continue
        part_id = part.attrib.get("id")
        measures: List[Dict[str, Any]] = []
        measure_index = 0
        current_divisions = 1
        absolute_divisions = 0.0
        for measure in part:
            if _local_tag(measure.tag) != "measure":
                continue
            measure_index += 1
            measure_number = measure.attrib.get("number") or str(measure_index)
            measure_start = absolute_divisions
            offset_in_measure = 0.0
            last_note_start = 0.0
            max_simultaneous_notes = 0
            note_counts_by_start: Dict[float, int] = {}
            for child in measure:
                tag = _local_tag(child.tag)
                if tag == "attributes":
                    for attr_child in child:
                        if _local_tag(attr_child.tag) == "divisions":
                            value = (attr_child.text or "").strip()
                            if value:
                                try:
                                    current_divisions = max(1, int(value))
                                except ValueError:
                                    current_divisions = current_divisions or 1
                    continue
                if tag == "backup":
                    duration = 0.0
                    for backup_child in child:
                        if _local_tag(backup_child.tag) == "duration":
                            value = (backup_child.text or "").strip()
                            if value:
                                duration = float(value)
                                break
                    offset_in_measure = max(0.0, offset_in_measure - duration / current_divisions)
                    continue
                if tag == "forward":
                    duration = 0.0
                    for forward_child in child:
                        if _local_tag(forward_child.tag) == "duration":
                            value = (forward_child.text or "").strip()
                            if value:
                                duration = float(value)
                                break
                    offset_in_measure += duration / current_divisions
                    continue
                if tag != "note":
                    continue
                is_chord = False
                is_rest = False
                is_grace = False
                duration = 0.0
                for note_child in child:
                    note_tag = _local_tag(note_child.tag)
                    if note_tag == "chord":
                        is_chord = True
                    elif note_tag == "rest":
                        is_rest = True
                    elif note_tag == "grace":
                        is_grace = True
                    elif note_tag == "duration":
                        value = (note_child.text or "").strip()
                        if value:
                            duration = float(value)
                note_start = last_note_start if is_chord else offset_in_measure
                # Grace and non-positive-duration notes should not trigger false
                # simultaneity/chord density signals.
                if (
                    not is_rest and not is_grace and duration > 0.0
                    and not xml_note_is_hidden(child)
                ):
                    absolute_start = round(measure_start + note_start, 6)
                    note_counts_by_start[absolute_start] = note_counts_by_start.get(absolute_start, 0) + 1
                    if note_counts_by_start[absolute_start] > max_simultaneous_notes:
                        max_simultaneous_notes = note_counts_by_start[absolute_start]
                if not is_chord:
                    last_note_start = note_start
                    offset_in_measure += duration / current_divisions
            absolute_divisions = measure_start + offset_in_measure
            measures.append(
                {
                    "measure_number": measure_number,
                    "max_simultaneous_notes": max_simultaneous_notes,
                }
            )
        parts.append(
            {
                "part_id": part_id,
                "part_name": part_name_by_id.get(part_id),
                "measures": measures,
            }
        )
    return parts


# Safe builtins for modify_score
SAFE_BUILTINS = {
    "len": len,
    "range": range,
    "enumerate": enumerate,
    "min": min,
    "max": max,
    "round": round,
    "abs": abs,
    "sorted": sorted,
    "list": list,
    "dict": dict,
    "tuple": tuple,
    "set": set,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "True": True,
    "False": False,
    "None": None,
    "sum": sum,
    "zip": zip,
    "map": map,
    "filter": filter,
    "any": any,
    "all": all,
}


def _default_getattr(obj, name):
    """Default getattr guard - allows attribute access."""
    return getattr(obj, name)


def _default_getitem(obj, key):
    """Default getitem guard - allows indexing/subscripting."""
    return obj[key]


def _default_getiter(obj):
    """Default getiter guard - allows iteration."""
    return iter(obj)


# Create the full restricted namespace with guards
def _create_restricted_namespace(score):
    """Create namespace with RestrictedPython guards."""
    import math
    namespace = {
        "__builtins__": SAFE_BUILTINS,
        "score": score,
        "math": math,
        # RestrictedPython guards for iteration and item access
        "_getattr_": _default_getattr,
        "_getitem_": _default_getitem,
        "_getiter_": _default_getiter,
        "_iter_unpack_sequence_": lambda *args: args,
        "_write_": lambda x: x,  # Allow writing to objects.
    }
    return namespace



def modify_score(score: Dict[str, Any], code: str) -> Dict[str, Any]:
    """
    Execute Python code to modify the score JSON.
    
    The code runs in a sandboxed environment with access to:
    - `score`: The score dict (mutable)
    - `math`: Python math module
    - Basic builtins: len, range, enumerate, min, max, round, sorted, etc.
    
    The code does NOT have access to:
    - File I/O, network, imports, subprocess
    
    Args:
        score: Score JSON dict (will be modified in place)
        code: Python code string
        
    Returns:
        Modified score dict
        
    Raises:
        SyntaxError: If code has syntax errors
        Exception: If code raises an exception during execution
        
    Example:
        modify_score(score, '''
        for part in score['parts']:
            for note in part['notes']:
                if note['pitch_midi']:
                    note['pitch_midi'] += 12
        ''')
    """
    if logger.isEnabledFor(logging.DEBUG):
        # Log inputs sparsely to avoid leaking large scores or code.
        logger.debug(
            "modify_score input=%s",
            summarize_payload({"score": score, "code": code}),
        )
    if HAS_RESTRICTED_PYTHON:
        # Use restricted execution with explicit guards.
        try:
            byte_code = compile_restricted(code, "<modify_score>", "exec")
        except SyntaxError as e:
            raise SyntaxError(f"Invalid code: {e}")
        
        if byte_code is None:
            raise SyntaxError("Code compilation failed")
        
        namespace = _create_restricted_namespace(score)
        exec(byte_code, namespace)
    else:
        # Fallback: unrestricted execution (not recommended for production).
        namespace = {
            "__builtins__": SAFE_BUILTINS,
            "score": score,
            "math": math,
        }
        exec(code, namespace)
    
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("modify_score output=%s", summarize_payload(score))
    return score
