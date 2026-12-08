"""Unit tests for roll_quota_balancer."""

from __future__ import annotations

import unittest

from resin_prepreg_recall.roll_quota_balancer import RollQuotaBalancerService, StationLotDemand


class TestRollQuotaBalancer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = RollQuotaBalancerService()

    def test_largest_remainder_conservation(self) -> None:
        demands = [
            StationLotDemand("001", "LOT-A", "1.0", "0.33333333", 0, 10, 10),
            StationLotDemand("002", "LOT-B", "1.0", "0.33333333", 0, 10, 10),
            StationLotDemand("007", "LOT-C", "1.0", "0.33333333", 0, 10, 10),
        ]
        res = self.svc.allocate(10, demands)
        self.assertTrue(res.conservation_verified)
        self.assertEqual(res.total_allocated_rolls, 10)
        self.assertEqual(sum(a.allocated_rolls for a in res.allocations), 10)
        counts = sorted(a.allocated_rolls for a in res.allocations)
        self.assertEqual(counts, [3, 3, 4])

    def test_station_cap_spillover_conserves_total(self) -> None:
        demands = [
            StationLotDemand("001", "LOT-A", "3.0", "0.80", 0, 3, 20),
            StationLotDemand("002", "LOT-B", "1.0", "0.20", 0, 15, 20),
        ]
        res = self.svc.allocate(12, demands)
        self.assertTrue(res.conservation_verified)
        self.assertEqual(res.total_allocated_rolls, 12)
        by_station = {a.station_code: a.allocated_rolls for a in res.allocations}
        self.assertEqual(by_station["001"], 3)
        self.assertEqual(by_station["002"], 9)

    def test_shared_lot_stock_not_oversubscribed(self) -> None:
        demands = [
            StationLotDemand("001", "LOT-SHARED", "2.0", "0.60", 1, 8, 7),
            StationLotDemand("002", "LOT-SHARED", "1.0", "0.40", 1, 8, 7),
        ]
        res = self.svc.allocate(12, demands)
        self.assertTrue(res.conservation_verified)
        self.assertEqual(res.effective_target_rolls, 7)
        self.assertEqual(res.total_allocated_rolls, 7)
        self.assertEqual(res.status_code, "CONSERVED_AT_SUPPLY_CAP")

    def test_min_roll_floor_guarantees_respected(self) -> None:
        demands = [
            StationLotDemand("001", "LOT-A", "1.0", "0.05", 3, 10, 10),
            StationLotDemand("002", "LOT-B", "9.0", "0.95", 0, 10, 10),
        ]
        res = self.svc.allocate(10, demands)
        by_station = {a.station_code: a.allocated_rolls for a in res.allocations}
        self.assertGreaterEqual(by_station["001"], 3)
        self.assertEqual(res.total_allocated_rolls, 10)

    def test_empty_or_zero_request_returns_zero(self) -> None:
        empty = self.svc.allocate(0, [])
        self.assertEqual(empty.total_allocated_rolls, 0)
        self.assertTrue(empty.conservation_verified)
        self.assertEqual(empty.status_code, "EMPTY_QUOTA_REQUEST")

    def test_negative_request_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.allocate(-1, [])


if __name__ == "__main__":
    unittest.main()
