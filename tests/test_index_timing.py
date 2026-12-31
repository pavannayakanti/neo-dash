import math
import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import index_timing as it
from charges import ChargeModel
try:
    from tests.test_swing_compare import FREE, PAID
except ImportError:
    from test_swing_compare import FREE, PAID


def series(months, monthly, start=date(2015, 1, 1)):
    """Weekday bars. monthly(n) gives the flat price for month n."""
    out, d, first = [], start, (start.year, start.month)
    while True:
        n = (d.year - first[0]) * 12 + d.month - first[1]
        if n >= months:
            return out
        if d.weekday() < 5:
            p = float(monthly(n))
            out.append({"date": d.isoformat(), "open": p, "high": p, "low": p, "close": p, "volume": 1})
        d += timedelta(days=1)


def noisy(months, seed=3):
    r, p, out = random.Random(seed), 100.0, series(months, lambda n: 1)
    for b in out:
        o = p
        p *= 1 + r.gauss(.0004, .011)
        b.update(open=o, high=max(o, p), low=min(o, p), close=p)
    return out


class TimingTests(unittest.TestCase):
    def test_leaves_after_a_fall_and_returns(self):
        price = lambda n: 100 + n if n < 20 else 60 + (n - 20) if n < 40 else 200
        bars = series(48, price)
        ends = it.month_ends(bars)
        start = ends[11] + 1
        got = it.run(bars, start, 10, FREE, 50000, 0)
        value = dict(zip([b["date"] for b in bars[start:]], got["curve"]))
        self.assertLess(value["2016-09-30"], value["2016-08-31"])        # it can't dodge the fall itself
        self.assertEqual(value["2016-10-31"], value["2016-10-03"])       # in cash from the next month
        self.assertGreater(got["switches"], 2)

    def test_newest_unfinished_month_is_not_used(self):
        bars = series(15, lambda n: 100)
        self.assertEqual(len(it.month_ends(bars)), 14)

    def test_never_sees_the_future(self):
        bars = noisy(72)
        cut = 900
        changed = bars[:cut] + [{**b, **{k: b[k] * 1.7 for k in ("open", "high", "low", "close")}} for b in bars[cut:]]
        start = it.month_ends(bars)[11] + 1
        a, b = (it.run(x, start, 10, PAID, 50000, .0003)["curve"][:cut - start] for x in (bars, changed))
        self.assertEqual(a, b)

    def test_split_is_repaired(self):
        bars = noisy(40)
        split = [{**b, **{k: b[k] * 10 for k in ("open", "high", "low", "close")}} if i < 400 else dict(b) for i, b in enumerate(bars)]
        fixed, dates = it.adjust_splits(split)
        self.assertEqual(dates, [bars[400]["date"]])
        for a, b in zip(fixed, bars):
            self.assertAlmostEqual(a["close"], b["close"], 6)
        self.assertEqual(it.adjust_splits(bars), (bars, []))

    def test_unexplained_jump_is_refused(self):
        bars = noisy(60)
        bad = [{**b, **{k: b[k] * 3.4 for k in ("open", "high", "low", "close")}} if i > 700 else b for i, b in enumerate(bars)]
        self.assertIn("jump", it.study(bad, PAID)["why"])

    def test_study(self):
        got = it.study(noisy(96), PAID)
        self.assertTrue(got["ready"])
        self.assertAlmostEqual(got["years"], 7, delta=.1)
        self.assertEqual(got["curve"][-1][1:], [round(got["rule"]["final"]), round(got["hold"]["final"])])
        self.assertGreaterEqual(got["interest"]["final"], got["rule"]["final"])
        for r in (got["hold"], got["rule"]):
            self.assertAlmostEqual((1 + r["first"] / 100) * (1 + r["second"] / 100), r["final"] / 50000, delta=.01)
        self.assertFalse(it.study(noisy(30), PAID)["ready"])
        self.assertFalse(it.study([], PAID)["ready"])

    def test_cash_interest(self):
        falling = series(40, lambda n: 200 - n)
        start = it.month_ends(falling)[11] + 1
        self.assertEqual(it.run(falling, start, 10, PAID, 50000, 0)["final"], 50000)
        years = (date.fromisoformat(falling[-1]["date"]) - date.fromisoformat(falling[start]["date"])).days / 365
        self.assertAlmostEqual(it.run(falling, start, 10, PAID, 50000, 0, 5)["final"], 50000 * math.exp(.05 * years), delta=80)

    def nav(self, bars):
        return {"meta": {}, "data": [{"date": date.fromisoformat(b["date"]).strftime("%d-%m-%Y"), "nav": f"{b['close']:.4f}"} for b in reversed(bars)]}

    def test_nav_parts_join_and_bad_ones_are_refused(self):
        bars = noisy(30)
        parts = [it.parse_nav(self.nav(x)) for x in (bars[:200], bars[195:400], bars[400:])]
        self.assertEqual([b["date"] for b in it.join_navs(parts)], [b["date"] for b in bars])
        for bad in ([parts[0], [], parts[2]], [parts[0], parts[2]]):
            with self.assertRaises(it.SourceError):
                it.join_navs(bad)
        self.assertEqual(it.parse_nav({"data": [{"date": "x", "nav": "1"}, {"date": "01-01-2020", "nav": "0"}]}), [])

    def test_checked_against_market_prices(self):
        bars = noisy(10)
        self.assertTrue(it.agrees(bars, [{**b, "close": b["close"] * 1.002} for b in bars]))
        self.assertFalse(it.agrees(bars, [{**b, "close": b["close"] * 1.05} for b in bars]))
        self.assertFalse(it.agrees(bars, []))

    def test_download_and_failure_keeps_last_copy(self):
        import httpx
        bars, real = noisy(30), httpx.Client
        parts = dict(zip(it.NAV_CODES, (bars[:200], bars[200:400], bars[400:])))
        good = lambda r: httpx.Response(200, json=self.nav(parts[int(str(r.url).rsplit("/", 1)[1])]))
        fake = lambda answer: patch("httpx.Client", lambda **k: real(transport=httpx.MockTransport(answer), **k))
        with tempfile.TemporaryDirectory() as t:
            h = it.IndexHistory(Path(t))
            self.assertTrue(h.due())
            with fake(good):
                self.assertTrue(h.refresh())
            self.assertEqual(len(h.bars), len(bars))
            for answer in (lambda r: httpx.Response(503), lambda r: httpx.Response(200, text="<html>")):
                with fake(answer):
                    self.assertFalse(h.refresh())
                self.assertEqual(len(h.bars), len(bars))
            again = it.IndexHistory(Path(t))
            self.assertFalse(again.due())
            self.assertEqual(again.bars, h.bars)


if __name__ == "__main__":
    unittest.main()
