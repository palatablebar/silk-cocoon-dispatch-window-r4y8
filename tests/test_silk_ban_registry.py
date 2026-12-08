"""Unit tests for silk_ban_registry SQLite WAL optimistic lock and cache invalidation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from silk_cocoon_recall.blight_season_gate import (
    GateBatchInput,
    QuarantinePolicy,
    arbitrate_batches,
    get_cache_stats as gate_cache_stats,
)
from silk_cocoon_recall.cocoon_dispatch_log import (
    DispatchRecordInput,
    get_cache_stats as dispatch_cache_stats,
    record_dispatch_event,
    summarize_dispatch_view,
)
from silk_cocoon_recall.silk_ban_registry import (
    BanEditionInput,
    get_active_ban_edition,
    initialize_ban_registry,
    list_ban_editions,
    publish_ban_edition,
    rollback_ban_edition,
)
from silk_cocoon_recall.silk_ips_ranker import (
    RankerInputItem,
    get_cache_stats as ranker_cache_stats,
    rerank_batches,
)
from silk_cocoon_recall.silk_wal_db import SilkWalDatabase


def _seed_policy() -> dict[str, object]:
    return {
        "initial_version": 1,
        "quarantined_regions": ["REG-GX-NORTH"],
        "quarantined_diseases": ["PEBRINE", "MUSCARDINE"],
        "moisture_reject_pct": 13.5,
        "drying_limit_hours": 24.0,
        "min_reelable_rate": 0.86,
        "min_unwinding_rate": 0.70,
        "reason": "initial baseline",
        "actor": "test-suite",
    }


class TestSilkBanRegistry(unittest.TestCase):
    """Tests for SQLite WAL optimistic locking, rollback, and cache invalidation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_ban_test_")
        self.db_path = Path(self._tmp.name) / "ban.sqlite3"
        self.db = SilkWalDatabase(self.db_path)
        self.seed_snap = initialize_ban_registry(self.db, _seed_policy())

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_initial_seed_and_wal_journal_mode(self) -> None:
        active = get_active_ban_edition(self.db)
        self.assertEqual(active.version, 1)
        self.assertIn("REG-GX-NORTH", active.quarantined_regions)
        mode = self.db._conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_publish_increments_version_and_changes_config_hash(self) -> None:
        res = publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=("REG-GX-NORTH", "REG-SC-BASIN"),
                quarantined_diseases=("PEBRINE", "MUSCARDINE"),
                moisture_reject_pct=12.8,
                drying_limit_hours=22.0,
                reason="tighten moisture ceiling",
                actor="ops-lead",
            ),
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.status_code, "PUBLISHED")
        assert res.snapshot is not None
        self.assertEqual(res.snapshot.version, 2)
        self.assertNotEqual(res.snapshot.config_hash, self.seed_snap.config_hash)

    def test_stale_expected_version_commit_is_rejected(self) -> None:
        first = publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=("REG-GX-NORTH", "REG-SC-WEST"),
                quarantined_diseases=("PEBRINE",),
                moisture_reject_pct=13.0,
                drying_limit_hours=24.0,
                reason="valid v2",
                actor="ops-a",
            ),
        )
        self.assertTrue(first.accepted)

        stale = publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=(),
                quarantined_diseases=(),
                moisture_reject_pct=18.0,
                drying_limit_hours=36.0,
                reason="stale overwrite attempt",
                actor="ops-b",
            ),
        )
        self.assertFalse(stale.accepted)
        self.assertEqual(stale.status_code, "STALE_VERSION_CONFLICT")
        active = get_active_ban_edition(self.db)
        self.assertEqual(active.version, 2)
        self.assertEqual(active.moisture_reject_pct, 13.0)

    def test_rollback_restores_target_config_hash_with_monotonic_version(self) -> None:
        publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=("REG-GX-NORTH", "REG-SC-BASIN"),
                quarantined_diseases=("PEBRINE", "MUSCARDINE"),
                moisture_reject_pct=12.0,
                drying_limit_hours=20.0,
                reason="temporary freeze",
                actor="ops",
            ),
        )
        rb = rollback_ban_edition(
            self.db,
            expected_version=2,
            target_version=1,
            reason="restore baseline",
            actor="supervisor",
        )
        self.assertTrue(rb.accepted)
        self.assertEqual(rb.status_code, "ROLLED_BACK")
        assert rb.snapshot is not None
        self.assertEqual(rb.snapshot.version, 3)
        self.assertEqual(rb.snapshot.restored_from_version, 1)
        self.assertEqual(rb.snapshot.config_hash, self.seed_snap.config_hash)
        self.assertEqual(len(list_ban_editions(self.db)), 3)

    def test_publish_broadcasts_invalidation_to_three_downstream_caches(self) -> None:
        cfg1 = self.seed_snap.config_hash
        policy1 = QuarantinePolicy(
            version=1,
            config_hash=cfg1,
            quarantined_regions=frozenset({"REG-GX-NORTH"}),
            quarantined_diseases=frozenset({"PEBRINE"}),
            moisture_reject_pct=13.5,
            drying_limit_hours=24.0,
        )
        batch = GateBatchInput(
            batch_id="B-INV-1",
            station_code="ZJ-NX-01",
            region_code="REG-ZJ-TAIHU",
            season="SPRING",
            grade="EXPORT_PRIME",
            reelable_rate=0.94,
            unwinding_rate=0.83,
            moisture_pct=12.0,
            drying_hours_elapsed=12.0,
            drying_max_hours=24.0,
        )
        arbitrate_batches([batch], policy1)
        rerank_batches(
            [
                RankerInputItem(
                    batch_id="B-INV-1",
                    raw_logit=3.0,
                    rrf_score=0.05,
                    exposure_count=100,
                    position_index=1,
                    quality_features=(0.9, 0.85),
                )
            ],
            config_hash=cfg1,
        )
        record_dispatch_event(
            self.db,
            DispatchRecordInput(
                entry_id="AUD-CACHE-1",
                batch_id="B-INV-1",
                station_code="ZJ-NX-01",
                decision="RELEASED",
                reason_code="GRADE_MATCH",
                config_hash=cfg1,
                bales=20,
            ),
        )
        summarize_dispatch_view(self.db, config_hash=cfg1)

        self.assertGreaterEqual(int(gate_cache_stats()["entries"]), 1)
        self.assertGreaterEqual(int(ranker_cache_stats()["entries"]), 1)
        self.assertGreaterEqual(int(dispatch_cache_stats()["entries"]), 1)

        res = publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=("REG-GX-NORTH", "REG-ZJ-TAIHU"),
                quarantined_diseases=("PEBRINE", "MUSCARDINE"),
                moisture_reject_pct=11.5,
                drying_limit_hours=20.0,
                reason="invalidate all downstream caches",
                actor="ops",
            ),
        )
        self.assertTrue(res.accepted)
        self.assertEqual(
            set(res.invalidated_caches),
            {"blight_season_gate", "silk_ips_ranker", "cocoon_dispatch_log"},
        )
        assert res.snapshot is not None
        self.assertEqual(gate_cache_stats()["entries"], 0)
        self.assertEqual(gate_cache_stats()["active_config_hash"], res.snapshot.config_hash)
        self.assertEqual(ranker_cache_stats()["entries"], 0)
        self.assertEqual(ranker_cache_stats()["active_config_hash"], res.snapshot.config_hash)
        self.assertEqual(dispatch_cache_stats()["entries"], 0)
        self.assertEqual(dispatch_cache_stats()["active_config_hash"], res.snapshot.config_hash)

    def test_invalid_thresholds_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            BanEditionInput.from_dict(
                {
                    "expected_version": 1,
                    "moisture_reject_pct": 55.0,
                    "drying_limit_hours": 24.0,
                }
            )


if __name__ == "__main__":
    unittest.main()
