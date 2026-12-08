"""End-to-end integration tests across pipeline, CLI, and stdlib HTTP API."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from resin_prepreg_recall.cli import main as cli_main
from resin_prepreg_recall.http_api import PrepregHttpApplication
from resin_prepreg_recall.pipeline import PrepregPipeline
from resin_prepreg_recall.wal_storage import StaleRuleVersionError


class TestEndToEndPrepregRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e2e.sqlite3"
        self.export_path = Path(self.tmpdir.name) / "ledger_snapshot.json"
        self.pipeline = PrepregPipeline(db_path=self.db_path, export_path=self.export_path)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def test_full_pipeline_search_gate_score_quota_and_ledger(self) -> None:
        res = self.pipeline.execute_request(
            {
                "request_id": "REQ-E2E-01",
                "raw_query": "机翼蒙皮 T800S 环氧预浸料 树脂35% 180℃热压罐",
                "station_code": "007",
                "required_rolls": 10,
            },
            as_of_utc="2026-12-06T00:00:00Z",
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["quota_summary"]["total_allocated_rolls"], 10)
        self.assertTrue(res["quota_summary"]["conservation_verified"])
        blocked_codes = {item["lot_code"] for item in res["quarantine_orders"]}
        self.assertIn("LOT-0085-T800-EXPIRED", blocked_codes)
        self.assertIn("LOT-0086-T800-WARM", blocked_codes)

        chain = self.pipeline.trace_ledger.verify_chain()
        self.assertTrue(chain.chain_valid)
        self.assertGreater(chain.record_count, 0)

    def test_demo_and_degraded_scenarios_complete_cleanly(self) -> None:
        demo_out = self.pipeline.run_demo()
        self.assertEqual(demo_out["scenario"], "demo")
        self.assertEqual(demo_out["rule_publish_receipt"]["version"], 2)
        self.assertNotEqual(
            demo_out["first_run"]["config_hash"],
            demo_out["second_run_post_invalidation"]["config_hash"],
        )
        self.assertTrue(self.export_path.is_file())

        deg_out = self.pipeline.run_degraded_scenario()
        self.assertEqual(deg_out["scenario"], "degraded")
        statuses = {o["request_id"] if "request_id" in o else o["parsed_request"]["request_id"]: o["status"] for o in deg_out["request_outcomes"]}
        self.assertEqual(statuses["REQ-CLEAN-01"], "OK")
        self.assertEqual(statuses["REQ-FULLWIDTH-02"], "OK")
        self.assertEqual(statuses["REQ-SENTINEL-03"], "REJECTED_SPEC")
        self.assertEqual(statuses["REQ-OOD-04"], "REJECTED_SPEC")

    def test_http_api_routes_and_conflict_status(self) -> None:
        app = PrepregHttpApplication(self.pipeline)
        code_h, health = app.handle_get("/healthz")
        self.assertEqual(code_h, 200)
        self.assertEqual(health["rule_version"], 1)

        code_r, routes = app.handle_get("/routes")
        self.assertEqual(code_r, 200)
        self.assertGreaterEqual(len(routes["routes"]), 10)

        code_exec, exec_out = app.handle_post(
            "/api/pipeline/execute",
            {
                "request": {
                    "request_id": "REQ-HTTP-01",
                    "raw_query": "T700 38% 150C autoclave",
                    "station_code": "001",
                    "required_rolls": 5,
                },
                "as_of_utc": "2026-12-06T00:00:00Z",
            },
        )
        self.assertEqual(code_exec, 200)
        self.assertEqual(exec_out["quota_summary"]["total_allocated_rolls"], 5)

        code_pub, pub_out = app.handle_post(
            "/api/rules/publish",
            {
                "expected_version": 1,
                "rule_id": "THAW-AERO-2026-Q4",
                "max_thaw_hours": 144.0,
                "min_freezer_c": -24.0,
                "max_freezer_c": -15.0,
                "max_excursion_minutes": 30.0,
                "ood_energy_threshold": 2.35,
                "ips_propensity_floor": 0.15,
                "temperature_tau": 1.25,
            },
        )
        self.assertEqual(code_pub, 200)
        self.assertEqual(pub_out["version"], 2)

        code_conflict, err_out = app.handle_post(
            "/api/rules/publish",
            {
                "expected_version": 1,
                "rule_id": "THAW-AERO-2026-Q4",
                "max_thaw_hours": 180.0,
                "min_freezer_c": -24.0,
                "max_freezer_c": -15.0,
                "max_excursion_minutes": 40.0,
                "ood_energy_threshold": 2.35,
                "ips_propensity_floor": 0.15,
                "temperature_tau": 1.25,
            },
        )
        self.assertEqual(code_conflict, 409)
        self.assertEqual(err_out["error"], "stale_rule_version")

    def test_cli_search_and_eval_commands(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db-path",
                    str(self.db_path),
                    "search",
                    "--query",
                    "T800 35% 180C autoclave",
                    "--station",
                    "007",
                    "--rolls",
                    "4",
                ]
            )
            rc_eval = cli_main(["--db-path", str(self.db_path), "eval"])
        self.assertEqual(rc, 0)
        self.assertEqual(rc_eval, 0)
        self.assertIn("REQ-CLI-01", buf.getvalue())

    def test_rule_publish_invalidation_persists_across_pipeline_reload(self) -> None:
        active_v1 = self.pipeline.rule_registry.get_active_rule()
        self.pipeline.rule_registry.rollback_rule(
            target_version=1, expected_version=int(active_v1["version"])
        )
        self.pipeline.close()

        reopened = PrepregPipeline(db_path=self.db_path, export_path=self.export_path)
        try:
            active_v2 = reopened.rule_registry.get_active_rule()
            self.assertEqual(active_v2["version"], 2)
            with self.assertRaises(StaleRuleVersionError):
                reopened.rule_registry.rollback_rule(target_version=1, expected_version=1)
        finally:
            reopened.close()

    def test_http_ledger_export_and_eval_endpoints(self) -> None:
        app = PrepregHttpApplication(self.pipeline)
        app.handle_post(
            "/api/pipeline/execute",
            {
                "request_id": "REQ-HTTP-02",
                "raw_query": "T800 35% 180C autoclave",
                "required_rolls": 3,
            },
        )
        code_exp, exp_out = app.handle_post(
            "/api/ledger/export", {"export_path": str(self.export_path)}
        )
        self.assertEqual(code_exp, 200)
        self.assertTrue(exp_out["chain_valid"])
        exported = json.loads(self.export_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["summary"]["record_count"], exp_out["record_count"])

        code_ev, ev_out = app.handle_post(
            "/api/eval/run",
            {
                "k": 3,
                "queries": [
                    {
                        "query_id": "Q1",
                        "ranked_lot_codes": ["LOT-0081-T800"],
                        "relevant_lot_grades": {"LOT-0081-T800": 3.0},
                    }
                ],
            },
        )
        self.assertEqual(code_ev, 200)
        self.assertAlmostEqual(ev_out["macro_ndcg_at_k"], 1.0)


if __name__ == "__main__":
    unittest.main()
