"""Unit and integration tests for the cocoon_intercept_order 拦截单 module.

Covers every invariant in the feature spec:
* ban time window effective at start / lifted at end with in-transit collision
  batches barred from the shortlist;
* wait + transit counted into factory-arrival lead time and batches beyond the
  drying limit excluded from IPS debiased ranking;
* deterministic wait-original vs substitute decision near the prep deadline;
* retry-stable batch destinations and content-derived order ids;
* ban publish/rollback invalidating old orders and forcing recomputation;
* HTTP/CLI entry points and compatibility aliases.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from silk_cocoon_recall.cocoon_intercept_order import (
    DECISION_DISPATCH_SUBSTITUTE,
    DECISION_NO_FEASIBLE_BATCH,
    DECISION_WAIT_ORIGINAL,
    DISP_COLLISION_INTERCEPTED,
    DISP_DRYING_EXCLUDED,
    DISP_ORIGINAL_DEFERRED,
    DISP_QUARANTINE_BLOCKED,
    DISP_SUBSTITUTE_SELECTED,
    DISP_WAIT_ORIGINAL,
    InterceptOrderStore,
    BanTimeWindow,
    build_intercept_order,
    build_intercept_order_dict,
    create_intercept_order,
    intervals_collide,
    parse_clock_hours,
)
from silk_cocoon_recall.cli import main as cli_main
from silk_cocoon_recall.silk_ban_registry import (
    BanEditionInput,
    clear_invalidation_listeners,
    initialize_ban_registry,
    publish_ban_edition,
)
from silk_cocoon_recall.server import create_server
from silk_cocoon_recall.silk_wal_db import SilkWalDatabase
from silk_cocoon_recall.silk_workflow import SilkWorkflow, project_root_dir


WINDOW = {"start_at": 4.0, "end_at": 12.0}


def _batch(
    batch_id: str,
    *,
    unwind: float = 0.84,
    reel: float = 0.93,
    moisture: float = 11.7,
    elapsed: float = 8.0,
    drying_max: float = 24.0,
    region: str = "REG-ZJ-TAIHU",
    station: str = "ZJ-NX-01",
    season: str = "SPRING",
    grade: str = "EXPORT_PRIME",
    diseases: tuple[str, ...] = (),
    depart=None,
    transit: float = 5.0,
    wait: float = 0.0,
    in_transit: bool | None = None,
    role: str = "CANDIDATE",
    logit: float = 4.0,
    exposure: int = 200,
    position: int = 2,
    features: tuple[float, ...] | None = None,
) -> dict:
    shipment: dict = {"transit_hours": transit, "wait_hours": wait}
    if depart is not None:
        shipment["depart_at"] = depart
    if in_transit is not None:
        shipment["in_transit"] = in_transit
    return {
        "batch_id": batch_id,
        "station_code": station,
        "region_code": region,
        "season": season,
        "grade": grade,
        "reelable_rate": reel,
        "unwinding_rate": unwind,
        "moisture_pct": moisture,
        "drying_hours_elapsed": elapsed,
        "drying_max_hours": drying_max,
        "epidemic_diseases": list(diseases),
        "available_bales": 40,
        "exposure_count": exposure,
        "position_index": position,
        "raw_quality_logit": logit,
        "quality_features": list(features if features is not None else (reel, unwind, 0.9)),
        "role": role,
        "shipment": shipment,
    }


def _wait_scenario() -> dict:
    """Scenario A: waiting to ban lift still beats the prep deadline."""
    return {
        "request_id": "REQ-TEST-WAIT",
        "destination_mill": "杭州万事利丝绸厂",
        "as_of": 0.0,
        "prep_deadline": 20.0,
        "ban_window": WINDOW,
        "original_batch_id": "B-ORIG",
        "rules": {
            "quarantined_regions": [],
            "quarantined_diseases": [],
            "moisture_reject_pct": 13.5,
            "drying_limit_hours": 24.0,
        },
        "min_reelable_rate": 0.88,
        "min_unwinding_rate": 0.72,
        "max_moisture_pct": 13.0,
        "target_bales": 100,
        "candidates": [
            _batch(
                "B-ORIG", unwind=0.86, reel=0.94, moisture=11.4, elapsed=5.0,
                depart=2.0, transit=5.0, role="ORIGINAL", logit=4.2, exposure=1420, position=1,
                features=(0.94, 0.86, 0.91, 0.89, 0.86),
            ),
            _batch(
                "B-SUB", unwind=0.85, reel=0.95, moisture=11.1, elapsed=6.0,
                depart=0.0, transit=4.0, role="SUBSTITUTE", logit=4.5, exposure=42, position=9,
                region="REG-JS-COAST", station="JS-DT-06",
                features=(0.95, 0.86, 0.94, 0.92, 0.89, 0.93),
            ),
            _batch(
                "B-TRANSIT", elapsed=15.0, depart=-2.0, transit=9.0, in_transit=True,
                region="REG-HN-WEST", station="HN-SZ-08", logit=4.1, exposure=28, position=11,
            ),
            _batch(
                "B-DRY", unwind=0.74, reel=0.90, moisture=12.6, elapsed=22.5,
                depart=0.0, transit=2.0, region="REG-ZJ-HANGJIAHU", station="ZJ-JX-02",
                grade="GRADE_B", logit=1.6, exposure=640, position=3, features=(0.90, 0.74, 0.75),
            ),
            _batch(
                "B-GATE", unwind=0.81, reel=0.92, moisture=14.8, elapsed=27.5,
                depart=0.0, transit=3.0, region="REG-GX-NORTH", station="GX-YZ-05",
                season="AUTUMN", diseases=("PEBRINE",), logit=3.1, exposure=520, position=5,
            ),
        ],
    }


def _http_json(url: str, method: str = "GET", payload: dict | None = None):
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestBanWindowGeometry(unittest.TestCase):
    """Time-window boundary and parsing semantics."""

    def test_collision_geometry_half_open_window(self) -> None:
        # Positive overlap with [4, 12).
        self.assertTrue(intervals_collide(2.0, 8.0, 4.0, 12.0))
        self.assertTrue(intervals_collide(3.0, 13.0, 4.0, 12.0))
        self.assertTrue(intervals_collide(5.0, 9.0, 4.0, 12.0))
        self.assertTrue(intervals_collide(-2.0, 5.0, 4.0, 12.0))
        # Touching the inclusive-start instant at arrival does not collide.
        self.assertFalse(intervals_collide(0.0, 4.0, 4.0, 12.0))
        # Departing exactly at the lifted end does not collide.
        self.assertFalse(intervals_collide(12.0, 17.0, 4.0, 12.0))
        # Fully outside.
        self.assertFalse(intervals_collide(0.0, 3.0, 4.0, 12.0))
        self.assertFalse(intervals_collide(13.0, 18.0, 4.0, 12.0))

    def test_window_from_dict_aliases_and_list(self) -> None:
        w1 = BanTimeWindow.from_dict({"ban_start": 2, "ban_end": 8})
        self.assertEqual((w1.start_at, w1.end_at), (2.0, 8.0))
        w2 = BanTimeWindow.from_dict(["2026-06-10T12:00:00Z", "2026-06-10T20:00:00Z"])
        self.assertAlmostEqual(w2.end_at - w2.start_at, 8.0)
        w3 = BanTimeWindow.from_dict({"禁调起点": "08:00", "禁调终点": "20:00"})
        self.assertEqual((w3.start_at, w3.end_at), (8.0, 20.0))
        with self.assertRaises(ValueError):
            BanTimeWindow.from_dict({"start_at": 10, "end_at": 10})

    def test_clock_duration_parsing(self) -> None:
        self.assertEqual(parse_clock_hours("4h"), 4.0)
        self.assertEqual(parse_clock_hours("30m"), 0.5)
        self.assertEqual(parse_clock_hours("08:00"), 8.0)
        self.assertAlmostEqual(parse_clock_hours("2026-06-10T08:00:00Z")
                               - parse_clock_hours("2026-06-10T00:00:00Z"), 8.0)


class TestInterceptDecisionEngine(unittest.TestCase):
    """Core wait/substitute decision and timing invariants."""

    def setUp(self) -> None:
        self.payload = _wait_scenario()

    def test_wait_original_retains_high_unwinding_spring_batch(self) -> None:
        order = build_intercept_order(self.payload)
        doc = order.to_dict()
        self.assertEqual(order.decision, DECISION_WAIT_ORIGINAL)
        self.assertEqual(order.selected_batch_id, "B-ORIG")
        self.assertTrue(order.order_id.startswith("IO-"))
        self.assertEqual(order.destination_map()["B-ORIG"], DISP_WAIT_ORIGINAL)

        orig = order.line_by_id("B-ORIG")
        assert orig is not None
        self.assertEqual(orig.reason_code, "WAIT_FOR_BAN_LIFT")
        # Wait from as_of=0 until ban lift at 12, plus 5h transit.
        self.assertEqual(orig.planned_depart_at, 12.0)
        self.assertEqual(orig.wait_hours, 12.0)
        self.assertEqual(orig.transit_hours, 5.0)
        self.assertEqual(orig.arrival_offset_hours, 17.0)
        self.assertEqual(orig.planned_arrival_at, 17.0)
        self.assertEqual(orig.ban_wait_hours, 10.0)
        # drying elapsed 5 + arrival horizon 17 = 22 <= 24.
        self.assertEqual(orig.drying_total_hours, 22.0)
        self.assertTrue(orig.drying_ok)
        self.assertEqual(orig.deadline_slack_hours, 3.0)
        self.assertTrue(orig.timely)
        self.assertTrue(orig.ranking_eligible)
        self.assertIsNotNone(orig.rank)
        self.assertTrue(orig.selected)
        self.assertIn("高解舒", doc["decision_message_zh"])
        self.assertEqual(doc["counts"]["wait_original_count"], 1)

    def test_in_transit_collision_batch_is_barred_from_shortlist(self) -> None:
        order = build_intercept_order(self.payload)
        transit = order.line_by_id("B-TRANSIT")
        assert transit is not None
        self.assertEqual(transit.disposition, DISP_COLLISION_INTERCEPTED)
        self.assertEqual(transit.reason_code, "BAN_WINDOW_COLLISION")
        self.assertTrue(transit.declared_collision)
        self.assertTrue(transit.in_transit)
        self.assertFalse(transit.ranking_eligible)
        self.assertIsNone(transit.rank)
        ranked_ids = {item["batch_id"] for item in order.ranking}
        self.assertNotIn("B-TRANSIT", ranked_ids)
        self.assertEqual(order.counts["collision_intercepted_count"], 1)

    def test_drying_beyond_limit_excluded_from_ips_ranking(self) -> None:
        order = build_intercept_order(self.payload)
        dry = order.line_by_id("B-DRY")
        assert dry is not None
        self.assertEqual(dry.disposition, DISP_DRYING_EXCLUDED)
        self.assertEqual(dry.reason_code, "DRYING_LIMIT_EXCEEDED")
        # 22.5 elapsed + 2h arrival horizon = 24.5 > 24.
        self.assertEqual(dry.drying_total_hours, 24.5)
        self.assertFalse(dry.drying_ok)
        self.assertFalse(dry.ranking_eligible)
        self.assertIsNone(dry.rank)
        self.assertNotIn("B-DRY", {item["batch_id"] for item in order.ranking})

    def test_epidemic_quarantine_wins_over_moisture_and_drying(self) -> None:
        payload = copy.deepcopy(self.payload)
        payload["rules"] = {
            "quarantined_regions": ["REG-GX-NORTH"],
            "quarantined_diseases": ["PEBRINE"],
            "moisture_reject_pct": 13.5,
            "drying_limit_hours": 24.0,
        }
        order = build_intercept_order(payload)
        gate_line = order.line_by_id("B-GATE")
        assert gate_line is not None
        self.assertEqual(gate_line.disposition, DISP_QUARANTINE_BLOCKED)
        self.assertEqual(gate_line.reason_code, "EPIDEMIC_QUARANTINE")
        self.assertFalse(gate_line.gate_allowed)
        self.assertNotIn("B-GATE", {item["batch_id"] for item in order.ranking})

    def test_substitute_standby_is_ranked_by_ips(self) -> None:
        order = build_intercept_order(self.payload)
        sub = order.line_by_id("B-SUB")
        assert sub is not None
        self.assertEqual(sub.disposition, "SUBSTITUTE_STANDBY")
        self.assertTrue(sub.ranking_eligible)
        self.assertIsNotNone(sub.final_rank_score)
        # IPS ranking only contains schedule+drying eligible batches.
        self.assertEqual({item["batch_id"] for item in order.ranking}, {"B-ORIG", "B-SUB"})

    def test_deadline_crunch_switches_to_ranked_substitute(self) -> None:
        payload = copy.deepcopy(self.payload)
        payload["prep_deadline"] = 16.0  # wait plan arrives at 17 -> misses
        order = build_intercept_order(payload)
        self.assertEqual(order.decision, DECISION_DISPATCH_SUBSTITUTE)
        self.assertEqual(order.selected_batch_id, "B-SUB")
        orig = order.line_by_id("B-ORIG")
        sub = order.line_by_id("B-SUB")
        assert orig is not None and sub is not None
        self.assertEqual(orig.disposition, DISP_ORIGINAL_DEFERRED)
        self.assertEqual(orig.reason_code, "PREP_DEADLINE_MISSED")
        self.assertFalse(orig.timely)
        self.assertEqual(orig.planned_arrival_at, 17.0)
        self.assertEqual(sub.disposition, DISP_SUBSTITUTE_SELECTED)
        self.assertTrue(sub.selected)
        self.assertEqual(sub.planned_arrival_at, 4.0)
        # The chosen substitute is the top of the deterministic IPS ranking.
        self.assertEqual(order.ranking[0]["batch_id"], "B-SUB")
        self.assertIn("改调", order.decision_message_zh)

    def test_no_feasible_batch_when_every_path_fails(self) -> None:
        payload = copy.deepcopy(self.payload)
        payload["prep_deadline"] = 3.0
        # Substitute cannot arrive in time and its planned crossing is blocked.
        payload["candidates"][1]["shipment"] = {"depart_at": 1.0, "transit_hours": 9.0}
        order = build_intercept_order(payload)
        self.assertEqual(order.decision, DECISION_NO_FEASIBLE_BATCH)
        self.assertIsNone(order.selected_batch_id)
        self.assertEqual(order.counts["substitute_selected_count"], 0)

    def test_retry_is_deterministic_across_calls_and_alias_entry(self) -> None:
        doc1 = build_intercept_order_dict(self.payload)
        doc2 = create_intercept_order(copy.deepcopy(self.payload)).to_dict()
        self.assertEqual(doc1, doc2)
        self.assertEqual(doc1["order_id"], doc2["order_id"])
        destinations1 = {line["batch_id"]: line["disposition"] for line in doc1["lines"]}
        destinations2 = {line["batch_id"]: line["disposition"] for line in doc2["lines"]}
        self.assertEqual(destinations1, destinations2)

    def test_nested_request_envelope_and_iso_times(self) -> None:
        iso_payload = {
            "request": {
                "request_id": "REQ-ISO-WAIT",
                "destination_mill": "嘉兴绸厂",
                "season": "SPRING",
            },
            "as_of": "2026-06-10T08:00:00Z",
            "prep_deadline": "2026-06-10T18:00:00Z",
            "ban_window": {"start_at": "2026-06-10T10:00:00Z", "end_at": "2026-06-10T14:00:00Z"},
            "original_batch_id": "O1",
            "rules": {"quarantined_regions": [], "quarantined_diseases": []},
            "candidates": [
                _batch(
                    "O1", elapsed=8.0, depart="2026-06-10T09:00:00Z", transit=4.0, role="ORIGINAL",
                ),
                _batch(
                    "S1", elapsed=6.0, depart="2026-06-10T08:00:00Z", transit=3.0, role="SUBSTITUTE",
                    region="REG-JS-COAST", station="JS-DT-06",
                ),
            ],
        }
        order = build_intercept_order(iso_payload)
        self.assertEqual(order.request_id, "REQ-ISO-WAIT")
        # Wait from 08:00 to lift 14:00 = 6h, +4h transit => arrival 18:00 == deadline.
        orig = order.line_by_id("O1")
        assert orig is not None
        self.assertEqual(order.decision, DECISION_WAIT_ORIGINAL)
        self.assertEqual(orig.wait_hours, 6.0)
        self.assertEqual(orig.arrival_offset_hours, 10.0)
        self.assertTrue(orig.timely)

    def test_original_auto_derived_as_top_unwinding_spring(self) -> None:
        payload = {
            "request_id": "REQ-AUTO-ORIG",
            "destination_mill": "杭州丝厂",
            "as_of": 0.0,
            "prep_deadline": 30.0,
            "ban_window": WINDOW,
            "rules": {"quarantined_regions": [], "quarantined_diseases": []},
            # No original_batch_id and no role flags: B-HIGH has the highest
            # unwinding rate among spring batches and should be auto-designated.
            "candidates": [
                _batch("B-LOW", unwind=0.74, depart=0.0, transit=3.0),
                _batch("B-HIGH", unwind=0.88, reel=0.95, elapsed=4.0, depart=2.0, transit=4.0),
                _batch("B-AUT", unwind=0.90, season="AUTUMN", depart=0.0, transit=2.0),
            ],
        }
        order = build_intercept_order(payload)
        self.assertEqual(order.original_batch_id, "B-HIGH")
        self.assertEqual(order.selected_batch_id, "B-HIGH")
        self.assertIn(order.decision, (DECISION_WAIT_ORIGINAL, "DISPATCH_ORIGINAL"))

    def test_invalid_payloads_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            build_intercept_order({})
        bad_window = copy.deepcopy(self.payload)
        bad_window["ban_window"] = {"start_at": 12, "end_at": 4}
        with self.assertRaises(ValueError):
            build_intercept_order(bad_window)
        dup = copy.deepcopy(self.payload)
        dup["candidates"][1]["batch_id"] = "B-ORIG"
        with self.assertRaises(ValueError):
            build_intercept_order(dup)


class TestInterceptOrderStoreAndBanRollback(unittest.TestCase):
    """Persistence, idempotent replay, and ban-change invalidation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_io_test_")
        self.db_path = Path(self._tmp.name) / "intercept.sqlite3"
        self.db = SilkWalDatabase(self.db_path)

    def tearDown(self) -> None:
        clear_invalidation_listeners()
        self.db.close()
        self._tmp.cleanup()

    def _seed_policy(self) -> dict:
        return {
            "initial_version": 1,
            "quarantined_regions": ["REG-GX-NORTH"],
            "quarantined_diseases": ["PEBRINE"],
            "moisture_reject_pct": 13.5,
            "drying_limit_hours": 24.0,
            "min_reelable_rate": 0.86,
            "min_unwinding_rate": 0.70,
            "reason": "test baseline",
            "actor": "test-suite",
        }

    def test_store_replays_active_order_and_reissues_after_invalidation(self) -> None:
        store = InterceptOrderStore(self.db)
        payload = _wait_scenario()
        order = build_intercept_order(payload)

        saved1, replayed1 = store.save(order)
        self.assertFalse(replayed1)
        self.assertEqual(saved1.issue_seq, 1)
        self.assertEqual(saved1.record_status, "ISSUED")

        saved2, replayed2 = store.save(build_intercept_order(copy.deepcopy(payload)))
        self.assertTrue(replayed2)
        self.assertEqual(saved2.issue_seq, 1)
        self.assertTrue(saved2.replayed)
        self.assertEqual(len(store.list_orders()), 1)

        invalidated = store.invalidate_all_active(reason="BAN_EDITION_CHANGED")
        self.assertEqual(invalidated, 1)
        self.assertIsNone(self.db.find_active_intercept_order(order.order_id))

        saved3, replayed3 = store.save(build_intercept_order(copy.deepcopy(payload)))
        self.assertFalse(replayed3)
        self.assertEqual(saved3.issue_seq, 2)
        rows = store.list_orders()
        self.assertEqual(len(rows), 2)
        statuses = {row["issue_seq"]: row["status"] for row in rows}
        self.assertEqual(statuses[1], "INVALIDATED")
        self.assertEqual(statuses[2], "ISSUED")

        fetched = store.get_order(order.order_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.decision, DECISION_WAIT_ORIGINAL)

    def test_ban_broadcast_listener_invalidates_store_orders(self) -> None:
        initialize_ban_registry(self.db, self._seed_policy())
        store = InterceptOrderStore(self.db, auto_listen=True)
        self.addCleanup(store.detach)
        order = build_intercept_order(_wait_scenario())
        store.save(order)

        result = publish_ban_edition(
            self.db,
            BanEditionInput(
                expected_version=1,
                quarantined_regions=("REG-GX-NORTH", "REG-ZJ-TAIHU"),
                quarantined_diseases=("PEBRINE",),
                moisture_reject_pct=13.0,
                drying_limit_hours=22.0,
                reason="listener invalidation test",
                actor="test-suite",
            ),
        )
        self.assertTrue(result.accepted)
        row = self.db.get_latest_intercept_order(order.order_id)
        self.assertEqual(row["status"], "INVALIDATED")
        self.assertEqual(row["invalidated_reason"], "BAN_EDITION_CHANGED")


