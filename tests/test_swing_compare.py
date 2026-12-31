import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import swing_compare as sc
from charges import ChargeModel
from paper_desk import PaperDesk, _daily_signals
from universe import Instrument

FREE = ChargeModel({"brk_delivery_pct": 0, "dp_charge": 0, "sebi_per_cr": 0, "gst": 0, "stt": {k: (0, 0) for k in ("delivery", "intraday", "futures")},
                    "txn": dict.fromkeys(("delivery", "intraday", "futures"), 0), "stamp": dict.fromkeys(("delivery", "intraday", "futures"), 0)})
PAID = ChargeModel({"dp_charge": 30})


def days(n):
    d, out = date(2025, 1, 1), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def flat(n, px=100.0, **last):
    return [{"date": d, "open": px, "high": px, "low": px, "close": px, "volume": 1} for d in days(n)]


def walk(n, seed, drift=0.0):
    r, p, out = random.Random(seed), 300.0, []
    for d in days(n):
        o = p
        p *= 1 + r.gauss(drift, .013)
        out.append({"date": d, "open": o, "high": max(o, p) * 1.004, "low": min(o, p) * .996, "close": p, "volume": 1000})
    return out


class CompareTests(unittest.TestCase):
    def market(self, n=200):
        return {sc.HOLD: walk(n, 0, .0005), **{f"S{i}": walk(n, i, .0003) for i in range(1, 16)}}

    def test_buys_next_open_and_money_adds_up(self):
        data = self.market()
        dates = days(200)[sc.WARMUP:]
        got = sc.run_rules({k: v for k, v in data.items() if k != sc.HOLD}, dates, _daily_signals, PAID, 50000, 5000, .0003)
        self.assertGreater(len(got["trades"]), 20)
        self.assertAlmostEqual(got["final"], 50000 + sum(t["net"] for t in got["trades"]), 4)
        for t in got["trades"]:
            bar = next(b for b in data[t["symbol"]] if b["date"] == t["entry_date"])
            self.assertAlmostEqual(t["entry"], bar["open"] * 1.0003, 6)
            self.assertLessEqual(t["entry"] * t["qty"], 5000)
            self.assertIn(t["finger"][0], "R")

    def test_never_sees_the_future(self):
        data = self.market()
        cut = days(200)[130]
        changed = {s: [{**b, **({k: b[k] * 1.2 for k in ("open", "high", "low", "close")} if b["date"] >= cut else {})} for b in bars] for s, bars in data.items()}
        run = lambda d: [(t["symbol"], t["finger"], t["entry_date"], t["net"]) for t in sc.run_rules(d, days(200)[sc.WARMUP:], _daily_signals, PAID, 50000, 5000, 0)["trades"] if t["exit_date"] < cut]
        self.assertTrue(run(data))
        self.assertEqual(run(data), run(changed))

    def one_trade(self, **bar):
        bars = flat(80)
        bars[61].update(bar)
        fired = lambda rule, h: rule == "R1" and h[-1]["date"] == days(80)[59]
        return sc.run_rules({"A": bars}, days(80)[51:], fired, FREE, 50000, 5000, 0)["trades"][0]

    def test_exits(self):
        self.assertEqual(self.one_trade(low=90, high=120)["reason"], "stop")            # both hit: counts as a loss
        self.assertAlmostEqual(self.one_trade(open=90, low=88)["exit"], 90)             # gap: real price, not the stop
        self.assertAlmostEqual(self.one_trade(high=112)["exit"], 110)
        t = self.one_trade()
        self.assertEqual((t["reason"], t["entry_date"], t["exit_date"]), ("time limit", days(80)[60], days(80)[75]))

    def test_cash_limit(self):
        data = {f"S{i}": flat(70) for i in range(40)}
        got = sc.run_rules(data, days(70)[51:], lambda r, h: True, FREE, 12000, 5000, 0)
        first = [t for t in got["trades"] if t["entry_date"] == days(70)[52]]
        self.assertEqual([t["qty"] for t in first], [50, 50, 20])

    def test_holding(self):
        bars = flat(60)
        bars[-1].update(close=110)
        self.assertAlmostEqual(sc.hold(bars, days(60)[51:], FREE, 50000, 0)["final"], 55000)
        self.assertLess(sc.hold(bars, days(60)[51:], PAID, 50000, 0)["final"], 55000)

    def test_report(self):
        data = self.market()
        data["SPLIT"] = walk(200, 99)
        for b in data["SPLIT"][100:]:
            b.update({k: b[k] / 2 for k in ("open", "high", "low", "close")})
        data["GOLDX"] = walk(200, 98)
        got = sc.compare(data, _daily_signals, PAID, FREE, skip={"GOLDX", sc.HOLD})
        self.assertTrue(got["ready"])
        self.assertEqual((got["dropped"], got["stocks"], got["sessions"]), (["SPLIT"], 15, 149))
        self.assertAlmostEqual(got["rules"]["final"], 50000 + got["rules"]["gross"] - got["rules"]["charges"], 1)
        self.assertEqual((got["curve"][-1][1], got["curve"][-1][2]), (round(got["rules"]["final"]), round(got["hold"]["final"])))
        self.assertEqual(sum(r["total"] for r in got["by_rule"].values()), got["rules"]["trades"])
        self.assertGreater(got["cheap"]["final"], got["rules"]["final"])
        self.assertFalse(sc.compare({sc.HOLD: flat(60)}, _daily_signals, PAID, FREE)["ready"])
        self.assertFalse(sc.compare({}, _daily_signals, PAID, FREE)["ready"])

    def test_merge_and_cache(self):
        a, b = flat(5), flat(5, 200.0)[3:]
        self.assertEqual([x["close"] for x in sc.merge_bars(a, b)], [100, 100, 100, 200, 200])
        with tempfile.TemporaryDirectory() as t:
            h = sc.LongHistory(Path(t))
            self.assertTrue(h.due("A"))
            h.put("A", a)
            h.save()
            again = sc.LongHistory(Path(t))
            self.assertFalse(again.due("A"))
            self.assertEqual(again.bars["A"], a)


class DeskTests(unittest.TestCase):
    def test_older_account_moves_to_swing_only_once(self):
        import json
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "data" / "paper_desk.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"cash": 49893.48, "trades": [], "algos": {"mood": True, "bench": True}}))
            desk = PaperDesk([Instrument("A", "T")], Path(t))
            self.assertEqual((desk.intraday_enabled, any(desk.algos.values()), desk.cash), (False, False, 49893.48))
            desk.set_algo("trail", True)
            again = PaperDesk([Instrument("A", "T")], Path(t))
            self.assertEqual((again.intraday_enabled, again.algos["trail"]), (False, True))

    def test_intraday_switch(self):
        with tempfile.TemporaryDirectory() as t:
            make = lambda: PaperDesk([Instrument("A", "T"), Instrument(sc.HOLD, "Index ETF")], Path(t))
            desk = make()
            desk.set_algo("intraday", False)
            self.assertFalse(make().intraday_enabled)
            views = {v["id"]: v for v in desk.finger_views()}
            self.assertEqual((views["L1"]["note"], views["R1"]["hold"]), ("off", None))
            desk.daily_bars = {"A": walk(200, 1), sc.HOLD: walk(200, 2)}
            desk.refresh_compare()
            self.assertTrue(desk.summary()["compare"]["ready"])


if __name__ == "__main__":
    unittest.main()
