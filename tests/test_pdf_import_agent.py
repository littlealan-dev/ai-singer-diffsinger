"""The repair agent with a scripted model: no Gemini call, no key, no cost.

The sandbox is the image's own runner on a temporary folder, or, in the last test, the real container.
"""

import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("google.adk", reason="pip install --no-deps -r requirements-pdf-import-agent.txt")

from google.adk.models import BaseLlm, LlmResponse
from google.genai import types

from src.backend.pdf_import import agent, api, budget, job, sandbox
from src.backend.pdf_import.bars import chosen_part
from src.backend.pdf_import.validate import Problem, Validation
from tests.test_pdf_bars import _facts as four_bars_in_the_pdf
from tests.test_pdf_import import (  # noqa: F401 - fixtures
    _create,
    _wait,
    reading,
    service,
)

RUNNER = Path(__file__).resolve().parents[1] / "docker/pdf-import-sandbox/runner.py"
REAL = dict(check_ready=sandbox.check_ready, open_sandbox=sandbox.open_sandbox)  # the fixture replaces them
PICTURE = agent.PICTURE
CHANGES = ["bar 1: C4 to D4"]
COPY = "cp input/score_by_fermata.musicxml out.musicxml"
FIX = "sed 's/<step>C/<step>D/' input/score_by_fermata.musicxml > out.musicxml"  # every note right
PART = "sed '1,/<step>C/s/<step>C/<step>D/' input/score_by_fermata.musicxml > out.musicxml"


class FolderSandbox(sandbox.Sandbox):
    """The image's runner code on a temporary folder. It runs only the commands scripted below."""

    def __init__(self, folder):
        self.folder = Path(os.path.realpath(folder))
        self.closed = False
        spec = importlib.util.spec_from_file_location("sandbox_runner", RUNNER)
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)
        self.runner.WORKSPACE = str(self.folder)

    def call(self, route, body, timeout):
        if self.closed:
            raise sandbox.SandboxError("the sandbox is closed")
        body = dict(body)
        if "path" in body:
            body["path"] = body["path"].removeprefix("/workspace").lstrip("/")
        try:
            return self.runner.ROUTES[route](body)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    def close(self):
        self.closed = True


class ScriptedModel(BaseLlm):
    """Plays a list of steps: (what, dollars). `what` is a tool call, a text, an exception or a wait."""

    model: str = "scripted"
    steps: list = []
    seen: list = []

    async def generate_content_async(self, llm_request, stream=False):
        config = llm_request.config
        forced = config.tool_config.function_calling_config if config.tool_config else None
        last = llm_request.contents[-1].parts
        self.seen.append(
            dict(
                tools=[f.name for t in config.tools for f in t.function_declarations],
                forced=list(forced.allowed_function_names) if forced else None,
                note=any("nearly used up" in (p.text or "") for p in last),
                images=sum(1 for p in last if p.inline_data),
                system=config.system_instruction,
                replies=[p.function_response.response for p in last if p.function_response],
                first=llm_request.contents[0].parts[0].text,
            )
        )
        what, usd = self.steps.pop(0)
        if isinstance(what, Exception):
            raise what
        if isinstance(what, (int, float)):
            await asyncio.sleep(what)
            what = "waited"
        if isinstance(what, str):
            part = types.Part.from_text(text=what)
        else:
            part = types.Part(function_call=types.FunctionCall(name=what[0], args=what[1]))
        tokens = round(usd / budget.INPUT_USD * 1e6)
        usage = types.GenerateContentResponseUsageMetadata(prompt_token_count=tokens, total_token_count=tokens)
        yield LlmResponse(content=types.Content(role="model", parts=[part]), usage_metadata=usage)


def run_step(command):
    return ("run", {"note": f"Running {command[:9]}", "command": command})


def submit_step(changes=CHANGES, remaining=(), path="out.musicxml"):
    args = dict(score_path=path, changes=list(changes), doubts=[], remaining=list(remaining))
    return ("submit", args)


CHECK = ("engrave_check", {"note": "Checking my score.", "score_path": "out.musicxml"})
DRAWER = """import json, os, sys
score, out, option, lines = sys.argv[1:]
assert open(score).read().startswith("<") and (out, option, lines) == ("check/engraved.pdf", "--lines", "0,2")
os.makedirs("check", exist_ok=True)
open(out, "wb").write(b"%PDF engraving of " + open(score, "rb").read())
print(json.dumps(dict(pages=1, no_font=["\u12a0 (U+12A0)"] if "no font" in score else [])))
"""


