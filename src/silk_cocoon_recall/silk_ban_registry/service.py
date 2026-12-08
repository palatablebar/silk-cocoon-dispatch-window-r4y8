"""Optimistic-lock ban edition registry with downstream cache invalidation broadcast."""

from __future__ import annotations

from typing import Any, Callable

from silk_cocoon_recall.blight_season_gate.service import (
    invalidate_cache as invalidate_gate_cache,
)
from silk_cocoon_recall.cocoon_dispatch_log.service import (
    invalidate_cache as invalidate_dispatch_cache,
)
from silk_cocoon_recall.silk_ips_ranker.service import (
    invalidate_cache as invalidate_ranker_cache,
)
from silk_cocoon_recall.silk_wal_db import (
    EditionNotFoundError,
    SilkWalDatabase,
    StaleEditionConflictError,
)
from .contracts import BanEditionInput, BanEditionSnapshot, PublishResult

DownstreamInvalidator = Callable[[str], int]

_EXTRA_LISTENERS: dict[str, DownstreamInvalidator] = {}


def register_invalidation_listener(name: str, callback: DownstreamInvalidator) -> None:
    """Register an optional additional cache invalidation subscriber."""
    _EXTRA_LISTENERS[name] = callback


def clear_invalidation_listeners() -> None:
    """Remove custom subscribers (used in isolated tests)."""
    _EXTRA_LISTENERS.clear()


def unregister_invalidation_listener(name: str) -> None:
    """Remove a previously registered downstream invalidation subscriber."""
    _EXTRA_LISTENERS.pop(name, None)


def broadcast_cache_invalidation(new_config_hash: str) -> tuple[str, ...]:
    """Invalidate blight_season_gate, silk_ips_ranker, and cocoon_dispatch_log caches."""
    invalidated: list[str] = []
    invalidate_gate_cache(new_config_hash)
    invalidated.append("blight_season_gate")
    invalidate_ranker_cache(new_config_hash)
    invalidated.append("silk_ips_ranker")
    invalidate_dispatch_cache(new_config_hash)
    invalidated.append("cocoon_dispatch_log")
    for name, fn in sorted(_EXTRA_LISTENERS.items()):
        fn(new_config_hash)
        invalidated.append(name)
    return tuple(invalidated)


def initialize_ban_registry(
    db: SilkWalDatabase,
    seed_policy: dict[str, Any],
) -> BanEditionSnapshot:
    """Ensure baseline quarantine policy is persisted in SQLite WAL."""
    row = db.ensure_seed_edition(seed_policy)
    return BanEditionSnapshot.from_dict(row)


def get_active_ban_edition(db: SilkWalDatabase) -> BanEditionSnapshot:
    """Load currently active quarantine policy snapshot."""
    return BanEditionSnapshot.from_dict(db.get_active_edition())


def list_ban_editions(db: SilkWalDatabase) -> list[BanEditionSnapshot]:
    """List all persisted ban editions ordered newest first."""
    return [BanEditionSnapshot.from_dict(item) for item in db.list_editions()]


def publish_ban_edition(
    db: SilkWalDatabase,
    edition_input: BanEditionInput,
) -> PublishResult:
    """Publish a new quarantine policy under BEGIN IMMEDIATE optimistic lock."""
    try:
        row, prev_version = db.publish_edition_tx(
            expected_version=edition_input.expected_version,
            quarantined_regions=edition_input.quarantined_regions,
            quarantined_diseases=edition_input.quarantined_diseases,
            moisture_reject_pct=edition_input.moisture_reject_pct,
            drying_limit_hours=edition_input.drying_limit_hours,
            min_reelable_rate=edition_input.min_reelable_rate,
            min_unwinding_rate=edition_input.min_unwinding_rate,
            reason=edition_input.reason,
            actor=edition_input.actor,
        )
    except StaleEditionConflictError as exc:
        return PublishResult(
            accepted=False,
            status_code="STALE_VERSION_CONFLICT",
            snapshot=get_active_ban_edition(db),
            previous_version=exc.actual_version,
            invalidated_caches=(),
            error_message=str(exc),
        )

    snap = BanEditionSnapshot.from_dict(row)
    invalidated = broadcast_cache_invalidation(snap.config_hash)
    return PublishResult(
        accepted=True,
        status_code="PUBLISHED",
        snapshot=snap,
        previous_version=prev_version,
        invalidated_caches=invalidated,
        error_message="",
    )


def rollback_ban_edition(
    db: SilkWalDatabase,
    expected_version: int,
    target_version: int,
    reason: str = "rollback to prior baseline",
    actor: str = "quarantine-supervisor",
) -> PublishResult:
    """Roll back active quarantine policy to a historical edition under optimistic lock."""
    try:
        row, prev_version = db.rollback_edition_tx(
            expected_version=int(expected_version),
            target_version=int(target_version),
            reason=reason.strip() or "rollback",
            actor=actor.strip() or "quarantine-supervisor",
        )
    except StaleEditionConflictError as exc:
        return PublishResult(
            accepted=False,
            status_code="STALE_VERSION_CONFLICT",
            snapshot=get_active_ban_edition(db),
            previous_version=exc.actual_version,
            invalidated_caches=(),
            error_message=str(exc),
        )
    except EditionNotFoundError as exc:
        return PublishResult(
            accepted=False,
            status_code="TARGET_EDITION_NOT_FOUND",
            snapshot=get_active_ban_edition(db),
            previous_version=None,
            invalidated_caches=(),
            error_message=str(exc),
        )

    snap = BanEditionSnapshot.from_dict(row)
    invalidated = broadcast_cache_invalidation(snap.config_hash)
    return PublishResult(
        accepted=True,
        status_code="ROLLED_BACK",
        snapshot=snap,
        previous_version=prev_version,
        invalidated_caches=invalidated,
        error_message="",
    )
