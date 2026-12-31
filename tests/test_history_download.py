import asyncio
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

try:
    with patch.dict(os.environ, {"FEED_MODE": "mock", "TRADING_MODE": "paper"}):
        import app
except ImportError:
    app = None
LIMITED = {"code": 429, "error": "Rate limit exceeded"}


@unittest.skipIf(app is None, "app packages not installed")
class DownloadTests(unittest.TestCase):
    """Kotak faked: weekday bars from 2015, and it refuses some requests."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        base = Path(t.name)
        ins = [i for i in app.universe if i.symbol in ("NIFTYBEES", "SBIN")]
        for name, value in (("universe", ins), ("long_history", app.LongHistory(base)), ("HISTORY_SPACING", 0)):
            p = patch.object(app, name, value)
            p.start()
            self.addCleanup(p.stop)
        for i in ins:
            p = patch.object(i, "cash_token", i.cash_token or i.symbol)
            p.start()
            self.addCleanup(p.stop)
        async def no_download():
            pass
        p = patch.object(app, "load_index_history", no_download)
        p.start()
        self.addCleanup(p.stop)
        self.refuse = lambda n, a: False
        self.calls = 0

    def historical_data(self, sym, interval, a, b):
        self.calls += 1
        if self.refuse(self.calls, a):
            return LIMITED
        d, end, rows = max(date.fromisoformat(a), date(2015, 1, 8)), date.fromisoformat(b), []
        while d <= end:
            if d.weekday() < 5:
                rows.append([f"{d}T00:00:00+0530", 100, 101, 99, 100, 5])
            d += timedelta(days=1)
        return {"data": {"candles": rows}}

    def test_refusals_are_retried_without_gaps(self):
        self.refuse = lambda n, a: n % 3 == 0
        asyncio.run(app.load_older_history(self))
        self.assertEqual(set(app.long_history.bars), {"NIFTYBEES", "SBIN"})
        for bars in app.long_history.bars.values():
            stamps = [date.fromisoformat(b["date"]) for b in bars]
            self.assertLessEqual(max((y - x).days for x, y in zip(stamps, stamps[1:])), 3)

    def test_nothing_is_saved_when_kotak_keeps_refusing_a_block(self):
        cut = (date.today() - timedelta(days=400)).isoformat()
        self.refuse = lambda n, a: a < cut
        asyncio.run(app.load_older_history(self))
        self.assertEqual(app.long_history.bars, {})
        self.assertTrue(app.long_history.due("SBIN"))


if __name__ == "__main__":
    unittest.main()
