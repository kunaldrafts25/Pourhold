import { useEffect, useRef, useState } from "react";
import { PourHoldApiError, requestOrderReview } from "../api/client";
import type { TraceResponse } from "../types";

export function OrderReviewSummary({ token, orderId, trace }: { token: string; orderId: string; trace: TraceResponse | null }) {
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState("");
  const [error, setError] = useState("");
  useEffect(() => () => request.current?.abort(), []);
  const matchingTrace = trace?.order.order_id === orderId ? trace : null;
  const openReviews = matchingTrace?.cases.filter((item) => item.status !== "RESOLVED").length;
  const receipts = matchingTrace?.receipts ?? [];
  const latestReceipt = receipts[receipts.length - 1];

  const summarize = async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    setResult("");
    try {
      const review = await requestOrderReview(token, orderId, controller.signal);
      if (review.order_id !== orderId) throw new Error("Unexpected order");
      if (!controller.signal.aborted) setResult(review.summary);
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof PourHoldApiError ? err.message : "The assistant could not connect. Retry or use the order history.");
      }
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  };

  return (
    <section className="ph-card" aria-label="Dispatch assistant" data-testid="dispatch-assistant">
      <div className="ph-card-head">
        <h2 className="ph-card-title">Dispatch assistant</h2>
        <span className="ph-source-label">Read-only · Agent Runtime</span>
      </div>
      <div className="ph-card-body ph-stack">
        <p className="ph-review-scope">Get a shift handoff for <strong>{orderId}</strong> from its dispatch history.</p>
        {matchingTrace && (
          <dl className="ph-review-facts" aria-label="Current recorded facts">
            <div><dt>Open reviews</dt><dd>{openReviews}</dd></div>
            <div><dt>Latest receipt</dt><dd>{latestReceipt ? <a href="#order-history">{latestReceipt.receipt_code}</a> : "None recorded"}</dd></div>
          </dl>
        )}
        <button type="button" className="ph-btn ph-btn--primary" disabled={busy} onClick={() => void summarize()}>
          {busy ? "Reading order…" : error ? "Retry summary" : result ? "Refresh summary" : "Summarize order"}
        </button>
        <div aria-live="polite" aria-atomic="true">
          {busy && <p className="ph-review-scope" role="status">The assistant is checking the order trace. The queue remains available.</p>}
          {error && <p className="ph-alert ph-alert--warn" role="status">{error}</p>}
          {result && <p className="ph-review-summary" data-testid="dispatch-review-summary">{result}</p>}
        </div>
      </div>
    </section>
  );
}
