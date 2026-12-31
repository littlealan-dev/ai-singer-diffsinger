"""Each call to Google's APIs, against scripts/google_api_stub.py. Nothing reaches Google.

The sandbox behind the stub is our image's own runner, on a temporary folder. test_pdf_import_containers.py runs whole
conversions through the same stub, with the real containers.
"""

import base64
import json
import os
import threading

import pytest

pytest.importorskip("google.adk", reason="pip install --no-deps -r requirements-pdf-import-agent.txt")

from scripts.google_api_stub import MAX_REQUEST, GoogleStub
from src.backend.pdf_import import google_api, local_job, sandbox
from tests.test_pdf_import import _create, reading, service  # noqa: F401 - fixtures
from tests.test_pdf_import_agent import FolderSandbox, balance, scripted  # noqa: F401

INSTANCE = "projects/stub/locations/us-central1/reasoningEngines/1"
TEMPLATE = f"{INSTANCE}/sandboxEnvironmentTemplates/1"
JOB = "projects/stub/locations/us-east4/jobs/pdf-import-repair"
BUSY, DOWN = (429, "RESOURCE_EXHAUSTED"), (503, "UNAVAILABLE")


class FolderStub(GoogleStub):
    """The stub without Docker: a sandbox is a folder, and a started job is only noted."""

    def __init__(self, folder):
        super().__init__()
        self.folder, self.jobs, self.asked = folder, [], []

    def create(self, instance, body):
        self.asked.append(body)
        name = f"{instance}/sandboxEnvironments/{len(self.asked)}"
        (self.folder / name.rsplit("/", 1)[1]).mkdir()
        self.sandboxes[name] = FolderSandbox(self.folder / name.rsplit("/", 1)[1])
        self.operations[name + "/operations/7"] = {"name": name}
        return {"name": name + "/operations/7", "done": False}

    def execute(self, name, body):
        route, port, data = (base64.b64decode(part["data"], validate=True) for part in body["inputs"])
        assert port == b"8080"
        answer = self.container(name).call(route.decode(), json.loads(data), 30)
        return {"outputs": [{"mimeType": "application/json", "data": base64.b64encode(json.dumps(answer).encode()).decode()}]}

    def delete(self, name):
        self.container(name)
        del self.sandboxes[name]
        return {"name": name + "/operations/8", "done": True}

    def run_job(self, name, body):
        self.jobs.append((name, body))
        return {"name": "projects/stub/locations/us-east4/operations/9", "done": False}

    def end(self):
        self.shutdown()
        self.server_close()

    def count(self, what):
        return sum(call == what for call, _ in self.calls)


@pytest.fixture
def stub(monkeypatch, tmp_path):
    server = FolderStub(tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name, value in dict(
        APP_ENV="dev", GOOGLE_API_STUB_URL=server.url, PDF_IMPORT_SANDBOX="google", PDF_IMPORT_ID="abc",
        PDF_IMPORT_SANDBOX_INSTANCE=INSTANCE, PDF_IMPORT_SANDBOX_TEMPLATE=TEMPLATE, PDF_IMPORT_JOB=JOB,
    ).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sandbox, "RETRY_WAITS", (0.01, 0.01, 0.01))
    yield server
    server.end()


# ---- the switch --------------------------------------------------------------------------------


def test_the_flag_picks_the_sandbox(stub, monkeypatch):
    monkeypatch.delenv("PDF_IMPORT_SANDBOX_IMAGE", raising=False)
    assert isinstance(sandbox.open_sandbox(), sandbox.GoogleSandbox) and sandbox.image() == TEMPLATE
    monkeypatch.setattr(sandbox.HttpSandbox, "_wait", lambda self: None)
    for value in ("local", ""):
        monkeypatch.setenv("PDF_IMPORT_SANDBOX", value)
        monkeypatch.setenv("PDF_IMPORT_SANDBOX_URL", "http://sandbox:8080")
        assert isinstance(sandbox.open_sandbox(), sandbox.HttpSandbox) and sandbox.image() == sandbox.IMAGE
    monkeypatch.setenv("PDF_IMPORT_SANDBOX", "gogle")
    with pytest.raises(sandbox.SandboxError, match="must be local or google"):
        sandbox.open_sandbox()


