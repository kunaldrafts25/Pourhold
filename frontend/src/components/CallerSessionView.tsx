import { FormEvent, useState } from "react";
import type { WsConnectionStatus } from "../api/voiceSocket";
import type {
  ActionProposalRecord,
  ActorContext,
  CallerSessionRecord,
  HealthResponse,
  OperationReceiptRecord,
  OrderView,
  ReviewCaseRecord,
} from "../types";
import { formatUtcTimestamp, StatusPill } from "./StatusPill";

export interface CallerOutcomeState {
  ok: boolean;
  outcome?: string;
  reasonCode: string;
  receipt?: OperationReceiptRecord;
  caseRecord?: ReviewCaseRecord | null;
  spokenMessage: string;
  idempotentReplay?: boolean;
}

export interface CallerLatencyState {
  e2eFirstAudioMs: number | null;
  confirmToCommitMs: number | null;
  simulated: boolean;
}

interface CallerSessionViewProps {
  health: HealthResponse;
  actor: ActorContext | null;
  wsStatus: WsConnectionStatus;
  wsDetail: string | null;
  session: CallerSessionRecord | null;
  orders: OrderView[];
  selectedOrderId: string;
  partialTranscript: string;
  finalTranscript: string;
  assistantTranscript: string;
  activeProposal: ActionProposalRecord | null;
  invalidationNotice: string | null;
  clarificationNotice: string | null;
  latestOutcome: CallerOutcomeState | null;
  outcomeNotice: string | null;
  onCheckReceipt: () => void;
  telemetry: CallerLatencyState;
  micActive: boolean;
  micError: string | null;
  onStartMic: () => void;
  onStopMic: () => void;
  onReconnect: () => void;
  onSendTextTurn: (text: string) => void;
  onSendPartial: (text: string) => void;
  onBargeIn: () => void;
  onExplicitConfirm: (proposal: ActionProposalRecord) => void;
  onRefreshOrders: () => void;
  onSwitchToCallerDemo: () => void;
}

const QUICK_HINGLISH_TURNS = [
  {
    id: "corrected-hold",
    label: "Corrected hold",
    text: "Tower B ka pour delay hai. Dono load rok do — nahi, first truck aa raha hai. Sirf second load hold karo.",
  },
  {
    id: "confirm-second",
    label: "Confirm load 2",
    text: "Haan, sirf second.",
  },
  {
    id: "ambiguous-load",
    label: "Ambiguous request",
    text: "Load hold karo.",
  },
  {
    id: "vague-confirm",
    label: "Vague confirmation",
    text: "Haan dekh lenge.",
  },
  {
    id: "negate-hold",
    label: "Decline hold",
    text: "Nahi, mat hold karo.",
  },
];

