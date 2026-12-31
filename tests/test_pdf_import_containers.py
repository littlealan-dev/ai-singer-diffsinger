"""Whole conversions through the real containers: the repair job's image, its sandbox, and the API between them.

Gemini is a server in this file that plays a list of steps, so no AI is called and nothing is spent. Set SIG246_DOCKER=1
with Docker running, the images built, and loopback addresses for scripts/start_test_emulators.sh (FIRESTORE_EMULATOR_HOST,
STORAGE_EMULATOR_HOST), the PDF reader (FERMATA_READER_URL) and the corpus (SIG246_CORPUS).

Each runs twice: on this machine's own route, and on production's, with scripts/google_api_stub.py in Google's place.
"""

import json
import os
import socket
import subprocess
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

if os.getenv("SIG246_DOCKER") != "1":
    pytest.skip("Set SIG246_DOCKER=1 to test the real containers", allow_module_level=True)

from scripts import google_api_stub
from src.backend.pdf_import import budget, job, local_job
from src.backend.pdf_import.records import now, read
from tests.test_pdf_import import _create, service  # noqa: F401 - fixture

DRAFT = "input/score_by_fermata.musicxml"
CHANGES = ["bar 1: a note"]
DEAR = 20  # dollars: one call that uses up any budget


def _run(command):
    return ("run", {"note": "Working on it.", "command": command})


def _submit(path="out.musicxml", remaining=(), changes=CHANGES):
    return ("submit", dict(score_path=path, changes=list(changes), doubts=[], remaining=list(remaining)))


COPY = _run(f"sed 's#</score-partwise>#<!-- worked on --></score-partwise>#' {DRAFT} > out.musicxml")
CHECK = ("engrave_check", {"note": "Checking my score.", "score_path": "out.musicxml"})


class Gemini(ThreadingHTTPServer):
    """Answers each generateContent call with the next step: a tool call, an HTTP error or a wait."""

    def __init__(self):
        self.steps, self.asked, self.keys = [], [], set()
        super().__init__(("127.0.0.1", 0), GeminiHandler)


class GeminiHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.keys.add(self.headers.get("x-goog-api-key"))
        parts = body["contents"][-1]["parts"]
        forced = body.get("toolConfig", {}).get("functionCallingConfig", {}).get("allowedFunctionNames")
        self.server.asked.append(dict(
            first=body["contents"][0]["parts"][0]["text"],
            replies=[p["functionResponse"]["response"] for p in parts if "functionResponse" in p],
            images=sum("inlineData" in p for p in parts),
            forced=forced,
        ))
        what, usd = self.server.steps.pop(0)
        if isinstance(what, (int, float)):
            time.sleep(what)
            what = _run("true")
        if isinstance(what, Exception):
            answer, status = {"error": {"code": 400, "message": str(what), "status": "INVALID_ARGUMENT"}}, 400
        else:
            tokens = round(usd / budget.INPUT_USD * 1e6)
            part = {"functionCall": {"name": what[0], "args": what[1]}}
            answer, status = {
                "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": tokens, "totalTokenCount": tokens},
            }, 200
        data = json.dumps(answer).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the job hung up: it was stopped

    def log_message(self, *args):
        pass


def _docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False).stdout.split()


INSTANCE = "projects/stub/locations/us-central1/reasoningEngines/1"


@pytest.fixture(params=["local", "google"])
def google(request, monkeypatch, tmp_path):
    """None on the local route. The stub starts the same two containers when it is asked in Google's own format."""
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", request.param)
    if request.param == "local":
        yield None
        return
    # What the deployed job has among its settings. The API sends it only the import's ID.
    settings = dict(STORAGE_BUCKET="demo-sig253-local.appspot.com")
    stub = google_api_stub.GoogleStub(job_env=settings, log=tmp_path / "job.log")
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    for name, value in dict(
        GOOGLE_API_STUB_URL=stub.url,
        PDF_IMPORT_JOB="projects/stub/locations/us-east4/jobs/pdf-import-repair",
        PDF_IMPORT_SANDBOX_INSTANCE=INSTANCE,
        PDF_IMPORT_SANDBOX_TEMPLATE=f"{INSTANCE}/sandboxEnvironmentTemplates/1",
    ).items():
        monkeypatch.setenv(name, value)
    yield stub
    stub.end()


