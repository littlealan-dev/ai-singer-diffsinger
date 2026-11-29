"""Extract MusicXML instrument facts and resolve browser playback presets.

Only portable General MIDI is resolved automatically. Source bank selections
are device-specific facts, never a numeric mapping to FluidR3.
"""

from __future__ import annotations

from itertools import chain
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping
from xml.etree import ElementTree
import copy

from src.musicxml.io import read_musicxml_content


FLUIDR3_SOUNDFONT_ID = "FluidR3_GM"
FLUIDR3_MELODIC_BANK = 0
FLUIDR3_PERCUSSION_BANK = 128
FLUIDR3_PERCUSSION_PROGRAMS = {0, 8, 16, 24, 25, 32, 40, 48}
# The unresolved reason of a part that declares no instrument: the LLM decides
# whether it is an instrument at all.
UNDECLARED_INSTRUMENT_ROLE = "undeclared_instrument_role"
NOT_INSTRUMENTAL_ROLE = "not_instrumental"


def resolve_part_role(
    *, has_lyrics: bool, instruments: Iterable[Mapping[str, Any]]
) -> str:
    """Classify one original MusicXML part using evidence from all its staves."""
    if has_lyrics:
        return "voice"
    role = "undecided"
    for route in instruments:
        saved_role = route.get("instrumental_role")
        if route.get("is_explicit_vocal") or saved_role == NOT_INSTRUMENTAL_ROLE:
            return "voice"
        if (route.get("playback_preset") or saved_role == "instrumental"
                or (not route.get("synthetic") and not route.get("instrumental_candidate"))):
            role = "instrument"
    return role


def settle_split_sources(
    score_summary: Mapping[str, Any], voice_part_transforms: Mapping[str, Any]
) -> Dict[str, Any]:
    """Mark undeclared sources of visible singing lanes as vocal."""
    summary = copy.deepcopy(dict(score_summary))
    parts = summary.get("parts")
    resolution = summary.get("instrument_program_resolution")
    if not isinstance(parts, list) or not isinstance(resolution, dict):
        return summary
    sources: set[int] = set()
    for transform in voice_part_transforms.values():
        if not isinstance(transform, Mapping):
            continue
        appended = transform.get("appended_part_ref")
        lane = transform.get("derived_lane")
        if not isinstance(appended, Mapping) or not isinstance(lane, Mapping):
            continue
        appended_index = appended.get("part_index")
        if (
            appended.get("hidden_default_lane")
            or not isinstance(appended_index, int)
            or appended_index < 0
            or appended_index >= len(parts)
        ):
            continue
        source = lane.get("source")
        if isinstance(source, Mapping) and isinstance(source.get("part_index"), int):
            sources.add(source["part_index"])

    settled_ids: set[str] = set()
    for index in sources:
        if index < 0 or index >= len(parts) or not isinstance(parts[index], dict):
            continue
        for route in parts[index].get("instruments") or []:
            if not isinstance(route, dict) or not route.get("instrumental_candidate"):
                continue
            route["instrumental_role"] = NOT_INSTRUMENTAL_ROLE
            route["program_source"] = "split_for_singing"
            route["eligible_for_instrumental_midi"] = False
            route["user_assignable"] = False
            route["playback_preset"] = None
            route["resolved_gm_program"] = None
            settled_ids.add(str(route.get("score_instrument_id") or ""))
    for key in ("unresolved_score_instrument_ids", "instrumental_score_instrument_ids"):
        values = resolution.get(key)
        if isinstance(values, list):
            resolution[key] = [value for value in values if value not in settled_ids]
    reasons = resolution.get("unresolved_reasons")
    if isinstance(reasons, dict):
        for instrument_id in settled_ids:
            reasons.pop(instrument_id, None)
    return summary


