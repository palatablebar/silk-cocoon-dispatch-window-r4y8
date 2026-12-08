"""Contracts for the fresh-cocoon recall interception order (鲜蚕茧召回拦截单).

The interception order answers one procurement question: for every recalled
batch, what is its *destination disposition* (批次去向) under the ban time
window, the reeling material-preparation deadline, and the cocoon drying
limit?  Time is measured on a single hour axis:

* numeric values are hours on the shared clock axis (``as_of`` defaults to
  ``0.0``);
* ISO-8601 strings are converted to hours since ``2026-01-01T00:00:00Z``;
* ``"HH:MM"`` clock strings are interpreted as hours of day;
* duration strings such as ``"4h"`` / ``"30m"`` are accepted for durations.

The ban window is half-open ``[start_at, end_at)``: the prohibition takes
effect at the start point and is lifted at the end point, so a journey that
only touches an endpoint does not collide.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any


# ---------------------------------------------------------------------------
# Disposition vocabulary — the 批次去向 written on the interception order
# ---------------------------------------------------------------------------

DISP_WAIT_ORIGINAL = "WAIT_ORIGINAL"
"""Original high-reelability spring batch waits for the ban window to lift."""

DISP_DISPATCH_ORIGINAL = "DISPATCH_ORIGINAL"
"""Original batch ships under its existing arrangement without a ban wait."""

DISP_SUBSTITUTE_SELECTED = "SUBSTITUTE_SELECTED"
"""System switches procurement to a ranked substitute batch."""

DISP_SUBSTITUTE_STANDBY = "SUBSTITUTE_STANDBY"
"""Declared substitute candidate remains on standby (not selected)."""

DISP_STANDBY = "STANDBY"
"""Compliant candidate stays in the recall pool."""

DISP_ORIGINAL_DEFERRED = "ORIGINAL_DEFERRED"
"""Original batch cannot be waited out in time; procurement defers it."""

DISP_COLLISION_INTERCEPTED = "BAN_WINDOW_COLLISION"
"""In-transit batch crosses the ban time window; barred from shortlist."""

DISP_DRYING_EXCLUDED = "DRYING_LIMIT_EXCEEDED"
"""Wait + transit pushed factory arrival beyond the drying limit."""

DISP_QUARANTINE_BLOCKED = "EPIDEMIC_QUARANTINE"
"""Region/disease quarantine rule blocks the batch (gate priority 100)."""

DISP_MOISTURE_REJECTED = "MOLD_MOISTURE_REJECT"
"""Moisture ceiling exceeded (gate priority 80)."""

DISP_GRADE_MISMATCH = "GRADE_MISMATCH_REJECT"
"""Season / reelable / unwinding procurement criteria unmet."""

DISP_DEADLINE_UNFEASIBLE = "PREP_DEADLINE_MISSED"
"""Schedule is technically valid but cannot reach the prep deadline."""

# ---------------------------------------------------------------------------
# Headline order decisions
# ---------------------------------------------------------------------------

DECISION_WAIT_ORIGINAL = "WAIT_ORIGINAL"
DECISION_DISPATCH_ORIGINAL = "DISPATCH_ORIGINAL"
DECISION_DISPATCH_SUBSTITUTE = "DISPATCH_SUBSTITUTE"
DECISION_NO_FEASIBLE_BATCH = "NO_FEASIBLE_BATCH"

ORDER_STATUS_ISSUED = "ISSUED"
ORDER_STATUS_INVALIDATED = "INVALIDATED"

PLAN_DECLARED = "DECLARED"
PLAN_WAIT_BAN_LIFT = "WAIT_BAN_LIFT"
PLAN_NONE = "NONE"

ROLE_ORIGINAL = "ORIGINAL"
ROLE_SUBSTITUTE = "SUBSTITUTE"
ROLE_CANDIDATE = "CANDIDATE"

# Fixed precedence for the primary reason when a batch hits several rules.
REASON_PRECEDENCE: tuple[str, ...] = (
    "EPIDEMIC_QUARANTINE",
    "BAN_WINDOW_COLLISION",
    "MOLD_MOISTURE_REJECT",
    "DRYING_LIMIT_EXCEEDED",
    "PREP_DEADLINE_MISSED",
    "GRADE_MISMATCH_REJECT",
)

_EPS_HOURS = 1e-9
_ISO_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
_DURATION_RE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes)\s*$",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(r"^\s*([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?\s*$")


def parse_clock_hours(value: Any, default: float | None = None) -> float | None:
    """Normalize a numeric/ISO/clock/duration time value to hour coordinates."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"Clock value must not be boolean: {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"Clock value must be finite: {value!r}")
        return round(number, 9)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        duration = _DURATION_RE.match(text)
        if duration:
            amount = float(duration.group(1))
            unit = duration.group(2).lower()
            return round(amount / 60.0 if unit.startswith("m") else amount, 9)
        clock = _CLOCK_RE.match(text)
        if clock:
            hours = int(clock.group(1))
            minutes = int(clock.group(2))
            seconds = int(clock.group(3) or 0)
            if minutes >= 60 or seconds >= 60 or hours >= 24:
                raise ValueError(f"Invalid HH:MM clock value: {value!r}")
            return round(hours + minutes / 60.0 + seconds / 3600.0, 9)
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            moment = datetime.fromisoformat(iso_text)
        except ValueError as exc:
            raise ValueError(f"Unrecognized time value: {value!r}") from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return round((moment.astimezone(timezone.utc) - _ISO_EPOCH).total_seconds() / 3600.0, 9)
    raise TypeError(f"Unsupported time value type {type(value).__name__}: {value!r}")


