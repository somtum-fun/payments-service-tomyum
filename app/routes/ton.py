"""Direct on-chain TON & USDT (TON Jetton) donation routes (non-store / direct supporter grants)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Path, Request
from fastapi.responses import ORJSONResponse
from starlette import status

from app import settings, users
from app.adapters import ton as ton_adapter
from app.auth import request_user
from app.database import database
from app.repositories import donations as donations_repo
from app.usecases import donations as donations_uc

router = APIRouter()


@router.post("/donate/ton/checkout")
async def ton_donate_checkout(
    request: Request,
    amount_thb: float = Body(..., gt=0, embed=True),
    asset: str = Body(default="USDT", embed=True),
    target_user_id: int | None = Body(default=None, embed=True),
    anonymous: bool = Body(default=False, embed=True),
    message: str | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "TON crypto donations are not configured."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    donor_id = await request_user(request)
    if donor_id is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        amount_thb = donations_uc.validate_amount(amount_thb, required_message="Amount is required.")
    except donations_uc.DonationError as exc:
        return ORJSONResponse({"status": "error", "message": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)

    asset_upper = (asset or "USDT").strip().upper()
    if asset_upper not in ton_adapter.SUPPORTED_ASSETS:
        return ORJSONResponse(
            {"status": "error", "message": "Choose either USDT or TON."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if message is not None and len(message) > 280:
        return ORJSONResponse(
            {"status": "error", "message": "Message must be at most 280 characters."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target_id = donor_id if target_user_id is None else int(target_user_id)
    target_row = await users.fetch(target_id)
    if target_row is None:
        return ORJSONResponse({"status": "error", "message": "Target user not found."}, status_code=status.HTTP_404_NOT_FOUND)

    try:
        ton_adapter.configured_wallet_raw()
        quote = await ton_adapter.quote_amount(asset=asset_upper, amount_thb=amount_thb)
    except ton_adapter.TonRateError as exc:
        return ORJSONResponse({"status": "error", "message": str(exc)}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    except ton_adapter.TonError as exc:
        print(f"[ton-donate] quote failed: {exc!r}", flush=True)
        return ORJSONResponse({"status": "error", "message": "Crypto donations are unavailable."}, status_code=status.HTTP_502_BAD_GATEWAY)

    ttl_seconds = settings.TON_QUOTE_TTL_SECONDS
    expires_at = datetime.utcnow() + timedelta(seconds=ttl_seconds)
    days_requested = donations_uc.calculate_days(amount_thb)

    memo = ""
    transaction_id = 0
    for _ in range(5):
        candidate_memo = ton_adapter.generate_memo(donor_id, prefix="SD")
        existing_memo = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE crypto_memo = :memo LIMIT 1",
            {"memo": candidate_memo},
        )
        if existing_memo is not None:
            continue
        memo = candidate_memo
        transaction_id = await donations_repo.create(
            provider="ton",
            donor_user_id=donor_id,
            target_user_id=target_id,
            requested_amount_thb=amount_thb,
            days_requested=days_requested,
            status="pending",
            anonymous=bool(anonymous) and target_id != donor_id,
            message=message,
            provider_reference=memo,
            crypto_asset=quote.asset,
            crypto_amount_units=quote.amount_units,
            crypto_memo=memo,
            crypto_expires_at=expires_at,
        )
        break

    if not memo or not transaction_id:
        return ORJSONResponse(
            {"status": "error", "message": "Could not allocate a unique memo."},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    links = ton_adapter.build_payment_links(asset=quote.asset, amount_units=quote.amount_units, memo=memo)
    return ORJSONResponse({
        "status": "ok",
        "transaction_id": transaction_id,
        "asset": quote.asset,
        "decimals": quote.decimals,
        "amount_units": quote.amount_units,
        "amount_formatted": quote.amount_formatted,
        "days_requested": days_requested,
        "memo": memo,
        "expires_in_seconds": ttl_seconds,
        "expires_at_unix": int(time.time()) + ttl_seconds,
        **links,
    })


@router.post("/donate/ton/{transaction_id}/verify")
async def ton_donate_verify(
    request: Request,
    transaction_id: int = Path(..., ge=1),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse({"status": "disabled"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    donor_id = await request_user(request)
    if donor_id is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)

    row = await database.fetch_one(
        """
        SELECT id, status, donor_user_id, target_user_id, requested_amount_thb,
               crypto_asset, crypto_amount_units, crypto_memo, onchain_tx_hash,
               TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_seconds
        FROM donation_transactions
        WHERE id = :id AND provider = 'ton' AND store_order_id IS NULL
        """,
        {"id": transaction_id},
    )
    if row is None or int(row["donor_user_id"]) != donor_id:
        return ORJSONResponse({"status": "not_found"}, status_code=status.HTTP_404_NOT_FOUND)
    if row["status"] == "success":
        return ORJSONResponse({"status": "paid", "tx_hash": row["onchain_tx_hash"]})
    if row["status"] != "pending":
        return ORJSONResponse({"status": row["status"]})

    asset = str(row["crypto_asset"] or "").upper()
    wallet_raw = ton_adapter.configured_wallet_raw()
    usdt_transfers, ton_txs = await ton_adapter.fetch_recent_onchain_activity(
        wallet_raw=wallet_raw,
        need_usdt=asset == "USDT",
        need_ton=asset == "TON",
        limit=50,
    )
    used_rows = await database.fetch_all(
        "SELECT onchain_tx_hash FROM donation_transactions WHERE onchain_tx_hash IS NOT NULL"
    )
    used_hashes = {str(r["onchain_tx_hash"]) for r in used_rows if r["onchain_tx_hash"]}
    min_ts = int(time.time()) - max(0, int(row["age_seconds"] or 0)) - 180

    check = ton_adapter.match_transfer_from_feed(
        asset=asset,
        expected_units=int(row["crypto_amount_units"]),
        expected_memo=str(row["crypto_memo"]),
        min_timestamp=min_ts,
        wallet_raw=wallet_raw,
        used_tx_hashes=used_hashes,
        usdt_transfers=usdt_transfers,
        ton_transactions=ton_txs,
    )
    if check.match is None:
        return ORJSONResponse({"status": "pending"})

    match = check.match
    amount_thb = float(row["requested_amount_thb"])
    days = donations_uc.calculate_days(amount_thb)

    async with database.transaction():
        locked = await database.fetch_one(
            "SELECT status FROM donation_transactions WHERE id = :id FOR UPDATE",
            {"id": transaction_id},
        )
        if locked is None or locked["status"] != "pending":
            return ORJSONResponse({"status": "paid"})
        dup = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE onchain_tx_hash = :h LIMIT 1",
            {"h": match.tx_hash},
        )
        if dup is not None:
            return ORJSONResponse({"status": "pending"})

        donor_end = await donations_uc.grant_donator(
            int(row["target_user_id"]),
            days,
            donor_user_id=donor_id,
            transaction_id=transaction_id,
        )
        await donations_repo.mark_success(
            transaction_id=transaction_id,
            approved_amount_thb=amount_thb,
            days_granted=days,
            donor_end=donor_end,
            reviewed_by=None,
            review_note=f"Paid on-chain: {match.amount_formatted} {match.asset} (memo {row['crypto_memo']}).",
            decision_source="ton_onchain",
            onchain_tx_hash=match.tx_hash,
        )

    return ORJSONResponse({"status": "paid", "tx_hash": match.tx_hash, "donor_end": donor_end})
