"""Unit tests for helios-perps-mppm (bot/main.py and bot/python/main.py)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

BOT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import main as bot  # noqa: E402


def _load_root_entrypoint():
    spec = importlib.util.spec_from_file_location("root_main", BOT_ROOT / "main.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_signal(
    symbol: str = "BTC-PERP.HYPERLIQUID",
    price: float = 100_000.0,
    trend_z: float = 1.5,
    trend_return: float = 0.01,
    r_2h: float = 0.01,
    sigma_daily: float = 0.03,
    funding_hourly: float = 0.0,
    day_ntl_vlm: float = 50_000_000.0,
) -> bot.TrendSignal:
    return bot.TrendSignal(
        symbol=symbol,
        price=price,
        r_15m=trend_return,
        r_45m=trend_return,
        r_2h=r_2h,
        trend_return=trend_return,
        trend_z=trend_z,
        sigma_5m=sigma_daily / (288.0**0.5),
        sigma_daily=sigma_daily,
        funding_hourly=funding_hourly,
        day_ntl_vlm=day_ntl_vlm,
    )


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None


class PerpsUniverseAndSchemaTests(unittest.TestCase):
    def test_perp_only_gate_and_specs(self) -> None:
        specs = bot.default_perp_specs()
        self.assertEqual(len(specs), 10)
        self.assertEqual(specs["ADA-PERP.HYPERLIQUID"].qty_increment, Decimal("1"))
        self.assertEqual(specs["UNI-PERP.HYPERLIQUID"].qty_increment, Decimal("0.1"))
        self.assertEqual(specs["BTC-PERP.HYPERLIQUID"].min_qty, Decimal("0.00001"))
        self.assertTrue(bot.is_allowed_perp_symbol("ETH-PERP.HYPERLIQUID"))
        self.assertFalse(bot.is_allowed_perp_symbol("BTC-USD"))
        self.assertFalse(bot.is_allowed_perp_symbol("ETH-PERP.BINANCE"))

    def test_allow_perps_disabled_exits_nonzero(self) -> None:
        with patch.dict(os.environ, {"ALLOW_PERPS": "0"}, clear=False):
            with patch("sys.stderr", new=io.StringIO()):
                rc = bot.main(["--dry-run"])
        self.assertEqual(rc, 2)

    def test_order_request_exact_8_keys_and_tag(self) -> None:
        state = bot.PersistedState(seq=41)
        cid = bot.next_client_order_id(state, "deadbeef")
        self.assertEqual(cid, "mf1.deadbeef.42")
        req = bot.build_order_request(cid, "SOL-PERP.HYPERLIQUID", "sell", Decimal("0.25"), "open")
        self.assertEqual(set(req.keys()), bot.ORDER_REQUEST_KEYS)
        bot.assert_order_request(
            req,
            spec=bot.default_perp_specs()["SOL-PERP.HYPERLIQUID"],
            ref_price=Decimal("200"),
            max_order_usd=Decimal("100"),
        )
        bad = dict(req, notional="50.00")
        with self.assertRaises(ValueError):
            bot.assert_order_request(bad)
        with self.assertRaises(ValueError):
            bot.assert_order_request(dict(req, symbol="BTC-USD"))


class SizingClipAndTwoLegExitTests(unittest.TestCase):
    def test_clip_cap_across_equity_scales(self) -> None:
        specs = bot.default_perp_specs()
        btc = specs["BTC-PERP.HYPERLIQUID"]
        price = Decimal("100000")
        for eq in (100.0, 1000.0, 10_000.0, 100_000.0):
            cap = bot.floor_usd(eq * bot.EXCHANGE_MAX_ORDER_FRAC)
            raw_qty = Decimal(str(eq * 0.36)) / price
            capped = bot.cap_qty_to_order_usd(raw_qty, price, cap, btc.qty_increment, btc.min_qty)
            self.assertGreater(capped, Decimal("0"))
            self.assertLessEqual(capped * price, cap)

    def test_dust_remainder_guard(self) -> None:
        # Remainder 0.01 < min_qty 0.05 -> step down so Leg 2 stays == 0.05.
        guarded = bot.apply_dust_remainder_guard(
            abs_pos_qty=Decimal("1.00"),
            clipped_qty=Decimal("0.99"),
            qty_increment=Decimal("0.01"),
            min_qty=Decimal("0.05"),
        )
        self.assertEqual(guarded, Decimal("0.95"))
        self.assertEqual(Decimal("1.00") - guarded, Decimal("0.05"))

    def test_pending_exits_two_leg_stop_loss_across_reload_and_bounce(self) -> None:
        cfg = bot.BotConfig()
        specs = bot.default_perp_specs()
        orders: list[dict] = []

        class _MockClient:
            def __init__(self) -> None:
                self.positions = {
                    "BTC-PERP.HYPERLIQUID": bot.Position(
                        "BTC-PERP.HYPERLIQUID", Decimal("0.00360"), 100_000.0
                    )
                }

            def get_account(self) -> float:
                return 1000.0

            def get_positions(self) -> dict[str, bot.Position]:
                return dict(self.positions)

            def get_window(self, _path: str):
                return {"splits": [{"day": "2026-12-30", "open_equity": 1000.0}]}

            def place_order(self, order_req, spec, ref_price, max_order_usd) -> None:
                bot.assert_order_request(order_req, spec, ref_price, max_order_usd)
                orders.append(order_req)
                sym = order_req["symbol"]
                rem = self.positions[sym].qty - Decimal(order_req["qty"])
                if rem <= 0:
                    del self.positions[sym]
                else:
                    self.positions[sym] = bot.Position(sym, rem, 100_000.0)

        class _MockMarket:
            def __init__(self, px: float, z: float) -> None:
                self.px = px
                self.z = z

            def fetch_signals(self, _specs, _cfg, _now):
                return {
                    "BTC-PERP.HYPERLIQUID": _make_signal(
                        price=self.px, trend_z=self.z, trend_return=0.005, r_2h=0.005
                    )
                }

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            t0 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
            st = bot.PersistedState(entry_time={"BTC-PERP.HYPERLIQUID": t0 - 60.0})
            mc = _MockClient()
            bot.plan_and_execute_cycle(
                mc, _MockMarket(98_000.0, 1.0), specs, st, "abcdef12", "helios", cfg, t0, sp
            )
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0]["position_effect"], "close")
            self.assertIn("BTC-PERP.HYPERLIQUID", st.pending_exits)
            self.assertTrue(st.pending_exits["BTC-PERP.HYPERLIQUID"].startswith("stop_loss:"))

            # Reload persisted state and bounce price strongly inside min_hold_sec (+30s).
            reloaded = bot.load_state(sp)
            bot.plan_and_execute_cycle(
                mc, _MockMarket(101_000.0, 1.5), specs, reloaded, "abcdef12", "helios", cfg, t0 + 30.0, sp
            )
            self.assertEqual(len(orders), 2)
            self.assertEqual(orders[1]["position_effect"], "close")
            self.assertNotIn("BTC-PERP.HYPERLIQUID", reloaded.pending_exits)
            self.assertNotIn("BTC-PERP.HYPERLIQUID", mc.positions)
            self.assertGreater(reloaded.stop_loss_cooldown_until["BTC-PERP.HYPERLIQUID"], t0 + 3000.0)


class SignalDirectionHoldAndAddGateTests(unittest.TestCase):
    def test_short_sizing_uses_negative_trend_z(self) -> None:
        cfg = bot.BotConfig()
        state = bot.PersistedState(entry_time={"BTC-PERP.HYPERLIQUID": 1000.0})
        pos = bot.Position("BTC-PERP.HYPERLIQUID", Decimal("-0.00200"), 100_000.0)
        # Adverse bullish trend (+0.8): signed_z = -0.8 -> floor sharpe (0.05), NOT abs(+0.8).
        adverse = bot.compute_target_frac(-0.8, 0.03, 0.0, cfg)
        strong_short = bot.compute_target_frac(1.6, 0.03, 0.0, cfg)
        self.assertLess(adverse, strong_short)
        dec = bot.evaluate_held_position(pos, _make_signal(trend_z=0.8, r_2h=0.001), state, 1060.0, 0.0, None, cfg)
        self.assertEqual(dec.reason, "min_hold_suppress_hysteresis")
        dec_ok = bot.evaluate_held_position(pos, _make_signal(trend_z=-1.6, r_2h=-0.01), state, 1060.0, 0.0, None, cfg)
        self.assertAlmostEqual(dec_ok.target_frac, strong_short)

    def test_min_hold_suppresses_only_hysteresis(self) -> None:
        cfg = bot.BotConfig()
        pos = bot.Position("ETH-PERP.HYPERLIQUID", Decimal("1"), 3000.0)
        st = bot.PersistedState(entry_time={"ETH-PERP.HYPERLIQUID": 1000.0}, entry_price={"ETH-PERP.HYPERLIQUID": 3000.0})
        d_hyst = bot.evaluate_held_position(
            pos, _make_signal("ETH-PERP.HYPERLIQUID", 3005.0, trend_z=0.1, r_2h=0.001), st, 1200.0, 0.0, None, cfg
        )
        self.assertEqual(d_hyst.action, "hold")
        self.assertEqual(d_hyst.reason, "min_hold_suppress_hysteresis")
        d_sl = bot.evaluate_held_position(
            pos, _make_signal("ETH-PERP.HYPERLIQUID", 2940.0, trend_z=0.1, r_2h=0.001), st, 1200.0, 0.0, None, cfg
        )
        self.assertTrue(d_sl.is_full_exit_target)
        self.assertTrue(d_sl.reason.startswith("stop_loss:"))
        st.peak_ret["ETH-PERP.HYPERLIQUID"] = 0.020
        d_trail = bot.evaluate_held_position(
            pos, _make_signal("ETH-PERP.HYPERLIQUID", 3036.0, trend_z=0.1, r_2h=0.001), st, 1200.0, 0.0, None, cfg
        )
        self.assertTrue(d_trail.reason.startswith("trailing_profit_lock:"))
        d_utc = bot.evaluate_held_position(
            pos, _make_signal("ETH-PERP.HYPERLIQUID", 3010.0, trend_z=1.5), st, 1200.0, 0.0, "utc_day_profit_bank", cfg
        )
        self.assertEqual(d_utc.reason, "utc_day_profit_bank")

    def test_same_side_add_gates(self) -> None:
        cfg = bot.BotConfig()
        st = bot.PersistedState(last_entry_at={"BTC-PERP.HYPERLIQUID": 0.0})
        sig_ok = _make_signal(trend_z=1.2)
        d_ok = bot.PositionDecision("rebalance", "trend_follow", 0.30, False)
        self.assertTrue(bot.can_add_same_side("BTC-PERP.HYPERLIQUID", 1, sig_ok, d_ok, st, 4, 100.0, cfg))
        self.assertFalse(bot.can_add_same_side("BTC-PERP.HYPERLIQUID", 1, sig_ok, d_ok, st, 5, 100.0, cfg))
        d_hyst = bot.PositionDecision("hold", "min_hold_suppress_hysteresis", 0.30, False)
        self.assertFalse(bot.can_add_same_side("BTC-PERP.HYPERLIQUID", 1, sig_ok, d_hyst, st, 2, 100.0, cfg))
        sig_fade = _make_signal(trend_z=0.7)
        self.assertFalse(bot.can_add_same_side("BTC-PERP.HYPERLIQUID", 1, sig_fade, d_ok, st, 2, 100.0, cfg))


class WindowAndUtcDayGuardTests(unittest.TestCase):
    def test_window_url_midnight_step_back_and_rollover_cache_clear(self) -> None:
        ts_mid = datetime(2026, 12, 30, 0, 0, 20, tzinfo=timezone.utc).timestamp()
        path, day = bot.build_window_path("helios", ts_mid)
        self.assertEqual(day, "2026-12-30")
        self.assertIn("class=crypto", path)
        self.assertIn("instrument_type=perp", path)
        self.assertIn("from=2026-12-29T00%3A00%3A00Z", path)
        self.assertIn("to=2026-12-30T00%3A00%3A20Z", path)

        cfg = bot.BotConfig()
        st = bot.PersistedState(
            window_cache_date="2026-12-29",
            window_open_equity=950.0,
            window_fetched_at=ts_mid - 10.0,
            window_attempted_at=ts_mid - 10.0,
            utc_day_date="2026-12-29",
            utc_day_open_equity=950.0,
        )
        # Missing split on Day 2 must NOT leak Day 1 open_equity (950.0).
        open_eq, day_ret, _ = bot.sync_utc_day_state(
            st, ts_mid, 1000.0, "helios", cfg, lambda _p: {"splits": []}
        )
        self.assertIsNone(st.window_open_equity)
        self.assertEqual(open_eq, 1000.0)
        self.assertEqual(day_ret, 0.0)

        # Error on Day 3 rollover also clears cache immediately.
        st.window_open_equity = 1000.0
        st.window_fetched_at = ts_mid
        st.window_attempted_at = ts_mid
        ts_d3 = datetime(2026, 12, 31, 0, 5, 0, tzinfo=timezone.utc).timestamp()

        def _boom(_p: str):
            raise RuntimeError("network down")

        open_eq3, _, _ = bot.sync_utc_day_state(st, ts_d3, 1010.0, "helios", cfg, _boom)
        self.assertIsNone(st.window_open_equity)
        self.assertEqual(open_eq3, 1010.0)

    def test_profit_bank_and_loss_cooldown_and_lock(self) -> None:
        cfg = bot.BotConfig()
        t_morning = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc).timestamp()
        t_late = datetime(2026, 12, 30, 20, 5, tzinfo=timezone.utc).timestamp()
        t_next = datetime(2026, 12, 31, 0, 1, tzinfo=timezone.utc).timestamp()

        st_p = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        _, _, r1 = bot.sync_utc_day_state(st_p, t_morning, 1040.0, "helios", cfg, None)
        self.assertEqual(r1, "utc_day_profit_bank")
        self.assertTrue(st_p.utc_day_locked)
        _, _, r_next = bot.sync_utc_day_state(st_p, t_next, 1040.0, "helios", cfg, None)
        self.assertIsNone(r_next)
        self.assertFalse(st_p.utc_day_locked)

        st_late = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        _, _, r_late = bot.sync_utc_day_state(st_late, t_late, 1016.0, "helios", cfg, None)
        self.assertEqual(r_late, "utc_day_profit_bank")

        # -1.0% one-shot 4h cooldown, does not re-trigger after expiring.
        st_cd = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        _, _, r_cd = bot.sync_utc_day_state(st_cd, t_morning, 990.0, "helios", cfg, None)
        self.assertEqual(r_cd, "utc_day_loss_cooldown")
        _, _, r_after = bot.sync_utc_day_state(
            st_cd, t_morning + 14_401.0, 990.0, "helios", cfg, None
        )
        self.assertIsNone(r_after)

        # -1.4% locks full UTC day.
        _, _, r_lock = bot.sync_utc_day_state(st_cd, t_morning + 15_000.0, 986.0, "helios", cfg, None)
        self.assertEqual(r_lock, "utc_day_loss_lock")


class EntrypointAndHttpRetryTests(unittest.TestCase):
    def test_root_main_copies_exact_bytes_and_rejects_invalid(self) -> None:
        root_mod = _load_root_entrypoint()
        with tempfile.TemporaryDirectory() as td:
            bot_dir = Path(td) / "bot"
            out_dir = Path(td) / "out"
            bot_dir.mkdir()
            raw = b'{  "handle": "helios", "order": {"id": 1}, "receipt": {"signature": "sig123"}  }\n'
            (bot_dir / "PREDICTED.json").write_bytes(raw)
            with patch.dict(
                os.environ, {"MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out_dir)}
            ):
                self.assertEqual(root_mod.main(), 0)
                self.assertEqual(root_mod.main(), 0)
            self.assertEqual((out_dir / "PREDICTED.json").read_bytes(), raw)

            bad_out = Path(td) / "bad_out"
            (bot_dir / "PREDICTED.json").write_bytes(b'{"handle":"h","order":{},"receipt":{}}')
            with patch.dict(
                os.environ, {"MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(bad_out)}
            ):
                with patch("sys.stderr", new=io.StringIO()):
                    self.assertEqual(root_mod.main(), 1)
            self.assertFalse((bad_out / "PREDICTED.json").exists())

            (bot_dir / "PREDICTED.json").write_bytes(b"x" * 16385)
            with patch.dict(
                os.environ, {"MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(bad_out)}
            ):
                with patch("sys.stderr", new=io.StringIO()):
                    self.assertEqual(root_mod.main(), 1)
            self.assertFalse((bad_out / "PREDICTED.json").exists())

    def test_get_retries_on_500_and_network_error(self) -> None:
        calls = {"n": 0}

        def _opener(_req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTPError("https://x", 502, "bad gateway", {}, io.BytesIO(b"bg"))
            if calls["n"] == 2:
                raise URLError("reset")
            return _FakeResponse(b'{"equity": 100}')

        c = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_opener)
        self.assertEqual(c.get_account(), 100.0)
        self.assertEqual(calls["n"], 3)

    def test_load_perp_specs_does_not_expand_universe(self) -> None:
        fallback = bot.default_perp_specs()
        c = bot.PredictedClient("https://x", "secret")
        payload = {
            "items": [
                {"symbol": "ADA-PERP.HYPERLIQUID", "instrument_type": "perp", "qty_increment": "1", "min_qty": "2"},
                {"symbol": "AVAX-PERP.HYPERLIQUID", "instrument_type": "perp", "qty_increment": "0.1", "min_qty": "0.1"},
                {"symbol": "BTC-USD", "instrument_type": "spot", "qty_increment": "0.0001", "min_qty": "0.0001"},
            ]
        }
        with patch.object(c, "request_json", return_value=payload):
            loaded = c.load_perp_specs(fallback)
        self.assertEqual(len(loaded), 10)
        self.assertEqual(loaded["ADA-PERP.HYPERLIQUID"].min_qty, Decimal("2"))
        self.assertNotIn("AVAX-PERP.HYPERLIQUID", loaded)

    def test_held_symbol_without_candles_risk_exits_safely(self) -> None:
        cfg = bot.BotConfig()
        pos = bot.Position("ETH-PERP.HYPERLIQUID", Decimal("1"), 3000.0)
        st = bot.PersistedState(entry_time={"ETH-PERP.HYPERLIQUID": 1000.0})
        no_candle_ok = bot.TrendSignal(
            "ETH-PERP.HYPERLIQUID", 2990.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.005, 0.03, 0.0, 100_000.0, 50.0, has_candles=False
        )
        dec_hold = bot.evaluate_held_position(pos, no_candle_ok, st, 2500.0, 0.0, None, cfg)
        self.assertEqual(dec_hold.reason, "no_candles_hold")
        no_candle_sl = bot.TrendSignal(
            "ETH-PERP.HYPERLIQUID", 2940.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.005, 0.03, 0.0, 100_000.0, 50.0, has_candles=False
        )
        dec_sl = bot.evaluate_held_position(pos, no_candle_sl, st, 2500.0, 0.0, None, cfg)
        self.assertTrue(dec_sl.is_full_exit_target)
        self.assertTrue(dec_sl.reason.startswith("stop_loss:"))

    def test_exact_decimal_clip_cap_and_trend_signal(self) -> None:
        self.assertEqual(bot.order_clip_cap_usd(105.0, 0.24), Decimal("25.20"))
        closes = [100.0 * (1.002 ** i) for i in range(30)]
        sig = bot.compute_trend_signal("BTC-PERP.HYPERLIQUID", closes, day_ntl_vlm=10_000_000.0)
        assert sig is not None
        self.assertGreater(sig.trend_z, 1.0)
        self.assertGreater(sig.trend_return, 0.01)

    def test_post_retries_only_on_429(self) -> None:
        calls = {"n": 0}

        def _opener_429(_req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTPError("https://x", 429, "rate limit", {"Retry-After": "0.1"}, io.BytesIO(b"limit"))
            return _FakeResponse(b'{"ok": true}')

        c1 = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_opener_429)
        self.assertEqual(c1.request_json("POST", "/v1/orders", {"a": 1}), {"ok": True})
        self.assertEqual(calls["n"], 2)

        calls["n"] = 0

        def _opener_500(_req, timeout=0):
            calls["n"] += 1
            raise HTTPError("https://x", 500, "err", {}, io.BytesIO(b"boom"))

        c2 = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_opener_500)
        with self.assertRaises(RuntimeError):
            c2.request_json("POST", "/v1/orders", {"a": 1})
        self.assertEqual(calls["n"], 1)

        calls["n"] = 0

        def _opener_net(_req, timeout=0):
            calls["n"] += 1
            raise URLError("timeout")

        c3 = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_opener_net)
        with self.assertRaises(RuntimeError):
            c3.request_json("POST", "/v1/orders", {"a": 1})
        self.assertEqual(calls["n"], 1)

    def test_trailing_profit_lock_and_stop_loss_cooldowns(self) -> None:
        cfg = bot.BotConfig()
        specs = bot.default_perp_specs()
        sym = "BTC-PERP.HYPERLIQUID"
        orders: list[dict] = []

        class _MockClient:
            def __init__(self, pos: bot.Position) -> None:
                self.positions = {sym: pos}

            def get_account(self) -> float:
                return 1000.0

            def get_positions(self) -> dict[str, bot.Position]:
                return dict(self.positions)

            def get_window(self, _path: str):
                return {"splits": [{"day": "2026-12-30", "open_equity": 1000.0}]}

            def place_order(self, order_req, spec, ref_price, max_order_usd) -> None:
                bot.assert_order_request(order_req, spec, ref_price, max_order_usd)
                orders.append(order_req)
                if order_req["position_effect"] == "close":
                    del self.positions[sym]
                else:
                    self.positions[sym] = bot.Position(sym, Decimal(order_req["qty"]), float(ref_price))

        class _MockMarket:
            def __init__(self, px: float, z: float) -> None:
                self.px, self.z = px, z

            def fetch_signals(self, _specs, _cfg, _now, held_symbols=None):
                return {sym: _make_signal(symbol=sym, price=self.px, trend_z=self.z, trend_return=0.01, r_2h=0.01)}

        t0 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
        mc_trail = _MockClient(bot.Position(sym, Decimal("0.00200"), 100_000.0))
        st_trail = bot.PersistedState(entry_time={sym: t0 - 600.0}, entry_price={sym: 100_000.0}, peak_ret={sym: 0.020})
        # Price 101_000 => +1.0% <= trail stop (0.020 - 0.0055 = 0.0145) -> trailing_profit_lock full close.
        bot.plan_and_execute_cycle(mc_trail, _MockMarket(101_000.0, 1.5), specs, st_trail, "abcdef12", "helios", cfg, t0)
        self.assertEqual(len(orders), 1)
        self.assertEqual(st_trail.stop_loss_cooldown_until[sym], t0 + 1800.0)
        # 30s later with strong trend_z=1.8: immediate re-entry must be blocked.
        bot.plan_and_execute_cycle(mc_trail, _MockMarket(101_200.0, 1.8), specs, st_trail, "abcdef12", "helios", cfg, t0 + 30.0)
        self.assertEqual(len(orders), 1)

        # Verify stop_loss applies 3600s cooldown while passive external flat close sets none.
        st_sl = bot.PersistedState(pending_exits={sym: "stop_loss:-0.0200"})
        bot.clear_position_metadata(st_sl, sym, "", t0, cfg)
        self.assertEqual(st_sl.stop_loss_cooldown_until[sym], t0 + 3600.0)
        st_ext = bot.PersistedState(entry_time={sym: t0 - 60.0})
        bot.clear_position_metadata(st_ext, sym, "", t0, cfg)
        self.assertNotIn(sym, st_ext.stop_loss_cooldown_until)

    def test_startup_seq_floor_and_persist_before_place_order(self) -> None:
        sym = "BTC-PERP.HYPERLIQUID"
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            bot.save_state(sp, bot.PersistedState(seq=100))
            observed: dict[str, int] = {}

            class _FakeClient:
                def __init__(self, _base_url: str, _api_key: str) -> None:
                    pass

                def load_perp_specs(self, fallback):
                    return dict(fallback)

                def get_account(self) -> float:
                    return 1000.0

                def get_positions(self) -> dict[str, bot.Position]:
                    return {}

                def get_window(self, _path: str):
                    return {"splits": []}

                def place_order(self, order_req, spec, ref_price, max_order_usd) -> None:
                    bot.assert_order_request(order_req, spec, ref_price, max_order_usd)
                    sent_seq = int(order_req["client_order_id"].split(".")[-1])
                    disk_seq = bot.load_state(sp).seq
                    observed["sent_seq"] = sent_seq
                    observed["disk_seq_during_call"] = disk_seq

            class _FakeMarket:
                def fetch_signals(self, _specs, _cfg, _now, held_symbols=None):
                    return {sym: _make_signal(symbol=sym, price=100_000.0, trend_z=1.5, trend_return=0.01, r_2h=0.01)}

            with patch.dict(os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "deadbeef", "ALLOW_PERPS": "1"}, clear=False):
                with patch.object(bot, "PredictedClient", _FakeClient), patch.object(bot, "HyperliquidClient", _FakeMarket):
                    with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                        rc = bot.main(["--once", "--state-file", str(sp)])
            self.assertEqual(rc, 0)
            self.assertIn("sent_seq", observed)
            self.assertGreater(observed["sent_seq"], 1_700_000_000)
            self.assertEqual(observed["disk_seq_during_call"], observed["sent_seq"])


if __name__ == "__main__":
    unittest.main()
