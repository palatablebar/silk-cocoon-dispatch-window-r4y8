"""Deterministic interception-order engine and SQLite-backed order registry.

The engine is a pure function of its request payload (plus the active ban
policy binding): identical 启运安排 (shipment arrangements) and rules always
produce identical batch dispositions and the same content-derived
``order_id``, so retries are idempotent.  The :class:`InterceptOrderStore`
persists issued orders in the shared SQLite WAL database and invalidates every
active order when the ban edition is published or rolled back.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
from typing import Any

from silk_cocoon_recall.blight_season_gate import (
    GateBatchInput,
    QuarantinePolicy,
    arbitrate_batches,
)
from silk_cocoon_recall.silk_ban_registry.service import (
    register_invalidation_listener,
    unregister_invalidation_listener,
)
from silk_cocoon_recall.silk_ips_ranker import RankerInputItem, rerank_batches
from silk_cocoon_recall.silk_wal_db import SilkWalDatabase, utc_now_iso

from .contracts import (
    DECISION_DISPATCH_ORIGINAL,
    DECISION_DISPATCH_SUBSTITUTE,
    DECISION_NO_FEASIBLE_BATCH,
    DECISION_WAIT_ORIGINAL,
    DISP_COLLISION_INTERCEPTED,
    DISP_DEADLINE_UNFEASIBLE,
    DISP_DRYING_EXCLUDED,
    DISP_GRADE_MISMATCH,
    DISP_MOISTURE_REJECTED,
    DISP_ORIGINAL_DEFERRED,
    DISP_QUARANTINE_BLOCKED,
    DISP_STANDBY,
    DISP_SUBSTITUTE_SELECTED,
    DISP_SUBSTITUTE_STANDBY,
    DISP_WAIT_ORIGINAL,
    DISP_DISPATCH_ORIGINAL,
    ORDER_STATUS_INVALIDATED,
    ORDER_STATUS_ISSUED,
    PLAN_DECLARED,
    PLAN_WAIT_BAN_LIFT,
    REASON_PRECEDENCE,
    ROLE_ORIGINAL,
    ROLE_SUBSTITUTE,
    BanTimeWindow,
    InterceptBatchInput,
    InterceptOrder,
    InterceptOrderLine,
    InterceptOrderRequest,
    _EPS_HOURS,
    round_hours,
)

# Gate drying rule name differs from the intercept-level extended check name.
_GATE_DRYING_RULE = "DRYING_TIMEOUT_REJECT"
_REASON_WAIT_FOR_LIFT = "WAIT_FOR_BAN_LIFT"
_REASON_ORIGINAL_READY = "ORIGINAL_SCHEDULE_FEASIBLE"
_REASON_SUBSTITUTE_RANKED = "SUBSTITUTE_IPS_SELECTED"
_REASON_NO_FEASIBLE = "NO_FEASIBLE_BATCH"
_REASON_BAN_CHANGED = "BAN_EDITION_CHANGED"


# ---------------------------------------------------------------------------
# Time-window geometry
# ---------------------------------------------------------------------------


def intervals_collide(
    depart_at: float,
    arrival_at: float,
    ban_start: float,
    ban_end: float,
) -> bool:
    """Return True when a journey interval has positive overlap with ``[start, end)``.

    The ban is effective at its start point and released at its end point, so
    intervals that only touch an endpoint (arrival == start or departure == end)
    do not collide.
    """
    overlap_start = max(float(depart_at), float(ban_start))
    overlap_end = min(float(arrival_at), float(ban_end))
    return overlap_end - overlap_start > _EPS_HOURS


@dataclass(frozen=True)
class _Plan:
    """Resolved dispatch plan for one batch."""

    kind: str
    depart_at: float
    transit_hours: float
    wait_hours: float
    arrival_at: float
    arrival_offset_hours: float
    ban_wait_hours: float
    collision: bool
    in_transit: bool


def resolve_declared_plan(
    batch: InterceptBatchInput,
    as_of: float,
    window: BanTimeWindow | None,
) -> _Plan:
    """Resolve the batch's declared 启运安排 into a timing plan."""
    arrangement = batch.shipment
    transit = max(0.0, float(arrangement.transit_hours))
    if arrangement.depart_at is not None:
        depart = float(arrangement.depart_at)
    else:
        depart = float(as_of) + max(0.0, float(arrangement.wait_hours))
    in_transit = (
        bool(arrangement.in_transit)
        if arrangement.in_transit is not None
        else depart <= float(as_of) + _EPS_HOURS
    )
    wait_hours = max(0.0, depart - float(as_of))
    arrival = depart + transit
    collision = (
        intervals_collide(depart, arrival, window.start_at, window.end_at)
        if window is not None
        else False
    )
    return _Plan(
        kind=PLAN_DECLARED,
        depart_at=round(depart, 9),
        transit_hours=transit,
        wait_hours=wait_hours,
        arrival_at=round(arrival, 9),
        arrival_offset_hours=round(arrival - float(as_of), 9),
        ban_wait_hours=0.0,
        collision=collision,
        in_transit=in_transit,
    )


