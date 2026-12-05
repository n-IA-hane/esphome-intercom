"""Resolve popup preferences through the production browser module and HA identity."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
POPUP = ROOT / "custom_components/voip_stack/frontend/voip-stack-popup.js"
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "migrated", "corrected_control", "legacy_optin", "missing_server",
    "explicit_optout", "server_revoked", "deleted", "replaced_device",
    "read_only", "ambiguous_device", "permission_denied", "late_optout",
])
def test_popup_preserves_native_device_identity(scenario):
    # The complete production popup and all dependencies run unchanged. Only
    # browser host APIs and HA websocket I/O are controlled.
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const values = new Map();
const storage = {getItem:key=>values.get(key)||null,
  setItem:(key,value)=>values.set(key,String(value)),removeItem:key=>values.delete(key)};
globalThis.localStorage=storage;globalThis.sessionStorage=storage;
globalThis.CustomEvent=class extends Event {constructor(type,init){super(type);this.detail=init?.detail;}};
class Element extends EventTarget {
  constructor(){super();this.isConnected=true;this.style={};}
  attachShadow(){return this.shadowRoot=new Element();}
  append(){} setAttribute(){}
}
globalThis.HTMLElement=Element;
const elements=new Map();
globalThis.customElements={get:tag=>elements.get(tag),define:(tag,type)=>elements.set(tag,type),
  whenDefined:()=>new Promise(()=>{})};
globalThis.document=Object.assign(new EventTarget(),{createElement:()=>new Element()});
globalThis.window=Object.assign(new EventTarget(),{location:{protocol:'https:',host:'ha.example'},
  setTimeout,clearTimeout,setInterval,clearInterval});
Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});
const preference={device_id:'native-ha-device',endpoint_id:SCENARIO==='corrected_control'?'Desk':'browser:desk',
  enabled:true,binding_id:'browser-preserved-identity'};
const phone={device_id:preference.device_id,endpoint_id:'Desk',name:'Desk',
  kind:'sip_account',ha_client_supported:true,can_control:true};
const server={binding_id:preference.binding_id,endpoint_id:'Desk',enabled:true};
if(SCENARIO==='legacy_optin'){delete preference.enabled;delete preference.binding_id;}
if(SCENARIO==='explicit_optout')preference.enabled=false;
if(SCENARIO==='server_revoked')server.enabled=false;
let phones=[phone];
if(SCENARIO==='deleted')phones=[];
if(SCENARIO==='replaced_device')phone.device_id='different-native-device';
if(SCENARIO==='read_only')phone.can_control=false;
if(SCENARIO==='ambiguous_device')phones.push({...phone,endpoint_id:'Another account'});
storage.setItem('voip_stack_popup_phone',JSON.stringify(preference));
const requests=[],streams=[];
const connection=Object.assign(new EventTarget(),{
  subscribeMessage:async(callback,request)=>{const stream={request,active:true};streams.push(stream);
    return()=>{stream.active=false;};},
});
const hass={connection,user:{id:'ordinary-user'},states:{},callWS:async request=>{
  requests.push(request);
  if(request.type==='voip_stack/ha_popup_binding')return SCENARIO==='missing_server'||request.binding_id!==server.binding_id?null:{...server};
  if(request.type==='voip_stack/list_devices'){
    if(SCENARIO==='permission_denied')throw Error('unauthorized');
    if(SCENARIO==='late_optout')storage.setItem('voip_stack_popup_phone',JSON.stringify({...preference,enabled:false}));
    return {devices:phones};
  }
  if(request.type==='voip_stack/set_ha_popup_binding'){
    if(request.enabled&&request.endpoint_id!=='Desk')throw Error('unknown_endpoint');
    Object.assign(server,request);return {...server};
  }
  throw Error('Unexpected WS request '+request.type);
}};
await import(pathToFileURL(POPUP));
const popup=new (elements.get('voip-stack-popup'))();
popup.hass=hass;
await popup.resolveBinding();
await new Promise(resolve=>setImmediate(resolve));
const blocked=['explicit_optout','server_revoked','deleted','replaced_device',
  'read_only','ambiguous_device','permission_denied','late_optout'].includes(SCENARIO);
if(blocked){
  assert.ok(!popup._unsubscribe,'Disabled, removed or unauthorized accounts must not subscribe');
  assert.equal(streams.length,0);
  if(['explicit_optout','server_revoked','late_optout'].includes(SCENARIO))assert.equal(popup.binding.enabled,false);
  else assert.equal(popup.binding.endpoint_id,'browser:desk','Invalid identity must not rewrite the preference');
  assert.equal(requests.filter(r=>r.type==='voip_stack/set_ha_popup_binding'&&r.enabled).length,0);
  if(popup.binding.enabled)assert.equal(server.endpoint_id,'Desk',
    'Blocked restoration must not replace the canonical server binding');
}else{
assert.ok(popup._unsubscribe,'Migrated enabled preference must subscribe; error='+popup.error);
assert.equal(popup.binding.endpoint_id,'Desk');
assert.equal(popup.binding.device_id,preference.device_id);
if(preference.binding_id)assert.equal(popup.binding.binding_id,preference.binding_id);
else assert.match(popup.binding.binding_id,/^browser-/);
assert.equal(JSON.parse(storage.getItem('voip_stack_popup_phone')).endpoint_id,'Desk');
assert.equal(requests.filter(r=>r.type==='voip_stack/set_ha_popup_binding').length,
  ['missing_server','legacy_optin'].includes(SCENARIO)?1:0,
  'A migrated canonical server binding must not be overwritten');
assert.equal(streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_ha_softphone_state').length,1);
}
popup.release();
'''.replace("SCENARIO", json.dumps(scenario)).replace("POPUP", json.dumps(str(POPUP)))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("successor", ["generation", "dial", "terminal_successor"])
def test_popup_announces_each_accepted_occurrence_once(successor):
    """The popup follows accepted server occurrences, including reused Call IDs."""
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const turn = () => new Promise(resolve => setImmediate(resolve));
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key)};
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.CustomEvent = class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
class Element extends EventTarget {
  constructor() { super(); this.isConnected = true; this.style = {}; }
  attachShadow() { return this.shadowRoot = new Element(); }
  append() {}
  setAttribute() {}
}
globalThis.HTMLElement = Element;
const elements = new Map();
globalThis.customElements = {
  get: tag => elements.get(tag), define: (tag, value) => elements.set(tag, value),
  whenDefined: () => new Promise(() => {}),
};
globalThis.document = Object.assign(new EventTarget(), {
  createElement: () => new Element(), activeElement: null,
});
globalThis.window = Object.assign(new EventTarget(), {
  location: {protocol: 'https:', host: 'ha.test'},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
let captures = 0;
Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {
  mediaDevices: {
    addEventListener() {}, enumerateDevices: async () => [],
    getUserMedia: async () => { captures++; throw new Error('Viewing must not acquire media'); },
  },
}});
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
const binding = {device_id: 'desk-device', endpoint_id: 'Desk', enabled: true,
  binding_id: 'browser-desk-occurrence'};
const phone = {...binding, name: 'Desk', kind: 'sip_account', ha_client_supported: true,
  can_control: true};
localStorage.setItem('voip_stack_popup_phone', JSON.stringify(binding));
const streams = [], services = [], shown = [], closed = [];
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const stream = {callback, request, active: true};
    streams.push(stream);
    if (request.type === 'voip_stack/subscribe_browser_terminal') queueMicrotask(() => {
      if (stream.active) callback({endpoint_id: 'Desk', lease_seconds: 180, renew_after: 60});
    });
    return () => { stream.active = false; };
  }
  async sendMessagePromise(request) {
    assert.equal(request.type, 'voip_stack/renew_browser_terminal');
    return {endpoint_ids: ['Desk'], renew_after: 60};
  }
}
const connection = new Connection();
const hass = {connection, user: {id: 'ordinary-user'}, states: {},
  callWS: async request => {
    if (request.type === 'voip_stack/ha_popup_binding') return {...binding};
    if (request.type === 'voip_stack/list_devices') return {devices: [phone]};
    throw new Error('Unexpected request: ' + request.type);
  },
  callService: async (...args) => { services.push(args); },
};
await import(pathToFileURL(POPUP));
const engine = globalThis.__voipStackEngine;
const popup = new (elements.get('voip-stack-popup'))();
const root = new EventTarget();
popup._root = root;
root.addEventListener('show-dialog', event => {
  assert.equal(event.detail.dialogParams.presenter, popup);
  assert.equal(event.detail.dialogParams.callId, 'retained-public-id');
  shown.push({...popup.state});
});
popup.hass = hass;
await popup.resolveBinding();
await turn();
const account = streams.filter(stream => stream.active &&
  stream.request.type === 'voip_stack/subscribe_ha_softphone_state');
assert.equal(account.length, 1);
const emit = async state => {
  account[0].callback(state);
  await turn();
};
const initial = {endpoint_id: 'Desk', device_id: 'desk-device', call_id: 'retained-public-id',
  state: 'ringing', direction: 'incoming', generation: 5, dial_id: 17,
  sequence: 10, revision: 10, can_control: true, can_answer: true,
  can_attach_media: false, media_owner: 'other', enabled: true, available: true,
  auto_answer: false};
await emit(initial);
assert.equal(shown.length, 1);
assert.equal(engine.softphoneStateFor({endpoint_id: 'Desk'}).call_id, initial.call_id);
// This is the native HA dialog presentation boundary, not a local Call owner.
popup.dialog = {closeDialog: minimize => { closed.push(minimize); }};
await emit({...initial, sequence: 11, revision: 11});
assert.equal(shown.length, 1, 'A duplicate occurrence cannot repeatedly open the popup');
let next;
if (SUCCESSOR === 'terminal_successor') {
  await emit({...initial, state: 'idle', can_answer: false, terminal_reason: 'cancelled',
    sequence: 12, revision: 12});
  assert.deepEqual(closed, [false], 'The accepted terminal projection closes the current view');
  assert.equal(popup.minimized, false);
  next = {...initial, generation: 6, dial_id: 18, sequence: 13, revision: 13};
} else if (SUCCESSOR === 'generation') {
  next = {...initial, generation: 6, sequence: 12, revision: 12};
} else {
  next = {...initial, dial_id: 18, sequence: 12, revision: 12};
}
await emit(next);
assert.equal(shown.length, 2, 'A different accepted occurrence must open despite a reused Call-ID');
assert.equal(shown[1].generation, next.generation);
assert.equal(shown[1].dial_id, next.dial_id);
await emit({...next, sequence: 14, revision: 14});
await emit(initial);
await emit({...initial, state: 'idle', terminal_reason: 'cancelled'});
assert.equal(shown.length, 2, 'Duplicate or retired snapshots cannot announce another occurrence');
assert.equal(popup.state.generation, next.generation);
assert.equal(popup.state.dial_id, next.dial_id);
assert.equal(popup.state.state, 'ringing');
assert.equal(engine.softphoneStateFor({endpoint_id: 'Desk'}).generation, next.generation);
assert.equal(engine.softphoneStateFor({endpoint_id: 'Desk'}).dial_id, next.dial_id);
assert.equal(closed.length, SUCCESSOR === 'terminal_successor' ? 1 : 0,
  'A late terminal projection cannot close the successor view');
assert.equal(captures, 0);
assert.deepEqual(services, []);
assert.equal(engine.active, false);
assert.equal(engine.localMediaCallIdFor('Desk'), '');
popup.release();
connection.dispatchEvent(new Event('disconnected'));
await turn();
assert.equal(streams.filter(stream => stream.active).length, 0);
'''.replace("SUCCESSOR", json.dumps(successor)).replace("POPUP", json.dumps(str(POPUP)))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
