"""Domain orchestration service for PourHold."""

from __future__ import annotations

from backend.app.auth import check_order_scope
from backend.app.config import Settings
from backend.app.models import (
    ActorContext,
    CallerSessionRecord,
    CaseStatus,
    CasesListResponse,
    ConfirmHoldRequest,
    ConfirmHoldResponse,
    CreateCallerSessionResponse,
    DemoBatchingRequest,
    DemoDeliveryRequest,
    DemoDeliveryResponse,
    DemoResetRequest,
    DispatcherActionResponse,
    LoadRecord,
    OrderDetailResponse,
    OrdersListResponse,
    OrderView,
    PourHoldError,
    PrepareHoldRequest,
    PrepareHoldResponse,
    ReceiptDetailResponse,
    ReleaseLoadRequest,
    RemindCaseRequest,
    RemindCaseResponse,
    RescheduleLoadRequest,
    TraceResponse,
)
from backend.app.repository import (
    StoreRepository,
    compute_payload_hash,
    new_id,
    utc_after_seconds_iso,
    utc_now_iso,
)
from backend.app.transcript_eval import evaluate_confirmation, evaluate_hold_request


class PourHoldService:
    """Enforces scoping, conservative confirmation, idempotency, and atomic transitions."""

    def __init__(self, store: StoreRepository, settings: Settings) -> None:
        self.store = store
        self.settings = settings

    # ---------- Read Endpoints ----------

    def list_orders(self, actor: ActorContext) -> OrdersListResponse:
        if actor.role == "caller":
            orders = self.store.list_orders(actor.org_id, site_name=actor.site_scope)
        elif actor.role == "dispatcher":
            orders = self.store.list_orders(actor.org_id, plant_id=actor.plant_scope)
        else:
            orders = self.store.list_orders(actor.org_id)
        return OrdersListResponse(
            orders=orders,
            actor=actor,
            server_time=utc_now_iso(),
        )

    def get_order_detail(self, actor: ActorContext, order_id: str) -> OrderDetailResponse:
        order = self.store.get_order(order_id)
        if not order:
            raise PourHoldError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")
        check_order_scope(actor, order)
        cases = self.store.list_cases(actor.org_id, order_id=order_id)
        open_cases = [c for c in cases if c.status in ("OPEN", "OVERDUE")]
        return OrderDetailResponse(
            order=order,
            open_cases=open_cases,
            server_time=utc_now_iso(),
        )

    def list_cases(
        self,
        actor: ActorContext,
        *,
        status: CaseStatus | None = None,
        order_id: str | None = None,
    ) -> CasesListResponse:
        if order_id:
            order = self.store.get_order(order_id)
            if not order:
                raise PourHoldError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")
            check_order_scope(actor, order)

        if actor.role == "caller":
            cases = self.store.list_cases(
                actor.org_id,
                site_name=actor.site_scope,
                status=status,
                order_id=order_id,
            )
        elif actor.role == "dispatcher":
            cases = self.store.list_cases(
                actor.org_id,
                plant_id=actor.plant_scope,
                status=status,
                order_id=order_id,
            )
        else:
            cases = self.store.list_cases(
                actor.org_id,
                status=status,
                order_id=order_id,
            )
        return CasesListResponse(cases=cases, server_time=utc_now_iso())

    def get_trace(self, actor: ActorContext, order_id: str) -> TraceResponse:
        order = self.store.get_order(order_id)
        if not order:
            raise PourHoldError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")
        check_order_scope(actor, order)
        return TraceResponse(
            order=order,
            proposals=self.store.list_proposals_for_order(order_id),
            receipts=self.store.list_receipts_for_order(order_id),
            cases=self.store.list_cases(actor.org_id, order_id=order_id),
            audit_events=self.store.list_audit_events_for_order(order_id),
            server_time=utc_now_iso(),
        )

    def get_receipt_detail(
        self, actor: ActorContext, operation_id_or_code: str
    ) -> ReceiptDetailResponse:
        receipt = self.store.get_receipt(operation_id_or_code)
        if not receipt:
            raise PourHoldError(
                404,
                "RECEIPT_NOT_FOUND",
                f"Receipt '{operation_id_or_code}' not found.",
            )
        order = self.store.get_order(receipt.order_id)
        if not order:
            raise PourHoldError(404, "ORDER_NOT_FOUND", f"Order '{receipt.order_id}' not found.")
        check_order_scope(actor, order)
        load = self.store.get_load(receipt.load_id)
        assert load is not None
        case = self.store.get_case(receipt.case_id) if receipt.case_id else None
        return ReceiptDetailResponse(
            receipt=receipt,
            order=order,
            load=load,
            case=case,
            server_time=utc_now_iso(),
        )

    # ---------- Caller Session & Voice Proposal Lifecycle ----------

    def create_caller_session(self, actor: ActorContext) -> CreateCallerSessionResponse:
        if actor.role != "caller":
            raise PourHoldError(403, "FORBIDDEN", "Only caller actors can start a caller voice session.")
        now = utc_now_iso()
        session = CallerSessionRecord(
            session_id=new_id("sess"),
            org_id=actor.org_id,
            actor_id=actor.actor_id,
            site_scope=actor.site_scope,
            voice_mode=self.settings.voice_mode,
            status="ACTIVE",
            active_proposal_id=None,
            revision=1,
            created_at=now,
            updated_at=now,
            expires_at=utc_after_seconds_iso(self.settings.session_ttl_seconds),
        )
        self.store.create_caller_session(session)
        return CreateCallerSessionResponse(ok=True, session=session)

    def invalidate_session_proposals(
        self,
        actor: ActorContext,
        session_id: str,
        *,
        reason: str,
        summary: str,
        mark_session_disconnected: bool = False,
    ) -> CallerSessionRecord | None:
        session = self.store.get_session(session_id)
        if not session:
            raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{session_id}' not found.")
        if session.actor_id != actor.actor_id or session.org_id != actor.org_id:
            raise PourHoldError(403, "FORBIDDEN_SESSION", "Cannot modify another actor's session.")
        return self.store.invalidate_session_proposals(
            session_id,
            reason=reason,
            actor_id=actor.actor_id,
            actor_role=actor.role,
            summary=summary,
            mark_session_disconnected=mark_session_disconnected,
        )

    def _resolve_target_order(
        self,
        actor: ActorContext,
        *,
        explicit_order_id: str | None,
        mention_order_id: str | None,
        mention_site: str | None,
    ) -> OrderView:
        if explicit_order_id and mention_order_id and explicit_order_id.upper() != mention_order_id.upper():
            raise PourHoldError(
                422,
                "ORDER_MISMATCH",
                f"Utterance mentioned '{mention_order_id}', but request specified '{explicit_order_id}'.",
            )

        target_order_id = (explicit_order_id or mention_order_id or "").upper() or None
        if target_order_id:
            order = self.store.get_order(target_order_id)
            if not order:
                raise PourHoldError(404, "ORDER_NOT_FOUND", f"Order '{target_order_id}' not found.")
            check_order_scope(actor, order)
            if mention_site and order.site_name.lower() != mention_site.lower():
                raise PourHoldError(422, "ORDER_MISMATCH", "The spoken site and order ID do not match.")
            return order

        if mention_site:
            if actor.site_scope and mention_site.lower() != actor.site_scope.lower():
                raise PourHoldError(
                    403,
                    "FORBIDDEN_SCOPE",
                    f"Caller '{actor.actor_id}' is scoped to '{actor.site_scope}', not '{mention_site}'.",
                    spoken_message=f"Aap sirf {actor.site_scope} ke orders manage kar sakte hain, {mention_site} nahi.",
                )
            candidates = self.store.list_orders(actor.org_id, site_name=mention_site)
        else:
            candidates = self.store.list_orders(actor.org_id, site_name=actor.site_scope)

        if not candidates:
            raise PourHoldError(
                404,
                "ORDER_NOT_FOUND",
                "No matching active order found in caller scope.",
                spoken_message="Aapke site scope mein koi active order nahi mila.",
            )
        if len(candidates) > 1:
            ids = [c.order_id for c in candidates]
            raise PourHoldError(
                409,
                "AMBIGUOUS_ORDER",
                f"Multiple eligible orders match site scope ({', '.join(ids)}). Specify the exact order ID.",
                spoken_message=(
                    f"{candidates[0].site_name} par ek se zyada active orders hain ({', '.join(ids)}). "
                    "Kripya exact order ID batayein."
                ),
                extra={"candidates": ids},
            )
        return candidates[0]

    def prepare_hold(
        self, actor: ActorContext, req: PrepareHoldRequest
    ) -> PrepareHoldResponse:
        if actor.role != "caller":
            raise PourHoldError(403, "FORBIDDEN", "Only caller actors can prepare a hold offer.")

        session = self.store.get_session(req.session_id)
        if not session:
            raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{req.session_id}' not found.")
        if session.actor_id != actor.actor_id or session.org_id != actor.org_id:
            raise PourHoldError(403, "FORBIDDEN_SESSION", "Session belongs to another actor.")

        try:
            return self._prepare_hold_for_session(actor, req)
        except PourHoldError as exc:
            if session.active_proposal_id and exc.code not in ("HOLD_NEGATED", "VAGUE_OR_NO_ACTION"):
                self.store.cancel_proposal_atomic(
                    session_id=req.session_id,
                    proposal_id=session.active_proposal_id,
                    actor_id=actor.actor_id,
                    reason_code=exc.code,
                    summary="A new hold request could not be resolved. The previous offer was cleared.",
                )
                exc.payload["proposal_invalidated"] = True
            raise

    def _prepare_hold_for_session(
        self, actor: ActorContext, req: PrepareHoldRequest
    ) -> PrepareHoldResponse:
        utterance = (req.utterance or "").strip()
        correction_detected = False
        superseded_phrase: str | None = None
        mention_order_id: str | None = None
        mention_site: str | None = None
        intent_seq: int | None = None
        intent_load_id: str | None = None
        intent_summary = ""

        if utterance:
            intent = evaluate_hold_request(utterance)
            mention_order_id = intent.order_id_mention
            mention_site = intent.site_mention
            intent_seq = intent.target_load_seq
            intent_load_id = intent.target_load_id_mention
            correction_detected = intent.correction_detected
            superseded_phrase = intent.superseded_phrase
            intent_summary = intent.normalized_summary

            if intent.status == "AMBIGUOUS_ORDER":
                raise PourHoldError(409, "AMBIGUOUS_ORDER", intent.reason_detail)

            if intent.status == "NEGATED":
                self.store.invalidate_session_proposals(
                    req.session_id,
                    reason="NEGATED",
                    actor_id=actor.actor_id,
                    actor_role=actor.role,
                    summary="Caller negated hold request; cleared any pending offer.",
                )
                raise PourHoldError(
                    422,
                    "HOLD_NEGATED",
                    intent.reason_detail,
                    spoken_message="Theek hai, koi load hold nahi kiya gaya hai.",
                    extra={"proposal_invalidated": True},
                )

            if intent.status == "VAGUE_OR_NO_ACTION":
                raise PourHoldError(
                    422,
                    "VAGUE_OR_NO_ACTION",
                    intent.reason_detail,
                    spoken_message="Kripya spasht batayein ki kaunsa load hold karna hai (jaise second load hold karo).",
                )

            if intent.status == "AMBIGUOUS_LOAD":
                heard_order = f"I heard order {mention_order_id}. " if mention_order_id else ""
                raise PourHoldError(
                    422,
                    "AMBIGUOUS_LOAD",
                    intent.reason_detail,
                    spoken_message=heard_order + "Kaunsa load hold karna hai — Load 1 ya Load 2? Kripya number batayein.",
                )

            if intent.status == "MULTIPLE_LOADS_UNCORRECTED":
                raise PourHoldError(
                    422,
                    "AMBIGUOUS_LOAD",
                    intent.reason_detail,
                    spoken_message="Dono loads ek saath hold nahi kar sakte; kripya batayein Load 1 ya Load 2?",
                )

        elif req.order_id is None and req.load_id is None and req.load_seq is None:
            raise PourHoldError(
                422,
                "MISSING_REQUEST_INTENT",
                "Either utterance or explicit order_id + load_id/load_seq must be provided.",
            )

        order = self._resolve_target_order(
            actor,
            explicit_order_id=req.order_id,
            mention_order_id=mention_order_id,
            mention_site=mention_site,
        )

        # Resolve target load inside order
        target_load: LoadRecord | None = None
        if req.load_id:
            for item in order.loads:
                if item.load_id.upper() == req.load_id.upper():
                    target_load = item
                    break
            if not target_load:
                raise PourHoldError(
                    404,
                    "LOAD_NOT_FOUND",
                    f"Load '{req.load_id}' not found on order '{order.order_id}'.",
                )
            if req.load_seq is not None and target_load.load_seq != req.load_seq:
                raise PourHoldError(422, "LOAD_MISMATCH", "load_seq does not match load_id.")
            if intent_seq is not None and target_load.load_seq != intent_seq:
                raise PourHoldError(422, "LOAD_MISMATCH", "Utterance load selection conflicts with load_id.")
        else:
            seq = req.load_seq if req.load_seq is not None else intent_seq
            if seq is None and intent_load_id:
                for item in order.loads:
                    if item.load_id.upper() == intent_load_id.upper():
                        target_load = item
                        break
            elif seq is not None:
                if req.load_seq is not None and intent_seq is not None and req.load_seq != intent_seq:
                    raise PourHoldError(422, "LOAD_MISMATCH", "Utterance load selection conflicts with load_seq.")
                for item in order.loads:
                    if item.load_seq == seq:
                        target_load = item
                        break
            if not target_load:
                raise PourHoldError(
                    404,
                    "LOAD_NOT_FOUND",
                    f"Target load not found on order '{order.order_id}'.",
                )

        if intent_load_id and target_load.load_id.upper() != intent_load_id:
            raise PourHoldError(422, "LOAD_MISMATCH", "The spoken load ID conflicts with the selected load.")

        if not intent_summary:
            intent_summary = f"Hold Load {target_load.load_seq} ({target_load.load_id}) on {order.order_id}"

        first_load = next((item for item in order.loads if item.load_seq == 1), None)
        if (
            target_load.load_seq == 2
            and first_load is not None
            and first_load.status == "IN_TRANSIT"
        ):
            readback = (
                f"{order.order_id} ka second load ({target_load.load_id}, "
                f"{target_load.volume_m3:g} m3 {target_load.mix_grade}) hold karun? "
                f"First truck ({first_load.load_id}) en route rahega."
            )
        else:
            readback = (
                f"{order.order_id} ka Load {target_load.load_seq} ({target_load.load_id}, "
                f"{target_load.volume_m3:g} m3 {target_load.mix_grade}) hold karun?"
            )

        try:
            proposal, updated_order, load = self.store.prepare_hold_atomic(
                session_id=req.session_id,
                actor_id=actor.actor_id,
                org_id=actor.org_id,
                order_id=order.order_id,
                load_id=target_load.load_id,
                load_seq=target_load.load_seq,
                canonical_readback=readback,
                intent_summary=intent_summary,
                caller_utterance=utterance or intent_summary,
                correction_detected=correction_detected,
                superseded_phrase=superseded_phrase,
                proposal_ttl_seconds=self.settings.proposal_ttl_seconds,
            )
        except PourHoldError as exc:
            exc.payload.update(
                target_order_id=order.order_id, target_load_id=target_load.load_id,
                correction_detected=correction_detected,
            )
            raise

        return PrepareHoldResponse(
            ok=True,
            status="PROPOSAL_READY",
            proposal=proposal,
            order=updated_order,
            load=load,
            needs_clarification=False,
            spoken_message=readback,
        )

    def confirm_hold(
        self, actor: ActorContext, req: ConfirmHoldRequest
    ) -> ConfirmHoldResponse:
        if actor.role != "caller":
            raise PourHoldError(403, "FORBIDDEN", "Only caller actors can confirm a hold offer.")

        payload_hash = compute_payload_hash(
            {
                "session_id": req.session_id,
                "proposal_id": req.proposal_id,
                "revision": req.revision,
                "order_id": req.order_id,
                "load_id": req.load_id,
                "explicit_confirm": req.explicit_confirm,
                "transcript": (req.transcript or "").strip(),
            }
        )

        # 1. Check existing idempotency receipt BEFORE transcript rejection so lost-ACK replays always agree
        existing = self.store.get_receipt(req.operation_id)
        if existing is not None and existing.operation_id == req.operation_id:
            if existing.actor_id != actor.actor_id or existing.org_id != actor.org_id:
                raise PourHoldError(403, "FORBIDDEN", "Operation ID belongs to another actor.")
            if existing.payload_hash != payload_hash:
                raise PourHoldError(
                    409,
                    "IDEMPOTENCY_MISMATCH",
                    f"Operation ID '{req.operation_id}' was already used with a different payload.",
                )
            replay = self.store.confirm_hold_atomic(
                session_id=req.session_id,
                proposal_id=req.proposal_id,
                revision=req.revision,
                operation_id=req.operation_id,
                actor_id=actor.actor_id,
                org_id=actor.org_id,
                payload_hash=payload_hash,
                requested_order_id=req.order_id,
                requested_load_id=req.load_id,
                confirmation_note="idempotent replay",
            )
            if replay.outcome == "REJECTED":
                raise PourHoldError(
                    409,
                    replay.reason_code,
                    replay.spoken_message,
                    spoken_message=replay.spoken_message,
                    extra=replay.model_dump(),
                )
            return replay

        # 2. Verify session/proposal ownership and evaluate conservative confirmation
        proposal = self.store.get_proposal(req.proposal_id)
        if not proposal:
            raise PourHoldError(404, "PROPOSAL_NOT_FOUND", f"Proposal '{req.proposal_id}' not found.")
        session = self.store.get_session(req.session_id)
        if not session:
            raise PourHoldError(404, "SESSION_NOT_FOUND", f"Session '{req.session_id}' not found.")
        if (
            proposal.actor_id != actor.actor_id
            or proposal.org_id != actor.org_id
            or proposal.session_id != req.session_id
            or session.actor_id != actor.actor_id
        ):
            raise PourHoldError(403, "FORBIDDEN_SESSION", "Session/proposal belongs to another actor.")

        # If proposal is ALREADY stale/superseded/expired, let atomic handler record STALE_PROPOSAL cleanly
        if (
            proposal.status == "PENDING_CONFIRM"
            and proposal.revision == req.revision
            and session.active_proposal_id == proposal.proposal_id
            and session.revision == req.revision
        ):
            eval_res = evaluate_confirmation(
                req.transcript,
                explicit_confirm=req.explicit_confirm,
                target_order_id=proposal.order_id,
                target_load_seq=proposal.load_seq,
                target_site=session.site_scope,
            )
            if not eval_res.confirmed:
                if eval_res.reason_code == "NEGATED_CONFIRMATION":
                    self.store.cancel_proposal_atomic(
                        session_id=req.session_id,
                        proposal_id=req.proposal_id,
                        actor_id=actor.actor_id,
                        reason_code=eval_res.reason_code,
                        summary=f"Caller declined confirmation: {(req.transcript or '').strip()}",
                    )
                else:
                    self.store.record_audit_event(
                        org_id=proposal.org_id,
                        order_id=proposal.order_id,
                        load_id=proposal.load_id,
                        session_id=req.session_id,
                        proposal_id=req.proposal_id,
                        operation_id=req.operation_id,
                        actor_id=actor.actor_id,
                        actor_role=actor.role,
                        event_type="CONFIRMATION_REJECTED",
                        summary=f"Conservative evaluator refused confirmation ({eval_res.reason_code}).",
                        details={"transcript": req.transcript, "reason_code": eval_res.reason_code},
                    )
                raise PourHoldError(
                    422,
                    "NOT_CONFIRMED",
                    eval_res.message,
                    spoken_message=(
                        "Theek hai, hold cancel kar diya hai; load QUEUED rahega."
                        if eval_res.reason_code == "NEGATED_CONFIRMATION"
                        else "Spasht haan/confirm nahi mila. Load ka number bhi batayein, jaise 'Haan, sirf second'."
                    ),
                    extra={
                        "eval_reason_code": eval_res.reason_code,
                        "proposal_invalidated": eval_res.reason_code == "NEGATED_CONFIRMATION",
                        "target_order_id": proposal.order_id,
                        "target_load_id": proposal.load_id,
                    },
                )

        if req.operation_id != proposal.operation_id:
            raise PourHoldError(422, "OPERATION_MISMATCH", "The operation ID does not match this offer.")

        confirmation_note = (
            "Explicit UI confirmation"
            if req.explicit_confirm and not (req.transcript or "").strip()
            else (req.transcript or "").strip()
        )
        res = self.store.confirm_hold_atomic(
            session_id=req.session_id,
            proposal_id=req.proposal_id,
            revision=req.revision,
            operation_id=req.operation_id,
            actor_id=actor.actor_id,
            org_id=actor.org_id,
            payload_hash=payload_hash,
            requested_order_id=req.order_id,
            requested_load_id=req.load_id,
            confirmation_note=confirmation_note,
        )
        if res.outcome == "REJECTED":
            raise PourHoldError(
                409,
                res.reason_code,
                res.spoken_message,
                spoken_message=res.spoken_message,
                extra=res.model_dump(),
            )
        return res

    # ---------- Dispatcher Workflows ----------

    def dispatcher_release(
        self, actor: ActorContext, load_id: str, req: ReleaseLoadRequest
    ) -> DispatcherActionResponse:
        if actor.role != "dispatcher":
            raise PourHoldError(403, "FORBIDDEN", "Only dispatchers can release held loads.")
        op_id = req.operation_id or new_id("op")
        payload_hash = compute_payload_hash(
            {
                "action": "RELEASE_LOAD",
                "load_id": load_id,
                "expected_version": req.expected_version,
                "reason": req.reason or "",
            }
        )
        return self.store.dispatcher_release_atomic(
            load_id=load_id,
            actor_id=actor.actor_id,
            org_id=actor.org_id,
            plant_scope=actor.plant_scope,
            expected_version=req.expected_version,
            reason=req.reason,
            operation_id=op_id,
            payload_hash=payload_hash,
        )

    def dispatcher_reschedule(
        self, actor: ActorContext, load_id: str, req: RescheduleLoadRequest
    ) -> DispatcherActionResponse:
        if actor.role != "dispatcher":
            raise PourHoldError(403, "FORBIDDEN", "Only dispatchers can reschedule loads.")
        new_window = (req.new_scheduled_window or req.scheduled_window or "").strip()
        if not new_window:
            raise PourHoldError(
                422,
                "MISSING_SCHEDULE_WINDOW",
                "new_scheduled_window is required to reschedule a load.",
            )
        op_id = req.operation_id or new_id("op")
        payload_hash = compute_payload_hash(
            {
                "action": "RESCHEDULE_LOAD",
                "load_id": load_id,
                "expected_version": req.expected_version,
                "new_scheduled_window": new_window,
                "keep_held": req.keep_held,
                "reason": req.reason or "",
            }
        )
        return self.store.dispatcher_reschedule_atomic(
            load_id=load_id,
            actor_id=actor.actor_id,
            org_id=actor.org_id,
            plant_scope=actor.plant_scope,
            expected_version=req.expected_version,
            new_scheduled_window=new_window,
            reason=req.reason,
            keep_held=req.keep_held,
            operation_id=op_id,
            payload_hash=payload_hash,
        )

    def dispatcher_remind_case(
        self, actor: ActorContext, case_id: str, req: RemindCaseRequest
    ) -> RemindCaseResponse:
        if actor.role != "dispatcher":
            raise PourHoldError(403, "FORBIDDEN", "Only dispatchers can mark case reminders.")
        return self.store.dispatcher_remind_case_atomic(
            case_id=case_id,
            actor_id=actor.actor_id,
            org_id=actor.org_id,
            plant_scope=actor.plant_scope,
            note=req.note,
        )

    # ---------- Demo Simulator Controls ----------

    def _ensure_demo_enabled(self, actor: ActorContext, *, allow_hosted: bool = False) -> None:
        local_demo = self.settings.demo_simulator_enabled and self.settings.store_mode == "sqlite"
        if not local_demo and not (allow_hosted and self.settings.hosted_demo_enabled):
            raise PourHoldError(
                403,
                "DEMO_SIMULATOR_DISABLED",
                "Demo simulator controls are disabled in this runtime configuration.",
            )
        if actor.role != "dispatcher" or actor.org_id != "demo-rmc" or actor.plant_scope != "PLANT-01":
            raise PourHoldError(
                403,
                "FORBIDDEN",
                "Only dispatcher actors can operate demo simulator controls.",
            )

    def demo_advance_batching(
        self, actor: ActorContext, load_id: str, req: DemoBatchingRequest
    ) -> LoadRecord:
        self._ensure_demo_enabled(actor)
        return self.store.demo_advance_batching_atomic(
            load_id=load_id,
            actor_id=actor.actor_id,
            org_id=actor.org_id,
            plant_scope=actor.plant_scope,
            expected_version=req.expected_version,
        )

    def demo_reset(self, actor: ActorContext, req: DemoResetRequest) -> OrdersListResponse:
        self._ensure_demo_enabled(actor)
        self.store.seed_fixture(mode=req.mode, force=True)
        return self.list_orders(actor)

    def demo_delivery_event(
        self, actor: ActorContext, load_id: str, request: DemoDeliveryRequest,
    ) -> DemoDeliveryResponse:
        self._ensure_demo_enabled(actor, allow_hosted=True)
        return self.store.demo_delivery_event_atomic(
            load_id=load_id, actor_id=actor.actor_id, org_id=actor.org_id, plant_scope=actor.plant_scope,
            request=request,
        )
