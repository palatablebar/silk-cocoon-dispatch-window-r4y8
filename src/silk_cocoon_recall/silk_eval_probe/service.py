"""Offline Recall@k, MRR, and NDCG@k evaluator with safe empty-relevant and all-negative guards."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from .contracts import (
    EvalProbeReport,
    EvalQueryCase,
    QueryMetricResult,
    STATUS_ALL_NEGATIVE,
    STATUS_EMPTY_RELEVANT,
    STATUS_EMPTY_RETRIEVED,
    STATUS_OK,
)


def _dedup_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _dcg_at_k(relevances: Sequence[float]) -> float:
    total = 0.0
    for rank_idx, rel in enumerate(relevances, start=1):
        if rel > 0.0:
            gain = (2.0 ** rel) - 1.0
            total += gain / math.log2(rank_idx + 1.0)
    return total


def evaluate_single_query(case: EvalQueryCase, k: int) -> QueryMetricResult:
    """Compute Recall@k, MRR, and NDCG@k safely without 0/0 crashes."""
    if k <= 0:
        raise ValueError(f"k must be positive, got {k}")

    rel_map = {bid: float(g) for bid, g in case.relevant_grades.items() if float(g) > 0.0}
    rel_count = len(rel_map)
    if rel_count == 0:
        return QueryMetricResult(
            query_id=case.query_id,
            status_code=STATUS_EMPTY_RELEVANT,
            recall_at_k=0.0,
            mrr=0.0,
            ndcg_at_k=0.0,
            hits_at_k=0,
            relevant_count=0,
        )

    dedup_retrieved = _dedup_preserve_order(case.retrieved_ids)
    if not dedup_retrieved:
        return QueryMetricResult(
            query_id=case.query_id,
            status_code=STATUS_EMPTY_RETRIEVED,
            recall_at_k=0.0,
            mrr=0.0,
            ndcg_at_k=0.0,
            hits_at_k=0,
            relevant_count=rel_count,
        )

    top_k = dedup_retrieved[:k]
    hits_at_k = sum(1 for bid in top_k if bid in rel_map)
    recall = hits_at_k / float(rel_count)

    mrr = 0.0
    for rank_idx, bid in enumerate(dedup_retrieved, start=1):
        if bid in rel_map:
            mrr = 1.0 / float(rank_idx)
            break

    actual_rels = [rel_map.get(bid, 0.0) for bid in top_k]
    ideal_rels = sorted(rel_map.values(), reverse=True)[:k]
    idcg = _dcg_at_k(ideal_rels)
    ndcg = (_dcg_at_k(actual_rels) / idcg) if idcg > 0.0 else 0.0

    status = STATUS_ALL_NEGATIVE if hits_at_k == 0 and mrr == 0.0 else STATUS_OK
    if hits_at_k == 0 and mrr > 0.0:
        status = STATUS_ALL_NEGATIVE

    return QueryMetricResult(
        query_id=case.query_id,
        status_code=status,
        recall_at_k=round(recall, 8),
        mrr=round(mrr, 8),
        ndcg_at_k=round(ndcg, 8),
        hits_at_k=hits_at_k,
        relevant_count=rel_count,
    )


def evaluate_probe_suite(cases: Iterable[EvalQueryCase], k: int = 5) -> EvalProbeReport:
    """Evaluate a batch of offline queries and summarize non-empty vs degenerate buckets."""
    if k <= 0:
        raise ValueError(f"k must be positive, got {k}")
    case_list = list(cases)
    if not case_list:
        return EvalProbeReport(
            k=k,
            total_queries=0,
            evaluated_queries=0,
            empty_relevant_count=0,
            empty_retrieved_count=0,
            all_negative_count=0,
            mean_recall_at_k=0.0,
            mean_mrr=0.0,
            mean_ndcg_at_k=0.0,
            status_code="EMPTY_QUERY_SUITE",
            per_query=(),
        )

    results = tuple(evaluate_single_query(case, k=k) for case in case_list)
    empty_rel = sum(1 for r in results if r.status_code == STATUS_EMPTY_RELEVANT)
    empty_ret = sum(1 for r in results if r.status_code == STATUS_EMPTY_RETRIEVED)
    all_neg = sum(1 for r in results if r.status_code == STATUS_ALL_NEGATIVE)

    scorable = [r for r in results if r.status_code != STATUS_EMPTY_RELEVANT]
    eval_count = len(scorable)
    if eval_count == 0:
        return EvalProbeReport(
            k=k,
            total_queries=len(results),
            evaluated_queries=0,
            empty_relevant_count=empty_rel,
            empty_retrieved_count=empty_ret,
            all_negative_count=all_neg,
            mean_recall_at_k=0.0,
            mean_mrr=0.0,
            mean_ndcg_at_k=0.0,
            status_code="ALL_EMPTY_RELEVANT_SETS",
            per_query=results,
        )

    mean_recall = math.fsum(r.recall_at_k for r in scorable) / eval_count
    mean_mrr = math.fsum(r.mrr for r in scorable) / eval_count
    mean_ndcg = math.fsum(r.ndcg_at_k for r in scorable) / eval_count
    overall_status = (
        "ALL_NEGATIVE_SUITE"
        if all_neg + empty_ret == eval_count
        else "EVALUATED_WITH_DEGENERATE_BUCKETS" if (empty_rel + empty_ret + all_neg) > 0 else "OK"
    )
    return EvalProbeReport(
        k=k,
        total_queries=len(results),
        evaluated_queries=eval_count,
        empty_relevant_count=empty_rel,
        empty_retrieved_count=empty_ret,
        all_negative_count=all_neg,
        mean_recall_at_k=round(mean_recall, 8),
        mean_mrr=round(mean_mrr, 8),
        mean_ndcg_at_k=round(mean_ndcg, 8),
        status_code=overall_status,
        per_query=results,
    )
