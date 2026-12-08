"""Data contracts for prepreg issue-order generation and cross-station roll arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field

# Gate / hard-compatibility blocking reason codes.
BLOCKED_STATION_INCOMPATIBLE = "BLOCKED_STATION_INCOMPATIBLE"
BLOCKED_CURE_PROCESS_INCOMPATIBLE = "BLOCKED_CURE_PROCESS_INCOMPATIBLE"
BLOCKED_RESIN_OUT_OF_TOLERANCE = "BLOCKED_RESIN_OUT_OF_TOLERANCE"
BLOCKED_MODULUS_OUT_OF_TOLERANCE = "BLOCKED_MODULUS_OUT_OF_TOLERANCE"
BLOCKED_ZERO_GATE_STOCK = "BLOCKED_ZERO_GATE_STOCK"

# Allocation tier / status codes.
ALLOC_TIER_SAME_GRADE = "SAME_GRADE"
ALLOC_TIER_SUBSTITUTE = "SUBSTITUTE"
STATION_STATUS_FULL = "FULLY_ISSUED"
STATION_STATUS_PARTIAL = "PARTIAL_SHORTAGE"
STATION_STATUS_EMPTY = "NO_ELIGIBLE_ROLL"

# Standard fiber-grade modulus table (GPa), shared with SPEC.md section 1.
GRADE_MODULUS_GPA: dict[str, float] = {
    "T300": 230.0,
    "T700": 235.0,
    "T800": 294.0,
    "T1000": 294.0,
    "M40J": 377.0,
}


@dataclass(frozen=True)
class IssueDispatchPolicy:
    """Tolerance policy deciding which admitted lots count as same-grade vs substitute rolls."""

    modulus_tolerance_gpa: float = 60.0
    resin_tolerance_pct: float = 4.0
    cure_temp_tolerance_c: float = 15.0
    require_process_tag_match: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "modulus_tolerance_gpa": self.modulus_tolerance_gpa,
            "resin_tolerance_pct": self.resin_tolerance_pct,
            "cure_temp_tolerance_c": self.cure_temp_tolerance_c,
            "require_process_tag_match": self.require_process_tag_match,
        }


@dataclass(frozen=True)
class StationIssueRequest:
    """One layup station's demand line on an issue order (post retrieval-entry normalization)."""

    request_id: str
    station_code: str
    fiber_grade: str
    modulus_gpa: float
    resin_content_pct: float
    cure_temp_c: float
    layup_process: str
    required_rolls: int

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "StationIssueRequest":
        grade = str(raw["fiber_grade"]).upper()
        return cls(
            request_id=str(raw.get("request_id", "REQ-ISSUE")),
            station_code=str(raw["station_code"]),
            fiber_grade=grade,
            modulus_gpa=float(raw.get("modulus_gpa", GRADE_MODULUS_GPA.get(grade, 0.0))),
            resin_content_pct=float(raw["resin_content_pct"]),
            cure_temp_c=float(raw["cure_temp_c"]),
            layup_process=str(raw.get("layup_process", "autoclave")),
            required_rolls=int(raw["required_rolls"]),
        )


@dataclass(frozen=True)
class EligibleRollCandidate:
    """A gate-admitted lot that a single station may legally consume, with tier and diagnostics."""

    station_code: str
    lot_code: str
    fiber_grade: str
    lot_modulus_gpa: float
    resin_content_pct: float
    cure_temp_c: float
    layup_process: str
    available_rolls: int
    eligible_roll_kind: str
    modulus_delta_gpa: float
    resin_delta_pct: float
    cure_temp_delta_c: float
    gate_status_code: str
    gate_remaining_thaw_hours: float
    recall_rank: int
    recall_rrf_score: float
    is_sole_station_roll: bool
    """True when this lot is the station's sole eligible (lifeline) lot on this edge."""

    def to_dict(self) -> dict[str, object]:
        return {
            "station_code": self.station_code,
            "lot_code": self.lot_code,
            "fiber_grade": self.fiber_grade,
            "lot_modulus_gpa": self.lot_modulus_gpa,
            "resin_content_pct": self.resin_content_pct,
            "cure_temp_c": self.cure_temp_c,
            "layup_process": self.layup_process,
            "available_rolls": self.available_rolls,
            "eligible_roll_kind": self.eligible_roll_kind,
            "modulus_delta_gpa": round(self.modulus_delta_gpa, 4),
            "resin_delta_pct": round(self.resin_delta_pct, 4),
            "cure_temp_delta_c": round(self.cure_temp_delta_c, 4),
            "gate_status_code": self.gate_status_code,
            "gate_remaining_thaw_hours": round(self.gate_remaining_thaw_hours, 4),
            "recall_rank": self.recall_rank,
            "recall_rrf_score": round(self.recall_rrf_score, 6),
            "is_sole_station_roll": self.is_sole_station_roll,
        }


