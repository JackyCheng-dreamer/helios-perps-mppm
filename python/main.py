"""Helios Perps v2: closed-1h 4h-Exhaustion-Turn Mean-Reversion bot for predicted-perps-week-01.

Strategy: C10_mr4h_0.48x_tr22 (Python 3.13, stdlib only).
Trades 10 active Hyperliquid perpetuals on predicted.gg with strict perps-only
enforcement, exact 8-key OpenAPI OrderRequest payloads, mf1.<commit8>.<n> order
tagging, mf1: bind-order cancellation protection, <= 23.5% clip caps, dust-safe
2-leg exit latching, 30s live risk stops/trailing locks, and UTC-day guards.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "predicted-perps-week-01-mppm-bot/2.0"
DEFAULT_API_URL = "https://api.predicted.gg"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_POLL_INTERVAL_SEC = 30
DEFAULT_STATE_FILE = ".bot_state.json"

PERP_SYMBOL_RE = re.compile(r"^([A-Z0-9]{2,12})-PERP\.HYPERLIQUID$")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
CLIENT_ORDER_ID_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
QTY_DECIMAL_RE = re.compile(r"^\d+(\.\d+)?$")

ORDER_REQUEST_KEYS = frozenset({
    "client_order_id",
    "symbol",
    "asset_class",
    "side",
    "type",
    "time_in_force",
    "qty",
    "position_effect",
})

PERP_SPEC_DEFAULTS: dict[str, tuple[str, str]] = {
    "BTC": ("0.00001", "0.00001"),
    "ETH": ("0.0001", "0.0001"),
    "SOL": ("0.01", "0.01"),
    "HYPE": ("0.01", "0.01"),
    "ZEC": ("0.01", "0.01"),
    "NEAR": ("0.1", "0.1"),
    "UNI": ("0.1", "0.1"),
    "ADA": ("1", "1"),
    "DOGE": ("1", "1"),
    "XRP": ("1", "1"),
}

DEFAULT_SYMBOLS: tuple[str, ...] = tuple(f"{c}-PERP.HYPERLIQUID" for c in PERP_SPEC_DEFAULTS)
UNIVERSE: tuple[str, ...] = DEFAULT_SYMBOLS

EXCHANGE_MAX_ORDER_FRAC = 0.235
TARGET_ASSET_FRAC = 0.48
HARD_MAX_ASSET_FRAC = 0.495
MAX_GROSS_FRAC = 1.44
HARD_MAX_GROSS_FRAC = 1.48
MAX_POSITIONS = 3
MIN_HOLD_SEC = 7200.0
MAX_HOLD_SEC = 64800.0


@dataclass(frozen=True)
class PerpSpec:
    symbol: str
    coin: str
    qty_increment: Decimal
    min_qty: Decimal


@dataclass(frozen=True)
class BotConfig:
    entry_zf: float = 1.60
    exit_eq_zf: float = -0.50
    exit_opp_mr: float = -0.20
    min_hold_sec: float = MIN_HOLD_SEC
    max_hold_sec: float = MAX_HOLD_SEC
    max_funding_hourly_against: float = 0.0003
    min_day_ntl_vlm: float = 3_000_000.0
    max_spread_bps: float = 35.0
    exchange_max_order_frac: float = EXCHANGE_MAX_ORDER_FRAC
    target_asset_frac: float = TARGET_ASSET_FRAC
    hard_max_asset_frac: float = HARD_MAX_ASSET_FRAC
    max_gross_frac: float = MAX_GROSS_FRAC
    hard_max_gross_frac: float = HARD_MAX_GROSS_FRAC
    max_positions: int = MAX_POSITIONS
    tranche_spacing_sec: float = 60.0
    min_rebalance_frac: float = 0.02
    stop_loss_pct: float = 0.022
    stop_loss_cooldown_sec: float = 14400.0
    exit_cooldown_sec: float = 14400.0
    trailing_activate_pct: float = 0.022
    trailing_giveback_pct: float = 0.0070
    trailing_floor_pct: float = 0.0040
    drawdown_throttle_pct: float = 0.018
    max_drawdown_halt: float = 0.035
    utc_profit_bank_anytime: float = 0.052
    utc_profit_bank_late_hour: int = 20
    utc_profit_bank_late_ret: float = 0.023
    utc_loss_cooldown_ret: float = -0.012
    utc_loss_cooldown_sec: float = 14400.0
    utc_loss_lock_ret: float = -0.018
    window_cache_sec: float = 300.0
    window_retry_backoff_sec: float = 120.0
    candle_hours: int = 32
    candle_interval: str = "1h"


@dataclass
class Position:
    symbol: str
    qty: Decimal
    avg_entry_price: float = 0.0


@dataclass(frozen=True)
class MrSignal:
    symbol: str
    price: float
    rf: float
    zf: float
    r1: float
    sh: float
    turn_intact: bool
    mr_score: float
    funding_hourly: float
    day_ntl_vlm: float
    spread_bps: float = 0.0
    has_candles: bool = True


@dataclass(frozen=True)
class PositionDecision:
    action: str  # "hold" | "exit" | "rebalance"
    reason: str
    target_frac: float = 0.0
    is_full_exit_target: bool = False


@dataclass
class PersistedState:
    seq: int = 0
    peak_equity: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    utc_day_date: str = ""
    utc_day_open_equity: float = 0.0
    utc_day_locked: bool = False
    utc_day_lock_reason: str = ""
    utc_day_loss_cooldown_triggered: bool = False
    utc_day_loss_cooldown_until: float = 0.0
    window_cache_date: str = ""
    window_open_equity: float | None = None
    window_fetched_at: float = 0.0
    window_attempted_at: float = 0.0
    entry_time: dict[str, float] = field(default_factory=dict)
    entry_price: dict[str, float] = field(default_factory=dict)
    peak_ret: dict[str, float] = field(default_factory=dict)
    tranche_count: dict[str, int] = field(default_factory=dict)
    last_entry_at: dict[str, float] = field(default_factory=dict)
    cooldown_until: dict[str, float] = field(default_factory=dict)
    pending_exits: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PersistedState:
        def _map(key: str, cast: Callable[[Any], Any], ok: Callable[[Any], bool] = lambda _: True) -> dict[str, Any]:
            src = raw.get(key)
            if not isinstance(src, dict):
                return {}
            out: dict[str, Any] = {}
            for k, v in src.items():
                try:
                    cv = cast(v)
                except (TypeError, ValueError):
                    continue
                if ok(cv):
                    out[str(k)] = cv
            return out

        win_raw = raw.get("window_open_equity")
        win_eq: float | None = None
        if win_raw is not None:
            try:
                parsed = float(win_raw)
                win_eq = parsed if math.isfinite(parsed) and parsed > 0.0 else None
            except (TypeError, ValueError):
                win_eq = None

        cd_key = "cooldown_until" if isinstance(raw.get("cooldown_until"), dict) else "stop_loss_cooldown_until"
        return cls(
            seq=max(0, int(raw.get("seq") or 0)),
            peak_equity=max(0.0, float(raw.get("peak_equity") or 0.0)),
            halted=bool(raw.get("halted", False)),
            halt_reason=str(raw.get("halt_reason") or ""),
            utc_day_date=str(raw.get("utc_day_date") or ""),
            utc_day_open_equity=max(0.0, float(raw.get("utc_day_open_equity") or 0.0)),
            utc_day_locked=bool(raw.get("utc_day_locked", False)),
            utc_day_lock_reason=str(raw.get("utc_day_lock_reason") or ""),
            utc_day_loss_cooldown_triggered=bool(raw.get("utc_day_loss_cooldown_triggered", False)),
            utc_day_loss_cooldown_until=max(0.0, float(raw.get("utc_day_loss_cooldown_until") or 0.0)),
            window_cache_date=str(raw.get("window_cache_date") or ""),
            window_open_equity=win_eq,
            window_fetched_at=max(0.0, float(raw.get("window_fetched_at") or 0.0)),
            window_attempted_at=max(0.0, float(raw.get("window_attempted_at") or 0.0)),
            entry_time=_map("entry_time", float, math.isfinite),
            entry_price=_map("entry_price", float, math.isfinite),
            peak_ret=_map("peak_ret", float, math.isfinite),
            tranche_count=_map("tranche_count", int),
            last_entry_at=_map("last_entry_at", float, math.isfinite),
            cooldown_until=_map(cd_key, float, math.isfinite),
            pending_exits={str(k): v for k, v in (raw.get("pending_exits") or {}).items() if isinstance(v, str)}
            if isinstance(raw.get("pending_exits"), dict)
            else {},
        )


def install_signal_handlers() -> None:
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


def load_state(path: Path) -> PersistedState:
    if not path.exists():
        return PersistedState()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"warning: state load failed ({path}): {exc}; starting fresh", file=sys.stderr)
        return PersistedState()
    return PersistedState.from_dict(doc) if isinstance(doc, dict) else PersistedState()


def save_state(path: Path, state: PersistedState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state.to_dict(), sort_keys=True, indent=2).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".state-", suffix=".tmp", delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def is_allowed_perp_symbol(symbol: str) -> bool:
    return isinstance(symbol, str) and PERP_SYMBOL_RE.fullmatch(symbol) is not None


def is_bind_order_id(client_order_id: str) -> bool:
    return isinstance(client_order_id, str) and client_order_id.strip().lower().startswith("mf1:")


def extract_perp_coin(symbol: str) -> str:
    match = PERP_SYMBOL_RE.fullmatch(symbol)
    if match is None:
        raise ValueError(f"Disallowed non-perp symbol: {symbol!r}")
    return match.group(1)


def default_perp_specs() -> dict[str, PerpSpec]:
    return {
        f"{coin}-PERP.HYPERLIQUID": PerpSpec(f"{coin}-PERP.HYPERLIQUID", coin, Decimal(inc), Decimal(mn))
        for coin, (inc, mn) in PERP_SPEC_DEFAULTS.items()
    }


def parse_bool_env(raw: str, default: bool = True) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in {"1", "true", "yes", "y", "on"}:
        return True
    if cleaned in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for ALLOW_PERPS: {raw!r}")


def format_decimal_exact(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError(f"Non-finite decimal: {value!r}")
    fixed = format(value, "f")
    if "." in fixed:
        fixed = fixed.rstrip("0").rstrip(".")
    return "0" if fixed in {"", "-0"} else fixed


def to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def floor_usd(value: float | Decimal) -> Decimal:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite() or dec <= 0:
        return Decimal("0")
    return dec.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)


def order_clip_cap_usd(equity: float, frac: float) -> Decimal:
    return floor_usd(Decimal(str(equity)) * Decimal(str(frac)))


def floor_to_step(qty: Decimal, qty_increment: Decimal) -> Decimal:
    if not qty.is_finite() or not qty_increment.is_finite() or qty_increment <= 0 or qty <= 0:
        return Decimal("0")
    return (qty / qty_increment).to_integral_value(rounding=ROUND_FLOOR) * qty_increment


def cap_qty_to_order_usd(
    qty: Decimal, price: Decimal, max_order_usd: Decimal, qty_increment: Decimal, min_qty: Decimal
) -> Decimal:
    if min(qty, price, max_order_usd, qty_increment, min_qty) <= 0:
        return Decimal("0")
    capped = min(floor_to_step(qty, qty_increment), floor_to_step(max_order_usd / price, qty_increment))
    while capped > 0 and capped * price > max_order_usd:
        capped -= qty_increment
    return capped if capped >= min_qty else Decimal("0")


def apply_dust_remainder_guard(
    abs_pos_qty: Decimal, clipped_qty: Decimal, qty_increment: Decimal, min_qty: Decimal
) -> Decimal:
    """Keep Leg 2 >= min_qty when a close order is clipped below full position size."""
    if clipped_qty <= 0 or clipped_qty >= abs_pos_qty:
        return clipped_qty
    remainder = abs_pos_qty - clipped_qty
    if 0 < remainder < min_qty:
        step_downs = ((min_qty - remainder) / qty_increment).to_integral_value(rounding=ROUND_CEILING)
        adjusted = clipped_qty - step_downs * qty_increment
        return adjusted if adjusted >= min_qty else Decimal("0")
    return clipped_qty


def next_client_order_id(state: PersistedState, commit8: str) -> str:
    if not COMMIT8_RE.fullmatch(commit8):
        raise ValueError(f"commit8 must be 8 lowercase hex chars, got {commit8!r}")
    state.seq += 1
    cid = f"mf1.{commit8}.{state.seq}"
    if len(cid) > 64 or not CLIENT_ORDER_ID_RE.fullmatch(cid):
        raise ValueError(f"Invalid client_order_id generated: {cid!r}")
    return cid


def build_order_request(
    client_order_id: str, symbol: str, side: str, qty: Decimal, position_effect: str
) -> dict[str, str]:
    return {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": TIME_IN_FORCE,
        "qty": format_decimal_exact(qty),
        "position_effect": position_effect,
    }


def assert_order_request(
    req: dict[str, Any],
    spec: PerpSpec | None = None,
    ref_price: Decimal | None = None,
    max_order_usd: Decimal | None = None,
) -> None:
    keys = frozenset(req.keys())
    if keys != ORDER_REQUEST_KEYS:
        raise ValueError(
            f"OrderRequest keys mismatch (extra={sorted(keys - ORDER_REQUEST_KEYS)}, "
            f"missing={sorted(ORDER_REQUEST_KEYS - keys)})"
        )
    cid = req["client_order_id"]
    if not isinstance(cid, str) or len(cid) > 64 or not CLIENT_ORDER_ID_RE.fullmatch(cid):
        raise ValueError(f"Invalid client_order_id: {cid!r}")
    symbol = req["symbol"]
    if not isinstance(symbol, str) or not is_allowed_perp_symbol(symbol):
        raise ValueError(f"Rejected non-perp order symbol: {symbol!r}")
    if req["asset_class"] != ASSET_CLASS or req["type"] != "market" or req["time_in_force"] != TIME_IN_FORCE:
        raise ValueError(f"Invalid order constants for {symbol}")
    if req["side"] not in ("buy", "sell") or req["position_effect"] not in ("open", "close"):
        raise ValueError(f"Invalid side/position_effect: {req['side']!r}/{req['position_effect']!r}")
    qty_raw = req["qty"]
    if not isinstance(qty_raw, str) or QTY_DECIMAL_RE.fullmatch(qty_raw) is None:
        raise ValueError(f"qty must be a positive decimal string, got {qty_raw!r}")
    qty_dec = Decimal(qty_raw)
    if not qty_dec.is_finite() or qty_dec <= 0:
        raise ValueError(f"qty must be > 0, got {qty_raw!r}")
    if spec is not None and (qty_dec < spec.min_qty or (qty_dec % spec.qty_increment) != 0):
        raise ValueError(f"qty {qty_dec} invalid for {symbol} (inc={spec.qty_increment}, min={spec.min_qty})")
    if ref_price is not None and max_order_usd is not None:
        if ref_price <= 0 or max_order_usd <= 0 or qty_dec * ref_price > max_order_usd:
            raise ValueError(f"order notional {qty_dec * ref_price} exceeds clip cap {max_order_usd}")


def filter_closed_1h_candles(rows: Any, now_ms: int) -> list[float]:
    if not isinstance(rows, list):
        return []
    parsed: dict[int, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ts, close = int(row["t"]), float(row["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if ts > 0 and math.isfinite(close) and close > 0.0:
            parsed[ts] = close
    if not parsed:
        return []
    ordered = sorted(parsed.items())
    current_hour_open_ms = (now_ms // 3_600_000) * 3_600_000
    while ordered and ordered[-1][0] >= current_hour_open_ms:
        ordered.pop()
    return [close for _, close in ordered]


def compute_mr4h_signal(
    symbol: str,
    closed_closes: list[float],
    live_mid: float,
    cfg: BotConfig,
    funding_hourly: float = 0.0,
    day_ntl_vlm: float = 0.0,
    spread_bps: float = 0.0,
) -> MrSignal | None:
    if len(closed_closes) < 25 or any((not math.isfinite(x) or x <= 0.0) for x in closed_closes):
        return None
    if not (math.isfinite(live_mid) and live_mid > 0.0):
        return None
    c = closed_closes
    rets = [math.log(c[i] / c[i - 1]) for i in range(len(c) - 24, len(c))]
    mean_r = sum(rets) / len(rets)
    sh = max(0.0015, math.sqrt(sum((x - mean_r) ** 2 for x in rets) / len(rets)))
    rf = c[-1] / c[-5] - 1.0
    zf = rf / (sh * 2.0)
    r1 = c[-1] / c[-2] - 1.0
    turn_intact = ((live_mid / c[-2] - 1.0) * zf) < 0.0
    mr_score = -zf if (abs(zf) >= cfg.entry_zf and (zf * r1) < 0.0 and turn_intact) else 0.0
    if not (math.isfinite(zf) and math.isfinite(mr_score)):
        return None
    return MrSignal(
        symbol=symbol,
        price=live_mid,
        rf=rf,
        zf=zf,
        r1=r1,
        sh=sh,
        turn_intact=turn_intact,
        mr_score=mr_score,
        funding_hourly=funding_hourly,
        day_ntl_vlm=day_ntl_vlm,
        spread_bps=spread_bps,
        has_candles=True,
    )


def compute_target_asset_frac(drawdown: float, cfg: BotConfig) -> float:
    if drawdown >= cfg.max_drawdown_halt:
        return 0.0
    base = min(cfg.target_asset_frac, cfg.hard_max_asset_frac)
    if drawdown >= cfg.drawdown_throttle_pct:
        span = max(1e-6, cfg.max_drawdown_halt - cfg.drawdown_throttle_pct)
        progress = min(1.0, (drawdown - cfg.drawdown_throttle_pct) / span)
        base *= max(0.35, 1.0 - 0.65 * progress)
    return base


def funding_blocks_direction(funding_hourly: float, side_sign: int, cfg: BotConfig) -> bool:
    return (side_sign > 0 and funding_hourly > cfg.max_funding_hourly_against) or (
        side_sign < 0 and funding_hourly < -cfg.max_funding_hourly_against
    )


def format_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_window_path(handle: str, now_ts: float) -> tuple[str, str]:
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc).replace(microsecond=0)
    today_utc = now_dt.strftime("%Y-%m-%d")
    day_start = datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=timezone.utc)
    from_dt = (day_start - timedelta(days=1)) if (now_dt - day_start).total_seconds() < 60.0 else day_start
    to_dt = now_dt if now_dt > from_dt else (from_dt + timedelta(seconds=60))
    query = urlencode({"class": ASSET_CLASS, "instrument_type": "perp", "from": format_rfc3339(from_dt), "to": format_rfc3339(to_dt)})
    return f"/v1/agents/{quote(handle, safe='')}/window?{query}", today_utc


def parse_window_open_equity(doc: Any, today_utc: str) -> float | None:
    splits = doc.get("splits") if isinstance(doc, dict) else None
    if not isinstance(splits, list):
        return None
    for item in splits:
        if isinstance(item, dict) and str(item.get("day") or "")[:10] == today_utc:
            try:
                val = float(item.get("open_equity"))
            except (TypeError, ValueError):
                return None
            return val if math.isfinite(val) and val > 0.0 else None
    return None


def sync_utc_day_state(
    state: PersistedState,
    now_ts: float,
    equity: float,
    handle: str,
    cfg: BotConfig,
    fetch_window: Callable[[str], Any] | None,
) -> tuple[float, float, str | None]:
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    today_utc = now_dt.strftime("%Y-%m-%d")

    if state.window_cache_date != today_utc:
        state.window_open_equity = None
        state.window_fetched_at = 0.0
        state.window_attempted_at = 0.0
        state.window_cache_date = today_utc

    if state.utc_day_date != today_utc:
        state.utc_day_date = today_utc
        state.utc_day_open_equity = 0.0
        state.utc_day_locked = False
        state.utc_day_lock_reason = ""
        state.utc_day_loss_cooldown_triggered = False
        state.utc_day_loss_cooldown_until = 0.0

    need_fetch = (
        handle
        and fetch_window is not None
        and (state.window_open_equity is None or (now_ts - state.window_fetched_at) >= cfg.window_cache_sec)
        and (state.window_attempted_at <= 0.0 or (now_ts - state.window_attempted_at) >= cfg.window_retry_backoff_sec)
    )
    if need_fetch:
        path, _ = build_window_path(handle, now_ts)
        state.window_attempted_at = now_ts
        try:
            parsed_open = parse_window_open_equity(fetch_window(path), today_utc)
            if parsed_open is not None:
                state.window_open_equity = parsed_open
                state.window_fetched_at = now_ts
                state.utc_day_open_equity = parsed_open
            else:
                print(f"warning: /window missing split open_equity for {today_utc}", file=sys.stderr)
        except Exception as exc:
            print(f"warning: /window fetch failed: {exc}", file=sys.stderr)

    if state.window_open_equity is not None and state.window_open_equity > 0.0:
        open_eq = state.window_open_equity
    elif state.utc_day_open_equity > 0.0:
        open_eq = state.utc_day_open_equity
    else:
        open_eq = equity
        state.utc_day_open_equity = equity

    day_ret = (equity - open_eq) / open_eq if open_eq > 0.0 else 0.0
    if not state.utc_day_locked:
        if day_ret >= cfg.utc_profit_bank_anytime or (
            now_dt.hour >= cfg.utc_profit_bank_late_hour and day_ret >= cfg.utc_profit_bank_late_ret
        ):
            state.utc_day_locked, state.utc_day_lock_reason = True, "utc_day_profit_bank"
        elif day_ret <= cfg.utc_loss_lock_ret:
            state.utc_day_locked, state.utc_day_lock_reason = True, "utc_day_loss_lock"
        elif not state.utc_day_loss_cooldown_triggered and day_ret <= cfg.utc_loss_cooldown_ret:
            state.utc_day_loss_cooldown_triggered = True
            state.utc_day_loss_cooldown_until = now_ts + cfg.utc_loss_cooldown_sec

    if state.halted:
        return open_eq, day_ret, state.halt_reason or "circuit_breaker_halt"
    if state.utc_day_locked:
        return open_eq, day_ret, state.utc_day_lock_reason or "utc_day_profit_bank"
    if now_ts < state.utc_day_loss_cooldown_until:
        return open_eq, day_ret, "utc_day_loss_cooldown"
    return open_eq, day_ret, None


def evaluate_held_position(
    pos: Position,
    signal_obj: MrSignal,
    state: PersistedState,
    now_ts: float,
    drawdown: float,
    global_exit_reason: str | None,
    cfg: BotConfig,
) -> PositionDecision:
    sym = pos.symbol
    pos_sign = 1 if pos.qty > 0 else -1
    entry_px = pos.avg_entry_price if pos.avg_entry_price > 0 else state.entry_price.get(sym, signal_obj.price)
    if entry_px > 0:
        state.entry_price.setdefault(sym, entry_px)
        unrealized_ret = pos_sign * ((signal_obj.price - entry_px) / entry_px)
    else:
        unrealized_ret = 0.0

    peak = max(state.peak_ret.get(sym, unrealized_ret), unrealized_ret)
    state.peak_ret[sym] = peak
    hold_sec = max(0.0, now_ts - state.entry_time.setdefault(sym, now_ts))

    if global_exit_reason is not None:
        return PositionDecision("exit", global_exit_reason, 0.0, True)
    if latched := state.pending_exits.get(sym):
        return PositionDecision("exit", latched, 0.0, True)
    if unrealized_ret <= -cfg.stop_loss_pct:
        return PositionDecision("exit", f"stop_loss:{unrealized_ret:.4f}", 0.0, True)
    if peak >= cfg.trailing_activate_pct and unrealized_ret <= max(cfg.trailing_floor_pct, peak - cfg.trailing_giveback_pct):
        return PositionDecision("exit", f"trailing_profit_lock:peak={peak:.4f},ret={unrealized_ret:.4f}", 0.0, True)
    if hold_sec >= cfg.max_hold_sec:
        return PositionDecision("exit", f"max_hold:{int(hold_sec)}s", 0.0, True)
    if not signal_obj.has_candles:
        return PositionDecision("hold", "no_candles_hold", 0.0, False)

    past_eq = (pos_sign * (-signal_obj.zf)) < cfg.exit_eq_zf
    opp_turn = (pos_sign * signal_obj.mr_score) < cfg.exit_opp_mr
    if past_eq or opp_turn:
        if hold_sec < cfg.min_hold_sec:
            return PositionDecision("hold", "min_hold_suppress_mr_exit", 0.0, False)
        reason = f"mr_equilibrium_exit:zf={signal_obj.zf:.2f}" if past_eq else f"mr_opposite_turn:mr={signal_obj.mr_score:.2f}"
        return PositionDecision("exit", reason, 0.0, True)

    return PositionDecision("rebalance", "mr_hold", compute_target_asset_frac(drawdown, cfg), False)


def can_add_same_side(
    sym: str,
    side_sign: int,
    signal_obj: MrSignal,
    decision: PositionDecision,
    state: PersistedState,
    kept_held_count: int,
    now_ts: float,
    cfg: BotConfig,
) -> bool:
    return not (
        not signal_obj.has_candles
        or sym in state.pending_exits
        or now_ts < state.cooldown_until.get(sym, 0.0)
        or kept_held_count > cfg.max_positions
        or decision.reason == "min_hold_suppress_mr_exit"
        or (side_sign * signal_obj.mr_score) < cfg.entry_zf
        or funding_blocks_direction(signal_obj.funding_hourly, side_sign, cfg)
        or (now_ts - state.last_entry_at.get(sym, 0.0)) < cfg.tranche_spacing_sec
    )


class PredictedClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout_sec: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        opener: Callable[..., Any] = urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout_sec = timeout_sec
        self._sleep = sleep_fn
        self._opener = opener

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self._api_key}",
        }

    def _retry_delay(self, exc: HTTPError, attempt: int) -> float:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                return min(15.0, max(0.5, float(retry_after.strip())))
            except ValueError:
                pass
        return min(8.0, 0.5 * (2**attempt))

    def request_json(self, method: str, path: str, payload: dict[str, Any] | None = None, max_attempts: int = 3) -> Any:
        url = f"{self.base_url}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        method_up = method.upper()
        for attempt in range(max_attempts):
            req = Request(url, data=data, method=method_up, headers=self._headers())
            try:
                with self._opener(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except HTTPError as exc:
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    body = ""
                retryable = (exc.code == 429) or (method_up == "GET" and 500 <= exc.code < 600)
                if retryable and attempt + 1 < max_attempts:
                    self._sleep(self._retry_delay(exc, attempt))
                    continue
                raise RuntimeError(f"HTTP {exc.code} {method_up} {path}: {body}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                if method_up == "GET" and attempt + 1 < max_attempts:
                    self._sleep(min(8.0, 0.5 * (2**attempt)))
                    continue
                raise RuntimeError(f"{method_up} {path} network error: {exc}") from exc
        raise RuntimeError(f"{method_up} {path} exhausted retries")

    def get_account(self) -> float:
        doc = self.request_json("GET", "/v1/account")
        eq = float(doc.get("equity") or 0.0) if isinstance(doc, dict) else 0.0
        if not math.isfinite(eq) or eq <= 0.0:
            raise RuntimeError("Account equity unavailable or non-positive")
        return eq

    def get_positions(self) -> dict[str, Position]:
        doc = self.request_json("GET", "/v1/positions")
        out: dict[str, Position] = {}
        for item in doc.get("items", []) if isinstance(doc, dict) else []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "")
            qty = to_decimal(item.get("qty"))
            if not sym or qty is None or qty == 0:
                continue
            if qty > 0 and str(item.get("side") or "").lower() == "short":
                qty = -qty
            avg_raw = item.get("avg_cost") if item.get("avg_cost") is not None else item.get("avg_entry_price")
            try:
                avg_px = float(avg_raw) if avg_raw is not None else 0.0
            except (TypeError, ValueError):
                avg_px = 0.0
            out[sym] = Position(sym, qty, avg_px if math.isfinite(avg_px) and avg_px >= 0.0 else 0.0)
        return out

    def load_perp_specs(self, fallback: dict[str, PerpSpec]) -> dict[str, PerpSpec]:
        specs = dict(fallback)
        try:
            doc = self.request_json("GET", "/v1/instruments?asset_class=crypto&limit=500")
        except Exception as exc:
            print(f"warning: /v1/instruments load failed, using defaults: {exc}", file=sys.stderr)
            return specs
        items = doc.get("items", []) if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "")
            if sym not in fallback or not is_allowed_perp_symbol(sym):
                continue
            if str(item.get("instrument_type") or "perp").lower() != "perp":
                continue
            inc = to_decimal(item.get("qty_increment") or item.get("step_size"))
            min_q = to_decimal(item.get("min_qty") or item.get("min_order_qty"))
            if inc is not None and inc > 0 and min_q is not None and min_q > 0:
                specs[sym] = PerpSpec(sym, extract_perp_coin(sym), inc, min_q)
        return specs

    def get_window(self, path: str) -> Any:
        return self.request_json("GET", path)

    def place_order(self, order_req: dict[str, Any], spec: PerpSpec, ref_price: Decimal, max_order_usd: Decimal) -> Any:
        assert_order_request(order_req, spec=spec, ref_price=ref_price, max_order_usd=max_order_usd)
        return self.request_json("POST", "/v1/orders", payload=order_req)

    def cancel_order(self, order_id: str, client_order_id: str = "") -> Any:
        if is_bind_order_id(client_order_id) or is_bind_order_id(order_id):
            raise ValueError(f"Refusing to cancel protected mf1: bind order ({client_order_id or order_id})")
        return self.request_json("DELETE", f"/v1/orders/{quote(order_id, safe='')}")


class HyperliquidClient:
    def __init__(self, url: str = HYPERLIQUID_INFO_URL, timeout_sec: float = 15.0) -> None:
        self.url = url
        self.timeout_sec = timeout_sec

    def _post(self, body: dict[str, Any]) -> Any:
        req = Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        with urlopen(req, timeout=self.timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_meta_and_ctxs(self) -> dict[str, tuple[float, float]]:
        doc = self._post({"type": "metaAndAssetCtxs"})
        if not isinstance(doc, list) or len(doc) < 2 or not isinstance(doc[0], dict) or not isinstance(doc[1], list):
            return {}
        out: dict[str, tuple[float, float]] = {}
        for info, ctx in zip(doc[0].get("universe", []), doc[1]):
            if not isinstance(info, dict) or not isinstance(ctx, dict) or not info.get("name"):
                continue
            try:
                funding, vlm = float(ctx.get("funding") or 0.0), float(ctx.get("dayNtlVlm") or 0.0)
            except (TypeError, ValueError):
                continue
            if math.isfinite(funding) and math.isfinite(vlm):
                out[str(info["name"])] = (funding, vlm)
        return out

    def fetch_book_stats(self, coin: str) -> tuple[float, float] | None:
        doc = self._post({"type": "l2Book", "coin": coin})
        levels = doc.get("levels") if isinstance(doc, dict) else None
        if not isinstance(levels, list) or len(levels) < 2 or not levels[0] or not levels[1]:
            return None
        try:
            bid, ask = float(levels[0][0]["px"]), float(levels[1][0]["px"])
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
            return None
        mid = 0.5 * (bid + ask)
        return mid, ((ask - bid) / mid) * 10_000.0 if mid > 0 else 0.0

    def fetch_closed_1h_candles(self, coin: str, hours: int, now_ms: int) -> list[float]:
        doc = self._post({
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "1h", "startTime": now_ms - hours * 3_600_000, "endTime": now_ms},
        })
        return filter_closed_1h_candles(doc, now_ms)

    def fetch_signals(
        self, specs: dict[str, PerpSpec], cfg: BotConfig, now_ts: float, held_symbols: set[str] | None = None
    ) -> dict[str, MrSignal]:
        held = held_symbols or set()
        meta_ctxs = self.fetch_meta_and_ctxs()
        now_ms = int(now_ts * 1000)
        signals: dict[str, MrSignal] = {}
        for sym, spec in specs.items():
            is_held = sym in held
            funding, vlm = meta_ctxs.get(spec.coin, (0.0, 0.0))
            if not is_held and vlm < cfg.min_day_ntl_vlm:
                continue
            try:
                book = self.fetch_book_stats(spec.coin)
            except Exception as exc:
                print(f"warning: l2Book failed for {sym}: {exc}", file=sys.stderr)
                continue
            if book is None:
                continue
            mid, spread_bps = book
            if not is_held and spread_bps > cfg.max_spread_bps:
                continue
            closed: list[float] = []
            try:
                closed = self.fetch_closed_1h_candles(spec.coin, cfg.candle_hours, now_ms)
            except Exception as exc:
                print(f"warning: 1h candles failed for {sym}: {exc}", file=sys.stderr)
            sig = compute_mr4h_signal(sym, closed, mid, cfg, funding, vlm, spread_bps)
            if sig is not None:
                signals[sym] = sig
            elif is_held:
                signals[sym] = MrSignal(sym, mid, 0.0, 0.0, 0.0, 0.0015, False, 0.0, funding, vlm, spread_bps, False)
        return signals


def clear_position_metadata(state: PersistedState, sym: str, exit_reason: str, now_ts: float, cfg: BotConfig) -> None:
    latched = state.pending_exits.pop(sym, "")
    effective_reason = exit_reason or latched
    if effective_reason:
        cooldown = cfg.stop_loss_cooldown_sec if effective_reason.startswith("stop_loss") else cfg.exit_cooldown_sec
        state.cooldown_until[sym] = now_ts + cooldown
    for mapping in (state.entry_time, state.entry_price, state.peak_ret, state.tranche_count, state.last_entry_at):
        mapping.pop(sym, None)


def plan_and_execute_cycle(
    client: PredictedClient,
    market: HyperliquidClient,
    specs: dict[str, PerpSpec],
    state: PersistedState,
    commit8: str,
    handle: str,
    cfg: BotConfig,
    now_ts: float | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    equity = client.get_account()
    positions = client.get_positions()
    state.peak_equity = max(state.peak_equity, equity)
    drawdown = (state.peak_equity - equity) / state.peak_equity if state.peak_equity > 0 else 0.0
    if drawdown >= cfg.max_drawdown_halt and not state.halted:
        state.halted, state.halt_reason = True, "circuit_breaker_halt"

    open_eq, day_ret, global_exit_reason = sync_utc_day_state(state, now, equity, handle, cfg, client.get_window)
    held = {sym: pos for sym, pos in positions.items() if is_allowed_perp_symbol(sym) and pos.qty != 0}
    tracked = (
        set(state.entry_time) | set(state.entry_price) | set(state.peak_ret)
        | set(state.pending_exits) | set(state.tranche_count) | set(state.last_entry_at)
    )
    for sym in tracked - set(held):
        clear_position_metadata(state, sym, "", now, cfg)
    for sym in [k for k, v in state.cooldown_until.items() if v <= now]:
        state.cooldown_until.pop(sym, None)

    signals = market.fetch_signals(specs, cfg, now, held_symbols=set(held))
    max_order_usd = order_clip_cap_usd(equity, cfg.exchange_max_order_frac)
    orders_sent = 0
    refused = 0

    def _submit(sym: str, side: str, qty: Decimal, effect: str, px: float) -> bool:
        nonlocal orders_sent, refused
        req = build_order_request(next_client_order_id(state, commit8), sym, side, qty, effect)
        if state_path is not None:
            save_state(state_path, state)
        try:
            client.place_order(req, spec=specs[sym], ref_price=Decimal(str(px)), max_order_usd=max_order_usd)
            orders_sent += 1
            return True
        except Exception as exc:
            refused += 1
            print(f"warning: order refused {sym} {side} {effect} {qty}: {exc}", file=sys.stderr)
            return False

    held_decisions: dict[str, PositionDecision] = {}
    kept_held: set[str] = set()
    committed_gross = 0.0
    close_failed = False
    for sym, pos in held.items():
        sig = signals.get(sym)
        if sig is None:
            kept_held.add(sym)
            committed_gross += (abs(float(pos.qty)) * pos.avg_entry_price / equity) if pos.avg_entry_price > 0 else 0.0
            continue
        decision = evaluate_held_position(pos, sig, state, now, drawdown, global_exit_reason, cfg)
        held_decisions[sym] = decision
        pos_frac = abs(float(pos.qty)) * sig.price / equity
        if decision.is_full_exit_target:
            spec, abs_qty, px_dec = specs[sym], abs(pos.qty), Decimal(str(sig.price))
            clipped = cap_qty_to_order_usd(abs_qty, px_dec, max_order_usd, spec.qty_increment, spec.min_qty)
            clipped = apply_dust_remainder_guard(abs_qty, clipped, spec.qty_increment, spec.min_qty)
            if clipped <= 0:
                kept_held.add(sym)
                committed_gross += pos_frac
                continue
            if _submit(sym, "sell" if pos.qty > 0 else "buy", clipped, "close", sig.price):
                if clipped >= abs_qty:
                    clear_position_metadata(state, sym, decision.reason, now, cfg)
                else:
                    state.pending_exits[sym] = decision.reason
                    kept_held.add(sym)
                    committed_gross += float(abs_qty - clipped) * sig.price / equity
            else:
                state.pending_exits.setdefault(sym, decision.reason)
                close_failed = True
                kept_held.add(sym)
                committed_gross += pos_frac
        else:
            kept_held.add(sym)
            committed_gross += pos_frac

    for sym, pos in held.items():
        decision, sig = held_decisions.get(sym), signals.get(sym)
        if not decision or not sig or not sig.has_candles or decision.is_full_exit_target or decision.action != "rebalance":
            continue
        spec, side_sign, px_dec = specs[sym], (1 if pos.qty > 0 else -1), Decimal(str(sig.price))
        cur_frac = abs(float(pos.qty)) * sig.price / equity
        delta_frac = decision.target_frac - cur_frac
        if cur_frac > cfg.hard_max_asset_frac:
            trim_qty = min(abs(pos.qty), Decimal(str((cur_frac - decision.target_frac) * equity)) / px_dec)
            clipped = cap_qty_to_order_usd(trim_qty, px_dec, max_order_usd, spec.qty_increment, spec.min_qty)
            clipped = apply_dust_remainder_guard(abs(pos.qty), clipped, spec.qty_increment, spec.min_qty)
            if clipped > 0 and _submit(sym, "sell" if side_sign > 0 else "buy", clipped, "close", sig.price):
                committed_gross = max(0.0, committed_gross - float(clipped) * sig.price / equity)
                if clipped >= abs(pos.qty):
                    clear_position_metadata(state, sym, "trim_full_close", now, cfg)
                    kept_held.discard(sym)
        elif delta_frac >= cfg.min_rebalance_frac and can_add_same_side(sym, side_sign, sig, decision, state, len(kept_held), now, cfg):
            headroom = max(0.0, min(cfg.max_gross_frac - committed_gross, cfg.hard_max_gross_frac - committed_gross, cfg.hard_max_asset_frac - cur_frac))
            add_frac = min(delta_frac, headroom, cfg.exchange_max_order_frac)
            if add_frac < cfg.min_rebalance_frac:
                continue
            clipped = cap_qty_to_order_usd(Decimal(str(add_frac * equity)) / px_dec, px_dec, max_order_usd, spec.qty_increment, spec.min_qty)
            if clipped > 0 and _submit(sym, "buy" if side_sign > 0 else "sell", clipped, "open", sig.price):
                state.tranche_count[sym] = state.tranche_count.get(sym, 1) + 1
                state.last_entry_at[sym] = now
                committed_gross += float(clipped) * sig.price / equity

    if global_exit_reason is None and not close_failed and len(kept_held) < cfg.max_positions:
        candidates: list[tuple[float, int, MrSignal]] = []
        for sym, sig in signals.items():
            if (
                not sig.has_candles or sig.day_ntl_vlm < cfg.min_day_ntl_vlm or sig.spread_bps > cfg.max_spread_bps
                or sym in kept_held or sym in held or sym in state.pending_exits
                or now < state.cooldown_until.get(sym, 0.0) or sig.mr_score == 0.0
            ):
                continue
            side_sign = 1 if sig.mr_score > 0 else -1
            if not funding_blocks_direction(sig.funding_hourly, side_sign, cfg):
                candidates.append((abs(sig.mr_score), side_sign, sig))
        candidates.sort(key=lambda row: row[0], reverse=True)
        for _, side_sign, sig in candidates:
            if len(kept_held) >= cfg.max_positions:
                break
            headroom = max(0.0, min(cfg.max_gross_frac - committed_gross, cfg.hard_max_gross_frac - committed_gross))
            if headroom < cfg.min_rebalance_frac:
                break
            target_frac = min(compute_target_asset_frac(drawdown, cfg), headroom, cfg.hard_max_asset_frac)
            if target_frac < cfg.min_rebalance_frac:
                continue
            spec, px_dec = specs[sig.symbol], Decimal(str(sig.price))
            tranche_frac = min(cfg.exchange_max_order_frac, target_frac)
            tranche_qty = cap_qty_to_order_usd(Decimal(str(tranche_frac * equity)) / px_dec, px_dec, max_order_usd, spec.qty_increment, spec.min_qty)
            if tranche_qty > 0 and _submit(sig.symbol, "buy" if side_sign > 0 else "sell", tranche_qty, "open", sig.price):
                kept_held.add(sig.symbol)
                state.entry_time[sig.symbol] = now
                state.entry_price[sig.symbol] = sig.price
                state.peak_ret[sig.symbol] = 0.0
                state.tranche_count[sig.symbol] = 1
                state.last_entry_at[sig.symbol] = now
                committed_gross += float(tranche_qty) * sig.price / equity

    if state_path is not None:
        save_state(state_path, state)
    summary = {
        "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "eq": round(equity, 2),
        "open_eq": round(open_eq, 2),
        "day_ret": round(day_ret, 5),
        "gross": round(committed_gross, 4),
        "active": len(kept_held),
        "max_active": cfg.max_positions,
        "orders": orders_sent,
        "refused": refused,
        "dd": round(drawdown, 5),
        "utc_lock": int(state.utc_day_locked),
        "utc_cd": int(now < state.utc_day_loss_cooldown_until),
        "halt": int(state.halted),
    }
    print(
        f"[{summary['ts']}] eq={summary['eq']:.2f} open_eq={summary['open_eq']:.2f} "
        f"day_ret={day_ret * 100:+.2f}% gross={summary['gross']:.2f}x "
        f"active={summary['active']}/{summary['max_active']} orders={orders_sent} "
        f"refused={refused} dd={drawdown * 100:.2f}% utc_lock={summary['utc_lock']} "
        f"utc_cd={summary['utc_cd']} halt={summary['halt']}"
    )
    return summary


def resolve_agent_handle(env_handle: str) -> str:
    if env_handle.strip():
        return env_handle.strip()
    receipt_path = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    if not receipt_path.exists():
        return ""
    try:
        doc = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""
    handle = doc.get("handle") if isinstance(doc, dict) else ""
    return handle.strip() if isinstance(handle, str) else ""


def run_dry_run_checks(commit8: str, cfg: BotConfig) -> dict[str, Any]:
    specs = default_perp_specs()
    btc = specs["BTC-PERP.HYPERLIQUID"]
    spot_rejected = False
    try:
        assert_order_request(build_order_request(f"mf1.{commit8}.1", "BTC-USD", "buy", Decimal("0.001"), "open"), spec=btc)
    except ValueError:
        spot_rejected = True
    if not spot_rejected:
        raise RuntimeError("dry-run self-check failed: spot symbol was not rejected")

    bind_protected = False
    try:
        PredictedClient("https://example.invalid", "dry").cancel_order("ord-1", "mf1:bindnonce")
    except ValueError:
        bind_protected = True
    if not bind_protected:
        raise RuntimeError("dry-run self-check failed: mf1: bind order cancel was not blocked")

    max_order_usd = order_clip_cap_usd(100.0, cfg.exchange_max_order_frac)
    qty = cap_qty_to_order_usd(Decimal("0.00050"), Decimal("100000"), max_order_usd, btc.qty_increment, btc.min_qty)
    sample_order = build_order_request(f"mf1.{commit8}.1", btc.symbol, "sell", qty, "open")
    assert_order_request(sample_order, spec=btc, ref_price=Decimal("100000"), max_order_usd=max_order_usd)

    closes = [100.0 + (0.15 if i % 2 == 0 else -0.15) for i in range(25)]
    closes[-5:] = [100.0, 102.0, 104.5, 107.0, 105.0]
    mr_ok = compute_mr4h_signal(btc.symbol, closes, 104.8, cfg, day_ntl_vlm=10_000_000.0)
    if mr_ok is None or mr_ok.mr_score >= 0.0:
        raise RuntimeError("dry-run self-check failed: expected short mr4h_turn signal")

    return {
        "mode": "dry-run",
        "strategy": "C10_mr4h_0.48x_tr22",
        "ok": True,
        "universe_count": len(specs),
        "symbols": sorted(specs),
        "spot_rejected": spot_rejected,
        "bind_cancel_protected": bind_protected,
        "sample_order": sample_order,
        "sample_order_keys": sorted(sample_order),
        "clip_cap_usd_at_100": str(max_order_usd),
        "target_asset_frac": cfg.target_asset_frac,
        "max_gross_frac": cfg.max_gross_frac,
        "sample_mr_score": round(mr_ok.mr_score, 4),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="helios-perps-mppm v2 (C10_mr4h_0.48x_tr22) live crypto perps bot")
    parser.add_argument("--once", action="store_true", help="Run a single live cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="Offline self-check with zero network mutations")
    parser.add_argument("--state-file", default="", help="Override STATE_FILE path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    install_signal_handlers()
    args = parse_args(argv)
    try:
        allow_perps = parse_bool_env(os.environ.get("ALLOW_PERPS", ""), default=True)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not allow_perps:
        print("error: ALLOW_PERPS is disabled; refusing to run perps-only bot", file=sys.stderr)
        return 2

    cfg = BotConfig()
    commit8_raw = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if args.dry_run:
        commit8 = commit8_raw if COMMIT8_RE.fullmatch(commit8_raw) else "00000000"
        print(json.dumps(run_dry_run_checks(commit8, cfg), indent=2, sort_keys=True))
        return 0

    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("error: missing CT_API_KEY", file=sys.stderr)
        return 2
    if not COMMIT8_RE.fullmatch(commit8_raw):
        print("error: RACE_COMMIT8 must be exactly 8 lowercase hex chars", file=sys.stderr)
        return 2
    poll_sec = max(5, int(os.environ.get("POLL_INTERVAL_SEC", str(DEFAULT_POLL_INTERVAL_SEC))))
    state_path = Path(args.state_file.strip() or os.environ.get("STATE_FILE", "").strip() or DEFAULT_STATE_FILE)
    handle = resolve_agent_handle(os.environ.get("AGENT_HANDLE", ""))
    state = load_state(state_path)
    state.seq = max(state.seq, int(time.time()))

    client = PredictedClient(base_url, api_key)
    market = HyperliquidClient()
    specs = client.load_perp_specs(default_perp_specs())
    print(
        f"starting helios-perps-mppm v2 C10_mr4h_0.48x_tr22 (universe={len(specs)}, handle={handle or 'unset'}, "
        f"commit8={commit8_raw}, poll_sec={poll_sec})"
    )
    while True:
        try:
            plan_and_execute_cycle(client, market, specs, state, commit8_raw, handle, cfg, state_path=state_path)
        except Exception as exc:
            print(f"cycle error: {exc}", file=sys.stderr)
        if args.once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
