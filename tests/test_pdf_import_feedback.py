"""The rating of a converted score and the credits it gives back. Fake conversions on the emulator only."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from google.api_core.exceptions import ServiceUnavailable
from google.cloud.firestore_v1.base_query import FieldFilter

from src.backend import credits
from src.backend.pdf_import import feedback
from src.backend.pdf_import.records import ImportErrorCode, now
from tests.test_pdf_import import _create, _quote, _wait, reading, service  # noqa: F401 - fixtures


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", "25")
    monkeypatch.delenv("PDF_IMPORT_FEEDBACK_ENDS_AT", raising=False)


def _convert(service, plan=500, packs=()):  # noqa: F811
    """One conversion, paid from `plan` credits and then from packs of (credits, days left)."""
    client, store, user = service
    for index, (left, days) in enumerate(packs):
        _pack(store, user, index, left, days)
    if packs:
        total = sum(left for left, _ in packs)
        user.update({"topupCredits": dict(totalRemaining=total, totalAvailable=total, totalReserved=0)})
    user.update({"credits.balance": plan})
    path, body = _quote(client, _create(client, b"%PDF-example"))
    assert client.post(path + "/repair", json=body).status_code == 200
    done = _wait(client, path)
    assert done["status"] == "done", done["error"]
    return path, done, body["credits"]


def _pack(store, user, index, left, days, status="active"):
    store.db.collection("topup_packs").document(f"{user.id}-{index}").set(dict(
        userId=user.id, packId=f"{user.id}-{index}", creditsGranted=30, creditsRemaining=left, creditsReserved=0,
        status=status, expiresAt=now() + timedelta(days=days),
    ))


def _packs(store, user):
    found = store.db.collection("topup_packs").where(filter=FieldFilter("userId", "==", user.id)).stream()
    return {doc.id[-1]: (doc.get("creditsRemaining"), doc.get("status")) for doc in found}


def _rate(client, path, rating=92, **more):
    return client.post(path + "/feedback", json=dict(rating=rating, **more))


def _saved(store, done):
    return store.db.collection("pdfImportFeedback").document(done["id"]).get().to_dict()


def _ledger(store, done):
    return store.db.collection("credit_ledger").document(f"feedback_credit_pdf-import-{done['id']}").get().to_dict()


# ---- the offer -----------------------------------------------------------------------------


@pytest.mark.parametrize("charged, percent, amount", [
    (21, 25, 6), (24, 25, 6), (26, 25, 7), (30, 25, 8), (26, 10, 3), (26, 100, 26), (26, 0, 0),
])
def test_the_offer_rounds_up(monkeypatch, charged, percent, amount):
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", str(percent))
    offer = feedback.offer(charged)
    assert (offer["credits"], offer["percent"], bool(offer["until"])) == (amount, percent, amount > 0)


@pytest.mark.parametrize("percent", ["", "abc", "101", "-1", "2.5"])
def test_no_form_without_a_usable_setting(monkeypatch, percent):
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", percent)
    assert feedback.offer(26) is None


def test_the_claim_ends_at_the_first_of_the_two_dates(monkeypatch):
    month = (now() + feedback.CLAIM_LIFE).isoformat()[:10]
    assert feedback.offer(26)["until"][:10] == month
    for days, credits_, until in [(3, 7, 3), (90, 7, 30), (-1, 0, None)]:
        end = now() + timedelta(days=days)
        monkeypatch.setenv("PDF_IMPORT_FEEDBACK_ENDS_AT", end.isoformat())
        offer = feedback.offer(26)
        expected = until and (now() + timedelta(days=until)).isoformat()[:10]
        assert (offer["credits"], offer["until"] and offer["until"][:10]) == (credits_, expected)
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_ENDS_AT", "next summer")
    assert feedback.offer(26) is None  # and the conversion still ends well


# ---- sending it ----------------------------------------------------------------------------


def test_a_rating_gives_the_credits_back_once(reading, monkeypatch, caplog):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading)
    amount = -(-price // 4)
    assert done["feedback"]["credits"] == amount and done["feedback"]["rating"] is None and done["feedback"]["until"]
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", "0")  # an offer already made is kept
    chat = store.session(store.get(done["id"], user.id)).get().to_dict()["history"]
    with caplog.at_level("DEBUG"):
        answer = _rate(client, path, comment="  <b>Two slurs</b>\r\nare\x0b missing 好 🎵 ", appVersion="2.3.0")
    assert answer.status_code == 200, answer.text
    assert answer.json()["feedback"] == dict(credits=amount, until=None, rating=92)
    assert client.get(path).json() == answer.json()
    assert user.get().get("credits.balance") == 500 - price + amount
    saved = _saved(store, done)
    text = "<b>Two slurs</b>\nare missing 好 🎵"
    assert saved.pop("createdAt")
    assert saved == dict(
        importId=done["id"], uid=user.id, sessionId=done["sessionId"], rating=92, comment=text, commentLength=len(text),
        creditsCharged=price, creditsClaimed=amount, bars=2, circledBars=saved["circledBars"], doubts=0,
        model=saved["model"], prompt=saved["prompt"], copyistRev="example", appVersion="2.3.0",
    ) and saved["circledBars"] > 0
    line = _ledger(store, done)
    assert line.pop("createdAt")
    assert line == dict(
        userId=user.id, sessionId=done["sessionId"], type="feedback_credit", jobId=f"pdf-import-{done['id']}-1",
        amount=amount, planCredits=amount, packCredits=0, packs=[], balanceAfter=500 - price + amount,
        topupRemainingAfter=0,
    )
    # The text is in no log line, no answer and no chat.
    assert "slurs" not in caplog.text + answer.text + str(chat)
    assert store.session(store.get(done["id"], user.id)).get().to_dict()["history"] == chat
    # Sent again: the first one counts.
    again = _rate(client, path, 3, comment="changed my mind")
    assert again.status_code == 200 and again.json() == answer.json()
    assert user.get().get("credits.balance") == 500 - price + amount and _saved(store, done)["rating"] == 92


def test_two_tabs_at_once_give_the_credits_once(reading):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading)
    record = store.get(done["id"], user.id)
    with ThreadPoolExecutor(4) as pool:
        ends = list(pool.map(lambda n: feedback.submit(store, record, dict(rating=n)), (10, 20, 30, 40)))
    rating = _saved(store, done)["rating"]
    assert {end["feedbackGiven"]["rating"] for end in ends} == {rating}
    assert user.get().get("credits.balance") == 500 - price + -(-price // 4)


def test_a_failed_write_changes_nothing_and_can_be_sent_again(reading, monkeypatch):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading)
    give = credits.give_back_credits_in_transaction

    def crash(*args, **kwargs):  # the balance is already in the transaction
        give(*args, **kwargs)
        raise ServiceUnavailable("the database is away")

    monkeypatch.setattr(credits, "give_back_credits_in_transaction", crash)
    answer = _rate(client, path)
    assert answer.status_code == 503 and answer.json() == {"code": "feedback_unavailable"}
    assert user.get().get("credits.balance") == 500 - price and not _saved(store, done) and not _ledger(store, done)
    monkeypatch.setattr(credits, "give_back_credits_in_transaction", give)
    assert _rate(client, path).status_code == 200
    assert user.get().get("credits.balance") == 500 - price + -(-price // 4)


@pytest.mark.parametrize("percent", ["0", "25"])
def test_without_credits_the_rating_is_still_kept(reading, monkeypatch, percent):  # noqa: F811
    """The setting is 0, or the deadline has passed."""
    client, store, user = reading
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", percent)
    path, done, price = _convert(reading)
    if percent == "25":
        store.ref(done["id"]).update({"feedbackOffer.until": (now() - timedelta(seconds=1)).isoformat()})
    assert client.get(path).json()["feedback"] == dict(credits=0, until=None, rating=None)
    assert _rate(client, path, 0).json()["feedback"] == dict(credits=0, until=None, rating=0)
    assert user.get().get("credits.balance") == 500 - price
    assert _saved(store, done)["creditsClaimed"] == 0 and not _ledger(store, done)


def test_who_cannot_rate(reading, monkeypatch):  # noqa: F811
    client, store, user = reading
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", "")
    path, done, _ = _convert(reading)
    assert done["feedback"] is None
    assert _rate(client, path).json() == {"code": "feedback_closed"}  # converted without an offer
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_PERCENT", "25")
    choosing = _create(client, b"%PDF-example")
    assert choosing["feedback"] is None
    answer = _rate(client, f"/pdf-imports/{choosing['id']}")
    assert answer.status_code == 409 and answer.json() == {"code": "feedback_closed"}
    store.ref(done["id"]).update({"uid": "somebody else"})
    assert _rate(client, path).status_code == 404


@pytest.mark.parametrize("body", [
    {}, {"rating": None}, {"rating": -1}, {"rating": 101}, {"rating": 50.5}, {"rating": "92"}, {"rating": True},
    {"rating": 50, "comment": "a" * 1001}, {"rating": 50, "comment": ["a"]}, {"rating": 50, "comment": None},
])
def test_input_that_is_refused(body):
    with pytest.raises(ImportErrorCode, match="feedback_invalid") as exc:
        feedback.checked(body)
    assert exc.value.status == 400


def test_input_that_is_accepted():
    assert feedback.checked({"rating": 0}) == (0, "")
    assert feedback.checked({"rating": 100, "comment": "🎵" * 1000 + "\n \x00"}) == (100, "🎵" * 1000)
    assert feedback.checked({"rating": 1, "comment": "a\ud800b"}) == (1, "ab")  # half an emoji can't be stored


# ---- where the credits go ------------------------------------------------------------------


@pytest.mark.parametrize("plan, packs, back_to_plan, back_to_packs", [
    (0, [(30, 90)], 0, {"0": 6}),
    (20, [(30, 90)], 3, {"0": 3}),
    (0, [(4, 10), (30, 90)], 0, {"1": 6}),  # the pack that ends last gave the last credits
    (0, [(20, 10), (30, 90)], 0, {"1": 3, "0": 3}),
], ids=["pack", "plan and pack", "two packs", "over two packs"])
def test_the_last_credits_spent_come_back_first(reading, plan, packs, back_to_plan, back_to_packs):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading, plan, packs)
    assert price == 23
    before, balance = _packs(store, user), user.get().get("credits.balance")
    assert _rate(client, path).status_code == 200
    after = _packs(store, user)
    assert {key: after[key][0] - before[key][0] for key in after if after[key] != before[key]} == back_to_packs
    held = user.get().to_dict()
    assert held["credits"]["balance"] - balance == back_to_plan
    assert held["topupCredits"]["totalRemaining"] == sum(left for left, _ in after.values())
    line = _ledger(store, done)
    assert (line["planCredits"], line["packCredits"]) == (back_to_plan, sum(back_to_packs.values()))


@pytest.mark.parametrize("case, back_to", [
    ("4 others", "pack"), ("5 others", "plan"), ("a checkout in progress", "plan"), ("a checkout that ended", "pack"),
    ("expired", "plan"),
])
def test_a_used_up_or_expired_pack(reading, case, back_to):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading, 0, [(23, 90)])
    assert _packs(store, user) == {"0": (0, "exhausted")}
    others = {"4 others": 4, "5 others": 5}.get(case, 0)
    for index in range(1, others + 1):
        _pack(store, user, index, 30, 60)
    if "checkout" in case:
        minutes = 10 if "progress" in case else -10
        store.db.collection("topup_checkout_holds").document(f"hold-{user.id}").set(dict(
            userId=user.id, status="pending", remainingSlots=5, expiresAt=now() + timedelta(minutes=minutes)))
    if case == "expired":
        _pack(store, user, 0, 0, -1, "exhausted")
    assert _rate(client, path).status_code == 200
    held = user.get().to_dict()
    to_pack = back_to == "pack"
    assert _packs(store, user)["0"] == ((6, "active") if to_pack else (0, "exhausted"))
    assert held["credits"]["balance"] == (0 if to_pack else 6)
    assert held["topupCredits"]["activePackCount"] == others + to_pack


def test_a_debt_is_paid_first(reading):  # noqa: F811
    client, store, user = reading
    path, _, _ = _convert(reading)
    user.update({"credits.balance": -2, "credits.overdrafted": True})
    assert _rate(client, path).status_code == 200
    held = user.get().to_dict()["credits"]
    assert (held["balance"], held["overdrafted"]) == (4, False)
