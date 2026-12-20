"""Authentication & request-signing helpers for both TomYum-OSS (osu-web) and bancho.py.

Supported authentication mechanisms:
- TomYum-OSS / osu-web-tomyum (`BACKEND_MODE=tomyum`):
  1. HMAC-SHA256 signed store/interop requests (`X-TomYum-Signature` / `X-Store-Signature`,
     optionally with `X-TomYum-Timestamp` replay protection) using `TOMYUM_STORE_HMAC_SECRET`.
  2. Shared interop token (`X-Internal-Token` matching `TOMYUM_STORE_HMAC_SECRET` or
     `OSU_WEB_INTEROP_SECRET`) + `X-User-Id` (100% compatible with `osu-web-tomyum`).
  3. Direct player credentials (`Authorization: Basic` or `X-Username` + `X-Password`) verified
     against `phpbb_users.user_password` bcrypt for direct `/donate/*` calls.
- bancho.py (`BACKEND_MODE=bancho`):
  1. Session cookie (`session` / `osu_session`) or `Authorization: Bearer <session_token>`
     against `bancho.py`'s `sessions` table.
  2. Direct player credentials (`Authorization: Basic` or `X-Username` + `X-Password`) verified
     against `bancho.py` `users.pw_bcrypt` via `bcrypt(md5(password))`.
  3. Trusted frontend proxy (`X-Internal-Token` matching `BANCHO_INTERNAL_TOKEN` + `X-User-Id`).
  4. Optional unauthenticated public username/user_id donations when
     `BANCHO_ALLOW_UNAUTHENTICATED_DONATE=true`.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time

import orjson
from fastapi import Header, HTTPException, status
from starlette.requests import Request

from app import settings, users
from app.database import database


def compute_store_hmac(secret: str, body: bytes, timestamp: int | str | None = None) -> str:
    """Compute HMAC-SHA256 hex digest over `{timestamp}.{body}` (or raw `body` if no timestamp)."""
    payload = f"{timestamp}.".encode("ascii") + body if timestamp is not None else body
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_store_hmac(
    secret: str,
    body: bytes,
    signature_header: str,
    timestamp_header: str | None = None,
    *,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify an inbound `X-TomYum-Signature` / `X-Store-Signature` HMAC-SHA256 header."""
    if not secret or not signature_header:
        return False
    sig = signature_header.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:].strip()
    if not sig:
        return False

    ts_clean = (timestamp_header or "").strip()
    if ts_clean:
        try:
            ts_int = int(ts_clean)
        except ValueError:
            return False
        if abs(int(time.time()) - ts_int) > max_skew_seconds:
            return False
        expected = compute_store_hmac(secret, body, ts_int)
        return hmac.compare_digest(expected.lower(), sig.lower())

    expected = compute_store_hmac(secret, body)
    return hmac.compare_digest(expected.lower(), sig.lower())


def _matching_tomyum_token(token: str) -> bool:
    if not token:
        return False
    for candidate in (settings.TOMYUM_STORE_HMAC_SECRET, settings.OSU_WEB_INTEROP_SECRET):
        if candidate and hmac.compare_digest(token, candidate):
            return True
    return False


async def is_trusted_tomyum_request(request: Request) -> bool:
    """Return True if the request carries a valid TomYum HMAC signature or shared internal token."""
    token = request.headers.get("x-internal-token", "")
    if _matching_tomyum_token(token):
        return True

    sig = request.headers.get("x-tomyum-signature") or request.headers.get("x-store-signature") or ""
    if sig:
        ts = request.headers.get("x-tomyum-timestamp") or request.headers.get("x-store-timestamp")
        body = await request.body()
        for secret in (settings.TOMYUM_STORE_HMAC_SECRET, settings.OSU_WEB_INTEROP_SECRET):
            if secret and verify_store_hmac(secret, body, sig, ts):
                return True
    return False


