from __future__ import annotations

"""Stripe Checkout session creation flow."""

from typing import Any

from src.backend.billing_config import BillingConfig, get_billing_config, get_stripe_v1_client
from src.backend.billing_plans import annual_promo_coupon, get_plan, is_selectable_paid_plan
from src.backend.billing_store import (
    get_billing_state,
    has_active_paid_entitlement,
    persist_checkout_session,
    upsert_stripe_customer_id,
)
from src.backend.billing_types import BillingHttpError, PlanKey


def create_checkout_session(
    uid: str,
    email: str,
    plan_key: PlanKey,
    *,
    config: BillingConfig | None = None,
    stripe_client: Any | None = None,
) -> str:
    billing_config = config or get_billing_config()
    if not is_selectable_paid_plan(plan_key, billing_config):
        raise BillingHttpError(400, "Invalid paid plan.")

    billing = get_billing_state(uid)
    if has_active_paid_entitlement(billing):
        raise BillingHttpError(409, "Active paid subscription already exists.")

    raw_client = stripe_client or get_stripe_v1_client()
    client = getattr(raw_client, "v1", None) or raw_client
    stripe_customer_id = billing.get("stripeCustomerId")
    if not stripe_customer_id:
        customer = client.customers.create(
            params={
                "email": email or None,
                "metadata": {
                    "firebaseUserId": uid,
                    "environment": "app",
                },
            },
        )
        stripe_customer_id = customer.id
        upsert_stripe_customer_id(uid, stripe_customer_id)

    plan = get_plan(plan_key, billing_config)
    session = client.checkout.sessions.create(
        params={
            "mode": "subscription",
            "customer": stripe_customer_id,
            "line_items": [
                {
                    "price": plan.stripe_price_id,
                    "quantity": 1,
                }
            ],
            "success_url": billing_config.checkout_success_url,
            "cancel_url": billing_config.checkout_cancel_url,
            "client_reference_id": uid,
            "metadata": {
                "firebaseUserId": uid,
                "planKey": plan_key,
            },
            **_promo_discounts(plan, billing_config),
        },
    )
    persist_checkout_session(
        uid,
        stripe_customer_id=stripe_customer_id,
        checkout_session_id=session.id,
    )
    return str(session.url)


def create_embedded_subscription_checkout_session(
    uid: str,
    email: str,
    plan_key: PlanKey,
    *,
    config: BillingConfig | None = None,
    stripe_client: Any | None = None,
) -> dict[str, str]:
    billing_config = config or get_billing_config()
    if not is_selectable_paid_plan(plan_key, billing_config):
        raise BillingHttpError(400, "Invalid paid plan.")

    billing = get_billing_state(uid)
    if has_active_paid_entitlement(billing):
        raise BillingHttpError(409, "Active paid subscription already exists.")

    raw_client = stripe_client or get_stripe_v1_client()
    client = getattr(raw_client, "v1", None) or raw_client
    stripe_customer_id = billing.get("stripeCustomerId")
    if not stripe_customer_id:
        customer = client.customers.create(
            params={
                "email": email or None,
                "metadata": {
                    "firebaseUserId": uid,
                    "environment": "app",
                },
            },
        )
        stripe_customer_id = customer.id
        upsert_stripe_customer_id(uid, stripe_customer_id)

    plan = get_plan(plan_key, billing_config)
    session = client.checkout.sessions.create(
        params={
            "ui_mode": "embedded_page",
            "redirect_on_completion": "never",
            "mode": "subscription",
            "customer": stripe_customer_id,
            "line_items": [
                {
                    "price": plan.stripe_price_id,
                    "quantity": 1,
                }
            ],
            "client_reference_id": uid,
            "metadata": {
                "firebaseUserId": uid,
                "planKey": plan_key,
                "checkoutUiMode": "embedded",
            },
            **_promo_discounts(plan, billing_config),
        },
    )
    client_secret = _object_get(session, "client_secret")
    if not client_secret:
        raise BillingHttpError(503, "Embedded checkout session is missing its client secret.")
    persist_checkout_session(
        uid,
        stripe_customer_id=stripe_customer_id,
        checkout_session_id=session.id,
    )
    return {
        "checkoutSessionId": str(session.id),
        "clientSecret": str(client_secret),
        "checkoutType": "subscription",
    }


def _object_get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _promo_discounts(plan: Any, config: BillingConfig) -> dict[str, Any]:
    """Stripe's discount settings for a checkout.

    A Pro or Max annual plan takes the sale coupon, if on sale. Solo monthly shows a field where the
    buyer types a promo code. Stripe refuses both settings on one session, so a plan gets one or none.
    """
    coupon = annual_promo_coupon(plan, config)
    if coupon:
        return {"discounts": [{"coupon": coupon}]}
    if plan.key == "solo_monthly":
        return {"allow_promotion_codes": True}
    return {}
