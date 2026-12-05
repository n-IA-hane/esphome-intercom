"""The production presenter survives HA replacing its initial render range.

Node controls only the DOM lifecycle and HA boundary. Real Chromium coverage
of the same lifecycle lives in test_frontend_popup_browser.py.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", ["loading_screen", "before_first_render", "modal_return"])
def test_global_popup_survives_ha_render_and_releases_only_on_disconnect(scenario):
    popup = Path(os.environ.get("VOIP_POPUP_TEST_MODULE", ROOT /
        "custom_components/voip_stack/frontend/voip-stack-popup.js"))
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const turn=()=>new Promise(resolve=>setImmediate(resolve));
const values=new Map();
const storage={getItem:key=>values.get(key)||null,setItem:(key,value)=>values.set(key,String(value)),
  removeItem:key=>values.delete(key)};
globalThis.localStorage=storage;globalThis.sessionStorage=storage;
globalThis.CustomEvent=class extends Event {constructor(type,init){super(type);this.detail=init?.detail;}};
class Element extends EventTarget {
  constructor(){super();this.children=[];this.parentNode=null;this.style={};}
  get isConnected(){return this===body || !!(this.parentNode||this.host)?.isConnected;}
  get nextSibling(){const items=this.parentNode?.children||[];return items[items.indexOf(this)+1]||null;}
  attachShadow(){this.shadowRoot=new Element();this.shadowRoot.host=this;return this.shadowRoot;}
  lifecycle(connected){this[connected?'connectedCallback':'disconnectedCallback']?.();
    for(const child of [...this.children,...(this.shadowRoot?.children||[])])child.lifecycle(connected);}
  insert(child,first){child.remove();child.parentNode=this;
    if(first)this.children.unshift(child);else this.children.push(child);
    if(child.isConnected)child.lifecycle(true);}
  append(...nodes){for(const child of nodes)this.insert(child,false);}
  prepend(child){this.insert(child,true);}
  remove(){if(!this.parentNode)return;const connected=this.isConnected;
    this.parentNode.children.splice(this.parentNode.children.indexOf(this),1);this.parentNode=null;
    if(connected)this.lifecycle(false);}
  setAttribute(){} contains(item){for(;item;item=item.parentNode||item.host)if(item===this)return true;return false;}
}
const body=new Element();
globalThis.HTMLElement=Element;
const elements=new Map();
globalThis.customElements={get:tag=>elements.get(tag),define:(tag,type)=>elements.set(tag,type),
  whenDefined:async()=>{}};
globalThis.document=Object.assign(new EventTarget(),{body,documentElement:body,
  createElement:tag=>new (elements.get(tag)||Element)(),
  querySelector:()=>root,activeElement:null});
globalThis.window=Object.assign(new EventTarget(),{location:{protocol:'https:',host:'ha.example'},
  setTimeout,clearTimeout,setInterval,clearInterval});
globalThis.location={search:''};
Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});
const binding={device_id:'desk-device',endpoint_id:'desk',enabled:true,binding_id:'browser-desk-saved'};
storage.setItem('voip_stack_popup_phone',JSON.stringify(binding));
const phone={device_id:binding.device_id,endpoint_id:binding.endpoint_id,name:'Desk',
  kind:'sip_account',ha_client_supported:true,can_control:true};
const streams=[];
const connection=Object.assign(new EventTarget(),{
  subscribeMessage:async(callback,request)=>{const stream={callback,request,active:true};streams.push(stream);
    if(request.type==='voip_stack/subscribe_browser_terminal')queueMicrotask(()=>{
      if(stream.active)callback({endpoint_id:'desk',document_id:request.document_id,
        lease_seconds:180,renew_after:60});
    });
    return()=>{assert.ok(stream.active,'Subscription released twice');stream.active=false;};},
  sendMessagePromise:async request=>{
    assert.equal(request.type,'voip_stack/renew_browser_terminal');
    return {endpoint_ids:['desk'],lease_seconds:180,renew_after:60};
  },
});
const hass={connection,user:{id:'ordinary-user'},states:{},callWS:async request=>{
  if(request.type==='voip_stack/ha_popup_binding')return binding;
  if(request.type==='voip_stack/list_devices')return {devices:[phone]};
  throw Error('Unexpected WS request '+request.type);
}};
const root=new Element();root.attachShadow();root.updateComplete=Promise.resolve();
let provides=0;
root.provideHass=element=>{provides++;element.hass=hass;};
body.append(root);
const marker=new Element();
if(SCENARIO!=='before_first_render')root.shadowRoot.append(marker);
// A real render part owns the siblings after its start marker. It can replace
// its loading UI after the already-resolved initial updateComplete.
const renderHa=()=>{
  if(!marker.parentNode)root.shadowRoot.append(marker);
  while(marker.nextSibling)marker.nextSibling.remove();
  root.shadowRoot.append(new Element());
};
await import(pathToFileURL(POPUP));
await turn();await turn();
const presenter=globalThis.__voipStackPopup;
assert.ok(presenter?.isConnected,'The initial presenter must be connected');
const relevant=()=>streams.filter(s=>s.request.type==='voip_stack/subscribe_ha_softphone_state');
const contacts=()=>streams.filter(s=>s.request.type==='voip_stack/subscribe_browser_terminal'&&s.active);
assert.equal(relevant().filter(s=>s.active).length,1,'Saved association must receive calls');
assert.equal(contacts().length,1,'The live document contributes one account contact');
if(SCENARIO==='modal_return'){
  const modal=new Element();body.append(modal);modal.append(presenter);
  presenter.restoreMiniHost();
  await turn();
}
for(let revision=0;revision<5;revision++){
  renderHa();await turn();
  assert.ok(presenter.isConnected,'Replacing the HA render part must not detach the presenter');
  assert.equal(relevant().length,1,'Rerender must not recreate the incoming-call subscription');
  assert.ok(relevant()[0].active,'Rerender must not unsubscribe the presenter');
}
assert.equal(provides,1,'One persistent presenter uses one HA context registration');
let shown=0;root.addEventListener('show-dialog',()=>shown++);
relevant()[0].callback({endpoint_id:'desk',device_id:'desk-device',state:'ringing',
  direction:'incoming',call_id:'after-reload',enabled:true,available:true,sequence:1,revision:1});
await turn();
assert.equal(shown,1,'The first incoming call after HA loading must open the popup');
root.remove();await turn();
assert.equal(presenter._connection,null);
assert.ok(!presenter._timer);
assert.equal(contacts().length,1,'Removing the last view must not withdraw a live document');
assert.equal(relevant().filter(s=>s.active).length,1,
  'The document keeps observing its associated account with no popup or card mounted');
relevant()[0].callback({endpoint_id:'desk',device_id:'desk-device',state:'ringing',
  direction:'incoming',call_id:'after-unmount',enabled:true,available:true,sequence:2,revision:2});
await turn();
assert.equal(shown,1,'A detached presenter must release its view callback');
connection.dispatchEvent(new Event('disconnected'));await turn();
assert.equal(contacts().length,0,'Observed HA disconnection withdraws the document immediately');
assert.equal(relevant().filter(s=>s.active).length,0,
  'Observed HA disconnection releases the runtime account stream');
assert.equal(streams.filter(s=>s.active).length,0,'No runtime subscription survives disconnection');
'''
    script = f"const POPUP={json.dumps(str(popup))};const SCENARIO={json.dumps(scenario)};\n" + script
    result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr or result.stdout
