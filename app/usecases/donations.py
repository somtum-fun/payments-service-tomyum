"""Business logic for donation transactions and dual-backend supporter fulfilment.

Fulfilment modes:
- TomYum-OSS + osu-web-tomyum (`BACKEND_MODE=tomyum`):
  - Store orders (`/store/*`): signed callback `POST {OSU_WEB_URL}/_lio/tomyum/store-order-paid`.
  - Direct donations (`/donate/*`): signed callback `POST {OSU_WEB_URL}/_lio/tomyum/grant-supporter`
    (or direct `phpbb_users` atomic update + optional `TOMYUM_ADMIN_URL` refresh when
    `TOMYUM_DIRECT_DB_GRANT=true` or `OSU_WEB_URL` is unset).
- bancho.py (`BACKEND_MODE=bancho`):
  - Direct atomic MySQL update on `users`:
    `donor_end = GREATEST(UNIX_TIMESTAMP(), COALESCE(donor_end, 0)) + :added_seconds`,
    `priv = priv | :priv_bit` (default `BANCHO_SUPPORTER_PRIV_BIT=4`),
    with optional post-payment webhook (`BANCHO_POST_PAYMENT_WEBHOOK_URL`) and Discord notifications.
  - Legacy opt-in `/internal/grant_donator` when `BANCHO_GRANT_VIA_INTERNAL_API=true`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import httpx
import orjson

from app import settings, webhooks
from app.auth import compute_store_hmac
from app.database import database
from app.repositories import donations as donations_repo

DONATION_DECIMAL_MAX = Decimal("99999999.99")


class DonationError(ValueError):
    pass


def calculate_days(amount_thb: float) -> float:
    return round(float(amount_thb) * settings.DONATION_DAYS_PER_THB, 2)


def validate_amount(amount_thb: float | str, *, required_message: str) -> float:
    try:
        amount = Decimal(str(amount_thb).strip())
    except InvalidOperation as exc:
        raise DonationError(required_message) from exc
    if not amount.is_finite():
        raise DonationError(required_message)
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise DonationError("Donation amount must be greater than zero.")
    if amount > DONATION_DECIMAL_MAX:
        raise DonationError("Donation amount is too large.")
    if Decimal(str(calculate_days(float(amount)))) > DONATION_DECIMAL_MAX:
        raise DonationError("Donation amount is too large.")
    return float(amount)


async def _send_interop_post(url: str, raw_body: bytes, headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await client.post(url, content=raw_body, headers=headers)


async def osu_web_interop(path: str, body: dict[str, Any]) -> httpx.Response:
    """POST to osu-web-tomyum's InterOp API (`/_lio/...`), signed with both:
    - `X-LIO-Signature`: HMAC-SHA1 of full URL including `?timestamp=...` (verified by LegacyInterOpAuth)
    - `X-TomYum-Signature`: HMAC-SHA256 of `{timestamp}.{json_body}` (verified by custom store listeners)
    """
    base_url = settings.OSU_WEB_INTERNAL_URL or settings.OSU_WEB_URL
    interop_secret = settings.OSU_WEB_INTEROP_SECRET or settings.TOMYUM_STORE_HMAC_SECRET
    hmac_secret = settings.TOMYUM_STORE_HMAC_SECRET or interop_secret
    if not base_url or not interop_secret:
        raise DonationError(
            "OSU_WEB_URL and TOMYUM_STORE_HMAC_SECRET / OSU_WEB_INTEROP_SECRET must be configured."
        )

    ts = int(time.time())
    url = f"{base_url}/_lio/{path.lstrip('/')}?timestamp={ts}"
    raw_body = orjson.dumps(body)
    lio_sig = hmac.new(interop_secret.encode("utf-8"), url.encode("utf-8"), hashlib.sha1).hexdigest()
    hmac_sig = compute_store_hmac(hmac_secret, raw_body, ts)

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-LIO-Signature": lio_sig,
        "X-TomYum-Timestamp": str(ts),
        "X-TomYum-Signature": f"sha256={hmac_sig}",
    }
    return await _send_interop_post(url, raw_body, headers)


async def _grant_osu_web_supporter(
    target_user_id: int,
    days: float,
    donor_user_id: int | None,
    transaction_id: int | None,
) -> int:
    """TomYum + osu-web-tomyum: grant supporter time via signed `POST /_lio/tomyum/grant-supporter`."""
    resp = await osu_web_interop(
        "tomyum/grant-supporter",
        {
            "target_user_id": target_user_id,
            "days": days,
            "donor_user_id": donor_user_id,
            "transaction_id": transaction_id,
        },
    )
    if resp.status_code != 200:
        raise DonationError(f"grant-supporter failed ({resp.status_code}): {resp.text[:200]}")
    return int(resp.json()["donor_end"])


async def _grant_tomyum_db_supporter(target_user_id: int, days: float) -> int:
    """Standalone TomYum-OSS direct DB grant on `phpbb_users` (+ optional admin API player refresh)."""
    added_seconds = max(1, int(round(days * 86400)))
    table = f"`{settings.OSU_WEB_DB_NAME}`.`phpbb_users`"

    locked = await database.fetch_one(
        f"SELECT user_id FROM {table} WHERE user_id = :id FOR UPDATE",
        {"id": int(target_user_id)},
    )
    if locked is None:
        raise DonationError("Target user not found.")

    await database.execute(
        f"""
        UPDATE {table}
        SET osu_subscriber = 1,
            osu_subscriptionexpiry = DATE_ADD(
                GREATEST(UTC_TIMESTAMP(), COALESCE(osu_subscriptionexpiry, UTC_TIMESTAMP())),
                INTERVAL :added_seconds SECOND
            )
        WHERE user_id = :id
        """,
        {"added_seconds": added_seconds, "id": int(target_user_id)},
    )
    updated = await database.fetch_one(
        f"SELECT UNIX_TIMESTAMP(osu_subscriptionexpiry) AS donor_end FROM {table} WHERE user_id = :id",
        {"id": int(target_user_id)},
    )
    donor_end = int(updated["donor_end"]) if updated and updated["donor_end"] is not None else int(time.time()) + added_seconds

    if settings.TOMYUM_ADMIN_URL:
        secret = settings.OSU_WEB_INTEROP_SECRET or settings.TOMYUM_STORE_HMAC_SECRET
        try:
            headers = {"Accept": "application/json"}
            if secret:
                headers["X-Internal-Token"] = secret
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{settings.TOMYUM_ADMIN_URL}/users/{int(target_user_id)}/refresh",
                    headers=headers,
                )
        except Exception:
            pass

    return donor_end


async def _grant_bancho_db_donator(target_user_id: int, days: float) -> int:
    """bancho.py native atomic MySQL grant: extends `users.donor_end` and sets `users.priv |= priv_bit`."""
    added_seconds = max(1, int(round(days * 86400)))
    priv_bit = int(settings.BANCHO_SUPPORTER_PRIV_BIT)
    table = f"`{settings.BANCHO_DB_NAME}`.`users`"

    locked = await database.fetch_one(
        f"SELECT id, priv, donor_end FROM {table} WHERE id = :id FOR UPDATE",
        {"id": int(target_user_id)},
    )
    if locked is None:
        raise DonationError("Target user not found.")

    await database.execute(
        f"""
        UPDATE {table}
        SET donor_end = GREATEST(UNIX_TIMESTAMP(), COALESCE(donor_end, 0)) + :added_seconds,
            priv      = priv | :priv_bit
        WHERE id = :id
        """,
        {
            "added_seconds": added_seconds,
            "priv_bit": priv_bit,
            "id": int(target_user_id)},
    )
    updated = await database.fetch_one(
        f"SELECT donor_end, priv FROM {table} WHERE id = :id",
        {"id": int(target_user_id)},
    )
    if updated is None or updated["donor_end"] is None:
        raise DonationError("Failed to read updated donor_end.")
    return int(updated["donor_end"])


async def _grant_bancho_internal_api(target_user_id: int, days: float) -> int:
    """Legacy opt-in grant via patched bancho.py `/internal/grant_donator` endpoint."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{settings.BANCHO_INTERNAL_URL}/internal/grant_donator",
            json={"target_user_id": target_user_id, "days": days},
            headers={"X-Internal-Token": settings.BANCHO_INTERNAL_TOKEN},
        )
    if resp.status_code != 200:
        raise DonationError(f"grant_donator failed: {resp.text[:200]}")
    return int(resp.json()["donor_end"])


