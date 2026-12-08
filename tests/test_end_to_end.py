"""End-to-end integration tests covering SilkWorkflow, CLI subcommands, and HTTP API."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from silk_cocoon_recall.cli import main as cli_main
from silk_cocoon_recall.server import create_server
from silk_cocoon_recall.silk_workflow import SilkWorkflow, project_root_dir


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, object] | None = None,
    raw_bytes: bytes | None = None,
) -> tuple[int, dict[str, object]]:
    data = raw_bytes
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw_bytes is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndSilkCocoonRecall(unittest.TestCase):
    """End-to-end verification across workflow, CLI, and live ThreadingHTTPServer."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="silk_e2e_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.workflow = SilkWorkflow(db_path=self.db_path, export_dir=self.export_dir)
        self.server = create_server(host="127.0.0.1", port=0, workflow=self.workflow)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.workflow.close()
        self._tmp.cleanup()

    def test_healthz_and_routes_listing(self) -> None:
        status, health = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["active_version"], 1)

        r_status, routes_doc = _http_json(f"{self.base_url}/routes")
        self.assertEqual(r_status, 200)
        paths = {item["path"] for item in routes_doc["routes"]}  # type: ignore[index]
        self.assertIn("/api/cocoon/recall", paths)
        self.assertIn("/api/ban/publish", paths)
        self.assertIn("/api/dispatch/chain", paths)

    def test_recall_gate_quota_and_chain_verification_over_http(self) -> None:
        status, recall_res = _http_json(
            f"{self.base_url}/api/cocoon/recall",
            method="POST",
            payload={
                "query": "春茧 上车茧率>=90% 解舒率>=75% 含水率<=12.5% 调往杭州丝厂 80包 高洁净 出口级",
                "top_k": 5,
            },
        )
        self.assertEqual(status, 200)
        ranked_ids = [r["batch_id"] for r in recall_res["ranked_batches"]]  # type: ignore[index]
        self.assertIn("CCB-2026-JSDT-003", ranked_ids)
        self.assertNotIn("CCB-2026-GXYZ-006", ranked_ids)
        self.assertNotIn("CCB-2026-ZJJX-005", ranked_ids)
        self.assertNotIn("CCB-2026-SCNC-007", ranked_ids)
        self.assertTrue(recall_res["quota_plan"]["conservation_ok"])  # type: ignore[index]
        self.assertEqual(recall_res["quota_plan"]["total_allocated_bales"], 80)  # type: ignore[index]

        c_status, chain_res = _http_json(f"{self.base_url}/api/dispatch/chain?export=true")
        self.assertEqual(c_status, 200)
        self.assertTrue(chain_res["chain_verification"]["valid"])  # type: ignore[index]
        self.assertTrue(Path(str(chain_res["exported_path"])).is_file())

    def test_ban_publish_invalidates_cache_stale_conflict_returns_409_and_rollback(self) -> None:
        _http_json(
            f"{self.base_url}/api/cocoon/recall",
            method="POST",
            payload={"query": "春茧 50包", "top_k": 4},
        )

        pub_status, pub_res = _http_json(
            f"{self.base_url}/api/ban/publish",
            method="POST",
            payload={
                "expected_version": 1,
                "quarantined_regions": ["REG-GX-NORTH", "REG-ZJ-TAIHU"],
                "quarantined_diseases": ["PEBRINE", "MUSCARDINE"],
                "moisture_reject_pct": 12.0,
                "drying_limit_hours": 20.0,
                "reason": "quarantine taihu temporarily",
                "actor": "e2e-admin",
            },
        )
        self.assertEqual(pub_status, 200)
        self.assertTrue(pub_res["accepted"])
        self.assertEqual(
            set(pub_res["invalidated_caches"]),  # type: ignore[arg-type]
            {"blight_season_gate", "silk_ips_ranker", "cocoon_dispatch_log"},
        )

        stale_status, stale_res = _http_json(
            f"{self.base_url}/api/ban/publish",
            method="POST",
            payload={
                "expected_version": 1,
                "quarantined_regions": [],
                "quarantined_diseases": [],
                "moisture_reject_pct": 15.0,
                "drying_limit_hours": 24.0,
            },
        )
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale_res["status_code"], "STALE_VERSION_CONFLICT")

        rb_status, rb_res = _http_json(
            f"{self.base_url}/api/ban/rollback",
            method="POST",
            payload={"expected_version": 2, "target_version": 1, "reason": "clear taihu"},
        )
        self.assertEqual(rb_status, 200)
        self.assertEqual(rb_res["snapshot"]["version"], 3)  # type: ignore[index]

    def test_gate_quota_and_eval_endpoints(self) -> None:
        g_status, gate_res = _http_json(
            f"{self.base_url}/api/cocoon/gate",
            method="POST",
            payload={
                "target_season": "SPRING",
                "batches": [
                    {
                        "batch_id": "G-1",
                        "station_code": "GX-YZ-05",
                        "region_code": "REG-GX-NORTH",
                        "season": "SPRING",
                        "grade": "GRADE_A",
                        "reelable_rate": 0.92,
                        "unwinding_rate": 0.80,
                        "moisture_pct": 15.0,
                        "drying_hours_elapsed": 30.0,
                        "drying_max_hours": 24.0,
                        "epidemic_diseases": ["PEBRINE"],
                    }
                ],
            },
        )
        self.assertEqual(g_status, 200)
        self.assertEqual(gate_res["verdicts"][0]["winning_rule"], "EPIDEMIC_QUARANTINE")  # type: ignore[index]

        q_status, quota_res = _http_json(
            f"{self.base_url}/api/cocoon/quota",
            method="POST",
            payload={
                "target_bales": 77,
                "slots": [
                    {"batch_id": "S1", "station_code": "ZJ-NX-01", "grade": "EXPORT_PRIME", "rank_score": 0.7, "max_available_bales": 60},
                    {"batch_id": "S2", "station_code": "JS-DT-06", "grade": "GRADE_A", "rank_score": 0.3, "max_available_bales": 60},
                ],
            },
        )
        self.assertEqual(q_status, 200)
        self.assertEqual(quota_res["total_allocated_bales"], 77)

        eval_doc = json.loads(
            (project_root_dir() / "sample_data/silk_eval_cases.json").read_text(encoding="utf-8")
        )
        e_status, eval_res = _http_json(f"{self.base_url}/api/eval/probe", method="POST", payload=eval_doc)
        self.assertEqual(e_status, 200)
        self.assertEqual(eval_res["empty_relevant_count"], 1)
        self.assertEqual(eval_res["all_negative_count"], 1)

    def test_invalid_http_requests_return_400_json(self) -> None:
        s1, b1 = _http_json(
            f"{self.base_url}/api/cocoon/recall",
            method="POST",
            raw_bytes=b"{not-valid-json",
        )
        self.assertEqual(s1, 400)
        self.assertEqual(b1["code"], "INVALID_REQUEST")

        s2, b2 = _http_json(
            f"{self.base_url}/api/cocoon/quota",
            method="POST",
            payload={"target_bales": -5, "slots": []},
        )
        self.assertEqual(s2, 400)
        self.assertEqual(b2["code"], "INVALID_REQUEST")

        s3, b3 = _http_json(
            f"{self.base_url}/api/cocoon/recall",
            method="POST",
            payload={"query": "   ", "top_k": 3},
        )
        self.assertEqual(s3, 400)
        self.assertEqual(b3["code"], "INVALID_REQUEST")

    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli_main(["demo"]), 0)
            self.assertEqual(cli_main(["degraded"]), 0)
            self.assertEqual(cli_main(["eval", "--k", "4"]), 0)
        output = buf.getvalue()
        self.assertIn('"mode": "demo"', output)
        self.assertIn('"mode": "degraded"', output)

    def test_unknown_http_route_returns_404_json(self) -> None:
        status, body = _http_json(f"{self.base_url}/api/nonexistent")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
