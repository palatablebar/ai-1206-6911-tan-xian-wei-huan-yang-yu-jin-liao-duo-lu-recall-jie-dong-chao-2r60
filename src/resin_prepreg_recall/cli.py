"""Structured CLI entrypoint for carbon fiber epoxy prepreg recall and thaw gating."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .http_api import make_http_server
from .pipeline import PrepregPipeline
from .thaw_rule_registry import ThawRulePublishInput


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resin-prepreg-recall",
        description="Carbon fiber epoxy prepreg multi-channel recall and thaw-expiry gating CLI",
    )
    parser.add_argument(
        "--db-path",
        default=os.environ.get("PREPREG_DB_PATH", ":memory:"),
        help="SQLite WAL database path (default: PREPREG_DB_PATH or :memory:)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run baseline recall, gate, IPS calibration, rule publish, and export")
    sub.add_parser("degraded", help="Run dirty-data isolation, boundary expiry, OOD, and eval guards")

    search_p = sub.add_parser("search", help="Execute a single craftsperson prepreg query")
    search_p.add_argument("--request-id", default="REQ-CLI-01")
    search_p.add_argument("--query", default="T800S 环氧预浸料 树脂35% 180℃ 热压罐")
    search_p.add_argument("--modulus", default=None)
    search_p.add_argument("--resin-pct", default=None)
    search_p.add_argument("--cure-temp", default=None)
    search_p.add_argument("--process", default="autoclave")
    search_p.add_argument("--station", default="007")
    search_p.add_argument("--rolls", type=int, default=8)
    search_p.add_argument("--as-of", default="2026-12-06T00:00:00Z")

    pub_p = sub.add_parser("publish-rule", help="Publish a new thaw/cold-chain rule version")
    pub_p.add_argument("--expected-version", type=int, required=True)
    pub_p.add_argument("--rule-id", default="THAW-AERO-2026-Q4")
    pub_p.add_argument("--max-thaw-hours", type=float, default=144.0)
    pub_p.add_argument("--min-freezer-c", type=float, default=-24.0)
    pub_p.add_argument("--max-freezer-c", type=float, default=-15.0)
    pub_p.add_argument("--max-excursion-minutes", type=float, default=30.0)
    pub_p.add_argument("--ood-threshold", type=float, default=2.35)
    pub_p.add_argument("--ips-floor", type=float, default=0.15)
    pub_p.add_argument("--tau", type=float, default=1.20)
    pub_p.add_argument("--notes", default="CLI policy update")

    eval_p = sub.add_parser("eval", help="Run offline Recall@K / NDCG@K / MRR benchmark")
    eval_p.add_argument("--input", default=None, help="Path to evaluation JSON file")

    issue_p = sub.add_parser(
        "issue-order", help="Generate multi-station issue order with substitute and shortage arbitration"
    )
    issue_p.add_argument("--input", required=True, help="Path to issue-order request JSON file")
    issue_p.add_argument("--as-of", default="2026-12-06T00:00:00Z")
    issue_p.add_argument("--modulus-tolerance", type=float, default=60.0)
    issue_p.add_argument("--resin-tolerance", type=float, default=4.0)
    issue_p.add_argument("--cure-temp-tolerance", type=float, default=15.0)

    serve_p = sub.add_parser("serve", help="Start pure-stdlib HTTP JSON API server")
    serve_p.add_argument("--host", default=os.environ.get("PREPREG_API_HOST", "0.0.0.0"))
    serve_p.add_argument("--port", type=int, default=int(os.environ.get("PREPREG_API_PORT", "8000")))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    pipeline = PrepregPipeline(db_path=args.db_path)

    try:
        if args.command == "demo":
            result = pipeline.run_demo()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "degraded":
            result = pipeline.run_degraded_scenario()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "search":
            req_payload = {
                "request_id": args.request_id,
                "raw_query": args.query,
                "fiber_modulus": args.modulus,
                "resin_content": args.resin_pct,
                "cure_temp": args.cure_temp,
                "layup_process": args.process,
                "station_code": args.station,
                "required_rolls": args.rolls,
            }
            result = pipeline.execute_request(req_payload, as_of_utc=args.as_of)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "publish-rule":
            receipt = pipeline.rule_registry.publish_rule(
                ThawRulePublishInput(
                    rule_id=args.rule_id,
                    max_thaw_hours=args.max_thaw_hours,
                    min_freezer_c=args.min_freezer_c,
                    max_freezer_c=args.max_freezer_c,
                    max_excursion_minutes=args.max_excursion_minutes,
                    ood_energy_threshold=args.ood_threshold,
                    ips_propensity_floor=args.ips_floor,
                    temperature_tau=args.tau,
                    published_by="cli_operator",
                    notes=args.notes,
                ),
                expected_version=args.expected_version,
            )
            print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "eval":
            target = (
                Path(args.input)
                if args.input
                else (pipeline.sample_dir / "eval_queries_dirty.json")
            )
            report = pipeline.run_eval_file(target)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "issue-order":
            with Path(args.input).open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
            payload.setdefault("dispatch_policy", {})
            payload["dispatch_policy"].setdefault(
                "modulus_tolerance_gpa", args.modulus_tolerance
            )
            payload["dispatch_policy"].setdefault("resin_tolerance_pct", args.resin_tolerance)
            payload["dispatch_policy"].setdefault(
                "cure_temp_tolerance_c", args.cure_temp_tolerance
            )
            result = pipeline.generate_issue_order(payload, as_of_utc=args.as_of)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "serve":
            server = make_http_server(pipeline, host=args.host, port=args.port)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
            return 0
    finally:
        pipeline.close()

    return 1


if __name__ == "__main__":
    sys.exit(main())
