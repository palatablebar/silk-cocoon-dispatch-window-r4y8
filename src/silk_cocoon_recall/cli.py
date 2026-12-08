"""Command-line interface for silk_cocoon_recall (demo, degraded, recall, ban, eval)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from silk_cocoon_recall.cocoon_intent_lexer import lex_procurement_intent
from silk_cocoon_recall.silk_ips_ranker import (
    decimal_logsumexp_oracle,
    shifted_logsumexp_and_softmax,
)
from silk_cocoon_recall.silk_workflow import SilkWorkflow, project_root_dir


def _run_demo(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="silk_demo_") as tmp_dir:
        db_file = args.db or str(Path(tmp_dir) / "demo.sqlite3")
        export_dir = Path(tmp_dir) / "exports"
        wf = SilkWorkflow(db_path=db_file, export_dir=export_dir)
        try:
            recall_out = wf.run_recall(
                "春茧 上车茧率>=90% 解舒率>=75% 含水率<=12.5% 调往 杭州万事利丝厂 100包 高洁净 出口级",
                top_k=4,
            )
            eval_path = project_root_dir() / "sample_data/silk_eval_cases.json"
            eval_payload = json.loads(eval_path.read_text(encoding="utf-8"))
            eval_out = wf.run_eval(eval_payload)
            chain_out = wf.get_dispatch_chain(export_atomic=True)
            summary = {
                "mode": "demo",
                "policy_version": recall_out["policy_version"],
                "config_hash": recall_out["config_hash"],
                "passed_count": recall_out["gate_summary"]["passed_count"],
                "rejected_count": recall_out["gate_summary"]["rejected_count"],
                "top_ranked_batches": [r["batch_id"] for r in recall_out["ranked_batches"]],
                "quota_total_allocated": recall_out["quota_plan"]["total_allocated_bales"],
                "quota_conservation_ok": recall_out["quota_plan"]["conservation_ok"],
                "chain_valid": chain_out["chain_verification"]["valid"],
                "exported_path": chain_out["exported_path"],
                "eval_summary": {
                    "evaluated_queries": eval_out["evaluated_queries"],
                    "mean_recall_at_k": eval_out["mean_recall_at_k"],
                    "mean_mrr": eval_out["mean_mrr"],
                    "mean_ndcg_at_k": eval_out["mean_ndcg_at_k"],
                },
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        finally:
            wf.close()


def _run_degraded(args: argparse.Namespace) -> int:
    root = project_root_dir()
    with tempfile.TemporaryDirectory(prefix="silk_degraded_") as tmp_dir:
        db_file = args.db or str(Path(tmp_dir) / "degraded.sqlite3")
        wf = SilkWorkflow(db_path=db_file, export_dir=Path(tmp_dir) / "exports")
        try:
            dirty_reqs = json.loads(
                (root / "sample_data/cocoon_requests_dirty.json").read_text(encoding="utf-8")
            )
            parsed_requests: list[dict[str, Any]] = []
            for item in dirty_reqs:
                intent = lex_procurement_intent(item)
                parsed_requests.append(
                    {
                        "request_id": intent.request_id,
                        "is_valid": intent.is_valid,
                        "error_code": intent.error_code,
                        "season": intent.season.value,
                        "min_reelable_rate": intent.min_reelable_rate,
                        "target_bales": intent.target_bales,
                    }
                )

            ban_cases = json.loads(
                (root / "sample_data/ban_editions_dirty.json").read_text(encoding="utf-8")
            )
            ban_results: list[dict[str, Any]] = []
            for case in ban_cases:
                if case["action"] == "publish":
                    res = wf.publish_ban(case)
                else:
                    res = wf.rollback_ban(case)
                ban_results.append(
                    {
                        "case_id": case["case_id"],
                        "accepted": res.accepted,
                        "status_code": res.status_code,
                        "active_version": res.snapshot.version if res.snapshot else None,
                        "invalidated_caches": list(res.invalidated_caches),
                    }
                )

            logits = [500.0, -500.0, 12.5, 0.0]
            _, lse, probs = shifted_logsumexp_and_softmax(logits, temperature=1.0)
            oracle_lse, oracle_probs = decimal_logsumexp_oracle(logits, temperature=1.0)
            max_err = max(
                abs(lse - oracle_lse),
                *(abs(a - b) for a, b in zip(probs, oracle_probs)),
            )

            eval_payload = json.loads(
                (root / "sample_data/silk_eval_cases.json").read_text(encoding="utf-8")
            )
            eval_out = wf.run_eval(eval_payload)

            report = {
                "mode": "degraded",
                "dirty_requests": parsed_requests,
                "ban_concurrency_cases": ban_results,
                "extreme_logit_stability": {
                    "logits": logits,
                    "log_sum_exp": lse,
                    "max_abs_error_vs_decimal": max_err,
                },
                "degenerate_eval_buckets": {
                    "total_queries": eval_out["total_queries"],
                    "empty_relevant_count": eval_out["empty_relevant_count"],
                    "empty_retrieved_count": eval_out["empty_retrieved_count"],
                    "all_negative_count": eval_out["all_negative_count"],
                    "status_code": eval_out["status_code"],
                },
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        finally:
            wf.close()


def _run_recall(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="silk_recall_") as tmp_dir:
        db_file = args.db or str(Path(tmp_dir) / "recall.sqlite3")
        wf = SilkWorkflow(db_path=db_file, export_dir=Path(tmp_dir) / "exports")
        try:
            if args.input:
                payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            else:
                payload = args.query or "春茧 上车茧率>=90% 含水率<=13.0% 50包"
            out = wf.run_recall(payload, top_k=args.top_k)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        finally:
            wf.close()


def _run_ban(args: argparse.Namespace) -> int:
    db_file = args.db or "/tmp/silk_cocoon_recall.sqlite3"
    wf = SilkWorkflow(db_path=db_file)
    try:
        if args.ban_action == "state":
            print(json.dumps(wf.get_ban_state(), ensure_ascii=False, indent=2))
            return 0
        if args.ban_action == "publish":
            regions = [r.strip() for r in args.quarantine.split(",") if r.strip()]
            diseases = [d.strip() for d in args.diseases.split(",") if d.strip()]
            res = wf.publish_ban(
                {
                    "expected_version": args.expected_version,
                    "quarantined_regions": regions,
                    "quarantined_diseases": diseases,
                    "moisture_reject_pct": args.moisture_limit,
                    "drying_limit_hours": args.drying_limit,
                    "reason": args.reason,
                    "actor": args.actor,
                }
            )
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.accepted else 2
        if args.ban_action == "rollback":
            res = wf.rollback_ban(
                {
                    "expected_version": args.expected_version,
                    "target_version": args.target_version,
                    "reason": args.reason,
                    "actor": args.actor,
                }
            )
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.accepted else 2
        raise ValueError(f"Unknown ban action: {args.ban_action}")
    finally:
        wf.close()


def _run_intercept(args: argparse.Namespace) -> int:
    input_path = Path(args.input) if args.input else project_root_dir() / "sample_data/intercept_order_request.json"
    payload = json.loads(input_path.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="silk_intercept_") as tmp_dir:
        db_file = args.db or str(Path(tmp_dir) / "intercept.sqlite3")
        wf = SilkWorkflow(db_path=db_file, export_dir=Path(tmp_dir) / "exports")
        try:
            out = wf.run_intercept_order(payload)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        finally:
            wf.close()


def _run_eval(args: argparse.Namespace) -> int:
    cases_path = Path(args.cases) if args.cases else project_root_dir() / "sample_data/silk_eval_cases.json"
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    if args.k is not None:
        payload["k"] = args.k
    with tempfile.TemporaryDirectory(prefix="silk_eval_") as tmp_dir:
        wf = SilkWorkflow(db_path=str(Path(tmp_dir) / "eval.sqlite3"))
        try:
            out = wf.run_eval(payload)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        finally:
            wf.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silk_cocoon_recall",
        description="Fresh silkworm cocoon multi-path recall and quarantine CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run clean end-to-end cocoon procurement demo")
    p_demo.add_argument("--db", help="Optional SQLite DB path")

    p_deg = sub.add_parser("degraded", help="Run dirty request, stale lock, and empty-set cases")
    p_deg.add_argument("--db", help="Optional SQLite DB path")

    p_rec = sub.add_parser("recall", help="Run cocoon procurement recall pipeline")
    p_rec.add_argument("--query", help="Natural-language procurement request")
    p_rec.add_argument("--input", help="Path to structured JSON procurement request")
    p_rec.add_argument("--top-k", type=int, default=5, help="Maximum ranked batches to return")
    p_rec.add_argument("--db", help="Optional SQLite DB path")

    p_ban = sub.add_parser("ban", help="Inspect, publish, or rollback quarantine editions")
    p_ban.add_argument("ban_action", choices=["state", "publish", "rollback"])
    p_ban.add_argument("--db", help="SQLite DB path")
    p_ban.add_argument("--expected-version", type=int, default=1)
    p_ban.add_argument("--target-version", type=int, default=1)
    p_ban.add_argument("--quarantine", default="REG-GX-NORTH,REG-SC-WEST")
    p_ban.add_argument("--diseases", default="PEBRINE,MUSCARDINE")
    p_ban.add_argument("--moisture-limit", type=float, default=13.0)
    p_ban.add_argument("--drying-limit", type=float, default=24.0)
    p_ban.add_argument("--reason", default="cli ban operation")
    p_ban.add_argument("--actor", default="cli-operator")

    p_eval = sub.add_parser("eval", help="Evaluate Recall@k, MRR, and NDCG@k offline")
    p_eval.add_argument("--cases", help="Path to evaluation JSON cases")
    p_eval.add_argument("--k", type=int, help="Cutoff k override")

    p_intercept = sub.add_parser("intercept", help="Build a procurement interception order with batch destinations")
    p_intercept.add_argument("--input", help="Path to intercept order request JSON (default: sample scenario)")
    p_intercept.add_argument("--db", help="Optional SQLite DB path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        return _run_demo(args)
    if args.command == "degraded":
        return _run_degraded(args)
    if args.command == "recall":
        return _run_recall(args)
    if args.command == "ban":
        return _run_ban(args)
    if args.command == "eval":
        return _run_eval(args)
    if args.command == "intercept":
        return _run_intercept(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
