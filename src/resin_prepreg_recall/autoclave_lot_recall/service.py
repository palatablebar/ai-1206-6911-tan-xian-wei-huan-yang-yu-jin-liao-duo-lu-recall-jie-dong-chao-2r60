"""Three-channel prepreg recall with empirical quantile calibration and RRF rank fusion."""

from __future__ import annotations

import math
import re
from collections import Counter

from .contracts import FusedLotCandidate, PrepregLotSpec, RecallBatchOutput, RecallQueryProfile

_LEX_SPLIT_RE = re.compile(r"[^a-z0-9\u4e00-\u9fa5_]+")

_MODULUS_MAP: dict[str, float] = {
    "T300": 230.0,
    "T700": 235.0,
    "T800": 294.0,
    "T1000": 294.0,
    "M40J": 377.0,
}


def tokenize_lot_document(lot: PrepregLotSpec) -> list[str]:
    """Build normalized lexical tokens describing fiber, resin, cure, and tags."""
    raw_chunks = [
        lot.fiber_grade.lower(),
        lot.resin_system.lower(),
        f"resin_{int(round(lot.resin_content_pct))}",
        f"cure_{int(round(lot.cure_temp_c))}c",
        f"gsm_{int(round(lot.areal_weight_gsm))}",
        *(t.lower() for t in lot.process_tags),
        *(_LEX_SPLIT_RE.split(lot.craft_notes.lower())),
    ]
    return [tok for tok in raw_chunks if tok]


def empirical_quantile_scores(raw_by_lot: dict[str, float]) -> dict[str, float]:
    """Convert raw channel scores into [0, 1] mid-rank quantiles invariant to positive scaling."""
    n = len(raw_by_lot)
    if n == 0:
        return {}
    if n == 1:
        only_key = next(iter(raw_by_lot))
        return {only_key: 1.0}

    ordered = sorted(raw_by_lot.items(), key=lambda kv: (kv[1], kv[0]))
    quantiles: dict[str, float] = {}
    idx = 0
    while idx < n:
        val = ordered[idx][1]
        end = idx
        while end + 1 < n and math.isclose(ordered[end + 1][1], val, rel_tol=1e-12, abs_tol=1e-12):
            end += 1
        avg_rank = 0.5 * (idx + end)
        q_val = avg_rank / float(n - 1)
        for pos in range(idx, end + 1):
            quantiles[ordered[pos][0]] = q_val
        idx = end + 1
    return quantiles


def rank_descending(raw_by_lot: dict[str, float]) -> dict[str, int]:
    """Assign 1-based deterministic ranks in descending score order."""
    ordered = sorted(raw_by_lot.items(), key=lambda kv: (-kv[1], kv[0]))
    return {lot_code: idx for idx, (lot_code, _) in enumerate(ordered, start=1)}


