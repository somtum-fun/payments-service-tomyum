"""Direct on-chain TON and USDT (TON Jetton) adapter.

Quotes exact base-unit amounts (nanotons for TON, micro-USDT for Tether USDt on TON) with a
per-order memo tag, builds wallet deep links (ton:// and Tonkeeper universal links), and verifies
incoming mainnet transfers directly against Toncenter API v3 without third-party custody or fees.
"""
from __future__ import annotations

import base64
import secrets
import string
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_UP
from typing import Any, Final
from urllib.parse import quote

import httpx

from app import settings

# Official Tether USDt Jetton Master on TON Mainnet (6 decimals).
USDT_JETTON_MASTER_FRIENDLY: Final[str] = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
USDT_JETTON_MASTER_RAW: Final[str] = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"

SUPPORTED_ASSETS: Final[set[str]] = {"USDT", "TON"}
ASSET_DECIMALS: Final[dict[str, int]] = {
    "USDT": 6,
    "TON": 9,
}

_TONAPI_RATES_URL: Final[str] = (
    f"https://tonapi.io/v2/rates?tokens=ton,{USDT_JETTON_MASTER_FRIENDLY}&currencies=usd,thb"
)
_BINANCE_TONUSDT_URL: Final[str] = "https://api.binance.com/api/v3/ticker/price?symbol=TONUSDT"
_COINGECKO_RATES_URL: Final[str] = (
    "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network,tether&vs_currencies=usd,thb"
)

_RATE_CACHE_TTL_SECONDS: Final[float] = 60.0
_rate_cache: tuple[float, dict[str, Decimal]] | None = None

_MEMO_ALPHABET: Final[str] = string.ascii_uppercase + string.digits


class TonError(ValueError):
    """Base error for TON quote or verification failures."""


class TonRateError(TonError):
    """Raised when live TON/fiat exchange rates cannot be fetched safely."""


@dataclass(frozen=True)
class TonQuote:
    asset: str
    decimals: int
    amount_units: int
    amount_formatted: str
    rate_thb: float
    rate_usd: float


@dataclass(frozen=True)
class OnchainMatch:
    tx_hash: str
    asset: str
    amount_units: int
    amount_formatted: str
    sender_raw: str
    timestamp: int
    memo: str


@dataclass(frozen=True)
class OnchainCheckResult:
    match: OnchainMatch | None
    underpaid_units: int | None = None
    underpaid_tx_hash: str | None = None


