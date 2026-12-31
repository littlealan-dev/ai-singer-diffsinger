from __future__ import annotations

"""Tool definitions and dispatch for the MCP server."""

from dataclasses import dataclass
from typing import Any, Dict, List
import logging

from src.backend.app_help import APP_HELP_TOPICS
from src.mcp.handlers import HANDLERS
from src.mcp.logging_utils import summarize_payload


@dataclass(frozen=True)
class Tool:
    """Tool metadata describing schemas and documentation."""
    name: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Dict[str, Any]


_VOICE_SV_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Staff/voice identifier inside a measure.",
    "properties": {
        "staff": {"type": "string", "description": "MusicXML staff number."},
        "voice": {"type": "string", "description": "MusicXML voice number."},
    },
    "required": ["staff", "voice"],
    "additionalProperties": False,
}

_MEASURE_RANGE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Inclusive measure range.",
    "properties": {
        "start": {"type": "integer", "description": "Start measure number."},
        "end": {"type": "integer", "description": "End measure number."},
    },
    "required": ["start", "end"],
    "additionalProperties": False,
}

_VOICE_PART_REGION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Resolution status for a measure span in one target voice part.",
    "properties": {
        "status": {"type": "string", "description": "Region status (e.g., RESOLVED, NO_MUSIC)."},
        "start_measure": {"type": "integer", "description": "Start measure number."},
        "end_measure": {"type": "integer", "description": "End measure number."},
    },
    "required": ["status", "start_measure", "end_measure"],
    "additionalProperties": False,
}

_SOURCE_CANDIDATE_HINT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Suggested source lane for lyric propagation in a local section.",
    "properties": {
        "target_voice_part_id": {"type": "string", "description": "Target derived voice-part id."},
        "source_part_index": {"type": "integer", "description": "Source part index in parsed score."},
        "source_voice_part_id": {"type": "string", "description": "Source voice-part id."},
        "measure_start": {"type": "integer", "description": "Section start measure (inclusive)."},
        "measure_end": {"type": "integer", "description": "Section end measure (inclusive)."},
        "reason": {"type": "string", "description": "Why this source is suggested."},
    },
    "required": [
        "target_voice_part_id",
        "source_part_index",
        "source_voice_part_id",
        "measure_start",
        "measure_end",
        "reason",
    ],
    "additionalProperties": True,
}

_MEASURE_COVERAGE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Lyric/music coverage diagnostics for one measure.",
    "properties": {
        "measure_number": {"type": "integer", "description": "Measure number."},
        "has_music": {"type": "boolean", "description": "Whether target lane has non-rest notes."},
        "has_word_lyric": {"type": "boolean", "description": "Whether measure has at least one lexical lyric token."},
        "lexical_lyric_count": {"type": "integer", "description": "Count of lexical lyric notes in the measure."},
        "extension_count": {"type": "integer", "description": "Count of extension/slur '+' lyric notes."},
    },
    "required": [
        "measure_number",
        "has_music",
        "has_word_lyric",
        "lexical_lyric_count",
        "extension_count",
    ],
    "additionalProperties": True,
}

_LYRIC_VERSE_SUMMARY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Bounded lyric sample for one verse in one score part.",
    "properties": {
        "verse_number": {
            "type": "string",
            "description": "MusicXML lyric verse number.",
        },
        "sample": {
            "type": "array",
            "description": "First 20 non-rest, non-empty, non-extension lyric tokens in score order.",
            "items": {"type": "string"},
            "maxItems": 20,
        },
    },
    "required": ["verse_number", "sample"],
    "additionalProperties": False,
}

_LYRIC_SELECTION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Exact lyric-line identity used for later synthesis selection.",
    "properties": {
        "id": {"type": "string", "description": "Stable lyric-line identifier."},
        "number": {"type": "string", "description": "MusicXML lyric verse number."},
        "name": {"type": "string", "description": "MusicXML lyric name."},
        "sample": {
            "type": "array",
            "description": "Bounded lyric token sample for UI and planning context.",
            "items": {"type": "string"},
        },
        "is_generated_solfege": {
            "type": "boolean",
            "description": "Whether SightSinger generated this solfege lyric line.",
        },
    },
    "required": ["id", "number", "name"],
    "additionalProperties": False,
}

_SCORE_SUMMARY_PART_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Static metadata and lyric samples for one score part.",
    "properties": {
        "part_index": {"type": "integer", "description": "0-based score part index."},
        "part_id": {
            "type": "string",
            "description": "Exact parser-visible part ID used for public selection.",
        },
        "raw_part_id": {
            "type": "string",
            "description": "Backing raw MusicXML part ID for backend provenance; do not use as a selector.",
        },
        "part_name": {"type": ["string", "null"], "description": "MusicXML part name."},
        "has_lyrics": {"type": "boolean", "description": "Whether the part has lyric text."},
        "note_count": {"type": "integer", "description": "Count of non-rest notes."},
        "pitch_range": {
            "type": ["object", "null"],
            "description": (
                "Absolute pitch range plus duration-weighted P10/P50/P90 tessitura. "
                "Null when the part has no pitched sounding notes."
            ),
            "properties": {
                "lowest_midi": {"type": "number"},
                "highest_midi": {"type": "number"},
                "lowest_note": {"type": "string"},
                "highest_note": {"type": "string"},
                "tessitura_low_midi": {"type": "number"},
                "tessitura_center_midi": {"type": "number"},
                "tessitura_high_midi": {"type": "number"},
                "tessitura_low_note": {"type": "string"},
                "tessitura_center_note": {"type": "string"},
                "tessitura_high_note": {"type": "string"},
                "method": {"type": "string"},
            },
            "required": [
                "lowest_midi",
                "highest_midi",
                "lowest_note",
                "highest_note",
                "tessitura_low_midi",
                "tessitura_center_midi",
                "tessitura_high_midi",
                "tessitura_low_note",
                "tessitura_center_note",
                "tessitura_high_note",
                "method",
            ],
            "additionalProperties": False,
        },
        "lyric_verses": {
            "type": "array",
            "description": "Available lyric verses and their bounded initial samples.",
            "items": _LYRIC_VERSE_SUMMARY_SCHEMA,
        },
        "lyric_selections": {
            "type": "array",
            "description": "Exact selectable lyric lines for this parser-visible part.",
            "items": _LYRIC_SELECTION_SCHEMA,
        },
    },
    "required": [
        "part_index",
        "part_id",
        "raw_part_id",
        "part_name",
        "has_lyrics",
        "note_count",
        "pitch_range",
        "lyric_verses",
        "lyric_selections",
    ],
    "additionalProperties": False,
}

_SCORE_SUMMARY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Compact static score summary for UI and orchestration.",
    "properties": {
        "title": {"type": ["string", "null"]},
        "composer": {"type": ["string", "null"]},
        "lyricist": {"type": ["string", "null"]},
        "duration_seconds": {"type": "number"},
        "parts": {
            "type": "array",
            "items": _SCORE_SUMMARY_PART_SCHEMA,
        },
        "available_verses": {
            "type": "array",
            "items": {"type": "string"},
        },
        "selected_verse_number": {"type": ["string", "null"]},
    },
    "required": [
        "title",
        "composer",
        "lyricist",
        "duration_seconds",
        "parts",
        "available_verses",
    ],
    "additionalProperties": True,
}

_VOICE_PART_SIGNAL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Voice-part planning signals for one score part.",
    "properties": {
        "part_index": {"type": "integer", "description": "0-based part index in parsed score."},
        "part_id": {"type": ["string", "null"], "description": "MusicXML part id when available."},
        "part_name": {"type": ["string", "null"], "description": "Part name from MusicXML when available."},
        "multi_voice_part": {"type": "boolean", "description": "True if part contains multiple lanes/voices."},
        "missing_lyric_voice_parts": {
            "type": "array",
            "description": "Voice-part ids in this part that have music but missing lexical lyrics.",
            "items": {"type": "string"},
        },
        "lyric_source_candidates": {
            "type": "array",
            "description": "Global source candidates that can donate lyrics.",
            "items": {
                "type": "object",
                "properties": {
                    "part_index": {"type": "integer"},
                    "part_id": {"type": ["string", "null"]},
                    "part_name": {"type": ["string", "null"]},
                    "voice_part_id": {"type": "string"},
                },
                "required": ["part_index", "voice_part_id"],
                "additionalProperties": True,
            },
        },
        "measure_lyric_coverage": {
            "type": "object",
            "description": "Per-target-voice-part measure lyric coverage.",
            "additionalProperties": {
                "type": "array",
                "items": _MEASURE_COVERAGE_SCHEMA,
            },
        },
        "voice_part_measure_spans": {
            "type": "object",
            "description": "Contiguous measure ranges containing notes for each voice-part id.",
            "additionalProperties": {
                "type": "array",
                "items": _MEASURE_RANGE_SCHEMA,
            },
        },
        "voice_part_id_to_source_voice_id": {
            "type": "object",
            "description": "Mapping from normalized voice-part id to original MusicXML voice id.",
            "additionalProperties": {"type": "string"},
        },
        "source_candidate_hints": {
            "type": "array",
            "description": "Section-level source recommendations.",
            "items": _SOURCE_CANDIDATE_HINT_SCHEMA,
        },
        "part_region_indices": {
            "type": "object",
            "description": "Computed structural regions for split/copy decisions.",
            "properties": {
                "part_span": {
                    "type": "object",
                    "properties": {
                        "start_measure": {"type": "integer"},
                        "end_measure": {"type": "integer"},
                    },
                    "required": ["start_measure", "end_measure"],
                    "additionalProperties": False,
                },
                "chord_regions": {"type": "array", "items": _MEASURE_RANGE_SCHEMA},
                "default_voice_regions": {"type": "array", "items": _MEASURE_RANGE_SCHEMA},
                "target_resolution_by_voice_part": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "array",
                        "items": _VOICE_PART_REGION_SCHEMA,
                    },
                },
            },
            "required": ["part_span", "chord_regions", "default_voice_regions", "target_resolution_by_voice_part"],
            "additionalProperties": False,
        },
        "verse_number": {"type": ["integer", "null"], "description": "Normalized selected verse number."},
    },
    "required": [
        "part_index",
        "part_id",
        "part_name",
        "multi_voice_part",
        "missing_lyric_voice_parts",
        "lyric_source_candidates",
        "measure_lyric_coverage",
        "voice_part_measure_spans",
        "voice_part_id_to_source_voice_id",
        "source_candidate_hints",
        "part_region_indices",
        "verse_number",
    ],
    "additionalProperties": False,
}

