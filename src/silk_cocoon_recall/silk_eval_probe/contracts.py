"""Contracts for offline retrieval quality evaluation (Recall@k, MRR, NDCG@k)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


STATUS_OK = "OK"
STATUS_EMPTY_RELEVANT = "EMPTY_RELEVANT_SET"
STATUS_EMPTY_RETRIEVED = "EMPTY_RETRIEVED_POOL"
STATUS_ALL_NEGATIVE = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline evaluation query with retrieved ranking and ground-truth relevance."""

    query_id: str
    retrieved_ids: tuple[str, ...]
    relevant_grades: dict[str, float]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvalQueryCase":
        qid = str(raw["query_id"])
        retrieved = tuple(str(x) for x in raw.get("retrieved_ids", []))
        rel_raw = raw.get("relevant_ids", {})
        grades: dict[str, float] = {}
        if isinstance(rel_raw, dict):
            for key, val in rel_raw.items():
                grade = float(val)
                if grade > 0.0:
                    grades[str(key)] = grade
        elif isinstance(rel_raw, list):
            for key in rel_raw:
                grades[str(key)] = 1.0
        else:
            raise ValueError(f"relevant_ids must be dict or list for query {qid}")
        return cls(query_id=qid, retrieved_ids=retrieved, relevant_grades=grades)


@dataclass(frozen=True)
class QueryMetricResult:
    """Per-query Recall@k, MRR, and NDCG@k outcome with explicit degenerate status."""

    query_id: str
    status_code: str
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    hits_at_k: int
    relevant_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "recall_at_k": self.recall_at_k,
            "mrr": self.mrr,
            "ndcg_at_k": self.ndcg_at_k,
            "hits_at_k": self.hits_at_k,
            "relevant_count": self.relevant_count,
        }


@dataclass(frozen=True)
class EvalProbeReport:
    """Aggregated offline evaluation report with safe empty/negative bucket counters."""

    k: int
    total_queries: int
    evaluated_queries: int
    empty_relevant_count: int
    empty_retrieved_count: int
    all_negative_count: int
    mean_recall_at_k: float
    mean_mrr: float
    mean_ndcg_at_k: float
    status_code: str
    per_query: tuple[QueryMetricResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_retrieved_count": self.empty_retrieved_count,
            "all_negative_count": self.all_negative_count,
            "mean_recall_at_k": self.mean_recall_at_k,
            "mean_mrr": self.mean_mrr,
            "mean_ndcg_at_k": self.mean_ndcg_at_k,
            "status_code": self.status_code,
            "per_query": [q.to_dict() for q in self.per_query],
        }
