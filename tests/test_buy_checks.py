import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import buy_checks as bc
import clock
from paper_desk import PaperDesk
from universe import Instrument

NOW = datetime(2026, 12, 29, 12, 42, tzinfo=clock.IST)
DAY = NOW.date()
HEAD = ("ScripCode,Symbol,Nse Exclusive,Status,Series,GSM,Long_Term_Additional_Surveillance_Measure (Long Term ASM),Unsolicited_SMS,"
        "Insolvency_Resolution_Process(IRP),Short_Term_Additional_Surveillance_Measure (Short Term ASM),Default,ICA,ESM")
CAL = [{"symbol": "TCS", "company": "x", "purpose": "Financial Results/Dividend", "bm_desc": "", "date": "12-Jan-2027"},
       {"symbol": "SOON", "purpose": "Financial Results", "bm_desc": "", "date": "31-Dec-2026"},
       {"symbol": "M&amp;M", "purpose": "Board Meeting Intimation", "bm_desc": "to approve unaudited accounts", "date": "29-Dec-2026"},
       {"symbol": "FUND", "purpose": "Fund Raising", "bm_desc": "rights issue", "date": "30-Dec-2026"}]


def surveillance(**rows):
    out = [HEAD]
    for s, v in rows.items():
        v = {"status": "A", "series": "EQ", "gsm": 100, "lt": 100, "irp": 100, "st": 100, "default": 100, "esm": 100, **v}
        out.append(f"1,{s},N,{v['status']},{v['series']},{v['gsm']},{v['lt']},0,{v['irp']},{v['st']},{v['default']},100,{v['esm']}")
    return "\n".join(out)


def bars(turnover_crore, n=20):
    return [{"date": (DAY - timedelta(days=i)).isoformat(), "open": 100, "high": 100, "low": 100, "close": 100, "volume": turnover_crore * 1e5} for i in range(n, 0, -1)]


