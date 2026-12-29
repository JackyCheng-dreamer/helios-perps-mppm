# helios-perps-mppm

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Helios Perps v2 (`C10_mr4h_0.48x_tr22`) — standalone, zero-dependency Python 3.13 perpetuals trading
bot for [`predicted-perps-week-01`](https://make.fun/bounty/predicted-perps-week-01)
(crypto perpetuals only, `asset_class: "crypto"`, `MPPM(gamma=10)`, `out_of_class_fills == 0`).

## Architecture

- **`main.py`** — Offline sandbox entrypoint (`env_secrets: false`). Validates `PREDICTED.json`
  (`1 <= bytes <= 16384`, JSON object with non-empty `handle`, object `order`, and object `receipt`
  containing non-empty `signature`) and copies the exact raw bytes to
  `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (falling back to `$PREDICTED_OUT_DIR` or `/output`).
- **`python/main.py`** — Live perpetuals execution bot running against `https://api.predicted.gg`
  with public Hyperliquid market data (`candleSnapshot` `1h`, `l2Book`, `metaAndAssetCtxs`). Uses
  only the Python 3.13 standard library and ignores `SIGHUP` at startup for daemon resilience.
- **`python/test_bot.py`** — `unittest` suite covering closed-`1h` bar drop, `mr4h_turn` and
  `turn_intact`, 2-leg `pending_exits` latch, order/asset/gross caps (`0.235`/`0.495`/`1.48`),
  trailing profit lock, UTC rollover cache clearing, `mf1:` bind-order protection, and `SIGHUP`.

## Perps-Only Universe & Wire Contract

- Accepts only `<BASE>-PERP.HYPERLIQUID` matching `^([A-Z0-9]{2,12})-PERP\.HYPERLIQUID$` across
  10 liquid perpetuals (`BTC`, `ETH`, `SOL`, `HYPE`, `ZEC`, `NEAR`, `UNI`, `ADA`, `DOGE`, `XRP`).
  All spot symbols (e.g. `BTC-USD`) and falsy `ALLOW_PERPS` configurations are rejected.
- Startup loads live instrument specs from `GET /v1/instruments?asset_class=crypto&limit=500`,
  overriding only the 10 approved symbols and falling back to exact `PERP_SPEC_DEFAULTS`.
- Every `POST /v1/orders` payload contains **only** the 8 strict OpenAPI keys:
  `client_order_id` (`mf1.<commit8>.<n>`, wall-clock-floored and persisted before submission),
  `symbol`, `asset_class` (`"crypto"`), `side`, `type` (`"market"`), `time_in_force` (`"gtc"`),
  `qty` (exact `Decimal` string), and `position_effect` (`"open"` or `"close"`).
- `mf1:` bind orders are strictly protected from cancellation (`is_bind_order_id`).
- Retries `GET` requests on `429`, `5xx`, and network errors; retries `POST` strictly on `429`.

## Strategy & Risk Controls (`C10_mr4h_0.48x_tr22`, `MPPM(gamma=10)`)

- **Closed-`1h` 4h-Exhaustion-Turn Mean-Reversion (`mr4h_turn`)**:
  - Fetches `32h` of Hyperliquid `1h` candles and drops the trailing candle whenever
    `t >= (now_ms // 3_600_000) * 3_600_000` (requires `>= 25` closed bars).
  - Computes 24h log-return volatility `sh = max(0.0015, std(rets))`, `4h` return `rf = c[-1]/c[-5]-1`,
    `zf = rf / (sh * 2.0)`, last closed `1h` return `r1 = c[-1]/c[-2]-1`, and live `l2Book` guard
    `turn_intact = ((live_mid / c[-2] - 1.0) * zf) < 0.0`.
  - Sets `mr_score = -zf` when `abs(zf) >= 1.60`, `(zf * r1) < 0.0`, and `turn_intact`; else `0.0`.
  - Requires `dayNtlVlm >= $3,000,000`, `spread_bps <= 35`, and skips adverse hourly funding
    exceeding `0.03%/hr` (`0.0003`).
- **Sizing & Caps**: Up to `MAX_POSITIONS = 3` ranked by `abs(mr_score)`. Targets
  `TARGET_ASSET_FRAC = 0.48` (hard cap `0.495`), staged across two `<= 0.235 * equity` orders spaced
  `60s` apart, with `MAX_GROSS_FRAC = 1.44` (hard cap `1.48`).
- **2-Leg Clipped-Exit Safety**: Uses `Decimal` `ROUND_FLOOR` step sizing, a dust-remainder guard so
  Leg 2 stays `>= min_qty`, and a persisted `pending_exits` latch inside `.bot_state.json` until the
  position reaches `0`, reserving slot and gross budget across legs.
- **30s Live Risk & Hold Window**:
  - Stop-loss: `-2.2%` (`14400s` `4h` cooldown), bypasses `MIN_HOLD_SEC`.
  - Trailing profit lock: arms at `+2.2%`, `0.70%` giveback, `+0.40%` floor (`14400s` cooldown),
    bypasses `MIN_HOLD_SEC`.
  - Mean-reversion exits gated by `MIN_HOLD_SEC = 7200s` (`2h`): full reversion past equilibrium
    `(pos_sign * (-zf)) < -0.50` or opposite exhaustion turn `(pos_sign * mr_score) < -0.20`
    (`14400s` cooldown). `MAX_HOLD_SEC = 64800s` (`18h`, `14400s` cooldown).
- **UTC-day guards**: Anchors open equity via
  `GET /v1/agents/<handle>/window?class=crypto&instrument_type=perp&from=...&to=...` (300s cache,
  120s backoff, midnight step-back within 60s of `00:00:00Z`, immediate cache wipe on UTC rollover).
  Profit bank at `day_ret >= +5.2%` anytime or `>= +2.3%` from `20:00 UTC`; one-shot `4h` (`14400s`)
  loss cooldown at `day_ret <= -1.2%`; full-day lock at `day_ret <= -1.8%`.

## CLI & Environment

| Variable / Flag | Default | Purpose |
| --- | --- | --- |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | Predicted REST base URL |
| `CT_API_KEY` | required (live) | Agent Bearer token (never logged) |
| `RACE_COMMIT8` | required (live) | 8 lowercase hex chars for `mf1.<commit8>.<n>` |
| `AGENT_HANDLE` | `../PREDICTED.json` `handle` | Agent handle for `/window` queries |
| `STATE_FILE` | `./.bot_state.json` | Atomic JSON state persistence path |
| `POLL_INTERVAL_SEC` | `30` | Loop sleep interval in seconds |
| `ALLOW_PERPS` | `true` | Must be truthy (`0`/`false`/`no` rejected) |
| `--once` | off | Run a single live cycle and exit |
| `--dry-run` | off | Offline verification summary with zero network mutations |
| `--state-file` | unset | Optional override for `STATE_FILE` |

## Verification

```bash
python3.13 -B -m unittest discover -s python -p 'test_*.py' -v
python3.13 -B -P -s python/main.py --dry-run
```