export function CallerSessionView({
  health,
  actor,
  wsStatus,
  wsDetail,
  session,
  orders,
  selectedOrderId,
  partialTranscript,
  finalTranscript,
  assistantTranscript,
  activeProposal,
  invalidationNotice,
  clarificationNotice,
  latestOutcome,
  outcomeNotice,
  onCheckReceipt,
  telemetry,
  micActive,
  micError,
  onStartMic,
  onStopMic,
  onReconnect,
  onSendTextTurn,
  onSendPartial,
  onBargeIn,
  onExplicitConfirm,
  onRefreshOrders,
  onSwitchToCallerDemo,
}: CallerSessionViewProps) {
  const [composerText, setComposerText] = useState("");
  const primaryOrder = orders.find((o) => o.order_id === selectedOrderId) || orders[0] || null;
  const isSimulated = health.voice_mode === "simulated";
  const isFixture = health.voice_fixture === true;
  const isLocalTiming = isSimulated || isFixture || telemetry.simulated;
  const isCallerActor = actor?.role === "caller";
  const waitingForPublicConnection = health.public_demo_enabled && wsStatus !== "CONNECTED";
  const canSendTurn = isCallerActor && wsStatus === "CONNECTED" && !outcomeNotice;

  const handleSubmitTurn = (ev: FormEvent) => {
    ev.preventDefault();
    const cleaned = composerText.trim();
    if (!cleaned) {
      return;
    }
    onSendTextTurn(cleaned);
    setComposerText("");
  };

  return (
    <section aria-label="Caller Session View" className="ph-stack">
      {!actor && (
        <div className="ph-alert ph-alert--warn" role="status">
          Sign in with a Caller token (or select Caller Tower B in the top bar) to start a live or simulated voice session.
        </div>
      )}

      {actor && !isCallerActor && (
        <div className="ph-alert ph-alert--warn" role="status" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <span>
            Signed in as <strong>{actor.actor_id}</strong> ({actor.role}). Voice channel <code>/ws/voice</code> requires a Caller token scoped to Tower B.
          </span>
          {health.demo_simulator_enabled && (
            <button
              type="button"
              className="ph-btn ph-btn--primary ph-btn--sm"
              onClick={onSwitchToCallerDemo}
            >
              Switch to Caller (Tower B)
            </button>
          )}
        </div>
      )}

      <div className="ph-caller-grid">
        {/* Left Column: Voice Session, Transcripts, Read-Back, Outcome & Composer */}
        <div className="ph-card ph-voice-card">
          <div className="ph-card-head">
            <div>
              <h2 className="ph-card-title">Caller session</h2>
              <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 2 }}>
                {session ? (
                  <span className="ph-mono">
                    Session {session.session_id}
                  </span>
                ) : (
                  health.public_demo_enabled ? "Voice starts when you connect" : "No active WebSocket session"
                )}
              </div>
            </div>

            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
              <span
                className={`ph-badge ${isSimulated ? "ph-badge--simulated" : "ph-badge--live"}`}
                data-testid="voice-mode-badge"
              >
                {isFixture ? "SCRIPTED AUDIO FIXTURE" : isSimulated
                  ? (health.public_demo_enabled ? "TYPED DEMO MODE" : "SIMULATED VOICE") : "GEMINI AUDIO MODE"}
              </span>
              <span
                className={`ph-badge ${
                  wsStatus === "CONNECTED"
                    ? "ph-badge--connected"
                    : "ph-badge--disconnected"
                }`}
                data-testid="ws-connection-status"
                role="status"
              >
                WS: {wsStatus}
              </span>
            </div>
          </div>

          <div className="ph-card-body ph-stack">
            {/* Audio & Connection Controls */}
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center", justifyContent: "space-between" }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {health.public_demo_enabled && (isSimulated || waitingForPublicConnection) ? null : !micActive ? (
                  <button
                    type="button"
                    className="ph-btn ph-btn--primary"
                    onClick={onStartMic}
                    disabled={!isCallerActor || wsStatus !== "CONNECTED"}
                    data-testid="btn-mic-start"
                  >
                    Start microphone
                  </button>
                ) : (
                  <button
                    type="button"
                    className="ph-btn ph-btn--danger"
                    onClick={onStopMic}
                    data-testid="btn-mic-stop"
                  >
                    Stop microphone
                  </button>
                )}

                <button
                  type="button"
                  className={waitingForPublicConnection ? "ph-btn ph-btn--primary" : "ph-btn"}
                  onClick={onReconnect}
                  disabled={!isCallerActor || wsStatus === "CONNECTING"}
                  data-testid="btn-ws-reconnect"
                >
                  {waitingForPublicConnection ? (wsStatus === "CONNECTING" ? "Connecting…" : "Connect voice") : "Reconnect"}
                </button>

                {!waitingForPublicConnection && <button
                  type="button"
                  className="ph-btn ph-btn--amber"
                  onClick={onBargeIn}
                  disabled={!isCallerActor || wsStatus !== "CONNECTED"}
                  data-testid="btn-barge-in"
                >
                  Interrupt
                </button>}
              </div>

              <span className="ph-mono" style={{ fontSize: 11, color: "var(--muted)" }}>
                {isSimulated ? "Type the order ID and load number" : "Say the order ID and load number"}
              </span>
            </div>

            {!isSimulated && isCallerActor && primaryOrder && (
              <p>
                Orders at your site: <strong>{orders.map((order) => order.order_id).join(", ")}</strong>.
                {" "}Say the order and load number. If asked for one missing detail, answer with just that detail.
                {" "}Wait for the read-back before confirming.
              </p>
            )}

            {wsDetail && wsStatus !== "CONNECTED" && (
              <div className="ph-alert ph-alert--warn" role="status">
                Connection note: {wsDetail}
              </div>
            )}

            {micError && (
              <div className="ph-alert ph-alert--warn" role="status">
                Microphone: {micError}
              </div>
            )}

            {/* Simulated Hinglish Turn Composer & Quick Demo Buttons */}
            <div className="ph-request">
              <form className="ph-composer" onSubmit={handleSubmitTurn}>
                <input
                  type="text"
                  className="ph-input"
                  value={composerText}
                  onChange={(e) => {
                    const val = e.target.value;
                    setComposerText(val);
                    if (isSimulated && wsStatus === "CONNECTED" && isCallerActor) {
                      onSendPartial(val);
                    }
                  }}
                  placeholder={primaryOrder ? `Type ${primaryOrder.order_id}, load 2 hold karo` : "Type an order ID and load number"}
                  aria-label="Hinglish voice turn input"
                  disabled={!canSendTurn}
                  data-testid="turn-composer-input"
                />
                <button
                  type="submit"
                  className="ph-btn ph-btn--primary"
                  disabled={!canSendTurn || !composerText.trim()}
                  data-testid="btn-send-turn"
                >
                  Send request
                </button>
              </form>

            </div>

            {/* Immutable Canonical Read-Back Proposal Banner */}
            {activeProposal && activeProposal.status === "PENDING_CONFIRM" && (
              <div className="ph-readback-banner" role="region" aria-label="Canonical Read-Back" data-testid="canonical-readback-banner">
                <div className="ph-field-kicker" style={{ color: "var(--amber-tx)" }}>
                  Check the load before confirming
                </div>
                <div style={{ fontSize: 15, fontWeight: 700, marginBottom: 8 }}>
                  {activeProposal.canonical_readback}
                </div>
                <div className="ph-mono" style={{ fontSize: 11.5, marginBottom: 10 }}>
                  Proposal {activeProposal.proposal_id} · Rev {activeProposal.revision} · Op {activeProposal.operation_id} ·{" "}
                  Target {activeProposal.load_id} (v{activeProposal.expected_version}) · Expires{" "}
                  {formatUtcTimestamp(activeProposal.expires_at)}
                </div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                  <button
                    type="button"
                    className="ph-btn ph-btn--primary"
                    onClick={() => onExplicitConfirm(activeProposal)}
                    disabled={wsStatus !== "CONNECTED" || Boolean(outcomeNotice)}
                    data-testid="btn-confirm-hold"
                  >
                    Confirm Hold ({activeProposal.load_id})
                  </button>
                  <button
                    type="button"
                    className="ph-btn"
                    onClick={onBargeIn}
                    disabled={wsStatus !== "CONNECTED"}
                    data-testid="btn-cancel-proposal"
                  >
                    Interrupt / Clear Offer
                  </button>
                </div>
              </div>
            )}

            {invalidationNotice && (
              <div className="ph-alert ph-alert--warn" role="status" data-testid="proposal-invalidated-banner">
                <strong>Offer Cleared:</strong> {invalidationNotice}
              </div>
            )}

            {clarificationNotice && (
              <div className="ph-alert ph-alert--error" role="status" data-testid="clarification-banner">
                <strong>Action Held Back / Clarification Needed:</strong> {clarificationNotice}
              </div>
            )}

            {isCallerActor && outcomeNotice && (
              <div className="ph-alert ph-alert--warn">
                <span role="status" data-testid="pending-hold-status">{outcomeNotice}</span>{" "}
                <button type="button" className="ph-btn ph-btn--sm" onClick={onCheckReceipt}>
                  Check receipt
                </button>
              </div>
            )}

            {isCallerActor && latestOutcome && (
              <div
                className={`ph-outcome-banner ${
                  latestOutcome.ok ? "ph-outcome-banner--ok" : "ph-outcome-banner--refused"
                }`}
                role="region"
                aria-label="Hold Outcome Receipt"
                aria-live="polite"
                data-testid="outcome-receipt-banner"
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap", marginBottom: 6 }}>
                  <span className="ph-field-kicker" style={{ marginBottom: 0, color: "inherit" }}>
                    {latestOutcome.ok ? "Durable Backend Commit Receipt" : "Hold Refused / Escalated"}
                    {latestOutcome.idempotentReplay ? " (Idempotent Replay)" : ""}
                  </span>
                  <StatusPill status={latestOutcome.reasonCode} />
                </div>

                <div style={{ fontSize: 14, fontWeight: 700, marginBottom: 6 }}>
                  {latestOutcome.spokenMessage}
                </div>

                {latestOutcome.receipt && (
                  <div className="ph-mono" style={{ fontSize: 12, display: "flex", flexWrap: "wrap", gap: 12 }}>
                    <span data-testid="outcome-receipt-code">
                      Receipt: <strong>{latestOutcome.receipt.receipt_code}</strong>
                    </span>
                    <span>Op: {latestOutcome.receipt.operation_id}</span>
                    {latestOutcome.receipt.before_status && latestOutcome.receipt.after_status && (
                      <span>
                        State: {latestOutcome.receipt.before_status} &rarr; {latestOutcome.receipt.after_status}
                      </span>
                    )}
                    {latestOutcome.receipt.load_version_before !== null &&
                      latestOutcome.receipt.load_version_after !== null && (
                        <span>
                          Version: v{latestOutcome.receipt.load_version_before} &rarr; v
                          {latestOutcome.receipt.load_version_after}
                        </span>
                      )}
                    <span>{formatUtcTimestamp(latestOutcome.receipt.created_at)}</span>
                  </div>
                )}

                {latestOutcome.caseRecord && (
                  <div className="ph-mono" style={{ fontSize: 11.5, marginTop: 6 }}>
                    Dispatch Case: <strong>{latestOutcome.caseRecord.case_id}</strong> ({latestOutcome.caseRecord.case_type} ·{" "}
                    {latestOutcome.caseRecord.status})
                  </div>
                )}
              </div>
            )}

            {(health.demo_simulator_enabled || isFixture) && <div className="ph-quick-actions">
                <span>Demo prompts</span>
                {QUICK_HINGLISH_TURNS.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    className="ph-btn ph-btn--sm"
                    onClick={() => onSendTextTurn(preset.text)}
                    disabled={!canSendTurn}
                    data-testid={`quick-btn-${preset.id}`}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>}

            {/* Separated Partial vs Final Intent vs Assistant Speech */}
            <div className="ph-transcripts">
              <div className="ph-transcript-box ph-transcript-box--partial" hidden={!partialTranscript} data-testid="partial-transcript-box">
                <div className="ph-field-kicker">Listening</div>
                <div className="ph-partial-text">{partialTranscript || "—"}</div>
              </div>

              <div className="ph-transcript-box" data-testid="final-transcript-box">
                <div className="ph-field-kicker">Caller transcript</div>
                <div className="ph-final-text">{finalTranscript || "Your request will appear here."}</div>
                {activeProposal?.correction_detected && (
                  <div style={{ marginTop: 8, fontSize: 12, color: "var(--navy-mid)" }} data-testid="correction-banner">
                    <span className="ph-badge" style={{ marginRight: 8 }}>CORRECTION APPLIED</span>
                    <span>
                      Superseded: <em>&ldquo;{activeProposal.superseded_phrase}&rdquo;</em> &rarr;{" "}
                      <strong>{activeProposal.intent_summary}</strong>
                    </span>
                  </div>
                )}
              </div>

              <div className="ph-transcript-box" hidden={!assistantTranscript} data-testid="assistant-transcript-box">
                <div className="ph-field-kicker">PourHold response</div>
                <div className="ph-final-text">{assistantTranscript || "—"}</div>
              </div>
            </div>

          </div>
        </div>

        {/* Right Column: Active Site Context, Load Cards, Measured Latency Telemetry */}
        <div className="ph-stack ph-caller-aside">
          <div className="ph-card">
            <div className="ph-card-head">
              <div>
                <h2 className="ph-card-title">
                  {primaryOrder?.site_name || actor?.site_scope || "Site loads"}
                </h2>
                {primaryOrder && (
                  <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 2 }}>
                    {primaryOrder.order_id} · {primaryOrder.plant_id}
                  </div>
                )}
              </div>
              <button
                type="button"
                className="ph-btn ph-btn--sm"
                onClick={onRefreshOrders}
                disabled={!actor}
                data-testid="btn-caller-refresh"
              >
                Refresh
              </button>
            </div>

            <div className="ph-card-body ph-stack">
              {primaryOrder ? (
                <>
                  <div className="ph-load-cards" data-testid="caller-load-cards">
                    {primaryOrder.loads.map((load) => (
                      <div
                        key={load.load_id}
                        className={`ph-load-card ph-load-card--${load.status}`}
                        data-testid={`caller-load-card-${load.load_id}`}
                      >
                        <div className="ph-load-heading">
                          <strong className="ph-mono" style={{ fontSize: 14 }}>
                            {load.load_id}
                          </strong>
                          <StatusPill status={load.status} />
                        </div>
                        <div style={{ fontSize: 12.5, color: "var(--slate)" }}>
                          Load {load.load_seq} · {load.volume_m3} m&sup3; · {load.mix_grade}
                        </div>
                        <div className="ph-mono" style={{ fontSize: 11, color: "var(--muted)" }}>
                          Version v{load.version} · Window {load.scheduled_window || "—"}
                        </div>
                        {load.truck_id && <div>Simulator truck {load.truck_id}</div>}
                        {load.delivery_ticket_id && <div>Simulator ticket {load.delivery_ticket_id}</div>}
                        {load.held_at && (
                          <div className="ph-mono" style={{ fontSize: 11, color: "var(--amber-tx)" }}>
                            Held: {formatUtcTimestamp(load.held_at)}
                          </div>
                        )}
                        {load.batch_started_at && (
                          <div className="ph-mono" style={{ fontSize: 11, color: "var(--red-tx)" }}>
                            Batch started: {formatUtcTimestamp(load.batch_started_at)}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>

                  {orders.length > 1 && (
                    <div className="ph-alert ph-alert--warn" style={{ fontSize: 12 }}>
                      Multiple orders visible at {primaryOrder.site_name}:{" "}
                      <span className="ph-mono">{orders.map((o) => o.order_id).join(", ")}</span>. Specify exact order ID if ambiguous.
                    </div>
                  )}
                </>
              ) : (
                <div style={{ color: "var(--muted)", fontSize: 13 }}>
                  No scoped orders loaded yet.
                </div>
              )}
            </div>
          </div>

          {(!health.public_demo_enabled || telemetry.e2eFirstAudioMs !== null || telemetry.confirmToCommitMs !== null) && <div className="ph-card">
            <div className="ph-card-head">
              <h2 className="ph-card-title">Response timing</h2>
              <span className={`ph-badge ${isLocalTiming ? "ph-badge--simulated" : "ph-badge--live"}`}>
                {isFixture ? "FIXTURE TIMING" : isLocalTiming ? "SIMULATED TIMING" : "BRIDGE TIMING"}
              </span>
            </div>
            <div className="ph-card-body">
              <div className="ph-telemetry-row" data-testid="latency-telemetry">
                <div>
                  <div className="ph-field-kicker">{isSimulated ? "Simulated turn processing" : "Bridge input → first audio chunk"}</div>
                  <div className="ph-metric-val" data-testid="metric-e2e-audio">
                    {telemetry.e2eFirstAudioMs !== null ? `${telemetry.e2eFirstAudioMs.toFixed(1)} ms` : "—"}
                  </div>
                  <div className="ph-metric-sub">
                    {telemetry.e2eFirstAudioMs !== null
                      ? isLocalTiming
                        ? "Server response time"
                        : "Server-side timing"
                      : "Awaiting turn completion"}
                  </div>
                </div>
                <div>
                  <div className="ph-field-kicker">Confirmation processing</div>
                  <div className="ph-metric-val" data-testid="metric-confirm-commit">
                    {telemetry.confirmToCommitMs !== null ? `${telemetry.confirmToCommitMs.toFixed(1)} ms` : "—"}
                  </div>
                  <div className="ph-metric-sub">
                    {telemetry.confirmToCommitMs !== null
                      ? isFixture
                        ? "Fixture WebSocket → atomic store"
                        : isSimulated ? "Simulated WebSocket → atomic store" : "WebSocket → atomic store"
                      : "Awaiting confirmation"}
                  </div>
                </div>
              </div>
            </div>
          </div>}
        </div>
      </div>
    </section>
  );
}
