"""Pydantic models, domain exceptions, and API contracts for PourHold."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

LoadStatus = Literal[
    "QUEUED",
    "BATCHING",
    "LOADED",
    "DISPATCH_AUTHORIZED",
    "IN_TRANSIT",
    "AT_SITE",
    "DISCHARGING",
    "HELD",
    "DELIVERED",
    "CANCELLED",
]
Role = Literal["caller", "dispatcher", "enterprise"]
ProposalStatus = Literal[
    "PENDING_CONFIRM",
    "CONFIRMED",
    "REJECTED",
    "SUPERSEDED",
    "EXPIRED",
    "CANCELLED",
]
CaseStatus = Literal["OPEN", "OVERDUE", "RESOLVED"]
CaseType = Literal["HOLD_REVIEW", "BATCHING_EXCEPTION", "CONFLICT_ESCALATION"]
ReceiptOutcome = Literal["COMMITTED", "REJECTED"]
FixtureMode = Literal["standard", "ambiguous", "expanded"]
DemoDeliveryAction = Literal[
    "ASSIGN_TRUCK", "START_BATCH", "RECORD_LOADED", "AUTHORIZE_DISPATCH", "RECORD_DEPARTURE",
    "RECORD_ARRIVAL", "START_DISCHARGE", "RECORD_DELIVERY",
]


class PourHoldError(Exception):
    """Structured domain/API error rendered consistently as top-level JSON."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        spoken_message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.spoken_message = spoken_message or message
        self.payload: dict[str, Any] = {
            "ok": False,
            "code": code,
            "reason_code": code,
            "message": message,
            "spoken_message": self.spoken_message,
        }
        if extra:
            self.payload.update(extra)


class ActorContext(BaseModel):
    """Server-derived actor identity and scope from Bearer token."""

    model_config = ConfigDict(frozen=True)

    actor_id: str
    role: Role
    org_id: str
    site_scope: str | None = None
    plant_scope: str | None = None

    @property
    def can_mutate_voice(self) -> bool:
        return self.role == "caller"

    @property
    def can_dispatch(self) -> bool:
        return self.role == "dispatcher"

    @property
    def can_demo(self) -> bool:
        return self.role == "dispatcher"


class OrganizationRecord(BaseModel):
    org_id: str
    name: str
    plant_id: str
    plant_name: str
    created_at: str


class LoadRecord(BaseModel):
    load_id: str
    order_id: str
    org_id: str
    plant_id: str
    load_seq: int
    volume_m3: float
    mix_grade: str
    status: LoadStatus
    batch_started_at: str | None = None
    held_at: str | None = None
    held_by: str | None = None
    hold_reason: str | None = None
    scheduled_window: str | None = None
    truck_id: str | None = None
    delivery_ticket_id: str | None = None
    version: int
    updated_at: str


class OrderRecord(BaseModel):
    order_id: str
    org_id: str
    plant_id: str
    site_name: str
    site_code: str
    mix_grade: str
    total_volume_m3: float
    customer_name: str
    status: str
    created_at: str
    updated_at: str


class OrderView(OrderRecord):
    loads: list[LoadRecord] = Field(default_factory=list)


class CallerSessionRecord(BaseModel):
    session_id: str
    org_id: str
    actor_id: str
    site_scope: str | None = None
    voice_mode: Literal["simulated", "gemini"]
    status: Literal["ACTIVE", "CLOSED", "DISCONNECTED"]
    active_proposal_id: str | None = None
    revision: int
    created_at: str
    updated_at: str
    expires_at: str


class ActionProposalRecord(BaseModel):
    proposal_id: str
    session_id: str
    org_id: str
    actor_id: str
    order_id: str
    load_id: str
    load_seq: int
    action_type: Literal["HOLD_LOAD"] = "HOLD_LOAD"
    revision: int
    expected_version: int
    operation_id: str
    canonical_readback: str
    intent_summary: str
    caller_utterance: str
    correction_detected: bool = False
    superseded_phrase: str | None = None
    status: ProposalStatus
    invalidation_reason: str | None = None
    payload_hash: str
    created_at: str
    expires_at: str
    resolved_at: str | None = None


class OperationReceiptRecord(BaseModel):
    operation_id: str
    receipt_code: str
    org_id: str
    actor_id: str
    session_id: str | None = None
    proposal_id: str | None = None
    order_id: str
    load_id: str
    action_type: Literal["HOLD_LOAD", "RELEASE_LOAD", "RESCHEDULE_LOAD", "REMIND_CASE"]
    payload_hash: str
    outcome: ReceiptOutcome
    reason_code: str
    sub_reason: str | None = None
    message: str
    before_status: str | None = None
    after_status: str | None = None
    load_version_before: int | None = None
    load_version_after: int | None = None
    case_id: str | None = None
    created_at: str


