"""Stripe Checkout + webhook routes."""
from __future__ import annotations

import stripe as stripe_lib
from fastapi import APIRouter, Body, Request
from fastapi.responses import ORJSONResponse
from starlette import status

from app import settings, users
from app.adapters import stripe as stripe_adapter
from app.auth import request_user
from app.database import database
from app.repositories import donations as donations_repo
from app.usecases import donations as donations_uc

router = APIRouter()


@router.post("/donate/stripe/checkout")
async def stripe_checkout(
    request: Request,
    amount_thb: float = Body(..., gt=0, embed=True),
    target_user_id: int | None = Body(default=None, embed=True),
    target_username: str | None = Body(default=None, embed=True),
    anonymous: bool = Body(default=False, embed=True),
    message: str | None = Body(default=None, embed=True),
) -> ORJSONResponse:
    if not settings.STRIPE_ENABLED:
        return ORJSONResponse(
            {"status": "disabled", "message": "Stripe is not configured."},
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
        return ORJSONResponse({"status": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)

    if message is not None and len(message) > 280:
        return ORJSONResponse({"status": "Message must be at most 280 characters."}, status_code=status.HTTP_400_BAD_REQUEST)

    target_row = await users.resolve_target_user(
        donor_id=donor_id,
        target_user_id=target_user_id,
        target_username=target_username,
    )
    if target_row is None:
        return ORJSONResponse({"status": "Target user not found."}, status_code=status.HTTP_404_NOT_FOUND)
    target_id = int(target_row["id"])

    try:
        result = await stripe_adapter.create_checkout_session(
            amount_thb=amount_thb,
            donor_user_id=donor_id,
            target_user_id=target_id,
            target_name=str(target_row["name"]),
            success_url=(
                f"{settings.SUPPORT_URL}{'&' if '?' in settings.SUPPORT_URL else '?'}"
                "stripe=success&session_id={CHECKOUT_SESSION_ID}"
            ),
            cancel_url=settings.SUPPORT_URL,
        )
    except Exception as exc:
        print(f"[stripe] create_checkout_session failed: {exc!r}", flush=True)
        return ORJSONResponse(
            {"status": "error", "message": "Failed to create Stripe session."},
            status_code=status.HTTP_502_BAD_GATEWAY,
        )

    days_requested = donations_uc.calculate_days(amount_thb)
    await donations_repo.create(
        provider="stripe",
        donor_user_id=donor_id,
        target_user_id=target_id,
        requested_amount_thb=amount_thb,
        days_requested=days_requested,
        status="pending",
        anonymous=bool(anonymous) and target_id != donor_id,
        message=message,
        provider_reference=result["session_id"],
    )

    return ORJSONResponse({"status": "ok", "url": result["url"], "session_id": result["session_id"]})


@router.post("/donate/stripe/webhook")
async def stripe_webhook(request: Request) -> ORJSONResponse:
    """Stripe sends checkout.session.completed / async_payment_succeeded here when payment settles."""
    if not settings.STRIPE_ENABLED:
        return ORJSONResponse({"status": "disabled"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    if not settings.STRIPE_WEBHOOK_SECRET:
        return ORJSONResponse({"status": "webhook secret not configured"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        event = stripe_adapter.construct_webhook_event(payload, sig_header)
    except stripe_lib.SignatureVerificationError:
        return ORJSONResponse({"status": "invalid signature"}, status_code=status.HTTP_400_BAD_REQUEST)

    if event["type"] in ("checkout.session.expired", "checkout.session.async_payment_failed"):
        session_obj = event["data"]["object"]
        row = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE provider = 'stripe' AND provider_reference = :ref AND status = 'pending'",
            {"ref": session_obj["id"]},
        )
        if row:
            note = (
                "Stripe checkout session expired."
                if event["type"] == "checkout.session.expired"
                else "Stripe async payment failed."
            )
            await donations_repo.mark_failed(
                transaction_id=int(row["id"]),
                reviewed_by=None,
                review_note=note,
                decision_source="stripe_auto",
            )
        return ORJSONResponse({"status": "ok"})

    if event["type"] not in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        return ORJSONResponse({"status": "ignored"})

    session_obj = event["data"]["object"]
    if event["type"] == "checkout.session.completed" and session_obj.get("payment_status") != "paid":
        return ORJSONResponse({"status": "unpaid"})
    stripe_session_id: str = session_obj["id"]
    metadata: dict = session_obj.get("metadata") or {}

    row = await database.fetch_one(
        "SELECT id FROM donation_transactions WHERE provider = 'stripe' AND provider_reference = :ref AND status = 'pending'",
        {"ref": stripe_session_id},
    )
    if row is None:
        handled = await database.fetch_one(
            "SELECT id FROM donation_transactions WHERE provider = 'stripe' AND provider_reference = :ref",
            {"ref": stripe_session_id},
        )
        if handled is not None:
            return ORJSONResponse({"status": "already_processed"})
        return ORJSONResponse({"status": "not_found"}, status_code=status.HTTP_404_NOT_FOUND)

    transaction_id = int(row["id"])
    amount_thb = float(metadata.get("amount_thb") or session_obj.get("amount_total", 0) / 100)

    if metadata.get("store_order_id"):
        order_id = int(metadata["store_order_id"])
        try:
            await donations_uc.mark_store_order_paid(
                order_id=order_id,
                provider="stripe",
                reference=stripe_session_id,
                amount_thb=amount_thb,
            )
        except Exception as exc:
            print(f"[webhook] store order {order_id} not completed yet (tx {transaction_id}): {exc!r}", flush=True)
            return ORJSONResponse({"status": "retry"}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
        await donations_repo.mark_success(
            transaction_id=transaction_id,
            approved_amount_thb=amount_thb,
            days_granted=0,
            donor_end=0,
            reviewed_by=None,
            review_note=f"Store order #{order_id}.",
            decision_source="stripe_auto",
        )
        return ORJSONResponse({"status": "ok"})

    try:
        await donations_uc.approve_transaction(
            transaction_id=transaction_id,
            actor_id=None,
            actual_amount_thb=amount_thb,
            review_note="Stripe payment confirmed.",
            decision_source="stripe_auto",
        )
    except donations_uc.DonationError as exc:
        return ORJSONResponse({"status": "skipped", "reason": str(exc)})

    return ORJSONResponse({"status": "ok"})
