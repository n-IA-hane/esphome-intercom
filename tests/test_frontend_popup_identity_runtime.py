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
