from __future__ import annotations

"""Helpers for building and parsing LLM prompts/responses."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
import json

from src.api.voice_part_lint_rules import (
    render_lint_rules_for_prompt,
    render_postflight_validation_rules_for_prompt,
)


LLM_SCHEMA_VERSION = "v1"
_SYSTEM_PROMPT_PATH = Path(__file__).resolve().parent / "config" / "system_prompt.txt"
# The line-preparation model's base prompt: the chat prompt's identity, reply
# format, verse and tool-output rules, copied verbatim, without the chat-only
# rules (quotes, credits, voices, solfege, synthesis).
_SYSTEM_PROMPT_PLANNER_BASE_PATH = (
    Path(__file__).resolve().parent / "config" / "system_prompt_planner_base.txt"
)
_SYSTEM_PROMPT_LESSONS_PATH = (
    Path(__file__).resolve().parent / "config" / "system_prompt_lessons.txt"
)
# Line-preparation planning rules: only the preprocess role reads them, so the
# default model is never told to return preprocess_voice_parts calls.
_SYSTEM_PROMPT_PREPROCESS_PATH = (
    Path(__file__).resolve().parent / "config" / "system_prompt_preprocess.txt"
)
_DEFAULT_ROLE_LINE = (
    "You are the default model. The line-preparation model, a separate model, does all "
    "line-preparation planning; never return `preprocess_voice_parts` tool calls."
)
_PREPROCESS_ROLE_LINE = (
    "You are the line-preparation model. Your job is line-preparation planning: "
    "return `preprocess_voice_parts` plans when asked to plan or repair a line."
)


@dataclass(frozen=True)
class ToolCall:
    """LLM-specified tool invocation."""
    name: str
    arguments: Dict[str, Any]


@dataclass(frozen=True)
class LlmResponse:
    """Structured LLM response with tool calls and final text."""
    tool_calls: List[ToolCall]
    final_message: str
    include_score: bool
    thought_summary: str = ""


@dataclass(frozen=True)
class PromptBundle:
    """Static and dynamic prompt layers for LLM providers."""
    static_prompt_text: str
    dynamic_prompt_text: str

    @property
    def full_prompt_text(self) -> str:
        """Return the full prompt text for legacy string-based callers."""
        return f"{self.static_prompt_text}\n\n---\n\n{self.dynamic_prompt_text}"

    def __str__(self) -> str:
        """Render the bundle as a single prompt string when coerced."""
        return self.full_prompt_text

    def __contains__(self, value: object) -> bool:
        """Support string containment checks for backwards-compatible tests/clients."""
        return isinstance(value, str) and value in self.full_prompt_text


def _default_voice_part_signals(signals: Dict[str, Any]) -> Dict[str, Any]:
    """Keep score, part, and voice summaries without measure-level planning data."""
    score_fields = (
        "analysis_version",
        "requested_verse_number",
        "has_multi_voice_parts",
        "has_missing_lyric_voice_parts",
        "has_lyric_sources",
    )
    part_fields = (
        "part_index",
        "part_id",
        "part_name",
        "multi_voice_part",
        "has_missing_lyric_voice_parts",
        "has_same_voice_simultaneous_notes",
        "is_potentially_complex_for_preprocess",
        "verse_number",
    )
    voice_fields = (
        "source_voice_id",
        "voice_part_id",
        "note_count",
        "lyric_note_count",
        "missing_lyrics",
        "avg_pitch_midi",
    )
    compact = {key: signals[key] for key in score_fields if key in signals}
    full_analysis = signals.get("full_score_analysis") or {}
    full_parts = full_analysis.get("parts") if isinstance(full_analysis, dict) else None
    full_parts_by_index = {
        part.get("part_index"): part
        for part in (full_parts or [])
        if isinstance(part, dict)
    }
    compact_parts = []
    for part in signals.get("parts") or []:
        if not isinstance(part, dict):
            continue
        compact_part = {key: part[key] for key in part_fields if key in part}
        full_part = full_parts_by_index.get(part.get("part_index"))
        if full_part is not None and full_part.get("part_id") == part.get("part_id"):
            voice_parts = full_part.get("voice_parts")
        else:
            voice_parts = part.get("voice_parts")
        compact_part["voice_parts"] = [
            {key: voice[key] for key in voice_fields if key in voice}
            for voice in (voice_parts or [])
            if isinstance(voice, dict)
        ]
        compact_parts.append(compact_part)
    compact["parts"] = compact_parts
    return compact


# Per-part fields that full_score_analysis.parts[] repeats from parts[] (key in
# full_score_analysis -> key in parts[]): both are built from the same analysis.
_DUPLICATED_ANALYSIS_PART_FIELDS = {
    "measure_lyric_coverage": "measure_lyric_coverage",
    "voice_part_measure_spans": "voice_part_measure_spans",
    "voice_part_id_to_source_voice_id": "voice_part_id_to_source_voice_id",
    "part_region_indices": "part_region_indices",
    "section_source_candidate_hints": "source_candidate_hints",
}


def _preprocess_voice_part_signals(signals: Dict[str, Any]) -> Dict[str, Any]:
    """Drop full_score_analysis copies of per-part values that parts[] already has.

    A field is dropped only when the matching parts[] entry holds the identical
    value, so the line-preparation model still sees every value once.
    """
    full_analysis = signals.get("full_score_analysis")
    if not isinstance(full_analysis, dict) or not isinstance(full_analysis.get("parts"), list):
        return signals
    parts_by_key = {
        (part.get("part_index"), part.get("part_id")): part
        for part in signals.get("parts") or []
        if isinstance(part, dict)
    }
    analysis_parts = []
    for part in full_analysis["parts"]:
        twin = (
            parts_by_key.get((part.get("part_index"), part.get("part_id")))
            if isinstance(part, dict)
            else None
        )
        if twin is None:
            analysis_parts.append(part)
            continue
        analysis_parts.append(
            {
                key: value
                for key, value in part.items()
                if not (
                    key in _DUPLICATED_ANALYSIS_PART_FIELDS
                    and _DUPLICATED_ANALYSIS_PART_FIELDS[key] in twin
                    and twin[_DUPLICATED_ANALYSIS_PART_FIELDS[key]] == value
                )
            }
        )
    return {**signals, "full_score_analysis": {**full_analysis, "parts": analysis_parts}}


def _context_json(value: Any, *, compact: bool) -> str:
    """Serialize a Dynamic Context value; the line-preparation model gets it unindented."""
    if compact:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)


def build_prompt_bundle(
    tools: List[Dict[str, Any]],
    score_available: bool,
    voicebank_ids: Optional[List[str]] = None,
    score_summary: Optional[Dict[str, Any]] = None,
    parsed_score_json: Optional[Dict[str, Any]] = None,
    voice_part_signals: Optional[Dict[str, Any]] = None,
    preprocess_mapping_context: Optional[Dict[str, Any]] = None,
    last_preprocess_plan: Optional[Dict[str, Any]] = None,
    voicebank_details: Optional[List[Dict[str, Any]]] = None,
    selected_voicebank_id: Optional[str] = None,
    selected_language: Optional[str] = None,
    score_context_updated: bool = False,
    solfege_settings: Optional[Dict[str, Any]] = None,
    current_credit_availability: Optional[Dict[str, Any]] = None,
    active_synthesis_quote: Optional[Dict[str, Any]] = None,
    expand_repeats: bool = False,
    synthesis_max_duration_seconds: float = 300.0,
    role: Any = "default",
    score_tools: Optional[List[Dict[str, Any]]] = None,
) -> PromptBundle:
    """Build static and dynamic prompt layers for the current request."""
    tool_specs = []
    for tool in tools:
        tool_specs.append(
            {
                "name": tool.get("name"),
                "description": tool.get("description"),
                "input_schema": tool.get("inputSchema"),
            }
        )

    tool_json = json.dumps(tool_specs, indent=2, sort_keys=True, ensure_ascii=False)
    # The line-preparation model reads the largest score facts, so its JSON is compact.
    compact_context = _is_preprocess_role(role)
    score_hint = "available" if score_available else "missing"
    voicebanks_text = "none"
    if voicebank_ids:
        voicebanks_text = ", ".join(voicebank_ids)
    score_summary_text = "none"
    if score_summary:
        score_summary_text = _context_json(score_summary, compact=compact_context)
    parsed_score_json_text = "none"
    if parsed_score_json:
        parsed_score_json_text = _context_json(parsed_score_json, compact=compact_context)
    voice_part_signals_text = "none"
    if voice_part_signals:
        prompt_signals = (
            _preprocess_voice_part_signals(voice_part_signals)
            if _is_preprocess_role(role)
            else _default_voice_part_signals(voice_part_signals)
        )
        voice_part_signals_text = _context_json(prompt_signals, compact=compact_context)
    preprocess_mapping_context_text = "none"
    if preprocess_mapping_context:
        preprocess_mapping_context_text = _context_json(
            preprocess_mapping_context, compact=compact_context
        )
    last_preprocess_plan_text = "none"
    if last_preprocess_plan:
        last_preprocess_plan_text = _context_json(last_preprocess_plan, compact=compact_context)
    voicebank_details_text = "none"
    if voicebank_details:
        voicebank_details_text = json.dumps(
            voicebank_details, indent=2, sort_keys=True, ensure_ascii=False
        )
    if not compact_context and any(v.get("engine") == "chimera_soulx" for v in voicebank_details or []):
        from src.chimera.composite import public_catalog
        voicebank_details_text += "\nengine_capabilities=" + json.dumps(
            {"chimera_soulx": public_catalog()}, ensure_ascii=False, separators=(",", ":"))
        voicebank_details_text += (
            "\nFor chimera_soulx use chimera.controls only. Apply each singer's defaults then "
            "language_overrides for the score language. Use only writable fields within the "
            "singer's limits. Keep written pitch unless asked to fit. Preserve singer identity. "
            "Propose only changed values, show the quote's before and after values and "
            "replay only the public arguments on confirmation. DiffSinger style fields only apply to DiffSinger."
        )
    if not compact_context and any(v.get("engine") == "chimera" for v in voicebank_details or []):
        from src.chimera.catalog import CATALOG
        voicebank_details_text += "\nengine_capabilities=" + json.dumps({"chimera": CATALOG}, ensure_ascii=False)
        voicebank_details_text += (
            "\nCHIMERA singers use only chimera.controls with native units. No named styles or "
            "DiffSinger controls. Use written pitch unless the user requests octave fitting. "
            "For no vibrato set both vibrato and vibratoDepth to zero. Leave locked body controls alone. "
            "Replay only the public quote arguments on confirmation."
        )
    selected_voicebank_text = "none"
    if selected_voicebank_id:
        selected_voicebank_payload: Dict[str, Any] = {
            "id": selected_voicebank_id,
            "instruction": (
                "VOICEBANK OVERRIDE ACTIVE. The user explicitly selected this voicebank "
                "in the UI. Every synthesize tool call and every future synthesis request "
                "inside start_preprocess_voice_part_workflow must set voicebank to this "
                "exact id while it supports the resolved singing language. Describe this "
                "voicebank in final_message. If it does not support that language, do not "
                "synthesize or silently switch: list the compatible available voices and "
                "ask the user to choose one of them or solfege."
            ),
        }
        if voicebank_details:
            for entry in voicebank_details:
                if isinstance(entry, dict) and str(entry.get("id") or "") == selected_voicebank_id:
                    selected_voicebank_payload["metadata"] = entry
                    break
        selected_voicebank_text = json.dumps(
            selected_voicebank_payload,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
    selected_language_text = "none"
    if selected_language:
        selected_language_text = json.dumps(
            {
                "language": selected_language,
                "instruction": (
                    "LANGUAGE OVERRIDE ACTIVE. The user explicitly selected this "
                    "synthesis language. Every synthesize tool call must use this "
                    "exact language code."
                ),
            },
            indent=2,
            sort_keys=True,
        )
    solfege_settings_text = "none"
    if solfege_settings:
        solfege_settings_text = json.dumps(
            solfege_settings, indent=2, sort_keys=True, ensure_ascii=False
        )
    current_credit_availability_text = "unavailable"
    if current_credit_availability is not None:
        current_credit_availability_text = json.dumps(
            current_credit_availability, indent=2, sort_keys=True, ensure_ascii=False
        )
    current_synthesis_estimate_text = (
        "First check whether the requested part_id names an original part in "
        "voice_part_signals.parts[] or a prepared derived part in the mapping context. "
        "If the original part has is_potentially_complex_for_preprocess=true, do not call "
        "prepare_synthesis_quote for the original part. With lyric sources, call "
        "start_preprocess_voice_part_workflow and ask the user to review the resulting "
        "derived score; without lyric sources, do not prepare or quote that complex "
        "original part. After the user "
        "confirms the derived score, quote the intended derived part_id from the mapping "
        "context after resolving "
        "render choices; ask which derived part to use if that is ambiguous. For an original part with "
        "is_potentially_complex_for_preprocess=false, resolve render choices and quote "
        "that part. A request for no modifications does not change the complexity signal."
    )
    # The quote tool's result is delivered in a message-only follow-up, so its
    # quote_id is not in conversation history on the confirmation turn. Carry it
    # here instead; otherwise the model has no id to pass to synthesize.
    active_synthesis_quote_text = "none"
    if active_synthesis_quote is not None:
        active_synthesis_quote_text = json.dumps(
            active_synthesis_quote, indent=2, sort_keys=True, ensure_ascii=False
        )
    # Every call that builds this prompt sees this block, including the quote
    # reply, which never sees a repeat_expansion_unavailable result from earlier
    # in the turn. So an unexpandable score must say here that repeats are out.
    if (score_summary or {}).get("repeat_expansion_available") is False:
        repeat_expansion_instruction = (
            "This score's repeat marks can't be followed, so it can only be sung in written "
            "order. Don't pass expand_repeats=true and don't offer to sing it with repeats. "
            "If the user asks for repeats, say so and quote the written order."
        )
    else:
        repeat_expansion_instruction = (
            "This is the current With Repeats setting, which the backend applies to every "
            "synthesis call. If the user's latest message explicitly asks to sing with the "
            "score's repeats, or in written order, and that differs from this setting, pass "
            "expand_repeats with the requested value to prepare_synthesis_quote. The quote "
            "then uses it and the With Repeats switch is updated to match. Otherwise omit "
            "expand_repeats. Never set it on synthesize. Use the score-summary duration that "
            "matches the repeat order you quote for the billable quote and the duration limit."
        )
    repeat_expansion_text = json.dumps(
        {
            "expand_repeats": bool(expand_repeats),
            "instruction": repeat_expansion_instruction,
        },
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    score_context_update_text = "CURRENT SCORE CONTEXT UPDATED.\n" if score_context_updated else ""
    static_prompt = _load_system_prompt(
        include_preprocess_guidance=_is_preprocess_role(role)
    ).replace("{tool_json}", tool_json)
    static_prompt = static_prompt.replace(
        "{synthesis_max_duration_seconds}",
        str(synthesis_max_duration_seconds),
    )
    static_prompt = (
        static_prompt.replace("{score_hint}", "<provided in Dynamic Context>")
        .replace("{voicebanks}", "<provided in Dynamic Context>")
        .replace("{score_summary}", "<provided in Dynamic Context>")
        .replace("{parsed_score_json}", "<provided in Dynamic Context>")
        .replace("{voice_part_signals}", "<provided in Dynamic Context>")
        .replace("{preprocess_mapping_context}", "<provided in Dynamic Context>")
        .replace("{last_preprocess_plan}", "<provided in Dynamic Context>")
        .replace("{voicebank_details}", "<provided in Dynamic Context>")
    )
    # Tools offered only for some scores. They are listed here, not in the
    # static prompt, so the cached static prompt is the same for every score.
    score_tools_text = ""
    if score_tools:
        score_tools_json = json.dumps(
            [
                {
                    "name": tool.get("name"),
                    "description": tool.get("description"),
                    "input_schema": tool.get("inputSchema"),
                }
                for tool in score_tools
            ],
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        score_tools_text = (
            "Tools available for this score (call them like the tools listed in the "
            f"system prompt):\n{score_tools_json}\n"
        )
    # Voices, overrides, solfege, credits, quotes and repeats feed synthesis
    # replies only; the line-preparation model never reads them.
    synthesis_context = (
        ""
        if _is_preprocess_role(role)
        else (
            f"Available voicebanks (IDs): {voicebanks_text}\n"
            "Voicebank metadata (if available):\n"
            f"{voicebank_details_text}\n"
            f"User-selected voicebank override: {selected_voicebank_text}\n"
            f"User-selected language override: {selected_language_text}\n"
            "Canonical current solfege settings (authoritative):\n"
            f"{solfege_settings_text}\n"
            "Current credit availability (authoritative, refreshed for this request):\n"
            f"{current_credit_availability_text}\n"
            "Synthesis quote instruction:\n"
            f"{current_synthesis_estimate_text}\n"
            "Active synthesis quote awaiting confirmation (authoritative; pass this "
            "exact quote_id to synthesize once the user confirms it):\n"
            f"{active_synthesis_quote_text}\n"
            "Repeat-expansion setting (authoritative):\n"
            f"{repeat_expansion_text}\n"
            f"{score_tools_text}"
        )
    )
    dynamic_prompt = (
        "Dynamic Context:\n"
        "AUTHORITATIVE CURRENT APPLICATION STATE: The values below are current and supersede "
        "any conflicting statements or assumptions in conversation history. Use them in tool "
        "decisions and user-facing replies.\n"
        f"{score_context_update_text}"
        f"Score status: {score_hint}.\n"
        "Score summary (if available):\n"
        f"{score_summary_text}\n"
        "Full parsed score JSON (if available):\n"
        f"{parsed_score_json_text}\n"
        "Voice-part planning signals (if available):\n"
        f"{voice_part_signals_text}\n"
        "Preprocess-derived mapping context (if available):\n"
        f"{preprocess_mapping_context_text}\n"
        "Latest attempted preprocess plan (if available):\n"
        f"{last_preprocess_plan_text}\n"
        f"{synthesis_context}"
        "End Dynamic Context."
    )
    return PromptBundle(
        static_prompt_text=static_prompt,
        dynamic_prompt_text=dynamic_prompt,
    )


def build_system_prompt(
    tools: List[Dict[str, Any]],
    score_available: bool,
    voicebank_ids: Optional[List[str]] = None,
    score_summary: Optional[Dict[str, Any]] = None,
    parsed_score_json: Optional[Dict[str, Any]] = None,
    voice_part_signals: Optional[Dict[str, Any]] = None,
    preprocess_mapping_context: Optional[Dict[str, Any]] = None,
    last_preprocess_plan: Optional[Dict[str, Any]] = None,
    voicebank_details: Optional[List[Dict[str, Any]]] = None,
    selected_voicebank_id: Optional[str] = None,
    selected_language: Optional[str] = None,
    score_context_updated: bool = False,
    solfege_settings: Optional[Dict[str, Any]] = None,
    current_credit_availability: Optional[Dict[str, Any]] = None,
    expand_repeats: bool = False,
    synthesis_max_duration_seconds: float = 300.0,
    role: Any = "default",
) -> str:
    """Build the full prompt for providers that do not support prompt caching."""
    bundle = build_prompt_bundle(
        tools=tools,
        score_available=score_available,
        voicebank_ids=voicebank_ids,
        score_summary=score_summary,
        parsed_score_json=parsed_score_json,
        voice_part_signals=voice_part_signals,
        preprocess_mapping_context=preprocess_mapping_context,
        last_preprocess_plan=last_preprocess_plan,
        voicebank_details=voicebank_details,
        selected_voicebank_id=selected_voicebank_id,
        selected_language=selected_language,
        score_context_updated=score_context_updated,
        solfege_settings=solfege_settings,
        current_credit_availability=current_credit_availability,
        expand_repeats=expand_repeats,
        synthesis_max_duration_seconds=synthesis_max_duration_seconds,
        role=role,
    )
    return bundle.full_prompt_text


def _is_preprocess_role(role: Any) -> bool:
    """Return True when prompt construction is for the preprocess LLM role."""
    role_value = getattr(role, "value", role)
    return str(role_value).strip().lower() == "preprocess"


def _load_system_prompt(*, include_preprocess_guidance: bool = False) -> str:
    """Load and combine system prompt templates from disk."""
    base_path = (
        _SYSTEM_PROMPT_PLANNER_BASE_PATH if include_preprocess_guidance else _SYSTEM_PROMPT_PATH
    )
    if not base_path.exists():
        raise FileNotFoundError(f"Missing system prompt template: {base_path}")
    base_prompt = base_path.read_text(encoding="utf-8")
    # The role line goes right after the opening identity line.
    identity, _, rest = base_prompt.partition("\n")
    role_line = _PREPROCESS_ROLE_LINE if include_preprocess_guidance else _DEFAULT_ROLE_LINE
    prompt_sections = [f"{identity}\n{role_line}\n{rest}"]
    if include_preprocess_guidance:
        if not _SYSTEM_PROMPT_PREPROCESS_PATH.exists():
            raise FileNotFoundError(
                f"Missing system prompt template: {_SYSTEM_PROMPT_PREPROCESS_PATH}"
            )
        prompt_sections.append(_SYSTEM_PROMPT_PREPROCESS_PATH.read_text(encoding="utf-8"))
    if include_preprocess_guidance and _SYSTEM_PROMPT_LESSONS_PATH.exists():
        lessons_prompt = _SYSTEM_PROMPT_LESSONS_PATH.read_text(encoding="utf-8")
        prompt_sections.append(lessons_prompt)
    if include_preprocess_guidance:
        prompt_sections.append(render_lint_rules_for_prompt())
        prompt_sections.append(render_postflight_validation_rules_for_prompt())
    return "\n\n---\n\n".join(prompt_sections)


def parse_llm_response(text: str) -> Optional[LlmResponse]:
    """Parse an LLM response JSON snippet into a structured response."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        # Strip optional fenced code blocks.
        cleaned = cleaned.strip("`")
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("json"):
            lines = lines[1:]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    snippet = cleaned[start : end + 1]
    try:
        payload = json.loads(snippet)
    except json.JSONDecodeError:
        return None
    raw_calls = payload.get("tool_calls", [])
    tool_calls: List[ToolCall] = []
    if isinstance(raw_calls, list):
        for entry in raw_calls:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "")).strip()
            if not name:
                continue
            arguments = entry.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            tool_calls.append(ToolCall(name=name, arguments=arguments))
    raw_message = payload.get("final_message")
    final_message = str(raw_message).strip() if raw_message is not None else ""
    include_score = bool(payload.get("include_score", False))
    raw_thought_summary = payload.get("thought_summary")
    thought_summary = (
        str(raw_thought_summary).strip() if raw_thought_summary is not None else ""
    )
    return LlmResponse(
        tool_calls=tool_calls,
        final_message=final_message,
        include_score=include_score,
        thought_summary=thought_summary,
    )