def recover_wait_plan(declared: _Plan, as_of: float, window: BanTimeWindow | None) -> _Plan:
    """Reschedule a *planned* (not yet in-transit) colliding batch to ban lift."""
    if window is None or not declared.collision:
        return declared
    new_depart = max(declared.depart_at, float(window.end_at))
    ban_wait = max(0.0, float(window.end_at) - declared.depart_at)
    wait_hours = max(0.0, new_depart - float(as_of))
    arrival = new_depart + declared.transit_hours
    collision = intervals_collide(
        new_depart, arrival, window.start_at, window.end_at
    )
    kind = PLAN_WAIT_BAN_LIFT if new_depart > declared.depart_at + _EPS_HOURS else PLAN_DECLARED
    return _Plan(
        kind=kind,
        depart_at=round(new_depart, 9),
        transit_hours=declared.transit_hours,
        wait_hours=wait_hours,
        arrival_at=round(arrival, 9),
        arrival_offset_hours=round(arrival - float(as_of), 9),
        ban_wait_hours=round(ban_wait, 9),
        collision=collision,
        in_transit=declared.in_transit,
    )


# ---------------------------------------------------------------------------
# Deterministic fingerprint / order id
# ---------------------------------------------------------------------------


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def compute_fingerprint(request: InterceptOrderRequest) -> str:
    """SHA-256 over every decision input; equal inputs => equal fingerprint."""
    material = {
        "request_id": request.request_id,
        "destination_mill": request.destination_mill,
        "as_of": round(request.as_of, 9),
        "prep_deadline": None if request.prep_deadline is None else round(request.prep_deadline, 9),
        "prep_slack_hours": round(request.prep_slack_hours, 9),
        "ban_window": (
            None
            if request.ban_window is None
            else [round(request.ban_window.start_at, 9), round(request.ban_window.end_at, 9)]
        ),
        "original_batch_id": request.original_batch_id,
        "decision_mode": request.decision_mode,
        "target_bales": request.target_bales,
        "min_reelable_rate": request.min_reelable_rate,
        "min_unwinding_rate": request.min_unwinding_rate,
        "max_moisture_pct": request.max_moisture_pct,
        "idempotency_key": request.idempotency_key,
        "rules": {
            "config_hash": request.rules.config_hash,
            "version": request.rules.version,
            "regions": sorted(request.rules.quarantined_regions),
            "diseases": sorted(request.rules.quarantined_diseases),
            "moisture_reject_pct": round(request.rules.moisture_reject_pct, 6),
            "drying_limit_hours": round(request.rules.drying_limit_hours, 6),
            "min_reelable_rate": round(request.rules.min_reelable_rate, 6),
            "min_unwinding_rate": round(request.rules.min_unwinding_rate, 6),
            "target_season": request.rules.target_season,
            "req_max_moisture_pct": round(request.rules.req_max_moisture_pct, 6),
        },
        "candidates": [
            [
                c.batch_id,
                c.station_code,
                c.region_code,
                c.season,
                c.grade,
                c.reelable_rate,
                c.unwinding_rate,
                c.moisture_pct,
                c.drying_hours_elapsed,
                c.drying_max_hours,
                sorted(c.epidemic_diseases),
                c.available_bales,
                c.fulfillment_ratio,
                c.exposure_count,
                c.position_index,
                c.raw_quality_logit,
                c.rrf_score,
                list(c.quality_features),
                c.role,
                c.shipment.depart_at,
                c.shipment.transit_hours,
                c.shipment.wait_hours,
                c.shipment.in_transit,
            ]
            for c in request.candidates
        ],
    }
    return hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest()


def order_id_for_fingerprint(fingerprint: str) -> str:
    return f"IO-{fingerprint[:12].upper()}"


# ---------------------------------------------------------------------------
# Internal per-batch evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Evaluation:
    batch: InterceptBatchInput
    gate_allowed: bool
    matched_codes: tuple[str, ...]
    declared: _Plan
    effective: _Plan
    hard_collision: bool
    drying_limit: float
    drying_total: float
    drying_ok: bool
    timely: bool
    deadline_slack: float | None
    ranking_eligible: bool
    rank: int | None = None
    final_rank_score: float | None = None
    ips_weight: float | None = None
    calibrated_prob: float | None = None

    @property
    def primary_reason(self) -> str:
        codes = set(self.matched_codes)
        for code in REASON_PRECEDENCE:
            if code in codes:
                return code
        return "GRADE_MATCH"


def feasibility_blocker(ev: _Evaluation | None) -> str:
    """Return the concrete constraint that makes a batch's effective plan infeasible."""
    if ev is None:
        return "ORIGINAL_NOT_DECLARED"
    if not ev.gate_allowed:
        return ev.primary_reason
    if ev.hard_collision:
        return "BAN_WINDOW_COLLISION"
    if not ev.drying_ok:
        return "DRYING_LIMIT_EXCEEDED"
    if not ev.timely:
        return "PREP_DEADLINE_MISSED"
    return "OK"


