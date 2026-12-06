// Production engine, Video, sender and receiver. Only browser host APIs and
// the HA signed-URL completion boundary are controlled; no media-owner model
// or replacement algorithm is reproduced by the fixture.
import assert from "node:assert/strict";

const barrier = process.argv[2];
const completion = process.argv[3];
const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((accept, fail) => {
    resolve = accept;
    reject = fail;
  });
  return {promise, resolve, reject};
};
const suspended = deferred();
const releaseOld = deferred();
const storage = () => ({getItem: () => null, setItem() {}, removeItem() {}});
globalThis.sessionStorage = storage();
globalThis.localStorage = storage();
Object.defineProperty(globalThis, "navigator", {value: {}, configurable: true});

// Keep the production timeout durations. Browser timeout callbacks are host
// resources, and are released at the end of this completed witness.
const scheduled = new Set();
const schedule = globalThis.setTimeout;
const cancel = globalThis.clearTimeout;
globalThis.setTimeout = (callback, delay, ...args) => {
  const timer = schedule(() => {
    scheduled.delete(timer);
    callback(...args);
  }, delay);
  scheduled.add(timer);
  return timer;
};
globalThis.clearTimeout = timer => {
  scheduled.delete(timer);
  cancel(timer);
};
globalThis.window = {
  location: {protocol: "https:", host: "ha.example"},
  addEventListener() {},
  setTimeout: globalThis.setTimeout,
  clearTimeout: globalThis.clearTimeout,
  setInterval,
  clearInterval,
};

const sockets = [];
const negotiation = {
  call_id: "retained-call",
  endpoint_id: "desk",
  can_receive: true,
  can_send: false,
  camera_send_enabled: false,
  receive: {encoding: "H264", codec: "avc1.42E01F", clock_rate: 90000},
};
class HostWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;

  constructor(url) {
    this.url = url;
    this.readyState = HostWebSocket.CONNECTING;
    this.closeCount = 0;
    this.messages = [];
    sockets.push(this);
    queueMicrotask(() => {
      if (this.readyState !== HostWebSocket.CONNECTING) return;
      this.readyState = HostWebSocket.OPEN;
      this.onopen?.({});
      this.onmessage?.({data: JSON.stringify(negotiation)});
    });
  }

  send(message) {
    assert.equal(this.readyState, HostWebSocket.OPEN);
    this.messages.push(message);
  }

  close() {
    this.closeCount++;
    this.readyState = HostWebSocket.CLOSED;
    queueMicrotask(() => this.onclose?.({}));
  }

  receive(data) {
    assert.equal(this.readyState, HostWebSocket.OPEN);
    this.onmessage?.({data});
  }
}
globalThis.WebSocket = HostWebSocket;

const decoders = [];
let supportQueries = 0;
class HostVideoDecoder {
  static async isConfigSupported(config) {
    supportQueries++;
    if (barrier === "decoder" && supportQueries === 1) {
      suspended.resolve();
      await releaseOld.promise;
    }
    return {supported: true, config};
  }

  constructor(callbacks) {
    this.callbacks = callbacks;
    this.state = "unconfigured";
    this.decodeQueueSize = 0;
    this.closeCount = 0;
    this.chunks = [];
    decoders.push(this);
  }

  configure(config) {
    this.config = config;
    this.state = "configured";
  }

  decode(chunk) {
    assert.equal(this.state, "configured");
    this.chunks.push(chunk);
  }

  close() {
    this.closeCount++;
    this.state = "closed";
  }
}
globalThis.VideoDecoder = HostVideoDecoder;
globalThis.EncodedVideoChunk = class {
  constructor(init) { Object.assign(this, init); }
};

let signedPaths = 0;
const hass = {
  async callWS(request) {
    assert.equal(request.type, "auth/sign_path");
    signedPaths++;
    if (barrier === "sign_path" && signedPaths === 1) {
      suspended.resolve();
      await releaseOld.promise;
    }
    return {path: `${request.path}&witness=${signedPaths}`};
  },
};
const {voipStackEngine: engine} = await import(
  "../custom_components/voip_stack/frontend/voip-stack-engine.js"
);
const {VoipStackVideo} = await import(
  "../custom_components/voip_stack/frontend/voip-stack-video.js?v=dev"
);
engine.configure(hass);
const video = await engine._loadVideo();
assert.ok(video instanceof VoipStackVideo);
const errors = [];
engine.addEventListener("video-error", event => errors.push(event.detail));
const snapshot = generation => ({
  endpoint_id: "desk",
  device_id: "desk-device",
  call_id: "retained-call",
  generation,
  state: "in_call",
  can_control: true,
  can_attach_media: true,
  media_owner: "self",
  video_active: true,
});
const publishAudioIdentity = state => {
  // This witness starts at the existing optional-video operation boundary.
  // Audio negotiation/PCM and server admission are qualified in other lanes.
  engine._endpointId = state.endpoint_id;
  engine._deviceId = state.device_id;
  engine._callId = state.call_id;
  engine._callGeneration = state.generation;
};
// Complete red160x120 Annex B bootstrap from the real FFmpeg decoder fixture.
const payload = Uint8Array.from(Buffer.from("000000016742c01fd902847e5c0440000003004000000523c60c920000000168cb83cb200000000165888404bc4628000a8bc7000128d8e0002fad2727272727272727275d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d78", "hex"));
const frame = timestamp => {
  const bytes = new Uint8Array(6 + payload.length);
  bytes.set([1, 1]);
  bytes.set(payload, 6);
  new DataView(bytes.buffer).setUint32(2, timestamp, false);
  return bytes.buffer;
};

try {
  publishAudioIdentity(snapshot(1));
  const oldStart = engine.reconcileSession(snapshot(1));
  await suspended.promise;
  const retiredSocket = sockets[0] || null;
  const retiredReceiverCallback = retiredSocket?.onmessage;
  await engine.close("replace_audio_participation");
  assert.equal(video.active, false);
  assert.equal(video.callId, "");
  if (retiredSocket) {
    assert.equal(retiredSocket.readyState, HostWebSocket.CLOSED);
    assert.equal(retiredSocket.closeCount, 1, "The captured predecessor socket drains once");
  }

  publishAudioIdentity(snapshot(2));
  await engine.reconcileSession(snapshot(2));
  const successorSocket = sockets.at(-1);
  const successorDecoder = decoders.at(-1);
  assert.equal(engine._video, video, "The same permanent Video object hosts the successor");
  assert.equal(video.callId, "retained-call");
  assert.equal(video.endpointId, "desk");
  assert.equal(video.active, true);
  assert.equal(successorSocket.readyState, HostWebSocket.OPEN);
  assert.equal(successorDecoder.state, "configured");
  successorSocket.receive(frame(90000));
  assert.equal(video.stats.received, 1);
  assert.equal(successorDecoder.chunks.length, 1);

  if (completion === "reject") releaseOld.reject(new Error("Retired signed-path failure"));
  else releaseOld.resolve();
  await oldStart;

  assert.equal(successorSocket.readyState, HostWebSocket.OPEN,
    "Retired startup must not close a successor with the same Call-ID");
  assert.equal(successorSocket.closeCount, 0);
  assert.equal(successorDecoder.state, "configured");
  assert.equal(successorDecoder.closeCount, 0);
  assert.equal(video.active, true);
  assert.equal(video.callId, "retained-call");
  assert.equal(engine.callId, "retained-call");
  assert.equal(engine._callGeneration, 2);
  assert.deepEqual(errors, [], "A retired failure must not become a successor error");
  if (retiredSocket) {
    retiredReceiverCallback({data: frame(180000)});
    assert.equal(video.stats.received, 1, "Retired socket callback cannot feed the new receiver");
    assert.equal(retiredSocket.closeCount, 1);
  } else {
    assert.equal(sockets.length, 1, "A retired signature must not open its old socket");
  }
  successorSocket.receive(frame(180000));
  assert.equal(video.stats.received, 2, "Successor input continues after old completion");
  assert.equal(successorDecoder.chunks.length, 2);
  assert.deepEqual([...successorDecoder.chunks[1].data], [...payload]);

  await engine.close("witness_cleanup");
  assert.equal(successorSocket.closeCount, 1);
  assert.equal(successorDecoder.closeCount, 1);
  assert.equal(video.active, false);
  assert.equal(video.callId, "");
  assert.ok(sockets.every(socket => socket.readyState === HostWebSocket.CLOSED));
  assert.ok(decoders.every(decoder => decoder.state === "closed"));
  console.log(JSON.stringify({barrier, completion, exact_successor_preserved: true}));
} finally {
  await engine.close("witness_finally");
  for (const timer of scheduled) cancel(timer);
  scheduled.clear();
}
