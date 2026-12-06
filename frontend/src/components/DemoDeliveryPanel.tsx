import { useState } from "react";
import { PourHoldApiError } from "../api/client";
import type { DemoDeliveryAction, DemoDeliveryRequest, DemoDeliveryResponse, LoadRecord, LoadStatus } from "../types";
import { formatUtcTimestamp, StatusPill } from "./StatusPill";

const TRUCKS = ["SIM-TRK-01", "SIM-TRK-02", "SIM-TRK-03"];
const PROGRESS = [
  ["QUEUED", "Queue"], ["BATCHING", "Batch"], ["LOADED", "Loaded"], ["DISPATCH_AUTHORIZED", "Authorized"],
  ["IN_TRANSIT", "Departed"], ["AT_SITE", "At site"], ["DISCHARGING", "Discharge"], ["DELIVERED", "Delivered"],
] as const;
const STEPS: Partial<Record<LoadStatus, { action: DemoDeliveryAction; label: string; source: string }>> = {
  QUEUED: { action: "START_BATCH", label: "Start batching", source: "Batch plant" },
  BATCHING: { action: "RECORD_LOADED", label: "Record loaded and issue ticket", source: "Batch plant" },
  LOADED: { action: "AUTHORIZE_DISPATCH", label: "Authorize dispatch", source: "Dispatch" },
  DISPATCH_AUTHORIZED: { action: "RECORD_DEPARTURE", label: "Record departure", source: "Fleet" },
  IN_TRANSIT: { action: "RECORD_ARRIVAL", label: "Record site arrival", source: "Fleet" },
  AT_SITE: { action: "START_DISCHARGE", label: "Start discharge", source: "Site receiver" },
  DISCHARGING: { action: "RECORD_DELIVERY", label: "Record delivery", source: "Site receiver" },
};

interface Props {
  loads: LoadRecord[];
  disabled: boolean;
  onEvent: (load: LoadRecord, request: DemoDeliveryRequest) => Promise<DemoDeliveryResponse>;
}

export function DemoDeliveryPanel({ loads, disabled, onEvent }: Props) {
  const [selectedId, setSelectedId] = useState("");
  const [truckId, setTruckId] = useState(TRUCKS[0]);
  const [pending, setPending] = useState<{ load: LoadRecord; request: DemoDeliveryRequest } | null>(null);
  const [sending, setSending] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const load = loads.find((item) => item.load_id === selectedId)
    ?? loads.find((item) => item.load_id === "RMC-420-L2") ?? loads.find((item) => item.status === "QUEUED");
  const step = load?.truck_id && !(load.status === "QUEUED" && load.batch_started_at) ? STEPS[load.status] : undefined;
  const canAssign = load?.status === "QUEUED" && !load.truck_id && !load.batch_started_at;
  const stage = load?.truck_id ? PROGRESS.findIndex(([status]) => status === load.status) : -1;

  const send = async (target: LoadRecord, request: DemoDeliveryRequest) => {
    setSending(true);
    setPending({ load: target, request });
    setFeedback(null);
    try {
      const response = await onEvent(target, request);
      setPending(null);
      setFeedback(`${response.event.summary} Event #${response.event.seq}.`);
    } catch (error) {
      if (error instanceof PourHoldApiError && error.status < 500 && error.status !== 408) {
        setPending(null);
        setFeedback(error.message);
      } else {
        setFeedback("Event acknowledgment unavailable. Retry checks the same operation.");
      }
    } finally {
      setSending(false);
    }
  };

  const record = (action: DemoDeliveryAction) => {
    if (!load || pending || disabled || sending) return;
    const operationId = Array.from(crypto.getRandomValues(new Uint32Array(4)), (word) => word.toString(16).padStart(8, "0")).join("");
    void send(load, {
      action, expected_version: load.version, expected_updated_at: load.updated_at, operation_id: operationId,
      ...(action === "ASSIGN_TRUCK" ? { truck_id: truckId } : {}),
    });
  };

  return (
    <section className="ph-card" aria-label="Delivery simulator" data-testid="delivery-simulator">
      <div className="ph-card-head ph-delivery-heading">
        <h2 className="ph-card-title">Delivery simulator</h2>
        <span className="ph-badge ph-badge--simulated">Fictional dispatch events</span>
      </div>
      <div className="ph-card-body ph-stack">
        <label>
          Load {" "}
          <select className="ph-auth-select" value={load?.load_id ?? ""} disabled={Boolean(pending)}
            onChange={(event) => { setSelectedId(event.target.value); setFeedback(null); }}>
            {!load && <option value="">Choose a load</option>}
            {loads.map((item) => <option key={item.load_id} value={item.load_id}>{item.load_id}</option>)}
          </select>
        </label>
        {load && (
          <div className="ph-stack">
            <div className="ph-delivery-facts">
              <StatusPill status={load.status} />
              <span>Last update {formatUtcTimestamp(load.updated_at)}</span>
              {load.truck_id && <span>Simulator truck {load.truck_id}</span>}
              {load.delivery_ticket_id && <span data-testid="sim-delivery-ticket">Simulator ticket {load.delivery_ticket_id}</span>}
            </div>
            {stage >= 0 && (
              <ol className="ph-delivery-progress" aria-label="Delivery progress">
                {PROGRESS.map(([status, name], index) => (
                  <li key={status} aria-current={index === stage ? "step" : undefined}>
                    {index < stage && <span aria-hidden="true">✓ </span>}{name}
                  </li>
                ))}
              </ol>
            )}
            {canAssign && (
              <label>
                Truck {" "}
                <select className="ph-auth-select" value={truckId} disabled={Boolean(pending)}
                  onChange={(event) => setTruckId(event.target.value)}>
                  {TRUCKS.map((truck) => <option key={truck}>{truck}</option>)}
                </select>
              </label>
            )}
            {pending ? (
              <button type="button" className="ph-btn" disabled={disabled || sending}
                onClick={() => void send(pending.load, pending.request)}>Retry simulator event</button>
            ) : (canAssign || step) && (
              <button type="button" className="ph-btn ph-btn--primary" disabled={disabled || sending}
                onClick={() => record(step?.action ?? "ASSIGN_TRUCK")}>
                {step?.label ?? "Assign truck"}
              </button>
            )}
            {step && <div>Event source: {step.source} simulator</div>}
            {load.status === "HELD" && <p>Release this load from the dispatch queue before starting batching.</p>}
            {!canAssign && !step && !load.truck_id && load.status !== "HELD" && (
              <p>This load has no simulator truck. Choose a queued load to demonstrate the delivery journey.</p>
            )}
          </div>
        )}
        {feedback && <p role="status" data-testid="sim-delivery-feedback">{feedback}</p>}
      </div>
    </section>
  );
}
