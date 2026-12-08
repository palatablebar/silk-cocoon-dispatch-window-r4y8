"""Standard-library ThreadingHTTPServer exposing silk_cocoon_recall JSON endpoints."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from silk_cocoon_recall.silk_workflow import InvalidRequestError, SilkWorkflow


ROUTES_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service health and active ban policy hash"},
    {"method": "GET", "path": "/routes", "summary": "List all available HTTP JSON routes"},
    {"method": "POST", "path": "/api/cocoon/recall", "summary": "Intent lex + 3-path RRF + gate + IPS rank + quota"},
    {"method": "POST", "path": "/api/cocoon/gate", "summary": "Priority arbitration over blight/moisture/drying rules"},
    {"method": "POST", "path": "/api/cocoon/quota", "summary": "Largest-remainder cocoon bale quota allocation"},
    {"method": "POST", "path": "/api/cocoon/intercept-order", "summary": "Build deterministic procurement interception order with batch destinations"},
    {"method": "GET", "path": "/api/cocoon/intercept-order", "summary": "Fetch one persisted interception order by order_id"},
    {"method": "GET", "path": "/api/cocoon/intercept-orders", "summary": "List persisted interception orders and invalidation status"},
    {"method": "POST", "path": "/api/cocoon/interception-order", "summary": "Alias of /api/cocoon/intercept-order"},
    {"method": "GET", "path": "/api/ban/state", "summary": "Inspect SQLite WAL ban edition and downstream caches"},
    {"method": "POST", "path": "/api/ban/publish", "summary": "Optimistic-locked quarantine edition publish"},
    {"method": "POST", "path": "/api/ban/rollback", "summary": "Optimistic-locked quarantine edition rollback"},
    {"method": "POST", "path": "/api/eval/probe", "summary": "Offline Recall@k, MRR, and NDCG@k evaluation"},
    {"method": "GET", "path": "/api/dispatch/chain", "summary": "Verify SHA-256 dispatch ledger and optional export"},
]


class SilkHttpServer(ThreadingHTTPServer):
    """HTTP server carrying a shared SilkWorkflow instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], workflow: SilkWorkflow) -> None:
        self.workflow = workflow
        super().__init__(server_address, SilkRequestHandler)


