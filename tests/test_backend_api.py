import asyncio
from concurrent.futures import Future
import copy
import io
import logging
import os
import shutil
import threading
import time
import uuid
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.api_core.exceptions import InvalidArgument

from src.api.score import parse_score
from src.backend.main import (
    ExportMixTrackRequest,
    _is_noop_single_track_export,
    _load_playback_token_secret,
    _require_app_check,
    _resolve_export_mix_source_path,
    create_app,
)
from src.backend.llm_client import LlmRole, StaticLlmClient
from src.backend.llm_http import LlmConnectionError
from src.backend.lifecycle import ShutdownCoordinator
from src.backend.message_catalog import backend_message
from src.backend.mcp_client import (
    McpRequestTimeoutError,
    McpShuttingDownError,
    McpToolError,
    McpWorkerUnavailableError,
)
from src.backend.orchestrator import (
    BootstrapPlanBaseline,
    IGNORED_SYNTHESIS_TARGET_FIELDS,
    LLM_CALLS_PER_TURN_LIMIT,
    TOOL_RESULT_PREFIX,
    _LlmTurnBudget,
    _llm_turn_budget,
    SynthesisChatResponse,
    ToolExecutionResult,
    WorkflowCandidate,
    SynthesisActionRequired,
    _format_synthesis_error,
    _ensure_job_input_storage,
    _resolve_job_input_snapshot_paths,
)
from src.backend.instrumental_midi_files import instrumental_midi_source_signature, published_midi_matches
from src.backend.llm_prompt import LlmResponse, ToolCall
from src.backend.playback_tokens import issue_playback_token
from src.backend.quote_presentation import presentation_for_quote, presented_quote
from src.backend.session import SessionStore
from src.mcp.resolve import PROJECT_ROOT, resolve_project_path
from src.mcp.logging_utils import LoggingContextFilter
from src.backend.credits import UserCredits
from src.backend.credits import (
    CompleteJobAndSettleCreditsResult,
    ReleaseCreditsResult,
    ReserveCreditsResult,
)
from src.musicxml.solfege import GENERATED_LYRIC_NAME, GENERATED_LYRIC_NUMBER


def test_format_synthesis_error_extracts_tool_error_message():
    exc = RuntimeError(
        "{'message': '\"Token \\'à\\' has no usable letters for G2P lookup.\"', "
        "'type': 'KeyError'}"
    )

    assert (
        _format_synthesis_error(exc)
        == "Token 'à' has no usable letters for G2P lookup. (KeyError)"
    )


def test_format_synthesis_error_formats_gpu_resource_error():
    exc = McpToolError(
        {
            "message": (
                "ONNXRuntimeError: BFCArena::AllocateRawInternal failed to "
                "allocate 287244032 bytes on CUDAExecutionProvider."
            ),
            "type": "ONNXRuntimeError",
            "retryable": True,
            "workerRestartRequired": True,
        }
    )

    assert _format_synthesis_error(exc) == (
        "Error in GPU / CUDA resource. Please try again later.\n\n"
        "Error Code: gpu_memory_exhausted\n"
        "Error Message: ONNXRuntimeError: BFCArena::AllocateRawInternal failed to "
        "allocate 287244032 bytes on CUDAExecutionProvider."
    )


VERSED_SCORE_XML = b"""<?xml version='1.0' encoding='UTF-8'?>
<score-partwise version='3.1'>
  <part-list>
    <score-part id='P1'><part-name>Soprano</part-name></score-part>
  </part-list>
  <part id='P1'>
    <measure number='1'>
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>5</octave></pitch>
        <duration>1</duration>
        <type>quarter</type>
        <lyric number='1'><text>O</text></lyric>
        <lyric number='2'><text>Lo</text></lyric>
      </note>
      <note>
        <pitch><step>D</step><octave>5</octave></pitch>
        <duration>1</duration>
        <type>quarter</type>
        <lyric number='1'><text>night</text></lyric>
        <lyric number='2'><text>light</text></lyric>
      </note>
    </measure>
  </part>
</score-partwise>
"""


ZIPPED_SCORE_XML = b"""<?xml version='1.0' encoding='UTF-8'?>
<score-partwise version='3.1'>
  <part-list>
    <score-part id='P1'><part-name>Soprano</part-name></score-part>
    <score-part id='P2'><part-name>Alto</part-name></score-part>
  </part-list>
  <part id='P1'>
    <measure number='1'>
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>C</step><octave>5</octave></pitch>
        <duration>1</duration>
        <type>quarter</type>
        <lyric><text>ah</text></lyric>
      </note>
    </measure>
  </part>
  <part id='P2'>
    <measure number='1'>
      <attributes>
        <divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note>
        <pitch><step>A</step><octave>4</octave></pitch>
        <duration>1</duration>
        <type>quarter</type>
        <lyric><text>oh</text></lyric>
      </note>
    </measure>
  </part>
</score-partwise>
"""


SYNTHETIC_TWO_VOICE_XML = b"""<?xml version='1.0' encoding='UTF-8'?>
<score-partwise version='3.1'>
  <part-list><score-part id='P1'><part-name>Alto</part-name></score-part></part-list>
  <part id='P1'><measure number='1'>
    <attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>
      <clef><sign>G</sign><line>2</line></clef></attributes>
    <note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration>
      <voice>1</voice><type>quarter</type><lyric number='1'><text>Ah</text></lyric></note>
    <backup><duration>1</duration></backup>
    <note><pitch><step>A</step><octave>4</octave></pitch><duration>1</duration>
      <voice>2</voice><type>quarter</type></note>
  </measure></part>
</score-partwise>
"""


def _preprocess_workflow_response(
    *,
    part_index: int = 0,
    part_id: str | None = None,
    voice_part_id: str | None = None,
    verse_number: str | int | None = None,
    final_message: str = "I'm splitting the requested part now.",
) -> str:
    request = {
        "reason": "This request needs the selected part split before singing.",
    }
    if part_id is not None:
        request["part_id"] = part_id
    else:
        request["part_index"] = part_index
    if voice_part_id is not None:
        request["voice_part_id"] = voice_part_id
    if verse_number is not None:
        request["verse_number"] = verse_number
    return json.dumps(
        {
            "tool_calls": [
                {
                    "name": "start_preprocess_voice_part_workflow",
                    "arguments": {"request": request},
                }
            ],
            "final_message": final_message,
            "include_score": False,
        }
    )


def _preprocess_plan_response(
    *,
    part_index: int = 0,
    voice_part_id: str = "soprano",
    final_message: str = "Planning split.",
    include_score: bool = False,
) -> str:
    return json.dumps(
        {
            "tool_calls": [
                {
                    "name": "preprocess_voice_parts",
                    "arguments": {
                        "request": {
                            "plan": {
                                "targets": [
                                    {
                                        "target": {
                                            "part_index": part_index,
                                            "voice_part_id": voice_part_id,
                                        },
                                        "sections": [
                                            {
                                                "start_measure": 1,
                                                "end_measure": 1,
                                                "mode": "derive",
                                                "melody_source": {
                                                    "part_index": part_index,
                                                    "voice_part_id": voice_part_id,
                                                },
                                            }
                                        ],
                                    }
                                ]
                            }
                        }
                    },
                }
            ],
            "final_message": final_message,
            "include_score": include_score,
        }
    )


class WorkflowThenPreprocessClient:
    def __init__(
        self,
        *,
        workflow_response: str | None = None,
        preprocess_response: str | None = None,
        preprocess_responses: list[str] | None = None,
    ):
        self.workflow_response = workflow_response or _preprocess_workflow_response()
        self.preprocess_response = preprocess_response or _preprocess_plan_response()
        self.preprocess_responses = list(preprocess_responses or [])
        self.preprocess_prompts: list[str] = []

    def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
        if role == LlmRole.PREPROCESS:
            if history:
                self.preprocess_prompts.append(str(history[-1].get("content", "")))
            if self.preprocess_responses:
                return self.preprocess_responses.pop(0)
            return self.preprocess_response
        last = history[-1].get("content", "") if history else ""
        if isinstance(last, str) and last.startswith("Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"):
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": "Please review the derived score.",
                    "include_score": True,
                }
            )
        return self.workflow_response


def _make_router_call_tool():
    def _call_tool(name, arguments):
        if name == "add_solfege_lyric_verse":
            from src.api.solfege import add_solfege_lyric_verse

            return add_solfege_lyric_verse(
                PROJECT_ROOT / arguments["source_musicxml_path"],
                PROJECT_ROOT / arguments["output_musicxml_path"],
                part_ids=arguments["parts"],
                settings=arguments.get("settings"),
            )
        if name == "replace_birthday_name":
            from src.api.birthday_name import replace_birthday_name

            return replace_birthday_name(
                PROJECT_ROOT / arguments["source_musicxml_path"],
                PROJECT_ROOT / arguments["output_musicxml_path"],
                name=arguments.get("name"),
                sung_text=arguments.get("sung_text"),
                voicebank_path=arguments["voicebank"],
                selected_verse_number=arguments.get("selected_verse_number"),
                selected_lyric_selection=arguments.get("selected_lyric_selection"),
            )
        if name == "regenerate_solfege_verses":
            from src.api.solfege import regenerate_solfege_verses

            return regenerate_solfege_verses(
                PROJECT_ROOT / arguments["source_musicxml_path"],
                PROJECT_ROOT / arguments["output_musicxml_path"],
                part_ids=arguments["part_ids"],
                settings=arguments.get("settings"),
            )
        if name == "modify_solfege_settings":
            from src.api.solfege import modify_solfege_settings

            return modify_solfege_settings(
                PROJECT_ROOT / arguments["source_musicxml_path"],
                PROJECT_ROOT / arguments["output_musicxml_path"],
                settings=arguments.get("settings"),
                selected_verse_number=arguments.get("selected_verse_number"),
            )
        if name == "parse_score":
            musicxml_path = arguments.get("musicxml_path")
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "part_name": "Solo", "notes": []}],
                "structure": {},
                "voice_part_signals": {
                    "has_multi_voice_parts": False,
                    "has_missing_lyric_voice_parts": False,
                    "parts": [
                        {
                            "part_index": 0,
                            "multi_voice_part": False,
                            "missing_lyric_voice_parts": [],
                        }
                    ],
                },
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0, "part_name": "Solo"}],
                    "available_verses": [],
                },
                "source_musicxml_path": str(musicxml_path) if musicxml_path else None,
            }
        if name == "preprocess_voice_parts":
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
            }
        if name == "synthesize":
            return {"waveform": [0.0, 0.1, 0.0], "sample_rate": 44100}
        if name == "save_audio":
            rel_path = arguments["output_path"]
            abs_path = PROJECT_ROOT / rel_path
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_bytes(b"RIFFTESTDATA")
            return {
                "audio_base64": "",
                "duration_seconds": 0.01,
                "sample_rate": arguments.get("sample_rate", 44100),
            }
        if name == "list_voicebanks":
            return [{"id": "Dummy", "name": "Dummy", "path": "assets/voicebanks/Dummy"}]
        if name == "get_voicebank_info":
            return {
                "name": "Dummy",
                "languages": [],
                "has_duration_model": False,
                "has_pitch_model": False,
                "has_variance_model": False,
                "speakers": [],
                "sample_rate": 44100,
                "hop_size": 512,
                "use_lang_id": False,
            }
        raise AssertionError(f"Unexpected tool call: {name}")

    return _call_tool


def _auth_headers(token="test-token"):
    return {"Authorization": f"Bearer {token}"}


def _quote_presentation_reply(history) -> str:
    """Present the quote of the latest message-only tool result, as the schema requires.

    A real model answers a quote's tool result under QUOTE_PRESENTATION_SCHEMA,
    so a stub must too; prose is rejected there.
    """
    for entry in reversed(history):
        content = entry.get("content")
        if (
            isinstance(content, str)
            and content.startswith(TOOL_RESULT_PREFIX)
            and "Message-only payload:\n" in content
        ):
            quote = presented_quote(_message_only_payload(content))
            if quote:
                return json.dumps(presentation_for_quote(quote))
    raise AssertionError("no quote to present in the history")


class _QuoteThenSynthesizeClient:
    """Drive the two-turn billable flow the way a real model must.

    `prepare_synthesis_quote` answers through a message-only follow-up, so its
    quote_id never lands in conversation history. A real model can only learn it
    from the `Active synthesis quote awaiting confirmation` block in dynamic
    context, so this stub reads it from there rather than being told it up front.
    Hardcoding the id would let the test pass on information no LLM has.
    """

    def __init__(self, arguments: dict):
        self._arguments = dict(arguments)
        self.quoted = False
        self.observed_quote_ids: list[str] = []

    @staticmethod
    def _quote_id_from_context(prompt_bundle) -> str | None:
        text = getattr(prompt_bundle, "dynamic_prompt_text", None) or str(prompt_bundle)
        marker = "Active synthesis quote awaiting confirmation"
        index = text.find(marker)
        if index < 0:
            return None
        brace = text.find("{", index)
        if brace < 0:
            return None
        depth = 0
        for offset, char in enumerate(text[brace:], start=brace):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    block = text[brace:offset + 1]
                    break
        else:
            return None
        try:
            return json.loads(block).get("quote_id")
        except json.JSONDecodeError:
            return None

    def generate(self, prompt_bundle, history, *, role=None, **kwargs):
        last = history[-1].get("content", "") if history else ""
        if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
            # Tool results never get tool calls back; the quote is presented here.
            self.quoted = True
            if kwargs.get("response_schema") is not None:
                return _quote_presentation_reply(history)
            return json.dumps(
                {"tool_calls": [], "final_message": "Here is the quote.",
                 "include_score": False}
            )
        if not self.quoted:
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "prepare_synthesis_quote",
                         "arguments": dict(self._arguments)}
                    ],
                    "final_message": "Preparing a quote.",
                    "include_score": False,
                }
            )
        quote_id = self._quote_id_from_context(prompt_bundle)
        assert quote_id, (
            "the confirmation turn must carry the active quote_id in dynamic "
            "context; without it no real model could call synthesize"
        )
        self.observed_quote_ids.append(quote_id)
        return json.dumps(
            {
                "tool_calls": [
                    {
                        "name": "synthesize",
                        "arguments": {**self._arguments, "quote_id": quote_id},
                    }
                ],
                "final_message": "Starting synthesis.",
                "include_score": False,
            }
        )


def _render_dummy_take(test_client, app, monkeypatch, session_id):
    """Render the uploaded score's one part with the Dummy voicebank, as a user would.

    The fake parse_score part has no notes or lyrics, so give it a length to
    price and one verse, and treat it as ready to sing: these renders test the
    audio files a take produces, not pricing or the lyric rules. Then quote on
    one turn, confirm on the next, and wait for the finished job.
    """
    verse = {"id": "lyr_1", "number": "1", "name": "Verse 1"}
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    score_summary = dict(snapshot["score_summary"])
    score_summary["duration_seconds"] = 10.0
    score_summary["parts"] = [
        {**part, "lyric_selections": [verse]} for part in score_summary["parts"]
    ]
    # Already the selected verse, so quoting it does not reparse the score.
    score = {**snapshot["current_score"]["score"], "selected_lyric_selection": verse}
    asyncio.run(app.state.sessions.set_score(session_id, score, summary=score_summary))
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    llm_client = _QuoteThenSynthesizeClient(
        {"part_index": 0, "voicebank": "Dummy", "lyric_selection": verse}
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    quote_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing it"}
    )
    assert quote_response.status_code == 200
    assert quote_response.json()["type"] != "chat_progress"
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes, go ahead"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    return _wait_for_progress(test_client, payload["progress_url"])


class _RecordingQuoteClient(_QuoteThenSynthesizeClient):
    """Also records each tool result the model receives, such as the quote."""

    def __init__(self, arguments: dict):
        super().__init__(arguments)
        self.tool_results: list[str] = []
        self.reply_prompts: list[str] = []

    def generate(self, prompt_bundle, history, *, role=None, **kwargs):
        last = history[-1].get("content", "") if history else ""
        if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
            self.tool_results.append(last)
            self.reply_prompts.append(prompt_bundle.dynamic_prompt_text)
        return super().generate(prompt_bundle, history, role=role, **kwargs)


_STALE_LLM_STUB_SKIP = (
    "Stub LLM predates the lyric_selection and billable-quote contracts: it re-emits "
    "the same synthesize call, so synthesis is never reached and some of these spin "
    "until killed. Re-enable once the stub supplies an exact lyric_selection and "
    "drives the two-turn quote flow (see _QuoteThenSynthesizeClient). Pre-existing: "
    "these fail identically at HEAD."
)


def _prepare_app(monkeypatch, overrides=None):
    data_dir = Path("tests/output/backend_data") / uuid.uuid4().hex
    data_dir.mkdir(parents=True, exist_ok=True)
    fake_jobs: dict[str, dict] = {}
    fake_score_storage: dict[str, bytes] = {}
    monkeypatch.setenv("BACKEND_DATA_DIR", str(data_dir))
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setenv("BACKEND_USE_STORAGE", "false")
    monkeypatch.setenv("STORAGE_BUCKET", "test-bucket")
    monkeypatch.setenv("BACKEND_REQUIRE_APP_CHECK", "false")
    import src.backend.main as backend_main
    backend_main._PLAYBACK_SECRET_CACHE.clear()
    def _completed_start(self):
        future = Future()
        future.set_result(None)
        return future

    monkeypatch.setattr(
        "src.backend.mcp_client.McpRouter.start_background",
        _completed_start,
    )
    monkeypatch.setattr(
        "src.backend.mcp_client.McpRouter.stop",
        lambda self, **kwargs: None,
    )
    monkeypatch.setattr(
        "src.backend.main.verify_id_token_claims",
        lambda token: {"uid": "test-user", "email": "test@example.com"},
    )
    # Ordinary API tests use an in-memory Song and have no active Sing All.
    # Tests for the parent Stop/Replace path override this stub explicitly.
    monkeypatch.setattr("src.backend.main.active_job_for_song", lambda *_: None)
    monkeypatch.setattr("src.backend.main._get_maintenance_config", lambda: {"enabled": False})
    monkeypatch.setattr(
        "src.backend.credits.get_or_create_credits",
        lambda user_id, user_email: UserCredits(
            balance=9999,
            reserved=0,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            overdrafted=False,
        ),
    )
    # The chat path reads the live credit balance on every turn to build the
    # prompt. Stub it so API tests never issue a real Firestore RPC just to
    # render credit context; test_credits.py still exercises the real reader.
    monkeypatch.setattr(
        "src.backend.credits.get_credits_by_user_id",
        lambda user_id: UserCredits(
            balance=9999,
            reserved=0,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            overdrafted=False,
        ),
    )
    # Synthesis quotes and the once-per-upload instrumental charge scope are
    # Firestore-backed too. Keep them in memory for the same reason; their
    # transactional behaviour is covered by test_credits.py.
    fake_quotes: dict[str, dict] = {}

    def _fake_create_synthesis_quote(
        *, user_id, session_id, score_id, score_version_no, render_choices, estimate,
        ui_voicebank_at_quote=None,
    ):
        from src.backend.credits import canonical_render_choices_hash

        instrumentals = estimate.get("instrumentals") or {}
        vocal = estimate.get("vocal_part") or {}
        quote_id = f"quote-{len(fake_quotes) + 1}"
        payload = {
            "userId": user_id,
            "sessionId": session_id,
            "scoreId": score_id,
            "scoreVersionNo": int(score_version_no),
            "pricingVersion": int(estimate.get("pricing_version", 1)),
            "renderChoicesHash": canonical_render_choices_hash(render_choices),
            "renderChoices": dict(render_choices),
            "partId": estimate.get("vocal_part_id"),
            "expandRepeats": bool(estimate.get("expand_repeats", True)),
            "vocalDurationSeconds": float(estimate.get("vocal_duration_seconds", 0.0)),
            "vocalPartCredits": int(vocal.get("estimated_credits", 0) or 0),
            "instrumentalCredits": int(instrumentals.get("estimated_credits", 0) or 0),
            "totalEstimatedCredits": int(estimate.get("total_estimated_credits", 0) or 0),
            "instrumentalChargeScope": instrumentals.get("charge_scope"),
            "instrumentalChargeRequired": bool(
                instrumentals.get("charge_required", False)
            ),
            "instrumentalPricingDurationSeconds": instrumentals.get(
                "pricing_duration_seconds"
            ),
            "instrumentalPricingExpandRepeats": instrumentals.get(
                "pricing_expand_repeats"
            ),
            "billingComponents": list(estimate.get("billing_components") or ["vocal"]),
            "uiVoicebankAtQuote": ui_voicebank_at_quote,
            "status": "quoted",
            "createdAt": datetime.now(timezone.utc),
            "expiresAt": datetime.now(timezone.utc) + timedelta(hours=1),
        }
        fake_quotes[quote_id] = payload
        return {
            "quote_id": quote_id,
            "render_choices_hash": payload["renderChoicesHash"],
            **payload,
        }

    def _fake_get_synthesis_quote(quote_id):
        payload = fake_quotes.get(quote_id)
        if payload is None:
            return None
        return {"quote_id": quote_id, **payload}

    monkeypatch.setattr(
        "src.backend.credits.create_synthesis_quote", _fake_create_synthesis_quote
    )
    monkeypatch.setattr(
        "src.backend.credits.get_synthesis_quote", _fake_get_synthesis_quote
    )
    monkeypatch.setattr(
        "src.backend.credits.get_instrumental_charge_state", lambda scope: "unpaid"
    )
    monkeypatch.setattr(
        "src.backend.main.get_instrumental_charge_state", lambda scope: "unpaid"
    )
    monkeypatch.setattr(
        "src.backend.credits.reserve_credits",
        lambda *_, **__: ReserveCreditsResult(status="reserved", estimated_credits=1),
    )
    def _fake_release_credits(
        _user_id,
        job_id,
        *,
        terminal_job_fields=None,
    ):
        if terminal_job_fields:
            payload = fake_jobs.setdefault(job_id, {})
            payload.update(terminal_job_fields)
            payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        _fake_release_credits,
    )
    monkeypatch.setattr("src.backend.main.upload_file", lambda *_, **__: None)
    def _fake_storage_object(storage_path):
        return f"storage:{storage_path}".encode("utf-8")

    monkeypatch.setattr(
        "src.backend.main.download_bytes",
        lambda bucket, storage_path: _fake_storage_object(storage_path),
    )
    monkeypatch.setattr(
        "src.backend.share_serving.object_size",
        lambda bucket, storage_path: len(_fake_storage_object(storage_path)),
    )
    monkeypatch.setattr(
        "src.backend.share_serving.download_byte_range",
        lambda bucket, storage_path, start, end: _fake_storage_object(storage_path)[
            start : end + 1
        ],
    )
    monkeypatch.setattr(
        "src.backend.session.upload_bytes",
        lambda bucket, data, dest_path, content_type=None: fake_score_storage.__setitem__(
            dest_path, data
        ),
    )
    monkeypatch.setattr(
        "src.backend.session.download_bytes",
        lambda bucket, storage_path: fake_score_storage[storage_path],
    )
    # Upload makes the Song's thumbnail. With storage on, keep it in memory
    # rather than uploading it to the real bucket.
    import src.backend.share_serving as share_serving
    from src.backend.score_thumbnail import thumbnail_object_path

    real_store_thumbnail = share_serving.store_thumbnail

    def _fake_store_thumbnail(settings, session_dir, session_id, version, large, small):
        if not settings.backend_use_storage:
            return real_store_thumbnail(settings, session_dir, session_id, version, large, small)
        for size, data in (("large", large), ("small", small)):
            fake_score_storage[thumbnail_object_path(session_id, version, size)] = data

    monkeypatch.setattr(
        "src.backend.share_serving.store_thumbnail", _fake_store_thumbnail
    )
    monkeypatch.setattr("src.backend.orchestrator.upload_file", lambda *_, **__: None)
    monkeypatch.setattr("src.backend.orchestrator.copy_blob", lambda *_, **__: None)

    def _fake_create_job(
        self,
        *,
        job_id: str,
        user_id: str,
        session_id: str,
        status: str,
        input_path: str | None = None,
        render_type: str | None = None,
        originating_turn_id: str | None = None,
        voicebank_metadata: dict | None = None,
        audio_track: dict | None = None,
        expand_repeats: bool | None = None,
        provenance: dict | None = None,
    ) -> None:
        payload = {
            "userId": user_id,
            "sessionId": session_id,
            "status": status,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        if input_path:
            payload["inputPath"] = input_path
        if render_type:
            payload["renderType"] = render_type
        if originating_turn_id:
            payload["originatingTurnId"] = originating_turn_id
        if voicebank_metadata:
            payload.update(voicebank_metadata)
        if audio_track:
            payload["audioTrack"] = audio_track
        if expand_repeats is not None:
            payload["expandRepeats"] = expand_repeats
        if provenance:
            payload.update(provenance)
        fake_jobs[job_id] = payload

    def _fake_update_job(self, job_id: str, **fields) -> None:
        payload = fake_jobs.setdefault(job_id, {})
        payload.update(fields)
        payload["updatedAt"] = datetime.now(timezone.utc).isoformat()

    def _fake_update_job_progress(self, job_id: str, **fields) -> bool:
        payload = fake_jobs.get(job_id)
        if payload is None or payload.get("status") not in {"queued", "running"}:
            return False
        _fake_update_job(self, job_id, **fields)
        return True

    def _fake_get_latest_job_by_session(self, *, user_id: str, session_id: str):
        matches = [
            (job_id, payload)
            for job_id, payload in fake_jobs.items()
            if payload.get("userId") == user_id and payload.get("sessionId") == session_id
        ]
        if not matches:
            return None
        return max(matches, key=lambda item: item[1].get("updatedAt", ""))

    def _fake_list_active_jobs(self, *, user_id: str, session_id: str):
        return [
            (job_id, dict(payload))
            for job_id, payload in fake_jobs.items()
            if payload.get("userId") == user_id
            and payload.get("sessionId") == session_id
            and payload.get("status") in {"queued", "running"}
        ]

    def _fake_get_job_by_id(self, *, job_id: str, user_id: str, session_id: str):
        payload = fake_jobs.get(job_id)
        if not payload:
            return None
        if payload.get("userId") != user_id or payload.get("sessionId") != session_id:
            return None
        return job_id, payload

    monkeypatch.setattr("src.backend.job_store.JobStore.create_job", _fake_create_job)
    monkeypatch.setattr("src.backend.job_store.JobStore.update_job", _fake_update_job)
    monkeypatch.setattr(
        "src.backend.job_store.JobStore.update_job_progress", _fake_update_job_progress
    )
    def _fake_pass_stop_point(self, job_id: str, *, chimera_frames=None) -> bool:
        job = fake_jobs.get(job_id)
        if job is None or job.get("status") == "cancelled":
            return False
        job["pastStopPoint"] = True
        if chimera_frames is not None:
            job["renderFrames"] = chimera_frames
        return True

    monkeypatch.setattr("src.backend.job_store.JobStore.pass_stop_point", _fake_pass_stop_point)
    monkeypatch.setattr(
        "src.backend.job_store.JobStore.get_latest_job_by_session",
        _fake_get_latest_job_by_session,
    )
    monkeypatch.setattr("src.backend.job_store.JobStore.get_job_by_id", _fake_get_job_by_id)
    monkeypatch.setattr("src.backend.job_store.JobStore.list_active_jobs", _fake_list_active_jobs)

    def _fake_list_session_jobs(self, *, user_id: str, session_id: str):
        # Insertion order is creation order, so this is oldest first.
        return [
            (job_id, dict(payload))
            for job_id, payload in fake_jobs.items()
            if payload.get("userId") == user_id and payload.get("sessionId") == session_id
        ]

    monkeypatch.setattr("src.backend.job_store.JobStore.list_session_jobs", _fake_list_session_jobs)
    monkeypatch.setattr(
        "src.backend.job_store.JobStore.get_jobs",
        lambda self, job_ids: {
            job_id: dict(fake_jobs[job_id]) for job_id in job_ids if job_id in fake_jobs
        },
    )
    monkeypatch.setattr(
        "src.backend.job_store.JobStore.get_job",
        lambda self, job_id: dict(fake_jobs[job_id]) if job_id in fake_jobs else None,
    )

    def _fake_complete_and_settle(
        user_id: str,
        job_id: str,
        session_id: str,
        duration_seconds: float,
        *,
        output_path: str | None = None,
        audio_url: str | None = None,
        lossless_output_path: str | None = None,
        performance_midi: dict | None = None,
        performance_midi_paths: dict | None = None,
    ) -> CompleteJobAndSettleCreditsResult:
        payload = fake_jobs.setdefault(job_id, {})
        payload.update(
            {
                "userId": user_id,
                "sessionId": session_id,
                "status": "completed",
                "step": "done",
                "message": "Your take is ready.",
                "progress": 1.0,
                "audioUrl": audio_url,
                "outputPath": output_path,
                "losslessOutputPath": lossless_output_path,
                "losslessAudioFormat": "wav" if lossless_output_path else None,
                "actualDurationSeconds": float(duration_seconds),
                "consumedCredits": 1,
                "performanceMidi": performance_midi,
                "performanceMidiPaths": performance_midi_paths,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }
        )
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled",
            actual_credits=1,
            overdrafted=False,
        )

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        _fake_complete_and_settle,
    )
    if overrides:
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)
    if overrides and (
        str(overrides.get("APP_ENV", "")).lower() == "prod"
        or str(overrides.get("SESSION_STORE", "")).lower() == "firestore"
    ):
        monkeypatch.setattr("src.backend.main.FirestoreSessionStore", SessionStore)
    app = create_app()
    app.state.router.call_tool = _make_router_call_tool()
    return app, data_dir


@pytest.fixture
def client(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        yield test_client, app
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.fixture
def client_with_env(monkeypatch, request):
    overrides = getattr(request, "param", {}) or {}
    app, data_dir = _prepare_app(monkeypatch, overrides=overrides)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        yield test_client, app
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def _create_session(test_client):
    response = test_client.post("/sessions")
    assert response.status_code == 200
    payload = response.json()
    assert "session_id" in payload
    return payload["session_id"]


def _signed_audio_url(app, session_id, file_name, resource_path):
    """A playback URL signed for one stored file, as a finished render hands out."""
    token = issue_playback_token(
        _load_playback_token_secret(app.state.settings),
        user_id="test-user",
        session_id=session_id,
        file_name=file_name,
        ttl_seconds=300,
        resource_path=resource_path,
    )
    query = urlencode({"file": file_name, "playback_token": token})
    return f"/sessions/{session_id}/audio?{query}"


def test_healthz_is_lightweight(client):
    test_client, _ = client

    response = test_client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readyz_reports_mcp_readiness(client):
    test_client, _ = client

    response = test_client.get("/readyz")

    assert response.status_code == 503
    payload = response.json()
    assert payload["ready"] is False
    assert payload["mcp"]["status"] == "not_started"


def test_readyz_requires_both_workers_and_rejects_draining_instance(client, monkeypatch):
    test_client, app = client
    router = app.state.router
    workers = {"cpu": True, "gpu": False}
    monkeypatch.setattr(router._cpu, "is_ready", lambda: workers["cpu"])
    monkeypatch.setattr(router._gpu, "is_ready", lambda: workers["gpu"])
    router._startup_ready.set()

    response = test_client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"

    workers["gpu"] = True
    response = test_client.get("/readyz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["ready"] is True
    assert payload["mcp"]["workers"] == {"cpu": True, "gpu": True}

    router.begin_shutdown()
    response = test_client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["status"] == "draining"


@pytest.mark.parametrize("client_with_env", [{"MCP_START_ON_FIRST_CALL": "true"}], indirect=True)
def test_api_starting_mcp_on_first_call_is_ready_before_mcp_starts(client_with_env):
    """The request-billed API in prod: a cold start serves share links without waiting for MCP."""
    test_client, app = client_with_env

    response = test_client.get("/readyz")

    assert response.status_code == 200
    assert response.json()["mcp"]["status"] == "on_demand"
    assert app.state.router._startup_future is None


def test_upload_interrupted_by_shutdown_returns_temporary_unavailability(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)

    def interrupted_call(name, arguments):
        raise McpShuttingDownError("MCP router is shutting down.")

    monkeypatch.setattr(app.state.router, "call_tool", interrupted_call)
    response = _upload_score(test_client, session_id)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "backend_shutting_down"
    assert response.headers["Retry-After"] == "10"


def test_upload_waiting_for_worker_returns_temporary_unavailability(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)

    def unavailable_call(name, arguments):
        raise McpWorkerUnavailableError(McpWorkerUnavailableError.user_message)

    monkeypatch.setattr(app.state.router, "call_tool", unavailable_call)
    response = _upload_score(test_client, session_id)

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "backend_unavailable",
        "message": McpWorkerUnavailableError.user_message,
    }
    assert response.headers["Retry-After"] == "10"


def _upload_score(test_client, session_id, filename="score.xml", content=None):
    xml = content if content is not None else b"<score-partwise version='3.1'></score-partwise>"
    content = xml
    content_type = "application/xml"
    if filename.endswith(".mxl"):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(
                "META-INF/container.xml",
                (
                    "<?xml version='1.0' encoding='UTF-8'?>"
                    "<container version='1.0' "
                    "xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
                    "<rootfiles><rootfile full-path='score.xml' "
                    "media-type='application/vnd.recordare.musicxml+xml'/>"
                    "</rootfiles></container>"
                ),
            )
            zf.writestr("score.xml", xml)
        content = archive.getvalue()
        content_type = "application/vnd.recordare.musicxml"
    files = {"file": (filename, content, content_type)}
    return test_client.post(f"/sessions/{session_id}/upload", files=files)


def _build_mxl_archive(
    *,
    score_xml: bytes = b"<score-partwise version='3.1'></score-partwise>",
    container_xml: bytes | None = None,
) -> bytes:
    if container_xml is None:
        container_xml = (
            b"<?xml version='1.0' encoding='UTF-8'?>"
            b"<container version='1.0' "
            b"xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
            b"<rootfiles><rootfile full-path='score.xml' "
            b"media-type='application/vnd.recordare.musicxml+xml'/>"
            b"</rootfiles></container>"
        )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("score.xml", score_xml)
    return archive.getvalue()


def _wait_for_progress(test_client, progress_url, timeout_seconds=10.0):
    deadline = time.time() + timeout_seconds
    last_payload = None
    while time.time() < deadline:
        response = test_client.get(progress_url)
        assert response.status_code == 200
        payload = response.json()
        last_payload = payload
        if payload.get("status") in ("done", "error", "action_required"):
            return payload
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for progress: {last_payload}")


def _reject_non_json_constant(constant):
    # Python accepts NaN and Infinity; browsers' JSON.parse does not.
    raise ValueError(f"{constant} is not valid JSON")


def _parse_sse_events(response):
    events = []
    for block in response.text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        if data_lines:
            events.append(
                (
                    event_name,
                    json.loads(
                        "\n".join(data_lines), parse_constant=_reject_non_json_constant
                    ),
                )
            )
    return events


def _resolve_review_response(test_client, payload):
    if payload["type"] == "chat_progress":
        resolved = _wait_for_progress(test_client, payload["progress_url"])
        assert bool(resolved.get("review_required")) is True
        return resolved
    assert payload["type"] == "chat_text"
    assert bool(payload.get("review_required")) is True
    return payload


def test_create_session_returns_id(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    assert isinstance(session_id, str)
    assert len(session_id) > 0


def test_progress_can_refresh_an_older_job_after_newer_audio_exists(client):
    test_client, app = client
    session_id = _create_session(test_client)

    app.state.job_store.create_job(
        job_id="first-job",
        user_id="test-user",
        session_id=session_id,
        status="completed",
    )
    app.state.job_store.update_job(
        "first-job",
        status="completed",
        audioUrl=f"/sessions/{session_id}/audio?file=first.wav",
        outputPath=f"sessions/test-user/{session_id}/jobs/first-job/output.wav",
    )
    time.sleep(0.01)
    app.state.job_store.create_job(
        job_id="second-job",
        user_id="test-user",
        session_id=session_id,
        status="completed",
    )
    app.state.job_store.update_job(
        "second-job",
        status="completed",
        audioUrl=f"/sessions/{session_id}/audio?file=second.wav",
        outputPath=f"sessions/test-user/{session_id}/jobs/second-job/output.wav",
    )

    latest_response = test_client.get(f"/sessions/{session_id}/progress")
    assert latest_response.status_code == 200
    latest_payload = latest_response.json()
    assert latest_payload == {"status": "idle"}

    first_response = test_client.get(f"/sessions/{session_id}/progress?job_id=first-job")
    assert first_response.status_code == 200
    first_payload = first_response.json()
    assert first_payload["job_id"] == "first-job"
    assert "file=first.wav" in first_payload["audio_url"]


def test_export_mix_source_resolver_prefers_lossless_output_path(client, tmp_path):
    _test_client, app = client
    session_id = "lossless-source-session"
    session_dir = app.state.sessions.session_dir(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    mp3_path = session_dir / "source.mp3"
    wav_path = session_dir / "source.wav"
    mp3_path.write_bytes(b"mp3")
    wav_path.write_bytes(b"wav")

    resolved = asyncio.run(
        _resolve_export_mix_source_path(
            settings=app.state.settings,
            sessions=app.state.sessions,
            session_id=session_id,
            user_id="test-user",
            source_job_id="source-job",
            source_data={
                "status": "completed",
                "outputPath": str(mp3_path.relative_to(app.state.settings.project_root)),
                "losslessOutputPath": str(wav_path.relative_to(app.state.settings.project_root)),
                "audioTrack": {"part_id": "P1"},
            },
            work_dir=tmp_path,
            requested_part_id="P1",
        )
    )

    assert resolved == wav_path.resolve()


def test_single_track_export_uses_total_track_count_only():
    unity_track = ExportMixTrackRequest(job_id="job-1", part_id="part-1")
    adjusted_track = ExportMixTrackRequest(
        job_id="job-1",
        part_id="part-1",
        volume=0.8,
    )

    assert _is_noop_single_track_export([unity_track]) is True
    assert _is_noop_single_track_export([adjusted_track]) is True
    assert _is_noop_single_track_export([
        ExportMixTrackRequest(job_id="job-1", part_id="part-1", muted=True, volume=0)
    ]) is True
    assert _is_noop_single_track_export([unity_track, unity_track]) is False


_EXPORT_MIX_ENABLED = {"BACKEND_EXPORT_MIX_ENABLED": "true"}


def test_export_mix_is_unavailable_unless_enabled(client, monkeypatch):
    """The billable server-side mix is retired; its endpoint stays off by default."""
    test_client, _app = client
    session_id = _create_session(test_client)

    def fail_if_reserved(*_args, **_kwargs):
        raise AssertionError("A disabled export must not reserve credits.")

    monkeypatch.setattr("src.backend.credits.reserve_credits", fail_if_reserved)
    response = test_client.post(
        f"/sessions/{session_id}/export-mix",
        json={
            "format": "wav",
            "billing_reference_job_id": "job-1",
            "tracks": [
                {"job_id": "job-1", "part_id": "part-1", "volume": 1, "muted": False, "solo": False},
                {"job_id": "job-2", "part_id": "part-2", "volume": 1, "muted": False, "solo": False},
            ],
        },
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Export mix is not available."


@pytest.mark.parametrize("client_with_env", [_EXPORT_MIX_ENABLED], indirect=True)
@pytest.mark.parametrize("volume,muted,solo", [(1, False, False), (0.8, False, True), (0, True, False)])
def test_export_mix_rejects_noop_before_credit_reservation(client_with_env, monkeypatch, volume, muted, solo):
    test_client, _app = client_with_env
    session_id = _create_session(test_client)
    reserve_called = False

    def fail_if_reserved(*_args, **_kwargs):
        nonlocal reserve_called
        reserve_called = True
        raise AssertionError("No-op export must not reserve credits.")

    monkeypatch.setattr("src.backend.credits.reserve_credits", fail_if_reserved)
    response = test_client.post(
        f"/sessions/{session_id}/export-mix",
        json={
            "format": "wav",
            "billing_reference_job_id": "job-1",
            "tracks": [
                {
                    "job_id": "job-1",
                    "part_id": "part-1",
                    "volume": volume,
                    "muted": muted,
                    "solo": solo,
                }
            ],
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "single_track_export_not_required"
    assert reserve_called is False


def test_missing_auth_header_returns_401(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        response = test_client.post("/sessions")
        assert response.status_code == 401
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_query_token_auth_is_rejected(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        response = test_client.post("/sessions?id_token=test-token")
        assert response.status_code == 401
        assert response.json()["detail"] == "Missing Authorization header."
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_maintenance_blocks_credits_without_bootstrap(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch, overrides={"APP_ENV": "prod"})
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    calls = {"credits": 0}

    monkeypatch.setattr(
        "src.backend.main._get_maintenance_config",
        lambda: {
            "enabled": True,
            "message": "Production testing is in progress.",
            "allowedEmails": [],
            "allowedUids": [],
        },
    )

    def _unexpected_credit_bootstrap(user_id, user_email):
        calls["credits"] += 1
        return UserCredits(balance=1, reserved=0, expires_at=None, overdrafted=False)

    monkeypatch.setattr("src.backend.credits.get_or_create_credits", _unexpected_credit_bootstrap)

    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        response = test_client.get("/credits")
        assert response.status_code == 503
        assert response.json()["detail"] == "Production testing is in progress."
        assert calls["credits"] == 0

    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_maintenance_status_does_not_expose_allowlist(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch, overrides={"APP_ENV": "prod"})
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")

    monkeypatch.setattr(
        "src.backend.main._get_maintenance_config",
        lambda: {
            "enabled": True,
            "message": "Production testing is in progress.",
            "allowedEmails": ["someone@example.com"],
            "allowedUids": ["other-user"],
        },
    )

    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        response = test_client.get("/maintenance/status")
        assert response.status_code == 200
        payload = response.json()
        assert payload == {
            "enabled": True,
            "allowed": False,
            "message": "Production testing is in progress.",
        }
        assert "allowedEmails" not in payload
        assert "allowedUids" not in payload

    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_maintenance_status_requires_auth(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch, overrides={"APP_ENV": "prod"})
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")

    with TestClient(app) as test_client:
        response = test_client.get("/maintenance/status")
        assert response.status_code == 401

    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_maintenance_allows_allowlisted_email_to_bootstrap(monkeypatch):
    app, data_dir = _prepare_app(monkeypatch, overrides={"APP_ENV": "prod"})
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    calls = {"credits": 0}

    monkeypatch.setattr(
        "src.backend.main._get_maintenance_config",
        lambda: {
            "enabled": True,
            "message": "Production testing is in progress.",
            "allowedEmails": ["test@example.com"],
            "allowedUids": [],
        },
    )

    def _credit_bootstrap(user_id, user_email):
        calls["credits"] += 1
        return UserCredits(balance=8, reserved=0, expires_at=None, overdrafted=False)

    monkeypatch.setattr("src.backend.credits.get_or_create_credits", _credit_bootstrap)

    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        response = test_client.get("/credits")
        assert response.status_code == 200
        assert response.json()["balance"] == 8
        assert calls["credits"] == 1

    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.parametrize(
    "client_with_env",
    [{"LLM_MAX_MESSAGE_CHARS": "5"}],
    indirect=True,
)
def test_rejects_too_long_message(client_with_env):
    test_client, _ = client_with_env
    response = test_client.post("/sessions")
    assert response.status_code == 200
    session_id = response.json()["session_id"]
    _upload_score(test_client, session_id)
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "too long"}
    )
    assert response.status_code == 400


def test_upload_musicxml_parses_and_saves(client):
    test_client, app = client
    session_id = _create_session(test_client)
    response = _upload_score(test_client, session_id)
    assert response.status_code == 200
    payload = response.json()
    assert payload["parsed"] is True
    assert payload["session_id"] == session_id
    # The browser renders the MusicXML; it only needs the version.
    assert payload["current_score"] == {"version": 1}
    assert payload["performance_midi"] is None
    score_path = app.state.settings.sessions_dir / session_id / "scores" / payload["score_id"] / "upload" / "score.xml"
    assert score_path.exists()
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["current_score"]["version"] == 1
    assert snapshot["original_score"] == snapshot["current_score"]["score"]
    assert "instrumental_midi_source_signature" not in snapshot["files"]
    assert not list(score_path.parent.glob("*.mid"))


def test_upload_refuses_active_session_work_before_parsing(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    monkeypatch.setattr(
        app.state.job_store,
        "list_active_jobs",
        lambda *, user_id, session_id: [("running-job", {"status": "running"})],
    )
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("score.xml", b"not MusicXML", "application/xml")},
    )
    assert response.status_code == 409
    assert response.json() == {
        "code": "work_running", "message": backend_message("upload.work_running")
    }


def test_stop_session_reports_jobs_and_sets_latest_turn_marker(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    asyncio.run(app.state.sessions.append_history(session_id, "user", "first"))
    latest = asyncio.run(app.state.sessions.append_history(session_id, "user", "second"))
    jobs = [
        ("take", {"jobKind": "synthesis", "status": "running"}),
        ("mix", {"jobKind": "export_mix", "status": "queued"}),
        ("prep", {"jobKind": "preprocess", "status": "running"}),
    ]
    monkeypatch.setattr(app.state.job_store, "list_active_jobs", lambda **_: jobs)
    monkeypatch.setattr(
        app.state.job_store, "stop_job", lambda job_id: "too_late" if job_id == "mix" else "stopped"
    )
    monkeypatch.setattr("src.backend.main._release_stopped_reservation", lambda **_: asyncio.sleep(0, result=7))

    response = test_client.post(f"/sessions/{session_id}/stop")
    assert response.status_code == 200
    assert response.json() == {
        "result": "stopped",
        "singAll": None,
        "jobs": [
            {"jobId": "take", "jobKind": "synthesis", "result": "stopped", "refundedCredits": 7},
            {"jobId": "mix", "jobKind": "export_mix", "result": "too_late", "refundedCredits": 0},
            {"jobId": "prep", "jobKind": "preprocess", "result": "stopped", "refundedCredits": 0},
        ],
    }
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["files"]["stopTurnId"] == latest["id"]
    assert snapshot["history"][-1]["role"] == "assistant"
    assert "7 credits" in snapshot["history"][-2]["content"]
    assert snapshot["history"][-1]["content"] == backend_message("job.stop_split_history")


@pytest.mark.parametrize("too_late", [False, True])
def test_stop_session_reports_parent_without_listing_its_child(client, monkeypatch, too_late):
    test_client, app = client
    session_id = _create_session(test_client)
    parent = {
        "jobId": "made-up-parent", "status": "running", "stage": "singing",
        "revision": 0, "items": [{"type": "take", "childJobId": "made-up-child",
                                  "status": "running"}],
    }
    monkeypatch.setattr("src.backend.main.active_job_for_song", lambda *_: parent)
    monkeypatch.setattr("src.backend.main.load_sing_all_job", lambda *_: parent)
    def request_cancel(_job_id, fields, **_kwargs):
        parent.update(fields)
        return True
    monkeypatch.setattr("src.backend.main.apply_sing_all_job", request_cancel)
    async def reconcile(_self, _job_id):
        if not too_late:
            parent["status"] = "cancelled"
    monkeypatch.setattr("src.backend.main.SingAllRunner.reconcile", reconcile)
    monkeypatch.setattr(app.state.job_store, "list_active_jobs", lambda **_: [
        ("made-up-child", {"jobKind": "synthesis", "parentJobId": "made-up-parent",
                            "status": "running"}),
    ])
    monkeypatch.setattr(app.state.job_store, "get_job", lambda *_: {
        "status": "running", "pastStopPoint": too_late,
    })
    response = test_client.post(f"/sessions/{session_id}/stop")
    assert response.status_code == 200
    assert response.json() == {
        "result": "too_late" if too_late else "stopped", "jobs": [],
        "singAll": {"jobId": "made-up-parent",
                    "result": "too_late" if too_late else "stopping"},
    }


def test_sing_all_sweep_route_reconciles_each_running_parent(client, monkeypatch):
    test_client, _app = client
    seen = []
    async def accept_worker(_request, route):
        seen.append(route.kind)
    async def reconcile(_self, job_id, *, sweep=False):
        seen.append((job_id, sweep))
    monkeypatch.setattr("src.backend.main._require_worker_caller", accept_worker)
    monkeypatch.setattr("src.backend.main.running_sing_all_jobs",
                        lambda: ["made-up-parent-a", "made-up-parent-b"])
    monkeypatch.setattr("src.backend.main.SingAllRunner.reconcile", reconcile)
    response = test_client.post("/internal/sing-all/sweep")
    assert response.status_code == 200 and response.json() == {"status": "done"}
    assert seen == ["sing_all_reconcile", ("made-up-parent-a", True),
                    ("made-up-parent-b", True)]


def test_stopped_job_release_reports_reserved_credits(client, firestore_emulator, monkeypatch):
    from google.cloud import firestore
    from src.backend.main import _release_stopped_reservation

    _test_client, app = client
    job_id = f"synthetic-stopped-{uuid.uuid4().hex}"
    db = firestore.Client(project="demo-project")
    monkeypatch.setattr("src.backend.main.get_firestore_client", lambda: db)
    reservation_ref = db.collection("credit_reservations").document(job_id)
    reservation_ref.set({"estimatedCredits": 7, "status": "reserved", "userId": "test-user"})
    releases = []

    def release(user_id, released_job_id):
        releases.append((user_id, released_job_id))
        reservation_ref.set({"status": "released"}, merge=True)
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", release)
    try:
        refunded = asyncio.run(_release_stopped_reservation(
            settings=app.state.settings, user_id="test-user", job_id=job_id,
        ))
        assert refunded == 7
        assert releases == [("test-user", job_id)]
        assert reservation_ref.get().to_dict()["status"] == "released"
    finally:
        reservation_ref.delete()


def test_stopped_job_release_failure_marks_reconciliation(client, firestore_emulator, monkeypatch):
    from google.cloud import firestore
    from src.backend.main import _release_stopped_reservation

    _test_client, app = client
    job_id = f"synthetic-stopped-{uuid.uuid4().hex}"
    db = firestore.Client(project="demo-project")
    monkeypatch.setattr("src.backend.main.get_firestore_client", lambda: db)
    reservation_ref = db.collection("credit_reservations").document(job_id)
    reservation_ref.set({"estimatedCredits": 7, "status": "reserved", "userId": "test-user"})
    marked = []
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 1)
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda *a, **k: ReleaseCreditsResult(status="infra_error"),
    )
    monkeypatch.setattr(
        "src.backend.credits.mark_reservation_reconciliation_required",
        lambda *a, **k: marked.append((a, k)) or True,
    )
    try:
        refunded = asyncio.run(_release_stopped_reservation(
            settings=app.state.settings, user_id="test-user", job_id=job_id,
        ))
        assert refunded == 0
        assert marked and marked[0][0] == ("test-user", job_id)
    finally:
        reservation_ref.delete()


def test_stop_session_hides_other_owners_session(client):
    test_client, app = client
    other = asyncio.run(app.state.sessions.create_session("other-user"))
    response = test_client.post(f"/sessions/{other.id}/stop")
    assert response.status_code == 404


@pytest.mark.parametrize("llm_fails", [False, True])
def test_stop_drops_in_flight_chat_llm_reply(client, monkeypatch, llm_fails):
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    entered = threading.Event()
    release = threading.Event()

    class SlowLlm:
        def generate(self, *args, **kwargs):
            entered.set()
            assert release.wait(10)
            if llm_fails:
                raise RuntimeError("Synthetic LLM failure after stop")
            return json.dumps({"message": "This reply must be dropped", "tool_calls": []})

    app.state.orchestrator._llm_client = SlowLlm()
    monkeypatch.setattr(app.state.job_store, "list_active_jobs", lambda **_: [])
    output = {}

    def send_chat():
        output["response"] = test_client.post(
            f"/sessions/{session_id}/chat", json={"message": "hello"}
        )

    chat_thread = threading.Thread(target=send_chat)
    chat_thread.start()
    try:
        assert entered.wait(10)
        stop = test_client.post(f"/sessions/{session_id}/stop")
        assert stop.status_code == 200
        assert stop.json()["result"] == "nothing_running"
    finally:
        release.set()
        chat_thread.join(timeout=10)
    assert not chat_thread.is_alive()
    response = output["response"]
    assert response.status_code == 200
    assert response.json() == {"type": "chat_text", "message": "Stopped.", "stopped": True}
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["history"][-1]["content"] == "Stopped."


def test_old_stop_marker_does_not_stop_next_chat_turn(client):
    import src.backend.orchestrator as orchestrator_module

    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    prior = asyncio.run(app.state.sessions.append_history(session_id, "user", "prior"))
    asyncio.run(app.state.sessions.set_metadata(session_id, "stopTurnId", prior["id"]))

    class FakeLlm:
        def generate(self, *args, **kwargs):
            budget = orchestrator_module._llm_turn_budget.get()
            assert budget.stop_turn_id and budget.stop_turn_id != prior["id"]
            return json.dumps({
                "tool_calls": [], "final_message": "Current reply.", "include_score": False,
            })

    app.state.orchestrator._llm_client = FakeLlm()
    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "current"})
    assert response.status_code == 200
    assert response.json()["message"] == "Current reply."
    assert response.json().get("stopped") is not True


def test_chat_stop_marker_skips_next_tool_call(client):
    import src.backend.orchestrator as orchestrator_module

    test_client, app = client
    session_id = _create_session(test_client)
    app.state.router.call_tool = lambda *a, **k: pytest.fail("Stopped tool must not run")

    async def scenario():
        await app.state.sessions.set_metadata(session_id, "stopTurnId", "current-turn")
        token = orchestrator_module._llm_turn_budget.set(
            orchestrator_module._LlmTurnBudget(
                reference="current", started_at=time.monotonic(),
                stop_session_id=session_id, stop_user_id="test-user",
                stop_turn_id="current-turn", stop_loop=asyncio.get_running_loop(),
            )
        )
        try:
            with pytest.raises(orchestrator_module.ChatTurnStopped):
                await app.state.orchestrator._execute_tool_calls(
                    session_id, {"parts": []},
                    [ToolCall(name="reparse", arguments={})],
                    user_id="test-user", score_summary=None,
                    user_email="synthetic@example.invalid", explicit_verse_number=None,
                )
        finally:
            orchestrator_module._llm_turn_budget.reset(token)

    asyncio.run(scenario())


def test_stopped_mcp_take_keeps_cancelled_job_and_does_not_retry(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stopped-take"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )
    calls = []
    released = []

    async def no_midi(*args, **kwargs):
        return None, None

    def call_tool(name, arguments):
        assert name == "synthesize"
        app.state.job_store.update_job(
            job_id, status="cancelled", cancelledBy="user", step="cancelled",
            message="Stopped.", progress=1.0,
        )
        return {"status": "stopped"}

    async def on_interrupt():
        calls.append("retry")
        return True

    monkeypatch.setattr(
        app.state.orchestrator, "_ensure_instrumental_midi_artifacts", no_midi
    )
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda user_id, released_job_id, **kwargs:
        released.append((user_id, released_job_id, kwargs))
        or ReleaseCreditsResult(status="released"),
    )
    app.state.router.call_tool = call_tool
    asyncio.run(app.state.orchestrator._run_synthesis_job(
        session_id, {"parts": []}, {"voicebank": "Dummy"}, job_id, "test-user",
        input_path=None, storage_input_path=None, job_input_storage_path=None,
        output_storage_path=None, on_interrupt=on_interrupt,
    ))
    job = app.state.job_store.get_job(job_id)
    assert job["status"] == "cancelled"
    assert job["message"] == "Stopped."
    assert calls == []
    assert released == [("test-user", job_id, {})]


def test_take_stop_read_error_keeps_render_and_failure_finalization(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "synthetic-stop-read-error"
    store = app.state.job_store
    store.create_job(job_id=job_id, user_id="test-user", session_id=session_id, status="queued")
    real_get_job = store.get_job
    render_calls = []
    releases = []

    async def no_midi(*args, **kwargs):
        return None, None

    async def render(*args, **kwargs):
        render_calls.append(job_id)
        raise RuntimeError("Synthetic render failure")

    def unreadable_job(_job_id):
        raise RuntimeError("Synthetic stop-check read failure")

    def release_credits(user_id, released_job_id, **kwargs):
        releases.append((user_id, released_job_id))
        store.update_job(released_job_id, **kwargs["terminal_job_fields"])
        return ReleaseCreditsResult(status="released")

    orchestrator = app.state.orchestrator
    monkeypatch.setattr(orchestrator, "_ensure_instrumental_midi_artifacts", no_midi)
    monkeypatch.setattr(orchestrator, "_synthesize", render)
    monkeypatch.setattr(orchestrator._job_store, "get_job", unreadable_job)
    monkeypatch.setattr("src.backend.credits.release_credits", release_credits)

    asyncio.run(orchestrator._run_synthesis_job(
        session_id, {"parts": []}, {"voicebank": "Dummy"}, job_id, "test-user",
        input_path=None, storage_input_path=None, job_input_storage_path=None,
        output_storage_path=None,
    ))

    assert render_calls == [job_id]
    assert releases == [("test-user", job_id)]
    assert real_get_job(job_id)["status"] == "failed"


def test_stopped_queued_take_never_calls_synthesis(client):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stopped-queued-take"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )
    app.state.job_store.update_job(
        job_id, status="cancelled", cancelledBy="user", step="cancelled",
        message="Stopped.", progress=1.0,
    )
    app.state.router.call_tool = lambda *args, **kwargs: pytest.fail("MCP must not run")
    asyncio.run(app.state.orchestrator._run_synthesis_job(
        session_id, {"parts": []}, {"voicebank": "Dummy"}, job_id, "test-user",
        input_path=None, storage_input_path=None, job_input_storage_path=None,
        output_storage_path=None,
    ))
    assert app.state.job_store.get_job(job_id)["status"] == "cancelled"


def test_synthesis_lease_heartbeat_records_user_stop_without_cancelling_worker(client, monkeypatch):
    _test_client, app = client
    job_id = "heartbeat-stop"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id="synthetic-song", status="running"
    )
    app.state.job_store.update_job(job_id, status="cancelled", cancelledBy="user")
    monkeypatch.setattr(app.state.orchestrator._job_store, "renew_job_lease", lambda *a, **k: False)

    async def scenario():
        observed = asyncio.Event()
        await app.state.orchestrator._renew_job_lease_until_cancelled(
            "synthesis", job_id, worker_id="synthetic-worker", lease_seconds=0.01,
            user_stop_observed=observed,
        )
        assert observed.is_set()
        assert not asyncio.current_task().cancelled()

    asyncio.run(scenario())


@pytest.mark.parametrize("stop_wins", [True, False])
def test_export_mix_stop_point_controls_upload_and_settlement(client, monkeypatch, tmp_path, stop_wins):
    from src.backend.main import _run_export_mix_job
    from src.backend.reverb import DRY

    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "synthetic-export"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )
    app.state.job_store.create_job(
        job_id="synthetic-source", user_id="test-user", session_id=session_id,
        status="completed",
    )
    object.__setattr__(app.state.settings, "backend_use_storage", True)
    events = []

    async def source_path(**kwargs):
        return tmp_path / "source.wav"

    def render(_sources, output_path, *, progress_callback, reverb):
        assert reverb == DRY
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"synthetic wav")
        return {"duration_seconds": 1.0}

    def pass_stop_point(_job_id):
        if stop_wins:
            app.state.job_store.update_job(
                job_id, status="cancelled", cancelledBy="user", step="cancelled",
                message="Stopped.", progress=1.0,
            )
            return False
        events.append("passed")
        return True

    async def release(**kwargs):
        events.append("released")
        return 1

    def settle(*args, **kwargs):
        events.append("settled")
        app.state.job_store.update_job(job_id, status="completed")
        return SimpleNamespace(status="completed_and_settled")

    monkeypatch.setattr("src.backend.main._resolve_export_mix_source_path", source_path)
    monkeypatch.setattr("src.backend.main.render_mix_to_wav", render)
    monkeypatch.setattr("src.backend.main.upload_file", lambda *a, **k: events.append("uploaded"))
    monkeypatch.setattr("src.backend.main._release_stopped_reservation", release)
    monkeypatch.setattr("src.backend.credits.settle_export_mix_credits_and_complete_job", settle)
    monkeypatch.setattr(app.state.job_store, "pass_stop_point", pass_stop_point)
    asyncio.run(_run_export_mix_job(
        settings=app.state.settings, sessions=app.state.sessions,
        job_store=app.state.job_store, session_id=session_id, user_id="test-user",
        job_id=job_id,
        tracks=[ExportMixTrackRequest(job_id="synthetic-source", part_id="P1")],
        reverb=DRY,
        billable_duration_seconds=1.0,
    ))
    job = app.state.job_store.get_job(job_id)
    if stop_wins:
        assert job["status"] == "cancelled"
        assert events == ["released"]
    else:
        assert job["status"] == "completed"
        assert events == ["passed", "uploaded", "settled"]


def test_inline_preprocess_does_not_inherit_chat_stop_marker(client, monkeypatch):
    import src.backend.orchestrator as orchestrator_module

    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "synthetic-preprocess"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )
    calls = []

    class FakeLlm:
        def generate(self, *args, **kwargs):
            calls.append("llm")
            return "{}"

    app.state.orchestrator._llm_client = FakeLlm()

    async def workflow(*args, **kwargs):
        await asyncio.to_thread(
            app.state.orchestrator._call_llm_client_generate,
            "synthetic prompt", [], LlmRole.DEFAULT,
        )
        return {"type": "chat_text", "message": "Split complete."}

    monkeypatch.setattr(app.state.orchestrator, "_run_llm_tool_workflow", workflow)

    async def scenario():
        await app.state.sessions.set_metadata(session_id, "stopTurnId", "stopped-turn")
        token = orchestrator_module._llm_turn_budget.set(
            orchestrator_module._LlmTurnBudget(
                reference="synthetic", started_at=time.monotonic(),
                stop_session_id=session_id, stop_user_id="test-user",
                stop_turn_id="stopped-turn", stop_loop=asyncio.get_running_loop(),
            )
        )
        try:
            await app.state.orchestrator._run_preprocess_job(
                session_id, {"parts": []},
                [ToolCall(name="reparse", arguments={})], job_id,
                "test-user", "synthetic@example.invalid",
                initial_message="Preparing...", initial_thought_summary="",
            )
        finally:
            orchestrator_module._llm_turn_budget.reset(token)

    asyncio.run(scenario())
    assert calls == ["llm"]
    assert app.state.job_store.get_job(job_id)["status"] == "completed"


@pytest.mark.parametrize("action", ["stop_before", "stop_after", "replace_before"])
def test_preprocess_stop_point_controls_score_publication(client, monkeypatch, action):
    test_client, app = client
    session_id = _create_session(test_client)
    first_score_id = _upload_score(test_client, session_id).json()["score_id"]
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    job_id = f"split-{action}"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id,
        status="queued", provenance={"scoreId": first_score_id},
    )
    app.state.job_store.update_job(job_id, jobKind="preprocess")
    def stop_job(active_job_id):
        job = app.state.job_store.get_job(active_job_id)
        if job.get("pastStopPoint") or job.get("status") not in {"queued", "running"}:
            return "too_late"
        app.state.job_store.update_job(active_job_id, status="cancelled", cancelledBy="user")
        return "stopped"

    monkeypatch.setattr(app.state.job_store, "stop_job", stop_job)
    orchestrator = app.state.orchestrator
    entered = asyncio.Event()
    release = asyncio.Event()

    async def workflow(*args, **kwargs):
        if action == "stop_after":
            await orchestrator._activate_preprocessed_score(
                session_id, dict(before["current_score"]["score"]),
                modified_musicxml_path=None,
            )
        entered.set()
        await release.wait()
        if action != "stop_after":
            await orchestrator._activate_preprocessed_score(
                session_id, dict(before["current_score"]["score"]),
                modified_musicxml_path=None,
            )
        return {"type": "chat_text", "message": "Split complete."}

    monkeypatch.setattr(orchestrator, "_run_llm_tool_workflow", workflow)

    async def scenario():
        task = asyncio.create_task(orchestrator._run_preprocess_job(
            session_id, before["current_score"]["score"],
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            job_id, "test-user", "synthetic@example.invalid",
            initial_message="Preparing the split.", initial_thought_summary="",
        ))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if action == "replace_before":
                response = await asyncio.to_thread(
                    test_client.post, f"/sessions/{session_id}/upload",
                    files={"file": ("replacement.xml", b"<score-partwise version='3.1'/>", "application/xml")},
                    data={"replace": "true"},
                )
            else:
                response = await asyncio.to_thread(
                    test_client.post, f"/sessions/{session_id}/stop"
                )
            return response
        finally:
            release.set()
            await asyncio.wait_for(task, 5)

    response = asyncio.run(scenario())
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    job = app.state.job_store.get_job(job_id)
    if action == "replace_before":
        # A new score never stops the split: it is refused, and the split ends as it would have.
        assert response.status_code == 409 and response.json()["code"] == "work_running"
        assert after["score_id"] == first_score_id
        assert job["status"] == "completed"
        assert after["history"][-1]["content"] == "Split complete."
        return
    assert response.status_code == 200
    if action == "stop_after":
        assert response.json()["result"] == "too_late"
        assert job["status"] == "completed"
        assert after["current_score"]["version"] == before["current_score"]["version"] + 1
        assert after["history"][-1]["content"] == "Split complete."
    else:
        assert response.json()["result"] == "stopped"
        assert after["score_id"] == first_score_id
        assert after["current_score"]["version"] == before["current_score"]["version"]
        assert job["status"] == "cancelled"
        assert after["history"][-1]["content"] == backend_message("job.stop_split_history")
        assert not any(entry.get("content") == "Split complete." for entry in after["history"])


def test_stopped_split_starts_no_more_planning_or_repair(client, monkeypatch):
    import src.backend.orchestrator as orchestrator_module

    _test_client, app = client
    session_id = _create_session(_test_client)
    job_id = "stopped-planning"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="running",
    )
    calls = []

    async def plan_response(*args, **kwargs):
        calls.append("plan")
        app.state.job_store.update_job(job_id, status="cancelled", cancelledBy="user")
        return None, None

    orchestrator = app.state.orchestrator
    monkeypatch.setattr(orchestrator, "_decide_followup_with_llm", plan_response)
    monkeypatch.setattr(
        orchestrator, "_planner_v2_failures",
        lambda *args: pytest.fail("a stopped split must not start a repair"),
    )

    async def scenario():
        token = orchestrator_module._preprocess_job_context.set((job_id, "test-user"))
        try:
            with pytest.raises(orchestrator_module.PreprocessStopped):
                await orchestrator._plan_preprocess_with_llm({}, {}, {})
            with pytest.raises(orchestrator_module.PreprocessStopped):
                await orchestrator._plan_preprocess_v2_repair(SimpleNamespace(), {})
        finally:
            orchestrator_module._preprocess_job_context.reset(token)

    asyncio.run(scenario())
    assert calls == ["plan"]


def test_split_drops_result_when_the_score_id_changed(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    first_score_id = _upload_score(test_client, session_id).json()["score_id"]
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    job_id = "stale-split"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id,
        status="queued", provenance={"scoreId": first_score_id},
    )
    orchestrator = app.state.orchestrator
    entered = asyncio.Event()
    release = asyncio.Event()

    async def workflow(*args, **kwargs):
        entered.set()
        await release.wait()
        await orchestrator._activate_preprocessed_score(
            session_id, dict(before["current_score"]["score"]),
            modified_musicxml_path=None,
        )
        return {"type": "chat_text", "message": "Stale split complete."}

    monkeypatch.setattr(orchestrator, "_run_llm_tool_workflow", workflow)

    async def scenario():
        task = asyncio.create_task(orchestrator._run_preprocess_job(
            session_id, before["current_score"]["score"],
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            job_id, "test-user", "synthetic@example.invalid",
            initial_message="Preparing the split.", initial_thought_summary="",
        ))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await app.state.sessions.commit_uploaded_score(
                session_id, score_id="replacement-score",
                score=dict(before["current_score"]["score"]),
                summary=before["score_summary"], files=before["files"],
            )
        finally:
            release.set()
            await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert after["score_id"] == "replacement-score"
    assert after["current_score"]["version"] == 1
    assert app.state.job_store.get_job(job_id)["status"] == "cancelled"
    assert not any(entry.get("content") == "Stale split complete." for entry in after["history"])


def test_upload_all_zero_xml_stores_numbered_canonical_score(client, caplog):
    test_client, app = client
    session_id = _create_session(test_client)
    original = (Path(__file__).parent / "fixtures" / "all_zero_measure_numbers.musicxml").read_bytes()

    with caplog.at_level(logging.INFO):
        response = _upload_score(test_client, session_id, filename="zero.xml", content=original)

    assert response.status_code == 200
    score_path = (
        app.state.settings.sessions_dir / session_id / "scores"
        / response.json()["score_id"] / "upload" / "score.xml"
    )
    expected = original
    for number in (1, 2, 3, 1, 2, 3):
        expected = expected.replace(b'<measure number="0">', f'<measure number="{number}">'.encode(), 1)
    assert score_path.read_bytes() == expected
    assert "upload_measures_renumbered" in caplog.text
    assert "measures=6" in caplog.text


def test_upload_all_zero_mxl_changes_only_canonical_score(client):
    test_client, app = client
    session_id = _create_session(test_client)
    original = (Path(__file__).parent / "fixtures" / "all_zero_measure_numbers.musicxml").read_bytes()
    archive = _build_mxl_archive(score_xml=original)

    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("zero.mxl", archive, "application/vnd.recordare.musicxml")},
    )

    assert response.status_code == 200
    upload_dir = (
        app.state.settings.sessions_dir / session_id / "scores"
        / response.json()["score_id"] / "upload"
    )
    expected = original
    for number in (1, 2, 3, 1, 2, 3):
        expected = expected.replace(b'<measure number="0">', f'<measure number="{number}">'.encode(), 1)
    assert (upload_dir / "score.xml").read_bytes() == expected
    assert (upload_dir / "score.mxl").read_bytes() == archive


def test_upload_numbered_score_keeps_original_bytes(client, caplog):
    test_client, app = client
    session_id = _create_session(test_client)
    original = (Path(__file__).parent / "fixtures" / "late_first_tempo.musicxml").read_bytes()

    with caplog.at_level(logging.INFO):
        response = _upload_score(test_client, session_id, filename="tempo.xml", content=original)

    assert response.status_code == 200
    score_path = (
        app.state.settings.sessions_dir / session_id / "scores"
        / response.json()["score_id"] / "upload" / "score.xml"
    )
    assert score_path.read_bytes() == original
    assert "upload_measures_renumbered" not in caplog.text


def test_upload_resets_previous_score_specific_state(client):
    test_client, app = client
    session_id = _create_session(test_client)

    first_upload = _upload_score(test_client, session_id)
    assert first_upload.status_code == 200

    asyncio.run(app.state.sessions.append_history(session_id, "user", "old message"))
    original_history = asyncio.run(
        app.state.sessions.get_snapshot(session_id, "test-user")
    )["history"]
    asyncio.run(
        app.state.sessions.append_preprocess_plan(session_id, {"attempt": 1, "song": "old"})
    )
    asyncio.run(
        app.state.sessions.append_preprocess_attempt_summary(
            session_id, {"attempt_number": 1, "quality_class": 2}
        )
    )
    asyncio.run(
        app.state.sessions.set_last_preprocess_plan(
            session_id, {"targets": [{"target": {"part_index": 0, "voice_part_id": "old"}}]}
        )
    )
    session_dir = app.state.sessions.session_dir(session_id)
    audio_path = session_dir / "old.wav"
    audio_path.write_bytes(b"RIFFTESTDATA")
    asyncio.run(app.state.sessions.set_audio(session_id, audio_path, 0.01))
    derived_path = session_dir / "score.derived_old.xml"
    derived_path.write_text("<score-partwise version='3.1'></score-partwise>", encoding="utf-8")
    progress_path = app.state.sessions.progress_path(session_id)
    progress_path.write_text('{"status":"running"}', encoding="utf-8")
    app.state.job_store.create_job(
        job_id="old-job",
        user_id="test-user",
        session_id=session_id,
        status="completed",
    )

    second_upload = _upload_score(test_client, session_id, filename="replacement.xml")
    assert second_upload.status_code == 200

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["history"] == original_history
    assert snapshot["score_context_updated"] is True
    assert snapshot["preprocess_plan_history"] == []
    assert snapshot["preprocess_attempt_history"] == []
    assert snapshot["last_preprocess_plan"] is None
    assert snapshot["current_audio"] is None
    assert snapshot["score_summary"]["title"] == "Test"
    assert snapshot["current_score"]["version"] == 1
    assert set(snapshot["files"].keys()) >= {
        "musicxml_path",
        "uploaded_musicxml_path",
        "musicxml_name",
    }

    assert derived_path.exists()
    assert audio_path.exists()
    assert progress_path.exists()
    assert (app.state.settings.project_root / snapshot["files"]["musicxml_path"]).exists()
    assert second_upload.json()["score_id"] != first_upload.json()["score_id"]
    assert snapshot["current_job_id"] is None
    assert test_client.get(f"/sessions/{session_id}/progress").json() == {"status": "idle"}

    latest = app.state.job_store.get_latest_job_by_session(
        user_id="test-user",
        session_id=session_id,
    )
    assert latest[0] == "old-job"


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "false"}, {"BACKEND_USE_STORAGE": "true"}], indirect=True)
@pytest.mark.parametrize("filename", ["score.xml", "different.xml"])
def test_reupload_preserves_expired_chat_audio_exact_job(client_with_env, monkeypatch, filename):
    test_client, app = client_with_env
    sid = _create_session(test_client)
    first = _upload_score(test_client, sid).json()
    path = app.state.sessions.session_dir(sid) / "historical.wav"
    path.write_bytes(b"historical audio bytes")
    output = (f"sessions/test-user/{sid}/jobs/retained/output.wav"
              if app.state.settings.backend_use_storage else str(path.relative_to(app.state.settings.project_root)))
    app.state.job_store.create_job(job_id="retained", user_id="test-user", session_id=sid,
                                  status="completed", provenance={"scoreId": first["score_id"], "scoreVersionNo": 1})
    app.state.job_store.update_job("retained", audioUrl=f"/sessions/{sid}/audio?file={path.name}",
                                   outputPath=output, consumedCredits=2)
    now = [1000]
    monkeypatch.setattr("src.backend.playback_tokens.time.time", lambda: now[0])
    old_url = test_client.get(f"/sessions/{sid}/progress?job_id=retained").json()["audio_url"]
    original = test_client.get(old_url)
    assert original.status_code == 200
    second = _upload_score(test_client, sid, filename=filename)
    assert second.status_code == 200
    assert second.json()["score_id"] != first["score_id"]
    assert test_client.get(f"/sessions/{sid}/progress").json() == {"status": "idle"}
    if app.state.settings.backend_use_storage:
        path.unlink()
    now[0] += app.state.settings.playback_token_ttl_seconds + 1
    assert test_client.get(old_url).status_code == 401
    renewed = test_client.get(f"/sessions/{sid}/progress?job_id=retained").json()
    assert renewed["score_id"] == first["score_id"]
    assert renewed["consumed_credits"] == 2
    assert test_client.get(renewed["audio_url"]).content == original.content
    snapshot = asyncio.run(app.state.sessions.get_snapshot(sid, "test-user"))
    assert snapshot["score_id"] == second.json()["score_id"]
    assert snapshot["current_audio"] is None
    assert snapshot["current_job_id"] is None


def test_upload_score_context_update_marker_is_delivered_once(client):
    class RecordingLlmClient:
        def __init__(self):
            self.prompts = []

        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            self.prompts.append(prompt_bundle.dynamic_prompt_text)
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": "Ready.",
                    "include_score": False,
                }
            )

    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    llm_client = RecordingLlmClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    first_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "What parts are available?"}
    )
    assert first_response.status_code == 200
    assert "CURRENT SCORE CONTEXT UPDATED." in llm_client.prompts[-1]
    first_snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert first_snapshot["score_context_updated"] is False

    second_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "What verse is selected?"}
    )
    assert second_response.status_code == 200
    assert "CURRENT SCORE CONTEXT UPDATED." not in llm_client.prompts[-1]

    reparsed_score = asyncio.run(
        app.state.orchestrator._reparse_score(
            session_id,
            part_id=None,
            part_index=None,
            verse_number=None,
            user_id="test-user",
        )
    )
    assert reparsed_score is not None
    reparse_snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert reparse_snapshot["score_context_updated"] is True
    followup, error = asyncio.run(
        app.state.orchestrator._decide_followup_with_llm(
            reparse_snapshot,
            '{"status":"reparse_ready"}',
            reparsed_score,
            session_id=session_id,
        )
    )
    assert error is None
    assert followup is not None
    assert "CURRENT SCORE CONTEXT UPDATED." in llm_client.prompts[-1]
    reparse_acknowledged = asyncio.run(
        app.state.sessions.get_snapshot(session_id, "test-user")
    )
    assert reparse_acknowledged["score_context_updated"] is False


def test_chat_llm_context_uses_persisted_user_message_as_turn_id(client):
    class RecordingLlmClient:
        def __init__(self):
            self.contexts = []

        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            record = logging.LogRecord(
                name="test.chat_context",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="capture",
                args=(),
                exc_info=None,
            )
            LoggingContextFilter().filter(record)
            self.contexts.append((record.session_id, record.turn_id))
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": "Ready.",
                    "include_score": False,
                }
            )

    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    llm_client = RecordingLlmClient()
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "What parts are available?"},
    )

    assert response.status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    user_entry = next(entry for entry in snapshot["history"] if entry["role"] == "user")
    assert llm_client.contexts == [(session_id, user_entry["id"])]


def test_upload_refuses_running_job_before_invalid_extension_without_resetting_session(client):
    test_client, app = client
    session_id = _create_session(test_client)

    first_upload = _upload_score(test_client, session_id)
    assert first_upload.status_code == 200

    asyncio.run(app.state.sessions.append_history(session_id, "user", "keep this"))
    original_history = asyncio.run(
        app.state.sessions.get_snapshot(session_id, "test-user")
    )["history"]
    app.state.job_store.create_job(
        job_id="existing-job",
        user_id="test-user",
        session_id=session_id,
        status="running",
    )

    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("notes.txt", b"not musicxml", "text/plain")},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "work_running"

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["history"] == original_history
    assert snapshot["current_score"]["version"] == 1
    assert snapshot["files"]["musicxml_name"] == "score.xml"

    latest = app.state.job_store.get_latest_job_by_session(
        user_id="test-user",
        session_id=session_id,
    )
    assert latest is not None
    assert latest[0] == "existing-job"


def test_get_score_returns_derived_musicxml_after_preprocess_review(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    derived_path = app.state.settings.data_dir / "sessions" / session_id / "derived.xml"
    derived_xml = "<score-partwise version=\"4.0\"><part-list/></score-partwise>"
    derived_path.write_text(derived_xml, encoding="utf-8")

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            score = dict(arguments.get("score", {}))
            score["source_musicxml_path"] = str(derived_path)
            return {
                "status": "ready",
                "score": score,
                "part_index": 0,
                "modified_musicxml_path": str(derived_path),
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="Please review the derived score.",
        ),
        preprocess_response=_preprocess_plan_response(
            voice_part_id="soprano",
            final_message="Please review the derived score.",
            include_score=True,
        ),
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    chat_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert chat_response.status_code == 200
    chat_payload = chat_response.json()
    assert chat_payload["type"] == "chat_progress"
    progress_payload = _wait_for_progress(test_client, chat_payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert bool(progress_payload.get("review_required")) is True

    score_response = test_client.get(f"/sessions/{session_id}/score")
    assert score_response.status_code == 200
    assert score_response.headers["cache-control"] == "no-store"
    assert score_response.text == derived_xml


def test_get_score_returns_derived_musicxml_after_reviewable_validation_candidate(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    derived_path = app.state.settings.data_dir / "sessions" / session_id / "derived-review.xml"
    derived_xml = "<score-partwise version=\"4.0\"><part-list/><part id=\"P_DERIVED\"/></score-partwise>"
    derived_path.write_text(derived_xml, encoding="utf-8")

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            return {
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Please review the best attempt so far.",
                "part_index": 0,
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_name": "Lyric Coverage Needs Review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [7, 18],
                        "impacted_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                    }
                ],
                "validation": {
                    "word_lyric_coverage_ratio": 0.6,
                    "missing_lyric_sung_note_count": 4,
                    "unresolved_measures": [7, 18],
                },
                "failing_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                "review_materialization": {"candidate": "best-valid"},
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    import src.backend.orchestrator as orchestrator_module

    original_finalize = orchestrator_module.finalize_review_materialization

    def fake_finalize_review_materialization(payload):
        assert payload == {"candidate": "best-valid"}
        return {
            "status": "ready",
            "score": {
                "title": "Test",
                "parts": [{"notes": [], "part_id": "P_DERIVED", "part_name": "Tenor"}],
                "source_musicxml_path": str(derived_path),
            },
            "modified_musicxml_path": str(derived_path),
            "part_index": 0,
        }

    orchestrator_module.finalize_review_materialization = fake_finalize_review_materialization
    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="tenor",
            final_message="I'll prepare the tenor line and stop for review if coverage is incomplete.",
        ),
        preprocess_response=_preprocess_plan_response(
            voice_part_id="tenor",
            final_message="I'll prepare the tenor line and stop for review if coverage is incomplete.",
        ),
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    try:
        chat_response = test_client.post(
            f"/sessions/{session_id}/chat", json={"message": "sing tenor"}
        )
        assert chat_response.status_code == 200
        chat_payload = chat_response.json()
        assert chat_payload["type"] == "chat_progress"

        progress_payload = _wait_for_progress(test_client, chat_payload["progress_url"])
        assert progress_payload["status"] == "done"
        assert bool(progress_payload.get("review_required")) is True

        score_response = test_client.get(f"/sessions/{session_id}/score")
        assert score_response.status_code == 200
        assert score_response.text == derived_xml
    finally:
        orchestrator_module.finalize_review_materialization = original_finalize


def test_get_score_serves_the_active_file_when_the_source_path_is_another_backends(
    client, tmp_path
):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    # As after a worker split: the derived file was saved from the worker's own
    # data folder, outside this backend's roots, and does not exist here.
    worker_file = tmp_path / "preprocess-worker" / "derived.xml"
    worker_file.parent.mkdir()
    derived_xml = '<score-partwise version="4.0"><part id="P_DERIVED_X"/></score-partwise>'
    worker_file.write_text(derived_xml, encoding="utf-8")
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    current_score = dict(snapshot["current_score"]["score"])
    current_score["source_musicxml_path"] = str(worker_file)
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    worker_file.unlink()

    score_response = test_client.get(f"/sessions/{session_id}/score")

    assert score_response.status_code == 200
    assert score_response.text == derived_xml


def test_get_score_rejects_out_of_root_fallback_path(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    forbidden_path = Path("/tmp/sig14-fallback-outside.xml")
    forbidden_path.write_text("<score-partwise version=\"4.0\"/>", encoding="utf-8")
    try:
        snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
        current_score = dict(snapshot["current_score"]["score"])
        current_score.pop("source_musicxml_path", None)
        asyncio.run(app.state.sessions.set_score(session_id, current_score))
        asyncio.run(app.state.sessions.set_metadata(session_id, "musicxml_path", str(forbidden_path)))

        score_response = test_client.get(f"/sessions/{session_id}/score")
        assert score_response.status_code == 403
        assert score_response.json()["detail"] == "Score path is outside allowed roots."
    finally:
        forbidden_path.unlink(missing_ok=True)


def test_synthesis_estimate_returns_vocal_and_once_per_score_instrumental_breakdown(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "duration_seconds": 61.0,
                "expanded_duration_seconds": 121.0,
                "instrument_program_resolution": {
                    "instrumental_score_instrument_ids": ["P2-I1"]
                },
            },
        )
    )

    response = test_client.get(
        f"/sessions/{session_id}/synthesis-estimate?expand_repeats=true&part_id=P1"
    )

    assert response.status_code == 200
    estimate = response.json()["synthesis_credit_estimate"]
    assert estimate["vocal_part_id"] == "P1"
    assert estimate["vocal_duration_seconds"] == 121.0
    assert estimate["vocal_part"]["estimated_credits"] == 5
    assert estimate["instrumentals"]["estimated_credits"] == 2
    assert estimate["instrumentals"]["charged_once_for_all_tracks"] is True
    assert estimate["billing_components"] == ["vocal", "instrumental"]
    assert estimate["total_estimated_credits"] == 7


def test_get_score_allows_relative_fallback_within_data_dir(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    current_score = dict(snapshot["current_score"]["score"])
    current_score.pop("source_musicxml_path", None)
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    safe_path = app.state.settings.data_dir / "safe-score.xml"
    rel_safe_path = str(safe_path.relative_to(app.state.settings.project_root))
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    safe_xml = "<score-partwise version=\"4.0\"><part-list/></score-partwise>"
    safe_path.write_text(safe_xml, encoding="utf-8")
    try:
        asyncio.run(app.state.sessions.set_metadata(session_id, "musicxml_path", rel_safe_path))
        score_response = test_client.get(f"/sessions/{session_id}/score")
        assert score_response.status_code == 200
        assert score_response.text == safe_xml
    finally:
        safe_path.unlink(missing_ok=True)


def test_chat_returns_progress_immediately_for_preprocess(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="I'm splitting the requested part now and will let you know when the derived score is ready to review.",
        ),
        preprocess_response=_preprocess_plan_response(voice_part_id="soprano"),
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    chat_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert chat_response.status_code == 200
    chat_payload = chat_response.json()
    assert chat_payload["type"] == "chat_progress"
    assert "splitting the requested part" in chat_payload["message"].lower()
    assert chat_payload["progress_url"].startswith(f"/sessions/{session_id}/progress")
    assert "job_id=" in chat_payload["progress_url"]


def test_deterministic_complex_selection_uses_default_message_and_preprocess_plan_roles(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    complex_score = {
        "title": "Complex",
        "tempos": [],
        "parts": [{"part_id": "P1", "part_name": "Soprano", "notes": []}],
        "structure": {},
        "voice_part_signals": {
            "has_multi_voice_parts": True,
            "has_missing_lyric_voice_parts": False,
            "parts": [
                {
                    "part_index": 0,
                    "part_id": "P1",
                    "part_name": "Soprano",
                    "multi_voice_part": True,
                    "missing_lyric_voice_parts": [],
                    "voice_parts": [{"voice_part_id": "soprano"}],
                }
            ],
        },
        "score_summary": {
            "title": "Complex",
            "composer": None,
            "lyricist": None,
            "parts": [{"part_id": "P1", "part_index": 0, "part_name": "Soprano"}],
            "available_verses": [],
        },
    }
    asyncio.run(app.state.sessions.set_original_score(session_id, complex_score))
    asyncio.run(app.state.sessions.set_score(session_id, complex_score))
    asyncio.run(app.state.sessions.set_score_summary(session_id, complex_score["score_summary"]))

    preprocess_calls: list[dict] = []

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_calls.append(dict(arguments))
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
            }
        return _make_router_call_tool()(name, arguments)

    class RoleAwareClient:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            last = history[-1].get("content", "") if history else ""
            role_value = role.value if isinstance(role, LlmRole) else str(role)
            self.calls.append((role_value, last))
            if role == LlmRole.DEFAULT:
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "start_preprocess_voice_part_workflow",
                                "arguments": {
                                    "request": {
                                        "part_index": 0,
                                        "voice_part_id": "soprano",
                                        "reason": "This part has multiple voice lanes.",
                                    }
                                },
                            }
                        ],
                        "final_message": "This part needs splitting first. I'm preparing that singing line now.",
                        "include_score": False,
                    }
                )
            if role == LlmRole.PREPROCESS and "initial_preprocess_planning" in last:
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "preprocess_voice_parts",
                                "arguments": {
                                    "request": {
                                        "plan": {
                                            "targets": [
                                                {
                                                    "target": {
                                                        "part_index": 0,
                                                        "voice_part_id": "soprano",
                                                    },
                                                    "sections": [
                                                        {
                                                            "start_measure": 1,
                                                            "end_measure": 1,
                                                            "mode": "derive",
                                                            "melody_source": {
                                                                "part_index": 0,
                                                                "voice_part_id": "soprano",
                                                            },
                                                        }
                                                    ],
                                                }
                                            ]
                                        }
                                    }
                                },
                            }
                        ],
                        "final_message": "Planning split.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": "Please review the derived score.",
                    "include_score": True,
                }
            )

    llm_client = RoleAwareClient()
    app.state.router.call_tool = call_tool
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    chat_response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing this part"},
    )
    assert chat_response.status_code == 200
    chat_payload = chat_response.json()
    assert chat_payload["type"] == "chat_progress"
    assert chat_payload["message"] == "This part needs splitting first. I'm preparing that singing line now."

    progress_payload = _wait_for_progress(test_client, chat_payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert preprocess_calls
    assert llm_client.calls[0][0] == LlmRole.DEFAULT.value
    assert "sing this part" in llm_client.calls[0][1]
    assert any(call[0] == LlmRole.PREPROCESS.value for call in llm_client.calls)
    assert not any(
        call[0] == LlmRole.DEFAULT.value and "initial_preprocess_planning" in call[1]
        for call in llm_client.calls
    )


def test_preprocess_job_retries_empty_initial_plan_response(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    preprocess_calls: list[dict] = []

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_calls.append(dict(arguments))
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
            }
        return _make_router_call_tool()(name, arguments)

    empty_plan_response = json.dumps(
        {
            "tool_calls": [],
            "final_message": "I need to plan that first.",
            "include_score": False,
        }
    )
    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="Preparing that line now.",
        ),
        preprocess_responses=[
            empty_plan_response,
            _preprocess_plan_response(voice_part_id="soprano"),
        ],
    )
    app.state.router.call_tool = call_tool
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"

    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert preprocess_calls
    assert len(llm_client.preprocess_prompts) == 2
    assert "previous preprocess planning response did not include" in llm_client.preprocess_prompts[1]


def test_preprocess_job_fails_without_repair_when_the_musicxml_cannot_be_written(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    version_before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))[
        "current_score"
    ]["version"]

    preprocess_calls: list[dict] = []

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_calls.append(dict(arguments))
            return {
                "status": "error",
                "action": "musicxml_append_failed",
                "message": "source MusicXML does not exist: /elsewhere/score.xml",
            }
        return _make_router_call_tool()(name, arguments)

    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="Preparing that line now.",
        ),
        preprocess_responses=[_preprocess_plan_response(voice_part_id="soprano")] * 3,
    )
    app.state.router.call_tool = call_tool
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"

    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "error"
    assert progress_payload["message"] == "Couldn't finish preparing the selected singing line."
    # One plan, one tool call: no repair attempt for a file problem.
    assert len(preprocess_calls) == 1
    assert len(llm_client.preprocess_prompts) == 1
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["current_score"]["version"] == version_before


def test_resolve_preprocess_score_reads_the_active_musicxml_file(client, tmp_path):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    recorded = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))[
        "current_score"
    ]["score"]["source_musicxml_path"]
    # As on a worker: the recorded path is another instance's disk, and the
    # active file is a local copy restored from storage.
    restored = tmp_path / "active-rehydrated.xml"
    restored.write_text("<score-partwise/>", encoding="utf-8")

    async def ensure_active_musicxml(session_id_arg, user_id):
        return restored

    app.state.sessions.ensure_active_musicxml = ensure_active_musicxml

    preprocess_score = asyncio.run(
        app.state.orchestrator._resolve_preprocess_score(session_id, user_id="test-user")
    )

    assert preprocess_score["source_musicxml_path"] == str(restored)
    stored = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert stored["current_score"]["score"]["source_musicxml_path"] == recorded


def test_preprocess_job_fails_controlled_after_repeated_empty_initial_plan_responses(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    preprocess_calls: list[dict] = []

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_calls.append(dict(arguments))
            return {"status": "ready", "score": arguments.get("score", {})}
        return _make_router_call_tool()(name, arguments)

    empty_plan_response = json.dumps(
        {
            "tool_calls": [],
            "final_message": "I need to plan that first.",
            "include_score": False,
        }
    )
    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="Preparing that line now.",
        ),
        preprocess_responses=[
            empty_plan_response,
            empty_plan_response,
            empty_plan_response,
        ],
    )
    app.state.router.call_tool = call_tool
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"

    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "error"
    assert progress_payload["message"] == "Couldn't create a line-preparation plan. Please retry the request."
    assert not preprocess_calls
    assert len(llm_client.preprocess_prompts) == 3


def test_repreprocess_uses_original_uploaded_score_context(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    original_path = app.state.settings.data_dir / "sessions" / session_id / "score.xml"
    derived_path = app.state.settings.data_dir / "sessions" / session_id / "derived.xml"
    asyncio.run(
        app.state.sessions.set_original_score(
            session_id,
            {
                "title": "Test",
                "parts": [{"notes": []}],
                "source_musicxml_path": str(original_path),
            },
        )
    )
    derived_path.write_text("<score-partwise version=\"4.0\"><part-list/></score-partwise>", encoding="utf-8")
    parse_score_calls = []

    def call_tool(name, arguments):
        if name == "parse_score":
            parse_score_calls.append(dict(arguments))
            verse_number = arguments.get("verse_number", "1")
            parsed_path = str(arguments["file_path"])
            return {
                "title": "Test",
                "tempos": [],
                "parts": [
                    {
                        "part_id": "P_DERIVED",
                        "part_name": "Soprano",
                        "notes": [],
                    }
                ],
                "structure": {},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [
                        {
                            "part_id": "P_DERIVED",
                            "part_name": "Soprano",
                            "part_index": 0,
                        }
                    ],
                    "available_verses": ["1"],
                },
                "selected_verse_number": str(verse_number),
                "source_musicxml_path": parsed_path,
            }
        if name == "preprocess_voice_parts":
            score = dict(arguments.get("score", {}))
            derived_score = dict(score)
            derived_score["source_musicxml_path"] = str(derived_path)
            return {
                "status": "ready",
                "score": derived_score,
                "part_index": 0,
                "modified_musicxml_path": str(derived_path),
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = WorkflowThenPreprocessClient(
        workflow_response=_preprocess_workflow_response(
            voice_part_id="soprano",
            final_message="Please review the derived score.",
        ),
        preprocess_response=_preprocess_plan_response(
            voice_part_id="soprano",
            final_message="Please review the derived score.",
        ),
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    first_chat_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert first_chat_response.status_code == 200
    first_payload = first_chat_response.json()
    assert first_payload["type"] == "chat_progress"
    first_progress = _wait_for_progress(test_client, first_payload["progress_url"])
    assert bool(first_progress.get("review_required")) is True

    second_chat_response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "regenerate soprano with revised lyrics"}
    )
    assert second_chat_response.status_code == 200
    second_payload = second_chat_response.json()
    assert second_payload["type"] == "chat_progress"
    second_progress = _wait_for_progress(test_client, second_payload["progress_url"])
    assert bool(second_progress.get("review_required")) is True

    assert len(parse_score_calls) == 2
    assert all(
        (PROJECT_ROOT / call["file_path"]).resolve() == derived_path.resolve()
        for call in parse_score_calls
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["original_score"]["source_musicxml_path"] == str(original_path)
    assert snapshot["current_score"]["score"]["source_musicxml_path"] == str(derived_path)
    active_path = Path(snapshot["files"]["musicxml_path"]).resolve()
    assert active_path.read_bytes() == derived_path.read_bytes()
    assert f"/scores/{snapshot['score_id']}/versions/" in str(active_path)
    assert snapshot["score_summary"]["parts"][0]["part_id"] == "P_DERIVED"
    assert len(snapshot["preprocess_plan_history"]) == 0
    assert snapshot["last_preprocess_plan"] is not None
    latest_plan = snapshot["last_preprocess_plan"]
    assert latest_plan["targets"][0]["target"]["voice_part_id"] == "soprano"


class _ScriptedLlm:
    """Answers each LLM call with the next scripted response; records every prompt."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.prompts = []

    def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
        self.prompts.append(prompt_bundle)
        return self._responses.pop(0) if self._responses else json.dumps(
            {"tool_calls": [], "final_message": "OK.", "include_score": False}
        )


def test_singing_in_solfege_gives_the_llm_the_solfege_verses_stored_signals(client, monkeypatch):
    """Solfege is one more verse: the chat LLM gets its stored signals, with no extra parse."""
    import src.backend.orchestrator as orchestrator_module

    test_client, app = client
    orchestrator = app.state.orchestrator
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    fixture = PROJECT_ROOT / "ui" / "e2e" / "fixtures" / "solfege-source-piano.xml"
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("score.xml", fixture.read_bytes(), "application/xml")},
    )
    assert response.status_code == 200
    # Add solfege to Solo through a real tool call (real add_solfege, real reparse).
    orchestrator._llm_client = _ScriptedLlm(
        [
            json.dumps(
                {
                    "tool_calls": [
                        {"name": "add_solfege_lyric_verse", "arguments": {"parts": ["Solo"]}}
                    ],
                    "final_message": "Adding solfege.",
                    "include_score": False,
                }
            )
        ]
    )
    assert test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "add solfege to Solo"}
    ).status_code == 200
    # "Sing in solfege" selects the generated verse, as a quote does: a reparse.
    summary = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))["score_summary"]
    solo = next(part for part in summary["parts"] if part["part_id"] == "Solo")
    solfege = next(choice for choice in solo["lyric_selections"] if choice["is_generated_solfege"])
    asyncio.run(
        orchestrator._reparse_score(
            session_id,
            part_id=None,
            part_index=None,
            verse_number=None,
            lyric_selection={key: solfege[key] for key in ("id", "number", "name")},
            user_id="test-user",
        )
    )
    stored = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    stored_signals = stored["current_score"]["score"]["voice_part_signals"]

    parses = []
    real_call_tool = app.state.router.call_tool
    app.state.router.call_tool = lambda name, arguments: (
        parses.append(name) if name == "parse_score" else None
    ) or real_call_tool(name, arguments)
    prompt_signals = []
    real_build = orchestrator_module.build_prompt_bundle
    monkeypatch.setattr(
        orchestrator_module,
        "build_prompt_bundle",
        lambda *args, **kwargs: prompt_signals.append(kwargs.get("voice_part_signals"))
        or real_build(*args, **kwargs),
    )
    orchestrator._llm_client = _ScriptedLlm([])

    assert test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "which parts can I sing?"}
    ).status_code == 200

    # The LLM got the stored signals of the selected (solfege) verse, and nothing
    # was parsed for it.
    assert prompt_signals and all(signals == stored_signals for signals in prompt_signals)
    assert parses == []
    assert stored_signals["requested_verse_number"] == "SSSolfege"
    by_part = {part["part_id"]: part for part in stored_signals["parts"]}
    # Solo is sung in solfege: every note has a syllable, nothing is missing.
    assert by_part["Solo"]["missing_lyric_voice_parts"] == []
    assert by_part["Solo"]["is_potentially_complex_for_preprocess"] is False


def test_resolve_preprocess_score_uses_active_score_when_original_score_missing(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    active_score = {
        "title": "Derived",
        "parts": [{"notes": []}],
        "voice_part_transforms": {"x": {}},
        "source_musicxml_path": "/tmp/derived.xml",
    }
    asyncio.run(app.state.sessions.set_original_score(session_id, None))
    asyncio.run(app.state.sessions.set_score(session_id, active_score))

    preprocess_score = asyncio.run(
        app.state.orchestrator._resolve_preprocess_score(
            session_id, user_id="test-user"
        )
    )

    assert preprocess_score == active_score


def test_resolve_preprocess_score_reparses_non_generated_verse_after_solfege(client):
    test_client, app = client
    session_id = _create_session(test_client)
    active_path = app.state.sessions.session_dir(session_id) / "active-derived-solfege.xml"
    active_path.parent.mkdir(parents=True, exist_ok=True)
    active_path.write_text("<score-partwise version='4.0'/>", encoding="utf-8")
    active_file_path = str(active_path.relative_to(PROJECT_ROOT))
    active_score = {
        "selected_verse_number": "3",
        "source_musicxml_path": str(active_path),
        "parts": [
            {
                "part_id": "P_DERIVED_WOMEN",
                "part_name": "Women - soprano (Derived)",
                "notes": [
                    {
                        "lyric": "do",
                        "lyric_name": GENERATED_LYRIC_NAME,
                        "is_rest": False,
                    }
                ],
            },
            {
                "part_id": "Men",
                "part_name": "Men",
                "notes": [{"lyric": None, "is_rest": False}],
            },
        ],
        "voice_part_transforms": {
            "women": {
                "target_voice_part_id": "soprano",
                "source_part_index": 0,
                "source_voice_part_id": "soprano",
                "appended_part_ref": {
                    "part_index": 0,
                    "part_id": "P_DERIVED_WOMEN",
                    "part_name": "Women - soprano (Derived)",
                },
            }
        },
    }
    reparsed_score = {
        "selected_verse_number": "1",
        "source_musicxml_path": str(active_path),
        "parts": [
            {
                "part_id": "P_DERIVED_WOMEN",
                "part_name": "Women - soprano (Derived)",
                "notes": [{"lyric": "word", "is_rest": False}],
            },
            {
                "part_id": "Men",
                "part_name": "Men",
                "notes": [{"lyric": "men", "is_rest": False}],
            },
        ],
    }
    calls = []

    def fake_call_tool(name, arguments):
        calls.append((name, dict(arguments)))
        assert name == "parse_score"
        return dict(reparsed_score)

    app.state.router.call_tool = fake_call_tool
    asyncio.run(app.state.sessions.set_score(session_id, active_score))
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {"available_verses": ["1", "3"], "selected_verse_number": "3"},
        )
    )
    asyncio.run(
        app.state.sessions.set_file(
            session_id,
            "musicxml_path",
            active_path,
        )
    )

    preprocess_score = asyncio.run(
        app.state.orchestrator._resolve_preprocess_score(
            session_id, user_id="test-user"
        )
    )

    assert calls == [
        (
            "parse_score",
            {
                "file_path": active_file_path,
                "verse_number": "1",
            },
        )
    ]
    assert preprocess_score["selected_verse_number"] == "1"
    assert preprocess_score["parts"][1]["notes"][0]["lyric"] == "men"
    assert preprocess_score["voice_part_transforms"] == active_score["voice_part_transforms"]


def test_orchestrator_stores_latest_preprocess_plan_in_prompt_context(client):
    _, app = client
    orchestrator = app.state.orchestrator
    original_score = {
        "source_musicxml_path": "/tmp/original.xml",
        "voice_part_signals": {"source": "original"},
    }
    current_score = {
        "source_musicxml_path": "/tmp/derived.xml",
        "voice_part_signals": {"source": "derived"},
        "voice_part_transforms": {"x": {}},
    }
    snapshot = {
        "original_score": original_score,
        "current_score": {"score": current_score, "version": 2},
        "last_preprocess_plan": {
            "targets": [
                {
                    "target": {"part_index": 0, "voice_part_id": "voice part 1"},
                    "sections": [{"start_measure": 1, "end_measure": 6, "mode": "derive"}],
                }
            ]
        },
        "score_summary": {"title": "Test"},
        "history": [],
    }

    prompt = None

    class CapturingClient:
        def generate(self, system_prompt, history):
            nonlocal prompt
            prompt = system_prompt
            return '{"tool_calls":[],"final_message":"ok","include_score":false}'

    orchestrator._llm_client = CapturingClient()
    response, error = asyncio.run(orchestrator._decide_with_llm(snapshot, score_available=True))

    assert error is None
    assert response is not None
    assert prompt is not None
    assert "Latest attempted line-preparation plan (if available):" in prompt
    assert '"voice_part_id": "voice part 1"' in prompt


def test_orchestrator_injects_live_credit_availability_and_estimate_into_prompt(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {
        "current_score": {"score": {"source_musicxml_path": "/tmp/original.xml"}},
        "score_summary": {"title": "Test", "duration_seconds": 169.0877},
        "history": [],
    }
    prompt = None

    class CapturingClient:
        def generate(self, system_prompt, history):
            nonlocal prompt
            prompt = system_prompt
            return '{"tool_calls":[],"final_message":"ok","include_score":false}'

    monkeypatch.setattr(orchestrator, "_is_e2e_credit_bypass_enabled", lambda: False)
    monkeypatch.setattr(
        "src.backend.credits.get_credits_by_user_id",
        lambda user_id: UserCredits(
            balance=8,
            reserved=0,
            expires_at=None,
            overdrafted=False,
            topup_total_remaining=45,
            topup_total_available=45,
        ),
    )
    orchestrator._llm_client = CapturingClient()

    response, error = asyncio.run(
        orchestrator._decide_with_llm(
            snapshot,
            score_available=True,
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert error is None
    assert response is not None
    assert prompt is not None
    assert '"available_credits": 53' in prompt
    assert '"topup_credits_available": 45' in prompt
    assert '"duration_seconds": 169.0877' in prompt
    assert "is_potentially_complex_for_preprocess=true" in prompt


@pytest.mark.parametrize("helper_name", [
    "_decide_message_only_followup_with_llm",
    "_decide_followup_with_llm",
])
def test_followup_prompts_receive_request_credit_context(client, helper_name):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {
        "current_score": {"score": {"source_musicxml_path": "/tmp/original.xml"}},
        "score_summary": {"title": "Test", "duration_seconds": 169.0877},
        "history": [],
    }
    prompts = []

    class CapturingClient:
        def generate(self, system_prompt, history):
            prompts.append(system_prompt)
            return '{"tool_calls":[],"final_message":"ok","include_score":false}'

    orchestrator._llm_client = CapturingClient()
    helper = getattr(orchestrator, helper_name)
    response, error = asyncio.run(
        helper(
            snapshot,
            '{"status":"reparse_ready"}',
            snapshot["current_score"]["score"],
            current_credit_availability={
                "available_credits": 53,
                "monthly_credits_balance": 8,
                "monthly_credits_reserved": 0,
                "topup_credits_available": 45,
            },
        )
    )

    assert error is None
    assert response is not None
    assert len(prompts) == 1
    assert '"available_credits": 53' in prompts[0]
    assert '"topup_credits_available": 45' in prompts[0]
    assert '"duration_seconds": 169.0877' in prompts[0]
    assert "is_potentially_complex_for_preprocess=true" in prompts[0]


def test_background_action_required_prompt_reads_canonical_credit_context(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    prompt = None

    class CapturingClient:
        def generate(self, system_prompt, history):
            nonlocal prompt
            prompt = system_prompt
            return '{"tool_calls":[],"final_message":"Please add credits.","include_score":false}'

    async def fake_snapshot(*_args, **_kwargs):
        return {"history": [], "score_summary": {"title": "Test"}}

    async def fake_credit_context(*_args, **_kwargs):
        return {
            "available_credits": 53,
            "monthly_credits_balance": 8,
            "monthly_credits_reserved": 0,
            "topup_credits_available": 45,
        }

    orchestrator._llm_client = CapturingClient()
    monkeypatch.setattr(app.state.sessions, "get_snapshot", fake_snapshot)
    monkeypatch.setattr(orchestrator, "_get_current_credit_availability", fake_credit_context)

    message = asyncio.run(
        orchestrator._render_synthesis_action_required_message(
            "session-1",
            "test-user",
            {"parts": []},
            {"action": "insufficient_credits", "available_credits": 53},
            fallback_message="Insufficient credits.",
        )
    )

    assert message == "Please add credits."
    assert prompt is not None
    assert '"available_credits": 53' in prompt


def test_orchestrator_excludes_hidden_default_lane_from_derived_mapping(client):
    _, app = client
    orchestrator = app.state.orchestrator
    score = {
        "selected_verse_number": "1",
        "voice_part_transforms": {
            "visible": {
                "target_voice_part_id": "voice part 1",
                "source_part_index": 0,
                "source_voice_part_id": "voice part 2",
                "appended_part_ref": {
                    "part_index": 2,
                    "part_id": "P_DERIVED_VISIBLE",
                    "part_name": "Women - voice part 1 (Derived)",
                },
            },
            "hidden": {
                "target_voice_part_id": "voice part 2",
                "source_part_index": 0,
                "source_voice_part_id": "voice part 2",
                "appended_part_ref": {
                    "part_index": 0,
                    "part_id": "P_DERIVED_HIDDEN",
                    "part_name": "Women - voice part 2 (Derived)",
                    "hidden_default_lane": True,
                },
            },
        },
    }

    context = orchestrator._build_preprocess_mapping_context(
        score,
        score_summary={
            "parts": [{"part_index": 0, "part_id": "Women", "part_name": "Women"}]
        },
    )

    targets = ((context or {}).get("derived_mapping") or {}).get("targets") or []
    assert [target.get("target_voice_part_id") for target in targets] == ["voice part 1"]


def test_preprocess_mapping_uses_parser_visible_derived_part_id(client):
    _, app = client
    context = app.state.orchestrator._build_preprocess_mapping_context(
        {
            "voice_part_transforms": {
                "derived": {
                    "target_voice_part_id": "voice part 1",
                    "appended_part_ref": {
                        "part_index": 2,
                        "part_id": "P_DERIVED_87F991C3E8",
                        "part_name": "Soprano - voice part 1 (Derived)",
                    },
                }
            }
        },
        score_summary={
            "parts": [
                {
                    "part_index": 2,
                    "part_id": "Soprano - voice part 1 (Derived)",
                    "raw_part_id": "P_DERIVED_87F991C3E8",
                    "part_name": "Soprano - voice part 1 (Derived)",
                }
            ]
        },
    )

    target = context["derived_mapping"]["targets"][0]
    assert target["derived_part_id"] == "Soprano - voice part 1 (Derived)"
    assert target["derived_part_raw_id"] == "P_DERIVED_87F991C3E8"


def test_upload_rejects_invalid_extension(client, caplog):
    test_client, _ = client
    session_id = _create_session(test_client)
    with caplog.at_level("WARNING", logger="src.backend.main"):
        response = _upload_score(test_client, session_id, filename="score.txt")
    assert response.status_code == 400
    assert response.json()["detail"] == (
        "SightSinger can't read .txt files. Upload a MusicXML score (.musicxml, .xml "
        "or .mxl). Most notation apps can export one, e.g. MuseScore: File > Export > MusicXML."
    )
    # The extension is logged, so production triage can count what users try.
    assert any(
        "upload_unsupported_file_type" in record.getMessage()
        and "suffix='.txt'" in record.getMessage()
        for record in caplog.records
    )


def test_upload_rejects_file_without_extension(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    response = _upload_score(test_client, session_id, filename="score")
    assert response.status_code == 400
    assert response.json()["detail"].startswith(
        "SightSinger can't read files without a file extension."
    )


def test_upload_accepts_musicxml_extension_and_stores_it_as_xml(client):
    test_client, app = client
    session_id = _create_session(test_client)
    response = _upload_score(test_client, session_id, filename="Song.MusicXML")
    assert response.status_code == 200

    files = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))["files"]
    assert files["musicxml_name"] == "Song.MusicXML"
    assert files["musicxml_path"].endswith("/upload/score.xml")
    assert files["uploaded_musicxml_path"] == files["musicxml_path"]
    assert (app.state.settings.project_root / files["musicxml_path"]).is_file()


def test_upload_accepts_mxl_extension(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    response = _upload_score(test_client, session_id, filename="score.mxl")
    assert response.status_code == 200


def test_upload_dispatches_mxl_normalization_via_to_thread(client, monkeypatch):
    test_client, _ = client
    session_id = _create_session(test_client)
    dispatched_calls: list[str] = []

    import src.backend.main as backend_main

    original_to_thread = backend_main.asyncio.to_thread

    async def recording_to_thread(func, /, *args, **kwargs):
        dispatched_calls.append(getattr(func, "__name__", repr(func)))
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(backend_main.asyncio, "to_thread", recording_to_thread)

    mxl_response = _upload_score(test_client, session_id, filename="score.mxl")
    assert mxl_response.status_code == 200
    assert "_normalize_uploaded_mxl" in dispatched_calls

    dispatched_calls.clear()
    xml_response = _upload_score(test_client, session_id, filename="score.xml")
    assert xml_response.status_code == 200
    assert "_normalize_uploaded_mxl" not in dispatched_calls


def test_upload_rejects_malformed_mxl_archive(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("score.mxl", b"not-a-zip-file", "application/vnd.recordare.musicxml")},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid MXL archive."


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_MAX_MXL_UNCOMPRESSED_MB": "1"}],
    indirect=True,
)
def test_upload_rejects_oversized_mxl_archive(client_with_env):
    test_client, _ = client_with_env
    session_id = _create_session(test_client)
    large_score = b"<score-partwise>" + (b"A" * (1024 * 1024 + 1)) + b"</score-partwise>"
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={
            "file": (
                "score.mxl",
                _build_mxl_archive(score_xml=large_score),
                "application/vnd.recordare.musicxml",
            )
        },
    )
    assert response.status_code == 413
    assert "exceeds" in response.json()["detail"]


def test_upload_parse_score_timeout_returns_bounded_client_error(client):
    test_client, app = client
    session_id = _create_session(test_client)
    calls = {"parse_score": 0}

    def call_tool(name, arguments):
        if name == "parse_score":
            calls["parse_score"] += 1
            raise McpRequestTimeoutError(
                "MCP request timed out: tools/call",
                method="tools/call",
                timeout_seconds=60,
            )
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool

    response = _upload_score(test_client, session_id)

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "score_parse_timeout",
        "message": (
            "This score took too long to parse. Try a simpler "
            "MusicXML export or contact support."
        ),
    }
    assert calls["parse_score"] == 1

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["current_score"] is None
    assert snapshot["files"] == {}


def test_upload_rejected_by_firestore_returns_score_structure_error(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)

    async def reject_commit(*args, **kwargs):
        raise InvalidArgument("Property scoreSummary contains an invalid nested entity.")

    monkeypatch.setattr(app.state.sessions, "commit_uploaded_score", reject_commit)

    response = _upload_score(test_client, session_id)

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "unsupported_score_structure",
        "message": (
            "This score's file structure couldn't be processed. "
            "Please try another score."
        ),
    }


def test_upload_parse_error_returns_invalid_musicxml_and_preserves_score(client):
    test_client, app = client
    session_id = _create_session(test_client)
    first_upload = _upload_score(test_client, session_id)
    assert first_upload.status_code == 200
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    calls = {"parse_score": 0}

    def call_tool(name, arguments):
        if name == "parse_score":
            calls["parse_score"] += 1
            raise McpToolError(
                {
                    "code": "invalid_musicxml",
                    "message": (
                        "Uploaded file is not valid MusicXML. "
                        "Please export a MusicXML score and try again."
                    ),
                    "type": "InvalidMusicXmlError",
                    "retryable": False,
                }
            )
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("ocr.xml", b"<CoolUtils-ocr/>", "application/xml")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "code": "invalid_musicxml",
        "message": (
            "Uploaded file is not valid MusicXML. "
            "Please export a MusicXML score and try again."
        ),
    }
    assert calls["parse_score"] == 1
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert after["current_score"] == before["current_score"]
    assert after["files"] == before["files"]


def test_upload_returns_score_summary_with_verses(client):
    test_client, app = client

    def call_tool(name, arguments):
        if name == "parse_score":
            file_path = resolve_project_path(arguments["file_path"])
            return parse_score(
                file_path,
                part_id=arguments.get("part_id"),
                part_index=arguments.get("part_index"),
                expand_repeats=arguments.get("expand_repeats", False),
            )
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    session_id = _create_session(test_client)
    files = {"file": ("o-holy-night.xml", VERSED_SCORE_XML, "application/xml")}
    response = test_client.post(f"/sessions/{session_id}/upload", files=files)
    assert response.status_code == 200
    payload = response.json()
    summary = payload.get("score_summary")
    assert summary is not None
    assert summary.get("parts")
    assert any(part.get("has_lyrics") for part in summary["parts"])
    assert "1" in summary.get("available_verses", [])
    assert "2" in summary.get("available_verses", [])
    soprano = summary["parts"][0]
    assert soprano["lyric_verses"] == [
        {
            "verse_number": "1",
            "sample": ["O", "night"],
            "lyric_names": [],
            "is_generated_solfege": False,
        },
        {
            "verse_number": "2",
            "sample": ["Lo", "light"],
            "lyric_names": [],
            "is_generated_solfege": False,
        },
    ]


def test_solfege_settings_api_returns_defaults_and_applies_confirmed_change(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    initial = test_client.get(
        f"/sessions/{session_id}/solfege-settings",
        headers=_auth_headers(),
    )
    assert initial.status_code == 200
    assert initial.json()["settings"] == {
        "system": "movable_do",
        "mode": "major",
        "revision": 1,
    }

    updated = test_client.patch(
        f"/sessions/{session_id}/solfege-settings",
        headers=_auth_headers(),
        json={"settings": {"system": "fixed_do", "mode": "major"}},
    )
    assert updated.status_code == 200
    payload = updated.json()
    assert payload["settings"] == {
        "system": "fixed_do",
        "mode": "major",
        "revision": 2,
    }
    assert payload["updated_generated_verses"] == []
    assert payload["current_score"] == {"version": payload["score_version"]}


def test_solfege_settings_can_change_before_score_upload(client):
    test_client, _ = client
    session_id = _create_session(test_client)

    updated = test_client.patch(
        f"/sessions/{session_id}/solfege-settings",
        headers=_auth_headers(),
        json={"settings": {"system": "fixed_do", "mode": "major"}},
    )

    assert updated.status_code == 200
    assert updated.json() == {
        "status": "ready",
        "settings": {
            "system": "fixed_do",
            "mode": "major",
            "revision": 2,
        },
        "score_version": 0,
        "updated_generated_verses": [],
        "current_score": None,
        "score_summary": None,
    }

    fetched = test_client.get(
        f"/sessions/{session_id}/solfege-settings",
        headers=_auth_headers(),
    )
    assert fetched.status_code == 200
    assert fetched.json()["settings"]["system"] == "fixed_do"


def test_llm_add_solfege_tool_activates_generated_verse_and_returns_state(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("score.xml", VERSED_SCORE_XML, "application/xml")},
    )
    assert upload.status_code == 200
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"add_solfege_lyric_verse",'
            '"arguments":{"parts":["Soprano"],"reason":"User requested solfege."}}],'
            '"final_message":"Adding solfege.","include_score":false}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers=_auth_headers(),
        json={"message": "add solfege to the first part"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_text"
    assert '"status": "solfege_verses_ready"' in payload["message"]
    assert '"completed_targets"' in payload["message"]
    assert '"part_name": "Soprano"' in payload["message"]
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert payload["current_score"] == {"version": snapshot["current_score"]["version"]}
    assert (
        snapshot["current_score"]["score"]["selected_verse_number"]
        == GENERATED_LYRIC_NUMBER
    )
    # available_verses retains the UI display ordinal; exact selection uses the
    # generated system-owned number/name pair.
    assert "3" in payload["score_summary"]["available_verses"]
    assert payload["solfege_settings"] == {
        "system": "movable_do",
        "mode": "major",
        "revision": 1,
    }
    score_response = test_client.get(
        f"/sessions/{session_id}/score", headers=_auth_headers()
    )
    assert score_response.status_code == 200
    assert score_response.headers["cache-control"] == "no-store"
    assert 'name="SightSinger Solfege"' in score_response.text

    settings_response = test_client.patch(
        f"/sessions/{session_id}/solfege-settings",
        headers=_auth_headers(),
        json={"settings": {"system": "fixed_do", "mode": "major"}},
    )
    assert settings_response.status_code == 200
    settings_payload = settings_response.json()
    assert settings_payload["settings"]["system"] == "fixed_do"
    assert settings_payload["updated_generated_verses"] == [
        {
            "part_id": "P1",
            "part_index": 0,
            "verse_number": GENERATED_LYRIC_NUMBER,
            "notes_updated": 2,
        }
    ]
    assert settings_payload["current_score"] == {"version": settings_payload["score_version"]}


def test_unknown_voicebank_is_rejected_before_anything_resolves_it(client):
    """An LLM-supplied voicebank was never validated, only the UI's was.

    A display name then matched no manifest entry, which silently dropped the
    language-compatibility check and changed the bound render-choices hash
    between a quote and its confirmation.
    """
    _, app = client
    orchestrator = app.state.orchestrator

    rejection = asyncio.run(
        orchestrator._validate_requested_voicebank(
            {"voicebank": "Qixuan / 绮萱 v2.7.0"}
        )
    )

    assert rejection is not None
    assert rejection["action"] == "voicebank_id_required"
    assert rejection["reason"] == "unknown_voicebank_id"
    assert rejection["requested_voicebank"] == "Qixuan / 绮萱 v2.7.0"
    # The recovery list must be present so the model can correct itself.
    assert isinstance(rejection["available_voicebank_ids"], list)

    # An absent voicebank is resolved from the default later, not rejected here.
    assert asyncio.run(orchestrator._validate_requested_voicebank({})) is None


def test_accepted_voice_suggestion_renders_although_the_ui_still_shows_another(
    client, monkeypatch,
):
    """The user accepted a suggested voice; the stale UI selection must not block it.

    This is the mirror of the stale-quote case: the dropdown never moved, so the
    quote is exactly what the user confirmed even though its voice differs from
    the selection.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    lyric_selection = {"id": "lyr_test_1", "number": "1", "name": ""}
    asyncio.run(
        app.state.sessions.set_score(
            session_id,
            {
                "title": "Test",
                "selected_verse_number": "1",
                "selected_lyric_selection": lyric_selection,
                "parts": [{"part_id": "P1", "part_name": "Solo", "notes": []}],
            },
        )
    )
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "duration_seconds": 4,
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "parts": [
                    {
                        "part_index": 0,
                        "part_id": "P1",
                        "part_name": "Solo",
                        "has_lyrics": True,
                        "lyric_selections": [lyric_selection],
                    }
                ],
            },
        )
    )
    orchestrator = app.state.orchestrator
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    orchestrator._start_synthesis_job = fake_start_synthesis_job

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {"id": "UiPick", "name": "Ui Pick", "path": "assets/voicebanks/UiPick"},
                {"id": "Suggested", "name": "Suggested", "path": "assets/voicebanks/Suggested"},
            ]
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    orchestrator._cached_voicebank_ids = None
    orchestrator._cached_voicebank_details = None

    base = {"language": "en", "part_id": "P1", "lyric_selection": lyric_selection}

    class SuggestionClient:
        """Quotes the suggested voice, then confirms it with the override flag."""

        def __init__(self):
            self.quoted = False

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                self.quoted = True
                if kwargs.get("response_schema") is not None:
                    return _quote_presentation_reply(history)
                return json.dumps(
                    {"tool_calls": [], "final_message": "Here is the quote.",
                     "include_score": False}
                )
            if not self.quoted:
                return json.dumps(
                    {
                        "tool_calls": [
                            {"name": "prepare_synthesis_quote",
                             "arguments": {
                                 **base,
                                 "voicebank": "Suggested",
                                 "confirmed_voicebank_override": True,
                             }}
                        ],
                        "final_message": "That voice cannot sing it; suggesting another.",
                        "include_score": False,
                    }
                )
            quote_id = _QuoteThenSynthesizeClient._quote_id_from_context(prompt_bundle)
            assert quote_id
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize",
                         "arguments": {
                             **base,
                             "voicebank": "Suggested",
                             "confirmed_voicebank_override": True,
                             "quote_id": quote_id,
                         }}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    llm_client = SuggestionClient()
    app.state.llm_client = llm_client
    orchestrator._llm_client = llm_client

    # The UI stays on UiPick throughout; only the model's voice differs.
    assert test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing it in cantonese", "selected_voicebank_id": "UiPick"},
    ).status_code == 200
    assert "arguments" not in started

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes, use the suggested voice", "selected_voicebank_id": "UiPick"},
    )

    assert response.status_code == 200
    # The render must start, in the voice that was quoted and accepted.
    assert started.get("arguments", {}).get("voicebank") == "Suggested"
    assert "action_required" not in response.json()


def test_confirmed_override_cannot_render_a_voice_the_quote_never_covered(
    client, monkeypatch,
):
    """Changing the UI voice after a quote must not render the quoted voice.

    `confirmed_voicebank_override` suppresses the UI substitution, so the hash
    compared the model's value against its own quote and always agreed. A real
    take then rendered and charged in the voice the user had moved away from.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    lyric_selection = {"id": "lyr_test_1", "number": "1", "name": ""}
    asyncio.run(
        app.state.sessions.set_score(
            session_id,
            {
                "title": "Test",
                "selected_verse_number": "1",
                "selected_lyric_selection": lyric_selection,
                "parts": [{"part_id": "P1", "part_name": "Solo", "notes": []}],
            },
        )
    )
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "duration_seconds": 4,
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "parts": [
                    {
                        "part_index": 0,
                        "part_id": "P1",
                        "part_name": "Solo",
                        "has_lyrics": True,
                        "lyric_selections": [lyric_selection],
                    }
                ],
            },
        )
    )
    orchestrator = app.state.orchestrator
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    orchestrator._start_synthesis_job = fake_start_synthesis_job

    # Two voices are available; the quote is bound to the first.
    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {"id": "Quoted", "name": "Quoted Voice", "path": "assets/voicebanks/Quoted"},
                {"id": "Switched", "name": "Switched Voice", "path": "assets/voicebanks/Switched"},
            ]
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    orchestrator._cached_voicebank_ids = None
    orchestrator._cached_voicebank_details = None

    base_arguments = {
        "language": "en",
        "part_id": "P1",
        "lyric_selection": lyric_selection,
    }
    quote_ids: list[str] = []

    class OverrideClient:
        """Quotes "Quoted", then confirms it while the UI says "Switched"."""

        def __init__(self):
            self.quoted = False

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                self.quoted = True
                if kwargs.get("response_schema") is not None:
                    return _quote_presentation_reply(history)
                return json.dumps(
                    {"tool_calls": [], "final_message": "Here is the quote.",
                     "include_score": False}
                )
            if not self.quoted:
                return json.dumps(
                    {
                        "tool_calls": [
                            {"name": "prepare_synthesis_quote",
                             "arguments": {**base_arguments, "voicebank": "Quoted"}}
                        ],
                        "final_message": "Preparing a quote.",
                        "include_score": False,
                    }
                )
            quote_id = _QuoteThenSynthesizeClient._quote_id_from_context(prompt_bundle)
            assert quote_id
            quote_ids.append(quote_id)
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize",
                         "arguments": {
                             **base_arguments,
                             "voicebank": "Quoted",
                             "confirmed_voicebank_override": True,
                             "quote_id": quote_id,
                         }}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    llm_client = OverrideClient()
    app.state.llm_client = llm_client
    orchestrator._llm_client = llm_client

    # Quote while the UI is on "Quoted".
    assert test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing it", "selected_voicebank_id": "Quoted"},
    ).status_code == 200
    assert quote_ids == []

    # Confirm after switching the UI to the other voice.
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes", "selected_voicebank_id": "Switched"},
    )

    assert response.status_code == 200
    assert quote_ids, "the confirmation turn must have read the active quote_id"
    # No render may start in the voice the quote covered but the user left.
    assert "arguments" not in started
    body = response.json()
    refusal = body.get("action_required", {})
    assert refusal.get("reason") == "ui_voicebank_changed"
    # The refusal carries a new quote for the voice now selected in the UI.
    assert refusal["quote"]["status"] == "quote_ready"
    assert refusal["quote"]["render_choices"]["voicebank"] == "Switched"
    assert refusal["changed_choices"]["voicebank"] == {"quoted": "Quoted", "requested": "Switched"}


def test_a_stale_quote_refusal_carries_the_new_quote_and_allows_no_tool_call(client, monkeypatch):
    """The backend re-quotes a refused confirmation itself, in the same step.

    The refusal keeps its structure and nests the quote tool's result, so the
    one reply that follows sees why the price changed and the new quote. It is
    message-only: a model that still tries to re-quote changes nothing.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    # The shared fake parser returns no lyric selections, which would trip the
    # lyric blocker before the quote check under test.
    lyric_selection = {"id": "lyr_test_1", "number": "1", "name": ""}
    asyncio.run(
        app.state.sessions.set_score(
            session_id,
            {
                "title": "Test",
                "selected_verse_number": "1",
                "selected_lyric_selection": lyric_selection,
                "parts": [{"part_id": "P1", "part_name": "Solo", "notes": []}],
            },
        )
    )
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "duration_seconds": 4,
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "parts": [
                    {
                        "part_index": 0,
                        "part_id": "P1",
                        "part_name": "Solo",
                        "has_lyrics": True,
                        "lyric_selections": [lyric_selection],
                    }
                ],
            },
        )
    )
    orchestrator = app.state.orchestrator
    calls: list[str] = []
    refusals: list[dict] = []

    class StaleThenRequoteClient:
        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                if '"reason": "invalid_quote_presentation"' in last:
                    calls.append("reply_retry")
                    return _quote_presentation_reply(history)
                if "synthesis_quote_refresh_required" in last:
                    calls.append("reply")
                    assert "No tools will be executed" in last
                    refusals.append(json.loads(last.split("Message-only payload:\n", 1)[1]))
                    # Try to re-quote anyway; the reply is rejected and nothing runs.
                    return json.dumps(
                        {
                            "tool_calls": [
                                {"name": "prepare_synthesis_quote",
                                 "arguments": {
                                     "voicebank": "Dummy",
                                     "language": "en",
                                     "part_id": "P1",
                                     "lyric_selection": {
                                         "id": "lyr_test_1", "number": "1", "name": "",
                                     },
                                 }}
                            ],
                            "final_message": "Re-quoting.",
                            "include_score": False,
                        }
                    )
                return json.dumps(
                    {"tool_calls": [], "final_message": "Here it is.",
                     "include_score": False}
                )
            # First turn: confirm against a quote that does not exist.
            calls.append("synthesize")
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize",
                         "arguments": {
                             "quote_id": "no-such-quote",
                             "voicebank": "Dummy",
                             "language": "en",
                             "part_id": "P1",
                             "lyric_selection": {
                                 "id": "lyr_test_1", "number": "1", "name": "",
                             },
                         }}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    llm_client = StaleThenRequoteClient()
    app.state.llm_client = llm_client
    orchestrator._llm_client = llm_client
    # The synthetic part carries no notes, which would trip the preprocessing
    # preflight before the quote check under test.
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes"},
    )

    assert response.status_code == 200
    # The reply that tried to re-quote did not present the quote: it was
    # rejected, ran nothing and was not shown. Its retry presented the quote.
    assert calls == ["synthesize", "reply", "reply_retry"]
    assert response.json()["message"].startswith("Here is the quote for this take.")
    [refusal] = refusals
    assert refusal["action"] == "synthesis_quote_refresh_required"
    assert refusal["reason"] == "quote_not_found"
    assert "changed_choices" not in refusal
    new_quote = refusal["quote"]
    assert new_quote["status"] == "quote_ready"
    assert new_quote["render_choices"]["part_id"] == "P1"
    # The next "yes" confirms the new quote.
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["files"].get("active_synthesis_quote_id") == new_quote["quote_id"]


def test_lyric_selection_blocker_names_recovery_when_part_has_no_lyrics(client):
    """An unsatisfiable blocker must offer a way out instead of inviting a retry."""
    _, app = client
    orchestrator = app.state.orchestrator
    score = {
        "parts": [
            {"part_id": "Piano", "part_name": "Piano", "notes": []},
            {"part_id": "Voice", "part_name": "Voice", "notes": []},
        ]
    }
    score_summary = {
        "parts": [
            {
                "part_index": 0,
                "part_id": "Piano",
                "part_name": "Piano",
                "has_lyrics": False,
                "lyric_selections": [],
            },
            {
                "part_index": 1,
                "part_id": "Voice",
                "part_name": "Voice",
                "has_lyrics": True,
                "lyric_selections": [{"id": "lyr_1", "number": "1", "name": ""}],
            },
        ]
    }

    no_lyrics = orchestrator._build_lyric_selection_required_action(
        score, score_summary, {"part_id": "Piano"}
    )
    assert no_lyrics["available_lyric_selections"] == []
    assert no_lyrics["reason"] == "part_has_no_lyrics"
    assert no_lyrics["part_id"] == "Piano"
    assert no_lyrics["allowed_next_actions"] == [
        "add_solfege_lyric_verse",
        "choose_another_part",
    ]

    missing = orchestrator._build_lyric_selection_required_action(
        score, score_summary, {"part_id": "Nope"}
    )
    assert missing["reason"] == "requested_part_not_found"
    assert missing["allowed_next_actions"] == ["choose_another_part"]

    # A part that does have lyrics keeps the original shape, with no recovery
    # list, because copying an exact selection is still the right next step.
    resolvable = orchestrator._build_lyric_selection_required_action(
        score, score_summary, {"part_id": "Voice"}
    )
    assert resolvable["available_lyric_selections"] == [
        {"id": "lyr_1", "number": "1", "name": ""}
    ]
    assert resolvable["reason"] == "exact_lyric_selection_required_before_render"
    assert "allowed_next_actions" not in resolvable


def test_synthesize_auto_enables_patch_for_generated_solfege_verse(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    # A bound quote needs the session's score identity, so start from a real
    # upload before overriding the parsed score this test exercises.
    assert _upload_score(test_client, session_id).status_code == 200
    current_score = {
        "title": "Generated Solfege",
        "selected_verse_number": "1",
        "selected_lyric_selection": {
            "id": "lyr_generated_solfege",
            "number": "1",
            "name": GENERATED_LYRIC_NAME,
        },
        "parts": [
            {
                "part_id": "Soprano",
                "part_name": "Soprano",
                "notes": [
                    {
                        "offset_beats": 0.0,
                        "duration_beats": 1.0,
                        "pitch_midi": 60.0,
                        "lyric": "do",
                        "lyric_name": GENERATED_LYRIC_NAME,
                        "is_rest": False,
                    }
                ],
            }
        ],
    }
    score_summary = {
        "title": "Generated Solfege",
        "available_verses": ["1"],
        "selected_verse_number": "1",
        "duration_seconds": 4,
        "parts": [
            {
                "part_index": 0,
                "part_id": "Soprano",
                "part_name": "Soprano",
                "lyric_selections": [
                    {
                        "id": "lyr_generated_solfege",
                        "number": "1",
                        "name": GENERATED_LYRIC_NAME,
                    }
                ],
                "lyric_verses": [
                    {
                        "verse_number": "1",
                        "sample": ["do"],
                        "lyric_names": [GENERATED_LYRIC_NAME],
                        "is_generated_solfege": True,
                    }
                ],
            }
        ],
    }
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    asyncio.run(app.state.sessions.set_score_summary(session_id, score_summary))
    # Billable synthesis now needs a bound quote, and the quote turn is
    # message-only, so the render cannot start until the user confirms on a
    # second turn. Drive both turns with the same render choices.
    synthesize_arguments = {
        "part_index": 0,
        "voicebank": "Dummy",
        "lyric_selection": {
            "id": "lyr_generated_solfege",
            "number": "1",
            "name": GENERATED_LYRIC_NAME,
        },
    }
    llm_client = _QuoteThenSynthesizeClient(synthesize_arguments)
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["session_id"] = session_id_arg
        started["score"] = score_arg
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote_response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the soprano part"},
    )
    assert quote_response.status_code == 200
    assert "arguments" not in started

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes, go ahead"},
    )

    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert started["arguments"]["solfege_pronunciation_patch"] is True


def test_quote_names_the_player_takes_a_render_in_the_other_repeat_order_removes(
    client, monkeypatch
):
    """The score player keeps takes of one repeat setting, so the quote says which go.

    Every take rendered in the other order is removed when this take finishes,
    including the previous take of the part being sung. A take in the same
    order stays, so it is not named.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    lyric_selection = {"id": "lyr_test_1", "number": "1", "name": "1"}
    part_names = ("Soprano", "Alto", "Tenor")
    asyncio.run(
        app.state.sessions.set_score(
            session_id,
            {
                "title": "Test",
                "selected_verse_number": "1",
                "selected_lyric_selection": lyric_selection,
                "parts": [{"part_id": name, "part_name": name, "notes": []} for name in part_names],
            },
        )
    )
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "duration_seconds": 4,
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "parts": [
                    {
                        "part_index": index,
                        "part_id": name,
                        "part_name": name,
                        "has_lyrics": True,
                        "lyric_selections": [lyric_selection],
                        "take_signature": f"take-{name}",
                    }
                    for index, name in enumerate(part_names)
                ],
            },
        )
    )

    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    player_takes = [
        {"part_id": "Soprano", "label": "Soprano", "expand_repeats": True, "take_signature": "take-Soprano"},
        {"part_id": "Alto", "label": "Alto", "expand_repeats": True, "take_signature": "take-Alto"},
        {"part_id": "Tenor", "label": "Tenor", "expand_repeats": False, "take_signature": "take-Tenor"},
    ]

    def quote(expand_repeats: bool) -> str:
        llm_client = _RecordingQuoteClient(
            {"part_id": "Soprano", "voicebank": "Dummy", "lyric_selection": lyric_selection}
        )
        app.state.llm_client = llm_client
        app.state.orchestrator._llm_client = llm_client
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={
                "message": "sing the soprano part",
                "expand_repeats": expand_repeats,
                "score_player_takes": player_takes,
            },
        )
        assert response.status_code == 200
        quotes = [text for text in llm_client.tool_results if "quote_ready" in text]
        assert len(quotes) == 1, llm_client.tool_results
        return quotes[0]

    written_order_quote = quote(False)
    assert (
        '"takes_removed_from_player": {"takes": ['
        '{"label": "Soprano", "reason": "rendered_with_repeats"}, '
        '{"label": "Alto", "reason": "rendered_with_repeats"}]}'
    ) in written_order_quote
    with_repeats_quote = quote(True)
    assert (
        '"takes_removed_from_player": {"takes": ['
        '{"label": "Tenor", "reason": "rendered_in_written_order"}]}'
    ) in with_repeats_quote

    player_takes = [take for take in player_takes if take["expand_repeats"]]
    assert "takes_removed_from_player" not in quote(True)

    # A take sung before its part was edited no longer matches the score.
    player_takes[1] = {**player_takes[1], "take_signature": "take-Alto-before-edit"}
    assert (
        '"takes_removed_from_player": {"takes": [{"label": "Alto", "reason": "score_edited"}]}'
    ) in quote(True)
    # A take from before jobs recorded signatures is never called out of date.
    player_takes[1] = {key: value for key, value in player_takes[1].items() if key != "take_signature"}
    assert "takes_removed_from_player" not in quote(True)


def test_a_take_records_the_signature_of_the_music_it_sings(client):
    _, app = client
    score = {"parts": [{"part_id": "Alto", "part_name": "Alto"}, {"part_id": "Men", "part_name": "Men"}]}
    summary = {"parts": [
        {"part_id": "Alto", "take_signature": "take-alto"},
        {"part_id": "Men", "take_signature": "take-men"},
    ]}
    track = app.state.orchestrator._build_synthesis_audio_track_metadata(
        score, {"part_id": "Men"}, score_summary=summary
    )
    assert track["part_id"] == "Men"
    assert track["take_signature"] == "take-men"
    # A summary without signatures, as before they existed, records none.
    assert app.state.orchestrator._build_synthesis_audio_track_metadata(
        score, {"part_id": "Men"}, score_summary={"parts": [{"part_id": "Men"}]}
    )["take_signature"] is None


def test_solfege_lines_are_regenerated_only_for_parts_whose_music_changed(client, tmp_path):
    from xml.etree import ElementTree as ET

    from src.api.solfege import add_solfege_lyric_verse

    test_client, app = client
    demo = PROJECT_ROOT / "ui" / "public" / "demo-scores" / "happy-birthday.xml"
    with_solfege = tmp_path / "with-solfege.xml"
    add_solfege_lyric_verse(demo, with_solfege, part_ids=["Alto"])
    # Drop one generated syllable, as a note edit leaves a new note without one.
    text = with_solfege.read_text(encoding="utf-8")
    generated = text.index('name="SightSinger Solfege"')
    start = text.rindex("<lyric", 0, generated)
    end = text.index("</lyric>", generated) + len("</lyric>")
    stale_xml = (text[:start] + text[end:]).encode("utf-8")

    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("happy-birthday.xml", stale_xml, "application/xml")},
    )
    assert upload.status_code == 200
    orchestrator = app.state.orchestrator
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    alto_with_line = {
        "part_id": "Alto", "raw_part_id": "P2", "part_signature": "alto-edited",
        "lyric_verses": [{"verse_number": "SSSolfege", "is_generated_solfege": True}],
    }

    def regenerate(previous_signature, current_part):
        return asyncio.run(orchestrator._regenerate_stale_solfege_lines(
            session_id, None,
            previous_summary={"parts": [{"part_id": "Alto", "part_signature": previous_signature}]},
            current_summary={"parts": [current_part]},
        ))

    # Unchanged music, or a changed part without a solfege line: nothing to do.
    assert regenerate("alto-edited", alto_with_line) is False
    assert regenerate("alto-before", {**alto_with_line, "lyric_verses": []}) is False
    assert asyncio.run(app.state.sessions.get_snapshot(session_id, None))["current_score"]["version"] == (
        before["current_score"]["version"]
    )

    assert regenerate("alto-before", alto_with_line) is True
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert after["current_score"]["version"] == before["current_score"]["version"] + 1
    active = asyncio.run(app.state.sessions.ensure_active_musicxml(session_id, None))
    root = ET.parse(active).getroot()
    alto_notes = [note for note in root.find("part[@id='P2']").iter("note") if note.find("pitch") is not None]
    assert all(
        any(lyric.get("name") == "SightSinger Solfege" for lyric in note.findall("lyric"))
        for note in alto_notes
    )


_HB_PIANO_ASSIGNMENT = {
    "score_instrument_id": "P4-I1",
    "playback_preset": {"soundfont_id": "FluidR3_GM", "bank": 0, "program": 0, "kind": "melodic"},
    "source": "llm_inferred",
    "evidence": ["instrument-name: Piano"],
}


def _upload_demo_with_real_parsing(test_client, app, demo_name="happy-birthday"):
    """Upload a demo song; parse_score runs for real so quotes price real durations."""
    from src.mcp.handlers import handle_parse_score

    stub_call_tool = _make_router_call_tool()

    def call_tool(name, arguments):
        if name == "parse_score":
            return handle_parse_score(arguments, "cpu")
        return stub_call_tool(name, arguments)

    app.state.router.call_tool = call_tool
    demo = PROJECT_ROOT / "ui" / "public" / "demo-scores" / f"{demo_name}.xml"
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": (f"{demo_name}.xml", demo.read_bytes(), "application/xml")},
    )
    assert upload.status_code == 200
    summary = parse_score(demo)["score_summary"]
    asyncio.run(app.state.sessions.set_score_summary(session_id, summary))
    return session_id, summary


def test_a_quote_settles_the_part_and_a_redundant_instrument_assignment_is_ignored(
    client, monkeypatch
):
    """The quote reply tells the UI the part is chosen, and its confirmation still binds.

    The LLM re-sends a program for the piano, which already has one. The quote
    drops it instead of failing, and so does the synthesize call, so both bind
    the same render choices.
    """
    test_client, app = client
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    alto_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    llm_client = _RecordingQuoteClient({
        "part_id": "Alto",
        "voicebank": "Dummy",
        "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
        "instrument_program_assignments": [_HB_PIANO_ASSIGNMENT],
    })
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the alto part"})
    assert quote.status_code == 200
    assert '"status": "quote_ready"' in llm_client.tool_results[-1], llm_client.tool_results

    confirm = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes, go ahead"})
    assert confirm.status_code == 200
    assert "instrument_program_assignments" not in started["arguments"], confirm.json()


def test_solfege_for_all_parts_is_one_tool_call_and_one_saved_version(client):
    """The LLM lists every part in one call; the result says what was done, so it stops."""
    from xml.etree import ElementTree as ET

    test_client, app = client
    session_id, _summary = _upload_demo_with_real_parsing(test_client, app, "amazing-grace")
    version_before = asyncio.run(app.state.sessions.get_snapshot(session_id, None))["current_score"]["version"]

    class AllPartsClient:
        def __init__(self):
            self.calls = 0
            self.tool_results: list[dict] = []

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            self.calls += 1
            last = history[-1].get("content", "") if history else ""
            if not (isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX)):
                return json.dumps({
                    "tool_calls": [{"name": "add_solfege_lyric_verse", "arguments": {
                        "parts": ["Sopran", "Alt", "Tenor", "Bass", "P5-Staff1"],
                        "reason": "Solfege for every part.",
                    }}],
                    "final_message": "Adding solfege.", "include_score": True,
                })
            text = last[len(TOOL_RESULT_PREFIX):]
            payload, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
            self.tool_results.append(payload)
            return json.dumps({"tool_calls": [], "final_message": "Done.", "include_score": False})

    llm_client = AllPartsClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "add solfege to all parts"})

    assert response.status_code == 200
    assert llm_client.calls == 2
    [result] = llm_client.tool_results
    assert result["status"] == "solfege_verses_ready"
    assert [target["part_id"] for target in result["completed_targets"]] == ["Sopran", "Alt", "Tenor", "Bass"]
    assert all(target["lyric_selection"]["name"] == "SightSinger Solfege" for target in result["completed_targets"])
    assert [(entry["part_id"], entry["code"]) for entry in result["skipped"]] == [
        ("P5-Staff1", "complex_target_requires_preparation"),
    ]
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["current_score"]["version"] == version_before + 1
    active = asyncio.run(app.state.sessions.ensure_active_musicxml(session_id, None))
    root = ET.parse(active).getroot()
    with_line = {
        part.get("id")
        for part in root.findall("part")
        if any(lyric.get("name") == "SightSinger Solfege" for lyric in part.iter("lyric"))
    }
    assert with_line == {"P1", "P2", "P3", "P4"}


def test_a_confirmation_that_states_a_default_flag_still_matches_its_quote(client, monkeypatch):
    """The quote left allow_lyric_propagation out; the confirming call sends false, its default."""
    test_client, app = client
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    men_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Men"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    llm_client = _RecordingQuoteClient({
        "part_id": "Men",
        "voicebank": "Dummy",
        "lyric_selection": {key: men_verse_1[key] for key in ("id", "number", "name")},
    })
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the men part"})
    assert quote.status_code == 200
    assert '"status": "quote_ready"' in llm_client.tool_results[-1]

    # The model restates defaults when it confirms, as it did in a local session.
    llm_client._arguments.update(
        {"allow_lyric_propagation": False, "require_solfege_lyrics": False, "solfege_pronunciation_patch": False}
    )
    confirm = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert confirm.status_code == 200
    assert "arguments" in started, (confirm.json(), llm_client.tool_results[-1])


def _message_only_payload(tool_result: str) -> dict:
    return json.loads(tool_result.split("Message-only payload:\n", 1)[1])


def _alto_verse_1_client(test_client, app, **extra_arguments):
    """The Happy Birthday demo, a client that quotes the Alto's verse 1 and then confirms it."""
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    alto_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    llm_client = _RecordingQuoteClient({
        "part_id": "Alto",
        "voicebank": "Dummy",
        "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
        **extra_arguments,
    })
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    return session_id, llm_client, started


def _alto_quote_session(test_client, app, monkeypatch):
    """The Happy Birthday demo, a client that quotes the Alto and then confirms it."""
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    session_id, llm_client, started = _alto_verse_1_client(test_client, app)
    quote = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the alto part"})
    assert quote.status_code == 200
    first_quote = _message_only_payload(llm_client.tool_results[-1])
    assert first_quote["status"] == "quote_ready"
    return session_id, llm_client, started, first_quote


def test_a_refused_confirmation_names_the_choice_that_changed(client, monkeypatch):
    test_client, app = client
    session_id, llm_client, started, first_quote = _alto_quote_session(test_client, app, monkeypatch)

    # The user turned With Repeats on after the quote, then said yes.
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes", "expand_repeats": True}
    )

    assert response.status_code == 200
    assert "arguments" not in started
    refusal = _message_only_payload(llm_client.tool_results[-1])
    assert refusal["action"] == "synthesis_quote_refresh_required"
    assert refusal["reason"] == "render_choices_changed"
    assert refusal["changed_choices"] == {"expand_repeats": {"quoted": False, "requested": True}}
    new_quote = refusal["quote"]
    assert new_quote["render_choices"]["expand_repeats"] is True
    # The nested quote is the quote tool's own payload; it also names what
    # changed since the quote awaiting confirmation.
    assert set(new_quote) == set(first_quote) | {"changed_choices"}
    assert new_quote["changed_choices"] == refusal["changed_choices"]
    assert new_quote["quote_id"] != first_quote["quote_id"]


@pytest.mark.parametrize(
    "quote_extras, confirm_extras",
    [
        # The shapes the model used in one production session (SIG-103): the same
        # part, named with different optional selectors on each call.
        (
            {"voice_id": "P_DERIVED_87F991C3E8", "source_voice_part_id": "voice part 1"},
            {
                "voice_id": "P_DERIVED_87F991C3E8",
                "source_voice_part_id": "voice part 1",
                "voice_part_id": "Women - voice part 1 (Derived)",
            },
        ),
        ({"voice_part_id": "Women - voice part 1 (Derived)"}, {}),
        ({}, {"voice_part_id": "voice part 1", "allow_lyric_propagation": True}),
    ],
)
def test_naming_the_part_differently_does_not_refuse_the_confirmation(
    client, monkeypatch, quote_extras, confirm_extras
):
    test_client, app = client
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    alto_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    target = {
        "part_id": "Alto",
        "voicebank": "Dummy",
        "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
    }
    llm_client = _RecordingQuoteClient({**target, **quote_extras})
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    quote = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the alto part"})
    assert quote.status_code == 200
    first_quote = _message_only_payload(llm_client.tool_results[-1])
    assert first_quote["status"] == "quote_ready"
    assert not set(first_quote["render_choices"]) & set(IGNORED_SYNTHESIS_TARGET_FIELDS)

    llm_client._arguments = {**target, **confirm_extras}
    confirm = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert confirm.status_code == 200
    assert "arguments" in started, (confirm.json(), llm_client.tool_results[-1:])
    assert not set(started["arguments"]) & set(IGNORED_SYNTHESIS_TARGET_FIELDS)
    assert llm_client.observed_quote_ids[-1] == first_quote["quote_id"]


def test_the_synthesis_tools_offer_only_part_id_as_the_target():
    from src.mcp.tools import list_tools

    for tool in list_tools({"prepare_synthesis_quote", "synthesize"}):
        properties = tool["inputSchema"]["properties"]
        assert "part_id" in tool["inputSchema"]["required"]
        assert not set(properties) & set(IGNORED_SYNTHESIS_TARGET_FIELDS), tool["name"]


@pytest.mark.parametrize("cause", ["score_version_changed", "quote_already_consumed"])
def test_a_refusal_without_a_changed_choice_still_carries_a_new_quote(client, monkeypatch, cause):
    test_client, app = client
    session_id, llm_client, started, first_quote = _alto_quote_session(test_client, app, monkeypatch)
    if cause == "score_version_changed":
        snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
        asyncio.run(app.state.sessions.set_score(session_id, snapshot["current_score"]["score"]))
    else:
        # The quote already paid for a take.
        from src.backend import credits

        real_get = credits.get_synthesis_quote
        monkeypatch.setattr(
            credits, "get_synthesis_quote", lambda quote_id: {**real_get(quote_id), "status": "consumed"}
        )
        # A used quote leaves the dynamic context, so only a model reusing its id
        # from the conversation reaches synthesize with it.
        llm_client._quote_id_from_context = lambda prompt_bundle: first_quote["quote_id"]

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert response.status_code == 200
    assert "arguments" not in started
    refusal = _message_only_payload(llm_client.tool_results[-1])
    assert refusal["reason"] == cause
    assert "changed_choices" not in refusal
    assert refusal["quote"]["status"] == "quote_ready"
    assert refusal["quote"]["quote_id"] != first_quote["quote_id"]


def test_a_requote_that_fails_is_nested_as_is_and_ends_the_turn(client, monkeypatch):
    """The voice now selected cannot sing the lyrics: the failed quote is final."""
    test_client, app = client
    session_id, _summary = _upload_demo_with_real_parsing(test_client, app)
    orchestrator = app.state.orchestrator
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    orchestrator._start_synthesis_job = fake_start_synthesis_job
    real_call_tool = app.state.router.call_tool

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {"id": "Quoted", "name": "Quoted Voice", "path": "assets/voicebanks/Quoted"},
                {"id": "Switched", "name": "Switched Voice", "path": "assets/voicebanks/Switched"},
            ]
        if name == "get_voicebank_info" and arguments.get("voicebank") == "Switched":
            return {**real_call_tool(name, arguments), "name": "Switched", "languages": ["ja"]}
        return real_call_tool(name, arguments)

    app.state.router.call_tool = call_tool
    orchestrator._cached_voicebank_ids = None
    orchestrator._cached_voicebank_details = None
    alto = {"id": None}
    calls: list[str] = []
    results: list[dict] = []

    class OverrideClient:
        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                if '"reason": "invalid_quote_presentation"' in last:
                    return _quote_presentation_reply(history)
                if '"reason": "message_only"' in last:
                    calls.append("reply_retry")
                    return json.dumps({"tool_calls": [], "final_message": "Here it is.",
                                       "include_score": False})
                calls.append("reply")
                results.append(_message_only_payload(last))
                # Try to re-quote anyway; the reply is rejected and nothing runs.
                return json.dumps({"tool_calls": [{"name": "prepare_synthesis_quote", "arguments": {}}],
                                   "final_message": "Re-quoting.", "include_score": False})
            summary = asyncio.run(app.state.sessions.get_snapshot(session_id, None))["score_summary"]
            selection = next(
                {key: item[key] for key in ("id", "number", "name")}
                for part in summary["parts"] if part["part_id"] == "Alto"
                for item in part["lyric_selections"] if item["number"] == "1"
            )
            base = {"part_id": "Alto", "voicebank": "Quoted", "language": "en", "lyric_selection": selection}
            quote_id = _QuoteThenSynthesizeClient._quote_id_from_context(prompt_bundle)
            if quote_id is None:
                calls.append("quote")
                return json.dumps({"tool_calls": [{"name": "prepare_synthesis_quote", "arguments": base}],
                                   "final_message": "Quoting.", "include_score": False})
            calls.append("synthesize")
            return json.dumps({"tool_calls": [{"name": "synthesize", "arguments": {
                **base, "quote_id": quote_id, "confirmed_voicebank_override": True}}],
                "final_message": "Starting.", "include_score": False})

    orchestrator._llm_client = OverrideClient()
    app.state.llm_client = orchestrator._llm_client
    assert test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the alto part", "selected_voicebank_id": "Quoted"},
    ).status_code == 200
    first_quote = results[-1]
    assert first_quote["status"] == "quote_ready"
    calls.clear()

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes", "selected_voicebank_id": "Switched"}
    )

    assert response.status_code == 200
    assert "arguments" not in started
    # The reply that tried to re-quote was rejected and ran nothing; its retry
    # answered in prose.
    assert calls == ["synthesize", "reply", "reply_retry"]
    assert response.json()["message"] == "Here it is."
    refusal = results[-1]
    assert refusal["reason"] == "ui_voicebank_changed"
    assert refusal["quote"]["status"] == "action_required"
    assert refusal["quote"]["action"] == "unsupported_synthesis_language"
    assert "changed_choices" not in refusal
    # No new quote was made: the old one is still the active one.
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["files"].get("active_synthesis_quote_id") == first_quote["quote_id"]


_CORRECTIVE_QUOTE_REPLY = {
    # SIG-100: the reply that should present the quote tries to re-quote with
    # another voice instead and promises work that would never run.
    "tool_calls": [
        {"name": "prepare_synthesis_quote",
         "arguments": {"part_id": "Alto", "voicebank": "Qixuan"}}
    ],
    "final_message": "I am preparing a new quote for the Alto part using Qixuan.",
    "include_score": False,
}


# A scripted reply that presents the quote correctly under the schema.
_PRESENT_THE_QUOTE = "present the quote"


class _ScriptedQuoteReplyClient:
    """Quote the Alto, then answer each message-only reply from a script."""

    def __init__(self, quote_arguments: dict, replies: list[dict]):
        self._quote_arguments = dict(quote_arguments)
        self._replies = list(replies)
        self.reply_histories: list[list[dict]] = []
        self.reply_prompts: list[str] = []

    def generate(self, prompt_bundle, history, *, role=None, **kwargs):
        last = history[-1].get("content", "") if history else ""
        if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
            self.reply_histories.append(list(history))
            self.reply_prompts.append(prompt_bundle.dynamic_prompt_text)
            reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
            if reply == _PRESENT_THE_QUOTE:
                return _quote_presentation_reply(history)
            return json.dumps(reply)
        return json.dumps(
            {"tool_calls": [{"name": "prepare_synthesis_quote", "arguments": self._quote_arguments}],
             "final_message": "Quoting.", "include_score": False}
        )


def _scripted_alto_quote_client(test_client, app, monkeypatch, replies):
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    alto_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    llm_client = _ScriptedQuoteReplyClient(
        {
            "part_id": "Alto",
            "voicebank": "Dummy",
            "language": "en",
            "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
        },
        replies,
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    return session_id, llm_client


def test_a_quote_reply_that_calls_a_tool_is_rejected_and_retried(client, monkeypatch):
    test_client, app = client
    session_id, llm_client = _scripted_alto_quote_client(
        test_client, app, monkeypatch, [_CORRECTIVE_QUOTE_REPLY, _PRESENT_THE_QUOTE]
    )

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert response.status_code == 200
    message = response.json()["message"]
    # The retry presented the quote, rendered from the checked structure.
    assert message.startswith("Here is the quote for this take.")
    assert "preparing a new quote" not in message
    first, retry = llm_client.reply_histories
    # The reply is asked for under the quote schema, which has no tool calls.
    # The retry sees the rejected reply and why, in a history of fixed size so
    # the quote payload stays within the entries the client sends.
    assert len(retry) == len(first) + 2
    assert retry[-2] == {"role": "assistant", "content": json.dumps(_CORRECTIVE_QUOTE_REPLY)}
    rejection = _message_only_payload(retry[-1]["content"])
    assert rejection["status"] == "rejected"
    assert rejection["reason"] == "invalid_quote_presentation"
    assert rejection["problems"] == ["quote_presentation is missing"]
    # The quote the user was shown is the one awaiting confirmation, presented
    # in this turn so only a later one can confirm it.
    quote = _message_only_payload(first[-1]["content"])
    assert quote["status"] == "quote_ready"
    assert f"| Total estimated credits | {quote['total_estimated_credits']} |" in message
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["files"].get("active_synthesis_quote_id") == quote["quote_id"]
    assert snapshot["files"].get("active_synthesis_quote_turn_id")


def _repeat_quote_session(test_client, app, monkeypatch, *, requested, available=None):
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    if available is not None:
        summary = {**summary, "repeat_expansion_available": available}
        asyncio.run(app.state.sessions.set_score_summary(session_id, summary))
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    alto_verse_1 = next(
        selection
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    arguments = {
        "part_id": "Alto",
        "voicebank": "Dummy",
        "language": "en",
        "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
    }
    if requested is not None:
        arguments["expand_repeats"] = requested
    llm_client = _RecordingQuoteClient(arguments)
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    return session_id, llm_client


def _quote_with_chat_repeat_request(client, monkeypatch):
    test_client, app = client
    session_id, llm_client = _repeat_quote_session(
        test_client, app, monkeypatch, requested=True
    )
    quoted = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing with repeats", "expand_repeats": False},
    )
    assert quoted.status_code == 200
    return test_client, app, session_id, llm_client, quoted


def test_explicit_chat_repeat_request_changes_quote_and_response(client, monkeypatch):
    _, _, _, llm_client, quoted = _quote_with_chat_repeat_request(client, monkeypatch)
    quote = _message_only_payload(llm_client.tool_results[-1])
    assert quote["render_choices"]["expand_repeats"] is True
    assert quote["estimate"]["expand_repeats"] is True
    assert quoted.json()["expand_repeats"] is True


def test_chat_repeat_quote_confirms_without_refresh(client, monkeypatch):
    test_client, app, session_id, llm_client, _ = _quote_with_chat_repeat_request(
        client, monkeypatch
    )
    started = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    confirmed = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes", "expand_repeats": True}
    )
    assert confirmed.status_code == 200
    assert started["arguments"]["expand_repeats"] is True
    assert "synthesis_quote_refresh_required" not in str(llm_client.tool_results[-1:])


def test_chat_repeat_quote_reply_sees_quoted_repeat_setting(client, monkeypatch):
    _, _, _, llm_client, _ = _quote_with_chat_repeat_request(client, monkeypatch)
    repeat_setting = llm_client.reply_prompts[0].split(
        "Repeat-expansion setting (authoritative):\n", 1
    )[1]
    assert json.loads(repeat_setting[: repeat_setting.index("\n}") + 2])[
        "expand_repeats"
    ] is True


def test_explicit_written_order_request_changes_quote_and_response(client, monkeypatch):
    test_client, app = client
    session_id, llm_client = _repeat_quote_session(
        test_client, app, monkeypatch, requested=False
    )
    quoted = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing in written order", "expand_repeats": True},
    )
    assert quoted.status_code == 200
    quote = _message_only_payload(llm_client.tool_results[-1])
    assert quote["render_choices"]["expand_repeats"] is False
    assert quoted.json()["expand_repeats"] is False


@pytest.mark.parametrize("ui_repeats", [True, False])
def test_omitted_chat_repeat_request_preserves_ui_setting(client, monkeypatch, ui_repeats):
    test_client, app = client
    session_id, llm_client = _repeat_quote_session(
        test_client, app, monkeypatch, requested=None
    )
    quoted = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the alto", "expand_repeats": ui_repeats},
    )
    assert quoted.status_code == 200
    quote = _message_only_payload(llm_client.tool_results[-1])
    assert quote["render_choices"]["expand_repeats"] is ui_repeats
    assert "expand_repeats" not in quoted.json()


def test_unexpandable_score_refuses_chat_repeat_request_without_quote(client, monkeypatch):
    test_client, app = client
    session_id, llm_client = _repeat_quote_session(
        test_client, app, monkeypatch, requested=True, available=False
    )
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing with repeats", "expand_repeats": False},
    )
    assert response.status_code == 200
    result = json.loads(llm_client.tool_results[-1].split(TOOL_RESULT_PREFIX, 1)[1])
    assert result["action"] == "repeat_expansion_unavailable"
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert not snapshot["files"].get("active_synthesis_quote_id")
    assert "expand_repeats" not in response.json()


def test_refused_synthesize_requote_ignores_its_repeat_argument(client, monkeypatch):
    """Guard: old code also lets the UI control a refused-synthesize requote."""
    test_client, app = client
    session_id, llm_client, started, _ = _alto_quote_session(test_client, app, monkeypatch)
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    asyncio.run(app.state.sessions.set_score(session_id, snapshot["current_score"]["score"]))
    llm_client._arguments["expand_repeats"] = True
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes", "expand_repeats": False},
    )
    assert response.status_code == 200
    assert "arguments" not in started
    refusal = _message_only_payload(llm_client.tool_results[-1])
    assert refusal["action"] == "synthesis_quote_refresh_required"
    assert refusal["quote"]["render_choices"]["expand_repeats"] is False


@pytest.mark.parametrize("expand_repeats", [True, False])
def test_a_quote_reply_is_told_the_repeat_setting_of_its_turn(client, monkeypatch, expand_repeats):
    # The reply presenting a quote must see the same repeat setting the quote
    # was priced with; otherwise a quote with repeats reads as unchanged from a
    # written-order one, and the reply cannot say what changed.
    test_client, app = client
    session_id, llm_client = _scripted_alto_quote_client(
        test_client, app, monkeypatch, [_PRESENT_THE_QUOTE]
    )

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes", "expand_repeats": expand_repeats},
    )

    assert response.status_code == 200
    quote = _message_only_payload(llm_client.reply_histories[0][-1]["content"])
    assert quote["status"] == "quote_ready"
    assert quote["render_choices"]["expand_repeats"] is expand_repeats
    repeat_setting = llm_client.reply_prompts[0].split(
        "Repeat-expansion setting (authoritative):\n", 1
    )[1]
    assert repeat_setting.lstrip().startswith("{")
    assert json.loads(repeat_setting[: repeat_setting.index("\n}") + 2])[
        "expand_repeats"
    ] is expand_repeats


def test_a_quote_whose_reply_never_presents_it_is_not_awaiting_confirmation(client, monkeypatch):
    test_client, app = client
    session_id, llm_client = _scripted_alto_quote_client(
        test_client, app, monkeypatch, [_CORRECTIVE_QUOTE_REPLY]
    )

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert response.status_code == 200
    message = response.json()["message"]
    assert "preparing a new quote" not in message
    assert message.startswith("I couldn't finish this request.")
    # One decision call, then every remaining call of the turn rejected.
    assert len(llm_client.reply_histories) == 9
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["files"].get("active_synthesis_quote_id") is None


class _ConsentClient:
    """Each turn makes the decision call it is given; quote replies present or fail.

    `next_call` is the decision step's tool call for the coming turn. With
    `present` false, every quote reply is prose, which the schema rejects, so the
    quote is never shown.
    """

    def __init__(self):
        self.next_call: dict | None = None
        self.present = True
        self.tool_results: list[dict] = []

    def generate(self, prompt_bundle, history, *, role=None, **kwargs):
        last = history[-1].get("content", "") if history else ""
        if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
            if '"reason": "invalid_quote_presentation"' not in last:
                self.tool_results.append(_message_only_payload(last))
            if self.present and kwargs.get("response_schema") is not None:
                return _quote_presentation_reply(history)
            return json.dumps({"tool_calls": [], "final_message": "Here is the quote.",
                               "include_score": False})
        return json.dumps({"tool_calls": [self.next_call], "final_message": "Working on it.",
                           "include_score": False})


def _consent_session(test_client, app, monkeypatch):
    session_id, summary = _upload_demo_with_real_parsing(test_client, app)
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    alto_verse_1 = next(
        {key: selection[key] for key in ("id", "number", "name")}
        for part in summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )
    target = {"part_id": "Alto", "voicebank": "Dummy", "lyric_selection": alto_verse_1}
    llm_client = _ConsentClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    return session_id, llm_client, started, target


def test_a_quote_the_user_never_saw_cannot_be_confirmed(client, monkeypatch):
    """SIG-105 follow-up: a reply that failed to show a quote, then "yes", sang it.

    The quote's reply never presented it, so it is not awaiting confirmation;
    a model that still confirms it by id is refused, and the fresh quote is shown.
    """
    test_client, app = client
    session_id, llm_client, started, target = _consent_session(test_client, app, monkeypatch)
    llm_client.next_call = {"name": "prepare_synthesis_quote", "arguments": target}
    llm_client.present = False
    unseen = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the alto part"})
    assert unseen.json()["message"].startswith("I couldn't finish this request.")
    unseen_quote = llm_client.tool_results[-1]
    assert unseen_quote["status"] == "quote_ready"

    llm_client.next_call = {
        "name": "synthesize", "arguments": {**target, "quote_id": unseen_quote["quote_id"]},
    }
    llm_client.present = True
    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert response.status_code == 200
    assert "arguments" not in started
    refusal = llm_client.tool_results[-1]
    assert refusal["reason"] == "quote_not_presented"
    assert refusal["quote"]["status"] == "quote_ready"
    assert response.json()["message"].startswith("Here is the quote for this take.")
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    assert snapshot["files"]["active_synthesis_quote_id"] == refusal["quote"]["quote_id"]


def test_a_new_quote_retires_the_old_one_and_names_what_changed(client, monkeypatch):
    test_client, app = client
    session_id, llm_client, started, target = _consent_session(test_client, app, monkeypatch)
    llm_client.next_call = {"name": "prepare_synthesis_quote", "arguments": target}
    test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing the alto part"})
    written_order = llm_client.tool_results[-1]
    assert "changed_choices" not in written_order

    # The user turns With Repeat on, and the model re-quotes.
    test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "yes", "expand_repeats": True}
    )
    with_repeats = llm_client.tool_results[-1]
    assert with_repeats["status"] == "quote_ready"
    assert with_repeats["changed_choices"] == {
        "expand_repeats": {"quoted": False, "requested": True}
    }

    # Back to written order, a model confirming the first quote is refused: its
    # choices match again, but the quote awaiting confirmation is the newer one.
    llm_client.next_call = {
        "name": "synthesize", "arguments": {**target, "quote_id": written_order["quote_id"]},
    }
    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert response.status_code == 200
    assert "arguments" not in started
    assert llm_client.tool_results[-1]["reason"] == "quote_not_presented"


def test_birthday_name_tool_is_offered_only_for_the_happy_birthday_demo(client):
    from src.backend.llm_prompt import build_prompt_bundle

    _, app = client
    orchestrator = app.state.orchestrator
    demo = {"demo_song": "happy-birthday"}
    names = lambda tools: [tool["name"] for tool in tools]
    assert names(orchestrator._score_tools(LlmRole.DEFAULT, demo)) == ["replace_birthday_name"]
    assert orchestrator._score_tools(LlmRole.DEFAULT, {"demo_song": "amazing-grace"}) == []
    assert orchestrator._score_tools(LlmRole.DEFAULT, {}) == []
    assert orchestrator._score_tools(LlmRole.PREPROCESS, demo) == []

    call = ToolCall(name="replace_birthday_name", arguments={"name": "Tom", "sung_text": "Tom"})
    assert orchestrator._first_invalid_tool_for_role([call], LlmRole.DEFAULT, {}) == "replace_birthday_name"
    assert orchestrator._first_invalid_tool_for_role([call], LlmRole.DEFAULT, demo) is None

    # The tool is listed per request, so the cached static prompt never changes.
    tools = orchestrator._llm_tools_for_role(LlmRole.DEFAULT)
    plain = build_prompt_bundle(tools, True)
    with_tool = build_prompt_bundle(
        tools, True, score_tools=orchestrator._score_tools(LlmRole.DEFAULT, demo)
    )
    assert with_tool.static_prompt_text == plain.static_prompt_text
    assert "replace_birthday_name" not in with_tool.static_prompt_text
    assert "Tools available for this score" in with_tool.dynamic_prompt_text
    assert "replace_birthday_name" in with_tool.dynamic_prompt_text
    assert "replace_birthday_name" not in plain.dynamic_prompt_text


def test_a_birthday_name_edits_the_score_then_quotes_in_the_same_turn(client, monkeypatch, tmp_path):
    """The name edit regenerates the Alto's solfege line and is followed by a quote."""
    from xml.etree import ElementTree as ET

    from src.api.solfege import add_solfege_lyric_verse

    from src.mcp.handlers import handle_parse_score

    test_client, app = client
    stub_call_tool = _make_router_call_tool()

    def call_tool(name, arguments):
        # The quote reparses for its lyric line and prices from the real durations.
        if name == "parse_score":
            return handle_parse_score(arguments, "cpu")
        return stub_call_tool(name, arguments)

    app.state.router.call_tool = call_tool
    # The real check runs the voicebank's phonemizer; here the split is taken as given.
    monkeypatch.setattr(
        "src.api.birthday_name._validate_name",
        lambda name, sung_text, voicebank_path: {"words": [word.split("-") for word in sung_text.split()]},
    )
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    demo = PROJECT_ROOT / "ui" / "public" / "demo-scores" / "happy-birthday.xml"
    with_solfege = tmp_path / "happy-birthday.xml"
    add_solfege_lyric_verse(demo, with_solfege, part_ids=["Alto"])
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("happy-birthday.xml", with_solfege.read_bytes(), "application/xml")},
    )
    assert upload.status_code == 200
    # The test router's parse is a stub; give the session the real summary.
    real_summary = parse_score(with_solfege)["score_summary"]
    asyncio.run(app.state.sessions.set_score_summary(session_id, real_summary))
    alto_verse_1 = next(
        selection
        for part in real_summary["parts"]
        if part["part_id"] == "Alto"
        for selection in part["lyric_selections"]
        if selection["number"] == "1"
    )

    class NameThenQuoteClient:
        def __init__(self):
            self.tool_results: list[dict] = []

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if not (isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX)):
                return json.dumps({
                    "tool_calls": [{"name": "replace_birthday_name",
                                    "arguments": {"name": "Henry", "sung_text": "Hen-ry", "voicebank": "Dummy"}}],
                    "final_message": "Writing Henry into the song.", "include_score": True,
                })
            text = last[len(TOOL_RESULT_PREFIX):]
            payload, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
            self.tool_results.append(payload)
            if payload.get("status") == "name_ready":
                return json.dumps({
                    # The piano already has a program; the assignment is redundant, not an error.
                    "tool_calls": [{"name": "prepare_synthesis_quote",
                                    "arguments": {"part_id": "Alto", "voicebank": "Dummy",
                                                  "lyric_selection": {key: alto_verse_1[key] for key in ("id", "number", "name")},
                                                  "instrument_program_assignments": [_HB_PIANO_ASSIGNMENT]}}],
                    "final_message": "Preparing a quote.", "include_score": False,
                })
            if payload.get("status") == "quote_ready":
                return _quote_presentation_reply(history)
            return json.dumps({"tool_calls": [], "final_message": "Here is the quote.", "include_score": False})

    llm_client = NameThenQuoteClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing it for Henry"})

    assert response.status_code == 200
    statuses = [result.get("action") or result.get("status") for result in llm_client.tool_results]
    assert statuses == ["name_ready", "quote_ready"], llm_client.tool_results
    assert llm_client.tool_results[0]["sung_text"] == "Hen-ry"
    assert "current_score" in response.json()

    active = asyncio.run(app.state.sessions.ensure_active_musicxml(session_id, None))
    root = ET.parse(active).getroot()
    measure = next(m for m in root.find("part[@id='P2']").findall("measure") if m.get("number") == "7")
    verse_1 = [
        lyric.findtext("text")
        for note in measure.findall("note")
        for lyric in note.findall("lyric")
        if lyric.get("number") == "1"
    ]
    assert verse_1[:2] == ["Hen", "ry"]
    # The Alto's solfege line was generated again on the edited notes.
    alto_notes = [note for note in root.find("part[@id='P2']").iter("note") if note.find("pitch") is not None]
    assert all(
        any(lyric.get("name") == "SightSinger Solfege" for lyric in note.findall("lyric"))
        for note in alto_notes
    )


def test_quote_charges_instrumentals_for_an_undeclared_part_only_if_the_llm_calls_it_one(
    client, monkeypatch
):
    """A part declaring no instrument is priced by the LLM's role decision."""
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    lyric_selection = {"id": "lyr_test_1", "number": "1", "name": "1"}
    asyncio.run(
        app.state.sessions.set_score(
            session_id,
            {
                "title": "Test",
                "selected_verse_number": "1",
                "selected_lyric_selection": lyric_selection,
                "parts": [
                    {"part_id": "Sop", "part_name": "Sop", "notes": []},
                    {"part_id": "Piano", "part_name": "Piano", "notes": []},
                ],
            },
        )
    )
    piano = {
        "score_instrument_id": "P3:default",
        "synthetic": True,
        "instrumental_candidate": True,
        "eligible_for_instrumental_midi": False,
        "is_percussion": False,
        "playback_preset": None,
    }
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "duration_seconds": 4,
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "parts": [
                    {
                        "part_index": 0,
                        "part_id": "Sop",
                        "part_name": "Sop",
                        "has_lyrics": True,
                        "lyric_selections": [lyric_selection],
                    },
                    {
                        "part_index": 1,
                        "part_id": "Piano",
                        "part_name": "Piano",
                        "has_lyrics": False,
                        "instruments": [piano],
                    },
                ],
                "instrument_program_resolution": {
                    "instrumental_score_instrument_ids": [],
                    "unresolved_score_instrument_ids": ["P3:default"],
                    "unresolved_reasons": {"P3:default": "undeclared_instrument_role"},
                    "playback_profile": "FluidR3_GM",
                },
            },
        )
    )
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )

    def quote(assignment: dict) -> dict:
        llm_client = _RecordingQuoteClient(
            {
                "part_id": "Sop",
                "voicebank": "Dummy",
                "lyric_selection": lyric_selection,
                "instrument_program_assignments": [
                    {"score_instrument_id": "P3:default", "source": "llm_inferred", **assignment}
                ],
            }
        )
        app.state.llm_client = llm_client
        app.state.orchestrator._llm_client = llm_client
        response = test_client.post(
            f"/sessions/{session_id}/chat", json={"message": "sing the soprano part"}
        )
        assert response.status_code == 200
        quotes = [text for text in llm_client.tool_results if "quote_ready" in text]
        assert len(quotes) == 1, llm_client.tool_results
        return json.loads(quotes[0][quotes[0].index("{"):])

    as_piano = quote(
        {"playback_preset": {"soundfont_id": "FluidR3_GM", "bank": 0, "program": 0, "kind": "melodic"}}
    )
    assert as_piano["estimate"]["instrumentals"]["has_instrumental_parts"] is True
    assert as_piano["instrumental_credits"] > 0
    as_vocal = quote({"role": "not_instrumental"})
    assert as_vocal["estimate"]["instrumentals"]["has_instrumental_parts"] is False
    assert as_vocal["instrumental_credits"] == 0


def test_synthesize_does_not_auto_enable_patch_for_user_solfege_like_lyrics(
    client,
    monkeypatch,
):
    test_client, app = client
    session_id = _create_session(test_client)
    # A bound quote needs the session's score identity.
    assert _upload_score(test_client, session_id).status_code == 200
    current_score = {
        "title": "User Solfege",
        "selected_verse_number": "1",
        "selected_lyric_selection": {
            "id": "lyr_user_solfege_like",
            "number": "1",
            "name": "",
        },
        "parts": [
            {
                "part_id": "Soprano",
                "part_name": "Soprano",
                "notes": [
                    {
                        "offset_beats": 0.0,
                        "duration_beats": 1.0,
                        "pitch_midi": 60.0,
                        "lyric": "do",
                        "is_rest": False,
                    }
                ],
            }
        ],
    }
    score_summary = {
        "title": "User Solfege",
        "available_verses": ["1"],
        "selected_verse_number": "1",
        "duration_seconds": 4,
        "parts": [
            {
                "part_index": 0,
                "part_id": "Soprano",
                "part_name": "Soprano",
                "lyric_selections": [
                    {
                        "id": "lyr_user_solfege_like",
                        "number": "1",
                        "name": "",
                    }
                ],
                "lyric_verses": [
                    {
                        "verse_number": "1",
                        "sample": ["do"],
                        "lyric_names": [],
                        "is_generated_solfege": False,
                    }
                ],
            }
        ],
    }
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    asyncio.run(app.state.sessions.set_score_summary(session_id, score_summary))
    llm_client = _QuoteThenSynthesizeClient(
        {
            "part_index": 0,
            "voicebank": "Dummy",
            "lyric_selection": {
                "id": "lyr_user_solfege_like",
                "number": "1",
                "name": "",
            },
        }
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["session_id"] = session_id_arg
        started["score"] = score_arg
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote_response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the soprano part"},
    )
    assert quote_response.status_code == 200
    assert "arguments" not in started

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes, go ahead"},
    )

    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert "solfege_pronunciation_patch" not in started["arguments"]


def test_message_mentioning_solfege_keeps_the_models_quote_choices(client):
    """The model left the flag out, so the quote is for the written words (SIG-193)."""
    test_client, app = client
    session_id, llm_client, _ = _alto_verse_1_client(test_client, app)

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={
            "message": "Render the alto with the written lyrics, no accompaniment, "
            "harmony or solfege"
        },
    )

    assert response.status_code == 200
    quote = _message_only_payload(llm_client.tool_results[-1])
    assert quote["status"] == "quote_ready"
    assert quote["render_choices"]["require_solfege_lyrics"] is False
    assert quote["render_choices"]["solfege_pronunciation_patch"] is False


def test_model_choosing_words_over_solfege_starts_the_word_take(client):
    """The model sent require_solfege_lyrics=false, so that value runs (SIG-193)."""
    test_client, app = client
    session_id, llm_client, started = _alto_verse_1_client(
        test_client, app, require_solfege_lyrics=False
    )

    quoted = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "Sing the alto with the written lyrics, not solfege"},
    )
    assert quoted.status_code == 200
    assert "arguments" not in started
    confirmed = test_client.post(f"/sessions/{session_id}/chat", json={"message": "yes"})

    assert confirmed.status_code == 200
    assert started["arguments"].get("require_solfege_lyrics") is not True
    assert not any("solfege_lyrics_required" in result for result in llm_client.tool_results)


def test_model_solfege_flag_drives_solfege_lyrics_required_followup(client):
    test_client, app = client
    session_id = _create_session(test_client)
    current_score = {
        "title": "Original Lyrics",
        "selected_verse_number": "1",
        "selected_lyric_selection": {
            "id": "lyr_original_lyrics",
            "number": "1",
            "name": "",
        },
        "parts": [
            {
                "part_id": "Alto",
                "part_name": "Alto",
                "notes": [
                    {
                        "offset_beats": 0.0,
                        "duration_beats": 1.0,
                        "pitch_midi": 60.0,
                        "lyric": "words",
                        "is_rest": False,
                    }
                ],
            }
        ],
    }
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Original Lyrics",
                "available_verses": ["1"],
                "selected_verse_number": "1",
                "duration_seconds": 4,
                "parts": [
                    {
                        "part_index": 0,
                        "part_id": "Alto",
                        "part_name": "Alto",
                        "lyric_selections": [
                            {
                                "id": "lyr_original_lyrics",
                                "number": "1",
                                "name": "",
                            }
                        ],
                    }
                ],
            },
        )
    )

    class SolfegeFollowupClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                payload = json.loads(last[len(TOOL_RESULT_PREFIX) :])
                assert payload["action"] == "solfege_lyrics_required"
                assert payload["diagnostics"]["solfege"]["lyric_mode"] == "not_solfege"
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "I need to prepare solfege lyrics first.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "synthesize",
                            "arguments": {
                                "part_index": 0,
                                "voicebank": "Dummy",
                                "lyric_selection": {
                                    "id": "lyr_original_lyrics",
                                    "number": "1",
                                    "name": "",
                                },
                                "require_solfege_lyrics": True,
                            },
                        }
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    app.state.llm_client = SolfegeFollowupClient()
    app.state.orchestrator._llm_client = app.state.llm_client
    started = {"value": False}

    async def fake_start_synthesis_job(*args, **kwargs):
        started["value"] = True
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the alto part in solfege"},
    )

    assert response.status_code == 200
    assert response.json()["message"] == "I need to prepare solfege lyrics first."
    assert started["value"] is False


def test_quote_in_the_turn_that_added_solfege_sees_the_new_lyric_line(client, monkeypatch):
    """A tool round that saves a new score also refreshes the summary later rounds check.

    The turn used to read the summary once, so quoting a solfege line added
    earlier in the same turn failed as an unknown lyric line, and the model kept
    retrying the quote and re-adding the solfege line.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("score.xml", VERSED_SCORE_XML, "application/xml")},
    )
    assert upload.status_code == 200
    monkeypatch.setattr(
        "src.backend.orchestrator.synthesize_preflight_action_required",
        lambda score, part_index: None,
    )

    class AddSolfegeThenQuoteClient:
        def __init__(self):
            self.tool_results: list[dict] = []

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if not (isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX)):
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "add_solfege_lyric_verse",
                                "arguments": {"parts": ["Soprano"], "reason": "Sing in solfege."},
                            }
                        ],
                        "final_message": "Adding solfege.",
                        "include_score": False,
                    }
                )
            # A message-only follow-up puts instructions before the tool result.
            text = last[len(TOOL_RESULT_PREFIX):]
            payload, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
            self.tool_results.append(payload)
            if payload.get("status") == "solfege_verses_ready":
                added = payload["completed_targets"][0]
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "prepare_synthesis_quote",
                                "arguments": {
                                    "part_id": added["part_id"],
                                    "voicebank": "Dummy",
                                    "lyric_selection": added["lyric_selection"],
                                    "require_solfege_lyrics": True,
                                },
                            }
                        ],
                        "final_message": "Preparing a quote.",
                        "include_score": False,
                    }
                )
            if payload.get("status") == "quote_ready":
                return _quote_presentation_reply(history)
            # Any other result ends the turn, so a regression fails instead of looping.
            return json.dumps(
                {"tool_calls": [], "final_message": "Done.", "include_score": False}
            )

    llm_client = AddSolfegeThenQuoteClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the soprano part in solfege"},
    )

    assert response.status_code == 200
    results = [result.get("action") or result.get("status") for result in llm_client.tool_results]
    assert results == ["solfege_verses_ready", "quote_ready"], llm_client.tool_results


def test_a_turn_that_keeps_calling_the_llm_stops_at_the_limit(client, caplog):
    """A model that never stops calling tools is cut off at the per-turn limit.

    Each round here gets an action_required result and answers it with the same
    tool call, as the solfege quote loop did. The turn must end with a fixed
    message instead of calling the model again, and the next message starts a
    new count.
    """
    from src.backend.orchestrator import LLM_CALLS_PER_TURN_LIMIT

    test_client, app = client
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("score.xml", VERSED_SCORE_XML, "application/xml")},
    )
    assert upload.status_code == 200

    class RepeatingClient:
        def __init__(self):
            self.calls = 0

        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            self.calls += 1
            # An incomplete lyric selection is always answered with
            # lyric_selection_required, which the model may act on again.
            return json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "prepare_synthesis_quote",
                            "arguments": {"part_index": 0, "voicebank": "Dummy"},
                        }
                    ],
                    "final_message": "Preparing a quote.",
                    "include_score": False,
                }
            )

    llm_client = RepeatingClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    with caplog.at_level("ERROR", logger="src.backend.orchestrator"):
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={"message": "sing the soprano part"},
        )

    assert response.status_code == 200
    assert llm_client.calls == LLM_CALLS_PER_TURN_LIMIT
    message = response.json()["message"]
    assert message.startswith("I couldn't finish this request.")
    assert "No credits were used." in message
    assert "(Ref: " in message
    assert any("llm_turn_limit_reached" in record.getMessage() for record in caplog.records)

    # The next message is a new turn with its own count.
    llm_client.calls = 0
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the soprano part"},
    )
    assert response.status_code == 200
    assert llm_client.calls == LLM_CALLS_PER_TURN_LIMIT


@pytest.mark.parametrize("demo_song", ["happy-birthday", None])
def test_job_input_records_the_demo_song_it_sings(client, demo_song):
    """A job records the demo song id from the score summary, never from the title or file name."""
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, None))
    summary = dict(snapshot.get("score_summary") or {})
    # The title and file name say "Happy Birthday" either way; only the marker counts.
    summary["title"] = "Happy Birthday"
    if demo_song:
        summary["demo_song"] = demo_song
    asyncio.run(app.state.sessions.set_score_summary(session_id, summary))

    _, _, provenance = asyncio.run(
        app.state.orchestrator._capture_job_input(session_id, snapshot["user_id"], "job-demo")
    )

    assert provenance["demoSongId"] == demo_song


def test_llm_modify_solfege_settings_updates_chat_and_ui_state(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload = test_client.post(
        f"/sessions/{session_id}/upload",
        headers=_auth_headers(),
        files={"file": ("score.xml", VERSED_SCORE_XML, "application/xml")},
    )
    assert upload.status_code == 200

    add_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"add_solfege_lyric_verse",'
            '"arguments":{"parts":["Soprano"],"reason":"Create solfege."}}],'
            '"final_message":"Adding solfege.","include_score":false}'
        )
    )
    app.state.orchestrator._llm_client = add_client
    add_response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers=_auth_headers(),
        json={"message": "add solfege"},
    )
    assert add_response.status_code == 200

    modify_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"modify_solfege_settings",'
            '"arguments":{"system":"fixed_do","reason":"User requested fixed do."}}],'
            '"final_message":"Changing to fixed do.","include_score":false}'
        )
    )
    app.state.orchestrator._llm_client = modify_client
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers=_auth_headers(),
        json={"message": "change to fixed do"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["solfege_settings"] == {
        "system": "fixed_do",
        "mode": "major",
        "revision": 2,
    }
    assert "current_score" in payload


def test_build_workflow_candidate_classifies_reviewable_postflight_result(client):
    _, app = client
    orchestrator = app.state.orchestrator
    tool_result = ToolExecutionResult(
        score={"title": "Derived"},
        audio_response={"type": "chat_text", "message": ""},
        action_required_payload={
            "status": "action_required",
            "action": "validation_failed_needs_review",
            "message": "Coverage still needs review.",
            "failed_validation_rules": [
                {
                    "rule": "validation_failed_needs_review",
                    "rule_name": "Coverage Needs Review",
                    "rule_severity": "P1",
                    "rule_domain": "LYRIC",
                    "impacted_measures": [7, 8, 9],
                    "impacted_ranges": [{"start": 7, "end": 9}],
                }
            ],
        },
    )

    candidate = orchestrator._build_workflow_candidate(
        attempt_number=2,
        tool_result=tool_result,
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )

    assert candidate is not None
    assert candidate.structurally_valid is True
    assert candidate.review_required is True
    assert candidate.comparable is True
    assert candidate.quality_class == 1
    assert candidate.structural_p1_measures == 0
    assert candidate.other_p1_measures == 3
    assert candidate.p2_measures == 0
    assert candidate.message == "Coverage still needs review."
    assert candidate.target_results == []


def test_build_workflow_candidate_uses_visible_targets_for_quality(client):
    _, app = client
    orchestrator = app.state.orchestrator
    tool_result = ToolExecutionResult(
        score={"title": "Derived"},
        audio_response={"type": "chat_text", "message": ""},
        action_required_payload={
            "status": "action_required",
            "action": "validation_failed_needs_review",
            "message": "Visible tenor still needs review.",
            "targets": [
                {
                    "target_voice_part_id": "voice part 1",
                    "visible": True,
                    "hidden_default_lane": False,
                    "issues": [
                        {
                            "rule": "validation_failed_needs_review",
                            "rule_severity": "P1",
                            "rule_domain": "LYRIC",
                            "impacted_measures": [7, 8, 9],
                            "impacted_ranges": [{"start": 7, "end": 9}],
                        }
                    ],
                },
                {
                    "target_voice_part_id": "voice part 3",
                    "visible": False,
                    "hidden_default_lane": True,
                    "issues": [],
                },
            ],
        },
    )

    candidate = orchestrator._build_workflow_candidate(
        attempt_number=2,
        tool_result=tool_result,
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )

    assert candidate is not None
    assert candidate.quality_class == 1
    assert candidate.other_p1_measures == 3
    assert candidate.structurally_valid is True
    assert len(candidate.target_results) == 2
    assert candidate.target_results[0]["quality_class"] == 1
    assert candidate.target_results[1]["quality_class"] == 3


def test_candidate_ranking_prefers_higher_quality_then_smaller_impact(client):
    _, app = client
    orchestrator = app.state.orchestrator
    class2_candidate = orchestrator._build_workflow_candidate(
        attempt_number=2,
        tool_result=ToolExecutionResult(
            score={"title": "Derived"},
            audio_response=None,
            followup_prompt=json.dumps(
                {
                    "status": "ready_with_warnings",
                    "warnings": [
                        {
                            "code": "partial_lyric_coverage",
                            "rule_metadata": {
                                "rule": "partial_lyric_coverage",
                                "rule_name": "Partial Lyric Coverage",
                                "rule_severity": "P2",
                                "rule_domain": "LYRIC",
                                "impacted_measures": [18],
                                "impacted_ranges": [{"start": 18, "end": 18}],
                            },
                        }
                    ],
                }
            ),
            review_required=True,
        ),
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )
    class1_candidate = orchestrator._build_workflow_candidate(
        attempt_number=1,
        tool_result=ToolExecutionResult(
            score={"title": "Derived"},
            audio_response={"type": "chat_text", "message": ""},
            action_required_payload={
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Needs review.",
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_name": "Coverage Needs Review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [7, 8],
                        "impacted_ranges": [{"start": 7, "end": 8}],
                    }
                ],
            },
        ),
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )

    assert class2_candidate is not None
    assert class1_candidate is not None
    assert orchestrator._candidate_is_better(class2_candidate, class1_candidate) is True
    assert orchestrator._candidate_is_better(class1_candidate, class2_candidate) is False


def test_workflow_returns_best_valid_candidate_when_followup_step_fails(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}

    async def fake_execute_tool_calls(*args, **kwargs):
        return ToolExecutionResult(
            score={"title": "Derived"},
            audio_response={"type": "chat_text", "message": ""},
            action_required_payload={
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Please review the best attempt so far.",
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_name": "Coverage Needs Review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [7, 18],
                        "impacted_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                    }
                ],
            },
            followup_prompt=json.dumps({"status": "action_required"}),
        )

    async def fake_decide_followup_with_llm(*args, **kwargs):
        return None, "LLM request failed. Please try again."

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived"}, "version": 2}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-1",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert response["type"] == "chat_text"
    assert response["message"] == "Please review the best attempt so far."
    assert response["review_required"] is True
    assert response["details"]["quality_class"] == 1
    assert response["details"]["issues"][0]["rule"] == "validation_failed_needs_review"
    assert response["current_score"] == {"score": {"title": "Derived"}, "version": 2}


@pytest.mark.parametrize("model_flag", [{}, {"require_solfege_lyrics": True}])
def test_followup_preprocess_handoff_starts_background_job(client, model_flag):
    _, app = client
    orchestrator = app.state.orchestrator
    score = {
        "title": "Test",
        "parts": [{"part_id": "Women", "part_name": "Women", "notes": []}],
        "selected_verse_number": "1",
    }
    snapshot = {
        "files": {"explicit_verse_number": "1"},
        "history": [{"role": "user", "content": "sing women in solfege"}],
        "score_summary": {
            "available_verses": ["1"],
            "selected_verse_number": "1",
        },
    }
    execute_calls = 0
    started: dict[str, object] = {}

    async def fake_execute_tool_calls(*args, **kwargs):
        nonlocal execute_calls
        execute_calls += 1
        return ToolExecutionResult(
            score=score,
            audio_response={"type": "chat_text", "message": ""},
            followup_prompt=json.dumps(
                {
                    "status": "action_required",
                    "code": "complex_target_requires_preparation",
                }
            ),
        )

    async def fake_decide_followup(*args, **kwargs):
        return (
            LlmResponse(
                tool_calls=[
                    ToolCall(
                        name="start_preprocess_voice_part_workflow",
                        arguments={
                            "request": {
                                "part_id": "Women",
                                "verse_number": "1",
                                "voicebank": "Qixuan_v2.7.0_DiffSinger_OpenUtau",
                                "language": "en",
                                "intensity": 0.7,
                                "solfege_pronunciation_patch": True,
                                "reason": "The selected line needs preparation.",
                                **model_flag,
                            }
                        },
                    )
                ],
                final_message="Preparing the Women's line now.",
                include_score=False,
            ),
            None,
        )

    async def fake_start_preprocess_job(
        session_id,
        current_score,
        tool_calls,
        **kwargs,
    ):
        started.update(
            {
                "session_id": session_id,
                "score": current_score,
                "tool_calls": tool_calls,
                **kwargs,
            }
        )
        return {
            "type": "chat_progress",
            "message": kwargs["initial_message"],
            "progress_url": "/jobs/preprocess-1",
        }

    async def fake_get_snapshot(*args, **kwargs):
        return snapshot

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup
    orchestrator._start_preprocess_job = fake_start_preprocess_job
    app.state.sessions.get_snapshot = fake_get_snapshot

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-1",
            snapshot,
            score,
            [ToolCall(name="add_solfege_lyric_verse", arguments={"part_index": 0})],
            initial_response_message="Adding solfege.",
            initial_include_score=False,
            initial_thought_block=None,
            initial_thought_summary=None,
            user_id="test-user",
            user_email="test@example.com",
            workflow_user_message="sing women in solfege",
        )
    )

    assert execute_calls == 1
    assert response["type"] == "chat_progress"
    assert response["progress_url"] == "/jobs/preprocess-1"
    assert started["tool_calls"] == []
    assert started["planning_context"]["target"] == {
        "part_id": "Women",
        "verse_number": "1",
    }
    assert started["planning_context"]["future_synthesis_request"] == {
        "voicebank": "Qixuan_v2.7.0_DiffSinger_OpenUtau",
        "language": "en",
        "intensity": 0.7,
        "solfege_pronunciation_patch": True,
        **model_flag,
    }
    assert started["planning_context"]["user_request"] == "sing women in solfege"


def test_followup_preprocess_handoff_asks_for_verse_with_model(client):
    _, app = client
    orchestrator = app.state.orchestrator
    score = {
        "title": "Test",
        "parts": [{"part_id": "Women", "part_name": "Women", "notes": []}],
        "selected_verse_number": "1",
    }
    snapshot = {
        "files": {},
        "history": [{"role": "user", "content": "sing women in solfege"}],
        "score_summary": {"available_verses": ["1", "2"], "selected_verse_number": "1"},
    }
    model_payloads: list[dict] = []
    history_messages: list[str] = []

    async def fake_execute_tool_calls(*args, **kwargs):
        return ToolExecutionResult(
            score=score,
            audio_response={"type": "chat_text", "message": ""},
            followup_prompt=json.dumps({"status": "action_required", "code": "preparation_needed"}),
        )

    async def fake_decide_followup(*args, **kwargs):
        return LlmResponse(
            tool_calls=[ToolCall(name="start_preprocess_voice_part_workflow", arguments={
                "request": {"part_id": "Women", "reason": "Needs preparation."}
            })],
            final_message="Preparing the Women's line now.",
            include_score=False,
        ), None

    async def fake_message_only(*args, **kwargs):
        model_payloads.append(json.loads(args[1]))
        return LlmResponse(
            tool_calls=[],
            final_message="Which verse would you like to sing, 1 or 2?",
            include_score=False,
        ), None

    async def fake_get_snapshot(*args, **kwargs):
        return snapshot

    async def fake_append_history(session_id, role, message):
        history_messages.append(message)

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup
    orchestrator._decide_message_only_followup_with_llm = fake_message_only
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_history = fake_append_history

    response = asyncio.run(orchestrator._run_llm_tool_workflow(
        "session-1", snapshot, score,
        [ToolCall(name="add_solfege_lyric_verse", arguments={"part_index": 0})],
        initial_response_message="Adding solfege.",
        initial_include_score=False,
        initial_thought_block=None,
        initial_thought_summary=None,
        user_id="test-user",
        user_email="test@example.com",
        workflow_user_message="sing women in solfege",
    ))

    assert response["type"] == "chat_text"
    assert response["message"] == "Which verse would you like to sing, 1 or 2?"
    assert response["action_required"]["action"] == "verse_selection_required"
    assert model_payloads[0]["action"] == "verse_selection_required"
    assert history_messages == [response["message"]]


def test_workflow_returns_best_invalid_error_when_no_structurally_valid_candidate_exists(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}

    async def fake_execute_tool_calls(*args, **kwargs):
        return ToolExecutionResult(
            score={"title": "Derived"},
            audio_response={"type": "chat_text", "message": ""},
            action_required_payload={
                "status": "action_required",
                "action": "structural_validation_failed",
                "message": "Derived section output is not synthesis-safe.",
                "validation": {
                    "structural": {
                        "max_simultaneous_notes": 2,
                        "simultaneous_conflict_count": 1,
                        "overlap_conflict_count": 0,
                    }
                },
                "failing_ranges": [{"start": 12, "end": 12}],
                "failed_validation_rules": [
                    {
                        "rule": "structural_validation_failed",
                        "rule_name": "Structural Validation Failed",
                        "rule_severity": "P0",
                        "rule_domain": "STRUCTURAL",
                        "impacted_measures": [12],
                        "impacted_ranges": [{"start": 12, "end": 12}],
                    }
                ],
            },
            followup_prompt=json.dumps({"status": "action_required"}),
        )

    async def fake_decide_followup_with_llm(*args, **kwargs):
        return None, "LLM request failed. Please try again."

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived"}, "version": 2}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-2",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert response["type"] == "chat_error"
    assert response["message"] == "Unable to produce a clean single singing line after 3 attempts."
    assert response["details"]["best_invalid_candidate"]["attempt_number"] == 1
    assert response["details"]["best_invalid_candidate"]["failing_ranges"] == [{"start": 12, "end": 12}]
    assert response["details"]["failed_validation_rules"][0]["rule"] == "structural_validation_failed"


def test_build_workflow_candidate_normalizes_postflight_severity_domain_keys(client):
    _, app = client
    orchestrator = app.state.orchestrator

    tool_result = ToolExecutionResult(
        score={"title": "Derived"},
        audio_response={"type": "chat_text", "message": ""},
        action_required_payload={
            "status": "action_required",
            "action": "validation_failed_needs_review",
            "message": "Lyric propagation did not meet minimum coverage.",
            "failed_validation_rules": [
                {
                    "rule": "validation_failed_needs_review",
                    "severity": "P1",
                    "domain": "LYRIC",
                    "impacted_measures": [1, 2, 3],
                }
            ],
        },
        followup_prompt=json.dumps({"status": "action_required"}),
    )

    candidate = orchestrator._build_workflow_candidate(
        attempt_number=1,
        tool_result=tool_result,
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )

    assert candidate is not None
    assert candidate.quality_class == 1
    assert candidate.other_p1_measures == 3
    assert candidate.structural_p1_measures == 0


def test_issue_fingerprint_inherits_outer_payload_scope_for_reviewable_postflight(client):
    _, app = client
    orchestrator = app.state.orchestrator
    tool_result = ToolExecutionResult(
        score={"title": "Derived"},
        audio_response={"type": "chat_text", "message": ""},
        action_required_payload={
            "status": "action_required",
            "action": "validation_failed_needs_review",
            "message": "Coverage still needs review.",
            "part_index": 0,
            "target_voice_part": "alto",
            "source_part_index": 0,
            "source_voice_part_id": "voice part 2",
            "failed_validation_rules": [
                {
                    "rule": "validation_failed_needs_review",
                    "rule_severity": "P1",
                    "rule_domain": "LYRIC",
                    "impacted_ranges": [{"start": 12, "end": 15}],
                }
            ],
        },
    )

    candidate = orchestrator._build_workflow_candidate(
        attempt_number=1,
        tool_result=tool_result,
        fallback_message="fallback",
        attempted_plan={"targets": []},
    )

    assert candidate is not None
    assert candidate.other_p1_issue_keys
    fingerprint = json.loads(candidate.other_p1_issue_keys[0])
    assert fingerprint["part_index"] == 0
    assert fingerprint["target_voice_part_id"] == "alto"
    assert fingerprint["source_part_index"] == 0
    assert fingerprint["source_voice_part_id"] == "voice part 2"


def test_latest_attempt_summary_preserves_structural_regression_reason(client):
    _, app = client
    orchestrator = app.state.orchestrator
    best_candidate = WorkflowCandidate(
        attempt_number=1,
        score={"title": "Best"},
        message="Best so far",
        plan={"targets": []},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=1,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 1, 0, 0, 0),
        issues=[],
        target_results=[],
        result_payload={},
        decision_reason="promoted",
    )
    latest_candidate = WorkflowCandidate(
        attempt_number=2,
        score={"title": "Latest"},
        message="Regression",
        plan={"targets": []},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=1,
        other_p1_measures=0,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(1, 0, 0, 0, 1),
        issues=[],
        target_results=[],
        result_payload={},
        out_of_scope_changed_section_count=2,
        plan_delta_size=3,
        decision_reason="rejected_regression",
    )

    summary = orchestrator._build_latest_attempted_plan_summary(
        latest_candidate,
        best_candidate,
    )

    assert summary is not None
    assert summary["not_promoted_reason"] == "rejected_regression"


def test_repair_context_current_issue_keys_uses_visible_target_issues(client):
    _, app = client
    orchestrator = app.state.orchestrator
    payload = {
        "status": "action_required",
        "action": "validation_failed_needs_review",
        "targets": [
            {
                "part_index": 0,
                "target_voice_part_id": "alto",
                "visible": True,
                "issues": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_ranges": [{"start": 12, "end": 15}],
                    }
                ],
            }
        ],
    }

    repair_context = orchestrator._build_repair_context_summary(
        payload,
        baseline_plan=None,
        attempt_number=2,
        max_attempts=3,
        latest_candidate=None,
        best_candidate=None,
        fixed_structural_issue_keys=set(),
        fixed_other_issue_keys=set(),
    )

    assert repair_context["current_issue_keys"]
    fingerprint = json.loads(repair_context["current_issue_keys"][0])
    assert fingerprint["target_voice_part_id"] == "alto"
    assert fingerprint["affected_spans"] == [{"start": 12, "end": 15}]


def test_preprocess_attempt_summary_records_malformed_followup_prompt_reason(client):
    _, app = client
    orchestrator = app.state.orchestrator
    summary = orchestrator._build_preprocess_attempt_summary(
        attempt_number=1,
        tool_calls=[ToolCall(name="preprocess_voice_parts", arguments={})],
        tool_result=ToolExecutionResult(
            score={"title": "Derived"},
            audio_response=None,
            followup_prompt="{not-json",
            review_required=True,
        ),
        candidate=None,
        replaced_best_valid=False,
        replaced_best_invalid=False,
        baseline_plan_source_for_next_repair="latest_attempted_plan",
        used_bootstrap_plan_baseline=False,
    )

    assert summary["internal_error_reason"] == "malformed_followup_prompt_json"
    assert summary["baseline_plan_source_for_next_repair"] == "latest_attempted_plan"
    assert summary["used_bootstrap_plan_baseline"] is False


def test_format_llm_error_returns_plain_timeout_message(client):
    _, app = client
    orchestrator = app.state.orchestrator

    assert (
        orchestrator._format_llm_error(RuntimeError("Gemini request timed out."))
        == "Gemini request timed out."
    )


def test_format_llm_error_returns_plain_non_json_message(client):
    _, app = client
    orchestrator = app.state.orchestrator

    assert (
        orchestrator._format_llm_error(RuntimeError("Gemini service unavailable."))
        == "Gemini service unavailable."
    )


@pytest.mark.parametrize("provider", ["Gemini", "OpenAI"])
def test_format_llm_error_returns_provider_connection_message(client, provider):
    _, app = client
    orchestrator = app.state.orchestrator

    error = LlmConnectionError(provider, "Remote end closed connection without response")
    assert (
        orchestrator._format_llm_error(error)
        == f"{provider} connection failed. Please try again later."
    )


def test_repair_planning_prompt_includes_target_voice_part_constraints(client):
    _, app = client
    orchestrator = app.state.orchestrator

    prompt = orchestrator._build_repair_planning_prompt(
        best_candidate=None,
        bootstrap_plan_baseline=None,
        latest_candidate=None,
        action_required_payload={
            "status": "action_required",
            "action": "target_voice_part_not_found",
            "message": "Requested voice part was not found in the selected part.",
            "part_index": 3,
            "voice_part_options": ["voice part 1"],
        },
        attempt_number=1,
        max_attempts=3,
    )

    payload = json.loads(prompt)
    constraints = payload.get("repair_constraints") or []
    assert any("voice_part_options" in constraint for constraint in constraints)
    assert any("Do not create new voice_part_id values" in constraint for constraint in constraints)


def test_workflow_keeps_better_later_valid_candidate_when_followup_fails(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}
    attempts = {"count": 0}

    async def fake_execute_tool_calls(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return ToolExecutionResult(
                score={"title": "Derived-1"},
                audio_response={"type": "chat_text", "message": ""},
                action_required_payload={
                    "status": "action_required",
                    "action": "validation_failed_needs_review",
                    "message": "First attempt review.",
                    "failed_validation_rules": [
                        {
                            "rule": "validation_failed_needs_review",
                            "rule_name": "Coverage Needs Review",
                            "rule_severity": "P1",
                            "rule_domain": "LYRIC",
                            "impacted_measures": [7, 8],
                            "impacted_ranges": [{"start": 7, "end": 8}],
                        }
                    ],
                },
                followup_prompt=json.dumps({"status": "action_required", "attempt": 1}),
            )
        return ToolExecutionResult(
            score={"title": "Derived-2"},
            audio_response=None,
            followup_prompt=json.dumps(
                {
                    "status": "ready_with_warnings",
                    "message": "Second attempt review.",
                    "warnings": [
                        {
                            "code": "partial_lyric_coverage",
                            "rule_metadata": {
                                "rule": "partial_lyric_coverage",
                                "rule_name": "Partial Lyric Coverage",
                                "rule_severity": "P2",
                                "rule_domain": "LYRIC",
                                "impacted_measures": [18],
                                "impacted_ranges": [{"start": 18, "end": 18}],
                            },
                        }
                    ],
                }
            ),
            review_required=True,
        )

    followup_calls = {"count": 0}

    async def fake_decide_followup_with_llm(*args, **kwargs):
        followup_calls["count"] += 1
        if followup_calls["count"] == 1:
            return (
                LlmResponse(
                    tool_calls=[ToolCall(name="preprocess_voice_parts", arguments={})],
                    final_message="Trying one more repair.",
                    include_score=False,
                ),
                None,
            )
        return None, "LLM request failed. Please try again."

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived-2"}, "version": 3}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-3",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert response["type"] == "chat_text"
    assert response["message"] == "Second attempt review."
    assert response["review_required"] is True
    assert response["details"]["quality_class"] == 2
    assert response["details"]["warnings"][0]["code"] == "partial_lyric_coverage"
    assert response["current_score"] == {"score": {"title": "Derived-2"}, "version": 3}


def test_workflow_stops_after_class3_candidate_even_if_followup_returns_tool_calls(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}

    async def fake_execute_tool_calls(*args, **kwargs):
        return ToolExecutionResult(
            score={"title": "Derived-clean"},
            audio_response=None,
            followup_prompt=json.dumps(
                {
                    "status": "ready",
                    "message": "Clean derived score ready.",
                    "warnings": [],
                }
            ),
            review_required=True,
        )

    async def fake_decide_followup_with_llm(*args, **kwargs):
        return (
            LlmResponse(
                tool_calls=[ToolCall(name="preprocess_voice_parts", arguments={"request": {"plan": {}}})],
                final_message="The derived score is ready for review.",
                include_score=False,
            ),
            None,
        )

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived-clean"}, "version": 4}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-4",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert response["type"] == "chat_text"
    assert response["message"] == "The derived score is ready for review."
    assert response["review_required"] is True
    assert response["details"]["quality_class"] == 3
    assert response["details"]["issues"] == []
    assert response["current_score"] == {"score": {"title": "Derived-clean"}, "version": 4}


def test_workflow_publishes_attempt_messages_during_preprocess_repairs(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}
    attempts = {"count": 0}
    published: list[list[dict[str, object]]] = []

    async def fake_execute_tool_calls(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return ToolExecutionResult(
                score={"title": "Derived-1"},
                audio_response={"type": "chat_text", "message": ""},
                action_required_payload={
                    "status": "action_required",
                    "action": "validation_failed_needs_review",
                    "message": "First attempt review.",
                    "failed_validation_rules": [
                        {
                            "rule": "validation_failed_needs_review",
                            "rule_name": "Coverage Needs Review",
                            "rule_severity": "P1",
                            "rule_domain": "LYRIC",
                            "impacted_measures": [7],
                            "impacted_ranges": [{"start": 7, "end": 7}],
                        }
                    ],
                },
                followup_prompt=json.dumps({"status": "action_required", "attempt": 1}),
            )
        return ToolExecutionResult(
            score={"title": "Derived-2"},
            audio_response={"type": "chat_text", "message": ""},
            action_required_payload={
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Second attempt review.",
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_name": "Coverage Needs Review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [8],
                        "impacted_ranges": [{"start": 8, "end": 8}],
                    }
                ],
            },
            followup_prompt=json.dumps({"status": "action_required", "attempt": 2}),
        )

    followup_calls = {"count": 0}

    async def fake_decide_followup_with_llm(*args, **kwargs):
        followup_calls["count"] += 1
        if followup_calls["count"] == 1:
            return (
                LlmResponse(
                    tool_calls=[ToolCall(name="preprocess_voice_parts", arguments={})],
                    final_message="Trying one more repair.",
                    include_score=False,
                    thought_summary="Repair thought summary",
                ),
                None,
            )
        return None, "Gemini request timed out."

    async def fake_progress_callback(attempt_messages):
        published.append(copy.deepcopy(attempt_messages))

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived-2"}, "version": 3}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-progress",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="Initial thought summary",
            user_id="test-user",
            user_email="test@example.com",
            progress_callback=fake_progress_callback,
        )
    )

    assert response["type"] == "chat_text"
    assert published[0][0]["attempt_number"] == 1
    assert published[0][0]["message"] == "Starting preprocess"
    repair_batch = next(
        batch for batch in published if any(entry.get("attempt_number") == 2 for entry in batch)
    )
    repair_entry = next(entry for entry in repair_batch if entry.get("attempt_number") == 2)
    assert repair_entry["message"] == "Trying one more repair."
    assert repair_entry["thought_summary"] == "Repair thought summary"


def test_workflow_reprompts_when_class1_candidate_stops_early(client):
    _, app = client
    orchestrator = app.state.orchestrator
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}
    execute_calls = {"count": 0}
    followup_calls = {"count": 0}

    async def fake_execute_tool_calls(*args, **kwargs):
        execute_calls["count"] += 1
        if execute_calls["count"] == 1:
            return ToolExecutionResult(
                score={"title": "Derived-reviewable"},
                audio_response=None,
                action_required_payload={
                    "status": "action_required",
                    "action": "validation_failed_needs_review",
                    "message": "Coverage still needs review.",
                    "failed_validation_rules": [
                        {
                            "rule": "validation_failed_needs_review",
                            "rule_name": "Coverage Needs Review",
                            "rule_severity": "P1",
                            "rule_domain": "LYRIC",
                            "impacted_measures": [7, 18],
                            "impacted_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                        }
                    ],
                },
                followup_prompt=json.dumps({"status": "action_required"}),
            )
        return ToolExecutionResult(
            score={"title": "Derived-clean"},
            audio_response=None,
            followup_prompt=json.dumps(
                {
                    "status": "ready",
                    "message": "Clean derived score ready.",
                    "warnings": [],
                }
            ),
            review_required=True,
        )

    async def fake_decide_followup_with_llm(*args, **kwargs):
        followup_calls["count"] += 1
        if followup_calls["count"] == 1:
            return (
                LlmResponse(
                    tool_calls=[
                        ToolCall(
                            name="preprocess_voice_parts",
                            arguments={"request": {"plan": {"targets": []}}},
                        )
                    ],
                    final_message="Retrying the failing lyric ranges.",
                    include_score=False,
                ),
                None,
            )
        return (
            LlmResponse(
                tool_calls=[],
                final_message="The derived score is ready for review.",
                include_score=False,
            ),
            None,
        )

    async def fake_get_snapshot(*args, **kwargs):
        if execute_calls["count"] >= 2:
            return {"current_score": {"score": {"title": "Derived-clean"}, "version": 5}}
        return {"current_score": {"score": {"title": "Original"}, "version": 1}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-4b",
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert execute_calls["count"] == 2
    assert followup_calls["count"] == 2
    assert response["type"] == "chat_text"
    assert response["message"] == "The derived score is ready for review."
    assert response["review_required"] is True
    assert response["details"]["quality_class"] == 3
    assert response["current_score"] == {"score": {"title": "Derived-clean"}, "version": 5}


def test_workflow_publishes_repair_notice_before_repair_plan_returns(client):
    _, app = client
    orchestrator = app.state.orchestrator
    execute_calls = {"count": 0}
    notice_text = "Some notes in bars 7 and 18 lost their words; re-matching the lyrics now."
    plan_text = "Retrying the failing lyric ranges."
    published: list[list[dict]] = []
    notice_prompts: list[str] = []

    async def fake_execute_tool_calls(*args, **kwargs):
        execute_calls["count"] += 1
        if execute_calls["count"] == 1:
            return ToolExecutionResult(
                score={"title": "Derived-reviewable"},
                audio_response=None,
                action_required_payload={
                    "status": "action_required",
                    "action": "validation_failed_needs_review",
                    "message": "Coverage still needs review.",
                    "failed_validation_rules": [
                        {
                            "rule": "validation_failed_needs_review",
                            "rule_name": "Coverage Needs Review",
                            "rule_severity": "P1",
                            "rule_domain": "LYRIC",
                            "impacted_measures": [7, 18],
                            "impacted_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                        }
                    ],
                },
                followup_prompt=json.dumps({"status": "action_required"}),
            )
        return ToolExecutionResult(
            score={"title": "Derived-clean"},
            audio_response=None,
            followup_prompt=json.dumps(
                {"status": "ready", "message": "Clean derived score ready.", "warnings": []}
            ),
            review_required=True,
        )

    async def progress_callback(attempt_messages):
        published.append(copy.deepcopy(attempt_messages))

    def notice_published() -> bool:
        return any(
            entry.get("attempt_number") == 2 and entry.get("message") == notice_text
            for snapshot_entries in published
            for entry in snapshot_entries
        )

    async def fake_repair_planning(snapshot, prompt, *args, **kwargs):
        repair_prompts.append(prompt)
        # The repair plan only returns once the notice is visible to the user.
        for _ in range(200):
            if notice_published():
                break
            await asyncio.sleep(0.01)
        return (
            LlmResponse(
                tool_calls=[
                    ToolCall(
                        name="preprocess_voice_parts",
                        arguments={"request": {"plan": {"targets": []}}},
                    )
                ],
                final_message=plan_text,
                include_score=False,
            ),
            None,
        )

    notice_kwargs: list[dict] = []
    repair_prompts: list[str] = []

    async def fake_message_only(snapshot, tool_summary, *args, **kwargs):
        if "PREPROCESS_REPAIR_STARTING" in tool_summary:
            notice_prompts.append(tool_summary)
            notice_kwargs.append(kwargs)
            return LlmResponse(tool_calls=[], final_message=notice_text, include_score=False), None
        return (
            LlmResponse(
                tool_calls=[],
                final_message="The derived score is ready for review.",
                include_score=False,
            ),
            None,
        )

    async def fake_get_snapshot(*args, **kwargs):
        if execute_calls["count"] >= 2:
            return {"current_score": {"score": {"title": "Derived-clean"}, "version": 5}}
        return {"current_score": {"score": {"title": "Original"}, "version": 1}}

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_repair_planning
    orchestrator._decide_message_only_followup_with_llm = fake_message_only
    app.state.sessions.get_snapshot = fake_get_snapshot
    app.state.sessions.append_preprocess_attempt_summary = lambda *args, **kwargs: asyncio.sleep(0)

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            "session-repair-notice",
            {"score_summary": {"title": "Test"}},
            {"title": "Original"},
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
            progress_callback=progress_callback,
        )
    )

    assert len(notice_prompts) == 1
    notice_payload = json.loads(notice_prompts[0])
    repair_envelope = json.loads(repair_prompts[0])
    assert notice_payload["attempt_number"] == 2
    # The notice gets the same failure fields as the repair call, but not its
    # phase, which would make the model plan instead of writing a message.
    for key in ("tool_result", "repair_constraints", "repair_context"):
        assert notice_payload[key] == repair_envelope[key]
    assert notice_payload["tool_result"]["action"] == "validation_failed_needs_review"
    assert "phase" not in notice_payload
    assert "baseline_plan" not in notice_payload
    assert "do not ask the user anything" in notice_kwargs[0]["rejection_detail"]
    assert notice_published()
    attempt_2 = next(
        entry for entry in response["details"]["attempt_messages"] if entry["attempt_number"] == 2
    )
    assert attempt_2["message"] == f"{notice_text}\n\n{plan_text}"
    assert [entry["attempt_number"] for entry in response["details"]["attempt_messages"]] == [1, 2]


def test_merge_repair_attempt_entry_without_notice_adds_plan_entry(client):
    _, app = client
    orchestrator = app.state.orchestrator
    attempt_messages = [{"attempt_number": 1, "message": "Starting"}]

    orchestrator._merge_repair_attempt_entry(
        attempt_messages,
        {"attempt_number": 2, "message": "Retrying bar 10.", "thought_summary": "t"},
    )

    assert attempt_messages == [
        {"attempt_number": 1, "message": "Starting"},
        {"attempt_number": 2, "message": "Retrying bar 10.", "thought_summary": "t"},
    ]


def test_build_repair_planning_prompt_returns_structured_json_envelope(client):
    _, app = client
    orchestrator = app.state.orchestrator
    candidate = WorkflowCandidate(
        attempt_number=1,
        score={"title": "Derived"},
        message="Coverage still needs review.",
        plan={"targets": [{"target": {"part_index": 0, "voice_part_id": "alto"}, "sections": []}]},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=2,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 2, 0, 0, 0),
        issues=[
            {
                "rule": "validation_failed_needs_review",
                "rule_severity": "P1",
                "rule_domain": "LYRIC",
                "impacted_measures": [7, 18],
            }
        ],
        target_results=[],
        result_payload={"status": "action_required", "action": "validation_failed_needs_review"},
    )

    prompt = orchestrator._build_repair_planning_prompt(
        candidate,
        None,
        candidate,
        {"status": "action_required", "action": "validation_failed_needs_review"},
        attempt_number=1,
        max_attempts=3,
    )
    payload = json.loads(prompt)

    assert payload["tool"] == "preprocess_voice_parts"
    assert payload["phase"] == "preprocess_repair_planning"
    assert payload["baseline_plan_source"] == "best_plan_so_far"
    assert payload["baseline_plan"]["targets"][0]["target"]["voice_part_id"] == "alto"
    assert payload["tool_result"]["action"] == "validation_failed_needs_review"
    assert payload["repair_context"]["attempt_number"] == 1
    assert payload["repair_context"]["max_attempts"] == 3
    assert payload["repair_context"]["quality_class"] == 1
    assert payload["latest_attempted_plan_summary"]["outcome_stage"] == "postflight_reviewable"


def _ready_candidate_with_score(quality_class: int) -> WorkflowCandidate:
    return WorkflowCandidate(
        attempt_number=1,
        score={"title": "Derived"},
        message="The derived line is ready.",
        plan={"targets": [{"target": {"part_index": 0, "voice_part_id": "alto"}, "sections": []}]},
        review_required=True,
        outcome_stage="ready",
        outcome_preference=0,
        comparable=True,
        quality_class=quality_class,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=0,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 0, 0, 0, 0),
        issues=[],
        target_results=[],
        result_payload={
            "status": "ready",
            "score": {"title": "Derived", "parts": [{"part_id": "P1", "notes": []}]},
            "targets": [{"target_voice_part_id": "alto"}],
            "validation": {"lyric_coverage_ratio": 1.0},
        },
    )


def test_build_repair_planning_prompt_omits_result_score(client):
    _, app = client
    orchestrator = app.state.orchestrator
    candidate = _ready_candidate_with_score(quality_class=1)

    prompt = orchestrator._build_repair_planning_prompt(
        candidate,
        None,
        candidate,
        None,
        attempt_number=1,
        max_attempts=3,
    )
    payload = json.loads(prompt)

    assert "score" not in payload["tool_result"]
    assert payload["tool_result"]["targets"] == [{"target_voice_part_id": "alto"}]
    assert payload["tool_result"]["validation"] == {"lyric_coverage_ratio": 1.0}
    assert "score" in candidate.result_payload


def test_render_selected_candidate_response_omits_result_score_from_prompt(client):
    _, app = client
    orchestrator = app.state.orchestrator
    candidate = _ready_candidate_with_score(quality_class=3)
    prompts: list[str] = []

    async def fake_get_snapshot(*args, **kwargs):
        return {"current_score": {"score": {"title": "Derived"}, "version": 2}}

    async def fake_message_only(snapshot, tool_summary, *args, **kwargs):
        prompts.append(tool_summary)
        return (
            LlmResponse(tool_calls=[], final_message="Ready for review.", include_score=False),
            None,
        )

    app.state.sessions.get_snapshot = fake_get_snapshot
    orchestrator._decide_message_only_followup_with_llm = fake_message_only

    response = asyncio.run(
        orchestrator._render_selected_candidate_response(
            "session-terminal",
            "test-user",
            {"title": "Derived"},
            candidate,
            stop_reason="quality_class_3",
        )
    )

    assert response is not None
    assert len(prompts) == 1
    serialized = prompts[0].split("\n\n", 1)[0]
    payload = json.loads(serialized)
    assert "score" not in payload
    assert payload["targets"] == [{"target_voice_part_id": "alto"}]
    assert payload["validation"] == {"lyric_coverage_ratio": 1.0}
    assert payload["stop_reason"] == "quality_class_3"
    assert "score" in candidate.result_payload


def test_build_repair_planning_prompt_bootstraps_from_bootstrap_baseline(client):
    _, app = client
    orchestrator = app.state.orchestrator
    latest_candidate = WorkflowCandidate(
        attempt_number=1,
        score={"title": "Derived"},
        message="Coverage still needs review.",
        plan={"targets": [{"target": {"part_index": 0, "voice_part_id": "alto"}, "sections": []}]},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=2,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 2, 0, 0, 0),
        issues=[],
        target_results=[],
        result_payload={"status": "action_required", "action": "validation_failed_needs_review"},
    )
    bootstrap_baseline = BootstrapPlanBaseline(
        attempt_number=1,
        plan={"targets": [{"target": {"part_index": 0, "voice_part_id": "alto"}, "sections": []}]},
        action="plan_lint_failed",
        lint_findings=[{"rule": "same_part_chord_source_underclaimed_by_visible_targets"}],
        repair_scopes=[],
    )

    payload = json.loads(
        orchestrator._build_repair_planning_prompt(
            None,
            bootstrap_baseline,
            latest_candidate,
            {"status": "action_required", "action": "validation_failed_needs_review"},
            attempt_number=1,
            max_attempts=3,
        )
    )

    assert payload["baseline_plan_source"] == "bootstrap_plan_baseline"
    assert payload["baseline_plan"]["targets"][0]["target"]["voice_part_id"] == "alto"
    assert payload["latest_attempted_plan_summary"] is None


def test_select_repair_baseline_falls_back_to_latest_attempted_plan(client):
    _, app = client
    orchestrator = app.state.orchestrator

    source, plan = orchestrator._select_repair_baseline(
        best_candidate=None,
        bootstrap_baseline=None,
        latest_attempted_plan={
            "targets": [{"target": {"part_index": 0, "voice_part_id": "alto"}, "sections": []}]
        },
    )

    assert source == "latest_attempted_plan"
    assert plan is not None
    assert plan["targets"][0]["target"]["voice_part_id"] == "alto"


def test_compute_plan_change_metrics_treats_anchor_local_reshaping_as_in_scope(client):
    _, app = client
    orchestrator = app.state.orchestrator
    best_plan = {
        "targets": [
            {
                "target": {"part_index": 0, "voice_part_id": "alto"},
                "sections": [
                    {"start_measure": 1, "end_measure": 9, "mode": "derive"},
                    {"start_measure": 10, "end_measure": 20, "mode": "derive"},
                    {"start_measure": 21, "end_measure": 30, "mode": "derive"},
                ],
            }
        ]
    }
    candidate_plan = {
        "targets": [
            {
                "target": {"part_index": 0, "voice_part_id": "alto"},
                "sections": [
                    {"start_measure": 1, "end_measure": 9, "mode": "derive"},
                    {"start_measure": 10, "end_measure": 11, "mode": "derive"},
                    {"start_measure": 12, "end_measure": 15, "mode": "derive"},
                    {"start_measure": 16, "end_measure": 20, "mode": "derive"},
                    {"start_measure": 21, "end_measure": 30, "mode": "derive"},
                ],
            }
        ]
    }
    repair_scopes = [
        {
            "part_index": 0,
            "target_voice_part_id": "alto",
            "failing_spans": [{"start": 12, "end": 15}],
            "anchor_sections": [{"start": 10, "end": 20}],
        }
    ]

    metrics = orchestrator._compute_plan_change_metrics(
        best_plan=best_plan,
        candidate_plan=candidate_plan,
        repair_scopes=repair_scopes,
    )

    assert metrics["plan_delta_size"] == 4
    assert metrics["out_of_scope_changed_section_count"] == 0


def test_candidate_ranking_penalizes_out_of_scope_rewrites_before_plan_delta(client):
    _, app = client
    orchestrator = app.state.orchestrator
    local_candidate = WorkflowCandidate(
        attempt_number=1,
        score={"title": "Derived"},
        message="Local repair",
        plan={"targets": []},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=1,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 1, 0, 0, 4),
        issues=[],
        target_results=[],
        result_payload={"status": "action_required", "action": "validation_failed_needs_review"},
        out_of_scope_changed_section_count=0,
        plan_delta_size=4,
    )
    broad_candidate = WorkflowCandidate(
        attempt_number=2,
        score={"title": "Derived"},
        message="Broad repair",
        plan={"targets": []},
        review_required=True,
        outcome_stage="postflight_reviewable",
        outcome_preference=2,
        comparable=True,
        quality_class=1,
        structurally_valid=True,
        structural_p1_measures=0,
        other_p1_measures=1,
        p2_measures=0,
        structural_issue_keys=[],
        other_p1_issue_keys=[],
        candidate_tuple=(0, 1, 0, 3, 2),
        issues=[],
        target_results=[],
        result_payload={"status": "action_required", "action": "validation_failed_needs_review"},
        out_of_scope_changed_section_count=3,
        plan_delta_size=2,
    )

    assert orchestrator._candidate_is_better(local_candidate, broad_candidate) is True
    assert orchestrator._candidate_is_better(broad_candidate, local_candidate) is False


def test_workflow_persists_preprocess_attempt_summary(client):
    _, app = client
    orchestrator = app.state.orchestrator
    session = asyncio.run(app.state.sessions.create_session("test-user"))
    asyncio.run(app.state.sessions.set_score(session.id, {"title": "Original"}))
    snapshot = {"score_summary": {"title": "Test"}}
    current_score = {"title": "Original"}

    async def fake_execute_tool_calls(*args, **kwargs):
        return ToolExecutionResult(
            score={"title": "Derived"},
            audio_response={"type": "chat_text", "message": ""},
            action_required_payload={
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Please review the attempt.",
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_name": "Coverage Needs Review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [7, 18],
                        "impacted_ranges": [{"start": 7, "end": 7}, {"start": 18, "end": 18}],
                    }
                ],
            },
            followup_prompt=json.dumps({"status": "action_required"}),
        )

    async def fake_decide_followup_with_llm(*args, **kwargs):
        return None, "LLM request failed. Please try again."

    orchestrator._execute_tool_calls = fake_execute_tool_calls
    orchestrator._decide_followup_with_llm = fake_decide_followup_with_llm
    orchestrator._decide_message_only_followup_with_llm = fake_decide_followup_with_llm

    response = asyncio.run(
        orchestrator._run_llm_tool_workflow(
            session.id,
            snapshot,
            current_score,
            [ToolCall(name="preprocess_voice_parts", arguments={})],
            initial_response_message="Starting preprocess",
            initial_include_score=False,
            initial_thought_block="",
            initial_thought_summary="",
            user_id="test-user",
            user_email="test@example.com",
        )
    )

    assert response["type"] == "chat_text"
    stored_snapshot = asyncio.run(app.state.sessions.get_snapshot(session.id, "test-user"))
    history = stored_snapshot["preprocess_attempt_history"]
    assert len(history) == 1
    assert history[0]["attempt_number"] == 1
    assert history[0]["candidate_present"] is True
    assert history[0]["structurally_valid"] is True
    assert history[0]["quality_class"] == 1
    assert history[0]["replaced_best_valid"] is True
    assert history[0]["replaced_best_invalid"] is False
    assert history[0]["issue_codes"] == ["validation_failed_needs_review"]
    artifacts = history[0]["diagnostic_artifacts"]
    assert history[0]["diagnostic_run_id"].startswith("interactive-")
    assert Path(artifacts["submitted_plan"]["local_path"]).is_file()


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_preprocess_attempt_artifacts_store_exact_plan_and_derived_musicxml(
    client_with_env, monkeypatch
):
    _, app = client_with_env
    orchestrator = app.state.orchestrator
    session = asyncio.run(app.state.sessions.create_session("test-user"))
    derived_path = app.state.sessions.session_dir(session.id) / "derived.xml"
    derived_bytes = b"<score-partwise version='3.1'/>\n"
    derived_path.write_bytes(derived_bytes)
    uploaded: dict[str, bytes] = {}

    def fake_upload_bytes(bucket_name, data, dest_path, content_type=None):
        assert bucket_name == "test-bucket"
        uploaded[dest_path] = data

    monkeypatch.setattr("src.backend.orchestrator.upload_bytes", fake_upload_bytes)
    submitted_plan = {
        "targets": [
            {
                "target": {"part_index": 0, "voice_part_id": "soprano"},
                "sections": [],
            }
        ]
    }
    execution_plan = copy.deepcopy(submitted_plan)
    diagnostics = asyncio.run(
        orchestrator._persist_preprocess_attempt_artifacts(
            session_id=session.id,
            user_id="test-user",
            run_id="preprocess-job-1",
            job_id="preprocess-job-1",
            attempt_number=1,
            planner_thinking="Select the upper chord note.",
            submitted_plan=submitted_plan,
            tool_result=ToolExecutionResult(
                score={},
                audio_response=None,
                preprocess_execution={
                    "status": "ready",
                    "execution_plan": execution_plan,
                    "modified_musicxml_path": str(derived_path),
                    "transform_id": "vp:part0:soprano:abc",
                },
            ),
        )
    )

    expected_prefix = (
        f"sessions/test-user/{session.id}/preprocess/preprocess-job-1/attempt-001"
    )
    assert diagnostics["submitted_plan"] == submitted_plan
    assert diagnostics["execution_plan"] == execution_plan
    assert diagnostics["planner_thinking"]["content"] == "Select the upper chord note."
    assert uploaded[f"{expected_prefix}/derived_score.musicxml"] == derived_bytes
    assert uploaded[f"{expected_prefix}/submitted_plan.json"] == (
        json.dumps(submitted_plan, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    manifest_path = diagnostics["artifacts"]["attempt_manifest"]["local_path"]
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    assert manifest["result"]["status"] == "ready"
    assert manifest["artifacts"]["derived_musicxml"]["sha256"] == diagnostics[
        "artifacts"
    ]["derived_musicxml"]["sha256"]


def test_job_input_snapshot_prefers_active_derived_musicxml_over_uploaded_storage(tmp_path):
    original_path = tmp_path / "score.xml"
    uploaded_path = tmp_path / "score.mxl"
    derived_path = tmp_path / "score-solfege.xml"
    original_path.write_text("<score-partwise/>", encoding="utf-8")
    uploaded_path.write_text("original mxl", encoding="utf-8")
    derived_path.write_text(
        "<score-partwise><lyric name='SightSinger Solfege'/></score-partwise>",
        encoding="utf-8",
    )

    input_path, storage_input_path = _resolve_job_input_snapshot_paths(
        {"source_musicxml_path": str(derived_path)},
        {
            "musicxml_path": str(derived_path),
            "uploaded_musicxml_path": str(uploaded_path),
            "musicxml_storage_path": "sessions/test-user/session-1/input.mxl",
        },
        tmp_path,
    )

    assert input_path == str(derived_path)
    assert storage_input_path is None


def test_job_input_snapshot_allows_storage_fallback_for_original_mxl_upload(tmp_path):
    canonical_path = tmp_path / "score.xml"
    uploaded_path = tmp_path / "score.mxl"
    canonical_path.write_text("<score-partwise/>", encoding="utf-8")
    uploaded_path.write_text("original mxl", encoding="utf-8")

    input_path, storage_input_path = _resolve_job_input_snapshot_paths(
        {"source_musicxml_path": str(canonical_path)},
        {
            "musicxml_path": str(canonical_path),
            "uploaded_musicxml_path": str(uploaded_path),
            "musicxml_storage_path": "sessions/test-user/session-1/input.mxl",
        },
        tmp_path,
    )

    assert input_path == str(canonical_path)
    assert storage_input_path == "sessions/test-user/session-1/input.mxl"


def test_ensure_job_input_storage_uploads_existing_active_file_before_storage_fallback(
    tmp_path, monkeypatch
):
    active_path = tmp_path / "score-solfege.xml"
    active_path.write_text(
        "<score-partwise><lyric name='SightSinger Solfege'/></score-partwise>",
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    def fake_upload_file(bucket_name, source_path, dest_path, content_type=None):
        calls.append(("upload", str(source_path)))

    def fake_copy_blob(bucket_name, source_path, dest_path):
        calls.append(("copy", source_path))

    monkeypatch.setattr("src.backend.orchestrator.upload_file", fake_upload_file)
    monkeypatch.setattr("src.backend.orchestrator.copy_blob", fake_copy_blob)

    _ensure_job_input_storage(
        "test-bucket",
        str(active_path),
        "sessions/test-user/session-1/input.mxl",
        "sessions/test-user/session-1/jobs/job-1/input.xml",
        tmp_path,
    )

    assert calls == [("upload", str(active_path.resolve()))]


def test_ensure_job_input_storage_uses_safe_storage_fallback_when_local_missing(
    tmp_path, monkeypatch
):
    calls: list[tuple[str, str]] = []

    def fake_upload_file(bucket_name, source_path, dest_path, content_type=None):
        calls.append(("upload", str(source_path)))

    def fake_copy_blob(bucket_name, source_path, dest_path):
        calls.append(("copy", source_path))

    monkeypatch.setattr("src.backend.orchestrator.upload_file", fake_upload_file)
    monkeypatch.setattr("src.backend.orchestrator.copy_blob", fake_copy_blob)

    _ensure_job_input_storage(
        "test-bucket",
        str(tmp_path / "missing-score.xml"),
        "sessions/test-user/session-1/input.mxl",
        "sessions/test-user/session-1/jobs/job-1/input.mxl",
        tmp_path,
    )

    assert calls == [("copy", "sessions/test-user/session-1/input.mxl")]


def test_orchestrator_selection_matches_current_uses_selected_verse(client):
    test_client, app = client
    orchestrator = app.state.orchestrator
    score = {
        "parts": [{"part_id": "P1"}],
        "selected_verse_number": "1",
    }
    assert orchestrator._selection_matches_current(score, None, None, "1") is True
    assert orchestrator._selection_matches_current(score, None, None, "2") is False


def test_orchestrator_builds_verse_change_action_required(client):
    test_client, app = client
    orchestrator = app.state.orchestrator
    action = orchestrator._build_verse_change_requires_repreprocess_action(
        score={},
        requested_verse_number="2",
        selected_verse_number="1",
        part_index=0,
        reparse_applied=True,
        reparsed_selected_verse_number="2",
    )
    assert action.get("status") == "action_required"
    assert action.get("action") == "preprocessing_required"
    assert action.get("reason") == "verse_change_requires_repreprocess"
    diagnostics = action.get("diagnostics") or {}
    assert diagnostics.get("requested_verse_number") == "2"
    assert diagnostics.get("selected_verse_number") == "1"
    assert diagnostics.get("reparse_applied") is True
    assert diagnostics.get("reparsed_selected_verse_number") == "2"


def test_upload_parses_zipped_musicxml(client):
    test_client, app = client
    def call_tool(name, arguments):
        if name == "parse_score":
            file_path = resolve_project_path(arguments["file_path"])
            return parse_score(
                file_path,
                part_id=arguments.get("part_id"),
                part_index=arguments.get("part_index"),
                expand_repeats=arguments.get("expand_repeats", False),
            )
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    session_id = _create_session(test_client)
    files = {
        "file": (
            "amazing-grace-satb-zipped.mxl",
            _build_mxl_archive(score_xml=ZIPPED_SCORE_XML),
            "application/vnd.recordare.musicxml",
        )
    }
    response = test_client.post(f"/sessions/{session_id}/upload", files=files)
    assert response.status_code == 200
    payload = response.json()
    assert payload["parsed"] is True
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert payload["current_score"] == {"version": snapshot["current_score"]["version"]}
    current_score = snapshot["current_score"]["score"]
    assert current_score["parts"]
    session_dir = app.state.settings.sessions_dir / session_id / "scores" / payload["score_id"] / "upload"
    assert (session_dir / "score.mxl").exists()
    canonical_path = session_dir / "score.xml"
    assert canonical_path.exists()
    assert current_score["source_musicxml_path"] == str(canonical_path)
    assert current_score["expanded_score"]["source_musicxml_path"] == str(canonical_path)


def test_chat_text_response_with_llm(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    llm_client = StaticLlmClient(
        response_text='{"tool_calls": [], "final_message": "All set.", "include_score": false}'
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "hello"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_text"
    assert payload["message"] == "All set."


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_audio_response_with_llm_and_get_audio(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "render audio"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    assert payload["message"] == "Rendered."
    assert payload["progress_url"].startswith(f"/sessions/{session_id}/progress")
    assert "current_score" in payload

    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "done"
    audio_url = progress_payload["audio_url"]
    assert audio_url.startswith(f"/sessions/{session_id}/audio")
    query = parse_qs(urlsplit(audio_url).query)
    assert "playback_token" in query
    assert query["playback_token"][0]

    audio_response = test_client.get(audio_url)
    assert audio_response.status_code == 200
    assert audio_response.content.startswith(b"RIFF")


def test_synthesis_chat_streams_accepted_progress_and_terminal_result(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-job"
    reads = 0

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(0))
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    def fake_get_job_by_id(*, job_id, user_id, session_id):
        nonlocal reads
        reads += 1
        if reads == 1:
            return job_id, {
                "userId": user_id,
                "sessionId": session_id,
                "status": "running",
                "step": "render",
                "message": "Rendering.",
                "progress": 0.5,
            }
        return job_id, {
            "userId": user_id,
            "sessionId": session_id,
            "status": "completed",
            "step": "done",
            "message": "Your take is ready.",
            "progress": 1.0,
            "audioUrl": f"/sessions/{session_id}/audio?file=stream-job.mp3",
            "outputPath": f"sessions/test-user/{session_id}/jobs/{job_id}/output.mp3",
        }

    app.state.orchestrator.handle_chat = fake_handle_chat
    app.state.job_store.get_job_by_id = fake_get_job_by_id
    monkeypatch.setattr("src.backend.main._SYNTHESIS_STREAM_POLL_SECONDS", 0)

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers={"Accept": "text/event-stream"},
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse_events(response)
    assert events[0][0] == "accepted"
    assert events[0][1]["type"] == "chat_progress"
    assert events[0][1]["job_id"]
    assert any(name == "progress" for name, _ in events)
    terminal_name, terminal_payload = events[-1]
    assert terminal_name == "completed"
    assert terminal_payload["status"] == "done"
    assert terminal_payload["job_id"] == events[0][1]["job_id"]
    assert terminal_payload["audio_url"].startswith(f"/sessions/{session_id}/audio")
    assert "playback_token=" in terminal_payload["audio_url"]


def test_synthesis_chat_stream_sends_browser_valid_json_and_no_parsed_score(client):
    """The accepted event must be readable, or the UI never learns its job.

    Voice-part analysis marks a voice with no pitched notes as -inf. JSON
    responses encode that as null, but the stream wrote -Infinity, which
    JSON.parse rejects; the job then ran and charged with nothing delivered.
    The parsed score is not sent at all: the UI renders the MusicXML.
    """
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-non-finite-job"

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(0))
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
                "current_score": {
                    "score": {"voice_part_signals": {"avg_pitch_midi": float("-inf")}},
                    "version": 4,
                },
                "score_summary": {"duration_seconds": float("nan"), "parts": []},
            },
            task,
        )

    def fake_get_job_by_id(*, job_id, user_id, session_id):
        return job_id, {
            "userId": user_id,
            "sessionId": session_id,
            "status": "completed",
            "step": "done",
            "message": "Your take is ready.",
            "progress": 1.0,
            "actualDurationSeconds": float("inf"),
        }

    app.state.orchestrator.handle_chat = fake_handle_chat
    app.state.job_store.get_job_by_id = fake_get_job_by_id

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers={"Accept": "text/event-stream"},
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    events = _parse_sse_events(response)
    accepted_name, accepted = events[0]
    assert accepted_name == "accepted"
    assert accepted["current_score"] == {"version": 4}
    assert accepted["score_summary"]["duration_seconds"] is None
    terminal_name, terminal = events[-1]
    assert terminal_name == "completed"
    assert terminal["actual_duration_seconds"] is None


def test_synthesis_chat_stream_closes_when_task_finishes_without_terminal_state(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-unconfirmed-job"
    reads = 0

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(0))
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    def fake_get_job_by_id(*, job_id, user_id, session_id):
        nonlocal reads
        reads += 1
        return job_id, {
            "userId": user_id,
            "sessionId": session_id,
            "status": "running",
            "step": "render",
            "message": "Rendering.",
            "progress": 0.5,
        }

    app.state.orchestrator.handle_chat = fake_handle_chat
    app.state.job_store.get_job_by_id = fake_get_job_by_id
    monkeypatch.setattr("src.backend.main._SYNTHESIS_STREAM_POLL_SECONDS", 0)

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers={"Accept": "text/event-stream"},
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    events = _parse_sse_events(response)
    assert [name for name, _ in events] == ["accepted", "progress", "stream-error"]
    stream_error = events[-1][1]
    assert stream_error["status"] == "running"
    assert stream_error["job_id"] == job_id
    assert stream_error["message"] == (
        "We couldn’t confirm the final job status. Checking for updates…"
    )
    assert reads >= 2


def test_synthesis_chat_stream_retries_transient_progress_read_failure(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-transient-read-job"
    reads = 0
    loop = None
    allow_task_finish = None

    async def fake_handle_chat(*_args, **_kwargs):
        nonlocal loop, allow_task_finish
        loop = asyncio.get_running_loop()
        allow_task_finish = asyncio.Event()
        task = asyncio.create_task(allow_task_finish.wait())
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    def fake_get_job_by_id(*, job_id, user_id, session_id):
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("temporary Firestore outage")
        assert loop is not None and allow_task_finish is not None
        loop.call_soon_threadsafe(allow_task_finish.set)
        return job_id, {
            "userId": user_id,
            "sessionId": session_id,
            "status": "completed",
            "step": "done",
            "message": "Your take is ready.",
            "progress": 1.0,
        }

    app.state.orchestrator.handle_chat = fake_handle_chat
    app.state.job_store.get_job_by_id = fake_get_job_by_id
    monkeypatch.setattr("src.backend.main._SYNTHESIS_STREAM_POLL_SECONDS", 0)
    monkeypatch.setattr("src.backend.main._SYNTHESIS_STREAM_HEARTBEAT_SECONDS", 0)

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers={"Accept": "text/event-stream"},
        json={"message": "render audio"},
    )

    events = _parse_sse_events(response)
    assert [name for name, _ in events] == ["accepted", "heartbeat", "completed"]
    assert events[-1][1]["status"] == "done"
    assert reads == 2


def test_synthesis_chat_stream_reports_persistent_read_failure_after_task_exit(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-persistent-read-job"
    reads = 0

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(0))
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    def fake_get_job_by_id(**_kwargs):
        nonlocal reads
        reads += 1
        raise RuntimeError("persistent Firestore outage")

    app.state.orchestrator.handle_chat = fake_handle_chat
    app.state.job_store.get_job_by_id = fake_get_job_by_id
    monkeypatch.setattr("src.backend.main._SYNTHESIS_STREAM_POLL_SECONDS", 0)

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        headers={"Accept": "text/event-stream"},
        json={"message": "render audio"},
    )

    events = _parse_sse_events(response)
    assert events[0][0] == "accepted"
    assert events[-1][0] == "stream-error"
    assert events[-1][1]["job_id"] == job_id
    assert events[-1][1]["status"] == "running"
    assert reads >= 2


def test_synthesis_chat_stream_closes_when_backend_starts_draining(client):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "stream-draining-job"
    original_coordinator = app.state.shutdown_coordinator
    app.state.shutdown_coordinator = SimpleNamespace(started=True)

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.Event().wait())
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    app.state.orchestrator.handle_chat = fake_handle_chat
    try:
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            headers={"Accept": "text/event-stream"},
            json={"message": "render audio"},
        )
    finally:
        app.state.shutdown_coordinator = original_coordinator

    assert [name for name, _ in _parse_sse_events(response)] == ["accepted"]


def test_synthesis_chat_keeps_json_response_for_non_streaming_clients(client):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "json-job"

    async def fake_handle_chat(*_args, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(0))
        return SynthesisChatResponse(
            {
                "type": "chat_progress",
                "message": "Preparing the take.",
                "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
                "job_id": job_id,
            },
            task,
        )

    app.state.orchestrator.handle_chat = fake_handle_chat

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "type": "chat_progress",
        "message": "Preparing the take.",
        "progress_url": f"/sessions/{session_id}/progress?job_id={job_id}",
        "job_id": job_id,
    }


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_selected_voicebank_overrides_llm_voicebank(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    synth_calls = []

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {"id": "VoiceA", "name": "Voice A", "path": "assets/voicebanks/VoiceA"},
                {"id": "VoiceB", "name": "Voice B", "path": "assets/voicebanks/VoiceB"},
            ]
        if name == "get_voicebank_info":
            voicebank = arguments.get("voicebank")
            return {
                "name": f"{voicebank} Display",
                "languages": [],
                "has_duration_model": False,
                "has_pitch_model": False,
                "has_variance_model": False,
                "speakers": [],
                "voice_colors": [{"name": "01: Default", "suffix": "default"}],
                "default_voice_color": "01: Default",
                "sample_rate": 44100,
                "hop_size": 512,
                "use_lang_id": False,
            }
        if name == "synthesize":
            synth_calls.append(dict(arguments))
            return {"waveform": [0.0, 0.1, 0.0], "sample_rate": 44100}
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"VoiceA","voice_color":"wrong"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "render audio", "selected_voicebank_id": "VoiceB"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    _wait_for_progress(test_client, payload["progress_url"])
    assert synth_calls
    assert synth_calls[-1]["voicebank"] == "VoiceB"
    assert "voice_color" not in synth_calls[-1]
    latest_job = app.state.job_store.get_latest_job_by_session(
        user_id="test-user",
        session_id=session_id,
    )
    assert latest_job is not None
    _, job_data = latest_job
    assert job_data["voicebankId"] == "VoiceB"
    assert job_data["voicebankName"] == "VoiceB Display"
    assert job_data["voicebankStyle"] == "01: Default"
    assert job_data["actualDurationSeconds"] == 0.01
    assert job_data["consumedCredits"] == 1


def test_confirmed_voicebank_override_beats_ui_selection_for_one_take(client):
    _test_client, app = client
    orchestrator = app.state.orchestrator
    orchestrator._cached_voicebank_ids = ["VoiceA", "VoiceB"]

    confirmed = asyncio.run(
        orchestrator._apply_forced_voicebank(
            {"voicebank": "VoiceA", "confirmed_voicebank_override": True},
            "VoiceB",
        )
    )
    assert confirmed["voicebank"] == "VoiceA"
    assert confirmed["_skip_default_voice_id"] is True
    assert "confirmed_voicebank_override" not in confirmed

    ui_selected = asyncio.run(
        orchestrator._apply_forced_voicebank({"voicebank": "VoiceA"}, "VoiceB")
    )
    assert ui_selected["voicebank"] == "VoiceB"

    with pytest.raises(ValueError, match="available voicebank"):
        asyncio.run(
            orchestrator._apply_forced_voicebank(
                {"voicebank": "Unknown", "confirmed_voicebank_override": True},
                "VoiceB",
            )
        )


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_selected_language_overrides_llm_and_reaches_synthesis(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    synth_calls = []

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {"id": "VoiceA", "name": "Voice A", "path": "assets/voicebanks/VoiceA"},
                {"id": "VoiceB", "name": "Voice B", "path": "assets/voicebanks/VoiceB"},
            ]
        if name == "get_voicebank_info":
            voicebank = arguments.get("voicebank")
            return {
                "name": f"{voicebank} Display",
                "languages": ["en", "es"] if voicebank == "VoiceB" else ["en"],
                "has_duration_model": False,
                "has_pitch_model": False,
                "has_variance_model": False,
                "speakers": [],
                "voice_colors": [{"name": "01: Default", "suffix": "default"}],
                "default_voice_color": "01: Default",
                "sample_rate": 44100,
                "hop_size": 512,
                "use_lang_id": False,
            }
        if name == "synthesize":
            synth_calls.append(dict(arguments))
            return {"waveform": [0.0, 0.1, 0.0], "sample_rate": 44100}
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":'
            '{"voicebank":"VoiceA","language":"en"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={
            "message": "render audio",
            "selected_voicebank_id": "VoiceB",
            "selected_language": "es",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    _wait_for_progress(test_client, payload["progress_url"])
    assert synth_calls[-1]["voicebank"] == "VoiceB"
    assert synth_calls[-1]["language"] == "es"


def test_synthesis_job_metadata_includes_resolved_language(client, monkeypatch):
    _test_client, app = client

    async def fake_voicebank_details():
        return [
            {
                "id": "VoiceB",
                "name": "Voice B Display",
                "voice_colors": [{"name": "01: Default"}],
                "default_voice_color": "01: Default",
            }
        ]

    monkeypatch.setattr(
        app.state.orchestrator,
        "_get_voicebank_details",
        fake_voicebank_details,
    )

    metadata = asyncio.run(
        app.state.orchestrator._build_synthesis_voicebank_metadata(
            {"voicebank": "VoiceB", "voice_color": "01: Default", "language": "es"}
        )
    )

    assert metadata == {
        "voicebankId": "VoiceB",
        "voicebankName": "Voice B Display",
        "voicebankStyle": "01: Default",
        "synthesisLanguage": "es",
    }


def test_voicebank_details_forward_language_details_to_llm_context(client):
    _test_client, app = client

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [{"id": "LIEE", "name": "LIEE", "path": "assets/voicebanks/LIEE"}]
        if name == "get_voicebank_info":
            assert arguments == {"voicebank": "LIEE"}
            return {
                "name": "LIEE",
                "languages": ["zh", "zh-yue"],
                "language_details": {
                    "zh": {"label": "Mandarin Chinese", "romanization": "Pinyin"},
                    "zh-yue": {"label": "Cantonese Chinese", "romanization": "Jyutping"},
                },
                "voice_colors": [],
                "use_lang_id": False,
                "supported_range": "D2 - D6",
                "optimal_range": "C3 - G5 (alto)",
                "supported_voice_types": ["soprano", "alto", "tenor", "bass"],
                "supported_gender_presentations": ["female", "male", "genderless"],
                "selection_priority": 1,
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    app.state.orchestrator._cached_voicebank_details = None

    details = asyncio.run(app.state.orchestrator._get_voicebank_details())

    assert details == [
        {
            "id": "LIEE",
            "name": "LIEE",
            "profile_gender": None,
            "supported_range": "D2 - D6",
            "optimal_range": "C3 - G5 (alto)",
            "supported_voice_types": ["soprano", "alto", "tenor", "bass"],
            "supported_gender_presentations": ["female", "male", "genderless"],
            "selection_priority": 1,
            "languages": ["zh", "zh-yue"],
            "language_details": {
                "zh": {"label": "Mandarin Chinese", "romanization": "Pinyin"},
                "zh-yue": {"label": "Cantonese Chinese", "romanization": "Jyutping"},
            },
            "use_lang_id": False,
            "voice_colors": [],
            "default_voice_color": None,
            "synthesis_control_defaults": None,
        }
    ]


def test_chat_rejects_selected_language_unsupported_by_voicebank(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    synth_calls = []

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [{"id": "EnglishBank", "name": "English Bank", "path": "assets/voicebanks/EnglishBank"}]
        if name == "get_voicebank_info":
            return {
                "name": "English Bank",
                "languages": ["en"],
                "has_duration_model": False,
                "has_pitch_model": False,
                "has_variance_model": False,
                "speakers": [],
                "voice_colors": [],
                "sample_rate": 44100,
                "hop_size": 512,
                "use_lang_id": False,
            }
        if name == "synthesize":
            synth_calls.append(dict(arguments))
        return _make_router_call_tool()(name, arguments)

    async def finish_followup(*_args, **_kwargs):
        return LlmResponse(tool_calls=[], final_message="Choose a supported language.", include_score=False), None

    app.state.router.call_tool = call_tool
    app.state.orchestrator._decide_followup_with_llm = finish_followup
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":'
            '{"voicebank":"EnglishBank","language":"es"}}],'
            '"final_message":"Rendered.","include_score":false}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={
            "message": "render audio",
            "selected_voicebank_id": "EnglishBank",
            "selected_language": "es",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_text"
    assert payload["action_required"]["code"] == "unsupported_synthesis_language"
    assert payload["action_required"]["diagnostics"]["selected_language"] == "es"
    assert not synth_calls


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_recommended_voicebank_keeps_llm_choice(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    synth_calls = []

    def call_tool(name, arguments):
        if name == "synthesize":
            synth_calls.append(dict(arguments))
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    _wait_for_progress(test_client, payload["progress_url"])
    assert synth_calls
    assert synth_calls[-1]["voicebank"] == "Dummy"


@pytest.mark.parametrize(
    ("colors", "default", "request_args", "expected", "warning"),
    [
        ([], None, {}, {}, None),
        ([], None, {"voice_color": "X"}, {}, "reason=no_voice_colors"),
        (["01", "03", "07"], "03", {}, {"voice_color": "03"}, None),
        (["01", "03", "07"], "03", {"voice_color": ""}, {"voice_color": "03"}, None),
        (["01", "03", "07"], "03", {"voice_color": None}, {"voice_color": "03"}, None),
        (["01", "03", "07"], "03", {"voice_color": "03"}, {"voice_color": "03"}, None),
        (["01", "03", "07"], "03", {"voice_color": "01"}, {"voice_color": "01"}, None),
        (
            ["01", "03", "07"],
            "03",
            {"voice_color": "bad"},
            {"voice_color": "03"},
            "reason=invalid_voice_color replaced_with=03",
        ),
        (["01", "03"], None, {}, {}, None),
        (["01", "03"], "missing", {}, {}, None),
        (["01", "03"], None, {"voice_color": "bad"}, {}, "reason=invalid_voice_color"),
        (["01", "03"], "missing", {"voice_color": "bad"}, {}, "reason=invalid_voice_color"),
    ],
)
def test_normalize_synthesize_voice_color(
    client, monkeypatch, caplog, colors, default, request_args, expected, warning
):
    _, app = client
    orchestrator = app.state.orchestrator
    details = {
        "id": "TestBank",
        "voice_colors": [{"name": color} for color in colors],
        "default_voice_color": default,
    }
    monkeypatch.setattr(orchestrator, "_get_voicebank_details", AsyncMock(return_value=[details]))

    with caplog.at_level(logging.WARNING):
        normalized = asyncio.run(
            orchestrator._normalize_synthesize_voice_color({"voicebank": "TestBank", **request_args})
        )

    assert normalized == {"voicebank": "TestBank", **expected}
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("synthesize_voice_color_dropped ")
    ]
    expected_warnings = (
        [f"synthesize_voice_color_dropped voicebank=TestBank requested={request_args['voice_color']} {warning}"]
        if warning
        else []
    )
    assert warnings == expected_warnings


def test_default_voice_color_binds_same_quote(client, monkeypatch):
    from src.backend.credits import canonical_render_choices_hash

    _, app = client
    orchestrator = app.state.orchestrator
    details = {
        "id": "TestBank",
        "voice_colors": [{"name": "01: Default"}, {"name": "03: Solid"}],
        "default_voice_color": "03: Solid",
    }
    monkeypatch.setattr(orchestrator, "_get_voicebank_details", AsyncMock(return_value=[details]))
    quote_args = asyncio.run(
        orchestrator._normalize_synthesize_voice_color({"voicebank": "TestBank"})
    )
    synthesis_args = asyncio.run(
        orchestrator._normalize_synthesize_voice_color(
            {"voicebank": "TestBank", "voice_color": "03: Solid"}
        )
    )

    quote_choices = orchestrator._synthesis_render_choices(quote_args, expand_repeats=False)
    synthesis_choices = orchestrator._synthesis_render_choices(synthesis_args, expand_repeats=False)
    assert canonical_render_choices_hash(quote_choices) == canonical_render_choices_hash(synthesis_choices)


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_drops_voice_color_when_voicebank_has_no_colors(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    synth_calls = []

    def call_tool(name, arguments):
        if name == "list_voicebanks":
            return [
                {
                    "id": "NoColorVoice",
                    "name": "No Color Voice",
                    "path": "assets/voicebanks/NoColorVoice",
                }
            ]
        if name == "get_voicebank_info":
            return {
                "name": "No Color Voice",
                "languages": [],
                "has_duration_model": False,
                "has_pitch_model": False,
                "has_variance_model": False,
                "speakers": [],
                "voice_colors": [],
                "default_voice_color": None,
                "sample_rate": 44100,
                "hop_size": 512,
                "use_lang_id": False,
                "profile_gender": "female",
            }
        if name == "synthesize":
            synth_calls.append(dict(arguments))
            return {"waveform": [0.0, 0.1, 0.0], "sample_rate": 44100}
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{'
            '"voicebank":"NoColorVoice",'
            '"voice_color":"NoColorVoice"'
            '}}],"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "render audio"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    _wait_for_progress(test_client, payload["progress_url"])
    assert synth_calls
    assert synth_calls[-1]["voicebank"] == "NoColorVoice"
    assert "voice_color" not in synth_calls[-1]
    latest_job = app.state.job_store.get_latest_job_by_session(
        user_id="test-user",
        session_id=session_id,
    )
    assert latest_job is not None
    _, job_data = latest_job
    assert job_data["voicebankId"] == "NoColorVoice"
    assert "voicebankStyle" not in job_data


def test_app_check_rejects_query_param_only(monkeypatch):
    calls = {"count": 0}
    app, data_dir = _prepare_app(
        monkeypatch,
        overrides={"BACKEND_REQUIRE_APP_CHECK": "true"},
    )
    monkeypatch.setattr("src.backend.main.initialize_firebase_app", lambda: None)

    def _verify_token(token):
        calls["count"] += 1
        return True

    monkeypatch.setattr("src.backend.main.app_check.verify_token", _verify_token)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    fake_request = type(
        "FakeRequest",
        (),
        {
            "app": app,
            "headers": {},
            "query_params": {"app_check": "query-only-token"},
        },
    )()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_require_app_check(fake_request))
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Missing App Check token."
    assert calls["count"] == 0
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_app_check_missing_token_returns_401_response(monkeypatch):
    app, data_dir = _prepare_app(
        monkeypatch,
        overrides={"BACKEND_REQUIRE_APP_CHECK": "true"},
    )
    monkeypatch.setattr("src.backend.main.initialize_firebase_app", lambda: None)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Missing App Check token."}
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_turnstile_verify_bypasses_app_check_for_pre_auth_signup(monkeypatch):
    app, data_dir = _prepare_app(
        monkeypatch,
        overrides={"BACKEND_REQUIRE_APP_CHECK": "true"},
    )

    async def _verify_turnstile_token(settings, *, token, remote_ip=None):
        assert token == "turnstile-token"
        return type("Result", (), {"success": True, "error_codes": []})()

    monkeypatch.setattr("src.backend.main.verify_turnstile_token", _verify_turnstile_token)
    monkeypatch.setattr(
        "src.backend.main.initialize_firebase_app",
        lambda: pytest.fail("Turnstile verification must not require App Check."),
    )

    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(
            "/auth/turnstile/verify",
            json={"token": "turnstile-token"},
        )

    assert response.status_code == 200
    assert response.json() == {"success": True}
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_app_check_invalid_token_returns_401_response(monkeypatch):
    app, data_dir = _prepare_app(
        monkeypatch,
        overrides={"BACKEND_REQUIRE_APP_CHECK": "true"},
    )
    monkeypatch.setattr("src.backend.main.initialize_firebase_app", lambda: None)

    def _verify_token(token):
        raise ValueError("bad token")

    monkeypatch.setattr("src.backend.main.app_check.verify_token", _verify_token)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/", headers={"X-Firebase-AppCheck": "invalid-token"})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid App Check token."}
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_audio_playback_bypasses_app_check_when_signed(monkeypatch):
    app, data_dir = _prepare_app(
        monkeypatch,
        overrides={"BACKEND_REQUIRE_APP_CHECK": "true"},
    )
    monkeypatch.setattr("src.backend.main.initialize_firebase_app", lambda: None)
    monkeypatch.setattr("src.backend.main.app_check.verify_token", lambda token: True)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        test_client.headers.update({"X-Firebase-AppCheck": "header-token"})
        session_id = _create_session(test_client)
        _upload_score(test_client, session_id)
        llm_client = StaticLlmClient(
            response_text=(
                '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
                '"final_message":"Rendered.","include_score":true}'
            )
        )
        app.state.llm_client = llm_client
        app.state.orchestrator._llm_client = llm_client
        response = test_client.post(
            f"/sessions/{session_id}/chat", json={"message": "render audio"}
        )
        assert response.status_code == 200
        progress_payload = _wait_for_progress(test_client, response.json()["progress_url"])
        audio_url = progress_payload["audio_url"]
        audio_response = test_client.get(audio_url, headers={})
        assert audio_response.status_code == 200
        assert audio_response.content.startswith(b"RIFF")
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_audio_playback_token_rejects_tampering(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "render audio"}
    )
    assert response.status_code == 200
    progress_payload = _wait_for_progress(test_client, response.json()["progress_url"])
    audio_url = progress_payload["audio_url"]
    parts = urlsplit(audio_url)
    query = parse_qs(parts.query)
    query["playback_token"] = ["tampered"]
    tampered_query = "&".join(
        f"{key}={value}"
        for key, values in query.items()
        for value in values
    )
    tampered_url = parts._replace(query=tampered_query).geturl()

    audio_response = test_client.get(tampered_url)
    assert audio_response.status_code == 401


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_storage_backed_audio_uses_signed_resource_identity(client_with_env):
    """A playback link keeps serving the take it was signed for after a newer render."""
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    signed_path = f"sessions/test-user/{session_id}/jobs/job-1/audio-job-1.mp3"
    audio_url = _signed_audio_url(app, session_id, "audio-job-1.mp3", signed_path)

    original_audio = test_client.get(audio_url)
    assert original_audio.status_code == 200
    assert original_audio.content == f"storage:{signed_path}".encode("utf-8")

    # A newer render becomes the session's current audio.
    newer_file = app.state.sessions.session_dir(session_id) / "audio-job-2.mp3"
    newer_file.write_bytes(b"newer")
    asyncio.run(
        app.state.sessions.set_audio(
            session_id,
            newer_file,
            1.0,
            storage_path=f"sessions/test-user/{session_id}/jobs/job-2/audio-job-2.mp3",
        )
    )

    replay_audio = test_client.get(audio_url)
    assert replay_audio.status_code == 200
    assert replay_audio.content == original_audio.content


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("resource_template", "allowed"),
    [
        ("sessions/test-user/{sid}/jobs/job-1/audio.mp3", True),
        ("sessions/other-user/{sid}/jobs/job-1/audio.mp3", False),
        ("sessions/test-user/other-session/jobs/job-1/audio.mp3", False),
        ("sessions/test-user/{sid}/scores/score-1/upload/original.xml", False),
        ("sessions/test-user/{sid}/jobs/job-1/../../../../other-user/x.mp3", False),
        ("jobs/test-user/job-1/audio.mp3", False),
    ],
)
def test_storage_backed_audio_serves_only_own_session_job_files(
    client_with_env, resource_template, allowed
):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    resource_path = resource_template.format(sid=session_id)
    token = issue_playback_token(
        _load_playback_token_secret(app.state.settings),
        user_id="test-user",
        session_id=session_id,
        file_name="audio.mp3",
        ttl_seconds=300,
        resource_path=resource_path,
    )

    response = test_client.get(
        f"/sessions/{session_id}/audio",
        params={"file": "audio.mp3", "playback_token": token},
    )

    if allowed:
        assert response.status_code == 200
        assert response.content == f"storage:{resource_path}".encode("utf-8")
    else:
        assert response.status_code == 403
        assert response.json()["detail"] == "Playback token does not allow this audio resource."


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_storage_backed_audio_supports_byte_ranges(client_with_env):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    llm_client = StaticLlmClient(
        response_text=(
            '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
            '"final_message":"Rendered.","include_score":true}'
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "render audio"}
    )
    assert response.status_code == 200
    progress_payload = _wait_for_progress(test_client, response.json()["progress_url"])
    audio_url = progress_payload["audio_url"]

    range_response = test_client.get(audio_url, headers={"Range": "bytes=0-6"})
    assert range_response.status_code == 206
    assert range_response.headers["accept-ranges"] == "bytes"
    assert range_response.headers["content-range"].startswith("bytes 0-6/")
    assert range_response.content == b"storage"


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_storage_backed_audio_download_returns_attachment(client_with_env):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    audio_url = _signed_audio_url(
        app,
        session_id,
        "audio-job-1.mp3",
        f"sessions/test-user/{session_id}/jobs/job-1/audio-job-1.mp3",
    )
    parts = urlsplit(audio_url)
    query = parse_qs(parts.query)
    query["download"] = ["1"]
    download_url = parts._replace(
        query="&".join(f"{key}={value}" for key, values in query.items() for value in values)
    ).geturl()

    download_response = test_client.get(download_url)
    assert download_response.status_code == 200
    disposition = download_response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="audio-')
    assert disposition.endswith('.mp3"')


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_storage_backed_session_scores_rehydrate_from_object_storage(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    stored_blobs: dict[str, bytes] = {}

    def _fake_upload_bytes(bucket_name, data, dest_path, content_type=None):
        stored_blobs[dest_path] = data

    def _fake_download_bytes(bucket_name, object_path):
        return stored_blobs[object_path]

    monkeypatch.setattr("src.backend.session.upload_bytes", _fake_upload_bytes)
    monkeypatch.setattr("src.backend.session.download_bytes", _fake_download_bytes)

    session_id = _create_session(test_client)
    response = _upload_score(test_client, session_id)
    assert response.status_code == 200

    state = app.state.sessions._sessions[session_id]
    assert state.original_score_path == f"sessions/test-user/{session_id}/scores/original.json"
    assert state.current_score_path == f"sessions/test-user/{session_id}/scores/current.v1.json"
    assert state.original_score_path in stored_blobs
    assert state.current_score_path in stored_blobs

    state.original_score = None
    state.current_score = None

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert snapshot["original_score"]["source_musicxml_path"].endswith("score.xml")
    assert snapshot["current_score"]["version"] == 1
    assert snapshot["current_score"]["score"]["source_musicxml_path"].endswith("score.xml")


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
@pytest.mark.parametrize("filename", ["score.xml", "score.musicxml", "score.mxl"])
def test_active_uploaded_musicxml_rehydrates_for_score_requests(
    client_with_env, monkeypatch, filename
):
    test_client, app = client_with_env
    stored_blobs: dict[str, bytes] = {}

    def _upload_file(bucket_name, source_path, dest_path, content_type=None):
        stored_blobs[dest_path] = Path(source_path).read_bytes()

    monkeypatch.setattr("src.backend.main.upload_file", _upload_file)
    monkeypatch.setattr(
        "src.backend.session.download_bytes", lambda bucket, path: stored_blobs[path]
    )

    session_id = _create_session(test_client)
    upload = _upload_score(test_client, session_id, filename=filename)
    assert upload.status_code == 200

    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    active_storage_path = snapshot["files"]["active_musicxml_storage_path"]
    local_path = app.state.settings.project_root / snapshot["files"]["musicxml_path"]
    assert active_storage_path in stored_blobs
    expected_content = stored_blobs[active_storage_path]
    local_path.unlink()

    response = test_client.get(f"/sessions/{session_id}/score")

    assert response.status_code == 200
    assert response.content == expected_content
    restored_snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    restored_path = (
        app.state.settings.project_root / restored_snapshot["files"]["musicxml_path"]
    )
    assert restored_path.read_bytes() == expected_content


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_reparse_restores_the_active_musicxml_before_calling_the_parser(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    stored_blobs: dict[str, bytes] = {}

    def _upload_file(bucket_name, source_path, dest_path, content_type=None):
        stored_blobs[dest_path] = Path(source_path).read_bytes()

    parser_paths: list[Path] = []

    def _call_tool(name, arguments):
        assert name == "parse_score"
        parser_path = PROJECT_ROOT / arguments["file_path"]
        parser_paths.append(parser_path)
        assert parser_path.is_file()
        return parse_score(parser_path)

    monkeypatch.setattr("src.backend.main.upload_file", _upload_file)
    monkeypatch.setattr(
        "src.backend.session.download_bytes", lambda bucket, path: stored_blobs[path]
    )
    app.state.router.call_tool = _call_tool

    session_id = _create_session(test_client)
    upload = _upload_score(test_client, session_id)
    assert upload.status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    local_path = app.state.settings.project_root / snapshot["files"]["musicxml_path"]
    local_path.unlink()

    reparsed = asyncio.run(
        app.state.orchestrator._reparse_score(
            session_id,
            part_id=None,
            part_index=None,
            verse_number=None,
            user_id="test-user",
        )
    )

    assert isinstance(reparsed, dict)
    assert len(parser_paths) >= 2
    assert parser_paths[-1].is_file()
    assert parser_paths[-1].read_bytes() == stored_blobs[
        snapshot["files"]["active_musicxml_storage_path"]
    ]


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_derived_active_musicxml_rehydrates_without_original_fallback(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    stored_blobs: dict[str, bytes] = {}

    def _upload_file(bucket_name, source_path, dest_path, content_type=None):
        stored_blobs[dest_path] = Path(source_path).read_bytes()

    monkeypatch.setattr("src.backend.main.upload_file", _upload_file)
    monkeypatch.setattr("src.backend.orchestrator.upload_file", _upload_file)
    monkeypatch.setattr(
        "src.backend.session.download_bytes", lambda bucket, path: stored_blobs[path]
    )

    session_id = _create_session(test_client)
    upload = _upload_score(test_client, session_id)
    assert upload.status_code == 200
    original_snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    original_storage_path = original_snapshot["files"]["active_musicxml_storage_path"]

    derived_path = app.state.sessions.session_dir(session_id) / "score-solfege.xml"
    derived_xml = VERSED_SCORE_XML.replace(b"<text>O</text>", b"<text>do</text>")
    derived_path.write_bytes(derived_xml)
    derived_score = parse_score(derived_path)
    derived_score.pop("score_summary", None)
    asyncio.run(
        app.state.orchestrator._activate_preprocessed_score(
            session_id,
            derived_score,
            modified_musicxml_path=str(derived_path),
        )
    )

    derived_snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    derived_storage_path = derived_snapshot["files"]["active_musicxml_storage_path"]
    assert derived_storage_path != original_storage_path
    assert stored_blobs[derived_storage_path] == derived_xml
    derived_path.unlink()

    response = test_client.get(f"/sessions/{session_id}/score")

    assert response.status_code == 200
    assert response.content == derived_xml


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_USE_STORAGE": "true"}],
    indirect=True,
)
def test_missing_derived_musicxml_never_falls_back_to_original_upload(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    stored_blobs: dict[str, bytes] = {}

    def _upload_file(bucket_name, source_path, dest_path, content_type=None):
        stored_blobs[dest_path] = Path(source_path).read_bytes()

    monkeypatch.setattr("src.backend.main.upload_file", _upload_file)
    monkeypatch.setattr(
        "src.backend.session.download_bytes", lambda bucket, path: stored_blobs[path]
    )

    session_id = _create_session(test_client)
    upload = _upload_score(test_client, session_id)
    assert upload.status_code == 200
    derived_path = app.state.sessions.session_dir(session_id) / "score-derived.xml"
    derived_path.write_bytes(VERSED_SCORE_XML)
    asyncio.run(app.state.sessions.set_file(session_id, "musicxml_path", derived_path))
    derived_path.unlink()

    state = app.state.sessions._sessions[session_id]
    state.files.pop("active_musicxml_storage_path")
    response = test_client.get(f"/sessions/{session_id}/score")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "session_score_unavailable"


@pytest.mark.parametrize(
    "overrides",
    [{"APP_ENV": "prod"}],
)
@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_playback_secret_is_cached_on_hot_path(overrides, monkeypatch):
    calls = {"count": 0}

    def _fake_read_secret(settings, secret_name, version):
        calls["count"] += 1
        return "prod-playback-secret"

    monkeypatch.setattr("src.backend.main.read_secret", _fake_read_secret)
    app, data_dir = _prepare_app(monkeypatch, overrides=overrides)
    keep_outputs = os.environ.get("KEEP_TEST_OUTPUT", "1").lower() not in ("0", "false", "no")
    with TestClient(app) as test_client:
        test_client.headers.update(_auth_headers())
        session_id = _create_session(test_client)
        _upload_score(test_client, session_id)
        llm_client = StaticLlmClient(
            response_text=(
                '{"tool_calls":[{"name":"synthesize","arguments":{"voicebank":"Dummy"}}],'
                '"final_message":"Rendered.","include_score":true}'
            )
        )
        app.state.llm_client = llm_client
        app.state.orchestrator._llm_client = llm_client

        response = test_client.post(
            f"/sessions/{session_id}/chat", json={"message": "render audio"}
        )
        assert response.status_code == 200
        progress_payload = _wait_for_progress(test_client, response.json()["progress_url"])
        audio_response = test_client.get(progress_payload["audio_url"])
        assert audio_response.status_code == 200
        assert calls["count"] == 1
    if not keep_outputs:
        shutil.rmtree(data_dir, ignore_errors=True)


def test_chat_returns_error_when_llm_fails(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    class FailingClient:
        def generate(self, system_prompt, history):
            raise RuntimeError("rate limit")

    failing_client = FailingClient()
    app.state.llm_client = failing_client
    app.state.orchestrator._llm_client = failing_client

    def call_tool(name, arguments):
        raise AssertionError(f"Tool should not be called when LLM fails: {name}")

    app.state.router.call_tool = call_tool

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "render audio"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_error"
    assert payload["message"] in {"LLM request failed. Please try again.", "rate limit"}


def test_chat_executes_followup_tool_calls_same_turn(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    preprocess_attempts = {"count": 0}

    def call_tool(name, arguments):
        if name == "parse_score":
            return _make_router_call_tool()(name, arguments)
        if name == "preprocess_voice_parts":
            preprocess_attempts["count"] += 1
            if preprocess_attempts["count"] == 1:
                return {
                    "status": "action_required",
                    "action": "plan_lint_failed",
                    "code": "plan_lint_failed",
                    "message": "Preflight plan lint failed.",
                    "lint_findings": [{"rule": "dummy"}],
                }
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
            }
        return _make_router_call_tool()(name, arguments)

    class RepairThenSynthesizeClient:
        def generate(self, system_prompt, history, *, role=LlmRole.DEFAULT):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith("Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"):
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "preprocess_voice_parts",
                                "arguments": {
                                    "request": {
                                        "plan": {
                                            "targets": [
                                                {
                                                    "target": {
                                                        "part_index": 0,
                                                        "voice_part_id": "soprano",
                                                    },
                                                    "sections": [
                                                        {
                                                            "start_measure": 1,
                                                            "end_measure": 1,
                                                            "mode": "derive",
                                                            "melody_source": {
                                                                "part_index": 0,
                                                                "voice_part_id": "soprano",
                                                            },
                                                        }
                                                    ],
                                                }
                                            ]
                                        }
                                    }
                                },
                            },
                        ],
                        "final_message": "Plan repaired.",
                        "include_score": True,
                    }
                )
            if isinstance(last, str) and "proceed" in last.lower():
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "synthesize",
                                "arguments": {"voicebank": "Dummy"},
                            }
                        ],
                        "final_message": "Rendering now.",
                        "include_score": True,
                    }
                )
            if role == LlmRole.PREPROCESS:
                return _preprocess_plan_response(
                    voice_part_id="soprano",
                    final_message="Preparing render.",
                    include_score=True,
                )
            return _preprocess_workflow_response(
                voice_part_id="soprano",
                final_message="Preparing render.",
            )

    app.state.router.call_tool = call_tool
    llm_client = RepairThenSynthesizeClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing soprano"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert bool(progress_payload.get("review_required")) is True
    assert preprocess_attempts["count"] == 2

    proceed = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "Looks good, proceed."}
    )
    assert proceed.status_code == 200
    proceed_payload = proceed.json()
    assert proceed_payload["type"] == "chat_progress"


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_reparse_allows_direct_synthesis_same_turn(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    tool_calls: list[tuple[str, dict]] = []

    def call_tool(name, arguments):
        tool_calls.append((name, dict(arguments)))
        if name == "parse_score":
            selected_verse = str(arguments.get("verse_number") or "1")
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "voice_part_id": "soprano", "notes": []}],
                "structure": {},
                "selected_verse_number": selected_verse,
                "voice_part_signals": {"requested_verse_number": selected_verse},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0}],
                    "available_verses": ["1", "2"],
                    "selected_verse_number": selected_verse,
                },
            }
        if name == "preprocess_voice_parts":
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
                "modified_musicxml_path": "tests/output/derived.xml",
            }
        return _make_router_call_tool()(name, arguments)

    class ReparseThenSynthesizeClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "synthesize",
                                "arguments": {
                                    "part_index": 0,
                                    "voice_id": "voicebank-1",
                                },
                            }
                        ],
                        "final_message": "Singing verse 2 now.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "reparse",
                            "arguments": {"verse_number": "2"},
                        }
                    ],
                    "final_message": "Switching to verse 2.",
                    "include_score": True,
                }
            )

    app.state.router.call_tool = call_tool
    import src.backend.orchestrator as orchestrator_module
    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None
    llm_client = ReparseThenSynthesizeClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    async def fake_start_synthesis_job(*args, **kwargs):
        return {"type": "chat_text", "message": "Singing verse 2 now."}
    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "Change to verse 2 and sing soprano"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"

    reparses_to_verse_2 = [
        args for name, args in tool_calls if name == "parse_score" and str(args.get("verse_number")) == "2"
    ]
    preprocess_calls = [args for name, args in tool_calls if name == "preprocess_voice_parts"]
    orchestrator_module.synthesize_preflight_action_required = original_precheck
    assert reparses_to_verse_2, f"Expected parse_score reparse with verse 2. tool_calls={tool_calls}"
    assert not preprocess_calls, f"Did not expect forced preprocess after reparse. tool_calls={tool_calls}"
    assert body["message"] == "Singing verse 2 now."


@pytest.mark.parametrize(
    ("error", "expected_message"),
    [
        (None, "Original model reply"),
        ("Followup failed", "Followup failed"),
    ],
)
def test_verse_selection_followup_uses_model_or_error_only(client, monkeypatch, error, expected_message):
    _, app = client
    captured = {}

    async def fake_followup(*args, **kwargs):
        captured.update(kwargs)
        return None, error

    monkeypatch.setattr(
        app.state.orchestrator,
        "_decide_message_only_followup_with_llm",
        fake_followup,
    )
    message = asyncio.run(
        app.state.orchestrator._verse_selection_followup_message(
            {},
            {},
            {"message": "Select a verse before reparsing, preparing the part, or synthesis."},
            default_message="Original model reply",
            session_id="",
            user_id="",
            user_email="",
            current_credit_availability=None,
            selected_voicebank_id=None,
            selected_language=None,
            expand_repeats=False,
        )
    )
    assert message == expected_message
    assert captured["instructions"] == (
        "No tool ran: this score has several verses and none was chosen. "
        "Ask the user which verse to sing, naming the available verses. "
        "Return no tool calls."
    )


def test_chat_blocks_preprocess_without_explicit_verse_for_multiverse_score(client):
    test_client, app = client
    session_id = _create_session(test_client)

    tool_calls: list[tuple[str, dict]] = []

    def call_tool(name, arguments):
        tool_calls.append((name, dict(arguments)))
        if name == "parse_score":
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "voice_part_id": "soprano", "notes": []}],
                "structure": {},
                "selected_verse_number": "1",
                "voice_part_signals": {"requested_verse_number": "1"},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0}],
                    "available_verses": ["1", "2", "3", "4"],
                    "selected_verse_number": "1",
                },
            }
        if name == "preprocess_voice_parts":
            raise AssertionError("preprocess_voice_parts should be blocked until verse is selected")
        return _make_router_call_tool()(name, arguments)

    class PreprocessNeedsVerseClient:
        def generate(self, system_prompt, history, *, role=LlmRole.DEFAULT):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "This score has multiple verses. Which verse should I sing?",
                        "include_score": False,
                    }
                )
            return _preprocess_workflow_response(
                voice_part_id="soprano",
                final_message="Preparing your requested part.",
            )

    app.state.router.call_tool = call_tool
    _upload_score(test_client, session_id)
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "composer": None,
                "lyricist": None,
                "parts": [{"part_id": "P1", "part_index": 0}],
                "available_verses": ["1", "2", "3", "4"],
                "selected_verse_number": "1",
            },
        )
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    seeded_score = dict(snapshot["current_score"]["score"])
    seeded_score["selected_verse_number"] = "1"
    asyncio.run(app.state.sessions.set_score(session_id, seeded_score))
    asyncio.run(app.state.sessions.set_metadata(session_id, "explicit_verse_number", ""))
    refreshed = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert app.state.orchestrator._tool_calls_require_verse_selection(
        [
            ToolCall(
                name="preprocess_voice_parts",
                arguments={
                    "request": {
                        "plan": {
                            "targets": [
                                {
                                    "target": {"part_index": 0, "voice_part_id": "soprano"},
                                    "sections": [{"start_measure": 1, "end_measure": 1, "mode": "derive"}],
                                }
                            ]
                        }
                    }
                },
            )
        ],
        score=refreshed["current_score"]["score"],
        score_summary=refreshed["score_summary"],
        explicit_verse_number=None,
    )
    llm_client = PreprocessNeedsVerseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "can you sing in male voice?"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert "verse" in body["message"].lower()
    action_required = body.get("action_required") or {}
    assert action_required.get("action") == "verse_selection_required"
    assert action_required.get("available_verses") == ["1", "2", "3", "4"]
    preprocess_calls = [args for name, args in tool_calls if name == "preprocess_voice_parts"]
    assert not preprocess_calls


def test_chat_blocks_synthesize_without_explicit_verse_for_multiverse_score(client):
    test_client, app = client
    session_id = _create_session(test_client)

    tool_calls: list[tuple[str, dict]] = []

    def call_tool(name, arguments):
        tool_calls.append((name, dict(arguments)))
        if name == "parse_score":
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "voice_part_id": "soprano", "notes": []}],
                "structure": {},
                "selected_verse_number": "1",
                "voice_part_signals": {"requested_verse_number": "1"},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0}],
                    "available_verses": ["1", "2"],
                    "selected_verse_number": "1",
                },
            }
        if name == "synthesize":
            raise AssertionError("synthesize should be blocked until verse is selected")
        return _make_router_call_tool()(name, arguments)

    class SynthesizeNeedsVerseClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "Please choose which verse to sing first.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "synthesize",
                            "arguments": {"part_index": 0, "voicebank": "Dummy"},
                        }
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    app.state.router.call_tool = call_tool
    _upload_score(test_client, session_id)
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "composer": None,
                "lyricist": None,
                "parts": [{"part_id": "P1", "part_index": 0}],
                "available_verses": ["1", "2"],
                "selected_verse_number": "1",
            },
        )
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    seeded_score = dict(snapshot["current_score"]["score"])
    seeded_score["selected_verse_number"] = "1"
    asyncio.run(app.state.sessions.set_score(session_id, seeded_score))
    asyncio.run(app.state.sessions.set_metadata(session_id, "explicit_verse_number", ""))
    llm_client = SynthesizeNeedsVerseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "please sing this song"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert "verse" in body["message"].lower()
    action_required = body.get("action_required") or {}
    assert action_required.get("action") == "verse_selection_required"
    assert action_required.get("available_verses") == ["1", "2"]
    synth_calls = [args for name, args in tool_calls if name == "synthesize"]
    assert not synth_calls


def test_synthesize_lyric_selection_counts_as_explicit_verse_for_multiverse_score(client):
    _, app = client

    assert not app.state.orchestrator._tool_calls_require_verse_selection(
        [
            ToolCall(
                name="synthesize",
                arguments={
                    "part_index": 0,
                    "lyric_selection": {
                        "id": "lyr_verse_one",
                        "number": "1",
                        "name": "",
                    },
                },
            )
        ],
        score={"selected_verse_number": "1"},
        score_summary={"available_verses": ["1", "2"]},
        explicit_verse_number=None,
    )


def test_chat_blocks_reparse_without_explicit_verse_for_multiverse_score(client):
    test_client, app = client
    session_id = _create_session(test_client)

    tool_calls: list[tuple[str, dict]] = []

    def call_tool(name, arguments):
        tool_calls.append((name, dict(arguments)))
        if name == "parse_score":
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "voice_part_id": "soprano", "notes": []}],
                "structure": {},
                "selected_verse_number": "1",
                "voice_part_signals": {"requested_verse_number": "1"},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0}],
                    "available_verses": ["1", "2"],
                    "selected_verse_number": "1",
                },
            }
        raise AssertionError(f"Unexpected router tool call: {name}")

    class ReparseNeedsVerseClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "Please choose which verse to use first.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "reparse",
                            "arguments": {"part_index": 0},
                        }
                    ],
                    "final_message": "I'll reparse the score now.",
                    "include_score": False,
                }
            )

    app.state.router.call_tool = call_tool
    _upload_score(test_client, session_id)
    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "composer": None,
                "lyricist": None,
                "parts": [{"part_id": "P1", "part_index": 0}],
                "available_verses": ["1", "2"],
                "selected_verse_number": "1",
            },
        )
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    seeded_score = dict(snapshot["current_score"]["score"])
    seeded_score["selected_verse_number"] = "1"
    asyncio.run(app.state.sessions.set_score(session_id, seeded_score))
    asyncio.run(app.state.sessions.set_metadata(session_id, "explicit_verse_number", ""))
    llm_client = ReparseNeedsVerseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "switch to the soprano line"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert "verse" in body["message"].lower()
    action_required = body.get("action_required") or {}
    assert action_required.get("action") == "verse_selection_required"
    assert action_required.get("available_verses") == ["1", "2"]
    reparses = [args for name, args in tool_calls if name == "parse_score"]
    assert len(reparses) == 1, "Expected only the initial upload parse, not a reparse."


def test_chat_text_verse_still_requires_explicit_verse_for_multiverse_preprocess(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "composer": None,
                "lyricist": None,
                "parts": [{"part_id": "P1", "part_index": 0}],
                "available_verses": ["1", "2"],
                "selected_verse_number": "1",
            },
        )
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    seeded_score = dict(snapshot["current_score"]["score"])
    seeded_score["selected_verse_number"] = "1"
    asyncio.run(app.state.sessions.set_score(session_id, seeded_score))

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            raise AssertionError("preprocess_voice_parts should be blocked without explicit verse")
        return _make_router_call_tool()(name, arguments)

    class TextOnlyClient:
        def generate(self, system_prompt, history, *, role=LlmRole.DEFAULT):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "Which verse would you like to sing, verse 1 or verse 2?",
                        "include_score": False,
                    }
                )
            return _preprocess_workflow_response(
                voice_part_id="alto",
                final_message="Setting up Alto verse 1.",
            )

    app.state.router.call_tool = call_tool
    llm_client = TextOnlyClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "Please sing the Alto part, verse 1."},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert body["message"] == "Which verse would you like to sing, verse 1 or verse 2?"
    action_required = body.get("action_required") or {}
    assert action_required.get("action") == "verse_selection_required"


def test_preprocess_with_explicit_verse_argument_bypasses_selection_blocker(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    asyncio.run(
        app.state.sessions.set_score_summary(
            session_id,
            {
                "title": "Test",
                "composer": None,
                "lyricist": None,
                "parts": [{"part_id": "P1", "part_index": 0}],
                "available_verses": ["1", "2"],
                "selected_verse_number": "1",
            },
        )
    )
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    seeded_score = dict(snapshot["current_score"]["score"])
    seeded_score["selected_verse_number"] = "1"
    asyncio.run(app.state.sessions.set_score(session_id, seeded_score))
    asyncio.run(app.state.sessions.set_metadata(session_id, "explicit_verse_number", ""))

    preprocess_called = {"count": 0}

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_called["count"] += 1
            return {
                "status": "ready",
                "score": arguments.get("score", {}),
                "part_index": 0,
                "modified_musicxml_path": "tests/output/derived.xml",
            }
        return _make_router_call_tool()(name, arguments)

    class PreprocessWithVerseClient:
        def generate(self, system_prompt, history, *, role=LlmRole.DEFAULT):
            if role == LlmRole.PREPROCESS:
                return _preprocess_plan_response(
                    voice_part_id="alto",
                    final_message="Setting up Alto verse 1.",
                )
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith("Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"):
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "Please review the derived score.",
                        "include_score": True,
                    }
                )
            return _preprocess_workflow_response(
                voice_part_id="alto",
                verse_number=1,
                final_message="Setting up Alto verse 1.",
            )

    app.state.router.call_tool = call_tool
    llm_client = PreprocessWithVerseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "Please sing the Alto part, verse 1."},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert bool(progress_payload.get("review_required")) is True
    assert preprocess_called["count"] == 1


def test_synthesis_aborts_when_target_is_absent_from_active_musicxml(client):
    test_client, app = client
    session_id = _create_session(test_client)
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200

    llm_client = StaticLlmClient(
        response_text=json.dumps(
            {
                "tool_calls": [
                    {
                        "name": "synthesize",
                        "arguments": {
                            "part_index": 99,
                            "voicebank": "Dummy",
                        },
                    }
                ],
                "final_message": "Starting synthesis.",
                "include_score": False,
            }
        )
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    synthesis_started = {"value": False}

    async def fake_start_synthesis_job(*args, **kwargs):
        synthesis_started["value"] = True
        return {"type": "chat_progress", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "sing the missing part"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_error"
    assert payload["action_required"]["code"] == "target_not_found"
    assert payload["action_required"]["diagnostics"]["detail"] == (
        "part_index out of range: 99"
    )
    assert synthesis_started["value"] is False


def test_synthesis_keeps_derived_part_index_after_preprocess(client):
    test_client, app = client
    session_id = _create_session(test_client)
    current_score = {
        "title": "Prepared",
        "selected_verse_number": "1",
        "selected_lyric_selection": {
            "id": "lyr_derived_1",
            "number": "1",
            "name": "Verse 1",
        },
        "parts": [
            {"part_id": "P1-Staff1", "part_name": "Piano", "notes": []},
            {"part_id": "P1-Staff2", "part_name": "Piano", "notes": []},
            {
                "part_id": "P_DERIVED_02F3BA60A5",
                "part_name": "P1-Staff1 - voice part 1 (Derived)",
                "notes": [{"is_rest": False, "lyric": "do"}],
            },
            {
                "part_id": "P_DERIVED_230977F3D6",
                "part_name": "P1-Staff1 - voice part 2 (Derived)",
                "notes": [{"is_rest": False, "lyric": "re"}],
            },
        ],
        "voice_part_transforms": {
            "part:0|target:voice part 1": {
                "target_voice_part_id": "voice part 1",
                "source_part_index": 0,
                "source_voice_part_id": "voice part 2",
                "appended_part_ref": {
                    "part_index": 2,
                    "part_id": "P_DERIVED_02F3BA60A5",
                    "part_name": "P1-Staff1 - voice part 1 (Derived)",
                },
            }
        },
    }
    score_summary = {
        "title": "Prepared",
        "available_verses": ["1"],
        "selected_verse_number": "1",
        "duration_seconds": 10,
        "parts": [
            {"part_index": 0, "part_id": "P1-Staff1", "part_name": "Piano"},
            {"part_index": 1, "part_id": "P1-Staff2", "part_name": "Piano"},
                {
                    "part_index": 2,
                    "part_id": "P_DERIVED_02F3BA60A5-Staff1",
                    "raw_part_id": "P_DERIVED_02F3BA60A5",
                    "part_name": "P1-Staff1 - voice part 1 (Derived)",
                    "lyric_selections": [
                        {"id": "lyr_derived_1", "number": "1", "name": "Verse 1"}
                    ],
            },
            {
                "part_index": 3,
                "part_id": "P_DERIVED_02F3BA60A5-Staff2",
                "part_name": "P1-Staff1 - voice part 1 (Derived)",
            },
        ],
    }
    # A bound quote needs the session's score identity, so start from a real
    # upload, then install the hand-built derived score over it.
    assert _upload_score(test_client, session_id).status_code == 200
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    asyncio.run(app.state.sessions.set_score_summary(session_id, score_summary))

    llm_client = _QuoteThenSynthesizeClient(
        {
            "part_index": 2,
            "voicebank": "Dummy",
            "lyric_selection": {
                "id": "lyr_derived_1",
                "number": "1",
                "name": "Verse 1",
            },
        }
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["session_id"] = session_id_arg
        started["score"] = score_arg
        started["arguments"] = dict(arguments)
        started["kwargs"] = dict(kwargs)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote_response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "can you sing the part 1?"},
    )
    assert quote_response.status_code == 200
    assert "arguments" not in started

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes, go ahead"},
    )

    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert started["session_id"] == session_id
    assert started["arguments"]["part_index"] == 2
    assert started["arguments"]["part_id"] == "P_DERIVED_02F3BA60A5-Staff1"
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    # The quote turn comes first; synthesis starts from the confirming turn.
    user_entry = [entry for entry in snapshot["history"] if entry["role"] == "user"][-1]
    assert started["kwargs"]["originating_turn_id"] == user_entry["id"]


def test_synthesis_maps_parsed_derived_staff_part_id_to_active_part_index(client):
    test_client, app = client
    session_id = _create_session(test_client)
    current_score = {
        "title": "Prepared",
        "selected_verse_number": "1",
        "selected_lyric_selection": {
            "id": "lyr_derived_1",
            "number": "1",
            "name": "Verse 1",
        },
        "parts": [
            {"part_id": "P1-Staff1", "part_name": "Piano", "notes": []},
            {"part_id": "P1-Staff2", "part_name": "Piano", "notes": []},
            {
                "part_id": "P_DERIVED_02F3BA60A5",
                "part_name": "P1-Staff1 - voice part 1 (Derived)",
                "notes": [{"is_rest": False, "lyric": "do"}],
            },
        ],
    }
    score_summary = {
        "title": "Prepared",
        "available_verses": ["1"],
        "selected_verse_number": "1",
        "duration_seconds": 10,
        "parts": [
            {"part_index": 0, "part_id": "P1-Staff1", "part_name": "Piano"},
            {"part_index": 1, "part_id": "P1-Staff2", "part_name": "Piano"},
                {
                    "part_index": 2,
                    "part_id": "P_DERIVED_02F3BA60A5-Staff1",
                    "raw_part_id": "P_DERIVED_02F3BA60A5",
                    "part_name": "P1-Staff1 - voice part 1 (Derived)",
                    "lyric_selections": [
                        {"id": "lyr_derived_1", "number": "1", "name": "Verse 1"}
                    ],
            },
        ],
    }
    # A bound quote needs the session's score identity, so start from a real
    # upload, then install the hand-built derived score over it.
    assert _upload_score(test_client, session_id).status_code == 200
    asyncio.run(app.state.sessions.set_score(session_id, current_score))
    asyncio.run(app.state.sessions.set_score_summary(session_id, score_summary))

    llm_client = _QuoteThenSynthesizeClient(
        {
            "part_id": "P_DERIVED_02F3BA60A5-Staff1",
            "voicebank": "Dummy",
            "lyric_selection": {
                "id": "lyr_derived_1",
                "number": "1",
                "name": "Verse 1",
            },
        }
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    started: dict[str, object] = {}

    async def fake_start_synthesis_job(session_id_arg, score_arg, arguments, **kwargs):
        started["session_id"] = session_id_arg
        started["score"] = score_arg
        started["arguments"] = dict(arguments)
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    quote_response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "can you sing the prepared staff?", "expand_repeats": False},
    )
    assert quote_response.status_code == 200
    assert "arguments" not in started

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "yes, go ahead", "expand_repeats": False},
    )

    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert started["session_id"] == session_id
    assert started["arguments"]["part_index"] == 2
    assert started["arguments"]["part_id"] == "P_DERIVED_02F3BA60A5-Staff1"
    assert started["arguments"]["expand_repeats"] is False


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_reparse_same_verse_noop_allows_direct_synthesis(client):
    test_client, app = client
    session_id = _create_session(test_client)

    parse_score_calls = {"count": 0}
    def call_tool(name, arguments):
        if name == "parse_score":
            parse_score_calls["count"] += 1
            selected_verse = str(arguments.get("verse_number") or "1")
            return {
                "title": "Test",
                "tempos": [],
                "parts": [{"part_id": "P1", "voice_part_id": "soprano", "notes": []}],
                "structure": {},
                "selected_verse_number": selected_verse,
                "voice_part_signals": {"requested_verse_number": selected_verse},
                "score_summary": {
                    "title": "Test",
                    "composer": None,
                    "lyricist": None,
                    "parts": [{"part_id": "P1", "part_index": 0}],
                    "available_verses": ["1", "2"],
                    "selected_verse_number": selected_verse,
                },
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool
    upload_response = _upload_score(test_client, session_id)
    assert upload_response.status_code == 200
    assert parse_score_calls["count"] == 1

    import src.backend.orchestrator as orchestrator_module
    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None

    class SameVerseReparseClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(
                "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
            ):
                return json.dumps(
                    {
                        "tool_calls": [
                            {
                                "name": "synthesize",
                                "arguments": {
                                    "part_index": 0,
                                    "voice_id": "voicebank-1",
                                },
                            }
                        ],
                        "final_message": "Proceeding to sing the current verse.",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "reparse", "arguments": {"verse_number": "1"}},
                    ],
                    "final_message": "Refreshing verse context.",
                    "include_score": True,
                }
            )

    llm_client = SameVerseReparseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    async def fake_start_synthesis_job(*args, **kwargs):
        return {"type": "chat_text", "message": "Proceeding to sing the current verse."}
    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "Use verse 1 and proceed"}
    )
    assert response.status_code == 200
    body = response.json()
    orchestrator_module.synthesize_preflight_action_required = original_precheck
    assert parse_score_calls["count"] == 1, "Same-verse reparse should be treated as no-op."
    assert body["type"] == "chat_text"
    assert body["message"] == "Proceeding to sing the current verse."


def test_preprocess_returns_last_validation_review_after_repair_cap(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    preprocess_calls = {"count": 0}

    def call_tool(name, arguments):
        if name == "preprocess_voice_parts":
            preprocess_calls["count"] += 1
            return {
                "status": "action_required",
                "action": "validation_failed_needs_review",
                "message": "Lyric propagation did not meet minimum coverage.",
                "part_index": 0,
                "target_voice_part": "soprano",
                "validation": {
                    "word_lyric_coverage_ratio": 0.6,
                    "missing_lyric_sung_note_count": 4,
                    "unresolved_measures": [7, 18],
                },
                "failed_validation_rules": [
                    {
                        "rule": "validation_failed_needs_review",
                        "rule_severity": "P1",
                        "rule_domain": "LYRIC",
                        "impacted_measures": [7, 18],
                    }
                ],
            }
        return _make_router_call_tool()(name, arguments)

    app.state.router.call_tool = call_tool

    class RepairLoopClient:
        def __init__(self):
            self.calls = 0

        def generate(self, system_prompt, history, *, role=LlmRole.DEFAULT):
            self.calls += 1
            if role == LlmRole.PREPROCESS:
                return _preprocess_plan_response(
                    voice_part_id="soprano",
                    final_message="Trying preprocess again.",
                )
            return _preprocess_workflow_response(
                voice_part_id="soprano",
                final_message="Trying preprocess again.",
            )

    llm_client = RepairLoopClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "Sing soprano"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "chat_progress"
    progress_payload = _wait_for_progress(test_client, payload["progress_url"])
    assert progress_payload["status"] == "done"
    assert bool(progress_payload.get("review_required")) is True
    assert preprocess_calls["count"] == 3


def test_get_audio_requires_playback_token(client):
    test_client, _ = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    response = test_client.get(f"/sessions/{session_id}/audio")
    assert response.status_code == 401
    assert response.json()["detail"] == "Missing playback token."


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_releases_reserved_credits_when_synthesis_job_start_fails(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    release_calls: list[str] = []

    monkeypatch.setattr(
        "src.backend.credits.reserve_credits",
        lambda *_, **__: ReserveCreditsResult(status="reserved", estimated_credits=1),
    )
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda _uid, job_id: release_calls.append(job_id) or ReleaseCreditsResult(status="released"),
    )

    class SynthesisClient:
        def generate(self, system_prompt, history):
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize", "arguments": {"part_index": 0, "voicebank": "Dummy"}}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    import src.backend.orchestrator as orchestrator_module

    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None
    app.state.llm_client = SynthesisClient()
    app.state.orchestrator._llm_client = app.state.llm_client

    async def fake_start_synthesis_job(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    try:
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={"message": "please sing this song"},
        )
    finally:
        orchestrator_module.synthesize_preflight_action_required = original_precheck

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert "Couldn't start the take" in body["message"]
    assert len(release_calls) == 1


def test_chat_insufficient_credits_exposes_only_supported_recovery_actions(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    monkeypatch.setattr(
        "src.backend.credits.reserve_credits",
        lambda *_, **__: ReserveCreditsResult(status="insufficient_balance", estimated_credits=2),
    )

    class InsufficientCreditsClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                payload = json.loads(last.split("Message-only payload:\n", 1)[1])
                assert payload["allowed_next_actions"] == [
                    "add_more_credits",
                    "upload_another_shorter_song",
                ]
                assert payload["error"]["type"] == "insufficient_credits"
                assert "message" not in payload
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": (
                            "Please add more credits or upload another shorter song."
                        ),
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize", "arguments": {"part_index": 0, "voicebank": "Dummy"}}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    import src.backend.orchestrator as orchestrator_module

    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None
    app.state.llm_client = InsufficientCreditsClient()
    app.state.orchestrator._llm_client = app.state.llm_client
    try:
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={"message": "please sing this song"},
        )
    finally:
        orchestrator_module.synthesize_preflight_action_required = original_precheck

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert body["message"] == "Please add more credits or upload another shorter song."
    assert body["action_required"] == {
        "status": "action_required",
        "action": "insufficient_credits",
        "error": {
            "type": "insufficient_credits",
            "message": (
                "Insufficient credits. This render requires ~0 "
                "credits, but you only have 9999 available."
            ),
        },
        "estimated_credits": 0,
        "available_credits": 9999,
        "allowed_next_actions": ["add_more_credits", "upload_another_shorter_song"],
    }


def test_chat_blocks_multiple_tool_calls_before_reserving_credits(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    reserve_calls = {"count": 0}
    followup_payloads: list[dict] = []

    def fake_reserve(*_args, **_kwargs):
        reserve_calls["count"] += 1
        return ReserveCreditsResult(status="reserved", estimated_credits=1)

    monkeypatch.setattr("src.backend.credits.reserve_credits", fake_reserve)

    class MultiToolClient:
        def generate(self, system_prompt, history):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                wrapped_payload = last[len(TOOL_RESULT_PREFIX):]
                assert "No tools will be executed from this response" in wrapped_payload
                payload_text = wrapped_payload.split("Message-only payload:\n", 1)[1]
                payload = json.loads(payload_text)
                followup_payloads.append(payload)
                return json.dumps(
                    {
                        "tool_calls": [],
                        "final_message": "I can only do one action at a time. Which part should I sing first?",
                        "include_score": False,
                    }
                )
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "reparse", "arguments": {"verse_number": 1}},
                        {"name": "synthesize", "arguments": {"part_index": 1, "voicebank": "Dummy"}},
                    ],
                    "final_message": "Starting all parts.",
                    "include_score": False,
                }
            )

    app.state.llm_client = MultiToolClient()
    app.state.orchestrator._llm_client = app.state.llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat",
        json={"message": "please sing all parts"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert body["message"] == "I can only do one action at a time. Which part should I sing first?"
    assert reserve_calls["count"] == 0
    assert followup_payloads
    assert followup_payloads[0]["error"]["type"] == "multiple_tool_calls_not_allowed"
    assert followup_payloads[0]["error"]["tool_names"] == ["reparse", "synthesize"]


def test_a_reply_after_a_tool_error_uses_the_model_message(client):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    tool_results: list[str] = []

    class ErrorInFollowupClient:
        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if not (isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX)):
                return json.dumps({
                    "tool_calls": [{"name": "reparse", "arguments": {"verse_number": 1}}],
                    "final_message": "Selecting verse 1.", "include_score": False,
                })
            tool_results.append(last)
            if "multiple_tool_calls_not_allowed" in last:
                return json.dumps({
                    "tool_calls": [], "final_message": "Which part should I sing first?",
                    "include_score": False,
                })
            return json.dumps({
                "tool_calls": [
                    {"name": "reparse", "arguments": {"verse_number": 1}},
                    {"name": "synthesize", "arguments": {"part_index": 0, "voicebank": "Dummy"}},
                ],
                "final_message": "Singing every part.", "include_score": False,
            })

    app.state.llm_client = ErrorInFollowupClient()
    app.state.orchestrator._llm_client = app.state.llm_client

    response = test_client.post(f"/sessions/{session_id}/chat", json={"message": "sing all parts"})

    assert response.status_code == 200
    assert any("multiple_tool_calls_not_allowed" in result for result in tool_results), tool_results
    body = response.json()
    assert body["message"] == "Which part should I sing first?"


def test_execute_tool_calls_blocks_multiple_tools_with_followup_prompt(client):
    _, app = client
    orchestrator = app.state.orchestrator

    result = asyncio.run(
        orchestrator._execute_tool_calls(
            "session-1",
            {"parts": []},
            [
                ToolCall(name="reparse", arguments={"verse_number": 1}),
                ToolCall(name="synthesize", arguments={"part_index": 0, "voicebank": "Dummy"}),
            ],
            user_id="test-user",
            score_summary={},
            user_email="test@example.com",
            explicit_verse_number=None,
        )
    )

    assert result.audio_response == {"type": "chat_text", "message": ""}
    assert result.followup_prompt is not None
    payload = json.loads(result.followup_prompt)
    assert payload["error"]["type"] == "multiple_tool_calls_not_allowed"
    assert payload["error"]["tool_names"] == ["reparse", "synthesize"]


def test_settle_failure_releases_reservation_and_fails_job_without_audio(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-credit-settle-failed"
    release_calls = {"count": 0}

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        lambda *_, **__: CompleteJobAndSettleCreditsResult(
            status="reconciliation_required",
            actual_credits=2,
            overdrafted=False,
        ),
    )

    def fake_release(_user_id, released_job_id, *, terminal_job_fields=None):
        release_calls["count"] += 1
        if terminal_job_fields:
            app.state.job_store.update_job(
                released_job_id,
                **terminal_job_fields,
            )
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", fake_release)

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "error"
    assert "no credits were charged" in payload["message"].lower()
    assert "audio_url" not in payload
    assert release_calls["count"] == 1


@pytest.mark.parametrize("failure_source", ["worker", "settlement"])
def test_shutdown_waits_for_inflight_synthesis_billing_finalization(
    client,
    monkeypatch,
    failure_source,
):
    _test_client, app = client
    session_id = "session-shutdown-billing-finalization"
    job_id = "job-shutdown-billing-finalization"
    release_started = threading.Event()
    allow_release = threading.Event()
    release_calls = {"count": 0}

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*_args, **_kwargs):
        if failure_source == "settlement":
            return {"duration_seconds": 1.0, "output_path": "audio.wav"}
        raise RuntimeError("MCP worker stopped during synthesis")

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        lambda *args, **kwargs: CompleteJobAndSettleCreditsResult(
            status="reconciliation_required", actual_credits=1, overdrafted=False,
        ),
    )

    def blocking_release(
        _user_id,
        released_job_id,
        *,
        terminal_job_fields=None,
    ):
        release_calls["count"] += 1
        release_started.set()
        assert allow_release.wait(timeout=1.0)
        if terminal_job_fields:
            app.state.job_store.update_job(
                released_job_id,
                **terminal_job_fields,
            )
        return ReleaseCreditsResult(status="released")

    app.state.orchestrator._synthesize = fake_synthesize
    monkeypatch.setattr("src.backend.credits.release_credits", blocking_release)

    async def scenario():
        synthesis_task = asyncio.create_task(
            app.state.orchestrator._run_synthesis_job(
                session_id,
                {},
                {},
                job_id,
                "test-user",
                input_path=None,
                storage_input_path=None,
                job_input_storage_path=None,
                output_storage_path=None,
            )
        )
        app.state.orchestrator._synthesis_tasks[job_id] = synthesis_task
        try:
            assert await asyncio.to_thread(release_started.wait, 1.0)
            shutdown_task = asyncio.create_task(
                app.state.orchestrator.shutdown_tasks(time.monotonic() + 1.0)
            )
            await asyncio.sleep(0)
            assert not shutdown_task.done()

            allow_release.set()
            assert await shutdown_task is True
            assert synthesis_task.cancelled()
        finally:
            allow_release.set()
            if not synthesis_task.done():
                synthesis_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await synthesis_task

    asyncio.run(scenario())

    assert release_calls["count"] == 1
    assert app.state.orchestrator._billing_finalization_tasks == {}
    latest = app.state.job_store.get_job_by_id(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
    )
    assert latest is not None
    _, job_data = latest
    assert job_data["status"] == "failed"
    assert job_data["step"] == "error"
    assert job_data["progress"] == 1.0


def test_midi_session_state_is_published_before_the_job_completes(client, monkeypatch):
    """The UI resolves the MIDI asset from session state.

    It fetches as soon as a terminal payload carries performance_midi, so
    publishing after completion would race that fetch into a 404.
    """
    test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    job_id = "job-publish-ordering"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    order: list[str] = []

    async def fake_midi(session_id_arg, *, score_summary, user_id, job_id):
        return {"performance_midi": {"has_instrumental_parts": True}}, {
            "score_version_no": 1,
            "performance_midi": {"has_instrumental_parts": True},
        }

    async def fake_synthesize(*args, **kwargs):
        return {
            "duration_seconds": 1.0,
            "output_path": "out.mp3",
            "audio_url": "/out.mp3",
        }

    async def fake_publish(session_id_arg, publication, *, user_id):
        order.append("published")

    def fake_settle(*args, **kwargs):
        order.append("settled")
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled", actual_credits=1, overdrafted=False
        )

    orchestrator._ensure_instrumental_midi_artifacts = fake_midi
    orchestrator._synthesize = fake_synthesize
    monkeypatch.setattr(
        orchestrator, "_finalize_instrumental_midi_files", lambda publication: {}
    )
    monkeypatch.setattr(
        orchestrator, "_publish_instrumental_midi_session_state", fake_publish
    )
    monkeypatch.setattr("src.backend.credits.settle_credits_and_complete_job", fake_settle)

    asyncio.run(
        orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
            billing_components=["vocal", "instrumental"],
        )
    )

    assert order == ["published", "settled"]


def test_failed_settlement_retracts_published_midi_session_state(client, monkeypatch):
    """Rolled-back files must not stay advertised in session state."""
    test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    job_id = "job-publish-retract"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    retracted: list[str] = []

    async def fake_midi(session_id_arg, *, score_summary, user_id, job_id):
        return {"performance_midi": {"has_instrumental_parts": True}}, {
            "score_version_no": 1,
            "performance_midi": {"has_instrumental_parts": True},
        }

    async def fake_synthesize(*args, **kwargs):
        return {
            "duration_seconds": 1.0,
            "output_path": "out.mp3",
            "audio_url": "/out.mp3",
        }

    async def fake_publish(session_id_arg, publication, *, user_id):
        return None

    async def fake_retract(session_id_arg, publication, *, user_id):
        retracted.append("retracted")

    def failing_settle(*args, **kwargs):
        raise RuntimeError("settlement unavailable")

    orchestrator._ensure_instrumental_midi_artifacts = fake_midi
    orchestrator._synthesize = fake_synthesize
    monkeypatch.setattr(
        orchestrator, "_finalize_instrumental_midi_files", lambda publication: {}
    )
    monkeypatch.setattr(
        orchestrator, "_publish_instrumental_midi_session_state", fake_publish
    )
    monkeypatch.setattr(
        orchestrator, "_retract_instrumental_midi_session_state", fake_retract
    )
    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job", failing_settle
    )

    asyncio.run(
        orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
            billing_components=["vocal", "instrumental"],
        )
    )

    assert retracted == ["retracted"]
    job = app.state.job_store.get_job_by_id(
        job_id=job_id, user_id="test-user", session_id=session_id,
    )
    assert job is not None
    assert job[1]["status"] == "failed"


def test_midi_publication_failure_fails_the_job_after_vocal_audio(client, monkeypatch):
    """Publishing MIDI is inside the billing boundary.

    If the move to final paths fails, the job must fail rather than settle, so a
    take is never charged while its declared MIDI artifacts are unreadable.
    """
    test_client, app = client
    orchestrator = app.state.orchestrator
    # A real session, so the job's pre-synthesis snapshot read succeeds and the
    # failure under test is the publication step itself.
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    job_id = "job-publish-failure"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    calls: dict[str, object] = {}

    async def fake_midi(session_id_arg, *, score_summary, user_id, job_id):
        calls["prepared"] = True
        return {"performance_midi": {"has_instrumental_parts": True}}, {
            "score_version_no": 1,
            "performance_midi": {"has_instrumental_parts": True},
        }

    async def fake_synthesize(*args, **kwargs):
        calls["synthesized"] = True
        return {
            "duration_seconds": 1.0,
            "output_path": "out.mp3",
            "audio_url": "/out.mp3",
        }

    def failing_finalize(publication):
        raise OSError("cannot move MIDI into place")

    settled: list[str] = []

    def record_settle(*args, **kwargs):
        settled.append("called")
        raise AssertionError("settlement must not run after publication failed")

    orchestrator._ensure_instrumental_midi_artifacts = fake_midi
    orchestrator._synthesize = fake_synthesize
    monkeypatch.setattr(
        orchestrator, "_finalize_instrumental_midi_files", failing_finalize
    )
    monkeypatch.setattr("src.backend.credits.settle_credits_and_complete_job", record_settle)

    asyncio.run(
        orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
            billing_components=["vocal", "instrumental"],
        )
    )

    assert calls.get("synthesized") is True
    assert settled == []
    job = app.state.job_store.get_job_by_id(
        job_id=job_id, user_id="test-user", session_id=session_id,
    )
    assert job is not None
    assert job[1]["status"] == "failed"


def test_midi_rollback_removes_only_files_this_job_wrote(client, tmp_path):
    """A rolled-back job cleans up after itself and nothing else.

    Final paths are per score version, so an earlier job may already own a file
    at the same path. Deleting it would break a take the user already paid for.
    """
    orchestrator = client[1].state.orchestrator
    written_staging = tmp_path / "job-written.mid"
    expanded_staging = tmp_path / "job-expanded.mid"
    written_final = tmp_path / "instrumental-written-v1.mid"
    expanded_final = tmp_path / "instrumental-expanded-v1.mid"
    for path in (written_staging, expanded_staging, written_final, expanded_final):
        path.write_bytes(b"MThd")
    publication = {
        "score_version_no": 1,
        "written_staging_path": written_staging,
        "expanded_staging_path": expanded_staging,
        "written_path": written_final,
        "expanded_path": expanded_final,
    }

    # This job never published, so the final files belong to someone else.
    orchestrator._cleanup_instrumental_midi_publication(publication)

    assert not written_staging.exists()
    assert not expanded_staging.exists()
    assert written_final.exists()
    assert expanded_final.exists()


def test_midi_rollback_removes_final_files_this_job_published(client, tmp_path):
    """Once this job moved files into place, they are its own to roll back."""
    orchestrator = client[1].state.orchestrator
    written_staging = tmp_path / "job-written.mid"
    expanded_staging = tmp_path / "job-expanded.mid"
    written_final = tmp_path / "instrumental-written-v1.mid"
    expanded_final = tmp_path / "instrumental-expanded-v1.mid"
    written_staging.write_bytes(b"MThd")
    expanded_staging.write_bytes(b"MThd")
    publication = {
        "score_version_no": 1,
        "performance_midi": {
            "original_midi_available": True,
            "expanded_midi_available": True,
        },
        "written_staging_path": written_staging,
        "expanded_staging_path": expanded_staging,
        "written_path": written_final,
        "expanded_path": expanded_final,
    }

    paths = orchestrator._finalize_instrumental_midi_files(publication)
    assert written_final.exists() and expanded_final.exists()
    assert paths["originalPath"] == str(written_final)

    orchestrator._cleanup_instrumental_midi_publication(publication)

    assert not written_final.exists()
    assert not expanded_final.exists()


def _run_job_with_failing_midi_preparation(app, *, session_id, job_id, billing_components):
    """Drive one synthesis job whose MIDI preparation cannot run.

    The session does not exist, so the job's pre-synthesis snapshot read raises.
    That stands in for any MIDI preparation failure.
    """
    orchestrator = app.state.orchestrator
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    calls: dict[str, object] = {}

    async def fake_synthesize(*args, **kwargs):
        calls["synthesized"] = True
        return {
            "duration_seconds": 1.0,
            "output_path": "out.mp3",
            "audio_url": "/out.mp3",
        }

    orchestrator._synthesize = fake_synthesize
    asyncio.run(
        orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
            billing_components=billing_components,
        )
    )
    return calls


_PIANO_SATB_FIXTURE = PROJECT_ROOT / "ui" / "e2e" / "fixtures" / "two-voices-piano-accompaniment.xml"


def _use_real_score_parsing(app):
    """Parse uploads and reparses for real; keep every other tool stubbed."""
    from src.mcp.handlers import handle_parse_score

    stub = _make_router_call_tool()

    def call_tool(name, arguments):
        if name == "parse_score":
            return handle_parse_score(arguments, "cpu")
        return stub(name, arguments)

    app.state.router.call_tool = call_tool


def _upload_piano_satb(test_client, session_id):
    files = {"file": ("score.xml", _PIANO_SATB_FIXTURE.read_bytes(), "application/xml")}
    response = test_client.post(f"/sessions/{session_id}/upload", files=files)
    assert response.status_code == 200
    return response.json()


def _publish_real_instrumental_midi(orchestrator, session_id, job_id):
    async def scenario():
        _, publication = await orchestrator._ensure_instrumental_midi_artifacts(
            session_id, score_summary=None, user_id="test-user", job_id=job_id
        )
        assert publication is not None
        orchestrator._finalize_instrumental_midi_files(publication)
        await orchestrator._publish_instrumental_midi_session_state(
            session_id, publication, user_id="test-user"
        )
        return publication

    return asyncio.run(scenario())


def _alto_lyric_selection(snapshot):
    alto = next(
        part for part in snapshot["score_summary"]["parts"]
        if part.get("part_name") == "Alto"
    )
    return alto["part_id"], dict(alto["lyric_selections"][0])


def test_switching_lyric_line_keeps_the_published_midi(client):
    """Choosing another part's lyric line re-reads the same MusicXML.

    Every instrumental note is unchanged, so the MIDI published for the first
    part must stay advertised, be reused by the next job, and stay fetchable,
    even though the reparse advances the score version.
    """
    test_client, app = client
    orchestrator = app.state.orchestrator
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication = _publish_real_instrumental_midi(orchestrator, session_id, "job-soprano")
    published_midi = publication["performance_midi"]
    assert published_midi["has_instrumental_parts"] is True
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    _, alto_selection = _alto_lyric_selection(before)
    assert before["current_score"]["score"].get("selected_lyric_selection") != alto_selection

    asyncio.run(
        orchestrator._reparse_score(
            session_id, part_id=None, part_index=None, verse_number=None,
            lyric_selection=alto_selection, user_id="test-user",
        )
    )

    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert after["current_score"]["version"] == before["current_score"]["version"] + 1
    assert after["score_summary"]["performance_midi"] == published_midi
    _, next_publication = asyncio.run(
        orchestrator._ensure_instrumental_midi_artifacts(
            session_id, score_summary=None, user_id="test-user", job_id="job-alto"
        )
    )
    assert next_publication is None
    midi_response = test_client.get(f"/sessions/{session_id}/instrumental-midi")
    assert midi_response.status_code == 200
    assert midi_response.content.startswith(b"MThd")


def _fake_midi_storage(monkeypatch):
    """Stand in for the MIDI storage calls; returns the fake bucket's objects."""
    objects: dict[str, bytes] = {}

    def upload_if_absent(bucket, source_path, dest_path, content_type=None):
        if dest_path in objects:
            return False
        objects[dest_path] = Path(source_path).read_bytes()
        return True

    def download(bucket, object_path):
        return objects[object_path]

    monkeypatch.setattr("src.backend.orchestrator.upload_file_if_absent", upload_if_absent)
    monkeypatch.setattr("src.backend.orchestrator.download_bytes", download)
    monkeypatch.setattr(
        "src.backend.orchestrator.delete_blob",
        lambda bucket, object_path: objects.pop(object_path, None),
    )
    return objects


def _publish_stored_instrumental_midi(orchestrator, session_id, job_id):
    """Publish real MIDI the way a job does with storage in use."""
    async def scenario():
        _, publication = await orchestrator._ensure_instrumental_midi_artifacts(
            session_id, score_summary=None, user_id="test-user", job_id=job_id
        )
        assert publication is not None
        paths = orchestrator._finalize_instrumental_midi_files(publication)
        orchestrator._upload_instrumental_midi_files(
            publication, paths, user_id="test-user", session_id=session_id
        )
        await orchestrator._publish_instrumental_midi_session_state(
            session_id, publication, user_id="test-user"
        )
        return publication, paths

    return asyncio.run(scenario())


def _remove_local_midi(publication):
    """Simulate an instance whose disk never had the published MIDI."""
    for key in ("written_path", "expanded_path"):
        publication[key].unlink(missing_ok=True)


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_published_midi_is_stored_under_its_signature(client_with_env, monkeypatch):
    """Both MIDI files go to storage, and the session and job record name them there."""
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    objects = _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)

    publication, paths = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")

    signature = publication["source_signature"]
    prefix = f"sessions/test-user/{session_id}/instrumental-midi/{signature}"
    assert objects[f"{prefix}/written.mid"] == publication["written_path"].read_bytes()
    assert objects[f"{prefix}/expanded.mid"] == publication["expanded_path"].read_bytes()
    # The job record names storage objects, not this container's paths.
    assert paths["originalStoragePath"] == f"{prefix}/written.mid"
    assert paths["expandedStoragePath"] == f"{prefix}/expanded.mid"
    assert "originalPath" not in paths and "expandedPath" not in paths
    files = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))["files"]
    assert files["instrumental_midi_original_storage_path"] == f"{prefix}/written.mid"
    assert files["instrumental_midi_expanded_storage_path"] == f"{prefix}/expanded.mid"


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_another_instance_serves_the_published_midi_from_storage(client_with_env, monkeypatch):
    """An instance without the local files restores them and serves the same bytes."""
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    objects = _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication, paths = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")
    _remove_local_midi(publication)

    written = test_client.get(f"/sessions/{session_id}/instrumental-midi")
    expanded = test_client.get(
        f"/sessions/{session_id}/instrumental-midi", params={"expand_repeats": "true"}
    )

    assert written.status_code == 200
    assert written.content == objects[paths["originalStoragePath"]]
    assert expanded.status_code == 200
    assert expanded.content == objects[paths["expandedStoragePath"]]
    assert publication["written_path"].is_file()
    assert publication["expanded_path"].is_file()


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_midi_published_on_the_synthesis_worker_is_served_from_storage(client_with_env, monkeypatch):
    """The recorded path names the worker's disk; this instance uses its own folder."""
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    objects = _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication, paths = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")
    _remove_local_midi(publication)
    worker_path = (
        f"data/synthesis-worker/sessions/{session_id}/{publication['written_path'].name}"
    )
    asyncio.run(
        app.state.sessions.set_metadata(session_id, "instrumental_midi_original_path", worker_path)
    )

    response = test_client.get(f"/sessions/{session_id}/instrumental-midi")

    assert response.status_code == 200
    assert response.content == objects[paths["originalStoragePath"]]
    assert publication["written_path"].is_file()


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_missing_storage_object_still_returns_404(client_with_env, monkeypatch):
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    objects = _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication, _ = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")
    _remove_local_midi(publication)
    objects.clear()

    response = test_client.get(f"/sessions/{session_id}/instrumental-midi")

    assert response.status_code == 404
    assert response.json()["detail"] == "Instrumental MIDI file not found."


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_another_instance_reuses_stored_midi_instead_of_rebuilding(client_with_env, monkeypatch):
    """A later take on an instance without the files restores, never rebuilds."""
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication, _ = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")
    _remove_local_midi(publication)

    def must_not_rebuild(*args, **kwargs):
        raise AssertionError("published MIDI must be restored, not rebuilt")

    monkeypatch.setattr(
        "src.backend.orchestrator.build_instrumental_performance_midis", must_not_rebuild
    )
    _, next_publication = asyncio.run(
        orchestrator._ensure_instrumental_midi_artifacts(
            session_id, score_summary=None, user_id="test-user", job_id="job-2"
        )
    )

    assert next_publication is None
    assert publication["written_path"].is_file()
    assert publication["expanded_path"].is_file()


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_midi_rollback_deletes_only_storage_objects_this_job_created(
    client_with_env, monkeypatch
):
    """Objects are keyed by content, so a second job for the same content does not own them."""
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    objects = _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    first, first_paths = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")
    stored = set(objects)

    # A second job for identical content finds the objects already there.
    second = {
        key: value
        for key, value in first.items()
        if key not in {"uploaded_storage_paths", "storage_paths", "moved_final_paths"}
    }
    orchestrator._upload_instrumental_midi_files(
        second, {}, user_id="test-user", session_id=session_id
    )
    assert second["uploaded_storage_paths"] == []
    assert second["storage_paths"] == first["storage_paths"]
    orchestrator._cleanup_instrumental_midi_publication(second)
    assert set(objects) == stored

    orchestrator._cleanup_instrumental_midi_publication(first)
    assert objects == {}
    assert first_paths["originalStoragePath"] in stored


@pytest.mark.parametrize("client_with_env", [{"BACKEND_USE_STORAGE": "true"}], indirect=True)
def test_retracting_midi_clears_its_storage_keys(client_with_env, monkeypatch):
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    _fake_midi_storage(monkeypatch)
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication, _ = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")

    asyncio.run(
        orchestrator._retract_instrumental_midi_session_state(
            session_id, publication, user_id="test-user"
        )
    )

    files = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))["files"]
    assert files["instrumental_midi_original_storage_path"] == ""
    assert files["instrumental_midi_expanded_storage_path"] == ""


def test_midi_without_storage_stays_local(client):
    """Local development without storage: no upload, and the job record keeps local paths."""
    test_client, app = client
    orchestrator = app.state.orchestrator
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)

    publication, paths = _publish_stored_instrumental_midi(orchestrator, session_id, "job-1")

    assert "storage_paths" not in publication
    assert paths["originalPath"] == str(publication["written_path"])
    files = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))["files"]
    assert files["instrumental_midi_original_storage_path"] == ""
    response = test_client.get(f"/sessions/{session_id}/instrumental-midi")
    assert response.status_code == 200


def _run_job_whose_midi_upload_fails(app, monkeypatch, *, session_id, job_id, billing_components):
    orchestrator = app.state.orchestrator
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    settled: list[str] = []

    async def fake_midi(session_id_arg, *, score_summary, user_id, job_id):
        return {"performance_midi": {"has_instrumental_parts": True}}, {
            "score_version_no": 1,
            "performance_midi": {"has_instrumental_parts": True},
        }

    async def fake_synthesize(*args, **kwargs):
        return {"duration_seconds": 1.0, "output_path": "out.mp3", "audio_url": "/out.mp3"}

    async def fake_publish(session_id_arg, publication, *, user_id):
        return None

    def failing_upload(publication, paths, *, user_id, session_id):
        raise OSError("storage unavailable")

    def fake_settle(*args, **kwargs):
        settled.append("settled")
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled", actual_credits=1, overdrafted=False
        )

    orchestrator._ensure_instrumental_midi_artifacts = fake_midi
    orchestrator._synthesize = fake_synthesize
    monkeypatch.setattr(orchestrator, "_finalize_instrumental_midi_files", lambda publication: {})
    monkeypatch.setattr(orchestrator, "_upload_instrumental_midi_files", failing_upload)
    monkeypatch.setattr(orchestrator, "_publish_instrumental_midi_session_state", fake_publish)
    monkeypatch.setattr("src.backend.credits.settle_credits_and_complete_job", fake_settle)

    asyncio.run(
        orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
            billing_components=billing_components,
        )
    )
    job = app.state.job_store.get_job_by_id(
        job_id=job_id, user_id="test-user", session_id=session_id,
    )
    return settled, job[1]


def test_midi_upload_failure_fails_a_take_charged_for_instruments(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200

    settled, job = _run_job_whose_midi_upload_fails(
        app, monkeypatch, session_id=session_id, job_id="job-upload-billable",
        billing_components=["vocal", "instrumental"],
    )

    assert settled == []
    assert job["status"] == "failed"


def test_midi_upload_failure_does_not_fail_a_vocal_only_take(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200

    settled, _ = _run_job_whose_midi_upload_fails(
        app, monkeypatch, session_id=session_id, job_id="job-upload-vocal",
        billing_components=["vocal"],
    )

    assert settled == ["settled"]


def test_quote_that_switches_lyric_line_returns_the_new_score(client, monkeypatch):
    """The quote turn is where the score changes, so it must say so.

    Otherwise the UI keeps the previous score until the confirmation turn,
    and only then learns about a change the user made one turn earlier.
    """
    test_client, app = client
    orchestrator = app.state.orchestrator
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    _upload_piano_satb(test_client, session_id)
    publication = _publish_real_instrumental_midi(orchestrator, session_id, "job-soprano")
    before = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    alto_part_id, alto_selection = _alto_lyric_selection(before)
    llm_client = _QuoteThenSynthesizeClient(
        {"part_id": alto_part_id, "voicebank": "Dummy", "lyric_selection": alto_selection}
    )
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(
        f"/sessions/{session_id}/chat", json={"message": "sing the alto part too"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert llm_client.quoted is True
    assert payload["current_score"] == {"version": before["current_score"]["version"] + 1}
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert after["current_score"]["score"]["selected_lyric_selection"] == alto_selection
    assert payload["score_summary"]["performance_midi"] == publication["performance_midi"]


@pytest.mark.parametrize(
    "has_lyric_sources, requested_verse, alternate_selection, expected_reason",
    [
        (True, "1", False, "complex_score_multi_voice_without_derived_target"),
        (True, "1", True, "lyric_selection_requires_reparse_before_preprocess"),
        (False, "1", False, "complex_part_without_lyric_sources"),
        (True, "2", False, "verse_change_requires_repreprocess"),
    ],
)
def test_quote_rejects_complex_raw_part_before_reparse_or_billing(
    client, monkeypatch, has_lyric_sources, requested_verse, alternate_selection,
    expected_reason
):
    test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = _create_session(test_client)
    selected = {"id": "verse-1", "number": "1", "name": "Verse 1"}
    requested = {"id": "alternate-1" if alternate_selection else f"verse-{requested_verse}",
                 "number": requested_verse,
                 "name": f"Verse {requested_verse}"}
    score = {
        "parts": [{"part_id": "Alto", "part_name": "Alto", "notes": []}],
        "score_summary": {"parts": [{"part_id": "Alto"}]},
        "selected_verse_number": "1",
        "selected_lyric_selection": selected,
        "voice_part_signals": {
            "has_lyric_sources": has_lyric_sources,
            "parts": [{"part_index": 0, "part_id": "Alto", "multi_voice_part": True,
                       "missing_lyric_voice_parts": []}],
        },
    }
    summary = {"parts": [{"part_id": "Alto", "lyric_selections": [selected, requested]}],
               "available_verses": ["1", "2"]}
    side_effects = []

    async def forbidden(*args, **kwargs):
        side_effects.append("job_or_reparse")
        raise AssertionError("A rejected quote must not start work or reparse")

    def forbidden_quote(*args, **kwargs):
        side_effects.append("quote")
        raise AssertionError("A rejected quote must not be created")

    async def record_metadata(session_id_arg, key, value):
        side_effects.append((key, value))

    monkeypatch.setattr(orchestrator, "_start_preprocess_job", forbidden)
    monkeypatch.setattr(orchestrator, "_reparse_score", forbidden)
    monkeypatch.setattr(orchestrator._sessions, "set_metadata", record_metadata)
    monkeypatch.setattr("src.backend.credits.create_synthesis_quote", forbidden_quote)
    result = asyncio.run(orchestrator._quote_synthesis(
        ToolCall(name="prepare_synthesis_quote", arguments={
            "part_id": "Alto", "voicebank": "Dummy", "language": "en",
            "lyric_selection": requested,
        }),
        session_id=session_id, user_id="test-user", user_email="test@example.com",
        current_score=score, score_summary=summary,
        selected_explicit_verse_number=requested_verse,
        forced_voicebank_id=None, forced_language=None, expand_repeats=False,
        score_player_takes=None,
    ))

    assert result.action_required_payload["status"] == "action_required"
    assert result.action_required_payload["action"] == "preprocessing_required"
    assert result.action_required_payload["reason"] == expected_reason
    assert "job_or_reparse" not in side_effects
    assert "quote" not in side_effects
    assert ("active_synthesis_quote_id", "") in side_effects
    if not has_lyric_sources:
        assert "no lyrics" in result.action_required_payload["message"]


def test_quote_rejects_raw_part_when_derived_line_exists(client, monkeypatch):
    test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = _create_session(test_client)
    score = {
        "parts": [
            {"part_id": "Alto", "part_name": "Alto", "notes": []},
            {"part_id": "P_DERIVED_ALTO", "part_name": "Alto (Derived)", "notes": []},
        ],
        "score_summary": {"parts": [{"part_id": "Alto"}]},
        "voice_part_transforms": {"alto": {
            "source_part_index": 0,
            "appended_part_ref": {"part_index": 1, "part_id": "P_DERIVED_ALTO",
                                  "part_name": "Alto (Derived)"},
        }},
        "voice_part_signals": {"has_lyric_sources": True, "parts": [
            {"part_index": 0, "part_id": "Alto", "multi_voice_part": True,
             "missing_lyric_voice_parts": []},
        ]},
    }
    summary = {"parts": [{"part_id": "Alto"}, {"part_id": "P_DERIVED_ALTO"}]}

    async def record_metadata(*args):
        pass

    monkeypatch.setattr(orchestrator._sessions, "set_metadata", record_metadata)
    result = asyncio.run(orchestrator._quote_synthesis(
        ToolCall(name="prepare_synthesis_quote", arguments={"part_id": "Alto"}),
        session_id=session_id, user_id="test-user", user_email="test@example.com",
        current_score=score, score_summary=summary,
        selected_explicit_verse_number=None, forced_voicebank_id=None,
        forced_language=None, expand_repeats=False, score_player_takes=None,
    ))
    assert result.action_required_payload["reason"] == "preprocessed_score_without_derived_target_selection"
    assert result.action_required_payload["diagnostics"]["suggested_derived_targets_for_input_part"]


def test_default_model_quote_attempt_does_not_start_line_preparation(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    score = copy.deepcopy(snapshot["current_score"]["score"])
    score["parts"][0].update(part_id="Alto", part_name="Alto")
    score["selected_verse_number"] = "1"
    selection = {"id": "verse-1", "number": "1", "name": "Verse 1"}
    score["selected_lyric_selection"] = selection
    score["voice_part_signals"] = {"has_lyric_sources": True, "parts": [
        {"part_index": 0, "part_id": "Alto", "multi_voice_part": True,
         "missing_lyric_voice_parts": []},
    ]}
    summary = {"parts": [{"part_id": "Alto", "part_index": 0,
                          "lyric_selections": [selection]}],
               "available_verses": ["1"]}
    score["score_summary"] = summary
    asyncio.run(app.state.sessions.set_score(session_id, score, summary=summary))
    tool_results = []

    class QuoteAttemptClient:
        def generate(self, prompt_bundle, history, *, role=None, **kwargs):
            last = history[-1].get("content", "") if history else ""
            if isinstance(last, str) and last.startswith(TOOL_RESULT_PREFIX):
                tool_results.append(last)
                return json.dumps({"tool_calls": [],
                                   "final_message": "This line needs preparation.",
                                   "include_score": False})
            return json.dumps({"tool_calls": [{"name": "prepare_synthesis_quote",
                                               "arguments": {
                                                   "part_id": "Alto", "voicebank": "Dummy",
                                                   "language": "en",
                                                   "lyric_selection": selection,
                                               }}],
                               "final_message": "Preparing the quote.",
                               "include_score": False})

    async def forbidden_job(*args, **kwargs):
        raise AssertionError("The quote call must not become a handoff")

    def forbidden_quote(*args, **kwargs):
        raise AssertionError("The complex raw part must not be quoted")

    app.state.llm_client = QuoteAttemptClient()
    app.state.orchestrator._llm_client = app.state.llm_client
    monkeypatch.setattr(app.state.orchestrator, "_start_preprocess_job", forbidden_job)
    monkeypatch.setattr("src.backend.credits.create_synthesis_quote", forbidden_quote)
    response = test_client.post(f"/sessions/{session_id}/chat",
                                json={"message": "sing Alto verse 1"})
    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert any('"action": "preprocessing_required"' in item for item in tool_results)
    assert not any('"status": "quote_ready"' in item for item in tool_results)


def test_no_lyric_sources_cannot_start_line_preparation_job(client):
    _, app = client
    result = asyncio.run(app.state.orchestrator._start_preprocess_job(
        "session-1",
        {"voice_part_signals": {"has_lyric_sources": False}},
        [],
        initial_message="Preparing the line.", initial_thought_summary="",
        user_id="test-user", user_email="test@example.com",
    ))
    assert result["type"] == "chat_text"
    assert result["action_required"]["action"] == "lyrics_required_for_line_preparation"
    assert "progress_url" not in result


def test_model_handoff_without_lyric_sources_does_not_queue_job(client):
    test_client, app = client
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id).status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    score = copy.deepcopy(snapshot["current_score"]["score"])
    score["voice_part_signals"]["has_lyric_sources"] = False
    asyncio.run(app.state.sessions.set_score(session_id, score))
    llm_client = StaticLlmClient(_preprocess_workflow_response(part_id="P1"))
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client

    response = test_client.post(f"/sessions/{session_id}/chat",
                                json={"message": "split this part"})
    assert response.status_code == 200
    assert response.json()["type"] == "chat_text"
    assert response.json()["action_required"]["action"] == "lyrics_required_for_line_preparation"
    after = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert after["current_job_id"] is None
    assert "no lyrics" in after["history"][-1]["content"]


@pytest.mark.parametrize("derived", [False, True])
def test_quote_allows_simple_or_reviewed_derived_target(client, derived):
    test_client, app = client
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id, content=VERSED_SCORE_XML).status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    score = copy.deepcopy(snapshot["current_score"]["score"])
    summary = copy.deepcopy(snapshot["score_summary"])
    target = summary["parts"][0]
    selection = next(item for item in target["lyric_selections"] if item["number"] == "1")
    selection = {key: selection[key] for key in ("id", "number", "name")}
    if derived:
        derived_part = copy.deepcopy(score["parts"][0])
        derived_part["part_id"] = "P_DERIVED_SOLO"
        derived_part["part_name"] = "Solo (Derived)"
        score["parts"].append(derived_part)
        derived_summary = copy.deepcopy(target)
        derived_summary["part_id"] = "P_DERIVED_SOLO"
        derived_summary["part_index"] = 1
        summary["parts"].append(derived_summary)
        score["voice_part_transforms"] = {"solo": {
            "source_part_index": 0,
            "appended_part_ref": {"part_index": 1, "part_id": "P_DERIVED_SOLO",
                                  "part_name": "Solo (Derived)"},
        }}
        target = derived_summary
    score["selected_lyric_selection"] = selection
    asyncio.run(app.state.sessions.set_score(session_id, score, summary=summary))

    result = asyncio.run(app.state.orchestrator._quote_synthesis(
        ToolCall(name="prepare_synthesis_quote", arguments={
            "part_id": target["part_id"], "voicebank": "Dummy", "language": "en",
            "lyric_selection": selection,
        }),
        session_id=session_id, user_id="test-user", user_email="test@example.com",
        current_score=score, score_summary=summary,
        selected_explicit_verse_number="1", forced_voicebank_id=None,
        forced_language=None, expand_repeats=False, score_player_takes=None,
    ))
    assert json.loads(result.followup_prompt)["status"] == "quote_ready"
    assert result.action_required_payload is None


def test_synthetic_two_voice_score_requires_handoff_then_quotes_derived_line(
    client, monkeypatch
):
    test_client, app = client
    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    assert _upload_score(test_client, session_id,
                         content=SYNTHETIC_TWO_VOICE_XML).status_code == 200
    snapshot = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    score = copy.deepcopy(snapshot["current_score"]["score"])
    summary = copy.deepcopy(snapshot["score_summary"])
    target = summary["parts"][0]
    selection = target["lyric_selections"][0]
    selection = {key: selection[key] for key in ("id", "number", "name")}
    assert score["voice_part_signals"]["has_lyric_sources"] is True
    assert score["voice_part_signals"]["parts"][0]["multi_voice_part"] is True

    started = []

    async def fake_start_job(*args, **kwargs):
        started.append(kwargs["planning_context"])
        return {"type": "chat_progress", "message": "Preparing the line.",
                "progress_url": "/jobs/preprocess-smoke"}

    monkeypatch.setattr(app.state.orchestrator, "_start_preprocess_job", fake_start_job)
    handoff = StaticLlmClient(_preprocess_workflow_response(
        part_id=target["part_id"], verse_number="1"
    ))
    app.state.llm_client = handoff
    app.state.orchestrator._llm_client = handoff
    response = test_client.post(f"/sessions/{session_id}/chat",
                                json={"message": "sing Alto verse 1"})
    assert response.status_code == 200
    assert response.json()["type"] == "chat_progress"
    assert len(started) == 1
    assert started[0]["target"]["part_id"] == target["part_id"]
    assert started[0]["target"]["verse_number"] == "1"

    raw_quote = asyncio.run(app.state.orchestrator._quote_synthesis(
        ToolCall(name="prepare_synthesis_quote", arguments={
            "part_id": target["part_id"], "voicebank": "Dummy", "language": "en",
            "lyric_selection": selection,
        }),
        session_id=session_id, user_id="test-user", user_email="test@example.com",
        current_score=score, score_summary=summary,
        selected_explicit_verse_number="1", forced_voicebank_id=None,
        forced_language=None, expand_repeats=False, score_player_takes=None,
    ))
    assert raw_quote.action_required_payload["action"] == "preprocessing_required"
    assert len(started) == 1

    derived_part = copy.deepcopy(score["parts"][0])
    derived_part.update(part_id="P_DERIVED_ALTO", part_name="Alto (Derived)")
    score["parts"].append(derived_part)
    derived_summary = copy.deepcopy(target)
    derived_summary.update(part_id="P_DERIVED_ALTO", part_index=1)
    summary["parts"].append(derived_summary)
    score["voice_part_transforms"] = {"alto": {
        "source_part_index": 0,
        "appended_part_ref": {"part_index": 1, "part_id": "P_DERIVED_ALTO",
                              "part_name": "Alto (Derived)"},
    }}
    score["selected_lyric_selection"] = selection
    asyncio.run(app.state.sessions.set_score(session_id, score, summary=summary))
    derived_quote = asyncio.run(app.state.orchestrator._quote_synthesis(
        ToolCall(name="prepare_synthesis_quote", arguments={
            "part_id": "P_DERIVED_ALTO", "voicebank": "Dummy", "language": "en",
            "lyric_selection": selection,
        }),
        session_id=session_id, user_id="test-user", user_email="test@example.com",
        current_score=score, score_summary=summary,
        selected_explicit_verse_number="1", forced_voicebank_id=None,
        forced_language=None, expand_repeats=False, score_player_takes=None,
    ))
    assert json.loads(derived_quote.followup_prompt)["status"] == "quote_ready"


def test_midi_source_signature_follows_what_the_midi_is_built_from(tmp_path):
    from src.musicxml.instrument_programs import FLUIDR3_SOUNDFONT_ID

    musicxml = tmp_path / "input.xml"
    musicxml.write_bytes(_PIANO_SATB_FIXTURE.read_bytes())
    summary = {"parts": [{"instruments": [{"score_instrument_id": "P1-I1"}]}]}
    base = instrumental_midi_source_signature("score-a", musicxml, summary)

    assert instrumental_midi_source_signature("score-a", musicxml, summary) == base
    # A selection-only change leaves every input untouched.
    assert instrumental_midi_source_signature(
        "score-a", musicxml, {**summary, "selected_verse_number": "2"}
    ) == base
    assert instrumental_midi_source_signature("score-b", musicxml, summary) != base
    with_preset = {
        "parts": [{"instruments": [{
            "score_instrument_id": "P1-I1",
            "playback_preset": {
                "soundfont_id": FLUIDR3_SOUNDFONT_ID, "bank": 0, "program": 40, "kind": "melodic",
            },
        }]}]
    }
    assert instrumental_midi_source_signature("score-a", musicxml, with_preset) != base
    musicxml.write_bytes(musicxml.read_bytes().replace(b"<step>C</step>", b"<step>D</step>", 1))
    assert instrumental_midi_source_signature("score-a", musicxml, summary) != base


def test_midi_source_signature_ignores_vocal_edits_when_parts_have_signatures(tmp_path):
    """Only the instrumental parts' music and the shared timing rebuild the MIDI."""
    musicxml = tmp_path / "input.xml"
    musicxml.write_bytes(_PIANO_SATB_FIXTURE.read_bytes())

    def summary(*, vocal="v1", piano="p1", candidate="c1", timing="t1"):
        return {
            "timing_signature": timing,
            "parts": [
                {"part_signature": vocal, "instruments": [{"score_instrument_id": "P1-I1"}]},
                {"part_signature": piano, "instruments": [
                    {"score_instrument_id": "P2-I1", "eligible_for_instrumental_midi": True},
                ]},
                {"part_signature": candidate, "instruments": [
                    {"score_instrument_id": "P3:default", "instrumental_candidate": True},
                ]},
            ],
        }

    base = instrumental_midi_source_signature("score-a", musicxml, summary())
    # A vocal edit, even one that rewrites the MusicXML file, keeps the MIDI.
    musicxml.write_bytes(musicxml.read_bytes().replace(b"<step>C</step>", b"<step>D</step>", 1))
    assert instrumental_midi_source_signature("score-a", musicxml, summary(vocal="v2")) == base
    assert instrumental_midi_source_signature("score-a", musicxml, summary(piano="p2")) != base
    assert instrumental_midi_source_signature("score-a", musicxml, summary(candidate="c2")) != base
    assert instrumental_midi_source_signature("score-a", musicxml, summary(timing="t2")) != base


def test_only_drums_without_numbers_get_a_new_midi_signature(tmp_path):
    """Their old MIDI stays this score's until it is remade. Every other score's is untouched."""
    musicxml = tmp_path / "input.xml"
    musicxml.write_bytes(_PIANO_SATB_FIXTURE.read_bytes())

    def signatures(**instrument):
        summary = {"parts": [{"instruments": [{"score_instrument_id": "P1-I1", **instrument}]}]}
        return [
            instrumental_midi_source_signature("score-a", musicxml, summary, staff_drums=staff_drums)
            for staff_drums in (True, False)
        ]

    for unaffected in (
        {"is_percussion": False, "midi_unpitched_notes": []},
        {"is_percussion": True, "midi_unpitched_notes": [36]},
    ):
        new, old = signatures(**unaffected)
        assert new == old

    new, old = signatures(is_percussion=True, midi_unpitched_notes=[])
    assert new != old

    async def signature(*, staff_drums=True):
        return new if staff_drums else old

    for published, matches in ((new, True), (old, True), ("another", False)):
        assert asyncio.run(published_midi_matches(signature, published)) is matches


_DRUMS_WITHOUT_NUMBERS = b"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0"><part-list>
<score-part id="P1"><part-name>Soprano</part-name></score-part>
<score-part id="P2"><part-name>Drum kit</part-name>
<score-instrument id="P2-I1"><instrument-name>Drum kit</instrument-name></score-instrument>
<midi-instrument id="P2-I1"><midi-channel>10</midi-channel><midi-program>1</midi-program></midi-instrument>
</score-part></part-list>
<part id="P1"><measure number="1"><attributes><divisions>1</divisions>
<time><beats>2</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>
<note><pitch><step>C</step><octave>5</octave></pitch><duration>2</duration><type>half</type>
<lyric><syllabic>single</syllabic><text>La</text></lyric></note></measure></part>
<part id="P2"><measure number="1"><attributes><divisions>1</divisions>
<time><beats>2</beats><beat-type>4</beat-type></time><clef><sign>percussion</sign></clef></attributes>
<note><unpitched><display-step>F</display-step><display-octave>4</display-octave></unpitched>
<duration>1</duration><type>quarter</type></note>
<note><unpitched><display-step>C</display-step><display-octave>5</display-octave></unpitched>
<duration>1</duration><type>quarter</type></note></measure></part></score-partwise>"""


def _midi_notes(content):
    import mido

    return [
        message.note for track in mido.MidiFile(file=io.BytesIO(content)).tracks for message in track
        if message.type == "note_on" and message.velocity
    ]


def _song_with_one_note_drums(test_client, app, monkeypatch):
    """A Song sung before drums were read from the staff. Returns its id and the builds from then on."""
    from src.backend import instrumental_midi_files, orchestrator as orchestrator_module
    from src.musicxml import performance_midi

    _use_real_score_parsing(app)
    session_id = _create_session(test_client)
    response = test_client.post(
        f"/sessions/{session_id}/upload",
        files={"file": ("score.xml", _DRUMS_WITHOUT_NUMBERS, "application/xml")},
    )
    assert response.status_code == 200
    with monkeypatch.context() as before:
        before.setattr(instrumental_midi_files, "has_drums_without_numbers", lambda summary: False)
        before.setattr(performance_midi, "_unpitched_midi_pitches_by_part", lambda *args: {})
        _publish_real_instrumental_midi(app.state.orchestrator, session_id, "job-1")
    builds = []
    build = orchestrator_module.build_instrumental_performance_midis
    monkeypatch.setattr(
        orchestrator_module, "build_instrumental_performance_midis",
        lambda *args, **kwargs: builds.append(1) or build(*args, **kwargs),
    )
    return session_id, builds


def test_opening_a_song_remakes_drums_without_numbers_once(client, monkeypatch):
    test_client, app = client
    session_id, builds = _song_with_one_note_drums(test_client, app, monkeypatch)

    for expand_repeats in ("false", "true", "false"):
        response = test_client.get(
            f"/sessions/{session_id}/instrumental-midi", params={"expand_repeats": expand_repeats}
        )
        assert response.status_code == 200
        assert _midi_notes(response.content) == [36, 38]
    assert builds == [1]


def test_a_request_that_started_before_the_remake_gets_the_new_drums(client, monkeypatch):
    test_client, app = client
    session_id, builds = _song_with_one_note_drums(test_client, app, monkeypatch)
    orchestrator = app.state.orchestrator
    early = asyncio.run(app.state.sessions.get_snapshot(session_id, "test-user"))
    assert test_client.get(f"/sessions/{session_id}/instrumental-midi").status_code == 200

    late = asyncio.run(orchestrator.remake_drum_midi(session_id, early, user_id="test-user"))

    assert late["files"]["instrumental_midi_source_signature"] != (
        early["files"]["instrumental_midi_source_signature"])
    assert builds == [1]


@pytest.mark.parametrize("reason", ["work is running", "the remake fails"])
def test_a_song_keeps_its_old_drums_when_they_cannot_be_remade(client, monkeypatch, reason):
    from src.backend import main, orchestrator as orchestrator_module

    test_client, app = client
    session_id, builds = _song_with_one_note_drums(test_client, app, monkeypatch)
    if reason == "work is running":
        monkeypatch.setattr(main, "_song_work_running", lambda *args: True)
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("no MIDI")

        monkeypatch.setattr(orchestrator_module, "build_instrumental_performance_midis", fail)

    response = test_client.get(f"/sessions/{session_id}/instrumental-midi")

    assert response.status_code == 200
    notes = _midi_notes(response.content)
    assert len(notes) == 2 and len(set(notes)) == 1
    assert builds == []


def test_opening_a_song_never_makes_instruments_nobody_paid_for(client, monkeypatch):
    """MIDI of another score, or none at all, is not a reason to make this one's."""
    test_client, app = client
    session_id, builds = _song_with_one_note_drums(test_client, app, monkeypatch)
    for published in ("another-score", ""):
        asyncio.run(app.state.sessions.set_metadata(
            session_id, "instrumental_midi_source_signature", published))
        assert test_client.get(f"/sessions/{session_id}/instrumental-midi").status_code == 404
    assert builds == []


def test_midi_preparation_failure_still_sings_an_acappella_score(client):
    """A score with no eligible instrumentals reserves vocal only.

    Nothing instrumental is billable, so MIDI trouble must never stop the
    vocal render; the user uploaded a song to sing.
    """
    _, app = client

    calls = _run_job_with_failing_midi_preparation(
        app,
        session_id="session-acappella-midi",
        job_id="job-acappella-midi",
        billing_components=["vocal"],
    )

    assert calls.get("synthesized") is True
    job = app.state.job_store.get_job_by_id(
        job_id="job-acappella-midi", user_id="test-user",
        session_id="session-acappella-midi",
    )
    assert job is not None
    assert job[1]["status"] == "completed"


def test_midi_preparation_failure_fails_a_combined_job_before_vocal_work(client):
    """A combined job reserved an instrumental fee, so its artifacts must exist.

    Failing before any vocal work keeps the invariant that nobody is charged
    for instrumentals that were never produced.
    """
    _, app = client

    calls = _run_job_with_failing_midi_preparation(
        app,
        session_id="session-combined-midi",
        job_id="job-combined-midi",
        billing_components=["vocal", "instrumental"],
    )

    assert "synthesized" not in calls
    job = app.state.job_store.get_job_by_id(
        job_id="job-combined-midi", user_id="test-user",
        session_id="session-combined-midi",
    )
    assert job is not None
    assert job[1]["status"] == "failed"


def test_a_second_synthesis_in_a_session_runs_alongside_the_first(client, monkeypatch):
    """A new take no longer cancels a running one: each was confirmed and quoted."""
    _test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id

    async def scenario():
        started = {"replacement-task-a": asyncio.Event(), "replacement-task-b": asyncio.Event()}
        stopped = {"replacement-task-a": asyncio.Event(), "replacement-task-b": asyncio.Event()}

        async def fake_voicebank_metadata(_arguments):
            return {}

        async def fake_capture_job_input(_session_id, _user_id, job_id):
            return f"sessions/{session_id}/jobs/{job_id}/input.xml", None, {}

        async def fake_run_synthesis_job(_session_id, _score, _arguments, job_id, *_args, **_kwargs):
            started[job_id].set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped[job_id].set()

        monkeypatch.setattr(
            orchestrator,
            "_build_synthesis_voicebank_metadata",
            fake_voicebank_metadata,
        )
        monkeypatch.setattr(
            orchestrator,
            "_build_synthesis_audio_track_metadata",
            lambda _score, _arguments, **_kwargs: {},
        )
        monkeypatch.setattr(orchestrator, "_capture_job_input", fake_capture_job_input)
        monkeypatch.setattr(orchestrator, "_run_synthesis_job", fake_run_synthesis_job)

        first = await orchestrator._start_synthesis_job(
            session_id, {}, {}, user_id="test-user", job_id="replacement-task-a"
        )
        await started["replacement-task-a"].wait()
        second = await orchestrator._start_synthesis_job(
            session_id, {}, {}, user_id="test-user", job_id="replacement-task-b"
        )
        await started["replacement-task-b"].wait()
        await asyncio.sleep(0)

        # Both keep running, tracked by job.
        assert not first.synthesis_task.done()
        assert orchestrator._synthesis_tasks["replacement-task-a"] is first.synthesis_task
        assert orchestrator._synthesis_tasks["replacement-task-b"] is second.synthesis_task
        snapshot = await app.state.sessions.get_snapshot(session_id, "test-user")
        assert snapshot["current_job_id"] == "replacement-task-b"

        # Shutdown still stops every tracked job.
        assert await orchestrator.shutdown_tasks(time.monotonic() + 1.0)
        assert first.synthesis_task.cancelled() and second.synthesis_task.cancelled()
        assert stopped["replacement-task-a"].is_set() and stopped["replacement-task-b"].is_set()

    asyncio.run(scenario())


def test_failed_release_during_worker_stop_makes_shutdown_incomplete(
    client, monkeypatch, caplog,
):
    _, app = client
    orchestrator = app.state.orchestrator
    session_id = "session-worker-stop-release-failure"
    job_id = "job-worker-stop-release-failure"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 1)
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda *args, **kwargs: ReleaseCreditsResult(status="infra_error"),
    )
    monkeypatch.setattr(
        "src.backend.credits.mark_reservation_reconciliation_required",
        lambda *args, **kwargs: True,
    )

    async def scenario():
        loop = asyncio.get_running_loop()
        synthesis_started = asyncio.Event()
        worker_stopped = asyncio.Event()
        allow_stop_return = threading.Event()

        async def synthesize(*args, **kwargs):
            synthesis_started.set()
            await worker_stopped.wait()
            raise McpShuttingDownError("MCP worker stopped")

        class Router:
            def begin_shutdown(self, *, deadline):
                assert orchestrator._shutdown_deadline == deadline

            def stop(self, *, deadline):
                loop.call_soon_threadsafe(worker_stopped.set)
                assert allow_stop_return.wait(3.0)

        monkeypatch.setattr(orchestrator, "_synthesize", synthesize)
        coordinator = ShutdownCoordinator(
            router=Router(), orchestrator=orchestrator,
            export_tasks={}, settings=app.state.settings,
        )
        task = asyncio.create_task(orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user", input_path=None,
            storage_input_path=None, job_input_storage_path=None,
            output_storage_path=None,
        ))
        orchestrator._synthesis_tasks[session_id] = task
        task.add_done_callback(lambda _: orchestrator._synthesis_tasks.pop(session_id, None))
        try:
            await asyncio.wait_for(synthesis_started.wait(), 2.0)
            deadline = coordinator.request_shutdown(serving=False)
            assert coordinator.request_shutdown(serving=False) == deadline
            await asyncio.wait_for(task, 2.0)
            assert job_id in orchestrator._shutdown_finalization_failures
            assert not orchestrator._billing_finalization_tasks
            assert not allow_stop_return.is_set()
            allow_stop_return.set()
            await asyncio.wait_for(coordinator.finish(), 2.0)
            assert "backend_shutdown_incomplete" in caplog.text
            assert "backend_shutdown_complete" not in caplog.text
        finally:
            allow_stop_return.set()
            await asyncio.gather(task, return_exceptions=True)
            await coordinator.finish()
            coordinator.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("stop_during_render", [False, True])
def test_action_required_publishes_readable_message_with_terminal_status(
    client, monkeypatch, stop_during_render,
):
    test_client, app = client
    orchestrator = app.state.orchestrator
    session_id = _create_session(test_client)
    job_id = "job-action-required-message-publication"
    raw_message = "phoneme count exceeds available anchor frames"
    readable_message = "Please simplify the lyrics or give them more note time."
    payload = {"action": "infeasible_anchor_budget", "message": raw_message}
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued",
    )
    releases = []

    def release(uid, released_job_id, *, terminal_job_fields):
        releases.append(dict(terminal_job_fields))
        app.state.job_store.update_job(released_job_id, **terminal_job_fields)
        return ReleaseCreditsResult(status="released")

    async def scenario():
        renderer_started = asyncio.Event()
        allow_render = asyncio.Event()
        renderer_stopped = asyncio.Event()

        async def synthesize(*args, **kwargs):
            raise SynthesisActionRequired(payload)

        async def render(*args, **kwargs):
            renderer_started.set()
            try:
                await allow_render.wait()
                return readable_message
            finally:
                renderer_stopped.set()

        monkeypatch.setattr(orchestrator, "_synthesize", synthesize)
        monkeypatch.setattr(orchestrator, "_render_synthesis_action_required_message", render)
        monkeypatch.setattr("src.backend.credits.release_credits", release)
        task = asyncio.create_task(orchestrator._run_synthesis_job(
            session_id, {}, {}, job_id, "test-user", input_path=None,
            storage_input_path=None, job_input_storage_path=None,
            output_storage_path=None,
        ))
        orchestrator._synthesis_tasks[session_id] = task
        try:
            await asyncio.wait_for(renderer_started.wait(), 2.0)
            response = test_client.get(f"/sessions/{session_id}/progress?job_id={job_id}")
            assert response.status_code == 200
            assert response.json()["status"] == "running"
            assert releases == []
            if stop_during_render:
                assert await orchestrator.shutdown_tasks(time.monotonic() + 2.0)
                assert task.cancelled()
            else:
                allow_render.set()
                await asyncio.wait_for(task, 2.0)
            assert renderer_stopped.is_set()
        finally:
            allow_render.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    expected = (
        backend_message("job.synthesis_action_required")
        if stop_during_render else readable_message
    )
    response = test_client.get(f"/sessions/{session_id}/progress?job_id={job_id}")
    assert response.json()["status"] == "action_required"
    assert response.json()["message"] == expected
    assert len(releases) == 1
    assert releases[0]["message"] == expected
    assert releases[0]["actionRequired"] == payload
    assert not orchestrator._billing_finalization_tasks


def test_synthesize_action_required_marks_job_action_required_not_failed(
    client, monkeypatch, caplog
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-synthesize-action-required"
    release_calls = {"count": 0}

    def fake_release(_user_id, released_job_id, *, terminal_job_fields=None):
        release_calls["count"] += 1
        if terminal_job_fields:
            app.state.job_store.update_job(
                released_job_id,
                **terminal_job_fields,
            )
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", fake_release)

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    action_required = {
        "status": "action_required",
        "action": "infeasible_anchor_budget",
        "message": (
            "Timing allocation is infeasible for at least one lyric group "
            "(phoneme count exceeds available anchor frames)."
        ),
        "diagnostics": {"lyric_group_index": 2},
    }
    llm_message = (
        "I couldn't fit all of the lyrics into the available note timing. "
        "Please simplify that lyric passage or adjust the notes, then try again."
    )

    class ActionRequiredParaphraseClient:
        def __init__(self):
            self.last_internal_prompt = ""

        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            self.last_internal_prompt = history[-1].get("content", "")
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": llm_message,
                    "include_score": False,
                }
            )

    def call_tool(name, arguments):
        if name == "synthesize":
            return action_required
        raise AssertionError(f"Unexpected tool call: {name}")

    llm_client = ActionRequiredParaphraseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    app.state.router.call_tool = call_tool
    caplog.set_level("ERROR")

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {"parts": []},
            {"voicebank": "Dummy", "part_index": 0},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    latest = app.state.job_store.get_job_by_id(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
    )
    assert latest is not None
    _, job_data = latest
    assert job_data["status"] == "action_required"
    assert job_data["step"] == "action_required"
    assert job_data["message"] == llm_message
    assert job_data["actionRequired"] == action_required
    assert "errorMessage" not in job_data
    assert release_calls["count"] == 1
    assert not any("synthesis_failed" in record.message for record in caplog.records)
    assert llm_client.last_internal_prompt.startswith(
        "Interpret output and respond: <TOOL_OUTPUT_INTERNAL_v1>"
    )
    assert "No tools will be executed from this response" in llm_client.last_internal_prompt
    assert action_required["message"] in llm_client.last_internal_prompt

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "action_required"
    assert payload["message"] == llm_message
    assert payload["action_required"] == action_required
    assert "audio_url" not in payload


@pytest.mark.parametrize(
    "scenario", ["recovered", "never_complies", "no_turn_budget", "session_unavailable"]
)
def test_synthesize_action_required_message_renderer_rejects_llm_tool_calls(
    client, monkeypatch, caplog, scenario
):
    test_client, app = client
    session_id = _create_session(test_client)
    # The session's owner depends on the test environment.
    owner = app.state.sessions._sessions[session_id].user_id or "test-user"
    job_id = "job-synthesize-action-required-message-only"
    release_calls = {"count": 0}

    def fake_release(_user_id, released_job_id, *, terminal_job_fields=None):
        release_calls["count"] += 1
        if terminal_job_fields:
            app.state.job_store.update_job(
                released_job_id,
                **terminal_job_fields,
            )
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", fake_release)

    app.state.job_store.create_job(
        job_id=job_id,
        user_id=owner,
        session_id=session_id,
        status="queued",
    )

    action_required = {
        "status": "action_required",
        "action": "unsupported_lyric_language",
        "code": "unsupported_lyric_language",
        "reason": "non_latin_lyrics_for_english_g2p",
        "message": "Token 'Прийдіте' contains non-Latin text.",
        "diagnostics": {
            "token": "Прийдіте",
            "unsupported_script": "Cyrillic",
            "part_index": 2,
        },
    }
    # Honest prose, but it comes with a tool call that would never run.
    offer_with_tool_call = json.dumps(
        {
            "tool_calls": [
                {
                    "name": "add_solfege_lyric_verse",
                    "arguments": {"part_index": 2},
                }
            ],
            "final_message": "I'm adding a generated solfege verse now.",
            "include_score": False,
        }
    )
    llm_message = (
        "I can't sing these Cyrillic lyrics with the current pronunciation engine. "
        "You can ask me to add a generated solfege verse."
    )
    prose_reply = json.dumps(
        {"tool_calls": [], "final_message": llm_message, "include_score": False}
    )

    class ScriptedActionRequiredClient:
        def __init__(self):
            self.histories = []
            self.prompt_texts = []

        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            self.prompt_texts.append(prompt_bundle.full_prompt_text)
            self.histories.append(list(history))
            if scenario in {"recovered", "session_unavailable"} and (
                scenario == "session_unavailable" or len(self.histories) > 1
            ):
                return prose_reply
            return offer_with_tool_call

    def call_tool(name, arguments):
        if name == "synthesize":
            return action_required
        raise AssertionError(f"Unexpected tool call: {name}")

    llm_client = ScriptedActionRequiredClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    app.state.router.call_tool = call_tool
    if scenario == "session_unavailable":
        async def unavailable_snapshot(*args, **kwargs):
            raise RuntimeError("Firestore unavailable")

        monkeypatch.setattr(app.state.sessions, "get_snapshot", unavailable_snapshot)
    caplog.set_level("INFO")

    async def run_job():
        if scenario != "no_turn_budget":
            # A synthesis job runs inside the chat turn that started it.
            _llm_turn_budget.set(
                _LlmTurnBudget(reference="test", started_at=time.monotonic())
            )
        await app.state.orchestrator._run_synthesis_job(
            session_id,
            {"parts": []},
            {"voicebank": "Dummy", "part_index": 0},
            job_id,
            owner,
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )

    asyncio.run(run_job())

    latest = app.state.job_store.get_job_by_id(
        job_id=job_id,
        user_id=owner,
        session_id=session_id,
    )
    assert latest is not None
    _, job_data = latest
    assert job_data["status"] == "action_required"
    assert job_data["actionRequired"] == action_required
    assert release_calls["count"] == 1
    # The text of a reply that called a tool is never shown.
    assert job_data["message"] != "I'm adding a generated solfege verse now."
    rejections = [r for r in caplog.records if "llm_message_only_rejected" in r.message]
    if scenario == "recovered":
        assert job_data["message"] == llm_message
        assert len(llm_client.histories) == 2
        assert len(rejections) == 1
        rejection = _message_only_payload(llm_client.histories[1][-1]["content"])
        assert rejection["rejected_tool_calls"] == ["add_solfege_lyric_verse"]
        assert any("llm_message_only_recovered" in r.message for r in caplog.records)
        assert "No tools will be executed from this response" in llm_client.histories[0][-1]["content"]
        assert '"name": "add_solfege_lyric_verse"' not in llm_client.prompt_texts[0]
    elif scenario == "never_complies":
        assert job_data["message"] == backend_message("job.synthesis_action_required")
        assert len(llm_client.histories) == LLM_CALLS_PER_TURN_LIMIT
        assert len(rejections) == LLM_CALLS_PER_TURN_LIMIT
    elif scenario == "no_turn_budget":
        # Nothing would end a retry loop, so the reply is rejected once.
        assert job_data["message"] == backend_message("job.synthesis_action_required")
        assert len(llm_client.histories) == 1
        assert len(rejections) == 1
    else:
        # Without the session, the reply is rendered from the payload alone.
        assert job_data["message"] == llm_message
        [history] = llm_client.histories
        assert len(history) == 1
        assert "Message-only payload:" in history[0]["content"]
        assert any(
            "llm_message_only_minimal_context reason=snapshot_unavailable" in r.message
            for r in caplog.records
        )

    if scenario == "session_unavailable":
        return
    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "action_required"
    assert payload["message"] == job_data["message"]
    assert payload["action_required"] == action_required
    assert "audio_url" not in payload


def test_a_preprocess_job_cancelled_by_shutdown_is_marked_failed(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    orchestrator = app.state.orchestrator
    job_id = "job-preprocess-interrupted"
    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def no_credit_context(user_id):
        return None

    monkeypatch.setattr(orchestrator, "_get_current_credit_availability", no_credit_context)

    async def scenario():
        workflow_started = asyncio.Event()

        async def workflow_waiting_on_the_llm(*args, **kwargs):
            workflow_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(orchestrator, "_run_llm_tool_workflow", workflow_waiting_on_the_llm)
        task = asyncio.create_task(
            orchestrator._run_preprocess_job(
                session_id,
                {"parts": []},
                [ToolCall(name="preprocess_voice_parts", arguments={})],
                job_id,
                # The session's owner depends on the test environment.
                None,
                "test@example.com",
                initial_message="Preparing the Alto part.",
                initial_thought_summary="",
            )
        )
        orchestrator._preprocess_tasks[session_id] = task
        started = asyncio.create_task(workflow_started.wait())
        await asyncio.wait({started, task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if not started.done():
            started.cancel()
            job = app.state.job_store.get_job_by_id(
                job_id=job_id, user_id="test-user", session_id=session_id
            )
            pytest.fail(f"The job ended before its workflow started: {job}")
        complete = await orchestrator.shutdown_tasks(time.monotonic() + 5)
        assert complete is True
        assert task.cancelled()

    asyncio.run(scenario())

    latest = app.state.job_store.get_job_by_id(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
    )
    assert latest is not None
    _, job_data = latest
    assert job_data["status"] == "failed"
    assert job_data["error"] == "interrupted"
    assert job_data["message"] == backend_message("job.preprocess_interrupted")
    assert job_data["progress"] == 1.0


def test_an_interrupted_preprocess_job_released_for_retry_is_not_marked_failed(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    orchestrator = app.state.orchestrator
    job_id = "job-preprocess-released"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )

    async def no_credit_context(user_id):
        return None

    monkeypatch.setattr(orchestrator, "_get_current_credit_availability", no_credit_context)
    released = []

    async def release_for_retry():
        released.append(job_id)
        return True

    async def scenario():
        workflow_started = asyncio.Event()

        async def workflow_waiting_on_the_llm(*args, **kwargs):
            workflow_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(orchestrator, "_run_llm_tool_workflow", workflow_waiting_on_the_llm)
        task = asyncio.create_task(
            orchestrator._run_preprocess_job(
                session_id,
                {"parts": []},
                [ToolCall(name="preprocess_voice_parts", arguments={})],
                job_id,
                None,
                "test@example.com",
                initial_message="Preparing the Alto part.",
                initial_thought_summary="",
                on_interrupt=release_for_retry,
            )
        )
        await asyncio.wait_for(workflow_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert released == [job_id]
    _, job_data = app.state.job_store.get_job_by_id(
        job_id=job_id, user_id="test-user", session_id=session_id
    )
    assert job_data["status"] == "running"
    assert "error" not in job_data


def test_preprocess_worker_endpoint_is_absent_unless_enabled(client):
    test_client, _ = client

    response = test_client.post("/internal/preprocess-jobs/job-1")

    assert response.status_code == 404


_PREPROCESS_WORKER_ENV = {
    "SESSION_STORE": "firestore",
    "PREPROCESS_WORKER_ENABLED": "true",
    "PREPROCESS_WORKER_TOKEN": "worker-secret",
}


def _worker_post(test_client, job_id, token="worker-secret"):
    return test_client.post(
        f"/internal/preprocess-jobs/{job_id}",
        headers={"X-Preprocess-Worker-Token": token},
    )


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_WORKER_ENV], indirect=True)
def test_the_preprocess_worker_is_ready_before_mcp_starts(client_with_env):
    test_client, app = client_with_env

    response = test_client.get("/readyz")

    # Request-billed: no MCP start at boot, where its CPU is throttled.
    assert response.status_code == 200
    assert response.json()["mcp"]["status"] == "on_demand"
    assert app.state.router._startup_future is None


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_WORKER_ENV], indirect=True)
def test_preprocess_worker_endpoint_rejects_a_caller_without_the_token(client_with_env):
    test_client, _ = client_with_env

    assert _worker_post(test_client, "job-1", token="wrong").status_code == 401


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_WORKER_ENV], indirect=True)
def test_preprocess_worker_endpoint_runs_a_claimed_job_in_the_request(
    client_with_env, monkeypatch
):
    from src.backend.job_store import PreprocessClaim

    test_client, app = client_with_env
    job = {"sessionId": "s1", "userId": "u1", "status": "running"}
    claims = []
    runs = []

    def claim(job_id, *, worker_id, lease_seconds, max_attempts):
        claims.append((job_id, lease_seconds, max_attempts))
        return PreprocessClaim("claimed", job, attempt=2)

    async def run(job_id, claimed_job, *, attempt, worker_id):
        runs.append((job_id, claimed_job, attempt))

    monkeypatch.setattr(app.state.job_store, "claim_preprocess_job", claim)
    monkeypatch.setattr(app.state.orchestrator, "run_dispatched_preprocess_job", run)

    response = _worker_post(test_client, "job-1")

    assert response.status_code == 200
    assert response.json() == {"status": "done", "attempt": 2}
    assert claims == [("job-1", 90.0, 3)]
    assert runs == [("job-1", job, 2)]


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_WORKER_ENV], indirect=True)
def test_preprocess_worker_endpoint_asks_for_a_retry_while_another_worker_runs_the_job(
    client_with_env, monkeypatch
):
    from src.backend.job_store import PreprocessClaim

    test_client, app = client_with_env
    monkeypatch.setattr(
        app.state.job_store,
        "claim_preprocess_job",
        lambda job_id, **kwargs: PreprocessClaim("busy", {}),
    )

    assert _worker_post(test_client, "job-1").status_code == 409


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_WORKER_ENV], indirect=True)
def test_preprocess_worker_endpoint_fails_a_job_out_of_attempts(client_with_env, monkeypatch):
    from src.backend.job_store import PreprocessClaim

    test_client, app = client_with_env
    failed = []

    async def fail_exhausted(job_id):
        failed.append(job_id)

    monkeypatch.setattr(
        app.state.job_store,
        "claim_preprocess_job",
        lambda job_id, **kwargs: PreprocessClaim("exhausted", {}, attempt=3),
    )
    monkeypatch.setattr(app.state.orchestrator, "fail_exhausted_preprocess_job", fail_exhausted)

    response = _worker_post(test_client, "job-1")

    assert response.status_code == 200
    assert response.json() == {"status": "exhausted"}
    assert failed == ["job-1"]


_PREPROCESS_HTTP_DISPATCH_ENV = {
    "SESSION_STORE": "firestore",
    "PREPROCESS_DISPATCH_MODE": "http",
    "PREPROCESS_WORKER_URL": "http://worker.test",
    "PREPROCESS_WORKER_TOKEN": "worker-secret",
}


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_HTTP_DISPATCH_ENV], indirect=True)
def test_dispatching_a_preprocess_job_saves_its_spec_and_hands_it_to_the_worker(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    orchestrator = app.state.orchestrator
    job_id = "job-dispatched"
    app.state.job_store.create_job(
        job_id=job_id, user_id="test-user", session_id=session_id, status="queued"
    )
    dispatched = []

    async def dispatch(dispatched_job_id):
        dispatched.append(dispatched_job_id)

    monkeypatch.setattr(orchestrator._preprocess_dispatcher, "dispatch", dispatch)
    plan_call = ToolCall(
        name="preprocess_voice_parts", arguments={"request": {"plan": {"targets": [[1, 2]]}}}
    )

    response = asyncio.run(
        orchestrator._dispatch_preprocess_job(
            session_id,
            job_id,
            [plan_call],
            user_email="test@example.com",
            initial_message="Preparing the Alto part.",
            initial_thought_summary="thinking",
            planning_context={"phase": "initial_preprocess_planning"},
            originating_turn_id="turn-123",
        )
    )

    assert response["type"] == "chat_progress"
    assert response["job_id"] == job_id
    assert dispatched == [job_id]
    _, job_data = app.state.job_store.get_job_by_id(
        job_id=job_id, user_id="test-user", session_id=session_id
    )
    spec = json.loads(job_data["preprocessSpecJson"])
    assert spec == {
        "initialMessage": "Preparing the Alto part.",
        "initialThoughtSummary": "thinking",
        "llmCallsUsed": 0,
        "originatingTurnId": "turn-123",
        "planningContext": {"phase": "initial_preprocess_planning"},
        "toolCalls": [
            {
                "name": "preprocess_voice_parts",
                "arguments": {"request": {"plan": {"targets": [[1, 2]]}}},
            }
        ],
        "userEmail": "test@example.com",
    }


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_HTTP_DISPATCH_ENV], indirect=True)
def test_a_preprocess_job_that_cannot_be_dispatched_fails_with_a_message(
    client_with_env, monkeypatch
):
    from src.backend.preprocess_dispatch import PreprocessDispatchError

    test_client, app = client_with_env
    session_id = _create_session(test_client)
    orchestrator = app.state.orchestrator
    app.state.job_store.create_job(
        job_id="job-undelivered", user_id="test-user", session_id=session_id, status="queued"
    )
    failed = []

    async def dispatch(job_id):
        raise PreprocessDispatchError("queue refused")

    def fail_job_if_active(job_id, **kwargs):
        failed.append((job_id, kwargs["error"]))
        return True

    monkeypatch.setattr(orchestrator._preprocess_dispatcher, "dispatch", dispatch)
    monkeypatch.setattr(app.state.orchestrator._job_store, "fail_job_if_active", fail_job_if_active)

    response = asyncio.run(
        orchestrator._dispatch_preprocess_job(
            session_id,
            "job-undelivered",
            [],
            user_email="test@example.com",
            initial_message="Preparing.",
            initial_thought_summary="",
            planning_context=None,
            originating_turn_id=None,
        )
    )

    assert response == {
        "type": "chat_error",
        "message": backend_message("job.preprocess_dispatch_failed"),
    }
    assert failed == [("job-undelivered", "dispatch_failed")]


@pytest.mark.parametrize("client_with_env", [_PREPROCESS_HTTP_DISPATCH_ENV], indirect=True)
def test_a_session_waits_for_its_dispatched_preprocess_job_unless_the_job_is_abandoned(
    client_with_env, monkeypatch
):
    test_client, app = client_with_env
    orchestrator = app.state.orchestrator
    latest = {
        "jobKind": "preprocess",
        "status": "running",
        "leaseExpiresAt": datetime.now(timezone.utc) + timedelta(seconds=30),
    }
    monkeypatch.setattr(
        orchestrator._job_store,
        "get_latest_job_by_session",
        lambda **kwargs: ("job-1", latest),
    )

    busy = asyncio.run(orchestrator._preprocess_busy_response("s1", "u1"))
    assert busy is not None and busy["type"] == "chat_text"

    latest["leaseExpiresAt"] = datetime.now(timezone.utc) - timedelta(minutes=10)
    assert asyncio.run(orchestrator._preprocess_busy_response("s1", "u1")) is None

    latest.update(status="completed")
    assert asyncio.run(orchestrator._preprocess_busy_response("s1", "u1")) is None


def test_a_dispatched_preprocess_job_runs_from_its_spec_and_releases_while_attempts_remain(
    client, monkeypatch
):
    from src.backend.orchestrator import _llm_turn_budget

    test_client, app = client
    orchestrator = app.state.orchestrator
    spec = {
        "toolCalls": [{"name": "preprocess_voice_parts", "arguments": {"request": {}}}],
        "planningContext": {"phase": "initial_preprocess_planning"},
        "initialMessage": "Preparing the Alto part.",
        "initialThoughtSummary": "thinking",
        "originatingTurnId": "turn-123",
        "userEmail": "test@example.com",
        "llmCallsUsed": 2,
    }
    job = {"sessionId": "s1", "userId": "u1", "preprocessSpecJson": json.dumps(spec)}
    runs = []
    releases = []

    async def get_snapshot(session_id, user_id):
        return {"current_score": {"score": {"title": "Score"}, "version": 3}}

    async def run_preprocess_job(session_id, score, tool_calls, job_id, user_id, user_email, **kwargs):
        budget = _llm_turn_budget.get()
        runs.append(
            {
                "args": (session_id, score, tool_calls, job_id, user_id, user_email),
                "kwargs": {k: v for k, v in kwargs.items() if k != "on_interrupt"},
                "budget_calls": budget.calls,
                "released": await kwargs["on_interrupt"](),
            }
        )

    def release(job_id, *, worker_id, message):
        releases.append((job_id, worker_id, message))
        return True

    monkeypatch.setattr(orchestrator._sessions, "get_snapshot", get_snapshot)
    monkeypatch.setattr(orchestrator, "_run_preprocess_job", run_preprocess_job)
    monkeypatch.setattr(orchestrator._job_store, "release_preprocess_job_for_retry", release)

    asyncio.run(
        orchestrator.run_dispatched_preprocess_job("job-1", job, attempt=1, worker_id="w1")
    )
    asyncio.run(
        orchestrator.run_dispatched_preprocess_job("job-1", job, attempt=3, worker_id="w2")
    )

    first, last = runs
    assert first["args"] == (
        "s1",
        {"title": "Score"},
        [ToolCall(name="preprocess_voice_parts", arguments={"request": {}})],
        "job-1",
        "u1",
        "test@example.com",
    )
    assert first["kwargs"] == {
        "initial_message": "Preparing the Alto part.",
        "initial_thought_summary": "thinking",
        "planning_context": {"phase": "initial_preprocess_planning"},
        "originating_turn_id": "turn-123",
    }
    assert first["budget_calls"] == 2
    assert first["released"] is True
    assert last["released"] is False
    assert releases == [("job-1", "w1", backend_message("job.preprocess_retrying"))]


def _dispatched_job():
    spec = {"toolCalls": [], "initialMessage": "Preparing.", "userEmail": "test@example.com"}
    return {"sessionId": "s1", "userId": "u1", "preprocessSpecJson": json.dumps(spec)}


def test_a_dispatched_preprocess_job_fails_when_its_session_is_gone(client, monkeypatch):
    test_client, app = client
    orchestrator = app.state.orchestrator
    failed = []

    async def get_snapshot(session_id, user_id):
        raise KeyError(session_id)

    def fail_job_if_active(job_id, **kwargs):
        failed.append((job_id, kwargs["error"]))
        return True

    monkeypatch.setattr(orchestrator._sessions, "get_snapshot", get_snapshot)
    monkeypatch.setattr(orchestrator._job_store, "fail_job_if_active", fail_job_if_active)

    asyncio.run(
        orchestrator.run_dispatched_preprocess_job(
            "job-1", _dispatched_job(), attempt=1, worker_id="w1"
        )
    )

    assert failed == [("job-1", "dispatch_failed")]


def test_a_dispatched_preprocess_job_hands_itself_back_on_an_unexpected_error(
    client, monkeypatch
):
    test_client, app = client
    orchestrator = app.state.orchestrator
    releases = []

    async def get_snapshot(session_id, user_id):
        raise RuntimeError("Firestore unavailable")

    def release(job_id, *, worker_id, message):
        releases.append((job_id, worker_id))
        return True

    monkeypatch.setattr(orchestrator._sessions, "get_snapshot", get_snapshot)
    monkeypatch.setattr(orchestrator._job_store, "release_preprocess_job_for_retry", release)

    with pytest.raises(RuntimeError):
        asyncio.run(
            orchestrator.run_dispatched_preprocess_job(
                "job-1", _dispatched_job(), attempt=1, worker_id="w1"
            )
        )

    assert releases == [("job-1", "w1")]


def test_unsupported_lyric_language_action_required_logs_error_for_triage(
    client, monkeypatch, caplog
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-unsupported-lyric-language"
    release_calls = {"count": 0}

    def fake_release(_user_id, released_job_id, *, terminal_job_fields=None):
        release_calls["count"] += 1
        if terminal_job_fields:
            app.state.job_store.update_job(
                released_job_id,
                **terminal_job_fields,
            )
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", fake_release)

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    action_required = {
        "status": "action_required",
        "action": "unsupported_lyric_language",
        "code": "unsupported_lyric_language",
        "reason": "non_latin_lyrics_for_english_g2p",
        "message": (
            "Token 'Прийдіте' contains non-Latin text that cannot be "
            "phonemized by the 'en' G2P fallback."
        ),
        "error_message": (
            "Token 'Прийдіте' contains non-Latin text that cannot be "
            "phonemized by the 'en' G2P fallback."
        ),
        "failed_validation_rules": ["lyrics.unsupported_for_voicebank_g2p"],
        "diagnostics": {
            "token": "Прийдіте",
            "language": "en",
            "unsupported_script": "Cyrillic",
        },
    }
    llm_message = "Please switch to supported lyrics or use a compatible voicebank."

    class ActionRequiredParaphraseClient:
        def generate(self, prompt_bundle, history, *, role=LlmRole.DEFAULT):
            return json.dumps(
                {
                    "tool_calls": [],
                    "final_message": llm_message,
                    "include_score": False,
                }
            )

    def call_tool(name, arguments):
        if name == "synthesize":
            return action_required
        raise AssertionError(f"Unexpected tool call: {name}")

    llm_client = ActionRequiredParaphraseClient()
    app.state.llm_client = llm_client
    app.state.orchestrator._llm_client = llm_client
    app.state.router.call_tool = call_tool
    caplog.set_level("ERROR")

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {"parts": []},
            {"voicebank": "Dummy", "part_index": 0},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    latest = app.state.job_store.get_job_by_id(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
    )
    assert latest is not None
    _, job_data = latest
    assert job_data["status"] == "action_required"
    assert job_data["actionRequired"] == action_required
    assert release_calls["count"] == 1
    assert any(
        record.levelname == "ERROR"
        and "unsupported_lyric_language_action_required" in record.message
        for record in caplog.records
    )
    assert not any("synthesis_failed" in record.message for record in caplog.records)

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "action_required"
    assert payload["message"] == llm_message
    assert payload["action_required"] == action_required


def test_settle_failure_with_release_failure_marks_reservation_for_ops_but_fails_job(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-credit-settle-release-failed"
    reconciliation_marks = {"count": 0}

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        lambda *_, **__: CompleteJobAndSettleCreditsResult(
            status="reconciliation_required",
            actual_credits=2,
            overdrafted=False,
        ),
    )
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda *_, **__: ReleaseCreditsResult(status="reconciliation_required"),
    )

    def fake_mark_reconciliation(*_args, **_kwargs):
        reconciliation_marks["count"] += 1
        return True

    monkeypatch.setattr(
        "src.backend.credits.mark_reservation_reconciliation_required",
        fake_mark_reconciliation,
    )

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "error"
    assert "support intervention required" in payload["message"].lower()
    assert "audio_url" not in payload
    assert reconciliation_marks["count"] == 1


def test_run_synthesis_job_retries_settle_before_success(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-settle-retry"

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)

    settle_calls = {"count": 0}

    def fake_complete_and_settle(*_args, **_kwargs):
        settle_calls["count"] += 1
        if settle_calls["count"] == 1:
            return CompleteJobAndSettleCreditsResult(
                status="infra_error",
                actual_credits=2,
                overdrafted=False,
            )
        app.state.job_store.update_job(
            job_id,
            status="completed",
            step="done",
            message="Your take is ready.",
            progress=1.0,
            outputPath=_kwargs.get("output_path"),
            audioUrl=_kwargs.get("audio_url"),
        )
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled",
            actual_credits=2,
            overdrafted=False,
        )

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        fake_complete_and_settle,
    )

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "done"
    assert "audio_url" in payload
    assert settle_calls["count"] == 2


def test_run_synthesis_job_retries_atomic_complete_and_settle(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-update-retry"

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)

    complete_attempts = {"count": 0}

    def flaky_complete(*_args, **_kwargs):
        complete_attempts["count"] += 1
        if complete_attempts["count"] == 1:
            return CompleteJobAndSettleCreditsResult(
                status="infra_error",
                actual_credits=2,
                overdrafted=False,
            )
        app.state.job_store.update_job(
            job_id,
            status="completed",
            step="done",
            message="Your take is ready.",
            progress=1.0,
            outputPath=_kwargs.get("output_path"),
            audioUrl=_kwargs.get("audio_url"),
        )
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled",
            actual_credits=2,
            overdrafted=False,
        )

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        flaky_complete,
    )

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "done"
    assert "audio_url" in payload
    assert complete_attempts["count"] == 2


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_retries_startup_compensation_release(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)

    release_calls = {"count": 0}

    monkeypatch.setattr(
        "src.backend.credits.reserve_credits",
        lambda *_, **__: ReserveCreditsResult(status="reserved", estimated_credits=1),
    )

    def fake_release(_uid, _job_id):
        release_calls["count"] += 1
        if release_calls["count"] == 1:
            return ReleaseCreditsResult(status="infra_error")
        return ReleaseCreditsResult(status="released")

    monkeypatch.setattr("src.backend.credits.release_credits", fake_release)

    class SynthesisClient:
        def generate(self, system_prompt, history):
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize", "arguments": {"part_index": 0, "voicebank": "Dummy"}}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    import src.backend.orchestrator as orchestrator_module

    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None
    app.state.llm_client = SynthesisClient()
    app.state.orchestrator._llm_client = app.state.llm_client

    async def fake_start_synthesis_job(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    try:
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={"message": "please sing this song"},
        )
    finally:
        orchestrator_module.synthesize_preflight_action_required = original_precheck

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert body["message"] == "Couldn't start the take. Please retry."
    assert release_calls["count"] == 2


@pytest.mark.skip(reason=_STALE_LLM_STUB_SKIP)
def test_chat_retries_credit_reserve_before_starting_job(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)

    reserve_calls = {"count": 0}

    def fake_reserve(*_args, **_kwargs):
        reserve_calls["count"] += 1
        if reserve_calls["count"] == 1:
            return ReserveCreditsResult(status="infra_error", estimated_credits=1)
        return ReserveCreditsResult(status="reserved", estimated_credits=1)

    monkeypatch.setattr("src.backend.credits.reserve_credits", fake_reserve)

    class SynthesisClient:
        def generate(self, system_prompt, history):
            return json.dumps(
                {
                    "tool_calls": [
                        {"name": "synthesize", "arguments": {"part_index": 0, "voicebank": "Dummy"}}
                    ],
                    "final_message": "Starting synthesis.",
                    "include_score": False,
                }
            )

    import src.backend.orchestrator as orchestrator_module

    original_precheck = orchestrator_module.synthesize_preflight_action_required
    orchestrator_module.synthesize_preflight_action_required = lambda score, part_index: None
    app.state.llm_client = SynthesisClient()
    app.state.orchestrator._llm_client = app.state.llm_client

    async def fake_start_synthesis_job(*args, **kwargs):
        return {"type": "chat_text", "message": "Starting synthesis."}

    app.state.orchestrator._start_synthesis_job = fake_start_synthesis_job
    try:
        response = test_client.post(
            f"/sessions/{session_id}/chat",
            json={"message": "please sing this song"},
        )
    finally:
        orchestrator_module.synthesize_preflight_action_required = original_precheck

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "chat_text"
    assert body["message"] == "Starting synthesis."
    assert reserve_calls["count"] == 2


def test_run_synthesis_job_can_inject_two_settle_failures_before_success(client, monkeypatch):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-settle-fault-inject"

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)
    object.__setattr__(app.state.settings, "credit_retry_test_settle_fail_count", 2)

    settle_calls = {"count": 0}

    def fake_complete_and_settle(*_args, **_kwargs):
        settle_calls["count"] += 1
        app.state.job_store.update_job(
            job_id,
            status="completed",
            step="done",
            message="Your take is ready.",
            progress=1.0,
            outputPath=_kwargs.get("output_path"),
            audioUrl=_kwargs.get("audio_url"),
        )
        return CompleteJobAndSettleCreditsResult(
            status="completed_and_settled",
            actual_credits=2,
            overdrafted=False,
        )

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        fake_complete_and_settle,
    )

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "done"
    assert "audio_url" in payload
    assert settle_calls["count"] == 1
    assert app.state.orchestrator._settle_fault_injection_remaining.get(job_id) is None


def test_run_synthesis_job_can_inject_three_release_failures_before_ops_failure(
    client, monkeypatch
):
    test_client, app = client
    session_id = _create_session(test_client)
    job_id = "job-release-fault-inject"

    object.__setattr__(app.state.settings, "credit_retry_base_delay_seconds", 0.0)
    object.__setattr__(app.state.settings, "credit_retry_max_attempts", 3)
    object.__setattr__(app.state.settings, "credit_retry_test_settle_fail_count", 0)
    object.__setattr__(app.state.settings, "credit_retry_test_release_fail_count", 3)

    monkeypatch.setattr(
        "src.backend.credits.settle_credits_and_complete_job",
        lambda *_args, **_kwargs: CompleteJobAndSettleCreditsResult(
            status="infra_error",
            actual_credits=2,
            overdrafted=False,
        ),
    )

    reconciliation_marks = {"count": 0}

    def fake_mark_reconciliation(*_args, **_kwargs):
        reconciliation_marks["count"] += 1
        return True

    monkeypatch.setattr(
        "src.backend.credits.mark_reservation_reconciliation_required",
        fake_mark_reconciliation,
    )

    app.state.job_store.create_job(
        job_id=job_id,
        user_id="test-user",
        session_id=session_id,
        status="queued",
    )

    async def fake_synthesize(*args, **kwargs):
        return {
            "audio_url": f"/sessions/{session_id}/audio?file=audio-test.wav",
            "output_path": "tests/output/audio-test.wav",
            "duration_seconds": 61.0,
        }

    app.state.orchestrator._synthesize = fake_synthesize

    asyncio.run(
        app.state.orchestrator._run_synthesis_job(
            session_id,
            {},
            {},
            job_id,
            "test-user",
            input_path=None,
            storage_input_path=None,
            job_input_storage_path=None,
            output_storage_path=None,
        )
    )

    progress = test_client.get(
        f"/sessions/{session_id}/progress?job_id={job_id}",
        headers=_auth_headers(),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["status"] == "error"
    assert "support intervention required" in payload["message"].lower()
    assert "audio_url" not in payload
    assert reconciliation_marks["count"] == 1
    assert app.state.orchestrator._release_fault_injection_remaining.get(job_id) is None


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_AUDIO_FORMAT": "mp3", "BACKEND_DEBUG": "0"}],
    indirect=True,
)
def test_chat_audio_outputs_mp3_and_lossless_wav_source(client_with_env, monkeypatch):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    progress_payload = _render_dummy_take(test_client, app, monkeypatch, session_id)
    audio_url = progress_payload.get("audio_url", "")
    file_name = parse_qs(urlsplit(audio_url).query)["file"][0]
    audio_path = app.state.settings.sessions_dir / session_id / file_name
    assert audio_path.suffix == ".mp3"
    assert audio_path.exists()
    job = app.state.job_store.get_job_by_id(
        job_id=progress_payload["job_id"],
        user_id="test-user",
        session_id=session_id,
    )[1]
    assert job["losslessAudioFormat"] == "wav"
    lossless_path = app.state.settings.project_root / job["losslessOutputPath"]
    assert lossless_path.suffix == ".wav"
    assert lossless_path.exists()
    assert lossless_path != audio_path


@pytest.mark.parametrize(
    "client_with_env",
    [{"BACKEND_AUDIO_FORMAT": "mp3", "BACKEND_DEBUG": "1"}],
    indirect=True,
)
def test_chat_audio_lossless_wav_source_is_not_debug_gated(client_with_env, monkeypatch):
    test_client, app = client_with_env
    session_id = _create_session(test_client)
    _upload_score(test_client, session_id)
    progress_payload = _render_dummy_take(test_client, app, monkeypatch, session_id)
    audio_url = progress_payload.get("audio_url", "")
    file_name = parse_qs(urlsplit(audio_url).query)["file"][0]
    audio_path = app.state.settings.sessions_dir / session_id / file_name
    assert audio_path.suffix == ".mp3"
    assert audio_path.exists()
    job = app.state.job_store.get_job_by_id(
        job_id=progress_payload["job_id"],
        user_id="test-user",
        session_id=session_id,
    )[1]
    lossless_path = app.state.settings.project_root / job["losslessOutputPath"]
    assert lossless_path.suffix == ".wav"
    assert lossless_path.exists()
    assert lossless_path != audio_path


# --- Synthesis on the GPU worker (SIG-105 M2) ---------------------------------

_SYNTHESIS_WORKER_ENV = {
    "SESSION_STORE": "firestore",
    "SYNTHESIS_WORKER_ENABLED": "true",
    "SYNTHESIS_WORKER_TOKEN": "synthesis-secret",
}


class _FakeSynthesisDispatcher:
    def __init__(self, *, mode="cloud_tasks", error=None, max_attempts=3, lease_seconds=90.0):
        from types import SimpleNamespace

        self.mode = mode
        self.route = SimpleNamespace(
            max_dispatch_attempts=max_attempts, lease_seconds=lease_seconds, variant="standard"
        )
        self.dispatched: list[str] = []
        self._error = error

    async def dispatch(self, job_id):
        if self._error is not None:
            raise self._error
        self.dispatched.append(job_id)


def _patch_synthesis_start(monkeypatch, orchestrator, session_id):
    async def fake_voicebank_metadata(_arguments):
        return {}

    async def fake_capture_job_input(_session_id, _user_id, job_id):
        return f"sessions/{session_id}/jobs/{job_id}/input.xml", None, {}

    monkeypatch.setattr(
        orchestrator, "_build_synthesis_voicebank_metadata", fake_voicebank_metadata
    )
    monkeypatch.setattr(
        orchestrator,
        "_build_synthesis_audio_track_metadata",
        lambda _score, _arguments, **_kwargs: {},
    )
    monkeypatch.setattr(orchestrator, "_capture_job_input", fake_capture_job_input)


def test_a_synthesis_job_is_dispatched_with_the_exact_score(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    _patch_synthesis_start(monkeypatch, orchestrator, session_id)
    dispatcher = _FakeSynthesisDispatcher()
    monkeypatch.setattr(orchestrator, "_synthesis_dispatcher", dispatcher)
    object.__setattr__(app.state.settings, "backend_use_storage", True)
    object.__setattr__(app.state.settings, "storage_bucket", "bucket")
    uploads = {}
    monkeypatch.setattr(
        "src.backend.orchestrator.upload_bytes",
        lambda bucket, data, path, content_type=None: uploads.__setitem__(path, data),
    )
    score = {"title": "Quoted", "parts": [{"part_id": "Alto", "notes": []}]}

    response = asyncio.run(
        orchestrator._start_synthesis_job(
            session_id,
            score,
            {"part_id": "Alto", "language": "en"},
            user_id="test-user",
            job_id="job-dispatched",
            billing_components=["vocal"],
            originating_turn_id="turn-1",
        )
    )

    assert response.synthesis_task is None
    assert response["job_id"] == "job-dispatched"
    assert dispatcher.dispatched == ["job-dispatched"]
    assert "job-dispatched" not in orchestrator._synthesis_tasks
    score_path = f"sessions/test-user/{session_id}/jobs/job-dispatched/score.json"
    assert json.loads(uploads[score_path]) == score
    job = app.state.job_store.get_job("job-dispatched")
    assert job["jobKind"] == "synthesis"
    spec = json.loads(job["synthesisSpecJson"])
    assert spec["scoreStoragePath"] == score_path
    assert spec["arguments"] == {"part_id": "Alto", "language": "en"}
    assert spec["billingComponents"] == ["vocal"]
    assert spec["originatingTurnId"] == "turn-1"
    assert "score" not in spec


@pytest.mark.parametrize(
    ("allowlisted", "expected_route"),
    [(True, "premium"), (False, "standard")],
)
def test_a_synthesis_job_goes_to_the_premium_worker_only_for_allowlisted_users(
    client, monkeypatch, allowlisted, expected_route
):
    from types import SimpleNamespace

    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    _patch_synthesis_start(monkeypatch, orchestrator, session_id)
    standard = _FakeSynthesisDispatcher()
    premium = _FakeSynthesisDispatcher()
    premium.route.variant = "premium"
    monkeypatch.setattr(orchestrator, "_synthesis_dispatcher", standard)
    monkeypatch.setattr(orchestrator, "_premium_synthesis_dispatcher", premium)
    asked = []

    def is_premium(user_id, user_email, *, sing_all_take=False):
        asked.append((user_id, user_email, sing_all_take))
        return allowlisted

    monkeypatch.setattr(orchestrator, "_premium_routing", SimpleNamespace(is_premium=is_premium))

    asyncio.run(
        orchestrator._start_synthesis_job(
            session_id,
            {"title": "Quoted", "parts": [{"part_id": "Alto", "notes": []}]},
            {"part_id": "Alto", "language": "en"},
            user_id="test-user",
            user_email="tester@example.com",
            job_id="job-routed",
            billing_components=["vocal"],
        )
    )

    assert asked == [("test-user", "tester@example.com", False)]
    chosen, other = (premium, standard) if allowlisted else (standard, premium)
    assert chosen.dispatched == ["job-routed"]
    assert other.dispatched == []
    assert app.state.job_store.get_job("job-routed")["dispatchRoute"] == expected_route


@pytest.mark.parametrize(
    ("parent", "expected_route"),
    [
        ({"jobId": "sing-all-1", "itemId": "item-1", "childJobId": "job-take"}, "premium"),
        (None, "standard"),
    ],
)
def test_sing_all_routing_sends_only_sing_all_takes_to_the_premium_worker(
    client, monkeypatch, parent, expected_route
):
    from src.backend.premium_routing import PremiumSynthesisRouting

    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    _patch_synthesis_start(monkeypatch, orchestrator, session_id)
    standard = _FakeSynthesisDispatcher()
    premium = _FakeSynthesisDispatcher()
    premium.route.variant = "premium"
    monkeypatch.setattr(orchestrator, "_synthesis_dispatcher", standard)
    monkeypatch.setattr(orchestrator, "_premium_synthesis_dispatcher", premium)

    def must_not_load():
        raise AssertionError("sing_all routing does not read the tester lists")

    monkeypatch.setattr(
        orchestrator, "_premium_routing", PremiumSynthesisRouting("sing_all", load_config=must_not_load)
    )

    asyncio.run(
        orchestrator._start_synthesis_job(
            session_id,
            {"title": "Quoted", "parts": [{"part_id": "Alto", "notes": []}]},
            {"part_id": "Alto", "language": "en"},
            user_id="test-user",
            user_email="",
            job_id="job-take",
            billing_components=["vocal"],
            parent=parent,
        )
    )

    chosen, other = (premium, standard) if expected_route == "premium" else (standard, premium)
    assert chosen.dispatched == ["job-take"]
    assert other.dispatched == []
    assert app.state.job_store.get_job("job-take")["dispatchRoute"] == expected_route


def test_without_premium_routing_jobs_skip_the_allowlist(client, monkeypatch):
    from types import SimpleNamespace

    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    _patch_synthesis_start(monkeypatch, orchestrator, session_id)
    standard = _FakeSynthesisDispatcher()
    monkeypatch.setattr(orchestrator, "_synthesis_dispatcher", standard)
    monkeypatch.setattr(orchestrator, "_premium_synthesis_dispatcher", None)

    def must_not_be_asked(*_):
        raise AssertionError("the allowlist must not be read when routing is off")

    monkeypatch.setattr(
        orchestrator, "_premium_routing", SimpleNamespace(is_premium=must_not_be_asked)
    )

    asyncio.run(
        orchestrator._start_synthesis_job(
            session_id,
            {"title": "Quoted", "parts": [{"part_id": "Alto", "notes": []}]},
            {"part_id": "Alto", "language": "en"},
            user_id="test-user",
            user_email="tester@example.com",
            job_id="job-standard",
        )
    )

    assert standard.dispatched == ["job-standard"]
    assert app.state.job_store.get_job("job-standard")["dispatchRoute"] == "standard"


def test_gpu_render_slots_let_one_render_per_gpu_process_run_at_once(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    from src.soulx.runtime import RenderPool
    monkeypatch.setattr(orchestrator, "_gpu_render_slots", RenderPool(2))
    running = 0
    peak = 0

    async def fake_render(*args, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return {"ok": True}

    monkeypatch.setattr(orchestrator, "_render_and_save_audio", fake_render)
    monkeypatch.setattr(orchestrator, "_resolve_voicebank", lambda: asyncio.sleep(0, "voice"))

    async def render_three():
        return await asyncio.gather(
            *(
                orchestrator._synthesize(
                    f"session-{index}", {"parts": []}, {"voicebank": "voice"}, job_id=f"job-{index}"
                )
                for index in range(3)
            )
        )

    results = asyncio.run(render_three())

    assert results == [{"ok": True}] * 3
    assert peak == 2


def test_a_synthesis_job_that_cannot_be_dispatched_fails_and_raises(client, monkeypatch):
    from src.backend.job_dispatch import JobDispatchError

    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    _patch_synthesis_start(monkeypatch, orchestrator, session_id)
    monkeypatch.setattr(
        orchestrator,
        "_synthesis_dispatcher",
        _FakeSynthesisDispatcher(error=JobDispatchError("queue refused")),
    )
    failed = []
    monkeypatch.setattr(
        orchestrator._job_store,
        "fail_job_if_active",
        lambda job_id, **kwargs: failed.append((job_id, kwargs)) or True,
    )

    with pytest.raises(JobDispatchError):
        asyncio.run(
            orchestrator._start_synthesis_job(
                session_id, {"title": "S"}, {}, user_id="test-user", job_id="job-undelivered"
            )
        )

    (job_id, kwargs), = failed
    assert job_id == "job-undelivered"
    assert kwargs["job_kind"] == "synthesis"
    assert kwargs["message"] == backend_message("job.synthesis_dispatch_failed")


def _synthesis_worker_post(test_client, job_id, token="synthesis-secret"):
    return test_client.post(
        f"/internal/synthesis-jobs/{job_id}",
        headers={"X-Synthesis-Worker-Token": token},
    )


def test_synthesis_worker_endpoint_is_absent_unless_enabled(client):
    test_client, _ = client

    assert _synthesis_worker_post(test_client, "job-1").status_code == 404


@pytest.mark.parametrize("client_with_env", [_SYNTHESIS_WORKER_ENV], indirect=True)
def test_synthesis_worker_endpoint_claims_and_runs_the_job(client_with_env, monkeypatch):
    from src.backend.job_store import DispatchedJobClaim

    test_client, app = client_with_env
    job = {"sessionId": "s1", "userId": "u1", "status": "running"}
    outcomes = iter(["claimed", "busy", "exhausted", "finished"])
    runs, exhausted = [], []

    def claim(job_id, *, worker_id, lease_seconds, max_attempts):
        assert (lease_seconds, max_attempts) == (90.0, 3)
        return DispatchedJobClaim(next(outcomes), job, attempt=2)

    async def run(job_id, claimed_job, *, attempt, worker_id):
        runs.append((job_id, attempt))

    async def fail_exhausted(job_id):
        exhausted.append(job_id)

    monkeypatch.setattr(app.state.job_store, "claim_dispatched_job", claim)
    monkeypatch.setattr(app.state.orchestrator, "run_dispatched_synthesis_job", run)
    monkeypatch.setattr(app.state.orchestrator, "fail_exhausted_synthesis_job", fail_exhausted)

    assert _synthesis_worker_post(test_client, "job-1", token="wrong").status_code == 401
    claimed = _synthesis_worker_post(test_client, "job-1")
    busy = _synthesis_worker_post(test_client, "job-1")
    out_of_attempts = _synthesis_worker_post(test_client, "job-1")
    finished = _synthesis_worker_post(test_client, "job-1")

    assert claimed.json() == {"status": "done", "attempt": 2}
    assert runs == [("job-1", 2)]
    assert busy.status_code == 409
    assert out_of_attempts.json() == {"status": "exhausted"}
    assert exhausted == ["job-1"]
    assert finished.json() == {"status": "finished"}


def test_a_dispatched_synthesis_job_runs_its_stored_score_and_releases_while_attempts_remain(
    client, monkeypatch
):
    _, app = client
    orchestrator = app.state.orchestrator
    monkeypatch.setattr(orchestrator, "_synthesis_dispatcher", _FakeSynthesisDispatcher())
    object.__setattr__(app.state.settings, "storage_bucket", "bucket")
    score = {"title": "Quoted"}
    monkeypatch.setattr(
        "src.backend.orchestrator.download_bytes",
        lambda bucket, path: json.dumps(score).encode() if path == "jobs/j1/score.json" else b"",
    )
    spec = {
        "arguments": {"part_id": "Alto"},
        "billingComponents": ["vocal", "instrumental"],
        "originatingTurnId": "turn-1",
        "outputStoragePath": "jobs/j1/output.mp3",
        "scoreStoragePath": "jobs/j1/score.json",
    }
    job = {"sessionId": "s1", "userId": "u1", "synthesisSpecJson": json.dumps(spec)}
    runs, releases = [], []

    async def run_synthesis_job(session_id, run_score, arguments, job_id, user_id, **kwargs):
        runs.append(
            {
                "args": (session_id, run_score, arguments, job_id, user_id),
                "kwargs": {k: v for k, v in kwargs.items() if k != "on_interrupt"},
                "tracked": orchestrator._synthesis_tasks.get(job_id) is asyncio.current_task(),
                "released": await kwargs["on_interrupt"](),
            }
        )

    def release(job_id, *, worker_id, message):
        releases.append((job_id, worker_id, message))
        return True

    monkeypatch.setattr(orchestrator, "_run_synthesis_job", run_synthesis_job)
    monkeypatch.setattr(orchestrator._job_store, "release_job_for_retry", release)

    asyncio.run(orchestrator.run_dispatched_synthesis_job("j1", job, attempt=1, worker_id="w1"))
    asyncio.run(orchestrator.run_dispatched_synthesis_job("j1", job, attempt=3, worker_id="w2"))
    # Another worker took the job over: the handback fails, but this run must
    # still not close the job.
    monkeypatch.setattr(
        orchestrator._job_store, "release_job_for_retry", lambda job_id, **kwargs: False
    )
    asyncio.run(orchestrator.run_dispatched_synthesis_job("j1", job, attempt=2, worker_id="w3"))

    first, last, taken_over = runs
    assert taken_over["released"] is True
    assert first["args"] == ("s1", score, {"part_id": "Alto"}, "j1", "u1")
    assert first["kwargs"] == {
        "input_path": None,
        "storage_input_path": None,
        "job_input_storage_path": None,
        "output_storage_path": "jobs/j1/output.mp3",
        "billing_components": ["vocal", "instrumental"],
        "originating_turn_id": "turn-1",
    }
    assert first["tracked"] is True
    assert "j1" not in orchestrator._synthesis_tasks
    assert first["released"] is True
    assert last["released"] is False
    assert releases == [("j1", "w1", backend_message("job.synthesis_retrying"))]


def _blocking_synthesis_job(app, monkeypatch, *, max_attempts):
    """A real synthesis job whose render never ends, so it can be interrupted."""
    orchestrator = app.state.orchestrator
    monkeypatch.setattr(
        orchestrator, "_synthesis_dispatcher", _FakeSynthesisDispatcher(max_attempts=max_attempts)
    )
    rendering = asyncio.Event()

    async def ensure_midi(*_args, **_kwargs):
        return None, None

    async def synthesize(*_args, **_kwargs):
        rendering.set()
        await asyncio.Event().wait()

    released_credits = []
    monkeypatch.setattr(orchestrator, "_ensure_instrumental_midi_artifacts", ensure_midi)
    monkeypatch.setattr(orchestrator, "_synthesize", synthesize)
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda user_id, job_id, **kwargs: released_credits.append((user_id, job_id, kwargs))
        or ReleaseCreditsResult(status="released"),
    )
    app.state.job_store.create_job(job_id="j1", user_id="u1", session_id="s1", status="queued")
    spec = {"arguments": {}, "score": {"title": "S"}, "billingComponents": ["vocal"]}
    job = {"sessionId": "s1", "userId": "u1", "synthesisSpecJson": json.dumps(spec)}
    return orchestrator, rendering, released_credits, job


@pytest.mark.parametrize(
    "attempt, expect_retry",
    [(1, True), (3, False)],
)
def test_an_interrupted_dispatched_synthesis_job_keeps_its_reservation_while_attempts_remain(
    client, monkeypatch, attempt, expect_retry
):
    _, app = client
    orchestrator, rendering, released_credits, job = _blocking_synthesis_job(
        app, monkeypatch, max_attempts=3
    )
    releases = []
    monkeypatch.setattr(
        orchestrator._job_store,
        "release_job_for_retry",
        lambda job_id, *, worker_id, message: releases.append(job_id) or True,
    )

    async def scenario():
        run = asyncio.create_task(
            orchestrator.run_dispatched_synthesis_job("j1", job, attempt=attempt, worker_id="w1")
        )
        await rendering.wait()
        # What instance shutdown does to the job its request is running.
        assert await orchestrator.shutdown_tasks(time.monotonic() + 2.0)
        await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())

    if expect_retry:
        assert releases == ["j1"]
        assert released_credits == []
    else:
        assert releases == []
        (user_id, job_id, kwargs), = released_credits
        assert (user_id, job_id) == ("u1", "j1")
        assert kwargs["terminal_job_fields"]["status"] == "cancelled"


def test_user_stopped_take_is_not_retried_when_shutdown_cancels_worker(client, monkeypatch):
    _, app = client
    orchestrator, rendering, released_credits, job = _blocking_synthesis_job(
        app, monkeypatch, max_attempts=3
    )
    retries = []
    monkeypatch.setattr(
        orchestrator._job_store,
        "release_job_for_retry",
        lambda job_id, *, worker_id, message: retries.append(job_id) or True,
    )

    async def scenario():
        run = asyncio.create_task(
            orchestrator.run_dispatched_synthesis_job("j1", job, attempt=1, worker_id="w1")
        )
        await rendering.wait()
        orchestrator._job_store.update_job(
            "j1", status="cancelled", cancelledBy="user", step="cancelled",
            message=backend_message("job.stopped"), progress=1.0,
        )
        assert await orchestrator.shutdown_tasks(time.monotonic() + 2.0)
        assert isinstance((await asyncio.gather(run, return_exceptions=True))[0], asyncio.CancelledError)

    asyncio.run(scenario())

    assert retries == []
    assert released_credits == [("u1", "j1", {})]
    stopped_job = app.state.job_store.get_job("j1")
    assert stopped_job["status"] == "cancelled"
    assert stopped_job["message"] == backend_message("job.stopped")


@pytest.mark.parametrize("status, expect_release", [("running", True), ("completed", False)])
def test_an_exhausted_synthesis_job_releases_its_reservation_only_while_active(
    client, monkeypatch, status, expect_release
):
    _, app = client
    orchestrator = app.state.orchestrator
    app.state.job_store.create_job(job_id="j1", user_id="u1", session_id="s1", status=status)
    released = []
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda user_id, job_id, **kwargs: released.append(kwargs)
        or ReleaseCreditsResult(status="released"),
    )

    asyncio.run(orchestrator.fail_exhausted_synthesis_job("j1"))

    if expect_release:
        (kwargs,) = released
        assert kwargs["terminal_job_fields"]["status"] == "failed"
        assert kwargs["terminal_job_fields"]["message"] == backend_message(
            "job.synthesis_attempts_exhausted"
        )
    else:
        assert released == []


def test_a_take_that_finishes_after_a_newer_job_started_keeps_the_newer_current_audio(
    client, monkeypatch
):
    _, app = client
    orchestrator = app.state.orchestrator
    sessions = app.state.sessions
    session_id = asyncio.run(sessions.create_session("test-user")).id
    asyncio.run(
        sessions.create_current_job(
            session_id, app.state.job_store, job_id="newer", user_id="test-user", status="queued"
        )
    )
    object.__setattr__(app.state.settings, "audio_format", "wav")

    def call_tool(name, arguments):
        if name == "synthesize":
            return {"waveform": [0.0] * 32, "sample_rate": 44100}
        if name == "save_audio":
            return {"duration_seconds": 1.5}
        raise AssertionError(name)

    monkeypatch.setattr(orchestrator._router, "call_tool", call_tool)

    asyncio.run(
        orchestrator._synthesize(
            session_id, {"title": "S"}, {"voicebank": "Dummy"}, job_id="older", user_id="test-user"
        )
    )
    assert asyncio.run(sessions.get_snapshot(session_id, "test-user")).get("current_audio") is None

    asyncio.run(
        orchestrator._synthesize(
            session_id, {"title": "S"}, {"voicebank": "Dummy"}, job_id="newer", user_id="test-user"
        )
    )
    current = asyncio.run(sessions.get_snapshot(session_id, "test-user"))["current_audio"]
    assert current["duration_s"] == 1.5


def test_renders_on_one_instance_run_one_at_a_time(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    session_id = asyncio.run(app.state.sessions.create_session("test-user")).id
    events = []
    first_rendering = asyncio.Event()
    release_first = asyncio.Event()

    async def render(session_id_arg, score, synth_args, *, job_id, **kwargs):
        events.append(f"{job_id}-start")
        if job_id == "first":
            first_rendering.set()
            await release_first.wait()
        events.append(f"{job_id}-end")
        return {"job": job_id}

    monkeypatch.setattr(orchestrator, "_render_and_save_audio", render)

    async def scenario():
        first = asyncio.create_task(
            orchestrator._synthesize(session_id, {}, {"voicebank": "V"}, job_id="first")
        )
        await first_rendering.wait()
        second = asyncio.create_task(
            orchestrator._synthesize(session_id, {}, {"voicebank": "V"}, job_id="second")
        )
        await asyncio.sleep(0.05)
        started_while_blocked = "second-start" in events
        release_first.set()
        return started_while_blocked, await first, await second

    started_while_blocked, first_result, second_result = asyncio.run(scenario())

    assert started_while_blocked is False
    assert events == ["first-start", "first-end", "second-start", "second-end"]
    assert first_result == {"job": "first"} and second_result == {"job": "second"}


def test_the_stream_of_a_dispatched_job_ends_at_its_terminal_status(client, monkeypatch):
    import src.backend.main as backend_main

    _, app = client
    statuses = iter(["running", "running", "done"])

    def get_job_by_id(*, job_id, user_id, session_id):
        return job_id, {"status": next(statuses, "done")}

    monkeypatch.setattr(app.state.job_store, "get_job_by_id", get_job_by_id)
    monkeypatch.setattr(backend_main, "_SYNTHESIS_STREAM_POLL_SECONDS", 0.0)
    progress = iter([0.25, 0.5, 1.0])
    monkeypatch.setattr(
        backend_main,
        "_build_signed_progress_payload",
        lambda request, *, job_id, data, user_id: {
            "job_id": job_id,
            "status": data["status"],
            "progress": next(progress),
        },
    )

    class _Request:
        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    async def collect():
        return [
            chunk.split("\n", 1)[0]
            async for chunk in backend_main._stream_synthesis_events(
                _Request(),
                {"type": "chat_progress", "job_id": "job-remote"},
                synthesis_task=None,
                session_id="s1",
                user_id="test-user",
                job_id="job-remote",
            )
        ]

    events = asyncio.run(collect())

    assert events == [
        "event: accepted",
        "event: progress",
        "event: progress",
        "event: completed",
    ]


def _serve_storage_audio(monkeypatch, data, range_header=None, chunk_bytes=4):
    """Serve a stored object through stream_storage_audio; return the response and downloads."""
    import src.backend.share_serving as share_serving

    downloads = []

    def fake_download_byte_range(bucket, storage_path, start, end):
        downloads.append((start, end))
        return data[start : end + 1]

    # share_serving has no whole-object download: audio is read one range at a time.
    assert not hasattr(share_serving, "download_bytes")
    monkeypatch.setattr(share_serving, "object_size", lambda bucket, path: len(data))
    monkeypatch.setattr(share_serving, "download_byte_range", fake_download_byte_range)
    monkeypatch.setattr(share_serving, "STORAGE_AUDIO_CHUNK_BYTES", chunk_bytes)
    request = SimpleNamespace(headers={"range": range_header} if range_header else {})
    settings = SimpleNamespace(storage_bucket="bucket")

    async def run():
        response = await share_serving.stream_storage_audio(
            request, settings, "sessions/u/s/jobs/j/output.mp3"
        )
        body = b"".join([chunk async for chunk in response.body_iterator])
        return response, body

    response, body = asyncio.run(run())
    return response, body, downloads


@pytest.mark.parametrize(
    "range_header, status, expected, content_range",
    [
        (None, 200, b"0123456789", None),
        ("bytes=2-5", 206, b"2345", "bytes 2-5/10"),
        ("bytes=7-", 206, b"789", "bytes 7-9/10"),
        ("bytes=-3", 206, b"789", "bytes 7-9/10"),
    ],
)
def test_stored_audio_is_served_from_only_the_requested_bytes(
    monkeypatch, range_header, status, expected, content_range
):
    response, body, downloads = _serve_storage_audio(
        monkeypatch, b"0123456789", range_header=range_header
    )

    assert response.status_code == status
    assert body == expected
    assert response.headers["content-length"] == str(len(expected))
    assert response.headers.get("content-range") == content_range
    assert response.media_type == "audio/mpeg"
    # Downloads cover exactly the requested bytes, at most 4 bytes at a time.
    assert all(end - start + 1 <= 4 for start, end in downloads)
    assert b"".join(b"0123456789"[s : e + 1] for s, e in downloads) == expected


def test_a_range_beyond_the_stored_audio_is_refused(monkeypatch):
    with pytest.raises(HTTPException) as refused:
        _serve_storage_audio(monkeypatch, b"0123456789", range_header="bytes=10-")

    assert refused.value.status_code == 416


@pytest.mark.parametrize(
    "attempt, during_shutdown, expect_retry",
    [(1, True, True), (3, True, False), (1, False, False)],
)
def test_a_take_whose_mcp_worker_stops_for_shutdown_goes_back_for_a_retry(
    client, monkeypatch, attempt, during_shutdown, expect_retry
):
    from src.backend.mcp_client import McpError, McpShuttingDownError

    _, app = client
    orchestrator, rendering, released_credits, job = _blocking_synthesis_job(
        app, monkeypatch, max_attempts=3
    )
    fail_render = asyncio.Event()

    async def synthesize(*_args, **_kwargs):
        rendering.set()
        await fail_render.wait()
        if during_shutdown:
            # What the MCP router raises once shutdown stops its workers.
            raise McpShuttingDownError("MCP operation interrupted by shutdown.")
        raise McpError("render failed")

    monkeypatch.setattr(orchestrator, "_synthesize", synthesize)
    releases = []
    monkeypatch.setattr(
        orchestrator._job_store,
        "release_job_for_retry",
        lambda job_id, *, worker_id, message: releases.append(job_id) or True,
    )

    async def scenario():
        run = asyncio.create_task(
            orchestrator.run_dispatched_synthesis_job("j1", job, attempt=attempt, worker_id="w1")
        )
        await rendering.wait()
        if during_shutdown:
            orchestrator.begin_shutdown(time.monotonic() + 2.0)
        fail_render.set()
        return (await asyncio.gather(run, return_exceptions=True))[0]

    outcome = asyncio.run(scenario())

    if expect_retry:
        # Handed back with its reservation; the error reaches the worker's
        # request, whose non-2xx answer makes the dispatcher retry.
        assert isinstance(outcome, McpShuttingDownError)
        assert releases == ["j1"]
        assert released_credits == []
    else:
        assert releases == []
        (_user_id, _job_id, kwargs), = released_credits
        assert kwargs["terminal_job_fields"]["status"] == "failed"


def test_a_take_no_worker_finished_says_it_could_not_finish(client, monkeypatch):
    _, app = client
    orchestrator = app.state.orchestrator
    app.state.job_store.create_job(job_id="j1", user_id="u1", session_id="s1", status="queued")
    released = []
    monkeypatch.setattr(
        "src.backend.credits.release_credits",
        lambda user_id, job_id, **kwargs: released.append(kwargs)
        or ReleaseCreditsResult(status="released"),
    )

    # What the dispatcher calls when it gives up on reaching a worker.
    asyncio.run(orchestrator._fail_undelivered_synthesis_job("j1"))

    (kwargs,) = released
    assert kwargs["terminal_job_fields"]["message"] == backend_message("job.synthesis_not_finished")
    assert backend_message("job.synthesis_not_finished").startswith("Couldn't finish the take.")