class AuditEventRecord(BaseModel):
    event_id: str
    seq: int
    org_id: str
    order_id: str
    load_id: str | None = None
    session_id: str | None = None
    proposal_id: str | None = None
    operation_id: str | None = None
    actor_id: str
    actor_role: str
    event_type: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class DemoDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: DemoDeliveryAction
    expected_version: int = Field(strict=True, gt=0)
    expected_updated_at: str = Field(min_length=1, max_length=64)
    operation_id: str = Field(min_length=8, max_length=100)
    truck_id: str | None = Field(default=None, pattern=r"^SIM-TRK-0[1-3]$")


class DemoDeliveryResponse(BaseModel):
    load: LoadRecord
    event: AuditEventRecord
    idempotent_replay: bool = False


class ReviewCaseRecord(BaseModel):
    case_id: str
    org_id: str
    plant_id: str
    order_id: str
    load_id: str
    case_type: CaseType
    status: CaseStatus
    priority: Literal["HIGH", "URGENT"]
    reason_code: str
    summary: str
    operation_id: str | None = None
    receipt_code: str | None = None
    reminder_count: int = 0
    last_reminded_at: str | None = None
    overdue_at: str | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None
    created_at: str
    updated_at: str


# ---------- Request / Response DTOs ----------


class HealthResponse(BaseModel):
    dispatch_shadow_source: str | None = None
    voice_fixture: bool = False
    status: Literal["ok"] = "ok"
    voice_mode: Literal["simulated", "gemini"]
    store_mode: Literal["sqlite", "firestore"]
    demo_simulator_enabled: bool
    hosted_demo_enabled: bool = False
    public_demo_enabled: bool = False
    dispatcher_assistant_enabled: bool = False
    gemini_configured: bool
    firestore_configured: bool
    enterprise_configured: bool
    server_time: str


class DispatcherReviewSummary(BaseModel):
    order_id: str
    summary: str


class DemoTokenRequest(BaseModel):
    persona: Literal["caller_tower_b", "dispatcher_plant_01"]


class DemoTokenResponse(BaseModel):
    token: str
    actor_id: str
    role: Role
    org_id: str
    site_scope: str | None = None
    plant_scope: str | None = None


class CreateCallerSessionRequest(BaseModel):
    metadata: dict[str, str] = Field(default_factory=dict)


class CreateCallerSessionResponse(BaseModel):
    ok: bool = True
    session: CallerSessionRecord


class PrepareHoldRequest(BaseModel):
    session_id: str = Field(min_length=1)
    utterance: str | None = None
    order_id: str | None = None
    load_id: str | None = None
    load_seq: int | None = Field(default=None, strict=True, gt=0)


class PrepareHoldResponse(BaseModel):
    ok: bool = True
    status: Literal["PROPOSAL_READY"] = "PROPOSAL_READY"
    proposal: ActionProposalRecord
    order: OrderView
    load: LoadRecord
    needs_clarification: bool = False
    spoken_message: str


class ConfirmHoldRequest(BaseModel):
    session_id: str = Field(min_length=1)
    proposal_id: str = Field(min_length=1)
    revision: int = Field(strict=True, gt=0)
    operation_id: str = Field(min_length=1)
    transcript: str | None = None
    explicit_confirm: bool = Field(default=False, strict=True)
    order_id: str | None = None
    load_id: str | None = None


class ConfirmHoldResponse(BaseModel):
    ok: bool
    outcome: ReceiptOutcome
    reason_code: str
    idempotent_replay: bool = False
    receipt: OperationReceiptRecord
    load: LoadRecord
    order: OrderView
    case: ReviewCaseRecord | None = None
    spoken_message: str


class ReleaseLoadRequest(BaseModel):
    expected_version: int
    reason: str | None = None
    operation_id: str | None = None


class RescheduleLoadRequest(BaseModel):
    expected_version: int
    new_scheduled_window: str | None = None
    scheduled_window: str | None = None
    reason: str | None = None
    keep_held: bool = False
    operation_id: str | None = None


class DispatcherActionResponse(BaseModel):
    ok: bool = True
    receipt: OperationReceiptRecord
    load: LoadRecord
    case: ReviewCaseRecord | None = None


class RemindCaseRequest(BaseModel):
    note: str | None = None


class RemindCaseResponse(BaseModel):
    ok: bool = True
    receipt: OperationReceiptRecord
    case: ReviewCaseRecord
    load: LoadRecord


class DemoBatchingRequest(BaseModel):
    expected_version: int | None = None


class DemoResetRequest(BaseModel):
    mode: FixtureMode = "standard"


class OrdersListResponse(BaseModel):
    orders: list[OrderView]
    actor: ActorContext
    server_time: str


class OrderDetailResponse(BaseModel):
    order: OrderView
    open_cases: list[ReviewCaseRecord]
    server_time: str


class CasesListResponse(BaseModel):
    cases: list[ReviewCaseRecord]
    server_time: str


class TraceResponse(BaseModel):
    order: OrderView
    proposals: list[ActionProposalRecord]
    receipts: list[OperationReceiptRecord]
    cases: list[ReviewCaseRecord]
    audit_events: list[AuditEventRecord]
    server_time: str


class ReceiptDetailResponse(BaseModel):
    receipt: OperationReceiptRecord
    order: OrderView
    load: LoadRecord
    case: ReviewCaseRecord | None = None
    server_time: str
