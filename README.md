# payments-service

A standalone, self-hosted FastAPI payment microservice for osu! private servers — purpose-built with first-class dual-backend support for **[TomYum-OSS](https://github.com/somtum-fun/TomYum-OSS) + [osu-web-tomyum](https://github.com/somtum-fun/osu-web-tomyum)** and **[bancho.py](https://github.com/osuAkatsuki/bancho.py)**.

Isolates all payment credentials, webhook verification, on-chain crypto watchers, and slip processing outside your game server so you can deploy, audit, and scale payment rails independently without restarting active game sessions.

---

## Feature Matrix

| Payment Rail | Settlement | Fees / Custody | Key Capabilities & Protections |
| :--- | :--- | :--- | :--- |
| **Stripe** (Cards, Apple Pay, Google Pay) | Automatic (`webhook` + 2-min background recovery sweep) | Standard Stripe fees | Dynamic inline THB or USD checkout, `payment_status == "paid"` enforcement for async payment methods, signed webhook verification, `FOR UPDATE` row-locked idempotency |
| **TON & USDT (TON Network)** | Automatic (8s poll + 25s background `sweep_ton_orders()`) | **0% gateway fee**, 100% self-custody | Direct transfers to your non-bounceable `UQ...` wallet via Telegram Wallet, Tonkeeper, MyTonWallet, Bybit, or OKX; CRC16 + testnet rejection; official Tether USDt Jetton master (`EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs`) pinning to block fake Jettons; exact base-unit quoting; unique `onchain_tx_hash` anti-replay |
| **TrueMoney Wallet** (Angpao Vouchers) | Automatic (instant voucher redeem) | 0% gateway fee (direct P2P voucher) | Pre-redeem denomination verification on store orders, exact `Decimal` satang arithmetic, TLS 1.3 enforcement, SHA-256 voucher reference logging |
| **PromptPay QR + Slip Review** | Manual staff / Discord bot review | 0% gateway fee | Pillow image verification, EXIF-stripping RGB JPEG re-encoding (max 1800×1800), unguessable 256-bit slip tokens, Discord embed alerts, `/admin/donations/*` staff & bot approval API |

---

## Architecture

```mermaid
flowchart LR
    Player["Player Browser / Wallet"]
    Caddy["Caddy Reverse Proxy (TLS)"]
    Payments["payments-service (FastAPI :8001)"]
    MySQL[("MySQL (donation_transactions)")]

    Stripe["Stripe Checkout & Webhooks"]
    Toncenter["Toncenter API v3 (TON / Tether USDt)"]
    TrueMoney["TrueMoney Voucher API"]

    subgraph Backends["Supported Server Ecosystems"]
        TomYum["TomYum-OSS + osu-web-tomyum (Store & /_lio Callbacks)"]
        Bancho["bancho.py (Atomic users.donor_end + priv Bitmask)"]
    end

    Player --> Caddy
    Stripe -->|"POST /donate/stripe/webhook"| Caddy
    Caddy --> Payments
    Payments <--> MySQL
    Payments <--> Stripe
    Payments <--> Toncenter
    Payments <--> TrueMoney
    Payments <-->|"HMAC / X-LIO-Signature"| TomYum
    Payments -->|"SELECT ... FOR UPDATE"| Bancho
```

---

## Supported Backends

`payments-service` supports both major osu! private server stacks out of the box via `BACKEND_MODE`:

| Ecosystem | Mode | How User Auth & Fulfilment Work | Guide |
| :--- | :--- | :--- | :--- |
| **TomYum-OSS + osu-web-tomyum** | `BACKEND_MODE=tomyum` *(or legacy `PAYMENTS_BACKEND=osu-web`)* | Store orders (`/store/stripe/*`, `/store/ton/*`, `/store/truemoney/*`) are verified with `TOMYUM_STORE_HMAC_SECRET` (`X-TomYum-Signature` HMAC-SHA256 or `X-Internal-Token`) and fulfilled via signed callback `POST {OSU_WEB_URL}/_lio/tomyum/store-order-paid`. Direct `/donate/*` endpoints authenticate against `phpbb_users` and grant supporter time via `/_lio/tomyum/grant-supporter` or direct `phpbb_users` updates. | **[docs/tomyum-oss.md](docs/tomyum-oss.md)** |
| **bancho.py** (`guweb` / custom SPA) | `BACKEND_MODE=bancho` | Zero patches required on vanilla `bancho.py`. Looks up players in `users` (`id`, `name`, `safe_name`, `priv`, `donor_end`), supports `sessions` cookie/bearer tokens, `bcrypt(md5(password))` verification, trusted frontend proxy headers, or public donate-by-username. Atomically updates `donor_end = GREATEST(UNIX_TIMESTAMP(), COALESCE(donor_end, 0)) + (days * 86400)` and `priv = priv \| BANCHO_SUPPORTER_PRIV_BIT` under `FOR UPDATE` row locks across all 4 rails. | **[docs/bancho-py.md](docs/bancho-py.md)** |

Setting `BACKEND_MODE=auto` (the default) automatically selects `tomyum` when `OSU_WEB_*` / `TOMYUM_*` variables are configured, and `bancho` otherwise.

---

## Quickstart (Docker Compose)

### 1. Prepare `.env`

```bash
cp .env.example .env
# Edit .env with your database credentials, BACKEND_MODE, and enabled payment rails
```

### 2. Apply MySQL Migrations

Run all three SQL migrations in order against your `DB_NAME` database (`payments` for TomYum-OSS, or either `bancho` / `payments` for `bancho.py`):

```bash
mysql -h 127.0.0.1 -u root -p payments < migrations/001_donation_transactions.sql
mysql -h 127.0.0.1 -u root -p payments < migrations/002_store_order_id.sql
mysql -h 127.0.0.1 -u root -p payments < migrations/003_ton_crypto.sql
```

### 3. Run with Docker Compose

```yaml
services:
  payments:
    build: .
    image: payments-service:latest
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      - payments_data:/app/.data
    ports:
      - "127.0.0.1:8001:8001"

volumes:
  payments_data:
```

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:8001/health
# {"status":"ok","backend":"tomyum"}
```

---

## Caddy Reverse Proxy Configuration

Expose `payments-service` over HTTPS with **Caddy** (automatic TLS, HTTP/2 & HTTP/3, clean header forwarding). Bind the container to `127.0.0.1:8001` or an internal Docker network so all external traffic passes through Caddy.

### Option A: `TomYum-OSS` + `osu-web-tomyum` (Webhook-Only Public Surface)

When `osu-web-tomyum` proxies player store requests over the internal Docker network (`http://payments:8001`), only Stripe's webhook (and PromptPay slip images if `PROMPTPAY_ENABLED=true`) needs to be reachable externally:

```caddyfile
payment.example.com {
    encode zstd gzip

    @public_paths {
        path /health
        path /donate/stripe/webhook
        path /donate/promptpay/slip/*
    }

    handle @public_paths {
        reverse_proxy 127.0.0.1:8001
    }

    handle {
        respond "Not Found" 404
    }
}
```

### Option B: `bancho.py` / Custom SPA Frontend (Full Public `/donate/*` & Staff API)

```caddyfile
payment.example.com {
    encode zstd gzip

    # Internal /store/* routes are never exposed publicly in bancho mode
    @blocked path /store/*
    respond @blocked "Not Found" 404

    reverse_proxy 127.0.0.1:8001
}
```

---

## API Overview

| Endpoint | Method | Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `/health` | `GET` | Both | Health probe returning `{"status": "ok", "backend": "..."}` |
| `/donate/providers` | `GET` | Both | Active payment rails & `days_per_thb` conversion rate for frontend UIs |
| `/donate/users/lookup` | `GET` | Both | Public recipient lookup by `?username=` or `?user_id=` |
| `/donate/auth/verify` | `POST` | Both | Verify player credentials (`bcrypt(md5(pw))` on `bancho.py`, `phpbb_users` bcrypt on TomYum) |
| `/donate/stripe/checkout` | `POST` | Both | Create a Stripe Checkout session for a direct supporter donation |
| `/donate/stripe/webhook` | `POST` | Both | Verified Stripe webhook handler for both store orders and direct donations |
| `/donate/ton/checkout` | `POST` | Both | Lock a 30-min `USDT (TON)` or `TON` quote with unique memo & wallet deep links |
| `/donate/ton/{id}/verify` | `POST` | Both | Verify transfer on-chain via Toncenter v3 (also auto-confirmed every 25s in background) |
| `/donate/ton/{id}/cancel` | `POST` | Both | Cancel an unpaid TON quote |
| `/donate/truemoney/redeem` | `POST` | Both | Redeem a TrueMoney Angpao voucher *(alias: `/donate/redeem`)* |
| `/donate/promptpay/submit` | `POST` | Both | Upload a PromptPay transfer slip (`multipart/form-data`) for staff review |
| `/donate/promptpay/slip/{token}` | `GET` | Both | Serve sanitized JPEG slip image by 256-bit token |
| `/admin/donations` | `GET` | Both | Paginated staff donation review list (`?status=pending&provider=promptpay`) |
| `/admin/donations/{id}/approve` | `POST` | Both | Approve pending donation and atomically grant supporter time |
| `/admin/donations/{id}/reject` | `POST` | Both | Reject pending donation with audit reason |
| `/store/stripe/checkout` | `POST` | `tomyum` | Create Stripe Checkout session for an `osu-web-tomyum` store order |
| `/store/stripe/sync` | `POST` | `tomyum` | Immediate post-return Stripe payment sync for a store order |
| `/store/ton/checkout` | `POST` | `tomyum` | Create or reuse locked `USDT` / `TON` quote for a store order |
| `/store/ton/verify` | `POST` | `tomyum` | Check on-chain settlement for a store order |
| `/store/ton/cancel` | `POST` | `tomyum` | Release pending TON quote when switching payment methods |
| `/store/truemoney/redeem` | `POST` | `tomyum` | Verify exact voucher denomination and redeem for a store order |

---

## Environment Variable Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `APP_HOST` / `APP_PORT` | `0.0.0.0` / `8001` | Uvicorn bind address and port |
| `BACKEND_MODE` | `auto` | `tomyum`, `bancho`, or `auto` *(legacy alias: `PAYMENTS_BACKEND=osu-web\|bancho`)* |
| `DB_HOST` / `DB_PORT` | `localhost` / `3306` | MySQL host and port |
| `DB_USER` / `DB_PASS` / `DB_NAME` | `payments` / `""` / `payments` | MySQL credentials and database holding `donation_transactions` |
| `DOMAIN` | `example.com` | Base server domain |
| `PUBLIC_BASE_URL` | `https://payment.${DOMAIN}` | Public Caddy URL of `payments-service` (used in Discord PromptPay slip links) |
| `SUPPORT_URL` | `https://${DOMAIN}/support` | Return URL after direct `/donate/stripe/checkout` |
| `DONATION_DAYS_PER_THB` | `1.8` | Supporter days granted per `1 THB` on direct `/donate/*` endpoints |
| `OSU_WEB_URL` | `""` | Internal URL of `osu-web-tomyum` *(alias: `OSU_WEB_INTERNAL_URL`)* |
| `TOMYUM_STORE_HMAC_SECRET` | `""` | Shared HMAC/interop secret matching `osu-web-tomyum`'s `SHARED_INTEROP_SECRET` *(alias: `OSU_WEB_INTEROP_SECRET`)* |
| `OSU_WEB_DB_NAME` | `osu` | MySQL database containing `osu-web-tomyum`'s `phpbb_users` table |
| `TOMYUM_DIRECT_DB_GRANT` | `false` | Grant supporter directly on `phpbb_users` instead of calling `/_lio/tomyum/grant-supporter` |
| `TOMYUM_ADMIN_URL` | `""` | Optional `TomYum-OSS` admin API URL (`http://server:8080`) for live player refresh after direct DB grants |
| `BANCHO_DB_NAME` | `${DB_NAME}` | MySQL database containing `bancho.py`'s `users` and `sessions` tables |
| `BANCHO_SUPPORTER_PRIV_BIT` | `4` | Privilege bitmask OR'd into `users.priv` (`4` = `1<<2`; use `16` or `48` on `osuAkatsuki/bancho.py`) |
| `BANCHO_ADMIN_PRIV_MASK` | `24576` | Bitmask required on `users.priv` for `/admin/donations/*` (`24576` = `ADMINISTRATOR \| DEVELOPER`) |
| `BANCHO_ALLOW_UNAUTHENTICATED_DONATE` | `false` | Allow public `/donate/*` checkouts by `target_username` or `target_user_id` without login |
| `BANCHO_POST_PAYMENT_WEBHOOK_URL` | `""` | Optional webhook POSTed after atomic `bancho.py` DB fulfilment |
| `STRIPE_SECRET_KEY` | `""` | Stripe secret or restricted key (`sk_...` / `rk_...`); enables Stripe when non-empty |
| `STRIPE_WEBHOOK_SECRET` | `""` | Stripe webhook signing secret (`whsec_...`) |
| `STRIPE_CURRENCY` | `thb` | `thb` or `usd` |
| `STRIPE_THB_TO_USD_RATE` | `0.028` | THB→USD multiplier when `STRIPE_CURRENCY=usd` (and fallback FX reference) |
| `TON_ENABLED` | `false` | Enable direct on-chain `TON` & `USDT (TON)` payments |
| `TON_WALLET_ADDRESS` | `""` | Your mainnet TON wallet address (`UQ...`, `EQ...`, or `0:...`; testnet addresses are rejected) |
| `TONCENTER_API_URL` | `https://toncenter.com/api/v3` | Toncenter v3 indexer endpoint |
| `TONCENTER_API_KEY` | `""` | Optional Toncenter API key for higher rate limits |
| `TON_QUOTE_TTL_SECONDS` | `1800` | Quote lock window in seconds (minimum `300`) |
| `TRUEMONEY_ENABLED` | `false` | Enable TrueMoney Angpao voucher redemption |
| `TRUEMONEY_PHONE` | `""` | Recipient mobile number registered with TrueMoney Wallet |
| `PROMPTPAY_ENABLED` | `true` | Enable PromptPay slip upload and `/donate/promptpay/*` routes |
| `PROMPTPAY_SLIP_MAX_BYTES` | `5242880` | Maximum uploaded slip file size in bytes (5 MiB) |
| `BOT_API_TOKEN` | `""` | Optional bearer token allowing a Discord bot to call `/admin/donations/*` |
| `DISCORD_DONATION_WEBHOOK` | `""` | Optional Discord webhook URL for incoming slips and completed donations |
| `DISCORD_AUDIT_LOG_WEBHOOK` | `""` | Optional fallback Discord webhook URL for staff approve/reject audit events |

---

## Local Development & Testing

```bash
python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install "fastapi>=0.162.0" "starlette>=1.3.1" "uvicorn[standard]>=0.54.0" \
  "databases[mysql]>=0.9.0" "sqlalchemy>=2.0" "httpx>=0.27.0" "certifi>=2026.10.19" \
  "orjson>=3.10.0" "pillow>=11.0" "python-multipart>=0.0.33" "python-dotenv>=1.0.0" \
  "stripe>=9.0.0,<10.0.0" "bcrypt>=4.1.0" "pytest>=8.2.0" "pytest-asyncio>=0.23.0" "mypy>=1.10.0"

# Run full unit & security test suite
.venv/bin/pytest -v

# Run static type checks
.venv/bin/mypy app --ignore-missing-imports
```

---

## Security Checklist

- **Keep `.env` out of version control** (`chmod 600 .env`) and generate at least 48 bytes of entropy for `TOMYUM_STORE_HMAC_SECRET` / `BOT_API_TOKEN`:
  ```bash
  python3 -c "import secrets; print(secrets.token_urlsafe(48))"
  ```
- **Use Restricted Stripe API Keys (`rk_live_...`)** with only `Checkout Sessions: Write` permission rather than full root `sk_live_...` keys whenever possible, and always configure `STRIPE_WEBHOOK_SECRET` (`whsec_...`).
- **Verify your TON Mainnet Wallet (`UQ...`)**: `payments-service` automatically validates CRC16-XMODEM checksums, rejects testnet (`0x80`) addresses, and pins `USDT` verification strictly to the official Tether USDt Jetton Master (`0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe`) so attacker-minted fake `"USDT"` tokens are never accepted.
- **Least-Privilege MySQL User**:
  - With `TomYum-OSS`, grant full DML (`SELECT, INSERT, UPDATE`) on `payments.donation_transactions` and read-only `SELECT` on `osu.phpbb_users` (unless using `TOMYUM_DIRECT_DB_GRANT=true`, which also needs `UPDATE` on `osu.phpbb_users`).
  - With `bancho.py`, grant `SELECT, INSERT, UPDATE` on `donation_transactions`, `SELECT, UPDATE` on `users`, and `SELECT` on `sessions`.
- **Terminate TLS in Caddy**: bind `payments-service` to `127.0.0.1:8001` or an internal Docker bridge network so external clients only reach it through Caddy over HTTPS.

---

## License

[MIT](LICENSE)
