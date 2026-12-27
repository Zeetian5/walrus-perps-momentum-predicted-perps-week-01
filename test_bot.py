#!/usr/bin/env python3
"""Offline unit tests: signal, sizing caps, order planning, bind nonce.

Run: python3 -m unittest test_bot -v   (no network, no credentials)
"""

import math
import unittest
from decimal import Decimal

import bind as bind_mod
import bot

INSTRUMENTS = {
    "BTC-PERP.HYPERLIQUID": {"qty_increment": "0.00001", "min_qty": "0.00001"},
    "ETH-PERP.HYPERLIQUID": {"qty_increment": "0.0001", "min_qty": "0.0001"},
    "SOL-PERP.HYPERLIQUID": {"qty_increment": "0.01", "min_qty": "0.01"},
}
PRICES = {"BTC-PERP.HYPERLIQUID": 50000.0,
          "ETH-PERP.HYPERLIQUID": 1600.0,
          "SOL-PERP.HYPERLIQUID": 60.0}


def series(start: float, hourly: float, n: int = 350) -> list[float]:
    return [start * (1.0 + hourly) ** i for i in range(n)]


class SignalTests(unittest.TestCase):
    def test_uptrend_scores_long(self):
        sig = bot.trend_signal("BTC-PERP.HYPERLIQUID", series(40000, 0.0015))
        self.assertGreater(sig.score, 0.5)

    def test_downtrend_scores_short(self):
        sig = bot.trend_signal("BTC-PERP.HYPERLIQUID", series(60000, -0.0015))
        self.assertLess(sig.score, -0.5)

    def test_flat_scores_zero(self):
        sig = bot.trend_signal("BTC-PERP.HYPERLIQUID", series(50000, 0.0))
        self.assertEqual(sig.score, 0.0)


class SizingTests(unittest.TestCase):
    def _signals(self, score: float, vol: float = 0.025):
        return [bot.Signal(sym, PRICES[sym], score, vol) for sym in bot.ASSETS]

    def test_gross_never_exceeds_hard_cap(self):
        weights = bot.target_weights(self._signals(1.0, vol=0.01))
        self.assertLessEqual(sum(abs(w) for w in weights.values()),
                             bot.GROSS_CAP + 1e-9)

    def test_mixed_signals_use_soft_cap(self):
        signals = self._signals(1.0, vol=0.01)
        signals[2].score = -1.0
        weights = bot.target_weights(signals)
        self.assertLessEqual(sum(abs(w) for w in weights.values()),
                             bot.GROSS_SOFT + 1e-9)

    def test_high_vol_shrinks_size(self):
        calm = bot.target_weights(self._signals(0.8, vol=0.015))
        wild = bot.target_weights(self._signals(0.8, vol=0.06))
        self.assertLess(abs(wild["BTC-PERP.HYPERLIQUID"]),
                        abs(calm["BTC-PERP.HYPERLIQUID"]))

    def test_de_risk_zero_is_flat(self):
        weights = bot.target_weights(self._signals(1.0), de_risk=0.0)
        self.assertTrue(all(w == 0.0 for w in weights.values()))


