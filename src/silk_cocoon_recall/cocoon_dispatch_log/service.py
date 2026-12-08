"""SHA-256 hash-chained dispatch audit log, config_hash cache, and atomic JSON export."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Iterable

from silk_cocoon_recall.silk_wal_db import (
    GENESIS_HASH,
    SilkWalDatabase,
    compute_ledger_entry_hash,
)
from .contracts import (
    ChainVerifyResult,
    DispatchLedgerEntry,
    DispatchRecordInput,
    DispatchSummaryView,
)

_DISPATCH_CACHE_LOCK = threading.RLock()
_DISPATCH_CACHE: dict[str, DispatchSummaryView] = {}
_DISPATCH_ACTIVE_CONFIG_HASH: str = ""
_DISPATCH_INVALIDATION_COUNT: int = 0


def invalidate_cache(new_config_hash: str | None = None) -> int:
    """Invalidate cached dispatch chain views when ban registry updates config_hash."""
    global _DISPATCH_ACTIVE_CONFIG_HASH, _DISPATCH_INVALIDATION_COUNT
    with _DISPATCH_CACHE_LOCK:
        cleared = len(_DISPATCH_CACHE)
        _DISPATCH_CACHE.clear()
        if new_config_hash is not None:
            _DISPATCH_ACTIVE_CONFIG_HASH = new_config_hash
        _DISPATCH_INVALIDATION_COUNT += 1
        return cleared


def get_cache_stats() -> dict[str, object]:
    """Return dispatch log cache size, active config_hash, and invalidation count."""
    with _DISPATCH_CACHE_LOCK:
        return {
            "entries": len(_DISPATCH_CACHE),
            "active_config_hash": _DISPATCH_ACTIVE_CONFIG_HASH,
            "invalidation_count": _DISPATCH_INVALIDATION_COUNT,
        }


def _row_to_entry(row: dict[str, Any]) -> DispatchLedgerEntry:
    return DispatchLedgerEntry(
        seq=int(row["seq"]),
        entry_id=str(row["entry_id"]),
        batch_id=str(row["batch_id"]),
        station_code=str(row["station_code"]),
        decision=str(row["decision"]),
        reason_code=str(row["reason_code"]),
        config_hash=str(row["config_hash"]),
        payload_json=str(row["payload_json"]),
        prev_hash=str(row["prev_hash"]),
        entry_hash=str(row["entry_hash"]),
        created_at=str(row["created_at"]),
    )


def record_dispatch_event(
    db: SilkWalDatabase,
    record: DispatchRecordInput,
) -> DispatchLedgerEntry:
    """Persist a single hash-chained dispatch verdict and invalidate stale view cache."""
    payload = record.normalized_payload()
    row = db.append_dispatch_entry_tx(
        entry_id=record.entry_id,
        batch_id=record.batch_id,
        station_code=record.station_code,
        decision=record.decision,
        reason_code=record.reason_code,
        config_hash=record.config_hash,
        payload=payload,
    )
    with _DISPATCH_CACHE_LOCK:
        _DISPATCH_CACHE.clear()
    return _row_to_entry(row)


def record_dispatch_batch(
    db: SilkWalDatabase,
    records: Iterable[DispatchRecordInput],
) -> tuple[DispatchLedgerEntry, ...]:
    """Persist multiple dispatch records in deterministic sequence."""
    written: list[DispatchLedgerEntry] = []
    for rec in records:
        written.append(record_dispatch_event(db, rec))
    return tuple(written)


def verify_dispatch_chain(db: SilkWalDatabase) -> ChainVerifyResult:
    """Verify full SHA-256 hash chain integrity from genesis to tail."""
    rows = db.read_dispatch_entries()
    if not rows:
        return ChainVerifyResult(
            valid=True,
            total_entries=0,
            head_hash=GENESIS_HASH,
            broken_seq=None,
            reason="EMPTY_CHAIN",
        )
    expected_prev = GENESIS_HASH
    for row in rows:
        seq = int(row["seq"])
        if str(row["prev_hash"]) != expected_prev:
            return ChainVerifyResult(
                valid=False,
                total_entries=len(rows),
                head_hash=expected_prev,
                broken_seq=seq,
                reason=f"prev_hash mismatch at seq={seq}",
            )
        recomputed = compute_ledger_entry_hash(
            prev_hash=str(row["prev_hash"]),
            entry_id=str(row["entry_id"]),
            batch_id=str(row["batch_id"]),
            station_code=str(row["station_code"]),
            decision=str(row["decision"]),
            reason_code=str(row["reason_code"]),
            config_hash=str(row["config_hash"]),
            payload_json=str(row["payload_json"]),
        )
        if recomputed != str(row["entry_hash"]):
            return ChainVerifyResult(
                valid=False,
                total_entries=len(rows),
                head_hash=str(row["entry_hash"]),
                broken_seq=seq,
                reason=f"entry_hash tamper detected at seq={seq}",
            )
        expected_prev = recomputed
    return ChainVerifyResult(
        valid=True,
        total_entries=len(rows),
        head_hash=expected_prev,
        broken_seq=None,
        reason="CHAIN_INTACT",
    )


def summarize_dispatch_view(
    db: SilkWalDatabase,
    config_hash: str,
    filter_by_config_hash: bool = False,
    use_cache: bool = True,
) -> DispatchSummaryView:
    """Return config_hash-cached summary and chain validation status."""
    global _DISPATCH_ACTIVE_CONFIG_HASH
    cache_key = f"{config_hash}:{'filtered' if filter_by_config_hash else 'all'}"
    if use_cache:
        with _DISPATCH_CACHE_LOCK:
            if _DISPATCH_ACTIVE_CONFIG_HASH != config_hash:
                _DISPATCH_CACHE.clear()
                _DISPATCH_ACTIVE_CONFIG_HASH = config_hash
            cached = _DISPATCH_CACHE.get(cache_key)
            if cached is not None:
                return DispatchSummaryView(
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    total_entries=cached.total_entries,
                    released_count=cached.released_count,
                    blocked_count=cached.blocked_count,
                    quota_assigned_count=cached.quota_assigned_count,
                    total_bales_allocated=cached.total_bales_allocated,
                    chain_valid=cached.chain_valid,
                    entries=cached.entries,
                )

    rows = db.read_dispatch_entries(config_hash=config_hash if filter_by_config_hash else None)
    entries = tuple(_row_to_entry(r) for r in rows)
    verify = verify_dispatch_chain(db)

    released = 0
    blocked = 0
    quota_cnt = 0
    total_bales = 0
    for entry in entries:
        if entry.decision == "RELEASED":
            released += 1
        elif entry.decision == "BLOCKED":
            blocked += 1
        elif entry.decision == "QUOTA_ASSIGNED":
            quota_cnt += 1
        try:
            payload_obj = json.loads(entry.payload_json)
            total_bales += int(payload_obj.get("bales", 0))
        except (ValueError, TypeError):
            pass

    view = DispatchSummaryView(
        config_hash=config_hash,
        cache_hit=False,
        total_entries=len(entries),
        released_count=released,
        blocked_count=blocked,
        quota_assigned_count=quota_cnt,
        total_bales_allocated=total_bales,
        chain_valid=verify.valid,
        entries=entries,
    )
    if use_cache:
        with _DISPATCH_CACHE_LOCK:
            _DISPATCH_ACTIVE_CONFIG_HASH = config_hash
            _DISPATCH_CACHE[cache_key] = view
    return view


def export_dispatch_chain_atomic(
    db: SilkWalDatabase,
    output_path: str | Path,
    config_hash: str,
) -> Path:
    """Atomically export full dispatch audit ledger to JSON using fsync + os.replace."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    verify = verify_dispatch_chain(db)
    rows = db.read_dispatch_entries()
    document = {
        "active_config_hash": config_hash,
        "chain_verification": verify.to_dict(),
        "entries": [_row_to_entry(r).to_dict() for r in rows],
    }
    serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".dispatch_", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest
