from __future__ import annotations

"""MusicXML parsing utilities for extracting notes, tempos, and lyrics."""

from bisect import bisect_left
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence
from xml.etree import ElementTree

from music21 import chord, harmony, note, stream

from src.musicxml.hidden_notation import xml_note_is_hidden
from src.musicxml.lyric_syllables import joined_syllabic
from src.musicxml.io import read_musicxml_content
from src.musicxml.score_info import printed_title_from_musicxml
from src.musicxml.part_reference import (
    load_musicxml_score,
    map_parser_part_indices_to_raw_part_ids,
)
from src.musicxml.solfege import GENERATED_LYRIC_NAME, GENERATED_LYRIC_NUMBER
from src.musicxml.tempo_map import score_tempo_events


class RepeatExpansionError(ValueError):
    """Raised when a score's repeat/navigation marks give no played order.

    music21 refuses to expand repeats it judges badly formed, e.g. two endings
    both numbered 1, an ending with no number, or a forward repeat with no
    backward repeat after it. The written score is still valid.
    """


@dataclass(frozen=True)
class TempoEvent:
    """Tempo change event in beat space."""
    offset_beats: float
    bpm: float


@dataclass(frozen=True)
class NoteEvent:
    """Note or rest event extracted from a MusicXML score."""
    offset_beats: float
    duration_beats: float
    pitch_midi: Optional[float]
    pitch_hz: Optional[float]
    pitch_step: Optional[str]
    pitch_alter: Optional[int]
    pitch_octave: Optional[int]
    lyric: Optional[str]
    syllabic: Optional[str]
    lyric_is_extended: bool
    lyric_name: Optional[str]
    is_rest: bool
    tie_type: Optional[str]
    dot_count: int
    voice: Optional[str]
    staff: Optional[str]
    chord_group_id: Optional[str]
    lyric_line_index: Optional[str]
    measure_number: Optional[int]
    # print-object="no": kept in the score, ignored by every reader
    # (src/musicxml/hidden_notation.py).
    is_hidden: bool = False
    # Set only when several syllables of one word share this note
    # (src/musicxml/lyric_syllables.py).
    lyric_syllables: Optional[List[List[str]]] = None


@dataclass(frozen=True)
class PartData:
    """Parsed part with its metadata and note events."""
    part_id: str
    raw_part_id: Optional[str]
    part_name: Optional[str]
    notes: Sequence[NoteEvent]
    measure_numbers: Sequence[int] = ()  # of every bar in the file, in order, also bars without notes


@dataclass(frozen=True)
class ScoreData:
    """Parsed score representation with tempos and parts."""
    title: Optional[str]
    tempos: Sequence[TempoEvent]
    parts: Sequence[PartData]


def parse_musicxml(
    path: str | Path,
    *,
    part_id: Optional[str] = None,
    part_index: Optional[int] = None,
    verse_number: Optional[str | int] = None,
    lyric_selection: Optional[Dict[str, str]] = None,
    lyrics_only: bool = True,
    keep_rests: bool = False,
    expand_repeats: bool = False,
) -> ScoreData:
    """Parse MusicXML (.xml or .mxl) into a lightweight score structure.

    If no part is specified, all parts are parsed.
    verse_number: when provided, select lyrics for the matching verse number.
    lyrics_only: when True, parts with lyrics drop notes without lyric tokens unless
    the lyric is marked as extended.
    keep_rests: when True, rest events are included alongside notes.
    expand_repeats: when True, derive a linear performance score by expanding
        repeat and navigation notation without changing the source MusicXML.
    """
    source_path = Path(path)
    score = load_musicxml_score(source_path)
    raw_lyric_selections, raw_single_voices = _raw_score_metadata(source_path)
    selected_raw_part_ids = _validate_lyric_selection(
        raw_lyric_selections, lyric_selection
    )
    raw_part_ids_by_index = map_parser_part_indices_to_raw_part_ids(
        source_path, score=score
    )
    selected_part_indices = {
        index
        for index, raw_part_id in raw_part_ids_by_index.items()
        if selected_raw_part_ids is not None and raw_part_id in selected_raw_part_ids
    }
    written_score = score
    if expand_repeats:
        score = _expand_repeat_navigation(score, source_path)
    score_data = _parse_score(
        score,
        part_id=part_id,
        part_index=part_index,
        verse_number=verse_number,
        lyric_selection=lyric_selection,
        lyric_selection_part_indices=selected_part_indices if lyric_selection is not None else None,
        lyrics_only=lyrics_only,
        keep_rests=keep_rests,
        raw_single_voices=raw_single_voices,
        written_score=written_score,
        raw_part_ids_by_index=raw_part_ids_by_index,
    )
    return _with_printed_title(score_data, source_path)


def _with_printed_title(score_data: ScoreData, source_path: Path) -> ScoreData:
    """Title the score as its page does; music21's title is the hidden <work-title>."""
    title = printed_title_from_musicxml(source_path)
    return replace(score_data, title=title) if title else score_data


def parse_musicxml_with_summary(
    path: str | Path,
    *,
    part_id: Optional[str] = None,
    part_index: Optional[int] = None,
    verse_number: Optional[str | int] = None,
    lyric_selection: Optional[Dict[str, str]] = None,
    lyrics_only: bool = True,
    keep_rests: bool = False,
    expand_repeats: bool = False,
) -> tuple[ScoreData, Dict[str, Any]]:
    """Parse MusicXML and return both score data and a summary dict."""
    source_path = Path(path)
    score = load_musicxml_score(source_path)
    raw_lyric_selections, raw_single_voices = _raw_score_metadata(source_path)
    raw_part_ids_by_index = map_parser_part_indices_to_raw_part_ids(
        source_path, score=score
    )
    summary = _summarize_score(
        score,
        raw_lyric_selections=raw_lyric_selections,
        raw_part_ids_by_index=raw_part_ids_by_index,
    )
    printed_title = printed_title_from_musicxml(source_path)
    if printed_title:
        summary["title"] = printed_title
    selected_raw_part_ids = _validate_lyric_selection(
        raw_lyric_selections, lyric_selection
    )
    selected_part_indices = {
        index
        for index, raw_part_id in raw_part_ids_by_index.items()
        if selected_raw_part_ids is not None and raw_part_id in selected_raw_part_ids
    }
    written_score = score
    normalized_verse = _normalize_verse_number(verse_number)
    if normalized_verse is None:
        available_verses = summary.get("available_verses") if isinstance(summary, dict) else None
        if available_verses:
            normalized_verse = str(available_verses[0])
    if expand_repeats:
        score = _expand_repeat_navigation(score, source_path)
    score_data = _parse_score(
        score,
        part_id=part_id,
        part_index=part_index,
        verse_number=normalized_verse,
        lyric_selection=lyric_selection,
        lyric_selection_part_indices=selected_part_indices if lyric_selection is not None else None,
        lyrics_only=lyrics_only,
        keep_rests=keep_rests,
        raw_single_voices=raw_single_voices,
        written_score=written_score,
        raw_part_ids_by_index=raw_part_ids_by_index,
    )
    if printed_title:
        score_data = replace(score_data, title=printed_title)
    return score_data, summary


def _expand_repeat_navigation(score: stream.Score, source_path: Path) -> stream.Score:
    """Return a linear performance score without mutating display notation."""
    try:
        expanded = score.expandRepeats()
    except Exception as exc:
        raise RepeatExpansionError(
            "Could not expand repeat/navigation notation for synthesis: "
            f"{source_path.name}."
        ) from exc
    if not isinstance(expanded, stream.Score):
        raise RepeatExpansionError(
            "Could not expand repeat/navigation notation for synthesis: "
            f"{source_path.name}."
        )
    return expanded


def build_performance_measure_map(path: str | Path) -> Dict[str, List[Dict[str, Any]]]:
    """Return written and played-order measure timing mapped to source notation.

    ``music21.expandRepeats()`` creates linear copies of measures.  Its copied
    measures retain a derivation origin, which lets the score player point a
    repeated or navigated pass back to the one measure drawn by OSMD.
    When repeats cannot be expanded, ``expanded`` is empty.
    """
    source_path = Path(path)
    written_score = load_musicxml_score(source_path)
    written = _build_measure_timing_entries(written_score, written_score)
    try:
        expanded_score = _expand_repeat_navigation(written_score, source_path)
    except RepeatExpansionError:
        # No played order exists; the score is sung and shown in written order only.
        return {"written": written, "expanded": []}
    return {
        "written": written,
        "expanded": _build_measure_timing_entries(expanded_score, written_score),
    }


def _build_measure_timing_entries(
    performance_score: stream.Score,
    source_score: stream.Score,
) -> List[Dict[str, Any]]:
    """Build one linear timing entry per measure from the canonical score part.

    The OSMD cursor currently advances through the canonical (first) part's
    measures, so retain that source for its written-measure index.  Crucially,
    use music21's existing measure-level seconds map rather than rebuilding a
    clock from ``barDuration``.  A pickup can be written in 4/4 while containing
    only two beats; ``barDuration`` is still four, whereas the seconds map
    reports the two beats that playback actually consumes.
    """
    if not source_score.parts or not performance_score.parts:
        return []

    source_measures = list(source_score.parts[0].getElementsByClass(stream.Measure))
    performance_measures = list(
        performance_score.parts[0].getElementsByClass(stream.Measure)
    )
    if not source_measures or not performance_measures:
        return []

    source_indices = {id(measure): index for index, measure in enumerate(source_measures)}
    source_fallback_indices = {
        (measure.number, measure.numberSuffix): index
        for index, measure in enumerate(source_measures)
    }
    seconds_by_measure_id = _measure_seconds_by_id(performance_score.parts[0])
    passed_counts: Dict[int, int] = {}
    entries: List[Dict[str, Any]] = []

    for played_index, measure in enumerate(performance_measures):
        origin = getattr(getattr(measure, "derivation", None), "origin", None)
        source_measure = origin if isinstance(origin, stream.Measure) else measure
        source_index = source_indices.get(id(source_measure))
        if source_index is None:
            source_index = source_fallback_indices.get(
                (source_measure.number, source_measure.numberSuffix)
            )
        if source_index is None:
            # A malformed expansion should not prevent score upload. The UI can
            # still highlight the closest written measure when provenance is
            # unavailable.
            source_index = min(played_index, len(source_measures) - 1)

        seconds = seconds_by_measure_id.get(id(measure))
        if seconds is None:
            # A missing measure entry is unusual, but do not make a valid score
            # unavailable solely because its visual playback map is incomplete.
            # The next known entry still gives us a monotonic cursor position.
            start_seconds = entries[-1]["end_seconds"] if entries else 0.0
            end_seconds = start_seconds
        else:
            start_seconds, end_seconds = seconds
        pass_index = passed_counts.get(source_index, 0)
        passed_counts[source_index] = pass_index + 1
        entries.append(
            {
                "played_measure_index": played_index,
                "source_measure_index": source_index,
                "source_measure_number": str(source_measures[source_index].number),
                "pass_index": pass_index,
                "start_seconds": start_seconds,
                "end_seconds": end_seconds,
            }
        )
    return entries


def _measure_seconds_by_id(part: stream.Part) -> Dict[int, tuple[float, float]]:
    """Return start/end seconds for measures already timed by music21.

    ``Part.secondsMap`` is music21's authoritative timing result and contains
    entries for measures as well as their child events.  We retain only measure
    rows, so constructing the player map does not add its own note-event walk.
    """
    result: Dict[int, tuple[float, float]] = {}
    for entry in part.secondsMap:
        measure = entry.get("element")
        if not isinstance(measure, stream.Measure):
            continue
        try:
            start_seconds = max(0.0, float(entry["offsetSeconds"]))
            duration_seconds = max(0.0, float(entry["durationSeconds"]))
        except (KeyError, TypeError, ValueError):
            continue
        result[id(measure)] = (start_seconds, start_seconds + duration_seconds)
    return result


def _parse_score(
    score: stream.Score,
    *,
    part_id: Optional[str],
    part_index: Optional[int],
    verse_number: Optional[str | int],
    lyrics_only: bool,
    keep_rests: bool,
    raw_single_voices: Dict[tuple[str, int, str], str],
    written_score: stream.Score,
    raw_part_ids_by_index: Optional[Dict[int, str]] = None,
    lyric_selection: Optional[Dict[str, str]] = None,
    lyric_selection_part_indices: Optional[set[int]] = None,
) -> ScoreData:
    """Transform a music21 score into the internal ScoreData structure."""
    # Select the part(s) to parse based on user inputs and lyric availability.
    selected_parts = _select_parts(
        score,
        part_id=part_id,
        part_index=part_index,
        verse_number=verse_number,
    )
    normalized_verse = _normalize_verse_number(verse_number)
    tempos = _extract_tempos(score)
    parts: List[PartData] = []
    original_part_indices = {id(part): index for index, part in enumerate(score.parts)}
    for part in selected_parts:
        part_id_value = str(part.id) if part.id is not None else ""
        orig_index = original_part_indices[id(part)]
        raw_part_id_value = (
            raw_part_ids_by_index.get(orig_index)
            if raw_part_ids_by_index is not None
            else part_id_value
        )
        part_events = _collect_part_events(
            part,
            verse_number=normalized_verse,
            lyric_selection=(
                lyric_selection
                if lyric_selection_part_indices is not None
                and orig_index in lyric_selection_part_indices
                else None
            ),
            lyrics_only=lyrics_only,
            keep_rests=keep_rests,
            raw_part_id=raw_part_id_value,
            raw_single_voices=raw_single_voices,
            written_part=written_score.parts[orig_index],
        )
        parts.append(
            PartData(
                part_id=part_id_value,
                raw_part_id=raw_part_id_value,
                part_name=part.partName,
                notes=part_events,
                measure_numbers=[measure.number for measure in part.getElementsByClass(stream.Measure)],
            )
        )
    title = score.metadata.title if score.metadata else None
    return ScoreData(title=title, tempos=tempos, parts=parts)


def _select_parts(
    score: stream.Score,
    *,
    part_id: Optional[str],
    part_index: Optional[int],
    verse_number: Optional[str | int],
) -> Sequence[stream.Part]:
    """Select parts by ID/index or return all parts by default."""
    if part_id is not None and part_index is not None:
        raise ValueError("Provide part_id or part_index, not both.")
    parts = list(score.parts)
    if part_id is not None:
        for part in parts:
            if part.id == part_id:
                return [part]
        raise ValueError(f"part_id not found: {part_id}")
    if part_index is not None:
        if part_index < 0 or part_index >= len(parts):
            raise IndexError(f"part_index out of range: {part_index}")
        return [parts[part_index]]
    return parts


def _select_top_part(parts: Sequence[stream.Part]) -> stream.Part:
    """Pick the part with the highest average pitch as a fallback."""
    best_part = parts[0]
    best_pitch = _part_average_midi(best_part)
    for part in parts[1:]:
        avg_pitch = _part_average_midi(part)
        if avg_pitch > best_pitch:
            best_part = part
            best_pitch = avg_pitch
    return best_part


def _part_average_midi(part: stream.Part) -> float:
    """Compute an average MIDI pitch for a part."""
    midis = []
    for element in part.recurse().notes:
        printed = [pitch for pitch in _visible_pitches(element) if pitch is not None]
        if printed:
            midis.append(float(max(printed, key=lambda p: p.midi).midi))
    if not midis:
        return float("-inf")
    return sum(midis) / len(midis)


def _part_has_lyrics(part: stream.Part, *, verse_number: Optional[str | int]) -> bool:
    """Return True when a part contains any lyric-bearing notes."""
    for element in part.recurse().notes:
        if element.isRest or _is_hidden_element(element):
            continue
        lyric_text, *_ = _extract_lyric_text(
            element, verse_number=verse_number
        )
        if lyric_text:
            return True
    return False


def _summarize_score(
    score: stream.Score,
    *,
    raw_lyric_selections: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    raw_part_ids_by_index: Optional[Dict[int, str]] = None,
) -> Dict[str, Any]:
    """Summarize metadata, parts, and lyric verses for a score."""
    metadata = score.metadata
    summary: Dict[str, Any] = {
        "title": metadata.title if metadata else None,
        "composer": metadata.composer if metadata else None,
        "lyricist": getattr(metadata, "lyricist", None) if metadata else None,
    }
    summary["duration_seconds"] = _estimate_duration_seconds(score)

    parts_summary: List[Dict[str, Any]] = []
    available_verses: set[str] = set()
    for index, part in enumerate(score.parts):
        lyric_numbers: set[str] = set()
        display_numbers: set[str] = set()
        lyric_samples: Dict[str, List[str]] = {}
        lyric_names: Dict[str, set[str]] = {}
        note_count = 0
        weighted_pitches: List[tuple[float, float, str]] = []

        for element in part.recurse().notes:
            if element.isRest or _is_hidden_element(element):
                continue
            note_count += 1
            try:
                duration = float(element.duration.quarterLength)
            except (TypeError, ValueError):
                duration = 0.0
            if duration > 0:
                # ``note.Unpitched`` represents percussion notation. It has
                # neither a scalar ``pitch`` nor a meaningful pitched range,
                # so retain it in the parsed score but exclude it from the
                # vocal tessitura metadata.
                pitches = _visible_pitches(element)
                for item in pitches:
                    if item is None:
                        continue
                    try:
                        weighted_pitches.append(
                            (float(item.midi), duration, str(item.nameWithOctave))
                        )
                    except (TypeError, ValueError):
                        continue
            for lyric in element.lyrics:
                text = (lyric.text or "").strip()
                if not text:
                    continue
                display_numbers.add(str(lyric.number or "1"))
                lyric_name = _extract_lyric_name(lyric)
                # music21 renumbers a lyric whose MusicXML number is not an
                # integer by its position on the note, so the generated
                # solfege line would land in whichever verse that position
                # matches. It is identified by its name instead.
                if lyric_name == GENERATED_LYRIC_NAME:
                    verse_number = GENERATED_LYRIC_NUMBER
                else:
                    verse_number = str(lyric.number or "1")
                lyric_numbers.add(verse_number)
                if lyric_name:
                    lyric_names.setdefault(verse_number, set()).add(lyric_name)
                if text.startswith("+"):
                    continue
                sample = lyric_samples.setdefault(verse_number, [])
                if len(sample) < 20:
                    sample.append(text)

        # available_verses keeps music21's numbering, the ordinals the UI
        # shows; exact selection uses lyric_selections.
        available_verses.update(display_numbers)

        raw_part_id = (raw_part_ids_by_index or {}).get(index, str(part.id) if part.id is not None else "")
        parts_summary.append(
            {
                "part_index": index,
                "part_id": str(part.id) if part.id is not None else "",
                "raw_part_id": raw_part_id,
                "part_name": part.partName,
                "is_derived_part": _is_derived_part(part),
                "has_lyrics": bool(lyric_numbers),
                "note_count": note_count,
                "part_signature": part_musical_signature(part),
                "pitch_range": _summarize_weighted_pitch_range(weighted_pitches),
                "lyric_verses": [
                    {
                        "verse_number": verse_number,
                        "sample": lyric_samples.get(verse_number, []),
                        "lyric_names": sorted(lyric_names.get(verse_number, set())),
                        "is_generated_solfege": GENERATED_LYRIC_NAME
                        in lyric_names.get(verse_number, set()),
                    }
                    for verse_number in sorted(lyric_numbers, key=_lyric_sort_key)
                ],
                "lyric_selections": list(
                    (raw_lyric_selections or {}).get(raw_part_id, [])
                    if lyric_numbers
                    else []
                ),
            }
        )

    summary["parts"] = parts_summary
    summary["available_verses"] = sorted(available_verses, key=_lyric_sort_key)
    return summary


