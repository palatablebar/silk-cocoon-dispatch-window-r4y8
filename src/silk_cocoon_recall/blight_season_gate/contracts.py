"""Contracts for epidemic quarantine, mold moisture, and drying timeout arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class GateRulePriority(IntEnum):
    """Explicit strict total order for quarantine and quality gate arbitration."""

    EPIDEMIC_QUARANTINE = 100
    MOLD_MOISTURE_REJECT = 80
    DRYING_TIMEOUT_REJECT = 60
    GRADE_MISMATCH_REJECT = 40
    GRADE_MATCH = 20


RULE_EPIDEMIC_QUARANTINE = "EPIDEMIC_QUARANTINE"
RULE_MOLD_MOISTURE_REJECT = "MOLD_MOISTURE_REJECT"
RULE_DRYING_TIMEOUT_REJECT = "DRYING_TIMEOUT_REJECT"
RULE_GRADE_MISMATCH_REJECT = "GRADE_MISMATCH_REJECT"
RULE_GRADE_MATCH = "GRADE_MATCH"


@dataclass(frozen=True)
class QuarantinePolicy:
    """Active quarantine, moisture, drying-window, and grade threshold policy."""

    version: int
    config_hash: str
    quarantined_regions: frozenset[str]
    quarantined_diseases: frozenset[str]
    moisture_reject_pct: float
    drying_limit_hours: float
    min_reelable_rate: float = 0.85
    min_unwinding_rate: float = 0.70

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "QuarantinePolicy":
        return cls(
            version=int(raw.get("version", 1)),
            config_hash=str(raw.get("config_hash", "default-policy")),
            quarantined_regions=frozenset(
                str(r).strip().upper() for r in raw.get("quarantined_regions", []) if str(r).strip()
            ),
            quarantined_diseases=frozenset(
                str(d).strip().upper() for d in raw.get("quarantined_diseases", []) if str(d).strip()
            ),
            moisture_reject_pct=float(raw.get("moisture_reject_pct", 13.5)),
            drying_limit_hours=float(raw.get("drying_limit_hours", 24.0)),
            min_reelable_rate=float(raw.get("min_reelable_rate", 0.85)),
            min_unwinding_rate=float(raw.get("min_unwinding_rate", 0.70)),
        )


@dataclass(frozen=True)
class GateBatchInput:
    """Batch attributes evaluated by blight_season_gate."""

    batch_id: str
    station_code: str
    region_code: str
    season: str
    grade: str
    reelable_rate: float
    unwinding_rate: float
    moisture_pct: float
    drying_hours_elapsed: float
    drying_max_hours: float
    epidemic_diseases: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GateBatchInput":
        return cls(
            batch_id=str(raw["batch_id"]),
            station_code=str(raw["station_code"]).upper(),
            region_code=str(raw["region_code"]).upper(),
            season=str(raw["season"]).upper(),
            grade=str(raw.get("grade", "GRADE_A")).upper(),
            reelable_rate=float(raw["reelable_rate"]),
            unwinding_rate=float(raw["unwinding_rate"]),
            moisture_pct=float(raw["moisture_pct"]),
            drying_hours_elapsed=float(raw.get("drying_hours_elapsed", 12.0)),
            drying_max_hours=float(raw.get("drying_max_hours", 24.0)),
            epidemic_diseases=tuple(
                str(d).strip().upper() for d in raw.get("epidemic_diseases", []) if str(d).strip()
            ),
        )


@dataclass(frozen=True)
class RuleMatch:
    """Single rule evaluation finding before priority arbitration."""

    rule_name: str
    priority: int
    is_rejection: bool
    detail: str


@dataclass(frozen=True)
class GateVerdict:
    """Deterministic arbitration verdict for one cocoon batch."""

    batch_id: str
    station_code: str
    allowed: bool
    winning_rule: str
    winning_priority: int
    matched_rules: tuple[str, ...]
    conflict_detected: bool
    reason_detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "station_code": self.station_code,
            "allowed": self.allowed,
            "winning_rule": self.winning_rule,
            "winning_priority": self.winning_priority,
            "matched_rules": list(self.matched_rules),
            "conflict_detected": self.conflict_detected,
            "reason_detail": self.reason_detail,
        }


@dataclass(frozen=True)
class GateBatchSummary:
    """Aggregated gate outcome bound to a specific policy config_hash."""

    config_hash: str
    cache_hit: bool
    passed_batch_ids: tuple[str, ...]
    rejected_batch_ids: tuple[str, ...]
    verdicts: tuple[GateVerdict, ...]
