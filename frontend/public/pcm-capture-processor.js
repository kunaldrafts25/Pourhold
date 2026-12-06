/**
 * AudioWorkletProcessor that captures mono Float32 microphone input at the
 * browser's native sampleRate, resamples incrementally to 16,000 Hz, and emits
 * signed 16-bit little-endian PCM chunks (640 samples = 40 ms per packet).
 */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const targetRate = options?.processorOptions?.targetSampleRate || 16000;
    this.targetRate = targetRate;
    this.chunkSamples = Math.max(320, Math.round(targetRate * 0.04)); // 40ms @ 16kHz = 640 samples
    this.ratio = sampleRate / this.targetRate;
    this.sourceCursor = 0;
    this.lastSample = 0;
    this.outBuffer = new Int16Array(this.chunkSamples);
    this.outOffset = 0;
    this.stopped = false;

    this.port.onmessage = (event) => {
      if (event.data && event.data.type === "stop") {
        this.stopped = true;
      }
    };
  }

  process(inputs) {
    if (this.stopped) {
      return false;
    }
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) {
      return true;
    }

    const channel = input[0];
    const len = channel.length;

    if (sampleRate === this.targetRate) {
      for (let i = 0; i < len; i += 1) {
        this.pushSample(channel[i]);
      }
      return true;
    }

    // Linear interpolation across consecutive 128-frame render quanta
    let pos = this.sourceCursor;
    while (pos < len) {
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const s0 = idx < 0 ? this.lastSample : channel[idx];
      const s1 = idx + 1 < len ? channel[idx + 1] : channel[len - 1];
      const interp = s0 + (s1 - s0) * frac;
      this.pushSample(interp);
      pos += this.ratio;
    }

    this.sourceCursor = pos - len;
    this.lastSample = channel[len - 1];
    return true;
  }

  pushSample(sample) {
    const clamped = Math.max(-1, Math.min(1, sample));
    const int16 = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
    this.outBuffer[this.outOffset] = int16;
    this.outOffset += 1;

    if (this.outOffset >= this.chunkSamples) {
      const copy = new Int16Array(this.outBuffer);
      this.port.postMessage(copy.buffer, [copy.buffer]);
      this.outOffset = 0;
    }
  }
}

registerProcessor("pcm-capture-processor", PcmCaptureProcessor);