class AutoclaveLotRecallService:
    """Retrieves prepreg lots across lexical, cure-vector, and layup-collab channels."""

    def __init__(self, rrf_k: int = 60) -> None:
        if rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        self.rrf_k = rrf_k

    def search(
        self,
        query: RecallQueryProfile,
        lots: list[PrepregLotSpec],
        top_k: int | None = None,
        channel_multipliers: dict[str, float] | None = None,
        channel_weights: dict[str, float] | None = None,
    ) -> RecallBatchOutput:
        if not lots:
            return RecallBatchOutput(
                request_id=query.request_id,
                candidates=(),
                channel_ranges={},
                rrf_k=self.rrf_k,
            )

        multipliers = channel_multipliers or {}
        m_bm25 = float(multipliers.get("bm25", 1.0))
        m_cos = float(multipliers.get("cosine", 1.0))
        m_col = float(multipliers.get("collab", 1.0))
        if m_bm25 <= 0.0 or m_cos <= 0.0 or m_col <= 0.0:
            raise ValueError("Channel multipliers must be strictly positive")

        weights = channel_weights or {"bm25": 0.35, "cosine": 0.40, "collab": 0.25}
        w_bm25 = float(weights.get("bm25", 0.35))
        w_cos = float(weights.get("cosine", 0.40))
        w_col = float(weights.get("collab", 0.25))

        bm25_raw = self._score_bm25(query.tokens, lots)
        cosine_raw = self._score_cure_cosine(query, lots)
        collab_raw = self._score_layup_collab(query, lots)

        bm25_scaled = {k: v * m_bm25 for k, v in bm25_raw.items()}
        cosine_scaled = {k: v * m_cos for k, v in cosine_raw.items()}
        collab_scaled = {k: v * m_col for k, v in collab_raw.items()}

        q_bm25 = empirical_quantile_scores(bm25_scaled)
        q_cos = empirical_quantile_scores(cosine_scaled)
        q_col = empirical_quantile_scores(collab_scaled)

        r_bm25 = rank_descending(bm25_scaled)
        r_cos = rank_descending(cosine_scaled)
        r_col = rank_descending(collab_scaled)

        fused_items: list[FusedLotCandidate] = []
        for lot in lots:
            code = lot.lot_code
            rank_b = r_bm25[code]
            rank_c = r_cos[code]
            rank_l = r_col[code]
            rrf_val = (
                w_bm25 / float(self.rrf_k + rank_b)
                + w_cos / float(self.rrf_k + rank_c)
                + w_col / float(self.rrf_k + rank_l)
            )
            blend_val = w_bm25 * q_bm25[code] + w_cos * q_cos[code] + w_col * q_col[code]
            fused_items.append(
                FusedLotCandidate(
                    lot_code=code,
                    bm25_raw=bm25_scaled[code],
                    cosine_raw=cosine_scaled[code],
                    collab_raw=collab_scaled[code],
                    bm25_quantile=q_bm25[code],
                    cosine_quantile=q_cos[code],
                    collab_quantile=q_col[code],
                    calibrated_blend=blend_val,
                    rrf_score=rrf_val,
                    channel_ranks={"bm25": rank_b, "cosine": rank_c, "collab": rank_l},
                    final_rank=0,
                )
            )

        fused_items.sort(key=lambda item: (-item.rrf_score, -item.calibrated_blend, item.lot_code))
        if top_k is not None and top_k >= 0:
            fused_items = fused_items[:top_k]

        ranked = tuple(
            FusedLotCandidate(
                lot_code=item.lot_code,
                bm25_raw=item.bm25_raw,
                cosine_raw=item.cosine_raw,
                collab_raw=item.collab_raw,
                bm25_quantile=item.bm25_quantile,
                cosine_quantile=item.cosine_quantile,
                collab_quantile=item.collab_quantile,
                calibrated_blend=item.calibrated_blend,
                rrf_score=item.rrf_score,
                channel_ranks=item.channel_ranks,
                final_rank=idx,
            )
            for idx, item in enumerate(fused_items, start=1)
        )

        ranges = {
            "bm25": (min(bm25_scaled.values()), max(bm25_scaled.values())),
            "cosine": (min(cosine_scaled.values()), max(cosine_scaled.values())),
            "collab": (min(collab_scaled.values()), max(collab_scaled.values())),
        }
        return RecallBatchOutput(
            request_id=query.request_id,
            candidates=ranked,
            channel_ranges=ranges,
            rrf_k=self.rrf_k,
        )

    def _score_bm25(
        self, query_tokens: tuple[str, ...], lots: list[PrepregLotSpec]
    ) -> dict[str, float]:
        docs = {lot.lot_code: tokenize_lot_document(lot) for lot in lots}
        n_docs = len(lots)
        avg_len = sum(len(toks) for toks in docs.values()) / max(1, n_docs)
        df_counts: Counter[str] = Counter()
        tf_maps: dict[str, Counter[str]] = {}
        for code, toks in docs.items():
            counts = Counter(toks)
            tf_maps[code] = counts
            for term in counts:
                df_counts[term] += 1

        k1 = 1.5
        b = 0.75
        scores: dict[str, float] = {}
        unique_q = list(dict.fromkeys(t.lower() for t in query_tokens if t))
        for lot in lots:
            code = lot.lot_code
            doc_len = max(1, len(docs[code]))
            tf_map = tf_maps[code]
            total = 0.0
            for term in unique_q:
                tf = tf_map.get(term, 0)
                if tf == 0:
                    continue
                df = df_counts.get(term, 0)
                idf = math.log(((n_docs - df + 0.5) / (df + 0.5)) + 1.0)
                denom = tf + k1 * (1.0 - b + b * (doc_len / max(1.0, avg_len)))
                total += idf * ((tf * (k1 + 1.0)) / denom)
            scores[code] = total
        return scores

    def _score_cure_cosine(
        self, query: RecallQueryProfile, lots: list[PrepregLotSpec]
    ) -> dict[str, float]:
        q_vec = self._embed_cure_profile(
            modulus_gpa=query.modulus_gpa,
            resin_pct=query.resin_content_pct,
            cure_temp_c=query.cure_temp_c,
        )
        scores: dict[str, float] = {}
        for lot in lots:
            lot_gpa = _MODULUS_MAP.get(lot.fiber_grade.upper(), 230.0)
            l_vec = self._embed_cure_profile(
                modulus_gpa=lot_gpa,
                resin_pct=lot.resin_content_pct,
                cure_temp_c=lot.cure_temp_c,
            )
            cos = self._cosine_similarity(q_vec, l_vec)
            temp_kernel = math.exp(-((query.cure_temp_c - lot.cure_temp_c) / 25.0) ** 2)
            resin_kernel = math.exp(-((query.resin_content_pct - lot.resin_content_pct) / 4.0) ** 2)
            scores[lot.lot_code] = 0.50 * cos + 0.30 * temp_kernel + 0.20 * resin_kernel
        return scores

    def _embed_cure_profile(
        self, modulus_gpa: float, resin_pct: float, cure_temp_c: float
    ) -> tuple[float, float, float]:
        # Center features around nominal aerospace composite baseline so cosine tracks deviations cleanly.
        m_norm = (modulus_gpa - 260.0) / 80.0
        r_norm = (resin_pct - 36.0) / 6.0
        t_norm = (cure_temp_c - 150.0) / 40.0
        return (m_norm, r_norm, t_norm)

    def _cosine_similarity(
        self, a: tuple[float, float, float], b: tuple[float, float, float]
    ) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = math.sqrt(sum(x * x for x in a))
        norm_b = math.sqrt(sum(y * y for y in b))
        if norm_a < 1e-9 and norm_b < 1e-9:
            return 1.0
        if norm_a < 1e-9 or norm_b < 1e-9:
            return 0.0
        return dot / (norm_a * norm_b)

    def _score_layup_collab(
        self, query: RecallQueryProfile, lots: list[PrepregLotSpec]
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        proc_lower = query.layup_process.lower()
        for lot in lots:
            station_hit = 1.0 if query.station_code in lot.compatible_stations else 0.25
            proc_hit = 1.0 if proc_lower in {t.lower() for t in lot.process_tags} else 0.40
            grade_match = 1.0 if lot.fiber_grade.upper() == query.fiber_grade.upper() else 0.35
            scores[lot.lot_code] = (
                0.40 * station_hit
                + 0.25 * proc_hit
                + 0.20 * lot.layup_affinity
                + 0.15 * grade_match
            )
        return scores
