"""Production audio driver contracts at its browser platform boundaries."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.js_runtime
FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audio_data_channel_keeps_the_negotiated_pcm_graph_and_falls_back():
    subprocess.run(
        ["node", str(Path(__file__).with_name("frontend_audio_rtc_runtime.mjs"))],
        check=True, timeout=15,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audio_worker_fences_changed_contract_before_main_can_rebuild():
    script = r'''
import assert from "node:assert/strict";
import {pathToFileURL} from "node:url";
const {AudioTransportWorker} = await import(pathToFileURL(WORKER));
const messages = [], ports = [];
class Port {
  constructor() {this.messages=[];this.closed=false;ports.push(this);}
  start() {}
  close() {this.closed=true;}
  postMessage(message) {this.messages.push(message);}
  deliver(data) {if(!this.closed)this.onmessage?.({data});}
}
class Socket {
  constructor() {this.readyState=1;this.bufferedAmount=0;this.sent=[];}
  send(value) {this.sent.push(typeof value==="string"?value:Uint8Array.from(value));}
  close() {this.readyState=3;this.onclose();}
}
const scope={WebSocket:Socket,postMessage:value=>messages.push(value),close(){this.closed=true;}};
const driver=new AudioTransportWorker(scope);
driver.command({type:"connect",url:"ws://offline.invalid"});
const hello={tx_format:"48000:s16le:1:20",rx_format:"48000:s16le:1:20",
  selected_tx_format:"48000:s16le:1:20",selected_rx_format:"48000:s16le:1:20",audio_direction:"sendrecv"};
driver.receive(JSON.stringify(hello));
function bind(graph,agreement=driver.agreement) {
  const tx=new Port(),rx=new Port();
  driver.command({type:"bind",id:graph+100,graph,agreement,txPort:tx,rxPort:rx,
    txFormat:{...driver.contract.tx},rxFormat:{...driver.contract.rx}});
  return {tx,rx};
}
function ready(graph,pair) {
  pair.tx.deliver({type:"ready"});pair.rx.deliver({type:"ready"});
  driver.command({type:"policy",graph,agreement:driver.agreement,send:true,receive:true,muted:false});
}
function frame(bytes) {const result=new Uint8Array(bytes+1);result[0]=1;return result.buffer;}
const first=bind(1);ready(1,first);
driver.command({type:"audio_ready",graph:1,agreement:driver.agreement});
assert.equal(driver.socket.sent.filter(x=>typeof x==="string").length,1);
driver.receive(frame(1920));
assert.equal(first.rx.messages.filter(x=>x.type==="audio").length,1);
// Reproduce the measured race: main has not processed this control or rebuilt.
driver.receive(JSON.stringify({rx_format:"16000:s16le:1:20"}));
driver.receive(frame(640));
assert.equal(driver.contract.rx.sampleRate,16000,"A stale selected alias must not mask the update");
assert.equal(first.rx.messages.filter(x=>x.type==="audio").length,1,"No new-format PCM reaches the old worklet");
assert.equal(driver.graph,null);
driver.command({type:"audio_ready",graph:1,agreement:1});
driver.command({type:"control",data:JSON.stringify({type:"audio_ready"})});
assert.equal(driver.socket.sent.filter(x=>typeof x==="string").length,1,"Retired setup cannot send readiness");
const stale=bind(2,1);
assert.ok(stale.tx.closed&&stale.rx.closed,"Rejected transfer ports are released");
const pending=bind(3);
pending.rx.deliver({type:"ready"});
const epoch=driver.agreement;
driver.receive(JSON.stringify({tx_format:"16000:s16le:1:20"}));
pending.tx.deliver({type:"ready"});
assert.equal(driver.graph,null,"A late ready cannot resurrect a retired bind");
assert.ok(driver.agreement>epoch);
const controlIndex=messages.findLastIndex(x=>x.type==="control");
const rejectionIndex=messages.findIndex(x=>x.type==="ack"&&x.id===103&&x.error);
assert.ok(controlIndex<rejectionIndex,"Main learns the new agreement before retrying setup");
const current=bind(4);
current.rx.deliver({type:"ready"});
assert.ok(!messages.some(x=>x.type==="ack"&&x.id===104&&!x.error),"Duplex waits for TX and RX");
ready(4,current);
driver.command({type:"audio_ready",graph:4,agreement:driver.agreement});
driver.command({type:"audio_ready",graph:4,agreement:driver.agreement});
assert.equal(driver.socket.sent.filter(x=>typeof x==="string").length,2,"One ready for the current graph");
driver.receive(frame(640));
const audioCount=current.rx.messages.filter(x=>x.type==="audio").length;
const agreement=driver.agreement;
driver.receive(JSON.stringify({video_active:true}));
driver.receive(JSON.stringify({rx_format:"16000:s16le:1:20",audio_direction:"sendrecv"}));
assert.equal(driver.agreement,agreement);
assert.equal(driver.graph.id,4,"Video-only and identical audio contracts preserve the graph");
driver.receive(frame(640));
assert.equal(current.rx.messages.filter(x=>x.type==="audio").length,audioCount+1);
assert.ok(!messages.some(x=>x.type==="remote_audio"),"Clocked silence is not remote audio");
for(let index=0;index<2;index++){
  const quiet=new Uint8Array(frame(640));quiet[1]=1;
  driver.receive(quiet.buffer);
}
assert.equal(messages.filter(x=>x.type==="remote_audio").length,1,"Signal even one LSB, once per socket");
current.tx.deliver({type:"audio",buffer:new Uint8Array(640).fill(7).buffer});
assert.equal(driver.socket.sent.at(-1)[0],1);
assert.equal(driver.socket.sent.at(-1)[1],7);
driver.command({type:"policy",graph:4,agreement,send:true,receive:true,muted:true});
current.tx.deliver({type:"audio",buffer:new Uint8Array(640).fill(7).buffer});
assert.ok(driver.socket.sent.at(-1).slice(1).every(value=>value===0),"Mute silences queued PCM before send");
driver.socket.bufferedAmount=3840; // 16kHz mono16bit *120ms, greater than four640byte frames.
const sent=driver.socket.sent.length;
current.tx.deliver({type:"audio",buffer:new ArrayBuffer(640)});
assert.equal(driver.socket.sent.length,sent);assert.equal(driver.stats.tx_dropped,1);
const priorEpoch=driver.agreement;
driver.receive(JSON.stringify({audio_mode:"speaker_only"}));
assert.ok(driver.agreement>priorEpoch);assert.equal(driver.graph,null);
current.tx.deliver({type:"audio",buffer:new ArrayBuffer(640)});
assert.equal(driver.socket.sent.length,sent,"Mode-only update fences capture before main rebuilds");
const modeEpoch=driver.agreement;
driver.receive(JSON.stringify({audio_mode:"speaker_only"}));
assert.equal(driver.agreement,modeEpoch,"Identical mode does not start another agreement");
driver.socket.close();
assert.ok(current.rx.messages.some(x=>x.type==="closed"),"Remote close reaches the playback directly");
for(const port of ports)port.deliver({type:"closed"});
assert.equal(scope.closed,true);
assert.equal(driver.retired.size,0);
// A receive-only graph needs no capture port or microphone readiness.
const rxScope={WebSocket:Socket,postMessage:value=>messages.push(value),close(){}};
const receiveOnly=new AudioTransportWorker(rxScope);
receiveOnly.command({type:"connect",url:"ws://offline.invalid"});
receiveOnly.receive(JSON.stringify({...hello,audio_direction:"recvonly"}));
const rx=new Port();
receiveOnly.command({type:"bind",id:201,graph:1,agreement:receiveOnly.agreement,rxPort:rx,
  txFormat:receiveOnly.contract.tx,rxFormat:receiveOnly.contract.rx});
rx.deliver({type:"ready"});
assert.ok(messages.some(x=>x.type==="ack"&&x.id===201&&!x.error));
'''.replace("WORKER", json.dumps(str(FRONTEND / "voip-stack-audio-transport-worker.js")))
    subprocess.run(["node", "--input-type=module", "-e", script], check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audio_transport_rejects_failed_transfer_without_pending_requests():
    script = r'''
import assert from "node:assert/strict";
import {pathToFileURL} from "node:url";
class Worker {postMessage(){} terminate(){}}
globalThis.Worker=Worker;
const {BrowserAudioTransport}=await import(pathToFileURL(CONTROLLER));
const transport=new BrowserAudioTransport("ws://offline.invalid",()=>{});
transport.readyState=1;
transport._worker.postMessage=()=>{throw new Error("transfer failed");};
function port(){return{closed:false,close(){this.closed=true;}};}
const tx=port(),rx=port();
await assert.rejects(transport.bind({txPort:tx,rxPort:rx,agreement:1}),/transfer failed/);
assert.equal(transport._requests.size,0);
assert.ok(tx.closed&&rx.closed);
transport.readyState=2;
const retiredTx=port(),retiredRx=port();
await assert.rejects(transport.bind({txPort:retiredTx,rxPort:retiredRx,agreement:1}),/not open/);
assert.equal(transport._requests.size,0);assert.ok(retiredTx.closed&&retiredRx.closed);
transport._finishClose();
'''.replace("CONTROLLER", json.dumps(str(FRONTEND / "voip-stack-audio-transport.js")))
    subprocess.run(["node", "--input-type=module", "-e", script], check=True)
