"""Contracts for SHA-256 hash-chained cocoon dispatch audit ledger and atomic exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_DECISIONS = frozenset({"RELEASED", "BLOCKED", "QUOTA_ASSIGNED"})


@dataclass(frozen=True)
class DispatchRecordInput:
    """Audit event submitted to cocoon_dispatch_log."""

    entry_id: str
    batch_id: str
    station_code: str
    decision: str
    reason_code: str
    config_hash: str
    bales: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalized_payload(self) -> dict[str, Any]:
        if self.decision not in VALID_DECISIONS:
            raise ValueError(f"Unsupported dispatch decision: {self.decision}")
        if self.bales < 0:
            raise ValueError(f"bales cannot be negative: {self.bales}")
        return {
            "bales": int(self.bales),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DispatchLedgerEntry:
    """Persisted SHA-256 hash-chained ledger record."""

    seq: int
    entry_id: str
    batch_id: str
    station_code: str
    decision: str
    reason_code: str
    config_hash: str
    payload_json: str
    prev_hash: str
    entry_hash: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "entry_id": self.entry_id,
            "batch_id": self.batch_id,
            "station_code": self.station_code,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "config_hash": self.config_hash,
            "payload_json": self.payload_json,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ChainVerifyResult:
    """Verification report across the full dispatch ledger hash chain."""

    valid: bool
    total_entries: int
    head_hash: str
    broken_seq: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "head_hash": self.head_hash,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DispatchSummaryView:
    """Cached config_hash-bound summary of released vs blocked cocoon dispatches."""

    config_hash: str
    cache_hit: bool
    total_entries: int
    released_count: int
    blocked_count: int
    quota_assigned_count: int
    total_bales_allocated: int
    chain_valid: bool
    entries: tuple[DispatchLedgerEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "total_entries": self.total_entries,
            "released_count": self.released_count,
            "blocked_count": self.blocked_count,
            "quota_assigned_count": self.quota_assigned_count,
            "total_bales_allocated": self.total_bales_allocated,
            "chain_valid": self.chain_valid,
            "entries": [e.to_dict() for e in self.entries],
        }
