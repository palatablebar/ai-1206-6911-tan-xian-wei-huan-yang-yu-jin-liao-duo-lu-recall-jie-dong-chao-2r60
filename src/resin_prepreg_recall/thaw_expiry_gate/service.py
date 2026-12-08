"""Strict half-open UTC [thaw_start, expiry_end) gate and cold-chain excursion check."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .contracts import GateEvaluationBatch, ThawGateDecision, ThawGatePolicy, ThawLotState


def parse_utc_timestamp(raw_ts: str) -> datetime:
    """Parse ISO-8601 timestamp with Z or offset and normalize strictly to UTC."""
    text = raw_ts.strip()
    if not text:
        raise ValueError("Empty timestamp string")
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def detect_segment_overlaps(segments: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    """Detect overlapping half-open [start, end) thaw log intervals; touching endpoints are valid."""
    if not segments:
        return ()
    parsed: list[tuple[datetime, datetime, str, str]] = []
    conflicts: list[str] = []
    for raw_start, raw_end in segments:
        start_dt = parse_utc_timestamp(raw_start)
        end_dt = parse_utc_timestamp(raw_end)
        if end_dt <= start_dt:
            conflicts.append(f"invalid_span:{raw_start}..{raw_end}")
            continue
        parsed.append((start_dt, end_dt, raw_start, raw_end))

    parsed.sort(key=lambda item: (item[0], item[1]))
    for i in range(len(parsed) - 1):
        _, end_a, s_a, e_a = parsed[i]
        start_b, _, s_b, e_b = parsed[i + 1]
        # Half-open intervals [a0, a1) and [b0, b1) overlap iff b0 < a1.
        if start_b < end_a:
            conflicts.append(f"overlap:[{s_a},{e_a})~[{s_b},{e_b})")
    return tuple(conflicts)


class ThawExpiryGateService:
    """Enforces half-open UTC thaw windows, cold-chain bounds, and cache invalidation."""

    def __init__(self, policy: ThawGatePolicy | None = None) -> None:
        self._policy = policy or ThawGatePolicy(version=1, config_hash="default-v1")
        self._cache_epoch = 1
        self._decision_cache: dict[str, ThawGateDecision] = {}

    @property
    def policy(self) -> ThawGatePolicy:
        return self._policy

    @property
    def active_config_hash(self) -> str:
        return self._policy.config_hash

    @property
    def cache_epoch(self) -> int:
        return self._cache_epoch

    @property
    def cache_size(self) -> int:
        return len(self._decision_cache)

    def update_policy(self, new_policy: ThawGatePolicy, cache_epoch: int) -> int:
        """Apply updated policy parameters and purge stale cached gate decisions."""
        cleared = len(self._decision_cache)
        self._decision_cache.clear()
        self._policy = new_policy
        self._cache_epoch = cache_epoch
        return cleared

    def invalidate_cache(self, new_config_hash: str, new_epoch: int, rule_payload: dict[str, object] | None = None) -> int:
        """Invalidate cached decisions upon external rule registry publish or rollback."""
        cleared = len(self._decision_cache)
        self._decision_cache.clear()
        if rule_payload is not None:
            self._policy = ThawGatePolicy(
                version=int(rule_payload.get("version", self._policy.version)),
                config_hash=new_config_hash,
                max_thaw_hours=float(rule_payload.get("max_thaw_hours", self._policy.max_thaw_hours)),
                min_freezer_c=float(rule_payload.get("min_freezer_c", self._policy.min_freezer_c)),
                max_freezer_c=float(rule_payload.get("max_freezer_c", self._policy.max_freezer_c)),
                max_excursion_minutes=float(
                    rule_payload.get("max_excursion_minutes", self._policy.max_excursion_minutes)
                ),
            )
        else:
            self._policy = ThawGatePolicy(
                version=self._policy.version,
                config_hash=new_config_hash,
                max_thaw_hours=self._policy.max_thaw_hours,
                min_freezer_c=self._policy.min_freezer_c,
                max_freezer_c=self._policy.max_freezer_c,
                max_excursion_minutes=self._policy.max_excursion_minutes,
            )
        self._cache_epoch = new_epoch
        return cleared

    def inspect_lot(self, lot: ThawLotState, evaluated_at_utc: str) -> ThawGateDecision:
        """Evaluate a single lot with strict [thaw_start, expiry_end) UTC half-open semantics."""
        eval_dt = parse_utc_timestamp(evaluated_at_utc)
        eval_iso = eval_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        cache_key = self._build_cache_key(lot, eval_iso)
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            return ThawGateDecision(
                lot_code=cached.lot_code,
                allowed=cached.allowed,
                status_code=cached.status_code,
                remaining_thaw_hours=cached.remaining_thaw_hours,
                thaw_start_utc=cached.thaw_start_utc,
                expiry_end_utc=cached.expiry_end_utc,
                evaluated_at_utc=cached.evaluated_at_utc,
                freezer_temp_c=cached.freezer_temp_c,
                excursion_minutes=cached.excursion_minutes,
                overlap_conflicts=cached.overlap_conflicts,
                policy_version=cached.policy_version,
                config_hash=cached.config_hash,
                cache_hit=True,
            )

        decision = self._evaluate_uncached(lot, eval_dt, eval_iso)
        self._decision_cache[cache_key] = decision
        return decision

    def evaluate_batch(
        self, lots: list[ThawLotState], evaluated_at_utc: str
    ) -> GateEvaluationBatch:
        """Partition a lot batch into allowed release candidates and banned lots."""
        allowed: list[ThawGateDecision] = []
        blocked: list[ThawGateDecision] = []
        for lot in lots:
            decision = self.inspect_lot(lot, evaluated_at_utc)
            if decision.allowed:
                allowed.append(decision)
            else:
                blocked.append(decision)
        return GateEvaluationBatch(
            allowed_lots=tuple(allowed),
            blocked_lots=tuple(blocked),
            config_hash=self._policy.config_hash,
            cache_epoch=self._cache_epoch,
        )

    def _evaluate_uncached(
        self, lot: ThawLotState, eval_dt: datetime, eval_iso: str
    ) -> ThawGateDecision:
        try:
            start_dt = parse_utc_timestamp(lot.thaw_start_utc)
            end_dt = parse_utc_timestamp(lot.expiry_end_utc)
        except ValueError:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_MALFORMED_TIMESTAMP",
                remaining_hours=0.0,
                start_iso=lot.thaw_start_utc,
                end_iso=lot.expiry_end_utc,
                eval_iso=eval_iso,
                overlaps=(),
            )

        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            overlaps = detect_segment_overlaps(lot.thaw_segments)
        except ValueError:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_MALFORMED_SEGMENT_TIMESTAMP",
                remaining_hours=0.0,
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=("malformed_segment",),
            )

        if end_dt <= start_dt:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_INVALID_THAW_WINDOW",
                remaining_hours=0.0,
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=overlaps,
            )

        if overlaps:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_OVERLAPPING_THAW_RECORDS",
                remaining_hours=max(0.0, (end_dt - eval_dt).total_seconds() / 3600.0),
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=overlaps,
            )

        if lot.available_rolls <= 0:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_ZERO_STOCK",
                remaining_hours=max(0.0, (end_dt - eval_dt).total_seconds() / 3600.0),
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        if lot.freezer_temp_c > self._policy.max_freezer_c or lot.freezer_temp_c < self._policy.min_freezer_c:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_FREEZER_TEMP_EXCURSION",
                remaining_hours=max(0.0, (end_dt - eval_dt).total_seconds() / 3600.0),
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        if lot.excursion_minutes > self._policy.max_excursion_minutes:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_COLD_CHAIN_BROKEN",
                remaining_hours=max(0.0, (end_dt - eval_dt).total_seconds() / 3600.0),
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        if eval_dt < start_dt:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_NOT_THAWED_YET",
                remaining_hours=(end_dt - start_dt).total_seconds() / 3600.0,
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        # Half-open interval [thaw_start, expiry_end): eval_dt == expiry_end is expired!
        if eval_dt >= end_dt:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_THAW_EXPIRED",
                remaining_hours=0.0,
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        elapsed_hours = (eval_dt - start_dt).total_seconds() / 3600.0
        if elapsed_hours > self._policy.max_thaw_hours:
            return self._make_decision(
                lot,
                allowed=False,
                status_code="BLOCKED_EXCEEDED_POLICY_THAW_LIFE",
                remaining_hours=0.0,
                start_iso=start_iso,
                end_iso=end_iso,
                eval_iso=eval_iso,
                overlaps=(),
            )

        policy_end_remaining = self._policy.max_thaw_hours - elapsed_hours
        window_remaining = (end_dt - eval_dt).total_seconds() / 3600.0
        remaining = min(policy_end_remaining, window_remaining)
        return self._make_decision(
            lot,
            allowed=True,
            status_code="ALLOWED_ACTIVE_THAW",
            remaining_hours=remaining,
            start_iso=start_iso,
            end_iso=end_iso,
            eval_iso=eval_iso,
            overlaps=(),
        )

    def _make_decision(
        self,
        lot: ThawLotState,
        allowed: bool,
        status_code: str,
        remaining_hours: float,
        start_iso: str,
        end_iso: str,
        eval_iso: str,
        overlaps: tuple[str, ...],
    ) -> ThawGateDecision:
        return ThawGateDecision(
            lot_code=lot.lot_code,
            allowed=allowed,
            status_code=status_code,
            remaining_thaw_hours=remaining_hours,
            thaw_start_utc=start_iso,
            expiry_end_utc=end_iso,
            evaluated_at_utc=eval_iso,
            freezer_temp_c=lot.freezer_temp_c,
            excursion_minutes=lot.excursion_minutes,
            overlap_conflicts=overlaps,
            policy_version=self._policy.version,
            config_hash=self._policy.config_hash,
            cache_hit=False,
        )

    def _build_cache_key(self, lot: ThawLotState, eval_iso: str) -> str:
        payload = {
            "lot": lot.lot_code,
            "start": lot.thaw_start_utc,
            "end": lot.expiry_end_utc,
            "temp": lot.freezer_temp_c,
            "exc": lot.excursion_minutes,
            "rolls": lot.available_rolls,
            "segs": lot.thaw_segments,
            "eval": eval_iso,
            "cfg": self._policy.config_hash,
            "epoch": self._cache_epoch,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
