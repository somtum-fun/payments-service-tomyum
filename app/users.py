"""Player lookup and credential authentication for both bancho.py and TomYum-OSS (osu-web)."""
from __future__ import annotations

import hashlib
import re
from typing import Any

import bcrypt

from app import settings
from app.database import database

_WHITESPACE_RE = re.compile(r"\s+")


def users_table_sql() -> str:
    """SQL table/subquery exposing (id, name) for JOINs against donation_transactions."""
    if settings.IS_OSU_WEB:
        return f"(SELECT user_id AS id, username AS name FROM `{settings.OSU_WEB_DB_NAME}`.`phpbb_users`)"
    return f"`{settings.BANCHO_DB_NAME}`.`users`"


# Backward-compatible constant snapshot at import time; internal repos call users_table_sql() dynamically.
USERS_TABLE = users_table_sql()


def make_safe_name(username: str) -> str:
    """bancho.py safe_name normalization: trimmed, lowercased, spaces converted to underscores."""
    return username.strip().lower().replace(" ", "_")


def clean_phpbb_username(username: str) -> str:
    """osu-web-tomyum phpbb_users.username_clean normalization (collapsed spaces + ASCII lowercase)."""
    collapsed = _WHITESPACE_RE.sub(" ", username.strip())
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in collapsed)


def normalize_bcrypt_hash(pw_hash: str | bytes) -> bytes:
    """Normalize PHP/Laravel/Ripple $2y$ or $2x$ bcrypt prefixes to $2b$ bytes."""
    raw = pw_hash.encode("utf-8") if isinstance(pw_hash, str) else bytes(pw_hash)
    raw = raw.strip()
    if raw.startswith((b"$2y$", b"$2x$")):
        return b"$2b$" + raw[4:]
    return raw


def verify_bancho_password(plain_password: str, pw_bcrypt_hash: str | bytes) -> bool:
    """Verify bancho.py's bcrypt(md5(plain_password).hexdigest()) password hash."""
    if not plain_password or not pw_bcrypt_hash:
        return False
    md5_hex = hashlib.md5(plain_password.encode("utf-8")).hexdigest().encode("ascii")
    try:
        return bcrypt.checkpw(md5_hex, normalize_bcrypt_hash(pw_bcrypt_hash))
    except ValueError:
        return False


def verify_tomyum_password(plain_password: str, user_password_hash: str | bytes) -> bool:
    """Verify TomYum / osu-web-tomyum phpbb_users.user_password bcrypt hash."""
    if not plain_password or not user_password_hash:
        return False
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), normalize_bcrypt_hash(user_password_hash))
    except ValueError:
        return False


def _format_tomyum_user(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "username_clean": str(row["username_clean"]) if "username_clean" in row.keys() and row["username_clean"] is not None else "",
        "osu_subscriber": bool(row["osu_subscriber"]) if "osu_subscriber" in row.keys() and row["osu_subscriber"] is not None else False,
        "osu_subscriptionexpiry": row["osu_subscriptionexpiry"] if "osu_subscriptionexpiry" in row.keys() else None,
    }


def _format_bancho_user(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "safe_name": str(row["safe_name"]) if "safe_name" in row.keys() and row["safe_name"] is not None else make_safe_name(str(row["name"])),
        "priv": int(row["priv"]) if "priv" in row.keys() and row["priv"] is not None else 0,
        "donor_end": int(row["donor_end"] or 0) if "donor_end" in row.keys() else 0,
    }


async def fetch(user_id: int) -> dict[str, Any] | None:
    """Fetch player by numeric user ID from either phpbb_users (TomYum) or users (bancho.py)."""
    if settings.IS_OSU_WEB:
        row = await database.fetch_one(
            f"""
            SELECT user_id AS id, username AS name, username_clean,
                   osu_subscriber, osu_subscriptionexpiry
            FROM `{settings.OSU_WEB_DB_NAME}`.`phpbb_users`
            WHERE user_id = :id
            """,
            {"id": int(user_id)},
        )
        return _format_tomyum_user(row) if row is not None else None

    row = await database.fetch_one(
        f"""
        SELECT id, name, safe_name, priv, donor_end
        FROM `{settings.BANCHO_DB_NAME}`.`users`
        WHERE id = :id
        """,
        {"id": int(user_id)},
    )
    return _format_bancho_user(row) if row is not None else None


async def fetch_by_username(username: str) -> dict[str, Any] | None:
    """Fetch player by username / safe_name / username_clean."""
    cleaned_raw = (username or "").strip()
    if not cleaned_raw:
        return None

    if settings.IS_OSU_WEB:
        clean = clean_phpbb_username(cleaned_raw)
        row = await database.fetch_one(
            f"""
            SELECT user_id AS id, username AS name, username_clean,
                   osu_subscriber, osu_subscriptionexpiry
            FROM `{settings.OSU_WEB_DB_NAME}`.`phpbb_users`
            WHERE username_clean = :clean OR username = :name
            LIMIT 1
            """,
            {"clean": clean, "name": cleaned_raw},
        )
        return _format_tomyum_user(row) if row is not None else None

    safe = make_safe_name(cleaned_raw)
    row = await database.fetch_one(
        f"""
        SELECT id, name, safe_name, priv, donor_end
        FROM `{settings.BANCHO_DB_NAME}`.`users`
        WHERE safe_name = :safe_name OR name = :name
        LIMIT 1
        """,
        {"safe_name": safe, "name": cleaned_raw},
    )
    return _format_bancho_user(row) if row is not None else None


async def authenticate(username: str, password: str) -> dict[str, Any] | None:
    """Authenticate a player by username + plaintext password against the active backend."""
    cleaned_raw = (username or "").strip()
    if not cleaned_raw or not password:
        return None

    if settings.IS_OSU_WEB:
        clean = clean_phpbb_username(cleaned_raw)
        row = await database.fetch_one(
            f"""
            SELECT user_id AS id, username AS name, username_clean, user_password,
                   osu_subscriber, osu_subscriptionexpiry
            FROM `{settings.OSU_WEB_DB_NAME}`.`phpbb_users`
            WHERE username_clean = :clean OR username = :name
            LIMIT 1
            """,
            {"clean": clean, "name": cleaned_raw},
        )
        if row is None or not row["user_password"]:
            return None
        if not verify_tomyum_password(password, row["user_password"]):
            return None
        return _format_tomyum_user(row)

    safe = make_safe_name(cleaned_raw)
    row = await database.fetch_one(
        f"""
        SELECT id, name, safe_name, pw_bcrypt, priv, donor_end
        FROM `{settings.BANCHO_DB_NAME}`.`users`
        WHERE safe_name = :safe_name OR name = :name
        LIMIT 1
        """,
        {"safe_name": safe, "name": cleaned_raw},
    )
    if row is None or not row["pw_bcrypt"]:
        return None
    if not verify_bancho_password(password, row["pw_bcrypt"]):
        return None
    return _format_bancho_user(row)


async def resolve_target_user(
    *,
    donor_id: int | None,
    target_user_id: int | None = None,
    target_username: str | None = None,
) -> dict[str, Any] | None:
    """Resolve recipient by explicit target_user_id, target_username, or fallback to donor_id."""
    if target_user_id is not None:
        return await fetch(int(target_user_id))
    if target_username is not None and target_username.strip():
        return await fetch_by_username(target_username.strip())
    if donor_id is not None:
        return await fetch(int(donor_id))
    return None
