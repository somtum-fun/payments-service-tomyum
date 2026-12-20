"""payments-service configuration — loaded from environment / .env."""
from __future__ import annotations

import os
import re
from typing import Mapping
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()

_IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _flag(name: str, default: str, env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return (src.get(name) or default).strip().lower() in {"1", "true", "yes"}


def _safe_ident(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _IDENT_RE.match(cleaned):
        raise ValueError(f"{field_name} must be a valid SQL identifier ([A-Za-z0-9_]+), got {value!r}")
    return cleaned


def resolve_backend_mode(raw_mode: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """Normalize BACKEND_MODE / PAYMENTS_BACKEND into 'tomyum' or 'bancho'."""
    src = os.environ if env is None else env
    mode = (raw_mode if raw_mode is not None else (src.get("BACKEND_MODE") or src.get("PAYMENTS_BACKEND") or "auto")).strip().lower()
    if mode in {"tomyum", "osu-web", "tomyum-oss"}:
        return "tomyum"
    if mode in {"bancho", "bancho.py"}:
        return "bancho"
    if mode == "auto":
        has_tomyum = any(
            (src.get(k) or "").strip()
            for k in (
                "OSU_WEB_INTERNAL_URL",
                "OSU_WEB_URL",
                "OSU_WEB_INTEROP_SECRET",
                "TOMYUM_STORE_HMAC_SECRET",
                "TOMYUM_STORE_SECRET",
                "SHARED_INTEROP_SECRET",
                "TOMYUM_ADMIN_URL",
            )
        ) or _flag("TOMYUM_DIRECT_DB_GRANT", "false", src)
        has_bancho = any((src.get(k) or "").strip() for k in ("BANCHO_INTERNAL_URL", "BANCHO_DB_NAME"))
        if has_tomyum and not has_bancho:
            return "tomyum"
        return "bancho"
    raise ValueError(
        f"BACKEND_MODE / PAYMENTS_BACKEND must be 'tomyum', 'osu-web', 'bancho', or 'auto', not {mode!r}"
    )


APP_HOST = os.environ.get("APP_HOST", "0.0.0.0")
APP_PORT = int(os.environ.get("APP_PORT", "8001"))

BACKEND_MODE = resolve_backend_mode()
IS_TOMYUM = BACKEND_MODE == "tomyum"
# Backward-compatible aliases used across older deployments/routes:
IS_OSU_WEB = IS_TOMYUM
IS_BANCHO = BACKEND_MODE == "bancho"
BACKEND = "osu-web" if IS_TOMYUM else "bancho"

# MySQL connection: holds donation_transactions (and bancho.py tables when sharing DB_NAME).
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "payments")
DB_PASS = quote(os.environ.get("DB_PASS", ""))
DB_NAME = _safe_ident(os.environ.get("DB_NAME") or ("payments" if IS_TOMYUM else "bancho"), "DB_NAME")
DB_DSN = f"mysql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

# TomYum-OSS + osu-web-tomyum configuration (BACKEND_MODE=tomyum / PAYMENTS_BACKEND=osu-web).
OSU_WEB_INTERNAL_URL = (
    os.environ.get("OSU_WEB_INTERNAL_URL") or os.environ.get("OSU_WEB_URL") or ""
).strip().rstrip("/")
OSU_WEB_URL = OSU_WEB_INTERNAL_URL

_shared_tomyum_secret = (
    os.environ.get("OSU_WEB_INTEROP_SECRET")
    or os.environ.get("TOMYUM_STORE_HMAC_SECRET")
    or os.environ.get("TOMYUM_STORE_SECRET")
    or os.environ.get("SHARED_INTEROP_SECRET")
    or ""
).strip()
OSU_WEB_INTEROP_SECRET = (os.environ.get("OSU_WEB_INTEROP_SECRET") or _shared_tomyum_secret).strip()
TOMYUM_STORE_HMAC_SECRET = (
    os.environ.get("TOMYUM_STORE_HMAC_SECRET")
    or os.environ.get("TOMYUM_STORE_SECRET")
    or OSU_WEB_INTEROP_SECRET
).strip()
OSU_WEB_DB_NAME = _safe_ident(os.environ.get("OSU_WEB_DB_NAME") or "osu", "OSU_WEB_DB_NAME")
TOMYUM_DIRECT_DB_GRANT = _flag("TOMYUM_DIRECT_DB_GRANT", "false")
TOMYUM_ADMIN_URL = (os.environ.get("TOMYUM_ADMIN_URL") or "").strip().rstrip("/")

# bancho.py configuration (BACKEND_MODE=bancho).
BANCHO_DB_NAME = _safe_ident(os.environ.get("BANCHO_DB_NAME") or DB_NAME, "BANCHO_DB_NAME")
# Default 4 (1 << 2). For osuAkatsuki/bancho.py set 16 (SUPPORTER = 1 << 4) or 48 (SUPPORTER | PREMIUM).
BANCHO_SUPPORTER_PRIV_BIT = int(os.environ.get("BANCHO_SUPPORTER_PRIV_BIT") or "4")
# Default 24576 = (1 << 13) | (1 << 14) = Privileges.ADMINISTRATOR | Privileges.DEVELOPER in bancho.py.
BANCHO_ADMIN_PRIV_MASK = int(os.environ.get("BANCHO_ADMIN_PRIV_MASK") or str((1 << 13) | (1 << 14)))
BANCHO_ALLOW_UNAUTHENTICATED_DONATE = _flag("BANCHO_ALLOW_UNAUTHENTICATED_DONATE", "false")
BANCHO_POST_PAYMENT_WEBHOOK_URL = (os.environ.get("BANCHO_POST_PAYMENT_WEBHOOK_URL") or "").strip()

# Optional legacy internal grant endpoint on custom patched bancho.py forks.
BANCHO_INTERNAL_TOKEN = (os.environ.get("BANCHO_INTERNAL_TOKEN") or "").strip()
BANCHO_INTERNAL_URL = (os.environ.get("BANCHO_INTERNAL_URL") or "").strip().rstrip("/")
BANCHO_GRANT_VIA_INTERNAL_API = _flag("BANCHO_GRANT_VIA_INTERNAL_API", "false")

# Inbound bearer token for Discord bot staff commands (/admin/donations/*).
BOT_API_TOKEN = (os.environ.get("BOT_API_TOKEN") or "").strip()

DOMAIN = (os.environ.get("DOMAIN") or "example.com").strip()
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
SUPPORT_URL = (os.environ.get("SUPPORT_URL") or f"https://{DOMAIN}/support").strip()

# TrueMoney Wallet Angpao vouchers
TRUEMONEY_ENABLED = _flag("TRUEMONEY_ENABLED", "false")
TRUEMONEY_PHONE = (os.environ.get("TRUEMONEY_PHONE") or "").strip()

# PromptPay slip upload + staff review
PROMPTPAY_ENABLED = _flag("PROMPTPAY_ENABLED", "true")
PROMPTPAY_SLIP_MAX_BYTES = int(os.environ.get("PROMPTPAY_SLIP_MAX_BYTES") or 5 * 1024 * 1024)

# Direct donation rate: supporter days per 1 THB
DONATION_DAYS_PER_THB = float(os.environ.get("DONATION_DAYS_PER_THB") or 1.8)

# Discord webhooks (optional)
DISCORD_DONATION_WEBHOOK = (os.environ.get("DISCORD_DONATION_WEBHOOK") or "").strip()
DISCORD_AUDIT_LOG_WEBHOOK = (os.environ.get("DISCORD_AUDIT_LOG_WEBHOOK") or "").strip()

# Stripe Checkout + webhooks
STRIPE_SECRET_KEY = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
STRIPE_WEBHOOK_SECRET = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()
STRIPE_ENABLED = bool(STRIPE_SECRET_KEY)
STRIPE_CURRENCY = (os.environ.get("STRIPE_CURRENCY") or "thb").strip().lower()
STRIPE_THB_TO_USD_RATE = float(os.environ.get("STRIPE_THB_TO_USD_RATE") or 0.028)

# Direct on-chain TON & USDT (TON Jetton) self-custody payments (0% gateway fee).
TON_WALLET_ADDRESS = (os.environ.get("TON_WALLET_ADDRESS") or "").strip()
TON_ENABLED = _flag("TON_ENABLED", "true" if TON_WALLET_ADDRESS else "false") and bool(TON_WALLET_ADDRESS)
TONCENTER_API_URL = (os.environ.get("TONCENTER_API_URL") or "https://toncenter.com/api/v3").rstrip("/")
TONCENTER_API_KEY = (os.environ.get("TONCENTER_API_KEY") or "").strip()
TON_QUOTE_TTL_SECONDS = max(300, int(os.environ.get("TON_QUOTE_TTL_SECONDS") or "1800"))
TON_STORE_MEMO_PREFIX = (os.environ.get("TON_STORE_MEMO_PREFIX") or "ST").strip().upper()
TON_DONATE_MEMO_PREFIX = (os.environ.get("TON_DONATE_MEMO_PREFIX") or "SD").strip().upper()


def validate_runtime_settings() -> None:
    """Validate backend-specific credentials at service startup."""
    if IS_TOMYUM and not TOMYUM_DIRECT_DB_GRANT:
        if not OSU_WEB_INTERNAL_URL or not (OSU_WEB_INTEROP_SECRET or TOMYUM_STORE_HMAC_SECRET):
            raise ValueError(
                "BACKEND_MODE=tomyum requires OSU_WEB_URL (or OSU_WEB_INTERNAL_URL) and "
                "TOMYUM_STORE_HMAC_SECRET (or OSU_WEB_INTEROP_SECRET), unless TOMYUM_DIRECT_DB_GRANT=true."
            )
    if IS_BANCHO and BANCHO_GRANT_VIA_INTERNAL_API:
        if not (BANCHO_INTERNAL_URL and BANCHO_INTERNAL_TOKEN):
            raise ValueError(
                "BANCHO_GRANT_VIA_INTERNAL_API=true requires BANCHO_INTERNAL_URL and BANCHO_INTERNAL_TOKEN."
            )