@pytest.mark.parametrize("missing", ["PDF_IMPORT_SANDBOX_INSTANCE", "PDF_IMPORT_SANDBOX_TEMPLATE"])
def test_google_without_its_names_says_what_to_set(stub, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(sandbox.SandboxError, match=missing):
        sandbox.open_sandbox()
    assert stub.calls == []


def test_the_stub_is_for_local_dev_only(stub, monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")
    with pytest.raises(sandbox.SandboxError, match="local dev only"):
        sandbox.open_sandbox()


def test_without_the_stub_a_call_goes_to_google_as_our_own_account(monkeypatch):
    import google.auth
    import google.auth.transport.requests as transport

    sent = []

    class Reply:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def iter_content(self, _):
            return [b'{"done": true}']

    class Session(Reply):
        def __init__(self, credentials):
            sent.append(credentials)

        def request(self, method, url, **more):
            sent.append((method, url, more["json"]))
            return Reply()

    monkeypatch.delenv("GOOGLE_API_STUB_URL", raising=False)
    class Account:
        def with_quota_project(self, project):
            return f"our account, for {project}"

    account = Account()
    monkeypatch.setattr(google.auth, "default", lambda scopes: (account, None))
    monkeypatch.setattr(transport, "AuthorizedSession", Session)
    google_api._credentials.cache_clear()
    assert google_api.call("POST", "https://run.googleapis.com/v2/x:run", {"a": 1}) == {"done": True}
    google_api.call("GET", "https://x", project="another")
    google_api._credentials.cache_clear()
    assert sent == [
        account, ("POST", "https://run.googleapis.com/v2/x:run", {"a": 1}),
        "our account, for another", ("GET", "https://x", None),
    ]


# ---- create, execute, delete ---------------------------------------------------------------------


def test_create_run_and_delete(stub):
    box = sandbox.open_sandbox()
    assert stub.asked == [{"displayName": "pdf-import-abc", "sandboxEnvironmentTemplate": TEMPLATE, "ttl": "4200s"}]
    assert box.run("echo hello; echo oops >&2; exit 3", 10) | {"duration_ms": 0} == {
        "stdout": "hello\n", "stderr": "oops\n", "returncode": 3, "duration_ms": 0,
    }
    box.close()
    box.close()
    assert stub.sandboxes == {} and stub.count("delete") == 1
    with pytest.raises(sandbox.SandboxError, match="closed"):
        box.run("true", 10)


@pytest.mark.parametrize("size", [0, 1, sandbox.PIECE, sandbox.PIECE + 1, 5_000_000])
def test_a_file_goes_in_and_out_in_pieces_that_google_takes(stub, size):
    box, data = sandbox.open_sandbox(), os.urandom(size)
    box.put("input/score.pdf", data)
    pieces = max(1, -(-size // sandbox.PIECE))
    before = stub.count("execute")
    assert box.get("input/score.pdf", 20_000_000) == data
    assert stub.count("execute") - before == pieces
    assert max(length for _, length in stub.calls) < MAX_REQUEST / 2
    box.put("input/score.pdf", b"short")  # a new file replaces the old one
    assert box.get("input/score.pdf", 100) == b"short"


def test_a_file_that_is_too_large_or_missing_is_the_agents_to_know(stub):
    box = sandbox.open_sandbox()
    box.put("big", bytes(1_200_000))
    with pytest.raises(ValueError, match="1200000 bytes; at most 1000"):
        box.get("big", 1000)
    with pytest.raises(ValueError, match="No such file"):
        box.get("none", 1000)
    with pytest.raises(ValueError, match="outside"):
        box.get("../secret", 1000)


# ---- when Google says no ---------------------------------------------------------------------------


def test_a_busy_google_is_asked_again(stub):
    stub.faults["create"] = [BUSY]
    stub.faults["operation"] = [DOWN]
    box = sandbox.open_sandbox()
    stub.faults["execute"] = [DOWN, BUSY]
    box.put("a", b"text")
    stub.faults["execute"] = [BUSY]
    assert box.run("cat a", 10)["stdout"] == "text"
    stub.faults["delete"] = [DOWN]
    box.close()
    assert stub.sandboxes == {}


def test_a_command_is_never_sent_twice(stub):
    box = sandbox.open_sandbox()
    stub.faults["execute"] = [DOWN]
    before = stub.count("execute")
    reply = box.run("echo x >> log", 10)
    assert "connection was lost" in reply["error"] and "returncode" not in reply
    assert stub.count("execute") - before == 2  # the command, then "are you there?"
    assert box.run("ls", 10)["stdout"] == ""


def test_a_sandbox_that_expired_ends_the_repair(stub):
    box = sandbox.open_sandbox()
    stub.sandboxes.clear()
    with pytest.raises(sandbox.SandboxError, match="404 NOT_FOUND"):
        box.run("true", 10)
    box.close()  # nothing left to delete


@pytest.mark.parametrize("fault, message", [((403, "PERMISSION_DENIED"), "403 PERMISSION_DENIED: a made-up fault"), (DOWN, "503")])
def test_a_sandbox_that_cannot_be_created(stub, fault, message):
    stub.faults["create"] = [fault]
    with pytest.raises(sandbox.SandboxError, match=f"could not start a sandbox: {message}"):
        sandbox.open_sandbox()
    assert stub.count("create") == 1  # an unclear answer is not asked again: it could leave two running


def test_a_creation_that_fails_or_never_ends(stub, monkeypatch):
    monkeypatch.setattr(stub, "operation", None)
    answers = [{"name": "x", "done": True, "error": {"code": 8, "message": "no room"}}]
    monkeypatch.setattr(google_api, "call", lambda *_, **__: answers[0])
    with pytest.raises(sandbox.SandboxError, match="no room"):
        sandbox.open_sandbox()
    answers[0] = {"name": "x"}
    monkeypatch.setattr(sandbox, "START_SECONDS", 0)
    with pytest.raises(sandbox.SandboxError, match="did not start"):
        sandbox.open_sandbox()


def test_a_sandbox_that_never_answers_is_deleted(stub, monkeypatch):
    monkeypatch.setattr(sandbox, "START_SECONDS", 0.2)
    stub.faults["execute"] = [DOWN] * 500
    with pytest.raises(sandbox.SandboxError):
        sandbox.open_sandbox()
    assert stub.sandboxes == {} and stub.count("delete") == 1


# ---- the job's start -------------------------------------------------------------------------------


def _convert(scripted):
    record = _create(scripted.client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"
    quote = scripted.client.post(path + "/quote", json={"barRanges": [[1, 4]]}).json()
    body = dict(quoteId=quote["quoteId"], credits=quote["credits"], title="Example")
    return scripted.client.post(path + "/repair", json=body).json()


def test_convert_starts_one_cloud_run_job(scripted, stub, monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_JOB_TRANSPORT", "cloud_run")
    started = _convert(scripted)
    assert started["status"] == "repairing"
    env = [{"name": "PDF_IMPORT_ID", "value": started["id"]}]
    assert stub.jobs == [(JOB, {"overrides": {"containerOverrides": [{"env": env}]}})]


@pytest.mark.parametrize("problem", ["refused", "no answer", "not set"])
def test_a_job_that_cannot_start_charges_nothing(scripted, stub, monkeypatch, caplog, problem):
    monkeypatch.setenv("PDF_IMPORT_JOB_TRANSPORT", "cloud_run")
    if problem == "refused":
        stub.faults["run"] = [(403, "PERMISSION_DENIED")]
    elif problem == "no answer":
        monkeypatch.setenv("GOOGLE_API_STUB_URL", "http://127.0.0.1:9")
    else:
        monkeypatch.delenv("PDF_IMPORT_JOB")
    failed = _convert(scripted)
    assert failed["status"] == "failed" and failed["error"] == {"code": "job_start_failed"}
    assert balance(scripted) == 500 and stub.jobs == []
    assert {"refused": "PERMISSION_DENIED", "no answer": "ConnectionError", "not set": "PDF_IMPORT_JOB is not set"}[problem] in caplog.text


def test_the_local_job_with_a_google_sandbox_needs_the_stub(stub, monkeypatch):
    monkeypatch.setattr(local_job.agent, "api_key", lambda: "not-a-key")
    for name in ("PDF_IMPORT_API_URL", "PDF_IMPORT_JOB_TOKEN"):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("GOOGLE_API_STUB_URL")
    with pytest.raises(RuntimeError, match="GOOGLE_API_STUB_URL"):
        local_job.start(dict(id="abc", round=1), "bucket")


# ---- the set-up ------------------------------------------------------------------------------------


def test_the_set_up_makes_a_template_and_tries_a_sandbox(stub, monkeypatch, capsys):
    from scripts import setup_pdf_import_sandbox as setup

    image = f"us-central1-docker.pkg.dev/{setup.PROJECT}/pdf-import/sandbox:abc123"
    asked = []
    monkeypatch.setenv("POLL_SECONDS", "0")
    monkeypatch.setattr(setup, "allow_fetching", asked.append)
    monkeypatch.setattr(setup, "TRIES", ("echo tried",))
    monkeypatch.setattr(setup, "NETWORK", "echo closed")
    setup.create(image, dry_run=True)
    assert stub.calls == []
    setup.create(image, dry_run=False)
    out = capsys.readouterr().out
    place = f"projects/{setup.PROJECT}/locations/us-central1/reasoningEngines"
    assert f"PDF_IMPORT_SANDBOX_TEMPLATE={place}/1/sandboxEnvironmentTemplates/2" in out
    assert "tried" in out and "the sandbox is deleted" in out and asked == [image] and stub.sandboxes == {}
    # A new image: a second template in the same instance, and the first stays until it is deleted by name.
    setup.create(image.replace("abc", "def"), dry_run=False)
    names = [t["name"] for t in setup.everything(f"{place}/1/sandboxEnvironmentTemplates", "sandboxEnvironmentTemplates")]
    assert len(names) == 2 and len(setup.instances()) == 1
    monkeypatch.setattr("sys.argv", ["setup", "delete-template", names[0]])
    setup.main()
    assert names[0] not in stub.made and names[1] in stub.made
    monkeypatch.setattr("sys.argv", ["setup", "delete-template", f"{place}/1"])
    with pytest.raises(SystemExit, match="full name"):
        setup.main()


def test_the_set_up_fails_when_the_sandbox_reaches_the_network(stub, monkeypatch):
    from scripts import setup_pdf_import_sandbox as setup

    monkeypatch.setattr(setup, "TRIES", ())
    monkeypatch.setattr(setup, "NETWORK", "echo REACHED 1.1.1.1")
    with pytest.raises(SystemExit, match="FAILED"):
        setup.test(INSTANCE, TEMPLATE)
    assert stub.sandboxes == {}