def _disposition_for_reason(reason_code: str) -> str:
    return {
        "EPIDEMIC_QUARANTINE": DISP_QUARANTINE_BLOCKED,
        "BAN_WINDOW_COLLISION": DISP_COLLISION_INTERCEPTED,
        "MOLD_MOISTURE_REJECT": DISP_MOISTURE_REJECTED,
        "DRYING_LIMIT_EXCEEDED": DISP_DRYING_EXCLUDED,
        _GATE_DRYING_RULE: DISP_DRYING_EXCLUDED,
        "PREP_DEADLINE_MISSED": DISP_DEADLINE_UNFEASIBLE,
        "GRADE_MISMATCH_REJECT": DISP_GRADE_MISMATCH,
    }.get(reason_code, DISP_STANDBY)


def _evaluate_batches(
    request: InterceptOrderRequest,
    verdict_by_id: dict[str, Any],
    rank_by_id: dict[str, Any],
) -> dict[str, _Evaluation]:
    evaluations: dict[str, _Evaluation] = {}
    window = request.ban_window
    for batch in request.candidates:
        verdict = verdict_by_id[batch.batch_id]
        declared = resolve_declared_plan(batch, request.as_of, window)
        hard_collision = declared.collision and declared.in_transit

        if declared.collision and not hard_collision:
            effective = recover_wait_plan(declared, request.as_of, window)
        else:
            effective = declared

        drying_limit = min(float(request.rules.drying_limit_hours), float(batch.drying_max_hours))
        added_horizon = max(0.0, effective.arrival_offset_hours)
        drying_total = round(float(batch.drying_hours_elapsed) + added_horizon, 6)
        drying_ok = drying_total <= drying_limit + _EPS_HOURS

        if request.prep_deadline is None:
            timely = True
            deadline_slack: float | None = None
        else:
            allowed_arrival = request.prep_deadline - request.prep_slack_hours
            timely = effective.arrival_at <= allowed_arrival + _EPS_HOURS
            deadline_slack = round(request.prep_deadline - effective.arrival_at, 6)

        matched: list[str] = [code for code in verdict.matched_rules if code != "GRADE_MATCH"]
        if declared.collision:
            matched.append("BAN_WINDOW_COLLISION")
        if not drying_ok:
            matched.append("DRYING_LIMIT_EXCEEDED")
        if not timely and request.prep_deadline is not None:
            matched.append("PREP_DEADLINE_MISSED")
        # Deterministic de-duplication while preserving priority order.
        seen: set[str] = set()
        matched_tuple = tuple(code for code in matched if not (code in seen or seen.add(code)))  # type: ignore[func-returns-value]

        ranking_eligible = bool(verdict.allowed and not hard_collision and drying_ok)
        ranked = rank_by_id.get(batch.batch_id) if ranking_eligible else None

        evaluations[batch.batch_id] = _Evaluation(
            batch=batch,
            gate_allowed=bool(verdict.allowed),
            matched_codes=matched_tuple,
            declared=declared,
            effective=effective,
            hard_collision=hard_collision,
            drying_limit=round(drying_limit, 6),
            drying_total=drying_total,
            drying_ok=drying_ok,
            timely=timely,
            deadline_slack=deadline_slack,
            ranking_eligible=ranking_eligible,
            rank=int(ranked.rank) if ranked is not None else None,
            final_rank_score=float(ranked.final_rank_score) if ranked is not None else None,
            ips_weight=float(ranked.ips_weight) if ranked is not None else None,
            calibrated_prob=float(ranked.calibrated_prob) if ranked is not None else None,
        )
    return evaluations


# ---------------------------------------------------------------------------
# Order construction
# ---------------------------------------------------------------------------


