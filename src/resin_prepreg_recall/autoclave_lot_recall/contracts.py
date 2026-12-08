"""Data contracts for three-channel prepreg lot recall and quantile/RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PrepregLotSpec:
    """Catalog record representing a prepreg lot stored in cold-chain inventory."""

    lot_code: str
    batch_no: str
    fiber_grade: str
    resin_system: str
    resin_content_pct: float
    cure_temp_c: float
    cure_window_min: float
    areal_weight_gsm: float
    process_tags: tuple[str, ...]
    compatible_stations: tuple[str, ...]
    layup_affinity: float
    thaw_start_utc: str
    expiry_end_utc: str
    freezer_temp_c: float
    excursion_minutes: float
    available_rolls: int
    historical_exposure_pos: int
    historical_click_rate: float
    craft_notes: str
    thaw_segments: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "PrepregLotSpec":
        segments: list[tuple[str, str]] = []
        for seg in raw.get("thaw_segments") or []:
            if isinstance(seg, dict) and "start" in seg and "end" in seg:
                segments.append((str(seg["start"]), str(seg["end"])))
        return cls(
            lot_code=str(raw["lot_code"]),
            batch_no=str(raw.get("batch_no", "")),
            fiber_grade=str(raw["fiber_grade"]),
            resin_system=str(raw.get("resin_system", "")),
            resin_content_pct=float(raw["resin_content_pct"]),
            cure_temp_c=float(raw["cure_temp_c"]),
            cure_window_min=float(raw.get("cure_window_min", 120.0)),
            areal_weight_gsm=float(raw.get("areal_weight_gsm", 200.0)),
            process_tags=tuple(str(t) for t in (raw.get("process_tags") or ())),
            compatible_stations=tuple(str(s) for s in (raw.get("compatible_stations") or ())),
            layup_affinity=float(raw.get("layup_affinity", 0.5)),
            thaw_start_utc=str(raw["thaw_start_utc"]),
            expiry_end_utc=str(raw["expiry_end_utc"]),
            freezer_temp_c=float(raw["freezer_temp_c"]),
            excursion_minutes=float(raw["excursion_minutes"]),
            available_rolls=int(raw["available_rolls"]),
            historical_exposure_pos=int(raw.get("historical_exposure_pos", 1)),
            historical_click_rate=float(raw.get("historical_click_rate", 0.2)),
            craft_notes=str(raw.get("craft_notes", "")),
            thaw_segments=tuple(segments),
        )


@dataclass(frozen=True)
class RecallQueryProfile:
    """Normalized query vector and lexical terms passed to multi-channel recall."""

    request_id: str
    tokens: tuple[str, ...]
    fiber_grade: str
    modulus_gpa: float
    resin_content_pct: float
    cure_temp_c: float
    layup_process: str
    station_code: str


@dataclass(frozen=True)
class FusedLotCandidate:
    """Recall candidate carrying raw channel scores, quantile calibrations, and RRF rank."""

    lot_code: str
    bm25_raw: float
    cosine_raw: float
    collab_raw: float
    bm25_quantile: float
    cosine_quantile: float
    collab_quantile: float
    calibrated_blend: float
    rrf_score: float
    channel_ranks: dict[str, int]
    final_rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "lot_code": self.lot_code,
            "bm25_raw": round(self.bm25_raw, 6),
            "cosine_raw": round(self.cosine_raw, 6),
            "collab_raw": round(self.collab_raw, 6),
            "bm25_quantile": round(self.bm25_quantile, 6),
            "cosine_quantile": round(self.cosine_quantile, 6),
            "collab_quantile": round(self.collab_quantile, 6),
            "calibrated_blend": round(self.calibrated_blend, 6),
            "rrf_score": round(self.rrf_score, 6),
            "channel_ranks": dict(self.channel_ranks),
            "final_rank": self.final_rank,
        }


@dataclass(frozen=True)
class RecallBatchOutput:
    """Aggregated multi-channel recall result with channel spread diagnostics."""

    request_id: str
    candidates: tuple[FusedLotCandidate, ...]
    channel_ranges: dict[str, tuple[float, float]]
    rrf_k: int
    fusion_strategy: str = "quantile_rrf"
