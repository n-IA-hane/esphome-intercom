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
  attachShadow() { this.shadowRoot = {addEventListener() {}}; }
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
const owner = {endpoint_id: "mailbox-account", device_id: "mailbox-device", browser_client: true};
let state = {...owner, state: "in_call", call_id: "mailbox-call", generation: 7,
  sequence: 1, revision: 1, can_control: true, can_attach_media: true,
  media_owner: "self", enabled: true, capabilities: ["audio"]};
const subscriptions = [];
const hangupGate = deferred();
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const subscription = {callback, request, active: true};
    subscriptions.push(subscription);
    if (request.type === "voip_stack/subscribe_account_state") {
      queueMicrotask(() => { if (subscription.active) callback({...state}); });
    }
    return () => { subscription.active = false; };
  }
  async subscribeEvents() { return () => {}; }
}
const connection = new Connection();
const push = patch => {
  state = {...state, ...patch, sequence: state.sequence + 1, revision: state.revision + 1};
  for (const subscription of subscriptions) {
    if (subscription.active && subscription.request.type === "voip_stack/subscribe_account_state") {
      subscription.callback({...state});
    }
  }
};
const hass = {connection, async callWS(request) {
  if (request.type === "auth/sign_path") return {path: request.path};
  if (request.type === "voip_stack/account_state") return {...state};
  assert.equal(request.type, "voip_stack/voicemail/list");
  return {messages: [], total: 0};
}, async callService(domain, service, data) {
  services.push({domain, service, data});
  assert.equal(service, "hangup");
  await hangupGate.promise;
  if (scenario === "current") push({state: "idle", can_attach_media: false, media_owner: "other"});
}};
engine.configure(hass);
const card = new (customElements.get("voip-stack-card"))();
card.config = {mode: "sip_account", device_id: owner.device_id};
card._hass = hass;
// This test observes commands/resources, not DOM geometry or formatting.
card._render = () => {};
card._renderMailbox = () => {};
const release = engine.subscribeAccountState(snapshot => card._applyAccountSnapshot(snapshot), owner);
await until(() => engine._audioSession.ready && engine._callGeneration === 7);
await flushAudioWorker();
const first = {socket: sockets.at(-1), track: tracks.at(-1), context: contexts.at(-1)};
assert.equal(first.socket.messages.filter(message => message.type === "audio_ready").length, 1);
card._mailboxPlaybackScope = {endpoint_id: owner.endpoint_id, call_id: "mailbox-call", generation: 7};
const started = [];
card._startCall = async destination => {
  started.push(destination);
  return {call_id: "next-call", generation: 1};
};
const play = () => card._playMailboxMessage({id: "Test/Casa-2026-12-27_12-05-38",
  address: "mailbox*2026-12-27_12-05-38"});
if (scenario === "replaced_before") {
  // A new occurrence that reuses the Call-ID is not the playback this card started.
  push({generation: 8});
  await until(() => engine._callGeneration === 8);
  await play();
  assert.equal(services.length, 0);
  assert.match(card._errorMsg, /current call/);
} else {
  const pending = play();
  await until(() => services.length === 1);
  assert.equal(services[0].data.call_id, "mailbox-call");
  assert.equal(services[0].data.expected_generation, 7);
  if (scenario === "denied") hangupGate.reject(new Error("hangup denied"));
  if (scenario === "replaced_during") push({generation: 8});
  hangupGate.resolve();
  await pending;
  assert.equal(services.length, 1, "The replacement occurrence must not be terminated");
}
await flushAudioWorker();
assert.deepEqual(started, scenario === "current" ? ["mailbox*2026-12-27_12-05-38"] : []);
if (scenario === "current") {
  assert.equal(first.socket.closed, 1);
  assert.equal(first.track.stops, 1);
}
assert.ok(sockets.every(socket => socket.messages.every(message => message.type !== "dtmf")));
assert.equal(card._mailboxBusy, false);
push({state: "idle", can_attach_media: false, media_owner: "other"});
await engine.close("test_complete");
release();
connection.dispatchEvent(new Event("disconnected"));
assert.ok(sockets.every(socket => socket.closed === 1));
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(context => context.state === "closed"));
