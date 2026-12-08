"""Unit tests for resin_ips_scorer."""

from __future__ import annotations

import math
import unittest

from resin_prepreg_recall.resin_ips_scorer import (
    CandidateScoreInput,
    ResinIpsScorerService,
    ScoringPolicyConfig,
    compute_ece,
    compute_helmholtz_free_energy,
    decimal_logsumexp_reference,
    shifted_logsumexp,
)


class TestResinIpsScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ScoringPolicyConfig(
            version=1,
            config_hash="score-v1",
            ips_propensity_floor=0.15,
            temperature_tau=1.25,
            ood_energy_threshold=2.35,
        )
        self.scorer = ResinIpsScorerService(self.policy)

    def test_extreme_logits_parity_and_ood_reject(self) -> None:
        extreme = [500.0, 498.5, -500.0, 0.0]
        lse, probs = shifted_logsumexp(extreme, temperature=1.25)
        ref_lse, ref_probs = decimal_logsumexp_reference(extreme, temperature=1.25, precision=80)
        self.assertTrue(math.isfinite(lse))
        self.assertLess(abs(lse - ref_lse), 1e-9)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-9)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        # In-distribution T800-180C sample vs extreme OOD sample
        e_id, _ = compute_helmholtz_free_energy(294.0, 35.0, 180.0, 194.0, temperature=1.25)
        e_ood, _ = compute_helmholtz_free_energy(294.0, 92.0, 420.0, 980.0, temperature=1.25)
        self.assertLess(e_id, 2.35)
        self.assertGreater(e_ood, 2.35)

    def test_ood_candidate_rejected_before_softmax_admission(self) -> None:
        in_dist = CandidateScoreInput(
            lot_code="LOT-ID",
            rrf_score=0.025,
            calibrated_blend=0.80,
            historical_exposure_pos=2,
            historical_click_rate=0.40,
            remaining_thaw_hours=100.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
        )
        ood = CandidateScoreInput(
            lot_code="LOT-OOD",
            rrf_score=0.030,
            calibrated_blend=0.95,
            historical_exposure_pos=1,
            historical_click_rate=0.90,
            remaining_thaw_hours=120.0,
            modulus_gpa=294.0,
            resin_content_pct=92.0,
            cure_temp_c=420.0,
            areal_weight_gsm=980.0,
        )
        batch = self.scorer.score_batch("REQ-OOD", [in_dist, ood])
        self.assertEqual([c.lot_code for c in batch.admitted], ["LOT-ID"])
        self.assertEqual([c.lot_code for c in batch.rejected_ood], ["LOT-OOD"])
        self.assertEqual(batch.rejected_ood[0].ood_reason, "OOD_FREE_ENERGY_EXCEEDED")
        self.assertEqual(batch.rejected_ood[0].calibrated_prob, 0.0)

    def test_ips_debiasing_lifts_tail_position_candidate(self) -> None:
        front_lot = CandidateScoreInput(
            lot_code="LOT-FRONT",
            rrf_score=0.024,
            calibrated_blend=0.75,
            historical_exposure_pos=1,
            historical_click_rate=0.45,
            remaining_thaw_hours=80.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
        )
        tail_lot = CandidateScoreInput(
            lot_code="LOT-TAIL",
            rrf_score=0.024,
            calibrated_blend=0.75,
            historical_exposure_pos=12,
            historical_click_rate=0.45,
            remaining_thaw_hours=80.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
        )
        batch = self.scorer.score_batch("REQ-IPS", [front_lot, tail_lot])
        by_code = {c.lot_code: c for c in batch.admitted}
        self.assertGreater(by_code["LOT-TAIL"].ips_weight, by_code["LOT-FRONT"].ips_weight)
        self.assertGreater(by_code["LOT-TAIL"].debiased_logit, by_code["LOT-FRONT"].debiased_logit)
        self.assertEqual(batch.admitted[0].lot_code, "LOT-TAIL")

    def test_masked_invalid_slots_do_not_contaminate_batch(self) -> None:
        valid_a = CandidateScoreInput(
            lot_code="LOT-A",
            rrf_score=0.022,
            calibrated_blend=0.70,
            historical_exposure_pos=3,
            historical_click_rate=0.35,
            remaining_thaw_hours=90.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
            valid_mask=True,
        )
        masked_pad = CandidateScoreInput(
            lot_code="PAD-SLOT",
            rrf_score=0.0,
            calibrated_blend=0.0,
            historical_exposure_pos=1,
            historical_click_rate=0.0,
            remaining_thaw_hours=0.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
            valid_mask=False,
            raw_logit_override=500.0,
        )
        single = self.scorer.score_batch("REQ-S", [valid_a])
        padded = self.scorer.score_batch("REQ-P", [valid_a, masked_pad])
        self.assertEqual(len(padded.admitted), 1)
        self.assertAlmostEqual(
            single.admitted[0].calibrated_prob, padded.admitted[0].calibrated_prob, places=12
        )

    def test_temperature_scaling_reduces_ece(self) -> None:
        raw_logits = [2.8, 2.7, 2.6, 2.5, -2.5, -2.6, -2.7, -2.8]
        labels = [1, 1, 1, 0, 0, 0, 0, 1]
        _, uncal = shifted_logsumexp(raw_logits, temperature=0.20)
        _, cal = shifted_logsumexp(raw_logits, temperature=2.40)
        uncal_bin = [1.0 / (1.0 + math.exp(-z / 0.20)) for z in raw_logits]
        cal_bin = [1.0 / (1.0 + math.exp(-z / 2.40)) for z in raw_logits]
        self.assertGreater(len(uncal), 0)
        self.assertGreater(len(cal), 0)
        self.assertLess(compute_ece(cal_bin, labels), compute_ece(uncal_bin, labels))

    def test_cache_invalidation_updates_config_hash(self) -> None:
        item = CandidateScoreInput(
            lot_code="LOT-C",
            rrf_score=0.02,
            calibrated_blend=0.6,
            historical_exposure_pos=2,
            historical_click_rate=0.3,
            remaining_thaw_hours=80.0,
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            areal_weight_gsm=194.0,
        )
        first = self.scorer.score_batch("R1", [item])
        second = self.scorer.score_batch("R2", [item])
        self.assertFalse(first.admitted[0].cache_hit)
        self.assertTrue(second.admitted[0].cache_hit)

        cleared = self.scorer.invalidate_cache(
            "score-v2", 2, rule_payload={"version": 2, "temperature_tau": 1.8}
        )
        self.assertEqual(cleared, 1)
        third = self.scorer.score_batch("R3", [item])
        self.assertFalse(third.admitted[0].cache_hit)
        self.assertEqual(third.config_hash, "score-v2")


if __name__ == "__main__":
    unittest.main()