_FULL_SCORE_ANALYSIS_PART_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Full score analysis for one part used by planner/preflight checks.",
    "properties": {
        "part_index": {"type": "integer"},
        "part_id": {"type": ["string", "null"]},
        "part_name": {"type": ["string", "null"]},
        "voice_parts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "voice_part_id": {"type": "string"},
                    "source_voice_id": {"type": "string"},
                    "has_notes": {"type": "boolean"},
                    "has_word_lyrics": {"type": "boolean"},
                },
                "required": ["voice_part_id", "source_voice_id"],
                "additionalProperties": True,
            },
        },
        "measure_lyric_coverage": {
            "type": "object",
            "additionalProperties": {"type": "array", "items": _MEASURE_COVERAGE_SCHEMA},
        },
        "voice_part_measure_spans": {
            "type": "object",
            "additionalProperties": {"type": "array", "items": _MEASURE_RANGE_SCHEMA},
        },
        "voice_part_id_to_source_voice_id": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        "section_source_candidate_hints": {
            "type": "array",
            "items": _SOURCE_CANDIDATE_HINT_SCHEMA,
        },
        "part_region_indices": {"type": "object", "additionalProperties": True},
    },
    "required": [
        "part_index",
        "part_id",
        "part_name",
        "voice_parts",
        "measure_lyric_coverage",
        "voice_part_measure_spans",
        "voice_part_id_to_source_voice_id",
        "section_source_candidate_hints",
        "part_region_indices",
    ],
    "additionalProperties": False,
}

_PREPROCESS_PLAN_VOICE_REF_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Reference to a specific lane in parsed score analysis.",
    "properties": {
        "part_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Exact parser-visible score_summary.parts[].part_id for the source lane. "
                "Do not use part_name, raw_part_id, or a positional index."
            ),
        },
        "voice_part_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Normalized lane id within part_id (e.g., soprano/alto/voice part 1). "
                "Must match available voice_part_signals for that part."
            ),
        },
    },
    "required": ["part_id", "voice_part_id"],
    "additionalProperties": False,
}

_PREPROCESS_PLAN_SECTION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": (
        "Contiguous inclusive measure range with explicit derive/rest behavior. "
        "The sections of a target must cover each bar of its source part once, in order, and no other bar. "
        "For mode=derive, melody_source creates or replaces note events and must "
        "be paired with lyric_source because melody executors clear copied lyrics "
        "before applying explicit lyric propagation."
    ),
    "properties": {
        "start_measure": {
            "type": "integer",
            "minimum": 0,
            "description": "Inclusive start measure number for this section.",
        },
        "end_measure": {
            "type": "integer",
            "minimum": 0,
            "description": "Inclusive end measure number for this section.",
        },
        "mode": {
            "type": "string",
            "enum": ["derive", "rest"],
            "description": (
                "derive=materialize notes/lyrics from sources; "
                "rest=force this range to silence (no melody/lyric sources allowed)."
            ),
        },
        "decision_type": {
            "type": "string",
            "enum": [
                "EXTRACT_FROM_VOICE",
                "SPLIT_CHORDS_SELECT_NOTES",
                "COPY_UNISON_SECTION",
                "INSERT_RESTS",
                "DROP_NOTES_IF_NEEDED",
            ],
            "description": (
                "Planner intent tag for auditability. "
                "Choose the best matching extraction/copy/rest behavior for this section."
            ),
        },
        "method": {
            "type": "string",
            "enum": ["trivial", "ranked"],
            "default": "trivial",
            "description": (
                "Chord note selection strategy for SPLIT_CHORDS_SELECT_NOTES. "
                "ranked = deterministic top-down rank selection using rank_index. "
                "trivial = deterministic rank mapping when chord note count matches "
                "detected voice-part count (highest note -> highest voice part, etc.). "
                "If that equality does not hold, preflight fails and planner must "
                "explicitly switch method."
            ),
        },
        "rank_index": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "For method=ranked, 0 means highest note, 1 means second-highest, "
                "2 means third-highest, and so on."
            ),
        },
        "rank_fallback": {
            "type": "string",
            "enum": ["greedy", "skip"],
            "description": (
                "For method=ranked, behavior when a chord of two or more notes has no note "
                "at the requested rank: greedy = use the nearest available lower rank; "
                "skip = emit no note at that onset. A single note follows "
                "split_shared_note_policy instead."
            ),
        },
        "split_shared_note_policy": {
            "type": "string",
            "enum": ["duplicate_to_all", "assign_primary_only"],
            "description": (
                "Optional, for method=ranked SPLIT_CHORDS_SELECT_NOTES sections: who sings a "
                "single note (unison) in these measures, overriding the target's policy. "
                "duplicate_to_all = every lane; assign_primary_only = only the top lane."
            ),
        },
        "melody_source": {
            **_PREPROCESS_PLAN_VOICE_REF_SCHEMA,
            "description": (
                "Source lane for note events. Required for derive sections when target "
                "section has no usable notes or explicit melody replacement is needed. "
                "If present, lyric_source is also required for the same section; "
                "copied/split note events do not retain source lyrics automatically."
            ),
        },
        "lyric_source": {
            **_PREPROCESS_PLAN_VOICE_REF_SCHEMA,
            "description": (
                "Source lane for lyric tokens. Required for every derive section that "
                "has melody_source. For lyric-only propagation, ensure target already "
                "has singable notes in this section. Must not use SightSinger-generated "
                "solfege lyrics; those are post-preprocess output and preflight lint "
                "rejects them as lyric_source."
            ),
        },
        "lyric_strategy": {
            "type": "string",
            "enum": ["strict_onset", "overlap_best_match", "syllable_flow"],
            "description": (
                "Alignment strategy for lyric copy: strict_onset for tight onsets; "
                "overlap_best_match for shifted rhythms; syllable_flow for phrase continuity."
            ),
        },
        "lyric_policy": {
            "type": "string",
            "enum": ["fill_missing_only", "replace_all", "preserve_existing"],
            "description": (
                "Write policy for target lyrics: fill_missing_only (default), "
                "replace_all (overwrite), preserve_existing (do not overwrite)."
            ),
        },
    },
    "required": ["start_measure", "end_measure", "mode"],
    "additionalProperties": False,
}

