"""Public exports for IPS debiasing, shifted LogSumExp, and OOD screening."""

from .contracts import (
    CalibratedCandidateScore,
    CandidateScoreInput,
    ScoringBatchResult,
    ScoringPolicyConfig,
)
from .service import (
    ResinIpsScorerService,
    compute_ece,
    compute_helmholtz_free_energy,
    decimal_logsumexp_reference,
    shifted_logsumexp,
)

__all__ = [
    "CalibratedCandidateScore",
    "CandidateScoreInput",
    "ResinIpsScorerService",
    "ScoringBatchResult",
    "ScoringPolicyConfig",
    "compute_ece",
    "compute_helmholtz_free_energy",
    "decimal_logsumexp_reference",
    "shifted_logsumexp",
]
