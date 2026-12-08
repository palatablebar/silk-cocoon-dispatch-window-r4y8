"""Contracts for silkworm cocoon raw-material procurement intent parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class CocoonSeason(str, Enum):
    """Silkworm cocoon harvest season classification."""

    SPRING = "SPRING"
    AUTUMN = "AUTUMN"
    LATE_AUTUMN = "LATE_AUTUMN"
    SUMMER = "SUMMER"
    ANY = "ANY"


DEFAULT_MIN_REELABLE_RATE = 0.85
DEFAULT_MIN_UNWINDING_RATE = 0.70
DEFAULT_MAX_MOISTURE_PCT = 13.5
DEFAULT_TARGET_BALES = 50
DEFAULT_SERICIN_VECTOR: tuple[float, ...] = (0.85, 0.80, 0.82, 0.80, 0.78, 0.84)

KNOWN_STATION_ALIASES: dict[str, str] = {
    "湖州南浔": "ZJ-NX-01",
    "南浔": "ZJ-NX-01",
    "嘉兴王店": "ZJ-JX-02",
    "王店": "ZJ-JX-02",
    "桐乡洲泉": "ZJ-TX-03",
    "洲泉": "ZJ-TX-03",
    "桐乡": "ZJ-TX-03",
    "南充高坪": "SC-NC-04",
    "南充": "SC-NC-04",
    "宜州庆远": "GX-YZ-05",
    "宜州": "GX-YZ-05",
    "东台富安": "JS-DT-06",
    "东台": "JS-DT-06",
    "海安曲塘": "JS-HA-07",
    "海安": "JS-HA-07",
    "桑植": "HN-SZ-08",
}

PROCESS_VECTOR_WEIGHTS: dict[str, tuple[float, ...]] = {
    "双宫茧": (0.94, 0.86, 0.90, 0.88, 0.82, 0.93),
    "高洁净": (0.92, 0.88, 0.96, 0.95, 0.86, 0.90),
    "出口级": (0.95, 0.91, 0.95, 0.94, 0.88, 0.93),
    "热风烘茧": (0.90, 0.87, 0.89, 0.88, 0.85, 0.89),
    "冷库鲜茧": (0.95, 0.92, 0.94, 0.93, 0.89, 0.91),
    "高解舒": (0.91, 0.95, 0.89, 0.88, 0.90, 0.87),
    "强力丝": (0.90, 0.83, 0.86, 0.85, 0.81, 0.96),
    "自动缫": (0.89, 0.86, 0.88, 0.87, 0.84, 0.88),
    "立缫": (0.80, 0.75, 0.78, 0.77, 0.74, 0.79),
    "普通缫丝": (0.82, 0.78, 0.80, 0.79, 0.76, 0.81),
    "优等烘茧": (0.92, 0.88, 0.91, 0.90, 0.87, 0.90),
}


@dataclass(frozen=True)
class ProcurementIntent:
    """Normalized procurement request produced by cocoon_intent_lexer."""

    request_id: str
    raw_text: str
    season: CocoonSeason
    min_reelable_rate: float
    min_unwinding_rate: float
    max_moisture_pct: float
    station_codes: tuple[str, ...]
    destination_mill: str
    target_bales: int
    process_keywords: tuple[str, ...]
    sericin_preference: tuple[float, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    is_valid: bool = True
    error_code: str = "OK"
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize intent into a JSON-compatible dictionary."""
        return {
            "request_id": self.request_id,
            "raw_text": self.raw_text,
            "season": self.season.value,
            "min_reelable_rate": self.min_reelable_rate,
            "min_unwinding_rate": self.min_unwinding_rate,
            "max_moisture_pct": self.max_moisture_pct,
            "station_codes": list(self.station_codes),
            "destination_mill": self.destination_mill,
            "target_bales": self.target_bales,
            "process_keywords": list(self.process_keywords),
            "sericin_preference": list(self.sericin_preference),
            "warnings": list(self.warnings),
            "is_valid": self.is_valid,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }
