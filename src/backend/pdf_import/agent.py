"""The repair agent: Gemini with four tools, in a loop that ends on a passing file, the budget or the time.

Ported from the phase 0 test harness (prompt v2.5, 2026-12-19). It blocks, so the job runs it on its own
thread, with its own event loop. Google ADK is imported only here, when a repair runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import shlex
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .bars import ChosenPart
from .budget import MODEL, WRAP_RESERVE_USD, cost_usd, max_seconds
from .logs import log_error, log_step
from .sandbox import Sandbox, SandboxError
from .validate import Problem, Validation, validate
from .validate import engrave_check as engraving

logger = logging.getLogger(__name__)

WORKSPACE = "/workspace"
PDF_IN = "input/score.pdf"
DRAFT_IN = "input/score_by_fermata.musicxml"
PROMPT = Path(__file__).resolve().parents[1] / "config" / "system_prompt_pdf_import_agent.txt"
PROMPT_PART = PROMPT.with_name("system_prompt_pdf_import_agent_part.txt")

PICTURE = "python /opt/runner/picture.py"  # in the sandbox image
PICTURE_OUT = "check/engraved.pdf"
MAX_PICTURE_BYTES = 10 * 1024 * 1024

OUTPUT_CAP = 16 * 1024
PICTURE_SECONDS = 60
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
MAX_SCORE_BYTES = 5 * 1024 * 1024

WRAP_NOTE = (
    "[harness] The budget is nearly used up: ${spent:.2f} of ${budget:.2f} spent. Stop working now "
    "and submit your current file with the submit tool. In `remaining`, report what is still left "
    "to do: for each item the bar, the staff, what may be wrong or is unchecked, and why it "
    "wasn't done. This is your last turn."
)
WRAP_REFUSAL = "the budget is nearly used up: submit now"
HOW_TO_READ = (
    "A sign's @N is its staff position: 0 is the bottom line, 1 the space above it, 8 the top "
    "line, negative below the staff. Staves are numbered from the top across all parts. A PDF "
    "line (or system) is one line of music on the page."
)
NO_FONT = (
    "The engraved PDF shows a box for each of these characters, because the sandbox has no font for them. "
    "Your file has the characters themselves: "
)


class Stopped(Exception):
    """The user stopped the repair, or replaced the score."""


class Live:
    """What the user sees while the agent works. Called on the agent's thread, as each thing happens."""

    def note(self, text: str) -> None:
        """The agent's own line, as it starts a tool call."""

    def checked(self, score: bytes, engraved: bytes | None) -> None:
        """A score the agent had checked, and the PDF drawn from it, if it could be drawn."""

    def submitted(self, score: bytes) -> None:
        """A file the agent handed in, before our check of it."""


@dataclass
class Outcome:
    """How a run ended. `reason` says why it ran out: budget, time or gave_up."""

    passed: bool
    reason: str | None
    file: bytes | None = None
    validation: Validation | None = None
    changes: list[str] = field(default_factory=list)
    doubts: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)

    @property
    def fixed(self) -> bool:
        """The agent says it changed something, and its file opens: the round is charged."""
        return bool(self.changes and self.file and self.validation and not self.validation.p0)


def model_name() -> str:
    return os.getenv("PDF_IMPORT_AGENT_MODEL", MODEL)


def prompt_version() -> str:
    return hashlib.sha256(PROMPT.read_bytes() + PROMPT_PART.read_bytes()).hexdigest()[:12]


