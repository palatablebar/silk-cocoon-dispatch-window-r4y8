"""Unit tests for reel_multi_hit three-channel recall and RRF fusion."""

from __future__ import annotations

import unittest

from silk_cocoon_recall.cocoon_intent_lexer import lex_procurement_intent
from silk_cocoon_recall.reel_multi_hit import (
    CocoonBatchCandidate,
    cosine_similarity,
    fuse_channels_rrf,
    recall_batches,
)


def _sample_candidates() -> list[CocoonBatchCandidate]:
    return [
        CocoonBatchCandidate(
            batch_id="B-NX-01",
            station_code="ZJ-NX-01",
            station_name="湖州南浔",
            region_code="REG-ZJ-TAIHU",
            season="SPRING",
            grade="EXPORT_PRIME",
            reelable_rate=0.94,
            unwinding_rate=0.83,
            moisture_pct=11.4,
            drying_hours_elapsed=14.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
            available_bales=80,
            fulfillment_ratio=0.96,
            exposure_count=1200,
            position_index=1,
            craft_terms=("春茧", "双宫茧", "高洁净", "出口级"),
            sericin_vector=(0.95, 0.88, 0.93, 0.91, 0.84, 0.92),
        ),
        CocoonBatchCandidate(
            batch_id="B-DT-02",
            station_code="JS-DT-06",
            station_name="东台富安",
            region_code="REG-JS-COAST",
            season="SPRING",
            grade="EXPORT_PRIME",
            reelable_rate=0.95,
            unwinding_rate=0.86,
            moisture_pct=11.1,
            drying_hours_elapsed=11.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
            available_bales=55,
            fulfillment_ratio=0.97,
            exposure_count=40,
            position_index=8,
            craft_terms=("春茧", "冷库鲜茧", "高洁净", "出口级"),
            sericin_vector=(0.96, 0.92, 0.95, 0.94, 0.89, 0.93),
        ),
        CocoonBatchCandidate(
            batch_id="B-HA-03",
            station_code="JS-HA-07",
            station_name="海安曲塘",
            region_code="REG-JS-COAST",
            season="AUTUMN",
            grade="GRADE_A",
            reelable_rate=0.88,
            unwinding_rate=0.75,
            moisture_pct=12.6,
            drying_hours_elapsed=18.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
            available_bales=70,
            fulfillment_ratio=0.85,
            exposure_count=300,
            position_index=4,
            craft_terms=("秋茧", "蒸汽杀蛹", "普通缫丝"),
            sericin_vector=(0.75, 0.72, 0.74, 0.73, 0.70, 0.76),
        ),
    ]


class TestReelMultiHit(unittest.TestCase):
    """Standalone tests for three-channel recall and RRF scale invariance."""

    def test_rrf_scale_invariance_under_single_channel_amplification(self) -> None:
        intent = lex_procurement_intent("春茧 高洁净 出口级 60包")
        candidates = _sample_candidates()

        baseline = recall_batches(intent, candidates)
        scaled_lex = recall_batches(
            intent,
            candidates,
            channel_scale_multipliers={"lexical": 10000.0, "vector": 1.0, "inventory": 1.0},
        )
        scaled_inv = recall_batches(
            intent,
            candidates,
            channel_scale_multipliers={"lexical": 1.0, "vector": 1.0, "inventory": 50000.0},
        )

        base_order = [h.batch_id for h in baseline.hits]
        self.assertEqual([h.batch_id for h in scaled_lex.hits], base_order)
        self.assertEqual([h.batch_id for h in scaled_inv.hits], base_order)
        for b, sl, si in zip(baseline.hits, scaled_lex.hits, scaled_inv.hits):
            self.assertAlmostEqual(b.rrf_score, sl.rrf_score, places=9)
            self.assertAlmostEqual(b.rrf_score, si.rrf_score, places=9)

    def test_fuse_channels_rrf_deterministic_tie_break(self) -> None:
        res = fuse_channels_rrf(
            request_id="REQ-TIE",
            lexical_scores={"B2": 1.0, "B1": 1.0},
            vector_scores={"B2": 0.8, "B1": 0.8},
            inventory_scores={"B2": 0.9, "B1": 0.9},
            rrf_k=60,
        )
        self.assertEqual([h.batch_id for h in res.hits], ["B1", "B2"])

    def test_cosine_similarity_handles_zero_norm_safely(self) -> None:
        self.assertEqual(cosine_similarity((0.0, 0.0, 0.0), (1.0, 2.0, 3.0)), 0.0)
        self.assertAlmostEqual(cosine_similarity((1.0, 0.0), (1.0, 0.0)), 1.0, places=7)

    def test_top_k_limits_and_invalid_parameters(self) -> None:
        intent = lex_procurement_intent("春茧 50包")
        candidates = _sample_candidates()
        limited = recall_batches(intent, candidates, top_k=2)
        self.assertEqual(len(limited.hits), 2)
        self.assertEqual(limited.total_candidates, 3)
        with self.assertRaises(ValueError):
            recall_batches(intent, candidates, rrf_k=0)
        with self.assertRaises(ValueError):
            recall_batches(intent, candidates, channel_scale_multipliers={"lexical": -2.0})

    def test_station_code_boosts_lexical_rank(self) -> None:
        intent = lex_procurement_intent("春茧 JS-DT-06 50包")
        result = recall_batches(intent, _sample_candidates())
        dt_hit = next(h for h in result.hits if h.batch_id == "B-DT-02")
        self.assertEqual(dt_hit.lexical_rank, 1)

    def test_empty_candidate_pool_returns_empty_hits(self) -> None:
        intent = lex_procurement_intent("春茧 50包")
        result = recall_batches(intent, [])
        self.assertEqual(result.total_candidates, 0)
        self.assertEqual(result.hits, ())


if __name__ == "__main__":
    unittest.main()
