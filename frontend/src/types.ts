export type LoadStatus =
  | "QUEUED"
  | "BATCHING"
  | "LOADED"
  | "DISPATCH_AUTHORIZED"
  | "IN_TRANSIT"
  | "AT_SITE"
  | "DISCHARGING"
  | "HELD"
  | "DELIVERED"
  | "CANCELLED";

export type Role = "caller" | "dispatcher" | "enterprise";

export type ProposalStatus =
  | "PENDING_CONFIRM"
  | "CONFIRMED"
  | "REJECTED"
  | "SUPERSEDED"
  | "EXPIRED"
  | "CANCELLED";

export type CaseStatus = "OPEN" | "OVERDUE" | "RESOLVED";
export type CaseType = "HOLD_REVIEW" | "BATCHING_EXCEPTION" | "CONFLICT_ESCALATION";
export type ReceiptOutcome = "COMMITTED" | "REJECTED";
export type FixtureMode = "standard" | "ambiguous" | "expanded";
export type VoiceMode = "simulated" | "gemini";
export type StoreMode = "sqlite" | "firestore";
export type DemoPersona = "caller_tower_b" | "dispatcher_plant_01";

export interface ActorContext {
  actor_id: string;
  role: Role;
  org_id: string;
  site_scope: string | null;
  plant_scope: string | null;
}

export interface LoadRecord {
  load_id: string;
  order_id: string;
  org_id: string;
  plant_id: string;
  load_seq: number;
  volume_m3: number;
  mix_grade: string;
  status: LoadStatus;
  batch_started_at: string | null;
  held_at: string | null;
  held_by: string | null;
  hold_reason: string | null;
  scheduled_window: string | null;
  truck_id: string | null;
  delivery_ticket_id: string | null;
  version: number;
  updated_at: string;
}

export type DemoDeliveryAction = "ASSIGN_TRUCK" | "START_BATCH" | "RECORD_LOADED" | "AUTHORIZE_DISPATCH" |
  "RECORD_DEPARTURE" | "RECORD_ARRIVAL" | "START_DISCHARGE" | "RECORD_DELIVERY";

export interface DemoDeliveryRequest {
  action: DemoDeliveryAction;
  expected_version: number;
  expected_updated_at: string;
  operation_id: string;
  truck_id?: string;
}

export interface DemoDeliveryResponse {
  load: LoadRecord;
  event: AuditEventRecord;
  idempotent_replay: boolean;
}

