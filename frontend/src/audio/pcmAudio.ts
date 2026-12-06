/**
 * Gesture-started Web Audio capture (16 kHz mono signed 16-bit LE PCM via AudioWorklet)
 * and playback (24 kHz mono signed 16-bit LE PCM) with instant flush on barge-in.
 */

export const INPUT_SAMPLE_RATE = 16000;
export const OUTPUT_SAMPLE_RATE = 24000;

export class PcmAudioEngine {
  private audioCtx: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private silentSink: GainNode | null = null;
  private workletLoaded = false;

  private activeSources = new Set<AudioBufferSourceNode>();
  private nextPlaybackTime = 0;
  private capturing = false;
  private captureGeneration = 0;
  private playbackGeneration = 0;

  public isCapturing(): boolean {
    return this.capturing;
  }

  public async ensureAudioContext(): Promise<AudioContext> {
    if (!this.audioCtx || this.audioCtx.state === "closed") {
      this.audioCtx = new AudioContext();
      this.workletLoaded = false;
    }
    if (this.audioCtx.state === "suspended") {
      await this.audioCtx.resume();
    }
    return this.audioCtx;
  }

  public async startCapture(onPcmChunk: (pcm16Le: ArrayBuffer) => void): Promise<void> {
    if (this.capturing) {
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("Microphone capture is unavailable in this browser context.");
    }

    const generation = ++this.captureGeneration;
    const ctx = await this.ensureAudioContext();
    if (!ctx.audioWorklet) {
      throw new Error("AudioWorklet is not supported in this browser.");
    }

    if (!this.workletLoaded) {
      await ctx.audioWorklet.addModule("/pcm-capture-processor.js");
      this.workletLoaded = true;
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    if (generation !== this.captureGeneration) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }

    this.mediaStream = stream;
    this.sourceNode = ctx.createMediaStreamSource(stream);
    this.workletNode = new AudioWorkletNode(ctx, "pcm-capture-processor", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      channelCount: 1,
      processorOptions: { targetSampleRate: INPUT_SAMPLE_RATE },
    });

    this.workletNode.port.onmessage = (event: MessageEvent<ArrayBuffer>) => {
      if (this.capturing && event.data instanceof ArrayBuffer) {
        onPcmChunk(event.data);
      }
    };

    // Connect through a zero-gain node so Chrome keeps the AudioWorklet running without mic feedback.
    this.silentSink = ctx.createGain();
    this.silentSink.gain.value = 0;

    this.sourceNode.connect(this.workletNode);
    this.workletNode.connect(this.silentSink);
    this.silentSink.connect(ctx.destination);
    this.capturing = true;
  }

  public stopCapture(): void {
    this.captureGeneration += 1;
    this.capturing = false;
    if (this.workletNode) {
      try {
        this.workletNode.port.postMessage({ type: "stop" });
      } catch {
        // ignore already closed port
      }
      this.workletNode.port.onmessage = null;
      this.workletNode.disconnect();
      this.workletNode = null;
    }
    if (this.sourceNode) {
      this.sourceNode.disconnect();
      this.sourceNode = null;
    }
    if (this.silentSink) {
      this.silentSink.disconnect();
      this.silentSink = null;
    }
    if (this.mediaStream) {
      for (const track of this.mediaStream.getTracks()) {
        track.stop();
      }
      this.mediaStream = null;
    }
  }

  /**
   * Queue a raw 24 kHz mono signed 16-bit little-endian PCM chunk for gapless playback.
   */
  public async enqueuePcm24k(buffer: ArrayBuffer): Promise<void> {
    if (buffer.byteLength < 2) {
      return;
    }
    const generation = this.playbackGeneration;
    const ctx = await this.ensureAudioContext();
    if (generation !== this.playbackGeneration) return;
    const byteLength = buffer.byteLength - (buffer.byteLength % 2);
    if (byteLength <= 0) {
      return;
    }

    const view = new DataView(buffer, 0, byteLength);
    const sampleCount = byteLength / 2;
    const audioBuffer = ctx.createBuffer(1, sampleCount, OUTPUT_SAMPLE_RATE);
    const channelData = audioBuffer.getChannelData(0);

    for (let i = 0; i < sampleCount; i += 1) {
      const s = view.getInt16(i * 2, true);
      channelData[i] = s < 0 ? s / 32768 : s / 32767;
    }

    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(ctx.destination);

    const now = ctx.currentTime;
    const startAt = Math.max(now + 0.015, this.nextPlaybackTime);
    this.nextPlaybackTime = startAt + audioBuffer.duration;

    this.activeSources.add(source);
    source.onended = () => {
      this.activeSources.delete(source);
      source.disconnect();
    };
    source.start(startAt);
  }

  /**
   * Immediately stops all scheduled/playing 24 kHz audio (used on barge-in interruption).
   */
  public flushPlayback(): void {
    this.playbackGeneration += 1;
    window.speechSynthesis?.cancel();
    for (const source of this.activeSources) {
      try {
        source.stop(0);
      } catch {
        // ignore if already stopped
      }
      try {
        source.disconnect();
      } catch {
        // ignore disconnect errors
      }
    }
    this.activeSources.clear();
    this.nextPlaybackTime = 0;
  }

  public speakPrompt(text: string): void {
    if (!window.speechSynthesis || typeof SpeechSynthesisUtterance === "undefined") return;
    const prompt = new SpeechSynthesisUtterance(text);
    prompt.lang = "en-IN";
    window.speechSynthesis.cancel();
    window.speechSynthesis.speak(prompt);
  }

  public async dispose(): Promise<void> {
    this.stopCapture();
    this.flushPlayback();
    if (this.audioCtx && this.audioCtx.state !== "closed") {
      await this.audioCtx.close();
    }
    this.audioCtx = null;
    this.workletLoaded = false;
  }
}

export function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

export function base64ToArrayBuffer(b64: string): ArrayBuffer {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}
