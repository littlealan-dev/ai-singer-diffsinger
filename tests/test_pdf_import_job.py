"""The repair job: its image, its one run, and how the API finishes what it saved. No Gemini call, ever.

The tests with real containers are in test_pdf_import_containers.py.
"""

import asyncio
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("google.adk", reason="pip install --no-deps -r requirements-pdf-import-agent.txt")

from fastapi import HTTPException
from google.api_core.exceptions import InvalidArgument

from src.backend.credits import SettleCreditsResult
from src.backend.pdf_import import finish, job, local_job, repair, repair_job, sandbox
from src.backend.pdf_import.records import now, outcome_file, read
from tests.test_pdf_import import _create, _quote, _wait, reading, service  # noqa: F401 - fixtures
from tests.test_pdf_import_agent import (  # noqa: F401
    CHANGES,
    CHECK,
    FIX,
    PART,
    balance,
    run_step,
    scripted,
    song,
    submit_step,
)

ROOT = Path(__file__).resolve().parents[1]
STATS = dict(spent_usd=0.4, model_calls=3)


def _copied():
    lines = (ROOT / "Dockerfile.pdf-import-job").read_text().replace("\\\n", " ").splitlines()
    return {word for line in lines if line.startswith("COPY src") for word in line.split()[1:-1]}


