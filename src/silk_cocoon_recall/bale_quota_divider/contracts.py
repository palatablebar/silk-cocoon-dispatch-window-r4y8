"""Contracts for largest-remainder cocoon bale quota allocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


GRADE_WEIGHT_MULTIPLIER: dict[str, float] = {
    "EXPORT_PRIME": 1.25,
    "GRADE_A": 1.05,
    "GRADE_B": 0.90,
    "GRADE_C": 0.75,
}


@dataclass(frozen=True)
class StationSlotDemand:
    """Eligible cocoon station slot participating in bale quota division."""

    batch_id: str
    station_code: str
    grade: str
    rank_score: float
    max_available_bales: int
    min_guarantee_bales: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StationSlotDemand":
        return cls(
            batch_id=str(raw["batch_id"]),
            station_code=str(raw["station_code"]).upper(),
            grade=str(raw.get("grade", "GRADE_A")).upper(),
            rank_score=float(raw["rank_score"]),
            max_available_bales=int(raw["max_available_bales"]),
            min_guarantee_bales=int(raw.get("min_guarantee_bales", 0)),
        )


@dataclass(frozen=True)
class QuotaAllocationLine:
    """Single station slot quota assignment."""

    batch_id: str
    station_code: str
    grade: str
    raw_share: float
    allocated_bales: int
    remainder: float
    capped: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "station_code": self.station_code,
            "grade": self.grade,
            "raw_share": self.raw_share,
            "allocated_bales": self.allocated_bales,
            "remainder": self.remainder,
            "capped": self.capped,
        }


@dataclass(frozen=True)
class QuotaPlan:
    """Conservation-checked bale quota plan across station grade slots."""

    target_bales: int
    effective_target_bales: int
    total_allocated_bales: int
    unfilled_bales: int
    conservation_ok: bool
    status_code: str
    allocations: tuple[QuotaAllocationLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_bales": self.target_bales,
            "effective_target_bales": self.effective_target_bales,
            "total_allocated_bales": self.total_allocated_bales,
            "unfilled_bales": self.unfilled_bales,
            "conservation_ok": self.conservation_ok,
            "status_code": self.status_code,
            "allocations": [line.to_dict() for line in self.allocations],
        }