def _summarize_weighted_pitch_range(
    weighted_pitches: List[tuple[float, float, str]],
) -> Optional[Dict[str, Any]]:
    """Return absolute range and duration-weighted tessitura from collected notes.

    The P10/P50/P90 values describe where the part spends most of its notated
    duration, so a short outlying note does not dominate voice selection.
    """
    if not weighted_pitches:
        return None

    weighted_pitches.sort(key=lambda item: item[0])
    total_duration = sum(duration for _, duration, _ in weighted_pitches)

    def weighted_percentile(percentile: float) -> tuple[float, str]:
        threshold = total_duration * percentile
        cumulative = 0.0
        for midi, duration, note_name in weighted_pitches:
            cumulative += duration
            if cumulative >= threshold:
                return midi, note_name
        midi, _, note_name = weighted_pitches[-1]
        return midi, note_name

    lowest_midi, _, lowest_note = weighted_pitches[0]
    highest_midi, _, highest_note = weighted_pitches[-1]
    tessitura_low_midi, tessitura_low_note = weighted_percentile(0.10)
    tessitura_center_midi, tessitura_center_note = weighted_percentile(0.50)
    tessitura_high_midi, tessitura_high_note = weighted_percentile(0.90)
    return {
        "lowest_midi": lowest_midi,
        "highest_midi": highest_midi,
        "lowest_note": lowest_note,
        "highest_note": highest_note,
        "tessitura_low_midi": tessitura_low_midi,
        "tessitura_center_midi": tessitura_center_midi,
        "tessitura_high_midi": tessitura_high_midi,
        "tessitura_low_note": tessitura_low_note,
        "tessitura_center_note": tessitura_center_note,
        "tessitura_high_note": tessitura_high_note,
        "method": "duration_weighted_p10_p50_p90_quarter_length",
    }


def _is_derived_part(part: stream.Part) -> bool:
    part_id = str(part.id) if part.id is not None else ""
    part_name = str(part.partName or "")
    return part_id.startswith("P_DERIVED_") or "(Derived)" in part_id or "(Derived)" in part_name


def _estimate_duration_seconds(score: stream.Score) -> float:
    """Estimate total duration in seconds using music21's seconds map."""
    try:
        seconds_map = score.secondsMap
    except Exception:
        seconds_map = None
    if not seconds_map:
        return 0.0
    max_end = 0.0
    for entry in seconds_map:
        offset = float(entry.get("offsetSeconds", 0.0))
        duration = float(entry.get("durationSeconds", 0.0))
        max_end = max(max_end, offset + duration)
    return round(max_end, 2)


def _lyric_sort_key(value: str) -> tuple[int, object]:
    try:
        return (0, int(value))
    except ValueError:
        return (1, value)


def _normalize_verse_number(verse_number: Optional[str | int]) -> Optional[str]:
    if verse_number is None:
        return None
    return str(verse_number)


def _extract_tempos(score: stream.Score) -> Sequence[TempoEvent]:
    events = score_tempo_events(score) or [(0.0, 120.0)]
    return [TempoEvent(offset_beats=offset, bpm=bpm) for offset, bpm in events]


def _is_hidden_object(item: Any) -> bool:
    """True for a music21 note, rest or chord member printed with print-object="no"."""
    style = getattr(item, "style", None) if getattr(item, "hasStyleInformation", True) else None
    return bool(getattr(style, "hideObjectOnPrint", False))


def _visible_pitches(element: note.GeneralNote) -> List[Any]:
    """The pitches of a note or chord the score prints (each chord member has its own flag)."""
    if isinstance(element, chord.Chord):
        if _is_hidden_object(element):
            return []
        return [member.pitch for member in element.notes if not _is_hidden_object(member)]
    if isinstance(element, note.Note):
        return [] if _is_hidden_object(element) else [element.pitch]
    return []


def _hidden_pitches(element: note.GeneralNote) -> List[Any]:
    """The pitches of a note or chord the score does not print."""
    if isinstance(element, chord.Chord):
        if _is_hidden_object(element):
            return list(element.pitches)
        return [member.pitch for member in element.notes if _is_hidden_object(member)]
    if isinstance(element, note.Note):
        return [element.pitch] if _is_hidden_object(element) else []
    return []


