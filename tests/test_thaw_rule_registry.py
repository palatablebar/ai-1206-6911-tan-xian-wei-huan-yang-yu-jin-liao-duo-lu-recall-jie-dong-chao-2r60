"""Unit tests for thaw_rule_registry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from resin_prepreg_recall.prepreg_trace_ledger import PrepregTraceLedgerService, TraceEntryInput
from resin_prepreg_recall.resin_ips_scorer import CandidateScoreInput, ResinIpsScorerService
from resin_prepreg_recall.thaw_expiry_gate import ThawExpiryGateService, ThawLotState
from resin_prepreg_recall.thaw_rule_registry import (
    InvalidThawRuleError,
    ThawRulePublishInput,
    ThawRuleRegistryService,
)
from resin_prepreg_recall.wal_storage import (
    PrepregWalStore,
    RuleVersionNotFoundError,
    StaleRuleVersionError,
)


def _baseline_policy() -> dict[str, object]:
    return {
        "rule_id": "THAW-AERO-2026-Q4",
        "max_thaw_hours": 168.0,
        "min_freezer_c": -24.0,
        "max_freezer_c": -15.0,
        "max_excursion_minutes": 45.0,
        "ood_energy_threshold": 2.35,
        "ips_propensity_floor": 0.15,
        "temperature_tau": 1.25,
        "published_by": "test_seed",
        "notes": "Baseline policy",
    }


class TestThawRuleRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "rules.sqlite3"
        self.store = PrepregWalStore(self.db_path)
        self.registry = ThawRuleRegistryService(self.store, baseline_policy=_baseline_policy())

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_baseline_seeded_as_version_one(self) -> None:
        active = self.registry.get_active_rule()
        self.assertEqual(active["version"], 1)
        self.assertEqual(active["cache_epoch"], 1)
        self.assertEqual(len(active["config_hash"]), 64)

    def test_stale_version_conflict_rejected(self) -> None:
        receipt = self.registry.publish_rule(
            ThawRulePublishInput(
                rule_id="THAW-AERO-2026-Q4",
                max_thaw_hours=144.0,
                min_freezer_c=-24.0,
                max_freezer_c=-15.0,
                max_excursion_minutes=30.0,
                ood_energy_threshold=2.35,
                ips_propensity_floor=0.15,
                temperature_tau=1.20,
            ),
            expected_version=1,
        )
        self.assertEqual(receipt.version, 2)

        with self.assertRaises(StaleRuleVersionError) as ctx:
            self.registry.publish_rule(
                ThawRulePublishInput(
                    rule_id="THAW-AERO-2026-Q4",
                    max_thaw_hours=192.0,
                    min_freezer_c=-24.0,
                    max_freezer_c=-15.0,
                    max_excursion_minutes=60.0,
                    ood_energy_threshold=2.50,
                    ips_propensity_floor=0.15,
                    temperature_tau=1.50,
                ),
                expected_version=1,
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.registry.get_active_rule()["version"], 2)

    def test_broadcast_invalidation_across_consumers(self) -> None:
        gate = ThawExpiryGateService()
        scorer = ResinIpsScorerService()
        ledger = PrepregTraceLedgerService(self.store)
        self.registry.register_consumer("thaw_expiry_gate", gate)
        self.registry.register_consumer("resin_ips_scorer", scorer)
        self.registry.register_consumer("prepreg_trace_ledger", ledger)

        # Warm caches in all 3 downstream consumers.
        lot = ThawLotState("LOT-1", "2026-12-05T00:00:00Z", "2026-12-10T00:00:00Z", -18.0, 35.0, 5)
        gate.inspect_lot(lot, "2026-12-06T00:00:00Z")
        scorer.score_batch(
            "R-1",
            [
                CandidateScoreInput(
                    "LOT-1", 0.02, 0.6, 2, 0.3, 96.0, 294.0, 35.0, 180.0, 194.0
                )
            ],
        )
        ledger.record_entry(
            TraceEntryInput("R-1", "LOT-1", "001", "RELEASED", "OK", gate.active_config_hash, 2)
        )
        ledger.summarize()

        self.assertEqual(gate.cache_size, 1)
        self.assertEqual(scorer.cache_size, 1)
        self.assertEqual(ledger.cache_size, 1)

        receipt = self.registry.publish_rule(
            ThawRulePublishInput(
                rule_id="THAW-AERO-2026-Q4",
                max_thaw_hours=120.0,
                min_freezer_c=-24.0,
                max_freezer_c=-16.0,
                max_excursion_minutes=20.0,
                ood_energy_threshold=2.20,
                ips_propensity_floor=0.20,
                temperature_tau=1.10,
            ),
            expected_version=1,
        )
        self.assertEqual(receipt.total_cleared_entries, 3)
        self.assertEqual(gate.cache_size, 0)
        self.assertEqual(scorer.cache_size, 0)
        self.assertEqual(ledger.cache_size, 0)
        self.assertEqual(gate.active_config_hash, receipt.config_hash)
        self.assertEqual(scorer.active_config_hash, receipt.config_hash)
        self.assertEqual(ledger.active_config_hash, receipt.config_hash)

        events = self.registry.list_invalidation_events()
        self.assertEqual(len(events), 3)
        summary = self.registry.invalidation_summary_by_module()
        self.assertEqual(summary["thaw_expiry_gate"], 1)
        self.assertEqual(summary["resin_ips_scorer"], 1)
        self.assertEqual(summary["prepreg_trace_ledger"], 1)
        diff = self.registry.diff_versions(1, 2)
        self.assertTrue(diff.requires_downstream_invalidation)
        self.assertTrue(any(d.field_name == "max_thaw_hours" and d.stricter for d in diff.deltas))

    def test_rollback_creates_monotonic_v3_with_v1_config_hash(self) -> None:
        v1_hash = self.registry.get_active_rule()["config_hash"]
        self.registry.publish_rule(
            ThawRulePublishInput(
                rule_id="THAW-AERO-2026-Q4",
                max_thaw_hours=100.0,
                min_freezer_c=-24.0,
                max_freezer_c=-15.0,
                max_excursion_minutes=15.0,
                ood_energy_threshold=2.0,
                ips_propensity_floor=0.20,
                temperature_tau=1.0,
            ),
            expected_version=1,
        )
        rb = self.registry.rollback_rule(target_version=1, expected_version=2, operator="qa_lead")
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.previous_version, 2)
        self.assertEqual(rb.config_hash, v1_hash)
        self.assertEqual(rb.cache_epoch, 3)

    def test_invalid_rule_parameters_rejected(self) -> None:
        with self.assertRaises(InvalidThawRuleError):
            self.registry.publish_rule(
                ThawRulePublishInput(
                    rule_id="THAW-BAD",
                    max_thaw_hours=-10.0,
                    min_freezer_c=-24.0,
                    max_freezer_c=-15.0,
                    max_excursion_minutes=10.0,
                    ood_energy_threshold=2.0,
                    ips_propensity_floor=0.15,
                    temperature_tau=1.0,
                ),
                expected_version=1,
            )

    def test_rollback_missing_version_raises_not_found(self) -> None:
        with self.assertRaises(RuleVersionNotFoundError):
            self.registry.rollback_rule(target_version=99, expected_version=1)


if __name__ == "__main__":
    unittest.main()
