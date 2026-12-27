// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

import { pcmFrameSamples } from "./voip-stack-media-model.js";

const PCM_FORMATS = Object.freeze(["s16le", "s24le", "s24le_in_s32", "s32le"]);
const MAX_SAMPLE_RATE = 192000;
const MAX_FRAME_MS = 1000;
const MAX_PCM_FRAME_BYTES = MAX_SAMPLE_RATE * 2 * 4;
const BUFFER_CAPACITY_SECONDS = 1.28;
const MIN_START_LATENCY_MS = 80;
const MAX_START_LATENCY_MS = 320;
const JITTER_SAFETY_MULTIPLIER = 4;
const STABLE_DECAY_SECONDS = 12;
const PLC_DECAY_PER_SAMPLE = 0.9997;

function normaliseFormat(value) {
  if (!value) throw new Error("playback worklet requires negotiated PCM format");
  const sampleRate = Number(value.sampleRate);
  const frameMs = Number(value.frameMs);
  const channels = Number(value.channels);
  const pcmFormat = value.pcmFormat;
  if (!Number.isFinite(sampleRate) || !Number.isFinite(frameMs) || !Number.isFinite(channels)) {
    throw new Error("playback worklet PCM format has invalid numeric fields");
  }
  if (!PCM_FORMATS.includes(pcmFormat)) throw new Error(`playback worklet unsupported PCM format ${pcmFormat}`);
  if (!Number.isInteger(sampleRate) || sampleRate < 1 || sampleRate > MAX_SAMPLE_RATE) throw new Error(`playback worklet unsupported sample_rate ${sampleRate}`);
  if (![1, 2].includes(channels)) throw new Error(`playback worklet unsupported channel count ${channels}`);
  if (frameMs <= 0 || frameMs > MAX_FRAME_MS) throw new Error(`playback worklet unsupported frame_ms ${frameMs}`);
  const frameSamples = pcmFrameSamples(sampleRate, frameMs, "playback worklet PCM format");
  const bytesPerSample = pcmFormat === "s16le" ? 2 : pcmFormat === "s24le" ? 3 : 4;
  if (frameSamples * channels * bytesPerSample > MAX_PCM_FRAME_BYTES) throw new Error("playback worklet PCM frame exceeds local byte budget");
  return {
    sampleRate,
    frameMs,
    channels,
    pcmFormat,
    bytesPerSample,
    frameSamples,
  };
}

class VoipPlaybackProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this._format = normaliseFormat(options?.processorOptions?.format);
    this._contextFrameSamples = Math.max(1, Math.round(this._format.frameSamples * sampleRate / this._format.sampleRate));
    this._resamplePosition = 0;
    this._capacityFrames = Math.max(8, Math.ceil((BUFFER_CAPACITY_SECONDS * 1000) / this._format.frameMs));
    this._minStartFrames = Math.max(2, Math.ceil(MIN_START_LATENCY_MS / this._format.frameMs));
    this._maxStartFrames = Math.max(this._minStartFrames, Math.ceil(MAX_START_LATENCY_MS / this._format.frameMs));
    this._dropFrames = this._maxStartFrames + 1;
    const maximumContextSamples = Math.ceil(this._format.frameSamples * sampleRate / this._format.sampleRate);
    this._ring = new Float32Array(maximumContextSamples * this._format.channels * this._capacityFrames);
    this._read = 0;
    this._write = 0;
    this._available = 0;
    this._started = false;
    this._framesIn = 0;
    this._framesOut = 0;
    this._framesDrop = 0;
    this._underruns = 0;
    this._lastStats = 0;
    this._targetStartFrames = this._minStartFrames;
    this._lastUnderrun = 0;
    this._lastOutput = new Float32Array(this._format.channels);
    this._concealmentGain = 0;
    this._lastArrivalTime = 0;
    this._arrivalJitterSeconds = 0;
    this._starvationPending = false;
    this._remoteSilenceResume = false;
    this._previousInput = new Float32Array(this._format.channels);
    this._hasPreviousInput = false;
    this._levelFrames = 0;
    this._historyFrames = 0;
    this._overlapFrames = Math.max(1, Math.round(sampleRate * 0.005));
    this._minMatchFrames = Math.max(1, Math.round(sampleRate * 0.0025));
    this._maxMatchFrames = Math.max(this._minMatchFrames, Math.round(sampleRate * 0.015));
    this._recoveryFrames = Math.ceil(
      (this._overlapFrames + this._maxMatchFrames) / this._contextFrameSamples,
    ) + 1;
    this._scaleOffset = 0;
    this._scalePosition = 0;
    this._scaleCorrelation = 1;
    this._nextScaleTime = 0;
    this._insertedFrames = 0;
    this._removedFrames = 0;
    this._transport = null;
    this._transportClosed = true;

    this.port.onmessage = (event) => {
      const data = event.data;
      if (data?.type !== "attach_transport") return;
      const port = this._transport = data.port;
      this._transportClosed = false;
      port.onmessage = ({ data: message }) => {
        if (this._transport !== port) return;
        if (message.type === "audio" && message.buffer) {
          this._push(message.buffer, message.byteOffset || 0);
        } else if (message.type === "remote_silence_resume") {
          this._remoteSilenceResume = true;
        } else if (message.type === "closed" || message.type === "opus") {
          this._available = 0;
          this._read = this._write;
          this._started = this._starvationPending = false;
          this._lastOutput.fill(0);
          this._concealmentGain = 0;
          if (message.type === "opus") {
            this._opus = message.enabled;
            this._remoteSilenceResume = true;
            return;
          }
          this._transport = null;
          this._transportClosed = true;
          port.postMessage({ type: "closed" });
          port.close();
        }
      };
      port.start();
      port.postMessage({ type: "ready" });
    };
  }

  _decode(view, sampleIndex) {
    const offset = sampleIndex * this._format.bytesPerSample;
    if (this._format.pcmFormat === "s16le") return view.getInt16(offset, true) / 32768;
    if (this._format.pcmFormat === "s24le") {
      let v = view.getUint8(offset) | (view.getUint8(offset + 1) << 8) | (view.getUint8(offset + 2) << 16);
      if (v & 0x800000) v |= 0xff000000;
      return v / 8388608;
    }
    if (this._format.pcmFormat === "s24le_in_s32") return view.getInt32(offset, true) / 8388608;
    return view.getInt32(offset, true) / 2147483648;
  }

  _push(buffer, byteOffset = 0) {
    const frameBytes = this._format.frameSamples * this._format.channels * this._format.bytesPerSample;
    if (byteOffset < 0 || buffer.byteLength - byteOffset !== frameBytes) return;
    const frameSamples = this._contextFrameSamples * this._format.channels;
    if (this._remoteSilenceResume) {
      this._lastArrivalTime = 0;
      this._hasPreviousInput = false;
      this._resamplePosition = 0;
      this._historyFrames = 0;
      this._scaleOffset = 0;
    }
    const recovering = this._starvationPending;
    if (recovering && this._available === 0) {
      if (!this._remoteSilenceResume) {
        this._underruns++;
        this._lastUnderrun = currentTime;
        this._targetStartFrames = Math.min(this._maxStartFrames, this._targetStartFrames + 2);
      }
    }
    this._remoteSilenceResume = false;
    this._updateArrivalJitter();
    if (this._available >= frameSamples * this._dropFrames) {
      const queuedFrames = Math.floor(this._available / frameSamples);
      const framesToDrop = Math.max(1, queuedFrames - this._maxStartFrames);
      const samplesToDrop = framesToDrop * frameSamples;
      this._read = (this._read + samplesToDrop) % this._ring.length;
      this._available -= samplesToDrop;
      this._framesDrop += framesToDrop;
      this._scaleOffset = 0;
    }
    const view = new DataView(buffer, byteOffset, frameBytes);
    if (!this._hasPreviousInput) {
      for (let ch = 0; ch < this._format.channels; ch++) {
        this._previousInput[ch] = this._decode(view, ch);
      }
      this._hasPreviousInput = true;
    }
    // Retain the next source position in integer AudioContext clock units.
    // The remainder stays below the wire rate, including fractional output
    // counts such as 661/662 samples for 24 kHz/15 ms at 44.1 kHz.
    const frameNumerator = this._format.frameSamples * sampleRate;
    const integral = frameNumerator % this._format.sampleRate === 0;
    const outputSamples = Math.ceil((frameNumerator - this._resamplePosition) / this._format.sampleRate);
    for (let i = 0; i < outputSamples; i++) {
      const srcPos = integral
        ? i * this._format.frameSamples / this._contextFrameSamples
        : (this._resamplePosition + i * this._format.sampleRate) / sampleRate;
      const base = Math.floor(srcPos);
      const frac = srcPos - base;
      for (let ch = 0; ch < this._format.channels; ch++) {
        const a = base === 0
          ? this._previousInput[ch]
          : this._decode(view, (base - 1) * this._format.channels + ch);
        const b = this._decode(view, base * this._format.channels + ch);
        this._ring[this._write] = a + (b - a) * frac;
        this._write = (this._write + 1) % this._ring.length;
      }
    }
    for (let ch = 0; ch < this._format.channels; ch++) {
      this._previousInput[ch] = this._decode(
        view,
        (this._format.frameSamples - 1) * this._format.channels + ch,
      );
    }
    this._resamplePosition += outputSamples * this._format.sampleRate - frameNumerator;
    this._available += outputSamples * this._format.channels;
    this._framesIn++;
    // Recovery needs enough samples for the existing time-scale operation,
    // not a second wait for the full adaptive startup target.
    const startFrames = recovering
      ? Math.min(this._targetStartFrames, this._recoveryFrames)
      : this._targetStartFrames;
    if (!this._started && this._available >= frameSamples * startFrames) {
      this._started = true;
      this._starvationPending = false;
      this._levelFrames = this._available / this._format.channels;
    }
  }

  _updateArrivalJitter() {
    const now = currentTime;
    if (!Number.isFinite(now) || now <= 0) return;
    if (this._lastArrivalTime > 0) {
      const expected = this._format.frameMs / 1000;
      const deviation = Math.abs((now - this._lastArrivalTime) - expected);
      this._arrivalJitterSeconds += (deviation - this._arrivalJitterSeconds) / 16;
      const adaptiveFrames = Math.ceil(
        (MIN_START_LATENCY_MS + this._arrivalJitterSeconds * 1000 * JITTER_SAFETY_MULTIPLIER) /
          this._format.frameMs,
      );
      this._targetStartFrames = Math.max(
        this._targetStartFrames,
        Math.min(this._maxStartFrames, Math.max(this._minStartFrames, adaptiveFrames)),
      );
    }
    this._lastArrivalTime = now;
  }

  _trackPlayoutDelay(quantumFrames) {
    const channels = this._format.channels;
    const available = this._available / channels;
    this._levelFrames += (available - this._levelFrames) *
      (1 - Math.exp(-quantumFrames / (sampleRate * 0.1)));
    if (this._scaleOffset || currentTime < this._nextScaleTime) return;
    const target = this._targetStartFrames * this._contextFrameSamples;
    const direction = this._levelFrames < target ? -1 :
      this._levelFrames > target + sampleRate * 0.02 ? 1 : 0;
    if (!direction || this._historyFrames < this._maxMatchFrames ||
        available < this._overlapFrames + this._maxMatchFrames) return;
    this._nextScaleTime = currentTime + 0.05;

    // Like NetEQ's preemptive expansion/acceleration, align a short overlap
    // in the existing ring. The source rate and normal read clock stay intact.
    // One common offset preserves channel alignment; no audio buffer is added.
    const stride = Math.max(1, Math.floor(sampleRate / 8000));
    const ring = this._ring;
    let bestOffset = this._minMatchFrames;
    let bestCorrelation = -1;
    for (let offset = this._minMatchFrames; offset <= this._maxMatchFrames; offset++) {
      let cross = 0, energyA = 0, energyB = 0;
      for (let i = 0; i < this._overlapFrames; i += stride) {
        for (let ch = 0; ch < channels; ch++) {
          const a = ring[(this._read + i * channels + ch) % ring.length];
          const b = ring[(this._read + (i + direction * offset) * channels + ch + ring.length) % ring.length];
          cross += a * b;
          energyA += a * a;
          energyB += b * b;
        }
      }
      const energy = Math.sqrt(energyA * energyB);
      const correlation = energy > 1e-12 ? cross / energy : 1;
      if (correlation > bestCorrelation) {
        bestCorrelation = correlation;
        bestOffset = offset;
      }
    }
    this._scaleOffset = direction * bestOffset;
    this._scalePosition = 0;
    this._scaleCorrelation = Math.max(0, Math.min(1, bestCorrelation));
  }

  process(inputs, outputs) {
    const channels = outputs?.[0] || [];
    if (!channels.length) return true;
    if (this._transportClosed) {
      for (const output of channels) output.fill(0);
      return true;
    }
    if (this._opus) {
      // The WebRTC receiver already jitter-buffers and decodes this track.
      // Feed the existing output path without adding a second playout queue.
      const input = inputs?.[0]?.[0];
      for (const output of channels) {
        if (input?.length === output.length) output.set(input);
        else output.fill(0);
      }
      return true;
    }
    if (this._started) this._trackPlayoutDelay(channels[0].length);

    let underrunThisQuantum = false;
    for (let i = 0; i < channels[0].length; i++) {
      if (!this._started && !this._starvationPending) {
        for (const out of channels) out[i] = 0;
        continue;
      }
      if (!this._started || this._available < this._format.channels) {
        if (!underrunThisQuantum) {
          underrunThisQuantum = true;
          this._starvationPending = true;
        }
        for (let ch = 0; ch < channels.length; ch++) {
          channels[ch][i] = this._lastOutput[Math.min(ch, this._format.channels - 1)] * this._concealmentGain;
        }
        this._concealmentGain *= PLC_DECAY_PER_SAMPLE;
        continue;
      }
      const blend = this._scaleOffset ?
        (this._scalePosition + 1) / this._overlapFrames : 0;
      const normal = 1 - blend;
      const gain = this._scaleOffset ? 1 / Math.sqrt(
        normal * normal + blend * blend + 2 * this._scaleCorrelation * normal * blend,
      ) : 1;
      for (let ch = 0; ch < channels.length; ch++) {
        const index = Math.min(ch, this._format.channels - 1);
        let sample = this._ring[(this._read + index) % this._ring.length];
        if (this._scaleOffset) {
          const alternate = this._ring[(this._read + this._scaleOffset * this._format.channels +
            index + this._ring.length) % this._ring.length];
          sample = (normal * sample + blend * alternate) * gain;
        }
        channels[ch][i] = sample;
        this._lastOutput[Math.min(ch, this._format.channels - 1)] = sample;
      }
      this._concealmentGain = 1;
      this._read = (this._read + this._format.channels) % this._ring.length;
      this._available -= this._format.channels;
      this._historyFrames = Math.min(this._maxMatchFrames * 2, this._historyFrames + 1);
      if (this._scaleOffset && ++this._scalePosition >= this._overlapFrames) {
        const offset = this._scaleOffset;
        this._read = (this._read + offset * this._format.channels + this._ring.length) % this._ring.length;
        this._available -= offset * this._format.channels;
        this._historyFrames += offset;
        this._levelFrames -= offset;
        if (offset < 0) this._insertedFrames -= offset;
        else this._removedFrames += offset;
        this._scaleOffset = 0;
      }
    }

    if (underrunThisQuantum) {
      this._started = false;
      this._scaleOffset = 0;
      this._historyFrames = 0;
    }
    this._framesOut++;
    if (currentTime - this._lastStats >= 1) {
      this._lastStats = currentTime;
      if (
        this._targetStartFrames > this._minStartFrames &&
        currentTime - this._lastUnderrun >= STABLE_DECAY_SECONDS
      ) {
        this._targetStartFrames--;
      }
      this.port.postMessage({
        type: "stats",
        buffered_frames: Math.floor(this._available / (this._contextFrameSamples * this._format.channels)),
        frames_in: this._framesIn,
        frames_out: this._framesOut,
        frames_drop: this._framesDrop,
        underruns: this._underruns,
        jitter_target_frames: this._targetStartFrames,
        jitter_target_ms: this._targetStartFrames * this._format.frameMs,
        arrival_jitter_ms: Math.round(this._arrivalJitterSeconds * 10000) / 10,
        inserted_ms: Math.round(this._insertedFrames * 1000 / sampleRate),
        removed_ms: Math.round(this._removedFrames * 1000 / sampleRate),
      });
    }
    return true;
  }
}

// Preparation belongs to the existing call owner. This temporary node carries
// no PCM/session state and keeps its silent graph alive through the handoff.
class VoipAudioReadyProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this._needsMicrophone = options?.processorOptions?.needsMicrophone === true;
    this._check = true;
    this._stopped = false;
    this.port.onmessage = (event) => {
      if (event.data?.type === "check") this._check = true;
      if (event.data?.type === "stop") this._stopped = true;
    };
  }

  process(inputs) {
    if (this._stopped) return false;
    if (this._check && (!this._needsMicrophone || inputs?.[0]?.[0]?.length)) {
      this._check = false;
      this.port.postMessage({ type: "ready" });
    }
    return true;
  }
}

registerProcessor("voip-stack-audio-ready", VoipAudioReadyProcessor);
registerProcessor("voip-stack-playback-processor", VoipPlaybackProcessor);