def _is_hidden_element(element: note.GeneralNote) -> bool:
    """True when nothing of this note, rest or chord is printed."""
    if isinstance(element, (chord.Chord, note.Note)):
        return not _visible_pitches(element)
    return _is_hidden_object(element)


def _collect_part_events(
    part: stream.Part,
    *,
    verse_number: Optional[str],
    lyric_selection: Optional[Dict[str, str]],
    lyrics_only: bool,
    keep_rests: bool,
    raw_part_id: Optional[str],
    raw_single_voices: Dict[tuple[str, int, str], str],
    written_part: stream.Part,
) -> Sequence[NoteEvent]:
    # music21 exposes <harmony> chord symbols as ChordSymbol objects inside
    # notesAndRests. They are not sung melody notes and must not participate in
    # note-event extraction or downstream voice-part split analysis.
    elements = [
        element
        for element in part.recurse().notesAndRests
        if not isinstance(element, harmony.ChordSymbol)
    ]
    elements.sort(
        key=lambda element: (
            float(element.getOffsetInHierarchy(part)),
            getattr(element, "priority", 0),
        )
    )
    has_lyric_text = any(
        _extract_lyric_text(
            element,
            verse_number=verse_number,
            lyric_selection=lyric_selection,
        )[0]
        is not None
        for element in elements
        if not element.isRest and not _is_hidden_element(element)
    )
    voice_state: Dict[str, Dict[str, object]] = {}
    # music21 makes Voice containers only in bars with two or more voices. Read
    # each note's voice from the container that holds it: a context search
    # would return an earlier bar's Voice for a note in a single-voice bar.
    own_voice: Dict[int, str] = {
        id(element): str(getattr(voice, "id", None) or getattr(voice, "number", None))
        for voice in part.recurse().getElementsByClass(stream.Voice)
        for element in voice.notesAndRests
    }

    written_positions = _written_measure_positions(part, written_part)
    # music21 puts the original staff number on the PartStaff ID, not its notes.
    staff = "1"
    if isinstance(part, stream.PartStaff):
        match = re.fullmatch(r".+-Staff([0-9]+)(?: \(\d+\))?", str(part.id))
        if match:
            staff = match[1]

    def _voice_of(element: note.GeneralNote) -> Optional[str]:
        voice = own_voice.get(id(element))
        if voice is not None or raw_part_id is None:
            return voice
        measure = element.getContextByClass(stream.Measure)
        position = written_positions.get(id(measure))
        if position is None:
            return None
        note_staff = str(getattr(element, "staffNumber", None) or staff)
        return raw_single_voices.get((raw_part_id, position, note_staff))

    def _state_for(key: str) -> Dict[str, object]:
        state = voice_state.get(key)
        if state is None:
            state = {
                "lyric": None,
                "syllabic": None,
                "lyric_line_index": None,
                "extend": False,
                "end_offset": None,
            }
            voice_state[key] = state
        return state
    events: list[NoteEvent] = []
    for element in elements:
        voice = _voice_of(element)
        is_rest = element.isRest
        offset = float(element.getOffsetInHierarchy(part))
        duration = float(element.duration.quarterLength)
        end_offset = offset + duration
        hidden_pitches = [] if is_rest else _hidden_pitches(element)
        if is_rest and _is_hidden_object(element):
            # Hidden notation is kept, marked, and skipped by the lyric state.
            if keep_rests:
                events.append(
                    replace(
                        _make_rest_event(element, offset_beats=offset, voice=voice),
                        is_hidden=True,
                    )
                )
            continue
        if hidden_pitches:
            hidden_text, hidden_syllabic, _, hidden_line, hidden_name, _ = _extract_lyric_text(
                element,
                verse_number=verse_number,
                lyric_selection=lyric_selection,
            )
            for pitch in hidden_pitches:
                events.append(
                    replace(
                        _make_note_event(
                            element,
                            offset_beats=offset,
                            lyric=hidden_text,
                            syllabic=hidden_syllabic,
                            lyric_extended=False,
                            lyric_line_index=hidden_line,
                            lyric_name=hidden_name,
                            pitch_override=pitch,
                            voice=voice,
                            chord_size=1,
                        ),
                        is_hidden=True,
                    )
                )
            if _is_hidden_element(element):
                continue
        state = _state_for(voice or "_default")
        if is_rest:
            if keep_rests:
                events.append(
                    _make_rest_event(
                        element,
                        offset_beats=offset,
                        voice=voice,
                    )
                )
            state["lyric"] = None
            state["syllabic"] = None
            state["lyric_line_index"] = None
            state["lyric_name"] = None
            state["extend"] = False
            state["end_offset"] = end_offset
            continue
        lyric_text, syllabic, is_extended, lyric_line_index, lyric_name, syllables = _extract_lyric_text(
            element,
            verse_number=verse_number,
            lyric_selection=lyric_selection,
        )
        tie_type = element.tie.type if element.tie is not None else None
        include = True
        lyric_value = lyric_text
        syllabic_value = syllabic
        lyric_line_value = lyric_line_index
        lyric_name_value = lyric_name
        lyric_extended = False
        contiguous = state["end_offset"] is not None and abs(float(state["end_offset"]) - offset) < 1e-6
        has_active_lyric = state["lyric"] is not None
        should_extend = (
            has_active_lyric
            and (bool(state["extend"]) or tie_type in ("start", "continue", "stop") or contiguous)
        )
        if lyric_text is None and should_extend:
            lyric_value = "+"
            syllabic_value = None
            lyric_line_value = (
                str(state["lyric_line_index"])
                if state.get("lyric_line_index") is not None
                else None
            )
            lyric_name_value = (
                str(state["lyric_name"])
                if state.get("lyric_name") is not None
                else None
            )
            lyric_extended = True
        if lyrics_only and has_lyric_text:
            if lyric_text is None and not lyric_extended:
                include = False
        if include:
            if isinstance(element, chord.Chord):
                printed_pitches = _visible_pitches(element)
                for pitch in printed_pitches:
                    events.append(
                        _make_note_event(
                            element,
                            offset_beats=offset,
                            lyric=lyric_value,
                            syllabic=syllabic_value,
                            lyric_extended=lyric_extended,
                            lyric_line_index=lyric_line_value,
                            lyric_name=lyric_name_value,
                            lyric_syllables=syllables,
                            pitch_override=pitch,
                            voice=voice,
                            chord_size=len(printed_pitches),
                        )
                    )
            else:
                events.append(
                    _make_note_event(
                        element,
                        offset_beats=offset,
                        lyric=lyric_value,
                        syllabic=syllabic_value,
                        lyric_extended=lyric_extended,
                        lyric_line_index=lyric_line_value,
                        lyric_name=lyric_name_value,
                        lyric_syllables=syllables,
                        voice=voice,
                    )
                )
        if lyric_text is not None:
            state["lyric"] = lyric_text
            state["syllabic"] = syllabic
            state["lyric_line_index"] = lyric_line_index
            state["lyric_name"] = lyric_name
            state["extend"] = is_extended
        elif lyric_extended or tie_type in ("start", "continue"):
            state["extend"] = True
        elif tie_type == "stop":
            state["extend"] = False
        elif not lyric_extended:
            state["extend"] = False
        state["end_offset"] = end_offset
    return _extend_words_held_on_staff(events)


