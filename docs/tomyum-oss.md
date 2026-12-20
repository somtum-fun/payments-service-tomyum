# Deploying `payments-service` with `TomYum-OSS` & `osu-web-tomyum`

This guide covers end-to-end deployment of `payments-service` alongside **[TomYum-OSS](https://github.com/somtum-fun/TomYum-OSS)** and **[osu-web-tomyum](https://github.com/somtum-fun/osu-web-tomyum)** (`BACKEND_MODE=tomyum`).

In this architecture:
1. Players shop in `osu-web-tomyum`'s built-in store (`/store/listing` / supporter checkout).
2. `osu-web-tomyum` forwards checkout requests over your private Docker network to `payments-service` (`http://payments:8001/store/*`), authenticated with your shared secret (`TOMYUM_STORE_HMAC_SECRET` / `SHARED_INTEROP_SECRET`).
3. Once payment settles (via Stripe webhook, Toncenter v3 on-chain verification, or TrueMoney voucher redemption), `payments-service` calls `POST {OSU_WEB_URL}/_lio/tomyum/store-order-paid` signed with `X-LIO-Signature` + `X-TomYum-Signature`. `osu-web-tomyum` atomically delivers the supporter tags, gift notifications, and email receipts.
4. Optional direct `/donate/*` endpoints (`Stripe`, `TON` / `USDT`, `TrueMoney`, `PromptPay`) are also available and grant supporter days via `POST {OSU_WEB_URL}/_lio/tomyum/grant-supporter` (or directly on `phpbb_users` when `TOMYUM_DIRECT_DB_GRANT=true`).

---

## 1. Database Setup & Migrations

Create a dedicated `payments` database on the same MySQL instance used by `osu-web-tomyum` (whose accounts live in `osu.phpbb_users`), apply migrations `001`..`003`, and grant `SELECT` on `osu.phpbb_users`:

```sql
CREATE DATABASE IF NOT EXISTS payments CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'payments'@'%' IDENTIFIED BY 'replace_with_strong_db_password';
GRANT SELECT, INSERT, UPDATE, DELETE ON payments.* TO 'payments'@'%';
GRANT SELECT ON osu.phpbb_users TO 'payments'@'%';
FLUSH PRIVILEGES;
```

Apply all three migrations in order:

```bash
mysql -h 127.0.0.1 -u root -p payments < migrations/001_donation_transactions.sql
mysql -h 127.0.0.1 -u root -p payments < migrations/002_store_order_id.sql
mysql -h 127.0.0.1 -u root -p payments < migrations/003_ton_crypto.sql
```

> **Note:** If you instead re-use `osu-web-tomyum`'s existing MySQL user (`osuweb`), simply create the `payments` database, grant `osuweb` privileges on `payments.*`, and run the three migration files on `payments`.

---

## 2. Shared Secret & Environment Wiring

Generate a shared secret if your `osu-web-tomyum` `.env` does not already have `SHARED_INTEROP_SECRET` set:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

### A. `osu-web-tomyum` `.env` Configuration

Set these variables in your `osu-web-tomyum` `.env`:

```dotenv
# Enable the osu!store checkout UI
TOMYUM_STORE_ENABLED=true

# Internal Docker network URL where payments-service listens
TOMYUM_PAYMENTS_URL=http://payments:8001

# Shared secret used to authenticate store calls and verify /_lio/tomyum/* callbacks
# (Alias TOMYUM_STORE_SECRET can also be set to the exact same value for clarity)
SHARED_INTEROP_SECRET=your_generated_shared_secret_here
TOMYUM_STORE_SECRET=your_generated_shared_secret_here
```

### B. `payments-service` `.env` Configuration

```dotenv
APP_HOST=0.0.0.0
APP_PORT=8001

# Explicit TomYum mode (legacy PAYMENTS_BACKEND=osu-web works identically)
BACKEND_MODE=tomyum

DB_HOST=db
DB_PORT=3306
DB_USER=payments
DB_PASS=replace_with_strong_db_password
DB_NAME=payments

# Internal URL of osu-web-tomyum's HTTP container on the shared Docker network
OSU_WEB_URL=http://osu-web:80
# Must match osu-web-tomyum's SHARED_INTEROP_SECRET / TOMYUM_STORE_SECRET
TOMYUM_STORE_HMAC_SECRET=your_generated_shared_secret_here
# Database name containing osu-web-tomyum's phpbb_users table
OSU_WEB_DB_NAME=osu

DOMAIN=osu.example.com
PUBLIC_BASE_URL=https://payment.example.com
SUPPORT_URL=https://osu.example.com/home/support

# --- Payment Rails (enable any combination) ---

# 1. Stripe (Cards, Apple Pay, Google Pay)
STRIPE_SECRET_KEY=rk_live_your_restricted_key
STRIPE_WEBHOOK_SECRET=whsec_your_webhook_secret
STRIPE_CURRENCY=thb
STRIPE_THB_TO_USD_RATE=0.028

# 2. Direct On-Chain TON & USDT (TON Network) — 0% fee, self-custody
TON_ENABLED=true
TON_WALLET_ADDRESS=UQ_your_48_char_mainnet_ton_wallet_address
TONCENTER_API_URL=https://toncenter.com/api/v3
TONCENTER_API_KEY=
TON_QUOTE_TTL_SECONDS=1800

# 3. TrueMoney Wallet Vouchers (optional)
TRUEMONEY_ENABLED=false
TRUEMONEY_PHONE=

# 4. PromptPay Slip Upload (set true only if using direct /donate/promptpay/* endpoints)
PROMPTPAY_ENABLED=false
```

---

## 3. Docker Compose Integration

Attach `payments-service` to the same Docker network as `osu-web-tomyum` and its `db` service (for example via `compose.override.yaml`):

```yaml
services:
  payments:
    build: ./payments-service
    image: tomyum-payments:latest
    restart: unless-stopped
    depends_on:
      - db
    env_file:
      - ./payments-service/.env
    volumes:
      - payments_data:/app/.data
    ports:
      - "127.0.0.1:8001:8001"

volumes:
  payments_data:
```

---

## 4. Caddy Configuration

Always use **Caddy** for TLS termination and reverse proxying. Because `osu-web-tomyum` talks to `http://payments:8001` internally over the Docker network, only `/health`, Stripe's webhook (`/donate/stripe/webhook`), and optional PromptPay slip images need to be exposed publicly on `payment.example.com`:

```caddyfile
osu.example.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8080
}

payment.example.com {
    encode zstd gzip

    @allowed {
        path /health
        path /donate/stripe/webhook
        path /donate/promptpay/slip/*
    }

    handle @allowed {
        reverse_proxy 127.0.0.1:8001
    }

    handle {
        respond "Not Found" 404
    }
}
```

Reload Caddy after updating your `Caddyfile`:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

---

## 5. Enabling & Configuring Payment Rails

### Stripe (Cards, Apple Pay, Google Pay)
1. In the [Stripe Dashboard → Webhooks](https://dashboard.stripe.com/webhooks), create an endpoint pointing to:
   ```text
   https://payment.example.com/donate/stripe/webhook
   ```
2. Subscribe to these events:
   - `checkout.session.completed`
   - `checkout.session.async_payment_succeeded`
   - `checkout.session.async_payment_failed`
   - `checkout.session.expired`
3. Copy the endpoint signing secret (`whsec_...`) into `STRIPE_WEBHOOK_SECRET` and your API key into `STRIPE_SECRET_KEY`.
4. Even if a webhook delivery is delayed, `payments-service` automatically runs `sweep_stripe_orders()` every 2 minutes AND supports instant return verification via `POST /store/stripe/sync`.

### Direct On-Chain `TON` & `USDT (TON)`
1. Copy your mainnet TON receiving address (`UQ...` non-bounceable address recommended) from Tonkeeper, MyTonWallet, or Telegram Wallet (self-custody TON Space) into `TON_WALLET_ADDRESS` and set `TON_ENABLED=true`.
2. Do **not** use a centralized exchange deposit address as `TON_WALLET_ADDRESS` (exchanges require their own deposit memo, whereas `payments-service` assigns per-order memos like `ST-42-A9B8C7` to match player payments). Players *paying* from Bybit, OKX, or Telegram `@wallet` to your self-custody `UQ...` address work seamlessly!
3. Optional: obtain a free API key from `@tonapibot` / [toncenter.com](https://toncenter.com) and set `TONCENTER_API_KEY` if you process high concurrent order volume. Without a key, idle mode makes **zero** external requests and active pending quotes batch into 1–2 requests every 25 seconds.

### TrueMoney Wallet & PromptPay
- **TrueMoney**: set `TRUEMONEY_ENABLED=true` and `TRUEMONEY_PHONE=08xxxxxxxx`. Store orders (`/store/truemoney/redeem`) verify the voucher's exact baht value before redeeming so players cannot accidentally burn a wrong-denomination voucher. *(Note: ensure `Order::PROVIDER_TRUEMONEY` is enabled in your `osu-web-tomyum` `OrderCheckout.php` / `TomYumInterOpController.php` if offering TrueMoney inside the `/store` cart UI, or use `/donate/truemoney/redeem` for variable-amount supporter top-ups.)*
- **PromptPay**: set `PROMPTPAY_ENABLED=true` and `DISCORD_DONATION_WEBHOOK` if offering direct slip uploads via `/donate/promptpay/submit` with staff approval via `/admin/donations/{id}/approve`.

### Custom HMAC Store Requests (Integrating Custom TomYum Frontends)

In addition to `osu-web-tomyum`'s `X-Internal-Token` header, custom frontends or workers can sign `/store/*` requests with HMAC-SHA256 using `TOMYUM_STORE_HMAC_SECRET`:

```python
import hashlib, hmac, json, time, httpx

secret = "your_generated_shared_secret_here"
ts = str(int(time.time()))
body = json.dumps({"order_id": 42, "amount_thb": 50.0, "asset": "USDT"}).encode()
sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

resp = httpx.post(
    "http://payments:8001/store/ton/checkout",
    content=body,
    headers={
        "Content-Type": "application/json",
        "X-User-Id": "1001",
        "X-TomYum-Timestamp": ts,
        "X-TomYum-Signature": f"sha256={sig}",
    },
)
```

---

## 6. Verification Steps

1. **Health & Backend Mode Check:**
   ```bash
   curl -fsS https://payment.example.com/health
   # Expected: {"status":"ok","backend":"tomyum"}
   ```
2. **Verify Internal Store Quote (from the `osu-web` container or host):**
   ```bash
   curl -fsS -X POST http://127.0.0.1:8001/store/ton/checkout \
     -H "Content-Type: application/json" \
     -H "X-Internal-Token: ${TOMYUM_STORE_HMAC_SECRET}" \
     -H "X-User-Id: 2" \
     -d '{"order_id": 99999, "amount_thb": 50, "asset": "USDT", "charge_currency": "usd", "charge_amount": 2.0}'
   ```
   Confirm the response returns `"status": "ok"`, `"amount_formatted": "2.00"`, `"amount_units": 2000000`, `"memo": "ST-99999-..."`, and your `UQ...` `recipient_address`, then cancel the test quote:
   ```bash
   curl -fsS -X POST http://127.0.0.1:8001/store/ton/cancel \
     -H "Content-Type: application/json" \
     -H "X-Internal-Token: ${TOMYUM_STORE_HMAC_SECRET}" \
     -H "X-User-Id: 2" \
     -d '{"order_id": 99999}'
   ```
3. **End-to-End Store UI Check:**
   - Sign in on `https://osu.example.com`, open `/store/listing`, add **Supporter Tag**, and proceed to checkout.
   - Verify **Card (Stripe)** redirects to `https://checkout.stripe.com/...` and **TON / USDT** renders the QR code, locked amount, and required memo with live 8-second polling.
