"""Bounded IPS position debiasing, shifted LogSumExp calibration, and Helmholtz OOD rejection."""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal, localcontext

from .contracts import (
    CalibratedCandidateScore,
    CandidateScoreInput,
    ScoringBatchResult,
    ScoringPolicyConfig,
)

# Prototype in-distribution prepreg clusters: (modulus_gpa, resin_pct, cure_temp_c, gsm)
_PREPREG_CLUSTERS: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    ("T300-120C", (230.0, 40.0, 120.0, 198.0)),
    ("T700-150C", (235.0, 38.0, 150.0, 200.0)),
    ("T800-180C", (294.0, 35.0, 180.0, 194.0)),
    ("M40J-180C", (377.0, 33.0, 180.0, 150.0)),
)
_CLUSTER_SCALES: tuple[float, float, float, float] = (45.0, 5.0, 25.0, 60.0)


def shifted_logsumexp(logits: list[float], temperature: float = 1.0) -> tuple[float, list[float]]:
    """Compute overflow-safe shifted LogSumExp and normalized probabilities."""
    if not logits:
        return 0.0, []
    if temperature <= 0.0:
        raise ValueError("temperature must be positive")
    scaled = [float(x) / temperature for x in logits]
    max_val = max(scaled)
    exp_terms = [math.exp(s - max_val) for s in scaled]
    sum_exp = sum(exp_terms)
    lse = max_val + math.log(sum_exp)
    probs = [math.exp(s - lse) for s in scaled]
    return lse, probs


def decimal_logsumexp_reference(
    logits: list[float], temperature: float = 1.0, precision: int = 80
) -> tuple[float, list[float]]:
    """High-precision Decimal reference oracle for shifted LogSumExp parity checks."""
    if not logits:
        return 0.0, []
    with localcontext() as ctx:
        ctx.prec = precision
        tau = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / tau for x in logits]
        max_val = max(scaled)
        exp_terms = [(s - max_val).exp() for s in scaled]
        sum_exp = sum(exp_terms)
        lse = max_val + sum_exp.ln()
        probs = [float((s - lse).exp()) for s in scaled]
        return float(lse), probs


def compute_ece(
    probabilities: list[float], labels: list[int], num_bins: int = 10
) -> float:
    """Compute Expected Calibration Error (ECE) over equal-width confidence bins."""
    if not probabilities or len(probabilities) != len(labels):
        return 0.0
    n = len(probabilities)
    ece = 0.0
    for b in range(num_bins):
        low = b / float(num_bins)
        high = (b + 1) / float(num_bins)
        in_bin = [
            (p, y)
            for p, y in zip(probabilities, labels)
            if (low <= p < high) or (b == num_bins - 1 and math.isclose(p, 1.0))
        ]
        if not in_bin:
            continue
        avg_conf = sum(p for p, _ in in_bin) / float(len(in_bin))
        avg_acc = sum(y for _, y in in_bin) / float(len(in_bin))
        ece += (len(in_bin) / float(n)) * abs(avg_acc - avg_conf)
    return ece


def compute_helmholtz_free_energy(
    modulus_gpa: float,
    resin_content_pct: float,
    cure_temp_c: float,
    areal_weight_gsm: float,
    temperature: float = 1.25,
) -> tuple[float, str]:
    """Compute Helmholtz free energy E(x) = -T * LogSumExp(cluster_logits / T)."""
    values = (modulus_gpa, resin_content_pct, cure_temp_c, areal_weight_gsm)
    if any(not math.isfinite(v) for v in values):
        return 999.0, "OOD_NON_FINITE_FEATURE"

    cluster_logits: list[float] = []
    for _, center in _PREPREG_CLUSTERS:
        sq_dist = sum(
            ((val - mu) / scale) ** 2
            for val, mu, scale in zip(values, center, _CLUSTER_SCALES)
        )
        cluster_logits.append(-0.5 * sq_dist)

    lse, _ = shifted_logsumexp(cluster_logits, temperature=temperature)
    free_energy = -temperature * lse
    return free_energy, ""