def round_hours(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def first_present(raw: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    """Return the first non-None value stored under any of ``keys``."""
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return default


@dataclass(frozen=True)
class BanTimeWindow:
    """The 禁调时窗: ban is active on the half-open span ``[start_at, end_at)``."""

    start_at: float
    end_at: float
    raw_start: str | None = None
    raw_end: str | None = None

    @classmethod
    def from_dict(cls, raw: Any) -> "BanTimeWindow | None":
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            start_raw, end_raw = raw[0], raw[1]
            start = parse_clock_hours(start_raw)
            end = parse_clock_hours(end_raw)
        elif isinstance(raw, dict):
            start_raw = first_present(
                raw,
                ("start_at", "ban_start", "window_start", "start_time", "start", "begin_at",
                 "ban_start_at", "window_start_at", "禁调起点", "起点", "起始时刻"),
            )
            end_raw = first_present(
                raw,
                ("end_at", "ban_end", "window_end", "end_time", "end", "finish_at",
                 "ban_end_at", "window_end_at", "禁调终点", "终点", "结束时刻"),
            )
            start = parse_clock_hours(start_raw)
            end = parse_clock_hours(end_raw)
        else:
            raise ValueError(f"ban_window must be an object or [start, end], got {type(raw).__name__}")
        if start is None or end is None:
            raise ValueError("ban_window requires both start and end times")
        if end <= start:
            raise ValueError(f"ban_window end ({end}) must be after start ({start})")
        return cls(start_at=start, end_at=end, raw_start=str(start_raw) if start_raw is not None else None,
                   raw_end=str(end_raw) if end_raw is not None else None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_at": round_hours(self.start_at),
            "end_at": round_hours(self.end_at),
            "duration_hours": round_hours(self.end_at - self.start_at),
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "boundary_policy": "INCLUSIVE_START_EXCLUSIVE_END",
        }


@dataclass(frozen=True)
class ShipmentArrangement:
    """Planned/actual 启运安排 for one batch.

    ``depart_at`` is an absolute hour coordinate; when omitted the departure
    is ``as_of + wait_hours``.  ``transit_hours`` is the full 运程 duration.
    ``in_transit=None`` infers the flag from ``depart_at <= as_of``.
    """

    depart_at: float | None = None
    transit_hours: float = 0.0
    wait_hours: float = 0.0
    in_transit: bool | None = None

    @classmethod
    def from_dict(cls, raw: Any, as_of: float = 0.0) -> "ShipmentArrangement":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError(f"shipment arrangement must be an object, got {type(raw).__name__}")
        depart_raw = first_present(
            raw,
            ("depart_at", "depart_hours", "depart_time", "departure_at", "ship_at", "启运时间", "depart"),
        )
        transit_raw = first_present(
            raw,
            ("transit_hours", "transit", "travel_hours", "travel_duration_hours",
             "duration_hours", "运程", "transport_hours"),
            0.0,
        )
        wait_raw = first_present(
            raw, ("wait_hours", "wait", "waiting_hours", "等待小时", "wait_duration_hours"), 0.0
        )
        in_transit_raw = first_present(
            raw, ("in_transit", "en_route", "departed", "is_in_transit", "在途"), None
        )
        transit = float(parse_clock_hours(transit_raw, 0.0) or 0.0)
        wait = float(parse_clock_hours(wait_raw, 0.0) or 0.0)
        if transit < 0 or wait < 0:
            raise ValueError("transit_hours and wait_hours must be non-negative")
        depart = parse_clock_hours(depart_raw) if depart_raw is not None else None
        in_transit: bool | None
        if in_transit_raw is None:
            in_transit = None
        elif isinstance(in_transit_raw, str):
            in_transit = in_transit_raw.strip().lower() in {"1", "true", "yes", "y", "是", "在途"}
        else:
            in_transit = bool(in_transit_raw)
        return cls(depart_at=depart, transit_hours=transit, wait_hours=wait, in_transit=in_transit)


@dataclass(frozen=True)
class InterceptBatchInput:
    """One recalled cocoon batch together with its shipment arrangement."""

    batch_id: str
    station_code: str = ""
    region_code: str = ""
    season: str = "ANY"
    grade: str = "GRADE_A"
    reelable_rate: float = 0.0
    unwinding_rate: float = 0.0
    moisture_pct: float = 0.0
    drying_hours_elapsed: float = 0.0
    drying_max_hours: float = 24.0
    epidemic_diseases: tuple[str, ...] = field(default_factory=tuple)
    available_bales: int = 0
    fulfillment_ratio: float = 0.0
    exposure_count: int = 100
    position_index: int = 1
    raw_quality_logit: float = 0.0
    rrf_score: float = 0.0
    quality_features: tuple[float, ...] = field(default_factory=tuple)
    role: str = ROLE_CANDIDATE
    shipment: ShipmentArrangement = field(default_factory=ShipmentArrangement)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], as_of: float = 0.0) -> "InterceptBatchInput":
        if not isinstance(raw, dict):
            raise ValueError(f"batch entry must be an object, got {type(raw).__name__}")
        batch_id = str(first_present(raw, ("batch_id", "id", "batch", "批次号"), "")).strip()
        if not batch_id:
            raise ValueError("batch entry requires batch_id")

        shipment_raw = first_present(raw, ("shipment", "arrangement", "schedule", "dispatch_plan", "启运安排"))
        shipment = ShipmentArrangement.from_dict(shipment_raw, as_of=as_of)
        # Flat schedule fields are allowed alongside / instead of a nested object.
        flat_depart = first_present(
            raw, ("depart_at", "depart_hours", "depart_time", "departure_at", "启运时间"), None
        )
        flat_transit = first_present(
            raw, ("transit_hours", "transit", "travel_hours", "duration_hours", "运程"), None
        )
        flat_wait = first_present(raw, ("wait_hours", "wait", "waiting_hours", "等待"), None)
        flat_in_transit = first_present(raw, ("in_transit", "en_route", "departed", "在途"), None)
        if any(v is not None for v in (flat_depart, flat_transit, flat_wait, flat_in_transit)):
            shipment = ShipmentArrangement(
                depart_at=(
                    parse_clock_hours(flat_depart) if flat_depart is not None else shipment.depart_at
                ),
                transit_hours=(
                    float(parse_clock_hours(flat_transit, shipment.transit_hours) or shipment.transit_hours)
                    if flat_transit is not None
                    else shipment.transit_hours
                ),
                wait_hours=(
                    float(parse_clock_hours(flat_wait, shipment.wait_hours) or shipment.wait_hours)
                    if flat_wait is not None
                    else shipment.wait_hours
                ),
                in_transit=(
                    ShipmentArrangement.from_dict({"in_transit": flat_in_transit}).in_transit
                    if flat_in_transit is not None
                    else shipment.in_transit
                ),
            )

        diseases = tuple(
            str(d).strip().upper()
            for d in first_present(raw, ("epidemic_diseases", "diseases", "检疫病害"), [])
            if str(d).strip()
        )
        role = str(first_present(raw, ("role", "batch_role", "角色"), ROLE_CANDIDATE)).strip().upper()
        if bool(raw.get("is_original") or raw.get("original") or raw.get("is_primary")):
            role = ROLE_ORIGINAL
        elif bool(raw.get("is_substitute") or raw.get("substitute")):
            role = ROLE_SUBSTITUTE
        if role not in {ROLE_ORIGINAL, ROLE_SUBSTITUTE, ROLE_CANDIDATE}:
            role = ROLE_CANDIDATE

        features_raw = first_present(raw, ("quality_features", "features", "质检序列"), ())
        features = tuple(float(v) for v in features_raw) if features_raw else (
            float(raw.get("reelable_rate", 0.0) or 0.0),
            float(raw.get("unwinding_rate", 0.0) or 0.0),
        )

        return cls(
            batch_id=batch_id,
            station_code=str(raw.get("station_code", "") or "").strip().upper(),
            region_code=str(raw.get("region_code", "") or "").strip().upper(),
            season=str(raw.get("season", "ANY") or "ANY").strip().upper(),
            grade=str(raw.get("grade", "GRADE_A") or "GRADE_A").strip().upper(),
            reelable_rate=float(raw.get("reelable_rate", 0.0) or 0.0),
            unwinding_rate=float(raw.get("unwinding_rate", 0.0) or 0.0),
            moisture_pct=float(raw.get("moisture_pct", 0.0) or 0.0),
            drying_hours_elapsed=float(
                raw.get("drying_hours_elapsed", raw.get("drying_elapsed_hours", 0.0)) or 0.0
            ),
            drying_max_hours=float(
                raw.get("drying_max_hours", raw.get("max_drying_hours", 24.0)) or 24.0
            ),
            epidemic_diseases=diseases,
            available_bales=int(raw.get("available_bales", 0) or 0),
            fulfillment_ratio=float(raw.get("fulfillment_ratio", 0.0) or 0.0),
            exposure_count=int(raw.get("exposure_count", 100) or 0),
            position_index=int(raw.get("position_index", 1) or 1),
            raw_quality_logit=float(raw.get("raw_quality_logit", 0.0) or 0.0),
            rrf_score=float(raw.get("rrf_score", 0.0) or 0.0),
            quality_features=features,
            role=role,
            shipment=shipment,
        )


