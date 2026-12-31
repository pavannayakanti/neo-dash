import contextlib
import csv
import io
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
import fill_tokens as ft

CM = "pSymbol,pTrdSymbol\n1,AAA-EQ\n2,BBB-EQ\n3,ETF-EQ\n9,AAA-BL\n"


def epoch(y, m, d, base=0):
    return int(datetime(y, m, d, 14, 30, tzinfo=ft.IST).timestamp()) - base


def fo(base=0):
    rows = ["pSymbol,pSymbolName,pInstType,pExpiryDate ,pTrdSymbol,lLotSize"]
    for s, n in (("AAA", 10), ("BBB", 20)):
        for i, (y, m, d, name) in enumerate(((2026, 11, 24, "26NOV"), (2026, 12, 29, "26DEC"), (2027, 1, 25, "27JAN"), (2027, 2, 23, "27FEB"))):
            rows.append(f"{n + i},{s},FUTSTK,{epoch(y, m, d, base)},{s}{name}FUT,500")
    rows.append(f"99,AAA,OPTSTK,{epoch(2027, 1, 25, base)},AAA27JAN100CE,500")
    return "\n".join(rows) + "\n"


class FillTokensTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name) / "universe.csv"
        self.old = ("symbol,sector,cash_token,fut_token,fut_symbol,lot_size\n"
                    "AAA,X,1,10,AAA26NOVFUT,500\nBBB,X,2,20,BBB26NOVFUT,500\nETF,Index,3,,,\n")
        self.path.write_text(self.old)

    def run_update(self, today, futures=None, cash=CM):
        with contextlib.redirect_stdout(io.StringIO()):
            ft.update(self.path, io.StringIO(cash), io.StringIO(futures or fo()), today)
        with open(self.path, newline="") as fh:
            return {r["symbol"]: r for r in csv.DictReader(fh)}

    def test_expired_contracts_are_never_picked(self):
        for base in (0, 315532800):
            self.assertEqual(self.run_update(date(2026, 12, 10), fo(base))["AAA"]["fut_symbol"], "AAA26DECFUT")

    def test_moves_to_next_month_on_expiry_day(self):
        got = self.run_update(date(2026, 12, 29))
        self.assertEqual((got["AAA"]["fut_symbol"], got["AAA"]["fut_token"]), ("AAA27JANFUT", "12"))
        self.assertEqual(got["ETF"]["fut_token"], "")

    def test_unreadable_date_falls_back_to_last_tuesday(self):
        self.assertEqual(ft.expiry_date("AAA26DECFUT", "junk"), date(2026, 12, 29))

    def test_incomplete_files_leave_everything_unchanged(self):
        with self.assertRaises(SystemExit):
            self.run_update(date(2026, 12, 29), cash="pSymbol,pTrdSymbol\n")
        with self.assertRaises(SystemExit):
            self.run_update(date(2027, 6, 1))
        self.assertEqual(self.path.read_text(), self.old)

    def test_previous_file_is_kept(self):
        self.run_update(date(2026, 12, 29))
        self.assertEqual(Path(f"{self.path}.bak").read_text(), self.old)

    def test_download_uses_kotaks_links_and_hides_details(self):
        try:
            import httpx
            import neo_api_client
        except ImportError:
            self.skipTest("kotakneoapi not installed")
        class Reply:
            content = b"\xef\xbb\xbfa,b\n1,2\n"
            def raise_for_status(self): pass
        with patch.dict("os.environ", {"NEO_CONSUMER_KEY": "secret"}), contextlib.redirect_stdout(io.StringIO()) as said:
            with patch.object(neo_api_client.NeoAPI, "scrip_master", lambda self, exchange_segment: "https://x/" + exchange_segment), \
                    patch("httpx.get", return_value=Reply()):
                self.assertEqual(ft.download()[0].read(), "a,b\n1,2\n")
            with patch.object(neo_api_client.NeoAPI, "scrip_master", lambda self, exchange_segment: {"Error": "secret"}):
                with self.assertRaises(SystemExit) as stop:
                    ft.download()
        self.assertNotIn("secret", said.getvalue() + str(stop.exception))


if __name__ == "__main__":
    unittest.main()
