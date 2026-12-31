// Real card, commands, reducer and audio owner; controlled DOM/HA/Web Audio I/O.
import assert from "node:assert/strict";
import {installAudioWorkerPlatform, flushAudioWorker, emitCapture, deliverSocket} from "./support/audio_worker_platform.mjs";
import fs from "node:fs";
import vm from "node:vm";

const scenario = process.argv[2];
const turn = () => new Promise(resolve => setImmediate(resolve));
const until = async predicate => {
  for (let index = 0; index < 100 && !predicate(); index++) await turn();
  assert.ok(predicate(), "The controlled boundary must be reached");
};
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key)};
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
const nodes = () => ({connect: other => other, disconnect() {}});
const tracks = [], contexts = [], sockets = [], errors = [];
class AudioContext {
  constructor() {
    contexts.push(this);
    this.state = "running";
    this.destination = {};
    this.audioWorklet = {addModule: async () => {}};
  }
  getOutputTimestamp() { return {performanceTime: 1, contextTime: 1}; }
  createMediaStreamSource() { return nodes(); }
  createGain() { return {...nodes(), gain: {value: 1}}; }
  async close() { this.state = "closed"; }
}
globalThis.AudioWorkletNode = class {
  constructor(_context, name) {
    this.messages = [];
    this.port = {postMessage: value => this.messages.push(value)};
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
  async enumerateDevices() { return []; },
  addEventListener() {},
}}});
class MediaSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.closed = 0;
    this.frames = [];
    this.bufferedAmount = 0;
    sockets.push(this);
    queueMicrotask(() => {
      if (this.readyState !== 0) return;
      this.readyState = 1;
      this.onopen?.();
      this.onmessage?.({data: JSON.stringify({tx_format: "48000:s16le:1:20",
        rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"})});
    });
  }
  send(value) { this.frames.push(value); }
  close() { this.closed++; this.readyState = 3; this.onclose?.(); }
}
globalThis.WebSocket = MediaSocket;
globalThis.document = Object.assign(new EventTarget(), {hidden: false});
globalThis.window = Object.assign(new EventTarget(), {
  AudioContext, location: {protocol: "https:", host: "ha.test", href: "https://ha.test/"},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});

installAudioWorkerPlatform();

const front = new URL("../custom_components/voip_stack/frontend/", import.meta.url);
const {voipStackEngine: engine} = await import(new URL("voip-stack-engine.js", front));
const cardModel = await import(new URL("voip-stack-card-model.js", front));
const entityIds = await import(new URL("voip-stack-entity-ids.js", front));
const phonebook = await import(new URL("voip-stack-phonebook.js", front));
engine.addEventListener("error", event => errors.push(event.detail));

// Only the DOM renderer is inert. Binding, operation admission, snapshots,
// media authorization and actual AudioSession lifetime all execute normally.
class HTMLElement extends EventTarget {
  constructor() { super(); this.isConnected = true; }
  attachShadow() { return this.shadowRoot = {addEventListener: () => {}, querySelector: () => null}; }
}
const elements = new Map();
const context = vm.createContext({
  __engine: {voipStackEngine: engine}, __cardModel: cardModel, __entityIds: entityIds, __phonebook: phonebook,
  __routePicker: {RouteFields: class { sync() {} }},
  __i18n: {voipStackTranslate: (_hass, value) => String(value ?? "")},
  __cardView: {buildMainCardSkeleton() {}, buildUnconfiguredCardSkeleton() {}},
  HTMLElement, ResizeObserver: class { observe() {} disconnect() {} },
  EventTarget, Event, CustomEvent, URL, performance, console,
  localStorage, sessionStorage, navigator, window, document,
  customElements: {get: key => elements.get(key), define: (key, value) => elements.set(key, value)},
  setTimeout: window.setTimeout, clearTimeout, setInterval: window.setInterval, clearInterval,
  requestAnimationFrame: callback => callback(), encodeURIComponent,
});
let source = fs.readFileSync(new URL("voip-stack-card.js", front), "utf8");
for (const [name, dependency] of [
  ["voip-stack-entity-ids", "__entityIds"], ["voip-stack-i18n", "__i18n"],
  ["voip-stack-engine", "__engine"], ["voip-stack-card-model", "__cardModel"],
  ["voip-stack-card-view", "__cardView"], ["voip-phonebook-card", "__phonebook"],
  ["voip-stack-route-picker", "__routePicker"],
]) {
  source = source.replace(new RegExp(`import\\(\`\\./${name}\\.js[^\`]+\`\\)`),
    `Promise.resolve(globalThis.${dependency})`);
}
source = source
  .replace(/await import[^;]*voip-stack-dashboard-card[^;]*;/, "")
  .replace("class VoipStackCard extends HTMLElement", "export class VoipStackCard extends HTMLElement");
const module = new vm.SourceTextModule(source, {context});
await module.link(() => { throw new Error("Unexpected static card import"); });
await module.evaluate();
const Card = module.namespace.VoipStackCard;
Card.prototype._render = function () {
  this.rendered = {call: this._sessionCallId(), generation: this._sessionCallGeneration(),
    error: this._errorMsg, starting: this._starting};
};

const accounts = new Map(["A", "B"].map(account => [account, {
  endpoint_id: `account-${account}`, device_id: `device-${account}`, browser_client: true,
  call_id: "", generation: 1, dial_id: 1, sequence: 1, revision: 1, state: "idle",
  can_control: true, can_attach_media: false, media_owner: "other", enabled: true,
}]));
const select = request => [...accounts.values()].find(state =>
  request.endpoint_id ? state.endpoint_id === request.endpoint_id
    : request.device_id ? state.device_id === request.device_id : state.endpoint_id === "account-B");
const esp = {device_id: "esp-device", host: "192.0.2.40", kind: "esphome", entities: {
  voip_state: "sensor.esp_state", call: "button.esp_call", decline: "button.esp_decline",
}};
const subscribers = [], services = [], contacts = new Map();
const oldCompletion = deferred();
let holdResolution = false, resolutionEntered = false;
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const state = select(request);
    const row = {callback, request, active: true, endpointId: state?.endpoint_id};
    subscribers.push(row);
    if (request.type === "voip_stack/subscribe_browser_terminal") {
      const key = `${state.endpoint_id}|${request.document_id}`;
      contacts.set(key, row);
      queueMicrotask(() => row.active && callback({endpoint_id: state.endpoint_id, renew_after: 60}));
      return () => { row.active = false; if (contacts.get(key) === row) contacts.delete(key); };
    }
    if (request.type === "voip_stack/subscribe_account_state") {
      queueMicrotask(() => row.active && callback({...state}));
    }
    if (request.type === "voip_stack/subscribe_phone_state") {
      queueMicrotask(() => row.active && callback({kind: "snapshot", revision: 1, phones: []}));
    }
    return () => { row.active = false; };
  }
  async sendMessagePromise(request) {
    if (request.type === "voip_stack/resolve_device") {
      assert.equal(request.device_id, esp.device_id);
      if (holdResolution) { resolutionEntered = true; return oldCompletion.promise; }
      return {device: esp};
    }
    if (request.type === "voip_stack/renew_browser_terminal") {
      return {endpoint_ids: [...accounts.values()].map(state => state.endpoint_id), renew_after: 60};
    }
    throw new Error(`Unexpected connection request ${request.type}`);
  }
}
const connection = new Connection();
const hass = {connection, states: {}, user: {is_admin: true}, config: {location_name: "Office"},
  async callWS(request) {
    if (request.type === "auth/sign_path") return {path: request.path};
    if (request.type === "voip_stack/account_state") {
      const state = select(request);
      assert.ok(state, "Queries use an actual selected account");
      return {...state};
    }
    if (request.type === "call_service") {
      services.push(request);
      throw new Error("Controlled originate failure");
    }
    throw new Error(`Unexpected query ${request.type}`);
  },
  async callService(domain, service, data) {
    services.push({domain, service, data});
    if (domain === "button") return oldCompletion.promise;
    throw new Error("Controlled answer failure");
  },
};
engine.configure(hass);
const card = new Card();
const bind = (mode, device) => card.setConfig({mode, device_id: device});
const emit = (account, patch) => {
  const current = accounts.get(account);
  const next = {...current, ...patch, sequence: current.sequence + 1, revision: current.revision + 1};
  accounts.set(account, next);
  for (const row of [...subscribers]) {
    if (row.active && row.request.type === "voip_stack/subscribe_account_state" &&
        row.endpointId === next.endpoint_id) row.callback({...next});
  }
  return next;
};

