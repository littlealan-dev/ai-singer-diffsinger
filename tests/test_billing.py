import dataclasses
from datetime import datetime, timedelta, timezone
import warnings

import pytest
import stripe
from google.cloud import firestore

import src.backend.billing_topup as billing_topup_module
from src.backend.billing_checkout import create_checkout_session, create_embedded_subscription_checkout_session
from src.backend.billing_checkout_sync import sync_checkout_session
from src.backend.billing_config import get_billing_config, get_stripe_client
from src.backend.billing_migration import ensure_billing_state_for_login
from src.backend.billing_plan_change import (
    cancel_scheduled_change,
    create_plan_change_session,
    scheduled_change_from_schedule,
)
import src.backend.billing_plans as billing_plans_module
from src.backend.billing_plans import annual_promo_coupon, get_plan, is_selectable_paid_plan
from src.backend.billing_types import BillingHttpError
from src.backend.billing_portal import create_portal_session
from src.backend.billing_refresh import apply_due_refresh, compute_next_monthly_refresh, run_credit_refresh
from src.backend.billing_store import (
    get_billing_state,
    has_active_paid_entitlement,
    revert_subscription_to_free,
)
from src.backend.billing_subscription_sync import sync_current_subscription
from src.backend.billing_topup import (
    topup_credits_per_pack,
    cancel_topup_checkout_session,
    create_embedded_topup_checkout_session,
    create_topup_checkout_session,
    sync_topup_checkout_session,
)
from src.backend.billing_webhooks import handle_event
from src.backend.credits import get_or_create_credits
from src.backend.firebase_app import get_firestore_client


