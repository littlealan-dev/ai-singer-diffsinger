"""B1 PDF import tests use local fixtures and fake repair only."""

import json
from datetime import datetime, timedelta, timezone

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
    return dict(id="import", uid="owner", status="choosing", round=1, barCount=4, questions=[]) | changes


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


def test_circles_use_score_order_and_hide_private_details():
    gate = Validation(
        p1=[
            Problem("notes", [3], [2], 1, "overlap"),
            Problem("lyrics", [3, 4], [2], 1, "private"),
            Problem("signs", [4], [2], 1, "same staff-bar"),
            Problem("words", [], [], 1, "private"),
            Problem("words", [], [], 1, "private"),
        ]
    )
    questions = reading_questions(_score(), _review(), gate)
    assert [q["kind"] for q in questions] == ["part", "ink", "check", "check", "check"]
    assert questions[0]["barIndexes"] == [1, 2] and questions[0]["bars"] == ["0", "1"]
    assert len(questions[0]["staves"]) == 2
    assert questions[1]["staves"] == [dict(partId="P1", partName="Keys", staff=2, staffCount=2)]
    assert questions[2]["need"] == "fix" and questions[2]["category"] == "lyrics"
    assert questions[-1]["bar"] is None and questions[-1]["barIndexes"] == []
    assert [q.get("why") for q in questions] == ["why part", "why ink", None, None, None]
    assert "private" not in str(questions)
    record = _record(questions=questions)
    # Four staff-bars on the first system, two on the second and one title.
    for ranges, spots, cost in [([[1, 4]], 7, 24), ([[2, 2], [4, 4]], 4, 23), ([[3, 3]], 2, 22)]:
        quote = make_quote(record, {"barRanges": ranges}, "example", 50, NOW)
        assert quote["circledBars"] == spots and quote["credits"] == cost
        assert quote["budgetUsd"] == round(cost * 0.11, 2)
        assert quote["bars"] == sum(b - a + 1 for a, b in ranges)
        assert set(PdfImportQuote.model_validate(quote).model_dump(mode="json")) == {
            "quoteId",
            "barRanges",
            "bars",
            "circledBars",
            "credits",
            "rule",
            "balance",
            "etaSeconds",
            "expiresAt",
        }
        assert quote["rule"] == dict(
            baseCredits=20, barsPerCredit=5, circledBarsPerCredit=3, rateVersion="2026-12-27"
        )


@pytest.mark.parametrize("chosen, credits", [(1, 21), (5, 21), (6, 22), (76, 36), (332, 87)])
def test_quote_grows_with_the_chosen_bars(chosen, credits):
    """No circles: 20 credits, plus 1 for every 5 bars that are chosen, however long the score is."""
    record = _record(barCount=332)
    quote = make_quote(record, {"barRanges": [[1, chosen]]}, "example", 50, NOW)
    assert (quote["bars"], quote["circledBars"], quote["credits"]) == (chosen, 0, credits)
    assert quote["budgetUsd"] == round(credits * 0.11, 2)
    if chosen > 2:  # ranges with a gap: only their own bars count
        split = make_quote(record, {"barRanges": [[1, 1], [333 - chosen + 1, 332]]}, "example", 50, NOW)
        assert (split["bars"], split["credits"]) == (chosen, credits)


def test_extra_file_bar_does_not_cancel_independent_pdf_gaps():
    review = _review()
    review.questions = []
    gate = Validation(
        line_up={1: 1, 2: None, 3: 3, 4: 5},
        p1=[
            Problem("bars", [], [], None, "totals"),
            Problem("bars", [], [], 1, "missing"),
            Problem("bars", [2], [], None, "extra"),
            Problem("bars", [], [], 1, "missing"),
        ],
    )
    questions = reading_questions(_score(), review, gate)
    assert [(q["barIndexes"], len(q["staves"])) for q in questions] == [([2], 2), ([1], 0), ([3], 0)]
    record = _record(questions=questions)
    for ranges, spots, credits in [([[1, 4]], 4, 23), ([[2, 2]], 2, 22), ([[3, 4]], 1, 22)]:
        quote = make_quote(record, {"barRanges": ranges}, "example", 50, NOW)
        assert (quote["circledBars"], quote["credits"]) == (spots, credits)


