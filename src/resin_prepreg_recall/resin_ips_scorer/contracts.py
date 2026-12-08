"""Data contracts for IPS propensity debiasing, shifted LogSumExp, and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ScoringPolicyConfig:
    """Calibration and OOD thresholds synchronized with the active rule config_hash."""

    version: int
    config_hash: str
    ips_propensity_floor: float = 0.15
    temperature_tau: float = 1.25
    ood_energy_threshold: float = 2.35


@dataclass(frozen=True)
class CandidateScoreInput:
    """Recall candidate feature payload entering IPS debiasing and calibration."""

    lot_code: str
    rrf_score: float
    calibrated_blend: float
    historical_exposure_pos: int
    historical_click_rate: float
    remaining_thaw_hours: float
    modulus_gpa: float
    resin_content_pct: float
    cure_temp_c: float
    areal_weight_gsm: float
    valid_mask: bool = True
    raw_logit_override: float | None = None


@dataclass(frozen=True)
class CalibratedCandidateScore:
    """Debiased, probability-calibrated, and OOD-screened score for a prepreg lot."""

    lot_code: str
    raw_logit: float
    ips_propensity: float
    ips_weight: float
    debiased_logit: float
    calibrated_prob: float
    free_energy: float
    is_ood: bool
    ood_reason: str
    rank_order: int
    config_hash: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "lot_code": self.lot_code,
            "raw_logit": round(self.raw_logit, 6),
            "ips_propensity": round(self.ips_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "debiased_logit": round(self.debiased_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "free_energy": round(self.free_energy, 6),
            "is_ood": self.is_ood,
            "ood_reason": self.ood_reason,
            "rank_order": self.rank_order,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class ScoringBatchResult:
    """Batch output separating calibrated in-distribution lots from OOD rejections."""

    request_id: str
    admitted: tuple[CalibratedCandidateScore, ...]
    rejected_ood: tuple[CalibratedCandidateScore, ...]
    logsumexp_value: float
    config_hash: str
    cache_epoch: int
    diagnostics: dict[str, float] = field(default_factory=dict)