class ResinIpsScorerService:
    """Scores gated prepreg candidates with IPS debiasing, calibration, and OOD screening."""

    def __init__(self, policy: ScoringPolicyConfig | None = None) -> None:
        self._policy = policy or ScoringPolicyConfig(version=1, config_hash="default-v1")
        self._cache_epoch = 1
        self._feature_cache: dict[str, dict[str, object]] = {}

    @property
    def active_config_hash(self) -> str:
        return self._policy.config_hash

    @property
    def cache_epoch(self) -> int:
        return self._cache_epoch

    @property
    def cache_size(self) -> int:
        return len(self._feature_cache)

    def invalidate_cache(
        self, new_config_hash: str, new_epoch: int, rule_payload: dict[str, object] | None = None
    ) -> int:
        """Clear cached IPS/OOD computations when upstream policy config_hash changes."""
        cleared = len(self._feature_cache)
        self._feature_cache.clear()
        if rule_payload is not None:
            self._policy = ScoringPolicyConfig(
                version=int(rule_payload.get("version", self._policy.version)),
                config_hash=new_config_hash,
                ips_propensity_floor=float(
                    rule_payload.get("ips_propensity_floor", self._policy.ips_propensity_floor)
                ),
                temperature_tau=float(
                    rule_payload.get("temperature_tau", self._policy.temperature_tau)
                ),
                ood_energy_threshold=float(
                    rule_payload.get("ood_energy_threshold", self._policy.ood_energy_threshold)
                ),
            )
        else:
            self._policy = ScoringPolicyConfig(
                version=self._policy.version,
                config_hash=new_config_hash,
                ips_propensity_floor=self._policy.ips_propensity_floor,
                temperature_tau=self._policy.temperature_tau,
                ood_energy_threshold=self._policy.ood_energy_threshold,
            )
        self._cache_epoch = new_epoch
        return cleared

    def compute_position_propensity(self, exposure_pos: int) -> tuple[float, float]:
        """Compute bounded examination propensity p(pos) and clipped IPS weight."""
        pos = max(1, int(exposure_pos))
        raw_propensity = 1.0 / (float(pos) ** 0.72)
        bounded = max(self._policy.ips_propensity_floor, min(1.0, raw_propensity))
        ips_weight = 1.0 / bounded
        return bounded, ips_weight

    def score_batch(
        self, request_id: str, candidates: list[CandidateScoreInput]
    ) -> ScoringBatchResult:
        """Debias, screen OOD candidates, and compute masked temperature-scaled probabilities."""
        if not candidates:
            return ScoringBatchResult(
                request_id=request_id,
                admitted=(),
                rejected_ood=(),
                logsumexp_value=0.0,
                config_hash=self._policy.config_hash,
                cache_epoch=self._cache_epoch,
            )

        intermediate: list[dict[str, object]] = []
        for item in candidates:
            if not item.valid_mask:
                continue
            cache_key = self._cache_key(item)
            cached = self._feature_cache.get(cache_key)
            if cached is not None:
                entry = dict(cached)
                entry["cache_hit"] = True
            else:
                entry = self._evaluate_candidate_features(item)
                self._feature_cache[cache_key] = dict(entry)
                entry["cache_hit"] = False
            intermediate.append(entry)

        in_dist = [entry for entry in intermediate if not entry["is_ood"]]
        ood_entries = [entry for entry in intermediate if entry["is_ood"]]

        logits = [float(entry["debiased_logit"]) for entry in in_dist]
        lse_val, probs = shifted_logsumexp(logits, temperature=self._policy.temperature_tau)

        admitted_scored: list[CalibratedCandidateScore] = []
        for entry, prob in zip(in_dist, probs):
            admitted_scored.append(
                CalibratedCandidateScore(
                    lot_code=str(entry["lot_code"]),
                    raw_logit=float(entry["raw_logit"]),
                    ips_propensity=float(entry["ips_propensity"]),
                    ips_weight=float(entry["ips_weight"]),
                    debiased_logit=float(entry["debiased_logit"]),
                    calibrated_prob=prob,
                    free_energy=float(entry["free_energy"]),
                    is_ood=False,
                    ood_reason="",
                    rank_order=0,
                    config_hash=self._policy.config_hash,
                    cache_hit=bool(entry["cache_hit"]),
                )
            )

        admitted_scored.sort(key=lambda c: (-c.debiased_logit, -c.calibrated_prob, c.lot_code))
        ranked_admitted = tuple(
            CalibratedCandidateScore(
                lot_code=c.lot_code,
                raw_logit=c.raw_logit,
                ips_propensity=c.ips_propensity,
                ips_weight=c.ips_weight,
                debiased_logit=c.debiased_logit,
                calibrated_prob=c.calibrated_prob,
                free_energy=c.free_energy,
                is_ood=c.is_ood,
                ood_reason=c.ood_reason,
                rank_order=idx,
                config_hash=c.config_hash,
                cache_hit=c.cache_hit,
            )
            for idx, c in enumerate(admitted_scored, start=1)
        )

        rejected = tuple(
            CalibratedCandidateScore(
                lot_code=str(entry["lot_code"]),
                raw_logit=float(entry["raw_logit"]),
                ips_propensity=float(entry["ips_propensity"]),
                ips_weight=float(entry["ips_weight"]),
                debiased_logit=float(entry["debiased_logit"]),
                calibrated_prob=0.0,
                free_energy=float(entry["free_energy"]),
                is_ood=True,
                ood_reason=str(entry["ood_reason"]),
                rank_order=0,
                config_hash=self._policy.config_hash,
                cache_hit=bool(entry["cache_hit"]),
            )
            for entry in sorted(ood_entries, key=lambda e: str(e["lot_code"]))
        )

        return ScoringBatchResult(
            request_id=request_id,
            admitted=ranked_admitted,
            rejected_ood=rejected,
            logsumexp_value=lse_val,
            config_hash=self._policy.config_hash,
            cache_epoch=self._cache_epoch,
            diagnostics={
                "admitted_count": float(len(ranked_admitted)),
                "ood_rejected_count": float(len(rejected)),
                "temperature_tau": self._policy.temperature_tau,
            },
        )

    def _evaluate_candidate_features(self, item: CandidateScoreInput) -> dict[str, object]:
        propensity, ips_weight = self.compute_position_propensity(item.historical_exposure_pos)
        if item.raw_logit_override is not None:
            raw_logit = float(item.raw_logit_override)
            debiased_logit = raw_logit
        else:
            thaw_bonus = min(1.0, max(0.0, item.remaining_thaw_hours) / 168.0)
            raw_logit = (
                2.8 * item.calibrated_blend
                + 12.0 * item.rrf_score
                + 0.45 * thaw_bonus
                + 1.6 * item.historical_click_rate
            )
            # Bounded log-IPS adjustment prevents popularity-position bias while preserving stability.
            ips_lift = math.log1p(ips_weight - 1.0) * (0.40 + item.historical_click_rate)
            debiased_logit = raw_logit + ips_lift

        free_energy, non_finite_reason = compute_helmholtz_free_energy(
            modulus_gpa=item.modulus_gpa,
            resin_content_pct=item.resin_content_pct,
            cure_temp_c=item.cure_temp_c,
            areal_weight_gsm=item.areal_weight_gsm,
            temperature=self._policy.temperature_tau,
        )
        is_ood = bool(non_finite_reason) or (free_energy > self._policy.ood_energy_threshold)
        ood_reason = non_finite_reason or ("OOD_FREE_ENERGY_EXCEEDED" if is_ood else "")
        return {
            "lot_code": item.lot_code,
            "raw_logit": raw_logit,
            "ips_propensity": propensity,
            "ips_weight": ips_weight,
            "debiased_logit": debiased_logit,
            "free_energy": free_energy,
            "is_ood": is_ood,
            "ood_reason": ood_reason,
        }

    def _cache_key(self, item: CandidateScoreInput) -> str:
        payload = {
            "lot": item.lot_code,
            "rrf": round(item.rrf_score, 8),
            "blend": round(item.calibrated_blend, 8),
            "pos": item.historical_exposure_pos,
            "ctr": round(item.historical_click_rate, 6),
            "rem": round(item.remaining_thaw_hours, 4),
            "gpa": item.modulus_gpa,
            "rc": item.resin_content_pct,
            "ct": item.cure_temp_c,
            "gsm": item.areal_weight_gsm,
            "ov": item.raw_logit_override,
            "cfg": self._policy.config_hash,
            "ep": self._cache_epoch,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