@pytest.fixture(scope="module", autouse=True)
def firestore_emulator_env():
    """Point Firestore at the emulator only while this module's tests run.

    Set at import, these leaked into every test collected in the same run and
    switched other suites' Firestore-backed code onto the live emulator.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FIRESTORE_EMULATOR_HOST", "localhost:8080")
        patch.setenv("GCLOUD_PROJECT", "demo-project")
        yield


class _FakeSession:
    def __init__(
        self,
        session_id: str,
        url: str | None,
        client_secret: str = "cs_secret_test_123",
        status: str = "open",
    ):
        self.id = session_id
        self.url = url
        self.client_secret = client_secret
        self.status = status


class _FakeCustomer:
    def __init__(self, customer_id: str):
        self.id = customer_id


class _StripeObject:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeStripeClient:
    def __init__(self):
        self.created_customers = []
        self.created_checkout_sessions = []
        self.expired_checkout_sessions = []
        self.created_portal_sessions = []
        self.checkout_session_payload = None
        self.subscription_payload = None
        self.subscription_list_payload = []
        self.line_items_payload = {"data": []}
        self.schedule_payload = None
        self.released_schedules = []
        self.v1 = type("V1Api", (), {})()
        self.v1.customers = type("CustomersApi", (), {})()
        self.v1.checkout = type("CheckoutApi", (), {})()
        self.v1.checkout.sessions = type("CheckoutSessionsApi", (), {})()
        self.v1.billing_portal = type("PortalApi", (), {})()
        self.v1.billing_portal.sessions = type("PortalSessionsApi", (), {})()
        self.v1.subscriptions = type("SubscriptionsApi", (), {})()
        self.v1.subscription_schedules = type("SubscriptionSchedulesApi", (), {})()
        self.v1.subscription_schedules.retrieve = self._retrieve_schedule
        self.v1.subscription_schedules.release = self._release_schedule
        self.v1.customers.create = self._create_customer
        self.v1.checkout.sessions.create = self._create_checkout_session
        self.v1.checkout.sessions.retrieve = self._retrieve_checkout_session
        self.v1.checkout.sessions.list_line_items = self._list_line_items
        self.v1.checkout.sessions.expire = self._expire_checkout_session
        self.v1.billing_portal.sessions.create = self._create_portal_session
        self.v1.subscriptions.retrieve = self._retrieve_subscription
        self.v1.subscriptions.list = self._list_subscriptions
        self.prices = {}
        self.v1.prices = type("PricesApi", (), {})()
        self.v1.prices.retrieve = lambda price_id, params=None: self.prices[price_id]

    def _create_customer(self, *, params):
        self.created_customers.append(params)
        return _FakeCustomer("cus_test_123")

    def _create_checkout_session(self, *, params):
        self.created_checkout_sessions.append(params)
        return _FakeSession("cs_test_123", "https://checkout.stripe.test/session")

    def _create_portal_session(self, *, params):
        self.created_portal_sessions.append(params)
        return _FakeSession("bps_test_123", "https://billing.stripe.test/session")

    def _retrieve_checkout_session(self, session_id, *, params=None):
        assert session_id
        return self.checkout_session_payload

    def _expire_checkout_session(self, session_id):
        assert session_id
        self.expired_checkout_sessions.append(session_id)
        return _FakeSession(session_id, None, status="expired")

    def _list_line_items(self, session_id, *, params=None):
        assert session_id
        return self.line_items_payload

    def _retrieve_subscription(self, subscription_id, *, params=None):
        assert subscription_id
        return self.subscription_payload

    def _list_subscriptions(self, *, params=None):
        return {"data": self.subscription_list_payload}

    def _retrieve_schedule(self, schedule_id, *, params=None):
        assert schedule_id
        return self.schedule_payload

    def _release_schedule(self, schedule_id, *, params=None):
        self.released_schedules.append(schedule_id)
        return {"id": schedule_id, "status": "released"}

    def create(self, **kwargs):
        if "params" in kwargs and "line_items" in kwargs["params"]:
            self.created_checkout_sessions.append(kwargs["params"])
            return _FakeSession("cs_test_123", "https://checkout.stripe.test/session")
        if "params" in kwargs and "configuration" in kwargs["params"]:
            self.created_portal_sessions.append(kwargs["params"])
            return _FakeSession("bps_test_123", "https://billing.stripe.test/session")
        self.created_customers.append(kwargs.get("params", kwargs))
        return _FakeCustomer("cus_test_123")


@pytest.fixture(autouse=True)
def billing_env(monkeypatch, firestore_emulator):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_123")
    monkeypatch.setenv("STRIPE_PRODUCT_SOLO", "prod_solo")
    monkeypatch.setenv("STRIPE_PRODUCT_CHOIR", "prod_choir")
    monkeypatch.setenv("STRIPE_PRICE_SOLO_MONTHLY", "price_solo_monthly")
    monkeypatch.setenv("STRIPE_PRICE_SOLO_ANNUAL", "price_solo_annual")
    monkeypatch.setenv("STRIPE_PRICE_CHOIR_EARLY_MONTHLY", "price_choir_early_monthly")
    monkeypatch.setenv("STRIPE_PRICE_CHOIR_EARLY_ANNUAL", "price_choir_early_annual")
    monkeypatch.setenv("STRIPE_PRICE_CHOIR_MONTHLY", "price_choir_monthly")
    monkeypatch.setenv("STRIPE_PRICE_CHOIR_ANNUAL", "price_choir_annual")
    monkeypatch.setenv("STRIPE_PRODUCT_MAX", "prod_max")
    monkeypatch.setenv("STRIPE_PRICE_MAX_EARLY_MONTHLY", "price_max_early_monthly")
    monkeypatch.setenv("STRIPE_PRICE_MAX_EARLY_ANNUAL", "price_max_early_annual")
    monkeypatch.setenv("STRIPE_PRODUCT_TOPUP", "prod_topup")
    monkeypatch.setenv("STRIPE_PRICE_TOPUP_15", "price_topup_15")
    monkeypatch.setenv("STRIPE_TOPUP_SUCCESS_URL", "https://app.test/topup-success")
    monkeypatch.setenv("STRIPE_TOPUP_CANCEL_URL", "https://app.test/topup-cancel")
    monkeypatch.setenv("TOPUP_PACK_EXPIRY_DAYS", "180")
    monkeypatch.setenv("TOPUP_PACK_CREDIT_AMOUNT", "15")
    monkeypatch.setenv("TOPUP_MAX_ACTIVE_PACKS", "5")
    monkeypatch.setenv("TOPUP_CHECKOUT_HOLD_TTL_MINUTES", "30")
    monkeypatch.setenv("CHOIR_EARLY_SUPPORTER_ENABLED", "true")
    monkeypatch.setenv("MAX_EARLY_SUPPORTER_ENABLED", "true")
    monkeypatch.setenv("STRIPE_CHECKOUT_SUCCESS_URL", "https://app.test/success")
    monkeypatch.setenv("STRIPE_CHECKOUT_CANCEL_URL", "https://app.test/cancel")
    monkeypatch.setenv("STRIPE_PORTAL_RETURN_URL", "https://app.test/account")
    monkeypatch.setenv("STRIPE_PORTAL_CONFIGURATION_ID", "bpc_test_123")
    get_billing_config.cache_clear()
    get_stripe_client.cache_clear()

    db = get_firestore_client()
    for collection in [
        "users",
        "credit_ledger",
        "stripe_events",
        "credit_reservations",
        "topup_packs",
        "topup_checkout_holds",
    ]:
        for doc in db.collection(collection).list_documents():
            doc.delete()
    yield


def test_compute_next_monthly_refresh_preserves_anchor_time():
    anchor = datetime(2026, 1, 31, 9, 15, tzinfo=timezone.utc)
    after = datetime(2026, 2, 5, 1, 0, tzinfo=timezone.utc)
    result = compute_next_monthly_refresh(anchor, after)
    assert result == datetime(2026, 2, 28, 9, 15, tzinfo=timezone.utc)


def test_create_checkout_session_creates_customer_and_session():
    ensure_billing_state_for_login("user-1", "user1@example.com")
    fake_stripe = _FakeStripeClient()

    url = create_checkout_session(
        "user-1",
        "user1@example.com",
        "solo_monthly",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert url == "https://checkout.stripe.test/session"
    assert len(fake_stripe.created_customers) == 1
    assert len(fake_stripe.created_checkout_sessions) == 1
    billing = get_billing_state("user-1")
    assert billing["stripeCustomerId"] == "cus_test_123"
    assert billing["stripeCheckoutSessionId"] == "cs_test_123"


@pytest.mark.parametrize(
    "env,max_on_sale,pro_on_sale",
    [
        ({}, True, True),
        ({"MAX_EARLY_SUPPORTER_ENABLED": "false"}, False, True),
        ({"MAX_EARLY_SUPPORTER_ENABLED": ""}, False, True),
        ({"STRIPE_PRICE_MAX_EARLY_MONTHLY": "", "STRIPE_PRICE_MAX_EARLY_ANNUAL": ""}, False, True),
        ({"CHOIR_EARLY_SUPPORTER_ENABLED": "false"}, True, False),
    ],
)
def test_max_is_on_sale_only_with_its_own_switch_and_stripe_prices(monkeypatch, env, max_on_sale, pro_on_sale):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_billing_config.cache_clear()
    config = get_billing_config()

    assert [is_selectable_paid_plan(key, config) for key in ("max_early_monthly", "max_early_annual")] == [max_on_sale] * 2
    assert is_selectable_paid_plan("choir_early_monthly", config) is pro_on_sale
    assert is_selectable_paid_plan("solo_monthly", config) is True


@pytest.mark.parametrize("plan_key,price_id", [("max_early_monthly", "price_max_early_monthly"), ("max_early_annual", "price_max_early_annual")])
def test_max_checkout_uses_the_max_price_for_its_interval(plan_key, price_id):
    ensure_billing_state_for_login("user-max", "max@example.com")
    fake_stripe = _FakeStripeClient()

    create_checkout_session("user-max", "max@example.com", plan_key, config=get_billing_config(), stripe_client=fake_stripe)

    assert [item["price"] for item in fake_stripe.created_checkout_sessions[0]["line_items"]] == [price_id]


def test_max_checkout_is_refused_when_max_is_off_sale(monkeypatch):
    monkeypatch.setenv("MAX_EARLY_SUPPORTER_ENABLED", "false")
    get_billing_config.cache_clear()
    ensure_billing_state_for_login("user-max-off", "max@example.com")

    with pytest.raises(BillingHttpError) as error:
        create_checkout_session(
            "user-max-off", "max@example.com", "max_early_monthly",
            config=get_billing_config(), stripe_client=_FakeStripeClient(),
        )
    assert error.value.status_code == 400


def test_create_embedded_subscription_checkout_session_disables_redirects():
    ensure_billing_state_for_login("user-embedded-sub", "embedded-sub@example.com")
    fake_stripe = _FakeStripeClient()

    result = create_embedded_subscription_checkout_session(
        "user-embedded-sub",
        "embedded-sub@example.com",
        "solo_monthly",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["checkoutSessionId"] == "cs_test_123"
    assert result["clientSecret"] == "cs_secret_test_123"
    assert result["checkoutType"] == "subscription"
    params = fake_stripe.created_checkout_sessions[0]
    assert params["ui_mode"] == "embedded_page"
    assert params["redirect_on_completion"] == "never"
    assert "success_url" not in params
    assert "cancel_url" not in params
    assert "return_url" not in params
    assert params["metadata"]["checkoutUiMode"] == "embedded"


@pytest.mark.parametrize(
    ("billing", "expected"),
    [
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "active"}, True),
        # A subscriber whose latest payment failed keeps paid features while Stripe retries, and after.
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "past_due"}, True),
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "unpaid"}, True),
        # The first payment never succeeded: never paid.
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "incomplete"}, False),
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "trialing"}, False),
        ({"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "canceled"}, False),
        ({"activePlanKey": "solo_monthly", "billingInterval": "none", "stripeSubscriptionStatus": "active"}, False),
        ({"activePlanKey": "free", "billingInterval": "none", "stripeSubscriptionStatus": None}, False),
        (None, False),
    ],
)
def test_who_counts_as_an_active_paid_user(billing, expected):
    assert has_active_paid_entitlement(billing) is expected


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize(
    "billing",
    [
        None,
        {"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "canceled"},
        {"activePlanKey": "solo_monthly", "billingInterval": "month", "stripeSubscriptionStatus": "incomplete"},
    ],
)
def test_topup_checkout_is_open_without_a_paid_plan(billing, embedded):
    status = (billing or {}).get("stripeSubscriptionStatus", "none")
    uid = f"user-topup-not-paid-{embedded}-{status}"
    ensure_billing_state_for_login(uid, "not-paid@example.com")
    if billing:
        get_firestore_client().collection("users").document(uid).set({"billing": billing}, merge=True)
    fake_stripe = _FakeStripeClient()
    create = create_embedded_topup_checkout_session if embedded else create_topup_checkout_session

    result = create(uid, "not-paid@example.com", config=get_billing_config(), stripe_client=fake_stripe)

    assert result["maxQuantity"] == 5
    assert fake_stripe.created_checkout_sessions[0]["metadata"]["purchaseType"] == "topup"


@pytest.mark.parametrize(("active", "left"), [(3, 2), (4, 1), (5, 0)])
def test_an_account_can_have_five_active_packs(active, left):
    uid = f"user-topup-five-{active}"
    ensure_billing_state_for_login(uid, "five@example.com")
    db = get_firestore_client()
    for index in range(active):
        db.collection("topup_packs").document(f"{uid}-{index}").set({
            "userId": uid, "packId": f"{uid}-{index}", "status": "active", "creditsRemaining": 30,
            "creditsReserved": 0, "expiresAt": datetime.now(timezone.utc) + timedelta(days=90),
        })
    fake_stripe = _FakeStripeClient()

    if left:
        result = create_topup_checkout_session(
            uid, "five@example.com", config=get_billing_config(), stripe_client=fake_stripe)
        assert result["maxQuantity"] == left
    else:
        with pytest.raises(BillingHttpError, match="Maximum 5 active credit packs reached") as exc:
            create_topup_checkout_session(
                uid, "five@example.com", config=get_billing_config(), stripe_client=fake_stripe)
        assert exc.value.status_code == 409
        assert fake_stripe.created_checkout_sessions == []


def test_create_topup_checkout_session_sets_adjustable_quantity_limit():
    uid = "user-topup-checkout"
    ensure_billing_state_for_login(uid, "topup@example.com")
    fake_stripe = _FakeStripeClient()

    result = create_topup_checkout_session(
        uid,
        "topup@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["url"] == "https://checkout.stripe.test/session"
    assert result["maxQuantity"] == 5
    params = fake_stripe.created_checkout_sessions[0]
    assert params["mode"] == "payment"
    assert "expires_at" in params
    line_item = params["line_items"][0]
    assert line_item["price"] == "price_topup_15"
    assert line_item["adjustable_quantity"]["maximum"] == 5
    assert params["metadata"]["purchaseType"] == "topup"
    hold = (
        get_firestore_client()
        .collection("topup_checkout_holds")
        .document(params["metadata"]["checkoutHoldId"])
        .get()
        .to_dict()
        or {}
    )
    assert params["expires_at"] == int(hold["expiresAt"].timestamp())


def test_create_embedded_topup_checkout_session_uses_fixed_quantity_for_one_slot(monkeypatch):
    uid = "user-embedded-topup-one-slot"
    ensure_billing_state_for_login(uid, "embedded-one-slot@example.com")
    fake_stripe = _FakeStripeClient()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
    monkeypatch.setattr(
        billing_topup_module,
        "_create_checkout_hold",
        lambda db, user_id, config: ("topup_hold_one_slot", 1, expires_at),
    )

    result = create_embedded_topup_checkout_session(
        uid,
        "embedded-one-slot@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["maxQuantity"] == 1
    params = fake_stripe.created_checkout_sessions[0]
    assert params["line_items"] == [{"price": "price_topup_15", "quantity": 1}]
    assert params["metadata"]["maxQuantity"] == "1"


def test_create_embedded_topup_checkout_session_disables_redirects():
    uid = "user-embedded-topup"
    ensure_billing_state_for_login(uid, "embedded-topup@example.com")
    fake_stripe = _FakeStripeClient()

    result = create_embedded_topup_checkout_session(
        uid,
        "embedded-topup@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["checkoutSessionId"] == "cs_test_123"
    assert result["clientSecret"] == "cs_secret_test_123"
    assert result["checkoutType"] == "topup"
    assert result["maxQuantity"] == 5
    params = fake_stripe.created_checkout_sessions[0]
    assert params["ui_mode"] == "embedded_page"
    assert params["redirect_on_completion"] == "never"
    assert "expires_at" in params
    assert "success_url" not in params
    assert "cancel_url" not in params
    assert "return_url" not in params
    assert params["metadata"]["purchaseType"] == "topup"
    assert params["metadata"]["checkoutUiMode"] == "embedded"
    hold = (
        get_firestore_client()
        .collection("topup_checkout_holds")
        .document(params["metadata"]["checkoutHoldId"])
        .get()
        .to_dict()
        or {}
    )
    assert params["expires_at"] == int(hold["expiresAt"].timestamp())


def test_topup_checkout_completed_grants_quantity_and_ledger():
    uid = "user-topup-webhook"
    get_or_create_credits(uid, "topup-webhook@example.com")
    fake_stripe = _FakeStripeClient()
    create_topup_checkout_session(
        uid,
        "topup-webhook@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    hold_id = fake_stripe.created_checkout_sessions[0]["metadata"]["checkoutHoldId"]
    fake_stripe.line_items_payload = {
        "data": [
            {
                "quantity": 2,
                "price": {"id": "price_topup_15"},
            }
        ]
    }

    handle_event(
        {
            "id": "evt_topup_checkout_completed",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_123",
                    "mode": "payment",
                    "status": "complete",
                    "payment_status": "paid",
                    "customer": "cus_test_123",
                    "client_reference_id": uid,
                    "payment_intent": "pi_topup_123",
                    "metadata": {
                        "firebaseUserId": uid,
                        "purchaseType": "topup",
                        "checkoutHoldId": hold_id,
                    },
                }
            },
        },
        stripe_client=fake_stripe,
    )

    db = get_firestore_client()
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["topupCredits"]["totalRemaining"] == 30
    assert user["topupCredits"]["activePackCount"] == 2
    packs = list(
        db.collection("topup_packs")
        .where(filter=firestore.FieldFilter("userId", "==", uid))
        .stream()
    )
    assert len(packs) == 2
    assert db.collection("credit_ledger").document("topup_grant_cs_test_123_1").get().exists
    assert db.collection("credit_ledger").document("topup_grant_cs_test_123_2").get().exists
    hold = db.collection("topup_checkout_holds").document(hold_id).get().to_dict() or {}
    assert hold["status"] == "completed"


def test_sync_topup_checkout_session_applies_completed_payment_idempotently():
    uid = "user-topup-sync"
    get_or_create_credits(uid, "topup-sync@example.com")
    fake_stripe = _FakeStripeClient()
    create_embedded_topup_checkout_session(
        uid,
        "topup-sync@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    hold_id = fake_stripe.created_checkout_sessions[0]["metadata"]["checkoutHoldId"]
    fake_stripe.checkout_session_payload = {
        "id": "cs_test_123",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "payment_intent": "pi_topup_sync",
        "line_items": {
            "data": [
                {
                    "quantity": 1,
                    "price": {"id": "price_topup_15"},
                }
            ]
        },
        "metadata": {
            "firebaseUserId": uid,
            "purchaseType": "topup",
            "checkoutHoldId": hold_id,
        },
    }

    result = sync_topup_checkout_session(
        uid,
        "cs_test_123",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    second_result = sync_topup_checkout_session(
        uid,
        "cs_test_123",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["synced"] is True
    assert second_result["synced"] is True
    db = get_firestore_client()
    packs = list(
        db.collection("topup_packs")
        .where(filter=firestore.FieldFilter("userId", "==", uid))
        .stream()
    )
    assert len(packs) == 1
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["topupCredits"]["totalAvailable"] == 15


def test_sync_topup_checkout_session_rejects_wrong_user():
    uid = "user-topup-sync-owner"
    other_uid = "user-topup-sync-other"
    get_or_create_credits(uid, "topup-sync-owner@example.com")
    get_or_create_credits(other_uid, "topup-sync-other@example.com")
    fake_stripe = _FakeStripeClient()
    create_embedded_topup_checkout_session(
        uid,
        "topup-sync-owner@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    hold_id = fake_stripe.created_checkout_sessions[0]["metadata"]["checkoutHoldId"]
    fake_stripe.checkout_session_payload = {
        "id": "cs_test_123",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "line_items": {"data": [{"quantity": 1, "price": {"id": "price_topup_15"}}]},
        "metadata": {
            "firebaseUserId": uid,
            "purchaseType": "topup",
            "checkoutHoldId": hold_id,
        },
    }

    with pytest.raises(Exception) as exc_info:
        sync_topup_checkout_session(
            other_uid,
            "cs_test_123",
            config=get_billing_config(),
            stripe_client=fake_stripe,
        )

    assert "does not belong" in str(exc_info.value)


def test_cancel_topup_checkout_session_releases_hold_and_expires_stripe_session():
    uid = "user-topup-cancel"
    get_or_create_credits(uid, "topup-cancel@example.com")
    fake_stripe = _FakeStripeClient()
    create_embedded_topup_checkout_session(
        uid,
        "topup-cancel@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    params = fake_stripe.created_checkout_sessions[0]
    hold_id = params["metadata"]["checkoutHoldId"]
    fake_stripe.checkout_session_payload = {
        "id": "cs_test_123",
        "mode": "payment",
        "status": "open",
        "payment_status": "unpaid",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "metadata": {
            "firebaseUserId": uid,
            "purchaseType": "topup",
            "checkoutHoldId": hold_id,
        },
    }

    result = cancel_topup_checkout_session(
        uid,
        "cs_test_123",
        stripe_client=fake_stripe,
    )
    second_checkout = create_embedded_topup_checkout_session(
        uid,
        "topup-cancel@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["cancelled"] is True
    assert result["stripeExpired"] is True
    assert fake_stripe.expired_checkout_sessions == ["cs_test_123"]
    db = get_firestore_client()
    hold = db.collection("topup_checkout_holds").document(hold_id).get().to_dict() or {}
    assert hold["status"] == "cancelled"
    assert hold["cancelReason"] == "client_abandoned_checkout"
    assert second_checkout["maxQuantity"] == 5


def test_cancel_topup_checkout_session_does_not_cancel_completed_payment():
    uid = "user-topup-cancel-complete"
    get_or_create_credits(uid, "topup-cancel-complete@example.com")
    fake_stripe = _FakeStripeClient()
    create_embedded_topup_checkout_session(
        uid,
        "topup-cancel-complete@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    params = fake_stripe.created_checkout_sessions[0]
    hold_id = params["metadata"]["checkoutHoldId"]
    fake_stripe.checkout_session_payload = {
        "id": "cs_test_123",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "metadata": {
            "firebaseUserId": uid,
            "purchaseType": "topup",
            "checkoutHoldId": hold_id,
        },
    }

    result = cancel_topup_checkout_session(
        uid,
        "cs_test_123",
        stripe_client=fake_stripe,
    )

    assert result["cancelled"] is False
    assert fake_stripe.expired_checkout_sessions == []
    hold = get_firestore_client().collection("topup_checkout_holds").document(hold_id).get().to_dict() or {}
    assert hold["status"] == "pending"


def test_expired_pending_topup_hold_is_marked_expired_and_does_not_block_checkout():
    uid = "user-topup-expired-hold"
    get_or_create_credits(uid, "topup-expired-hold@example.com")
    fake_stripe = _FakeStripeClient()
    create_embedded_topup_checkout_session(
        uid,
        "topup-expired-hold@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    hold_id = fake_stripe.created_checkout_sessions[0]["metadata"]["checkoutHoldId"]
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db = get_firestore_client()
    db.collection("topup_checkout_holds").document(hold_id).set(
        {
            "expiresAt": expired_at,
        },
        merge=True,
    )

    result = create_embedded_topup_checkout_session(
        uid,
        "topup-expired-hold@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["maxQuantity"] == 5
    old_hold = db.collection("topup_checkout_holds").document(hold_id).get().to_dict() or {}
    assert old_hold["status"] == "expired"
    assert old_hold["expiredAt"] >= expired_at


def test_topup_checkout_completed_fetches_sdk_line_item_objects(monkeypatch):
    import stripe

    uid = "user-topup-sdk-line-items"
    get_or_create_credits(uid, "topup-sdk-line-items@example.com")
    fake_stripe = _FakeStripeClient()
    create_topup_checkout_session(
        uid,
        "topup-sdk-line-items@example.com",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )
    hold_id = fake_stripe.created_checkout_sessions[0]["metadata"]["checkoutHoldId"]
    delattr(fake_stripe.v1.checkout.sessions, "list_line_items")

    def fake_list_line_items(session_id, **params):
        assert session_id == "cs_test_123"
        assert params["limit"] == 100
        return _StripeObject(
            data=[
                _StripeObject(
                    quantity=1,
                    price=_StripeObject(id="price_topup_15"),
                )
            ]
        )

    monkeypatch.setattr(stripe.checkout.Session, "list_line_items", fake_list_line_items)

    handle_event(
        {
            "id": "evt_topup_checkout_completed_sdk_line_items",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_123",
                    "mode": "payment",
                    "status": "complete",
                    "payment_status": "paid",
                    "customer": "cus_test_123",
                    "client_reference_id": uid,
                    "payment_intent": "pi_topup_123",
                    "metadata": {
                        "firebaseUserId": uid,
                        "purchaseType": "topup",
                        "checkoutHoldId": hold_id,
                    },
                }
            },
        },
        stripe_client=fake_stripe,
    )

    db = get_firestore_client()
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["topupCredits"]["totalRemaining"] == 15
    assert db.collection("credit_ledger").document("topup_grant_cs_test_123_1").get().exists


def test_prod_billing_config_reads_stripe_secrets_from_secret_manager(monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("PROJECT_ID", "demo-project")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_direct_should_not_be_used")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_direct_should_not_be_used")
    monkeypatch.setenv("STRIPE_SECRET_KEY_SECRET", "STRIPE_SECRET_KEY_LIVE")
    monkeypatch.setenv("STRIPE_SECRET_KEY_SECRET_VERSION", "3")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET_SECRET", "STRIPE_WEBHOOK_SECRET_LIVE")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET_SECRET_VERSION", "4")

    requested: list[tuple[str, str]] = []

    def fake_read_secret(settings, secret_name, version="latest"):
        requested.append((secret_name, version))
        return {
            ("STRIPE_SECRET_KEY_LIVE", "3"): "sk_live_from_secret_manager",
            ("STRIPE_WEBHOOK_SECRET_LIVE", "4"): "whsec_live_from_secret_manager",
        }[(secret_name, version)]

    monkeypatch.setattr("src.backend.billing_config.read_secret", fake_read_secret)
    get_billing_config.cache_clear()

    config = get_billing_config()

    assert config.stripe_secret_key == "sk_live_from_secret_manager"
    assert config.stripe_webhook_secret == "whsec_live_from_secret_manager"
    assert requested == [
        ("STRIPE_SECRET_KEY_LIVE", "3"),
        ("STRIPE_WEBHOOK_SECRET_LIVE", "4"),
    ]


def test_sync_checkout_session_updates_paid_state_and_grants_credits():
    uid = "user-checkout-sync"
    get_or_create_credits(uid, "sync@example.com")
    db = get_firestore_client()
    db.collection("users").document(uid).set(
        {"billing": {"stripeCustomerId": "cus_test_123", "stripeCheckoutSessionId": "cs_test_123"}},
        merge=True,
    )
    fake_stripe = _FakeStripeClient()
    fake_stripe.checkout_session_payload = {
        "id": "cs_test_123",
        "mode": "subscription",
        "status": "complete",
        "payment_status": "paid",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "metadata": {"firebaseUserId": uid},
        "subscription": {
            "id": "sub_test_123",
            "status": "active",
            "billing_cycle_anchor": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "current_period_start": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "current_period_end": int(datetime(2027, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "cancel_at_period_end": False,
            "items": {"data": [{"price": {"id": "price_solo_annual"}}]},
            "latest_invoice": {
                "id": "in_checkout_sync_123",
                "created": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
                "status_transitions": {
                    "paid_at": int(datetime(2026, 4, 25, 12, 1, tzinfo=timezone.utc).timestamp())
                },
            },
        },
    }

    result = sync_checkout_session(
        uid,
        "cs_test_123",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["synced"] is True
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "solo_annual"
    assert user["billing"]["stripeSubscriptionId"] == "sub_test_123"
    assert user["billing"]["latestCheckoutSessionStatus"] == "complete"
    assert user["billing"]["latestCheckoutPaymentStatus"] == "paid"
    assert user["billing"]["latestInvoiceStatus"] == "paid"
    assert user["billing"]["creditRefreshAnchor"] == datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["nextCreditRefreshAt"] == compute_next_monthly_refresh(
        datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc),
    )
    assert user["credits"]["balance"] == 30
    assert user["credits"]["lastGrantInvoiceId"] == "in_checkout_sync_123"
    assert db.collection("credit_ledger").document("grant_invoice_in_checkout_sync_123").get().exists


def test_sync_checkout_session_no_payment_required_is_noop_for_v1():
    uid = "user-checkout-no-payment"
    get_or_create_credits(uid, "no-payment@example.com")
    db = get_firestore_client()
    db.collection("users").document(uid).set(
        {"billing": {"stripeCustomerId": "cus_test_123", "stripeCheckoutSessionId": "cs_no_payment"}},
        merge=True,
    )
    fake_stripe = _FakeStripeClient()
    fake_stripe.checkout_session_payload = {
        "id": "cs_no_payment",
        "mode": "subscription",
        "status": "complete",
        "payment_status": "no_payment_required",
        "customer": "cus_test_123",
        "client_reference_id": uid,
        "metadata": {"firebaseUserId": uid},
    }

    result = sync_checkout_session(
        uid,
        "cs_no_payment",
        config=get_billing_config(),
        stripe_client=fake_stripe,
    )

    assert result["synced"] is False
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "free"
    assert user["billing"]["latestCheckoutSessionStatus"] == "complete"
    assert user["billing"]["latestCheckoutPaymentStatus"] == "no_payment_required"
    assert user["credits"]["balance"] == 8


def test_sync_checkout_session_rejects_other_user_session():
    uid = "user-checkout-owner"
    get_or_create_credits(uid, "owner@example.com")
    fake_stripe = _FakeStripeClient()
    fake_stripe.checkout_session_payload = {
        "id": "cs_wrong_user",
        "mode": "subscription",
        "status": "complete",
        "payment_status": "paid",
        "client_reference_id": "other-user",
        "metadata": {"firebaseUserId": "other-user"},
        "subscription": "sub_test_123",
    }

    with pytest.raises(Exception):
        sync_checkout_session(
            uid,
            "cs_wrong_user",
            config=get_billing_config(),
            stripe_client=fake_stripe,
        )


def test_sync_checkout_session_rejects_metadata_only_session_without_stored_link():
    uid = "user-checkout-metadata-only"
    get_or_create_credits(uid, "metadata-only@example.com")
    fake_stripe = _FakeStripeClient()
    fake_stripe.checkout_session_payload = {
        "id": "cs_metadata_only",
        "mode": "subscription",
        "status": "complete",
        "payment_status": "paid",
        "customer": "cus_unlinked",
        "client_reference_id": uid,
        "metadata": {"firebaseUserId": uid},
        "subscription": {
            "id": "sub_metadata_only",
            "status": "active",
            "items": {"data": [{"price": {"id": "price_solo_monthly"}}]},
            "latest_invoice": {
                "id": "in_metadata_only",
                "created": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            },
        },
    }

    with pytest.raises(Exception):
        sync_checkout_session(
            uid,
            "cs_metadata_only",
            config=get_billing_config(),
            stripe_client=fake_stripe,
        )


def test_create_portal_session_requires_existing_customer():
    ensure_billing_state_for_login("user-2", "user2@example.com")
    with pytest.raises(Exception):
        create_portal_session("user-2", config=get_billing_config(), stripe_client=_FakeStripeClient())


def test_subscription_sync_updates_cancel_at_period_end_from_portal(monkeypatch):
    uid = "user-portal-cancel-later"
    get_or_create_credits(uid, "portal@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_portal_123",
                "stripeSubscriptionId": "sub_portal_123",
                "activePlanKey": "solo_monthly",
                "stripeSubscriptionStatus": "active",
                "family": "solo",
                "billingInterval": "month",
            }
        },
        merge=True,
    )
    fake_stripe = _FakeStripeClient()
    fake_stripe.subscription_list_payload = [
        {
            "id": "sub_portal_123",
            "status": "active",
            "billing_cycle_anchor": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "created": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "current_period_start": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "current_period_end": int(datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "cancel_at_period_end": True,
            "canceled_at": int(datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc).timestamp()),
            "items": {"data": [{"price": {"id": "price_solo_monthly"}}]},
        }
    ]

    result = sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)

    assert result["activePlanKey"] == "solo_monthly"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "solo_monthly"
    assert user["billing"]["cancelAtPeriodEnd"] is True
    assert user["billing"]["creditRefreshAnchor"] == datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["nextCreditRefreshAt"] == datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["stripeSubscriptionStatus"] == "active"


@pytest.mark.parametrize(
    "price_id,plan_key,family,early_supporter",
    [
        ("price_max_early_monthly", "max_early_monthly", "max", True),
        ("price_choir_early_annual", "choir_early_annual", "choir", True),
        ("price_choir_monthly", "choir_monthly", "choir", False),
        ("price_solo_monthly", "solo_monthly", "solo", False),
    ],
)
def test_subscription_sync_marks_founding_plans_as_early_supporter(price_id, plan_key, family, early_supporter):
    uid = f"user-sync-{plan_key}"
    get_or_create_credits(uid, "sync@example.com")
    db = get_firestore_client()
    db.collection("users").document(uid).set(
        {"billing": {"stripeCustomerId": "cus_sync_123", "stripeSubscriptionId": "sub_sync_123"}}, merge=True
    )
    period_start = int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp())
    fake_stripe = _FakeStripeClient()
    fake_stripe.subscription_list_payload = [
        {
            "id": "sub_sync_123",
            "status": "active",
            "billing_cycle_anchor": period_start,
            "created": period_start,
            "current_period_start": period_start,
            "current_period_end": int(datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "cancel_at_period_end": False,
            "items": {"data": [{"price": {"id": price_id}}]},
        }
    ]

    sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)

    billing = (db.collection("users").document(uid).get().to_dict() or {})["billing"]
    assert (billing["activePlanKey"], billing["family"], billing["isEarlySupporter"]) == (plan_key, family, early_supporter)


def test_subscription_sync_annual_plan_keeps_monthly_credit_refresh(monkeypatch):
    uid = "user-portal-annual-refresh"
    get_or_create_credits(uid, "portal-annual-refresh@example.com")
    db = get_firestore_client()
    now = datetime(2026, 7, 6, 1, 25, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_portal_annual",
                "stripeSubscriptionId": "sub_portal_annual",
                "activePlanKey": "solo_annual",
                "stripeSubscriptionStatus": "active",
                "family": "solo",
                "billingInterval": "year",
            }
        },
        merge=True,
    )
    anchor = datetime(2026, 7, 5, 23, 34, 47, tzinfo=timezone.utc)
    fake_stripe = _FakeStripeClient()
    fake_stripe.subscription_list_payload = [
        {
            "id": "sub_portal_annual",
            "status": "active",
            "billing_cycle_anchor": int(anchor.timestamp()),
            "created": int(anchor.timestamp()),
            "current_period_start": int(anchor.timestamp()),
            "current_period_end": int(datetime(2027, 7, 5, 23, 34, 47, tzinfo=timezone.utc).timestamp()),
            "cancel_at_period_end": False,
            "items": {"data": [{"price": {"id": "price_solo_annual"}}]},
        }
    ]

    result = sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)

    assert result["activePlanKey"] == "solo_annual"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["currentPeriodEnd"] == datetime(2027, 7, 5, 23, 34, 47, tzinfo=timezone.utc)
    assert user["billing"]["nextCreditRefreshAt"] == compute_next_monthly_refresh(anchor, now)
    assert user["billing"]["nextCreditRefreshAt"] < user["billing"]["currentPeriodEnd"]


def test_subscription_sync_treats_cancel_at_as_scheduled_cancel(monkeypatch):
    uid = "user-portal-cancel-at"
    get_or_create_credits(uid, "portal-cancel-at@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_portal_cancel_at",
                "stripeSubscriptionId": "sub_portal_cancel_at",
                "activePlanKey": "solo_monthly",
                "stripeSubscriptionStatus": "active",
                "family": "solo",
                "billingInterval": "month",
            }
        },
        merge=True,
    )
    fake_stripe = _FakeStripeClient()
    period_end = int(datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc).timestamp())
    fake_stripe.subscription_list_payload = [
        {
            "id": "sub_portal_cancel_at",
            "status": "active",
            "billing_cycle_anchor": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "created": int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()),
            "cancel_at": period_end,
            "cancel_at_period_end": False,
            "canceled_at": None,
            "items": {
                "data": [
                    {
                        "current_period_start": int(
                            datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp()
                        ),
                        "current_period_end": period_end,
                        "price": {"id": "price_solo_monthly"},
                    }
                ]
            },
        }
    ]

    result = sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)

    assert result["activePlanKey"] == "solo_monthly"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "solo_monthly"
    assert user["billing"]["cancelAtPeriodEnd"] is True
    assert user["billing"]["creditRefreshAnchor"] == datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["currentPeriodEnd"] == datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["nextCreditRefreshAt"] == datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc)
    assert user["billing"]["stripeSubscriptionStatus"] == "active"


def test_subscription_sync_reverts_to_free_after_immediate_portal_cancel():
    uid = "user-portal-cancel-now"
    get_or_create_credits(uid, "portal-now@example.com")
    db = get_firestore_client()
    anchor = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_portal_now",
                "stripeSubscriptionId": "sub_portal_now",
                "activePlanKey": "solo_monthly",
                "stripeSubscriptionStatus": "active",
                "family": "solo",
                "billingInterval": "month",
                "creditRefreshAnchor": anchor,
                "lastCreditRefreshAt": anchor,
            },
            "credits": {
                "balance": 23,
                "reserved": 2,
                "monthlyAllowance": 30,
            }
        },
        merge=True,
    )
    fake_stripe = _FakeStripeClient()
    fake_stripe.subscription_list_payload = [
        {
            "id": "sub_portal_now",
            "status": "canceled",
            "created": int(anchor.timestamp()),
            "items": {"data": [{"price": {"id": "price_solo_monthly"}}]},
        }
    ]

    result = sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)

    assert result["activePlanKey"] == "free"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "free"
    assert user["billing"]["stripeSubscriptionId"] is None
    assert user["billing"]["creditRefreshAnchor"] == anchor
    assert user["billing"]["lastCreditRefreshAt"] == anchor
    assert user["credits"]["balance"] == 23
    assert user["credits"]["reserved"] == 2
    assert user["credits"]["monthlyAllowance"] == 8


@pytest.mark.parametrize("terminal_status", ["canceled", "incomplete_expired"])
def test_subscription_updated_terminal_status_reverts_to_free(terminal_status):
    uid = f"user-webhook-terminal-{terminal_status}"
    get_or_create_credits(uid, f"{terminal_status}@example.com")
    db = get_firestore_client()
    anchor = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_terminal",
                "stripeSubscriptionId": "sub_terminal",
                "stripeCheckoutSessionId": "cs_terminal",
                "activePlanKey": "solo_monthly",
                "stripeSubscriptionStatus": "active",
                "family": "solo",
                "billingInterval": "month",
                "creditRefreshAnchor": anchor,
                "lastCreditRefreshAt": anchor,
                "nextCreditRefreshAt": datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc),
            },
            "credits": {
                "balance": 23,
                "reserved": 2,
                "monthlyAllowance": 30,
            }
        },
        merge=True,
    )

    handle_event(
        {
            "id": f"evt_subscription_updated_{terminal_status}",
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_terminal",
                    "object": "subscription",
                    "customer": "cus_terminal",
                    "status": terminal_status,
                    "metadata": {"firebaseUserId": uid},
                    "items": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                }
            },
        }
    )

    user = db.collection("users").document(uid).get().to_dict() or {}
    billing = user["billing"]
    assert billing["activePlanKey"] == "free"
    assert billing["billingInterval"] == "none"
    assert billing["stripeSubscriptionStatus"] is None
    assert billing["stripeSubscriptionId"] is None
    assert billing["stripeCustomerId"] == "cus_terminal"
    assert billing["stripeCheckoutSessionId"] == "cs_terminal"
    assert billing["creditRefreshAnchor"] == anchor
    assert billing["nextCreditRefreshAt"] > anchor
    assert billing["lastCreditRefreshAt"] == anchor
    assert billing["lastPlanTransition"]["fromPlanKey"] == "solo_monthly"
    assert billing["lastPlanTransition"]["toPlanKey"] == "free"
    assert user["credits"]["balance"] == 23
    assert user["credits"]["reserved"] == 2
    assert user["credits"]["monthlyAllowance"] == 8


def test_free_transition_preserves_balance_until_next_monthly_refresh():
    uid = "user-downgrade-carryover"
    get_or_create_credits(uid, "downgrade-carryover@example.com")
    db = get_firestore_client()
    paid_refresh_at = datetime(2026, 7, 23, 16, 25, 17, tzinfo=timezone.utc)
    period_end = datetime(2026, 8, 23, 16, 25, 17, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "choir_monthly",
                "family": "choir",
                "billingInterval": "month",
                "stripeSubscriptionId": "sub_carryover",
                "creditRefreshAnchor": paid_refresh_at,
                "lastCreditRefreshAt": paid_refresh_at,
                "nextCreditRefreshAt": period_end,
            },
            "credits": {
                "balance": 115,
                "reserved": 0,
                "monthlyAllowance": 120,
            },
        },
        merge=True,
    )

    revert_subscription_to_free(
        uid,
        now=period_end,
        preserve_anchor=period_end,
        stripe_customer_id="cus_carryover",
    )

    downgraded = db.collection("users").document(uid).get().to_dict() or {}
    assert downgraded["billing"]["creditRefreshAnchor"] == period_end
    assert downgraded["billing"]["lastCreditRefreshAt"] == paid_refresh_at
    assert downgraded["billing"]["nextCreditRefreshAt"] == datetime(
        2026, 9, 23, 16, 25, 17, tzinfo=timezone.utc
    )
    assert downgraded["credits"]["balance"] == 115
    assert downgraded["credits"]["monthlyAllowance"] == 8

    outcome = apply_due_refresh(
        uid,
        now=datetime(2026, 9, 23, 16, 25, 18, tzinfo=timezone.utc),
        run_id="refresh_after_downgrade",
    )

    assert outcome == "applied"
    refreshed = db.collection("users").document(uid).get().to_dict() or {}
    assert refreshed["credits"]["balance"] == 8
    assert refreshed["credits"]["monthlyAllowance"] == 8
    assert refreshed["credits"]["lastGrantType"] == "grant_free_monthly"


def test_invoice_paid_immediately_grants_monthly_plan_and_reanchors():
    uid = "user-3"
    get_or_create_credits(uid, "user3@example.com")
    event_time = int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp())

    handle_event(
        {
            "id": "evt_invoice_paid_1",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_123",
                    "customer": "cus_test_123",
                    "subscription": "sub_123",
                    "metadata": {"firebaseUserId": uid},
                    "lines": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                    "status": "paid",
                    "payment_intent": {"status": "succeeded"},
                    "status_transitions": {"paid_at": event_time},
                }
            },
        }
    )

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    billing = user["billing"]
    credits = user["credits"]
    assert billing["activePlanKey"] == "solo_monthly"
    assert billing["stripeSubscriptionId"] == "sub_123"
    assert billing["creditRefreshAnchor"] == datetime.fromtimestamp(event_time, tz=timezone.utc)
    assert billing["latestInvoiceStatus"] == "paid"
    assert billing["latestPaymentIntentStatus"] == "succeeded"
    assert credits["balance"] == 30
    assert credits["lastGrantType"] == "grant_paid_subscription_cycle"


def test_invoice_paid_with_a_max_price_grants_400_credits():
    uid = "user-max-invoice"
    get_or_create_credits(uid, "max@example.com")
    event_time = int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp())

    handle_event(
        {
            "id": "evt_invoice_paid_max",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_max_123",
                    "customer": "cus_test_123",
                    "subscription": "sub_max_123",
                    "metadata": {"firebaseUserId": uid},
                    "lines": {"data": [{"price": {"id": "price_max_early_annual"}}]},
                    "status": "paid",
                    "payment_intent": {"status": "succeeded"},
                    "status_transitions": {"paid_at": event_time},
                }
            },
        }
    )

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    assert (user["billing"]["activePlanKey"], user["billing"]["family"]) == ("max_early_annual", "max")
    assert user["credits"]["balance"] == 400


@pytest.mark.parametrize(
    ("parent", "stored_subscription_id", "expected_subscription_id"),
    [
        pytest.param(
            {"type": "subscription_details", "subscription_details": {"subscription": "sub_current"}},
            None,
            "sub_current",
            id="current-subscription",
        ),
        pytest.param(
            {"type": "subscription_details", "subscription_details": {"subscription": {"id": "sub_expanded"}}},
            "sub_expanded",
            "sub_expanded",
            id="expanded-subscription",
        ),
        pytest.param(None, "sub_existing", "sub_existing", id="preserve-stored-id"),
    ],
)
def test_invoice_paid_grants_monthly_plan_from_current_pricing_field(
    parent, stored_subscription_id, expected_subscription_id
):
    uid = "user-current-invoice-pricing"
    get_or_create_credits(uid, "current-invoice-pricing@example.com")
    user_ref = get_firestore_client().collection("users").document(uid)
    if stored_subscription_id:
        user_ref.update({"billing.stripeSubscriptionId": stored_subscription_id})
    event_time = int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp())

    handle_event(
        {
            "id": "evt_invoice_paid_current_pricing",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_current_pricing",
                    "customer": "cus_current_pricing",
                    "parent": parent,
                    "metadata": {"firebaseUserId": uid},
                    "lines": {
                        "data": [
                            {"pricing": {"price_details": {"price": "price_solo_monthly"}}}
                        ]
                    },
                    "status": "paid",
                    "status_transitions": {"paid_at": event_time},
                }
            },
        }
    )

    user = user_ref.get().to_dict() or {}

    assert user["billing"]["stripeSubscriptionId"] == expected_subscription_id
    assert user["billing"]["latestInvoiceId"] == "in_current_pricing"
    assert user["credits"]["balance"] == 30
    assert user["credits"]["lastGrantInvoiceId"] == "in_current_pricing"


def test_duplicate_invoice_paid_event_does_not_double_grant():
    uid = "user-duplicate-invoice-paid"
    get_or_create_credits(uid, "duplicate-invoice@example.com")
    db = get_firestore_client()
    event_time = int(datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc).timestamp())
    invoice_event = {
        "id": "evt_invoice_paid_duplicate",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": "in_duplicate_123",
                "customer": "cus_duplicate_123",
                "subscription": "sub_duplicate_123",
                "metadata": {"firebaseUserId": uid},
                "lines": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                "status": "paid",
                "payment_intent": {"status": "succeeded"},
                "status_transitions": {"paid_at": event_time},
            }
        },
    }

    handle_event(invoice_event)
    db.collection("users").document(uid).set({"credits": {"balance": 11}}, merge=True)
    handle_event(invoice_event)

    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "solo_monthly"
    assert user["billing"]["latestInvoiceId"] == "in_duplicate_123"
    assert user["credits"]["balance"] == 11
    assert user["credits"]["lastGrantInvoiceId"] == "in_duplicate_123"
    assert db.collection("credit_ledger").document("grant_invoice_in_duplicate_123").get().exists
    event_audit = db.collection("stripe_events").document("evt_invoice_paid_duplicate").get().to_dict() or {}
    assert event_audit["processed"] is True


def test_invoice_payment_failed_records_payment_status_fields_without_grant():
    uid = "user-payment-failed"
    get_or_create_credits(uid, "failed@example.com")

    handle_event(
        {
            "id": "evt_invoice_failed_1",
            "type": "invoice.payment_failed",
            "data": {
                "object": {
                    "id": "in_failed_123",
                    "customer": "cus_failed_123",
                    "subscription": "sub_failed_123",
                    "metadata": {"firebaseUserId": uid},
                    "status": "open",
                    "payment_intent": {
                        "status": "requires_payment_method",
                        "last_payment_error": {
                            "code": "card_declined",
                            "decline_code": "generic_decline",
                            "message": "Your card was declined.",
                        },
                    },
                }
            },
        }
    )

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    billing = user["billing"]
    credits = user["credits"]
    assert billing["latestInvoiceId"] == "in_failed_123"
    assert billing["latestInvoiceStatus"] == "open"
    assert billing["latestPaymentIntentStatus"] == "requires_payment_method"
    assert billing["latestPaymentFailureCode"] == "card_declined"
    assert billing["latestPaymentFailureMessage"] == "Your card was declined."
    assert credits["balance"] == 8


def test_checkout_sync_and_invoice_webhook_race_does_not_double_grant():
    db = get_firestore_client()
    paid_at = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    event_time = int(paid_at.timestamp())

    def _prepare_user(uid: str, email: str, customer_id: str, session_id: str) -> None:
        get_or_create_credits(uid, email)
        db.collection("users").document(uid).set(
            {"billing": {"stripeCustomerId": customer_id, "stripeCheckoutSessionId": session_id}},
            merge=True,
        )

    def _invoice_event(event_id: str, uid: str, customer_id: str, subscription_id: str, invoice_id: str) -> dict:
        return {
            "id": event_id,
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": invoice_id,
                    "customer": customer_id,
                    "subscription": subscription_id,
                    "metadata": {"firebaseUserId": uid},
                    "lines": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                    "status": "paid",
                    "payment_intent": {"status": "succeeded"},
                    "status_transitions": {"paid_at": event_time},
                }
            },
        }

    def _checkout_client(uid: str, customer_id: str, session_id: str, subscription_id: str, invoice_id: str):
        fake_stripe = _FakeStripeClient()
        fake_stripe.checkout_session_payload = {
            "id": session_id,
            "mode": "subscription",
            "status": "complete",
            "payment_status": "paid",
            "customer": customer_id,
            "client_reference_id": uid,
            "metadata": {"firebaseUserId": uid},
            "subscription": {
                "id": subscription_id,
                "status": "active",
                "billing_cycle_anchor": event_time,
                "current_period_start": event_time,
                "current_period_end": int((paid_at + timedelta(days=31)).timestamp()),
                "cancel_at_period_end": False,
                "items": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                "latest_invoice": {
                    "id": invoice_id,
                    "created": event_time,
                    "status": "paid",
                    "payment_intent": {"status": "succeeded"},
                    "status_transitions": {"paid_at": event_time},
                },
            },
        }
        return fake_stripe

    uid_webhook_first = "user-race-webhook-first"
    _prepare_user(uid_webhook_first, "race-webhook@example.com", "cus_race_webhook", "cs_race_webhook")
    handle_event(
        _invoice_event(
            "evt_race_webhook_first_invoice",
            uid_webhook_first,
            "cus_race_webhook",
            "sub_race_webhook",
            "in_race_webhook_first",
        )
    )
    db.collection("users").document(uid_webhook_first).set({"credits": {"balance": 7}}, merge=True)
    sync_checkout_session(
        uid_webhook_first,
        "cs_race_webhook",
        config=get_billing_config(),
        stripe_client=_checkout_client(
            uid_webhook_first,
            "cus_race_webhook",
            "cs_race_webhook",
            "sub_race_webhook",
            "in_race_webhook_first",
        ),
    )
    webhook_first_user = db.collection("users").document(uid_webhook_first).get().to_dict() or {}
    assert webhook_first_user["credits"]["balance"] == 7
    assert webhook_first_user["credits"]["lastGrantInvoiceId"] == "in_race_webhook_first"

    uid_checkout_first = "user-race-checkout-first"
    _prepare_user(uid_checkout_first, "race-checkout@example.com", "cus_race_checkout", "cs_race_checkout")
    sync_checkout_session(
        uid_checkout_first,
        "cs_race_checkout",
        config=get_billing_config(),
        stripe_client=_checkout_client(
            uid_checkout_first,
            "cus_race_checkout",
            "cs_race_checkout",
            "sub_race_checkout",
            "in_race_checkout_first",
        ),
    )
    db.collection("users").document(uid_checkout_first).set({"credits": {"balance": 7}}, merge=True)
    handle_event(
        _invoice_event(
            "evt_race_checkout_first_invoice",
            uid_checkout_first,
            "cus_race_checkout",
            "sub_race_checkout",
            "in_race_checkout_first",
        )
    )
    checkout_first_user = db.collection("users").document(uid_checkout_first).get().to_dict() or {}
    assert checkout_first_user["credits"]["balance"] == 7
    assert checkout_first_user["credits"]["lastGrantInvoiceId"] == "in_race_checkout_first"


def test_dispute_created_records_billing_status_without_revoking_credits():
    uid = "user-dispute-created"
    get_or_create_credits(uid, "dispute@example.com")
    db = get_firestore_client()
    paid_at = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_dispute_123",
                "activePlanKey": "solo_monthly",
                "family": "solo",
                "billingInterval": "month",
                "stripeSubscriptionStatus": "active",
                "latestInvoiceId": "in_dispute_paid",
                "latestInvoicePaidAt": paid_at,
            },
            "credits": {
                "balance": 17,
                "monthlyAllowance": 30,
                "reserved": 0,
                "lastGrantInvoiceId": "in_dispute_paid",
            },
        },
        merge=True,
    )

    dispute_created_at = int(datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc).timestamp())
    handle_event(
        {
            "id": "evt_dispute_created_1",
            "type": "charge.dispute.created",
            "data": {
                "object": {
                    "id": "du_test_123",
                    "object": "dispute",
                    "amount": 699,
                    "currency": "usd",
                    "charge": {"id": "ch_dispute_123", "customer": "cus_dispute_123"},
                    "payment_intent": {"id": "pi_dispute_123", "customer": "cus_dispute_123"},
                    "created": dispute_created_at,
                    "reason": "fraudulent",
                    "status": "needs_response",
                }
            },
        }
    )

    user = db.collection("users").document(uid).get().to_dict() or {}
    billing = user["billing"]
    credits = user["credits"]
    assert billing["activePlanKey"] == "solo_monthly"
    assert billing["stripeSubscriptionStatus"] == "active"
    assert billing["latestDisputeId"] == "du_test_123"
    assert billing["latestDisputeStatus"] == "needs_response"
    assert billing["latestDisputeReason"] == "fraudulent"
    assert billing["latestDisputeAmount"] == 699
    assert billing["latestDisputeCurrency"] == "usd"
    assert billing["latestDisputeChargeId"] == "ch_dispute_123"
    assert billing["latestDisputePaymentIntentId"] == "pi_dispute_123"
    assert billing["latestDisputeEventType"] == "charge.dispute.created"
    assert billing["latestDisputeCreatedAt"] == datetime.fromtimestamp(dispute_created_at, tz=timezone.utc)
    assert credits["balance"] == 17
    assert credits["monthlyAllowance"] == 30
    assert credits["lastGrantInvoiceId"] == "in_dispute_paid"
    event_audit = db.collection("stripe_events").document("evt_dispute_created_1").get().to_dict() or {}
    assert event_audit["processed"] is True
    assert event_audit["userId"] == uid
    assert event_audit["relatedStripeCustomerId"] == "cus_dispute_123"


def test_refund_created_records_billing_status_without_changing_credits():
    uid = "user-refund-created"
    get_or_create_credits(uid, "refund@example.com")
    db = get_firestore_client()
    paid_at = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": "cus_refund_123",
                "activePlanKey": "solo_monthly",
                "family": "solo",
                "billingInterval": "month",
                "stripeSubscriptionStatus": "active",
                "latestInvoiceId": "in_refund_paid",
                "latestInvoicePaidAt": paid_at,
            },
            "credits": {
                "balance": 13,
                "monthlyAllowance": 30,
                "reserved": 0,
                "lastGrantInvoiceId": "in_refund_paid",
            },
        },
        merge=True,
    )

    refund_created_at = int(datetime(2026, 5, 1, 11, 15, tzinfo=timezone.utc).timestamp())
    handle_event(
        {
            "id": "evt_refund_created_1",
            "type": "refund.created",
            "data": {
                "object": {
                    "id": "re_test_123",
                    "object": "refund",
                    "amount": 350,
                    "currency": "usd",
                    "charge": {"id": "ch_refund_123", "customer": "cus_refund_123"},
                    "payment_intent": {"id": "pi_refund_123", "customer": "cus_refund_123"},
                    "created": refund_created_at,
                    "reason": "requested_by_customer",
                    "status": "succeeded",
                }
            },
        }
    )

    user = db.collection("users").document(uid).get().to_dict() or {}
    billing = user["billing"]
    credits = user["credits"]
    assert billing["activePlanKey"] == "solo_monthly"
    assert billing["stripeSubscriptionStatus"] == "active"
    assert billing["latestRefundId"] == "re_test_123"
    assert billing["latestRefundStatus"] == "succeeded"
    assert billing["latestRefundReason"] == "requested_by_customer"
    assert billing["latestRefundAmount"] == 350
    assert billing["latestRefundCurrency"] == "usd"
    assert billing["latestRefundChargeId"] == "ch_refund_123"
    assert billing["latestRefundPaymentIntentId"] == "pi_refund_123"
    assert billing["latestRefundEventType"] == "refund.created"
    assert billing["latestRefundCreatedAt"] == datetime.fromtimestamp(refund_created_at, tz=timezone.utc)
    assert credits["balance"] == 13
    assert credits["monthlyAllowance"] == 30
    assert credits["lastGrantInvoiceId"] == "in_refund_paid"
    event_audit = db.collection("stripe_events").document("evt_refund_created_1").get().to_dict() or {}
    assert event_audit["processed"] is True
    assert event_audit["userId"] == uid
    assert event_audit["relatedStripeCustomerId"] == "cus_refund_123"


def test_invoice_paid_defers_when_reserved_then_scheduler_applies():
    uid = "user-4"
    get_or_create_credits(uid, "user4@example.com")
    db = get_firestore_client()
    db.collection("users").document(uid).set({"credits": {"reserved": 2}}, merge=True)
    paid_at = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)

    handle_event(
        {
            "id": "evt_invoice_paid_2",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_456",
                    "customer": "cus_test_456",
                    "subscription": "sub_456",
                    "metadata": {"firebaseUserId": uid},
                    "lines": {"data": [{"price": {"id": "price_solo_monthly"}}]},
                    "status_transitions": {"paid_at": int(paid_at.timestamp())},
                }
            },
        }
    )

    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 8
    assert not db.collection("credit_ledger").document("grant_invoice_in_456").get().exists

    db.collection("users").document(uid).set({"credits": {"reserved": 0}}, merge=True)
    outcome = apply_due_refresh(uid, now=paid_at + timedelta(minutes=1))
    assert outcome == "applied"

    refreshed = db.collection("users").document(uid).get().to_dict() or {}
    assert refreshed["credits"]["balance"] == 30
    assert refreshed["credits"]["lastGrantType"] == "grant_paid_subscription_cycle"
    assert refreshed["billing"]["refreshScheduler"]["lastStatus"] == "applied"


def test_scheduler_limits_due_users_and_records_reserved_status():
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    for index in range(2):
        uid = f"user-refresh-limit-{index}"
        get_or_create_credits(uid, f"refresh-limit-{index}@example.com")
        db.collection("users").document(uid).set(
            {
                "billing": {
                    "activePlanKey": "free",
                    "billingInterval": "none",
                    "creditRefreshAnchor": now - timedelta(days=31),
                    "nextCreditRefreshAt": now - timedelta(minutes=1),
                },
                "credits": {
                    "balance": 0,
                    "reserved": 0,
                },
            },
            merge=True,
        )

    result = run_credit_refresh(now=now, max_users=1, run_id="refresh_test_limit")

    assert result["scanned"] == 1
    assert result["processed"] == 1
    assert result["has_more_due_users"] is True

    refreshed_users = [
        (db.collection("users").document(f"user-refresh-limit-{index}").get().to_dict() or {})
        for index in range(2)
    ]
    applied = [
        user
        for user in refreshed_users
        if (user.get("billing") or {}).get("refreshScheduler", {}).get("lastStatus") == "applied"
    ]
    assert len(applied) == 1


def test_scheduler_due_user_query_uses_filter_keyword_without_firestore_warning():
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    uid = "user-refresh-query-warning"
    get_or_create_credits(uid, "refresh-query-warning@example.com")
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "free",
                "billingInterval": "none",
                "creditRefreshAnchor": now - timedelta(days=31),
                "nextCreditRefreshAt": now - timedelta(minutes=1),
            },
            "credits": {
                "balance": 0,
                "reserved": 0,
            },
        },
        merge=True,
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = run_credit_refresh(now=now, max_users=1, run_id="refresh_test_query_warning")

    assert result["scanned"] == 1
    assert not any(
        "Detected filter using positional arguments" in str(warning.message)
        for warning in caught
    )


def test_scheduler_refreshes_free_user_without_stripe_secret(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY_SECRET", raising=False)
    get_billing_config.cache_clear()
    get_stripe_client.cache_clear()

    uid = "user-free-refresh-no-stripe"
    get_or_create_credits(uid, "free-no-stripe@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    anchor = now - timedelta(days=31)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "free",
                "billingInterval": "none",
                "creditRefreshAnchor": anchor,
                "lastCreditRefreshAt": anchor,
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 0,
                "expiresAt": due_at,
                "reserved": 0,
                "monthlyAllowance": 8,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_free_no_stripe")

    assert result["processed"] == 1
    assert result["failed"] == 0
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 8
    assert user["credits"]["expiresAt"] is None
    assert user["credits"]["lastGrantType"] == "grant_free_monthly"
    assert user["billing"]["nextCreditRefreshAt"] > now
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "applied"


def test_scheduler_records_reserved_status_without_advancing_refresh():
    uid = "user-refresh-reserved"
    get_or_create_credits(uid, "refresh-reserved@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "free",
                "billingInterval": "none",
                "creditRefreshAnchor": now - timedelta(days=31),
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 0,
                "reserved": 1,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_reserved")

    assert result["skipped_reserved"] == 1
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 0
    assert user["billing"]["nextCreditRefreshAt"] == due_at
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "reserved"
    assert user["billing"]["refreshScheduler"]["lastErrorMessage"] is None


def test_scheduler_monthly_paid_due_without_new_invoice_waits_instead_of_free_refresh():
    uid = "user-monthly-waiting-invoice"
    get_or_create_credits(uid, "monthly-waiting@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    old_invoice_paid_at = now - timedelta(days=31)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "solo_monthly",
                "family": "solo",
                "billingInterval": "month",
                "stripeSubscriptionStatus": "active",
                "creditRefreshAnchor": old_invoice_paid_at,
                "lastCreditRefreshAt": old_invoice_paid_at,
                "nextCreditRefreshAt": due_at,
                "latestInvoiceId": "in_old_monthly",
                "latestInvoicePaidAt": old_invoice_paid_at,
            },
            "credits": {
                "balance": 3,
                "reserved": 0,
                "monthlyAllowance": 30,
                "lastGrantInvoiceId": "in_old_monthly",
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_waiting_invoice")

    assert result["processed"] == 0
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 3
    assert user["credits"]["monthlyAllowance"] == 30
    assert user["billing"]["nextCreditRefreshAt"] == due_at
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "waiting_for_invoice"


def test_scheduler_paid_terminal_status_marks_inconsistent_without_free_refresh():
    uid = "user-paid-terminal-inconsistent"
    get_or_create_credits(uid, "terminal@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "solo_monthly",
                "family": "solo",
                "billingInterval": "month",
                "stripeSubscriptionStatus": "canceled",
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 3,
                "reserved": 0,
                "monthlyAllowance": 30,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_inconsistent")

    assert result["processed"] == 0
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 3
    assert user["billing"]["activePlanKey"] == "solo_monthly"
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "billing_state_inconsistent"


def test_scheduler_paid_cancel_scheduled_after_period_end_does_not_refresh_or_repair_state():
    uid = "user-paid-cancel-scheduled"
    get_or_create_credits(uid, "cancel-scheduled@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    current_period_end = datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "solo_monthly",
                "family": "solo",
                "billingInterval": "month",
                "stripeSubscriptionStatus": "active",
                "cancelAtPeriodEnd": True,
                "currentPeriodEnd": current_period_end,
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 3,
                "reserved": 0,
                "monthlyAllowance": 30,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_cancel_scheduled")

    assert result["processed"] == 0
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 3
    assert user["billing"]["activePlanKey"] == "solo_monthly"
    assert user["billing"]["cancelAtPeriodEnd"] is True
    assert user["billing"]["nextCreditRefreshAt"] == due_at
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "cancel_scheduled"


def test_scheduler_annual_cancel_scheduled_before_period_end_refreshes():
    uid = "user-annual-cancel-scheduled"
    get_or_create_credits(uid, "annual-cancel-scheduled@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "solo_annual",
                "family": "solo",
                "billingInterval": "year",
                "stripeSubscriptionStatus": "active",
                "cancelAtPeriodEnd": True,
                "currentPeriodEnd": now + timedelta(days=120),
                "creditRefreshAnchor": now - timedelta(days=31),
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 3,
                "reserved": 0,
                "monthlyAllowance": 30,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id="refresh_test_annual_cancel_scheduled")

    assert result["processed"] == 1
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 30
    assert user["credits"]["lastGrantType"] == "grant_paid_annual_monthly_refresh"
    assert user["billing"]["nextCreditRefreshAt"] > now
    assert user["billing"]["refreshScheduler"]["lastStatus"] == "applied"


@pytest.mark.parametrize(
    ("status", "refreshes"),
    [
        ("active", True),
        ("trialing", True),
        ("past_due", False),
        ("unpaid", False),
        ("incomplete", False),
    ],
)
def test_scheduler_annual_refresh_needs_a_subscription_in_good_standing(status, refreshes):
    uid = f"user-annual-{status}"
    get_or_create_credits(uid, f"annual-{status}@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(minutes=1)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": "solo_annual",
                "family": "solo",
                "billingInterval": "year",
                "stripeSubscriptionStatus": status,
                "currentPeriodEnd": now - timedelta(days=3),
                "creditRefreshAnchor": now - timedelta(days=31),
                "nextCreditRefreshAt": due_at,
            },
            "credits": {
                "balance": 3,
                "reserved": 0,
                "monthlyAllowance": 30,
            },
        },
        merge=True,
    )

    result = run_credit_refresh(now=now, max_users=10, run_id=f"refresh_test_annual_{status}")

    user = db.collection("users").document(uid).get().to_dict() or {}
    if refreshes:
        assert result["processed"] == 1
        assert user["credits"]["balance"] == 30
        assert user["credits"]["lastGrantType"] == "grant_paid_annual_monthly_refresh"
        assert user["billing"]["refreshScheduler"]["lastStatus"] == "applied"
    else:
        # A renewal that was not paid grants nothing and stays due, so the
        # refresh applies once Stripe reports the subscription paid again.
        assert result["processed"] == 0
        assert user["credits"]["balance"] == 3
        assert user["billing"]["nextCreditRefreshAt"] == due_at
        assert user["billing"]["refreshScheduler"]["lastStatus"] == "waiting_for_invoice"
        assert not list(
            db.collection("credit_ledger")
            .where(filter=firestore.FieldFilter("userId", "==", uid))
            .where(filter=firestore.FieldFilter("type", "==", "grant_paid_annual_monthly_refresh"))
            .stream()
        )


def test_annual_invoice_paid_sets_paid_anchor_and_next_refresh():
    uid = "user-5"
    get_or_create_credits(uid, "user5@example.com")
    paid_at = datetime(2026, 4, 25, 14, 0, tzinfo=timezone.utc)

    handle_event(
        {
            "id": "evt_invoice_paid_3",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_789",
                    "customer": "cus_test_789",
                    "subscription": "sub_789",
                    "metadata": {"firebaseUserId": uid},
                    "lines": {"data": [{"price": {"id": "price_solo_annual"}}]},
                    "status_transitions": {"paid_at": int(paid_at.timestamp())},
                }
            },
        }
    )

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "solo_annual"
    assert user["billing"]["creditRefreshAnchor"] == paid_at
    assert user["billing"]["nextCreditRefreshAt"] == compute_next_monthly_refresh(paid_at, paid_at)
    assert user["credits"]["balance"] == 30


# --- Plan switching (docs/specs/plan-switching-spec.md) ---

_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
_MID_MONTH = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _ts(value: datetime) -> int:
    return int(value.timestamp())


def _paid_user(uid: str, *, plan_key: str = "choir_early_monthly", customer_id: str = "cus_switch_123"):
    get_or_create_credits(uid, f"{uid}@example.com")
    get_firestore_client().collection("users").document(uid).set(
        {
            "billing": {
                "stripeCustomerId": customer_id,
                "stripeSubscriptionId": "sub_switch_123",
                "activePlanKey": plan_key,
                "stripeSubscriptionStatus": "active",
                "creditRefreshAnchor": _T0,
            }
        },
        merge=True,
    )


def _switch_subscription(price_id: str = "price_choir_early_monthly", **overrides):
    subscription = {
        "id": "sub_switch_123",
        "customer": "cus_switch_123",
        "status": "active",
        "created": _ts(_T0),
        "billing_cycle_anchor": _ts(_T0),
        "current_period_start": _ts(_T0),
        "current_period_end": _ts(datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)),
        "cancel_at_period_end": False,
        "cancel_at": None,
        "schedule": None,
        "items": {"data": [{"id": "si_switch_123", "price": {"id": price_id}}]},
    }
    subscription.update(overrides)
    return subscription


def _switch_client(subscription=None):
    fake_stripe = _FakeStripeClient()
    fake_stripe.subscription_list_payload = [subscription or _switch_subscription()]
    return fake_stripe


def _invoice_line(price_id: str, amount: int, *, proration: bool) -> dict:
    """An invoice line as API versions since basil send it (checked on 2026-11-18.endive)."""
    return {
        "amount": amount,
        "pricing": {"price_details": {"price": price_id}},
        "parent": {"type": "subscription_item_details", "subscription_item_details": {"proration": proration}},
    }


def _upgrade_invoice_event(event_id: str, uid: str, lines: list[dict], paid_at: datetime) -> dict:
    return {
        "id": event_id,
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": f"in_{event_id}",
                "customer": "cus_switch_123",
                "metadata": {"firebaseUserId": uid},
                "billing_reason": "subscription_update",
                "lines": {"data": lines},
                "status": "paid",
                "status_transitions": {"paid_at": _ts(paid_at)},
            }
        },
    }


def test_change_plan_opens_the_portal_confirm_page_for_the_target_price():
    _paid_user("switch-user")
    fake_stripe = _switch_client()

    url = create_plan_change_session(
        "switch-user", "max_early_monthly", config=get_billing_config(), stripe_client=fake_stripe
    )

    assert url == "https://billing.stripe.test/session"
    params = fake_stripe.created_portal_sessions[-1]
    assert params["customer"] == "cus_switch_123"
    assert params["configuration"] == "bpc_test_123"
    assert params["return_url"] == "https://app.test/account"
    assert params["flow_data"] == {
        "type": "subscription_update_confirm",
        "subscription_update_confirm": {
            "subscription": "sub_switch_123",
            "items": [{"id": "si_switch_123", "price": "price_max_early_monthly", "quantity": 1}],
        },
        "after_completion": {
            "type": "redirect",
            "redirect": {"return_url": "https://app.test/account?change=done"},
        },
    }


@pytest.mark.parametrize(
    "return_path,expected_path",
    [
        ("/app/song/3f9c2a7b1d4e4f6a8b0c1d2e3f4a5b6c", "/app/song/3f9c2a7b1d4e4f6a8b0c1d2e3f4a5b6c"),
        ("/app", "/app"),
        (None, "/app"),
        # Anything that isn't an app page falls back, so the link can't send users elsewhere.
        ("//evil.example/app", "/app"),
        ("https://evil.example/app", "/app"),
        ("/app/song/../../admin", "/app"),
        ("/legal/terms", "/app"),
    ],
)
def test_portal_returns_to_the_page_the_user_left(return_path, expected_path):
    _paid_user("switch-return-path")
    fake_stripe = _switch_client()
    config = dataclasses.replace(get_billing_config(), portal_return_url="https://app.test/app?billing=sync")

    create_plan_change_session(
        "switch-return-path", "max_early_monthly", return_path=return_path, config=config, stripe_client=fake_stripe
    )
    create_portal_session("switch-return-path", return_path=return_path, config=config, stripe_client=fake_stripe)

    change, manage = fake_stripe.created_portal_sessions[-2:]
    redirect = change["flow_data"]["after_completion"]["redirect"]["return_url"]
    assert change["return_url"] == f"https://app.test{expected_path}?billing=sync"
    assert redirect == f"https://app.test{expected_path}?billing=sync&change=done"
    assert manage["return_url"] == f"https://app.test{expected_path}?billing=sync"


def test_change_plan_keeps_the_return_url_query():
    _paid_user("switch-user-query")
    fake_stripe = _switch_client()
    config = dataclasses.replace(get_billing_config(), portal_return_url="https://app.test/app?billing=sync")

    create_plan_change_session("switch-user-query", "choir_early_annual", config=config, stripe_client=fake_stripe)

    redirect = fake_stripe.created_portal_sessions[-1]["flow_data"]["after_completion"]["redirect"]
    assert redirect["return_url"] == "https://app.test/app?billing=sync&change=done"


@pytest.mark.parametrize(
    "subscription_overrides,plan_key,status_code",
    [
        ({"status": "past_due"}, "max_early_monthly", 409),
        ({"schedule": "sub_sched_123"}, "max_early_monthly", 409),
        (
            {"items": {"data": [{"id": "si_a", "price": {"id": "price_choir_early_monthly"}}, {"id": "si_b", "price": {"id": "price_topup_15"}}]}},
            "max_early_monthly",
            409,
        ),
        ({}, "choir_early_monthly", 400),
        # The founding Pro price is on sale, so the regular Pro price isn't a card.
        ({}, "choir_monthly", 400),
        ({}, "free", 400),
        ({}, "not_a_plan", 400),
    ],
)
def test_change_plan_refuses(subscription_overrides, plan_key, status_code):
    _paid_user("switch-refused")
    fake_stripe = _switch_client(_switch_subscription(**subscription_overrides))

    with pytest.raises(BillingHttpError) as excinfo:
        create_plan_change_session("switch-refused", plan_key, config=get_billing_config(), stripe_client=fake_stripe)

    assert excinfo.value.status_code == status_code
    assert fake_stripe.created_portal_sessions == []


def test_change_plan_refuses_max_when_max_is_off_sale(monkeypatch):
    monkeypatch.setenv("MAX_EARLY_SUPPORTER_ENABLED", "false")
    get_billing_config.cache_clear()
    _paid_user("switch-max-off")

    with pytest.raises(BillingHttpError) as excinfo:
        create_plan_change_session(
            "switch-max-off", "max_early_annual", config=get_billing_config(), stripe_client=_switch_client()
        )

    assert excinfo.value.status_code == 400


def test_change_plan_is_allowed_while_a_cancel_is_booked():
    # Stripe's confirm page says the change renews the subscription (checked in test mode).
    _paid_user("switch-cancel-booked")
    fake_stripe = _switch_client(_switch_subscription(cancel_at_period_end=True))

    create_plan_change_session(
        "switch-cancel-booked", "max_early_monthly", config=get_billing_config(), stripe_client=fake_stripe
    )

    assert len(fake_stripe.created_portal_sessions) == 1


def test_change_plan_switches_interval_on_the_same_plan():
    _paid_user("switch-interval")
    fake_stripe = _switch_client()

    create_plan_change_session("switch-interval", "choir_early_annual", config=get_billing_config(), stripe_client=fake_stripe)

    items = fake_stripe.created_portal_sessions[-1]["flow_data"]["subscription_update_confirm"]["items"]
    assert items == [{"id": "si_switch_123", "price": "price_choir_early_annual", "quantity": 1}]


def test_change_plan_reports_a_price_the_portal_does_not_list():
    _paid_user("switch-unlisted")
    fake_stripe = _switch_client()

    def refuse(*, params):
        raise stripe.InvalidRequestError("does not include the price", param="flow_data")

    fake_stripe.v1.billing_portal.sessions.create = refuse

    with pytest.raises(BillingHttpError) as excinfo:
        create_plan_change_session("switch-unlisted", "max_early_monthly", config=get_billing_config(), stripe_client=fake_stripe)

    assert excinfo.value.status_code == 409


def test_change_plan_needs_a_stripe_customer():
    ensure_billing_state_for_login("switch-no-customer", "nocustomer@example.com")

    with pytest.raises(BillingHttpError) as excinfo:
        create_plan_change_session(
            "switch-no-customer", "max_early_monthly", config=get_billing_config(), stripe_client=_switch_client()
        )

    assert excinfo.value.status_code == 409


@pytest.mark.parametrize(
    "lines",
    [
        # billing_cycle_anchor=now: a credit for the old plan, then a full new period.
        [
            _invoice_line("price_solo_monthly", -350, proration=True),
            _invoice_line("price_choir_early_monthly", 1999, proration=False),
        ],
        # The period carries on: a credit for the old plan and a charge for the rest of it.
        [
            _invoice_line("price_solo_monthly", -350, proration=True),
            _invoice_line("price_choir_early_monthly", 1000, proration=True),
        ],
        # Older API versions put the flag on the line itself.
        [
            {"amount": -350, "price": {"id": "price_solo_monthly"}, "proration": True},
            {"amount": 1999, "price": {"id": "price_choir_early_monthly"}, "proration": False},
        ],
    ],
)
def test_upgrade_invoice_grants_the_new_plan_not_the_credit_line(lines):
    uid = "switch-upgrade-invoice"
    _paid_user(uid, plan_key="solo_monthly")

    handle_event(_upgrade_invoice_event("evt_upgrade_lines", uid, lines, _MID_MONTH))

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "choir_early_monthly"
    assert user["credits"]["balance"] == 120
    assert user["credits"]["monthlyAllowance"] == 120


def _upgrade_subscription_event(event_id: str, uid: str) -> dict:
    subscription = _switch_subscription(
        "price_choir_early_monthly",
        billing_cycle_anchor=_ts(_MID_MONTH),
        current_period_start=_ts(_MID_MONTH),
        current_period_end=_ts(datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)),
    )
    subscription["metadata"] = {"firebaseUserId": uid}
    return {"id": event_id, "type": "customer.subscription.updated", "data": {"object": subscription}}


@pytest.mark.parametrize("invoice_first", [True, False])
def test_upgrade_ends_with_a_new_anchor_whichever_webhook_comes_first(monkeypatch, invoice_first):
    uid = f"switch-order-{invoice_first}"
    _paid_user(uid, plan_key="solo_monthly")

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _MID_MONTH if tz is not None else _MID_MONTH.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    invoice = _upgrade_invoice_event(
        f"evt_order_invoice_{invoice_first}",
        uid,
        [
            _invoice_line("price_solo_monthly", -350, proration=True),
            _invoice_line("price_choir_early_monthly", 1999, proration=False),
        ],
        _MID_MONTH,
    )
    subscription = _upgrade_subscription_event(f"evt_order_sub_{invoice_first}", uid)
    for event in ([invoice, subscription] if invoice_first else [subscription, invoice]):
        handle_event(event)

    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "choir_early_monthly"
    assert user["billing"]["creditRefreshAnchor"] == _MID_MONTH
    assert user["billing"]["nextCreditRefreshAt"] == datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
    assert user["credits"]["balance"] == 120


def _downgrade_schedule(
    status: str = "active",
    schedule_id: str = "sub_sched_123",
    *,
    started_at: datetime = _T0,
    change_at: datetime = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
) -> dict:
    return {
        "id": schedule_id,
        "object": "subscription_schedule",
        "customer": "cus_switch_123",
        "subscription": "sub_switch_123",
        "status": status,
        "phases": [
            {
                "start_date": _ts(started_at),
                "end_date": _ts(change_at),
                "items": [{"price": "price_max_early_monthly", "quantity": 1}],
            },
            {
                "start_date": _ts(change_at),
                "end_date": _ts(change_at + timedelta(days=31)),
                "items": [{"price": "price_choir_early_monthly", "quantity": 1}],
            },
        ],
    }


def test_scheduled_change_is_the_next_phase_with_a_different_price():
    change = scheduled_change_from_schedule(_downgrade_schedule(), get_billing_config(), now=_MID_MONTH)

    assert change == {
        "planKey": "choir_early_monthly",
        "at": datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
        "scheduleId": "sub_sched_123",
    }


@pytest.mark.parametrize("status", ["released", "canceled", "completed"])
def test_ended_schedule_books_nothing(status):
    assert scheduled_change_from_schedule(_downgrade_schedule(status), get_billing_config(), now=_MID_MONTH) is None


def test_schedule_past_its_change_books_nothing():
    after_change = datetime(2027, 1, 2, tzinfo=timezone.utc)
    assert scheduled_change_from_schedule(_downgrade_schedule(), get_billing_config(), now=after_change) is None


def _live_schedule(status: str = "active", schedule_id: str = "sub_sched_123") -> dict:
    """A booked downgrade around the real clock, for code that reads datetime.now."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return _downgrade_schedule(
        status, schedule_id, started_at=now - timedelta(days=10), change_at=now + timedelta(days=20)
    )


