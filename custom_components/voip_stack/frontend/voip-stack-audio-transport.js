// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// Main-thread control facade. PCM belongs to the worker and its worklet ports.
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const CLOSE_TIMEOUT_MS = 750;

export class BrowserAudioTransport {
  constructor(url, onStats, onRemoteAudio) {
    this.readyState = 0;
    this.bufferedAmount = 0;
    this.agreement = 0;
    this.onopen = this.onmessage = this.onerror = this.onclose = null;
    this._onStats = onStats;
    this._onRemoteAudio = onRemoteAudio;
    this.remoteAudio = false;
    this._requests = new Map();
    this._sequence = 0;
    this._connectUrl = url;
    this._booted = false;
    this._closed = new Promise((resolve) => { this._resolveClosed = resolve; });
    this._worker = new Worker(new URL(
      `./voip-stack-audio-transport-worker.js?v=${encodeURIComponent(VERSION)}`,
      import.meta.url,
    ), { type: "module" });
    this._worker.onmessage = ({ data }) => this._message(data);
    this._worker.onerror = () => {
      this.onerror?.({ target: this });
      this._finishClose();
    };
  }

  _message(message) {
    if (this.readyState === 3) return;
    if (message.type === "ready") {
      if (this._booted) return;
      this._booted = true;
      if (this.readyState === 0) {
        this._worker.postMessage({ type: "connect", url: this._connectUrl });
        this._connectUrl = null;
      } else {
        this._worker.postMessage({ type: "close" });
      }
    } else if (message.type === "open") {
      if (this.readyState !== 0) return;
      this.readyState = 1;
      this.onopen?.({ target: this });
    } else if (message.type === "control") {
      this.agreement = message.agreement;
      this.onmessage?.({ target: this, data: message.data });
    } else if (message.type === "remote_audio") {
      this.remoteAudio = true;
      this._onRemoteAudio?.();
    } else if (message.type === "stats") {
      this.bufferedAmount = message.bufferedAmount;
      this._onStats?.(message.stats);
    } else if (message.type === "ack") {
      const request = this._requests.get(message.id);
      this._requests.delete(message.id);
      if (message.error) {
        const error = new Error(message.error);
        error.code = message.code;
        request?.reject(error);
      }
      else request?.resolve(message.graph);
    } else if (message.type === "error") {
      this.onerror?.({ target: this });
    } else if (message.type === "closed") {
      this._finishClose();
    }
  }

  _request(type, values, ports = []) {
    const closePorts = () => {
      for (const port of ports) {
        try { port.close(); } catch (_) {}
      }
    };
    if (this.readyState !== 1) {
      closePorts();
      return Promise.reject(new Error("Audio transport is not open"));
    }
    const id = ++this._sequence;
    const result = new Promise((resolve, reject) => this._requests.set(id, { resolve, reject }));
    try {
      this._worker.postMessage({ type, id, ...values }, ports);
    } catch (error) {
      const request = this._requests.get(id);
      this._requests.delete(id);
      closePorts();
      request.reject(error);
    }
    return result;
  }

  bind({ txPort, rxPort, txFormat, rxFormat, agreement }) {
    const graph = ++this._sequence;
    return this._request("bind", { graph, agreement, txPort, rxPort, txFormat, rxFormat },
      [txPort, rxPort].filter(Boolean));
  }

  release(graph) {
    if (this.readyState !== 1) return this._closed;
    return this._request("release", { graph });
  }

  policy(graph, { send, receive, muted, agreement }) {
    if (this.readyState === 1) this._worker.postMessage({ type: "policy", graph, agreement, send, receive, muted });
  }

  audioReady(graph, agreement) {
    if (this.readyState === 1) this._worker.postMessage({ type: "audio_ready", graph, agreement });
  }

  send(data) {
    if (typeof data !== "string") throw new TypeError("Audio PCM must use the direct worklet port");
    if (this.readyState !== 1) throw new Error("Audio transport is not open");
    this._worker.postMessage({ type: "control", data });
  }

  close() {
    if (this.readyState < 2) {
      this.readyState = 2;
      this._worker.postMessage({ type: "close" });
      this._closeTimer = setTimeout(() => this._finishClose(), CLOSE_TIMEOUT_MS);
    }
    return this._closed;
  }

  _finishClose() {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this._connectUrl = null;
    clearTimeout(this._closeTimer);
    this._worker.terminate();
    for (const request of this._requests.values()) request.reject(new Error("Audio transport closed"));
    this._requests.clear();
    this._resolveClosed();
    this.onclose?.({ target: this });
  }
}
