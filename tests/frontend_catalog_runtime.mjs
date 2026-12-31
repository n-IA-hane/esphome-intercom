// Execute production catalog, dashboard and model code at controlled DOM/RPC boundaries.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {pathToFileURL} from 'node:url';

const repo = new URL('../', import.meta.url).pathname;
const root = repo.replace(/\/$/, '') + '/custom_components/voip_stack/frontend/';
const model = await import(pathToFileURL(root+'voip-stack-dashboard-model.js'));
const {VoipEntityIds} = await import(pathToFileURL(root+'voip-stack-entity-ids.js'));
const cardModel = await import(pathToFileURL(root+'voip-stack-card-model.js'));
const source = fs.readFileSync(root+'voip-stack-dashboard-card.js', 'utf8');
const klass = source.slice(source.indexOf('class VoipStackDashboardCard'), source.indexOf('\nif (!customElements.get('));

class Element {
  constructor() {this.isConnected=true;}
  attachShadow() {this.shadowRoot={addEventListener() {}};}
}
class Observer {observe(){} disconnect(){}}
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
Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {
  mediaDevices: {enumerateDevices: async () => [], addEventListener() {}},
}});
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
const {voipStackEngine: engine} = await import(pathToFileURL(root + 'voip-stack-engine.js'));
const streams = [];
class Connection extends EventTarget {
  constructor(catalog) { super(); this.catalog = catalog; }
  async subscribeMessage(callback, request) {
    const stream = {connection: this, callback, request, active: true};
    streams.push(stream);
    if (request.type === 'voip_stack/subscribe_browser_terminal') {
      const phone = this.catalog().find(value => request.endpoint_id
        ? value.endpoint_id === request.endpoint_id : value.device_id === request.device_id);
      if (phone) queueMicrotask(() => {
        if (stream.active) callback({endpoint_id: phone.endpoint_id, lease_seconds: 180, renew_after: 60});
      });
    }
    return () => { stream.active = false; };
  }
  emitPhones(event) {
    for (const stream of streams) {
      if (stream.active && stream.connection === this &&
          stream.request.type === 'voip_stack/subscribe_phone_states') stream.callback(event);
    }
  }
  async sendMessagePromise(request) {
    assert.equal(request.type, 'voip_stack/renew_browser_terminal');
    return {endpoint_ids: this.catalog().map(phone => phone.endpoint_id), renew_after: 60};
  }
}
const stateFor = (phone, patch = {}) => ({
  endpoint_id: phone?.endpoint_id || '', device_id: phone?.device_id || '',
  state: 'idle', call_id: '', generation: 1, sequence: 1, revision: 1,
  can_control: false, can_attach_media: false, ...patch,
});
const context=vm.createContext({HTMLElement:Element, ResizeObserver:Observer, VoipEntityIds,
  voipStackEngine:engine, ...model, ...cardModel,
  voipStackTranslate:(_hass,text)=>text, console});
vm.runInContext(klass+'\nthis.Card=VoipStackDashboardCard;', context);
const card=new context.Card();
// Render is an output sink, not the catalog's owner or invalidation mechanism.
card._render=()=>{};
const old={endpoint_id:'old',device_id:'old-device',name:'Old phone',kind:'sip_account',
  state:'idle',availability:'available',calls:[],browser_client:true};
let catalog=[old], requests=0;
const connection = new Connection(() => catalog);
connection.sendMessagePromise = async request => {
  if (request.type === 'voip_stack/renew_browser_terminal') {
    return {endpoint_ids: catalog.map(phone => phone.endpoint_id), renew_after: 60};
  }
  assert.equal(request.type, 'voip_stack/list_devices');
  requests++;
  return {devices: catalog.map(phone => ({...phone})), entity_ids: {phonebook: 'sensor.phonebook'}};
};
let hass = {language: 'en', entities: {},
  states: {'sensor.phonebook': {attributes: {roster_json: '[]'}}}, connection,
  callWS: async request => {
    assert.equal(request.type, 'voip_stack/account_state');
    return stateFor(catalog.find(phone => request.endpoint_id
      ? phone.endpoint_id === request.endpoint_id : phone.device_id === request.device_id));
  },
};
const settle = () => new Promise(resolve => setImmediate(resolve));
card.setConfig({device_id:'old-device'});
card.hass=hass;
await settle();
connection.emitPhones({kind:'snapshot',revision:0,phones:[old]});
await settle();
const before={requests,owner:card._owner()?.endpoint_id,devices:card._devices.length};
assert.deepEqual(before,{requests:1,owner:'old',devices:1});

const added={endpoint_id:'new',device_id:'new-device',name:'New phone',kind:'sip_account',
  state:'idle',availability:'available',calls:[],browser_client:true};
catalog.push(added);
connection.emitPhones({kind:'delta',revision:1,phones:[added]});
hass={...hass,entities:{'sensor.new_phone':{entity_id:'sensor.new_phone'}}};
card.hass=hass;
await settle();
card.setConfig({device_id:'new-device'});
await settle();
const refreshed={requests,owner:card._owner()?.endpoint_id,devices:card._devices.length,
  phoneInStream:card._store.phones.has('new'),selected:card._config.device_id};
