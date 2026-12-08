"""Unit tests for prepreg_recall_eval."""

from __future__ import annotations

import unittest

from resin_prepreg_recall.prepreg_recall_eval import EvalQueryCase, PrepregRecallEvalService


class TestPrepregRecallEval(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = PrepregRecallEvalService()

    def test_exact_retrieval_metrics_and_ndcg(self) -> None:
        case = EvalQueryCase(
            query_id="Q-PERFECT",
            ranked_lot_codes=("L1", "L2", "L3"),
            relevant_lot_grades={"L1": 3.0, "L2": 2.0},
            predicted_blocked_lots=("B1",),
            actual_blocked_lots=("B1",),
        )
        m = self.svc.evaluate_query(case, k=3)
        self.assertEqual(m.status_code, "EVAL_OK")
        self.assertAlmostEqual(m.recall_at_k, 1.0)
        self.assertAlmostEqual(m.ndcg_at_k, 1.0)
        self.assertAlmostEqual(m.mrr, 1.0)

    def test_empty_hits_and_all_negative_safe(self) -> None:
        cases = [
            EvalQueryCase(
                query_id="Q-EMPTY-HITS",
                ranked_lot_codes=(),
                relevant_lot_grades={"L1": 2.0},
                predicted_blocked_lots=(),
                actual_blocked_lots=(),
            ),
            EvalQueryCase(
                query_id="Q-ZERO-POS",
                ranked_lot_codes=("L1", "L2"),
                relevant_lot_grades={},
                predicted_blocked_lots=("L1",),
                actual_blocked_lots=(),
            ),
            EvalQueryCase(
                query_id="Q-EMPTY-BOTH",
                ranked_lot_codes=(),
                relevant_lot_grades={},
                predicted_blocked_lots=(),
                actual_blocked_lots=(),
            ),
        ]
        report = self.svc.evaluate_benchmark(cases, k=5)
        self.assertEqual(report.empty_hits_count, 1)
        self.assertEqual(report.no_relevant_gt_count, 1)
        self.assertEqual(report.empty_both_count, 1)
        self.assertEqual(report.all_negative_gate_slices, 3)
        self.assertEqual(report.gate_f1, 0.0)
        self.assertEqual(report.gate_status, "ALL_NEGATIVE_FALSE_ALARMS")

    def test_empty_benchmark_returns_zero_safe_summary(self) -> None:
        report = self.svc.evaluate_benchmark([], k=5)
        self.assertEqual(report.total_queries, 0)
        self.assertEqual(report.gate_status, "EMPTY_BENCHMARK")
        self.assertEqual(report.macro_ndcg_at_k, 0.0)

    def test_duplicate_ranked_codes_deduplicated_before_scoring(self) -> None:
        case = EvalQueryCase(
            query_id="Q-DUP",
            ranked_lot_codes=("L1", "L1", "L2"),
            relevant_lot_grades={"L1": 2.0, "L2": 2.0},
        )
        m = self.svc.evaluate_query(case, k=2)
        self.assertEqual(m.hit_count, 2)
        self.assertAlmostEqual(m.recall_at_k, 1.0)
        self.assertAlmostEqual(m.precision_at_k, 1.0)

    def test_gate_precision_recall_f1_calculation(self) -> None:
        cases = [
            EvalQueryCase(
                query_id="Q-GATE",
                ranked_lot_codes=("L1",),
                relevant_lot_grades={"L1": 1.0},
                predicted_blocked_lots=("B1", "B2"),
                actual_blocked_lots=("B1", "B3"),
            )
        ]
        report = self.svc.evaluate_benchmark(cases, k=5)
        self.assertEqual(report.gate_status, "GATE_EVAL_OK")
        self.assertAlmostEqual(report.gate_precision, 0.5)
        self.assertAlmostEqual(report.gate_recall, 0.5)
        self.assertAlmostEqual(report.gate_f1, 0.5)

    def test_non_positive_k_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.evaluate_benchmark([], k=0)


if __name__ == "__main__":
    unittest.main()