@dataclass(frozen=True)
class IssueAllocationLine:
    """Issued roll line: same-grade fills first, tolerance substitutes carry grade/modulus labels."""

    station_code: str
    lot_code: str
    allocated_rolls: int
    eligible_roll_kind: str
    fiber_grade: str
    requested_grade: str
    modulus_delta_gpa: float
    resin_delta_pct: float
    cure_temp_delta_c: float
    diverted_from_sole_station: bool
    sole_station_code: str | None
    """Comma-joined claimant stations whose sole eligible lot this is, when diverted."""

    def to_dict(self) -> dict[str, object]:
        return {
            "station_code": self.station_code,
            "lot_code": self.lot_code,
            "allocated_rolls": self.allocated_rolls,
            "eligible_roll_kind": self.eligible_roll_kind,
            "fiber_grade": self.fiber_grade,
            "requested_grade": self.requested_grade,
            "modulus_delta_gpa": round(self.modulus_delta_gpa, 4),
            "resin_delta_pct": round(self.resin_delta_pct, 4),
            "cure_temp_delta_c": round(self.cure_temp_delta_c, 4),
            "diverted_from_sole_station": self.diverted_from_sole_station,
            "sole_station_code": self.sole_station_code,
        }


@dataclass(frozen=True)
class ShortageRecord:
    """Unfilled remainder for a station, reported in full even when every candidate was blocked."""

    station_code: str
    requested_grade: str
    required_rolls: int
    allocated_rolls: int
    shortage_rolls: int
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "station_code": self.station_code,
            "requested_grade": self.requested_grade,
            "required_rolls": self.required_rolls,
            "allocated_rolls": self.allocated_rolls,
            "shortage_rolls": self.shortage_rolls,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class IssueOrderContention:
    """Audit row explaining cross-station contention and sole-roll diversion decisions."""

    lot_code: str
    fiber_grade: str
    total_stock_rolls: int
    total_issued_rolls: int
    competing_stations: tuple[str, ...]
    sole_station_code: str | None
    diverted_to_stations: tuple[str, ...]
    note: str

    def to_dict(self) -> dict[str, object]:
        return {
            "lot_code": self.lot_code,
            "fiber_grade": self.fiber_grade,
            "total_stock_rolls": self.total_stock_rolls,
            "total_issued_rolls": self.total_issued_rolls,
            "competing_stations": list(self.competing_stations),
            "sole_station_code": self.sole_station_code,
            "diverted_to_stations": list(self.diverted_to_stations),
            "note": self.note,
        }


@dataclass(frozen=True)
class StationIssueResult:
    """Per-station issue plan: candidates seen (eligible + blocked), allocations, and shortage."""

    request_id: str
    station_code: str
    requested_grade: str
    required_rolls: int
    allocated_rolls: int
    same_grade_rolls: int
    substitute_rolls: int
    shortage_rolls: int
    status_code: str
    eligible_candidates: tuple[EligibleRollCandidate, ...]
    blocked_candidates: tuple[dict[str, object], ...]
    allocations: tuple[IssueAllocationLine, ...]
    shortage: ShortageRecord | None

    def to_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "station_code": self.station_code,
            "requested_grade": self.requested_grade,
            "required_rolls": self.required_rolls,
            "allocated_rolls": self.allocated_rolls,
            "same_grade_rolls": self.same_grade_rolls,
            "substitute_rolls": self.substitute_rolls,
            "shortage_rolls": self.shortage_rolls,
            "status_code": self.status_code,
            "eligible_candidates": [c.to_dict() for c in self.eligible_candidates],
            "blocked_candidates": [dict(b) for b in self.blocked_candidates],
            "allocations": [a.to_dict() for a in self.allocations],
            "shortage": self.shortage.to_dict() if self.shortage is not None else None,
        }


@dataclass(frozen=True)
class IssueOrderReport:
    """Whole issue order: per-station plans, contention audit, conservation, and global shortage."""

    order_id: str
    evaluated_at_utc: str
    policy: IssueDispatchPolicy
    station_results: tuple[StationIssueResult, ...]
    contentions: tuple[IssueOrderContention, ...]
    total_required_rolls: int
    total_allocated_rolls: int
    total_same_grade_rolls: int
    total_substitute_rolls: int
    total_shortage_rolls: int
    conservation_verified: bool
    status_code: str
    config_hash: str = ""
    rule_version: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "policy": self.policy.to_dict(),
            "config_hash": self.config_hash,
            "rule_version": self.rule_version,
            "total_required_rolls": self.total_required_rolls,
            "total_allocated_rolls": self.total_allocated_rolls,
            "total_same_grade_rolls": self.total_same_grade_rolls,
            "total_substitute_rolls": self.total_substitute_rolls,
            "total_shortage_rolls": self.total_shortage_rolls,
            "conservation_verified": self.conservation_verified,
            "status_code": self.status_code,
            "station_results": [s.to_dict() for s in self.station_results],
            "contentions": [c.to_dict() for c in self.contentions],
        }