def check_file(facts, path, pdf=None):
    """Stands in for the validator: a C is wrong, and a file that isn't a score can't be opened."""
    text = Path(path).read_text()
    if "<score-partwise" not in text:
        return Validation(p0=[Problem("xml", [], [], None, "G1: not a score")])
    bars = [i for i, bar in enumerate(text.split("<measure ")[1:], 1) if "<step>C" in bar]
    return Validation(p1=[Problem("signs", [i], [1], 1, f"measure {i}: C printed as D") for i in bars])


@pytest.fixture
def scripted(reading, monkeypatch, tmp_path):  # noqa: F811
    """The service in agent mode. Returns a function that runs one repair to its end."""
    client, store, user = reading
    model = ScriptedModel(steps=[], seen=[])
    boxes = []
    told = []

    def open_sandbox(identifier, ttl):
        folder = tmp_path / identifier
        folder.mkdir()
        boxes.append(FolderSandbox(folder))
        return boxes[-1]

    def engrave(facts, path, pdf, result):
        result.p1.extend(check_file(facts, path).p1)
        return [0, 2]

    drawer = tmp_path / "picture.py"  # stands in for the image's
    drawer.write_text(DRAWER)

    async def explain(session_id, user_id, payload):
        told.append(payload)
        return "The chat model's words."

    monkeypatch.setenv("PDF_IMPORT_REPAIR_MODE", "agent")
    monkeypatch.setenv("PDF_IMPORT_GEMINI_API_KEY", "not-a-key")
    monkeypatch.setattr(sandbox, "check_ready", lambda: None)
    monkeypatch.setattr(sandbox, "open_sandbox", open_sandbox)
    monkeypatch.setattr(agent, "gemini", lambda: model)
    monkeypatch.setattr(agent, "validate", check_file)
    monkeypatch.setattr(agent.engraving, "check", engrave)
    monkeypatch.setattr(agent, "PICTURE", f'"{sys.executable}" "{drawer}"')
    monkeypatch.setattr(job, "HEARTBEAT_SECONDS", 0.05)
    start = job.start
    monkeypatch.setattr(job, "start", lambda s, r, b, commit, _: start(s, r, b, commit, explain))

    def go(steps, *, wait=True, ranges=((1, 4),)):
        model.steps[:] = steps
        record = _create(client, b"%PDF-example")
        path = f"/pdf-imports/{record['id']}"
        quote = client.post(path + "/quote", json={"barRanges": ranges}).json()
        body = {"quoteId": quote["quoteId"], "credits": quote["credits"], "title": "Example"}
        started = client.post(path + "/repair", json=body)
        assert started.status_code == 200, started.text
        return (_wait(client, path) if wait else started.json()), path, quote["credits"]

    go.client, go.store, go.user, go.model, go.boxes, go.told = client, store, user, model, boxes, told
    yield go
    assert all(box.closed for box in boxes)


def balance(go):
    data = go.user.get().to_dict()["credits"]
    assert data["reserved"] == 0
    return data["balance"]


def song(go, record):
    return go.store.session(record).get().to_dict()


def test_a_reply_costs_the_price_from_12_january_2027():
    """$3.75 a million new input tokens, $0.15 cached and $15 output, thinking included."""
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=3_000_000,
        cached_content_token_count=2_000_000,
        candidates_token_count=60_000,
        thoughts_token_count=40_000,
    )
    assert budget.cost_usd(usage) == pytest.approx(3.75 + 0.30 + 1.50)


def test_a_file_that_does_not_open_goes_back_to_the_agent_and_a_good_one_ends_it(scripted):
    broken = f"{COPY}; echo broken > broken.musicxml"
    done, path, price = scripted(
        [
            (run_step(broken), 0.1),
            (submit_step(path="broken.musicxml"), 0.1),
            (run_step(FIX), 0.1),
            (CHECK, 0.1),
            (submit_step(), 0.1),
        ]
    )
    assert done["status"] == "done", done["error"]
    assert done["result"] | {"scoreId": None} == dict(
        scoreId=None, bars=4, parts=["Voice"], rounds=1, charged=price
    )
    assert balance(scripted) == 500 - price
    seen = scripted.model.seen
    assert seen[2]["replies"][0]["accepted"] is False
    assert seen[2]["replies"][0]["errors"] == ["G1: not a score"]
    assert seen[4]["replies"][0]["differences"] == 0
    assert seen[0]["tools"] == ["run", "look", "engrave_check", "submit"]
    assert seen[0]["system"] is None and seen[0]["forced"] is None
    assert "You have a budget of $2." in seen[0]["first"] and "/workspace/input/score.pdf" in seen[0]["first"]
    assert "Only part of the score" not in seen[0]["first"] and "{" not in seen[0]["first"]
    (told,) = scripted.told
    assert told["type"] == "pdf_import_result" and told["changes"] == CHANGES
    assert told["credits_charged"] == price
    state = song(scripted, done)
    assert state["scoreId"] == done["result"]["scoreId"] and not state.get("activePdfImportId")
    assert done["followUp"]["content"] == "The chat model's words."
    assert [m["content"] for m in state["history"]][-2:] == ["pdf_import_done", "The chat model's words."]
    saved = scripted.store.get(done["id"], scripted.user.id)
    assert saved["repair"]["spentUsd"] == 0.5
    # Only the submitted file's check is saved.
    assert saved["checks"] == [dict(round=1, counts=dict(p0=0, p1=0, p2=0), p0=[], p1=[], p2=[])]


