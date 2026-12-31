import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import clock
from feed import _fresh_trade_time
from paper_desk import FINGERS, PaperDesk
from universe import Instrument

NOW = datetime(2026, 12, 29, 12, 42, 48, tzinfo=clock.IST)


class TradeTimeTests(unittest.TestCase):
    def setUp(self):
        p = patch("clock.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_kotak_unix_seconds_are_accepted(self):
        """The bug: Kotak sends an integer, which was rejected, so every stock looked stale."""
        stamp, ok = _fresh_trade_time(int(NOW.timestamp()))
        self.assertTrue(ok)
        self.assertEqual(stamp, "2026-12-29T12:42:48+05:30")

    def test_milliseconds_text_and_datetime(self):
        for v in (int(NOW.timestamp() * 1000), str(int(NOW.timestamp())), NOW.isoformat(), "12:42:48", NOW):
            self.assertTrue(_fresh_trade_time(v)[1], v)

    def test_quiet_stock_that_traded_today_is_current(self):
        self.assertTrue(_fresh_trade_time(int((NOW - timedelta(minutes=9)).timestamp()))[1])

    def test_yesterday_never_traded_and_junk_are_rejected(self):
        for v in (int((NOW - timedelta(days=1)).timestamp()), 0, -2209008600, None, "", "junk"):
            self.assertFalse(_fresh_trade_time(v)[1], v)


class QuietStockTests(unittest.TestCase):
    def setUp(self):
        p = patch("clock.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.desk = PaperDesk([Instrument("TEST", "Test")], Path(t.name))

    def tick(self, traded, px=100, now=NOW):
        self.desk.on_tick({"symbol": "TEST", "kind": "cash", "ltp": px, "fresh": True, "volume": 1,
                           "last_trade_time": traded.isoformat(), "timestamp": now.isoformat()})

    def test_old_trade_updates_price_but_builds_no_candle(self):
        self.tick(NOW - timedelta(minutes=20))
        self.assertEqual(self.desk.prices["TEST"]["price"], 100)
        self.assertEqual(self.desk._building, {})

    def test_exit_follows_the_real_time_for_a_quiet_stock(self):
        self.tick(NOW)
        self.desk._enter("L1", "TEST", self.desk.prices["TEST"], "MIS")
        self.tick(NOW.replace(hour=14, minute=50), now=NOW.replace(hour=15, minute=0, second=1))
        self.assertEqual(self.desk.trades[0]["exit_reason"], "15:00-EXIT")

    def test_a_silent_stock_goes_stale_and_cannot_be_bought(self):
        self.tick(NOW)
        with patch("clock.now", return_value=NOW + timedelta(seconds=61)):
            self.desk.mark_stale(older_than=60)
        self.assertFalse(self.desk.prices["TEST"]["fresh"])
        with patch("paper_desk._bar_signal", return_value=True):
            self.desk.bars["TEST"] = [{"date": "2026-12-29", "time": "2026-12-29T12:35"}]
            self.desk._evaluate_intraday("2026-12-29", "2026-12-29T12:35")
        self.assertEqual(self.desk.trades, [])

    def test_hands_data(self):
        views = self.desk.summary()["fingers"]
        self.assertEqual([v["id"] for v in views], list(FINGERS))
        self.assertTrue(all(v["pos"] is None for v in views))
        self.tick(NOW)
        self.desk._enter("L1", "TEST", self.desk.prices["TEST"], "MIS")
        pos = self.desk.summary()["fingers"][0]["pos"]
        q, cash = self.desk.prices["TEST"], self.desk.cash
        self.desk._close(self.desk.trades[0], q, "MANUAL-CLOSE")
        self.assertAlmostEqual(pos["net"], self.desk.trades[0]["net"], delta=.02)
        self.assertAlmostEqual(self.desk.balance_history()[-1][1], self.desk.cash, delta=.02)


class StrongestStockTests(unittest.TestCase):
    """prices: symbol -> (previous close, price now). Every stock matches the rule."""

    def run_rule(self, prices, daily=False):
        now = NOW.replace(hour=14, minute=50) if daily else NOW
        p = patch("clock.now", return_value=now)
        p.start()
        self.addCleanup(p.stop)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        desk = PaperDesk([Instrument(s, "Test") for s in prices], Path(t.name))
        desk._swing_checked.add("2026-12-29")
        for s, (prev, px) in prices.items():
            desk.on_tick({"symbol": s, "kind": "cash", "ltp": px, "prev_close": prev, "fresh": True, "volume": 1,
                          "last_trade_time": now.isoformat(), "timestamp": now.isoformat()})
            desk.bars[s] = [{"date": "2026-12-29", "time": "2026-12-29T12:35", "open": px, "high": px, "low": px, "close": px, "volume": 1}]
        only = lambda finger, _bars: finger in ("L1", "R1")
        with patch("paper_desk._bar_signal", side_effect=only), patch("paper_desk._daily_signals", side_effect=only):
            if daily:
                desk._swing_checked.clear()
                desk._check_swing(now.date(), now.time())
            else:
                desk._evaluate_intraday("2026-12-29", "2026-12-29T12:35")
        return desk

    def test_buys_the_biggest_riser_not_the_first(self):
        prices = {"FIRST": (100, 101), "BEST": (200, 208), "DOWN": (100, 95)}
        for daily in (False, True):
            self.assertEqual([t["symbol"] for t in self.run_rule(prices, daily).trades], ["BEST"], daily)

    def test_all_falling_picks_the_smallest_fall(self):
        self.assertEqual(self.run_rule({"A": (100, 95), "B": (100, 99)}).trades[0]["symbol"], "B")

    def test_skips_a_stock_too_expensive_for_one_trade(self):
        self.assertEqual(self.run_rule({"CHEAP": (100, 101), "DEAR": (8000, 9000)}).trades[0]["symbol"], "CHEAP")

    def test_skips_a_stock_already_held(self):
        desk = self.run_rule({"A": (100, 101), "B": (100, 105)})
        self.assertEqual(desk._strongest([(5, "B", desk.prices["B"]), (1, "A", desk.prices["A"])])[0], "A")


if __name__ == "__main__":
    unittest.main()
