import unittest
from datetime import date

from app import _history_start


class HistoricalDateRangeTests(unittest.TestCase):
    def test_requests_stay_within_inclusive_kotak_limits(self):
        end = date(2026, 12, 29)
        self.assertEqual((end - _history_start(end, "5min")).days + 1, 30)
        self.assertEqual((end - _history_start(end, "D")).days + 1, 180)


if __name__ == "__main__":
    unittest.main()
