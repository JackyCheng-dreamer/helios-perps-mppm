"""Unit tests for Helios Perps v2 (C10_mr4h_0.48x_tr22)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import importlib.util
import io
import os
from pathlib import Path
import signal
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


def _make_mr_signal(
    symbol: str = "BTC-PERP.HYPERLIQUID",
    price: float = 100_000.0,
    zf: float = -2.0,
    mr_score: float = 2.0,
    turn_intact: bool = True,
    funding_hourly: float = 0.0,
    day_ntl_vlm: float = 50_000_000.0,
    spread_bps: float = 1.0,
    has_candles: bool = True,
) -> bot.MrSignal:
    return bot.MrSignal(
        symbol=symbol,
        price=price,
        rf=zf * 0.02,
        zf=zf,
        r1=-0.01 if zf > 0 else 0.01,
        sh=0.01,
        turn_intact=turn_intact,
        mr_score=mr_score,
        funding_hourly=funding_hourly,
        day_ntl_vlm=day_ntl_vlm,
        spread_bps=spread_bps,
        has_candles=has_candles,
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


class UniverseSchemaAndSafetyTests(unittest.TestCase):
    def test_universe_10_perps_and_spot_rejected(self) -> None:
        specs = bot.default_perp_specs()
        self.assertEqual(len(bot.UNIVERSE), 10)
        self.assertEqual(len(specs), 10)
        self.assertEqual(specs["ADA-PERP.HYPERLIQUID"].qty_increment, Decimal("1"))
        self.assertEqual(specs["ADA-PERP.HYPERLIQUID"].min_qty, Decimal("1"))
        self.assertEqual(specs["UNI-PERP.HYPERLIQUID"].qty_increment, Decimal("0.1"))
        self.assertEqual(specs["UNI-PERP.HYPERLIQUID"].min_qty, Decimal("0.1"))
        self.assertFalse(bot.is_allowed_perp_symbol("BTC-USD"))
        self.assertFalse(bot.is_allowed_perp_symbol("ETH-PERP.BINANCE"))

    def test_load_perp_specs_does_not_expand_universe(self) -> None:
        c = bot.PredictedClient("https://x", "secret")
        payload = {
            "items": [
                {"symbol": "ADA-PERP.HYPERLIQUID", "instrument_type": "perp", "qty_increment": "1", "min_qty": "2"},
                {"symbol": "AVAX-PERP.HYPERLIQUID", "instrument_type": "perp", "qty_increment": "0.1", "min_qty": "0.1"},
                {"symbol": "BTC-USD", "instrument_type": "spot", "qty_increment": "0.0001", "min_qty": "0.0001"},
            ]
        }
        with patch.object(c, "request_json", return_value=payload):
            loaded = c.load_perp_specs(bot.default_perp_specs())
        self.assertEqual(len(loaded), 10)
        self.assertEqual(loaded["ADA-PERP.HYPERLIQUID"].min_qty, Decimal("2"))
        self.assertNotIn("AVAX-PERP.HYPERLIQUID", loaded)

    def test_allow_perps_disabled_exits_nonzero(self) -> None:
        with patch.dict(os.environ, {"ALLOW_PERPS": "0"}, clear=False):
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(bot.main(["--dry-run"]), 2)

    def test_order_schema_and_mf1_bind_cancel_protection(self) -> None:
        state = bot.PersistedState(seq=41)
        cid = bot.next_client_order_id(state, "deadbeef")
        self.assertEqual(cid, "mf1.deadbeef.42")
        req = bot.build_order_request(cid, "SOL-PERP.HYPERLIQUID", "sell", Decimal("0.25"), "open")
        self.assertEqual(set(req.keys()), bot.ORDER_REQUEST_KEYS)
        bot.assert_order_request(req, bot.default_perp_specs()["SOL-PERP.HYPERLIQUID"], Decimal("200"), Decimal("100"))
        with self.assertRaises(ValueError):
            bot.assert_order_request(dict(req, notional="50.00"))
        with self.assertRaises(ValueError):
            bot.assert_order_request(dict(req, symbol="BTC-USD"))

        self.assertTrue(bot.is_bind_order_id("mf1:xwjvxipujg256hrvgjjp2unqiupu7plzbpcq7eam"))
        self.assertTrue(bot.is_bind_order_id(" MF1:abc "))
        self.assertFalse(bot.is_bind_order_id("mf1.deadbeef.42"))
        self.assertEqual(bot.DEFAULT_STATE_FILE, ".bot_state.json")
        c = bot.PredictedClient("https://x", "secret")
        with self.assertRaises(ValueError):
            c.cancel_order("ord-1", "mf1:xwjvxipujg256hrvgjjp2unqiupu7plzbpcq7eam")
        with self.assertRaises(ValueError):
            c.cancel_order("mf1:xwjvxipujg256hrvgjjp2unqiupu7plzbpcq7eam")

    def test_install_signal_handlers_ignores_sighup(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("SIGHUP unavailable")
        with patch("main.signal.signal") as mock_sig:
            bot.install_signal_handlers()
            mock_sig.assert_called_once_with(signal.SIGHUP, signal.SIG_IGN)


class Mr4hSignalAndHoldTests(unittest.TestCase):
    def test_filter_closed_1h_candles_drops_open_bar(self) -> None:
        base_hour_ms = 1_767_000_000_000 - (1_767_000_000_000 % 3_600_000)
        rows = [{"t": base_hour_ms - (26 - i) * 3_600_000, "c": str(100.0 + i)} for i in range(26)]
        # Current in-progress bar at t == current_hour_open_ms must be dropped.
        rows.append({"t": base_hour_ms, "c": "999.0"})
        now_ms = base_hour_ms + 900_000
        closed = bot.filter_closed_1h_candles(rows, now_ms)
        self.assertEqual(len(closed), 26)
        self.assertEqual(closed[-1], 125.0)

    def test_mr4h_turn_signal_and_turn_intact_guard(self) -> None:
        cfg = bot.BotConfig()
        closes = [100.0 + (0.15 if i % 2 == 0 else -0.15) for i in range(25)]
        # Overbought 4h pump followed by closed 1h drop (c[-2]=107, c[-1]=105).
        closes[-5:] = [100.0, 102.0, 104.5, 107.0, 105.0]
        short_sig = bot.compute_mr4h_signal("BTC-PERP.HYPERLIQUID", closes, 104.8, cfg, day_ntl_vlm=10_000_000.0)
        assert short_sig is not None
        self.assertGreaterEqual(short_sig.zf, 1.60)
        self.assertTrue(short_sig.turn_intact)
        self.assertLess(short_sig.mr_score, 0.0)

        # If live mid bounces back above c[-2] (107.5), turn_intact fails -> mr_score == 0.0.
        broken_sig = bot.compute_mr4h_signal("BTC-PERP.HYPERLIQUID", closes, 107.5, cfg, day_ntl_vlm=10_000_000.0)
        assert broken_sig is not None
        self.assertFalse(broken_sig.turn_intact)
        self.assertEqual(broken_sig.mr_score, 0.0)

        # Symmetric long oversold dump + 1h bounce.
        long_closes = [100.0 + (0.15 if i % 2 == 0 else -0.15) for i in range(25)]
        long_closes[-5:] = [100.0, 98.0, 95.5, 93.0, 95.0]
        long_sig = bot.compute_mr4h_signal("ETH-PERP.HYPERLIQUID", long_closes, 95.2, cfg, day_ntl_vlm=10_000_000.0)
        assert long_sig is not None
        self.assertLessEqual(long_sig.zf, -1.60)
        self.assertTrue(long_sig.turn_intact)
        self.assertGreater(long_sig.mr_score, 0.0)

        # Requires >= 25 closed candles.
        self.assertIsNone(bot.compute_mr4h_signal("BTC-PERP.HYPERLIQUID", closes[:24], 104.8, cfg))

    def test_hold_window_stops_trailing_and_mr_exits(self) -> None:
        cfg = bot.BotConfig()
        sym = "ETH-PERP.HYPERLIQUID"
        pos = bot.Position(sym, Decimal("1"), 3000.0)
        st = bot.PersistedState(entry_time={sym: 1000.0}, entry_price={sym: 3000.0})

        # Past equilibrium exit suppressed before MIN_HOLD_SEC (7200s), fires after.
        eq_sig = _make_mr_signal(sym, price=3010.0, zf=0.80, mr_score=0.0)
        d_hold = bot.evaluate_held_position(pos, eq_sig, st, 1000.0 + 3600.0, 0.0, None, cfg)
        self.assertEqual(d_hold.reason, "min_hold_suppress_mr_exit")
        d_exit = bot.evaluate_held_position(pos, eq_sig, st, 1000.0 + 7200.0, 0.0, None, cfg)
        self.assertTrue(d_exit.is_full_exit_target)
        self.assertTrue(d_exit.reason.startswith("mr_equilibrium_exit:"))

        # Opposite exhaustion turn fires after MIN_HOLD_SEC.
        opp_sig = _make_mr_signal(sym, price=3005.0, zf=0.20, mr_score=-1.8)
        d_opp = bot.evaluate_held_position(pos, opp_sig, st, 1000.0 + 7200.0, 0.0, None, cfg)
        self.assertTrue(d_opp.is_full_exit_target)
        self.assertTrue(d_opp.reason.startswith("mr_opposite_turn:"))

        # MAX_HOLD_SEC (64800s) triggers full exit.
        flat_sig = _make_mr_signal(sym, price=3002.0, zf=-0.20, mr_score=0.0)
        d_max = bot.evaluate_held_position(pos, flat_sig, st, 1000.0 + 64800.0, 0.0, None, cfg)
        self.assertTrue(d_max.is_full_exit_target)
        self.assertTrue(d_max.reason.startswith("max_hold:"))

        # Stop-loss (-2.2%) bypasses MIN_HOLD_SEC.
        sl_sig = _make_mr_signal(sym, price=2930.0, zf=-1.0, mr_score=0.0)
        d_sl = bot.evaluate_held_position(pos, sl_sig, st, 1000.0 + 60.0, 0.0, None, cfg)
        self.assertTrue(d_sl.is_full_exit_target)
        self.assertTrue(d_sl.reason.startswith("stop_loss:"))

        # Trailing profit lock (+2.2% arm, 0.70% giveback, +0.40% floor) bypasses MIN_HOLD_SEC.
        st.peak_ret[sym] = 0.025
        tr_sig = _make_mr_signal(sym, price=3052.0, zf=0.0, mr_score=0.0)  # +1.73% <= 0.025 - 0.007 = 0.018
        d_tr = bot.evaluate_held_position(pos, tr_sig, st, 1000.0 + 60.0, 0.0, None, cfg)
        self.assertTrue(d_tr.is_full_exit_target)
        self.assertTrue(d_tr.reason.startswith("trailing_profit_lock:"))

        # No-candles fallback holds when no risk exit fires, and still executes stop-loss.
        st.peak_ret[sym] = 0.0
        nc_sig = _make_mr_signal(sym, price=2995.0, zf=0.0, mr_score=0.0, has_candles=False)
        self.assertEqual(bot.evaluate_held_position(pos, nc_sig, st, 1000.0 + 8000.0, 0.0, None, cfg).reason, "no_candles_hold")
        nc_sl = _make_mr_signal(sym, price=2930.0, zf=0.0, mr_score=0.0, has_candles=False)
        self.assertTrue(bot.evaluate_held_position(pos, nc_sl, st, 1000.0 + 8000.0, 0.0, None, cfg).reason.startswith("stop_loss:"))

        # Short position past equilibrium (zf < -0.50 -> pos_sign * (-zf) < -0.50) and funding filter.
        short_pos = bot.Position(sym, Decimal("-1"), 3000.0)
        st_short = bot.PersistedState(entry_time={sym: 1000.0}, entry_price={sym: 3000.0})
        short_eq = _make_mr_signal(sym, price=2980.0, zf=-0.80, mr_score=0.0)
        self.assertTrue(bot.evaluate_held_position(short_pos, short_eq, st_short, 1000.0 + 7200.0, 0.0, None, cfg).reason.startswith("mr_equilibrium_exit:"))
        self.assertTrue(bot.funding_blocks_direction(0.0004, 1, cfg))
        self.assertTrue(bot.funding_blocks_direction(-0.0004, -1, cfg))
        self.assertFalse(bot.funding_blocks_direction(-0.0004, 1, cfg))


class SizingCapsLatchAndUtcTests(unittest.TestCase):
    def test_caps_and_two_tranche_entry_and_two_leg_exit_latch(self) -> None:
        cfg = bot.BotConfig()
        self.assertEqual(cfg.exchange_max_order_frac, 0.235)
        self.assertEqual(cfg.target_asset_frac, 0.48)
        self.assertEqual(cfg.hard_max_asset_frac, 0.495)
        self.assertEqual(cfg.max_gross_frac, 1.44)
        self.assertEqual(cfg.hard_max_gross_frac, 1.48)
        self.assertEqual(cfg.max_positions, 3)

        # Dust guard retains Leg 2 >= min_qty.
        self.assertEqual(bot.apply_dust_remainder_guard(Decimal("1.00"), Decimal("0.99"), Decimal("0.01"), Decimal("0.05")), Decimal("0.95"))
        self.assertEqual(bot.order_clip_cap_usd(1000.0, 0.235), Decimal("235.00"))

        specs = bot.default_perp_specs()
        sym = "BTC-PERP.HYPERLIQUID"
        orders: list[dict] = []

        class _MockClient:
            def __init__(self) -> None:
                self.positions: dict[str, bot.Position] = {}

            def get_account(self) -> float:
                return 1000.0

            def get_positions(self) -> dict[str, bot.Position]:
                return dict(self.positions)

            def get_window(self, _path: str):
                return {"splits": [{"day": "2026-12-30", "open_equity": 1000.0}]}

            def place_order(self, order_req, spec, ref_price, max_order_usd) -> None:
                bot.assert_order_request(order_req, spec, ref_price, max_order_usd)
                orders.append(order_req)
                q = Decimal(order_req["qty"])
                cur = self.positions[sym].qty if sym in self.positions else Decimal("0")
                nxt = cur + q if order_req["side"] == "buy" else cur - q
                if nxt == 0:
                    del self.positions[sym]
                else:
                    self.positions[sym] = bot.Position(sym, nxt, float(ref_price))

        class _MockMarket:
            def __init__(self, px: float, mr: float) -> None:
                self.px, self.mr = px, mr

            def fetch_signals(self, _specs, _cfg, _now, held_symbols=None):
                return {sym: _make_mr_signal(sym, price=self.px, zf=-self.mr, mr_score=self.mr)}

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "bot_state.json"
            t0 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
            st = bot.PersistedState()
            mc = _MockClient()
            # Leg 1 open (<= $235), then +60s Leg 2 add (<= $235) -> total 0.47x.
            bot.plan_and_execute_cycle(mc, _MockMarket(100_000.0, 2.0), specs, st, "abcdef12", "helios", cfg, t0, sp)
            bot.plan_and_execute_cycle(mc, _MockMarket(100_000.0, 2.0), specs, st, "abcdef12", "helios", cfg, t0 + 60.0, sp)
            self.assertEqual(len(orders), 2)
            self.assertEqual(mc.positions[sym].qty, Decimal("0.0047"))
            self.assertLessEqual(float(orders[0]["qty"]) * 100_000.0, 235.0)
            self.assertLessEqual(float(orders[1]["qty"]) * 100_000.0, 235.0)

            # Stop-loss (-2.2%): Leg 1 clipped at <= $235 and latches pending_exits.
            bot.plan_and_execute_cycle(mc, _MockMarket(97_500.0, 0.0), specs, st, "abcdef12", "helios", cfg, t0 + 120.0, sp)
            self.assertEqual(len(orders), 3)
            self.assertIn(sym, st.pending_exits)
            self.assertTrue(st.pending_exits[sym].startswith("stop_loss:"))

            # Reload state and bounce price +30s later: Leg 2 finishes close and sets 4h cooldown.
            reloaded = bot.load_state(sp)
            bot.plan_and_execute_cycle(mc, _MockMarket(101_000.0, 2.0), specs, reloaded, "abcdef12", "helios", cfg, t0 + 150.0, sp)
            self.assertEqual(len(orders), 4)
            self.assertNotIn(sym, mc.positions)
            self.assertNotIn(sym, reloaded.pending_exits)
            self.assertEqual(reloaded.cooldown_until[sym], t0 + 150.0 + 14400.0)

    def test_failed_leg1_exit_latches_blocks_opens_and_retries(self) -> None:
        cfg = bot.BotConfig()
        specs = bot.default_perp_specs()
        sym = "BTC-PERP.HYPERLIQUID"
        other = "ETH-PERP.HYPERLIQUID"
        attempts: list[dict] = []

        class _FlakyClient:
            def __init__(self) -> None:
                self.fail_close = True
                self.positions = {sym: bot.Position(sym, Decimal("0.00200"), 100_000.0)}

            def get_account(self) -> float:
                return 1000.0

            def get_positions(self) -> dict[str, bot.Position]:
                return dict(self.positions)

            def get_window(self, _path: str):
                return {"splits": [{"day": "2026-12-30", "open_equity": 1000.0}]}

            def place_order(self, order_req, spec, ref_price, max_order_usd) -> None:
                bot.assert_order_request(order_req, spec, ref_price, max_order_usd)
                attempts.append(order_req)
                if self.fail_close and order_req["position_effect"] == "close":
                    raise RuntimeError("HTTP 500 temporary error")
                if order_req["position_effect"] == "close":
                    del self.positions[order_req["symbol"]]

        class _Market:
            def __init__(self, btc_px: float) -> None:
                self.btc_px = btc_px

            def fetch_signals(self, _specs, _cfg, _now, held_symbols=None):
                return {
                    sym: _make_mr_signal(sym, price=self.btc_px, zf=-0.5, mr_score=0.0),
                    other: _make_mr_signal(other, price=3000.0, zf=-2.0, mr_score=2.0),
                }

        t0 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
        st = bot.PersistedState(entry_time={sym: t0 - 60.0}, entry_price={sym: 100_000.0})
        mc = _FlakyClient()

        # Cycle 1: stop-loss close fails -> latches pending_exits and skips opening ETH.
        bot.plan_and_execute_cycle(mc, _Market(97_500.0), specs, st, "abcdef12", "helios", cfg, t0)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["symbol"], sym)
        self.assertEqual(attempts[0]["position_effect"], "close")
        self.assertIn(sym, st.pending_exits)
        self.assertTrue(st.pending_exits[sym].startswith("stop_loss:"))

        # Cycle 2 (+30s): price bounces above entry inside min_hold_sec -> retries latched close and clears latch.
        mc.fail_close = False
        bot.plan_and_execute_cycle(mc, _Market(101_000.0), specs, st, "abcdef12", "helios", cfg, t0 + 30.0)
        self.assertEqual(attempts[1]["symbol"], sym)
        self.assertEqual(attempts[1]["position_effect"], "close")
        self.assertNotIn(sym, mc.positions)
        self.assertNotIn(sym, st.pending_exits)
        self.assertEqual(st.cooldown_until[sym], t0 + 30.0 + 14400.0)

    def test_utc_rollover_profit_bank_and_loss_guards(self) -> None:
        cfg = bot.BotConfig()
        t_mid = datetime(2026, 12, 30, 0, 0, 20, tzinfo=timezone.utc).timestamp()
        path, day = bot.build_window_path("helios", t_mid)
        self.assertEqual(day, "2026-12-30")
        self.assertIn("instrument_type=perp", path)
        self.assertIn("from=2026-12-29T00%3A00%3A00Z", path)

        st = bot.PersistedState(
            window_cache_date="2026-12-29",
            window_open_equity=950.0,
            window_fetched_at=t_mid - 10.0,
            window_attempted_at=t_mid - 10.0,
            utc_day_date="2026-12-29",
            utc_day_open_equity=950.0,
        )
        open_eq, day_ret, _ = bot.sync_utc_day_state(st, t_mid, 1000.0, "helios", cfg, lambda _p: {"splits": []})
        self.assertIsNone(st.window_open_equity)
        self.assertEqual(open_eq, 1000.0)
        self.assertEqual(day_ret, 0.0)

        t_m = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc).timestamp()
        t_late = datetime(2026, 12, 30, 20, 5, tzinfo=timezone.utc).timestamp()
        t_next = datetime(2026, 12, 31, 0, 1, tzinfo=timezone.utc).timestamp()

        st_p = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        self.assertEqual(bot.sync_utc_day_state(st_p, t_m, 1052.0, "helios", cfg, None)[2], "utc_day_profit_bank")
        self.assertIsNone(bot.sync_utc_day_state(st_p, t_next, 1052.0, "helios", cfg, None)[2])

        st_late = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        self.assertEqual(bot.sync_utc_day_state(st_late, t_late, 1023.0, "helios", cfg, None)[2], "utc_day_profit_bank")

        st_cd = bot.PersistedState(utc_day_date="2026-12-30", utc_day_open_equity=1000.0)
        self.assertEqual(bot.sync_utc_day_state(st_cd, t_m, 988.0, "helios", cfg, None)[2], "utc_day_loss_cooldown")
        self.assertIsNone(bot.sync_utc_day_state(st_cd, t_m + 14401.0, 988.0, "helios", cfg, None)[2])
        self.assertEqual(bot.sync_utc_day_state(st_cd, t_m + 15000.0, 982.0, "helios", cfg, None)[2], "utc_day_loss_lock")


class EntrypointSeqAndRetryTests(unittest.TestCase):
    def test_root_main_and_seq_floor_persist_before_order(self) -> None:
        root_mod = _load_root_entrypoint()
        with tempfile.TemporaryDirectory() as td:
            bot_dir, out_dir = Path(td) / "bot", Path(td) / "out"
            bot_dir.mkdir()
            raw = b'{"handle": "helios", "order": {"id": 1}, "receipt": {"signature": "sig"}}\n'
            (bot_dir / "PREDICTED.json").write_bytes(raw)
            with patch.dict(os.environ, {"MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out_dir)}):
                self.assertEqual(root_mod.main(), 0)
            self.assertEqual((out_dir / "PREDICTED.json").read_bytes(), raw)

            sp = Path(td) / "bot_state.json"
            bot.save_state(sp, bot.PersistedState(seq=100))
            observed: dict[str, int] = {}

            class _FakeClient:
                def __init__(self, _u: str, _k: str) -> None:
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
                    observed["sent"] = int(order_req["client_order_id"].split(".")[-1])
                    observed["disk"] = bot.load_state(sp).seq

            class _FakeMarket:
                def fetch_signals(self, _specs, _cfg, _now, held_symbols=None):
                    return {"BTC-PERP.HYPERLIQUID": _make_mr_signal(mr_score=2.0)}

            with patch.dict(os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "deadbeef", "ALLOW_PERPS": "1"}, clear=False):
                with patch.object(bot, "PredictedClient", _FakeClient), patch.object(bot, "HyperliquidClient", _FakeMarket):
                    with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                        self.assertEqual(bot.main(["--once", "--state-file", str(sp)]), 0)
            self.assertGreater(observed["sent"], 1_700_000_000)
            self.assertEqual(observed["disk"], observed["sent"])

    def test_post_retries_only_on_429_and_get_retries_5xx(self) -> None:
        calls = {"n": 0}

        def _op429(_req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTPError("https://x", 429, "limit", {"Retry-After": "0.1"}, io.BytesIO(b"lim"))
            return _FakeResponse(b'{"ok": true}')

        c = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_op429)
        self.assertEqual(c.request_json("POST", "/v1/orders", {"a": 1}), {"ok": True})
        self.assertEqual(calls["n"], 2)

        calls["n"] = 0

        def _op500(_req, timeout=0):
            calls["n"] += 1
            raise HTTPError("https://x", 500, "err", {}, io.BytesIO(b"boom"))

        c2 = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_op500)
        with self.assertRaises(RuntimeError):
            c2.request_json("POST", "/v1/orders", {"a": 1})
        self.assertEqual(calls["n"], 1)

        calls["n"] = 0

        def _op_get(_req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise URLError("reset")
            return _FakeResponse(b'{"equity": 100}')

        c3 = bot.PredictedClient("https://x", "secret", sleep_fn=lambda _s: None, opener=_op_get)
        self.assertEqual(c3.get_account(), 100.0)
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
