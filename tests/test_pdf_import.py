"""B1 PDF import tests use local fixtures and fake repair only."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest

from src.backend.pdf_import.fermata import FermataReview
from src.backend.pdf_import.quote import (
    ImportErrorCode,
    PdfImportQuote,
    check_quote,
    make_quote,
    reading_questions,
)
from src.backend.pdf_import.validate import Problem, Validation
from src.musicxml.full_score import FullScore

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _record(**changes):
    return dict(id="import", uid="owner", status="choosing", round=1, barCount=4, staffBars=[2] * 4, questions=[]) | changes


def _review():
    def question(kind, number):
        return dict(
            id=kind,
            kind=kind,
            bar=number,
            bars=[number],
            staves=["Keys.2"],
            ask="private",
            why=f"why {kind}",
            page=0,
            spot=[],
            choices=[],
        )

    return FermataReview.model_validate(
        dict(
            copyistRev="example",
            readerVersion="1",
            musicxml="",
            fmn="",
            refusal=None,
            pages=[
                dict(
                    page=1,
                    width_pt=600,
                    height_pt=800,
                    systems=2,
                    bars=[
                        dict(number=str(i), staff=f"Keys.{s}", bbox=[x, y + s * 25, x + 100, y + s * 25 + 20])
                        for i in range(4)
                        for s in (1, 2)
                        for x, y in [(i % 2 * 100, i // 2 * 200)]
                    ],
                )
            ],
            questions=[question("part", "0"), question("ink", "2")],
            latent=[question("other", "3")],
            unread=[],
            stats=dict(ms=10, systems=2, bars=4, notes=4, syllables=1),
        )
    )


def _score():
    return FullScore(
        "example",
        {},
        [dict(id="P1", name="Keys", abbreviation="K", staves=2)],
        [dict(index=i + 1, number=str(i)) for i in range(4)],
        [],
    )


def test_circles_are_the_readers_doubts_in_score_order():
    review = _review()
    review.questions.append(review.questions[0].model_copy(update=dict(kind="ink", bar="9", bars=["9"])))
    questions = reading_questions(_score(), review)
    assert [q["kind"] for q in questions] == ["part", "ink"]  # a doubt about no known bar has no circle
    assert questions[0]["barIndexes"] == [1, 2] and questions[0]["bars"] == ["0", "1"]
    assert len(questions[0]["staves"]) == 2
    assert questions[1]["staves"] == [dict(partId="P1", partName="Keys", staff=2, staffCount=2)]
    assert [q["why"] for q in questions] == ["why part", "why ink"]
    assert "private" not in str(questions)
    record = _record(questions=questions)
    # Four staff-bars on the first system and one on the second.
    for ranges, spots, cost in [([[1, 4]], 5, 26), ([[2, 2], [4, 4]], 2, 23), ([[3, 3]], 1, 22)]:
        quote = make_quote(record, {"barRanges": ranges}, "example", 50, NOW)
        assert quote["circledBars"] == spots and quote["credits"] == cost
        assert quote["budgetUsd"] == round(cost * 0.11, 2)
        assert quote["bars"] == sum(2 * (b - a + 1) for a, b in ranges)
        assert set(PdfImportQuote.model_validate(quote).model_dump(mode="json")) == {
            "quoteId",
            "barRanges",
            "bars",
            "circledBars",
            "credits",
            "rule",
            "balance",
            "blocked",
            "etaSeconds",
            "expiresAt",
        }
        assert quote["rule"] == dict(
            baseCredits=20, barsPerCredit=20, circledBarsPerCredit=1, rateVersion="2026-12-29"
        )


@pytest.mark.parametrize("chosen, credits", [(1, 21), (6, 21), (7, 22), (76, 32), (332, 70)])
def test_quote_grows_with_the_chosen_bars(chosen, credits):
    """No circles: 20 credits, plus 1 for every 20 chosen bars, each counted on its 3 staves."""
    record = _record(barCount=332, staffBars=[3] * 332)
    quote = make_quote(record, {"barRanges": [[1, chosen]]}, "example", 50, NOW)
    assert (quote["bars"], quote["circledBars"], quote["credits"]) == (3 * chosen, 0, credits)
    assert quote["budgetUsd"] == round(credits * 0.11, 2)
    if chosen > 2:  # ranges with a gap: only their own bars count
        split = make_quote(record, {"barRanges": [[1, 1], [333 - chosen + 1, 332]]}, "example", 50, NOW)
        assert (split["bars"], split["credits"]) == (3 * chosen, credits)


def test_a_bar_counts_once_on_each_staff_that_is_printed():
    """Two lines show 10 staves, the others 1."""
    quote = make_quote(_record(staffBars=[10, 10, 1, 1]), {"barRanges": [[1, 3]]}, "example", 50, NOW)
    assert (quote["bars"], quote["credits"]) == (21, 22)


@pytest.mark.parametrize(
    "ranges",
    [None, [], [[1, 2], [2, 3]], [[0, 3]], [[1, 5]], [[4, 3]], [[3, 4], [1, 2]], [[True, 2]], [[1, 2, 3]]],
)
def test_invalid_bars(ranges):
    with pytest.raises(ImportErrorCode, match="bars_invalid") as exc:
        make_quote(_record(), {"barRanges": ranges}, "example", 50, NOW)
    assert exc.value.status == 400


def test_round_two_does_not_accept_round_one_quotes():
    with pytest.raises(ImportErrorCode, match="bars_invalid"):
        make_quote(_record(round=2), {"barRanges": [[1, 2]]}, "example", 50, NOW)
    with pytest.raises(ImportErrorCode, match="import_not_choosing"):
        make_quote(_record(round=2), {}, "example", 50, NOW)


def test_repair_requires_current_quote_matching_credits_and_title():
    record = _record()
    quote = make_quote(record, {"barRanges": [[1, 2]]}, "example", 40, NOW)
    assert quote["credits"] == 21
    body = dict(quoteId="example", credits=21, title="  Example  ")
    assert check_quote(record, quote, body, NOW) == "Example"
    with pytest.raises(ImportErrorCode, match="quote_expired"):
        check_quote(record, quote, body, NOW + timedelta(minutes=30))
    with pytest.raises(ImportErrorCode, match="quote_expired"):
        check_quote(dict(record, id="another"), quote, body, NOW)
    with pytest.raises(ImportErrorCode, match="quote_changed"):
        check_quote(record, quote, dict(body, credits=20), NOW)
    for title in ("   ", "a" * 121, None):
        with pytest.raises(ImportErrorCode, match="title_invalid"):
            check_quote(record, quote, dict(body, title=title), NOW)


def test_public_import_contract_hides_server_fields():
    from src.backend.pdf_import.api import PdfImport, PdfImportAvailability

    availability = PdfImportAvailability(enabled=True, maxBytes=20 * 1024 * 1024, maxPages=40)
    assert set(availability.model_dump()) == {"enabled", "maxBytes", "maxPages"}
    stamp = NOW.isoformat()
    qs = reading_questions(_score(), _review())
    doc = _record(
        sessionId="song",
        createdAt=stamp,
        updatedAt=stamp,
        expiresAt=stamp,
        file=dict(name="example.pdf", bytes=250, pageCount=1, path="private", sha256="private"),
        chosenBars=None,
        questions=qs,
        fermata={"reviewPath": "private"},
        draft=dict(
            title="Example", composer=None, lyricist=None, parts=[dict(partId="P1", name="Keys", staves=2)]
        ),
        repair=None,
        lastRound=None,
        scoreSoFar=None,
        result=None,
        error=None,
        followUp=None,
    )
    expected = {
        "canContinue",
        "id",
        "sessionId",
        "status",
        "createdAt",
        "updatedAt",
        "expiresAt",
        "round",
        "file",
        "chosenBars",
        "questions",
        "draft",
        "repair",
        "lastRound",
        "scoreSoFar",
        "result",
        "error",
        "followUp",
        "feedback",
    }
    assert set(PdfImport.model_json_schema()["properties"]) == expected
    choosing = PdfImport.model_validate(doc).model_dump(mode="json")
    assert set(choosing) == expected
    assert choosing["file"] == {"name": "example.pdf", "bytes": 250, "pageCount": 1}
    assert choosing["draft"] == doc["draft"]
    assert choosing["questions"] == qs
    regular = {"id", "kind", "bar", "bars", "barIndexes", "staves"}
    assert set(qs[0]) == regular | {"why"}
    assert set(qs[-1]) == regular | {"why"}
    assert set(qs[0]["staves"][0]) == {"partId", "partName", "staff", "staffCount"}
    repair = dict(
        attempt=1,
        barRanges=[[1, 2]],
        title="Example",
        credits=27,
        stage="saving",
        fraction=0.95,
        etaSeconds=0,
        startedAt=stamp,
        stopRequested=False,
        notes=[],
        liveScore=None,
    )
    result = dict(scoreId="score", bars=2, parts=["Keys"], rounds=1, charged=27)
    doc.update(
        status="done",
        expiresAt=None,
        chosenBars=[[1, 2]],
        repair=dict(repair, budgetUsd=2.7, reservationId="private", quoteId="private"),
        result=dict(result, musicxmlPath="private", fullScorePath="private", changes=[]),
    )
    done = PdfImport.model_validate(doc).model_dump(mode="json")
    assert set(done) == expected
    assert done["repair"] == repair and done["result"] == result
    assert done["chosenBars"] == [[1, 2]] and done["followUp"] is None
    assert "private" not in str(done)
    assert choosing["feedback"] is None and done["feedback"] is None


def test_stage_pdf_limits_bytes_and_checks_the_header(tmp_path):
    import hashlib
    from io import BytesIO

    from src.backend.pdf_import.api import stage_pdf

    content = b"%PDF-1.4"
    path = tmp_path / "source.pdf"
    assert stage_pdf(BytesIO(content), path, len(content)) == (
        len(content),
        hashlib.sha256(content).hexdigest(),
    )
    assert path.read_bytes() == content
    large = BytesIO(content + b"extra")
    with pytest.raises(ImportErrorCode, match="pdf_too_large") as exc:
        stage_pdf(large, tmp_path / "large.pdf", len(content))
    assert exc.value.status == 413 and large.tell() == len(content) + 1
    with pytest.raises(ImportErrorCode, match="not_pdf") as exc:
        stage_pdf(BytesIO(b"invalid"), tmp_path / "invalid.pdf", len(content))
    assert exc.value.status == 400


@pytest.fixture
def service(monkeypatch, firestore_emulator, request):
    import os
    import tempfile
    from pathlib import Path
    from uuid import uuid4

    from fastapi.testclient import TestClient
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore

    from src.backend import credits, firebase_app
    from src.backend.pdf_import import api, job

    uid = uuid4().hex
    db = firestore.Client(project="demo-sig253-local", credentials=AnonymousCredentials())
    monkeypatch.setattr(firebase_app, "_firestore_client", db)
    user = db.collection("users").document(uid)
    user.set({
        "credits": {"balance": 500, "reserved": 0, "overdrafted": False},
        "billing": {"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "active"},
    })
    monkeypatch.setattr(
        credits, "ensure_billing_state_for_login", lambda *args, **kwargs: user.get().to_dict()
    )
    storage = bool(
        (request.node.name == "test_local_reader_flow" or request.path.name == "test_pdf_import_containers.py")
        and os.getenv("SIG246_CORPUS")
        and os.getenv("STORAGE_EMULATOR_HOST", "").startswith("http://127.0.0.1:")
    )
    if storage:
        from src.backend import storage_client

        monkeypatch.setattr(storage_client, "_storage_client", None)
    with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
        settings = dict(
            APP_ENV="test",
            BACKEND_DATA_DIR=directory,
            SESSION_STORE="firestore",
            BACKEND_AUTH_DISABLED="true",
            BACKEND_DEV_USER_ID=uid,
            BACKEND_REQUIRE_APP_CHECK="false",
            BACKEND_USE_STORAGE=str(storage).lower(),
            STORAGE_BUCKET="demo-sig253-local.appspot.com",
            LLM_PROVIDER="none",
            MCP_START_ON_FIRST_CALL="true",
            PDF_IMPORT_ENABLED="true",
            PDF_IMPORT_ALLOWLIST=uid,
            PDF_IMPORT_JOB_TRANSPORT="inline",
            PDF_IMPORT_REPAIR_MODE="fake",
        )
        for k, v in settings.items():
            monkeypatch.setenv(k, v)
        from src.api.score import parse_score
        from src.backend import main

        app = main.create_app()

        def call(name, args):
            assert name == "parse_score"
            return parse_score(**args)

        monkeypatch.setattr(app.state.router, "call_tool", call)
        monkeypatch.setattr(job, "FAKE_SECONDS", 0)
        with TestClient(app) as client:
            yield client, api.Store(app.state.settings), user
    db.close()


def _create(client, source):
    session = client.post("/sessions")
    assert session.status_code == 200, session.text
    sid = session.json()["session_id"]
    response = client.post(f"/sessions/{sid}/pdf-imports", files={"file": ("example.pdf", source)})
    assert response.status_code == 201, response.text
    return response.json()


def _quote(client, record):
    path = f"/pdf-imports/{record['id']}"
    response = client.post(path + "/quote", json={"barRanges": [[1, 2]]})
    assert response.status_code == 200, response.text
    q = response.json()
    # The selected bars can print different staves, even on the same page.
    pages = client.get(path + "/pages").json()["pages"]
    printed = {
        (bar["bar"], cell["staff"])
        for page in pages
        for bar in page["bars"] if bar["bar"] in (1, 2)
        for cell in bar["staves"]
    }
    assert q["bars"] == len(printed)
    assert q["circledBars"] <= len(printed)
    return path, {"quoteId": q["quoteId"], "credits": q["credits"], "title": "Example"}


def _wait(client, path):
    import time

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = client.get(path)
        assert response.status_code == 200, response.text
        if response.json()["status"] != "repairing":
            return response.json()
        time.sleep(0.1)
    pytest.fail("PDF repair did not terminate")


@pytest.fixture
def reading(service, monkeypatch):
    from src.backend.pdf_import import api

    review = _review()
    # Two printed staves, with the part question on the lower one only.
    review.questions[0].spot = [review.pages[0].bars[1].bbox]
    notes = """<note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration>
            <type>whole</type><lyric><text>day</text></lyric></note>"""
    measures = "".join(f'<measure number="{i}">{notes}</measure>' for i in range(1, 4))
    review.musicxml = f"""<score-partwise version="4.0"><part-list>
        <score-part id="P1"><part-name>Voice</part-name></score-part></part-list>
        <part id="P1"><measure number="0"><attributes><divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time><staves>2</staves></attributes>{notes}</measure>
        {measures}</part></score-partwise>"""
    monkeypatch.setattr(api, "_inspect", lambda *_: (1, "other", None, None))
    monkeypatch.setattr(api.fermata, "read", lambda _: review)
    monkeypatch.setattr(api.fermata, "facts", lambda _: {"pages": [], "systems": []})
    monkeypatch.setattr(api, "validate", lambda *_: Validation(p1=[Problem("words", [], [], 1, "private")]))
    return service


def test_fake_finish(reading):
    client, store, user = reading
    record = _create(client, b"%PDF-example")
    assert record["status"] == "choosing"
    assert [q["kind"] for q in record["questions"]] == ["part", "ink"]  # the check's findings aren't circled
    path, body = _quote(client, record)
    started = client.post(path + "/repair", json=body)
    assert started.status_code == 200 and started.json()["status"] == "repairing", started.text
    done = _wait(client, path)
    assert done["status"] == "done", done.get("error")
    assert done["result"]["bars"] == 2 and done["followUp"] is None
    assert done["result"]["charged"] == body["credits"]
    assert user.get().get("credits.balance") == 500 - body["credits"]
    assert user.get().get("credits.reserved") == 0
    assert client.post(path + "/stop").json() == done
    assert client.post(path + "/repair", json=body).json() == {"code": "import_not_choosing"}
    assert (
        len(json.loads(store.download(store.get(record["id"], user.id), "full_score.json"))["measures"]) == 2
    )
    song = store.session(record).get().to_dict()
    assert song["files"]["pdf_import_id"] == record["id"]
    assert song["scoreId"] == done["result"]["scoreId"] and not song.get("activePdfImportId")
    assert [m["pdfImportRound"] for m in song["history"] if m.get("pdfImportId") == record["id"]] == [1, 1, 1]


@pytest.mark.parametrize("typed", [None, "My Hymn"])
@pytest.mark.parametrize("renamed", [False, True])
def test_the_repaired_score_fills_the_song_like_an_upload(reading, monkeypatch, typed, renamed):
    """What the user edited before the repair stays; the title and all of Song info come from the score."""
    from src.backend.pdf_import import api, job

    client, store, _ = reading
    review = api.fermata.read(None)
    review.musicxml = review.musicxml.replace(
        '<score-partwise version="4.0">',
        '<score-partwise version="4.0"><movement-title>Wrong Title</movement-title>',
    )
    draft = job._fake_result
    monkeypatch.setattr(job, "_fake_result", lambda *args: draft(*args).replace(
        "<movement-title>Wrong Title</movement-title>",
        "<work><work-title>Right Title</work-title></work><identification>"
        '<creator type="composer">Ann Example</creator><creator type="lyricist">Cat Example</creator>'
        "</identification>",
    ))
    # The signed-in user's name, which the token check puts on every request.
    monkeypatch.setattr("starlette.datastructures.State.user_display_name", "Pat Producer", raising=False)
    record = _create(client, b"%PDF-example")
    assert record["draft"]["title"] == "Wrong Title"
    if renamed:
        edits = {"title": "Own Name", "info": {"lyricist": "Own Lyricist"}}
        assert client.patch(f"/songs/{record['sessionId']}", json=edits).status_code == 200
    path, body = _quote(client, record)
    body["title"] = typed or "Wrong Title"
    assert client.post(path + "/repair", json=body).status_code == 200
    done = _wait(client, path)
    assert done["status"] == "done", done.get("error")
    song = store.session(record).get().to_dict()
    assert song["title"] == (typed or ("Own Name" if renamed else "Right Title"))
    assert song["titleEdited"] is bool(typed or renamed)
    info = song["songInfo"]
    assert (info["composer"], info["producer"]) == ("Ann Example", "Pat Producer")
    assert info["lyricist"] == ("Own Lyricist" if renamed else "Cat Example")


def test_the_card_title_is_what_the_user_was_shown():
    from src.backend.pdf_import.job import card_title

    record = {"file": {"name": "Made-up Tune.PDF"}, "draft": {"title": None}}
    assert card_title(record) == "Made-up Tune"
    record["draft"]["title"] = "Read Title "
    assert card_title(record) == "Read Title"
    record["repair"] = {"title": "Typed Title"}  # the next round shows the last round's title
    assert card_title(record) == "Typed Title"


def test_local_reader_flow(service, monkeypatch, record_property):
    import os
    import time
    from pathlib import Path

    from src.backend.pdf_import import job

    if not os.getenv("SIG246_CORPUS") or not os.getenv("FERMATA_READER_URL", "").startswith(
        "http://127.0.0.1:"
    ):
        pytest.skip("Requires corpus and loopback Fermata reader")
    monkeypatch.setenv("FERMATA_READER_AUTH", "none")
    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = service
    (source,) = Path(os.environ["SIG246_CORPUS"]).glob("*/08_*.pdf")
    pdf = source.read_bytes()
    start = time.monotonic()
    record = _create(client, pdf)
    created = time.monotonic()
    assert record["status"] == "choosing", record.get("error")
    assert json.loads(store.download(store.get(record["id"], user.id), "draft_gate.json"))["line_up"]
    path, body = _quote(client, record)
    quoted = time.monotonic()
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    started = time.monotonic()
    assert user.get().get("credits.reserved") == body["credits"]
    done = _wait(client, path)
    end = time.monotonic()
    assert done["status"] == "done", done.get("error")
    assert done["result"]["bars"] == 2
    assert user.get().get("credits.reserved") == 0
    assert user.get().get("credits.balance") == 500 - body["credits"]
    assert store.download(store.get(record["id"], user.id), "full_score.json")
    for name, seconds in [
        ("create", created - start),
        ("quote", quoted - created),
        ("repair", started - quoted),
        ("background", end - started),
        ("total", end - start),
    ]:
        record_property(name, round(seconds, 2))


def test_guard_conflicts_and_stop(reading, monkeypatch):
    from src.backend.pdf_import import job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    first = _create(client, b"%PDF-one")
    second = _create(client, b"%PDF-two")
    path, body = _quote(client, first)
    other, other_body = _quote(client, second)
    busy = store.db.collection("jobs").document()
    busy.set(dict(userId=user.id, sessionId=first["sessionId"], status="running"))
    assert client.post(path + "/repair", json=body).json() == {"code": "song_busy"}
    busy.delete()
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    assert user.get().get("credits.reserved") == body["credits"]
    assert client.post(other + "/repair", json=other_body).json() == {"code": "repair_active"}
    assert client.post(path + "/repair", json=body).json() == {"code": "import_not_choosing"}
    stopped = client.post(path + "/stop").json()
    assert stopped["status"] == "stopped" and stopped["repair"]["stopRequested"]
    assert client.post(path + "/stop").json() == stopped
    assert user.get().get("credits.reserved") == 0 and user.get().get("credits.balance") == 500
    user.update({"credits.balance": 1})
    response = client.post(other + "/repair", json=other_body)
    assert response.status_code == 402 and response.json() == {"code": "insufficient_credits"}


def test_a_song_cannot_be_deleted_while_work_runs_in_it(reading, monkeypatch):
    from src.backend import song_zip
    from src.backend.pdf_import import job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    converting = _create(client, b"%PDF-one")
    other = _create(client, b"%PDF-two")
    path, body = _quote(client, converting)
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    song = f"/songs/{converting['sessionId']}"

    def refused():
        response = client.delete(song)
        return response.status_code == 409 and response.json()["code"] == "work_running"

    assert refused()
    # Choosing pages isn't work, and another Song's conversion doesn't count.
    assert client.delete(f"/songs/{other['sessionId']}").json() == {"deleted": True}
    client.post(path + "/stop")

    take = store.db.collection("jobs").document()
    for kind in ("synthesis", "preprocess", "export_mix"):
        take.set({"userId": user.id, "sessionId": converting["sessionId"], "jobKind": kind, "status": "running"})
        assert refused(), kind
    take.delete()

    ref = store.db.collection("songZipExports").document()
    build = {"uid": user.id, "sessionId": converting["sessionId"], "state": "building"}
    ref.set(build | {"updatedAt": song_zip._now()})
    assert refused()
    ref.set(build | {"updatedAt": song_zip._now() - 2 * song_zip._STALE_AFTER})  # its worker died
    assert client.delete(song).json() == {"deleted": True}


def test_a_dead_conversion_does_not_keep_its_song(reading):
    from src.backend.pdf_import import job

    client, store, user = reading
    record = _create(client, b"%PDF-stale")
    _, body = _quote(client, record)
    job.reserve(store, store.get(record["id"], user.id), body)
    old = (job.now() - timedelta(minutes=11)).isoformat()
    store.ref(record["id"]).update({"repair.heartbeatAt": old})
    assert client.delete(f"/songs/{record['sessionId']}").json() == {"deleted": True}
    assert store.ref(record["id"]).get().get("status") == "failed"
    assert user.get().get("credits.reserved") == 0


def test_cloud_transport_releases(reading, monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_JOB_TRANSPORT", "cloud_run_job")
    client, store, user = reading
    record = _create(client, b"%PDF-example")
    path, body = _quote(client, record)
    failed = client.post(path + "/repair", json=body).json()
    assert failed["status"] == "failed" and failed["error"] == {"code": "job_start_failed"}
    assert user.get().get("credits.reserved") == 0 and user.get().get("credits.balance") == 500
    assert not store.session(record).get().to_dict().get("activePdfImportId")


def test_repeat_cancel_and_expire(reading):
    client, store, user = reading
    first = _create(client, b"%PDF-repeat")
    song = first["sessionId"]
    duplicate = client.post(f"/sessions/{song}/pdf-imports", files={"file": ("repeat.pdf", b"%PDF-repeat")})
    assert duplicate.json() == first
    workspace = client.get(f"/songs/{song}/workspace").json()
    assert workspace["song"]["activePdfImportId"] == first["id"]
    assert workspace["messages"][-1]["pdfImportId"] == first["id"]
    path = f"/pdf-imports/{first['id']}"
    assert client.get(path + "/source.pdf").content.startswith(b"%PDF-")
    assert client.get(path + "/pages").json()["pages"][0]["bars"]
    assert client.get(path + "/score-so-far.musicxml").json() == {"code": "nothing_to_download"}
    assert client.delete(path).json()["status"] == "cancelled"
    assert client.delete(path).json() == {"code": "import_not_choosing"}
    # Out of the user's reach, and kept for a support case.
    assert client.get(path + "/source.pdf").json() == {"code": "import_expired"}
    kept = store.get(first["id"], user.id)
    assert kept["endedBy"] == "user" and store.download(kept, "source.pdf") == b"%PDF-repeat"
    record = _create(client, b"%PDF-expired")
    store.ref(record["id"]).update(
        {"expiresAt": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
    )
    path = f"/pdf-imports/{record['id']}"
    assert client.get(path + "/source.pdf").status_code == 410
    assert client.get(path).json()["status"] == "expired"
    kept = store.get(record["id"], user.id)
    assert kept["endedBy"] == "expiry" and store.download(kept, "source.pdf") == b"%PDF-expired"


def test_files_are_deleted_30_days_after_the_end_and_the_song_keeps_its_own(reading):
    from src.backend.pdf_import import job
    from src.backend.pdf_import import store as stored

    client, store, user = reading
    record = _create(client, b"%PDF-old")
    path, body = _quote(client, record)
    client.post(path + "/repair", json=body)
    assert _wait(client, path)["status"] == "done"
    kept = store.get(record["id"], user.id)
    left = datetime.fromisoformat(kept["filesDeleteAt"]) - datetime.fromisoformat(kept["endedAt"])
    assert left == timedelta(days=30)

    asyncio.run(job.sweep(store, None, None))
    assert store.download(kept, "source.pdf")
    store.ref(record["id"]).update({"filesDeleteAt": (job.now() - timedelta(minutes=1)).isoformat()})
    asyncio.run(job.sweep(store, None, None))
    assert {p.name for p in (store.root / record["id"]).iterdir()} == set(stored.SONG_FILES)
    after = store.get(record["id"], user.id)
    assert after["status"] == "done" and after["filesDeletedAt"] and "filesDeleteAt" not in after


def test_one_import_that_cannot_be_ended_does_not_keep_the_others(reading, monkeypatch, caplog):
    from src.backend.pdf_import import job

    client, store, _ = reading
    old = (job.now() - timedelta(minutes=1)).isoformat()
    ids = [_create(client, name)["id"] for name in (b"%PDF-one", b"%PDF-two")]
    for identifier in ids:
        store.ref(identifier).update({"expiresAt": old})
    end_choice, tried = store.end_choice, []

    def once(*args):
        tried.append(args)
        if len(tried) == 1:
            raise RuntimeError("the database is away")
        return end_choice(*args)

    monkeypatch.setattr(store, "end_choice", once)
    asyncio.run(job.sweep(store, None, None))
    assert "expired" in {store.ref(i).get().get("status") for i in ids}
    assert "pdf_import_sweep_error" in caplog.text and "the database is away" in caplog.text


def test_sweep_recovers_lost_execution_and_expired_choice(reading):
    from src.backend.pdf_import import job

    client, store, user = reading
    record = _create(client, b"%PDF-stale")
    path, body = _quote(client, record)
    job.reserve(store, store.get(record["id"], user.id), body)
    old = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
    store.ref(record["id"]).update({"repair.heartbeatAt": old})
    expired = _create(client, b"%PDF-other")
    store.ref(expired["id"]).update({"expiresAt": old})
    asyncio.run(job.sweep(store, None, None))
    assert store.ref(expired["id"]).get().get("status") == "expired"
    assert store.ref(record["id"]).get().get("status") == "failed"
    assert client.get(path).json()["error"] == {"code": "job_failed"}
    lost = store.get(record["id"], user.id)
    assert lost["error"]["step"] == "lost" and old in lost["error"]["message"] and lost["endedBy"] == "cleanup"
    assert user.get().get("credits.reserved") == 0


@pytest.mark.parametrize("reason,code", [("no staves", "pdf_scanned"), ("unknown font", "pdf_unreadable")])
def test_reader_refusal_is_a_record(reading, monkeypatch, caplog, reason, code):
    from src.backend.pdf_import import fermata

    client, store, user = reading
    refusal = _review()
    refusal.refusal = fermata.Refusal(reason=reason)
    monkeypatch.setattr(fermata, "read", lambda _: refusal)
    record = _create(client, b"%PDF-refusal")
    assert record["status"] == "refused" and record["error"] == {"code": code}
    assert not record["questions"] and record["draft"] is None
    # Fermata's own words are kept, and logged with the import's ID.
    kept = store.get(record["id"], user.id)
    assert kept["fermata"]["refusalDetail"] == reason and store.download(kept, "source.pdf")
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("pdf_import_refused")]
    assert f'"detail": "{reason}"' in line and record["id"] in line


@pytest.mark.parametrize("error,status,code", [
    ("unavailable", 503, "reader_unavailable"), ("bug", 500, None),
])
def test_an_upload_that_fails_on_our_side_keeps_the_pdf_and_the_original_error(
    reading, monkeypatch, caplog, error, status, code
):
    from src.backend.pdf_import import api, fermata

    client, store, user = reading
    client = type(client)(client.app, raise_server_exceptions=False)
    song = client.post("/sessions").json()["session_id"]

    def fail(*_):
        if error == "bug":
            raise OSError("the disk is full")
        raise fermata.FermataUnavailable("Fermata failed (/read 500: glyph 42 has no outline)")

    monkeypatch.setattr(api.fermata, "read", fail)
    response = client.post(f"/sessions/{song}/pdf-imports", files={"file": ("a.pdf", b"%PDF-mine")})
    message = "the disk is full" if error == "bug" else "glyph 42 has no outline"
    assert response.status_code == status and message not in response.text
    if code:
        assert response.json() == {"code": code}
    [record] = [d.to_dict() for d in store.db.collection("pdfImports").where("uid", "==", user.id).stream()]
    assert record["status"] == "rejected" and message in record["error"]["message"] and record["filesDeleteAt"]
    assert store.download(record, "source.pdf") == b"%PDF-mine"
    assert message in caplog.text and "Traceback" in caplog.text
    assert "activePdfImportId" not in store.session(record).get().to_dict()


def test_the_readers_answer_is_kept_in_the_error(monkeypatch, caplog):
    import httpx

    from src.backend.pdf_import import fermata

    monkeypatch.setenv("FERMATA_READER_URL", "http://reader.test")
    monkeypatch.setenv("FERMATA_READER_AUTH", "none")
    answer = httpx.Response(422, json={"code": "unreadable", "detail": "page 3: broken content stream"})
    monkeypatch.setattr(fermata.httpx, "post", lambda *_, **__: answer)
    with pytest.raises(fermata.FermataUnreadable, match="/facts 422: .*page 3: broken content stream"):
        fermata.facts(b"%PDF-")

    def refuse(*_, **__):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(fermata.httpx, "post", refuse)
    with pytest.raises(fermata.FermataUnavailable):
        fermata.read(b"%PDF-")
    assert caplog.text.count("pdf_import_reader_unreachable") == 2 and "connection refused" in caplog.text


def test_an_error_keeps_its_causes_and_loses_its_keys(monkeypatch):
    from src.backend.pdf_import.logs import MAX_STEP, _short, original

    monkeypatch.setenv("PDF_IMPORT_GEMINI_API_KEY", "made-up-key")
    try:
        try:
            raise ValueError("sent made-up-key")
        except ValueError as exc:
            raise RuntimeError("no answer") from exc
    except RuntimeError as exc:
        assert original(exc) == "RuntimeError: no answer <- ValueError: sent [key]"
    step = _short({"command": "x" * 9_000, "list": ["y"] * 60})
    assert step["command"].endswith("[1000 more characters]") and step["list"][-1] == "[10 more]"
    assert len(str(step)) < MAX_STEP


def test_gate_failure_keeps_reader_questions(reading, monkeypatch):
    from src.backend.pdf_import import api

    def crash(*args):
        raise IndexError

    monkeypatch.setattr(api, "validate", crash)
    client, _, _ = reading
    record = _create(client, b"%PDF-example")
    assert [q["kind"] for q in record["questions"]] == ["part", "ink"]


def test_reader_unavailable_and_allowlist(reading, monkeypatch):
    from src.backend.pdf_import import fermata

    client, store, _ = reading
    song = client.post("/sessions").json()["session_id"]

    def unavailable(*args):
        raise fermata.FermataUnavailable()

    monkeypatch.setattr(fermata, "read", unavailable)
    response = client.post(f"/sessions/{song}/pdf-imports", files={"file": ("file.pdf", b"%PDF-")})
    assert response.status_code == 503 and response.json() == {"code": "reader_unavailable"}
    assert not store.db.collection("sessions").document(song).get().to_dict().get("activePdfImportId")
    monkeypatch.setenv("PDF_IMPORT_ALLOWLIST", "someone-else")
    assert not client.get("/pdf-imports/availability").json()["enabled"]
    assert client.get("/pdf-imports/anything").status_code == 403


def test_stale_quote_and_invalid_requests_do_not_reserve(reading):
    client, store, user = reading
    record = _create(client, b"%PDF-example")
    path, body = _quote(client, record)
    assert client.post(path + "/quote", json={"barRanges": [[3, 6]]}).json() == {"code": "bars_invalid"}
    assert client.post(path + "/repair", json=dict(body, credits=1)).json() == {"code": "quote_changed"}
    assert client.post(path + "/repair", json=dict(body, title=" ")).json() == {"code": "title_invalid"}
    ref = store.db.collection("pdfImportQuotes").document(body["quoteId"])
    ref.update({"expiresAt": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
    assert client.post(path + "/repair", json=body).json() == {"code": "quote_expired"}
    assert user.get().get("credits.reserved") == 0
    assert client.get(path).json()["status"] == "choosing"


PDF, MUSICXML = ("other.pdf", b"%PDF-replacement"), ("other.xml", b"<score-partwise/>")


def _replace(client, record, file):
    """The user chose Replace: a PDF or a MusicXML file for the same Song."""
    route = "pdf-imports" if file is PDF else "upload"
    return client.post(
        f"/sessions/{record['sessionId']}/{route}", files={"file": file}, data={"replace": "true"}
    )


def _refused_as_busy(client, record):
    pdf, xml = _replace(client, record, PDF), _replace(client, record, MUSICXML)
    return (pdf.status_code, pdf.json()) == (409, {"code": "song_busy"}) and (
        xml.status_code, xml.json()["code"]) == (409, "work_running")


def _sing_all(record, name, *, score="example-score", retry_of=None):
    """Sing it pressed in this Song, or Retry: a job of one take for 2 credits."""
    job_id = f"{record['id']}-{name}"
    return {
        "jobId": job_id, "uid": record["uid"], "sessionId": record["sessionId"], "scoreId": score,
        "status": "running", "stage": "singing", "revision": 0, "quote": {"total": 2, "scoreVersion": 1},
        "items": [{
            "itemId": "take:P1:lyrics", "type": "take", "rowId": "P1", "mode": "lyrics",
            "childJobId": f"{job_id}-take", "creditsReserved": 2, "creditsCharged": 0,
            "estimatedSeconds": 59, "unitSeconds": 30, "status": "queued",
        }],
    } | ({"retryOf": retry_of} if retry_of else {})


def _scored_song(client, store, uid):
    """A Song with a score, and no import."""
    sid = client.post("/sessions").json()["session_id"]
    record = {"id": sid, "uid": uid, "sessionId": sid}
    store.session(record).update({"scoreId": "example-score", "currentScoreVersion": 1})
    return record


def _held(store, uid):
    docs = store.db.collection("credit_reservations").where("userId", "==", uid).stream()
    return sorted(doc.id for doc in docs if doc.get("status") == "pending")


def test_replace_is_refused_while_anything_runs_and_stops_nothing(reading, monkeypatch):
    from src.backend import song_zip
    from src.backend.pdf_import import job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    path, body = _quote(client, record)
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    assert _refused_as_busy(client, record)
    assert client.get(path).json()["status"] == "repairing"
    assert user.get().get("credits.reserved") == body["credits"]
    assert store.session(record).get().get("activePdfImportId") == record["id"]
    _create(client, b"%PDF-another-song")  # other Songs stay usable
    assert client.post(path + "/stop").json()["status"] == "stopped"

    take = store.db.collection("jobs").document()
    for kind in ("synthesis", "preprocess", "export_mix"):
        take.set({"userId": user.id, "sessionId": record["sessionId"], "jobKind": kind, "status": "running"})
        assert _refused_as_busy(client, record), kind
        assert take.get().get("status") == "running"
    take.delete()

    parent = store.db.collection("singAllJobs").document(f"{record['id']}-parent")
    parent.set({"uid": user.id, "sessionId": record["sessionId"], "status": "running"})
    user.update({"activeSingAllJobId": parent.id})
    assert _refused_as_busy(client, record)
    assert parent.get().to_dict() == {"uid": user.id, "sessionId": record["sessionId"], "status": "running"}
    parent.update({"status": "completed"})

    build = store.db.collection("songZipExports").document()
    build.set({"uid": user.id, "sessionId": record["sessionId"], "state": "building", "updatedAt": song_zip._now()})
    assert _refused_as_busy(client, record)
    build.delete()
    assert _replace(client, record, PDF).json()["status"] == "choosing"


def test_another_pdf_takes_the_place_of_one_whose_pages_are_being_chosen(reading):
    client, store, _user = reading
    record = _create(client, b"%PDF-original")
    create = f"/sessions/{record['sessionId']}/pdf-imports"
    assert client.post(create, files={"file": PDF}).json() == {"code": "song_busy"}  # not confirmed
    other = _replace(client, record, PDF).json()
    assert other["status"] == "choosing"
    assert store.session(record).get().get("activePdfImportId") == other["id"]
    assert client.get(f"/pdf-imports/{record['id']}").json()["status"] == "cancelled"


def _mxl():
    from io import BytesIO
    from zipfile import ZipFile

    packed = BytesIO()
    with ZipFile(packed, "w") as archive:
        archive.writestr("META-INF/container.xml", """<container><rootfiles>
            <rootfile full-path="score.xml"/></rootfiles></container>""")
        archive.writestr("score.xml", MUSICXML[1])
    return "other.mxl", packed.getvalue()


every_upload = pytest.mark.parametrize("file", [PDF, MUSICXML, _mxl()], ids=["PDF", "MusicXML", "MXL"])


def _pay_for_a_part(store, record, body, uid):
    """A round that ran out of budget after fixing something: charged, with a score so far to download."""
    from src.backend.pdf_import import finish, job

    job.reserve(store, store.get(record["id"], uid), body)
    working = store.get(record["id"], uid)
    store.put(working, "score_so_far.musicxml", b"<paid-score/>")
    return finish.end_round(store, working, fixed=True, reason="budget", remaining=[])


@pytest.fixture
def paid(reading):
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    path, body = _quote(client, record)
    _pay_for_a_part(store, record, body, user.id)
    assert user.get().get("credits") == {"balance": 500 - body["credits"], "reserved": 0, "overdrafted": False}

    def state():
        """All that a replacement which fails must leave as it was."""
        download = client.get(path + "/score-so-far.musicxml")
        assert (download.status_code, download.content) == (200, b"<paid-score/>")
        song = store.session(record).get().to_dict()
        imports = store.db.collection("pdfImports").where("sessionId", "==", record["sessionId"]).stream()
        return dict(
            credits=user.get().get("credits"), imports={doc.id: doc.to_dict() for doc in imports},
            ledger=len(list(user.collection("credit_ledger").stream())), history=song["history"],
            open=song["activePdfImportId"], score=song.get("scoreId"),
        )

    return client, store, user, record, path, state


def _before_the_switch(client, monkeypatch, step):
    """Run `step` after the new files are read, while they are being stored."""
    from src.backend.pdf_import import api

    sessions = client.app.state.sessions
    put, stage = api.Store.put, sessions._stage_score
    monkeypatch.setattr(api.Store, "put", lambda store, record, name, data: (
        step() if name == "pages.json" else None, put(store, record, name, data))[1])
    monkeypatch.setattr(sessions, "_stage_score", lambda *args: (step(), stage(*args))[1])


@every_upload
def test_a_new_score_that_cannot_be_stored_leaves_the_paid_one(paid, monkeypatch, file):
    client, store, _user, record, _path, state = paid
    before, folders = state(), {path.name for path in store.root.iterdir()}

    def full():
        raise OSError("storage failed")

    with monkeypatch.context() as patch:
        _before_the_switch(client, patch, full)
        with pytest.raises(OSError, match="storage failed"):
            _replace(client, record, file)
    assert state() == before
    assert {path.name for path in store.root.iterdir()} == folders  # nothing left of the new PDF
    assert _replace(client, record, file).is_success  # the user tries again


@every_upload
def test_a_switch_that_is_rolled_back_leaves_the_paid_one(paid, monkeypatch, file):
    from google.api_core.exceptions import InternalServerError
    from google.cloud.firestore_v1.transaction import Transaction

    client, _store, _user, record, _path, state = paid
    before, commit, refused = state(), Transaction._commit, []

    def fail(transaction):
        written = {}
        for write in transaction._write_pbs:
            name = write.update.name.split("/documents/")[1]
            written.setdefault(name, set()).update(write.update.fields)
        if f"pdfImports/{record['id']}" in written:
            refused.append(written)
            raise InternalServerError("the database failed")
        return commit(transaction)

    with monkeypatch.context() as patch:
        patch.setattr(Transaction, "_commit", fail)
        with pytest.raises(InternalServerError):
            _replace(client, record, file)
    assert state() == before
    # The old import's end was in the same write as the new score.
    (written,) = refused
    if file is PDF:
        assert len([name for name in written if name.startswith("pdfImports/")]) == 2
    else:
        assert "scoreId" in written[f"sessions/{record['sessionId']}"]
    assert _replace(client, record, file).is_success


@every_upload
def test_convert_pressed_while_the_new_score_is_stored_is_not_stopped(reading, monkeypatch, file):
    from src.backend.pdf_import import job

    client, store, user = reading
    record = _create(client, b"%PDF-original")
    _, body = _quote(client, record)
    _before_the_switch(client, monkeypatch, lambda: job.reserve(store, store.get(record["id"], user.id), body))
    response = _replace(client, record, file)
    assert (response.status_code, response.json()["code"]) == (409, "song_busy" if file is PDF else "work_running")
    assert store.get(record["id"], user.id)["status"] == "repairing"
    assert user.get().get("credits.reserved") == body["credits"]
    song = store.session(record).get().to_dict()
    assert song["activePdfImportId"] == record["id"] and not song.get("scoreId")


@every_upload
def test_a_part_paid_for_while_the_new_score_is_stored_is_kept(reading, monkeypatch, file):
    """The user chose Replace before this score was there: they have to choose it again."""
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    path, body = _quote(client, record)
    _before_the_switch(client, monkeypatch, lambda: _pay_for_a_part(store, record, body, user.id))
    assert _replace(client, record, file).status_code == 409
    assert client.get(path).json()["status"] == "choosing"
    assert client.get(path + "/score-so-far.musicxml").status_code == 200
    assert user.get().get("credits") == {"balance": 500 - body["credits"], "reserved": 0, "overdrafted": False}


@every_upload
def test_convert_and_replace_at_the_same_moment_only_one_wins(reading, file):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from src.backend import credits
    from src.backend.pdf_import import job

    client, store, user = reading
    for _ in range(3):
        record = _create(client, b"%PDF-original")
        _, body = _quote(client, record)
        choice = store.get(record["id"], user.id)
        together = Barrier(2)

        def convert(choice=choice, body=body, together=together):
            together.wait()
            try:
                job.reserve(store, choice, body)
            except ImportErrorCode as exc:
                assert exc.code in ("import_not_choosing", "song_busy")
                return False
            return True

        def replace(record=record, together=together):
            together.wait()
            return _replace(client, record, file).is_success

        with ThreadPoolExecutor(2) as pool:
            converted, replaced = pool.submit(convert), pool.submit(replace)
            converted, replaced = converted.result(), replaced.result()
        assert converted != replaced
        assert store.get(record["id"], user.id)["status"] == ("repairing" if converted else "cancelled")
        assert user.get().get("credits.reserved") == (body["credits"] if converted else 0)
        if converted:
            credits.release_credits(user.id, f"pdf-import-{record['id']}-1")
            user.update({"activePdfImportId": None})


@every_upload
def test_a_new_score_takes_the_place_of_a_paid_part_in_one_write(paid, file):
    client, store, user, record, path, state = paid
    before = state()
    response = _replace(client, record, file)
    assert response.is_success, response.text
    old = store.get(record["id"], user.id)
    assert (old["status"], old["endedBy"]) == ("cancelled", "replace")
    assert client.get(path + "/score-so-far.musicxml").status_code == 410
    song = store.session(record).get().to_dict()
    cards = [entry["content"] for entry in song["history"][len(before["history"]):]]
    if file is PDF:
        assert song["activePdfImportId"] == response.json()["id"] != record["id"]
        assert cards == ["pdf_import_cancelled", "pdf_import_created"]
    else:
        assert "activePdfImportId" not in song and song["scoreId"] == response.json()["score_id"]
        assert cards == ["pdf_import_cancelled"]
    assert user.get().get("credits") == before["credits"]
    assert len(list(user.collection("credit_ledger").stream())) == before["ledger"]


def test_a_refused_pdf_says_why_and_keeps_the_chosen_pages(reading, monkeypatch):
    from src.backend.pdf_import import api

    client, store, _user = reading
    record = _create(client, b"%PDF-original")
    monkeypatch.setattr(api, "_inspect", lambda *_: (90, "other", "pdf_too_many_pages", None))
    refused = _replace(client, record, PDF)
    assert refused.status_code == 201
    assert (refused.json()["status"], refused.json()["error"]["code"]) == ("refused", "pdf_too_many_pages")
    song = store.session(record).get().to_dict()
    assert song["activePdfImportId"] == record["id"]
    assert [entry["pdfImportId"] for entry in song["history"]] == [record["id"], refused.json()["id"]]
    assert client.get(f"/pdf-imports/{record['id']}").json()["status"] == "choosing"


def test_convert_pressed_while_another_pdf_is_read_is_not_stopped(reading, monkeypatch):
    from src.backend.pdf_import import api, job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    _, body = _quote(client, record)
    read = api._read

    def convert_then_read(*args):
        job.reserve(store, store.get(record["id"], user.id), body)
        return read(*args)

    monkeypatch.setattr(api, "_read", convert_then_read)
    assert _replace(client, record, PDF).json() == {"code": "song_busy"}
    assert store.get(record["id"], user.id)["status"] == "repairing"
    assert user.get().get("credits.reserved") == body["credits"]


def test_the_score_write_itself_refuses_a_song_where_work_started(service, tmp_path):
    import asyncio

    from src.backend import main
    from src.backend.session import SongBusyError

    client, store, user = service
    song = _scored_song(client, store, user.id)
    parent = _sing_all(song, "running")
    store.db.collection("singAllJobs").document(parent["jobId"]).set(parent)
    user.update({"activeSingAllJobId": parent["jobId"]})
    sessions = client.app.state.sessions
    source = sessions.session_dir(song["sessionId"]) / "new.xml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("<score-partwise/>")
    with pytest.raises(SongBusyError):
        asyncio.run(sessions.commit_uploaded_score(
            song["sessionId"], score_id="new-score", score={"source_musicxml_path": str(source)},
            summary={"parts": []}, files={},
            busy=partial(main._work_running_in, user.id, song["sessionId"]),
        ))
    assert store.session(song).get().get("scoreId") == "example-score"


@pytest.mark.parametrize("retry", [False, True], ids=["Sing it", "Retry"])
def test_sing_all_cannot_start_while_a_pdf_is_converted_in_its_song(reading, monkeypatch, retry):
    from src.backend import sing_all_store
    from src.backend.pdf_import import job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    store.session(record).update({"scoreId": "example-score", "currentScoreVersion": 1})
    path, body = _quote(client, record)
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    held = _held(store, user.id)
    original = store.db.collection("singAllJobs").document(f"{record['id']}-original")
    if retry:
        monkeypatch.setattr(sing_all_store, "retryable", lambda _job: True)
        original.set({"uid": user.id})
    job_wanted = _sing_all(store.get(record["id"], user.id), "late", retry_of=original.id if retry else None)
    result = sing_all_store.create_job_with_reservations(job_wanted)
    assert (result.status, result.reason) == ("refused", "pdf_import_open")
    assert _held(store, user.id) == held and user.get().get("credits.reserved") == body["credits"]
    assert not store.db.collection("singAllJobs").document(job_wanted["jobId"]).get().exists
    assert not retry or original.get().to_dict() == {"uid": user.id}

    # Another Song can Sing All meanwhile.
    other = _scored_song(client, store, user.id)
    assert sing_all_store.create_job_with_reservations(_sing_all(other, "other")).status == "reserved"
    assert user.get().get("credits.reserved") == body["credits"] + 2


def test_a_pdf_cannot_be_opened_or_converted_while_its_song_sings_all(reading):
    from src.backend import sing_all_store

    client, store, user = reading
    song = _scored_song(client, store, user.id)
    assert sing_all_store.create_job_with_reservations(_sing_all(song, "first")).status == "reserved"
    assert _replace(client, song, PDF).json() == {"code": "song_busy"}

    # Even with its pages already chosen, Convert holds no credits.
    record = _create(client, b"%PDF-original")
    path, body = _quote(client, record)
    parent = store.db.collection("singAllJobs").document(_sing_all(song, "first")["jobId"])
    parent.update({"sessionId": record["sessionId"]})
    assert client.post(path + "/repair", json=body).json() == {"code": "song_busy"}
    assert user.get().get("credits.reserved") == 2


def test_a_pdf_and_a_sing_all_at_the_same_moment_only_one_starts(reading):
    """Two tabs. Whichever writes first wins; the other leaves nothing behind."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from src.backend import sing_all_store

    client, store, user = reading
    template = store.get(_create(client, b"%PDF-original")["id"], user.id)
    for turn in range(4):
        song = _scored_song(client, store, user.id)
        parent = _sing_all(song, f"turn-{turn}")
        record = template | {"id": f"{song['id']}-pdf", "sessionId": song["sessionId"]}
        together = Barrier(2)

        def sing(parent=parent, together=together):
            together.wait()
            return sing_all_store.create_job_with_reservations(parent).status == "reserved"

        def open_pdf(record=record, together=together):
            together.wait()
            try:
                store.create(record)
            except ImportErrorCode as exc:
                assert exc.code == "song_busy"
                return False
            return True

        with ThreadPoolExecutor(2) as pool:
            sang, opened = pool.submit(sing), pool.submit(open_pdf)
            sang, opened = sang.result(), opened.result()
        assert sang != opened
        assert user.get().get("credits.reserved") == (2 if sang else 0)
        assert bool(store.session(song).get().to_dict().get("activePdfImportId")) == opened
        assert store.ref(record["id"]).get().exists == opened
        if sang:
            from src.backend.credits import release_credits

            release_credits(user.id, parent["items"][0]["childJobId"])
            user.update({"activeSingAllJobId": None})
