"""Comprehensive unit and integration tests for dual-backend support:
- bancho.py (`BACKEND_MODE=bancho`)
- TomYum-OSS + osu-web-tomyum (`BACKEND_MODE=tomyum` / `PAYMENTS_BACKEND=osu-web`)
"""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import re
import time
from typing import Any, AsyncIterator
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import bcrypt
from fastapi import FastAPI
from fastapi.responses import ORJSONResponse
import httpx
import orjson
from PIL import Image

from app import auth, database as db_module, settings, users
from app.adapters import ton as ton_adapter
from app.repositories import donations as donations_repo
from app.routes import admin, promptpay, store, stripe as stripe_routes, ton as ton_routes, truemoney as truemoney_routes
from app.usecases import donations as donations_uc

TEST_WALLET_RAW = "0:2222222222222222222222222222222222222222222222222222222222222222"
TEST_WALLET_UQ = ton_adapter.format_ton_friendly(TEST_WALLET_RAW, bounceable=False)
TEST_SENDER_RAW = "0:1313592d9771b084c6589d78da7802f83c1e83c7ba8fb4b943d77e12dd93a9ad"


def _bancho_pw_hash(plain_password: str, *, prefix_2y: bool = False) -> str:
    md5_hex = hashlib.md5(plain_password.encode("utf-8")).hexdigest().encode("ascii")
    hashed = bcrypt.hashpw(md5_hex, bcrypt.gensalt(rounds=4))
    if prefix_2y:
        hashed = b"$2y$" + hashed[4:]
    return hashed.decode("ascii")


def _phpbb_pw_hash(plain_password: str) -> str:
    hashed = bcrypt.hashpw(plain_password.encode("utf-8"), bcrypt.gensalt(rounds=4))
    return (b"$2y$" + hashed[4:]).decode("ascii")


def _basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(30, 144, 255)).save(buf, format="PNG")
    return buf.getvalue()


