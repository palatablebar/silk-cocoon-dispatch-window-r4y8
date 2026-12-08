"""Unit tests for cocoon_dispatch_log SHA-256 hash chain and atomic export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from silk_cocoon_recall.cocoon_dispatch_log import (
    DispatchRecordInput,
    export_dispatch_chain_atomic,
    invalidate_cache,
    record_dispatch_batch,
    record_dispatch_event,
    summarize_dispatch_view,
    verify_dispatch_chain,
)
from silk_cocoon_recall.silk_wal_db import GENESIS_HASH, SilkWalDatabase


class TestCocoonDispatchLog(unittest.TestCase):
    """Standalone tests for SHA-256 hash-chained audit ledger and atomic exports."""

    def setUp(self) -> None:
        invalidate_cache("reset")
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_log_test_")
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.db = SilkWalDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_hash_chain_links_from_genesis_and_verifies_intact(self) -> None:
        entries = record_dispatch_batch(
            self.db,
            [
                DispatchRecordInput(
                    entry_id="AUD-1",
                    batch_id="B-01",
                    station_code="ZJ-NX-01",
                    decision="QUOTA_ASSIGNED",
                    reason_code="GRADE_MATCH",
                    config_hash="cfg-a",
                    bales=40,
                ),
                DispatchRecordInput(
                    entry_id="AUD-2",
                    batch_id="B-02",
                    station_code="GX-YZ-05",
                    decision="BLOCKED",
                    reason_code="EPIDEMIC_QUARANTINE",
                    config_hash="cfg-a",
                    bales=0,
                ),
            ],
        )
        self.assertEqual(entries[0].prev_hash, GENESIS_HASH)
        self.assertEqual(entries[1].prev_hash, entries[0].entry_hash)
        verify = verify_dispatch_chain(self.db)
        self.assertTrue(verify.valid)
        self.assertEqual(verify.total_entries, 2)
        self.assertEqual(verify.head_hash, entries[1].entry_hash)

    def test_tamper_in_payload_is_detected_by_chain_verification(self) -> None:
        record_dispatch_event(
            self.db,
            DispatchRecordInput(
                entry_id="AUD-T1",
                batch_id="B-01",
                station_code="ZJ-NX-01",
                decision="RELEASED",
                reason_code="GRADE_MATCH",
                config_hash="cfg-a",
                bales=30,
            ),
        )
        record_dispatch_event(
            self.db,
            DispatchRecordInput(
                entry_id="AUD-T2",
                batch_id="B-02",
                station_code="JS-DT-06",
                decision="QUOTA_ASSIGNED",
                reason_code="GRADE_MATCH",
                config_hash="cfg-a",
                bales=50,
            ),
        )
        self.db._conn.execute(
            "UPDATE dispatch_ledger SET decision = 'BLOCKED' WHERE entry_id = 'AUD-T1'"
        )
        verify = verify_dispatch_chain(self.db)
        self.assertFalse(verify.valid)
        self.assertEqual(verify.broken_seq, 1)

    def test_config_hash_bound_cache_hit_and_invalidation(self) -> None:
        record_dispatch_event(
            self.db,
            DispatchRecordInput(
                entry_id="AUD-C1",
                batch_id="B-01",
                station_code="ZJ-NX-01",
                decision="QUOTA_ASSIGNED",
                reason_code="GRADE_MATCH",
                config_hash="cfg-1",
                bales=25,
            ),
        )
        v1 = summarize_dispatch_view(self.db, config_hash="cfg-1")
        v2 = summarize_dispatch_view(self.db, config_hash="cfg-1")
        self.assertFalse(v1.cache_hit)
        self.assertTrue(v2.cache_hit)
        self.assertEqual(v2.total_bales_allocated, 25)

        invalidate_cache("cfg-2")
        v3 = summarize_dispatch_view(self.db, config_hash="cfg-2")
        self.assertFalse(v3.cache_hit)

    def test_atomic_json_export_writes_valid_document_without_temp_residue(self) -> None:
        record_dispatch_event(
            self.db,
            DispatchRecordInput(
                entry_id="AUD-EXP-1",
                batch_id="B-EXP",
                station_code="HN-SZ-08",
                decision="QUOTA_ASSIGNED",
                reason_code="GRADE_MATCH",
                config_hash="cfg-exp",
                bales=35,
            ),
        )
        dest = Path(self._tmp.name) / "exports" / "chain.json"
        written = export_dispatch_chain_atomic(self.db, dest, "cfg-exp")
        self.assertTrue(written.is_file())
        parsed = json.loads(written.read_text(encoding="utf-8"))
        self.assertTrue(parsed["chain_verification"]["valid"])
        self.assertEqual(len(parsed["entries"]), 1)
        leftover_tmps = list(dest.parent.glob(".dispatch_*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_invalid_decision_and_negative_bales_rejected(self) -> None:
        with self.assertRaises(ValueError):
            DispatchRecordInput(
                entry_id="AUD-BAD",
                batch_id="B-1",
                station_code="ZJ-NX-01",
                decision="UNKNOWN_OP",
                reason_code="X",
                config_hash="cfg",
            ).normalized_payload()
        with self.assertRaises(ValueError):
            DispatchRecordInput(
                entry_id="AUD-BAD2",
                batch_id="B-1",
                station_code="ZJ-NX-01",
                decision="RELEASED",
                reason_code="X",
                config_hash="cfg",
                bales=-5,
            ).normalized_payload()


if __name__ == "__main__":
    unittest.main()
