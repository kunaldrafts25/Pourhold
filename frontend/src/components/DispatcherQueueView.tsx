import { FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import type {
  ActorContext,
  DemoDeliveryRequest,
  DemoDeliveryResponse,
  FixtureMode,
  HealthResponse,
  LoadRecord,
  OperationReceiptRecord,
  OrderView,
  ReviewCaseRecord,
  TraceResponse,
} from "../types";
import { formatUtcTimestamp, StatusPill } from "./StatusPill";
import { DemoDeliveryPanel } from "./DemoDeliveryPanel";

interface DispatcherQueueViewProps {
  health: HealthResponse;
  actor: ActorContext | null;
  orders: OrderView[];
  cases: ReviewCaseRecord[];
  selectedOrderId: string;
  reviewCaseId: string | null;
  reviewLoadId: string | null;
  trace: TraceResponse | null;
  orderReview?: ReactNode;
  loading: boolean;
  actionBusy: boolean;
  queueStale: boolean;
  errorBanner: string | null;
  actionFeedback: string | null;
  onSelectOrder: (orderId: string) => void;
  onRefresh: () => void;
  onReleaseLoad: (load: LoadRecord, reason: string) => Promise<void>;
  onRescheduleLoad: (
    load: LoadRecord,
    newWindow: string,
    reason: string,
    keepHeld: boolean
  ) => Promise<void>;
  onRemindCase: (reviewCase: ReviewCaseRecord, note: string) => Promise<void>;
  onAdvanceBatching: (load: LoadRecord) => Promise<void>;
  onDeliveryEvent: (load: LoadRecord, request: DemoDeliveryRequest) => Promise<DemoDeliveryResponse>;
  onResetFixture: (mode: FixtureMode) => Promise<void>;
  onSwitchToDispatcherDemo: () => void;
}

type ModalAction =
  | { kind: "release"; load: LoadRecord }
  | { kind: "reschedule"; load: LoadRecord }
  | null;

export function DispatcherQueueView({
  health,
  actor,
  orders,
  cases,
  selectedOrderId,
  reviewCaseId,
  reviewLoadId,
  trace,
  orderReview,
  loading,
  actionBusy,
  queueStale,
  errorBanner,
  actionFeedback,
  onSelectOrder,
  onRefresh,
  onReleaseLoad,
  onRescheduleLoad,
  onRemindCase,
  onAdvanceBatching,
  onDeliveryEvent,
  onResetFixture,
  onSwitchToDispatcherDemo,
}: DispatcherQueueViewProps) {
  const [modalAction, setModalAction] = useState<ModalAction>(null);
  const [reasonInput, setReasonInput] = useState("");
  const [windowInput, setWindowInput] = useState("16:30-17:30 IST");
  const [keepHeldInput, setKeepHeldInput] = useState(false);
  const [queueSearch, setQueueSearch] = useState("");
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (modalAction && !dialog.open) dialog.showModal();
    if (!modalAction && dialog.open) dialog.close();
  }, [modalAction]);

  const isDispatcher = actor?.role === "dispatcher";
  const mutationsDisabled = actionBusy || queueStale;
  const pendingCases = cases.filter((c) => c.status !== "RESOLVED");
  const resolvedCases = cases.filter((c) => c.status === "RESOLVED");

  // Map load_id -> latest receipt for exact before/after status display in queue table
  const latestReceiptByLoad = new Map<string, OperationReceiptRecord>();
  if (trace?.receipts) {
    for (const r of trace.receipts) {
      const existing = latestReceiptByLoad.get(r.load_id);
      if (!existing || r.created_at > existing.created_at) {
        latestReceiptByLoad.set(r.load_id, r);
      }
    }
  }

  const plantLoads = orders.flatMap((order) => order.loads);
  const rmc417L2 = plantLoads.find((load) => load.load_id === "RMC-417-L2") || null;
  const search = orders.length > 3 ? queueSearch.trim().toLowerCase() : "";
  const visibleLoads = orders.flatMap((order) => order.loads
    .filter((load) => `${order.order_id} ${order.site_name} ${load.load_id}`.toLowerCase().includes(search))
    .map((load) => ({ order, load })));

  const openReleaseModal = (load: LoadRecord) => {
    setReasonInput("Site pour resumed; cleared to batch");
    setModalAction({ kind: "release", load });
  };

  const openRescheduleModal = (load: LoadRecord) => {
    setWindowInput(load.scheduled_window || "16:30-17:30 IST");
    setReasonInput("Pour schedule adjusted with site supervisor");
    setKeepHeldInput(false);
    setModalAction({ kind: "reschedule", load });
  };

  const handleConfirmModal = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!modalAction || mutationsDisabled) {
      return;
    }
    const target = modalAction;
    if (target.kind === "release") {
      await onReleaseLoad(target.load, reasonInput);
    } else {
      await onRescheduleLoad(target.load, windowInput, reasonInput, keepHeldInput);
    }
    setModalAction(null);
  };

  return (
    <section aria-label="Dispatcher Queue View" className="ph-stack">
      {!actor && (
        <div className="ph-alert ph-alert--warn" role="status">
          Sign in with a Dispatcher token (or select Dispatcher PLANT-01 in the top bar) to manage the plant dispatch queue.
        </div>
      )}

      {actor && !isDispatcher && (
        <div
          className="ph-alert ph-alert--warn"
          role="status"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}
        >
          <span>
            Signed in as <strong>{actor.actor_id}</strong> ({actor.role}). Showing read-only scope; PLANT-01 orders (
            <code>RMC-418</code>) and Release / Reschedule / Simulator actions require a Dispatcher token.
          </span>
          {health.demo_simulator_enabled && (
            <button
              type="button"
              className="ph-btn ph-btn--primary ph-btn--sm"
              onClick={onSwitchToDispatcherDemo}
              data-testid="btn-switch-dispatcher-inline"
            >
              Switch to Dispatcher (PLANT-01)
            </button>
          )}
        </div>
      )}

      {errorBanner && (
        <div className="ph-alert ph-alert--error" role="alert" data-testid="dispatcher-error-banner">
          {errorBanner}
        </div>
      )}

      {actionFeedback && (
        <div className="ph-alert" role="status" data-testid="dispatcher-feedback-banner">
          {actionFeedback}
        </div>
      )}

      {isDispatcher && orders.length > 0 && (
        <dl className="ph-queue-summary" aria-label="Dispatch queue summary">
          <div><dt>Queued</dt><dd>{plantLoads.filter((load) => load.status === "QUEUED").length}</dd></div>
          <div><dt>Held</dt><dd>{plantLoads.filter((load) => load.status === "HELD").length}</dd></div>
          <div><dt>In transit or on site</dt><dd>{plantLoads.filter((load) => (
            load.status === "IN_TRANSIT" || load.status === "AT_SITE" || load.status === "DISCHARGING"
          )).length}</dd></div>
          <div><dt>Open reviews</dt><dd>{pendingCases.length}</dd></div>
        </dl>
      )}

      {/* Demo Simulator Controls ONLY rendered when /api/health reports demo_simulator_enabled: true */}
      {health.demo_simulator_enabled && (
        <div className="ph-sim-panel" role="region" aria-label="Demo Simulator Controls" data-testid="demo-simulator-controls">
          <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
            <div>
              <div className="ph-field-kicker" style={{ color: "var(--navy-mid)" }}>
                Simulator controls
              </div>
              <div style={{ fontSize: 12.5, color: "var(--slate)" }}>
                Test a batching conflict or reset the sample loads.
              </div>
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <button
                type="button"
                className="ph-btn ph-btn--danger ph-btn--sm"
                disabled={!isDispatcher || mutationsDisabled || !rmc417L2 || rmc417L2.status !== "QUEUED"}
                onClick={() => rmc417L2 && void onAdvanceBatching(rmc417L2)}
                data-testid="btn-sim-advance-batching"
              >
                Advance L2 to BATCHING
              </button>
              <button
                type="button"
                className="ph-btn ph-btn--sm"
                disabled={!isDispatcher || mutationsDisabled}
                onClick={() => void onResetFixture("standard")}
                data-testid="btn-sim-reset-standard"
              >
                Reset Fixture
              </button>
              <button
                type="button"
                className="ph-btn ph-btn--sm"
                disabled={!isDispatcher || mutationsDisabled}
                onClick={() => void onResetFixture("ambiguous")}
                data-testid="btn-sim-reset-ambiguous"
              >
                Reset Fixture (Ambiguous)
              </button>
              <button
                type="button"
                className="ph-btn ph-btn--sm"
                disabled={!isDispatcher || mutationsDisabled}
                onClick={() => {
                  setQueueSearch("");
                  void onResetFixture("expanded");
                }}
                data-testid="btn-sim-reset-expanded"
              >
                Load Expanded Demo Queue
              </button>
            </div>
          </div>
        </div>
      )}

      {(health.demo_simulator_enabled || health.hosted_demo_enabled) && isDispatcher && (
        <DemoDeliveryPanel loads={plantLoads} disabled={mutationsDisabled}
          onEvent={onDeliveryEvent} />
      )}

      <div className="ph-dispatch-grid">
        {/* Left Column: PLANT-01 Load Queue Table & Pending Review / Exception Queue */}
        <div className="ph-stack">
          <div className="ph-card">
            <div className="ph-card-head ph-queue-heading">
              <div>
                <h2 className="ph-card-title">Dispatch queue</h2>
                <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 2 }}>
                  {actor?.plant_scope && <>{actor.plant_scope} · </>}
                  {orders.length} {orders.length === 1 ? "order" : "orders"} · {orders.reduce((acc, o) => acc + o.loads.length, 0)} loads
                </div>
              </div>
              <button
                type="button"
                className="ph-btn ph-btn--sm"
                onClick={onRefresh}
                disabled={!actor || loading}
                data-testid="btn-dispatcher-refresh"
              >
                {loading ? "Refreshing..." : "Refresh Queue"}
              </button>
            </div>

            {orders.length > 3 && (
              <div className="ph-card-body">
                <input
                  type="search"
                  className="ph-input"
                  aria-label="Find an order or load"
                  placeholder="Search order, load or site"
                  value={queueSearch}
                  onChange={(event) => setQueueSearch(event.target.value)}
                />
              </div>
            )}
            <div className="ph-table-wrap">
              <table className="ph-table" role="table" aria-label="Dispatch loads" data-testid="dispatcher-load-table">
                <thead role="rowgroup">
                  <tr role="row">
                    <th scope="col" role="columnheader">Order / site</th>
                    <th scope="col" role="columnheader">Load</th>
                    <th scope="col" role="columnheader">Status</th>
                    <th scope="col" role="columnheader">Version</th>
                    <th scope="col" role="columnheader">Activity (UTC)</th>
                    <th scope="col" role="columnheader">Actions</th>
                  </tr>
                </thead>
                <tbody role="rowgroup">
                  {visibleLoads.length === 0 ? (
                    <tr role="row">
                      <td role="cell" colSpan={6} className="ph-table-empty">
                        {search ? "No loads match your search." : "No loads in your queue."}
                      </td>
                    </tr>
                  ) : (
                    visibleLoads.map(({ order, load }) => {
                        const receipt = latestReceiptByLoad.get(load.load_id);
                        return (
                          <tr
                            role="row"
                            key={load.load_id}
                            data-testid={`dispatch-row-${load.load_id}`}
                            aria-current={reviewLoadId === load.load_id ? "true" : undefined}
                            className={order.order_id === selectedOrderId ? "ph-row-selected" : undefined}
                          >
                            <td role="cell" className="ph-cell-site">
                              <div style={{ fontWeight: 700 }}>{order.order_id}</div>
                              <div style={{ fontSize: 12, color: "var(--muted)" }}>
                                {order.site_name} · {order.plant_id}
                              </div>
                            </td>
                            <td role="cell" className="ph-cell-load">
                              <div className="ph-mono" style={{ fontWeight: 700 }}>
                                {load.load_id}
                              </div>
                              <div style={{ fontSize: 12, color: "var(--muted)" }}>
                                Seq {load.load_seq} · {load.volume_m3} m&sup3; {load.mix_grade}
                              </div>
                              {load.scheduled_window && (
                                <div className="ph-mono" style={{ fontSize: 11, color: "var(--slate)" }}>
                                  Window: {load.scheduled_window}
                                </div>
                              )}
                            </td>
                            <td role="cell" className="ph-cell-status">
                              <div style={{ display: "flex", flexDirection: "column", gap: 4, alignItems: "flex-start" }}>
                                <StatusPill status={load.status} />
                                {receipt?.before_status && receipt?.after_status && (
                                  <span className="ph-mono" style={{ fontSize: 11, color: "var(--muted)" }}>
                                    {receipt.before_status} &rarr; {receipt.after_status} ({receipt.receipt_code})
                                  </span>
                                )}
                              </div>
                            </td>
                            <td role="cell" className="ph-mono ph-cell-version">v{load.version}</td>
                            <td role="cell" className="ph-mono ph-cell-activity" style={{ fontSize: 11 }}>
                              <div>Updated: {formatUtcTimestamp(load.updated_at)}</div>
                              {load.held_at && (
                                <div style={{ color: "var(--amber-tx)" }}>
                                  Held: {formatUtcTimestamp(load.held_at)}
                                </div>
                              )}
                              {load.batch_started_at && (
                                <div style={{ color: "var(--red-tx)" }}>
                                  Batch: {formatUtcTimestamp(load.batch_started_at)}
                                </div>
                              )}
                            </td>
                            <td role="cell" className="ph-cell-actions">
                              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                                <button
                                  type="button"
                                  className="ph-btn ph-btn--sm"
                                  onClick={() => onSelectOrder(order.order_id)}
                                  data-testid={`btn-review-${load.load_id}`}
                                >
                                  Review
                                </button>
                                {health.demo_simulator_enabled && isDispatcher && load.status === "QUEUED" && (
                                  <button
                                    type="button"
                                    className="ph-btn ph-btn--sm"
                                    disabled={mutationsDisabled}
                                    onClick={() => void onAdvanceBatching(load)}
                                    data-testid={`btn-start-batch-${load.load_id}`}
                                    aria-label={`Start simulated batching for ${load.load_id}`}
                                  >
                                    Start batch
                                  </button>
                                )}
                                {isDispatcher && load.status === "HELD" && (
                                  <button
                                    type="button"
                                    className="ph-btn ph-btn--primary ph-btn--sm"
                                    disabled={mutationsDisabled}
                                    onClick={() => openReleaseModal(load)}
                                    data-testid={`btn-release-${load.load_id}`}
                                  >
                                    Release
                                  </button>
                                )}
                                {isDispatcher && (load.status === "HELD" || load.status === "QUEUED") && (
                                  <button
                                    type="button"
                                    className="ph-btn ph-btn--sm"
                                    disabled={mutationsDisabled}
                                    onClick={() => openRescheduleModal(load)}
                                    data-testid={`btn-reschedule-${load.load_id}`}
                                  >
                                    Reschedule
                                  </button>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </div>

          {/* Pending Review & Exception Queue */}
          <div className="ph-card" data-testid="review-cases-panel">
            <div className="ph-card-head">
              <h2 className="ph-card-title">Review queue ({pendingCases.length})</h2>
              <span className="ph-mono" style={{ fontSize: 11.5, color: "var(--muted)" }}>
                Resolved: {resolvedCases.length}
              </span>
            </div>
            <div className="ph-card-body ph-stack">
              {cases.length === 0 ? (
                <div style={{ color: "var(--muted)", fontSize: 13 }}>
                  No review or exception cases recorded yet.
                </div>
              ) : (
                cases.map((c) => (
                  <div
                    key={c.case_id}
                    className={`ph-load-card ${
                      c.status === "OVERDUE"
                        ? "ph-load-card--BATCHING"
                        : c.status === "OPEN"
                        ? "ph-load-card--HELD"
                        : ""
                    }`}
                    data-testid={`case-card-${c.case_id}`}
                    aria-current={reviewCaseId === c.case_id ? "true" : undefined}
                    style={reviewCaseId === c.case_id ? { outline: "2px solid currentColor" } : undefined}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      <div>
                        <strong className="ph-mono">{c.case_id}</strong>{" "}
                        <span className="ph-badge" style={{ marginLeft: 6 }}>
                          {c.case_type} · {c.priority}
                        </span>
                      </div>
                      <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                        {c.status === "OVERDUE" && (
                          <span className="ph-badge ph-badge--disconnected" data-testid={`overdue-indicator-${c.case_id}`}>
                            OVERDUE REMINDER ({c.reminder_count}x)
                          </span>
                        )}
                        <StatusPill status={c.status} />
                      </div>
                    </div>

                    <div style={{ fontSize: 13 }}>{c.summary}</div>

                    <div className="ph-mono" style={{ fontSize: 11.5, color: "var(--muted)", display: "flex", flexWrap: "wrap", gap: 12 }}>
                      <span>Order: {c.order_id}</span>
                      <span>Load: {c.load_id}</span>
                      <span>Reason: {c.reason_code}</span>
                      {c.receipt_code && <span>Receipt: {c.receipt_code}</span>}
                      <span>Created: {formatUtcTimestamp(c.created_at)}</span>
                      {c.overdue_at && <span>Overdue: {formatUtcTimestamp(c.overdue_at)}</span>}
                      {c.resolved_at && <span>Resolved: {formatUtcTimestamp(c.resolved_at)} ({c.resolved_by})</span>}
                    </div>

                    <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                      <button
                        type="button"
                        className="ph-btn ph-btn--sm"
                        onClick={() => onSelectOrder(c.order_id)}
                      >
                        Inspect Trace
                      </button>
                      {isDispatcher && c.status !== "RESOLVED" && (
                        <button
                          type="button"
                          className="ph-btn ph-btn--amber ph-btn--sm"
                          disabled={mutationsDisabled}
                          onClick={() => void onRemindCase(c, "Dispatcher recorded an overdue reminder")}
                          data-testid={`btn-remind-${c.case_id}`}
                        >
                          Record Overdue Reminder
                        </button>
                      )}
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>

        {/* Right Column: Chronological Audit Timeline & Receipts */}
        <div className="ph-stack">
          {orderReview}
          <div className="ph-card" id="order-history" data-testid="audit-timeline-card">
            <div className="ph-card-head">
              <div>
                <h2 className="ph-card-title">Order history</h2>
                <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 2 }}>
                  Correction, proposal, confirmation, outcome &amp; reviewer trace
                </div>
              </div>
              <select
                aria-label="Select order for audit timeline"
                className="ph-auth-select"
                value={selectedOrderId}
                onChange={(e) => onSelectOrder(e.target.value)}
                data-testid="audit-order-select"
              >
                {orders.map((o) => (
                  <option key={o.order_id} value={o.order_id}>
                    {o.order_id} ({o.site_name})
                  </option>
                ))}
                {orders.length === 0 && <option value={selectedOrderId}>{selectedOrderId}</option>}
              </select>
            </div>

            <div className="ph-card-body ph-stack">
              {trace ? (
                <>
                  {trace.receipts.length > 0 && (
                    <div>
                      <div className="ph-field-kicker">Operation Receipts ({trace.receipts.length})</div>
                      <div className="ph-stack" style={{ gap: 8 }}>
                        {trace.receipts.map((r) => (
                          <div
                            key={r.operation_id}
                            className="ph-timeline-item"
                            style={{ background: "var(--bg-card)" }}
                            data-testid={`receipt-row-${r.receipt_code}`}
                          >
                            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6, marginBottom: 4 }}>
                              <strong className="ph-mono">{r.receipt_code}</strong>
                              <StatusPill status={r.outcome} />
                            </div>
                            <div className="ph-mono" style={{ fontSize: 11.5, color: "var(--slate)" }}>
                              {r.action_type} · {r.reason_code}
                              {r.before_status && r.after_status
                                ? ` · ${r.before_status} -> ${r.after_status}`
                                : ""}
                              {r.load_version_before !== null && r.load_version_after !== null
                                ? ` (v${r.load_version_before} -> v${r.load_version_after})`
                                : ""}
                            </div>
                            <div className="ph-mono" style={{ fontSize: 11, color: "var(--muted)", marginTop: 2 }}>
                              Op: {r.operation_id} · {formatUtcTimestamp(r.created_at)}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  <div>
                    <div className="ph-field-kicker">Audit Events ({trace.audit_events.length})</div>
                    <ol className="ph-timeline" data-testid="audit-events-list">
                      {trace.audit_events.map((ev) => (
                        <li
                          key={ev.event_id}
                          className="ph-timeline-item"
                          data-testid={`audit-event-${ev.event_type}`}
                        >
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, marginBottom: 4 }}>
                            <span className="ph-mono" style={{ fontWeight: 800, color: "var(--navy)" }}>
                              #{ev.seq} {ev.event_type}
                            </span>
                            <span className="ph-mono" style={{ fontSize: 11, color: "var(--muted)" }}>
                              {formatUtcTimestamp(ev.created_at)}
                            </span>
                          </div>
                          <div style={{ marginBottom: 4 }}>{ev.summary}</div>
                          <div className="ph-mono" style={{ fontSize: 11, color: "var(--muted)" }}>
                            Actor: {ev.actor_id} ({ev.actor_role})
                            {ev.load_id ? ` · Load: ${ev.load_id}` : ""}
                            {ev.operation_id ? ` · Op: ${ev.operation_id}` : ""}
                          </div>
                        </li>
                      ))}
                    </ol>
                  </div>
                </>
              ) : (
                <div style={{ color: "var(--muted)", fontSize: 13 }}>
                  Select an order to inspect its audit timeline.
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Confirmation Dialog for Dispatcher Release / Reschedule */}
      <dialog ref={dialogRef} className="ph-modal-dialog" aria-labelledby="ph-modal-title" onCancel={(event) => {
        event.preventDefault();
        if (!actionBusy) setModalAction(null);
      }}>
        {modalAction && (
          <form className="ph-modal ph-stack" onSubmit={handleConfirmModal}>
            <h3 id="ph-modal-title" style={{ margin: 0, fontSize: 17 }}>
              {modalAction.kind === "release"
                ? `Confirm Release · ${modalAction.load.load_id}`
                : `Confirm Reschedule · ${modalAction.load.load_id}`}
            </h3>
            <p style={{ margin: 0, fontSize: 13, color: "var(--slate)" }}>
              {modalAction.kind === "release"
                ? `Release ${modalAction.load.load_id} from HELD back to QUEUED (expected version v${modalAction.load.version}) and resolve open review cases.`
                : `Update scheduled pour window for ${modalAction.load.load_id} (expected version v${modalAction.load.version}).`}
            </p>

            {modalAction.kind === "reschedule" && (
              <>
                <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5, fontWeight: 700 }}>
                  New Scheduled Window
                  <input
                    type="text"
                    className="ph-input"
                    required
                    value={windowInput}
                    onChange={(e) => setWindowInput(e.target.value)}
                    data-testid="modal-reschedule-window"
                  />
                </label>
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5 }}>
                  <input
                    type="checkbox"
                    checked={keepHeldInput}
                    onChange={(e) => setKeepHeldInput(e.target.checked)}
                  />
                  Keep status HELD after rescheduling (unchecked returns to QUEUED)
                </label>
              </>
            )}

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5, fontWeight: 700 }}>
              Dispatcher Reason / Audit Note
              <input
                type="text"
                className="ph-input"
                value={reasonInput}
                onChange={(e) => setReasonInput(e.target.value)}
                data-testid="modal-reason-input"
              />
            </label>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 6 }}>
              <button
                type="button"
                className="ph-btn"
                onClick={() => setModalAction(null)}
                disabled={actionBusy}
                data-testid="modal-btn-cancel"
              >
                Cancel
              </button>
              <button
                type="submit"
                className="ph-btn ph-btn--primary"
                disabled={mutationsDisabled}
                data-testid="modal-btn-confirm"
              >
                {actionBusy
                  ? "Submitting..."
                  : modalAction.kind === "release"
                  ? "Confirm Release"
                  : "Confirm Reschedule"}
              </button>
            </div>
          </form>
        )}
      </dialog>
    </section>
  );
}