def _schedule_event(event_id: str, event_type: str, schedule: dict) -> dict:
    return {"id": event_id, "type": event_type, "data": {"object": schedule}}


def _stored_change(uid: str):
    user = get_firestore_client().collection("users").document(uid).get().to_dict() or {}
    return (user.get("billing") or {}).get("scheduledChange")


def test_schedule_webhooks_store_and_clear_the_booked_change():
    uid = "switch-schedule-events"
    _paid_user(uid, plan_key="max_early_monthly")

    handle_event(_schedule_event("evt_sched_created", "subscription_schedule.created", _live_schedule()))
    assert _stored_change(uid)["planKey"] == "choir_early_monthly"

    handle_event(_schedule_event("evt_sched_released", "subscription_schedule.released", _live_schedule("released")))
    assert _stored_change(uid) is None


def test_an_older_schedule_ending_leaves_the_newer_booking():
    uid = "switch-schedule-order"
    _paid_user(uid, plan_key="max_early_monthly")

    handle_event(_schedule_event("evt_sched_new", "subscription_schedule.created", _live_schedule(schedule_id="sub_sched_new")))
    handle_event(
        _schedule_event(
            "evt_sched_old_released",
            "subscription_schedule.released",
            _live_schedule("released", schedule_id="sub_sched_old"),
        )
    )

    assert _stored_change(uid)["scheduleId"] == "sub_sched_new"