export interface OrderRecord {
  order_id: string;
  org_id: string;
  plant_id: string;
  site_name: string;
  site_code: string;
  mix_grade: string;
  total_volume_m3: number;
  customer_name: string;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface OrderView extends OrderRecord {
  loads: LoadRecord[];
}

export interface CallerSessionRecord {
  session_id: string;
  org_id: string;
  actor_id: string;
  site_scope: string | null;
  voice_mode: VoiceMode;
  status: "ACTIVE" | "CLOSED" | "DISCONNECTED";
  active_proposal_id: string | null;
  revision: number;
  created_at: string;
  updated_at: string;
  expires_at: string;
}

export interface ActionProposalRecord {
  proposal_id: string;
  session_id: string;
  org_id: string;
  actor_id: string;
  order_id: string;
  load_id: string;
  load_seq: number;
  action_type: "HOLD_LOAD";
  revision: number;
  expected_version: number;
  operation_id: string;
  canonical_readback: string;
  intent_summary: string;
  caller_utterance: string;
  correction_detected: boolean;
  superseded_phrase: string | null;
  status: ProposalStatus;
  invalidation_reason: string | null;
  payload_hash: string;
  created_at: string;
  expires_at: string;
  resolved_at: string | null;
}

export interface OperationReceiptRecord {
  operation_id: string;
  receipt_code: string;
  org_id: string;
  actor_id: string;
  session_id: string | null;
  proposal_id: string | null;
  order_id: string;
  load_id: string;
  action_type: "HOLD_LOAD" | "RELEASE_LOAD" | "RESCHEDULE_LOAD" | "REMIND_CASE";
  payload_hash: string;
  outcome: ReceiptOutcome;
  reason_code: string;
  sub_reason: string | null;
  message: string;
  before_status: string | null;
  after_status: string | null;
  load_version_before: number | null;
  load_version_after: number | null;
  case_id: string | null;
  created_at: string;
}

export interface AuditEventRecord {
  event_id: string;
  seq: number;
  org_id: string;
  order_id: string;
  load_id: string | null;
  session_id: string | null;
  proposal_id: string | null;
  operation_id: string | null;
  actor_id: string;
  actor_role: string;
  event_type: string;
  summary: string;
  details: Record<string, unknown>;
  created_at: string;
}

export interface ReviewCaseRecord {
  case_id: string;
  org_id: string;
  plant_id: string;
  order_id: string;
  load_id: string;
  case_type: CaseType;
  status: CaseStatus;
  priority: "HIGH" | "URGENT";
  reason_code: string;
  summary: string;
  operation_id: string | null;
  receipt_code: string | null;
  reminder_count: number;
  last_reminded_at: string | null;
  overdue_at: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
  resolution_note: string | null;
  created_at: string;
  updated_at: string;
}

export interface HealthResponse {
  status: "ok";
  voice_mode: VoiceMode;
  store_mode: StoreMode;
  demo_simulator_enabled: boolean;
  hosted_demo_enabled: boolean;
  public_demo_enabled: boolean;
  dispatcher_assistant_enabled: boolean;
  gemini_configured: boolean;
  firestore_configured: boolean;
  enterprise_configured: boolean;
  server_time: string;
  dispatch_shadow_source?: "contract_fixture" | "vendor_sandbox" | "plant_shadow" | null;
  voice_fixture?: boolean;
}

export interface ShadowReview {
  operation_id: string;
  external_order_id: string;
  external_load_id: string;
  decision: string;
  reconciliation_status?: "OBSERVED" | "HOLD_STATUS_UNKNOWN" | null;
  last_observation: {
    status: string;
    version: string;
    observed_at: string;
    provider_reference: string | null;
  } | null;
}

export interface DemoTokenResponse extends ActorContext {
  token: string;
}

export interface OrdersListResponse {
  orders: OrderView[];
  actor: ActorContext;
  server_time: string;
}

export interface OrderDetailResponse {
  order: OrderView;
  open_cases: ReviewCaseRecord[];
  server_time: string;
}

export interface CasesListResponse {
  cases: ReviewCaseRecord[];
  server_time: string;
}

export interface TraceResponse {
  order: OrderView;
  proposals: ActionProposalRecord[];
  receipts: OperationReceiptRecord[];
  cases: ReviewCaseRecord[];
  audit_events: AuditEventRecord[];
  server_time: string;
}

export interface ReceiptDetailResponse {
  receipt: OperationReceiptRecord;
  order: OrderView;
  load: LoadRecord;
  case: ReviewCaseRecord | null;
  server_time: string;
}

export interface DispatcherActionResponse {
  ok: boolean;
  receipt: OperationReceiptRecord;
  load: LoadRecord;
  case: ReviewCaseRecord | null;
}

export interface RemindCaseResponse {
  ok: boolean;
  receipt: OperationReceiptRecord;
  case: ReviewCaseRecord;
  load: LoadRecord;
}

export interface ApiErrorPayload {
  ok: false;
  code: string;
  reason_code: string;
  message: string;
  spoken_message?: string;
  candidates?: string[];
  outcome?: ReceiptOutcome;
  receipt?: OperationReceiptRecord;
  load?: LoadRecord;
  order?: OrderView;
  case?: ReviewCaseRecord | null;
  eval_reason_code?: string;
}

export interface WsTiming {
  e2e_first_audio_ms?: number | null;
  confirm_to_commit_ms?: number | null;
  simulated?: boolean;
}

export type WsServerEvent =
  | {
      type: "session_ready";
      session: CallerSessionRecord | null;
      voice_mode: VoiceMode;
      sample_rate_in: number;
      sample_rate_out: number;
      orders: OrderView[];
    }
  | {
      type: "partial_transcript";
      speaker?: string;
      text: string;
    }
  | {
      type: "final_transcript";
      speaker?: string;
      text: string;
    }
  | {
      type: "assistant_transcript";
      text: string;
      order?: OrderView;
    }
  | {
      type: "proposal_ready";
      ok: boolean;
      status: "PROPOSAL_READY";
      proposal: ActionProposalRecord;
      order: OrderView;
      load: LoadRecord;
      needs_clarification: boolean;
      spoken_message: string;
      timing?: WsTiming;
    }
  | {
      type: "hold_confirmation_pending";
      operation_id: string;
      session_id: string;
      order_id: string;
      proposal_id: string;
    }
  | {
      type: "hold_outcome";
      ok: boolean;
      outcome?: ReceiptOutcome;
      code?: string;
      reason_code: string;
      message?: string;
      idempotent_replay?: boolean;
      receipt?: OperationReceiptRecord;
      load?: LoadRecord;
      order?: OrderView;
      case?: ReviewCaseRecord | null;
      spoken_message: string;
      timing?: WsTiming;
    }
  | {
      type: "proposal_invalidated";
      reason: string;
      session: CallerSessionRecord | null;
      message: string;
    }
  | {
      type: "clarification_or_refusal";
      proposal_invalidated?: boolean;
      ok: false;
      code: string;
      reason_code: string;
      message: string;
      spoken_message: string;
      candidates?: string[];
      eval_reason_code?: string;
      timing?: WsTiming;
    }
  | {
      type: "audio_chunk";
      pcm_b64: string;
      sample_rate: number;
    }
  | {
      type: "audio_flush";
      reason: string;
    }
  | {
      type: "assistant_turn_complete";
    }
  | {
      type: "assistant_prompt";
      text: string;
    }
  | {
      type: "latency_metric";
      e2e_first_audio_ms: number | null;
      confirm_to_commit_ms: number | null;
      simulated: boolean;
    }
  | {
      type: "pong";
    }
  | {
      type: "error";
      code: string;
      message: string;
    };
