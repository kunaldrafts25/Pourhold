"""Cloud Firestore repository using @firestore.transactional with strict read-before-write."""

from __future__ import annotations

from typing import Any

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from backend.app.delivery_simulator import DELIVERY_STEPS, delivery_updates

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
from backend.app.repository import (
    StoreRepository,
    build_seed_records,
    compute_payload_hash,
    format_receipt_code,
    new_id,
    utc_after_seconds_iso,
    utc_now_iso,
)


class FirestoreStore(StoreRepository):
    """Firestore persistence backend using synchronous transactional reads-before-writes."""

    def __init__(
        self,
        project: str | None,
        *,
        client: Any | None = None,
    ) -> None:
        self.project = project
        self._client = client

    @property
    def db(self) -> Any:
        if self._client is None:
            self._client = firestore.Client(project=self.project)
        return self._client

    def initialize(self) -> None:
        # Touch client lazily on first use or ensure client object exists
        _ = self.db

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()
            self._client = None

    # ---------- Collection helpers ----------

    def _col(self, name: str) -> Any:
        return self.db.collection(name)

    def _doc(self, col: str, doc_id: str) -> Any:
        return self._col(col).document(doc_id)

    def _next_counters_from_snapshot(
        self, counter_snap: Any
    ) -> tuple[int, int]:
        if counter_snap.exists:
            data = counter_snap.to_dict() or {}
            return int(data.get("audit_seq", 0)), int(data.get("receipt_seq", 0))
        return 0, 0

    def _write_counters_tx(
        self,
        tx: Any,
        org_id: str,
        audit_seq: int,
        receipt_seq: int,
    ) -> None:
        tx.set(
            self._doc("counters", org_id),
            {"audit_seq": audit_seq, "receipt_seq": receipt_seq},
        )

    def _create_audit_event(
        self,
        *,
        event_id: str,
        seq: int,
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
        return AuditEventRecord(
            event_id=event_id,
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

    # ---------- Seed & Reset ----------

    def _delete_org_docs(self, col_name: str, org_id: str) -> None:
        docs = self._col(col_name).where("org_id", "==", org_id).stream()
        for snap in docs:
            snap.reference.delete()

    def seed_fixture(self, mode: FixtureMode = "standard", *, force: bool = True) -> None:
        org, orders, loads, seed_event = build_seed_records(mode=mode)
        org_snap = self._doc("organizations", org.org_id).get()
        if not force and org_snap.exists:
            return

        for col in (
            "audit_events",
            "review_cases",
            "operation_receipts",
            "action_proposals",
            "caller_sessions",
            "loads",
            "orders",
        ):
            self._delete_org_docs(col, org.org_id)

        self._doc("organizations", org.org_id).set(org.model_dump())
        for order in orders:
            self._doc("orders", order.order_id).set(order.model_dump())
        for load in loads:
            self._doc("loads", load.load_id).set(load.model_dump())
        self._doc("audit_events", seed_event.event_id).set(seed_event.model_dump())
        self._doc("counters", org.org_id).set({"audit_seq": 1, "receipt_seq": 0})

    def seed_if_empty(self, mode: FixtureMode = "standard") -> None:
        org, orders, loads, event = build_seed_records(mode=mode)

        @firestore.transactional
        def seed(transaction: Any) -> None:
            org_ref = self._doc("organizations", org.org_id)
            if org_ref.get(transaction=transaction).exists:
                return
            transaction.create(org_ref, org.model_dump())
            for order in orders:
                transaction.create(self._doc("orders", order.order_id), order.model_dump())
            for load in loads:
                transaction.create(self._doc("loads", load.load_id), load.model_dump())
            transaction.create(self._doc("audit_events", event.event_id), event.model_dump())
            self._write_counters_tx(transaction, org.org_id, 1, 0)

        seed(self.db.transaction())

    def insert_custom_order(
        self,
        org: OrganizationRecord,
        order: OrderRecord,
        loads: list[LoadRecord],
    ) -> None:
        self._doc("organizations", org.org_id).set(org.model_dump())
        self._doc("orders", order.order_id).set(order.model_dump())
        for load in loads:
            self._doc("loads", load.load_id).set(load.model_dump())
        counter_ref = self._doc("counters", org.org_id)
        if not counter_ref.get().exists:
            counter_ref.set({"audit_seq": 0, "receipt_seq": 0})

    # ---------- Reads ----------

    def get_organization(self, org_id: str) -> OrganizationRecord | None:
        snap = self._doc("organizations", org_id).get()
        return OrganizationRecord(**snap.to_dict()) if snap.exists else None

    def _loads_for_order(self, order_id: str) -> list[LoadRecord]:
        snaps = self._col("loads").where("order_id", "==", order_id).stream()
        loads = [LoadRecord(**s.to_dict()) for s in snaps]
        loads.sort(key=lambda x: x.load_seq)
        return loads

    def list_orders(
        self,
        org_id: str,
        *,
        site_name: str | None = None,
        plant_id: str | None = None,
    ) -> list[OrderView]:
        snaps = self._col("orders").where("org_id", "==", org_id).stream()
        orders = [OrderRecord(**s.to_dict()) for s in snaps]
        if site_name is not None:
            orders = [o for o in orders if o.site_name.lower() == site_name.lower()]
        if plant_id is not None:
            orders = [o for o in orders if o.plant_id == plant_id]
        orders.sort(key=lambda o: o.order_id)
        return [
            OrderView(**o.model_dump(), loads=self._loads_for_order(o.order_id))
            for o in orders
        ]

    def get_order(self, order_id: str) -> OrderView | None:
        snap = self._doc("orders", order_id).get()
        if not snap.exists:
            return None
        order = OrderRecord(**snap.to_dict())
        return OrderView(**order.model_dump(), loads=self._loads_for_order(order_id))

    def get_load(self, load_id: str) -> LoadRecord | None:
        snap = self._doc("loads", load_id).get()
        return LoadRecord(**snap.to_dict()) if snap.exists else None

    def get_session(self, session_id: str) -> CallerSessionRecord | None:
        snap = self._doc("caller_sessions", session_id).get()
        return CallerSessionRecord(**snap.to_dict()) if snap.exists else None

    def get_proposal(self, proposal_id: str) -> ActionProposalRecord | None:
        snap = self._doc("action_proposals", proposal_id).get()
        return ActionProposalRecord(**snap.to_dict()) if snap.exists else None

    def get_receipt(self, operation_id_or_code: str) -> OperationReceiptRecord | None:
        snap = self._doc("operation_receipts", operation_id_or_code).get()
        if snap.exists:
            return OperationReceiptRecord(**snap.to_dict())
        matches = list(
            self._col("operation_receipts")
            .where("receipt_code", "==", operation_id_or_code)
            .stream()
        )
        return OperationReceiptRecord(**matches[0].to_dict()) if matches else None

    def get_case(self, case_id: str) -> ReviewCaseRecord | None:
        snap = self._doc("review_cases", case_id).get()
        return ReviewCaseRecord(**snap.to_dict()) if snap.exists else None

    def list_cases(
        self,
        org_id: str,
        *,
        plant_id: str | None = None,
        site_name: str | None = None,
        status: CaseStatus | None = None,
        order_id: str | None = None,
    ) -> list[ReviewCaseRecord]:
        snaps = self._col("review_cases").where("org_id", "==", org_id).stream()
        cases = [ReviewCaseRecord(**s.to_dict()) for s in snaps]
        if plant_id is not None:
            cases = [c for c in cases if c.plant_id == plant_id]
        if status is not None:
            cases = [c for c in cases if c.status == status]
        if order_id is not None:
            cases = [c for c in cases if c.order_id == order_id]
        if site_name is not None:
            allowed_orders = {
                o.order_id for o in self.list_orders(org_id, site_name=site_name)
            }
            cases = [c for c in cases if c.order_id in allowed_orders]
        cases.sort(key=lambda c: c.created_at, reverse=True)
        return cases

    def list_proposals_for_order(self, order_id: str) -> list[ActionProposalRecord]:
        snaps = self._col("action_proposals").where("order_id", "==", order_id).stream()
        items = [ActionProposalRecord(**s.to_dict()) for s in snaps]
        items.sort(key=lambda p: p.created_at)
        return items

    def list_receipts_for_order(self, order_id: str) -> list[OperationReceiptRecord]:
        snaps = self._col("operation_receipts").where("order_id", "==", order_id).stream()
        items = [OperationReceiptRecord(**s.to_dict()) for s in snaps]
        items.sort(key=lambda r: r.created_at)
        return items

    def list_audit_events_for_order(self, order_id: str) -> list[AuditEventRecord]:
        snaps = self._col("audit_events").where("order_id", "==", order_id).stream()
        items = [AuditEventRecord(**s.to_dict()) for s in snaps]
        items.sort(key=lambda e: e.seq)
        return items

    # ---------- Writes / Transactions ----------

    def create_caller_session(
        self,
        session: CallerSessionRecord,
    ) -> CallerSessionRecord:
        self._doc("caller_sessions", session.session_id).set(session.model_dump())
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
        event_id = new_id("evt")
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> AuditEventRecord:
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)
            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            audit_seq += 1
            evt = self._create_audit_event(
                event_id=event_id,
                seq=audit_seq,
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
            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)
            transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())
            return evt

        return _run(tx)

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
        pending_ids = [
            s.id
            for s in self._col("action_proposals")
            .where("session_id", "==", session_id)
            .where("status", "==", "PENDING_CONFIRM")
            .stream()
        ]
        sess_pre = self.get_session(session_id)
        if not sess_pre:
            return None

        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> CallerSessionRecord | None:
            # ALL reads before writes
            sess_snap = self._doc("caller_sessions", session_id).get(transaction=transaction)
            if not sess_snap.exists:
                return None
            session = CallerSessionRecord(**sess_snap.to_dict())
            counter_snap = self._doc("counters", session.org_id).get(transaction=transaction)
            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)

            prop_snaps = [
                self._doc("action_proposals", pid).get(transaction=transaction)
                for pid in pending_ids
            ]

            target_status = "SUPERSEDED" if reason == "SUPERSEDED" else "CANCELLED"
            for psnap in prop_snaps:
                if not psnap.exists:
                    continue
                prop = ActionProposalRecord(**psnap.to_dict())
                if prop.status != "PENDING_CONFIRM":
                    continue
                transaction.update(
                    self._doc("action_proposals", prop.proposal_id),
                    {
                        "status": target_status,
                        "invalidation_reason": reason,
                        "resolved_at": now,
                    },
                )
                audit_seq += 1
                evt = self._create_audit_event(
                    event_id=f"evt_{prop.proposal_id}_inv",
                    seq=audit_seq,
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
                transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())

            new_revision = session.revision + 1
            new_status = "DISCONNECTED" if mark_session_disconnected else session.status
            transaction.update(
                self._doc("caller_sessions", session_id),
                {
                    "active_proposal_id": None,
                    "revision": new_revision,
                    "status": new_status,
                    "updated_at": now,
                },
            )
            self._write_counters_tx(transaction, session.org_id, audit_seq, receipt_seq)
            return session.model_copy(
                update={
                    "active_proposal_id": None,
                    "revision": new_revision,
                    "status": new_status,
                    "updated_at": now,
                }
            )

        return _run(tx)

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

        pending_ids = [
            s.id
            for s in self._col("action_proposals")
            .where("session_id", "==", session_id)
            .where("status", "==", "PENDING_CONFIRM")
            .stream()
        ]
        order_load_ids = [
            s.id for s in self._col("loads").where("order_id", "==", order_id).stream()
        ]

        proposal_id = new_id("prop")
        operation_id = new_id("op")
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> tuple[ActionProposalRecord, OrderView, LoadRecord]:
            # ALL reads before writes
            sess_snap = self._doc("caller_sessions", session_id).get(transaction=transaction)
            load_snap = self._doc("loads", load_id).get(transaction=transaction)
            order_snap = self._doc("orders", order_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)
            prior_snaps = [
                self._doc("action_proposals", pid).get(transaction=transaction)
                for pid in pending_ids
            ]
            sibling_load_snaps = [
                self._doc("loads", lid).get(transaction=transaction)
                for lid in order_load_ids
            ]

            if not sess_snap.exists:
                raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{session_id}' not found.")
            session = CallerSessionRecord(**sess_snap.to_dict())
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
                    f"Session '{session_id}' is '{session.status}'.",
                )
            if now > session.expires_at:
                raise PourHoldError(409, "SESSION_EXPIRED", f"Session '{session_id}' expired.")

            if not load_snap.exists:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = LoadRecord(**load_snap.to_dict())
            if load.status == "IN_TRANSIT":
                raise PourHoldError(
                    409,
                    "LOAD_IN_TRANSIT",
                    f"Load '{load.load_id}' is already IN_TRANSIT and cannot be held.",
                )
            if load.status == "BATCHING" or load.batch_started_at is not None:
                raise PourHoldError(
                    409,
                    "BATCHING_STARTED",
                    f"Load '{load.load_id}' has already started batching.",
                )
            if load.status == "HELD":
                raise PourHoldError(409, "LOAD_ALREADY_HELD", f"Load '{load.load_id}' is already HELD.")
            if load.status != "QUEUED":
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Load '{load.load_id}' is '{load.status}' and cannot be held.",
                )

            assert order_snap.exists
            order_rec = OrderRecord(**order_snap.to_dict())
            order_loads = [
                LoadRecord(**s.to_dict()) for s in sibling_load_snaps if s.exists
            ]
            order_loads.sort(key=lambda x: x.load_seq)
            order_view = OrderView(**order_rec.model_dump(), loads=order_loads)

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)

            for psnap in prior_snaps:
                if not psnap.exists:
                    continue
                prior = ActionProposalRecord(**psnap.to_dict())
                if prior.status != "PENDING_CONFIRM":
                    continue
                transaction.update(
                    self._doc("action_proposals", prior.proposal_id),
                    {
                        "status": "SUPERSEDED",
                        "invalidation_reason": "SUPERSEDED",
                        "resolved_at": now,
                    },
                )
                audit_seq += 1
                evt = self._create_audit_event(
                    event_id=f"evt_{prior.proposal_id}_sup_{proposal_id}",
                    seq=audit_seq,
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
                    details={"superseded_proposal_id": prior.proposal_id},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())

            new_revision = session.revision + 1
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
            transaction.set(
                self._doc("action_proposals", proposal.proposal_id),
                proposal.model_dump(),
            )
            transaction.update(
                self._doc("caller_sessions", session_id),
                {
                    "active_proposal_id": proposal.proposal_id,
                    "revision": new_revision,
                    "updated_at": now,
                },
            )

            if correction_detected:
                audit_seq += 1
                cevt = self._create_audit_event(
                    event_id=f"evt_{proposal.proposal_id}_corr",
                    seq=audit_seq,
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
                    details={"utterance": caller_utterance},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", cevt.event_id), cevt.model_dump())

            audit_seq += 1
            pevt = self._create_audit_event(
                event_id=f"evt_{proposal.proposal_id}_prep",
                seq=audit_seq,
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
                details={"canonical_readback": canonical_readback, "expected_version": load.version},
                created_at=now,
            )
            transaction.set(self._doc("audit_events", pevt.event_id), pevt.model_dump())
            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)
            return proposal, order_view, load

        return _run(tx)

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

        # Pre-resolve order/load IDs if proposal exists so all doc reads stay inside tx before writes
        pre_prop = self.get_proposal(proposal_id)
        pre_receipt = self.get_receipt(operation_id)
        target_order_id = (
            pre_receipt.order_id
            if pre_receipt
            else (pre_prop.order_id if pre_prop else None)
        )
        target_load_id = (
            pre_receipt.load_id
            if pre_receipt
            else (pre_prop.load_id if pre_prop else None)
        )
        sibling_load_ids = (
            [s.id for s in self._col("loads").where("order_id", "==", target_order_id).stream()]
            if target_order_id
            else []
        )

        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> ConfirmHoldResponse:
            # ALL reads BEFORE writes
            receipt_snap = self._doc("operation_receipts", operation_id).get(transaction=transaction)
            prop_snap = self._doc("action_proposals", proposal_id).get(transaction=transaction)
            sess_snap = self._doc("caller_sessions", session_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)

            order_snap = (
                self._doc("orders", target_order_id).get(transaction=transaction)
                if target_order_id
                else None
            )
            load_snap = (
                self._doc("loads", target_load_id).get(transaction=transaction)
                if target_load_id
                else None
            )
            sibling_snaps = [
                self._doc("loads", lid).get(transaction=transaction)
                for lid in sibling_load_ids
            ]

            case_snap = None
            if receipt_snap.exists:
                existing_receipt = OperationReceiptRecord(**receipt_snap.to_dict())
                if existing_receipt.case_id:
                    case_snap = self._doc("review_cases", existing_receipt.case_id).get(
                        transaction=transaction
                    )
                if existing_receipt.actor_id != actor_id or existing_receipt.org_id != org_id:
                    raise PourHoldError(403, "FORBIDDEN", "Operation belongs to another actor.")
                if existing_receipt.payload_hash != payload_hash:
                    raise PourHoldError(
                        409,
                        "IDEMPOTENCY_MISMATCH",
                        f"Operation ID '{operation_id}' already used with different payload.",
                    )
                order_rec = OrderRecord(**order_snap.to_dict())  # type: ignore[union-attr]
                order_loads = [LoadRecord(**s.to_dict()) for s in sibling_snaps if s.exists]
                order_loads.sort(key=lambda x: x.load_seq)
                return ConfirmHoldResponse(
                    ok=(existing_receipt.outcome == "COMMITTED"),
                    outcome=existing_receipt.outcome,
                    reason_code=existing_receipt.reason_code,
                    idempotent_replay=True,
                    receipt=existing_receipt,
                    load=LoadRecord(**load_snap.to_dict()),  # type: ignore[union-attr]
                    order=OrderView(**order_rec.model_dump(), loads=order_loads),
                    case=ReviewCaseRecord(**case_snap.to_dict()) if case_snap and case_snap.exists else None,
                    spoken_message=existing_receipt.message,
                )

            if not prop_snap.exists:
                raise PourHoldError(404, "PROPOSAL_NOT_FOUND", f"Proposal '{proposal_id}' not found.")
            proposal = ActionProposalRecord(**prop_snap.to_dict())

            if not sess_snap.exists:
                raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{session_id}' not found.")
            session = CallerSessionRecord(**sess_snap.to_dict())

            if (
                proposal.actor_id != actor_id
                or proposal.org_id != org_id
                or proposal.session_id != session_id
                or session.actor_id != actor_id
            ):
                raise PourHoldError(403, "FORBIDDEN_SESSION", "Unauthorized proposal/session.")

            if requested_order_id and requested_order_id != proposal.order_id:
                raise PourHoldError(422, "PROPOSAL_TARGET_MISMATCH", "Order ID mismatch.")
            if requested_load_id and requested_load_id != proposal.load_id:
                raise PourHoldError(422, "PROPOSAL_TARGET_MISMATCH", "Load ID mismatch.")

            assert load_snap is not None and load_snap.exists
            assert order_snap is not None and order_snap.exists
            load = LoadRecord(**load_snap.to_dict())
            order_rec = OrderRecord(**order_snap.to_dict())
            order_loads = [LoadRecord(**s.to_dict()) for s in sibling_snaps if s.exists]
            order_loads.sort(key=lambda x: x.load_seq)
            order_view = OrderView(**order_rec.model_dump(), loads=order_loads)

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)

            def _reject(
                reason_code: str,
                sub_reason: str | None,
                case_type: str,
                msg: str,
                new_prop_status: str | None,
            ) -> ConfirmHoldResponse:
                nonlocal audit_seq, receipt_seq
                if new_prop_status and proposal.status == "PENDING_CONFIRM":
                    transaction.update(
                        self._doc("action_proposals", proposal.proposal_id),
                        {
                            "status": new_prop_status,
                            "invalidation_reason": proposal.invalidation_reason or sub_reason or reason_code,
                            "resolved_at": now,
                        },
                    )
                if session.active_proposal_id == proposal.proposal_id:
                    transaction.update(
                        self._doc("caller_sessions", session.session_id),
                        {
                            "active_proposal_id": None,
                            "revision": session.revision + 1,
                            "updated_at": now,
                        },
                    )
                receipt_seq += 1
                receipt_code = format_receipt_code(order_view.order_id, load.load_seq, receipt_seq, "REJECTED")
                case_id = f"case_{operation_id}"
                rcase = ReviewCaseRecord(
                    case_id=case_id,
                    org_id=order_view.org_id,
                    plant_id=order_view.plant_id,
                    order_id=order_view.order_id,
                    load_id=load.load_id,
                    case_type=case_type,  # type: ignore[arg-type]
                    status="OPEN",
                    priority="URGENT",
                    reason_code=reason_code,
                    summary=msg,
                    operation_id=operation_id,
                    receipt_code=receipt_code,
                    reminder_count=0,
                    created_at=now,
                    updated_at=now,
                )
                transaction.set(self._doc("review_cases", case_id), rcase.model_dump())

                receipt = OperationReceiptRecord(
                    operation_id=operation_id,
                    receipt_code=receipt_code,
                    org_id=order_view.org_id,
                    actor_id=actor_id,
                    session_id=session_id,
                    proposal_id=proposal.proposal_id,
                    order_id=order_view.order_id,
                    load_id=load.load_id,
                    action_type="HOLD_LOAD",
                    payload_hash=payload_hash,
                    outcome="REJECTED",
                    reason_code=reason_code,
                    sub_reason=sub_reason,
                    message=msg,
                    before_status=load.status,
                    after_status=load.status,
                    load_version_before=load.version,
                    load_version_after=load.version,
                    case_id=case_id,
                    created_at=now,
                )
                transaction.set(self._doc("operation_receipts", operation_id), receipt.model_dump())

                audit_seq += 1
                e1 = self._create_audit_event(
                    event_id=f"evt_{operation_id}_rej",
                    seq=audit_seq,
                    org_id=order_view.org_id,
                    order_id=order_view.order_id,
                    load_id=load.load_id,
                    session_id=session_id,
                    proposal_id=proposal.proposal_id,
                    operation_id=operation_id,
                    actor_id=actor_id,
                    actor_role="caller",
                    event_type="HOLD_REJECTED",
                    summary=f"Hold rejected ({reason_code}): {msg}",
                    details={"reason_code": reason_code, "sub_reason": sub_reason},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", e1.event_id), e1.model_dump())

                audit_seq += 1
                e2 = self._create_audit_event(
                    event_id=f"evt_{operation_id}_case",
                    seq=audit_seq,
                    org_id=order_view.org_id,
                    order_id=order_view.order_id,
                    load_id=load.load_id,
                    session_id=session_id,
                    proposal_id=proposal.proposal_id,
                    operation_id=operation_id,
                    actor_id="system",
                    actor_role="system",
                    event_type="CASE_CREATED",
                    summary=f"Created escalation case {case_id} ({case_type}) for {load.load_id}.",
                    details={"case_id": case_id, "reason_code": reason_code},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", e2.event_id), e2.model_dump())
                self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)

                return ConfirmHoldResponse(
                    ok=False,
                    outcome="REJECTED",
                    reason_code=reason_code,
                    idempotent_replay=False,
                    receipt=receipt,
                    load=load,
                    order=order_view,
                    case=rcase,
                    spoken_message=msg,
                )

            if (
                proposal.status != "PENDING_CONFIRM"
                or proposal.revision != revision
                or session.active_proposal_id != proposal.proposal_id
                or session.revision != revision
                or session.status != "ACTIVE"
            ):
                return _reject(
                    "STALE_PROPOSAL",
                    proposal.invalidation_reason or "REVISION_MISMATCH",
                    "CONFLICT_ESCALATION",
                    "Yeh hold offer ab stale ho chuka hai (superseded ya disconnected). Naya read-back check karein.",
                    None,
                )

            if now >= min(proposal.expires_at, session.expires_at):
                return _reject(
                    "STALE_PROPOSAL",
                    "EXPIRED",
                    "CONFLICT_ESCALATION",
                    "Yeh hold offer expire ho chuka hai. Naya hold request bolein.",
                    "EXPIRED",
                )

            if load.status == "BATCHING" or load.batch_started_at is not None:
                return _reject(
                    "BATCHING_STARTED",
                    load.status,
                    "BATCHING_EXCEPTION",
                    f"Hold nahi lag saka kyunki Load {load.load_seq} ki batching shuru ho chuki hai. Dispatch ko escalate kar diya hai.",
                    "REJECTED",
                )

            if load.status != "QUEUED":
                return _reject(
                    "INVALID_LOAD_STATUS",
                    load.status,
                    "CONFLICT_ESCALATION",
                    f"Load {load.load_seq} ab '{load.status}' status mein hai; hold commit nahi ho sakta.",
                    "REJECTED",
                )

            if load.version != proposal.expected_version:
                return _reject(
                    "VERSION_CONFLICT",
                    f"expected_{proposal.expected_version}_got_{load.version}",
                    "CONFLICT_ESCALATION",
                    "Load state tabdeel ho chuki hai (version conflict). Dispatch queue check karein.",
                    "REJECTED",
                )

            # Commit QUEUED -> HELD atomically
            new_version = load.version + 1
            transaction.update(
                self._doc("loads", load.load_id),
                {
                    "status": "HELD",
                    "held_at": now,
                    "held_by": actor_id,
                    "hold_reason": proposal.intent_summary,
                    "version": new_version,
                    "updated_at": now,
                },
            )
            transaction.update(
                self._doc("action_proposals", proposal.proposal_id),
                {"status": "CONFIRMED", "resolved_at": now},
            )
            transaction.update(
                self._doc("caller_sessions", session_id),
                {
                    "active_proposal_id": None,
                    "revision": session.revision + 1,
                    "updated_at": now,
                },
            )

            receipt_seq += 1
            receipt_code = format_receipt_code(order_view.order_id, load.load_seq, receipt_seq, "COMMITTED")
            case_id = f"case_{operation_id}"
            spoken_msg = f"Load {load.load_seq} ({load.load_id}) hold ho gaya. Receipt {receipt_code} darj hai."

            rcase = ReviewCaseRecord(
                case_id=case_id,
                org_id=order_view.org_id,
                plant_id=order_view.plant_id,
                order_id=order_view.order_id,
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
            transaction.set(self._doc("review_cases", case_id), rcase.model_dump())

            receipt = OperationReceiptRecord(
                operation_id=operation_id,
                receipt_code=receipt_code,
                org_id=order_view.org_id,
                actor_id=actor_id,
                session_id=session_id,
                proposal_id=proposal.proposal_id,
                order_id=order_view.order_id,
                load_id=load.load_id,
                action_type="HOLD_LOAD",
                payload_hash=payload_hash,
                outcome="COMMITTED",
                reason_code="HELD",
                message=spoken_msg,
                before_status="QUEUED",
                after_status="HELD",
                load_version_before=load.version,
                load_version_after=new_version,
                case_id=case_id,
                created_at=now,
            )
            transaction.set(self._doc("operation_receipts", operation_id), receipt.model_dump())

            for evt_suffix, evt_type, evt_actor, evt_role, evt_sum in (
                (
                    "conf",
                    "HOLD_CONFIRMED",
                    actor_id,
                    "caller",
                    f"Caller confirmed proposal {proposal.proposal_id}: {confirmation_note}",
                ),
                (
                    "comm",
                    "HOLD_COMMITTED",
                    actor_id,
                    "caller",
                    f"{load.load_id} transitioned QUEUED -> HELD (v{load.version} -> v{new_version}).",
                ),
                (
                    "case",
                    "CASE_CREATED",
                    "system",
                    "system",
                    f"Created HOLD_REVIEW case {case_id} for {load.load_id}.",
                ),
            ):
                audit_seq += 1
                evt = self._create_audit_event(
                    event_id=f"evt_{operation_id}_{evt_suffix}",
                    seq=audit_seq,
                    org_id=order_view.org_id,
                    order_id=order_view.order_id,
                    load_id=load.load_id,
                    session_id=session_id,
                    proposal_id=proposal.proposal_id,
                    operation_id=operation_id,
                    actor_id=evt_actor,
                    actor_role=evt_role,
                    event_type=evt_type,
                    summary=evt_sum,
                    details={"receipt_code": receipt_code, "case_id": case_id},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())

            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)

            updated_load = load.model_copy(
                update={
                    "status": "HELD",
                    "held_at": now,
                    "held_by": actor_id,
                    "hold_reason": proposal.intent_summary,
                    "version": new_version,
                    "updated_at": now,
                }
            )
            updated_loads = [
                updated_load if item.load_id == updated_load.load_id else item
                for item in order_loads
            ]
            return ConfirmHoldResponse(
                ok=True,
                outcome="COMMITTED",
                reason_code="HELD",
                idempotent_replay=False,
                receipt=receipt,
                load=updated_load,
                order=OrderView(**order_rec.model_dump(), loads=updated_loads),
                case=rcase,
                spoken_message=spoken_msg,
            )

        return _run(tx)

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
        pre_prop = self.get_proposal(proposal_id)
        if not pre_prop:
            return
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> None:
            prop_snap = self._doc("action_proposals", proposal_id).get(transaction=transaction)
            sess_snap = self._doc("caller_sessions", session_id).get(transaction=transaction)
            counter_snap = self._doc("counters", pre_prop.org_id).get(transaction=transaction)

            if not prop_snap.exists:
                return
            prop = ActionProposalRecord(**prop_snap.to_dict())
            if prop.actor_id != actor_id or prop.session_id != session_id:
                raise PourHoldError(403, "FORBIDDEN_SESSION", "Cannot cancel another actor's proposal.")
            if prop.status == "PENDING_CONFIRM":
                transaction.update(
                    self._doc("action_proposals", proposal_id),
                    {"status": "CANCELLED", "invalidation_reason": reason_code, "resolved_at": now},
                )
            if sess_snap.exists:
                sess = CallerSessionRecord(**sess_snap.to_dict())
                if sess.active_proposal_id == proposal_id:
                    transaction.update(
                        self._doc("caller_sessions", session_id),
                        {
                            "active_proposal_id": None,
                            "revision": sess.revision + 1,
                            "updated_at": now,
                        },
                    )
            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            audit_seq += 1
            evt = self._create_audit_event(
                event_id=f"evt_{proposal_id}_declined",
                seq=audit_seq,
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
            transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())
            self._write_counters_tx(transaction, prop.org_id, audit_seq, receipt_seq)

        _run(tx)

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
        candidate_case_ids = [
            s.id
            for s in self._col("review_cases").where("load_id", "==", load_id).stream()
            if (s.to_dict() or {}).get("status") in ("OPEN", "OVERDUE")
        ]
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> DispatcherActionResponse:
            receipt_snap = self._doc("operation_receipts", operation_id).get(transaction=transaction)
            load_snap = self._doc("loads", load_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)
            case_snaps = [
                self._doc("review_cases", cid).get(transaction=transaction)
                for cid in candidate_case_ids
            ]

            if receipt_snap.exists:
                receipt = OperationReceiptRecord(**receipt_snap.to_dict())
                if receipt.actor_id != actor_id or receipt.payload_hash != payload_hash:
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "Operation ID conflict.")
                load = LoadRecord(**load_snap.to_dict())
                rc = next(
                    (
                        ReviewCaseRecord(**cs.to_dict())
                        for cs in case_snaps
                        if cs.exists and cs.id == receipt.case_id
                    ),
                    None,
                )
                return DispatcherActionResponse(ok=True, receipt=receipt, load=load, case=rc)

            if not load_snap.exists:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = LoadRecord(**load_snap.to_dict())
            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")
            if load.version != expected_version:
                raise PourHoldError(409, "VERSION_CONFLICT", f"Version conflict on {load_id}.")
            if load.status != "HELD":
                raise PourHoldError(409, "INVALID_LOAD_STATUS", f"Load '{load_id}' is '{load.status}', expected HELD.")

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            new_version = load.version + 1
            transaction.update(
                self._doc("loads", load_id),
                {
                    "status": "QUEUED",
                    "held_at": None,
                    "held_by": None,
                    "hold_reason": None,
                    "version": new_version,
                    "updated_at": now,
                },
            )
            note = reason or "Released back to batch queue by dispatcher."
            resolved_case: ReviewCaseRecord | None = None
            for cs in case_snaps:
                if not cs.exists:
                    continue
                c = ReviewCaseRecord(**cs.to_dict())
                if c.status not in ("OPEN", "OVERDUE"):
                    continue
                transaction.update(
                    self._doc("review_cases", c.case_id),
                    {
                        "status": "RESOLVED",
                        "resolved_at": now,
                        "resolved_by": actor_id,
                        "resolution_note": note,
                        "updated_at": now,
                    },
                )
                if resolved_case is None:
                    resolved_case = c.model_copy(
                        update={
                            "status": "RESOLVED",
                            "resolved_at": now,
                            "resolved_by": actor_id,
                            "resolution_note": note,
                            "updated_at": now,
                        }
                    )

            receipt_seq += 1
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
            transaction.set(self._doc("operation_receipts", operation_id), receipt.model_dump())

            audit_seq += 1
            e1 = self._create_audit_event(
                event_id=f"evt_{operation_id}_rel",
                seq=audit_seq,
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
                details={"reason": note, "receipt_code": receipt_code},
                created_at=now,
            )
            transaction.set(self._doc("audit_events", e1.event_id), e1.model_dump())

            if resolved_case:
                audit_seq += 1
                e2 = self._create_audit_event(
                    event_id=f"evt_{operation_id}_res",
                    seq=audit_seq,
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
                    details={"case_id": resolved_case.case_id},
                    created_at=now,
                )
                transaction.set(self._doc("audit_events", e2.event_id), e2.model_dump())

            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)
            updated_load = load.model_copy(
                update={
                    "status": "QUEUED",
                    "held_at": None,
                    "held_by": None,
                    "hold_reason": None,
                    "version": new_version,
                    "updated_at": now,
                }
            )
            return DispatcherActionResponse(
                ok=True, receipt=receipt, load=updated_load, case=resolved_case
            )

        return _run(tx)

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
        candidate_case_ids = [
            s.id
            for s in self._col("review_cases").where("load_id", "==", load_id).stream()
            if (s.to_dict() or {}).get("status") in ("OPEN", "OVERDUE")
        ]
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> DispatcherActionResponse:
            receipt_snap = self._doc("operation_receipts", operation_id).get(transaction=transaction)
            load_snap = self._doc("loads", load_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)
            case_snaps = [
                self._doc("review_cases", cid).get(transaction=transaction)
                for cid in candidate_case_ids
            ]

            if receipt_snap.exists:
                receipt = OperationReceiptRecord(**receipt_snap.to_dict())
                if receipt.actor_id != actor_id or receipt.payload_hash != payload_hash:
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "Operation ID conflict.")
                load = LoadRecord(**load_snap.to_dict())
                return DispatcherActionResponse(ok=True, receipt=receipt, load=load, case=None)

            if not load_snap.exists:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = LoadRecord(**load_snap.to_dict())
            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")
            if load.version != expected_version:
                raise PourHoldError(409, "VERSION_CONFLICT", f"Version conflict on {load_id}.")
            if load.status not in ("HELD", "QUEUED"):
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Load '{load_id}' in status '{load.status}' cannot be rescheduled.",
                )

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            next_status = load.status if keep_held else "QUEUED"
            new_version = load.version + 1
            load_updates: dict[str, Any] = {
                "status": next_status,
                "scheduled_window": new_scheduled_window,
                "version": new_version,
                "updated_at": now,
            }
            if next_status == "QUEUED":
                load_updates.update({"held_at": None, "held_by": None, "hold_reason": None})
            transaction.update(self._doc("loads", load_id), load_updates)

            note = reason or f"Rescheduled to {new_scheduled_window}."
            resolved_case: ReviewCaseRecord | None = None
            if next_status == "QUEUED":
                for cs in case_snaps:
                    if not cs.exists:
                        continue
                    c = ReviewCaseRecord(**cs.to_dict())
                    if c.status not in ("OPEN", "OVERDUE"):
                        continue
                    transaction.update(
                        self._doc("review_cases", c.case_id),
                        {
                            "status": "RESOLVED",
                            "resolved_at": now,
                            "resolved_by": actor_id,
                            "resolution_note": note,
                            "updated_at": now,
                        },
                    )
                    if resolved_case is None:
                        resolved_case = c.model_copy(
                            update={
                                "status": "RESOLVED",
                                "resolved_at": now,
                                "resolved_by": actor_id,
                                "resolution_note": note,
                                "updated_at": now,
                            }
                        )

            receipt_seq += 1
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
            transaction.set(self._doc("operation_receipts", operation_id), receipt.model_dump())

            audit_seq += 1
            e1 = self._create_audit_event(
                event_id=f"evt_{operation_id}_resch",
                seq=audit_seq,
                org_id=load.org_id,
                order_id=load.order_id,
                load_id=load.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role="dispatcher",
                event_type="LOAD_RESCHEDULED",
                summary=f"{load.load_id} rescheduled to {new_scheduled_window}.",
                details={"new_window": new_scheduled_window, "receipt_code": receipt_code},
                created_at=now,
            )
            transaction.set(self._doc("audit_events", e1.event_id), e1.model_dump())
            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)

            updated_load = load.model_copy(update=load_updates)
            return DispatcherActionResponse(
                ok=True, receipt=receipt, load=updated_load, case=resolved_case
            )

        return _run(tx)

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
        pre_case = self.get_case(case_id)
        if not pre_case:
            raise PourHoldError(404, "CASE_NOT_FOUND", f"Case '{case_id}' not found.")

        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> RemindCaseResponse:
            case_snap = self._doc("review_cases", case_id).get(transaction=transaction)
            load_snap = self._doc("loads", pre_case.load_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)

            if not case_snap.exists:
                raise PourHoldError(404, "CASE_NOT_FOUND", f"Case '{case_id}' not found.")
            case = ReviewCaseRecord(**case_snap.to_dict())
            if case.org_id != org_id or (plant_scope and case.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for case '{case_id}'.")
            if case.status == "RESOLVED":
                raise PourHoldError(409, "CASE_ALREADY_RESOLVED", f"Case '{case_id}' already resolved.")
            load = LoadRecord(**load_snap.to_dict())

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            new_count = case.reminder_count + 1
            overdue_at = case.overdue_at or now
            case_updates = {
                "status": "OVERDUE",
                "reminder_count": new_count,
                "last_reminded_at": now,
                "overdue_at": overdue_at,
                "updated_at": now,
            }
            transaction.update(self._doc("review_cases", case_id), case_updates)

            operation_id = f"op_rem_{case_id}_{new_count}"
            receipt_seq += 1
            receipt_code = format_receipt_code(load.order_id, load.load_seq, receipt_seq, "COMMITTED")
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
            transaction.set(self._doc("operation_receipts", operation_id), receipt.model_dump())

            audit_seq += 1
            evt = self._create_audit_event(
                event_id=f"evt_{operation_id}_rem",
                seq=audit_seq,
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
                details={"note": note, "reminder_count": new_count},
                created_at=now,
            )
            transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())
            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)

            return RemindCaseResponse(
                ok=True,
                receipt=receipt,
                case=case.model_copy(update=case_updates),
                load=load,
            )

        return _run(tx)

    def demo_delivery_event_atomic(
        self, *, load_id: str, actor_id: str, org_id: str, plant_scope: str | None,
        request: DemoDeliveryRequest,
    ) -> DemoDeliveryResponse:
        _, _, fixtures, _ = build_seed_records("expanded")
        fixture = next((row for row in fixtures if row.load_id == load_id), None)
        if org_id != "demo-rmc" or not fixture:
            raise PourHoldError(403, "NON_FIXTURE_DATA", "Delivery simulation requires a demo fixture load.")
        step = DELIVERY_STEPS[request.action]
        event_id = "evt_sim_" + compute_payload_hash({"operation_id": request.operation_id})
        load_ref = self._doc("loads", load_id)
        event_ref = self._doc("audit_events", event_id)

        @firestore.transactional
        def apply(transaction: Any) -> DemoDeliveryResponse:
            load_snap = load_ref.get(transaction=transaction)
            if not load_snap.exists:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = LoadRecord(**load_snap.to_dict())
            if load.org_id != org_id or load.plant_id != plant_scope:
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")
            if (load.order_id, load.org_id, load.plant_id) != (fixture.order_id, fixture.org_id, fixture.plant_id):
                raise PourHoldError(403, "NON_FIXTURE_DATA", "Delivery simulation requires a demo fixture load.")

            event_snap = event_ref.get(transaction=transaction)
            if event_snap.exists:
                event = AuditEventRecord(**event_snap.to_dict())
                if (event.org_id, event.actor_id) != (org_id, actor_id):
                    raise PourHoldError(403, "FORBIDDEN_SCOPE", "This simulator event is outside your scope.")
                if (event.load_id, event.details["action"], event.details["version_before"],
                    event.details["updated_at_before"], event.details["requested_truck"]) != (
                        load_id, request.action, request.expected_version, request.expected_updated_at, request.truck_id,
                    ):
                    raise PourHoldError(409, "IDEMPOTENCY_MISMATCH", "This operation ID has different inputs.")
                return DemoDeliveryResponse(load=load, event=event, idempotent_replay=True)

            counter = self._doc("counters", org_id).get(transaction=transaction)
            busy = False
            if request.action == "ASSIGN_TRUCK" and request.truck_id:
                query = self._col("loads").where(filter=FieldFilter("truck_id", "==", request.truck_id))
                for snapshot in query.stream(transaction=transaction):
                    row = snapshot.to_dict()
                    if row["org_id"] == org_id and row["plant_id"] == plant_scope and row["status"] not in {"DELIVERED", "CANCELLED"}:
                        busy = True
                        break
            now = utc_now_iso()
            updates, details = delivery_updates(
                load, request.action, expected_version=request.expected_version,
                expected_updated_at=request.expected_updated_at, requested_truck=request.truck_id,
                truck_busy=busy, legacy_batch=False, now=now,
            )
            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter)
            event = self._create_audit_event(
                event_id=event_id, seq=audit_seq + 1, org_id=org_id, order_id=load.order_id,
                load_id=load_id, session_id=None, proposal_id=None, operation_id=request.operation_id,
                actor_id=actor_id, actor_role="demo_simulator", event_type=step.event,
                summary=f"Simulator {step.source} {step.description} for {load_id}.",
                details=details, created_at=now,
            )
            transaction.update(load_ref, updates)
            transaction.create(event_ref, event.model_dump())
            self._write_counters_tx(transaction, org_id, audit_seq + 1, receipt_seq)
            return DemoDeliveryResponse(load=load.model_copy(update=updates), event=event)

        return apply(self.db.transaction())

    def demo_advance_batching_atomic(
        self,
        *,
        load_id: str,
        actor_id: str,
        org_id: str,
        plant_scope: str | None,
        expected_version: int | None,
    ) -> LoadRecord:
        now = utc_now_iso()
        tx = self.db.transaction()

        @firestore.transactional
        def _run(transaction: Any) -> LoadRecord:
            load_snap = self._doc("loads", load_id).get(transaction=transaction)
            counter_snap = self._doc("counters", org_id).get(transaction=transaction)

            if not load_snap.exists:
                raise PourHoldError(404, "LOAD_NOT_FOUND", f"Load '{load_id}' not found.")
            load = LoadRecord(**load_snap.to_dict())
            if load.org_id != org_id or (plant_scope and load.plant_id != plant_scope):
                raise PourHoldError(403, "FORBIDDEN_SCOPE", f"Not authorized for load '{load_id}'.")
            if expected_version is not None and load.version != expected_version:
                raise PourHoldError(409, "VERSION_CONFLICT", f"Version conflict on {load_id}.")
            if load.status != "QUEUED":
                raise PourHoldError(
                    409,
                    "INVALID_LOAD_STATUS",
                    f"Only QUEUED loads can advance to BATCHING; '{load_id}' is '{load.status}'.",
                )

            audit_seq, receipt_seq = self._next_counters_from_snapshot(counter_snap)
            new_version = load.version + 1
            updates = {
                "status": "BATCHING",
                "batch_started_at": now,
                "version": new_version,
                "updated_at": now,
            }
            transaction.update(self._doc("loads", load_id), updates)

            audit_seq += 1
            evt = self._create_audit_event(
                event_id=f"evt_batch_{load.load_id}_v{new_version}",
                seq=audit_seq,
                org_id=load.org_id,
                order_id=load.order_id,
                load_id=load.load_id,
                session_id=None,
                proposal_id=None,
                operation_id=None,
                actor_id=actor_id,
                actor_role="demo_simulator",
                event_type="BATCHING_STARTED",
                summary=f"Demo plant simulator advanced {load.load_id} QUEUED -> BATCHING.",
                details={"batch_started_at": now},
                created_at=now,
            )
            transaction.set(self._doc("audit_events", evt.event_id), evt.model_dump())
            self._write_counters_tx(transaction, org_id, audit_seq, receipt_seq)
            return load.model_copy(update=updates)

        return _run(tx)