@dataclass(frozen=True)
class InterceptRules:
    """Rule binding for one order computation (quarantine policy + thresholds)."""

    config_hash: str = "inline-intercept-rules"
    version: int = 0
    quarantined_regions: frozenset[str] = field(default_factory=frozenset)
    quarantined_diseases: frozenset[str] = field(default_factory=frozenset)
    moisture_reject_pct: float = 13.5
    drying_limit_hours: float = 24.0
    min_reelable_rate: float = 0.0
    min_unwinding_rate: float = 0.0
    target_season: str = "ANY"
    req_max_moisture_pct: float = 40.0

    @classmethod
    def from_dict(cls, raw: Any = None) -> "InterceptRules":
        raw = raw if isinstance(raw, dict) else {}
        regions = frozenset(
            str(r).strip().upper()
            for r in raw.get("quarantined_regions", [])
            if str(r).strip()
        )
        diseases = frozenset(
            str(d).strip().upper()
            for d in raw.get("quarantined_diseases", [])
            if str(d).strip()
        )
        target_season = str(raw.get("target_season", "ANY") or "ANY").strip().upper()
        moisture = float(raw.get("moisture_reject_pct", 13.5))
        drying = float(raw.get("drying_limit_hours", 24.0))
        min_reel = float(raw.get("min_reelable_rate", 0.0) or 0.0)
        min_unwind = float(raw.get("min_unwinding_rate", 0.0) or 0.0)
        max_moist = float(raw.get("req_max_moisture_pct", 40.0) or 40.0)
        config_hash = str(raw.get("config_hash") or "").strip()
        if not config_hash or config_hash == "inline-intercept-rules":
            material = json.dumps(
                {
                    "regions": sorted(regions),
                    "diseases": sorted(diseases),
                    "moisture": round(moisture, 6),
                    "drying": round(drying, 6),
                    "min_reel": round(min_reel, 6),
                    "min_unwind": round(min_unwind, 6),
                    "season": target_season,
                    "max_moist": round(max_moist, 6),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            config_hash = "inline-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
        return cls(
            config_hash=config_hash,
            version=int(raw.get("version", 0) or 0),
            quarantined_regions=regions,
            quarantined_diseases=diseases,
            moisture_reject_pct=moisture,
            drying_limit_hours=drying,
            min_reelable_rate=min_reel,
            min_unwinding_rate=min_unwind,
            target_season=target_season if target_season else "ANY",
            req_max_moisture_pct=max_moist,
        )


@dataclass(frozen=True)
class InterceptOrderRequest:
    """Normalized input for building one deterministic interception order."""

    request_id: str
    destination_mill: str
    as_of: float
    prep_deadline: float | None
    prep_slack_hours: float
    ban_window: BanTimeWindow | None
    original_batch_id: str | None
    decision_mode: str
    target_bales: int
    min_reelable_rate: float
    min_unwinding_rate: float
    max_moisture_pct: float
    rules: InterceptRules
    candidates: tuple[InterceptBatchInput, ...]
    idempotency_key: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any], policy: Any = None) -> "InterceptOrderRequest":
        if not isinstance(raw, dict):
            raise ValueError("Intercept order payload must be a JSON object")

        # Allow the procurement envelope to be nested under request/order.
        envelope = raw
        nested = first_present(raw, ("request", "order", "intercept_order", "procurement"))
        if isinstance(nested, dict):
            merged = dict(nested)
            for key, value in raw.items():
                merged.setdefault(key, value)
            envelope = merged

        as_of = parse_clock_hours(
            first_present(envelope, ("as_of", "now", "decision_at", "current_time", "as_of_hours", "now_hours"), 0.0),
            0.0,
        ) or 0.0

        deadline_raw = first_present(
            envelope,
            ("prep_deadline", "deadline", "material_deadline", "reel_deadline",
             "prep_deadline_at", "deadline_hours", "缫丝备料截止"),
        )
        prep_deadline = parse_clock_hours(deadline_raw) if deadline_raw is not None else None

        slack = float(
            parse_clock_hours(
                first_present(
                    envelope,
                    ("prep_slack_hours", "deadline_slack_hours", "slack_hours", "safety_slack_hours"),
                    0.0,
                ),
                0.0,
            )
            or 0.0
        )
        if slack < 0:
            raise ValueError("prep_slack_hours must be non-negative")
        if prep_deadline is not None and prep_deadline <= as_of:
            raise ValueError("prep_deadline must be later than as_of")

        window_raw = first_present(
            envelope,
            ("ban_window", "ban_time_window", "time_window", "quarantine_window",
             "ban", "window", "禁调时窗"),
        )
        # Flat window endpoints at the envelope level.
        flat_start = first_present(
            envelope, ("ban_start", "window_start", "ban_start_at", "禁调起点", "start_at"), None
        )
        flat_end = first_present(
            envelope, ("ban_end", "window_end", "ban_end_at", "禁调终点", "end_at"), None
        )
        if window_raw is None and (flat_start is not None or flat_end is not None):
            window_raw = {"start_at": flat_start, "end_at": flat_end}
        ban_window = BanTimeWindow.from_dict(window_raw)

        rules_raw = first_present(envelope, ("rules", "policy", "quarantine_policy", "policy_snapshot"))
        if policy is not None:
            rules = InterceptRules(
                config_hash=str(getattr(policy, "config_hash", "active-policy")),
                version=int(getattr(policy, "version", 0) or 0),
                quarantined_regions=frozenset(getattr(policy, "quarantined_regions", frozenset())),
                quarantined_diseases=frozenset(getattr(policy, "quarantined_diseases", frozenset())),
                moisture_reject_pct=float(getattr(policy, "moisture_reject_pct", 13.5)),
                drying_limit_hours=float(getattr(policy, "drying_limit_hours", 24.0)),
                min_reelable_rate=float(getattr(policy, "min_reelable_rate", 0.0) or 0.0),
                min_unwinding_rate=float(getattr(policy, "min_unwinding_rate", 0.0) or 0.0),
                target_season=str(envelope.get("season", "ANY") or "ANY").upper(),
                req_max_moisture_pct=40.0,
            )
            if isinstance(rules_raw, dict):
                # Explicit inline rule overrides only threshold content; the
                # edition binding (version/config_hash) always comes from the
                # active registry policy.
                override = InterceptRules.from_dict(rules_raw)
                rules = InterceptRules(
                    config_hash=rules.config_hash,
                    version=rules.version,
                    quarantined_regions=override.quarantined_regions or rules.quarantined_regions,
                    quarantined_diseases=override.quarantined_diseases or rules.quarantined_diseases,
                    moisture_reject_pct=override.moisture_reject_pct
                    if "moisture_reject_pct" in rules_raw
                    else rules.moisture_reject_pct,
                    drying_limit_hours=override.drying_limit_hours
                    if "drying_limit_hours" in rules_raw
                    else rules.drying_limit_hours,
                    min_reelable_rate=max(rules.min_reelable_rate, override.min_reelable_rate),
                    min_unwinding_rate=max(rules.min_unwinding_rate, override.min_unwinding_rate),
                    target_season=rules.target_season,
                    req_max_moisture_pct=rules.req_max_moisture_pct,
                )
        else:
            rules = InterceptRules.from_dict(rules_raw)
            season_hint = str(envelope.get("season", rules.target_season) or "ANY").strip().upper()
            if season_hint and season_hint != "ANY" and season_hint != rules.target_season:
                rules = replace(rules, target_season=season_hint)

        candidates_raw = first_present(
            envelope, ("candidates", "batches", "batch_list", "items", "候选批次"), []
        )
        if not isinstance(candidates_raw, list) or not candidates_raw:
            raise ValueError("candidates must be a non-empty list of batch objects")
        candidates = tuple(InterceptBatchInput.from_dict(item, as_of=as_of) for item in candidates_raw)
        ids = [c.batch_id for c in candidates]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate batch_id in intercept request: {ids}")

        request_id = str(
            first_present(envelope, ("request_id", "req_id", "order_request_id", "采购单号"), "")
        ).strip()
        if not request_id:
            digest = hashlib.sha256(
                repr(sorted((k, str(v)) for k, v in envelope.items())).encode("utf-8")
            ).hexdigest()[:10].upper()
            request_id = f"REQ-INTERCEPT-{digest}"

        destination = str(
            first_present(envelope, ("destination_mill", "destination", "mill", "dest_mill", "目的地丝厂"), "")
        ).strip()
        if not destination:
            destination = "默认合作缫丝厂"

        original = first_present(
            envelope, ("original_batch_id", "original_id", "primary_batch_id", "target_batch_id", "原批"), None
        )
        original_batch_id = str(original).strip() if original is not None else None
        if original_batch_id is None:
            flagged = next((c.batch_id for c in candidates if c.role == ROLE_ORIGINAL), None)
            if flagged is not None:
                original_batch_id = flagged
            else:
                # Deterministic fallback: the highest-unwinding spring (then
                # reelable) batch, tie-broken by batch_id — the "高解舒春茧"
                # the wait-vs-substitute decision is centered on.
                spring = [c for c in candidates if c.season in {"SPRING", "ANY", ""}] or list(candidates)
                best = min(
                    spring,
                    key=lambda c: (-float(c.unwinding_rate), -float(c.reelable_rate), c.batch_id),
                )
                original_batch_id = best.batch_id
        if original_batch_id is not None and original_batch_id not in ids:
            raise ValueError(f"original_batch_id {original_batch_id!r} is not among candidates")

        mode = str(first_present(envelope, ("decision_mode", "wait_policy", "决策模式"), "FEASIBILITY")).strip().upper()
        if mode not in {"FEASIBILITY", "PREFER_SUBSTITUTE"}:
            raise ValueError("decision_mode must be FEASIBILITY or PREFER_SUBSTITUTE")

        target_bales = int(envelope.get("target_bales", 0) or 0)
        min_reel = float(envelope.get("min_reelable_rate", 0.0) or 0.0)
        min_unwind = float(envelope.get("min_unwinding_rate", 0.0) or 0.0)
        max_moist = float(envelope.get("max_moisture_pct", 40.0) or 40.0)
        if not (0.0 <= min_reel <= 1.0 and 0.0 <= min_unwind <= 1.0):
            raise ValueError("min_reelable_rate/min_unwinding_rate must lie in [0, 1]")
        if not (0.0 < max_moist <= 40.0):
            raise ValueError("max_moisture_pct must lie in (0, 40]")
        idem = first_present(envelope, ("idempotency_key", "retry_key", "idempotency"), None)

        return cls(
            request_id=request_id,
            destination_mill=destination,
            as_of=as_of,
            prep_deadline=prep_deadline,
            prep_slack_hours=slack,
            ban_window=ban_window,
            original_batch_id=original_batch_id,
            decision_mode=mode,
            target_bales=target_bales,
            min_reelable_rate=min_reel,
            min_unwinding_rate=min_unwind,
            max_moisture_pct=max_moist,
            rules=rules,
            candidates=candidates,
            idempotency_key=str(idem) if idem is not None else None,
        )


