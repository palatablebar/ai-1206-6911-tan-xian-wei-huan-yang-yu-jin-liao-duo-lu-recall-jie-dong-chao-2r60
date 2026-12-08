"""Data contracts for half-open UTC thaw expiry and cold-chain excursion gating."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ThawGatePolicy:
    """Active cold-chain and thaw-life rule thresholds bound to a config_hash."""

    version: int
    config_hash: str
    max_thaw_hours: float = 168.0
    min_freezer_c: float = -24.0
    max_freezer_c: float = -15.0
    max_excursion_minutes: float = 45.0


@dataclass(frozen=True)
class ThawLotState:
    """Lot thermal history and thaw timing interval passed to the expiry gate."""

    lot_code: str
    thaw_start_utc: str
    expiry_end_utc: str
    freezer_temp_c: float
    excursion_minutes: float
    available_rolls: int
    thaw_segments: tuple[tuple[str, str], ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ThawGateDecision:
    """Deterministic admission or ban decision for a single prepreg lot."""

    lot_code: str
    allowed: bool
    status_code: str
    remaining_thaw_hours: float
    thaw_start_utc: str
    expiry_end_utc: str
    evaluated_at_utc: str
    freezer_temp_c: float
    excursion_minutes: float
    overlap_conflicts: tuple[str, ...]
    policy_version: int
    config_hash: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "lot_code": self.lot_code,
            "allowed": self.allowed,
            "status_code": self.status_code,
            "remaining_thaw_hours": round(self.remaining_thaw_hours, 4),
            "thaw_start_utc": self.thaw_start_utc,
            "expiry_end_utc": self.expiry_end_utc,
            "evaluated_at_utc": self.evaluated_at_utc,
            "freezer_temp_c": self.freezer_temp_c,
            "excursion_minutes": self.excursion_minutes,
            "overlap_conflicts": list(self.overlap_conflicts),
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class GateEvaluationBatch:
    """Partitioned allowed and banned prepreg lot pools after thermal gating."""

    allowed_lots: tuple[ThawGateDecision, ...]
    blocked_lots: tuple[ThawGateDecision, ...]
    config_hash: str
    cache_epoch: int