def build_intercept_order(
    payload: dict[str, Any] | InterceptOrderRequest,
    policy: Any = None,
    *,
    use_ranker: bool = True,
) -> InterceptOrder:
    """Build the deterministic interception order for a procurement request.

    Accepts either a raw JSON-compatible payload dict or a normalized
    :class:`InterceptOrderRequest`.  ``policy`` is the active ban-edition
    snapshot (``QuarantinePolicy`` or a compatible object) used to bind the
    order to the current rule version/config hash.
    """
    request = (
        payload
        if isinstance(payload, InterceptOrderRequest)
        else InterceptOrderRequest.from_dict(payload, policy=policy)
    )
    fingerprint = compute_fingerprint(request)
    order_id = order_id_for_fingerprint(fingerprint)

    policy_obj = QuarantinePolicy(
        version=request.rules.version,
        config_hash=request.rules.config_hash,
        quarantined_regions=request.rules.quarantined_regions,
        quarantined_diseases=request.rules.quarantined_diseases,
        moisture_reject_pct=request.rules.moisture_reject_pct,
        drying_limit_hours=request.rules.drying_limit_hours,
        min_reelable_rate=request.rules.min_reelable_rate,
        min_unwinding_rate=request.rules.min_unwinding_rate,
    )
    gate_inputs = [
        GateBatchInput(
            batch_id=c.batch_id,
            station_code=c.station_code,
            region_code=c.region_code,
            season=c.season,
            grade=c.grade,
            reelable_rate=c.reelable_rate,
            unwinding_rate=c.unwinding_rate,
            moisture_pct=c.moisture_pct,
            drying_hours_elapsed=c.drying_hours_elapsed,
            drying_max_hours=c.drying_max_hours,
            epidemic_diseases=c.epidemic_diseases,
        )
        for c in request.candidates
    ]
    gate_summary = arbitrate_batches(
        batches=gate_inputs,
        policy=policy_obj,
        target_season=request.rules.target_season,
        req_min_reelable=request.min_reelable_rate,
        req_min_unwinding=request.min_unwinding_rate,
        req_max_moisture=request.max_moisture_pct,
    )
    verdict_by_id = {v.batch_id: v for v in gate_summary.verdicts}

    # IPS debiased ranking over exactly the schedule+drying eligible pool.
    # Resolve plans once without ranks, determine the eligible pool, run the
    # IPS ranker, then re-attach rank evidence to the evaluations.
    rank_result = None
    rank_by_id: dict[str, Any] = {}
    pre_eval = _evaluate_batches(request, verdict_by_id, {})
    if use_ranker:
        ranking_pool = [
            RankerInputItem(
                batch_id=ev.batch.batch_id,
                raw_logit=ev.batch.raw_quality_logit,
                rrf_score=ev.batch.rrf_score,
                exposure_count=ev.batch.exposure_count,
                position_index=ev.batch.position_index,
                quality_features=ev.batch.quality_features,
            )
            for ev in pre_eval.values()
            if ev.ranking_eligible
        ]
        if ranking_pool:
            rank_result = rerank_batches(
                items=ranking_pool,
                config_hash=request.rules.config_hash,
            )
            rank_by_id = {item.batch_id: item for item in rank_result.items}
        evaluations = _evaluate_batches(request, verdict_by_id, rank_by_id)
    else:
        evaluations = pre_eval

    original_id = request.original_batch_id
    original_eval = evaluations.get(original_id) if original_id else None

    # ---- Headline wait-vs-substitute decision ---------------------------
    decision = DECISION_NO_FEASIBLE_BATCH
    decision_reason = _REASON_NO_FEASIBLE
    selected_id: str | None = None
    decision_detail = ""
    decision_zh = ""

    original_feasible = original_eval is not None and original_eval.ranking_eligible and original_eval.timely

    # In PREFER_SUBSTITUTE mode a timely ranked substitute can win even when
    # the original is technically wait-feasible (protect prep time).
    preferred_substitute_id: str | None = None
    if request.decision_mode == "PREFER_SUBSTITUTE":
        for ranked in (rank_result.items if rank_result else ()):
            ev = evaluations[ranked.batch_id]
            if ranked.batch_id != original_id and ev.ranking_eligible and ev.timely:
                preferred_substitute_id = ranked.batch_id
                break

    if original_feasible and preferred_substitute_id is None:
        assert original_eval is not None
        if original_eval.effective.kind == PLAN_WAIT_BAN_LIFT:
            decision = DECISION_WAIT_ORIGINAL
            decision_reason = _REASON_WAIT_FOR_LIFT
        else:
            decision = DECISION_DISPATCH_ORIGINAL
            decision_reason = _REASON_ORIGINAL_READY
        selected_id = original_id
        decision_detail = _original_decision_detail(request, original_eval, wait=(decision == DECISION_WAIT_ORIGINAL))
        decision_zh = _original_decision_zh(request, original_eval, wait=(decision == DECISION_WAIT_ORIGINAL))
    else:
        # System decides to 调替补: pick the highest IPS-debiased timely,
        # schedule-eligible batch other than the original. Ranking order is
        # already deterministic (score desc, batch_id asc).
        substitute_id = preferred_substitute_id
        if substitute_id is None:
            for ranked in (rank_result.items if rank_result else ()):
                ev = evaluations[ranked.batch_id]
                if ranked.batch_id != original_id and ev.ranking_eligible and ev.timely:
                    substitute_id = ranked.batch_id
                    break
        if substitute_id is not None:
            sub_eval = evaluations[substitute_id]
            blocker = feasibility_blocker(original_eval)
            decision = DECISION_DISPATCH_SUBSTITUTE
            decision_reason = _REASON_SUBSTITUTE_RANKED
            selected_id = substitute_id
            decision_detail = (
                f"Original {original_id} not feasible in time (blocker={blocker}); "
                f"selected IPS-ranked substitute {substitute_id} "
                f"(arrival_offset={round_hours(sub_eval.effective.arrival_offset_hours)}h, "
                f"rank={sub_eval.rank}, score={sub_eval.final_rank_score})."
            )
            decision_zh = (
                f"原批 {original_id} 已无法在缫丝备料时限内可行抵厂（{_reason_zh(blocker)}），"
                f"系统改调 IPS 去偏排序首位替补 {substitute_id}，"
                f"预计抵厂耗时 {round_hours(sub_eval.effective.arrival_offset_hours)} 小时。"
            )
        else:
            decision = DECISION_NO_FEASIBLE_BATCH
            decision_reason = _REASON_NO_FEASIBLE
            blocker = feasibility_blocker(original_eval)
            decision_detail = (
                f"No batch satisfies ban window, drying limit and prep deadline; "
                f"original blocker={blocker}."
            )
            decision_zh = "没有批次同时满足禁调时窗、烘茧时限与缫丝备料截止要求，拦截单暂无可执行去向，需人工调度。"

    # ---- Build lines with decision-level disposition overrides ----------
    lines: list[InterceptOrderLine] = []
    for batch in request.candidates:
        ev = evaluations[batch.batch_id]
        disposition = _disposition_for_reason(ev.primary_reason)
        reason_code = ev.primary_reason
        selected = False

        if batch.batch_id == selected_id:
            selected = True
            if decision == DECISION_WAIT_ORIGINAL:
                disposition = DISP_WAIT_ORIGINAL
                reason_code = _REASON_WAIT_FOR_LIFT
            elif decision == DECISION_DISPATCH_ORIGINAL:
                disposition = DISP_DISPATCH_ORIGINAL
                reason_code = _REASON_ORIGINAL_READY
            elif decision == DECISION_DISPATCH_SUBSTITUTE:
                disposition = DISP_SUBSTITUTE_SELECTED
                reason_code = _REASON_SUBSTITUTE_RANKED
        elif batch.batch_id == original_id and decision == DECISION_DISPATCH_SUBSTITUTE:
            # The original is deferred because the system switched to a substitute.
            if ev.ranking_eligible and ev.timely is False:
                disposition = DISP_ORIGINAL_DEFERRED
                reason_code = "PREP_DEADLINE_MISSED"
            elif ev.ranking_eligible and not ev.drying_ok:
                disposition = DISP_DRYING_EXCLUDED
                reason_code = "DRYING_LIMIT_EXCEEDED"
            elif ev.hard_collision:
                disposition = DISP_COLLISION_INTERCEPTED
                reason_code = "BAN_WINDOW_COLLISION"
            elif not ev.gate_allowed:
                disposition = _disposition_for_reason(ev.primary_reason)
                reason_code = ev.primary_reason
            else:
                disposition = DISP_ORIGINAL_DEFERRED
                reason_code = ev.primary_reason
        elif ev.ranking_eligible and ev.timely:
            if batch.role == ROLE_SUBSTITUTE:
                disposition = DISP_SUBSTITUTE_STANDBY
            else:
                disposition = DISP_STANDBY
            reason_code = "GRADE_MATCH" if not ev.matched_codes else ev.primary_reason
        elif ev.ranking_eligible and not ev.timely:
            disposition = DISP_DEADLINE_UNFEASIBLE
            reason_code = "PREP_DEADLINE_MISSED"

        detail = _line_detail(batch, ev, disposition, reason_code, request.prep_deadline)
        lines.append(
            InterceptOrderLine(
                batch_id=batch.batch_id,
                station_code=batch.station_code,
                region_code=batch.region_code,
                season=batch.season,
                grade=batch.grade,
                role=batch.role,
                destination_mill=request.destination_mill,
                disposition=disposition,
                reason_code=reason_code,
                reason_detail=detail,
                gate_allowed=ev.gate_allowed,
                matched_reason_codes=ev.matched_codes,
                in_transit=ev.declared.in_transit,
                declared_collision=ev.declared.collision,
                effective_plan_kind=ev.effective.kind,
                wait_hours=ev.effective.wait_hours,
                transit_hours=ev.effective.transit_hours,
                arrival_offset_hours=ev.effective.arrival_offset_hours,
                ban_wait_hours=ev.effective.ban_wait_hours,
                declared_depart_at=ev.declared.depart_at,
                declared_arrival_at=ev.declared.arrival_at,
                planned_depart_at=ev.effective.depart_at,
                planned_arrival_at=ev.effective.arrival_at,
                drying_hours_elapsed=batch.drying_hours_elapsed,
                drying_limit_hours=ev.drying_limit,
                drying_total_hours=ev.drying_total,
                drying_ok=ev.drying_ok,
                prep_deadline=request.prep_deadline,
                deadline_slack_hours=ev.deadline_slack,
                timely=ev.timely,
                ranking_eligible=ev.ranking_eligible,
                rank=ev.rank,
                final_rank_score=ev.final_rank_score,
                ips_weight=ev.ips_weight,
                calibrated_prob=ev.calibrated_prob,
                selected=selected,
            )
        )

    ranking_doc = tuple(
        {
            "batch_id": item.batch_id,
            "rank": item.rank,
            "final_rank_score": item.final_rank_score,
            "ips_weight": item.ips_weight,
            "clipped_propensity": item.clipped_propensity,
            "calibrated_prob": item.calibrated_prob,
            "debiased_logit": item.debiased_logit,
        }
        for item in (rank_result.items if rank_result else ())
    )

    counts = {
        "candidate_count": len(request.candidates),
        "gate_passed_count": sum(1 for v in gate_summary.verdicts if v.allowed),
        "collision_intercepted_count": sum(1 for ev in evaluations.values() if ev.hard_collision),
        "collision_planned_rescheduled_count": sum(
            1
            for ev in evaluations.values()
            if ev.declared.collision and not ev.hard_collision
        ),
        "drying_excluded_count": sum(1 for ev in evaluations.values() if not ev.drying_ok),
        "ranking_eligible_count": sum(1 for ev in evaluations.values() if ev.ranking_eligible),
        "ranked_count": len(ranking_doc),
        "timely_count": sum(1 for ev in evaluations.values() if ev.ranking_eligible and ev.timely),
        "wait_original_count": 1 if decision == DECISION_WAIT_ORIGINAL else 0,
        "dispatch_original_count": 1 if decision == DECISION_DISPATCH_ORIGINAL else 0,
        "substitute_selected_count": 1 if decision == DECISION_DISPATCH_SUBSTITUTE else 0,
        "no_feasible_count": 1 if decision == DECISION_NO_FEASIBLE_BATCH else 0,
        "selected_line_count": sum(1 for line in lines if line.selected),
    }

    order = InterceptOrder(
        order_id=order_id,
        fingerprint=fingerprint,
        request_id=request.request_id,
        destination_mill=request.destination_mill,
        decision=decision,
        decision_reason_code=decision_reason,
        decision_detail=decision_detail,
        decision_message_zh=decision_zh,
        original_batch_id=original_id,
        selected_batch_id=selected_id,
        config_hash=request.rules.config_hash,
        ban_version=request.rules.version,
        as_of=request.as_of,
        prep_deadline=request.prep_deadline,
        prep_slack_hours=request.prep_slack_hours,
        ban_window=request.ban_window.to_dict() if request.ban_window is not None else None,
        lines=tuple(lines),
        ranking=ranking_doc,
        counts=counts,
        decision_mode=request.decision_mode,
        idempotency_key=request.idempotency_key,
        record_status=ORDER_STATUS_ISSUED,
    )
    return order