def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def normalize_ton_address(address: str, *, reject_testnet: bool = False) -> str:
    """Normalize a friendly (UQ.../EQ...) or raw (0:...) TON address to lowercase '<wc>:<64-hex>'."""
    raw_str = (address or "").strip()
    if not raw_str:
        raise TonError("Empty TON address.")

    if ":" in raw_str:
        parts = raw_str.split(":", 1)
        try:
            workchain = int(parts[0])
            account_id = bytes.fromhex(parts[1])
        except ValueError as exc:
            raise TonError(f"Invalid raw TON address: {address!r}") from exc
        if workchain not in (-1, 0) or len(account_id) != 32:
            raise TonError(f"Invalid raw TON address workchain or length: {address!r}")
        return f"{workchain}:{account_id.hex()}"

    normalized_b64 = raw_str.replace("+", "-").replace("/", "_")
    padding = "=" * ((4 - len(normalized_b64) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(normalized_b64 + padding)
    except Exception as exc:
        raise TonError(f"Invalid base64 TON address: {address!r}") from exc

    if len(decoded) != 36:
        raise TonError(f"Invalid TON address byte length ({len(decoded)}): {address!r}")

    expected_crc = crc16_xmodem(decoded[:34])
    actual_crc = int.from_bytes(decoded[34:36], "big")
    if actual_crc != expected_crc:
        raise TonError(f"TON address CRC16 checksum mismatch: {address!r}")

    tag = decoded[0]
    is_testnet = bool(tag & 0x80)
    if reject_testnet and is_testnet:
        raise TonError("Testnet TON address is not allowed in production/mainnet configuration.")
    base_tag = tag & 0x7F
    if base_tag not in (0x11, 0x51):
        raise TonError(f"Unsupported TON address tag 0x{tag:02x}: {address!r}")

    workchain = int.from_bytes(decoded[1:2], "big", signed=True)
    if workchain not in (-1, 0):
        raise TonError(f"Unsupported TON workchain {workchain}: {address!r}")

    return f"{workchain}:{decoded[2:34].hex()}"


def format_ton_friendly(address: str, *, bounceable: bool = False) -> str:
    """Format any TON address as a 48-char mainnet friendly base64url string (UQ... when non-bounceable)."""
    canonical = normalize_ton_address(address)
    wc_str, hex_str = canonical.split(":", 1)
    workchain_byte = int(wc_str).to_bytes(1, "big", signed=True)
    tag_byte = b"\x11" if bounceable else b"\x51"
    payload = tag_byte + workchain_byte + bytes.fromhex(hex_str)
    crc_bytes = crc16_xmodem(payload).to_bytes(2, "big")
    return base64.urlsafe_b64encode(payload + crc_bytes).decode("ascii").rstrip("=")


def configured_wallet_raw() -> str:
    return normalize_ton_address(settings.TON_WALLET_ADDRESS, reject_testnet=True)


def configured_wallet_friendly() -> str:
    # Non-bounceable (UQ...) so transfers never bounce even if a fresh wallet contract isn't deployed yet.
    return format_ton_friendly(configured_wallet_raw(), bounceable=False)


def generate_memo(prefix_id: int, *, prefix: str = "ST") -> str:
    token = "".join(secrets.choice(_MEMO_ALPHABET) for _ in range(6))
    return f"{prefix}-{prefix_id}-{token}"


def format_units(asset: str, units: int) -> str:
    asset_upper = asset.upper()
    decimals = ASSET_DECIMALS[asset_upper]
    value = Decimal(units) / (Decimal(10) ** decimals)
    if asset_upper == "USDT":
        # Always at least 2 decimal places (e.g. 2.00), keeping extra non-zero decimals if any.
        text = f"{value:.6f}".rstrip("0")
        whole, _, frac = text.partition(".")
        return f"{whole}.{frac.ljust(2, '0')}"
    # TON: up to 9 decimals, trimmed cleanly to at least 4 decimals when non-round or 2 when round.
    text = f"{value:.9f}".rstrip("0")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


def build_payment_links(*, asset: str, amount_units: int, memo: str, recipient_friendly: str | None = None) -> dict[str, str]:
    asset_upper = asset.upper()
    if asset_upper not in SUPPORTED_ASSETS:
        raise TonError(f"Unsupported asset: {asset}")
    recipient = recipient_friendly or configured_wallet_friendly()
    encoded_memo = quote(memo, safe="")
    if asset_upper == "USDT":
        query = f"jetton={USDT_JETTON_MASTER_FRIENDLY}&amount={amount_units}&text={encoded_memo}"
    else:
        query = f"amount={amount_units}&text={encoded_memo}"
    return {
        "recipient_address": recipient,
        "ton_uri": f"ton://transfer/{recipient}?{query}",
        "tonkeeper_url": f"https://app.tonkeeper.com/transfer/{recipient}?{query}",
        "jetton_master": USDT_JETTON_MASTER_FRIENDLY if asset_upper == "USDT" else "",
    }


def _validate_rates(rates: dict[str, Decimal]) -> bool:
    ton_usd = rates.get("ton_usd")
    ton_thb = rates.get("ton_thb")
    usdt_thb = rates.get("usdt_thb")
    if ton_usd is None or ton_thb is None or usdt_thb is None:
        return False
    return (
        Decimal("0.05") <= ton_usd <= Decimal("1000")
        and Decimal("1.0") <= ton_thb <= Decimal("50000")
        and Decimal("15.0") <= usdt_thb <= Decimal("100.0")
    )


async def fetch_rates(*, force_refresh: bool = False) -> dict[str, Decimal]:
    """Return live {'ton_usd', 'ton_thb', 'usdt_usd', 'usdt_thb'} rates, cached for 60s."""
    global _rate_cache
    now = time.monotonic()
    if not force_refresh and _rate_cache is not None and (now - _rate_cache[0]) < _RATE_CACHE_TTL_SECONDS:
        return _rate_cache[1]

    fallback_usd_thb = Decimal("1") / Decimal(str(settings.STRIPE_THB_TO_USD_RATE or 0.028))
    async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": "payments-service/1.1"}) as client:
        # 1. Primary: TonAPI v2 rates (native TON + Tether USDt in USD & THB).
        try:
            resp = await client.get(_TONAPI_RATES_URL)
            if resp.status_code == 200:
                payload = resp.json().get("rates") or {}
                ton_prices = (payload.get("TON") or {}).get("prices") or {}
                usdt_prices = (payload.get(USDT_JETTON_MASTER_FRIENDLY) or {}).get("prices") or {}
                if ton_prices.get("USD") and ton_prices.get("THB"):
                    rates = {
                        "ton_usd": Decimal(str(ton_prices["USD"])),
                        "ton_thb": Decimal(str(ton_prices["THB"])),
                        "usdt_usd": Decimal(str(usdt_prices.get("USD") or "1.0")),
                        "usdt_thb": Decimal(str(usdt_prices.get("THB") or fallback_usd_thb)),
                    }
                    if _validate_rates(rates):
                        _rate_cache = (now, rates)
                        return rates
        except Exception as exc:
            print(f"[ton] TonAPI rates fetch failed: {exc!r}", flush=True)

        # 2. Secondary: CoinGecko (TON + Tether in USD & THB).
        try:
            resp = await client.get(_COINGECKO_RATES_URL)
            if resp.status_code == 200:
                payload = resp.json()
                ton_p = payload.get("the-open-network") or {}
                usdt_p = payload.get("tether") or {}
                if ton_p.get("usd") and ton_p.get("thb"):
                    rates = {
                        "ton_usd": Decimal(str(ton_p["usd"])),
                        "ton_thb": Decimal(str(ton_p["thb"])),
                        "usdt_usd": Decimal(str(usdt_p.get("usd") or "1.0")),
                        "usdt_thb": Decimal(str(usdt_p.get("thb") or fallback_usd_thb)),
                    }
                    if _validate_rates(rates):
                        _rate_cache = (now, rates)
                        return rates
        except Exception as exc:
            print(f"[ton] CoinGecko rates fetch failed: {exc!r}", flush=True)

        # 3. Tertiary: Binance TONUSDT + configured USD/THB rate.
        try:
            resp = await client.get(_BINANCE_TONUSDT_URL)
            if resp.status_code == 200:
                ton_usd = Decimal(str(resp.json()["price"]))
                rates = {
                    "ton_usd": ton_usd,
                    "ton_thb": ton_usd * fallback_usd_thb,
                    "usdt_usd": Decimal("1.0"),
                    "usdt_thb": fallback_usd_thb,
                }
                if _validate_rates(rates):
                    _rate_cache = (now, rates)
                    return rates
        except Exception as exc:
            print(f"[ton] Binance rates fetch failed: {exc!r}", flush=True)

    raise TonRateError("Live TON exchange rates could not be reached. Please try again in a moment.")


async def quote_amount(
    *,
    asset: str,
    amount_thb: float,
    charge_currency: str | None = None,
    charge_amount: float | None = None,
) -> TonQuote:
    """Compute an exact base-unit quote where the formatted display string and integer units match 100%."""
    asset_upper = (asset or "").strip().upper()
    if asset_upper not in SUPPORTED_ASSETS:
        raise TonError("Choose either USDT or TON.")

    thb_dec = Decimal(str(amount_thb))
    if thb_dec <= 0:
        raise TonError("Order amount must be greater than zero.")

    use_usd = charge_currency == "usd" and charge_amount is not None and charge_amount > 0
    usd_dec = Decimal(str(charge_amount)) if use_usd else None

    if asset_upper == "USDT":
        try:
            rates = await fetch_rates()
            usdt_thb = rates["usdt_thb"]
            usdt_usd = rates["usdt_usd"]
        except TonRateError:
            if not use_usd:
                usdt_thb = Decimal("1") / Decimal(str(settings.STRIPE_THB_TO_USD_RATE or 0.028))
                usdt_usd = Decimal("1.0")
            else:
                usdt_usd = Decimal("1.0")
                usdt_thb = Decimal("1") / Decimal(str(settings.STRIPE_THB_TO_USD_RATE or 0.028))

        if usd_dec is not None:
            # Outside Thailand osu-web prices orders directly in US$ (e.g. US$2.00 -> 2.00 USDT).
            human_usdt = usd_dec.quantize(Decimal("0.01"), rounding=ROUND_UP)
        else:
            human_usdt = (thb_dec / usdt_thb).quantize(Decimal("0.01"), rounding=ROUND_UP)
        if human_usdt < Decimal("0.01"):
            human_usdt = Decimal("0.01")
        units = int(human_usdt * Decimal(1_000_000))
        formatted = format_units("USDT", units)
        assert Decimal(formatted) * Decimal(1_000_000) == Decimal(units)
        return TonQuote(
            asset="USDT",
            decimals=6,
            amount_units=units,
            amount_formatted=formatted,
            rate_thb=float(round(usdt_thb, 4)),
            rate_usd=float(round(usdt_usd, 4)),
        )

    # Native TON: always require a live verified TON rate.
    rates = await fetch_rates()
    ton_usd = rates["ton_usd"]
    ton_thb = rates["ton_thb"]
    if usd_dec is not None:
        human_ton = (usd_dec / ton_usd).quantize(Decimal("0.0001"), rounding=ROUND_UP)
    else:
        human_ton = (thb_dec / ton_thb).quantize(Decimal("0.0001"), rounding=ROUND_UP)
    if human_ton < Decimal("0.0001"):
        human_ton = Decimal("0.0001")
    units = int(human_ton * Decimal(1_000_000_000))
    formatted = format_units("TON", units)
    assert Decimal(formatted) * Decimal(1_000_000_000) == Decimal(units)
    return TonQuote(
        asset="TON",
        decimals=9,
        amount_units=units,
        amount_formatted=formatted,
        rate_thb=float(round(ton_thb, 4)),
        rate_usd=float(round(ton_usd, 4)),
    )


def decode_simple_boc_comment(boc_b64: str | None) -> str | None:
    """Minimal fallback parser for a single-cell standard BOC containing opcode 0x00000000 + UTF-8 text."""
    if not boc_b64 or not isinstance(boc_b64, str):
        return None
    try:
        pad = "=" * ((4 - len(boc_b64) % 4) % 4)
        data = base64.b64decode(boc_b64 + pad)
        if len(data) < 12 or data[:4] != b"\xb5\xee\x9c\x72":
            return None
        flags_byte = data[4]
        has_idx = bool(flags_byte & 0x80)
        has_crc32c = bool(flags_byte & 0x40)
        size_bytes = flags_byte & 0x07
        if size_bytes == 0 or size_bytes > 4:
            return None
        off_bytes = data[5]
        pos = 6
        cells = int.from_bytes(data[pos:pos + size_bytes], "big")
        pos += size_bytes
        roots = int.from_bytes(data[pos:pos + size_bytes], "big")
        pos += size_bytes
        pos += size_bytes  # absent
        tot_cells_size = int.from_bytes(data[pos:pos + off_bytes], "big")
        pos += off_bytes
        pos += roots * size_bytes  # root_list
        if has_idx:
            pos += cells * off_bytes
        if has_crc32c:
            data = data[:-4]
        if cells != 1 or pos + 2 > len(data) or tot_cells_size <= 2:
            return None
        d1, d2 = data[pos], data[pos + 1]
        if (d1 & 0x07) != 0:  # Only single root cell with 0 refs needed for short order memos.
            return None
        data_len = (d2 >> 1) + (d2 & 1)
        payload = data[pos + 2:pos + 2 + data_len]
        if (d2 & 1) and payload:
            # Strip trailing bit-padding marker (topmost '1' bit and zeros below it).
            last = payload[-1]
            if last == 0x80:
                payload = payload[:-1]
        if len(payload) < 4 or payload[:4] != b"\x00\x00\x00\x00":
            return None
        return payload[4:].decode("utf-8", errors="strict").strip()
    except Exception:
        return None


def extract_toncenter_comment(decoded_obj: Any, raw_boc_b64: str | None = None) -> str:
    """Extract UTF-8 text comment from Toncenter v3 decoded payload, with BOC fallback."""
    if isinstance(decoded_obj, dict):
        dtype = decoded_obj.get("@type") or decoded_obj.get("type")
        if dtype == "text_comment":
            comment = decoded_obj.get("comment")
            if comment is None:
                comment = decoded_obj.get("text")
            if isinstance(comment, str):
                return comment.strip()
    fallback = decode_simple_boc_comment(raw_boc_b64)
    return fallback.strip() if fallback else ""


def _toncenter_headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "payments-service/1.1"}
    if settings.TONCENTER_API_KEY:
        headers["X-API-Key"] = settings.TONCENTER_API_KEY
    return headers


async def fetch_recent_onchain_activity(
    *,
    wallet_raw: str | None = None,
    need_usdt: bool = True,
    need_ton: bool = True,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch recent incoming USDT Jetton transfers and/or native TON transactions from Toncenter v3."""
    target_raw = normalize_ton_address(wallet_raw or configured_wallet_raw(), reject_testnet=True)
    usdt_transfers: list[dict[str, Any]] = []
    ton_txs: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=12.0, headers=_toncenter_headers()) as client:
        if need_usdt:
            resp = await client.get(
                f"{settings.TONCENTER_API_URL}/jetton/transfers",
                params={
                    "owner_address": target_raw,
                    "jetton_master": USDT_JETTON_MASTER_RAW,
                    "direction": "in",
                    "limit": limit,
                    "sort": "desc",
                },
            )
            if resp.status_code != 200:
                raise TonError(f"Toncenter jetton/transfers returned HTTP {resp.status_code}")
            usdt_transfers = list(resp.json().get("jetton_transfers") or [])

        if need_ton:
            resp = await client.get(
                f"{settings.TONCENTER_API_URL}/transactions",
                params={
                    "account": target_raw,
                    "limit": limit,
                    "sort": "desc",
                },
            )
            if resp.status_code != 200:
                raise TonError(f"Toncenter transactions returned HTTP {resp.status_code}")
            ton_txs = list(resp.json().get("transactions") or [])

    return usdt_transfers, ton_txs


def match_transfer_from_feed(
    *,
    asset: str,
    expected_units: int,
    expected_memo: str,
    min_timestamp: int,
    wallet_raw: str,
    used_tx_hashes: set[str],
    usdt_transfers: list[dict[str, Any]],
    ton_transactions: list[dict[str, Any]],
) -> OnchainCheckResult:
    """Pure deterministic matcher against Toncenter v3 payloads (unit-testable offline!)."""
    target_raw = normalize_ton_address(wallet_raw, reject_testnet=True)
    memo_norm = expected_memo.strip().upper()
    if not memo_norm or expected_units <= 0:
        return OnchainCheckResult(match=None)

    asset_upper = asset.upper()
    underpaid_units: int | None = None
    underpaid_hash: str | None = None

    if asset_upper == "USDT":
        for item in usdt_transfers:
            if item.get("transaction_aborted", True) is not False:
                continue
            raw_hash = str(item.get("transaction_hash") or "").strip()
            if not raw_hash:
                continue
            canonical_hash = f"ton-usdt:{raw_hash}"
            if canonical_hash in used_tx_hashes:
                continue
            try:
                dest_raw = normalize_ton_address(str(item.get("destination") or ""))
                master_raw = normalize_ton_address(str(item.get("jetton_master") or ""))
            except TonError:
                continue

            # CRITICAL: Reject any transfer not going to our exact wallet OR not minted by official Tether USDt!
            if dest_raw != target_raw or master_raw != USDT_JETTON_MASTER_RAW:
                continue

            tx_now = int(item.get("transaction_now") or 0)
            if tx_now < min_timestamp:
                continue

            comment = extract_toncenter_comment(
                item.get("decoded_forward_payload"),
                item.get("forward_payload"),
            )
            if comment.upper() != memo_norm:
                continue

            try:
                amount_units = int(str(item.get("amount") or "0"))
            except ValueError:
                continue
            if amount_units < expected_units:
                if underpaid_units is None or amount_units > underpaid_units:
                    underpaid_units = amount_units
                    underpaid_hash = canonical_hash
                continue

            sender_raw = ""
            try:
                sender_raw = normalize_ton_address(str(item.get("source") or ""))
            except TonError:
                sender_raw = str(item.get("source") or "")

            return OnchainCheckResult(
                match=OnchainMatch(
                    tx_hash=canonical_hash,
                    asset="USDT",
                    amount_units=amount_units,
                    amount_formatted=format_units("USDT", amount_units),
                    sender_raw=sender_raw,
                    timestamp=tx_now,
                    memo=comment,
                )
            )

        return OnchainCheckResult(
            match=None,
            underpaid_units=underpaid_units,
            underpaid_tx_hash=underpaid_hash,
        )

    if asset_upper == "TON":
        for tx in ton_transactions:
            desc = tx.get("description") or {}
            if desc.get("aborted", False) is not False:
                continue
            raw_hash = str(tx.get("hash") or "").strip()
            if not raw_hash:
                continue
            canonical_hash = f"ton-native:{raw_hash}"
            if canonical_hash in used_tx_hashes:
                continue

            in_msg = tx.get("in_msg") or {}
            if not in_msg or in_msg.get("bounced", False) is not False:
                continue

            try:
                acct_raw = normalize_ton_address(str(tx.get("account") or ""))
                dest_raw = normalize_ton_address(str(in_msg.get("destination") or ""))
            except TonError:
                continue
            if acct_raw != target_raw or dest_raw != target_raw:
                continue

            tx_now = int(tx.get("now") or 0)
            if tx_now < min_timestamp:
                continue

            mc = in_msg.get("message_content") or {}
            comment = extract_toncenter_comment(mc.get("decoded"), mc.get("body"))
            if comment.upper() != memo_norm:
                continue

            try:
                amount_units = int(str(in_msg.get("value") or "0"))
            except ValueError:
                continue
            if amount_units < expected_units:
                if underpaid_units is None or amount_units > underpaid_units:
                    underpaid_units = amount_units
                    underpaid_hash = canonical_hash
                continue

            sender_raw = ""
            try:
                sender_raw = normalize_ton_address(str(in_msg.get("source") or ""))
            except TonError:
                sender_raw = str(in_msg.get("source") or "")

            return OnchainCheckResult(
                match=OnchainMatch(
                    tx_hash=canonical_hash,
                    asset="TON",
                    amount_units=amount_units,
                    amount_formatted=format_units("TON", amount_units),
                    sender_raw=sender_raw,
                    timestamp=tx_now,
                    memo=comment,
                )
            )

        return OnchainCheckResult(
            match=None,
            underpaid_units=underpaid_units,
            underpaid_tx_hash=underpaid_hash,
        )

    raise TonError(f"Unsupported asset: {asset}")
