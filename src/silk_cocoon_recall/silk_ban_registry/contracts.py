"""Contracts for optimistic-locked cocoon quarantine edition registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BanEditionInput:
    """Input payload for publishing a new quarantine and moisture threshold edition."""

    expected_version: int
    quarantined_regions: tuple[str, ...]
    quarantined_diseases: tuple[str, ...]
    moisture_reject_pct: float
    drying_limit_hours: float
    min_reelable_rate: float = 0.86
    min_unwinding_rate: float = 0.70
    reason: str = "policy update"
    actor: str = "dispatch-admin"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BanEditionInput":
        moisture = float(raw["moisture_reject_pct"])
        drying = float(raw["drying_limit_hours"])
        min_reel = float(raw.get("min_reelable_rate", 0.86))
        min_unwind = float(raw.get("min_unwinding_rate", 0.70))
        if not (0.0 < moisture <= 40.0):
            raise ValueError(f"moisture_reject_pct out of range (0, 40]: {moisture}")
        if not (0.0 < drying <= 240.0):
            raise ValueError(f"drying_limit_hours out of range (0, 240]: {drying}")
        if not (0.0 <= min_reel <= 1.0) or not (0.0 <= min_unwind <= 1.0):
            raise ValueError("min_reelable_rate and min_unwinding_rate must lie in [0, 1]")
        return cls(
            expected_version=int(raw["expected_version"]),
            quarantined_regions=tuple(
                str(r).strip().upper() for r in raw.get("quarantined_regions", []) if str(r).strip()
            ),
            quarantined_diseases=tuple(
                str(d).strip().upper() for d in raw.get("quarantined_diseases", []) if str(d).strip()
            ),
            moisture_reject_pct=moisture,
            drying_limit_hours=drying,
            min_reelable_rate=min_reel,
            min_unwinding_rate=min_unwind,
            reason=str(raw.get("reason", "policy update")).strip() or "policy update",
            actor=str(raw.get("actor", "dispatch-admin")).strip() or "dispatch-admin",
        )


@dataclass(frozen=True)
class BanEditionSnapshot:
    """Persisted quarantine policy edition snapshot."""

    version: int
    config_hash: str
    quarantined_regions: tuple[str, ...]
    quarantined_diseases: tuple[str, ...]
    moisture_reject_pct: float
    drying_limit_hours: float
    min_reelable_rate: float
    min_unwinding_rate: float
    reason: str
    actor: str
    restored_from_version: int | None
    created_at: str
    is_active: bool

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BanEditionSnapshot":
        return cls(
            version=int(raw["version"]),
            config_hash=str(raw["config_hash"]),
            quarantined_regions=tuple(raw.get("quarantined_regions", ())),
            quarantined_diseases=tuple(raw.get("quarantined_diseases", ())),
            moisture_reject_pct=float(raw["moisture_reject_pct"]),
            drying_limit_hours=float(raw["drying_limit_hours"]),
            min_reelable_rate=float(raw["min_reelable_rate"]),
            min_unwinding_rate=float(raw["min_unwinding_rate"]),
            reason=str(raw["reason"]),
            actor=str(raw["actor"]),
            restored_from_version=raw.get("restored_from_version"),
            created_at=str(raw["created_at"]),
            is_active=bool(raw["is_active"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "quarantined_regions": list(self.quarantined_regions),
            "quarantined_diseases": list(self.quarantined_diseases),
            "moisture_reject_pct": self.moisture_reject_pct,
            "drying_limit_hours": self.drying_limit_hours,
            "min_reelable_rate": self.min_reelable_rate,
            "min_unwinding_rate": self.min_unwinding_rate,
            "reason": self.reason,
            "actor": self.actor,
            "restored_from_version": self.restored_from_version,
            "created_at": self.created_at,
            "is_active": self.is_active,
        }


@dataclass(frozen=True)
class PublishResult:
    """Outcome of a quarantine edition publish or rollback operation."""

    accepted: bool
    status_code: str
    snapshot: BanEditionSnapshot | None
    previous_version: int | None
    invalidated_caches: tuple[str, ...]
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status_code": self.status_code,
            "snapshot": self.snapshot.to_dict() if self.snapshot else None,
            "previous_version": self.previous_version,
            "invalidated_caches": list(self.invalidated_caches),
            "error_message": self.error_message,
        }
