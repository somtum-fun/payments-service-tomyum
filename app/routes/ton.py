"""Direct on-chain TON & USDT (TON Jetton) donation routes (`/donate/ton/*`)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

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


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@router.post("/donate/ton/checkout")
async def ton_donate_checkout(
    request: Request,
    amount_thb: float = Body(..., gt=0, embed=True),
    asset: str = Body(default="USDT", embed=True),
    target_user_id: int | None = Body(default=None, embed=True),
    target_username: str | None = Body(default=None, embed=True),
    anonymous: bool = Body(default=False, embed=True),
    message: str | None = Body(default=None, embed=True),
    charge_currency: str | None = Body(default=None, embed=True),
    charge_amount: float | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "TON crypto donations are not configured."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    donor_id = await request_user(
        request,
        target_user_id=target_user_id,
        target_username=target_username,
    )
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
    if charge_currency is not None and (charge_currency not in {"thb", "usd"} or not charge_amount or charge_amount <= 0):
        return ORJSONResponse({"status": "error", "message": "Unknown currency."}, status_code=status.HTTP_400_BAD_REQUEST)
    if message is not None and len(message) > 280:
        return ORJSONResponse(
            {"status": "error", "message": "Message must be at most 280 characters."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target_row = await users.resolve_target_user(
        donor_id=donor_id,
        target_user_id=target_user_id,
        target_username=target_username,
    )
    if target_row is None:
        return ORJSONResponse({"status": "error", "message": "Target user not found."}, status_code=status.HTTP_404_NOT_FOUND)
    target_id = int(target_row["id"])

    try:
        ton_adapter.configured_wallet_raw()
        quote = await ton_adapter.quote_amount(
            asset=asset_upper,
            amount_thb=amount_thb,
            charge_currency=charge_currency,
            charge_amount=charge_amount,
        )
    except ton_adapter.TonRateError as exc:
        return ORJSONResponse({"status": "error", "message": str(exc)}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    except ton_adapter.TonError as exc:
        print(f"[ton-donate] quote failed: {exc!r}", flush=True)
        return ORJSONResponse({"status": "error", "message": "Crypto donations are unavailable."}, status_code=status.HTTP_502_BAD_GATEWAY)

    ttl_seconds = settings.TON_QUOTE_TTL_SECONDS
    expires_at = _utc_now_naive() + timedelta(seconds=ttl_seconds)
    days_requested = donations_uc.calculate_days(amount_thb)

    memo = ""
    transaction_id = 0
    for _ in range(5):
        candidate_memo = ton_adapter.generate_memo(donor_id, prefix=settings.TON_DONATE_MEMO_PREFIX)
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
    return ORJSONResponse(
        {
            "status": "ok",
            "transaction_id": transaction_id,
            "target_user_id": target_id,
            "target_name": target_row["name"],
            "asset": quote.asset,
            "decimals": quote.decimals,
            "amount_units": quote.amount_units,
            "amount_formatted": quote.amount_formatted,
            "days_requested": days_requested,
            "memo": memo,
            "expires_in_seconds": ttl_seconds,
            "expires_at_unix": int(time.time()) + ttl_seconds,
            **links,
        }
    )


@router.post("/donate/ton/{transaction_id}/verify")
async def ton_donate_verify(
    request: Request,
    transaction_id: int = Path(..., ge=1),
) -> ORJSONResponse:
    if not settings.TON_ENABLED:
        return ORJSONResponse({"status": "disabled"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    row = await database.fetch_one(
        """
        SELECT id, status, donor_user_id, target_user_id, requested_amount_thb,
               crypto_asset, crypto_amount_units, crypto_memo, onchain_tx_hash, donor_end,
               TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_seconds,
               TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(), crypto_expires_at) AS ttl_seconds
        FROM donation_transactions
        WHERE id = :id AND provider = 'ton' AND store_order_id IS NULL
        """,
        {"id": transaction_id},
    )
    if row is None:
        return ORJSONResponse({"status": "not_found"}, status_code=status.HTTP_404_NOT_FOUND)

    donor_id = await request_user(request, target_user_id=int(row["donor_user_id"]))
    if donor_id is None:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
    if int(row["donor_user_id"]) != donor_id:
        return ORJSONResponse({"status": "not_found"}, status_code=status.HTTP_404_NOT_FOUND)

    if row["status"] == "success":
        return ORJSONResponse({"status": "paid", "tx_hash": row["onchain_tx_hash"], "donor_end": row["donor_end"]})
    if row["status"] != "pending":
        return ORJSONResponse({"status": row["status"]})

    asset = str(row["crypto_asset"] or "").upper()
    expected_units = int(row["crypto_amount_units"])
    memo = str(row["crypto_memo"])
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
        expected_units=expected_units,
        expected_memo=memo,
        min_timestamp=min_ts,
        wallet_raw=wallet_raw,
        used_tx_hashes=used_hashes,
        usdt_transfers=usdt_transfers,
        ton_transactions=ton_txs,
    )
    if check.match is None:
        if check.underpaid_units is not None:
            received_fmt = ton_adapter.format_units(asset, check.underpaid_units)
            expected_fmt = ton_adapter.format_units(asset, expected_units)
            return ORJSONResponse(
                {
                    "status": "underpaid",
                    "message": (
                        f"Detected {received_fmt} {asset} with memo {memo}, below the required {expected_fmt} {asset}."
                    ),
                }
            )
        ttl_sec = int(row["ttl_seconds"]) if row["ttl_seconds"] is not None else 1
        if ttl_sec <= 0:
            return ORJSONResponse({"status": "expired", "message": "This crypto quote has expired."})
        return ORJSONResponse({"status": "pending"})

    match = check.match
    settled = await donations_uc.settle_ton_direct_donation(
        transaction_id=transaction_id,
        tx_hash=match.tx_hash,
        asset=match.asset,
        amount_formatted=match.amount_formatted,
        memo=memo,
    )
    if settled is None:
        # Either concurrently settled or duplicate tx hash
        refreshed = await donations_repo.fetch_one(transaction_id)
        if refreshed is not None and refreshed["status"] == "success":
            return ORJSONResponse(
                {
                    "status": "paid",
                    "tx_hash": refreshed["onchain_tx_hash"],
                    "donor_end": refreshed["donor_end"],
                }
            )
        return ORJSONResponse({"status": "pending"})

    return ORJSONResponse(
        {
            "status": "paid",
            "tx_hash": match.tx_hash,
            "donor_end": settled["donor_end"],
            "days_granted": settled["days_granted"],
        }
    )


@router.post("/donate/ton/{transaction_id}/cancel")
async def ton_donate_cancel(
    request: Request,
    transaction_id: int = Path(..., ge=1),
) -> ORJSONResponse:
    row = await database.fetch_one(
        "SELECT id, status, donor_user_id FROM donation_transactions "
        "WHERE id = :id AND provider = 'ton' AND store_order_id IS NULL",
        {"id": transaction_id},
    )
    if row is None:
        return ORJSONResponse({"status": "not_found"}, status_code=status.HTTP_404_NOT_FOUND)

    donor_id = await request_user(request, target_user_id=int(row["donor_user_id"]))
    if donor_id is None or int(row["donor_user_id"]) != donor_id:
        return ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)

    if row["status"] == "success":
        return ORJSONResponse({"status": "paid"})

    await database.execute(
        """
        UPDATE donation_transactions
        SET status = 'failed',
            review_note = 'Cancelled by player.',
            decision_source = 'player_cancel'
        WHERE id = :id AND provider = 'ton' AND status = 'pending' AND donor_user_id = :user_id
        """,
        {"id": transaction_id, "user_id": donor_id},
    )
    return ORJSONResponse({"status": "cancelled"})
