"""Unit tests for bale_quota_divider largest-remainder quota conservation."""

from __future__ import annotations

import unittest

from silk_cocoon_recall.bale_quota_divider import (
    StationSlotDemand,
    allocate_bale_quota,
)


class TestBaleQuotaDivider(unittest.TestCase):
    """Standalone tests for Hamilton largest-remainder bale allocation."""

    def test_exact_integer_conservation_across_prime_and_fractional_weights(self) -> None:
        slots = [
            StationSlotDemand("B-1", "ZJ-NX-01", "EXPORT_PRIME", rank_score=0.3333, max_available_bales=80),
            StationSlotDemand("B-2", "JS-DT-06", "GRADE_A", rank_score=0.3333, max_available_bales=80),
            StationSlotDemand("B-3", "ZJ-TX-03", "GRADE_B", rank_score=0.3334, max_available_bales=80),
        ]
        for target in (1, 7, 13, 100, 137):
            plan = allocate_bale_quota(target, slots)
            self.assertTrue(plan.conservation_ok)
            self.assertEqual(plan.total_allocated_bales, target)
            self.assertEqual(sum(line.allocated_bales for line in plan.allocations), target)
            self.assertEqual(plan.status_code, "EXACT_CONSERVED")

    def test_water_filling_respects_capacity_caps_while_conserving_total(self) -> None:
        slots = [
            StationSlotDemand("B-CAP-SMALL", "HN-SZ-08", "EXPORT_PRIME", rank_score=0.90, max_available_bales=15),
            StationSlotDemand("B-CAP-MED", "ZJ-NX-01", "GRADE_A", rank_score=0.40, max_available_bales=50),
            StationSlotDemand("B-CAP-LARGE", "JS-HA-07", "GRADE_B", rank_score=0.20, max_available_bales=90),
        ]
        plan = allocate_bale_quota(100, slots)
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.total_allocated_bales, 100)
        by_id = {line.batch_id: line for line in plan.allocations}
        self.assertLessEqual(by_id["B-CAP-SMALL"].allocated_bales, 15)
        self.assertEqual(by_id["B-CAP-SMALL"].allocated_bales, 15)
        self.assertTrue(by_id["B-CAP-SMALL"].capped)

    def test_partial_supply_shortfall_conserves_available_stock(self) -> None:
        slots = [
            StationSlotDemand("B-S1", "ZJ-NX-01", "EXPORT_PRIME", rank_score=0.7, max_available_bales=25),
            StationSlotDemand("B-S2", "JS-DT-06", "GRADE_A", rank_score=0.5, max_available_bales=20),
        ]
        plan = allocate_bale_quota(80, slots)
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.effective_target_bales, 45)
        self.assertEqual(plan.total_allocated_bales, 45)
        self.assertEqual(plan.unfilled_bales, 35)
        self.assertEqual(plan.status_code, "PARTIAL_CAPACITY_CONSERVED")

    def test_min_guarantee_and_empty_slot_handling(self) -> None:
        slots = [
            StationSlotDemand("B-MIN", "ZJ-TX-03", "GRADE_B", rank_score=0.1, max_available_bales=30, min_guarantee_bales=12),
            StationSlotDemand("B-TOP", "JS-DT-06", "EXPORT_PRIME", rank_score=0.9, max_available_bales=60, min_guarantee_bales=0),
        ]
        plan = allocate_bale_quota(50, slots)
        by_id = {line.batch_id: line for line in plan.allocations}
        self.assertGreaterEqual(by_id["B-MIN"].allocated_bales, 12)
        self.assertEqual(plan.total_allocated_bales, 50)

        empty_plan = allocate_bale_quota(30, [])
        self.assertEqual(empty_plan.status_code, "NO_ELIGIBLE_STATIONS")
        self.assertEqual(empty_plan.total_allocated_bales, 0)

    def test_rejects_invalid_targets_and_impossible_guarantees(self) -> None:
        with self.assertRaises(ValueError):
            allocate_bale_quota(0, [])
        with self.assertRaises(ValueError):
            allocate_bale_quota(
                10,
                [StationSlotDemand("B-BAD", "ZJ-NX-01", "GRADE_A", 0.5, max_available_bales=20, min_guarantee_bales=15)],
            )

    def test_zero_available_stock_returns_zero_allocated_cleanly(self) -> None:
        plan = allocate_bale_quota(
            30,
            [
                StationSlotDemand("B-Z1", "ZJ-NX-01", "GRADE_A", 0.8, max_available_bales=0),
                StationSlotDemand("B-Z2", "JS-DT-06", "GRADE_B", 0.6, max_available_bales=0),
            ],
        )
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.total_allocated_bales, 0)
        self.assertEqual(plan.unfilled_bales, 30)
        self.assertEqual(plan.status_code, "ZERO_AVAILABLE_STOCK")


if __name__ == "__main__":
    unittest.main()