def _extend_words_held_on_staff(events: list[NoteEvent]) -> list[NoteEvent]:
    """Mark a lyric-less note "+" while another voice on its staff holds a syllable.

    Lyrics are often written once, under one voice. A second voice moving under
    that held syllable sings it as a melisma; a note that starts together with
    a new syllable is left for the lane to read that word. A note that starts
    after a rest or a gap in its own voice is left too: the rest ended that
    voice's word, so there is nothing for it to carry on.
    """
    holders_by_staff: Dict[str, List[NoteEvent]] = {}
    for event in events:
        if not event.is_rest and not event.is_hidden and event.lyric is not None:
            holders_by_staff.setdefault(event.staff or "1", []).append(event)
    # Per voice line, its sung notes by start, and the latest end among the
    # notes up to each one: a note carries on only if one of its own voice's
    # earlier notes is still sounding when it starts.
    line_starts: Dict[tuple, List[float]] = {}
    line_latest_end: Dict[tuple, List[float]] = {}
    for event in sorted((e for e in events if not e.is_rest and not e.is_hidden),
                        key=lambda e: e.offset_beats):
        line = (event.staff or "1", event.voice)
        ends = line_latest_end.setdefault(line, [])
        line_starts.setdefault(line, []).append(event.offset_beats)
        end = event.offset_beats + event.duration_beats
        ends.append(max(end, ends[-1]) if ends else end)

    def _follows_own_note(event: NoteEvent) -> bool:
        line = (event.staff or "1", event.voice)
        earlier = bisect_left(line_starts.get(line, []), event.offset_beats - 1e-6)
        return earlier > 0 and line_latest_end[line][earlier - 1] >= event.offset_beats - 1e-6

    starts_by_staff: Dict[str, List[float]] = {}
    longest_by_staff: Dict[str, float] = {}
    for staff, holders in holders_by_staff.items():
        holders.sort(key=lambda event: (event.offset_beats, -(event.pitch_midi or 0.0)))
        starts_by_staff[staff] = [holder.offset_beats for holder in holders]
        longest_by_staff[staff] = max(holder.duration_beats for holder in holders)
    extended = list(events)
    for index, event in enumerate(events):
        staff = event.staff or "1"
        if (
            event.is_rest or event.is_hidden or event.lyric is not None
            or staff not in holders_by_staff
        ):
            continue
        if not _follows_own_note(event):
            continue
        start = event.offset_beats
        starts = starts_by_staff[staff]
        # Only holders that start before this note and could still sound at it.
        first = bisect_left(starts, start - longest_by_staff[staff] - 1e-6)
        last = bisect_left(starts, start - 1e-6)
        for holder in holders_by_staff[staff][first:last]:
            if (
                holder.voice != event.voice
                and start < holder.offset_beats + holder.duration_beats - 1e-6
            ):
                extended[index] = replace(
                    event,
                    lyric="+",
                    lyric_is_extended=True,
                    lyric_line_index=holder.lyric_line_index,
                    lyric_name=holder.lyric_name,
                )
                break
    return extended


def _extract_lyric_text(
    element: note.NotRest,
    *,
    verse_number: Optional[str | int],
    lyric_selection: Optional[Dict[str, str]] = None,
) -> tuple[
    Optional[str], Optional[str], bool, Optional[str], Optional[str], Optional[List[List[str]]]
]:
    if not element.lyrics:
        return None, None, False, None, None, None
    lyric = None
    if lyric_selection is not None:
        for candidate in element.lyrics:
            if _lyric_matches_selection(candidate, lyric_selection):
                lyric = candidate
                break
    elif verse_number is None:
        lyric = element.lyrics[0]
    else:
        normalized = _normalize_verse_number(verse_number)
        for candidate in element.lyrics:
            candidate_number = _normalize_verse_number(candidate.number) or "1"
            if candidate_number == normalized:
                lyric = candidate
                break
    if lyric is None:
        return None, None, False, None, None, None
    lyric_line_index = _normalize_verse_number(lyric.number) or "1"
    text = lyric.text if lyric.text is not None else ""
    text = _strip_redundant_verse_label(text, lyric_line_index).strip()
    if not text:
        text = None
    syllabic = getattr(lyric, "syllabic", None)
    syllables = _syllables_of_one_word(lyric, lyric_line_index)
    if syllables is not None:
        text = "".join(syllable for syllable, _ in syllables)
        syllabic = joined_syllabic([tag for _, tag in syllables])
    lyric_name = _extract_lyric_name(lyric)
    is_extended = False
    if hasattr(lyric, "isExtended"):
        is_extended = bool(lyric.isExtended)
    elif hasattr(lyric, "extend"):
        is_extended = bool(lyric.extend)
    return text, syllabic, is_extended, lyric_line_index, lyric_name, syllables


