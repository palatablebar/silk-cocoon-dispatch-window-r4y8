"""Largest-remainder (Hamilton) cocoon bale quota divider with strict integer conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, localcontext
import math
from typing import Iterable

from .contracts import (
    GRADE_WEIGHT_MULTIPLIER,
    QuotaAllocationLine,
    QuotaPlan,
    StationSlotDemand,
)


def _validate_slots(slots: list[StationSlotDemand], target_bales: int) -> None:
    if target_bales <= 0:
        raise ValueError(f"target_bales must be positive, got {target_bales}")
    for slot in slots:
        if slot.max_available_bales < 0:
            raise ValueError(
                f"max_available_bales cannot be negative for {slot.batch_id}: {slot.max_available_bales}"
            )
        if slot.min_guarantee_bales < 0 or slot.min_guarantee_bales > slot.max_available_bales:
            raise ValueError(
                f"Invalid min_guarantee_bales for {slot.batch_id}: {slot.min_guarantee_bales}"
            )
        if not math.isfinite(slot.rank_score) or slot.rank_score < 0.0:
            raise ValueError(f"rank_score must be non-negative and finite for {slot.batch_id}")


def _effective_slot_weight(slot: StationSlotDemand) -> Decimal:
    grade_mult = Decimal(str(GRADE_WEIGHT_MULTIPLIER.get(slot.grade, 1.0)))
    base = Decimal(str(max(slot.rank_score, 1e-6)))
    return base * grade_mult


def allocate_bale_quota(
    target_bales: int,
    slots: Iterable[StationSlotDemand],
) -> QuotaPlan:
    """Allocate integer bale quotas via water-filling Hamilton largest-remainder method."""
    slot_list = list(slots)
    _validate_slots(slot_list, int(target_bales))
    target = int(target_bales)

    if not slot_list:
        return QuotaPlan(
            target_bales=target,
            effective_target_bales=0,
            total_allocated_bales=0,
            unfilled_bales=target,
            conservation_ok=True,
            status_code="NO_ELIGIBLE_STATIONS",
            allocations=(),
        )

    total_capacity = sum(s.max_available_bales for s in slot_list)
    if total_capacity == 0:
        lines = tuple(
            QuotaAllocationLine(
                batch_id=s.batch_id,
                station_code=s.station_code,
                grade=s.grade,
                raw_share=0.0,
                allocated_bales=0,
                remainder=0.0,
                capped=True,
            )
            for s in slot_list
        )
        return QuotaPlan(
            target_bales=target,
            effective_target_bales=0,
            total_allocated_bales=0,
            unfilled_bales=target,
            conservation_ok=True,
            status_code="ZERO_AVAILABLE_STOCK",
            allocations=lines,
        )

    effective_target = min(target, total_capacity)
    total_min = sum(s.min_guarantee_bales for s in slot_list)
    if total_min > effective_target:
        raise ValueError(
            f"Sum of min_guarantee_bales ({total_min}) exceeds effective_target ({effective_target})"
        )

    allocated: dict[str, int] = {s.batch_id: s.min_guarantee_bales for s in slot_list}
    raw_shares: dict[str, Decimal] = {s.batch_id: Decimal("0") for s in slot_list}
    remainders: dict[str, Decimal] = {s.batch_id: Decimal("0") for s in slot_list}

    remaining_to_assign = effective_target - total_min
    with localcontext() as ctx:
        ctx.prec = 28
        active = [s for s in slot_list if allocated[s.batch_id] < s.max_available_bales]
        while remaining_to_assign > 0 and active:
            weights = {s.batch_id: _effective_slot_weight(s) for s in active}
            weight_sum = sum(weights.values())
            if weight_sum <= Decimal("0"):
                weight_sum = Decimal(len(active))
                weights = {s.batch_id: Decimal("1") for s in active}

            round_remainders: list[tuple[Decimal, float, str]] = []
            assigned_this_pass = 0
            for slot in active:
                headroom = slot.max_available_bales - allocated[slot.batch_id]
                share = (Decimal(remaining_to_assign) * weights[slot.batch_id]) / weight_sum
                raw_shares[slot.batch_id] += share
                floored = int(share.to_integral_value(rounding=ROUND_DOWN))
                add_floor = min(floored, headroom)
                allocated[slot.batch_id] += add_floor
                assigned_this_pass += add_floor
                if allocated[slot.batch_id] < slot.max_available_bales:
                    rem = share - Decimal(floored)
                    remainders[slot.batch_id] = rem
                    round_remainders.append((rem, slot.rank_score, slot.batch_id))
                else:
                    remainders[slot.batch_id] = Decimal("0")

            remaining_to_assign -= assigned_this_pass
            if remaining_to_assign > 0:
                round_remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
                progressed = False
                for _, _, bid in round_remainders:
                    if remaining_to_assign <= 0:
                        break
                    slot_obj = next(s for s in active if s.batch_id == bid)
                    if allocated[bid] < slot_obj.max_available_bales:
                        allocated[bid] += 1
                        remaining_to_assign -= 1
                        progressed = True
                if not progressed:
                    break
            active = [s for s in slot_list if allocated[s.batch_id] < s.max_available_bales]

    lines = tuple(
        QuotaAllocationLine(
            batch_id=s.batch_id,
            station_code=s.station_code,
            grade=s.grade,
            raw_share=round(float(raw_shares[s.batch_id] + Decimal(s.min_guarantee_bales)), 6),
            allocated_bales=allocated[s.batch_id],
            remainder=round(float(remainders[s.batch_id]), 6),
            capped=allocated[s.batch_id] >= s.max_available_bales,
        )
        for s in slot_list
    )
    total_allocated = sum(line.allocated_bales for line in lines)
    if total_allocated != effective_target:
        raise AssertionError(
            f"Quota conservation violated: allocated {total_allocated} != effective_target {effective_target}"
        )
    unfilled = target - total_allocated
    status = "EXACT_CONSERVED" if unfilled == 0 else "PARTIAL_CAPACITY_CONSERVED"
    return QuotaPlan(
        target_bales=target,
        effective_target_bales=effective_target,
        total_allocated_bales=total_allocated,
        unfilled_bales=unfilled,
        conservation_ok=total_allocated == effective_target,
        status_code=status,
        allocations=lines,
    )