def carry_resolved_instrument_programs(
    previous_summary: Mapping[str, Any], new_summary: Mapping[str, Any]
) -> Dict[str, Any]:
    """Keep saved roles and sounds across reparses that preserve instrument IDs."""
    summary = copy.deepcopy(dict(new_summary))
    old_index = _summary_instrument_index(previous_summary)
    new_index = _summary_instrument_index(summary)
    old_resolution = previous_summary.get("instrument_program_resolution") or {}
    resolution = summary.get("instrument_program_resolution")
    if not isinstance(resolution, dict):
        return summary
    unresolved = set(old_resolution.get("unresolved_score_instrument_ids") or [])
    new_unresolved = list(resolution.get("unresolved_score_instrument_ids") or [])
    instrumental = list(resolution.get("instrumental_score_instrument_ids") or [])
    reasons = dict(resolution.get("unresolved_reasons") or {})
    copied_fields = (
        "playback_preset", "resolved_gm_program", "user_assignable",
        "instrumental_role", "eligible_for_instrumental_midi",
        "program_source", "program_evidence",
    )
    for instrument_id, old_routes in old_index.items():
        if instrument_id in unresolved or instrument_id not in new_index:
            continue
        saved = old_routes[0]
        new_routes = new_index[instrument_id]
        # A transform that adds lyrics to a part can make it vocal.
        if saved.get("eligible_for_instrumental_midi") and not any(
            route.get("eligible_for_instrumental_midi")
            or route.get("instrumental_candidate")
            or route.get("user_assignable")
            for route in new_routes
        ):
            continue
        for route in new_routes:
            for key in copied_fields:
                if key in saved:
                    route[key] = copy.deepcopy(saved[key])
        new_unresolved = [value for value in new_unresolved if value != instrument_id]
        reasons.pop(instrument_id, None)
        if saved.get("eligible_for_instrumental_midi"):
            if instrument_id not in instrumental:
                instrumental.append(instrument_id)
        else:
            instrumental = [value for value in instrumental if value != instrument_id]
    resolution["unresolved_score_instrument_ids"] = new_unresolved
    resolution["instrumental_score_instrument_ids"] = instrumental
    resolution["unresolved_reasons"] = reasons
    return summary


