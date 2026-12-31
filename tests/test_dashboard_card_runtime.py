"""Operator dashboard projections, real DOM controls and responsive layout."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
MODEL = FRONTEND / "voip-stack-dashboard-model.js"
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_projection_accepts_restarted_snapshots_and_rejects_stale_deltas():
    script = f"""
import assert from 'node:assert/strict';
import {{dashboardCanCall,dashboardPickupCandidate,dashboardSections,phonePresentation,distinctCalls,dashboardColumnCount}} from {json.dumps(MODEL.as_uri())};
import {{monitorHost,settle}} from {json.dumps((ROOT / 'tests/frontend_monitor_host.mjs').as_uri())};
const host=await monitorHost();
let store=host.engine.phoneStateSnapshot();
const release=host.engine.subscribePhoneStates((_event,projection)=>{{store=projection;}});
const owner={{endpoint_id:'desk',device_id:'desk-device',name:'Desk',kind:'browser',state:'idle',availability:'available',calls:[]}};
const ringing={{endpoint_id:'kitchen',device_id:'kitchen-device',name:'Kitchen',state:'ringing',availability:'available',calls:[{{id:'ring',generation:3,state:'early',direction:'incoming',pickup_available:true,peer_name:'Door'}}]}};
host.emit({{kind:'delta',revision:1,phones:[owner]}});
assert.equal(store.ready,false);
await settle();
host.emit({{kind:'snapshot',revision:0,phones:[owner,ringing]}});
assert.equal(store.ready,true);
host.emit({{kind:'delta',revision:1,phones:[{{...owner,state:'in_call'}}],removed:['kitchen']}});
host.emit({{kind:'delta',revision:0,phones:[owner]}});
assert.equal(store.phones.get('desk').state,'in_call');
host.emit({{kind:'snapshot',revision:0,phones:[owner,ringing]}});
assert.equal(store.phones.get('desk').state,'in_call','A stale full projection cannot restart a live stream');
await host.reset();
host.emit({{kind:'snapshot',revision:0,phones:[owner,ringing]}});
assert.equal(store.phones.get('desk').state,'idle');
host.emit({{kind:'delta',revision:0,removed:['desk']}});
assert.equal(store.phones.has('desk'),true);
assert.equal(store,host.engine.phoneStateSnapshot());
assert.equal(store.phones.set,undefined);
assert.throws(()=>{{store.phones.get('desk').state='in_call';}},TypeError);
assert.equal(dashboardCanCall(owner,{{...ringing,state:'idle'}}),true);
assert.equal(dashboardCanCall({{...owner,state:'in_call'}},{{...ringing,state:'idle'}}),false);
assert.equal(dashboardCanCall(owner,ringing),false);
assert.equal(dashboardPickupCandidate(owner,ringing).id,'ring');
assert.equal(dashboardPickupCandidate({{...owner,state:'in_call'}},ringing),null);
assert.equal(dashboardPickupCandidate(owner,{{...ringing,calls:[...ringing.calls,{{...ringing.calls[0],id:'second'}}]}}),null);
assert.equal(distinctCalls({{calls:[...ringing.calls,{{...ringing.calls[0],leg_id:'other'}}]}}).length,1);
const sections=dashboardSections(store.phones,[{{id:'local',name:'Kitchen',metadata:{{endpoint_id:'kitchen'}}}},{{id:'desk-device',name:'Owner legacy'}},{{id:'owner-meta',name:'Owner',metadata:{{device_id:'desk-device'}}}},{{id:'owner-top',name:'Owner',endpoint_id:'desk'}},{{id:'support',name:'Support',number:'+12025550108'}}],'desk-device');
assert.equal(sections.owner.device_id,'desk-device');
assert.equal(sections.owner.owner,true);
assert.equal(sections.internals.some(x=>x.endpoint_id==='desk'),false);
assert.equal(store.phones.has('desk'),true);
assert.equal(sections.contacts.length,1);
assert.equal(sections.contacts[0].state,'unknown');
assert.equal(dashboardSections(new Map(),[{{id:'desk-device',name:'Owner'}}],'desk-device').contacts.length,0);
const swapped=dashboardSections(store.phones,[],'kitchen-device');
assert.equal(swapped.owner.endpoint_id,'kitchen');
assert.equal(swapped.internals.some(x=>x.endpoint_id==='desk'),true);
assert.equal(swapped.internals.some(x=>x.endpoint_id==='kitchen'),false);
const unconfigured=dashboardSections(new Map([['sip',{{endpoint_id:'sip',device_id:'',name:'SIP phone'}}]]),[],'');
assert.equal(unconfigured.owner,null);
assert.equal(unconfigured.internals.length,1);
assert.equal(phonePresentation({{state:'in_call',calls:[{{id:'one',held:true}},{{id:'two',state:'confirmed'}}]}}).attended,false);
assert.equal(phonePresentation({{state:'idle',availability:'offline'}}).visual,'offline');
for (const phase of ['calling','connecting','remote_ringing','ringing']) {{
  const phone={{state:phase,calls:[{{id:'outbound',state:'early',direction:'outgoing'}}]}};
  assert.equal(phonePresentation(phone,{{contactTile:true}}).visual,'calling');
}}
assert.equal(phonePresentation({{state:'calling'}}).visual,'busy');
assert.equal(phonePresentation(ringing,{{contactTile:true}}).visual,'ringing');
assert.equal(phonePresentation({{state:'in_call'}},{{contactTile:true}}).visual,'busy');
assert.deepEqual([300,400,800,1200,1600].map(dashboardColumnCount),[1,2,3,4,5]);
await host.reset({{reject:true}});
assert.equal(store.ready,false);
assert.equal(store.error,'Phone monitor unavailable');
await host.reset();
assert.equal(store.phones.size,0);
release();host.close();
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_recovers_when_ha_restarts_before_the_event_subscription():
    script = r"""
import assert from "node:assert/strict";
import {monitorHost, settle} from "./tests/frontend_monitor_host.mjs";
const host = await monitorHost();
const {engine, connection, streams} = host;
const live = type => streams.filter(row => row.active && row.request.type === "voip_stack/subscribe_" + type);
const original = connection.subscribeMessage.bind(connection);
const timers = new Set();
globalThis.setTimeout = callback => { timers.add(callback); return callback; };
globalThis.clearTimeout = callback => timers.delete(callback);
const retry = async () => {
  assert.equal(timers.size, 1, "The bus and dashboard share one retry");
  const [callback] = timers;
  timers.delete(callback);
  callback();
  await settle();
};
const retired = live("phone_states")[0];
host.emit({kind:"snapshot", revision:8, phones:[{endpoint_id:"old"}]});
connection.dispatchEvent(new Event("disconnected"));
let loading = true, attempts = 0;
connection.subscribeMessage = async (callback, request) => {
  if (request.type === "voip_stack/subscribe_phone_states") attempts++;
  if (loading) throw {code:"unknown_command", message:"Unknown command."};
  return original(callback, request);
};
connection.dispatchEvent(new Event("ready"));
await settle();
assert.equal(engine.phoneStateSnapshot().ready, false);
assert.equal(engine.phoneStateSnapshot().phones.size, 0);
await retry();
assert.equal(attempts, 2);
// The integration fires runtime_ready while no call event listener exists.
loading = false;
assert.equal(live("call_events").length, 0);
await retry();
assert.equal(live("call_events").length, 1);
assert.equal(live("phone_states").length, 1);
assert.equal(engine.phoneStateSnapshot().ready, false, "Wait for the new snapshot");
host.emit({kind:"snapshot", revision:1, phones:[{endpoint_id:"desk"}]});
retired.callback({kind:"snapshot", revision:9, phones:[{endpoint_id:"stale"}]});
const store = engine.phoneStateSnapshot();
assert.equal(store.ready, true);
assert.equal(store.error, "");
assert.deepEqual([...store.phones.keys()], ["desk"]);
host.emit({kind:"closed", reason:"permissions_revoked"});
engine.configure({connection});
assert.equal(live("phone_states").length, 0);
assert.equal(timers.size, 0);
host.close();
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_uses_the_selected_account_device_for_a_managed_phone():
    script = f"""
import assert from 'node:assert/strict';
import {{ownerDeviceInfo, dashboardSections, phonePresentation}} from {json.dumps(MODEL.as_uri())};
const call = {{id: 'mailbox-call', state: 'confirmed', peer_name: 'Voicemail'}};
const p4 = {{endpoint_id: 'P4', device_id: 'hardware-p4', account_device_id: 'account-p4',
  hardware_device_id: 'hardware-p4', kind: 'sip_account', state: 'in_call', availability: 'available', calls: [call]}};
