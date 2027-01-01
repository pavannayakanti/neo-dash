import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import clock
import smart_algos as sa
from paper_desk import FINGERS, PaperDesk, replay_rules
from universe import Instrument

NOW = datetime(2026, 12, 29, 11, 0, tzinfo=clock.IST)
DAY = "2026-12-29"


def bars(n=20, px=100.0, move=.5):
    return [{"date": DAY, "time": f"{DAY}T{10 + i // 12:02d}:{i % 12 * 5:02d}", "open": px, "high": px + move / 2, "low": px - move / 2, "close": px, "volume": 100} for i in range(n)]


class RuleTests(unittest.TestCase):
    def test_mood(self):
        for up, want in ((30, "Rising"), (25, "Mixed"), (17, "Falling"), (7, "Falling")):
            self.assertEqual(sa.market_mood([1] * up + [-1] * (50 - up))["mood"], want, up)
        self.assertEqual(sa.market_mood([1] * 19)["mood"], "Unknown")

    def test_every_rule_can_buy_somewhere_and_is_named(self):
        self.assertEqual(set(sa.SHORT), set(FINGERS))
        self.assertEqual(sa.ALLOWED["Rising"], set(FINGERS))

    def test_adaptive_levels_stay_in_range(self):
        for move, stop in ((.01, .5), (.5, 1.0), (5, 1.5)):
            got = sa.adaptive_levels("MIS", bars(move=move))
            self.assertAlmostEqual(got[0], stop, 6)
            self.assertAlmostEqual(got[1], stop * 2, 6)
        self.assertIsNone(sa.adaptive_levels("MIS", bars(5)))

    def test_trailing_stop_only_rises_and_stays_below_price(self):
        f = lambda stop, best: sa.trailed_stop(100, 99, stop, best, .15)
        self.assertEqual(f(99, 100.9), 99)
        self.assertAlmostEqual(f(99, 101), 100.15)
        self.assertAlmostEqual(f(100.15, 101.8), 100.8)
        self.assertEqual(f(100.8, 101.2), 100.8)
        self.assertLess(sa.trailed_stop(100, 99, 99, 101, 5), 101)

    def test_bench(self):
        self.assertTrue(sa.benched({"total": 30, "net": -1}))
        self.assertFalse(sa.benched({"total": 29, "net": -500}))
        self.assertFalse(sa.benched({"total": 90, "net": 1}))


