"""The rating of a converted score and the credits it gives back. Fake conversions on the emulator only."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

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


def _pack(store, user, index, left, days, status="active", reserved=0, start=None):
    store.db.collection("topup_packs").document(f"{user.id}-{index}").set(dict(
        userId=user.id, packId=f"{user.id}-{index}", creditsGranted=30, creditsRemaining=left, creditsReserved=reserved,
        status=status, expiresAt=(start or now()) + timedelta(days=days),
    ))


def _can_start(user, amount):
    """Whether the user can start a job of this price now."""
    return credits.reserve_credits(user.id, uuid4().hex, amount).status == "reserved"


def _packs(store, user):
    found = store.db.collection("topup_packs").where(filter=FieldFilter("userId", "==", user.id)).stream()
    return {doc.id[-1]: (doc.get("creditsRemaining"), doc.get("status")) for doc in found}


def _rate(client, path, rating=92, claim=True, **more):
    return client.post(path + "/feedback", json=dict(rating=rating, claim=claim, **more))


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


def _form(offer):
    return feedback.view(dict(status="done", feedbackOffer=offer))


def _campaign_ends(monkeypatch, **later):
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_ENDS_AT", (now() + timedelta(**later)).isoformat())


def test_the_claim_ends_at_the_first_of_the_two_dates(monkeypatch):
    """The campaign's end is read each time, so it counts for an offer already made too."""
    made = feedback.offer(26)
    for days, credits_, until in [(3, 7, 3), (90, 7, 30), (-1, 0, None), (10, 7, 10)]:
        _campaign_ends(monkeypatch, days=days)
        expected = until and (now() + timedelta(days=until)).isoformat()[:10]
        for form in (_form(made), _form(feedback.offer(26))):
            assert (form["credits"], form["until"] and form["until"][:10]) == (credits_, expected)
    monkeypatch.delenv("PDF_IMPORT_FEEDBACK_ENDS_AT")
    assert _form(made)["until"][:10] == (now() + feedback.CLAIM_LIFE).isoformat()[:10]


def test_a_campaign_end_that_cannot_be_read_gives_no_credits(monkeypatch):
    monkeypatch.setenv("PDF_IMPORT_FEEDBACK_ENDS_AT", "next summer")
    assert _form(feedback.offer(26)) == dict(credits=0, until=None, rating=None)  # the conversion still ends well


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
    assert _rate(client, path, 0, claim=False).json()["feedback"] == dict(credits=0, until=None, rating=0)
    assert user.get().get("credits.balance") == 500 - price
    assert _saved(store, done)["creditsClaimed"] == 0 and not _ledger(store, done)


def test_a_claim_that_arrives_too_late_asks_first(reading):  # noqa: F811
    """The button promised credits: without them, the user decides again."""
    client, store, user = reading
    path, done, price = _convert(reading)
    balance = 500 - price

    def deadline(seconds):
        store.ref(done["id"]).update({"feedbackOffer.until": (now() + timedelta(seconds=seconds)).isoformat()})

    deadline(-1)
    late = _rate(client, path, 70, comment="Two slurs")
    assert (late.status_code, late.json()) == (409, {"code": "feedback_offer_expired"})
    assert not _saved(store, done) and not _ledger(store, done)
    assert user.get().get("credits.balance") == balance
    assert client.get(path).json()["feedback"] == dict(credits=0, until=None, rating=None)
    sent = _rate(client, path, 70, claim=False, comment="Two slurs")
    assert sent.json()["feedback"] == dict(credits=0, until=None, rating=70)
    assert _saved(store, done)["comment"] == "Two slurs" and user.get().get("credits.balance") == balance