def _syllables_of_one_word(lyric: note.Lyric, lyric_line_index: str) -> Optional[List[List[str]]]:
    """The syllables of a word whose syllables share one note, or None.

    An elision between two different words (Italian "bianco_e") is left as it is.
    """
    components = lyric.components or []
    if len(components) < 2:
        return None
    syllables = [[(part.text or "").strip(), part.syllabic] for part in components]
    syllables[0][0] = _strip_redundant_verse_label(syllables[0][0], lyric_line_index).strip()
    if not all(text for text, _ in syllables) or joined_syllabic([tag for _, tag in syllables]) is None:
        return None
    return syllables


def lyric_selection_id(part_id: str, number: str, name: str) -> str:
    """Return a stable opaque selector for one raw MusicXML lyric line."""
    raw = "\x1f".join((part_id, number, name)).encode("utf-8")
    return "lyr_" + hashlib.sha256(raw).hexdigest()[:20]


def _raw_score_metadata(
    path: Path,
) -> tuple[Dict[str, List[Dict[str, Any]]], Dict[tuple[str, int, str], str]]:
    """Read written lyric-line identities and single-voice bars from one XML tree."""
    root = ElementTree.fromstring(read_musicxml_content(path))
    result: Dict[str, List[Dict[str, Any]]] = {}
    for part in (element for element in root if _xml_local_name(element.tag) == "part"):
        part_id = str(part.attrib.get("id") or "")
        lines: Dict[tuple[str, str], Dict[str, Any]] = {}
        for lyric in (
            child
            for element in part.iter()
            if _xml_local_name(element.tag) == "note" and not xml_note_is_hidden(element)
            for child in element
            if _xml_local_name(child.tag) == "lyric"
        ):
            number = str(lyric.attrib.get("number") or "1").strip() or "1"
            name = str(lyric.attrib.get("name") or "").strip()
            key = (number, name)
            entry = lines.setdefault(
                key,
                {
                    "id": lyric_selection_id(part_id, number, name),
                    "number": number,
                    "name": name,
                    "sample": [],
                    "is_generated_solfege": name == GENERATED_LYRIC_NAME,
                },
            )
            text = next(
                (
                    (child.text or "").strip()
                    for child in lyric
                    if _xml_local_name(child.tag) == "text"
                ),
                "",
            )
            if text and not text.startswith("+") and len(entry["sample"]) < 20:
                entry["sample"].append(text)
        result[part_id] = sorted(
            lines.values(), key=lambda entry: (entry["number"], entry["name"])
        )
    return result, _build_raw_single_voices(root)


def _validate_lyric_selection(
    selections_by_part: Dict[str, List[Dict[str, Any]]],
    lyric_selection: Optional[Dict[str, str]],
) -> Optional[set[str]]:
    if lyric_selection is None:
        return None
    if not isinstance(lyric_selection, dict):
        raise ValueError("lyric_selection must be an object.")
    identifier = lyric_selection.get("id")
    number = lyric_selection.get("number")
    name = lyric_selection.get("name")
    if not all(isinstance(value, str) for value in (identifier, number, name)):
        raise ValueError("lyric_selection requires string id, number, and name.")
    matched = {
        part_id
        for part_id, selections in selections_by_part.items()
        if any(
            entry.get("id") == identifier
            and entry.get("number") == number
            and entry.get("name") == name
            for entry in selections
        )
    }
    if not matched:
        raise ValueError("lyric_selection does not match a lyric line in this score.")
    return matched


def _lyric_matches_selection(lyric: Any, selection: Dict[str, str]) -> bool:
    """Match the parser's lyric object to an already raw-validated selection."""
    expected_name = str(selection["name"])
    expected_number = str(selection["number"])
    identifier = str(getattr(lyric, "identifier", "") or "").strip()
    if expected_name:
        return identifier == expected_name
    if identifier:
        return identifier == expected_number
    return (str(getattr(lyric, "number", "") or "1").strip() or "1") == expected_number


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _strip_redundant_verse_label(text: str, verse_number: str) -> str:
    """Remove a score-editor verse label duplicated in the lyric text.

    MusicXML already stores the verse in ``lyric.number``. Some editors also
    write a display label such as ``1. 每`` into the first lyric token. Strip
    only the matching, whitespace-separated label so ordinary lyrics such as
    ``1.A`` remain intact.
    """
    label = re.compile(
        rf"^\s*{re.escape(verse_number)}\s*[.．、:：)）]\s+"
    )
    return label.sub("", text, count=1)


