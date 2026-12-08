"""End-to-end orchestration pipeline binding all 8 prepreg recall and gating subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .autoclave_lot_recall import (
    AutoclaveLotRecallService,
    PrepregLotSpec,
    RecallQueryProfile,
)
from .issue_order_dispatch import (
    IssueDispatchPolicy,
    IssueOrderDispatchService,
    StationIssueRequest,
)
from .prepreg_recall_eval import BenchmarkEvalReport, EvalQueryCase, PrepregRecallEvalService
from .prepreg_req_parser import (
    PrepregRequestParserService,
    PrepregSpecRequest,
)
from .prepreg_trace_ledger import (
    DECISION_BLOCKED_COLD_CHAIN,
    DECISION_BLOCKED_THAW,
    DECISION_REJECTED_OOD,
    DECISION_REJECTED_SPEC,
    DECISION_RELEASED,
    PrepregTraceLedgerService,
    TraceEntryInput,
)
from .resin_ips_scorer import (
    CandidateScoreInput,
    ResinIpsScorerService,
    ScoringPolicyConfig,
)
from .roll_quota_balancer import RollQuotaBalancerService, StationLotDemand
from .thaw_expiry_gate import ThawExpiryGateService, ThawGatePolicy, ThawLotState
from .thaw_rule_registry import ThawRulePublishInput, ThawRuleRegistryService
from .wal_storage import PrepregWalStore

_MODULUS_LOOKUP: dict[str, float] = {
    "T300": 230.0,
    "T700": 235.0,
    "T800": 294.0,
    "T1000": 294.0,
    "M40J": 377.0,
}


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


class PrepregPipeline:
    """Coordinates craftsperson request parsing, recall, gating, scoring, allocation, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_lots_path: str | Path | None = None,
        export_path: str | Path | None = None,
    ) -> None:
        root = default_repo_root()
        resolved_db = db_path or os.environ.get("PREPREG_DB_PATH") or ":memory:"
        resolved_policy = Path(
            policy_path or os.environ.get("PREPREG_POLICY_PATH") or (root / "configs/prepreg_policy.json")
        )
        resolved_seed = Path(
            seed_lots_path or os.environ.get("PREPREG_SEED_PATH") or (root / "configs/prepreg_lots_seed.json")
        )
        self.export_path = Path(
            export_path
            or os.environ.get("PREPREG_LEDGER_EXPORT_PATH")
            or (root / "data/ledger_snapshot.json")
        )
        self.sample_dir = root / "sample_data"

        with resolved_policy.open("r", encoding="utf-8") as fh:
            baseline_policy = json.load(fh)
        with resolved_seed.open("r", encoding="utf-8") as fh:
            raw_lots = json.load(fh)

        self.seed_lots: list[PrepregLotSpec] = [PrepregLotSpec.from_dict(item) for item in raw_lots]
        self.store = PrepregWalStore(resolved_db)
        self.parser = PrepregRequestParserService()
        self.recall = AutoclaveLotRecallService(rrf_k=60)
        self.rule_registry = ThawRuleRegistryService(self.store, baseline_policy=baseline_policy)
        active = self.rule_registry.get_active_rule()

        self.thaw_gate = ThawExpiryGateService(
            ThawGatePolicy(
                version=int(active["version"]),
                config_hash=str(active["config_hash"]),
                max_thaw_hours=float(active["max_thaw_hours"]),
                min_freezer_c=float(active["min_freezer_c"]),
                max_freezer_c=float(active["max_freezer_c"]),
                max_excursion_minutes=float(active["max_excursion_minutes"]),
            )
        )
        self.ips_scorer = ResinIpsScorerService(
            ScoringPolicyConfig(
                version=int(active["version"]),
                config_hash=str(active["config_hash"]),
                ips_propensity_floor=float(active["ips_propensity_floor"]),
                temperature_tau=float(active["temperature_tau"]),
                ood_energy_threshold=float(active["ood_energy_threshold"]),
            )
        )
        self.quota_balancer = RollQuotaBalancerService()
        self.issue_dispatch = IssueOrderDispatchService()
        self.trace_ledger = PrepregTraceLedgerService(
            self.store, config_hash=str(active["config_hash"])
        )
        self.eval_suite = PrepregRecallEvalService()

        # Bind all three config_hash cache consumers into thaw_rule_registry.
        self.rule_registry.register_consumer("thaw_expiry_gate", self.thaw_gate)
        self.rule_registry.register_consumer("resin_ips_scorer", self.ips_scorer)
        self.rule_registry.register_consumer("prepreg_trace_ledger", self.trace_ledger)

    def close(self) -> None:
        self.store.close()

    def execute_request(
        self,
        request_payload: dict[str, Any],
        lots: list[PrepregLotSpec] | None = None,
        as_of_utc: str = "2026-12-06T00:00:00Z",
        station_demands: list[dict[str, Any]] | None = None,
        persist_ledger: bool = True,
    ) -> dict[str, Any]:
        """Run full multi-channel recall, thaw gating, IPS/OOD scoring, quota balance, and trace."""
        active_rule = self.rule_registry.get_active_rule()
        active_hash = str(active_rule["config_hash"])
        lot_pool = lots if lots is not None else self.seed_lots
        lot_by_code = {lot.lot_code: lot for lot in lot_pool}

        spec_req = PrepregSpecRequest(
            request_id=str(request_payload.get("request_id", "REQ-ANON")),
            raw_query=str(request_payload.get("raw_query", "")),
            fiber_modulus=request_payload.get("fiber_modulus"),
            resin_content=request_payload.get("resin_content"),
            cure_temp=request_payload.get("cure_temp"),
            layup_process=str(request_payload.get("layup_process", "")),
            station_code=str(request_payload.get("station_code", "001")),
            required_rolls=int(request_payload.get("required_rolls", 1)),
        )
        parsed = self.parser.parse(spec_req)
        if not parsed.is_valid:
            if persist_ledger:
                self.trace_ledger.record_entry(
                    TraceEntryInput(
                        request_id=parsed.request_id,
                        lot_code="NONE",
                        station_code=parsed.station_code,
                        decision=DECISION_REJECTED_SPEC,
                        reason_code=parsed.rejection_code,
                        config_hash=active_hash,
                        allocated_rolls=0,
                        metadata={"sentinel_fields": list(parsed.sentinel_fields)},
                    )
                )
            return {
                "status": "REJECTED_SPEC",
                "config_hash": active_hash,
                "rule_version": int(active_rule["version"]),
                "parsed_request": parsed.to_dict(),
                "released_pool": [],
                "quarantine_orders": [],
                "quota_summary": None,
            }

        query_profile = RecallQueryProfile(
            request_id=parsed.request_id,
            tokens=parsed.tokens,
            fiber_grade=parsed.fiber_grade or "T700",
            modulus_gpa=float(parsed.modulus_gpa or 235.0),
            resin_content_pct=float(parsed.resin_content_pct or 36.0),
            cure_temp_c=float(parsed.cure_temp_c or 150.0),
            layup_process=parsed.layup_process,
            station_code=parsed.station_code,
        )
        recall_out = self.recall.search(query_profile, lot_pool)

        gate_inputs = [
            ThawLotState(
                lot_code=lot.lot_code,
                thaw_start_utc=lot.thaw_start_utc,
                expiry_end_utc=lot.expiry_end_utc,
                freezer_temp_c=lot.freezer_temp_c,
                excursion_minutes=lot.excursion_minutes,
                available_rolls=lot.available_rolls,
                thaw_segments=lot.thaw_segments,
            )
            for lot in lot_pool
        ]
        gate_batch = self.thaw_gate.evaluate_batch(gate_inputs, evaluated_at_utc=as_of_utc)
        gate_by_code = {d.lot_code: d for d in (*gate_batch.allowed_lots, *gate_batch.blocked_lots)}

        score_inputs: list[CandidateScoreInput] = []
        for cand in recall_out.candidates:
            gate_dec = gate_by_code[cand.lot_code]
            if not gate_dec.allowed:
                continue
            lot = lot_by_code[cand.lot_code]
            score_inputs.append(
                CandidateScoreInput(
                    lot_code=lot.lot_code,
                    rrf_score=cand.rrf_score,
                    calibrated_blend=cand.calibrated_blend,
                    historical_exposure_pos=lot.historical_exposure_pos,
                    historical_click_rate=lot.historical_click_rate,
                    remaining_thaw_hours=gate_dec.remaining_thaw_hours,
                    modulus_gpa=_MODULUS_LOOKUP.get(lot.fiber_grade.upper(), 230.0),
                    resin_content_pct=lot.resin_content_pct,
                    cure_temp_c=lot.cure_temp_c,
                    areal_weight_gsm=lot.areal_weight_gsm,
                    valid_mask=True,
                )
            )
        scoring_out = self.ips_scorer.score_batch(parsed.request_id, score_inputs)

        # Build station-lot demands for quota conservation allocation.
        demand_items: list[StationLotDemand] = []
        if station_demands:
            admitted_scores = {c.lot_code: c.calibrated_prob for c in scoring_out.admitted}
            for raw_d in station_demands:
                l_code = str(raw_d["lot_code"])
                if l_code not in admitted_scores:
                    continue
                lot = lot_by_code[l_code]
                demand_items.append(
                    StationLotDemand(
                        station_code=str(raw_d["station_code"]),
                        lot_code=l_code,
                        priority_weight=str(raw_d.get("priority_weight", "1.0")),
                        calibrated_score=f"{admitted_scores[l_code]:.8f}",
                        min_rolls=int(raw_d.get("min_rolls", 0)),
                        max_rolls=int(raw_d.get("max_rolls", lot.available_rolls)),
                        available_lot_rolls=lot.available_rolls,
                    )
                )
        else:
            for item in scoring_out.admitted:
                lot = lot_by_code[item.lot_code]
                demand_items.append(
                    StationLotDemand(
                        station_code=parsed.station_code,
                        lot_code=item.lot_code,
                        priority_weight="1.0",
                        calibrated_score=f"{item.calibrated_prob:.8f}",
                        min_rolls=0,
                        max_rolls=lot.available_rolls,
                        available_lot_rolls=lot.available_rolls,
                    )
                )

        quota_report = self.quota_balancer.allocate(parsed.required_rolls, demand_items)
        alloc_by_lot: dict[str, int] = {}
        for line in quota_report.allocations:
            alloc_by_lot[line.lot_code] = alloc_by_lot.get(line.lot_code, 0) + line.allocated_rolls

        quarantine_orders: list[dict[str, Any]] = []
        for blocked in gate_batch.blocked_lots:
            decision_type = (
                DECISION_BLOCKED_COLD_CHAIN
                if "FREEZER" in blocked.status_code or "COLD_CHAIN" in blocked.status_code
                else DECISION_BLOCKED_THAW
            )
            quarantine_orders.append(
                {
                    "lot_code": blocked.lot_code,
                    "decision": decision_type,
                    "reason_code": blocked.status_code,
                    "excursion_minutes": blocked.excursion_minutes,
                    "freezer_temp_c": blocked.freezer_temp_c,
                }
            )
            if persist_ledger:
                self.trace_ledger.record_entry(
                    TraceEntryInput(
                        request_id=parsed.request_id,
                        lot_code=blocked.lot_code,
                        station_code=parsed.station_code,
                        decision=decision_type,
                        reason_code=blocked.status_code,
                        config_hash=active_hash,
                        allocated_rolls=0,
                        metadata=blocked.to_dict(),
                    )
                )

        for ood_item in scoring_out.rejected_ood:
            quarantine_orders.append(
                {
                    "lot_code": ood_item.lot_code,
                    "decision": DECISION_REJECTED_OOD,
                    "reason_code": ood_item.ood_reason,
                    "free_energy": round(ood_item.free_energy, 6),
                }
            )
            if persist_ledger:
                self.trace_ledger.record_entry(
                    TraceEntryInput(
                        request_id=parsed.request_id,
                        lot_code=ood_item.lot_code,
                        station_code=parsed.station_code,
                        decision=DECISION_REJECTED_OOD,
                        reason_code=ood_item.ood_reason,
                        config_hash=active_hash,
                        allocated_rolls=0,
                        metadata=ood_item.to_dict(),
                    )
                )

        released_pool: list[dict[str, Any]] = []
        for scored in scoring_out.admitted:
            rolls_granted = alloc_by_lot.get(scored.lot_code, 0)
            entry_dict = scored.to_dict()
            entry_dict["allocated_rolls"] = rolls_granted
            entry_dict["remaining_thaw_hours"] = round(
                gate_by_code[scored.lot_code].remaining_thaw_hours, 4
            )
            released_pool.append(entry_dict)
            if persist_ledger and rolls_granted > 0:
                self.trace_ledger.record_entry(
                    TraceEntryInput(
                        request_id=parsed.request_id,
                        lot_code=scored.lot_code,
                        station_code=parsed.station_code,
                        decision=DECISION_RELEASED,
                        reason_code="RELEASED_QUALIFIED_PREPREG",
                        config_hash=active_hash,
                        allocated_rolls=rolls_granted,
                        metadata=entry_dict,
                    )
                )

        return {
            "status": "OK",
            "config_hash": active_hash,
            "rule_version": int(active_rule["version"]),
            "cache_epoch": int(active_rule["cache_epoch"]),
            "parsed_request": parsed.to_dict(),
            "recall_top": [c.to_dict() for c in recall_out.candidates],
            "released_pool": released_pool,
            "quarantine_orders": quarantine_orders,
            "quota_summary": {
                "total_requested_rolls": quota_report.total_requested_rolls,
                "effective_target_rolls": quota_report.effective_target_rolls,
                "total_allocated_rolls": quota_report.total_allocated_rolls,
                "conservation_verified": quota_report.conservation_verified,
                "status_code": quota_report.status_code,
                "allocations": [a.to_dict() for a in quota_report.allocations],
            },
        }

    def generate_issue_order(
        self,
        order_payload: dict[str, Any],
        lots: list[PrepregLotSpec] | None = None,
        as_of_utc: str = "2026-12-06T00:00:00Z",
        persist_ledger: bool = True,
    ) -> dict[str, Any]:
        """Generate a multi-station issue order from the existing retrieval entry.

        Flow: normalize each station request through prepreg_req_parser, run the thaw /
        cold-chain gate over the whole lot pool, attach recall ranks for diagnostics, then
        delegate hard same-grade-first / substitute / sole-roll arbitration to
        IssueOrderDispatchService.
        """
        active_rule = self.rule_registry.get_active_rule()
        active_hash = str(active_rule["config_hash"])
        lot_pool = lots if lots is not None else self.seed_lots
        order_id = str(order_payload.get("order_id", "ISSUE-ORDER-01"))

        policy_payload = order_payload.get("dispatch_policy") or {}
        policy = IssueDispatchPolicy(
            modulus_tolerance_gpa=float(policy_payload.get("modulus_tolerance_gpa", 60.0)),
            resin_tolerance_pct=float(policy_payload.get("resin_tolerance_pct", 4.0)),
            cure_temp_tolerance_c=float(policy_payload.get("cure_temp_tolerance_c", 15.0)),
            require_process_tag_match=bool(
                policy_payload.get("require_process_tag_match", True)
            ),
        )
        self.issue_dispatch.policy = policy

        # ---- Normalize every station request via the existing parser entry ----------
        requests: list[StationIssueRequest] = []
        rejected_stations: list[dict[str, Any]] = []
        for raw_req in order_payload.get("station_requests", []):
            spec_req = PrepregSpecRequest(
                request_id=str(raw_req.get("request_id", f"REQ-{order_id}")),
                raw_query=str(raw_req.get("raw_query", "")),
                fiber_modulus=raw_req.get("fiber_modulus"),
                resin_content=raw_req.get("resin_content"),
                cure_temp=raw_req.get("cure_temp"),
                layup_process=str(raw_req.get("layup_process", "autoclave")),
                station_code=str(raw_req.get("station_code", "001")),
                required_rolls=int(raw_req.get("required_rolls", 1)),
            )
            parsed = self.parser.parse(spec_req)
            if not parsed.is_valid or parsed.fiber_grade is None:
                rejected_stations.append(
                    {
                        "station_code": parsed.station_code,
                        "request_id": parsed.request_id,
                        "rejection_code": parsed.rejection_code,
                        "sentinel_fields": list(parsed.sentinel_fields),
                    }
                )
                if persist_ledger:
                    self.trace_ledger.record_entry(
                        TraceEntryInput(
                            request_id=parsed.request_id,
                            lot_code="NONE",
                            station_code=parsed.station_code,
                            decision=DECISION_REJECTED_SPEC,
                            reason_code=parsed.rejection_code,
                            config_hash=active_hash,
                            allocated_rolls=0,
                            metadata={"order_id": order_id},
                        )
                    )
                continue
            requests.append(
                StationIssueRequest(
                    request_id=parsed.request_id,
                    station_code=parsed.station_code,
                    fiber_grade=parsed.fiber_grade,
                    modulus_gpa=float(parsed.modulus_gpa or _MODULUS_LOOKUP[parsed.fiber_grade]),
                    resin_content_pct=float(parsed.resin_content_pct),
                    cure_temp_c=float(parsed.cure_temp_c),
                    layup_process=parsed.layup_process,
                    required_rolls=parsed.required_rolls,
                )
            )

        if not requests:
            return {
                "status": "REJECTED_SPEC",
                "order_id": order_id,
                "config_hash": active_hash,
                "rule_version": int(active_rule["version"]),
                "rejected_stations": rejected_stations,
                "issue_order": None,
            }

        # ---- Shared gate batch over the full lot pool ------------------------------
        gate_inputs = [
            ThawLotState(
                lot_code=lot.lot_code,
                thaw_start_utc=lot.thaw_start_utc,
                expiry_end_utc=lot.expiry_end_utc,
                freezer_temp_c=lot.freezer_temp_c,
                excursion_minutes=lot.excursion_minutes,
                available_rolls=lot.available_rolls,
                thaw_segments=lot.thaw_segments,
            )
            for lot in lot_pool
        ]
        gate_batch = self.thaw_gate.evaluate_batch(gate_inputs, evaluated_at_utc=as_of_utc)
        gate_by_code = {d.lot_code: d for d in (*gate_batch.allowed_lots, *gate_batch.blocked_lots)}

        # ---- Recall ranks per station for ranking-agnostic diagnostics -------------
        recall_ranks: dict[str, int] = {}
        recall_scores: dict[str, float] = {}
        for req in requests:
            profile = RecallQueryProfile(
                request_id=req.request_id,
                tokens=(req.fiber_grade.lower(), req.layup_process),
                fiber_grade=req.fiber_grade,
                modulus_gpa=req.modulus_gpa,
                resin_content_pct=req.resin_content_pct,
                cure_temp_c=req.cure_temp_c,
                layup_process=req.layup_process,
                station_code=req.station_code,
            )
            recall_out = self.recall.search(profile, lot_pool)
            for cand in recall_out.candidates:
                recall_ranks[cand.lot_code] = min(
                    recall_ranks.get(cand.lot_code, cand.final_rank), cand.final_rank
                )
                recall_scores[cand.lot_code] = max(
                    recall_scores.get(cand.lot_code, cand.rrf_score), cand.rrf_score
                )

        report = self.issue_dispatch.generate_issue_order(
            order_id=order_id,
            requests=requests,
            lots=lot_pool,
            gate_decisions=gate_by_code,
            recall_ranks=recall_ranks,
            recall_scores=recall_scores,
            evaluated_at_utc=as_of_utc,
            config_hash=active_hash,
            rule_version=int(active_rule["version"]),
        )

        # ---- Persist issued lines and gate-blocked lots into the trace ledger ------
        if persist_ledger:
            for station in report.station_results:
                for line in station.allocations:
                    self.trace_ledger.record_entry(
                        TraceEntryInput(
                            request_id=station.request_id,
                            lot_code=line.lot_code,
                            station_code=line.station_code,
                            decision=DECISION_RELEASED,
                            reason_code=(
                                "RELEASED_SAME_GRADE"
                                if line.eligible_roll_kind == "SAME_GRADE"
                                else "RELEASED_TOLERANCE_SUBSTITUTE"
                            ),
                            config_hash=active_hash,
                            allocated_rolls=line.allocated_rolls,
                            metadata={
                                "order_id": order_id,
                                "eligible_roll_kind": line.eligible_roll_kind,
                                "fiber_grade": line.fiber_grade,
                                "requested_grade": line.requested_grade,
                                "modulus_delta_gpa": line.modulus_delta_gpa,
                                "diverted_from_sole_station": line.diverted_from_sole_station,
                                "sole_station_code": line.sole_station_code,
                            },
                        )
                    )
            for blocked in gate_batch.blocked_lots:
                decision_type = (
                    DECISION_BLOCKED_COLD_CHAIN
                    if "FREEZER" in blocked.status_code or "COLD_CHAIN" in blocked.status_code
                    else DECISION_BLOCKED_THAW
                )
                self.trace_ledger.record_entry(
                    TraceEntryInput(
                        request_id=order_id,
                        lot_code=blocked.lot_code,
                        station_code="ALL",
                        decision=decision_type,
                        reason_code=blocked.status_code,
                        config_hash=active_hash,
                        allocated_rolls=0,
                        metadata=blocked.to_dict(),
                    )
                )

        return {
            "status": "OK",
            "order_id": order_id,
            "config_hash": active_hash,
            "rule_version": int(active_rule["version"]),
            "cache_epoch": int(active_rule["cache_epoch"]),
            "rejected_stations": rejected_stations,
            "issue_order": report.to_dict(),
        }

    def run_eval_file(self, eval_path: str | Path) -> BenchmarkEvalReport:
        with Path(eval_path).open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        k = int(raw.get("k", 5))
        cases = [EvalQueryCase.from_dict(item) for item in raw.get("queries", [])]
        return self.eval_suite.evaluate_benchmark(cases, k=k)

    def run_demo(self) -> dict[str, Any]:
        """Execute clean baseline workflow: retrieve, gate, score, allocate, publish rule, export."""
        req = {
            "request_id": "REQ-DEMO-WING-01",
            "raw_query": "机翼蒙皮 T800S 环氧预浸料 树脂35% 180℃热压罐",
            "fiber_modulus": "T800S",
            "resin_content": "35%",
            "cure_temp": "180℃",
            "layup_process": "autoclave",
            "station_code": "007",
            "required_rolls": 12,
        }
        first_run = self.execute_request(req, as_of_utc="2026-12-06T00:00:00Z")
        active = self.rule_registry.get_active_rule()
        publish_receipt = self.rule_registry.publish_rule(
            ThawRulePublishInput(
                rule_id=str(active["rule_id"]),
                max_thaw_hours=144.0,
                min_freezer_c=float(active["min_freezer_c"]),
                max_freezer_c=float(active["max_freezer_c"]),
                max_excursion_minutes=30.0,
                ood_energy_threshold=float(active["ood_energy_threshold"]),
                ips_propensity_floor=float(active["ips_propensity_floor"]),
                temperature_tau=1.10,
                published_by="demo_qa_lead",
                notes="Tighten excursion window to 30 min",
            ),
            expected_version=int(active["version"]),
        )
        second_run = self.execute_request(req, as_of_utc="2026-12-06T00:00:00Z")
        export_snap = self.trace_ledger.export_snapshot(self.export_path)
        eval_report = self.run_eval_file(self.sample_dir / "eval_queries_dirty.json")
        return {
            "scenario": "demo",
            "first_run": first_run,
            "rule_publish_receipt": publish_receipt.to_dict(),
            "second_run_post_invalidation": second_run,
            "ledger_export": export_snap.to_dict(),
            "eval_summary": eval_report.to_dict(),
        }

    def run_degraded_scenario(self) -> dict[str, Any]:
        """Exercise dirty inputs: sentinels, boundary expiry, overlapping segments, OOD, stale lock."""
        with (self.sample_dir / "craft_requests_dirty.json").open("r", encoding="utf-8") as fh:
            dirty_reqs = json.load(fh)
        with (self.sample_dir / "prepreg_lots_dirty.json").open("r", encoding="utf-8") as fh:
            dirty_raw_lots = json.load(fh)

        dirty_lots = self.seed_lots + [PrepregLotSpec.from_dict(item) for item in dirty_raw_lots]
        # Append one synthetic OOD lot with extreme out-of-manifold cure temperature & resin ratio.
        dirty_lots.append(
            PrepregLotSpec(
                lot_code="LOT-0099-OOD-RESIN",
                batch_no="CF-OOD-999",
                fiber_grade="T800",
                resin_system="CERAMIC-EXPERIMENTAL",
                resin_content_pct=92.0,
                cure_temp_c=420.0,
                cure_window_min=60.0,
                areal_weight_gsm=980.0,
                process_tags=("autoclave", "wing_skin"),
                compatible_stations=("007",),
                layup_affinity=0.99,
                thaw_start_utc="2026-12-05T00:00:00Z",
                expiry_end_utc="2026-12-12T00:00:00Z",
                freezer_temp_c=-18.0,
                excursion_minutes=0.0,
                available_rolls=10,
                historical_exposure_pos=1,
                historical_click_rate=0.90,
                craft_notes="Experimental high-temp 420C 92% resin prepreg outlier",
            )
        )

        outcomes = [
            self.execute_request(req, lots=dirty_lots, as_of_utc="2026-12-06T00:00:00Z")
            for req in dirty_reqs
        ]
        eval_report = self.run_eval_file(self.sample_dir / "eval_queries_dirty.json")
        export_snap = self.trace_ledger.export_snapshot(self.export_path)
        return {
            "scenario": "degraded",
            "request_outcomes": outcomes,
            "eval_report": eval_report.to_dict(),
            "ledger_export": export_snap.to_dict(),
        }


def create_pipeline(db_path: str | Path | None = None) -> PrepregPipeline:
    """Factory creating a wired PrepregPipeline instance."""
    return PrepregPipeline(db_path=db_path)
