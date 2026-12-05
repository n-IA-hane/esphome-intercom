"""Audio backend reconnection preserves video only for the same call occurrence."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.js_runtime
ENGINE = (
    Path(__file__).resolve().parents[1]
    / "custom_components/voip_stack/frontend/voip-stack-engine.js"
)
AUDIO_PLATFORM = Path(__file__).parent / "support/audio_worker_platform.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
@pytest.mark.parametrize(
    "change",
    ["same", "account", "call", "generation", "generation-open", "unknown-generation"],
)
def test_audio_reconnect_keeps_only_the_same_video_occurrence(change):
    script = r"""
import assert from 'node:assert/strict';
import {pathToFileURL}from'node:url';
import {installAudioWorkerPlatform} from PLATFORM;
const storage=()=>{const data=new Map();return{getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,String(v)),removeItem:k=>data.delete(k)}};
globalThis.sessionStorage=storage();globalThis.localStorage=storage();
globalThis.window={location:{protocol:'https:',host:'ha.example'},addEventListener(){},setTimeout,clearTimeout,setInterval,clearInterval};
Object.defineProperty(globalThis,'navigator',{value:{mediaDevices:{addEventListener(){},removeEventListener(){},enumerateDevices:async()=>[]}},configurable:true});
class Socket{
 static OPEN=1;static CONNECTING=0;
 constructor(url){this.url=url;this.readyState=0;queueMicrotask(()=>{this.readyState=1;this.onopen?.();this.onmessage?.({data:JSON.stringify({state:'in_call',tx_format:'48000:s16le:2:20',rx_format:'48000:s16le:2:20',media_transport:'local_websocket'})})})}
 close(){this.readyState=3;this.onclose?.()}send(){}
}
globalThis.WebSocket=Socket;
installAudioWorkerPlatform();
const {voipStackEngine:engine}=await import(pathToFileURL(ENGINE));
const change=CHANGE;
const old={endpoint:'retained',call:'parked-call',generation:7};
const wanted={...old};
if(change==='account')wanted.endpoint='different-account';
if(change==='call')wanted.call='different-call';
if(change==='generation'||change==='generation-open')wanted.generation=8;
if(change==='unknown-generation')wanted.generation=0;
engine.retainLocalMedia(old.call,old.endpoint);engine.retainLocalMedia(wanted.call,wanted.endpoint);
engine._endpointId=old.endpoint;engine._deviceId='device';engine._callId=old.call;engine._callGeneration=old.generation;
engine._ws=change==='generation-open'?{readyState:Socket.OPEN,close(){this.readyState=3}}:null;engine._lastSessionPayload={tx_format:'48000:s16le:1:10',rx_format:'48000:s16le:1:10'};
const video={active:true,callId:old.call,endpointId:old.endpoint,generation:11,closes:0,
 async close(){this.active=false;this.closes++;this.generation++}};
engine._video=video;engine._videoAttachGeneration=19;
const activeVideoScopes=[];engine.addEventListener('state',()=>{if(video.active)activeVideoScopes.push({call:engine._callId,endpoint:engine._endpointId,generation:engine._callGeneration})});
engine._wsUrl=async()=>'/api/voip_stack/ws';
const hello=await engine._connect('device',wanted.call,wanted.endpoint,wanted.generation);
assert.equal(hello.media_transport,'local_websocket');assert.equal(hello.tx_format,'48000:s16le:2:20');
if(change==='same'){
 assert.equal(video.closes,0,'An audio-only reconnect must not stop the active camera/decoder');
 assert.ok(activeVideoScopes.every(scope=>scope.call===old.call&&scope.endpoint===old.endpoint&&scope.generation===old.generation),'A preserved video lease cannot observe a cleared logical call identity');
 assert.equal(video.generation,11);assert.equal(engine._videoAttachGeneration,19);assert.equal(video.active,true);
}else{
 assert.equal(video.closes,1,'A different or unproven call occurrence must close old video');
 assert.equal(video.generation,12);assert.equal(engine._videoAttachGeneration,20);
}
await engine.close('test_cleanup');
""".replace("ENGINE", json.dumps(str(ENGINE))).replace("CHANGE", json.dumps(change)).replace("PLATFORM", json.dumps(AUDIO_PLATFORM.as_uri()))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