def test_the_image_holds_exactly_what_the_job_loads():
    code = (
        "import sys, src.backend.pdf_import.repair_job\n"
        "print('\\n'.join(sorted(m.__file__ for n, m in sys.modules.items() if n.split('.')[0] == 'src')))"
    )
    out = subprocess.run([sys.executable, "-W", "ignore", "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    loaded = {str(Path(line).relative_to(ROOT)) for line in out.stdout.split()}
    prompts = {f"src/backend/config/system_prompt_pdf_import_agent{part}.txt" for part in ("", "_part")}
    # Run with -m, the package's own module is the program.
    assert _copied() == loaded | prompts
    assert not [name for name in _copied() if re.search("credit|billing|orchestrator|main|config/__init__", name)]


def test_the_images_libraries_are_the_ones_the_tests_run_on():
    from importlib.metadata import version

    lines = [line for line in (ROOT / "requirements-pdf-import-job.txt").read_text().splitlines() if "==" in line]
    pins = dict(line.split("==") for line in lines)
    agent_lines = (ROOT / "requirements-pdf-import-agent.txt").read_text().splitlines()
    agent_pins = dict(line.split("==") for line in agent_lines if re.match(r"[\w-]+==", line))
    same = {name.lower(): pin for name, pin in agent_pins.items()}
    assert {name: pins[name] for name in same} == same
    assert {name: version(name) for name in ("music21", "verovio", "lxml", "pypdfium2")} == {
        name: pins[name] for name in ("music21", "verovio", "lxml", "pypdfium2")
    }


# ---- one repair, once ----------------------------------------------------------------------


@pytest.fixture
def reserved(reading, monkeypatch):
    """An import that Convert was pressed on, with no job running yet."""
    client, store, user = reading
    created = _create(client, b"%PDF-example")
    path, body = _quote(client, created)
    record = job.reserve(store, store.get(created["id"], user.id), body, "Pat Producer")
    monkeypatch.setenv("PDF_IMPORT_API_URL", "http://api.test")
    monkeypatch.setenv("PDF_IMPORT_JOB_TOKEN", "a-token")
    return client, store, user, record, path


def test_a_repair_never_runs_twice(reserved):
    client, store, _user, record, path = reserved
    first = repair_job.claim(store, record["id"])
    assert first["repair"]["jobStartedAt"] and first["repair"]["execution"] != "inline"
    assert repair_job.claim(store, record["id"]) is None  # started again, by whoever
    client.post(path + "/stop")
    assert repair_job.claim(store, record["id"]) is None
    assert repair_job.claim(store, "unknown") is None


def _answers(monkeypatch, *answers):
    import httpx

    asked, waits, left = [], [], list(answers)

    def post(url, headers, timeout):
        asked.append((url, headers))
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(repair_job.httpx, "post", post)
    monkeypatch.setattr(repair_job.time, "sleep", waits.append)
    return asked, waits


def test_the_job_calls_again_until_the_api_has_finished(reserved, monkeypatch, caplog):
    import httpx

    *_, record, _ = reserved
    asked, waits = _answers(monkeypatch, httpx.ConnectError("refused"), 503, 409, 200)
    assert repair_job.tell_api(record) is True
    assert {url for url, _ in asked} == {f"http://api.test/internal/pdf-imports/{record['id']}/finish"}
    assert asked[0][1] == {"X-PDF-Import-Job-Token": "a-token"} and waits == [0, 5, 15, 45]
    assert caplog.text.count("pdf_import_finish_retried") == 3
    _, waits = _answers(monkeypatch, *[503] * 6)
    assert repair_job.tell_api(record) is False and len(waits) == 6
    _, waits = _answers(monkeypatch, 401)  # asking again would not help
    assert repair_job.tell_api(record) is False and len(waits) == 1


# ---- the API finishes it from what the job saved ---------------------------------------------


def _save(store, record, status, **more):
    done = dict(status=status, stats=STATS, changes=CHANGES, doubts=[], remaining=[], fixed=True, reason=None) | more
    store.put(record, "result.musicxml", store.download(record, "draft.musicxml"))
    repair._save_outcome(store, record, done)


@pytest.fixture
def finishing(reserved, monkeypatch):
    client, store, user, record, path = reserved
    client.app.state.settings
    told = []

    async def explain(_, __, payload, *change):
        told.append(payload)
        return dict(id="m", role="assistant", content="The chat model's words.", timestamp=now().isoformat())

    monkeypatch.setattr(job, "_explain", explain)
    monkeypatch.setattr("src.backend.main._require_worker_caller", _allowed)
    return client, store, user, record, path, told


async def _allowed(request, route):
    assert (route.kind, route.token_header) == ("pdf_import", "X-PDF-Import-Job-Token")


def test_only_the_job_may_finish_or_clean_up(reserved, monkeypatch):
    from dataclasses import replace

    client, store, _, record, _ = reserved
    finish, sweep = f"/internal/pdf-imports/{record['id']}/finish", "/internal/pdf-imports/sweep"
    assert [client.post(url).status_code for url in (finish, sweep)] == [503, 503]  # nobody is set up to call
    from src.backend import job_dispatch, main

    real = job_dispatch.job_route
    monkeypatch.setattr(main, "job_route", lambda s, kind: replace(real(s, kind), worker_token="right"))
    for token, status in (("", 401), ("wrong", 401)):
        headers = {"X-PDF-Import-Job-Token": token}
        assert [client.post(url, headers=headers).status_code for url in (finish, sweep)] == [status] * 2
    headers = {"X-PDF-Import-Job-Token": "right"}
    early = client.post(finish, headers=headers)
    assert early.status_code == 400 and early.json() == {"code": "no_outcome"}
    assert client.post("/internal/pdf-imports/unknown/finish", headers=headers).status_code == 404
    assert client.post(sweep, headers=headers).json() == dict(ended=0, finished=0, files_deleted=0, errors=0)
    assert read(store.ref(record["id"]))["status"] == "repairing"


def test_a_repair_is_finished_once_however_often_it_is_asked(finishing):
    client, store, user, record, path, told = finishing
    _save(store, record, "done")
    url = f"/internal/pdf-imports/{record['id']}/finish"
    assert client.post(url).status_code == 200
    done = client.get(path).json()
    assert done["status"] == "done" and done["result"]["scoreId"] and done["followUp"]["content"]
    paid = user.get().get("credits.balance")
    assert paid == 500 - record["repair"]["credits"] and user.get().get("credits.reserved") == 0
    state = store.session(record).get().to_dict()
    assert client.post(url).status_code == 200  # the job didn't get the first answer
    assert client.get(path).json() == done and len(told) == 1
    assert store.session(record).get().to_dict() == state and user.get().get("credits.balance") == paid
    kept = store.get(record["id"], user.id)
    assert kept["usage"] == [dict(round=1, **STATS)] and kept["endedBy"] == "job"
    assert state["songInfo"]["producer"] == "Pat Producer"


def test_two_calls_at_once_add_one_score(finishing, monkeypatch):
    client, store, _, record, _, _ = finishing
    _save(store, record, "done")
    store.ref(record["id"]).update({"repair.finishingAt": now().isoformat()})
    url = f"/internal/pdf-imports/{record['id']}/finish"
    busy = client.post(url)
    assert busy.status_code == 409 and busy.json() == {"code": "already_finishing"}
    store.ref(record["id"]).update({"repair.finishingAt": (now() - timedelta(minutes=11)).isoformat()})
    assert client.post(url).status_code == 200  # the other call died


def test_an_api_that_is_still_starting_keeps_the_paid_repair(finishing, monkeypatch):
    client, store, _user, record, path, _ = finishing
    _save(store, record, "done")
    commit, answers = job._commit, []

    async def starting(*args):
        answers.append(1)
        if len(answers) == 1:
            raise HTTPException(503, "starting")
        await commit(*args)

    monkeypatch.setattr(job, "_commit", starting)
    url = f"/internal/pdf-imports/{record['id']}/finish"
    assert client.post(url).status_code == 503
    assert client.get(path).json()["status"] == "repairing"
    assert client.post(url).status_code == 200
    assert client.get(path).json()["status"] == "done"


def _song_and_money(store, user, record):
    held = user.get().to_dict()["credits"]
    return store.session(record).get().to_dict().get("scoreId"), held["balance"], held["reserved"]


@pytest.mark.parametrize("arrived", [True, False], ids=["it arrived", "it never did"])
def test_an_end_without_an_answer_adds_one_score_and_one_charge(finishing, monkeypatch, arrived):
    client, store, user, record, path, told = finishing
    _save(store, record, "done")
    price, settle = record["repair"]["credits"], finish.settle_fixed_reservation

    def unanswered(*args):
        monkeypatch.setattr(finish, "settle_fixed_reservation", settle)
        if arrived:
            assert settle(*args).status == "settled"
        return SettleCreditsResult(status="infra_error", actual_credits=price, overdrafted=False)

    before = _song_and_money(store, user, record)
    monkeypatch.setattr(finish, "settle_fixed_reservation", unanswered)
    url = f"/internal/pdf-imports/{record['id']}/finish"
    with pytest.raises(finish.NotWritten):
        client.post(url)  # the job asks again
    first = _song_and_money(store, user, record)
    if arrived:
        assert first[0] and first[1:] == (500 - price, 0) and client.get(path).json()["status"] == "done"
    else:
        assert first == before and client.get(path).json()["status"] == "repairing"
    assert client.post(url).status_code == 200
    done = client.get(path).json()
    assert done["status"] == "done"
    assert _song_and_money(store, user, record) == (done["result"]["scoreId"], 500 - price, 0)
    assert not arrived or done["result"]["scoreId"] == first[0]
    assert {t["type"] for t in told} == {"pdf_import_result"}


def test_the_score_and_the_charge_are_one_write(finishing, monkeypatch):
    client, store, user, record, path, _ = finishing
    _save(store, record, "done")
    before, ended, reached = _song_and_money(store, user, record), finish.ended, []
    old = store.session(record).get().to_dict()

    def crash(by):  # the Song's record and the charge are already in the transaction
        monkeypatch.setattr(finish, "ended", ended)
        reached.append(by)
        raise ConnectionError("the database is away")

    monkeypatch.setattr(finish, "ended", crash)
    url = f"/internal/pdf-imports/{record['id']}/finish"
    with pytest.raises(finish.NotWritten):
        client.post(url)
    assert reached == ["job"] and _song_and_money(store, user, record) == before
    assert store.session(record).get().to_dict() | {"lastActiveAt": 0} == old | {"lastActiveAt": 0}
    assert client.post(url).status_code == 200 and client.get(path).json()["status"] == "done"


def test_nobody_gets_the_score_before_it_is_paid(finishing, monkeypatch):
    client, store, user, record, path, _ = finishing
    _save(store, record, "done")
    sessions, seen = client.app.state.sessions, []
    before = _song_and_money(store, user, record)

    async def explain(_, record, payload, *change):
        # The files are stored by now, but only the chat model is shown the score.
        score = await asyncio.to_thread(client.get, f"/sessions/{record['sessionId']}/score")
        seen.append((payload["type"], _song_and_money(store, user, record), score.status_code))
        seen.append(await sessions.get_snapshot(record["sessionId"], user.id, *change))

    monkeypatch.setattr(job, "_explain", explain)
    assert client.post(f"/internal/pdf-imports/{record['id']}/finish").status_code == 200
    assert client.get(f"/sessions/{record['sessionId']}/score").status_code == 200
    after = asyncio.run(sessions.get_snapshot(record["sessionId"], user.id))
    used = ("score_id", "current_score", "score_summary", "last_preprocess_plan", "solfege_settings")
    told, view = seen
    assert told == ("pdf_import_result", before, 404)
    assert after["current_score"] and {k: view[k] for k in used} == {k: after[k] for k in used}


def test_a_score_the_database_cannot_store_charges_nothing(finishing, monkeypatch):
    client, store, user, record, _path, told = finishing
    _save(store, record, "done")
    before, ended = _song_and_money(store, user, record), finish.ended

    def refused(by):
        monkeypatch.setattr(finish, "ended", ended)
        raise InvalidArgument("scoreSummary contains an invalid nested entity")

    monkeypatch.setattr(finish, "ended", refused)
    assert client.post(f"/internal/pdf-imports/{record['id']}/finish").status_code == 200
    kept = store.get(record["id"], user.id)
    assert kept["status"] == "failed" and kept["error"]["step"] == "save"
    assert _song_and_money(store, user, record) == (before[0], 500, 0)
    assert [t["type"] for t in told] == ["pdf_import_result", "pdf_import_failed"]


def test_a_score_that_cannot_be_added_charges_nothing(finishing, monkeypatch):
    client, store, user, record, _path, told = finishing
    _save(store, record, "done")

    async def refuse(*args):
        raise HTTPException(422, "too long to parse")

    monkeypatch.setattr(job, "_commit", refuse)
    assert client.post(f"/internal/pdf-imports/{record['id']}/finish").status_code == 200
    kept = store.get(record["id"], user.id)
    assert kept["status"] == "failed" and kept["error"]["step"] == "save" and "too long" in kept["error"]["message"]
    assert user.get().get("credits.balance") == 500 and told[0]["type"] == "pdf_import_failed"


@pytest.mark.parametrize("changed", [{"scoreId": "newer-score"}, {"currentScoreVersion": 7}])
def test_a_converted_score_never_takes_the_place_of_another_one(finishing, changed):
    client, store, user, record, _path, told = finishing
    _save(store, record, "done")
    store.session(record).update(changed)
    assert client.post(f"/internal/pdf-imports/{record['id']}/finish").status_code == 200
    kept = store.session(record).get().to_dict()
    assert {key: kept[key] for key in changed} == changed
    assert store.get(record["id"], user.id)["status"] == "failed" and told[-1]["type"] == "pdf_import_failed"
    assert user.get().get("credits.balance") == 500 and user.get().get("credits.reserved") == 0


@pytest.mark.parametrize("saved", [True, False], ids=["with its outcome", "without"])
def test_the_clean_up_ends_a_job_that_went_silent(finishing, caplog, saved):
    client, store, user, record, path, _ = finishing
    if saved:
        _save(store, record, "done")
    sweep = "/internal/pdf-imports/sweep"
    # Too early: it may still be at work, or calling.
    assert client.post(sweep).json() == dict(ended=0, finished=0, files_deleted=0, errors=0)
    store.ref(record["id"]).update({"repair.heartbeatAt": (now() - timedelta(minutes=11)).isoformat()})
    if saved:  # the user's own polling doesn't throw a finished repair away
        assert client.get(path).json()["status"] == "repairing"
    with caplog.at_level("INFO"):
        assert client.post(sweep).json() == dict(ended=int(not saved), finished=int(saved), files_deleted=0, errors=0)
    kept = store.get(record["id"], user.id)
    assert (kept["status"], kept["endedBy"]) == ("done" if saved else "failed", "cleanup")
    assert user.get().get("credits.balance") == 500 - (record["repair"]["credits"] if saved else 0)
    assert user.get().get("credits.reserved") == 0 and "pdf_import_cleanup" in caplog.text


# ---- starting it -----------------------------------------------------------------------------


def test_a_container_that_cannot_start_charges_nothing(scripted, monkeypatch, caplog):
    monkeypatch.setenv("PDF_IMPORT_JOB_TRANSPORT", "docker")
    record = _create(scripted.client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"
    quote = scripted.client.post(path + "/quote", json={"barRanges": [[1, 4]]}).json()
    body = dict(quoteId=quote["quoteId"], credits=quote["credits"], title="Example")
    failed = scripted.client.post(path + "/repair", json=body).json()
    assert failed["status"] == "failed" and failed["error"] == {"code": "job_start_failed"}
    assert balance(scripted) == 500 and scripted.model.seen == []
    assert "local dev only" in caplog.text


def test_what_the_container_is_started_with(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(local_job.subprocess, "Popen", lambda command, **more: started.append((command, more)))
    monkeypatch.setattr(local_job, "LOG", tmp_path / "logs/job.log")
    missing = subprocess.CompletedProcess([], 1, "", "No such image")
    monkeypatch.setattr(local_job.subprocess, "run", lambda *_, **__: missing)
    for name, value in dict(
        APP_ENV="dev", PDF_IMPORT_API_URL="http://x", PDF_IMPORT_JOB_TOKEN="t", PDF_IMPORT_GEMINI_API_KEY="not-a-key"
    ).items():
        monkeypatch.setenv(name, value)
    record = dict(id="abc", round=1)
    with pytest.raises(RuntimeError, match="No such image.*build_pdf_import_images_local.sh"):
        local_job.start(record, "bucket")
    with pytest.raises(RuntimeError, match="BACKEND_USE_STORAGE"):
        local_job.start(record, None)
    monkeypatch.setattr(local_job.subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], 0, "", ""))
    local_job.start(record, "bucket")
    [(command, more)] = started
    assert command == [str(local_job.SCRIPT), "abc", "1"] and more["env"]["STORAGE_BUCKET"] == "bucket"
    assert more["start_new_session"]  # it outlives this server


def test_a_repair_without_a_sandbox_says_what_to_set(monkeypatch):
    monkeypatch.delenv("PDF_IMPORT_SANDBOX_URL", raising=False)
    with pytest.raises(sandbox.SandboxError, match="PDF_IMPORT_JOB_TRANSPORT=docker"):
        sandbox.open_sandbox()


def test_an_outcome_is_saved_for_the_round_it_ends():
    assert outcome_file(dict(round=2)) == "outcome_2.json"
