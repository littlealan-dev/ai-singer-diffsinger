"""One rule decides who can start a Sing All or a PDF import, and what their button says.

unlocked = an active paid plan, or Credit Pack credits free to use. No repair agent and no singing here.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.backend import main
from src.backend.credits import start_block
from tests.test_pdf_import import _create, _wait, reading, service  # noqa: F401 (fixtures)
from tests.test_sing_all_backend import _start_route
from tests.test_sing_all_quote import _route, _row
from tests.test_sing_all_retry import _ended, _retry_route

FREE = {"activePlanKey": "free", "billingInterval": "none"}
SOLO = {"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "active"}
UPGRADE, TOP_UP, GO = "free_plan", "not_enough_credits", None


def _account(billing, monthly, packs=0, *, held=0, held_packs=0):
    """`held` and `held_packs` are what a running job has set aside."""
    return {
        "billing": billing,
        "credits": {"balance": monthly, "reserved": held, "overdrafted": False},
        "topupCredits": {"totalRemaining": packs, "totalReserved": held_packs, "totalAvailable": packs - held_packs},
    }


# What each account sees when the price is `cost`: the user's own list of cases, then the edges.
def _cases(cost):
    return {
        "free, never bought a pack": (_account(FREE, cost - 1), UPGRADE),
        "free, never bought a pack, enough monthly credits": (_account(FREE, cost), UPGRADE),
        "free, no credits at all": (_account(FREE, 0), UPGRADE),
        "no billing state yet": ({"credits": {"balance": cost}}, UPGRADE),
        "free, pack credits pay for all of it": (_account(FREE, 0, cost), GO),
        "free, monthly and pack credits together are enough": (_account(FREE, cost - 1, 1), GO),
        "free, pack credits left but one credit short": (_account(FREE, 0, cost - 1), TOP_UP),
        "free, pack used up": (_account(FREE, cost), UPGRADE),
        "free, a running job holds every pack credit": (_account(FREE, 0, cost, held_packs=cost), UPGRADE),
        "free, a running job holds some pack credits": (_account(FREE, 0, cost, held_packs=1), TOP_UP),
        "paid, enough monthly credits": (_account(SOLO, cost), GO),
        "paid, no monthly credits, enough pack credits": (_account(SOLO, 0, cost), GO),
        "paid, one credit short": (_account(SOLO, cost - 1), TOP_UP),
        "paid, no credits at all": (_account(SOLO, 0), TOP_UP),
        "paid, a running job holds the credits": (_account(SOLO, cost, held=1), TOP_UP),
        "paid, last payment failed": (_account({**SOLO, "stripeSubscriptionStatus": "past_due"}, cost), GO),
        "plan ended, pack credits left": (_account(FREE, 0, cost), GO),
        "plan ended, only monthly credits left": (_account(FREE, 4 * cost), UPGRADE),
        "subscription canceled": (_account({**SOLO, "stripeSubscriptionStatus": "canceled"}, cost), UPGRADE),
        "first payment never went through": (_account({**SOLO, "stripeSubscriptionStatus": "incomplete"}, cost), UPGRADE),
    }


NAMES = list(_cases(2))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("cost", [2, 27])
def test_the_rule(name, cost):
    user, block = _cases(cost)[name]
    assert start_block(user, cost) == block


@pytest.mark.parametrize("name", NAMES)
def test_sing_all_quote(monkeypatch, name):
    user, block = _cases(2)[name]
    endpoint, request, _ = _route(monkeypatch, user=user, rows=[_row()])
    quote = asyncio.run(endpoint(main.SingAllQuoteRequest(songId="song-a", choices={}), request))
    assert (quote["total"], quote["blocked"]) == (2, block)


@pytest.mark.parametrize("name", NAMES)
def test_sing_all_start(monkeypatch, name):
    """The server decides on its own, whatever button the page showed. Reserving checks the balance."""
    user, block = _cases(2)[name]
    endpoint, request, events = _start_route(
        monkeypatch, billing=user.get("billing"), account=user,
        reserve_status="insufficient_balance" if block == TOP_UP else "reserved")
    start = endpoint(main.SingAllJobRequest(quoteId="quote-a"), request)
    if block is GO:
        assert asyncio.run(start)["status"] == "running"
        return
    with pytest.raises(main.HTTPException) as refused:
        asyncio.run(start)
    assert (refused.value.status_code, refused.value.detail) == (409, {"code": block})
    assert [event[0] for event in events] == ([] if block == UPGRADE else ["reserve"])


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("enough", [True, False])
def test_retry_of_a_started_sing_all_needs_only_credits(monkeypatch, name, enough):
    user, block = _cases(3)[name]
    _get, post, request, calls = _retry_route(
        monkeypatch, _ended(), account=user,
        reserve=None if enough else SimpleNamespace(status="insufficient_balance", reason=None))
    retry = post("old", main.SingAllRetryRequest(total=3), request)
    if enough:
        assert asyncio.run(retry)["retryOf"] == "old"
        assert calls[0][0] == "reserve"
        return
    with pytest.raises(main.HTTPException) as refused:
        asyncio.run(retry)
    assert refused.value.detail == {"code": UPGRADE if block == UPGRADE else TOP_UP}


@pytest.mark.parametrize("name", NAMES)
def test_pdf_import(reading, name):  # noqa: F811
    """The quote says which button to show, and the server refuses the same accounts."""
    client, _store, owner = reading
    record = _create(client, b"%PDF-example")
    path = f"/pdf-imports/{record['id']}"
    cost = client.post(path + "/quote", json={"barRanges": [[1, 2]]}).json()["credits"]
    user, block = _cases(cost)[name]
    owner.set(user)
    packs = user.get("topupCredits") or {}
    if packs.get("totalRemaining"):
        _pack(owner, packs["totalRemaining"], packs["totalReserved"])
    before = owner.get().to_dict()

    quote = client.post(path + "/quote", json={"barRanges": [[1, 2]]}).json()
    assert (quote["credits"], quote["blocked"]) == (cost, block)
    started = client.post(path + "/repair", json={"quoteId": quote["quoteId"], "credits": cost, "title": "Example"})
    if block is GO:
        assert started.json()["status"] == "repairing", started.text
        assert _wait(client, path)["result"]["charged"] == cost  # the built-in fake repair
        return
    code = "free_plan" if block == UPGRADE else "insufficient_credits"
    assert (started.status_code, started.json()) == (402, {"code": code})
    assert owner.get().to_dict() == before
    assert client.get(path).json()["status"] == "choosing"


def _pack(owner, credits, held=0, *, days=30, name="pack"):
    expires_at = datetime.now(timezone.utc) + timedelta(days=days)
    owner._client.collection("topup_packs").document(f"{owner.id}-{name}").set({
        "userId": owner.id, "packId": f"{owner.id}-{name}", "status": "active",
        "creditsRemaining": credits, "creditsReserved": held, "expiresAt": expires_at,
    })
    return expires_at


@pytest.mark.parametrize("other_pack, block", [(0, UPGRADE), (5, TOP_UP), (30, GO)])
def test_an_expired_pack_does_not_count(reading, other_pack, block):  # noqa: F811
    """The user's record still counts a pack for a while after its 180 days. The quote takes it out first."""
    client, _store, owner = reading
    record = _create(client, b"%PDF-example")
    expired = _pack(owner, 40, days=-1, name="old")
    if other_pack:
        _pack(owner, other_pack, name="new")
    user = _account(FREE, 8, 40 + other_pack)
    user["topupCredits"].update(earliestExpiresAt=expired, activePackCount=2 if other_pack else 1)
    owner.set(user)
    quote = client.post(f"/pdf-imports/{record['id']}/quote", json={"barRanges": [[1, 2]]}).json()
    assert (quote["balance"], quote["blocked"]) == (8 + other_pack, block)
    after = owner.get().to_dict()["topupCredits"]
    assert (after["totalAvailable"], after["activePackCount"]) == (other_pack, 1 if other_pack else 0)
    old = owner._client.collection("topup_packs").document(f"{owner.id}-old").get().to_dict()
    assert (old["status"], old["creditsRemaining"]) == ("expired", 0)
