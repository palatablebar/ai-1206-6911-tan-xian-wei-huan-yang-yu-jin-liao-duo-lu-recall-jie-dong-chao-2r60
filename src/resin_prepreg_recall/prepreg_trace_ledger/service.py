"""Trace ledger persistence, SHA-256 chain verification, and atomic os.replace export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..wal_storage import PrepregWalStore, utc_now_iso
from .contracts import (
    DECISION_RELEASED,
    VALID_DECISIONS,
    LedgerChainReport,
    LedgerExportSnapshot,
    TraceEntryInput,
)


class PrepregTraceLedgerService:
    """Records available roll releases and cure-expiry ban orders with atomic JSON export."""

    def __init__(self, store: PrepregWalStore, config_hash: str = "default-v1") -> None:
        self._store = store
        self._active_config_hash = config_hash
        self._cache_epoch = 1
        self._summary_cache: dict[str, dict[str, Any]] = {}

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cache_epoch(self) -> int:
        return self._cache_epoch

    @property
    def cache_size(self) -> int:
        return len(self._summary_cache)

    def invalidate_cache(
        self, new_config_hash: str, new_epoch: int, rule_payload: dict[str, object] | None = None
    ) -> int:
        """Clear aggregated ledger summary caches when rule config_hash advances."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._cache_epoch = new_epoch
        return cleared

    def record_entry(self, entry: TraceEntryInput) -> dict[str, Any]:
        """Append a single release or ban decision into the WAL hash chain."""
        if entry.decision not in VALID_DECISIONS:
            raise ValueError(f"Unsupported ledger decision: {entry.decision}")
        trace_id = f"TRC-{uuid.uuid4().hex[:16].upper()}"
        persisted = self._store.append_trace_record(
            {
                "trace_id": trace_id,
                "request_id": entry.request_id,
                "lot_code": entry.lot_code,
                "station_code": entry.station_code,
                "decision": entry.decision,
                "reason_code": entry.reason_code,
                "config_hash": entry.config_hash or self._active_config_hash,
                "allocated_rolls": int(entry.allocated_rolls),
                "metadata": dict(entry.metadata),
                "created_at_utc": utc_now_iso(),
            }
        )
        # Invalidate cached rollups whenever new records are appended.
        self._summary_cache.clear()
        return persisted

    def record_batch(self, entries: list[TraceEntryInput]) -> list[dict[str, Any]]:
        """Persist multiple trace entries in deterministic order."""
        return [self.record_entry(item) for item in entries]

    def verify_chain(self) -> LedgerChainReport:
        """Recompute every SHA-256 link from genesis and verify tamper evidence."""
        records = self._store.list_trace_records()
        expected_prev = "0" * 64
        for rec in records:
            if str(rec["prev_hash"]) != expected_prev:
                return LedgerChainReport(
                    record_count=len(records),
                    chain_valid=False,
                    broken_seq_no=int(rec["seq_no"]),
                    head_hash=expected_prev,
                )
            chain_body = "|".join(
                [
                    expected_prev,
                    str(rec["trace_id"]),
                    str(rec["request_id"]),
                    str(rec["lot_code"]),
                    str(rec["station_code"]),
                    str(rec["decision"]),
                    str(rec["reason_code"]),
                    str(rec["config_hash"]),
                    str(int(rec["allocated_rolls"])),
                    str(rec["payload_json"]),
                    str(rec["created_at_utc"]),
                ]
            )
            recomputed = hashlib.sha256(chain_body.encode("utf-8")).hexdigest()
            if recomputed != str(rec["entry_hash"]):
                return LedgerChainReport(
                    record_count=len(records),
                    chain_valid=False,
                    broken_seq_no=int(rec["seq_no"]),
                    head_hash=expected_prev,
                )
            expected_prev = recomputed
        return LedgerChainReport(
            record_count=len(records),
            chain_valid=True,
            broken_seq_no=None,
            head_hash=expected_prev,
        )

    def summarize(self) -> dict[str, Any]:
        """Compute cached summary counts over persisted release and quarantine records."""
        cache_key = f"{self._active_config_hash}:{self._cache_epoch}"
        cached = self._summary_cache.get(cache_key)
        if cached is not None:
            result = dict(cached)
            result["cache_hit"] = True
            return result

        records = self._store.list_trace_records()
        released = sum(1 for r in records if r["decision"] == DECISION_RELEASED)
        blocked = len(records) - released
        total_rolls = sum(int(r["allocated_rolls"]) for r in records if r["decision"] == DECISION_RELEASED)
        by_reason: dict[str, int] = {}
        for rec in records:
            code = str(rec["reason_code"])
            by_reason[code] = by_reason.get(code, 0) + 1

        summary = {
            "record_count": len(records),
            "released_count": released,
            "blocked_count": blocked,
            "total_allocated_rolls": total_rolls,
            "reason_counts": by_reason,
            "config_hash": self._active_config_hash,
            "cache_epoch": self._cache_epoch,
            "cache_hit": False,
        }
        self._summary_cache[cache_key] = dict(summary)
        return summary

    def export_snapshot(self, target_path: str | Path) -> LedgerExportSnapshot:
        """Atomically write the full verified trace ledger to JSON using os.replace."""
        out_path = Path(target_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        records = self._store.list_trace_records()
        chain_report = self.verify_chain()
        summary = self.summarize()

        payload = {
            "exported_at_utc": utc_now_iso(),
            "config_hash": self._active_config_hash,
            "cache_epoch": self._cache_epoch,
            "chain_valid": chain_report.chain_valid,
            "head_hash": chain_report.head_hash,
            "summary": summary,
            "records": [
                {
                    "seq_no": int(r["seq_no"]),
                    "trace_id": r["trace_id"],
                    "request_id": r["request_id"],
                    "lot_code": r["lot_code"],
                    "station_code": r["station_code"],
                    "decision": r["decision"],
                    "reason_code": r["reason_code"],
                    "config_hash": r["config_hash"],
                    "allocated_rolls": int(r["allocated_rolls"]),
                    "metadata": json.loads(str(r["payload_json"])),
                    "prev_hash": r["prev_hash"],
                    "entry_hash": r["entry_hash"],
                    "created_at_utc": r["created_at_utc"],
                }
                for r in records
            ],
        }

        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".ledger_", suffix=".tmp", dir=str(out_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, out_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return LedgerExportSnapshot(
            export_path=str(out_path),
            record_count=len(records),
            chain_valid=chain_report.chain_valid,
            released_count=int(summary["released_count"]),
            blocked_count=int(summary["blocked_count"]),
            total_allocated_rolls=int(summary["total_allocated_rolls"]),
            config_hash=self._active_config_hash,
            cache_epoch=self._cache_epoch,
        )
