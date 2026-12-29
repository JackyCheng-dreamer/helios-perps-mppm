# helios-perps-mppm

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Standalone, zero-dependency Python 3.13 perpetuals trading bot for
[`predicted-perps-week-01`](https://make.fun/bounty/predicted-perps-week-01)
(crypto perpetuals only, `asset_class: "crypto"`, `MPPM(gamma=10)`, `out_of_class_fills == 0`).

## Architecture

- **`main.py`** — Offline sandbox entrypoint (`env_secrets: false`). Validates `PREDICTED.json`
  (`1 <= bytes <= 16384`, JSON object with non-empty `handle`, object `order`, and object `receipt`
  containing non-empty `signature`) and copies the exact raw bytes to
  `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (falling back to `$PREDICTED_OUT_DIR` or `/output`).
- **`python/main.py`** — Live perpetuals execution bot running against `https://api.predicted.gg`
  with public Hyperliquid market data (`candleSnapshot`, `l2Book`, `metaAndAssetCtxs`). Uses only the
  Python 3.13 standard library.
- **`python/test_bot.py`** — `unittest` suite verifying perp-only gates, strict OpenAPI order
  schema, `Decimal` step sizing, `<= 24%` clip caps, dust-remainder guard, `pending_exits` 2-leg
  latching, symmetric short sizing (`-trend_z`), UTC-day `/window` anchoring, and HTTP retry rules.

## Perps-Only Universe & Wire Contract

- Accepts only `<BASE>-PERP.HYPERLIQUID` matching `^([A-Z0-9]{2,12})-PERP\.HYPERLIQUID$` across
  10 liquid perpetuals (`BTC`, `ETH`, `SOL`, `HYPE`, `ZEC`, `NEAR`, `UNI`, `ADA`, `DOGE`, `XRP`).
  All spot symbols (e.g. `BTC-USD`) and falsy `ALLOW_PERPS` configurations are rejected.
- Startup loads live instrument specs from `GET /v1/instruments?asset_class=crypto&limit=500`,
  gracefully falling back to exact `PERP_SPEC_DEFAULTS`.
- Every `POST /v1/orders` payload contains **only** the 8 strict OpenAPI keys:
  `client_order_id` (`mf1.<commit8>.<n>`), `symbol`, `asset_class` (`"crypto"`), `side`,
  `type` (`"market"`), `time_in_force` (`"gtc"`), `qty` (exact `Decimal` string), and
  `position_effect` (`"open"` or `"close"`). Direct position flips and `notional` orders are never sent.
- Retries `GET` requests on `429`, `5xx`, and network errors; retries `POST` strictly on `429`.

## Strategy & Risk Controls (`MPPM(gamma=10)`)

- **Signal**: Multi-horizon trend on `5m` closes (`15m` / 3 bars, `45m` / 9 bars, `2h` / 24 bars)
  standardized by realized `5m` volatility scaled to daily `sigma_daily`. Enters at
  `|trend_z| >= 1.00` with `|trend_return| >= 0.0028`, exits on hysteresis at `signed_z < 0.30`.
  Requires `dayNtlVlm >= $3,000,000` and blocks opens/adds when adverse hourly funding exceeds
  `0.03%/hr` (`0.0003`).
- **Symmetric sizing & staged entries**: Both longs (`+trend_z`) and shorts (`-trend_z`) size with
  `sharpe_daily = min(0.25, max(0.05, 0.08 * signed_z))` divided by `gamma * sigma_daily`, capped at
  `max_asset_frac = 0.36` (`hard = 0.38`), `max_gross_exposure = 1.44` (`hard = 1.50`), and
  `MAX_CONCURRENT_POSITIONS = 4`. Opens in 2 staged tranches spaced `60s` apart; every single open,
  add, partial close, and full close order is capped at `<= 0.24 * equity`.
- **Clipped-exit safety**: Uses `Decimal` `ROUND_FLOOR` step quantization, a dust-remainder guard so
  Leg 2 stays `>= min_qty`, and a persisted `pending_exits` latch so clipped full exits finish Leg 2
  on the next cycle even after a price bounce inside `min_hold_sec`, reserving slot and gross budget
  until flat reconciliation.
- **Hold & exit hierarchy**: `min_hold_sec = 900s` suppresses **only** `trend_exit_hysteresis`.
  Risk exits bypass `min_hold_sec` immediately: `stop_loss` (`-1.5%`, `3600s` cooldown),
  `trailing_profit_lock` (activates `+1.4%`, `0.55%` giveback, `+0.50%` floor),
  `slow_trend_reversal`, drawdown halt (`-3.5%`, throttled above `-1.8%`), and UTC-day guards.
- **UTC-day guards**: Anchors open equity via
  `GET /v1/agents/<handle>/window?class=crypto&instrument_type=perp&from=...&to=...` (300s cache,
  120s backoff, midnight step-back within 60s of `00:00:00Z`, immediate cache wipe on UTC rollover).
  Banks profit at `day_ret >= +4.0%` anytime or `>= +1.6%` from `20:00 UTC`; triggers a one-shot `4h`
  cooldown at `day_ret <= -1.0%` and full-day lock at `day_ret <= -1.4%`.

## CLI & Environment

| Variable / Flag | Default | Purpose |
| --- | --- | --- |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | Predicted REST base URL |
| `CT_API_KEY` | required (live) | Agent Bearer token (never logged) |
| `RACE_COMMIT8` | required (live) | 8 lowercase hex chars for `mf1.<commit8>.<n>` |
| `AGENT_HANDLE` | `../PREDICTED.json` `handle` | Agent handle for `/window` queries |
| `STATE_FILE` | `./state.json` | Atomic JSON state persistence path |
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