assert.deepEqual(refreshed,{requests:2,owner:'new',devices:2,phoneInStream:true,selected:'new-device'});

// Rename and a changed native device identity reach the retained selection.
catalog=[old,{...added,name:'Renamed phone',device_id:'renamed-device'}];
connection.emitPhones({kind:'delta',revision:2,phones:[catalog[1]]});
hass={...hass,entities:{}};card.hass=hass;
await settle();card.setConfig({device_id:'renamed-device'});
assert.equal(requests,3);assert.equal(card._owner().device_id,'renamed-device');
assert.equal(card._owner().name,'Renamed phone');

// Native removal retires the owner even when a phone stream update is late.
catalog=[old];hass={...hass,entities:{}};card.hass=hass;
await settle();
assert.equal(requests,4);assert.equal(card._owner(),null);assert.equal(card._ownerSelector,'');

// Independent consumers of the same native catalog share one request.
let complete, sharedRequests=0;
const sharedConnection={sendMessagePromise:()=>{sharedRequests++;return new Promise(resolve=>complete=resolve);}};
const sharedHass={connection:sharedConnection,entities:{},states:{}};
const first=new VoipEntityIds(),second=new VoipEntityIds();
first.update(sharedHass,()=>{});second.update(sharedHass,()=>{});
assert.equal(sharedRequests,1);
complete({devices:[old],entity_ids:{phonebook:'sensor.shared'}});
await Promise.all([first._pending,second._pending]);
assert.equal(first.phonebook,'sensor.shared');assert.equal(second.devices[0].endpoint_id,'old');

// A shared phonebook disappearance invalidates once for all retained consumers.
const presentHass={...sharedHass,states:{'sensor.shared':{}}};
first.update(presentHass,()=>{});second.update(presentHass,()=>{});
first.update(sharedHass,()=>{});second.update(sharedHass,()=>{});
assert.equal(sharedRequests,2);
complete({devices:[added],entity_ids:{phonebook:null}});
await Promise.all([first._pending,second._pending]);
assert.equal(first.devices[0].endpoint_id,'new');assert.equal(second.devices[0].endpoint_id,'new');

// Invalidation during a shared pending request cannot publish its late result.
first.refresh(sharedHass,()=>{});second.update(sharedHass,()=>{});
const superseded=[first._pending,second._pending],finishSuperseded=complete;
assert.equal(sharedRequests,3);
first.refresh(sharedHass,()=>{});
assert.equal(sharedRequests,4);
complete({devices:[added],entity_ids:{phonebook:'sensor.latest'}});await first._pending;
finishSuperseded({devices:[old],entity_ids:{phonebook:'sensor.stale'}});await Promise.all(superseded);
if(second._pending)await second._pending;
assert.equal(first.phonebook,'sensor.latest');assert.equal(second.phonebook,'sensor.latest');
assert.equal(second.devices[0].endpoint_id,'new');assert.equal(sharedRequests,4);

// A newer native registry response wins when RPCs finish out of order.
let late, current;
const racingConnection={sendMessagePromise:()=>new Promise(resolve=>{
  if(!late)late=resolve;else current=resolve;
})};
const racing=new VoipEntityIds();
const oldHass={connection:racingConnection,entities:{},states:{}};
racing.update(oldHass,()=>{});const obsoletePending=racing._pending;
racing.update({...oldHass,entities:{}},()=>{});
current({devices:[added],entity_ids:{phonebook:'sensor.current'}});await racing._pending;
late({devices:[old],entity_ids:{phonebook:'sensor.obsolete'}});await obsoletePending;
assert.equal(racing.phonebook,'sensor.current');assert.equal(racing.devices[0].endpoint_id,'new');

// Connection replacement does not wait for the previous server's RPC.
let oldFinish, newFinish;
const previous={sendMessagePromise:()=>new Promise(resolve=>oldFinish=resolve)};
const replacement={sendMessagePromise:()=>new Promise(resolve=>newFinish=resolve)};
const resolver=new VoipEntityIds();
resolver.update({connection:previous,entities:{},states:{}},()=>{});const previousPending=resolver._pending;
resolver.update({connection:replacement,entities:{},states:{}},()=>{});
newFinish({devices:[added],entity_ids:{phonebook:'sensor.new_server'}});await resolver._pending;
oldFinish({devices:[old],entity_ids:{phonebook:'sensor.old_server'}});await previousPending;
assert.equal(resolver.phonebook,'sensor.new_server');assert.equal(resolver.devices[0].endpoint_id,'new');