@pytest.fixture(autouse=True)
def set_up(google, monkeypatch, tmp_path):
    """Before `service` creates the app, which reads some of these."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    gemini = Gemini()
    threading.Thread(target=gemini.serve_forever, daemon=True).start()
    for name, value in dict(
        PDF_IMPORT_API_URL=f"http://127.0.0.1:{port}",
        PDF_IMPORT_JOB_TOKEN="a-token",
        PDF_IMPORT_GEMINI_API_KEY="not-a-key",
        PDF_IMPORT_TEST_GEMINI_URL=f"http://127.0.0.1:{gemini.server_port}",
        GOOGLE_GEMINI_BASE_URL=f"http://127.0.0.1:{gemini.server_port}",  # should a repair ever run in this process
        GOOGLE_CLOUD_PROJECT="demo-sig253-local",
        FERMATA_READER_AUTH="none",
    ).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(local_job, "LOG", tmp_path / "job.log")
    yield gemini, port
    gemini.shutdown()


@pytest.fixture
def convert(google, set_up, service, monkeypatch, tmp_path):
    import uvicorn

    gemini, port = set_up
    client, store, user = service
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("PDF_IMPORT_REPAIR_MODE", "agent")
    monkeypatch.setenv("PDF_IMPORT_JOB_TRANSPORT", "cloud_run" if google else "docker")  # `service` had set inline
    told = []

    async def explain(_, __, payload, *change):
        told.append(payload)
        return dict(id="m", role="assistant", content="The chat model's words.", timestamp=now().isoformat())

    monkeypatch.setattr(job, "_explain", explain)
    # The job calls the API over the network. The app itself is already running, in the test client.
    server = uvicorn.Server(uvicorn.Config(client.app, port=port, lifespan="off", log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    (source,) = Path(os.environ["SIG246_CORPUS"]).glob("*/08_*.pdf")
    names = []

    def kill():
        go.killed = True
        _docker("kill", go.name + "-job")

    def go(steps, *, wait=True, bars=None):
        gemini.steps[:] = steps
        record = _create(client, source.read_bytes())
        path = f"/pdf-imports/{record['id']}"
        count = store.get(record["id"], user.id)["barCount"]
        quote = client.post(path + "/quote", json={"barRanges": bars or [[1, count]]}).json()
        body = {"quoteId": quote["quoteId"], "credits": quote["credits"], "title": "Example"}
        started = client.post(path + "/repair", json=body)
        assert started.status_code == 200 and started.json()["status"] == "repairing", started.text
        names.append(f"sightsinger-pdf-{record['id']}-1")
        go.record, go.path, go.price, go.name = store.get(record["id"], user.id), path, quote["credits"], names[-1]
        return go.until(lambda r: r["status"] != "repairing") if wait else None

    def until(true, seconds=80):
        deadline = time.monotonic() + seconds
        while not true(kept := store.get(go.record["id"], user.id)):
            assert time.monotonic() < deadline, go.log()[-3000:]
            time.sleep(0.2)
        return kept

    def balance():
        data = user.get().to_dict()["credits"]
        assert data["reserved"] == 0
        return data["balance"]

    go.kill, go.killed = kill, False
    go.log = lambda: local_job.LOG.read_text()
    go.client, go.store, go.user, go.gemini, go.told, go.until, go.balance = client, store, user, gemini, told, until, balance
    yield go
    # Whatever happened, both containers and their network are gone. A killed job can't tell Google to delete its
    # sandbox: that one ends by itself, at the time it was given.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        left = [n for n in _docker("ps", "-a", "--format", "{{.Names}}") + _docker("network", "ls", "--format", "{{.Name}}")
                if n.startswith(tuple(names))]
        if not left:
            break
        time.sleep(0.5)
    server.should_exit = True
    assert not left, left
    assert not google or go.killed or not google.sandboxes
    assert gemini.keys <= {"not-a-key"}


def test_a_whole_repair_and_what_each_container_can_reach(convert, google):
    look = "from PIL import Image; Image.new('RGB', (40, 40)).save('page.png')"
    tries = "\n".join([
        "import os, socket, urllib.request",
        "def reach(host, port):",
        "    try: socket.create_connection((host, port), 3).close(); return 'reached'",
        "    except OSError as e: return 'no'",
        f"ports = [{os.environ['FIRESTORE_EMULATOR_HOST'].split(':')[1]}, 8080]",
        "gateway = '172.17.0.1'" if google else
        "gateway = '.'.join(socket.gethostbyname(socket.gethostname()).split('.')[:3]) + '.1'",
        "hosts = ['1.1.1.1', 'host.docker.internal', '192.168.65.254', '169.254.169.254', gateway]",
        "print({h: [reach(h, p) for p in (ports if h != '1.1.1.1' else [443, 80])] for h in hosts})",
        "print(sorted(os.environ))",
    ])
    steps = [
        _run(f"cat > try.py <<'X'\n{tries}\nX\npython try.py; id -u; ls /workspace/input"),
        _run(f'python -c "{look}"; touch /etc/x; for t in pdftotext rsvg-convert; do command -v $t; done'),
        ("look", {"note": "Looking.", "path": "page.png"}),
        COPY,
        CHECK,
        _submit(),
    ]
    convert([(step, 0.1) for step in steps], wait=False)
    convert.until(lambda r: r["repair"].get("jobStartedAt"))
    if google:
        convert.until(lambda _: google.sandboxes)
        (box,) = google.sandboxes.values()
    else:
        box = convert.name + "-sandbox"
        assert "true" in _docker("network", "inspect", "--format", "{{.Internal}}", convert.name)
    host = json.loads(subprocess.run(["docker", "inspect", box], capture_output=True, text=True, check=True).stdout)[0]
    done = convert.until(lambda r: r["status"] != "repairing")
    assert done["status"] == "done", (done["error"], convert.log()[-3000:])

    asked = convert.gemini.asked
    inside = asked[1]["replies"][0]["stdout"]
    assert "reached" not in inside and "1000" in inside, inside
    assert not [word for word in ("GEMINI", "TOKEN", "EMULATOR", "BUCKET", "PROJECT") if word in inside]
    assert "score.pdf" in inside
    assert "Permission denied" in asked[2]["replies"][0]["stderr"] and "pdftotext" in asked[2]["replies"][0]["stdout"]
    assert asked[3]["images"] == 1
    checked = asked[5]["replies"][0]
    assert checked["engraved_pdf"] == "/workspace/check/engraved.pdf" and "differences" in checked
    config = host["HostConfig"]
    assert config["NetworkMode"] == ("none" if google else convert.name)
    assert config["CapDrop"] == ["ALL"] and not config["Binds"] and not config["PortBindings"]
    assert config["Memory"] == 4 * 1024**3 and config["PidsLimit"] == 256

    # The API finished it: the score, the credits, the message.
    assert convert.balance() == 500 - convert.price
    assert convert.told[0]["type"] == "pdf_import_result" and convert.told[0]["changes"] == CHANGES
    state = convert.store.session(done).get().to_dict()
    assert state["scoreId"] == done["result"]["scoreId"] and not state.get("activePdfImportId")
    # And the job left what a support case needs.
    names = ("agent_events_1.json", "round_1_check_1.pdf", "round_1_check_1.musicxml", "round_1_submit_1.musicxml", "outcome_1.json")
    assert all(convert.store.download(done, name) for name in names)
    assert done["repair"]["execution"] not in ("inline", None) and done["usage"][0]["model_calls"] == 6
    log = convert.log()
    for line in ("pdf_import_job_started", "pdf_import_sandbox_started", "pdf_import_step", "gemini_usage", "pdf_import_agent_ended"):
        assert line in log, line
    assert f"pdf-import-{done['id']}-1" in log and "not-a-key" not in log and "a-token" not in log


def test_partly_fixed_when_the_budget_runs_out(convert):
    kept = convert([(COPY, DEAR), (_submit(remaining=["bar 3: not checked"]), 0.05)])
    assert kept["status"] == "choosing" and kept["lastRound"]["fixed"] and kept["lastRound"]["reason"] == "budget"
    assert convert.balance() == 500 - convert.price
    assert convert.gemini.asked[1]["forced"] == ["submit"]
    assert convert.client.get(convert.path + "/score-so-far.musicxml").content.startswith(b"<?xml")


def test_nothing_fixed(convert):
    kept = convert([(COPY, DEAR), (_submit(changes=[], remaining=["everything"]), 0.05)])
    assert kept["status"] == "choosing" and not kept["lastRound"]["fixed"] and convert.balance() == 500
    assert convert.told[0]["credits_charged"] == 0


def test_only_the_chosen_bars(convert):
    cut = (
        "from lxml import etree as E; t = E.parse('out.musicxml')\n"
        "for p in t.getroot().findall('part'):\n"
        "    for i, m in enumerate(p.findall('measure'), 1):\n"
        "        if i > 3: p.remove(m)\n"
        "t.write('out.musicxml', xml_declaration=True, encoding='UTF-8')"
    )
    steps = [COPY, _submit(), _run(f"cat > cut.py <<'X'\n{cut}\nX\npython cut.py"), _submit()]
    done = convert([(step, 0.1) for step in steps], bars=[[1, 3]])
    assert done["status"] == "done", done["error"]
    assert done["result"]["bars"] == 3 and convert.balance() == 500 - convert.price
    assert "Only part of the score is wanted" in convert.gemini.asked[0]["first"]
    assert convert.gemini.asked[2]["replies"][0]["accepted"] is False


def test_stop_ends_both_containers_and_charges_nothing(convert):
    convert([(COPY, 0.1), (_run("sleep 55"), 0.1), (60, 0.1)], wait=False)
    convert.until(lambda r: len(convert.gemini.asked) == 2)
    time.sleep(1)  # the command is running in the sandbox
    pressed = time.monotonic()
    assert convert.client.post(convert.path + "/stop").json()["status"] == "stopped"
    assert convert.balance() == 500
    while [n for n in _docker("ps", "-a", "--format", "{{.Names}}") if n.startswith(convert.name)]:
        assert time.monotonic() - pressed < 25, convert.log()[-3000:]
        time.sleep(0.3)
    kept = convert.store.get(convert.record["id"], convert.user.id)
    assert kept["status"] == "stopped" and kept["endedBy"] == "user" and convert.told == []
    assert len(convert.gemini.asked) == 2 and "exit code 0" in convert.log()


def test_an_error_from_gemini(convert):
    kept = convert([(COPY, 0.1), (RuntimeError("made-up refusal"), 0)])
    assert kept["status"] == "failed" and kept["error"]["step"] == "ai" and "made-up refusal" in kept["error"]["message"]
    assert convert.balance() == 500 and convert.told[0]["type"] == "pdf_import_failed"


def test_time_runs_out(convert, monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_MAX_WALL_SECONDS", "8")
    kept = convert([(COPY, 0.1), (40, 0.1)])
    assert kept["status"] == "choosing" and kept["lastRound"]["reason"] == "time" and convert.balance() == 500


def _age(convert):
    convert.store.ref(convert.record["id"]).update({"repair.heartbeatAt": (now() - timedelta(minutes=11)).isoformat()})


def _sweep(convert):
    return convert.client.post("/internal/pdf-imports/sweep", headers={"X-PDF-Import-Job-Token": "a-token"}).json()


def test_a_killed_job_is_cleaned_up(convert):
    convert([(COPY, 0.1), (60, 0.1)], wait=False)
    convert.until(lambda r: len(convert.gemini.asked) == 2)
    convert.kill()
    while _docker("ps", "-aq", "--filter", f"name={convert.name}"):
        time.sleep(0.3)
    _age(convert)
    assert _sweep(convert) == dict(ended=1, finished=0, files_deleted=0, errors=0)
    kept = convert.store.get(convert.record["id"], convert.user.id)
    assert kept["status"] == "failed" and kept["error"]["step"] == "lost" and convert.balance() == 500


def test_a_finished_repair_survives_an_api_that_was_away(convert, monkeypatch):
    """The job can't get through. Its outcome waits, and the clean-up finishes the import from it."""
    monkeypatch.setenv("PDF_IMPORT_API_URL", "http://127.0.0.1:9")
    convert([(COPY, 0.1), (_submit(), 0.1)], wait=False)
    convert.until(lambda r: r["repair"].get("outcomeAt") and "finish_retried" in convert.log())
    convert.kill()
    assert read(convert.store.ref(convert.record["id"]))["status"] == "repairing"
    _age(convert)
    assert _sweep(convert) == dict(ended=0, finished=1, files_deleted=0, errors=0)
    kept = convert.store.get(convert.record["id"], convert.user.id)
    assert kept["status"] == "done" and kept["endedBy"] == "cleanup" and convert.balance() == 500 - convert.price