def test_differences_from_the_pdf_are_saved_and_do_not_block(scripted, monkeypatch):
    monkeypatch.setattr(job, "MAX_LOGGED", 3)
    done, path, price = scripted([(run_step(COPY), 0.1), (submit_step(), 0.1)])
    assert done["status"] == "done" and done["result"]["scoreId"], done["error"]
    assert balance(scripted) == 500 - price
    (check,) = scripted.store.get(done["id"], scripted.user.id)["checks"]
    assert check["round"] == 1 and check["counts"] == dict(p0=0, p1=4, p2=0)
    assert check["p1"][0] == dict(
        category="signs", bars=[1], staves=[1], page=1, detail="measure 1: C printed as D"
    )
    assert len(check["p1"]) == 3
    # For our own study: neither the user nor the chat model gets them.
    (told,) = scripted.told
    assert "printed as" not in json.dumps([told, done, scripted.client.get(path).json()])


def test_budget_runs_out_partly_fixed(scripted):
    # Every circle in the example costs little: the budget is $2.50 or so, and $2.30 leaves under $0.50.
    ended, path, price = scripted(
        [(run_step(PART), 2.3), (submit_step(remaining=["bar 3: not checked"]), 0.1)]
    )
    assert ended["status"] == "choosing" and ended["round"] == 2 and ended["canContinue"] is False
    assert ended["lastRound"] == dict(
        round=1, fixed=True, reason="budget", charged=price, chargedSoFar=price, itemsLeft=1
    )
    assert ended["scoreSoFar"] == {"round": 1} and ended["result"] is None
    assert ended["questions"] == []  # the check's findings are saved, not circled
    (check,) = scripted.store.get(ended["id"], scripted.user.id)["checks"]
    assert check["counts"]["p1"] == 3
    assert balance(scripted) == 500 - price
    wrap = scripted.model.seen[1]
    assert wrap["note"] and wrap["forced"] == ["submit"] and len(wrap["tools"]) == 4
    file = scripted.client.get(path + "/score-so-far.musicxml")
    assert file.status_code == 200 and file.text.count("<step>D") == 1
    (told,) = scripted.told
    assert told["type"] == "pdf_import_round_ended" and told["ran_out_of"] == "budget"
    assert told["fixed_something"] and told["can_download_unfinished_score"] and not told["can_carry_on"]
    assert told["changes"] == CHANGES and told["still_to_do"] == ["bar 3: not checked"]
    assert told["credits_charged"] == price
    assert "printed as" not in json.dumps(told)
    state = song(scripted, ended)
    assert not state.get("scoreId") and state["activePdfImportId"] == ended["id"]
    message, card = state["history"][-2:]
    assert message["content"] == "The chat model's words." and "pdfImportId" not in message
    assert card["content"] == "pdf_import_round_ended" and card["pdfImportRound"] == 2
    # Nothing can carry on from here yet, but the import can be cancelled.
    assert scripted.client.post(path + "/quote", json={}).json() == {"code": "import_not_choosing"}
    assert scripted.client.delete(path).json()["status"] == "cancelled"
    assert scripted.client.get(path + "/score-so-far.musicxml").status_code == 410
    assert balance(scripted) == 500 - price


@pytest.mark.parametrize(
    "last",
    [
        submit_step(changes=[], remaining=["everything"]),  # hands Fermata's file back
        submit_step(path="broken.musicxml"),  # says it fixed something, but the file doesn't open
        "I ran out of budget.",  # answers in words
    ],
)
def test_budget_runs_out_with_nothing_fixed(scripted, last):
    work = f"{COPY}; echo broken > broken.musicxml"
    ended, path, _ = scripted([(run_step(work), 2.3), (last, 0.1)])
    assert ended["status"] == "choosing" and ended["round"] == 2
    assert ended["lastRound"]["fixed"] is False and ended["lastRound"]["charged"] == 0
    assert ended["scoreSoFar"] is None
    assert [q["kind"] for q in ended["questions"]] == ["part", "ink"]  # the same as before
    assert balance(scripted) == 500
    assert scripted.client.get(path + "/score-so-far.musicxml").json() == {"code": "nothing_to_download"}
    (told,) = scripted.told
    assert told["credits_charged"] == 0 and not told["can_download_unfinished_score"]
    assert told["changes"] == []