_PREPROCESS_PLAN_REQUEST_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": (
        "Top-level full-song preprocess plan. Each target defines an existing source, "
        "an executor-owned output lane operation, and timeline sections."
    ),
    "properties": {
        "targets": {
            "type": "array",
            "minItems": 1,
            "description": "List of derived outputs. Targets may share a source when their output lanes are distinct.",
            "items": {
                "type": "object",
                "description": "Plan entry for one derived output lane.",
                "properties": {
                    "source": {
                        **_PREPROCESS_PLAN_VOICE_REF_SCHEMA,
                        "description": "Existing parser source lane. Never invent a source voice_part_id.",
                    },
                    "output": {
                        "type": "object",
                        "description": "Executor-owned derived lane operation. Do not provide a name, ordinal, or MusicXML id.",
                        "properties": {
                            "mode": {
                                "type": "string",
                                "enum": ["append_new_derived_lane", "update_existing_derived_lane"],
                            },
                            "derived_lane_id": {"type": "string"},
                        },
                        "required": ["mode"],
                        "additionalProperties": False,
                    },
                    "split_coverage": {
                        "type": "string",
                        "enum": ["complete", "selective"],
                        "description": "complete requires simultaneous source notes to be covered by distinct outputs; selective prepares only requested ranks.",
                    },
                    "sections": {
                        "type": "array",
                        "minItems": 1,
                        "description": (
                            "Measure sections covering each bar of the source part once, and no other bar."
                        ),
                        "items": _PREPROCESS_PLAN_SECTION_SCHEMA,
                    },
                    "verse_number": {
                        "type": ["integer", "string", "null"],
                        "description": (
                            "Optional verse selector for lyric extraction (e.g., 1, 2)."
                        ),
                    },
                    "copy_all_verses": {
                        "type": "boolean",
                        "description": (
                            "If true, preserve/copy all verse lines instead of a single verse."
                        ),
                    },
                    "split_shared_note_policy": {
                        "type": "string",
                        "enum": ["duplicate_to_all", "assign_primary_only"],
                        "description": (
                            "Policy for shared/chord notes when splitting lanes: "
                            "duplicate_to_all duplicates shared notes; "
                            "assign_primary_only keeps shared notes only in primary lane."
                        ),
                    },
                    "confidence": {
                        "type": ["number", "string", "null"],
                        "description": "Optional planner confidence marker (metadata only).",
                    },
                    "notes": {
                        "type": ["string", "null"],
                        "description": "Optional planner notes for debugging/audit.",
                    },
                },
                "required": ["source", "output", "split_coverage", "sections"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["targets"],
    "additionalProperties": False,
}

_PARSE_SCORE_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Parsed score payload with summary and voice-part analysis signals.",
    "properties": {
        "title": {"type": ["string", "null"], "description": "Score title when available."},
        "tempos": {
            "type": "array",
            "description": "Tempo map entries from MusicXML.",
            "items": {"type": "object", "additionalProperties": True},
        },
        "parts": {
            "type": "array",
            "description": "Parsed score parts with notes/rests.",
            "items": {"type": "object", "additionalProperties": True},
        },
        "structure": {
            "type": "object",
            "description": "Repeat/endings/jump placeholders.",
            "properties": {
                "repeats": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
                "endings": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
                "jumps": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            },
            "required": ["repeats", "endings", "jumps"],
            "additionalProperties": False,
        },
        "score_summary": {
            **_SCORE_SUMMARY_SCHEMA,
        },
        "source_musicxml_path": {
            "type": "string",
            "description": "Absolute source MusicXML path resolved by backend.",
        },
        "voice_part_signals": {
            "type": "object",
            "description": "Planner-oriented multi-voice analysis, preflight hints, and section diagnostics.",
            "properties": {
                "analysis_version": {"type": "string", "description": "Signal schema version."},
                "requested_verse_number": {
                    "type": ["integer", "null"],
                    "description": "Normalized requested verse number.",
                },
                "has_multi_voice_parts": {
                    "type": "boolean",
                    "description": "True when at least one part contains multiple voice lanes.",
                },
                "has_missing_lyric_voice_parts": {
                    "type": "boolean",
                    "description": "True when at least one lane has notes with missing lexical lyrics.",
                },
                "has_lyric_sources": {
                    "type": "boolean",
                    "description": "True when some voice in the score has lyrics, other than generated solfege, that a split could copy.",
                },
                "parts": {
                    "type": "array",
                    "description": "Per-part planning signal objects.",
                    "items": _VOICE_PART_SIGNAL_SCHEMA,
                },
                "full_score_analysis": {
                    "type": "object",
                    "description": "Full static score analysis used by planning/preflight checks.",
                    "properties": {
                        "parts": {"type": "array", "items": _FULL_SCORE_ANALYSIS_PART_SCHEMA},
                        "status_taxonomy": {
                            "type": "array",
                            "description": "Allowed status values used by the line-preparation workflow.",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["parts", "status_taxonomy"],
                    "additionalProperties": False,
                },
                "measure_staff_voice_map": {
                    "type": "array",
                    "description": "MusicXML measure-level staff/voice presence and lyric attachment.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": ["string", "null"]},
                            "part_name": {"type": ["string", "null"]},
                            "measures": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "measure_number": {"type": "string"},
                                        "all_svs": {"type": "array", "items": _VOICE_SV_SCHEMA},
                                        "lyric_svs": {"type": "array", "items": _VOICE_SV_SCHEMA},
                                    },
                                    "required": ["measure_number", "all_svs", "lyric_svs"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["part_id", "part_name", "measures"],
                        "additionalProperties": False,
                    },
                },
                "measure_annotations": {
                    "type": "array",
                    "description": "Measure-level direction words used as phrase/section hints.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": ["string", "null"]},
                            "part_name": {"type": ["string", "null"]},
                            "measures": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "measure_number": {"type": "string"},
                                        "directions": {"type": "array", "items": {"type": "string"}},
                                        "direction_entries": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "text": {"type": "string"},
                                                    "staff": {"type": ["string", "null"]},
                                                    "voice": {"type": ["string", "null"]},
                                                    "placement": {"type": ["string", "null"]},
                                                    "offset_divisions": {"type": ["string", "null"]},
                                                },
                                                "required": ["text", "staff", "voice", "placement", "offset_divisions"],
                                                "additionalProperties": False,
                                            },
                                        },
                                    },
                                    "required": ["measure_number", "directions", "direction_entries"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["part_id", "part_name", "measures"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "analysis_version",
                "requested_verse_number",
                "has_multi_voice_parts",
                "has_missing_lyric_voice_parts",
                "parts",
                "full_score_analysis",
                "measure_staff_voice_map",
                "measure_annotations",
            ],
            "additionalProperties": False,
        },
        "requested_part_id": {
            "type": ["string", "null"],
            "description": "Echoed optional parse request argument.",
        },
        "requested_part_index": {
            "type": ["integer", "null"],
            "description": "Echoed optional parse request argument.",
        },
        "selected_verse_number": {
            "type": ["string", "null"],
            "description": (
                "Effective verse selection used by parser. "
                "If verse_number input is omitted, this is the deterministic default "
                "(first available verse)."
            ),
        },
    },
    "required": [
        "title",
        "tempos",
        "parts",
        "structure",
        "score_summary",
        "source_musicxml_path",
        "voice_part_signals",
        "selected_verse_number",
    ],
    "additionalProperties": True,
}

_PREPROCESS_RULE_ENTRY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Structured preflight or postflight issue entry emitted by preprocess validation.",
    "properties": {
        "rule": {"type": "string", "description": "Machine-readable rule code."},
        "rule_name": {"type": "string", "description": "Human-readable rule title."},
        "rule_definition": {"type": "string", "description": "Canonical rule definition."},
        "fail_condition": {"type": "string", "description": "Condition that caused this rule to trigger."},
        "suggestion": {"type": "string", "description": "Suggested repair strategy for the planner."},
        "rule_severity": {
            "type": "string",
            "description": "Priority bucket for selection logic (for example P0, P1, or P2).",
        },
        "rule_domain": {
            "type": "string",
            "description": "Issue domain such as STRUCTURAL or LYRIC.",
        },
        "message": {"type": "string", "description": "Concrete rendered message for this issue."},
        "failing_attributes": {
            "type": "object",
            "description": "Structured dynamic values that explain why the rule failed.",
            "additionalProperties": True,
        },
        "impacted_measures": {
            "type": "array",
            "description": "Flattened impacted measure numbers for ranking and UI hints.",
            "items": {"type": "integer"},
        },
        "impacted_ranges": {
            "type": "array",
            "description": "Inclusive impacted measure ranges for section-level repair targeting.",
            "items": _MEASURE_RANGE_SCHEMA,
        },
    },
    "required": ["rule"],
    "additionalProperties": True,
}

_PREPROCESS_WARNING_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Non-blocking preprocess warning entry.",
    "properties": {
        "code": {"type": "string", "description": "Warning code."},
        "message": {"type": "string", "description": "Rendered warning text."},
        "rule_metadata": _PREPROCESS_RULE_ENTRY_SCHEMA,
    },
    "required": ["code", "message"],
    "additionalProperties": True,
}

_PREPROCESS_VALIDATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Aggregate lyric/structure validation metrics for the current preprocess candidate.",
    "properties": {
        "lyric_coverage_ratio": {
            "type": "number",
            "description": "Overall lyric-token coverage across target sung notes.",
        },
        "word_lyric_coverage_ratio": {
            "type": "number",
            "description": "Coverage ratio counting only lexical word lyrics, excluding '+' extensions.",
        },
        "extension_lyric_ratio": {
            "type": "number",
            "description": "Fraction of target sung notes using extension '+' lyrics.",
        },
        "word_lyric_note_count": {
            "type": "integer",
            "description": "Count of target notes that received lexical word lyrics.",
        },
        "extension_lyric_note_count": {
            "type": "integer",
            "description": "Count of target notes that received extension '+' lyrics.",
        },
        "source_word_lyric_note_count": {
            "type": "integer",
            "description": "Count of lexical word lyrics available from the selected source lane(s).",
        },
        "source_alignment_ratio": {
            "type": "number",
            "description": "Alignment ratio between source lyric candidates and mapped target notes.",
        },
        "missing_lyric_sung_note_count": {
            "type": "integer",
            "description": "Count of sung target notes still missing lyrics after propagation.",
        },
        "lyric_exempt_note_count": {
            "type": "integer",
            "description": "Count of target notes intentionally exempted from lyric coverage checks.",
        },
        "unresolved_measures": {
            "type": "array",
            "description": "Measure numbers still containing unresolved lyric issues.",
            "items": {"type": "integer"},
        },
        "structural": {
            "type": "object",
            "description": "Structural singability diagnostics for the candidate lane.",
            "properties": {
                "hard_fail": {
                    "type": "boolean",
                    "description": "True if the candidate is structurally invalid for monophonic synthesis.",
                },
                "max_simultaneous_notes": {
                    "type": "integer",
                    "description": "Maximum simultaneous non-rest note count in the target lane.",
                },
                "simultaneous_conflict_count": {
                    "type": "integer",
                    "description": "Count of simultaneous-onset conflicts in the target lane.",
                },
                "overlap_conflict_count": {
                    "type": "integer",
                    "description": "Count of overlapping-note conflicts in the target lane.",
                },
                "structural_unresolved_measures": {
                    "type": "array",
                    "description": "Measure numbers with structural conflicts.",
                    "items": {"type": "integer"},
                },
            },
            "additionalProperties": True,
        },
    },
    "additionalProperties": True,
}

