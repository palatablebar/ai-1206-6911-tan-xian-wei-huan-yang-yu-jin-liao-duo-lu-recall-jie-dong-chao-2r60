"""Cross-station issue-order dispatch with hard same-grade-first and sole-roll protection.

Allocation rules (see docs/SPEC-ISSUE-ORDER.md):

1. Only gate-admitted lots participate; cure-process incompatible lots are hard-blocked and
   can never be issued, regardless of retrieval ranking.
2. Eligible edges are split into SAME_GRADE (fiber grade equals the requested grade) and
   SUBSTITUTE (different grade inside modulus/resin/cure tolerance). Same-grade edges are
   always consumed before any substitute edge, so a mixed ranking can never crowd out a
   usable same-grade roll.
3. Within a tier, edges are ordered by an opportunity-cost key:
      - a station consumes its own sole eligible ("lifeline") lot first;
      - non-claimant stations treat another station's lifeline lot as a last resort,
        so arbitration never silently takes away the only roll a station can use while
        alternative lots remain;
      - stations with fewer remaining options go first.
   Only structural attributes enter the key (option counts, lifeline flags, codes).
   Retrieval scores are carried for diagnostics but never influence ordering, making
   the plan immune to ranking fluctuations.
4. Every issued substitute line is labelled with the actual grade and the signed modulus
   difference against the requested grade.
5. A station whose candidates are all blocked still reports its full requested shortage.
6. A lifeline lot's surplus (stock beyond the claimant's demand) may be diverted to
   other stations, and every diversion is recorded in the contention audit.
"""

from __future__ import annotations

from typing import Any

from .contracts import (
    ALLOC_TIER_SAME_GRADE,
    ALLOC_TIER_SUBSTITUTE,
    BLOCKED_CURE_PROCESS_INCOMPATIBLE,
    BLOCKED_MODULUS_OUT_OF_TOLERANCE,
    BLOCKED_RESIN_OUT_OF_TOLERANCE,
    BLOCKED_STATION_INCOMPATIBLE,
    BLOCKED_ZERO_GATE_STOCK,
    GRADE_MODULUS_GPA,
    STATION_STATUS_EMPTY,
    STATION_STATUS_FULL,
    STATION_STATUS_PARTIAL,
    EligibleRollCandidate,
    IssueAllocationLine,
    IssueDispatchPolicy,
    IssueOrderContention,
    IssueOrderReport,
    ShortageRecord,
    StationIssueRequest,
    StationIssueResult,
)


