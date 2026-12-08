"""SQLite WAL persistence engine for thaw policy versioning and prepreg trace records."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StaleRuleVersionError(RuntimeError):
    """Raised when a policy update or rollback carries an outdated expected_version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Rule version conflict: expected={expected_version}, current={actual_version}"
        )


class RuleVersionNotFoundError(KeyError):
    """Raised when a requested historical rule version does not exist."""


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with explicit Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_rule_digest(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest for policy configuration parameters."""
    canonical_keys = {
        "rule_id": str(payload["rule_id"]),
        "max_thaw_hours": round(float(payload["max_thaw_hours"]), 6),
        "min_freezer_c": round(float(payload["min_freezer_c"]), 6),
        "max_freezer_c": round(float(payload["max_freezer_c"]), 6),
        "max_excursion_minutes": round(float(payload["max_excursion_minutes"]), 6),
        "ood_energy_threshold": round(float(payload["ood_energy_threshold"]), 6),
        "ips_propensity_floor": round(float(payload["ips_propensity_floor"]), 6),
        "temperature_tau": round(float(payload["temperature_tau"]), 6),
    }
    encoded = json.dumps(canonical_keys, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class PrepregWalStore:
    """Transaction-safe SQLite WAL store managing rule versions, invalidations, and trace chains."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._persistent_conn: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            self._persistent_conn = self._open_connection()
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _connect(self) -> tuple[sqlite3.Connection, bool]:
        if self._persistent_conn is not None:
            return self._persistent_conn, False
        return self._open_connection(), True

    def close(self) -> None:
        if self._persistent_conn is not None:
            self._persistent_conn.close()
            self._persistent_conn = None

    def _init_schema(self) -> None:
        conn, should_close = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS thaw_rule_versions (
                    version INTEGER PRIMARY KEY,
                    rule_id TEXT NOT NULL,
                    max_thaw_hours REAL NOT NULL,
                    min_freezer_c REAL NOT NULL,
                    max_freezer_c REAL NOT NULL,
                    max_excursion_minutes REAL NOT NULL,
                    ood_energy_threshold REAL NOT NULL,
                    ips_propensity_floor REAL NOT NULL,
                    temperature_tau REAL NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    published_by TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS thaw_rule_active (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    cache_epoch INTEGER NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    FOREIGN KEY (active_version) REFERENCES thaw_rule_versions(version)
                );

                CREATE TABLE IF NOT EXISTS cache_invalidation_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    cache_epoch INTEGER NOT NULL,
                    target_module TEXT NOT NULL,
                    cleared_entries INTEGER NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS prepreg_trace_records (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    trace_id TEXT UNIQUE NOT NULL,
                    request_id TEXT NOT NULL,
                    lot_code TEXT NOT NULL,
                    station_code TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    allocated_rolls INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
        finally:
            if should_close:
                conn.close()

    def ensure_baseline_rule(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Seed version 1 into the WAL tables if no active rule exists yet."""
        conn, should_close = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT active_version FROM thaw_rule_active WHERE singleton_id = 1"
            ).fetchone()
            if row is not None:
                conn.execute("COMMIT")
                return self.get_active_rule()

            now = utc_now_iso()
            digest = compute_rule_digest(spec)
            conn.execute(
                """
                INSERT INTO thaw_rule_versions (
                    version, rule_id, max_thaw_hours, min_freezer_c, max_freezer_c,
                    max_excursion_minutes, ood_energy_threshold, ips_propensity_floor,
                    temperature_tau, config_hash, status, published_by, notes, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    str(spec["rule_id"]),
                    float(spec["max_thaw_hours"]),
                    float(spec["min_freezer_c"]),
                    float(spec["max_freezer_c"]),
                    float(spec["max_excursion_minutes"]),
                    float(spec["ood_energy_threshold"]),
                    float(spec["ips_propensity_floor"]),
                    float(spec["temperature_tau"]),
                    digest,
                    "ACTIVE",
                    str(spec.get("published_by", "system_seed")),
                    str(spec.get("notes", "Initial policy baseline")),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO thaw_rule_active (
                    singleton_id, active_version, config_hash, cache_epoch, updated_at_utc
                ) VALUES (1, 1, ?, 1, ?)
                """,
                (digest, now),
            )
            conn.execute("COMMIT")
            return self.get_active_rule()
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            if should_close:
                conn.close()

    def get_active_rule(self) -> dict[str, Any]:
        """Fetch currently active rule parameters together with cache_epoch."""
        conn, should_close = self._connect()
        try:
            row = conn.execute(
                """
                SELECT v.*, a.cache_epoch, a.updated_at_utc
                FROM thaw_rule_active a
                JOIN thaw_rule_versions v ON v.version = a.active_version
                WHERE a.singleton_id = 1
                """
            ).fetchone()
            if row is None:
                raise RuntimeError("No active thaw rule initialized in store")
            return dict(row)
        finally:
            if should_close:
                conn.close()

    def list_rule_versions(self) -> list[dict[str, Any]]:
        """List all persisted thaw rule revisions ordered by descending version."""
        conn, should_close = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM thaw_rule_versions ORDER BY version DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            if should_close:
                conn.close()

    def publish_rule_version(
        self, spec: dict[str, Any], expected_version: int
    ) -> dict[str, Any]:
        """Publish a new monotonic rule version using BEGIN IMMEDIATE optimistic locking."""
        conn, should_close = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT active_version, cache_epoch FROM thaw_rule_active WHERE singleton_id = 1"
            ).fetchone()
            if active is None:
                raise RuntimeError("Active rule table not initialized")
            current_version = int(active["active_version"])
            if current_version != expected_version:
                raise StaleRuleVersionError(expected_version, current_version)

            max_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM thaw_rule_versions"
            ).fetchone()
            next_version = int(max_row["max_ver"]) + 1
            next_epoch = int(active["cache_epoch"]) + 1
            digest = compute_rule_digest(spec)
            now = utc_now_iso()

            conn.execute(
                "UPDATE thaw_rule_versions SET status = 'SUPERSEDED' WHERE version = ?",
                (current_version,),
            )
            conn.execute(
                """
                INSERT INTO thaw_rule_versions (
                    version, rule_id, max_thaw_hours, min_freezer_c, max_freezer_c,
                    max_excursion_minutes, ood_energy_threshold, ips_propensity_floor,
                    temperature_tau, config_hash, status, published_by, notes, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                """,
                (
                    next_version,
                    str(spec["rule_id"]),
                    float(spec["max_thaw_hours"]),
                    float(spec["min_freezer_c"]),
                    float(spec["max_freezer_c"]),
                    float(spec["max_excursion_minutes"]),
                    float(spec["ood_energy_threshold"]),
                    float(spec["ips_propensity_floor"]),
                    float(spec["temperature_tau"]),
                    digest,
                    str(spec.get("published_by", "operator")),
                    str(spec.get("notes", "")),
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE thaw_rule_active
                SET active_version = ?, config_hash = ?, cache_epoch = ?, updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (next_version, digest, next_epoch, now),
            )
            conn.execute("COMMIT")
            result = self.get_active_rule()
            result["previous_version"] = current_version
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            if should_close:
                conn.close()

    def rollback_to_version(
        self, target_version: int, expected_version: int, operator: str, reason: str
    ) -> dict[str, Any]:
        """Create a new monotonic revision cloning a prior version under optimistic locking."""
        conn, should_close = self._connect()
        try:
            target = conn.execute(
                "SELECT * FROM thaw_rule_versions WHERE version = ?",
                (target_version,),
            ).fetchone()
            if target is None:
                raise RuleVersionNotFoundError(f"Rule version {target_version} does not exist")
            clone_spec = dict(target)
            clone_spec["published_by"] = operator
            clone_spec["notes"] = f"Rollback to v{target_version}: {reason}".strip()
        finally:
            if should_close:
                conn.close()
        return self.publish_rule_version(clone_spec, expected_version=expected_version)

    def record_invalidation_events(
        self, rule_version: int, config_hash: str, cache_epoch: int, cleared_by_module: dict[str, int]
    ) -> None:
        """Persist cache invalidation audit events for each downstream consumer."""
        conn, should_close = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now_iso()
            for mod_name, cleared in sorted(cleared_by_module.items()):
                conn.execute(
                    """
                    INSERT INTO cache_invalidation_events (
                        rule_version, config_hash, cache_epoch, target_module, cleared_entries, recorded_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (rule_version, config_hash, cache_epoch, mod_name, int(cleared), now),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            if should_close:
                conn.close()

    def list_invalidation_events(self) -> list[dict[str, Any]]:
        """Return chronological list of recorded cache invalidation events."""
        conn, should_close = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM cache_invalidation_events ORDER BY event_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            if should_close:
                conn.close()

    def append_trace_record(self, record: dict[str, Any]) -> dict[str, Any]:
        """Append a chained trace record into SQLite WAL with deterministic SHA-256 link."""
        conn, should_close = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute(
                "SELECT entry_hash FROM prepreg_trace_records ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["entry_hash"]) if last is not None else "0" * 64
            created_at = str(record.get("created_at_utc") or utc_now_iso())
            payload_json = json.dumps(record.get("metadata", {}), sort_keys=True, ensure_ascii=False)
            chain_body = "|".join(
                [
                    prev_hash,
                    str(record["trace_id"]),
                    str(record["request_id"]),
                    str(record["lot_code"]),
                    str(record["station_code"]),
                    str(record["decision"]),
                    str(record["reason_code"]),
                    str(record["config_hash"]),
                    str(int(record["allocated_rolls"])),
                    payload_json,
                    created_at,
                ]
            )
            entry_hash = hashlib.sha256(chain_body.encode("utf-8")).hexdigest()
            conn.execute(
                """
                INSERT INTO prepreg_trace_records (
                    trace_id, request_id, lot_code, station_code, decision,
                    reason_code, config_hash, allocated_rolls, payload_json,
                    prev_hash, entry_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["trace_id"]),
                    str(record["request_id"]),
                    str(record["lot_code"]),
                    str(record["station_code"]),
                    str(record["decision"]),
                    str(record["reason_code"]),
                    str(record["config_hash"]),
                    int(record["allocated_rolls"]),
                    payload_json,
                    prev_hash,
                    entry_hash,
                    created_at,
                ),
            )
            seq_row = conn.execute(
                "SELECT * FROM prepreg_trace_records WHERE trace_id = ?",
                (str(record["trace_id"]),),
            ).fetchone()
            conn.execute("COMMIT")
            return dict(seq_row)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            if should_close:
                conn.close()

    def list_trace_records(self) -> list[dict[str, Any]]:
        """Read all trace records in insertion sequence order."""
        conn, should_close = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM prepreg_trace_records ORDER BY seq_no ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            if should_close:
                conn.close()
