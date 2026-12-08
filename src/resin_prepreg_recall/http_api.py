"""Standard-library ThreadingHTTPServer JSON API for resin_prepreg_recall."""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .autoclave_lot_recall import PrepregLotSpec, RecallQueryProfile
from .pipeline import PrepregPipeline
from .prepreg_recall_eval import EvalQueryCase
from .prepreg_req_parser import PrepregSpecRequest
from .resin_ips_scorer import CandidateScoreInput
from .roll_quota_balancer import StationLotDemand
from .thaw_expiry_gate import ThawLotState
from .thaw_rule_registry import InvalidThawRuleError, ThawRulePublishInput
from .wal_storage import RuleVersionNotFoundError, StaleRuleVersionError

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service health and active policy digest"},
    {"method": "GET", "path": "/routes", "summary": "JSON catalog of available HTTP endpoints"},
    {"method": "POST", "path": "/api/parser/normalize", "summary": "Parse prepreg craftsperson spec and sentinels"},
    {"method": "POST", "path": "/api/recall/fuse", "summary": "Three-channel recall with quantile & RRF fusion"},
    {"method": "POST", "path": "/api/gate/check", "summary": "Half-open UTC thaw expiry and cold-chain gate"},
    {"method": "POST", "path": "/api/rank/score", "summary": "IPS position debiasing, shifted LogSumExp, OOD rejection"},
    {"method": "POST", "path": "/api/quota/balance", "summary": "Decimal largest-remainder station roll allocation"},
    {"method": "POST", "path": "/api/rules/publish", "summary": "Optimistic-lock rule publish and cache invalidation"},
    {"method": "POST", "path": "/api/rules/rollback", "summary": "Optimistic-lock rule rollback and cache invalidation"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Verify hash chain and atomic os.replace JSON export"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Evaluate Recall@K, NDCG@K, MRR, and gate F1"},
    {"method": "POST", "path": "/api/pipeline/execute", "summary": "End-to-end search, gate, score, quota, and trace"},
    {
        "method": "POST",
        "path": "/api/issue-order/generate",
        "summary": "Multi-station issue order with same-grade-first substitute and shortage arbitration",
    },
]


