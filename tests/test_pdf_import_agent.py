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

from src.backend.pdf_import import agent, budget, job, sandbox
from src.backend.pdf_import.validate import Problem, Validation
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
    return ("run", {"command": command})


def submit_step(changes=CHANGES, remaining=(), path="out.musicxml"):
    args = dict(score_path=path, changes=list(changes), doubts=[], remaining=list(remaining))
    return ("submit", args)


CHECK = ("engrave_check", {"score_path": "out.musicxml"})
DRAWER = """import json, sys
score, out, option, lines = sys.argv[1:]
assert open(score).read().startswith("<") and (out, option, lines) == ("check/engraved.pdf", "--lines", "0,2")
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

    def go(steps, *, wait=True):
        model.steps[:] = steps
        record = _create(client, b"%PDF-example")
        path = f"/pdf-imports/{record['id']}"
        quote = client.post(path + "/quote", json={"barRanges": [[1, 4]]}).json()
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
    assert [q["kind"] for q in ended["questions"]] == ["part", "ink", "check"]  # the same as before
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


def test_a_crash_charges_nothing_and_is_explained(scripted):
    ended, _, _ = scripted([(run_step(COPY), 0.1), (RuntimeError("429 example"), 0)])
    assert ended["status"] == "failed" and ended["error"] == {"code": "job_failed"}
    assert ended["followUp"]["content"] == "The chat model's words."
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
            (("look", {"path": "page.png"}), 0.1),
            (("look", {"path": "fake.png"}), 0.1),
            (("look", {"path": "../../etc/passwd.png"}), 0.1),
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
        return ("engrave_check", {"score_path": path})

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


def test_real_repairs_need_the_whole_score_and_a_working_set_up(scripted, monkeypatch):
    client = scripted.client
    record = _create(client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"

    def fix(ranges):
        quote = client.post(path + "/quote", json={"barRanges": ranges}).json()
        body = {"quoteId": quote["quoteId"], "credits": quote["credits"], "title": "Example"}
        return client.post(path + "/repair", json=body)

    assert fix([[1, 2]]).json() == {"code": "whole_score_only"}
    assert client.get(path).json()["status"] == "choosing"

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
    steps = [run_step(f'python -c "{picture}"'), ("look", {"path": "page.png"}), run_step(FIX), CHECK, submit_step()]
    done, _, price = scripted([(step, 0.1) for step in steps])
    assert done["status"] == "done", done["error"]
    assert balance(scripted) == 500 - price
    seen = scripted.model.seen
    assert seen[2]["images"] == 1 and seen[4]["replies"][0]["differences"] == 0
    assert seen[4]["replies"][0]["engraved_pdf"] == "/workspace/check/engraved.pdf"
    left = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True)
    assert names and names[0] not in left.stdout