def build_intercept_order_dict(
    payload: dict[str, Any] | InterceptOrderRequest,
    policy: Any = None,
    *,
    use_ranker: bool = True,
) -> dict[str, Any]:
    """Convenience wrapper returning the order as a JSON-compatible dict."""
    return build_intercept_order(payload, policy=policy, use_ranker=use_ranker).to_dict()


# Backward/naming aliases for callers expecting alternative verb names.
create_intercept_order = build_intercept_order
generate_intercept_order = build_intercept_order
make_intercept_order = build_intercept_order
issue_intercept_order_document = build_intercept_order
plan_batch_destinations = build_intercept_order
resolve_batch_destinations = build_intercept_order
intercept_recall = build_intercept_order


# ---------------------------------------------------------------------------
# Human-readable evidence strings
# ---------------------------------------------------------------------------


def _reason_zh(code: str) -> str:
    return {
        "EPIDEMIC_QUARANTINE": "产区疫害禁调",
        "BAN_WINDOW_COLLISION": "在途撞上禁调时窗",
        "MOLD_MOISTURE_REJECT": "霉变超湿",
        "DRYING_LIMIT_EXCEEDED": "抵厂耗时叠加后超过烘茧时限",
        _GATE_DRYING_RULE: "烘茧超时",
        "PREP_DEADLINE_MISSED": "等待后抵厂晚于缫丝备料截止",
        "GRADE_MISMATCH_REJECT": "等级/品质指标不满足采购要求",
        _REASON_WAIT_FOR_LIFT: "等待禁调解除",
        _REASON_SUBSTITUTE_RANKED: "IPS 去偏排序替补",
        _REASON_NO_FEASIBLE: "无可行批次",
    }.get(code, code)