class TestWorkflowInterceptLifecycle(unittest.TestCase):
    """Full workflow: retry stability, publish/rollback invalidation + recompute."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_io_wf_")
        self.db_path = Path(self._tmp.name) / "wf.sqlite3"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.wf = SilkWorkflow(db_path=self.db_path, export_dir=self.export_dir)
        self.sample = json.loads(
            (project_root_dir() / "sample_data/intercept_order_request.json").read_text(encoding="utf-8")
        )

    def tearDown(self) -> None:
        self.wf.close()
        self._tmp.cleanup()

    def _destinations(self, doc: dict) -> dict[str, str]:
        return {line["batch_id"]: line["disposition"] for line in doc["lines"]}

    def test_retry_then_publish_and_rollback_invalidate_and_recompute(self) -> None:
        first = self.wf.run_intercept_order(self.sample)
        self.assertEqual(first["decision"], DECISION_WAIT_ORIGINAL)
        order_id = first["order_id"]
        self.assertFalse(first["persistence"]["replayed"])
        destinations_v1 = self._destinations(first)

        # Unchanged arrangements + rules => retry returns the same order.
        retry = self.wf.run_intercept_order(copy.deepcopy(self.sample))
        self.assertTrue(retry["persistence"]["replayed"])
        self.assertEqual(retry["order_id"], order_id)
        self.assertEqual(self._destinations(retry), destinations_v1)
        self.assertEqual(self.wf.list_intercept_orders()["count"], 1)

        # Publish a rule edition locking the original batch's region.
        pub = self.wf.publish_ban(
            {
                "expected_version": 1,
                "quarantined_regions": ["REG-GX-NORTH", "REG-SC-WEST", "REG-ZJ-TAIHU"],
                "quarantined_diseases": ["PEBRINE", "MUSCARDINE"],
                "moisture_reject_pct": 13.5,
                "drying_limit_hours": 24.0,
                "reason": "lock taihu original region",
                "actor": "test",
            }
        )
        self.assertTrue(pub.accepted)
        # The built-in broadcast contract keeps exactly the three legacy caches.
        self.assertEqual(
            set(pub.invalidated_caches),
            {"blight_season_gate", "silk_ips_ranker", "cocoon_dispatch_log"},
        )
        old = self.wf.get_intercept_order(order_id)
        self.assertEqual(old["status"], "INVALIDATED")

        # Recompute under the new rules => original quarantined, substitute chosen.
        v2 = self.wf.run_intercept_order(copy.deepcopy(self.sample))
        self.assertEqual(v2["decision"], DECISION_DISPATCH_SUBSTITUTE)
        self.assertEqual(v2["selected_batch_id"], "CCB-2026-JSDT-102")
        self.assertEqual(
            {l["batch_id"]: l["disposition"] for l in v2["lines"]}["CCB-2026-ZJNX-101"],
            DISP_QUARANTINE_BLOCKED,
        )

        # Roll back to the v1 rule snapshot (monotonic edition version 3).
        rb = self.wf.rollback_ban(
            {"expected_version": 2, "target_version": 1, "reason": "lift taihu", "actor": "test"}
        )
        self.assertTrue(rb.accepted)
        self.assertEqual(rb.snapshot.version, 3)
        self.assertEqual(self.wf.get_intercept_order(v2["order_id"])["status"], "INVALIDATED")

        # Recompute under restored rule content => same destinations as v1.
        v3 = self.wf.run_intercept_order(copy.deepcopy(self.sample))
        self.assertEqual(v3["decision"], DECISION_WAIT_ORIGINAL)
        self.assertEqual(v3["selected_batch_id"], "CCB-2026-ZJNX-101")
        self.assertEqual(self._destinations(v3), destinations_v1)

        # Audit hash chain remains intact after deterministic intercept entries.
        chain = self.wf.get_dispatch_chain()
        self.assertTrue(chain["chain_verification"]["valid"])

    def test_switch_sample_decides_substitute(self) -> None:
        switch = json.loads(
            (project_root_dir() / "sample_data/intercept_order_switch.json").read_text(encoding="utf-8")
        )
        doc = self.wf.run_intercept_order(switch)
        self.assertEqual(doc["decision"], DECISION_DISPATCH_SUBSTITUTE)
        self.assertEqual(doc["selected_batch_id"], "CCB-2026-JSDT-202")
        orig = next(l for l in doc["lines"] if l["batch_id"] == "CCB-2026-ZJNX-201")
        self.assertEqual(orig["disposition"], DISP_ORIGINAL_DEFERRED)

    def test_natural_language_query_envelope_is_lexed(self) -> None:
        scenario = _wait_scenario()
        payload = {
            "query": "春茧 上车茧率>=88% 解舒率>=72% 含水率<=13.0% 调往杭州万事利丝绸厂 100包",
            "as_of": 0.0,
            "prep_deadline": 20.0,
            "ban_window": WINDOW,
            "original_batch_id": "B-ORIG",
            "candidates": scenario["candidates"],
        }
        doc = self.wf.run_intercept_order(payload)
        self.assertEqual(doc["decision"], DECISION_WAIT_ORIGINAL)
        self.assertEqual(doc["destination_mill"], "杭州万事利丝绸厂")
        self.assertTrue(doc["request_id"].startswith("REQ-"))


class TestInterceptHttpAndCli(unittest.TestCase):
    """HTTP API aliases and CLI entry point."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_io_http_")
        self.wf = SilkWorkflow(
            db_path=Path(self._tmp.name) / "http.sqlite3",
            export_dir=Path(self._tmp.name) / "exports",
        )
        self.server = create_server(host="127.0.0.1", port=0, workflow=self.wf)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.wf.close()
        self._tmp.cleanup()

    def test_http_issue_fetch_list_and_alias_routes(self) -> None:
        status, routes = _http_json(f"{self.base}/routes")
        self.assertEqual(status, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/cocoon/intercept-order", paths)

        payload = _wait_scenario()
        status, order = _http_json(
            f"{self.base}/api/cocoon/intercept-order", method="POST", payload=payload
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(order["decision"], DECISION_WAIT_ORIGINAL)
        order_id = order["order_id"]

        status, fetched = _http_json(
            f"{self.base}/api/cocoon/intercept-order?order_id={order_id}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(fetched["order_id"], order_id)

        status, listing = _http_json(f"{self.base}/api/cocoon/intercept-orders")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(listing["count"], 1)

        # Compatibility alias path.
        status, alias_order = _http_json(
            f"{self.base}/api/intercept/order", method="POST", payload=_wait_scenario()
        )
        self.assertEqual(status, 200, alias_order)
        self.assertEqual(alias_order["decision"], DECISION_WAIT_ORIGINAL)

        status, missing = _http_json(
            f"{self.base}/api/cocoon/intercept-order?order_id=IO-DOESNOTEXIST"
        )
        self.assertEqual(status, 404)
        self.assertEqual(missing["code"], "NOT_FOUND")

        # Invalid payload -> 400 JSON.
        status, bad = _http_json(
            f"{self.base}/api/cocoon/intercept-order", method="POST", payload={"candidates": []}
        )
        self.assertEqual(status, 400)
        self.assertEqual(bad["code"], "INVALID_REQUEST")

    def test_cli_intercept_command(self) -> None:
        sample = project_root_dir() / "sample_data/intercept_order_request.json"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["intercept", "--input", str(sample)])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn('"decision": "WAIT_ORIGINAL"', text)
        self.assertIn("IO-", text)


if __name__ == "__main__":
    unittest.main()
