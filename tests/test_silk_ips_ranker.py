"""Unit tests for silk_ips_ranker (IPS debiasing, +/-500 logits stability, batch invariance)."""

from __future__ import annotations

import math
import unittest

from silk_cocoon_recall.silk_ips_ranker import (
    RankerInputItem,
    compute_ips_weight,
    decimal_logsumexp_oracle,
    invalidate_cache,
    rerank_batches,
    score_batch_sequences_invariant,
    score_single_sequence_invariant,
    shifted_logsumexp_and_softmax,
)


class TestSilkIpsRanker(unittest.TestCase):
    """Standalone tests for IPS debiasing, numerical stability, and batch invariance."""

    def setUp(self) -> None:
        invalidate_cache("reset")

    def test_shifted_logsumexp_and_softmax_extreme_logits_stability(self) -> None:
        logits = [500.0, 499.2, -500.0, 0.0, -485.0]
        max_l, lse, probs = shifted_logsumexp_and_softmax(logits, temperature=1.0)
        oracle_lse, oracle_probs = decimal_logsumexp_oracle(logits, temperature=1.0)

        self.assertEqual(max_l, 500.0)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertLess(abs(lse - oracle_lse), 1e-6)
        for p, op in zip(probs, oracle_probs):
            self.assertLess(abs(p - op), 1e-6)

    def test_negative_only_extreme_logits_avoid_underflow_zero_div(self) -> None:
        logits = [-500.0, -501.0, -502.5]
        _, lse, probs = shifted_logsumexp_and_softmax(logits, temperature=1.0)
        oracle_lse, oracle_probs = decimal_logsumexp_oracle(logits, temperature=1.0)
        self.assertLess(abs(lse - oracle_lse), 1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, op in zip(probs, oracle_probs):
            self.assertLess(abs(p - op), 1e-6)

    def test_batch_invariance_between_single_and_padded_batch(self) -> None:
        short_features = (0.94, 0.86, 0.91)
        short_score = score_single_sequence_invariant(short_features)

        padded_batch = [
            RankerInputItem(
                batch_id="SHORT-1",
                raw_logit=2.0,
                rrf_score=0.04,
                exposure_count=40,
                position_index=8,
                quality_features=short_features + (0.0, 0.0, 0.0, 0.0, 0.0),
                valid_mask=(True, True, True, False, False, False, False, False),
            ),
            RankerInputItem(
                batch_id="LONG-2",
                raw_logit=3.0,
                rrf_score=0.05,
                exposure_count=1200,
                position_index=1,
                quality_features=(0.88, 0.82, 0.84, 0.85, 0.86, 0.87, 0.89, 0.90),
                valid_mask=(True,) * 8,
            ),
            RankerInputItem(
                batch_id="SHORT-NOISE-PAD",
                raw_logit=1.0,
                rrf_score=0.02,
                exposure_count=200,
                position_index=4,
                quality_features=short_features + (999.0, -999.0, 50.0, 10.0, 0.0),
                valid_mask=(True, True, True, False, False, False, False, False),
            ),
        ]
        batch_scores = score_batch_sequences_invariant(padded_batch)
        self.assertLess(abs(short_score - batch_scores[0]), 1e-6)
        self.assertLess(abs(short_score - batch_scores[2]), 1e-6)

    def test_ips_debiasing_lifts_low_exposure_high_quality_tail_station(self) -> None:
        head_station = RankerInputItem(
            batch_id="HEAD-HIGH-EXP",
            raw_logit=3.0,
            rrf_score=0.045,
            exposure_count=1500,
            position_index=1,
            quality_features=(0.90, 0.88, 0.89),
        )
        tail_station = RankerInputItem(
            batch_id="TAIL-LOW-EXP",
            raw_logit=3.0,
            rrf_score=0.045,
            exposure_count=25,
            position_index=10,
            quality_features=(0.92, 0.91, 0.93),
        )
        res = rerank_batches([head_station, tail_station], config_hash="hash-ips")
        by_id = {item.batch_id: item for item in res.items}
        self.assertGreater(by_id["TAIL-LOW-EXP"].ips_weight, by_id["HEAD-HIGH-EXP"].ips_weight)
        self.assertEqual(res.items[0].batch_id, "TAIL-LOW-EXP")

    def test_ips_weight_clipping_and_cache_invalidation(self) -> None:
        clipped, weight = compute_ips_weight(
            exposure_count=1,
            position_index=50,
            explicit_propensity=0.001,
            min_propensity=0.05,
            max_weight=8.0,
        )
        self.assertAlmostEqual(clipped, 0.05, places=6)
        self.assertAlmostEqual(weight, 8.0, places=6)

        item = RankerInputItem(
            batch_id="CACHE-ITEM",
            raw_logit=2.5,
            rrf_score=0.04,
            exposure_count=100,
            position_index=2,
            quality_features=(0.9, 0.85),
        )
        r1 = rerank_batches([item], config_hash="cfg-1")
        r2 = rerank_batches([item], config_hash="cfg-1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        invalidate_cache("cfg-2")
        r3 = rerank_batches([item], config_hash="cfg-2")
        self.assertFalse(r3.cache_hit)

    def test_empty_input_and_invalid_temperature_guard(self) -> None:
        empty_res = rerank_batches([], config_hash="cfg-empty")
        self.assertEqual(empty_res.items, ())
        with self.assertRaises(ValueError):
            shifted_logsumexp_and_softmax([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
