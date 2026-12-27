#!/usr/bin/env python3
"""Walrus Perps Momentum — live paper-perps bot for predicted-perps-week-01.

Trades BTC/ETH/SOL perpetuals (``<BASE>-PERP.HYPERLIQUID``, asset_class
``crypto``) on predicted.gg for the make.fun seven-day race
(2026-12-26T23:48Z .. 2027-01-02T23:48Z), scored by annualized
MPPM(gamma=10) over UTC daily splits.  Gamma 10 punishes variance hard, so
this bot is deliberately small: trend-following targets are volatility
scaled, gross exposure is capped well under 1x equity in normal conditions
(hard ceiling 1.2x, far below the venue 5x cap), every position carries a
hard stop, and daily/peak drawdown brakes flatten the book long before a
liquidation (which floors the score at -100) is remotely possible.

predicted.gg serves no quotes, so market data comes from public Coinbase
Exchange hourly candles for the matching spot pairs (BTC-USD etc.); fills
happen on predicted.gg against its own Hyperliquid-fed book.

Safety rails
------------
* Dry-run by default: orders are only sent with ``--live``.
* Refuses to trade unless ``COMMIT8`` (env) is the first 8 hex chars of the
  submitted commit, because every race order must be tagged
  ``mf1.<commit8>.<n>`` and at least 80% of accepted orders must carry it.
* The order counter ``n`` is persisted to the state file *before* each order
  is sent, so a crash can never reuse a client_order_id with a new body.
* One opening order is at most 15% of equity (venue cap is 25%); targets are
  reached in slices across cycles.  Closing orders always use the exact
  held quantity.
* No spot orders ever (the only spot order in this race is the never-filling
  bind order placed by bind.py).  No new opens in the last 12h, halve at
  T-6h, fully flat by T-2h before the deadline.
* If fills are still below the 10-fill gate at T-24h, small tagged
  round-trip slices top the count up to a safe margin.

Credentials: read from ``PREDICTED_AGENT_FILE`` (default
``~/.predicted/agent-perps-week.json``, mode 600) or ``PREDICTED_API_KEY``.
Keys are never printed or committed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

API = "https://api.predicted.gg"
COINBASE = "https://api.exchange.coinbase.com"
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
RACE_OPEN = datetime(2026, 12, 26, 23, 48, tzinfo=timezone.utc)

# symbol -> (coinbase pair, per-asset notional cap as fraction of equity)
ASSETS = {
    "BTC-PERP.HYPERLIQUID": ("BTC-USD", 0.45),
    "ETH-PERP.HYPERLIQUID": ("ETH-USD", 0.40),
    "SOL-PERP.HYPERLIQUID": ("SOL-USD", 0.35),
}
GROSS_CAP = 1.20            # hard ceiling, fraction of equity (venue allows 5x)
GROSS_SOFT = 0.90           # normal ceiling; only a unanimous strong trend exceeds it
ORDER_SLICE = 0.15          # max opening order, fraction of equity (venue cap 0.25)
REBALANCE_BAND = 0.04       # ignore target deltas smaller than 4% of equity
HARD_STOP = 0.06            # close if price moves 6% against avg cost
TRAIL_ARM = 0.04            # once +4% in favour, stop moves to +0.5% locked
TRAIL_LOCK = 0.005
DAY_BRAKE_HALVE = 0.025     # -2.5% on the UTC day: halve targets
DAY_BRAKE_FLAT = 0.04       # -4% on the UTC day: flatten, pause 12h
PEAK_BRAKE = 0.06           # -6% from equity peak: flatten, pause 24h
MIN_FILLS_TARGET = 16        # gate is 10; aim comfortably above it


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"{utcnow().isoformat()} {msg}", flush=True)


# --------------------------------------------------------------------------
# HTTP helpers (stdlib only, small retry for the venue's flaky connections)
# --------------------------------------------------------------------------

def http_json(url: str, *, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, timeout: float = 20.0,
              retries: int = 4) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    # Connection: close — the venue intermittently truncates keep-alive
    # chunked responses (IncompleteRead); one request per connection is
    # slower but reliable at this bot's cycle rate.
    hdrs = {"User-Agent": "walrus-perps-momentum/1.0", "Connection": "close"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as err:
            payload = err.read()
            try:
                return err.code, json.loads(payload or b"{}")
            except json.JSONDecodeError:
                return err.code, {"raw": payload.decode(errors="replace")[:500]}
        except Exception as err:  # connection reset / incomplete read / timeout
            last_err = err
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{method} {url} failed after {retries} tries: {last_err}")


class Venue:
    """Thin predicted.gg client.  The key lives only in memory."""

    def __init__(self, api_key: str):
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def get(self, path: str) -> dict:
        status, payload = http_json(API + path, headers=self._headers)
        if status != 200:
            raise RuntimeError(f"GET {path} -> {status}: {json.dumps(payload)[:300]}")
        return payload

    def account(self) -> dict:
        return self.get("/v1/account")

    def positions(self) -> list[dict]:
        return self.get("/v1/positions").get("items", [])

    def instruments(self) -> dict[str, dict]:
        """Per-symbol lookup for the three traded perps, with the increments
        observed at race open as fallback if a lookup fails — a flaky read
        must never stop a cycle that may need to close a position."""
        fallback = {
            "BTC-PERP.HYPERLIQUID": {"qty_increment": "0.00001", "min_qty": "0.00001"},
            "ETH-PERP.HYPERLIQUID": {"qty_increment": "0.0001", "min_qty": "0.0001"},
            "SOL-PERP.HYPERLIQUID": {"qty_increment": "0.01", "min_qty": "0.01"},
        }
        out: dict[str, dict] = {}
        for symbol in ASSETS:
            try:
                out[symbol] = self.get(f"/v1/instruments/{symbol}")
            except Exception as err:
                log(f"instrument lookup {symbol} failed ({err}); using fallback")
                out[symbol] = {"symbol": symbol, **fallback[symbol]}
        return out

    def fills(self) -> list[dict]:
        return self.get("/v1/fills?limit=500").get("items", [])

    def place_order(self, body: dict) -> tuple[int, dict]:
        return http_json(API + "/v1/orders", method="POST", body=body,
                         headers=self._headers)


def load_api_key() -> str:
    key = os.environ.get("PREDICTED_API_KEY")
    if key:
        return key
    path = Path(os.environ.get(
        "PREDICTED_AGENT_FILE",
        str(Path.home() / ".predicted" / "agent-perps-week.json")))
    creds = json.loads(path.read_text())
    return creds["api_key"]


# --------------------------------------------------------------------------
# Market data + signal
# --------------------------------------------------------------------------

def hourly_closes(pair: str) -> list[float]:
    """Coinbase hourly closes, oldest first (about 350 bars)."""
    status, payload = http_json(
        f"{COINBASE}/products/{pair}/candles?granularity=3600")
    if status != 200 or not isinstance(payload, list):
        raise RuntimeError(f"candles {pair} -> {status}")
    candles = sorted(payload)          # [time, low, high, open, close, volume]
    return [float(c[4]) for c in candles]


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def realised_vol_daily(closes: list[float], hours: int = 72) -> float:
    """Dailyised stdev of hourly log returns over the trailing window."""
    window = closes[-(hours + 1):]
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
    if len(rets) < 10:
        return 0.03
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(24.0)


@dataclass
class Signal:
    symbol: str
    price: float
    score: float        # -1 (strong short trend) .. +1 (strong long trend)
    vol_daily: float


def trend_signal(symbol: str, closes: list[float]) -> Signal:
    """Multi-horizon trend score, squashed to [-1, 1].

    Components (hourly bars): EMA 12/48 spread scaled by volatility,
    24h momentum, 72h momentum, and price vs the 7-day mean.  Agreement
    across horizons is what earns size; a lone spike does not.
    """
    price = closes[-1]
    vol = max(realised_vol_daily(closes), 0.008)
    spread = (ema(closes, 12) - ema(closes, 48)) / price
    mom_24 = price / closes[-25] - 1.0 if len(closes) > 25 else 0.0
    mom_72 = price / closes[-73] - 1.0 if len(closes) > 73 else 0.0
    week_mean = sum(closes[-168:]) / len(closes[-168:])
    vs_week = price / week_mean - 1.0
    raw = (2.2 * spread / vol
           + 1.1 * mom_24 / vol
           + 0.8 * mom_72 / (vol * math.sqrt(3.0))
           + 0.9 * vs_week / vol)
    score = math.tanh(raw / 2.0)
    # Dead zone: weak, ambiguous trends stay flat rather than pay funding/fees.
    if abs(score) < 0.18:
        score = 0.0
    return Signal(symbol=symbol, price=price, score=score, vol_daily=vol)


def target_weights(signals: list[Signal], *, de_risk: float = 1.0) -> dict[str, float]:
    """Signed target notional per symbol, as a fraction of equity.

    Size is inverse-volatility scaled around a 2.5%/day reference vol, so a
    wild SOL tape gets less notional than a calm BTC tape for the same score.
    """
    weights: dict[str, float] = {}
    for sig in signals:
        _, cap = ASSETS[sig.symbol]
        vol_scale = min(1.25, max(0.45, 0.025 / sig.vol_daily))
        weights[sig.symbol] = sig.score * cap * vol_scale * de_risk
    gross = sum(abs(w) for w in weights.values())
    unanimous = (all(w > 0.10 for w in weights.values())
                 or all(w < -0.10 for w in weights.values()))
    ceiling = GROSS_CAP if unanimous else GROSS_SOFT
    if gross > ceiling:
        scale = ceiling / gross
        weights = {k: v * scale for k, v in weights.items()}
    return weights


# --------------------------------------------------------------------------
# Persistent state (order counter first: it must survive crashes)
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {
            "seq": 0,                    # last used order counter n
            "peak_equity": 0.0,
            "day": "",                   # UTC date of day_start_equity
            "day_start_equity": 0.0,
            "pause_until": "",           # ISO timestamp; no opens while paused
            "favourable_peak": {},       # symbol -> best price move vs avg cost
            "history": [],
        }
        if path.exists():
            self.data.update(json.loads(path.read_text()))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def next_seq(self) -> int:
        self.data["seq"] = int(self.data["seq"]) + 1
        self.save()                      # persist before the order is sent
        return self.data["seq"]


# --------------------------------------------------------------------------
# Order construction
# --------------------------------------------------------------------------

def fmt_qty(qty: Decimal) -> str:
    return format(qty.normalize(), "f")


def clamp_qty(notional: float, price: float, instrument: dict) -> Decimal:
    """Quantity for a notional, floored to the instrument's qty increment."""
    increment = Decimal(str(instrument.get("qty_increment") or "0.00001"))
    qty = (Decimal(str(abs(notional))) / Decimal(str(price)))
    qty = (qty / increment).to_integral_value(rounding=ROUND_DOWN) * increment
    return qty