def _original_decision_detail(request: InterceptOrderRequest, ev: _Evaluation, *, wait: bool) -> str:
    plan = ev.effective
    window = request.ban_window
    deadline_text = (
        f"deadline={round_hours(request.prep_deadline)}"
        if request.prep_deadline is not None
        else "deadline=none"
    )
    window_text = (
        f"ban_window=[{round_hours(window.start_at)},{round_hours(window.end_at)})"
        if window is not None
        else "ban_window=none"
    )
    action = (
        f"wait until ban lift at {round_hours(plan.depart_at)}"
        if wait
        else f"ship per arrangement at {round_hours(plan.depart_at)}"
    )
    return (
        f"Original {ev.batch.batch_id} retained ({action}); {window_text}; "
        f"wait={round_hours(plan.wait_hours)}h transit={round_hours(plan.transit_hours)}h "
        f"arrival_offset={round_hours(plan.arrival_offset_hours)}h arrival={round_hours(plan.arrival_at)}; "
        f"drying_total={ev.drying_total}/{ev.drying_limit}h; {deadline_text} "
        f"slack={ev.deadline_slack}."
    )


def _original_decision_zh(request: InterceptOrderRequest, ev: _Evaluation, *, wait: bool) -> str:
    plan = ev.effective
    if wait and request.ban_window is not None:
        return (
            f"原批 {ev.batch.batch_id}（高解舒{ev.batch.unwinding_rate:.2f}春茧）等待禁调于 "
            f"{round_hours(request.ban_window.end_at)}h 解除后启运，"
            f"等待 {round_hours(plan.wait_hours)}h + 运程 {round_hours(plan.transit_hours)}h，"
            f"抵厂耗时 {round_hours(plan.arrival_offset_hours)}h、预计 {round_hours(plan.arrival_at)}h 到厂；"
            f"烘茧累计 {ev.drying_total}h≤{ev.drying_limit}h，"
            + (
                f"距缫丝备料截止 {round_hours(request.prep_deadline)}h 尚余 {ev.deadline_slack}h，"
                "可留住高解舒春茧。"
                if request.prep_deadline is not None
                else "无备料截止约束，可留住高解舒春茧。"
            )
        )
    return (
        f"原批 {ev.batch.batch_id} 按既有启运安排 {round_hours(plan.depart_at)}h 发运，"
        f"抵厂耗时 {round_hours(plan.arrival_offset_hours)}h，烘茧累计 {ev.drying_total}h≤{ev.drying_limit}h，"
        "可按期到厂。"
    )