class PlanTests(unittest.TestCase):
    def plan(self, targets, positions, allow_opens=True, stopped=()):
        return bot.plan_orders(equity=100_000.0, targets=targets,
                               positions=positions, prices=PRICES,
                               instruments=INSTRUMENTS,
                               allow_opens=allow_opens, stopped=set(stopped))

    def test_opening_slice_capped_at_15pct_equity(self):
        orders = self.plan({"BTC-PERP.HYPERLIQUID": 0.45}, {})
        self.assertEqual(len(orders), 1)
        notional = float(orders[0].qty) * PRICES["BTC-PERP.HYPERLIQUID"]
        self.assertLessEqual(notional, 0.15 * 100_000 + 1)
        self.assertEqual(orders[0].position_effect, "open")
        self.assertEqual(orders[0].side, "buy")

    def test_short_open_is_a_sell(self):
        orders = self.plan({"ETH-PERP.HYPERLIQUID": -0.40}, {})
        self.assertEqual(orders[0].side, "sell")

    def test_exit_closes_exact_held_qty(self):
        positions = {"SOL-PERP.HYPERLIQUID": {"qty": "-123.45",
                                              "avg_cost": "61.0"}}
        orders = self.plan({"SOL-PERP.HYPERLIQUID": 0.0}, positions)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].qty, Decimal("123.45"))
        self.assertEqual(orders[0].side, "buy")
        self.assertEqual(orders[0].position_effect, "close")

    def test_flip_closes_first_never_crosses(self):
        positions = {"BTC-PERP.HYPERLIQUID": {"qty": "0.5",
                                              "avg_cost": "49000"}}
        orders = self.plan({"BTC-PERP.HYPERLIQUID": -0.30}, positions)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].position_effect, "close")
        self.assertEqual(orders[0].qty, Decimal("0.5"))

    def test_no_opens_when_disallowed(self):
        orders = self.plan({"BTC-PERP.HYPERLIQUID": 0.45}, {},
                           allow_opens=False)
        self.assertEqual(orders, [])

    def test_small_delta_inside_band_ignored(self):
        positions = {"BTC-PERP.HYPERLIQUID": {"qty": "0.8",
                                              "avg_cost": "49000"}}
        orders = self.plan({"BTC-PERP.HYPERLIQUID": 0.42}, positions)
        self.assertEqual(orders, [])

    def test_stopped_symbol_exits(self):
        positions = {"ETH-PERP.HYPERLIQUID": {"qty": "10",
                                              "avg_cost": "1700"}}
        orders = self.plan({"ETH-PERP.HYPERLIQUID": 0.40}, positions,
                           stopped={"ETH-PERP.HYPERLIQUID"})
        self.assertEqual(orders[0].position_effect, "close")
        self.assertEqual(orders[0].qty, Decimal("10"))

    def test_order_body_shape_and_tag(self):
        order = bot.PlannedOrder("BTC-PERP.HYPERLIQUID", "buy",
                                 Decimal("0.25"), "open", "test")
        body = order.body("mf1.deadbeef.7")
        self.assertEqual(body["client_order_id"], "mf1.deadbeef.7")
        self.assertEqual(body["asset_class"], "crypto")
        self.assertTrue(body["symbol"].endswith("-PERP.HYPERLIQUID"))
        self.assertEqual(body["qty"], "0.25")


class StopTests(unittest.TestCase):
    def test_hard_stop_long_and_short(self):
        state = bot.State.__new__(bot.State)
        state.data = {"favourable_peak": {}}
        positions = {
            "BTC-PERP.HYPERLIQUID": {"qty": "0.5", "avg_cost": "54000"},
            "ETH-PERP.HYPERLIQUID": {"qty": "-10", "avg_cost": "1500"},
        }
        stopped = bot.stopped_symbols(positions, PRICES, state)
        self.assertEqual(stopped, set(positions))

    def test_small_adverse_move_not_stopped(self):
        state = bot.State.__new__(bot.State)
        state.data = {"favourable_peak": {}}
        positions = {"BTC-PERP.HYPERLIQUID": {"qty": "0.5",
                                              "avg_cost": "51000"}}
        self.assertEqual(bot.stopped_symbols(positions, PRICES, state), set())


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind_mod.bind_nonce("predicted-perps-week-01",
                                    "01a22307-dc05-701c-9c9a-a7b3ac58a8a2",
                                    "agt_example")
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bind_mod.bind_nonce(
            "predicted-perps-week-01",
            "01a22307-dc05-701c-9c9a-a7b3ac58a8a2", "agt_example"))
        self.assertTrue(all(c in "abcdefghijklmnopqrstuvwxyz234567"
                            for c in nonce[4:]))


if __name__ == "__main__":
    unittest.main()
