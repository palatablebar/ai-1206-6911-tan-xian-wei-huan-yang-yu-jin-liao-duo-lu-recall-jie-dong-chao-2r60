"""Unit tests for thaw_expiry_gate."""

from __future__ import annotations

import unittest

from resin_prepreg_recall.thaw_expiry_gate import (
    ThawExpiryGateService,
    ThawGatePolicy,
    ThawLotState,
    detect_segment_overlaps,
    parse_utc_timestamp,
)


class TestThawExpiryGate(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ThawGatePolicy(
            version=1,
            config_hash="hash-v1",
            max_thaw_hours=168.0,
            min_freezer_c=-24.0,
            max_freezer_c=-15.0,
            max_excursion_minutes=45.0,
        )
        self.gate = ThawExpiryGateService(self.policy)

    def test_half_open_boundary_and_timezone_norm(self) -> None:
        # +08:00 start 2026-11-29T08:00:00+08:00 == 2026-11-29T00:00:00Z
        # expiry_end == 2026-12-06T00:00:00Z (168h exact)
        lot = ThawLotState(
            lot_code="LOT-BOUNDARY",
            thaw_start_utc="2026-11-29T08:00:00+08:00",
            expiry_end_utc="2026-12-06T00:00:00Z",
            freezer_temp_c=-18.5,
            excursion_minutes=10.0,
            available_rolls=5,
        )
        # 1 second before expiry_end is allowed
        ok_dec = self.gate.inspect_lot(lot, "2026-12-05T23:59:59Z")
        self.assertTrue(ok_dec.allowed)
        self.assertEqual(ok_dec.status_code, "ALLOWED_ACTIVE_THAW")

        # Exact expiry_end instant MUST be blocked under [start, end)
        exp_dec = self.gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        self.assertFalse(exp_dec.allowed)
        self.assertEqual(exp_dec.status_code, "BLOCKED_THAW_EXPIRED")

        # Equivalent +08:00 representation of expiry_end MUST also be blocked
        exp_tz8 = self.gate.inspect_lot(lot, "2026-12-06T08:00:00+08:00")
        self.assertFalse(exp_tz8.allowed)
        self.assertEqual(exp_tz8.status_code, "BLOCKED_THAW_EXPIRED")

    def test_start_boundary_inclusive_and_before_start_blocked(self) -> None:
        lot = ThawLotState(
            lot_code="LOT-START",
            thaw_start_utc="2026-12-05T00:00:00Z",
            expiry_end_utc="2026-12-10T00:00:00Z",
            freezer_temp_c=-18.0,
            excursion_minutes=0.0,
            available_rolls=6,
        )
        at_start = self.gate.inspect_lot(lot, "2026-12-05T00:00:00Z")
        self.assertTrue(at_start.allowed)
        before_start = self.gate.inspect_lot(lot, "2026-12-04T23:59:59Z")
        self.assertFalse(before_start.allowed)
        self.assertEqual(before_start.status_code, "BLOCKED_NOT_THAWED_YET")

    def test_adjacent_segments_allowed_but_overlapping_segments_blocked(self) -> None:
        adjacent = (
            ("2026-12-04T00:00:00Z", "2026-12-06T00:00:00Z"),
            ("2026-12-06T00:00:00Z", "2026-12-08T00:00:00Z"),
        )
        self.assertEqual(detect_segment_overlaps(adjacent), ())

        overlapping = (
            ("2026-12-04T00:00:00Z", "2026-12-07T00:00:00Z"),
            ("2026-12-06T12:00:00Z", "2026-12-09T00:00:00Z"),
        )
        self.assertEqual(len(detect_segment_overlaps(overlapping)), 1)

        lot = ThawLotState(
            lot_code="LOT-OVERLAP",
            thaw_start_utc="2026-12-04T00:00:00Z",
            expiry_end_utc="2026-12-10T00:00:00Z",
            freezer_temp_c=-18.0,
            excursion_minutes=5.0,
            available_rolls=4,
            thaw_segments=overlapping,
        )
        dec = self.gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.status_code, "BLOCKED_OVERLAPPING_THAW_RECORDS")

    def test_cold_chain_temp_and_excursion_duration_blocking(self) -> None:
        warm_lot = ThawLotState(
            lot_code="LOT-WARM",
            thaw_start_utc="2026-12-05T00:00:00Z",
            expiry_end_utc="2026-12-10T00:00:00Z",
            freezer_temp_c=-10.0,
            excursion_minutes=10.0,
            available_rolls=4,
        )
        dec_warm = self.gate.inspect_lot(warm_lot, "2026-12-06T00:00:00Z")
        self.assertFalse(dec_warm.allowed)
        self.assertEqual(dec_warm.status_code, "BLOCKED_FREEZER_TEMP_EXCURSION")

        long_exc = ThawLotState(
            lot_code="LOT-LONG-EXC",
            thaw_start_utc="2026-12-05T00:00:00Z",
            expiry_end_utc="2026-12-10T00:00:00Z",
            freezer_temp_c=-18.0,
            excursion_minutes=90.0,
            available_rolls=4,
        )
        dec_exc = self.gate.inspect_lot(long_exc, "2026-12-06T00:00:00Z")
        self.assertFalse(dec_exc.allowed)
        self.assertEqual(dec_exc.status_code, "BLOCKED_COLD_CHAIN_BROKEN")

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        lot = ThawLotState(
            lot_code="LOT-CACHE",
            thaw_start_utc="2026-12-05T00:00:00Z",
            expiry_end_utc="2026-12-10T00:00:00Z",
            freezer_temp_c=-18.0,
            excursion_minutes=30.0,
            available_rolls=6,
        )
        first = self.gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        second = self.gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertTrue(second.allowed)

        cleared = self.gate.invalidate_cache(
            "hash-v2",
            2,
            rule_payload={"version": 2, "max_excursion_minutes": 15.0},
        )
        self.assertEqual(cleared, 1)
        self.assertEqual(self.gate.cache_size, 0)
        third = self.gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        self.assertFalse(third.cache_hit)
        self.assertFalse(third.allowed)
        self.assertEqual(third.status_code, "BLOCKED_COLD_CHAIN_BROKEN")

    def test_utc_timestamp_parsing_consistency(self) -> None:
        dt_z = parse_utc_timestamp("2026-12-06T00:00:00Z")
        dt_plus8 = parse_utc_timestamp("2026-12-06T08:00:00+08:00")
        self.assertEqual(dt_z, dt_plus8)


if __name__ == "__main__":
    unittest.main()
