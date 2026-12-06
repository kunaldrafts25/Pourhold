"""Durable SQLite repository with BEGIN IMMEDIATE transactions and WAL mode."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from backend.app.delivery_simulator import DELIVERY_STEPS, delivery_updates
from backend.app.models import (
    ActionProposalRecord,
    AuditEventRecord,
    CallerSessionRecord,
    CaseStatus,
    ConfirmHoldResponse,
    DemoDeliveryAction,
    DemoDeliveryRequest,
    DemoDeliveryResponse,
    DispatcherActionResponse,
    FixtureMode,
    LoadRecord,
    OperationReceiptRecord,
    OrderRecord,
    OrderView,
    OrganizationRecord,
    PourHoldError,
    RemindCaseResponse,
    ReviewCaseRecord,
)
from backend.app.repository import (
    StoreRepository,
    build_seed_records,
    format_receipt_code,
    new_id,
    utc_after_seconds_iso,
    utc_now_iso,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS organizations (
    org_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    plant_id TEXT NOT NULL,
    plant_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    plant_id TEXT NOT NULL,
    site_name TEXT NOT NULL,
    site_code TEXT NOT NULL,
    mix_grade TEXT NOT NULL,
    total_volume_m3 REAL NOT NULL,
    customer_name TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loads (
    load_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    org_id TEXT NOT NULL,
    plant_id TEXT NOT NULL,
    load_seq INTEGER NOT NULL,
    volume_m3 REAL NOT NULL,
    mix_grade TEXT NOT NULL,
    status TEXT NOT NULL,
    batch_started_at TEXT,
    held_at TEXT,
    held_by TEXT,
    hold_reason TEXT,
    scheduled_window TEXT,
    truck_id TEXT,
    delivery_ticket_id TEXT,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS caller_sessions (
    session_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    site_scope TEXT,
    voice_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    active_proposal_id TEXT,
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action_proposals (
    proposal_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    org_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    load_id TEXT NOT NULL,
    load_seq INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    revision INTEGER NOT NULL,
    expected_version INTEGER NOT NULL,
    operation_id TEXT NOT NULL UNIQUE,
    canonical_readback TEXT NOT NULL,
    intent_summary TEXT NOT NULL,
    caller_utterance TEXT NOT NULL,
    correction_detected INTEGER NOT NULL DEFAULT 0,
    superseded_phrase TEXT,
    status TEXT NOT NULL,
    invalidation_reason TEXT,
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS operation_receipts (
    operation_id TEXT PRIMARY KEY,
    receipt_code TEXT NOT NULL UNIQUE,
    org_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    session_id TEXT,
    proposal_id TEXT,
    order_id TEXT NOT NULL,
    load_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    sub_reason TEXT,
    message TEXT NOT NULL,
    before_status TEXT,
    after_status TEXT,
    load_version_before INTEGER,
    load_version_after INTEGER,
    case_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_cases (
    case_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    plant_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    load_id TEXT NOT NULL,
    case_type TEXT NOT NULL,
    status TEXT NOT NULL,
    priority TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    summary TEXT NOT NULL,
    operation_id TEXT,
    receipt_code TEXT,
    reminder_count INTEGER NOT NULL DEFAULT 0,
    last_reminded_at TEXT,
    overdue_at TEXT,
    resolved_at TEXT,
    resolved_by TEXT,
    resolution_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    org_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    load_id TEXT,
    session_id TEXT,
    proposal_id TEXT,
    operation_id TEXT,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_org_site ON orders(org_id, site_name);
CREATE INDEX IF NOT EXISTS idx_loads_order ON loads(order_id, load_seq);
CREATE INDEX IF NOT EXISTS idx_proposals_session ON action_proposals(session_id, status);
CREATE INDEX IF NOT EXISTS idx_cases_org_status ON review_cases(org_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_order_seq ON audit_events(order_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS idx_demo_event_operation ON audit_events(operation_id)
    WHERE actor_role = 'demo_simulator' AND operation_id IS NOT NULL;
"""


