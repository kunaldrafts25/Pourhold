import type {
  ActorContext,
  ApiErrorPayload,
  CasesListResponse,
  CaseStatus,
  DemoDeliveryRequest,
  DemoDeliveryResponse,
  DemoPersona,
  DemoTokenResponse,
  DispatcherActionResponse,
  FixtureMode,
  HealthResponse,
  LoadRecord,
  OrderDetailResponse,
  OrdersListResponse,
  ReceiptDetailResponse,
  RemindCaseResponse,
  ShadowReview,
  TraceResponse,
} from "../types";

export class PourHoldApiError extends Error {
  public readonly status: number;
  public readonly code: string;
  public readonly reasonCode: string;
  public readonly spokenMessage?: string;
  public readonly payload: ApiErrorPayload;

  constructor(status: number, payload: ApiErrorPayload) {
    super(payload.message || payload.code || `HTTP ${status}`);
    this.name = "PourHoldApiError";
    this.status = status;
    this.code = payload.code || "API_ERROR";
    this.reasonCode = payload.reason_code || this.code;
    this.spokenMessage = payload.spoken_message;
    this.payload = payload;
  }
}

async function apiFetch<T>(
  path: string,
  options: RequestInit = {},
  token?: string | null
): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (!headers.has("Content-Type") && options.body) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const response = await fetch(path, {
    ...options,
    headers,
  });

  const contentType = response.headers.get("content-type") || "";
  const isJson = contentType.includes("application/json");
  const data = isJson ? await response.json() : null;

  if (!response.ok) {
    const errPayload: ApiErrorPayload =
      data && typeof data === "object"
        ? {
            ok: false,
            code: String((data as Record<string, unknown>).code || `HTTP_${response.status}`),
            reason_code: String(
              (data as Record<string, unknown>).reason_code ||
                (data as Record<string, unknown>).code ||
                `HTTP_${response.status}`
            ),
            message: String(
              (data as Record<string, unknown>).message || response.statusText || "Request failed"
            ),
            ...(data as Record<string, unknown>),
          }
        : {
            ok: false,
            code: `HTTP_${response.status}`,
            reason_code: `HTTP_${response.status}`,
            message: response.statusText || `Request failed with HTTP ${response.status}`,
          };
    throw new PourHoldApiError(response.status, errPayload);
  }

  return data as T;
}

export function getHealth(): Promise<HealthResponse> {
  return apiFetch<HealthResponse>("/api/health");
}

export function requestOrderReview(token: string, orderId: string, signal: AbortSignal) {
  return apiFetch<{ order_id: string; summary: string }>(
    `/api/traces/${encodeURIComponent(orderId)}/review-summary`,
    { method: "POST", signal },
    token,
  );
}

export function listShadowReviews(token: string): Promise<ShadowReview[]> {
  return apiFetch("/api/dispatch-shadow/reviews", {}, token);
}

export function reconcileShadowReview(token: string, operationId: string): Promise<ShadowReview> {
  return apiFetch(
    `/api/dispatch-shadow/reviews/${encodeURIComponent(operationId)}/reconcile`,
    { method: "POST" },
    token,
  );
}

export function getAuthMe(token: string): Promise<ActorContext> {
  return apiFetch<ActorContext>("/api/auth/me", { method: "GET" }, token);
}

export function requestDemoToken(persona: DemoPersona): Promise<DemoTokenResponse> {
  return apiFetch<DemoTokenResponse>("/api/auth/demo-token", {
    method: "POST",
    body: JSON.stringify({ persona }),
  });
}

export function listOrders(token: string, signal?: AbortSignal): Promise<OrdersListResponse> {
  return apiFetch<OrdersListResponse>("/api/orders", { cache: "no-store", signal }, token);
}

export function getOrderDetail(token: string, orderId: string): Promise<OrderDetailResponse> {
  return apiFetch<OrderDetailResponse>(`/api/orders/${encodeURIComponent(orderId)}`, { method: "GET" }, token);
}

export function listCases(
  token: string,
  params?: { status?: CaseStatus; orderId?: string },
  signal?: AbortSignal
): Promise<CasesListResponse> {
  const qs = new URLSearchParams();
  if (params?.status) {
    qs.set("status", params.status);
  }
  if (params?.orderId) {
    qs.set("order_id", params.orderId);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return apiFetch<CasesListResponse>(`/api/cases${suffix}`, { cache: "no-store", signal }, token);
}

export function getTrace(token: string, orderId: string, signal?: AbortSignal): Promise<TraceResponse> {
  return apiFetch<TraceResponse>(`/api/traces/${encodeURIComponent(orderId)}`, { cache: "no-store", signal }, token);
}

export function getReceipt(token: string, operationIdOrCode: string): Promise<ReceiptDetailResponse> {
  return apiFetch<ReceiptDetailResponse>(
    `/api/receipts/${encodeURIComponent(operationIdOrCode)}`,
    { method: "GET" },
    token
  );
}

export function dispatcherRelease(
  token: string,
  loadId: string,
  expectedVersion: number,
  reason?: string
): Promise<DispatcherActionResponse> {
  return apiFetch<DispatcherActionResponse>(
    `/api/dispatcher/loads/${encodeURIComponent(loadId)}/release`,
    {
      method: "POST",
      body: JSON.stringify({
        expected_version: expectedVersion,
        reason: reason?.trim() || undefined,
      }),
    },
    token
  );
}

export function dispatcherReschedule(
  token: string,
  loadId: string,
  expectedVersion: number,
  newScheduledWindow: string,
  options?: { reason?: string; keepHeld?: boolean }
): Promise<DispatcherActionResponse> {
  return apiFetch<DispatcherActionResponse>(
    `/api/dispatcher/loads/${encodeURIComponent(loadId)}/reschedule`,
    {
      method: "POST",
      body: JSON.stringify({
        expected_version: expectedVersion,
        new_scheduled_window: newScheduledWindow,
        reason: options?.reason?.trim() || undefined,
        keep_held: Boolean(options?.keepHeld),
      }),
    },
    token
  );
}

export function dispatcherRemindCase(
  token: string,
  caseId: string,
  note?: string
): Promise<RemindCaseResponse> {
  return apiFetch<RemindCaseResponse>(
    `/api/dispatcher/cases/${encodeURIComponent(caseId)}/remind`,
    {
      method: "POST",
      body: JSON.stringify({ note: note?.trim() || undefined }),
    },
    token
  );
}

export function demoAdvanceBatching(
  token: string,
  loadId: string,
  expectedVersion?: number
): Promise<LoadRecord> {
  return apiFetch<LoadRecord>(
    `/api/demo/loads/${encodeURIComponent(loadId)}/batching`,
    {
      method: "POST",
      body: JSON.stringify(
        expectedVersion !== undefined ? { expected_version: expectedVersion } : {}
      ),
    },
    token
  );
}

export function demoDeliveryEvent(token: string, loadId: string, request: DemoDeliveryRequest): Promise<DemoDeliveryResponse> {
  return apiFetch(`/api/demo/loads/${encodeURIComponent(loadId)}/delivery-events`, {
    method: "POST", body: JSON.stringify(request), signal: AbortSignal.timeout(8000),
  }, token);
}

export function demoReset(token: string, mode: FixtureMode = "standard"): Promise<OrdersListResponse> {
  return apiFetch<OrdersListResponse>(
    "/api/demo/reset",
    {
      method: "POST",
      body: JSON.stringify({ mode }),
    },
    token
  );
}