_PREPROCESS_SECTION_RESULT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Per-section execution summary for a preprocess target.",
    "properties": {
        "section_mode": {"type": "string", "description": "Resolved section mode such as derive or rest."},
        "decision_type": {"type": "string", "description": "Planner decision type used for this section."},
        "method": {"type": "string", "description": "Selection method used for this section."},
        "start_measure": {"type": "integer", "description": "Inclusive section start measure."},
        "end_measure": {"type": "integer", "description": "Inclusive section end measure."},
        "copied_note_count": {"type": "integer", "description": "Number of notes copied/materialized for this section."},
        "copied_lyric_count": {"type": "integer", "description": "Number of lyric tokens copied for this section."},
        "copied_word_lyric_count": {"type": "integer", "description": "Number of lexical word lyrics copied for this section."},
        "copied_extension_lyric_count": {"type": "integer", "description": "Number of '+' extension lyrics copied for this section."},
        "missing_lyric_sung_note_count": {"type": "integer", "description": "Remaining missing-lyric sung notes in this section."},
        "source_lyric_candidates_count": {"type": "integer", "description": "Number of source lyric candidates seen in this section."},
        "mapped_source_lyrics_count": {"type": "integer", "description": "Number of source lyrics successfully mapped to target notes."},
        "dropped_source_lyrics_count": {"type": "integer", "description": "Number of source lyrics that could not be mapped."},
        "dropped_source_lyrics": {
            "type": "array",
            "description": "Dropped source lyric details for debugging.",
            "items": {"type": "object", "additionalProperties": True},
        },
    },
    "additionalProperties": True,
}

_PREPROCESS_REVIEW_MATERIALIZATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Deferred materialization payload used by the orchestrator to finalize the selected review candidate.",
    "properties": {
        "score": {
            "type": "object",
            "description": "In-memory score payload for the candidate before final artifact materialization.",
        },
        "part_index": {
            "type": "integer",
            "description": "Source part index from which the derived target was built.",
        },
        "target_voice_part_id": {
            "type": "string",
            "description": "Target voice-part id for the candidate being materialized.",
        },
        "source_voice_part_id": {
            "type": ["string", "null"],
            "description": "Primary source voice-part id used for the candidate when available.",
        },
        "source_part_index": {
            "type": ["integer", "null"],
            "description": "Primary source part index used for the candidate when available.",
        },
        "transformed_part": {
            "type": "object",
            "description": "Derived MusicXML part payload that will be appended/materialized if selected.",
            "additionalProperties": True,
        },
        "propagated": {
            "type": "boolean",
            "description": "True if lyric/note propagation succeeded enough to build a review candidate.",
        },
        "status": {
            "type": "string",
            "description": "Deferred candidate status before final materialization, typically ready.",
        },
        "warnings": {
            "type": "array",
            "description": "Warning list that should be preserved when materialized.",
            "items": _PREPROCESS_WARNING_SCHEMA,
        },
        "validation": _PREPROCESS_VALIDATION_SCHEMA,
        "source_musicxml_path": {
            "type": ["string", "null"],
            "description": "Current source MusicXML path backing this candidate before final materialization.",
        },
        "target_source_voice_id": {
            "type": ["string", "null"],
            "description": "Original MusicXML voice id associated with the target lane when available.",
        },
        "metadata": {
            "type": "object",
            "description": "Auxiliary planner/execution metadata to preserve at finalization time.",
            "additionalProperties": True,
        },
    },
    "required": ["score", "part_index", "target_voice_part_id", "transformed_part", "status"],
    "additionalProperties": True,
}

_PREPROCESS_TARGET_RESULT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Per-target preprocess result for one derived target in a multi-target attempt.",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["ready", "ready_with_warnings", "action_required", "error"],
            "description": "Target-local preprocess status.",
        },
        "action": {
            "type": ["string", "null"],
            "description": "Target-local action code when status=action_required.",
        },
        "code": {
            "type": ["string", "null"],
            "description": "Machine-readable target-local code when available.",
        },
        "message": {
            "type": ["string", "null"],
            "description": "Target-local summary message.",
        },
        "part_index": {
            "type": ["integer", "null"],
            "description": "Source part index for this target.",
        },
        "target_voice_part_id": {
            "type": ["string", "null"],
            "description": "Target voice-part id for this target result.",
        },
        "derived_lane": {
            "type": ["object", "null"],
            "description": "Executor-owned identity for the derived output lane, including its stable derived_lane_id.",
            "additionalProperties": True,
        },
        "transform_id": {
            "type": ["string", "null"],
            "description": "Transform id for this target when materialized or reconstructed.",
        },
        "appended_part_ref": {
            "type": ["object", "null"],
            "description": "Derived MusicXML part reference for this target when exported.",
            "additionalProperties": True,
        },
        "hidden_default_lane": {
            "type": "boolean",
            "description": "True if this target is a hidden helper/default lane, not a visible exported derived part.",
        },
        "visible": {
            "type": "boolean",
            "description": "True if this target contributes to the visible user-reviewable derived output.",
        },
        "review_required": {
            "type": "boolean",
            "description": "True if this target still requires user review.",
        },
        "structurally_valid": {
            "type": "boolean",
            "description": "True if this target is free of structural P0 issues.",
        },
        "quality_class": {
            "type": "integer",
            "enum": [1, 2, 3],
            "description": "Target-local quality class: 1=has P1, 2=only P2, 3=no remaining issues.",
        },
        "structural_p1_measures": {
            "type": "integer",
            "description": "Count of impacted structural P1 measures for this target.",
        },
        "lyric_p1_measures": {
            "type": "integer",
            "description": "Count of impacted lyric P1 measures for this target.",
        },
        "p2_measures": {
            "type": "integer",
            "description": "Count of impacted P2 measures for this target.",
        },
        "issues": {
            "type": "array",
            "description": "Normalized issue list for this target only.",
            "items": _PREPROCESS_RULE_ENTRY_SCHEMA,
        },
        "validation": _PREPROCESS_VALIDATION_SCHEMA,
        "warnings": {
            "type": "array",
            "description": "Non-blocking warnings for this target.",
            "items": _PREPROCESS_WARNING_SCHEMA,
        },
        "section_results": {
            "type": "array",
            "description": "Per-section execution summaries for this target.",
            "items": _PREPROCESS_SECTION_RESULT_SCHEMA,
        },
        "failing_ranges": {
            "type": "array",
            "description": "Inclusive unresolved ranges for this target.",
            "items": _MEASURE_RANGE_SCHEMA,
        },
        "failed_validation_rules": {
            "type": "array",
            "description": "Structured target-local validation failures.",
            "items": _PREPROCESS_RULE_ENTRY_SCHEMA,
        },
        "modified_musicxml_path": {
            "type": ["string", "null"],
            "description": "Derived MusicXML artifact path after this target was materialized, when available.",
        },
    },
    "required": ["status", "visible", "structurally_valid", "quality_class", "issues"],
    "additionalProperties": True,
}

_PREPROCESS_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Result payload for preprocess_voice_parts, including ready, warning, review-required, and error states.",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["ready", "ready_with_warnings", "action_required", "error"],
            "description": (
                "Line-preparation status. "
                "ready=transformed score is valid for synthesis; "
                "ready_with_warnings=usable but has non-blocking warnings; "
                "action_required=planner/user must review or change selection; "
                "error=line preparation failed."
            ),
        },
        "score": {
            "type": "object",
            "description": "Transformed score payload when the candidate has been finalized/materialized.",
        },
        "part_index": {
            "type": "integer",
            "description": "Resolved target part index for the primary derived target.",
        },
        "target_voice_part": {
            "type": "string",
            "description": "Target voice-part id for the primary candidate when relevant.",
        },
        "modified_musicxml_path": {
            "type": ["string", "null"],
            "description": "Derived MusicXML artifact path when a candidate was materialized.",
        },
        "warnings": {
            "type": "array",
            "description": "Non-blocking warnings attached to a usable candidate.",
            "items": _PREPROCESS_WARNING_SCHEMA,
        },
        "validation": _PREPROCESS_VALIDATION_SCHEMA,
        "section_results": {
            "type": "array",
            "description": "Per-section execution summaries for the primary target.",
            "items": _PREPROCESS_SECTION_RESULT_SCHEMA,
        },
        "failing_ranges": {
            "type": "array",
            "description": "Inclusive measure ranges that remain unresolved after this attempt.",
            "items": _MEASURE_RANGE_SCHEMA,
        },
        "failed_validation_rules": {
            "type": "array",
            "description": "Structured postflight validation failures for this attempt.",
            "items": _PREPROCESS_RULE_ENTRY_SCHEMA,
        },
        "lint_findings": {
            "type": "array",
            "description": "Structured preflight lint findings when the plan is invalid before execution.",
            "items": _PREPROCESS_RULE_ENTRY_SCHEMA,
        },
        "action": {
            "type": "string",
            "description": "Action code when status=action_required.",
        },
        "code": {
            "type": "string",
            "description": "Machine-readable action/error code aligned with status/action.",
        },
        "message": {
            "type": "string",
            "description": "Human-readable summary of the line-preparation outcome.",
        },
        "reason": {
            "type": ["string", "null"],
            "description": "Optional machine-readable reason describing why action is required.",
        },
        "phase": {
            "type": ["string", "null"],
            "description": "Repair phase for action-required preprocess results.",
        },
        "failure_origin": {
            "type": ["string", "null"],
            "description": "Whether a failure came from the submitted plan or executor materialization.",
        },
        "repair_scope": {
            "type": ["object", "null"],
            "description": "Scope that may change in a replacement full-song plan after a preflight lint failure.",
            "additionalProperties": True,
        },
        "findings": {
            "type": "array",
            "description": "Structured executor postflight findings when derived-lane materialization fails.",
            "items": {"type": "object", "additionalProperties": True},
        },
        "diagnostics": {
            "type": "object",
            "description": "Additional structured diagnostics for planner/debug use.",
            "additionalProperties": True,
        },
        "review_materialization": _PREPROCESS_REVIEW_MATERIALIZATION_SCHEMA,
        "targets": {
            "type": "array",
            "description": (
                "Per-target preprocess results for the attempt. "
                "Quality, issues, and visibility must be interpreted per target; "
                "hidden helper lanes may be present but should not drive user-facing candidate quality."
            ),
            "items": _PREPROCESS_TARGET_RESULT_SCHEMA,
        },
    },
    "required": ["status"],
    "additionalProperties": True,
}