def test_when_the_campaign_ends_no_conversion_gives_credits_any_more(reading, monkeypatch):  # noqa: F811
    """One converted before the end, and one after it."""
    client, store, user = reading
    _campaign_ends(monkeypatch, hours=1)
    before, done_before, price = _convert(reading)
    assert done_before["feedback"]["credits"] == -(-price // 4)
    _campaign_ends(monkeypatch, seconds=-1)
    assert client.get(before).json()["feedback"] == dict(credits=0, until=None, rating=None)
    late = _rate(client, before, 70)  # the form was still open, with the credits on its button
    assert (late.status_code, late.json()) == (409, {"code": "feedback_offer_expired"})
    assert not _saved(store, done_before)
    after, done_after, _ = _convert(reading)
    assert done_after["feedback"] == dict(credits=0, until=None, rating=None)
    for path, done in ((before, done_before), (after, done_after)):
        assert _rate(client, path, 70, claim=False).json()["feedback"] == dict(credits=0, until=None, rating=70)
        assert _saved(store, done)["creditsClaimed"] == 0 and not _ledger(store, done)
    assert user.get().get("credits.balance") == 500 - price


def test_credits_claimed_before_the_campaign_ends_are_kept(reading, monkeypatch):  # noqa: F811
    client, _, user = reading
    path, _, price = _convert(reading)
    first = _rate(client, path)
    _campaign_ends(monkeypatch, seconds=-1)
    assert client.get(path).json() == first.json() == _rate(client, path).json()
    assert first.json()["feedback"]["credits"] == -(-price // 4)
    assert user.get().get("credits.balance") == 500 - price + -(-price // 4)


def test_a_claim_in_time_is_answered_the_same_after_the_deadline(reading):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading)
    store.ref(done["id"]).update({"feedbackOffer.until": (now() + timedelta(minutes=1)).isoformat()})
    first = _rate(client, path)
    assert first.json()["feedback"]["credits"] == -(-price // 4)
    store.ref(done["id"]).update({"feedbackOffer.until": (now() - timedelta(seconds=1)).isoformat()})
    again = _rate(client, path)  # its answer was lost, so the browser sends it again
    assert again.status_code == 200 and again.json() == first.json()
    assert user.get().get("credits.balance") == 500 - price + -(-price // 4)


@pytest.mark.parametrize("version, stored", [
    ('"2.3\\ud800.0"', "2.3.0"), ('"\\ud800"', None), ('"2.3.0\\u0000"', "2.3.0"), ('"' + "9" * 50 + '"', "9" * 40),
    ("7", None), ("null", None),
])
def test_a_bad_app_version_does_not_lose_the_rating(reading, version, stored):  # noqa: F811
    client, store, user = reading
    path, done, price = _convert(reading)
    for _ in range(2):
        answer = client.post(path + "/feedback", content='{"rating": 92, "claim": true, "appVersion": %s}' % version)
        assert answer.status_code == 200, answer.text
    assert _saved(store, done)["appVersion"] == stored
    assert user.get().get("credits.balance") == 500 - price + -(-price // 4)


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
    {"rating": 50, "claim": "true"}, {"rating": 50, "claim": None},
])
def test_input_that_is_refused(body):
    with pytest.raises(ImportErrorCode, match="feedback_invalid") as exc:
        feedback.checked(body)
    assert exc.value.status == 400


def test_input_that_is_accepted():
    assert feedback.checked({"rating": 0}) == (0, "", False)
    assert feedback.checked({"rating": 100, "claim": True, "comment": "🎵" * 1000 + "\n \x00"}) == (
        100, "🎵" * 1000, True)
    assert feedback.checked({"rating": 1, "comment": "a\ud800b"}) == (1, "ab", False)  # half an emoji can't be stored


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


@pytest.mark.parametrize("cost, debt, plan, pack, can_start", [(9, 2, 0, 4, True), (17, 10, -4, 0, False)])
def test_a_debt_is_paid_before_the_packs(reading, cost, debt, plan, pack, can_start):  # noqa: F811
    """A later job cost more than it held: a claim of 6 must leave credits the user can spend."""
    client, store, user = reading
    path, done, _ = _convert(reading, 0, [(30, 90)])
    assert credits.reserve_credits(user.id, "later-" + done["id"], 7).status == "reserved"
    credits._settle_reservation_credits(user.id, "later-" + done["id"], cost)
    assert user.get().to_dict()["credits"]["balance"] == -debt
    assert _rate(client, path).status_code == 200
    held, line = user.get().to_dict(), _ledger(store, done)
    assert (held["credits"]["balance"], held["credits"]["overdrafted"]) == (plan, plan < 0)
    assert _packs(store, user)["0"] == (pack, "active" if pack else "exhausted")
    assert held["topupCredits"]["totalAvailable"] == pack
    assert (line["planCredits"], line["packCredits"], line["balanceAfter"]) == (6 - pack, pack, plan)
    assert _can_start(user, 1) == can_start


def test_what_is_left_in_an_expired_pack_is_not_counted(reading):  # noqa: F811
    client, store, user = reading
    path, done, _ = _convert(reading, 0, [(30, 90)])
    _pack(store, user, 0, 7, -1)  # past its date, but nothing has marked it yet
    assert _rate(client, path).status_code == 200
    held, line = user.get().to_dict(), _ledger(store, done)
    assert held["credits"]["balance"] == 6 and _packs(store, user) == {"0": (0, "expired")}
    assert (held["topupCredits"]["totalAvailable"], held["topupCredits"]["totalRemaining"]) == (0, 0)
    assert held["topupCredits"]["activePackCount"] == 0
    assert (line["planCredits"], line["packCredits"], line["topupRemainingAfter"]) == (6, 0, 0)
    assert not _can_start(user, 7) and _can_start(user, 6)


@pytest.mark.parametrize("checkout", [False, True], ids=["a free place", "a checkout holds it"])
def test_an_expired_pack_takes_no_place_but_keeps_what_a_job_holds(reading, checkout):  # noqa: F811
    client, store, user = reading
    path, done, _ = _convert(reading, 0, [(23, 90)])
    for index in range(1, 5):
        _pack(store, user, index, 30, 60)
    _pack(store, user, 5, 10, -1, reserved=4)  # the fifth is past its date, with a job running on 4 of its credits
    if checkout:
        store.db.collection("topup_checkout_holds").document(f"hold-{user.id}").set(dict(
            userId=user.id, status="pending", remainingSlots=1, expiresAt=now() + timedelta(minutes=10)))
    assert _rate(client, path).status_code == 200
    held, packs = user.get().to_dict(), _packs(store, user)
    back = 0 if checkout else 6
    assert packs["0"] == ((6, "active") if back else (0, "exhausted")) and packs["5"] == (10, "active")
    assert store.db.collection("topup_packs").document(f"{user.id}-5").get().get("creditsReserved") == 4
    assert held["credits"]["balance"] == 6 - back
    totals = held["topupCredits"]
    assert (totals["totalAvailable"], totals["totalReserved"]) == (120 + back, 4)
    assert totals["activePackCount"] == (4 if checkout else 5)


def test_packs_bought_together_are_refilled_in_reverse_order(reading):  # noqa: F811
    client, store, user = reading
    bought = now()
    for index, left in enumerate((10, 30)):
        _pack(store, user, index, left, 90, start=bought)
    user.update({"topupCredits": dict(totalRemaining=40, totalAvailable=40, totalReserved=0)})
    path, done, _ = _convert(reading, 0)
    assert _packs(store, user) == {"0": (0, "exhausted"), "1": (17, "active")}
    assert _rate(client, path).status_code == 200
    assert _packs(store, user) == {"0": (0, "exhausted"), "1": (23, "active")}
    assert user.get().get("topupCredits.activePackCount") == 1
    assert _ledger(store, done)["packs"] == [{"packId": f"{user.id}-1", "credits": 6}]
