import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import clock
import daily_goal as dg
from paper_desk import PaperDesk
from plan import Plan
from universe import Instrument

D = date(2027, 1, 1)


class PlanTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.plan = Plan(self.base)

    def test_split_adds_up_and_uses_whole_units(self):
        d = self.plan.due(D, 290)
        self.assertEqual((d["amount"], d["units"]), (100000, 103))
        self.assertAlmostEqual(d["nifty"] + d["savings"], 100000)

    def test_one_entry_a_month_then_the_monthly_amount_with_raises(self):
        self.plan.configure({"monthly": 20000, "step": 10})
        self.plan.add(100000, D, 290)
        with self.assertRaises(ValueError):
            self.plan.add(100000, D, 290)
        self.assertEqual(self.plan.due(date(2027, 2, 3), 290)["amount"], 20000)
        self.assertEqual(self.plan.due(date(2028, 1, 3), 290)["amount"], 22000)
        again = Plan(self.base)
        self.assertEqual((again.entries, again.settings), (self.plan.entries, self.plan.settings))

    def test_value_follows_the_price_and_savings_grow(self):
        self.plan.add(100000, D, 290)
        s = self.plan.summary(date(2028, 1, 1), 319)
        self.assertAlmostEqual(s["nifty"], 103 * 319)
        self.assertAlmostEqual(s["savings"], (100000 - 103 * 290) * 1.05, 1)

    def test_yearly_move_restores_the_mix_and_keeps_the_total(self):
        self.plan.add(100000, D, 290)
        self.assertIsNone(self.plan.rebalance(date(2027, 12, 31), 580))
        day = date(2028, 1, 3)
        before = self.plan.summary(day, 580)["value"]
        self.plan.move(day, 580)
        s = self.plan.summary(day, 580)
        self.assertAlmostEqual(s["value"], before, 1)
        self.assertAlmostEqual(s["nifty"] / s["value"], .3, 2)
        self.assertEqual(s["paid"], 100000)
        self.assertIsNone(s["rebalance"])

    def test_changing_the_mix_asks_for_a_move(self):
        self.plan.add(100000, D, 290)
        self.plan.configure({"mix": 50})
        self.assertGreater(self.plan.rebalance(D, 290)["units"], 0)

    def test_forecast_matches_the_figures_given_in_chat(self):
        for monthly, step, years in ((10000, 0, 21.1), (20000, 0, 14.3), (20000, 10, 10.8)):
            self.plan.configure({"monthly": monthly, "step": step})
            self.assertAlmostEqual(self.plan.summary(D, 290)["goals"][0]["when"]["months"] / 12, years, delta=.06)
        self.plan.configure({"monthly": 20000, "step": 0})
        self.assertAlmostEqual(self.plan.summary(D, 290)["curve"][10][1] / 1e5, 36.8, 1)

    def test_bad_values_change_nothing(self):
        for bad in ({"mix": 100}, {"monthly": -5}, {"monthly": "x"}, {"step": 7}, {"first": float("nan")}, {"monthly": float("inf")}):
            with self.assertRaises(ValueError):
                self.plan.configure(bad)
        for bad in (None, "x", float("nan"), 0):
            with self.assertRaises(ValueError):
                self.plan.add(bad, D, 290)
        with self.assertRaises(ValueError):
            self.plan.add(1000, D, None)
        self.assertFalse(self.plan.path.exists())


class DailyTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.desk = PaperDesk([Instrument("AAA", "Test"), Instrument("NIFTYBEES", "Index ETF")], self.base)
        self.goal = dg.DailyGoal(self.base, D)
        self.day = date(2027, 1, 4)

    def at(self, day, h=15, m=31):
        return datetime(day.year, day.month, day.day, h, m, tzinfo=clock.IST)

    def session(self, day, gain, hold=290, minutes=375):
        self.desk.prices = {"NIFTYBEES": {"price": hold, "bid": hold, "fresh": True}, "AAA": {"price": 100, "bid": 100, "fresh": True}}
        for i in range(minutes):
            self.goal.days.setdefault(day.isoformat(), {"minutes": 0, "last": None, "hold": hold, "rules": "x"})
        self.goal.days[day.isoformat()]["minutes"] = minutes
        self.goal.base = self.goal.base or hold
        self.desk.trades.append({"id": day.isoformat(), "finger": "L1", "symbol": "AAA", "product": "MIS", "qty": 50, "status": "CLOSED", "opened": f"{day}T10:00", "closed": f"{day}T11:00", "entry_price": 100, "exit_price": 100 + gain / 100, "entry_fees": 2, "net": 0})

    def run_days(self, n, gain, hold=lambda i: 290):
        day = self.day
        for i in range(n):
            self.session(day, gain(i) if callable(gain) else gain, hold(i))
            self.last = day
            day = dg.next_weekday(day)
        return self.goal.summary(self.desk, self.at(self.last))

    def test_starts_on_the_next_market_day_and_survives_a_restart(self):
        self.assertEqual(self.goal.start, "2027-01-04")
        self.assertEqual(dg.DailyGoal(self.base, date(2027, 2, 1)).start, "2027-01-04")
        self.assertEqual(self.goal.summary(self.desk, self.at(D))["status"], "waiting")

    def test_trades_before_the_start_and_swing_trades_are_left_out(self):
        self.session(D, 500)
        self.session(self.day, 500)
        self.desk.trades[-1]["product"] = "CNC"
        del self.goal.days[D.isoformat()]
        self.assertEqual(self.goal.summary(self.desk, self.at(self.day))["total"], 0)

    def test_double_size_with_fresh_charges(self):
        got = self.run_days(1, 200)["total"]
        want = self.desk.costs.round_trip("cash", "MIS", "B", 100, 102, 100)["net"]
        self.assertAlmostEqual(got, want, 2)

    def test_pass_needs_profit_and_beating_the_index(self):
        self.assertEqual(self.run_days(59, 200)["status"], "running")
        self.assertEqual(self.run_days(60, 200)["status"], "passed")

    def test_fails_when_the_index_did_better(self):
        self.assertEqual(self.run_days(60, 100, lambda i: 290 + i)["status"], "failed")

    def test_a_big_fall_ends_it_for_good(self):
        r = self.run_days(20, lambda i: -3000 if i in (1, 2) else 2000)
        self.assertEqual((r["status"], len(r["days"])), ("failed", 3))

    def test_later_days_cannot_change_the_result(self):
        r = self.run_days(70, lambda i: 200 if i < 60 else -5000)
        self.assertEqual((r["status"], len(r["days"])), ("passed", 60))

    def test_part_days_dont_count_but_their_money_does(self):
        self.session(self.day, -500, minutes=100)
        r = self.goal.summary(self.desk, self.at(self.day))
        self.assertEqual(r["full_days"], 0)
        self.assertLess(r["total"], -500)

    def test_watch_counts_each_live_minute_once(self):
        self.desk.prices = {s: {"price": 290, "bid": 290, "fresh": True} for s in ("AAA", "NIFTYBEES")}
        for when in (self.at(self.day, 10, 0), self.at(self.day, 10, 0), self.at(self.day, 10, 1), self.at(self.day, 15, 30), self.at(self.day, 9, 0), self.at(D, 11, 0)):
            self.goal.watch(self.desk, when)
        self.assertEqual([r["minutes"] for r in self.goal.days.values()], [2])
        for q in self.desk.prices.values():
            q["fresh"] = False
        self.goal.watch(self.desk, self.at(self.day, 10, 2))
        self.assertEqual(json.loads(self.goal.path.read_text())["days"]["2027-01-04"]["minutes"], 2)


class SafetyTests(unittest.TestCase):
    def test_neither_file_can_reach_the_order_code(self):
        for name in ("plan.py", "daily_goal.py"):
            text = (Path(__file__).parents[1] / name).read_text()
            for word in ("neo_session", "trading", "place_order", "OrderDesk", "get_client"):
                self.assertNotIn(word, text, f"{name}: {word}")


if __name__ == "__main__":
    unittest.main()
