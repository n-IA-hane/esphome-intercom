// Ordinary card/engine/AudioSession imports; only DOM, HA and media host APIs
// are controlled. Button handlers and all authorization decisions are real.
import assert from "node:assert/strict";
import {installAudioWorkerPlatform, flushAudioWorker, socketForTransport} from "./support/audio_worker_platform.mjs";

const scenario = process.argv[2];
const turn = () => new Promise(resolve => setImmediate(resolve));
const storage = () => {
  const values = new Map();
  return {
    getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  };
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.CustomEvent = class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
class Element extends EventTarget {
  constructor() { super(); this.hidden = false; this.disabled = false; this.style = {}; }
  attachShadow() { this.shadowRoot = new Element(); return this.shadowRoot; }
  setAttribute() {}
  click() { if (!this.hidden && !this.disabled) this.onclick?.({target: this}); }
}
globalThis.HTMLElement = Element;
globalThis.ResizeObserver = class {
  observe() {}
  disconnect() {}
};
const elements = new Map();
globalThis.customElements = {
  get: name => elements.get(name),
  define: (name, value) => elements.set(name, value),
  whenDefined: () => new Promise(() => {}),
};
globalThis.document = Object.assign(new EventTarget(), {
  hidden: false, activeElement: null, createElement: () => new Element(),
});
const tracks = [], contexts = [], sockets = [], services = [], queries = [];
const graphNode = () => ({connect: other => other, disconnect() {}});
class AudioContext {
  constructor() {
    contexts.push(this);
    this.state = "running";
    this.destination = {};
    this.audioWorklet = {addModule: async () => {}};
  }
  getOutputTimestamp() { return {performanceTime: 1, contextTime: 1}; }
  createMediaStreamSource() { return graphNode(); }
  createGain() { return {...graphNode(), gain: {value: 1}}; }
  async close() { this.state = "closed"; }
}
globalThis.AudioWorkletNode = class {
  constructor(_context, name) {
    this.port = {postMessage() {}};
    if (name === "voip-stack-audio-ready") {
      queueMicrotask(() => this.port.onmessage?.({data: {type: "ready"}}));
    }
  }
  connect(other) { return other; }
  disconnect() {}
};
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {
  mediaDevices: {
    async getUserMedia() {
      const track = {
        stops: 0, enabled: true, stop() { this.stops++; },
        getSettings: () => ({deviceId: "controlled-microphone"}),
      };
      tracks.push(track);
      return {getTracks: () => [track], getAudioTracks: () => [track]};
    },
    addEventListener() {}, enumerateDevices: async () => [],
  },
}});
globalThis.WebSocket = class {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.closed = 0;
    this.frames = [];
    sockets.push(this);
    queueMicrotask(() => {
      this.onopen?.();
      this.onmessage?.({data: JSON.stringify({
        tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20",
        audio_direction: "sendrecv",
      })});
    });
  }
  send(value) { this.frames.push(value); }
  close() { this.closed++; this.readyState = 3; this.onclose?.(); }
};
globalThis.window = Object.assign(new EventTarget(), {
  AudioContext, location: {protocol: "https:", host: "ha.test"},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
installAudioWorkerPlatform();

await import("../custom_components/voip_stack/frontend/voip-stack-card.js");
const engine = globalThis.__voipStackEngine;
const states = new Map();
for (const [endpoint, callId, generation, local] of [
  ["account-a", "call-a", 7, false], ["account-b", "call-b", 11, true],
]) {
  states.set(endpoint, {
    endpoint_id: endpoint, device_id: `${endpoint}-device`, call_id: callId,
    generation, sequence: 1, revision: 1, state: "in_call", enabled: true,
    can_control: true, can_attach_media: local, media_owner: local ? "self" : "other",
    capabilities: ["audio"], audio_direction: "sendrecv", video_active: false,
  });
}
if (scenario === "missing_generation") delete states.get("account-b").generation;
if (scenario === "zero_generation") states.get("account-b").generation = 0;
const streams = [];
const connection = Object.assign(new EventTarget(), {
  async subscribeMessage(callback, request) {
    const stream = {callback, request, active: true};
    streams.push(stream);
    if (request.type === "voip_stack/subscribe_browser_terminal") {
      queueMicrotask(() => callback({endpoint_id: request.endpoint_id, renew_after: 60}));
    }
    return () => { stream.active = false; };
  },
  async sendMessagePromise() { return {endpoint_ids: [...states.keys()], renew_after: 60}; },
});
const hass = {
  connection, states: {}, user: {is_admin: true}, config: {location_name: "Home"},
  async callWS(request) {
    queries.push(request);
    if (request.type === "auth/sign_path") return {path: request.path};
    assert.equal(request.type, "voip_stack/ha_softphone_state");
    const state = states.get(request.endpoint_id) || [...states.values()].find(
      candidate => candidate.device_id === request.device_id,
    );
    assert.ok(state, "The controlled HA peer requires a resolved account");
    return {...state};
  },
  async callService(...args) { services.push(args); },
};
engine.configure(hass);
const observe = endpoint => engine.readSoftphoneState({endpoint_id: endpoint}, {forMedia: true});
const replace = async (endpoint, patch) => {
  const old = states.get(endpoint);
  states.set(endpoint, {...old, ...patch, sequence: old.sequence + 1, revision: old.revision + 1});
  return observe(endpoint);
};
await observe("account-a");
await observe("account-b");
const attach = async () => {
  const state = await observe("account-b");
  assert.equal(engine.tryRetainAuthorizedMedia(state.call_id, state.endpoint_id), true);
  await engine.resumeSession({softphone: true, audio_mode: "full_duplex"}, state.device_id, state);
  assert.equal(engine._audioSession.ready, true);
  const socket = sockets.at(-1);
  assert.equal(socketForTransport(engine._ws), socket);
  assert.equal(new URL(socket.url).searchParams.get("endpoint_id"), state.endpoint_id);
  assert.equal(new URL(socket.url).searchParams.get("call_id"), state.call_id);
  return socket;
};
let currentSocket = await attach();
const Card = elements.get("voip-stack-card");
const makeCard = endpoint => {
  const card = new Card();
  card.config = {mode: "ha_softphone", device_id: states.get(endpoint).device_id};
  card._hass = hass;
  assert.equal(card._applySoftphoneSnapshot(engine.softphoneStateFor({endpoint_id: endpoint})), true);
  // These are browser host buttons. The production method installs each
  // visible key's actual click handler; there is no substitute keypad policy.
  card._els = Object.fromEntries([
    "microphoneBtn", "autoAnswerCheckbox", "callBtn", "hangupBtn", "answerBtn",
    "declineBtn", "prevBtn", "nextBtn", "err",
  ].map(name => [name, new Element()]));
  card._els.keypadKeys = Object.fromEntries([..."0123456789*#ABCD"].map(key => [key, new Element()]));
  card._attachEventHandlers();
  return card;
};
const digits = socket => socket.frames.filter(frame => typeof frame === "string")
  .map(frame => JSON.parse(frame)).filter(frame => frame.type === "dtmf");
const scope = () => {
  const state = states.get("account-b");
  return {endpoint_id: state.endpoint_id, call_id: state.call_id, generation: state.generation};
};
const card = makeCard(scenario === "other_account" ? "account-a" : "account-b");
if (scenario === "missing_generation" || scenario === "zero_generation") {
  card._els.keypadKeys["5"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [], "An absent or zero server generation cannot authorize local DTMF");
  assert.match(card._errorMsg, /DTMF is unavailable/);
} else if (scenario === "other_account") {
  card._els.keypadKeys["5"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [], "The other account's visible keypad must never write to this socket");
  assert.match(card._errorMsg, /DTMF is unavailable/);
} else if (scenario === "same_account") {
  card._els.keypadKeys["5"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [{type: "dtmf", digit: "5", duration_ms: 160}]);
  assert.equal(engine.sendDtmf("a", scope(), 20), true);
  assert.equal(engine.sendDtmf("#", scope(), 7000), true);
  assert.equal(engine.sendDtmf("invalid", scope()), false);
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket).slice(1), [
    {type: "dtmf", digit: "A", duration_ms: 40},
    {type: "dtmf", digit: "#", duration_ms: 5000},
  ]);
} else if (scenario === "generation_successor" || scenario === "generation_pending") {
  const predecessor = currentSocket;
  const oldScope = scope();
  await replace("account-b", {generation: 12});
  if (scenario === "generation_pending") {
    assert.equal(card._applySoftphoneSnapshot(engine.softphoneStateFor(scope())), true);
    card._els.keypadKeys["5"].click();
    await flushAudioWorker();
    assert.deepEqual(digits(predecessor), [], "A new accepted generation cannot write to the still-open old socket");
  }
  await engine.close("replace-exact-dtmf-attachment");
  currentSocket = await attach();
  if (scenario === "generation_successor") {
    card._els.keypadKeys["5"].click();
    await flushAudioWorker();
    assert.deepEqual(digits(currentSocket), [], "A delayed old view cannot send to the same Call-ID's successor");
  }
  assert.equal(engine.sendDtmf("4", oldScope), false);
  assert.equal(card._applySoftphoneSnapshot(engine.softphoneStateFor(scope())), true);
  card._els.keypadKeys["6"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [{type: "dtmf", digit: "6", duration_ms: 160}]);
  assert.equal(predecessor.closed, 1);
} else if (scenario === "authorization_revoked" || scenario === "no_control") {
  await replace("account-b", scenario === "no_control" ? {can_control: false} :
    {can_attach_media: false, media_owner: "other"});
  // Leave the view's earlier copy in place: the owner must recheck accepted
  // authority even when a view update is delayed.
  card._els.keypadKeys["5"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [], "Revoked authority denies input before any delayed local cleanup");
  assert.match(card._errorMsg, /DTMF is unavailable/);
} else if (scenario === "socket_replaced") {
  const predecessor = currentSocket;
  const lateClose = predecessor.onclose;
  const lateMessage = predecessor.onmessage;
  await engine.close("reconnect-exact-dtmf-attachment");
  currentSocket = await attach();
  lateClose();
  lateMessage({data: JSON.stringify({audio_direction: "inactive"})});
  card._els.keypadKeys["5"].click();
  assert.equal(socketForTransport(engine._ws), currentSocket);
  assert.equal(currentSocket.closed, 0);
  await flushAudioWorker();
  assert.deepEqual(digits(predecessor), []);
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [{type: "dtmf", digit: "5", duration_ms: 160}]);
} else if (scenario === "unscoped") {
  assert.equal(engine.sendDtmf("5"), false, "An unscoped local DTMF request has no authority");
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), []);
  card._els.keypadKeys["6"].click();
  await flushAudioWorker();
  assert.deepEqual(digits(currentSocket), [{type: "dtmf", digit: "6", duration_ms: 160}]);
}
assert.equal(engine.callId, "call-b");
assert.equal(engine.endpointId, "account-b");
assert.equal(services.length, 0, "Local keypad input does not create another remote control protocol");
await engine.close("dtmf-scope-test-complete");
await turn();
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(context => context.state === "closed"));
assert.ok(sockets.every(socket => socket.closed === 1));
assert.equal(engine._ws, null);
assert.equal(engine._audioSession.audioContext, null);
assert.equal(engine.mediaCleanupPending, false);
assert.equal(engine.softphoneStateFor({endpoint_id: "account-b"}).call_id, "call-b",
  "Retiring local media does not terminate the accepted Call");
