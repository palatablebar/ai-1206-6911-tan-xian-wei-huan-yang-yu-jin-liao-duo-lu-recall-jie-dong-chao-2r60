"""Data contracts for Decimal largest-remainder roll quota balancing."""

from __future__ import annotations

from dataclasses import dataclass


class QuotaConservationError(RuntimeError):
    """Raised when allocated prepreg rolls violate strict conservation invariants."""


@dataclass(frozen=True)
class StationLotDemand:
    """Demand edge requesting integer prepreg rolls for a layup station and lot."""

    station_code: str
    lot_code: str
    priority_weight: str
    calibrated_score: str
    min_rolls: int
    max_rolls: int
    available_lot_rolls: int


@dataclass(frozen=True)
class RollAllocationLine:
    """Resulting roll allocation for a single (station_code, lot_code) demand."""

    station_code: str
    lot_code: str
    exact_share: str
    allocated_rolls: int
    remainder_fraction: str
    effective_cap: int
    min_applied: int

    def to_dict(self) -> dict[str, object]:
        return {
            "station_code": self.station_code,
            "lot_code": self.lot_code,
            "exact_share": self.exact_share,
            "allocated_rolls": self.allocated_rolls,
            "remainder_fraction": self.remainder_fraction,
            "effective_cap": self.effective_cap,
            "min_applied": self.min_applied,
        }


@dataclass(frozen=True)
class QuotaBalanceSummary:
    """Conserved roll allocation plan across stations and prepreg lots."""

    total_requested_rolls: int
    effective_target_rolls: int
    total_allocated_rolls: int
    conservation_verified: bool
    allocations: tuple[RollAllocationLine, ...]
    status_code: str
