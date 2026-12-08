"""Data contracts for tamper-evident prepreg release/ban trace ledger and atomic export."""

from __future__ import annotations

from dataclasses import dataclass, field


DECISION_RELEASED = "RELEASED"
DECISION_BLOCKED_THAW = "BLOCKED_THAW"
DECISION_BLOCKED_COLD_CHAIN = "BLOCKED_COLD_CHAIN"
DECISION_REJECTED_OOD = "REJECTED_OOD"
DECISION_REJECTED_SPEC = "REJECTED_SPEC"

VALID_DECISIONS: frozenset[str] = frozenset(
    {
        DECISION_RELEASED,
        DECISION_BLOCKED_THAW,
        DECISION_BLOCKED_COLD_CHAIN,
        DECISION_REJECTED_OOD,
        DECISION_REJECTED_SPEC,
    }
)


@dataclass(frozen=True)
class TraceEntryInput:
    """Audit event describing a released prepreg roll or an expiry/OOD quarantine order."""

    request_id: str
    lot_code: str
    station_code: str
    decision: str
    reason_code: str
    config_hash: str
    allocated_rolls: int = 0
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class LedgerChainReport:
    """Result of verifying the SHA-256 hash chain across all persisted ledger entries."""

    record_count: int
    chain_valid: bool
    broken_seq_no: int | None
    head_hash: str


@dataclass(frozen=True)
class LedgerExportSnapshot:
    """Summary metadata returned after an atomic os.replace JSON ledger dump."""

    export_path: str
    record_count: int
    chain_valid: bool
    released_count: int
    blocked_count: int
    total_allocated_rolls: int
    config_hash: str
    cache_epoch: int

    def to_dict(self) -> dict[str, object]:
        return {
            "export_path": self.export_path,
            "record_count": self.record_count,
            "chain_valid": self.chain_valid,
            "released_count": self.released_count,
            "blocked_count": self.blocked_count,
            "total_allocated_rolls": self.total_allocated_rolls,
            "config_hash": self.config_hash,
            "cache_epoch": self.cache_epoch,
        }