class DeskTests(unittest.TestCase):
    def setUp(self):
        p = patch("clock.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.names = [f"S{i}" for i in range(30)]
        self.desk = self.make()

    def make(self):
        d = PaperDesk([Instrument(s, "Test") for s in self.names], self.base)
        d.bars = {s: bars() for s in self.names}
        return d

    def quote(self, s, px=100, pct=1.0):
        return {"symbol": s, "price": px, "bid": px, "ask": px, "time": "11:00:00", "date": DAY, "timestamp": NOW.isoformat(), "fresh": True, "pct": pct}

    def market(self, up):
        self.desk.prices = {s: self.quote(s, pct=1 if i < up else -1) for i, s in enumerate(self.names)}

    def signal(self, finger="L1"):
        self.desk._last_signal = {}
        with patch("paper_desk._bar_signal", side_effect=lambda f, b: f == finger):
            self.desk._evaluate_intraday(DAY, f"{DAY}T10:55")

    def test_falling_market_holds_the_rule_back_and_follows_the_trade(self):
        self.market(5)
        self.signal()
        self.signal()
        self.assertEqual(self.desk.trades, [])
        self.assertEqual([(t["finger"], t["kind"]) for t in self.desk.skipped], [("L1", "mood")])
        self.assertIn("5 of 30 stocks up", self.desk.skipped[0]["reason"])
        self.assertTrue(self.desk.finger_views()[0]["hold"])
        self.desk._manage_open(self.quote("S0", 90))
        self.assertLess(self.desk.summary()["smart"]["helped"]["mood"]["net"], 0)
        self.desk.set_algo("mood", False)
        self.signal()
        self.assertEqual(len(self.desk.trades), 1)

    def test_card_shows_the_stock_it_was_stopped_from_buying(self):
        self.assertIsNone(self.desk.finger_views()[0]["watch"])
        self.market(5)
        self.signal()
        cash, view = self.desk.cash, self.desk.finger_views()[0]
        self.assertEqual((view["pos"], view["watch"]["sym"], view["watch"]["done"]), (None, "S0", False))
        self.assertIn("market falling", view["watch"]["reason"])
        open_net = view["watch"]["net"]
        self.desk._close_skipped(self.desk.skipped[0], self.desk.prices["S0"], "15:00-EXIT")
        after = self.desk.finger_views()[0]["watch"]
        self.assertTrue(after["done"])
        self.assertAlmostEqual(after["net"], open_net, delta=.02)
        self.assertEqual(self.desk.cash, cash)
        self.desk.skipped[0]["opened"] = "2026-12-28T10:00:00+05:30"      # a finished one from another day is not shown
        self.assertIsNone(self.desk.finger_views()[0]["watch"])
        self.desk.set_algo("mood", False)
        self.signal()
        self.assertIsNone(self.desk.finger_views()[0]["watch"])           # a real trade takes its place

    def test_trade_records_the_algorithms_used(self):
        self.market(28)
        self.signal()
        t = self.desk.trades[0]
        self.assertEqual([k for k, _ in t["why"]], ["rule", "mood", "stops"])
        self.assertEqual(t["algos"], ["mood", "stops", "trail"])
        self.assertAlmostEqual(t["stop"], t["entry_price"] * .99, 3)
        self.assertEqual(self.desk.finger_views()[0]["pos"]["why"], t["why"])

    def test_wide_stop_means_a_smaller_trade_with_the_same_risk(self):
        self.market(28)
        self.desk.bars = {s: bars(move=5) for s in self.names}
        wide = self.desk._levels("S0", self.quote("S0"), "MIS")
        self.desk.set_algo("stops", False)
        fixed = self.desk._levels("S0", self.quote("S0"), "MIS")
        self.assertEqual((wide["stop_pct"], fixed["stop_pct"]), (1.5, .7))
        risk = lambda p: p["qty"] * (p["entry"] - p["stop"])
        self.assertLess(wide["qty"], fixed["qty"])
        self.assertLessEqual(risk(wide), self.desk.trade_value * .007)

    def test_trailing_stop_locks_in_and_is_named_on_exit(self):
        self.market(28)
        self.signal()
        t = self.desk.trades[0]
        entry = t["entry_price"]
        self.desk._manage_open(self.quote("S0", entry * 1.012))
        self.assertGreater(t["stop"], entry)
        self.assertEqual(t["moves"], 1)
        kept = t["stop"]
        self.desk._manage_open(self.quote("S0", entry * 1.006))
        self.assertEqual(t["stop"], kept)
        self.desk._manage_open(self.quote("S0", kept - .01))
        self.assertEqual(t["exit_reason"], "TRAILING-STOP")

    def test_switches_survive_a_restart_and_reject_unknown_names(self):
        self.desk.set_algo("trail", False)
        self.assertFalse(self.make().algos["trail"])
        with self.assertRaises(ValueError):
            self.desk.set_algo("place_order", True)

    def test_everything_off_matches_the_old_fixed_settings(self):
        for k in self.desk.algos:
            self.desk.set_algo(k, False)
        self.market(5)
        self.signal()
        t = self.desk.trades[0]
        self.assertAlmostEqual(t["stop"], t["entry_price"] * .993, 3)
        self.assertAlmostEqual(t["target"], t["entry_price"] * 1.014, 3)
        self.desk._manage_open(self.quote("S0", t["entry_price"] * 1.012))
        self.assertAlmostEqual(t["stop"], t["entry_price"] * .993, 3)

    def test_smart_replay_never_sees_the_future(self):
        import random
        r = random.Random(4)
        data = {}
        for s in self.names[:24]:
            p, rows = 500.0, []
            for d in range(1, 7):
                for m in range(75):
                    o, p, t = p, p * (1 + r.gauss(0, .002)), 555 + 5 * m
                    rows.append({"date": f"2026-12-0{d}", "time": f"2026-12-0{d}T{t // 60:02d}:{t % 60:02d}:00+05:30", "open": o, "high": max(o, p), "low": min(o, p), "close": p, "volume": r.randint(100, 900)})
            data[s] = rows
        early = lambda rows: [(t["symbol"], t["finger"], t["entry"], t["net"]) for t in rows if str(t["exit_time"])[:10] < "2026-12-05"]
        before = early(replay_rules(data, clever=True))
        changed = {s: [{**b, **({k: b[k] * 1.4 for k in ("open", "high", "low", "close")} if b["date"] >= "2026-12-05" else {})} for b in rows] for s, rows in data.items()}
        self.assertTrue(before)
        self.assertEqual(before, early(replay_rules(changed, clever=True)))


if __name__ == "__main__":
    unittest.main()
