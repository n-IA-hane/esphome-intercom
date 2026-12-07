"""Observe real media owners and scheduled callbacks across repeated call teardown.

Node controls the browser host APIs; this is not a compositor/GPU benchmark.
"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
AUDIO_PLATFORM = Path(__file__).parent / "support/audio_worker_platform.mjs"
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("playback", [False, True])
def test_audio_meter_callbacks_retire_with_audio_graph(playback, tmp_path):
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const frames=new Map();let serial=0, now=0, reads=0, closes=0, disconnects=0;
const {installAudioWorkerPlatform,createAudioTransport}=await import(PLATFORM);
globalThis.requestAnimationFrame=callback=>{const id=++serial;frames.set(id,callback);return id;};
globalThis.cancelAnimationFrame=id=>frames.delete(id);
const tick=()=>{now+=1000/60;const queued=[...frames];frames.clear();for(const [,fn] of queued)fn(now);};
class AudioNode {
  constructor(){this.port={onmessage:null};}
  connect(other){return other;}
  disconnect(){disconnects++;}
}
class AudioContext {
  constructor(){this.state='running';this.destination={};this.audioWorklet={addModule:async()=>{}};}
  createAnalyser(){const analyser=new AudioNode();analyser.getFloatTimeDomainData=data=>{reads++;data.fill(.1);};return analyser;}
  async close(){this.state='closed';closes++;}
}
globalThis.AudioWorkletNode=AudioNode;
globalThis.window={AudioContext,setTimeout,clearTimeout};
installAudioWorkerPlatform();
const {BrowserAudioSession}=await import(pathToFileURL(FRONTEND+'/voip-stack-audio-session.js'));
const levels=[];
const audio=new BrowserAudioSession({getPreference:()=>'',captureEnabled:()=>false,
  getTransportPolicy:()=>({send:false,receive:PLAYBACK,muted:false}),
  onPlaybackStats(){},onLevel:level=>levels.push(level)});
const format={pcmFormat:'s16le',sampleRate:16000,channels:1,frameMs:20};
const transport=await createAudioTransport({close(){}},
  {tx_format:'16000:s16le:1:20',rx_format:'16000:s16le:1:20'});
assert.equal(frames.size,0,'An idle audio owner schedules no frame loop');
for(let call=0;call<30;call++){
  await audio.setup({capture:false,playback:PLAYBACK,formats:{tx:format,rx:format},microphoneAntiAlias:false,
      transport,agreement:transport.agreement},
    {assertCurrent(){},activate(){}});
  assert.equal(frames.size,Number(PLAYBACK));
  const readStart=reads;
  for(let frame=0;frame<120;frame++){tick();assert.equal(frames.size,Number(PLAYBACK),'Only one meter callback may survive a frame');}
  if(PLAYBACK)assert(reads>readStart,'The test actually samples the production analyser');
  const disposed=audio.detach();
  assert.equal(frames.size,0,'Synchronous detach cancels the meter before asynchronous context.close');
  await audio.dispose(disposed);
  const quiet=reads;
  for(let frame=0;frame<120;frame++)tick();
  assert.equal(reads,quiet,'No analyser work continues between calls');
  assert.equal(audio.playbackAnalyser,null);
  assert.equal(audio._levelFrame,0);
  assert.equal(audio.level,0);
}
assert.equal(closes,PLAYBACK?30:0,'Each real test graph is disposed once');
assert.equal(disconnects,PLAYBACK?60:0,'Both playback and analyser disconnect');
await transport.close();
console.log(JSON.stringify({playback:PLAYBACK,calls:30,remainingFrameCallbacks:frames.size,
  analyserReads:reads,closedContexts:closes,disconnectedNodes:disconnects}));
'''.replace("FRONTEND", json.dumps(str(FRONTEND))).replace("PLAYBACK", json.dumps(playback)).replace("PLATFORM", json.dumps(AUDIO_PLATFORM.as_uri()))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / "media-owners.json").write_text(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("retire", ["no_canvas", "canvas_detached", "close_before_paint", "close_after_paint"])
def test_video_frames_and_presentation_callbacks_have_bounded_owners(retire, tmp_path):
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const callbacks=new Map();let serial=0, draws=0, closed=0, made=0;
globalThis.requestAnimationFrame=callback=>{const id=++serial;callbacks.set(id,callback);return id;};
globalThis.cancelAnimationFrame=id=>callbacks.delete(id);
globalThis.window={setTimeout,clearTimeout};
const paint=()=>{const pending=[...callbacks.values()];callbacks.clear();for(const callback of pending)callback();};
const {BrowserVideoReceiver}=await import(pathToFileURL(FRONTEND+'/voip-stack-video-receiver.js'));
const stats=new Proxy({},{get:(target,key)=>target[key]||0,set:(target,key,value)=>(target[key]=value,true)});
const receiver=new BrowserVideoReceiver({sessionGeneration:()=>1,receiveContract:()=>({clockRate:90000}),
  readStats:()=>stats,notify(){},requestKeyFrame(){},onDisabled(){}});
const canvas={width:160,height:120,getContext:()=>({drawImage(){draws++;}})};
function frame(timestamp){made++;let disposed=false;return{timestamp,displayWidth:160,displayHeight:120,
  close(){assert(!disposed,'A decoded frame must be closed exactly once');disposed=true;closed++;}};}
assert.equal(callbacks.size,0);
for(let call=0;call<30;call++){
  receiver.setCanvas(RETIRE==='no_canvas'?null:canvas);
  for(let n=1;n<=20;n++)receiver._queueDecodedFrame(frame(call*1000+n));
  assert.equal(callbacks.size,RETIRE==='no_canvas'?0:1,'A burst coalesces into at most one presentation');
  if(RETIRE==='canvas_detached')receiver.setCanvas(null);
  if(RETIRE==='close_before_paint')receiver._cleanupReceiver();
  paint();
  assert.equal(callbacks.size,0,'Painting does not create a self-sustaining frame loop');
  receiver._cleanupReceiver();
  assert.equal(closed,made,'All frames are disposed at call end');
  assert.equal(receiver._pendingRenderedFrame,null);
  assert.equal(receiver._renderFrameHandle,0);
}
assert.equal(draws,RETIRE==='close_after_paint'?30:0);
assert.equal(made,600);assert.equal(closed,600);
console.log(JSON.stringify({retire:RETIRE,calls:30,decodedFrames:made,closedFrames:closed,
  paintedFrames:draws,remainingFrameCallbacks:callbacks.size}));
'''.replace("FRONTEND", json.dumps(str(FRONTEND))).replace("RETIRE", json.dumps(retire))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / "media-owners.json").write_text(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("outcome", ["success", "stale_call", "microphone_denied"])
def test_dashboard_pickup_wire_scope_and_failure_release(browser, outcome):
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const storage=()=>{const values=new Map();return{getItem:key=>values.get(key)||null,
  setItem:(key,value)=>values.set(key,String(value)),removeItem:key=>values.delete(key)};};
globalThis.localStorage=storage();globalThis.sessionStorage=storage();
globalThis.window={location:{protocol:'https:',host:'ha.example'},addEventListener(){},
  setTimeout,clearTimeout,setInterval,clearInterval};
Object.defineProperty(globalThis,'navigator',{value:{mediaDevices:{}},configurable:true});
const {voipStackEngine:engine}=await import(pathToFileURL(FRONTEND+'/voip-stack-engine.js'));
const owner={device_id:'canonical-selected-device',endpoint_id:'selected-account',browser_client:BROWSER};
const target={device_id:'other-device',endpoint_id:'other-account'};
const candidate={pickup_available:true,id:'ringing-dialog',generation:17,leg_id:'ringing-leg'};
const requests=[];let prepares=0,snapshotReads=0,cameraRequests=0;
engine._phoneStates.set(owner.endpoint_id,{state:'idle',calls:[]});
engine.prepareAudioCall=async()=>{prepares++;if(OUTCOME==='microphone_denied')throw Error('Microphone denied');};
engine.prepareVideoCameraPermission=async()=>{cameraRequests++;throw Error('Pickup must not silently enable camera');};
// The SIP/media boundary is covered separately. This test observes the actual
// public command payload, command ownership, and the resulting selected call.
engine.resumeSession=async(_info,device,snapshot)=>{
  assert.equal(device,owner.device_id);assert.equal(snapshot.call_id,candidate.id);return true;
};
engine._hass={callWS:async request=>{
  if(request.type==='call_service'){
    requests.push(request);
    if(OUTCOME==='stale_call')throw Error('This call is no longer available');
    return {response:{success:true}};
  }
  snapshotReads++;
  const committed=requests.length>0&&OUTCOME==='success';
  return {...owner,state:committed?'in_call':'idle',call_id:committed?candidate.id:'',
    generation:17,can_attach_media:committed,media_owner:committed?'self':'available'};
}};
const denied=OUTCOME==='stale_call'||(BROWSER&&OUTCOME==='microphone_denied');
if(denied)await assert.rejects(engine.dashboardPickup(owner,target,candidate),
  OUTCOME==='stale_call'?/no longer available/:/Microphone denied/);
else await engine.dashboardPickup(owner,target,candidate);
assert.equal(prepares,Number(BROWSER));assert.equal(cameraRequests,0);
assert.equal(requests.length,BROWSER&&OUTCOME==='microphone_denied'?0:1);
if(requests.length){
  assert.equal(requests[0].service,'pickup');assert.equal(requests[0].return_response,true);
  assert.deepEqual(requests[0].service_data,{
    device_id:owner.device_id,target_device_id:target.device_id,
    call_id:candidate.id,expected_generation:17,leg_id:'ringing-leg',
    ...(BROWSER?{media_client_id:engine.mediaClientId,request_id:requests[0].service_data.request_id}:{}),
  });
  if(BROWSER)assert.match(requests[0].service_data.request_id,/^1:[^:]+$/);
}
assert.equal(engine._mediaIntent,null,'Failure and success release the command media intent');
assert.equal(engine._phoneCommands.pendingCount,0);
assert.equal(engine.localMediaCallIdFor(owner.endpoint_id),BROWSER&&!denied?candidate.id:'');
engine.releaseLocalMedia(candidate.id,owner.endpoint_id);
'''.replace("FRONTEND", json.dumps(str(FRONTEND))).replace("BROWSER", json.dumps(browser)).replace("OUTCOME", json.dumps(outcome))
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