def test_undo_releases_the_schedule_and_clears_the_booking():
    uid = "switch-undo"
    _paid_user(uid, plan_key="max_early_monthly")
    handle_event(_schedule_event("evt_sched_undo", "subscription_schedule.created", _live_schedule()))
    fake_stripe = _switch_client(_switch_subscription("price_max_early_monthly", schedule="sub_sched_123"))

    result = cancel_scheduled_change(uid, config=get_billing_config(), stripe_client=fake_stripe)

    assert result == {"released": True}
    assert fake_stripe.released_schedules == ["sub_sched_123"]
    assert _stored_change(uid) is None


def test_subscription_sync_stores_and_clears_the_booked_change():
    uid = "switch-sync"
    _paid_user(uid, plan_key="max_early_monthly")
    fake_stripe = _switch_client(_switch_subscription("price_max_early_monthly", schedule="sub_sched_123"))
    fake_stripe.schedule_payload = _live_schedule()

    sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)
    assert _stored_change(uid)["planKey"] == "choir_early_monthly"

    fake_stripe.subscription_list_payload = [_switch_subscription("price_max_early_monthly")]
    sync_current_subscription(uid, config=get_billing_config(), stripe_client=fake_stripe)
    assert _stored_change(uid) is None


# --- Credit refresh job with Max and plan changes ---


@pytest.mark.parametrize(
    ("plan_key", "family", "allowance"),
    [("solo_annual", "solo", 30), ("choir_early_annual", "choir", 120), ("max_early_annual", "max", 400)],
)
def test_annual_monthly_refresh_grants_the_plans_allowance(plan_key, family, allowance):
    uid = f"refresh-annual-{family}"
    get_or_create_credits(uid, f"{uid}@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "activePlanKey": plan_key,
                "family": family,
                "billingInterval": "year",
                "stripeSubscriptionStatus": "active",
                "currentPeriodEnd": now + timedelta(days=300),
                "creditRefreshAnchor": now - timedelta(days=31),
                "nextCreditRefreshAt": now - timedelta(minutes=1),
            },
            "credits": {"balance": 3, "reserved": 0, "monthlyAllowance": allowance},
        },
        merge=True,
    )

    assert apply_due_refresh(uid, now=now) == "applied"

    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == allowance
    assert user["credits"]["lastGrantType"] == "grant_paid_annual_monthly_refresh"


def test_max_monthly_refresh_grants_400_only_for_a_new_paid_invoice():
    uid = "refresh-max-monthly"
    get_or_create_credits(uid, f"{uid}@example.com")
    db = get_firestore_client()
    now = datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
    billing = {
        "activePlanKey": "max_early_monthly",
        "family": "max",
        "billingInterval": "month",
        "stripeSubscriptionStatus": "active",
        "creditRefreshAnchor": now - timedelta(days=30),
        "nextCreditRefreshAt": now - timedelta(minutes=1),
        "latestInvoiceId": "in_max_old",
        "latestInvoicePaidAt": now - timedelta(days=30),
        "lastCreditRefreshAt": now - timedelta(days=30),
    }
    credits = {"balance": 5, "reserved": 0, "monthlyAllowance": 400, "lastGrantInvoiceId": "in_max_old"}
    db.collection("users").document(uid).set({"billing": billing, "credits": credits}, merge=True)

    assert apply_due_refresh(uid, now=now) == "waiting_for_invoice"

    db.collection("users").document(uid).set(
        {"billing": {"latestInvoiceId": "in_max_new", "latestInvoicePaidAt": now - timedelta(minutes=5)}}, merge=True
    )
    assert apply_due_refresh(uid, now=now) == "applied"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 400