@dataclass(frozen=True)
class InterceptOrderLine:
    """One batch's destination disposition and full timing/ranking evidence."""

    batch_id: str
    station_code: str
    region_code: str
    season: str
    grade: str
    role: str
    destination_mill: str
    disposition: str
    reason_code: str
    reason_detail: str
    gate_allowed: bool
    matched_reason_codes: tuple[str, ...] = field(default_factory=tuple)
    in_transit: bool = False
    declared_collision: bool = False
    effective_plan_kind: str = PLAN_NONE
    wait_hours: float = 0.0
    transit_hours: float = 0.0
    arrival_offset_hours: float = 0.0
    ban_wait_hours: float = 0.0
    declared_depart_at: float | None = None
    declared_arrival_at: float | None = None
    planned_depart_at: float | None = None
    planned_arrival_at: float | None = None
    drying_hours_elapsed: float = 0.0
    drying_limit_hours: float = 24.0
    drying_total_hours: float | None = None
    drying_ok: bool = True
    prep_deadline: float | None = None
    deadline_slack_hours: float | None = None
    timely: bool = True
    ranking_eligible: bool = False
    rank: int | None = None
    final_rank_score: float | None = None
    ips_weight: float | None = None
    calibrated_prob: float | None = None
    selected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "station_code": self.station_code,
            "region_code": self.region_code,
            "season": self.season,
            "grade": self.grade,
            "role": self.role,
            "destination_mill": self.destination_mill,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "gate_allowed": self.gate_allowed,
            "matched_reason_codes": list(self.matched_reason_codes),
            "in_transit": self.in_transit,
            "declared_collision": self.declared_collision,
            "effective_plan_kind": self.effective_plan_kind,
            "wait_hours": round_hours(self.wait_hours),
            "transit_hours": round_hours(self.transit_hours),
            "arrival_offset_hours": round_hours(self.arrival_offset_hours),
            "ban_wait_hours": round_hours(self.ban_wait_hours),
            "declared_depart_at": round_hours(self.declared_depart_at),
            "declared_arrival_at": round_hours(self.declared_arrival_at),
            "planned_depart_at": round_hours(self.planned_depart_at),
            "planned_arrival_at": round_hours(self.planned_arrival_at),
            "drying_hours_elapsed": round_hours(self.drying_hours_elapsed),
            "drying_limit_hours": round_hours(self.drying_limit_hours),
            "drying_total_hours": round_hours(self.drying_total_hours),
            "drying_ok": self.drying_ok,
            "prep_deadline": round_hours(self.prep_deadline),
            "deadline_slack_hours": round_hours(self.deadline_slack_hours),
            "timely": self.timely,
            "ranking_eligible": self.ranking_eligible,
            "rank": self.rank,
            "final_rank_score": self.final_rank_score,
            "ips_weight": self.ips_weight,
            "calibrated_prob": self.calibrated_prob,
            "selected": self.selected,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InterceptOrderLine":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in raw.items() if k in known}
        if "matched_reason_codes" in kwargs and isinstance(kwargs["matched_reason_codes"], list):
            kwargs["matched_reason_codes"] = tuple(kwargs["matched_reason_codes"])
        return cls(**kwargs)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass(frozen=True)