// A failed refresh recovers on the same connection without a polling timer.
let fail=true,retries=0;
const retryConnection={sendMessagePromise:async()=>{
 retries++;if(fail)throw new Error('Temporary lookup failure');return {devices:[added]};
}};
const retryHass={connection:retryConnection,entities:{},states:{}};
const retry=new VoipEntityIds();retry.update(retryHass,()=>{});await retry._pending;
assert.equal(retry.error,'Temporary lookup failure');fail=false;
retry.update(retryHass,()=>{});await retry._pending;
assert.equal(retry.error,'');assert.equal(retry.devices[0].endpoint_id,'new');assert.equal(retries,2);
retry.refresh();await retry._pending;assert.equal(retries,3);

// Reconnect refresh follows the dashboard's real event handler.
connection.dispatchEvent(new Event('ready'));await settle();assert.equal(requests,5);

// A retained native device can resolve to another authorized account. The
// shared engine admits server facts; the view still filters its exact binding.
const readRequests = [];
let bindingCatalog = [{...old, endpoint_id: 'account-A', device_id: 'same-device'}];
const bindingConnection = new Connection(() => bindingCatalog);
bindingConnection.sendMessagePromise = async request => {
  if (request.type === 'voip_stack/renew_browser_terminal') {
    return {endpoint_ids: bindingCatalog.map(phone => phone.endpoint_id), renew_after: 60};
  }
  assert.equal(request.type, 'voip_stack/list_devices');
  return {devices: bindingCatalog};
};
let bindingHass = {...hass, entities: {}, connection: bindingConnection,
  callWS: request => {
    assert.equal(request.type, 'voip_stack/account_state');
    return new Promise((resolve, reject) => readRequests.push({request, resolve, reject}));
  },
};
const boundCard = new context.Card();
boundCard._render = () => {};
boundCard.setConfig({device_id: 'same-device'});
boundCard.hass = bindingHass;
await settle();
assert.equal(readRequests.length, 1);
const originalStream = streams.find(stream => stream.connection === bindingConnection &&
  stream.request.type === 'voip_stack/subscribe_account_state' &&
  stream.request.device_id === 'same-device');
assert.ok(originalStream);
const rebind = async identity => {
  bindingCatalog = [{...old, endpoint_id: identity, device_id: 'same-device'}];
  bindingHass = {...bindingHass, entities: {}};
  boundCard.hass = bindingHass;
  await settle();
  assert.equal(boundCard._owner().endpoint_id, identity);
};
await rebind('account-B');
assert.equal(readRequests.length, 2);
const obsolete = stateFor({endpoint_id: 'account-A', device_id: 'same-device'}, {
  state: 'ringing', call_id: 'obsolete-push', generation: 1, sequence: 1,
});
originalStream.callback(obsolete);
assert.equal(boundCard._ownerSnapshot, null, 'A previous account push cannot become B');
readRequests[0].resolve({...obsolete, call_id: 'obsolete-read'});
await settle();
assert.equal(boundCard._ownerSnapshot, null, 'A previous account query cannot become B');
readRequests[1].resolve(stateFor(bindingCatalog[0], {sequence: 5, revision: 5}));
await settle();
assert.equal(boundCard._ownerSnapshot.endpoint_id, 'account-B');

// Returning to A observes the same ordered account replica. Publish the exact
// newer A occurrence before completing an older A read; B's failure cannot
// alter the current A view, and A's older occurrence cannot replace its successor.
await rebind('account-A');
const firstReturn = readRequests.at(-1);
await rebind('account-B');
const obsoleteError = readRequests.at(-1);
await rebind('account-A');
const currentReturn = readRequests.at(-1);
const currentA = stateFor(bindingCatalog[0], {
  state: 'ringing', call_id: 'current-A', generation: 3, sequence: 8, revision: 8,
});
originalStream.callback(currentA);
assert.equal(boundCard._ownerSnapshot.call_id, 'current-A');
firstReturn.resolve({...obsolete, call_id: 'obsolete-return'});
obsoleteError.reject(new Error('Obsolete owner read failure'));
await settle();
assert.equal(boundCard._ownerSnapshot.call_id, 'current-A');
assert.equal(boundCard._error, '');
currentReturn.resolve(currentA);
await settle();
assert.equal(boundCard._ownerSnapshot.endpoint_id, 'account-A');
assert.equal(engine.accountStateFor({endpoint_id: 'account-A'}).call_id, 'current-A');
assert.equal(engine.active, false, 'Reading account state never acquires media');

card.isConnected = false;
card.disconnectedCallback();
boundCard.isConnected = false;
boundCard.disconnectedCallback();
bindingConnection.dispatchEvent(new Event('disconnected'));
connection.dispatchEvent(new Event('disconnected'));
await settle();
assert.equal(streams.filter(stream => stream.active).length, 0);
console.log(JSON.stringify({before,after_native_registry_update_and_reconfigure:refreshed,
  rename_and_device_identity:true,remove_selected:true,shared_request:true,
  late_registry_and_connection_responses:true,shared_disappearance_and_inflight_invalidation:true,
  failed_refresh_recovery:true,reconnect:true,same_device_owner_rebinding:true,
  shared_ordered_account_snapshot:true,no_media_acquisition:true}));