def test_one_dear_call_still_leaves_the_agent_its_last_turn(scripted):
    ended, _, price = scripted([(run_step(PART), 5), (submit_step(path="missing.musicxml"), 0.1)])
    # The last turn named a missing file and the budget is gone: no third call is made.
    assert ended["lastRound"]["fixed"] is False and ended["lastRound"]["reason"] == "budget"
    assert len(scripted.model.seen) == 2 and scripted.model.seen[1]["note"]
    assert balance(scripted) == 500


def test_time_runs_out(scripted, monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_MAX_WALL_SECONDS", "3")
    ended, path, _ = scripted([(run_step(PART), 0.1), (CHECK, 0.1), (30, 0.1)])
    assert ended["status"] == "choosing" and ended["lastRound"]["reason"] == "time"
    assert ended["lastRound"]["fixed"] is False
    assert balance(scripted) == 500
    assert scripted.told[0]["ran_out_of"] == "time"
    assert scripted.client.get(path + "/score-so-far.musicxml").status_code == 409


def test_a_passing_file_with_work_left_is_not_finished(scripted):
    ended, _, price = scripted([(run_step(FIX), 0.1), (submit_step(remaining=["bar 4: a doubt"]), 0.1)])
    assert ended["status"] == "choosing" and ended["lastRound"]["reason"] == "gave_up"
    assert ended["lastRound"]["fixed"] and ended["lastRound"]["itemsLeft"] == 1
    assert balance(scripted) == 500 - price


def test_stop_drops_the_model_call_and_charges_nothing(scripted):
    started, path, _ = scripted([(run_step(COPY), 0.1), (60, 0.1)], wait=False)
    deadline = time.monotonic() + 20
    while len(scripted.model.seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert scripted.client.post(path + "/stop").json()["status"] == "stopped"
    while started["id"] in job._tasks and time.monotonic() < deadline:
        time.sleep(0.05)
    assert started["id"] not in job._tasks, "the agent was still running"
    assert balance(scripted) == 500 and scripted.told == []
    assert scripted.client.get(path).json()["status"] == "stopped"


def test_shutting_the_backend_down_ends_the_agent(monkeypatch, tmp_path):
    (tmp_path / "box").mkdir()
    box = FolderSandbox(tmp_path / "box")
    model = ScriptedModel(steps=[(60, 0.1)], seen=[])
    run = agent.RepairRun(box, model, {}, tmp_path / "score.pdf", tmp_path, 2.7)
    monkeypatch.setattr(job, "_progress", lambda *args: True)

    async def main():
        task = asyncio.create_task(job._drive(None, dict(repair=dict(budgetUsd=2.7)), run))
        while not model.seen:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    deadline = time.monotonic() + 10
    while not run.log.closed and time.monotonic() < deadline:
        time.sleep(0.05)
    assert box.closed and run.log.closed


def test_a_crash_charges_nothing_and_is_explained(scripted, caplog):
    ended, _, _ = scripted([(run_step(COPY), 0.1), (RuntimeError("429 example"), 0)])
    assert ended["status"] == "failed" and ended["error"] == {"code": "job_failed"}
    assert ended["followUp"]["content"] == "The chat model's words."
    # The original error is for us only: not for the user, and not for the chat model.
    kept = scripted.store.get(ended["id"], scripted.user.id)
    assert kept["error"]["step"] == "ai" and "429 example" in kept["error"]["message"]
    assert "429 example" in caplog.text and "Traceback" in caplog.text
    assert "429 example" not in str(scripted.told) + str(ended)
    assert scripted.told[0]["type"] == "pdf_import_failed" and scripted.told[0]["credits_charged"] == 0
    assert balance(scripted) == 500


def test_a_repair_ends_even_when_the_chat_model_fails(scripted, monkeypatch):
    async def silent(*args):
        raise RuntimeError("no answer")

    start = job.start
    # The fixture's own replacement ignores what it is given, so replace the step below it.
    explain = job._explain
    monkeypatch.setattr(job, "_explain", lambda _, record, payload: explain(silent, record, payload))
    assert job.start is start
    done, _, price = scripted([(run_step(FIX), 0.1), (submit_step(), 0.1)])
    assert done["status"] == "done" and done["followUp"] is None
    assert balance(scripted) == 500 - price


def test_the_chat_model_gets_the_facts_and_not_the_replaced_score(scripted, monkeypatch):
    """The real chat step, with a stub in place of the chat model."""
    orchestrator = scripted.client.app.state.orchestrator
    asked = []

    class Chat:
        def generate(self, prompt, history, *args, **kwargs):
            asked.append((str(vars(prompt) if hasattr(prompt, "__dict__") else prompt), history[-1]["content"]))
            return json.dumps(dict(tool_calls=[], final_message="It ran out of budget.", include_score=False))

    async def none(*args, **kwargs):
        return []

    monkeypatch.setattr(orchestrator, "_llm_client", Chat())
    monkeypatch.setattr(orchestrator, "_get_voicebank_ids", none)
    monkeypatch.setattr(orchestrator, "_get_voicebank_details", none)
    snapshots = orchestrator._sessions.get_snapshot
    build = orchestrator._build_message_only_rich_prompt
    given = []

    async def with_old_score(session_id, user_id):
        old = dict(current_score={"score": {"title": "old"}, "version": 1}, score_summary={"title": "old"})
        return await snapshots(session_id, user_id) | old

    async def seen(snapshot, score, **kwargs):
        given.append((snapshot["current_score"], score))
        return await build(snapshot, score, **kwargs)

    monkeypatch.setattr(orchestrator._sessions, "get_snapshot", with_old_score)
    monkeypatch.setattr(orchestrator, "_build_message_only_rich_prompt", seen)
    explain = job._explain
    real = orchestrator.explain_pdf_import
    monkeypatch.setattr(job, "_explain", lambda _, record, payload: explain(real, record, payload))
    ended, _, price = scripted([(run_step(PART), 2.3), (submit_step(remaining=["bar 3: not checked"]), 0.1)])
    assert ended["followUp"]["content"] == "It ran out of budget."
    ((_, message),) = asked
    assert "pdf_import_round_ended" in message and "bar 3: not checked" in message
    assert f'"credits_charged": {price}' in message
    assert given == [(None, None)]


def test_look_attaches_the_picture_to_the_next_turn(scripted):
    from PIL import Image

    picture = io.BytesIO()
    Image.new("RGB", (2600, 1300), "white").save(picture, "PNG")
    code = "from PIL import Image; Image.new('RGB', (2600, 1300), 'white').save('page.png')"

    done, _, _ = scripted(
        [
            (run_step(f'"{sys.executable}" -c "{code}"; echo no > fake.png'), 0.1),
            (("look", {"note": "Looking.", "path": "page.png"}), 0.1),
            (("look", {"note": "Looking.", "path": "fake.png"}), 0.1),
            (("look", {"note": "Looking.", "path": "../../etc/passwd.png"}), 0.1),
            (run_step(FIX), 0.1),
            (submit_step(), 0.1),
        ]
    )
    assert done["status"] == "done"
    seen = scripted.model.seen
    assert seen[2]["images"] == 1 and seen[2]["replies"][0]["size"] == [2000, 1000]
    assert seen[3]["images"] == 0 and "error" in seen[3]["replies"][0]
    assert "path outside" in seen[4]["replies"][0]["error"]


def test_the_agent_is_told_what_its_picture_cannot_show(scripted, caplog):
    def check(path):
        return ("engrave_check", {"note": "Checking.", "score_path": path})

    steps = [
        run_step(f"{FIX}; cp out.musicxml 'no font.musicxml'"),
        check("out.musicxml"),
        check("no font.musicxml"),
        run_step("sed 's/^/ /' out.musicxml > 'cannot be drawn.musicxml'"),
        check("cannot be drawn.musicxml"),
        submit_step(),
    ]
    done, _, _ = scripted([(step, 0.1) for step in steps])
    assert done["status"] == "done", done["error"]
    seen = scripted.model.seen
    fine, boxes, failed = (seen[i]["replies"][0] for i in (2, 3, 5))
    assert fine["engraved_pdf"] == boxes["engraved_pdf"] == "/workspace/check/engraved.pdf"
    assert "shown_as_boxes" not in fine and boxes["shown_as_boxes"].endswith("\u12a0 (U+12A0)")
    # Without a picture, the comparison still counts.
    assert failed["differences"] == 0 and failed["engraved_pdf"] is None
    assert "could not be drawn" in failed["engraved_pdf_error"]
    assert "pdf_import_picture_no_font" in caplog.text and "pdf_import_picture_failed" in caplog.text


def test_the_user_sees_the_notes_and_each_new_checked_version(scripted):
    same = "input/score_by_fermata.musicxml"
    many = [f"Bar {n} is right." for n in range(1, 11)]
    steps = [
        *[("run", {"note": note, "command": "true"}) for note in many],
        ("engrave_check", {"note": "Checking the first reading.", "score_path": same}),
        run_step(PART),
        CHECK,
        CHECK,  # nothing new, and the note is the last one again
        ("engrave_check", {"note": "  Bar 2 was\n wrong. ", "score_path": "broken.musicxml"}),
        run_step(FIX),
        CHECK,
        ("run", {"note": "Checking my score.", "command": "sleep 2"}),
        submit_step(),
    ]
    _, path, _ = scripted([(step, 0.1) for step in steps], wait=False)
    client = scripted.client
    deadline = time.monotonic() + 30
    while (live := client.get(path).json())["repair"]["liveScore"] is None or live["repair"]["liveScore"]["version"] < 2:
        assert live["status"] == "repairing" and time.monotonic() < deadline
        time.sleep(0.05)
    assert [n["text"] for n in live["repair"]["notes"]] == [
        *many, "Checking the first reading.", "Running sed '1,/<", "Checking my score.", "Bar 2 was wrong.",
        "Running sed 's/<s", "Checking my score.",
    ]
    first, second = (client.get(f"{path}/live-score/{n}.pdf") for n in (1, 2))
    assert first.content.startswith(b"%PDF engraving of <score") and first.content != second.content
    assert b"<step>C" in first.content and b"<step>C" not in second.content
    assert client.get(f"{path}/live-score/3.pdf").status_code == 409
    done = _wait(client, path)
    assert done["status"] == "done", done["error"]
    # Afterwards, the versions are only for our own study.
    assert client.get(f"{path}/live-score/2.pdf").status_code == 409
    kept = scripted.store.get(done["id"], scripted.user.id)
    assert scripted.store.download(kept, "round_1_check_2.pdf")
    assert b"<step>C" in scripted.store.download(kept, "round_1_check_1.musicxml")
    assert b"<step>C" not in scripted.store.download(kept, "round_1_check_2.musicxml")


def test_every_score_is_kept_and_every_step_is_logged_as_it_happens(scripted, caplog):
    from src.mcp.logging_utils import JsonFormatter, attach_context_filter

    attach_context_filter(caplog.handler)
    broken = f"{COPY}; echo broken > broken.musicxml"
    undrawn = ("engrave_check", {"note": "Checking a broken file.", "score_path": "broken.musicxml"})
    steps = [run_step(broken), undrawn, submit_step(path="broken.musicxml"), run_step(FIX), CHECK, submit_step()]
    done, _, _ = scripted([(step, 0.1) for step in steps])
    assert done["status"] == "done", done["error"]
    kept = scripted.store.get(done["id"], scripted.user.id)

    def file(name):
        return scripted.store.download(kept, name)

    # The one that couldn't be drawn has its MusicXML too, and the picture on screen keeps its own number.
    assert file("round_1_check_1.musicxml") == b"broken\n"
    with pytest.raises(FileNotFoundError):
        file("round_1_check_1.pdf")
    assert kept["repair"]["liveScore"]["version"] == 2
    assert file("round_1_check_2.pdf") == b"%PDF engraving of " + file("round_1_check_2.musicxml")
    assert file("round_1_submit_1.musicxml") == b"broken\n"
    assert file("round_1_submit_2.musicxml") == file("result.musicxml")

    lines = [r for r in caplog.records if getattr(r, "event", "") == "pdf_import_step"]
    logged = [r.kind for r in lines]
    assert logged == [json.loads(line)["kind"] for line in file("agent_events_1.json").splitlines()]
    assert logged.count("model") == 6 and logged[0] == "start" and logged[-1] == "end"
    assert {r.levelname for r in lines} == {"INFO"}
    # Every line of the run names the import and the Song, also the ones from the agent's own thread.
    ours = [r for r in caplog.records if r.getMessage().startswith(("pdf_import_", "gemini_usage"))]
    in_import = ours[[r.event for r in ours].index("pdf_import_created"):]
    assert {(r.job_id, r.session_id) for r in in_import} == {(f"pdf-import-{done['id']}-1", done["sessionId"])}
    entry = json.loads(JsonFormatter().format(lines[0]))
    assert entry["event"] == "pdf_import_step" and entry["job_id"].startswith(f"pdf-import-{done['id']}")
    assert sum(getattr(r, "event", "") == "gemini_usage" and r.role == "pdf_import" for r in caplog.records) == 6

    [usage] = kept["usage"]
    assert usage["round"] == 1 and usage["model_calls"] == 6 and usage["checks"] == 2 and usage["submits"] == 2
    assert usage["input_tokens"] == usage["tokens"] and kept["repair"]["versions"]["prompt"]


def test_a_repair_goes_on_when_its_progress_cannot_be_saved(scripted, monkeypatch):
    def fail(*_):
        raise RuntimeError("the database is away")

    monkeypatch.setattr(job.LiveRecord, "_update", fail)
    done, _, _ = scripted([(run_step(FIX), 0.1), (CHECK, 0.1), (submit_step(), 0.1)])
    assert done["status"] == "done" and done["repair"]["notes"] == [] and done["repair"]["liveScore"] is None


def cut_step(ranges):
    """The agent's own script: every note right, and only the chosen bars, given by their places."""
    keep = [i for first, last in ranges for i in range(first, last + 1)]
    script = (
        "from xml.etree import ElementTree as E; t=E.parse('out.musicxml'); p=t.getroot().find('part'); "
        f"[p.remove(m) for i,m in enumerate(p.findall('measure'),1) if i not in {keep}]; t.write('out.musicxml')"
    )
    return run_step(f'{FIX}; "{sys.executable}" -c "{script}"')


@pytest.fixture
def matched(monkeypatch):
    """The first check matched the draft's four bars, numbered 0 to 3, to the four in the PDF."""
    monkeypatch.setattr(api.fermata, "facts", lambda _: four_bars_in_the_pdf())
    monkeypatch.setattr(api, "validate", lambda *_: Validation(line_up={i: i for i in range(1, 5)}))


@pytest.mark.parametrize(
    "ranges, bars, measures, count",
    [([(2, 3)], "1–2", "2–3", 2), ([(1, 1), (3, 4)], "0 and 2–3", "1 and 3–4", 3)],
    ids=["one range", "two ranges with the pickup"],
)
def test_only_the_chosen_bars_are_repaired(scripted, matched, ranges, bars, measures, count):
    steps = [run_step(FIX), CHECK, submit_step(), cut_step(ranges), CHECK, submit_step()]
    done, path, price = scripted([(step, 0.1) for step in steps], ranges=ranges)
    assert done["status"] == "done", done["error"]
    assert done["result"]["bars"] == count and done["result"]["charged"] == price
    # The agent gets Fermata's whole draft, and is told which bars to hand in.
    draft = (scripted.store.root / done["id"] / "draft.musicxml").read_bytes()
    given = (scripted.boxes[0].folder / "input/score_by_fermata.musicxml").read_bytes()
    assert given == draft and draft.count(b"<measure ") == 4
    seen = scripted.model.seen
    assert f"wanted: bars {bars}, which are measures {measures} of each part" in seen[0]["first"]
    assert "{" not in seen[0]["first"]
    # A file that still holds the whole score comes back from both tools.
    refusal = f"This file has 4 bars. The task is bars {bars}: {count} bars."
    checked, submitted = seen[2]["replies"][0], seen[3]["replies"][0]
    assert checked["error"] == refusal and "differences" not in checked
    assert submitted["accepted"] is False and submitted["errors"] == [refusal]
    assert seen[5]["replies"][0]["differences"] == 0


def test_a_whole_score_at_the_end_of_the_budget_counts_as_nothing_fixed(scripted, matched):
    steps = [(run_step(FIX), 2.3), (submit_step(remaining=["bar 2: not checked"]), 0.1)]
    ended, path, _ = scripted(steps, ranges=[(2, 3)])
    assert ended["status"] == "choosing"
    assert balance(scripted) == 500
    assert scripted.told[-1]["fixed_something"] is False
    assert scripted.client.get(path + "/score-so-far.musicxml").json() == {"code": "nothing_to_download"}


@pytest.mark.parametrize(
    "ranges, refused",
    [([(1, 1), (3, 3)], {2: False, 3: True, 4: True}), ([(2, 3)], {2: False, 3: False, 4: True})],
    ids=["the missed bar isn't chosen", "the missed bar is chosen"],
)
def test_a_bar_the_first_reading_missed(ranges, refused):
    """The draft has three of the PDF's four bars: the one after its second bar is missing."""
    numbers = "".join(f'<measure number="{i}"/>' for i in (1, 2, 4))
    draft = f'<score-partwise><part id="P">{numbers}</part></score-partwise>'
    part = chosen_part(draft, four_bars_in_the_pdf(), {1: 1, 2: 2, 3: 4}, ranges)

    def file(count):
        return f'<score-partwise><part id="P">{"<measure/>" * count}</part></score-partwise>'.encode()

    assert {count: bool(part.refusal(file(count))) for count in refused} == refused
    assert part.refusal(b"broken") is None  # the check says why it doesn't open


@pytest.mark.parametrize("line_up", [{}, {1: 1, 2: 2, 3: None, 4: None}], ids=["no match", "one range matched"])
def test_unmatched_bars_are_refused_before_any_credit_is_reserved(scripted, matched, monkeypatch, line_up):
    monkeypatch.setattr(api, "validate", lambda *_: Validation(line_up=line_up))
    client = scripted.client
    record = _create(client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"
    quote = client.post(path + "/quote", json={"barRanges": [[1, 2], [4, 4]]}).json()
    body = {"quoteId": quote["quoteId"], "credits": quote["credits"], "title": "Example"}
    refused = client.post(path + "/repair", json=body)
    assert refused.status_code == 400 and refused.json() == {"code": "whole_score_only"}
    assert client.get(path).json()["status"] == "choosing"
    assert balance(scripted) == 500 and scripted.model.seen == []


def test_a_real_repair_needs_a_working_set_up(scripted, monkeypatch):
    client = scripted.client
    record = _create(client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"

    def fix(ranges):
        quote = client.post(path + "/quote", json={"barRanges": ranges}).json()
        body = {"quoteId": quote["quoteId"], "credits": quote["credits"], "title": "Example"}
        return client.post(path + "/repair", json=body)

    def down():
        raise sandbox.SandboxError("docker image: not running")

    monkeypatch.setattr(sandbox, "check_ready", down)
    failed = fix([[1, 4]]).json()
    assert failed["status"] == "failed" and failed["error"] == {"code": "job_start_failed"}
    assert balance(scripted) == 500 and scripted.model.seen == []


def test_docker_is_refused_outside_local_dev(monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", "docker")
    monkeypatch.setenv("APP_ENV", "prod")
    with pytest.raises(sandbox.SandboxError, match="local dev only"):
        sandbox.open_sandbox("example", 60)
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", "")
    with pytest.raises(sandbox.SandboxError, match="must be docker"):
        sandbox.check_ready()


def test_real_container(monkeypatch):
    """Set SIG246_DOCKER=1 with Docker running and the image built."""
    if os.getenv("SIG246_DOCKER") != "1":
        pytest.skip("Set SIG246_DOCKER=1 to test the real container")
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", "docker")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("PDF_IMPORT_GEMINI_API_KEY", "must-stay-outside")
    box = sandbox.open_sandbox("test-container", 120)

    def docker(*args):
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=False).stdout.strip()

    try:
        data = os.urandom(3_000_000)
        box.put("input/score.pdf", data)
        assert box.get("/workspace/input/score.pdf", len(data)) == data
        with pytest.raises(ValueError, match="at most"):
            box.get("input/score.pdf", 1000)
        with pytest.raises(ValueError, match="path outside"):
            box.get("/etc/passwd", 10_000)
        assert box.run("id -u; pwd", 10)["stdout"].split() == ["1000", "/workspace"]
        web = "import urllib.request as r; r.urlopen('http://1.1.1.1', timeout=3)"
        assert box.run(f'python -c "{web}"', 10)["returncode"] == 1
        assert box.run("sleep 30 & sleep 30", 1)["returncode"] == 124
        inside = box.run("env", 10)["stdout"]
        assert "must-stay-outside" not in inside and "GEMINI" not in inside
        for tool in ("pdftotext -v", "rsvg-convert --version", 'python -c "import music21, verovio, cv2, lxml"'):
            assert box.run(tool, 60)["returncode"] == 0, tool
        host = json.loads(docker("inspect", box.name))[0]["HostConfig"]
        assert host["NetworkMode"] == "none" and not host["Binds"] and host["AutoRemove"]
        assert host["Memory"] == 4 * 1024**3 and host["NanoCpus"] == 2 * 10**9 and host["PidsLimit"] == 256
        assert host["CapDrop"] == ["ALL"] and not host["PortBindings"]
    finally:
        box.close()
    assert box.name not in docker("ps", "--all", "--format", "{{.Names}}")
    # The container ends by itself when the backend never comes back.
    short = sandbox.open_sandbox("test-expiry", 3)
    time.sleep(6)
    assert short.name not in docker("ps", "--all", "--format", "{{.Names}}")
    short.close()


def test_a_whole_repair_in_the_real_container(scripted, monkeypatch):
    if os.getenv("SIG246_DOCKER") != "1":
        pytest.skip("Set SIG246_DOCKER=1 to test the real container")
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", "docker")
    monkeypatch.setenv("APP_ENV", "dev")
    names = []

    def open_sandbox(identifier, ttl):
        box = REAL["open_sandbox"](identifier, ttl)
        names.append(box.name)
        return box

    monkeypatch.setattr(sandbox, "check_ready", REAL["check_ready"])
    monkeypatch.setattr(agent, "PICTURE", PICTURE)
    monkeypatch.setattr(sandbox, "open_sandbox", open_sandbox)
    picture = "from PIL import Image; Image.new('RGB', (40, 40)).save('page.png')"
    steps = [run_step(f'python -c "{picture}"'), ("look", {"note": "Looking.", "path": "page.png"}), run_step(FIX), CHECK, submit_step()]
    done, _, price = scripted([(step, 0.1) for step in steps])
    assert done["status"] == "done", done["error"]
    assert balance(scripted) == 500 - price
    seen = scripted.model.seen
    assert seen[2]["images"] == 1 and seen[4]["replies"][0]["differences"] == 0
    assert seen[4]["replies"][0]["engraved_pdf"] == "/workspace/check/engraved.pdf"
    left = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True)
    assert names and names[0] not in left.stdout