class IssueOrderDispatchService:
    """Builds a conserved issue order from gate-admitted lots and per-station demands."""

    def __init__(self, policy: IssueDispatchPolicy | None = None) -> None:
        self.policy = policy or IssueDispatchPolicy()

    # ------------------------------------------------------------------ public API

    def generate_issue_order(
        self,
        order_id: str,
        requests: list[StationIssueRequest],
        lots: list[Any],
        gate_decisions: dict[str, Any],
        recall_ranks: dict[str, int] | None = None,
        recall_scores: dict[str, float] | None = None,
        evaluated_at_utc: str = "2026-12-06T00:00:00Z",
        config_hash: str = "",
        rule_version: int = 0,
    ) -> IssueOrderReport:
        """Generate per-station allocations, substitute labels, contention audit, and shortages."""
        if not requests:
            raise ValueError("at least one station issue request is required")

        recall_ranks = recall_ranks or {}
        recall_scores = recall_scores or {}
        lot_by_code = {lot.lot_code: lot for lot in lots}

        # ---- Stage 1: hard eligibility per (station, lot) edge ---------------------
        edges: list[EligibleRollCandidate] = []
        blocked_by_station: dict[str, list[dict[str, object]]] = {
            req.station_code: [] for req in requests
        }
        eligible_lots_by_station: dict[str, set[str]] = {
            req.station_code: set() for req in requests
        }
        eligible_stations_by_lot: dict[str, set[str]] = {}

        for req in requests:
            for lot in lots:
                decision = gate_decisions.get(lot.lot_code)
                block_reason = self._hard_block_reason(req, lot, decision)
                if block_reason is not None:
                    blocked_by_station[req.station_code].append(
                        self._blocked_row(req, lot, decision, block_reason)
                    )
                    continue

                edge = self._build_edge(req, lot, decision, recall_ranks, recall_scores)
                edges.append(edge)
                eligible_lots_by_station[req.station_code].add(lot.lot_code)
                eligible_stations_by_lot.setdefault(lot.lot_code, set()).add(req.station_code)

        # ---- Stage 2: mark sole-lifeline lots using global eligibility structure ---
        # A lot is a "sole lifeline" for every station whose eligible set contains only
        # that lot. Such a lot is consumed early by its own claimant but is the last
        # resort for any other station, so arbitration cannot silently strip the only
        # roll a station can use while alternative lots remain elsewhere.
        sole_claimants_by_lot: dict[str, tuple[str, ...]] = {}
        for lot_code, stations in eligible_stations_by_lot.items():
            claimants = tuple(
                sorted(
                    station
                    for station in stations
                    if len(eligible_lots_by_station[station]) == 1
                )
            )
            if claimants:
                sole_claimants_by_lot[lot_code] = claimants

        annotated_edges: list[EligibleRollCandidate] = []
        for edge in edges:
            claimants = sole_claimants_by_lot.get(edge.lot_code, ())
            is_sole = edge.station_code in claimants
            annotated_edges.append(
                EligibleRollCandidate(
                    station_code=edge.station_code,
                    lot_code=edge.lot_code,
                    fiber_grade=edge.fiber_grade,
                    lot_modulus_gpa=edge.lot_modulus_gpa,
                    resin_content_pct=edge.resin_content_pct,
                    cure_temp_c=edge.cure_temp_c,
                    layup_process=edge.layup_process,
                    available_rolls=edge.available_rolls,
                    eligible_roll_kind=edge.eligible_roll_kind,
                    modulus_delta_gpa=edge.modulus_delta_gpa,
                    resin_delta_pct=edge.resin_delta_pct,
                    cure_temp_delta_c=edge.cure_temp_delta_c,
                    gate_status_code=edge.gate_status_code,
                    gate_remaining_thaw_hours=edge.gate_remaining_thaw_hours,
                    recall_rank=edge.recall_rank,
                    recall_rrf_score=edge.recall_rrf_score,
                    is_sole_station_roll=is_sole,
                )
            )

        # ---- Stage 3: opportunity-cost ordering + greedy consumption ---------------
        option_count = {s: len(codes) for s, codes in eligible_lots_by_station.items()}
        remaining_demand = {req.station_code: req.required_rolls for req in requests}
        original_stock = {
            lot.lot_code: max(0, int(lot.available_rolls))
            for lot in lots
            if gate_decisions.get(lot.lot_code) is not None
            and bool(gate_decisions[lot.lot_code].allowed)
        }
        remaining_stock = dict(original_stock)
        requests_by_station = {req.station_code: req for req in requests}

        ordered = sorted(
            annotated_edges,
            key=lambda e: self._allocation_key(e, option_count, sole_claimants_by_lot),
        )
        allocations: list[IssueAllocationLine] = []
        for edge in ordered:
            if remaining_demand[edge.station_code] <= 0:
                continue
            stock_left = remaining_stock.get(edge.lot_code, 0)
            if stock_left <= 0:
                continue
            grant = min(remaining_demand[edge.station_code], stock_left)
            if grant <= 0:
                continue
            remaining_stock[edge.lot_code] = stock_left - grant
            remaining_demand[edge.station_code] -= grant
            claimants = sole_claimants_by_lot.get(edge.lot_code, ())
            diverted = bool(claimants) and edge.station_code not in claimants
            req = requests_by_station[edge.station_code]
            allocations.append(
                IssueAllocationLine(
                    station_code=edge.station_code,
                    lot_code=edge.lot_code,
                    allocated_rolls=grant,
                    eligible_roll_kind=edge.eligible_roll_kind,
                    fiber_grade=edge.fiber_grade,
                    requested_grade=req.fiber_grade,
                    modulus_delta_gpa=edge.modulus_delta_gpa,
                    resin_delta_pct=edge.resin_delta_pct,
                    cure_temp_delta_c=edge.cure_temp_delta_c,
                    diverted_from_sole_station=diverted,
                    sole_station_code=(",".join(claimants) if diverted else None),
                )
            )

        # ---- Stage 4: per-station results with full shortage reporting -------------
        alloc_by_station: dict[str, list[IssueAllocationLine]] = {}
        for line in allocations:
            alloc_by_station.setdefault(line.station_code, []).append(line)
        edges_by_station: dict[str, list[EligibleRollCandidate]] = {}
        for edge in annotated_edges:
            edges_by_station.setdefault(edge.station_code, []).append(edge)

        station_results: list[StationIssueResult] = []
        for req in requests:
            station_lines = sorted(
                alloc_by_station.get(req.station_code, []),
                key=lambda a: (a.eligible_roll_kind, a.lot_code),
            )
            station_edges = sorted(
                edges_by_station.get(req.station_code, []),
                key=lambda e: self._diagnostic_key(e),
            )
            allocated = sum(a.allocated_rolls for a in station_lines)
            same_rolls = sum(
                a.allocated_rolls for a in station_lines if a.eligible_roll_kind == ALLOC_TIER_SAME_GRADE
            )
            sub_rolls = sum(
                a.allocated_rolls for a in station_lines if a.eligible_roll_kind == ALLOC_TIER_SUBSTITUTE
            )
            shortage_qty = max(0, req.required_rolls - allocated)

            if allocated == 0:
                status = STATION_STATUS_EMPTY
            elif shortage_qty > 0:
                status = STATION_STATUS_PARTIAL
            else:
                status = STATION_STATUS_FULL

            shortage: ShortageRecord | None = None
            if shortage_qty > 0:
                reason, detail = self._shortage_reason(
                    req, station_edges, blocked_by_station[req.station_code]
                )
                shortage = ShortageRecord(
                    station_code=req.station_code,
                    requested_grade=req.fiber_grade,
                    required_rolls=req.required_rolls,
                    allocated_rolls=allocated,
                    shortage_rolls=shortage_qty,
                    reason_code=reason,
                    detail=detail,
                )

            station_results.append(
                StationIssueResult(
                    request_id=req.request_id,
                    station_code=req.station_code,
                    requested_grade=req.fiber_grade,
                    required_rolls=req.required_rolls,
                    allocated_rolls=allocated,
                    same_grade_rolls=same_rolls,
                    substitute_rolls=sub_rolls,
                    shortage_rolls=shortage_qty,
                    status_code=status,
                    eligible_candidates=tuple(station_edges),
                    blocked_candidates=tuple(blocked_by_station[req.station_code]),
                    allocations=tuple(station_lines),
                    shortage=shortage,
                )
            )

        # ---- Stage 5: contention audit + conservation ------------------------------
        contentions = self._build_contentions(
            lots,
            eligible_stations_by_lot,
            sole_claimants_by_lot,
            alloc_by_station,
        )

        total_required = sum(r.required_rolls for r in requests)
        total_allocated = sum(a.allocated_rolls for a in allocations)
        total_same = sum(
            a.allocated_rolls for a in allocations if a.eligible_roll_kind == ALLOC_TIER_SAME_GRADE
        )
        total_sub = sum(
            a.allocated_rolls for a in allocations if a.eligible_roll_kind == ALLOC_TIER_SUBSTITUTE
        )
        total_short = sum(r.shortage_rolls for r in station_results)

        # No lot may be issued beyond its admitted stock, and every requested roll is
        # either issued or explicitly reported as shortage.
        issued_by_lot: dict[str, int] = {}
        for line in allocations:
            issued_by_lot[line.lot_code] = issued_by_lot.get(line.lot_code, 0) + line.allocated_rolls
        stock_conserved = all(
            qty <= original_stock.get(code, 0) for code, qty in issued_by_lot.items()
        ) and total_allocated + total_short == total_required
        if not stock_conserved:
            raise RuntimeError("Issue order conservation invariant violated")

        if total_short == 0:
            order_status = "ISSUE_ORDER_FULLY_FILLED"
        elif total_allocated == 0:
            order_status = "ISSUE_ORDER_ALL_BLOCKED"
        else:
            order_status = "ISSUE_ORDER_PARTIAL_SHORTAGE"

        return IssueOrderReport(
            order_id=order_id,
            evaluated_at_utc=evaluated_at_utc,
            policy=self.policy,
            station_results=tuple(station_results),
            contentions=tuple(contentions),
            total_required_rolls=total_required,
            total_allocated_rolls=total_allocated,
            total_same_grade_rolls=total_same,
            total_substitute_rolls=total_sub,
            total_shortage_rolls=total_short,
            conservation_verified=True,
            status_code=order_status,
            config_hash=config_hash,
            rule_version=rule_version,
        )

    # ------------------------------------------------------------------ eligibility

    def _hard_block_reason(
        self, req: StationIssueRequest, lot: Any, decision: Any
    ) -> str | None:
        """Return a blocking reason code, or None when the lot is an eligible candidate."""
        if decision is None or not bool(decision.allowed):
            return str(decision.status_code) if decision is not None else "BLOCKED_NO_GATE_DECISION"
        if int(getattr(lot, "available_rolls", 0)) <= 0:
            return BLOCKED_ZERO_GATE_STOCK
        if req.station_code not in set(lot.compatible_stations):
            return BLOCKED_STATION_INCOMPATIBLE
        if self.policy.require_process_tag_match and req.layup_process not in {
            str(tag).lower() for tag in lot.process_tags
        }:
            return BLOCKED_CURE_PROCESS_INCOMPATIBLE
        if abs(float(lot.cure_temp_c) - req.cure_temp_c) > self.policy.cure_temp_tolerance_c:
            return BLOCKED_CURE_PROCESS_INCOMPATIBLE
        if abs(float(lot.resin_content_pct) - req.resin_content_pct) > self.policy.resin_tolerance_pct:
            return BLOCKED_RESIN_OUT_OF_TOLERANCE

        lot_modulus = GRADE_MODULUS_GPA.get(str(lot.fiber_grade).upper(), float(req.modulus_gpa))
        same_grade = str(lot.fiber_grade).upper() == req.fiber_grade.upper()
        if not same_grade and abs(lot_modulus - req.modulus_gpa) > self.policy.modulus_tolerance_gpa:
            return BLOCKED_MODULUS_OUT_OF_TOLERANCE
        return None

    def _build_edge(
        self,
        req: StationIssueRequest,
        lot: Any,
        decision: Any,
        recall_ranks: dict[str, int],
        recall_scores: dict[str, float],
    ) -> EligibleRollCandidate:
        lot_modulus = GRADE_MODULUS_GPA.get(
            str(lot.fiber_grade).upper(), float(req.modulus_gpa)
        )
        same_grade = str(lot.fiber_grade).upper() == req.fiber_grade.upper()
        return EligibleRollCandidate(
            station_code=req.station_code,
            lot_code=lot.lot_code,
            fiber_grade=str(lot.fiber_grade).upper(),
            lot_modulus_gpa=lot_modulus,
            resin_content_pct=float(lot.resin_content_pct),
            cure_temp_c=float(lot.cure_temp_c),
            layup_process=req.layup_process,
            available_rolls=int(lot.available_rolls),
            eligible_roll_kind=ALLOC_TIER_SAME_GRADE if same_grade else ALLOC_TIER_SUBSTITUTE,
            modulus_delta_gpa=lot_modulus - float(req.modulus_gpa),
            resin_delta_pct=float(lot.resin_content_pct) - req.resin_content_pct,
            cure_temp_delta_c=float(lot.cure_temp_c) - req.cure_temp_c,
            gate_status_code=str(decision.status_code),
            gate_remaining_thaw_hours=float(decision.remaining_thaw_hours),
            recall_rank=int(recall_ranks.get(lot.lot_code, 10**6)),
            recall_rrf_score=float(recall_scores.get(lot.lot_code, 0.0)),
            is_sole_station_roll=False,
        )

    # ------------------------------------------------------------------ ordering

    def _allocation_key(
        self,
        edge: EligibleRollCandidate,
        option_count: dict[str, int],
        sole_claimants_by_lot: dict[str, tuple[str, ...]],
    ) -> tuple[Any, ...]:
        """Deterministic opportunity-cost key.

        1. Hard tier: every SAME_GRADE edge precedes every SUBSTITUTE edge, so mixed
           rankings can never crowd out a usable same-grade roll.
        2. Lifeline first for the claimant: if this lot is a station's sole eligible
           lot, that station consumes its own lifeline before touching shared lots.
        3. Lifeline last for outsiders: a lot claimed as another station's sole option
           is deferred when used by a non-claimant station.
        4. Stations with fewer options go first inside each bucket; ties then fall to
           modulus deviation and deterministic codes. Retrieval scores never appear.
        """
        tier_rank = 0 if edge.eligible_roll_kind == ALLOC_TIER_SAME_GRADE else 1
        claimants = sole_claimants_by_lot.get(edge.lot_code, ())
        claimant_flag = 0 if edge.station_code in claimants else 1
        outsider_flag = 1 if claimants and edge.station_code not in claimants else 0
        return (
            tier_rank,
            claimant_flag,
            outsider_flag,
            option_count.get(edge.station_code, 0),
            abs(edge.modulus_delta_gpa),
            edge.station_code,
            edge.lot_code,
        )

    def _diagnostic_key(self, edge: EligibleRollCandidate) -> tuple[Any, ...]:
        tier_rank = 0 if edge.eligible_roll_kind == ALLOC_TIER_SAME_GRADE else 1
        return (tier_rank, edge.recall_rank, edge.lot_code)

    # ------------------------------------------------------------------ reporting

    def _blocked_row(
        self,
        req: StationIssueRequest,
        lot: Any,
        decision: Any,
        reason_code: str,
    ) -> dict[str, object]:
        gate_blocked = decision is not None and not bool(decision.allowed)
        return {
            "station_code": req.station_code,
            "lot_code": lot.lot_code,
            "fiber_grade": str(lot.fiber_grade).upper(),
            "reason_code": reason_code,
            "blocked_layer": "THAW_GATE" if gate_blocked else "DISPATCH_ELIGIBILITY",
            "gate_status_code": str(decision.status_code) if decision is not None else None,
            "available_rolls": int(getattr(lot, "available_rolls", 0)),
            "cure_temp_c": float(lot.cure_temp_c),
            "resin_content_pct": float(lot.resin_content_pct),
            "compatible_stations": list(lot.compatible_stations),
            "process_tags": list(lot.process_tags),
        }

    def _shortage_reason(
        self,
        req: StationIssueRequest,
        station_edges: list[EligibleRollCandidate],
        blocked: list[dict[str, object]],
    ) -> tuple[str, str]:
        if not station_edges:
            # Only lots whose compatible_stations include this station could ever serve it.
            relevant = [
                b
                for b in blocked
                if req.station_code in set(b.get("compatible_stations", ()))  # type: ignore[arg-type]
            ]
            if relevant and all(b["blocked_layer"] == "THAW_GATE" for b in relevant):
                codes = ",".join(str(b["lot_code"]) for b in relevant)
                return (
                    "SHORTAGE_ALL_CANDIDATES_GATE_BLOCKED",
                    f"station {req.station_code}: every usable candidate ({codes}) "
                    "was refused by the thaw/cold-chain gate",
                )
            gate_hits = [b for b in relevant if b["blocked_layer"] == "THAW_GATE"]
            if gate_hits:
                return (
                    "SHORTAGE_NO_ELIGIBLE_ROLL",
                    f"station {req.station_code}: gate-blocked and tolerance/process-incompatible "
                    "lots leave no admissible candidate",
                )
            return (
                "SHORTAGE_NO_ELIGIBLE_ROLL",
                f"station {req.station_code}: no lot matches station compatibility, grade/process/tolerance",
            )
        same_grade_edges = [
            e for e in station_edges if e.eligible_roll_kind == ALLOC_TIER_SAME_GRADE
        ]
        if not same_grade_edges:
            return (
                "SHORTAGE_SAME_GRADE_EXHAUSTED",
                f"station {req.station_code}: same-grade {req.fiber_grade} supply exhausted; "
                "tolerance substitutes insufficient",
            )
        return (
            "SHORTAGE_ELIGIBLE_SUPPLY_EXHAUSTED",
            f"station {req.station_code}: all eligible same-grade and substitute rolls consumed",
        )

    def _build_contentions(
        self,
        lots: list[Any],
        eligible_stations_by_lot: dict[str, set[str]],
        sole_claimants_by_lot: dict[str, tuple[str, ...]],
        alloc_by_station: dict[str, list[IssueAllocationLine]],
    ) -> list[IssueOrderContention]:
        lot_by_code = {lot.lot_code: lot for lot in lots}
        issued_by_lot: dict[str, list[tuple[str, int]]] = {}
        for station, lines in alloc_by_station.items():
            for line in lines:
                issued_by_lot.setdefault(line.lot_code, []).append(
                    (station, line.allocated_rolls)
                )

        contentions: list[IssueOrderContention] = []
        for lot_code in sorted(eligible_stations_by_lot):
            stations = eligible_stations_by_lot[lot_code]
            issued = issued_by_lot.get(lot_code, [])
            claimants = sole_claimants_by_lot.get(lot_code, ())
            diverted = tuple(
                sorted(
                    station
                    for station, _ in issued
                    if claimants and station not in claimants
                )
            )
            if len(stations) <= 1 and not diverted:
                continue
            lot = lot_by_code[lot_code]
            if claimants and diverted:
                note = (
                    f"sole eligible lifeline of {','.join(claimants)}; surplus rolls only "
                    f"diverted to {','.join(diverted)} after their own alternatives were consumed"
                )
            elif claimants:
                note = f"reserved as sole eligible lifeline of {','.join(claimants)}"
            else:
                note = f"shared across {len(stations)} stations; allocated by opportunity-cost order"
            contentions.append(
                IssueOrderContention(
                    lot_code=lot_code,
                    fiber_grade=str(lot.fiber_grade).upper(),
                    total_stock_rolls=int(lot.available_rolls),
                    total_issued_rolls=sum(qty for _, qty in issued),
                    competing_stations=tuple(sorted(stations)),
                    sole_station_code=(",".join(claimants) if claimants else None),
                    diverted_to_stations=diverted,
                    note=note,
                )
            )
        return contentions
