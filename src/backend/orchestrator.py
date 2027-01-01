from __future__ import annotations

"""Chat orchestration layer that bridges LLM decisions and MCP tools."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple, get_args
import ast
import asyncio
import contextvars
import hashlib
import logging
import copy
import functools
import json
import os
import re
import time
import uuid

from pydantic import ValidationError

from src.backend.config import Settings
from src.backend.credit_retry import retry_credit_op
from src.backend.job_store import build_progress_payload
from src.backend.llm_client import LlmClient, LlmRole
from src.backend.llm_http import LlmConnectionError
from src.backend.quote_presentation import (
    QUOTE_PRESENTATION_INSTRUCTION,
    presented_quote,
    quote_presentation_schema,
    quote_presentation_problems,
    render_quote_presentation,
)
from src.backend.llm_prompt import (
    LlmResponse,
    PromptBundle,
    ToolCall,
    build_prompt_bundle,
    parse_llm_response,
)
from src.backend.message_catalog import backend_message
from src.backend.instrumental_midi_files import (
    INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY,
    INSTRUMENTAL_MIDI_STORAGE_PATH_KEYS,
    current_midi_signature,
    has_drums_without_numbers,
    instrumental_midi_storage_path,
    published_midi_matches,
    restore_published_midi,
)
from src.backend.mcp_client import McpRouter, McpToolError
from src.backend.gpu_errors import (
    GPU_ERROR_CATEGORY,
    GPU_ERROR_INTERNAL_CATEGORY,
    GPU_ERROR_INTERNAL_FAMILY,
    GPU_ERROR_PUBLIC_CODE,
    classify_gpu_infrastructure_error,
    classify_gpu_tool_error,
    format_gpu_resource_error_message,
)
from src.backend.job_store import JobStore, cpu_claim
from src.backend.firebase_app import get_firestore_client
from src.backend.app_help import APP_HELP
from src.backend.reverb import ReverbChange, ReverbSpace
from src.backend.sing_all import open_sing_all_result
from src.backend.sing_all_store import active_job_for_song, child_allowed, pdf_import_open
from src.backend.sing_all_prompts import quote_prompt, style_prompt
from src.backend.preprocess_dispatch import PreprocessDispatcher, PreprocessDispatchError
from src.backend.job_dispatch import (
    SING_ALL_RECONCILE_KIND,
    SYNTHESIS_JOB_KIND,
    JobDispatchError,
    JobDispatcher,
    job_route,
    premium_synthesis_route,
)
from src.backend.premium_routing import PremiumSynthesisRouting
from src.backend.language_selection import (
    collect_score_lyrics,
    normalize_language_code,
    resolve_synthesis_language,
)
from src.backend.session import SessionMusicXmlUnavailableError, SessionStore
from src.backend.storage_client import (
    copy_blob,
    delete_blob,
    download_bytes,
    upload_bytes,
    upload_file,
    upload_file_if_absent,
)
from src.api.audio import save_audio
from src.api.voice_parts import (
    build_preprocessing_required_action,
    finalize_review_materialization,
    synthesize_preflight_action_required,
)
from src.musicxml.solfege import GENERATED_LYRIC_NAME
from src.musicxml.performance_midi import (
    PERFORMANCE_MIDI_VERSION,
    build_instrumental_performance_midis,
)
from src.musicxml.instrument_programs import (
    apply_llm_program_assignments,
    carry_resolved_instrument_programs,
    settle_split_sources,
    drop_resolved_program_assignments,
    llm_program_assignments_from_summary,
)
from src.mcp.logging_utils import clear_log_context, get_logger, set_log_context, summarize_payload
from src.mcp.tools import list_tools
from src.musicxml.hidden_notation import visible_notes

TOOL_RESULT_PREFIX = "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
LLM_ERROR_FALLBACK = "LLM request failed. Please try again."
# Normal turns make 1-4 LLM calls, and a part-splitting turn with every repair
# attempt about 7. A turn that keeps calling the model past this without the
# user sending another message is stuck in a loop.
LLM_CALLS_PER_TURN_LIMIT = 10


@dataclass
class _LlmTurnBudget:
    """LLM calls made for one user message, including the jobs it starts."""

    reference: str
    started_at: float
    calls: int = 0
    stop_session_id: Optional[str] = None
    stop_user_id: Optional[str] = None
    stop_turn_id: Optional[str] = None
    stop_loop: Optional[asyncio.AbstractEventLoop] = None


class ChatTurnStopped(RuntimeError):
    """The latest user turn was stopped while chat work was in flight."""


class SynthesisStopped(Exception):
    """The take was stopped before its publication point."""


class PreprocessStopped(ChatTurnStopped):
    """A split was stopped or its input score was replaced before publication."""


@dataclass
class _PlannerV2State:
    """Planner v2's latest sheet and choices for one preprocess job; each repair builds on them."""

    score: Dict[str, Any]
    planning_context: Dict[str, Any]
    sheet: Any
    choices: Dict[str, Any]


class LlmTurnLimitReached(RuntimeError):
    """The turn reached LLM_CALLS_PER_TURN_LIMIT; carries the user-facing message."""


# Set when a user message arrives. Tasks and threads started for that turn copy
# the context, so they share the same budget object.
_llm_turn_budget: contextvars.ContextVar[Optional[_LlmTurnBudget]] = contextvars.ContextVar(
    "llm_turn_budget", default=None
)
_preprocess_job_context: contextvars.ContextVar[Optional[tuple[str, str]]] = contextvars.ContextVar(
    "preprocess_job_context", default=None
)
PREPROCESS_PLANNING_ERROR_MESSAGE = (
    "Couldn't create a line-preparation plan. Please retry the request."
)
MESSAGE_ONLY_FOLLOWUP_INSTRUCTIONS = (
    "Render only a concise user-facing message. No tools will be executed from "
    "this response, so return tool_calls as [] and do not claim that you are "
    "starting or completing further work."
)
PDF_IMPORT_ENDED_INSTRUCTIONS = (
    "The user uploaded a PDF score, and SightSinger was converting it into a score it can "
    "sing. That conversion has just ended; the payload says how. Tell the user in a short message, in "
    "the language of the conversation, using only what the payload says. No tools will be executed "
    "from this response, so return tool_calls as [] and do not claim that you are starting or "
    "completing further work.\n"
    "- pdf_import_result: the score is ready in the song. In this order:\n"
    "  1. Sum up what was fixed, from changes.\n"
    "  2. Say the doubts, if any: the places the conversion is still unsure of, for the user to compare "
    "with their PDF. For each, the bar, the part and what to look at.\n"
    "  3. Ask whether to Sing All, or which part to sing first, and which verse when the score "
    "summary lists several.\n"
    "  Call the parts by their names in parts.\n"
    "- pdf_import_round_ended: the conversion stopped before the score was finished. Say what it ran out "
    "of (budget, time; gave_up means it stopped by itself). If fixed_something, say what was fixed "
    "and what is still to do, that credits_charged credits were charged, that the score was not added "
    "to the song, and that the unfinished MusicXML can be downloaded from the card. Otherwise say "
    "that nothing was fixed and nothing was charged. When can_carry_on is false, do not say that the "
    "conversion can be continued.\n"
    "- pdf_import_failed: something went wrong on our side. Say that nothing was charged and suggest "
    "adding the PDF again, or a MusicXML file if they have one.\n"
    "Write plainly for a musician: name bars and parts, not files, tools, checks or internal terms."
)
QUOTE_PRESENTATION_REJECTION_DETAIL = (
    "Your quote_presentation did not match the quote payload, so nothing was shown "
    "to the user. Return quote_presentation again, copying the ids and numbers "
    "exactly from the payload."
)
MESSAGE_ONLY_REJECTION_DETAIL = (
    "Your previous reply called a tool. Nothing you proposed was executed, and "
    "that reply was not shown to the user. Reply in prose only, with tool_calls "
    "as []. If the result does not match what the user asked for, say so and "
    "ask the user how to proceed."
)
REPAIR_NOTICE_INSTRUCTIONS = (
    "This is a message-only notice that another attempt at preparing the selected "
    "part has started. No tools will be executed from this response. In one or two "
    "sentences, say what the problem with the previous attempt was and that another "
    "attempt to fix it has started. Do not ask the user anything or offer choices. "
    "Do not use the words preprocess or preprocessing. Do not claim the derived "
    "score or audio is ready."
)
REPAIR_NOTICE_REJECTION_DETAIL = (
    "Your previous reply called a tool. Nothing you proposed was executed, and that "
    "reply was not shown to the user. The next attempt is already running "
    "automatically. Reply in prose only, with tool_calls as [], and do not ask the "
    "user anything."
)
# A message-only reply that failed to parse but still carries a tool call. Its
# final_message would describe work that never runs, so it is rejected too.
_UNPARSED_TOOL_CALL_PATTERN = re.compile(r'"tool_calls"\s*:\s*\[\s*\{')
SYNTHESIS_ACTION_REQUIRED_MESSAGE_ONLY_INSTRUCTIONS = (
    "This is a terminal synthesis action_required result for an already-started "
    "background job. Render only a concise user-facing status message. No tools "
    "will be executed from this response, so return tool_calls as [] and do not "
    "claim that you are adding solfege, changing the score, retrying synthesis, "
    "or starting any further work. If the action is unsupported_lyric_language, "
    "explain that synthesis stopped because the lyrics cannot be phonemized by "
    "the current pronunciation engine. You may say the user can ask to add a "
    "generated solfege verse as a next step. If the action is "
    "synthesis_duration_limit_exceeded, explain that the selected score is too "
    "long for one render and state the available duration limit naturally. Do "
    "not echo the tool payload verbatim or promise that you can split, combine, "
    "or retry sections."
)
INSUFFICIENT_CREDITS_MESSAGE_ONLY_INSTRUCTIONS = (
    "This is a terminal insufficient-credit result before synthesis begins. "
    "Render only a concise user-facing message based on the error and "
    "allowed_next_actions in the payload. No tools will be executed from this "
    "response, so return tool_calls as []. Offer exactly the listed actions; "
    "do not suggest excerpts, ranges, retries, score changes, or any other "
    "recovery action."
)
REVIEW_PENDING_KEY = "_preprocess_review_pending"
EXPLICIT_VERSE_METADATA_KEY = "explicit_verse_number"
MISSING_ORIGINAL_SCORE_MESSAGE = (
    "Session is missing the original parsed score baseline required for preprocessing. "
    "Please re-upload the MusicXML file."
)
MAX_OUT_OF_SCOPE_SECTIONS = 10
MAX_SECTION_CHANGE_RATIO = 0.7
MAX_MEASURE_CHANGE_RATIO = 0.8
TOOL_REPARSE = "reparse"
TOOL_PREPARE_SYNTHESIS_QUOTE = "prepare_synthesis_quote"
ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY = "active_synthesis_quote_id"
# The chat turn whose reply presented the active quote. A quote can only be
# confirmed by a later turn: a message sent before the quote existed is not
# consent to it.
ACTIVE_SYNTHESIS_QUOTE_TURN_METADATA_KEY = "active_synthesis_quote_turn_id"
# A synthesis target is one part_id: synthesis accepts only single-line parts (a
# multi-voice raw part must be split first), so these selectors name nothing more.
# The model still sends them inconsistently between quote and synthesize, which
# changed the quote's render-choice hash, so they are dropped, not resolved.
IGNORED_SYNTHESIS_TARGET_FIELDS = (
    "voice_id",
    "voice_part_id",
    "source_voice_part_id",
    "allow_lyric_propagation",
)
TOOL_SYNTHESIZE = "synthesize"
TOOL_ADD_SOLFEGE_VERSE = "add_solfege_lyric_verse"
TOOL_MODIFY_SOLFEGE_SETTINGS = "modify_solfege_settings"
TOOL_PREPROCESS_VOICE_PARTS = "preprocess_voice_parts"
TOOL_START_PREPROCESS_WORKFLOW = "start_preprocess_voice_part_workflow"
TOOL_OPEN_SING_ALL = "open_sing_all"
# Read-only: how to use the app's on-screen controls, from config/app_help.md.
TOOL_APP_HELP = "app_help"
# The room of the player's mix. Nothing is sung again and nothing is charged.
TOOL_SET_REVERB = "set_reverb"
DEFAULT_LLM_TOOL_ALLOWLIST = {
    TOOL_APP_HELP,
    TOOL_REPARSE,
    TOOL_PREPARE_SYNTHESIS_QUOTE,
    TOOL_SYNTHESIZE,
    TOOL_ADD_SOLFEGE_VERSE,
    TOOL_MODIFY_SOLFEGE_SETTINGS,
    TOOL_START_PREPROCESS_WORKFLOW,
}
PREPROCESS_LLM_TOOL_ALLOWLIST = {TOOL_PREPROCESS_VOICE_PARTS}
LLM_TOOL_ALLOWLIST_BY_ROLE = {
    LlmRole.DEFAULT: DEFAULT_LLM_TOOL_ALLOWLIST,
    LlmRole.PREPROCESS: PREPROCESS_LLM_TOOL_ALLOWLIST,
}
TOOL_REPLACE_BIRTHDAY_NAME = "replace_birthday_name"
# Tools offered to the default LLM role only when the current score allows them.
# Their specs go in the per-request context, not the cached static prompt.
SCORE_LLM_TOOLS: Dict[str, Callable[[Dict[str, Any]], bool]] = {
    TOOL_REPLACE_BIRTHDAY_NAME: lambda summary: summary.get("demo_song") == "happy-birthday",
    TOOL_OPEN_SING_ALL: lambda summary: bool(summary.get("parts")),
    TOOL_SET_REVERB: lambda summary: bool(summary.get("parts")),
}
SET_REVERB_MESSAGE_ONLY_INSTRUCTIONS = (
    "This is a message-only follow-up for a set_reverb result. No tools will be executed from "
    "this response, so return tool_calls as []. If status is reverb_set, say in one short sentence "
    "which room and amount the mix now has. If status is room_required, nothing changed: ask which "
    "of the listed rooms the user wants. If the user also asked for something else, say it is not "
    "done yet and offer it."
)


class SynthesisActionRequired(RuntimeError):
    """Raised when synthesize returns a user-remediable action_required payload."""

    def __init__(self, payload: Dict[str, Any]) -> None:
        message = str(payload.get("message") or "Synthesis needs user action.").strip()
        super().__init__(message)
        self.payload = copy.deepcopy(payload)
        self.message = message or "Synthesis needs user action."


class SynthesisChatResponse(dict[str, Any]):
    """Chat payload retaining the exact detached synthesis task for streaming.

    The task is None when the job was dispatched to the synthesis worker: the
    stream then follows only the job document.
    """

    def __init__(self, payload: Dict[str, Any], task: Optional[asyncio.Task[Any]]) -> None:
        super().__init__(payload)
        self.synthesis_task = task


@dataclass(frozen=True)
class _BillingFinalizationResult:
    release_status: str
    complete: bool


class PreprocessPlanningError(RuntimeError):
    """Raised when the preprocess planner cannot produce a valid initial plan."""


class PreprocessToolError(RuntimeError):
    """Raised when preprocess_voice_parts fails for a reason no new plan can fix."""


class Orchestrator:
    """Coordinate sessions, LLM decisions, and synthesis tool calls."""
    def __init__(
        self,
        router: McpRouter,
        sessions: SessionStore,
        settings: Settings,
        llm_client: Optional[LlmClient],
    ) -> None:
        self._router = router
        self._sessions = sessions
        self._settings = settings
        self._llm_client = llm_client
        self._job_store = JobStore()
        self._logger = get_logger(__name__)
        self._logger.setLevel(logging.DEBUG)
        self._cached_voicebank: Optional[str] = None
        self._cached_voicebank_ids: Optional[List[str]] = None
        self._cached_voicebank_details: Optional[List[Dict[str, Any]]] = None
        self._llm_tool_allowlist = DEFAULT_LLM_TOOL_ALLOWLIST | PREPROCESS_LLM_TOOL_ALLOWLIST
        self._llm_tools_by_role = {
            role: list_tools(tool_names)
            for role, tool_names in LLM_TOOL_ALLOWLIST_BY_ROLE.items()
        }
        self._llm_tools = self._llm_tools_by_role[LlmRole.DEFAULT]
        self._score_tool_specs = list_tools(set(SCORE_LLM_TOOLS))
        # Running synthesis jobs in this process, by job ID: inline jobs, and on
        # the worker the dispatched job its request is running (so shutdown can
        # hand it back for a retry).
        self._synthesis_tasks: Dict[str, asyncio.Task] = {}
        self._preprocess_tasks: Dict[str, asyncio.Task] = {}
        # Outside "inline" mode a synthesis job runs on the GPU worker service,
        # inside the worker's request.
        self._synthesis_dispatcher = JobDispatcher(
            job_route(settings, SYNTHESIS_JOB_KIND),
            on_give_up=self._fail_undelivered_synthesis_job,
        )
        # Jobs of users the routing picks go to the premium (RTX) worker instead.
        from src.backend.job_dispatch import chimera_route
        cpu_route = chimera_route(settings)
        self._cpu_slots = asyncio.Semaphore(1)
        self._chimera_dispatcher = (
            JobDispatcher(cpu_route, on_give_up=self._fail_undelivered_synthesis_job)
            if cpu_route else None
        )
        premium_route = premium_synthesis_route(settings)
        self._premium_synthesis_dispatcher = (
            JobDispatcher(premium_route, on_give_up=self._fail_undelivered_synthesis_job)
            if premium_route is not None
            else None
        )
        self._premium_routing = PremiumSynthesisRouting(settings.synthesis_premium_routing)
        # One render slot per GPU MCP process: each serves one call at a time,
        # so MCP_GPU_WORKERS renders run at once and later ones wait for a slot.
        from src.soulx.runtime import RenderPool
        self._gpu_render_slots = RenderPool(max(1, settings.mcp_gpu_workers))
        # Outside "inline" mode a preprocess job runs on the worker service,
        # inside the worker's request, rather than as a task in this process.
        self._preprocess_dispatcher = PreprocessDispatcher(
            settings, on_give_up=self._fail_undelivered_preprocess_job
        )
        self._billing_finalization_tasks: Dict[
            str, asyncio.Task[_BillingFinalizationResult]
        ] = {}
        self._shutdown_finalization_failures: set[str] = set()
        self._shutdown_deadline: float | None = None
        self._shutdown_requested = asyncio.Event()
        self._chat_locks_guard = asyncio.Lock()
        self._chat_locks: Dict[str, asyncio.Lock] = {}
        self._settle_fault_injection_remaining: Dict[str, int] = {}
        self._release_fault_injection_remaining: Dict[str, int] = {}

    def begin_shutdown(self, deadline: float) -> None:
        """Publish shutdown to billing work before worker teardown can wake it."""
        if self._shutdown_deadline is None:
            self._shutdown_deadline = deadline
        self._shutdown_requested.set()

    def _remove_synthesis_task_if_current(
        self,
        job_id: str,
        done: asyncio.Task[Any],
    ) -> None:
        if self._synthesis_tasks.get(job_id) is done:
            self._synthesis_tasks.pop(job_id, None)

    async def shutdown_tasks(self, deadline: float) -> bool:
        """Cancel tracked background jobs and wait within the shared deadline."""
        self.begin_shutdown(deadline)
        assert self._shutdown_deadline is not None
        deadline = self._shutdown_deadline
        tasks = [
            task
            for task in (
                list(self._synthesis_tasks.values())
                + list(self._preprocess_tasks.values())
            )
            if not task.done()
        ]
        for task in tasks:
            task.cancel()
        await self._gpu_render_slots.close()
        remaining = max(0.0, deadline - time.monotonic())
        if tasks and remaining <= 0:
            self._logger.warning(
                "orchestrator_shutdown_tasks_incomplete count=%s",
                len(tasks),
            )
            return False
        done, pending = (
            await asyncio.wait(tasks, timeout=remaining) if tasks else (set(), set())
        )
        complete = not pending
        if pending:
            self._logger.warning(
                "orchestrator_shutdown_tasks_incomplete count=%s",
                len(pending),
            )
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                complete = False
                self._logger.error(
                    "orchestrator_shutdown_task_failed error=%r",
                    task.exception(),
                )

        finalizations = list(self._billing_finalization_tasks.items())
        if finalizations:
            remaining = max(0.0, deadline - time.monotonic())
            finalizer_done, finalizer_pending = await asyncio.wait(
                [task for _, task in finalizations],
                timeout=remaining,
            )
            if finalizer_pending:
                complete = False
                pending_ids = sorted(
                    job_id
                    for job_id, task in finalizations
                    if task in finalizer_pending
                )
                self._logger.warning(
                    "orchestrator_shutdown_finalizations_incomplete jobs=%s",
                    pending_ids,
                )
            for job_id, task in finalizations:
                if task not in finalizer_done:
                    continue
                if (
                    task.cancelled()
                    or task.exception() is not None
                    or not task.result().complete
                ):
                    complete = False
                    self._shutdown_finalization_failures.add(job_id)
        if self._shutdown_finalization_failures:
            complete = False
            self._logger.error(
                "orchestrator_shutdown_finalizations_failed jobs=%s",
                sorted(self._shutdown_finalization_failures),
            )
        return complete

    async def handle_chat(
        self,
        session_id: str,
        message: str,
        *,
        user_id: str,
        user_email: str,
        selected_voicebank_id: Optional[str] = None,
        selected_language: Optional[str] = None,
        expand_repeats: bool = False,
        score_player_takes: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        try:
            return await self._handle_chat_impl(
                session_id, message, user_id=user_id, user_email=user_email,
                selected_voicebank_id=selected_voicebank_id,
                selected_language=selected_language, expand_repeats=expand_repeats,
                score_player_takes=score_player_takes,
            )
        except ChatTurnStopped:
            stopped_message = backend_message("chat.stopped")
            await self._sessions.append_history(session_id, "assistant", stopped_message)
            return {"type": "chat_text", "message": stopped_message, "stopped": True}

    async def _handle_chat_impl(
        self,
        session_id: str,
        message: str,
        *,
        user_id: str,
        user_email: str,
        selected_voicebank_id: Optional[str] = None,
        selected_language: Optional[str] = None,
        expand_repeats: bool = False,
        score_player_takes: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Handle a chat message and return a response payload."""
        chat_lock = await self._get_chat_lock(session_id)
        if chat_lock.locked():
            return {
                "type": "chat_text",
                "message": (
                    "I am still processing your previous request. "
                    "Please wait for it to complete before sending another message."
                ),
            }
        async with chat_lock:
            busy = await self._preprocess_busy_response(session_id, user_id)
            if busy is not None:
                return busy
            if len(message) > self._settings.llm_max_message_chars:
                return {
                    "type": "chat_text",
                    "message": (
                        "Message too long. Please keep instructions under "
                        f"{self._settings.llm_max_message_chars} characters."
                    ),
                }
            if message.strip().startswith(TOOL_RESULT_PREFIX):
                return {
                    "type": "chat_text",
                    "message": "That request is not allowed.",
                }
            forced_voicebank_id = await self._normalize_selected_voicebank_id(selected_voicebank_id)
            if selected_voicebank_id and not forced_voicebank_id:
                return {
                    "type": "chat_error",
                    "message": "Selected AI voice is not available. Please choose another voice.",
                }
            forced_language = normalize_language_code(selected_language)
            if selected_language and forced_language is None:
                return {
                    "type": "chat_error",
                    "message": "Selected language is invalid. Use a lowercase language code such as en, es, ja, or zh.",
                }
            user_entry = await self._sessions.append_history(session_id, "user", message)
            turn_id = user_entry["id"]
            set_log_context(
                session_id=session_id,
                turn_id=turn_id,
                user_id=user_id,
            )
            _llm_turn_budget.set(
                _LlmTurnBudget(
                    reference=str(turn_id)[:8], started_at=time.monotonic(),
                    stop_session_id=session_id, stop_user_id=user_id,
                    stop_turn_id=str(turn_id), stop_loop=asyncio.get_running_loop(),
                )
            )
            # Log the UI-side selections that silently rewrite synthesis arguments,
            # so a trace never has to infer them from the model's behaviour.
            self._logger.info(
                "chat_selection session=%s selected_voicebank=%s selected_language=%s "
                "expand_repeats=%s",
                session_id,
                forced_voicebank_id,
                forced_language,
                expand_repeats,
            )
            self._logger.debug("chat_user session=%s message=%s", session_id, message)
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
            # This is the canonical balance snapshot for every LLM prompt in this
            # chat request. It deliberately stays request-scoped: a later user
            # message performs a fresh Firestore read after any top-up or billing
            # event has completed.
            current_credit_availability = await self._get_current_credit_availability(
                user_id,
            )
            current_score = snapshot.get("current_score")
            response_message = "Acknowledged."
            include_score = self._should_include_score(message)
            if current_score is None:
                return await self._chat_without_score(
                    snapshot,
                    session_id=session_id,
                    user_id=user_id,
                    user_email=user_email,
                    current_credit_availability=current_credit_availability,
                    selected_voicebank_id=forced_voicebank_id,
                    selected_language=forced_language,
                    expand_repeats=expand_repeats,
                )

            llm_response, llm_error = await self._decide_with_llm(
                snapshot,
                score_available=True,
                session_id=session_id,
                user_id=user_id,
                user_email=user_email,
                current_credit_availability=current_credit_availability,
                selected_voicebank_id=forced_voicebank_id,
                selected_language=forced_language,
                expand_repeats=expand_repeats,
            )
            if llm_error:
                response_message = llm_error
                await self._append_chat_reply(session_id, response_message)
                return {"type": "chat_error", "message": response_message}
            if llm_response is not None:
                if forced_language:
                    llm_response = replace(
                        llm_response,
                        tool_calls=self._apply_forced_language(
                            llm_response.tool_calls,
                            forced_language,
                        ),
                    )
                response_message = self._merge_thought_summary(
                    llm_response.final_message or response_message,
                    llm_response.thought_summary,
                    llm_response.tool_calls,
                )
                self._logger.debug(
                    "chat_llm session=%s response=%s",
                    session_id,
                    {
                        "tool_calls": [
                            {
                                "name": call.name,
                                "arguments": summarize_payload(call.arguments),
                            }
                            for call in llm_response.tool_calls
                        ],
                        "final_message": llm_response.final_message,
                        "include_score": llm_response.include_score,
                        "thought_summary": summarize_payload(llm_response.thought_summary),
                    },
                )
                if llm_response.thought_summary and any(
                    call.name == TOOL_PREPROCESS_VOICE_PARTS for call in llm_response.tool_calls
                ):
                    self._logger.debug(
                        "chat_llm_preprocess_thought_summary session=%s thought_summary=%s",
                        session_id,
                        llm_response.thought_summary,
                    )
            if llm_response is not None:
                response_message = self._merge_thought_summary(
                    llm_response.final_message or response_message,
                    llm_response.thought_summary,
                    llm_response.tool_calls,
                )
                if len(llm_response.tool_calls) > 1:
                    self._logger.warning(
                        "multiple_tool_calls_blocked session=%s count=%s tools=%s",
                        session_id,
                        len(llm_response.tool_calls),
                        [call.name for call in llm_response.tool_calls],
                    )
                    followup_response, followup_error = await self._decide_message_only_followup_with_llm(
                        snapshot,
                        self._build_multiple_tool_calls_followup_prompt(llm_response.tool_calls),
                        current_score["score"],
                        session_id=session_id,
                        current_credit_availability=current_credit_availability,
                        selected_voicebank_id=forced_voicebank_id,
                        selected_language=forced_language,
                        expand_repeats=expand_repeats,
                        instructions=(
                            "This is a message-only correction for an invalid response "
                            "that contained multiple tool calls. No tools will be "
                            "executed from this response. Explain that only one next "
                            "action can be handled at a time and ask the user to choose "
                            "or confirm the single next action."
                        ),
                    )
                    if followup_response is not None and followup_response.final_message:
                        response_message = self._format_followup_message_text(
                            followup_response.final_message
                        )
                    elif followup_error:
                        response_message = followup_error
                    await self._append_chat_reply(session_id, response_message)
                    return {"type": "chat_text", "message": response_message}
                if (self._should_start_preprocess_workflow(llm_response.tool_calls)
                        and await self._preprocess_handoff_refusal(user_id, session_id) is None):
                    explicit_verse_number = self._normalize_verse_number(
                        (snapshot.get("files") or {}).get(EXPLICIT_VERSE_METADATA_KEY)
                        if isinstance(snapshot.get("files"), dict)
                        else None
                    )
                    requires_verse_selection = self._tool_calls_require_verse_selection(
                        llm_response.tool_calls,
                        score=current_score["score"],
                        score_summary=snapshot.get("score_summary"),
                        explicit_verse_number=explicit_verse_number,
                    )
                    if requires_verse_selection:
                        action_required = self._build_verse_selection_required_action(
                            score=current_score["score"],
                            score_summary=snapshot.get("score_summary"),
                            tool_attempted=TOOL_START_PREPROCESS_WORKFLOW,
                            explicit_verse_number=explicit_verse_number,
                        )
                        response_message = await self._verse_selection_followup_message(
                            snapshot,
                            current_score["score"],
                            action_required,
                            default_message=response_message,
                            session_id=session_id,
                            user_id=user_id,
                            user_email=user_email,
                            current_credit_availability=current_credit_availability,
                            selected_voicebank_id=forced_voicebank_id,
                            selected_language=forced_language,
                            expand_repeats=expand_repeats,
                        )
                        await self._append_chat_reply(session_id, response_message)
                        return {
                            "type": "chat_text",
                            "message": response_message,
                            "action_required": action_required,
                        }
                    if not requires_verse_selection:
                        planning_context = self._build_preprocess_workflow_planning_context(
                            llm_response.tool_calls,
                            user_message=message,
                        )
                        # Stop is checked before the job starts; once it has started,
                        # its own reply is saved, so the turn never reports a running job as stopped.
                        await self._check_chat_turn_stopped()
                        start_response = await self._start_preprocess_job(
                            session_id,
                            current_score["score"],
                            [],
                            initial_message=response_message,
                            initial_thought_summary=llm_response.thought_summary,
                            user_id=user_id,
                            user_email=user_email,
                            planning_context=planning_context,
                            originating_turn_id=turn_id,
                        )
                        await self._sessions.append_history(
                            session_id, "assistant", start_response.get("message") or response_message
                        )
                        return start_response
                if self._should_start_preprocess_job(llm_response.tool_calls):
                    explicit_verse_number = self._normalize_verse_number(
                        (snapshot.get("files") or {}).get(EXPLICIT_VERSE_METADATA_KEY)
                        if isinstance(snapshot.get("files"), dict)
                        else None
                    )
                    requires_verse_selection = self._tool_calls_require_verse_selection(
                        llm_response.tool_calls,
                        score=current_score["score"],
                        score_summary=snapshot.get("score_summary"),
                        explicit_verse_number=explicit_verse_number,
                    )
                    if not requires_verse_selection:
                        await self._append_chat_reply(session_id, response_message)
                        return await self._start_preprocess_job(
                            session_id,
                            current_score["score"],
                            llm_response.tool_calls,
                            initial_message=response_message,
                            initial_thought_summary=llm_response.thought_summary,
                            user_id=user_id,
                            user_email=user_email,
                            originating_turn_id=turn_id,
                        )

                response = await self._run_llm_tool_workflow(
                    session_id,
                    snapshot,
                    current_score["score"],
                    llm_response.tool_calls,
                    initial_response_message=response_message,
                    initial_include_score=llm_response.include_score,
                    initial_thought_block=self._format_thought_summary_block(
                        llm_response.thought_summary,
                        llm_response.tool_calls,
                    ),
                    initial_thought_summary=llm_response.thought_summary,
                    user_id=user_id,
                    user_email=user_email,
                    current_credit_availability=current_credit_availability,
                    forced_voicebank_id=forced_voicebank_id,
                    forced_language=forced_language,
                    expand_repeats=expand_repeats,
                    score_player_takes=score_player_takes,
                    workflow_user_message=message,
                    originating_turn_id=turn_id,
                )
                await self._append_chat_reply(session_id, str(response.get("message", "")))
                return response

            if include_score:
                response = {
                    "type": "chat_text",
                    "message": response_message,
                    "current_score": current_score,
                }
            else:
                response = {"type": "chat_text", "message": response_message}

            await self._append_chat_reply(session_id, response_message)
            return response

    async def _chat_without_score(
        self,
        snapshot: Dict[str, Any],
        *,
        session_id: str,
        user_id: str,
        user_email: str,
        current_credit_availability: Optional[Dict[str, int]],
        selected_voicebank_id: Optional[str],
        selected_language: Optional[str],
        expand_repeats: bool,
    ) -> Dict[str, Any]:
        """A chat turn before any score is uploaded.

        The model sees "Score status: missing". Only `app_help` runs: every other tool needs a
        score, so it is refused to the model, which asks the user to upload one.
        """
        llm_response, llm_error = await self._decide_with_llm(
            snapshot,
            score_available=False,
            session_id=session_id,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            selected_voicebank_id=selected_voicebank_id,
            selected_language=selected_language,
            expand_repeats=expand_repeats,
        )
        if llm_error or llm_response is None:
            response_message = llm_error or LLM_ERROR_FALLBACK
            await self._append_chat_reply(session_id, response_message)
            return {"type": "chat_error", "message": response_message}
        tool_calls = llm_response.tool_calls
        self._logger.debug(
            "chat_llm session=%s score=missing response=%s",
            session_id,
            {
                "tool_calls": [
                    {"name": call.name, "arguments": summarize_payload(call.arguments)}
                    for call in tool_calls
                ],
                "final_message": llm_response.final_message,
            },
        )
        if not tool_calls:
            response_message = llm_response.final_message or LLM_ERROR_FALLBACK
            await self._append_chat_reply(session_id, response_message)
            return {"type": "chat_text", "message": response_message}
        refused = [call.name for call in tool_calls if call.name != TOOL_APP_HELP]
        if refused:
            self._logger.warning("no_score_tools_refused session=%s tools=%s", session_id, refused)
            followup_prompt = json.dumps(
                {"status": "score_required", "refused_tools": refused}, sort_keys=True
            )
        else:
            result = await self._execute_tool_calls(
                session_id,
                {},
                tool_calls,
                user_id=user_id,
                score_summary=None,
                user_email=user_email,
                explicit_verse_number=None,
            )
            followup_prompt = result.followup_prompt or ""
        followup_response, followup_error = await self._decide_message_only_followup_with_llm(
            snapshot,
            followup_prompt,
            None,
            session_id=session_id,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            selected_voicebank_id=selected_voicebank_id,
            selected_language=selected_language,
            expand_repeats=expand_repeats,
        )
        if followup_response is not None and followup_response.final_message:
            response_message = self._format_followup_message_text(followup_response.final_message)
        else:
            response_message = followup_error or LLM_ERROR_FALLBACK
        await self._append_chat_reply(session_id, response_message)
        return {"type": "chat_text", "message": response_message}

    async def _append_chat_reply(self, session_id: str, message: str) -> None:
        await self._check_chat_turn_stopped()
        await self._sessions.append_history(session_id, "assistant", message)

    async def _get_chat_lock(self, session_id: str) -> asyncio.Lock:
        """Return the per-session chat lock, creating it lazily."""
        async with self._chat_locks_guard:
            lock = self._chat_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._chat_locks[session_id] = lock
            return lock

    async def _check_chat_turn_stopped(self) -> None:
        budget = _llm_turn_budget.get()
        if budget is None or not budget.stop_turn_id:
            return
        try:
            snapshot = await self._sessions.get_snapshot(
                budget.stop_session_id, budget.stop_user_id
            )
            if (snapshot.get("files") or {}).get("stopTurnId") == budget.stop_turn_id:
                raise ChatTurnStopped
        except ChatTurnStopped:
            raise
        except Exception:
            self._logger.exception("chat_stop_marker_read_failed")

    def _check_chat_turn_stopped_from_thread(self) -> None:
        budget = _llm_turn_budget.get()
        if budget is None or not budget.stop_turn_id or budget.stop_loop is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._check_chat_turn_stopped(), budget.stop_loop
            )
            future.result(timeout=10)
        except ChatTurnStopped:
            raise
        except Exception:
            self._logger.exception("chat_stop_marker_read_failed")

    async def _synthesize(
        self,
        session_id: str,
        score: Dict[str, Any],
        arguments: Dict[str, Any],
        *,
        job_id: Optional[str] = None,
        user_id: Optional[str] = None,
        output_storage_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the synthesize + save_audio flow for a session."""
        synth_args = dict(arguments)
        # Verse selection is resolved at parse/reparse stage.
        synth_args.pop("verse_number", None)
        synth_args.setdefault("expand_repeats", False)
        synth_args["score"] = score
        if synth_args.get("_chimera"):
            combined = synth_args["_chimera"].get("engine") == "chimera_soulx"
            async with self._gpu_render_slots.slot(True) if combined else self._cpu_slots:
                return await self._render_and_save_audio(
                    session_id, score, synth_args, job_id=job_id, user_id=user_id,
                    output_storage_path=output_storage_path)
        if "voicebank" not in synth_args:
            synth_args["voicebank"] = await self._resolve_voicebank()
        skip_default_voice_id = bool(synth_args.pop("_skip_default_voice_id", False))
        if "voice_id" not in synth_args and self._settings.default_voice_id and not skip_default_voice_id:
            synth_args["voice_id"] = self._settings.default_voice_id
        if job_id is not None:
            synth_args["progress_job_id"] = job_id
        async with self._gpu_render_slots.slot(False):
            return await self._render_and_save_audio(
                session_id,
                score,
                synth_args,
                job_id=job_id,
                user_id=user_id,
                output_storage_path=output_storage_path,
            )

    async def _render_and_save_audio(
        self,
        session_id: str,
        score: Dict[str, Any],
        synth_args: Dict[str, Any],
        *,
        job_id: Optional[str],
        user_id: Optional[str],
        output_storage_path: Optional[str],
    ) -> Dict[str, Any]:
        """Render on the GPU MCP worker, encode the take and store it."""
        self._logger.info("mcp_call tool=synthesize session=%s", session_id)
        native = synth_args.get("_chimera")
        if native:
            from src.chimera.engine import render

            async def monitor(fraction):
                if job_id and not await asyncio.to_thread(
                    self._job_store.update_job_progress, job_id, status="running", step="render",
                    message="Singing...", progress=.05 + .8 * fraction
                ):
                    raise SynthesisStopped

            synth_result = await render(score, synth_args, monitor,
                **({"pool":self._gpu_render_slots} if native.get("engine")=="chimera_soulx" else {}))
            if job_id and not await asyncio.to_thread(
                self._job_store.pass_stop_point, job_id, chimera_frames=len(synth_result["waveform"])
            ):
                raise SynthesisStopped
        else:
            synth_result = await asyncio.to_thread(
                self._router.call_tool, "synthesize", synth_args
            )
        if not isinstance(synth_result, dict):
            raise RuntimeError(
                f"Synthesize returned non-object result: {type(synth_result).__name__}"
            )
        if str(synth_result.get("status") or "").strip() == "action_required":
            self._logger.warning(
                "synthesize_action_required session=%s result=%s",
                session_id,
                summarize_payload(synth_result),
            )
            raise SynthesisActionRequired(synth_result)
        if str(synth_result.get("status") or "").strip() == "stopped":
            raise SynthesisStopped
        if "waveform" not in synth_result or "sample_rate" not in synth_result:
            self._logger.warning(
                "synthesize_non_audio_result session=%s result=%s",
                session_id,
                summarize_payload(synth_result),
            )
            status = str(synth_result.get("status") or "").strip()
            reason = str(synth_result.get("reason") or "").strip()
            message = str(synth_result.get("message") or "").strip()
            hint = f" status={status}" if status else ""
            if reason:
                hint += f" reason={reason}"
            if message:
                hint += f" message={message}"
            raise RuntimeError(
                "Synthesize did not return audio waveform."
                + (hint if hint else f" result={summarize_payload(synth_result)}")
            )
        waveform = synth_result["waveform"]
        sample_rate = synth_result["sample_rate"]
        audio_format = (self._settings.audio_format or "wav").lower()
        if audio_format != "mp3":
            audio_format = "wav"
        extension = "mp3" if audio_format == "mp3" else "wav"
        file_name = f"audio-{uuid.uuid4().hex}.{extension}"
        output_path = self._sessions.session_dir(session_id) / file_name
        lossless_output_path = output_path
        lossless_storage_path = output_storage_path if extension == "wav" else None
        if extension != "wav":
            lossless_output_path = output_path.with_suffix(".source.wav")
            await asyncio.to_thread(
                save_audio,
                waveform,
                lossless_output_path,
                sample_rate=sample_rate,
                format="wav",
            )
            if self._settings.backend_use_storage and job_id and user_id:
                lossless_storage_path = _job_storage_lossless_output_path(
                    user_id, session_id, job_id
                )
                if native and output_storage_path:
                    lossless_storage_path = output_storage_path.rsplit("/", 1)[0] + "/source.wav"
        save_args = {
            "waveform": waveform,
            "output_path": str(output_path.relative_to(self._settings.project_root)),
            "sample_rate": sample_rate,
            "format": audio_format,
        }
        if audio_format == "mp3":
            save_args["mp3_bitrate"] = self._settings.audio_mp3_bitrate
        if job_id is not None:
            proceed = await asyncio.to_thread(
                self._job_store.update_job_progress if native else self._job_store.update_job,
                job_id,
                status="running",
                step="encode",
                message="Capturing the take...",
                progress=0.9,
            )
            if native and not proceed:
                raise SynthesisStopped
        self._logger.info("mcp_call tool=save_audio session=%s", session_id)
        if native:
            save_result = await asyncio.to_thread(save_audio, **{**save_args, "output_path": output_path})
        else:
            save_result = await asyncio.to_thread(self._router.call_tool, "save_audio", save_args)
        duration = save_result.get("duration_seconds", 0.0)
        if self._settings.backend_use_storage and output_storage_path:
            await asyncio.to_thread(
                upload_file,
                self._settings.storage_bucket,
                output_path,
                output_storage_path,
                "audio/mpeg" if extension == "mp3" else "audio/wav",
            )
            if lossless_storage_path and lossless_storage_path != output_storage_path:
                await asyncio.to_thread(
                    upload_file,
                    self._settings.storage_bucket,
                    lossless_output_path,
                    lossless_storage_path,
                    "audio/wav",
                )
            if not native and await self._is_current_job(session_id, user_id, job_id):
                await self._sessions.set_audio(
                    session_id, output_path, duration, storage_path=output_storage_path
                )
        elif not native and await self._is_current_job(session_id, user_id, job_id):
            await self._sessions.set_audio(session_id, output_path, duration)
        response = {
            "type": "chat_audio",
            "message": "Here is the rendered audio.",
            "audio_url": f"/sessions/{session_id}/audio?file={file_name}",
            "output_path": str(output_path.relative_to(self._settings.project_root)),
            "output_storage_path": output_storage_path,
            "lossless_output_path": str(
                lossless_output_path.relative_to(self._settings.project_root)
            ),
            "lossless_output_storage_path": lossless_storage_path,
            "duration_seconds": duration,
        }
        if native:
            response["billable_seconds"] = synth_result["billable_seconds"]
        self._write_e2e_synthesis_record(session_id, score, synth_args, response)
        return response

    async def _is_current_job(
        self, session_id: str, user_id: Optional[str], job_id: Optional[str]
    ) -> bool:
        """True unless a newer job has become the session's current one.

        A take that finishes after a newer one started still completes (its own
        job keeps its audio), but must not replace the session's current take.
        """
        if job_id is None:
            return True
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        current_job_id = snapshot.get("current_job_id")
        if current_job_id and current_job_id != job_id:
            self._logger.info(
                "synthesis_current_audio_kept session=%s job=%s current_job=%s",
                session_id,
                job_id,
                current_job_id,
            )
            return False
        return True

    def _write_e2e_synthesis_record(
        self,
        session_id: str,
        score: Dict[str, Any],
        synth_args: Dict[str, Any],
        response: Dict[str, Any],
    ) -> None:
        """Capture non-sensitive provenance for the local UI regression harness."""
        if (
            self._settings.app_env.lower() != "test"
            or os.getenv("BACKEND_E2E_TEST_MODE", "").strip() != "1"
        ):
            return
        payload = {
            "score_sha256": hashlib.sha256(
                json.dumps(score, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest(),
            "source_musicxml_path": score.get("source_musicxml_path"),
            "part_id": synth_args.get("part_id"),
            "part_index": synth_args.get("part_index"),
            "lyric_selection": synth_args.get("lyric_selection"),
            "output_path": response.get("output_path"),
            "duration_seconds": response.get("duration_seconds"),
        }
        output_dir = self._settings.data_dir / "e2e-synthesis"
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / f"{session_id}.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )

    async def _capture_job_input(self, session_id, user_id, job_id):
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        if not snapshot.get("score_id") or not (snapshot.get("current_score") or {}).get("version"):
            raise ValueError("Upload a score before starting a new job.")
        files = snapshot.get("files") or {}
        source = await self._sessions.ensure_active_musicxml(session_id, user_id)
        content = source.read_bytes()
        target = self._sessions.session_dir(session_id) / "jobs" / job_id / "input.xml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        storage_path = None
        if self._settings.backend_use_storage:
            storage_path = _job_storage_input_path(user_id, session_id, job_id, ".xml")
            await asyncio.to_thread(upload_file, self._settings.storage_bucket, target,
                                    storage_path, "application/xml")
        return str(target.relative_to(self._settings.project_root)), storage_path, {
            "scoreId": snapshot.get("score_id"),
            "scoreVersionNo": (snapshot.get("current_score") or {}).get("version"),
            "inputSha256": hashlib.sha256(content).hexdigest(),
            "inputFileName": files.get("musicxml_name"),
            "scoreTitle": (snapshot.get("score_summary") or {}).get("title"),
            # The built-in demo song this job sings, from the marker inside its
            # MusicXML; None for a user's own score.
            "demoSongId": (snapshot.get("score_summary") or {}).get("demo_song"),
            "provenanceStatus": "captured",
        }

    async def _start_synthesis_job(
        self,
        session_id: str,
        score: Dict[str, Any],
        arguments: Dict[str, Any],
        *,
        user_id: str,
        user_email: Optional[str] = None,
        job_id: Optional[str] = None,
        billing_components: Optional[List[str]] = None,
        originating_turn_id: Optional[str] = None,
        parent: Optional[Dict[str, str]] = None,
        defer_dispatch: bool = False,
    ) -> Dict[str, Any]:
        """Create a Firestore job and start it: here, or on the synthesis worker.

        A job already running in the session keeps running; the newer job
        becomes the session's current one.
        """
        retry_existing = False
        if parent is not None:
            job_id = parent["childJobId"]
            existing = await asyncio.to_thread(self._job_store.get_job, job_id)
            if existing is not None:
                active_task = self._synthesis_tasks.get(job_id)
                if (existing.get("status") != "queued"
                        or (active_task is not None and not active_task.done())):
                    return SynthesisChatResponse({"type": "chat_progress", "job_id": job_id}, None)
                if existing.get("engine") in ("chimera","chimera_soulx") and existing.get("synthesisSpecJson"):
                    route = existing.get("dispatchRoute")
                    dispatcher = (self._chimera_dispatcher if route == "chimera" else
                                  self._premium_synthesis_dispatcher if route == "premium" else self._synthesis_dispatcher)
                    if (dispatcher is None or dispatcher.route.variant != route
                            or (route == "chimera") != (existing["engine"] == "chimera")
                            or existing.get("chimeraPlan") != arguments.get("_chimera")
                            or existing.get("parentJobId") != parent["jobId"]):
                        raise ValueError("Invalid CHIMERA retry snapshot")
                    await dispatcher.dispatch(job_id)
                    return SynthesisChatResponse({"type": "chat_progress", "job_id": job_id}, None)
                retry_existing = True
        elif job_id is None:
            job_id = uuid.uuid4().hex
        render_type = arguments.get("render_type")
        output_storage_path = None
        if self._settings.backend_use_storage:
            output_storage_path = _job_storage_output_path(
                user_id, session_id, job_id, self._settings.audio_format
            )
        voicebank_metadata = await self._build_synthesis_voicebank_metadata(arguments)
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        audio_track = self._build_synthesis_audio_track_metadata(
            score, arguments, score_summary=snapshot.get("score_summary")
        )
        input_path, job_input_storage_path, provenance = await self._capture_job_input(
            session_id, user_id, job_id
        )
        native = arguments.get("_chimera")
        if native:
            audio_track = {**(audio_track or {}), "score_zero_seconds": 0.4, "engine": native["engine"]}
        create_fields = dict(
            job_id=job_id, user_id=user_id, status="queued",
            input_path=job_input_storage_path or input_path,
            render_type=render_type if isinstance(render_type, str) else None,
            originating_turn_id=originating_turn_id,
            voicebank_metadata=voicebank_metadata, audio_track=audio_track,
            expand_repeats=bool(arguments.get("expand_repeats", False)),
            provenance=provenance,
        )
        if parent is None:
            await self._sessions.create_current_job(session_id, self._job_store, **create_fields)
        elif not retry_existing:
            await asyncio.to_thread(self._job_store.create_job, session_id=session_id, **create_fields)
        await asyncio.to_thread(
            self._job_store.update_job,
            job_id,
            status="queued",
            step="queued",
            message="Got it, getting ready to sing...",
            progress=0.0,
            **({"engine": native["engine"], "chimeraPlan": native,
                "pricingUnitSeconds": native["pricingUnitSeconds"],
                "pricingVersion": native["pricingVersion"], "pricingDigest": native["pricingDigest"],
                "scoreZeroFrame": 19200, "tailFrames": 28800, "sampleRate": 48000} if native else {}),
            **({"parentJobId": parent["jobId"], "parentItemId": parent["itemId"]}
               if parent is not None else {}),
        )
        accepted = {
            "type": "chat_progress",
            "message": "Give me a moment to prepare the take...",
            "progress_url": _job_progress_url(session_id, job_id),
            "job_id": job_id,
        }
        if defer_dispatch or self._synthesis_dispatcher.mode != "inline":
            await self._dispatch_synthesis_job(
                session_id,
                job_id,
                user_id=user_id,
                user_email=user_email,
                score=score,
                arguments=arguments,
                input_path=input_path,
                output_storage_path=output_storage_path,
                billing_components=billing_components,
                originating_turn_id=originating_turn_id,
                enqueue=not defer_dispatch,
                sing_all_take=parent is not None,
            )
            return SynthesisChatResponse(accepted, None)
        task = asyncio.create_task(
            self._run_synthesis_job(
                session_id,
                copy.deepcopy(score),
                arguments,
                job_id,
                user_id,
                input_path=input_path,
                storage_input_path=job_input_storage_path,
                job_input_storage_path=job_input_storage_path,
                output_storage_path=output_storage_path,
                billing_components=billing_components,
                originating_turn_id=originating_turn_id,
                **({"parent_job_id_hint": parent["jobId"]} if parent is not None else {}),
            )
        )
        self._synthesis_tasks[job_id] = task

        def _cleanup(done: asyncio.Task) -> None:
            self._remove_synthesis_task_if_current(job_id, done)

        task.add_done_callback(_cleanup)
        return SynthesisChatResponse(accepted, task)

    async def _start_preprocess_job(
        self,
        session_id: str,
        score: Dict[str, Any],
        tool_calls: List[ToolCall],
        *,
        initial_message: str,
        initial_thought_summary: str,
        user_id: str,
        user_email: str,
        planning_context: Optional[Dict[str, Any]] = None,
        originating_turn_id: Optional[str] = None,
        parent: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Create a background preprocess job and return a pollable response."""
        signals = score.get("voice_part_signals")
        if isinstance(signals, dict) and signals.get("has_lyric_sources") is False:
            action_required = {
                "status": "action_required",
                "action": "lyrics_required_for_line_preparation",
                "code": "lyrics_required_for_line_preparation",
                "message": (
                    "This score has no lyrics to copy into a prepared singing line. "
                    "A single-line part can be sung in solfege; for a part with "
                    "multiple lines or chords, add lyrics and upload the score again."
                ),
            }
            return {
                "type": "chat_text",
                "message": action_required["message"],
                "action_required": action_required,
            }
        if parent is None:
            busy = await self._preprocess_busy_response(session_id, user_id)
            if busy is not None:
                return busy
        job_id = parent["childJobId"] if parent is not None else uuid.uuid4().hex
        retry_existing = False
        if parent is not None:
            existing = await asyncio.to_thread(self._job_store.get_job, job_id)
            if existing is not None:
                active_task = self._preprocess_tasks.get(session_id)
                if (existing.get("status") != "queued"
                        or (active_task is not None and not active_task.done())):
                    return {"type": "chat_progress", "job_id": job_id}
                retry_existing = True
        input_path, storage_path, provenance = await self._capture_job_input(
            session_id, user_id, job_id
        )
        create_fields = dict(
            job_id=job_id, user_id=user_id, status="queued",
            render_type="preprocess", input_path=storage_path or input_path,
            provenance=provenance, originating_turn_id=originating_turn_id,
        )
        if parent is None:
            await self._sessions.create_current_job(session_id, self._job_store, **create_fields)
        elif not retry_existing:
            await asyncio.to_thread(self._job_store.create_job, session_id=session_id, **create_fields)
        await asyncio.to_thread(
            self._job_store.update_job,
            job_id,
            status="queued",
            step="preprocess",
            message=initial_message,
            progress=0.0,
            jobKind="preprocess",
            **({"parentJobId": parent["jobId"], "parentItemId": parent["itemId"]}
               if parent is not None else {}),
        )
        if self._preprocess_dispatcher.mode != "inline":
            return await self._dispatch_preprocess_job(
                session_id,
                job_id,
                tool_calls,
                user_email=user_email,
                initial_message=initial_message,
                initial_thought_summary=initial_thought_summary,
                planning_context=planning_context,
                originating_turn_id=originating_turn_id,
            )
        task = asyncio.create_task(
            self._run_preprocess_job(
                session_id,
                copy.deepcopy(score),
                list(tool_calls),
                job_id,
                user_id,
                user_email,
                initial_message=initial_message,
                initial_thought_summary=initial_thought_summary,
                planning_context=copy.deepcopy(planning_context)
                if isinstance(planning_context, dict)
                else None,
                originating_turn_id=originating_turn_id,
                **({"parent_job_id_hint": parent["jobId"]} if parent is not None else {}),
            )
        )
        self._preprocess_tasks[session_id] = task

        def _cleanup(_: asyncio.Task) -> None:
            self._preprocess_tasks.pop(session_id, None)

        task.add_done_callback(_cleanup)
        return {
            "type": "chat_progress",
            "message": initial_message,
            "progress_url": _job_progress_url(session_id, job_id),
            "job_id": job_id,
        }

    async def _preprocess_busy_response(
        self, session_id: str, user_id: str
    ) -> Optional[Dict[str, Any]]:
        """Return the "still preparing" reply while the session has a preprocess job running."""
        busy = {
            "type": "chat_text",
            "message": (
                "I am still preparing the derived score from your previous request. "
                "Please wait for it to finish before sending another message."
            ),
        }
        existing = self._preprocess_tasks.get(session_id)
        if existing and not existing.done():
            return busy
        if self._preprocess_dispatcher.mode == "inline":
            return None
        # The job runs on the worker service, so only the job store knows.
        latest = await asyncio.to_thread(
            self._job_store.get_latest_job_by_session,
            user_id=user_id,
            session_id=session_id,
        )
        if latest is None:
            return None
        _, job = latest
        if job.get("jobKind") != "preprocess" or job.get("status") not in {"queued", "running"}:
            return None
        if self._preprocess_job_is_abandoned(job):
            return None
        return busy

    def _preprocess_job_is_abandoned(self, job: Dict[str, Any]) -> bool:
        """True when a running job's worker stopped renewing its lease long ago.

        A worker that is killed outright cannot mark its job failed. Its lease
        then lapses, and after one more lease period nothing is retrying it, so
        the session should not stay blocked behind it.
        """
        if job.get("status") != "running":
            return False
        lease_expires_at = job.get("leaseExpiresAt")
        if not isinstance(lease_expires_at, datetime):
            return False
        grace = timedelta(seconds=self._settings.preprocess_job_lease_seconds)
        return lease_expires_at + grace < datetime.now(timezone.utc)

    async def _dispatch_preprocess_job(
        self,
        session_id: str,
        job_id: str,
        tool_calls: List[ToolCall],
        *,
        user_email: str,
        initial_message: str,
        initial_thought_summary: str,
        planning_context: Optional[Dict[str, Any]],
        originating_turn_id: Optional[str],
    ) -> Dict[str, Any]:
        """Save what the worker needs to run the job, then hand it to the worker."""
        budget = _llm_turn_budget.get()
        spec = {
            "toolCalls": [
                {"name": call.name, "arguments": call.arguments} for call in tool_calls
            ],
            "planningContext": planning_context if isinstance(planning_context, dict) else None,
            "initialMessage": initial_message,
            "initialThoughtSummary": initial_thought_summary,
            "originatingTurnId": originating_turn_id,
            "userEmail": user_email,
            # The job's LLM calls count against the turn that started it.
            "llmCallsUsed": budget.calls if budget is not None else 0,
        }
        # Stored as JSON text: Firestore cannot hold arrays nested in arrays.
        await asyncio.to_thread(
            self._job_store.update_job,
            job_id,
            preprocessSpecJson=json.dumps(spec, sort_keys=True),
        )
        try:
            await self._preprocess_dispatcher.dispatch(job_id)
        except PreprocessDispatchError as exc:
            self._logger.error(
                "preprocess_dispatch_failed session=%s job=%s error=%s",
                session_id,
                job_id,
                exc,
            )
            await self._fail_undelivered_preprocess_job(job_id)
            return {
                "type": "chat_error",
                "message": backend_message("job.preprocess_dispatch_failed"),
            }
        self._logger.info(
            "preprocess_job_dispatched session=%s job=%s mode=%s",
            session_id,
            job_id,
            self._preprocess_dispatcher.mode,
        )
        return {
            "type": "chat_progress",
            "message": initial_message,
            "progress_url": _job_progress_url(session_id, job_id),
            "job_id": job_id,
        }

    async def _fail_undelivered_preprocess_job(self, job_id: str) -> None:
        """Fail a job the worker never finished running, unless it already finished."""
        message = backend_message("job.preprocess_dispatch_failed")
        try:
            await asyncio.to_thread(
                self._job_store.fail_job_if_active,
                job_id,
                message=message,
                error="dispatch_failed",
                job_kind="preprocess",
            )
        except Exception as exc:
            self._logger.error(
                "preprocess_dispatch_fail_update_failed job=%s error=%s", job_id, exc
            )

    async def run_dispatched_preprocess_job(
        self,
        job_id: str,
        job: Dict[str, Any],
        *,
        attempt: int,
        worker_id: str,
    ) -> None:
        """Run a claimed preprocess job inside the worker's request.

        The worker's lease is renewed while the job runs. If the request is
        cancelled (the instance is shutting down) and attempts remain, the job
        goes back to the queue for the dispatcher's retry instead of failing.
        """
        session_id = str(job.get("sessionId") or "")
        user_id = str(job.get("userId") or "")
        try:
            spec = json.loads(str(job.get("preprocessSpecJson") or ""))
        except json.JSONDecodeError:
            spec = None
        if not session_id or not user_id or not isinstance(spec, dict):
            self._logger.error("preprocess_dispatched_job_invalid job=%s", job_id)
            await self._fail_undelivered_preprocess_job(job_id)
            return
        lease_seconds = self._settings.preprocess_job_lease_seconds
        max_attempts = self._settings.preprocess_job_max_dispatch_attempts

        async def release_for_retry() -> bool:
            if attempt >= max_attempts:
                return False
            released = await asyncio.to_thread(
                self._job_store.release_preprocess_job_for_retry,
                job_id,
                worker_id=worker_id,
                message=backend_message("job.preprocess_retrying"),
            )
            self._logger.warning(
                "preprocess_job_released_for_retry job=%s attempt=%s released=%s",
                job_id,
                attempt,
                released,
            )
            return released

        try:
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
        except (KeyError, PermissionError):
            self._logger.error(
                "preprocess_dispatched_job_session_missing session=%s job=%s",
                session_id,
                job_id,
            )
            await self._fail_undelivered_preprocess_job(job_id)
            return
        except Exception:
            # Possibly transient (Firestore, Cloud Storage): hand the job back
            # now, so the dispatcher's retry need not wait out this lease.
            if not await release_for_retry():
                await self._fail_undelivered_preprocess_job(job_id)
            raise
        current_score = snapshot.get("current_score")
        score = current_score.get("score") if isinstance(current_score, dict) else None
        if not isinstance(score, dict):
            self._logger.error(
                "preprocess_dispatched_job_missing_score session=%s job=%s",
                session_id,
                job_id,
            )
            await self._fail_undelivered_preprocess_job(job_id)
            return
        tool_calls = [
            ToolCall(name=str(entry["name"]), arguments=dict(entry.get("arguments") or {}))
            for entry in spec.get("toolCalls") or []
            if isinstance(entry, dict) and entry.get("name")
        ]
        originating_turn_id = str(spec.get("originatingTurnId") or "") or None
        _llm_turn_budget.set(
            _LlmTurnBudget(
                reference=str(originating_turn_id or job_id)[:8],
                started_at=time.monotonic(),
                calls=int(spec.get("llmCallsUsed") or 0),
            )
        )
        async def renew_lease_until_cancelled() -> None:
            while True:
                await asyncio.sleep(lease_seconds / 3)
                try:
                    still_ours = await asyncio.to_thread(
                        self._job_store.renew_preprocess_lease,
                        job_id,
                        worker_id=worker_id,
                        lease_seconds=lease_seconds,
                    )
                except Exception as exc:
                    self._logger.warning(
                        "preprocess_lease_renew_failed job=%s error=%s", job_id, exc
                    )
                    continue
                if not still_ours:
                    self._logger.warning(
                        "preprocess_lease_lost job=%s worker=%s", job_id, worker_id
                    )
                    return

        heartbeat = asyncio.create_task(
            renew_lease_until_cancelled(), name=f"preprocess-lease-{job_id}"
        )
        try:
            await self._run_preprocess_job(
                session_id,
                score,
                tool_calls,
                job_id,
                user_id,
                str(spec.get("userEmail") or ""),
                initial_message=str(spec.get("initialMessage") or ""),
                initial_thought_summary=str(spec.get("initialThoughtSummary") or ""),
                planning_context=spec.get("planningContext")
                if isinstance(spec.get("planningContext"), dict)
                else None,
                originating_turn_id=originating_turn_id,
                on_interrupt=release_for_retry,
                **({"parent_job_id_hint": job["parentJobId"]}
                   if job.get("parentJobId") else {}),
            )
        finally:
            heartbeat.cancel()

    async def _dispatch_synthesis_job(
        self,
        session_id: str,
        job_id: str,
        *,
        user_id: str,
        user_email: Optional[str] = None,
        score: Dict[str, Any],
        arguments: Dict[str, Any],
        input_path: Optional[str],
        output_storage_path: Optional[str],
        billing_components: Optional[List[str]],
        originating_turn_id: Optional[str],
        enqueue: bool = True,
        sing_all_take: bool = False,
    ) -> None:
        """Save what the worker needs to run the job, then hand it to the worker.

        The score is the exact one this request quoted and confirmed, so it is
        stored with the job rather than re-read from the session, which may
        change before the worker runs. Raises when the job cannot be handed
        over; the caller then releases the reservation.
        """
        spec: Dict[str, Any] = {
            "arguments": arguments,
            "billingComponents": list(billing_components or []),
            "originatingTurnId": originating_turn_id,
            "outputStoragePath": output_storage_path,
        }
        if arguments.get("_chimera"):
            # Bind the exact score selected by the shared runner, after verse loading.
            from src.chimera.engine import score_digest
            spec["scoreDigest"] = score_digest(score)
        if self._settings.backend_use_storage:
            score_storage_path = _job_storage_score_path(user_id, session_id, job_id)
            await asyncio.to_thread(
                upload_bytes,
                self._settings.storage_bucket,
                json.dumps(score, sort_keys=True, default=str).encode("utf-8"),
                score_storage_path,
                "application/json",
            )
            spec["scoreStoragePath"] = score_storage_path
        else:
            # Only without storage (tests): the score travels in the job itself.
            spec["score"] = score
            spec["inputPath"] = input_path
        dispatcher = self._synthesis_dispatcher
        if (arguments.get("_chimera") or {}).get("engine") == "chimera":
            if self._chimera_dispatcher is None:
                raise JobDispatchError("CHIMERA route unavailable")
            dispatcher = self._chimera_dispatcher
        elif self._premium_synthesis_dispatcher is not None and await asyncio.to_thread(
            functools.partial(self._premium_routing.is_premium, user_id, user_email,
                              sing_all_take=sing_all_take)
        ):
            dispatcher = self._premium_synthesis_dispatcher
        # Stored as JSON text: Firestore cannot hold arrays nested in arrays.
        await asyncio.to_thread(
            self._job_store.update_job,
            job_id,
            jobKind="synthesis",
            synthesisSpecJson=json.dumps(spec, sort_keys=True, default=str),
            dispatchRoute=dispatcher.route.variant,
        )
        if not enqueue:
            return
        try:
            await dispatcher.dispatch(job_id)
        except JobDispatchError as exc:
            self._logger.error(
                "synthesis_dispatch_failed session=%s job=%s error=%s",
                session_id,
                job_id,
                exc,
            )
            await asyncio.to_thread(
                self._job_store.fail_job_if_active,
                job_id,
                message=backend_message("job.synthesis_dispatch_failed"),
                error="dispatch_failed",
                job_kind="synthesis",
            )
            raise
        self._logger.info(
            "synthesis_job_dispatched session=%s job=%s mode=%s route=%s",
            session_id,
            job_id,
            dispatcher.mode,
            dispatcher.route.variant,
        )

    async def _fail_undelivered_synthesis_job(self, job_id: str) -> None:
        """Release and fail a job no worker ran to the end, unless it finished."""
        await self._release_and_fail_synthesis_job(
            job_id,
            message_key="job.synthesis_not_finished",
            error="dispatch_failed",
        )

    async def fail_exhausted_synthesis_job(self, job_id: str) -> None:
        """Release and fail a job that was interrupted on every attempt it was allowed."""
        await self._release_and_fail_synthesis_job(
            job_id,
            message_key="job.synthesis_attempts_exhausted",
            error="interrupted",
        )

    async def _release_and_fail_synthesis_job(
        self, job_id: str, *, message_key: str, error: str
    ) -> None:
        try:
            job = await asyncio.to_thread(self._job_store.get_job, job_id)
        except Exception as exc:
            self._logger.error("synthesis_job_read_failed job=%s error=%s", job_id, exc)
            return
        if not job or job.get("status") not in {"queued", "running"}:
            return
        user_id = str(job.get("userId") or "")
        message = backend_message(message_key)
        if not user_id or self._is_e2e_credit_bypass_enabled():
            await asyncio.to_thread(
                self._job_store.fail_job_if_active,
                job_id,
                message=message,
                error=error,
                job_kind="synthesis",
            )
            return
        await self._release_and_finalize_synthesis_job(
            user_id=user_id,
            job_id=job_id,
            terminal_fields={
                "status": "failed",
                "step": "error",
                "message": message,
                "progress": 1.0,
                "errorMessage": f"Synthesis job not completed: {error}.",
            },
            reconciliation_fields=lambda release_status: {
                "status": "failed",
                "step": "error",
                "message": backend_message(
                    "job.audio_generation_and_billing_rollback_failed"
                ),
                "progress": 1.0,
                "errorMessage": (
                    f"Synthesis job not completed: {error}; "
                    f"billing_rollback_status={release_status}"
                ),
            },
            reservation_error=f"release_failed_after_{error}",
            reservation_error_message=lambda release_status: (
                f"Synthesis job not completed: {error}; "
                f"billing_rollback_status={release_status}"
            ),
        )

    async def run_dispatched_synthesis_job(
        self,
        job_id: str,
        job: Dict[str, Any],
        *,
        attempt: int,
        worker_id: str,
    ) -> None:
        """Run a claimed synthesis job inside the worker's request.

        The worker's lease is renewed while the job runs. If the request is
        cancelled (the instance is shutting down) and attempts remain, the job
        goes back to the queue, keeping its reservation, for the dispatcher's
        retry; otherwise it closes as the inline job always did.
        """
        session_id = str(job.get("sessionId") or "")
        user_id = str(job.get("userId") or "")
        try:
            spec = json.loads(str(job.get("synthesisSpecJson") or ""))
        except json.JSONDecodeError:
            spec = None
        if not session_id or not user_id or not isinstance(spec, dict):
            self._logger.error("synthesis_dispatched_job_invalid job=%s", job_id)
            await self._fail_undelivered_synthesis_job(job_id)
            return
        is_cpu = job.get("dispatchRoute") == "chimera"
        native = (spec.get("arguments") or {}).get("_chimera")
        if is_cpu != bool(native and native.get("engine") == "chimera") or (
            native and (native != job.get("chimeraPlan") or native.get("engine") != job.get("engine"))
        ):
            raise ValueError("Mismatched synthesis route")
        route = (self._chimera_dispatcher if is_cpu else self._synthesis_dispatcher).route
        lease_seconds = route.lease_seconds
        user_stop_observed = asyncio.Event()

        async def release_for_retry() -> bool:
            """Hand the job back unless this was its last attempt.

            True even when the handback fails: the lease then lapses, or
            another worker already holds it, so the job is not this run's to
            close.
            """
            if user_stop_observed.is_set() or await self._is_user_stopped_job(job_id):
                return False
            if attempt >= route.max_dispatch_attempts:
                return False
            released = await asyncio.to_thread(
                self._job_store.release_job_for_retry,
                job_id,
                worker_id=worker_id,
                message=backend_message("job.synthesis_retrying"),
            )
            self._logger.warning(
                "synthesis_job_released_for_retry job=%s attempt=%s released=%s",
                job_id,
                attempt,
                released,
            )
            return True

        try:
            score = await self._load_dispatched_synthesis_score(spec)
            if native:
                from src.chimera.engine import score_digest
                if not isinstance(score, dict) or score_digest(score) != spec.get("scoreDigest"):
                    raise ValueError("Invalid frozen CHIMERA score")
        except Exception:
            if await self._is_user_stopped_job(job_id):
                await self._release_user_stopped_job(user_id, job_id)
                return
            # Possibly transient (Cloud Storage): hand the job back now, so the
            # dispatcher's retry need not wait out this lease.
            self._logger.exception("synthesis_dispatched_score_unavailable job=%s", job_id)
            if not await release_for_retry():
                await self._fail_undelivered_synthesis_job(job_id)
            raise
        if not isinstance(score, dict):
            self._logger.error("synthesis_dispatched_job_missing_score job=%s", job_id)
            await self._fail_undelivered_synthesis_job(job_id)
            return

        heartbeat = asyncio.create_task(
            self._renew_job_lease_until_cancelled(
                "synthesis", job_id, worker_id=worker_id, lease_seconds=lease_seconds,
                user_stop_observed=user_stop_observed,
            ),
            name=f"synthesis-lease-{job_id}",
        )
        current = asyncio.current_task()
        if current is not None:
            # Lets shutdown cancel this run, so it is handed back for a retry.
            self._synthesis_tasks[job_id] = current
        token = cpu_claim.set((job_id, worker_id)) if native else None
        if native and spec.get("outputStoragePath"):
            path = spec["outputStoragePath"]
            spec["outputStoragePath"] = f"{path.rsplit('/', 1)[0]}/attempt-{attempt}/{path.rsplit('/', 1)[1]}"
        try:
            await self._run_synthesis_job(
                session_id,
                score,
                dict(spec.get("arguments") or {}),
                job_id,
                user_id,
                input_path=spec.get("inputPath") if isinstance(spec.get("inputPath"), str) else None,
                storage_input_path=None,
                # The job input was stored when the job was dispatched.
                job_input_storage_path=None,
                output_storage_path=spec.get("outputStoragePath")
                if isinstance(spec.get("outputStoragePath"), str)
                else None,
                billing_components=list(spec.get("billingComponents") or []),
                originating_turn_id=str(spec.get("originatingTurnId") or "") or None,
                on_interrupt=release_for_retry,
                **({"parent_job_id_hint": job["parentJobId"]}
                   if job.get("parentJobId") else {}),
            )
        finally:
            if token is not None:
                cpu_claim.reset(token)
            heartbeat.cancel()
            if current is not None and self._synthesis_tasks.get(job_id) is current:
                self._synthesis_tasks.pop(job_id, None)

    async def _load_dispatched_synthesis_score(
        self, spec: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        path = spec.get("scoreStoragePath")
        if isinstance(path, str) and path:
            data = await asyncio.to_thread(
                download_bytes, self._settings.storage_bucket, path
            )
            return json.loads(data.decode("utf-8"))
        score = spec.get("score")
        return score if isinstance(score, dict) else None

    async def _renew_job_lease_until_cancelled(
        self, kind: str, job_id: str, *, worker_id: str, lease_seconds: float,
        user_stop_observed: Optional[asyncio.Event] = None,
    ) -> None:
        """Keep a dispatched job's lease while its worker runs it."""
        while True:
            await asyncio.sleep(lease_seconds / 3)
            try:
                still_ours = await asyncio.to_thread(
                    self._job_store.renew_job_lease,
                    job_id,
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                )
            except Exception as exc:
                self._logger.warning(
                    "%s_lease_renew_failed job=%s error=%s", kind, job_id, exc
                )
                continue
            if not still_ours:
                if user_stop_observed is not None:
                    try:
                        if await self._is_user_stopped_job(job_id):
                            user_stop_observed.set()
                    except Exception:
                        self._logger.exception("synthesis_stop_lease_read_failed job=%s", job_id)
                self._logger.warning(
                    "%s_lease_lost job=%s worker=%s", kind, job_id, worker_id
                )
                return

    async def _is_user_stopped_job(self, job_id: str) -> bool:
        try:
            job = await asyncio.to_thread(self._job_store.get_job, job_id)
        except Exception:
            self._logger.exception("synthesis_stop_read_failed job=%s", job_id)
            return False
        return bool(job and job.get("status") == "cancelled" and job.get("cancelledBy") == "user")

    async def _raise_if_preprocess_stopped(self) -> None:
        # Offline replay uses a recorder instead of a live JobStore. It has no
        # Stop state to observe; production workers always use JobStore.
        if not isinstance(self._job_store, JobStore):
            return
        context = _preprocess_job_context.get()
        if context is not None and await self._is_user_stopped_job(context[0]):
            raise PreprocessStopped("job_stopped")

    async def _pass_preprocess_stop_point(self, session_id: str) -> None:
        if not isinstance(self._job_store, JobStore):
            return
        context = _preprocess_job_context.get()
        if context is None:
            return
        job_id, user_id = context
        job = await asyncio.to_thread(self._job_store.get_job, job_id)
        if job is None or job.get("status") == "cancelled":
            raise PreprocessStopped("job_stopped")
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        if job.get("scoreId") and job.get("scoreId") != snapshot.get("score_id"):
            raise PreprocessStopped("score_replaced")
        if not await asyncio.to_thread(self._job_store.pass_stop_point, job_id):
            raise PreprocessStopped("job_stopped")

    async def _update_preprocess_progress(self, job_id: str, message: str) -> None:
        fields = {
            "status": "running", "step": "preprocess", "message": message,
            "progress": 0.05,
        }
        if isinstance(self._job_store, JobStore):
            updated = await asyncio.to_thread(
                self._job_store.update_job_progress, job_id, **fields
            )
            if not updated:
                raise PreprocessStopped("job_stopped")
        else:
            await asyncio.to_thread(
                self._job_store.update_job, job_id, **fields, jobKind="preprocess"
            )

    async def _release_user_stopped_job(self, user_id: str, job_id: str) -> None:
        """Release billing after Stop while preserving the job's stopped fields."""
        from src.backend.credits import release_credits

        if self._is_e2e_credit_bypass_enabled():
            return
        try:
            result = await retry_credit_op(
                release_credits, user_id, job_id,
                max_attempts=self._settings.credit_retry_max_attempts,
                base_delay=self._settings.credit_retry_base_delay_seconds,
            )
            if result.status == "refused" and result.reason == "stale_claim":
                return
            release_status = result.status
        except Exception:
            self._logger.exception("stopped_synthesis_release_failed job=%s", job_id)
            release_status = "exception"
        if not self._release_result_allows_terminal_status(release_status):
            await self._mark_reservation_reconciliation_required(
                user_id=user_id, job_id=job_id,
                reservation_error="release_failed_after_user_stop",
                reservation_error_message=f"Stopped job release returned {release_status}",
            )

    async def fail_exhausted_preprocess_job(self, job_id: str) -> None:
        """Fail a job that was interrupted on every attempt it was allowed."""
        message = backend_message("job.preprocess_attempts_exhausted")
        await asyncio.to_thread(
            self._job_store.fail_job_if_active,
            job_id,
            message=message,
            error="interrupted",
            job_kind="preprocess",
        )

    @staticmethod
    def _release_result_allows_terminal_status(status: str) -> bool:
        return status in {"released", "already_released", "reservation_missing"}

    async def _mark_reservation_reconciliation_required(
        self,
        *,
        user_id: str,
        job_id: str,
        reservation_error: str,
        reservation_error_message: str,
    ) -> None:
        from src.backend.credits import mark_reservation_reconciliation_required

        await asyncio.to_thread(
            mark_reservation_reconciliation_required,
            user_id,
            job_id,
            last_error=reservation_error,
            last_error_message=reservation_error_message,
        )

    def _credit_cleanup_deadline(self) -> float | None:
        return self._shutdown_deadline

    async def _await_billing_finalization(
        self,
        job_id: str,
        operation: Callable[[], Awaitable[_BillingFinalizationResult]],
    ) -> _BillingFinalizationResult:
        """Run one job finalizer to completion even if synthesis is cancelled."""
        task = self._billing_finalization_tasks.get(job_id)
        if task is None:
            task = asyncio.create_task(
                operation(),
                name=f"billing-finalize-{job_id}",
            )
            self._billing_finalization_tasks[job_id] = task

        cancellation_requested = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancellation_requested = True
            result = task.result()
            if not result.complete and self._shutdown_deadline is not None:
                self._shutdown_finalization_failures.add(job_id)
        except BaseException:
            if self._shutdown_deadline is not None:
                self._shutdown_finalization_failures.add(job_id)
            raise
        if cancellation_requested:
            raise asyncio.CancelledError
        return result

    async def _release_and_finalize_synthesis_job(
        self,
        *,
        user_id: str,
        job_id: str,
        terminal_fields: Dict[str, Any],
        reconciliation_fields: Callable[[str], Dict[str, Any]],
        reservation_error: str,
        reservation_error_message: Callable[[str], str],
    ) -> _BillingFinalizationResult:
        """Release a reservation and close its job as one tracked operation."""
        release_result = await retry_credit_op(
            self._release_credits_with_retry_fault_injection,
            user_id,
            job_id,
            terminal_job_fields=terminal_fields,
            max_attempts=self._settings.credit_retry_max_attempts,
            base_delay=self._settings.credit_retry_base_delay_seconds,
            deadline_getter=self._credit_cleanup_deadline,
        )
        self._release_fault_injection_remaining.pop(job_id, None)
        if release_result.status == "refused" and release_result.reason == "stale_claim":
            return _BillingFinalizationResult(release_status="refused", complete=False)
        if self._release_result_allows_terminal_status(release_result.status):
            return _BillingFinalizationResult(
                release_status=release_result.status,
                complete=True,
            )
        error_message = reservation_error_message(release_result.status)
        await self._mark_reservation_reconciliation_required(
            user_id=user_id,
            job_id=job_id,
            reservation_error=reservation_error,
            reservation_error_message=error_message,
        )
        await asyncio.to_thread(
            self._job_store.update_job,
            job_id,
            **reconciliation_fields(release_result.status),
        )
        return _BillingFinalizationResult(
            release_status=release_result.status,
            complete=False,
        )

    async def _finalize_synthesis_action_required(
        self,
        session_id: str,
        user_id: str,
        score: Dict[str, Any],
        job_id: str,
        payload: Dict[str, Any],
    ) -> _BillingFinalizationResult:
        """Choose the final explanation before the atomic terminal publication."""
        message = backend_message("job.synthesis_action_required")
        if not self._shutdown_requested.is_set():
            render = asyncio.create_task(
                self._render_synthesis_action_required_message(
                    session_id,
                    user_id,
                    score,
                    payload,
                    fallback_message=message,
                )
            )
            shutdown = asyncio.create_task(self._shutdown_requested.wait())
            try:
                done, _ = await asyncio.wait(
                    {render, shutdown},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if render in done:
                    message = render.result()
            except Exception:
                self._logger.exception(
                    "synthesis_action_required_message_failed job=%s", job_id,
                )
            finally:
                render.cancel()
                shutdown.cancel()
                await asyncio.gather(render, shutdown, return_exceptions=True)

        return await self._release_and_finalize_synthesis_job(
            user_id=user_id,
            job_id=job_id,
            terminal_fields={
                "status": "action_required",
                "step": "action_required",
                "message": message,
                "progress": 1.0,
                "actionRequired": payload,
            },
            reconciliation_fields=lambda release_status: {
                "status": "credit_reconciliation_required",
                "step": "action_required",
                "message": backend_message(
                    "job.audio_generation_and_billing_rollback_failed"
                ),
                "progress": 1.0,
                "errorMessage": f"{message} | billing_rollback_status={release_status}",
                "actionRequired": payload,
            },
            reservation_error="release_failed_after_synthesis_action_required",
            reservation_error_message=lambda release_status: (
                f"{message} | billing_rollback_status={release_status}"
            ),
        )

    def _complete_job_and_settle_credits_with_retry_fault_injection(
        self,
        user_id: str,
        job_id: str,
        session_id: str,
        duration_seconds: float,
        *,
        output_path: Optional[str],
        audio_url: Optional[str],
        lossless_output_path: Optional[str] = None,
        performance_midi: Optional[Dict[str, Any]] = None,
        performance_midi_paths: Optional[Dict[str, Any]] = None,
    ):
        from src.backend.credits import (
            CompleteJobAndSettleCreditsResult,
            estimate_credits,
            settle_credits_and_complete_job,
        )

        if (
            self._settings.credit_retry_test_settle_fail_count > 0
            and self._settings.app_env.lower() in {"dev", "development", "local", "test"}
        ):
            remaining = self._settle_fault_injection_remaining.setdefault(
                job_id,
                self._settings.credit_retry_test_settle_fail_count,
            )
            if remaining > 0:
                next_remaining = remaining - 1
                self._settle_fault_injection_remaining[job_id] = next_remaining
                self._logger.warning(
                    "inject_settle_infra_error job=%s remaining_failures=%s",
                    job_id,
                    next_remaining,
                )
                return CompleteJobAndSettleCreditsResult(
                    status="infra_error",
                    actual_credits=estimate_credits(duration_seconds),
                    overdrafted=False,
                )
            self._settle_fault_injection_remaining.pop(job_id, None)
        return settle_credits_and_complete_job(
            user_id,
            job_id,
            session_id,
            duration_seconds,
            output_path=output_path,
            audio_url=audio_url,
            lossless_output_path=lossless_output_path,
            performance_midi=performance_midi,
            performance_midi_paths=performance_midi_paths,
        )

    def _release_credits_with_retry_fault_injection(
        self,
        user_id: str,
        job_id: str,
        *,
        terminal_job_fields: Optional[Dict[str, Any]] = None,
    ):
        from src.backend.credits import ReleaseCreditsResult, release_credits

        if (
            self._settings.credit_retry_test_release_fail_count > 0
            and self._settings.app_env.lower() in {"dev", "development", "local", "test"}
        ):
            remaining = self._release_fault_injection_remaining.setdefault(
                job_id,
                self._settings.credit_retry_test_release_fail_count,
            )
            if remaining > 0:
                next_remaining = remaining - 1
                self._release_fault_injection_remaining[job_id] = next_remaining
                self._logger.warning(
                    "inject_release_infra_error job=%s remaining_failures=%s",
                    job_id,
                    next_remaining,
                )
                return ReleaseCreditsResult(status="infra_error")
            self._release_fault_injection_remaining.pop(job_id, None)
        if terminal_job_fields is None:
            return release_credits(user_id, job_id)
        return release_credits(
            user_id,
            job_id,
            terminal_job_fields=terminal_job_fields,
        )

    def _is_e2e_credit_bypass_enabled(self) -> bool:
        """Keep browser regression runs independent from emulator billing state."""
        return (
            self._settings.app_env.strip().lower() == "test"
            and os.getenv("BACKEND_E2E_TEST_MODE", "").strip() == "1"
        )

    async def _get_current_credit_availability(
        self,
        user_id: Optional[str],
    ) -> Optional[Dict[str, int]]:
        """Return the live, LLM-safe credit snapshot for the current chat turn."""
        if self._is_e2e_credit_bypass_enabled() or not user_id:
            return None
        from src.backend.credits import get_credits_by_user_id

        try:
            credits = await asyncio.to_thread(
                get_credits_by_user_id,
                user_id,
            )
        except Exception as exc:
            self._logger.warning(
                "credit_context_unavailable user_id=%s error=%s",
                user_id,
                exc,
            )
            return None
        if credits is None:
            return None
        return {
            "available_credits": credits.available_balance,
            "monthly_credits_balance": credits.balance,
            "monthly_credits_reserved": credits.reserved,
            "topup_credits_available": credits.topup_total_available,
        }

    async def _get_active_synthesis_quote_context(
        self,
        user_id: Optional[str],
        session_id: Optional[str],
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return the quote the user is being asked to confirm, for the prompt.

        The quote tool answers through a message-only follow-up, so its quote_id
        never reaches conversation history. Without this the model has no id to
        pass to synthesize on the confirmation turn, and re-quotes instead.
        """
        if self._is_e2e_credit_bypass_enabled() or not user_id or not session_id:
            return None
        files = snapshot.get("files") if isinstance(snapshot, dict) else None
        quote_id = (
            files.get(ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY)
            if isinstance(files, dict)
            else None
        )
        if not isinstance(quote_id, str) or not quote_id:
            return None
        from src.backend.credits import active_synthesis_quote_context

        try:
            return await asyncio.to_thread(
                active_synthesis_quote_context,
                quote_id,
                user_id=user_id,
                session_id=session_id,
            )
        except Exception as exc:
            self._logger.warning(
                "active_synthesis_quote_context_unavailable session=%s error=%s",
                session_id,
                exc,
            )
            return None

    async def _run_synthesis_job(
        self,
        session_id: str,
        score: Dict[str, Any],
        arguments: Dict[str, Any],
        job_id: str,
        user_id: str,
        *,
        input_path: Optional[str],
        storage_input_path: Optional[str],
        job_input_storage_path: Optional[str],
        output_storage_path: Optional[str],
        billing_components: Optional[List[str]] = None,
        originating_turn_id: Optional[str] = None,
        on_interrupt: Optional[Callable[[], Awaitable[bool]]] = None,
        parent_job_id_hint: Optional[str] = None,
    ) -> None:
        """Execute a synthesis job and update status in Firestore.

        on_interrupt runs when the job is cancelled; returning True means it put
        the job back for another attempt, so its reservation is kept and the
        job is not closed.
        """
        midi_publication: Optional[Dict[str, Any]] = None
        midi_paths: Optional[Dict[str, Any]] = None
        midi_committed = False
        midi_session_published = False
        # Set once the take is completed and settled: the Song's player then records it.
        take_settled = False
        try:
            job_record = await asyncio.to_thread(self._job_store.get_job, job_id) or {}
        except Exception:
            if parent_job_id_hint:
                raise
            # A transient parent lookup error must not bypass the existing
            # render/error-finalization path for an ordinary take.
            self._logger.warning("synthesis_parent_lookup_failed job=%s", job_id, exc_info=True)
            job_record = {}
        parent_job_id = parent_job_id_hint or job_record.get("parentJobId")
        if parent_job_id and not await asyncio.to_thread(
            child_allowed, parent_job_id, job_record.get("parentItemId"), job_id
        ):
            return
        try:
            set_log_context(
                session_id=session_id,
                turn_id=originating_turn_id,
                job_id=job_id,
                user_id=user_id,
            )
            if self._settings.backend_use_storage and job_input_storage_path:
                # Ensure job input is copied into storage when required.
                await asyncio.to_thread(
                    _ensure_job_input_storage,
                    self._settings.storage_bucket,
                    input_path,
                    storage_input_path,
                    job_input_storage_path,
                    self._settings.project_root,
                )
            if not await asyncio.to_thread(
                self._job_store.update_job_progress,
                job_id,
                status="running",
                step="prepare",
                message="Warming up the voice...",
                progress=0.05,
            ):
                if await self._is_user_stopped_job(job_id):
                    await self._release_user_stopped_job(user_id, job_id)
                return
            # Instrumental MIDI is a billable component only when this job
            # reserved one. A score with no eligible non-vocal tracks reserves
            # vocal only, so MIDI preparation problems must never stop it from
            # singing; a combined job still fails before any vocal work.
            midi_is_billable = "instrumental" in tuple(billing_components or ())
            score_summary: Optional[Dict[str, Any]] = None
            try:
                snapshot = await self._sessions.get_snapshot(session_id, user_id)
                summary_candidate = snapshot.get("score_summary")
                score_summary, midi_publication = await self._ensure_instrumental_midi_artifacts(
                    session_id,
                    score_summary=(
                        summary_candidate if isinstance(summary_candidate, dict) else None
                    ),
                    user_id=user_id,
                    job_id=job_id,
                )
            except Exception as exc:
                if midi_is_billable:
                    raise
                self._logger.warning(
                    "instrumental_midi_preparation_skipped session=%s job=%s error=%s",
                    session_id,
                    job_id,
                    exc,
                )
                score_summary = None
                midi_publication = None
            performance_midi = (
                score_summary.get("performance_midi")
                if isinstance(score_summary, dict)
                and isinstance(score_summary.get("performance_midi"), dict)
                else None
            )
            if await self._is_user_stopped_job(job_id):
                await self._release_user_stopped_job(user_id, job_id)
                return
            response = await self._synthesize(
                session_id,
                score,
                arguments,
                job_id=job_id,
                user_id=user_id,
                output_storage_path=output_storage_path,
            )
            duration_seconds = response.get("billable_seconds", response.get("duration_seconds", 0.0))
            output_path = response.get("output_storage_path") or response.get("output_path")
            lossless_output_path = (
                response.get("lossless_output_storage_path")
                or response.get("lossless_output_path")
            )
            if midi_publication is not None:
                midi_paths = await asyncio.to_thread(
                    self._finalize_instrumental_midi_files,
                    midi_publication,
                )
                try:
                    await asyncio.to_thread(
                        self._upload_instrumental_midi_files,
                        midi_publication,
                        midi_paths,
                        user_id=user_id,
                        session_id=session_id,
                    )
                except Exception as exc:
                    # A take charged for instruments must not settle with MIDI
                    # that other instances cannot serve. A vocal-only take keeps
                    # its local copy, as before storage was added.
                    if midi_is_billable:
                        raise
                    self._logger.warning(
                        "instrumental_midi_upload_skipped session=%s job=%s error=%s",
                        session_id,
                        job_id,
                        exc,
                    )
            if self._is_e2e_credit_bypass_enabled():
                # Publish session MIDI state before the job reports success.
                # The UI fetches the MIDI asset as soon as it sees a terminal
                # payload carrying performance_midi, and that asset resolves
                # from session state, so completing first would race the fetch.
                if midi_publication is not None:
                    await self._publish_instrumental_midi_session_state(
                        session_id, midi_publication, user_id=user_id
                    )
                    midi_session_published = True
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="completed",
                    step="done",
                    message="Here is the rendered audio.",
                    progress=1.0,
                    outputPath=output_path,
                    audioUrl=response.get("audio_url"),
                    losslessOutputPath=lossless_output_path,
                    actualDurationSeconds=duration_seconds,
                    performanceMidi=performance_midi,
                    performanceMidiPaths=midi_paths,
                    completedAt=datetime.now(timezone.utc),
                )
                midi_committed = True
                take_settled = True
                return
            # Publish before settlement so the UI can never observe a successful
            # completion whose MIDI asset is not yet fetchable. A failure here is
            # inside the billing boundary: it fails the job and releases the
            # reservation rather than charging for unreadable artifacts.
            if midi_publication is not None:
                await self._publish_instrumental_midi_session_state(
                    session_id, midi_publication, user_id=user_id
                )
                midi_session_published = True
            settle_result = await retry_credit_op(
                self._complete_job_and_settle_credits_with_retry_fault_injection,
                user_id,
                job_id,
                session_id,
                duration_seconds,
                output_path=output_path,
                audio_url=response.get("audio_url"),
                lossless_output_path=lossless_output_path,
                performance_midi=performance_midi,
                performance_midi_paths=midi_paths,
                max_attempts=self._settings.credit_retry_max_attempts,
                base_delay=self._settings.credit_retry_base_delay_seconds,
            )
            self._settle_fault_injection_remaining.pop(job_id, None)
            if settle_result.status in {"cancelled", "stale_claim"}:
                return
            if settle_result.status in {
                "completed_and_settled",
                "already_completed_and_settled",
            }:
                midi_committed = True
                take_settled = True
                return
            self._logger.error(
                "credit_settlement_unresolved session=%s job=%s status=%s",
                session_id,
                job_id,
                settle_result.status,
            )
            await self._await_billing_finalization(
                job_id,
                lambda: self._release_and_finalize_synthesis_job(
                    user_id=user_id,
                    job_id=job_id,
                    terminal_fields={
                        "status": "failed",
                        "step": "error",
                        "message": backend_message(
                            "job.audio_generated_billing_failed_no_charge"
                        ),
                        "progress": 1.0,
                        "outputPath": output_path,
                        "errorMessage": (
                            "Billing finalization failed after audio generation. "
                            f"settle_status={settle_result.status}; reservation released."
                        ),
                    },
                    reconciliation_fields=lambda release_status: {
                        "status": "failed",
                        "step": "error",
                        "message": backend_message(
                            "job.audio_generated_billing_rollback_failed"
                        ),
                        "progress": 1.0,
                        "outputPath": output_path,
                        "errorMessage": (
                            "Billing finalization failed after audio generation and "
                            "billing rollback did not complete. "
                            f"settle_status={settle_result.status} "
                            f"release_status={release_status}"
                        ),
                    },
                    reservation_error="settle_release_failed",
                    reservation_error_message=lambda release_status: (
                        "Billing finalization failed after audio generation and "
                        "reservation rollback could not be completed. "
                        f"settle_status={settle_result.status} "
                        f"release_status={release_status}"
                    ),
                ),
            )
            return
        except asyncio.CancelledError:
            if await self._is_user_stopped_job(job_id):
                await self._release_user_stopped_job(user_id, job_id)
                raise
            if on_interrupt is not None and await on_interrupt():
                raise
            if self._is_e2e_credit_bypass_enabled():
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="cancelled",
                    step="cancelled",
                    message=backend_message("job.cancelled"),
                    progress=1.0,
                )
                raise
            await self._await_billing_finalization(
                job_id,
                lambda: self._release_and_finalize_synthesis_job(
                    user_id=user_id,
                    job_id=job_id,
                    terminal_fields={
                        "status": "cancelled",
                        "step": "cancelled",
                        "message": backend_message("job.cancelled"),
                        "progress": 1.0,
                    },
                    reconciliation_fields=lambda release_status: {
                        "status": "cancelled",
                        "step": "cancelled",
                        "message": backend_message(
                            "job.cancelled_billing_rollback_failed"
                        ),
                        "progress": 1.0,
                        "errorMessage": (
                            "Billing rollback failed after cancellation. "
                            f"status={release_status}"
                        ),
                    },
                    reservation_error="release_failed_after_cancel",
                    reservation_error_message=lambda release_status: (
                        "Billing rollback failed after cancellation. "
                        f"status={release_status}"
                    ),
                ),
            )
            raise
        except SynthesisActionRequired as exc:
            if await self._is_user_stopped_job(job_id):
                await self._release_user_stopped_job(user_id, job_id)
                return
            if self._is_e2e_credit_bypass_enabled():
                user_message = await self._render_synthesis_action_required_message(
                    session_id,
                    user_id,
                    score,
                    exc.payload,
                    fallback_message=exc.message,
                )
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="action_required",
                    step="action_required",
                    message=user_message,
                    progress=1.0,
                    actionRequired=exc.payload,
                )
                return
            finalization = await self._await_billing_finalization(
                job_id,
                lambda: self._finalize_synthesis_action_required(
                    session_id, user_id, score, job_id, exc.payload,
                ),
            )
            action_code = str(
                exc.payload.get("code") or exc.payload.get("action") or ""
            ).strip()
            if action_code == "unsupported_lyric_language":
                diagnostics = (
                    exc.payload.get("diagnostics")
                    if isinstance(exc.payload.get("diagnostics"), dict)
                    else {}
                )
                self._logger.error(
                    "unsupported_lyric_language_action_required "
                    "session=%s job=%s release_status=%s action=%s reason=%s "
                    "token=%s script=%s message=%s",
                    session_id,
                    job_id,
                    finalization.release_status,
                    exc.payload.get("action"),
                    exc.payload.get("reason"),
                    diagnostics.get("token"),
                    diagnostics.get("unsupported_script"),
                    exc.message,
                )
            else:
                self._logger.warning(
                    "synthesis_action_required session=%s job=%s release_status=%s action=%s message=%s",
                    session_id,
                    job_id,
                    finalization.release_status,
                    exc.payload.get("action"),
                    exc.message,
                )
        except Exception as exc:
            if isinstance(exc, SynthesisStopped) or await self._is_user_stopped_job(job_id):
                await self._release_user_stopped_job(user_id, job_id)
                return
            # Shutdown stops this instance's MCP workers before it cancels
            # running jobs, so a take interrupted mid-render fails here rather
            # than being cancelled: hand it back for another attempt too.
            if (
                on_interrupt is not None
                and self._shutdown_requested.is_set()
                and await on_interrupt()
            ):
                self._logger.warning(
                    "synthesis_interrupted_by_shutdown session=%s job=%s error=%s",
                    session_id,
                    job_id,
                    exc,
                )
                raise
            if self._is_e2e_credit_bypass_enabled():
                self._logger.exception("synthesis_failed session=%s error=%s", session_id, exc)
                error_message = _format_synthesis_error(exc)
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="failed",
                    step="error",
                    message=_synthesis_failure_job_message(exc),
                    progress=1.0,
                    errorMessage=error_message,
                    **_synthesis_error_job_fields(exc),
                )
                return
            self._logger.exception("synthesis_failed session=%s error=%s", session_id, exc)
            error_message = _format_synthesis_error(exc)
            error_fields = _synthesis_error_job_fields(exc)
            job_message = _synthesis_failure_job_message(exc)
            await self._await_billing_finalization(
                job_id,
                lambda: self._release_and_finalize_synthesis_job(
                    user_id=user_id,
                    job_id=job_id,
                    terminal_fields={
                        "status": "failed",
                        "step": "error",
                        "message": job_message,
                        "progress": 1.0,
                        "errorMessage": error_message,
                        **error_fields,
                    },
                    reconciliation_fields=lambda release_status: {
                        "status": "failed",
                        "step": "error",
                        "message": backend_message(
                            "job.audio_generation_and_billing_rollback_failed"
                        ),
                        "progress": 1.0,
                        "errorMessage": (
                            f"{error_message} | "
                            f"billing_rollback_status={release_status}"
                        ),
                        **error_fields,
                    },
                    reservation_error="release_failed_after_synthesis_error",
                    reservation_error_message=lambda release_status: (
                        f"{error_message} | "
                        f"billing_rollback_status={release_status}"
                    ),
                ),
            )
        finally:
            if midi_publication is not None and not midi_committed:
                if midi_session_published:
                    # The files are about to be deleted, so retract the session
                    # state that advertises them first.
                    await self._retract_instrumental_midi_session_state(
                        session_id, midi_publication, user_id=user_id
                    )
                await asyncio.to_thread(
                    self._cleanup_instrumental_midi_publication,
                    midi_publication,
                )
            # Keep the finalizer through exception-handler re-entry. Only the
            # owning synthesis job may discard its completed outcome.
            finalizer = self._billing_finalization_tasks.get(job_id)
            if finalizer is not None and finalizer.done():
                self._billing_finalization_tasks.pop(job_id, None)
            if take_settled and arguments.get("_chimera"):
                try:
                    if await self._is_current_job(session_id, user_id, job_id):
                        await self._sessions.set_audio(
                            session_id, self._settings.project_root / response["output_path"],
                            response["duration_seconds"], storage_path=response["output_storage_path"]
                        )
                except Exception:
                    self._logger.exception("settled_take_session_update_failed job=%s", job_id)
            if take_settled:
                # Every take route ends here: in-process, the synthesis worker
                # and the premium worker. It runs whether or not a page still
                # follows the take.
                await self._record_take_in_player(session_id, job_id)
            if parent_job_id:
                await self._enqueue_sing_all_reconcile(parent_job_id)
            clear_log_context()

    async def _record_take_in_player(self, session_id: str, job_id: str) -> None:
        """Put a settled take in its Song's player record; a failure never fails the take."""
        try:
            job = await asyncio.to_thread(self._job_store.get_job, job_id)
            from src.backend import songs

            if not songs.is_take_job(job):
                return
            uid = job.get("userId")
            if not isinstance(uid, str) or not uid or job.get("sessionId") != session_id:
                return
            player = await self._sessions.get_player(session_id, uid)
            legacy = {}
            if (player and player.get("scoreId") == job.get("scoreId")
                    and bool(player.get("repeats")) == bool(job.get("expandRepeats"))):
                ids = [track["sourceJobId"] for track in player.get("vocals") or []
                       if track.get("sourceJobId") and songs.needs_vocal_balance_backfill(track)]
                if ids:
                    prior_jobs = await asyncio.to_thread(self._job_store.get_jobs, ids)
                    packages = {}
                    from src.backend.sing_all_store import load

                    for source_id in ids:
                        prior = prior_jobs.get(source_id) or {}
                        if prior.get("userId") != uid or prior.get("sessionId") != session_id:
                            continue
                        parent_id = prior.get("parentJobId")
                        if parent_id:
                            if parent_id not in packages:
                                parent = await asyncio.to_thread(load, parent_id)
                                packages[parent_id] = songs.package_vocal_balances(parent) if (
                                    parent and parent.get("uid") == uid
                                    and parent.get("sessionId") == session_id
                                ) else {}
                            saved_gain = packages[parent_id].get(source_id, (None, None))
                            legacy[source_id] = (prior.get("vocalGainDb", saved_gain[0]), saved_gain[1])
                        else:
                            legacy[source_id] = await self._ensure_vocal_gain(source_id, prior), None
            job["vocalGainDb"] = await self._ensure_vocal_gain(job_id, job)
            await self._sessions.record_take(session_id, job_id, job, legacy=legacy)
        except Exception:
            self._logger.exception(
                "player_record_update_failed session=%s job=%s", session_id, job_id
            )

    async def _ensure_vocal_gain(self, job_id: str, job: Dict[str, Any]) -> Optional[float]:
        """Measure the owned source WAV once and cache its result, including silence."""
        if "vocalGainDb" in job:
            return job["vocalGainDb"]
        from tempfile import TemporaryDirectory

        from src.backend.sing_all_mix import lufs, vocal_gain_db
        from src.backend.sing_all_package import _read_wav, _take_wav

        try:
            owner = {"uid": job["userId"], "sessionId": job["sessionId"]}
            with TemporaryDirectory(prefix="vocal-gain-") as directory:
                path, _ = await _take_wav({**job, "jobId": job_id}, owner, self, Path(directory))

                def measure() -> Optional[float]:
                    audio, rate = _read_wav(path)
                    return vocal_gain_db(lufs(audio, rate))

                gain = await asyncio.to_thread(measure)
        except Exception:
            self._logger.debug("vocal_gain_unavailable job=%s", job_id, exc_info=True)
            gain = None
        await asyncio.to_thread(self._job_store.update_job, job_id, vocalGainDb=gain)
        return gain

    async def _enqueue_sing_all_reconcile(self, job_id: str, *, wait: bool = False) -> None:
        """Wake the parent after a child ends, using the configured reconcile route.

        Inline, it runs in the background unless wait is set. The package job sets it: its
        process exits as soon as the package is done, which would drop a background reconcile,
        so the parent would never move on from packaging.
        """
        from src.backend.sing_all_runner import SingAllRunner

        route = job_route(self._settings, SING_ALL_RECONCILE_KIND)
        if route.mode == "inline" and wait:
            try:
                await SingAllRunner(self).reconcile(job_id)
            except Exception as exc:
                self._logger.error("sing_all_reconcile_failed job=%s error=%s", job_id, exc)
            return
        if route.mode == "inline":
            task = asyncio.create_task(SingAllRunner(self).reconcile(job_id))
            task.add_done_callback(
                lambda done: self._logger.error("sing_all_reconcile_failed job=%s error=%s",
                                                job_id, done.exception())
                if not done.cancelled() and done.exception() else None
            )
            return
        await JobDispatcher(route).dispatch(job_id)

    async def _run_preprocess_job(
        self,
        session_id: str,
        score: Dict[str, Any],
        tool_calls: List[ToolCall],
        job_id: str,
        user_id: str,
        user_email: str,
        *,
        initial_message: str,
        initial_thought_summary: str,
        planning_context: Optional[Dict[str, Any]] = None,
        originating_turn_id: Optional[str] = None,
        on_interrupt: Optional[Callable[[], Awaitable[bool]]] = None,
        parent_job_id_hint: Optional[str] = None,
    ) -> None:
        """Execute preprocess workflow in the background and publish completion message.

        on_interrupt runs when the job is cancelled; returning True means it put
        the job back for another attempt, so the job is not marked failed.
        """
        try:
            job_record = await asyncio.to_thread(self._job_store.get_job, job_id) or {}
        except Exception:
            if parent_job_id_hint:
                raise
            self._logger.warning("preprocess_parent_lookup_failed job=%s", job_id, exc_info=True)
            job_record = {}
        parent_job_id = parent_job_id_hint or job_record.get("parentJobId")
        if parent_job_id and not await asyncio.to_thread(
            child_allowed, parent_job_id, job_record.get("parentItemId"), job_id
        ):
            return
        inherited_budget = _llm_turn_budget.get()
        if inherited_budget is not None and inherited_budget.stop_turn_id:
            _llm_turn_budget.set(replace(
                inherited_budget,
                stop_session_id=None, stop_user_id=None,
                stop_turn_id=None, stop_loop=None,
            ))
        context_token = _preprocess_job_context.set((job_id, user_id))

        async def publish_attempt_messages(
            attempt_messages: List[Dict[str, Any]],
        ) -> None:
            await self._raise_if_preprocess_stopped()
            await self._update_preprocess_progress(job_id, initial_message)
            await asyncio.to_thread(
                self._job_store.update_job,
                job_id,
                details={"attempt_messages": copy.deepcopy(attempt_messages)},
            )

        try:
            set_log_context(
                session_id=session_id,
                turn_id=originating_turn_id,
                job_id=job_id,
                user_id=user_id,
            )
            await self._raise_if_preprocess_stopped()
            await self._update_preprocess_progress(job_id, initial_message)
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
            current_credit_availability = await self._get_current_credit_availability(
                user_id,
            )
            planner_v2: Optional[_PlannerV2State] = None
            if (
                not tool_calls
                and isinstance(planning_context, dict)
                and self._settings.preprocess_planner == "v2"
            ):
                await self._raise_if_preprocess_stopped()
                tool_calls, initial_thought_summary, planner_v2 = await self._plan_preprocess_v2(
                    score, planning_context, session_id=session_id, user_id=user_id
                )
            elif not tool_calls and isinstance(planning_context, dict):
                await self._raise_if_preprocess_stopped()
                plan_response, plan_error = await self._plan_preprocess_with_llm(
                    snapshot,
                    score,
                    planning_context,
                    current_credit_availability=current_credit_availability,
                )
                if plan_error:
                    raise PreprocessPlanningError(plan_error)
                if plan_response is None or not plan_response.tool_calls:
                    raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE)
                tool_calls = list(plan_response.tool_calls)
                tool_calls = self._apply_preprocess_planning_context_defaults(
                    tool_calls,
                    planning_context,
                )
                initial_thought_summary = (
                    plan_response.thought_summary or initial_thought_summary
                )
            response = await self._run_llm_tool_workflow(
                session_id,
                snapshot,
                score,
                tool_calls,
                initial_response_message=initial_message,
                initial_include_score=False,
                initial_thought_block=None,
                initial_thought_summary=initial_thought_summary,
                user_id=user_id,
                user_email=user_email,
                current_credit_availability=current_credit_availability,
                preprocess_job_id=job_id,
                progress_callback=publish_attempt_messages,
                originating_turn_id=originating_turn_id,
                planner_v2=planner_v2,
            )
            await self._pass_preprocess_stop_point(session_id)
            message = str(response.get("message") or "").strip() or "Preprocess finished."
            if not parent_job_id:
                await self._sessions.append_history(session_id, "assistant", message)
            if response.get("type") == "chat_error":
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="failed",
                    step="error",
                    message=message,
                    errorMessage=message,
                    progress=1.0,
                    jobKind="preprocess",
                    details=response.get("details"),
                )
            else:
                warning_message = response.get("warning")
                lane_counts = None
                if planner_v2 is not None:
                    from src.api.voice_parts import sheet_lane_counts

                    planned_by_staff: Dict[tuple[int, str], int] = {}
                    for lane in planner_v2.sheet.lanes:
                        key = (lane.part_index, lane.scope_key)
                        planned_by_staff[key] = planned_by_staff.get(key, 0) + 1
                    lane_counts = []
                    for (part_index, scope), chosen in sorted(planned_by_staff.items()):
                        counts = sheet_lane_counts(
                            planner_v2.score, part_index=part_index, staff_scope=scope,
                        )
                        lane_counts.append({
                            "partId": planner_v2.score["parts"][part_index]["part_id"],
                            "staff": scope,
                            "peak": counts.peak,
                            "most": counts.most,
                            "chosen": chosen,
                        })
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="completed",
                    step="review" if response.get("review_required") else "done",
                    message=message,
                    progress=1.0,
                    jobKind="preprocess",
                    reviewRequired=bool(response.get("review_required")),
                    actionRequired=response.get("action_required"),
                    details=response.get("details"),
                    warningMessage=warning_message,
                    completedAt=datetime.now(timezone.utc),
                    **({"laneCounts": lane_counts} if lane_counts is not None else {}),
                )
        except PreprocessStopped as exc:
            if str(exc) == "score_replaced":
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="cancelled",
                    step="cancelled",
                    message=backend_message("job.stopped"),
                    progress=1.0,
                    jobKind="preprocess",
                )
            return
        except asyncio.CancelledError:
            # Shutdown cancels this task. CancelledError is not an Exception,
            # so without this the job would stay "running" forever.
            self._logger.warning(
                "preprocess_job_interrupted session=%s job=%s", session_id, job_id
            )
            released_for_retry = False
            if on_interrupt is not None:
                try:
                    released_for_retry = await on_interrupt()
                except Exception as exc:
                    self._logger.error(
                        "preprocess_job_interrupt_release_failed job=%s error=%s",
                        job_id,
                        exc,
                    )
            if released_for_retry:
                raise
            if await self._is_user_stopped_job(job_id):
                raise
            interrupted_message = backend_message("job.preprocess_interrupted")
            try:
                await asyncio.to_thread(
                    self._job_store.update_job,
                    job_id,
                    status="failed",
                    step="error",
                    message=interrupted_message,
                    errorMessage=interrupted_message,
                    error="interrupted",
                    progress=1.0,
                    jobKind="preprocess",
                )
            except Exception as exc:
                self._logger.error(
                    "preprocess_job_interrupted_update_failed job=%s error=%s",
                    job_id,
                    exc,
                )
            raise
        except Exception as exc:
            if await self._is_user_stopped_job(job_id):
                return
            if isinstance(exc, PreprocessPlanningError):
                self._logger.warning(
                    "preprocess_job_planning_failed session=%s error=%s",
                    session_id,
                    exc,
                )
                safe_message = str(exc).strip() or PREPROCESS_PLANNING_ERROR_MESSAGE
            else:
                self._logger.exception("preprocess_job_failed session=%s error=%s", session_id, exc)
                safe_message = "Couldn't finish preparing the selected singing line."
            await asyncio.to_thread(
                self._job_store.update_job,
                job_id,
                status="failed",
                step="error",
                message=safe_message,
                errorMessage=safe_message,
                progress=1.0,
                jobKind="preprocess",
            )
        finally:
            _preprocess_job_context.reset(context_token)
            if parent_job_id:
                await self._enqueue_sing_all_reconcile(parent_job_id)
            clear_log_context()

    async def _render_synthesis_action_required_message(
        self,
        session_id: str,
        user_id: str,
        score: Dict[str, Any],
        payload: Dict[str, Any],
        *,
        fallback_message: str,
    ) -> str:
        """Ask the LLM to turn a synthesize action_required payload into user-facing prose."""
        if self._llm_client is None:
            return fallback_message
        try:
            snapshot: Optional[Dict[str, Any]] = await self._sessions.get_snapshot(
                session_id, user_id
            )
        except Exception as exc:
            # The renderer falls back to a payload-only prompt.
            self._logger.warning(
                "synthesis_action_required_snapshot_unavailable session=%s error=%s",
                session_id,
                exc,
            )
            snapshot = None
        try:
            followup_response, followup_error = (
                await self._decide_message_only_followup_with_llm(
                    snapshot,
                    json.dumps(payload, sort_keys=True),
                    score,
                    session_id=session_id,
                    user_id=user_id,
                    instructions=SYNTHESIS_ACTION_REQUIRED_MESSAGE_ONLY_INSTRUCTIONS,
                )
            )
        except Exception as exc:
            self._logger.warning(
                "synthesis_action_required_llm_message_failed session=%s error=%s",
                session_id,
                exc,
            )
            return fallback_message
        if followup_error:
            self._logger.warning(
                "synthesis_action_required_llm_message_unavailable session=%s error=%s",
                session_id,
                followup_error,
            )
            return fallback_message
        final_message = (
            str(followup_response.final_message or "").strip()
            if followup_response is not None
            else ""
        )
        if not final_message:
            return fallback_message
        return self._format_followup_message_text(final_message)

    def _apply_preprocess_planning_context_defaults(
        self,
        tool_calls: List[ToolCall],
        planning_context: Dict[str, Any],
    ) -> List[ToolCall]:
        """Carry handoff-level selectors into executable preprocess calls."""
        target = planning_context.get("target")
        request = planning_context.get("request")
        verse_number = None
        if isinstance(target, dict):
            verse_number = target.get("verse_number")
        if verse_number is None and isinstance(request, dict):
            verse_number = request.get("verse_number")
        if verse_number is None:
            return tool_calls

        updated_calls: List[ToolCall] = []
        for call in tool_calls:
            if call.name != TOOL_PREPROCESS_VOICE_PARTS:
                updated_calls.append(call)
                continue
            arguments = copy.deepcopy(call.arguments)
            call_request = arguments.get("request")
            if not isinstance(call_request, dict):
                call_request = {}
            if call_request.get("verse_number") is None:
                call_request["verse_number"] = verse_number
                arguments["request"] = call_request
            updated_calls.append(ToolCall(name=call.name, arguments=arguments))
        return updated_calls

    async def _run_llm_tool_workflow(
        self,
        session_id: str,
        snapshot: Dict[str, Any],
        current_score: Dict[str, Any],
        tool_calls: List[ToolCall],
        *,
        initial_response_message: str,
        initial_include_score: bool,
        initial_thought_block: Optional[str],
        initial_thought_summary: Optional[str],
        user_id: str,
        user_email: str,
        current_credit_availability: Optional[Dict[str, int]] = None,
        forced_voicebank_id: Optional[str] = None,
        forced_language: Optional[str] = None,
        expand_repeats: bool = False,
        score_player_takes: Optional[List[Dict[str, Any]]] = None,
        preprocess_job_id: Optional[str] = None,
        progress_callback: Optional[Callable[[List[Dict[str, Any]]], Awaitable[None]]] = None,
        workflow_user_message: Optional[str] = None,
        originating_turn_id: Optional[str] = None,
        planner_v2: Optional["_PlannerV2State"] = None,
    ) -> Dict[str, Any]:
        """Execute an LLM-driven tool workflow with bounded repair turns.

        With planner_v2 (the job's first attempt came from planner v2), a repair
        re-asks the chooser only about the failing bars instead of asking the
        LLM for a new plan.
        """
        include_score = initial_include_score
        if current_credit_availability is None:
            current_credit_availability = await self._get_current_credit_availability(
                user_id,
            )
        response_message = initial_response_message
        thought_block_for_response = initial_thought_block
        pending_calls = list(tool_calls)
        working_score = current_score
        score_summary = snapshot.get("score_summary") if isinstance(snapshot, dict) else None
        # A tool round that saves a new score, such as adding a solfege line,
        # also saves its summary. Later rounds in this turn must check against
        # that summary, so track the score version it belongs to.
        score_version = _snapshot_score_version(snapshot)
        review_required_pending = False
        response: Dict[str, Any] = {"type": "chat_text", "message": response_message}
        last_action_required_payload: Optional[Dict[str, Any]] = None
        repeat_setting_changed = False
        reverb_fields: Dict[str, Any] = {}
        best_valid_candidate: Optional[WorkflowCandidate] = None
        best_invalid_candidate: Optional[WorkflowCandidate] = None
        bootstrap_plan_baseline: Optional[BootstrapPlanBaseline] = None
        fixed_structural_issue_keys: set[str] = set()
        fixed_other_issue_keys: set[str] = set()
        current_repair_scopes: List[Dict[str, Any]] = []
        attempt_number = 0
        max_attempts = max(1, self._settings.preprocess_max_attempts)
        attempt_messages: List[Dict[str, Any]] = []
        preprocess_run_id = preprocess_job_id or f"interactive-{uuid.uuid4().hex}"
        pending_thought_summary = initial_thought_summary or ""
        if any(call.name == "preprocess_voice_parts" for call in pending_calls):
            initial_attempt_entry = self._build_attempt_message_entry(
                attempt_number=1,
                final_message=initial_response_message,
                thought_summary=initial_thought_summary or "",
            )
            if initial_attempt_entry is not None:
                attempt_messages.append(initial_attempt_entry)
                if progress_callback is not None:
                    await progress_callback(attempt_messages)

        while True:
            if preprocess_job_id is not None:
                await self._raise_if_preprocess_stopped()
            attempt_number += 1
            explicit_verse_number = self._normalize_verse_number(
                (snapshot.get("files") or {}).get(EXPLICIT_VERSE_METADATA_KEY)
                if isinstance(snapshot.get("files"), dict)
                else None
            )
            attempted_plan = self._extract_preprocess_plan_from_tool_calls(pending_calls)
            is_preprocess_attempt = any(
                call.name == TOOL_PREPROCESS_VOICE_PARTS for call in pending_calls
            )
            attempt_diagnostics: Optional[Dict[str, Any]] = None
            if is_preprocess_attempt:
                # Keep the raw model output even if the executor process fails.
                attempt_diagnostics = await self._persist_preprocess_attempt_artifacts(
                    session_id=session_id,
                    user_id=user_id,
                    run_id=preprocess_run_id,
                    job_id=preprocess_job_id,
                    attempt_number=attempt_number,
                    planner_thinking=pending_thought_summary,
                    submitted_plan=attempted_plan,
                    tool_result=None,
                )
                self._attach_attempt_diagnostics(
                    attempt_messages,
                    attempt_number=attempt_number,
                    diagnostics=attempt_diagnostics,
                )
                if progress_callback is not None:
                    await progress_callback(attempt_messages)
            tool_result = await self._execute_tool_calls(
                session_id,
                working_score,
                pending_calls,
                user_id=user_id,
                score_summary=score_summary,
                user_email=user_email,
                explicit_verse_number=explicit_verse_number,
                forced_voicebank_id=forced_voicebank_id,
                forced_language=forced_language,
                expand_repeats=expand_repeats,
                score_player_takes=score_player_takes,
                originating_turn_id=originating_turn_id,
            )
            if is_preprocess_attempt:
                attempt_diagnostics = await self._persist_preprocess_attempt_artifacts(
                    session_id=session_id,
                    user_id=user_id,
                    run_id=preprocess_run_id,
                    job_id=preprocess_job_id,
                    attempt_number=attempt_number,
                    planner_thinking=pending_thought_summary,
                    submitted_plan=attempted_plan,
                    tool_result=tool_result,
                )
                self._attach_attempt_diagnostics(
                    attempt_messages,
                    attempt_number=attempt_number,
                    diagnostics=attempt_diagnostics,
                )
                if progress_callback is not None:
                    await progress_callback(attempt_messages)
            working_score = tool_result.score
            if tool_result.session_state_changed:
                include_score = True
            review_required_pending = review_required_pending or tool_result.review_required
            if tool_result.action_required_payload:
                last_action_required_payload = tool_result.action_required_payload
            if tool_result.expand_repeats is not None and tool_result.expand_repeats != expand_repeats:
                expand_repeats = tool_result.expand_repeats
                repeat_setting_changed = True
            if tool_result.reverb is not None:
                reverb_fields = {"reverb": tool_result.reverb}
            if tool_result.explicit_verse_number is not None:
                snapshot = dict(snapshot)
                files = snapshot.get("files")
                next_files = dict(files) if isinstance(files, dict) else {}
                next_files[EXPLICIT_VERSE_METADATA_KEY] = tool_result.explicit_verse_number
                snapshot["files"] = next_files
            candidate = self._build_workflow_candidate(
                attempt_number=attempt_number,
                tool_result=tool_result,
                fallback_message=response_message,
                attempted_plan=attempted_plan,
                incumbent_best_plan=best_valid_candidate.plan if best_valid_candidate is not None else None,
                repair_scopes=current_repair_scopes,
            )
            action_required_payload = (
                tool_result.action_required_payload
                if isinstance(tool_result.action_required_payload, dict)
                else {}
            )
            action_name = str(action_required_payload.get("action") or "").strip()
            if (
                best_valid_candidate is None
                and isinstance(attempted_plan, dict)
                and action_name == "plan_lint_failed"
            ):
                baseline_scopes = self._build_repair_scopes(
                    action_required_payload,
                    baseline_plan=attempted_plan,
                )
                next_baseline = BootstrapPlanBaseline(
                    attempt_number=attempt_number,
                    plan=copy.deepcopy(attempted_plan),
                    action=action_name,
                    lint_findings=[
                        dict(item)
                        for item in action_required_payload.get("lint_findings", [])
                        if isinstance(item, dict)
                    ],
                    repair_scopes=copy.deepcopy(baseline_scopes),
                )
                if bootstrap_plan_baseline is None:
                    self._logger.info(
                        "bootstrap_plan_baseline_set session=%s attempt=%s baseline_source=plan_lint_failed",
                        session_id,
                        attempt_number,
                    )
                else:
                    self._logger.info(
                        "bootstrap_plan_baseline_replaced session=%s attempt=%s previous_attempt=%s baseline_source=plan_lint_failed",
                        session_id,
                        attempt_number,
                        bootstrap_plan_baseline.attempt_number,
                    )
                bootstrap_plan_baseline = next_baseline
            replaced_best_valid = False
            replaced_best_invalid = False
            candidate_decision_reason = ""
            if candidate is not None:
                if candidate.comparable:
                    is_structural_regression = self._candidate_is_structural_regression(
                        candidate,
                        fixed_structural_issue_keys,
                    )
                    is_full_rewrite = self._candidate_is_full_rewrite(candidate)
                    if is_structural_regression:
                        candidate_decision_reason = "rejected_regression"
                    elif is_full_rewrite:
                        candidate_decision_reason = "rejected_full_rewrite"
                    elif self._candidate_is_better(candidate, best_valid_candidate):
                        if best_valid_candidate is not None:
                            fixed_structural_issue_keys.update(
                                set(best_valid_candidate.structural_issue_keys)
                                - set(candidate.structural_issue_keys)
                            )
                            fixed_other_issue_keys.update(
                                set(best_valid_candidate.other_p1_issue_keys)
                                - set(candidate.other_p1_issue_keys)
                            )
                        candidate = replace(candidate, decision_reason="promoted")
                        best_valid_candidate = candidate
                        replaced_best_valid = True
                        candidate_decision_reason = "promoted"
                        if bootstrap_plan_baseline is not None:
                            self._logger.info(
                                "bootstrap_plan_baseline_cleared session=%s attempt=%s promoted_attempt=%s",
                                session_id,
                                attempt_number,
                                candidate.attempt_number,
                            )
                            bootstrap_plan_baseline = None
                    else:
                        candidate_decision_reason = "rejected_worse_than_best"
                elif self._candidate_is_better(candidate, best_invalid_candidate):
                    candidate = replace(candidate, decision_reason="promoted_invalid")
                    best_invalid_candidate = candidate
                    replaced_best_invalid = True
                    candidate_decision_reason = "promoted_invalid"
                else:
                    candidate_decision_reason = "rejected_worse_than_best_invalid"
                if candidate_decision_reason and candidate.decision_reason != candidate_decision_reason:
                    candidate = replace(candidate, decision_reason=candidate_decision_reason)
            if any(call.name == "preprocess_voice_parts" for call in pending_calls) or candidate is not None:
                await self._sessions.append_preprocess_attempt_summary(
                    session_id,
                    self._build_preprocess_attempt_summary(
                        attempt_number=attempt_number,
                        tool_calls=pending_calls,
                        tool_result=tool_result,
                        candidate=candidate,
                        replaced_best_valid=replaced_best_valid,
                        replaced_best_invalid=replaced_best_invalid,
                        baseline_plan_source_for_next_repair=(
                            self._select_repair_baseline(
                                best_candidate=best_valid_candidate,
                                bootstrap_baseline=bootstrap_plan_baseline,
                                latest_attempted_plan=attempted_plan,
                            )[0]
                        ),
                        used_bootstrap_plan_baseline=bootstrap_plan_baseline is not None,
                        diagnostics=attempt_diagnostics,
                    ),
                )
            response = tool_result.audio_response or {
                "type": "chat_text",
                "message": response_message,
            }
            followup_prompt = tool_result.followup_prompt
            is_selection_blocker = action_name == "verse_selection_required"
            preprocess_iteration = any(
                call.name == "preprocess_voice_parts" for call in pending_calls
            ) or candidate is not None
            if is_selection_blocker:
                preprocess_iteration = False

            if followup_prompt is None:
                if response_message and (
                    response.get("type") == "chat_progress" or not response.get("message")
                ):
                    response["message"] = response_message
                if review_required_pending:
                    response["review_required"] = True
                break

            if preprocess_iteration:
                if best_valid_candidate is not None and best_valid_candidate.quality_class == 3:
                    best_valid_candidate = await self._materialize_review_candidate_if_needed(
                        session_id, best_valid_candidate
                    )
                    response = await self._render_selected_candidate_response(
                        session_id,
                        user_id,
                        working_score,
                        best_valid_candidate,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        stop_reason="quality_class_3",
                    )
                    include_score = True
                    break

                if attempt_number >= max_attempts:
                    best_valid_candidate, response, has_candidate = await self._final_attempt_response(
                        session_id,
                        user_id,
                        working_score,
                        best_valid_candidate,
                        best_invalid_candidate,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        max_attempts=max_attempts,
                        stop_reason="attempt_budget_exhausted",
                    )
                    include_score = include_score or has_candidate
                    break

                latest_snapshot = await self._sessions.get_snapshot(session_id, user_id)
                if _snapshot_score_version(latest_snapshot) != score_version:
                    if await self._regenerate_stale_solfege_lines(
                        session_id,
                        user_id,
                        previous_summary=score_summary,
                        current_summary=latest_snapshot.get("score_summary"),
                    ):
                        latest_snapshot = await self._sessions.get_snapshot(session_id, user_id)
                        working_score = (
                            (latest_snapshot.get("current_score") or {}).get("score") or working_score
                        )
                        include_score = True
                    score_version = _snapshot_score_version(latest_snapshot)
                    score_summary = latest_snapshot.get("score_summary")
                if planner_v2 is not None:
                    await self._raise_if_preprocess_stopped()
                    v2_calls, v2_stop_reason = await self._plan_preprocess_v2_repair(
                        planner_v2, last_action_required_payload or {}
                    )
                    if v2_calls is None:
                        best_valid_candidate, response, has_candidate = await self._final_attempt_response(
                            session_id,
                            user_id,
                            working_score,
                            best_valid_candidate,
                            best_invalid_candidate,
                            user_email=user_email,
                            current_credit_availability=current_credit_availability,
                            max_attempts=max_attempts,
                            stop_reason=v2_stop_reason or "planner_v2_nothing_to_rechoose",
                        )
                        include_score = include_score or has_candidate
                        break
                    attempt_messages.append({
                        "attempt_number": attempt_number + 1,
                        "message": backend_message("preprocess.v2_repairing"),
                    })
                    if progress_callback is not None:
                        await progress_callback(attempt_messages)
                    current_repair_scopes = self._build_repair_scopes(
                        last_action_required_payload or {},
                        baseline_plan=self._select_repair_baseline(
                            best_candidate=best_valid_candidate,
                            bootstrap_baseline=bootstrap_plan_baseline,
                            latest_attempted_plan=attempted_plan,
                        )[1],
                    )
                    pending_calls = v2_calls
                    pending_thought_summary = ""
                    continue
                repair_envelope = self._build_repair_planning_envelope(
                    best_valid_candidate,
                    bootstrap_plan_baseline,
                    candidate,
                    last_action_required_payload,
                    attempt_number=attempt_number,
                    max_attempts=max_attempts,
                    fixed_structural_issue_keys=fixed_structural_issue_keys,
                    fixed_other_issue_keys=fixed_other_issue_keys,
                )
                repair_notice_task = self._start_repair_notice(
                    attempt_messages,
                    progress_callback,
                    latest_snapshot,
                    working_score,
                    repair_envelope=repair_envelope,
                    attempt_number=attempt_number + 1,
                    max_attempts=max_attempts,
                    selected_voicebank_id=forced_voicebank_id,
                    user_id=user_id,
                    user_email=user_email,
                    current_credit_availability=current_credit_availability,
                )
                try:
                    repair_response, repair_error = await self._decide_followup_with_llm(
                        latest_snapshot,
                        json.dumps(repair_envelope, sort_keys=True, separators=(",", ":")),
                        working_score,
                        session_id=session_id,
                        user_id=user_id,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        selected_voicebank_id=forced_voicebank_id,
                        selected_language=forced_language,
                        expand_repeats=expand_repeats,
                        role=LlmRole.PREPROCESS,
                    )
                finally:
                    await self._finish_repair_notice(repair_notice_task)
                if repair_error:
                    best_valid_candidate = await self._materialize_review_candidate_if_needed(
                        session_id, best_valid_candidate
                    )
                    candidate_response = await self._render_selected_candidate_response(
                        session_id,
                        user_id,
                        working_score,
                        best_valid_candidate,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        stop_reason="repair_planning_failed",
                    )
                    if candidate_response is not None:
                        candidate_response["warning"] = repair_error
                        response = candidate_response
                        include_score = True
                        break
                    invalid_error = self._build_invalid_candidate_error(best_invalid_candidate)
                    if invalid_error is not None:
                        return invalid_error
                    return {"type": "chat_error", "message": repair_error}

                if repair_response is None or not repair_response.tool_calls:
                    best_valid_candidate = await self._materialize_review_candidate_if_needed(
                        session_id, best_valid_candidate
                    )
                    candidate_response = await self._render_selected_candidate_response(
                        session_id,
                        user_id,
                        working_score,
                        best_valid_candidate,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        stop_reason="repair_plan_missing",
                    )
                    if candidate_response is not None:
                        candidate_response["warning"] = (
                            "LLM did not return a repair preprocess plan."
                        )
                        response = candidate_response
                        include_score = True
                        break
                    invalid_error = self._build_invalid_candidate_error(best_invalid_candidate)
                    if invalid_error is not None:
                        return invalid_error
                    return {
                        "type": "chat_error",
                        "message": "LLM did not return a repair preprocess plan.",
                    }

                self._logger.debug(
                    "chat_llm_followup_repair session=%s response=%s",
                    session_id,
                    {
                        "tool_calls": [
                            {
                                "name": call.name,
                                "arguments": summarize_payload(call.arguments),
                            }
                            for call in repair_response.tool_calls
                        ],
                        "final_message": repair_response.final_message,
                        "include_score": repair_response.include_score,
                        "thought_summary": summarize_payload(repair_response.thought_summary),
                    },
                )
                include_score = include_score or repair_response.include_score
                response_message = self._merge_thought_summary(
                    repair_response.final_message or response_message,
                    repair_response.thought_summary,
                    repair_response.tool_calls,
                )
                thought_block_for_response = self._format_thought_summary_block(
                    repair_response.thought_summary,
                    repair_response.tool_calls,
                ) or thought_block_for_response
                repair_attempt_entry = self._build_attempt_message_entry(
                    attempt_number=attempt_number + 1,
                    final_message=repair_response.final_message or "",
                    thought_summary=repair_response.thought_summary,
                )
                if repair_attempt_entry is not None:
                    self._merge_repair_attempt_entry(attempt_messages, repair_attempt_entry)
                    if progress_callback is not None:
                        await progress_callback(attempt_messages)
                current_repair_scopes = self._build_repair_scopes(
                    last_action_required_payload or {},
                    baseline_plan=self._select_repair_baseline(
                        best_candidate=best_valid_candidate,
                        bootstrap_baseline=bootstrap_plan_baseline,
                        latest_attempted_plan=attempted_plan,
                    )[1],
                )
                pending_calls = list(repair_response.tool_calls)
                pending_thought_summary = repair_response.thought_summary or ""
                continue

            latest_snapshot = await self._sessions.get_snapshot(session_id, user_id)
            if _snapshot_score_version(latest_snapshot) != score_version:
                if await self._regenerate_stale_solfege_lines(
                    session_id,
                    user_id,
                    previous_summary=score_summary,
                    current_summary=latest_snapshot.get("score_summary"),
                ):
                    latest_snapshot = await self._sessions.get_snapshot(session_id, user_id)
                    working_score = (
                        (latest_snapshot.get("current_score") or {}).get("score") or working_score
                    )
                    include_score = True
                score_version = _snapshot_score_version(latest_snapshot)
                score_summary = latest_snapshot.get("score_summary")
            if tool_result.followup_message_only:
                message_only_instructions = tool_result.followup_instructions or (
                    INSUFFICIENT_CREDITS_MESSAGE_ONLY_INSTRUCTIONS
                    if tool_result.action_required_payload
                    and tool_result.action_required_payload.get("action")
                    == "insufficient_credits"
                    else (
                        "This is a message-only follow-up for a tool execution "
                        "blocker. No tools will be executed from this response. "
                        "Explain the blocker concisely and ask the user to choose "
                        "or confirm the single next action."
                    )
                )
                followup_response, followup_error = (
                    await self._decide_message_only_followup_with_llm(
                        latest_snapshot,
                        followup_prompt,
                        working_score,
                        session_id=session_id,
                        user_id=user_id,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        selected_voicebank_id=forced_voicebank_id,
                        selected_language=forced_language,
                        expand_repeats=expand_repeats,
                        instructions=message_only_instructions,
                        presentation_quote=presented_quote(
                            _json_object_or_none(followup_prompt)
                        ),
                    )
                )
                if (
                    tool_result.metadata_on_presented
                    and followup_error is None
                    and followup_response is not None
                    and str(followup_response.final_message or "").strip()
                ):
                    for key, value in tool_result.metadata_on_presented.items():
                        await self._sessions.set_metadata(session_id, key, value)
                    if ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY in tool_result.metadata_on_presented:
                        await self._sessions.set_metadata(
                            session_id,
                            ACTIVE_SYNTHESIS_QUOTE_TURN_METADATA_KEY,
                            str(originating_turn_id or ""),
                        )
            else:
                followup_response, followup_error = await self._decide_followup_with_llm(
                    latest_snapshot,
                    followup_prompt,
                    working_score,
                    session_id=session_id,
                    user_id=user_id,
                    user_email=user_email,
                    current_credit_availability=current_credit_availability,
                    selected_voicebank_id=forced_voicebank_id,
                    selected_language=forced_language,
                    expand_repeats=expand_repeats,
                )
            if followup_error:
                best_valid_candidate = await self._materialize_review_candidate_if_needed(
                    session_id, best_valid_candidate
                )
                candidate_response = self._build_candidate_response(best_valid_candidate)
                if candidate_response is not None:
                    candidate_response["warning"] = followup_error
                    response = candidate_response
                    include_score = True
                    break
                invalid_error = self._build_invalid_candidate_error(best_invalid_candidate)
                if invalid_error is not None:
                    return invalid_error
                # The room is saved even when the reply about it could not be written.
                return {"type": "chat_error", "message": followup_error, **reverb_fields}

            if followup_response is None:
                response["message"] = followup_prompt
                if review_required_pending:
                    response["review_required"] = True
                break

            self._logger.debug(
                "chat_llm_followup session=%s response=%s",
                session_id,
                {
                    "tool_calls": [
                        {
                            "name": call.name,
                            "arguments": summarize_payload(call.arguments),
                        }
                        for call in followup_response.tool_calls
                    ],
                    "final_message": followup_response.final_message,
                    "include_score": followup_response.include_score,
                    "thought_summary": summarize_payload(followup_response.thought_summary),
                },
            )
            if followup_response.thought_summary and any(
                call.name == "preprocess_voice_parts"
                for call in followup_response.tool_calls
            ):
                self._logger.debug(
                    "chat_llm_followup_preprocess_thought_summary session=%s thought_summary=%s",
                    session_id,
                    followup_response.thought_summary,
                )
            include_score = include_score or followup_response.include_score
            response_message = self._merge_thought_summary(
                followup_response.final_message or response_message,
                followup_response.thought_summary,
                followup_response.tool_calls,
            )
            thought_block_for_response = self._format_thought_summary_block(
                followup_response.thought_summary,
                followup_response.tool_calls,
            ) or thought_block_for_response

            if self._should_start_preprocess_workflow(followup_response.tool_calls):
                if progress_callback is not None:
                    raise RuntimeError(
                        "Preprocess workflow handoff cannot start from inside a preprocess job."
                    )
                refusal = await self._preprocess_handoff_refusal(user_id, session_id)
                if refusal is not None:
                    pending_calls = list(followup_response.tool_calls)
                    pending_thought_summary = followup_response.thought_summary or ""
                    continue
                latest_files = latest_snapshot.get("files")
                handoff_explicit_verse_number = self._normalize_verse_number(
                    latest_files.get(EXPLICIT_VERSE_METADATA_KEY)
                    if isinstance(latest_files, dict)
                    else None
                )
                requires_verse_selection = self._tool_calls_require_verse_selection(
                    followup_response.tool_calls,
                    score=working_score,
                    score_summary=latest_snapshot.get("score_summary"),
                    explicit_verse_number=handoff_explicit_verse_number,
                )
                if requires_verse_selection:
                    action_required = self._build_verse_selection_required_action(
                        score=working_score,
                        score_summary=latest_snapshot.get("score_summary"),
                        tool_attempted=TOOL_START_PREPROCESS_WORKFLOW,
                        explicit_verse_number=handoff_explicit_verse_number,
                    )
                    verse_message = await self._verse_selection_followup_message(
                        latest_snapshot,
                        working_score,
                        action_required,
                        default_message=response_message,
                        session_id=session_id,
                        user_id=user_id,
                        user_email=user_email,
                        current_credit_availability=current_credit_availability,
                        selected_voicebank_id=forced_voicebank_id,
                        selected_language=forced_language,
                        expand_repeats=expand_repeats,
                    )
                    await self._sessions.append_history(session_id, "assistant", verse_message)
                    return {
                        "type": "chat_text",
                        "message": verse_message,
                        "action_required": action_required,
                    }
                planning_context = self._build_preprocess_workflow_planning_context(
                    followup_response.tool_calls,
                    user_message=workflow_user_message or "",
                )
                return await self._start_preprocess_job(
                    session_id,
                    working_score,
                    [],
                    initial_message=response_message,
                    initial_thought_summary=followup_response.thought_summary,
                    user_id=user_id,
                    user_email=user_email,
                    planning_context=planning_context,
                    originating_turn_id=originating_turn_id,
                )

            if not followup_response.tool_calls:
                best_valid_candidate = await self._materialize_review_candidate_if_needed(
                    session_id, best_valid_candidate
                )
                candidate_response = self._build_candidate_response(best_valid_candidate)
                if candidate_response is not None:
                    response = candidate_response
                    response["message"] = self._format_followup_message_text(response_message)
                    response["review_required"] = True
                    include_score = True
                else:
                    response = {
                        "type": "chat_text",
                        "message": self._format_followup_message_text(response_message),
                    }
                    if review_required_pending:
                        response["review_required"] = True
                break

            pending_calls = list(followup_response.tool_calls)
            pending_thought_summary = followup_response.thought_summary or ""

        response = self._attach_attempt_messages(response, attempt_messages)
        if isinstance(last_action_required_payload, dict):
            response["action_required"] = copy.deepcopy(last_action_required_payload)
        if repeat_setting_changed:
            response["expand_repeats"] = expand_repeats
        response.update(reverb_fields)
        if include_score or response.get("review_required"):
            updated_snapshot = await self._sessions.get_snapshot(session_id, user_id)
            updated_score = updated_snapshot.get("current_score")
            if updated_score is not None:
                response["current_score"] = updated_score
            updated_summary = updated_snapshot.get("score_summary")
            if isinstance(updated_summary, dict):
                response["score_summary"] = updated_summary
            solfege_settings = updated_snapshot.get("solfege_settings")
            if isinstance(solfege_settings, dict):
                response["solfege_settings"] = solfege_settings
        return response

    async def _set_reverb(
        self, session_id: str, user_id: str, arguments: Dict[str, Any],
        current_score: Dict[str, Any], explicit_verse_number: Optional[str],
    ) -> ToolExecutionResult:
        """Save the room the user asked for, by the same rules as the player's toolbar."""
        fields: Dict[str, Any] = {}
        try:
            change = ReverbChange.model_validate(arguments)
        except ValidationError as exc:
            payload: Dict[str, Any] = {
                "status": "invalid_reverb",
                "problems": [f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()],
            }
        else:
            setting = await self._sessions.change_reverb(session_id, user_id, change)
            if setting is None:
                payload = {"status": "room_required",
                           "rooms": [space for space in get_args(ReverbSpace) if space != "off"]}
            else:
                payload = {"status": "reverb_set", "space": setting.space,
                           "amount_percent": setting.amount_percent}
                fields = {"reverb": setting.model_dump()}
        return ToolExecutionResult(
            score=current_score,
            audio_response={"type": "chat_text", "message": ""},
            followup_prompt=json.dumps(payload, sort_keys=True),
            followup_message_only=True,
            followup_instructions=SET_REVERB_MESSAGE_ONLY_INSTRUCTIONS,
            explicit_verse_number=explicit_verse_number,
            **fields,
        )

    async def get_solfege_settings(
        self, session_id: str, *, user_id: Optional[str]
    ) -> Dict[str, Any]:
        """Return canonical solfege settings and current score version."""
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        current_score = snapshot.get("current_score")
        return {
            "settings": dict(snapshot.get("solfege_settings") or {}),
            "score_version": (
                current_score.get("version") if isinstance(current_score, dict) else 0
            ),
        }

    async def update_solfege_settings(
        self,
        session_id: str,
        *,
        user_id: Optional[str],
        system: str,
        mode: str,
    ) -> Dict[str, Any]:
        """Apply a direct UI settings change under the session chat lock."""
        lock = await self._get_chat_lock(session_id)
        async with lock:
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
            return await self._apply_solfege_settings_change(
                session_id,
                snapshot=snapshot,
                user_id=user_id,
                desired={"system": system, "mode": mode},
            )

    async def _apply_solfege_settings_change(
        self,
        session_id: str,
        *,
        snapshot: Dict[str, Any],
        user_id: Optional[str],
        desired: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Rewrite generated verses and persist canonical score/settings state."""
        current_settings = dict(snapshot.get("solfege_settings") or {})
        settings = {
            "system": str(desired.get("system") or current_settings.get("system") or "movable_do"),
            "mode": str(desired.get("mode") or current_settings.get("mode") or "major"),
        }
        files = snapshot.get("files") or {}
        configured_path = files.get("musicxml_path") if isinstance(files, dict) else None
        if not isinstance(configured_path, str) or not configured_path:
            persisted_settings = await self._sessions.set_solfege_settings(
                session_id, settings
            )
            current_score = snapshot.get("current_score")
            score_version = (
                int(current_score.get("version") or 0)
                if isinstance(current_score, dict)
                else 0
            )
            return {
                "status": "ready",
                "settings": persisted_settings,
                "score_version": score_version,
                "updated_generated_verses": [],
                "current_score": current_score,
                "score_summary": snapshot.get("score_summary"),
            }
        source_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
        output_path = self._sessions.session_dir(session_id) / f"score-solfege-{uuid.uuid4().hex}.xml"
        args = {
            "source_musicxml_path": self._mcp_musicxml_path(source_path),
            "output_musicxml_path": str(output_path.relative_to(self._settings.project_root)),
            "settings": settings,
            "selected_verse_number": self._score_selected_verse_number(
                ((snapshot.get("current_score") or {}).get("score") or {})
                if isinstance(snapshot.get("current_score"), dict)
                else {}
            ),
            "selected_lyric_selection": (
                ((snapshot.get("current_score") or {}).get("score") or {}).get(
                    "selected_lyric_selection"
                )
                if isinstance(snapshot.get("current_score"), dict)
                else None
            ),
        }
        result = await asyncio.to_thread(
            self._router.call_tool, TOOL_MODIFY_SOLFEGE_SETTINGS, args
        )
        if not isinstance(result, dict):
            raise ValueError("Unable to update solfege settings.")
        if result.get("status") != "ready":
            raise ValueError(str(result.get("message") or "Unable to update solfege settings."))
        score, summary, version = await self._persist_solfege_result(
            session_id,
            result,
            update_settings=settings,
        )
        return {
            "status": "ready",
            "settings": dict(result.get("settings") or settings) | {
                "revision": int((await self._sessions.get_snapshot(session_id, user_id))["solfege_settings"]["revision"])
            },
            "score_version": version,
            "updated_generated_verses": list(result.get("updated_generated_verses") or []),
            "current_score": {"score": score, "version": version},
            "score_summary": summary,
        }

    async def _persist_solfege_result(
        self,
        session_id: str,
        result: Dict[str, Any],
        *,
        update_settings: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], Optional[Dict[str, Any]], int]:
        """Persist a successful solfege transform as the active session score."""
        score = result.get("derived_score")
        if not isinstance(score, dict):
            raise ValueError("Solfege transform did not return a parsed score.")
        summary = result.get("score_summary")
        path_value = result.get("derived_musicxml_path")
        if not isinstance(path_value, str) or not path_value:
            raise ValueError("Solfege transform did not return an output path.")
        path = Path(path_value).resolve()
        score["source_musicxml_path"] = str(path)
        if isinstance(summary, dict):
            session = await self._sessions.get_session(session_id, None)
            if isinstance(session.score_summary, dict):
                summary = carry_resolved_instrument_programs(session.score_summary, summary)
        version = await self._sessions.set_score(
            session_id, score, summary=summary if isinstance(summary, dict) else None,
            baseline=True, solfege_settings=update_settings,
        )
        return score, summary if isinstance(summary, dict) else None, version

    async def _regenerate_stale_solfege_lines(
        self,
        session_id: str,
        user_id: Optional[str],
        *,
        previous_summary: Optional[Dict[str, Any]],
        current_summary: Optional[Dict[str, Any]],
    ) -> bool:
        """Generate solfege lines again for parts whose music a tool round changed.

        A generated solfege line is derived from its part's notes. When an edit
        changes those notes, the line no longer matches them, so it is
        generated again and saved as a further score version. Returns whether
        anything was regenerated.
        """
        previous_signatures = {
            str(part.get("part_id")): part.get("part_signature")
            for part in (previous_summary or {}).get("parts") or []
            if isinstance(part, dict) and part.get("part_signature")
        }
        stale_part_ids = sorted(
            {
                str(part.get("raw_part_id") or part.get("part_id"))
                for part in (current_summary or {}).get("parts") or []
                if isinstance(part, dict)
                and str(part.get("part_id")) in previous_signatures
                and part.get("part_signature") != previous_signatures[str(part.get("part_id"))]
                and any(
                    isinstance(verse, dict) and verse.get("is_generated_solfege")
                    for verse in part.get("lyric_verses") or []
                )
            }
        )
        if not stale_part_ids:
            return False
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        current_score = (snapshot.get("current_score") or {}).get("score") or {}
        source_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
        output_path = self._sessions.session_dir(session_id) / f"score-solfege-{uuid.uuid4().hex}.xml"
        result = await asyncio.to_thread(
            self._router.call_tool,
            "regenerate_solfege_verses",
            {
                "source_musicxml_path": self._mcp_musicxml_path(source_path),
                "output_musicxml_path": str(output_path.relative_to(self._settings.project_root)),
                "part_ids": stale_part_ids,
                "settings": dict(snapshot.get("solfege_settings") or {}),
                "selected_verse_number": current_score.get("selected_verse_number"),
                "selected_lyric_selection": current_score.get("selected_lyric_selection"),
            },
        )
        if not isinstance(result, dict) or result.get("status") != "ready":
            self._logger.warning(
                "solfege_regeneration_failed session=%s parts=%s result=%s",
                session_id,
                stale_part_ids,
                summarize_payload(result),
            )
            return False
        await self._persist_solfege_result(session_id, result)
        self._logger.info(
            "solfege_regenerated session=%s parts=%s", session_id, stale_part_ids
        )
        return True

    def _without_resolved_program_assignments(
        self,
        arguments: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
        *,
        session_id: str,
    ) -> Dict[str, Any]:
        """Drop assignments for instruments that already have a program."""
        kept, dropped = drop_resolved_program_assignments(
            score_summary if isinstance(score_summary, dict) else {},
            arguments.get("instrument_program_assignments"),
        )
        if not dropped:
            return arguments
        self._logger.info(
            "instrument_program_assignments_ignored session=%s ids=%s", session_id, dropped
        )
        updated = dict(arguments)
        if kept is None:
            updated.pop("instrument_program_assignments", None)
        else:
            updated["instrument_program_assignments"] = kept
        return updated

    def _mcp_musicxml_path(self, path: Path) -> str:
        """Return a project-relative path when possible for an MCP file request."""
        try:
            return str(path.resolve().relative_to(self._settings.project_root.resolve()))
        except ValueError:
            return str(path.resolve())

    def _build_repair_planning_prompt(
        self,
        best_candidate: Optional["WorkflowCandidate"],
        bootstrap_plan_baseline: Optional["BootstrapPlanBaseline"],
        latest_candidate: Optional["WorkflowCandidate"],
        action_required_payload: Optional[Dict[str, Any]],
        *,
        attempt_number: int,
        max_attempts: int,
        fixed_structural_issue_keys: Optional[set[str]] = None,
        fixed_other_issue_keys: Optional[set[str]] = None,
    ) -> str:
        """Build the next repair-planning prompt for a non-terminal preprocess candidate."""
        return json.dumps(
            self._build_repair_planning_envelope(
                best_candidate,
                bootstrap_plan_baseline,
                latest_candidate,
                action_required_payload,
                attempt_number=attempt_number,
                max_attempts=max_attempts,
                fixed_structural_issue_keys=fixed_structural_issue_keys,
                fixed_other_issue_keys=fixed_other_issue_keys,
            ),
            sort_keys=True,
        )

    def _build_repair_planning_envelope(
        self,
        best_candidate: Optional["WorkflowCandidate"],
        bootstrap_plan_baseline: Optional["BootstrapPlanBaseline"],
        latest_candidate: Optional["WorkflowCandidate"],
        action_required_payload: Optional[Dict[str, Any]],
        *,
        attempt_number: int,
        max_attempts: int,
        fixed_structural_issue_keys: Optional[set[str]] = None,
        fixed_other_issue_keys: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        """Build the repair-planning envelope; the repair notice reuses its failure fields."""
        payload = (
            action_required_payload
            if isinstance(action_required_payload, dict)
            else latest_candidate.result_payload if latest_candidate is not None else {}
        )
        latest_attempted_plan = latest_candidate.plan if latest_candidate is not None else None
        baseline_source, baseline_plan = self._select_repair_baseline(
            best_candidate=best_candidate,
            bootstrap_baseline=bootstrap_plan_baseline,
            latest_attempted_plan=latest_attempted_plan,
        )
        repair_context = self._build_repair_context_summary(
            payload,
            baseline_plan=baseline_plan,
            attempt_number=attempt_number,
            max_attempts=max_attempts,
            latest_candidate=latest_candidate,
            best_candidate=best_candidate,
            fixed_structural_issue_keys=fixed_structural_issue_keys or set(),
            fixed_other_issue_keys=fixed_other_issue_keys or set(),
        )
        envelope = {
            "tool": "preprocess_voice_parts",
            "phase": "preprocess_repair_planning",
            "tool_result": _without_result_score(payload),
            "repair_constraints": self._build_repair_constraints(payload),
            "baseline_plan_source": baseline_source,
            "baseline_plan": copy.deepcopy(baseline_plan) if isinstance(baseline_plan, dict) else None,
            "latest_attempted_plan_summary": (
                self._build_latest_attempted_plan_summary(latest_candidate, best_candidate)
                if best_candidate is not None
                else None
            ),
            "repair_context": repair_context,
        }
        return envelope

    def _build_repair_constraints(self, payload: Dict[str, Any]) -> List[str]:
        """Return hard planning constraints implied by the latest tool failure."""
        if not isinstance(payload, dict):
            return []
        constraints: List[str] = []
        action = str(payload.get("action") or "").strip()
        if action == "target_voice_part_not_found":
            options = payload.get("voice_part_options")
            constraints.append(
                "The attempted target voice_part_id does not exist. Retry using only "
                f"one of voice_part_options for that part: {options!r}. Do not create "
                "new voice_part_id values."
            )
        lint_findings = payload.get("lint_findings")
        if isinstance(lint_findings, list):
            for finding in lint_findings:
                if not isinstance(finding, dict):
                    continue
                if str(finding.get("rule") or "") != "invented_target_voice_part":
                    continue
                attrs = finding.get("failing_attributes")
                available = (
                    attrs.get("available_voice_part_ids")
                    if isinstance(attrs, dict)
                    else finding.get("available_voice_part_ids")
                )
                constraints.append(
                    "The plan used an invented target voice_part_id. Retry using only "
                    f"the listed available_voice_part_ids for that same part: {available!r}. "
                    "Same-voice chord notes must be handled by ranked extraction into an "
                    "existing target, not by creating a synthetic target lane."
                )
        return constraints

    def _select_repair_baseline(
        self,
        *,
        best_candidate: Optional["WorkflowCandidate"],
        bootstrap_baseline: Optional["BootstrapPlanBaseline"],
        latest_attempted_plan: Optional[Dict[str, Any]],
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Select the concrete baseline plan for the next repair turn."""
        if best_candidate is not None and isinstance(best_candidate.plan, dict):
            return "best_plan_so_far", best_candidate.plan
        if bootstrap_baseline is not None:
            return "bootstrap_plan_baseline", bootstrap_baseline.plan
        if isinstance(latest_attempted_plan, dict):
            return "latest_attempted_plan", latest_attempted_plan
        return "none", None

    def _build_workflow_candidate(
        self,
        *,
        attempt_number: int,
        tool_result: "ToolExecutionResult",
        fallback_message: str,
        attempted_plan: Optional[Dict[str, Any]],
        incumbent_best_plan: Optional[Dict[str, Any]] = None,
        repair_scopes: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional["WorkflowCandidate"]:
        """Build a candidate summary from a preprocess tool result."""
        payload: Optional[Dict[str, Any]] = None
        review_required = False
        outcome_stage = "unknown"
        outcome_preference = 99
        comparable = False
        if isinstance(tool_result.action_required_payload, dict):
            payload = tool_result.action_required_payload
            action = str(payload.get("action") or "").strip()
            if action == "plan_lint_failed":
                return None
            if action == "validation_failed_needs_review":
                outcome_stage = "postflight_reviewable"
                outcome_preference = 2
                comparable = True
            else:
                outcome_stage = "postflight_unusable"
            target_results = self._extract_target_results(payload)
            issue_entries = self._collect_issue_entries_for_payload(
                payload,
                target_results=target_results,
            )
            if not issue_entries and not target_results:
                return None
            structurally_valid = self._targets_are_structurally_valid(target_results, issue_entries)
            review_required = structurally_valid
        elif tool_result.review_required and tool_result.followup_prompt:
            parsed = self._parse_followup_prompt_payload(
                tool_result.followup_prompt,
                attempt_number=attempt_number,
            )
            if parsed is None:
                return None
            payload = parsed
            target_results = self._extract_target_results(parsed)
            issue_entries = self._collect_issue_entries_for_payload(
                parsed,
                target_results=target_results,
            )
            structurally_valid = True
            review_required = True
            status = str(parsed.get("status") or "").strip()
            if status == "ready":
                outcome_stage = "ready"
                outcome_preference = 0
            else:
                outcome_stage = "ready_with_warnings"
                outcome_preference = 1
            comparable = True
        else:
            return None

        if target_results:
            structural_p1_measures = self._aggregate_target_impacted_measures(
                target_results, severity="P1", domain="STRUCTURAL"
            )
            other_p1_measures = self._aggregate_target_impacted_measures(
                target_results, severity="P1", domain="LYRIC"
            )
            p2_measures = self._aggregate_target_impacted_measures(
                target_results, severity="P2"
            )
        else:
            structural_p1_measures = self._count_impacted_measures(
                issue_entries, severity="P1", domain="STRUCTURAL"
            )
            other_p1_measures = self._count_impacted_measures(
                issue_entries, severity="P1", domain="LYRIC"
            )
            p2_measures = self._count_impacted_measures(issue_entries, severity="P2")
        quality_class = self._classify_candidate_quality(
            structural_p1_measures=structural_p1_measures,
            other_p1_measures=other_p1_measures,
            p2_measures=p2_measures,
        )
        issue_keys = self._issue_keys_for_issues(issue_entries)
        structural_issue_keys = [
            key
            for key, issue in issue_keys
            if str(issue.get("rule_severity") or "") == "P1"
            and str(issue.get("rule_domain") or "") == "STRUCTURAL"
        ]
        other_issue_keys = [
            key
            for key, issue in issue_keys
            if str(issue.get("rule_severity") or "") == "P1"
            and str(issue.get("rule_domain") or "") != "STRUCTURAL"
        ]
        out_of_scope_changed_section_count = 0
        plan_delta_size = 0
        section_change_ratio = 0.0
        measure_change_ratio = 0.0
        if comparable and isinstance(attempted_plan, dict) and isinstance(incumbent_best_plan, dict):
            change_metrics = self._compute_plan_change_metrics(
                best_plan=incumbent_best_plan,
                candidate_plan=attempted_plan,
                repair_scopes=repair_scopes or [],
            )
            out_of_scope_changed_section_count = change_metrics["out_of_scope_changed_section_count"]
            plan_delta_size = change_metrics["plan_delta_size"]
            section_change_ratio = change_metrics["section_change_ratio"]
            measure_change_ratio = change_metrics["measure_change_ratio"]
        candidate_tuple = (
            structural_p1_measures,
            other_p1_measures,
            p2_measures,
            out_of_scope_changed_section_count,
            plan_delta_size,
        )
        return WorkflowCandidate(
            attempt_number=attempt_number,
            score=tool_result.score,
            message=str(payload.get("message") or fallback_message),
            plan=copy.deepcopy(attempted_plan) if isinstance(attempted_plan, dict) else None,
            review_required=review_required,
            outcome_stage=outcome_stage,
            outcome_preference=outcome_preference,
            comparable=comparable,
            quality_class=quality_class,
            structurally_valid=structurally_valid,
            structural_p1_measures=structural_p1_measures,
            other_p1_measures=other_p1_measures,
            p2_measures=p2_measures,
            structural_issue_keys=structural_issue_keys,
            other_p1_issue_keys=other_issue_keys,
            candidate_tuple=candidate_tuple,
            issues=issue_entries,
            target_results=target_results,
            result_payload=dict(payload),
            action_required_payload=tool_result.action_required_payload,
            review_materialization=tool_result.review_materialization,
            out_of_scope_changed_section_count=out_of_scope_changed_section_count,
            plan_delta_size=plan_delta_size,
            section_change_ratio=section_change_ratio,
            measure_change_ratio=measure_change_ratio,
        )

    def _parse_followup_prompt_payload(
        self,
        followup_prompt: str,
        *,
        attempt_number: int,
    ) -> Optional[Dict[str, Any]]:
        """Parse structured follow-up prompt payload and log malformed content."""
        try:
            parsed = json.loads(followup_prompt)
        except json.JSONDecodeError as exc:
            self._logger.warning(
                "preprocess_followup_prompt_malformed_json attempt=%s error=%s payload=%s",
                attempt_number,
                exc,
                summarize_payload(followup_prompt),
            )
            return None
        if not isinstance(parsed, dict):
            self._logger.warning(
                "preprocess_followup_prompt_non_object attempt=%s payload=%s",
                attempt_number,
                summarize_payload(parsed),
            )
            return None
        return parsed

    def _collect_issue_entries_for_payload(
        self,
        payload: Dict[str, Any],
        *,
        target_results: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Collect normalized issues from visible targets when present, else payload-level issues."""
        effective_target_results = (
            target_results if isinstance(target_results, list) else self._extract_target_results(payload)
        )
        if effective_target_results:
            return self._aggregate_visible_target_issues(effective_target_results)
        return self._extract_issue_entries(payload)

    def _extract_issue_entries(
        self,
        payload: Dict[str, Any],
        *,
        default_context: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Collect normalized issue entries from preprocess result payloads."""
        issue_entries: List[Dict[str, Any]] = []
        context = default_context if isinstance(default_context, dict) else payload

        def _normalized_issue(entry: Dict[str, Any]) -> Dict[str, Any]:
            normalized = dict(entry)
            if "rule_severity" not in normalized and "severity" in normalized:
                normalized["rule_severity"] = normalized.get("severity")
            if "rule_domain" not in normalized and "domain" in normalized:
                normalized["rule_domain"] = normalized.get("domain")
            for field, fallback_key in (
                ("part_index", "part_index"),
                ("target_voice_part_id", "target_voice_part_id"),
                ("target_voice_part", "target_voice_part"),
                ("source_part_index", "source_part_index"),
                ("source_voice_part_id", "source_voice_part_id"),
            ):
                if normalized.get(field) is None and isinstance(context, dict):
                    fallback = context.get(field)
                    if fallback is None and field == "target_voice_part_id":
                        fallback = context.get("target_voice_part")
                    if fallback is None and field == "target_voice_part":
                        fallback = context.get("target_voice_part_id")
                    if fallback is not None:
                        normalized[field] = fallback
            return normalized
        failed_rules = payload.get("failed_validation_rules")
        if isinstance(failed_rules, list):
            for entry in failed_rules:
                if isinstance(entry, dict):
                    issue_entries.append(_normalized_issue(entry))
        warnings = payload.get("warnings")
        if isinstance(warnings, list):
            for entry in warnings:
                if not isinstance(entry, dict):
                    continue
                rule_metadata = entry.get("rule_metadata")
                if isinstance(rule_metadata, dict):
                    issue_entries.append(_normalized_issue(rule_metadata))
        lint_findings = payload.get("lint_findings")
        if isinstance(lint_findings, list):
            for entry in lint_findings:
                if isinstance(entry, dict):
                    issue_entries.append(_normalized_issue(entry))
        return issue_entries

    def _extract_target_results(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Collect normalized per-target preprocess results from payload."""
        raw_targets = payload.get("targets")
        if not isinstance(raw_targets, list):
            return []
        normalized_targets: List[Dict[str, Any]] = []
        for entry in raw_targets:
            if not isinstance(entry, dict):
                continue
            normalized = dict(entry)
            issues = normalized.get("issues")
            if isinstance(issues, list):
                normalized["issues"] = [
                    self._normalize_issue_for_candidate(item)
                    for item in issues
                    if isinstance(item, dict)
                ]
            else:
                normalized["issues"] = self._extract_issue_entries(
                    normalized,
                    default_context={
                        "part_index": normalized.get("part_index"),
                        "target_voice_part_id": normalized.get("target_voice_part_id"),
                        "target_voice_part": normalized.get("target_voice_part"),
                        "source_part_index": normalized.get("source_part_index"),
                        "source_voice_part_id": normalized.get("source_voice_part_id"),
                    },
                )
            if "visible" not in normalized:
                normalized["visible"] = not bool(normalized.get("hidden_default_lane"))
            if "structurally_valid" not in normalized:
                normalized["structurally_valid"] = not self._has_structural_p0(
                    normalized["issues"]
                )
            if "structural_p1_measures" not in normalized:
                normalized["structural_p1_measures"] = self._count_impacted_measures(
                    normalized["issues"], severity="P1", domain="STRUCTURAL"
                )
            if "other_p1_measures" not in normalized:
                normalized["other_p1_measures"] = self._count_impacted_measures(
                    normalized["issues"], severity="P1", domain="LYRIC"
                )
            if "p2_measures" not in normalized:
                normalized["p2_measures"] = self._count_impacted_measures(
                    normalized["issues"], severity="P2"
                )
            if "quality_class" not in normalized:
                normalized["quality_class"] = self._classify_candidate_quality(
                    structural_p1_measures=int(normalized["structural_p1_measures"]),
                    other_p1_measures=int(normalized["other_p1_measures"]),
                    p2_measures=int(normalized["p2_measures"]),
                )
            normalized_targets.append(normalized)
        return normalized_targets

    def _normalize_issue_for_candidate(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize issue keys for candidate ranking."""
        normalized = dict(entry)
        if "rule_severity" not in normalized and "severity" in normalized:
            normalized["rule_severity"] = normalized.get("severity")
        if "rule_domain" not in normalized and "domain" in normalized:
            normalized["rule_domain"] = normalized.get("domain")
        return normalized

    def _visible_target_results(self, targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return visible targets, or all targets if none are marked visible."""
        visible = [target for target in targets if bool(target.get("visible", True))]
        return visible or list(targets)

    def _aggregate_visible_target_issues(self, targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Flatten issues from visible targets only."""
        aggregated: List[Dict[str, Any]] = []
        for target in self._visible_target_results(targets):
            issues = target.get("issues")
            if isinstance(issues, list):
                aggregated.extend(
                    self._normalize_issue_for_candidate(
                        {
                            **issue,
                            "part_index": issue.get("part_index", target.get("part_index")),
                            "target_voice_part_id": issue.get(
                                "target_voice_part_id",
                                target.get("target_voice_part_id"),
                            )
                            or target.get("target_voice_part"),
                            "target_voice_part": issue.get(
                                "target_voice_part",
                                target.get("target_voice_part"),
                            )
                            or target.get("target_voice_part_id"),
                            "source_part_index": issue.get(
                                "source_part_index",
                                target.get("source_part_index"),
                            ),
                            "source_voice_part_id": issue.get(
                                "source_voice_part_id",
                                target.get("source_voice_part_id"),
                            ),
                        }
                    )
                    for issue in issues
                    if isinstance(issue, dict)
                )
        return aggregated

    def _targets_are_structurally_valid(
        self,
        targets: List[Dict[str, Any]],
        fallback_issues: List[Dict[str, Any]],
    ) -> bool:
        """Return True if all visible targets are free of structural P0 issues."""
        if not targets:
            return not self._has_structural_p0(fallback_issues)
        return all(
            not self._has_structural_p0(target.get("issues") or [])
            for target in self._visible_target_results(targets)
        )

    def _aggregate_target_impacted_measures(
        self,
        targets: List[Dict[str, Any]],
        *,
        severity: str,
        domain: Optional[str] = None,
    ) -> int:
        """Return union-count of impacted measures across visible targets."""
        impacted: set[int] = set()
        for target in self._visible_target_results(targets):
            issues = target.get("issues")
            if not isinstance(issues, list):
                continue
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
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

    def _has_structural_p0(self, issues: List[Dict[str, Any]]) -> bool:
        """Return True if any issue is P0 STRUCTURAL."""
        return any(
            str(issue.get("rule_severity") or "") == "P0"
            and str(issue.get("rule_domain") or "") == "STRUCTURAL"
            for issue in issues
        )

    def _count_impacted_measures(
        self,
        issues: List[Dict[str, Any]],
        *,
        severity: str,
        domain: Optional[str] = None,
    ) -> int:
        """Return union-count of impacted measures for matching issue bucket."""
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

    def _classify_candidate_quality(
        self,
        *,
        structural_p1_measures: int,
        other_p1_measures: int,
        p2_measures: int,
    ) -> int:
        """Return quality class 3/2/1 for a structurally valid candidate."""
        if structural_p1_measures > 0 or other_p1_measures > 0:
            return 1
        if p2_measures > 0:
            return 2
        return 3

    def _candidate_is_better(
        self,
        candidate: "WorkflowCandidate",
        incumbent: Optional["WorkflowCandidate"],
    ) -> bool:
        """Return True when candidate outranks incumbent."""
        if incumbent is None:
            return True
        if candidate.candidate_tuple != incumbent.candidate_tuple:
            return candidate.candidate_tuple < incumbent.candidate_tuple
        if candidate.outcome_preference != incumbent.outcome_preference:
            return candidate.outcome_preference < incumbent.outcome_preference
        return candidate.attempt_number < incumbent.attempt_number

    def _build_repair_context_summary(
        self,
        payload: Dict[str, Any],
        *,
        baseline_plan: Optional[Dict[str, Any]],
        attempt_number: int,
        max_attempts: int,
        latest_candidate: Optional["WorkflowCandidate"],
        best_candidate: Optional["WorkflowCandidate"],
        fixed_structural_issue_keys: set[str],
        fixed_other_issue_keys: set[str],
    ) -> Dict[str, Any]:
        """Build normalized repair context for the next preprocess repair turn."""
        target_results = self._extract_target_results(payload)
        if target_results:
            issues = self._aggregate_visible_target_issues(target_results)
        else:
            issues = self._extract_issue_entries(payload)
        repair_scopes = self._build_repair_scopes(payload, baseline_plan=baseline_plan)
        issue_keys = [key for key, _ in self._issue_keys_for_issues(issues)]
        return {
            "attempt_number": attempt_number,
            "max_attempts": max_attempts,
            "quality_class": latest_candidate.quality_class if latest_candidate is not None else None,
            "current_issue_keys": issue_keys,
            "fixed_structural_p1_issue_keys": sorted(fixed_structural_issue_keys),
            "fixed_other_p1_issue_keys": sorted(fixed_other_issue_keys),
            "repair_scopes": repair_scopes,
            "best_plan_quality_summary": (
                self._build_plan_quality_summary(best_candidate)
                if best_candidate is not None
                else None
            ),
        }

    def _build_latest_attempted_plan_summary(
        self,
        latest_candidate: Optional["WorkflowCandidate"],
        best_candidate: Optional["WorkflowCandidate"],
    ) -> Optional[Dict[str, Any]]:
        """Build compact summary for the latest attempted plan."""
        if latest_candidate is None:
            return None
        summary: Dict[str, Any] = {
            "outcome_stage": latest_candidate.outcome_stage,
            "main_failure_rules": [
                str(issue.get("rule") or issue.get("code") or "")
                for issue in latest_candidate.issues
            ],
            "structurally_valid": latest_candidate.structurally_valid,
        }
        if best_candidate is not None:
            summary["changed_sections_vs_best"] = latest_candidate.plan_delta_size
            summary["out_of_scope_changed_sections_vs_best"] = (
                latest_candidate.out_of_scope_changed_section_count
            )
            if latest_candidate.decision_reason:
                summary["not_promoted_reason"] = latest_candidate.decision_reason
            elif not latest_candidate.comparable:
                summary["not_promoted_reason"] = "non_comparable_candidate"
        return summary

    def _build_plan_quality_summary(
        self, candidate: Optional["WorkflowCandidate"]
    ) -> Optional[Dict[str, Any]]:
        """Build plan-quality summary for comparator/debug payloads."""
        if candidate is None:
            return None
        return {
            "structural_p1_union_affected_measure_count": candidate.structural_p1_measures,
            "other_p1_union_affected_measure_count": candidate.other_p1_measures,
            "p2_union_affected_measure_count": candidate.p2_measures,
            "out_of_scope_changed_section_count": candidate.out_of_scope_changed_section_count,
            "plan_delta_size": candidate.plan_delta_size,
            "candidate_tuple": list(candidate.candidate_tuple),
            "outcome_stage": candidate.outcome_stage,
        }

    def _issue_keys_for_issues(
        self, issues: List[Dict[str, Any]]
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Build normalized issue fingerprints for regression tracking."""
        keyed: List[Tuple[str, Dict[str, Any]]] = []
        for issue in issues:
            keyed.append((self._normalize_issue_key(issue), issue))
        return keyed

    def _normalize_issue_key(self, issue: Dict[str, Any]) -> str:
        """Return normalized scoped issue fingerprint."""
        spans = self._normalize_issue_spans(issue)
        payload = {
            "rule_code": str(issue.get("rule") or issue.get("code") or ""),
            "severity_bucket": str(issue.get("rule_severity") or issue.get("severity") or ""),
            "part_index": issue.get("part_index"),
            "target_voice_part_id": issue.get("target_voice_part_id")
            or issue.get("target_voice_part")
            or issue.get("voice_part_id"),
            "source_part_index": issue.get("source_part_index"),
            "source_voice_part_id": issue.get("source_voice_part_id"),
            "affected_spans": spans,
        }
        return json.dumps(payload, sort_keys=True)

    def _normalize_issue_spans(self, issue: Dict[str, Any]) -> List[Dict[str, int]]:
        """Normalize measure spans from issue metadata."""
        spans: List[Dict[str, int]] = []
        impacted_ranges = issue.get("impacted_ranges")
        if isinstance(impacted_ranges, list):
            for item in impacted_ranges:
                if not isinstance(item, dict):
                    continue
                start = item.get("start")
                end = item.get("end")
                if isinstance(start, int) and isinstance(end, int) and start <= end:
                    spans.append({"start": start, "end": end})
        if spans:
            return self._normalize_spans(spans)
        measures = issue.get("impacted_measures")
        if isinstance(measures, list):
            normalized_measures = sorted({int(m) for m in measures if isinstance(m, int)})
            return self._collapse_measures_to_spans(normalized_measures)
        return []

    def _normalize_spans(self, spans: List[Dict[str, int]]) -> List[Dict[str, int]]:
        """Sort and merge span dictionaries."""
        points: List[Tuple[int, int]] = []
        for span in spans:
            start = span.get("start")
            end = span.get("end")
            if isinstance(start, int) and isinstance(end, int) and start <= end:
                points.append((start, end))
        points.sort()
        merged: List[Dict[str, int]] = []
        for start, end in points:
            if not merged or start > merged[-1]["end"] + 1:
                merged.append({"start": start, "end": end})
            else:
                merged[-1]["end"] = max(merged[-1]["end"], end)
        return merged

    def _collapse_measures_to_spans(self, measures: List[int]) -> List[Dict[str, int]]:
        """Collapse sorted measures to inclusive spans."""
        if not measures:
            return []
        spans: List[Dict[str, int]] = []
        start = measures[0]
        end = measures[0]
        for measure in measures[1:]:
            if measure == end + 1:
                end = measure
                continue
            spans.append({"start": start, "end": end})
            start = end = measure
        spans.append({"start": start, "end": end})
        return spans

    def _build_repair_scopes(
        self,
        payload: Dict[str, Any],
        *,
        baseline_plan: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Build repair scopes from failing payload and current baseline plan."""
        scopes: List[Dict[str, Any]] = []
        target_results = self._extract_target_results(payload)
        if target_results:
            for target in self._visible_target_results(target_results):
                target_identity = self._repair_scope_target_identity(target, fallback_payload=payload)
                failing_spans = self._repair_scope_spans_from_payload(target) or self._repair_scope_spans_from_payload(payload)
                if not failing_spans:
                    continue
                scopes.append(
                    {
                        **target_identity,
                        "failing_spans": failing_spans,
                        "anchor_sections": self._find_anchor_sections(
                            baseline_plan,
                            target_identity,
                            failing_spans,
                        ),
                    }
                )
            if scopes:
                return scopes
        target_identity = self._repair_scope_target_identity(payload, fallback_payload=payload)
        failing_spans = self._repair_scope_spans_from_payload(payload)
        if not failing_spans:
            return []
        return [
            {
                **target_identity,
                "failing_spans": failing_spans,
                "anchor_sections": self._find_anchor_sections(
                    baseline_plan,
                    target_identity,
                    failing_spans,
                ),
            }
        ]

    def _repair_scope_target_identity(
        self,
        payload: Dict[str, Any],
        *,
        fallback_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Extract target identity for repair scope logic."""
        return {
            "part_index": payload.get("part_index", fallback_payload.get("part_index") if isinstance(fallback_payload, dict) else None),
            "target_voice_part_id": payload.get("target_voice_part_id")
            or payload.get("target_voice_part")
            or (fallback_payload.get("target_voice_part") if isinstance(fallback_payload, dict) else None),
        }

    def _repair_scope_spans_from_payload(self, payload: Dict[str, Any]) -> List[Dict[str, int]]:
        """Extract normalized failing spans from payload."""
        spans = payload.get("failing_ranges")
        if isinstance(spans, list):
            normalized = self._normalize_spans([item for item in spans if isinstance(item, dict)])
            if normalized:
                return normalized
        issues = payload.get("issues")
        if isinstance(issues, list):
            issue_spans: List[Dict[str, int]] = []
            for issue in issues:
                if isinstance(issue, dict):
                    issue_spans.extend(self._normalize_issue_spans(issue))
            if issue_spans:
                return self._normalize_spans(issue_spans)
        failed_rules = payload.get("failed_validation_rules")
        if isinstance(failed_rules, list):
            issue_spans = []
            for issue in failed_rules:
                if isinstance(issue, dict):
                    issue_spans.extend(self._normalize_issue_spans(issue))
            if issue_spans:
                return self._normalize_spans(issue_spans)
        return []

    def _find_anchor_sections(
        self,
        baseline_plan: Optional[Dict[str, Any]],
        target_identity: Dict[str, Any],
        failing_spans: List[Dict[str, int]],
    ) -> List[Dict[str, int]]:
        """Return all baseline sections on the same target that intersect failing spans."""
        if not isinstance(baseline_plan, dict):
            return []
        anchors: List[Dict[str, int]] = []
        for section in self._iter_plan_sections(baseline_plan):
            if section["part_index"] != target_identity.get("part_index"):
                continue
            if section["target_voice_part_id"] != target_identity.get("target_voice_part_id"):
                continue
            for failing_span in failing_spans:
                if self._spans_overlap(
                    section["start_measure"],
                    section["end_measure"],
                    int(failing_span["start"]),
                    int(failing_span["end"]),
                ):
                    anchors.append(
                        {"start": section["start_measure"], "end": section["end_measure"]}
                    )
                    break
        return self._normalize_spans(anchors)

    def _iter_plan_sections(self, plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Flatten plan targets/sections into diffable section entries."""
        results: List[Dict[str, Any]] = []
        raw_targets = plan.get("targets")
        if not isinstance(raw_targets, list):
            return results
        for target_entry in raw_targets:
            if not isinstance(target_entry, dict):
                continue
            target = target_entry.get("target")
            if not isinstance(target, dict):
                continue
            part_index = target.get("part_index")
            voice_part_id = target.get("voice_part_id")
            sections = target_entry.get("sections")
            if not isinstance(sections, list):
                continue
            for section in sections:
                if not isinstance(section, dict):
                    continue
                start = section.get("start_measure")
                end = section.get("end_measure")
                if not isinstance(start, int) or not isinstance(end, int):
                    continue
                results.append(
                    {
                        "part_index": part_index,
                        "target_voice_part_id": voice_part_id,
                        "start_measure": start,
                        "end_measure": end,
                        "identity": (part_index, str(voice_part_id or ""), start, end),
                        "semantics": self._normalize_section_semantics(section),
                    }
                )
        return results

    def _normalize_section_semantics(self, section: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize execution-relevant section fields for semantic diffing."""
        return {
            key: copy.deepcopy(value)
            for key, value in section.items()
            if key not in {"start_measure", "end_measure"}
        }

    def _compute_plan_change_metrics(
        self,
        *,
        best_plan: Dict[str, Any],
        candidate_plan: Dict[str, Any],
        repair_scopes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Compute semantic plan diff and out-of-scope counts against best plan."""
        best_sections = {entry["identity"]: entry for entry in self._iter_plan_sections(best_plan)}
        candidate_sections = {entry["identity"]: entry for entry in self._iter_plan_sections(candidate_plan)}
        all_keys = set(best_sections) | set(candidate_sections)
        changed_entries: List[Dict[str, Any]] = []
        for key in all_keys:
            best_entry = best_sections.get(key)
            candidate_entry = candidate_sections.get(key)
            if best_entry is None or candidate_entry is None:
                entry = best_entry or candidate_entry
                assert entry is not None
                changed_entries.append(entry)
                continue
            if best_entry["semantics"] != candidate_entry["semantics"]:
                changed_entries.append(candidate_entry)
        out_of_scope = 0
        changed_measures: set[int] = set()
        total_measures: set[int] = set()
        for entry in best_sections.values():
            total_measures.update(range(entry["start_measure"], entry["end_measure"] + 1))
        for entry in candidate_sections.values():
            total_measures.update(range(entry["start_measure"], entry["end_measure"] + 1))
        for entry in changed_entries:
            changed_measures.update(range(entry["start_measure"], entry["end_measure"] + 1))
            if not self._section_change_is_in_scope(entry, repair_scopes):
                out_of_scope += 1
        total_section_count = max(1, max(len(best_sections), len(candidate_sections)))
        total_measure_count = max(1, len(total_measures))
        return {
            "plan_delta_size": len(changed_entries),
            "out_of_scope_changed_section_count": out_of_scope,
            "section_change_ratio": round(len(changed_entries) / total_section_count, 4),
            "measure_change_ratio": round(len(changed_measures) / total_measure_count, 4),
        }

    def _section_change_is_in_scope(
        self,
        section_entry: Dict[str, Any],
        repair_scopes: List[Dict[str, Any]],
    ) -> bool:
        """Return True when section change falls within same-target failing span or anchor section."""
        if not repair_scopes:
            return True
        for scope in repair_scopes:
            if section_entry["part_index"] != scope.get("part_index"):
                continue
            if section_entry["target_voice_part_id"] != scope.get("target_voice_part_id"):
                continue
            for span in scope.get("failing_spans") or []:
                if self._spans_overlap(
                    section_entry["start_measure"],
                    section_entry["end_measure"],
                    int(span["start"]),
                    int(span["end"]),
                ):
                    return True
            for anchor in scope.get("anchor_sections") or []:
                if self._spans_overlap(
                    section_entry["start_measure"],
                    section_entry["end_measure"],
                    int(anchor["start"]),
                    int(anchor["end"]),
                ):
                    return True
        return False

    def _spans_overlap(self, start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
        """Return True when two inclusive spans overlap."""
        return start_a <= end_b and start_b <= end_a

    def _candidate_is_structural_regression(
        self,
        candidate: "WorkflowCandidate",
        fixed_structural_issue_keys: set[str],
    ) -> bool:
        """Return True when candidate reintroduces a previously fixed structural issue."""
        return bool(set(candidate.structural_issue_keys) & fixed_structural_issue_keys)

    def _candidate_is_full_rewrite(
        self, candidate: "WorkflowCandidate"
    ) -> bool:
        """Return True when candidate rewrites too much of the baseline plan."""
        return (
            candidate.out_of_scope_changed_section_count > MAX_OUT_OF_SCOPE_SECTIONS
            or candidate.section_change_ratio > MAX_SECTION_CHANGE_RATIO
            or candidate.measure_change_ratio > MAX_MEASURE_CHANGE_RATIO
        )

    def _build_candidate_response(
        self, candidate: Optional["WorkflowCandidate"]
    ) -> Optional[Dict[str, Any]]:
        """Convert the selected candidate into a user-facing response payload."""
        if candidate is None or not candidate.structurally_valid:
            return None
        response = {
            "type": "chat_text",
            "message": candidate.message,
            "details": self._build_candidate_details(candidate),
        }
        if candidate.review_required:
            response["review_required"] = True
        return response

    def _serialize_other_p1_measures(self, value: int) -> Dict[str, int]:
        """Return compatibility fields for the non-structural P1 bucket."""
        return {
            "lyric_p1_measures": value,
            "other_p1_measures": value,
        }

    def _detect_followup_prompt_internal_error(
        self, tool_result: "ToolExecutionResult"
    ) -> str:
        """Return structured internal reason for malformed follow-up payloads."""
        if not tool_result.review_required or not tool_result.followup_prompt:
            return ""
        try:
            parsed = json.loads(tool_result.followup_prompt)
        except json.JSONDecodeError:
            return "malformed_followup_prompt_json"
        if not isinstance(parsed, dict):
            return "non_object_followup_prompt"
        return ""

    async def _materialize_review_candidate_if_needed(
        self,
        session_id: str,
        candidate: Optional["WorkflowCandidate"],
    ) -> Optional["WorkflowCandidate"]:
        """Materialize and persist the selected review candidate once, on final selection."""
        if candidate is None or candidate.review_materialization is None:
            return candidate
        finalized = finalize_review_materialization(candidate.review_materialization)
        score = finalized.get("score")
        if not isinstance(score, dict):
            return candidate
        metadata = candidate.review_materialization.get("metadata")
        if isinstance(metadata, dict):
            final_metadata = finalized.setdefault("metadata", {})
            final_metadata.update(metadata)
        review_score = self._mark_review_pending(score, finalized)
        await self._activate_preprocessed_score(
            session_id,
            review_score,
            modified_musicxml_path=finalized.get("modified_musicxml_path"),
        )
        updated_payload = dict(candidate.result_payload)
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
            if key in finalized:
                updated_payload[key] = finalized[key]
        return replace(
            candidate,
            score=review_score,
            result_payload=updated_payload,
            review_materialization=None,
        )

    async def _activate_preprocessed_score(
        self,
        session_id: str,
        score: Dict[str, Any],
        *,
        modified_musicxml_path: Any,
    ) -> None:
        """Make a validated derived score the active artifact for downstream tools."""
        path_value = modified_musicxml_path or score.get("source_musicxml_path")
        if not isinstance(path_value, str) or not path_value.strip():
            await self._pass_preprocess_stop_point(session_id)
            await self._sessions.set_score(session_id, score)
            return

        path = Path(path_value)
        if not path.is_absolute():
            path = self._settings.project_root / path
        path = path.resolve()
        score["source_musicxml_path"] = str(path)

        summary: Optional[Dict[str, Any]] = None
        try:
            parser_path = path.relative_to(self._settings.project_root.resolve())
        except ValueError as exc:
            raise ValueError("Derived MusicXML path is outside the project root.") from exc
        parse_args: Dict[str, Any] = {"file_path": str(parser_path)}
        selected_verse = self._score_selected_verse_number(score)
        if selected_verse is not None:
            parse_args["verse_number"] = selected_verse
        try:
            parsed = await asyncio.to_thread(
                self._router.call_tool, "parse_score", parse_args
            )
            parsed_summary = parsed.get("score_summary") if isinstance(parsed, dict) else None
            if isinstance(parsed_summary, dict):
                session = await self._sessions.get_session(session_id, None)
                if isinstance(session.score_summary, dict):
                    parsed_summary = carry_resolved_instrument_programs(
                        session.score_summary, parsed_summary
                    )
                summary = settle_split_sources(
                    parsed_summary, score.get("voice_part_transforms") or {}
                )
        except Exception as exc:
            # The preprocess result is already validated. Keep it active even if
            # refreshing optional LLM context fails independently.
            self._logger.warning(
                "preprocess_score_summary_refresh_failed session=%s path=%s error=%s",
                session_id,
                path,
                exc,
            )

        await self._pass_preprocess_stop_point(session_id)
        await self._sessions.set_score(
            session_id, score, summary=summary if isinstance(summary, dict) else None
        )

    async def _final_attempt_response(
        self,
        session_id: str,
        user_id: str,
        working_score: Dict[str, Any],
        best_valid_candidate: Optional["WorkflowCandidate"],
        best_invalid_candidate: Optional["WorkflowCandidate"],
        *,
        user_email: Optional[str],
        current_credit_availability: Optional[Dict[str, int]],
        max_attempts: int,
        stop_reason: str,
    ) -> tuple[Optional["WorkflowCandidate"], Dict[str, Any], bool]:
        """Stop the preprocess attempts: the best candidate, else the best invalid one's error.

        Returns the (materialized) best candidate, the response, and whether the
        response shows a candidate.
        """
        best_valid_candidate = await self._materialize_review_candidate_if_needed(
            session_id, best_valid_candidate
        )
        candidate_response = await self._render_selected_candidate_response(
            session_id,
            user_id,
            working_score,
            best_valid_candidate,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            stop_reason=stop_reason,
        )
        if candidate_response is not None:
            return best_valid_candidate, candidate_response, True
        if best_invalid_candidate is not None:
            return best_valid_candidate, self._build_invalid_candidate_error(best_invalid_candidate) or {
                "type": "chat_error",
                "message": (
                    f"Unable to produce a clean single singing line after "
                    f"{max_attempts} attempts."
                ),
            }, False
        return best_valid_candidate, {
            "type": "chat_text",
            "message": (
                f"I couldn't finish preparing a clean singing line after {max_attempts} attempts. "
                "Please revise the request or part details."
            ),
        }, False

    async def _render_selected_candidate_response(
        self,
        session_id: str,
        user_id: str,
        current_score: Dict[str, Any],
        candidate: Optional["WorkflowCandidate"],
        *,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
        stop_reason: str,
    ) -> Optional[Dict[str, Any]]:
        """Render a selected reviewable candidate with one final LLM explanation step."""
        if candidate is None or not candidate.structurally_valid:
            return None
        candidate_response = self._build_candidate_response(candidate)
        if candidate_response is None:
            return None
        summary_payload = _without_result_score(candidate.result_payload)
        summary_payload["stop_reason"] = stop_reason
        summary_payload["quality_class"] = candidate.quality_class
        latest_snapshot = await self._sessions.get_snapshot(session_id, user_id)
        followup_response, followup_error = await self._decide_message_only_followup_with_llm(
            latest_snapshot,
            self._build_terminal_candidate_prompt(summary_payload),
            current_score,
            session_id=session_id,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            instructions=(
                "This is a terminal prepared-score review message. No tools will "
                "be executed from this response. Summarize what remains unresolved "
                "in singer-friendly language, explain why the workflow is stopping "
                "here, and ask the user to review the score or request revisions."
            ),
            compact_context=True,
        )
        if followup_error:
            return candidate_response
        if followup_response is None:
            return candidate_response
        candidate_response["message"] = self._format_followup_message_text(
            followup_response.final_message or candidate_response["message"]
        )
        candidate_response["review_required"] = True
        return candidate_response

    def _build_terminal_candidate_prompt(self, payload: Dict[str, Any]) -> str:
        """Build the final explanation prompt for the selected candidate."""
        serialized = json.dumps(payload, sort_keys=True)
        return (
            f"{serialized}\n\n"
            "Explain this selected prepared-score candidate to the user. "
            "Do not call any tools. "
            "Summarize what remains unresolved in singer-friendly language, why the workflow is stopping here, "
            "and ask the user to review the score or request revisions."
        )

    def _build_invalid_candidate_error(
        self, candidate: Optional["WorkflowCandidate"]
    ) -> Optional[Dict[str, Any]]:
        """Convert the selected best-invalid candidate into a structured error payload."""
        if candidate is None or candidate.structurally_valid:
            return None
        payload = candidate.action_required_payload if isinstance(candidate.action_required_payload, dict) else {}
        diagnostics: Dict[str, Any] = {
            "attempt_number": candidate.attempt_number,
            "quality_class": candidate.quality_class,
            "structural_p1_measures": candidate.structural_p1_measures,
            "p2_measures": candidate.p2_measures,
            "targets": candidate.target_results,
        }
        diagnostics.update(self._serialize_other_p1_measures(candidate.other_p1_measures))
        validation = payload.get("validation")
        if isinstance(validation, dict):
            diagnostics["validation"] = validation
        failing_ranges = payload.get("failing_ranges")
        if isinstance(failing_ranges, list):
            diagnostics["failing_ranges"] = failing_ranges
        return {
            "type": "chat_error",
            "message": (
                f"Unable to produce a clean single singing line after "
                f"{self._settings.preprocess_max_attempts} attempts."
            ),
            "details": {
                "best_invalid_candidate": diagnostics,
                "failed_validation_rules": candidate.issues,
            },
        }

    def _build_candidate_details(self, candidate: "WorkflowCandidate") -> Dict[str, Any]:
        """Return normalized details for a selected candidate."""
        payload = candidate.result_payload if isinstance(candidate.result_payload, dict) else {}
        details: Dict[str, Any] = {
            "attempt_number": candidate.attempt_number,
            "quality_class": candidate.quality_class,
            "structurally_valid": candidate.structurally_valid,
            "structural_p1_measures": candidate.structural_p1_measures,
            "p2_measures": candidate.p2_measures,
            "out_of_scope_changed_section_count": candidate.out_of_scope_changed_section_count,
            "plan_delta_size": candidate.plan_delta_size,
            "candidate_tuple": list(candidate.candidate_tuple),
            "outcome_stage": candidate.outcome_stage,
            "issues": candidate.issues,
            "targets": candidate.target_results,
        }
        details.update(self._serialize_other_p1_measures(candidate.other_p1_measures))
        warnings = payload.get("warnings")
        if isinstance(warnings, list):
            details["warnings"] = warnings
        validation = payload.get("validation")
        if isinstance(validation, dict):
            details["validation"] = validation
        failing_ranges = payload.get("failing_ranges")
        if isinstance(failing_ranges, list):
            details["failing_ranges"] = failing_ranges
        return details

    def _build_preprocess_attempt_summary(
        self,
        *,
        attempt_number: int,
        tool_calls: List[ToolCall],
        tool_result: "ToolExecutionResult",
        candidate: Optional["WorkflowCandidate"],
        replaced_best_valid: bool,
        replaced_best_invalid: bool,
        baseline_plan_source_for_next_repair: str,
        used_bootstrap_plan_baseline: bool,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a lightweight persisted summary for one preprocess attempt."""
        payload = tool_result.action_required_payload if isinstance(tool_result.action_required_payload, dict) else None
        issue_entries = candidate.issues if candidate is not None else self._extract_issue_entries(payload or {})
        internal_error_reason = self._detect_followup_prompt_internal_error(tool_result)
        summary = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "attempt_number": attempt_number,
            "tool_names": [call.name for call in tool_calls],
            "result_status": (
                str(payload.get("status") or "")
                if payload is not None
                else ("review_required" if tool_result.review_required else "completed")
            ),
            "result_action": str(payload.get("action") or "") if payload is not None else "",
            "candidate_present": candidate is not None,
            "comparable": candidate.comparable if candidate is not None else False,
            "outcome_stage": candidate.outcome_stage if candidate is not None else "",
            "decision_reason": candidate.decision_reason if candidate is not None else "",
            "internal_error_reason": internal_error_reason,
            "structurally_valid": candidate.structurally_valid if candidate is not None else False,
            "quality_class": candidate.quality_class if candidate is not None else None,
            "structural_p1_measures": candidate.structural_p1_measures if candidate is not None else 0,
            "p2_measures": candidate.p2_measures if candidate is not None else 0,
            "out_of_scope_changed_section_count": (
                candidate.out_of_scope_changed_section_count if candidate is not None else 0
            ),
            "plan_delta_size": candidate.plan_delta_size if candidate is not None else 0,
            "candidate_tuple": list(candidate.candidate_tuple) if candidate is not None else None,
            "replaced_best_valid": replaced_best_valid,
            "replaced_best_invalid": replaced_best_invalid,
            "baseline_plan_source_for_next_repair": baseline_plan_source_for_next_repair,
            "used_bootstrap_plan_baseline": used_bootstrap_plan_baseline,
            "issue_codes": [str(issue.get("rule") or issue.get("code") or "") for issue in issue_entries],
            "issue_severities": [str(issue.get("rule_severity") or "") for issue in issue_entries],
            "issue_domains": [str(issue.get("rule_domain") or "") for issue in issue_entries],
            **self._serialize_other_p1_measures(candidate.other_p1_measures if candidate is not None else 0),
        }
        if isinstance(diagnostics, dict):
            summary["diagnostic_run_id"] = diagnostics.get("run_id")
            summary["diagnostic_artifacts"] = copy.deepcopy(
                diagnostics.get("artifacts") or {}
            )
        return summary

    def _build_attempt_message_entry(
        self,
        *,
        attempt_number: int,
        final_message: str,
        thought_summary: str,
    ) -> Optional[Dict[str, Any]]:
        """Build a UI-facing preprocess attempt entry for the chat bubble."""
        message = str(final_message or "").strip()
        thought = str(thought_summary or "").strip()
        if not message and not thought:
            return None
        entry: Dict[str, Any] = {"attempt_number": attempt_number}
        if message:
            entry["message"] = message
        if thought:
            entry["thought_summary"] = thought
        return entry

    def _merge_repair_attempt_entry(
        self,
        attempt_messages: List[Dict[str, Any]],
        repair_entry: Dict[str, Any],
    ) -> None:
        """Append the repair plan's message under that attempt's early notice, if one exists."""
        for entry in attempt_messages:
            if entry.get("attempt_number") != repair_entry.get("attempt_number"):
                continue
            notice = str(entry.get("message") or "").strip()
            plan_message = str(repair_entry.get("message") or "").strip()
            if notice and plan_message:
                entry["message"] = f"{notice}\n\n{plan_message}"
            elif plan_message:
                entry["message"] = plan_message
            if repair_entry.get("thought_summary"):
                entry["thought_summary"] = repair_entry["thought_summary"]
            return
        attempt_messages.append(repair_entry)

    def _attach_attempt_diagnostics(
        self,
        attempt_messages: List[Dict[str, Any]],
        *,
        attempt_number: int,
        diagnostics: Dict[str, Any],
    ) -> None:
        """Attach attempt diagnostics to the matching UI and job-detail entry."""
        for entry in attempt_messages:
            if entry.get("attempt_number") == attempt_number:
                entry["diagnostics"] = copy.deepcopy(diagnostics)
                return
        attempt_messages.append(
            {
                "attempt_number": attempt_number,
                "diagnostics": copy.deepcopy(diagnostics),
            }
        )

    async def _persist_preprocess_attempt_artifacts(
        self,
        *,
        session_id: str,
        user_id: str,
        run_id: str,
        job_id: Optional[str],
        attempt_number: int,
        planner_thinking: str,
        submitted_plan: Optional[Dict[str, Any]],
        tool_result: Optional["ToolExecutionResult"],
    ) -> Dict[str, Any]:
        """Persist raw planner input and executor output for one preprocess attempt."""
        local_dir = (
            self._sessions.session_dir(session_id)
            / "preprocess"
            / run_id
            / f"attempt-{attempt_number:03d}"
        )
        local_dir.mkdir(parents=True, exist_ok=True)
        storage_prefix = _preprocess_attempt_storage_prefix(
            user_id, session_id, run_id, attempt_number
        )
        execution = (
            copy.deepcopy(tool_result.preprocess_execution)
            if tool_result is not None
            and isinstance(tool_result.preprocess_execution, dict)
            else {}
        )
        execution_plan = execution.pop("execution_plan", None)
        artifacts: Dict[str, Dict[str, Any]] = {}

        async def store_bytes(
            name: str, data: bytes, content_type: str
        ) -> Dict[str, Any]:
            path = local_dir / name
            path.write_bytes(data)
            record: Dict[str, Any] = {
                "local_path": _relative_project_path(path, self._settings.project_root),
                "storage_path": f"{storage_prefix}/{name}",
                "sha256": hashlib.sha256(data).hexdigest(),
                "byte_size": len(data),
                "storage_uploaded": False,
            }
            if self._settings.backend_use_storage:
                try:
                    await asyncio.to_thread(
                        upload_bytes,
                        self._settings.storage_bucket,
                        data,
                        record["storage_path"],
                        content_type,
                    )
                    record["storage_uploaded"] = True
                except Exception as exc:
                    record["storage_error"] = str(exc)
                    self._logger.warning(
                        "preprocess_attempt_artifact_upload_failed session=%s job=%s attempt=%s artifact=%s error=%s",
                        session_id,
                        job_id,
                        attempt_number,
                        name,
                        exc,
                    )
            return record

        thinking_bytes = str(planner_thinking or "").encode("utf-8")
        artifacts["planner_thinking"] = await store_bytes(
            "planner_thinking.md", thinking_bytes, "text/markdown"
        )
        submitted_plan_copy = (
            copy.deepcopy(submitted_plan) if isinstance(submitted_plan, dict) else None
        )
        artifacts["submitted_plan"] = await store_bytes(
            "submitted_plan.json",
            _json_artifact_bytes(submitted_plan_copy),
            "application/json",
        )
        artifacts["execution_plan"] = await store_bytes(
            "execution_plan.json",
            _json_artifact_bytes(execution_plan),
            "application/json",
        )

        derived_path_value = execution.get("modified_musicxml_path")
        if isinstance(derived_path_value, str) and derived_path_value.strip():
            derived_path = Path(derived_path_value)
            if not derived_path.is_absolute():
                derived_path = self._settings.project_root / derived_path
            try:
                derived_path = derived_path.resolve()
                derived_path.relative_to(self._settings.project_root.resolve())
                if derived_path.is_file():
                    artifacts["derived_musicxml"] = await store_bytes(
                        "derived_score.musicxml",
                        derived_path.read_bytes(),
                        "application/vnd.recordare.musicxml+xml",
                    )
                else:
                    artifacts["derived_musicxml"] = {
                        "source_path": str(derived_path),
                        "missing": True,
                    }
            except (OSError, ValueError) as exc:
                artifacts["derived_musicxml"] = {
                    "source_path": str(derived_path_value),
                    "error": str(exc),
                }

        result = {
            "status": execution.get("status"),
            "action": execution.get("action"),
            "transform_id": execution.get("transform_id"),
            "transform_hash": execution.get("transform_hash"),
            "modified_musicxml_path": execution.get("modified_musicxml_path"),
        }
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "job_id": job_id,
            "attempt_number": attempt_number,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "result": result,
            "artifacts": artifacts,
        }
        artifacts["attempt_manifest"] = await store_bytes(
            "attempt_manifest.json", _json_artifact_bytes(manifest), "application/json"
        )
        return {
            "attempt_number": attempt_number,
            "run_id": run_id,
            "planner_thinking": {
                "content": str(planner_thinking or ""),
                "note": "Model reasoning text; not an authoritative execution record.",
            },
            "submitted_plan": submitted_plan_copy,
            "execution_plan": execution_plan,
            "result": result,
            "artifacts": artifacts,
        }

    def _attach_attempt_messages(
        self,
        response: Dict[str, Any],
        attempt_messages: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Attach preprocess attempt display entries to response details."""
        if not attempt_messages:
            return response
        if isinstance(response, SynthesisChatResponse):
            next_response: Dict[str, Any] = SynthesisChatResponse(
                dict(response),
                response.synthesis_task,
            )
        else:
            next_response = dict(response)
        details = next_response.get("details")
        next_details: Dict[str, Any]
        if isinstance(details, dict):
            next_details = dict(details)
        else:
            next_details = {}
        next_details["attempt_messages"] = copy.deepcopy(attempt_messages)
        next_response["details"] = next_details
        return next_response

    def _should_start_preprocess_job(self, tool_calls: List[ToolCall]) -> bool:
        """Return True when the turn should switch to background preprocess progress."""
        if not tool_calls:
            return False
        tool_names = {call.name for call in tool_calls}
        return TOOL_PREPROCESS_VOICE_PARTS in tool_names and TOOL_SYNTHESIZE not in tool_names

    def _build_multiple_tool_calls_followup_prompt(self, tool_calls: List[ToolCall]) -> str:
        """Build internal tool-output payload for an invalid multi-tool response."""
        tool_names = [call.name for call in tool_calls]
        return json.dumps(
            {
                "error": {
                    "type": "multiple_tool_calls_not_allowed",
                    "message": (
                        "Only one tool call can be executed per assistant turn. "
                        "Respond to the user with no tool calls. Explain what needs "
                        "to happen next and ask them to choose or confirm the single "
                        "next action."
                    ),
                    "tool_count": len(tool_calls),
                    "tool_names": tool_names,
                }
            },
            sort_keys=True,
        )

    def _should_start_preprocess_workflow(self, tool_calls: List[ToolCall]) -> bool:
        """Return True when default role requested a preprocess-model handoff."""
        return any(call.name == TOOL_START_PREPROCESS_WORKFLOW for call in tool_calls)

    async def _song_block_reason(self, user_id: str, session_id: str) -> Optional[str]:
        """Why this Song takes no edits now: a Sing All (its own split children pass) or an open PDF import."""
        job = await asyncio.to_thread(active_job_for_song, user_id, session_id)
        if not job:
            return "pdf_import_open" if await asyncio.to_thread(pdf_import_open, session_id) else None
        context = _preprocess_job_context.get()
        own_child = context is not None and any(
            item.get("childJobId") == context[0] for item in job.get("items") or [])
        return None if own_child else "sing_all_already_running"

    async def _preprocess_handoff_refusal(
        self, user_id: str, session_id: str,
    ) -> Optional[Dict[str, str]]:
        """Guard workflow handoffs before they bypass the generic tool executor."""
        if self._settings.session_store != "firestore":
            return None
        reason = await self._song_block_reason(user_id, session_id)
        return {"status": "action_required", "reason": reason} if reason else None

    def _build_preprocess_workflow_planning_context(
        self,
        tool_calls: List[ToolCall],
        *,
        user_message: str,
    ) -> Dict[str, Any]:
        """Convert default-role handoff arguments into preprocess planning context."""
        request: Dict[str, Any] = {}
        for call in tool_calls:
            if call.name != TOOL_START_PREPROCESS_WORKFLOW:
                continue
            raw_request = call.arguments.get("request")
            if isinstance(raw_request, dict):
                request = copy.deepcopy(raw_request)
            else:
                request = copy.deepcopy(call.arguments)
            break

        target_keys = ("part_id", "voice_id", "voice_part_id", "verse_number")
        synthesis_keys = (
            "voicebank",
            "chimera",
            "language",
            "voice_color",
            "articulation",
            "airiness",
            "intensity",
            "clarity",
            "gender",
            "solfege_pronunciation_patch",
            "require_solfege_lyrics",
            "allow_lyric_propagation",
        )
        target = {key: request.get(key) for key in target_keys if request.get(key) is not None}
        future_synthesis = {
            key: request.get(key) for key in synthesis_keys if request.get(key) is not None
        }
        return {
            "phase": "initial_preprocess_planning",
            "handoff_tool": TOOL_START_PREPROCESS_WORKFLOW,
            "reason": request.get("reason"),
            "target": target,
            "future_synthesis_request": future_synthesis,
            "other_instruction": request.get("other_instruction"),
            "user_request": user_message,
            "request": request,
            "instructions": [
                "The default LLM already selected the line-preparation workflow for this render request.",
                "The request object states target and synthesis intent only; it is not an executable line-preparation plan.",
                "Generate exactly one preprocess_voice_parts tool call.",
                "Do not call synthesize in this planning turn.",
                "Use split_coverage=selective only for an explicit user request for a particular lane, chord rank, or note subset. Otherwise, for each requested staff scope, use complete coverage and create visible derived lanes for every simultaneous note and every real source voice: at least that scope's maximum simultaneous note count, and at most that count or, if larger, the sum of each real source voice's own maximum simultaneous note count.",
                "Interpret other_instruction only as part-splitting/source-selection guidance for constructing a valid preprocess_voice_parts.request.plan.",
                "Allowed other_instruction examples: take the lower note in each chord; use a named part/staff/voice as the melody or lyric source; use one source for some measures and another source for other measures; select a verse lyric line.",
                "Disallowed other_instruction examples: transpose down an octave; change key; change tempo or rhythm; rewrite lyrics; change musical style; tune, mix, or process audio.",
                "Use other_instruction only when it can be represented by the current preprocess_voice_parts plan schema; do not invent extra plan behavior.",
            ],
        }

    def _selection_requested(
        self,
        part_id: Optional[str],
        part_index: Optional[int],
        verse_number: Optional[object],
    ) -> bool:
        """Return True if any selection parameters were provided."""
        return part_id is not None or part_index is not None or verse_number is not None

    def _available_verses(
        self, score_summary: Optional[Dict[str, Any]]
    ) -> List[str]:
        """Return normalized available verses from score summary."""
        if not isinstance(score_summary, dict):
            return []
        raw = score_summary.get("available_verses")
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for entry in raw:
            text = self._normalize_verse_number(entry)
            if text and text not in out:
                out.append(text)
        return out

    def _extract_call_requested_verse(self, call: ToolCall) -> Optional[str]:
        """Extract explicit requested verse from a tool call when provided."""
        if call.name in {TOOL_PREPARE_SYNTHESIS_QUOTE, TOOL_SYNTHESIZE}:
            direct = self._normalize_verse_number(call.arguments.get("verse_number"))
            if direct:
                return direct
            lyric_selection = call.arguments.get("lyric_selection")
            if isinstance(lyric_selection, dict):
                return self._normalize_verse_number(lyric_selection.get("number"))
            return None
        if call.name == TOOL_REPARSE:
            return self._normalize_verse_number(call.arguments.get("verse_number"))
        if call.name in {TOOL_PREPROCESS_VOICE_PARTS, TOOL_START_PREPROCESS_WORKFLOW}:
            direct = self._normalize_verse_number(call.arguments.get("verse_number"))
            if direct:
                return direct
            request = call.arguments.get("request")
            if isinstance(request, dict):
                request_verse = self._normalize_verse_number(request.get("verse_number"))
                if request_verse:
                    return request_verse
                plan = request.get("plan")
                if isinstance(plan, dict):
                    plan_verse = self._normalize_verse_number(plan.get("verse_number"))
                    if plan_verse:
                        return plan_verse
                    targets = plan.get("targets")
                    if isinstance(targets, list):
                        for entry in targets:
                            if not isinstance(entry, dict):
                                continue
                            target_verse = self._normalize_verse_number(entry.get("verse_number"))
                            if target_verse:
                                return target_verse
        return None

    def _tool_calls_require_verse_selection(
        self,
        tool_calls: List[ToolCall],
        *,
        score: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
        explicit_verse_number: Optional[str],
    ) -> bool:
        """Return True when verse-sensitive tool calls must be blocked for verse choice."""
        available_verses = self._available_verses(score_summary)
        if len(available_verses) <= 1:
            return False
        selected_verse_number = self._score_selected_verse_number(score)
        for call in tool_calls:
            if call.name not in {
                TOOL_REPARSE,
                TOOL_PREPROCESS_VOICE_PARTS,
                TOOL_START_PREPROCESS_WORKFLOW,
                TOOL_PREPARE_SYNTHESIS_QUOTE,
                TOOL_SYNTHESIZE,
            }:
                continue
            requested_verse_number = self._extract_call_requested_verse(call)
            if requested_verse_number:
                return False
            if (
                explicit_verse_number
                and selected_verse_number
                and explicit_verse_number == selected_verse_number
            ):
                return False
            return True
        return False

    async def _verse_selection_followup_message(
        self,
        snapshot: Dict[str, Any],
        score: Dict[str, Any],
        action_required: Dict[str, Any],
        *,
        default_message: str,
        session_id: str,
        user_id: str,
        user_email: str,
        current_credit_availability: Optional[Dict[str, int]],
        selected_voicebank_id: Optional[str],
        selected_language: Optional[str],
        expand_repeats: bool,
    ) -> str:
        """Have the chat model ask for a verse after the verse gate blocks tools."""
        followup, error = await self._decide_message_only_followup_with_llm(
            snapshot,
            json.dumps(action_required, sort_keys=True),
            score,
            session_id=session_id,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            selected_voicebank_id=selected_voicebank_id,
            selected_language=selected_language,
            expand_repeats=expand_repeats,
            instructions=(
                "No tool ran: this score has several verses and none was chosen. "
                "Ask the user which verse to sing, naming the available verses. "
                "Return no tool calls."
            ),
        )
        if followup is not None and followup.final_message:
            return self._format_followup_message_text(followup.final_message)
        return error or default_message

    def _build_verse_selection_required_action(
        self,
        *,
        score: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
        tool_attempted: str,
        explicit_verse_number: Optional[str],
    ) -> Dict[str, Any]:
        """Build action_required payload when explicit verse selection is required."""
        available_verses = self._available_verses(score_summary)
        selected_verse_number = self._score_selected_verse_number(score)
        return {
            "status": "action_required",
            "action": "verse_selection_required",
            "code": "verse_selection_required",
            "reason": "multi_verse_selection_required_before_render",
            "message": "Select a verse before reparsing, preparing the part, or synthesis.",
            "available_verses": available_verses,
            "selected_verse_number": selected_verse_number,
            "failed_validation_rules": [
                "verse_selection.required_for_multi_verse_render"
            ],
            "diagnostics": {
                "tool_attempted": tool_attempted,
                "requested_verse_number": None,
                "selected_verse_number": selected_verse_number,
                "available_verses_count": len(available_verses),
                "explicit_verse_number": explicit_verse_number,
            },
        }

    def _selection_matches_current(
        self,
        score: Dict[str, Any],
        part_id: Optional[str],
        part_index: Optional[int],
        verse_number: Optional[object],
    ) -> bool:
        """Return True if the current score already matches the selection."""
        requested_verse = self._normalize_verse_number(verse_number)
        if requested_verse is not None:
            selected_verse = self._score_selected_verse_number(score)
            if selected_verse != requested_verse:
                return False
        parts = score.get("parts") or []
        if part_id is not None:
            if not parts:
                return False
            if len(parts) == 1:
                return parts[0].get("part_id") == part_id
            return any(part.get("part_id") == part_id for part in parts)
        if part_index is not None:
            return 0 <= part_index < len(parts)
        return True

    def _normalize_verse_number(self, raw_value: Optional[object]) -> Optional[str]:
        """Normalize optional verse selection to a non-empty string."""
        if raw_value is None:
            return None
        text = str(raw_value).strip()
        return text or None

    def _score_selected_verse_number(self, score: Dict[str, Any]) -> Optional[str]:
        """Return selected verse stored on score payload, if present."""
        selected = score.get("selected_verse_number")
        return self._normalize_verse_number(selected)

    @staticmethod
    def _is_complete_lyric_selection(value: Any) -> bool:
        """Require the exact lyric-line triplet returned by the score parser."""
        return (
            isinstance(value, dict)
            and all(isinstance(value.get(key), str) for key in ("id", "number", "name"))
        )

    def _build_lyric_selection_required_action(
        self,
        score: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
        synth_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Return exact parser-provided lyric choices in the normal follow-up shape."""
        part_index = self._resolve_synthesize_part_index(
            score,
            score_summary=score_summary,
            part_id=synth_args.get("part_id"),
            part_index=synth_args.get("part_index"),
        )
        parts = score_summary.get("parts") if isinstance(score_summary, dict) else []
        part_resolved = isinstance(parts, list) and 0 <= part_index < len(parts)
        part_summary = parts[part_index] if part_resolved else {}
        available = (
            part_summary.get("lyric_selections", [])
            if isinstance(part_summary, dict)
            else []
        )
        action: Dict[str, Any] = {
            "status": "action_required",
            "action": "lyric_selection_required",
            "code": "lyric_selection_required",
            "reason": "exact_lyric_selection_required_before_render",
            "part_index": part_index,
            "available_lyric_selections": available,
        }
        if available:
            return action
        # With no selection to choose from, demanding an exact one cannot be
        # satisfied, and repeating the request would loop. Name the recovery
        # instead, in the same shape the insufficient-credit blocker uses.
        if not part_resolved:
            action["reason"] = "requested_part_not_found"
            action["allowed_next_actions"] = ["choose_another_part"]
            return action
        action["reason"] = "part_has_no_lyrics"
        action["part_id"] = str(part_summary.get("part_id") or "").strip() or None
        action["part_name"] = str(part_summary.get("part_name") or "").strip() or None
        action["allowed_next_actions"] = [
            "add_solfege_lyric_verse",
            "choose_another_part",
        ]
        return action

    @staticmethod
    def _lyric_selection_belongs_to_part(
        score_summary: Optional[Dict[str, Any]],
        part_index: int,
        selection: Dict[str, str],
    ) -> bool:
        parts = score_summary.get("parts") if isinstance(score_summary, dict) else []
        if not isinstance(parts, list) or not (0 <= part_index < len(parts)):
            return False
        part = parts[part_index]
        return isinstance(part, dict) and any(
            isinstance(candidate, dict)
            and all(candidate.get(key) == selection.get(key) for key in ("id", "number", "name"))
            for candidate in part.get("lyric_selections", [])
        )

    def _is_reparse_noop(
        self,
        score: Dict[str, Any],
        *,
        part_id: Optional[str],
        part_index: Optional[int],
        verse_number: Optional[object],
    ) -> bool:
        """Return True when reparse request would not change current score context."""
        if part_id is not None or part_index is not None:
            return False
        requested_verse = self._normalize_verse_number(verse_number)
        selected_verse = self._score_selected_verse_number(score)
        if requested_verse is None or selected_verse is None:
            return False
        return requested_verse == selected_verse

    def _score_has_preprocessed_context(self, score: Dict[str, Any]) -> bool:
        """Return True when score already contains preprocess-derived context."""
        if self._score_has_review_pending(score):
            return True
        transforms = score.get("voice_part_transforms")
        if isinstance(transforms, dict) and bool(transforms):
            return True
        parts = score.get("parts")
        summary = score.get("score_summary")
        summary_parts = summary.get("parts") if isinstance(summary, dict) else None
        if isinstance(parts, list) and isinstance(summary_parts, list):
            return len(parts) > len(summary_parts)
        return False

    def _build_verse_change_requires_repreprocess_action(
        self,
        *,
        score: Dict[str, Any],
        requested_verse_number: str,
        selected_verse_number: Optional[str],
        part_index: int,
        reparse_applied: bool,
        reparsed_selected_verse_number: Optional[str],
    ) -> Dict[str, Any]:
        """Build action_required payload when verse changed after preprocess."""
        diagnostics = {
            "requested_verse_number": requested_verse_number,
            "selected_verse_number": selected_verse_number,
            "preprocessed_score_detected": self._score_has_preprocessed_context(score),
            "review_pending": self._score_has_review_pending(score),
            "reparse_applied": bool(reparse_applied),
            "reparsed_selected_verse_number": reparsed_selected_verse_number,
            "preprocessed_for_score_fingerprint": (
                score.get(REVIEW_PENDING_KEY, {}).get("preprocessed_for_score_fingerprint")
                if isinstance(score.get(REVIEW_PENDING_KEY), dict)
                else None
            ),
        }
        return build_preprocessing_required_action(
            part_index=part_index,
            reason="verse_change_requires_repreprocess",
            failed_validation_rules=[
                "verse_lock.requested_verse_differs_from_selected_verse",
                "workflow_restart.reparse_and_repreprocess_required",
            ],
            diagnostics=diagnostics,
            message=(
                "The requested verse differs from the currently loaded score verse. "
                "Call reparse with the requested verse first. If the target requires derived "
                "voice-part preparation, split/prepare the selected line before synthesis."
            ),
        )

    async def _reparse_score(
        self,
        session_id: str,
        *,
        part_id: Optional[str],
        part_index: Optional[int],
        verse_number: Optional[object],
        lyric_selection: Optional[Dict[str, str]] = None,
        user_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Re-parse the current MusicXML file with new selection filters."""
        previous = await self._sessions.get_snapshot(session_id, user_id)
        file_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
        parse_args: Dict[str, Any] = {
            "file_path": self._mcp_musicxml_path(file_path),
            # Parsed session state always keeps canonical notation at the top
            # level and includes the separately precomputed played-order score.
            "expand_repeats": False,
        }
        if part_id is not None:
            parse_args["part_id"] = part_id
        elif part_index is not None:
            parse_args["part_index"] = part_index
        if verse_number is not None:
            parse_args["verse_number"] = verse_number
        if lyric_selection is not None:
            parse_args["lyric_selection"] = lyric_selection
        result = await asyncio.to_thread(self._router.call_tool, "parse_score", parse_args)
        if not isinstance(result, dict):
            return None
        prior_score = (previous.get("current_score") or {}).get("score")
        if isinstance(prior_score, dict):
            self._carry_preprocess_active_metadata(prior_score, result)
        score_summary = result.get("score_summary") if isinstance(result, dict) else None
        score = dict(result)
        score.pop("score_summary", None)
        if isinstance(score_summary, dict):
            prior_summary = previous.get("score_summary")
            if isinstance(prior_summary, dict):
                score_summary = carry_resolved_instrument_programs(
                    prior_summary, score_summary)
            score_summary = await self._carry_published_performance_midi(
                session_id,
                previous,
                score_summary,
                user_id=user_id,
                musicxml_path=file_path,
            )
        await self._sessions.set_score(
            session_id, score, summary=score_summary if isinstance(score_summary, dict) else None,
            baseline=True,
        )
        await self._sessions.mark_score_context_updated(session_id)
        return score

    async def _carry_published_performance_midi(
        self,
        session_id: str,
        previous: Dict[str, Any],
        score_summary: Dict[str, Any],
        *,
        user_id: Optional[str],
        musicxml_path: Path,
    ) -> Dict[str, Any]:
        """Keep published MIDI metadata across a reparse that leaves it valid.

        A reparse re-reads the same MusicXML with new selection filters, so the
        freshly parsed summary lacks performance_midi although the published
        MIDI still matches. Dropping it would tell the UI there is no MIDI.
        """
        previous_summary = previous.get("score_summary")
        performance_midi = (
            previous_summary.get("performance_midi")
            if isinstance(previous_summary, dict)
            else None
        )
        files = previous.get("files")
        published = (
            files.get(INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY)
            if isinstance(files, dict)
            else None
        )
        if not isinstance(performance_midi, dict) or not published:
            return score_summary
        if not await published_midi_matches(
            self.instrumental_midi_signature,
            published,
            session_id,
            user_id=user_id,
            score_id=previous.get("score_id"),
            score_summary=score_summary,
            musicxml_path=musicxml_path,
        ):
            return score_summary
        return {**score_summary, "performance_midi": performance_midi}

    def _resolve_preprocess_planning_score(
        self,
        snapshot: Dict[str, Any],
        current_score: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Return active-score context with generated solfege verses excluded."""
        verse_number = self._preprocess_source_verse_number(snapshot, current_score)
        if verse_number is None:
            return current_score
        try:
            reparsed = self._reparse_active_musicxml_for_preprocess(
                snapshot,
                current_score,
                verse_number=verse_number,
            )
        except Exception as exc:
            self._logger.warning(
                "preprocess_planning_reparse_failed selected_verse=%s error=%s",
                verse_number,
                exc,
            )
            return current_score
        return reparsed if isinstance(reparsed, dict) else current_score

    def _preprocess_source_verse_number(
        self,
        snapshot: Dict[str, Any],
        current_score: Dict[str, Any],
    ) -> Optional[str]:
        """Choose a non-generated lyric verse for preprocess source analysis."""
        if not self._score_contains_generated_solfege_lyrics(current_score):
            return None
        selected = self._score_selected_verse_number(current_score)
        score_summary = snapshot.get("score_summary")
        if not isinstance(score_summary, dict):
            score_summary = current_score.get("score_summary")
        available_verses = self._available_verses(
            score_summary if isinstance(score_summary, dict) else None
        )
        for verse in available_verses:
            if verse != selected:
                return verse
        return None

    def _score_contains_generated_solfege_lyrics(self, score: Dict[str, Any]) -> bool:
        for part in score.get("parts") or []:
            if not isinstance(part, dict):
                continue
            for note in visible_notes(part.get("notes")):
                if not isinstance(note, dict):
                    continue
                if str(note.get("lyric_name") or "").strip() == GENERATED_LYRIC_NAME:
                    return True
        return False

    def _part_selected_verse_is_generated_solfege(
        self,
        score: Dict[str, Any],
        *,
        part_index: int,
    ) -> bool:
        """Return True when the selected synth target uses generated solfege lyrics."""
        parts = score.get("parts")
        if not isinstance(parts, list) or part_index < 0 or part_index >= len(parts):
            return False
        part = parts[part_index]
        if not isinstance(part, dict):
            return False
        for note in visible_notes(part.get("notes")):
            if not isinstance(note, dict):
                continue
            if str(note.get("lyric_name") or "").strip() == GENERATED_LYRIC_NAME:
                return True
        return False

    def _auto_enable_generated_solfege_pronunciation(
        self,
        synth_args: Dict[str, Any],
        *,
        current_score: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Force solfege pronunciation when rendering a SightSinger-generated verse."""
        part_index = self._resolve_synthesize_part_index(
            current_score,
            part_id=synth_args.get("part_id"),
            part_index=synth_args.get("part_index"),
        )
        if not self._part_selected_verse_is_generated_solfege(
            current_score,
            part_index=part_index,
        ):
            return synth_args
        updated = dict(synth_args)
        if updated.get("solfege_pronunciation_patch") is not True:
            self._logger.info(
                "solfege_pronunciation_auto_enabled part_index=%s selected_verse=%s",
                part_index,
                self._score_selected_verse_number(current_score),
            )
        updated["solfege_pronunciation_patch"] = True
        return updated

    def _reparse_active_musicxml_for_preprocess(
        self,
        snapshot: Dict[str, Any],
        current_score: Dict[str, Any],
        *,
        verse_number: str,
    ) -> Dict[str, Any]:
        """Parse the active MusicXML artifact on the lyric verse preprocess should use."""
        files = snapshot.get("files") if isinstance(snapshot.get("files"), dict) else {}
        path_value = files.get("musicxml_path") or current_score.get("source_musicxml_path")
        if not isinstance(path_value, str) or not path_value.strip():
            return current_score
        path = Path(path_value)
        if not path.is_absolute():
            path = self._settings.project_root / path
        path = path.resolve()
        try:
            parser_path = path.relative_to(self._settings.project_root.resolve())
            file_path = str(parser_path)
        except ValueError:
            file_path = str(path)
        reparsed = self._router.call_tool(
            "parse_score",
            {"file_path": file_path, "verse_number": verse_number},
        )
        if not isinstance(reparsed, dict):
            return current_score
        self._carry_preprocess_active_metadata(current_score, reparsed)
        return reparsed

    def _carry_preprocess_active_metadata(
        self,
        current_score: Dict[str, Any],
        reparsed_score: Dict[str, Any],
    ) -> None:
        """Keep derived-part identity metadata after reparsing the active MusicXML."""
        for key in ("voice_part_transforms", REVIEW_PENDING_KEY):
            value = current_score.get(key)
            if isinstance(value, dict) and value:
                reparsed_score[key] = copy.deepcopy(value)
        summary = reparsed_score.get("score_summary")
        if isinstance(summary, dict):
            reparsed_score["score_summary"] = settle_split_sources(
                summary, reparsed_score.get("voice_part_transforms") or {}
            )

    async def _resolve_preprocess_score(
        self,
        session_id: str,
        *,
        user_id: Optional[str],
    ) -> Dict[str, Any]:
        """Return the score baseline to use for preprocess execution."""
        active_musicxml_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        current_score = snapshot.get("current_score")
        if isinstance(current_score, dict) and isinstance(current_score.get("score"), dict):
            # The derived lanes are written into a copy of this file. The score's
            # recorded source path may be on another instance's disk (the upload,
            # or a worker's earlier derived file); the active file holds the same
            # MusicXML and is restored from storage when it is not local.
            score = dict(current_score["score"])
            score["source_musicxml_path"] = str(active_musicxml_path)
            preprocess_score = await asyncio.to_thread(
                self._resolve_preprocess_planning_score,
                snapshot,
                score,
            )
            self._logger.info(
                "preprocess_baseline_ready session=%s source_musicxml_path=%s selected_verse=%s",
                session_id,
                preprocess_score.get("source_musicxml_path"),
                preprocess_score.get("selected_verse_number"),
            )
            return preprocess_score
        raise ValueError(MISSING_ORIGINAL_SCORE_MESSAGE)

    async def _resolve_voicebank(self) -> str:
        """Resolve a default voicebank ID, using cached data when possible."""
        if self._settings.default_voicebank:
            return self._settings.default_voicebank
        if self._cached_voicebank:
            return self._cached_voicebank
        self._logger.info("mcp_call tool=list_voicebanks")
        voicebanks = await asyncio.to_thread(self._router.call_tool, "list_voicebanks", {})
        if not voicebanks:
            raise RuntimeError("No voicebanks available.")
        self._cached_voicebank = voicebanks[0]["id"]
        return self._cached_voicebank

    def _should_include_score(self, message: str) -> bool:
        """Return True if the user asked to see score data."""
        lowered = message.lower()
        return any(keyword in lowered for keyword in ("score", "json", "notes"))

    def _message_requests_render(self, message: str) -> bool:
        """Return True when a chat message appears to request sung/audio output."""
        lowered = message.lower()
        return any(
            keyword in lowered
            for keyword in (
                "sing",
                "synthesize",
                "synthesise",
                "render",
                "generate audio",
                "make audio",
                "create audio",
                "record",
                "perform",
                "voice this",
            )
        )

    def _resolve_selection_part_index(
        self,
        score: Dict[str, Any],
        selection: Optional[Dict[str, Any]],
    ) -> Optional[int]:
        """Resolve a structured UI part selection to a score part index."""
        if not isinstance(selection, dict):
            return None
        parts = score.get("parts")
        if not isinstance(parts, list):
            return None
        raw_part_index = selection.get("part_index")
        if isinstance(raw_part_index, int) and 0 <= raw_part_index < len(parts):
            return raw_part_index
        raw_part_id = selection.get("part_id")
        if raw_part_id is None:
            return None
        part_id = str(raw_part_id).strip()
        if not part_id:
            return None
        for idx, part in enumerate(parts):
            if isinstance(part, dict) and str(part.get("part_id") or "") == part_id:
                return idx
        return None

    def _build_deterministic_preprocess_context(
        self,
        score: Dict[str, Any],
        *,
        message: str,
        selection: Optional[Dict[str, Any]],
        score_summary: Optional[Dict[str, Any]],
        explicit_verse_number: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Return planning context when static analysis can force preprocessing."""
        if not self._message_requests_render(message):
            return None
        if len(self._available_verses(score_summary)) > 1 and not explicit_verse_number:
            return None
        part_index = self._resolve_selection_part_index(score, selection)
        if part_index is None:
            return None
        precheck = synthesize_preflight_action_required(score, part_index=part_index)
        if not isinstance(precheck, dict):
            return None
        diagnostics = precheck.get("diagnostics")
        if not isinstance(diagnostics, dict) or not diagnostics.get("preprocess_required"):
            return None
        parts = score.get("parts") if isinstance(score.get("parts"), list) else []
        part = parts[part_index] if part_index < len(parts) and isinstance(parts[part_index], dict) else {}
        return {
            "phase": "initial_preprocess_planning",
            "message_intent": "PREPROCESS_REQUIRED_STARTING",
            "reason": precheck.get("reason"),
            "failed_validation_rules": precheck.get("failed_validation_rules"),
            "target": {
                "part_index": part_index,
                "part_id": part.get("part_id"),
                "part_name": part.get("part_name"),
            },
            "diagnostics": diagnostics,
            "user_request": message,
            "instructions": [
                "Backend static analysis already determined line preparation is required.",
                "Generate exactly one preprocess_voice_parts tool call.",
                "Do not call synthesize in this planning turn.",
                "Do not reconsider whether direct synthesis is possible.",
            ],
        }

    async def _render_preprocess_start_message(
        self,
        snapshot: Dict[str, Any],
        score: Dict[str, Any],
        planning_context: Dict[str, Any],
        *,
        selected_voicebank_id: Optional[str],
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
    ) -> tuple[str, Optional[str]]:
        """Ask the default LLM role for natural copy before line preparation starts."""
        payload = {
            "message_intent": "PREPROCESS_REQUIRED_STARTING",
            "reason": planning_context.get("reason"),
            "target": planning_context.get("target"),
            "diagnostics": planning_context.get("diagnostics"),
            "instructions": [
                "Tell the user that this selected part needs splitting before singing.",
                "Say that you are splitting/preparing the selected part now.",
                "Do not use the words preprocess or preprocessing in the user-facing message.",
                "Do not ask for confirmation yet.",
                "Do not claim the derived score or audio is ready.",
                "Return no tool calls.",
            ],
        }
        response, error = await self._decide_message_only_followup_with_llm(
            snapshot,
            json.dumps(payload, sort_keys=True),
            score,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            selected_voicebank_id=selected_voicebank_id,
            instructions=(
                "This is a message-only line-preparation start notice. No tools "
                "will be executed from this response. Tell the user the selected "
                "part needs splitting before singing and that you are preparing "
                "that selected part now. Do not use the words preprocess or "
                "preprocessing. Do not claim the derived score or audio is ready."
            ),
        )
        if error:
            return "", error
        if response is None:
            return "", None
        return self._format_followup_message_text(response.final_message), None

    async def explain_pdf_import(
        self, session_id: str, user_id: str, payload: Dict[str, Any], change: Any = None
    ) -> Optional[str]:
        """The chat model's message about how a PDF repair ended, or None when it gave none.

        `change` is the one that will put the finished score into the Song.
        """
        view = (change,) if change else ()
        snapshot = await self._sessions.get_snapshot(session_id, user_id, *view)
        score = (snapshot.get("current_score") or {}).get("score")
        if payload.get("type") != "pdf_import_result":
            # Until a repair finishes, a score the song still holds is the one being replaced.
            snapshot = {**snapshot, "current_score": None, "score_summary": None, "last_preprocess_plan": None}
            score = None
        response, error = await self._decide_message_only_followup_with_llm(
            snapshot,
            json.dumps(payload, sort_keys=True, ensure_ascii=False),
            score,
            user_id=user_id,
            instructions=PDF_IMPORT_ENDED_INSTRUCTIONS,
        )
        if error or response is None or not response.final_message:
            return None
        return self._format_followup_message_text(response.final_message)

    async def _render_repair_start_message(
        self,
        snapshot: Dict[str, Any],
        score: Dict[str, Any],
        repair_envelope: Dict[str, Any],
        *,
        attempt_number: int,
        max_attempts: int,
        selected_voicebank_id: Optional[str],
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
    ) -> str:
        """Ask the default LLM role for a short notice as a line-preparation repair starts.

        The repair plan takes minutes; this notice lets the user see the next
        attempt begin instead of waiting for the plan's own message. It gets the
        same failure fields as the repair call. The envelope's phase is left out:
        the system prompt makes that phase demand a preprocess_voice_parts call.
        """
        payload = {
            "message_intent": "PREPROCESS_REPAIR_STARTING",
            "attempt_number": attempt_number,
            "max_attempts": max_attempts,
            "tool_result": repair_envelope.get("tool_result"),
            "repair_constraints": repair_envelope.get("repair_constraints"),
            "repair_context": repair_envelope.get("repair_context"),
            "instructions": [
                "In one or two sentences, tell the user what the problem with the "
                "previous attempt was, from tool_result and repair_context, and that "
                "another attempt to fix it has started.",
                "The next attempt is already running automatically. Do not ask the "
                "user anything or offer choices.",
                "Do not use the words preprocess or preprocessing in the user-facing message.",
                "Do not claim the derived score or audio is ready.",
                "Return no tool calls.",
            ],
        }
        response, error = await self._decide_message_only_followup_with_llm(
            snapshot,
            json.dumps(payload, sort_keys=True),
            score,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            selected_voicebank_id=selected_voicebank_id,
            instructions=REPAIR_NOTICE_INSTRUCTIONS,
            rejection_detail=REPAIR_NOTICE_REJECTION_DETAIL,
            compact_context=True,
        )
        if error or response is None:
            if error:
                self._logger.warning("preprocess_repair_notice_unavailable error=%s", error)
            return ""
        return self._format_followup_message_text(response.final_message)

    def _start_repair_notice(
        self,
        attempt_messages: List[Dict[str, Any]],
        progress_callback: Optional[Callable[[List[Dict[str, Any]]], Awaitable[None]]],
        snapshot: Dict[str, Any],
        score: Dict[str, Any],
        *,
        repair_envelope: Dict[str, Any],
        attempt_number: int,
        max_attempts: int,
        selected_voicebank_id: Optional[str],
        user_id: Optional[str],
        user_email: Optional[str],
        current_credit_availability: Optional[Dict[str, int]],
    ) -> Optional["asyncio.Task[None]"]:
        """Publish the next attempt's notice while its repair plan is still being written.

        Only a background job has a progress_callback; without one nobody sees
        the notice before the plan, so no call is made.
        """
        if progress_callback is None:
            return None

        async def publish() -> None:
            try:
                message = await self._render_repair_start_message(
                    snapshot,
                    score,
                    repair_envelope,
                    attempt_number=attempt_number,
                    max_attempts=max_attempts,
                    selected_voicebank_id=selected_voicebank_id,
                    user_id=user_id,
                    user_email=user_email,
                    current_credit_availability=current_credit_availability,
                )
                if not message:
                    return
                attempt_messages.append(
                    {"attempt_number": attempt_number, "message": message}
                )
                await progress_callback(attempt_messages)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning(
                    "preprocess_repair_notice_failed attempt=%s error=%s",
                    attempt_number,
                    exc,
                )

        return asyncio.create_task(publish())

    async def _finish_repair_notice(self, task: Optional["asyncio.Task[None]"]) -> None:
        """Stop a notice that is still pending once its repair plan has returned."""
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _plan_preprocess_with_llm(
        self,
        snapshot: Dict[str, Any],
        score: Dict[str, Any],
        planning_context: Dict[str, Any],
        *,
        current_credit_availability: Optional[Dict[str, int]] = None,
    ) -> tuple[Optional[LlmResponse], Optional[str]]:
        """Ask the preprocess LLM role to author the initial preprocess plan."""
        max_llm_responses = max(
            1,
            self._settings.preprocess_initial_plan_llm_max_responses,
        )
        for attempt in range(1, max_llm_responses + 1):
            await self._raise_if_preprocess_stopped()
            attempt_context = self._preprocess_planning_context_for_attempt(
                planning_context,
                attempt=attempt,
            )
            response, error = await self._decide_followup_with_llm(
                snapshot,
                json.dumps(attempt_context, sort_keys=True, separators=(",", ":")),
                score,
                role=LlmRole.PREPROCESS,
                current_credit_availability=current_credit_availability,
            )
            if error:
                return None, error
            if response is None:
                self._logger.warning(
                    "preprocess_initial_plan_empty_response llm_response_attempt=%s max_llm_responses=%s",
                    attempt,
                    max_llm_responses,
                )
                continue
            preprocess_calls = [
                call for call in response.tool_calls if call.name == TOOL_PREPROCESS_VOICE_PARTS
            ]
            if not preprocess_calls:
                self._logger.warning(
                    "preprocess_initial_plan_missing_tool_call llm_response_attempt=%s max_llm_responses=%s",
                    attempt,
                    max_llm_responses,
                )
                continue
            if len(preprocess_calls) != len(response.tool_calls):
                response = replace(response, tool_calls=preprocess_calls)
            return response, None
        return None, PREPROCESS_PLANNING_ERROR_MESSAGE

    async def _plan_preprocess_v2(
        self,
        score: Dict[str, Any],
        planning_context: Dict[str, Any],
        *,
        session_id: str,
        user_id: str,
    ) -> tuple[List[ToolCall], str, "_PlannerV2State"]:
        """Plan the first attempt with planner v2: code builds the sheet, the LLM picks options."""
        await self._raise_if_preprocess_stopped()
        from src.api.preprocess_assembler import AssemblyError
        from src.api.preprocess_chooser import ChooserError, assemble_chosen, choose
        from src.api.preprocess_evidence import EvidenceUnavailable
        from src.api.preprocess_sheet import build_sheet_skeleton

        # The recorded source may belong to another worker. Resolve the active
        # artifact before asking the chooser, and retain it for local repairs.
        score = dict(score)
        try:
            for attempt in range(3):
                try:
                    score["source_musicxml_path"] = str(
                        await self._sessions.ensure_active_musicxml(session_id, user_id)
                    )
                    break
                except SessionMusicXmlUnavailableError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(attempt + 1)
        except Exception as exc:
            self._logger.warning(
                "planner_v2_evidence_unavailable reason=active_musicxml_unavailable"
            )
            raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE) from exc
        issues = build_sheet_skeleton(score, planning_context).issues
        if "score_has_no_lyrics" in issues:
            raise PreprocessPlanningError(backend_message("preprocess.score_needs_lyrics"))
        if "target_unresolved" in issues:
            raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE)
        started = time.monotonic()
        try:
            # The chooser's whole step is one call against the turn budget: code,
            # not the LLM, decides how many requests it makes.
            self._charge_llm_turn_budget()
        except LlmTurnLimitReached as exc:
            raise PreprocessPlanningError(str(exc)) from exc
        try:
            sheet, choices, stats = await choose(
                score,
                planning_context,
                lane_layouts=planning_context.get("lane_layouts"),
                call=self._call_preprocess_chooser,
                max_slots_per_request=self._settings.preprocess_chooser_max_slots_per_request,
                evidence_max_chars=self._settings.preprocess_chooser_evidence_max_chars,
            )
        except EvidenceUnavailable as exc:
            self._logger.warning("planner_v2_evidence_unavailable reason=%s", exc.reason)
            raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE) from exc
        except ChooserError as exc:
            self._logger.warning("planner_v2_chooser_error error=%s", exc)
            raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE) from exc
        self._log_planner_v2_freeform(sheet)
        try:
            plan = assemble_chosen(sheet, choices, score=score)
        except AssemblyError as exc:
            self._logger.error("planner_v2_construction_violation error=%s", exc)
            raise PreprocessPlanningError(PREPROCESS_PLANNING_ERROR_MESSAGE) from exc
        self._logger.info(
            "planner_v2_choose requests=%s retries=%s slots_asked=%s second_pass_slots=%s "
            "wall_seconds=%.2f",
            stats.requests,
            stats.retries,
            stats.slots_asked,
            stats.second_pass_slots,
            time.monotonic() - started,
        )
        tool_calls = self._apply_preprocess_planning_context_defaults(
            [ToolCall(name=TOOL_PREPROCESS_VOICE_PARTS, arguments={"request": {"plan": plan}})],
            planning_context,
        )
        summary = (
            f"planner v2: {stats.slots_asked} choices in {stats.requests} requests, "
            f"{stats.retries} retries, {stats.second_pass_slots} second-pass"
        )
        return tool_calls, summary, _PlannerV2State(score, planning_context, sheet, choices)

    def _log_planner_v2_freeform(self, sheet: Any) -> None:
        for slot in sheet.slots:
            if slot.kind == "freeform":
                self._logger.info(
                    "planner_v2_freeform_segment slot=%s reason=%s",
                    slot.slot_id,
                    slot.evidence.get("reason"),
                )

    def _planner_v2_issue_spans(self, issue: Dict[str, Any]) -> List[Dict[str, int]]:
        """Bars of a failing issue: its impacted spans, a lint finding's section, or its own bounds."""
        spans = self._normalize_issue_spans(issue)
        if spans:
            return spans
        section = issue.get("section")
        bounds = section if isinstance(section, dict) else issue
        return self._normalize_spans(
            [{"start": bounds.get("start_measure"), "end": bounds.get("end_measure")}]
        )

    def _planner_v2_failures(
        self, sheet: Any, payload: Dict[str, Any]
    ) -> tuple[Dict[str, List[Tuple[int, int]]], Dict[str, List[Any]]]:
        """Failing bar spans and findings per sheet lane, from a failing attempt's payload.

        The plan has one target per sheet lane, in sheet.lanes order, so a result
        or finding that names its target index maps to that lane; otherwise every
        lane with the same part and source voice part.
        """
        from src.api.preprocess_chooser import SlotFinding

        lanes = list(sheet.lanes)

        def lanes_for(index: Any, part_index: Any, voice_part_id: Any) -> List[Any]:
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(lanes):
                return [lanes[index]]
            return [lane for lane in lanes
                    if lane.part_index == part_index and lane.source_voice_part_id == voice_part_id]

        def section_quality_entries(
            result: Dict[str, Any], index: Any = None
        ) -> List[Tuple[List[Any], Dict[str, Any]]]:
            issue_lanes = lanes_for(
                index, result.get("part_index"),
                result.get("target_voice_part_id") or result.get("target_voice_part"),
            )
            return [
                (issue_lanes, {**issue, "message": issue.get("message") or result.get("message")})
                for issue in result.get("section_quality_issues") or []
                if isinstance(issue, dict)
            ]

        entries: List[Tuple[List[Any], Dict[str, Any]]] = section_quality_entries(payload)
        targets = self._extract_target_results(payload)
        for position, target in enumerate(targets):
            index = target.get("target_index")
            if index is None and len(targets) == len(lanes):
                index = position
            entries.extend(section_quality_entries(target, index))
            for issue in target.get("issues") or []:
                entries.append((
                    lanes_for(issue.get("target_index", index), target.get("part_index"),
                              target.get("target_voice_part_id")),
                    issue,
                ))
        if not targets:
            for issue in self._extract_issue_entries(payload):
                entries.append((
                    lanes_for(issue.get("target_index"), issue.get("part_index"),
                              issue.get("target_voice_part_id")),
                    issue,
                ))
        failing: Dict[str, List[Tuple[int, int]]] = {}
        findings: Dict[str, List[Any]] = {}
        for issue_lanes, issue in entries:
            spans = self._planner_v2_issue_spans(issue)
            rule = str(issue.get("rule") or issue.get("code") or issue.get("action") or "unknown")
            severity = str(issue.get("rule_severity") or issue.get("severity") or "")
            message = str(issue.get("message") or issue.get("rule_name") or "")
            for lane in issue_lanes:
                for span in spans:
                    failing.setdefault(lane.lane_id, []).append((span["start"], span["end"]))
                    finding = SlotFinding(rule, severity, message, span["start"], span["end"])
                    lane_findings = findings.setdefault(lane.lane_id, [])
                    if finding not in lane_findings:
                        lane_findings.append(finding)
        merged = {
            lane_id: [(span["start"], span["end"]) for span in self._normalize_spans(
                [{"start": start, "end": end} for start, end in spans]
            )]
            for lane_id, spans in failing.items()
        }
        return merged, findings

    async def _plan_preprocess_v2_repair(
        self, state: "_PlannerV2State", payload: Dict[str, Any]
    ) -> tuple[Optional[List[ToolCall]], Optional[str]]:
        """Re-choose only the failing bars; None and a stop reason when there is nothing to ask."""
        await self._raise_if_preprocess_stopped()
        from src.api.preprocess_assembler import AssemblyError
        from src.api.preprocess_chooser import ChooserError, assemble_chosen, choose_repair
        from src.api.preprocess_evidence import EvidenceUnavailable

        failing, findings = self._planner_v2_failures(state.sheet, payload)
        p0 = any(finding.severity == "P0" for items in findings.values() for finding in items)
        charged = False

        async def call(request: Any) -> str:
            # The repair's whole chooser step is one call against the turn budget.
            nonlocal charged
            if not charged:
                charged = True
                self._charge_llm_turn_budget()
            return await self._call_preprocess_chooser(request)

        started = time.monotonic()
        try:
            sheet, choices, stats = await choose_repair(
                state.score,
                state.planning_context,
                lane_layouts=state.planning_context.get("lane_layouts"),
                sheet=state.sheet,
                choices=state.choices,
                failing=failing,
                findings_by_lane=findings,
                pinned=None,
                call=call,
                max_slots_per_request=self._settings.preprocess_chooser_max_slots_per_request,
                evidence_max_chars=self._settings.preprocess_chooser_evidence_max_chars,
            )
        except EvidenceUnavailable as exc:
            self._logger.warning("planner_v2_evidence_unavailable reason=%s", exc.reason)
            return None, "repair_planning_failed"
        except (ChooserError, LlmTurnLimitReached) as exc:
            self._logger.warning("planner_v2_repair_chooser_error error=%s", exc)
            return None, "repair_planning_failed"
        if stats.slots_asked == 0:
            if p0:
                self._logger.error(
                    "planner_v2_construction_violation reason=p0_with_nothing_to_rechoose lanes=%s",
                    sorted(failing),
                )
            self._logger.info("planner_v2_nothing_to_rechoose lanes=%s", sorted(failing))
            return None, "planner_v2_nothing_to_rechoose"
        self._log_planner_v2_freeform(sheet)
        try:
            plan = assemble_chosen(sheet, choices, score=state.score)
        except AssemblyError as exc:
            self._logger.error("planner_v2_construction_violation error=%s", exc)
            return None, "repair_planning_failed"
        self._logger.info(
            "planner_v2_repair requests=%s retries=%s slots_asked=%s second_pass_slots=%s "
            "wall_seconds=%.2f",
            stats.requests,
            stats.retries,
            stats.slots_asked,
            stats.second_pass_slots,
            time.monotonic() - started,
        )
        state.sheet, state.choices = sheet, choices
        return self._apply_preprocess_planning_context_defaults(
            [ToolCall(name=TOOL_PREPROCESS_VOICE_PARTS, arguments={"request": {"plan": plan}})],
            state.planning_context,
        ), None

    async def _call_preprocess_chooser(self, request: Any) -> str:
        """Ask the chooser role one request: the v2 prompt, no history, an enum-only schema."""
        from src.api.preprocess_evidence import EvidenceUnavailable

        if not request.evidence_chars:
            raise EvidenceUnavailable("missing_score_xml")
        self._logger.info("planner_v2_evidence_chars count=%s", request.evidence_chars)
        if request.evidence_unavailable:
            self._logger.warning(
                "planner_v2_evidence_unavailable reason=%s", request.evidence_unavailable
            )
        await self._raise_if_preprocess_stopped()
        bundle = PromptBundle(
            static_prompt_text=_planner_v2_prompt(),
            dynamic_prompt_text=request.dynamic_text,
        )
        reply = await asyncio.to_thread(
            self._call_llm_client_generate,
            bundle,
            [],
            LlmRole.PREPROCESS_CHOOSER,
            request.response_schema,
            count_against_turn_budget=False,
        )
        reply = _without_thought_summary(reply)
        # The Gemini client logs the request; log the chosen options beside it.
        self._logger.info(
            "planner_v2_chooser_reply slots=%s reply=%s", len(request.key_to_slot), reply
        )
        return reply

    async def _call_sing_all_quote(
        self, request: Dict[str, Any], *, response_schema: Dict[str, Any],
        style: bool = False,
    ) -> str:
        """Ask one constrained Sing All question without chat history or turn budget."""
        started = time.monotonic()
        prompt = (style_prompt if style else quote_prompt)(
            synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds
        )
        bundle = PromptBundle(
            static_prompt_text=prompt,
            dynamic_prompt_text=json.dumps(request, ensure_ascii=False, sort_keys=True),
        )
        reply = await asyncio.to_thread(
            self._call_llm_client_generate, bundle, [], LlmRole.SING_ALL_QUOTE,
            response_schema, count_against_turn_budget=False,
        )
        model = (
            self._settings.gemini_sing_all_quote.model
            if self._settings.llm_provider == "gemini"
            else self._settings.openai_default.model
        )
        self._logger.info(
            "sing_all_call wall_seconds=%.2f staffs=%s rows=%s model=%s style=%s",
            time.monotonic() - started,
            len(request.get("staffs") or []), len(request.get("rows") or []),
            model, style,
        )
        return _without_thought_summary(reply)

    def _preprocess_planning_context_for_attempt(
        self,
        planning_context: Dict[str, Any],
        *,
        attempt: int,
    ) -> Dict[str, Any]:
        """Return stricter planning instructions after an empty initial response."""
        if attempt <= 1:
            return planning_context
        retry_context = copy.deepcopy(planning_context)
        instructions = retry_context.get("instructions")
        if not isinstance(instructions, list):
            instructions = []
        retry_context["instructions"] = [
            *instructions,
            (
                "The previous preprocess planning response did not include the "
                "required tool call."
            ),
            (
                "You must return exactly one `preprocess_voice_parts` tool call "
                "and no prose-only response."
            ),
            (
                "The tool call must include `request.plan.targets` for the selected "
                "singing line."
            ),
        ]
        retry_context["retry"] = {
            "attempt": attempt,
            "required_tool": TOOL_PREPROCESS_VOICE_PARTS,
            "reason": "missing_required_preprocess_voice_parts_tool_call",
        }
        return retry_context

    def _format_llm_error(self, exc: RuntimeError) -> str:
        """Return a user-facing LLM error message."""
        if isinstance(exc, LlmTurnLimitReached):
            return str(exc)
        if isinstance(exc, LlmConnectionError):
            return f"{exc.provider} connection failed. Please try again later."
        message = str(exc).strip()
        if not message:
            return LLM_ERROR_FALLBACK
        if "timed out" in message.lower():
            return message
        json_start = message.find("{")
        json_message = message if json_start == 0 else message[json_start:] if json_start != -1 else ""
        if not json_message:
            return message
        try:
            payload = json.loads(json_message)
        except json.JSONDecodeError:
            return message
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                detail = error.get("message")
                if code is not None and detail:
                    return f"LLM error {code}: {detail}"
        return message

    def _is_llm_error_message(self, message: str) -> bool:
        """Return True if the message is an LLM error string."""
        cleaned = message.strip()
        return cleaned == LLM_ERROR_FALLBACK or cleaned.startswith("LLM error ")

    def _charge_llm_turn_budget(self) -> None:
        """Count one LLM call against this turn's budget, or raise when it is used up."""
        budget = _llm_turn_budget.get()
        if budget is None:
            return
        if budget.calls >= LLM_CALLS_PER_TURN_LIMIT:
            self._logger.error(
                "llm_turn_limit_reached calls=%s limit=%s elapsed_seconds=%.1f",
                budget.calls,
                LLM_CALLS_PER_TURN_LIMIT,
                time.monotonic() - budget.started_at,
            )
            raise LlmTurnLimitReached(
                backend_message("chat.llm_turn_limit_reached", reference=budget.reference)
            )
        budget.calls += 1

    def _call_llm_client_generate(
        self,
        prompt_bundle: Any,
        history: List[Dict[str, str]],
        role: LlmRole,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        count_against_turn_budget: bool = True,
    ) -> str:
        """Call the LLM client with role fallback for legacy test clients.

        A response_schema is always passed through: a client that cannot honour
        it must fail rather than answer without the structure. A caller that
        charges the turn budget for a whole step passes count_against_turn_budget=False.
        """
        if self._llm_client is None:
            raise RuntimeError("LLM is not configured.")
        self._check_chat_turn_stopped_from_thread()
        if count_against_turn_budget:
            self._charge_llm_turn_budget()
        try:
            if response_schema is not None:
                return self._llm_client.generate(
                    prompt_bundle, history, role=role, response_schema=response_schema
                )
            try:
                return self._llm_client.generate(prompt_bundle, history, role=role)
            except TypeError as exc:
                if "role" not in str(exc):
                    raise
                return self._llm_client.generate(prompt_bundle, history)
        finally:
            self._check_chat_turn_stopped_from_thread()

    def _tool_payload_has_error(self, payload: str) -> bool:
        """Return True if the tool payload JSON includes an error object."""
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return False
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            return True
        return False

    async def _decide_with_llm(
        self,
        snapshot: Dict[str, Any],
        score_available: bool,
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
        selected_voicebank_id: Optional[str] = None,
        selected_language: Optional[str] = None,
        expand_repeats: bool = False,
        role: LlmRole = LlmRole.DEFAULT,
    ) -> tuple[Optional[LlmResponse], Optional[str]]:
        """Query the LLM to determine tool calls and response text."""
        if self._llm_client is None:
            return None, "LLM is not configured. Please try again later."
        history = snapshot.get("history", [])
        try:
            voicebank_ids = await self._get_voicebank_ids()
            voicebank_details = await self._get_voicebank_details()
            if current_credit_availability is None:
                current_credit_availability = await self._get_current_credit_availability(
                    user_id,
                )
            llm_tools = self._with_voicebank_enum(
                self._llm_tools_for_role(role),
                voicebank_ids,
            )
            current_score = snapshot.get("current_score")
            planning_score = None
            voice_part_signals = None
            preprocess_mapping_context = None
            last_preprocess_plan = snapshot.get("last_preprocess_plan")
            if isinstance(current_score, dict):
                score_payload = current_score.get("score")
                # The selected verse's stored signals, solfege included: a split
                # that needs the real lyrics re-parses for itself (preprocess job).
                planning_score = score_payload
                if isinstance(planning_score, dict):
                    voice_part_signals = planning_score.get("voice_part_signals")
                    preprocess_mapping_context = self._build_preprocess_mapping_context(
                        score_payload,
                        score_summary=snapshot.get("score_summary"),
                    )
            prompt_bundle = build_prompt_bundle(
                llm_tools,
                score_available,
                voicebank_ids,
                score_summary=snapshot.get("score_summary"),
                parsed_score_json=(
                    planning_score
                    if (
                        self._settings.inject_full_parsed_score_json
                        and isinstance(planning_score, dict)
                    )
                    else None
                ),
                voice_part_signals=voice_part_signals,
                preprocess_mapping_context=preprocess_mapping_context,
                last_preprocess_plan=(
                    last_preprocess_plan
                    if isinstance(last_preprocess_plan, dict)
                    else None
                ),
                voicebank_details=voicebank_details,
                selected_voicebank_id=selected_voicebank_id,
                selected_language=selected_language,
                score_context_updated=bool(snapshot.get("score_context_updated")),
                solfege_settings=(
                    snapshot.get("solfege_settings")
                    if isinstance(snapshot.get("solfege_settings"), dict)
                    else None
                ),
                current_credit_availability=current_credit_availability,
                active_synthesis_quote=await self._get_active_synthesis_quote_context(
                    user_id, session_id, snapshot
                ),
                expand_repeats=expand_repeats,
                synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds,
                role=role,
                score_tools=self._score_tools(role, snapshot.get("score_summary")),
            )
            text = await asyncio.to_thread(
                self._call_llm_client_generate,
                prompt_bundle,
                history,
                role,
            )
        except ValueError as exc:
            self._logger.warning("llm_planning_context_failed error=%s", exc)
            return None, str(exc)
        except ChatTurnStopped:
            raise
        except RuntimeError as exc:
            self._logger.warning("llm_call_failed error=%s", exc)
            return None, self._format_llm_error(exc)
        except Exception as exc:
            self._logger.exception("llm_call_unexpected error=%s", exc)
            return None, LLM_ERROR_FALLBACK
        response = parse_llm_response(text)
        if response is None:
            self._logger.warning(
                "llm_response_parse_failed raw_text=%s",
                summarize_payload(text),
            )
            return None, "LLM returned an invalid response. Please try again."
        invalid_tool = self._first_invalid_tool_for_role(
            response.tool_calls, role, snapshot.get("score_summary")
        )
        if invalid_tool:
            self._logger.warning(
                "llm_tool_not_allowed_for_role role=%s tool=%s",
                role.value,
                invalid_tool,
            )
            return None, "LLM returned a tool that is not available in this workflow. Please try again."
        if snapshot.get("score_context_updated") and session_id:
            await self._sessions.acknowledge_score_context_updated(session_id)
        return response, None

    async def _render_tool_followup(
        self,
        snapshot: Dict[str, Any],
        tool_summary: str,
        *,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
    ) -> str:
        """Ask the LLM to turn a tool summary into a user-facing response."""
        response, error = await self._decide_message_only_followup_with_llm(
            snapshot,
            tool_summary,
            user_id=user_id,
            user_email=user_email,
            current_credit_availability=current_credit_availability,
            instructions=MESSAGE_ONLY_FOLLOWUP_INSTRUCTIONS,
        )
        if error:
            return error
        if response is None or not response.final_message:
            return tool_summary
        return self._format_followup_message_text(response.final_message)

    def _message_only_tool_summary(
        self,
        tool_summary: str,
        *,
        instructions: str,
    ) -> str:
        """Wrap a tool summary with a message-only contract for terminal statuses."""
        normalized_instructions = (
            str(instructions or "").strip() or MESSAGE_ONLY_FOLLOWUP_INSTRUCTIONS
        )
        return (
            f"{normalized_instructions}\n\n"
            "Message-only payload:\n"
            f"{tool_summary}"
        )

    async def _decide_message_only_followup_with_llm(
        self,
        snapshot: Optional[Dict[str, Any]],
        tool_summary: str,
        current_score: Optional[Dict[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
        selected_voicebank_id: Optional[str] = None,
        selected_language: Optional[str] = None,
        expand_repeats: bool = False,
        instructions: str = MESSAGE_ONLY_FOLLOWUP_INSTRUCTIONS,
        rejection_detail: str = MESSAGE_ONLY_REJECTION_DETAIL,
        presentation_quote: Optional[Dict[str, Any]] = None,
        compact_context: bool = False,
    ) -> tuple[Optional[LlmResponse], Optional[str]]:
        """Ask the LLM for prose only; a reply that calls a tool is rejected, never shown.

        compact_context gives a line-preparation progress or review message the
        score's part list and the derived-part mapping only, instead of the full
        session context.

        With presentation_quote, the reply must present that quote in its
        quote_presentation_schema and match it exactly; it is then shown as the
        rendered quote. A reply that does not is rejected the same way.

        Nothing runs from this phase, so the text of a reply that calls a tool
        describes work that will not happen. The reply is sent back with the
        reason until the model answers in prose; LLM_CALLS_PER_TURN_LIMIT ends
        the loop. Without a turn budget nothing would end it, so the reply is
        rejected once and the call fails.
        """
        if self._llm_client is None:
            return None, tool_summary
        payload_entry = {
            "role": "user",
            "content": (
                TOOL_RESULT_PREFIX
                + self._message_only_tool_summary(
                    tool_summary,
                    instructions=instructions,
                )
            ),
        }
        prompt_bundle: Any = None
        history: List[Dict[str, str]] = []
        rich_context = False
        if isinstance(snapshot, dict):
            try:
                prompt_bundle, current_credit_availability = (
                    await self._build_message_only_rich_prompt(
                        snapshot,
                        current_score,
                        user_id=user_id,
                        current_credit_availability=current_credit_availability,
                        selected_voicebank_id=selected_voicebank_id,
                        selected_language=selected_language,
                        expand_repeats=expand_repeats,
                    )
                    if not compact_context
                    else (
                        self._build_line_preparation_message_prompt(snapshot, current_score),
                        current_credit_availability,
                    )
                )
                history = [*snapshot.get("history", []), payload_entry]
                rich_context = True
            except Exception as exc:
                self._logger.warning(
                    "llm_message_only_minimal_context reason=rich_context_failed error=%s",
                    exc,
                )
        else:
            self._logger.warning(
                "llm_message_only_minimal_context reason=snapshot_unavailable"
            )
        if not rich_context:
            # Only the payload: whatever made the session context unavailable
            # (Firestore, the MCP worker, a score file) cannot stop the reply.
            try:
                if current_credit_availability is None:
                    current_credit_availability = (
                        await self._get_current_credit_availability(user_id)
                    )
            except Exception as exc:
                self._logger.warning(
                    "llm_message_only_credits_unavailable error=%s", exc
                )
            try:
                prompt_bundle = build_prompt_bundle(
                    [],
                    score_available=False,
                    current_credit_availability=current_credit_availability,
                    synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds,
                    role=LlmRole.DEFAULT,
                )
            except Exception as exc:
                self._logger.exception("llm_message_only_context_failed error=%s", exc)
                return None, LLM_ERROR_FALLBACK
            history = [payload_entry]

        can_retry = _llm_turn_budget.get() is not None
        # A quote is presented in a fixed structure the model cannot add tool
        # calls to; the reply is shown only if it matches the quote exactly.
        response_schema = (
            quote_presentation_schema(presentation_quote)
            if presentation_quote is not None
            else None
        )
        rejected: Optional[tuple[str, Dict[str, Any]]] = None
        attempt = 0
        while True:
            attempt += 1
            attempt_history = history
            if rejected is not None:
                # Rebuilt each time rather than appended to: the client sends
                # only the most recent history entries, and the payload must
                # stay among them.
                rejected_text, rejection = rejected
                attempt_history = [
                    *history,
                    {"role": "assistant", "content": rejected_text},
                    {
                        "role": "user",
                        "content": (
                            TOOL_RESULT_PREFIX
                            + self._message_only_tool_summary(
                                json.dumps(rejection, sort_keys=True),
                                instructions=instructions,
                            )
                        ),
                    },
                ]
            try:
                text = await asyncio.to_thread(
                    self._call_llm_client_generate,
                    prompt_bundle,
                    attempt_history,
                    LlmRole.DEFAULT,
                    response_schema,
                )
            except ChatTurnStopped:
                raise
            except RuntimeError as exc:
                self._logger.warning("llm_message_only_failed error=%s", exc)
                return None, self._format_llm_error(exc)
            except Exception as exc:
                self._logger.exception("llm_message_only_unexpected error=%s", exc)
                return None, LLM_ERROR_FALLBACK
            if presentation_quote is not None:
                try:
                    reply = json.loads(text)
                except ValueError:
                    reply = None
                problems = quote_presentation_problems(reply, presentation_quote)
                if not problems:
                    if attempt > 1:
                        self._logger.info(
                            "llm_quote_presentation_recovered attempts=%s", attempt
                        )
                    await self._acknowledge_message_only_context(
                        snapshot, session_id, rich_context
                    )
                    return (
                        LlmResponse(
                            tool_calls=[],
                            final_message=render_quote_presentation(
                                reply["quote_presentation"], presentation_quote
                            ),
                            include_score=False,
                            thought_summary=str(reply.get("thought_summary") or ""),
                        ),
                        None,
                    )
                # A schema-constrained reply that still does not match the quote
                # points at a bug, so it is never shown in any other form: the
                # turn's call limit ends the retries with an error.
                self._logger.warning(
                    "llm_quote_presentation_rejected quote=%s problems=%s attempt=%s can_retry=%s",
                    presentation_quote.get("quote_id"),
                    problems,
                    attempt,
                    can_retry,
                )
                if not can_retry:
                    return None, LLM_ERROR_FALLBACK
                rejected = (
                    text,
                    {
                        "status": "rejected",
                        "reason": "invalid_quote_presentation",
                        "problems": problems,
                        "detail": QUOTE_PRESENTATION_REJECTION_DETAIL,
                    },
                )
                continue
            response = parse_llm_response(text)
            if response is None:
                if _UNPARSED_TOOL_CALL_PATTERN.search(text):
                    rejected_tools = ["<unparsed>"]
                else:
                    self._logger.warning(
                        "llm_message_only_parse_failed raw_text=%s",
                        summarize_payload(text),
                    )
                    prose_fallback = self._extract_followup_prose_fallback(text)
                    if prose_fallback:
                        return (
                            LlmResponse(
                                tool_calls=[],
                                final_message=prose_fallback,
                                include_score=False,
                            ),
                            None,
                        )
                    return None, tool_summary
            elif response.tool_calls:
                rejected_tools = [call.name for call in response.tool_calls]
            else:
                if attempt > 1:
                    self._logger.info(
                        "llm_message_only_recovered attempts=%s", attempt
                    )
                await self._acknowledge_message_only_context(
                    snapshot, session_id, rich_context
                )
                return response, None
            self._logger.warning(
                "llm_message_only_rejected tools=%s attempt=%s can_retry=%s",
                rejected_tools,
                attempt,
                can_retry,
            )
            if not can_retry:
                return None, LLM_ERROR_FALLBACK
            rejected = (
                text,
                {
                    "status": "rejected",
                    "reason": "message_only",
                    "rejected_tool_calls": rejected_tools,
                    "detail": rejection_detail,
                },
            )

    async def _acknowledge_message_only_context(
        self,
        snapshot: Optional[Dict[str, Any]],
        session_id: Optional[str],
        rich_context: bool,
    ) -> None:
        """Mark a changed score as seen once a reply built on it succeeds."""
        if (
            rich_context
            and isinstance(snapshot, dict)
            and snapshot.get("score_context_updated")
            and session_id
        ):
            await self._sessions.acknowledge_score_context_updated(session_id)

    def _build_line_preparation_message_prompt(
        self,
        snapshot: Dict[str, Any],
        current_score: Optional[Dict[str, Any]],
    ) -> Any:
        """Build a small prompt for a line-preparation progress or review message.

        Such a message only reports what happened to the parts, so it gets the
        score's title, verses and part list and the derived-part mapping, not the
        voice, credit, solfege or planning-signal context.
        """
        score_summary = snapshot.get("score_summary")
        return build_prompt_bundle(
            [],
            score_available=True,
            score_summary=(
                _line_preparation_message_score_summary(score_summary)
                if isinstance(score_summary, dict)
                else None
            ),
            preprocess_mapping_context=(
                self._build_preprocess_mapping_context(
                    current_score,
                    score_summary=score_summary,
                )
                if isinstance(current_score, dict)
                else None
            ),
            score_context_updated=bool(snapshot.get("score_context_updated")),
            synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds,
            role=LlmRole.DEFAULT,
        )

    async def _build_message_only_rich_prompt(
        self,
        snapshot: Dict[str, Any],
        current_score: Optional[Dict[str, Any]],
        *,
        user_id: Optional[str],
        current_credit_availability: Optional[Dict[str, int]],
        selected_voicebank_id: Optional[str],
        selected_language: Optional[str],
        expand_repeats: bool = False,
    ) -> tuple[Any, Optional[Dict[str, int]]]:
        """Build the full session prompt for a message-only reply."""
        voicebank_ids = await self._get_voicebank_ids()
        voicebank_details = await self._get_voicebank_details()
        if current_credit_availability is None:
            current_credit_availability = await self._get_current_credit_availability(
                user_id,
            )
        planning_score = current_score
        voice_part_signals = (
            planning_score.get("voice_part_signals")
            if isinstance(planning_score, dict)
            else None
        )
        last_preprocess_plan = snapshot.get("last_preprocess_plan")
        preprocess_mapping_context = (
            self._build_preprocess_mapping_context(
                current_score,
                score_summary=snapshot.get("score_summary"),
            )
            if isinstance(current_score, dict)
            else None
        )
        prompt_bundle = build_prompt_bundle(
            [],
            # A reply before any upload says so (_chat_without_score).
            score_available=snapshot.get("current_score") is not None,
            voicebank_ids=voicebank_ids,
            score_summary=snapshot.get("score_summary"),
            parsed_score_json=(
                planning_score
                if (
                    self._settings.inject_full_parsed_score_json
                    and isinstance(planning_score, dict)
                )
                else None
            ),
            voice_part_signals=voice_part_signals,
            preprocess_mapping_context=preprocess_mapping_context,
            last_preprocess_plan=(
                last_preprocess_plan
                if isinstance(last_preprocess_plan, dict)
                else None
            ),
            voicebank_details=voicebank_details,
            selected_voicebank_id=selected_voicebank_id,
            selected_language=selected_language,
            score_context_updated=bool(snapshot.get("score_context_updated")),
            solfege_settings=(
                snapshot.get("solfege_settings")
                if isinstance(snapshot.get("solfege_settings"), dict)
                else None
            ),
            current_credit_availability=current_credit_availability,
            synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds,
            expand_repeats=expand_repeats,
            role=LlmRole.DEFAULT,
        )
        return prompt_bundle, current_credit_availability

    async def _decide_followup_with_llm(
        self,
        snapshot: Dict[str, Any],
        tool_summary: str,
        current_score: Optional[Dict[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        current_credit_availability: Optional[Dict[str, int]] = None,
        selected_voicebank_id: Optional[str] = None,
        selected_language: Optional[str] = None,
        expand_repeats: bool = False,
        role: LlmRole = LlmRole.DEFAULT,
    ) -> tuple[Optional[LlmResponse], Optional[str]]:
        """Ask the LLM to interpret tool output and optionally produce further tool calls."""
        await self._raise_if_preprocess_stopped()
        if self._llm_client is None:
            return None, tool_summary
        history = list(snapshot.get("history", []))
        history.append(
            {
                "role": "user",
                "content": f"{TOOL_RESULT_PREFIX}{tool_summary}",
            }
        )
        try:
            voicebank_ids = await self._get_voicebank_ids()
            voicebank_details = await self._get_voicebank_details()
            if current_credit_availability is None:
                current_credit_availability = await self._get_current_credit_availability(
                    user_id,
                )
            llm_tools = self._with_voicebank_enum(
                self._llm_tools_for_role(role),
                voicebank_ids,
            )
            planning_score = current_score
            voice_part_signals = (
                planning_score.get("voice_part_signals")
                if isinstance(planning_score, dict)
                else None
            )
            last_preprocess_plan = snapshot.get("last_preprocess_plan")
            preprocess_mapping_context = (
                self._build_preprocess_mapping_context(
                    current_score,
                    score_summary=snapshot.get("score_summary"),
                )
                if isinstance(current_score, dict)
                else None
            )
            prompt_bundle = build_prompt_bundle(
                llm_tools,
                score_available=True,
                voicebank_ids=voicebank_ids,
                score_summary=snapshot.get("score_summary"),
                parsed_score_json=(
                    planning_score
                    if (
                        self._settings.inject_full_parsed_score_json
                        and isinstance(planning_score, dict)
                    )
                    else None
                ),
                voice_part_signals=voice_part_signals,
                preprocess_mapping_context=preprocess_mapping_context,
                last_preprocess_plan=(
                    last_preprocess_plan
                    if isinstance(last_preprocess_plan, dict)
                    else None
                ),
                voicebank_details=voicebank_details,
                selected_voicebank_id=selected_voicebank_id,
                selected_language=selected_language,
                score_context_updated=bool(snapshot.get("score_context_updated")),
                solfege_settings=(
                    snapshot.get("solfege_settings")
                    if isinstance(snapshot.get("solfege_settings"), dict)
                    else None
                ),
                current_credit_availability=current_credit_availability,
                active_synthesis_quote=await self._get_active_synthesis_quote_context(
                    user_id, session_id, snapshot
                ),
                expand_repeats=expand_repeats,
                synthesis_max_duration_seconds=self._settings.synthesis_max_duration_seconds,
                role=role,
                score_tools=self._score_tools(role, snapshot.get("score_summary")),
            )
            await self._raise_if_preprocess_stopped()
            text = await asyncio.to_thread(
                self._call_llm_client_generate,
                prompt_bundle,
                history,
                role,
            )
        except ValueError as exc:
            self._logger.warning("llm_followup_context_failed error=%s", exc)
            return None, str(exc)
        except ChatTurnStopped:
            raise
        except RuntimeError as exc:
            self._logger.warning("llm_followup_failed error=%s", exc)
            return None, self._format_llm_error(exc)
        except Exception as exc:
            self._logger.exception("llm_followup_unexpected error=%s", exc)
            return None, LLM_ERROR_FALLBACK
        response = parse_llm_response(text)
        if response is None:
            self._logger.warning(
                "llm_followup_parse_failed raw_text=%s",
                summarize_payload(text),
            )
            prose_fallback = self._extract_followup_prose_fallback(text)
            if prose_fallback:
                return (
                    LlmResponse(
                        tool_calls=[],
                        final_message=prose_fallback,
                        include_score=False,
                    ),
                    None,
                )
            return None, tool_summary
        invalid_tool = self._first_invalid_tool_for_role(
            response.tool_calls, role, snapshot.get("score_summary")
        )
        if invalid_tool:
            self._logger.warning(
                "llm_followup_tool_not_allowed_for_role role=%s tool=%s",
                role.value,
                invalid_tool,
            )
            return None, "LLM returned a tool that is not available in this workflow. Please try again."
        if snapshot.get("score_context_updated") and session_id:
            await self._sessions.acknowledge_score_context_updated(session_id)
        return response, None

    def _extract_followup_prose_fallback(self, text: str) -> str:
        """Extract a safe user-facing followup message from malformed LLM output."""
        cleaned = text.strip()
        if not cleaned:
            return ""
        final_message_match = re.search(
            r'"final_message"\s*:\s*"((?:\\.|[^"\\])*)"',
            cleaned,
            flags=re.DOTALL,
        )
        if final_message_match:
            encoded_message = f"\"{final_message_match.group(1)}\""
            try:
                parsed_message = json.loads(encoded_message)
            except json.JSONDecodeError:
                parsed_message = final_message_match.group(1)
            if isinstance(parsed_message, str) and parsed_message.strip():
                return parsed_message.strip()
        if cleaned.startswith("{") and '"tool_calls"' in cleaned:
            return "Preprocessing is still being adjusted. Please try again."
        return cleaned

    def _format_followup_message_text(self, message: str) -> str:
        """Format followup text payloads into a user-facing string."""
        cleaned = message.strip()
        if cleaned.startswith("{") and cleaned.endswith("}"):
            try:
                payload = json.loads(cleaned)
            except json.JSONDecodeError:
                return message
            estimated_credits = payload.get("estimated_credits")
            estimated_seconds = payload.get("estimated_seconds")
            current_balance = payload.get("current_balance")
            balance_after = payload.get("balance_after")
            if estimated_credits is not None and estimated_seconds is not None:
                return (
                    f"Estimated duration: ~{estimated_seconds} seconds\n"
                    f"Estimated cost: {estimated_credits} credits\n"
                    f"Your balance: {current_balance} credits\n"
                    f"Balance after generation: {balance_after} credits\n\n"
                    "Would you like me to proceed?"
                )
        return message

    def _merge_thought_summary(
        self, message: str, thought_summary: str, tool_calls: List[ToolCall]
    ) -> str:
        """Append Gemini thought summary to preprocess messages for dev inspection."""
        if not thought_summary:
            return message
        if not any(call.name == "preprocess_voice_parts" for call in tool_calls):
            return message
        cleaned_message = message.strip()
        cleaned_summary = thought_summary.strip()
        if not cleaned_summary:
            return message
        if not cleaned_message:
            return f"Thought summary:\n{cleaned_summary}"
        return f"{cleaned_message}\n\nThought summary:\n{cleaned_summary}"

    def _extract_thought_summary_block(self, message: str) -> str:
        """Return the appended thought summary block when present."""
        marker = "\n\nThought summary:\n"
        if marker in message:
            return "Thought summary:\n" + message.split(marker, 1)[1].strip()
        if message.startswith("Thought summary:\n"):
            return message.strip()
        return ""

    def _format_thought_summary_block(self, thought_summary: str, tool_calls: List[ToolCall]) -> str:
        """Return a standalone thought-summary block for preprocess messages."""
        if not thought_summary:
            return ""
        if not any(call.name == "preprocess_voice_parts" for call in tool_calls):
            return ""
        cleaned_summary = thought_summary.strip()
        if not cleaned_summary:
            return ""
        return f"Thought summary:\n{cleaned_summary}"

    def _score_tools(
        self, role: LlmRole, score_summary: Optional[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Tools offered only for the current score, such as the birthday name tool."""
        if role != LlmRole.DEFAULT:
            return []
        summary = score_summary if isinstance(score_summary, dict) else {}
        return [
            tool
            for tool in self._score_tool_specs
            if SCORE_LLM_TOOLS[tool["name"]](summary)
            and (tool["name"] != TOOL_SET_REVERB or self._settings.reverb_enabled)
        ]

    def _llm_tools_for_role(self, role: LlmRole) -> List[Dict[str, Any]]:
        """Return the tool schemas exposed to a specific LLM role."""
        return self._llm_tools_by_role.get(role, self._llm_tools_by_role[LlmRole.DEFAULT])

    def _first_invalid_tool_for_role(
        self,
        tool_calls: List[ToolCall],
        role: LlmRole,
        score_summary: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Return the first tool name that is not available to the role for this score."""
        allowed = set(LLM_TOOL_ALLOWLIST_BY_ROLE.get(role, DEFAULT_LLM_TOOL_ALLOWLIST))
        allowed |= {tool["name"] for tool in self._score_tools(role, score_summary)}
        for call in tool_calls:
            if call.name not in allowed:
                return call.name
        return None

    async def _get_voicebank_ids(self) -> List[str]:
        """Return cached voicebank IDs or fetch them from the MCP server."""
        if self._cached_voicebank_ids is not None:
            return self._cached_voicebank_ids
        try:
            voicebanks = await asyncio.to_thread(self._router.call_tool, "list_voicebanks", {})
        except Exception as exc:
            self._logger.warning("voicebank_list_failed error=%s", exc)
            return []
        ids = []
        if isinstance(voicebanks, list):
            for entry in voicebanks:
                if isinstance(entry, dict):
                    voicebank_id = entry.get("id")
                    if isinstance(voicebank_id, str) and voicebank_id:
                        if entry.get("engine") == "chimera" and not self._chimera_dispatcher:
                            continue
                        ids.append(voicebank_id)
        ids = sorted(set(ids))
        self._cached_voicebank_ids = ids
        return ids

    async def _normalize_selected_voicebank_id(self, voicebank_id: Optional[str]) -> Optional[str]:
        """Return a selected voicebank ID only if it is currently available."""
        selected = (voicebank_id or "").strip()
        if not selected:
            return None
        available_ids = await self._get_voicebank_ids()
        return selected if selected in set(available_ids) else None

    async def _validate_requested_voicebank(
        self, arguments: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Reject a voicebank that is not an available ID, before anything resolves it.

        Only the UI selection and a confirmed override were ever validated, so an
        LLM-supplied value reached language resolution unchecked. There it silently
        matched no manifest entry, which both lost the language-compatibility check
        and let a display name flow on as if it were an ID -- changing the bound
        render-choices hash between the quote and its confirmation.
        """
        requested = str(arguments.get("voicebank") or "").strip()
        if not requested:
            # An absent voicebank is resolved from the default later on.
            return None
        if await self._normalize_selected_voicebank_id(requested) is not None:
            return None
        available = list(await self._get_voicebank_ids())
        self._logger.warning(
            "voicebank_id_rejected requested=%s available=%s", requested, available
        )
        return {
            "status": "action_required",
            "action": "voicebank_id_required",
            "code": "voicebank_id_required",
            "reason": "unknown_voicebank_id",
            "requested_voicebank": requested,
            "available_voicebank_ids": available,
            "message": backend_message("synthesis.voicebank_id_required"),
        }

    async def _apply_forced_voicebank(
        self,
        synth_args: Dict[str, Any],
        forced_voicebank_id: Optional[str],
    ) -> Dict[str, Any]:
        """Apply the UI voicebank selection unless the user confirmed a one-shot override."""
        updated = dict(synth_args)
        confirmed_override = updated.pop("confirmed_voicebank_override", False)
        if not isinstance(confirmed_override, bool):
            raise ValueError("confirmed_voicebank_override must be a boolean.")
        if not forced_voicebank_id:
            return updated
        previous_voicebank = updated.get("voicebank")
        if confirmed_override and previous_voicebank != forced_voicebank_id:
            requested_voicebank_id = await self._normalize_selected_voicebank_id(
                str(previous_voicebank or "")
            )
            if not requested_voicebank_id:
                raise ValueError(
                    "A confirmed voicebank override must name an available voicebank."
                )
            updated["voicebank"] = requested_voicebank_id
            updated["_skip_default_voice_id"] = True
            return updated
        updated["voicebank"] = forced_voicebank_id
        updated["_skip_default_voice_id"] = True
        if previous_voicebank != forced_voicebank_id:
            updated.pop("voice_color", None)
            updated.pop("voice_id", None)
        return updated

    @staticmethod
    def _synthesis_quote_mismatch_reason(
        quote: Optional[Dict[str, Any]],
        *,
        user_id: str,
        session_id: str,
        score_id: Any,
        score_version_no: Any,
        render_choices_hash: str,
        ui_voicebank_changed: bool = False,
    ) -> str:
        """Name why a bound quote was rejected, for logs and LLM follow-up.

        This is a diagnostic only. Consent is checked separately: synthesize
        accepts only the presented quote, confirmed in a later turn.
        """
        if not isinstance(quote, dict):
            return "quote_not_found"
        if ui_voicebank_changed:
            return "ui_voicebank_changed"
        if quote.get("userId") != user_id or quote.get("sessionId") != session_id:
            return "quote_owner_mismatch"
        if quote.get("scoreId") != score_id:
            return "score_changed"
        if quote.get("scoreVersionNo") != score_version_no:
            return "score_version_changed"
        if quote.get("renderChoicesHash") != render_choices_hash:
            return "render_choices_changed"
        status = str(quote.get("status") or "")
        if status == "reserved":
            return "quote_already_reserved"
        if status == "consumed":
            return "quote_already_consumed"
        if status and status != "quoted":
            return f"quote_status_{status}"
        expires_at = quote.get("expiresAt")
        if isinstance(expires_at, datetime) and expires_at <= datetime.now(timezone.utc):
            return "quote_expired"
        return "quote_invalid"

    @staticmethod
    def _synthesis_render_choices(
        arguments: Dict[str, Any], *, expand_repeats: bool
    ) -> Dict[str, Any]:
        """Return the canonical billable choices shared by quote and synthesis."""
        keys = (
            "voicebank",
            "language",
            "part_id",
            "lyric_selection",
            "voice_color",
            "articulation",
            "airiness",
            "intensity",
            "clarity",
            "gender",
            "solfege_pronunciation_patch",
            "require_solfege_lyrics",
            "instrument_program_assignments",
        )
        choices = {
            key: copy.deepcopy(arguments[key])
            for key in keys
            if key in arguments and arguments[key] is not None
        }
        if arguments.get("_chimera"):
            choices["chimera_plan"] = arguments["_chimera"]
        choices["expand_repeats"] = bool(expand_repeats)
        # A flag left out means its default, so a call that states the default
        # binds the same choices as one that omits it.
        choices.setdefault("require_solfege_lyrics", False)
        choices.setdefault("solfege_pronunciation_patch", False)
        return choices

    @staticmethod
    def _apply_forced_language(
        tool_calls: List[ToolCall],
        language: str,
    ) -> List[ToolCall]:
        """Apply a structured user language override to executable tool calls."""
        updated_calls: List[ToolCall] = []
        for call in tool_calls:
            arguments = copy.deepcopy(call.arguments)
            if call.name in {TOOL_PREPARE_SYNTHESIS_QUOTE, TOOL_SYNTHESIZE}:
                arguments["language"] = language
            elif call.name == TOOL_START_PREPROCESS_WORKFLOW:
                request = arguments.get("request")
                if not isinstance(request, dict):
                    request = {}
                request["language"] = language
                arguments["request"] = request
            updated_calls.append(ToolCall(name=call.name, arguments=arguments))
        return updated_calls

    async def _resolve_synthesis_language(
        self,
        score: Dict[str, Any],
        synth_args: Dict[str, Any],
        *,
        requested_language: Optional[str],
    ):
        """Resolve one language and validate it against voicebank product metadata."""
        voicebank_id = str(synth_args.get("voicebank") or "").strip()
        if not voicebank_id:
            voicebank_id = await self._resolve_voicebank()
        details_by_id = {
            str(entry.get("id")): entry
            for entry in await self._get_voicebank_details()
            if isinstance(entry, dict) and entry.get("id")
        }
        details = details_by_id.get(voicebank_id, {})
        languages = details.get("languages") if isinstance(details, dict) else []
        return resolve_synthesis_language(
            requested_language=requested_language,
            proposed_language=synth_args.get("language"),
            lyric_text=collect_score_lyrics(score),
            voicebank_id=voicebank_id,
            voicebank_languages=languages if isinstance(languages, list) else (),
        )

    @staticmethod
    def _build_unsupported_language_action(resolution: Any) -> Dict[str, Any]:
        """Return a product-facing preflight result without reserving credits."""
        available = list(resolution.available_languages)
        available_text = ", ".join(available) if available else "English only (legacy default)"
        return {
            "status": "action_required",
            "action": "unsupported_synthesis_language",
            "code": "unsupported_synthesis_language",
            "reason": resolution.unsupported_reason,
            "message": (
                f"{resolution.selected_language} is not supported by "
                f"{resolution.voicebank_id}. Available languages: {available_text}."
            ),
            "diagnostics": resolution.diagnostics(),
        }

    async def _build_synthesis_voicebank_metadata(
        self,
        synth_args: Dict[str, Any],
    ) -> Dict[str, str]:
        """Return job metadata for the voicebank, style, and language used by synthesis."""
        raw_voicebank = synth_args.get("voicebank")
        voicebank_id = str(raw_voicebank).strip() if raw_voicebank is not None else ""
        if not voicebank_id:
            voicebank_id = await self._resolve_voicebank()
        if not voicebank_id:
            return {}

        details_by_id = {
            str(entry.get("id")): entry
            for entry in await self._get_voicebank_details()
            if isinstance(entry, dict) and entry.get("id")
        }
        details = details_by_id.get(voicebank_id, {})
        metadata: Dict[str, str] = {
            "voicebankId": voicebank_id,
            "voicebankName": str(details.get("name") or voicebank_id),
        }
        language = synth_args.get("language")
        if isinstance(language, str) and language.strip():
            metadata["synthesisLanguage"] = language.strip()

        raw_style = synth_args.get("voice_color")
        requested_style = str(raw_style).strip() if raw_style is not None else ""
        voice_colors = details.get("voice_colors")
        valid_styles = {
            str(entry.get("name")).strip()
            for entry in voice_colors
            if isinstance(entry, dict) and entry.get("name")
        } if isinstance(voice_colors, list) else set()
        if requested_style and requested_style in valid_styles:
            metadata["voicebankStyle"] = requested_style
        else:
            default_style = str(details.get("default_voice_color") or "").strip()
            if default_style and default_style in valid_styles:
                metadata["voicebankStyle"] = default_style
        return metadata

    def _build_synthesis_audio_track_metadata(
        self,
        score: Dict[str, Any],
        synth_args: Dict[str, Any],
        *,
        score_summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return stable UI track metadata for a completed synthesis target.

        ``take_signature`` records the music this take is sung from, so the
        player can tell when a later score edit leaves the take out of date.
        """
        part_index = self._resolve_synthesize_part_index(
            score,
            part_id=synth_args.get("part_id"),
            part_index=synth_args.get("part_index"),
        )
        parts = score.get("parts")
        part: Dict[str, Any] = {}
        if isinstance(parts, list) and 0 <= part_index < len(parts):
            candidate = parts[part_index]
            if isinstance(candidate, dict):
                part = candidate
        part_id = str(part.get("part_id") or synth_args.get("part_id") or "").strip()
        part_name = str(part.get("part_name") or "").strip()
        label = part_name or (f"Part {part_id}" if part_id else f"Part {part_index + 1}")
        mode = "solfege" if synth_args.get("require_solfege_lyrics") is True else "lyrics"
        key = f"id:{part_id}:{mode}" if part_id else f"index:{part_index}:{mode}"
        summary_parts = (score_summary or {}).get("parts") or []
        take_signature = next(
            (
                summary_part.get("take_signature")
                for summary_part in summary_parts
                if isinstance(summary_part, dict)
                and part_id
                and str(summary_part.get("part_id") or "") == part_id
            ),
            None,
        )
        return {
            "key": key,
            "mode": mode,
            "label": label,
            "part_id": part_id or None,
            "part_index": part_index,
            "verse_number": self._score_selected_verse_number(score),
            "take_signature": take_signature,
        }

    async def _normalize_synthesize_voice_color(
        self,
        synth_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Use the voicebank default for omitted or invalid voice colors."""

        raw_voicebank = synth_args.get("voicebank")
        voicebank_id = str(raw_voicebank).strip() if raw_voicebank is not None else ""
        if not voicebank_id:
            voicebank_id = await self._resolve_voicebank()
        if not voicebank_id:
            updated = dict(synth_args)
            updated.pop("voice_color", None)
            return updated

        details_by_id = {
            str(entry.get("id")): entry
            for entry in await self._get_voicebank_details()
            if isinstance(entry, dict) and entry.get("id")
        }
        details = details_by_id.get(voicebank_id, {})
        if details.get("engine") in ("chimera","chimera_soulx"):
            return synth_args
        voice_colors = details.get("voice_colors")
        valid_styles = {
            str(entry.get("name")).strip()
            for entry in voice_colors
            if isinstance(entry, dict) and entry.get("name")
        } if isinstance(voice_colors, list) else set()

        requested_style = str(synth_args.get("voice_color") or "").strip()
        if requested_style and requested_style in valid_styles:
            return synth_args

        updated = dict(synth_args)
        updated.pop("voice_color", None)
        default_style = details.get("default_voice_color")
        has_default = isinstance(default_style, str) and default_style in valid_styles
        if has_default:
            updated["voice_color"] = default_style
        if requested_style:
            self._logger.warning(
                "synthesize_voice_color_dropped voicebank=%s requested=%s reason=%s%s",
                voicebank_id,
                requested_style,
                "no_voice_colors" if not valid_styles else "invalid_voice_color",
                f" replaced_with={default_style}" if has_default else "",
            )
        return updated

    async def _get_voicebank_details(self) -> List[Dict[str, Any]]:
        """Return cached voicebank metadata for LLM prompts."""
        if self._cached_voicebank_details is not None:
            return self._cached_voicebank_details
        details: List[Dict[str, Any]] = []
        try:
            voicebanks = await asyncio.to_thread(self._router.call_tool, "list_voicebanks", {})
        except Exception as exc:
            self._logger.warning("voicebank_list_failed error=%s", exc)
            self._cached_voicebank_details = details
            return details
        if isinstance(voicebanks, list):
            for entry in voicebanks:
                if not isinstance(entry, dict):
                    continue
                voicebank_id = entry.get("id")
                if not isinstance(voicebank_id, str) or not voicebank_id:
                    continue
                try:
                    info = await asyncio.to_thread(
                        self._router.call_tool, "get_voicebank_info", {"voicebank": voicebank_id}
                    )
                except Exception as exc:
                    self._logger.warning("voicebank_info_failed id=%s error=%s", voicebank_id, exc)
                    continue
                if not isinstance(info, dict):
                    continue
                if info.get("engine") == "chimera" and not self._chimera_dispatcher:
                    continue
                details.append(
                    {
                        "id": voicebank_id,
                        "name": info.get("name") or entry.get("name") or voicebank_id,
                        **(info if info.get("engine") in ("chimera","chimera_soulx") else {}),
                        "profile_gender": info.get("profile_gender"),
                        "supported_range": info.get("supported_range"),
                        "optimal_range": info.get("optimal_range"),
                        "supported_voice_types": info.get("supported_voice_types", []),
                        "supported_gender_presentations": info.get(
                            "supported_gender_presentations", []
                        ),
                        "selection_priority": info.get("selection_priority", 1000),
                        "languages": info.get("languages", []),
                        "language_details": info.get("language_details", {}),
                        "use_lang_id": bool(info.get("use_lang_id", False)),
                        "voice_colors": info.get("voice_colors", []),
                        "default_voice_color": info.get("default_voice_color"),
                        "synthesis_control_defaults": info.get("synthesis_control_defaults"),
                    }
                )
        self._cached_voicebank_details = details
        return details

    def _with_voicebank_enum(
        self, tools: List[Dict[str, Any]], voicebank_ids: List[str]
    ) -> List[Dict[str, Any]]:
        """Inject a voicebank enum into tool schemas that accept voicebank."""
        if not voicebank_ids:
            return tools
        from src.chimera.catalog import schema as native_schema, enabled
        singers = [row for row in (self._cached_voicebank_details or []) if row.get("engine") in ("chimera","chimera_soulx")]
        native = any(enabled(engine=row["engine"]) for row in singers)
        updated: List[Dict[str, Any]] = []
        for tool in tools:
            tool_copy = copy.deepcopy(tool)
            schema = tool_copy.get("inputSchema")
            if isinstance(schema, dict):
                props = schema.get("properties")
                if isinstance(props, dict) and isinstance(props.get("voicebank"), dict):
                    voicebank_schema = dict(props["voicebank"])
                    voicebank_schema["enum"] = voicebank_ids
                    props = dict(props)
                    props["voicebank"] = voicebank_schema
                    if native and tool.get("name") in {TOOL_PREPARE_SYNTHESIS_QUOTE, TOOL_SYNTHESIZE}:
                        props["chimera"] = native_schema(singers)
                    schema = dict(schema)
                    schema["properties"] = props
                    tool_copy["inputSchema"] = schema
                if isinstance(props, dict) and isinstance(props.get("request"), dict):
                    request_schema = dict(props["request"])
                    request_props = request_schema.get("properties")
                    if isinstance(request_props, dict) and isinstance(
                        request_props.get("voicebank"), dict
                    ):
                        voicebank_schema = dict(request_props["voicebank"])
                        voicebank_schema["enum"] = voicebank_ids
                        request_props = dict(request_props)
                        request_props["voicebank"] = voicebank_schema
                        if native:
                            request_props["chimera"] = native_schema(singers)
                        request_schema["properties"] = request_props
                        props = dict(props)
                        props["request"] = request_schema
                        schema = dict(schema)
                        schema["properties"] = props
                        tool_copy["inputSchema"] = schema
            updated.append(tool_copy)
        return updated

    async def _resolve_native_take(
        self, args, score, session_id, user_id, *, duration=None, summary=None, parent=False
    ):
        """Resolve only public choices. Private snapshots are always built on the server."""
        from src.api.voicebank_cache import get_manifest_voicebank_metadata
        from src.chimera.catalog import enabled, digest
        from src.chimera.engine import resolve_settings, score_digest

        if any(k in args for k in (
            "_chimera", "_projection", "chimera_plan", "engine", "pricingUnitSeconds",
            "pricingDigest", "pricingVersion", "dispatchRoute", "vocal_pricing_unit_seconds",
            "unitSeconds", "creditsReserved", "vocalPricingUnitSeconds",
        )):
            raise ValueError("Only public singer controls can be supplied")
        profile = get_manifest_voicebank_metadata(args.get("voicebank", ""))
        if profile.get("engine") not in ("chimera","chimera_soulx"):
            if "chimera" in args:
                raise ValueError("Choose a CHIMERA singer to use native controls")
            return None
        if (not enabled(sing_all=parent,engine=profile["engine"]) or not profile["enabled"]
                or (profile["engine"] == "chimera" and not self._chimera_dispatcher)):
            raise ValueError("CHIMERA singer or route unavailable")
        prior = None
        request = args.get("chimera", {})
        base_id = request.get("base_take_id") if isinstance(request, dict) else None
        if base_id:
            if not isinstance(base_id, str) or "/" in base_id or parent:
                raise ValueError("Invalid reference take")
            reference = await asyncio.to_thread(self._job_store.get_job, base_id)
            if (not reference or reference.get("userId") != user_id
                    or reference.get("sessionId") != session_id or reference.get("status") != "completed"):
                raise ValueError("Choose a completed take of your own")
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
            if (not reference.get("scoreId") or reference.get("scoreId") != snapshot.get("score_id")
                    or reference.get("scoreVersionNo") != (snapshot.get("current_score") or {}).get("version")):
                raise ValueError("Choose a reference take from this score version")
            prior = reference.get("chimeraPlan")
        if duration is None:
            from src.backend.synthesis_pricing import selected_score_duration
            duration = selected_score_duration(summary or {}, expand_repeats=bool(args.get("expand_repeats")))
        settings = resolve_settings(
            profile, args, prior=prior, duration=duration,
            limit=self._settings.synthesis_max_duration_seconds or 300,
        )
        if not parent:
            identity = digest([args.get("part_id"), args.get("language"), args.get("lyric_selection"),
                               bool(args.get("expand_repeats")), args["voicebank"], score_digest(score)])
            if base_id and (not prior or prior.get("identity") != identity):
                raise ValueError("Choose a compatible reference on this score and singer")
            settings["identity"] = identity
        if prior and (prior.get("profile") != settings["profile"] or prior.get("revision") != settings["revision"]):
            raise ValueError("Reference singer or controls have changed")
        return settings

    async def _quote_synthesis(
        self,
        call: ToolCall,
        *,
        session_id: str,
        user_id: str,
        user_email: str,
        current_score: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
        selected_explicit_verse_number: Optional[str],
        forced_voicebank_id: Optional[str],
        forced_language: Optional[str],
        expand_repeats: bool,
        score_player_takes: Optional[List[Dict[str, Any]]],
    ) -> "ToolExecutionResult":
        """Price one synthesis request and record it as the active quote.

        The prepare_synthesis_quote tool and a refused synthesize call both use
        this, so both return the same success and failure payloads.
        """
        requested = call.arguments.get("expand_repeats") if call.name == TOOL_PREPARE_SYNTHESIS_QUOTE else None
        if isinstance(requested, bool):
            expand_repeats = requested
        if expand_repeats and (score_summary or {}).get("repeat_expansion_available") is False:
            action_required = {
                "status": "action_required",
                "action": "repeat_expansion_unavailable",
                "code": "repeat_expansion_unavailable",
                "message": "This score's repeat marks can't be followed, so it can only be sung in written order.",
            }
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(action_required, sort_keys=True),
                action_required_payload=action_required,
                explicit_verse_number=selected_explicit_verse_number,
            )
        quote_args = self._without_ignored_synthesis_target_fields(
            call.arguments, session_id=session_id, tool=call.name
        )
        quote_args["expand_repeats"] = expand_repeats
        quote_args = self._canonicalize_active_synthesis_target(
            quote_args,
            current_score=current_score,
            score_summary=score_summary,
        )
        target_error = self._validate_active_synthesis_target(
            score_summary,
            part_id=quote_args.get("part_id"),
            part_index=quote_args.get("part_index"),
        )
        if target_error is not None:
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(target_error, sort_keys=True),
                action_required_payload=target_error,
                explicit_verse_number=selected_explicit_verse_number,
            )
        if self._tool_calls_require_verse_selection(
            [call],
            score=current_score,
            score_summary=score_summary,
            explicit_verse_number=selected_explicit_verse_number,
        ):
            action_required = self._build_verse_selection_required_action(
                score=current_score,
                score_summary=score_summary,
                tool_attempted=call.name,
                explicit_verse_number=selected_explicit_verse_number,
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(action_required, sort_keys=True),
                action_required_payload=action_required,
                explicit_verse_number=selected_explicit_verse_number,
            )
        quote_part_index = self._resolve_synthesize_part_index(
            current_score,
            score_summary=score_summary,
            part_id=quote_args.get("part_id"),
            part_index=quote_args.get("part_index"),
        )
        precheck = synthesize_preflight_action_required(
            current_score, part_index=quote_part_index
        )
        if precheck is not None:
            requested_verse = self._extract_call_requested_verse(call)
            selected_verse = self._score_selected_verse_number(current_score)
            if (
                requested_verse
                and selected_verse
                and requested_verse != selected_verse
            ):
                precheck = self._build_verse_change_requires_repreprocess_action(
                    score=current_score,
                    requested_verse_number=requested_verse,
                    selected_verse_number=selected_verse,
                    part_index=quote_part_index,
                    reparse_applied=False,
                    reparsed_selected_verse_number=None,
                )
            elif (
                isinstance(quote_args.get("lyric_selection"), dict)
                and current_score.get("selected_lyric_selection")
                != quote_args["lyric_selection"]
            ):
                precheck = {
                    **precheck,
                    "reason": "lyric_selection_requires_reparse_before_preprocess",
                    "message": (
                        "The requested lyric line is not loaded. Reparse the score "
                        "for that lyric selection first, then prepare the selected "
                        "singing line before requesting a quote."
                    ),
                }
            elif (precheck.get("diagnostics") or {}).get("has_lyric_sources_signal") is False:
                precheck = {
                    **precheck,
                    "reason": "complex_part_without_lyric_sources",
                    "message": (
                        "This part has multiple singing lines or chords, but the score has no "
                        "lyrics to copy into a prepared line. Add lyrics and upload the score "
                        "again, or choose a single-line part."
                    ),
                }
            # A rejected attempt must not leave a previous quote available for
            # confirmation after the user has changed the target or verse.
            await self._sessions.set_metadata(
                session_id, ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY, ""
            )
            await self._sessions.set_metadata(
                session_id, ACTIVE_SYNTHESIS_QUOTE_TURN_METADATA_KEY, ""
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(precheck, sort_keys=True),
                action_required_payload=precheck,
                explicit_verse_number=selected_explicit_verse_number,
            )
        quote_args = await self._apply_forced_voicebank(
            quote_args, forced_voicebank_id
        )
        # Validate after the forced selection may have replaced the value,
        # and before anything resolves against it, so language resolution
        # can trust the ID and both turns canonicalize identically.
        voicebank_error = await self._validate_requested_voicebank(quote_args)
        if voicebank_error is not None:
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(voicebank_error, sort_keys=True),
                action_required_payload=voicebank_error,
                explicit_verse_number=selected_explicit_verse_number,
            )
        language_resolution = await self._resolve_synthesis_language(
            current_score,
            quote_args,
            requested_language=forced_language,
        )
        if not language_resolution.is_supported:
            action_required = self._build_unsupported_language_action(
                language_resolution
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(action_required, sort_keys=True),
                action_required_payload=action_required,
                explicit_verse_number=selected_explicit_verse_number,
            )
        quote_args["voicebank"] = language_resolution.voicebank_id
        quote_args["language"] = language_resolution.selected_language
        quote_args = await self._normalize_synthesize_voice_color(quote_args)
        lyric_selection = quote_args.get("lyric_selection")
        if not self._is_complete_lyric_selection(lyric_selection):
            action_required = self._build_lyric_selection_required_action(
                current_score, score_summary, quote_args
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(action_required, sort_keys=True),
                action_required_payload=action_required,
                explicit_verse_number=selected_explicit_verse_number,
            )
        # The summary is required to map a derived/split-staff part_id
        # back to its active score index, exactly as synthesize does.
        # Without it a preprocessed target resolves to -1 and the user
        # could never obtain a quote for it.
        if not self._lyric_selection_belongs_to_part(
            score_summary, quote_part_index, lyric_selection
        ):
            action_required = self._build_lyric_selection_required_action(
                current_score, score_summary, quote_args
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(action_required, sort_keys=True),
                action_required_payload=action_required,
                explicit_verse_number=selected_explicit_verse_number,
            )
        # Selecting another lyric line reparses the score. Report it so the
        # response carries the new score instead of leaving the UI on the
        # old one until the confirmation turn.
        quote_reparsed = False
        if current_score.get("selected_lyric_selection") != lyric_selection:
            quote_reparsed = True
            reparsed_score = await self._reparse_score(
                session_id,
                part_id=None,
                part_index=None,
                verse_number=None,
                lyric_selection=lyric_selection,
                user_id=user_id,
            )
            if not isinstance(reparsed_score, dict):
                raise ValueError("Unable to select the requested lyric line.")
            current_score = reparsed_score
            refreshed = await self._sessions.get_snapshot(session_id, user_id)
            refreshed_summary = refreshed.get("score_summary")
            if isinstance(refreshed_summary, dict):
                score_summary = refreshed_summary
        if quote_args.get("require_solfege_lyrics", False):
            quote_args["solfege_pronunciation_patch"] = True
        quote_args = self._auto_enable_generated_solfege_pronunciation(
            quote_args,
            current_score=current_score,
        )
        # Before the render choices are hashed, so the quote and its
        # synthesize call bind the same assignments.
        quote_args = self._without_resolved_program_assignments(
            quote_args, score_summary, session_id=session_id
        )
        validated_summary, instrument_precheck = apply_llm_program_assignments(
            score_summary if isinstance(score_summary, dict) else {},
            quote_args.get("instrument_program_assignments"),
        )
        if instrument_precheck is not None:
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=json.dumps(instrument_precheck, sort_keys=True),
                action_required_payload=instrument_precheck,
                explicit_verse_number=selected_explicit_verse_number,
                session_state_changed=quote_reparsed,
            )
        from src.backend.credits import (
            create_synthesis_quote,
            get_instrumental_charge_state,
            get_synthesis_quote,
            instrumental_charge_scope,
        )
        from src.backend.synthesis_pricing import (
            estimate_synthesis_credits,
            score_has_instrumental_parts,
            selected_score_duration,
        )

        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        score_id = snapshot.get("score_id")
        current_score_snapshot = snapshot.get("current_score")
        score_version_no = (
            current_score_snapshot.get("version")
            if isinstance(current_score_snapshot, dict)
            else None
        )
        if not isinstance(score_id, str) or not score_id or not isinstance(score_version_no, int):
            raise ValueError("The current score identity is unavailable for quoting.")
        # Priced with the quote's assignments: a part that declares no
        # instrument is instrumental only if the LLM gave it a preset.
        has_instrumentals = score_has_instrumental_parts(validated_summary)
        charge_scope = instrumental_charge_scope(user_id, session_id, score_id)
        charge_required = (
            has_instrumentals
            and await asyncio.to_thread(get_instrumental_charge_state, charge_scope)
            != "paid"
        )
        duration_seconds = selected_score_duration(
            score_summary or {}, expand_repeats=expand_repeats
        )
        from src.chimera import catalog
        from src.chimera.engine import bind_price
        try:
            native = await self._resolve_native_take(
                quote_args, current_score, session_id, user_id, duration=duration_seconds)
        except ValueError as exc:
            await self._sessions.set_metadata(session_id, ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY, "")
            problem = {"status": "action_required", "action": "revise_singer", "message": str(exc)}
            return ToolExecutionResult(score=current_score, audio_response={"type":"chat_text","message":""},
                followup_prompt=json.dumps(problem), action_required_payload=problem,
                explicit_verse_number=selected_explicit_verse_number)
        estimate = estimate_synthesis_credits(
            **({"vocal_pricing_unit_seconds": catalog.unit(native["engine"])} if native else {}),
            vocal_duration_seconds=duration_seconds,
            vocal_part_id=str(quote_args.get("part_id") or "") or None,
            expand_repeats=expand_repeats,
            has_instrumental_parts=has_instrumentals,
            instrumental_charge_required=charge_required,
            instrumental_charge_scope=charge_scope,
        )
        if native:
            quote_args["_chimera"] = bind_price(native, duration_seconds, estimate.vocal_part_credits,
                item_id=quote_args["part_id"], instrumental=estimate.instrumental_credits)
        render_choices = self._synthesis_render_choices(
            quote_args, expand_repeats=expand_repeats
        )
        quote = await asyncio.to_thread(
            create_synthesis_quote,
            user_id=user_id,
            session_id=session_id,
            score_id=score_id,
            score_version_no=score_version_no,
            render_choices=render_choices,
            estimate={**estimate.to_dict(), **({"public_chimera":quote_args.get("chimera",{})} if native else {})},
            ui_voicebank_at_quote=forced_voicebank_id,
        )
        # The new quote replaces the one awaiting confirmation: the old one can
        # no longer be confirmed, and this one only once its reply presents it.
        files = snapshot.get("files") if isinstance(snapshot.get("files"), dict) else {}
        previous_quote_id = str(files.get(ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY) or "")
        changed_choices: Dict[str, Dict[str, Any]] = {}
        if previous_quote_id:
            try:
                previous_quote = await asyncio.to_thread(get_synthesis_quote, previous_quote_id)
            except Exception as exc:
                previous_quote = None
                self._logger.warning(
                    "synthesis_quote_previous_unavailable session=%s quote=%s error=%s",
                    session_id,
                    previous_quote_id,
                    exc,
                )
            if isinstance(previous_quote, dict):
                changed_choices = _changed_render_choices(
                    previous_quote.get("renderChoices"), render_choices
                )
            await self._sessions.set_metadata(
                session_id, ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY, ""
            )
            await self._sessions.set_metadata(
                session_id, ACTIVE_SYNTHESIS_QUOTE_TURN_METADATA_KEY, ""
            )
        available_credits: Optional[int] = None
        if not self._is_e2e_credit_bypass_enabled():
            from src.backend.credits import get_or_create_credits

            quote_credits = await asyncio.to_thread(
                get_or_create_credits, user_id, user_email
            )
            available_credits = quote_credits.available_balance
        quote_payload = {
            "status": "quote_ready",
            "quote_id": quote["quote_id"],
            "part_id": estimate.vocal_part_id,
            "vocal_duration_seconds": estimate.vocal_duration_seconds,
            "vocal_part_credits": estimate.vocal_part_credits,
            "instrumental_credits": estimate.instrumental_credits,
            "instrumental_pricing_expand_repeats": (
                estimate.instrumental_pricing_expand_repeats
            ),
            "instrumental_pricing_duration_seconds": (
                estimate.instrumental_pricing_duration_seconds
            ),
            "instrumental_already_generated": (
                estimate.has_instrumental_parts
                and not estimate.instrumental_charge_required
            ),
            "total_estimated_credits": estimate.total_estimated_credits,
            "estimate": estimate.to_dict(),
            "render_choices": {**{k:v for k,v in render_choices.items() if k != "chimera_plan"},
                               **({"chimera": quote_args.get("chimera", {})} if native else {})},
            **({"native_summary": {key: quote_args["_chimera"][key] for key in (
                "controls", "changes", "pricingUnitSeconds", "pitch_policy", "fit_template", "base_take_id"
            )}} if native else {}),
            "instruction": QUOTE_PRESENTATION_INSTRUCTION,
        }
        if changed_choices:
            quote_payload["changed_choices"] = changed_choices
        removed_takes = _score_player_takes_removed_by(
            score_player_takes,
            expand_repeats=expand_repeats,
            score_summary=score_summary,
        )
        if removed_takes:
            quote_payload["takes_removed_from_player"] = {"takes": removed_takes}
        if available_credits is not None:
            quote_payload["available_credits"] = available_credits
            quote_payload["balance_after"] = (
                available_credits - estimate.total_estimated_credits
            )
        return ToolExecutionResult(
            score=current_score,
            audio_response={"type": "chat_text", "message": ""},
            followup_prompt=json.dumps(quote_payload, sort_keys=True),
            followup_message_only=True,
            explicit_verse_number=selected_explicit_verse_number,
            session_state_changed=quote_reparsed,
            expand_repeats=expand_repeats,
            # The tool result reaches the model through a message-only
            # follow-up, so the id is remembered on the session: the
            # confirmation turn reads it from dynamic prompt context. Only once
            # that reply presents the quote, so an unseen quote is never offered
            # for confirmation.
            metadata_on_presented={
                ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY: str(quote["quote_id"]),
            },
        )

    async def _execute_tool_calls(
        self,
        session_id: str,
        score: Dict[str, Any],
        tool_calls: List[ToolCall],
        *,
        user_id: str,
        score_summary: Optional[Dict[str, Any]],
        user_email: str,
        explicit_verse_number: Optional[str],
        forced_voicebank_id: Optional[str] = None,
        forced_language: Optional[str] = None,
        expand_repeats: bool = False,
        score_player_takes: Optional[List[Dict[str, Any]]] = None,
        originating_turn_id: Optional[str] = None,
    ) -> "ToolExecutionResult":
        """Execute allowed tool calls and update session state."""
        current_score = score
        audio_response: Optional[Dict[str, Any]] = None
        reparse_completed_this_batch = False
        reparse_selected_verse: Optional[str] = None
        reparse_noop_this_batch = False
        selected_explicit_verse_number = explicit_verse_number
        if len(tool_calls) > 1:
            self._logger.warning(
                "multiple_tool_calls_blocked session=%s count=%s tools=%s",
                session_id,
                len(tool_calls),
                [call.name for call in tool_calls],
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={
                    "type": "chat_text",
                    "message": "",
                },
                followup_prompt=self._build_multiple_tool_calls_followup_prompt(tool_calls),
                followup_message_only=True,
                explicit_verse_number=selected_explicit_verse_number,
            )
        for call in tool_calls:
            await self._check_chat_turn_stopped()
            self._logger.debug(
                "mcp_call_args session=%s tool=%s arguments=%s",
                session_id,
                call.name,
                summarize_payload(call.arguments),
            )
            if call.name == TOOL_START_PREPROCESS_WORKFLOW:
                refusal = await self._preprocess_handoff_refusal(user_id, session_id)
                if refusal is not None:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(refusal, sort_keys=True),
                        action_required_payload=refusal,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                raise RuntimeError(
                    "Preprocess workflow handoff reached the generic executor without interception."
                )
            if call.name not in {
                TOOL_REPARSE,
                TOOL_PREPROCESS_VOICE_PARTS,
                TOOL_PREPARE_SYNTHESIS_QUOTE,
                TOOL_SYNTHESIZE,
                TOOL_ADD_SOLFEGE_VERSE,
                TOOL_MODIFY_SOLFEGE_SETTINGS,
                TOOL_REPLACE_BIRTHDAY_NAME,
                TOOL_OPEN_SING_ALL,
                TOOL_APP_HELP,
                TOOL_SET_REVERB,
            }:
                self._logger.warning("llm_tool_not_allowed tool=%s", call.name)
                continue
            if call.name == TOOL_APP_HELP:
                # Reads nothing and changes nothing, so it needs no score and runs during a
                # Sing All. The model words the answer from the topic's text.
                topic = call.arguments.get("topic")
                if topic == "reverb" and not self._settings.reverb_enabled:
                    payload: Dict[str, Any] = {"status": "not_available", "topic": topic}
                elif topic in APP_HELP:
                    self._logger.info("app_help topic=%s", topic)
                    payload = {"topic": topic, "help": APP_HELP[topic]}
                else:
                    self._logger.warning("app_help_unknown_topic topic=%s", topic)
                    payload = {"status": "unknown_topic", "topic": topic, "topics": list(APP_HELP)}
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": ""},
                    followup_prompt=json.dumps(payload, sort_keys=True, ensure_ascii=False),
                    followup_message_only=True,
                    explicit_verse_number=selected_explicit_verse_number,
                )
            if call.name == TOOL_SET_REVERB:
                return await self._set_reverb(
                    session_id, user_id, call.arguments, current_score, selected_explicit_verse_number)
            if call.name in {
                TOOL_REPARSE, TOOL_PREPROCESS_VOICE_PARTS, TOOL_PREPARE_SYNTHESIS_QUOTE,
                TOOL_SYNTHESIZE, TOOL_ADD_SOLFEGE_VERSE, TOOL_MODIFY_SOLFEGE_SETTINGS,
                TOOL_REPLACE_BIRTHDAY_NAME,
            } and self._settings.session_store == "firestore" and (
                reason := await self._song_block_reason(user_id, session_id)):
                refusal = {"status": "action_required", "reason": reason}
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": ""},
                    followup_prompt=json.dumps(refusal, sort_keys=True),
                    action_required_payload=refusal,
                    explicit_verse_number=selected_explicit_verse_number,
                )
            if call.name == TOOL_OPEN_SING_ALL:
                if not isinstance(score_summary, dict) or not score_summary.get("parts"):
                    self._logger.warning("sing_all_without_score")
                    continue
                user_record = await asyncio.to_thread(
                    lambda: get_firestore_client().collection("users").document(user_id).get().to_dict() or {}
                )
                result = open_sing_all_result(
                    call.arguments,
                    voicebanks=await self._get_voicebank_details(),
                    active_job_id=user_record.get("activeSingAllJobId"),
                )
                if result["status"] == "action_required":
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(result, sort_keys=True),
                        action_required_payload=result,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": "", "singAll": result["singAll"]},
                    explicit_verse_number=selected_explicit_verse_number,
                )
            if call.name == TOOL_REPLACE_BIRTHDAY_NAME:
                # Offered only for the Happy Birthday demo; the tool also checks the
                # score itself. It edits the score only: the LLM then presents a quote.
                snapshot = await self._sessions.get_snapshot(session_id, user_id)
                source_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
                output_path = self._sessions.session_dir(session_id) / f"score-name-{uuid.uuid4().hex}.xml"
                name_args = await self._apply_forced_voicebank(dict(call.arguments), forced_voicebank_id)
                if not name_args.get("voicebank"):
                    name_args["voicebank"] = await self._resolve_voicebank()
                voicebank_error = await self._validate_requested_voicebank(name_args)
                if voicebank_error is not None:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(voicebank_error, sort_keys=True),
                        action_required_payload=voicebank_error,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                active_score = (snapshot.get("current_score") or {}).get("score") or current_score
                result = await asyncio.to_thread(
                    self._router.call_tool,
                    TOOL_REPLACE_BIRTHDAY_NAME,
                    {
                        "source_musicxml_path": self._mcp_musicxml_path(source_path),
                        "output_musicxml_path": str(
                            output_path.relative_to(self._settings.project_root)
                        ),
                        "name": name_args.get("name"),
                        "sung_text": name_args.get("sung_text"),
                        "voicebank": name_args["voicebank"],
                        "selected_verse_number": active_score.get("selected_verse_number"),
                        "selected_lyric_selection": active_score.get("selected_lyric_selection"),
                    },
                )
                if not isinstance(result, dict):
                    raise ValueError("Invalid replace-birthday-name tool result.")
                if result.get("status") != "name_ready":
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(result, sort_keys=True),
                        action_required_payload=result,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                score_changed = not result.get("unchanged")
                if score_changed:
                    current_score, score_summary, _ = await self._persist_solfege_result(
                        session_id, result
                    )
                sung_text = result.get("sung_text")
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": ""},
                    followup_prompt=json.dumps(
                        {
                            "status": "name_ready",
                            "sung_text": sung_text,
                            "score_changed": score_changed,
                            "message": (
                                "The score now sings the name as written in sung_text. Call "
                                "prepare_synthesis_quote for the part the user asked for, or the "
                                "Alto if they named none, with the verse 1 lyric line. In the quote "
                                f"message, tell the user the name now reads \"{sung_text}\" in the "
                                "score preview and ask them to check it before confirming."
                            ),
                        },
                        sort_keys=True,
                    ),
                    explicit_verse_number=selected_explicit_verse_number,
                    session_state_changed=score_changed,
                )
            if call.name == TOOL_ADD_SOLFEGE_VERSE:
                snapshot = await self._sessions.get_snapshot(session_id, user_id)
                source_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
                output_path = self._sessions.session_dir(session_id) / f"score-solfege-{uuid.uuid4().hex}.xml"
                args = dict(call.arguments)
                args.pop("reason", None)
                args["source_musicxml_path"] = self._mcp_musicxml_path(source_path)
                args["output_musicxml_path"] = str(
                    output_path.relative_to(self._settings.project_root)
                )
                args["settings"] = dict(snapshot.get("solfege_settings") or {})
                result = await asyncio.to_thread(
                    self._router.call_tool, TOOL_ADD_SOLFEGE_VERSE, args
                )
                if not isinstance(result, dict):
                    raise ValueError("Invalid add-solfege tool result.")
                if result.get("status") != "ready":
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(result, sort_keys=True),
                        action_required_payload=result,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                # One call covers every listed part, so the score is saved once.
                added = bool(result.get("completed_targets"))
                if added:
                    current_score, score_summary, _ = await self._persist_solfege_result(
                        session_id, result
                    )
                    selected_explicit_verse_number = str(result["new_verse_number"])
                    await self._sessions.set_metadata(
                        session_id,
                        EXPLICIT_VERSE_METADATA_KEY,
                        selected_explicit_verse_number,
                    )
                line = lambda target: {
                    "part_id": target.get("part_id"),
                    "part_name": target.get("part_name"),
                    "lyric_selection": target.get("lyric_selection"),
                }
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": ""},
                    followup_prompt=json.dumps(
                        {
                            "status": "solfege_verses_ready",
                            "completed_targets": [line(t) for t in result.get("completed_targets") or []],
                            "already_present": [line(t) for t in result.get("already_present") or []],
                            "skipped": [
                                {
                                    "part_id": entry.get("part_id"),
                                    "code": entry.get("code"),
                                    "message": entry.get("message"),
                                }
                                for entry in result.get("skipped") or []
                            ],
                            "selected_verse_number": selected_explicit_verse_number,
                            "message": (
                                "completed_targets now have a generated solfege line, "
                                "already_present had one already, and skipped could not take "
                                "one. Tell the user which parts are in each group and why a "
                                "part was skipped. For a skipped part that needs preparing, "
                                "offer to prepare it instead of preparing it. Do not call "
                                "add_solfege_lyric_verse again for any part listed here. To "
                                "sing a part in solfege, use that part's lyric_selection."
                            ),
                        },
                        sort_keys=True,
                    ),
                    explicit_verse_number=selected_explicit_verse_number,
                    session_state_changed=added,
                )
            if call.name == TOOL_MODIFY_SOLFEGE_SETTINGS:
                snapshot = await self._sessions.get_snapshot(session_id, user_id)
                result = await self._apply_solfege_settings_change(
                    session_id,
                    snapshot=snapshot,
                    user_id=user_id,
                    desired=call.arguments,
                )
                current_score_payload = result.get("current_score")
                if isinstance(current_score_payload, dict) and isinstance(
                    current_score_payload.get("score"), dict
                ):
                    current_score = current_score_payload["score"]
                return ToolExecutionResult(
                    score=current_score,
                    audio_response={"type": "chat_text", "message": ""},
                    followup_prompt=json.dumps(
                        {
                            "status": "solfege_settings_updated",
                            "settings": result.get("settings"),
                            "updated_generated_verses": result.get("updated_generated_verses"),
                        },
                        sort_keys=True,
                    ),
                    explicit_verse_number=selected_explicit_verse_number,
                    session_state_changed=True,
                )
            if call.name == "reparse":
                if self._tool_calls_require_verse_selection(
                    [call],
                    score=current_score,
                    score_summary=score_summary,
                    explicit_verse_number=selected_explicit_verse_number,
                ):
                    action_required = self._build_verse_selection_required_action(
                        score=current_score,
                        score_summary=score_summary,
                        tool_attempted=call.name,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                reparse_part_id = call.arguments.get("part_id")
                reparse_part_index = call.arguments.get("part_index")
                reparse_verse_number = call.arguments.get("verse_number")
                normalized_reparse_verse = self._normalize_verse_number(reparse_verse_number)
                if self._is_reparse_noop(
                    current_score,
                    part_id=reparse_part_id,
                    part_index=reparse_part_index,
                    verse_number=reparse_verse_number,
                ):
                    reparse_completed_this_batch = True
                    reparse_noop_this_batch = True
                    reparse_selected_verse = self._score_selected_verse_number(current_score)
                    if normalized_reparse_verse:
                        selected_explicit_verse_number = normalized_reparse_verse
                        await self._sessions.set_metadata(
                            session_id,
                            EXPLICIT_VERSE_METADATA_KEY,
                            normalized_reparse_verse,
                        )
                    self._logger.info(
                        "reparse_noop session=%s selected_verse=%s requested_verse=%s",
                        session_id,
                        reparse_selected_verse,
                        self._normalize_verse_number(reparse_verse_number),
                    )
                    continue
                reparsed_score = await self._reparse_score(
                    session_id,
                    part_id=reparse_part_id,
                    part_index=reparse_part_index,
                    verse_number=reparse_verse_number,
                    user_id=user_id,
                )
                if isinstance(reparsed_score, dict):
                    current_score = reparsed_score
                    reparse_completed_this_batch = True
                    reparse_selected_verse = self._score_selected_verse_number(current_score)
                    if normalized_reparse_verse:
                        selected_explicit_verse_number = normalized_reparse_verse
                        await self._sessions.set_metadata(
                            session_id,
                            EXPLICIT_VERSE_METADATA_KEY,
                            normalized_reparse_verse,
                        )
                    self._logger.info(
                        "reparse_ready session=%s selected_verse=%s",
                        session_id,
                        reparse_selected_verse,
                    )
                else:
                    followup_prompt = json.dumps(
                        {
                            "error": {
                                "type": "reparse_failed",
                                "message": (
                                    "Unable to reparse the current score context. "
                                    "Please retry reparse with a valid part/verse selection."
                                ),
                            }
                        },
                        sort_keys=True,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=followup_prompt,
                    )
                continue
            if call.name == "preprocess_voice_parts":
                if self._tool_calls_require_verse_selection(
                    [call],
                    score=current_score,
                    score_summary=score_summary,
                    explicit_verse_number=selected_explicit_verse_number,
                ):
                    action_required = self._build_verse_selection_required_action(
                        score=current_score,
                        score_summary=score_summary,
                        tool_attempted=call.name,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                preprocess_args = dict(call.arguments)
                requested_plan = self._extract_preprocess_plan(preprocess_args)
                if requested_plan is not None:
                    # Keep only the latest attempted preprocess plan in prompt context.
                    await self._sessions.set_last_preprocess_plan(
                        session_id, requested_plan
                    )
                try:
                    preprocess_score = await self._resolve_preprocess_score(
                        session_id,
                        user_id=user_id,
                    )
                except ValueError as exc:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": str(exc)},
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                preprocess_args["score"] = preprocess_score
                self._logger.info("mcp_call tool=preprocess_voice_parts session=%s", session_id)
                await self._raise_if_preprocess_stopped()
                result = await asyncio.to_thread(
                    self._router.call_tool, "preprocess_voice_parts", preprocess_args
                )
                if not isinstance(result, dict):
                    continue
                self._logger.debug(
                    "preprocess_result session=%s result=%s",
                    session_id,
                    summarize_payload(result),
                )
                if result.get("status") == "error":
                    # Not a plan problem (e.g. the MusicXML could not be written), so a
                    # repair attempt would fail the same way. Fail the job without
                    # saving a score version.
                    self._logger.error(
                        "preprocess_tool_error session=%s action=%s message=%s",
                        session_id,
                        result.get("action"),
                        result.get("message"),
                    )
                    raise PreprocessToolError(
                        f"preprocess_voice_parts failed: {result.get('action')}: "
                        f"{result.get('message')}"
                    )
                if result.get("status") in {"ready", "ready_with_warnings"} and isinstance(
                    result.get("score"), dict
                ):
                    preprocess_execution = _preprocess_execution_record(result)
                    current_score = self._mark_review_pending(result["score"], result)
                    await self._activate_preprocessed_score(
                        session_id,
                        current_score,
                        modified_musicxml_path=result.get("modified_musicxml_path"),
                    )
                    mapping_context = self._build_preprocess_mapping_context(
                        current_score,
                        score_summary=score_summary,
                    )
                    self._logger.info(
                        "preprocess_ready session=%s status=%s derived_targets=%s",
                        session_id,
                        result.get("status"),
                        self._summarize_derived_targets(mapping_context),
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response=None,
                        followup_prompt=json.dumps(
                            _without_execution_plan(result), sort_keys=True
                        ),
                        review_required=True,
                        preprocess_execution=preprocess_execution,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                if result.get("status") == "action_required":
                    self._logger.info(
                        "preprocess_action_required session=%s reason=%s failed_rules=%s diagnostics=%s",
                        session_id,
                        result.get("reason"),
                        result.get("failed_validation_rules"),
                        summarize_payload(result.get("diagnostics")),
                    )
                    if result.get("action") == "plan_lint_failed":
                        self._logger.debug(
                            "preprocess_plan_lint_failed session=%s lint_findings=%s",
                            session_id,
                            json.dumps(result.get("lint_findings", []), ensure_ascii=True, sort_keys=True),
                        )
                    preprocess_execution = _preprocess_execution_record(result)
                    review_materialization = result.pop("review_materialization", None)
                    followup_prompt = json.dumps(_without_execution_plan(result), sort_keys=True)
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=followup_prompt,
                        action_required_payload=result,
                        review_materialization=review_materialization,
                        preprocess_execution=preprocess_execution,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                continue
            if call.name == TOOL_PREPARE_SYNTHESIS_QUOTE:
                return await self._quote_synthesis(
                    call,
                    session_id=session_id,
                    user_id=user_id,
                    user_email=user_email,
                    current_score=current_score,
                    score_summary=score_summary,
                    selected_explicit_verse_number=selected_explicit_verse_number,
                    forced_voicebank_id=forced_voicebank_id,
                    forced_language=forced_language,
                    expand_repeats=expand_repeats,
                    score_player_takes=score_player_takes,
                )
            if call.name == "synthesize":
                synth_args = self._without_ignored_synthesis_target_fields(
                    call.arguments, session_id=session_id, tool=call.name
                )
                # This is a UI-selected render option, not a notation edit or
                # an LLM decision. It must override any tool-call default.
                synth_args["expand_repeats"] = expand_repeats
                synth_args = self._canonicalize_active_synthesis_target(
                    synth_args,
                    current_score=current_score,
                    score_summary=score_summary,
                )
                target_error = self._validate_active_synthesis_target(
                    score_summary,
                    part_id=synth_args.get("part_id"),
                    part_index=synth_args.get("part_index"),
                )
                if target_error is not None:
                    self._logger.warning(
                        "synthesize_target_invalid session=%s diagnostics=%s",
                        session_id,
                        summarize_payload(target_error.get("diagnostics")),
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={
                            "type": "chat_error",
                            "message": str(target_error["message"]),
                        },
                        action_required_payload=target_error,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                resolved_part_index = self._resolve_synthesize_part_index(
                    current_score,
                    score_summary=score_summary,
                    part_id=synth_args.get("part_id"),
                    part_index=None,
                )
                if resolved_part_index < 0:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={
                            "type": "chat_error",
                            "message": "The selected score part is unavailable for synthesis.",
                        },
                        action_required_payload={
                            "status": "action_required",
                            "action": "target_not_found",
                            "code": "target_not_found",
                            "message": "The selected score part is unavailable for synthesis.",
                        },
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                # Public tool arguments remain identified by part_id. The execution
                # layer receives this resolved index because it operates on the
                # active score representation, which can retain raw MusicXML IDs.
                synth_args["part_index"] = resolved_part_index
                if self._tool_calls_require_verse_selection(
                    [call],
                    score=current_score,
                    score_summary=score_summary,
                    explicit_verse_number=selected_explicit_verse_number,
                ):
                    action_required = self._build_verse_selection_required_action(
                        score=current_score,
                        score_summary=score_summary,
                        tool_attempted=call.name,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                if self._score_has_review_pending(current_score):
                    # Review progression is LLM-driven; synth tool call implies user-approved proceed.
                    current_score = self._clear_review_pending(current_score)
                    await self._sessions.set_score(session_id, current_score)
                if not self._is_e2e_credit_bypass_enabled():
                    # Check for overdraft before even starting.
                    from src.backend.credits import get_or_create_credits, reserve_credits

                    user_credits = get_or_create_credits(user_id, user_email)
                    if user_credits.overdrafted:
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={
                                "type": "chat_text",
                                "message": backend_message("account.locked_negative_balance"),
                            },
                            explicit_verse_number=selected_explicit_verse_number,
                        )
                    if user_credits.is_expired:
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={
                                "type": "chat_text",
                                "message": backend_message("account.free_trial_expired"),
                            },
                            explicit_verse_number=selected_explicit_verse_number,
                        )

                # Launch an async synthesis job.
                synth_args = await self._apply_forced_voicebank(
                    synth_args, forced_voicebank_id
                )
                # Validate after the forced selection may have replaced the value,
                # and before anything resolves against it, so language resolution
                # can trust the ID and both turns canonicalize identically.
                voicebank_error = await self._validate_requested_voicebank(synth_args)
                if voicebank_error is not None:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(voicebank_error, sort_keys=True),
                        action_required_payload=voicebank_error,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                language_resolution = await self._resolve_synthesis_language(
                    current_score,
                    synth_args,
                    requested_language=forced_language,
                )
                if not language_resolution.is_supported:
                    action_required = self._build_unsupported_language_action(
                        language_resolution,
                    )
                    self._logger.info(
                        "language_unsupported session=%s selected=%s source=%s voicebank=%s available=%s reason=%s",
                        session_id,
                        language_resolution.selected_language,
                        language_resolution.source,
                        language_resolution.voicebank_id,
                        list(language_resolution.available_languages),
                        language_resolution.unsupported_reason,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                synth_args["voicebank"] = language_resolution.voicebank_id
                synth_args["language"] = language_resolution.selected_language
                self._logger.info(
                    "language_resolution session=%s selected=%s source=%s voicebank=%s available=%s",
                    session_id,
                    language_resolution.selected_language,
                    language_resolution.source,
                    language_resolution.voicebank_id,
                    list(language_resolution.available_languages),
                )
                synth_args = await self._normalize_synthesize_voice_color(synth_args)
                synth_args.pop("score", None)
                lyric_selection = synth_args.get("lyric_selection")
                if not self._is_complete_lyric_selection(lyric_selection):
                    action_required = self._build_lyric_selection_required_action(
                        current_score,
                        score_summary,
                        synth_args,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                selection_part_index = self._resolve_synthesize_part_index(
                    current_score,
                    part_id=synth_args.get("part_id"),
                    part_index=synth_args.get("part_index"),
                )
                # A preceding add-solfege tool call persists a new summary while
                # the current follow-up workflow may still hold its old snapshot.
                # Resolve against the authoritative session summary before asking
                # the LLM to choose again.
                if not self._lyric_selection_belongs_to_part(
                    score_summary, selection_part_index, lyric_selection
                ):
                    refreshed = await self._sessions.get_snapshot(session_id, user_id)
                    refreshed_summary = refreshed.get("score_summary")
                    if isinstance(refreshed_summary, dict):
                        score_summary = refreshed_summary
                if not self._lyric_selection_belongs_to_part(
                    score_summary, selection_part_index, lyric_selection
                ):
                    action_required = self._build_lyric_selection_required_action(
                        current_score,
                        score_summary,
                        synth_args,
                    )
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(action_required, sort_keys=True),
                        action_required_payload=action_required,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                synth_args.pop("verse_number", None)
                if current_score.get("selected_lyric_selection") != lyric_selection:
                    reparsed_score = await self._reparse_score(
                        session_id,
                        part_id=None,
                        part_index=None,
                        verse_number=None,
                        lyric_selection=lyric_selection,
                        user_id=user_id,
                    )
                    if not isinstance(reparsed_score, dict):
                        raise ValueError("Unable to select the requested lyric line.")
                    current_score = reparsed_score
                    refreshed = await self._sessions.get_snapshot(session_id, user_id)
                    refreshed_summary = refreshed.get("score_summary")
                    score_summary = (
                        refreshed_summary if isinstance(refreshed_summary, dict) else score_summary
                    )
                selected_explicit_verse_number = str(lyric_selection["number"])
                require_solfege_lyrics = synth_args.get("require_solfege_lyrics", False)
                if not isinstance(require_solfege_lyrics, bool):
                    raise ValueError("require_solfege_lyrics must be a boolean.")
                if require_solfege_lyrics:
                    synth_args["solfege_pronunciation_patch"] = True
                synth_args = self._auto_enable_generated_solfege_pronunciation(
                    synth_args,
                    current_score=current_score,
                )
                mapping_context = self._build_preprocess_mapping_context(
                    current_score,
                    score_summary=score_summary,
                )
                self._logger.info(
                    "synthesize_request session=%s args=%s derived_targets=%s",
                    session_id,
                    summarize_payload(synth_args),
                    self._summarize_derived_targets(mapping_context),
                )

                # Missing GM programs are an LLM-planning concern, never a
                # backend inference heuristic. Validate the assignments before
                # any credit reservation or deferred MIDI/audio generation.
                synth_args = self._without_resolved_program_assignments(
                    synth_args, score_summary, session_id=session_id
                )
                updated_summary, instrument_precheck = apply_llm_program_assignments(
                    score_summary if isinstance(score_summary, dict) else {},
                    synth_args.get("instrument_program_assignments"),
                )
                if instrument_precheck is not None:
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=json.dumps(instrument_precheck, sort_keys=True),
                        action_required_payload=instrument_precheck,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                if updated_summary != score_summary:
                    score_summary = updated_summary
                    await self._sessions.set_score_summary(session_id, updated_summary)

                # Stateless precheck: block complex raw parts before reserving credits.
                precheck_part_index = self._resolve_synthesize_part_index(
                    current_score,
                    part_id=synth_args.get("part_id"),
                    part_index=synth_args.get("part_index"),
                )
                precheck_kwargs: Dict[str, Any] = {"part_index": precheck_part_index}
                if require_solfege_lyrics:
                    precheck_kwargs["require_solfege_lyrics"] = True
                precheck = synthesize_preflight_action_required(current_score, **precheck_kwargs)
                if precheck is not None:
                    self._logger.info(
                        "synthesize_precheck_action_required session=%s part_index=%s reason=%s failed_rules=%s diagnostics=%s",
                        session_id,
                        precheck_part_index,
                        precheck.get("reason"),
                        precheck.get("failed_validation_rules"),
                        summarize_payload(precheck.get("diagnostics")),
                    )
                    followup_prompt = json.dumps(precheck, sort_keys=True)
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={"type": "chat_text", "message": ""},
                        followup_prompt=followup_prompt,
                        explicit_verse_number=selected_explicit_verse_number,
                    )
                
                job_id = uuid.uuid4().hex
                billing_components: List[str] = ["vocal"]
                try:
                    native = await self._resolve_native_take(
                        {**synth_args, "expand_repeats": expand_repeats}, current_score, session_id, user_id,
                        summary=score_summary)
                except ValueError as exc:
                    problem = {"status":"action_required", "action":"revise_singer", "message":str(exc)}
                    return ToolExecutionResult(score=current_score, audio_response={"type":"chat_text","message":""},
                        followup_prompt=json.dumps(problem), action_required_payload=problem,
                        explicit_verse_number=selected_explicit_verse_number)
                if native:
                    from src.chimera.engine import bind_price
                    synth_args["_chimera"] = bind_price(native, 0, 0, item_id=synth_args["part_id"])
                if not self._is_e2e_credit_bypass_enabled():
                    from src.backend.credits import (
                        canonical_render_choices_hash,
                        get_synthesis_quote,
                    )

                    quote_id = synth_args.get("quote_id")
                    quote = (
                        await asyncio.to_thread(get_synthesis_quote, quote_id)
                        if isinstance(quote_id, str) and quote_id
                        else None
                    )
                    billing_snapshot = await self._sessions.get_snapshot(session_id, user_id)
                    current_billing_score = billing_snapshot.get("current_score")
                    current_score_version = (
                        current_billing_score.get("version")
                        if isinstance(current_billing_score, dict)
                        else None
                    )
                    if native and quote:
                        from src.chimera.engine import bind_price
                        synth_args["_chimera"] = bind_price(native, quote.get("vocalDurationSeconds",0),
                            quote.get("vocalPartCredits"), item_id=synth_args["part_id"],
                            instrumental=quote.get("instrumentalCredits"))
                    render_choices = self._synthesis_render_choices(
                        synth_args, expand_repeats=expand_repeats
                    )
                    render_choices_hash = canonical_render_choices_hash(render_choices)
                    quote_expires_at = quote.get("expiresAt") if isinstance(quote, dict) else None
                    # A confirmed override suppresses the UI substitution in
                    # _apply_forced_voicebank, so the hash compares the model's value
                    # against its own quote and always agrees. That leaves the binding
                    # blind to a voice the user picked after the price was presented.
                    # Comparing the quote's voice against the UI cannot work either:
                    # accepting a suggested voice legitimately leaves them different.
                    # Compare the selection recorded at quote time against the
                    # selection now, and only when the new one disagrees.
                    from src.backend.credits import ui_voicebank_conflicts_with_quote

                    ui_voicebank_changed = ui_voicebank_conflicts_with_quote(
                        quote, forced_voicebank_id
                    )
                    # Consent is enforced here, not only in the prompt: only the
                    # quote the user was shown can be confirmed, and only by a
                    # turn after the one that showed it.
                    billing_files = (
                        billing_snapshot.get("files")
                        if isinstance(billing_snapshot.get("files"), dict)
                        else {}
                    )
                    presented_quote_id = str(
                        billing_files.get(ACTIVE_SYNTHESIS_QUOTE_METADATA_KEY) or ""
                    )
                    presented_turn_id = str(
                        billing_files.get(ACTIVE_SYNTHESIS_QUOTE_TURN_METADATA_KEY) or ""
                    )
                    consent_problem: Optional[str] = None
                    if not presented_quote_id or presented_quote_id != quote_id:
                        consent_problem = "quote_not_presented"
                    elif (
                        presented_turn_id
                        and originating_turn_id
                        and presented_turn_id == str(originating_turn_id)
                    ):
                        consent_problem = "quote_presented_this_turn"
                    quote_matches = bool(
                        not ui_voicebank_changed
                        and isinstance(quote, dict)
                        and quote.get("userId") == user_id
                        and quote.get("sessionId") == session_id
                        and quote.get("scoreId") == billing_snapshot.get("score_id")
                        and quote.get("scoreVersionNo") == current_score_version
                        and quote.get("renderChoicesHash") == render_choices_hash
                        and (not native or (
                            quote.get("renderChoices", {}).get("chimera_plan", {}).get("pricingDigest")
                            == synth_args["_chimera"]["pricingDigest"]
                        ))
                        and quote.get("status") == "quoted"
                        and (
                            not isinstance(quote_expires_at, datetime)
                            or quote_expires_at > datetime.now(timezone.utc)
                        )
                    )
                    quote_valid = quote_matches and consent_problem is None
                    if not quote_valid:
                        action_required = {
                            "status": "action_required",
                            "action": "synthesis_quote_refresh_required",
                            "message": backend_message(
                                "synthesis.quote_refresh_required"
                            ),
                            # A quote that is wrong in itself says so; a valid one
                            # can still lack consent.
                            "reason": consent_problem
                            if quote_matches
                            else self._synthesis_quote_mismatch_reason(
                                quote,
                                user_id=user_id,
                                session_id=session_id,
                                score_id=billing_snapshot.get("score_id"),
                                score_version_no=current_score_version,
                                render_choices_hash=render_choices_hash,
                                ui_voicebank_changed=ui_voicebank_changed,
                            ),
                        }
                        # Price the request here, with the quote tool's own code, and
                        # nest its result as-is: the reply then sees why the old
                        # price no longer applied together with the new quote, or
                        # with why none could be made. A failed quote is final for
                        # this turn, so the follow-up allows no tool call that could
                        # retry it in a loop.
                        requote = await self._quote_synthesis(
                            ToolCall(
                                name=TOOL_PREPARE_SYNTHESIS_QUOTE,
                                arguments={
                                    key: value
                                    for key, value in call.arguments.items()
                                    # The override only vouches for the old quote's voice.
                                    # On confirmation the UI repeat order is authoritative,
                                    # not a stale synthesize argument.
                                    if key not in {"quote_id", "confirmed_voicebank_override", "expand_repeats"}
                                },
                            ),
                            session_id=session_id,
                            user_id=user_id,
                            user_email=user_email,
                            current_score=current_score,
                            score_summary=score_summary,
                            selected_explicit_verse_number=selected_explicit_verse_number,
                            forced_voicebank_id=forced_voicebank_id,
                            forced_language=forced_language,
                            expand_repeats=expand_repeats,
                            score_player_takes=score_player_takes,
                        )
                        new_quote = json.loads(requote.followup_prompt or "{}")
                        action_required["quote"] = new_quote
                        quoted = new_quote.get("status") == "quote_ready"
                        if quoted:
                            changed = _changed_render_choices(
                                quote.get("renderChoices") if isinstance(quote, dict) else None,
                                new_quote.get("render_choices"),
                            )
                            if changed:
                                action_required["changed_choices"] = changed
                        self._logger.info(
                            "synthesis_quote_refresh_required session=%s reason=%s "
                            "changed_choices=%s requoted=%s",
                            session_id,
                            action_required["reason"],
                            ",".join(sorted(action_required.get("changed_choices") or [])),
                            quoted,
                        )
                        return ToolExecutionResult(
                            score=requote.score,
                            audio_response={"type": "chat_text", "message": ""},
                            followup_prompt=json.dumps(action_required, sort_keys=True),
                            followup_message_only=True,
                            action_required_payload=action_required,
                            explicit_verse_number=selected_explicit_verse_number,
                            session_state_changed=requote.session_state_changed,
                            metadata_on_presented=requote.metadata_on_presented,
                        )
                    est_credits = int(quote.get("totalEstimatedCredits", 0) or 0)
                    billing_components = [
                        str(item) for item in (quote.get("billingComponents") or ["vocal"])
                    ]
                    reserve_result = await retry_credit_op(
                        reserve_credits,
                        user_id,
                        job_id,
                        est_credits,
                        self._settings.session_ttl_seconds,
                        session_id=session_id,
                        job_kind="synthesis",
                        score_id=billing_snapshot.get("score_id"),
                        score_version_no=current_score_version,
                        quote_id=quote_id,
                        render_choices_hash=render_choices_hash,
                        billing_components=billing_components,
                        **({"pricing_unit_seconds": synth_args["_chimera"]["pricingUnitSeconds"]} if native else {}),
                        vocal_estimated_credits=int(quote.get("vocalPartCredits", 0) or 0),
                        instrumental_estimated_credits=int(
                            quote.get("instrumentalCredits", 0) or 0
                        ),
                        instrumental_charge_scope_value=quote.get("instrumentalChargeScope"),
                        max_attempts=self._settings.credit_retry_max_attempts,
                        base_delay=self._settings.credit_retry_base_delay_seconds,
                    )
                    if reserve_result.status in {"insufficient_balance", "overdrafted"}:
                        vocal_part_credits = int(quote.get("vocalPartCredits", 0) or 0)
                        instrumental_credits = int(
                            quote.get("instrumentalCredits", 0) or 0
                        )
                        credit_message = backend_message(
                            (
                                "account.insufficient_credits_with_instrumentals"
                                if instrumental_credits
                                else "account.insufficient_credits"
                            ),
                            estimated_credits=est_credits,
                            available_credits=user_credits.available_balance,
                            **(
                                {
                                    "vocal_part_credits": vocal_part_credits,
                                    "instrumental_credits": instrumental_credits,
                                }
                                if instrumental_credits
                                else {}
                            ),
                        )
                        action_required = {
                            "status": "action_required",
                            "action": "insufficient_credits",
                            "error": {
                                "type": "insufficient_credits",
                                "message": credit_message,
                            },
                            "estimated_credits": est_credits,
                            "estimated_breakdown": {
                                "vocal_part_credits": vocal_part_credits,
                                "instrumental_credits": instrumental_credits,
                                "total_credits": est_credits,
                            },
                            "available_credits": user_credits.available_balance,
                            "allowed_next_actions": [
                                "add_more_credits",
                                "upload_another_shorter_song",
                            ],
                        }
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={"type": "chat_text", "message": ""},
                            followup_prompt=json.dumps(action_required, sort_keys=True),
                            followup_message_only=True,
                            action_required_payload=action_required,
                            explicit_verse_number=selected_explicit_verse_number,
                        )
                    if reserve_result.status == "expired":
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={
                                "type": "chat_text",
                                "message": backend_message("account.free_trial_expired"),
                            },
                            explicit_verse_number=selected_explicit_verse_number,
                        )
                    if reserve_result.status not in {"reserved", "reservation_exists"}:
                        self._logger.error(
                            "credit_reservation_failed session=%s job=%s status=%s",
                            session_id,
                            job_id,
                            reserve_result.status,
                        )
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={
                                "type": "chat_text",
                                "message": backend_message("billing.setup_failed_retry"),
                            },
                            explicit_verse_number=selected_explicit_verse_number,
                        )
                synth_args.pop("quote_id", None)
                try:
                    audio_response = await self._start_synthesis_job(
                        session_id,
                        current_score,
                        synth_args,
                        user_id=user_id,
                        user_email=user_email,
                        job_id=job_id,
                        billing_components=billing_components,
                        originating_turn_id=originating_turn_id,
                    )
                except Exception as exc:
                    if self._is_e2e_credit_bypass_enabled():
                        self._logger.exception(
                            "synthesis_job_start_failed session=%s job=%s error=%s",
                            session_id,
                            job_id,
                            exc,
                        )
                        return ToolExecutionResult(
                            score=current_score,
                            audio_response={
                                "type": "chat_text",
                                "message": backend_message("job.start_failed_retry"),
                            },
                            explicit_verse_number=selected_explicit_verse_number,
                        )
                    from src.backend.credits import (
                        mark_reservation_reconciliation_required,
                    )

                    release_result = await retry_credit_op(
                        self._release_credits_with_retry_fault_injection,
                        user_id,
                        job_id,
                        max_attempts=self._settings.credit_retry_max_attempts,
                        base_delay=self._settings.credit_retry_base_delay_seconds,
                    )
                    self._logger.exception(
                        "synthesis_job_start_failed session=%s job=%s error=%s",
                        session_id,
                        job_id,
                        exc,
                    )
                    if not self._release_result_allows_terminal_status(release_result.status):
                        await asyncio.to_thread(
                            mark_reservation_reconciliation_required,
                            user_id,
                            job_id,
                            last_error="start_synthesis_job_failed",
                            last_error_message=str(exc),
                        )
                        message = backend_message(
                            "job.start_failed_billing_rollback_pending"
                        )
                    else:
                        message = backend_message("job.start_failed_retry")
                    return ToolExecutionResult(
                        score=current_score,
                        audio_response={
                            "type": "chat_text",
                            "message": message,
                        },
                        explicit_verse_number=selected_explicit_verse_number,
                    )
        # If a reparse succeeded but no downstream tool produced a terminal response in this
        # batch, issue one internal follow-up LLM turn with refreshed score context and let
        # the model decide whether to synthesize directly or preprocess for the new verse.
        if reparse_completed_this_batch and audio_response is None:
            reparse_prompt = json.dumps(
                {
                    "status": "reparse_ready",
                    "message": (
                        (
                            "Requested verse already matches current score context. "
                            "Reparse was skipped. "
                        )
                        if reparse_noop_this_batch
                        else "Score context has been reparsed for the requested verse. "
                    ),
                    "selected_verse_number": reparse_selected_verse,
                },
                sort_keys=True,
            )
            return ToolExecutionResult(
                score=current_score,
                audio_response={"type": "chat_text", "message": ""},
                followup_prompt=reparse_prompt,
                explicit_verse_number=selected_explicit_verse_number,
            )
        return ToolExecutionResult(
            score=current_score,
            audio_response=audio_response,
            explicit_verse_number=selected_explicit_verse_number,
            # MIDI metadata is added during synthesis so the response can
            # immediately initialise instrumental playback in the client.
            session_state_changed=audio_response is not None,
        )

    async def instrumental_midi_signature(
        self,
        session_id: str,
        *,
        user_id: Optional[str],
        score_id: Optional[str],
        score_summary: Optional[Dict[str, Any]],
        musicxml_path: Optional[Path] = None,
        staff_drums: bool = True,
    ) -> str:
        """Return the source signature of the session's instrumental MIDI."""
        return await current_midi_signature(
            self._sessions,
            session_id,
            user_id=user_id,
            score_id=score_id,
            score_summary=score_summary,
            musicxml_path=musicxml_path,
            staff_drums=staff_drums,
        )

    async def _ensure_instrumental_midi_artifacts(
        self,
        session_id: str,
        *,
        score_summary: Optional[Dict[str, Any]],
        user_id: Optional[str],
        job_id: str,
    ) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Prepare MIDI for the current score content without publishing an unpaid success."""
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        current_score = snapshot.get("current_score")
        version = (
            int(current_score.get("version") or 0)
            if isinstance(current_score, dict)
            else 0
        )
        if version <= 0:
            return score_summary, None

        files = snapshot.get("files")
        files = files if isinstance(files, dict) else {}
        persisted_summary = snapshot.get("score_summary")
        summary = (
            dict(persisted_summary)
            if isinstance(persisted_summary, dict)
            else dict(score_summary or {})
        )
        try:
            source_path = await self._sessions.ensure_active_musicxml(session_id, user_id)
            signature = await self.instrumental_midi_signature(
                session_id,
                user_id=user_id,
                score_id=snapshot.get("score_id"),
                score_summary=summary,
                musicxml_path=source_path,
            )
        except Exception as exc:
            self._logger.exception(
                "instrumental_midi_generation_failed session=%s job=%s version=%s",
                session_id,
                job_id,
                version,
            )
            raise InstrumentalMidiGenerationError(
                f"Instrumental MIDI could not be prepared: {exc}"
            ) from exc
        existing = summary.get("performance_midi")
        session_dir = self._sessions.session_dir(session_id)
        written_path = session_dir / f"instrumental-written-{signature}.mid"
        expanded_path = session_dir / f"instrumental-expanded-{signature}.mid"
        marker_matches = files.get(INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY) == signature
        if marker_matches:
            # Another instance may have published this MIDI: restore it rather
            # than build it again.
            for kind, local_path in (("written", written_path), ("expanded", expanded_path)):
                await self.restore_instrumental_midi(
                    user_id=user_id,
                    session_id=session_id,
                    files=files,
                    kind=kind,
                    local_path=local_path,
                )
        generated_without_parts = (
            isinstance(existing, dict)
            and existing.get("version") == PERFORMANCE_MIDI_VERSION
            and not existing.get("has_instrumental_parts")
            and existing.get("diagnostic") is None
        )
        generated_with_files = (
            isinstance(existing, dict)
            and existing.get("version") == PERFORMANCE_MIDI_VERSION
            and bool(existing.get("has_instrumental_parts"))
            and written_path.is_file()
            and expanded_path.is_file()
        )
        if marker_matches and (generated_without_parts or generated_with_files):
            self._logger.info(
                "instrumental_midi_reused session=%s job=%s version=%s signature=%s",
                session_id,
                job_id,
                version,
                signature,
            )
            return summary, None

        staging_dir = session_dir / ".midi-staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        written_staging_path = staging_dir / f"{job_id}-written-v{version}.mid"
        expanded_staging_path = staging_dir / f"{job_id}-expanded-v{version}.mid"
        # MIDI is now a billable component, so a failure fails the whole job
        # before vocal work begins instead of degrading to a diagnostic.
        try:
            performance_midi = await asyncio.to_thread(
                build_instrumental_performance_midis,
                source_path,
                original_output_path=written_staging_path,
                expanded_output_path=expanded_staging_path,
                instrument_program_assignments=llm_program_assignments_from_summary(summary),
                score_summary=summary,
            )
        except Exception as exc:
            self._logger.exception(
                "instrumental_midi_generation_failed session=%s job=%s version=%s",
                session_id,
                job_id,
                version,
            )
            written_staging_path.unlink(missing_ok=True)
            expanded_staging_path.unlink(missing_ok=True)
            raise InstrumentalMidiGenerationError(
                f"Instrumental MIDI could not be prepared: {exc}"
            ) from exc

        summary["performance_midi"] = performance_midi
        return summary, {
            "score_version_no": version,
            "source_signature": signature,
            "score_summary": summary,
            "performance_midi": performance_midi,
            "written_staging_path": written_staging_path,
            "expanded_staging_path": expanded_staging_path,
            "written_path": written_path,
            "expanded_path": expanded_path,
        }

    @staticmethod
    def _finalize_instrumental_midi_files(publication: Dict[str, Any]) -> Dict[str, Any]:
        """Move staged MIDI files to ready final paths before job completion."""
        performance_midi = publication["performance_midi"]
        paths: Dict[str, Any] = {
            "scoreVersionNo": int(publication["score_version_no"]),
        }
        if publication.get("source_signature"):
            paths["sourceSignature"] = str(publication["source_signature"])
        # Record only the final paths this job actually wrote, so a later
        # rollback never deletes a file published by a different job.
        moved: List[Path] = publication.setdefault("moved_final_paths", [])
        if performance_midi.get("original_midi_available"):
            os.replace(publication["written_staging_path"], publication["written_path"])
            moved.append(publication["written_path"])
            paths["originalPath"] = str(publication["written_path"])
        if performance_midi.get("expanded_midi_available"):
            os.replace(publication["expanded_staging_path"], publication["expanded_path"])
            moved.append(publication["expanded_path"])
            paths["expandedPath"] = str(publication["expanded_path"])
        return paths

    def _upload_instrumental_midi_files(
        self,
        publication: Dict[str, Any],
        paths: Dict[str, Any],
        *,
        user_id: Optional[str],
        session_id: str,
    ) -> None:
        """Copy the finalized MIDI files to storage, so any instance can serve them.

        The local files live only on this instance's disk. Uploads are
        create-only: an object that already exists was published by an earlier
        job for the same content, so this job records it but does not own it,
        and its rollback leaves it in place. With storage in use, the job
        record names the storage objects instead of this container's paths.
        """
        if not self._settings.backend_use_storage or not self._settings.storage_bucket:
            return
        if not user_id:
            raise ValueError("Instrumental MIDI cannot be stored without a user id.")
        bucket = self._settings.storage_bucket
        performance_midi = publication["performance_midi"]
        signature = str(publication["source_signature"])
        publication["storage_bucket"] = bucket
        owned: List[str] = publication.setdefault("uploaded_storage_paths", [])
        storage_paths: Dict[str, str] = publication.setdefault("storage_paths", {})
        for kind, available_key, local_key, path_key in (
            ("written", "original_midi_available", "written_path", "originalPath"),
            ("expanded", "expanded_midi_available", "expanded_path", "expandedPath"),
        ):
            if not performance_midi.get(available_key):
                continue
            object_path = instrumental_midi_storage_path(user_id, session_id, signature, kind)
            if upload_file_if_absent(
                bucket, publication[local_key], object_path, "audio/midi"
            ):
                owned.append(object_path)
            storage_paths[kind] = object_path
            paths.pop(path_key, None)
            paths[path_key.replace("Path", "StoragePath")] = object_path

    async def remake_drum_midi(
        self, session_id: str, snapshot: Dict[str, Any], *, user_id: Optional[str]
    ) -> Dict[str, Any]:
        """Give a Song whose drums have no sound numbers the MIDI that reads them from the staff.

        Only MIDI already published for this score is replaced, and only once.
        Its instruments are paid for, so nothing is charged. On a failure the
        published MIDI stays. Returns the Song's snapshot, read again if it changed.
        """
        summary = snapshot.get("score_summary")
        files = snapshot.get("files")
        published = (
            files.get(INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY) if isinstance(files, dict) else None
        )
        if not published or not isinstance(summary, dict) or not has_drums_without_numbers(summary):
            return snapshot
        try:
            score = dict(user_id=user_id, score_id=snapshot.get("score_id"), score_summary=summary)
            if published != await self.instrumental_midi_signature(
                session_id, **score, staff_drums=False
            ):
                return snapshot
            _, publication = await self._ensure_instrumental_midi_artifacts(
                session_id, score_summary=summary, user_id=user_id, job_id=f"open-{uuid.uuid4().hex}"
            )
            # None: another request remade it after this snapshot was read.
            if publication:
                paths = await asyncio.to_thread(self._finalize_instrumental_midi_files, publication)
                await asyncio.to_thread(
                    self._upload_instrumental_midi_files, publication, paths,
                    user_id=user_id, session_id=session_id,
                )
                await self._publish_instrumental_midi_session_state(
                    session_id, publication, user_id=user_id
                )
        except Exception:
            self._logger.exception("instrumental_midi_drum_remake_failed session=%s", session_id)
            return snapshot
        self._logger.info("instrumental_midi_drums_remade session=%s", session_id)
        return await self._sessions.get_snapshot(session_id, user_id)

    async def restore_instrumental_midi(
        self,
        *,
        user_id: Optional[str],
        session_id: str,
        files: Dict[str, Any],
        kind: str,
        local_path: Path,
    ) -> bool:
        """Make a published MIDI file available on this instance's disk (see restore_published_midi)."""
        return await restore_published_midi(
            self._settings,
            self._logger,
            user_id=user_id,
            session_id=session_id,
            files=files,
            kind=kind,
            local_path=local_path,
            download=download_bytes,
        )

    async def _publish_instrumental_midi_session_state(
        self,
        session_id: str,
        publication: Dict[str, Any],
        *,
        user_id: Optional[str],
    ) -> bool:
        """Publish complete MIDI metadata if it still matches the active score."""
        snapshot = await self._sessions.get_snapshot(session_id, user_id)
        signature = str(publication["source_signature"])
        current_summary = snapshot.get("score_summary")
        current_signature = await self.instrumental_midi_signature(
            session_id,
            user_id=user_id,
            score_id=snapshot.get("score_id"),
            score_summary=current_summary if isinstance(current_summary, dict) else None,
        )
        if current_signature != signature:
            self._logger.info(
                "instrumental_midi_session_publish_skipped session=%s job_signature=%s current_signature=%s",
                session_id,
                signature,
                current_signature,
            )
            return False
        performance_midi = publication["performance_midi"]
        # Attach to the current summary: a selection-only reparse during the job
        # keeps the signature but replaces the summary the job started from.
        summary = (
            dict(current_summary)
            if isinstance(current_summary, dict)
            else dict(publication["score_summary"])
        )
        summary["performance_midi"] = performance_midi
        await self._sessions.set_score_summary(session_id, summary)
        await self._sessions.set_metadata(
            session_id, INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY, signature
        )
        if performance_midi.get("original_midi_available"):
            await self._sessions.set_file(
                session_id,
                "instrumental_midi_original_path",
                publication["written_path"],
            )
        else:
            await self._sessions.set_metadata(session_id, "instrumental_midi_original_path", "")
        if performance_midi.get("expanded_midi_available"):
            await self._sessions.set_file(
                session_id,
                "instrumental_midi_expanded_path",
                publication["expanded_path"],
            )
        else:
            await self._sessions.set_metadata(session_id, "instrumental_midi_expanded_path", "")
        storage_paths = publication.get("storage_paths") or {}
        for kind, key in INSTRUMENTAL_MIDI_STORAGE_PATH_KEYS.items():
            await self._sessions.set_metadata(session_id, key, storage_paths.get(kind, ""))
        return True

    async def _retract_instrumental_midi_session_state(
        self,
        session_id: str,
        publication: Dict[str, Any],
        *,
        user_id: Optional[str],
    ) -> None:
        """Withdraw published MIDI state for a job that is rolling back.

        The staged files are deleted with the job, so leaving the session
        advertising them would offer the UI a MIDI asset that cannot be
        fetched. Only this job's own publication is retracted; MIDI published
        later for different content belongs to whoever published it.
        """
        signature = str(publication["source_signature"])
        try:
            snapshot = await self._sessions.get_snapshot(session_id, user_id)
            files = snapshot.get("files")
            files = files if isinstance(files, dict) else {}
            if files.get(INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY) != signature:
                return
            await self._sessions.set_metadata(
                session_id, INSTRUMENTAL_MIDI_SIGNATURE_METADATA_KEY, ""
            )
            await self._sessions.set_metadata(
                session_id, "instrumental_midi_original_path", ""
            )
            await self._sessions.set_metadata(
                session_id, "instrumental_midi_expanded_path", ""
            )
            for key in INSTRUMENTAL_MIDI_STORAGE_PATH_KEYS.values():
                await self._sessions.set_metadata(session_id, key, "")
            summary = snapshot.get("score_summary")
            performance_midi = (
                summary.get("performance_midi") if isinstance(summary, dict) else None
            )
            if isinstance(summary, dict) and isinstance(performance_midi, dict):
                retracted = dict(summary)
                retracted["performance_midi"] = {
                    **performance_midi,
                    "original_midi_available": False,
                    "expanded_midi_available": False,
                    "diagnostic": "Instrumental MIDI was rolled back with a failed take.",
                }
                await self._sessions.set_score_summary(session_id, retracted)
        except Exception:
            # Rollback is best effort; the endpoint still refuses a missing file.
            self._logger.exception(
                "instrumental_midi_session_retract_failed session=%s signature=%s",
                session_id,
                signature,
            )

    @staticmethod
    def _cleanup_instrumental_midi_publication(publication: Dict[str, Any]) -> None:
        """Remove unpublished staging/final files and storage objects owned by a failed job.

        Staging paths are always this job's. Final paths are removed only when
        this job moved a file there; an identically named file left by an
        earlier job for the same score version is not this job's to delete.
        Storage objects follow the same rule: only those this job created.
        """
        stale: List[Path] = []
        for key in ("written_staging_path", "expanded_staging_path"):
            staging_path = publication.get(key)
            if isinstance(staging_path, Path):
                stale.append(staging_path)
        moved = publication.get("moved_final_paths")
        if isinstance(moved, list):
            stale.extend(path for path in moved if isinstance(path, Path))
        for path in stale:
            path.unlink(missing_ok=True)
        # Only objects this job created: one that already existed belongs to
        # an earlier job for the same content.
        bucket = publication.get("storage_bucket")
        for object_path in publication.get("uploaded_storage_paths") or []:
            try:
                delete_blob(bucket, object_path)
            except Exception:
                logging.getLogger(__name__).warning(
                    "instrumental_midi_storage_cleanup_failed object=%s",
                    object_path,
                    exc_info=True,
                )

    def _extract_preprocess_plan(self, preprocess_args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the request.plan object from a preprocess tool call, if present."""
        request = preprocess_args.get("request")
        if not isinstance(request, dict):
            return None
        plan = request.get("plan")
        if not isinstance(plan, dict):
            return None
        return copy.deepcopy(plan)

    def _extract_preprocess_plan_from_tool_calls(
        self, tool_calls: List[ToolCall]
    ) -> Optional[Dict[str, Any]]:
        """Return the first preprocess plan from a tool-call batch, if present."""
        for call in tool_calls:
            if call.name != "preprocess_voice_parts":
                continue
            if not isinstance(call.arguments, dict):
                continue
            plan = self._extract_preprocess_plan(call.arguments)
            if isinstance(plan, dict):
                return plan
        return None

    def _mark_review_pending(
        self, score: Dict[str, Any], preprocess_result: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Return score payload with review-pending marker after successful preprocess."""
        updated = dict(score)
        selected_verse_number = self._score_selected_verse_number(score)
        updated[REVIEW_PENDING_KEY] = {
            "status": preprocess_result.get("status"),
            "modified_musicxml_path": preprocess_result.get("modified_musicxml_path"),
            "preprocessed_for_verse_number": selected_verse_number,
            "preprocessed_for_score_fingerprint": self._score_fingerprint(score),
        }
        return updated

    def _score_fingerprint(self, score: Dict[str, Any]) -> str:
        """Return stable fingerprint for current score selection context."""
        parts = score.get("parts")
        payload = {
            "source_musicxml_path": score.get("source_musicxml_path"),
            "selected_verse_number": self._score_selected_verse_number(score),
            "parts_count": len(parts) if isinstance(parts, list) else None,
            "part_ids": [
                str(part.get("part_id") or "")
                for part in parts
                if isinstance(part, dict)
            ]
            if isinstance(parts, list)
            else [],
        }
        return uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(payload, sort_keys=True)).hex

    def _score_has_review_pending(self, score: Dict[str, Any]) -> bool:
        """Return True when score has pending preprocess review marker."""
        return isinstance(score.get(REVIEW_PENDING_KEY), dict)

    def _clear_review_pending(self, score: Dict[str, Any]) -> Dict[str, Any]:
        """Return score payload without review-pending marker."""
        updated = dict(score)
        updated.pop(REVIEW_PENDING_KEY, None)
        return updated

    def _resolve_synthesize_part_index(
        self,
        score: Dict[str, Any],
        *,
        part_id: Optional[str],
        part_index: Optional[int],
        score_summary: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Resolve part index for synth prechecks."""
        parts = score.get("parts") or []
        if part_id is not None:
            selector = str(part_id).strip()
            for idx, part in enumerate(parts):
                current_part_id = str(part.get("part_id") or "").strip()
                raw_part_id = str(part.get("raw_part_id") or "").strip()
                if current_part_id == selector or raw_part_id == selector:
                    return idx
            summary_parts = (
                score_summary.get("parts") if isinstance(score_summary, dict) else None
            )
            if isinstance(summary_parts, list):
                summary_match = next(
                    (
                        summary_part
                        for summary_part in summary_parts
                        if isinstance(summary_part, dict)
                        and str(summary_part.get("part_id") or "").strip() == selector
                    ),
                    None,
                )
                raw_part_id = (
                    str(summary_match.get("raw_part_id") or "").strip()
                    if isinstance(summary_match, dict)
                    else ""
                )
                if raw_part_id:
                    for idx, part in enumerate(parts):
                        if not isinstance(part, dict):
                            continue
                        if raw_part_id in {
                            str(part.get("part_id") or "").strip(),
                            str(part.get("raw_part_id") or "").strip(),
                        }:
                            return idx
        if isinstance(part_index, int):
            return part_index
        if part_id is not None:
            return -1
        return 0

    def _validate_active_synthesis_target(
        self,
        score_summary: Optional[Dict[str, Any]],
        *,
        part_id: Any,
        part_index: Any,
    ) -> Optional[Dict[str, Any]]:
        """Reject explicit selectors absent from the active MusicXML summary."""
        if part_id is None and part_index is None:
            return None
        summary_parts = (
            score_summary.get("parts") if isinstance(score_summary, dict) else None
        )
        if not isinstance(summary_parts, list):
            return {
                "status": "action_required",
                "action": "target_not_found",
                "code": "target_not_found",
                "message": (
                    "The selected score part could not be validated against the active MusicXML."
                ),
                "diagnostics": {
                    "part_id": part_id,
                    "part_index": part_index,
                    "detail": "active score summary is unavailable",
                },
            }

        if part_id is not None:
            selector = str(part_id)
            matches = [
                part
                for part in summary_parts
                if isinstance(part, dict)
                and str(part.get("part_id") or "") == selector
            ]
            if len(matches) == 1:
                return None
            detail = "part_id not found" if not matches else "part_id is not unique"
        elif isinstance(part_index, int) and not isinstance(part_index, bool):
            if 0 <= part_index < len(summary_parts):
                return None
            detail = f"part_index out of range: {part_index}"
        else:
            detail = "part_index must be a non-negative integer"

        return {
            "status": "action_required",
            "action": "target_not_found",
            "code": "target_not_found",
            "message": "The selected score part could not be found in the active MusicXML.",
            "diagnostics": {
                "part_id": part_id,
                "part_index": part_index,
                "parts_count": len(summary_parts),
                "detail": detail,
            },
        }

    def _without_ignored_synthesis_target_fields(
        self, arguments: Dict[str, Any], *, session_id: str, tool: str
    ) -> Dict[str, Any]:
        """Return the arguments with the target selectors part_id makes redundant removed."""
        cleaned = dict(arguments)
        ignored = [
            field for field in IGNORED_SYNTHESIS_TARGET_FIELDS if cleaned.pop(field, None) is not None
        ]
        if ignored:
            self._logger.info(
                "synthesis_target_fields_ignored session=%s tool=%s fields=%s",
                session_id,
                tool,
                ",".join(ignored),
            )
        return cleaned

    def _canonicalize_active_synthesis_target(
        self,
        arguments: Dict[str, Any],
        *,
        current_score: Dict[str, Any],
        score_summary: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Normalize legacy indices to the public parser-visible part ID."""
        normalized = dict(arguments)
        part_id = normalized.get("part_id")
        if isinstance(part_id, str) and part_id.strip():
            normalized.pop("part_index", None)
            return normalized
        part_index = normalized.get("part_index")
        if not isinstance(part_index, int) or isinstance(part_index, bool):
            return normalized
        summary_parts = (
            score_summary.get("parts") if isinstance(score_summary, dict) else None
        )
        if (
            isinstance(summary_parts, list)
            and 0 <= part_index < len(summary_parts)
            and isinstance(summary_parts[part_index], dict)
        ):
            resolved_part_id = str(summary_parts[part_index].get("part_id") or "").strip()
            if resolved_part_id:
                normalized["part_id"] = resolved_part_id
                normalized.pop("part_index", None)
        return normalized

    def _resolve_named_part_index(
        self,
        score: Dict[str, Any],
        part_selector: str,
    ) -> Optional[int]:
        """Resolve a parsed score part ID or display name to its stable index."""
        selector = part_selector.strip()
        if not selector:
            return None
        parts = score.get("parts")
        if not isinstance(parts, list):
            return None

        exact_id_matches = [
            idx
            for idx, part in enumerate(parts)
            if isinstance(part, dict)
            and str(part.get("part_id") or "").strip() == selector
        ]
        if len(exact_id_matches) == 1:
            return exact_id_matches[0]
        exact_name_matches = [
            idx
            for idx, part in enumerate(parts)
            if isinstance(part, dict)
            and str(part.get("part_name") or "").strip() == selector
        ]
        if len(exact_name_matches) == 1:
            return exact_name_matches[0]

        folded_selector = selector.casefold()
        matches = [
            idx
            for idx, part in enumerate(parts)
            if isinstance(part, dict)
            and folded_selector
            in {
                str(part.get("part_id") or "").strip().casefold(),
                str(part.get("part_name") or "").strip().casefold(),
            }
        ]
        return matches[0] if len(matches) == 1 else None

    def _build_preprocess_mapping_context(
        self,
        score: Dict[str, Any],
        *,
        score_summary: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Build compact preprocess mapping context for LLM planning."""
        transforms = score.get("voice_part_transforms")
        review = score.get(REVIEW_PENDING_KEY)
        has_transforms = isinstance(transforms, dict) and bool(transforms)
        has_review = isinstance(review, dict) and bool(review)
        if not has_transforms and not has_review:
            return None

        summary_parts = []
        if isinstance(score_summary, dict):
            raw_parts = score_summary.get("parts")
            if isinstance(raw_parts, list):
                summary_parts = [part for part in raw_parts if isinstance(part, dict)]

        def _lookup_source_part(part_index: Optional[int]) -> Dict[str, Any]:
            if not isinstance(part_index, int):
                return {}
            for part in summary_parts:
                if int(part.get("part_index", -1)) == part_index:
                    return {
                        "source_part_index": part_index,
                        "source_part_id": part.get("part_id"),
                        "source_part_name": part.get("part_name"),
                    }
            return {"source_part_index": part_index}

        def _lookup_derived_part(
            part_index: int, raw_part_id: str
        ) -> Optional[Dict[str, Any]]:
            raw_matches = [
                part
                for part in summary_parts
                if str(part.get("raw_part_id") or "").strip() == raw_part_id
            ]
            if len(raw_matches) == 1:
                return raw_matches[0]
            index_matches = [
                part
                for part in summary_parts
                if isinstance(part.get("part_index"), int)
                and part["part_index"] == part_index
            ]
            return index_matches[0] if len(index_matches) == 1 else None

        targets: List[Dict[str, Any]] = []
        seen = set()
        if isinstance(transforms, dict):
            for value in transforms.values():
                if not isinstance(value, dict):
                    continue
                appended_ref = value.get("appended_part_ref")
                if not isinstance(appended_ref, dict):
                    continue
                if bool(appended_ref.get("hidden_default_lane")):
                    continue
                derived_part_index = appended_ref.get("part_index")
                if not isinstance(derived_part_index, int):
                    continue
                raw_derived_part_id = str(appended_ref.get("part_id") or "").strip()
                derived_summary = _lookup_derived_part(
                    derived_part_index, raw_derived_part_id
                )
                derived_part_id = str(
                    (derived_summary or {}).get("part_id") or raw_derived_part_id
                ).strip()
                derived_part_name = str(
                    (derived_summary or {}).get("part_name")
                    or appended_ref.get("part_name")
                    or ""
                ).strip()
                derived_part_raw_id = str(
                    (derived_summary or {}).get("raw_part_id") or raw_derived_part_id
                ).strip()
                summary_part_index = (derived_summary or {}).get("part_index")
                if isinstance(summary_part_index, int):
                    derived_part_index = summary_part_index
                target_voice_part_id = str(value.get("target_voice_part_id") or "").strip()
                source_part_index = value.get("source_part_index")
                source_voice_part_id = str(value.get("source_voice_part_id") or "").strip()
                derived_lane = value.get("derived_lane")
                derived_lane_id = (
                    str(derived_lane.get("derived_lane_id") or "").strip()
                    if isinstance(derived_lane, dict)
                    else ""
                )
                key = (
                    derived_part_index,
                    derived_part_id,
                    derived_part_raw_id,
                    target_voice_part_id,
                    source_part_index if isinstance(source_part_index, int) else None,
                    source_voice_part_id,
                    derived_lane_id,
                )
                if key in seen:
                    continue
                seen.add(key)
                entry: Dict[str, Any] = {
                    "derived_part_index": derived_part_index,
                    "derived_part_id": derived_part_id or None,
                    "derived_part_raw_id": derived_part_raw_id or None,
                    "derived_part_name": derived_part_name or None,
                    "target_voice_part_id": target_voice_part_id or None,
                    "derived_lane_id": derived_lane_id or None,
                }
                entry.update(_lookup_source_part(source_part_index if isinstance(source_part_index, int) else None))
                if source_voice_part_id:
                    entry["source_voice_part_id"] = source_voice_part_id
                targets.append(entry)

        targets.sort(
            key=lambda item: (
                int(item.get("derived_part_index", -1)),
                str(item.get("target_voice_part_id") or ""),
                str(item.get("derived_lane_id") or ""),
                str(item.get("derived_part_id") or ""),
            )
        )
        context: Dict[str, Any] = {
            "original_parse": {
                "score_summary": score_summary if isinstance(score_summary, dict) else None,
                "selected_verse_number": self._score_selected_verse_number(score),
            }
        }
        if has_review:
            context["preprocess"] = {
                "status": review.get("status"),
                "modified_musicxml_path": review.get("modified_musicxml_path"),
                "preprocessed_for_verse_number": review.get("preprocessed_for_verse_number"),
            }
        if targets:
            context["derived_mapping"] = {"targets": targets}
        return context

    def _summarize_derived_targets(
        self, mapping_context: Optional[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Return compact derived mapping summary for logs."""
        if not isinstance(mapping_context, dict):
            return []
        derived_mapping = mapping_context.get("derived_mapping")
        if not isinstance(derived_mapping, dict):
            return []
        targets = derived_mapping.get("targets")
        if not isinstance(targets, list):
            return []
        summary: List[Dict[str, Any]] = []
        for target in targets:
            if not isinstance(target, dict):
                continue
            summary.append(
                {
                    "derived_part_index": target.get("derived_part_index"),
                    "derived_part_id": target.get("derived_part_id"),
                    "target_voice_part_id": target.get("target_voice_part_id"),
                    "derived_lane_id": target.get("derived_lane_id"),
                    "source_part_index": target.get("source_part_index"),
                    "source_voice_part_id": target.get("source_voice_part_id"),
                }
            )
        return summary
@dataclass(frozen=True)
class ToolExecutionResult:
    """Return value for tool execution: optional audio plus score."""
    score: Dict[str, Any]
    audio_response: Optional[Dict[str, Any]]
    followup_prompt: Optional[str] = None
    followup_message_only: bool = False
    review_required: bool = False
    action_required_payload: Optional[Dict[str, Any]] = None
    review_materialization: Optional[Dict[str, Any]] = None
    explicit_verse_number: Optional[str] = None
    session_state_changed: bool = False
    preprocess_execution: Optional[Dict[str, Any]] = None
    # How the message-only reply should present this result; None is a blocker to explain.
    followup_instructions: Optional[str] = None
    # The room setting this turn saved, for the player's toolbar.
    reverb: Optional[Dict[str, Any]] = None
    # Repeat order bound to a successful quote, for the rest of this turn and the UI.
    expand_repeats: Optional[bool] = None
    # Session metadata that holds only once the message-only reply presenting
    # this result reaches the user, such as the quote awaiting confirmation.
    # The workflow writes it after that reply succeeds; a failed reply leaves
    # nothing behind that claims the user saw it.
    metadata_on_presented: Optional[Dict[str, str]] = None


@dataclass(frozen=True)
class WorkflowCandidate:
    """A preprocess candidate evaluated during bounded repair."""
    attempt_number: int
    score: Dict[str, Any]
    message: str
    plan: Optional[Dict[str, Any]]
    review_required: bool
    outcome_stage: str
    outcome_preference: int
    comparable: bool
    quality_class: int
    structurally_valid: bool
    structural_p1_measures: int
    other_p1_measures: int
    p2_measures: int
    structural_issue_keys: List[str]
    other_p1_issue_keys: List[str]
    candidate_tuple: Tuple[int, int, int, int, int]
    issues: List[Dict[str, Any]]
    target_results: List[Dict[str, Any]]
    result_payload: Dict[str, Any]
    action_required_payload: Optional[Dict[str, Any]] = None
    review_materialization: Optional[Dict[str, Any]] = None
    out_of_scope_changed_section_count: int = 0
    plan_delta_size: int = 0
    section_change_ratio: float = 0.0
    measure_change_ratio: float = 0.0
    decision_reason: str = ""


@dataclass(frozen=True)
class BootstrapPlanBaseline:
    """Concrete lint-failed preprocess plan used before any comparable candidate exists."""
    attempt_number: int
    plan: Dict[str, Any]
    action: str
    lint_findings: List[Dict[str, Any]]
    repair_scopes: List[Dict[str, Any]]


def _score_player_takes_removed_by(
    takes: Optional[List[Dict[str, Any]]],
    *,
    expand_repeats: bool,
    score_summary: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """The player's takes that the next finished take will replace, with why.

    The UI's score player keeps takes of one repeat setting only, and plays the
    instrumental MIDI in that order, so a finished take removes every take
    rendered with the other setting. It also removes takes sung before their
    part's music was edited: their take_signature no longer matches the
    score's. That includes the previous take of the same part: it is replaced
    in any case, but the user should know why.
    """
    current_signatures = {
        str(part.get("part_id")): part.get("take_signature")
        for part in (score_summary or {}).get("parts") or []
        if isinstance(part, dict) and part.get("part_id") and part.get("take_signature")
    }
    removed: List[Dict[str, str]] = []
    for take in takes or []:
        label = str(take.get("label") or take.get("part_id") or "")
        if bool(take.get("expand_repeats")) != bool(expand_repeats):
            reason = (
                "rendered_with_repeats" if take.get("expand_repeats") else "rendered_in_written_order"
            )
            removed.append({"label": label, "reason": reason})
            continue
        recorded = take.get("take_signature")
        current = current_signatures.get(str(take.get("part_id") or ""))
        if recorded and current and recorded != current:
            removed.append({"label": label, "reason": "score_edited"})
    return removed


_PLANNER_V2_PROMPT_PATH = Path(__file__).resolve().parent / "config" / "system_prompt_planner_v2.txt"


@functools.lru_cache(maxsize=1)
def _planner_v2_prompt() -> str:
    """The planner v2 chooser's static prompt, read once."""
    return _PLANNER_V2_PROMPT_PATH.read_text(encoding="utf-8")


def _without_thought_summary(reply: str) -> str:
    """Drop the key the Gemini client adds to a JSON reply; other text stays for the chooser's retry."""
    try:
        payload = json.loads(reply)
    except (TypeError, ValueError):
        return reply
    if not isinstance(payload, dict) or "thought_summary" not in payload:
        return reply
    del payload["thought_summary"]
    return json.dumps(payload)


def _snapshot_score_version(snapshot: Any) -> Any:
    """The version of a session snapshot's current score; every score save bumps it."""
    current = snapshot.get("current_score") if isinstance(snapshot, dict) else None
    return current.get("version") if isinstance(current, dict) else None


_LINE_PREPARATION_MESSAGE_PART_FIELDS = ("part_id", "part_name", "is_derived_part", "has_lyrics")


def _line_preparation_message_score_summary(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Keep the score summary fields a line-preparation message can mention."""
    compact: Dict[str, Any] = {
        key: summary[key]
        for key in ("title", "selected_verse_number", "available_verses")
        if key in summary
    }
    compact["parts"] = [
        {key: part[key] for key in _LINE_PREPARATION_MESSAGE_PART_FIELDS if key in part}
        for part in summary.get("parts") or []
        if isinstance(part, dict)
    ]
    return compact


def _job_storage_input_path(user_id: str, session_id: str, job_id: str, suffix: str) -> str:
    """Build the storage path for job input files."""
    safe_suffix = suffix if suffix.startswith(".") else f".{suffix}"
    return f"sessions/{user_id}/{session_id}/jobs/{job_id}/input{safe_suffix}"


def _preprocess_attempt_storage_prefix(
    user_id: str, session_id: str, run_id: str, attempt_number: int
) -> str:
    """Build the object-storage prefix for one preprocess diagnostic bundle."""
    return (
        f"sessions/{user_id}/{session_id}/preprocess/{run_id}/"
        f"attempt-{attempt_number:03d}"
    )


def _json_artifact_bytes(value: Any) -> bytes:
    """Serialize a diagnostic artifact deterministically for integrity checks."""
    payload = json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    return payload.encode("utf-8")


def _relative_project_path(path: Path, project_root: Path) -> str:
    """Return a stable project-relative path for stored diagnostic metadata."""
    try:
        return str(path.resolve().relative_to(project_root.resolve()))
    except ValueError:
        return str(path.resolve())


def _preprocess_execution_record(result: Dict[str, Any]) -> Dict[str, Any]:
    """Keep the executor fields needed for an attempt audit without retaining the score."""
    return {
        "status": result.get("status"),
        "action": result.get("action"),
        "transform_id": result.get("transform_id"),
        "transform_hash": result.get("transform_hash"),
        "modified_musicxml_path": result.get("modified_musicxml_path"),
        "execution_plan": copy.deepcopy(result.get("execution_plan")),
    }


def _without_execution_plan(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove audit-only plan data from normal LLM follow-up context."""
    payload = dict(result)
    payload.pop("execution_plan", None)
    return payload


def _without_result_score(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove the full parsed score from a preprocess result sent as LLM prompt text.

    The session already holds the derived score; the prompt only needs the
    targets, validation and quality fields.
    """
    payload = dict(result)
    payload.pop("score", None)
    return payload


def _job_storage_score_path(user_id: str, session_id: str, job_id: str) -> str:
    """Build the storage path for the exact score a dispatched job renders."""
    return f"sessions/{user_id}/{session_id}/jobs/{job_id}/score.json"


def _job_storage_output_path(
    user_id: str, session_id: str, job_id: str, audio_format: str
) -> str:
    """Build the storage path for job output audio."""
    extension = "mp3" if audio_format.lower() == "mp3" else "wav"
    return f"sessions/{user_id}/{session_id}/jobs/{job_id}/output.{extension}"


def _job_storage_lossless_output_path(user_id: str, session_id: str, job_id: str) -> str:
    """Build the storage path for a lossless job output used by mixdown."""
    return f"sessions/{user_id}/{session_id}/jobs/{job_id}/source.wav"


def _json_object_or_none(text: Optional[str]) -> Optional[Dict[str, Any]]:
    """The JSON object in text, or None when it holds none."""
    try:
        value = json.loads(text or "")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _changed_render_choices(
    quoted: Optional[Dict[str, Any]], requested: Optional[Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    """The render choices that differ between a refused quote and its replacement."""
    if not isinstance(quoted, dict) or not isinstance(requested, dict):
        return {}
    return {
        key: {"quoted": quoted.get(key), "requested": requested.get(key)}
        for key in sorted(set(quoted) | set(requested))
        if quoted.get(key) != requested.get(key)
    }


def _job_progress_url(session_id: str, job_id: str) -> str:
    """Build a job-specific progress URL so older audio players refresh their own job."""
    return f"/sessions/{session_id}/progress?job_id={job_id}"


class InstrumentalMidiGenerationError(RuntimeError):
    """Raised when billable instrumental MIDI cannot be prepared.

    Per the MIDI failure policy this fails the whole synthesis job before any
    vocal work begins, so every component reserved by the job is released.
    """


def _format_synthesis_error(exc: Exception) -> str:
    """Return a concise troubleshooting message for failed synthesis jobs."""
    gpu_payload = _gpu_error_payload_from_exception(exc)
    if gpu_payload is not None:
        return format_gpu_resource_error_message(gpu_payload)
    raw = str(exc).strip()
    if raw:
        try:
            payload = ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            payload = None
        if isinstance(payload, dict):
            message = str(payload.get("message") or "").strip()
            error_type = str(payload.get("type") or "").strip()
            if (
                len(message) >= 2
                and message[0] == message[-1]
                and message[0] in {"'", '"'}
            ):
                message = message[1:-1].strip()
            if message and error_type:
                return f"{message} ({error_type})"
            if message:
                return message
        return raw
    return exc.__class__.__name__


def _synthesis_failure_job_message(exc: Exception) -> str:
    """Return the terminal job message shown for a synthesis failure."""

    if isinstance(exc, InstrumentalMidiGenerationError):
        return backend_message("job.instrumental_midi_generation_failed")
    if _gpu_error_payload_from_exception(exc) is not None:
        return _format_synthesis_error(exc)
    return backend_message("job.finish_failed")


def _synthesis_error_job_fields(exc: Exception) -> Dict[str, Any]:
    """Return structured job fields for classified synthesis failures."""

    if isinstance(exc, InstrumentalMidiGenerationError):
        return {
            "errorCategory": "instrumental_midi_generation",
            "errorCode": "instrumental_midi_generation_failed",
        }
    payload = _gpu_error_payload_from_exception(exc)
    if payload is None:
        return {}
    return {
        "errorCategory": GPU_ERROR_CATEGORY,
        "errorCode": str(payload.get("publicCode") or GPU_ERROR_PUBLIC_CODE),
        "errorInternalCategory": str(
            payload.get("internalCategory") or GPU_ERROR_INTERNAL_CATEGORY
        ),
        "errorInternalFamily": str(
            payload.get("internalFamily") or GPU_ERROR_INTERNAL_FAMILY
        ),
        "errorInternalSubcode": str(payload.get("code") or ""),
        "errorMatchedPattern": str(payload.get("matchedPattern") or ""),
        "retryAttempted": bool(payload.get("retryAttempted", False)),
        "workerRestarted": bool(payload.get("workerRestarted", False)),
    }


def _gpu_error_payload_from_exception(exc: Exception) -> Optional[Dict[str, Any]]:
    """Extract normalized GPU/CUDA infra error fields from an exception."""

    if isinstance(exc, McpToolError):
        info = classify_gpu_tool_error(exc.payload)
        if info is None:
            return None
        payload = dict(info.payload)
        payload.update(exc.payload)
        payload["code"] = info.code
        payload["matchedPattern"] = info.matched_pattern
        payload["message"] = info.message
        return payload

    info = classify_gpu_infrastructure_error(str(exc), error_type=exc.__class__.__name__)
    if info is None:
        return None
    payload = dict(info.payload)
    payload["message"] = info.message
    payload["type"] = exc.__class__.__name__
    return payload


def _ensure_job_input_storage(
    bucket_name: str,
    input_path: Optional[str],
    storage_input_path: Optional[str],
    job_input_storage_path: str,
    project_root: Path,
) -> None:
    """Ensure the job input file exists in storage, copying or uploading."""
    if input_path:
        local_path = Path(input_path)
        if not local_path.is_absolute():
            local_path = project_root / local_path
        local_path = local_path.resolve()
        if local_path.exists():
            upload_file(bucket_name, local_path, job_input_storage_path, "application/xml")
            return
        if not storage_input_path:
            raise RuntimeError("Local input file not found for storage copy.")
    if storage_input_path:
        copy_blob(bucket_name, storage_input_path, job_input_storage_path)
        return
    raise RuntimeError("Missing input path for job storage copy.")


def _resolve_job_input_snapshot_paths(
    score: Dict[str, Any],
    files: Dict[str, Any],
    project_root: Path,
) -> tuple[Optional[str], Optional[str]]:
    """Return local active MusicXML plus a safe storage fallback for job snapshots."""
    active_path = _first_non_empty_string(
        files.get("musicxml_path"),
        score.get("source_musicxml_path"),
    )
    storage_path = _first_non_empty_string(files.get("active_musicxml_storage_path"))
    if storage_path:
        return active_path, storage_path
    storage_path = _first_non_empty_string(files.get("musicxml_storage_path"))
    if not storage_path:
        return active_path, None
    if not active_path:
        if _session_musicxml_path_is_original_upload(files, project_root):
            return None, storage_path
        return None, None
    if _storage_path_matches_active_original_upload(active_path, files, project_root):
        return active_path, storage_path
    return active_path, None


def _storage_path_matches_active_original_upload(
    active_path: str,
    files: Dict[str, Any],
    project_root: Path,
) -> bool:
    """Return True only when stored upload can safely stand in for active input."""
    musicxml_path = _first_non_empty_string(files.get("musicxml_path"))
    if not musicxml_path:
        return False
    if _resolve_path_identity(active_path, project_root) != _resolve_path_identity(
        musicxml_path, project_root
    ):
        return False
    return _session_musicxml_path_is_original_upload(files, project_root)


def _session_musicxml_path_is_original_upload(
    files: Dict[str, Any], project_root: Path
) -> bool:
    """Return True when the active session MusicXML still represents the upload."""
    musicxml_path = _first_non_empty_string(files.get("musicxml_path"))
    uploaded_path = _first_non_empty_string(files.get("uploaded_musicxml_path"))
    if not musicxml_path or not uploaded_path:
        return False
    musicxml_resolved = _resolve_path_identity(musicxml_path, project_root)
    uploaded_resolved = _resolve_path_identity(uploaded_path, project_root)
    if musicxml_resolved == uploaded_resolved:
        return True
    return (
        uploaded_resolved.suffix.lower() == ".mxl"
        and musicxml_resolved.suffix.lower() in {".xml", ".musicxml"}
        and musicxml_resolved.parent == uploaded_resolved.parent
        and musicxml_resolved.stem == uploaded_resolved.stem
    )


def _resolve_path_identity(path_value: str, project_root: Path) -> Path:
    path = Path(path_value)
    if not path.is_absolute():
        path = project_root / path
    return path.resolve(strict=False)


def _first_non_empty_string(*values: Any) -> Optional[str]:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None
