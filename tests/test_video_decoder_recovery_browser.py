"""Real Chromium WebCodecs: native close after corrupt H264, valid IDR recovery."""

import asyncio
import base64
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "custom_components/voip_stack/frontend"
LOADER = ROOT / "tests/support/frontend_module_loader.js"


@pytest.mark.browser_real
@pytest.mark.js_runtime
@pytest.mark.skipif(
    not shutil.which("chromium") or not shutil.which("ffmpeg"),
    reason="real Chromium and FFmpeg required",
)
def test_worker_recovers_native_closed_h264_decoder_on_valid_idr(tmp_path):
    async def exercise():
        from playwright.async_api import async_playwright

        encoded = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=160x120:r=10",
                "-frames:v",
                "1",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-profile:v",
                "baseline",
                "-level:v",
                "3.1",
                "-tune",
                "zerolatency",
                "-f",
                "h264",
                "pipe:1",
            ]
        )
        (tmp_path / "valid-idr.h264").write_bytes(encoded)

        async def serve(request):
            name = request.match_info["name"]
            return (
                web.FileResponse(FRONT / name)
                if name
                else web.Response(
                    text='<canvas id="picture" width="160" height="120"></canvas>',
                    content_type="text/html",
                )
            )

        app = web.Application()
        app.router.add_get("/{name:.*}", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            async with async_playwright() as runtime:
                browser = await runtime.chromium.launch(
                    executable_path=shutil.which("chromium"),
                    headless=True,
                    args=["--no-sandbox"],
                )
                page = await browser.new_page()
                try:
                    await page.goto(
                        "http://127.0.0.1:"
                        + str(site._server.sockets[0].getsockname()[1])
                    )
                    await page.evaluate(
                        """data => {
                      window.good=Uint8Array.from(atob(data), x=>x.charCodeAt(0));
                      window.messages=[];window.frames=[];
                      window.worker=new Worker('/voip-stack-video-worker.js');
                      worker.onmessage=event=>{
                        const m=event.data;
                        if(m.frame){const canvas=document.getElementById('picture');canvas.getContext('2d').drawImage(m.frame,0,0);
                          frames.push({generation:m.generation,timestamp:m.frame.timestamp,pixel:Array.from(canvas.getContext('2d').getImageData(80,60,1,1).data)});m.frame.close();}
                        else messages.push(m);
                      };
                      window.decode=(data,keyFrame,timestamp,generation=7)=>{const bytes=new Uint8Array(data);worker.postMessage({type:'decode',generation,keyFrame,timestamp,buffer:bytes.buffer,offset:0,length:bytes.length},[bytes.buffer]);};
                      worker.postMessage({type:'configure_decoder',generation:7,requestId:1,config:{codec:'avc1.42E01F',optimizeForLatency:true}});
                    }""",
                        base64.b64encode(encoded).decode(),
                    )
                    await page.wait_for_function(
                        'messages.some(m=>m.type==="reply"&&m.requestId===1&&m.ok)',
                        timeout=5000,
                    )
                    await page.evaluate("decode(good,true,0)")
                    await page.wait_for_function("frames.length===1", timeout=5000)
                    # A malformed non-IDR slice after valid decoding produces a native asynchronous EncodingError.
                    await page.evaluate("decode([0,0,0,1,0x41,0],false,100000)")
                    await page.wait_for_function(
                        'messages.some(m=>m.type==="decoder_error")', timeout=5000
                    )
                    await page.evaluate(
                        "decode(good,true,150000,6);decode(good,false,160000)"
                    )
                    await page.wait_for_timeout(100)
                    assert await page.evaluate("frames.length===1")
                    await page.evaluate("decode(good,true,200000)")
                    try:
                        await page.wait_for_function("frames.length===2", timeout=3000)
                        assert await page.evaluate(
                            "frames[1].pixel[0]>150 && frames[1].pixel[1]<50 && frames[1].generation===7"
                        )
                    finally:
                        (tmp_path / "observed.json").write_text(
                            json.dumps(
                                await page.evaluate("({messages,frames})"), indent=2
                            )
                        )
                        await page.screenshot(path=str(tmp_path / "recovery.png"))
                finally:
                    await browser.close()
        finally:
            await runner.cleanup()

    asyncio.run(exercise())


@pytest.mark.js_runtime
def test_annexb_bootstrap_preserves_primed_description_and_generation_contracts():
    script = r"""
import assert from 'node:assert/strict';
import vm from 'node:vm';
const {createFrontendLoader}=await import(LOADER);
let generation=1, feedback=0, description=false, finishOld;
const decoders=[];
class Decoder {
 static isConfigSupported(config){
  if(config.codec==='old')return new Promise(resolve=>{finishOld=()=>resolve({supported:true,config});});
  return Promise.resolve({supported:true,config:description?{...config,description:new Uint8Array([1,2])}:config});
 }
 constructor(callbacks){this.callbacks=callbacks;this.state='unconfigured';this.decodeQueueSize=0;this.inputs=[];decoders.push(this);}
 configure(config){this.config=config;this.state='configured';}
 addEventListener(){}
 decode(chunk){this.inputs.push(chunk);}
 close(){this.state='closed';}
}
const context=vm.createContext({console,VideoDecoder:Decoder,Uint8Array,ArrayBuffer,DataView,Set,Map,
 Number,String,Math,URL,setTimeout,clearTimeout,performance,
 window:{setTimeout,clearTimeout},EncodedVideoChunk:class{constructor(value){Object.assign(this,value);}}});
const loader=createFrontendLoader(FRONT,context,'https://video.test/voip-stack-video-receiver.js?v=bootstrap');
const {BrowserVideoReceiver:Receiver}=(await loader.load('voip-stack-video-receiver.js')).namespace;
const stats={dropped:0,dropped_decode_backpressure:0,decode_errors:0,received:0};
const receiver=new Receiver({sessionGeneration:()=>generation,receiveContract:()=>({encoding:'H264',clockRate:90000}),
 readStats:()=>stats,notify(){},requestKeyFrame(){feedback++;},onDisabled(){}});
const frame=(nals,key=true)=>{
 const length=6+nals.reduce((n,nal)=>n+4+nal.length,0),buffer=new ArrayBuffer(length),bytes=new Uint8Array(buffer);
 bytes[0]=1;bytes[1]=Number(key);let offset=6;
 for(const nal of nals){bytes.set([0,0,0,1,...nal],offset);offset+=4+nal.length;}
 return buffer;
};
await receiver._setupDecoder('avc1.42E01F',generation);
receiver._decodeMessage(frame([[0x65,0xaa]]));
receiver._decodeMessage(frame([[0x67,0x42,0xe0,0x1f]]));
receiver._decodeMessage(frame([[0x41,0xbb]],false));
assert.equal(decoders.at(-1).inputs.length,0,'incomplete bootstrap must not reach decode');
assert.equal(stats.decode_errors,0);assert.equal(stats.dropped,3);assert.equal(feedback,1);
receiver._decodeMessage(frame([[0x67,0x42,0xe0,0x1f],[0x68,0xce,6,0xe2],[0x65,0xaa]]));
assert.equal(decoders.at(-1).inputs.length,1);assert.equal(stats.dropped,3);
receiver._decodeMessage(frame([[0x65,0xbb]]));
assert.equal(decoders.at(-1).inputs.length,2,'already primed decoder retains its normal GOP contract');
generation=2;receiver._cleanupReceiver();
const old=receiver._setupDecoder('old',generation);
generation=3;await receiver._setupDecoder('avc1.42E01F',generation);
const current=receiver._decoder;finishOld();await assert.rejects(old,/superseded/);
assert.equal(receiver._decoder,current);
receiver._decodeMessage(frame([[0x65,0xcc]]));
assert.equal(current.inputs.length,0,'stale setup cannot clear a new decoder bootstrap gate');
assert.equal(stats.decode_errors,0);
const before=stats.decode_errors;
receiver._handleDecoderWorkerMessage({},2,{type:'decoder_error',generation:2,error:'stale'});
assert.equal(stats.decode_errors,before);
description=true;generation=4;receiver._cleanupReceiver();
await receiver._setupDecoder('avc1.42E01F',generation);
receiver._decodeMessage(frame([[0x65,0xdd]]));
assert.equal(receiver._decoder.inputs.length,1,'description/AVCC setup must remain unchanged');
assert.ok(receiver._decoder.config.description);
receiver._cleanupReceiver();
""".replace("LOADER", json.dumps(LOADER.as_uri())).replace("FRONT", json.dumps(str(FRONT)))
    result = subprocess.run(["node", "--experimental-vm-modules", "--input-type=module", "-"],
        input=script, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
@pytest.mark.js_runtime
@pytest.mark.skipif(not shutil.which("chromium") or not shutil.which("ffmpeg"),
    reason="real Chromium and FFmpeg required")
def test_real_worker_waits_for_annexb_bootstrap_and_keeps_malformed_decoder_errors(tmp_path):
    from custom_components.voip_stack.core.video_rtp import join_annex_b, split_annex_b

    encoded = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=160x120:r=10",
        "-frames:v", "1", "-c:v", "libx264", "-threads", "1", "-profile:v", "baseline",
        "-level:v", "3.1", "-tune", "zerolatency", "-f", "h264", "pipe:1",
    ])
    nals = split_annex_b(encoded)
    complete = join_annex_b([nal for nal in nals if nal[0] & 31 in {7, 8, 5}])
    idr = join_annex_b([nal for nal in nals if nal[0] & 31 == 5])
    malformed = join_annex_b([b"\x67\xff\xff\xff", b"\x68\xff\xff\xff",
                             *[nal for nal in nals if nal[0] & 31 == 5]])

    async def exercise():
        from playwright.async_api import async_playwright

        async def serve(request):
            name = request.match_info["name"]
            return web.FileResponse(FRONT / name) if name else web.Response(
                text='<canvas id="picture" width="160" height="120"></canvas>', content_type="text/html")

        app = web.Application()
        app.router.add_get("/{name:.*}", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            async with async_playwright() as runtime:
                browser = await runtime.chromium.launch(executable_path=shutil.which("chromium"),
                    headless=True, args=["--no-sandbox"])
                page = await browser.new_page()
                try:
                    await page.goto("http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1]))
                    await page.evaluate("""async () => {
                      const {VoipStackVideo:Video}=await import('/voip-stack-video.js?v=bootstrap');
                      window.video=new Video();video._generation=7;
                      video._negotiated={can_receive:true,can_send:false,direction:'recvonly',
                        receive:{codec:'avc1.42E01F',encoding:'H264',clock_rate:90000}};
                      video._receiver.setCanvas(document.getElementById('picture'));
                      window.controls=[];video._ws={readyState:1,send:value=>controls.push(JSON.parse(value))};
                      window.feed=(base64,timestamp)=>{
                        const payload=Uint8Array.from(atob(base64),x=>x.charCodeAt(0));
                        const buffer=new ArrayBuffer(6+payload.length),bytes=new Uint8Array(buffer);
                        bytes[0]=1;bytes[1]=1;new DataView(buffer).setUint32(2,timestamp,false);bytes.set(payload,6);
                        video._receiver._decodeMessage(buffer);
                      };
                      await video._setupCodecs(video._negotiated,7);
                    }""")
                    await page.evaluate("data=>feed(data,0)", base64.b64encode(idr).decode())
                    await page.wait_for_function("video.stats.dropped>0||video.stats.decode_errors>0", timeout=5000)
                    assert await page.evaluate("video.stats.decode_errors===0&&video.stats.dropped===1")
                    assert await page.evaluate("controls.filter(x=>x.type==='request_key_frame').length===1")
                    await page.evaluate("data=>feed(data,9000)", base64.b64encode(complete).decode())
                    await page.wait_for_function("video.stats.rendered===1", timeout=5000)
                    assert await page.evaluate("""(() => {const p=document.getElementById('picture').getContext('2d').getImageData(80,60,1,1).data;
                      return p[0]>150&&p[1]<50&&video.stats.decode_errors===0&&video.stats.dropped===1;})()""")
                    await page.evaluate("data=>feed(data,18000)", base64.b64encode(idr).decode())
                    await page.wait_for_function("video.stats.rendered===2", timeout=5000)
                    assert await page.evaluate("video.stats.decode_errors===0&&video.stats.dropped===1")
                    await page.evaluate("""async () => {
                      video._generation=8;video._receiver._cleanupReceiver();video._receiver._resetMediaState(false);
                      await video._setupCodecs(video._negotiated,8);
                    }""")
                    await page.evaluate("data=>feed(data,27000)", base64.b64encode(malformed).decode())
                    await page.wait_for_function("video.stats.decode_errors>0", timeout=5000)
                    assert await page.evaluate("video.stats.dropped===1"), "malformed parameter sets must reach native decoder validation"
                finally:
                    (tmp_path / "bootstrap-observation.json").write_text(json.dumps(await page.evaluate(
                        "({stats:video.stats,controls})"), indent=2))
                    await page.evaluate("async()=>{video._ws=null;await video.close();}")
                    await browser.close()
        finally:
            await runner.cleanup()

    asyncio.run(exercise())