class SilkRequestHandler(BaseHTTPRequestHandler):
    """JSON-only HTTP handler with strict request validation."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise InvalidRequestError("Missing Content-Length header")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise InvalidRequestError("Invalid Content-Length header") from exc
        if length <= 0 or length > 2_000_000:
            raise InvalidRequestError(f"Invalid request body size: {length}")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidRequestError(f"Malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise InvalidRequestError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        wf: SilkWorkflow = self.server.workflow  # type: ignore[attr-defined]

        try:
            if path == "/healthz":
                state = wf.get_ban_state()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "silk_cocoon_recall",
                        "active_version": state["active_edition"]["version"],
                        "config_hash": state["active_edition"]["config_hash"],
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTES_MANIFEST})
                return
            if path == "/api/ban/state":
                self._send_json(HTTPStatus.OK, wf.get_ban_state())
                return
            if path == "/api/dispatch/chain":
                filter_active = query.get("active_only", ["false"])[0].lower() in {"1", "true", "yes"}
                export_flag = query.get("export", ["false"])[0].lower() in {"1", "true", "yes"}
                if query.get("active_only", ["false"])[0].lower() not in {"1", "0", "true", "false", "yes", "no"}:
                    raise InvalidRequestError("active_only query flag must be boolean")
                self._send_json(
                    HTTPStatus.OK,
                    wf.get_dispatch_chain(
                        filter_active_config=filter_active,
                        export_atomic=export_flag,
                    ),
                )
                return
            if path in {"/api/cocoon/intercept-order", "/api/intercept/order",
                        "/api/cocoon/interception-order"}:
                order_id = query.get("order_id", [""])[0].strip()
                if not order_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "order_id query parameter is required", "code": "INVALID_REQUEST"},
                    )
                    return
                order = wf.get_intercept_order(order_id)
                if order is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Intercept order not found: {order_id}", "code": "NOT_FOUND"},
                    )
                    return
                self._send_json(HTTPStatus.OK, order)
                return
            if path in {"/api/cocoon/intercept-orders", "/api/intercept/orders", "/api/cocoon/intercept"}:
                request_id = query.get("request_id", [""])[0].strip() or None
                self._send_json(HTTPStatus.OK, wf.list_intercept_orders(request_id=request_id))
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"Unknown route: {path}", "code": "NOT_FOUND"},
            )
        except InvalidRequestError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": str(exc), "code": "INVALID_REQUEST"},
            )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        wf: SilkWorkflow = self.server.workflow  # type: ignore[attr-defined]

        try:
            if path not in {
                "/api/cocoon/recall",
                "/api/cocoon/gate",
                "/api/cocoon/quota",
                "/api/cocoon/intercept-order",
                "/api/cocoon/intercept-orders",
                "/api/cocoon/intercept",
                "/api/cocoon/interception-order",
                "/api/intercept/order",
                "/api/ban/publish",
                "/api/ban/rollback",
                "/api/eval/probe",
            }:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": f"Unknown route: {path}", "code": "NOT_FOUND"},
                )
                return

            body = self._read_json_body()
            if path == "/api/cocoon/recall":
                req_obj = body.get("request") or body.get("query") or body
                if isinstance(req_obj, dict) and not any(
                    k in req_obj for k in ("raw_text", "query", "season", "min_reelable_rate", "target_bales")
                ):
                    raise InvalidRequestError("Missing procurement query or request fields")
                top_k = body.get("top_k", 5)
                if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
                    raise InvalidRequestError("top_k must be a positive integer")
                candidates = body.get("candidates")
                if candidates is not None and not isinstance(candidates, list):
                    raise InvalidRequestError("candidates must be a list when provided")
                allocate_quota = bool(body.get("allocate_quota", True))
                record_audit = bool(body.get("record_audit", True))
                result = wf.run_recall(
                    request_payload=req_obj,
                    candidates=candidates,
                    top_k=top_k,
                    allocate_quota=allocate_quota,
                    record_audit=record_audit,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/cocoon/gate":
                self._send_json(HTTPStatus.OK, wf.run_gate_only(body))
                return

            if path == "/api/cocoon/quota":
                self._send_json(HTTPStatus.OK, wf.run_quota_only(body))
                return

            if path in {
                "/api/cocoon/intercept-order",
                "/api/cocoon/intercept-orders",
                "/api/cocoon/intercept",
                "/api/cocoon/interception-order",
                "/api/intercept/order",
            }:
                self._send_json(HTTPStatus.OK, wf.run_intercept_order(body))
                return

            if path == "/api/ban/publish":
                res = wf.publish_ban(body)
                status = HTTPStatus.OK if res.accepted else HTTPStatus.CONFLICT
                self._send_json(status, res.to_dict())
                return

            if path == "/api/ban/rollback":
                res = wf.rollback_ban(body)
                if res.accepted:
                    status = HTTPStatus.OK
                elif res.status_code == "STALE_VERSION_CONFLICT":
                    status = HTTPStatus.CONFLICT
                else:
                    status = HTTPStatus.BAD_REQUEST
                self._send_json(status, res.to_dict())
                return

            if path == "/api/eval/probe":
                self._send_json(HTTPStatus.OK, wf.run_eval(body))
                return
        except (InvalidRequestError, ValueError, TypeError, KeyError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": str(exc), "code": "INVALID_REQUEST"},
            )


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    workflow: SilkWorkflow | None = None,
) -> SilkHttpServer:
    """Create configured ThreadingHTTPServer bound to host and port."""
    wf = workflow or SilkWorkflow()
    return SilkHttpServer((host, port), wf)


def main() -> None:
    host = os.environ.get("SILK_HOST", "0.0.0.0")
    port = int(os.environ.get("SILK_PORT", "8000"))
    server = create_server(host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.workflow.close()


if __name__ == "__main__":
    main()