@dataclass
class PlannedOrder:
    symbol: str
    side: str                 # buy | sell
    qty: Decimal
    position_effect: str      # open | close
    reason: str

    def body(self, client_order_id: str) -> dict:
        return {
            "client_order_id": client_order_id,
            "symbol": self.symbol,
            "asset_class": "crypto",
            "side": self.side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": fmt_qty(self.qty),
            "position_effect": self.position_effect,
        }


def plan_orders(*, equity: float, targets: dict[str, float],
                positions: dict[str, dict], prices: dict[str, float],
                instruments: dict[str, dict], allow_opens: bool,
                stopped: set[str]) -> list[PlannedOrder]:
    """Diff current signed notionals against targets; closes before opens."""
    closes: list[PlannedOrder] = []
    opens: list[PlannedOrder] = []
    for symbol in ASSETS:
        price = prices[symbol]
        pos = positions.get(symbol)
        held_qty = float(pos["qty"]) if pos else 0.0
        held_notional = held_qty * price
        target_notional = targets.get(symbol, 0.0) * equity
        if symbol in stopped:
            target_notional = 0.0
        delta = target_notional - held_notional

        # Sign flip or full exit: close the exact held quantity first; the
        # opposite side, if still wanted, opens on a later cycle once flat.
        flipping = held_qty != 0 and target_notional != 0 and \
            (held_notional > 0) != (target_notional > 0)
        if held_qty != 0 and (target_notional == 0.0 or flipping):
            closes.append(PlannedOrder(
                symbol=symbol,
                side="sell" if held_qty > 0 else "buy",
                qty=Decimal(str(abs(held_qty))),
                position_effect="close",
                reason="stop/flip/exit: exact close"))
            continue
        if abs(delta) < REBALANCE_BAND * equity:
            continue
        if delta * held_notional < 0:
            # Trimming toward target: exact partial close, never past flat.
            trim = min(abs(delta), abs(held_notional))
            qty = clamp_qty(trim, price, instruments[symbol])
            if qty > 0:
                closes.append(PlannedOrder(
                    symbol=symbol,
                    side="sell" if held_qty > 0 else "buy",
                    qty=qty, position_effect="close",
                    reason=f"trim ${trim:,.0f} toward target"))
        elif allow_opens:
            slice_notional = min(abs(delta), ORDER_SLICE * equity,
                                 0.24 * equity)   # stay under the 25% venue cap
            qty = clamp_qty(slice_notional, price, instruments[symbol])
            min_qty = Decimal(str(instruments[symbol].get("min_qty") or "0"))
            if qty >= min_qty and qty > 0:
                opens.append(PlannedOrder(
                    symbol=symbol,
                    side="buy" if delta > 0 else "sell",
                    qty=qty, position_effect="open",
                    reason=f"open/add slice ${slice_notional:,.0f} toward target"))
    return closes + opens