_SAVE_AUDIO_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Serialized audio artifact produced by save_audio.",
    "properties": {
        "audio_base64": {
            "type": "string",
            "description": "Base64-encoded bytes of the rendered audio file.",
        },
        "duration_seconds": {
            "type": "number",
            "description": "Audio duration in seconds.",
        },
        "sample_rate": {
            "type": "integer",
            "description": "Final audio sample rate in Hz.",
        },
    },
    "required": ["audio_base64", "duration_seconds", "sample_rate"],
    "additionalProperties": False,
}

_SYNTH_FAILED_RULE_SCHEMA: Dict[str, Any] = {
    "type": "string",
    "description": "Exact synth preflight validation rule that failed.",
    "enum": [
        "complexity_signal.multi_voice_part",
        "complexity_signal.missing_lyric_voice_parts",
        "derived_detection.index_delta_not_met",
        "derived_detection.transform_metadata_not_found",
        "derived_detection.derived_target_not_selected_after_preprocess",
        "complexity_signal.parts_missing",
        "complexity_signal.target_part_signal_missing",
        "input_validation.part_index_out_of_range",
        "verse_lock.requested_verse_differs_from_selected_verse",
        "workflow_restart.reparse_and_repreprocess_required",
        "resource_limit.score_duration_exceeds_maximum",
    ],
}

_SYNTH_ACTION_REQUIRED_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Action-required synth response emitted when the selected singing line must be prepared or timing constraints fail.",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["action_required"],
            "description": "Non-success synth result requiring planner or user action.",
        },
        "action": {
            "type": "string",
            "enum": [
                "preprocessing_required",
                "infeasible_anchor_budget",
                "synthesis_duration_limit_exceeded",
            ],
            "description": (
                "Action key for deterministic handling. "
                "preprocessing_required means the selected singing line must be prepared with preprocess_voice_parts first. "
                "infeasible_anchor_budget means timing constraints cannot be satisfied. "
                "synthesis_duration_limit_exceeded means the score is too long for one render."
            ),
        },
        "code": {
            "type": "string",
            "enum": [
                "preprocessing_required",
                "infeasible_anchor_budget",
                "synthesis_duration_limit_exceeded",
            ],
            "description": "Machine-readable code aligned with action.",
        },
        "reason": {
            "type": "string",
            "enum": [
                "complex_score_multi_voice_and_missing_lyrics_without_derived_target",
                "complex_score_multi_voice_without_derived_target",
                "complex_score_missing_lyrics_without_derived_target",
                "preprocessed_score_without_derived_target_selection",
                "complexity_signal_unavailable_without_derived_target",
                "target_part_not_found_for_preflight",
                "verse_change_requires_repreprocess",
                "estimated_duration_exceeds_limit",
            ],
            "description": "Specific preflight reason explaining why synthesis cannot proceed yet.",
        },
        "message": {
            "type": "string",
            "description": "Human-readable explanation or next-step guidance.",
        },
        "failed_validation_rules": {
            "type": "array",
            "description": "Exact synth preflight validation rules that failed.",
            "items": _SYNTH_FAILED_RULE_SCHEMA,
        },
        "diagnostics": {
            "type": "object",
            "description": "Structured debug context for failed synth preflight checks.",
            "additionalProperties": True,
        },
    },
    "required": ["status", "action", "code", "message"],
    "additionalProperties": True,
}

_SYNTH_SUCCESS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Successful synth output containing rendered waveform data.",
    "properties": {
        "waveform": {
            "type": "array",
            "description": "Synthesized PCM waveform samples as float values.",
            "items": {"type": "number"},
        },
        "sample_rate": {
            "type": "integer",
            "description": "Audio sample rate in Hz.",
        },
        "duration_seconds": {
            "type": "number",
            "description": "Rendered audio duration in seconds.",
        },
    },
    "required": ["waveform", "sample_rate", "duration_seconds"],
    "additionalProperties": False,
}

_SYNTH_OUTPUT_SCHEMA: Dict[str, Any] = {
    "description": "Synth output, either a successful waveform payload or an action_required preflight result.",
    "oneOf": [_SYNTH_SUCCESS_SCHEMA, _SYNTH_ACTION_REQUIRED_SCHEMA],
}

_VOICEBANK_ENTRY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Single voicebank discovered by the backend.",
    "properties": {
        "id": {"type": "string", "description": "Stable voicebank id used in synth requests."},
        "name": {"type": "string", "description": "Human-readable voicebank name."},
        "path": {"type": "string", "description": "Filesystem path to the voicebank directory."},
    },
    "required": ["id", "name", "path"],
    "additionalProperties": False,
}

_VOICEBANK_INFO_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": "Metadata and capabilities for one voicebank.",
    "properties": {
        "name": {"type": "string", "description": "Human-readable voicebank name."},
        "languages": {
            "type": "array",
            "description": "Supported language codes or display names.",
            "items": {"type": "string"},
        },
        "has_duration_model": {
            "type": "boolean",
            "description": "Whether the voicebank includes a duration model.",
        },
        "has_pitch_model": {
            "type": "boolean",
            "description": "Whether the voicebank includes a pitch model.",
        },
        "has_variance_model": {
            "type": "boolean",
            "description": "Whether the voicebank includes a variance model.",
        },
        "speakers": {
            "type": "array",
            "description": "Available speaker identifiers for multi-speaker voicebanks.",
            "items": {
                "description": "Speaker entry, usually a display name or backend-specific structured object.",
                "oneOf": [
                    {"type": "string", "description": "Speaker display name or identifier."},
                    {"type": "object", "description": "Structured speaker metadata.", "additionalProperties": True},
                ],
            },
        },
        "voice_colors": {
            "type": "array",
            "description": "Available voice color/style options.",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Voice color/style display name."},
                    "suffix": {"type": "string", "description": "Suffix token used by the backend to select this color."},
                },
                "required": ["name", "suffix"],
                "additionalProperties": False,
            },
        },
        "default_voice_color": {
            "type": ["string", "null"],
            "description": "Default voice color/style when no explicit color is chosen.",
        },
        "synthesis_control_defaults": {
            "type": "object",
            "properties": {
                "airiness": {"type": "number"},
                "intensity": {"type": "number"},
                "clarity": {"type": "number"},
                "gender": {"type": "number"},
            },
            "required": ["airiness", "intensity", "clarity", "gender"],
            "additionalProperties": False,
            "description": "Manifest-declared baseline TENC, BREC, VOIC, and GENC controls for this voicebank.",
        },
        "profile_gender": {
            "type": ["string", "null"],
            "description": "Public identity/profile gender metadata from the active voicebank manifest, if available; it is not a selection capability.",
        },
        "supported_range": {
            "type": ["string", "null"],
            "description": "Curated supported vocal pitch range from the active voicebank manifest, if available.",
        },
        "optimal_range": {
            "type": ["string", "null"],
            "description": "Curated optimal vocal pitch range from the active voicebank manifest, if available.",
        },
        "supported_voice_types": {
            "type": "array",
            "description": "Declared SATB voice types this voicebank can cover.",
            "items": {"type": "string"},
        },
        "supported_gender_presentations": {
            "type": "array",
            "description": "Declared vocal gender presentations this voicebank can cover.",
            "items": {"type": "string"},
        },
        "selection_priority": {
            "type": "integer",
            "description": "Product default selection rank among otherwise fully compatible voicebanks; lower values are preferred.",
        },
        "sample_rate": {"type": "integer", "description": "Native output sample rate in Hz."},
        "hop_size": {"type": "integer", "description": "Model hop size used by the backend."},
        "use_lang_id": {"type": "boolean", "description": "Whether language-id conditioning is used."},
    },
    "required": [
        "name",
        "languages",
        "has_duration_model",
        "has_pitch_model",
        "has_variance_model",
        "speakers",
        "voice_colors",
        "default_voice_color",
        "synthesis_control_defaults",
        "profile_gender",
        "supported_range",
        "optimal_range",
        "supported_voice_types",
        "supported_gender_presentations",
        "selection_priority",
        "sample_rate",
        "hop_size",
        "use_lang_id",
    ],
    "additionalProperties": False,
}

