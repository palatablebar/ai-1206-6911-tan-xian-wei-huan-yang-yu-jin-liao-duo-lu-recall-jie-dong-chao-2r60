"""Unit tests for prepreg_trace_ledger."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from resin_prepreg_recall.prepreg_trace_ledger import (
    DECISION_BLOCKED_THAW,
    DECISION_RELEASED,
    PrepregTraceLedgerService,
    TraceEntryInput,
)
from resin_prepreg_recall.wal_storage import PrepregWalStore


class TestPrepregTraceLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "ledger.sqlite3"
        self.store = PrepregWalStore(self.db_path)
        self.ledger = PrepregTraceLedgerService(self.store, config_hash="cfg-hash-1")

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_record_and_verify_hash_chain(self) -> None:
        self.ledger.record_batch(
            [
                TraceEntryInput("REQ-1", "LOT-A", "007", DECISION_RELEASED, "OK", "cfg-hash-1", 4),
                TraceEntryInput("REQ-1", "LOT-B", "007", DECISION_BLOCKED_THAW, "EXPIRED", "cfg-hash-1", 0),
            ]
        )
        report = self.ledger.verify_chain()
        self.assertTrue(report.chain_valid)
        self.assertEqual(report.record_count, 2)
        self.assertIsNone(report.broken_seq_no)

    def test_tamper_detection_flags_broken_seq(self) -> None:
        self.ledger.record_entry(
            TraceEntryInput("REQ-1", "LOT-A", "001", DECISION_RELEASED, "OK", "cfg-hash-1", 5)
        )
        self.ledger.record_entry(
            TraceEntryInput("REQ-2", "LOT-B", "002", DECISION_BLOCKED_THAW, "EXPIRED", "cfg-hash-1", 0)
        )
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE prepreg_trace_records SET allocated_rolls = 99 WHERE seq_no = 1")
        conn.commit()
        conn.close()

        report = self.ledger.verify_chain()
        self.assertFalse(report.chain_valid)
        self.assertEqual(report.broken_seq_no, 1)

    def test_atomic_os_replace_export_snapshot(self) -> None:
        self.ledger.record_entry(
            TraceEntryInput("REQ-1", "LOT-A", "007", DECISION_RELEASED, "OK", "cfg-hash-1", 6)
        )
        out_path = Path(self.tmpdir.name) / "exports/snapshot.json"
        snap = self.ledger.export_snapshot(out_path)
        self.assertTrue(out_path.is_file())
        self.assertTrue(snap.chain_valid)
        self.assertEqual(snap.record_count, 1)
        self.assertEqual(snap.total_allocated_rolls, 6)
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["records"]), 1)
        leftover_temps = [p for p in out_path.parent.iterdir() if p.name.startswith(".ledger_")]
        self.assertEqual(leftover_temps, [])

    def test_summary_cache_hit_and_invalidation(self) -> None:
        self.ledger.record_entry(
            TraceEntryInput("REQ-1", "LOT-A", "007", DECISION_RELEASED, "OK", "cfg-hash-1", 3)
        )
        s1 = self.ledger.summarize()
        s2 = self.ledger.summarize()
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])

        cleared = self.ledger.invalidate_cache("cfg-hash-2", 2)
        self.assertEqual(cleared, 1)
        s3 = self.ledger.summarize()
        self.assertFalse(s3["cache_hit"])
        self.assertEqual(s3["config_hash"], "cfg-hash-2")

    def test_unsupported_decision_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.ledger.record_entry(
                TraceEntryInput("REQ-X", "LOT-X", "001", "UNKNOWN_DECISION", "BAD", "cfg-hash-1", 0)
            )

    def test_empty_ledger_exports_valid_genesis_chain(self) -> None:
        out_path = Path(self.tmpdir.name) / "empty.json"
        snap = self.ledger.export_snapshot(out_path)
        self.assertEqual(snap.record_count, 0)
        self.assertTrue(snap.chain_valid)


if __name__ == "__main__":
    unittest.main()
