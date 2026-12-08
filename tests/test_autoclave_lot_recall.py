"""Unit tests for autoclave_lot_recall."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from resin_prepreg_recall.autoclave_lot_recall import (
    AutoclaveLotRecallService,
    PrepregLotSpec,
    RecallQueryProfile,
    empirical_quantile_scores,
)


def _load_seed_lots() -> list[PrepregLotSpec]:
    seed_path = Path(__file__).resolve().parents[1] / "configs/prepreg_lots_seed.json"
    with seed_path.open("r", encoding="utf-8") as fh:
        return [PrepregLotSpec.from_dict(item) for item in json.load(fh)]


class TestAutoclaveLotRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = AutoclaveLotRecallService(rrf_k=60)
        self.lots = _load_seed_lots()
        self.query = RecallQueryProfile(
            request_id="Q-T800-180",
            tokens=("t800", "wing_skin", "autoclave", "resin_35", "cure_180c"),
            fiber_grade="T800",
            modulus_gpa=294.0,
            resin_content_pct=35.0,
            cure_temp_c=180.0,
            layup_process="autoclave",
            station_code="007",
        )

    def test_multiplier_scale_invariance(self) -> None:
        base = self.svc.search(self.query, self.lots)
        scaled = self.svc.search(
            self.query,
            self.lots,
            channel_multipliers={"bm25": 5000.0, "cosine": 0.002, "collab": 300.0},
        )
        self.assertEqual(
            [c.lot_code for c in base.candidates],
            [c.lot_code for c in scaled.candidates],
        )
        for c_base, c_scaled in zip(base.candidates, scaled.candidates):
            self.assertAlmostEqual(c_base.rrf_score, c_scaled.rrf_score, places=12)
            self.assertAlmostEqual(c_base.calibrated_blend, c_scaled.calibrated_blend, places=12)

    def test_relevant_t800_lots_outrank_t300_lots(self) -> None:
        res = self.svc.search(self.query, self.lots)
        ranks = {c.lot_code: c.final_rank for c in res.candidates}
        self.assertLess(ranks["LOT-0081-T800"], ranks["LOT-0084-T300"])
        self.assertLess(ranks["LOT-0082-T800"], ranks["LOT-0084-T300"])

    def test_empirical_quantile_ties_and_singleton(self) -> None:
        singleton = empirical_quantile_scores({"A": 12.0})
        self.assertEqual(singleton, {"A": 1.0})
        tied = empirical_quantile_scores({"A": 5.0, "B": 5.0, "C": 10.0})
        self.assertAlmostEqual(tied["A"], 0.25)
        self.assertAlmostEqual(tied["B"], 0.25)
        self.assertAlmostEqual(tied["C"], 1.0)

    def test_empty_lot_pool_returns_empty_result(self) -> None:
        res = self.svc.search(self.query, [])
        self.assertEqual(res.candidates, ())
        self.assertEqual(res.channel_ranges, {})

    def test_top_k_cutoff_and_deterministic_order(self) -> None:
        res = self.svc.search(self.query, self.lots, top_k=3)
        self.assertEqual(len(res.candidates), 3)
        self.assertEqual([c.final_rank for c in res.candidates], [1, 2, 3])

    def test_invalid_non_positive_multiplier_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.search(self.query, self.lots, channel_multipliers={"bm25": 0.0})


if __name__ == "__main__":
    unittest.main()
