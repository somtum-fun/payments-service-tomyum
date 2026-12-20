"""osu-web store orders (PAYMENTS_BACKEND=osu-web): paying an osu!store order with TrueMoney or Stripe.

osu-web forwards the player's checkout here (X-Internal-Token + X-User-Id) with the order and its
total; once paid, this tells osu-web (InterOp store-order-paid), which fulfils the order as usual.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import datetime, timedelta
from typing import Any

import stripe as stripe_lib
from fastapi import APIRouter, Body
from fastapi.responses import ORJSONResponse
from starlette import status
from starlette.requests import Request

from app import settings
from app.adapters import stripe as stripe_adapter
from app.adapters import ton as ton_adapter
from app.adapters import truemoney
from app.auth import request_user
from app.database import database
from app.repositories import donations as donations_repo
from app.usecases import donations as donations_uc

router = APIRouter()

_CONTACT_ADMIN_MSG = (
    "Your payment went through, but the order couldn't be completed. Please contact an administrator "
    "with order #{order_id}."
)


def _baht(amount: float) -> str:
    return f"฿{amount:,.2f}".replace(".00", "")


async def _order_payment(request: Request, order_id: int, amount_thb: float) -> tuple[int | None, ORJSONResponse | None]:
    """(the paying player, None) or (None, the refusal)."""
    user_id = await request_user(request)
    if user_id is None:
        return None, ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        donations_uc.validate_amount(amount_thb, required_message="The order has no total.")
    except donations_uc.DonationError as exc:
        return None, ORJSONResponse({"status": "error", "message": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
    if order_id <= 0:
        return None, ORJSONResponse({"status": "error", "message": "No order."}, status_code=status.HTTP_400_BAD_REQUEST)
    return user_id, None


@router.post("/store/truemoney/redeem")
async def store_truemoney_redeem(
    request: Request,
    order_id: int = Body(..., embed=True),
    amount_thb: float = Body(..., embed=True),
    voucher_code: str = Body(..., embed=True),
    description: str | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.TRUEMONEY_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "TrueMoney payments are currently disabled."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    user_id, refusal = await _order_payment(request, order_id, amount_thb)
    if refusal is not None:
        return refusal

    # A voucher is only redeemed when it's worth exactly the order's total: checked first, so a
    # wrong one is refused without taking anything from it.
    checked = await truemoney.verify_voucher(settings.TRUEMONEY_PHONE, voucher_code)
    if checked["status"] != "SUCCESS":
        http_status = status.HTTP_502_BAD_GATEWAY if checked["status"] == "ERROR" else status.HTTP_400_BAD_REQUEST
        message = "TrueMoney couldn't be reached. Please try again." if checked["status"] == "ERROR" else checked["reason"]
        return ORJSONResponse({"status": "fail", "message": message}, status_code=http_status)
    from decimal import Decimal, ROUND_HALF_UP

    def _to_satang(value: float | int | str) -> int:
        return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    if _to_satang(checked["amount"]) != _to_satang(amount_thb):
        return ORJSONResponse({
            "status": "fail",
            "message": f"This voucher is for {_baht(checked['amount'])}, but the order is {_baht(amount_thb)}. "
                       f"Make a voucher for exactly {_baht(amount_thb)}.",
        }, status_code=status.HTTP_400_BAD_REQUEST)

    reference = hashlib.sha256(voucher_code.strip().encode("utf-8", errors="replace")).hexdigest()
    transaction_id = await donations_repo.create(
        provider="truemoney", donor_user_id=user_id, target_user_id=user_id,
        requested_amount_thb=amount_thb, days_requested=0,
        message=description, provider_reference=reference, store_order_id=order_id,
    )
    redeemed = await truemoney.redeem_voucher(settings.TRUEMONEY_PHONE, voucher_code)
    if redeemed["status"] != "SUCCESS":
        await donations_repo.mark_failed(
            transaction_id=transaction_id, reviewed_by=None,
            review_note=str(redeemed.get("reason") or "TrueMoney error."), decision_source="truemoney_auto",
        )
        return ORJSONResponse({"status": "fail", "message": redeemed.get("reason")}, status_code=status.HTTP_400_BAD_REQUEST)

    await donations_repo.mark_success(
        transaction_id=transaction_id, approved_amount_thb=float(redeemed["amount"]), days_granted=0,
        donor_end=0, reviewed_by=None, review_note=f"Store order #{order_id}.", decision_source="truemoney_auto",
    )
    if _to_satang(redeemed["amount"]) != _to_satang(amount_thb):
        # Changed between checking and redeeming: the money is in, but not what the order costs.
        return ORJSONResponse(
            {"status": "error", "message": _CONTACT_ADMIN_MSG.format(order_id=order_id)},
            status_code=status.HTTP_409_CONFLICT,
        )
    try:
        await donations_uc.mark_store_order_paid(
            order_id=order_id, provider="truemoney", reference=reference, amount_thb=amount_thb,
        )
    except Exception as exc:
        print(f"[store] truemoney paid but order {order_id} not completed (tx {transaction_id}): {exc!r}", flush=True)
        return ORJSONResponse(
            {"status": "error", "message": _CONTACT_ADMIN_MSG.format(order_id=order_id)},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return ORJSONResponse({"status": "success", "transaction_id": transaction_id})


@router.post("/store/stripe/checkout")
async def store_stripe_checkout(
    request: Request,
    order_id: int = Body(..., embed=True),
    amount_thb: float = Body(..., embed=True),
    success_url: str = Body(..., embed=True),
    cancel_url: str = Body(..., embed=True),
    description: str | None = Body(default=None, embed=True),
    charge_currency: str | None = Body(default=None, embed=True),
    charge_amount: float | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.STRIPE_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "Card payments are not available right now."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    user_id, refusal = await _order_payment(request, order_id, amount_thb)
    if refusal is not None:
        return refusal
    # What the player was shown: baht, or (outside Thailand) US$.
    if charge_currency is not None and (charge_currency not in {"thb", "usd"} or not charge_amount or charge_amount <= 0):
        return ORJSONResponse({"status": "error", "message": "Unknown currency."}, status_code=status.HTTP_400_BAD_REQUEST)

    try:
        result = await stripe_adapter.create_store_checkout(
            amount_thb=amount_thb, charge_currency=charge_currency, charge_amount=charge_amount,
            order_id=order_id, user_id=user_id,
            description=description or "", success_url=success_url, cancel_url=cancel_url,
        )
    except Exception as exc:
        print(f"[stripe] create_store_checkout failed: {exc!r}", flush=True)
        return ORJSONResponse(
            {"status": "error", "message": "Card payments are not available right now."},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    await donations_repo.create(
        provider="stripe", donor_user_id=user_id, target_user_id=user_id,
        requested_amount_thb=amount_thb, days_requested=0, status="pending",
        message=description, provider_reference=result["session_id"], store_order_id=order_id,
    )
    return ORJSONResponse({"status": "ok", "url": result["url"], "session_id": result["session_id"]})


async def sync_stripe_orders(order_id: int | None = None) -> list[int]:
    """Asks Stripe about card payments for store orders still pending (one order's, or the last two
    days'), and completes the ones it says are paid, as the webhook would. A safety net for a webhook
    that didn't arrive (the service restarting, a network error): returns the orders completed."""
    if not settings.STRIPE_ENABLED:
        return []
    query = (
        "SELECT id, store_order_id, provider_reference FROM donation_transactions "
        "WHERE provider = 'stripe' AND status = 'pending' AND store_order_id IS NOT NULL "
    )
    if order_id is not None:
        rows = await database.fetch_all(query + "AND store_order_id = :order_id", {"order_id": order_id})
    else:
        rows = await database.fetch_all(query + "AND created_at > NOW() - INTERVAL 2 DAY")

    stripe_lib.api_key = settings.STRIPE_SECRET_KEY
    completed = []
    for row in rows:
        session = await asyncio.to_thread(stripe_lib.checkout.Session.retrieve, row["provider_reference"])
        if session.status != "complete" or session.payment_status != "paid":
            continue
        amount = float(session.metadata.get("amount_thb") or session.amount_total / 100)
        await donations_uc.mark_store_order_paid(
            order_id=int(row["store_order_id"]), provider="stripe", reference=session.id, amount_thb=amount,
        )
        await donations_repo.mark_success(
            transaction_id=int(row["id"]), approved_amount_thb=amount, days_granted=0, donor_end=0, reviewed_by=None,
            review_note=f"Store order #{row['store_order_id']} (confirmed with Stripe).", decision_source="stripe_sync",
        )
        completed.append(int(row["store_order_id"]))
    return completed


async def sweep_stripe_orders(interval_seconds: float = 120) -> None:
    """Every couple of minutes, sync_stripe_orders() for everything pending."""
    while True:
        try:
            completed = await sync_stripe_orders()
            if completed:
                print(f"[stripe-sync] completed orders {completed} (their webhook hadn't arrived)", flush=True)
        except Exception as exc:
            print(f"[stripe-sync] failed: {exc!r}", flush=True)
        await asyncio.sleep(interval_seconds)


@router.post("/store/stripe/sync")
async def store_stripe_sync(request: Request, order_id: int = Body(..., embed=True)) -> ORJSONResponse:
    """osu-web asks this when the player comes back from Stripe: completes the order now if it's paid."""
    if await request_user(request) is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        completed = await sync_stripe_orders(order_id)
    except Exception as exc:
        print(f"[stripe-sync] order {order_id}: {exc!r}", flush=True)
        return ORJSONResponse({"status": "error"}, status_code=status.HTTP_502_BAD_GATEWAY)
    return ORJSONResponse({"status": "paid" if completed else "unchanged"})


def _ton_quote_response(
    *,
    transaction_id: int,
    order_id: int,
    asset: str,
    amount_units: int,
    memo: str,
    expires_in_seconds: int,
) -> dict[str, Any]:
    asset_upper = asset.upper()
    links = ton_adapter.build_payment_links(asset=asset_upper, amount_units=amount_units, memo=memo)
    ttl = max(0, int(expires_in_seconds))
    return {
        "status": "ok",
        "transaction_id": transaction_id,
        "order_id": order_id,
        "asset": asset_upper,
        "decimals": ton_adapter.ASSET_DECIMALS[asset_upper],
        "amount_units": int(amount_units),
        "amount_formatted": ton_adapter.format_units(asset_upper, int(amount_units)),
        "memo": memo,
        "expires_in_seconds": ttl,
        "expires_at_unix": int(time.time()) + ttl,
        **links,
    }


@router.post("/store/ton/checkout")
async def store_ton_checkout(
    request: Request,
    order_id: int = Body(..., embed=True),
    amount_thb: float = Body(..., embed=True),
    asset: str = Body(default="USDT", embed=True),
    refresh: bool = Body(default=False, embed=True),
    description: str | None = Body(default=None, embed=True),
    charge_currency: str | None = Body(default=None, embed=True),
    charge_amount: float | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "TON / USDT crypto payments are not available right now."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    user_id, refusal = await _order_payment(request, order_id, amount_thb)
    if refusal is not None:
        return refusal

    asset_upper = (asset or "USDT").strip().upper()
    if asset_upper not in ton_adapter.SUPPORTED_ASSETS:
        return ORJSONResponse(
            {"status": "error", "message": "Unsupported crypto asset. Choose USDT or TON."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if charge_currency is not None and (charge_currency not in {"thb", "usd"} or not charge_amount or charge_amount <= 0):
        return ORJSONResponse({"status": "error", "message": "Unknown currency."}, status_code=status.HTTP_400_BAD_REQUEST)

    # Reuse an existing unexpired quote for this exact order + asset + total so page reloads keep the
    # same memo and locked amount (unless the player explicitly requested a fresh quote after expiry).
    if not refresh:
        existing = await database.fetch_one(
            """
            SELECT id, crypto_asset, crypto_amount_units, crypto_memo,
                   TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(), crypto_expires_at) AS ttl_seconds
            FROM donation_transactions
            WHERE provider = 'ton'
              AND status = 'pending'
              AND store_order_id = :order_id
              AND donor_user_id = :user_id
              AND crypto_asset = :asset
              AND requested_amount_thb = :amount_thb
              AND crypto_expires_at > UTC_TIMESTAMP() + INTERVAL 90 SECOND
            ORDER BY id DESC
            LIMIT 1
            """,
            {"order_id": order_id, "user_id": user_id, "asset": asset_upper, "amount_thb": amount_thb},
        )
        if existing is not None and existing["crypto_memo"] and existing["crypto_amount_units"]:
            return ORJSONResponse(_ton_quote_response(
                transaction_id=int(existing["id"]),
                order_id=order_id,
                asset=str(existing["crypto_asset"]),
                amount_units=int(existing["crypto_amount_units"]),
                memo=str(existing["crypto_memo"]),
                expires_in_seconds=int(existing["ttl_seconds"]),
            ))

    try:
        # Validate recipient configuration before quoting.
        ton_adapter.configured_wallet_raw()
        quote = await ton_adapter.quote_amount(
            asset=asset_upper,
            amount_thb=amount_thb,
            charge_currency=charge_currency,
            charge_amount=charge_amount,
        )
    except ton_adapter.TonRateError as exc:
        return ORJSONResponse(
            {"status": "error", "message": str(exc)},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ton_adapter.TonError as exc:
        print(f"[ton] quote failed for order {order_id}: {exc!r}", flush=True)
        return ORJSONResponse(
            {"status": "error", "message": "Crypto payments are temporarily unavailable."},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    ttl_seconds = settings.TON_QUOTE_TTL_SECONDS
    expires_at = datetime.utcnow() + timedelta(seconds=ttl_seconds)
    memo = ""
    transaction_id = 0
    for _ in range(5):
        candidate_memo = ton_adapter.generate_memo(order_id, prefix="ST")
        existing_memo = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE crypto_memo = :memo LIMIT 1",
            {"memo": candidate_memo},
        )
        if existing_memo is not None:
            continue
        memo = candidate_memo
        transaction_id = await donations_repo.create(
            provider="ton",
            donor_user_id=user_id,
            target_user_id=user_id,
            requested_amount_thb=amount_thb,
            days_requested=0,
            status="pending",
            message=description,
            provider_reference=memo,
            store_order_id=order_id,
            crypto_asset=quote.asset,
            crypto_amount_units=quote.amount_units,
            crypto_memo=memo,
            crypto_expires_at=expires_at,
        )
        break

    if not memo or not transaction_id:
        return ORJSONResponse(
            {"status": "error", "message": "Could not allocate a unique payment memo. Please try again."},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return ORJSONResponse(_ton_quote_response(
        transaction_id=transaction_id,
        order_id=order_id,
        asset=quote.asset,
        amount_units=quote.amount_units,
        memo=memo,
        expires_in_seconds=ttl_seconds,
    ))


async def sync_ton_orders(order_id: int | None = None) -> dict[str, Any]:
    """Verify pending TON / USDT store quotes against Toncenter API v3 and complete paid orders.

    When order_id is None (background sweep), does zero external HTTP calls if no TON quotes are
    pending, and batches all pending quotes into at most two Toncenter requests when active.
    """
    if not settings.TON_ENABLED:
        return {"completed": [], "already_paid": False, "underpaid": None, "expired": False}

    if order_id is not None:
        paid_row = await database.fetch_one(
            "SELECT id, onchain_tx_hash, crypto_asset FROM donation_transactions "
            "WHERE provider = 'ton' AND status = 'success' AND store_order_id = :order_id LIMIT 1",
            {"order_id": order_id},
        )
        if paid_row is not None:
            return {
                "completed": [order_id],
                "already_paid": True,
                "tx_hash": paid_row["onchain_tx_hash"],
                "asset": paid_row["crypto_asset"],
                "underpaid": None,
                "expired": False,
            }

    base_sql = """
        SELECT id, store_order_id, donor_user_id, requested_amount_thb,
               crypto_asset, crypto_amount_units, crypto_memo,
               TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_seconds,
               TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(), crypto_expires_at) AS ttl_seconds
        FROM donation_transactions
        WHERE provider = 'ton'
          AND status = 'pending'
          AND store_order_id IS NOT NULL
          AND crypto_asset IS NOT NULL
          AND crypto_amount_units IS NOT NULL
          AND crypto_memo IS NOT NULL
    """
    if order_id is not None:
        rows = await database.fetch_all(
            base_sql + " AND store_order_id = :order_id ORDER BY id DESC",
            {"order_id": order_id},
        )
    else:
        # Expire abandoned pending quotes more than 2 hours past their quote window so idle sweeps stay silent.
        await database.execute(
            """
            UPDATE donation_transactions
            SET status = 'failed',
                review_note = 'Crypto quote expired without on-chain transfer.',
                decision_source = 'ton_expired'
            WHERE provider = 'ton'
              AND status = 'pending'
              AND crypto_expires_at IS NOT NULL
              AND crypto_expires_at < UTC_TIMESTAMP() - INTERVAL 2 HOUR
            """
        )
        rows = await database.fetch_all(
            base_sql + " AND created_at > NOW() - INTERVAL 1 DAY ORDER BY id DESC"
        )

    if not rows:
        return {"completed": [], "already_paid": False, "underpaid": None, "expired": order_id is not None}

    need_usdt = any(str(r["crypto_asset"]).upper() == "USDT" for r in rows)
    need_ton = any(str(r["crypto_asset"]).upper() == "TON" for r in rows)
    wallet_raw = ton_adapter.configured_wallet_raw()
    usdt_transfers, ton_txs = await ton_adapter.fetch_recent_onchain_activity(
        wallet_raw=wallet_raw,
        need_usdt=need_usdt,
        need_ton=need_ton,
        limit=50,
    )

    used_rows = await database.fetch_all(
        "SELECT onchain_tx_hash FROM donation_transactions WHERE onchain_tx_hash IS NOT NULL"
    )
    used_hashes: set[str] = {str(r["onchain_tx_hash"]) for r in used_rows if r["onchain_tx_hash"]}

    completed: list[int] = []
    matched_tx_hash: str | None = None
    matched_asset: str | None = None
    underpaid_info: dict[str, Any] | None = None
    now_unix = int(time.time())

    for row in rows:
        row_order_id = int(row["store_order_id"])
        if row_order_id in completed:
            continue

        # Allow a 15-minute confirmation grace window after the 30-minute UI countdown so a tx sent
        # right before expiry still settles cleanly.
        ttl_sec = int(row["ttl_seconds"]) if row["ttl_seconds"] is not None else 0
        if ttl_sec < -900:
            continue

        age_sec = max(0, int(row["age_seconds"] or 0))
        min_ts = now_unix - age_sec - 180
        asset = str(row["crypto_asset"]).upper()
        expected_units = int(row["crypto_amount_units"])
        memo = str(row["crypto_memo"])

        check = ton_adapter.match_transfer_from_feed(
            asset=asset,
            expected_units=expected_units,
            expected_memo=memo,
            min_timestamp=min_ts,
            wallet_raw=wallet_raw,
            used_tx_hashes=used_hashes,
            usdt_transfers=usdt_transfers,
            ton_transactions=ton_txs,
        )
        if check.match is None:
            if check.underpaid_units is not None and underpaid_info is None:
                underpaid_info = {
                    "asset": asset,
                    "received_formatted": ton_adapter.format_units(asset, check.underpaid_units),
                    "expected_formatted": ton_adapter.format_units(asset, expected_units),
                    "memo": memo,
                }
            continue

        match = check.match
        tx_id = int(row["id"])
        amount_thb = float(row["requested_amount_thb"])

        # Claim onchain_tx_hash atomically under row lock before fulfilling osu-web order.
        claimed = False
        async with database.transaction():
            locked = await database.fetch_one(
                "SELECT status FROM donation_transactions WHERE id = :id FOR UPDATE",
                {"id": tx_id},
            )
            if locked is None or locked["status"] != "pending":
                continue
            dup = await database.fetch_one(
                "SELECT id FROM donation_transactions WHERE onchain_tx_hash = :h LIMIT 1",
                {"h": match.tx_hash},
            )
            if dup is not None:
                used_hashes.add(match.tx_hash)
                continue

            await donations_uc.mark_store_order_paid(
                order_id=row_order_id,
                provider="ton",
                reference=f"{match.asset.lower()}-{memo}",
                amount_thb=amount_thb,
            )
            updated = await donations_repo.mark_success(
                transaction_id=tx_id,
                approved_amount_thb=amount_thb,
                days_granted=0,
                donor_end=0,
                reviewed_by=None,
                review_note=(
                    f"Store order #{row_order_id} paid on-chain: {match.amount_formatted} {match.asset} "
                    f"(memo {memo}, tx {match.tx_hash})."
                )[:500],
                decision_source="ton_onchain",
                onchain_tx_hash=match.tx_hash,
            )
            if updated:
                # Close any sibling pending quotes on the same store order (e.g. if player toggled USDT <-> TON).
                await database.execute(
                    """
                    UPDATE donation_transactions
                    SET status = 'failed',
                        review_note = :note,
                        decision_source = 'ton_superseded'
                    WHERE provider = 'ton'
                      AND status = 'pending'
                      AND store_order_id = :order_id
                      AND id <> :id
                    """,
                    {"note": f"Superseded by paid quote #{tx_id}.", "order_id": row_order_id, "id": tx_id},
                )
                claimed = True

        if claimed:
            used_hashes.add(match.tx_hash)
            completed.append(row_order_id)
            matched_tx_hash = match.tx_hash
            matched_asset = match.asset

    all_expired = all((int(r["ttl_seconds"]) if r["ttl_seconds"] is not None else 0) <= 0 for r in rows)
    return {
        "completed": completed,
        "already_paid": False,
        "tx_hash": matched_tx_hash,
        "asset": matched_asset,
        "underpaid": underpaid_info,
        "expired": all_expired and not completed,
    }


async def sweep_ton_orders(interval_seconds: float = 25.0) -> None:
    """Background watcher completing TON / USDT store orders even if the player closes their tab."""
    while True:
        try:
            result = await sync_ton_orders()
            if result["completed"]:
                print(f"[ton-sync] completed store orders {result['completed']}", flush=True)
        except Exception as exc:
            print(f"[ton-sync] failed: {exc!r}", flush=True)
        await asyncio.sleep(interval_seconds)


@router.post("/store/ton/verify")
async def store_ton_verify(
    request: Request,
    order_id: int = Body(..., embed=True),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "TON / USDT crypto payments are not available right now."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if await request_user(request) is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        result = await sync_ton_orders(order_id)
    except Exception as exc:
        print(f"[ton-verify] order {order_id} check failed: {exc!r}", flush=True)
        return ORJSONResponse(
            {"status": "pending", "message": "Checking TON blockchain — please wait a few seconds..."},
        )

    if result["completed"]:
        return ORJSONResponse({
            "status": "paid",
            "tx_hash": result.get("tx_hash"),
            "asset": result.get("asset"),
        })
    if result.get("underpaid") is not None:
        u = result["underpaid"]
        return ORJSONResponse({
            "status": "underpaid",
            "message": (
                f"Detected {u['received_formatted']} {u['asset']} with memo {u['memo']}, "
                f"which is below the required {u['expected_formatted']} {u['asset']}. "
                f"Please send the full {u['expected_formatted']} {u['asset']} or contact staff with order #{order_id}."
            ),
        })
    if result.get("expired"):
        return ORJSONResponse({
            "status": "expired",
            "message": "This crypto quote expired before payment arrived. Click Refresh Quote for a fresh rate.",
        })
    return ORJSONResponse({"status": "pending"})


@router.post("/store/ton/cancel")
async def store_ton_cancel(
    request: Request,
    order_id: int = Body(..., embed=True),
) -> ORJSONResponse:
    """Release pending TON quotes when switching payment method, unless payment already landed on-chain."""
    user_id = await request_user(request)
    if user_id is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)

    if settings.TON_ENABLED:
        try:
            result = await sync_ton_orders(order_id)
            if result["completed"]:
                return ORJSONResponse({"status": "paid"})
        except Exception as exc:
            print(f"[ton-cancel] pre-cancel sync check failed for order {order_id}: {exc!r}", flush=True)

    await database.execute(
        """
        UPDATE donation_transactions
        SET status = 'failed',
            review_note = 'Cancelled by player to choose another payment method.',
            decision_source = 'player_cancel'
        WHERE provider = 'ton'
          AND status = 'pending'
          AND store_order_id = :order_id
          AND donor_user_id = :user_id
        """,
        {"order_id": order_id, "user_id": user_id},
    )
    return ORJSONResponse({"status": "cancelled"})
