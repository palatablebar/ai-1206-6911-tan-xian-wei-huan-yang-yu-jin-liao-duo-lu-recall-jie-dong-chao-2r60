"""Data contracts for optimistic-lock thaw rule registry and cache invalidation broadcast."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class CacheConsumer(Protocol):
    """Protocol implemented by downstream modules subscribing to rule config_hash changes."""

    def invalidate_cache(
        self, new_config_hash: str, new_epoch: int, rule_payload: dict[str, object] | None = None
    ) -> int:
        ...


@dataclass(frozen=True)
class ThawRulePublishInput:
    """Candidate thaw and cold-chain rule parameters submitted for publication."""

    rule_id: str
    max_thaw_hours: float
    min_freezer_c: float
    max_freezer_c: float
    max_excursion_minutes: float
    ood_energy_threshold: float
    ips_propensity_floor: float
    temperature_tau: float
    published_by: str = "process_engineer"
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "max_thaw_hours": self.max_thaw_hours,
            "min_freezer_c": self.min_freezer_c,
            "max_freezer_c": self.max_freezer_c,
            "max_excursion_minutes": self.max_excursion_minutes,
            "ood_energy_threshold": self.ood_energy_threshold,
            "ips_propensity_floor": self.ips_propensity_floor,
            "temperature_tau": self.temperature_tau,
            "published_by": self.published_by,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class RulePublicationReceipt:
    """Confirmation of an optimistic-lock publish/rollback and downstream cache invalidation."""

    version: int
    previous_version: int
    rule_id: str
    config_hash: str
    cache_epoch: int
    invalidated_modules: dict[str, int]
    total_cleared_entries: int
    updated_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "previous_version": self.previous_version,
            "rule_id": self.rule_id,
            "config_hash": self.config_hash,
            "cache_epoch": self.cache_epoch,
            "invalidated_modules": dict(self.invalidated_modules),
            "total_cleared_entries": self.total_cleared_entries,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class RuleParameterDelta:
    """Field-level parameter change between two thaw rule versions."""

    field_name: str
    previous_value: float | str
    new_value: float | str
    stricter: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "field_name": self.field_name,
            "previous_value": self.previous_value,
            "new_value": self.new_value,
            "stricter": self.stricter,
        }


@dataclass(frozen=True)
class RuleDiffReport:
    """Structured comparison between an earlier and a newer rule revision."""

    base_version: int
    target_version: int
    base_config_hash: str
    target_config_hash: str
    deltas: tuple[RuleParameterDelta, ...]
    requires_downstream_invalidation: bool

