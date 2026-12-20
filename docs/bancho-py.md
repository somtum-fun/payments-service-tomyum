# Deploying `payments-service` with `bancho.py`

This guide covers end-to-end deployment of `payments-service` alongside **[bancho.py](https://github.com/osuAkatsuki/bancho.py)** and any `bancho.py` web frontend (such as `guweb`, `gulag-web`, or a custom React / Vue / Next.js SPA) using `BACKEND_MODE=bancho`.

### Key Highlights for `bancho.py` Operators
- **Zero `bancho.py` source patches required:** `payments-service` connects to MySQL and updates `users.donor_end` and `users.priv` atomically under `SELECT ... FOR UPDATE` transactions across all 4 payment rails (Stripe, TON / USDT on TON, TrueMoney, and PromptPay).
- **Flexible authentication:** works out of the box with `bancho.py` `sessions` cookies/tokens, `bancho.py`'s native `bcrypt(md5(password))` credentials, server-to-server `X-Internal-Token` + `X-User-Id` forwarding from your web backend, or public donate-by-username (`BANCHO_ALLOW_UNAUTHENTICATED_DONATE=true`).
- **Configurable supporter bitmask (`BANCHO_SUPPORTER_PRIV_BIT`):** supports both classic `4` (`1 << 2`) and `osuAkatsuki/bancho.py` `16` (`Privileges.SUPPORTER = 1 << 4`) or `48` (`Privileges.SUPPORTER | Privileges.PREMIUM`).

---

## 1. Database Setup & Migrations

`payments-service` can either **share `bancho.py`'s MySQL database** directly (`DB_NAME=bancho`, simplest setup) or keep `donation_transactions` in a separate `payments` database on the same MySQL server (`DB_NAME=payments` with `BANCHO_DB_NAME=bancho`).

### Option A: Share `bancho.py`'s Database (`DB_NAME=bancho`)

Apply migrations `001`..`003` directly to your `bancho` database (they only create and alter `donation_transactions`, leaving all existing `bancho.py` tables untouched):

```bash
mysql -h 127.0.0.1 -u bancho -p bancho < migrations/001_donation_transactions.sql
mysql -h 127.0.0.1 -u bancho -p bancho < migrations/002_store_order_id.sql
mysql -h 127.0.0.1 -u bancho -p bancho < migrations/003_ton_crypto.sql
```

### Option B: Separate `payments` Database (`DB_NAME=payments`, `BANCHO_DB_NAME=bancho`)

```sql
CREATE DATABASE IF NOT EXISTS payments CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'payments'@'%' IDENTIFIED BY 'replace_with_strong_db_password';
GRANT SELECT, INSERT, UPDATE, DELETE ON payments.* TO 'payments'@'%';
GRANT SELECT, UPDATE ON bancho.users TO 'payments'@'%';
GRANT SELECT ON bancho.sessions TO 'payments'@'%';
GRANT INSERT ON bancho.logs TO 'payments'@'%';
FLUSH PRIVILEGES;
```

Then run `001`..`003` against `payments`.

---

## 2. Environment Configuration (`.env`)

Copy `.env.example` to `.env` and configure `BACKEND_MODE=bancho`:

```dotenv
APP_HOST=0.0.0.0
APP_PORT=8001

BACKEND_MODE=bancho

DB_HOST=mysql
DB_PORT=3306
DB_USER=bancho
DB_PASS=replace_with_strong_db_password
DB_NAME=bancho
# Only needed if DB_NAME is separate from bancho.py's database:
BANCHO_DB_NAME=bancho

DOMAIN=example.com
PUBLIC_BASE_URL=https://payment.example.com
SUPPORT_URL=https://example.com/support

# --- Privilege Bitmasks ---
# Bitmask OR'd into `users.priv` upon payment:
# - Set 4  (1 << 2) for classic Ripple/custom schemas where SUPPORTER = 4
# - Set 16 (1 << 4) for upstream osuAkatsuki/bancho.py Privileges.SUPPORTER
# - Set 48 (16 | 32) for upstream osuAkatsuki/bancho.py SUPPORTER | PREMIUM (DONATOR)
BANCHO_SUPPORTER_PRIV_BIT=4

# Bitmask required on `users.priv` to use /admin/donations/* (24576 = (1<<13)|(1<<14) = ADMIN | DEV)
BANCHO_ADMIN_PRIV_MASK=24576

# Set true if your frontend lets anyone enter a username to buy/gift supporter without logging in first
BANCHO_ALLOW_UNAUTHENTICATED_DONATE=false

# Optional: shared secret if your web backend (e.g. guweb) proxies requests with X-Internal-Token + X-User-Id
BANCHO_INTERNAL_TOKEN=
# Optional: webhook URL notified after every completed donation (e.g. to refresh online Player cache)
BANCHO_POST_PAYMENT_WEBHOOK_URL=

# --- Conversion Rate (THB -> Supporter Days) ---
# Examples:
# - DONATION_DAYS_PER_THB=0.6  ->  50 THB = 30 days (1 mo), 150 THB = 90 days (3 mo), 300 THB = 180 days (6 mo)
# - DONATION_DAYS_PER_THB=1.8  ->  50 THB = 90 days (3 mo), 100 THB = 180 days (6 mo), 200 THB = 360 days (12 mo)
DONATION_DAYS_PER_THB=1.8

# --- Payment Rails ---
STRIPE_SECRET_KEY=rk_live_your_restricted_key
STRIPE_WEBHOOK_SECRET=whsec_your_webhook_secret
STRIPE_CURRENCY=thb
STRIPE_THB_TO_USD_RATE=0.028

TON_ENABLED=true
TON_WALLET_ADDRESS=UQ_your_48_char_mainnet_ton_wallet_address
TONCENTER_API_URL=https://toncenter.com/api/v3
TONCENTER_API_KEY=
TON_QUOTE_TTL_SECONDS=1800

TRUEMONEY_ENABLED=false
TRUEMONEY_PHONE=

PROMPTPAY_ENABLED=true
PROMPTPAY_SLIP_MAX_BYTES=5242880

BOT_API_TOKEN=
DISCORD_DONATION_WEBHOOK=
DISCORD_AUDIT_LOG_WEBHOOK=
```

### How Atomic `donor_end` & `priv` Fulfilment Works

Whenever any of the 4 payment rails settles, `payments-service` opens a database transaction, locks the `donation_transactions` row (`FOR UPDATE`) and the recipient's `users` row (`FOR UPDATE`), and executes:

```sql
UPDATE `bancho`.`users`
SET donor_end = GREATEST(UNIX_TIMESTAMP(), COALESCE(donor_end, 0)) + :added_seconds,
    priv      = priv | :priv_bit
WHERE id = :id;
```

- **New or expired supporters** (`donor_end == 0` or `donor_end < now`) receive `now + (days * 86400)`.
- **Active supporters** (`donor_end > now`) have their remaining time seamlessly extended (`donor_end + (days * 86400)`), never overwritten.
- Duplicate webhooks, retried verify calls, and concurrent background sweeps are blocked by `WHERE id = :id AND status = 'pending'` + row locks + unique `onchain_tx_hash` constraints.

---

## 3. Caddy Reverse Proxy Configuration

Always terminate TLS with **Caddy**. If your frontend SPA runs on `https://example.com` and calls `https://payment.example.com`, you can configure CORS and reverse-proxying directly in your `Caddyfile`:

```caddyfile
payment.example.com {
    encode zstd gzip

    # Block internal TomYum store endpoints
    @store path /store/*
    respond @store "Not Found" 404

    # Optional CORS headers if your SPA calls payment.example.com cross-origin from example.com
    @cors_preflight method OPTIONS
    handle @cors_preflight {
        header Access-Control-Allow-Origin "https://example.com"
        header Access-Control-Allow-Methods "GET, POST, OPTIONS"
        header Access-Control-Allow-Headers "Authorization, Content-Type, X-Username, X-Password"
        header Access-Control-Allow-Credentials "true"
        respond "" 204
    }

    header Access-Control-Allow-Origin "https://example.com"
    header Access-Control-Allow-Credentials "true"

    reverse_proxy 127.0.0.1:8001
}
```

*(Alternatively, mount `payments-service` on the same origin under `example.com` using `handle_path /api/payments/* { reverse_proxy 127.0.0.1:8001 }` in your `example.com` Caddy block so session cookies work first-party without CORS!)*

---

## 4. Stripe Webhook Setup

1. Open [Stripe Dashboard → Developers → Webhooks](https://dashboard.stripe.com/webhooks).
2. Add endpoint URL:
   ```text
   https://payment.example.com/donate/stripe/webhook
   ```
3. Select events:
   - `checkout.session.completed`
   - `checkout.session.async_payment_succeeded`
   - `checkout.session.async_payment_failed`
   - `checkout.session.expired`
4. Set `STRIPE_WEBHOOK_SECRET=whsec_...` in `.env` and restart `payments-service`.

---

## 5. Calling `payments-service` from `guweb` or a Custom SPA

### Choosing an Authentication Method

Every `/donate/*` checkout endpoint supports four ways to identify the donor:
1. **Session Cookie / Bearer Token** (if your `bancho.py` stack stores web sessions in MySQL `sessions`): send `Cookie: session=<token>` or `Authorization: Bearer <token>`.
2. **Player Credentials (`bcrypt(md5(password))`)**: send `Authorization: Basic base64(username:password)` (or `X-Username` + `X-Password` headers). `payments-service` hashes the password with MD5 and checks `users.pw_bcrypt` identically to `bancho.py`.
3. **Server-to-Server Proxy from `guweb`**: if `guweb` verifies its own Redis session on the server side, forward the request from `guweb`'s Python backend to `http://payments:8001/donate/...` with `X-Internal-Token: <BANCHO_INTERNAL_TOKEN>` and `X-User-Id: <logged_in_user_id>`.
4. **Public Username Checkout (`BANCHO_ALLOW_UNAUTHENTICATED_DONATE=true`)**: pass `target_username` (or `target_user_id`) in the request body — great for a friction-free supporter store page where players type their osu! username and pay immediately.

All four rails also accept `target_username` or `target_user_id` to **gift supporter** to another player!

---

### Frontend Integration Examples

#### A. Discover Active Rails & Lookup Recipient Username

```javascript
// 1. Fetch active payment methods and THB -> days rate
const cfg = await fetch("https://payment.example.com/donate/providers").then(r => r.json());
// { status: "ok", backend: "bancho", days_per_thb: 1.8, providers: { stripe: true, ton: true, ... } }

// 2. Validate recipient username before checkout
const userRes = await fetch("https://payment.example.com/donate/users/lookup?username=Cookiezi").then(r => r.json());
// { status: "ok", user: { id: 101, name: "Cookiezi" } }
```

#### B. Stripe Hosted Checkout (`/donate/stripe/checkout`)

```javascript
const res = await fetch("https://payment.example.com/donate/stripe/checkout", {
  method: "POST",
  credentials: "include",
  headers: {
    "Content-Type": "application/json",
    // Or omit Authorization if using session cookie or BANCHO_ALLOW_UNAUTHENTICATED_DONATE=true
    "Authorization": "Basic " + btoa(`${username}:${password}`),
  },
  body: JSON.stringify({
    amount_thb: 100,
    target_username: "Cookiezi", // optional: gift to friend (omit to buy for self)
    anonymous: false,
    message: "Enjoy supporter!",
  }),
});
const data = await res.json();
if (data.status === "ok") {
  window.location.href = data.url; // Redirect to Stripe Checkout
}
```

#### C. Direct On-Chain `USDT (TON)` or `TON` (`/donate/ton/*`)

```javascript
// 1. Create a 30-minute locked quote
const quoteRes = await fetch("https://payment.example.com/donate/ton/checkout", {
  method: "POST",
  credentials: "include",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    amount_thb: 100,
    asset: "USDT", // "USDT" (Tether USDt on TON) or "TON"
    target_username: "Cookiezi",
  }),
});
const quote = await quoteRes.json();
/*
  quote = {
    status: "ok",
    transaction_id: 42,
    asset: "USDT",
    amount_formatted: "2.93",
    amount_units: 2930000,
    days_requested: 180.0,
    memo: "SD-101-K9M4P2",          // Player MUST include this memo/comment!
    recipient_address: "UQ...",    // Render QR from quote.ton_uri
    ton_uri: "ton://transfer/...",
    tonkeeper_url: "https://app.tonkeeper.com/transfer/...",
    expires_in_seconds: 1800
  }
*/

// 2. Poll every 8 seconds while the modal is open (even if closed, sweep_ton_orders() settles it within 25s!)
const timer = setInterval(async () => {
  const v = await fetch(`https://payment.example.com/donate/ton/${quote.transaction_id}/verify`, {
    method: "POST",
    credentials: "include",
  }).then(r => r.json());

  if (v.status === "paid") {
    clearInterval(timer);
    alert(`Payment confirmed! Supporter active until ${new Date(v.donor_end * 1000).toLocaleDateString()}`);
  }
}, 8000);
```

#### D. TrueMoney Wallet Voucher (`/donate/truemoney/redeem`)

```javascript
const res = await fetch("https://payment.example.com/donate/truemoney/redeem", {
  method: "POST",
  credentials: "include",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    voucher_code: "https://gift.truemoney.com/campaign/?v=019...",
    target_username: "Cookiezi",
  }),
}).then(r => r.json());
// { status: "success", amount_thb: 50.0, days_granted: 90.0, donor_end: 1807776000 }
```

#### E. PromptPay Slip Upload (`/donate/promptpay/submit`) & Staff Review

```javascript
const form = new FormData();
form.append("amount_thb", "100");
form.append("target_username", "Cookiezi");
form.append("message", "PromptPay transfer");
form.append("slip", fileInput.files[0]); // PNG/JPEG/WebP bank slip

