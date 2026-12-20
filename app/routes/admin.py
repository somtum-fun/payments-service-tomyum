"""Admin donation management routes (list, approve, reject)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import ORJSONResponse
from starlette import status
from starlette.requests import Request

from app import settings, users
from app.auth import (
    extract_basic_or_header_credentials,
    extract_session_token,
    has_valid_bot_token,
    osu_web_admin,
    request_user,
    resolve_session_user,
)
from app.database import database
from app.repositories import donations as donations_repo
from app.usecases import donations as donations_uc
from app.webhooks import format_transaction, notify_review

router = APIRouter()

_DONATION_STATUSES = {"pending", "success", "failed"}
_DONATION_PROVIDERS = {"truemoney", "promptpay", "stripe", "ton"}


async def _resolve_admin(request: Request, session_token: str | None) -> tuple[dict[str, Any], ORJSONResponse | None]:
    """Return `(admin_row, None)` or `({}, error_response)`."""
    if has_valid_bot_token(request):
        return {"id": None, "name": "Discord Bot"}, None

    if settings.IS_OSU_WEB:
        user_id = await request_user(request)
        admin = await users.fetch(user_id) if user_id is not None else None
        if admin is None:
            return {}, ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
        if not await osu_web_admin(request):
            return {}, ORJSONResponse({"status": "Forbidden"}, status_code=status.HTTP_403_FORBIDDEN)
        return admin, None

    token = session_token or extract_session_token(request)
    user_id = await resolve_session_user(token) if token else None
    if user_id is None:
        creds = extract_basic_or_header_credentials(request)
        if creds is not None:
            authed = await users.authenticate(creds[0], creds[1])
            if authed is not None:
                user_id = int(authed["id"])
    if user_id is None:
        return {}, ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)

    row = await database.fetch_one(
        f"SELECT id, name, priv FROM `{settings.BANCHO_DB_NAME}`.`users` WHERE id = :id",
        {"id": user_id},
    )
    if row is None:
        return {}, ORJSONResponse({"status": "Unauthorized"}, status_code=status.HTTP_401_UNAUTHORIZED)
    if not (int(row["priv"]) & int(settings.BANCHO_ADMIN_PRIV_MASK)):
        return {}, ORJSONResponse({"status": "Forbidden"}, status_code=status.HTTP_403_FORBIDDEN)
    return dict(row), None


@router.get("/admin/donations")
async def admin_donations(
    request: Request,
    session: str | None = Query(default=None),
    donation_status: str | None = Query(default=None, alias="status"),
    provider: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ORJSONResponse:
    _admin, err = await _resolve_admin(request, session)
    if err is not None:
        return err
    if donation_status is not None and donation_status not in _DONATION_STATUSES:
        return ORJSONResponse({"status": "Invalid donation status."}, status_code=status.HTTP_400_BAD_REQUEST)
    if provider is not None and provider not in _DONATION_PROVIDERS:
        return ORJSONResponse({"status": "Invalid donation provider."}, status_code=status.HTTP_400_BAD_REQUEST)
    rows, total = await donations_repo.fetch_many(
        status=donation_status,
        provider=provider,
        limit=limit,
        offset=offset,
    )
    return ORJSONResponse(
        {
            "status": "success",
            "transactions": [format_transaction(r) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    )


@router.post("/admin/donations/{transaction_id}/approve")
async def admin_approve_donation(
    request: Request,
    transaction_id: int = Path(..., ge=1),
    session: str | None = Query(default=None),
    actual_amount_thb: float | None = Body(default=None, ge=0),
    note: str | None = Body(default=None),
) -> ORJSONResponse:
    admin, err = await _resolve_admin(request, session)
    if err is not None:
        return err
    if note is not None and len(note) > 500:
        return ORJSONResponse({"status": "Review note must be at most 500 characters."}, status_code=status.HTTP_400_BAD_REQUEST)
    try:
        transaction = await donations_uc.approve_transaction(
            transaction_id=transaction_id,
            actor_id=admin.get("id"),
            actual_amount_thb=actual_amount_thb,
            review_note=note,
            decision_source="admin_dashboard",
            notify_discord_auto=False,
        )
    except donations_uc.DonationError as exc:
        return ORJSONResponse({"status": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)

    if not settings.IS_OSU_WEB and admin.get("id") is not None:
        try:
            await database.execute(
                f"INSERT INTO `{settings.BANCHO_DB_NAME}`.`logs` (`from`, `to`, `action`, `msg`, `time`) "
                "VALUES (:f, :t, :a, :m, NOW())",
                {
                    "f": admin["id"],
                    "t": transaction["target_user_id"],
                    "a": "donation_approve",
                    "m": f"Approved donation #{transaction_id} for {transaction['approved_amount_thb']} THB. Note: {note or 'none'}",
                },
            )
        except Exception:
            pass
    try:
        await notify_review(transaction, action="approved", actor_name=admin.get("name"))
    except Exception:
        pass
    return ORJSONResponse(
        {
            "status": "success",
            "message": "Donation approved.",
            "transaction": format_transaction(transaction),
        }
    )


@router.post("/admin/donations/{transaction_id}/reject")
async def admin_reject_donation(
    request: Request,
    transaction_id: int = Path(..., ge=1),
    session: str | None = Query(default=None),
    reason: str = Body(..., embed=True),
) -> ORJSONResponse:
    admin, err = await _resolve_admin(request, session)
    if err is not None:
        return err
    reason = reason.strip()
    if not reason or len(reason) > 500:
        return ORJSONResponse({"status": "Reason must be 1-500 characters."}, status_code=status.HTTP_400_BAD_REQUEST)
    try:
        transaction = await donations_uc.reject_transaction(
            transaction_id=transaction_id,
            actor_id=admin.get("id"),
            review_note=reason,
            decision_source="admin_dashboard",
        )
    except donations_uc.DonationError as exc:
        return ORJSONResponse({"status": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)

    if not settings.IS_OSU_WEB and admin.get("id") is not None:
        try:
            await database.execute(
                f"INSERT INTO `{settings.BANCHO_DB_NAME}`.`logs` (`from`, `to`, `action`, `msg`, `time`) "
                "VALUES (:f, :t, :a, :m, NOW())",
                {
                    "f": admin["id"],
                    "t": transaction["target_user_id"],
                    "a": "donation_reject",
                    "m": f"Rejected donation #{transaction_id}. Reason: {reason}",
                },
            )
        except Exception:
            pass
    try:
        await notify_review(transaction, action="rejected", actor_name=admin.get("name"))
    except Exception:
        pass
    return ORJSONResponse(
        {
            "status": "success",
            "message": "Donation rejected.",
            "transaction": format_transaction(transaction),
        }
    )
