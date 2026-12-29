# helios-perps-mppm

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/JackyCheng-dreamer/helios-perps-mppm/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Entry for [predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01) on make.fun (`$100 USDC`, `25` paid places, `$0` fee, `5x` max perp leverage, deadline `2027-01-02T23:48:00Z`). `python/main.py` is a stdlib-only Python 3.13 bidirectional Hyperliquid perpetuals allocator targeting annualized `MPPM(gamma=10)` over daily `00:00:00 UTC` splits across all 10 Hyperliquid perpetuals (`BTC`, `ETH`, `SOL`, `HYPE`, `ZEC`, `NEAR`, `XRP`, `DOGE`, `ADA`, `UNI`).

## Strategy & risk controls

- **Strictly perps-only (`out_of_class_fills == 0`)**: every order guard, quote validator, universe filter, and `/v1/agents/<handle>/window` query (`class=crypto&instrument_type=perp`) enforces `<BASE>-PERP.HYPERLIQUID` only; spot symbols (`BTC-USD`, etc.) and `ALLOW_PERPS=0` are refused.
- **Higher-gear disciplined sizing (`<= 24%` per-order clip cap)**: targets `max_asset_frac=0.36` (`0.38` hard) and `max_gross_exposure=1.44` (`1.50` hard) across the top `4` concurrent positions ranked by `abs(trend_z)`, staging entries in 2 tranches (`60s` spacing) so every `POST /v1/orders` clip stays `<= 0.24 * equity` (strictly below the `25%` exchange cap).
- **Wider trailing & UTC-day risk guards**: `poll_sec=30`, `bar_sec=300` (`15m`/`45m`/`2h`), `entry_z=1.00`, `min_trend_return=0.0028`, `exit_z=0.30`, `min_hold_sec=900s` (suppressing only `trend_exit_hysteresis`), `-1.5%` stop-loss, trailing profit lock (`+1.4%` arm, `0.55%` giveback, `+0.50%` floor), hourly funding guard (`±0.0003`), `1.8%` DD throttle, and `3.5%` DD halt. UTC-day guards anchor to `GET /v1/agents/<handle>/window?class=crypto&instrument_type=perp` `open_equity` (with rollover cache reset and persisted fallback): `+4.0%` anytime or `+1.6%` at `utc_hour >= 20` locks flat until `00:00 UTC`; `-1.0%` triggers a one-shot `4h` cooldown; `-1.4%` locks flat until `00:00 UTC`.
- **Execution hygiene**: zero-warmup `5m` Hyperliquid candle seeding, live `l2Book` + `metaAndAssetCtxs` funding quotes, signed `avg_cost` positions, `/v1/instruments` `Decimal` `ROUND_FLOOR` sizing (with Hyperliquid-verified `szDecimals` defaults including `ADA: 1` and `UNI: 0.1`), `qty` + `position_effect` (`open`/`close`, never `notional` or direct flips), and `100%` `mf1.<commit8>.<n>` tagging.

Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic offline sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -m unittest discover -s python -p 'test_*.py' -v
```
