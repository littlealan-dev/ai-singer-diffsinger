"""Read the score once to find Sing All rows and unresolved decisions."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from music21 import pitch

from src.api.preprocess_chooser import _evidence_bars
from src.api.preprocess_evidence import trim_musicxml
from src.api.preprocess_sheet import _lane_layout_evidence, build_sheet_skeleton
from src.api.voice_parts import derived_lane_id, part_needs_split_signal, sheet_lane_counts
from src.musicxml.instrument_programs import resolve_part_role
from src.musicxml.parser import _summarize_weighted_pitch_range
from src.musicxml.hidden_notation import visible_notes


def _has_words(part: Mapping[str, Any]) -> bool:
    return bool(part.get("has_lyrics"))


def _row(part: Mapping[str, Any], *, source_part_id: str, split: bool = False,
         row_id: str | None = None, name: str | None = None,
         part_id: str | None = None, estimated_range: Mapping[str, Any] | None = None,
         ) -> dict[str, Any]:
    key = row_id or str(part.get("part_id") or "")
    has_words = split or _has_words(part)
    return {
        "rowId": key,
        "sourcePartId": source_part_id,
        "partName": str(part.get("part_name") or source_part_id),
        "partId": part_id if split else (part_id or key),
        "name": name or str(part.get("part_name") or key),
        "split": split,
        "hasWords": has_words,
        "note": None if has_words else "no_words",
        "voice": None,
        "voicePicked": "recommended",
        "pitchRange": dict(estimated_range or part.get("pitch_range") or {}),
    }


def _staff(note: Mapping[str, Any]) -> str:
    return str(note.get("staff") or "1")


def _range_for_lane(score: Mapping[str, Any], part_index: int, scope: str,
                    lane: Any, rank: int, *, shared: bool,
                    rows_in_pool: int, voice_id: str | None) -> dict[str, Any]:
    notes = [note for note in (visible_notes(score["parts"][part_index].get("notes")))
             if isinstance(note, dict) and not note.get("is_rest")
             and isinstance(note.get("pitch_midi"), (int, float))
             and _staff(note) == scope
             and (shared or str(note.get("voice") or "_default") == str(voice_id))]
    by_onset: dict[tuple[int, float], list[dict[str, Any]]] = {}
    for note in notes:
        key = (int(note.get("measure_number") or 0), float(note.get("offset_beats") or 0.0))
        by_onset.setdefault(key, []).append(note)
    weighted: list[tuple[float, float, str]] = []
    for group in by_onset.values():
        ordered = sorted(group, key=lambda item: float(item["pitch_midi"]), reverse=True)
        chosen = ordered[min(rank, len(ordered) - 1)]
        midi = float(chosen["pitch_midi"])
        weighted.append((midi, max(float(chosen.get("duration_beats") or 0.0), 0.001),
                         pitch.Pitch(midi=midi).nameWithOctave))
    return _summarize_weighted_pitch_range(weighted) or {}


def _lane_rows(score: Mapping[str, Any], part: Mapping[str, Any],
               part_index: int, scope: str, skeleton: Any,
               *, shared: bool) -> list[dict[str, Any]]:
    lanes = [lane for lane in skeleton.lanes if lane.scope_key == scope]
    signal_parts = (score.get("voice_part_signals") or {}).get("parts") or []
    signal = next((item for item in signal_parts if item.get("part_index") == part_index), {})
    voice_ids = signal.get("voice_part_id_to_source_voice_id") or {}
    pool_rank: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    for lane in lanes:
        pool = "shared" if shared else lane.source_voice_part_id
        rank = pool_rank.get(pool, 0)
        pool_rank[pool] = rank + 1
        voice_id = voice_ids.get(lane.source_voice_part_id)
        part_name = str(part.get("part_name") or part.get("part_id") or "")
        named_lines = tuple(
            name for name in ("Soprano", "Alto", "Tenor", "Bass")
            if re.search(rf"\b{name}\b", part_name, re.IGNORECASE)
        )
        if not named_lines:
            named_lines = (("Soprano", "Alto") if part_name.casefold() == "women"
                           else ("Tenor", "Bass") if part_name.casefold() == "men"
                           else ())
        name = (named_lines[len(rows)] if len(rows) < len(named_lines)
                else f"{part_name} · voice {len(rows) + 1}")
        row = _row(
            part, source_part_id=str(part.get("part_id") or ""), split=True,
            row_id=(f"{lane.part_id}:staff{scope}:"
                    f"{lane.source_voice_part_id}:slot{lane.slot}"), name=name,
            estimated_range=_range_for_lane(
                score, part_index, scope, lane, rank, shared=shared,
                rows_in_pool=len(lanes), voice_id=voice_id,
            ),
        )
        # The planner's own id for the lane this row becomes: the split matches on it.
        row["laneId"] = derived_lane_id(lane.part_index, lane.source_voice_part_id, lane.slot)
        rows.append(row)
    return rows


def quote_facts(score: Mapping[str, Any], summary: Mapping[str, Any],
                voicebanks: Sequence[Mapping[str, Any]], *,
                verse_number: str | None = None,
                evidence_max_chars: int = 400000) -> dict[str, Any]:
    """Build deterministic rows and the questions the quote call must answer."""
    del voicebanks  # voice compatibility belongs to the judgment stage.
    score_parts = score.get("parts") or []
    summary_parts = summary.get("parts") or []
    signals = score.get("voice_part_signals") or {}
    signal_by_index = {
        item.get("part_index"): item for item in signals.get("parts") or []
        if isinstance(item, dict)
    }
    selected_verse = str(score.get("selected_verse_number") or "")
    target_verse = str(verse_number or selected_verse)
    has_lyric_sources = bool(signals.get("has_lyric_sources", True))
    part_keys: dict[int, str | int] = {}
    staves_by_part: dict[str | int, list[dict[str, Any]]] = {}
    for index, (part, score_part) in enumerate(zip(summary_parts, score_parts)):
        if not isinstance(part, dict) or not isinstance(score_part, dict):
            continue
        key = part.get("raw_part_id") or score_part.get("raw_part_id") or index
        part_keys[index] = key
        staves_by_part.setdefault(key, []).append(part)
    roles = {
        key: resolve_part_role(
            has_lyrics=any(_has_words(staff) for staff in staves),
            instruments=(route for staff in staves for route in staff.get("instruments") or []),
        )
        for key, staves in staves_by_part.items()
    }
    rows: list[dict[str, Any]] = []
    open_staffs: list[dict[str, Any]] = []
    undecided_parts: dict[str | int, dict[str, Any]] = {}
    instruments: list[dict[str, Any]] = []
    seen_instruments: set[str] = set()
    notes: list[str] = []
    # Every part goes through the same split check below, whatever it is called or
    # however it came about.
    for index, key in part_keys.items():
        part = summary_parts[index]
        score_part = score_parts[index]
        if score_part.get("hidden"):
            continue
        role = roles[key]
        part_id = part.get("part_id")
        if role == "undecided":
            if key in undecided_parts:
                undecided_parts[key].setdefault("otherStaffPartIds", []).append(part_id)
            else:
                undecided_parts[key] = {"partId": part_id, "part": part}
        if role == "instrument":
            for route in part.get("instruments") or []:
                instrument_id = route.get("score_instrument_id")
                if (route.get("eligible_for_instrumental_midi") and not route.get("playback_preset")
                        and instrument_id not in seen_instruments):
                    seen_instruments.add(instrument_id)
                    instruments.append({"partId": part_id, "route": route})
            continue
        source_id = str(part.get("part_id") or "")
        if not part_needs_split_signal(signal_by_index.get(index, {}), has_lyric_sources):
            rows.append(_row(part, source_part_id=source_id))
            continue
        if not has_lyric_sources:
            notes.append(f"{source_id}:cannot_split_without_lyrics")
            continue
        context = {"target": {"part_id": score_part.get("part_id"), "verse_number": target_verse}}
        shared_skeleton = build_sheet_skeleton(score, context)
        separate_layouts: dict[tuple[int, str], str] = {}
        part_row_start = len(rows)
        part_staff_start = len(open_staffs)
        scopes = sorted({_staff(note) for note in visible_notes(score_part.get("notes"))
                         if isinstance(note, dict) and not note.get("is_rest")})
        for scope in scopes:
            counts = sheet_lane_counts(score, part_index=index, staff_scope=scope)
            shared = max(counts.peak, counts.real_voices)
            if counts.most <= shared:
                rows.extend(_lane_rows(score, part, index, scope, shared_skeleton, shared=True))
                continue
            separate_layouts[(index, scope)] = "separate"
            separate_skeleton = build_sheet_skeleton(score, context, lane_layouts=separate_layouts)
            candidate_rows = {
                "shared": _lane_rows(score, part, index, scope, shared_skeleton, shared=True),
                "separate": _lane_rows(score, part, index, scope, separate_skeleton, shared=False),
            }
            evidence = _lane_layout_evidence(score, index, scope, counts.peak,
                                             shared, counts.most)
            segments = [segment for segment in shared_skeleton.segments
                        if (segment.part_index, segment.scope_key) == (index, scope)]
            bars = _evidence_bars(score, segments)
            xml = trim_musicxml(score, [str(score_part.get("raw_part_id") or score_part.get("part_id"))],
                                bars) if bars else ""
            if len(xml) > evidence_max_chars:
                notes.append(f"{source_id}:cannot_split_evidence_too_large")
                del rows[part_row_start:]
                del open_staffs[part_staff_start:]
                break
            open_staffs.append({
                "key": f"{source_id}|{scope}", "sourcePartId": source_id,
                "staff": scope, "evidence": {**evidence, "score_xml": xml},
                "rows_if": candidate_rows,
            })
    return {
        "rows": rows, "open_staffs": open_staffs,
        "undecided_parts": list(undecided_parts.values()), "instruments": instruments,
        "notes": notes,
    }
