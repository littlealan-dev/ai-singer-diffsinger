from __future__ import annotations

"""Environment-backed Stripe billing configuration."""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import os
from pathlib import Path

from src.backend.secret_manager import read_secret


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_datetime(name: str) -> datetime | None:
    """An ISO 8601 time, e.g. 2026-12-01T00:00:00Z; a time without a zone is UTC."""
    value = (os.getenv(name) or "").strip()
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return int(value)


def _optional_env(name: str, default: str = "") -> str:
    value = os.getenv(name, default).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    return value


@dataclass(frozen=True)
class BillingConfig:
    stripe_secret_key: str
    stripe_webhook_secret: str
    stripe_product_solo: str
    stripe_product_choir: str
    stripe_price_solo_monthly: str
    stripe_price_solo_annual: str
    stripe_price_choir_early_monthly: str
    stripe_price_choir_early_annual: str
    stripe_price_choir_monthly: str
    stripe_price_choir_annual: str
    # Max is optional, so an env without Stripe's Max product and prices still starts.
    stripe_product_max: str
    stripe_price_max_early_monthly: str
    stripe_price_max_early_annual: str
    stripe_product_topup: str
    stripe_price_topup_15: str
    topup_success_url: str
    topup_cancel_url: str
    topup_pack_expiry_days: int
    topup_pack_credit_amount: int
    topup_max_active_packs: int
    topup_checkout_hold_ttl_minutes: int
    choir_early_supporter_enabled: bool
    max_early_supporter_enabled: bool
    checkout_success_url: str
    checkout_cancel_url: str
    portal_return_url: str
    portal_configuration_id: str
    stripe_api_version: str
    # A sale on the Pro and Max annual plans: a Stripe coupon applied until ends_at (spec: Black
    # Friday 2026). Without both, there is no sale.
    annual_promo_coupon_id: str = ""
    annual_promo_ends_at: datetime | None = None
    # A sale on the Credit Pack: this many credits per pack instead of topup_pack_credit_amount,
    # for checkouts started before topup_promo_ends_at.
    topup_promo_credit_amount: int = 0
    topup_promo_ends_at: datetime | None = None


@dataclass(frozen=True)
class BillingRefreshConfig:
    schedule: str
    max_due_users: int
    timeout_seconds: int
    metrics_enabled: bool
    service_account: str


@dataclass(frozen=True)
class _BillingSecretSettings:
    app_env: str
    project_id: str | None


def _app_env() -> str:
    return os.getenv("APP_ENV") or os.getenv("ENV") or "dev"