TOOLS: List[Tool] = [
    Tool(
        name="parse_score",
        description="Parse MusicXML into a score JSON dict.",
        input_schema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the MusicXML file to parse.",
                },
                "verse_number": {
                    "type": ["integer", "string", "null"],
                    "description": (
                        "Optional verse selector for lyric extraction. "
                        "For multi-verse rendering workflows, provide an explicit verse "
                        "via reparse before line preparation/synthesis."
                    ),
                },
                "lyric_selection": {
                    "type": ["object", "null"],
                    "properties": {
                        "id": {"type": "string"},
                        "number": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["id", "number", "name"],
                    "additionalProperties": False,
                    "description": "Exact lyric line copied from score_summary.parts[].lyric_selections.",
                },
                "expand_repeats": {
                    "type": "boolean",
                    "description": (
                        "Compatibility option. Parsing always prepares both the canonical "
                        "notation score and its expanded played-order score; this selects "
                        "which variant is returned at the top level."
                    ),
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
        output_schema=_PARSE_SCORE_OUTPUT_SCHEMA,
    ),
    Tool(
        name="reparse",
        description=(
            "Re-parse the currently uploaded MusicXML using updated selection context "
            "(part and/or verse). In chat flow, backend injects file_path."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "verse_number": {
                    "type": ["integer", "string", "null"],
                    "description": (
                        "Optional verse selector for lyric extraction during reparse. "
                        "Use this to explicitly lock the active verse when score_summary.available_verses "
                        "contains multiple entries."
                    ),
                },
            },
            "additionalProperties": False,
        },
        output_schema=_PARSE_SCORE_OUTPUT_SCHEMA,
    ),
    Tool(
        name="add_solfege_lyric_verse",
        description=(
            "Add deterministic solfege as a new generated lyric verse to each listed part, in one "
            "call: pass every part the request covers in `parts`. Each part is reported as "
            "completed, already present (it has a generated line) or skipped with a reason. "
            "Backend injects source/output paths and canonical solfege settings."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_musicxml_path": {"type": "string"},
                "output_musicxml_path": {"type": "string"},
                "settings": {"type": "object"},
                "parts": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                    "description": (
                        "Exact identifiers copied verbatim from score_summary.parts[].part_id, one "
                        "per part. Not part_name; never pass a display name or user-facing label."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "Short reason the user needs a generated solfege verse.",
                },
            },
            "required": ["parts", "reason"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "message": {"type": ["string", "null"]},
                "derived_score": {"type": ["object", "null"]},
                "score_summary": {"type": ["object", "null"]},
                "derived_musicxml_path": {"type": ["string", "null"]},
                "new_verse_number": {"type": ["string", "null"]},
                "selected_verse_number": {"type": ["string", "null"]},
                "settings": {"type": ["object", "null"]},
                "completed_targets": {"type": "array", "items": {"type": "object"}},
                "already_present": {"type": "array", "items": {"type": "object"}},
                "skipped": {"type": "array", "items": {"type": "object"}},
                "warnings": {"type": "array", "items": {"type": "string"}},
                "action": {"type": ["string", "null"]},
                "code": {"type": ["string", "null"]},
                "diagnostics": {"type": ["object", "null"]},
            },
            "required": ["status"],
            "additionalProperties": True,
        },
    ),
    Tool(
        name="replace_birthday_name",
        description=(
            "Only for the Happy Birthday demo song. Writes a name into the song in place of "
            "the held \"you\" at the start of the third line, in every vocal part. Call it when "
            "the user asks to sing the song for someone, e.g. \"sing it for Henry\". Pass `name` "
            "as the user wrote it, and `sung_text`: the name split into syllables with hyphens, "
            "words separated by spaces, e.g. \"Hen-ry\", \"Jack\", \"An-na Ma-rie\". Pass "
            "`name: null` and omit `sung_text` to restore \"you\". The backend checks the name "
            "with the singing voice's pronunciation. On `name_syllables_mismatch`, call again "
            "with the name split into `diagnostics.expected_syllables` pieces. On "
            "`name_too_long`, ask the user for a shorter name or a nickname. On "
            "`name_not_singable`, tell the user the voice can't sing that name and ask for it in "
            "English letters. After `name_ready`, call `prepare_synthesis_quote` for the part "
            "the user asked for, or the Alto (it carries the melody) if they named none, with "
            "the verse 1 lyric line; in the quote message, tell the user the name now reads "
            "`sung_text` in the score preview and ask them to check it before confirming."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": ["string", "null"], "maxLength": 80},
                "sung_text": {"type": ["string", "null"], "maxLength": 120},
                "voicebank": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "code": {"type": ["string", "null"]},
                "sung_text": {"type": ["string", "null"]},
                "diagnostics": {"type": ["object", "null"]},
            },
            "required": ["status"],
            "additionalProperties": True,
        },
    ),
    Tool(
        name="regenerate_solfege_verses",
        description=(
            "Internal: generate the given parts' SightSinger solfege verses again from "
            "their current notes, after a score edit changed those notes. Backend only."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_musicxml_path": {"type": "string"},
                "output_musicxml_path": {"type": "string"},
                "part_ids": {"type": "array", "items": {"type": "string"}},
                "settings": {"type": "object"},
                "selected_verse_number": {"type": ["string", "integer", "null"]},
                "selected_lyric_selection": {"type": ["object", "null"]},
            },
            "required": ["source_musicxml_path", "output_musicxml_path", "part_ids"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "derived_score": {"type": "object"},
                "score_summary": {"type": ["object", "null"]},
                "derived_musicxml_path": {"type": "string"},
                "regenerated_generated_verses": {"type": "array"},
            },
            "required": ["status"],
            "additionalProperties": True,
        },
    ),
    Tool(
        name="modify_solfege_settings",
        description=(
            "Change solfege system and/or mode, rewriting every SightSinger-generated "
            "solfege verse in the active score. Backend injects paths and current settings."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_musicxml_path": {"type": "string"},
                "output_musicxml_path": {"type": "string"},
                "settings": {"type": "object"},
                "selected_verse_number": {"type": ["string", "integer", "null"]},
                "selected_lyric_selection": {
                    "type": ["object", "null"],
                    "properties": {
                        "id": {"type": "string"},
                        "number": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["id", "number", "name"],
                    "additionalProperties": False,
                },
                "system": {
                    "type": ["string", "null"],
                    "enum": ["movable_do", "fixed_do", None],
                },
                "mode": {
                    "type": ["string", "null"],
                    "enum": ["major", "minor_la_based", "minor_do_based", None],
                },
                "reason": {"type": "string"},
            },
            "anyOf": [
                {
                    "required": ["system"],
                    "properties": {"system": {"type": "string"}},
                },
                {
                    "required": ["mode"],
                    "properties": {"mode": {"type": "string"}},
                },
            ],
            "required": ["reason"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "derived_score": {"type": "object"},
                "score_summary": {"type": ["object", "null"]},
                "derived_musicxml_path": {"type": "string"},
                "settings": {"type": "object"},
                "updated_generated_verses": {"type": "array", "items": {"type": "object"}},
                "warnings": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["status", "settings", "updated_generated_verses"],
            "additionalProperties": True,
        },
    ),
    Tool(
        name="preprocess_voice_parts",
        description=(
            "Prepare clean derived singing lines from voice parts using a required plan payload "
            "and return a transformed score or action_required."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "score": {"type": "object", "description": "Parsed score payload from parse_score."},
                "request": {
                    "type": "object",
                    "description": (
                        "Score-preparation request payload. "
                        "request.plan is mandatory; exposed contract accepts sections-only plans."
                    ),
                    "properties": {
                        "plan": {
                            **_PREPROCESS_PLAN_REQUEST_SCHEMA,
                            "description": "Normalized sections-only plan for preparing derived singing lines.",
                        }
                    },
                    "required": ["plan"],
                    "additionalProperties": False,
                },
            },
            "required": ["score", "request"],
            "additionalProperties": False,
        },
        output_schema={
            **_PREPROCESS_OUTPUT_SCHEMA,
        },
    ),
    Tool(
        name="start_preprocess_voice_part_workflow",
        description=(
            "Default-chat handoff tool for render requests that need voice-part "
            "splitting/preparation before synthesis. This states the user's target and "
            "intent; a separate line-preparation model will author the executable "
            "preprocess_voice_parts plan."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "request": {
                    "type": "object",
                    "description": (
                        "Line-preparation workflow intent. Use the same target/render "
                        "selection fields as synthesize, excluding derived-source "
                        "reuse hints. This is not a preprocess plan."
                    ),
                    "properties": {
                        "part_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Exact parser-visible score_summary.parts[].part_id requested by "
                                "the user. Do not use part_name, raw_part_id, or a positional index."
                            ),
                        },
                        "voice_id": {
                            "type": ["string", "null"],
                            "description": "Optional original MusicXML voice id target.",
                        },
                        "voice_part_id": {
                            "type": ["string", "null"],
                            "description": "Optional normalized voice-part id target.",
                        },
                        "allow_lyric_propagation": {
                            "type": "boolean",
                            "description": "Whether later synthesis may use lyric propagation.",
                        },
                        "verse_number": {
                            "type": ["integer", "string", "null"],
                            "description": (
                                "Optional explicit verse selector. Required before "
                                "preparing multi-verse scores."
                            ),
                        },
                        "voicebank": {
                            "type": ["string", "null"],
                            "description": "Voicebank id requested for later synthesis.",
                        },
                        "language": {
                            "type": ["string", "null"],
                            "pattern": "^[a-z]{2,3}(?:-[a-z0-9]+)*$",
                            "description": (
                                "Explicit BCP-47-style lyric language code to preserve "
                                "for later synthesis, such as en, ja, or zh. It must "
                                "match the selected voicebank's non-empty languages list."
                            ),
                        },
                        "voice_color": {
                            "type": ["string", "null"],
                            "description": (
                                "Optional voice color/style for later synthesis. Omit when "
                                "the selected voicebank has no voice colors."
                            ),
                        },
                        "articulation": {
                            "type": ["number", "null"],
                            "minimum": -1.0,
                            "maximum": 1.0,
                            "description": "Articulation value to preserve for later synthesis.",
                        },
                        "airiness": {
                            "type": ["number", "null"],
                            "minimum": -100.0,
                            "maximum": 100.0,
                            "description": "Absolute OpenUtau BREC value to preserve for later synthesis.",
                        },
                        "intensity": {
                            "type": ["number", "null"],
                            "minimum": 0.0,
                            "maximum": 1.0,
                            "description": "Intensity value to preserve for later synthesis.",
                        },
                        "clarity": {
                            "type": ["number", "null"],
                            "minimum": 0.0,
                            "maximum": 200.0,
                            "description": "Extended OpenUtau VOIC value to preserve for later synthesis.",
                        },
                        "gender": {
                            "type": ["number", "null"],
                            "minimum": -100.0,
                            "maximum": 100.0,
                            "description": "OpenUtau GENC value to preserve for later synthesis.",
                        },
                        "solfege_pronunciation_patch": {
                            "type": ["boolean", "null"],
                            "description": (
                                "Whether later synthesis should apply deterministic English "
                                "solfege pronunciations."
                            ),
                        },
                        "require_solfege_lyrics": {
                            "type": ["boolean", "null"],
                            "description": (
                                "Require the selected target to have generated or clearly "
                                "user-authored solfege lyrics before later synthesis."
                            ),
                        },
                        "reason": {
                            "type": "string",
                            "description": (
                                "Short user-facing reason this request needs "
                                "the selected part split/prepared before singing."
                            ),
                        },
                        "other_instruction": {
                            "type": ["string", "null"],
                            "description": (
                                "Optional planning hint for the line-preparation model. "
                                "Use only for part-splitting/source-selection instructions "
                                "that can be represented by preprocess_voice_parts.request.plan, "
                                "such as choosing lower chord notes, choosing melody or lyric "
                                "sources, choosing measure-local source changes, or choosing a "
                                "verse lyric line. Do not use for transformations such as "
                                "transposition, key changes, tempo/rhythm changes, lyric rewrites, "
                                "style changes, tuning, mixing, or audio processing. This field "
                                "is not an executable plan and does not add capabilities beyond "
                                "the preprocess_voice_parts plan schema."
                            ),
                        },
                    },
                    "required": ["part_id", "reason"],
                    "additionalProperties": False,
                },
            },
            "required": ["request"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["status"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="save_audio",
        description="Save audio to a file and return base64 bytes.",
        input_schema={
            "type": "object",
            "properties": {
                "waveform": {
                    "type": "array",
                    "description": "PCM waveform samples to serialize.",
                    "items": {"type": "number"},
                },
                "output_path": {
                    "type": "string",
                    "description": "Destination file path, including filename and extension.",
                },
                "sample_rate": {
                    "type": "integer",
                    "description": "Waveform sample rate in Hz.",
                },
                "format": {
                    "type": "string",
                    "enum": ["mp3"],
                    "description": "Requested playback artifact format. Lossless WAV artifacts are backend-owned and not exposed through this tool.",
                },
                "mp3_bitrate": {
                    "type": "string",
                    "description": "Optional MP3 bitrate string such as 192k.",
                },
            },
            "required": ["waveform", "output_path"],
            "additionalProperties": False,
        },
        output_schema=_SAVE_AUDIO_OUTPUT_SCHEMA,
    ),
    Tool(
        name="open_sing_all",
        description=(
            "Open the Sing All card after resolving the score's singing language against "
            "all available voicebanks. Use solfegeOnly only after the user chooses solfege."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "language": {"type": "string", "pattern": "^[a-z]{2,3}(?:-[a-z0-9]+)*$"},
                "solfegeOnly": {"type": "boolean", "default": False},
            },
            "required": ["language"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
    ),
    Tool(
        name="set_reverb",
        description=(
            "Set the room the player's whole mix is heard in, and how much of it. It only changes the "
            "sound of the mix: nothing is sung again and no credits are used, so never prepare a quote "
            "for it. Call it only when the user asks for reverb, for one of these rooms, or for more or "
            "less of it; never choose a room from the kind of choir, score or style. Send only what the "
            "user named. 'Turn reverb off' is space off with no amount. For 'a little more' or 'a "
            "little less' send amount_change 10 or -10; for 'a lot' or 'much', 25 or -25. If the "
            "result says a room is needed, ask the user which one."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "space": {
                    "type": "string",
                    "enum": ["off", "studio", "concert_hall", "church", "cathedral"],
                },
                "amount_percent": {
                    "type": "integer", "minimum": 0, "maximum": 100,
                    "description": "The exact amount the user named.",
                },
                "amount_change": {
                    "type": "integer", "minimum": -100, "maximum": 100,
                    "description": "Points more or less than now, when the user named no exact amount.",
                },
            },
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
    ),
    Tool(
        name="app_help",
        description=(
            "Read how to do something with the app's on-screen controls, which only the user can "
            "operate. Call it when the user asks how to do, find or change something in the app, or "
            "what something costs. Answer from the returned text and name only the controls it names."
        ),
        input_schema={
            "type": "object",
            "properties": {"topic": {"type": "string", "enum": APP_HELP_TOPICS}},
            "required": ["topic"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {"topic": {"type": "string"}, "help": {"type": "string"}},
        },
    ),
    Tool(
        name="prepare_synthesis_quote",
        description=(
            "Check whether part_id names an original part in voice_part_signals.parts[] "
            "or a prepared derived part in the mapping context. If the original part has "
            "is_potentially_complex_for_preprocess=true, do not quote "
            "it. With lyric sources, call start_preprocess_voice_part_workflow; without "
            "them, do not prepare or quote that complex original part. Once the user confirms the prepared "
            "derived score, quote the intended derived part_id from the mapping context; ask which derived part "
            "to use if ambiguous. An "
            "original part with is_potentially_complex_for_preprocess=false may be "
            "quoted after all render choices are resolved. A request for no "
            "modifications does not change the complexity signal."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "voicebank": {
                    "type": "string",
                    "description": 'Exact voicebank ID from Available voicebanks (IDs) in Dynamic Context, such as Qixuan_v2.7.0_DiffSinger_OpenUtau. Never the display name shown to the user (for example "Qixuan / 绮萱 v2.7.0"); an unknown value is rejected.',
                },
                "confirmed_voicebank_override": {"type": "boolean", "default": False},
                "expand_repeats": {
                    "type": "boolean",
                    "description": "Set only when the user's latest message explicitly asks to sing with the score's repeats (true) or in written order (false). Otherwise omit it; the With Repeats setting in Dynamic Context then applies. The With Repeats switch is updated to the value you set.",
                },
                "language": {"type": "string", "pattern": "^[a-z]{2,3}(?:-[a-z0-9]+)*$"},
                "part_id": {
                    "type": "string",
                    "description": (
                        "The one target to sing: exact parser-visible score_summary.parts[].part_id "
                        "(a derived lane's derived_part_id after line preparation). Do not use "
                        "part_name, raw_part_id, or a positional index, and send no other target field."
                    ),
                },
                "lyric_selection": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "number": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["id", "number", "name"],
                    "additionalProperties": False,
                },
                "verse_number": {"type": ["integer", "string", "null"]},
                "voice_color": {"type": ["string", "null"]},
                "articulation": {"type": "number", "minimum": -1.0, "maximum": 1.0},
                "airiness": {"type": "number", "minimum": -100.0, "maximum": 100.0},
                "intensity": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "clarity": {"type": "number", "minimum": 0.0, "maximum": 200.0},
                "gender": {"type": "number", "minimum": -100.0, "maximum": 100.0},
                "solfege_pronunciation_patch": {"type": "boolean", "default": False},
                "require_solfege_lyrics": {"type": "boolean", "default": False},
                "instrument_program_assignments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "score_instrument_id": {"type": "string"},
                            "playback_preset": {
                                "type": "object",
                                "properties": {
                                    "soundfont_id": {"type": "string", "const": "FluidR3_GM"},
                                    "bank": {"type": "integer", "minimum": 0, "maximum": 16383},
                                    "program": {"type": "integer", "minimum": 0, "maximum": 127},
                                    "kind": {"type": "string", "enum": ["melodic", "percussion_kit"]},
                                },
                                "required": ["soundfont_id", "bank", "program", "kind"],
                                "additionalProperties": False,
                            },
                            "source": {"type": "string", "const": "llm_inferred"},
                            "evidence": {"type": "array", "items": {"type": "string"}},
                            "role": {
                                "type": "string",
                                "enum": ["instrumental", "not_instrumental"],
                                "description": (
                                    "not_instrumental only for a route whose unresolved reason is "
                                    "undeclared_instrument_role and that is not an instrument; "
                                    "then omit playback_preset."
                                ),
                            },
                        },
                        "required": ["score_instrument_id", "source"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["voicebank", "language", "lyric_selection", "part_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "const": "quote_ready"},
                "quote_id": {
                    "type": "string",
                    "description": "Pass this back as synthesize.quote_id once the user confirms.",
                },
                "part_id": {"type": ["string", "null"]},
                "vocal_duration_seconds": {"type": "number"},
                "vocal_part_credits": {
                    "type": "integer",
                    "description": "Estimated credits for the one requested vocal part.",
                },
                "instrumental_credits": {
                    "type": "integer",
                    "description": (
                        "Estimated credits for all instrumental tracks together, charged "
                        "once per uploaded score and never multiplied by track count."
                    ),
                },
                "instrumental_pricing_expand_repeats": {"type": ["boolean", "null"]},
                "instrumental_pricing_duration_seconds": {"type": ["number", "null"]},
                "instrumental_already_generated": {
                    "type": "boolean",
                    "description": (
                        "True when this uploaded score already paid the instrumental fee, "
                        "so the quote shows 0 credits (already generated)."
                    ),
                },
                "total_estimated_credits": {"type": "integer"},
                "available_credits": {"type": "integer"},
                "balance_after": {"type": "integer"},
                "estimate": {"type": "object"},
                "render_choices": {"type": "object"},
            },
            "required": [
                "status",
                "quote_id",
                "vocal_part_credits",
                "instrumental_credits",
                "total_estimated_credits",
                "estimate",
                "render_choices",
            ],
            "additionalProperties": True,
        },
    ),
    Tool(
        name="synthesize",
        description="Run the full pipeline (internal steps 2-6) in one call.",
        input_schema={
            "type": "object",
            "properties": {
                "score": {
                    "type": "object",
                    "description": "Parsed score payload or derived score payload to synthesize from.",
                },
                "quote_id": {
                    "type": "string",
                    "description": (
                        "Exact quote_id returned by prepare_synthesis_quote for the "
                        "latest user-confirmed quote and unchanged render choices."
                    ),
                },
                "voicebank": {
                    "type": "string",
                    "description": 'Voicebank to render with. Exact voicebank ID from Available voicebanks (IDs) in Dynamic Context, such as Qixuan_v2.7.0_DiffSinger_OpenUtau. Never the display name shown to the user (for example "Qixuan / 绮萱 v2.7.0"); an unknown value is rejected.',
                },
                "confirmed_voicebank_override": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true only when the user explicitly confirms the current "
                        "billable synthesis quote and that quote names this voicebank "
                        "despite a different voicebank currently selected in the UI. "
                        "The backend then permits this "
                        "one synthesis to use `voicebank` after verifying that it is "
                        "available and supports the resolved language. This does not "
                        "change the UI selection or persist a new default. Omit or set "
                        "false in every other case; do not set it based only on the model's preference."
                    ),
                },
                "language": {
                    "type": "string",
                    "pattern": "^[a-z]{2,3}(?:-[a-z0-9]+)*$",
                    "default": "en",
                    "description": (
                        "Required explicit lyric language code selecting the voicebank "
                        "dictionary, such as en, ja, or zh. It must match the selected "
                        "voicebank's non-empty languages list. The en default exists only "
                        "for backward compatibility; orchestration callers must send this field."
                    ),
                },
                "part_id": {
                    "type": "string",
                    "description": (
                        "The one target to sing: exact parser-visible score_summary.parts[].part_id, "
                        "the same value as in the confirmed quote. "
                        "Do not use part_name, raw_part_id, or a positional index."
                    ),
                },
                "lyric_selection": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "number": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["id", "number", "name"],
                    "additionalProperties": False,
                    "description": (
                        "Exact lyric line copied unchanged from "
                        "score_summary.parts[].lyric_selections for the selected part."
                    ),
                },
                "verse_number": {
                    "type": ["integer", "string", "null"],
                    "description": (
                        "Optional explicit verse selector used by orchestration guards. "
                        "Required for multi-verse scores before line preparation/synthesis can proceed."
                    ),
                },
                "voice_color": {
                    "type": ["string", "null"],
                    "description": (
                        "Optional voice color/style name supported by the selected "
                        "voicebank. Omit when the selected voicebank has no voice colors."
                    ),
                },
                "articulation": {
                    "type": "number",
                    "minimum": -1.0,
                    "maximum": 1.0,
                    "description": "Articulation control value for the synthesis backend.",
                },
                "airiness": {
                    "type": "number",
                    "minimum": -100.0,
                    "maximum": 100.0,
                    "description": (
                        "Absolute OpenUtau BREC control (-100..100). 0 is neutral; "
                        "negative values reduce breathiness and positive values add it, "
                        "up to 12 dB. Omit to use the selected voicebank's manifest default."
                    ),
                },
                "intensity": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "Tension (TENC) multiplier. Omit to use the selected voicebank's manifest default.",
                },
                "clarity": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 200.0,
                    "description": (
                        "Absolute extended OpenUtau VOIC control (0..200). 100 is "
                        "neutral, 0 is -12 dB, and 200 is +12 dB relative to predicted "
                        "harmonic voicing. Omit to use the selected voicebank's manifest default."
                    ),
                },
                "gender": {
                    "type": "number",
                    "minimum": -100.0,
                    "maximum": 100.0,
                    "description": (
                        "Absolute OpenUtau GENC control (-100..100). 0 is neutral; "
                        "negative values shift formants up (more feminine/brighter) and "
                        "positive values shift them down (more masculine/darker). Omit to "
                        "use the selected voicebank's manifest default."
                    ),
                },
                "solfege_pronunciation_patch": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Apply deterministic English singing pronunciations to whole-token "
                        "solfege lyrics during phonemization."
                    ),
                },
                "require_solfege_lyrics": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Fail before synthesis unless the selected target's active lyrics "
                        "are generated or clearly user-authored solfege."
                    ),
                },
                "expand_repeats": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Expand repeat bars, endings, D.C./D.S., Fine, and Coda navigation "
                        "into the internal rendering score. The displayed source score is "
                        "never changed."
                    ),
                },
                "instrument_program_assignments": {
                    "type": "array",
                    "description": (
                        "For every ID in score_summary.instrument_program_resolution."
                        "unresolved_score_instrument_ids, provide the LLM-inferred "
                        "target FluidR3 playback preset before synthesis, or, for a "
                        "route whose reason is undeclared_instrument_role and that is "
                        "not an instrument, role not_instrumental. Omit only when that "
                        "unresolved-ID list is empty."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "score_instrument_id": {"type": "string"},
                            "playback_preset": {
                                "type": "object",
                                "properties": {
                                    "soundfont_id": {"type": "string", "const": "FluidR3_GM"},
                                    "bank": {"type": "integer", "minimum": 0, "maximum": 16383},
                                    "program": {"type": "integer", "minimum": 0, "maximum": 127},
                                    "kind": {"type": "string", "enum": ["melodic", "percussion_kit"]},
                                },
                                "required": ["soundfont_id", "bank", "program", "kind"],
                                "additionalProperties": False,
                            },
                            "source": {"type": "string", "const": "llm_inferred"},
                            "evidence": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "role": {
                                "type": "string",
                                "enum": ["instrumental", "not_instrumental"],
                                "description": (
                                    "not_instrumental only for a route whose unresolved reason is "
                                    "undeclared_instrument_role and that is not an instrument; "
                                    "then omit playback_preset."
                                ),
                            },
                        },
                        "required": ["score_instrument_id", "source"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["score", "quote_id", "language", "lyric_selection", "part_id"],
            "additionalProperties": False,
        },
        output_schema=_SYNTH_OUTPUT_SCHEMA,
    ),
    Tool(
        name="list_voicebanks",
        description="List available voicebanks.",
        input_schema={
            "type": "object",
            "properties": {
                "search_path": {
                    "type": "string",
                    "description": "Optional override path to scan for voicebanks instead of the backend default.",
                },
            },
            "additionalProperties": False,
        },
        output_schema={
            "type": "array",
            "description": "Available voicebank entries discovered by the backend.",
            "items": _VOICEBANK_ENTRY_SCHEMA,
        },
    ),
    Tool(
        name="get_voicebank_info",
        description="Get metadata and capabilities of a voicebank.",
        input_schema={
            "type": "object",
            "properties": {
                "voicebank": {"type": "string", "description": "Voicebank id to inspect."},
            },
            "required": ["voicebank"],
            "additionalProperties": False,
        },
        output_schema=_VOICEBANK_INFO_SCHEMA,
    ),
]


def list_tools(allowlist: set[str] | None = None) -> List[Dict[str, Any]]:
    """Return tool metadata, optionally filtered by allowlist."""
    tools = TOOLS
    if allowlist is not None:
        tools = [tool for tool in TOOLS if tool.name in allowlist]
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.input_schema,
            "outputSchema": tool.output_schema,
        }
        for tool in tools
    ]


def call_tool(name: str, arguments: Dict[str, Any], device: str) -> Any:
    """Invoke a tool handler and log its input/output."""
    if name not in HANDLERS:
        raise ValueError(f"Unknown tool: {name}")
    handler = HANDLERS[name]
    logger = logging.getLogger(__name__)
    logger.debug("Dispatch tool=%s args=%s", name, summarize_payload(arguments))
    result = handler(arguments, device)
    logger.debug("Return tool=%s result=%s", name, summarize_payload(result))
    return result
