"""Parser for carbon fiber modulus, resin content, cure temperature, and null sentinels."""

from __future__ import annotations

import math
import re

from .contracts import (
    CURE_TEMP_C_MAX,
    CURE_TEMP_C_MIN,
    MODULUS_GRADE_SPECS,
    NULL_SENTINELS,
    RESIN_PCT_MAX,
    RESIN_PCT_MIN,
    ParsedPrepregRequest,
    PrepregSpecRequest,
)

_GRADE_PATTERN = re.compile(r"(?<![a-z0-9])(t-?300|t-?700[sh]?|t-?800[sh]?|t-?1000g?|m40j)(?![a-z0-9])", re.I)
_RESIN_PATTERN = re.compile(
    r"(?:树脂(?:含量)?\s*[:=]?\s*|rc\s*[:=]?\s*)?(\d+(?:\.\d+)?)\s*(?:%|pct(?![a-z0-9]))",
    re.I,
)
_TEMP_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:°\s*([cf])|([cf])(?![a-z0-9_])|度)", re.I)
_TOKEN_SPLIT_RE = re.compile(r"[\s,;/|()（）【】\[\]]+")

_PROCESS_ALIASES: dict[str, str] = {
    "热压罐": "autoclave",
    "autoclave": "autoclave",
    "真空袋": "oven_bag",
    "烘箱": "oven_bag",
    "oven_bag": "oven_bag",
    "模压": "press_mold",
    "press": "press_mold",
}


def to_halfwidth_text(text: str) -> str:
    """Convert fullwidth ASCII variants and CJK degree/percent glyphs to standard ASCII."""
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            chars.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            chars.append(chr(code - 0xFEE0))
        elif ch in {"℃", "°C"}:
            chars.append("C")
        elif ch == "℉":
            chars.append("F")
        else:
            chars.append(ch)
    return "".join(chars).strip()


def is_null_sentinel(value: object) -> bool:
    """Identify null-like string sentinels without coercing them to zero."""
    if value is None:
        return True
    if isinstance(value, (int, float)):
        return isinstance(value, float) and not math.isfinite(value)
    text = to_halfwidth_text(str(value)).lower()
    return text in NULL_SENTINELS


