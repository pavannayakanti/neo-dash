import ast
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import clock
from charges import ChargeModel
from paper_desk import PaperDesk, replay_rules
from universe import Instrument


class PaperDeskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ins = Instrument("TEST", "Test")
        self.now = datetime(2026, 12, 29, 10, 0, tzinfo=clock.IST)
        self.clock_patch = patch("paper_desk.clock.now", return_value=self.now)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.desk = PaperDesk([self.ins], Path(self.temp.name))

    def quote(self, px=100, bid=None, ask=None, timestamp=None):
        when = timestamp or self.now.isoformat()
        return {"symbol": "TEST", "price": px, "bid": bid or px, "ask": ask or px,
                "time": when[11:19], "date": when[:10], "timestamp": when, "fresh": True, "pct": 1.0}

    def test_round_trip_charges_match_configured_examples(self):
        charges = ChargeModel({
            "brk_delivery_pct": .20, "brk_intraday_flat": 10, "brk_intraday_pct": .05,
            "dp_charge": 30, "sebi_per_cr": 10, "gst": .18,
            "stt": {"delivery": (.1, .1), "intraday": (0, .025), "futures": (0, .05)},
            "txn": {"delivery": .00307, "intraday": .00307, "futures": .00183},
            "stamp": {"delivery": .015, "intraday": .003, "futures": .002},
        })
        intraday_total = charges.leg("cash", "MIS", "B", 5000)["total"] + \
            charges.leg("cash", "MIS", "S", 5000)["total"]
        self.assertAlmostEqual(intraday_total, 7.67, delta=.02)
        delivery = charges.round_trip("cash", "CNC", "B", 100, 100, 50)
        self.assertAlmostEqual(delivery["charges"]["total"], 70.12, delta=.02)

    def test_stop_gap_fills_at_current_bid_not_stop(self):
        self.desk.prices["TEST"] = self.quote(100, bid=100, ask=100)
        self.desk._enter("L1", "TEST", self.desk.prices["TEST"], "MIS")
        trade = self.desk.trades[0]
        self.desk._manage_open(self.quote(96, bid=96, ask=96))
        self.assertEqual(trade["exit_reason"], "STOP")
        self.assertLess(trade["exit_price"], trade["stop"])
        self.assertAlmostEqual(trade["exit_price"], 96 * (1 - self.desk.slippage), places=3)

    def test_intraday_trade_is_closed_at_1500(self):
        q = self.quote(100)
        self.desk.prices["TEST"] = q
        self.desk._enter("L1", "TEST", q, "MIS")
        trade = self.desk.trades[0]
        later = self.quote(101, timestamp="2026-12-29T15:00:00+05:30")
        self.desk._manage_open(later)
        self.assertEqual(trade["exit_reason"], "15:00-EXIT")

    def test_losses_block_new_buys_and_exits_remain_available(self):
        self.desk.daily_loss_limit = 10
        self.desk.monthly_loss_limit = 10
        q = self.quote(100)
        self.desk.prices["TEST"] = q
        self.desk._enter("L1", "TEST", q, "MIS")
        trade = self.desk.trades[0]
        self.desk._close(trade, self.quote(80), "STOP")
        self.assertTrue(self.desk._is_loss_blocked("2026-12-29"))
        count = len(self.desk.trades)
        self.desk._enter("L2", "TEST", self.quote(80), "MIS")
        self.assertEqual(len(self.desk.trades), count)

    def test_resistance_filter_tracks_counterfactual_without_changing_cash(self):
        self.desk.filter_enabled = True
        self.desk.set_resistance_zones({"TEST": [{"score": 70, "bottom": 101, "top": 102}]})
        q = self.quote(100)
        self.desk._enter("L1", "TEST", q, "MIS")
        self.assertEqual(self.desk.trades, [])
        self.assertEqual(self.desk.cash, self.desk.initial_capital)
        skipped = self.desk.skipped[0]
        self.desk._manage_open(self.quote(99))
        self.assertEqual(skipped["status"], "CLOSED")
        comparison = self.desk.summary()["filter_comparison"]["L1"]
        self.assertEqual(comparison["with_filter"]["total"], 0)
        self.assertEqual(comparison["without_filter"]["total"], 1)

    def test_account_restarts_with_cash_trades_and_pause_state(self):
        q = self.quote(100)
        self.desk.prices["TEST"] = q
        self.desk._enter("L1", "TEST", q, "MIS")
        self.desk.toggle_pause(True)
        restarted = PaperDesk([self.ins], Path(self.temp.name))
        self.assertEqual(restarted.cash, self.desk.cash)
        self.assertEqual(restarted.trades, self.desk.trades)
        self.assertTrue(restarted.paused)

    def test_stale_price_is_ignored(self):
        stale = {"symbol": "TEST", "kind": "cash", "ltp": 100, "fresh": False,
                 "last_trade_time": "2026-12-28T15:00:00+05:30"}
        self.desk.on_tick(stale)
        self.assertNotIn("TEST", self.desk.prices)
        self.assertEqual(self.desk.trades, [])

    def test_no_broker_order_method_can_be_called_from_paper_services(self):
        for filename in ("paper_desk.py", "scanner.py"):
            tree = ast.parse((Path(__file__).parents[1] / filename).read_text())
            calls = [node.func.attr for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
            self.assertFalse({"place_order", "modify_order", "cancel_order"} & set(calls), filename)

    def test_replay_does_not_change_closed_trade_when_later_bars_change(self):
        bars = []
        start = datetime(2026, 12, 29, 9, 15)
        for i in range(24):
            stamp = start + timedelta(minutes=5 * i)
            px = 100.0 if i < 3 else 101.0 if i == 3 else 100.4
            bars.append({"date": "2026-12-29", "time": stamp.isoformat(),
                         "open": px, "high": px, "low": px, "close": px, "volume": 100})
        bars[3].update({"open": 100, "high": 102, "low": 100, "close": 101.5})
        bars[4].update({"open": 101.5, "high": 102, "low": 98, "close": 99})
        original = replay_rules({"TEST": bars})
        changed = [dict(b) for b in bars]
        for bar in changed[6:]:
            bar.update({"open": 130, "high": 140, "low": 120, "close": 135})
        altered = replay_rules({"TEST": changed})
        self.assertTrue(original)
        first = original[0]
        same = next(t for t in altered if t["finger"] == first["finger"])
        self.assertEqual((same["entry_time"], same["exit_time"], same["reason"], same["net"]),
                         (first["entry_time"], first["exit_time"], first["reason"], first["net"]))

    def test_replay_counts_stop_target_same_candle_as_loss(self):
        start = datetime(2026, 12, 29, 9, 15)
        bars = []
        for i in range(24):
            stamp = start + timedelta(minutes=5 * i)
            px = 100.0 if i < 3 else 101.0 if i == 3 else 100.4
            bars.append({"date": "2026-12-29", "time": stamp.isoformat(),
                         "open": px, "high": px, "low": px, "close": px, "volume": 100})
        bars[3].update({"open": 100, "high": 102, "low": 100, "close": 101.5})
        bars[4].update({"open": 101.5, "high": 102, "low": 101, "close": 101.5})
        bars[5].update({"open": 101.5, "high": 104, "low": 99, "close": 102})
        trades = replay_rules({"TEST": bars})
        self.assertTrue(trades)
        self.assertEqual(trades[0]["reason"], "STOP")
        self.assertLess(trades[0]["net"], 0)


if __name__ == "__main__":
    unittest.main()
