import type { WsServerEvent } from "../types";

export type WsConnectionStatus = "DISCONNECTED" | "CONNECTING" | "CONNECTED" | "ERROR";

export interface VoiceSocketCallbacks {
  onStatusChange: (status: WsConnectionStatus, detail?: string) => void;
  onEvent: (event: WsServerEvent) => void;
}

export class VoiceSocketClient {
  private ws: WebSocket | null = null;
  private pingTimer: number | null = null;
  private closedManually = false;

  constructor(private readonly callbacks: VoiceSocketCallbacks) {}

  public connect(token: string, sessionId?: string | null): void {
    this.close();
    this.closedManually = false;
    this.callbacks.onStatusChange("CONNECTING");

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${protocol}//${window.location.host}/ws/voice`;
    const ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";
    this.ws = ws;

    ws.onopen = () => {
      if (this.ws !== ws) {
        return;
      }
      ws.send(
        JSON.stringify({
          type: "auth",
          token,
          ...(sessionId ? { session_id: sessionId } : {}),
        })
      );
      this.startPingLoop();
    };

    ws.onmessage = (msgEvent) => {
      if (this.ws !== ws) {
        return;
      }
      if (typeof msgEvent.data !== "string") {
        return;
      }
      try {
        const parsed = JSON.parse(msgEvent.data) as WsServerEvent;
        if (parsed.type === "session_ready") this.callbacks.onStatusChange("CONNECTED");
        this.callbacks.onEvent(parsed);
      } catch {
        this.callbacks.onEvent({
          type: "error",
          code: "INVALID_WS_FRAME",
          message: "Received malformed WebSocket JSON frame.",
        });
      }
    };

    ws.onerror = () => {
      if (this.ws !== ws) {
        return;
      }
      this.callbacks.onStatusChange("ERROR", "WebSocket transport error.");
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) {
        return;
      }
      this.stopPingLoop();
      this.ws = null;
      if (this.closedManually) {
        this.callbacks.onStatusChange("DISCONNECTED");
      } else {
        const reason = ev.reason || (ev.code === 4401 || ev.code === 4403 ? "Unauthorized" : "Connection closed");
        this.callbacks.onStatusChange("DISCONNECTED", reason);
      }
    };
  }

  public isOpen(): boolean {
    return this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  public sendJson(payload: Record<string, unknown>): boolean {
    if (!this.isOpen() || !this.ws) {
      return false;
    }
    this.ws.send(JSON.stringify(payload));
    return true;
  }

  public sendPcm16Chunk(buffer: ArrayBuffer): boolean {
    if (!this.isOpen() || !this.ws) {
      return false;
    }
    this.ws.send(buffer);
    return true;
  }

  public sendTextTurn(text: string, orderId?: string): boolean {
    return this.sendJson({
      type: "text_turn",
      text,
      ...(orderId ? { order_id: orderId } : {}),
    });
  }

  public sendPartialTranscript(text: string): boolean {
    return this.sendJson({ type: "partial_transcript", text });
  }

  public sendBargeIn(reason = "caller_interrupted"): boolean {
    return this.sendJson({ type: "barge_in", reason });
  }

  public sendExplicitConfirm(
    proposalId: string,
    revision: number,
    operationId: string,
    transcript?: string
  ): boolean {
    return this.sendJson({
      type: "confirm_explicit",
      proposal_id: proposalId,
      revision,
      operation_id: operationId,
      ...(transcript ? { transcript } : {}),
    });
  }

  public sendAudioStreamEnd(): boolean {
    return this.sendJson({ type: "audio_stream_end" });
  }

  public close(): void {
    this.closedManually = true;
    this.stopPingLoop();
    if (this.ws) {
      const target = this.ws;
      this.ws = null;
      try {
        target.close();
      } catch {
        // ignore close errors
      }
    }
    this.callbacks.onStatusChange("DISCONNECTED");
  }

  private startPingLoop(): void {
    this.stopPingLoop();
    this.pingTimer = window.setInterval(() => {
      this.sendJson({ type: "ping" });
    }, 25000);
  }

  private stopPingLoop(): void {
    if (this.pingTimer !== null) {
      window.clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }
}
