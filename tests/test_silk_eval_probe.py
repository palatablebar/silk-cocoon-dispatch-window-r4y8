"""Unit tests for silk_eval_probe Recall@k, MRR, NDCG@k, and empty/negative safety."""

from __future__ import annotations

import math
import unittest

from silk_cocoon_recall.silk_eval_probe import (
    EvalQueryCase,
    STATUS_ALL_NEGATIVE,
    STATUS_EMPTY_RELEVANT,
    STATUS_EMPTY_RETRIEVED,
    STATUS_OK,
    evaluate_probe_suite,
    evaluate_single_query,
)


class TestSilkEvalProbe(unittest.TestCase):
    """Standalone tests for retrieval evaluation metrics and degenerate buckets."""

    def test_graded_recall_mrr_and_ndcg_exact_calculation(self) -> None:
        case = EvalQueryCase(
            query_id="Q-GRADED",
            retrieved_ids=("B1", "B2", "B3", "B4"),
            relevant_grades={"B1": 3.0, "B3": 1.0},
        )
        res = evaluate_single_query(case, k=3)
        self.assertEqual(res.status_code, STATUS_OK)
        self.assertAlmostEqual(res.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(res.mrr, 1.0, places=6)

        dcg = (2.0**3.0 - 1.0) / math.log2(2.0) + (2.0**1.0 - 1.0) / math.log2(4.0)
        idcg = (2.0**3.0 - 1.0) / math.log2(2.0) + (2.0**1.0 - 1.0) / math.log2(3.0)
        self.assertAlmostEqual(res.ndcg_at_k, dcg / idcg, places=6)

    def test_empty_relevant_set_returns_safe_zero_and_status(self) -> None:
        case = EvalQueryCase(
            query_id="Q-EMPTY-REL",
            retrieved_ids=("B1", "B2"),
            relevant_grades={},
        )
        res = evaluate_single_query(case, k=5)
        self.assertEqual(res.status_code, STATUS_EMPTY_RELEVANT)
        self.assertEqual(res.recall_at_k, 0.0)
        self.assertEqual(res.mrr, 0.0)
        self.assertEqual(res.ndcg_at_k, 0.0)

    def test_empty_retrieved_pool_returns_safe_zero_and_status(self) -> None:
        case = EvalQueryCase(
            query_id="Q-EMPTY-RET",
            retrieved_ids=(),
            relevant_grades={"B1": 2.0},
        )
        res = evaluate_single_query(case, k=5)
        self.assertEqual(res.status_code, STATUS_EMPTY_RETRIEVED)
        self.assertEqual(res.recall_at_k, 0.0)
        self.assertEqual(res.mrr, 0.0)
        self.assertEqual(res.ndcg_at_k, 0.0)

    def test_all_negative_bucket_counted_without_inflating_score(self) -> None:
        case = EvalQueryCase(
            query_id="Q-ALL-NEG",
            retrieved_ids=("NEG-1", "NEG-2", "NEG-3"),
            relevant_grades={"POS-1": 2.0, "POS-2": 1.0},
        )
        res = evaluate_single_query(case, k=3)
        self.assertEqual(res.status_code, STATUS_ALL_NEGATIVE)
        self.assertEqual(res.hits_at_k, 0)
        self.assertEqual(res.recall_at_k, 0.0)
        self.assertEqual(res.mrr, 0.0)
        self.assertEqual(res.ndcg_at_k, 0.0)

    def test_suite_aggregation_handles_mixed_and_all_empty_relevant_suites(self) -> None:
        mixed = evaluate_probe_suite(
            [
                EvalQueryCase("Q1", ("B1", "B2"), {"B1": 2.0}),
                EvalQueryCase("Q2", ("B1",), {}),
                EvalQueryCase("Q3", ("B9",), {"B1": 1.0}),
                EvalQueryCase("Q4", (), {"B1": 1.0}),
            ],
            k=2,
        )
        self.assertEqual(mixed.total_queries, 4)
        self.assertEqual(mixed.evaluated_queries, 3)
        self.assertEqual(mixed.empty_relevant_count, 1)
        self.assertEqual(mixed.all_negative_count, 1)
        self.assertEqual(mixed.empty_retrieved_count, 1)
        self.assertAlmostEqual(mixed.mean_recall_at_k, 1.0 / 3.0, places=6)

        all_empty = evaluate_probe_suite([EvalQueryCase("QE", ("B1",), {})], k=3)
        self.assertEqual(all_empty.status_code, "ALL_EMPTY_RELEVANT_SETS")
        self.assertEqual(all_empty.mean_ndcg_at_k, 0.0)

    def test_invalid_cutoff_k_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_probe_suite([], k=0)


if __name__ == "__main__":
    unittest.main()
