"""Thaw rule versioning, optimistic locking, and config_hash broadcast invalidation."""

from __future__ import annotations

from typing import Any

from ..wal_storage import PrepregWalStore, RuleVersionNotFoundError
from .contracts import (
    CacheConsumer,
    RuleDiffReport,
    RuleParameterDelta,
    RulePublicationReceipt,
    ThawRulePublishInput,
)


class InvalidThawRuleError(ValueError):
    """Raised when proposed thaw/cold-chain rule parameters violate physical sanity bounds."""


class ThawRuleRegistryService:
    """Manages monotonic rule releases, rollbacks, and downstream module cache invalidation."""

    def __init__(self, store: PrepregWalStore, baseline_policy: dict[str, Any] | None = None) -> None:
        self._store = store
        self._consumers: dict[str, CacheConsumer] = {}
        if baseline_policy is not None:
            self.validate_rule_dict(baseline_policy)
            self._store.ensure_baseline_rule(baseline_policy)

    def register_consumer(self, module_name: str, consumer: CacheConsumer) -> None:
        """Register a downstream module to receive config_hash invalidation broadcasts."""
        self._consumers[module_name] = consumer
        try:
            active = self._store.get_active_rule()
        except RuntimeError:
            return
        consumer.invalidate_cache(
            str(active["config_hash"]),
            int(active["cache_epoch"]),
            rule_payload=active,
        )

    def registered_consumer_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._consumers.keys()))

    def get_active_rule(self) -> dict[str, Any]:
        return self._store.get_active_rule()

    def list_versions(self) -> list[dict[str, Any]]:
        return self._store.list_rule_versions()

    def list_invalidation_events(self) -> list[dict[str, Any]]:
        return self._store.list_invalidation_events()

    def validate_rule_dict(self, spec: dict[str, Any]) -> None:
        if float(spec["max_thaw_hours"]) <= 0.0:
            raise InvalidThawRuleError("max_thaw_hours must be positive")
        if float(spec["min_freezer_c"]) >= float(spec["max_freezer_c"]):
            raise InvalidThawRuleError("min_freezer_c must be strictly lower than max_freezer_c")
        if float(spec["max_excursion_minutes"]) < 0.0:
            raise InvalidThawRuleError("max_excursion_minutes cannot be negative")
        floor = float(spec["ips_propensity_floor"])
        if not (0.0 < floor <= 1.0):
            raise InvalidThawRuleError("ips_propensity_floor must lie in (0, 1]")
        if float(spec["temperature_tau"]) <= 0.0:
            raise InvalidThawRuleError("temperature_tau must be positive")
        if not str(spec.get("rule_id", "")).strip():
            raise InvalidThawRuleError("rule_id must be non-empty")

    def publish_rule(
        self, spec: ThawRulePublishInput, expected_version: int
    ) -> RulePublicationReceipt:
        """Atomically publish a new rule version and broadcast config_hash invalidation."""
        payload = spec.to_dict()
        self.validate_rule_dict(payload)
        updated = self._store.publish_rule_version(payload, expected_version=expected_version)
        return self._broadcast_invalidation(updated)

    def rollback_rule(
        self,
        target_version: int,
        expected_version: int,
        operator: str = "composite_qa_lead",
        reason: str = "Revert policy drift",
    ) -> RulePublicationReceipt:
        """Roll back to a prior rule version via a new monotonic revision and invalidate caches."""
        updated = self._store.rollback_to_version(
            target_version=target_version,
            expected_version=expected_version,
            operator=operator,
            reason=reason,
        )
        return self._broadcast_invalidation(updated)

    def _broadcast_invalidation(self, active_record: dict[str, Any]) -> RulePublicationReceipt:
        new_hash = str(active_record["config_hash"])
        new_epoch = int(active_record["cache_epoch"])
        new_version = int(active_record["version"])
        prev_version = int(active_record.get("previous_version", new_version - 1))

        cleared_by_module: dict[str, int] = {}
        for mod_name in sorted(self._consumers.keys()):
            consumer = self._consumers[mod_name]
            cleared_by_module[mod_name] = int(
                consumer.invalidate_cache(new_hash, new_epoch, rule_payload=active_record)
            )

        if cleared_by_module:
            self._store.record_invalidation_events(
                rule_version=new_version,
                config_hash=new_hash,
                cache_epoch=new_epoch,
                cleared_by_module=cleared_by_module,
            )

        return RulePublicationReceipt(
            version=new_version,
            previous_version=prev_version,
            rule_id=str(active_record["rule_id"]),
            config_hash=new_hash,
            cache_epoch=new_epoch,
            invalidated_modules=cleared_by_module,
            total_cleared_entries=sum(cleared_by_module.values()),
            updated_at_utc=str(active_record["updated_at_utc"]),
        )

    def diff_versions(self, base_version: int, target_version: int) -> RuleDiffReport:
        """Compare two persisted rule versions and report tightening or relaxation deltas."""
        versions = {int(row["version"]): row for row in self._store.list_rule_versions()}
        if base_version not in versions:
            raise RuleVersionNotFoundError(f"Rule version {base_version} not found")
        if target_version not in versions:
            raise RuleVersionNotFoundError(f"Rule version {target_version} not found")

        base = versions[base_version]
        target = versions[target_version]
        tracked_numeric = (
            ("max_thaw_hours", "lower"),
            ("min_freezer_c", "higher"),
            ("max_freezer_c", "lower"),
            ("max_excursion_minutes", "lower"),
            ("ood_energy_threshold", "lower"),
            ("ips_propensity_floor", "higher"),
            ("temperature_tau", "lower"),
        )
        deltas: list[RuleParameterDelta] = []
        for field_name, strict_dir in tracked_numeric:
            old_val = float(base[field_name])
            new_val = float(target[field_name])
            if old_val != new_val:
                stricter = (new_val < old_val) if strict_dir == "lower" else (new_val > old_val)
                deltas.append(
                    RuleParameterDelta(
                        field_name=field_name,
                        previous_value=old_val,
                        new_value=new_val,
                        stricter=stricter,
                    )
                )

        if str(base["rule_id"]) != str(target["rule_id"]):
            deltas.append(
                RuleParameterDelta(
                    field_name="rule_id",
                    previous_value=str(base["rule_id"]),
                    new_value=str(target["rule_id"]),
                    stricter=False,
                )
            )

        return RuleDiffReport(
            base_version=base_version,
            target_version=target_version,
            base_config_hash=str(base["config_hash"]),
            target_config_hash=str(target["config_hash"]),
            deltas=tuple(deltas),
            requires_downstream_invalidation=(str(base["config_hash"]) != str(target["config_hash"])),
        )

    def invalidation_summary_by_module(self) -> dict[str, int]:
        """Aggregate cleared cache entry counts grouped by downstream consumer module."""
        totals: dict[str, int] = {}
        for event in self._store.list_invalidation_events():
            mod = str(event["target_module"])
            totals[mod] = totals.get(mod, 0) + int(event["cleared_entries"])
        return totals
