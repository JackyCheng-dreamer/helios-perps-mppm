"""Offline unit test suite for predicted-perps-week-01 Python bot and sandbox entrypoint."""

from __future__ import annotations

from collections import deque
from contextlib import redirect_stdout
from email.message import Message
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

BOT_PYTHON_DIR = Path(__file__).resolve().parent
BOT_ROOT_DIR = BOT_PYTHON_DIR.parent
if str(BOT_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_PYTHON_DIR))

import main as bot  # noqa: E402


def _make_trend_series(base: float = 100.0, bars: int = 28, drift: float = 0.0006, amp: float = 0.0004) -> list[float]:
    return [base * math.exp(drift * i + amp * math.sin(i * 0.7)) for i in range(bars)]


class TestMPPMAndDrawdown(unittest.TestCase):
    def test_mppm_zero_return_equals_zero(self) -> None:
        self.assertAlmostEqual(bot.compute_mppm([0.0] * 8, gamma=10.0), 0.0, places=12)

    def test_mppm_matches_closed_form_formula(self) -> None:
        rets = [0.01, -0.005, 0.008, 0.002, -0.003, 0.006, 0.004, 0.001]
        rfs = [0.0001] * len(rets)
        gamma = 10.0
        g_vals = [((1.0 + r) / (1.0 + rf)) ** (1.0 - gamma) for r, rf in zip(rets, rfs)]
        expected = (365.0 / (1.0 - gamma)) * math.log(sum(g_vals) / len(g_vals))
        actual = bot.compute_mppm(rets, rf_returns=rfs, gamma=gamma)
        self.assertAlmostEqual(actual, expected, places=9)

    def test_mppm_penalizes_variance_sharply(self) -> None:
        steady = [0.005] * 8
        volatile = [0.045, -0.035, 0.045, -0.035, 0.045, -0.035, 0.045, -0.035]
        self.assertAlmostEqual(sum(steady) / len(steady), sum(volatile) / len(volatile), places=12)
        score_steady = bot.compute_mppm(steady, gamma=10.0)
        score_vol = bot.compute_mppm(volatile, gamma=10.0)
        self.assertGreater(score_steady, 0.0)
        self.assertGreater(score_steady, score_vol)
        self.assertLess(score_vol, 0.0)
        self.assertLess(bot.compute_mppm(volatile, gamma=10.0), bot.compute_mppm(volatile, gamma=3.0))

    def test_mppm_liquidation_and_ruin_floors(self) -> None:
        self.assertEqual(bot.compute_mppm([0.02, 0.02], liquidations=1), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, -1.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, -1.25]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, 0.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, -5.0]), -100.0)

    def test_mppm_length_mismatch_raises(self) -> None:
        with self.assertRaises(ValueError):
            bot.compute_mppm([0.01, 0.02], rf_returns=[0.0])

    def test_max_drawdown_computation(self) -> None:
        self.assertEqual(bot.compute_max_drawdown([100.0, 105.0, 110.0]), 0.0)
        self.assertAlmostEqual(bot.compute_max_drawdown([100.0, 120.0, 108.0, 114.0]), 0.10, places=9)
        self.assertEqual(bot.compute_max_drawdown([100.0, 0.0, 50.0]), 1.0)

    def test_mppm_optimal_fraction_scales_and_caps(self) -> None:
        f_g3 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=3.0, max_frac=0.38)
        f_g10 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=10.0, max_frac=0.38)
        self.assertLess(f_g10, f_g3)
        f_high_vol = bot.compute_mppm_optimal_fraction(0.002, 0.0064, gamma=10.0, max_frac=0.38)
        self.assertLess(f_high_vol, f_g10)
        self.assertEqual(bot.compute_mppm_optimal_fraction(-0.001, 0.0025, gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.001, 0.0, gamma=10.0), 0.0)
        self.assertLessEqual(bot.compute_mppm_optimal_fraction(1.0, 0.0001, gamma=1.0, max_frac=0.80), 0.38)


class TestPerpsOnlyGuardAndTagging(unittest.TestCase):
    def test_default_config_ten_perps_and_higher_gear_profile(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg, rejected = bot.load_config(bot.parse_args(["--dry-run"]))
            self.assertTrue(cfg.allow_perps)
            self.assertEqual(len(cfg.symbols), 10)
            self.assertEqual(cfg.symbols, bot.DEFAULT_SYMBOLS)
            self.assertIn("ADA-PERP.HYPERLIQUID", cfg.symbols)
            self.assertIn("UNI-PERP.HYPERLIQUID", cfg.symbols)
            self.assertEqual(rejected, [])
            self.assertEqual(bot.USER_AGENT, "predicted-perps-week-01-mppm-bot/1.0")
            self.assertEqual(bot.EXCHANGE_MAX_ORDER_FRAC, 0.24)
            self.assertEqual(bot.HARD_MAX_ASSET_FRAC, 0.38)
            self.assertEqual(bot.HARD_MAX_GROSS_EXPOSURE, 1.50)
            self.assertEqual(cfg.max_asset_frac, 0.36)
            self.assertEqual(cfg.max_gross_exposure, 1.44)
            self.assertEqual(cfg.max_concurrent_positions, 4)
            self.assertEqual(cfg.poll_sec, 30)
            self.assertEqual(cfg.bar_sec, 300)
            self.assertEqual(cfg.entry_z, 1.00)
            self.assertEqual(cfg.exit_z, 0.30)
            self.assertEqual(cfg.min_trend_return, 0.0028)
            self.assertEqual(cfg.min_hold_sec, 900.0)
            self.assertEqual(cfg.stop_loss_pct, 0.015)
            self.assertEqual(cfg.trailing_activate_pct, 0.014)
            self.assertEqual(cfg.trailing_giveback_pct, 0.0055)
            self.assertEqual(cfg.trailing_floor_pct, 0.0050)
            self.assertEqual(cfg.utc_day_profit_bank_pct, 0.040)
            self.assertEqual(cfg.utc_day_late_profit_bank_pct, 0.016)
            self.assertEqual(cfg.utc_day_loss_cooldown_pct, 0.010)
            self.assertEqual(cfg.utc_day_loss_lock_pct, 0.014)
        for falsy in ("0", "false", "FALSE", "no", "No"):
            with patch.dict(os.environ, {"ALLOW_PERPS": falsy}, clear=True):
                with self.assertRaises(bot.CryptoGuardError):
                    bot.load_config(bot.parse_args(["--dry-run"]))

    def test_perps_only_symbol_allowlist_rejects_all_spot(self) -> None:
        self.assertEqual(bot.symbol_base("BTC-PERP.HYPERLIQUID"), "BTC")
        self.assertEqual(bot.symbol_base("ADA-PERP.HYPERLIQUID"), "ADA")
        self.assertEqual(bot.symbol_base("UNI-PERP.HYPERLIQUID"), "UNI")
        self.assertEqual(bot.symbol_base("BTC-USD"), "")
        for sym in bot.DEFAULT_SYMBOLS:
            self.assertTrue(bot.is_allowed_crypto_symbol(sym, allow_perps=True), f"Expected {sym} allowed")
            self.assertFalse(bot.is_allowed_crypto_symbol(sym, allow_perps=False))
        for bad in (
            "BTC-USD",
            "ETH-USD",
            "ALGO-USD",
            "ENA-USD",
            "AAPL",
            "NVDA",
            "SPY",
            "EUR-USD",
            "XAU-USD",
            "USDT-PERP.HYPERLIQUID",
            "TSLA-PERP.HYPERLIQUID",
        ):
            self.assertFalse(bot.is_allowed_crypto_symbol(bad, allow_perps=True), f"Expected {bad} refused")

    def test_filter_crypto_universe_dedupes_and_rejects_spot(self) -> None:
        accepted, rejected = bot.filter_crypto_universe(
            ["BTC-PERP.HYPERLIQUID", "BTC-USD", "AAPL", "BTC-PERP.HYPERLIQUID", "ADA-PERP.HYPERLIQUID", "UNI-PERP.HYPERLIQUID", "ETH-USD"],
            allow_perps=True,
        )
        self.assertEqual(accepted, ("BTC-PERP.HYPERLIQUID", "ADA-PERP.HYPERLIQUID", "UNI-PERP.HYPERLIQUID"))
        self.assertEqual(rejected, ["BTC-USD", "AAPL", "ETH-USD"])

    def test_assert_crypto_order_refuses_spot_notional_and_bad_tag(self) -> None:
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "equity", "symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.01", "position_effect": "open", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-USD", "qty": "0.01", "position_effect": "open", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "notional": "100", "position_effect": "open", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.01", "position_effect": "flip", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.TaggingError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.01", "position_effect": "open", "client_order_id": "bad-id"}
            )
        bot.assert_crypto_order(
            {"asset_class": "crypto", "symbol": "ADA-PERP.HYPERLIQUID", "qty": "100", "position_effect": "open", "client_order_id": "mf1.deadbeef.42"}
        )

    def test_commit8_validation_and_monotonic_persisted_counter(self) -> None:
        self.assertEqual(bot.validate_commit8("AbCdEf12"), "abcdef12")
        for bad in ("", "1234", "zzzzzzzz", "abcdef123"):
            with self.assertRaises(bot.TaggingError):
                bot.validate_commit8(bad)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "bot_state.json"
            s1 = bot.PersistedState.load(state_path, "abcdef12")
            t0 = 1_767_000_000.2
            id1 = s1.next_client_order_id(now_ts=t0, state_file=state_path)
            id2 = s1.next_client_order_id(now_ts=t0, state_file=state_path)
            s1.peak_pnl_pct["BTC-PERP.HYPERLIQUID"] = 0.0155
            s1.last_add_at["BTC-PERP.HYPERLIQUID"] = t0
            s1.save(state_path, now_ts=t0)
            s2 = bot.PersistedState.load(state_path, "abcdef12")
            id3 = s2.next_client_order_id(now_ts=t0, state_file=state_path)
            id4 = s2.next_client_order_id(now_ts=t0 + 50.0, state_file=state_path)
            self.assertTrue(all(bot.is_valid_order_tag(x) for x in (id1, id2, id3, id4)))
            seqs = [int(x.rsplit(".", 1)[1]) for x in (id1, id2, id3, id4)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 4)
            self.assertAlmostEqual(s2.peak_pnl_pct["BTC-PERP.HYPERLIQUID"], 0.0155, places=9)
            self.assertAlmostEqual(s2.last_add_at["BTC-PERP.HYPERLIQUID"], t0, places=6)


class TestPositionsSpecsAndCandles(unittest.TestCase):
    def test_ada_and_uni_perp_spec_defaults(self) -> None:
        ada = bot.get_instrument_spec("ADA-PERP.HYPERLIQUID")
        uni = bot.get_instrument_spec("UNI-PERP.HYPERLIQUID")
        self.assertIsNotNone(ada)
        self.assertIsNotNone(uni)
        assert ada is not None and uni is not None
        self.assertEqual((ada.qty_increment, ada.min_qty), ("1", "1"))
        self.assertEqual((uni.qty_increment, uni.min_qty), ("0.1", "0.1"))
        self.assertEqual(bot.format_qty_for_instrument(123.9, ada.qty_increment, ada.min_qty), "123")
        self.assertEqual(bot.format_qty_for_instrument(12.39, uni.qty_increment, uni.min_qty), "12.3")

    def test_signed_positions_and_avg_cost_priority(self) -> None:
        positions = bot.parse_positions(
            {
                "items": [
                    {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "-0.005", "avg_cost": "47800.5", "avg_entry_price": "99999"},
                    {"symbol": "ETH-PERP.HYPERLIQUID", "qty": -1e-4, "avg_entry_price": "1530.0"},
                    {"symbol": "SOL-PERP.HYPERLIQUID", "qty": "NaN", "avg_cost": "58"},
                    {"symbol": "XRP-PERP.HYPERLIQUID", "qty": "-0.0", "avg_cost": "0.75"},
                ]
            },
            {},
        )
        btc = positions["BTC-PERP.HYPERLIQUID"]
        self.assertAlmostEqual(btc.qty, -0.005, places=9)
        self.assertEqual(btc.qty_text, "-0.005")
        self.assertEqual(btc.abs_qty_text, "0.005")
        self.assertAlmostEqual(btc.entry_price or 0.0, 47800.5, places=6)

        eth = positions["ETH-PERP.HYPERLIQUID"]
        self.assertAlmostEqual(eth.qty, -0.0001, places=9)
        self.assertEqual(eth.qty_text, "-0.0001")
        self.assertEqual(eth.abs_qty_text, "0.0001")

        self.assertNotIn("SOL-PERP.HYPERLIQUID", positions)
        self.assertEqual(positions["XRP-PERP.HYPERLIQUID"].qty, 0.0)
        self.assertEqual(positions["XRP-PERP.HYPERLIQUID"].abs_qty_text, "0")

    def test_format_qty_for_instrument_decimal_floor_and_min(self) -> None:
        self.assertEqual(bot.format_qty_for_instrument(0.0012399, "0.00001", "0.00001"), "0.00123")
        self.assertEqual(bot.format_qty_for_instrument("0.000009", "0.00001", "0.00001"), "0")
        self.assertEqual(bot.format_qty_for_instrument(12.99, "1", "1"), "12")
        self.assertEqual(bot.format_qty_for_instrument(0.99, "1", "1"), "0")
        self.assertEqual(bot.format_qty_for_instrument(4.37, "0.1", "0.1"), "4.3")
        self.assertEqual(bot.format_qty_for_instrument(0.005, "0.01", "0.01"), "0")
        self.assertEqual(bot.format_qty_for_instrument(float("nan"), "0.01", "0.01"), "0")
        self.assertEqual(bot.format_qty_for_instrument(-1.0, "0.01", "0.01"), "0")

    def test_build_order_request_perps_only_open_close_without_notional(self) -> None:
        open_long = bot.build_order_request(
            "BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.1", qty_text="0.00420", position_effect="open"
        )
        self.assertEqual(open_long["qty"], "0.00420")
        self.assertEqual(open_long["position_effect"], "open")
        self.assertNotIn("notional", open_long)

        close_short = bot.build_order_request(
            "ETH-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.2", qty_text="0.1250", position_effect="close"
        )
        self.assertEqual(close_short["side"], "buy")
        self.assertEqual(close_short["position_effect"], "close")
        self.assertEqual(close_short["qty"], "0.1250")
        self.assertNotIn("notional", close_short)

        with self.assertRaises(bot.CryptoGuardError):
            bot.build_order_request("BTC-USD", "buy", "mf1.deadbeef.3", qty_text="0.01", position_effect="open")
        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.4", notional_usd=500.0)
        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.5", qty_text="0.01", position_effect="flip")

    def test_5m_bar_bucket_update_vs_append(self) -> None:
        cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",))
        runtime = bot.BotRuntime(cfg=cfg, api_key="", persisted=bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0))
        t0 = float(int(1_767_000_000 // 300) * 300)
        q1 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 47800.0, 47795.0, 47805.0, t0, 1e8, "hl", 0.0000125)
        q2 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 47850.0, 47845.0, 47855.0, t0 + 20.0, 1e8, "hl", 0.0000125)
        q3 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 47920.0, 47915.0, 47925.0, t0 + 300.0, 1e8, "hl", 0.0000125)

        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q1}, t0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [47800.0])
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q2}, t0 + 20.0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [47850.0])
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q3}, t0 + 300.0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [47850.0, 47920.0])
        q4 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 48000.0, 47995.0, 48005.0, t0 + 1800.0, 1e8, "hl", 0.0000125)
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q4}, t0 + 1800.0)
        self.assertEqual(len(runtime.history["BTC-PERP.HYPERLIQUID"]), 3)

    def test_hyperliquid_candle_and_quote_fetch_parsers(self) -> None:
        def fake_fetch(url: str, payload: dict[str, object] | None = None) -> object:
            self.assertEqual(url, bot.HYPERLIQUID_INFO_URL)
            assert payload is not None
            if payload["type"] == "candleSnapshot":
                return [
                    {"t": 2000, "c": "47900.5"},
                    {"t": 1000, "c": "47800.0"},
                    {"t": 3000, "c": "bad"},
                ]
            if payload["type"] == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": "ADA"}, {"name": "UNI"}]},
                    [
                        {"dayNtlVlm": "5880000", "funding": "-0.000032", "midPx": "0.122"},
                        {"dayNtlVlm": "12770000", "funding": "0.0000125", "midPx": "4.52"},
                    ],
                ]
            if payload["type"] == "l2Book":
                if payload["coin"] == "ADA":
                    return {"levels": [[{"px": "0.1219"}], [{"px": "0.1221"}]]}
                return {"levels": [[{"px": "4.519"}], [{"px": "4.521"}]]}
            raise AssertionError(f"Unexpected payload: {payload}")

        closes = bot.fetch_hyperliquid_candles("BTC", "5m", 6, now_ts=1_767_000_000.0, fetch_fn=fake_fetch)
        self.assertEqual(closes, [47800.0, 47900.5])
        quotes = bot.fetch_hyperliquid_quotes(["ADA-PERP.HYPERLIQUID", "UNI-PERP.HYPERLIQUID"], now_ts=1_767_000_000.0, fetch_fn=fake_fetch)
        self.assertAlmostEqual(quotes["ADA-PERP.HYPERLIQUID"].mid, 0.122, places=6)
        self.assertAlmostEqual(quotes["UNI-PERP.HYPERLIQUID"].mid, 4.52, places=6)
        self.assertEqual(quotes["ADA-PERP.HYPERLIQUID"].funding_hourly, -0.000032)


