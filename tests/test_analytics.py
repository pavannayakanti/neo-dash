import unittest

from analytics import StockState, order_block_zones
from universe import Instrument


class OrderBlockZoneTests(unittest.TestCase):
    def test_waits_for_enough_price_samples(self):
        self.assertEqual(order_block_zones([100.0] * 11), {"demand": None, "supply": None})

    def test_finds_impulse_bases_in_both_directions(self):
        demand = order_block_zones(
            [100, 99.8, 99.5, 99.7, 99.9, 100, 100.2, 100.3, 100.4, 100.5, 100.6, 100.7]
        )
        supply = order_block_zones(
            [100, 100.2, 100.5, 100.3, 100.1, 100, 99.8, 99.7, 99.6, 99.5, 99.4, 99.3]
        )

        self.assertEqual(demand["demand"], {"low": 99.5, "high": 99.8})
        self.assertEqual(supply["supply"], {"low": 100.2, "high": 100.5})


class TradedVolumeFlowTests(unittest.TestCase):
    def test_tracks_only_new_cumulative_volume(self):
        state = StockState(Instrument("TEST", "Test", prev_close=100))
        state.on_cash({"ltp": 100, "volume": 100, "seed": True})
        state.on_cash({"ltp": 101, "volume": 140, "seed": True})
        state.on_cash({"ltp": 101, "volume": 140, "seed": True})

        view = state.view(1.0)
        self.assertEqual(view["volume_seq"], 1)
        self.assertEqual(view["volume_flow"], 40)


if __name__ == "__main__":
    unittest.main()