def build_instrument_program_summary(
    source_path: Path,
    parts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Attach factual instrument details to parser-visible score parts.

    ``parts`` is the score-summary part list.  It is updated in place so the
    LLM has the evidence next to each part; the compact top-level section only
    lists unresolved IDs and deliberately does not duplicate the evidence.
    """
    declarations = _read_part_declarations(source_path)
    unresolved_ids: List[str] = []
    unresolved_reasons: Dict[str, str] = {}
    instrumental_ids: List[str] = []
    seen_ids: set[str] = set()

    for part in parts:
        raw_part_id = str(part.get("raw_part_id") or part.get("part_id") or "")
        declaration = declarations.get(raw_part_id, {})
        _, instruments = _part_instruments(
            raw_part_id,
            declaration,
            has_lyrics=bool(declaration.get("has_lyrics", part.get("has_lyrics"))),
            note_count=int(part.get("note_count") or 0),
        )
        part["instruments"] = instruments
        for instrument in instruments:
            instrument_id = instrument["score_instrument_id"]
            if instrument["instrumental_candidate"]:
                # The score declares no instrument for this part, so only the
                # LLM can tell an accompaniment from a vocal line written
                # without lyrics: it answers with a preset or "not_instrumental".
                if instrument_id not in seen_ids:
                    seen_ids.add(instrument_id)
                    unresolved_ids.append(instrument_id)
                    unresolved_reasons[instrument_id] = UNDECLARED_INSTRUMENT_ROLE
                continue
            if not instrument["eligible_for_instrumental_midi"]:
                continue
            # The parser can expose the same MusicXML route on multiple staff
            # views. The exporter has one track for that route, so resolve it once.
            if instrument_id in seen_ids:
                continue
            seen_ids.add(instrument_id)
            instrumental_ids.append(instrument_id)
            if instrument.get("playback_preset") is None:
                unresolved_ids.append(instrument_id)
                unresolved_reasons[instrument_id] = str(instrument.get("program_source") or "unresolved")

    return {
        "instrumental_score_instrument_ids": instrumental_ids,
        "unresolved_score_instrument_ids": unresolved_ids,
        "unresolved_reasons": unresolved_reasons,
        "playback_profile": FLUIDR3_SOUNDFONT_ID,
    }


def instrumental_programs_by_part(
    source_path: Path,
    *,
    assignments: Mapping[str, Any] | None = None,
    score_summary: Mapping[str, Any] | None = None,
    include_ineligible: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Return the program choice or user-assignable drum route for each playable part.

    This is used at MIDI-export time.  The caller must already have validated
    ``assignments``; values in the mapping are never guessed here. Export
    metadata can include ineligible routes to retain their exclusion evidence.
    """
    declarations = _read_part_declarations(source_path)
    summary_instruments = (
        _summary_instrument_index(score_summary) if score_summary is not None else {}
    )
    result: Dict[str, Dict[str, Any]] = {}
    for raw_part_id, declaration in declarations.items():
        role, instruments = _part_instruments(
            raw_part_id,
            declaration,
            has_lyrics=bool(declaration.get("has_lyrics")),
            note_count=1,
            saved_instruments=summary_instruments,
        )
        if role != "voice":
            for item in instruments:
                saved = summary_instruments.get(item["score_instrument_id"], [])
                if any(entry.get("user_assignable") for entry in saved):
                    item["user_assignable"] = True
                    item["eligible_for_instrumental_midi"] = True
                    item["program_source"] = "user_assignable"
                # A part declaring no instrument plays only once the LLM gave it a preset.
                if item["instrumental_candidate"] and assignments and _normalise_preset(
                    assignments.get(item["score_instrument_id"])
                ):
                    item["eligible_for_instrumental_midi"] = True
        eligible = [item for item in instruments if item["eligible_for_instrumental_midi"]]
        user_assignable = [item for item in instruments if item["user_assignable"]]
        if not eligible and not user_assignable and (not include_ineligible or not instruments):
            continue
        # The existing MIDI exporter emits one track per score part.  MusicXML
        # files with in-score instrument changes retain all declarations in the
        # parse summary, but their event-level routing is outside this first
        # per-part playback implementation.
        primary = (
            eligible[0] if eligible else
            user_assignable[0] if user_assignable else instruments[0]
        )
        instrument_id = primary["score_instrument_id"]
        override = (
            _normalise_preset(assignments.get(instrument_id))
            if assignments and primary["eligible_for_instrumental_midi"]
            else None
        )
        preset = override or primary.get("playback_preset")
        program = preset.get("program") if isinstance(preset, dict) else None
        result[raw_part_id] = {
            **primary,
            "playback_preset": preset,
            "resolved_gm_program": program,
            "program_source": "llm_inferred" if override else primary["program_source"],
        }
    return result


def drop_resolved_program_assignments(
    score_summary: Mapping[str, Any], assignments: Any
) -> tuple[Any, List[str]]:
    """Remove assignments for score-instruments that already have a program.

    Such an assignment changes nothing, so it is dropped rather than failing the
    whole call. Assignments naming an instrument the score lacks, and malformed
    ones, are kept for ``apply_llm_program_assignments`` to reject. Returns the
    remaining assignments (``None`` when every one was dropped, the same as
    omitting the field) and the dropped instrument IDs.
    """
    resolution = score_summary.get("instrument_program_resolution")
    if not isinstance(resolution, Mapping) or not isinstance(assignments, list):
        return assignments, []
    awaiting = {
        str(value)
        for value in resolution.get("unresolved_score_instrument_ids") or []
        if isinstance(value, str) and value
    }
    known = _summary_instrument_index(score_summary)
    kept: List[Any] = []
    dropped: List[str] = []
    for item in assignments:
        instrument_id = item.get("score_instrument_id") if isinstance(item, dict) else None
        if isinstance(instrument_id, str) and instrument_id in known and instrument_id not in awaiting:
            dropped.append(instrument_id)
            continue
        kept.append(item)
    if not dropped:
        return assignments, []
    return (kept or None), dropped


def apply_llm_program_assignments(
    score_summary: Mapping[str, Any], assignments: Any, *, allow_user_choice: bool = False
) -> tuple[Dict[str, Any], Dict[str, Any] | None]:
    """Validate and persist LLM-selected FluidR3 playback presets."""
    summary = copy.deepcopy(dict(score_summary))
    resolution = summary.get("instrument_program_resolution")
    if not isinstance(resolution, dict):
        return summary, None
    expected = resolution.get("unresolved_score_instrument_ids")
    expected_ids = [str(value) for value in expected if isinstance(value, str) and value]
    if not expected_ids:
        if assignments not in (None, []):
            return summary, _resolution_required_payload(
                [], "Playback preset assignments are only accepted for unresolved score-instruments."
            )
        return summary, None

    if assignments is None:
        assignments = []
    if not isinstance(assignments, list):
        return summary, _resolution_required_payload(expected_ids, "instrument_program_assignments must be an array.")

    instrument_index = _summary_instrument_index(summary)
    candidate_ids = {
        instrument_id
        for instrument_id in expected_ids
        if any(item.get("instrumental_candidate") for item in instrument_index.get(instrument_id, []))
    }
    supplied: Dict[str, Dict[str, Any]] = {}
    invalid: List[str] = []
    for item in assignments:
        if not isinstance(item, dict):
            invalid.append("Each instrument assignment must be an object.")
            continue
        instrument_id = item.get("score_instrument_id")
        source = item.get("source")
        if not isinstance(instrument_id, str) or not instrument_id:
            invalid.append("Each instrument assignment needs score_instrument_id.")
            continue
        if instrument_id in supplied:
            invalid.append(f"Duplicate assignment for {instrument_id}.")
            continue
        if instrument_id not in expected_ids:
            invalid.append(f"{instrument_id} is not awaiting a program assignment.")
            continue
        if source != "llm_inferred":
            invalid.append(f"{instrument_id} must set source to llm_inferred.")
            continue
        evidence = item.get("evidence", [])
        if not isinstance(evidence, list) or not all(isinstance(value, str) for value in evidence):
            invalid.append(f"{instrument_id} evidence must be an array of strings.")
            continue
        role = item.get("role", "instrumental")
        if role == NOT_INSTRUMENTAL_ROLE:
            if instrument_id not in candidate_ids:
                invalid.append(
                    f"{instrument_id} declares an instrument, so it needs a playback_preset."
                )
                continue
            if item.get("playback_preset") is not None:
                invalid.append(f"{instrument_id} is not instrumental, so omit playback_preset.")
                continue
            supplied[instrument_id] = {"role": NOT_INSTRUMENTAL_ROLE, "evidence": list(evidence)}
            continue
        if role != "instrumental":
            invalid.append(f"{instrument_id} role must be instrumental or not_instrumental.")
            continue
        if item.get("playback_preset") is None and allow_user_choice:
            supplied[instrument_id] = {"playback_preset": None, "evidence": list(evidence)}
            continue
        preset = _normalise_preset(item.get("playback_preset"))
        matching_instruments = instrument_index.get(instrument_id, [])
        if not preset or not matching_instruments:
            invalid.append(f"{instrument_id} needs a valid FluidR3 playback_preset for this route.")
            continue
        if not _valid_preset_for_instrument(preset, matching_instruments[0]):
            if matching_instruments[0].get("is_percussion"):
                expected_preset = "it is a percussion route, so use a percussion_kit preset."
            else:
                expected_preset = "it is a melodic route, so use a melodic preset."
            invalid.append(
                f"{instrument_id} needs a valid FluidR3 playback_preset for this route: "
                f"{expected_preset}"
            )
            continue
        supplied[instrument_id] = {"playback_preset": preset, "evidence": list(evidence)}

    if invalid:
        return summary, _resolution_required_payload(expected_ids, " ".join(invalid))

    missing = [instrument_id for instrument_id in expected_ids if instrument_id not in supplied]
    if missing:
        message = "A FluidR3 playback preset is required for every listed instrumental route."
        if candidate_ids.intersection(missing):
            message += (
                " A route whose reason is undeclared_instrument_role takes either a preset"
                " or role not_instrumental."
            )
        return summary, _resolution_required_payload(missing, message)

    instrumental_ids = resolution.setdefault("instrumental_score_instrument_ids", [])
    for instrument_id, assignment in supplied.items():
        for instrument in instrument_index[instrument_id]:
            instrument["program_evidence"] = assignment["evidence"]
            if assignment.get("role") == NOT_INSTRUMENTAL_ROLE:
                instrument["instrumental_role"] = NOT_INSTRUMENTAL_ROLE
                instrument["program_source"] = "llm_not_instrumental"
                continue
            if assignment["playback_preset"] is None:
                instrument["playback_preset"] = None
                instrument["resolved_gm_program"] = None
                instrument["user_assignable"] = True
                instrument["program_source"] = "user_assignable"
                instrument["instrumental_role"] = "instrumental"
                instrument["eligible_for_instrumental_midi"] = True
                continue
            instrument["playback_preset"] = assignment["playback_preset"]
            instrument["resolved_gm_program"] = assignment["playback_preset"]["program"]
            instrument["program_source"] = "llm_inferred"
            if instrument_id in candidate_ids:
                instrument["instrumental_role"] = "instrumental"
                instrument["eligible_for_instrumental_midi"] = True
        if instrument_id in candidate_ids and assignment.get("role") != NOT_INSTRUMENTAL_ROLE:
            if instrument_id not in instrumental_ids:
                instrumental_ids.append(instrument_id)
    resolution["unresolved_score_instrument_ids"] = []
    resolution["unresolved_reasons"] = {}
    return summary, None


def llm_program_assignments_from_summary(score_summary: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Return all validated target presets keyed by MusicXML instrument ID."""
    result: Dict[str, Dict[str, Any]] = {}
    for instrument_id, instruments in _summary_instrument_index(score_summary).items():
        preset = _normalise_preset(instruments[0].get("playback_preset"))
        if preset:
            result[instrument_id] = preset
    return result


def _summary_instrument_index(summary: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = {}
    parts = summary.get("parts")
    if not isinstance(parts, list):
        return result
    for part in parts:
        if not isinstance(part, dict):
            continue
        instruments = part.get("instruments")
        if not isinstance(instruments, list):
            continue
        for instrument in instruments:
            if not isinstance(instrument, dict):
                continue
            instrument_id = instrument.get("score_instrument_id")
            if isinstance(instrument_id, str) and instrument_id:
                result.setdefault(instrument_id, []).append(instrument)
    return result


def _resolution_required_payload(
    unresolved_ids: List[str], message: str
) -> Dict[str, Any]:
    return {
        "status": "action_required",
        "action": "instrument_program_resolution_required",
        "message": message,
        "unresolved_score_instrument_ids": unresolved_ids,
    }


def _read_part_declarations(source_path: Path) -> Dict[str, Dict[str, Any]]:
    root = ElementTree.fromstring(read_musicxml_content(source_path))
    score_parts: Dict[str, Dict[str, Any]] = {}
    for score_part in _children_named(_first_child_named(root, "part-list"), "score-part"):
        raw_part_id = str(score_part.attrib.get("id") or "")
        # A `midi-device` with no ID applies to every instrument in the part.
        # Keeping it out of the ID map also keeps an empty key out of the
        # summary, which Firestore rejects.
        midi_devices: Dict[str, str] = {}
        part_midi_device: str | None = None
        for device in _children_named(score_part, "midi-device"):
            device_name = (device.text or "").strip()
            if not device_name:
                continue
            device_id = str(device.attrib.get("id") or "")
            if device_id:
                midi_devices[device_id] = device_name
            else:
                part_midi_device = device_name
        instruments: List[Dict[str, Any]] = []
        for score_instrument in _children_named(score_part, "score-instrument"):
            virtual = _first_child_named(score_instrument, "virtual-instrument")
            instruments.append(
                {
                    "score_instrument_id": str(score_instrument.attrib.get("id") or ""),
                    "instrument_name": _child_text(score_instrument, "instrument-name"),
                    "instrument_sound": _child_text(score_instrument, "instrument-sound"),
                    "virtual_instrument_library": _child_text(virtual, "virtual-library"),
                    "virtual_instrument_name": _child_text(virtual, "virtual-name"),
                }
            )
        midi_by_id: Dict[str, Dict[str, Any]] = {}
        for midi_instrument in _children_named(score_part, "midi-instrument"):
            instrument_id = str(midi_instrument.attrib.get("id") or "")
            midi_by_id[instrument_id] = {
                "native_midi_program": _positive_int(_child_text(midi_instrument, "midi-program")),
                "native_midi_channel": _positive_int(_child_text(midi_instrument, "midi-channel")),
                "native_midi_bank": _nonnegative_int(_child_text(midi_instrument, "midi-bank")),
                "midi_unpitched_notes": _unique_ints(_child_text_values(midi_instrument, "midi-unpitched")),
            }
        score_parts[raw_part_id] = {
            "part_name": _child_text(score_part, "part-name"),
            "midi_devices": midi_devices,
            "part_midi_device": part_midi_device,
            "instruments": instruments,
            "midi_by_id": midi_by_id,
            "direction_words": [],
            "has_lyrics": False,
            "has_unpitched_notes": False,
            "note_kinds_by_instrument": {},
        }

    for part in _children_named(root, "part"):
        raw_part_id = str(part.attrib.get("id") or "")
        declaration = score_parts.setdefault(
            raw_part_id,
            {
                "part_name": None,
                "midi_devices": {},
                "instruments": [],
                "midi_by_id": {},
                "direction_words": [],
                "has_lyrics": False,
                "has_unpitched_notes": False,
                "note_kinds_by_instrument": {},
            },
        )
        for measure in _children_named(part, "measure"):
            measure_number = str(measure.attrib.get("number") or "")
            for direction in _children_named(measure, "direction"):
                for words in _descendants_named(direction, "words"):
                    text = (words.text or "").strip()
                    if text:
                        declaration["direction_words"].append(
                            {
                                "text": text,
                                "measure_number": measure_number or None,
                                "placement": direction.attrib.get("placement"),
                            }
                        )
            if any(
                (text.text or "").strip()
                for lyric in _descendants_named(measure, "lyric")
                for text in _children_named(lyric, "text")
            ):
                declaration["has_lyrics"] = True
            if _descendants_named(measure, "unpitched"):
                declaration["has_unpitched_notes"] = True
            for note in _descendants_named(measure, "note"):
                route = _first_child_named(note, "instrument")
                route_id = str(route.attrib.get("id") or "") if route is not None else ""
                kinds = declaration["note_kinds_by_instrument"].setdefault(route_id, set())
                if _first_child_named(note, "unpitched") is not None:
                    kinds.add("unpitched")
                elif _first_child_named(note, "pitch") is not None:
                    kinds.add("pitched")
    return score_parts


def _part_instruments(
    raw_part_id: str,
    declaration: Mapping[str, Any],
    *,
    has_lyrics: bool,
    note_count: int,
    saved_instruments: Mapping[str, List[Dict[str, Any]]] | None = None,
) -> tuple[str, List[Dict[str, Any]]]:
    if note_count <= 0:
        return resolve_part_role(has_lyrics=has_lyrics, instruments=()), []
    declared = declaration.get("instruments")
    declared = declared if isinstance(declared, list) else []
    midi_by_id = declaration.get("midi_by_id")
    midi_by_id = midi_by_id if isinstance(midi_by_id, dict) else {}
    note_kinds_by_instrument = declaration.get("note_kinds_by_instrument") or {}
    if not declared:
        # Malformed-but-common exports can omit score-instrument while still
        # declaring a MIDI instrument. Keep that declaration addressable
        # instead of throwing away the one explicit program fact it contains.
        declared = [
            {
                "score_instrument_id": instrument_id,
                "instrument_name": None,
                "instrument_sound": None,
                "virtual_instrument_library": None,
                "virtual_instrument_name": None,
                "synthetic": False,
            }
            for instrument_id in midi_by_id
        ] or [
            {
                "score_instrument_id": f"{raw_part_id}:default",
                "instrument_name": None,
                "instrument_sound": None,
                "virtual_instrument_library": None,
                "virtual_instrument_name": None,
                "synthetic": True,
            }
        ]
    result: List[Dict[str, Any]] = []
    for index, source in enumerate(declared):
        score_instrument_id = str(source.get("score_instrument_id") or f"{raw_part_id}:default:{index + 1}")
        native = midi_by_id.get(score_instrument_id)
        native = native if isinstance(native, dict) else {}
        native_channel = native.get("native_midi_channel")
        native_program = native.get("native_midi_program")
        native_bank = native.get("native_midi_bank")
        percussion = native_channel == 10
        synthetic = bool(source.get("synthetic"))
        route_kinds = note_kinds_by_instrument.get(score_instrument_id) or set()
        unrouted_kinds = (note_kinds_by_instrument.get("") or set()) if index == 0 else set()
        kinds = route_kinds | unrouted_kinds
        # Without MIDI drum facts, an unpitched-only route needs a kit chosen
        # by the user. It must not await an LLM preset.
        no_drum_sounds = (
            native_channel is None
            and kinds == {"unpitched"}
            and not native.get("midi_unpitched_notes")
        )
        # A part that declares no instrument is either an accompaniment or a
        # vocal line written without lyrics; the score cannot tell which, so it
        # becomes a candidate the LLM decides (a preset, or not instrumental).
        # Unpitched notes carry no drum pitches without a declaration, so such
        # a part cannot be played and never waits on the LLM.
        instrumental_candidate = (
            synthetic and not declaration.get("has_unpitched_notes")
        )
        # MusicXML's standard sound IDs use the voice.* family for vocal
        # sounds, independently of the MIDI playback preset. Do not infer
        # this role from names, lyric words, or GM program numbers.
        # https://www.w3.org/2021/06/musicxml40/listings/sounds.xml/
        sound_id = source.get("instrument_sound")
        is_explicit_vocal = isinstance(sound_id, str) and sound_id.startswith("voice.")
        eligible = not synthetic and not no_drum_sounds
        preset, program_source = _portable_preset(
            channel=native_channel, bank=native_bank, program=native_program
        )
        if no_drum_sounds:
            preset = None
        result.append(
            {
                "score_instrument_id": score_instrument_id,
                "instrument_name": source.get("instrument_name"),
                "instrument_sound": source.get("instrument_sound"),
                # The MusicXML `midi-device` ID directly identifies the same
                # score-instrument route; preserve the complete source map as
                # evidence instead of guessing a device from its display name.
                # A device declared for this instrument wins over the part's.
                "midi_device": (declaration.get("midi_devices") or {}).get(score_instrument_id)
                or declaration.get("part_midi_device"),
                "midi_devices": dict(declaration.get("midi_devices") or {}),
                "virtual_instrument_library": source.get("virtual_instrument_library"),
                "virtual_instrument_name": source.get("virtual_instrument_name"),
                "native_midi_program": native_program,
                "native_midi_channel": native_channel,
                "native_midi_bank": native_bank,
                "midi_unpitched_notes": list(native.get("midi_unpitched_notes") or []),
                "source_midi": {
                    "channel": native_channel,
                    "bank": native_bank,
                    "program": native_program,
                    "unpitched_notes": list(native.get("midi_unpitched_notes") or []),
                },
                "playback_preset": preset,
                "resolved_gm_program": preset["program"] if preset else None,
                "program_source": "user_assignable" if no_drum_sounds else program_source,
                "program_evidence": [] if no_drum_sounds else ["midi-channel"] if program_source == "standard_gm_percussion" else ["midi-program"] if program_source == "musicxml_gm_program" else [],
                "direction_words": list(declaration.get("direction_words") or []),
                "eligible_for_instrumental_midi": eligible,
                "user_assignable": no_drum_sounds,
                "instrumental_candidate": instrumental_candidate,
                "is_explicit_vocal": is_explicit_vocal,
                "is_percussion": percussion,
                "synthetic": synthetic,
            }
        )
    saved = saved_instruments or {}
    role = resolve_part_role(
        has_lyrics=has_lyrics,
        instruments=chain(result, (
            entry for route in result for entry in saved.get(route["score_instrument_id"], ())
        )),
    )
    if role == "voice":
        for route in result:
            route.update(eligible_for_instrumental_midi=False,
                         user_assignable=False, instrumental_candidate=False)
    return role, result


def _portable_preset(*, channel: Any, bank: Any, program: Any) -> tuple[Dict[str, Any] | None, str]:
    """Resolve only source facts with portable General MIDI semantics."""
    if isinstance(bank, int):
        return None, "unresolved_nonportable_bank"
    if channel == 10:
        return _preset(FLUIDR3_PERCUSSION_BANK, 0, "percussion_kit"), "standard_gm_percussion"
    if isinstance(program, int) and 1 <= program <= 128:
        return _preset(FLUIDR3_MELODIC_BANK, program - 1, "melodic"), "musicxml_gm_program"
    return None, "unresolved_missing_melodic_program"


def _preset(bank: int, program: int, kind: str) -> Dict[str, Any]:
    return {
        "soundfont_id": FLUIDR3_SOUNDFONT_ID,
        "bank": bank,
        "program": program,
        "kind": kind,
    }


def _normalise_preset(value: Any) -> Dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    soundfont_id = value.get("soundfont_id")
    bank = value.get("bank")
    program = value.get("program")
    kind = value.get("kind")
    if (
        soundfont_id != FLUIDR3_SOUNDFONT_ID
        or isinstance(bank, bool)
        or not isinstance(bank, int)
        or isinstance(program, bool)
        or not isinstance(program, int)
        or not isinstance(kind, str)
    ):
        return None
    return _preset(bank, program, kind)


def _valid_preset_for_instrument(preset: Mapping[str, Any], instrument: Mapping[str, Any]) -> bool:
    if instrument.get("is_percussion"):
        return (
            preset.get("bank") == FLUIDR3_PERCUSSION_BANK
            and preset.get("kind") == "percussion_kit"
            and preset.get("program") in FLUIDR3_PERCUSSION_PROGRAMS
        )
    return (
        preset.get("bank") == FLUIDR3_MELODIC_BANK
        and preset.get("kind") == "melodic"
        and isinstance(preset.get("program"), int)
        and 0 <= preset["program"] <= 127
    )


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children_named(element: ElementTree.Element | None, name: str) -> Iterable[ElementTree.Element]:
    if element is None:
        return []
    return [child for child in element if _local_name(child.tag) == name]


def _descendants_named(element: ElementTree.Element, name: str) -> Iterable[ElementTree.Element]:
    return [child for child in element.iter() if _local_name(child.tag) == name]


def _first_child_named(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    return next(iter(_children_named(element, name)), None)


def _child_text(element: ElementTree.Element, name: str) -> str | None:
    child = _first_child_named(element, name)
    value = (child.text or "").strip() if child is not None else ""
    return value or None


def _child_text_values(element: ElementTree.Element, name: str) -> Iterable[str | None]:
    return [((child.text or "").strip() or None) for child in _children_named(element, name)]


def _positive_int(value: str | None) -> int | None:
    parsed = _nonnegative_int(value)
    return parsed if isinstance(parsed, int) and parsed > 0 else None


def _nonnegative_int(value: str | None) -> int | None:
    try:
        parsed = int(value) if value is not None else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, int) and parsed >= 0 else None


def _unique_ints(values: Iterable[str | None]) -> List[int]:
    result: List[int] = []
    for value in values:
        parsed = _nonnegative_int(value)
        if parsed is not None and parsed not in result:
            result.append(parsed)
    return result
