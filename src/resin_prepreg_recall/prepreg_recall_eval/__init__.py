"""Public exports for offline prepreg recall and ban-gate evaluation."""

from .contracts import BenchmarkEvalReport, EvalQueryCase, QueryEvalMetrics
from .service import PrepregRecallEvalService, compute_dcg_at_k, compute_idcg_at_k

__all__ = [
    "BenchmarkEvalReport",
    "EvalQueryCase",
    "PrepregRecallEvalService",
    "QueryEvalMetrics",
    "compute_dcg_at_k",
    "compute_idcg_at_k",
]
