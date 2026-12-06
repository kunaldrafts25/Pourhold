import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  demoAdvanceBatching,
  demoDeliveryEvent,
  demoReset,
  dispatcherRelease,
  dispatcherRemindCase,
  dispatcherReschedule,
  getAuthMe,
  getHealth,
  getReceipt,
  getTrace,
  listCases,
  listOrders,
  PourHoldApiError,
  requestDemoToken,
} from "./api/client";
import { VoiceSocketClient, type WsConnectionStatus } from "./api/voiceSocket";
import { base64ToArrayBuffer, PcmAudioEngine } from "./audio/pcmAudio";
import {
  type CallerLatencyState,
  type CallerOutcomeState,
  CallerSessionView,
} from "./components/CallerSessionView";
import { DispatcherQueueView } from "./components/DispatcherQueueView";
import { DispatchShadowPanel } from "./components/DispatchShadowPanel";
import { OrderReviewSummary } from "./components/OrderReviewSummary";
import type {
  ActionProposalRecord,
  ActorContext,
  CallerSessionRecord,
  DemoPersona,
  DemoDeliveryRequest,
  FixtureMode,
  HealthResponse,
  LoadRecord,
  OrderView,
  ReviewCaseRecord,
  TraceResponse,
  WsServerEvent,
} from "./types";

type ViewTab = "caller" | "dispatcher";

const STORAGE_TOKEN_KEY = "pourhold_auth_token";
const STORAGE_VIEW_KEY = "pourhold_active_view";
const PENDING_HOLD_KEY = "pourhold_pending_hold";
const CALLER_ORDER_KEY = "pourhold_caller_order";
const QUEUE_REFRESH_MS = 4000;
const HOSTED_QUEUE_REFRESH_MS = 20000;
const QUEUE_READ_TIMEOUT_MS = 8000;

type PendingHold = Pick<ActionProposalRecord, "operation_id" | "order_id" | "session_id" | "proposal_id">;

function readPendingHold(): PendingHold | null {
  try {
    const saved = sessionStorage.getItem(PENDING_HOLD_KEY);
    return saved ? JSON.parse(saved) as PendingHold : null;
  } catch {
    return null;
  }
}

