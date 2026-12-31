import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import clock
from analytics import MarketState
from live_risk import LiveAccountSnapshot, LiveRiskUnavailable, build_live_snapshot
from trading import OrderDesk
from universe import Instrument


INSTRUMENT = Instrument("ABC", "Test", cash_token="123")


def report(rows):
    return {"stat": "Ok", "data": rows}


class ReadOnlyClient:
    def __init__(self):
        self.write_calls = []
        self.read_calls = []
        self.positions_report = report([])

    def positions(self):
        self.read_calls.append("positions")
        return self.positions_report

    def holdings(self):
        self.read_calls.append("holdings")
        return report([])

    def order_report(self):
        self.read_calls.append("order_report")
        return report([])

    def place_order(self, **_kwargs):
        self.write_calls.append("place_order")
        raise AssertionError("live order method must not be called by the risk gate")

    def modify_order(self, **_kwargs):
        self.write_calls.append("modify_order")
        raise AssertionError("live order method must not be called by the risk gate")

    def cancel_order(self, **_kwargs):
        self.write_calls.append("cancel_order")
        raise AssertionError("live order method must not be called by the risk gate")


class LiveRiskParserTests(unittest.TestCase):
    def test_positions_holdings_and_pending_buys_are_valued(self):
        snapshot = build_live_snapshot(
            report([{"tok": "123", "exSeg": "nse_cm", "prod": "CNC", "netQty": "2"}]),
            report([]),
            report([{"tok": "123", "exSeg": "nse_cm", "prod": "CNC", "ordSt": "open",
                     "trnsTp": "B", "qty": "3", "fldQty": "1", "unFldSz": "2", "prc": "110"}]),
            [INSTRUMENT],
            lambda *_: 100,
        )
        self.assertEqual(snapshot.exposure, 200)
        self.assertEqual(snapshot.pending_buy_value, 220)

    def test_holdings_are_included_and_unknown_symbols_fail_closed(self):
        snapshot = build_live_snapshot(
            report([]),
            report([{"exchangeIdentifier": "123", "tradingSymbol": "ABC-EQ", "quantity": "4"}]),
            report([]),
            [INSTRUMENT],
            lambda *_: 75,
        )
        self.assertEqual(snapshot.exposure, 300)
        unsettled = build_live_snapshot(
            report([]),
            report([{"exchangeIdentifier": "123", "tradingSymbol": "ABC-EQ",
                     "quantity": "4", "unsettledQty": "1"}]),
            report([]), [INSTRUMENT], lambda *_: 75,
        )
        self.assertEqual(unsettled.exposure, 375)
        with self.assertRaises(LiveRiskUnavailable):
            build_live_snapshot(
                report([{"tok": "unknown", "prod": "CNC", "netQty": "1"}]),
                report([]), report([]), [INSTRUMENT], lambda *_: 100,
            )

    def test_positions_and_holdings_must_reconcile(self):
        with self.assertRaisesRegex(LiveRiskUnavailable, "disagree"):
            build_live_snapshot(
                report([{"tok": "123", "exSeg": "nse_cm", "prod": "CNC",
                         "netQty": "5", "cfBuyQty": "3", "cfSellQty": "0"}]),
                report([{"exchangeIdentifier": "123", "quantity": "4"}]),
                report([]), [INSTRUMENT], lambda *_: 100,
            )

    def test_broker_error_reply_is_not_forwarded(self):
        secret_like = "raw-broker-login-payload"
        with self.assertRaises(LiveRiskUnavailable) as raised:
            build_live_snapshot(
                {"Error": secret_like}, report([]), report([]),
                [INSTRUMENT], lambda *_: 100,
            )
        self.assertNotIn(secret_like, str(raised.exception))


