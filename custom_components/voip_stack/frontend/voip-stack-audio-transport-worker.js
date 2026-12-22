// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// Media transport only: one audio WebSocket and direct PCM ports.
// The controller sends user intentions to the PBX and owns call presentation.
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { hasAudioSessionContract, mergeAudioSessionPayload, normaliseAudioDirection, normaliseAudioMode,
  resolveSessionFormats, sameAudioFormat } =
  await import(`./voip-stack-media-model.js?v=${encodeURIComponent(VERSION)}`);
const AUDIO = 1;
const MAX_BUFFER_MS = 120;
const MIN_BUFFER_FRAMES = 4;

export class AudioTransportWorker {
  constructor(scope = globalThis) {
    this.scope = scope;
    this.socket = null;
    this.graph = null;
    this.agreement = 0;
    this.audioPayload = {};
    this.contract = null;
    this.lastGraph = 0;
    this.retired = new Map();
    this.releases = [];
    this.closing = false;
    this.socketClosed = false;
    this.stats = { sent: 0, received: 0, tx_dropped: 0 };
    scope.onmessage = ({ data }) => this.command(data);
    this.emit({ type: "ready" });
  }

  emit(message) {
    this.scope.postMessage(message);
  }

  command(message) {
    if (message.type === "close") return this.shutdown();
    if (this.closing) {
      if (message.id) this.emit({ type: "ack", id: message.id, error: "Audio transport closed" });
      return;
    }
    if (message.type === "connect") {
      if (this.socket) return;
      const socket = this.socket = new this.scope.WebSocket(message.url);
      socket.binaryType = "arraybuffer";
      socket.onopen = () => {
        if (this.closing) socket.close();
        else this.emit({ type: "open" });
      };
      socket.onmessage = ({ data }) => this.receive(data);
      socket.onerror = () => this.emit({ type: "error" });
      socket.onclose = () => {
        this.socketClosed = true;
        this.shutdown();
      };
    } else if (message.type === "control") {
      let payload = null;
      try { payload = JSON.parse(message.data); } catch (_) {}
      if (payload?.type !== "audio_ready" && this.socket?.readyState === 1) this.socket.send(message.data);
    } else if (message.type === "audio_ready") {
      const graph = this.graph;
      if (graph?.id === message.graph && graph.agreement === message.agreement &&
          message.agreement === this.agreement && graph.request === null && graph.rx &&
          graph.receive && !graph.readySent && this.socket?.readyState === 1) {
        graph.readySent = true;
        this.socket.send(JSON.stringify({ type: "audio_ready" }));
      }
    } else if (message.type === "bind") {
      this.bind(message);
    } else if (message.type === "policy" && this.graph?.id === message.graph &&
        message.agreement === this.agreement) {
      this.graph.send = Boolean(message.send);
      this.graph.receive = Boolean(message.receive);
      this.graph.muted = Boolean(message.muted);
    } else if (message.type === "release") {
      if (this.graph?.id === message.graph) {
        this.retire(this.graph);
        this.graph = null;
      }
      this.releases.push(message);
      this.finishReleases();
    }
  }

  bind(message) {
    if (message.agreement !== this.agreement || !this.contract || message.graph <= this.lastGraph ||
        !sameAudioFormat(message.txFormat, this.contract.tx) ||
        !sameAudioFormat(message.rxFormat, this.contract.rx)) {
      for (const port of [message.txPort, message.rxPort]) port?.close();
      this.emit({ type: "ack", id: message.id, error: "Audio agreement superseded",
        code: "audio_agreement_superseded" });
      return;
    }
    this.lastGraph = message.graph;
    if (this.graph) this.retire(this.graph);
    const graph = this.graph = { id: message.graph, agreement: message.agreement, request: message.id,
      tx: message.txPort || null, rx: message.rxPort || null,
      txFormat: message.txFormat, rxFormat: message.rxFormat,
      ready: new Set(), ports: new Set(), send: false, receive: false, muted: false, frame: null };
    for (const [direction, port] of [["tx", graph.tx], ["rx", graph.rx]]) {
      if (!port) continue;
      graph.ports.add(port);
      port.onmessage = ({ data }) => {
        if (data.type === "closed") {
          port.close();
          graph.ports.delete(port);
          this.finishReleases();
          this.finishClose();
          return;
        }
        if (this.closing || this.graph !== graph) return;
        if (data.type === "ready") {
          graph.ready.add(direction);
          this.ready(graph);
        } else if (direction === "tx" && data.type === "audio") {
          this.send(graph, data.buffer);
        }
      };
      port.start();
    }
    this.ready(graph);
  }

  ready(graph) {
    if (this.closing || this.graph !== graph || graph.agreement !== this.agreement ||
        graph.request === null || (graph.tx && !graph.ready.has("tx")) ||
        (graph.rx && !graph.ready.has("rx"))) return;
    this.emit({ type: "ack", id: graph.request, graph: graph.id });
    graph.request = null;
  }

  send(graph, buffer) {
    const socket = this.socket;
    if (!socket || socket.readyState !== 1 || !graph.send || !buffer?.byteLength) return;
    const format = graph.txFormat;
    const bytesPerSample = format.pcmFormat === "s16le" ? 2 : format.pcmFormat === "s24le" ? 3 : 4;
    const maximum = Math.max(buffer.byteLength * MIN_BUFFER_FRAMES,
      Math.ceil(format.sampleRate * format.channels * bytesPerSample * MAX_BUFFER_MS / 1000));
    if (socket.bufferedAmount >= maximum) {
      this.stats.tx_dropped++;
      if ((this.stats.tx_dropped & 31) === 1) this.emitStats();
      return;
    }
    if (!graph.frame || graph.frame.byteLength !== buffer.byteLength + 1) {
      graph.frame = new Uint8Array(buffer.byteLength + 1);
    }
    graph.frame[0] = AUDIO;
    if (graph.muted) graph.frame.fill(0, 1);
    else graph.frame.set(new Uint8Array(buffer), 1);
    socket.send(graph.frame);
    this.stats.sent++;
    if ((this.stats.sent & 31) === 0) this.emitStats();
  }

  receive(data) {
    if (this.closing) return;
    if (typeof data === "string") {
      let payload = null;
      try {
        payload = JSON.parse(data);
      } catch (_) {}
      let superseded = null;
      try {
        superseded = this.observeContract(payload);
        if (payload?.type === "remote_silence_resume") {
          this.graph?.rx?.postMessage({ type: "remote_silence_resume" });
        }
      } catch (_) {
        this.emit({ type: "error" });
        this.shutdown();
        return;
      }
      this.emit({ type: "control", data, agreement: this.agreement });
      if (superseded) this.emit(superseded);
      return;
    }
    if (!this.graph?.receive || !this.graph.rx) return;
    const bytes = new Uint8Array(data);
    if (bytes[0] !== AUDIO || bytes.byteLength < 2) return;
    // The local playout clock can supply zero-filled PCM before remote audio.
    // Stop competing progress tones before the first signal reaches playback.
    if (!this.remoteAudio && bytes.subarray(1).some(value => value !== 0)) {
      this.remoteAudio = true;
      this.emit({ type: "remote_audio" });
    }
    this.graph.rx.postMessage({ type: "audio", buffer: data, byteOffset: 1 }, [data]);
    this.stats.received++;
    if ((this.stats.received & 31) === 0) this.emitStats();
  }

  emitStats() {
    this.emit({ type: "stats", stats: { ...this.stats }, bufferedAmount: this.socket?.bufferedAmount || 0 });
  }

  observeContract(payload) {
    if (!hasAudioSessionContract(payload)) return;
    this.audioPayload = mergeAudioSessionPayload(this.audioPayload, payload);
    if (!this.contract &&
        (!(this.audioPayload.selected_tx_format || this.audioPayload.tx_format) ||
         !(this.audioPayload.selected_rx_format || this.audioPayload.rx_format))) return;
    const formats = resolveSessionFormats(this.audioPayload);
    const direction = normaliseAudioDirection(this.audioPayload.audio_direction);
    const mode = normaliseAudioMode(this.audioPayload.audio_mode);
    if (this.contract && sameAudioFormat(formats.tx, this.contract.tx) &&
        sameAudioFormat(formats.rx, this.contract.rx) && direction === this.contract.direction &&
        mode === this.contract.mode) return;
    this.agreement++;
    this.contract = { ...formats, direction, mode };
    if (this.graph) {
      const superseded = this.retire(this.graph, "audio_agreement_superseded", true);
      this.graph = null;
      return superseded;
    }
  }

  retire(graph, code = "audio_setup_superseded", deferNotification = false) {
    let superseded = null;
    if (graph.request !== null) {
      superseded = { type: "ack", id: graph.request, error: "Audio graph superseded", code };
      if (!deferNotification) this.emit(superseded);
      graph.request = null;
    }
    graph.send = graph.receive = false;
    this.retired.set(graph.id, graph);
    for (const port of graph.ports) port.postMessage({ type: "closed" });
    return superseded;
  }

  finishReleases() {
    for (const [id, graph] of this.retired) {
      if (!graph.ports.size) this.retired.delete(id);
    }
    this.releases = this.releases.filter((message) => {
      if (this.retired.has(message.graph)) return true;
      this.emit({ type: "ack", id: message.id });
      return false;
    });
  }

  shutdown() {
    if (!this.closing) {
      this.closing = true;
      if (this.graph) this.retire(this.graph);
      this.graph = null;
      this.emitStats();
      if (this.socket && this.socket.readyState < 2) this.socket.close();
      if (!this.socket || this.socket.readyState === 3) this.socketClosed = true;
    }
    this.finishClose();
  }

  finishClose() {
    this.finishReleases();
    if (!this.closing || !this.socketClosed || this.retired.size) return;
    this.emit({ type: "closed" });
    this.scope.close();
  }
}

if (typeof WorkerGlobalScope !== "undefined" && globalThis instanceof WorkerGlobalScope) {
  new AudioTransportWorker();
}