def part_musical_signature(part: stream.Part) -> str:
    """Hash a part's musical content: what a take of it sings or plays.

    Notes, rests, chords, ties and authored lyric lines, in order. Generated
    solfege lines are left out: they are derived from the notes, not authored.
    Layout and selection state, such as the chosen lyric line, are not part of
    it, so only an edit to the music itself changes the signature.
    """
    events: List[List[Any]] = []
    for element in part.recurse().notesAndRests:
        try:
            offset = float(element.getOffsetInHierarchy(part))
        except Exception:
            offset = float(element.offset)
        length = round(float(element.duration.quarterLength), 6)
        if element.isRest:
            events.append(["r", round(offset, 6), length])
            continue
        if isinstance(element, chord.Chord):
            sound: Any = sorted(round(float(item.midi), 3) for item in element.pitches)
        elif isinstance(element, note.Note):
            sound = round(float(element.pitch.midi), 3)
        else:
            # Unpitched percussion has a display position, not a pitch.
            sound = f"{getattr(element, 'displayStep', '')}{getattr(element, 'displayOctave', '')}"
        tie = element.tie.type if element.tie is not None else None
        lyrics = [
            [str(lyric.number or "1"), lyric.text or "", lyric.syllabic or ""]
            for lyric in element.lyrics
            if _extract_lyric_name(lyric) != GENERATED_LYRIC_NAME
        ]
        events.append(["n", round(offset, 6), length, sound, tie, lyrics])
    payload = json.dumps(events, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _extract_lyric_name(lyric: Any) -> Optional[str]:
    """Return MusicXML lyric name, ignoring music21's numeric identifier fallback."""
    identifier = str(getattr(lyric, "identifier", "") or "").strip()
    if not identifier:
        return None
    number = _normalize_verse_number(getattr(lyric, "number", None)) or "1"
    if identifier == number:
        return None
    return identifier


def _make_note_event(
    element: note.NotRest,
    *,
    offset_beats: float,
    lyric: Optional[str],
    syllabic: Optional[str],
    lyric_extended: bool,
    lyric_line_index: Optional[str],
    lyric_name: Optional[str],
    lyric_syllables: Optional[List[List[str]]] = None,
    pitch_override: Optional[Any] = None,
    voice: Optional[str] = None,
    chord_size: Optional[int] = None,
) -> NoteEvent:
    """chord_size: how many of the chord's members are printed (default: all)."""
    pitch = pitch_override
    if pitch is None:
        if isinstance(element, chord.Chord):
            pitch = max(element.pitches, key=lambda p: p.midi)
        elif isinstance(element, note.Note):
            pitch = element.pitch
    pitch_midi = float(pitch.midi) if pitch is not None else None
    pitch_hz = float(pitch.frequency) if pitch is not None else None
    pitch_step = str(getattr(pitch, "step", "")).strip() if pitch is not None else None
    pitch_octave = int(getattr(pitch, "octave")) if pitch is not None and getattr(pitch, "octave", None) is not None else None
    pitch_alter = None
    if pitch is not None:
        accidental = getattr(pitch, "accidental", None)
        if accidental is not None and getattr(accidental, "alter", None) is not None:
            pitch_alter = int(round(float(accidental.alter)))
    tie_type = element.tie.type if element.tie is not None else None
    staff = None
    staff_number = getattr(element, "staffNumber", None)
    if staff_number is not None:
        staff = str(staff_number)
    chord_group_id = None
    printed_size = len(element.pitches) if chord_size is None and isinstance(element, chord.Chord) else chord_size
    if isinstance(element, chord.Chord) and (printed_size or 0) > 1:
        measure_ctx = element.getContextByClass(stream.Measure)
        measure_number_raw = measure_ctx.number if measure_ctx is not None else "na"
        chord_group_id = (
            f"m{measure_number_raw}:o{offset_beats:.6f}:"
            f"v{voice or '_default'}:s{staff or '1'}"
        )
    measure_ctx = element.getContextByClass(stream.Measure)
    measure_number = measure_ctx.number if measure_ctx is not None else None
    return NoteEvent(
        offset_beats=offset_beats,
        duration_beats=float(element.duration.quarterLength),
        pitch_midi=pitch_midi,
        pitch_hz=pitch_hz,
        pitch_step=pitch_step or None,
        pitch_alter=pitch_alter,
        pitch_octave=pitch_octave,
        lyric=lyric,
        syllabic=syllabic,
        lyric_is_extended=lyric_extended,
        lyric_name=lyric_name,
        is_rest=False,
        tie_type=tie_type,
        dot_count=int(getattr(element.duration, "dots", 0) or 0),
        voice=voice,
        staff=staff,
        chord_group_id=chord_group_id,
        lyric_line_index=lyric_line_index,
        measure_number=measure_number,
        lyric_syllables=lyric_syllables,
    )


def _make_rest_event(
    element: note.Rest,
    *,
    offset_beats: float,
    voice: Optional[str] = None,
) -> NoteEvent:
    measure_ctx = element.getContextByClass(stream.Measure)
    measure_number = measure_ctx.number if measure_ctx is not None else None
    staff = None
    staff_number = getattr(element, "staffNumber", None)
    if staff_number is not None:
        staff = str(staff_number)
    return NoteEvent(
        offset_beats=offset_beats,
        duration_beats=float(element.duration.quarterLength),
        pitch_midi=None,
        pitch_hz=None,
        pitch_step=None,
        pitch_alter=None,
        pitch_octave=None,
        lyric=None,
        syllabic=None,
        lyric_is_extended=False,
        lyric_name=None,
        is_rest=True,
        tie_type=None,
        dot_count=int(getattr(element.duration, "dots", 0) or 0),
        voice=voice,
        staff=staff,
        chord_group_id=None,
        lyric_line_index=None,
        measure_number=measure_number,
    )


def _written_measure_positions(part: stream.Part, written_part: stream.Part) -> Dict[int, int]:
    written = {
        id(measure): position
        for position, measure in enumerate(written_part.getElementsByClass(stream.Measure))
    }
    if part is written_part:
        return written

    # Expanded measures may be copied more than once by music21. Follow their
    # provenance to the original written measure, including repeated passes.
    positions: Dict[int, int] = {}
    for measure in part.getElementsByClass(stream.Measure):
        for origin in measure.derivation.chain():
            if id(origin) in written:
                positions[id(measure)] = written[id(origin)]
                break
    return positions


def _build_raw_single_voices(root: ElementTree.Element) -> Dict[tuple[str, int, str], str]:
    """Return the sole written voice in each raw part, measure position and staff."""

    single_voices: Dict[tuple[str, int, str], str] = {}
    for part in root:
        part_id = (part.get("id") or "").strip()
        if _xml_local_name(part.tag) != "part" or not part_id:
            continue
        measures = (child for child in part if _xml_local_name(child.tag) == "measure")
        for position, measure in enumerate(measures):
            by_staff: Dict[str, set[str]] = {}
            for element in measure:
                if _xml_local_name(element.tag) != "note":
                    continue
                fields = {_xml_local_name(child.tag): (child.text or "").strip()
                          for child in element if _xml_local_name(child.tag) in {"voice", "staff"}}
                if voice := fields.get("voice"):
                    by_staff.setdefault(fields.get("staff") or "1", set()).add(voice)
            for staff, voices in by_staff.items():
                if len(voices) == 1:
                    single_voices[(part_id, position, staff)] = next(iter(voices))
    return single_voices