const res = await fetch("https://payment.example.com/donate/promptpay/submit", {
  method: "POST",
  credentials: "include",
  body: form,
}).then(r => r.json());
// HTTP 201: { status: "pending", transaction_id: 43, ... }
```

Staff members (`users.priv & BANCHO_ADMIN_PRIV_MASK != 0`) or your Discord bot (`Authorization: Bearer <BOT_API_TOKEN>`) can list and review pending PromptPay slips:

```bash
# List pending slips
curl -fsS "https://payment.example.com/admin/donations?status=pending&provider=promptpay" \
  -H "Authorization: Bearer ${BOT_API_TOKEN}"

# Approve slip #43 (grants supporter days atomically)
curl -fsS -X POST "https://payment.example.com/admin/donations/43/approve" \
  -H "Authorization: Bearer ${BOT_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"actual_amount_thb": 100, "note": "Verified KBank slip"}'
```

---

## 6. Optional: Syncing Online In-Memory `Player` State in `bancho.py`

When a player is **offline** during payment, `bancho.py` automatically loads their new `priv` and `donor_end` from MySQL on their next login.

If a player is **currently online in-game** when their payment settles and you want their yellow supporter tag / osu!direct access to appear immediately without relogging, you can optionally point `BANCHO_POST_PAYMENT_WEBHOOK_URL` at a lightweight internal endpoint on `bancho.py` that reloads `priv` and `donor_end` from MySQL (without modifying `donor_end` again). Otherwise, simply ask the player to reconnect in-game after donating.

---

## 7. Verification Steps

1. **Check Service Health & Active Rails:**
   ```bash
   curl -fsS https://payment.example.com/health
   # {"status":"ok","backend":"bancho"}

   curl -fsS https://payment.example.com/donate/providers
   ```
2. **Verify `bancho.py` User Lookup & `bcrypt(md5(password))` Auth:**
   ```bash
   curl -fsS "https://payment.example.com/donate/users/lookup?user_id=3"

   curl -fsS -X POST "https://payment.example.com/donate/auth/verify" \
     -H "Content-Type: application/json" \
     -d '{"username": "TestPlayer", "password": "their_osu_password"}'
   ```
3. **Verify `TON` / `USDT` Quote Generation:**
   ```bash
   curl -fsS -X POST "https://payment.example.com/donate/ton/checkout" \
     -u "TestPlayer:their_osu_password" \
     -H "Content-Type: application/json" \
     -d '{"amount_thb": 50, "asset": "USDT"}'
   ```
   Confirm `"status": "ok"`, `"memo": "SD-..."`, and your `UQ...` wallet address are returned, then inspect `SELECT id, provider, status, crypto_asset, crypto_amount_units, crypto_memo FROM donation_transactions ORDER BY id DESC LIMIT 1;` in MySQL.