class PrepregRequestParserService:
    """Normalizes craftsperson requests and isolates sentinel or physically invalid specs."""

    def parse(self, req: PrepregSpecRequest) -> ParsedPrepregRequest:
        normalized_query = to_halfwidth_text(req.raw_query)
        sentinel_fields: list[str] = []
        warnings: list[str] = []

        station_code = to_halfwidth_text(req.station_code or "")
        if is_null_sentinel(station_code):
            sentinel_fields.append("station_code")
            station_code = "000"
        # Preserve leading zeros such as "007" verbatim.

        fiber_grade, modulus_gpa, grade_sentinel = self._resolve_modulus(
            req.fiber_modulus, normalized_query
        )
        if grade_sentinel:
            sentinel_fields.append("fiber_modulus")

        resin_pct, resin_sentinel, resin_warn = self._resolve_resin_pct(
            req.resin_content, normalized_query
        )
        if resin_sentinel:
            sentinel_fields.append("resin_content")
        if resin_warn:
            warnings.append(resin_warn)

        cure_temp_c, temp_sentinel, temp_warn = self._resolve_cure_temp(
            req.cure_temp, normalized_query
        )
        if temp_sentinel:
            sentinel_fields.append("cure_temp")
        if temp_warn:
            warnings.append(temp_warn)

        layup_process = self._resolve_process(req.layup_process, normalized_query)
        rolls = int(req.required_rolls) if req.required_rolls else 0

        tokens = self._build_tokens(
            normalized_query, fiber_grade, resin_pct, cure_temp_c, layup_process
        )

        rejection_code = self._validate_semantics(
            fiber_grade=fiber_grade,
            resin_pct=resin_pct,
            cure_temp_c=cure_temp_c,
            rolls=rolls,
            sentinel_fields=sentinel_fields,
        )

        return ParsedPrepregRequest(
            request_id=req.request_id,
            normalized_query=normalized_query,
            fiber_grade=fiber_grade,
            modulus_gpa=modulus_gpa,
            resin_content_pct=resin_pct,
            cure_temp_c=cure_temp_c,
            layup_process=layup_process,
            station_code=station_code,
            required_rolls=max(0, rolls),
            tokens=tokens,
            sentinel_fields=tuple(sorted(set(sentinel_fields))),
            warnings=tuple(warnings),
            rejection_code=rejection_code,
            is_valid=(rejection_code == ""),
        )

    def _resolve_modulus(
        self, explicit_val: str | None, query: str
    ) -> tuple[str | None, float | None, bool]:
        if explicit_val is not None:
            if is_null_sentinel(explicit_val):
                extracted = self._extract_grade_from_text(query)
                if extracted is not None:
                    return extracted[0], extracted[1], True
                return None, None, True
            cleaned = to_halfwidth_text(explicit_val).lower().replace(" ", "")
            if cleaned in MODULUS_GRADE_SPECS:
                grade, gpa = MODULUS_GRADE_SPECS[cleaned]
                return grade, gpa, False
            extracted = self._extract_grade_from_text(cleaned)
            if extracted is not None:
                return extracted[0], extracted[1], False
            return None, None, False

        extracted = self._extract_grade_from_text(query)
        if extracted is not None:
            return extracted[0], extracted[1], False
        return None, None, True

    def _extract_grade_from_text(self, text: str) -> tuple[str, float] | None:
        lowered = text.lower()
        for alias, spec in MODULUS_GRADE_SPECS.items():
            if alias in lowered:
                return spec
        match = _GRADE_PATTERN.search(lowered)
        if match:
            token = match.group(1).lower()
            if token in MODULUS_GRADE_SPECS:
                return MODULUS_GRADE_SPECS[token]
        return None

    def _resolve_resin_pct(
        self, explicit_val: str | float | int | None, query: str
    ) -> tuple[float | None, bool, str]:
        if explicit_val is not None:
            if is_null_sentinel(explicit_val):
                from_query = self._extract_resin_from_text(query)
                if from_query is not None:
                    return from_query, True, ""
                return None, True, "resin_content sentinel detected"
            parsed = self._parse_numeric_percent(explicit_val)
            if parsed is None:
                return None, False, f"unparseable resin_content: {explicit_val!r}"
            return parsed, False, ""

        from_query = self._extract_resin_from_text(query)
        if from_query is not None:
            return from_query, False, ""
        return None, True, "resin_content missing"

    def _extract_resin_from_text(self, text: str) -> float | None:
        match = _RESIN_PATTERN.search(text)
        if not match:
            return None
        return float(match.group(1))

    def _parse_numeric_percent(self, value: object) -> float | None:
        if isinstance(value, (int, float)):
            val = float(value)
            return val if math.isfinite(val) else None
        text = to_halfwidth_text(str(value)).replace(",", "")
        cleaned = re.sub(r"(?:%|pct)$", "", text, flags=re.I).strip()
        try:
            val = float(cleaned)
        except ValueError:
            return None
        return val if math.isfinite(val) else None

    def _resolve_cure_temp(
        self, explicit_val: str | float | int | None, query: str
    ) -> tuple[float | None, bool, str]:
        if explicit_val is not None:
            if is_null_sentinel(explicit_val):
                from_query = self._extract_temp_from_text(query)
                if from_query is not None:
                    return from_query, True, ""
                return None, True, "cure_temp sentinel detected"
            parsed = self._parse_temp_value(explicit_val)
            if parsed is None:
                return None, False, f"unparseable cure_temp: {explicit_val!r}"
            return parsed, False, ""

        from_query = self._extract_temp_from_text(query)
        if from_query is not None:
            return from_query, False, ""
        return None, True, "cure_temp missing"

    def _extract_temp_from_text(self, text: str) -> float | None:
        match = _TEMP_PATTERN.search(text)
        if not match:
            return None
        num = float(match.group(1))
        unit = (match.group(2) or match.group(3) or "C").upper()
        if unit == "F":
            return round((num - 32.0) * 5.0 / 9.0, 2)
        return num

    def _parse_temp_value(self, value: object) -> float | None:
        if isinstance(value, (int, float)):
            val = float(value)
            return val if math.isfinite(val) else None
        text = to_halfwidth_text(str(value)).replace(",", "")
        match = re.match(r"^(-?\d+(?:\.\d+)?)\s*([cfCF]|度)?$", text)
        if not match:
            return None
        num = float(match.group(1))
        unit = (match.group(2) or "C").upper()
        if unit == "F":
            return round((num - 32.0) * 5.0 / 9.0, 2)
        return num

    def _resolve_process(self, explicit_process: str, query: str) -> str:
        text = to_halfwidth_text(explicit_process or "").lower()
        if text in _PROCESS_ALIASES:
            return _PROCESS_ALIASES[text]
        q_lower = query.lower()
        for key, normalized in _PROCESS_ALIASES.items():
            if key in q_lower:
                return normalized
        return text or "autoclave"

    def _build_tokens(
        self,
        query: str,
        fiber_grade: str | None,
        resin_pct: float | None,
        cure_temp_c: float | None,
        layup_process: str,
    ) -> tuple[str, ...]:
        raw_parts = [p.lower() for p in _TOKEN_SPLIT_RE.split(query) if p]
        enriched: list[str] = list(raw_parts)
        if fiber_grade:
            enriched.append(fiber_grade.lower())
        if resin_pct is not None:
            enriched.append(f"resin_{int(round(resin_pct))}")
        if cure_temp_c is not None:
            enriched.append(f"cure_{int(round(cure_temp_c))}c")
        if layup_process:
            enriched.append(layup_process.lower())
        seen: set[str] = set()
        ordered: list[str] = []
        for tok in enriched:
            if tok not in seen:
                seen.add(tok)
                ordered.append(tok)
        return tuple(ordered)

    def _validate_semantics(
        self,
        fiber_grade: str | None,
        resin_pct: float | None,
        cure_temp_c: float | None,
        rolls: int,
        sentinel_fields: list[str],
    ) -> str:
        if rolls <= 0:
            return "ERR_INVALID_ROLL_COUNT"
        if fiber_grade is None:
            return "ERR_SENTINEL_MODULUS" if "fiber_modulus" in sentinel_fields else "ERR_UNKNOWN_MODULUS"
        if resin_pct is None:
            return "ERR_SENTINEL_RESIN"
        if not (RESIN_PCT_MIN <= resin_pct <= RESIN_PCT_MAX):
            return "ERR_RESIN_OUT_OF_RANGE"
        if cure_temp_c is None:
            return "ERR_SENTINEL_CURE_TEMP"
        if not (CURE_TEMP_C_MIN <= cure_temp_c <= CURE_TEMP_C_MAX):
            return "ERR_CURE_TEMP_OUT_OF_RANGE"
        return ""
