"""Unit and integration tests for issue-order dispatch and cross-station arbitration."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from resin_prepreg_recall.cli import main as cli_main
from resin_prepreg_recall.http_api import PrepregHttpApplication
from resin_prepreg_recall.issue_order_dispatch import (
    BLOCKED_CURE_PROCESS_INCOMPATIBLE,
    BLOCKED_MODULUS_OUT_OF_TOLERANCE,
    BLOCKED_STATION_INCOMPATIBLE,
    IssueDispatchPolicy,
    IssueOrderDispatchService,
    StationIssueRequest,
)
from resin_prepreg_recall.pipeline import PrepregPipeline


def make_lot(
    code: str,
    grade: str,
    cure: float,
    resin: float,
    stations: list[str],
    stock: int,
    tags: tuple[str, ...] = ("autoclave",),
) -> SimpleNamespace:
    return SimpleNamespace(
        lot_code=code,
        fiber_grade=grade,
        cure_temp_c=cure,
        resin_content_pct=resin,
        compatible_stations=tuple(stations),
        process_tags=tags,
        available_rolls=stock,
    )


def make_gate(
    code: str,
    allowed: bool = True,
    status: str = "ALLOWED_ACTIVE_THAW",
    remaining: float = 72.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        lot_code=code,
        allowed=allowed,
        status_code=status,
        remaining_thaw_hours=remaining,
    )


class TestIssueOrderDispatchService(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = IssueOrderDispatchService(IssueDispatchPolicy())

    def _gates(self, lots: list[SimpleNamespace], blocked: dict[str, str] | None = None):
        blocked = blocked or {}
        return {
            lot.lot_code: make_gate(
                lot.lot_code,
                allowed=lot.lot_code not in blocked,
                status=blocked.get(lot.lot_code, "ALLOWED_ACTIVE_THAW"),
                remaining=0.0 if lot.lot_code in blocked else 72.0,
            )
            for lot in lots
        }

    def test_same_grade_consumed_before_substitute_regardless_of_recall_rank(self) -> None:
        lots = [
            make_lot("LOT-SAME", "T800", 180.0, 35.0, ["007"], 3),
            make_lot("LOT-SUB", "T700", 175.0, 36.0, ["007"], 6),
        ]
        gates = self._gates(lots)
        req = StationIssueRequest("R1", "007", "T800", 294.0, 35.0, 180.0, "autoclave", 5)

        # Substitute lot deliberately given a far better recall rank / score.
        ranks_a = {"LOT-SAME": 9, "LOT-SUB": 1}
        scores_a = {"LOT-SAME": 0.01, "LOT-SUB": 0.99}
        report_a = self.svc.generate_issue_order(
            "ORD-1", [req], lots, gates, recall_ranks=ranks_a, recall_scores=scores_a
        )
        ranks_b = {"LOT-SAME": 1, "LOT-SUB": 9}
        scores_b = {"LOT-SAME": 0.99, "LOT-SUB": 0.01}
        report_b = self.svc.generate_issue_order(
            "ORD-1", [req], lots, gates, recall_ranks=ranks_b, recall_scores=scores_b
        )

        # Allocation-relevant structure must be identical even if recall ranking flips.
        def decision_view(report):
            return [
                {
                    "station": s.station_code,
                    "allocations": [
                        (a.lot_code, a.allocated_rolls, a.eligible_roll_kind)
                        for a in s.allocations
                    ],
                    "shortage": s.shortage_rolls,
                    "status": s.status_code,
                }
                for s in report.station_results
            ]

        self.assertEqual(decision_view(report_a), decision_view(report_b))
        station = report_a.station_results[0]
        self.assertEqual(station.same_grade_rolls, 3)
        self.assertEqual(station.substitute_rolls, 2)
        kinds = {a.lot_code: a.eligible_roll_kind for a in station.allocations}
        self.assertEqual(kinds["LOT-SAME"], "SAME_GRADE")
        self.assertEqual(kinds["LOT-SUB"], "SUBSTITUTE")
        sub_line = next(a for a in station.allocations if a.lot_code == "LOT-SUB")
        self.assertEqual(sub_line.fiber_grade, "T700")
        self.assertEqual(sub_line.modulus_delta_gpa, 235.0 - 294.0)
        self.assertIsNone(sub_line.sole_station_code)

    def test_substitute_tolerance_boundaries(self) -> None:
        # T800 request (294 GPa, 35%, 180C).
        lots = [
            make_lot("LOT-T700", "T700", 180.0, 35.0, ["007"], 2),   # |dM|=59 <= 60 allowed
            make_lot("LOT-T300", "T300", 180.0, 35.0, ["007"], 2),   # |dM|=64 > 60 blocked
            make_lot("LOT-M40J", "M40J", 180.0, 35.0, ["007"], 2),   # |dM|=83 > 60 blocked
            make_lot("LOT-RESIN", "T1000", 180.0, 39.0, ["007"], 2), # dM=0 but resin +4 boundary
            make_lot("LOT-CURE", "T1000", 195.0, 35.0, ["007"], 2),  # cure +15 boundary allowed
        ]
        gates = self._gates(lots)
        req = StationIssueRequest("R1", "007", "T800", 294.0, 35.0, 180.0, "autoclave", 8)
        report = self.svc.generate_issue_order("ORD-2", [req], lots, gates)
        station = report.station_results[0]
        eligible_codes = {c.lot_code for c in station.eligible_candidates}
        blocked_codes = {b["lot_code"]: b["reason_code"] for b in station.blocked_candidates}
        self.assertIn("LOT-T700", eligible_codes)
        self.assertIn("LOT-RESIN", eligible_codes)   # exactly on the +4.0 resin boundary
        self.assertIn("LOT-CURE", eligible_codes)    # exactly on the +15C cure boundary
        self.assertEqual(blocked_codes["LOT-T300"], BLOCKED_MODULUS_OUT_OF_TOLERANCE)
        self.assertEqual(blocked_codes["LOT-M40J"], BLOCKED_MODULUS_OUT_OF_TOLERANCE)
        # T1000 shares T800 modulus but is a different grade => labelled substitute.
        t1000 = next(c for c in station.eligible_candidates if c.lot_code == "LOT-RESIN")
        self.assertEqual(t1000.eligible_roll_kind, "SUBSTITUTE")
        self.assertEqual(t1000.modulus_delta_gpa, 0.0)

    def test_cure_process_incompatible_lot_never_allocated(self) -> None:
        lots = [
            make_lot("LOT-OVEN", "T800", 120.0, 35.0, ["007"], 5, tags=("oven_bag",)),
            make_lot("LOT-AUTO", "T800", 180.0, 35.0, ["007"], 1, tags=("autoclave",)),
        ]
        gates = self._gates(lots)
        req = StationIssueRequest("R1", "007", "T800", 294.0, 35.0, 180.0, "autoclave", 4)
        report = self.svc.generate_issue_order("ORD-3", [req], lots, gates)
        station = report.station_results[0]
        blocked = {b["lot_code"]: b["reason_code"] for b in station.blocked_candidates}
        self.assertEqual(blocked["LOT-OVEN"], BLOCKED_CURE_PROCESS_INCOMPATIBLE)
        self.assertEqual(station.allocated_rolls, 1)
        self.assertEqual(station.shortage_rolls, 3)
        self.assertEqual(
            station.shortage.reason_code, "SHORTAGE_ELIGIBLE_SUPPLY_EXHAUSTED"
        )

    def test_station_with_all_gate_blocked_candidates_reports_full_shortage(self) -> None:
        lots = [
            make_lot("LOT-EXP", "T300", 120.0, 40.0, ["003"], 5, tags=("oven_bag",)),
            make_lot("LOT-WARM", "T300", 120.0, 40.0, ["003"], 4, tags=("oven_bag",)),
            make_lot("LOT-OTHER", "T800", 180.0, 35.0, ["007"], 9),
        ]
        gates = self._gates(
            lots,
            blocked={
                "LOT-EXP": "BLOCKED_THAW_EXPIRED",
                "LOT-WARM": "BLOCKED_FREEZER_TEMP_EXCURSION",
            },
        )
        req = StationIssueRequest("R1", "003", "T300", 230.0, 40.0, 120.0, "oven_bag", 6)
        report = self.svc.generate_issue_order("ORD-4", [req], lots, gates)
        station = report.station_results[0]
        self.assertEqual(station.status_code, "NO_ELIGIBLE_ROLL")
        self.assertEqual(station.allocated_rolls, 0)
        self.assertEqual(station.shortage_rolls, 6)
        self.assertEqual(
            station.shortage.reason_code, "SHORTAGE_ALL_CANDIDATES_GATE_BLOCKED"
        )
        self.assertEqual(len(station.blocked_candidates), 3)
        self.assertTrue(all(b["blocked_layer"] in {"THAW_GATE", "DISPATCH_ELIGIBILITY"} for b in station.blocked_candidates))
        self.assertEqual(report.total_shortage_rolls, 6)
        self.assertEqual(report.total_allocated_rolls, 0)
        self.assertEqual(report.status_code, "ISSUE_ORDER_ALL_BLOCKED")

    def test_sole_lifeline_protected_flexible_station_absorbs_shortage(self) -> None:
        # Station A's ONLY eligible roll is shared LOT-SUB; station C also has its own LOT-C.
        # Total demand (9) exceeds total supply (7): the station with alternatives must
        # absorb the shortage instead of stripping A's sole lifeline.
        lots = [
            make_lot("LOT-SUB", "T700", 175.0, 36.0, ["A", "C"], 4),
            make_lot("LOT-C", "T700", 175.0, 36.0, ["C"], 3),
        ]
        gates = self._gates(lots)
        req_a = StationIssueRequest("RA", "A", "T800", 294.0, 35.0, 180.0, "autoclave", 4)
        req_c = StationIssueRequest("RC", "C", "T800", 294.0, 35.0, 180.0, "autoclave", 5)
        report = self.svc.generate_issue_order("ORD-5", [req_a, req_c], lots, gates)

        by_station = {s.station_code: s for s in report.station_results}
        a_edge = next(e for e in by_station["A"].eligible_candidates if e.lot_code == "LOT-SUB")
        self.assertTrue(a_edge.is_sole_station_roll)

        # A is fully protected on its sole lifeline; no lot is diverted away from A.
        self.assertEqual(by_station["A"].status_code, "FULLY_ISSUED")
        self.assertEqual(by_station["A"].allocated_rolls, 4)
        self.assertIsNone(by_station["A"].shortage)
        # C consumes its own alternative lot first and absorbs the full shortage.
        c_lines = {a.lot_code: a for a in by_station["C"].allocations}
        self.assertEqual(set(c_lines), {"LOT-C"})
        self.assertEqual(c_lines["LOT-C"].allocated_rolls, 3)
        self.assertEqual(by_station["C"].shortage_rolls, 2)
        # No diversion line exists because LOT-SUB had no surplus after A's demand.
        self.assertTrue(
            all(not a.diverted_from_sole_station for s in report.station_results for a in s.allocations)
        )
        contention = next(c for c in report.contentions if c.lot_code == "LOT-SUB")
        self.assertEqual(contention.sole_station_code, "A")
        self.assertEqual(contention.diverted_to_stations, ())

    def test_surplus_lifeline_surplus_diverted_and_audited(self) -> None:
        # LOT-SUB is A's sole lifeline but stock (6) exceeds A's demand (4): the 2-roll
        # surplus may be diverted to C only after C exhausts its own LOT-C supply.
        lots = [
            make_lot("LOT-SUB", "T700", 175.0, 36.0, ["A", "C"], 6),
            make_lot("LOT-C", "T700", 175.0, 36.0, ["C"], 3),
        ]
        gates = self._gates(lots)
        req_a = StationIssueRequest("RA", "A", "T800", 294.0, 35.0, 180.0, "autoclave", 4)
        req_c = StationIssueRequest("RC", "C", "T800", 294.0, 35.0, 180.0, "autoclave", 5)
        report = self.svc.generate_issue_order("ORD-5B", [req_a, req_c], lots, gates)
        by_station = {s.station_code: s for s in report.station_results}

        self.assertEqual(by_station["A"].allocated_rolls, 4)
        self.assertIsNone(by_station["A"].shortage)
        c_lines = {a.lot_code: a for a in by_station["C"].allocations}
        self.assertEqual(c_lines["LOT-C"].allocated_rolls, 3)
        diverted = c_lines["LOT-SUB"]
        self.assertEqual(diverted.allocated_rolls, 2)
        self.assertTrue(diverted.diverted_from_sole_station)
        self.assertEqual(diverted.sole_station_code, "A")
        self.assertEqual(by_station["C"].status_code, "FULLY_ISSUED")

        contention = next(c for c in report.contentions if c.lot_code == "LOT-SUB")
        self.assertEqual(contention.sole_station_code, "A")
        self.assertEqual(contention.diverted_to_stations, ("C",))
        self.assertEqual(contention.total_issued_rolls, 6)

    def test_sole_roll_not_touched_when_other_station_fits_its_own_supply(self) -> None:
        lots = [
            make_lot("LOT-SUB", "T700", 175.0, 36.0, ["A", "C"], 4),
            make_lot("LOT-C", "T700", 175.0, 36.0, ["C"], 6),
        ]
        gates = self._gates(lots)
        req_a = StationIssueRequest("RA", "A", "T800", 294.0, 35.0, 180.0, "autoclave", 4)
        req_c = StationIssueRequest("RC", "C", "T800", 294.0, 35.0, 180.0, "autoclave", 3)
        report = self.svc.generate_issue_order("ORD-6", [req_a, req_c], lots, gates)
        by_station = {s.station_code: s for s in report.station_results}
        self.assertEqual(by_station["C"].status_code, "FULLY_ISSUED")
        self.assertEqual(
            {a.lot_code for a in by_station["C"].allocations}, {"LOT-C"}
        )
        self.assertEqual(by_station["A"].allocated_rolls, 4)
        self.assertIsNone(by_station["A"].shortage)

    def test_shared_lot_never_oversubscribed_and_conservation_holds(self) -> None:
        lots = [make_lot("LOT-SHARED", "T800", 180.0, 35.0, ["001", "002"], 5, )]
        gates = self._gates(lots)
        reqs = [
            StationIssueRequest("R1", "001", "T800", 294.0, 35.0, 180.0, "autoclave", 4),
            StationIssueRequest("R2", "002", "T800", 294.0, 35.0, 180.0, "autoclave", 4),
        ]
        report = self.svc.generate_issue_order("ORD-7", reqs, lots, gates)
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.total_allocated_rolls, 5)
        self.assertEqual(report.total_shortage_rolls, 3)
        self.assertEqual(
            report.total_allocated_rolls + report.total_shortage_rolls,
            report.total_required_rolls,
        )
        for station in report.station_results:
            for line in station.allocations:
                self.assertLessEqual(line.allocated_rolls, 5)

    def test_deterministic_under_lot_permutation(self) -> None:
        lots = [
            make_lot("LOT-1", "T800", 180.0, 35.0, ["001", "002"], 4),
            make_lot("LOT-2", "T800", 180.0, 35.0, ["002", "007"], 3),
            make_lot("LOT-3", "T700", 175.0, 36.0, ["001", "007"], 5),
        ]
        gates = self._gates(lots)
        reqs = [
            StationIssueRequest("R1", "001", "T800", 294.0, 35.0, 180.0, "autoclave", 6),
            StationIssueRequest("R2", "002", "T800", 294.0, 35.0, 180.0, "autoclave", 4),
            StationIssueRequest("R3", "007", "T800", 294.0, 35.0, 180.0, "autoclave", 5),
        ]
        first = self.svc.generate_issue_order("ORD-8", reqs, lots, gates)
        second = self.svc.generate_issue_order("ORD-8", reqs, list(reversed(lots)), gates)
        self.assertEqual(first.to_dict(), second.to_dict())

    def test_station_incompatibility_blocks_foreign_lots(self) -> None:
        lots = [make_lot("LOT-X", "T800", 180.0, 35.0, ["002"], 3)]
        gates = self._gates(lots)
        req = StationIssueRequest("R1", "001", "T800", 294.0, 35.0, 180.0, "autoclave", 2)
        report = self.svc.generate_issue_order("ORD-9", [req], lots, gates)
        station = report.station_results[0]
        self.assertEqual(station.allocated_rolls, 0)
        self.assertEqual(station.shortage_rolls, 2)
        self.assertEqual(
            station.blocked_candidates[0]["reason_code"], BLOCKED_STATION_INCOMPATIBLE
        )

    def test_empty_requests_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.generate_issue_order("ORD-X", [], [], {})


class TestIssueOrderPipelineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "issue.sqlite3"
        self.export_path = Path(self.tmpdir.name) / "ledger.json"
        self.pipeline = PrepregPipeline(db_path=self.db_path, export_path=self.export_path)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def test_seed_data_issue_order_arbitration_and_ledger(self) -> None:
        payload = {
            "order_id": "ISSUE-SEED-01",
            "station_requests": [
                {
                    "request_id": "REQ-ISS-002",
                    "raw_query": "梁腹板 T800 树脂35% 180℃热压罐",
                    "station_code": "002",
                    "required_rolls": 12,
                },
                {
                    "request_id": "REQ-ISS-007",
                    "raw_query": "机翼蒙皮 T800S 树脂35% 180℃热压罐",
                    "station_code": "007",
                    "required_rolls": 15,
                },
                {
                    "request_id": "REQ-ISS-003",
                    "raw_query": "内饰板 T300 树脂40% 120℃真空袋",
                    "fiber_modulus": "T300",
                    "resin_content": "40%",
                    "cure_temp": "120C",
                    "layup_process": "oven_bag",
                    "station_code": "003",
                    "required_rolls": 5,
                },
            ],
        }
        out = self.pipeline.generate_issue_order(payload, as_of_utc="2026-12-06T00:00:00Z")
        self.assertEqual(out["status"], "OK")
        order = out["issue_order"]
        self.assertTrue(order["conservation_verified"])
        self.assertEqual(
            order["total_allocated_rolls"] + order["total_shortage_rolls"],
            order["total_required_rolls"],
        )

        by_station = {s["station_code"]: s for s in order["station_results"]}
        # T800 stations only ever receive same-grade T800 rolls: M40J fails modulus
        # tolerance (377 vs 294, delta 83 > 60) and T700 fails cure-temperature tolerance.
        for code in ("002", "007"):
            for line in by_station[code]["allocations"]:
                self.assertEqual(line["eligible_roll_kind"], "SAME_GRADE")
                self.assertEqual(line["fiber_grade"], "T800")
        blocked_007 = {b["lot_code"]: b["reason_code"] for b in by_station["007"]["blocked_candidates"]}
        self.assertEqual(blocked_007["LOT-0087-M40J"], BLOCKED_MODULUS_OUT_OF_TOLERANCE)
        self.assertIn("LOT-0086-T800-WARM", blocked_007)
        self.assertTrue(
            blocked_007["LOT-0086-T800-WARM"].startswith("BLOCKED_")
        )
        # Gate-banned lots never appear in any allocation.
        issued_codes = {
            line["lot_code"]
            for station in order["station_results"]
            for line in station["allocations"]
        }
        self.assertNotIn("LOT-0085-T800-EXPIRED", issued_codes)
        self.assertNotIn("LOT-0086-T800-WARM", issued_codes)

        # Station 003 gets its full same-grade T300 allocation.
        self.assertEqual(by_station["003"]["status_code"], "FULLY_ISSUED")
        self.assertEqual(by_station["003"]["same_grade_rolls"], 5)

        # Ledger recorded releases and gate bans with an intact hash chain.
        chain = self.pipeline.trace_ledger.verify_chain()
        self.assertTrue(chain.chain_valid)
        self.assertGreater(chain.record_count, 0)

    def test_sentinel_station_rejected_but_sibling_stations_still_issued(self) -> None:
        payload = {
            "order_id": "ISSUE-SEED-02",
            "station_requests": [
                {
                    "request_id": "REQ-ISS-BAD",
                    "raw_query": "环氧预浸料 缺模量",
                    "fiber_modulus": "未知",
                    "resin_content": "N/A",
                    "cure_temp": "--",
                    "station_code": "002",
                    "required_rolls": 3,
                },
                {
                    "request_id": "REQ-ISS-OK",
                    "raw_query": "T300 树脂40% 120C 真空袋",
                    "fiber_modulus": "T300",
                    "resin_content": "40%",
                    "cure_temp": "120C",
                    "layup_process": "oven_bag",
                    "station_code": "003",
                    "required_rolls": 2,
                },
            ],
        }
        out = self.pipeline.generate_issue_order(payload, as_of_utc="2026-12-06T00:00:00Z")
        self.assertEqual(out["status"], "OK")
        rejected = {r["station_code"]: r["rejection_code"] for r in out["rejected_stations"]}
        self.assertIn("002", rejected)
        order = out["issue_order"]
        issued = {s["station_code"] for s in order["station_results"]}
        self.assertEqual(issued, {"003"})
        self.assertEqual(order["station_results"][0]["allocated_rolls"], 2)

    def test_http_route_and_cli_entrypoint(self) -> None:
        app = PrepregHttpApplication(self.pipeline)
        code, routes = app.handle_get("/routes")
        self.assertEqual(code, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/issue-order/generate", paths)

        payload = {
            "order_id": "ISSUE-HTTP-01",
            "as_of_utc": "2026-12-06T00:00:00Z",
            "persist_ledger": False,
            "station_requests": [
                {
                    "request_id": "REQ-HTTP-ISS",
                    "raw_query": "T300 树脂40% 120C 真空袋",
                    "fiber_modulus": "T300",
                    "resin_content": "40%",
                    "cure_temp": "120C",
                    "layup_process": "oven_bag",
                    "station_code": "003",
                    "required_rolls": 4,
                }
            ],
        }
        code, body = app.handle_post("/api/issue-order/generate", payload)
        self.assertEqual(code, 200)
        self.assertEqual(body["issue_order"]["total_allocated_rolls"], 4)
        self.assertEqual(body["issue_order"]["total_same_grade_rolls"], 4)

        input_path = Path(self.tmpdir.name) / "issue_payload.json"
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db-path",
                    str(self.db_path),
                    "issue-order",
                    "--input",
                    str(input_path),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("ISSUE-HTTP-01", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
