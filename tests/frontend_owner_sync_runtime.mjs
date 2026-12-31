// The production dashboard consumes the production engine's ordered replica.
// This host controls DOM rendering and HA transport, never PBX/media decisions.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {pathToFileURL} from 'node:url';

const scenario = process.argv[2];
const root = new URL('../custom_components/voip_stack/frontend/', import.meta.url).pathname;
const model = await import(pathToFileURL(root + 'voip-stack-dashboard-model.js'));
const cardModel = await import(pathToFileURL(root + 'voip-stack-card-model.js'));
const {VoipEntityIds} = await import(pathToFileURL(root + 'voip-stack-entity-ids.js'));
const source = fs.readFileSync(root + 'voip-stack-dashboard-card.js', 'utf8');
const klass = source.slice(source.indexOf('class VoipStackDashboardCard'),
  source.indexOf('\nif (!customElements.get('));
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
globalThis.document = new EventTarget();
globalThis.window = Object.assign(new EventTarget(), {
  location: {protocol: 'https:', host: 'ha.test'},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
let captures = 0, sockets = 0;
Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {
  mediaDevices: {
    enumerateDevices: async () => [], addEventListener() {},
    getUserMedia: async () => {
      captures++;
      throw new Error('Viewing an account is not authorization to acquire media');
    },
  },
}});
globalThis.WebSocket = class {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor() {
    sockets++;
    throw new Error('Viewing an account is not authorization to open media');
  }
};
const {voipStackEngine: engine} = await import(pathToFileURL(root + 'voip-stack-engine.js'));
class Element {
  constructor() { this.isConnected = true; }
  attachShadow() { this.shadowRoot = {addEventListener() {}}; }
}
class Observer { observe() {} disconnect() {} }
const settle = () => new Promise(resolve => setImmediate(resolve));
const phone = identity => ({endpoint_id: identity, device_id: 'retained-device',
  name: identity, kind: 'sip_account', browser_client: true, calls: [], availability: 'available'});
const snapshot = (identity, sequence = 1, callId = `${identity}-call`) => ({
  endpoint_id: identity, device_id: 'retained-device', state: 'in_call', call_id: callId,
  generation: sequence, sequence, revision: sequence,
  can_control: false, can_attach_media: false, media_owner: 'other',
});
const reads = [], streams = [];
let current = 'account-A';
let catalog = [phone(current)];
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const stream = {callback, request, active: true};
    streams.push(stream);
    if (request.type === 'voip_stack/subscribe_browser_terminal') {
      queueMicrotask(() => {
        if (stream.active) callback({endpoint_id: current, lease_seconds: 180, renew_after: 60});
      });
    }
    return () => { stream.active = false; };
  }
  async sendMessagePromise(request) {
    if (request.type === 'voip_stack/renew_browser_terminal') {
      return {endpoint_ids: [current], renew_after: 60};
    }
    assert.equal(request.type, 'voip_stack/list_devices');
    return {devices: catalog};
  }
}
const connection = new Connection();
let hass = {language: 'en', states: {}, entities: {}, connection,
  callWS: request => {
    assert.equal(request.type, 'voip_stack/account_state');
    assert.equal(request.device_id, 'retained-device');
    const identity = current;
    return new Promise((resolve, reject) => reads.push({identity, resolve, reject}));
  },
};
const context = vm.createContext({HTMLElement: Element, ResizeObserver: Observer,
  VoipEntityIds, voipStackEngine: engine, ...model, ...cardModel,
  voipStackTranslate: (_hass, text) => text, console});
vm.runInContext(klass + '\nthis.Card = VoipStackDashboardCard;', context);
const card = new context.Card();
card._render = () => {};
card.setConfig({device_id: 'retained-device'});
card.hass = hass;
await settle();
assert.deepEqual(reads.map(read => read.identity), ['account-A']);
const push = state => {
  for (const stream of streams) {
    if (stream.active && stream.request.type === 'voip_stack/subscribe_account_state') {
      stream.callback(state);
    }
  }
};
const rebind = async identity => {
  current = identity;
  catalog = [phone(identity)];
  hass = {...hass, entities: {}};
  card.hass = hass;
  await settle();
  assert.equal(card._owner().endpoint_id, identity);
};