const test = {{endpoint_id: 'Test', device_id: 'account-test', kind: 'sip_account', state: 'idle', calls: []}};
const phones = new Map([[p4.endpoint_id, p4], [test.endpoint_id, test]]);
const devices = [{{endpoint_id: 'P4', device_id: 'account-p4', endpoint_type: 'sip_account'}}, test];
const owner = ownerDeviceInfo(devices, phones, 'account-p4');
assert.equal(owner.state, 'in_call');
assert.equal(owner.device_id, 'account-p4');
assert.equal(owner.hardware_device_id, 'hardware-p4');
assert.deepEqual(phonePresentation(owner).primary, call);
const first = dashboardSections(phones, [], 'account-p4');
assert.equal(first.owner.endpoint_id, 'P4');
assert.deepEqual(first.internals.map(row => row.endpoint_id), ['Test']);
const swapped = dashboardSections(phones, [], 'account-test');
assert.equal(swapped.owner.endpoint_id, 'Test');
assert.deepEqual(swapped.internals.map(row => row.endpoint_id), ['P4']);
const physical = {{endpoint_id: 'P4', device_id: 'hardware-p4', endpoint_type: 'esphome'}};
assert.equal(ownerDeviceInfo([physical], phones, physical.device_id).device_id, physical.device_id);
const secondLine = {{...p4, endpoint_id: 'Second line', account_device_id: 'account-line-two', calls: []}};
const shared = new Map([[secondLine.endpoint_id, secondLine], ...phones]);
assert.equal(dashboardSections(shared, [], 'account-p4').owner.endpoint_id, 'P4');
assert.equal(dashboardSections(shared, [], 'hardware-p4').owner, null);
assert.equal(p4.device_id, 'hardware-p4');
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_semantic_icons_follow_actual_metadata_and_keep_availability_authoritative():
    script = f"""
import assert from 'node:assert/strict';
import {{dashboardIconFor,dashboardTypeFor,dashboardSections,dashboardCanCall}} from {json.dumps(MODEL.as_uri())};
for(const [kind,icon] of [['browser','mdi:home-assistant'],['sip_account','mdi:phone-classic'],['esphome','mdi:deskphone'],['sip_account','mdi:phone-classic'],['contact','mdi:contacts']]){{
  for(const state of ['idle','ringing','in_call','unavailable']) assert.equal(dashboardIconFor({{kind,state}}),icon);
}}
assert.equal(dashboardIconFor({{metadata:{{virtual_endpoint:'automation'}}}}),'mdi:robot');
assert.equal(dashboardIconFor({{metadata:{{virtual_endpoint:'assist_pipeline'}}}}),'mdi:account-voice');
assert.equal(dashboardIconFor({{metadata:{{group_type:'ring'}}}}),'mdi:phone-ring');
assert.equal(dashboardIconFor({{metadata:{{group_type:'conference'}}}}),'mdi:account-group');
assert.equal(dashboardIconFor({{kind:'esphome',icon:'mdi:doorbell-video',metadata:{{icon:'mdi:robot'}}}}),'mdi:doorbell-video');
assert.equal(dashboardIconFor({{kind:'esphome',icon:'javascript:bad',metadata:{{icon:'mdi:doorbell'}}}}),'mdi:doorbell');
for(const icon of ['mdi:','mdi:bad icon','mdi:foo<script>','<svg>','https://icons.invalid/icon.svg'])
  assert.equal(dashboardIconFor({{kind:'esphome',icon}}),'mdi:deskphone');
assert.equal(dashboardTypeFor({{kind:'contact',metadata:{{virtual_endpoint:'automation'}}}}),'Automation');
const owner={{endpoint_id:'owner',device_id:'owner-device',kind:'browser',state:'idle',availability:'available'}};
const phones=new Map([['owner',owner],['esp',{{endpoint_id:'esp',device_id:'esp-device',kind:'esphome',state:'idle',availability:'offline'}}]]);
const roster=[{{id:'esp-device',metadata:{{device_id:'esp-device',icon:'mdi:doorbell'}}}},
  {{id:'gate',name:'Open gate',extension:'301',metadata:{{virtual_endpoint:'automation'}}}},
  {{id:'assist',name:'Assistant',extension:'302',metadata:{{virtual_endpoint:'assist_pipeline'}}}},
  {{id:'group',name:'House',metadata:{{group_type:'ring'}}}}];
const sections=dashboardSections(phones,roster,'owner-device');
assert.equal(sections.contacts.length,3);
assert.equal(dashboardIconFor(sections.internals[0]),'mdi:doorbell');
assert.equal(sections.internals[0].availability,'offline');
assert.equal(phones.get('esp').metadata,undefined);
for(const contact of sections.contacts){{
  assert.equal(contact.kind,'contact');assert.equal(contact.state,'unknown');
  assert.equal(contact.availability,'unknown');assert.equal(dashboardCanCall(owner,contact),true);
}}
const gate=sections.contacts.find(phone=>phone.id==='gate');
assert.equal(gate.extension,'301');assert.equal(gate.metadata.virtual_endpoint,'automation');
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_first_pickup_uses_selected_idle_client_without_hiding_account_calls():
    script = f"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import * as model from {json.dumps(MODEL.as_uri())};
import * as cardModel from {json.dumps((FRONTEND / 'voip-stack-card-model.js').as_uri())};
import {{VoipEntityIds}} from {json.dumps((FRONTEND / 'voip-stack-entity-ids.js').as_uri())};
const source=fs.readFileSync({json.dumps(str(FRONTEND / 'voip-stack-dashboard-card.js'))},'utf8');
const klass=source.slice(source.indexOf('class VoipStackDashboardCard'),source.indexOf('\\nif (!customElements.get('));
class Element {{constructor(){{this.isConnected=true}}attachShadow(){{return this.shadowRoot={{addEventListener(){{}}}}}}}}
class Observer {{observe(){{}}disconnect(){{}}}}
const {{monitorHost}} = await import({json.dumps((ROOT / 'tests/frontend_monitor_host.mjs').as_uri())});
const host=await monitorHost();
const engine=host.engine,actions=[];
engine.dashboardPickup=async(owner,target,call)=>actions.push([owner.endpoint_id,target.endpoint_id,call.id]);
const context=vm.createContext({{HTMLElement:Element,ResizeObserver:Observer,VoipEntityIds,
 voipStackEngine:engine,...model,...cardModel,voipStackTranslate:(_hass,text)=>text}});
vm.runInContext(klass+'\\nthis.Card=VoipStackDashboardCard;',context);
const card=new context.Card();card._render=()=>{{}};card._syncOwner=()=>{{}};
card._phoneView={{focusPhoneView(){{}}}};card._config={{device_id:'selected-device'}};
const account={{endpoint_id:'selected',device_id:'selected-device',kind:'sip_account',state:'idle',availability:'available',calls:[],dnd:false}};
const snapshot={{endpoint_id:'selected',device_id:'selected-device',state:'idle',enabled:true,ha_client_supported:true,can_control:true,dnd:false}};
const ringing={{endpoint_id:'ringing',device_id:'ringing-device',state:'ringing',calls:[{{id:'original',generation:7,pickup_available:true}}]}};
card._devices=[account];
let revision=0;
host.emit({{kind:'snapshot',revision,phones:[account,ringing]}});
card._ownerSnapshot=snapshot;
assert.equal(card._owner().state,'idle');
assert.equal(card._owner().availability,'available');
assert.equal(model.dashboardPickupCandidate(card._owner(),ringing).id,'original');
await card._runAction('pickup',ringing,ringing.calls[0]);
assert.deepEqual(actions,[['selected','ringing','original']]);
assert.equal(account.state,'idle');assert.equal(model.phonePresentation(account).visual,'idle');
const offline={{...account,state:'unavailable',availability:'offline'}};
for(const [phone,client] of [
 [offline,{{...snapshot,can_control:false}}],[offline,{{...snapshot,enabled:false}}],
 [offline,{{...snapshot,ha_client_supported:false}}],[offline,{{...snapshot,endpoint_id:'other'}}],
 [offline,{{...snapshot,device_id:'other-device'}}],[offline,{{...snapshot,dnd:true}}],
 [{{...offline,dnd:true}},snapshot],[{{...offline,availability:'unavailable'}},snapshot],
 [{{...offline,calls:[{{id:'remote-native-call',state:'confirmed'}}]}},snapshot],
 [{{...offline,state:'in_call',calls:[{{id:'remote-native-call',state:'confirmed'}}]}},snapshot],
]){{
 host.emit({{kind:'delta',revision:++revision,phones:[phone]}});card._ownerSnapshot=client;
 assert.equal(card._owner().state,phone.state);
 const before=actions.length;await card._runAction('pickup',ringing,ringing.calls[0]);assert.equal(actions.length,before);
}}
for(const phone of [
 {{...account,state:'unavailable',availability:'offline'}},
 {{...account,state:'unavailable',availability:'unavailable'}},
 {{...account,state:'ringing',calls:[{{id:'remote-native-call',state:'early'}}]}},
 {{...account,state:'in_call',calls:[{{id:'remote-native-call',state:'confirmed'}}]}},
]){{
 host.emit({{kind:'delta',revision:++revision,phones:[phone]}});
 // The document's idle projection cannot override monitor availability or hide another Call.
 card._ownerSnapshot=snapshot;
 assert.equal(card._owner().state,phone.state);
 assert.deepEqual(card._owner().calls,phone.calls);
 const before=actions.length;await card._runAction('pickup',ringing,ringing.calls[0]);assert.equal(actions.length,before);
}}
host.emit({{kind:'delta',revision:++revision,removed:['selected']}});
assert.equal(card._owner().state,'unavailable','The configuration catalog cannot invent a missing phone projection');
host.close();
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


HA_HOST = r"""
// The host supplies HA transport messages. Production engine/reducers own every replica.
window.host = {
  streams: [], views: {phone: new Set(), owner: new Set()}, ownerSelectors: [],
  actions: [], closes: 0, serviceCalls: [], mediaAcquisitions: 0,
  nextPhoneError: null,
  phoneFor(selector) {
    return window.fixture.phones.find(phone => selector.endpoint_id
      ? phone.endpoint_id === selector.endpoint_id : phone.device_id === selector.device_id);
  },
  stateFor(selector) {
    const phone = this.phoneFor(selector);
    if (window.ownerState && (selector.endpoint_id
      ? ownerState.endpoint_id === selector.endpoint_id : ownerState.device_id === selector.device_id)) {
      return structuredClone(ownerState);
    }
    return {endpoint_id: phone?.endpoint_id || '', device_id: phone?.device_id || '',
      state: 'idle', call_id: '', generation: 1, sequence: 1, revision: 1,
      can_control: false, can_attach_media: false, media_owner: 'other', auto_answer: false};
  },
  emit(type, payload) {
    for (const stream of [...this.streams]) {
      if (stream.active && stream.request.type === type) stream.callback(structuredClone(payload));
    }
  },
  push(event) { this.emit('voip_stack/subscribe_phone_states', event); },
  pushOwner(event) {
    window.ownerState = structuredClone(event);
    for (const stream of [...this.streams]) {
      if (stream.active && stream.request.type === 'voip_stack/subscribe_account_state' &&
          (stream.request.endpoint_id ? stream.request.endpoint_id === event.endpoint_id
            : stream.request.device_id === event.device_id)) stream.callback(structuredClone(event));
    }
  },
  runtimeReady() { this.emit('voip_stack/subscribe_call_events', {event_type: 'voip_stack.runtime_ready'}); },
  failPhones(message) {
    this.nextPhoneError = new Error(message);
    this.runtimeReady();
  },
};
window.HostConnection = class extends EventTarget {
  async subscribeMessage(callback, request) {
    if (request.type === 'voip_stack/subscribe_phone_states' && host.nextPhoneError) {
      const error = host.nextPhoneError;
      host.nextPhoneError = null;
      throw error;
    }
    const stream = {connection: this, callback, request, active: true};
    host.streams.push(stream);
    queueMicrotask(() => {
      if (!stream.active) return;
      if (request.type === 'voip_stack/subscribe_phone_states') callback(structuredClone(window.fixture));
      else if (request.type === 'voip_stack/subscribe_account_state') callback(host.stateFor(request));
      else if (request.type === 'voip_stack/subscribe_browser_terminal') {
        const phone = host.phoneFor(request);
        if (phone) callback({endpoint_id: phone.endpoint_id, document_id: request.document_id,
          lease_seconds: 180, renew_after: 60});
      }
    });
    return () => {stream.active = false;};
  }
  async sendMessagePromise(request) {
    if (request.type === 'voip_stack/list_devices') {
      return {devices: window.fixtureDevices, entity_ids: {phonebook: 'sensor.renamed_phonebook'}};
    }
    if (request.type === 'voip_stack/renew_browser_terminal') {
      return {endpoint_ids: window.fixtureDevices.filter(phone => phone.browser_client)
        .map(phone => phone.endpoint_id), renew_after: 60};
    }
    throw new Error('Unexpected HA host request: ' + request.type);
  }
};
window.observeEngine = engine => {
  window.engine = engine;
  engine.actions = host.actions;
  // Observe view lifetime while preserving the original subscriptions and reducer.
  for (const [method, kind] of [['subscribePhoneStates', 'phone'], ['subscribeAccountState', 'owner']]) {
    const subscribe = engine[method].bind(engine);
    engine[method] = (callback, selector) => {
      host.views[kind].add(callback);
      if (kind === 'owner') host.ownerSelectors.push(structuredClone(selector));
      const unsubscribe = subscribe(callback, selector);
      return () => {host.views[kind].delete(callback); unsubscribe();};
    };
  }
  const close = engine.close.bind(engine);
  engine.close = (...args) => {host.closes++; return close(...args);};
  // These component tests observe command routing. Command admission/media have their own tests.
  engine.dashboardStartCall = async (owner, target) => host.actions.push(['call', owner.device_id, target.name]);
  engine.dashboardAnswer = async (owner, snapshot) => host.actions.push(['answer', owner.device_id, snapshot.call_id]);
  engine.dashboardTerminate = async (action, owner, snapshot) => host.actions.push([action, owner.device_id, snapshot.call_id]);
  engine.dashboardPickup = async (owner, target, candidate) => host.actions.push(['pickup', owner.device_id,
    target.device_id, candidate.id, candidate.generation]);
};
"""

FIXTURE = {
    "kind": "snapshot", "revision": 0, "phones": [
        {"endpoint_id": "reception", "device_id": "reception-device", "name": "Reception", "extension": "100", "kind": "esphome", "state": "idle", "availability": "available", "calls": [], "mailbox": {"waiting": True, "new": 2}},
        {"endpoint_id": "office", "device_id": "office-device", "name": "Office", "extension": "101", "kind": "sip_account", "state": "in_call", "availability": "available", "calls": [{"id": "support-call", "state": "confirmed", "direction": "outgoing", "peer_name": "Support"}, {"id": "held-call", "state": "confirmed", "held": True, "peer_name": "Customer"}]},
        {"endpoint_id": "kitchen", "device_id": "kitchen-device", "name": "Kitchen", "extension": "102", "kind": "esphome", "state": "ringing", "availability": "available", "calls": [{"id": "door-call", "generation": 7, "state": "early", "direction": "incoming", "peer_name": "Front Door", "pickup_available": True}]},
        {"endpoint_id": "living", "device_id": "living-device", "name": "Living Room", "extension": "103", "kind": "esphome", "state": "in_call", "availability": "available", "calls": [{"id": "living-workshop", "state": "confirmed", "peer_name": "Workshop", "peer_endpoint_id": "workshop"}]},
        {"endpoint_id": "workshop", "device_id": "workshop-device", "name": "Workshop", "extension": "104", "kind": "esphome", "state": "in_call", "availability": "available", "calls": [{"id": "living-workshop", "state": "confirmed", "peer_name": "Living Room", "peer_endpoint_id": "living"}]},
        {"endpoint_id": "bedroom", "device_id": "bedroom-device", "name": "Bedroom", "extension": "105", "kind": "browser", "state": "idle", "availability": "available", "dnd": True, "calls": []},
        {"endpoint_id": "garage", "device_id": "garage-device", "name": "Garage", "extension": "106", "kind": "esphome", "state": "unavailable", "availability": "offline", "calls": []},
        {"endpoint_id": "studio", "device_id": "studio-device", "name": "Studio", "extension": "107", "kind": "browser", "state": "ringing", "availability": "available", "calls": [{"id": "mario-call", "generation": 2, "state": "early", "direction": "incoming", "peer_name": "Mario Rossi", "pickup_available": True}]},
    ],
}


@pytest.fixture
def dashboard_page(request):
    if shutil.which("chromium") is None:
        pytest.skip("Chromium is unavailable")
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        portrait = getattr(request, "param", None)
        page = browser.new_page(viewport=portrait or {"width": 1480, "height": 1100},
                                device_scale_factor=3 if portrait else 1,
                                is_mobile=bool(portrait), has_touch=True)
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        def serve(route):
            name = route.request.url.split("/")[-1].split("?")[0]
            path = FRONTEND / name
            if name.endswith(".js") and path.is_file():
                route.fulfill(content_type="text/javascript", body=path.read_text())
            else:
                route.fulfill(content_type="text/html", body='<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body></body></html>')

        page.route("http://dashboard.test/**", serve)
        page.goto("http://dashboard.test/")
        page.evaluate("(() => {\n" + HA_HOST + "\n})()")
        page.evaluate("""async fixture=>{
          window.fixture=fixture;
          document.body.style.cssText='margin:20px;background:linear-gradient(120deg,#0a1b2e,#263b51);font-family:Arial';
          document.documentElement.style.cssText='--primary-text-color:#eef3fa;--secondary-text-color:#acb8ca;--ha-card-background:rgba(20,31,44,.6);--divider-color:rgba(190,210,230,.22)';
          const {voipStackEngine}=await import('/voip-stack-engine.js?v=dev');
          observeEngine(voipStackEngine);
          await import('/voip-stack-dashboard-card.js');
          window.ownerState={endpoint_id:'studio',device_id:'studio-device',state:'ringing',
            call_id:'mario-call',generation:2,dial_id:17,sequence:1,revision:1,caller:'+1 202-555-0184',
            can_control:true,can_attach_media:false,media_owner:'other',auto_answer:false};
          window.fixtureDevices=fixture.phones.filter(p=>['browser','esphome'].includes(p.kind))
            .map(p=>({...p,browser_client:p.kind==='browser'}));
          const roster=[{id:'support',name:'Support desk',number:'+1 202-555-0108'},{id:'mobile',name:'Mobile contact',number:'+1 202-555-0142'},
            {id:'gate',name:'Open gate',extension:'301',metadata:{virtual_endpoint:'automation'}}];
          window.hass={language:'en',states:{'sensor.renamed_phonebook':{attributes:{roster_json:JSON.stringify({contacts:roster})}}},entities:{},
            connection:new HostConnection(),callWS:async request=>host.stateFor(request),
            callService:async(...args)=>{host.serviceCalls.push(args);throw new Error('Unexpected service outside command routing spy')}};
          const card=document.createElement('voip-stack-dashboard-card');window.card=card;
          card.setConfig({type:'custom:voip-stack-dashboard-card',device_id:'studio-device'});
          card.style.cssText='display:block;width:1370px;height:920px';document.body.append(card);card.hass=hass;
        }""", FIXTURE)
        page.wait_for_function("card.shadowRoot.querySelectorAll('.tile').length===10")
        assert page.evaluate("""()=>{
          const projection=engine.phoneStateSnapshot();
          return card._store===projection && Object.isFrozen(projection) &&
            Object.isFrozen(projection.phones) && typeof projection.phones.set==='undefined' &&
            Object.isFrozen(projection.phones.get('studio'));
        }""")
        yield page
        browser.close()
        assert not page_errors, page_errors


@pytest.mark.browser_real
def test_dashboard_real_dom_header_details_and_shared_command_routing(dashboard_page):
    page = dashboard_page
    assert page.locator(".tile").count() == 10
    assert page.get_by_text("In call with Support", exact=True).is_visible()
    assert page.get_by_text("Customer on hold", exact=True).is_visible()
    assert page.locator(".transfer-line:visible").count() == 0
    assert page.locator(".owner-badge:visible").count() == 0
    assert page.locator("h2").inner_text() == "Studio"
    assert page.locator(".owner-name").inner_text() == "107"
    assert page.locator(".tile[data-key='endpoint:studio']").count() == 0
    assert page.get_by_role("button", name="Pick up: Kitchen", exact=True).is_disabled()
    page.get_by_role("button", name="Answer", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["answer", "studio-device", "mario-call"]
    page.get_by_role("button", name="Decline", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["decline", "studio-device", "mario-call"]
    page.get_by_role("button", name="Office, 101. SIP account. In call with Support. Call details", exact=True).click()
    assert page.get_by_role("dialog").is_visible()
    assert page.locator(".details-row").count() == 2
    page.get_by_role("button", name="Close", exact=True).click()
    assert page.evaluate("host.ownerSelectors") == [{"endpoint_id": "studio", "device_id": "studio-device"}]
    page.evaluate("card.remove()")
    assert page.evaluate("host.closes") == 0
    assert page.evaluate("host.views.phone.size") == 0
    assert page.evaluate("host.views.owner.size") == 0


@pytest.mark.browser_real
@pytest.mark.parametrize("replacement", ["terminal", "incoming"])
def test_dashboard_reconnect_renders_replaced_snapshot_with_same_revision(dashboard_page, tmp_path, replacement):
    page = dashboard_page
    page.evaluate("""replacement=>{
      // The shared engine replays both subscriptions synchronously in production.
      window.ownerState={...ownerState,endpoint_id:'studio',device_id:'studio-device',state:'idle',
        call_id:'mario-call',sequence:20,revision:20};
      host.pushOwner(ownerState);
      window.sameConnection=hass.connection;
      window.sameCard=card;
      card.remove();
      window.fixture={...fixture,phones:fixture.phones.map(phone=>({...phone,state:'idle',calls:[]}))};
      if(replacement==='incoming'){
        const caller=fixture.phones.find(phone=>phone.endpoint_id==='reception');
        Object.assign(caller,{state:'in_call',calls:[{id:'replacement-call',generation:8,
          state:'confirmed',direction:'outgoing',peer_name:'Studio',peer_endpoint_id:'studio'}]});
        const owner=fixture.phones.find(phone=>phone.endpoint_id==='studio');
        Object.assign(owner,{state:'ringing',calls:[{id:'replacement-call',generation:8,
          state:'early',direction:'incoming',peer_name:'Reception',peer_endpoint_id:'reception'}]});
        window.ownerState={...ownerState,state:'ringing',call_id:'replacement-call',
          generation:8,dial_id:18,caller:'Reception'};
      }
      // Revision zero belongs to a fresh server epoch. Keep the actual reducer.
      host.runtimeReady();
      document.body.append(card);
    }""", replacement)
    page.wait_for_function("card._ownerSnapshot?.sequence===20")
    evidence = page.evaluate("""()=>({
      sameCard:card===sameCard,sameConnection:hass.connection===sameConnection,
      revision:card._store.revision,ready:card._store.ready,
      ownerSnapshot:card._ownerSnapshot,
      phones:[...card._store.phones.values()].map(({endpoint_id,state,calls})=>({endpoint_id,state,calls})),
      ownerCallVisible:!card.shadowRoot.querySelector('.owner-call').hidden,
      header:card.shadowRoot.querySelector('.owner-call').innerText,
      tiles:[...card.shadowRoot.querySelectorAll('.tile')].map(tile=>({key:tile.dataset.key,text:tile.innerText})),
    })""")
    (tmp_path / f"same-revision-{replacement}.json").write_text(json.dumps(evidence, indent=2))
    page.screenshot(path=str(tmp_path / f"same-revision-{replacement}.png"))
    assert evidence["sameCard"] and evidence["sameConnection"]
    assert evidence["revision"] == FIXTURE["revision"]
    assert evidence["ready"]
    if replacement == "terminal":
        assert all(not phone["calls"] and phone["state"] == "idle" for phone in evidence["phones"])
        assert page.locator(".owner-call").is_hidden()
        assert page.locator(".tile.busy, .tile.ringing, .tile.calling").count() == 0
        assert page.locator(".tile[data-key='endpoint:office'] .tile-status-copy").inner_text() == "Available"
    else:
        assert page.evaluate("card._store.phones.get('studio').calls[0].id") == "replacement-call"
        assert page.locator(".owner-call").is_visible()
        assert page.locator(".call-peer").inner_text() == "Reception"
        assert page.locator(".call-number").inner_text() == "100"
        assert page.locator(".tile[data-key='endpoint:reception']").get_by_text("In call with Studio", exact=True).is_visible()
        page.get_by_role("button", name="Answer", exact=True).click()
        assert page.evaluate("engine.actions.at(-1)") == ["answer", "studio-device", "replacement-call"]
    assert page.evaluate("[host.views.phone.size,host.views.owner.size,host.closes]") == [1, 1, 0]
    # Repeated HA assignments and duplicate deltas must retain the existing DOM.
    page.evaluate("""()=>{
      window.headerRenders=0;
      const renderHeader=card._renderHeader.bind(card);
      card._renderHeader=(...args)=>{headerRenders++;return renderHeader(...args)};
      host.push({kind:'delta',revision:fixture.revision,phones:[]});
      card.hass=hass;card._render();
    }""")
    assert page.evaluate("headerRenders") == 0


@pytest.mark.browser_real
def test_dashboard_optional_title_uses_owner_and_omits_missing_extension(dashboard_page):
    page = dashboard_page
    for title in (None, "", "   "):
        page.evaluate("title=>card.setConfig({device_id:'studio-device',title})", title)
        assert page.locator("h2").inner_text() == "Studio"
        assert page.locator(".owner-name").inner_text() == "107"
    page.evaluate("()=>card.setConfig({device_id:'studio-device',title:'  Reception desk  '})")
    assert page.locator("h2").inner_text() == "Reception desk"
    assert page.locator(".owner-name").inner_text() == "Studio · 107"
    page.evaluate("""()=>{
      const owner={...fixture.phones.find(x=>x.endpoint_id==='studio'),extension:''};
      card._devices=card._devices.map(x=>({...x,extension:''}));
      host.push({kind:'delta',revision:1,phones:[owner]});
      card.setConfig({device_id:'studio-device'});
    }""")
    assert page.locator("h2").inner_text() == "Studio"
    assert page.locator(".owner-name").is_hidden()


@pytest.mark.browser_real
def test_dashboard_tile_keeps_saved_voicemail_without_a_zero_count(dashboard_page):
    page = dashboard_page
    tile = page.locator('.tile[data-key="endpoint:reception"]')
    indicator = tile.locator(".mail-badge")
    assert indicator.is_visible() and indicator.inner_text() == "2"
    for revision, (new, old) in enumerate(((1, 2), (0, 3), (0, 0)), 1):
        page.evaluate("""([revision, unread, old]) => {
          const phone = fixture.phones.find(item => item.endpoint_id === 'reception');
          const mailbox = {enabled: true, waiting: unread > 0, new: unread, old};
          host.push({kind:'delta', revision, phones:[{...phone, mailbox}], removed:[]});
        }""", [revision, new, old])
        assert indicator.is_visible() == bool(new + old)
        assert indicator.text_content() == (str(new) if new else "")
        label = tile.locator(".tile-main").get_attribute("aria-label")
        assert ("Voicemail" in label) == bool(new + old)
        assert "Voicemail: 0" not in label


@pytest.mark.browser_real
def test_dashboard_delta_preserves_untouched_tile_dom(dashboard_page):
    page = dashboard_page
    page.evaluate("""() => {
      const tile = card.shadowRoot.querySelector('.tile[data-key="endpoint:reception"] .tile-name');
      window.untouchedLabel = tile.firstChild;
      const kitchen = fixture.phones.find(phone => phone.endpoint_id === 'kitchen');
      host.push({kind:'delta',revision:1,phones:[{...kitchen,name:'Kitchen updated'}],removed:[]});
    }""")
    assert page.get_by_text("Kitchen updated", exact=True).is_visible()
    assert page.evaluate("""() => card.shadowRoot.querySelector(
      '.tile[data-key="endpoint:reception"] .tile-name').firstChild === window.untouchedLabel""")


@pytest.mark.browser_real
def test_dashboard_endpoint_icons_availability_and_automation_routing(dashboard_page):
    page = dashboard_page
    expected = {"reception": "mdi:deskphone", "office": "mdi:phone-classic", "bedroom": "mdi:home-assistant", "kitchen": "mdi:deskphone", "garage": "mdi:deskphone"}
    for endpoint, icon in expected.items():
        assert page.locator(f".tile[data-key='endpoint:{endpoint}'] .tile-icon > ha-icon").first.get_attribute("icon") == icon
    assert page.locator(".identity-icon ha-icon").get_attribute("icon") == "mdi:phone"
    # HA renders the icon in live qualification; this fixture has no ha-icon definition.
    assert page.locator(".tile[data-key='endpoint:kitchen'] .ringing-bell").evaluate("node=>!node.hidden")
    assert page.locator(".tile[data-key='endpoint:reception'] .availability-icon").get_attribute("icon") == "mdi:check-circle"
    assert page.locator(".tile[data-key='endpoint:garage'] .availability-icon").get_attribute("icon") == "mdi:close-circle-outline"
    assert page.locator(".tile[data-key='endpoint:garage'] .tile-main").get_attribute("aria-label") == "Garage, 106. ESPHome phone. Offline. Call details"
    gate = page.locator(".tile[data-key='contact:gate']")
    assert gate.locator(".tile-icon > ha-icon").first.get_attribute("icon") == "mdi:robot"
    assert gate.locator(".availability-icon").is_hidden()
    assert gate.locator(".tile-main").get_attribute("aria-label") == "Open gate, 301. Automation. Call details"
    assert page.locator(".tile[data-key='contact:mobile'] .availability-icon").is_hidden()
    page.evaluate("""()=>{const owner={...fixture.phones.find(x=>x.endpoint_id==='studio'),state:'idle',calls:[]};host.push({kind:'delta',revision:1,phones:[owner],removed:[]})}""")
    gate.locator(".tile-main").click()
    assert page.evaluate("engine.actions.at(-1)") == ["call", "studio-device", "Open gate"]
    assert page.evaluate("card._tileData.get('contact:gate').metadata.virtual_endpoint") == "automation"


@pytest.mark.browser_real
def test_dashboard_call_pickup_and_revision_changes_keep_identity(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{const owner={...fixture.phones.find(x=>x.endpoint_id==='studio'),state:'idle',calls:[]};host.push({kind:'delta',revision:1,phones:[owner],removed:[]})}""")
    page.get_by_role("button", name="Reception, 100. ESPHome phone. Available. Voicemail: 2. Call", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["call", "studio-device", "Reception"]
    page.get_by_role("button", name="Pick up: Kitchen", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["pickup", "studio-device", "kitchen-device", "door-call", 7]
    page.evaluate("""()=>{
      window.previousOwner={...ownerState};
      window.previousKitchen=fixture.phones.find(phone=>phone.endpoint_id==='kitchen');
      window.previousMonitor=host.streams.find(stream=>stream.active &&
        stream.request.type==='voip_stack/subscribe_phone_states');
      const read=hass.callWS;
      hass.callWS=()=>new Promise(resolve=>window.finishPreviousOwner=resolve);
      window.previousOwnerRead=engine.readAccountState({endpoint_id:'studio',device_id:'studio-device'})
        .then(value=>({value}),error=>({error:error.message}));
      hass.callWS=read;
    }""")
    page.evaluate("host.failPhones('Connection interrupted')")
    assert page.get_by_text("Connection interrupted", exact=True).is_visible()
    assert page.get_by_role("button", name="Pick up: Kitchen", exact=True).count() == 0
    assert page.evaluate("[engine.phoneStateSnapshot().ready,engine.phoneStateSnapshot().phones.size]") == [False, 0]
    assert page.evaluate("engine.actions.length") == 2
    page.evaluate("""()=>{
      window.ownerState={...ownerState,state:'idle',call_id:'',generation:3,sequence:1,revision:1};
      fixture={...fixture,phones:fixture.phones.map(phone=>
        phone.endpoint_id==='studio'?{...phone,state:'idle',calls:[]}:
        phone.endpoint_id==='kitchen'?{...phone,calls:[{id:'current-door-call',generation:8,
          state:'early',direction:'incoming',peer_name:'Current visitor',pickup_available:true}]}:phone)};
      host.runtimeReady();
    }""")
    page.wait_for_function("engine.phoneStateSnapshot().ready && card._store.phones.get('kitchen')?.calls[0]?.id==='current-door-call'")
    page.evaluate("""async()=>{
      previousMonitor.callback({kind:'delta',revision:100,phones:[previousKitchen]});
      finishPreviousOwner(previousOwner);
      window.previousOwnerOutcome=await previousOwnerRead;
    }""")
    assert page.evaluate("previousOwnerOutcome.error") == "The phone state request was superseded."
    assert page.evaluate("card._store.phones.get('kitchen').calls[0].id") == "current-door-call"
    assert page.evaluate("engine.accountStateFor({endpoint_id:'studio'}).state") == "idle"
    assert page.locator(".owner-call").is_hidden()
    assert page.get_by_role("button", name="Pick up: Kitchen", exact=True).is_enabled()
    assert page.get_by_text("Connection interrupted", exact=True).count() == 0
    assert page.evaluate("engine.actions.length") == 2
    page.get_by_role("button", name="Pick up: Kitchen", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["pickup", "studio-device", "kitchen-device", "current-door-call", 8]


@pytest.mark.browser_real
@pytest.mark.parametrize("width,columns", [(1370, 4), (1550, 5), (800, 3), (400, 2), (300, 1)])
def test_dashboard_responsive_grid_and_scroll(dashboard_page, width, columns, tmp_path):
    page = dashboard_page
    page.set_viewport_size({"width": max(width + 40, 420), "height": 1100})
    page.evaluate("""width=>{card.style.width=width+'px';card.style.height='700px'}""", width)
    page.wait_for_function("expected=>getComputedStyle(card.shadowRoot.querySelector('ha-card')).getPropertyValue('--dash-columns').trim()===String(expected)", arg=columns)
    assert page.evaluate("card.shadowRoot.querySelector('ha-card').scrollWidth<=card.clientWidth")
    assert page.evaluate("card.shadowRoot.querySelector('.scroller').scrollWidth<=card.shadowRoot.querySelector('.scroller').clientWidth")
    page.screenshot(path=str(tmp_path / f"dashboard-{width}.png"))


@pytest.mark.browser_real
def test_dashboard_mobile_keeps_name_and_voicemail_without_empty_badge_rows(dashboard_page):
    page = dashboard_page
    page.set_viewport_size({"width": 430, "height": 932})
    page.evaluate("document.body.style.margin='8px';card.style.width='414px';card.style.height='850px'")
    page.wait_for_function("card.classList.contains('narrow')")
    reception = page.locator(".tile[data-key='endpoint:reception']")
    assert reception.locator(".tile-name").inner_text() == "Reception"
    assert reception.locator(".tile-name").evaluate("""node=>{
      const range=document.createRange();range.selectNodeContents(node);
      return range.getClientRects().length===1;
    }""")
    assert reception.locator(".mail-badge").is_visible()
    assert reception.locator(".mail-badge").inner_text() == "2"
    assert reception.locator(".tile-badges").evaluate("node=>node.getBoundingClientRect().top>=node.parentElement.querySelector('.tile-name-copy').getBoundingClientRect().bottom")
    assert page.locator(".tile[data-key='contact:mobile'] .tile-badges").evaluate("node=>getComputedStyle(node).display==='none'")
    assert page.evaluate("""()=>{
      const scroller=card.shadowRoot.querySelector('.scroller');
      return card.scrollWidth<=414&&scroller.scrollWidth<=scroller.clientWidth&&
        [...card.shadowRoot.querySelectorAll('.tile')].every(node=>node.scrollWidth<=node.clientWidth);
    }""")
    output = ROOT / "test_captures/voip-dashboard-20261027/mobile-layout-regression.png"
    page.screenshot(path=str(output), full_page=True)


@pytest.mark.browser_real
def test_dashboard_editor_selects_owner_only_and_retains_missing_config(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{const editor=customElements.get('voip-stack-dashboard-card').getConfigElement();window.editor=editor;editor.setConfig({device_id:'studio-device'});editor.hass=hass;document.body.append(editor)}""")
    page.wait_for_function("editor.shadowRoot.querySelector('ha-form')?.schema?.[0]?.selector?.select?.options.length>1")
    assert page.locator("voip-stack-dashboard-card-editor ha-form").count() == 1
    assert page.evaluate("editor._form.schema[0].selector.select.options.some(option=>option.value==='office-device')") is False
    page.evaluate("editor.setConfig({device_id:'missing-device'})")
    assert page.evaluate("editor._form.data.device_id") == "missing-device"
    assert page.evaluate("editor._form.schema[0].selector.select.options.some(option=>option.value==='missing-device'&&option.label==='Missing phone')")


@pytest.mark.browser_real
@pytest.mark.parametrize("metadata,type_label", [
    ({"virtual_endpoint": "assist_pipeline"}, "Assist pipeline"),
    ({"virtual_endpoint": "automation"}, "Automation"),
    ({"group_type": "ring"}, "Ring group"),
    ({"group_type": "conference"}, "Conference group"),
])
def test_dashboard_service_details_omit_inapplicable_phone_state(dashboard_page, metadata, type_label):
    page = dashboard_page
    page.evaluate("""metadata => {
      const roster=JSON.parse(hass.states['sensor.renamed_phonebook'].attributes.roster_json);
      roster.contacts.find(contact=>contact.id==='gate').metadata=metadata;
      hass={...hass,states:{...hass.states,'sensor.renamed_phonebook':{
        attributes:{roster_json:JSON.stringify(roster)}}}};
      card.hass=hass;
    }""", metadata)
    service = page.locator(".tile[data-key='contact:gate'] .tile-main")
    assert service.get_attribute("aria-label") == f"Open gate, 301. {type_label}. Call details"
    service.click()
    dialog = page.get_by_role("dialog")
    assert dialog.is_visible()
    assert dialog.get_by_text("Unknown", exact=True).count() == 0
    assert dialog.get_by_text("Available", exact=True).count() == 0
    assert dialog.locator(".details-summary").inner_text() == "301"


@pytest.mark.browser_real
def test_dashboard_language_change_and_unknown_contact_do_not_invent_state(dashboard_page):
    page = dashboard_page
    page.locator(".tile[data-key='contact:mobile'] .tile-main").click()
    assert page.get_by_role("dialog").get_by_text("Unknown", exact=True).is_visible()
    page.get_by_role("button", name="Close", exact=True).click()
    page.evaluate("hass={...hass,language:'it'};card.hass=hass")
    assert page.get_by_text("Interni (7)", exact=True).is_visible()
    assert page.get_by_role("button", name="Rispondi", exact=True).is_visible()
    assert page.locator(".tile").count() == 10


@pytest.mark.browser_real
def test_dashboard_late_initial_owner_read_cannot_replace_newer_push(dashboard_page):
    page = dashboard_page
    page.evaluate("""async()=>{
      card.remove();
      window.host.ownerSelectors=[];
      window.lateRead=null;
      hass.callWS=()=>new Promise(resolve=>{window.lateRead=resolve});
      document.body.append(card);
      await Promise.resolve();
      host.pushOwner({...ownerState,state:'ringing',call_id:'new-call',generation:3,sequence:4,revision:7});
      window.lateRead({...ownerState,state:'ringing',call_id:'old-call',generation:2,sequence:1,revision:1});
    }""")
    page.wait_for_function("card._ownerSnapshot.call_id==='new-call'")
    assert page.evaluate("card._ownerSnapshot.call_id") == "new-call"


@pytest.mark.browser_real
def test_dashboard_media_conflict_keeps_other_owner_call_and_shows_error(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{
      host.pushOwner({...ownerState,state:'in_call',call_id:'other-call',generation:3,sequence:2,revision:2});
      window.retainedState=engine.accountStateFor({endpoint_id:'studio'});
      engine.dashboardStartCall=async()=>{throw new Error('This browser is already handling another phone call.')};
      const owner={...fixture.phones.find(p=>p.endpoint_id==='studio'),state:'idle',calls:[]};
      host.push({kind:'delta',revision:1,phones:[owner],removed:[]});
    }""")
    page.get_by_role("button", name="Reception, 100. ESPHome phone. Available. Voicemail: 2. Call", exact=True).click()
    assert page.get_by_text("This browser is already handling another phone call.", exact=True).is_visible()
    assert page.evaluate("[engine.accountStateFor({endpoint_id:'studio'})===retainedState,retainedState.call_id,host.closes]") == [True, "other-call", 0]
    assert page.evaluate("Number(engine.hasLocalMedia('other-call','studio'))") == 0
    assert page.evaluate("card._store.phones.get('studio').state") == "idle"


@pytest.mark.browser_real
def test_dashboard_semantic_colors_remain_distinct_under_muted_ha_theme(dashboard_page, tmp_path):
    page = dashboard_page
    page.evaluate("document.documentElement.style.setProperty('--info-color','#777');document.documentElement.style.setProperty('--error-color','#777')")
    ringing = page.locator(".tile[data-key='endpoint:kitchen']")
    busy = page.locator(".tile[data-key='endpoint:office']")
    idle = page.locator(".tile[data-key='endpoint:reception']")
    calling = page.locator(".tile[data-key='endpoint:bedroom']")
    page.evaluate("""() => {
      const owner = {...fixture.phones.find(phone => phone.endpoint_id === 'studio'), state:'idle', calls:[]};
      const caller = {...fixture.phones.find(phone => phone.endpoint_id === 'bedroom'),
        state:'remote_ringing', calls:[{id:'outbound',state:'early',direction:'outgoing',peer_name:'Kitchen'}]};
      host.push({kind:'delta', revision:1, phones:[owner, caller], removed:[]});
    }""")
    assert ringing.get_by_role("button", name="Pick up: Kitchen").is_enabled()

    def assert_tile_gradient(tile, color, start, end):
        # An independent CSS gradient supplies Chromium's canonical color serialization.
        assert tile.evaluate("""(node, [color, start, end]) => {
          const probe = document.createElement('div');
          node.append(probe);
          probe.style.backgroundImage = `linear-gradient(130deg,
            color-mix(in srgb, ${color} ${start}%, transparent),
            color-mix(in srgb, ${color} ${end}%, transparent))`;
          const expected = getComputedStyle(probe).backgroundImage;
          probe.remove();
          return expected !== 'none' && getComputedStyle(node).backgroundImage === expected;
        }""", [color, start, end])

    page.locator("voip-stack-dashboard-card").screenshot(path=str(tmp_path / "dashboard-colors.png"))
    assert ringing.evaluate("node=>getComputedStyle(node).borderTopColor") == "rgb(22, 140, 255)"
    assert busy.evaluate("node=>getComputedStyle(node).borderTopColor") == "rgb(238, 50, 73)"
    assert calling.evaluate("node=>getComputedStyle(node).borderTopColor") == "rgb(255, 152, 0)"
    assert_tile_gradient(ringing, "#168cff", 36, 17)
    assert_tile_gradient(busy, "#ee3249", 37, 17)
    assert_tile_gradient(calling, "#ff9800", 37, 17)
    assert idle.evaluate("node=>getComputedStyle(node).backgroundImage") == "none"
    page.evaluate("""() => {
      card.style.setProperty('--voip-dashboard-ringing-color', '#8b2cf5');
      card.style.setProperty('--voip-dashboard-busy-color', '#49d2a7');
      card.style.setProperty('--voip-dashboard-calling-color', '#ffb000');
    }""")
    assert_tile_gradient(ringing, "#8b2cf5", 36, 17)
    assert_tile_gradient(busy, "#49d2a7", 37, 17)
    assert_tile_gradient(calling, "#ffb000", 37, 17)


@pytest.mark.browser_real
def test_dashboard_owner_change_moves_only_the_grid_exclusion(dashboard_page):
    page = dashboard_page
    page.evaluate("card.setConfig({type:'custom:voip-stack-dashboard-card',device_id:'reception-device'})")
    assert page.locator("h2").inner_text() == "Reception"
    assert page.locator(".owner-name").inner_text() == "100"
    assert page.get_by_text("Extensions (7)", exact=True).is_visible()
    assert page.locator(".tile[data-key='endpoint:reception']").count() == 0
    assert page.locator(".tile[data-key='endpoint:studio']").count() == 1
    assert page.locator(".owner-badge:visible").count() == 0
    assert page.locator(".tile").count() == 10
    assert page.evaluate("card._store.phones.size") == 8


@pytest.mark.browser_real
def test_dashboard_header_opens_hidden_owner_multiple_calls_and_controls(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{
      const owner=fixture.phones.find(phone=>phone.endpoint_id==='studio');
      host.push({kind:'delta',revision:1,phones:[{...owner,calls:[...owner.calls,
        {id:'owner-held-call',generation:5,state:'confirmed',held:true,peer_name:'Customer'}]}],removed:[]});
    }""")
    assert page.locator(".tile[data-key='endpoint:studio']").count() == 0
    page.locator(".owner-call .more-calls").click()
    assert page.get_by_role("dialog").is_visible()
    assert page.locator(".details-title").inner_text() == "Studio"
    assert page.locator(".details-row").count() == 2
    held = page.locator(".details-row").filter(has=page.get_by_text("Customer", exact=True))
    held.get_by_role("button", name="Hang up", exact=True).click()
    assert page.evaluate("engine.actions.at(-1)") == ["hangup", "studio-device", "owner-held-call"]
    assert page.evaluate("card._tileData.get('endpoint:studio').owner") is True


@pytest.mark.browser_real
def test_dashboard_selected_held_call_preserves_its_state_and_clock(dashboard_page):
    page = dashboard_page
    assert page.evaluate("""() => {
      const owner=fixture.phones.find(phone=>phone.endpoint_id==='studio');
      const call={id:'held-selected',generation:5,state:'confirmed',held:true,
        peer_name:'Customer',direction:'outgoing'};
      host.pushOwner({...ownerState,call_id:call.id,generation:call.generation,
        state:'held',connected_at:12345,can_attach_media:false,sequence:2,revision:2});
      host.push({kind:'delta',revision:1,phones:[{...owner,state:'ringing',calls:[call,
        {id:'concurrent-incoming',generation:6,state:'early',direction:'incoming'}]}],removed:[]});
      const acceptedOwner=card._owner();
      const selected=card._callSnapshot(acceptedOwner,
        acceptedOwner.calls.find(item=>item.id===call.id));
      return [selected.call_id,selected.state,selected.connected_at,selected.can_attach_media];
    }""") == ["held-selected", "held", 12345, False]
    assert page.evaluate("""() => {
      const snapshot=engine.accountStateFor({endpoint_id:'studio'});
      const monitor=engine.phoneStateFor('studio');
      return [card._ownerSnapshot===snapshot,snapshot.generation,monitor.state,
        monitor.calls.find(call=>call.id==='held-selected').generation,
        host.mediaAcquisitions,host.closes];
    }""") == [True, 5, "ringing", 5, 0, 0]


def install_native_phone_contract(page):
    """Probe the dashboard's public child API without duplicating a accountMode."""
    page.evaluate("""()=>{
      class NativePhone extends HTMLElement {
        connectedCallback(){
          this.textContent='Native phone controls';
          engine.claimAccountController(this,this.controllerKey);
        }
        disconnectedCallback(){
          engine.releaseVideoCanvas(this);
          engine.releaseAccountController(this,this.controllerKey);
        }
        setConfig(value){
          const previous=this.controllerKey;
          this.config=value;this.controllerKey='device:'+value.device_id;
          if(previous&&previous!==this.controllerKey){
            engine.releaseVideoCanvas(this);
            engine.releaseAccountController(this,previous);
          }
          if(this.isConnected)engine.claimAccountController(this,this.controllerKey);
          this.presentation={video:false,settings:false,keypad:false,keypadAvailable:true,optionsAvailable:true};this.notify();
        }
        setDashboardMode(value){this.embedded=value;}
        set hass(value){this.boundHass=value;}
        focusPhoneView(){
          this.focused=true;this.focusCalls=(this.focusCalls||0)+1;
          const endpoint=host.phoneFor({device_id:this.config.device_id})?.endpoint_id;
          if(!engine.focusAccountView(this,this.controllerKey,endpoint))return false;
          this.canvas ||= document.createElement('canvas');
          return engine.claimVideoCanvas(this,this.canvas,endpoint);
        }
        togglePhoneOptions(){this.focusPhoneView();this.presentation.settings=!this.presentation.settings;this.notify();}
        togglePhoneKeypad(){this.focusPhoneView();this.presentation.keypad=!this.presentation.keypad;this.notify();}
        answerPhoneCall(options){this.answers=(this.answers||[]).concat(options);return Promise.resolve();}
        notify(){this.dispatchEvent(new CustomEvent('voip-presentation-changed',{detail:this.presentation}));}
      }
      customElements.define('voip-stack-card',NativePhone);
    }""")
    page.wait_for_function("!!card._phoneView")


@pytest.mark.browser_real
def test_dashboard_reuses_native_phone_options_and_preserves_the_owner(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    assert page.evaluate("card._phoneView.embedded") is True
    assert page.evaluate("card._phoneView.config.device_id") == "studio-device"
    assert page.evaluate("card._phoneView.config.mode") == "sip_account"
    options = page.get_by_role("button", name="Options", exact=True)
    assert options.inner_text() == ""
    assert options.locator("ha-icon").get_attribute("icon") == "mdi:cog"
    options.click()
    assert page.locator(".phone-view").is_visible()
    assert page.locator(".scroller").is_hidden()
    assert page.locator(".dashboard-header").is_visible()
    page.evaluate("()=>{card._phoneView.presentation={video:false,settings:false};card._phoneView.notify()}")
    assert page.locator(".scroller").is_visible()
    assert page.locator(".phone-view").is_hidden()
    old_child = page.evaluate("()=>{window.nativeChild=card._phoneView;return true;}")
    assert old_child
    page.evaluate("()=>card.setConfig({device_id:'studio-device',show_recording_controls:true})")
    assert page.evaluate("card._phoneView===nativeChild") is True
    assert page.evaluate("card._phoneView.config.show_recording_controls") is True


@pytest.mark.browser_real
@pytest.mark.parametrize("width", [390, 1480])
def test_dashboard_header_icons_are_centered_in_their_touch_targets(dashboard_page, width):
    page = dashboard_page
    page.set_viewport_size({"width": width, "height": 1000})
    page.evaluate("width=>card.style.width=(width-40)+'px'", width)
    for name in ("Options", "Keypad"):
        button = page.get_by_role("button", name=name, exact=True)
        offset = button.evaluate("""button=>{
          const icon=button.querySelector('ha-icon');
          const b=button.getBoundingClientRect(),i=icon.getBoundingClientRect();
          return {x:i.x+i.width/2-b.x-b.width/2,y:i.y+i.height/2-b.y-b.height/2};
        }""")
        assert abs(offset["x"]) <= 0.5, offset
        assert abs(offset["y"]) <= 0.5, offset


@pytest.mark.browser_real
def test_dashboard_keeps_its_options_toggle_reachable_over_live_video(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    page.evaluate("""()=>{
      host.pushOwner({...ownerState,state:'in_call',call_id:'retained-video',generation:3,sequence:2,revision:2});
      card._phoneView.presentation={video:true,settings:true,keypad:false,
        keypadAvailable:true,optionsAvailable:true};card._phoneView.notify();
    }""")
    assert page.locator(".dashboard-header").is_visible()
    page.get_by_role("button", name="Options", exact=True).click()
    assert page.locator(".dashboard-header").is_hidden()
    assert page.locator(".phone-view").is_visible()
    assert page.evaluate("engine.accountStateFor({endpoint_id:'studio'}).call_id") == "retained-video"
    assert page.evaluate("host.closes") == 0


@pytest.mark.browser_real
@pytest.mark.parametrize("width", [1300, 370])
def test_call_buttons_stay_on_screen_in_a_panel_view_and_in_a_small_slot(dashboard_page, width):
    """A Panel view grows with its tiles, so Hold and Transfer used to sit below the last one."""
    page = dashboard_page
    install_native_phone_contract(page)
    page.set_viewport_size({"width": width + 40, "height": 640})
    page.evaluate("""async width=>{
      card.style.cssText=`display:block;position:absolute;height:auto;width:${width}px`;
      host.pushOwner({...ownerState,state:'in_call',generation:3,sequence:2,revision:2});
      card._phoneView.presentation={video:false,settings:false,keypad:false,controls:true,
        keypadAvailable:true,optionsAvailable:true};card._phoneView.notify();
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    }""", width)
    places = """()=>{const root=card.shadowRoot, box=root.querySelector('.phone-view').getBoundingClientRect();
      return {page:document.scrollingElement.scrollHeight>innerHeight,top:box.top,bottom:box.bottom,screen:innerHeight,
        bounded:card.classList.contains('bounded'),slot:card.getBoundingClientRect().bottom};}"""
    panel = page.evaluate(places)
    assert panel["page"] and not panel["bounded"], panel
    assert 0 < panel["top"] < panel["bottom"] <= panel["screen"] + 1
    # A call can arrive while the user is looking at the last tiles.
    hangup = page.evaluate("""async()=>{scrollTo(0,150);
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const box=card.shadowRoot.querySelector('.owner-call').getBoundingClientRect(), root=card.shadowRoot;
      const hit=root.elementFromPoint(box.left+box.width/2,box.top+box.height/2);
      return {scrolled:scrollY,top:box.top,bottom:box.bottom,front:!!hit?.closest('.owner-call')};}""")
    assert hangup["scrolled"] > 100 and 0 <= hangup["top"] < hangup["bottom"] <= 640 and hangup["front"], hangup
    page.evaluate("scrollTo(0,0)")
    # A fixed slot keeps its own scroll area. Every tile must remain reachable.
    page.evaluate("""async()=>{card.style.height='430px';
      await new Promise(resolve=>setTimeout(resolve,120));}""")
    slot = page.evaluate(places)
    assert slot["bounded"] and slot["bottom"] <= slot["slot"] + 1
    last = page.locator(".tile").last
    last.scroll_into_view_if_needed()
    seen = page.evaluate("""()=>{const tiles=card.shadowRoot.querySelectorAll('.tile'),a=tiles[tiles.length-1].getBoundingClientRect(),
      c=card.getBoundingClientRect();return Math.min(a.bottom,c.bottom)-Math.max(a.top,c.top);}""")
    assert seen > 20


@pytest.mark.browser_real
def test_dashboard_video_answers_and_visibility_follow_the_first_frame(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    page.evaluate("""()=>{
      host.pushOwner({...ownerState,video_offered:true,capabilities:['audio','video'],sequence:2,revision:2});
    }""")
    page.set_viewport_size({"width":390,"height":1000})
    page.evaluate("card.style.width='350px'")
    page.wait_for_function("card.classList.contains('narrow')")
    assert page.evaluate("card.shadowRoot.querySelector('ha-card').scrollWidth <= card.clientWidth+1")
    page.get_by_role("button", name="Answer with video", exact=True).click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": True}
    page.get_by_role("button", name="Answer audio only", exact=True).click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": False}
    # Negotiation alone must not hide the extension tiles.
    page.evaluate("()=>{card._phoneView.presentation={video:false,settings:false};card._phoneView.notify()}")
    assert page.locator(".scroller").is_visible()
    page.evaluate("()=>{card._phoneView.presentation={video:true,settings:false};card._phoneView.notify()}")
    assert page.locator(".scroller").is_hidden()
    assert page.locator(".phone-view").is_visible()
    assert page.locator(".dashboard-header").is_hidden()
    # The child retains the native video controls; ending the presentation restores tiles.
    page.evaluate("()=>{card._phoneView.presentation={video:false,settings:false};card._phoneView.notify()}")
    assert page.locator(".scroller").is_visible()
    assert page.locator(".dashboard-header").is_visible()


@pytest.mark.browser_real
@pytest.mark.parametrize("dashboard_page", [
    {"width": 360, "height": 793}, {"width": 390, "height": 844}, {"width": 430, "height": 932},
], indirect=True, ids=["android-portrait-360", "android-portrait-390", "android-portrait-430"])
def test_dashboard_portrait_video_answers_stay_inside_the_call_panel(dashboard_page, tmp_path):
    page = dashboard_page
    width, height = page.viewport_size["width"], page.viewport_size["height"]
    # Android Companion uses the device viewport. The reported JPEG is
    # 1080x2378 physical pixels; its CSS density is not included in the image.
    page.evaluate("""()=>{
      if(!customElements.get('ha-icon')) customElements.define('ha-icon',class extends HTMLElement {
        connectedCallback(){this.style.cssText='display:inline-flex;width:var(--mdc-icon-size,24px);height:var(--mdc-icon-size,24px);flex-shrink:0'}
      });
      document.body.style.margin='8px';
    }""")
    page.evaluate("size=>{card.style.width=(size.width-16)+'px';card.style.height=(size.height-16)+'px'}",
                  {"width": width, "height": height})
    install_native_phone_contract(page)
    page.evaluate("host.pushOwner({...ownerState,video_offered:true,sequence:2,revision:2})")
    page.wait_for_function("card.classList.contains('narrow')")
    assert page.evaluate("innerWidth") == width
    page.screenshot(path=str(tmp_path / f"incoming-video-portrait-{width}.png"))
    geometry = page.locator(".owner-call").evaluate("""panel=>{
      const box=panel.getBoundingClientRect();
      return [...panel.querySelectorAll('.call-actions > button:not([hidden])')].map(button=>{
        const rect=button.getBoundingClientRect(),text=button.querySelector('span');
        const range=document.createRange();range.selectNodeContents(text);
        const labels=[...range.getClientRects()];
        const x=rect.x+rect.width/2,y=rect.y+rect.height/2;
        const hit=button.getRootNode().elementFromPoint(x,y);
        return {label:button.innerText,left:rect.left,right:rect.right,top:rect.top,bottom:rect.bottom,
          panelLeft:box.left,panelRight:box.right,panelTop:box.top,panelBottom:box.bottom,
          width:rect.width,height:rect.height,textFits:labels.length>0&&labels.every(label=>
            label.width>0&&label.height>0&&label.left>=rect.left&&label.right<=rect.right&&
            label.top>=rect.top&&label.bottom<=rect.bottom),
          centerReachable:hit===button||button.contains(hit)};
      });
    }""")
    assert len(geometry) == 3
    for button in geometry:
        assert button["left"] >= button["panelLeft"] and button["right"] <= button["panelRight"], button
        assert button["top"] >= button["panelTop"] and button["bottom"] <= button["panelBottom"], button
        assert button["width"] >= 44 and button["height"] >= 44, button
        assert button["textFits"] and button["centerReachable"], button
    page.locator(".owner-call .answer-video").click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": True}
    page.locator(".owner-call .answer").click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": False}
    page.locator(".owner-call .decline").click()
    assert page.evaluate("engine.actions.at(-1)") == ["decline", "studio-device", "mario-call"]
    assert page.evaluate("host.closes") == 0


def test_dashboard_view_handoff_never_changes_the_media_session():
    source = (FRONTEND / "voip-stack-engine.js").read_text()
    body = source.split("  focusAccountView(owner, controllerKey, endpointId) {", 1)[1]
    body = body.split("\n  releaseAccountController(", 1)[0].rsplit("\n  }", 1)[0]
    script = """
const assert=require('node:assert/strict');
const focus=new Function('owner','controllerKey','endpointId',BODY);
const old={isConnected:true}, next={isConnected:true};
const session={_callId:'call-A',_endpointId:'studio',_accountControllers:new Map([['device:studio',old]]),
 _videoCanvasOwner:old,_videoCanvas:{name:'old'},mic:{identity:'unchanged'},events:0,
 releaseVideoCanvas(owner){assert.equal(owner,old);this._videoCanvasOwner=null;this._videoCanvas=null;},_emit(){this.events++;}};
const mic=session.mic;
assert.equal(focus.call(session,next,'device:studio','studio'),true);
assert.equal(session._accountControllers.get('device:studio'),next);
assert.equal(session.mic,mic);assert.equal(session._callId,'call-A');assert.equal(session._endpointId,'studio');
assert.equal(session._videoCanvas,null);assert.equal(session.events,1);
assert.equal(focus.call(session,next,'device:studio','studio'),true);assert.equal(session.events,1);
assert.equal(focus.call(session,old,'device:kitchen','kitchen'),false);
assert.equal(session._accountControllers.has('device:kitchen'),false);
assert.equal(focus.call(session,{isConnected:false},'device:studio','studio'),false);
""".replace("BODY", json.dumps(body))
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
def test_two_dashboards_do_not_fight_for_the_video_canvas(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    page.evaluate("""()=>{
      window.second=document.createElement('voip-stack-dashboard-card');
      second.setConfig({device_id:'studio-device'});second.hass=hass;document.body.append(second);
    }""")
    page.wait_for_function("!!second._phoneView&&!!second._owner()")
    page.evaluate("""()=>{
      host.pushOwner({...ownerState,state:'in_call',call_id:'video-A',generation:3,sequence:2,revision:2});
      // Only the video presentation boundary is controlled in this DOM test.
      // Its correlation comes from the actual accepted server snapshot.
      Object.defineProperties(engine,{
        videoVisible:{configurable:true,get:()=>true},
        callId:{configurable:true,get:()=>engine.accountStateFor({endpoint_id:'studio'}).call_id},
        endpointId:{configurable:true,get:()=>engine.accountStateFor({endpoint_id:'studio'}).endpoint_id},
      });
      engine.dispatchEvent(new Event('state'));engine.dispatchEvent(new Event('state'));
    }""")
    assert page.evaluate("card._phoneView.focusCalls") == 1
    assert page.evaluate("second._phoneView.focusCalls||0") == 0
    page.evaluate("()=>{second._openOptions();engine.dispatchEvent(new Event('state'))}")
    assert page.evaluate("engine.videoCanvasOwner===second._phoneView") is True
    assert page.evaluate("card._phoneView.focusCalls") == 1
    page.evaluate("""()=>{
      window.focusSuccessor=second._phoneView;
      window.beforeViewRetirement={closeCount:host.closes,snapshot:engine.accountStateFor({endpoint_id:'studio'})};
      card.remove();
    }""")
    assert page.evaluate("engine.videoCanvasOwner===focusSuccessor") is True
    assert page.evaluate("engine.claimAccountController(focusSuccessor,'device:studio-device')") is True
    assert page.evaluate("engine.accountStateFor({endpoint_id:'studio'})===beforeViewRetirement.snapshot") is True
    page.evaluate("second.remove()")
    assert page.evaluate("engine.videoCanvasOwner===null") is True
    assert page.evaluate("""()=>{
      const next=document.createElement('div');document.body.append(next);
      const claimed=engine.claimAccountController(next,'device:studio-device');
      const released=engine.releaseAccountController(next,'device:studio-device');
      next.remove();return claimed&&released;
    }""") is True
    assert page.evaluate("host.closes===beforeViewRetirement.closeCount") is True
    assert page.evaluate("engine.accountStateFor({endpoint_id:'studio'}).call_id") == "video-A"


def test_dashboard_video_answer_respects_the_global_camera_policy():
    """The common answer command uses current policy after mandatory audio setup."""
    module = FRONTEND / "voip-stack-phone-commands.js"
    script = r"""
import assert from 'node:assert/strict';
import {PhoneCommands} from MODULE;
const turn = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve;
  const promise = new Promise(yes => { resolve = yes; });
  return {promise, resolve};
};
const cases = [
  {global: false, preference: true, options: {sendVideo: true}, expected: false},
  {global: true, preference: false, options: {sendVideo: true}, expected: true},
  {global: true, preference: true, options: {sendVideo: false}, expected: false},
  {global: true, preference: true, options: {}, expected: true},
  {global: false, preference: true, options: {}, expected: false},
  {global: true, preference: true, options: {videoPermission: false}, expected: false},
];
for (const test of cases) {
  const owner = {endpoint_id: 'desk', device_id: 'desk-device', browser_client: true};
  let current = {...owner, state: 'ringing', direction: 'incoming', call_id: 'incoming',
    generation: 7, dial_id: 12, can_control: true, can_answer: true,
    audio_direction: 'sendrecv', video_camera_send_enabled: !test.global,
    send_video: test.preference, auto_answer: false};
  const audio = deferred(), ready = deferred();
  const events = [], services = [];
  let finished = false, finishes = 0, releases = 0, cameraRequests = 0;
  const command = new PhoneCommands({
    accounts: {
      isBrowser: () => true,
      info: value => value,
      read: async () => ({...current}),
      current: () => current,
      cached: () => current,
    },
    document: {
      identifier: () => 'document-A',
      retain: async () => {},
      associated: () => true,
      suspended: () => false,
    },
    control: {service: async (name, data) => {
      events.push('service');
      services.push({name, data});
    }},
    media: {
      cameraPreference: () => test.preference,
      acquireIntent: () => true,
      releaseIntent: () => { releases++; },
      prepareAudio: async options => {
        assert.equal(options.needsMicrophone, true);
        events.push('audio-start');
        await audio.promise;
        events.push('audio-prepared');
      },
      prepareVideo: () => {
        cameraRequests++;
        throw new Error('Optional camera must not gate the answer command');
      },
      claim: (callId, endpointId) => {
        assert.equal(callId, 'incoming');
        assert.equal(endpointId, 'desk');
        events.push('media-reserved');
      },
      preparePending: (_endpoint, _device, _info, occurrence) => {
        assert.deepEqual(occurrence, {call_id: 'incoming', generation: 7, dial_id: 12});
        return {
          wait: async () => {
            events.push('wait-ready');
            await ready.promise;
          },
          finish: async keep => {
            assert.equal(keep, true);
            finishes++;
          },
        };
      },
      sync: async () => {},
    },
    onChange: () => {},
    onError: error => { throw error; },
  });
  const answer = command.answer(owner, current, test.options).then(value => {
    finished = true;
    return value;
  });
  await turn();
  assert.deepEqual(events, ['audio-start']);
  assert.equal(services.length, 0, 'No acceptance is sent before required audio is prepared');
  current = {...current, video_camera_send_enabled: test.global};
  audio.resolve();
  await turn();
  assert.equal(services.length, 1);
  assert.deepEqual(services[0], {name: 'answer', data: {
    device_id: 'desk-device', call_id: 'incoming', expected_generation: 7,
    dial_id: 12, media_client_id: 'document-A', send_video: test.expected,
  }});
  assert.deepEqual(events, ['audio-start', 'audio-prepared', 'media-reserved', 'service', 'wait-ready']);
  assert.equal(cameraRequests, 0, 'Optional camera preparation cannot block this command');
  assert.equal(finished, false, 'The command still observes the mandatory pending audio receipt');
  ready.resolve();
  await answer;
  assert.equal(finished, true);
  assert.equal(finishes, 1);
  assert.equal(releases, 1);
  assert.equal(command.pendingCount, 0);
  assert.equal(command.answerCount, 0);
}
""".replace("MODULE", json.dumps(module.as_uri()))
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
def test_dashboard_owner_change_clears_the_previous_video_presentation(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    page.evaluate("()=>{card._phoneView.presentation={video:true,settings:false};card._phoneView.notify()}")
    assert page.locator(".scroller").is_hidden()
    page.evaluate("()=>card.setConfig({device_id:'missing-owner'})")
    assert page.locator(".scroller").is_visible()
    assert page.locator(".phone-view").is_hidden()
    assert page.locator("h2").inner_text() == ""
    page.evaluate("()=>card.setConfig({})")
    assert page.locator(".scroller").is_visible()
    assert page.locator(".phone-view").is_hidden()


@pytest.mark.browser_real
@pytest.mark.parametrize("completion", ["resolve", "reject"])
def test_dashboard_pending_owner_read_cannot_outlive_its_account_binding(dashboard_page, completion):
    """The real reducer admits replacement state while an old HA query is pending."""
    page = dashboard_page
    page.set_default_timeout(2000)
    page.evaluate("""()=>{
      card.remove();
      window.readWork=[];
      hass.callWS=request=>new Promise((resolve,reject)=>{
        readWork.push({state:host.stateFor(request),resolve,reject});
      });
      document.body.append(card);
      window.originalEpoch=card._epoch;
    }""")
    page.wait_for_function("readWork.length===1")
    page.evaluate("""()=>{
      const previous=fixture.phones.find(phone=>phone.endpoint_id==='studio');
      window.ownerState={...ownerState,endpoint_id:'replacement-account',
        call_id:'replacement-call',generation:1,sequence:1,revision:1};
      const replacement={...previous,endpoint_id:'replacement-account',name:'Replacement account'};
      fixture.phones=fixture.phones.map(phone=>phone===previous?replacement:phone);
      fixtureDevices=fixtureDevices.map(phone=>phone.endpoint_id==='studio'?replacement:phone);
      host.push({kind:'delta',revision:1,phones:[replacement],removed:['studio']});
      hass={...hass,entities:{}};card.hass=hass;
    }""")
    page.wait_for_function("readWork.length===2")
    page.evaluate("readWork[1].resolve(readWork[1].state)")
    page.wait_for_function("card._ownerSnapshot?.endpoint_id==='replacement-account'")
    assert page.evaluate("card._epoch===originalEpoch")
    assert page.evaluate("readWork.map(item=>item.state.endpoint_id)") == ["studio", "replacement-account"]
    page.evaluate("completion=>readWork[0][completion](completion==='reject' ? new Error('Retired query failed') : readWork[0].state)", completion)
    assert page.evaluate("card._error") == ""
    assert page.evaluate("card._ownerSnapshot.endpoint_id") == "replacement-account"
    assert page.locator("h2").inner_text() == "Replacement account"
    assert page.evaluate("[engine.callId,engine.hasLocalMedia('replacement-call','replacement-account'),host.closes]") == ["", False, 0]
    assert page.evaluate("host.serviceCalls.length") == 0


@pytest.mark.browser_real
def test_dashboard_remount_restores_responsive_measurement(dashboard_page):
    page = dashboard_page
    page.evaluate("()=>{card.remove();document.body.append(card);card.style.width='350px'}")
    page.wait_for_function("card.classList.contains('narrow')&&card.classList.contains('compact')")
    assert page.evaluate("card._els.card.style.getPropertyValue('--dash-columns')") == "1"
    hangup = page.locator(".owner-call .answer")
    assert hangup.is_visible()
    assert page.evaluate("card._els.card.scrollWidth <= card.clientWidth+1")


@pytest.mark.browser_real
def test_dashboard_remount_releases_visual_pending_without_repeating_the_command(dashboard_page):
    page = dashboard_page
    page.set_default_timeout(2000)
    page.evaluate("""()=>{
      card.setConfig({device_id:'reception-device'});
      engine.dashboardStartCall=(owner,target)=>{
        engine.actions.push(['call',owner.device_id,target.name]);
        return new Promise(resolve=>window.finishCommand=resolve);
      };
    }""")
    contact = page.locator(".tile[data-key='contact:support'] .tile-main")
    contact.click()
    assert contact.is_disabled()
    page.evaluate("()=>{card.remove();document.body.append(card);finishCommand()}")
    page.wait_for_function("!card._pending")
    assert contact.is_enabled()
    assert page.evaluate("engine.actions") == [["call", "reception-device", "Support desk"]]
    assert page.evaluate("host.closes") == 0
    contact.click()
    assert page.evaluate("engine.actions.length") == 2
    page.evaluate("finishCommand()")


@pytest.mark.browser_real
def test_dashboard_old_command_completion_keeps_the_new_owner_pending(dashboard_page):
    page = dashboard_page
    page.set_default_timeout(2000)
    page.evaluate("""()=>{
      card.setConfig({device_id:'reception-device'});
      window.finishCommands=[];
      engine.dashboardStartCall=(owner,target)=>{
        engine.actions.push(['call',owner.device_id,target.name]);
        return new Promise(resolve=>finishCommands.push(resolve));
      };
    }""")
    contact = page.locator(".tile[data-key='contact:support'] .tile-main")
    contact.click()
    page.evaluate("()=>{card.remove();document.body.append(card);card.setConfig({device_id:'bedroom-device'})}")
    contact.click()
    page.evaluate("finishCommands[0]()")
    assert contact.is_disabled()
    assert page.evaluate("card._pending.action") == "call"
    assert page.evaluate("engine.actions.length") == 2
    page.evaluate("finishCommands[1]()")
    page.wait_for_function("!card._pending")
    assert contact.is_enabled()


@pytest.mark.browser_real
def test_dashboard_failed_device_load_recovers_on_the_same_connection_ready(dashboard_page):
    page = dashboard_page
    page.set_default_timeout(2000)
    page.evaluate("""()=>{
      const devices=card._devices;
      window.connection=new HostConnection();window.deviceRequests=0;
      connection.sendMessagePromise=async()=>{
        deviceRequests++;
        if(deviceRequests===1)throw new Error('Temporary device lookup failure');
        return {devices,entity_ids:{phonebook:'sensor.renamed_phonebook'}};
      };
      window.recovered=document.createElement('voip-stack-dashboard-card');
      recovered.setConfig({device_id:'reception-device'});
      recovered.hass={...hass,connection};
      document.body.append(recovered);
    }""")
    page.wait_for_function("recovered._error==='Temporary device lookup failure'")
    assert page.evaluate("deviceRequests") == 1
    page.evaluate("connection.dispatchEvent(new Event('ready'))")
    page.wait_for_function("recovered._entityIds.loaded")
    assert page.evaluate("recovered._owner().device_id") == "reception-device"
    assert page.evaluate("recovered._error") == ""
    assert page.evaluate("deviceRequests") == 2
    page.evaluate("recovered.remove();connection.dispatchEvent(new Event('ready'))")
    assert page.evaluate("deviceRequests") == 2


@pytest.mark.browser_real
def test_dashboard_device_load_ignores_the_old_connection_and_keeps_the_new_request(dashboard_page):
    page = dashboard_page
    page.set_default_timeout(2000)
    page.evaluate("""()=>{
      const devices=card._devices;
      window.oldConnection=new HostConnection();window.newConnection=new HostConnection();
      window.oldRequests=0;window.newRequests=0;
      oldConnection.sendMessagePromise=()=>{
        oldRequests++;
        return new Promise(resolve=>window.finishOldDevices=resolve);
      };
      newConnection.sendMessagePromise=()=>{
        newRequests++;
        return new Promise(resolve=>window.finishNewDevices=resolve);
      };
      window.recovered=document.createElement('voip-stack-dashboard-card');
      recovered.setConfig({device_id:'reception-device'});
      recovered.hass={...hass,connection:oldConnection};document.body.append(recovered);
    }""")
    page.wait_for_function("oldRequests===1")
    page.evaluate("recovered.hass={...hass,connection:newConnection}")
    page.wait_for_function("newRequests===1")
    page.evaluate("finishOldDevices({devices:[{name:'Obsolete owner'}]})")
    page.evaluate("recovered.hass={...hass,connection:newConnection}")
    assert page.evaluate("newRequests") == 1
    assert page.evaluate("recovered._entityIds.loaded") is False
    page.evaluate("finishNewDevices({devices:card._devices})")
    page.wait_for_function("recovered._entityIds.loaded")
    assert page.evaluate("recovered._owner().device_id") == "reception-device"
    page.evaluate("recovered.remove()")


@pytest.mark.browser_real
def test_dashboard_keypad_and_options_toggle_the_same_native_surface(dashboard_page):
    page = dashboard_page
    install_native_phone_contract(page)
    keypad = page.get_by_role("button", name="Keypad", exact=True)
    options = page.get_by_role("button", name="Options", exact=True)
    assert keypad.inner_text() == ""
    assert keypad.locator("ha-icon").get_attribute("icon") == "mdi:dialpad"
    keypad.click()
    assert keypad.get_attribute("aria-expanded") == "true"
    assert page.locator(".phone-view").is_visible()
    assert page.locator(".scroller").is_hidden()
    options.click()
    assert options.get_attribute("aria-expanded") == "true"
    options.click()
    assert options.get_attribute("aria-expanded") == "false"
    assert page.locator(".phone-view").is_visible()
    keypad.click()
    assert page.locator(".phone-view").is_hidden()
    assert page.locator(".scroller").is_visible()
    page.evaluate("()=>{card._phoneView.presentation.keypadAvailable=false;card._phoneView.notify()}")
    assert keypad.is_disabled()
    page.evaluate("()=>card.setConfig({device_id:'missing-owner'})")
    assert keypad.is_disabled()
    assert options.is_disabled()


@pytest.mark.browser_real
def test_retained_dashboard_and_editor_share_native_catalog_updates(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{
      window.catalog=card._devices.map(device=>({...device}));
      window.catalogRequests=0;
      const connection=new HostConnection();
      connection.sendMessagePromise=async()=>{
        catalogRequests++;
        return {devices:catalog.map(device=>({...device})),entity_ids:{phonebook:'sensor.renamed_phonebook'}};
      };
      window.catalogHass={...hass,connection,entities:{}};
      card.hass=catalogHass;
      window.editor=document.createElement('voip-stack-dashboard-card-editor');
      editor.setConfig({device_id:'studio-device'});editor.hass=catalogHass;
    }""")
    page.wait_for_function("editor._devices.length===catalog.length && card._entityIds.loaded")
    assert page.evaluate("catalogRequests") == 1
    page.evaluate("""()=>{
      window.added={endpoint_id:'new-account',device_id:'new-device',name:'New account',kind:'sip_account',
        state:'idle',availability:'available',calls:[]};
      catalog.push(added);
      host.push({kind:'delta',revision:1,phones:[added]});
      catalogHass={...catalogHass,entities:{'sensor.new_phone':{entity_id:'sensor.new_phone'}}};
      card.hass=catalogHass;editor.hass=catalogHass;
      card.setConfig({device_id:'new-device'});
    }""")
    page.wait_for_function("card._owner()?.endpoint_id==='new-account'")
    assert page.evaluate("catalogRequests") == 2
    assert page.evaluate("editor._devices.some(device=>device.device_id==='new-device')")
    assert page.locator("h2").inner_text() == "New account"
    page.evaluate("""()=>{
      added={...added,name:'Renamed account',device_id:'renamed-device'};
      catalog=catalog.map(device=>device.endpoint_id===added.endpoint_id?added:device);
      host.push({kind:'delta',revision:2,phones:[added]});
      catalogHass={...catalogHass,entities:{}};
      card.hass=catalogHass;editor.hass=catalogHass;
      card.setConfig({device_id:'renamed-device'});
    }""")
    page.wait_for_function("card._owner()?.device_id==='renamed-device'")
    assert page.evaluate("catalogRequests") == 3
    assert page.locator("h2").inner_text() == "Renamed account"
    assert page.evaluate("editor._devices.some(device=>device.name==='Renamed account')")
    page.evaluate("""()=>{
      catalog=catalog.filter(device=>device.endpoint_id!==added.endpoint_id);
      host.push({kind:'delta',revision:3,phones:[],removed:[added.endpoint_id]});
      catalogHass={...catalogHass,entities:{}};
      card.hass=catalogHass;editor.hass=catalogHass;
      editor.setConfig({device_id:'renamed-device'});
    }""")
    page.wait_for_function("card._owner()===null && !editor._devices.some(device=>device.endpoint_id==='new-account')")
    assert page.evaluate("catalogRequests") == 4
    assert page.evaluate("card._ownerSelector") == ""
    assert page.evaluate("editor._form.schema[0].selector.select.options.some(option=>option.value==='renamed-device' && option.label==='Missing phone')")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_catalog_lifecycle_without_polling():
    result = subprocess.run(["node", str(Path(__file__).with_name("frontend_catalog_runtime.mjs"))],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
def test_parking_slot_is_retrievable_from_dashboard_details_only_while_occupied(dashboard_page):
    page = dashboard_page
    page.evaluate("""() => {
      host.pushOwner({...ownerState,sequence:2,revision:2,state:"idle",call_id:""});
      const studio = fixture.phones.find(row=>row.endpoint_id==="studio");
      const office = fixture.phones.find(row=>row.endpoint_id==="office");
      const call = {id:"parked-peer",generation:6,state:"confirmed",peer_name:"Parking 701"};
      host.push({kind:"delta",revision:1,phones:[{...studio,state:"idle",calls:[]},{...office,calls:[call]}],
        activity:{parked:["701"],parked_calls:[{slot:"701",endpoint_id:"office",id:call.id,generation:6}]}});
    }""")
    assert page.get_by_role("button", name="Resume 701 · Office").is_visible()
    page.locator(".tile[data-key='endpoint:office'] .tile-main").click()
    dialog = page.get_by_role("dialog")
    assert "Parked in slot 701" in dialog.inner_text()
    assert "Parking 701" not in dialog.inner_text()
    dialog.get_by_role("button", name="Resume 701 · Office").click()
    assert page.evaluate("engine.actions") == [["call", "studio-device", "701"]]
    page.evaluate("""() => {
      const old = card._els.parking.querySelector("button");
      host.push({kind:"delta",revision:2,phones:[],activity:null});
      old.click();
    }""")
    assert page.evaluate("engine.actions") == [["call", "studio-device", "701"]]
    assert page.get_by_role("button", name="Resume 701 · Office").count() == 0