class LiveRiskGateTests(unittest.TestCase):
    def make_desk(self, base, client):
        state = MarketState([INSTRUMENT])
        state.stocks["ABC"].on_cash({"ltp": 100, "fresh": True})
        return OrderDesk(state, [INSTRUMENT], Path(base), lambda: client)

    def test_preview_never_calls_order_methods_and_enforces_account_cap(self):
        client = ReadOnlyClient()
        env = {
            "TRADING_MODE": "live", "LIVE_TRADING_ENABLED": "1",
            "LIVE_MAX_CASH_EXPOSURE": "1000", "MAX_QTY_CASH": "100",
            "MAX_ORDER_VALUE_CASH": "10000", "ORDER_API_TOKEN": "test-token",
        }
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, env), \
                patch.object(clock, "now", return_value=datetime(2026, 1, 6, 10, 0)):
            desk = self.make_desk(root, client)
            result = desk.preview({"symbol": "ABC", "segment": "cash", "side": "B",
                                   "product": "CNC", "qty": 10, "price": 100})
            self.assertFalse(result["ok"])
            self.assertTrue(any("exposure cap" in error for error in result["errors"]))
            self.assertEqual(client.write_calls, [])
            self.assertEqual(client.read_calls, ["positions", "holdings", "order_report"])

    def test_confirm_rechecks_updated_account_exposure_without_sending(self):
        client = ReadOnlyClient()
        env = {"TRADING_MODE": "live", "LIVE_TRADING_ENABLED": "1",
               "LIVE_MAX_CASH_EXPOSURE": "1000", "MAX_QTY_CASH": "100",
               "MAX_ORDER_VALUE_CASH": "10000", "ORDER_API_TOKEN": "test-token"}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, env), \
                patch.object(clock, "now", return_value=datetime(2026, 1, 6, 10, 0)):
            desk = self.make_desk(root, client)
            preview = desk.preview({"symbol": "ABC", "segment": "cash", "side": "B",
                                    "product": "CNC", "qty": 1, "price": 100})
            self.assertTrue(preview["ok"])
            client.positions_report = report([
                {"tok": "123", "exSeg": "nse_cm", "prod": "CNC", "netQty": "10"}
            ])
            result = desk.confirm(preview["ticket"])
            self.assertFalse(result["ok"])
            self.assertTrue(any("exposure cap" in error for error in result["errors"]))
            self.assertEqual(client.write_calls, [])
            self.assertEqual(client.read_calls, ["positions", "holdings", "order_report"] * 2)

    def test_live_orders_remain_disabled_without_explicit_opt_in(self):
        client = ReadOnlyClient()
        env = {"TRADING_MODE": "live", "LIVE_TRADING_ENABLED": "0", "ORDER_API_TOKEN": "test-token"}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, env):
            desk = self.make_desk(root, client)
            result = desk.preview({"symbol": "ABC", "segment": "cash", "side": "B",
                                   "product": "CNC", "qty": 1, "price": 100})
            self.assertFalse(result["ok"])
            self.assertTrue(any("disabled" in error.lower() for error in result["errors"]))
            self.assertEqual(client.read_calls, [])
            self.assertEqual(client.write_calls, [])

    def test_kill_switch_persists_across_desk_restart(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"TRADING_MODE": "paper"}):
            first = self.make_desk(root, ReadOnlyClient())
            first.set_killed(True)
            second = self.make_desk(root, ReadOnlyClient())
            self.assertTrue(second.killed)
            self.assertTrue(second._build({"symbol": "ABC", "segment": "cash", "side": "B",
                                           "product": "CNC", "qty": 1, "price": 100})["errors"])

    def test_live_kill_switch_allows_only_verified_reduce_only_sell(self):
        env = {"TRADING_MODE": "live", "LIVE_TRADING_ENABLED": "1", "ORDER_API_TOKEN": "test-token",
               "MAX_QTY_CASH": "1", "MAX_ORDER_VALUE_CASH": "100"}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, env), \
                patch.object(clock, "now", return_value=datetime(2026, 1, 6, 10, 0)):
            desk = self.make_desk(root, ReadOnlyClient())
            desk.live_account = LiveAccountSnapshot(
                exposure=1000, pending_buy_value=0,
                positions={("ABC", "cash", "CNC"): 10},
                pending_sells={("ABC", "cash", "CNC"): 2},
                as_of=datetime.now().astimezone().isoformat(),
            )
            desk.set_killed(True)
            result = desk._build({"symbol": "ABC", "segment": "cash", "side": "S",
                                  "product": "CNC", "qty": 8, "price": 100})
            self.assertFalse(result["errors"])
            rejected = desk._build({"symbol": "ABC", "segment": "cash", "side": "S",
                                    "product": "CNC", "qty": 9, "price": 100})
            self.assertTrue(any("reduce-only" in error for error in rejected["errors"]))

    def test_live_preview_rejects_stale_prices(self):
        client = ReadOnlyClient()
        env = {"TRADING_MODE": "live", "LIVE_TRADING_ENABLED": "1",
               "LIVE_MAX_CASH_EXPOSURE": "1000", "ORDER_API_TOKEN": "test-token"}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, env), \
                patch.object(clock, "now", return_value=datetime(2026, 1, 6, 10, 0)):
            desk = self.make_desk(root, client)
            desk.state.stocks["ABC"].price_fresh = False
            result = desk.preview({"symbol": "ABC", "segment": "cash", "side": "B",
                                   "product": "CNC", "qty": 1, "price": 100})
            self.assertTrue(any("stale" in error.lower() for error in result["errors"]))
            self.assertEqual(client.write_calls, [])


if __name__ == "__main__":
    unittest.main()