class InterceptOrder:
    """The 拦截单 document delivered to procurement."""

    order_id: str
    fingerprint: str
    request_id: str
    destination_mill: str
    decision: str
    decision_reason_code: str
    decision_detail: str
    decision_message_zh: str
    original_batch_id: str | None
    selected_batch_id: str | None
    config_hash: str
    ban_version: int
    as_of: float
    prep_deadline: float | None
    prep_slack_hours: float
    ban_window: dict[str, Any] | None
    lines: tuple[InterceptOrderLine, ...]
    ranking: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    counts: dict[str, int] = field(default_factory=dict)
    decision_mode: str = "FEASIBILITY"
    idempotency_key: str | None = None
    issue_seq: int | None = None
    record_status: str = ORDER_STATUS_ISSUED
    replayed: bool = False
    created_at: str | None = None
    invalidated_at: str | None = None
    invalidated_reason: str | None = None

    def line_by_id(self, batch_id: str) -> InterceptOrderLine | None:
        for line in self.lines:
            if line.batch_id == batch_id:
                return line
        return None

    def destination_map(self) -> dict[str, str]:
        """batch_id -> disposition, the core 批次去向 mapping."""
        return {line.batch_id: line.disposition for line in self.lines}

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "fingerprint": self.fingerprint,
            "request_id": self.request_id,
            "destination_mill": self.destination_mill,
            "decision": self.decision,
            "decision_reason_code": self.decision_reason_code,
            "decision_detail": self.decision_detail,
            "decision_message_zh": self.decision_message_zh,
            "original_batch_id": self.original_batch_id,
            "selected_batch_id": self.selected_batch_id,
            "config_hash": self.config_hash,
            "ban_version": self.ban_version,
            "as_of": round_hours(self.as_of),
            "prep_deadline": round_hours(self.prep_deadline),
            "prep_slack_hours": round_hours(self.prep_slack_hours),
            "ban_window": self.ban_window,
            "lines": [line.to_dict() for line in self.lines],
            "ranking": list(self.ranking),
            "counts": dict(self.counts),
            "decision_mode": self.decision_mode,
            "idempotency_key": self.idempotency_key,
            "issue_seq": self.issue_seq,
            "status": self.record_status,
            "replayed": self.replayed,
            "created_at": self.created_at,
            "invalidated_at": self.invalidated_at,
            "invalidated_reason": self.invalidated_reason,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InterceptOrder":
        lines = tuple(InterceptOrderLine.from_dict(item) for item in raw.get("lines", []))
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key == "status":
                kwargs["record_status"] = value
            elif key in known:
                kwargs[key] = value
        kwargs["lines"] = lines
        kwargs["ranking"] = tuple(raw.get("ranking", []))
        kwargs["counts"] = dict(raw.get("counts", {}))
        return cls(**kwargs)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)
