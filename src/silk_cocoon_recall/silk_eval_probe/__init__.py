"""Public facade for offline retrieval quality evaluation."""

from .contracts import (
    EvalProbeReport,
    EvalQueryCase,
    QueryMetricResult,
    STATUS_ALL_NEGATIVE,
    STATUS_EMPTY_RELEVANT,
    STATUS_EMPTY_RETRIEVED,
    STATUS_OK,
)
from .service import evaluate_probe_suite, evaluate_single_query

__all__ = [
    "EvalProbeReport",
    "EvalQueryCase",
    "QueryMetricResult",
    "STATUS_ALL_NEGATIVE",
    "STATUS_EMPTY_RELEVANT",
    "STATUS_EMPTY_RETRIEVED",
    "STATUS_OK",
    "evaluate_probe_suite",
    "evaluate_single_query",
]
