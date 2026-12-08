"""Unit tests for blight_season_gate priority arbitration and config_hash cache."""

from __future__ import annotations

import unittest

from silk_cocoon_recall.blight_season_gate import (
    DEFAULT_RULE_EVALUATORS,
    GateBatchInput,
    QuarantinePolicy,
    RULE_DRYING_TIMEOUT_REJECT,
    RULE_EPIDEMIC_QUARANTINE,
    RULE_GRADE_MATCH,
    RULE_MOLD_MOISTURE_REJECT,
    arbitrate_batches,
    arbitrate_single_batch,
    get_cache_stats,
    invalidate_cache,
)


def _policy(cfg_hash: str = "hash-v1") -> QuarantinePolicy:
    return QuarantinePolicy(
        version=1,
        config_hash=cfg_hash,
        quarantined_regions=frozenset({"REG-GX-NORTH"}),
        quarantined_diseases=frozenset({"PEBRINE", "MUSCARDINE"}),
        moisture_reject_pct=13.5,
        drying_limit_hours=24.0,
        min_reelable_rate=0.86,
        min_unwinding_rate=0.70,
    )


class TestBlightSeasonGate(unittest.TestCase):
    """Standalone tests for rule priority ordering and cache isolation."""

    def setUp(self) -> None:
        invalidate_cache("reset")

    def test_order_independent_priority_quarantine_beats_moisture_and_drying(self) -> None:
        batch = GateBatchInput(
            batch_id="B-MULTI-FAIL",
            station_code="GX-YZ-05",
            region_code="REG-GX-NORTH",
            season="SPRING",
            grade="GRADE_A",
            reelable_rate=0.92,
            unwinding_rate=0.80,
            moisture_pct=15.0,
            drying_hours_elapsed=30.0,
            drying_max_hours=24.0,
            epidemic_diseases=("PEBRINE",),
        )
        policy = _policy()
        forward = arbitrate_single_batch(batch, policy, target_season="SPRING")
        reversed_evaluators = tuple(reversed(DEFAULT_RULE_EVALUATORS))
        backward = arbitrate_single_batch(
            batch,
            policy,
            target_season="SPRING",
            rule_evaluators=reversed_evaluators,
        )

        self.assertFalse(forward.allowed)
        self.assertEqual(forward.winning_rule, RULE_EPIDEMIC_QUARANTINE)
        self.assertEqual(backward.winning_rule, RULE_EPIDEMIC_QUARANTINE)
        self.assertEqual(forward.matched_rules, backward.matched_rules)
        self.assertTrue(forward.conflict_detected)

    def test_moisture_beats_drying_timeout_regardless_of_rule_order(self) -> None:
        batch = GateBatchInput(
            batch_id="B-MOIST-DRY",
            station_code="ZJ-JX-02",
            region_code="REG-ZJ-HANGJIAHU",
            season="SPRING",
            grade="GRADE_B",
            reelable_rate=0.89,
            unwinding_rate=0.76,
            moisture_pct=14.4,
            drying_hours_elapsed=27.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
        )
        policy = _policy()
        forward = arbitrate_single_batch(batch, policy)
        backward = arbitrate_single_batch(
            batch, policy, rule_evaluators=tuple(reversed(DEFAULT_RULE_EVALUATORS))
        )
        self.assertEqual(forward.winning_rule, RULE_MOLD_MOISTURE_REJECT)
        self.assertEqual(backward.winning_rule, RULE_MOLD_MOISTURE_REJECT)

    def test_drying_timeout_beats_grade_match(self) -> None:
        batch = GateBatchInput(
            batch_id="B-DRY-ONLY",
            station_code="SC-NC-04",
            region_code="REG-SC-BASIN",
            season="SPRING",
            grade="GRADE_A",
            reelable_rate=0.92,
            unwinding_rate=0.80,
            moisture_pct=12.0,
            drying_hours_elapsed=26.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
        )
        verdict = arbitrate_single_batch(batch, _policy(), target_season="SPRING")
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.winning_rule, RULE_DRYING_TIMEOUT_REJECT)
        self.assertIn(RULE_GRADE_MATCH, verdict.matched_rules)
        self.assertTrue(verdict.conflict_detected)

    def test_clean_batch_passes_with_grade_match(self) -> None:
        batch = GateBatchInput(
            batch_id="B-CLEAN",
            station_code="ZJ-NX-01",
            region_code="REG-ZJ-TAIHU",
            season="SPRING",
            grade="EXPORT_PRIME",
            reelable_rate=0.94,
            unwinding_rate=0.83,
            moisture_pct=11.4,
            drying_hours_elapsed=14.0,
            drying_max_hours=24.0,
            epidemic_diseases=(),
        )
        verdict = arbitrate_single_batch(batch, _policy(), target_season="SPRING")
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.winning_rule, RULE_GRADE_MATCH)
        self.assertFalse(verdict.conflict_detected)

    def test_cache_hits_on_same_config_hash_and_invalidates_on_hash_change(self) -> None:
        batch = GateBatchInput(
            batch_id="B-CACHE",
            station_code="ZJ-NX-01",
            region_code="REG-ZJ-TAIHU",
            season="SPRING",
            grade="EXPORT_PRIME",
            reelable_rate=0.94,
            unwinding_rate=0.83,
            moisture_pct=12.8,
            drying_hours_elapsed=14.0,
            drying_max_hours=24.0,
        )
        p1 = _policy("hash-v1")
        s1 = arbitrate_batches([batch], p1, target_season="SPRING")
        s2 = arbitrate_batches([batch], p1, target_season="SPRING")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s2.passed_batch_ids, ("B-CACHE",))

        p2 = QuarantinePolicy(
            version=2,
            config_hash="hash-v2",
            quarantined_regions=frozenset({"REG-GX-NORTH"}),
            quarantined_diseases=frozenset({"PEBRINE"}),
            moisture_reject_pct=12.5,
            drying_limit_hours=24.0,
        )
        invalidate_cache("hash-v2")
        s3 = arbitrate_batches([batch], p2, target_season="SPRING")
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.rejected_batch_ids, ("B-CACHE",))
        self.assertEqual(get_cache_stats()["active_config_hash"], "hash-v2")

    def test_muscardine_disease_triggers_epidemic_quarantine(self) -> None:
        batch = GateBatchInput(
            batch_id="B-MUSC",
            station_code="ZJ-TX-03",
            region_code="REG-ZJ-HANGJIAHU",
            season="SPRING",
            grade="GRADE_A",
            reelable_rate=0.92,
            unwinding_rate=0.80,
            moisture_pct=11.5,
            drying_hours_elapsed=10.0,
            drying_max_hours=24.0,
            epidemic_diseases=("MUSCARDINE",),
        )
        verdict = arbitrate_single_batch(batch, _policy(), target_season="SPRING")
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.winning_rule, RULE_EPIDEMIC_QUARANTINE)


if __name__ == "__main__":
    unittest.main()
