"""Reader HTTP contract, without a running reader or Google credentials."""

from unittest.mock import Mock

import httpx
import pytest
from google.auth.exceptions import DefaultCredentialsError

from src.backend.pdf_import import fermata


URL = "https://reader.test"
PDF = b"%PDF-1.7"
FACTS = {"pages": [{"page": 1, "glyphs": []}], "systems": []}


@pytest.fixture
def post(monkeypatch):
    monkeypatch.setenv("FERMATA_READER_URL", URL + "/")
    monkeypatch.setenv("FERMATA_READER_AUTH", "none")
    monkeypatch.delenv("FERMATA_READER_TIMEOUT_SECONDS", raising=False)
    mock = Mock()
    monkeypatch.setattr(httpx, "post", mock)
    return mock


def _review(reason=None):
    return {
        "copyistRev": "revision",
        "readerVersion": "0.1.0",
        "refusal": {"reason": reason} if reason else None,
        "musicxml": "" if reason else "<score-partwise/>",
        "fmn": "" if reason else "bar 0",
        "pages": [],
        "unread": [],
        "questions": [],
        "latent": [],
        "stats": {"ms": 7, "systems": 0, "bars": 0, "notes": 0, "syllables": 0},
    }


@pytest.mark.parametrize(
    "reason",
    [
        "it has no staves drawn as lines: it is not a notation program's PDF (a scan, or a picture)",
        "its music font is not one whose glyphs this reader knows",
    ],
)
def test_refusal_is_a_review(post, reason):
    post.return_value = httpx.Response(200, json=_review(reason))
    review = fermata.read(PDF)
    assert review.refusal.reason == reason
    assert review.music_pages == review.staff_bars == review.unread_staff_bars == 0
    post.assert_called_once_with(
        URL + "/read",
        headers={"Content-Type": "application/pdf"},
        content=PDF,
        timeout=30,
    )


def test_review_preserves_printed_labels_staff_names_and_choices(post):
    data = _review()
    bbox = [2, 3, 4, 5]
    rewrite = {"staff": "P.2", "bar": "0", "fmn": "P.2: c3/4"}
    question = {
        "id": "ink-0-P.2",
        "bar": "0",
        "bars": ["0"],
        "staves": ["P.2"],
        "kind": "ink",
        "ask": "Which reading?",
        "why": "a stem",
        "page": 1,
        "spot": [bbox],
        "choices": [{"label": "first", "rewrite": [rewrite]}],
        "draft": [rewrite],
    }
    data.update(
        pages=[
            {"page": 1, "width_pt": 600, "height_pt": 800, "systems": 0, "bars": []},
            {
                "page": 2,
                "width_pt": 600,
                "height_pt": 800,
                "systems": 1,
                "bars": [
                    {"number": "0", "staff": staff, "bbox": bbox}
                    for staff in ("P.1", "P.2")
                ],
            },
        ],
        unread=[{"bar": 0, "staff": "P.2", "reason": "a stem"}],
        questions=[question],
        latent=[dict(question, id="alternative")],
        stats={"ms": 11, "systems": 1, "bars": 1, "notes": 1, "syllables": 0},
    )
    post.return_value = httpx.Response(200, json=data)
    review = fermata.read(PDF)
    assert review.refusal is None
    assert review.music_pages == 1
    assert review.staff_bars == 2
    assert review.unread_staff_bars == 1
    assert review.questions[0].choices[0].rewrite[0].staff == "P.2"
    assert review.model_dump(mode="json", by_alias=True) == data


def test_facts_uses_service_audience_and_configured_timeout(post, monkeypatch):
    monkeypatch.delenv("FERMATA_READER_AUTH")
    monkeypatch.setenv("FERMATA_READER_TIMEOUT_SECONDS", "4.5")
    fetch = Mock(return_value="mocked")
    monkeypatch.setattr(fermata.id_token, "fetch_id_token", fetch)
    post.return_value = httpx.Response(200, json=FACTS)
    assert fermata.facts(PDF) == FACTS
    assert fetch.call_count == 1
    assert fetch.call_args.args[1] == URL
    post.assert_called_once_with(
        URL + "/facts",
        content=PDF,
        timeout=4.5,
        headers={"Content-Type": "application/pdf", "Authorization": "Bearer mocked"},
    )


def test_auth_failure_is_unavailable(post, monkeypatch):
    monkeypatch.setenv("FERMATA_READER_AUTH", "id_token")
    monkeypatch.setattr(
        fermata.id_token, "fetch_id_token", Mock(side_effect=DefaultCredentialsError())
    )
    with pytest.raises(fermata.FermataUnavailable):
        fermata.facts(PDF)
    post.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("unreachable"),
        httpx.ReadTimeout("timeout"),
        httpx.Response(500),
        httpx.Response(502),
        httpx.Response(503),
        httpx.Response(504),
    ],
)
def test_retries_once_and_can_recover(post, failure):
    post.side_effect = [failure, httpx.Response(200, json=FACTS)]
    assert fermata.facts(PDF) == FACTS
    first, retry = post.call_args_list
    assert first == retry


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("unreachable"),
        httpx.ReadTimeout("timeout"),
        httpx.Response(500, json={"code": "read_crashed"}),
        httpx.Response(503, json={"code": "read_timeout"}),
    ],
)
def test_exhausted_retry_is_unavailable(post, failure):
    post.side_effect = [failure, failure]
    with pytest.raises(fermata.FermataUnavailable):
        fermata.read(PDF)
    assert post.call_count == 2


@pytest.mark.parametrize("endpoint", [fermata.read, fermata.facts])
@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(400), fermata.FermataUnreadable),
        (httpx.Response(413), fermata.PdfTooLarge),
        (httpx.Response(429), fermata.FermataUnreadable),
        (httpx.Response(200, content=b"not JSON"), fermata.FermataUnreadable),
        (httpx.Response(200, json=[]), fermata.FermataUnreadable),
        (httpx.Response(200, json={"pages": []}), fermata.FermataUnreadable),
    ],
)
def test_bad_pdf_or_bad_response_is_not_retried(post, endpoint, response, error):
    post.return_value = response
    with pytest.raises(error):
        endpoint(PDF)
    post.assert_called_once()