def extract_session_token(request: Request) -> str | None:
    """Extract a session token from Cookie (`session` or `osu_session`) or Bearer Authorization."""
    token = request.cookies.get("session") or request.cookies.get("osu_session")
    if token:
        return token.strip()
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def extract_basic_or_header_credentials(request: Request) -> tuple[str, str] | None:
    """Extract (username, password) from HTTP Basic Auth or X-Username / X-Password headers."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "basic" and value.strip():
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
            if ":" in decoded:
                username, password = decoded.split(":", 1)
                if username.strip() and password:
                    return username.strip(), password
        except (binascii.Error, UnicodeDecodeError):
            return None

    header_user = (request.headers.get("x-username") or "").strip()
    header_pass = request.headers.get("x-password") or ""
    if header_user and header_pass:
        return header_user, header_pass
    return None


async def resolve_session_user(session_token: str | None) -> int | None:
    """Return userid for a valid bancho.py MySQL session token, or None."""
    if not session_token:
        return None
    try:
        row = await database.fetch_one(
            f"""
            SELECT userid FROM `{settings.BANCHO_DB_NAME}`.`sessions`
            WHERE session_token = :token
              AND (expires_at IS NULL OR expires_at > NOW())
            """,
            {"token": session_token},
        )
        return int(row["userid"]) if row else None
    except Exception:
        # Fallback for schemas without expires_at or vanilla bancho.py using Redis-only sessions.
        try:
            row = await database.fetch_one(
                f"SELECT userid FROM `{settings.BANCHO_DB_NAME}`.`sessions` WHERE session_token = :token",
                {"token": session_token},
            )
            return int(row["userid"]) if row else None
        except Exception:
            return None


async def _extract_trusted_user_id(request: Request) -> int | None:
    raw_header = (request.headers.get("x-user-id") or "").strip()
    if raw_header:
        try:
            uid = int(raw_header)
            return uid if uid > 0 else None
        except ValueError:
            return None
    # Fallback for HMAC-signed JSON payloads carrying "user_id" in the body.
    if "application/json" in (request.headers.get("content-type") or "").lower():
        try:
            body = await request.body()
            if body:
                parsed = orjson.loads(body)
                if isinstance(parsed, dict) and parsed.get("user_id") is not None:
                    uid = int(parsed["user_id"])
                    return uid if uid > 0 else None
        except Exception:
            return None
    return None


async def request_user(
    request: Request,
    *,
    target_user_id: int | None = None,
    target_username: str | None = None,
) -> int | None:
    """Resolve the authenticated (or target-fallback) player ID making this request."""
    if settings.IS_OSU_WEB:
        if await is_trusted_tomyum_request(request):
            return await _extract_trusted_user_id(request)
        creds = extract_basic_or_header_credentials(request)
        if creds is not None:
            authed = await users.authenticate(creds[0], creds[1])
            return int(authed["id"]) if authed is not None else None
        return None

    # bancho.py mode:
    # 1. Trusted backend proxy (e.g. guweb / Next.js server forwarding X-Internal-Token + X-User-Id).
    internal_token = request.headers.get("x-internal-token", "")
    if settings.BANCHO_INTERNAL_TOKEN and internal_token and hmac.compare_digest(
        internal_token, settings.BANCHO_INTERNAL_TOKEN
    ):
        uid = await _extract_trusted_user_id(request)
        if uid is not None:
            return uid

    # 2. Session cookie or Bearer session token.
    session_token = extract_session_token(request)
    if session_token:
        uid = await resolve_session_user(session_token)
        if uid is not None:
            return uid

    # 3. Direct username + password verified via bancho.py's bcrypt(md5(password)).
    creds = extract_basic_or_header_credentials(request)
    if creds is not None:
        authed = await users.authenticate(creds[0], creds[1])
        return int(authed["id"]) if authed is not None else None

    # 4. Optional public donate-by-username / user_id mode for headless SPAs.
    if settings.BANCHO_ALLOW_UNAUTHENTICATED_DONATE:
        resolved = await users.resolve_target_user(
            donor_id=None,
            target_user_id=target_user_id,
            target_username=target_username,
        )
        if resolved is not None:
            return int(resolved["id"])

    return None


async def osu_web_admin(request: Request) -> bool:
    """TomYum / osu-web: whether the trusted request vouches that the user is staff (X-User-Admin: 1)."""
    return (await is_trusted_tomyum_request(request)) and request.headers.get("x-user-admin") == "1"


def has_valid_bot_token(request: Request) -> bool:
    if not settings.BOT_API_TOKEN:
        return False
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), settings.BOT_API_TOKEN)


def require_bot_token(authorization: str | None = Header(default=None)) -> None:
    if not settings.BOT_API_TOKEN:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Bot API not configured.")
    expected = f"Bearer {settings.BOT_API_TOKEN}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid bot token.")


def require_internal_token(x_internal_token: str | None = Header(default=None)) -> None:
    if not settings.BANCHO_INTERNAL_TOKEN:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Internal token not configured.")
    if not x_internal_token or not hmac.compare_digest(x_internal_token, settings.BANCHO_INTERNAL_TOKEN):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid internal token.")