class PrepregHttpApplication:
    """Thread-safe dispatcher wrapping PrepregPipeline for stdlib HTTP requests."""

    def __init__(self, pipeline: PrepregPipeline) -> None:
        self.pipeline = pipeline
        self._lock = threading.RLock()

    def handle_get(self, path: str) -> tuple[int, dict[str, Any]]:
        clean = urlparse(path).path
        if clean == "/healthz":
            with self._lock:
                active = self.pipeline.rule_registry.get_active_rule()
                return HTTPStatus.OK, {
                    "status": "ok",
                    "service": "resin_prepreg_recall",
                    "rule_version": int(active["version"]),
                    "config_hash": str(active["config_hash"]),
                    "cache_epoch": int(active["cache_epoch"]),
                }
        if clean == "/routes":
            return HTTPStatus.OK, {"routes": ROUTE_CATALOG}
        return HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": clean}

    def handle_post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        clean = urlparse(path).path
        with self._lock:
            try:
                if clean == "/api/parser/normalize":
                    req = PrepregSpecRequest(
                        request_id=str(body.get("request_id", "REQ-API")),
                        raw_query=str(body.get("raw_query", "")),
                        fiber_modulus=body.get("fiber_modulus"),
                        resin_content=body.get("resin_content"),
                        cure_temp=body.get("cure_temp"),
                        layup_process=str(body.get("layup_process", "")),
                        station_code=str(body.get("station_code", "001")),
                        required_rolls=int(body.get("required_rolls", 1)),
                    )
                    parsed = self.pipeline.parser.parse(req)
                    status = HTTPStatus.OK if parsed.is_valid else HTTPStatus.UNPROCESSABLE_ENTITY
                    return status, parsed.to_dict()

                if clean == "/api/recall/fuse":
                    lots_raw = body.get("lots")
                    lots = (
                        [PrepregLotSpec.from_dict(x) for x in lots_raw]
                        if lots_raw is not None
                        else self.pipeline.seed_lots
                    )
                    q = RecallQueryProfile(
                        request_id=str(body.get("request_id", "REQ-RECALL")),
                        tokens=tuple(str(t) for t in body.get("tokens", [])),
                        fiber_grade=str(body.get("fiber_grade", "T800")),
                        modulus_gpa=float(body.get("modulus_gpa", 294.0)),
                        resin_content_pct=float(body.get("resin_content_pct", 35.0)),
                        cure_temp_c=float(body.get("cure_temp_c", 180.0)),
                        layup_process=str(body.get("layup_process", "")),
                        station_code=str(body.get("station_code", "007")),
                    )
                    out = self.pipeline.recall.search(
                        q,
                        lots,
                        top_k=body.get("top_k"),
                        channel_multipliers=body.get("channel_multipliers"),
                    )
                    return HTTPStatus.OK, {
                        "request_id": out.request_id,
                        "fusion_strategy": out.fusion_strategy,
                        "candidates": [c.to_dict() for c in out.candidates],
                    }

                if clean == "/api/gate/check":
                    as_of = str(body.get("evaluated_at_utc", "2026-12-06T00:00:00Z"))
                    lot_states = [
                        ThawLotState(
                            lot_code=str(item["lot_code"]),
                            thaw_start_utc=str(item["thaw_start_utc"]),
                            expiry_end_utc=str(item["expiry_end_utc"]),
                            freezer_temp_c=float(item["freezer_temp_c"]),
                            excursion_minutes=float(item["excursion_minutes"]),
                            available_rolls=int(item["available_rolls"]),
                            thaw_segments=tuple(
                                (str(s["start"]), str(s["end"]))
                                for s in (item.get("thaw_segments") or [])
                            ),
                        )
                        for item in body.get("lots", [])
                    ]
                    batch = self.pipeline.thaw_gate.evaluate_batch(lot_states, evaluated_at_utc=as_of)
                    return HTTPStatus.OK, {
                        "config_hash": batch.config_hash,
                        "cache_epoch": batch.cache_epoch,
                        "allowed_lots": [d.to_dict() for d in batch.allowed_lots],
                        "blocked_lots": [d.to_dict() for d in batch.blocked_lots],
                    }

                if clean == "/api/rank/score":
                    cands = [
                        CandidateScoreInput(
                            lot_code=str(c["lot_code"]),
                            rrf_score=float(c.get("rrf_score", 0.015)),
                            calibrated_blend=float(c.get("calibrated_blend", 0.5)),
                            historical_exposure_pos=int(c.get("historical_exposure_pos", 1)),
                            historical_click_rate=float(c.get("historical_click_rate", 0.3)),
                            remaining_thaw_hours=float(c.get("remaining_thaw_hours", 72.0)),
                            modulus_gpa=float(c.get("modulus_gpa", 294.0)),
                            resin_content_pct=float(c.get("resin_content_pct", 35.0)),
                            cure_temp_c=float(c.get("cure_temp_c", 180.0)),
                            areal_weight_gsm=float(c.get("areal_weight_gsm", 194.0)),
                            valid_mask=bool(c.get("valid_mask", True)),
                            raw_logit_override=c.get("raw_logit_override"),
                        )
                        for c in body.get("candidates", [])
                    ]
                    scored = self.pipeline.ips_scorer.score_batch(
                        str(body.get("request_id", "REQ-RANK")), cands
                    )
                    return HTTPStatus.OK, {
                        "config_hash": scored.config_hash,
                        "cache_epoch": scored.cache_epoch,
                        "logsumexp_value": scored.logsumexp_value,
                        "admitted": [c.to_dict() for c in scored.admitted],
                        "rejected_ood": [c.to_dict() for c in scored.rejected_ood],
                    }

                if clean == "/api/quota/balance":
                    demands = [
                        StationLotDemand(
                            station_code=str(d["station_code"]),
                            lot_code=str(d["lot_code"]),
                            priority_weight=str(d["priority_weight"]),
                            calibrated_score=str(d["calibrated_score"]),
                            min_rolls=int(d.get("min_rolls", 0)),
                            max_rolls=int(d["max_rolls"]),
                            available_lot_rolls=int(d["available_lot_rolls"]),
                        )
                        for d in body.get("demands", [])
                    ]
                    res = self.pipeline.quota_balancer.allocate(
                        int(body.get("total_requested_rolls", 0)), demands
                    )
                    return HTTPStatus.OK, {
                        "total_requested_rolls": res.total_requested_rolls,
                        "effective_target_rolls": res.effective_target_rolls,
                        "total_allocated_rolls": res.total_allocated_rolls,
                        "conservation_verified": res.conservation_verified,
                        "status_code": res.status_code,
                        "allocations": [a.to_dict() for a in res.allocations],
                    }

                if clean == "/api/rules/publish":
                    receipt = self.pipeline.rule_registry.publish_rule(
                        ThawRulePublishInput(
                            rule_id=str(body["rule_id"]),
                            max_thaw_hours=float(body["max_thaw_hours"]),
                            min_freezer_c=float(body["min_freezer_c"]),
                            max_freezer_c=float(body["max_freezer_c"]),
                            max_excursion_minutes=float(body["max_excursion_minutes"]),
                            ood_energy_threshold=float(body["ood_energy_threshold"]),
                            ips_propensity_floor=float(body["ips_propensity_floor"]),
                            temperature_tau=float(body["temperature_tau"]),
                            published_by=str(body.get("published_by", "api_operator")),
                            notes=str(body.get("notes", "")),
                        ),
                        expected_version=int(body["expected_version"]),
                    )
                    return HTTPStatus.OK, receipt.to_dict()

                if clean == "/api/rules/rollback":
                    receipt = self.pipeline.rule_registry.rollback_rule(
                        target_version=int(body["target_version"]),
                        expected_version=int(body["expected_version"]),
                        operator=str(body.get("operator", "api_operator")),
                        reason=str(body.get("reason", "API rollback")),
                    )
                    return HTTPStatus.OK, receipt.to_dict()

                if clean == "/api/ledger/export":
                    target = body.get("export_path") or str(self.pipeline.export_path)
                    snap = self.pipeline.trace_ledger.export_snapshot(target)
                    return HTTPStatus.OK, snap.to_dict()

                if clean == "/api/eval/run":
                    k = int(body.get("k", 5))
                    cases = [EvalQueryCase.from_dict(item) for item in body.get("queries", [])]
                    report = self.pipeline.eval_suite.evaluate_benchmark(cases, k=k)
                    return HTTPStatus.OK, report.to_dict()

                if clean == "/api/pipeline/execute":
                    result = self.pipeline.execute_request(
                        body.get("request", body),
                        as_of_utc=str(body.get("as_of_utc", "2026-12-06T00:00:00Z")),
                        station_demands=body.get("station_demands"),
                        persist_ledger=bool(body.get("persist_ledger", True)),
                    )
                    return HTTPStatus.OK, result

                if clean == "/api/issue-order/generate":
                    lots_raw = body.get("lots")
                    lots = (
                        [PrepregLotSpec.from_dict(x) for x in lots_raw]
                        if lots_raw is not None
                        else None
                    )
                    result = self.pipeline.generate_issue_order(
                        body,
                        lots=lots,
                        as_of_utc=str(body.get("as_of_utc", "2026-12-06T00:00:00Z")),
                        persist_ledger=bool(body.get("persist_ledger", True)),
                    )
                    if result["status"] == "REJECTED_SPEC":
                        return HTTPStatus.UNPROCESSABLE_ENTITY, result
                    return HTTPStatus.OK, result

                return HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": clean}
            except StaleRuleVersionError as exc:
                return HTTPStatus.CONFLICT, {
                    "error": "stale_rule_version",
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                }
            except (InvalidThawRuleError, KeyError, ValueError, TypeError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "detail": str(exc)}
            except RuleVersionNotFoundError as exc:
                return HTTPStatus.NOT_FOUND, {"error": "rule_version_not_found", "detail": str(exc)}


def make_http_server(
    pipeline: PrepregPipeline, host: str = "0.0.0.0", port: int = 8000
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to PrepregHttpApplication."""
    app = PrepregHttpApplication(pipeline)

    class _Handler(BaseHTTPRequestHandler):
        def _write_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status, payload = app.handle_get(self.path)
            self._write_json(status, payload)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json", "detail": str(exc)})
                return
            if not isinstance(body, dict):
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "json_body_must_be_object"})
                return
            status, payload = app.handle_post(self.path, body)
            self._write_json(status, payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    return ThreadingHTTPServer((host, port), _Handler)