def stopped_symbols(positions: dict[str, dict], prices: dict[str, float],
                    state: State) -> set[str]:
    """Hard stop and trailing lock, measured against average cost."""
    stopped: set[str] = set()
    peaks: dict = state.data.setdefault("favourable_peak", {})
    for symbol, pos in positions.items():
        qty = float(pos["qty"])
        avg_cost = float(pos["avg_cost"])
        if qty == 0 or avg_cost <= 0:
            peaks.pop(symbol, None)
            continue
        move = (prices[symbol] / avg_cost - 1.0) * (1 if qty > 0 else -1)
        peaks[symbol] = max(float(peaks.get(symbol, move)), move)
        if move <= -HARD_STOP:
            stopped.add(symbol)
            log(f"STOP {symbol}: {move:+.2%} vs avg cost (hard stop)")
        elif peaks[symbol] >= TRAIL_ARM and move <= TRAIL_LOCK:
            stopped.add(symbol)
            log(f"STOP {symbol}: peaked {peaks[symbol]:+.2%}, back to "
                f"{move:+.2%} (trailing lock)")
    return stopped


# --------------------------------------------------------------------------
# One trading cycle
# --------------------------------------------------------------------------

def run_cycle(*, live: bool, commit8: str, state: State, venue: Venue) -> dict:
    now = utcnow()
    account = venue.account()
    equity = float(account["equity"])
    instruments = venue.instruments()
    positions = {p["symbol"]: p for p in venue.positions()
                 if p["symbol"] in ASSETS}
    signals = []
    prices: dict[str, float] = {}
    for symbol, (pair, _cap) in ASSETS.items():
        closes = hourly_closes(pair)
        sig = trend_signal(symbol, closes)
        signals.append(sig)
        # Prefer the venue mark for held positions; spot close otherwise.
        pos = positions.get(symbol)
        prices[symbol] = float(pos["mark_price"]) if pos and pos.get("mark_price") \
            else sig.price
    log(f"equity ${equity:,.2f} | " + " ".join(
        f"{s.symbol.split('-')[0]} px={s.price:,.2f} score={s.score:+.2f} "
        f"vol={s.vol_daily:.1%}" for s in signals))
    for symbol, pos in positions.items():
        log(f"  held {symbol} qty={pos['qty']} avg={pos['avg_cost']} "
            f"mark={pos.get('mark_price')} uPnL={pos.get('unrealized_pnl')} "
            f"liq={pos.get('liquidation_price')}")

    # --- brakes -----------------------------------------------------------
    today = now.strftime("%Y-%m-%d")
    if state.data.get("day") != today:
        state.data["day"] = today
        state.data["day_start_equity"] = equity
    state.data["peak_equity"] = max(float(state.data.get("peak_equity") or 0), equity)
    day_start = float(state.data["day_start_equity"]) or equity
    day_ret = equity / day_start - 1.0
    peak_dd = equity / state.data["peak_equity"] - 1.0 if state.data["peak_equity"] else 0.0
    de_risk = 1.0
    allow_opens = True
    if day_ret <= -DAY_BRAKE_FLAT:
        de_risk, allow_opens = 0.0, False
        state.data["pause_until"] = datetime.fromtimestamp(
            now.timestamp() + 12 * 3600, tz=timezone.utc).isoformat()
        log(f"DAY BRAKE: {day_ret:+.2%} today -> flatten, pause 12h")
    elif day_ret <= -DAY_BRAKE_HALVE:
        de_risk = 0.5
        log(f"day brake: {day_ret:+.2%} today -> targets halved")
    if peak_dd <= -PEAK_BRAKE:
        de_risk, allow_opens = 0.0, False
        state.data["pause_until"] = datetime.fromtimestamp(
            now.timestamp() + 24 * 3600, tz=timezone.utc).isoformat()
        log(f"PEAK BRAKE: {peak_dd:+.2%} from peak -> flatten, pause 24h")
    pause_until = state.data.get("pause_until") or ""
    if pause_until and now < datetime.fromisoformat(pause_until):
        de_risk, allow_opens = 0.0, False
        log(f"paused until {pause_until}: holding flat")

    # --- deadline schedule --------------------------------------------------
    hours_left = (DEADLINE - now).total_seconds() / 3600.0
    if hours_left <= 2:
        de_risk, allow_opens = 0.0, False
        log(f"T-{hours_left:.1f}h: final flatten")
    elif hours_left <= 6:
        de_risk = min(de_risk, 0.5)
        log(f"T-{hours_left:.1f}h: targets halved")
    elif hours_left <= 12:
        allow_opens = False
        log(f"T-{hours_left:.1f}h: no new opens")

    targets = target_weights(signals, de_risk=de_risk)
    log("targets " + " ".join(f"{k.split('-')[0]}={v:+.1%}" for k, v in targets.items())
        + f" gross={sum(abs(v) for v in targets.values()):.1%}")

    stopped = stopped_symbols(positions, prices, state)
    orders = plan_orders(equity=equity, targets=targets, positions=positions,
                         prices=prices, instruments=instruments,
                         allow_opens=allow_opens, stopped=stopped)

    # --- fill-count insurance near the end ---------------------------------
    fills = [f for f in venue.fills()
             if f.get("asset_class") == "crypto"
             and str(f.get("symbol", "")).endswith("-PERP.HYPERLIQUID")]
    log(f"perp fills so far: {len(fills)} (gate >= 10)")
    if (hours_left <= 24 and len(fills) < MIN_FILLS_TARGET and not orders
            and de_risk > 0):
        # One small tagged slice in the strongest signal direction; the next
        # cycle trims it back.  Each leg is a real fill toward the gate.
        best = max(signals, key=lambda s: abs(s.score))
        symbol = best.symbol
        qty = clamp_qty(0.02 * equity, prices[symbol], instruments[symbol])
        held = float(positions[symbol]["qty"]) if symbol in positions else 0.0
        side = "buy" if (best.score >= 0) == (held >= 0) else "sell"
        effect = "open" if held == 0 or (held > 0) == (side == "buy") else "close"
        if effect == "close":
            qty = min(qty, Decimal(str(abs(held))))
        if qty > 0:
            orders = [PlannedOrder(symbol, side, qty, effect,
                                   "fill-count insurance slice")]
            log(f"fill insurance: {side} {qty} {symbol} ({effect})")

    sent = []
    for order in orders:
        if not live:
            log(f"DRY-RUN would send {order.side} {order.qty} {order.symbol} "
                f"({order.position_effect}) — {order.reason}")
            continue
        seq = state.next_seq()
        client_id = f"mf1.{commit8}.{seq}"
        status, payload = venue.place_order(order.body(client_id))
        if status == 422:
            details = (payload.get("details") or {})
            max_qty = details.get("max_qty")
            log(f"REFUSED {client_id} {order.symbol}: {json.dumps(payload)[:300]}")
            if max_qty and order.position_effect == "open":
                clamped = min(order.qty, Decimal(str(max_qty)))
                increment = Decimal(str(instruments[order.symbol].get(
                    "qty_increment") or "0.00001"))
                clamped = (clamped / increment).to_integral_value(
                    rounding=ROUND_DOWN) * increment
                if clamped > 0:
                    seq = state.next_seq()
                    client_id = f"mf1.{commit8}.{seq}"
                    retry = PlannedOrder(order.symbol, order.side, clamped,
                                         order.position_effect,
                                         order.reason + " (cap-clamped retry)")
                    status, payload = venue.place_order(retry.body(client_id))
                    order = retry
        log(f"order {client_id} {order.side} {order.qty} {order.symbol} "
            f"({order.position_effect}) -> {status} "
            f"{json.dumps(payload.get('order', payload))[:240]}")
        sent.append({"client_order_id": client_id, "symbol": order.symbol,
                     "side": order.side, "qty": str(order.qty),
                     "status": status})
    state.data["history"] = (state.data.get("history") or [])[-199:] + [{
        "at": now.isoformat(), "equity": equity, "fills": len(fills),
        "targets": targets, "sent": sent, "live": live,
    }]
    state.save()
    return {"equity": equity, "fills": len(fills), "orders": len(orders),
            "sent": sent, "targets": targets}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true",
                        help="actually send orders (default: dry-run)")
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit (default behaviour)")
    parser.add_argument("--loop-minutes", type=float, default=0.0,
                        help="repeat cycles every N minutes instead of once")
    parser.add_argument("--state", default=os.environ.get(
        "PERPS_STATE_FILE",
        str(Path.home() / ".predicted" / "perps-week-state.json")))
    args = parser.parse_args(argv)

    commit8 = os.environ.get("COMMIT8", "").strip().lower()
    if args.live and not (len(commit8) == 8
                          and all(c in "0123456789abcdef" for c in commit8)):
        log("REFUSING live trading: COMMIT8 env must be the first 8 hex "
            "chars of the submitted commit (order tag mf1.<commit8>.<n>)")
        return 2
    if utcnow() > DEADLINE and args.live:
        log("race deadline passed; not trading")
        return 0
    venue = Venue(load_api_key())
    state = State(Path(args.state))
    while True:
        try:
            result = run_cycle(live=args.live, commit8=commit8 or "dryrun00",
                               state=state, venue=venue)
            log(f"cycle done: equity ${result['equity']:,.2f} "
                f"fills={result['fills']} orders={result['orders']}")
        except Exception as err:   # one bad cycle must not kill the bot
            log(f"cycle error: {type(err).__name__}: {err}")
            if not args.loop_minutes:
                return 1
        if not args.loop_minutes:
            return 0
        time.sleep(args.loop_minutes * 60.0)


if __name__ == "__main__":
    sys.exit(main())