class FakeDatabase:
    """In-memory relational test double matching the SQL queries executed by payments-service."""

    def __init__(self, *, now_unix: int = 1_800_000_000) -> None:
        self.now_unix = now_unix
        self.bancho_users: dict[int, dict[str, Any]] = {}
        self.bancho_sessions: dict[str, dict[str, Any]] = {}
        self.phpbb_users: dict[int, dict[str, Any]] = {}
        self.transactions: dict[int, dict[str, Any]] = {}
        self.logs: list[dict[str, Any]] = []
        self.activities: list[dict[str, Any]] = []
        self._next_tx_id = 1

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    def _user_name(self, uid: int | None) -> str | None:
        if uid is None:
            return None
        if settings.IS_OSU_WEB:
            u = self.phpbb_users.get(int(uid))
            return u["username"] if u else None
        u = self.bancho_users.get(int(uid))
        return u["name"] if u else None

    def _joined_tx(self, tx: dict[str, Any]) -> dict[str, Any] | None:
        donor_name = self._user_name(tx["donor_user_id"])
        target_name = self._user_name(tx["target_user_id"])
        if donor_name is None or target_name is None:
            return None
        return {
            **tx,
            "donor_name": donor_name,
            "target_name": target_name,
            "reviewed_by_name": self._user_name(tx.get("reviewed_by")),
        }

    async def fetch_one(self, query: str, values: dict[str, Any] | None = None) -> dict[str, Any] | None:
        params = values or {}
        q = " ".join(query.split())

        # 1. bancho.py sessions
        if ".`sessions`" in q:
            sess = self.bancho_sessions.get(str(params.get("token") or ""))
            if not sess:
                return None
            exp = sess.get("expires_at_unix")
            if exp is not None and exp <= self.now_unix:
                return None
            return {"userid": sess["userid"]}

        # 2. TomYum / osu-web phpbb_users
        if ".`phpbb_users`" in q:
            if "UNIX_TIMESTAMP(osu_subscriptionexpiry) AS donor_end" in q:
                u = self.phpbb_users.get(int(params["id"]))
                if not u:
                    return None
                exp_dt: datetime | None = u.get("osu_subscriptionexpiry")
                ts = int(exp_dt.replace(tzinfo=timezone.utc).timestamp()) if exp_dt else None
                return {"donor_end": ts}
            if "WHERE user_id = :id" in q:
                u = self.phpbb_users.get(int(params["id"]))
                if not u:
                    return None
                return {
                    "id": u["user_id"],
                    "user_id": u["user_id"],
                    "name": u["username"],
                    "username_clean": u["username_clean"],
                    "user_password": u.get("user_password", ""),
                    "osu_subscriber": u.get("osu_subscriber", 0),
                    "osu_subscriptionexpiry": u.get("osu_subscriptionexpiry"),
                }
            if "WHERE username_clean = :clean" in q:
                for u in self.phpbb_users.values():
                    if u["username_clean"] == params["clean"] or u["username"] == params["name"]:
                        return {
                            "id": u["user_id"],
                            "user_id": u["user_id"],
                            "name": u["username"],
                            "username_clean": u["username_clean"],
                            "user_password": u.get("user_password", ""),
                            "osu_subscriber": u.get("osu_subscriber", 0),
                            "osu_subscriptionexpiry": u.get("osu_subscriptionexpiry"),
                        }
                return None

        # 3. bancho.py users
        if ".`users`" in q and "FROM donation_transactions" not in q:
            if "WHERE id = :id" in q:
                u = self.bancho_users.get(int(params["id"]))
                return dict(u) if u else None
            if "WHERE safe_name = :safe_name" in q:
                for u in self.bancho_users.values():
                    if u["safe_name"] == params["safe_name"] or u["name"] == params["name"]:
                        return dict(u)
                return None

        # 4. donation_transactions joined fetch
        if "FROM donation_transactions dt" in q:
            if "WHERE dt.id = :id" in q:
                tx = self.transactions.get(int(params["id"]))
                return self._joined_tx(tx) if tx else None
            if "WHERE dt.slip_token = :slip_token" in q:
                for tx in self.transactions.values():
                    if tx.get("slip_token") == params["slip_token"]:
                        return self._joined_tx(tx)
                return None

        # 5. Direct donation_transactions queries
        if "FROM donation_transactions" in q:
            if "WHERE crypto_memo = :memo" in q:
                for tx in self.transactions.values():
                    if tx.get("crypto_memo") == params["memo"]:
                        return dict(tx)
                return None
            if "WHERE onchain_tx_hash = :h" in q:
                for tx in self.transactions.values():
                    if tx.get("onchain_tx_hash") == params["h"]:
                        return dict(tx)
                return None
            if "WHERE provider = 'stripe' AND provider_reference = :ref AND status = 'pending'" in q:
                for tx in self.transactions.values():
                    if (
                        tx["provider"] == "stripe"
                        and tx.get("provider_reference") == params["ref"]
                        and tx["status"] == "pending"
                    ):
                        return dict(tx)
                return None
            if "WHERE provider = 'stripe' AND provider_reference = :ref" in q:
                for tx in self.transactions.values():
                    if tx["provider"] == "stripe" and tx.get("provider_reference") == params["ref"]:
                        return dict(tx)
                return None
            if "WHERE provider = 'ton' AND status = 'success' AND store_order_id = :order_id" in q:
                for tx in self.transactions.values():
                    if (
                        tx["provider"] == "ton"
                        and tx["status"] == "success"
                        and tx.get("store_order_id") == params["order_id"]
                    ):
                        return dict(tx)
                return None
            if "AND store_order_id = :order_id AND donor_user_id = :user_id AND crypto_asset = :asset" in q:
                now_dt = datetime.fromtimestamp(self.now_unix, tz=timezone.utc).replace(tzinfo=None)
                matches = [
                    tx
                    for tx in self.transactions.values()
                    if tx["provider"] == "ton"
                    and tx["status"] == "pending"
                    and tx.get("store_order_id") == params["order_id"]
                    and tx["donor_user_id"] == params["user_id"]
                    and tx.get("crypto_asset") == params["asset"]
                    and float(tx["requested_amount_thb"]) == float(params["amount_thb"])
                    and tx.get("crypto_expires_at") is not None
                    and (tx["crypto_expires_at"] - now_dt).total_seconds() > 90
                ]
                if not matches:
                    return None
                latest = sorted(matches, key=lambda r: r["id"], reverse=True)[0]
                ttl_sec = int((latest["crypto_expires_at"] - now_dt).total_seconds())
                return {**latest, "ttl_seconds": ttl_sec}
            if "WHERE id = :id" in q:
                tx = self.transactions.get(int(params["id"]))
                if not tx:
                    return None
                if "AND store_order_id IS NULL" in q and tx.get("store_order_id") is not None:
                    return None
                if "AND provider = 'ton'" in q and tx["provider"] != "ton":
                    return None
                now_dt = datetime.fromtimestamp(self.now_unix, tz=timezone.utc).replace(tzinfo=None)
                exp = tx.get("crypto_expires_at")
                ttl_sec = int((exp - now_dt).total_seconds()) if exp else 1800
                return {**tx, "age_seconds": 30, "ttl_seconds": ttl_sec}

        raise AssertionError(f"Unhandled fetch_one query: {q}")

    async def fetch_all(self, query: str, values: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = values or {}
        q = " ".join(query.split())

        if "SELECT onchain_tx_hash FROM donation_transactions" in q:
            return [
                {"onchain_tx_hash": tx["onchain_tx_hash"]}
                for tx in self.transactions.values()
                if tx.get("onchain_tx_hash")
            ]

        if "FROM donation_transactions WHERE provider = 'ton' AND status = 'pending'" in q:
            now_dt = datetime.fromtimestamp(self.now_unix, tz=timezone.utc).replace(tzinfo=None)
            out: list[dict[str, Any]] = []
            for tx in sorted(self.transactions.values(), key=lambda r: r["id"], reverse=True):
                if tx["provider"] != "ton" or tx["status"] != "pending":
                    continue
                if not (tx.get("crypto_asset") and tx.get("crypto_amount_units") and tx.get("crypto_memo")):
                    continue
                if "AND store_order_id = :order_id" in q and tx.get("store_order_id") != params["order_id"]:
                    continue
                exp = tx.get("crypto_expires_at")
                ttl_sec = int((exp - now_dt).total_seconds()) if exp else 1800
                out.append({**tx, "age_seconds": 30, "ttl_seconds": ttl_sec})
            return out

        if "FROM donation_transactions WHERE provider = 'stripe' AND status = 'pending'" in q:
            out = [
                dict(tx)
                for tx in self.transactions.values()
                if tx["provider"] == "stripe" and tx["status"] == "pending"
            ]
            if "AND store_order_id = :order_id" in q:
                out = [tx for tx in out if tx.get("store_order_id") == params["order_id"]]
            return out

        if "FROM donation_transactions dt" in q:
            out = []
            for tx in sorted(self.transactions.values(), key=lambda r: r["id"], reverse=True):
                if "dt.status = :status" in q and tx["status"] != params["status"]:
                    continue
                if "dt.provider = :provider" in q and tx["provider"] != params["provider"]:
                    continue
                joined = self._joined_tx(tx)
                if joined:
                    out.append(joined)
            offset = int(params.get("offset", 0))
            limit = int(params.get("limit", 50))
            return out[offset : offset + limit]

        raise AssertionError(f"Unhandled fetch_all query: {q}")

    async def fetch_val(self, query: str, values: dict[str, Any] | None = None) -> Any:
        params = values or {}
        q = " ".join(query.split())
        if "SELECT COUNT(*) FROM donation_transactions dt" in q:
            count = 0
            for tx in self.transactions.values():
                if "dt.status = :status" in q and tx["status"] != params["status"]:
                    continue
                if "dt.provider = :provider" in q and tx["provider"] != params["provider"]:
                    continue
                count += 1
            return count
        raise AssertionError(f"Unhandled fetch_val query: {q}")

    async def execute(self, query: str, values: dict[str, Any] | None = None) -> int:
        params = values or {}
        q = " ".join(query.split())

        if "INSERT INTO donation_transactions" in q:
            tx_id = self._next_tx_id
            self._next_tx_id += 1
            now_dt = datetime.fromtimestamp(self.now_unix, tz=timezone.utc).replace(tzinfo=None)
            self.transactions[tx_id] = {
                "id": tx_id,
                "provider": params["provider"],
                "status": params["status"],
                "donor_user_id": int(params["donor_user_id"]),
                "target_user_id": int(params["target_user_id"]),
                "store_order_id": params.get("store_order_id"),
                "requested_amount_thb": float(params["requested_amount_thb"]),
                "approved_amount_thb": None,
                "days_requested": float(params["days_requested"]),
                "days_granted": None,
                "donor_end": None,
                "anonymous": bool(params["anonymous"]),
                "message": params.get("message"),
                "provider_reference": params.get("provider_reference"),
                "crypto_asset": params.get("crypto_asset"),
                "crypto_amount_units": params.get("crypto_amount_units"),
                "crypto_memo": params.get("crypto_memo"),
                "crypto_expires_at": params.get("crypto_expires_at"),
                "onchain_tx_hash": None,
                "slip_path": params.get("slip_path"),
                "slip_token": params.get("slip_token"),
                "reviewed_by": None,
                "reviewed_at": None,
                "review_note": None,
                "decision_source": None,
                "created_at": now_dt,
                "updated_at": now_dt,
            }
            return tx_id

        if "UPDATE donation_transactions SET status = 'success'" in q:
            tx = self.transactions.get(int(params["id"]))
            if not tx or tx["status"] != "pending":
                return 0
            tx["status"] = "success"
            tx["approved_amount_thb"] = float(params["approved_amount_thb"])
            tx["days_granted"] = float(params["days_granted"])
            tx["donor_end"] = int(params["donor_end"])
            tx["reviewed_by"] = params["reviewed_by"]
            tx["reviewed_at"] = params["reviewed_at"] or tx["reviewed_at"]
            tx["review_note"] = params["review_note"]
            tx["decision_source"] = params["decision_source"]
            if "onchain_tx_hash" in params:
                tx["onchain_tx_hash"] = params["onchain_tx_hash"]
            return 1

        if "UPDATE donation_transactions SET status = 'failed'" in q:
            if "WHERE id = :id AND status = 'pending'" in q:
                tx = self.transactions.get(int(params["id"]))
                if not tx or tx["status"] != "pending":
                    return 0
                tx["status"] = "failed"
                tx["reviewed_by"] = params.get("reviewed_by")
                tx["reviewed_at"] = params.get("reviewed_at") or tx["reviewed_at"]
                tx["review_note"] = params.get("review_note")
                tx["decision_source"] = params.get("decision_source")
                return 1
            if "decision_source = 'ton_expired'" in q:
                return 0
            if "decision_source = 'ton_superseded'" in q:
                changed = 0
                for tx in self.transactions.values():
                    if (
                        tx["provider"] == "ton"
                        and tx["status"] == "pending"
                        and tx.get("store_order_id") == params["order_id"]
                        and tx["id"] != params["id"]
                    ):
                        tx["status"] = "failed"
                        tx["review_note"] = params["note"]
                        tx["decision_source"] = "ton_superseded"
                        changed += 1
                return changed
            if "decision_source = 'player_cancel'" in q:
                changed = 0
                for tx in self.transactions.values():
                    if tx["provider"] == "ton" and tx["status"] == "pending" and tx["donor_user_id"] == params["user_id"]:
                        if ("order_id" in params and tx.get("store_order_id") == params["order_id"]) or (
                            "id" in params and tx["id"] == params["id"]
                        ):
                            tx["status"] = "failed"
                            tx["decision_source"] = "player_cancel"
                            changed += 1
                return changed

        # bancho.py atomic donor_end + priv update
        if "UPDATE" in q and ".`users` SET donor_end = GREATEST(UNIX_TIMESTAMP(), COALESCE(donor_end, 0)) + :added_seconds" in q:
            u = self.bancho_users[int(params["id"])]
            base = max(self.now_unix, int(u.get("donor_end") or 0))
            u["donor_end"] = base + int(params["added_seconds"])
            u["priv"] = int(u.get("priv") or 0) | int(params["priv_bit"])
            return 1

        # TomYum direct phpbb_users update
        if "UPDATE" in q and ".`phpbb_users` SET osu_subscriber = 1" in q:
            u = self.phpbb_users[int(params["id"])]
            now_dt = datetime.fromtimestamp(self.now_unix, tz=timezone.utc).replace(tzinfo=None)
            cur_exp = u.get("osu_subscriptionexpiry")
            base_dt = cur_exp if (cur_exp is not None and cur_exp > now_dt) else now_dt
            u["osu_subscriber"] = 1
            u["osu_subscriptionexpiry"] = base_dt + timedelta(seconds=int(params["added_seconds"]))
            return 1

        if ".`logs`" in q:
            self.logs.append(dict(params))
            return 1
        if ".`player_activity`" in q:
            self.activities.append(dict(params))
            return 1

        raise AssertionError(f"Unhandled execute query: {q}")


def _build_test_app() -> FastAPI:
    from app import main as app_main

    test_app = FastAPI(default_response_class=ORJSONResponse)
    test_app.include_router(truemoney_routes.router)
    test_app.include_router(promptpay.router)
    test_app.include_router(stripe_routes.router)
    test_app.include_router(ton_routes.router)
    test_app.include_router(store.router)
    test_app.include_router(admin.router)
    test_app.add_api_route("/health", app_main.health, methods=["GET"])
    test_app.add_api_route("/donate/providers", app_main.donate_providers, methods=["GET"])
    test_app.add_api_route("/donate/users/lookup", app_main.donate_user_lookup, methods=["GET"])
    test_app.add_api_route("/donate/auth/verify", app_main.donate_auth_verify, methods=["POST"])
    return test_app


class DualBackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.base_now = int(time.time())
        self.fake_db = FakeDatabase(now_unix=self.base_now)
        self._db_patchers = [
            patch.object(db_module, "database", self.fake_db),
            patch.object(users, "database", self.fake_db),
            patch.object(auth, "database", self.fake_db),
            patch.object(donations_repo, "database", self.fake_db),
            patch.object(donations_uc, "database", self.fake_db),
            patch.object(store, "database", self.fake_db),
            patch.object(stripe_routes, "database", self.fake_db),
            patch.object(ton_routes, "database", self.fake_db),
            patch.object(admin, "database", self.fake_db),
        ]
        for p in self._db_patchers:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._db_patchers):
            p.stop()

    def test_backend_mode_resolution_and_backward_compatibility(self) -> None:
        self.assertEqual(settings.resolve_backend_mode("tomyum", {}), "tomyum")
        self.assertEqual(settings.resolve_backend_mode("osu-web", {}), "tomyum")
        self.assertEqual(settings.resolve_backend_mode("bancho", {}), "bancho")
        self.assertEqual(
            settings.resolve_backend_mode(
                "auto",
                {"OSU_WEB_INTERNAL_URL": "http://osu-web:8080", "OSU_WEB_INTEROP_SECRET": "sec"},
            ),
            "tomyum",
        )
        self.assertEqual(
            settings.resolve_backend_mode("auto", {"TOMYUM_STORE_HMAC_SECRET": "sec"}),
            "tomyum",
        )
        self.assertEqual(settings.resolve_backend_mode("auto", {}), "bancho")

    async def test_bancho_user_lookup_and_bcrypt_md5_verification(self) -> None:
        self.fake_db.bancho_users[101] = {
            "id": 101,
            "name": "Cookiezi Test",
            "safe_name": "cookiezi_test",
            "pw_bcrypt": _bancho_pw_hash("hunter2-secret", prefix_2y=True),
            "priv": 3,  # UNRESTRICTED | VERIFIED
            "donor_end": 0,
        }
        with patch.multiple(
            settings,
            BACKEND_MODE="bancho",
            IS_TOMYUM=False,
            IS_OSU_WEB=False,
            IS_BANCHO=True,
            BANCHO_DB_NAME="bancho",
        ):
            by_id = await users.fetch(101)
            self.assertIsNotNone(by_id)
            assert by_id is not None
            self.assertEqual(by_id["name"], "Cookiezi Test")

            # Lookup by spaced/mixed-case username normalizes to safe_name ("cookiezi_test")
            by_name = await users.fetch_by_username("  Cookiezi Test ")
            self.assertIsNotNone(by_name)
            assert by_name is not None
            self.assertEqual(by_name["id"], 101)

            # Valid password passes bcrypt(md5(pw)) check (even with $2y$ prefix)
            authed = await users.authenticate("Cookiezi Test", "hunter2-secret")
            self.assertIsNotNone(authed)
            assert authed is not None
            self.assertEqual(authed["id"], 101)
            self.assertNotIn("pw_bcrypt", authed)

            # Wrong password fails
            self.assertIsNone(await users.authenticate("Cookiezi Test", "wrong-password"))
            # Raw bcrypt(plain) without inner MD5 must NOT match bancho's bcrypt(md5(plain))
            raw_bcrypt = bcrypt.hashpw(b"hunter2-secret", bcrypt.gensalt(rounds=4)).decode("ascii")
            self.assertFalse(users.verify_bancho_password("hunter2-secret", raw_bcrypt))

    async def test_bancho_all_four_rails_donor_end_extension_priv_bitmask_and_idempotency(self) -> None:
        # User 201: brand-new donor (donor_end = 0, priv = 3)
        self.fake_db.bancho_users[201] = {
            "id": 201,
            "name": "PlayerOne",
            "safe_name": "playerone",
            "pw_bcrypt": _bancho_pw_hash("pass201"),
            "priv": 3,
            "donor_end": 0,
        }
        # User 202: regular supporter (priv = 3 | 16 = 19) — MUST NOT have admin privileges!
        self.fake_db.bancho_users[202] = {
            "id": 202,
            "name": "SupporterNotAdmin",
            "safe_name": "supporternotadmin",
            "pw_bcrypt": _bancho_pw_hash("pass202"),
            "priv": 3 | 16,
            "donor_end": self.base_now + 500_000,
        }
        # User 1: staff administrator (priv = 3 | (1 << 13))
        self.fake_db.bancho_users[1] = {
            "id": 1,
            "name": "AdminStaff",
            "safe_name": "adminstaff",
            "pw_bcrypt": _bancho_pw_hash("adminpass"),
            "priv": 3 | (1 << 13),
            "donor_end": 0,
        }
        self.fake_db.bancho_sessions["sess_player201"] = {"userid": 201, "expires_at_unix": self.base_now + 100_000}
        self.fake_db.bancho_sessions["sess_supporter202"] = {"userid": 202, "expires_at_unix": self.base_now + 100_000}
        self.fake_db.bancho_sessions["sess_admin1"] = {"userid": 1, "expires_at_unix": self.base_now + 100_000}

        fake_rates = {
            "ton_usd": ton_adapter.Decimal("2.00"),
            "ton_thb": ton_adapter.Decimal("50.00"),
            "usdt_usd": ton_adapter.Decimal("1.00"),
            "usdt_thb": ton_adapter.Decimal("25.00"),
        }

        with patch.multiple(
            settings,
            BACKEND_MODE="bancho",
            IS_TOMYUM=False,
            IS_OSU_WEB=False,
            IS_BANCHO=True,
            BANCHO_DB_NAME="bancho",
            BANCHO_SUPPORTER_PRIV_BIT=4,
            BANCHO_ADMIN_PRIV_MASK=(1 << 13) | (1 << 14),
            DONATION_DAYS_PER_THB=1.0,  # 1 THB = 1 day (86400s) for crisp math assertions
            STRIPE_ENABLED=True,
            STRIPE_SECRET_KEY="sk_test_placeholder",
            STRIPE_WEBHOOK_SECRET="whsec_test_placeholder",
            TON_ENABLED=True,
            TON_WALLET_ADDRESS=TEST_WALLET_UQ,
            TRUEMONEY_ENABLED=True,
            TRUEMONEY_PHONE="0800000000",
            PROMPTPAY_ENABLED=True,
        ):
            app = _build_test_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # --- RAIL 1: Stripe Checkout (Basic Auth bcrypt(md5(pw))) + Webhook + Idempotency ---
                with patch.object(
                    stripe_routes.stripe_adapter,
                    "create_checkout_session",
                    AsyncMock(return_value={"session_id": "cs_test_bancho_1", "url": "https://checkout.stripe.com/c/pay/cs_test_bancho_1"}),
                ):
                    res = await client.post(
                        "/donate/stripe/checkout",
                        json={"amount_thb": 30.0},
                        headers={"Authorization": _basic_auth_header("PlayerOne", "pass201")},
                    )
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.json()["session_id"], "cs_test_bancho_1")

                # Unpaid async checkout.session.completed MUST NOT grant perks prematurely
                unpaid_event = {
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_test_bancho_1",
                            "payment_status": "unpaid",
                            "metadata": {"amount_thb": "30.0"},
                        }
                    },
                }
                with patch.object(stripe_routes.stripe_adapter, "construct_webhook_event", return_value=unpaid_event):
                    res_unpaid = await client.post(
                        "/donate/stripe/webhook",
                        content=b"{}",
                        headers={"stripe-signature": "t=1,v1=fake"},
                    )
                    self.assertEqual(res_unpaid.json()["status"], "unpaid")
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], 0)
                    self.assertEqual(self.fake_db.bancho_users[201]["priv"], 3)

                # Paid webhook grants 30 days from now_unix (1_800_000_000 + 30 * 86400) and sets priv |= 4 (3 | 4 = 7)
                paid_event = {
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_test_bancho_1",
                            "payment_status": "paid",
                            "metadata": {"amount_thb": "30.0"},
                        }
                    },
                }
                with patch.object(stripe_routes.stripe_adapter, "construct_webhook_event", return_value=paid_event):
                    res_paid = await client.post(
                        "/donate/stripe/webhook",
                        content=b"{}",
                        headers={"stripe-signature": "t=1,v1=fake"},
                    )
                    self.assertEqual(res_paid.status_code, 200)
                    self.assertEqual(res_paid.json()["status"], "ok")
                    expected_after_stripe = self.base_now + (30 * 86400)
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_stripe)
                    self.assertEqual(self.fake_db.bancho_users[201]["priv"], 7)

                    # Retried Stripe webhook is 100% idempotent (no double-grant!)
                    res_dup = await client.post(
                        "/donate/stripe/webhook",
                        content=b"{}",
                        headers={"stripe-signature": "t=1,v1=fake"},
                    )
                    self.assertEqual(res_dup.status_code, 200)
                    self.assertEqual(res_dup.json()["status"], "already_processed")
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_stripe)

                # --- RAIL 2: Direct On-Chain USDT (TON) + sweep_ton_orders() auto-confirm + Active Donor Extension ---
                with patch.object(ton_adapter, "fetch_rates", AsyncMock(return_value=fake_rates)):
                    ton_res = await client.post(
                        "/donate/ton/checkout",
                        json={"amount_thb": 50.0, "asset": "USDT"},
                        headers={"Cookie": "session=sess_player201"},
                    )
                    self.assertEqual(ton_res.status_code, 200)
                    ton_quote = ton_res.json()
                    self.assertEqual(ton_quote["amount_formatted"], "2.00")
                    self.assertEqual(ton_quote["amount_units"], 2_000_000)
                    memo = ton_quote["memo"]
                    ton_tx_id = ton_quote["transaction_id"]

                onchain_usdt_feed = [
                    {
                        "transaction_hash": "onchainBanchoUsdt1=",
                        "transaction_now": self.base_now + 10,
                        "transaction_aborted": False,
                        "source": TEST_SENDER_RAW,
                        "destination": TEST_WALLET_RAW,
                        "jetton_master": ton_adapter.USDT_JETTON_MASTER_RAW,
                        "amount": "2000000",
                        "decoded_forward_payload": {"@type": "text_comment", "comment": memo},
                    }
                ]
                with patch.object(
                    ton_adapter,
                    "fetch_recent_onchain_activity",
                    AsyncMock(return_value=(onchain_usdt_feed, [])),
                ):
                    # Background sweep settles the direct donation even before browser polls /verify!
                    sweep_res = await store.sync_ton_orders()
                    self.assertEqual(sweep_res["completed_donations"], [ton_tx_id])
                    expected_after_ton = expected_after_stripe + (50 * 86400)
                    # Active donor_end was extended, NOT overwritten from now_unix!
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_ton)

                    # Subsequent browser verify & second sweep are 100% idempotent
                    verify_res = await client.post(
                        f"/donate/ton/{ton_tx_id}/verify",
                        headers={"Cookie": "session=sess_player201"},
                    )
                    self.assertEqual(verify_res.status_code, 200)
                    self.assertEqual(verify_res.json()["status"], "paid")
                    sweep_again = await store.sync_ton_orders()
                    self.assertEqual(sweep_again["completed_donations"], [])
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_ton)

                # --- RAIL 3: TrueMoney Voucher (`/donate/truemoney/redeem`) ---
                with patch.object(
                    truemoney_routes.truemoney,
                    "redeem_voucher",
                    AsyncMock(return_value={"status": "SUCCESS", "amount": 20}),
                ):
                    tm_res = await client.post(
                        "/donate/truemoney/redeem",
                        json={"voucher_code": "TMVOUCHER123"},
                        headers={"Cookie": "session=sess_player201"},
                    )
                    self.assertEqual(tm_res.status_code, 200)
                    self.assertEqual(tm_res.json()["status"], "success")
                    expected_after_tm = expected_after_ton + (20 * 86400)
                    self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_tm)

                # --- RAIL 4: PromptPay Slip Upload + Admin Privilege Check + Admin Approval Idempotency ---
                import tempfile
                with tempfile.TemporaryDirectory() as tmpdir, patch.object(promptpay, "DONATION_SLIPS_PATH", promptpay.Path(tmpdir)):
                    pp_res = await client.post(
                        "/donate/promptpay/submit",
                        data={"amount_thb": "15", "message": "PromptPay test"},
                        files={"slip": ("slip.png", _make_png_bytes(), "image/png")},
                        headers={"Cookie": "session=sess_player201"},
                    )
                    self.assertEqual(pp_res.status_code, 201)
                    pp_tx_id = pp_res.json()["transaction_id"]

                # Non-admin supporter (priv = 3 | 16) MUST be rejected with 403 Forbidden
                forbid_res = await client.post(
                    f"/admin/donations/{pp_tx_id}/approve",
                    params={"session": "sess_supporter202"},
                    json={"note": "trying self-approve"},
                )
                self.assertEqual(forbid_res.status_code, 403)
                self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_tm)

                # Real staff admin (priv = 3 | (1 << 13)) approves cleanly
                approve_res = await client.post(
                    f"/admin/donations/{pp_tx_id}/approve",
                    params={"session": "sess_admin1"},
                    json={"note": "verified bank slip"},
                )
                self.assertEqual(approve_res.status_code, 200)
                expected_after_pp = expected_after_tm + (15 * 86400)
                self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_pp)

                # Duplicate admin approve attempt fails cleanly without double-granting
                dup_approve = await client.post(
                    f"/admin/donations/{pp_tx_id}/approve",
                    params={"session": "sess_admin1"},
                    json={"note": "accidental double click"},
                )
                self.assertEqual(dup_approve.status_code, 400)
                self.assertEqual(self.fake_db.bancho_users[201]["donor_end"], expected_after_pp)

    async def test_tomyum_hmac_store_checkout_signed_lio_callback_and_phpbb_users(self) -> None:
        self.fake_db.phpbb_users[501] = {
            "user_id": 501,
            "username": "WhiteCat",
            "username_clean": "whitecat",
            "user_password": _phpbb_pw_hash("laravel-secret-pw"),
            "osu_subscriber": 0,
            "osu_subscriptionexpiry": None,
        }
        hmac_secret = "tomyum_shared_hmac_secret_for_tests"
        osu_web_url = "http://osu-web.internal"

        # 1. Unit-verify HMAC helper (valid, tampered body, expired timestamp)
        sample_body = b'{"order_id":77,"amount_thb":50.0}'
        now_ts = int(time.time())
        valid_sig = auth.compute_store_hmac(hmac_secret, sample_body, now_ts)
        self.assertTrue(auth.verify_store_hmac(hmac_secret, sample_body, f"sha256={valid_sig}", str(now_ts)))
        self.assertFalse(auth.verify_store_hmac(hmac_secret, b'{"order_id":77,"amount_thb":5.0}', valid_sig, str(now_ts)))
        self.assertFalse(auth.verify_store_hmac(hmac_secret, sample_body, valid_sig, str(now_ts - 999)))

        captured_callbacks: list[dict[str, Any]] = []

        async def _fake_interop_post(url: str, raw_body: bytes, headers: dict[str, str]) -> MagicMock:
            captured_callbacks.append({"url": url, "content": raw_body, "headers": headers})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"status": "paid", "donor_end": self.base_now + 2_592_000}
            resp.text = '{"status":"paid"}'
            return resp

        fake_rates = {
            "ton_usd": ton_adapter.Decimal("2.00"),
            "ton_thb": ton_adapter.Decimal("50.00"),
            "usdt_usd": ton_adapter.Decimal("1.00"),
            "usdt_thb": ton_adapter.Decimal("25.00"),
        }

        with patch.multiple(
            settings,
            BACKEND_MODE="tomyum",
            IS_TOMYUM=True,
            IS_OSU_WEB=True,
            IS_BANCHO=False,
            OSU_WEB_DB_NAME="osu",
            OSU_WEB_INTERNAL_URL=osu_web_url,
            OSU_WEB_URL=osu_web_url,
            OSU_WEB_INTEROP_SECRET=hmac_secret,
            TOMYUM_STORE_HMAC_SECRET=hmac_secret,
            TOMYUM_DIRECT_DB_GRANT=False,
            TON_ENABLED=True,
            TON_WALLET_ADDRESS=TEST_WALLET_UQ,
        ):
            # 2. phpbb_users lookup & password authentication
            u_by_id = await users.fetch(501)
            self.assertIsNotNone(u_by_id)
            assert u_by_id is not None
            self.assertEqual(u_by_id["name"], "WhiteCat")

            u_by_name = await users.fetch_by_username("WhiteCat")
            self.assertIsNotNone(u_by_name)
            assert u_by_name is not None
            self.assertEqual(u_by_name["id"], 501)

            u_authed = await users.authenticate("WhiteCat", "laravel-secret-pw")
            self.assertIsNotNone(u_authed)
            self.assertIsNone(await users.authenticate("WhiteCat", "bad-pw"))

            app = _build_test_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 3. Reject unsigned / bad-HMAC store checkout requests
                bad_res = await client.post(
                    "/store/ton/checkout",
                    content=sample_body,
                    headers={
                        "Content-Type": "application/json",
                        "X-User-Id": "501",
                        "X-TomYum-Timestamp": str(now_ts),
                        "X-TomYum-Signature": "sha256=deadbeef",
                    },
                )
                self.assertEqual(bad_res.status_code, 401)

                # 4. Valid HMAC-signed `/store/ton/checkout` request succeeds
                checkout_payload = orjson.dumps(
                    {
                        "order_id": 88,
                        "amount_thb": 50.0,
                        "asset": "USDT",
                        "charge_currency": "usd",
                        "charge_amount": 2.0,
                    }
                )
                ts_str = str(int(time.time()))
                sig = auth.compute_store_hmac(hmac_secret, checkout_payload, ts_str)
                with patch.object(ton_adapter, "fetch_rates", AsyncMock(return_value=fake_rates)):
                    ok_res = await client.post(
                        "/store/ton/checkout",
                        content=checkout_payload,
                        headers={
                            "Content-Type": "application/json",
                            "X-User-Id": "501",
                            "X-TomYum-Timestamp": ts_str,
                            "X-TomYum-Signature": f"sha256={sig}",
                        },
                    )
                self.assertEqual(ok_res.status_code, 200)
                quote_data = ok_res.json()
                self.assertEqual(quote_data["order_id"], 88)
                self.assertEqual(quote_data["amount_units"], 2_000_000)
                store_memo = quote_data["memo"]

                # 5. Fulfil via `/store/ton/verify` (also testing backward-compatible X-Internal-Token!)
                #    and verify the signed callback to `POST {OSU_WEB_URL}/_lio/tomyum/store-order-paid`
                usdt_feed = [
                    {
                        "transaction_hash": "tomyumStoreUsdtTx99=",
                        "transaction_now": self.base_now + 20,
                        "transaction_aborted": False,
                        "source": TEST_SENDER_RAW,
                        "destination": TEST_WALLET_RAW,
                        "jetton_master": ton_adapter.USDT_JETTON_MASTER_RAW,
                        "amount": "2000000",
                        "decoded_forward_payload": {"@type": "text_comment", "comment": store_memo},
                    }
                ]
                with (
                    patch.object(ton_adapter, "fetch_recent_onchain_activity", AsyncMock(return_value=(usdt_feed, []))),
                    patch.object(donations_uc, "_send_interop_post", AsyncMock(side_effect=_fake_interop_post)),
                ):
                    ver_res = await client.post(
                        "/store/ton/verify",
                        json={"order_id": 88},
                        headers={"X-Internal-Token": hmac_secret, "X-User-Id": "501"},
                    )
                    self.assertEqual(ver_res.status_code, 200)
                    self.assertEqual(ver_res.json()["status"], "paid")

                self.assertEqual(len(captured_callbacks), 1)
                cb = captured_callbacks[0]
                self.assertTrue(cb["url"].startswith(f"{osu_web_url}/_lio/tomyum/store-order-paid?timestamp="))
                # Verify LegacyInterOpAuth X-LIO-Signature (HMAC-SHA1 of full URL)
                expected_lio = hmac.new(hmac_secret.encode("utf-8"), cb["url"].encode("utf-8"), hashlib.sha1).hexdigest()
                self.assertEqual(cb["headers"]["X-LIO-Signature"], expected_lio)
                # Verify X-TomYum-Signature (HMAC-SHA256 of "{timestamp}.{body}")
                self.assertTrue(
                    auth.verify_store_hmac(
                        hmac_secret,
                        cb["content"],
                        cb["headers"]["X-TomYum-Signature"],
                        cb["headers"]["X-TomYum-Timestamp"],
                    )
                )
                cb_json = orjson.loads(cb["content"])
                self.assertEqual(cb_json["order_id"], 88)
                self.assertEqual(cb_json["provider"], "ton")
                self.assertEqual(cb_json["amount_thb"], 50.0)

        # 6. Also verify direct `phpbb_users` DB grant mode (`TOMYUM_DIRECT_DB_GRANT=true`)
        with patch.multiple(
            settings,
            BACKEND_MODE="tomyum",
            IS_TOMYUM=True,
            IS_OSU_WEB=True,
            IS_BANCHO=False,
            OSU_WEB_DB_NAME="osu",
            TOMYUM_DIRECT_DB_GRANT=True,
        ):
            new_end = await donations_uc.grant_donator(501, 30.0)
            self.assertEqual(self.fake_db.phpbb_users[501]["osu_subscriber"], 1)
            self.assertEqual(new_end, self.base_now + 30 * 86400)
            # Extending an already-active phpbb_users subscriber adds onto existing osu_subscriptionexpiry
            extended_end = await donations_uc.grant_donator(501, 15.0)
            self.assertEqual(extended_end, self.base_now + 45 * 86400)

    async def test_tomyum_store_stripe_and_truemoney_and_direct_grant_supporter(self) -> None:
        self.fake_db.phpbb_users[601] = {
            "user_id": 601,
            "username": "Mrekk",
            "username_clean": "mrekk",
            "user_password": _phpbb_pw_hash("mrekk-pass"),
            "osu_subscriber": 0,
            "osu_subscriptionexpiry": None,
        }
        self.fake_db.phpbb_users[602] = {
            "user_id": 602,
            "username": "StaffGMT",
            "username_clean": "staffgmt",
            "user_password": _phpbb_pw_hash("staff-pass"),
            "osu_subscriber": 1,
            "osu_subscriptionexpiry": None,
        }
        secret = "tomyum_store_secret_xyz"
        osu_web_url = "http://osu-web.internal"
        callbacks: list[dict[str, Any]] = []

        async def _fake_interop(url: str, raw_body: bytes, headers: dict[str, str]) -> MagicMock:
            callbacks.append({"url": url, "body": orjson.loads(raw_body), "headers": headers})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"status": "paid", "donor_end": self.base_now + 90 * 86400}
            resp.text = '{"status":"paid"}'
            return resp

        with patch.multiple(
            settings,
            BACKEND_MODE="tomyum",
            IS_TOMYUM=True,
            IS_OSU_WEB=True,
            IS_BANCHO=False,
            OSU_WEB_DB_NAME="osu",
            OSU_WEB_INTERNAL_URL=osu_web_url,
            OSU_WEB_URL=osu_web_url,
            OSU_WEB_INTEROP_SECRET=secret,
            TOMYUM_STORE_HMAC_SECRET=secret,
            TOMYUM_DIRECT_DB_GRANT=False,
            STRIPE_ENABLED=True,
            STRIPE_SECRET_KEY="sk_test_placeholder",
            STRIPE_WEBHOOK_SECRET="whsec_test_placeholder",
            TRUEMONEY_ENABLED=True,
            TRUEMONEY_PHONE="0800000000",
            PROMPTPAY_ENABLED=True,
            DONATION_DAYS_PER_THB=1.8,
        ):
            app = _build_test_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 1. Store Stripe Checkout + Webhook -> `/_lio/tomyum/store-order-paid`
                with patch.object(
                    store.stripe_adapter,
                    "create_store_checkout",
                    AsyncMock(return_value={"session_id": "cs_store_101", "url": "https://checkout.stripe.com/c/pay/cs_store_101"}),
                ):
                    res = await client.post(
                        "/store/stripe/checkout",
                        json={
                            "order_id": 101,
                            "amount_thb": 50.0,
                            "success_url": "https://osu.example.com/store/return?result=success",
                            "cancel_url": "https://osu.example.com/store/return?result=cancel",
                        },
                        headers={"X-Internal-Token": secret, "X-User-Id": "601"},
                    )
                    self.assertEqual(res.status_code, 200)

                event = {
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_store_101",
                            "payment_status": "paid",
                            "metadata": {"store_order_id": "101", "amount_thb": "50.0"},
                        }
                    },
                }
                with (
                    patch.object(stripe_routes.stripe_adapter, "construct_webhook_event", return_value=event),
                    patch.object(donations_uc, "_send_interop_post", AsyncMock(side_effect=_fake_interop)),
                ):
                    wh_res = await client.post("/donate/stripe/webhook", content=b"{}", headers={"stripe-signature": "sig"})
                    self.assertEqual(wh_res.status_code, 200)
                    self.assertEqual(callbacks[-1]["body"]["order_id"], 101)
                    self.assertEqual(callbacks[-1]["body"]["provider"], "stripe")

                # 2. Store TrueMoney Redeem rejects mismatched voucher denomination before redeeming
                with patch.object(
                    store.truemoney,
                    "verify_voucher",
                    AsyncMock(return_value={"status": "SUCCESS", "amount": 20.0}),
                ):
                    bad_tm = await client.post(
                        "/store/truemoney/redeem",
                        json={"order_id": 102, "amount_thb": 50.0, "voucher_code": "WRONGAMT"},
                        headers={"X-Internal-Token": secret, "X-User-Id": "601"},
                    )
                    self.assertEqual(bad_tm.status_code, 400)

                # Exact denomination redeems and calls `/_lio/tomyum/store-order-paid`
                with (
                    patch.object(store.truemoney, "verify_voucher", AsyncMock(return_value={"status": "SUCCESS", "amount": 50.0})),
                    patch.object(store.truemoney, "redeem_voucher", AsyncMock(return_value={"status": "SUCCESS", "amount": 50})),
                    patch.object(donations_uc, "_send_interop_post", AsyncMock(side_effect=_fake_interop)),
                ):
                    ok_tm = await client.post(
                        "/store/truemoney/redeem",
                        json={"order_id": 102, "amount_thb": 50.0, "voucher_code": "EXACT50"},
                        headers={"X-Internal-Token": secret, "X-User-Id": "601"},
                    )
                    self.assertEqual(ok_tm.status_code, 200)
                    self.assertEqual(callbacks[-1]["body"]["order_id"], 102)
                    self.assertEqual(callbacks[-1]["body"]["provider"], "truemoney")

                # 3. Direct `/donate/promptpay/submit` + staff `/admin/donations/{id}/approve` in TomYum mode
                import tempfile
                with tempfile.TemporaryDirectory() as tmpdir, patch.object(promptpay, "DONATION_SLIPS_PATH", promptpay.Path(tmpdir)):
                    pp_res = await client.post(
                        "/donate/promptpay/submit",
                        data={"amount_thb": "50"},
                        files={"slip": ("slip.png", _make_png_bytes(), "image/png")},
                        headers={"Authorization": _basic_auth_header("Mrekk", "mrekk-pass")},
                    )
                    self.assertEqual(pp_res.status_code, 201)
                    pp_id = pp_res.json()["transaction_id"]

                # Non-admin TomYum user (missing X-User-Admin: 1) gets 403
                no_admin = await client.post(
                    f"/admin/donations/{pp_id}/approve",
                    json={"note": "no admin flag"},
                    headers={"X-Internal-Token": secret, "X-User-Id": "601"},
                )
                self.assertEqual(no_admin.status_code, 403)

                # Staff TomYum user (X-User-Admin: 1) grants via `/_lio/tomyum/grant-supporter`
                with patch.object(donations_uc, "_send_interop_post", AsyncMock(side_effect=_fake_interop)):
                    ok_admin = await client.post(
                        f"/admin/donations/{pp_id}/approve",
                        json={"note": "verified"},
                        headers={"X-Internal-Token": secret, "X-User-Id": "602", "X-User-Admin": "1"},
                    )
                    self.assertEqual(ok_admin.status_code, 200)
                    self.assertIn("/_lio/tomyum/grant-supporter?timestamp=", callbacks[-1]["url"])
                    self.assertEqual(callbacks[-1]["body"]["target_user_id"], 601)
                    self.assertEqual(callbacks[-1]["body"]["days"], 90.0)

    async def test_bancho_helper_endpoints_unauthenticated_gift_and_bot_approval(self) -> None:
        self.fake_db.bancho_users[301] = {
            "id": 301,
            "name": "Vaxei",
            "safe_name": "vaxei",
            "pw_bcrypt": _bancho_pw_hash("vaxei-pw"),
            "priv": 3,
            "donor_end": 0,
        }
        webhook_calls: list[dict[str, Any]] = []

        async def _fake_post_webhook(url: str, payload: dict[str, Any], headers: dict[str, str]) -> None:
            webhook_calls.append({"url": url, "json": payload, "headers": headers})

        with patch.multiple(
            settings,
            BACKEND_MODE="bancho",
            IS_TOMYUM=False,
            IS_OSU_WEB=False,
            IS_BANCHO=True,
            BANCHO_DB_NAME="bancho",
            BANCHO_SUPPORTER_PRIV_BIT=48,  # SUPPORTER | PREMIUM custom bitmask
            BANCHO_ALLOW_UNAUTHENTICATED_DONATE=True,
            BANCHO_POST_PAYMENT_WEBHOOK_URL="http://bancho.internal/hooks/payment",
            BOT_API_TOKEN="discord_bot_secret_token",
            DONATION_DAYS_PER_THB=1.0,
            TRUEMONEY_ENABLED=True,
            TRUEMONEY_PHONE="0800000000",
            PROMPTPAY_ENABLED=True,
        ):
            app = _build_test_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # Health & Providers & Lookup & Auth Verify endpoints
                self.assertEqual((await client.get("/health")).json()["backend"], "bancho")
                self.assertTrue((await client.get("/donate/providers")).json()["providers"]["truemoney"])
                lookup = await client.get("/donate/users/lookup", params={"username": "Vaxei"})
                self.assertEqual(lookup.status_code, 200)
                self.assertEqual(lookup.json()["user"]["id"], 301)

                auth_ok = await client.post("/donate/auth/verify", json={"username": "Vaxei", "password": "vaxei-pw"})
                self.assertEqual(auth_ok.status_code, 200)
                auth_fail = await client.post("/donate/auth/verify", json={"username": "Vaxei", "password": "wrong"})
                self.assertEqual(auth_fail.status_code, 401)

                # Unauthenticated donate-by-username + custom BANCHO_SUPPORTER_PRIV_BIT=48 + post-payment webhook
                with (
                    patch.object(truemoney_routes.truemoney, "redeem_voucher", AsyncMock(return_value={"status": "SUCCESS", "amount": 10})),
                    patch.object(donations_uc, "_send_bancho_webhook_post", AsyncMock(side_effect=_fake_post_webhook)),
                ):
                    res = await client.post(
                        "/donate/redeem",
                        json={"voucher_code": "GIFT10", "target_username": "Vaxei"},
                    )
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(self.fake_db.bancho_users[301]["priv"], 3 | 48)
                    self.assertEqual(self.fake_db.bancho_users[301]["donor_end"], self.base_now + 10 * 86400)
                    self.assertEqual(len(webhook_calls), 1)
                    self.assertEqual(webhook_calls[0]["json"]["priv_bit"], 48)

                # Discord bot token approval on `/admin/donations/{id}/approve`
                import tempfile
                with tempfile.TemporaryDirectory() as tmpdir, patch.object(promptpay, "DONATION_SLIPS_PATH", promptpay.Path(tmpdir)):
                    pp = await client.post(
                        "/donate/promptpay/submit",
                        data={"amount_thb": "5", "target_username": "Vaxei"},
                        files={"slip": ("slip.png", _make_png_bytes(), "image/png")},
                    )
                    self.assertEqual(pp.status_code, 201)
                    pp_id = pp.json()["transaction_id"]

                bot_approve = await client.post(
                    f"/admin/donations/{pp_id}/approve",
                    json={"note": "approved via Discord slash command"},
                    headers={"Authorization": "Bearer discord_bot_secret_token"},
                )
                self.assertEqual(bot_approve.status_code, 200)
                self.assertEqual(self.fake_db.bancho_users[301]["donor_end"], self.base_now + 15 * 86400)


if __name__ == "__main__":
    unittest.main()
