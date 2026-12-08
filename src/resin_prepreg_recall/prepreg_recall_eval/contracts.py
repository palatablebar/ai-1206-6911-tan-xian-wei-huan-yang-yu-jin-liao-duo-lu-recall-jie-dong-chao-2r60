"""Data contracts for offline prepreg retrieval and ban-gate evaluation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline evaluation query with graded lot relevance and ban ground truth."""

    query_id: str
    ranked_lot_codes: tuple[str, ...]
    relevant_lot_grades: dict[str, float]
    predicted_blocked_lots: tuple[str, ...] = ()
    actual_blocked_lots: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "EvalQueryCase":
        grades = {
            str(k): float(v)
            for k, v in dict(raw.get("relevant_lot_grades") or {}).items()
            if float(v) > 0.0
        }
        return cls(
            query_id=str(raw["query_id"]),
            ranked_lot_codes=tuple(str(x) for x in (raw.get("ranked_lot_codes") or ())),
            relevant_lot_grades=grades,
            predicted_blocked_lots=tuple(
                str(x) for x in (raw.get("predicted_blocked_lots") or ())
            ),
            actual_blocked_lots=tuple(
                str(x) for x in (raw.get("actual_blocked_lots") or ())
            ),
        )


@dataclass(frozen=True)
class QueryEvalMetrics:
    """Per-query Recall@K, Precision@K, NDCG@K, MRR, and empty-set status code."""

    query_id: str
    status_code: str
    recall_at_k: float
    precision_at_k: float
    ndcg_at_k: float
    mrr: float
    hit_count: int
    relevant_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "recall_at_k": round(self.recall_at_k, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
        }


@dataclass(frozen=True)
class BenchmarkEvalReport:
    """Aggregated offline benchmark report with zero-division and empty-bucket accounting."""

    k: int
    total_queries: int
    evaluated_queries: int
    empty_hits_count: int
    no_relevant_gt_count: int
    empty_both_count: int
    all_negative_gate_slices: int
    macro_recall_at_k: float
    macro_precision_at_k: float
    macro_ndcg_at_k: float
    macro_mrr: float
    gate_precision: float
    gate_recall: float
    gate_f1: float
    gate_status: str
    per_query: tuple[QueryEvalMetrics, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "empty_hits_count": self.empty_hits_count,
            "no_relevant_gt_count": self.no_relevant_gt_count,
            "empty_both_count": self.empty_both_count,
            "all_negative_gate_slices": self.all_negative_gate_slices,
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_precision_at_k": round(self.macro_precision_at_k, 6),
            "macro_ndcg_at_k": round(self.macro_ndcg_at_k, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "gate_precision": round(self.gate_precision, 6),
            "gate_recall": round(self.gate_recall, 6),
            "gate_f1": round(self.gate_f1, 6),
            "gate_status": self.gate_status,
            "per_query": [q.to_dict() for q in self.per_query],
        }