class Base(unittest.TestCase):
    def setUp(self):
        p = patch("clock.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)

    def checks(self, *symbols):
        c = bc.BuyChecks(symbols, self.base)
        c.data.update(results_at=NOW.isoformat(), flags_file="2026-12-28")
        return c


class SourceTests(Base):
    def test_calendar_keeps_results_only(self):
        got = bc.parse_calendar(CAL, {"TCS", "SOON", "M&M", "FUND"})
        self.assertEqual(got, {"TCS": ["2027-01-12"], "SOON": ["2026-12-31"], "M&M": ["2026-12-29"]})

    def test_unusable_answers_are_errors_not_all_clear(self):
        for bad in ([], {"data": [], "msg": "no data found"}, [{"date": "2026/12/30"}]):
            with self.assertRaises(bc.SourceError):
                bc.parse_calendar(bad, {"TCS"})
        for bad in ("", "<html>", "a,b\n1,2", surveillance(OTHER={})):
            with self.assertRaises(bc.SourceError):
                bc.parse_surveillance(bad, {"TCS"})

    def test_surveillance_values(self):
        text = surveillance(OK={}, G={"gsm": 0}, S={"st": 1}, L={"lt": 2, "esm": 1}, X={"status": "S"}, B={"series": "BE"}, D={"default": 0, "irp": 1})
        got = bc.parse_surveillance(text, set("GSLXBD") | {"OK"})
        self.assertEqual(got, {"G": ["GSM"], "S": ["short-term ASM"], "L": ["long-term ASM", "ESM"], "X": ["suspended or inactive"],
                               "B": ["series BE"], "D": ["insolvency process", "debt default"]})

    def test_refresh_with_cookies_older_file_and_partial_failure(self):
        import httpx
        calls = []

        def answer(request):
            calls.append(str(request.url))
            if "event-calendar?" in calls[-1]:
                return httpx.Response(200, json=CAL) if any("companies-listing" in c for c in calls) else httpx.Response(403)
            if "REG1_IND281226" in calls[-1]:
                return httpx.Response(200, text=surveillance(TCS={}))
            return httpx.Response(404 if "REG1" in calls[-1] else 200)

        real = httpx.Client
        c = bc.BuyChecks(["TCS"], self.base)
        with patch("httpx.Client", lambda **k: real(transport=httpx.MockTransport(answer), **k)):
            self.assertTrue(c.refresh())
        self.assertEqual((c.data["flags_file"], c.data["results"]), ("2026-12-28", {"TCS": ["2027-01-12"]}))
        self.assertEqual(bc.BuyChecks(["TCS"], self.base).data, c.data)          # survives a restart
        with patch("httpx.Client", lambda **k: real(transport=httpx.MockTransport(lambda r: httpx.Response(500)), **k)):
            self.assertFalse(c.refresh())
        self.assertEqual(c.data["results"], {"TCS": ["2027-01-12"]})             # last good copy kept
        self.assertEqual(set(c.errors), {"results", "flags"})

    def test_old_data_shows_as_off(self):
        c = self.checks("A")
        c.data["results_at"] = "2026-12-20T09:00:00+05:30"
        s = c.summary({"A": bars(50)})
        self.assertEqual((s["results"]["on"], s["flags"]["on"], s["turnover"]["on"]), (False, True, True))
        self.assertEqual(c.reasons("A", "CNC", DAY, bars(50)), [])
        c.strict = True
        self.assertEqual(c.reasons("A", "CNC", DAY, bars(50)), ["results dates unavailable"])


class RuleTests(Base):
    def test_results_window(self):
        c = self.checks("A")
        for due, swing, intraday in (("2026-12-28", 0, 0), ("2026-12-29", 1, 1), ("2026-12-30", 1, 0), ("2027-01-01", 1, 0), ("2027-01-04", 0, 0)):
            c.data["results"] = {"A": [due]}
            self.assertEqual((len(c.reasons("A", "CNC", DAY, [])), len(c.reasons("A", "MIS", DAY, []))), (swing, intraday), due)

    def test_weekend_is_not_counted(self):
        self.assertEqual(bc.trading_days_until(date(2027, 1, 1), date(2027, 1, 4)), 1)

    def test_turnover(self):
        c = self.checks("A")
        self.assertIn("thinly traded", c.reasons("A", "MIS", DAY, bars(2))[0])
        self.assertEqual(c.reasons("A", "MIS", DAY, bars(20)), [])

    def test_desk_buys_the_next_strongest_and_follows_the_blocked_one(self):
        c = self.checks("BEST", "NEXT")
        c.data["flags"] = {"BEST": ["GSM"]}
        desk = PaperDesk([Instrument(s, "T") for s in ("BEST", "NEXT")], self.base, checks=c)
        q = lambda s, pct, px=100: {"symbol": s, "price": px, "bid": px, "ask": px, "time": "12:42:00", "date": "2026-12-29", "timestamp": NOW.isoformat(), "fresh": True, "pct": pct}
        options = [(5, "BEST", q("BEST", 5)), (1, "NEXT", q("NEXT", 1))]
        for _ in range(3):
            self.assertEqual(desk._strongest(options, "L1", "MIS")[0], "NEXT")
        self.assertEqual([(t["symbol"], t["reason"], t["kind"]) for t in desk.skipped], [("BEST", "on NSE watch: GSM", "check")])
        self.assertEqual(desk.cash, desk.initial_capital)
        desk._manage_open(q("BEST", 0, 90))
        self.assertLess(desk.skipped[0]["net"], 0)
        self.assertEqual(desk.summary()["filter_comparison"]["L1"]["without_filter"]["total"], 0)   # kept apart from the resistance filter
        desk.paused, desk.skipped = True, []
        desk._strongest(options, "L1", "MIS")
        self.assertEqual(desk.skipped, [])


if __name__ == "__main__":
    unittest.main()