async def grant_donator(
    target_user_id: int,
    days: float,
    *,
    donor_user_id: int | None = None,
    transaction_id: int | None = None,
) -> int:
    """Extend the player's donator/supporter time; returns new expiry unix timestamp."""
    if days <= 0:
        raise DonationError("days must be greater than zero")

    if settings.IS_OSU_WEB:
        base_url = settings.OSU_WEB_INTERNAL_URL or settings.OSU_WEB_URL
        if base_url and not settings.TOMYUM_DIRECT_DB_GRANT:
            return await _grant_osu_web_supporter(target_user_id, days, donor_user_id, transaction_id)
        return await _grant_tomyum_db_supporter(target_user_id, days)

    if settings.BANCHO_GRANT_VIA_INTERNAL_API and settings.BANCHO_INTERNAL_URL:
        return await _grant_bancho_internal_api(target_user_id, days)
    return await _grant_bancho_db_donator(target_user_id, days)


async def mark_store_order_paid(*, order_id: int, provider: str, reference: str, amount_thb: float) -> None:
    """TomYum / osu-web: fulfil a store order (`POST /_lio/tomyum/store-order-paid`). Idempotent."""
    resp = await osu_web_interop(
        "tomyum/store-order-paid",
        {
            "order_id": order_id,
            "provider": provider,
            "transaction_id": reference,
            "amount_thb": amount_thb,
        },
    )
    if resp.status_code != 200:
        raise DonationError(f"store-order-paid failed ({resp.status_code}): {resp.text[:200]}")


async def _send_bancho_webhook_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> None:
    async with httpx.AsyncClient(timeout=5.0) as client:
        await client.post(url, json=payload, headers=headers)


async def _notify_bancho_post_payment_webhook(transaction: dict[str, Any]) -> None:
    if settings.IS_OSU_WEB or not settings.BANCHO_POST_PAYMENT_WEBHOOK_URL:
        return
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if settings.BANCHO_INTERNAL_TOKEN:
        headers["X-Internal-Token"] = settings.BANCHO_INTERNAL_TOKEN
    payload = {
        "event": "donation.completed",
        "transaction_id": transaction["id"],
        "provider": transaction["provider"],
        "donor_user_id": transaction["donor_user_id"],
        "target_user_id": transaction["target_user_id"],
        "approved_amount_thb": transaction["approved_amount_thb"],
        "days_granted": transaction["days_granted"],
        "donor_end": transaction["donor_end"],
        "priv_bit": settings.BANCHO_SUPPORTER_PRIV_BIT,
    }
    try:
        await _send_bancho_webhook_post(settings.BANCHO_POST_PAYMENT_WEBHOOK_URL, payload, headers)
    except Exception:
        pass


async def finalize_approved_donation(
    transaction: dict[str, Any],
    *,
    notify_discord_auto: bool = True,
) -> None:
    """Best-effort post-commit side effects: activity feed, bancho reload webhook, Discord embed."""
    await _record_success_activity(transaction)
    await _notify_bancho_post_payment_webhook(transaction)
    if notify_discord_auto:
        try:
            await webhooks.notify_completed_donation(transaction)
        except Exception:
            pass


async def approve_transaction(
    *,
    transaction_id: int,
    actor_id: int | None,
    actual_amount_thb: float | None,
    review_note: str | None,
    decision_source: str,
    notify_discord_auto: bool = True,
) -> dict[str, Any]:
    async with database.transaction():
        locked = await database.fetch_one(
            "SELECT status FROM donation_transactions WHERE id = :id FOR UPDATE",
            {"id": transaction_id},
        )
        if locked is None:
            raise DonationError("Donation transaction not found.")
        if locked["status"] != "pending":
            raise DonationError("Donation transaction has already been reviewed.")

        transaction = await donations_repo.fetch_one(transaction_id)
        if transaction is None:
            raise DonationError("Donation transaction not found.")

        amount = validate_amount(
            actual_amount_thb if actual_amount_thb is not None else transaction["requested_amount_thb"],
            required_message="Approved amount is required.",
        )
        days = calculate_days(amount)
        donor_end = await grant_donator(
            int(transaction["target_user_id"]),
            days,
            donor_user_id=int(transaction["donor_user_id"]),
            transaction_id=transaction_id,
        )

        updated_rows = await donations_repo.mark_success(
            transaction_id=transaction_id,
            approved_amount_thb=amount,
            days_granted=days,
            donor_end=donor_end,
            reviewed_by=actor_id,
            review_note=review_note,
            decision_source=decision_source,
        )
        if not updated_rows:
            raise DonationError("Donation transaction has already been reviewed.")

    updated = await donations_repo.fetch_one(transaction_id)
    if updated is None:
        raise DonationError("Donation transaction disappeared after approval.")
    await finalize_approved_donation(updated, notify_discord_auto=notify_discord_auto)
    return updated


async def settle_ton_direct_donation(
    *,
    transaction_id: int,
    tx_hash: str,
    asset: str,
    amount_formatted: str,
    memo: str,
) -> dict[str, Any] | None:
    """Atomically claim an on-chain TON/USDT tx hash and fulfil a direct `/donate/ton/*` donation.

    Returns the updated transaction dict when newly settled, or None if already processed / replayed.
    """
    settled = False
    async with database.transaction():
        locked = await database.fetch_one(
            """
            SELECT id, status, donor_user_id, target_user_id, requested_amount_thb
            FROM donation_transactions
            WHERE id = :id AND store_order_id IS NULL
            FOR UPDATE
            """,
            {"id": transaction_id},
        )
        if locked is None or locked["status"] != "pending":
            return None

        dup = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE onchain_tx_hash = :h LIMIT 1",
            {"h": tx_hash},
        )
        if dup is not None:
            return None

        amount_thb = float(locked["requested_amount_thb"])
        days = calculate_days(amount_thb)
        donor_end = await grant_donator(
            int(locked["target_user_id"]),
            days,
            donor_user_id=int(locked["donor_user_id"]),
            transaction_id=transaction_id,
        )
        updated_rows = await donations_repo.mark_success(
            transaction_id=transaction_id,
            approved_amount_thb=amount_thb,
            days_granted=days,
            donor_end=donor_end,
            reviewed_by=None,
            review_note=f"Paid on-chain: {amount_formatted} {asset} (memo {memo}, tx {tx_hash})."[:500],
            decision_source="ton_onchain",
            onchain_tx_hash=tx_hash,
        )
        settled = bool(updated_rows)

    if not settled:
        return None
    updated = await donations_repo.fetch_one(transaction_id)
    if updated is not None:
        await finalize_approved_donation(updated, notify_discord_auto=True)
    return updated


async def _record_success_activity(transaction: dict[str, Any]) -> None:
    if settings.IS_OSU_WEB:
        return
    donor_id = int(transaction["donor_user_id"])
    target_id = int(transaction["target_user_id"])
    is_self = donor_id == target_id
    anonymous = bool(transaction["anonymous"]) and not is_self
    base = {
        "amount_thb": transaction["approved_amount_thb"],
        "days_granted": transaction["days_granted"],
        "donor_end": transaction["donor_end"],
        "message": transaction["message"],
        "provider": transaction["provider"],
        "transaction_id": transaction["id"],
    }
    table = f"`{settings.BANCHO_DB_NAME}`.`player_activity`"
    try:
        await database.execute(
            f"INSERT INTO {table} (user_id, kind, payload, is_public, created_at) "
            "VALUES (:uid, :kind, :payload, :public, NOW())",
            {
                "uid": donor_id,
                "kind": "donate_self" if is_self else "donate_other",
                "payload": json.dumps(
                    {
                        **base,
                        "target_user_id": target_id,
                        "target_name": transaction["target_name"],
                        "anonymous": anonymous,
                    }
                ),
                "public": 0 if anonymous else 1,
            },
        )
    except Exception:
        pass
    if not is_self:
        try:
            await database.execute(
                f"INSERT INTO {table} (user_id, kind, payload, is_public, created_at) "
                "VALUES (:uid, :kind, :payload, :public, NOW())",
                {
                    "uid": target_id,
                    "kind": "received_donation",
                    "payload": json.dumps(
                        {
                            **base,
                            "donor_user_id": None if anonymous else donor_id,
                            "donor_name": None if anonymous else transaction["donor_name"],
                            "anonymous": anonymous,
                        }
                    ),
                    "public": 1,
                },
            )
        except Exception:
            pass


async def reject_transaction(
    *,
    transaction_id: int,
    actor_id: int | None,
    review_note: str | None,
    decision_source: str,
) -> dict[str, Any]:
    async with database.transaction():
        locked = await database.fetch_one(
            "SELECT status FROM donation_transactions WHERE id = :id FOR UPDATE",
            {"id": transaction_id},
        )
        if locked is None:
            raise DonationError("Donation transaction not found.")
        if locked["status"] != "pending":
            raise DonationError("Donation transaction has already been reviewed.")

        updated_rows = await donations_repo.mark_failed(
            transaction_id=transaction_id,
            reviewed_by=actor_id,
            review_note=review_note,
            decision_source=decision_source,
        )
        if not updated_rows:
            raise DonationError("Donation transaction has already been reviewed.")

    updated = await donations_repo.fetch_one(transaction_id)
    if updated is None:
        raise DonationError("Donation transaction disappeared after rejection.")
    return updated
