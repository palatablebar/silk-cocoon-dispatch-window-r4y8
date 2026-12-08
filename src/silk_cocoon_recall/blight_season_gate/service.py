"""Order-independent priority arbitration for blight quarantine, moisture, and drying timeout."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Callable, Iterable, Sequence

from .contracts import (
    GateBatchInput,
    GateBatchSummary,
    GateRulePriority,
    GateVerdict,
    QuarantinePolicy,
    RULE_DRYING_TIMEOUT_REJECT,
    RULE_EPIDEMIC_QUARANTINE,
    RULE_GRADE_MATCH,
    RULE_GRADE_MISMATCH_REJECT,
    RULE_MOLD_MOISTURE_REJECT,
    RuleMatch,
)

RuleEvaluator = Callable[
    [GateBatchInput, QuarantinePolicy, str, float, float, float],
    RuleMatch | None,
]

_GATE_CACHE_LOCK = threading.RLock()
_GATE_CACHE: dict[str, GateBatchSummary] = {}
_GATE_ACTIVE_CONFIG_HASH: str = ""
_GATE_INVALIDATION_COUNT: int = 0


def invalidate_cache(new_config_hash: str | None = None) -> int:
    """Invalidate cached gate verdicts when quarantine policy changes."""
    global _GATE_ACTIVE_CONFIG_HASH, _GATE_INVALIDATION_COUNT
    with _GATE_CACHE_LOCK:
        cleared = len(_GATE_CACHE)
        _GATE_CACHE.clear()
        if new_config_hash is not None:
            _GATE_ACTIVE_CONFIG_HASH = new_config_hash
        _GATE_INVALIDATION_COUNT += 1
        return cleared


def get_cache_stats() -> dict[str, object]:
    """Return current gate cache size, bound config_hash, and invalidation count."""
    with _GATE_CACHE_LOCK:
        return {
            "entries": len(_GATE_CACHE),
            "active_config_hash": _GATE_ACTIVE_CONFIG_HASH,
            "invalidation_count": _GATE_INVALIDATION_COUNT,
        }


def eval_epidemic_quarantine(
    batch: GateBatchInput,
    policy: QuarantinePolicy,
    target_season: str,
    req_min_reelable: float,
    req_min_unwinding: float,
    req_max_moisture: float,
) -> RuleMatch | None:
    """Check pebrine/muscardine disease flags and quarantined production region."""
    del target_season, req_min_reelable, req_min_unwinding, req_max_moisture
    hit_diseases = sorted(d for d in batch.epidemic_diseases if d in policy.quarantined_diseases)
    region_banned = batch.region_code in policy.quarantined_regions
    if not hit_diseases and not region_banned:
        return None
    reasons: list[str] = []
    if region_banned:
        reasons.append(f"region={batch.region_code}")
    if hit_diseases:
        reasons.append(f"diseases={','.join(hit_diseases)}")
    return RuleMatch(
        rule_name=RULE_EPIDEMIC_QUARANTINE,
        priority=int(GateRulePriority.EPIDEMIC_QUARANTINE),
        is_rejection=True,
        detail=f"Epidemic quarantine triggered ({'; '.join(reasons)})",
    )


def eval_mold_moisture(
    batch: GateBatchInput,
    policy: QuarantinePolicy,
    target_season: str,
    req_min_reelable: float,
    req_min_unwinding: float,
    req_max_moisture: float,
) -> RuleMatch | None:
    """Check mold/mildew moisture ceiling against both policy and procurement limit."""
    del target_season, req_min_reelable, req_min_unwinding
    effective_ceiling = min(policy.moisture_reject_pct, req_max_moisture)
    if batch.moisture_pct <= effective_ceiling:
        return None
    return RuleMatch(
        rule_name=RULE_MOLD_MOISTURE_REJECT,
        priority=int(GateRulePriority.MOLD_MOISTURE_REJECT),
        is_rejection=True,
        detail=f"Moisture {batch.moisture_pct:.2f}% exceeds ceiling {effective_ceiling:.2f}%",
    )


def eval_drying_timeout(
    batch: GateBatchInput,
    policy: QuarantinePolicy,
    target_season: str,
    req_min_reelable: float,
    req_min_unwinding: float,
    req_max_moisture: float,
) -> RuleMatch | None:
    """Check fresh cocoon oven-drying SLA window."""
    del target_season, req_min_reelable, req_min_unwinding, req_max_moisture
    limit = min(policy.drying_limit_hours, batch.drying_max_hours)
    if batch.drying_hours_elapsed <= limit:
        return None
    return RuleMatch(
        rule_name=RULE_DRYING_TIMEOUT_REJECT,
        priority=int(GateRulePriority.DRYING_TIMEOUT_REJECT),
        is_rejection=True,
        detail=f"Drying elapsed {batch.drying_hours_elapsed:.1f}h exceeds limit {limit:.1f}h",
    )


def eval_grade_match(
    batch: GateBatchInput,
    policy: QuarantinePolicy,
    target_season: str,
    req_min_reelable: float,
    req_min_unwinding: float,
    req_max_moisture: float,
) -> RuleMatch | None:
    """Evaluate cocoon season, reelable rate, and unwinding rate grade eligibility."""
    del req_max_moisture
    min_reel = max(policy.min_reelable_rate, req_min_reelable)
    min_unwind = max(policy.min_unwinding_rate, req_min_unwinding)
    season_ok = target_season in {"", "ANY"} or batch.season == target_season
    if season_ok and batch.reelable_rate >= min_reel and batch.unwinding_rate >= min_unwind:
        return RuleMatch(
            rule_name=RULE_GRADE_MATCH,
            priority=int(GateRulePriority.GRADE_MATCH),
            is_rejection=False,
            detail=(
                f"Grade {batch.grade} matched (reelable={batch.reelable_rate:.3f}, "
                f"unwinding={batch.unwinding_rate:.3f})"
            ),
        )
    failures: list[str] = []
    if not season_ok:
        failures.append(f"season={batch.season}!=target({target_season})")
    if batch.reelable_rate < min_reel:
        failures.append(f"reelable={batch.reelable_rate:.3f}<{min_reel:.3f}")
    if batch.unwinding_rate < min_unwind:
        failures.append(f"unwinding={batch.unwinding_rate:.3f}<{min_unwind:.3f}")
    return RuleMatch(
        rule_name=RULE_GRADE_MISMATCH_REJECT,
        priority=int(GateRulePriority.GRADE_MISMATCH_REJECT),
        is_rejection=True,
        detail=f"Grade criteria unmet ({', '.join(failures)})",
    )


DEFAULT_RULE_EVALUATORS: tuple[RuleEvaluator, ...] = (
    eval_epidemic_quarantine,
    eval_mold_moisture,
    eval_drying_timeout,
    eval_grade_match,
)


def arbitrate_single_batch(
    batch: GateBatchInput,
    policy: QuarantinePolicy,
    target_season: str = "ANY",
    req_min_reelable: float = 0.0,
    req_min_unwinding: float = 0.0,
    req_max_moisture: float = 40.0,
    rule_evaluators: Sequence[RuleEvaluator] | None = None,
) -> GateVerdict:
    """Evaluate all gate rules and pick deterministic highest-priority outcome."""
    evaluators = tuple(rule_evaluators) if rule_evaluators is not None else DEFAULT_RULE_EVALUATORS
    matches: list[RuleMatch] = []
    for evaluator in evaluators:
        finding = evaluator(
            batch,
            policy,
            target_season.upper(),
            req_min_reelable,
            req_min_unwinding,
            req_max_moisture,
        )
        if finding is not None:
            matches.append(finding)

    if not matches:
        return GateVerdict(
            batch_id=batch.batch_id,
            station_code=batch.station_code,
            allowed=True,
            winning_rule=RULE_GRADE_MATCH,
            winning_priority=int(GateRulePriority.GRADE_MATCH),
            matched_rules=(RULE_GRADE_MATCH,),
            conflict_detected=False,
            reason_detail="No blocking rules matched",
        )

    ordered = sorted(matches, key=lambda m: (-m.priority, m.rule_name))
    winner = ordered[0]
    rejection_count = sum(1 for m in ordered if m.is_rejection)
    has_grade_pass = any(not m.is_rejection for m in ordered)
    conflict_detected = rejection_count > 1 or (rejection_count >= 1 and has_grade_pass)
    return GateVerdict(
        batch_id=batch.batch_id,
        station_code=batch.station_code,
        allowed=not winner.is_rejection,
        winning_rule=winner.rule_name,
        winning_priority=winner.priority,
        matched_rules=tuple(m.rule_name for m in ordered),
        conflict_detected=conflict_detected,
        reason_detail=winner.detail,
    )


def _compute_cache_key(
    batches: Sequence[GateBatchInput],
    policy: QuarantinePolicy,
    target_season: str,
    req_min_reelable: float,
    req_min_unwinding: float,
    req_max_moisture: float,
) -> str:
    payload = {
        "config_hash": policy.config_hash,
        "target_season": target_season.upper(),
        "req": [round(req_min_reelable, 6), round(req_min_unwinding, 6), round(req_max_moisture, 6)],
        "batches": [
            [
                b.batch_id,
                b.region_code,
                b.season,
                b.reelable_rate,
                b.unwinding_rate,
                b.moisture_pct,
                b.drying_hours_elapsed,
                b.drying_max_hours,
                list(b.epidemic_diseases),
            ]
            for b in batches
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def arbitrate_batches(
    batches: Iterable[GateBatchInput],
    policy: QuarantinePolicy,
    target_season: str = "ANY",
    req_min_reelable: float = 0.0,
    req_min_unwinding: float = 0.0,
    req_max_moisture: float = 40.0,
    rule_evaluators: Sequence[RuleEvaluator] | None = None,
    use_cache: bool = True,
) -> GateBatchSummary:
    """Arbitrate all candidate batches with config_hash-bound caching."""
    global _GATE_ACTIVE_CONFIG_HASH
    batch_list = list(batches)
    cache_key = _compute_cache_key(
        batch_list,
        policy,
        target_season,
        req_min_reelable,
        req_min_unwinding,
        req_max_moisture,
    )
    if use_cache and rule_evaluators is None:
        with _GATE_CACHE_LOCK:
            if _GATE_ACTIVE_CONFIG_HASH != policy.config_hash:
                _GATE_CACHE.clear()
                _GATE_ACTIVE_CONFIG_HASH = policy.config_hash
            cached = _GATE_CACHE.get(cache_key)
            if cached is not None:
                return GateBatchSummary(
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    passed_batch_ids=cached.passed_batch_ids,
                    rejected_batch_ids=cached.rejected_batch_ids,
                    verdicts=cached.verdicts,
                )

    verdicts = tuple(
        arbitrate_single_batch(
            batch=b,
            policy=policy,
            target_season=target_season,
            req_min_reelable=req_min_reelable,
            req_min_unwinding=req_min_unwinding,
            req_max_moisture=req_max_moisture,
            rule_evaluators=rule_evaluators,
        )
        for b in batch_list
    )
    passed = tuple(v.batch_id for v in verdicts if v.allowed)
    rejected = tuple(v.batch_id for v in verdicts if not v.allowed)
    summary = GateBatchSummary(
        config_hash=policy.config_hash,
        cache_hit=False,
        passed_batch_ids=passed,
        rejected_batch_ids=rejected,
        verdicts=verdicts,
    )
    if use_cache and rule_evaluators is None:
        with _GATE_CACHE_LOCK:
            _GATE_ACTIVE_CONFIG_HASH = policy.config_hash
            _GATE_CACHE[cache_key] = summary
    return summary