def test_upgrade_paid_while_credits_are_reserved_grants_once_they_are_released(monkeypatch):
    uid = "refresh-upgrade-reserved"
    _paid_user(uid, plan_key="choir_early_monthly")
    db = get_firestore_client()
    db.collection("users").document(uid).set({"credits": {"reserved": 2}}, merge=True)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _MID_MONTH if tz is not None else _MID_MONTH.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    handle_event(
        _upgrade_invoice_event(
            "evt_reserved_upgrade_invoice",
            uid,
            [_invoice_line("price_max_early_monthly", 3999, proration=False)],
            _MID_MONTH,
        )
    )
    upgraded = _upgrade_subscription_event("evt_reserved_upgrade_sub", uid)
    upgraded["data"]["object"]["items"]["data"][0]["price"]["id"] = "price_max_early_monthly"
    handle_event(upgraded)

    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["billing"]["activePlanKey"] == "max_early_monthly"
    assert user["credits"]["balance"] != 400  # deferred: a render holds credits

    db.collection("users").document(uid).set({"credits": {"reserved": 0}}, merge=True)
    assert apply_due_refresh(uid, now=_MID_MONTH + timedelta(minutes=1)) == "applied"
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["credits"]["balance"] == 400


def test_booked_downgrade_from_max_annual_keeps_400_until_the_year_ends(monkeypatch):
    uid = "refresh-max-annual-downgrade"
    _paid_user(uid, plan_key="max_early_annual")
    db = get_firestore_client()
    year_start = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    year_end = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
    db.collection("users").document(uid).set(
        {
            "billing": {
                "family": "max",
                "billingInterval": "year",
                "currentPeriodEnd": year_end,
                "creditRefreshAnchor": year_start,
                "nextCreditRefreshAt": datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
                "scheduledChange": {"planKey": "choir_early_monthly", "at": year_end, "scheduleId": "sub_sched_x"},
            },
            "credits": {"balance": 7, "reserved": 0, "monthlyAllowance": 400},
        },
        merge=True,
    )

    # The last month of the Max year: still Max's 400.
    assert apply_due_refresh(uid, now=datetime(2026, 12, 15, 12, 1, tzinfo=timezone.utc)) == "applied"
    assert (db.collection("users").document(uid).get().to_dict() or {})["credits"]["balance"] == 400

    # At the year end the schedule switches to Pro monthly and the renewal invoice is paid.
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return year_end if tz is not None else year_end.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    switched = _switch_subscription(
        "price_choir_early_monthly",
        billing_cycle_anchor=_ts(year_end),
        current_period_start=_ts(year_end),
        current_period_end=_ts(datetime(2027, 2, 15, 12, 0, tzinfo=timezone.utc)),
    )
    switched["metadata"] = {"firebaseUserId": uid}
    handle_event({"id": "evt_downgrade_sub", "type": "customer.subscription.updated", "data": {"object": switched}})
    handle_event(
        _upgrade_invoice_event(
            "evt_downgrade_invoice", uid, [_invoice_line("price_choir_early_monthly", 1999, proration=False)], year_end
        )
    )

    user = db.collection("users").document(uid).get().to_dict() or {}
    assert (user["billing"]["activePlanKey"], user["billing"]["billingInterval"]) == ("choir_early_monthly", "month")
    assert user["credits"]["balance"] == 120
    assert user["billing"]["nextCreditRefreshAt"] == datetime(2027, 2, 15, 12, 0, tzinfo=timezone.utc)


