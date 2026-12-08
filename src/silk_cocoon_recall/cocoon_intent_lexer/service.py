"""Lexical parser and normalizer for silk mill cocoon procurement requests."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any

from .contracts import (
    DEFAULT_MAX_MOISTURE_PCT,
    DEFAULT_MIN_REELABLE_RATE,
    DEFAULT_MIN_UNWINDING_RATE,
    DEFAULT_SERICIN_VECTOR,
    DEFAULT_TARGET_BALES,
    KNOWN_STATION_ALIASES,
    PROCESS_VECTOR_WEIGHTS,
    CocoonSeason,
    ProcurementIntent,
)

FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９．％＞＜＝，；：（）／－",
    "0123456789.%><=,;:()/-",
)

STATION_CODE_RE = re.compile(r"\b([A-Z]{2}-[A-Z]{2}-\d{2})\b")
REELABLE_RE = re.compile(r"上车茧率\s*(?:>=|>|不低于|下限|至少)?\s*([-+]?\d+(?:\.\d+)?)\s*(%?)")
UNWINDING_RE = re.compile(r"解舒率\s*(?:>=|>|不低于|下限|至少)?\s*([-+]?\d+(?:\.\d+)?)\s*(%?)")
MOISTURE_RE = re.compile(r"(?:含水率|水分)\s*(?:<=|<|不超过|上限|至多)?\s*([-+]?\d+(?:\.\d+)?)\s*(%?)")
BALES_RE = re.compile(r"([-+]?\d+)\s*(?:包|件|bales?)\b", re.IGNORECASE)
DEST_MILL_RE = re.compile(r"(?:调往|发往|入厂|目的地[:：]?)\s*([\u4e00-\u9fa5A-Za-z0-9_-]{2,24})")


def normalize_fullwidth(text: str) -> str:
    """Convert full-width digits and operators into standard ASCII tokens."""
    collapsed = re.sub(r"\s+", " ", text.translate(FULLWIDTH_TRANS)).strip()
    return collapsed


def _normalize_ratio(raw_value: float, has_percent: bool, field_name: str) -> tuple[float, list[str]]:
    warnings: list[str] = []
    if not math.isfinite(raw_value):
        raise ValueError(f"{field_name} must be finite")
    if has_percent:
        ratio = raw_value / 100.0
        warnings.append(f"{field_name}_pct_normalized")
    elif 10.0 <= raw_value <= 100.0:
        ratio = raw_value / 100.0
        warnings.append(f"{field_name}_implied_pct_normalized")
    else:
        ratio = raw_value
    if ratio < 0.0 or ratio > 1.0:
        raise ValueError(f"{field_name} out of valid range [0, 1]: {raw_value}")
    return round(ratio, 6), warnings


def _normalize_moisture(raw_value: float) -> float:
    if not math.isfinite(raw_value):
        raise ValueError("max_moisture_pct must be finite")
    pct = raw_value * 100.0 if 0.0 < raw_value < 1.0 else raw_value
    if pct <= 0.0 or pct > 40.0:
        raise ValueError(f"max_moisture_pct out of valid range (0, 40]: {raw_value}")
    return round(pct, 4)


def _detect_season(text: str, explicit_season: Any = None) -> CocoonSeason:
    if explicit_season is not None:
        token = str(explicit_season).strip().upper()
        for member in CocoonSeason:
            if member.value == token:
                return member
        alias_map = {
            "春茧": CocoonSeason.SPRING,
            "秋茧": CocoonSeason.AUTUMN,
            "晚秋茧": CocoonSeason.LATE_AUTUMN,
            "夏茧": CocoonSeason.SUMMER,
        }
        if str(explicit_season).strip() in alias_map:
            return alias_map[str(explicit_season).strip()]
        raise ValueError(f"Unsupported season value: {explicit_season}")
    if "晚秋" in text:
        return CocoonSeason.LATE_AUTUMN
    if "春茧" in text or "spring" in text.lower():
        return CocoonSeason.SPRING
    if "秋茧" in text or "autumn" in text.lower():
        return CocoonSeason.AUTUMN
    if "夏茧" in text or "summer" in text.lower():
        return CocoonSeason.SUMMER
    return CocoonSeason.ANY


def _extract_station_codes(text: str, explicit_codes: Any = None) -> tuple[str, ...]:
    codes: list[str] = []
    if explicit_codes:
        for item in explicit_codes:
            code = str(item).strip().upper()
            if code and code not in codes:
                codes.append(code)
    for match in STATION_CODE_RE.findall(text.upper()):
        if match not in codes:
            codes.append(match)
    for alias, code in KNOWN_STATION_ALIASES.items():
        if alias in text and code not in codes:
            codes.append(code)
    return tuple(codes)


def _extract_process_and_sericin(
    text: str,
    explicit_keywords: Any = None,
    explicit_vector: Any = None,
) -> tuple[tuple[str, ...], tuple[float, ...]]:
    keywords: list[str] = []
    if explicit_keywords:
        for kw in explicit_keywords:
            cleaned = str(kw).strip()
            if cleaned and cleaned not in keywords:
                keywords.append(cleaned)
    for term in PROCESS_VECTOR_WEIGHTS:
        if term in text and term not in keywords:
            keywords.append(term)
    if explicit_vector is not None:
        vec = tuple(round(float(x), 6) for x in explicit_vector)
        if len(vec) != 6 or any(not math.isfinite(x) for x in vec):
            raise ValueError("sericin_preference must contain 6 finite floats")
        return tuple(keywords), vec
    matched_vecs = [PROCESS_VECTOR_WEIGHTS[kw] for kw in keywords if kw in PROCESS_VECTOR_WEIGHTS]
    if not matched_vecs:
        return tuple(keywords), DEFAULT_SERICIN_VECTOR
    averaged = []
    for idx in range(6):
        averaged.append(round(sum(vec[idx] for vec in matched_vecs) / len(matched_vecs), 6))
    return tuple(keywords), tuple(averaged)


def _invalid_intent(request_id: str, raw_text: str, code: str, message: str) -> ProcurementIntent:
    return ProcurementIntent(
        request_id=request_id,
        raw_text=raw_text,
        season=CocoonSeason.ANY,
        min_reelable_rate=DEFAULT_MIN_REELABLE_RATE,
        min_unwinding_rate=DEFAULT_MIN_UNWINDING_RATE,
        max_moisture_pct=DEFAULT_MAX_MOISTURE_PCT,
        station_codes=(),
        destination_mill="",
        target_bales=0,
        process_keywords=(),
        sericin_preference=DEFAULT_SERICIN_VECTOR,
        warnings=(),
        is_valid=False,
        error_code=code,
        error_message=message,
    )


def lex_procurement_intent(payload: str | dict[str, Any]) -> ProcurementIntent:
    """Parse raw text or structured dictionary into a validated ProcurementIntent."""
    if isinstance(payload, str):
        raw_text = payload
        data: dict[str, Any] = {"raw_text": payload}
    elif isinstance(payload, dict):
        data = payload
        raw_text = str(data.get("raw_text") or data.get("query") or "")
    else:
        return _invalid_intent("REQ-INVALID", "", "INVALID_PAYLOAD_TYPE", "Payload must be str or dict")

    normalized_text = normalize_fullwidth(raw_text)
    req_id = str(data.get("request_id") or "").strip()
    if not req_id:
        digest = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()[:10].upper()
        req_id = f"REQ-{digest}"

    has_structured_fields = any(
        k in data and data[k] is not None
        for k in ("season", "min_reelable_rate", "min_unwinding_rate", "max_moisture_pct", "target_bales")
    )
    if not normalized_text and not has_structured_fields:
        return _invalid_intent(req_id, raw_text, "EMPTY_INTENT", "Procurement request text cannot be empty")

    warnings: list[str] = []
    try:
        season = _detect_season(normalized_text, data.get("season"))

        if data.get("min_reelable_rate") is not None:
            raw_reel = float(data["min_reelable_rate"])
            reelable, w = _normalize_ratio(raw_reel, False, "min_reelable_rate")
            warnings.extend(w)
        else:
            m_reel = REELABLE_RE.search(normalized_text)
            if m_reel:
                reelable, w = _normalize_ratio(
                    float(m_reel.group(1)), bool(m_reel.group(2)), "min_reelable_rate"
                )
                warnings.extend(w)
            else:
                reelable = DEFAULT_MIN_REELABLE_RATE

        if data.get("min_unwinding_rate") is not None:
            raw_unw = float(data["min_unwinding_rate"])
            unwinding, w = _normalize_ratio(raw_unw, False, "min_unwinding_rate")
            warnings.extend(w)
        else:
            m_unw = UNWINDING_RE.search(normalized_text)
            if m_unw:
                unwinding, w = _normalize_ratio(
                    float(m_unw.group(1)), bool(m_unw.group(2)), "min_unwinding_rate"
                )
                warnings.extend(w)
            else:
                unwinding = DEFAULT_MIN_UNWINDING_RATE

        if data.get("max_moisture_pct") is not None:
            max_moisture = _normalize_moisture(float(data["max_moisture_pct"]))
        else:
            m_moist = MOISTURE_RE.search(normalized_text)
            max_moisture = (
                _normalize_moisture(float(m_moist.group(1))) if m_moist else DEFAULT_MAX_MOISTURE_PCT
            )

        if data.get("target_bales") is not None:
            target_bales = int(data["target_bales"])
        else:
            m_bales = BALES_RE.search(normalized_text)
            target_bales = int(m_bales.group(1)) if m_bales else DEFAULT_TARGET_BALES
        if target_bales <= 0:
            raise ValueError(f"target_bales must be positive, got {target_bales}")

        station_codes = _extract_station_codes(normalized_text, data.get("station_codes"))
        dest = str(data.get("destination_mill") or "").strip()
        if not dest:
            m_dest = DEST_MILL_RE.search(normalized_text)
            dest = m_dest.group(1) if m_dest else "默认合作缫丝厂"
            if m_dest is None:
                warnings.append("destination_defaulted")

        keywords, sericin_vec = _extract_process_and_sericin(
            normalized_text,
            data.get("process_keywords"),
            data.get("sericin_preference"),
        )
    except (ValueError, TypeError) as exc:
        return _invalid_intent(req_id, raw_text, "INVALID_CONSTRAINT", str(exc))

    return ProcurementIntent(
        request_id=req_id,
        raw_text=raw_text,
        season=season,
        min_reelable_rate=reelable,
        min_unwinding_rate=unwinding,
        max_moisture_pct=max_moisture,
        station_codes=station_codes,
        destination_mill=dest,
        target_bales=target_bales,
        process_keywords=keywords,
        sericin_preference=sericin_vec,
        warnings=tuple(warnings),
        is_valid=True,
        error_code="OK",
        error_message="",
    )