def test_missing_opening_and_trailing_bars_survive_an_extra_file_bar():
    review = _review()
    review.questions = []
    gate = Validation(
        line_up={1: 2, 2: 3, 3: None, 4: 4},
        p1=[
            Problem("bars", [], [], None, "totals"),
            Problem("bars", [], [], 1, "missing opening"),
            Problem("bars", [3], [], None, "extra"),
            Problem("bars", [], [], 2, "missing last"),
        ],
    )
    questions = reading_questions(_score(), review, gate)
    assert [(q["barIndexes"], q.get("beforeBar")) for q in questions] == [
        ([3], None), ([1], True), ([4], None),
    ]
    quote = make_quote(_record(questions=questions), {"barRanges": [[1, 1], [4, 4]]}, "example", 50, NOW)
    assert quote["circledBars"] == 2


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
    qs = reading_questions(_score(), _review(), Validation(p1=[Problem("words", [], [], 1, "private")]))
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
    }
    assert set(PdfImport.model_json_schema()["properties"]) == expected
    choosing = PdfImport.model_validate(doc).model_dump(mode="json")
    assert set(choosing) == expected
    assert choosing["file"] == {"name": "example.pdf", "bytes": 250, "pageCount": 1}
    assert choosing["draft"] == doc["draft"]
    assert choosing["questions"] == qs
    regular = {"id", "kind", "bar", "bars", "barIndexes", "staves"}
    assert set(qs[0]) == regular | {"why"}
    assert set(qs[-1]) == regular | {"need", "category"} and qs[-1]["bar"] is None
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
    from src.backend import firebase_app, credits
    from src.backend.pdf_import import api, job

    uid = uuid4().hex
    db = firestore.Client(project="demo-sig253-local", credentials=AnonymousCredentials())
    monkeypatch.setattr(firebase_app, "_firestore_client", db)
    user = db.collection("users").document(uid)
    user.set({"credits": {"balance": 500, "reserved": 0, "overdrafted": False}})
    monkeypatch.setattr(
        credits, "ensure_billing_state_for_login", lambda *args, **kwargs: user.get().to_dict()
    )
    storage = bool(
        request.node.name == "test_local_reader_flow"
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
        from src.backend import main
        from src.api.score import parse_score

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
    assert q["bars"] == 2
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
    notes = """<note><pitch><step>C</step><octave>4</octave></pitch><duration>4</duration>
            <type>whole</type><lyric><text>day</text></lyric></note>"""
    measures = "".join(f'<measure number="{i}">{notes}</measure>' for i in range(1, 4))
    review.musicxml = f"""<score-partwise version="4.0"><part-list>
        <score-part id="P1"><part-name>Voice</part-name></score-part></part-list>
        <part id="P1"><measure number="0"><attributes><divisions>1</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time></attributes>{notes}</measure>
        {measures}</part></score-partwise>"""
    monkeypatch.setattr(api, "_inspect", lambda *_: (1, "other", None))
    monkeypatch.setattr(api.fermata, "read", lambda _: review)
    monkeypatch.setattr(api.fermata, "facts", lambda _: {"pages": [], "systems": []})
    monkeypatch.setattr(api, "validate", lambda *_: Validation(p1=[Problem("words", [], [], 1, "private")]))
    return service


def test_fake_finish(reading):
    client, store, user = reading
    record = _create(client, b"%PDF-example")
    assert record["status"] == "choosing"
    assert record["questions"][-1]["category"] == "words"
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
    client, store, _ = reading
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
    assert not (store.root / first["id"]).exists()
    record = _create(client, b"%PDF-expired")
    store.ref(record["id"]).update(
        {"expiresAt": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
    )
    path = f"/pdf-imports/{record['id']}"
    assert client.get(path + "/source.pdf").status_code == 410
    assert client.get(path).json()["status"] == "expired"
    assert not (store.root / record["id"]).exists()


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
    job.sweep(store)
    assert store.ref(expired["id"]).get().get("status") == "expired"
    assert store.ref(record["id"]).get().get("status") == "failed"
    assert client.get(path).json()["error"] == {"code": "job_failed"}
    assert user.get().get("credits.reserved") == 0


@pytest.mark.parametrize("reason,code", [("no staves", "pdf_scanned"), ("unknown font", "pdf_unreadable")])
def test_reader_refusal_is_a_record(reading, monkeypatch, reason, code):
    from src.backend.pdf_import import fermata

    client, _, _ = reading
    refusal = _review()
    refusal.refusal = fermata.Refusal(reason=reason)
    monkeypatch.setattr(fermata, "read", lambda _: refusal)
    record = _create(client, b"%PDF-refusal")
    assert record["status"] == "refused" and record["error"] == {"code": code}
    assert not record["questions"] and record["draft"] is None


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


def test_replacing_running_import_releases_before_new_choice(reading, monkeypatch):
    from src.backend.pdf_import import job

    monkeypatch.setattr(job, "FAKE_SECONDS", 20)
    client, store, user = reading
    record = _create(client, b"%PDF-original")
    path, body = _quote(client, record)
    assert client.post(path + "/repair", json=body).json()["status"] == "repairing"
    create = f"/sessions/{record['sessionId']}/pdf-imports"
    files = {"file": ("other.pdf", b"%PDF-replacement")}
    assert client.post(create, files=files).json() == {"code": "song_busy"}
    other = client.post(create, files=files, data={"replace": "true"}).json()
    assert other["status"] == "choosing"
    assert store.session(record).get().get("activePdfImportId") == other["id"]
    assert client.get(path).json()["status"] == "stopped"
    assert user.get().get("credits.reserved") == 0