def _sync_user(uid: str, billing: dict, credits: dict, monkeypatch, now: datetime) -> dict:
    get_or_create_credits(uid, f"{uid}@example.com")
    db = get_firestore_client()
    db.collection("users").document(uid).set({"billing": billing, "credits": credits}, merge=True)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr("src.backend.billing_store.datetime", FrozenDateTime)
    from src.backend.billing_store import sync_paid_subscription_state

    sync_paid_subscription_state(
        uid,
        plan_key="choir_early_monthly",
        stripe_subscription_id="sub_sync_due",
        stripe_subscription_status="active",
        current_period_start=now,
        current_period_end=now + timedelta(days=30),
        cancel_at_period_end=False,
        canceled_at=None,
        is_early_supporter=True,
        billing_cycle_anchor=now - timedelta(days=1),
    )
    return (db.collection("users").document(uid).get().to_dict() or {})["billing"]


@pytest.mark.parametrize(
    ("invoice_status", "last_grant", "keeps_due_date"),
    [
        ("paid", "in_old", True),  # paid, grant deferred: keep it due for the refresh job
        ("paid", "in_new", False),  # paid and granted: move on to the next anchor
        ("open", "in_old", False),  # failed renewal: nothing to grant, move on
    ],
)
def test_subscription_sync_keeps_a_due_refresh_only_while_a_paid_grant_waits(
    monkeypatch, invoice_status, last_grant, keeps_due_date
):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    due_at = now - timedelta(hours=2)
    billing = _sync_user(
        f"sync-due-{invoice_status}-{last_grant}",
        {"latestInvoiceId": "in_new", "latestInvoiceStatus": invoice_status, "nextCreditRefreshAt": due_at},
        {"lastGrantInvoiceId": last_grant, "reserved": 0},
        monkeypatch,
        now,
    )
    expected = due_at if keeps_due_date else datetime(2027, 1, 14, 12, 0, tzinfo=timezone.utc)
    assert billing["nextCreditRefreshAt"] == expected