class SQLiteStore(StoreRepository):
    """Durable SQLite persistence backend using BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=10.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._conn = conn
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._get_conn()

    def initialize(self) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.executescript(_SCHEMA_SQL)
        with self._write_tx() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(loads)")}
            if "truck_id" not in columns:
                conn.execute("ALTER TABLE loads ADD COLUMN truck_id TEXT")
            if "delivery_ticket_id" not in columns:
                conn.execute("ALTER TABLE loads ADD COLUMN delivery_ticket_id TEXT")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---------- Row Mappers ----------

    @staticmethod
    def _row_to_org(row: sqlite3.Row) -> OrganizationRecord:
        return OrganizationRecord(**dict(row))

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(**dict(row))

    @staticmethod
    def _row_to_load(row: sqlite3.Row) -> LoadRecord:
        return LoadRecord(**dict(row))

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> CallerSessionRecord:
        return CallerSessionRecord(**dict(row))

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> ActionProposalRecord:
        data = dict(row)
        data["correction_detected"] = bool(data["correction_detected"])
        return ActionProposalRecord(**data)

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> OperationReceiptRecord:
        return OperationReceiptRecord(**dict(row))

    @staticmethod
    def _row_to_case(row: sqlite3.Row) -> ReviewCaseRecord:
        return ReviewCaseRecord(**dict(row))

    @staticmethod
    def _row_to_audit(row: sqlite3.Row) -> AuditEventRecord:
        data = dict(row)
        details = json.loads(data.pop("details_json") or "{}")
        data["details"] = details
        return AuditEventRecord(**data)

    # ---------- Internal Helpers (must be called inside _lock / _write_tx) ----------

    def _next_audit_seq(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM audit_events").fetchone()
        return int(row["next_seq"])

    def _next_receipt_seq(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) + 1 AS next_seq FROM operation_receipts").fetchone()
        return int(row["next_seq"])

    def _insert_audit_tx(
        self,
        conn: sqlite3.Connection,
        *,
        org_id: str,
        order_id: str,
        load_id: str | None,
        session_id: str | None,
        proposal_id: str | None,
        operation_id: str | None,
        actor_id: str,
        actor_role: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> AuditEventRecord:
        seq = self._next_audit_seq(conn)
        evt = AuditEventRecord(
            event_id=new_id("evt"),
            seq=seq,
            org_id=org_id,
            order_id=order_id,
            load_id=load_id,
            session_id=session_id,
            proposal_id=proposal_id,
            operation_id=operation_id,
            actor_id=actor_id,
            actor_role=actor_role,
            event_type=event_type,
            summary=summary,
            details=details or {},
            created_at=created_at or utc_now_iso(),
        )
        conn.execute(
            """
            INSERT INTO audit_events (
                event_id, seq, org_id, order_id, load_id, session_id, proposal_id,
                operation_id, actor_id, actor_role, event_type, summary, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evt.event_id,
                evt.seq,
                evt.org_id,
                evt.order_id,
                evt.load_id,
                evt.session_id,
                evt.proposal_id,
                evt.operation_id,
                evt.actor_id,
                evt.actor_role,
                evt.event_type,
                evt.summary,
                json.dumps(evt.details, sort_keys=True),
                evt.created_at,
            ),
        )
        return evt

    def _insert_receipt_tx(
        self,
        conn: sqlite3.Connection,
        receipt: OperationReceiptRecord,
    ) -> None:
        conn.execute(
            """
            INSERT INTO operation_receipts (
                operation_id, receipt_code, org_id, actor_id, session_id, proposal_id,
                order_id, load_id, action_type, payload_hash, outcome, reason_code,
                sub_reason, message, before_status, after_status, load_version_before,
                load_version_after, case_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.operation_id,
                receipt.receipt_code,
                receipt.org_id,
                receipt.actor_id,
                receipt.session_id,
                receipt.proposal_id,
                receipt.order_id,
                receipt.load_id,
                receipt.action_type,
                receipt.payload_hash,
                receipt.outcome,
                receipt.reason_code,
                receipt.sub_reason,
                receipt.message,
                receipt.before_status,
                receipt.after_status,
                receipt.load_version_before,
                receipt.load_version_after,
                receipt.case_id,
                receipt.created_at,
            ),
        )

    def _insert_case_tx(
        self,
        conn: sqlite3.Connection,
        case: ReviewCaseRecord,
    ) -> None:
        conn.execute(
            """
            INSERT INTO review_cases (
                case_id, org_id, plant_id, order_id, load_id, case_type, status,
                priority, reason_code, summary, operation_id, receipt_code,
                reminder_count, last_reminded_at, overdue_at, resolved_at,
                resolved_by, resolution_note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case.case_id,
                case.org_id,
                case.plant_id,
                case.order_id,
                case.load_id,
                case.case_type,
                case.status,
                case.priority,
                case.reason_code,
                case.summary,
                case.operation_id,
                case.receipt_code,
                case.reminder_count,
                case.last_reminded_at,
                case.overdue_at,
                case.resolved_at,
                case.resolved_by,
                case.resolution_note,
                case.created_at,
                case.updated_at,
            ),
        )

    def _fetch_order_view_tx(
        self, conn: sqlite3.Connection, order_id: str
    ) -> OrderView | None:
        order_row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if not order_row:
            return None
        load_rows = conn.execute(
            "SELECT * FROM loads WHERE order_id = ? ORDER BY load_seq ASC",
            (order_id,),
        ).fetchall()
        order = self._row_to_order(order_row)
        loads = [self._row_to_load(r) for r in load_rows]
        return OrderView(**order.model_dump(), loads=loads)

    # ---------- Seed & Reset ----------

    def seed_fixture(self, mode: FixtureMode = "standard", *, force: bool = True) -> None:
        org, orders, loads, seed_event = build_seed_records(mode=mode)
        with self._write_tx() as conn:
            if not force:
                existing = conn.execute(
                    "SELECT org_id FROM organizations WHERE org_id = ?",
                    (org.org_id,),
                ).fetchone()
                if existing:
                    return

            # The fixture reset must never erase custom records in the demo tenant.
            fixture_org, fixture_orders, fixture_loads, _ = build_seed_records("expanded")
            if existing_org := conn.execute(
                "SELECT * FROM organizations WHERE org_id = ?", (org.org_id,)
            ).fetchone():
                if (existing_org["name"], existing_org["plant_id"], existing_org["plant_name"]) != (
                    fixture_org.name, fixture_org.plant_id, fixture_org.plant_name
                ):
                    raise PourHoldError(409, "NON_FIXTURE_DATA", "Reset refused: the demo tenant has custom data.")
            if not self._contains_only_fixture_loads(conn, fixture_orders, fixture_loads):
                raise PourHoldError(409, "NON_FIXTURE_DATA", "Reset refused: the demo tenant has custom data.")

            conn.execute("DELETE FROM audit_events WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM review_cases WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM operation_receipts WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM action_proposals WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM caller_sessions WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM loads WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM orders WHERE org_id = ?", (org.org_id,))
            conn.execute("DELETE FROM organizations WHERE org_id = ?", (org.org_id,))

            conn.execute(
                """
                INSERT INTO organizations (org_id, name, plant_id, plant_name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (org.org_id, org.name, org.plant_id, org.plant_name, org.created_at),
            )
            for order in orders:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, org_id, plant_id, site_name, site_code, mix_grade,
                        total_volume_m3, customer_name, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order.order_id,
                        order.org_id,
                        order.plant_id,
                        order.site_name,
                        order.site_code,
                        order.mix_grade,
                        order.total_volume_m3,
                        order.customer_name,
                        order.status,
                        order.created_at,
                        order.updated_at,
                    ),
                )
            for load in loads:
                conn.execute(
                    """
                    INSERT INTO loads (
                        load_id, order_id, org_id, plant_id, load_seq, volume_m3,
                        mix_grade, status, batch_started_at, held_at, held_by,
                        hold_reason, scheduled_window, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        load.load_id,
                        load.order_id,
                        load.org_id,
                        load.plant_id,
                        load.load_seq,
                        load.volume_m3,
                        load.mix_grade,
                        load.status,
                        load.batch_started_at,
                        load.held_at,
                        load.held_by,
                        load.hold_reason,
                        load.scheduled_window,
                        load.version,
                        load.updated_at,
                    ),
                )
            self._insert_audit_tx(
                conn,
                org_id=seed_event.org_id,
                order_id=seed_event.order_id,
                load_id=seed_event.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=None,
                actor_id=seed_event.actor_id,
                actor_role=seed_event.actor_role,
                event_type=seed_event.event_type,
                summary=seed_event.summary,
                details=seed_event.details,
                created_at=seed_event.created_at,
            )

    def seed_if_empty(self, mode: FixtureMode = "standard") -> None:
        self.seed_fixture(mode=mode, force=False)

    @staticmethod
    def _contains_only_fixture_loads(
        conn: sqlite3.Connection, orders: list[OrderRecord], loads: list[LoadRecord]
    ) -> bool:
        order_keys = {(o.order_id, o.plant_id, o.site_name, o.site_code, o.customer_name, o.mix_grade, o.total_volume_m3)
                      for o in orders}
        load_keys = {(load.load_id, load.order_id, load.plant_id, load.load_seq, load.mix_grade, load.volume_m3)
                     for load in loads}
        return all(
            tuple(row) in order_keys for row in conn.execute(
                """SELECT order_id, plant_id, site_name, site_code, customer_name, mix_grade, total_volume_m3
                   FROM orders WHERE org_id = 'demo-rmc'"""
            )
        ) and all(
            tuple(row) in load_keys for row in conn.execute(
                """SELECT load_id, order_id, plant_id, load_seq, mix_grade, volume_m3
                   FROM loads WHERE org_id = 'demo-rmc'"""
            )
        )

    def insert_custom_order(
        self,
        org: OrganizationRecord,
        order: OrderRecord,
        loads: list[LoadRecord],
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO organizations (org_id, name, plant_id, plant_name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (org.org_id, org.name, org.plant_id, org.plant_name, org.created_at),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO orders (
                    order_id, org_id, plant_id, site_name, site_code, mix_grade,
                    total_volume_m3, customer_name, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order.order_id,
                    order.org_id,
                    order.plant_id,
                    order.site_name,
                    order.site_code,
                    order.mix_grade,
                    order.total_volume_m3,
                    order.customer_name,
                    order.status,
                    order.created_at,
                    order.updated_at,
                ),
            )
            for load in loads:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO loads (
                        load_id, order_id, org_id, plant_id, load_seq, volume_m3,
                        mix_grade, status, batch_started_at, held_at, held_by,
                        hold_reason, scheduled_window, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        load.load_id,
                        load.order_id,
                        load.org_id,
                        load.plant_id,
                        load.load_seq,
                        load.volume_m3,
                        load.mix_grade,
                        load.status,
                        load.batch_started_at,
                        load.held_at,
                        load.held_by,
                        load.hold_reason,
                        load.scheduled_window,
                        load.version,
                        load.updated_at,
                    ),
                )

    # ---------- Reads ----------

    def get_organization(self, org_id: str) -> OrganizationRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM organizations WHERE org_id = ?", (org_id,)
            ).fetchone()
            return self._row_to_org(row) if row else None

    def list_orders(
        self,
        org_id: str,
        *,
        site_name: str | None = None,
        plant_id: str | None = None,
    ) -> list[OrderView]:
        with self._read_conn() as conn:
            clauses = ["org_id = ?"]
            params: list[Any] = [org_id]
            if site_name is not None:
                clauses.append("LOWER(site_name) = LOWER(?)")
                params.append(site_name)
            if plant_id is not None:
                clauses.append("plant_id = ?")
                params.append(plant_id)
            sql = f"SELECT * FROM orders WHERE {' AND '.join(clauses)} ORDER BY order_id ASC"
            order_rows = conn.execute(sql, params).fetchall()
            result: list[OrderView] = []
            for orow in order_rows:
                order = self._row_to_order(orow)
                lrows = conn.execute(
                    "SELECT * FROM loads WHERE order_id = ? ORDER BY load_seq ASC",
                    (order.order_id,),
                ).fetchall()
                result.append(
                    OrderView(**order.model_dump(), loads=[self._row_to_load(r) for r in lrows])
                )
            return result

    def get_order(self, order_id: str) -> OrderView | None:
        with self._read_conn() as conn:
            return self._fetch_order_view_tx(conn, order_id)

    def get_load(self, load_id: str) -> LoadRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (load_id,)
            ).fetchone()
            return self._row_to_load(row) if row else None

    def get_session(self, session_id: str) -> CallerSessionRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row) if row else None

    def get_proposal(self, proposal_id: str) -> ActionProposalRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM action_proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            return self._row_to_proposal(row) if row else None

    def get_receipt(self, operation_id_or_code: str) -> OperationReceiptRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM operation_receipts
                WHERE operation_id = ? OR receipt_code = ?
                """,
                (operation_id_or_code, operation_id_or_code),
            ).fetchone()
            return self._row_to_receipt(row) if row else None

    def get_case(self, case_id: str) -> ReviewCaseRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM review_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            return self._row_to_case(row) if row else None

    def list_cases(
        self,
        org_id: str,
        *,
        plant_id: str | None = None,
        site_name: str | None = None,
        status: CaseStatus | None = None,
        order_id: str | None = None,
    ) -> list[ReviewCaseRecord]:
        with self._read_conn() as conn:
            clauses = ["rc.org_id = ?"]
            params: list[Any] = [org_id]
            if plant_id is not None:
                clauses.append("rc.plant_id = ?")
                params.append(plant_id)
            if site_name is not None:
                clauses.append("LOWER(o.site_name) = LOWER(?)")
                params.append(site_name)
            if status is not None:
                clauses.append("rc.status = ?")
                params.append(status)
            if order_id is not None:
                clauses.append("rc.order_id = ?")
                params.append(order_id)

            sql = f"""
                SELECT rc.* FROM review_cases rc
                JOIN orders o ON rc.order_id = o.order_id
                WHERE {' AND '.join(clauses)}
                ORDER BY rc.created_at DESC
            """
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_case(r) for r in rows]

    def list_proposals_for_order(self, order_id: str) -> list[ActionProposalRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM action_proposals WHERE order_id = ? ORDER BY created_at ASC",
                (order_id,),
            ).fetchall()
            return [self._row_to_proposal(r) for r in rows]

    def list_receipts_for_order(self, order_id: str) -> list[OperationReceiptRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM operation_receipts WHERE order_id = ? ORDER BY created_at ASC",
                (order_id,),
            ).fetchall()
            return [self._row_to_receipt(r) for r in rows]

    def list_audit_events_for_order(self, order_id: str) -> list[AuditEventRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events WHERE order_id = ? ORDER BY seq ASC",
                (order_id,),
            ).fetchall()
            return [self._row_to_audit(r) for r in rows]

    # ---------- Writes / Atomic Transactions ----------

    def create_caller_session(
        self,
        session: CallerSessionRecord,
    ) -> CallerSessionRecord:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO caller_sessions (
                    session_id, org_id, actor_id, site_scope, voice_mode, status,
                    active_proposal_id, revision, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id,
                    session.org_id,
                    session.actor_id,
                    session.site_scope,
                    session.voice_mode,
                    session.status,
                    session.active_proposal_id,
                    session.revision,
                    session.created_at,
                    session.updated_at,
                    session.expires_at,
                ),
            )
            return session

    def record_audit_event(
        self,
        *,
        org_id: str,
        order_id: str,
        load_id: str | None,
        session_id: str | None,
        proposal_id: str | None,
        operation_id: str | None,
        actor_id: str,
        actor_role: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> AuditEventRecord:
        with self._write_tx() as conn:
            return self._insert_audit_tx(
                conn,
                org_id=org_id,
                order_id=order_id,
                load_id=load_id,
                session_id=session_id,
                proposal_id=proposal_id,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role=actor_role,
                event_type=event_type,
                summary=summary,
                details=details,
            )

    def invalidate_session_proposals(
        self,
        session_id: str,
        *,
        reason: str,
        actor_id: str,
        actor_role: str,
        summary: str,
        mark_session_disconnected: bool = False,
    ) -> CallerSessionRecord | None:
        now = utc_now_iso()
        with self._write_tx() as conn:
            srow = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not srow:
                return None
            session = self._row_to_session(srow)
            pending_rows = conn.execute(
                """
                SELECT * FROM action_proposals
                WHERE session_id = ? AND status = 'PENDING_CONFIRM'
                """,
                (session_id,),
            ).fetchall()

            target_status = "SUPERSEDED" if reason == "SUPERSEDED" else "CANCELLED"
            for prow in pending_rows:
                prop = self._row_to_proposal(prow)
                conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = ?, invalidation_reason = ?, resolved_at = ?
                    WHERE proposal_id = ?
                    """,
                    (target_status, reason, now, prop.proposal_id),
                )
                self._insert_audit_tx(
                    conn,
                    org_id=prop.org_id,
                    order_id=prop.order_id,
                    load_id=prop.load_id,
                    session_id=session_id,
                    proposal_id=prop.proposal_id,
                    operation_id=prop.operation_id,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    event_type="PROPOSAL_INVALIDATED",
                    summary=summary,
                    details={"reason": reason, "previous_revision": prop.revision},
                    created_at=now,
                )

            new_revision = session.revision + 1
            new_status = "DISCONNECTED" if mark_session_disconnected else session.status
            conn.execute(
                """
                UPDATE caller_sessions
                SET active_proposal_id = NULL, revision = ?, status = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (new_revision, new_status, now, session_id),
            )
            updated = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(updated) if updated else None

    def prepare_hold_atomic(
        self,
        *,
        session_id: str,
        actor_id: str,
        org_id: str,
        order_id: str,
        load_id: str,
        load_seq: int,
        canonical_readback: str,
        intent_summary: str,
        caller_utterance: str,
        correction_detected: bool,
        superseded_phrase: str | None,
        proposal_ttl_seconds: int,
    ) -> tuple[ActionProposalRecord, OrderView, LoadRecord]:
        now = utc_now_iso()
        expires_at = utc_after_seconds_iso(proposal_ttl_seconds)

        with self._write_tx() as conn:
            srow = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not srow:
                raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{session_id}' not found.")
            session = self._row_to_session(srow)
            if session.actor_id != actor_id or session.org_id != org_id:
                raise PourHoldError(
                    403,
                    "FORBIDDEN_SESSION",
                    f"Session '{session_id}' does not belong to actor '{actor_id}'.",
                )
            if session.status != "ACTIVE":
                raise PourHoldError(
                    409,
                    "SESSION_INACTIVE",
                    f"Session '{session_id}' is '{session.status}' and cannot prepare new offers.",
                )
            if now > session.expires_at:
                raise PourHoldError(
                    409,
                    "SESSION_EXPIRED",
                    f"Session '{session_id}' has expired.",
                )

            lrow = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (load_id,)
            ).fetchone()
            if not lrow:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = self._row_to_load(lrow)

            if load.status == "IN_TRANSIT":
                raise PourHoldError(
                    409,
                    "LOAD_IN_TRANSIT",
                    f"Load '{load.load_id}' is already IN_TRANSIT and cannot be held.",
                    spoken_message=f"{load.load_id} pehle hi dispatch ho chuka hai (IN_TRANSIT); ise hold nahi kar sakte.",
                )
            if load.status == "BATCHING" or load.batch_started_at is not None:
                raise PourHoldError(
                    409,
                    "BATCHING_STARTED",
                    f"Load '{load.load_id}' has already started batching.",
                    spoken_message=f"{load.load_id} ki batching shuru ho chuki hai; ab hold nahi lag sakta.",
                )
            if load.status == "HELD":
                raise PourHoldError(
                    409,
                    "LOAD_ALREADY_HELD",
                    f"Load '{load.load_id}' is already HELD.",
                    spoken_message=f"{load.load_id} pehle se HELD status mein hai.",
                )
            if load.status != "QUEUED":
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Load '{load.load_id}' is in status '{load.status}' and cannot be held.",
                )

            # Supersede any prior pending proposals in this session
            pending_rows = conn.execute(
                """
                SELECT * FROM action_proposals
                WHERE session_id = ? AND status = 'PENDING_CONFIRM'
                """,
                (session_id,),
            ).fetchall()
            for prow in pending_rows:
                prior = self._row_to_proposal(prow)
                conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = 'SUPERSEDED', invalidation_reason = 'SUPERSEDED', resolved_at = ?
                    WHERE proposal_id = ?
                    """,
                    (now, prior.proposal_id),
                )
                self._insert_audit_tx(
                    conn,
                    org_id=org_id,
                    order_id=prior.order_id,
                    load_id=prior.load_id,
                    session_id=session_id,
                    proposal_id=prior.proposal_id,
                    operation_id=prior.operation_id,
                    actor_id=actor_id,
                    actor_role="caller",
                    event_type="PROPOSAL_SUPERSEDED",
                    summary=f"Superseded prior proposal {prior.proposal_id} (rev {prior.revision}).",
                    details={"superseded_proposal_id": prior.proposal_id, "prior_revision": prior.revision},
                    created_at=now,
                )

            new_revision = session.revision + 1
            proposal_id = new_id("prop")
            operation_id = new_id("op")

            from backend.app.repository import compute_payload_hash

            payload_hash = compute_payload_hash(
                {
                    "org_id": org_id,
                    "actor_id": actor_id,
                    "session_id": session_id,
                    "proposal_id": proposal_id,
                    "revision": new_revision,
                    "order_id": order_id,
                    "load_id": load_id,
                    "action_type": "HOLD_LOAD",
                }
            )

            proposal = ActionProposalRecord(
                proposal_id=proposal_id,
                session_id=session_id,
                org_id=org_id,
                actor_id=actor_id,
                order_id=order_id,
                load_id=load_id,
                load_seq=load_seq,
                action_type="HOLD_LOAD",
                revision=new_revision,
                expected_version=load.version,
                operation_id=operation_id,
                canonical_readback=canonical_readback,
                intent_summary=intent_summary,
                caller_utterance=caller_utterance,
                correction_detected=correction_detected,
                superseded_phrase=superseded_phrase,
                status="PENDING_CONFIRM",
                invalidation_reason=None,
                payload_hash=payload_hash,
                created_at=now,
                expires_at=expires_at,
                resolved_at=None,
            )

            conn.execute(
                """
                INSERT INTO action_proposals (
                    proposal_id, session_id, org_id, actor_id, order_id, load_id, load_seq,
                    action_type, revision, expected_version, operation_id, canonical_readback,
                    intent_summary, caller_utterance, correction_detected, superseded_phrase,
                    status, invalidation_reason, payload_hash, created_at, expires_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal.proposal_id,
                    proposal.session_id,
                    proposal.org_id,
                    proposal.actor_id,
                    proposal.order_id,
                    proposal.load_id,
                    proposal.load_seq,
                    proposal.action_type,
                    proposal.revision,
                    proposal.expected_version,
                    proposal.operation_id,
                    proposal.canonical_readback,
                    proposal.intent_summary,
                    proposal.caller_utterance,
                    1 if proposal.correction_detected else 0,
                    proposal.superseded_phrase,
                    proposal.status,
                    proposal.invalidation_reason,
                    proposal.payload_hash,
                    proposal.created_at,
                    proposal.expires_at,
                    proposal.resolved_at,
                ),
            )

            conn.execute(
                """
                UPDATE caller_sessions
                SET active_proposal_id = ?, revision = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (proposal.proposal_id, new_revision, now, session_id),
            )

            if correction_detected:
                self._insert_audit_tx(
                    conn,
                    org_id=org_id,
                    order_id=order_id,
                    load_id=load_id,
                    session_id=session_id,
                    proposal_id=proposal.proposal_id,
                    operation_id=proposal.operation_id,
                    actor_id=actor_id,
                    actor_role="caller",
                    event_type="INTENT_CORRECTED",
                    summary=f"Caller corrected '{superseded_phrase}' -> '{intent_summary}'.",
                    details={
                        "utterance": caller_utterance,
                        "superseded_phrase": superseded_phrase,
                        "intent_summary": intent_summary,
                    },
                    created_at=now,
                )

            self._insert_audit_tx(
                conn,
                org_id=org_id,
                order_id=order_id,
                load_id=load_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                operation_id=proposal.operation_id,
                actor_id=actor_id,
                actor_role="caller",
                event_type="PROPOSAL_PREPARED",
                summary=f"Prepared read-back for {load_id} (rev {new_revision}, v{load.version}).",
                details={
                    "canonical_readback": canonical_readback,
                    "expected_version": load.version,
                    "revision": new_revision,
                    "expires_at": expires_at,
                },
                created_at=now,
            )

            order_view = self._fetch_order_view_tx(conn, order_id)
            assert order_view is not None
            return proposal, order_view, load

    def _record_rejection_tx(
        self,
        conn: sqlite3.Connection,
        *,
        proposal: ActionProposalRecord,
        session: CallerSessionRecord,
        load: LoadRecord,
        order: OrderView,
        operation_id: str,
        actor_id: str,
        payload_hash: str,
        reason_code: str,
        sub_reason: str | None,
        case_type: str,
        message: str,
        new_proposal_status: str | None,
        now: str,
    ) -> ConfirmHoldResponse:
        if new_proposal_status and proposal.status == "PENDING_CONFIRM":
            conn.execute(
                """
                UPDATE action_proposals
                SET status = ?, invalidation_reason = COALESCE(invalidation_reason, ?), resolved_at = ?
                WHERE proposal_id = ?
                """,
                (new_proposal_status, sub_reason or reason_code, now, proposal.proposal_id),
            )

        if session.active_proposal_id == proposal.proposal_id:
            conn.execute(
                """
                UPDATE caller_sessions
                SET active_proposal_id = NULL, revision = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (session.revision + 1, now, session.session_id),
            )

        receipt_seq = self._next_receipt_seq(conn)
        receipt_code = format_receipt_code(order.order_id, load.load_seq, receipt_seq, "REJECTED")
        case_id = new_id("case")

        review_case = ReviewCaseRecord(
            case_id=case_id,
            org_id=order.org_id,
            plant_id=order.plant_id,
            order_id=order.order_id,
            load_id=load.load_id,
            case_type=case_type,  # type: ignore[arg-type]
            status="OPEN",
            priority="URGENT",
            reason_code=reason_code,
            summary=message,
            operation_id=operation_id,
            receipt_code=receipt_code,
            reminder_count=0,
            created_at=now,
            updated_at=now,
        )
        self._insert_case_tx(conn, review_case)

        receipt = OperationReceiptRecord(
            operation_id=operation_id,
            receipt_code=receipt_code,
            org_id=order.org_id,
            actor_id=actor_id,
            session_id=session.session_id,
            proposal_id=proposal.proposal_id,
            order_id=order.order_id,
            load_id=load.load_id,
            action_type="HOLD_LOAD",
            payload_hash=payload_hash,
            outcome="REJECTED",
            reason_code=reason_code,
            sub_reason=sub_reason,
            message=message,
            before_status=load.status,
            after_status=load.status,
            load_version_before=load.version,
            load_version_after=load.version,
            case_id=case_id,
            created_at=now,
        )
        self._insert_receipt_tx(conn, receipt)

        self._insert_audit_tx(
            conn,
            org_id=order.org_id,
            order_id=order.order_id,
            load_id=load.load_id,
            session_id=session.session_id,
            proposal_id=proposal.proposal_id,
            operation_id=operation_id,
            actor_id=actor_id,
            actor_role="caller",
            event_type="HOLD_REJECTED",
            summary=f"Hold rejected ({reason_code}): {message}",
            details={
                "reason_code": reason_code,
                "sub_reason": sub_reason,
                "receipt_code": receipt_code,
                "load_status": load.status,
                "load_version": load.version,
                "batch_started_at": load.batch_started_at,
            },
            created_at=now,
        )
        self._insert_audit_tx(
            conn,
            org_id=order.org_id,
            order_id=order.order_id,
            load_id=load.load_id,
            session_id=session.session_id,
            proposal_id=proposal.proposal_id,
            operation_id=operation_id,
            actor_id="system",
            actor_role="system",
            event_type="CASE_CREATED",
            summary=f"Created escalation case {case_id} ({case_type}) for {load.load_id}.",
            details={"case_id": case_id, "reason_code": reason_code, "receipt_code": receipt_code},
            created_at=now,
        )

        return ConfirmHoldResponse(
            ok=False,
            outcome="REJECTED",
            reason_code=reason_code,
            idempotent_replay=False,
            receipt=receipt,
            load=load,
            order=order,
            case=review_case,
            spoken_message=message,
        )

    def confirm_hold_atomic(
        self,
        *,
        session_id: str,
        proposal_id: str,
        revision: int,
        operation_id: str,
        actor_id: str,
        org_id: str,
        payload_hash: str,
        requested_order_id: str | None,
        requested_load_id: str | None,
        confirmation_note: str,
    ) -> ConfirmHoldResponse:
        now = utc_now_iso()
        with self._write_tx() as conn:
            # 1. Idempotency receipt check first (inside write lock)
            existing_rrow = conn.execute(
                "SELECT * FROM operation_receipts WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if existing_rrow:
                receipt = self._row_to_receipt(existing_rrow)
                if receipt.actor_id != actor_id or receipt.org_id != org_id:
                    raise PourHoldError(
                        403,
                        "FORBIDDEN",
                        f"Operation '{operation_id}' belongs to another actor.",
                    )
                if receipt.payload_hash != payload_hash:
                    raise PourHoldError(
                        409,
                        "IDEMPOTENCY_MISMATCH",
                        f"Operation ID '{operation_id}' was already used with a different payload.",
                    )
                order = self._fetch_order_view_tx(conn, receipt.order_id)
                lrow = conn.execute(
                    "SELECT * FROM loads WHERE load_id = ?", (receipt.load_id,)
                ).fetchone()
                crow = (
                    conn.execute(
                        "SELECT * FROM review_cases WHERE case_id = ?", (receipt.case_id,)
                    ).fetchone()
                    if receipt.case_id
                    else None
                )
                assert order is not None and lrow is not None
                return ConfirmHoldResponse(
                    ok=(receipt.outcome == "COMMITTED"),
                    outcome=receipt.outcome,
                    reason_code=receipt.reason_code,
                    idempotent_replay=True,
                    receipt=receipt,
                    load=self._row_to_load(lrow),
                    order=order,
                    case=self._row_to_case(crow) if crow else None,
                    spoken_message=receipt.message,
                )

            # 2. Load proposal, session, load, order
            prow = conn.execute(
                "SELECT * FROM action_proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            if not prow:
                raise PourHoldError(404, "PROPOSAL_NOT_FOUND", f"Proposal '{proposal_id}' not found.")
            proposal = self._row_to_proposal(prow)

            srow = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if not srow:
                raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{session_id}' not found.")
            session = self._row_to_session(srow)

            if (
                proposal.actor_id != actor_id
                or proposal.org_id != org_id
                or proposal.session_id != session_id
                or session.actor_id != actor_id
            ):
                raise PourHoldError(
                    403,
                    "FORBIDDEN_SESSION",
                    "Caller is not authorized to confirm this session proposal.",
                )

            if requested_order_id and requested_order_id != proposal.order_id:
                raise PourHoldError(
                    422,
                    "PROPOSAL_TARGET_MISMATCH",
                    f"Requested order '{requested_order_id}' does not match proposal order '{proposal.order_id}'.",
                )
            if requested_load_id and requested_load_id != proposal.load_id:
                raise PourHoldError(
                    422,
                    "PROPOSAL_TARGET_MISMATCH",
                    f"Requested load '{requested_load_id}' does not match proposal load '{proposal.load_id}'.",
                )

            lrow = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (proposal.load_id,)
            ).fetchone()
            order = self._fetch_order_view_tx(conn, proposal.order_id)
            assert lrow is not None and order is not None
            load = self._row_to_load(lrow)

            # 3. Check stale / superseded / invalidated / revision mismatch / expired
            if (
                proposal.status != "PENDING_CONFIRM"
                or proposal.revision != revision
                or session.active_proposal_id != proposal.proposal_id
                or session.revision != revision
                or session.status != "ACTIVE"
            ):
                sub_reason = proposal.invalidation_reason or (
                    "REVISION_MISMATCH" if proposal.revision != revision else proposal.status
                )
                return self._record_rejection_tx(
                    conn,
                    proposal=proposal,
                    session=session,
                    load=load,
                    order=order,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    payload_hash=payload_hash,
                    reason_code="STALE_PROPOSAL",
                    sub_reason=sub_reason,
                    case_type="CONFLICT_ESCALATION",
                    message=(
                        "Yeh hold offer ab stale ho chuka hai (superseded ya disconnected). "
                        "Naya read-back check karein."
                    ),
                    new_proposal_status=None,
                    now=now,
                )

            if now >= min(proposal.expires_at, session.expires_at):
                return self._record_rejection_tx(
                    conn,
                    proposal=proposal,
                    session=session,
                    load=load,
                    order=order,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    payload_hash=payload_hash,
                    reason_code="STALE_PROPOSAL",
                    sub_reason="EXPIRED",
                    case_type="CONFLICT_ESCALATION",
                    message="Yeh hold offer expire ho chuka hai. Naya hold request bolein.",
                    new_proposal_status="EXPIRED",
                    now=now,
                )

            # 4. Check concurrent batching or invalid load state or version drift
            if load.status == "BATCHING" or load.batch_started_at is not None:
                return self._record_rejection_tx(
                    conn,
                    proposal=proposal,
                    session=session,
                    load=load,
                    order=order,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    payload_hash=payload_hash,
                    reason_code="BATCHING_STARTED",
                    sub_reason=load.status,
                    case_type="BATCHING_EXCEPTION",
                    message=(
                        f"Hold nahi lag saka kyunki Load {load.load_seq} ki batching shuru ho chuki hai. "
                        "Dispatch ko escalate kar diya hai."
                    ),
                    new_proposal_status="REJECTED",
                    now=now,
                )

            if load.status != "QUEUED":
                return self._record_rejection_tx(
                    conn,
                    proposal=proposal,
                    session=session,
                    load=load,
                    order=order,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    payload_hash=payload_hash,
                    reason_code="INVALID_LOAD_STATUS",
                    sub_reason=load.status,
                    case_type="CONFLICT_ESCALATION",
                    message=(
                        f"Load {load.load_seq} ab '{load.status}' status mein hai; hold commit nahi ho sakta."
                    ),
                    new_proposal_status="REJECTED",
                    now=now,
                )

            if load.version != proposal.expected_version:
                return self._record_rejection_tx(
                    conn,
                    proposal=proposal,
                    session=session,
                    load=load,
                    order=order,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    payload_hash=payload_hash,
                    reason_code="VERSION_CONFLICT",
                    sub_reason=f"expected_{proposal.expected_version}_got_{load.version}",
                    case_type="CONFLICT_ESCALATION",
                    message=(
                        "Load state tabdeel ho chuki hai (version conflict). Dispatch queue check karein."
                    ),
                    new_proposal_status="REJECTED",
                    now=now,
                )

            # 5. All preconditions verified -> COMMIT QUEUED -> HELD atomically
            new_version = load.version + 1
            update = conn.execute(
                """
                UPDATE loads
                SET status = 'HELD', held_at = ?, held_by = ?, hold_reason = ?,
                    version = ?, updated_at = ?
                WHERE load_id = ? AND version = ? AND status = 'QUEUED' AND batch_started_at IS NULL
                """,
                (
                    now,
                    actor_id,
                    proposal.intent_summary,
                    new_version,
                    now,
                    load.load_id,
                    proposal.expected_version,
                ),
            )
            if update.rowcount != 1:
                raise PourHoldError(503, "HOLD_WRITE_FAILED", "The database could not record the hold. Refresh and request a new offer.")
            conn.execute(
                """
                UPDATE action_proposals
                SET status = 'CONFIRMED', resolved_at = ?
                WHERE proposal_id = ?
                """,
                (now, proposal.proposal_id),
            )
            conn.execute(
                """
                UPDATE caller_sessions
                SET active_proposal_id = NULL, revision = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (session.revision + 1, now, session_id),
            )

            receipt_seq = self._next_receipt_seq(conn)
            receipt_code = format_receipt_code(order.order_id, load.load_seq, receipt_seq, "COMMITTED")
            case_id = new_id("case")
            spoken_msg = (
                f"Load {load.load_seq} ({load.load_id}) hold ho gaya. "
                f"Receipt {receipt_code} darj hai."
            )

            review_case = ReviewCaseRecord(
                case_id=case_id,
                org_id=order.org_id,
                plant_id=order.plant_id,
                order_id=order.order_id,
                load_id=load.load_id,
                case_type="HOLD_REVIEW",
                status="OPEN",
                priority="HIGH",
                reason_code="HELD",
                summary=f"Voice hold committed on {load.load_id} by {actor_id}; awaiting dispatcher review.",
                operation_id=operation_id,
                receipt_code=receipt_code,
                reminder_count=0,
                created_at=now,
                updated_at=now,
            )
            self._insert_case_tx(conn, review_case)

            receipt = OperationReceiptRecord(
                operation_id=operation_id,
                receipt_code=receipt_code,
                org_id=order.org_id,
                actor_id=actor_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                order_id=order.order_id,
                load_id=load.load_id,
                action_type="HOLD_LOAD",
                payload_hash=payload_hash,
                outcome="COMMITTED",
                reason_code="HELD",
                sub_reason=None,
                message=spoken_msg,
                before_status="QUEUED",
                after_status="HELD",
                load_version_before=load.version,
                load_version_after=new_version,
                case_id=case_id,
                created_at=now,
            )
            self._insert_receipt_tx(conn, receipt)

            self._insert_audit_tx(
                conn,
                org_id=order.org_id,
                order_id=order.order_id,
                load_id=load.load_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="caller",
                event_type="HOLD_CONFIRMED",
                summary=f"Caller confirmed proposal {proposal.proposal_id}: {confirmation_note}",
                details={"confirmation_note": confirmation_note, "revision": revision},
                created_at=now,
            )
            self._insert_audit_tx(
                conn,
                org_id=order.org_id,
                order_id=order.order_id,
                load_id=load.load_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="caller",
                event_type="HOLD_COMMITTED",
                summary=f"{load.load_id} transitioned QUEUED -> HELD (v{load.version} -> v{new_version}).",
                details={
                    "before_status": "QUEUED",
                    "after_status": "HELD",
                    "version_before": load.version,
                    "version_after": new_version,
                    "receipt_code": receipt_code,
                },
                created_at=now,
            )
            self._insert_audit_tx(
                conn,
                org_id=order.org_id,
                order_id=order.order_id,
                load_id=load.load_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                operation_id=operation_id,
                actor_id="system",
                actor_role="system",
                event_type="CASE_CREATED",
                summary=f"Created HOLD_REVIEW case {case_id} for {load.load_id}.",
                details={"case_id": case_id, "receipt_code": receipt_code},
                created_at=now,
            )

            updated_load_row = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (load.load_id,)
            ).fetchone()
            updated_order = self._fetch_order_view_tx(conn, order.order_id)
            assert updated_load_row is not None and updated_order is not None

            return ConfirmHoldResponse(
                ok=True,
                outcome="COMMITTED",
                reason_code="HELD",
                idempotent_replay=False,
                receipt=receipt,
                load=self._row_to_load(updated_load_row),
                order=updated_order,
                case=review_case,
                spoken_message=spoken_msg,
            )

    def cancel_proposal_atomic(
        self,
        *,
        session_id: str,
        proposal_id: str,
        actor_id: str,
        reason_code: str,
        summary: str,
    ) -> None:
        now = utc_now_iso()
        with self._write_tx() as conn:
            prow = conn.execute(
                "SELECT * FROM action_proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            if not prow:
                return
            prop = self._row_to_proposal(prow)
            if prop.actor_id != actor_id or prop.session_id != session_id:
                raise PourHoldError(403, "FORBIDDEN_SESSION", "Cannot cancel another actor's proposal.")
            if prop.status == "PENDING_CONFIRM":
                conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = 'CANCELLED', invalidation_reason = ?, resolved_at = ?
                    WHERE proposal_id = ?
                    """,
                    (reason_code, now, proposal_id),
                )
            srow = conn.execute(
                "SELECT * FROM caller_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if srow:
                sess = self._row_to_session(srow)
                if sess.active_proposal_id == proposal_id:
                    conn.execute(
                        """
                        UPDATE caller_sessions
                        SET active_proposal_id = NULL, revision = ?, updated_at = ?
                        WHERE session_id = ?
                        """,
                        (sess.revision + 1, now, session_id),
                    )
            self._insert_audit_tx(
                conn,
                org_id=prop.org_id,
                order_id=prop.order_id,
                load_id=prop.load_id,
                session_id=session_id,
                proposal_id=proposal_id,
                operation_id=prop.operation_id,
                actor_id=actor_id,
                actor_role="caller",
                event_type="CONFIRMATION_DECLINED",
                summary=summary,
                details={"reason_code": reason_code},
                created_at=now,
            )

    def dispatcher_release_atomic(
        self,
        *,
        load_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        expected_version: int,
        reason: str | None,
        operation_id: str,
        payload_hash: str,
    ) -> DispatcherActionResponse:
        now = utc_now_iso()
        with self._write_tx() as conn:
            existing_rrow = conn.execute(
                "SELECT * FROM operation_receipts WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            if existing_rrow:
                receipt = self._row_to_receipt(existing_rrow)
                if receipt.actor_id != actor_id or receipt.payload_hash != payload_hash:
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "Operation ID conflict.")
                lrow = conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
                crow = (
                    conn.execute("SELECT * FROM review_cases WHERE case_id = ?", (receipt.case_id,)).fetchone()
                    if receipt.case_id
                    else None
                )
                assert lrow is not None
                return DispatcherActionResponse(
                    ok=True,
                    receipt=receipt,
                    load=self._row_to_load(lrow),
                    case=self._row_to_case(crow) if crow else None,
                )

            lrow = conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
            if not lrow:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = self._row_to_load(lrow)

            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")

            if load.version != expected_version:
                raise PourHoldError(
                    409,
                    "VERSION_CONFLICT",
                    f"Version conflict on {load_id}: expected v{expected_version}, found v{load.version}.",
                )
            if load.status != "HELD":
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Load '{load_id}' must be HELD to release, currently '{load.status}'.",
                )

            new_version = load.version + 1
            conn.execute(
                """
                UPDATE loads
                SET status = 'QUEUED', held_at = NULL, held_by = NULL, hold_reason = NULL,
                    version = ?, updated_at = ?
                WHERE load_id = ? AND version = ?
                """,
                (new_version, now, load_id, expected_version),
            )

            # Resolve open/overdue review cases for this load
            open_cases = conn.execute(
                """
                SELECT * FROM review_cases
                WHERE load_id = ? AND status IN ('OPEN', 'OVERDUE')
                ORDER BY created_at DESC
                """,
                (load_id,),
            ).fetchall()
            resolved_case: ReviewCaseRecord | None = None
            note = reason or "Released back to batch queue by dispatcher."
            for idx, crow in enumerate(open_cases):
                c = self._row_to_case(crow)
                conn.execute(
                    """
                    UPDATE review_cases
                    SET status = 'RESOLVED', resolved_at = ?, resolved_by = ?, resolution_note = ?, updated_at = ?
                    WHERE case_id = ?
                    """,
                    (now, actor_id, note, now, c.case_id),
                )
                if idx == 0:
                    resolved_case = self._row_to_case(
                        conn.execute(
                            "SELECT * FROM review_cases WHERE case_id = ?", (c.case_id,)
                        ).fetchone()
                    )

            receipt_seq = self._next_receipt_seq(conn)
            receipt_code = format_receipt_code(load.order_id, load.load_seq, receipt_seq, "COMMITTED")
            receipt = OperationReceiptRecord(
                operation_id=operation_id,
                receipt_code=receipt_code,
                org_id=load.org_id,
                actor_id=actor_id,
                order_id=load.order_id,
                load_id=load.load_id,
                action_type="RELEASE_LOAD",
                payload_hash=payload_hash,
                outcome="COMMITTED",
                reason_code="RELEASED",
                message=f"Load {load.load_id} released HELD -> QUEUED by {actor_id}.",
                before_status="HELD",
                after_status="QUEUED",
                load_version_before=load.version,
                load_version_after=new_version,
                case_id=resolved_case.case_id if resolved_case else None,
                created_at=now,
            )
            self._insert_receipt_tx(conn, receipt)

            self._insert_audit_tx(
                conn,
                org_id=load.org_id,
                order_id=load.order_id,
                load_id=load.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="dispatcher",
                event_type="LOAD_RELEASED",
                summary=f"{load.load_id} released HELD -> QUEUED (v{load.version} -> v{new_version}).",
                details={
                    "reason": note,
                    "before_status": "HELD",
                    "after_status": "QUEUED",
                    "version_before": load.version,
                    "version_after": new_version,
                    "receipt_code": receipt_code,
                },
                created_at=now,
            )
            if resolved_case:
                self._insert_audit_tx(
                    conn,
                    org_id=load.org_id,
                    order_id=load.order_id,
                    load_id=load.load_id,
                    session_id=None,
                    proposal_id=None,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    actor_role="dispatcher",
                    event_type="CASE_RESOLVED",
                    summary=f"Resolved review case {resolved_case.case_id} on release.",
                    details={"case_id": resolved_case.case_id, "resolution_note": note},
                    created_at=now,
                )

            updated_load = self._row_to_load(
                conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
            )
            return DispatcherActionResponse(
                ok=True,
                receipt=receipt,
                load=updated_load,
                case=resolved_case,
            )

    def dispatcher_reschedule_atomic(
        self,
        *,
        load_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        expected_version: int,
        new_scheduled_window: str,
        reason: str | None,
        keep_held: bool,
        operation_id: str,
        payload_hash: str,
    ) -> DispatcherActionResponse:
        now = utc_now_iso()
        with self._write_tx() as conn:
            existing_rrow = conn.execute(
                "SELECT * FROM operation_receipts WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            if existing_rrow:
                receipt = self._row_to_receipt(existing_rrow)
                if receipt.actor_id != actor_id or receipt.payload_hash != payload_hash:
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "Operation ID conflict.")
                lrow = conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
                crow = (
                    conn.execute("SELECT * FROM review_cases WHERE case_id = ?", (receipt.case_id,)).fetchone()
                    if receipt.case_id
                    else None
                )
                assert lrow is not None
                return DispatcherActionResponse(
                    ok=True,
                    receipt=receipt,
                    load=self._row_to_load(lrow),
                    case=self._row_to_case(crow) if crow else None,
                )

            lrow = conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
            if not lrow:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = self._row_to_load(lrow)

            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")

            if load.version != expected_version:
                raise PourHoldError(
                    409,
                    "VERSION_CONFLICT",
                    f"Version conflict on {load_id}: expected v{expected_version}, found v{load.version}.",
                )
            if load.status not in ("HELD", "QUEUED"):
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Load '{load_id}' in status '{load.status}' cannot be rescheduled.",
                )

            next_status = load.status if keep_held else "QUEUED"
            new_version = load.version + 1
            conn.execute(
                """
                UPDATE loads
                SET status = ?,
                    scheduled_window = ?,
                    held_at = CASE WHEN ? = 'QUEUED' THEN NULL ELSE held_at END,
                    held_by = CASE WHEN ? = 'QUEUED' THEN NULL ELSE held_by END,
                    hold_reason = CASE WHEN ? = 'QUEUED' THEN NULL ELSE hold_reason END,
                    version = ?,
                    updated_at = ?
                WHERE load_id = ? AND version = ?
                """,
                (
                    next_status,
                    new_scheduled_window,
                    next_status,
                    next_status,
                    next_status,
                    new_version,
                    now,
                    load_id,
                    expected_version,
                ),
            )

            open_cases = conn.execute(
                """
                SELECT * FROM review_cases
                WHERE load_id = ? AND status IN ('OPEN', 'OVERDUE')
                ORDER BY created_at DESC
                """,
                (load_id,),
            ).fetchall()
            resolved_case: ReviewCaseRecord | None = None
            note = reason or f"Rescheduled to {new_scheduled_window}."
            if next_status == "QUEUED":
                for idx, crow in enumerate(open_cases):
                    c = self._row_to_case(crow)
                    conn.execute(
                        """
                        UPDATE review_cases
                        SET status = 'RESOLVED', resolved_at = ?, resolved_by = ?, resolution_note = ?, updated_at = ?
                        WHERE case_id = ?
                        """,
                        (now, actor_id, note, now, c.case_id),
                    )
                    if idx == 0:
                        resolved_case = self._row_to_case(
                            conn.execute(
                                "SELECT * FROM review_cases WHERE case_id = ?", (c.case_id,)
                            ).fetchone()
                        )
            elif open_cases:
                resolved_case = self._row_to_case(open_cases[0])

            receipt_seq = self._next_receipt_seq(conn)
            receipt_code = format_receipt_code(load.order_id, load.load_seq, receipt_seq, "COMMITTED")
            receipt = OperationReceiptRecord(
                operation_id=operation_id,
                receipt_code=receipt_code,
                org_id=load.org_id,
                actor_id=actor_id,
                order_id=load.order_id,
                load_id=load.load_id,
                action_type="RESCHEDULE_LOAD",
                payload_hash=payload_hash,
                outcome="COMMITTED",
                reason_code="RESCHEDULED",
                message=f"Load {load.load_id} rescheduled to {new_scheduled_window} ({load.status} -> {next_status}).",
                before_status=load.status,
                after_status=next_status,
                load_version_before=load.version,
                load_version_after=new_version,
                case_id=resolved_case.case_id if resolved_case else None,
                created_at=now,
            )
            self._insert_receipt_tx(conn, receipt)

            self._insert_audit_tx(
                conn,
                org_id=load.org_id,
                order_id=load.order_id,
                load_id=load.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="dispatcher",
                event_type="LOAD_RESCHEDULED",
                summary=f"{load.load_id} rescheduled to {new_scheduled_window} (v{load.version} -> v{new_version}).",
                details={
                    "old_window": load.scheduled_window,
                    "new_window": new_scheduled_window,
                    "before_status": load.status,
                    "after_status": next_status,
                    "reason": note,
                    "receipt_code": receipt_code,
                },
                created_at=now,
            )
            updated_load = self._row_to_load(
                conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
            )
            return DispatcherActionResponse(
                ok=True,
                receipt=receipt,
                load=updated_load,
                case=resolved_case,
            )

    def dispatcher_remind_case_atomic(
        self,
        *,
        case_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        note: str | None,
    ) -> RemindCaseResponse:
        now = utc_now_iso()
        with self._write_tx() as conn:
            crow = conn.execute(
                "SELECT * FROM review_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if not crow:
                raise PourHoldError(404, "CASE_NOT_FOUND", f"Case '{case_id}' not found.")
            case = self._row_to_case(crow)

            if case.org_id != org_id or (plant_scope and case.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for case '{case_id}'.")
            if case.status == "RESOLVED":
                raise PourHoldError(409, "CASE_ALREADY_RESOLVED", f"Case '{case_id}' is already resolved.")

            lrow = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (case.load_id,)
            ).fetchone()
            assert lrow is not None
            load = self._row_to_load(lrow)

            # IMPORTANT INVARIANT: Reminder marks case OVERDUE without releasing or changing load state/version.
            new_count = case.reminder_count + 1
            overdue_at = case.overdue_at or now
            conn.execute(
                """
                UPDATE review_cases
                SET status = 'OVERDUE', reminder_count = ?, last_reminded_at = ?, overdue_at = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (new_count, now, overdue_at, now, case_id),
            )
            updated_case = self._row_to_case(
                conn.execute("SELECT * FROM review_cases WHERE case_id = ?", (case_id,)).fetchone()
            )

            operation_id = new_id("op")
            receipt_seq = self._next_receipt_seq(conn)
            receipt_code = format_receipt_code(load.order_id, load.load_seq, receipt_seq, "COMMITTED")
            from backend.app.repository import compute_payload_hash

            receipt = OperationReceiptRecord(
                operation_id=operation_id,
                receipt_code=receipt_code,
                org_id=case.org_id,
                actor_id=actor_id,
                order_id=case.order_id,
                load_id=case.load_id,
                action_type="REMIND_CASE",
                payload_hash=compute_payload_hash({"case_id": case_id, "count": new_count}),
                outcome="COMMITTED",
                reason_code="CASE_OVERDUE_REMINDED",
                message=f"Case {case_id} marked OVERDUE (reminder #{new_count}); load {load.load_id} remains {load.status}.",
                before_status=load.status,
                after_status=load.status,
                load_version_before=load.version,
                load_version_after=load.version,
                case_id=case_id,
                created_at=now,
            )
            self._insert_receipt_tx(conn, receipt)

            self._insert_audit_tx(
                conn,
                org_id=case.org_id,
                order_id=case.order_id,
                load_id=case.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="dispatcher",
                event_type="CASE_REMINDED",
                summary=f"Reminder #{new_count} marked {case_id} OVERDUE; {load.load_id} kept at {load.status}.",
                details={"note": note, "reminder_count": new_count, "load_status": load.status},
                created_at=now,
            )

            return RemindCaseResponse(
                ok=True,
                receipt=receipt,
                case=updated_case,
                load=load,
            )

    def demo_advance_batching_atomic(
        self,
        *,
        load_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        expected_version: int | None,
    ) -> LoadRecord:
        return self._apply_demo_delivery_event(
            load_id=load_id, actor_id=actor_id, org_id=org_id, plant_scope=plant_scope,
            action="START_BATCH", expected_version=expected_version, expected_updated_at=None,
            operation_id=None, requested_truck=None,
        ).load

    def demo_delivery_event_atomic(
        self, *, load_id: str, actor_id: str, org_id: str, plant_scope: str | None, request: DemoDeliveryRequest,
    ) -> DemoDeliveryResponse:
        return self._apply_demo_delivery_event(
            load_id=load_id, actor_id=actor_id, org_id=org_id, plant_scope=plant_scope,
            action=request.action, expected_version=request.expected_version, expected_updated_at=request.expected_updated_at,
            operation_id=request.operation_id,
            requested_truck=request.truck_id,
        )

    def _apply_demo_delivery_event(
        self, *, load_id: str, actor_id: str, org_id: str, plant_scope: str | None, action: DemoDeliveryAction,
        expected_version: int | None, expected_updated_at: str | None, operation_id: str | None,
        requested_truck: str | None,
    ) -> DemoDeliveryResponse:
        step = DELIVERY_STEPS[action]
        now = utc_now_iso()
        with self._write_tx() as conn:
            lrow = conn.execute("SELECT * FROM loads WHERE load_id = ?", (load_id,)).fetchone()
            if not lrow:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = self._row_to_load(lrow)

            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")
            _, fixture_orders, fixture_loads, _ = build_seed_records("expanded")
            if org_id != "demo-rmc" or not self._contains_only_fixture_loads(conn, fixture_orders, fixture_loads):
                raise PourHoldError(403, "NON_FIXTURE_DATA", "Delivery simulation requires a demo fixture database.")
            if operation_id:
                existing = conn.execute(
                    "SELECT * FROM audit_events WHERE operation_id = ? AND actor_role = 'demo_simulator'",
                    (operation_id,),
                ).fetchone()
                if existing:
                    event = self._row_to_audit(existing)
                    if (event.org_id, event.actor_id) != (org_id, actor_id):
                        raise PourHoldError(403, "FORBIDDEN_SCOPE", "This simulator event is outside your scope.")
                    if (event.load_id, event.details.get("action"), event.details.get("version_before"),
                        event.details.get("updated_at_before"), event.details.get("requested_truck")) != (
                            load_id, action, expected_version, expected_updated_at, requested_truck,
                        ):
                        raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "This operation ID has different inputs.")
                    return DemoDeliveryResponse(load=load, event=event, idempotent_replay=True)
            busy = requested_truck and action == "ASSIGN_TRUCK" and conn.execute(
                """SELECT 1 FROM loads WHERE org_id = ? AND plant_id = ? AND truck_id = ?
                   AND status NOT IN ('DELIVERED', 'CANCELLED')""",
                (org_id, load.plant_id, requested_truck),
            ).fetchone()
            updates, details = delivery_updates(
                load, action, expected_version=expected_version, expected_updated_at=expected_updated_at,
                requested_truck=requested_truck, truck_busy=bool(busy), legacy_batch=operation_id is None, now=now,
            )
            conn.execute(
                """
                UPDATE loads
                SET status = ?, batch_started_at = ?, truck_id = ?, delivery_ticket_id = ?, version = ?, updated_at = ?
                WHERE load_id = ? AND version = ?
                """,
                (
                    updates["status"], updates["batch_started_at"], updates["truck_id"],
                    updates["delivery_ticket_id"], updates["version"], now, load_id, load.version,
                ),
            )
            event = self._insert_audit_tx(
                conn,
                org_id=load.org_id,
                order_id=load.order_id,
                load_id=load.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="demo_simulator",
                event_type=step.event,
                summary=f"Simulator {step.source} {step.description} for {load_id}.",
                details=details,
                created_at=now,
            )
            updated_row = conn.execute(
                "SELECT * FROM loads WHERE load_id = ?", (load_id,)
            ).fetchone()
            return DemoDeliveryResponse(load=self._row_to_load(updated_row), event=event)
