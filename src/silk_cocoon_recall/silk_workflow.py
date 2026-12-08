"""Top-level workflow coordinator linking all eight cocoon recall and quarantine modules."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import uuid

from silk_cocoon_recall.bale_quota_divider import (
    QuotaPlan,
    StationSlotDemand,
    allocate_bale_quota,
)
from silk_cocoon_recall.blight_season_gate import (
    GateBatchInput,
    GateBatchSummary,
    QuarantinePolicy,
    arbitrate_batches,
    get_cache_stats as gate_cache_stats,
)
from silk_cocoon_recall.cocoon_dispatch_log import (
    DispatchRecordInput,
    export_dispatch_chain_atomic,
    get_cache_stats as dispatch_cache_stats,
    record_dispatch_batch,
    summarize_dispatch_view,
    verify_dispatch_chain,
)
from silk_cocoon_recall.cocoon_intercept_order import (
    InterceptOrderStore,
    build_intercept_order,
)
from silk_cocoon_recall.cocoon_intent_lexer import (
    ProcurementIntent,
    lex_procurement_intent,
)
from silk_cocoon_recall.reel_multi_hit import (
    CocoonBatchCandidate,
    recall_batches,
)
from silk_cocoon_recall.silk_ban_registry import (
    BanEditionInput,
    BanEditionSnapshot,
    PublishResult,
    get_active_ban_edition,
    initialize_ban_registry,
    list_ban_editions,
    publish_ban_edition,
    rollback_ban_edition,
)
from silk_cocoon_recall.silk_eval_probe import (
    EvalProbeReport,
    EvalQueryCase,
    evaluate_probe_suite,
)
from silk_cocoon_recall.silk_ips_ranker import (
    RankBatchResult,
    RankerInputItem,
    get_cache_stats as ranker_cache_stats,
    rerank_batches,
)
from silk_cocoon_recall.silk_wal_db import SilkWalDatabase


def project_root_dir() -> Path:
    """Resolve repository root directory from package location."""
    return Path(__file__).resolve().parents[2]


def _resolve_path(candidate: str | Path | None, default_rel: str) -> Path:
    if candidate:
        p = Path(candidate)
        if p.is_absolute():
            return p
        return project_root_dir() / p
    return project_root_dir() / default_rel


class InvalidRequestError(ValueError):
    """Raised when an API or CLI request violates input validation constraints."""


class SilkWorkflow:
    """End-to-end orchestrator over SQLite WAL state and eight independent modules."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        station_seed_path: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        env_db = os.environ.get("SILK_DB_PATH")
        env_policy = os.environ.get("SILK_POLICY_PATH")
        env_seed = os.environ.get("SILK_STATION_SEED_PATH")
        env_export = os.environ.get("SILK_EXPORT_DIR")

        self.db_path = str(db_path or env_db or "/tmp/silk_cocoon_recall.sqlite3")
        self.policy_path = _resolve_path(policy_path or env_policy, "configs/cocoon_quarantine_policy.json")
        self.station_seed_path = _resolve_path(
            station_seed_path or env_seed, "configs/reel_station_seed.json"
        )
        self.export_dir = Path(export_dir or env_export or "/tmp/silk_exports")

        self.db = SilkWalDatabase(self.db_path)
        self._seed_policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self._seed_candidates = self._load_seed_candidates(self.station_seed_path)
        initialize_ban_registry(self.db, self._seed_policy)
        self.intercept_store = InterceptOrderStore(self.db)

    @staticmethod
    def _load_seed_candidates(path: Path) -> tuple[CocoonBatchCandidate, ...]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("stations", [])
        return tuple(CocoonBatchCandidate.from_dict(item) for item in rows)

    def close(self) -> None:
        self.intercept_store.detach()
        self.db.close()

    def active_policy(self) -> QuarantinePolicy:
        snap = get_active_ban_edition(self.db)
        return QuarantinePolicy(
            version=snap.version,
            config_hash=snap.config_hash,
            quarantined_regions=frozenset(snap.quarantined_regions),
            quarantined_diseases=frozenset(snap.quarantined_diseases),
            moisture_reject_pct=snap.moisture_reject_pct,
            drying_limit_hours=snap.drying_limit_hours,
            min_reelable_rate=snap.min_reelable_rate,
            min_unwinding_rate=snap.min_unwinding_rate,
        )

    def run_recall(
        self,
        request_payload: str | dict[str, Any],
        candidates: list[dict[str, Any]] | None = None,
        top_k: int = 5,
        allocate_quota: bool = True,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        if int(top_k) <= 0:
            raise InvalidRequestError("top_k must be a positive integer")
        intent: ProcurementIntent = lex_procurement_intent(request_payload)
        if not intent.is_valid:
            raise InvalidRequestError(f"{intent.error_code}: {intent.error_message}")

        cand_objs = (
            tuple(CocoonBatchCandidate.from_dict(item) for item in candidates)
            if candidates is not None
            else self._seed_candidates
        )
        cand_by_id = {c.batch_id: c for c in cand_objs}
        multi_hit = recall_batches(intent=intent, candidates=cand_objs)
        rrf_by_id = {hit.batch_id: hit for hit in multi_hit.hits}

        policy = self.active_policy()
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
            for c in cand_objs
        ]
        gate_summary: GateBatchSummary = arbitrate_batches(
            batches=gate_inputs,
            policy=policy,
            target_season=intent.season.value,
            req_min_reelable=intent.min_reelable_rate,
            req_min_unwinding=intent.min_unwinding_rate,
            req_max_moisture=intent.max_moisture_pct,
        )

        verdict_by_id = {v.batch_id: v for v in gate_summary.verdicts}
        rank_inputs = [
            RankerInputItem(
                batch_id=bid,
                raw_logit=cand_by_id[bid].raw_quality_logit,
                rrf_score=rrf_by_id[bid].rrf_score,
                exposure_count=cand_by_id[bid].exposure_count,
                position_index=cand_by_id[bid].position_index,
                quality_features=cand_by_id[bid].quality_features,
            )
            for bid in gate_summary.passed_batch_ids
        ]
        rank_result: RankBatchResult = rerank_batches(
            items=rank_inputs,
            config_hash=policy.config_hash,
        )
        selected_ranked = rank_result.items[: int(top_k)]

        quota_plan: QuotaPlan | None = None
        if allocate_quota:
            slots = [
                StationSlotDemand(
                    batch_id=item.batch_id,
                    station_code=cand_by_id[item.batch_id].station_code,
                    grade=cand_by_id[item.batch_id].grade,
                    rank_score=item.final_rank_score,
                    max_available_bales=cand_by_id[item.batch_id].available_bales,
                )
                for item in selected_ranked
            ]
            quota_plan = allocate_bale_quota(intent.target_bales, slots)

        if record_audit:
            audit_records: list[DispatchRecordInput] = []
            quota_bales_map = (
                {line.batch_id: line.allocated_bales for line in quota_plan.allocations}
                if quota_plan is not None
                else {}
            )
            for verdict in gate_summary.verdicts:
                if not verdict.allowed:
                    audit_records.append(
                        DispatchRecordInput(
                            entry_id=f"AUD-{uuid.uuid4().hex[:12].upper()}",
                            batch_id=verdict.batch_id,
                            station_code=verdict.station_code,
                            decision="BLOCKED",
                            reason_code=verdict.winning_rule,
                            config_hash=policy.config_hash,
                            bales=0,
                            metadata={
                                "request_id": intent.request_id,
                                "matched_rules": list(verdict.matched_rules),
                            },
                        )
                    )
            for item in selected_ranked:
                assigned_bales = quota_bales_map.get(item.batch_id, 0)
                decision = "QUOTA_ASSIGNED" if assigned_bales > 0 else "RELEASED"
                audit_records.append(
                    DispatchRecordInput(
                        entry_id=f"AUD-{uuid.uuid4().hex[:12].upper()}",
                        batch_id=item.batch_id,
                        station_code=cand_by_id[item.batch_id].station_code,
                        decision=decision,
                        reason_code=verdict_by_id[item.batch_id].winning_rule,
                        config_hash=policy.config_hash,
                        bales=assigned_bales,
                        metadata={
                            "request_id": intent.request_id,
                            "rank": item.rank,
                            "destination_mill": intent.destination_mill,
                        },
                    )
                )
            record_dispatch_batch(self.db, audit_records)

        return {
            "intent": intent.to_dict(),
            "policy_version": policy.version,
            "config_hash": policy.config_hash,
            "multi_hit_top": [h.to_dict() for h in multi_hit.hits[: int(top_k)]],
            "gate_summary": {
                "cache_hit": gate_summary.cache_hit,
                "passed_count": len(gate_summary.passed_batch_ids),
                "rejected_count": len(gate_summary.rejected_batch_ids),
                "verdicts": [v.to_dict() for v in gate_summary.verdicts],
            },
            "ranked_batches": [item.to_dict() for item in selected_ranked],
            "ranker_stats": {
                "cache_hit": rank_result.cache_hit,
                "max_logit": rank_result.max_logit,
                "log_sum_exp": rank_result.log_sum_exp,
            },
            "quota_plan": quota_plan.to_dict() if quota_plan is not None else None,
        }

    def run_gate_only(self, payload: dict[str, Any]) -> dict[str, Any]:
        batches_raw = payload.get("batches")
        if not isinstance(batches_raw, list) or not batches_raw:
            raise InvalidRequestError("batches must be a non-empty list")
        try:
            gate_inputs = [GateBatchInput.from_dict(item) for item in batches_raw]
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Invalid batch entry: {exc}") from exc

        policy = self.active_policy()
        target_season = str(payload.get("target_season", "ANY")).upper()
        req_min_reel = float(payload.get("min_reelable_rate", 0.0))
        req_min_unwind = float(payload.get("min_unwinding_rate", 0.0))
        req_max_moist = float(payload.get("max_moisture_pct", 40.0))
        summary = arbitrate_batches(
            batches=gate_inputs,
            policy=policy,
            target_season=target_season,
            req_min_reelable=req_min_reel,
            req_min_unwinding=req_min_unwind,
            req_max_moisture=req_max_moist,
        )
        return {
            "policy_version": policy.version,
            "config_hash": summary.config_hash,
            "cache_hit": summary.cache_hit,
            "passed_batch_ids": list(summary.passed_batch_ids),
            "rejected_batch_ids": list(summary.rejected_batch_ids),
            "verdicts": [v.to_dict() for v in summary.verdicts],
        }

    def run_quota_only(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "target_bales" not in payload or "slots" not in payload:
            raise InvalidRequestError("target_bales and slots are required")
        slots_raw = payload.get("slots")
        if not isinstance(slots_raw, list):
            raise InvalidRequestError("slots must be a list")
        try:
            target_bales = int(payload["target_bales"])
            slots = [StationSlotDemand.from_dict(s) for s in slots_raw]
            plan = allocate_bale_quota(target_bales, slots)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Invalid quota payload: {exc}") from exc
        return plan.to_dict()

    @staticmethod
    def _merge_intent_into_payload(payload: dict[str, Any], intent: ProcurementIntent) -> None:
        doc = intent.to_dict()
        for key in (
            "request_id",
            "destination_mill",
            "season",
            "min_reelable_rate",
            "min_unwinding_rate",
            "max_moisture_pct",
            "target_bales",
        ):
            payload.setdefault(key, doc[key])

    def _prepare_intercept_payload(self, payload: str | dict[str, Any]) -> dict[str, Any]:
        """Normalize intercept payload, lexing a natural-language query if present."""
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise InvalidRequestError("intercept order payload must be a JSON object")
        prepared = dict(payload)

        nested = prepared.get("request") or prepared.get("order") or prepared.get("intercept_order")
        if isinstance(nested, dict):
            merged = dict(nested)
            for key, value in prepared.items():
                merged.setdefault(key, value)
            prepared = merged
        elif isinstance(nested, str) and nested.strip():
            intent = lex_procurement_intent(nested)
            if intent.is_valid:
                self._merge_intent_into_payload(prepared, intent)

        query_text = prepared.get("query") or prepared.get("raw_text")
        if isinstance(query_text, str) and query_text.strip() and not any(
            prepared.get(k) is not None
            for k in ("request_id", "destination_mill", "min_reelable_rate", "season")
        ):
            intent = lex_procurement_intent(prepared)
            if intent.is_valid:
                self._merge_intent_into_payload(prepared, intent)
        return prepared

    def run_intercept_order(
        self,
        payload: str | dict[str, Any],
        *,
        persist: bool = True,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """Build (and persist) a deterministic procurement interception order."""
        if isinstance(payload, str):
            payload = json.loads(payload)
        prepared = self._prepare_intercept_payload(payload)
        policy = self.active_policy()
        try:
            order = build_intercept_order(prepared, policy=policy)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Invalid intercept order payload: {exc}") from exc

        replayed = False
        if persist:
            order, replayed = self.intercept_store.save(order)

        if record_audit and persist and not replayed:
            self._record_intercept_audit(order)

        result = order.to_dict()
        result["persistence"] = {
            "issue_seq": order.issue_seq,
            "replayed": replayed,
            "status": order.record_status,
            "created_at": order.created_at,
        }
        return result

    def _record_intercept_audit(self, order: Any) -> None:
        """Append deterministic hash-chained audit rows for the order's decisions."""
        audit_records: list[DispatchRecordInput] = []
        for line in order.lines:
            if line.disposition in {
                "WAIT_ORIGINAL",
                "DISPATCH_ORIGINAL",
                "SUBSTITUTE_SELECTED",
            }:
                decision = "RELEASED"
            elif line.disposition in {"STANDBY", "SUBSTITUTE_STANDBY"}:
                continue
            else:
                decision = "BLOCKED"
            entry_id = f"AUD-IO-{order.order_id[3:]}-{line.batch_id}".replace("_", "")[:80]
            audit_records.append(
                DispatchRecordInput(
                    entry_id=entry_id,
                    batch_id=line.batch_id,
                    station_code=line.station_code or "UNKNOWN",
                    decision=decision,
                    reason_code=line.reason_code,
                    config_hash=order.config_hash,
                    bales=0,
                    metadata={
                        "intercept_order_id": order.order_id,
                        "request_id": order.request_id,
                        "disposition": line.disposition,
                        "decision": order.decision,
                        "destination_mill": line.destination_mill,
                        "planned_depart_at": line.planned_depart_at,
                        "planned_arrival_at": line.planned_arrival_at,
                        "arrival_offset_hours": line.arrival_offset_hours,
                        "rank": line.rank,
                    },
                )
            )
        if audit_records:
            record_dispatch_batch(self.db, audit_records)

    def list_intercept_orders(self, request_id: str | None = None) -> dict[str, Any]:
        rows = self.intercept_store.list_orders(request_id=request_id)
        return {
            "count": len(rows),
            "orders": rows,
        }

    def get_intercept_order(self, order_id: str) -> dict[str, Any] | None:
        order = self.intercept_store.get_order(order_id)
        return order.to_dict() if order is not None else None

    # Method-name aliases for alternative caller conventions.
    build_intercept_order = run_intercept_order
    create_intercept_order = run_intercept_order
    issue_intercept_order = run_intercept_order
    generate_intercept_order = run_intercept_order
    run_interception_order = run_intercept_order

    def get_ban_state(self) -> dict[str, Any]:
        active: BanEditionSnapshot = get_active_ban_edition(self.db)
        editions = list_ban_editions(self.db)
        return {
            "active_edition": active.to_dict(),
            "history_count": len(editions),
            "editions": [ed.to_dict() for ed in editions],
            "downstream_caches": {
                "blight_season_gate": gate_cache_stats(),
                "silk_ips_ranker": ranker_cache_stats(),
                "cocoon_dispatch_log": dispatch_cache_stats(),
            },
        }

    def publish_ban(self, payload: dict[str, Any]) -> PublishResult:
        try:
            edition_input = BanEditionInput.from_dict(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Invalid ban publish payload: {exc}") from exc
        result = publish_ban_edition(self.db, edition_input)
        if result.accepted:
            # Ban rules changed: every previously issued interception order is
            # invalid and must be recomputed under the new config_hash/version.
            self.intercept_store.invalidate_all_active(
                new_config_hash=result.snapshot.config_hash if result.snapshot else None,
                reason=f"ban_publish_{result.status_code.lower()}",
            )
        return result

    def rollback_ban(self, payload: dict[str, Any]) -> PublishResult:
        if "expected_version" not in payload or "target_version" not in payload:
            raise InvalidRequestError("expected_version and target_version are required")
        try:
            expected_version = int(payload["expected_version"])
            target_version = int(payload["target_version"])
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Version fields must be integers: {exc}") from exc
        reason = str(payload.get("reason", "rollback to prior baseline"))
        actor = str(payload.get("actor", "quarantine-supervisor"))
        result = rollback_ban_edition(
            self.db,
            expected_version=expected_version,
            target_version=target_version,
            reason=reason,
            actor=actor,
        )
        if result.accepted:
            self.intercept_store.invalidate_all_active(
                new_config_hash=result.snapshot.config_hash if result.snapshot else None,
                reason=f"ban_rollback_{result.status_code.lower()}",
            )
        return result

    def run_eval(self, payload: dict[str, Any]) -> dict[str, Any]:
        cases_raw = payload.get("cases")
        if not isinstance(cases_raw, list):
            raise InvalidRequestError("cases must be a list")
        try:
            k = int(payload.get("k", 5))
            cases = [EvalQueryCase.from_dict(c) for c in cases_raw]
            report: EvalProbeReport = evaluate_probe_suite(cases, k=k)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"Invalid eval payload: {exc}") from exc
        return report.to_dict()

    def get_dispatch_chain(
        self,
        filter_active_config: bool = False,
        export_atomic: bool = False,
    ) -> dict[str, Any]:
        snap = get_active_ban_edition(self.db)
        view = summarize_dispatch_view(
            self.db,
            config_hash=snap.config_hash,
            filter_by_config_hash=filter_active_config,
        )
        verify = verify_dispatch_chain(self.db)
        exported_file: str | None = None
        if export_atomic:
            dest = self.export_dir / f"dispatch_chain_v{snap.version}.json"
            exported_file = str(export_dispatch_chain_atomic(self.db, dest, snap.config_hash))
        result = view.to_dict()
        result["chain_verification"] = verify.to_dict()
        result["exported_path"] = exported_file
        return result
