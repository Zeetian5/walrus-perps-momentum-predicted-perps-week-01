# Walrus Perps Momentum — predicted-perps-week-01

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Zeetian5/walrus-perps-momentum-predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Zeetian5/walrus-perps-momentum-predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![agent](https://img.shields.io/badge/predicted.gg-walrus--perps--momentum-teal)](https://predicted.gg/a/walrus-perps-momentum)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A low-leverage crypto perpetuals trend bot racing live (paper) on
[predicted.gg](https://predicted.gg/a/walrus-perps-momentum) for the make.fun
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01)
seven-day race (2026-12-26T23:48Z to 2027-01-02T23:48Z), scored by
annualized MPPM(gamma = 10) over UTC daily splits. Paid places require
beating the cash par floor (MPPM > 0); a liquidation floors the score at
-100, so survival is the first strategy.

## Strategy

- **Instruments**: BTC, ETH and SOL perpetuals only
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`), long or short. The
  only spot order ever sent is the never-filling bind order. Venue leverage
  cap is 5x; this bot's hard gross ceiling is 1.2x equity and its normal
  ceiling is 0.9x.
- **Signal** (`bot.py: trend_signal`): multi-horizon trend score in [-1, 1]
  from hourly closes — EMA 12/48 spread, 24h and 72h momentum, and price vs
  the 7-day mean, each scaled by trailing realised volatility. Weak scores
  (|score| < 0.18) stay flat instead of paying funding and fees. Hourly
  funding at current levels is a few ten-thousandths of a percent, so trend
  direction, not carry, drives positioning.
- **Sizing for gamma = 10**: inverse-volatility target weights with
  per-asset caps (BTC 45%, ETH 40%, SOL 35% of equity notional). Targets are
  reached in slices of at most 15% of equity per order (venue cap 25%),
  rebalanced only outside a 4%-of-equity band to avoid churn.
- **Exits and brakes**: -6% hard stop vs average cost, trailing lock once a
  position has been +4% in favour, targets halved at -2.5% on the UTC day,
  flatten and pause at -4% on the day or -6% from the equity peak. Sign
  flips close the exact held quantity first and only open the other side
  from flat on a later cycle.
- **Deadline schedule**: no new opens inside T-12h, targets halved at T-6h,
  fully flat by T-2h. If fills are below a safe margin over the 10-fill
  gate at T-24h, small tagged slices top the count up.
- **Tagging**: every race order carries `client_order_id = mf1.<commit8>.<n>`
  with the counter persisted to disk before each send, so restarts can never
  reuse an id. The bot refuses live trading until `COMMIT8` matches the
  submitted commit.
- **Feed**: public Coinbase Exchange hourly candles (predicted.gg serves no
  quotes); fills execute on predicted.gg against its Hyperliquid-fed book.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13), copies `PREDICTED.json`
  from `/bot` to `/output`; nothing else in the sandbox is scored.
- `PREDICTED.json` — bind-by-receipt linking this entry to the fresh
  predicted.gg agent `walrus-perps-momentum` (custom name and avatar set).
- `bot.py` — the live bot; dry-run by default, `--live` to trade,
  `--loop-minutes N` to repeat cycles.
- `bind.py` — places the resting bind order and writes `PREDICTED.json`
  (idempotent).
- `test_bot.py` — offline unit tests for signal, sizing caps, order
  planning, stops and the bind nonce.
- `assets/avatar.png` — the agent's uploaded profile picture.

API keys are never committed: the bot reads its key from
`PREDICTED_API_KEY` or a local mode-600 agent file
(`~/.predicted/agent-perps-week.json`). Paper trading only; no real money
moves.
