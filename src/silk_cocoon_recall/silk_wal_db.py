"""SQLite WAL persistence layer with BEGIN IMMEDIATE optimistic locking and ledger storage."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


GENESIS_HASH = "0" * 64


class StaleEditionConflictError(RuntimeError):
    """Raised when an optimistic-lock edition update or rollback uses an outdated version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale edition version: expected {expected_version}, active is {actual_version}"
        )


class EditionNotFoundError(LookupError):
    """Raised when a rollback target edition version does not exist."""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(data: Any) -> str:
    """Serialize data deterministically for hashing and ledger signing."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_policy_hash(
    quarantined_regions: list[str] | tuple[str, ...],
    quarantined_diseases: list[str] | tuple[str, ...],
    moisture_reject_pct: float,
    drying_limit_hours: float,
    min_reelable_rate: float,
    min_unwinding_rate: float,
) -> str:
    """Compute canonical SHA-256 fingerprint for quarantine and drying thresholds."""
    payload = {
        "quarantined_regions": sorted({str(r).strip().upper() for r in quarantined_regions if str(r).strip()}),
        "quarantined_diseases": sorted({str(d).strip().upper() for d in quarantined_diseases if str(d).strip()}),
        "moisture_reject_pct": round(float(moisture_reject_pct), 6),
        "drying_limit_hours": round(float(drying_limit_hours), 6),
        "min_reelable_rate": round(float(min_reelable_rate), 6),
        "min_unwinding_rate": round(float(min_unwinding_rate), 6),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def compute_ledger_entry_hash(
    prev_hash: str,
    entry_id: str,
    batch_id: str,
    station_code: str,
    decision: str,
    reason_code: str,
    config_hash: str,
    payload_json: str,
) -> str:
    """Compute SHA-256 link digest over previous hash and canonical dispatch payload."""
    material = "|".join(
        [
            prev_hash,
            entry_id,
            batch_id,
            station_code,
            decision,
            reason_code,
            config_hash,
            payload_json,
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class SilkWalDatabase:
    """Thread-safe SQLite WAL database managing ban editions and SHA-256 dispatch ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_wal()
        self._create_schema()

    def _configure_wal(self) -> None:
        cur = self._conn.cursor()
        try:
            if self.db_path != ":memory:":
                cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA foreign_keys=ON")
        finally:
            cur.close()

    def _create_schema(self) -> None:
        with self._immediate_tx() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ban_editions (
                    edition_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version INTEGER NOT NULL UNIQUE,
                    config_hash TEXT NOT NULL,
                    quarantined_regions_json TEXT NOT NULL,
                    quarantined_diseases_json TEXT NOT NULL,
                    moisture_reject_pct REAL NOT NULL,
                    drying_limit_hours REAL NOT NULL,
                    min_reelable_rate REAL NOT NULL,
                    min_unwinding_rate REAL NOT NULL,
                    reason TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    restored_from_version INTEGER,
                    created_at TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ban_state_singleton (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_ledger (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    batch_id TEXT NOT NULL,
                    station_code TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS intercept_orders (
                    issue_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    request_id TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    ban_version INTEGER NOT NULL DEFAULT 0,
                    decision TEXT NOT NULL,
                    selected_batch_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ISSUED',
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    invalidated_at TEXT,
                    invalidated_reason TEXT
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_intercept_orders_order_id "
                "ON intercept_orders(order_id, issue_seq DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_intercept_orders_request "
                "ON intercept_orders(request_id, issue_seq DESC)"
            )

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
            finally:
                cur.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ensure_seed_edition(self, seed_policy: dict[str, Any]) -> dict[str, Any]:
        """Insert baseline version 1 if no ban edition is stored yet."""
        with self._immediate_tx() as cur:
            row = cur.execute(
                "SELECT active_version FROM ban_state_singleton WHERE singleton_id = 1"
            ).fetchone()
            if row is not None:
                return self._fetch_edition_by_version(cur, int(row["active_version"]))
            regions = sorted({str(r).strip().upper() for r in seed_policy.get("quarantined_regions", []) if str(r).strip()})
            diseases = sorted({str(d).strip().upper() for d in seed_policy.get("quarantined_diseases", []) if str(d).strip()})
            moisture = float(seed_policy.get("moisture_reject_pct", 13.5))
            drying = float(seed_policy.get("drying_limit_hours", 24.0))
            min_reel = float(seed_policy.get("min_reelable_rate", 0.86))
            min_unwind = float(seed_policy.get("min_unwinding_rate", 0.70))
            version = int(seed_policy.get("initial_version", 1))
            cfg_hash = compute_policy_hash(regions, diseases, moisture, drying, min_reel, min_unwind)
            now = utc_now_iso()
            cur.execute(
                """
                INSERT INTO ban_editions (
                    version, config_hash, quarantined_regions_json, quarantined_diseases_json,
                    moisture_reject_pct, drying_limit_hours, min_reelable_rate, min_unwinding_rate,
                    reason, actor, restored_from_version, created_at, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1)
                """,
                (
                    version,
                    cfg_hash,
                    canonical_json(regions),
                    canonical_json(diseases),
                    moisture,
                    drying,
                    min_reel,
                    min_unwind,
                    str(seed_policy.get("reason", "initial policy seed")),
                    str(seed_policy.get("actor", "system-bootstrap")),
                    now,
                ),
            )
            cur.execute(
                """
                INSERT INTO ban_state_singleton (singleton_id, active_version, active_config_hash, updated_at)
                VALUES (1, ?, ?, ?)
                """,
                (version, cfg_hash, now),
            )
            return self._fetch_edition_by_version(cur, version)

    def _row_to_edition(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "version": int(row["version"]),
            "config_hash": str(row["config_hash"]),
            "quarantined_regions": json.loads(row["quarantined_regions_json"]),
            "quarantined_diseases": json.loads(row["quarantined_diseases_json"]),
            "moisture_reject_pct": float(row["moisture_reject_pct"]),
            "drying_limit_hours": float(row["drying_limit_hours"]),
            "min_reelable_rate": float(row["min_reelable_rate"]),
            "min_unwinding_rate": float(row["min_unwinding_rate"]),
            "reason": str(row["reason"]),
            "actor": str(row["actor"]),
            "restored_from_version": row["restored_from_version"],
            "created_at": str(row["created_at"]),
            "is_active": bool(row["is_active"]),
        }

    def _fetch_edition_by_version(self, cur: sqlite3.Cursor, version: int) -> dict[str, Any]:
        row = cur.execute("SELECT * FROM ban_editions WHERE version = ?", (version,)).fetchone()
        if row is None:
            raise EditionNotFoundError(f"Edition version {version} does not exist")
        return self._row_to_edition(row)

    def get_active_edition(self) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                state = cur.execute(
                    "SELECT active_version FROM ban_state_singleton WHERE singleton_id = 1"
                ).fetchone()
                if state is None:
                    raise EditionNotFoundError("No active ban edition initialized")
                return self._fetch_edition_by_version(cur, int(state["active_version"]))
            finally:
                cur.close()

    def list_editions(self) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                rows = cur.execute("SELECT * FROM ban_editions ORDER BY version DESC").fetchall()
                return [self._row_to_edition(r) for r in rows]
            finally:
                cur.close()

    def publish_edition_tx(
        self,
        expected_version: int,
        quarantined_regions: list[str] | tuple[str, ...],
        quarantined_diseases: list[str] | tuple[str, ...],
        moisture_reject_pct: float,
        drying_limit_hours: float,
        min_reelable_rate: float,
        min_unwinding_rate: float,
        reason: str,
        actor: str,
    ) -> tuple[dict[str, Any], int]:
        """Atomically publish a new ban edition if expected_version matches active_version."""
        with self._immediate_tx() as cur:
            state = cur.execute(
                "SELECT active_version FROM ban_state_singleton WHERE singleton_id = 1"
            ).fetchone()
            current_version = int(state["active_version"]) if state is not None else 0
            if int(expected_version) != current_version:
                raise StaleEditionConflictError(int(expected_version), current_version)
            max_row = cur.execute("SELECT COALESCE(MAX(version), 0) AS mv FROM ban_editions").fetchone()
            new_version = int(max_row["mv"]) + 1
            regions = sorted({str(r).strip().upper() for r in quarantined_regions if str(r).strip()})
            diseases = sorted({str(d).strip().upper() for d in quarantined_diseases if str(d).strip()})
            cfg_hash = compute_policy_hash(
                regions,
                diseases,
                moisture_reject_pct,
                drying_limit_hours,
                min_reelable_rate,
                min_unwinding_rate,
            )
            now = utc_now_iso()
            cur.execute("UPDATE ban_editions SET is_active = 0 WHERE is_active = 1")
            cur.execute(
                """
                INSERT INTO ban_editions (
                    version, config_hash, quarantined_regions_json, quarantined_diseases_json,
                    moisture_reject_pct, drying_limit_hours, min_reelable_rate, min_unwinding_rate,
                    reason, actor, restored_from_version, created_at, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1)
                """,
                (
                    new_version,
                    cfg_hash,
                    canonical_json(regions),
                    canonical_json(diseases),
                    float(moisture_reject_pct),
                    float(drying_limit_hours),
                    float(min_reelable_rate),
                    float(min_unwinding_rate),
                    reason,
                    actor,
                    now,
                ),
            )
            cur.execute(
                """
                INSERT INTO ban_state_singleton (singleton_id, active_version, active_config_hash, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    active_version = excluded.active_version,
                    active_config_hash = excluded.active_config_hash,
                    updated_at = excluded.updated_at
                """,
                (new_version, cfg_hash, now),
            )
            return self._fetch_edition_by_version(cur, new_version), current_version

    def rollback_edition_tx(
        self,
        expected_version: int,
        target_version: int,
        reason: str,
        actor: str,
    ) -> tuple[dict[str, Any], int]:
        """Atomically restore an earlier policy snapshot under a new monotonic version."""
        with self._immediate_tx() as cur:
            state = cur.execute(
                "SELECT active_version FROM ban_state_singleton WHERE singleton_id = 1"
            ).fetchone()
            current_version = int(state["active_version"]) if state is not None else 0
            if int(expected_version) != current_version:
                raise StaleEditionConflictError(int(expected_version), current_version)
            if int(target_version) >= current_version or int(target_version) < 1:
                raise EditionNotFoundError(
                    f"Rollback target version {target_version} must be in [1, {current_version - 1}]"
                )
            target = self._fetch_edition_by_version(cur, int(target_version))
            max_row = cur.execute("SELECT COALESCE(MAX(version), 0) AS mv FROM ban_editions").fetchone()
            new_version = int(max_row["mv"]) + 1
            now = utc_now_iso()
            cur.execute("UPDATE ban_editions SET is_active = 0 WHERE is_active = 1")
            cur.execute(
                """
                INSERT INTO ban_editions (
                    version, config_hash, quarantined_regions_json, quarantined_diseases_json,
                    moisture_reject_pct, drying_limit_hours, min_reelable_rate, min_unwinding_rate,
                    reason, actor, restored_from_version, created_at, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    new_version,
                    target["config_hash"],
                    canonical_json(target["quarantined_regions"]),
                    canonical_json(target["quarantined_diseases"]),
                    target["moisture_reject_pct"],
                    target["drying_limit_hours"],
                    target["min_reelable_rate"],
                    target["min_unwinding_rate"],
                    reason,
                    actor,
                    int(target_version),
                    now,
                ),
            )
            cur.execute(
                """
                UPDATE ban_state_singleton
                SET active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (new_version, target["config_hash"], now),
            )
            return self._fetch_edition_by_version(cur, new_version), current_version

    def append_dispatch_entry_tx(
        self,
        entry_id: str,
        batch_id: str,
        station_code: str,
        decision: str,
        reason_code: str,
        config_hash: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a SHA-256 hash-chained audit entry inside an immediate transaction."""
        payload_json = canonical_json(payload)
        now = utc_now_iso()
        with self._immediate_tx() as cur:
            tail = cur.execute(
                "SELECT entry_hash FROM dispatch_ledger ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(tail["entry_hash"]) if tail is not None else GENESIS_HASH
            entry_hash = compute_ledger_entry_hash(
                prev_hash=prev_hash,
                entry_id=entry_id,
                batch_id=batch_id,
                station_code=station_code,
                decision=decision,
                reason_code=reason_code,
                config_hash=config_hash,
                payload_json=payload_json,
            )
            cur.execute(
                """
                INSERT INTO dispatch_ledger (
                    entry_id, batch_id, station_code, decision, reason_code,
                    config_hash, payload_json, prev_hash, entry_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    batch_id,
                    station_code,
                    decision,
                    reason_code,
                    config_hash,
                    payload_json,
                    prev_hash,
                    entry_hash,
                    now,
                ),
            )
            seq = int(cur.lastrowid)
            row = cur.execute("SELECT * FROM dispatch_ledger WHERE seq = ?", (seq,)).fetchone()
            return dict(row)

    def read_dispatch_entries(self, config_hash: str | None = None) -> list[dict[str, Any]]:
        """Read hash-chained dispatch entries in strict sequence order."""
        with self._lock:
            cur = self._conn.cursor()
            try:
                if config_hash:
                    rows = cur.execute(
                        "SELECT * FROM dispatch_ledger WHERE config_hash = ? ORDER BY seq ASC",
                        (config_hash,),
                    ).fetchall()
                else:
                    rows = cur.execute("SELECT * FROM dispatch_ledger ORDER BY seq ASC").fetchall()
                return [dict(r) for r in rows]
            finally:
                cur.close()

    # ------------------------------------------------------------------
    # Interception order registry (拦截单持久化与禁调换版失效)
    # ------------------------------------------------------------------

    def insert_intercept_order_tx(
        self,
        *,
        order_id: str,
        fingerprint: str,
        request_id: str,
        config_hash: str,
        ban_version: int,
        decision: str,
        selected_batch_id: str | None,
        status: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist one interception-order issuance inside an immediate transaction."""
        now = utc_now_iso()
        payload_json = canonical_json(payload)
        with self._immediate_tx() as cur:
            cur.execute(
                """
                INSERT INTO intercept_orders (
                    order_id, fingerprint, request_id, config_hash, ban_version,
                    decision, selected_batch_id, status, payload_json, created_at,
                    invalidated_at, invalidated_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    order_id,
                    fingerprint,
                    request_id,
                    config_hash,
                    int(ban_version),
                    decision,
                    selected_batch_id,
                    status,
                    payload_json,
                    now,
                ),
            )
            seq = int(cur.lastrowid)
            row = cur.execute(
                "SELECT * FROM intercept_orders WHERE issue_seq = ?", (seq,)
            ).fetchone()
            return dict(row)

    def find_active_intercept_order(self, order_id: str) -> dict[str, Any] | None:
        """Return the latest still-ISSUED row for a content-derived order_id."""
        with self._lock:
            cur = self._conn.cursor()
            try:
                row = cur.execute(
                    """
                    SELECT * FROM intercept_orders
                    WHERE order_id = ? AND status = 'ISSUED'
                    ORDER BY issue_seq DESC LIMIT 1
                    """,
                    (order_id,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

    def get_latest_intercept_order(self, order_id: str) -> dict[str, Any] | None:
        """Return the newest issuance row for an order_id regardless of status."""
        with self._lock:
            cur = self._conn.cursor()
            try:
                row = cur.execute(
                    """
                    SELECT * FROM intercept_orders
                    WHERE order_id = ?
                    ORDER BY issue_seq DESC LIMIT 1
                    """,
                    (order_id,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

    def list_intercept_orders(self, request_id: str | None = None) -> list[dict[str, Any]]:
        """List interception order issuances newest first (payload omitted)."""
        with self._lock:
            cur = self._conn.cursor()
            try:
                if request_id:
                    rows = cur.execute(
                        """
                        SELECT issue_seq, order_id, fingerprint, request_id, config_hash,
                               ban_version, decision, selected_batch_id, status,
                               created_at, invalidated_at, invalidated_reason
                        FROM intercept_orders WHERE request_id = ?
                        ORDER BY issue_seq DESC
                        """,
                        (request_id,),
                    ).fetchall()
                else:
                    rows = cur.execute(
                        """
                        SELECT issue_seq, order_id, fingerprint, request_id, config_hash,
                               ban_version, decision, selected_batch_id, status,
                               created_at, invalidated_at, invalidated_reason
                        FROM intercept_orders ORDER BY issue_seq DESC
                        """
                    ).fetchall()
                return [dict(r) for r in rows]
            finally:
                cur.close()

    def invalidate_active_intercept_orders(self, reason: str) -> int:
        """Mark all ISSUED interception orders INVALIDATED (ban rollback/publish)."""
        now = utc_now_iso()
        with self._immediate_tx() as cur:
            cursor = cur.execute(
                """
                UPDATE intercept_orders
                SET status = 'INVALIDATED',
                    invalidated_at = ?,
                    invalidated_reason = ?
                WHERE status = 'ISSUED'
                """,
                (now, reason),
            )
            return int(cursor.rowcount or 0)