export function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);

  const [activeView, setActiveView] = useState<ViewTab>(() => {
    if (new URLSearchParams(location.search).get("view") === "dispatcher") return "dispatcher";
    const saved = sessionStorage.getItem(STORAGE_VIEW_KEY);
    return saved === "dispatcher" ? "dispatcher" : "caller";
  });

  const [token, setToken] = useState<string | null>(() =>
    sessionStorage.getItem(STORAGE_TOKEN_KEY)
  );
  const [actor, setActor] = useState<ActorContext | null>(null);
  const [authError, setAuthError] = useState<string | null>(null);
  const [manualTokenInput, setManualTokenInput] = useState("");
  const [showManualToken, setShowManualToken] = useState(false);
  const [switchingWorkspace, setSwitchingWorkspace] = useState(false);

  // Shared domain data
  const [orders, setOrders] = useState<OrderView[]>([]);
  const [cases, setCases] = useState<ReviewCaseRecord[]>([]);
  const [selectedOrderId, setSelectedOrderId] = useState(
    () => new URLSearchParams(location.search).get("order_id") || "RMC-417"
  );
  const [reviewTarget] = useState(() => new URLSearchParams(location.search));
  const [trace, setTrace] = useState<TraceResponse | null>(null);
  const [dispatchLoading, setDispatchLoading] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [dispatchError, setDispatchError] = useState<string | null>(null);
  const [dispatchFeedback, setDispatchFeedback] = useState<string | null>(null);
  const [queueStale, setQueueStale] = useState(false);
  const [queueReadError, setQueueReadError] = useState<string | null>(null);

  // Caller Voice WebSocket & Audio state
  const [wsStatus, setWsStatus] = useState<WsConnectionStatus>("DISCONNECTED");
  const [wsDetail, setWsDetail] = useState<string | null>(null);
  const [session, setSession] = useState<CallerSessionRecord | null>(null);
  const [partialTranscript, setPartialTranscript] = useState("");
  const [finalTranscript, setFinalTranscript] = useState("");
  const [assistantTranscript, setAssistantTranscript] = useState("");
  const [activeProposal, setActiveProposal] = useState<ActionProposalRecord | null>(null);
  const [invalidationNotice, setInvalidationNotice] = useState<string | null>(null);
  const [clarificationNotice, setClarificationNotice] = useState<string | null>(null);
  const [latestOutcome, setLatestOutcome] = useState<CallerOutcomeState | null>(null);
  const [outcomeNotice, setOutcomeNotice] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<CallerLatencyState>({
    e2eFirstAudioMs: null,
    confirmToCommitMs: null,
    simulated: true,
  });
  const [micActive, setMicActive] = useState(false);
  const [micError, setMicError] = useState<string | null>(null);

  const audioEngineRef = useRef<PcmAudioEngine | null>(null);
  const wsClientRef = useRef<VoiceSocketClient | null>(null);
  const wsTokenRef = useRef<string | null>(null);
  const pendingHoldRef = useRef<PendingHold | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const viewTokenRef = useRef<string | null>(token);
  const queueReadRef = useRef<AbortController | null>(null);

  const rememberPending = useCallback((proposal: PendingHold) => {
    const { operation_id, order_id, session_id, proposal_id } = proposal;
    const pending = { operation_id, order_id, session_id, proposal_id };
    pendingHoldRef.current = pending;
    sessionStorage.setItem(PENDING_HOLD_KEY, JSON.stringify(pending));
    setLatestOutcome(null);
    setOutcomeNotice("Hold outcome pending. Check the receipt if acknowledgment is interrupted.");
  }, []);

  const clearPending = useCallback(() => {
    pendingHoldRef.current = null;
    sessionStorage.removeItem(PENDING_HOLD_KEY);
    setOutcomeNotice(null);
  }, []);

  const getAudioEngine = (): PcmAudioEngine => {
    if (!audioEngineRef.current) {
      audioEngineRef.current = new PcmAudioEngine();
    }
    return audioEngineRef.current;
  };

  const resetCallerConversationUi = useCallback((simulated: boolean) => {
    setPartialTranscript("");
    setFinalTranscript("");
    setAssistantTranscript("");
    setActiveProposal(null);
    setInvalidationNotice(null);
    setClarificationNotice(null);
    setLatestOutcome(null);
    setTelemetry({
      e2eFirstAudioMs: null,
      confirmToCommitMs: null,
      simulated,
    });
  }, []);

  const refreshDomainData = useCallback(
    async (authToken: string, orderToTrace: string, restoreOutcomeIfEmpty: boolean, backgroundView?: ViewTab) => {
      if (authToken !== viewTokenRef.current || (backgroundView && queueReadRef.current)) return;
      queueReadRef.current?.abort();
      const controller = new AbortController();
      queueReadRef.current = controller;
      const isCurrent = () => queueReadRef.current === controller && authToken === viewTokenRef.current;
      const timeout = window.setTimeout(() => controller.abort(), QUEUE_READ_TIMEOUT_MS);
      if (!backgroundView) {
        setDispatchLoading(true);
        setDispatchError(null);
      }
      try {
        const [ordersRes, casesRes] = await Promise.all([
          listOrders(authToken, controller.signal),
          backgroundView === "caller" ? null : listCases(authToken, undefined, controller.signal),
        ]);
        const targetOrder =
          ordersRes.orders.find((o) => o.order_id === orderToTrace)?.order_id ||
          ordersRes.orders[0]?.order_id ||
          "";
        const traceRes = targetOrder && casesRes ? await getTrace(authToken, targetOrder, controller.signal) : null;
        if (!isCurrent()) return;
        setOrders(ordersRes.orders);
        if (casesRes) {
          setCases(casesRes.cases);
          setTrace(traceRes);
        }
        if (targetOrder) setSelectedOrderId(targetOrder);
        setQueueStale(false);
        setQueueReadError(null);

        if (traceRes && restoreOutcomeIfEmpty && !pendingHoldRef.current) {
          const latest = traceRes.receipts.filter(
            (receipt) => receipt.action_type === "HOLD_LOAD" && receipt.actor_id === ordersRes.actor.actor_id
          ).sort((a, b) => b.created_at.localeCompare(a.created_at))[0];
          if (latest) {
            const matchedCase = traceRes.cases.find((c) => c.case_id === latest.case_id) || null;
            setLatestOutcome((prev) => prev ?? {
              ok: latest.outcome === "COMMITTED",
              outcome: latest.outcome,
              reasonCode: latest.reason_code,
              receipt: latest,
              caseRecord: matchedCase,
              spokenMessage: latest.message,
            });
          }
        }
      } catch (err) {
        if (!isCurrent()) return;
        setQueueStale(true);
        if (backgroundView) return;
        setQueueReadError(err instanceof PourHoldApiError ? `${err.code}: ${err.message}` :
          controller.signal.aborted ? "Loading dispatch data timed out." : "Could not read dispatch data.");
      } finally {
        window.clearTimeout(timeout);
        controller.abort();
        if (queueReadRef.current === controller) {
          queueReadRef.current = null;
          if (!backgroundView) setDispatchLoading(false);
        }
      }
    },
    []
  );

  useEffect(() => {
    if (!actor || !token) return;
    const refreshVisibleQueue = () => {
      if (!document.hidden && navigator.onLine && !actionBusy) {
        void refreshDomainData(token, selectedOrderId, false, activeView);
      }
    };
    const markOffline = () => setQueueStale(true);
    const interval = window.setInterval(
      refreshVisibleQueue, health?.hosted_demo_enabled ? HOSTED_QUEUE_REFRESH_MS : QUEUE_REFRESH_MS,
    );
    window.addEventListener("online", refreshVisibleQueue);
    window.addEventListener("offline", markOffline);
    document.addEventListener("visibilitychange", refreshVisibleQueue);
    if (!navigator.onLine) markOffline();
    return () => {
      window.clearInterval(interval);
      window.removeEventListener("online", refreshVisibleQueue);
      window.removeEventListener("offline", markOffline);
      document.removeEventListener("visibilitychange", refreshVisibleQueue);
    };
  }, [actionBusy, activeView, actor, health?.hosted_demo_enabled, refreshDomainData, selectedOrderId, token]);

  const reconcileHold = useCallback(async (authToken: string, freshSession = false) => {
    const pending = pendingHoldRef.current;
    if (!pending) return;
    const isCurrent = () => pendingHoldRef.current === pending && viewTokenRef.current === authToken;
    setOutcomeNotice("Hold outcome unknown. Checking the backend receipt…");
    try {
      const { receipt, case: reviewCase } = await getReceipt(authToken, pending.operation_id);
      if (!isCurrent()) return;
      if (receipt.action_type !== "HOLD_LOAD" || receipt.operation_id !== pending.operation_id) {
        setOutcomeNotice("Hold outcome unknown. The backend returned a different receipt.");
        return;
      }
      clearPending();
      setLatestOutcome({
        ok: receipt.outcome === "COMMITTED",
        outcome: receipt.outcome,
        reasonCode: receipt.reason_code,
        receipt,
        caseRecord: reviewCase,
        spokenMessage: receipt.message,
      });
      await refreshDomainData(authToken, pending.order_id, false);
    } catch (err) {
      if (!isCurrent()) return;
      if (err instanceof PourHoldApiError && err.status === 404 && freshSession) {
        try {
          const currentTrace = await getTrace(authToken, pending.order_id);
          if (!isCurrent()) return;
          const proposal = currentTrace.proposals.find((item) => item.proposal_id === pending.proposal_id);
          if (!proposal || !["PENDING_CONFIRM", "CONFIRMED", "REJECTED"].includes(proposal.status)) {
            clearPending();
            setClarificationNotice("The previous offer is closed and has no hold receipt. Start a new request.");
            return;
          }
        } catch {
          // Leave the outcome unresolved when the trace cannot be checked.
        }
      }
      if (isCurrent()) setOutcomeNotice("Hold outcome unknown. Reconnect or check the receipt again.");
    }
  }, [clearPending, refreshDomainData]);

  const handleWsEvent = useCallback(
    (event: WsServerEvent) => {
      switch (event.type) {
        case "session_ready": {
          sessionIdRef.current = event.session?.session_id || null;
          setSession(event.session);
          setOrders(event.orders);
          if (wsTokenRef.current) void reconcileHold(wsTokenRef.current, true);
          setTelemetry((prev) => ({
            ...prev,
            simulated: event.voice_mode === "simulated",
          }));
          break;
        }
        case "partial_transcript": {
          setPartialTranscript(event.text);
          break;
        }
        case "final_transcript": {
          setPartialTranscript("");
          setFinalTranscript(event.text);
          setInvalidationNotice(null);
          setClarificationNotice(null);
          break;
        }
        case "assistant_transcript": {
          setAssistantTranscript(event.text);
          if (event.order) {
            const order = event.order;
            const obsoleteRead = queueReadRef.current;
            queueReadRef.current = null;
            obsoleteRead?.abort();
            setDispatchLoading(false);
            setOrders((previous) => previous.map((item) => item.order_id === order.order_id ? order : item));
            setSelectedOrderId(order.order_id);
            sessionStorage.setItem(CALLER_ORDER_KEY, order.order_id);
          }
          break;
        }
        case "proposal_ready": {
          clearPending();
          setActiveProposal(event.proposal);
          setSelectedOrderId(event.proposal.order_id);
          sessionStorage.setItem(CALLER_ORDER_KEY, event.proposal.order_id);
          setInvalidationNotice(null);
          setClarificationNotice(null);
          setAssistantTranscript(event.spoken_message);
          setOrders((prev) =>
            prev.map((o) => (o.order_id === event.order.order_id ? event.order : o))
          );
          if (event.timing?.e2e_first_audio_ms !== undefined && event.timing.e2e_first_audio_ms !== null) {
            const firstAudioMs = event.timing.e2e_first_audio_ms;
            setTelemetry((prev) => ({
              ...prev,
              e2eFirstAudioMs: firstAudioMs,
              simulated: Boolean(event.timing?.simulated),
            }));
          }
          break;
        }
        case "hold_confirmation_pending": {
          rememberPending(event);
          break;
        }
        case "hold_outcome": {
          if (event.ok && (event.receipt?.outcome !== "COMMITTED" ||
            event.receipt.action_type !== "HOLD_LOAD" || event.receipt.after_status !== "HELD")) {
            setOutcomeNotice("Hold outcome unknown. Check the backend receipt.");
            break;
          }
          if (pendingHoldRef.current && event.receipt &&
            pendingHoldRef.current.operation_id !== event.receipt.operation_id) break;
          clearPending();
          setActiveProposal(null);
          setInvalidationNotice(null);
          setClarificationNotice(null);
          setAssistantTranscript(event.spoken_message);
          setLatestOutcome({
            ok: event.ok,
            outcome: event.outcome,
            reasonCode: event.reason_code,
            receipt: event.receipt,
            caseRecord: event.case,
            spokenMessage: event.spoken_message,
            idempotentReplay: event.idempotent_replay,
          });
          if (event.order) {
            const updatedOrder = event.order;
            setOrders((prev) =>
              prev.map((o) => (o.order_id === updatedOrder.order_id ? updatedOrder : o))
            );
          }
          if (event.timing?.confirm_to_commit_ms !== undefined && event.timing.confirm_to_commit_ms !== null) {
            const commitMs = event.timing.confirm_to_commit_ms;
            setTelemetry((prev) => ({
              ...prev,
              confirmToCommitMs: commitMs,
              simulated: Boolean(event.timing?.simulated),
            }));
          }
          const currentToken = token || wsTokenRef.current;
          if (currentToken) {
            void refreshDomainData(currentToken, event.receipt?.order_id || selectedOrderId, false);
          }
          break;
        }
        case "proposal_invalidated": {
          setActiveProposal(null);
          setSession(event.session);
          setInvalidationNotice(event.message);
          setClarificationNotice(null);
          break;
        }
        case "clarification_or_refusal": {
          clearPending();
          if (event.proposal_invalidated) setActiveProposal(null);
          setClarificationNotice(event.spoken_message || event.message);
          setAssistantTranscript(event.spoken_message || event.message);
          break;
        }
        case "audio_chunk": {
          if (event.pcm_b64) {
            void getAudioEngine().enqueuePcm24k(base64ToArrayBuffer(event.pcm_b64)).catch(() => {
              setMicError("Audio playback failed. Reconnect or use the text controls.");
            });
          }
          break;
        }
        case "audio_flush": {
          getAudioEngine().flushPlayback();
          break;
        }
        case "assistant_prompt": {
          getAudioEngine().speakPrompt(event.text);
          break;
        }
        case "latency_metric": {
          setTelemetry((prev) => ({
            e2eFirstAudioMs:
              event.e2e_first_audio_ms !== null
                ? event.e2e_first_audio_ms
                : prev.e2eFirstAudioMs,
            confirmToCommitMs:
              event.confirm_to_commit_ms !== null
                ? event.confirm_to_commit_ms
                : prev.confirmToCommitMs,
            simulated: event.simulated,
          }));
          break;
        }
        case "error": {
          setClarificationNotice(`${event.code}: ${event.message}`);
          break;
        }
        case "pong":
          break;
      }
    },
    [clearPending, reconcileHold, refreshDomainData, rememberPending, selectedOrderId, token]
  );

  // Keep latest event handler ref so long-lived WS never calls stale callbacks
  const handleWsEventRef = useRef(handleWsEvent);
  useEffect(() => {
    handleWsEventRef.current = handleWsEvent;
  }, [handleWsEvent]);

  const connectCallerWs = useCallback((callerToken: string, forceReconnect: boolean) => {
    if (!forceReconnect && wsClientRef.current?.isOpen() && wsTokenRef.current === callerToken) {
      return;
    }
    if (wsClientRef.current) {
      wsClientRef.current.close();
      wsClientRef.current = null;
    }
    if (forceReconnect) {
      setActiveProposal(null);
    }
    wsTokenRef.current = callerToken;
    const client = new VoiceSocketClient({
      onStatusChange: (status, detail) => {
        setWsStatus(status);
        setWsDetail(detail || null);
        if (status === "DISCONNECTED" || status === "ERROR") {
          setActiveProposal(null);
          setSession(null);
          audioEngineRef.current?.stopCapture();
          audioEngineRef.current?.flushPlayback();
          setMicActive(false);
          if (pendingHoldRef.current) {
            setOutcomeNotice("Hold outcome unknown. Reconnect or check the receipt.");
          }
        }
      },
      onEvent: (ev) => handleWsEventRef.current(ev),
    });
    wsClientRef.current = client;
    client.connect(callerToken, pendingHoldRef.current?.session_id || sessionIdRef.current);
  }, []);

  const disconnectCallerWs = useCallback(() => {
    if (audioEngineRef.current) {
      audioEngineRef.current.stopCapture();
      audioEngineRef.current.flushPlayback();
      setMicActive(false);
    }
    if (wsClientRef.current) {
      wsClientRef.current.close();
      wsClientRef.current = null;
    }
    wsTokenRef.current = null;
    sessionIdRef.current = null;
    setSession(null);
    setActiveProposal(null);
  }, []);

  const applyAuthenticatedToken = useCallback(
    async (newToken: string, startVoice = true) => {
      setAuthError(null);
      const me = await getAuthMe(newToken);
      if (me.role === "caller" && !pendingHoldRef.current) pendingHoldRef.current = readPendingHold();
      if (viewTokenRef.current !== newToken) {
        disconnectCallerWs();
        setLatestOutcome(null);
        setOrders([]);
        setCases([]);
        setTrace(null);
      }
      viewTokenRef.current = newToken;
      sessionStorage.setItem(STORAGE_TOKEN_KEY, newToken);
      setToken(newToken);
      setActor(me);
      const requestedOrder = me.role === "dispatcher" && reviewTarget.get("view") === "dispatcher"
        ? reviewTarget.get("order_id")
        : me.role === "caller" ? sessionStorage.getItem(CALLER_ORDER_KEY) : null;
      await refreshDomainData(newToken, requestedOrder || selectedOrderId, true);
      if (viewTokenRef.current !== newToken) return me;
      if (me.role === "caller" && startVoice) {
        connectCallerWs(newToken, false);
      } else {
        disconnectCallerWs();
      }
      return me;
    },
    [connectCallerWs, disconnectCallerWs, refreshDomainData, reviewTarget, selectedOrderId]
  );

  // Initial startup: check /api/health, validate stored token, or fetch caller demo token if demo enabled
  useEffect(() => {
    let cancelled = false;
    async function boot() {
      try {
        const h = await getHealth();
        if (cancelled) {
          return;
        }
        setHealth(h);
        setTelemetry((prev) => ({ ...prev, simulated: h.voice_mode === "simulated" }));

        const savedToken = sessionStorage.getItem(STORAGE_TOKEN_KEY);
        if (savedToken && !h.public_demo_enabled) {
          try {
            await applyAuthenticatedToken(savedToken);
            return;
          } catch {
            sessionStorage.removeItem(STORAGE_TOKEN_KEY);
            if (!cancelled) {
              setToken(null);
              setActor(null);
            }
          }
        }

        if (h.demo_simulator_enabled) {
          const persona = h.public_demo_enabled && activeView === "dispatcher" ? "dispatcher_plant_01" : "caller_tower_b";
          const demo = await requestDemoToken(persona);
          if (!cancelled) {
            await applyAuthenticatedToken(demo.token, !h.public_demo_enabled);
          }
        }
      } catch (err) {
        if (!cancelled) {
          setBootError(err instanceof Error ? err.message : "Failed to initialize PourHold backend.");
        }
      }
    }
    void boot();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Cleanup audio & WS on page unload / unmount
  useEffect(() => {
    return () => {
      queueReadRef.current?.abort();
      wsClientRef.current?.close();
      void audioEngineRef.current?.dispose();
    };
  }, []);

  const handleSelectView = (view: ViewTab) => {
    setActiveView(view);
    sessionStorage.setItem(STORAGE_VIEW_KEY, view);
    if (token) {
      void refreshDomainData(token, selectedOrderId, false);
    }
  };

  const handleSwitchDemoPersona = async (persona: DemoPersona) => {
    setAuthError(null);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const res = await requestDemoToken(persona);
      await applyAuthenticatedToken(res.token, !health?.public_demo_enabled);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "Failed to switch demo persona.");
    }
  };

  const openWorkspace = async (view: ViewTab) => {
    if (!health?.public_demo_enabled) {
      handleSelectView(view);
      return;
    }
    if (view === activeView || switchingWorkspace || !actor) return;
    setSwitchingWorkspace(true);
    setAuthError(null);
    setDispatchFeedback(null);
    try {
      const persona = view === "caller" ? "caller_tower_b" : "dispatcher_plant_01";
      const demo = await requestDemoToken(persona);
      await applyAuthenticatedToken(demo.token, false);
      setActiveView(view);
      sessionStorage.setItem(STORAGE_VIEW_KEY, view);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "Could not switch workspaces.");
    } finally {
      setSwitchingWorkspace(false);
    }
  };

  const handleManualTokenSubmit = async (ev: FormEvent) => {
    ev.preventDefault();
    const trimmed = manualTokenInput.trim();
    if (!trimmed) {
      return;
    }
    setAuthError(null);
    try {
      await applyAuthenticatedToken(trimmed);
      setManualTokenInput("");
      setShowManualToken(false);
    } catch (err) {
      setAuthError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Invalid Bearer token."
      );
    }
  };

  const handleSignOut = () => {
    viewTokenRef.current = null;
    queueReadRef.current?.abort();
    setQueueStale(false);
    setQueueReadError(null);
    sessionStorage.removeItem(STORAGE_TOKEN_KEY);
    setToken(null);
    setActor(null);
    setOrders([]);
    setCases([]);
    setTrace(null);
    disconnectCallerWs();
    resetCallerConversationUi(health?.voice_mode === "simulated");
  };

  // Audio & WS handlers for CallerSessionView
  const handleStartMic = async () => {
    setMicError(null);
    try {
      const engine = getAudioEngine();
      await engine.startCapture((pcm16Le) => {
        wsClientRef.current?.sendPcm16Chunk(pcm16Le);
      });
      setMicActive(engine.isCapturing());
    } catch (err) {
      setMicActive(false);
      setMicError(
        err instanceof Error
          ? `${err.message} (Use Hinglish turn composer below.)`
          : "Microphone capture failed."
      );
    }
  };

  const handleStopMic = () => {
    getAudioEngine().stopCapture();
    setMicActive(false);
    wsClientRef.current?.sendAudioStreamEnd();
  };

  const handleReconnectWs = () => {
    if (token && actor?.role === "caller") {
      connectCallerWs(token, true);
    }
  };

  const handleBargeIn = () => {
    getAudioEngine().flushPlayback();
    wsClientRef.current?.sendBargeIn("caller_interrupted_test");
  };

  const handleSendTextTurn = (text: string) => {
    setInvalidationNotice(null);
    setClarificationNotice(null);
    if (activeProposal) rememberPending(activeProposal);
    if (!wsClientRef.current?.sendTextTurn(text)) {
      setClarificationNotice("Voice is disconnected. Reconnect and send a new turn.");
    }
  };

  const handleSendPartial = (text: string) => {
    wsClientRef.current?.sendPartialTranscript(text);
  };

  const handleExplicitConfirm = (proposal: ActionProposalRecord) => {
    rememberPending(proposal);
    wsClientRef.current?.sendExplicitConfirm(
      proposal.proposal_id,
      proposal.revision,
      proposal.operation_id
    );
  };

  // Dispatcher action handlers
  const handleSelectOrderTrace = (orderId: string) => {
    setSelectedOrderId(orderId);
    if (token) {
      void refreshDomainData(token, orderId, false);
    }
  };

  const handleReleaseLoad = async (load: LoadRecord, reason: string) => {
    if (!token) {
      return;
    }
    setActionBusy(true);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const res = await dispatcherRelease(token, load.load_id, load.version, reason);
      setDispatchFeedback(
        `${res.load.load_id} released (${res.receipt.before_status} -> ${res.receipt.after_status}) · Receipt ${res.receipt.receipt_code}`
      );
      await refreshDomainData(token, load.order_id, false);
    } catch (err) {
      setDispatchError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Release failed."
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleRescheduleLoad = async (
    load: LoadRecord,
    newWindow: string,
    reason: string,
    keepHeld: boolean
  ) => {
    if (!token) {
      return;
    }
    setActionBusy(true);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const res = await dispatcherReschedule(token, load.load_id, load.version, newWindow, {
        reason,
        keepHeld,
      });
      setDispatchFeedback(
        `${res.load.load_id} rescheduled to ${newWindow} (${res.receipt.before_status} -> ${res.receipt.after_status}) · Receipt ${res.receipt.receipt_code}`
      );
      await refreshDomainData(token, load.order_id, false);
    } catch (err) {
      setDispatchError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Reschedule failed."
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleRemindCase = async (reviewCase: ReviewCaseRecord, note: string) => {
    if (!token) {
      return;
    }
    setActionBusy(true);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const res = await dispatcherRemindCase(token, reviewCase.case_id, note);
      setDispatchFeedback(
        `Reminder recorded for ${res.case.case_id} (status: ${res.case.status}, count: ${res.case.reminder_count}) · Receipt ${res.receipt.receipt_code}`
      );
      await refreshDomainData(token, reviewCase.order_id, false);
    } catch (err) {
      setDispatchError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Reminder failed."
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleAdvanceBatching = async (load: LoadRecord) => {
    if (!token) {
      return;
    }
    setActionBusy(true);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const updated = await demoAdvanceBatching(token, load.load_id, load.version);
      setDispatchFeedback(
        `Simulator advanced ${updated.load_id} to ${updated.status} (v${updated.version}) at ${updated.batch_started_at}`
      );
      await refreshDomainData(token, load.order_id, false);
    } catch (err) {
      setDispatchError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Advance to BATCHING failed."
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleDeliveryEvent = async (load: LoadRecord, request: DemoDeliveryRequest) => {
    if (!token) throw new Error("Dispatcher session unavailable.");
    setActionBusy(true);
    try {
      const result = await demoDeliveryEvent(token, load.load_id, request);
      await refreshDomainData(token, load.order_id, false);
      return result;
    } finally {
      setActionBusy(false);
    }
  };

  const handleResetFixture = async (mode: FixtureMode) => {
    if (!token) {
      return;
    }
    setActionBusy(true);
    setDispatchError(null);
    setDispatchFeedback(null);
    try {
      const res = await demoReset(token, mode);
      setOrders(res.orders);
      sessionStorage.removeItem(CALLER_ORDER_KEY);
      resetCallerConversationUi(health?.voice_mode === "simulated");
      if (wsTokenRef.current && wsClientRef.current) {
        connectCallerWs(wsTokenRef.current, true);
      }
      setDispatchFeedback(`Fixture reset to '${mode}' mode.`);
      await refreshDomainData(token, "RMC-417", false);
    } catch (err) {
      setDispatchError(
        err instanceof PourHoldApiError ? `${err.code}: ${err.message}` : "Reset fixture failed."
      );
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <div className={`ph-app${health?.public_demo_enabled ? " ph-app--public" : ""}`}>
      <header className="ph-topbar">
        <div className="ph-topbar-inner">
          <div className="ph-brand">
            <span className="ph-brand-mark" aria-hidden="true"><i /><i /><i /></span>
            <div>
              <h1 className="ph-brand-title">PourHold</h1>
              <p className="ph-brand-sub">Concrete dispatch</p>
            </div>
          </div>

          <div className="ph-topbar-controls">
            {/* Two clearly separated views */}
            <nav className="ph-tabs" aria-label="Workspace Views">
              <button
                type="button"
                className={`ph-tab ${activeView === "caller" ? "active" : ""}`}
                onClick={() => void openWorkspace("caller")}
                disabled={switchingWorkspace}
                aria-current={activeView === "caller" ? "page" : undefined}
                data-testid="nav-tab-caller"
              >
                Caller Session
              </button>
              <button
                type="button"
                className={`ph-tab ${activeView === "dispatcher" ? "active" : ""}`}
                onClick={() => void openWorkspace("dispatcher")}
                disabled={switchingWorkspace}
                aria-current={activeView === "dispatcher" ? "page" : undefined}
                data-testid="nav-tab-dispatcher"
              >
                Dispatcher Queue
              </button>
            </nav>
            {(health?.demo_simulator_enabled || health?.hosted_demo_enabled) && (
              <span className="ph-source-label">{health.public_demo_enabled ? "Fictional dispatch · Public demo" : "Dispatch source: Simulator"}</span>
            )}

            {/* Compact Demo Login Selector / Token Auth */}
            {health && !health.public_demo_enabled && <div className={`ph-auth-selector${health.demo_simulator_enabled ? " ph-auth-selector--demo" : ""}`} role="region" aria-label="Authentication Selector">
              {health?.demo_simulator_enabled && (
                <select
                  aria-label="Demo Persona Login Selector"
                  className="ph-auth-select"
                  value={
                    actor?.actor_id === "caller_tower_b" || actor?.actor_id === "dispatcher_plant_01"
                      ? actor.actor_id
                      : ""
                  }
                  onChange={(e) => {
                    const val = e.target.value as DemoPersona;
                    if (val === "caller_tower_b" || val === "dispatcher_plant_01") {
                      void handleSwitchDemoPersona(val);
                    }
                  }}
                  data-testid="demo-persona-select"
                >
                  <option value="" disabled>
                    Choose demo role
                  </option>
                  <option value="caller_tower_b">Caller · Tower B</option>
                  <option value="dispatcher_plant_01">Dispatcher · PLANT-01</option>
                </select>
              )}

              {actor && (
                <span className="ph-actor-label" data-testid="active-actor-badge">
                  {actor.actor_id} ({actor.role})
                </span>
              )}

              {(!health?.demo_simulator_enabled || showManualToken || !actor) && (
                <form onSubmit={handleManualTokenSubmit} className="ph-auth-form">
                  <input
                    type="password"
                    className="ph-token-input"
                    value={manualTokenInput}
                    onChange={(e) => setManualTokenInput(e.target.value)}
                    placeholder={health?.hosted_demo_enabled ? "Workspace access token" : "Paste Bearer token"}
                    aria-label="Bearer authorization token"
                    data-testid="manual-token-input"
                  />
                  <button type="submit" className="ph-btn ph-btn--sm ph-btn--primary" data-testid="btn-token-login">
                    Sign In
                  </button>
                </form>
              )}

              {health?.demo_simulator_enabled && (
                <button
                  type="button"
                  className="ph-btn ph-btn--sm"
                  onClick={() => setShowManualToken((v) => !v)}
                  data-testid="btn-toggle-manual-token"
                >
                  {showManualToken ? "Hide Token" : "Token"}
                </button>
              )}

              {actor && (
                <button
                  type="button"
                  className="ph-btn ph-btn--sm"
                  onClick={handleSignOut}
                  data-testid="btn-sign-out"
                >
                  Sign Out
                </button>
              )}
            </div>}
          </div>
        </div>
      </header>

      <main className="ph-main">
        {health?.public_demo_enabled && (
          <section className="ph-workspace-intro" aria-labelledby="ph-workspace-title">
            <div>
              <span className="ph-workspace-site">{activeView === "caller" ? "Tower B · Site office" : "Plant 01 · Dispatch desk"}</span>
              <h2 id="ph-workspace-title">{activeView === "caller" ? "Voice dispatch" : "Plant queue"}</h2>
              <p>{activeView === "caller"
                ? "Check a delivery or pause a specific load before batching."
                : "Review holds, release a load, and track a truck through delivery."}</p>
            </div>
            <div className="ph-workspace-example">
              <span>{activeView === "caller" ? "Try a voice request" : "Review the sample order"}</span>
              <strong>{activeView === "caller" ? "“RMC-417, load 2 hold karo.”" : "RMC-417 · Tower B"}</strong>
              <small>{activeView === "caller"
                ? "Connect voice, then speak or type. Check the exact load before confirming."
                : "Hold and release receipts stay visible while this demo workspace is active."}</small>
            </div>
          </section>
        )}
        {health?.hosted_demo_enabled && !actor && (
          <section className="ph-welcome" aria-labelledby="ph-welcome-title">
            <div>
              <p className="ph-welcome-kicker">Dispatch workspace</p>
              <h2 id="ph-welcome-title">Keep every load in view.</h2>
              <p>Check a delivery or request a hold by voice. Review the queue, authorize dispatch, and track each delivery from the dispatcher workspace.</p>
              <button type="button" className="ph-btn ph-btn--primary"
                onClick={() => document.querySelector<HTMLInputElement>(".ph-token-input")?.focus()}>
                Enter access token
              </button>
            </div>
            <dl>
              <div><dt>Voice</dt><dd>{health.voice_mode === "gemini" ? "Gemini Live" : "Simulated"}</dd></div>
              <div><dt>Dispatch data</dt><dd>Fictional demo loads</dd></div>
            </dl>
          </section>
        )}
        {bootError && (
          <div className="ph-alert ph-alert--error" role="alert">
            Backend connection failed: {bootError}
            <button type="button" className="ph-btn ph-btn--sm" onClick={() => location.reload()}>Retry connection</button>
          </div>
        )}

        {authError && (
          <div className="ph-alert ph-alert--error" role="alert" style={{ marginBottom: 14 }}>
            {authError}
          </div>
        )}

        {actor && token && queueStale && (
          <div className="ph-alert ph-alert--warn" role="status" data-testid="queue-sync-warning">
            Dispatch updates are delayed. Showing the last known state.
            {queueReadError && <span> {queueReadError}</span>}
            <button type="button" className="ph-btn ph-btn--sm" disabled={dispatchLoading}
              onClick={() => void refreshDomainData(token, selectedOrderId, false)}>
              Retry dispatch refresh
            </button>
          </div>
        )}

        {health && (!health.public_demo_enabled || actor?.role === "caller") && (!health.hosted_demo_enabled || actor) && activeView === "caller" && (
          <CallerSessionView
            health={health.public_demo_enabled && wsStatus === "CONNECTED" && session
              ? { ...health, voice_mode: telemetry.simulated ? "simulated" : "gemini" }
              : health}
            actor={actor}
            wsStatus={wsStatus}
            wsDetail={wsDetail}
            session={session}
            orders={orders}
            selectedOrderId={selectedOrderId}
            partialTranscript={partialTranscript}
            finalTranscript={finalTranscript}
            assistantTranscript={assistantTranscript}
            activeProposal={activeProposal}
            invalidationNotice={invalidationNotice}
            clarificationNotice={clarificationNotice || dispatchError}
            latestOutcome={latestOutcome}
            outcomeNotice={outcomeNotice}
            onCheckReceipt={() => token && void reconcileHold(token)}
            telemetry={telemetry}
            micActive={micActive}
            micError={micError}
            onStartMic={() => void handleStartMic()}
            onStopMic={handleStopMic}
            onReconnect={handleReconnectWs}
            onSendTextTurn={handleSendTextTurn}
            onSendPartial={handleSendPartial}
            onBargeIn={handleBargeIn}
            onExplicitConfirm={handleExplicitConfirm}
            onRefreshOrders={() => token && void refreshDomainData(token, selectedOrderId, false)}
            onSwitchToCallerDemo={() => void handleSwitchDemoPersona("caller_tower_b")}
          />
        )}

        {health && (!health.public_demo_enabled || actor?.role === "dispatcher") && (!health.hosted_demo_enabled || actor) && activeView === "dispatcher" && (
          <DispatcherQueueView
            health={health}
            actor={actor}
            orders={orders}
            cases={cases}
            selectedOrderId={selectedOrderId}
            reviewCaseId={actor?.role === "dispatcher" ? reviewTarget.get("case_id") : null}
            reviewLoadId={actor?.role === "dispatcher" ? reviewTarget.get("load_id") : null}
            trace={trace}
            orderReview={health.dispatcher_assistant_enabled && actor?.role === "dispatcher" && token && orders.some(
              (order) => order.order_id === selectedOrderId,
            ) ? <OrderReviewSummary key={selectedOrderId} token={token} orderId={selectedOrderId} trace={trace} /> : null}
            loading={dispatchLoading}
            actionBusy={actionBusy}
            queueStale={queueStale}
            errorBanner={dispatchError}
            actionFeedback={dispatchFeedback}
            onSelectOrder={handleSelectOrderTrace}
            onRefresh={() => token && void refreshDomainData(token, selectedOrderId, false)}
            onReleaseLoad={handleReleaseLoad}
            onRescheduleLoad={handleRescheduleLoad}
            onRemindCase={handleRemindCase}
            onAdvanceBatching={handleAdvanceBatching}
            onDeliveryEvent={handleDeliveryEvent}
            onResetFixture={handleResetFixture}
            onSwitchToDispatcherDemo={() => void handleSwitchDemoPersona("dispatcher_plant_01")}
          />
        )}
        {health?.dispatch_shadow_source && activeView === "dispatcher" && token && actor?.role === "dispatcher" && (
          <DispatchShadowPanel key={token} token={token} source={health.dispatch_shadow_source} />
        )}
      </main>
    </div>
  );
}
export default App;
