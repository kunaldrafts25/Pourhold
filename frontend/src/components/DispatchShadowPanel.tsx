import { useCallback, useEffect, useState } from "react";
import { listShadowReviews, reconcileShadowReview } from "../api/client";
import type { HealthResponse, ShadowReview } from "../types";

const sourceLabels = {
  contract_fixture: "Contract fixture",
  vendor_sandbox: "Vendor sandbox",
  plant_shadow: "Plant shadow",
};

export function DispatchShadowPanel({ token, source }: {
  token: string;
  source: NonNullable<HealthResponse["dispatch_shadow_source"]>;
}) {
  const [reviews, setReviews] = useState<ShadowReview[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const refresh = useCallback(async () => {
    setBusy(true);
    setError("");
    try {
      setReviews(await listShadowReviews(token));
    } catch {
      setError("Could not load dispatch reviews. Try refreshing the list.");
    } finally {
      setBusy(false);
    }
  }, [token]);
  useEffect(() => { void refresh(); }, [refresh]);

  async function checkSource(operationId: string) {
    setBusy(true);
    setError("");
    try {
      const updated = await reconcileShadowReview(token, operationId);
      setReviews((items) => items.map((item) => item.operation_id === operationId ? updated : item));
    } catch {
      setError("Could not reconcile this review. Hold status unknown.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="ph-card ph-shadow-panel" aria-label="External dispatch reviews" data-testid="dispatch-shadow">
      <div className="ph-card-head">
        <div>
          <h2 className="ph-card-title">Read-only dispatch reviews</h2>
          <div className="ph-shadow-source">Dispatch source: {sourceLabels[source]}</div>
        </div>
        <button className="ph-btn ph-btn--sm" disabled={busy} type="button" onClick={() => void refresh()}>Refresh reviews</button>
      </div>
      <div className="ph-card-body ph-stack" aria-live="polite">
        {error && <p className="ph-alert ph-alert--error" role="alert">{error}</p>}
        {reviews.length === 0 && !busy && !error && <p>No reviews recorded.</p>}
        {reviews.map((review) => (
          <article key={review.operation_id} className="ph-shadow-review">
            <h3>{review.external_order_id} / {review.external_load_id}</h3>
            <p>Review {review.operation_id} · {review.decision.toLowerCase().replaceAll("_", " ")}</p>
            {review.reconciliation_status === "HOLD_STATUS_UNKNOWN" && <p>Hold status unknown</p>}
            {review.last_observation && (
              <p>
                Last observed: {review.last_observation.status} · {review.last_observation.observed_at}
                {review.last_observation.provider_reference && ` · Source reference: ${review.last_observation.provider_reference}`}
              </p>
            )}
            <button className="ph-btn" disabled={busy} type="button"
              onClick={() => void checkSource(review.operation_id)}>Check source</button>
          </article>
        ))}
      </div>
    </section>
  );
}
