// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

import { pcmFrameSamples } from "./voip-stack-media-model.js";

const PCM_FORMATS = Object.freeze(["s16le", "s24le", "s24le_in_s32", "s32le"]);
const MAX_SAMPLE_RATE = 192000;
const MAX_FRAME_MS = 1000;
const MAX_PCM_FRAME_BYTES = MAX_SAMPLE_RATE * 2 * 4;
const TX_BUFFER_POOL = 4;
// Fourth-order Butterworth (two cascaded biquads) Q values. Keep this filter
// before decimation: sampling first irreversibly folds microphone energy above
// the destination Nyquist frequency back into the audible passband.
const ANTI_ALIAS_Q = Object.freeze([0.54119610, 1.30656296]);

class Biquad {
  constructor(sampleRateHz, cutoffHz, q) {
    const omega = (2 * Math.PI * cutoffHz) / sampleRateHz;
    const alpha = Math.sin(omega) / (2 * q);
    const cosw = Math.cos(omega);
    const a0 = 1 + alpha;
    this._b0 = (1 - cosw) / 2 / a0;
    this._b1 = (1 - cosw) / a0;
    this._b2 = this._b0;
    this._a1 = (-2 * cosw) / a0;
    this._a2 = (1 - alpha) / a0;
    this._x1 = 0;
    this._x2 = 0;
    this._y1 = 0;
    this._y2 = 0;
  }

  process(x0) {
    const y0 = this._b0 * x0 + this._b1 * this._x1 + this._b2 * this._x2 - this._a1 * this._y1 - this._a2 * this._y2;
    this._x2 = this._x1;
    this._x1 = x0;
    this._y2 = this._y1;
    this._y1 = y0;
    return y0;
  }
}

function normaliseFormat(value) {
  if (!value) throw new Error("recorder worklet requires negotiated PCM format");
  const sampleRate = Number(value.sampleRate);
  const frameMs = Number(value.frameMs);
  const channels = Number(value.channels);
  const pcmFormat = value.pcmFormat;
  if (!Number.isFinite(sampleRate) || !Number.isFinite(frameMs) || !Number.isFinite(channels)) {
    throw new Error("recorder worklet PCM format has invalid numeric fields");
  }
  if (!PCM_FORMATS.includes(pcmFormat)) throw new Error(`recorder worklet unsupported PCM format ${pcmFormat}`);
  if (!Number.isInteger(sampleRate) || sampleRate < 1 || sampleRate > MAX_SAMPLE_RATE) throw new Error(`recorder worklet unsupported sample_rate ${sampleRate}`);
  if (![1, 2].includes(channels)) throw new Error(`recorder worklet unsupported channel count ${channels}`);
  if (frameMs <= 0 || frameMs > MAX_FRAME_MS) throw new Error(`recorder worklet unsupported frame_ms ${frameMs}`);
  const frameSamples = pcmFrameSamples(sampleRate, frameMs, "recorder worklet PCM format");
  const bytesPerSample = pcmFormat === "s16le" ? 2 : pcmFormat === "s24le" ? 3 : 4;
  if (frameSamples * channels * bytesPerSample > MAX_PCM_FRAME_BYTES) throw new Error("recorder worklet PCM frame exceeds local byte budget");
  return {
    sampleRate,
    frameMs,
    channels,
    pcmFormat,
    bytesPerSample,
    frameSamples,
  };
}

class RecorderProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this._format = normaliseFormat(options?.processorOptions?.format);
    this._frameBytes = this._format.frameSamples * this._format.channels * this._format.bytesPerSample;
    this._buffers = Array.from({ length: TX_BUFFER_POOL }, () => new ArrayBuffer(this._frameBytes));
    this._views = this._buffers.map((buffer) => new DataView(buffer));
    this._bufferIndex = 0;
    this._buffer = this._buffers[this._bufferIndex];
    this._view = this._views[this._bufferIndex];
    this._transport = null;
    this.port.onmessage = ({ data }) => {
      if (data.type !== "attach_transport") return;
      const port = this._transport = data.port;
      port.onmessage = ({ data: command }) => {
        if (command.type === "opus" && this._transport === port) {
          this._opus = command.enabled;
          this._writeSample = this._position = this._lastSample = 0;
          return;
        }
        if (command.type !== "closed") return;
        if (this._transport === port) this._transport = null;
        port.postMessage({ type: "closed" });
        port.close();
      };
      port.start();
      port.postMessage({ type: "ready" });
    };
    this._writeSample = 0;
    this._position = 0;
    this._lastSample = 0;

    this._ratio = sampleRate / this._format.sampleRate;
    const antiAliasEnabled = options?.processorOptions?.antiAlias !== false;
    // The disabled path exists for comparison and legacy troubleshooting. The
    // safe default is filtered downsampling, while equal-rate and upsampled
    // paths deliberately allocate no filter stages and pay no filtering cost.
    this._antiAliasStages =
      this._ratio > 1 && antiAliasEnabled
        ? ANTI_ALIAS_Q.map((q) => new Biquad(sampleRate, 0.9 * (this._format.sampleRate / 2), q))
        : null;
    this._filterScratch = null;
  }

  _filterBlock(input) {
    if (!this._filterScratch || this._filterScratch.length !== input.length) {
      this._filterScratch = new Float32Array(input.length);
    }
    for (let i = 0; i < input.length; i++) {
      let s = input[i];
      for (const stage of this._antiAliasStages) s = stage.process(s);
      this._filterScratch[i] = s;
    }
    return this._filterScratch;
  }

  _encode(sample, sampleIndex) {
    const s = Math.max(-1, Math.min(1, sample));
    const offset = sampleIndex * this._format.bytesPerSample;
    if (this._format.pcmFormat === "s16le") {
      this._view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    } else if (this._format.pcmFormat === "s24le") {
      const v = Math.trunc(s < 0 ? s * 0x800000 : s * 0x7fffff);
      this._view.setUint8(offset, v & 0xff);
      this._view.setUint8(offset + 1, (v >> 8) & 0xff);
      this._view.setUint8(offset + 2, (v >> 16) & 0xff);
    } else if (this._format.pcmFormat === "s24le_in_s32") {
      this._view.setInt32(offset, Math.trunc(s < 0 ? s * 0x800000 : s * 0x7fffff), true);
    } else {
      this._view.setInt32(offset, Math.trunc(s < 0 ? s * 0x80000000 : s * 0x7fffffff), true);
    }
  }

  _writeMono(sample) {
    for (let ch = 0; ch < this._format.channels; ch++) {
      this._encode(sample, this._writeSample * this._format.channels + ch);
    }
    this._writeSample++;
    if (this._writeSample !== this._format.frameSamples) return;

    const frame = this._buffer;
    this._transport?.postMessage({ type: "audio", buffer: frame });
    this._bufferIndex = (this._bufferIndex + 1) % this._buffers.length;
    this._buffer = this._buffers[this._bufferIndex];
    this._view = this._views[this._bufferIndex];
    this._writeSample = 0;
  }

  process(inputList) {
    if (this._opus) return true;
    const input = inputList?.[0]?.[0];
    if (!input?.length) return true;

    if (this._ratio === 1) {
      for (let i = 0; i < input.length; i++) this._writeMono(input[i]);
    } else {
      const src = this._antiAliasStages ? this._filterBlock(input) : input;
      while (this._position < src.length) {
        const idx = Math.floor(this._position);
        const frac = this._position - idx;
        const a = idx > 0 ? src[idx - 1] : this._lastSample;
        const b = src[idx] ?? a;
        this._writeMono(a + (b - a) * frac);
        this._position += this._ratio;
      }
      this._position -= src.length;
      this._lastSample = src[src.length - 1] ?? this._lastSample;
    }
    return true;
  }
}

registerProcessor("voip-stack-processor", RecorderProcessor);