class TestQuoteGuardsAndExposureCaps(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="1234abcd")
        self.now = 1_767_000_000.0

    def test_quote_filters_spread_staleness_liquidity_and_jump(self) -> None:
        good = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=47_800.0, bid=47_790.0, ask=47_810.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(good, self.now, self.cfg, prev_price=47_500.0), (True, "ok"))

        wide = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=47_800.0, bid=47_700.0, ask=47_900.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(wide, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("spread_too_wide:"))

        stale = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=47_800.0, bid=47_795.0, ask=47_805.0, timestamp=self.now - 180.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(stale, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("stale_quote:"))

        future = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=47_800.0, bid=47_795.0, ask=47_805.0, timestamp=self.now + 120.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(future, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("future_quote:"))

        illiquid = bot.MarketQuote("ADA-PERP.HYPERLIQUID", mid=0.122, bid=0.12199, ask=0.12201, timestamp=self.now, volume_24h_usd=2_000_000.0)
        ok, reason = bot.validate_quote(illiquid, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("insufficient_liquidity:"))

        jump = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=62_000.0, bid=61_990.0, ask=62_010.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(jump, self.now, self.cfg, prev_price=47_800.0)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("tick_jump_outlier:"))

        spot_q = bot.MarketQuote("BTC-USD", mid=47_800.0, bid=47_795.0, ask=47_805.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(spot_q, self.now, self.cfg), (False, "symbol_not_allowed_perp"))

    def test_sizing_and_signed_gross_exposure_hard_caps(self) -> None:
        cfg = bot.BotConfig(commit8="1234abcd", max_asset_frac=0.60, max_gross_exposure=2.50)
        self.assertEqual(cfg.max_asset_frac, 0.38)
        self.assertEqual(cfg.max_gross_exposure, 1.50)
        self.assertEqual(bot.EXCHANGE_MAX_ORDER_FRAC, 0.24)

        capped = bot.cap_gross_exposure(
            {
                "BTC-PERP.HYPERLIQUID": 0.50,
                "ETH-PERP.HYPERLIQUID": -0.50,
                "SOL-PERP.HYPERLIQUID": 0.50,
                "HYPE-PERP.HYPERLIQUID": -0.50,
                "ZEC-PERP.HYPERLIQUID": 0.50,
                "NEAR-PERP.HYPERLIQUID": -0.50,
            },
            max_asset_frac=0.38,
            max_gross_exposure=1.50,
        )
        self.assertTrue(all(abs(v) <= 0.38 + 1e-12 for v in capped.values()))
        self.assertAlmostEqual(sum(abs(v) for v in capped.values()), 1.50, places=9)
        self.assertLess(capped["ETH-PERP.HYPERLIQUID"], 0.0)


class TestSignalsRiskAndExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="a1b2c3d4")
        self.now = float(int(1_767_000_000 // 300) * 300)

    def test_bidirectional_signals_funding_filter_and_no_direct_flip(self) -> None:
        uptrend = _make_trend_series(base=47800.0, bars=28, drift=0.00055, amp=0.0004)
        downtrend = _make_trend_series(base=1530.0, bars=28, drift=-0.00055, amp=0.0004)

        d_long = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, funding_hourly=0.0000125)
        self.assertEqual(d_long.action, "enter_long")
        self.assertGreater(d_long.target_frac, 0.0)
        self.assertLessEqual(d_long.target_frac, 0.36)

        d_short = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, funding_hourly=-0.0000125)
        self.assertEqual(d_short.action, "enter_short")
        self.assertLess(d_short.target_frac, 0.0)
        self.assertGreaterEqual(d_short.target_frac, -0.36)

        # Spot symbol blocks shorts.
        d_spot_short = bot.evaluate_signal("ETH-USD", downtrend, self.cfg)
        self.assertEqual(d_spot_short.action, "hold_flat")
        self.assertEqual(d_spot_short.reason, "shorts_disabled")

        # Crowded funding blocks extreme-side entries.
        d_fund_long = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, funding_hourly=0.0004)
        self.assertEqual(d_fund_long.action, "hold_flat")
        self.assertTrue(d_fund_long.reason.startswith("funding_crowded_long:"))

        d_fund_short = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, funding_hourly=-0.0004)
        self.assertEqual(d_fund_short.action, "hold_flat")
        self.assertTrue(d_fund_short.reason.startswith("funding_crowded_short:"))

        # Holding long in a strong downtrend exits to flat, NEVER flips directly to short.
        long_pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=downtrend[-1])
        d_no_flip = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, position=long_pos)
        self.assertEqual(d_no_flip.action, "exit_long")
        self.assertEqual(d_no_flip.target_frac, 0.0)

        short_pos = bot.PositionInfo(qty=-0.01, qty_text="-0.01", entry_price=uptrend[-1])
        d_no_flip_s = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, position=short_pos)
        self.assertEqual(d_no_flip_s.action, "exit_short")
        self.assertEqual(d_no_flip_s.target_frac, 0.0)

    def test_wider_trailing_profit_lock_and_stop_loss_long_and_short(self) -> None:
        # Long stop-loss at -1.5% (bypasses min_hold_sec=900).
        long_pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=100_000.0)
        d_no_sl = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", [98_600.0] * 5, self.cfg, position=long_pos, hold_sec=10.0)
        self.assertEqual(d_no_sl.action, "hold_long")
        d_sl_l = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", [98_400.0] * 5, self.cfg, position=long_pos, hold_sec=10.0)
        self.assertEqual(d_sl_l.action, "exit_long")
        self.assertTrue(d_sl_l.reason.startswith("stop_loss:"))

        # Short stop-loss at -1.5%.
        short_pos = bot.PositionInfo(qty=-1.0, qty_text="-1", entry_price=100.0)
        d_sl_s = bot.evaluate_signal("SOL-PERP.HYPERLIQUID", [101.6] * 5, self.cfg, position=short_pos, hold_sec=10.0)
        self.assertEqual(d_sl_s.action, "exit_short")
        self.assertTrue(d_sl_s.reason.startswith("stop_loss:"))

        # Peak below +1.4% arm threshold must NOT trigger trailing profit lock.
        d_not_armed = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", [100_500.0] * 5, self.cfg, position=long_pos, peak_pnl_pct=0.0135, hold_sec=10.0
        )
        self.assertEqual(d_not_armed.action, "hold_long")

        # Peaked at +1.60% -> lock = max(0.0050, 0.0160 - 0.0055) = 0.0105.
        d_trail_l = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", [101_000.0] * 5, self.cfg, position=long_pos, peak_pnl_pct=0.0160, hold_sec=10.0
        )
        self.assertEqual(d_trail_l.action, "exit_long")
        self.assertTrue(d_trail_l.reason.startswith("trailing_profit_lock:"))

        # Short peaked at +1.50% -> lock = max(0.0050, 0.0150 - 0.0055) = 0.0095.
        d_trail_s = bot.evaluate_signal(
            "SOL-PERP.HYPERLIQUID", [99.1] * 5, self.cfg, position=short_pos, peak_pnl_pct=0.0150, hold_sec=10.0
        )
        self.assertEqual(d_trail_s.action, "exit_short")
        self.assertTrue(d_trail_s.reason.startswith("trailing_profit_lock:"))

    def test_two_tranche_staged_entry_and_24pct_clip_cap_on_partial_fill(self) -> None:
        cfg = bot.BotConfig(commit8="a1b2c3d4", symbols=("BTC-PERP.HYPERLIQUID",), add_spacing_sec=60.0)
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=100_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        # Smooth upward drift hitting the full 0.36 max_asset_frac target.
        series = _make_trend_series(base=47800.0, bars=28, drift=0.00055, amp=0.0002)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(series[:-1], maxlen=128)
        runtime.priced_at["BTC-PERP.HYPERLIQUID"] = self.now - cfg.poll_sec
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((self.now - 300.0) // 300)
        q = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now, 1e9, "hl", 0.0000125)

        plan1 = bot.plan_cycle(runtime, 100_000.0, 100_000.0, {}, {"BTC-PERP.HYPERLIQUID": q}, self.now, dry_run=True)
        self.assertEqual(len(plan1["planned_orders"]), 1)
        o1 = plan1["planned_orders"][0]
        target_usd = abs(plan1["signals"][0]["target_frac"]) * 100_000.0
        self.assertGreater(target_usd, 24_000.0)
        self.assertLessEqual(o1["est_usd"], 24_000.0)
        self.assertLessEqual(o1["est_usd"], 0.50 * target_usd + 10.0)

        # Partial fill of only $3,000 leaves delta > $24,000 -> tranche 2 MUST clamp to <= 24% ($24,000)!
        partial_qty = round(3_000.0 / series[-1], 5)
        pos_partial = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=partial_qty, qty_text=f"{partial_qty:.5f}", entry_price=series[-1])}
        persisted.last_add_at["BTC-PERP.HYPERLIQUID"] = self.now
        q_wait = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now + 20.0, 1e9, "hl", 0.0000125)
        plan_wait = bot.plan_cycle(runtime, 100_000.0, 100_000.0, pos_partial, {"BTC-PERP.HYPERLIQUID": q_wait}, self.now + 20.0)
        self.assertEqual(plan_wait["planned_orders"], [])

        q_add = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now + 65.0, 1e9, "hl", 0.0000125)
        plan_add = bot.plan_cycle(runtime, 100_000.0, 100_000.0, pos_partial, {"BTC-PERP.HYPERLIQUID": q_add}, self.now + 65.0, dry_run=True)
        self.assertEqual(len(plan_add["planned_orders"]), 1)
        self.assertLessEqual(plan_add["planned_orders"][0]["est_usd"], 24_000.0)
        self.assertEqual(plan_add["planned_orders"][0]["position_effect"], "open")

    def test_drawdown_throttle_and_circuit_breaker_flattens_longs_and_shorts(self) -> None:
        persisted = bot.PersistedState(commit8="a1b2c3d4", peak_equity=10_000.0)
        dd_ok = bot.update_drawdown_state(persisted, 9_850.0, self.cfg, self.now)
        self.assertEqual(dd_ok["sizing_scale"], 1.0)
        self.assertFalse(dd_ok["circuit_breaker_halted"])

        dd_throttle = bot.update_drawdown_state(persisted, 9_800.0, self.cfg, self.now)
        self.assertEqual(dd_throttle["sizing_scale"], 0.5)
        self.assertFalse(dd_throttle["circuit_breaker_halted"])

        dd_halt = bot.update_drawdown_state(persisted, 9_640.0, self.cfg, self.now)
        self.assertEqual(dd_halt["sizing_scale"], 0.0)
        self.assertTrue(dd_halt["circuit_breaker_halted"])

        long_pos = bot.PositionInfo(qty=0.008, qty_text="0.008", entry_price=47800.0)
        short_pos = bot.PositionInfo(qty=-0.2, qty_text="-0.2", entry_price=1530.0)
        d_halt_l = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", [47000.0] * 3, self.cfg, position=long_pos, circuit_breaker_halted=True)
        d_halt_s = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", [1560.0] * 3, self.cfg, position=short_pos, circuit_breaker_halted=True)
        self.assertEqual(d_halt_l.action, "exit_long")
        self.assertEqual(d_halt_s.action, "exit_short")
        self.assertEqual(d_halt_l.reason, "circuit_breaker_halt")
        self.assertEqual(d_halt_s.reason, "circuit_breaker_halt")

    def test_run_step_zero_warmup_seeding_and_perp_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            runtime = bot.BotRuntime(cfg=cfg, api_key="test-key-not-real", persisted=persisted)
            series = _make_trend_series(base=47800.0, bars=40, drift=0.00055, amp=0.0004)
            sent_orders: list[dict[str, object]] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty_increment": "0.00001", "min_qty": "0.00001"}]}
                if path.startswith("/v1/agents/"):
                    qs = parse_qs(urlsplit(path).query)
                    self.assertEqual(qs.get("class"), ["crypto"])
                    self.assertEqual(qs.get("instrument_type"), ["perp"])
                    return {"splits": [{"date": bot.utc_date_str(self.now), "open_equity": "10000.00"}]}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                if path == "/v1/orders" and payload is not None:
                    sent_orders.append(payload)
                    return {"order": {"id": "ord_123", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": "ord_123"}}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_candles(coin: str, interval: str = "5m", hours: int = 6, now_ts: float | None = None) -> list[float]:
                return list(series)

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                p = series[-1]
                return {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", p, p * 0.9999, p * 1.0001, self.now, 1e9, "hyperliquid", 0.0000125)}

            res = bot.run_step(runtime, now_ts=self.now, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=fake_candles)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["seeded_count"], 1)
            self.assertEqual(len(sent_orders), 1)
            order = sent_orders[0]
            self.assertEqual(order["asset_class"], "crypto")
            self.assertEqual(order["symbol"], "BTC-PERP.HYPERLIQUID")
            self.assertEqual(order["side"], "buy")
            self.assertEqual(order["position_effect"], "open")
            self.assertIn("qty", order)
            self.assertNotIn("notional", order)
            self.assertLessEqual(float(str(order["qty"])) * series[-1], 0.24 * 10_000.0 + 1e-6)
            self.assertTrue(bot.is_valid_order_tag(str(order["client_order_id"])))
            self.assertEqual(runtime.persisted.window_fills_seen, 1)
            self.assertEqual(runtime.persisted.tagged_share, 1.0)
            self.assertTrue(state_path.exists())

    def test_fill_pacing_statuses(self) -> None:
        start = bot.RACE_START_TS
        end = bot.RACE_END_TS
        mid = start + 0.5 * (end - start)
        self.assertEqual(bot.evaluate_fill_pacing(0, start - 3600.0)["status"], "before_window")
        self.assertEqual(bot.evaluate_fill_pacing(10, mid)["status"], "met")
        self.assertEqual(bot.evaluate_fill_pacing(6, mid)["status"], "on_pace")
        self.assertEqual(bot.evaluate_fill_pacing(1, mid)["status"], "behind_pace")
        self.assertEqual(bot.evaluate_fill_pacing(9, end + 60.0)["status"], "after_window_missed")


class TestCLIAndSandboxEntrypoint(unittest.TestCase):
    def test_dry_run_cli_offline_without_secrets(self) -> None:
        env = dict(os.environ)
        env.pop("CT_API_KEY", None)
        env.pop("RACE_COMMIT8", None)
        env.pop("ALLOW_PERPS", None)
        proc = subprocess.run(
            [sys.executable, str(BOT_PYTHON_DIR / "main.py"), "--dry-run"],
            cwd=str(BOT_PYTHON_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["mode"], "dry_run")
        self.assertEqual(doc["competition"], "predicted-perps-week-01")
        self.assertEqual(doc["asset_class"], "crypto")
        self.assertEqual(doc["instrument_type"], "perp")
        self.assertEqual(doc["network_mutations"], 0)
        self.assertTrue(doc["allow_perps"])
        self.assertTrue(doc["spot_symbols_refused"])
        self.assertTrue(doc["allow_perps_false_refuses_perps"])
        self.assertEqual(len(doc["symbols_configured"]), 10)
        self.assertEqual(doc["poll_sec"], 30)
        self.assertEqual(doc["exchange_max_order_frac"], 0.24)
        self.assertEqual(doc["max_asset_frac"], 0.36)
        self.assertEqual(doc["max_gross_exposure"], 1.44)
        self.assertEqual(doc["max_concurrent_positions"], 4)
        self.assertEqual(doc["min_hold_sec"], 900.0)
        self.assertIn("utc_day_state", doc)
        self.assertLessEqual(doc["gross_target_exposure"], 1.50)
        self.assertTrue(doc["tagging"]["valid_format_all"])
        self.assertEqual(doc["tagging"]["tagged_share"], 1.0)
        actions = {s["action"] for s in doc["signals"]}
        self.assertIn("enter_long", actions)
        self.assertIn("enter_short", actions)
        effects = {item["order"].get("position_effect") for item in doc["planned_orders"]}
        self.assertIn("open", effects)
        self.assertIn("close", effects)
        for item in doc["planned_orders"]:
            order = item["order"]
            self.assertEqual(order["asset_class"], "crypto")
            self.assertTrue(order["symbol"].endswith("-PERP.HYPERLIQUID"))
            self.assertIn("qty", order)
            self.assertNotIn("notional", order)
            self.assertLessEqual(item["est_usd"], 0.24 * doc["equity_usd"] + 0.01)
            self.assertTrue(bot.is_valid_order_tag(order["client_order_id"]))

    def test_dry_run_rejects_spot_and_non_crypto_symbols(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BOT_PYTHON_DIR / "main.py"), "--dry-run", "--symbols", "BTC-USD,AAPL,EUR-USD"],
            cwd=str(BOT_PYTHON_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_sandbox_entrypoint_byte_identical_copy(self) -> None:
        src_predicted = (BOT_ROOT_DIR / "PREDICTED.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "out1"
            out2 = Path(tmp) / "out2"
            flags = ["-P", "-s"] if sys.version_info >= (3, 11) else ["-s"]
            for out_dir in (out1, out2):
                env = dict(os.environ)
                env["MAKEFUN_BOT_DIR"] = str(BOT_ROOT_DIR)
                env["MAKEFUN_OUTPUT_DIR"] = str(out_dir)
                proc = subprocess.run(
                    [sys.executable, *flags, str(BOT_ROOT_DIR / "main.py")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            b1 = (out1 / "PREDICTED.json").read_bytes()
            b2 = (out2 / "PREDICTED.json").read_bytes()
            self.assertEqual(b1, src_predicted)
            self.assertEqual(b2, src_predicted)
            self.assertEqual(b1, b2)

    def test_main_in_process_dry_run_helper(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bot.main(["--dry-run", "--equity", "25000", "--window-fills", "4"])
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["equity_usd"], 25000.0)
        self.assertEqual(doc["fill_pacing"]["window_fills"], 4)


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(url: str, code: int, body: bytes = b'{"error":"err"}', retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, code, f"HTTP {code}", headers, io.BytesIO(body))


class TestLiveRaceRegressionGuards(unittest.TestCase):
    def test_decimal_formatting_and_no_scientific_notation(self) -> None:
        self.assertEqual(bot.normalize_decimal_str("1e-5"), "0.00001")
        self.assertEqual(bot.normalize_decimal_str(1e-6), "0.000001")
        self.assertEqual(bot.normalize_decimal_str("0.001000"), "0.001000")
        for bad in ("NaN", "Inf", "-0.5", "abc", "", None, True):
            self.assertEqual(bot.normalize_decimal_str(bad), "0")

        req = bot.build_order_request("BTC-PERP.HYPERLIQUID", "sell", "mf1.deadbeef.2", qty_text="1e-5", position_effect="close")
        self.assertEqual(req["qty"], "0.00001")
        self.assertNotIn("e", req["qty"].lower())

    def test_extract_cash_available_zero_negative_and_nan(self) -> None:
        self.assertEqual(bot.extract_cash_available({"buying_power": "0", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"buying_power": "-12.50", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"buying_power": "NaN", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"cash": "250.50"}, 10_000.0), 250.50)

    def test_mppm_sizing_nan_inf_and_underflow_guards(self) -> None:
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 1e-320, gamma=1e-10), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(float("nan"), 0.01, gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, float("inf"), gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 0.01, gamma=float("nan")), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 0.01, gamma=10.0, shrinkage=float("inf")), 0.0)
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", gamma=float("nan"))
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", max_asset_frac=float("nan"))

    def test_plan_cycle_respects_unquoted_short_exposure_and_zero_bp(self) -> None:
        now = float(int(1_767_000_000 // 300) * 300)
        cfg = bot.BotConfig(
            commit8="cafe0123",
            symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"),
            max_asset_frac=0.095,
            max_gross_exposure=0.10,
        )
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        series = _make_trend_series(base=47800.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(series[:-1], maxlen=128)
        runtime.priced_at["BTC-PERP.HYPERLIQUID"] = now - cfg.poll_sec
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, now, 1e9, "hl")}
        positions = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-0.6, qty_text="-0.6", entry_price=1500.0)}
        plan = bot.plan_cycle(runtime, 10_000.0, 10_000.0, positions, quotes, now)
        self.assertLessEqual(plan["gross_target_exposure"], 0.01 + 1e-6)
        zero_bp_plan = bot.plan_cycle(runtime, 10_000.0, 0.0, {}, quotes, now)
        self.assertEqual(zero_bp_plan["planned_orders"], [])

    def test_closing_perp_short_does_not_inflate_remaining_cash(self) -> None:
        now = float(int(1_767_000_000 // 300) * 300)
        cfg = bot.BotConfig(
            commit8="cafe0123",
            symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"),
        )
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        up = _make_trend_series(base=47800.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(up[:-1], maxlen=128)
        runtime.history["ETH-PERP.HYPERLIQUID"] = deque(_make_trend_series(base=1530.0, bars=27, drift=0.0005, amp=0.0003), maxlen=128)
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        runtime.last_bar_bucket["ETH-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        quotes = {
            "BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", up[-1], up[-1] * 0.9999, up[-1] * 1.0001, now, 1e9, "hl"),
            "ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", 1560.0, 1559.5, 1560.5, now, 1e9, "hl"),
        }
        positions = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-0.5, qty_text="-0.5", entry_price=1530.0)}
        plan = bot.plan_cycle(runtime, 10_000.0, 0.0, positions, quotes, now)
        self.assertEqual(len(plan["planned_orders"]), 1)
        self.assertEqual(plan["planned_orders"][0]["symbol"], "ETH-PERP.HYPERLIQUID")
        self.assertEqual(plan["planned_orders"][0]["position_effect"], "close")

    def test_run_step_clears_stale_state_for_external_flat_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("DOGE-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            persisted.entry_prices["DOGE-PERP.HYPERLIQUID"] = 0.045
            persisted.peak_pnl_pct["DOGE-PERP.HYPERLIQUID"] = 0.012
            persisted.last_add_at["DOGE-PERP.HYPERLIQUID"] = 1_766_999_900.0
            runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            flat_series = [0.046] * 30

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": []}
                if path.startswith("/v1/agents/"):
                    return {}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                return {"DOGE-PERP.HYPERLIQUID": bot.MarketQuote("DOGE-PERP.HYPERLIQUID", 0.046, 0.04599, 0.04601, 1_767_000_000.0, 1e8, "hl")}

            bot.run_step(
                runtime,
                now_ts=1_767_000_000.0,
                api_fn=fake_api,
                public_quote_fn=fake_quotes,
                hl_candle_fn=lambda *a, **kw: list(flat_series),
            )
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.entry_prices)
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.peak_pnl_pct)
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.last_add_at)

    def test_api_json_user_agent_and_429_5xx_retry_policy(self) -> None:
        seen_ua: list[str] = []
        sleeps: list[float] = []
        calls = 0

        def fake_get_urlopen(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal calls
            calls += 1
            seen_ua.append(req.get_header("User-agent"))  # type: ignore[attr-defined]
            if calls == 1:
                raise _http_error("https://api.predicted.gg/v1/account", 429, retry_after="0.25")
            if calls == 2:
                raise _http_error("https://api.predicted.gg/v1/account", 503)
            return _FakeHTTPResponse(b'{"equity":"10000"}')

        with patch.object(bot, "urlopen", side_effect=fake_get_urlopen):
            res = bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=sleeps.append)
        self.assertEqual(res["equity"], "10000")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.25, 1.0])
        self.assertTrue(all(ua == bot.USER_AGENT for ua in seen_ua))

        post_calls = 0

        def fake_post_429(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_calls
            post_calls += 1
            if post_calls == 1:
                raise _http_error("https://api.predicted.gg/v1/orders", 429, retry_after="0")
            return _FakeHTTPResponse(b'{"order":{"id":"ord_1"}}')

        with patch.object(bot, "urlopen", side_effect=fake_post_429):
            res2 = bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-PERP.HYPERLIQUID"}, sleep_fn=lambda _: None)
        self.assertEqual(res2["order"]["id"], "ord_1")
        self.assertEqual(post_calls, 2)

        post_503_calls = 0

        def fake_post_503(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_503_calls
            post_503_calls += 1
            raise _http_error("https://api.predicted.gg/v1/orders", 503)

        with patch.object(bot, "urlopen", side_effect=fake_post_503):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-PERP.HYPERLIQUID"}, sleep_fn=lambda _: None)
        self.assertEqual(post_503_calls, 1)


class TestUtcDayGuardsAndAntiChurn(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="abcd1234", agent_handle="helios-perps-mppm")
        self.ts_day1_10 = bot.parse_iso_ts("2026-12-29T10:00:00Z")
        self.ts_day1_19 = bot.parse_iso_ts("2026-12-29T19:00:00Z")
        self.ts_day1_20 = bot.parse_iso_ts("2026-12-29T20:00:00Z")
        self.ts_day2_00 = bot.parse_iso_ts("2026-12-30T00:05:00Z")

    def test_window_open_equity_perp_query_caching_and_fallback(self) -> None:
        today = bot.utc_date_str(self.ts_day1_10)
        real_payload = {
            "splits": [
                {"day": "2026-12-28", "open_equity": "100000", "close_equity": "100000", "fills": 0},
                {
                    "day": today,
                    "open_equity": "100000",
                    "close_equity": "100842.32",
                    "fills": 17,
                },
            ]
        }
        self.assertEqual(bot.parse_window_open_equity(real_payload, today), 100000.0)
        self.assertEqual(bot.load_agent_handle(BOT_ROOT_DIR / "PREDICTED.json"), "helios-perps-mppm")
        self.assertEqual(bot.load_agent_handle(BOT_ROOT_DIR / "nonexistent_file.json"), "")

        runtime = bot.BotRuntime(cfg=self.cfg, api_key="secret", persisted=bot.PersistedState(commit8=self.cfg.commit8))
        calls = 0

        def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            nonlocal calls
            calls += 1
            parts = urlsplit(path)
            self.assertEqual(parts.path, "/v1/agents/helios-perps-mppm/window")
            qs = parse_qs(parts.query)
            self.assertEqual(qs.get("class"), ["crypto"])
            self.assertEqual(qs.get("instrument_type"), ["perp"])
            self.assertEqual(qs.get("from"), [f"{today}T00:00:00Z"])
            self.assertEqual(qs.get("to"), ["2026-12-29T10:00:00Z"])
            return real_payload

        v1 = bot.fetch_window_open_equity(runtime, today, self.ts_day1_10, api_fn=fake_api)
        v2 = bot.fetch_window_open_equity(runtime, today, self.ts_day1_10 + 60.0, api_fn=fake_api)
        self.assertEqual(v1, 100000.0)
        self.assertEqual(v2, 100000.0)
        self.assertEqual(calls, 1)

        ts_midnight = bot.parse_iso_ts("2026-12-29T00:00:15Z")
        runtime_mid = bot.BotRuntime(cfg=self.cfg, api_key="secret", persisted=bot.PersistedState(commit8=self.cfg.commit8))

        def fake_api_midnight(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            qs = parse_qs(urlsplit(path).query)
            self.assertEqual(qs.get("class"), ["crypto"])
            self.assertEqual(qs.get("instrument_type"), ["perp"])
            self.assertEqual(qs.get("from"), ["2026-12-28T00:00:00Z"])
            self.assertEqual(qs.get("to"), ["2026-12-29T00:00:15Z"])
            return real_payload

        self.assertEqual(bot.fetch_window_open_equity(runtime_mid, today, ts_midnight, api_fn=fake_api_midnight), 100000.0)

    def test_utc_day_profit_banking_restart_persistence_and_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            p = bot.PersistedState(commit8=self.cfg.commit8)
            # Early in day: +1.6% stays open.
            st1 = bot.update_utc_day_state(p, 10_160.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
            self.assertFalse(st1["flatten_all"])
            # At 19:00 UTC: +1.6% still stays open.
            st2 = bot.update_utc_day_state(p, 10_160.0, self.cfg, self.ts_day1_19)
            self.assertFalse(st2["flatten_all"])
            # At 20:00 UTC: +1.6% locks flat until next UTC day!
            st3 = bot.update_utc_day_state(p, 10_160.0, self.cfg, self.ts_day1_20)
            self.assertTrue(st3["locked"])
            self.assertTrue(st3["flatten_all"])
            self.assertTrue(st3["guard_reason"].startswith("utc_day_late_profit_bank:"))
            p.save(state_path, now_ts=self.ts_day1_20)

            p_reloaded = bot.PersistedState.load(state_path, self.cfg.commit8)
            st4 = bot.update_utc_day_state(p_reloaded, 10_020.0, self.cfg, self.ts_day1_20 + 600.0)
            self.assertTrue(st4["locked"])

            st5 = bot.update_utc_day_state(p_reloaded, 10_020.0, self.cfg, self.ts_day2_00)
            self.assertFalse(st5["locked"])
            self.assertFalse(st5["flatten_all"])
            self.assertEqual(st5["utc_day"], "2026-12-30")

        # +4.0% locks anytime.
        p2 = bot.PersistedState(commit8=self.cfg.commit8)
        st_hi = bot.update_utc_day_state(p2, 10_400.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertTrue(st_hi["locked"])
        self.assertTrue(st_hi["guard_reason"].startswith("utc_day_profit_bank:"))

    def test_utc_day_loss_cooldown_and_full_day_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            p = bot.PersistedState(commit8=self.cfg.commit8)
            # -1.0% triggers one-shot 4h cooldown.
            st1 = bot.update_utc_day_state(p, 9_900.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
            self.assertFalse(st1["locked"])
            self.assertTrue(st1["cooldown_active"])
            self.assertTrue(st1["flatten_all"])
            self.assertAlmostEqual(p.utc_day_cooldown_until, self.ts_day1_10 + 14_400.0, places=3)
            p.save(state_path, now_ts=self.ts_day1_10)

            p_re = bot.PersistedState.load(state_path, self.cfg.commit8)
            st2 = bot.update_utc_day_state(p_re, 9_900.0, self.cfg, self.ts_day1_10 + 7_200.0)
            self.assertTrue(st2["cooldown_active"])
            self.assertAlmostEqual(p_re.utc_day_cooldown_until, self.ts_day1_10 + 14_400.0, places=3)

            st3 = bot.update_utc_day_state(p_re, 9_900.0, self.cfg, self.ts_day1_10 + 14_401.0)
            self.assertFalse(st3["cooldown_active"])
            self.assertFalse(st3["flatten_all"])

            # Deeper drop to -1.4% locks flat for rest of UTC day.
            st4 = bot.update_utc_day_state(p_re, 9_860.0, self.cfg, self.ts_day1_10 + 15_000.0)
            self.assertTrue(st4["locked"])
            self.assertTrue(st4["flatten_all"])
            self.assertTrue(st4["guard_reason"].startswith("utc_day_loss_lock:"))

    def test_window_open_equity_rollover_clears_stale_cache(self) -> None:
        day1 = "2026-12-29"
        day2 = "2026-12-30"
        ts_day2_early = bot.parse_iso_ts("2026-12-30T00:00:05Z")
        runtime = bot.BotRuntime(cfg=self.cfg, api_key="secret", persisted=bot.PersistedState(commit8=self.cfg.commit8))
        v1 = bot.fetch_window_open_equity(
            runtime,
            day1,
            self.ts_day1_20,
            api_fn=lambda *a: {"splits": [{"day": day1, "open_equity": "10500.00"}]},
        )
        self.assertEqual(v1, 10500.0)

        v2_err = bot.fetch_window_open_equity(
            runtime,
            day2,
            ts_day2_early,
            api_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        self.assertIsNone(v2_err)
        self.assertIsNone(runtime.window_open_equity)
        self.assertEqual(runtime.window_fetched_at, 0.0)
        self.assertEqual(runtime.window_attempted_at, ts_day2_early)

        runtime.window_cache_date = day1
        runtime.window_open_equity = 10500.0
        runtime.window_fetched_at = self.ts_day1_20
        runtime.window_attempted_at = self.ts_day1_20
        v2_empty = bot.fetch_window_open_equity(
            runtime,
            day2,
            ts_day2_early + 5.0,
            api_fn=lambda *a: {"splits": [{"day": day1, "open_equity": "10500.00"}]},
        )
        self.assertIsNone(v2_empty)
        self.assertIsNone(runtime.window_open_equity)

    def test_min_hold_sec_suppresses_only_trend_exit_hysteresis(self) -> None:
        series = [100.0] * 10 + [100.02 * (1.0 + 0.0005 * i) for i in range(10)] + [100.55, 100.40, 100.25, 100.12, 100.02, 99.96, 99.92, 99.90]
        pos = bot.PositionInfo(qty=1.0, qty_text="1", entry_price=100.05)

        d_after_hold = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", series, self.cfg, position=pos, hold_sec=901.0)
        self.assertEqual(d_after_hold.action, "exit_long")
        self.assertEqual(d_after_hold.reason, "trend_exit_hysteresis")

        d_in_hold = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", series, self.cfg, position=pos, hold_sec=300.0)
        self.assertEqual(d_in_hold.action, "hold_long")
        self.assertEqual(d_in_hold.reason, "min_hold_suppress_hysteresis")

        d_utc = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID",
            series,
            self.cfg,
            position=pos,
            hold_sec=5.0,
            force_flatten_reason="utc_day_profit_bank:0.0420>=0.0400",
        )
        self.assertEqual(d_utc.action, "exit_long")
        self.assertTrue(d_utc.reason.startswith("utc_day_profit_bank:"))

        sharp_down = _make_trend_series(base=100.0, bars=28, drift=-0.0005, amp=0.0002)
        pos_rev = bot.PositionInfo(qty=1.0, qty_text="1", entry_price=sharp_down[-1])
        d_rev = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", sharp_down, self.cfg, position=pos_rev, hold_sec=5.0)
        self.assertEqual(d_rev.action, "exit_long")
        self.assertEqual(d_rev.reason, "slow_trend_reversal")

    def test_short_reversal_during_min_hold_does_not_scale_up_size(self) -> None:
        series = [100.0] * 10 + [100.0 - 0.02 * i for i in range(1, 11)] + [99.82, 99.88, 99.94, 100.00, 100.06, 100.12, 100.18, 100.22]
        short_pos = bot.PositionInfo(qty=-1.0, qty_text="-1", entry_price=series[-1])
        d_rev = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", series, self.cfg, position=short_pos, hold_sec=120.0)
        self.assertEqual(d_rev.action, "hold_short")
        self.assertEqual(d_rev.reason, "min_hold_suppress_hysteresis")
        self.assertGreater(d_rev.trend_z or 0.0, 0.30)
        eff_sigma = max(d_rev.sigma_daily or 0.0, self.cfg.min_daily_vol)
        expected_min_mag = bot.compute_mppm_optimal_fraction(
            expected_return=0.05 * eff_sigma,
            variance=eff_sigma**2,
            gamma=self.cfg.gamma,
            shrinkage=self.cfg.sizing_shrinkage,
            max_frac=self.cfg.max_asset_frac,
        )
        self.assertAlmostEqual(abs(d_rev.target_frac), expected_min_mag, places=9)

    def test_top4_concurrent_positions_and_same_side_add_gating(self) -> None:
        syms = (
            "BTC-PERP.HYPERLIQUID",
            "ETH-PERP.HYPERLIQUID",
            "HYPE-PERP.HYPERLIQUID",
            "ZEC-PERP.HYPERLIQUID",
            "SOL-PERP.HYPERLIQUID",
            "ADA-PERP.HYPERLIQUID",
        )
        cfg = bot.BotConfig(commit8="abcd1234", symbols=syms)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0))
        quotes: dict[str, bot.MarketQuote] = {}
        drifts = {
            "BTC-PERP.HYPERLIQUID": 0.00050,
            "ETH-PERP.HYPERLIQUID": 0.00060,
            "HYPE-PERP.HYPERLIQUID": 0.00070,
            "ZEC-PERP.HYPERLIQUID": 0.00080,
            "SOL-PERP.HYPERLIQUID": -0.00065,
            "ADA-PERP.HYPERLIQUID": 0.00090,
        }
        for sym in syms:
            s = _make_trend_series(base=100.0, bars=28, drift=drifts[sym], amp=0.0003)
            runtime.history[sym] = deque(s[:-1], maxlen=128)
            runtime.last_bar_bucket[sym] = int((self.ts_day1_10 - 300.0) // 300)
            quotes[sym] = bot.MarketQuote(sym, s[-1], s[-1] * 0.9999, s[-1] * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0000125)

        positions = {"SOL-PERP.HYPERLIQUID": bot.PositionInfo(qty=-36.0, qty_text="-36", entry_price=100.0)}
        plan = bot.plan_cycle(runtime, 10_000.0, 20_000.0, positions, quotes, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertEqual(len(plan["selected_new_entries"]), 3)
        self.assertNotIn("SOL-PERP.HYPERLIQUID", plan["selected_new_entries"])
        open_orders = [o for o in plan["planned_orders"] if o["position_effect"] == "open"]
        self.assertEqual(len(open_orders), 3)
        blocked = [s for s in plan["signals"] if s["reason"] == "max_concurrent_positions"]
        self.assertEqual(len(blocked), 2)

        # Block same-side add when len(kept_held_symbols) > 4.
        syms5 = syms[:5]
        cfg5 = bot.BotConfig(commit8="abcd1234", symbols=syms5)
        rt5 = bot.BotRuntime(cfg=cfg5, api_key="k", persisted=bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0))
        up = _make_trend_series(base=100.0, bars=28, drift=0.00055, amp=0.0003)
        q5: dict[str, bot.MarketQuote] = {}
        p5: dict[str, bot.PositionInfo] = {}
        for s in syms5:
            rt5.history[s] = deque(up[:-1], maxlen=128)
            rt5.last_bar_bucket[s] = int((self.ts_day1_10 - 300.0) // 300)
            q5[s] = bot.MarketQuote(s, up[-1], up[-1] * 0.9999, up[-1] * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0000125)
            p5[s] = bot.PositionInfo(qty=5.0, qty_text="5", entry_price=up[-1])
        plan5 = bot.plan_cycle(rt5, 10_000.0, 20_000.0, p5, q5, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertEqual([o for o in plan5["planned_orders"] if o["position_effect"] == "open"], [])

        # Block same-side add during min_hold_suppress_hysteresis.
        cfg1 = bot.BotConfig(commit8="abcd1234", symbols=("ETH-PERP.HYPERLIQUID",))
        p_hold = bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0, opened_at={"ETH-PERP.HYPERLIQUID": self.ts_day1_10 - 120.0})
        rt_hold = bot.BotRuntime(cfg=cfg1, api_key="k", persisted=p_hold)
        rev_series = [100.0] * 10 + [100.0 - 0.02 * i for i in range(1, 11)] + [99.82, 99.88, 99.94, 100.00, 100.06, 100.12, 100.18, 100.22]
        rt_hold.history["ETH-PERP.HYPERLIQUID"] = deque(rev_series[:-1], maxlen=128)
        rt_hold.last_bar_bucket["ETH-PERP.HYPERLIQUID"] = int((self.ts_day1_10 - 300.0) // 300)
        q_hold = {"ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", rev_series[-1], rev_series[-1] * 0.9999, rev_series[-1] * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0)}
        pos_hold = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-1.0, qty_text="-1", entry_price=rev_series[-1])}
        plan_hold = bot.plan_cycle(rt_hold, 10_000.0, 20_000.0, pos_hold, q_hold, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertEqual([o for o in plan_hold["planned_orders"] if o["position_effect"] == "open"], [])

        # Block same-side add when abs(trend_z) < entry_z (1.00).
        mild_series = [100.0] * 24 + [100.01, 100.015, 100.02, 100.018]
        rt_lowz = bot.BotRuntime(cfg=cfg1, api_key="k", persisted=bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0))
        rt_lowz.history["ETH-PERP.HYPERLIQUID"] = deque(mild_series[:-1], maxlen=128)
        rt_lowz.last_bar_bucket["ETH-PERP.HYPERLIQUID"] = int((self.ts_day1_10 - 300.0) // 300)
        q_lowz = {"ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", mild_series[-1], mild_series[-1] * 0.9999, mild_series[-1] * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0)}
        pos_lowz = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=1.0, qty_text="1", entry_price=mild_series[-1])}
        plan_lowz = bot.plan_cycle(rt_lowz, 10_000.0, 20_000.0, pos_lowz, q_lowz, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertLess(abs(plan_lowz["signals"][0]["trend_z"]), cfg1.entry_z)
        self.assertEqual([o for o in plan_lowz["planned_orders"] if o["position_effect"] == "open"], [])

    def test_clipped_full_exit_over_24pct_and_dust_guard(self) -> None:
        # 1) Stop-loss on a 0.36x position must exit in 2 clips (each <= 24% eq), preserving state until leg 2!
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState(
                commit8=cfg.commit8,
                peak_equity=100_000.0,
                entry_prices={"BTC-PERP.HYPERLIQUID": 50_000.0},
                opened_at={"BTC-PERP.HYPERLIQUID": self.ts_day1_10 - 600.0},
            )
            runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            runtime.history["BTC-PERP.HYPERLIQUID"] = deque([49_000.0] * 30, maxlen=128)
            runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((self.ts_day1_10 - 300.0) // 300)
            # 0.72 BTC at $49,000 = $35,280 (~35.3% eq), down -2.0% vs $50k entry -> stop_loss!
            sent: list[dict[str, object]] = []
            held_qty = ["0.72"]

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty_increment": "0.00001", "min_qty": "0.00001"}]}
                if path.startswith("/v1/agents/"):
                    return {"splits": [{"day": bot.utc_date_str(self.ts_day1_10), "open_equity": "100000"}]}
                if path == "/v1/account":
                    return {"equity": "100000.00", "buying_power": "100000.00"}
                if path == "/v1/positions":
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": held_qty[0], "avg_cost": "50000.0"}]}
                if path == "/v1/orders" and payload is not None:
                    sent.append(payload)
                    return {"order": {"id": f"ord_{len(sent)}", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": f"ord_{len(sent)}"}}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                return {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", 49_000.0, 48_995.0, 49_005.0, now_ts or self.ts_day1_10, 1e9, "hl", 0.0)}

            bot.run_step(runtime, now_ts=self.ts_day1_10, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=lambda *a, **kw: [49_000.0] * 30)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["position_effect"], "close")
            leg1_qty = float(str(sent[0]["qty"]))
            self.assertLessEqual(leg1_qty * 49_000.0, 24_000.0)
            # State NOT cleared prematurely after partial close!
            self.assertIn("BTC-PERP.HYPERLIQUID", runtime.persisted.entry_prices)
            self.assertNotIn("BTC-PERP.HYPERLIQUID", runtime.persisted.cooldowns)

            # Leg 2 closes remaining qty and THEN clears state + sets stop_loss cooldown.
            held_qty[0] = f"{0.72 - leg1_qty:.5f}"
            bot.run_step(runtime, now_ts=self.ts_day1_10 + 30.0, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=lambda *a, **kw: [49_000.0] * 30)
            self.assertEqual(len(sent), 2)
            self.assertAlmostEqual(float(str(sent[1]["qty"])), 0.72 - leg1_qty, places=5)
            self.assertLessEqual(float(str(sent[1]["qty"])) * 49_000.0, 24_000.0)
            self.assertNotIn("BTC-PERP.HYPERLIQUID", runtime.persisted.entry_prices)
            self.assertIn("BTC-PERP.HYPERLIQUID", runtime.persisted.cooldowns)

        # 2) Dust-remainder guard on clipped close: position=$24,200 with min_qty=0.01 ($490) leaves >= 0.01!
        adj = bot.cap_qty_to_order_usd("0.49388", unit_value=49_000.0, max_order_usd=24_000.0, qty_increment="0.01", min_qty="0.01", full_pos_qty_text="0.49388")
        self.assertGreater(float(adj), 0.0)
        self.assertLessEqual(float(adj) * 49_000.0, 24_000.0)
        self.assertGreaterEqual(0.49388 - float(adj), 0.01 - 1e-9)

        # 3) Multi-clip exiting position keeps occupying its slot and reserves residual gross cap!
        syms5 = (
            "BTC-PERP.HYPERLIQUID",
            "ETH-PERP.HYPERLIQUID",
            "SOL-PERP.HYPERLIQUID",
            "HYPE-PERP.HYPERLIQUID",
            "ZEC-PERP.HYPERLIQUID",
        )
        cfg5 = bot.BotConfig(commit8="abcd1234", symbols=syms5)
        rt5 = bot.BotRuntime(cfg=cfg5, api_key="k", persisted=bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0))
        down = _make_trend_series(base=100.0, bars=28, drift=-0.00055, amp=0.0002)
        up = _make_trend_series(base=100.0, bars=28, drift=0.00055, amp=0.0002)
        q5: dict[str, bot.MarketQuote] = {}
        for i, s in enumerate(syms5):
            arr = down if i == 0 else up
            rt5.history[s] = deque(arr[:-1], maxlen=128)
            rt5.last_bar_bucket[s] = int((self.ts_day1_10 - 300.0) // 300)
            q5[s] = bot.MarketQuote(s, arr[-1], arr[-1] * 0.9999, arr[-1] * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0)
        # BTC long ~$3,600 (36% eq) exiting -> leg 1 closes <= $2,400, leaving ~$1,200 (12% eq) residual!
        pos_exit = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=36.0, qty_text="36", entry_price=100.0)}
        plan_res = bot.plan_cycle(rt5, 10_000.0, 20_000.0, pos_exit, q5, self.ts_day1_10, window_open_equity=10_000.0)
        # Only 3 new entries allowed (NOT 4!), and gross_target_exposure <= 1.44 - residual (~0.12) = ~1.32!
        self.assertEqual(len(plan_res["selected_new_entries"]), 3)
        close_orders = [o for o in plan_res["planned_orders"] if o["position_effect"] == "close"]
        self.assertEqual(len(close_orders), 1)
        self.assertLessEqual(close_orders[0]["est_usd"], 2_400.0)
        self.assertFalse(close_orders[0]["is_full_exit"])
        residual_frac = (36.0 * down[-1] - 2_400.0) / 10_000.0
        self.assertLessEqual(plan_res["gross_target_exposure"] + residual_frac, 1.44 + 1e-4)

    def test_cap_qty_strictly_respects_24pct_across_equities(self) -> None:
        for eq in (100.0, 1_000.0, 10_000.0, 100_000.0):
            cap_usd = eq * 0.24
            for sym, px in (("BTC-PERP.HYPERLIQUID", 47833.5), ("ADA-PERP.HYPERLIQUID", 0.122035), ("UNI-PERP.HYPERLIQUID", 4.5243)):
                spec = bot.get_instrument_spec(sym)
                assert spec is not None
                q_str = bot.cap_qty_to_order_usd(cap_usd / px * 1.5, px, cap_usd, spec.qty_increment, spec.min_qty)
                self.assertNotEqual(q_str, "0")
                self.assertLessEqual(float(q_str) * px, cap_usd + 1e-9)

    def test_pending_exits_latch_completes_leg2_after_bounce(self) -> None:
        # 0.36x BTC long hits -1.51% during min_hold_sec -> closes leg 1 (<=24%), latches pending_exits,
        # and STILL closes leg 2 (~12%) 30s later even after bouncing back to -1.40%!
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState(
                commit8=cfg.commit8,
                peak_equity=100_000.0,
                entry_prices={"BTC-PERP.HYPERLIQUID": 50_000.0},
                opened_at={"BTC-PERP.HYPERLIQUID": self.ts_day1_10 - 120.0},  # inside min_hold_sec=900s
            )
            runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            runtime.history["BTC-PERP.HYPERLIQUID"] = deque([50_000.0] * 30, maxlen=128)
            runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((self.ts_day1_10 - 300.0) // 300)

            sent: list[dict[str, object]] = []
            held_qty = ["0.72"]  # 0.72 * $50,000 = $36,000 (0.36x equity)
            mark_px = [49_245.0]  # -1.51% vs $50,000 entry -> triggers stop_loss

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty_increment": "0.00001", "min_qty": "0.00001"}]}
                if path.startswith("/v1/agents/"):
                    return {"splits": [{"day": bot.utc_date_str(self.ts_day1_10), "open_equity": "100000"}]}
                if path == "/v1/account":
                    return {"equity": "100000.00", "buying_power": "100000.00"}
                if path == "/v1/positions":
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": held_qty[0], "avg_cost": "50000.0"}]}
                if path == "/v1/orders" and payload is not None:
                    sent.append(payload)
                    return {"order": {"id": f"ord_{len(sent)}", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": f"ord_{len(sent)}"}}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                px = mark_px[0]
                return {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", px, px - 2.0, px + 2.0, now_ts or self.ts_day1_10, 1e9, "hl", 0.0)}

            # Cycle 1: -1.51% triggers leg 1 close (<= 24% eq) and latches pending_exits.
            bot.run_step(runtime, now_ts=self.ts_day1_10, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=lambda *a, **kw: [50_000.0] * 30)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["position_effect"], "close")
            leg1_qty = float(str(sent[0]["qty"]))
            self.assertLessEqual(leg1_qty * mark_px[0], 24_000.0)
            self.assertIn("BTC-PERP.HYPERLIQUID", runtime.persisted.pending_exits)
            self.assertTrue(runtime.persisted.pending_exits["BTC-PERP.HYPERLIQUID"].startswith("stop_loss:"))

            # Reload from disk to confirm pending_exits survives restart too.
            reloaded = bot.PersistedState.load(state_path, cfg.commit8)
            self.assertEqual(reloaded.pending_exits, runtime.persisted.pending_exits)
            runtime.persisted = reloaded

            # Cycle 2 (30s later): bounces to -1.40% ($49,300), STILL inside min_hold_sec -> leg 2 MUST finish!
            held_qty[0] = f"{0.72 - leg1_qty:.5f}"
            mark_px[0] = 49_300.0
            bot.run_step(runtime, now_ts=self.ts_day1_10 + 30.0, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=lambda *a, **kw: [50_000.0] * 30)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]["position_effect"], "close")
            self.assertAlmostEqual(float(str(sent[1]["qty"])), 0.72 - leg1_qty, places=5)
            self.assertLessEqual(float(str(sent[1]["qty"])) * mark_px[0], 24_000.0)
            # After full exit completes, pending_exits is cleared and stop_loss_cooldown_sec (3600s) is set.
            self.assertNotIn("BTC-PERP.HYPERLIQUID", runtime.persisted.pending_exits)
            self.assertNotIn("BTC-PERP.HYPERLIQUID", runtime.persisted.entry_prices)
            self.assertAlmostEqual(
                runtime.persisted.cooldowns["BTC-PERP.HYPERLIQUID"],
                self.ts_day1_10 + 30.0 + cfg.stop_loss_cooldown_sec,
                places=3,
            )

            # Backward-compat load of older state JSON missing pending_exits defaults to {}.
            old_path = Path(tmp) / "old_state.json"
            old_path.write_text(json.dumps({"version": 1, "commit8": cfg.commit8, "last_seq": 5}))
            self.assertEqual(bot.PersistedState.load(old_path, cfg.commit8).pending_exits, {})


if __name__ == "__main__":
    unittest.main()
