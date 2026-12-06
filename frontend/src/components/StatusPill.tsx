import type { CaseStatus, LoadStatus, ReceiptOutcome } from "../types";

type BadgeStatus = LoadStatus | CaseStatus | ReceiptOutcome | string;

const STATUS_LABELS: Record<string, { symbol: string; className: string }> = {
  IN_TRANSIT: { symbol: "▸", className: "ph-status-pill--IN_TRANSIT" },
  HELD: { symbol: "■", className: "ph-status-pill--HELD" },
  QUEUED: { symbol: "◦", className: "ph-status-pill--QUEUED" },
  BATCHING: { symbol: "✕", className: "ph-status-pill--BATCHING" },
  LOADED: { symbol: "▸", className: "ph-status-pill--IN_TRANSIT" },
  DISPATCH_AUTHORIZED: { symbol: "✓", className: "ph-status-pill--RELEASED" },
  AT_SITE: { symbol: "▸", className: "ph-status-pill--IN_TRANSIT" },
  DISCHARGING: { symbol: "▸", className: "ph-status-pill--IN_TRANSIT" },
  REJECTED: { symbol: "✕", className: "ph-status-pill--REJECTED" },
  COMMITTED: { symbol: "✓", className: "ph-status-pill--RELEASED" },
  RELEASED: { symbol: "✓", className: "ph-status-pill--RELEASED" },
  RESOLVED: { symbol: "✓", className: "ph-status-pill--RESOLVED" },
  OVERDUE: { symbol: "!", className: "ph-status-pill--BATCHING" },
  OPEN: { symbol: "•", className: "ph-status-pill--HELD" },
  DELIVERED: { symbol: "✓", className: "ph-status-pill--IN_TRANSIT" },
  CANCELLED: { symbol: "—", className: "ph-status-pill--QUEUED" },
};

export function StatusPill({ status }: { status: BadgeStatus }) {
  const cfg = STATUS_LABELS[status] || { symbol: "•", className: "ph-status-pill--QUEUED" };
  return (
    <span className={`ph-status-pill ${cfg.className}`} data-status={status}>
      <span aria-hidden="true">{cfg.symbol}</span>
      <span>{status}</span>
    </span>
  );
}

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  return parsed.toISOString().replace("T", " ").replace(/\.\d+Z$/, " UTC");
}