if (scenario.startsWith("esp_")) {
  bind("esp_mirror", esp.device_id);
  card._hass = hass;
  await card._findEntityIds();
  assert.equal(card._callButtonEntityId, "button.esp_call");
  holdResolution = scenario.includes("lookup");
  const pending = card._startCall();
  await until(() => holdResolution ? resolutionEntered : services.length === 1);
  if (scenario !== "esp_current_failure") bind("sip_account", "device-B");
  const release = engine.subscribeAccountState(() => {}, {device_id: "device-B"});
  await turn();
  const successor = emit("B", {call_id: "successor", generation: 8, state: "in_call",
    can_attach_media: true, media_owner: "self"});
  await until(() => engine._audioSession.ready && sockets.some(socket =>
    socket.frames.some(frame => typeof frame === "string" && JSON.parse(frame).type === "audio_ready")));
  const socket = sockets.at(-1), track = tracks.at(-1), audio = contexts.at(-1);
  const playback = engine._audioSession.playbackNode;
  const local = engine._localMediaResources.get(successor.endpoint_id);
  assert.ok(local);
  assert.equal(track.stops, 0);
  if (scenario.endsWith("failure")) oldCompletion.reject(new Error("ESP operation failed"));
  else oldCompletion.resolve(holdResolution ? {device: esp} : undefined);
  await pending;
  await turn();
  assert.equal(track.stops, 0, "The retired ESP completion cannot stop the successor microphone");
  assert.equal(socket.closed, 0, "The retired ESP completion cannot close the successor socket");
  assert.equal(audio.state, "running");
  assert.equal(engine._audioSession.playbackNode, playback);
  assert.equal(engine._localMediaResources.get(successor.endpoint_id), local);
  assert.equal(engine.accountStateFor(successor).call_id, "successor");
  assert.equal(engine.accountStateFor(successor).generation, 8);
  if (scenario === "esp_current_failure") {
    assert.equal(card._errorMsg, "ESP operation failed", "A current ESP failure still reaches its view");
  } else {
    assert.equal(card._errorMsg, "", "A retired failure cannot overwrite the rebound view");
    assert.equal(card._sessionCallId(), "successor");
    assert.equal(card._accountSnapshot.generation, 8);
  }
  assert.equal(card._starting, false);
  assert.equal(services.length, holdResolution ? 0 : 1);
  assert.equal(sockets.length, 1, "The old completion cannot trigger replacement media");
  const pcm = Int16Array.from({length: 960}, (_, index) => index % 2 ? -1000 : 1000);
  emitCapture(engine._audioSession.captureNode, pcm.buffer);
  await flushAudioWorker();
  assert.deepEqual(new Uint8Array(socket.frames.at(-1)).slice(1), new Uint8Array(pcm.buffer));
  const inbound = new Uint8Array(1 + pcm.byteLength);
  inbound[0] = 1;
  inbound.set(new Uint8Array(pcm.buffer), 1);
  deliverSocket(socket, inbound.buffer);
  await flushAudioWorker();
  assert.deepEqual(new Uint8Array(playback.messages.at(-1).buffer).slice(1), new Uint8Array(pcm.buffer));
  emit("B", {state: "idle", can_attach_media: false, media_owner: "other"});
  await until(() => track.stops === 1 && socket.closed === 1 && audio.state === "closed");
  release();
} else {
  bind("sip_account", "device-A");
  card._hass = hass;
  await card._subscribeBusEvents();
  await turn();
  const answering = scenario.startsWith("ha_answer");
  if (answering) emit("A", {state: "ringing", call_id: "incoming-A", generation: 7,
    dial_id: 12, direction: "incoming", can_answer: true});
  const pending = answering ? card._answer() : card._startCall("701");
  // _getDeviceInfo resolves in a microtask. Rebinding here precedes command
  // admission, so neither the old nor the new account has accepted an action.
  if (scenario === "ha_visual_config") card.setConfig({...card.config, name: "Renamed view"});
  else {
    bind("sip_account", "device-B");
    if (scenario.endsWith("back")) bind("sip_account", "device-A");
  }
  await pending;
  await turn();
  if (scenario === "ha_visual_config") {
    assert.equal(services.length, 1, "A presentation-only update preserves the admitted intention");
    assert.equal(services[0].service_data.device_id, "device-A");
    assert.equal(services[0].service_data.destination, "701");
    assert.equal(tracks.length, 1);
  } else {
    assert.equal(services.length, 0, "A revoked view cannot send a command to either account");
    assert.equal(tracks.length, 0, "An obsolete view cannot start microphone preparation");
    assert.equal(card._errorMsg, "");
  }
  assert.equal(card._starting, false);
  assert.equal(engine._phoneCommands.pendingCount, 0);
  assert.equal(engine._phoneCommands.answerCount, 0);
  assert.equal(sockets.length, 0);
}

card.disconnectedCallback();
window.dispatchEvent(new Event("pagehide"));
await engine.close("fixture_complete");
await turn();
assert.equal(contacts.size, 0);
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(audio => audio.state === "closed"));
assert.ok(sockets.every(socket => socket.closed === 1));
assert.equal(engine._localMediaResources.size, 0);
assert.equal(errors.length, 0);