if (scenario === 'late_reject' || scenario === 'late_success') {
  const epoch = card._epoch;
  await rebind('account-B');
  assert.equal(card._epoch, epoch, 'The same native device and HA connection remain');
  assert.deepEqual(reads.map(read => read.identity), ['account-A', 'account-B'],
    'A view query for B does not wait on retired A work');
  reads[1].resolve(snapshot('account-B', 2));
  await settle();
  assert.equal(card._ownerSnapshot.endpoint_id, 'account-B');
  if (scenario === 'late_reject') reads[0].reject(new Error('Retired A read failed'));
  else reads[0].resolve(snapshot('account-A'));
  await settle();
  assert.equal(card._error, '', 'Retired A work cannot publish an error on B');
  assert.equal(card._ownerSnapshot.endpoint_id, 'account-B');
  assert.equal(card._ownerSnapshot.generation, 2);
} else if (scenario === 'return_to_A') {
  await rebind('account-B');
  await rebind('account-A');
  const successor = snapshot('account-A', 3, 'replacement-A');
  reads[2].resolve(successor);
  await settle();
  reads[0].reject(new Error('Retired first A read failed'));
  reads[1].resolve(snapshot('account-B', 2));
  await settle();
  assert.equal(card._error, '');
  assert.equal(card._ownerSnapshot.call_id, 'replacement-A');
  assert.equal(card._ownerSnapshot.generation, 3);
} else if (scenario === 'newer_push') {
  const successor = snapshot('account-A', 2, 'successor');
  push(successor);
  assert.equal(card._ownerSnapshot.call_id, 'successor');
  reads[0].resolve(snapshot('account-A'));
  await settle();
  assert.equal(card._ownerSnapshot.call_id, 'successor',
    'A late query cannot bypass the engine reducer and replace a newer push');
  assert.equal(engine.accountStateFor({endpoint_id: 'account-A'}).generation, 2);
  assert.equal(card._error, '');
} else if (scenario === 'current_failure') {
  reads[0].reject(new Error('Current A read failed'));
  await settle();
  assert.equal(card._error, 'Current A read failed');
  await settle();
  assert.equal(reads.length, 1, 'Completion does not create an immediate retry loop');
  await rebind('account-B');
  reads[1].resolve(snapshot('account-B', 2));
  await settle();
  assert.equal(card._error, '', 'A new binding can recover from the previous error');
  assert.equal(card._ownerSnapshot.endpoint_id, 'account-B');
} else if (scenario === 'queued_rebind') {
  // Queue a reply, then replace the selected account before its microtask can
  // deliver. The new native catalog is also fed through the real phone stream.
  reads[0].resolve(snapshot('account-A'));
  current = 'account-B';
  catalog = [phone(current)];
  for (const stream of streams) {
    if (stream.active && stream.request.type === 'voip_stack/subscribe_phone_states') {
      stream.callback({kind: 'snapshot', revision: 1, phones: catalog});
    }
  }
  await rebind('account-B');
  assert.deepEqual(reads.map(read => read.identity), ['account-A', 'account-B']);
  reads[1].resolve(snapshot('account-B', 2));
  await settle();
  assert.equal(card._ownerSnapshot.endpoint_id, 'account-B');
  assert.equal(card._error, '');
} else {
  throw new Error(`Unknown scenario: ${scenario}`);
}

assert.equal(captures, 0, 'No view binding acquires a microphone');
assert.equal(sockets, 0, 'No view binding opens a media socket');
assert.equal(engine.active, false);
assert.equal(engine.localMediaCallIdFor('account-A'), '');
assert.equal(engine.localMediaCallIdFor('account-B'), '');
const rendered = card._ownerSnapshot;
card.isConnected = false;
card.disconnectedCallback();
push(snapshot(current, 4, 'after-unmount'));
await settle();
assert.equal(card._ownerSnapshot, rendered, 'The retired view receives no further callbacks');
assert.equal(engine.accountStateFor({endpoint_id: current}).call_id, 'after-unmount',
  'The document replica continues without a mounted dashboard');
connection.dispatchEvent(new Event('disconnected'));
await settle();
assert.equal(streams.filter(stream => stream.active).length, 0);
console.log(JSON.stringify({scenario, ordered_replica: true, exact_binding: true,
  no_view_media_authority: true, document_without_views: true, subscriptions_drained: true}));