# --- Annual sale coupon (Black Friday 2026) ---

_SALE_ENDS = datetime(2026, 12, 1, tzinfo=timezone.utc)
# Prices in cents as Stripe returns them, for the "does the change apply now?" rule.
_STRIPE_PRICES = {
    "price_solo_monthly": {"id": "price_solo_monthly", "unit_amount": 699, "recurring": {"interval": "month"}},
    "price_choir_early_monthly": {"id": "price_choir_early_monthly", "unit_amount": 1999, "recurring": {"interval": "month"}},
    "price_choir_early_annual": {"id": "price_choir_early_annual", "unit_amount": 19900, "recurring": {"interval": "year"}},
    "price_max_early_monthly": {"id": "price_max_early_monthly", "unit_amount": 3999, "recurring": {"interval": "month"}},
    "price_max_early_annual": {"id": "price_max_early_annual", "unit_amount": 39900, "recurring": {"interval": "year"}},
}


def _sale_config(**overrides):
    settings = {"annual_promo_coupon_id": "BF_TEST", "annual_promo_ends_at": _SALE_ENDS,
                "max_early_supporter_enabled": True, **overrides}
    return dataclasses.replace(get_billing_config(), **settings)


@pytest.mark.parametrize(
    ("plan_key", "now", "expected"),
    [
        ("choir_early_annual", datetime(2026, 11, 28, tzinfo=timezone.utc), "BF_TEST"),
        ("max_early_annual", datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc), "BF_TEST"),
        # Monthly plans and Solo are not in the sale.
        ("choir_early_monthly", datetime(2026, 11, 28, tzinfo=timezone.utc), None),
        ("max_early_monthly", datetime(2026, 11, 28, tzinfo=timezone.utc), None),
        ("solo_annual", datetime(2026, 11, 28, tzinfo=timezone.utc), None),
        # The sale ends at its end time.
        ("choir_early_annual", _SALE_ENDS, None),
    ],
)
def test_the_sale_coupon_is_for_pro_and_max_annual_until_the_sale_ends(plan_key, now, expected):
    config = _sale_config()
    assert annual_promo_coupon(get_plan(plan_key, config), config, now=now) == expected


def test_no_sale_without_a_coupon_or_an_end_time():
    config = get_billing_config()
    assert annual_promo_coupon(get_plan("choir_early_annual", config), config) is None
    no_end = dataclasses.replace(config, annual_promo_coupon_id="BF_TEST")
    assert annual_promo_coupon(get_plan("choir_early_annual", no_end), no_end) is None


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize(
    ("plan_key", "discounted"),
    [("choir_early_annual", True), ("max_early_annual", True), ("choir_early_monthly", False), ("solo_annual", False)],
)
def test_checkout_takes_the_sale_coupon_only_on_pro_and_max_annual(monkeypatch, embedded, plan_key, discounted):
    monkeypatch.setattr(billing_plans_module, "datetime", _FrozenSaleTime)
    uid = f"user-sale-checkout-{embedded}-{plan_key}"
    ensure_billing_state_for_login(uid, "sale@example.com")
    fake_stripe = _FakeStripeClient()
    create = create_embedded_subscription_checkout_session if embedded else create_checkout_session

    create(uid, "sale@example.com", plan_key, config=_sale_config(), stripe_client=fake_stripe)

    params = fake_stripe.created_checkout_sessions[-1]
    assert params.get("discounts") == ([{"coupon": "BF_TEST"}] if discounted else None)


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize(
    ("plan_key", "takes_code"),
    [
        ("solo_monthly", True),
        ("solo_annual", False),
        ("choir_early_monthly", False),
        ("choir_early_annual", False),
        ("max_early_monthly", False),
        ("max_early_annual", False),
    ],
)
def test_only_solo_monthly_checkout_has_a_promo_code_field(monkeypatch, embedded, plan_key, takes_code):
    # During the sale, so that the annual plans also prove a session never gets both settings.
    monkeypatch.setattr(billing_plans_module, "datetime", _FrozenSaleTime)
    uid = f"user-promo-code-{embedded}-{plan_key}"
    ensure_billing_state_for_login(uid, "promo@example.com")
    fake_stripe = _FakeStripeClient()
    create = create_embedded_subscription_checkout_session if embedded else create_checkout_session

    create(uid, "promo@example.com", plan_key, config=_sale_config(), stripe_client=fake_stripe)

    params = fake_stripe.created_checkout_sessions[-1]
    assert params.get("allow_promotion_codes") == (True if takes_code else None)
    assert not ("discounts" in params and "allow_promotion_codes" in params)


@pytest.mark.parametrize(
    ("current_price", "plan_key", "discounted"),
    [
        # The same plan moving to annual, and upgrades, apply now: the first annual invoice is discounted.
        ("price_choir_early_monthly", "choir_early_annual", True),
        ("price_max_early_monthly", "max_early_annual", True),
        ("price_solo_monthly", "max_early_annual", True),
        ("price_choir_early_annual", "max_early_annual", True),
        # A cheaper plan per month is booked for renewal: no coupon.
        ("price_max_early_monthly", "choir_early_annual", False),
        # Not an annual Pro or Max plan.
        ("price_choir_early_monthly", "max_early_monthly", False),
    ],
)
def test_plan_change_takes_the_sale_coupon_only_when_it_applies_now(monkeypatch, current_price, plan_key, discounted):
    monkeypatch.setattr(billing_plans_module, "datetime", _FrozenSaleTime)
    uid = f"switch-sale-{current_price}-{plan_key}"
    _paid_user(uid)
    subscription = _switch_subscription(current_price)
    subscription["items"]["data"][0]["price"] = _STRIPE_PRICES[current_price]
    fake_stripe = _switch_client(subscription)
    fake_stripe.prices = _STRIPE_PRICES

    create_plan_change_session(uid, plan_key, config=_sale_config(), stripe_client=fake_stripe)

    confirm = fake_stripe.created_portal_sessions[-1]["flow_data"]["subscription_update_confirm"]
    assert confirm.get("discounts") == ([{"coupon": "BF_TEST"}] if discounted else None)


def test_plan_change_after_the_sale_has_no_coupon():
    _paid_user("switch-after-sale")
    fake_stripe = _switch_client()
    fake_stripe.prices = _STRIPE_PRICES
    config = _sale_config(annual_promo_ends_at=datetime(2020, 1, 1, tzinfo=timezone.utc))

    create_plan_change_session("switch-after-sale", "choir_early_annual", config=config, stripe_client=fake_stripe)

    assert "discounts" not in fake_stripe.created_portal_sessions[-1]["flow_data"]["subscription_update_confirm"]


class _FrozenSaleTime(datetime):
    """Black Friday afternoon, during the sale."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 27, 15, 0, tzinfo=tz or timezone.utc)


# --- Credit Pack sale (Black Friday 2026): 40 credits a pack until the sale ends, then 30 ---


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 11, 28, tzinfo=timezone.utc), 40),
        (datetime(2026, 12, 4, 23, 59, tzinfo=timezone.utc), 40),
        (datetime(2026, 12, 5, tzinfo=timezone.utc), 30),
    ],
)
def test_a_credit_pack_holds_the_sale_amount_until_the_sale_ends(now, expected):
    config = dataclasses.replace(
        get_billing_config(),
        topup_pack_credit_amount=30,
        topup_promo_credit_amount=40,
        topup_promo_ends_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
    )
    assert topup_credits_per_pack(config, now=now) == expected


def test_without_a_sale_a_credit_pack_holds_the_usual_amount():
    config = dataclasses.replace(get_billing_config(), topup_pack_credit_amount=30)
    assert topup_credits_per_pack(config) == 30
    no_end = dataclasses.replace(config, topup_promo_credit_amount=40)
    assert topup_credits_per_pack(no_end) == 30


def test_a_checkout_started_in_the_sale_grants_the_sale_amount_even_after_it_ends():
    uid = "user-topup-sale"
    get_or_create_credits(uid, "topup-sale@example.com")
    fake_stripe = _FakeStripeClient()
    sale = dataclasses.replace(
        get_billing_config(),
        topup_pack_credit_amount=30,
        topup_promo_credit_amount=40,
        topup_promo_ends_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    create_topup_checkout_session(uid, "topup-sale@example.com", config=sale, stripe_client=fake_stripe)
    metadata = fake_stripe.created_checkout_sessions[0]["metadata"]
    assert metadata["creditAmount"] == "40"
    fake_stripe.line_items_payload = {"data": [{"quantity": 2, "price": {"id": "price_topup_15"}}]}
    ended = dataclasses.replace(sale, topup_promo_ends_at=datetime(2020, 1, 1, tzinfo=timezone.utc))

    handle_event(
        {
            "id": "evt_topup_sale_completed",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_sale",
                    "mode": "payment",
                    "status": "complete",
                    "payment_status": "paid",
                    "customer": "cus_test_123",
                    "client_reference_id": uid,
                    "payment_intent": "pi_topup_sale",
                    "amount_total": 2000,
                    "metadata": metadata,
                }
            },
        },
        config=ended,
        stripe_client=fake_stripe,
    )

    db = get_firestore_client()
    user = db.collection("users").document(uid).get().to_dict() or {}
    assert user["topupCredits"]["totalRemaining"] == 80
    pack = db.collection("topup_packs").document("topup_cs_test_sale_1").get().to_dict() or {}
    assert (pack["creditsGranted"], pack["priceCents"]) == (40, 1000)
    ledger = db.collection("credit_ledger").document("topup_grant_cs_test_sale_1").get().to_dict() or {}
    assert ledger["amount"] == 40