def api_key() -> str:
    key = os.getenv("PDF_IMPORT_GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("PDF_IMPORT_GEMINI_API_KEY is not set")
    return key


def gemini():
    """The real model. Its key is the PDF import project's, never the chat's."""
    from google.adk.models import Gemini
    from google.genai import types

    # At debug level these log whole requests: the score and the model's thoughts.
    for name in ("google_adk", "google.adk", "google_genai"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return Gemini(
        model=model_name(),
        client_kwargs={"api_key": api_key(), "vertexai": False},
        retry_options=types.HttpRetryOptions(attempts=4, initial_delay=2),
    )


def make_prompt(budget_usd: float, part: ChosenPart | None = None) -> str:
    text = PROMPT.read_text(encoding="utf-8").strip()
    wanted = ""
    if part:  # only when part of the score is chosen
        wanted = PROMPT_PART.read_text(encoding="utf-8").strip() + "\n\n"
        wanted = wanted.replace("{BARS}", part.bars).replace("{MEASURES}", part.measures)
    text = text.replace("{PART}", wanted)
    return text.replace("{WS}", WORKSPACE).replace("${BUDGET}", f"${budget_usd:.2f}")


def _lines(problems: list[Problem]) -> list[str]:
    # The check already labels its marks.
    return [p.detail if p.detail.startswith("[") else f"[{p.category}] {p.detail}" for p in problems]


def _cut(text: str) -> str:
    if len(text) <= OUTPUT_CAP:
        return text
    return text[:OUTPUT_CAP] + f"\n[cut: {len(text)} characters in all, first {OUTPUT_CAP} shown]"


class RepairRun:
    """One run of the agent. `run` blocks; `stop` may be called from another thread."""

    def __init__(
        self,
        sandbox: Sandbox,
        model,
        facts: dict,
        pdf: Path,
        workdir: Path,
        budget_usd: float,
        part: ChosenPart | None = None,
        live: Live | None = None,
    ):
        self.live = live or Live()
        self.sandbox = sandbox
        self.model = model
        self.facts = facts
        self.pdf = pdf
        self.workdir = workdir
        self.budget_usd = budget_usd
        self.part = part
        self.started = time.monotonic()
        self.stage = "starting"
        self.spent = 0.0
        self.tokens = 0
        self.input_tokens = self.cached_tokens = self.output_tokens = 0
        self.model_calls = 0
        self.wrapping = False
        self._wrap_turns = 0
        self._ended: str | None = None  # passed | submitted | budget
        self.checks = 0
        self.submits = 0
        self._images: list[tuple[str, bytes]] = []
        self._submit: dict | None = None  # the last submitted file, with its report
        self._remaining: list[str] = []  # from the last submit call, even when its file couldn't be read
        self._checked: Path | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self.log = (workdir / "agent_events.jsonl").open("w", encoding="utf-8")

    # ---- the job's side ------------------------------------------------------------------
    def stop(self) -> None:
        """End the run now: a model call in flight is dropped, and closing the sandbox ends its command."""
        self._stop.set()
        with self._lock:
            if self._task and self._loop and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._task.cancel)
        self.sandbox.close()

    def run(self) -> Outcome:
        try:
            timed_out = asyncio.run(self._main())
            if self._stop.is_set():
                raise Stopped
            return self._outcome(timed_out)
        except Exception as exc:
            if self._stop.is_set() and not isinstance(exc, Stopped):
                raise Stopped from exc
            raise
        finally:
            self.log.close()

    def seconds(self) -> float:
        return time.monotonic() - self.started

    def _seconds_left(self) -> int:
        return max(1, int(max_seconds() - self.seconds()))

    def _event(self, kind: str, **data) -> None:
        data.update(kind=kind, t=round(self.seconds(), 2), spent_usd=round(self.spent, 4))
        self.log.write(json.dumps(data, default=str, ensure_ascii=False) + "\n")
        self.log.flush()
        log_step(data)

    async def _main(self) -> bool:
        """Drive the agent. True when the time limit ended it."""
        from google.adk.agents import LlmAgent
        from google.adk.agents.run_config import RunConfig
        from google.adk.runners import InMemoryRunner
        from google.genai import types

        agent = LlmAgent(
            name="pdf_repair",
            model=self.model,
            instruction="",
            tools=self._tools(),
            generate_content_config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_level="HIGH", include_thoughts=True),
            ),
            before_model_callback=self._before_model,
            after_model_callback=self._after_model,
        )
        runner = InMemoryRunner(agent=agent, app_name="pdf_import")
        session = await runner.session_service.create_session(app_name="pdf_import", user_id="repair")
        prompt = make_prompt(self.budget_usd, self.part)
        self._event("start", budget_usd=self.budget_usd, prompt=prompt)

        async def drive():
            events = runner.run_async(
                user_id="repair",
                session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part.from_text(text=prompt)]),
                run_config=RunConfig(max_llm_calls=0),  # the budget and the time are the limits
            )
            async for _ in events:
                if self._ended:
                    break

        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(drive())
        if self._stop.is_set():
            self._task.cancel()
        done, _ = await asyncio.wait({self._task}, timeout=max(0, max_seconds() - self.seconds()))
        if not done:
            self._event("time_limit")
            self._task.cancel()
            await asyncio.wait({self._task})
            return True
        if not self._task.cancelled():
            self._task.result()  # raises what ended it, if anything did
        elif not self._stop.is_set():
            raise RuntimeError("the agent was cancelled")
        return False

    def _outcome(self, timed_out: bool) -> Outcome:
        """The file used is the last one submitted, else the last one engrave-checked."""
        if self._submit:
            last = dict(self._submit)
            validation = last.pop("validation")
            passed = validation.passed and not last["remaining"]
            outcome = Outcome(passed, None, validation=validation, **last)
        else:
            outcome = Outcome(False, None, remaining=self._remaining)
            if self._checked:
                outcome.file = self._checked.read_bytes()
                outcome.validation = self._validate(self._checked)
        if not outcome.passed:
            outcome.reason = "time" if timed_out else "budget" if self.wrapping else "gave_up"
        self._event(
            "end",
            passed=outcome.passed,
            reason=outcome.reason,
            changes=outcome.changes,
            doubts=outcome.doubts,
            remaining=outcome.remaining,
        )
        return outcome

    def _validate(self, path: Path) -> Validation:
        refusal = self.part and self.part.refusal(path.read_bytes())
        if refusal:
            return Validation(p0=[Problem("bars", [], [], None, refusal)])
        try:
            return validate(self.facts, path, self.pdf)
        except Exception as exc:
            log_error("validation_failed", exc)
            detail = f"the validation could not run: {type(exc).__name__}: {exc}"
            return Validation(p0=[Problem("engraving", [], [], None, detail)])

    # ---- the agent's side ----------------------------------------------------------------
    def _budget(self) -> dict:
        return {"spent_usd": round(self.spent, 2), "budget_usd": self.budget_usd}

    def _refused(self) -> dict | None:
        if self._stop.is_set():
            raise Stopped
        return {"error": WRAP_REFUSAL, "budget": self._budget()} if self.wrapping else None

    def _begin(self, note: str) -> dict | None:
        refused = self._refused()
        if not refused:
            self._show(self.live.note, note)
        return refused

    def _show(self, tell, *args) -> None:
        """A progress update that can't be shown never ends a paid run."""
        try:
            tell(*args)
        except Exception as exc:
            log_error("live_error", exc, logging.WARNING)

    def _show_checked(self, source: Path, drawn: bool) -> None:
        engraved = self.sandbox.get(PICTURE_OUT, MAX_PICTURE_BYTES) if drawn else None
        self.live.checked(source.read_bytes(), engraved)

    def _score(self, path: str, name: str) -> Path:
        data = self.sandbox.get(path, MAX_SCORE_BYTES)
        if b"<!ENTITY" in data:
            raise ValueError("the file declares XML entities, which MusicXML doesn't need")
        target = self.workdir / name
        target.write_bytes(data)
        return target

    def _tools(self) -> list:
        # The docstrings and signatures are what the model is given: the tested ones, word for word, except `doubts` in
        # submit and every `note`. submit has no note: at the end of the budget a call without one would be refused.
        def run(note: str, command: str, timeout_s: int = 60) -> dict:
            """Run a bash command in the Linux sandbox (working directory /workspace) and return stdout, stderr and the exit code. timeout_s is the command's time limit in seconds. Output longer than 16 KB is cut. note is your progress note."""
            return self._begin(note) or self._run(command, timeout_s)

        def look(note: str, path: str) -> dict:
            """Show a PNG image from the sandbox to you. The image is attached to your next turn. Give its path in the sandbox. note is your progress note."""
            return self._begin(note) or self._look(path)

        def engrave_check(note: str, score_path: str) -> dict:
            """Re-engrave a MusicXML file and compare the engraving with the original PDF. The file is engraved with the PDF's own line breaks, so the page layout never counts, and compared bar by bar and staff by staff: bars, noteheads and their positions, accidentals, clefs, key and time signatures, rests, dots, flags, beams, articulations, fermatas, dynamics, hairpins, slurs and ties, octave signs, lyrics and other text. Returns every difference found, and writes the engraving to /workspace/check/engraved.pdf so you can look at it. score_path is the file's path in the sandbox. note is your progress note."""
            return self._begin(note) or self._check(score_path)

        def submit(score_path: str, changes: list[str], doubts: list[str], remaining: list[str]) -> dict:
            """Hand in the MusicXML file. score_path is its path in the sandbox. changes lists what you changed (bars, staff, what); doubts lists the places where, after looking at the PDF, you yourself are still unsure what it shows (for each item the bar, the staff and what to compare with the PDF), or is empty; remaining lists what is still left to do (for each item the bar, the staff, what may be wrong or is unchecked, and why it wasn't done), or is empty. The file is then checked: if the check passes, the task is done; if it fails, you get the errors back and carry on working."""
            if self._stop.is_set():
                raise Stopped
            return self._submitted(score_path, changes, doubts, remaining)

        return [run, look, engrave_check, submit]

    def _run(self, command: str, timeout_s: int) -> dict:
        limit = max(1, min(int(timeout_s or 60), self._seconds_left()))
        reply = self.sandbox.run(command, limit)
        out = {k: _cut(str(reply.get(k, ""))) for k in ("stdout", "stderr")}
        out["exit_code"] = reply.get("returncode", reply.get("error"))
        self._event("run", command=command, **out)
        return out | {"budget": self._budget()}

    def _look(self, path: str) -> dict:
        from PIL import Image

        if not path.lower().endswith(".png"):
            return {"error": "look takes a .png file"}
        try:
            data = self.sandbox.get(path, MAX_IMAGE_BYTES)
            with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
                size = image.size
                if size[0] * size[1] > MAX_IMAGE_PIXELS:
                    raise ValueError(f"the image is {size[0]} x {size[1]} pixels, which is too large")
                if max(size) > 2000:
                    image.thumbnail((2000, 2000))
                    buffer = io.BytesIO()
                    image.save(buffer, "PNG")
                    data, size = buffer.getvalue(), image.size
        except SandboxError:
            raise
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        self._images.append((path, data))
        self._event("look", path=path, size=size)
        return {
            "ok": True,
            "path": path,
            "size": list(size),
            "note": "image attached",
            "budget": self._budget(),
        }

    def _check(self, score_path: str) -> dict:
        self.checks += 1
        try:
            source = self._score(score_path, f"check_{self.checks}.musicxml")
        except ValueError as exc:
            return {"error": f"cannot read {score_path}: {exc}", "budget": self._budget()}
        refusal = self.part and self.part.refusal(source.read_bytes())
        if refusal:
            self._event("engrave_check", path=score_path, refused=refusal)
            return {"error": refusal, "budget": self._budget()}
        found = Validation()
        self.stage = "checking"
        try:
            line_starts = engraving.check(self.facts, source, self.pdf, found)
        except Exception as exc:
            self._event("engrave_check", crash=repr(exc))
            log_error("check_error", exc, logging.WARNING)
            self._show(self._show_checked, source, False)
            reason = f"the file could not be engraved: {type(exc).__name__}: {exc}"
            return {"error": reason, "budget": self._budget()}
        finally:
            self.stage = "working"
        self._checked = source
        problems = found.p0 + found.p1 + found.p2
        lines = _lines(problems)
        kinds: dict[str, int] = {}
        for problem in problems:
            kinds[problem.category] = kinds.get(problem.category, 0) + 1
        picture = self._picture(score_path, line_starts)
        self._show(self._show_checked, source, bool(picture["engraved_pdf"]))
        self._event("engrave_check", path=score_path, by_kind=kinds, first=lines[:20], **picture)
        return {
            "differences": len(lines),
            "by_kind": kinds,
            "how_to_read": HOW_TO_READ,
            "list": lines[:80] + ([f"... and {len(lines) - 80} more"] if len(lines) > 80 else []),
            **picture,
            "budget": self._budget(),
        }

    def _picture(self, score_path: str, line_starts: list[int]) -> dict:
        """Draw the file in the sandbox, for the agent to look at. The comparison never depends on it."""
        lines = ",".join(map(str, line_starts))
        command = f"{PICTURE} {shlex.quote(score_path)} {PICTURE_OUT} --lines {shlex.quote(lines)}"
        reply = self.sandbox.run(command, min(PICTURE_SECONDS, self._seconds_left()))
        try:
            if reply.get("returncode") != 0:
                raise ValueError(str(reply.get("stderr") or reply.get("error"))[-500:])
            no_font = [str(c) for c in json.loads(reply["stdout"])["no_font"]][:40]
        except (ValueError, KeyError, TypeError) as exc:
            log_error("picture_failed", exc, logging.WARNING)
            return {"engraved_pdf": None, "engraved_pdf_error": f"the engraving could not be drawn: {exc}"}
        picture = {"engraved_pdf": f"{WORKSPACE}/{PICTURE_OUT}"}
        if no_font:
            logger.warning("pdf_import_picture_no_font characters=%s", no_font)
            picture["shown_as_boxes"] = NO_FONT + ", ".join(no_font)
        return picture

    def _submitted(self, score_path, changes, doubts, remaining) -> dict:
        self._remaining = list(remaining)
        self.submits += 1
        try:
            source = self._score(score_path, "submitted.musicxml")
        except ValueError as exc:
            self._event("submit", path=score_path, error=str(exc), remaining=remaining)
            return {"error": f"cannot read {score_path}: {exc}", "budget": self._budget()}
        self._show(self.live.submitted, source.read_bytes())
        self.stage = "checking"
        try:
            found = self._validate(source)
        finally:
            self.stage = "working"
        # The last submitted file is the one used, even if it fails the check.
        self._submit = dict(
            file=source.read_bytes(),
            validation=found,
            changes=list(changes),
            doubts=list(doubts),
            remaining=list(remaining),
        )
        errors = [p.detail for p in found.p0]
        warnings = _lines(found.p1 + found.p2)
        self._event(
            "submit",
            path=score_path,
            wrap_up=self.wrapping,
            errors=errors,
            warnings=warnings,
            changes=changes,
            doubts=doubts,
            remaining=remaining,
        )
        answer = {"accepted": not errors, "errors": errors[:40], "warnings": warnings[:20]}
        if self.wrapping:
            self._ended = "submitted"
            return answer | {"note": "the task has ended"}
        if not errors:
            self._ended = "passed"
            return answer
        note = "fix the errors and submit again; warnings don't block"
        return answer | {"note": note, "budget": self._budget()}

    # ---- around each model call ------------------------------------------------------------
    def _before_model(self, callback_context, llm_request):
        from google.adk.models import LlmResponse
        from google.genai import types

        if self._stop.is_set():
            raise Stopped
        self.stage = "working"
        if self.spent >= self.budget_usd and self._wrap_turns:
            self._ended = self._ended or "budget"
            self._event("budget_used_up")
            text = types.Part.from_text(text="[budget exhausted]")
            return LlmResponse(content=types.Content(role="model", parts=[text]))
        if not self.wrapping and self.budget_usd - self.spent <= WRAP_RESERVE_USD:
            self.wrapping = True  # also when one call jumped past the budget: the agent still gets this turn
            self._event("wrap_up")
        # The prompt is the only instruction: drop ADK's own identity line.
        llm_request.config.system_instruction = None
        # Thought summaries are only for our log. Their signatures stay.
        for content in llm_request.contents:
            if content.parts:
                kept = [p for p in content.parts if not (p.thought and p.text and not p.thought_signature)]
                content.parts = kept or content.parts
        last = llm_request.contents[-1]
        for path, data in self._images:
            last.parts.append(types.Part.from_text(text=f"[image: {path}]"))
            last.parts.append(types.Part.from_bytes(data=data, mime_type="image/png"))
        self._images = []
        if self.wrapping:
            self._wrap_turns += 1
            note = WRAP_NOTE.format(spent=self.spent, budget=self.budget_usd)
            last.parts.append(types.Part.from_text(text=note))
            # Every tool stays declared: removing them changes the request's prefix and misses the cache.
            only_submit = types.FunctionCallingConfig(mode="ANY", allowed_function_names=["submit"])
            llm_request.config.tool_config = types.ToolConfig(function_calling_config=only_submit)
        return None

    def _after_model(self, callback_context, llm_response):
        if llm_response.partial or self._ended == "budget":
            return None
        usage = llm_response.usage_metadata
        self.model_calls += 1
        self.spent += cost_usd(usage)
        if usage:
            self.tokens += usage.total_token_count or 0
            self.input_tokens += (usage.prompt_token_count or 0) + (usage.tool_use_prompt_token_count or 0)
            self.cached_tokens += usage.cached_content_token_count or 0
            self.output_tokens += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
        _log_usage(usage)
        parts = (llm_response.content.parts if llm_response.content else None) or []
        self._event(
            "model",
            n=self.model_calls,
            usage=usage.model_dump(exclude_none=True) if usage else None,
            text="".join(p.text for p in parts if p.text and not p.thought),
            thought="".join(p.text for p in parts if p.text and p.thought),
            calls=[dict(name=p.function_call.name, args=p.function_call.args) for p in parts if p.function_call],
            finish=str(llm_response.finish_reason),
            error=llm_response.error_message,
        )
        return None


def _log_usage(usage) -> None:
    """The line the daily cost report adds up, as `llm_gemini` writes it for the other calls."""
    counts = usage.model_dump() if usage else {}
    prompt, cached = counts.get("prompt_token_count"), counts.get("cached_content_token_count")
    fields = ("candidates_token_count", "thoughts_token_count", "tool_use_prompt_token_count", "total_token_count")
    logger.info(
        "gemini_usage",
        extra={
            "event": "gemini_usage",
            "provider": "gemini",
            "model": model_name(),
            "role": "pdf_import",
            "usage_metadata_present": bool(usage),
            "prompt_token_count": prompt,
            "cached_content_token_count": cached,
            "uncached_prompt_token_count": None if prompt is None else prompt - (cached or 0),
            **{name: counts.get(name) for name in fields},
        },
    )


def prepare(sandbox: Sandbox, pdf: bytes, draft: bytes) -> None:
    """The two input files, under neutral names that give away no title or composer."""
    sandbox.put(PDF_IN, pdf)
    sandbox.put(DRAFT_IN, draft)
