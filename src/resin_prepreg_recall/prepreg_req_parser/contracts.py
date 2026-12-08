"""Data contracts and domain constants for craftsperson prepreg specification parsing."""

from __future__ import annotations

from dataclasses import dataclass, field


NULL_SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "-",
        "--",
        "---",
        "n/a",
        "na",
        "null",
        "none",
        "nan",
        "nil",
        "unknown",
        "tbd",
        "未知",
        "待定",
        "暂缺",
        "无",
        "空",
    }
)

MODULUS_GRADE_SPECS: dict[str, tuple[str, float]] = {
    "t300": ("T300", 230.0),
    "t-300": ("T300", 230.0),
    "标准模量": ("T300", 230.0),
    "t700": ("T700", 235.0),
    "t700s": ("T700", 235.0),
    "t-700": ("T700", 235.0),
    "高强中模": ("T700", 235.0),
    "t800": ("T800", 294.0),
    "t800s": ("T800", 294.0),
    "t800h": ("T800", 294.0),
    "t-800": ("T800", 294.0),
    "高强高模": ("T800", 294.0),
    "t1000": ("T1000", 294.0),
    "t1000g": ("T1000", 294.0),
    "m40j": ("M40J", 377.0),
    "高模": ("M40J", 377.0),
}

RESIN_PCT_MIN = 18.0
RESIN_PCT_MAX = 65.0
CURE_TEMP_C_MIN = 60.0
CURE_TEMP_C_MAX = 260.0


@dataclass(frozen=True)
class PrepregSpecRequest:
    """Raw layup craftsperson retrieval request before normalization and sentinel checks."""

    request_id: str
    raw_query: str = ""
    fiber_modulus: str | None = None
    resin_content: str | float | int | None = None
    cure_temp: str | float | int | None = None
    layup_process: str = ""
    station_code: str = "001"
    required_rolls: int = 1


@dataclass(frozen=True)
class ParsedPrepregRequest:
    """Validated and normalized prepreg specification with explicit sentinel diagnostics."""

    request_id: str
    normalized_query: str
    fiber_grade: str | None
    modulus_gpa: float | None
    resin_content_pct: float | None
    cure_temp_c: float | None
    layup_process: str
    station_code: str
    required_rolls: int
    tokens: tuple[str, ...]
    sentinel_fields: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    rejection_code: str = ""
    is_valid: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "normalized_query": self.normalized_query,
            "fiber_grade": self.fiber_grade,
            "modulus_gpa": self.modulus_gpa,
            "resin_content_pct": self.resin_content_pct,
            "cure_temp_c": self.cure_temp_c,
            "layup_process": self.layup_process,
            "station_code": self.station_code,
            "required_rolls": self.required_rolls,
            "tokens": list(self.tokens),
            "sentinel_fields": list(self.sentinel_fields),
            "warnings": list(self.warnings),
            "rejection_code": self.rejection_code,
            "is_valid": self.is_valid,
        }