def _line_detail(
    batch: InterceptBatchInput,
    ev: _Evaluation,
    disposition: str,
    reason_code: str,
    prep_deadline: float | None = None,
) -> str:
    plan = ev.effective
    timing = (
        f"plan={ev.effective.kind} depart={round_hours(plan.depart_at)} "
        f"arrival={round_hours(plan.arrival_at)} wait={round_hours(plan.wait_hours)} "
        f"transit={round_hours(plan.transit_hours)} arrival_offset={round_hours(plan.arrival_offset_hours)}"
    )
    if disposition == DISP_COLLISION_INTERCEPTED:
        d = ev.declared
        return (
            f"In-transit batch journey [{round_hours(d.depart_at)}, {round_hours(d.arrival_at)}] "
            f"collides with ban window; barred from shortlist. {timing}"
        )
    if disposition == DISP_DRYING_EXCLUDED:
        return (
            f"Drying cumulative {ev.drying_total}h = elapsed {batch.drying_hours_elapsed:.1f}h + "
            f"arrival horizon {round_hours(max(0.0, plan.arrival_offset_hours))}h exceeds limit "
            f"{ev.drying_limit}h; excluded from IPS debiased ranking. {timing}"
        )
    if disposition == DISP_DEADLINE_UNFEASIBLE:
        return (
            f"Arrival {round_hours(plan.arrival_at)}h misses prep deadline "
            f"{round_hours(prep_deadline) if prep_deadline is not None else '?'}h "
            f"(slack={ev.deadline_slack}h). {timing}"
        )
    if disposition in {DISP_QUARANTINE_BLOCKED, DISP_MOISTURE_REJECTED, DISP_GRADE_MISMATCH}:
        verdict_detail = ""
        return f"Gate rule {reason_code} blocks batch. matched={list(ev.matched_codes)}. {timing}"
    if disposition == DISP_WAIT_ORIGINAL:
        return (
            f"Original retained: rescheduled departure at ban lift "
            f"(ban_wait={round_hours(plan.ban_wait_hours)}h extra); {timing}; "
            f"drying={ev.drying_total}/{ev.drying_limit}h; deadline_slack={ev.deadline_slack}."
        )
    if disposition == DISP_SUBSTITUTE_SELECTED:
        return (
            f"Selected as substitute by IPS debiased ranking (rank={ev.rank}, "
            f"score={ev.final_rank_score}, ips_weight={ev.ips_weight}); {timing}; "
            f"drying={ev.drying_total}/{ev.drying_limit}h; deadline_slack={ev.deadline_slack}."
        )
    if disposition == DISP_ORIGINAL_DEFERRED:
        return f"Original deferred after system switch to substitute; blocker={reason_code}. {timing}"
    return f"Eligible batch kept in recall pool (role={batch.role}); rank={ev.rank}; {timing}"


# ---------------------------------------------------------------------------
# SQLite-backed order registry with ban-change invalidation
# ---------------------------------------------------------------------------


