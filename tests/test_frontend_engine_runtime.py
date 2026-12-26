#!/usr/bin/env python3
"""Runtime anti-regressions for browser client ownership and permission gates."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.js_runtime


ROOT = Path(__file__).resolve().parents[1]
ENGINE = (
    ROOT
    / "custom_components"
    / "voip_stack"
    / "frontend"
    / "voip-stack-engine.js"
)
MEDIA_MODEL = ENGINE.with_name("voip-stack-media-model.js")
SESSION_MODEL = ENGINE.with_name("voip-stack-session-model.js")
CARD_MODEL = ENGINE.with_name("voip-stack-card-model.js")
MEDIA_DEVICES = ENGINE.with_name("voip-stack-media-devices.js")
AUDIO_SESSION = ENGINE.with_name("voip-stack-audio-session.js")
AUDIO_TRANSPORT = ENGINE.with_name("voip-stack-audio-transport.js")
AUDIO_PLATFORM = ROOT / "tests/support/audio_worker_platform.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audio_wire_and_public_stats_preserve_mute_direction_and_backpressure(tmp_path):
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
import {installAudioWorkerPlatform,createAudioTransport,emitCapture,flushAudioWorker} from PLATFORM;
const storage=()=>{const values=new Map();return {getItem:key=>values.get(key)||null,
  setItem:(key,value)=>values.set(key,String(value)),removeItem:key=>values.delete(key)};};
globalThis.sessionStorage=storage();globalThis.localStorage=storage();
const tracks=[];const contexts=[];const worklets=[];
Object.defineProperty(globalThis,'navigator',{value:{mediaDevices:{
  getUserMedia:async()=>{
    const track={enabled:true,stops:0,getSettings:()=>({deviceId:'default'}),stop(){this.stops++;}};
    tracks.push(track);return {getAudioTracks:()=>[track],getTracks:()=>[track]};
  },
}},configurable:true});
const node=()=>({connect:target=>target,disconnect(){}});
class AudioContext {
  constructor(){contexts.push(this);this.state='running';this.destination={};
    this.audioWorklet={addModule:async()=>{}};}
  createMediaStreamSource(){return node();}
  createGain(){return {...node(),gain:{value:1}};}
  async close(){this.state='closed';}
}
class Worklet {
  constructor(_context,name){this.name=name;this.messages=[];
    this.port={postMessage:value=>this.messages.push(value)};worklets.push(this);}
  connect(target){return target;}disconnect(){}
}
globalThis.AudioWorkletNode=Worklet;globalThis.WebSocket={OPEN:1,CONNECTING:0};
globalThis.window={location:{protocol:'https:',host:'ha.example'},AudioContext,
  addEventListener(){},setTimeout,clearTimeout,setInterval,clearInterval};
installAudioWorkerPlatform();
const {voipStackEngine:engine}=await import(pathToFileURL(ENGINE));
engine.rememberAccountState({endpoint_id:'desk',call_id:'wire-call',state:'in_call',
  can_attach_media:true,media_owner:'self'});
engine.retainLocalMedia('wire-call','desk');engine._callId='wire-call';engine._endpointId='desk';
const wire=[];const socket={readyState:1,bufferedAmount:0,
  send:frame=>{if(typeof frame!=='string')wire.push(Uint8Array.from(frame));},close(){this.readyState=3;}};
const payload={tx_format:'48000:s16le:1:20',rx_format:'48000:s16le:1:20',audio_direction:'sendrecv'};
engine._ws=await createAudioTransport(socket,payload,stats=>{engine._stats={...engine._stats,...stats};});
await engine._setupAudio({audio_mode:'full_duplex'},payload);
const publish=async()=>{await flushAudioWorker();engine._ws._worker.driver.emitStats();await flushAudioWorker();};
const sendAudio=async buffer=>{emitCapture(engine._audioSession.captureNode,buffer);await publish();};
const samples=Int16Array.from({length:960},(_,index)=>index%2?-1200:1200);
const expected=Uint8Array.from(new Uint8Array(samples.buffer));
await sendAudio(samples.buffer);
assert.equal(wire[0].byteLength,1921);assert.equal(wire[0][0],1);
assert.deepEqual(wire[0].subarray(1),expected);
assert.equal(engine.stats.sent,1);assert.equal(engine.stats.tx_dropped,0);
assert.equal(engine.setMicrophoneMuted(true,{call_id:'wire-call',endpoint_id:'desk'}),true);
assert.equal(tracks[0].enabled,false);await sendAudio(samples.buffer);
assert.ok(wire[1].subarray(1).every(value=>value===0));
assert.deepEqual(new Uint8Array(samples.buffer),expected,'Muting must not modify the capture buffer');
socket.bufferedAmount=1_000_000_000;await sendAudio(samples.buffer);
assert.equal(wire.length,2);assert.equal(engine.stats.sent,2);assert.equal(engine.stats.tx_dropped,1);
socket.bufferedAmount=0;await sendAudio(samples.buffer);
assert.equal(wire.length,3);assert.ok(wire[2].subarray(1).every(value=>value===0));
engine.setMicrophoneMuted(false,{call_id:'wire-call',endpoint_id:'desk'});await sendAudio(samples.buffer);
assert.equal(tracks[0].enabled,true);assert.deepEqual(wire[3].subarray(1),expected);
engine._applyAudioDirection('recvonly');await sendAudio(samples.buffer);
assert.equal(wire.length,4);assert.equal(engine.stats.sent,4);assert.equal(engine.stats.tx_dropped,1);
const playback=worklets.find(value=>value.name==='voip-stack-playback-processor');
const received=Uint8Array.from(wire[0]).buffer;socket.onmessage({data:received});await publish();
assert.equal(engine.stats.received,1);assert.equal(playback.messages.length,1);
assert.equal(playback.messages[0].byteOffset,1);assert.deepEqual(new Uint8Array(playback.messages[0].buffer),wire[0]);
playback.port.onmessage({data:{type:'stats',buffered_frames:3,underruns:2,frames_drop:1}});
assert.equal(engine.stats.sent,4);assert.equal(engine.stats.received,1);assert.equal(engine.stats.tx_dropped,1);
assert.equal(engine.stats.buffered_frames,3);assert.equal(engine.stats.underruns,2);
engine._applyAudioDirection('sendonly');await flushAudioWorker();socket.onmessage({data:Uint8Array.from(wire[0]).buffer});await publish();
assert.equal(playback.messages.length,1);assert.equal(engine.stats.received,1);
await sendAudio(samples.buffer);assert.equal(wire.length,5);assert.equal(engine.stats.sent,5);
const snapshot=engine.stats;snapshot.sent=999;assert.equal(engine.stats.sent,5);
engine.releaseLocalMedia('wire-call','desk');await engine.close('test-complete');
assert.ok(contexts.every(value=>value.state==='closed'));assert.ok(tracks.every(value=>value.stops===1));
assert.equal(socket.readyState,3);assert.equal(engine.mediaCleanupPending,false);
console.log(JSON.stringify({stats:engine.stats,wire:wire.map(frame=>({bytes:frame.byteLength,
  marker:frame[0],nonzero:frame.subarray(1).some(value=>value!==0)})),
  closedContexts:contexts.length,stoppedTracks:tracks.length,socketClosed:socket.readyState===3}));
'''.replace("PLATFORM",json.dumps(AUDIO_PLATFORM.as_uri()))
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", f"const ENGINE={json.dumps(str(ENGINE))};\n" + script],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    (tmp_path / "audio-wire-stats.json").write_text(json.dumps(json.loads(completed.stdout), indent=2))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_phone_call_presentation_distinguishes_caller_application_and_incoming_offer():
    script = f"""
import assert from 'node:assert/strict';
import {{phoneCallPresentation,isPagingAutoAnswer}} from {json.dumps(CARD_MODEL.as_uri())};
for(const snapshot of [
  {{state:'ringing',direction:'outgoing',role:'caller',owner:'automation',can_answer:false}},
  {{state:'ringing',direction:'outgoing',can_answer:true}},
  {{state:'ringing',role:'caller'}},
  {{state:'early',direction:'outgoing'}},
]) {{
  assert.deepEqual(phoneCallPresentation(snapshot),{{incoming:false,outgoing:true,state:'remote_ringing'}});
  assert.equal(isPagingAutoAnswer({{...snapshot,announcement_id:'page',answer_mode:'auto',audio_direction:'recvonly'}}),false);
}}
assert.deepEqual(phoneCallPresentation({{state:'ringing',direction:'incoming',can_answer:false}}),
  {{incoming:false,outgoing:false,state:'connecting'}});
for(const snapshot of [{{state:'ringing',direction:'incoming',role:'callee',can_answer:true}},
  {{state:'early',direction:'incoming'}},{{state:'ringing'}}]) {{
  assert.equal(phoneCallPresentation(snapshot).incoming,true);
}}
assert.equal(phoneCallPresentation({{state:'in_call',direction:'incoming'}}).incoming,false);
assert.equal(phoneCallPresentation(null).state,'idle');
assert.equal(isPagingAutoAnswer({{state:'ringing',direction:'incoming',can_answer:true,
  announcement_id:'page',answer_mode:'auto',audio_direction:'recvonly'}}),true);
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_card_config_persists_only_device_selection() -> None:
    script = rf"""
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";

const {{ normaliseCardConfig }} = await import(
  pathToFileURL({json.dumps(str(CARD_MODEL))})
);
const legacy = normaliseCardConfig({{
  mode: "sip_account",
  endpoint_id: "default",
}});
assert.deepEqual(legacy.config, {{ mode: "sip_account" }});
assert.equal("legacyEndpointId" in legacy, false);

const current = normaliseCardConfig({{
  mode: "sip_account",
  endpoint_id: "stale",
  device_id: "device-casa",
}});
assert.deepEqual(current.config, {{
  mode: "sip_account",
  device_id: "device-casa",
}});
assert.equal("legacyEndpointId" in current, false);
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        cwd=ROOT,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_account_engine_runtime_ownership_and_permission_contracts() -> None:
    script = rf"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";

const mediaModel = await import(pathToFileURL({json.dumps(str(MEDIA_MODEL))}));
const {{installAudioWorkerPlatform,createAudioTransport,flushAudioWorker,socketForTransport}}=
  await import({json.dumps(AUDIO_PLATFORM.as_uri())});
const sessionModel = await import(pathToFileURL({json.dumps(str(SESSION_MODEL))}));
const cardModel = await import(pathToFileURL({json.dumps(str(CARD_MODEL))}));
const snapshotModule = await import(pathToFileURL({json.dumps(str(ENGINE.with_name("voip-stack-phone-snapshots.js")))}));
const contactsModule = await import(pathToFileURL({json.dumps(str(ENGINE.with_name("voip-stack-document-contacts.js")))}));

let source = fs.readFileSync({json.dumps(str(ENGINE))}, "utf8");
source = source.replace(
  /import\(`\.\/ringtone\.js[^`]+`\)/,
  "Promise.resolve({{ RINGTONE_REPEAT_MS: 4000, playVoipRingtone: () => {{}} }})",
).replace(
  /import\(`\.\/voip-stack-media-model\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__mediaModel)",
).replace(
  /import\(`\.\/voip-stack-session-model\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__sessionModel)",
).replace(
  /import\(`\.\/voip-stack-media-devices\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__deviceModel)",
).replace(
  /import\(`\.\/voip-stack-card-model\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__cardModel)",
).replace(
  /import\(`\.\/voip-stack-audio-session\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__audioSession)",
).replace(
  /import\(`\.\/voip-stack-audio-transport\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__audioTransport)",
).replace(
  /import\(`\.\/voip-stack-phone-snapshots\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__snapshotModule)",
).replace(
  /import\(`\.\/voip-stack-document-contacts\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__contactsModule)",
).replace(
  /import\(`\.\/voip-stack-phone-commands\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__commandModule)",
).replace("class VoipStackEngine", "export class VoipStackEngine");

const storage = new Map();
const session = new Map();
const context = vm.createContext({{
  __mediaModel: mediaModel,
  __sessionModel: sessionModel,
  __cardModel: cardModel,
  __snapshotModule: snapshotModule,
  __contactsModule: contactsModule,
  __deviceModel: {{
    exactDeviceConstraint(base, deviceId) {{
      return deviceId ? {{ ...base, deviceId: {{ exact: deviceId }} }} : base;
    }},
    BrowserMediaDevices: class BrowserMediaDevices extends EventTarget {{
      constructor() {{
        super();
        this.selected = {{ audioinput: "", audiooutput: "", videoinput: "" }};
        this.active = {{ audioinput: "", audiooutput: "", videoinput: "" }};
      }}
      get state() {{
        return {{
          devices: {{ audioinput: [], audiooutput: [], videoinput: [] }},
          selected: {{ ...this.selected }}, active: {{ ...this.active }},
        }};
      }}
      cameraSendEnabled() {{ return this.cameraSend === true; }}
      setCameraSendEnabled(value) {{ this.cameraSend = value === true; }}
      preference(kind) {{ return this.selected[kind] || ""; }}
      setActive(kind, value) {{ this.active[kind] = value || ""; }}
      commit(kind, value, settings = {{}}) {{
        this.selected[kind] = value || "";
        this.active[kind] = settings.deviceId || value || "";
      }}
      async refresh() {{ return this.state; }}
    }},
  }},
  EventTarget,
  Event,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  console,
  URL,
  encodeURIComponent,
  localStorage: {{
    getItem(key) {{ return storage.get(key) || null; }},
    setItem(key, value) {{ storage.set(key, String(value)); }},
  }},
  sessionStorage: {{
    getItem(key) {{ return session.get(key) || null; }},
    setItem(key, value) {{ session.set(key, String(value)); }},
    removeItem(key) {{ session.delete(key); }},
  }},
  navigator: {{}},
  AudioWorkletNode: class AudioWorkletNode {{}},
  window: {{
    location: {{ protocol: "https:", host: "ha.example" }},
    isSecureContext: true,
    AudioContext: class AudioContext {{}},
    addEventListener() {{}},
    setInterval,
    clearInterval,
    setTimeout,
    clearTimeout,
  }},
  WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
}});
const audioSource = fs.readFileSync({json.dumps(str(AUDIO_SESSION))}, "utf8").replace(
  /import\(`\.\/voip-stack-media-devices\.js[^`]+`\)/,
  "Promise.resolve(globalThis.__deviceModel)",
);
const audioModule = new vm.SourceTextModule(audioSource, {{ context }});
await audioModule.link(() => {{ throw new Error("unexpected audio import"); }});
await audioModule.evaluate();
context.__audioSession = audioModule.namespace;
installAudioWorkerPlatform(context);
const transportSource=fs.readFileSync({json.dumps(str(AUDIO_TRANSPORT))},"utf8");
const transportModule=new vm.SourceTextModule(transportSource,{{context,
  initializeImportMeta(meta){{meta.url=pathToFileURL({json.dumps(str(AUDIO_TRANSPORT))}).href;}},
}});
await transportModule.link(()=>{{throw new Error("unexpected transport import");}});
await transportModule.evaluate();context.__audioTransport=transportModule.namespace;
const commandSource = fs.readFileSync({json.dumps(str(ENGINE.with_name("voip-stack-phone-commands.js")))}, "utf8")
  .replace(/import\(`\.\/voip-stack-card-model\.js[^`]+`\)/, "Promise.resolve(globalThis.__cardModel)")
  .replace(/import\(`\.\/voip-stack-audio-session\.js[^`]+`\)/, "Promise.resolve(globalThis.__audioSession)");
const commandModule = new vm.SourceTextModule(commandSource, {{ context }});
await commandModule.link(() => {{ throw new Error("unexpected command import"); }});
await commandModule.evaluate();
context.__commandModule = commandModule.namespace;
const module = new vm.SourceTextModule(source, {{ context }});
await module.link(() => {{ throw new Error("unexpected import"); }});
await module.evaluate();
const Engine = module.namespace.VoipStackEngine;

// Terminal control recovers only transport failures and preserves exact-call scope.
for (const mode of ["retry", "already-ended", "new-call", "offline", "denied"]) {{
  const control = new Engine();
  control.retainLocalMedia("control-A", "control-endpoint");
  control._callId = "control-A";
  control._endpointId = "control-endpoint";
  control._state = "IN_CALL";
  let sends = 0, reconnects = 0, trackStops = 0;
  control._audioSession.mediaStream = {{ getTracks: () => [{{ stop() {{ trackStops++; }} }}] }};
  const listeners = new Map();
  const connection = {{
    addEventListener(name, callback) {{ listeners.set(name, callback); }},
    removeEventListener(name) {{ listeners.delete(name); }},
    reconnect(force) {{
      assert.equal(force, true); reconnects++;
      if (mode === "offline") throw new Error("network unavailable");
      if (mode === "new-call") {{
        control.retainLocalMedia("control-B", "control-endpoint");
        control._callId = "control-B";
      }}
      queueMicrotask(() => listeners.get("ready")?.());
    }},
  }};
  control._hass = {{
    connection,
    async callService(domain, service, data) {{
      assert.equal(domain, "voip_stack"); assert.equal(service, "hangup");
      assert.equal(data.call_id, "control-A");
      assert.equal("endpoint_id" in data, false);
      sends++;
      if (mode === "denied") throw new Error("service denied");
      if (sends === 1) throw Object.assign(new Error("stalled"), {{ code: "voip_control_timeout" }});
    }},
    async callWS() {{
      return {{ endpoint_id: "control-endpoint", device_id: "control-device",
        call_id: mode === "new-call" ? "control-B" : "control-A",
        state: mode === "already-ended" ? "idle" : "in_call" }};
    }},
  }};
  const operation = control.terminateAccountCall("hangup", {{
    call_id: "control-A", endpoint_id: "control-endpoint", device_id: "control-device",
  }});
  if (mode === "denied" || mode === "offline") {{
    await assert.rejects(operation, mode === "denied" ? /service denied/ : /closed locally/);
  }} else await operation;
  assert.equal(sends, mode === "retry" ? 2 : 1);
  assert.equal(reconnects, mode === "denied" ? 0 : 1);
  assert.equal(trackStops, mode === "denied" || mode === "new-call" ? 0 : 1);
  assert.equal(control._phoneCommands.terminating("control-endpoint", "control-A"), false);
  assert.equal(listeners.size, 0);
  if (mode === "new-call") assert.equal(control.localMediaCallIdFor("control-endpoint"), "control-B");
  else assert.equal(control.hasLocalMedia("control-A", "control-endpoint"), mode === "denied");
  // Those assertions retain valid denied/successor media. End this fixture's
  // own lifetime before another account uses the shared sessionStorage host.
  await control.close("control-fixture-complete");
  control.releaseLocalMedia("", "control-endpoint");
  assert.equal(trackStops, 1);
}}

// Browser media capability is checked before SIP Answer or Call. Missing
// getUserMedia must fail here, not after a remote dialog has received 200 OK.
const presentation = new Engine();
const cardOwner = {{ isConnected: true }};
const popupOwner = {{ isConnected: true }};
assert.equal(presentation.claimAccountController(cardOwner, "device:default"), true);
assert.equal(presentation.claimAccountController(popupOwner, "device:default"), false);
assert.equal(presentation.activateAccountController(popupOwner, "device:default", "default"), true);
presentation.retainLocalMedia("popup-call", "default");
assert.equal(presentation.claimAccountController(cardOwner, "device:default"), false);
assert.equal(presentation.activateAccountController(cardOwner, "device:default", "default"), false);
presentation.releaseLocalMedia("popup-call", "default");
assert.equal(presentation.activateAccountController(cardOwner, "device:default", "default"), true);
presentation.retainLocalMedia("card-call", "default");
assert.equal(presentation.activateAccountController(popupOwner, "device:default", "default"), false);
presentation.releaseLocalMedia("card-call", "default");

const audioPreflight = new Engine();
await assert.rejects(
  audioPreflight.prepareAudioCall(),
  /Microphone access is unavailable/,
);
const noMicrophone = Object.assign(new Error("Requested device not found"), {{name: "NotFoundError"}});
context.navigator.mediaDevices = {{getUserMedia: async () => {{ throw noMicrophone; }} }};
await assert.rejects(audioPreflight.prepareAudioCall(), error =>
  error.cause === noMicrophone && error.message === "The browser did not provide a microphone track.");
assert.equal(audioPreflight._audioSession.prepared, null);
let audioTrackStops = 0;
const preparationOrder=[];
context.navigator.mediaDevices = {{
  getUserMedia: async () => {{
    preparationOrder.push("input");
    const track = {{ stop() {{ audioTrackStops++; }} }};
    return {{
      getAudioTracks() {{ return [track]; }},
      getTracks() {{ return [track]; }},
    }};
  }},
}};
let outputStarted;
let inputProcessed;
let outputTime = 0;
let readinessChecks = 0;
let contextCloses = 0;
class PreparedReadinessNode {{
  constructor(_context, name) {{
    assert.equal(name, "voip-stack-audio-ready");
    this.port = {{onmessage: null, postMessage(value) {{if(value.type === "check") readinessChecks++;}}}};
    inputProcessed = () => this.port.onmessage?.({{data: {{type: "ready"}}}});
  }}
  connect(node) {{return node;}}
  disconnect() {{}}
}}
class PreparedContext {{
  constructor() {{
    this.audioWorklet = {{ addModule: async () => {{}} }};
    preparationOrder.push("output");
    this.state = "running"; this.sampleRate = 48000; this.destination = {{}};
    this.currentTime = 0;
  }}
  getOutputTimestamp() {{return {{contextTime:outputTime,performanceTime:outputTime}};}}
  async resume() {{}}
  createMediaStreamSource() {{ return {{ connect(node) {{ return node; }}, disconnect() {{}} }}; }}
  createGain() {{ return {{ gain: {{value: 1}}, connect(node) {{return node;}}, disconnect() {{}} }}; }}
  createBuffer() {{return {{}};}}
  createBufferSource() {{
    const source = {{connect() {{}}, disconnect() {{}}, stop() {{}}, start() {{ outputStarted=()=>source.onended(); }} }};
    return source;
  }}
  async close() {{contextCloses++; this.state="closed";}}
}}
context.window.AudioContext = PreparedContext;
context.AudioWorkletNode = PreparedReadinessNode;
const intentToken = {{}};
audioPreflight._localMediaResources.clear();
assert.equal(audioPreflight.tryAcquireMediaIntent("kitchen", intentToken),true);
let prepared = false;
const preparing = audioPreflight.prepareAudioCall().then(()=>{{prepared=true;}});
for(let i=0;i<30;i++) await Promise.resolve();
assert.equal(prepared, false, "A running context must not admit SIP before the actual input graph processes");
assert.equal(typeof outputStarted, "undefined", "BufferSource ended is not actual worklet readiness");
assert.equal(typeof inputProcessed, "function");
inputProcessed();
for(let i=0;i<30;i++) await Promise.resolve();
assert.equal(prepared,false,"First worklet process can belong to prerender before device output starts");
assert.equal(readinessChecks,1,"Recheck on a subsequent render callback without a timer");
outputTime=1;inputProcessed();await preparing;
assert.equal(audioTrackStops, 0, "Retain the initialized microphone for the call");
assert.equal(audioPreflight._audioSession.prepared.ready, true);
assert.deepEqual(preparationOrder,["input","output"]);
await audioPreflight.close("switch", true, true);
assert.equal(audioPreflight._audioSession.prepared.ready, true, "Opening media must preserve prepared devices");
audioPreflight.retainLocalMedia("new-call", "kitchen");
audioPreflight.releaseMediaIntent(intentToken);
assert.equal(audioTrackStops, 0, "Keep audio ready while the destination rings");
audioPreflight.releaseLocalMedia("new-call", "kitchen");
for(let i=0;i<30;i++) await Promise.resolve();
assert.equal(audioTrackStops, 1, "Release prepared capture when an unanswered call ends");
assert.equal(contextCloses, 1);
const cancelToken={{}};
audioPreflight.tryAcquireMediaIntent("kitchen",cancelToken);
const cancelPrepare=audioPreflight.prepareAudioCall();
for(let i=0;i<30;i++) await Promise.resolve();
audioPreflight.releaseMediaIntent(cancelToken);
await assert.rejects(cancelPrepare,/cancelled|superseded/i);
assert.equal(audioTrackStops,2);
assert.equal(audioPreflight._audioSession.prepared,null);
const originalInput=context.navigator.mediaDevices.getUserMedia;
let grantInput;
context.navigator.mediaDevices.getUserMedia=()=>new Promise(resolve=>{{grantInput=resolve;}});
const lateToken={{}};audioPreflight.tryAcquireMediaIntent("kitchen",lateToken);
const latePreparation=audioPreflight.prepareAudioCall();
for(let i=0;i<30;i++) await Promise.resolve();
audioPreflight.releaseMediaIntent(lateToken);
let lateStops=0;
grantInput({{getAudioTracks:()=>[{{}}],getTracks:()=>[{{stop(){{lateStops++;}}}}]}});
await assert.rejects(latePreparation,/cancelled/i);
assert.equal(lateStops,1,"A late microphone grant must be released after cancellation");
assert.equal(audioPreflight._audioSession.prepared,null);
context.navigator.mediaDevices.getUserMedia=originalInput;
const playbackOnlyPrepare = audioPreflight.prepareAudioCall({{needsMicrophone:false}});
for(let i=0;i<30;i++) await Promise.resolve();
assert.equal(audioPreflight._audioSession.prepared.mediaStream,null,"Playback-only preparation must not acquire a microphone");
inputProcessed();await playbackOnlyPrepare;
await audioPreflight._discardPreparedAudio();
const outputTimestamp = PreparedContext.prototype.getOutputTimestamp;
delete PreparedContext.prototype.getOutputTimestamp;
let fallbackPrepared=false;
const fallbackPrepare=audioPreflight.prepareAudioCall({{needsMicrophone:false}}).then(()=>{{fallbackPrepared=true;}});
for(let i=0;i<30;i++) await Promise.resolve();
audioPreflight._audioSession.prepared.audioContext.currentTime=1;
inputProcessed();
for(let i=0;i<30;i++) await Promise.resolve();
assert.equal(fallbackPrepared,false,"Without output timestamps, require advancement after the first round-trip");
audioPreflight._audioSession.prepared.audioContext.currentTime=2;
inputProcessed();await fallbackPrepare;
await audioPreflight._discardPreparedAudio();
PreparedContext.prototype.getOutputTimestamp=outputTimestamp;


// sessionStorage is only a reload/handoff hint. A backend snapshot is
// authoritative and must prune a claim whose call already ended, while a
// genuinely active call on another logical phone must continue to block the
// single browser media pipeline.
const staleClaim = new Engine();
staleClaim.retainLocalMedia("ended-test-call", "test");
let claimedSnapshot = {{
  endpoint_id: "test",
  call_id: "ended-test-call",
  state: "in_call",
  can_attach_media: true,
  media_owner: "self",
}};
staleClaim._hass = {{
  callWS: async () => claimedSnapshot,
}};
await staleClaim.reconcileLocalMedia();
assert.equal(
  staleClaim.hasLocalMediaForOtherEndpoint("default"),
  true,
);
claimedSnapshot = {{
  endpoint_id: "test",
  call_id: "ended-test-call",
  state: "idle",
}};
await staleClaim.reconcileLocalMedia();
assert.equal(staleClaim.localMediaCallIdFor("test"), "");
assert.equal(
  staleClaim.hasLocalMediaForOtherEndpoint("default"),
  false,
);
assert.equal(session.has("voip_stack_media_resume_hints_v1"), false);

// A terminal event requests current server facts even with no mounted card.
// The raw event itself cannot clear a local resource reservation.
staleClaim.retainLocalMedia("cancelled-test-call", "test");
claimedSnapshot = {{endpoint_id: "test", call_id: "cancelled-test-call", state: "cancelled"}};
staleClaim._onBusEvent({{
  data: {{
    type: "ended",
    state: "cancelled",
    call_id: "cancelled-test-call",
    endpoint_id: "test",
    scope: "session",
  }},
}});
assert.equal(staleClaim.localMediaCallIdFor("test"), "cancelled-test-call");
await new Promise(resolve => setImmediate(resolve));
assert.equal(staleClaim.localMediaCallIdFor("test"), "");

// The shared activity feed exists only for consumers or an owned conversation.
const lazyEngine = new Engine();
lazyEngine._localMediaResources.clear();
lazyEngine._mediaResumeHints.clear();
let busRequests = 0, busStops = 0;
const lazyConnection = {{subscribeMessage: async () => {{
  busRequests++;
  return () => busStops++;
}}}};
lazyEngine._busConnection = lazyConnection;
lazyEngine._ensureBusSubscriptions(lazyConnection);
assert.equal(busRequests, 0);
const stopOne = lazyEngine.subscribeCallEvents(() => {{}});
const stopTwo = lazyEngine.subscribeCallEvents(() => {{}});
await new Promise(resolve => setImmediate(resolve));
assert.equal(busRequests, 1);
stopOne();
assert.equal(busStops, 0);
stopTwo();
assert.equal(busStops, 1);
const stopPending = lazyEngine.subscribeCallEvents(() => {{}});
stopPending();
await new Promise(resolve => setImmediate(resolve));
assert.equal(busStops, 2);

// Activity replay shares the ordered monitor and never terminates local media.
const activityEngine = new Engine();
activityEngine.retainLocalMedia("active-call", "test");
let activityDelivery;
activityEngine.configure({{connection: {{async subscribeMessage(callback, request) {{
  if (request.type === "voip_stack/subscribe_phone_states") activityDelivery = callback;
  return () => {{}};
}}}}}});
const retainActivity = activityEngine.subscribePhoneStates(() => {{}});
await new Promise(resolve => setImmediate(resolve));
activityDelivery({{kind: "snapshot", revision: 1, phones: [],
  activity: {{parked: ["701"], phones: []}}}});
const activityEvents = [];
const stopActivity = activityEngine.subscribePhoneStates((_event, projection) => activityEvents.push(projection));
assert.equal(activityEvents.at(-1).activity.parked[0], "701");
activityDelivery({{kind: "delta", revision: 2, phones: [], removed: [],
  activity: {{parked: [], phones: []}}}});
assert.equal(activityEvents.at(-1).activity.parked.length, 0);
activityEngine._onBusEvent({{event_type: "voip_stack.activity", data: {{parked: ["old-slot"], phones: []}}}});
assert.equal(activityEvents.at(-1), activityEngine.phoneStateSnapshot());
assert.equal(activityEvents.at(-1).activity.parked.length, 0);
assert.equal(activityEngine.localMediaCallIdFor("test"), "active-call");
stopActivity();
retainActivity();
activityEngine.releaseLocalMedia("active-call", "test");

// The authenticated media socket owns the active call's camera authorization.
// Repeated phone preference snapshots cannot override a per-call answer choice;
// accepted camera changes arrive on that media socket as committed updates.
const liveVideoPreference = new Engine();
liveVideoPreference._callId = "live-video-call";
liveVideoPreference._endpointId = "kitchen";
const cameraSelections = [];
liveVideoPreference._video = {{
  active: true,
  callId: "live-video-call",
  endpointId: "kitchen",
  cameraEnabled: true,
  setCameraEnabled: async (enabled, endpointId) => {{
    cameraSelections.push([enabled, endpointId]);
  }},
}};
await liveVideoPreference._ensureVideo({{
  video_active: true,
  call_id: "live-video-call",
  endpoint_id: "kitchen",
  send_video: true,
}});
await liveVideoPreference._ensureVideo({{
  video_active: true,
  call_id: "live-video-call",
  endpoint_id: "kitchen",
  send_video: false,
}});
assert.deepEqual(cameraSelections, []);
assert.equal(liveVideoPreference.videoCameraEnabledFor("kitchen", "live-video-call"), true);
assert.equal(liveVideoPreference.videoCameraEnabledFor("other", "live-video-call"), null);
assert.equal(liveVideoPreference.videoCameraEnabledFor("kitchen", "other-call"), null);

// Media ownership identity survives a reload of the originating browsing
// context and is part of the Home Assistant signed path. The backend rejects
// every other client ID, including observers racing before the first socket.
const signedPaths = [];
const signingHass = {{
  callWS: async (msg) => {{ signedPaths.push(msg.path); return {{ path: msg.path }}; }},
}};
context.performance = {{ getEntriesByType: () => [{{type:"reload"}}] }};
session.set("voip_stack_media_client_id", "media2-copied-session-token-1234");
context.__voipStackMediaClientId = undefined;
const signedA = new Engine();
signedA.configure(signingHass);
await signedA._wsUrl("device", "signed-call", "phone");
context.__voipStackMediaClientId = undefined;
const signedB = new Engine();
signedB.configure(signingHass);
await signedB._wsUrl("device", "signed-call", "phone");
assert.ok(signedA._mediaClientId.length >= 16);
assert.equal(signedA._mediaClientId, signedB._mediaClientId);
assert.equal(signedA._mediaClientId, "media2-copied-session-token-1234");
assert.equal(
  new URL(`https://ha.example${{signedPaths[0]}}`).searchParams.get("client_id"),
  signedA._mediaClientId,
);
assert.equal(
  new URL(`https://ha.example${{signedPaths[0]}}`).searchParams.get("endpoint_id"),
  "phone",
);
await signedA._wsUrl("kitchen-device", "kitchen-call", "kitchen");
assert.equal(
  new URL(`https://ha.example${{signedPaths.at(-1)}}`).searchParams.get("endpoint_id"),
  "kitchen",
);

// Snapshot replay and delivery are isolated by explicit endpoint identity.
const isolated = new Engine();
const defaultStates = [];
const kitchenStates = [];
const kitchenDeviceStates = [];
isolated.subscribeAccountState((state) => defaultStates.push(state.call_id), {{ endpoint_id: "default" }});
isolated.subscribeAccountState((state) => kitchenStates.push(state.call_id), {{ endpoint_id: "kitchen" }});
isolated.subscribeAccountState(
  (state) => kitchenDeviceStates.push(state.call_id),
  {{ device_id: "kitchen-device" }},
);
const kitchenSnapshot = {{
  endpoint_id: "kitchen",
  device_id: "kitchen-device",
  call_id: "K",
  state: "ringing",
}};
isolated._onAccountState(kitchenSnapshot, {{ endpoint_id: "kitchen" }});
isolated._onAccountState(kitchenSnapshot, {{ device_id: "kitchen-device" }});
isolated._onAccountState({{ call_id: "D", state: "ringing" }}, {{ endpoint_id: "default" }});
assert.deepEqual(kitchenStates, ["K"]);
assert.deepEqual(kitchenDeviceStates, ["K"]);
assert.deepEqual(defaultStates, []);

// A reconnect receives a new authoritative snapshot from its subscription.
// No independent GET may race that snapshot or multiply across card views.
{{
  const observers = [new Engine(), new Engine()];
  const state = {{endpoint_id:"browser:casa",device_id:"device-casa",call_id:"user-call-A",
    state:"in_call",sequence:10,revision:12,send_video:true}};
  const seen = [[], []];
  const connections = observers.map((observer,index) => {{
    const listeners = new Map();
    const connection = {{
      requests:0,activeSubscriptions:0,holdAck:false,
      addEventListener(name,callback){{listeners.set(name,callback);}},
      removeEventListener(name){{listeners.delete(name);}},
      subscribeMessage: (callback,request) => {{
        if(request.type==='voip_stack/subscribe_browser_terminal'){{
          queueMicrotask(()=>callback({{endpoint_id:request.device_id==='other-device'?'browser:other':'browser:casa',renew_after:60}}));
          return Promise.resolve(()=>{{}});
        }}
        if(request.type!=='voip_stack/subscribe_account_state')return Promise.resolve(()=>{{}});
        connection.requests++;connection.activeSubscriptions++;
        connection.accountCallback=callback;
        const snapshot=request.device_id==='other-device'
          ? {{endpoint_id:"browser:other",device_id:"other-device",state:"idle",call_id:""}} : {{...state}};
        const acknowledge=()=>{{queueMicrotask(()=>callback(snapshot));return()=>{{connection.activeSubscriptions--;}};}};
        return connection.holdAck ? new Promise(resolve=>{{connection.finishAck=()=>resolve(acknowledge());}})
          : Promise.resolve(acknowledge());
      }},
    }};
    observer.configure({{connection,callWS:async()=>{{throw Error('Unexpected bootstrap GET');}}}});
    const release=observer.subscribeAccountState(value=>seen[index].push(value),{{device_id:"device-casa"}});
    return {{connection,listeners,release}};
  }});
  await new Promise(resolve=>setImmediate(resolve));
  connections[1].listeners.get("disconnected")();
  Object.assign(state,{{state:"idle",sequence:11,revision:13,terminal_reason:"local_hangup"}});
  connections[0].connection.accountCallback({{...state}});
  assert.equal(seen[1].at(-1).state,"in_call");
  connections[1].listeners.get("ready")();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(seen[1].at(-1).state,"idle","missed hangup is recovered without F5");
  connections[1].connection.holdAck=true;
  connections[1].listeners.get("ready")();
  await new Promise(resolve=>setImmediate(resolve));
  const requests=connections[1].connection.requests;
  connections[1].listeners.get("ready")();
  assert.equal(connections[1].connection.requests,requests,'one pending subscription per account');
  connections[1].connection.finishAck();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(connections[1].connection.activeSubscriptions,1);
  connections[1].connection.accountCallback({{...state,state:"in_call",call_id:"new-call-B",sequence:1,revision:1}});
  const oldCallback=connections[1].connection.accountCallback;
  connections[1].release();
  const seenCount=seen[1].length;
  connections[1].connection.holdAck=false;
  const otherSeen=[];
  const releaseOther=observers[1].subscribeAccountState(value=>otherSeen.push(value),{{device_id:"other-device"}});
  await new Promise(resolve=>setImmediate(resolve));
  oldCallback({{...state,state:"in_call"}});
  assert.equal(seen[1].length,seenCount,'retired callback cannot reach a new account');
  assert.equal(otherSeen.length,1);assert.equal(otherSeen[0].device_id,"other-device");
  releaseOther();connections[0].release();
  assert.equal(connections[1].connection.activeSubscriptions,2,
    'The document keeps both selected account streams after views unmount');
  for(const observer of observers){{
    observer._documentContacts.dispose();
    observer._releaseUnusedAccountScopes();
  }}
  assert.equal(connections[1].connection.activeSubscriptions,0);
}}

// Browser media claims and UI controllers are endpoint-local. Two logical
// phones can therefore coexist without one endpoint releasing the other.
isolated.retainLocalMedia("call-default", "default");
isolated.retainLocalMedia("call-kitchen", "kitchen");
isolated.releaseLocalMedia("call-default", "default");
assert.equal(isolated.hasLocalMedia("call-default", "default"), false);
assert.equal(isolated.hasLocalMedia("call-kitchen", "kitchen"), true);
const controllerDefault = {{ isConnected: true }};
const controllerKitchen = {{ isConnected: true }};
assert.equal(isolated.claimAccountController(controllerDefault, "default"), true);
assert.equal(isolated.claimAccountController(controllerKitchen, "kitchen"), true);

// Register the in-flight media attach before its body starts. Engine state
// listeners can synchronously re-enter resumeSession() while _connect() tears
// down an older pipeline; the re-entrant call must join the same promise, not
// start a second setup that supersedes and hangs up the call.
const atomicAttach = new Engine();
let attachRuns = 0;
let reentrantAttach = null;
const attachPayload = {{
  state: "in_call",
  call_id: "local-room-call",
  endpoint_id: "kitchen",
}};
atomicAttach._resumeSessionLocked = async function(deviceInfo, deviceId, payload) {{
  attachRuns++;
  reentrantAttach = this.resumeSession(deviceInfo, deviceId, payload);
  await Promise.resolve();
}};
const initialAttach = atomicAttach.resumeSession(
  {{ endpoint_id: "kitchen", audio_mode: "full_duplex" }},
  "kitchen-device",
  attachPayload,
);
await initialAttach;
await reentrantAttach;
assert.equal(attachRuns, 1);

// HA may publish a canonical device ID shortly after the initial answer. The
// endpoint and Call-ID still identify the same media leg, so metadata churn
// must neither supersede an in-flight attach nor reconnect a healthy socket.
const stableMetadata = new Engine();
stableMetadata._state = "IN_CALL";
stableMetadata._endpointId = "kitchen";
stableMetadata._deviceId = "fallback-device";
stableMetadata._callId = "stable-call";
stableMetadata._audioSession.ready = true;
stableMetadata._ws = {{ readyState: context.WebSocket.OPEN }};
let metadataReconnects = 0;
stableMetadata._setupAudioOrAbort = async () => {{ metadataReconnects++; return true; }};
await stableMetadata.resumeSession(
  {{ endpoint_id: "kitchen" }},
  "canonical-device",
  {{ state: "in_call", endpoint_id: "kitchen", call_id: "stable-call" }},
);
assert.equal(metadataReconnects, 0);
assert.equal(stableMetadata._callId, "stable-call");

// A brand-new page has no sessionStorage claim, but an authoritative in-call
// snapshot may recover that exact endpoint once. A newer call on the same
// logical phone replaces a stale, unattached claim instead of becoming a
// permanent spectator.
const recovered = new Engine();
assert.equal(recovered.hasLocalMedia("fresh-call", "kitchen"), false);
assert.equal(recovered.tryRetainAuthorizedMedia("fresh-call", "kitchen"), false,
  "An account observer cannot manufacture a media claim");
recovered.rememberAccountState({{endpoint_id:"kitchen",call_id:"fresh-call",state:"in_call",
  media_owner:"self",can_attach_media:true}});
assert.equal(recovered.tryRetainAuthorizedMedia("fresh-call", "kitchen"), true);
assert.equal(recovered.hasLocalMedia("fresh-call", "kitchen"), true);
recovered.rememberAccountState({{endpoint_id:"kitchen",call_id:"replacement-call",state:"in_call",
  media_owner:"self",can_attach_media:true}});
assert.equal(recovered.tryRetainAuthorizedMedia("replacement-call", "kitchen"), true);
assert.equal(recovered.hasLocalMedia("fresh-call", "kitchen"), false);
assert.equal(recovered.hasLocalMedia("replacement-call", "kitchen"), true);

// A permanently removed endpoint is surfaced once as unavailable and is not
// retried forever by the global subscription timer.
const missing = new Engine();
const missingStates = [];
missing.subscribeAccountState(
  (state) => missingStates.push(state),
  {{ endpoint_id: "removed-phone" }},
);
const missingRecord = missing._accountScopeSubscriptions.get("endpoint:removed-phone");
let missingSubscribeAttempts = 0;
let missingRetrySchedules = 0;
const missingConnection = {{
  subscribeMessage: async () => {{
    missingSubscribeAttempts++;
    const error = new Error("Unknown phone endpoint");
    error.code = "unknown_endpoint";
    throw error;
  }},
}};
missing._busConnection = missingConnection;
missing._scheduleBusSubscriptionRetry = () => {{ missingRetrySchedules++; }};
missing._ensureAccountScopeSubscription(missingConnection, missingRecord);
await new Promise((resolve) => setTimeout(resolve, 0));
assert.equal(missingRecord.invalid, true);
assert.equal(missingSubscribeAttempts, 1);
assert.equal(missingRetrySchedules, 0);
assert.equal(missingStates.at(-1).state, "unavailable");
assert.equal(missingStates.at(-1).subscription_error, "unknown_endpoint");
assert.equal(missingStates.at(-1).kind, "closed");
assert.equal(missingStates.at(-1).terminal_reason, undefined, "An unknown account revokes the view, not a Call");

// Revoking a view retracts cached caller data and never hangs up another owner.
const revoked = new Engine();
const revokedStates = [];
const keepStates = [];
const callbacks = new Map();
let detached = 0;
const revocationConnection = {{ subscribeMessage: async (cb, request) => {{
  callbacks.set(request.endpoint_id, cb);
  return () => {{ detached++; }};
}} }};
revoked._busConnection = revocationConnection;
revoked.subscribeAccountState(state => revokedStates.push(state), {{ endpoint_id: "private" }});
revoked.subscribeAccountState(state => keepStates.push(state), {{ endpoint_id: "other" }});
await new Promise(resolve => setTimeout(resolve, 0));
callbacks.get("private")({{ endpoint_id: "private", device_id: "private-device", state: "ringing",
  call_id: "secret-call", caller: "secret-number", generation: 99 }});
callbacks.get("other")({{ endpoint_id: "other", state: "in_call", call_id: "unrelated-call" }});
let completePrivateRead;
revoked._hass = {{ callWS: () => new Promise(resolve => {{ completePrivateRead = resolve; }}) }};
const pendingPrivateRead = revoked.readPhoneState({{kind:"sip_account",endpoint_id:"private",device_id:"private-device"}});
const privateReadOutcome = pendingPrivateRead.then(() => "accepted", () => "superseded");
let revokedSocketCloses = 0;
revoked.retainLocalMedia("secret-call", "private", 99);
revoked._callId = "secret-call"; revoked._endpointId = "private"; revoked._callGeneration = 99;
revoked._state = "ACTIVE";
revoked._ws = {{readyState: context.WebSocket.OPEN, close() {{revokedSocketCloses++;}}}};
revoked._hass.callService = () => assert.fail("Revocation does not authorize a PBX terminal command");
callbacks.get("private")({{ kind: "closed", reason: "permissions_revoked", endpoint_id: "private" }});
completePrivateRead({{endpoint_id:"private",device_id:"private-device",state:"ringing",call_id:"secret-call",caller:"secret-number"}});
assert.equal(await privateReadOutcome, "superseded");
await revoked._waitForMediaCleanup();
assert.equal(revokedSocketCloses, 1, "Read revocation retires only this document's physical socket");
assert.equal(revoked.localMediaCallIdFor("private"), "");
assert.equal(detached, 1);
assert.equal(revokedStates.at(-1).state, "unavailable");
assert.equal(revokedStates.at(-1).can_control, false);
assert.equal(revokedStates.at(-1).call_id, undefined);
assert.equal(revokedStates.at(-1).caller, undefined);
assert.equal(revoked._snapshotStore.endpoint("private").caller, undefined);
assert.equal(keepStates.at(-1).call_id, "unrelated-call");
callbacks.get("private")({{ endpoint_id: "private", state: "ringing", call_id: "late" }});
assert.equal(revokedStates.at(-1).call_id, undefined);

// Camera preflight ignores the Permissions API state: it opens the camera once,
// then releases that one temporary stream.
let mediaRequests = 0;
let stopped = 0;
context.navigator.permissions = {{ query: async () => ({{ state: "prompt" }}) }};
context.navigator.mediaDevices = {{
  getUserMedia: async () => {{
    mediaRequests++;
    const track = {{ stop() {{ stopped++; }} }};
    return {{ getVideoTracks() {{ return [track]; }}, getTracks() {{ return [track]; }} }};
  }},
}};
const permission = new Engine();
assert.equal(await permission.prepareVideoCameraPermission(), true);
assert.equal(mediaRequests, 1);
assert.equal(stopped, 1);

// The microphone check also releases its stream straight away.
// prepareAudioCall would keep the microphone open for the next call.
let microphoneStopped = 0;
const savedMediaDevices = context.navigator.mediaDevices;
context.navigator.mediaDevices = {{
  getUserMedia: async ({{ audio }}) => {{
    assert.ok(audio);
    const track = {{ stop() {{ microphoneStopped++; }} }};
    return {{ getAudioTracks() {{ return [track]; }}, getTracks() {{ return [track]; }} }};
  }},
}};
const microphone = new Engine();
microphone.prepareAudioCall = async () => {{ throw new Error("must not prepare a call"); }};
context.navigator.permissions = {{ query: async () => ({{ state: "prompt" }}) }};
assert.equal((await microphone.checkAutoAnswerMedia("audio")).ready, true);
assert.equal(microphoneStopped, 1);
assert.equal(microphone._audioSession.prepared, null);
// A refused microphone returns false rather than throwing, because the probe
// does not catch errors from it.
context.navigator.mediaDevices = {{
  getUserMedia: async () => {{ throw new Error("Permission denied"); }},
}};
assert.equal(await new Engine().prepareMicrophonePermission(), false);
context.navigator.mediaDevices = savedMediaDevices;

// A granted Permissions API state is trusted without opening media.
const autoAnswer = new Engine();
let audioAttempts = 0;
autoAnswer.prepareMicrophonePermission = async () => {{
  audioAttempts++;
  return true;
}};
context.navigator.permissions = {{ query: async () => ({{ state: "granted" }}) }};
assert.equal((await autoAnswer.checkAutoAnswerMedia("audio")).ready, true);
assert.equal(audioAttempts, 0);

// WebViews report "prompt" or "denied" while the native app grants access, so
// every other state is settled by one real acquisition shared by all cards on
// the page.
for (const state of ["prompt", "denied"]) {{
  const webview = new Engine();
  let attempts = 0;
  webview.prepareMicrophonePermission = async () => {{ attempts++; return true; }};
  context.navigator.permissions = {{ query: async () => ({{ state }}) }};
  const [first, second] = await Promise.all([
    webview.checkAutoAnswerMedia("audio"),
    webview.checkAutoAnswerMedia("audio"),
  ]);
  assert.equal(first.ready, true);
  assert.equal(second.ready, true);
  assert.equal((await webview.checkAutoAnswerMedia("audio")).ready, true);
  assert.equal(attempts, 1);
  assert.equal(webview.autoAnswerMediaResult("audio").ready, true);
}}
// The camera check is shared the same way, so the camera opens only once.
mediaRequests = 0;
stopped = 0;
const cameraCheck = new Engine();
assert.equal((await cameraCheck.checkAutoAnswerMedia("video")).ready, true);
assert.equal((await cameraCheck.checkAutoAnswerMedia("video")).ready, true);
assert.equal(mediaRequests, 1);
assert.equal(stopped, 1);

// A failure is remembered for the page, so a reload is the only unattended
// retry. A permission change or a user gesture settles it again.
let permissionChange = null;
context.navigator.permissions = {{
  query: async () => ({{
    state: "prompt",
    addEventListener(type, listener) {{
      if (type === "change") permissionChange = listener;
    }},
  }}),
}};
const blocked = new Engine();
let blockedAttempts = 0;
blocked.prepareMicrophonePermission = async () => {{
  blockedAttempts++;
  return false;
}};
const blockedResult = await blocked.checkAutoAnswerMedia("audio");
assert.equal(blockedResult.ready, false);
assert.equal((await blocked.checkAutoAnswerMedia("audio")).ready, false);
assert.equal(blockedAttempts, 1);
// Desktop browsers fire `change` after a site-settings edit.
permissionChange();
assert.equal(blocked.autoAnswerMediaResult("audio"), null);
blocked.prepareMicrophonePermission = async () => {{ blockedAttempts++; return true; }};
assert.equal((await blocked.checkAutoAnswerMedia("audio")).ready, true);
assert.equal(blockedAttempts, 2);
// Record a failure, then a switch's success: the success replaces it without
// probing again.
blocked.recordAutoAnswerMedia("audio", false);
blocked.recordAutoAnswerMedia("audio", true);
assert.equal((await blocked.checkAutoAnswerMedia("audio")).ready, true);
assert.equal(blockedAttempts, 2);

// A rejected WebSocket ownership claim did not attach media, so it must not
// send BYE for the dialog owned by the newer card.
const ownership = new Engine();
const services = [];
const ownershipErrors = [];
let ownershipCall = "call-A";
ownership._hass = {{ callService: async (...args) => services.push(args),
  callWS: async () => ({{endpoint_id: "default", call_id: ownershipCall, state: "in_call",
    media_owner: "self", can_attach_media: true}}) }};
ownership._connect = async () => {{ throw new Error("HTTP 409 owner conflict"); }};
let releaseOwnershipClose, enteredOwnershipClose;
const ownershipCloseEntered = new Promise(resolve => {{ enteredOwnershipClose = resolve; }});
ownership.close = () => {{
  enteredOwnershipClose();
  return new Promise(resolve => {{ releaseOwnershipClose = resolve; }});
}};
ownership._setState = () => {{}};
ownership.addEventListener("error", (event) => ownershipErrors.push(event.detail));
ownership.retainLocalMedia("call-A", "default");
let ownershipSetupFinished = false;
const ownershipSetup = ownership._setupAudioOrAbort(
        "phone-device",
        {{ device_id: "phone-device" }},
        {{ call_id: "call-A" }},
        "",
        "default",
  ).then(result => {{ ownershipSetupFinished = true; return result; }});
await ownershipCloseEntered;
await Promise.resolve();
assert.equal(ownershipSetupFinished, false, "Setup must await its media cleanup barrier");
releaseOwnershipClose();
assert.equal(await ownershipSetup, false);
ownership.close = async () => {{}};
assert.deepEqual(services, []);
assert.equal(ownership.hasLocalMedia("call-A", "default"), false);
assert.equal(ownership._state, "IDLE");
assert.match(ownershipErrors.at(-1), /another tab|could not be attached/i);

// A known owner in another browser makes this card a strict spectator. It
// discards its optimistic local claim and never opens microphone/camera media.
const spectator = new Engine();
let spectatorConnects = 0;
const spectatorErrors = [];
let spectatorOwner = "other";
spectator._hass = {{
  callWS: async () => ({{
    endpoint_id: "test",
    state: "in_call",
    call_id: "spectator-call",
    media_owner: spectatorOwner,
  }}),
}};
spectator._connect = async () => {{
  spectatorConnects++;
  spectator._callId = "spectator-call";
  return {{
    call_id: "spectator-call",
    selected_tx_format: "48000:s16le:1:20",
    selected_rx_format: "48000:s16le:1:20",
    audio_direction: "sendrecv",
  }};
}};
spectator._setupAudio = async () => {{}};
spectator._reconcileAudioMedia = async () => {{}};
spectator.addEventListener("error", (event) => spectatorErrors.push(event.detail));
spectator.retainLocalMedia("spectator-call", "test");
assert.equal(
  await spectator._setupAudioOrAbort(
    "test-device",
    {{ endpoint_id: "test" }},
    {{ call_id: "spectator-call" }},
    "",
    "test",
  ),
  false,
);
assert.equal(spectatorConnects, 0);
assert.deepEqual(spectatorErrors, []);
assert.equal(spectator.hasLocalMedia("spectator-call", "test"), false);

// A global Send Camera preference does not turn a passive shared-phone view
// into a camera owner. Exercise the full resume path before the video boundary.
const savedCameraInput=context.navigator.mediaDevices.getUserMedia;
let sharedCameraRequests=0, sharedVideoLoads=0;
context.navigator.mediaDevices.getUserMedia=async options=>{{
  assert.equal(options.video,true);sharedCameraRequests++;
  return {{getTracks:()=>[{{stop(){{}}}}]}};
}};
const sharedVideo=()=>({{active:false,callId:"",async start(payload){{
  if(payload.send_video)await context.navigator.mediaDevices.getUserMedia({{video:true,audio:false}});
}},async close(){{}}}});
spectator._loadVideo=async()=>{{sharedVideoLoads++;return sharedVideo();}};
await spectator.resumeSession({{endpoint_id:"test"}},"test-device",{{
  endpoint_id:"test",call_id:"spectator-call",state:"in_call",video_active:true,send_video:true,
}});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(sharedVideoLoads,0);
assert.equal(sharedCameraRequests,0,"passive PC must not request camera for another browser's call");
const actualVideoOwner=new Engine();
actualVideoOwner._callId="spectator-call";actualVideoOwner._endpointId="test";
actualVideoOwner._loadVideo=async()=>sharedVideo();
await actualVideoOwner._ensureVideo({{endpoint_id:"test",call_id:"spectator-call",video_active:true,send_video:true}});
assert.equal(sharedCameraRequests,1,"the established owner alone starts its video source");
context.navigator.mediaDevices.getUserMedia=savedCameraInput;

// A media attach racing the terminal state is also expected: after BYE there
// is no call left to attach and therefore no user-facing media error.
const terminalRace = new Engine();
const terminalErrors = [];
terminalRace._hass = {{
  callWS: async () => ({{
    endpoint_id: "default",
    state: "idle",
    call_id: "terminal-call",
    media_owner: "available",
  }}),
}};
terminalRace._connect = async () => {{ throw new Error("socket closed during BYE"); }};
terminalRace.close = async () => {{}};
terminalRace.addEventListener("error", (event) => terminalErrors.push(event.detail));
terminalRace.retainLocalMedia("terminal-call", "default");
assert.equal(
      await terminalRace._setupAudioOrAbort(
        "phone-device",
        {{ endpoint_id: "default" }},
        {{ call_id: "terminal-call" }},
        "",
        "default",
  ),
  false,
);
assert.deepEqual(terminalErrors, []);
assert.equal(terminalRace.hasLocalMedia("terminal-call", "default"), false);

// A reload can race the old document's socket teardown. An engine that owns
// the exact call retries the bounded media claim; a mirror that never claimed
// the call (the case above) remains fail-fast.
const reconnect = new Engine();
reconnect._hass = {{callWS: async () => ({{endpoint_id: "kitchen", call_id: "reload-call", state: "in_call",
  media_owner: "available", can_attach_media: true}})}};
reconnect.retainLocalMedia("reload-call", "kitchen");
let reconnectAttempts = 0;
reconnect._connect = async () => {{
  reconnectAttempts++;
  if (reconnectAttempts < 3) throw new Error("HTTP 409 old document closing");
  reconnect._callId = "reload-call";
  return {{
    call_id: "reload-call",
    selected_tx_format: "48000:s16le:1:20",
    selected_rx_format: "48000:s16le:1:20",
    audio_direction: "sendrecv",
  }};
}};
reconnect._setupAudio = async () => {{}};
reconnect._reconcileAudioMedia = async () => {{}};
assert.equal(
  await reconnect._setupAudioOrAbort(
    "kitchen-device",
    {{ endpoint_id: "kitchen" }},
    {{ call_id: "reload-call" }},
    "",
    "kitchen",
  ),
  true,
);
assert.equal(reconnectAttempts, 3);

// Once the WebSocket is open, an actual local audio setup failure makes this
// browser leg unusable and intentionally terminates that exact call.
ownershipCall = "call-B";
ownership._connect = async (deviceId, callId, endpointId) => {{
  ownership._deviceId = deviceId;
  ownership._endpointId = endpointId;
  ownership._callId = callId;
}};
ownership._setupAudio = async () => {{ throw new Error("unsupported PCM"); }};
assert.equal(
      await ownership._setupAudioOrAbort(
        "phone-device",
        {{ device_id: "phone-device" }},
        {{ call_id: "call-B" }},
        "",
        "default",
  ),
  false,
);
assert.equal(services.length, 1);
assert.equal(services[0][0], "voip_stack");
assert.equal(services[0][1], "hangup");
assert.equal(services[0][2].call_id, "call-B");

// Canvas ownership is explicit. A mirror/second card cannot silently redirect
// decoded frames away from the current SIP account card.
const canvas = new Engine();
const ownerA = {{ id: "A" }};
const ownerB = {{ id: "B" }};
const canvasA = {{ id: "canvas-A" }};
const canvasB = {{ id: "canvas-B" }};
assert.equal(canvas.claimVideoCanvas(ownerA, canvasA, "kitchen"), true);
assert.equal(canvas.claimVideoCanvas(ownerB, canvasB, "kitchen"), false);
assert.equal(canvas._videoCanvas, canvasA);
assert.equal(canvas.releaseVideoCanvas(ownerB), false);
assert.equal(canvas.releaseVideoCanvas(ownerA), true);
assert.equal(canvas.claimVideoCanvas(ownerB, canvasB, "kitchen"), true);
assert.equal(canvas._videoCanvas, canvasB);
assert.equal(canvas.claimAccountController({{ isConnected: false }}, "kitchen"), false);
assert.equal(canvas.claimVideoCanvas({{ isConnected: false }}, {{}}, "kitchen"), false);
canvas._endpointId = "kitchen";
assert.equal(canvas.claimVideoCanvas(ownerA, canvasA, "kitchen"), false);
assert.equal(canvas._videoCanvas, canvasB);

// A renderer from the previous call cannot expose video on the next call.
const visibility = new Engine();
visibility._callId = "new-call";
visibility._video = {{ visible: true, callId: "old-call" }};
assert.equal(visibility.videoVisible, false);
visibility._video.callId = "new-call";
assert.equal(visibility.videoVisible, true);
visibility._callId = "";
assert.equal(visibility.videoVisible, false);

// A same-call audio-only -> video-active state update must reconcile the
// optional video channel even though the audio WebSocket is already open.
const reconcile = new Engine();
reconcile._callId = "call-video";
const reconciled = [];
reconcile._ensureVideo = async (payload) => reconciled.push(payload.video_active);
await reconcile.reconcileSession({{
  state: "in_call",
  call_id: "call-video",
  audio_direction: "recvonly",
  video_active: true,
}});
assert.deepEqual(reconciled, [true]);
assert.equal(reconcile._audioDirection, "recvonly");

// Hold preserves the same browser pipeline and reconciles the negotiated
// direction through the existing media owner. Resume does not reset identity.
await reconcile.reconcileSession({{
  state:"held",call_id:"call-video",audio_direction:"inactive",video_active:false,
}});
assert.deepEqual(reconciled,[true,false]);
assert.equal(reconcile._audioDirection,"inactive");
assert.equal(reconcile._callId,"call-video");
await reconcile.reconcileSession({{
  state:"in_call",call_id:"call-video",audio_direction:"sendrecv",video_active:true,
}});
assert.equal(reconcile._audioDirection,"sendrecv");
assert.equal(reconcile._callId,"call-video");

// A stuck attach for A cannot head-of-line block B. Identity checks in the
// real attach path make A tear down only its local, unpublished pipeline.
const preempt = new Engine();
const entered = [];
let releaseAttachA;
const attachA = new Promise((resolve) => {{ releaseAttachA = resolve; }});
preempt._resumeSessionLocked = async (_info, _device, payload) => {{
  entered.push(payload.call_id);
  if (payload.call_id === "A") await attachA;
}};
const pendingA = preempt.resumeSession({{}}, "device", {{ state: "in_call", call_id: "A", endpoint_id: "kitchen" }});
await Promise.resolve();
const pendingB = preempt.resumeSession({{}}, "device", {{ state: "in_call", call_id: "B", endpoint_id: "kitchen" }});
await Promise.resolve();
assert.deepEqual(entered, ["A", "B"]);
releaseAttachA();
await Promise.all([pendingA, pendingB]);

// close(A) detaches its audio objects before awaiting slow video/context
// teardown, so a B pipeline installed meanwhile survives the continuation.
const closeRace = new Engine();
let releaseOldAudio;
let releaseOldVideo;
const oldAudioGate = new Promise((resolve) => {{ releaseOldAudio = resolve; }});
const oldVideoGate = new Promise((resolve) => {{ releaseOldVideo = resolve; }});
closeRace._audioSession.audioContext = {{ close: () => oldAudioGate }};
closeRace._video = {{ close: () => oldVideoGate }};
closeRace._callId = "A";
const closingA = closeRace.close("test");
assert.equal(closeRace.mediaCleanupPending, true);
assert.equal(closeRace._audioSession.audioContext, null);
let bClosed = 0;
const contextB = {{ close: async () => {{ bClosed++; }} }};
closeRace._audioSession.audioContext = contextB;
closeRace._callId = "B";
closeRace._state = "IN_CALL";
releaseOldAudio();
releaseOldVideo();
await closingA;
assert.equal(closeRace.mediaCleanupPending, false);
assert.equal(bClosed, 0);
assert.equal(closeRace._audioSession.audioContext, contextB);
assert.equal(closeRace._callId, "B");
assert.equal(closeRace._state, "IN_CALL");

// Concurrent connect switches are ordered by invocation, not by whichever
// asynchronous close/sign operation happens to resolve last.
const connectRace = new Engine();
let releaseCloseA;
let releaseCloseB;
const closeA = new Promise((resolve) => {{ releaseCloseA = resolve; }});
const closeB = new Promise((resolve) => {{ releaseCloseB = resolve; }});
let closeCount = 0;
connectRace.close = async () => (++closeCount === 1 ? closeA : closeB);
connectRace._wsUrl = async (_deviceId, callId) => `wss://ha.example/${{callId}}`;
const sockets = [];
class RuntimeWebSocket {{
  static CONNECTING = 0;
  static OPEN = 1;
  constructor(url) {{
    this.url = url;
    this.readyState = RuntimeWebSocket.CONNECTING;
    sockets.push(this);
    setTimeout(() => {{
      this.readyState = RuntimeWebSocket.OPEN;
      this.onopen?.();
      this.onmessage?.({{ data: JSON.stringify({{
        state: "in_call",
        call_id: url.split("/").at(-1),
        tx_format: "48000:s16le:1:20",
        rx_format: "48000:s16le:1:20",
        audio_direction: "sendrecv",
      }}) }});
    }}, 0);
  }}
  close() {{ this.readyState = 3; this.onclose?.(); }}
  send() {{}}
}}
context.WebSocket = RuntimeWebSocket;
const connectA = connectRace._connect("device", "A", "kitchen").then(
  () => "A:ok",
  (err) => `A:${{err.message}}`,
);
const connectB = connectRace._connect("device", "B", "kitchen").then(
  () => "B:ok",
  (err) => `B:${{err.message}}`,
);
releaseCloseB();
await new Promise((resolve) => setTimeout(resolve, 0));
releaseCloseA();
assert.deepEqual(await Promise.all([connectA, connectB]), [
  "A:Audio WebSocket superseded before connect",
  "B:ok",
]);
assert.equal(connectRace._callId, "B");
assert.equal(sockets.length, 1);
assert.equal(sockets[0].url, "wss://ha.example/B");

// A call created after the initiating UI operation was cancelled is
// compensated with an exact-call hangup and is never claimed by the engine.
const superseded = new Engine();
const supersededServices = [];
const supersededRequests = [];
superseded._hass = {{
  callWS: async (request) => {{
    supersededRequests.push(request);
      return {{ response: {{ state: "calling", call_id: "orphan-B", endpoint_id: "kitchen", device_id: "kitchen-device" }} }};
  }},
  callService: async (...args) => supersededServices.push(args),
}};
// The public phone service returns schema 2 with nested phone/call objects.
// Its returned identity must work before any independent state event arrives.
const canonical = new Engine();
canonical._hass = {{ callWS: async () => ({{ response: {{
  schema_version: 2, success: true, operation: "call",
  phone: {{device_id: "canonical-device", kind: "browser", name: "Kitchen"}},
  call: {{call_id: "canonical-call", state: "in_call", destination: "*97"}},
}} }}) }};
const resumed = [];
canonical.resumeSession = async (...args) => resumed.push(args);
const canonicalReply = await canonical.startAccountCall(
  {{name: "*97"}}, {{endpoint_id: "kitchen", device_id: "canonical-device"}},
);
assert.equal(canonicalReply.call_id, "canonical-call");
assert.equal(canonicalReply.state, "in_call");
assert.equal(canonical.hasLocalMedia("canonical-call", "kitchen"), true);
assert.equal(resumed.length, 1);
assert.equal(resumed[0][2].call_id, "canonical-call");

const staleReply = await superseded.startAccountCall(
  {{ name: "peer" }},
  {{ endpoint_id: "kitchen", device_id: "kitchen-device" }},
  {{ shouldAbort: () => true }},
);
assert.equal(staleReply.superseded, true);
assert.equal(superseded.hasLocalMedia("orphan-B", "kitchen"), false);
assert.equal(supersededRequests[0].type, "call_service");
assert.equal(supersededRequests[0].domain, "voip_stack");
assert.equal(supersededRequests[0].service, "call");
assert.equal(supersededRequests[0].return_response, true);
assert.equal(supersededRequests[0].service_data.destination, "peer");
assert.equal(supersededServices.length, 1);
assert.equal(supersededServices[0][2].call_id, "orphan-B");
await superseded.startAccountCall(
  {{name:"Reception@Hotel", device_id:"receiver-device", endpoint_id:"sip:receiver"}},
  {{endpoint_id:"kitchen", device_id:"kitchen-device"}},
  {{callee:"Reception@Hotel", shouldAbort:()=>true}},
);
assert.equal(supersededRequests.at(-1).service_data.destination, "Reception@Hotel");

// Browser capture/playback follows the negotiated local SDP direction. A
// recvonly answer must not ask for microphone permission; hold/resume and
// direction expansion rebuild atomically when a path is added or removed.
let microphoneRequests = 0;
let stoppedTracks = 0;
context.navigator.mediaDevices = {{
  getUserMedia: async () => {{
    microphoneRequests++;
    const track = {{ enabled: true, stop() {{ stoppedTracks++; }} }};
    return {{
      getAudioTracks() {{ return [track]; }},
      getTracks() {{ return [track]; }},
    }};
  }},
}};
class RuntimeAudioContext {{
  constructor() {{
    this.sampleRate = 48000;
    this.state = "running";
    this.destination = {{}};
    this.loadedModules = [];
    this.sourcesCreated = 0;
    this.audioWorklet = {{ addModule: async (url) => {{this.loadedModules.push(url);}} }};
  }}
  async resume() {{ this.state = "running"; }}
  getOutputTimestamp() {{return {{contextTime:1,performanceTime:1}};}}
  createBuffer() {{ return {{}}; }}
  createBufferSource() {{
    const node = {{connect() {{}}, disconnect() {{}}, stop() {{}},
      start() {{ Promise.resolve().then(()=>node.onended?.()); }} }};
    return node;
  }}
  createMediaStreamSource() {{
    this.sourcesCreated++;
    return {{ connect(target) {{ return target; }}, disconnect() {{}} }};
  }}
  createGain() {{
    return {{ gain: {{ value: 1 }}, connect(target) {{ return target; }}, disconnect() {{}} }};
  }}
  async close() {{ this.state = "closed"; }}
}}
class RuntimeWorkletNode {{
  constructor(_context, name, options) {{
    this.name = name;
    this.options = options;
    this.port = {{ onmessage: null, postMessage() {{}} }};
    if (name === "voip-stack-audio-ready") {{
      Promise.resolve().then(() => this.port.onmessage?.({{data: {{type:"ready"}}}}));
    }}
  }}
  connect(target) {{ return target; }}
  disconnect() {{}}
}}
context.window.AudioContext = RuntimeAudioContext;
context.AudioWorkletNode = RuntimeWorkletNode;
installAudioWorkerPlatform(context);
installAudioWorkerPlatform();
async function unitTransport(engine,payload) {{
  const socket={{readyState:1,bufferedAmount:0,send(){{}},close(){{this.readyState=3;}}}};
  const transport=await createAudioTransport(socket,payload);
  engine._ws=transport;engine._lastSessionPayload=payload;
  return transport;
}}
async function unitContract(engine,update) {{
  const transport=engine._ws;let pending;
  transport.onmessage=event=>{{pending=engine._reconcileAudioMedia(JSON.parse(event.data));}};
  socketForTransport(transport).onmessage({{data:JSON.stringify(update)}});
  await flushAudioWorker();await pending;
}}
// Parking can replace the audio path while retaining the same logical Call-ID.
// A late completion from the retired setup must not hang up its replacement.
const parked = new Engine();
const parkedServices = [];
const parkedErrors = [];
parked._hass = {{callService: async (...args) => parkedServices.push(args),
  callWS: async () => ({{endpoint_id:"phone",state:"in_call",call_id:"parked-call",
    can_attach_media:true,media_owner:"self"}})}};
parked._sessionAttachKey = "phone|parked-call";
parked._connect = async (deviceId, callId, endpointId) => {{
  parked._deviceId=deviceId;parked._callId=callId;parked._endpointId=endpointId;
  await unitTransport(parked,parkedPcm);
  return parkedPcm;
}};
parked.addEventListener("error", event => parkedErrors.push(event.detail));
let releaseRetiredSetup, setupEntered, retiredContext;
const retiredSetupReady = new Promise(resolve => {{releaseRetiredSetup=resolve;}});
const setupStarted = new Promise(resolve => {{setupEntered=resolve;}});
let loads = 0;
parked._audioSession._loadAudioWorklets = async (audioContext) => {{
  if (++loads === 1) {{retiredContext=audioContext; setupEntered(); await retiredSetupReady;}}
}};
const parkedPcm = {{call_id:"parked-call",tx_format:"48000:s16le:1:10",
  rx_format:"48000:s16le:1:10",audio_direction:"recvonly"}};
const retiredSetup = parked._setupAudioOrAbort("phone-device",{{audio_mode:"full_duplex"}},
  parkedPcm,"phone|parked-call","phone");
await setupStarted;
await parked._cleanupAudio("route_replaced");
await parked._setupAudio({{audio_mode:"full_duplex"}},parkedPcm,"phone|parked-call");
const replacementContext = parked._audioSession.audioContext;
const replacementPlayback = parked._audioSession.playbackNode;
releaseRetiredSetup();
assert.equal(await retiredSetup,false);
assert.deepEqual(parkedServices,[],"Retired audio setup must never issue hangup");
assert.deepEqual(parkedErrors,[]);
assert.equal(parked._audioSession.audioContext,replacementContext);
assert.equal(parked._audioSession.playbackNode,replacementPlayback);
assert.equal(retiredContext.state,"closed");
assert.equal(replacementContext.state,"running");
assert.equal(parked._audioSession.ready,true);
assert.equal(parked._callId,"parked-call");
await parked.close();

const preparedSession = new Engine();
const loadWorklets = preparedSession._audioSession._loadAudioWorklets.bind(preparedSession._audioSession);
let releaseModules;
const modulesReady = new Promise(resolve => {{releaseModules = resolve;}});
preparedSession._audioSession._loadAudioWorklets = async (...args) => {{
  await modulesReady;
  return loadWorklets(...args);
}};
let readyToDial = false;
const prepareSession = preparedSession.prepareAudioCall().then(() => {{readyToDial = true;}});
for (let i=0;i<30;i++) await Promise.resolve();
assert.equal(readyToDial, false, "A slow processor download must finish before SIP starts");
releaseModules();
await prepareSession;
const preparedContext = preparedSession._audioSession.prepared.audioContext;
const preparedStream = preparedSession._audioSession.prepared.mediaStream;
const preparedSource = preparedSession._audioSession.prepared.source;
const preparedRequests = microphoneRequests;
assert.equal(preparedContext.loadedModules.length, 2, "Processors must load before dialing");
preparedContext.audioWorklet.addModule = async () => {{throw new Error("Late worklet download after dialing");}};
preparedSession._callId = "prepared-duplex";
await unitTransport(preparedSession,{{tx_format:"16000:s16le:1:20",rx_format:"16000:s16le:1:20"}});
await preparedSession._setupAudio({{audio_mode: "full_duplex"}}, {{
  call_id: "prepared-duplex", tx_format: "16000:s16le:1:20",
  rx_format: "16000:s16le:1:20", audio_direction: "sendrecv",
}});
assert.equal(microphoneRequests, preparedRequests, "Reuse input instead of opening it twice");
assert.equal(preparedSession._audioSession.mediaStream, preparedStream);
assert.equal(preparedSession._audioSession.audioContext, preparedContext);
assert.equal(preparedSession._audioSession.source, preparedSource,"Keep the ready microphone graph owner after SIP answer");
assert.equal(preparedContext.sourcesCreated,1,"Do not restart the source after the websocket opens");
assert.equal(preparedSession._audioSession.prepared, null);
await preparedSession.close();
microphoneRequests=0;stoppedTracks=0;
const audio = new Engine();
audio._callId = "directional";
const pcm = {{
  call_id: "directional",
  selected_tx_format: "48000:s16le:1:20",
  selected_rx_format: "48000:s16le:1:20",
  audio_direction: "recvonly",
}};
audio._lastSessionPayload = pcm;
await unitTransport(audio,pcm);
await audio._setupAudio({{ audio_mode: "full_duplex" }}, pcm);
assert.equal(microphoneRequests, 0);
assert.equal(audio._audioSession.captureNode, null);
assert.equal(audio._audioSession.playbackNode?.name, "voip-stack-playback-processor");

await unitContract(audio,{{ ...pcm, audio_direction: "sendrecv" }});
assert.equal(microphoneRequests, 1);
assert.equal(audio._audioSession.captureNode?.name, "voip-stack-processor");
assert.equal(audio._audioSession.playbackNode?.name, "voip-stack-playback-processor");

await unitContract(audio,{{ ...pcm, audio_direction: "inactive" }});
assert.equal(audio._audioSession.captureNode, null);
assert.equal(audio._audioSession.playbackNode, null);
assert.equal(stoppedTracks, 1);

const sendOnly = new Engine();
sendOnly._callId = "send-only";
await unitTransport(sendOnly,{{...pcm,call_id:"send-only",audio_direction:"sendonly"}});
await sendOnly._setupAudio(
  {{ audio_mode: "full_duplex" }},
  {{ ...pcm, call_id: "send-only", audio_direction: "sendonly" }},
);
assert.equal(microphoneRequests, 2);
assert.equal(sendOnly._audioSession.captureNode?.name, "voip-stack-processor");
assert.equal(sendOnly._audioSession.playbackNode, null);

// Reapplying an unchanged negotiated direction is a no-op. Card listeners
// call reconcileSession() from engine state events, so emitting here would
// recurse synchronously until the browser reports Maximum call stack size.
let unchangedDirectionEvents = 0;
sendOnly.addEventListener("state", () => {{ unchangedDirectionEvents++; }});
sendOnly._applyAudioDirection("sendonly");
assert.equal(unchangedDirectionEvents, 0);

// Lazy video-module resolution from call A cannot attach or close media after
// call B has replaced the session intent.
const lazyVideo = new Engine();
lazyVideo._callId = "video-A";
let resolveVideo;
let videoStarts = 0;
let videoCloses = 0;
lazyVideo._loadVideo = () => new Promise((resolve) => {{ resolveVideo = resolve; }});
const staleVideoAttach = lazyVideo._ensureVideo({{
  call_id: "video-A",
  endpoint_id: "kitchen",
  video_active: true,
}});
await Promise.resolve();
lazyVideo._callId = "video-B";
lazyVideo._videoAttachGeneration++;
resolveVideo({{
  active: false,
  callId: "",
  async start() {{ videoStarts++; }},
  async close() {{ videoCloses++; }},
}});
await staleVideoAttach;
assert.equal(videoStarts, 0);
assert.equal(videoCloses, 0);

// A remote hangup may close the optional video WebSocket before the card has
// consumed the terminal state event. Re-check the authoritative backend call
// before surfacing a transport error to the user.
const terminalVideo = new Engine();
terminalVideo._callId = "video-ended";
terminalVideo._endpointId = "casa";
terminalVideo._hass = {{
  callWS: async () => ({{
    endpoint_id: "casa",
    call_id: "",
    state: "idle",
  }}),
}};
terminalVideo._loadVideo = async () => ({{
  active: false,
  callId: "",
  async start() {{ throw new Error("SIP video WebSocket closed before negotiation"); }},
  async close() {{}},
}});
let terminalVideoErrors = 0;
terminalVideo.addEventListener("video-error", () => {{ terminalVideoErrors++; }});
await terminalVideo._ensureVideo({{
  call_id: "video-ended",
  endpoint_id: "casa",
  video_active: true,
}});
assert.equal(terminalVideoErrors, 0);

// Once a previous video dialog is already closed, an audio-only state update
// is a strict no-op. Calling close() again emits state and would otherwise
// create an endless reconcile -> close -> emit loop in the renderer.
const audioOnlyReconcile = new Engine();
audioOnlyReconcile._callId = "audio-after-video";
let redundantVideoCloses = 0;
audioOnlyReconcile._video = {{
  active: false,
  callId: "",
  async close() {{ redundantVideoCloses++; audioOnlyReconcile._emit(); }},
}};
await audioOnlyReconcile._ensureVideo({{
  call_id: "audio-after-video",
  endpoint_id: "kitchen",
  video_active: false,
}});
assert.equal(redundantVideoCloses, 0);

// Starting the next audio-only call must wait until camera/encoder teardown
// from the previous video call has completed in the browser process.
const serialized = new Engine();
let releaseVideoCleanup;
let outboundStarts = 0;
serialized._video = {{
  configure() {{}},
  close: () => new Promise((resolve) => {{ releaseVideoCleanup = resolve; }}),
}};
serialized.configure({{
  callWS: async (request) => {{
    if (request.type === "voip_stack/account_state") {{
        return {{ state: "idle", call_id: "", endpoint_id: "default", device_id: "phone-device" }};
    }}
    outboundStarts++;
      return {{ state: "idle", call_id: "", endpoint_id: "default", device_id: "phone-device" }};
  }},
}});
const closingVideo = serialized.close("terminal");
await Promise.resolve();
const startingAudio = serialized.startAccountCall(
  {{ name: "Audio endpoint", device_id: "audio-device" }},
  {{ endpoint_id: "default" }},
  {{ endpoint_id: "default", sendVideo: false }},
);
await Promise.resolve();
assert.equal(outboundStarts, 0);
releaseVideoCleanup();
await closingVideo;
await startingAudio;
assert.equal(outboundStarts, 1);

// Browser codec/AudioContext shutdown is best effort. A platform Promise that
// never settles cannot keep the media gate or the next Hangup blocked forever.
const stuckClose = new Engine();
stuckClose._callId = "stuck-media";
stuckClose._audioSession.audioContext = {{ close: () => new Promise(() => {{}}) }};
stuckClose._video = {{
  configure() {{}},
  close: () => new Promise(() => {{}}),
}};
const stuckCloseStarted = Date.now();
await stuckClose.close("hangup");
assert.ok(Date.now() - stuckCloseStarted < 1500);
assert.equal(stuckClose._callId, "");
assert.equal(stuckClose._audioSession.audioContext, null);

// A Replaces successor may expose G722 decoded PCM16 in SIP state while
// its actual browser WebSocket still owns capture/playback PCM48.
const pcmSuccessor = new Engine();
pcmSuccessor._callId = "pcm-successor";
pcmSuccessor._ensureVideo = async () => false;
const websocketPcm = {{call_id:"pcm-successor",audio_direction:"sendrecv",
  tx_format:"48000:s16le:1:20",rx_format:"48000:s16le:1:20",
  selected_tx_format:"48000:s16le:1:20",selected_rx_format:"48000:s16le:1:20"}};
pcmSuccessor._lastSessionPayload = websocketPcm;
await unitTransport(pcmSuccessor,websocketPcm);
await pcmSuccessor._setupAudio({{audio_mode:"full_duplex"}}, websocketPcm);
await pcmSuccessor.reconcileSession({{call_id:"pcm-successor",state:"in_call",
  audio_direction:"sendrecv",selected_tx_format:"16000:s16le:1:20",
  selected_rx_format:"16000:s16le:1:20",selected_tx_rtp_format:"pt=9:G722/8000/1/20ms"}});
assert.equal(pcmSuccessor._audioSession.captureNode.options.processorOptions.format.sampleRate,48000);
assert.equal(pcmSuccessor._audioSession.playbackNode.options.processorOptions.format.sampleRate,48000);
assert.equal(pcmSuccessor._lastSessionPayload.selected_tx_format,"48000:s16le:1:20");
// A delayed account snapshot may still describe the held consultation.
// The active audio WebSocket owns its committed duplex direction too.
await pcmSuccessor.reconcileSession({{call_id:"pcm-successor",state:"in_call",
  audio_direction:"recvonly"}});
assert.equal(pcmSuccessor._audioDirection,"sendrecv");
assert.ok(pcmSuccessor._audioSession.captureNode);
assert.ok(pcmSuccessor._audioSession.mediaStream);
await pcmSuccessor.close("test");

// Incoming codec/rate changes must never become the microphone TX contract.
const asymmetric = new Engine();
asymmetric._callId = "asymmetric";
const asymmetricSession = {{
  call_id: "asymmetric", audio_direction: "sendrecv",
  tx_format: "8000:s16le:1:20", selected_tx_format: "8000:s16le:1:20",
  rx_format: "16000:s16le:1:20", selected_rx_format: "16000:s16le:1:20",
}};
asymmetric._lastSessionPayload = asymmetricSession;
await unitTransport(asymmetric,asymmetricSession);
await asymmetric._setupAudio({{audio_mode: "full_duplex"}}, asymmetricSession);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.sampleRate, 8000);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.channels, 1);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.frameMs, 20);
assert.equal(asymmetric._audioSession.playbackNode.options.processorOptions.format.sampleRate, 16000);
await unitContract(asymmetric,{{
  rx_format: "48000:s16le:2:20", selected_rx_format: "48000:s16le:2:20",
}});
assert.equal(asymmetric._audioSession.txFormat.sampleRate, 8000);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.sampleRate, 8000);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.channels, 1);
assert.equal(asymmetric._audioSession.captureNode.options.processorOptions.format.frameMs, 20);
assert.equal(asymmetric._audioSession.playbackNode.options.processorOptions.format.sampleRate, 48000);
assert.equal(asymmetric._audioSession.playbackNode.options.outputChannelCount[0], 2);
await asymmetric.close("test-complete");
// A Dashboard query can return a cached idle before the new INVITE commits.
// Only a terminal observation of the exact owned dialog may release its media.
const cleanupSessionBackup = new Map(session);
const dashboardCleanup = new Engine();
const cleanupOwner = {{device_id:"cleanup-device",endpoint_id:"cleanup",browser_client:true}};
dashboardCleanup.rememberAccountState({{...cleanupOwner,state:"in_call",call_id:"new-dialog",
  can_attach_media:true,media_owner:"self",sequence:1,revision:1}});
dashboardCleanup.retainLocalMedia("new-dialog","cleanup");
let dashboardSocketCloses=0;
dashboardCleanup._endpointId="cleanup";dashboardCleanup._callId="new-dialog";
dashboardCleanup._state="ACTIVE";
dashboardCleanup._ws={{readyState:context.WebSocket.OPEN,close(){{dashboardSocketCloses++;}}}};
for(const snapshot of [
 {{endpoint_id:"cleanup",state:"idle",call_id:""}},
 {{endpoint_id:"cleanup",state:"ended",call_id:"old-dialog"}},
 {{endpoint_id:"other",state:"ended",call_id:"new-dialog"}},
 {{endpoint_id:"cleanup",state:"unexpected",call_id:"new-dialog"}},
]) await dashboardCleanup.dashboardSyncOwner(cleanupOwner,snapshot);
assert.equal(dashboardSocketCloses,0);
await dashboardCleanup.dashboardSyncOwner(cleanupOwner,{{endpoint_id:"cleanup",state:"ended",call_id:"new-dialog"}});
assert.equal(dashboardSocketCloses,0,"A view's unadmitted terminal payload cannot retire media");
dashboardCleanup._onAccountState({{...cleanupOwner,state:"ended",call_id:"new-dialog",
  can_attach_media:false,sequence:2,revision:2,terminal_reason:"remote_hangup"}});
await dashboardCleanup._waitForMediaCleanup();
assert.equal(dashboardSocketCloses,1);
assert.equal(dashboardCleanup.localMediaCallIdFor("cleanup"),"");
assert.equal(dashboardCleanup.accountStateFor(cleanupOwner).terminal_reason,"remote_hangup");
dashboardCleanup.releaseLocalMedia("new-dialog","cleanup");
session.clear();for(const [key,value] of cleanupSessionBackup)session.set(key,value);

// An operator view is passive and shares one subscription between cards.
session.clear(); // This observer document has no recovery hints from the media fixtures above.
const dashboard = new Engine();
const observers = [];
let monitorUnsubscribed = 0;
let monitorBusRequests=0, monitorBusStops=0;
const monitorConnection = {{
  subscribeMessage: async (listener, request) => {{
    if(request.type==="voip_stack/subscribe_call_events"){{
      monitorBusRequests++;
      assert.equal(request.include_runtime_ready,true);
      return()=>{{monitorBusStops++;}};
    }}
    observers.push({{listener, request}});
    return () => {{monitorUnsubscribed++;}};
  }},
}};
// Reconnect can race integration setup even after HA registers the command.
const startingDashboard = new Engine();
let startupRetries = 0;
startingDashboard._scheduleBusSubscriptionRetry = () => {{ startupRetries++; }};
startingDashboard._busConnection = {{subscribeMessage: async () => {{
  throw Object.assign(new Error("VoIP Stack is starting"), {{code:"not_ready"}});
}}}};
startingDashboard._phoneStateSubscribers.add(() => {{}});
startingDashboard._ensurePhoneStateSubscription();
await new Promise(resolve => setImmediate(resolve));
assert.equal(startupRetries, 1);
startingDashboard._busConnection.subscribeMessage = async listener => {{
  listener({{kind:"snapshot", revision:1, phones:[{{endpoint_id:"recovered"}}]}});
  return () => {{}};
}};
startingDashboard._ensurePhoneStateSubscription();
await new Promise(resolve => setImmediate(resolve));
assert.equal(startingDashboard.phoneStateFor("recovered").endpoint_id, "recovered");

dashboard.configure({{connection: monitorConnection}});
const firstMonitorEvents = [], secondMonitorEvents = [];
const releaseMonitor = dashboard.subscribePhoneStates(event => firstMonitorEvents.push(event));
await new Promise(resolve => setImmediate(resolve));
assert.equal(observers.length, 1);
assert.equal(observers[0].request.type, "voip_stack/subscribe_phone_states");
observers[0].listener({{kind:"snapshot",revision:0,phones:[{{endpoint_id:"desk",device_id:"desk-device",state:"idle",availability:"available"}}]}});
assert.equal(dashboard.phoneStateFor("desk").availability,"available");
assert.equal(dashboard.phoneStateFor("","desk-device").state,"idle");
assert.equal(dashboard.phoneStateFor("absent","absent"),null);
const releaseSecondMonitor = dashboard.subscribePhoneStates(event => secondMonitorEvents.push(event));
assert.equal(secondMonitorEvents[0].phones[0].state,"idle");
assert.equal(observers.length,1);
assert.equal(monitorBusRequests,1);
observers[0].listener({{kind:"delta",revision:1,phones:[{{endpoint_id:"desk",state:"ringing"}}],removed:[]}});
observers[0].listener({{kind:"delta",revision:0,phones:[{{endpoint_id:"desk",state:"idle"}}],removed:[]}});
assert.equal(secondMonitorEvents.at(-1).phones[0].state,"ringing");
// Full snapshots obey the current stream's order just like deltas.
observers[0].listener({{kind:"snapshot",revision:0,phones:[{{endpoint_id:"desk",state:"in_call"}}]}});
assert.equal(dashboard._phoneStates.get("desk").state,"ringing");
observers[0].listener({{kind:"snapshot",revision:2,phones:[{{endpoint_id:"desk",state:"in_call"}}]}});
assert.equal(dashboard._phoneStates.get("desk").state,"in_call");
observers[0].listener({{kind:"delta",revision:3,phones:[],removed:["desk"]}});
assert.equal(dashboard._phoneStates.size,0);
assert.equal(dashboard.phoneStateFor("desk","desk-device"),null);
releaseMonitor();
assert.equal(monitorUnsubscribed,0);
releaseSecondMonitor();
assert.equal(monitorUnsubscribed,1);
assert.equal(monitorBusStops,1);
assert.equal(dashboard._phoneStates.size,0);
assert.equal(dashboard._accountScopeSubscriptions.size,0);

// Losing a delta requires a new full snapshot; the old callback cannot revive state.
const reconnectEvents=[];
const releaseReconnecting=dashboard.subscribePhoneStates(event=>reconnectEvents.push(event));
await new Promise(resolve => setImmediate(resolve));
observers[1].listener({{kind:"snapshot",revision:0,phones:[]}});
observers[1].listener({{kind:"delta",revision:2,phones:[{{endpoint_id:"stale"}}]}});
await new Promise(resolve => setImmediate(resolve));
assert.equal(observers.length,3);
assert.equal(reconnectEvents.at(-1).kind,"reset");
observers[1].listener({{kind:"snapshot",revision:9,phones:[{{endpoint_id:"stale"}}]}});
assert.equal(dashboard._phoneStates.size,0);
observers[2].listener({{kind:"snapshot",revision:0,phones:[{{endpoint_id:"fresh",state:"idle"}}]}});
assert.equal(dashboard._phoneStates.has("fresh"),true);
releaseReconnecting();

// Runtime unload does not close HA's socket. One shared, nonsensitive HA
// lifecycle listener must recover all cards with a new revision stream.
const {{dashboardCanCall,ownerDeviceInfo}} = await import(
  pathToFileURL({json.dumps(str(ROOT / 'custom_components/voip_stack/frontend/voip-stack-dashboard-model.js'))})
);
const runtimeDashboard=new Engine();
const runtimeObservers=[], lifecycleObservers=[];
let lifecycleReleased=0, runtimeReleased=0;
const runtimeConnection={{
  subscribeEvents:()=>{{throw new Error("Generic custom events require HA admin");}},
  subscribeMessage:async(listener,request)=>{{
    if(request.type==="voip_stack/subscribe_call_events"){{
      lifecycleObservers.push({{listener,request}});
      return()=>{{lifecycleReleased++;}};
    }}
    runtimeObservers.push({{listener,request}});
    return()=>{{runtimeReleased++;}};
  }},
}};
runtimeDashboard.configure({{connection:runtimeConnection}});
let firstStore=runtimeDashboard.phoneStateSnapshot(), secondStore=runtimeDashboard.phoneStateSnapshot();
const selectedDevice="desk-device";
const releaseRuntimeOne=runtimeDashboard.subscribePhoneStates((_event,projection)=>{{firstStore=projection;}});
const releaseRuntimeTwo=runtimeDashboard.subscribePhoneStates((_event,projection)=>{{secondStore=projection;}});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(runtimeObservers.length,1);
assert.equal(lifecycleObservers.length,1);
assert.equal(lifecycleObservers[0].request.include_runtime_ready,true);
const freshPhone={{endpoint_id:"desk",device_id:selectedDevice,kind:"browser",state:"idle",availability:"available"}};
runtimeObservers[0].listener({{kind:"snapshot",revision:12,phones:[freshPhone]}});
runtimeObservers[0].listener({{kind:"closed",reason:"runtime_unloaded"}});
assert.equal(firstStore.ready,false);
assert.equal(secondStore.phones.size,0);
assert.equal(runtimeDashboard._phoneStateUnsub,null);
assert.equal(runtimeReleased,1);
runtimeObservers[0].listener({{kind:"snapshot",revision:99,phones:[{{endpoint_id:"retired"}}]}});
assert.equal(firstStore.phones.size,0);
// Readiness must refresh even when the old subscription never rejected.
runtimeDashboard._phoneStateFailed=false;
lifecycleObservers[0].listener({{event_type:"voip_stack.runtime_ready",data:{{}}}});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(runtimeObservers.length,2);
runtimeObservers[1].listener({{kind:"snapshot",revision:1,phones:[freshPhone]}});
assert.equal(firstStore.ready,true);
assert.equal(secondStore.revision,1);
assert.equal(firstStore,secondStore,"Both views read the same accepted runtime projection");
const owner=ownerDeviceInfo([freshPhone],firstStore.phones,selectedDevice);
assert.equal(owner.device_id,selectedDevice);
assert.equal(dashboardCanCall(owner,{{kind:"contact",name:"Support",state:"unknown"}},firstStore.ready),true);
assert.equal(runtimeDashboard._accountScopeSubscriptions.size,0);
runtimeObservers[1].listener({{kind:"closed",reason:"permissions_revoked"}});
assert.equal(firstStore.phones.size,0);
assert.equal(secondStore.ready,false);
assert.equal(lifecycleReleased,1);
runtimeDashboard.configure({{connection:runtimeConnection}});
lifecycleObservers[0].listener({{event_type:"voip_stack.runtime_ready",data:{{}}}});
runtimeDashboard._phoneStateReady();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(runtimeObservers.length,2,"revoked access must not enter a retry loop");
releaseRuntimeOne();releaseRuntimeTwo();
assert.equal(lifecycleReleased,1);

// A late bus rejection must not schedule retries after access was revoked.
const revokedPending=new Engine();
let rejectRevokedBus, revokedPhoneListener;
revokedPending.configure({{connection:{{subscribeMessage:(listener,request)=>{{
  if(request.type==="voip_stack/subscribe_call_events")return new Promise((_resolve,reject)=>{{rejectRevokedBus=reject;}});
  revokedPhoneListener=listener;
  return Promise.resolve(()=>{{}});
}}}}}});
const releaseRevokedPending=revokedPending.subscribePhoneStates(()=>{{}});
await new Promise(resolve=>setImmediate(resolve));
revokedPhoneListener({{kind:"closed",reason:"permissions_revoked"}});
rejectRevokedBus(new Error("access revoked before subscription acknowledgement"));
await new Promise(resolve=>setImmediate(resolve));
assert.equal(revokedPending._busSubscribeRetryTimer,null);
releaseRevokedPending();

// A subscription acknowledgement arriving after unload must be retired,
// without clearing or replacing the new generation's pending request.
const pendingDashboard=new Engine(), pendingObservers=[];
let acknowledgeOld, oldReleased=0;
pendingDashboard.configure({{connection:{{subscribeMessage:(listener,request)=>{{
  if(request.type==="voip_stack/subscribe_call_events")return Promise.resolve(()=>{{}});
  pendingObservers.push(listener);
  if(pendingObservers.length===1)return new Promise(resolve=>{{acknowledgeOld=resolve;}});
  return Promise.resolve(()=>{{}});
}}}}}});
const releasePendingDashboard=pendingDashboard.subscribePhoneStates(()=>{{}});
await new Promise(resolve=>setImmediate(resolve));
pendingObservers[0]({{kind:"closed",reason:"runtime_unloaded"}});
pendingDashboard._phoneStateReady();
await new Promise(resolve=>setImmediate(resolve));
acknowledgeOld(()=>{{oldReleased++;}});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(oldReleased,1);
assert.equal(pendingObservers.length,2);
pendingObservers[0]({{kind:"snapshot",revision:99,phones:[{{endpoint_id:"retired"}}]}});
assert.equal(pendingDashboard._phoneStates.size,0);
pendingObservers[1]({{kind:"snapshot",revision:1,phones:[freshPhone]}});
assert.equal(pendingDashboard._phoneStates.has("desk"),true);
releasePendingDashboard();

// Removing the final card must preserve the presence lease of its active call.
const ownedView = new Engine();
let viewUnsubscribe=0;
ownedView._busConnection={{subscribeMessage:async()=>()=>{{viewUnsubscribe++;}}}};
const releaseView=ownedView.subscribeAccountState(()=>{{}},{{endpoint_id:"desk"}});
await new Promise(resolve => setImmediate(resolve));
ownedView.retainLocalMedia("view-call","desk");
releaseView();
assert.equal(viewUnsubscribe,0);
assert.equal(ownedView.localMediaCallIdFor("desk"),"view-call");
ownedView.releaseLocalMedia("view-call","desk");
assert.equal(viewUnsubscribe,0,'Ending media does not withdraw the live document');
assert.equal(ownedView._accountScopeSubscriptions.size,1);
ownedView._documentContacts.dispose();
ownedView._releaseUnusedAccountScopes();
assert.equal(viewUnsubscribe,2,'Document disposal releases presence and its state stream');
assert.equal(ownedView._accountScopeSubscriptions.size,0);

// Permission preflight may take time: never answer the next caller by accident.
const guarded = new Engine();
const guardedOwner={{device_id:"desk-device",endpoint_id:"desk",browser_client:true}};
let guardedState={{endpoint_id:"desk",call_id:"incoming-A",state:"ringing"}};
let guardedCommands=0;
guarded._hass={{callWS:async()=>guardedState,callService:async()=>{{guardedCommands++;}}}};
guarded.prepareAudioCall=async()=>{{guardedState={{endpoint_id:"desk",call_id:"incoming-B",state:"ringing"}};}};
await assert.rejects(guarded.dashboardAnswer(guardedOwner,{{call_id:"incoming-A"}}),
  error => error.constructor.name === "AudioSetupSupersededError");
assert.equal(guardedCommands,0);
assert.equal(guarded.localMediaCallIdFor("desk"),"");
assert.equal(guarded._phoneCommands.pendingCount,0);
assert.equal(guarded._mediaIntent,null);

// A pending application and an outbound provisional response are not offers
// the calling browser can answer, even if their shared session says ringing.
for (const patch of [{{direction:"outgoing",role:"caller"}},{{direction:"incoming",can_answer:false}}]) {{
  guardedState={{endpoint_id:"desk",call_id:"incoming-A",state:"ringing",...patch}};
  let prepares=0;
  guarded.prepareAudioCall=async()=>{{prepares++;}};
  await assert.rejects(guarded.dashboardAnswer(guardedOwner,{{call_id:"incoming-A"}}),/no longer ringing/);
  await assert.rejects(guarded.dashboardTerminate("decline",guardedOwner,{{call_id:"incoming-A"}}),/no longer ringing/);
  assert.equal(prepares,0);
  assert.equal(guardedCommands,0);
}}

// A callee can answer before the originate service returns to the browser.
const immediate = new Engine();
const immediateOwner={{device_id:"fast-device",endpoint_id:"fast",browser_client:true}};
let immediateResumes=0;
immediate._hass={{callWS:async()=>({{endpoint_id:"fast",device_id:"fast-device",state:"idle"}})}};
immediate.prepareAudioCall=async()=>{{}};
immediate.resumeSession=async()=>{{immediateResumes++;}};
immediate._phoneCommands.startPrepared=async()=>{{
  immediate.retainLocalMedia("fast-call","fast");
  immediate._onAccountState({{endpoint_id:"fast",device_id:"fast-device",state:"in_call",call_id:"fast-call",
    can_attach_media:true,media_owner:"self"}});
  return {{state:"calling",call_id:"fast-call"}};
}};
await immediate.dashboardStartCall(immediateOwner,{{extension:"101"}});
assert.equal(immediateResumes,1,"A committed answer must attach media after the command gate releases");

// Selected rows send public addresses independently of their display labels.
// Exercise the real dashboard and originate methods, including their wire payload.
const namedSessionBackup=new Map(session);
for (const browser of [false,true]) {{
  for (const [target,expected] of [
    [{{name:" Shadow destination ",extension:"101",number:"202"}},"101"],
    [{{name:"Casa", device_id:"54da57478a40e69420df7586730f6706", endpoint_id:"account:home", extension:"101"}},"101"],
    [{{id:"alice",name:"Kitchen",extension:"201",metadata:{{endpoint_kind:"sip_account"}}}},"alice"],
    [{{id:"bob",name:"Kitchen",extension:"202",metadata:{{endpoint_kind:"sip_account"}}}},"bob"],
    [{{id:"alice",name:"Kitchen",metadata:{{endpoint_kind:"sip_account",endpoint_id:"account:opaque"}}}},"alice"],
    [{{name:"Saved contact",number:"+12025550123"}},"+12025550123"],
    [{{name:"Saved contact",number:"+12025550124"}},"+12025550124"],
    [{{name:"SIP contact",sip_uri:"sip:external@pbx.example"}},"sip:external@pbx.example"],
    [{{id:"queue:opaque",name:"Reception",metadata:{{virtual_endpoint:"queue"}}}},"Reception"],
    [{{id:"group:opaque",name:"Ring",extension:"601",metadata:{{group_type:"ring"}}}},"601"],
    [{{id:"conference:opaque",name:"Conference",metadata:{{group_type:"conference"}}}},"Conference"],
    [{{name:"101",extension:"202"}},"202"],
    [{{name:"  ",extension:"101"}},"101"],
    [{{extension:" ",number:"202"}},"202"],
  ]) {{
    session.clear();
    const named=new Engine();const sent=[];
    const who={{device_id:"named-device",endpoint_id:"named",browser_client:browser}};
    named._phoneStates.set("named",{{state:"idle",calls:[]}});
    named.prepareAudioCall=async()=>{{}};
    named._hass={{callWS:async request=>{{
      if(request.type==="call_service")sent.push(request.service_data);
      return {{endpoint_id:"named",device_id:"named-device",state:"idle"}};
    }},callService:async(domain,service,data)=>{{sent.push(data);return {{}};}}}};
    await named.dashboardStartCall(who,target);
    assert.equal(sent.length,1);
    assert.equal(sent[0].destination,expected,`Public address browser=${{browser}}`);
    assert.equal(sent[0].device_id,"named-device");
  }}
}}
session.clear();
const manualDial=new Engine();let manualRequest;
manualDial._hass={{callWS:async request=>{{manualRequest=request;return {{state:"idle",device_id:"manual-device",endpoint_id:"manual"}};}}}};
await manualDial.startAccountCall({{name:"101",manual:true}},{{device_id:"manual-device",endpoint_id:"manual"}},{{callee:"101"}});
assert.equal(manualRequest.service_data.destination,"101","Explicit keypad numbers retain their own meaning");
for (const destination of ["Kitchen", "alice", "sip:MiXeD%20User@pbx.example;transport=tcp", "*42#"]) {{
  await manualDial.startAccountCall(destination,{{device_id:"manual-device",endpoint_id:"manual"}});
  assert.equal(manualRequest.service_data.destination,destination,"Manual strings retain their spelling and alias meaning");
}}
session.clear();for(const [key,value] of namedSessionBackup)session.set(key,value);

const fullVideoSnapshot={{capabilities:["audio","video"],video_camera_send_enabled:true,send_video:false}};
assert.deepEqual(cardModel.browserOutgoingVideoIntent(fullVideoSnapshot,{{manual:true}},{{sendVideo:true,receiveVideo:false}}),
  {{sendVideo:true,receiveVideo:false}},"Explicit card overrides retain their meaning");
assert.deepEqual(cardModel.browserOutgoingVideoIntent({{...fullVideoSnapshot,send_video:true}},null,{{sendVideo:false}}),
  {{sendVideo:false,receiveVideo:true}},"Unknown targets preserve the normal card's receive capability");
const outboundSessionBackup=new Map(session);session.clear();
// Dashboard outbound video uses the same account and target policy as a phone card.
for (const [patch,target,wantSend,wantReceive] of [
  [{{}},{{kind:"esphome",extension:"104",capabilities:["audio","video"]}},true,true],
  [{{send_video:false}},{{extension:"104"}},true,true],
  [{{video_camera_send_enabled:false}},{{extension:"104"}},false,true],
  [{{capabilities:["audio"]}},{{extension:"104"}},false,false],
  [{{}},{{extension:"104",capabilities:["audio"]}},false,false],
  [{{}},{{extension:"104",sip_video_codec:""}},false,false],
  [{{}},{{extension:"104",sip_video_codec:null,capabilities:["audio"]}},true,true],
  [{{}},{{extension:"104",sip_video_codec:"jpeg"}},true,true],
  [{{}},{{name:"104",manual:true,capabilities:["audio"]}},true,true],
]) {{
  const outgoing=new Engine();const sent=[];let permissions=0;
  outgoing.setCameraSendPreference(true);
  const owner={{device_id:"outgoing-device",endpoint_id:"outgoing",browser_client:true}};
  let snapshot={{...owner,state:"idle",send_video:true,video_camera_send_enabled:true,capabilities:["audio","video"],...patch}};
  outgoing.prepareAudioCall=async()=>{{}};
  outgoing.prepareVideoCameraPermission=async()=>{{permissions++;return true;}};
  outgoing._hass={{callWS:async request=>{{
    if(request.type==="call_service"){{sent.push(request.service_data);return {{...snapshot,state:"idle"}};}}
    return snapshot;
  }}}};
  await outgoing.dashboardStartCall(owner,target);
  assert.equal(sent[0].send_video,wantSend);
  assert.equal(sent[0].receive_video,wantReceive);
  assert.equal(permissions,0,"Outgoing commands never wait for optional camera capture");
}}
// Decisions use the newest selected-account snapshot after required audio
// preparation. Camera denial remains local to optional video acquisition.
for (const changed of ["before-audio","camera-revoked","preference-off","permission-denied","busy"]) {{
  const outgoing=new Engine();const sent=[];let permissions=0;
  outgoing.setCameraSendPreference(changed!=="before-audio");
  const owner={{device_id:"fresh-device",endpoint_id:"fresh",browser_client:true,send_video:true}};
  let snapshot={{...owner,state:"idle",send_video:changed==="before-audio"?false:true,
    video_camera_send_enabled:true,capabilities:["audio","video"]}};
  outgoing.prepareAudioCall=async()=>{{
    if(changed==="before-audio")outgoing.setCameraSendPreference(true);
    if(changed==="camera-revoked")snapshot={{...snapshot,video_camera_send_enabled:false}};
    if(changed==="preference-off")outgoing.setCameraSendPreference(false);
    if(changed==="busy")snapshot={{...snapshot,state:"in_call",call_id:"newer-call"}};
  }};
  outgoing.prepareVideoCameraPermission=async()=>{{permissions++;return changed!=="permission-denied";}};
  outgoing._hass={{callWS:async request=>{{
    if(request.type==="call_service"){{sent.push(request.service_data);return {{...snapshot,state:"idle"}};}}
    return snapshot;
  }}}};
  if(changed==="busy"){{
    await assert.rejects(outgoing.dashboardStartCall(owner,{{extension:"104"}}),/already busy/);
    assert.equal(sent.length,0);
  }}else{{
    await outgoing.dashboardStartCall(owner,{{extension:"104"}});
    assert.equal(sent[0].send_video,["before-audio","permission-denied"].includes(changed));
    assert.equal(sent[0].receive_video,true);
  }}
  assert.equal(permissions,0);
  assert.equal(outgoing._phoneCommands.pendingCount,0);
  assert.equal(outgoing._mediaIntent,null);
}}

session.clear();for(const [key,value] of outboundSessionBackup)session.set(key,value);

// A retained backend scope must also consume an answer after the last view
// unmounts. Keeping browser presence alone does not attach the call's audio.
const unmounted = new Engine();
let unmountedResumes = 0;
const releaseUnmounted = unmounted.subscribeAccountState(() => {{}}, {{device_id:"unmounted-device"}});
unmounted._snapshotStore.remember({{
  endpoint_id:"unmounted-desk",device_id:"unmounted-device",state:"calling",call_id:"unmounted-call",
}});
unmounted.retainLocalMedia("unmounted-call","unmounted-desk");
unmounted.resumeSession = async (owner, deviceId, state) => {{
  assert.equal(owner.endpoint_id,"unmounted-desk");
  assert.equal(deviceId,"unmounted-device");
  assert.equal(state.call_id,"unmounted-call");
  unmountedResumes++;
}};
releaseUnmounted();
assert.equal(unmounted._accountSubscribers.size,0);
assert.equal(unmounted._accountScopeSubscriptions.size,1);
unmounted._onAccountState({{
  endpoint_id:"unmounted-desk",device_id:"unmounted-device",state:"in_call",call_id:"unmounted-call",
  can_attach_media:true,media_owner:"self",
}}, {{device_id:"unmounted-device"}});
await new Promise(resolve => setTimeout(resolve,0));
assert.equal(unmountedResumes,1,"An answer after dashboard unmount must attach media exactly once");

// The document applies the saved microphone choice with or without a view.
const preferred = new Engine();
preferred.retainLocalMedia("preferred-call","preferred-desk");
const preferredAttachments=[];
preferred.resumeSession=async(owner)=>{{preferredAttachments.push(owner.microphone_anti_alias);}};
const releasePreferred=preferred.subscribeAccountState((snapshot)=>{{
  assert.equal(snapshot.endpoint_id,"preferred-desk");
}},{{device_id:"preferred-device"}});
storage.set("voip_microphone_anti_alias_preferred-device","false");
preferred._onAccountState({{endpoint_id:"preferred-desk",device_id:"preferred-device",call_id:"preferred-call",state:"in_call",
  can_attach_media:true,media_owner:"self"}});
await new Promise(resolve=>setTimeout(resolve,0));
assert.deepEqual(preferredAttachments,[false]);
releasePreferred();
preferred._onAccountState({{endpoint_id:"preferred-desk",device_id:"preferred-device",call_id:"preferred-call",state:"in_call",
  can_attach_media:true,media_owner:"self"}});
await new Promise(resolve=>setTimeout(resolve,0));
assert.deepEqual(preferredAttachments,[false,false],"An unmounted phone keeps its saved filtering preference");
"""
    completed = subprocess.run(
        [
            "node",
            "--no-warnings",
            "--experimental-vm-modules",
            "--input-type=module",
            "-e",
            script,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_browser_media_model_enforces_pcm_and_sdp_directions() -> None:
    script = rf"""
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";
const model = await import(pathToFileURL({json.dumps(str(MEDIA_MODEL))}));

assert.deepEqual(model.parsePcmFormat("48000:s16le:2:20"), {{
  sampleRate: 48000, pcmFormat: "s16le", channels: 2, frameMs: 20,
}});
for (const frameMs of [2.5, 15, 32, 40]) {{
  assert.deepEqual(model.parsePcmFormat(`48000:s16le:1:${{frameMs}}`), {{
    sampleRate: 48000, pcmFormat: "s16le", channels: 1, frameMs,
  }});
}}
assert.equal(model.parsePcmFormat("22050:s24le:2:20").sampleRate, 22050);
assert.equal(model.parsePcmFormat("50000:s16le:1:1.1").frameMs, 1.1);
assert.equal(model.pcmFrameSamples(50000, 1.1), 55);
assert.throws(() => model.parsePcmFormat("50000:s16le:1:1.10000001"), /whole PCM frames/);
for (const token of ["192001:s16le:1:20", "0:s16le:1:20", "16000.5:s16le:1:20", "48000:s16le:1:1001", "48000:s16le:1:0", "48000:s16le:1:NaN"]) {{
  assert.throws(() => model.parsePcmFormat(token));
}}
assert.throws(() => model.parsePcmFormat("48000:f32le:2:20"), /unsupported PCM/);
assert.throws(() => model.parsePcmFormat("44100:s16le:2:16"), /whole PCM frames/);
assert.deepEqual(model.resolveSessionFormats({{
  selected_tx_format: "16000:s16le:1:10",
  selected_rx_format: "48000:s24le_in_s32:2:20",
}}), {{
  tx: {{ sampleRate: 16000, pcmFormat: "s16le", channels: 1, frameMs: 10 }},
  rx: {{ sampleRate: 48000, pcmFormat: "s24le_in_s32", channels: 2, frameMs: 20 }},
}});
assert.throws(() => model.resolveSessionFormats({{ tx_format: "16000:s16le:1:10" }}), /missing/);

assert.deepEqual(model.desiredAudioPaths("full_duplex", "sendrecv"), {{ capture: true, playback: true }});
assert.deepEqual(model.desiredAudioPaths("full_duplex", "sendonly"), {{ capture: true, playback: false }});
assert.deepEqual(model.desiredAudioPaths("full_duplex", "recvonly"), {{ capture: false, playback: true }});
assert.deepEqual(model.desiredAudioPaths("full_duplex", "inactive"), {{ capture: false, playback: false }});
assert.deepEqual(model.desiredAudioPaths("mic_only", "sendrecv"), {{ capture: false, playback: true }});
assert.deepEqual(model.desiredAudioPaths("speaker_only", "sendrecv"), {{ capture: true, playback: false }});
assert.deepEqual(model.desiredAudioPaths("unsupported", "sendrecv"), {{ capture: true, playback: true }});

const format = model.parsePcmFormat("48000:s16le:2:20");
assert.equal(model.sameAudioFormat(format, {{ ...format }}), true);
assert.equal(model.sameAudioFormat(format, {{ ...format, channels: 1 }}), false);
"""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_account_session_model_isolates_logical_phone_state() -> None:
    script = rf"""
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";
const model = await import(pathToFileURL({json.dumps(str(SESSION_MODEL))}));

assert.deepEqual(model.normaliseAccountSelector({{}}), {{
  endpoint_id: "", device_id: "",
}});
assert.deepEqual(model.normaliseAccountSelector({{ device_id: " kiosk " }}), {{
  endpoint_id: "", device_id: "kiosk",
}});
assert.equal(model.accountScopeKey({{ endpoint_id: "kitchen" }}), "endpoint:kitchen");
assert.equal(model.accountScopeKey({{ device_id: "kiosk" }}), "device:kiosk");
assert.equal(model.accountScopeKey({{}}), "preferred");
assert.equal(model.accountStateMatches(
  {{ endpoint_id: "default", device_id: "preferred-device", call_id: "P" }},
  {{}},
), true);
assert.equal(model.accountStateMatches(
  {{ call_id: "identity-missing" }},
  {{}},
), false);

assert.equal(model.accountStateMatches(
  {{ endpoint_id: "kitchen", call_id: "K" }},
  {{ endpoint_id: "kitchen" }},
), true);
assert.equal(model.accountStateMatches(
  {{ endpoint_id: "default", call_id: "D" }},
  {{ endpoint_id: "kitchen" }},
), false);
assert.equal(model.accountStateMatches(
  {{ call_id: "legacy" }},
  {{ endpoint_id: "default" }},
), false);
assert.equal(model.accountStateMatches(
  {{ call_id: "legacy" }},
  {{ endpoint_id: "kitchen" }},
), false);
assert.equal(model.accountStateMatches(
  {{ endpoint_id: "kitchen", endpoint_device_id: "device-kitchen" }},
  {{ device_id: "device-kitchen" }},
), true);
assert.equal(model.accountStateMatches(
  {{ endpoint_id: "kitchen", endpoint_device_id: "device-kitchen" }},
  {{ device_id: "device-hall" }},
), false);
"""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_replaces_successor_adoption_requires_owned_predecessor_and_native_client_guard(tmp_path):
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const storage=()=>{const v=new Map();return {getItem:k=>v.get(k)||null,setItem:(k,x)=>v.set(k,String(x)),removeItem:k=>v.delete(k)}};
globalThis.sessionStorage=storage();globalThis.localStorage=storage();
globalThis.window={location:{protocol:'https:',host:'ha.example'},addEventListener(){},setTimeout,clearTimeout,setInterval,clearInterval};
Object.defineProperty(globalThis,'navigator',{value:{mediaDevices:{}},configurable:true});
const {voipStackEngine:engine}=await import(pathToFileURL(ENGINE));
let calls=0,resumed=[];
const proof={previous_call_id:'old-consultation',endpoint_id:'casa'};
const state={endpoint_id:'casa',device_id:'browser-casa',call_id:'new-dialog',state:'in_call',can_attach_media:true,media_handoff:proof};
engine.rememberAccountState(state);
let authorized={...state,media_owner:'self'};
engine._hass={callWS:async request=>{calls++;assert.equal(request.media_client_id,engine.mediaClientId);return authorized;}};
engine.resumeSession=async (...args)=>resumed.push(args);
assert.equal(await engine._adoptAccountReplacement(state),false);
assert.equal(calls,0,'A spectator has no predecessor claim and cannot request adoption');
assert.equal(engine.tryRetainAuthorizedMedia('new-dialog','casa'),false,
  'Generic recovery must not give an observer a replacement claim');
engine._snapshotStore.clear();
engine.rememberAccountState(state);
engine.retainLocalMedia('old-consultation','casa');
assert.equal(await engine._adoptAccountReplacement({...state,media_handoff:{...proof,endpoint_id:'foreign'}}),false);
assert.equal(calls,0);
authorized={...state,media_owner:'other'};
assert.equal(await engine._adoptAccountReplacement(state),false);
assert.equal(engine.localMediaCallIdFor('casa'),'old-consultation');
authorized={...state,call_id:'unrelated',media_owner:'self'};
assert.equal(await engine._adoptAccountReplacement(state),false);
// The unrelated authoritative query replaces the observed account state;
// a later server offer must restore this handoff before it can be adopted.
engine.rememberAccountState(state);
authorized={...state,media_owner:'self'};
assert.equal(await engine._adoptAccountReplacement(state),true);
assert.equal(engine.localMediaCallIdFor('casa'),'new-dialog');
assert.equal(resumed.length,1);assert.equal(resumed[0][2].call_id,'new-dialog');
assert.equal(await engine._adoptAccountReplacement(state),false,'A replay cannot adopt twice');
engine.releaseLocalMedia('new-dialog','casa');
// The local hint follows committed call correlation immediately. A mounted
// card still cannot attach media before its exact document grant is confirmed.
const mounted=()=>{};
engine._accountSubscribers.add(mounted);
engine._accountSubscriberSelectors.set(mounted,{endpoint_id:'casa'});
engine.rememberAccountState(state);
engine.retainLocalMedia('old-consultation','casa');
let completeGuard;
engine._hass.callWS=()=>new Promise(resolve=>{completeGuard=resolve;});
const adopting=engine._adoptAccountReplacement(state);
assert.equal(typeof completeGuard,'function');
assert.equal(engine.localMediaCallIdFor('casa'),'new-dialog');
assert.equal(resumed.length,1,'A recovery hint alone cannot request replacement media');
assert.equal(engine._ws,null);
completeGuard({...state,media_owner:'self'});
assert.equal(await adopting,true);
assert.equal(resumed.length,2);
assert.equal(resumed[1][2].call_id,'new-dialog');
engine.releaseLocalMedia('new-dialog','casa');
'''.replace("ENGINE", json.dumps(str(ENGINE)))
    completed = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                               check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_outgoing_receive_video_is_explicit_and_independent_from_camera_send():
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const storage=()=>{const v=new Map();return {getItem:k=>v.get(k)||null,setItem:(k,x)=>v.set(k,String(x)),removeItem:k=>v.delete(k)}};
globalThis.sessionStorage=storage();globalThis.localStorage=storage();
globalThis.window={location:{protocol:'https:',host:'ha.example'},addEventListener(){},setTimeout,clearTimeout,setInterval,clearInterval};
Object.defineProperty(globalThis,'navigator',{value:{mediaDevices:{}},configurable:true});
const {voipStackEngine:engine}=await import(pathToFileURL(ENGINE));
const requests=[];
engine._hass={callWS:async request=>{requests.push(request.service_data);return {state:'idle',device_id:'browser-device',endpoint_id:'Desk'};}};
const source={device_id:'browser-device',endpoint_id:'Desk',capabilities:['audio','video']};
for(const [intent,expected] of [
 [{},{receive_video:true,send_video:false}],
 [{receiveVideo:true,sendVideo:false},{receive_video:true,send_video:false}],
 [{receiveVideo:false,sendVideo:true},{receive_video:false,send_video:true}],
 [{receiveVideo:true,sendVideo:true},{receive_video:true,send_video:true}],
 [{sendVideo:true},{receive_video:true,send_video:true}],
]){
 await engine.startAccountCall('Caffè @ Office',source,intent);
 const actual=requests.at(-1);
 assert.equal(actual.destination,'Caffè @ Office');
 assert.equal(actual.receive_video,expected.receive_video);
 assert.equal(actual.send_video,expected.send_video);
}
'''.replace("ENGINE", json.dumps(str(ENGINE)))
    result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout
