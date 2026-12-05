// Production card, command owner and audio session with controlled HA/Web APIs.
import assert from "node:assert/strict";
import {installAudioWorkerPlatform, flushAudioWorker} from "./support/audio_worker_platform.mjs";

const scenario = process.argv[2];
const turn = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const until = async predicate => {
  for (let index = 0; index < 100; index++) {
    if (predicate()) return;
    await turn();
  }
  assert.ok(predicate(), "The controlled boundary was not reached");
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key)};
};
globalThis.sessionStorage = storage();
globalThis.localStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
globalThis.HTMLElement = class extends EventTarget {
  attachShadow() { this.shadowRoot = {}; }
};
const elements = new Map();
globalThis.customElements = {get: name => elements.get(name),
  define: (name, element) => elements.set(name, element)};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
const tracks = [], contexts = [], sockets = [], services = [];
const node = () => ({connect: other => other, disconnect() {}});
class AudioContext {
  constructor() {
    contexts.push(this);
    this.state = "running";
    this.destination = {};
    this.audioWorklet = {addModule: async () => {}};
  }
  getOutputTimestamp() { return {performanceTime: 1, contextTime: 1}; }
  createMediaStreamSource() { return node(); }
  createGain() { return {...node(), gain: {value: 1}}; }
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
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {mediaDevices: {
  async getUserMedia() {
    const track = {stops: 0, enabled: true, stop() { this.stops++; },
      getSettings: () => ({deviceId: "microphone"})};
    tracks.push(track);
    return {getTracks: () => [track], getAudioTracks: () => [track]};
  },
  enumerateDevices: async () => [],
  addEventListener() {},
}}});
globalThis.WebSocket = class {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor(url) {
    sockets.push(this);
    this.url = url;
    this.readyState = 1;
    this.closed = 0;
    this.messages = [];
    queueMicrotask(() => {
      this.onopen?.();
      this.onmessage?.({data: JSON.stringify({tx_format: "48000:s16le:1:20",
        rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"})});
    });
  }
  send(value) { this.messages.push(typeof value === "string" ? JSON.parse(value) : value); }
  close() { this.closed++; this.readyState = 3; this.onclose?.(); }
};
globalThis.document = Object.assign(new EventTarget(), {hidden: false});
globalThis.window = Object.assign(new EventTarget(), {
  AudioContext, location: {protocol: "https:", host: "ha.test"},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
installAudioWorkerPlatform();

const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js?v=dev");
await import("../custom_components/voip_stack/frontend/voip-stack-card.js?v=dev");
const owner = {endpoint_id: "mailbox-account", device_id: "mailbox-device", softphone: true};
let state = {...owner, state: "in_call", call_id: "mailbox-call", generation: 7,
  sequence: 1, revision: 1, can_control: true, can_attach_media: true,
  media_owner: "self", enabled: true, capabilities: ["audio"]};
const subscriptions = [];
let operationListener = null, operationUnsubscribed = 0, listRequests = 0;
const listGate = deferred();
const selected = {messages: [{id: "message"}], selections: {message: "01#"}};
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const subscription = {callback, request, active: true};
    subscriptions.push(subscription);
    if (request.type === "voip_stack/subscribe_ha_softphone_state") {
      queueMicrotask(() => { if (subscription.active) callback({...state}); });
    }
    return () => { subscription.active = false; };
  }
  async subscribeEvents(callback, event) {
    assert.equal(event, "voip_stack_voicemail_operation");
    operationListener = callback;
    return () => { operationUnsubscribed++; operationListener = null; };
  }
}
const connection = new Connection();
const push = patch => {
  state = {...state, ...patch, sequence: state.sequence + 1, revision: state.revision + 1};
  for (const subscription of subscriptions) {
    if (subscription.active && subscription.request.type === "voip_stack/subscribe_ha_softphone_state") {
      subscription.callback({...state});
    }
  }
};
const hass = {connection, async callWS(request) {
  if (request.type === "auth/sign_path") return {path: request.path};
  if (request.type === "voip_stack/ha_softphone_state") return {...state};
  assert.equal(request.type, "voip_stack/voicemail/list");
  if (!request.call_id) return {messages: [], total: 0};
  assert.equal(request.call_id, "mailbox-call");
  assert.equal(request.endpoint_id, owner.endpoint_id);
  listRequests++;
  return listGate.promise;
}, async callService(domain, service, data) {
  services.push({domain, service, data});
  assert.equal(service, "hangup");
  push({state: "idle", can_attach_media: false, media_owner: "other"});
}};
engine.configure(hass);
const card = new (customElements.get("voip-stack-card"))();
card.config = {mode: "ha_softphone", device_id: owner.device_id};
card._hass = hass;
// This test observes commands/resources, not DOM geometry or formatting.
card._render = () => {};
card._renderMailbox = () => {};
const release = engine.subscribeSoftphoneState(snapshot => card._applySoftphoneSnapshot(snapshot), owner);
await until(() => engine._audioSession.ready && engine._callGeneration === 7);
await flushAudioWorker();
const first = {socket: sockets.at(-1), track: tracks.at(-1), context: contexts.at(-1)};
assert.equal(first.socket.messages.filter(message => message.type === "audio_ready").length, 1);
card._mailboxCallId = "mailbox-call";
card._mailboxPlaybackScope = {endpoint_id: owner.endpoint_id, call_id: "mailbox-call", generation: 7};
const remove = scenario.includes("confirmation");
const pending = card._mailboxMessage("message", remove);
await until(() => listRequests === 1);
if (remove) {
  listGate.resolve(selected);
  await until(() => first.socket.messages.filter(message => message.type === "dtmf").length === 4);
}
const obsolete = scenario.startsWith("late_");
let successor = null;
if (obsolete) {
  push({generation: 8});
  await until(() => engine._audioSession.ready && engine._callGeneration === 8 && sockets.length === 2);
  successor = {socket: sockets.at(-1), track: tracks.at(-1), context: contexts.at(-1)};
  assert.equal(first.socket.closed, 1);
  assert.equal(first.track.stops, 1);
  assert.equal(first.context.state, "closed");
}
if (scenario.includes("confirmation")) {
  if (["stale_confirmation_generation", "missing_confirmation_generation"].includes(scenario)) {
    operationListener({data: {call_id: "mailbox-call", mailbox_id: owner.endpoint_id,
      message_id: "message", operation: "deleted",
      ...(scenario === "stale_confirmation_generation" ? {generation: 6} : {})}});
    await turn();
    assert.equal(services.length, 0, "An uncorrelated operation event cannot confirm this generation");
    assert.equal(card._mailboxBusy, true);
    assert.equal(operationUnsubscribed, 0);
  }
  operationListener({data: {call_id: "mailbox-call", mailbox_id: owner.endpoint_id,
    generation: 7, message_id: "message", operation: "deleted"}});
} else if (scenario.includes("failure")) {
  listGate.reject(new Error("Archive list failed"));
} else {
  listGate.resolve(selected);
}
await pending;
await flushAudioWorker();
if (obsolete) {
  assert.equal(services.length, 0, "An old mailbox callback cannot terminate the replacement occurrence");
  assert.equal(successor.socket.messages.filter(message => message.type === "dtmf").length, 0,
    "Digits selected for the old mailbox cannot enter the replacement media socket");
  assert.equal(successor.socket.closed, 0);
  assert.equal(successor.track.stops, 0);
  assert.equal(successor.context.state, "running");
  assert.equal(engine._callGeneration, 8);
  assert.equal(card._softphoneSnapshot.generation, 8);
  assert.equal(card._softphoneSnapshot.state, "in_call");
  assert.equal(card._errorMsg, "", "An obsolete failure must not overwrite the current view");
} else if (remove || scenario.includes("failure")) {
  assert.equal(services.length, 1);
  assert.equal(services[0].data.call_id, "mailbox-call");
  assert.equal(services[0].data.expected_generation, 7);
  await until(() => first.socket.closed === 1 && first.track.stops === 1);
  assert.equal(first.context.state, "closed");
  if (scenario.includes("failure")) assert.match(card._errorMsg, /Archive list failed/);
} else {
  assert.deepEqual(first.socket.messages.filter(message => message.type === "dtmf").map(message => message.digit),
    ["0", "1", "#"]);
  assert.equal(services.length, 0);
}
if (remove) assert.equal(operationUnsubscribed, 1);
assert.equal(card._mailboxBusy, false);
push({state: "idle", can_attach_media: false, media_owner: "other"});
await engine.close("test_complete");
release();
connection.dispatchEvent(new Event("disconnected"));
assert.ok(sockets.every(socket => socket.closed === 1));
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(context => context.state === "closed"));