class InterceptOrderStore:
    """Persist issued interception orders and invalidate them on ban changes."""

    LISTENER_NAME = "cocoon_intercept_order"

    def __init__(self, db: SilkWalDatabase, *, auto_listen: bool = False) -> None:
        self.db = db
        if auto_listen:
            self.attach_listener()

    def attach_listener(self, name: str = LISTENER_NAME) -> None:
        """Subscribe to the ban registry's cache-invalidation broadcast."""
        register_invalidation_listener(name, self._on_ban_edition_changed)

    def detach(self, name: str = LISTENER_NAME) -> None:
        """Remove the broadcast subscription (safe to call repeatedly)."""
        try:
            unregister_invalidation_listener(name)
        except KeyError:
            pass

    def _on_ban_edition_changed(self, new_config_hash: str) -> int:
        try:
            return self.invalidate_all_active(
                new_config_hash=new_config_hash, reason=_REASON_BAN_CHANGED
            )
        except Exception:  # pragma: no cover - listener must never break ban tx
            return 0

    def save(self, order: InterceptOrder) -> tuple[InterceptOrder, bool]:
        """Persist an order; replay the active identical order on retry.

        Returns ``(order, replayed)``.  A retry with unchanged arrangements
        and rules hits the active content-derived ``order_id`` and returns the
        stored document instead of inserting a duplicate issuance.
        """
        existing = self.db.find_active_intercept_order(order.order_id)
        if existing is not None:
            stored = InterceptOrder.from_dict(json.loads(existing["payload_json"]))
            stored = replace(
                stored,
                issue_seq=int(existing["issue_seq"]),
                record_status=str(existing["status"]),
                replayed=True,
                created_at=str(existing["created_at"]),
                invalidated_at=existing.get("invalidated_at"),
                invalidated_reason=existing.get("invalidated_reason"),
            )
            return stored, True

        row = self.db.insert_intercept_order_tx(
            order_id=order.order_id,
            fingerprint=order.fingerprint,
            request_id=order.request_id,
            config_hash=order.config_hash,
            ban_version=order.ban_version,
            decision=order.decision,
            selected_batch_id=order.selected_batch_id,
            status=ORDER_STATUS_ISSUED,
            payload=order.to_dict(),
        )
        saved = replace(
            order,
            issue_seq=int(row["issue_seq"]),
            record_status=ORDER_STATUS_ISSUED,
            replayed=False,
            created_at=str(row["created_at"]),
        )
        return saved, False

    def invalidate_all_active(
        self,
        new_config_hash: str | None = None,
        reason: str = _REASON_BAN_CHANGED,
    ) -> int:
        """Mark every active interception order invalid after a ban edition change."""
        return self.db.invalidate_active_intercept_orders(reason=reason)

    def list_orders(self, request_id: str | None = None) -> list[dict[str, Any]]:
        return self.db.list_intercept_orders(request_id=request_id)

    def get_order(self, order_id: str) -> InterceptOrder | None:
        row = self.db.get_latest_intercept_order(order_id)
        if row is None:
            return None
        order = InterceptOrder.from_dict(json.loads(row["payload_json"]))
        return replace(
            order,
            issue_seq=int(row["issue_seq"]),
            record_status=str(row["status"]),
            created_at=str(row["created_at"]),
            invalidated_at=row.get("invalidated_at"),
            invalidated_reason=row.get("invalidated_reason"),
        )


def issue_intercept_order(
    db: SilkWalDatabase,
    payload: dict[str, Any] | InterceptOrderRequest,
    policy: Any = None,
    *,
    store: InterceptOrderStore | None = None,
) -> tuple[InterceptOrder, bool]:
    """Build and persist an order in one call (retry-safe)."""
    order = build_intercept_order(payload, policy=policy)
    registry = store or InterceptOrderStore(db)
    return registry.save(order)


class InterceptOrderService:
    """Convenience facade combining the deterministic engine and the store."""

    def __init__(self, db: SilkWalDatabase, policy: Any = None) -> None:
        self.db = db
        self.policy = policy
        self.store = InterceptOrderStore(db)

    def build(self, payload: dict[str, Any] | InterceptOrderRequest, *, persist: bool = True):
        order = build_intercept_order(payload, policy=self.policy)
        replayed = False
        if persist:
            order, replayed = self.store.save(order)
        return order, replayed

    def create_order(self, payload: dict[str, Any] | InterceptOrderRequest) -> InterceptOrder:
        order, _ = self.build(payload, persist=True)
        return order

    def get_order(self, order_id: str) -> InterceptOrder | None:
        return self.store.get_order(order_id)

    def list_orders(self, request_id: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_orders(request_id=request_id)

    def invalidate_all(self, reason: str = _REASON_BAN_CHANGED) -> int:
        return self.store.invalidate_all_active(reason=reason)


# Additional verb/name aliases for callers and alternative test conventions.
run_intercept_order = build_intercept_order_dict
build_interception_order = build_intercept_order
build_interception_order_dict = build_intercept_order_dict
create_interception_order = build_intercept_order
generate_interception_order = build_intercept_order
make_interception_order = build_intercept_order
resolve_intercept_order = build_intercept_order
issue_interception_order = issue_intercept_order
