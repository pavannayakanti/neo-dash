import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import clock
from scanner import (PATTERN_RULES, ScannerEngine, build_zones, confirmed_swings,
                     detect_formations, replay_alert_outcomes)
from universe import Instrument


def bars(count=40):
    start = datetime(2026, 12, 1, 9, 15)
    output = []
    for i in range(count):
        stamp = start + timedelta(minutes=15 * i)
        output.append({"time": stamp.isoformat(), "date": stamp.date().isoformat(),
                       "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000})
    return output


def pivots_for(pattern, near=False):
    highs, lows = [], []
    def point(index, price, side):
        return {"index": index, "price": price, "time": f"2026-12-01T{index:02d}:00",
                "volume": 1000, "side": side}
    definitions = {
        "double_top": ([100, 100 + (4 if near else 0)], [90, 93]),
        "double_bottom": ([100, 103], [90, 90 + (4 if near else 0)]),
        "ascending_triangle": ([100, 100], [90, 90 if near else 95]),
        "descending_triangle": ([110, 110 if near else 100], [90, 90]),
        "symmetrical_triangle": ([110, 100 if not near else 112], [90, 100]),
        "range": ([100, 100 if not near else 110], [90, 90]),
        "head_and_shoulders": ([100, 110, 101 if not near else 105], [90, 91]),
        "inverse_head_and_shoulders": ([110, 111], [100, 90, 99 if not near else 104]),
    }
    if pattern in definitions:
        high_values, low_values = definitions[pattern]
        for i, value in enumerate(high_values):
            highs.append(point(3 + 5 * i, value, "high"))
        for i, value in enumerate(low_values):
            lows.append(point(5 + 5 * i, value, "low"))
    else:
        highs = [point(3, 97, "high"), point(9, 98, "high")]
        lows = [point(6, 95, "low"), point(11, 96, "low")]
    return {"high": highs, "low": lows}


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ins = Instrument("TEST", "Test")
        self.engine = ScannerEngine([self.ins], Path(self.temp.name))

    def test_swing_is_not_confirmed_until_three_right_bars_exist(self):
        data = bars(6)
        data[3]["high"] = 110
        self.assertEqual(confirmed_swings(data, "high"), [])
        data.append({"time": "2026-12-01T10:45", "date": "2026-12-01",
                     "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000})
        self.assertIn(3, [p["index"] for p in confirmed_swings(data, "high")])

    def test_nearby_swings_merge_into_one_multi_touch_zone(self):
        data = bars()
        data[5]["high"] = 110
        data[12]["high"] = 110.5
        zones = build_zones(data, "D", 100)
        matching = [z for z in zones if z["role"] == "resistance"]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["touches"], 2)
        self.assertEqual(sum(matching[0]["score_parts"].values()), matching[0]["score"])

    def test_broken_zone_switches_role_then_drops_on_close_back_through(self):
        data = bars(30)
        data[-1].update({"close": 108, "high": 109, "low": 107})
        zone = {"id": "level1", "timeframe": "15min", "role": "resistance", "bottom": 105,
                "top": 106, "score": 80, "touches": 3, "hidden": False, "broken": False}
        self.engine.bars["TEST"]["15min"] = data
        self.engine.levels["TEST"] = [zone]
        self.engine.prices["TEST"] = {"price": 108}
        self.engine._scan_alerts("TEST")
        self.assertEqual(zone["role"], "support")
        self.assertIn("level1", self.engine.broken_roles)
        data[-1]["close"] = 104
        self.engine._scan_alerts("TEST")
        self.assertEqual(self.engine.levels["TEST"], [])

    def test_alert_deduplicates_until_price_moves_one_atr(self):
        self.engine.bars["TEST"]["15min"] = bars(30)
        level = {"id": "dedup", "bottom": 100, "top": 101, "score": 60, "touches": 2}
        with patch("scanner.clock.now", return_value=datetime(2026, 12, 29, 10, 0, tzinfo=clock.IST)):
            self.engine._emit("TEST", "approaching", level, 100, "15min", 1)
            self.engine._emit("TEST", "approaching", level, 100.1, "15min", 1)
            self.engine._emit("TEST", "approaching", level, 104, "15min", 1)
        self.assertEqual(len(self.engine.alerts), 2)

    def test_stale_prices_do_not_alert_or_replace_the_last_price(self):
        self.engine.on_tick({"symbol": "TEST", "kind": "cash", "ltp": 100, "fresh": True})
        self.engine.on_tick({"symbol": "TEST", "kind": "cash", "ltp": 110, "fresh": False})
        self.assertEqual(self.engine.prices["TEST"]["price"], 100)
        self.assertFalse(self.engine.prices["TEST"]["fresh"])
        self.assertEqual(self.engine.alerts, [])

    def test_manual_level_and_alert_dedup_state_survive_restart(self):
        self.engine.set_preferences("TEST", "add", {"bottom": 90, "top": 91, "timeframe": "D"})
        level = {"id": "saved", "bottom": 95, "top": 96, "score": 70, "touches": 2}
        self.engine.bars["TEST"]["15min"] = bars(30)
        with patch("scanner.clock.now", return_value=datetime(2026, 12, 29, 10, 0, tzinfo=clock.IST)):
            self.engine._emit("TEST", "touched", level, 95.5, "15min", 1)
        restarted = ScannerEngine([self.ins], Path(self.temp.name))
        restarted.rebuild("TEST")
        self.assertIn("manual-", next(iter(restarted.preferences)))
        self.assertIn("saved|touched", next(iter(restarted.alert_state)))
        self.assertEqual(len(restarted.alerts), 1)

    def test_market_hours_respect_weekends_and_configured_holidays(self):
        open_day = datetime(2026, 12, 29, 10, 0, tzinfo=clock.IST)
        closed_weekend = datetime(2026, 12, 26, 10, 0, tzinfo=clock.IST)
        with patch.dict(os.environ, {"NSE_HOLIDAYS": "2026-12-29"}):
            self.assertFalse(ScannerEngine.market_is_open("NSE", open_day))
            self.assertFalse(ScannerEngine.market_is_open("NSE", closed_weekend))
        with patch.dict(os.environ, {"NSE_HOLIDAYS": ""}):
            self.assertTrue(ScannerEngine.market_is_open("NSE", open_day))

    def test_all_ten_formations_have_hand_examples_and_near_misses(self):
        for name in PATTERN_RULES:
            with self.subTest(pattern=name, case="example"):
                base = bars(20)
                if name == "bull_flag":
                    for i, close in zip(range(12, 16), (101, 102, 103, 104)):
                        base[i].update({"open": close - 1, "close": close, "high": 105, "low": 100.5})
                    for i in range(16, 20):
                        base[i].update({"high": 104, "low": 101, "close": 102})
                elif name == "bear_flag":
                    for i, close in zip(range(12, 16), (99, 98, 97, 96)):
                        base[i].update({"open": close + 1, "close": close, "low": 95, "high": 100})
                    for i in range(16, 20):
                        base[i].update({"low": 96, "high": 99, "close": 98})
                with patch("scanner.confirmed_swings", side_effect=lambda _bars, side:
                           pivots_for(name).get(side, [])):
                    found = {f["type"] for f in detect_formations(base)}
                self.assertIn(name, found)
            with self.subTest(pattern=name, case="near miss"):
                base = bars(20)
                pivots = pivots_for(name, near=True)
                if name == "bull_flag":
                    for i, close in zip(range(12, 16), (101, 102, 103, 104)):
                        base[i].update({"open": close - 1, "close": close, "high": 105, "low": 100.5})
                    for i in range(16, 20):
                        base[i].update({"high": 104, "low": 99, "close": 102})
                elif name == "bear_flag":
                    for i, close in zip(range(12, 16), (99, 98, 97, 96)):
                        base[i].update({"open": close + 1, "close": close, "low": 95, "high": 100})
                    for i in range(16, 20):
                        base[i].update({"low": 96, "high": 101, "close": 98})
                with patch("scanner.confirmed_swings", side_effect=lambda _bars, side: pivots.get(side, [])):
                    found = {f["type"] for f in detect_formations(base)}
                self.assertNotIn(name, found)

    def test_replay_outcomes_use_only_confirmed_past_prefixes(self):
        data = bars(90)
        for i, b in enumerate(data):
            b["close"] = 100 + (i % 7)
            b["high"] = b["close"] + 1
            b["low"] = b["close"] - 1
        base = replay_alert_outcomes("TEST", data, "15min")
        changed = [dict(b) for b in data]
        future_time = datetime.fromisoformat(data[-1]["time"])
        for i in range(20):
            stamp = future_time + timedelta(minutes=15 * (i + 1))
            changed.append({"time": stamp.isoformat(), "date": stamp.date().isoformat(),
                            "open": 150, "high": 160, "low": 140, "close": 155, "volume": 1000})
        extended = replay_alert_outcomes("TEST", changed, "15min")
        cutoff = data[-15]["time"]
        shape = lambda xs: [(x["type"], x["time"], x["price"]) for x in xs if x["time"] <= cutoff]
        self.assertEqual(shape(base), shape(extended))


if __name__ == "__main__":
    unittest.main()
