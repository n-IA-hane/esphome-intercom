"""Production worklet PCM containers retain signed scale in both directions."""

import base64
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("encoding,width,bits", [
    pytest.param("s16le", 2, 16, id="s16le"),
    pytest.param("s24le", 3, 24, id="s24le"),
    pytest.param("s24le_in_s32", 4, 24, id="s24le_in_s32"),
    pytest.param("s32le", 4, 32, id="s32le"),
])
@pytest.mark.parametrize("channels", [pytest.param(1, id="mono"), pytest.param(2, id="stereo")])
def test_worklet_pcm_container_preserves_signed_scale(encoding, width, bits, channels):
    # The reference uses Python's signed little-endian integers, independently
    # of the JavaScript worklets' encoder, decoder and transfer port.
    reference = [1 << (bits - 3), -(1 << (bits - 2))][:channels]
    packet = bytes([1]) + b"".join(value.to_bytes(width, "little", signed=True)
        for _ in range(480) for value in reference)
    script = r'''
const fs=require('node:fs'),vm=require('node:vm');
const config=JSON.parse(fs.readFileSync(0,'utf8'));
const loader=require(config.source+'/tools/ha_voip_lab/worklet_source.cjs');
function implementation(filename){
 let Implementation;
 const context=vm.createContext({sampleRate:48000,currentTime:0,
  AudioWorkletProcessor:class{constructor(){this.port={postMessage(){}};}},
  registerProcessor(name,value){if(!name.includes('ready'))Implementation=value;},
  ArrayBuffer,DataView,Float32Array,Math,Number,Object,Error});
 vm.runInContext(loader.readPcmWorklet(config.source+'/custom_components/voip_stack/frontend/'+filename),context);
 return {Implementation,context};
}
const capture=implementation('voip-stack-processor.js'),playback=implementation('voip-stack-playback-processor.js');
const format={sampleRate:48000,frameMs:10,pcmFormat:config.encoding,channels:config.channels};
const recorder=new capture.Implementation({processorOptions:{format}}),frames=[];
const tx={start(){},close(){},postMessage(message){
 if(message.type==='audio')frames.push(Buffer.from(message.buffer).toString('base64'));
}};
recorder.port.onmessage({data:{type:'attach_transport',port:tx}});
for(let quantum=0;quantum<10;quantum++){
 const values=Float32Array.from({length:128},(_,index)=>(((quantum*128+index)*97)%257-128)/256);
 recorder.process([[values]]);
}
const renderer=new playback.Implementation({processorOptions:{format}});
const rx={start(){},close(){},postMessage(){}};
renderer.port.onmessage({data:{type:'attach_transport',port:rx}});
for(let packet=0;packet<10;packet++){
 const bytes=Uint8Array.from(Buffer.from(config.packet,'base64'));
 rx.onmessage({data:{type:'audio',buffer:bytes.buffer,byteOffset:1}});
}
let last;
for(let quantum=0;quantum<20;quantum++){
 playback.context.currentTime=quantum*128/48000;
 last=Array.from({length:config.channels},()=>new Float32Array(128));
 renderer.process([], [last]);
}
process.stdout.write(JSON.stringify({frames,rendered_tail:last.map(channel=>Array.from(channel.slice(-8)))}));
'''
    completed = subprocess.run(["node", "-e", script], input=json.dumps({
        "source": str(ROOT), "encoding": encoding, "channels": channels,
        "packet": base64.b64encode(packet).decode(),
    }), capture_output=True, text=True, check=True)
    result = json.loads(completed.stdout)
    payload = b"".join(base64.b64decode(frame) for frame in result["frames"])
    values = [int.from_bytes(payload[offset:offset+width], "little", signed=True)
              for offset in range(0, len(payload), width)]
    assert len(result["frames"]) == 2
    assert len(values) == 960 * channels
    maximum_capture_error = max(
        abs(value / (1 << (bits - 1)) - (((index // channels) * 97) % 257 - 128) / 256)
        for index, value in enumerate(values))
    assert maximum_capture_error <= 1 / (1 << (bits - 1))
    maximum_playback_error = max(
        abs(value - reference[channel] / (1 << (bits - 1)))
        for channel, tail in enumerate(result["rendered_tail"]) for value in tail)
    assert maximum_playback_error <= 1 / (1 << (bits - 1))
