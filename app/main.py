"""FastAPI app entry point for payments-service."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Body, FastAPI, Query
from fastapi.responses import ORJSONResponse
from starlette import status

from app import settings, users
from app.database import database
from app.routes import admin, promptpay, store, stripe, ton, truemoney


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings.validate_runtime_settings()
    await database.connect()
    # Background sweeps complete paid Stripe sessions / on-chain TON transfers even if a tab closed or webhook missed.
    sweeps: list[asyncio.Task[None]] = []
    if settings.STRIPE_ENABLED:
        sweeps.append(asyncio.create_task(store.sweep_stripe_orders()))
    if settings.TON_ENABLED:
        sweeps.append(asyncio.create_task(store.sweep_ton_orders()))
    yield
    for task in sweeps:
        task.cancel()
    await database.disconnect()


app = FastAPI(
    title="payments-service",
    default_response_class=ORJSONResponse,
    lifespan=lifespan,
)

app.include_router(truemoney.router)
if settings.PROMPTPAY_ENABLED:
    app.include_router(promptpay.router)
app.include_router(stripe.router)
app.include_router(ton.router)
if settings.IS_OSU_WEB:
    app.include_router(store.router)
app.include_router(admin.router)


@app.get("/health")
async def health() -> ORJSONResponse:
    return ORJSONResponse({"status": "ok", "backend": settings.BACKEND_MODE})


@app.get("/donate/providers")
async def donate_providers() -> ORJSONResponse:
    """Public capability descriptor for frontend donation UIs."""
    return ORJSONResponse(
        {
            "status": "ok",
            "backend": settings.BACKEND_MODE,
            "days_per_thb": settings.DONATION_DAYS_PER_THB,
            "providers": {
                "stripe": settings.STRIPE_ENABLED,
                "ton": settings.TON_ENABLED,
                "truemoney": settings.TRUEMONEY_ENABLED,
                "promptpay": settings.PROMPTPAY_ENABLED,
            },
        }
    )


@app.get("/donate/users/lookup")
async def donate_user_lookup(
    username: str | None = Query(default=None),
    user_id: int | None = Query(default=None, ge=1),
) -> ORJSONResponse:
    """Resolve a target recipient by username or user_id for gift / public donation UIs."""
    if user_id is not None:
        found = await users.fetch(user_id)
    elif username and username.strip():
        found = await users.fetch_by_username(username.strip())
    else:
        return ORJSONResponse(
            {"status": "error", "message": "Provide either username or user_id."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if found is None:
        return ORJSONResponse(
            {"status": "not_found", "message": "Player not found."},
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return ORJSONResponse({"status": "ok", "user": {"id": found["id"], "name": found["name"]}})


@app.post("/donate/auth/verify")
async def donate_auth_verify(
    username: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
) -> ORJSONResponse:
    """Verify player credentials against bancho.py (`bcrypt(md5(pw))`) or TomYum (`phpbb_users`)."""
    authed = await users.authenticate(username, password)
    if authed is None:
        return ORJSONResponse(
            {"status": "Unauthorized", "message": "Invalid username or password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    return ORJSONResponse({"status": "ok", "user": authed})
