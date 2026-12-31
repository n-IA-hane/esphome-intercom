// Only HA transport and DOM are controlled. The dashboard, ordered replicas
// and phone command owner are the actual production components.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const scenario = process.argv[2];
const frontend = new URL("../custom_components/voip_stack/frontend/", import.meta.url);
const storage = () => {
  const entries = new Map();
  return {getItem: key => entries.get(key) || null,
    setItem: (key, value) => entries.set(key, String(value)),
    removeItem: key => entries.delete(key)};
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
globalThis.document = new EventTarget();
globalThis.window = Object.assign(new EventTarget(), {
  location: {protocol: "https:", host: "ha.test"},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
let captures = 0, sockets = 0;
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {
  mediaDevices: {enumerateDevices: async () => [], addEventListener() {},
    getUserMedia() { captures++; throw Error("This view has no media grant"); }},
}});
globalThis.WebSocket = class {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor() { sockets++; throw Error("This view has no media grant"); }
};

const {voipStackEngine: engine} = await import(new URL("voip-stack-engine.js", frontend));
const model = await import(new URL("voip-stack-dashboard-model.js", frontend));
const cardModel = await import(new URL("voip-stack-card-model.js", frontend));
const view = await import(new URL("voip-stack-dashboard-view.js", frontend));
const {VoipEntityIds} = await import(new URL("voip-stack-entity-ids.js", frontend));
const source = fs.readFileSync(new URL("voip-stack-dashboard-card.js", frontend), "utf8");
const klass = source.slice(source.indexOf("class VoipStackDashboardCard"),
  source.indexOf("\nif (!customElements.get("));
class Element {
  constructor() { this.isConnected = true; }
  attachShadow() { this.shadowRoot = {addEventListener() {}}; }
}
class Observer { observe() {} disconnect() {} }
const context = vm.createContext({HTMLElement: Element, ResizeObserver: Observer,
  VoipEntityIds, voipStackEngine: engine, ...model, ...cardModel, ...view,
  voipStackTranslate: (_hass, text) => text, console});
vm.runInContext(klass + "\nthis.Dashboard = VoipStackDashboardCard;", context);

const settle = () => new Promise(resolve => setImmediate(resolve));
const account = {endpoint_id: "desk", device_id: "desk-device", name: "Desk",
  kind: "sip_account", browser_client: true, ha_client_supported: true,
  state: "ringing", availability: "available", calls: []};
const otherAccount = {...account, endpoint_id: "other", device_id: "other-device"};
const observed = (generation = 7, callId = "same-call") => ({
  endpoint_id: account.endpoint_id, device_id: account.device_id,
  call_id: callId, generation, dial_id: generation + 10,
  sequence: generation + 20, revision: generation + 30,
  state: "ringing", direction: "incoming", role: "callee", caller: "111",
  can_control: true, can_answer: true, can_attach_media: false, media_owner: "other",
  video_offered: true, video_requested: true, video_active: false,
  video_camera_send_enabled: true, send_video: true, auto_answer: false,
});
const callFor = (generation = 7, id = "same-call") => ({
  id, generation, state: "early", direction: "incoming", peer_name: "Current peer",
});
const streams = [], reads = [], services = [];
class Connection extends EventTarget {
  connected = true;
  async subscribeMessage(callback, request) {
    const stream = {callback, request, active: true};
    streams.push(stream);
    return () => { stream.active = false; };
  }
  async sendMessagePromise(request) {
    if (request.type === "voip_stack/list_devices") return {devices: [account, otherAccount]};
    if (request.type === "voip_stack/renew_browser_terminal") {
      return {endpoint_ids: [account.endpoint_id], renew_after: 60};
    }
    throw Error(`Unexpected connection request: ${request.type}`);
  }
}
const connection = new Connection();
const hass = {language: "en", states: {}, entities: {}, connection,
  callWS: request => {
    assert.equal(request.type, "voip_stack/account_state");
    assert.equal(request.endpoint_id, account.endpoint_id);
    assert.equal(request.device_id, account.device_id);
    return new Promise((resolve, reject) => reads.push({request, resolve, reject}));
  },
  callService: async (domain, service, data) => {
    services.push({domain, service, data});
    return {};
  },
};
const dashboard = new context.Dashboard();
dashboard._render = () => {};
dashboard.setConfig({device_id: account.device_id});
dashboard.hass = hass;
await settle();
await settle();
assert.equal(reads.length, 1);

const emit = (type, value) => {
  const stream = streams.findLast(item => item.active && item.request.type === type);
  assert.ok(stream, `A real ${type} subscription must be active`);
  stream.callback(value);
};
let monitorRevision = 0;
const monitor = call => emit("voip_stack/subscribe_phone_states", {
  kind: monitorRevision ? "delta" : "snapshot", revision: ++monitorRevision,
  phones: [{...account, calls: [call]}, {...otherAccount, calls: [call]}],
});
const pushDocument = state => emit("voip_stack/subscribe_account_state", state);
const old = observed();
if (scenario !== "matching") old.remote_held = true;
const firstCall = callFor();
monitor(firstCall);

if (scenario !== "held_old_query") {
  reads[0].resolve(old);
  await settle();
  assert.equal(dashboard._ownerSnapshot, engine.accountStateFor(account));
}
let call = firstCall;
let snapshot = old;
if (["monitor_ahead", "held_old_query"].includes(scenario)) {
  call = callFor(8);
  monitor(call);
  if (scenario === "held_old_query") {
    reads[0].resolve(old);
    await settle();
  }
} else if (scenario === "document_ahead") {
  snapshot = observed(8);
  pushDocument(snapshot);
} else if (scenario === "different_call") {
  call = callFor(7, "another-call");
  monitor(call);
} else if (scenario === "zero_generation") {
  call = callFor(0);
  monitor(call);
} else if (scenario === "missing_generation") {
  call = callFor();
  delete call.generation;
  monitor(call);
} else if (!["matching", "other_endpoint"].includes(scenario)) {
  throw Error(`Unknown scenario: ${scenario}`);
}

const owner = scenario === "other_endpoint"
  ? engine.phoneStateFor(otherAccount.endpoint_id) : dashboard._owner();
assert.ok(owner);
const selected = owner.calls[0];
const acceptedMonitor = engine.phoneStateSnapshot();
const acceptedDocument = engine.accountStateFor(account);
const projection = dashboard._callSnapshot(owner, selected);
assert.equal(projection.endpoint_id, owner.endpoint_id);
assert.equal(projection.call_id, selected.id);
assert.equal(projection.generation, selected.generation);
assert.equal(projection.peer_name, "Current peer");
assert.equal(projection.state, "ringing");
const exact = scenario === "matching";
for (const field of ["dial_id", "can_answer", "video_offered", "video_requested",
    "video_camera_send_enabled", "send_video", "caller"]) {
  assert.equal(projection[field], exact ? snapshot[field] : undefined,
    `${scenario}: ${field} belongs only to the exact document occurrence`);
}

// Render the real header against a tiny DOM. It must consume that same join,
// rather than reading predecessor camera/caller fields through another path.
const node = (tagName = "div") => ({tagName, hidden: false, disabled: false,
  textContent: "", className: "", children: [],
  classList: {
    tokens: new Set(),
    toggle(name, force) {
      if (force) this.tokens.add(name);
      else this.tokens.delete(name);
      return this.tokens.has(name);
    },
  },
  append(...children) { this.children.push(...children); },
  replaceChildren(...children) { this.children = children; },
  setAttribute() {}, querySelector() { return this.child ||= node(); }});
document.createElement = tagName => node(tagName);
dashboard._els = Object.fromEntries([
  "ownerCall", "callIcon", "callLabel", "callPeer", "callDevice", "callNumber",
  "answerVideo", "answer", "decline", "hangup", "moreCalls",
].map(key => [key, node()]));
dashboard._renderHeader({...owner, calls: [{...selected, held: true}]});
assert.ok(dashboard._els.callLabel.classList.tokens.has("held"));
dashboard._renderHeader(owner);
assert.ok(!dashboard._els.callLabel.classList.tokens.has("held"),
  "A stale held document must not style the current call");
assert.equal(dashboard._els.answerVideo.hidden, !exact,
  "A previous document occurrence cannot offer camera answer for the monitor Call");
assert.equal(dashboard._els.callNumber.textContent, exact ? "111" : "");

// The details surface consumes the same accepted occurrence as the header.
// Creating real view elements over an inert DOM keeps the rendering algorithm
// in production code and introduces no local Call or media authority.
dashboard._detailKey = `endpoint:${owner.endpoint_id}`;
dashboard._tileData.set(dashboard._detailKey,
  {...owner, owner: owner.endpoint_id === account.endpoint_id});
Object.assign(dashboard._els, {detailsTitle: node(), detailsSummary: node(), detailsRows: node()});
dashboard._renderDetails();
const detailsRow = dashboard._els.detailsRows.children[0];
assert.equal(detailsRow.children.find(child => child.className === "details-peer").textContent,
  selected.peer_name);
const actionButtons = detailsRow.children.find(child => child.className === "details-actions").children;
const actionLabels = actionButtons.map(button =>
  button.children.find(child => child.tagName === "span").textContent);
assert.deepEqual(actionLabels, scenario === "other_endpoint" ? []
  : exact ? ["Answer with video", "Answer audio only", "Decline"] : ["Answer", "Decline"],
  "The details surface cannot inherit a predecessor's video offer or another account's controls");
assert.equal(engine.phoneStateSnapshot(), acceptedMonitor);
assert.equal(engine.accountStateFor(account), acceptedDocument);

// A fresh command query admits the current generation. An old monitor view
// cannot act on a newer document occurrence; a newer monitor must not inherit
// the previous Dial ID and falsely reject the still-valid command.
if (["matching", "monitor_ahead", "held_old_query", "document_ahead"].includes(scenario)) {
  const action = dashboard._runAction("decline", owner, selected);
  await settle();
  assert.equal(reads.length, 2);
  const currentGeneration = scenario === "matching" ? 7 : 8;
  reads[1].resolve(observed(currentGeneration));
  await action;
  if (scenario === "document_ahead") {
    assert.equal(services.length, 0);
    assert.match(dashboard._error, /no longer ringing/);
  } else {
    assert.equal(dashboard._error, "");
    assert.equal(services.length, 1);
    assert.equal(services[0].domain, "voip_stack");
    assert.equal(services[0].service, "decline");
    assert.equal(services[0].data.device_id, account.device_id);
    assert.equal(services[0].data.call_id, selected.id);
    assert.equal(services[0].data.expected_generation, currentGeneration);
    assert.equal(services[0].data.dial_id, exact ? old.dial_id : undefined);
  }
}
assert.equal(captures, 0);
assert.equal(sockets, 0);
assert.equal(engine.localMediaCallIdFor(account.endpoint_id), "");
assert.equal(engine.localMediaCallIdFor(otherAccount.endpoint_id), "");
dashboard._els = null;
dashboard.isConnected = false;
dashboard.disconnectedCallback();
window.dispatchEvent(new Event("pagehide"));
connection.connected = false;
connection.dispatchEvent(new Event("disconnected"));
await settle();
assert.ok(streams.every(stream => !stream.active));
console.log(JSON.stringify({scenario, ordered_inputs: true, exact_occurrence_join: true,
  current_command_fenced: true, no_media_authority: true}));
