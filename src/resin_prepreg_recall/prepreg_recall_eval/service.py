"""Offline Recall@K, NDCG@K, MRR, and ban-gate evaluation with empty/all-negative guards."""

from __future__ import annotations

import math

from .contracts import BenchmarkEvalReport, EvalQueryCase, QueryEvalMetrics


def compute_dcg_at_k(ranked_codes: tuple[str, ...], grades: dict[str, float], k: int) -> float:
    """Compute Discounted Cumulative Gain at rank cutoff k using exponential gains."""
    dcg = 0.0
    for idx, code in enumerate(ranked_codes[:k]):
        rel = grades.get(code, 0.0)
        if rel > 0.0:
            dcg += ((2.0 ** rel) - 1.0) / math.log2(idx + 2.0)
    return dcg


def compute_idcg_at_k(grades: dict[str, float], k: int) -> float:
    """Compute Ideal DCG at cutoff k across sorted positive relevance grades."""
    positives = sorted((val for val in grades.values() if val > 0.0), reverse=True)
    idcg = 0.0
    for idx, rel in enumerate(positives[:k]):
        idcg += ((2.0 ** rel) - 1.0) / math.log2(idx + 2.0)
    return idcg


class PrepregRecallEvalService:
    """Evaluates retrieval ranking and thaw-ban classification safely across degenerate slices."""

    def evaluate_query(self, case: EvalQueryCase, k: int) -> QueryEvalMetrics:
        if k <= 0:
            raise ValueError("k must be positive")
        positives = {code: rel for code, rel in case.relevant_lot_grades.items() if rel > 0.0}
        # Deduplicate ranked codes preserving first-appearance order.
        dedup_ranked = tuple(dict.fromkeys(case.ranked_lot_codes))
        top_k = dedup_ranked[:k]

        if not dedup_ranked and not positives:
            return QueryEvalMetrics(
                query_id=case.query_id,
                status_code="EMPTY_BOTH",
                recall_at_k=0.0,
                precision_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
                hit_count=0,
                relevant_count=0,
            )

        if not positives:
            return QueryEvalMetrics(
                query_id=case.query_id,
                status_code="NO_RELEVANT_GT",
                recall_at_k=0.0,
                precision_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
                hit_count=0,
                relevant_count=0,
            )

        if not dedup_ranked:
            return QueryEvalMetrics(
                query_id=case.query_id,
                status_code="EMPTY_HITS",
                recall_at_k=0.0,
                precision_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
                hit_count=0,
                relevant_count=len(positives),
            )

        hits = [code for code in top_k if code in positives]
        hit_count = len(hits)
        recall_k = hit_count / float(len(positives))
        precision_k = hit_count / float(len(top_k))

        dcg = compute_dcg_at_k(dedup_ranked, positives, k)
        idcg = compute_idcg_at_k(positives, k)
        ndcg_k = (dcg / idcg) if idcg > 0.0 else 0.0

        mrr = 0.0
        for idx, code in enumerate(dedup_ranked, start=1):
            if code in positives:
                mrr = 1.0 / float(idx)
                break

        return QueryEvalMetrics(
            query_id=case.query_id,
            status_code="EVAL_OK",
            recall_at_k=recall_k,
            precision_at_k=precision_k,
            ndcg_at_k=ndcg_k,
            mrr=mrr,
            hit_count=hit_count,
            relevant_count=len(positives),
        )

    def evaluate_benchmark(self, cases: list[EvalQueryCase], k: int = 5) -> BenchmarkEvalReport:
        """Aggregate query retrieval metrics and gate F1 without division-by-zero failures."""
        if k <= 0:
            raise ValueError("k must be positive")
        if not cases:
            return BenchmarkEvalReport(
                k=k,
                total_queries=0,
                evaluated_queries=0,
                empty_hits_count=0,
                no_relevant_gt_count=0,
                empty_both_count=0,
                all_negative_gate_slices=0,
                macro_recall_at_k=0.0,
                macro_precision_at_k=0.0,
                macro_ndcg_at_k=0.0,
                macro_mrr=0.0,
                gate_precision=0.0,
                gate_recall=0.0,
                gate_f1=0.0,
                gate_status="EMPTY_BENCHMARK",
                per_query=(),
            )

        per_query: list[QueryEvalMetrics] = []
        empty_hits = 0
        no_rel_gt = 0
        empty_both = 0
        all_neg_slices = 0

        tp = 0
        fp = 0
        fn = 0

        for case in cases:
            metrics = self.evaluate_query(case, k=k)
            per_query.append(metrics)
            if metrics.status_code == "EMPTY_HITS":
                empty_hits += 1
            elif metrics.status_code == "NO_RELEVANT_GT":
                no_rel_gt += 1
            elif metrics.status_code == "EMPTY_BOTH":
                empty_both += 1

            pred_set = set(case.predicted_blocked_lots)
            actual_set = set(case.actual_blocked_lots)
            if not actual_set:
                all_neg_slices += 1
            tp += len(pred_set & actual_set)
            fp += len(pred_set - actual_set)
            fn += len(actual_set - pred_set)

        # Queries with ground-truth positives (including EMPTY_HITS) enter retrieval macro denominator;
        # NO_RELEVANT_GT / EMPTY_BOTH are excluded from positive-denominator dilution and counted separately.
        denominator_items = [
            m for m in per_query if m.status_code in {"EVAL_OK", "EMPTY_HITS"}
        ]
        denom = len(denominator_items)
        if denom > 0:
            macro_recall = sum(m.recall_at_k for m in denominator_items) / float(denom)
            macro_prec = sum(m.precision_at_k for m in denominator_items) / float(denom)
            macro_ndcg = sum(m.ndcg_at_k for m in denominator_items) / float(denom)
            macro_mrr = sum(m.mrr for m in denominator_items) / float(denom)
        else:
            macro_recall = 0.0
            macro_prec = 0.0
            macro_ndcg = 0.0
            macro_mrr = 0.0

        gate_prec = (tp / float(tp + fp)) if (tp + fp) > 0 else 0.0
        gate_rec = (tp / float(tp + fn)) if (tp + fn) > 0 else 0.0
        gate_f1 = (
            (2.0 * gate_prec * gate_rec) / (gate_prec + gate_rec)
            if (gate_prec + gate_rec) > 0.0
            else 0.0
        )

        if (tp + fn) == 0 and fp == 0:
            gate_status = "ALL_NEGATIVE_NO_BAN_EXPECTED"
        elif (tp + fn) == 0 and fp > 0:
            gate_status = "ALL_NEGATIVE_FALSE_ALARMS"
        else:
            gate_status = "GATE_EVAL_OK"

        return BenchmarkEvalReport(
            k=k,
            total_queries=len(cases),
            evaluated_queries=denom,
            empty_hits_count=empty_hits,
            no_relevant_gt_count=no_rel_gt,
            empty_both_count=empty_both,
            all_negative_gate_slices=all_neg_slices,
            macro_recall_at_k=macro_recall,
            macro_precision_at_k=macro_prec,
            macro_ndcg_at_k=macro_ndcg,
            macro_mrr=macro_mrr,
            gate_precision=gate_prec,
            gate_recall=gate_rec,
            gate_f1=gate_f1,
            gate_status=gate_status,
            per_query=tuple(per_query),
        )
