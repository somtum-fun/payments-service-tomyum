"""Security and unit tests for direct on-chain TON & USDT (TON Jetton) payment verification."""
from __future__ import annotations

import base64
from decimal import Decimal
import unittest
from unittest.mock import AsyncMock, patch

from app.adapters import ton


OWNER_FRIENDLY_UQ = "UQB3lYAfmGh9ivPB0yrklqMJyLxnqsMN8R0LbfMKdbT6LUFG"
OWNER_RAW = "0:7795801f98687d8af3c1d32ae496a309c8bc67aac30df11d0b6df30a75b4fa2d"
FAKE_JETTON_RAW = "0:1111111111111111111111111111111111111111111111111111111111111111"
SENDER_RAW = "0:1313592d9771b084c6589d78da7802f83c1e83c7ba8fb4b943d77e12dd93a9ad"


def _make_single_cell_text_boc(comment: str) -> str:
    """Build a minimal 1-cell standard BOC (0xb5ee9c72) with opcode 0x00000000 + UTF-8 text."""
    payload = b"\x00\x00\x00\x00" + comment.encode("utf-8")
    d1 = 0x00
    d2 = len(payload) * 2
    cell = bytes([d1, d2]) + payload
    # flags=0x01 (size_bytes=1, no idx, no crc32c), off_bytes=1, cells=1, roots=1, absent=0, tot_cells_size=len(cell), root_idx=0
    header = b"\xb5\xee\x9c\x72" + bytes([0x01, 0x01, 0x01, 0x01, 0x00, len(cell), 0x00])
    return base64.b64encode(header + cell).decode("ascii")


class TonAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_owner_address_normalization_and_roundtrip(self) -> None:
        self.assertEqual(ton.normalize_ton_address(OWNER_FRIENDLY_UQ, reject_testnet=True), OWNER_RAW)
        bounceable_eq = ton.format_ton_friendly(OWNER_RAW, bounceable=True)
        self.assertTrue(bounceable_eq.startswith("EQ"))
        # Both EQ... and UQ... and uppercase raw normalize to the exact same canonical raw address.
        self.assertEqual(ton.normalize_ton_address(bounceable_eq, reject_testnet=True), OWNER_RAW)
        self.assertEqual(ton.normalize_ton_address(OWNER_RAW.upper(), reject_testnet=True), OWNER_RAW)
        self.assertEqual(ton.format_ton_friendly(OWNER_RAW, bounceable=False), OWNER_FRIENDLY_UQ)

    def test_rejects_bad_crc_and_testnet_addresses(self) -> None:
        corrupted = OWNER_FRIENDLY_UQ[:-1] + ("A" if OWNER_FRIENDLY_UQ[-1] != "A" else "B")
        with self.assertRaises(ton.TonError):
            ton.normalize_ton_address(corrupted)

        # Build a valid-CRC testnet address (tag 0xd1 = non-bounceable testnet).
        wc_byte = (0).to_bytes(1, "big", signed=True)
        payload = b"\xd1" + wc_byte + bytes.fromhex(OWNER_RAW.split(":")[1])
        testnet_addr = base64.urlsafe_b64encode(payload + ton.crc16_xmodem(payload).to_bytes(2, "big")).decode().rstrip("=")
        with self.assertRaises(ton.TonError):
            ton.normalize_ton_address(testnet_addr, reject_testnet=True)

    def test_boc_fallback_comment_decoder(self) -> None:
        boc = _make_single_cell_text_boc("ST-42-A9B8C7")
        self.assertEqual(ton.decode_simple_boc_comment(boc), "ST-42-A9B8C7")
        # Real Toncenter v3 BOC captured from mainnet probe:
        real_boc = "te6cckEBAQEAJgAASAAAAAB5VFk0ZE8xUjNFUDdhcTVQMmtSWW1hS2NoWWhkLXZvVajacJ4="
        self.assertEqual(ton.decode_simple_boc_comment(real_boc), "yTY4dO1R3EP7aq5P2kRYmaKchYhd-voU")

    def test_rejects_fake_usdt_jetton_master(self) -> None:
        fake_transfer = {
            "transaction_hash": "fakeJettonTxHash123=",
            "transaction_now": 1797780000,
            "transaction_aborted": False,
            "source": SENDER_RAW,
            "destination": OWNER_RAW.upper(),
            "jetton_master": FAKE_JETTON_RAW,
            "amount": "2000000",
            "decoded_forward_payload": {"@type": "text_comment", "comment": "ST-99-XYZ123"},
        }
        res = ton.match_transfer_from_feed(
            asset="USDT",
            expected_units=2_000_000,
            expected_memo="ST-99-XYZ123",
            min_timestamp=1797779000,
            wallet_raw=OWNER_RAW,
            used_tx_hashes=set(),
            usdt_transfers=[fake_transfer],
            ton_transactions=[],
        )
        self.assertIsNone(res.match)

    def test_accepts_official_usdt_and_blocks_replay_and_underpay(self) -> None:
        valid_transfer = {
            "transaction_hash": "realUsdtTxHash456=",
            "transaction_now": 1797780000,
            "transaction_aborted": False,
            "source": SENDER_RAW,
            "destination": OWNER_RAW.upper(),
            "jetton_master": ton.USDT_JETTON_MASTER_RAW.upper(),
            "amount": "2000000",
            "decoded_forward_payload": None,
            "forward_payload": _make_single_cell_text_boc("st-99-xyz123"),  # case-insensitive + BOC fallback!
        }
        # 1. Underpaid when expecting 2.50 USDT (2_500_000)
        under = ton.match_transfer_from_feed(
            asset="USDT",
            expected_units=2_500_000,
            expected_memo="ST-99-XYZ123",
            min_timestamp=1797779000,
            wallet_raw=OWNER_RAW,
            used_tx_hashes=set(),
            usdt_transfers=[valid_transfer],
            ton_transactions=[],
        )
        self.assertIsNone(under.match)
        self.assertEqual(under.underpaid_units, 2_000_000)

        # 2. Exact match when expecting 2.00 USDT (2_000_000)
        ok = ton.match_transfer_from_feed(
            asset="USDT",
            expected_units=2_000_000,
            expected_memo="ST-99-XYZ123",
            min_timestamp=1797779000,
            wallet_raw=OWNER_RAW,
            used_tx_hashes=set(),
            usdt_transfers=[valid_transfer],
            ton_transactions=[],
        )
        self.assertIsNotNone(ok.match)
        assert ok.match is not None
        self.assertEqual(ok.match.tx_hash, "ton-usdt:realUsdtTxHash456=")
        self.assertEqual(ok.match.amount_formatted, "2.00")

        # 3. Replay rejected when tx_hash is already used
        replay = ton.match_transfer_from_feed(
            asset="USDT",
            expected_units=2_000_000,
            expected_memo="ST-99-XYZ123",
            min_timestamp=1797779000,
            wallet_raw=OWNER_RAW,
            used_tx_hashes={"ton-usdt:realUsdtTxHash456="},
            usdt_transfers=[valid_transfer],
            ton_transactions=[],
        )
        self.assertIsNone(replay.match)

    def test_native_ton_verification_and_aborted_bounced_rejection(self) -> None:
        aborted_tx = {
            "hash": "abortedTonHash=",
            "now": 1797780000,
            "account": OWNER_RAW.upper(),
            "description": {"aborted": True},
            "in_msg": {
                "source": SENDER_RAW,
                "destination": OWNER_RAW.upper(),
                "value": "3000000000",
                "bounced": False,
                "message_content": {"decoded": {"@type": "text_comment", "comment": "ST-77-TON777"}},
            },
        }
        bounced_tx = {
            "hash": "bouncedTonHash=",
            "now": 1797780000,
            "account": OWNER_RAW.upper(),
            "description": {"aborted": False},
            "in_msg": {
                "source": SENDER_RAW,
                "destination": OWNER_RAW.upper(),
                "value": "3000000000",
                "bounced": True,
                "message_content": {"decoded": {"@type": "text_comment", "comment": "ST-77-TON777"}},
            },
        }
        good_tx = {
            "hash": "goodTonHash=",
            "now": 1797780000,
            "account": OWNER_RAW.upper(),
            "description": {"aborted": False},
            "in_msg": {
                "source": SENDER_RAW,
                "destination": OWNER_RAW.upper(),
                "value": "2636900000",
                "bounced": False,
                "message_content": {"decoded": {"@type": "text_comment", "comment": "ST-77-TON777"}},
            },
        }

        res = ton.match_transfer_from_feed(
            asset="TON",
            expected_units=2_636_900_000,
            expected_memo="ST-77-TON777",
            min_timestamp=1797779000,
            wallet_raw=OWNER_RAW,
            used_tx_hashes=set(),
            usdt_transfers=[],
            ton_transactions=[aborted_tx, bounced_tx, good_tx],
        )
        self.assertIsNotNone(res.match)
        assert res.match is not None
        self.assertEqual(res.match.tx_hash, "ton-native:goodTonHash=")
        self.assertEqual(res.match.amount_formatted, "2.6369")

    async def test_quote_amount_exact_display_and_units(self) -> None:
        fake_rates = {
            "ton_usd": Decimal("0.7585"),
            "ton_thb": Decimal("25.9614"),
            "usdt_usd": Decimal("1.0"),
            "usdt_thb": Decimal("34.2048"),
        }
        with patch.object(ton, "fetch_rates", AsyncMock(return_value=fake_rates)):
            q_usdt_usd = await ton.quote_amount(asset="USDT", amount_thb=50.0, charge_currency="usd", charge_amount=2.0)
            self.assertEqual(q_usdt_usd.amount_formatted, "2.00")
            self.assertEqual(q_usdt_usd.amount_units, 2_000_000)

            q_usdt_thb = await ton.quote_amount(asset="USDT", amount_thb=50.0, charge_currency="thb", charge_amount=50.0)
            self.assertEqual(Decimal(q_usdt_thb.amount_formatted) * Decimal(1_000_000), Decimal(q_usdt_thb.amount_units))

            q_ton_usd = await ton.quote_amount(asset="TON", amount_thb=50.0, charge_currency="usd", charge_amount=2.0)
            self.assertEqual(Decimal(q_ton_usd.amount_formatted) * Decimal(1_000_000_000), Decimal(q_ton_usd.amount_units))
            self.assertEqual(q_ton_usd.amount_formatted, "2.6368")


if __name__ == "__main__":
    unittest.main()