def _project_id() -> str | None:
    for key in ("GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "PROJECT_ID"):
        value = os.getenv(key)
        if value:
            return value
    return None


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    if not value:
        raise ValueError(f"Missing required billing env var: {name}")
    return value


def _required_refresh_service_account() -> str:
    value = os.getenv("BILLING_REFRESH_SERVICE_ACCOUNT", "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    if value:
        return value

    # Firebase CLI runs Python discovery with ADMIN_PORT and omits user dotenv
    # values. The deploy script temporarily supplies the project dotenv file.
    project_id = os.getenv("GCLOUD_PROJECT", "").strip()
    if os.getenv("ADMIN_PORT") and project_id:
        env_file = Path.cwd() / f".env.{project_id}"
        try:
            with env_file.open(encoding="utf-8") as handle:
                for line in handle:
                    key, separator, raw_value = line.rstrip("\n").partition("=")
                    if separator and key.strip() == "BILLING_REFRESH_SERVICE_ACCOUNT":
                        value = raw_value.strip().strip("'\"")
                        if value:
                            return value
        except OSError:
            pass

    raise ValueError("Missing required billing env var: BILLING_REFRESH_SERVICE_ACCOUNT")


def _load_secret_value(
    *,
    settings: _BillingSecretSettings,
    direct_env_name: str,
    secret_env_name: str,
    secret_version_env_name: str,
    default_secret_name: str,
) -> str:
    app_env = settings.app_env.lower()
    direct_value = os.getenv(direct_env_name, "").strip()
    if app_env in {"dev", "development", "local", "test"}:
        if direct_value:
            return direct_value
        raise ValueError(f"Missing required local billing env var: {direct_env_name}")

    secret_name = os.getenv(secret_env_name, default_secret_name).strip()
    secret_version = os.getenv(secret_version_env_name, "latest").strip() or "latest"
    if not secret_name:
        raise ValueError(f"Missing required billing secret name env var: {secret_env_name}")
    return read_secret(settings, secret_name, secret_version).strip()


def topup_max_active_packs() -> int:
    return _env_int("TOPUP_MAX_ACTIVE_PACKS", 5)


@lru_cache(maxsize=1)
def get_billing_config() -> BillingConfig:
    settings = _BillingSecretSettings(app_env=_app_env(), project_id=_project_id())
    return BillingConfig(
        stripe_secret_key=_load_secret_value(
            settings=settings,
            direct_env_name="STRIPE_SECRET_KEY",
            secret_env_name="STRIPE_SECRET_KEY_SECRET",
            secret_version_env_name="STRIPE_SECRET_KEY_SECRET_VERSION",
            default_secret_name="STRIPE_SECRET_KEY",
        ),
        stripe_webhook_secret=_load_secret_value(
            settings=settings,
            direct_env_name="STRIPE_WEBHOOK_SECRET",
            secret_env_name="STRIPE_WEBHOOK_SECRET_SECRET",
            secret_version_env_name="STRIPE_WEBHOOK_SECRET_SECRET_VERSION",
            default_secret_name="STRIPE_WEBHOOK_SECRET",
        ),
        stripe_product_solo=_required_env("STRIPE_PRODUCT_SOLO"),
        stripe_product_choir=_required_env("STRIPE_PRODUCT_CHOIR"),
        stripe_price_solo_monthly=_required_env("STRIPE_PRICE_SOLO_MONTHLY"),
        stripe_price_solo_annual=_required_env("STRIPE_PRICE_SOLO_ANNUAL"),
        stripe_price_choir_early_monthly=_required_env("STRIPE_PRICE_CHOIR_EARLY_MONTHLY"),
        stripe_price_choir_early_annual=_required_env("STRIPE_PRICE_CHOIR_EARLY_ANNUAL"),
        stripe_price_choir_monthly=_required_env("STRIPE_PRICE_CHOIR_MONTHLY"),
        stripe_price_choir_annual=_required_env("STRIPE_PRICE_CHOIR_ANNUAL"),
        stripe_product_max=_optional_env("STRIPE_PRODUCT_MAX"),
        stripe_price_max_early_monthly=_optional_env("STRIPE_PRICE_MAX_EARLY_MONTHLY"),
        stripe_price_max_early_annual=_optional_env("STRIPE_PRICE_MAX_EARLY_ANNUAL"),
        stripe_product_topup=_optional_env("STRIPE_PRODUCT_TOPUP"),
        stripe_price_topup_15=_optional_env("STRIPE_PRICE_TOPUP_15"),
        topup_success_url=_optional_env("STRIPE_TOPUP_SUCCESS_URL") or _required_env("STRIPE_CHECKOUT_SUCCESS_URL"),
        topup_cancel_url=_optional_env("STRIPE_TOPUP_CANCEL_URL") or _required_env("STRIPE_CHECKOUT_CANCEL_URL"),
        topup_pack_expiry_days=_env_int("TOPUP_PACK_EXPIRY_DAYS", 180),
        topup_pack_credit_amount=_env_int("TOPUP_PACK_CREDIT_AMOUNT", 30),
        topup_max_active_packs=topup_max_active_packs(),
        topup_checkout_hold_ttl_minutes=_env_int("TOPUP_CHECKOUT_HOLD_TTL_MINUTES", 30),
        choir_early_supporter_enabled=_env_bool("CHOIR_EARLY_SUPPORTER_ENABLED", False),
        max_early_supporter_enabled=_env_bool("MAX_EARLY_SUPPORTER_ENABLED", False),
        checkout_success_url=_required_env("STRIPE_CHECKOUT_SUCCESS_URL"),
        checkout_cancel_url=_required_env("STRIPE_CHECKOUT_CANCEL_URL"),
        portal_return_url=_required_env("STRIPE_PORTAL_RETURN_URL"),
        portal_configuration_id=_required_env("STRIPE_PORTAL_CONFIGURATION_ID"),
        stripe_api_version=os.getenv("STRIPE_API_VERSION", "2026-11-18.endive").strip(),
        annual_promo_coupon_id=_optional_env("ANNUAL_PROMO_COUPON_ID"),
        annual_promo_ends_at=_env_datetime("ANNUAL_PROMO_ENDS_AT"),
        topup_promo_credit_amount=_env_int("TOPUP_PROMO_CREDIT_AMOUNT", 0),
        topup_promo_ends_at=_env_datetime("TOPUP_PROMO_ENDS_AT"),
    )


@lru_cache(maxsize=1)
def get_billing_refresh_config() -> BillingRefreshConfig:
    max_due_users = _env_int("BILLING_REFRESH_MAX_DUE_USERS", 300)
    if max_due_users < 1 or max_due_users > 1000:
        raise ValueError("BILLING_REFRESH_MAX_DUE_USERS must be between 1 and 1000.")
    timeout_seconds = _env_int("BILLING_REFRESH_TIMEOUT_SECONDS", 300)
    if timeout_seconds < 30 or timeout_seconds > 540:
        raise ValueError("BILLING_REFRESH_TIMEOUT_SECONDS must be between 30 and 540.")
    return BillingRefreshConfig(
        schedule=os.getenv("BILLING_REFRESH_SCHEDULE", "every 2 hours").strip() or "every 2 hours",
        max_due_users=max_due_users,
        timeout_seconds=timeout_seconds,
        metrics_enabled=_env_bool("BILLING_REFRESH_METRICS_ENABLED", True),
        service_account=_required_refresh_service_account(),
    )


@lru_cache(maxsize=1)
def get_stripe_client():
    config = get_billing_config()
    import stripe

    stripe.api_key = config.stripe_secret_key
    if hasattr(stripe, "api_version"):
        stripe.api_version = config.stripe_api_version
    if hasattr(stripe, "StripeClient"):
        # Without stripe_version the client sends the SDK's own pinned version, whatever
        # STRIPE_API_VERSION says, so the API version would move with every SDK upgrade.
        return stripe.StripeClient(config.stripe_secret_key, stripe_version=config.stripe_api_version)
    return stripe


def get_stripe_v1_client():
    client = get_stripe_client()
    v1 = getattr(client, "v1", None)
    return v1 or client
