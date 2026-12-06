"""Abstract repository interface and shared persistence helpers for PourHold."""

from __future__ import annotations

import hashlib
import json
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.app.demo_queue import expanded_queue
from backend.app.models import (
    ActionProposalRecord,
    AuditEventRecord,
    CallerSessionRecord,
    CaseStatus,
    ConfirmHoldResponse,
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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now_iso() -> str:
    return format_utc(utc_now())


def utc_after_seconds_iso(seconds: int) -> str:
    return format_utc(utc_now() + timedelta(seconds=seconds))


def utc_minus_minutes_iso(minutes: int) -> str:
    return format_utc(utc_now() - timedelta(minutes=minutes))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def format_receipt_code(order_id: str, load_seq: int, seq_num: int, outcome: str) -> str:
    suffix_order = order_id.replace("RMC-", "")
    tag = "A" if outcome == "COMMITTED" else "ESC"
    return f"PH-{suffix_order}-{load_seq:02d}-{tag}{seq_num:02d}"


def compute_payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_seed_records(
    mode: FixtureMode = "standard",
) -> tuple[OrganizationRecord, list[OrderRecord], list[LoadRecord], AuditEventRecord]:
    """Return deterministic seed fixture records for demo-rmc / PLANT-01."""
    now_dt = utc_now()
    now = format_utc(now_dt)
    l1_batch_started = utc_minus_minutes_iso(24)

    org = OrganizationRecord(
        org_id="demo-rmc",
        name="Demo ReadyMix Concrete",
        plant_id="PLANT-01",
        plant_name="Plant 01 — Peenya Batching",
        created_at=now,
    )

    orders = [
        OrderRecord(
            order_id="RMC-417",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            site_name="Tower B",
            site_code="TOWER_B",
            mix_grade="M40",
            total_volume_m3=14.0,
            customer_name="Aarav Infra — Tower B Slab",
            status="ACTIVE",
            created_at=now,
            updated_at=now,
        ),
        OrderRecord(
            order_id="RMC-418",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            site_name="Tower B Annex",
            site_code="TOWER_B_ANNEX",
            mix_grade="M35",
            total_volume_m3=12.0,
            customer_name="Aarav Infra — Tower B Annex Podium",
            status="ACTIVE",
            created_at=now,
            updated_at=now,
        ),
    ]

    loads = [
        LoadRecord(
            load_id="RMC-417-L1",
            order_id="RMC-417",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            load_seq=1,
            volume_m3=7.0,
            mix_grade="M40",
            status="IN_TRANSIT",
            batch_started_at=l1_batch_started,
            scheduled_window="17:00-17:30 UTC",
            version=1,
            updated_at=now,
        ),
        LoadRecord(
            load_id="RMC-417-L2",
            order_id="RMC-417",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            load_seq=2,
            volume_m3=7.0,
            mix_grade="M40",
            status="QUEUED",
            batch_started_at=None,
            scheduled_window="17:45-18:15 UTC",
            version=1,
            updated_at=now,
        ),
        LoadRecord(
            load_id="RMC-418-L1",
            order_id="RMC-418",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            load_seq=1,
            volume_m3=6.0,
            mix_grade="M35",
            status="QUEUED",
            batch_started_at=None,
            scheduled_window="18:00-18:30 UTC",
            version=1,
            updated_at=now,
        ),
        LoadRecord(
            load_id="RMC-418-L2",
            order_id="RMC-418",
            org_id="demo-rmc",
            plant_id="PLANT-01",
            load_seq=2,
            volume_m3=6.0,
            mix_grade="M35",
            status="QUEUED",
            batch_started_at=None,
            scheduled_window="18:45-19:15 UTC",
            version=1,
            updated_at=now,
        ),
    ]

    if mode in ("ambiguous", "expanded"):
        orders.append(
            OrderRecord(
                order_id="RMC-419",
                org_id="demo-rmc",
                plant_id="PLANT-01",
                site_name="Tower B",
                site_code="TOWER_B",
                mix_grade="M40",
                total_volume_m3=12.0,
                customer_name="Aarav Infra — Tower B Core Wall",
                status="ACTIVE",
                created_at=now,
                updated_at=now,
            )
        )
        loads.extend(
            [
                LoadRecord(
                    load_id="RMC-419-L1",
                    order_id="RMC-419",
                    org_id="demo-rmc",
                    plant_id="PLANT-01",
                    load_seq=1,
                    volume_m3=6.0,
                    mix_grade="M40",
                    status="QUEUED",
                    batch_started_at=None,
                    scheduled_window="18:30-19:00 UTC",
                    version=1,
                    updated_at=now,
                ),
                LoadRecord(
                    load_id="RMC-419-L2",
                    order_id="RMC-419",
                    org_id="demo-rmc",
                    plant_id="PLANT-01",
                    load_seq=2,
                    volume_m3=6.0,
                    mix_grade="M40",
                    status="QUEUED",
                    batch_started_at=None,
                    scheduled_window="19:15-19:45 UTC",
                    version=1,
                    updated_at=now,
                ),
            ]
        )

    if mode == "expanded":
        additional_orders, additional_loads = expanded_queue(now_dt)
        orders.extend(additional_orders)
        loads.extend(additional_loads)

    seed_event = AuditEventRecord(
        event_id=new_id("evt"),
        seq=1,
        org_id="demo-rmc",
        order_id="RMC-417",
        load_id=None,
        actor_id="system",
        actor_role="system",
        event_type="FIXTURE_RESET",
        summary=f"Seeded demo-rmc fixture in '{mode}' mode.",
        details={"mode": mode, "order_ids": [o.order_id for o in orders]},
        created_at=now,
    )
    return org, orders, loads, seed_event


class StoreRepository(ABC):
    """Persistence contract implemented identically by SQLiteStore and FirestoreStore."""

    @abstractmethod
    def initialize(self) -> None:
        """Create schema/indexes if needed."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying connections cleanly."""

    @abstractmethod
    def seed_fixture(self, mode: FixtureMode = "standard", *, force: bool = True) -> None:
        """Seed or reset the deterministic demo-rmc fixture."""

    @abstractmethod
    def seed_if_empty(self, mode: FixtureMode = "standard") -> None:
        """Seed fixture only if organization demo-rmc does not yet exist."""

    @abstractmethod
    def get_organization(self, org_id: str) -> OrganizationRecord | None:
        """Fetch an organization record."""

    @abstractmethod
    def insert_custom_order(
        self,
        org: OrganizationRecord,
        order: OrderRecord,
        loads: list[LoadRecord],
    ) -> None:
        """Insert an arbitrary org/order/loads fixture (primarily for multi-tenant tests)."""

    @abstractmethod
    def list_orders(
        self,
        org_id: str,
        *,
        site_name: str | None = None,
        plant_id: str | None = None,
    ) -> list[OrderView]:
        """List orders with nested sorted loads filtered by tenant/site/plant."""

    @abstractmethod
    def get_order(self, order_id: str) -> OrderView | None:
        """Fetch a single order with its sorted loads."""

    @abstractmethod
    def get_load(self, load_id: str) -> LoadRecord | None:
        """Fetch a single load."""

    @abstractmethod
    def get_session(self, session_id: str) -> CallerSessionRecord | None:
        """Fetch a caller session."""

    @abstractmethod
    def get_proposal(self, proposal_id: str) -> ActionProposalRecord | None:
        """Fetch an action proposal."""

    @abstractmethod
    def get_receipt(self, operation_id_or_code: str) -> OperationReceiptRecord | None:
        """Fetch an operation receipt by operation_id or receipt_code."""

    @abstractmethod
    def get_case(self, case_id: str) -> ReviewCaseRecord | None:
        """Fetch a review case."""

    @abstractmethod
    def list_cases(
        self,
        org_id: str,
        *,
        plant_id: str | None = None,
        site_name: str | None = None,
        status: CaseStatus | None = None,
        order_id: str | None = None,
    ) -> list[ReviewCaseRecord]:
        """List scoped review cases ordered newest first."""

    @abstractmethod
    def list_proposals_for_order(self, order_id: str) -> list[ActionProposalRecord]:
        """List proposals for an order."""

    @abstractmethod
    def list_receipts_for_order(self, order_id: str) -> list[OperationReceiptRecord]:
        """List operation receipts for an order."""

    @abstractmethod
    def list_audit_events_for_order(self, order_id: str) -> list[AuditEventRecord]:
        """List audit events for an order in chronological sequence order."""

    @abstractmethod
    def create_caller_session(
        self,
        session: CallerSessionRecord,
    ) -> CallerSessionRecord:
        """Persist a new caller session."""

    @abstractmethod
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
        """Append an immutable audit event with monotonic sequence number."""

    @abstractmethod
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
        """Invalidate any pending proposal in session, bump revision, and log audit event."""

    @abstractmethod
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
        """Atomically supersede any prior pending offer, bump revision, and create proposal."""

    @abstractmethod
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
        """Atomically verify idempotency, proposal freshness, and load version/status, then commit or reject."""

    @abstractmethod
    def cancel_proposal_atomic(
        self,
        *,
        session_id: str,
        proposal_id: str,
        actor_id: str,
        reason_code: str,
        summary: str,
    ) -> None:
        """Cancel an active proposal (e.g., negated confirmation) without modifying loads."""

    @abstractmethod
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
        """Atomically release a HELD load back to QUEUED on matching version."""

    @abstractmethod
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
        """Atomically reschedule a HELD/QUEUED load on matching version."""

    @abstractmethod
    def dispatcher_remind_case_atomic(
        self,
        *,
        case_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        note: str | None,
    ) -> RemindCaseResponse:
        """Mark a review case OVERDUE and record reminder without changing load state."""

    @abstractmethod
    def demo_advance_batching_atomic(
        self,
        *,
        load_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        expected_version: int | None,
    ) -> LoadRecord:
        """Advance a QUEUED load to BATCHING with batch_started_at timestamp and version++."""

    def demo_delivery_event_atomic(
        self, *, load_id: str, actor_id: str, org_id: str, plant_scope: str | None, request: DemoDeliveryRequest,
    ) -> DemoDeliveryResponse:
        raise PourHoldError(403, "DEMO_SIMULATOR_DISABLED", "Delivery simulation requires local SQLite storage.")
