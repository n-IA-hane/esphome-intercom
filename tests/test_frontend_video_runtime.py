#!/usr/bin/env python3
"""Runtime anti-regressions for the browser SIP video media engine."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest


pytestmark = pytest.mark.js_runtime


ROOT = Path(__file__).resolve().parents[1]
VIDEO_ENGINE = (
    ROOT
    / "custom_components"
    / "voip_stack"
    / "frontend"
    / "voip-stack-video.js"
)
VIDEO_MODEL = VIDEO_ENGINE.with_name("voip-stack-video-model.js")
MODULE_LOADER = ROOT / "tests/support/frontend_module_loader.js"
VIDEO_WORKER = VIDEO_ENGINE.with_name("voip-stack-video-worker.js")
BROWSER_PROBE = ROOT / "tools" / "sip_video_browser_probe.py"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_codec_worker_recovers_closed_decoder_on_current_keyframe_only() -> None:
    script = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
const messages = [], decoders = [];
let closedWorker = false, peak = 0;
class Decoder {
  static async isConfigSupported(config) { return {supported:true, config}; }
  constructor(callbacks) {
    this.callbacks=callbacks;this.state='unconfigured';this.decodeQueueSize=0;
    this.inputs=[];decoders.push(this);
    peak=Math.max(peak,decoders.filter(item=>item.state!=='closed').length);
  }
  configure(config) { this.config=config;this.state='configured'; }
  addEventListener() {}
  close() { this.state='closed'; }
  decode(chunk) { assert.equal(this.state,'configured');this.inputs.push(chunk); }
  fail() {
    // WebCodecs Close VideoDecoder precedes its asynchronous error callback.
    this.state='closed';this.callbacks.error(new Error('Decoding error.'));
  }
}
const context=vm.createContext({VideoDecoder:Decoder,Uint8Array,Number,String,Math,
  EncodedVideoChunk:class {constructor(value){Object.assign(this,value);}},
  self:{postMessage(message){messages.push(message);},close(){closedWorker=true;}}});
vm.runInContext(SOURCE,context);
const send=(data)=>context.self.onmessage({data});
const frame=(generation,keyFrame)=>({type:'decode',generation,keyFrame,timestamp:0,
  buffer:new ArrayBuffer(4),offset:0,length:4});
(async()=>{
  const config={codec:'avc1.42801f',optimizeForLatency:true};
  await send({type:'configure_decoder',requestId:1,generation:7,config});
  const old=decoders[0];
  await send(frame(7,true));old.fail();
  assert.equal(messages.at(-1).type,'decoder_error');
  await send(frame(7,false));await send(frame(6,true));
  assert.equal(decoders.length,1,'delta/stale key must not allocate a decoder');
  await send(frame(7,true));
  assert.equal(decoders.length,2,'current key must recover the closed decoder');
  const recovered=decoders[1];
  assert.equal(recovered.config,config);
  assert.equal(recovered.inputs.length,1);
  assert.equal(peak,1,'never overlap live codec resources');
  const count=messages.length;
  old.callbacks.error(new Error('late failure'));
  let staleClosed=0;old.callbacks.output({close(){staleClosed++;}});
  assert.equal(messages.length,count);
  assert.equal(staleClosed,1);
  assert.equal(recovered.state,'configured');
  await send(frame(7,false));assert.equal(recovered.inputs.length,2);
  await send({type:'close'});
  assert.equal(recovered.state,'closed');assert.equal(closedWorker,true);
  recovered.callbacks.error(new Error('late teardown failure'));
  await send(frame(7,true));
  assert.equal(decoders.length,2,'teardown cannot resurrect decoder');
  assert.equal(messages.length,count+1); // One dequeue update for the delta.
})().catch(error=>{console.error(error);process.exit(1);});
""".replace("SOURCE", json.dumps(VIDEO_WORKER.read_text()))
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
@pytest.mark.skipif(not shutil.which("chromium") or not shutil.which("ffmpeg"),
                    reason="Chromium and FFmpeg are required")
def test_real_chromium_worker_recovers_after_h264_decode_error():
    """One bad bootstrap must not make later independently valid IDRs unusable."""
    playwright = pytest.importorskip("playwright.sync_api")
    encoded = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=red:size=32x32:rate=1",
        "-frames:v", "1", "-c:v", "libx264", "-profile:v", "baseline", "-threads", "1",
        "-x264-params", "repeat-headers=1:bframes=0:slices=1", "-f", "h264", "pipe:1",
    ], capture_output=True, timeout=15)
    assert encoded.returncode == 0, encoded.stderr.decode(errors="replace")
    nals = [nal for nal in re.split(b"\x00\x00(?:\x00)?\x01", encoded.stdout) if nal]
    idr = next(nal for nal in nals if nal[0] & 31 == 5)
    assert {nal[0] & 31 for nal in nals}.issuperset({7, 8, 5})
    source = {path.name: path.read_bytes() for path in VIDEO_ENGINE.parent.glob("voip-stack-video*.js")}

    with playwright.sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        try:
            page = browser.new_page()

            def route(request):
                url = urlsplit(request.request.url)
                if url.hostname != "voip-codec.test":
                    request.abort()
                elif url.path == "/":
                    request.fulfill(content_type="text/html", body="<!doctype html><canvas></canvas>")
                elif url.path.removeprefix("/") in source:
                    request.fulfill(content_type="text/javascript", body=source[url.path.removeprefix("/")])
                else:
                    request.abort()

            page.context.route("**/*", route)
            page.goto("https://voip-codec.test/")
            page.evaluate("""async()=>{
              const {VoipStackVideo}=await import('/voip-stack-video.js');
              const video=window.video=new VoipStackVideo();
              video._generation=2;video._receiver._canvas=document.querySelector('canvas');
              video._negotiated={receive:{encoding:'H264',codec:'avc1.42801f',clock_rate:90000}};
              await video._receiver._setupDecoder('avc1.42801f',2);
              window.codecErrors=[];
              video._receiver._decoderWorker.addEventListener('message',({data:m})=>{
                if(m.type==='decoder_error')codecErrors.push(m.error);
              });
              window.submit=(data,timestamp)=>{
                const bytes=new Uint8Array(data.length+6);bytes[0]=1;bytes[1]=1;
                new DataView(bytes.buffer).setUint32(2,timestamp,false);bytes.set(data,6);
                video._receiver._decodeMessage(bytes.buffer);
              };
            }""")
            # Exercise native codec failure after the consumer's bootstrap gate.
            # Missing parameter sets are now withheld, while malformed ones
            # must still report an error and permit a later valid IDR.
            invalid = (b"\x00\x00\x00\x01\x67\xff\xff\xff"
                       b"\x00\x00\x00\x01\x68\xff\xff\xff"
                       b"\x00\x00\x00\x01" + idr)
            page.evaluate("data=>submit(data,0)", list(invalid))
            page.wait_for_function("video.stats.decode_errors===1", timeout=5000)
            assert page.evaluate("video.stats.rendered") == 0
            assert page.evaluate("codecErrors.length") == 1
            assert page.evaluate("video._receiver._decoder.decodeQueueSize") == 0
            page.evaluate("data=>submit(data,90000)", list(encoded.stdout))
            page.wait_for_function("video.stats.rendered===1", timeout=5000)
            assert page.evaluate("video.stats.decode_errors") == 1
            assert page.evaluate("[video._receiver._canvas.width,video._receiver._canvas.height]") == [32, 32]
            page.evaluate("video.close()")
            assert page.evaluate("video._receiver._decoder===null && video._receiver._decoderWorker===null")
        finally:
            browser.close()


def test_browser_probe_keeps_waits_light_and_bounded() -> None:
    source = BROWSER_PROBE.read_text()

    assert "LIGHT_CARD_STATE = r" in source
    assert "globalThis.__voipStackProbeCard = next" in source
    assert "globalThis.__voipStackProbeFindCard = () =>" in source
    light = source.split('LIGHT_CARD_STATE = r"""', 1)[1].split('"""', 1)[0]
    assert "globalThis.__voipStackProbeCard" in light
    assert "globalThis.__voipStackProbeFindCard?.()" in light
    assert light.index("__voipStackProbeCard") < light.index("__voipStackProbeFindCard")
    assert "querySelectorAll" not in light
    assert "...(deviceId ? { device_id: deviceId } : {})" in source
    assert "INSTALL_RESPONSIVENESS_MONITOR = r" in source
    assert "READ_RESPONSIVENESS_MONITOR = r" in source
    assert "STOP_RESPONSIVENESS_MONITOR = r" in source
    assert "({CARD_SAMPLE})" not in source
    assert source.count("page.evaluate(CARD_SAMPLE)") == 1
    assert source.count("polling=100") == source.count("page.wait_for_function(")
    assert "max_main_thread_gap_ms" in source
    assert "max_ws_rtt_ms" in source
    assert "to_ui_idle_ms" in source
    assert "to_backend_cleanup_ms" in source
    assert "--auth-check-only" in source
    assert "--allow-dark-video" in source
    assert "--expect-native-camera" in source
    assert "and not args.allow_dark_video" in source
    assert 'shutil.which("chromium")' in source
    assert 'sample("authenticated_card_ready")' in source
    assert "['ringing','in_call'].includes" in source
    assert 'sample("incoming_progress")' in source
    assert '== "ringing":' in source
    assert "visible Answer button not found and auto-answer did not advance" in source
    assert "['answering','connecting','in_call'].includes" in source
    assert '"document_events": []' in source
    assert '"websocket_events": []' in source
    assert "card retained an error after call teardown" in source
    assert "media websocket failed during call teardown" in source
    assert "call terminated before connection" in source
    assert "'transport_unreachable'" in source
    assert "terminal_reason: String(snapshot.terminal_reason || \"\")" in source
    assert "native ESPHome camera was not mounted by the HA card" in source
    assert "media_ready" in source
    assert "browser audio TX dropped frames" in source
    assert "browser audio playout dropped frames" in source
    assert "browser audio playout underrun" in source
    assert 'flowing = sample("video_flowing")' in source
    assert 'after_hold = sample("active_after_hold")' in source
    assert 'else flowing' in source
    assert 'layout = flowing.get("layout") or {}' in source
    assert "Math.abs(Number(c.width || 0) - sw) <= 2" in source
    assert "!l.vertical_overflow" in source
    start = source.split('START_OUTBOUND = r"""', 1)[1].split('"""', 1)[0]
    assert "Promise.resolve(card._startCall())" in start
    assert "await card._startCall()" not in start


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_video_engine_runtime_recovery_contracts() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const cameraStorage = new Map();
const context = vm.createContext({{
  EventTarget,
  performance,
  console,
  Blob,
  URL,
  setTimeout,
  clearTimeout,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  localStorage: {{
    getItem(key) {{ return cameraStorage.has(key) ? cameraStorage.get(key) : null; }},
    setItem(key, value) {{ cameraStorage.set(key, String(value)); }},
  }},
  WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
  EncodedVideoChunk: class EncodedVideoChunk {{ constructor(init) {{ Object.assign(this, init); }} }},
}});
const {{ createFrontendLoader }} = await import({json.dumps(str(MODULE_LOADER))});
const frontend = createFrontendLoader({json.dumps(str(VIDEO_ENGINE.parent))}, context,
  "https://ha.example/voip-stack-video.js?v=runtime-contract");
const module = await frontend.load("voip-stack-video.js");
const modelModule = await frontend.load("voip-stack-video-model.js");
const codecSupport = (await frontend.load("voip-stack-video-codecs.js")).namespace;
const Video = module.namespace.VoipStackVideo;
const {{ cameraEncoderContract }} = modelModule.namespace;

// Android may expose a portrait camera track after accepting landscape
// constraints. Both H.264 and JPEG preserve the native orientation; the
// receiver admits the equivalent rotated macroblock envelope and letterboxes
// it without stretching.
const portraitSettings = {{ width: 288, height: 352, frameRate: 30 }};
const level13Capture = {{
  idealWidth: 352,
  idealHeight: 288,
  maxFs: 396,
  maxMbps: 11880,
  maxFr: 10,
}};
assert.deepEqual(
  Object.values(cameraEncoderContract(level13Capture, portraitSettings, "H264")),
  [288, 352, 396, 10],
);
assert.deepEqual(
  Object.values(cameraEncoderContract(level13Capture, portraitSettings, "JPEG")),
  [288, 352, 396, 10],
);
const encoderProbes = [];
class ProbeEncoder {{
  static async isConfigSupported(config) {{
    encoderProbes.push([config.hardwareAcceleration || null, config.latencyMode]);
    return {{ supported: true, config }};
  }}
}}
const encoderPreference = new Video();
const hardwareConfig = await codecSupport.supportedConfig(
  ProbeEncoder,
  {{ codec: "avc1.42C00D" }},
  true,
);
assert.deepEqual(encoderProbes, [["prefer-hardware", "realtime"]]);
assert.equal(hardwareConfig.hardwareAcceleration, "prefer-hardware");
assert.equal(hardwareConfig.latencyMode, "realtime");
const fallbackProbes = [];
class SoftwareFallbackEncoder {{
  static async isConfigSupported(config) {{
    fallbackProbes.push([config.hardwareAcceleration || null, config.latencyMode]);
    return {{ supported: config.hardwareAcceleration === "prefer-software", config }};
  }}
}}
const softwareConfig = await codecSupport.supportedConfig(
  SoftwareFallbackEncoder,
  {{ codec: "avc1.42C00D" }},
  true,
);
assert.deepEqual(fallbackProbes, [
  ["prefer-hardware", "realtime"],
  ["prefer-software", "quality"],
]);
assert.equal(softwareConfig.hardwareAcceleration, "prefer-software");
assert.equal(softwareConfig.latencyMode, "quality");

// Camera intent comes from the authenticated call media contract, not localStorage.
const preferences = new Video();
assert.equal(preferences.cameraEnabled, false);
assert.equal(cameraStorage.size, 0);
// Reconciliation can project the same receive-only camera preference after
// every engine state event. It must be a true no-op or it feeds another state
// event back into reconciliation and spins the HA main thread.
let receiveOnlyEvents = 0;
preferences.addEventListener("state", () => receiveOnlyEvents++);
await preferences.setCameraEnabled(false);
assert.equal(receiveOnlyEvents, 0);
preferences.close = async () => {{}};
preferences._wsUrl = async () => "/signed";
// A saved preference cannot enable the camera before authenticated negotiation.
const originalWebSocket = context.WebSocket;
context.window = {{
  isSecureContext: true,
  location: {{ protocol: "https:", host: "ha.example" }},
  setTimeout,
}};
context.WebSocket = class {{
  static OPEN = 1;
  constructor() {{ throw new Error("stop after state projection"); }}
}};
await assert.rejects(
  preferences.start({{
    call_id: "snapshot-call",
    endpoint_id: "kitchen",
    video_active: true,
    send_video: true,
  }}),
);
assert.equal(preferences.cameraEnabled, false);
context.WebSocket = originalWebSocket;

// RFC 6184 Main/High streams can arrive in decode order with non-monotonic
// presentation timestamps (I00, R03, N01, N02). Preserve those timestamps.
const timestamps = new Video();
timestamps._clockRate = 90000;
assert.deepEqual(
  [0, 3000, 1000, 2000].map((value) => timestamps._receiver._unwrapRtpTimestamp(value)),
  [0, 33333, 11111, 22222],
);

// Decoder output without a currently-owned canvas is a dropped frame, not a
// rendered frame. This keeps debug counters truthful during card handoff.
const noCanvas = new Video();
noCanvas._active = true;
noCanvas._canReceive = true;
assert.equal(noCanvas.visible, false);
let noCanvasClosed = false;
noCanvas._receiver._queueDecodedFrame({{
  timestamp: 1,
  displayWidth: 1,
  displayHeight: 1,
  close() {{ noCanvasClosed = true; }},
}});
assert.equal(noCanvasClosed, true);
assert.equal(noCanvas._stats.rendered, 0);
assert.equal(noCanvas._stats.dropped, 1);
assert.equal(noCanvas._stats.dropped_no_canvas, 1);
noCanvas._stats.rendered = 1;
// Historical diagnostics must not reveal a newly created receiver before
// it renders its own first frame after renegotiation.
noCanvas._receiver._cleanupReceiver();
noCanvas._canReceive = true;
assert.equal(noCanvas.visible, false);

const wrapped = new Video();
wrapped._clockRate = 90000;
assert.deepEqual(
  [0xffffff00, 0x100].map((value) => wrapped._receiver._unwrapRtpTimestamp(value)),
  [0, 5689],
);

// Losing a keyframe to WebSocket backpressure invalidates its dependent GOP.
// Deltas stay blocked until a later keyframe is actually sent.
const sender = new Video();
const sent = [];
sender._clockRate = 90000;
sender._ws = {{ readyState: 1, bufferedAmount: 3 * 1024 * 1024, send(value) {{ sent.push(value); }} }};
const chunk = (type) => ({{
  type,
  byteLength: 2,
  timestamp: 0,
  copyTo(target) {{ target.set([1, 2]); }},
}});
sender._sender._sendEncodedChunk(chunk("key"));
assert.equal(sender._sender._sendDropUntilKeyFrame, true);
sender._ws.bufferedAmount = 0;
sender._sender._sendEncodedChunk(chunk("delta"));
assert.equal(sent.length, 0);
sender._sender._sendEncodedChunk(chunk("key"));
assert.equal(sent.length, 1);
assert.equal(sender._sender._sendDropUntilKeyFrame, false);

// A synchronous decoder failure must re-enter keyframe acquisition and emit
// an RTCP feedback request through the media WebSocket.
const receiver = new Video();
const controls = [];
receiver._clockRate = 90000;
receiver._ws = {{ readyState: 1, send(value) {{ controls.push(value); }} }};
receiver._receiver._decoder = {{
  state: "configured",
  decodeQueueSize: 0,
  decode() {{ throw new Error("decoder rejected frame"); }},
}};
const frame = new ArrayBuffer(8);
const bytes = new Uint8Array(frame);
bytes[0] = 1;
bytes[1] = 1;
new DataView(frame).setUint32(2, 9000, false);
receiver._receiver._decodeMessage(frame);
assert.equal(receiver._stats.decode_errors, 1);
assert.equal(receiver._receiver._dropUntilKeyFrame, true);
assert.equal(JSON.parse(controls.at(-1)).type, "request_key_frame");

// Codec setup without a buffered key frame must retain the resync gate. A
// later delta cannot be treated as independently decodable.
const emptyFlush = new Video();
emptyFlush._receiver._dropUntilKeyFrame = true;
emptyFlush._receiver._flushPendingDecode();
assert.equal(emptyFlush._receiver._dropUntilKeyFrame, true);

// Remote RTCP PLI/FIR control must force the next camera encode to be a key
// frame, while unrelated JSON remains available to the negotiation handler.
const camera = new Video();
camera._sender._forceCameraKeyFrame = false;
assert.equal(camera._handleEncoderControl({{ type: "force_key_frame", feedback: "pli" }}), true);
assert.equal(camera._sender._forceCameraKeyFrame, true);
assert.equal(camera._handleEncoderControl({{ type: "media_update" }}), false);
const epochs = [];
camera._ws = {{ readyState: 1, send(value) {{ epochs.push(JSON.parse(value)); }} }};
camera._sendTxEpoch();
assert.equal(epochs.at(-1).type, "tx_epoch");

// A JPEG worker reply from call A must not clear call B's in-flight decode or
// consume the frame that B coalesced behind it.
const jpeg = new Video();
jpeg._encoding = "JPEG";
jpeg._active = true;
jpeg._generation = 1;
const jpegPostsA = [];
const jpegWorkerA = {{
  postMessage(message, transfer = []) {{ jpegPostsA.push([message, transfer]); }},
}};
jpeg._receiver._decoderWorker = jpegWorkerA;
jpeg._receiver._decoder = {{
  state: "configured",
  kind: "jpeg",
  worker: jpegWorkerA,
}};
const jpegFrame = (timestamp) => {{
  const value = new ArrayBuffer(8);
  const view = new Uint8Array(value);
  view[0] = 1;
  view[1] = 1;
  new DataView(value).setUint32(2, timestamp, false);
  view[6] = 0xff;
  view[7] = 0xd8;
  return value;
}};
const frameA = jpegFrame(1);
const frameB = jpegFrame(2);
const frameBLatest = jpegFrame(3);
jpeg._receiver._decodeJpegMessage(frameA);
assert.equal(jpegPostsA.length, 1);
jpeg._generation = 2;
jpeg._receiver._jpegDecodePending = false;
jpeg._receiver._jpegQueuedBuffer = null;
jpeg._receiver._jpegDecodeToken = null;
const jpegPostsB = [];
const jpegWorkerB = {{
  postMessage(message, transfer = []) {{ jpegPostsB.push([message, transfer]); }},
}};
jpeg._receiver._decoderWorker = jpegWorkerB;
jpeg._receiver._decoder = {{
  state: "configured",
  kind: "jpeg",
  worker: jpegWorkerB,
}};
jpeg._receiver._decodeJpegMessage(frameB);
jpeg._receiver._decodeJpegMessage(frameBLatest);
assert.equal(jpegPostsB.length, 1);
let staleBitmapClosed = false;
jpeg._receiver._handleDecoderWorkerMessage(jpegWorkerA, 1, {{
  type: "jpeg_bitmap",
  generation: 1,
  timestamp: 1,
  bitmap: {{ width: 1, height: 1, close() {{ staleBitmapClosed = true; }} }},
}});
assert.equal(staleBitmapClosed, true);
assert.equal(jpeg._receiver._jpegDecodePending, true);
assert.equal(jpeg._receiver._jpegQueuedBuffer, frameBLatest);
jpeg._receiver._handleDecoderWorkerMessage(jpegWorkerB, 2, {{
  type: "jpeg_bitmap",
  generation: 2,
  timestamp: 2,
  bitmap: {{ width: 1, height: 1, close() {{}} }},
}});
assert.equal(jpegPostsB.length, 2);

// JPEG decoder errors are coalesced by the worker. The cumulative count keeps
// the public counter exact without causing one card render per malformed AU.
let jpegErrorEvents = 0;
jpeg.addEventListener("state", () => {{ jpegErrorEvents++; }});
jpeg._receiver._handleDecoderWorkerMessage(jpegWorkerB, 2, {{
  type: "jpeg_decoder_error",
  generation: 2,
  error_count: 1,
  error: "bad jpeg",
}});
jpeg._receiver._handleDecoderWorkerMessage(jpegWorkerB, 2, {{
  type: "jpeg_decoder_error",
  generation: 2,
  error_count: 5,
  error: "bad jpeg",
}});
assert.equal(jpeg._stats.decode_errors, 5);
assert.equal(jpegErrorEvents, 2);
jpeg._receiver._handleDecoderWorkerMessage(jpegWorkerB, 2, {{
  type: "jpeg_decoder_error",
  generation: 2,
  error_count: 5,
  error: "duplicate report",
}});
assert.equal(jpeg._stats.decode_errors, 5);
assert.equal(jpegErrorEvents, 2);

// A media update blocked in call A must not head-of-line block call B after
// close/start ownership changes.
const updates = new Video();
let releaseOldUpdate;
const oldUpdate = new Promise((resolve) => {{ releaseOldUpdate = resolve; }});
const applied = [];
updates._applyMediaUpdate = async (payload) => {{
  if (payload.id === "A") await oldUpdate;
  applied.push(payload.id);
}};
const wsA = {{ readyState: 3 }};
updates._ws = wsA;
updates._callId = "A";
updates._enqueueMediaUpdate({{ id: "A" }}, wsA, "A");
await Promise.resolve();
await updates.close();
const wsB = {{ readyState: 1 }};
updates._ws = wsB;
updates._callId = "B";
updates._enqueueMediaUpdate({{ id: "B" }}, wsB, "B");
await Promise.resolve();
await Promise.resolve();
assert.deepEqual(applied, ["B"]);
releaseOldUpdate();
await Promise.resolve();

// A same-call media update starts a fresh RTP timestamp epoch. Reset both the
// unwrap state and render/decode monotonic guards or the first new frame can
// be discarded forever as a timestamp regression.
const updateEpoch = new Video();
const updateWs = {{ readyState: 1 }};
updateEpoch._ws = updateWs;
updateEpoch._callId = "epoch";
updateEpoch._receiver._lastRenderedAt = 10;
updateEpoch._receiver._lastRenderedTimestamp = 999999;
updateEpoch._receiver._lastDecodedAt = 10;
updateEpoch._receiver._lastDecodedTimestamp = 999999;
updateEpoch._sender._cleanupSender = async () => {{}};
updateEpoch._receiver._cleanupReceiver = () => {{}};
updateEpoch._setupCodecs = async () => {{}};
await updateEpoch._applyMediaUpdate({{
  encoding: "H264",
  clock_rate: 90000,
  can_receive: false,
  can_send: false,
}}, updateWs, "epoch");
assert.equal(updateEpoch._receiver._lastRenderedAt, 0);
assert.equal(updateEpoch._receiver._lastRenderedTimestamp, null);
assert.equal(updateEpoch._receiver._lastDecodedAt, 0);
assert.equal(updateEpoch._receiver._lastDecodedTimestamp, null);

// A direct/transcode topology change must release the old server-side owner
// and reconnect. Reconfiguring codecs on the same WebSocket would leave its
// FFmpeg process, loopback queue, and receive task bound to the old SDP.
const pipelineRestart = new Video();
const pipelineWs = {{ readyState: 1 }};
pipelineRestart._ws = pipelineWs;
pipelineRestart._callId = "pipeline";
const restartCalls = [];
pipelineRestart.close = async function() {{
  restartCalls.push("close");
  this._generation++;
  this._ws = null;
  this._callId = "";
}};
pipelineRestart.start = async function(payload) {{
  restartCalls.push(["start", payload]);
  return true;
}};
assert.equal(await pipelineRestart._applyMediaUpdate({{
  type: "media_update",
  restart_required: true,
  restart_reason: "video_pipeline_changed",
  call_id: "pipeline",
  encoding: "VP8",
}}, pipelineWs, "pipeline"), true);
assert.equal(restartCalls[0], "close");
assert.equal(restartCalls[1][0], "start");
assert.equal(restartCalls[1][1].call_id, "pipeline");
assert.equal(restartCalls[1][1].video_active, true);

// A newer owner that starts while cleanup is pending wins; a stale pipeline
// restart must never tear it down or resurrect the preceding call.
const staleRestart = new Video();
const staleRestartWs = {{ readyState: 1 }};
staleRestart._ws = staleRestartWs;
staleRestart._callId = "old";
let releaseRestartClose;
staleRestart.close = async function() {{
  this._generation++;
  this._ws = null;
  this._callId = "";
  await new Promise((resolve) => {{ releaseRestartClose = resolve; }});
}};
let staleRestartStarted = false;
staleRestart.start = async () => {{ staleRestartStarted = true; }};
const staleRestartPromise = staleRestart._applyMediaUpdate({{
  restart_required: true,
}}, staleRestartWs, "old");
while (!releaseRestartClose) await Promise.resolve();
staleRestart._generation++;
staleRestart._callId = "new";
releaseRestartClose();
await staleRestartPromise;
assert.equal(staleRestartStarted, false);
assert.equal(staleRestart._callId, "new");

// A closed call waiting for auth/sign_path must not create a WebSocket when
// the stale signing Promise eventually resolves.
const constructedSockets = [];
class TestWebSocket {{
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  constructor(url) {{
    this.url = url;
    this.readyState = TestWebSocket.CONNECTING;
    this.bufferedAmount = 0;
    constructedSockets.push(this);
  }}
  close() {{ this.readyState = TestWebSocket.CLOSED; }}
  send() {{}}
}}
context.WebSocket = TestWebSocket;
context.window = {{
  isSecureContext: true,
  location: {{ protocol: "https:", host: "ha.example" }},
  setTimeout,
}};
const videoSignedPaths = [];
const signedVideo = new Video();
signedVideo.configure({{
  callWS: async (msg) => {{
    videoSignedPaths.push(msg.path);
    return {{ path: msg.path }};
  }},
}}, "tab-0123456789abcdef");
await signedVideo._wsUrl("signed-video-call");
assert.equal(
  new URL(`https://ha.example${{videoSignedPaths[0]}}`).searchParams.get("client_id"),
  "tab-0123456789abcdef",
);
let resolveSignedPath;
const staleStart = new Video();
staleStart.configure({{
  callWS() {{
    return new Promise((resolve) => {{ resolveSignedPath = resolve; }});
  }},
}});
const staleStartPromise = staleStart.start({{ call_id: "A", video_active: true }});
while (!resolveSignedPath) await Promise.resolve();
await staleStart.close();
resolveSignedPath({{ path: "/signed-A" }});
assert.equal(await staleStartPromise, false);
assert.equal(constructedSockets.length, 0);

// Closing a CONNECTING socket rejects the open wait; start() must settle
// immediately instead of hanging until its three-second hello timeout.
const connecting = new Video();
connecting.configure({{ callWS: async () => ({{ path: "/signed-B" }}) }});
const connectingStart = connecting.start({{ call_id: "B", video_active: true }});
while (!constructedSockets.length) await Promise.resolve();
const socketB = constructedSockets.at(-1);
socketB.readyState = TestWebSocket.CLOSED;
socketB.onclose();
assert.equal(await connectingStart, false);

// Two camera-enable actions share one setup. They must not prompt twice or
// publish two encoders for the same dialog generation.
const cameraRace = new Video();
cameraRace._generation = 7;
cameraRace._active = true;
cameraRace._cameraAllowed = true;
cameraRace._negotiated = {{ send: {{ codec: "vp8", encoding: "VP8" }} }};
let cameraSetups = 0;
let releaseCameraSetup;
const cameraSetupGate = new Promise((resolve) => {{ releaseCameraSetup = resolve; }});
cameraRace._sender._replaceSender = () => {{
  cameraSetups++;
  const setup = cameraSetupGate.then(() => {{
    cameraRace._sender._encoder = {{ state: "configured" }};
  }});
  cameraRace._sender._senderSetupPromise = setup;
  return setup;
}};
const enableOne = cameraRace.setCameraEnabled(true);
const enableTwo = cameraRace.setCameraEnabled(true);
await Promise.resolve();
assert.equal(cameraSetups, 1);
releaseCameraSetup();
await Promise.all([enableOne, enableTwo]);
assert.equal(cameraRace._canSend, true);

// Cleanup from call A detaches its resources synchronously. If cancellation
// finishes after call B has published a new pipeline, it must not null/close B.
const ownership = new Video();
let releaseReaderCancel;
const oldReader = {{
  cancel() {{ return new Promise((resolve) => {{ releaseReaderCancel = resolve; }}); }},
}};
const oldEncoder = {{ state: "configured", close() {{ this.state = "closed"; }} }};
const oldTrack = {{ stopped: false, stop() {{ this.stopped = true; }} }};
ownership._sender._cameraReader = oldReader;
ownership._sender._encoder = oldEncoder;
ownership._sender._cameraStream = {{ getTracks() {{ return [oldTrack]; }} }};
ownership._sender._encodeTask = Promise.resolve();
const oldCleanup = ownership._sender._cleanupSender();
assert.equal(ownership._sender._cameraReader, null);
const newReader = {{ cancel() {{ throw new Error("must remain owned by B"); }} }};
const newEncoder = {{ state: "configured", close() {{ throw new Error("must remain open"); }} }};
const newStream = {{ getTracks() {{ return []; }} }};
ownership._sender._cameraReader = newReader;
ownership._sender._encoder = newEncoder;
ownership._sender._cameraStream = newStream;
releaseReaderCancel();
await oldCleanup;
assert.equal(ownership._sender._cameraReader, newReader);
assert.equal(ownership._sender._encoder, newEncoder);
assert.equal(ownership._sender._cameraStream, newStream);
assert.equal(oldEncoder.state, "closed");
assert.equal(oldTrack.stopped, true);

// A browser implementation that never settles reader.cancel() must not hold
// call teardown forever. Published media ownership is removed synchronously
// and the one-shot cleanup deadline releases the caller.
const stuckCleanup = new Video();
stuckCleanup._sender._cameraReader = {{ cancel: () => new Promise(() => {{}}) }};
stuckCleanup._sender._encodeTask = new Promise(() => {{}});
stuckCleanup._sender._encoder = {{ state: "configured", close() {{ this.state = "closed"; }} }};
stuckCleanup._sender._cameraStream = {{ getTracks: () => [{{ stop() {{}} }}] }};
const stuckStarted = performance.now();
await stuckCleanup._sender._cleanupSender();
assert.ok(performance.now() - stuckStarted < 1000);
assert.equal(stuckCleanup._sender._cameraReader, null);
assert.equal(stuckCleanup._sender._encoder, null);

// Unexpected camera EOF releases the published sender immediately instead
// of leaving the card in a false video-transmitting state.
const cameraEof = new Video();
cameraEof._generation = 3;
cameraEof._sender._senderGeneration = 4;
cameraEof._cameraEnabled = true;
cameraEof._cameraAllowed = true;
cameraEof._canSend = true;
const eofReader = {{ read: async () => ({{ done: true }}) }};
const eofEncoder = {{ state: "configured", encodeQueueSize: 0, close() {{ this.state = "closed"; }} }};
let eofTrackStopped = 0;
cameraEof._sender._cameraReader = eofReader;
cameraEof._sender._encoder = eofEncoder;
cameraEof._sender._cameraStream = {{ getTracks: () => [{{ stop() {{ eofTrackStopped++; }} }}] }};
const eofTask = cameraEof._sender._encodeCamera(15, eofReader, eofEncoder, 3, 4);
cameraEof._sender._encodeTask = eofTask;
await eofTask;
assert.equal(cameraEof._sender._cameraReader, null);
assert.equal(cameraEof._sender._encoder, null);
assert.equal(cameraEof._sender._cameraStream, null);
assert.equal(cameraEof._canSend, false);
assert.equal(eofEncoder.state, "closed");
assert.equal(eofTrackStopped, 1);

// Camera acquisition must obey the receive envelope advertised by the peer.
// The former fixed 640x360 request violated H.264 Level 1.3 (MaxFS 396).
const h264Low = new Video();
h264Low._encoding = "H264";
h264Low._negotiated = {{
  send: {{
    codec: "avc1.42800D",
    profile_level_id: "42800d",
    fmtp: "profile-level-id=42800d;packetization-mode=1",
  }},
}};
const h264LowContract = h264Low._sender._cameraCaptureContract();
assert.equal(h264LowContract.maxFs, 396);
assert.deepEqual(
  [h264LowContract.maxWidth, h264LowContract.maxHeight],
  [352, 288],
);
// Level 1.3 admits 11880 macroblocks/s over this 396-MB picture.
assert.equal(h264LowContract.maxFr, 30);
h264Low._negotiated.send.max_framerate = 20;
assert.equal(h264Low._sender._cameraCaptureContract().maxFr, 20);

const h264OneB = new Video();
h264OneB._encoding = "H264";
h264OneB._negotiated = {{
  send: {{ codec: "avc1.42B00B", profile_level_id: "42b00b" }},
}};
const h264OneBContract = h264OneB._sender._cameraCaptureContract();
assert.equal(h264OneBContract.maxFs, 99);
assert.deepEqual(
  [h264OneBContract.maxWidth, h264OneBContract.maxHeight],
  [176, 144],
);
assert.equal(h264OneBContract.maxFr, 15);

const h264Default = new Video();
h264Default._encoding = "H264";
h264Default._negotiated = {{
  send: {{ codec: "avc1.42801F", profile_level_id: "42801f" }},
}};
const h264DefaultContract = h264Default._sender._cameraCaptureContract();
assert.deepEqual(
  [h264DefaultContract.idealWidth, h264DefaultContract.idealHeight],
  [640, 360],
);
assert.deepEqual(
  [h264DefaultContract.maxWidth, h264DefaultContract.maxHeight],
  [1280, 720],
);

const vp8Limited = new Video();
vp8Limited._encoding = "VP8";
vp8Limited._negotiated = {{
  send: {{ codec: "vp8", encoding: "VP8", fmtp: "max-fr=12;max-fs=1200" }},
}};
const vp8Contract = vp8Limited._sender._cameraCaptureContract();
assert.deepEqual(
  [vp8Contract.maxWidth, vp8Contract.maxHeight, vp8Contract.maxFr],
  [640, 360, 12],
);

const jpegLimited = new Video();
jpegLimited._encoding = "JPEG";
jpegLimited._negotiated = {{
  send: {{
    codec: "jpeg",
    encoding: "JPEG",
    max_framerate: 3,
  }},
  receive: {{
    codec: "jpeg",
    encoding: "JPEG",
  }},
}};
const jpegContract = jpegLimited._sender._cameraCaptureContract();
assert.equal(jpegContract.maxFr, 3);
assert.deepEqual(
  [jpegContract.constraints.frameRate.ideal, jpegContract.constraints.frameRate.max],
  [3, 3],
);

// Decoder output/error callbacks are owned by the generation that created
// them. A delayed callback from A closes its frame and cannot mutate B.
class TestDecoder {{
  static async isConfigSupported(config) {{ return {{ supported: true, config }}; }}
  constructor(init) {{ this.init = init; this.state = "unconfigured"; this.decodeQueueSize = 0; }}
  configure() {{ this.state = "configured"; }}
  close() {{ this.state = "closed"; }}
}}
context.VideoDecoder = TestDecoder;

// Current HA/Companion builds decode in a DedicatedWorker. Codec output is
// event-driven and teardown terminates the worker synchronously.
const workerMessages = [];
class TestWorker {{
  constructor(url, options) {{
    this.url = url;
    this.options = options;
    this.terminated = false;
  }}
  postMessage(message, transfer = []) {{
    workerMessages.push([message, transfer]);
    if (message.type === "configure_decoder") {{
      queueMicrotask(() => this.onmessage({{
        data: {{ type: "reply", requestId: message.requestId, ok: true }},
      }}));
    }}
  }}
  terminate() {{ this.terminated = true; }}
}}
context.Worker = TestWorker;
const workerDecoder = new Video();
workerDecoder._receiver._workerUrl = () => "/worker.js";
workerDecoder._generation = 21;
await workerDecoder._receiver._setupDecoder("avc1.42801F", 21);
const decoderWorker = workerDecoder._receiver._decoderWorker;
assert.equal(workerDecoder._receiver._decoder.worker, decoderWorker);
assert.equal(decoderWorker.options.type, "module");
workerDecoder._receiver._dropUntilKeyFrame = false;
// Complete red160x120 Annex B bootstrap from the real FFmpeg decoder fixture.
const workerPayload = Uint8Array.from(Buffer.from("000000016742c01fd902847e5c0440000003004000000523c60c920000000168cb83cb200000000165888404bc4628000a8bc7000128d8e0002fad2727272727272727275d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d75d78", "hex"));
const workerFrame = new ArrayBuffer(6 + workerPayload.length);
new Uint8Array(workerFrame).set([1, 1]);
new Uint8Array(workerFrame).set(workerPayload, 6);
new DataView(workerFrame).setUint32(2, 9000, false);
workerDecoder._receiver._decodeMessage(workerFrame);
assert.equal(workerMessages.at(-1)[0].type, "decode");
assert.equal(workerMessages.at(-1)[1][0], workerFrame);
workerDecoder._receiver._decoder.decodeQueueSize = 7;
workerDecoder._receiver._handleDecoderWorkerMessage(decoderWorker, 21, {{
  type: "decoder_error", generation: 21, error: "Decoding error.",
}});
assert.equal(workerDecoder._receiver._decoder.decodeQueueSize, 0);
assert.equal(workerDecoder._receiver._dropUntilKeyFrame, true);
const currentErrors = workerDecoder.stats.decode_errors;
workerDecoder._receiver._handleDecoderWorkerMessage(decoderWorker, 20, {{
  type: "decoder_error", generation: 20,
}});
assert.equal(workerDecoder.stats.decode_errors, currentErrors);
workerDecoder._receiver._cleanupReceiver();
assert.equal(decoderWorker.terminated, true);
workerDecoder._receiver._handleDecoderWorkerMessage(decoderWorker, 21, {{
  type: "decoder_error", generation: 21,
}});
assert.equal(workerDecoder.stats.decode_errors, currentErrors);

// Rendering is demand-driven by decoded frames and coalesces a burst to the
// newest frame. No timer wakes up merely to ask whether a frame exists.
let renderCallback;
context.requestAnimationFrame = (callback) => {{
  renderCallback = callback;
  return 7;
}};
const rendered = new Video();
rendered._active = true;
rendered._canReceive = true;
assert.equal(rendered.visible, false);
let draws = 0;
let firstClosed = 0;
let secondClosed = 0;
rendered._receiver._canvas = {{ getContext: () => ({{ drawImage() {{ draws++; }} }}) }};
rendered._receiver._queueDecodedFrame({{
  timestamp: 1, displayWidth: 1, displayHeight: 1,
  close() {{ firstClosed++; }},
}});
rendered._receiver._queueDecodedFrame({{
  timestamp: 2, displayWidth: 1, displayHeight: 1,
  close() {{ secondClosed++; }},
}});
assert.equal(firstClosed, 1);
assert.equal(draws, 0);
renderCallback();
assert.equal(draws, 1);
assert.equal(secondClosed, 1);
assert.equal(rendered._stats.rendered, 1);
assert.equal(rendered._stats.dropped_render_coalesce, 1);
assert.equal(rendered.visible, true);
rendered._receiver._cleanupReceiver();
assert.equal(rendered.visible, false);
rendered._canReceive = true;
assert.equal(rendered.visible, false);
rendered._receiver._queueDecodedFrame({{
  timestamp: 3, displayWidth: 1, displayHeight: 1, close() {{}},
}});
renderCallback();
assert.equal(rendered.visible, true);
assert.equal(rendered._stats.rendered, 2);
// A newly mounted card has an empty canvas even within the same call.
rendered.setCanvas({{ getContext: () => ({{ drawImage() {{ draws++; }} }}) }});
assert.equal(rendered.visible, false);
rendered._receiver._queueDecodedFrame({{
  timestamp: 4, displayWidth: 1, displayHeight: 1, close() {{}},
}});
renderCallback();
assert.equal(rendered.visible, true);
rendered.setCanvas(rendered._receiver._canvas);
assert.equal(rendered.visible, true);



context.Worker = undefined;
const decoderOwner = new Video();
decoderOwner._generation = 11;
decoderOwner._encoding = "H264";
await decoderOwner._setupCodecs({{
  can_receive: true,
  can_send: false,
  receive: {{ codec: "avc1.42E01F", encoding: "H264" }},
}}, 11);
const decoderA = decoderOwner._receiver._decoder;
decoderOwner._generation = 12;
decoderOwner._receiver._decoder = {{ state: "configured" }};
let staleFrameClosed = false;
decoderA.init.output({{ close() {{ staleFrameClosed = true; }} }});
decoderA.init.error();
assert.equal(staleFrameClosed, true);
assert.equal(decoderOwner._stats.rendered, 0);
assert.equal(decoderOwner._stats.decode_errors, 0);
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
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_video_engine_directional_media_contracts() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const context = vm.createContext({{
  EventTarget,
  performance,
  console,
  Blob,
  URL,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  localStorage: {{ getItem() {{ return null; }}, setItem() {{}} }},
  WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
  EncodedVideoChunk: class EncodedVideoChunk {{ constructor(init) {{ Object.assign(this, init); }} }},
}});
const {{ createFrontendLoader }} = await import({json.dumps(str(MODULE_LOADER))});
const frontend = createFrontendLoader({json.dumps(str(VIDEO_ENGINE.parent))}, context,
  "https://ha.example/voip-stack-video.js?v=runtime-contract");
const module = await frontend.load("voip-stack-video.js");
const modelModule = await frontend.load("voip-stack-video-model.js");
const codecSupport = (await frontend.load("voip-stack-video-codecs.js")).namespace;
const Video = module.namespace.VoipStackVideo;

const asymmetric = {{
  can_send: true,
  can_receive: true,
  send: {{
    codec: "avc1.42800D",
    encoding: "H264",
    clock_rate: 45000,
    payload_type: 103,
    fmtp: "profile-level-id=42800d;packetization-mode=1;max-fs=396",
    profile_level_id: "42800d",
    packetization_mode: 1,
    format: "pt=103:H264/45000",
  }},
  receive: {{
    codec: "avc1.64001F",
    encoding: "H264",
    clock_rate: 90000,
    payload_type: 121,
    fmtp: "profile-level-id=64001f;packetization-mode=1",
    profile_level_id: "64001f",
    packetization_mode: 1,
    format: "pt=121:H264/90000",
  }},
}};

// Directional payload type and clock contracts remain independently visible
// in diagnostics even though the browser does not packetize RTP itself.
const media = new Video();
media._negotiated = asymmetric;
media._updateMediaSummary(asymmetric);
assert.deepEqual(
  [media._mediaContract("send").codec, media._mediaContract("send").clockRate,
    media._mediaContract("send").payloadType],
  ["avc1.42800D", 45000, 103],
);
assert.deepEqual(
  [media._mediaContract("receive").codec, media._mediaContract("receive").clockRate,
    media._mediaContract("receive").payloadType],
  ["avc1.64001F", 90000, 121],
);
let emitted;
media.addEventListener("state", (event) => {{ emitted = event.detail; }});
media._emit();
assert.deepEqual(
  [emitted.send_encoding, emitted.receive_encoding,
    emitted.send_clock_rate, emitted.receive_clock_rate,
    emitted.send_payload_type, emitted.receive_payload_type],
  ["H264", "H264", 45000, 90000, 103, 121],
);

// TX access-unit timestamps use the sender clock; RX timestamp unwrapping
// independently uses the decoder clock.
const wire = [];
media._ws = {{ readyState: 1, bufferedAmount: 0, send(value) {{ wire.push(value); }} }};
media._sender._sendEncodedChunk({{
  type: "key",
  byteLength: 2,
  timestamp: 1000000,
  copyTo(target) {{ target.set([1, 2]); }},
}});
assert.equal(new DataView(wire.at(-1).buffer).getUint32(2, false), 45000);
assert.deepEqual(
  [0, 9000].map((value) => media._receiver._unwrapRtpTimestamp(value)),
  [0, 100000],
);

// H.264 level asymmetry is directional: camera constraints follow TX level
// 1.3 even though the decoder may accept High Profile Level 3.1.
const capture = media._sender._cameraCaptureContract();
assert.equal(capture.maxFs, 396);
assert.deepEqual([capture.maxWidth, capture.maxHeight], [352, 288]);

// Codec setup probes/configures the decoder with RX and the encoder with TX.
const decoderConfigs = [];
class TestDecoder {{
  static async isConfigSupported(config) {{
    decoderConfigs.push(config);
    return {{ supported: true, config }};
  }}
  constructor(init) {{ this.init = init; this.state = "unconfigured"; this.decodeQueueSize = 0; }}
  configure(config) {{ this.config = config; this.state = "configured"; }}
  close() {{ this.state = "closed"; }}
}}
context.VideoDecoder = TestDecoder;
const codecs = new Video();
codecs._generation = 7;
codecs._cameraEnabled = true;
codecs._negotiated = asymmetric;
codecs._updateMediaSummary(asymmetric);
const senderCodecs = [];
codecs._sender._ensureSender = async (codec) => {{
  senderCodecs.push(codec);
  codecs._sender._encoder = {{ state: "configured" }};
}};
await codecs._setupCodecs(asymmetric, 7);
await Promise.resolve();
assert.equal(decoderConfigs.at(-1).codec, "avc1.64001F");
assert.deepEqual(senderCodecs, ["avc1.42800D"]);
assert.equal(codecs._canReceive, true);
assert.equal(codecs._canSend, true);

// Decoder dispatch follows RX encoding even when the camera sends a different
// codec. This also covers the direct JPEG browser path.
const splitEncoding = new Video();
splitEncoding._negotiated = {{
  can_send: true,
  can_receive: true,
  send: {{ codec: "vp8", encoding: "VP8", clock_rate: 90000, payload_type: 104 }},
  receive: {{ codec: "jpeg", encoding: "JPEG", clock_rate: 90000, payload_type: 26 }},
}};
let jpegCalls = 0;
splitEncoding._receiver._decodeJpegMessage = () => {{ jpegCalls++; }};
splitEncoding._receiver._decodeMessage(new ArrayBuffer(8));
assert.equal(jpegCalls, 1);
assert.equal(splitEncoding._mediaContract("send").encoding, "VP8");

// Hold/resume media_update retains the exact directional codec contract. A
// temporary can_send=false must not substitute RX codec/constraints into TX.
const updates = new Video();
const updateWs = {{ readyState: 1 }};
updates._ws = updateWs;
updates._callId = "hold-resume";
updates._sender._cleanupSender = async function() {{ this._canSend = false; }};
updates._receiver._cleanupReceiver = function() {{ this._canReceive = false; }};
const applied = [];
updates._setupCodecs = async function(payload) {{
  applied.push({{
    send: this._mediaContract("send", payload),
    receive: this._mediaContract("receive", payload),
    canSend: payload.can_send,
    canReceive: payload.can_receive,
  }});
  this._cameraAllowed = Boolean(payload.can_send);
  this._canReceive = Boolean(payload.can_receive);
}};
await updates._applyMediaUpdate({{ ...asymmetric, can_send: false }}, updateWs, "hold-resume");
assert.equal(updates.canSend, false);
await updates._applyMediaUpdate({{ ...asymmetric, can_send: true }}, updateWs, "hold-resume");
assert.equal(updates.canSend, true);
assert.deepEqual(applied.map((item) => [
  item.send.codec,
  item.receive.codec,
  item.send.payloadType,
  item.receive.payloadType,
]), [
  ["avc1.42800D", "avc1.64001F", 103, 121],
  ["avc1.42800D", "avc1.64001F", 103, 121],
]);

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
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_jpeg_camera_sender_is_worker_driven_bounded_and_generation_safe() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const context = vm.createContext({{
  EventTarget,
  performance,
  console,
  Blob,
  URL,
  setTimeout,
  clearTimeout,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
  EncodedVideoChunk: class EncodedVideoChunk {{ constructor(init) {{ Object.assign(this, init); }} }},
}});
const {{ createFrontendLoader }} = await import({json.dumps(str(MODULE_LOADER))});
const frontend = createFrontendLoader({json.dumps(str(VIDEO_ENGINE.parent))}, context,
  "https://ha.example/voip-stack-video.js?v=runtime-contract");
const module = await frontend.load("voip-stack-video.js");
const modelModule = await frontend.load("voip-stack-video-model.js");
const codecSupport = (await frontend.load("voip-stack-video-codecs.js")).namespace;
const Video = module.namespace.VoipStackVideo;

class ControlledReader {{
  constructor() {{
    this.waiters = [];
    this.cancelled = false;
  }}
  read() {{
    if (this.cancelled) return Promise.resolve({{ done: true }});
    return new Promise((resolve) => this.waiters.push(resolve));
  }}
  push(frame) {{
    const resolve = this.waiters.shift();
    assert.ok(resolve, "camera reader must be awaiting the next event-driven frame");
    resolve({{ value: frame, done: false }});
  }}
  cancel() {{
    this.cancelled = true;
    for (const resolve of this.waiters.splice(0)) resolve({{ done: true }});
    return Promise.resolve();
  }}
}}
const reader = new ControlledReader();
const track = {{
  stopped: false,
  getSettings() {{ return {{ width: 640, height: 360, frameRate: 15 }}; }},
  stop() {{ this.stopped = true; }},
}};
context.navigator = {{
  mediaDevices: {{
    async getUserMedia() {{
      return {{
        getVideoTracks: () => [track],
        getTracks: () => [track],
      }};
    }},
  }},
}};
context.MediaStreamTrackProcessor = class {{
  constructor(init) {{
    assert.equal(init.track, track);
    this.readable = {{ getReader: () => reader }};
  }}
}};

const workers = [];
class JpegWorker {{
  constructor(url, options) {{
    this.url = url;
    this.options = options;
    this.messages = [];
    this.terminated = false;
    workers.push(this);
  }}
  postMessage(message, transfer = []) {{
    this.messages.push([message, transfer]);
    if (message.type === "configure_jpeg_encoder") {{
      queueMicrotask(() => this.onmessage({{
        data: {{ type: "reply", requestId: message.requestId, ok: true }},
      }}));
    }}
  }}
  terminate() {{ this.terminated = true; }}
}}
context.Worker = JpegWorker;

const sender = new Video();
sender._sender._workerUrl = () => "/voip-stack-video-worker.js";
sender._generation = 3;
sender._cameraAllowed = true;
sender._cameraEnabled = true;
sender._negotiated = {{
  can_send: true,
  can_receive: false,
  send: {{
    codec: "jpeg",
    encoding: "JPEG",
    clock_rate: 90000,
    payload_type: 26,
  }},
}};
const wire = [];
sender._ws = {{
  readyState: 1,
  bufferedAmount: 0,
  send(value) {{ wire.push(value); }},
}};
await sender._sender._replaceSender("jpeg", 3, "", false);
const senderGeneration = sender._sender._senderGeneration;
assert.equal(workers.length, 1);
assert.equal(sender._sender._encoder.kind, "jpeg");
assert.equal(sender._sender._encoder.state, "configured");
assert.equal(workers[0].options.type, "module");
assert.equal(workers[0].messages[0][0].type, "configure_jpeg_encoder");
assert.equal(typeof context.VideoEncoder, "undefined");

const frame = (name, timestamp) => ({{
  name,
  timestamp,
  closed: 0,
  close() {{ this.closed++; }},
}});
const first = frame("first", 1000000);
const middle = frame("middle", 1100000);
const latest = frame("latest", 1200000);
reader.push(first);
await new Promise((resolve) => setImmediate(resolve));
assert.equal(workers[0].messages.at(-1)[0].type, "encode_jpeg");
assert.equal(workers[0].messages.at(-1)[0].frame, first);
assert.equal(workers[0].messages.at(-1)[1].length, 1);
assert.equal(workers[0].messages.at(-1)[1][0], first);

reader.push(middle);
await new Promise((resolve) => setImmediate(resolve));
reader.push(latest);
await new Promise((resolve) => setImmediate(resolve));
assert.equal(middle.closed, 1);
assert.equal(sender._sender._jpegQueuedFrame, latest);
assert.equal(
  workers[0].messages.filter(([message]) => message.type === "encode_jpeg").length,
  1,
);

first.close();
workers[0].onmessage({{
  data: {{
    type: "jpeg_frame",
    generation: 3,
    senderGeneration,
    timestamp: first.timestamp,
    buffer: new Uint8Array([0xff, 0xd8, 0xff, 0xd9]).buffer,
  }},
}});
assert.equal(
  workers[0].messages.filter(([message]) => message.type === "encode_jpeg").length,
  2,
);
assert.equal(workers[0].messages.at(-1)[0].frame, latest);
assert.equal(wire.length, 2); // tx_epoch control followed by one binary AU.
const sent = wire.at(-1);
assert.equal(sent[0], 1);
assert.equal(sent[1], 1);
assert.equal(new DataView(sent.buffer).getUint32(2, false), 90000);
assert.deepEqual([...sent.slice(6)], [0xff, 0xd8, 0xff, 0xd9]);

const cleanup = sender._sender._cleanupSender();
assert.equal(sender._sender._encoder, null);
assert.equal(sender._sender._jpegEncoderWorker, null);
assert.equal(workers[0].terminated, true);
assert.equal(track.stopped, true);
await cleanup;
const sentBeforeStaleCallback = wire.length;
workers[0].onmessage({{
  data: {{
    type: "jpeg_frame",
    generation: 3,
    senderGeneration,
    timestamp: latest.timestamp,
    buffer: new Uint8Array([1]).buffer,
  }},
}});
assert.equal(wire.length, sentBeforeStaleCallback);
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
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_hardware_camera_encoder_over_bitrate_falls_back_to_software() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const warnings = [];
const context = vm.createContext({{
  EventTarget,
  performance,
  console: {{ ...console, warn: (message) => warnings.push(String(message)) }},
  Blob,
  URL,
  setTimeout,
  clearTimeout,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
}});
const {{ createFrontendLoader }} = await import({json.dumps(str(MODULE_LOADER))});
const frontend = createFrontendLoader({json.dumps(str(VIDEO_ENGINE.parent))}, context,
  "https://ha.example/voip-stack-video.js?v=runtime-contract");
const module = await frontend.load("voip-stack-video.js");
const modelModule = await frontend.load("voip-stack-video-model.js");
const codecSupport = (await frontend.load("voip-stack-video-codecs.js")).namespace;
const Video = module.namespace.VoipStackVideo;

const track = {{
  getSettings() {{ return {{ width: 640, height: 360, frameRate: 15 }}; }},
  stop() {{}},
}};
context.navigator = {{
  mediaDevices: {{
    async getUserMedia() {{
      return {{ getVideoTracks: () => [track], getTracks: () => [track] }};
    }},
  }},
}};
context.MediaStreamTrackProcessor = class {{
  constructor() {{
    // The camera never delivers a frame; the test drives encoder output.
    this.readable = {{ getReader: () => ({{
      read: () => new Promise(() => {{}}),
      cancel: async () => {{}},
    }}) }};
  }}
}};
const encoders = [];
let softwareSupported = true;
context.VideoEncoder = class {{
  static async isConfigSupported(config) {{
    const supported = config.hardwareAcceleration !== "prefer-software" || softwareSupported;
    return {{ supported, config }};
  }}
  constructor(init) {{
    this.init = init;
    this.state = "unconfigured";
    this.encodeQueueSize = 0;
    this.configs = [];
    encoders.push(this);
  }}
  configure(config) {{ this.configs.push(config); this.state = "configured"; }}
  close() {{ this.state = "closed"; }}
}};

async function startSender() {{
  const sender = new Video();
  sender._generation = 3;
  sender._cameraAllowed = true;
  sender._cameraEnabled = true;
  sender._negotiated = {{
    can_send: true,
    can_receive: false,
    send: {{ codec: "vp8", encoding: "VP8", clock_rate: 90000, payload_type: 104 }},
  }};
  sender._ws = {{ readyState: 1, bufferedAmount: 0, send() {{}} }};
  await sender._sender._replaceSender("vp8", 3, "", false);
  return [sender, encoders.at(-1)];
}}
// Emit 15 fps output for a little over 2 s, with frames of laterBytes after
// the first second, and return how many chunks went out before the encoder
// was flagged.
function emit(encoder, bytes, laterBytes = bytes) {{
  const warned = warnings.length;
  let flaggedAfter = null;
  for (let i = 0; i <= 31; i++) {{
    encoder.init.output({{
      type: i === 0 ? "key" : "delta",
      byteLength: i > 15 ? laterBytes : bytes,
      timestamp: Math.round(i * 1000000 / 15),
      copyTo(target) {{ target.fill(0); }},
    }});
    if (flaggedAfter === null && warnings.length > warned) flaggedAfter = i + 1;
  }}
  return flaggedAfter;
}}
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

// A hardware encoder at ~16 Mbit/s against a 600 kbit/s target must be
// switched to software and emit a key frame next. Its first two 135 KB delta
// frames exceed the 150 KB allowed in the first half second, so it is caught
// on the third chunk.
const [overshooting, hardware] = await startSender();
assert.equal(hardware.configs[0].hardwareAcceleration, "prefer-hardware");
overshooting._sender._forceCameraKeyFrame = false;
assert.equal(emit(hardware, 135000), 3);
await settle();
assert.equal(hardware.configs.length, 2);
assert.equal(hardware.configs[1].hardwareAcceleration, "prefer-software");
assert.equal(hardware.configs[1].bitrate, 600000);
assert.equal(overshooting._sender._forceCameraKeyFrame, true);
assert.match(warnings.at(-1), /switching to software encoding/);
emit(hardware, 135000);
await settle();
assert.equal(hardware.configs.length, 2);

// An encoder that starts on target and overshoots later is caught once its
// total passes 4 times the target over the time elapsed: 60 KB delta frames
// from 1 s take it past that at 1.4 s, on the 22nd chunk.
const [, late] = await startSender();
assert.equal(emit(late, 5000, 60000), 22);
await settle();
assert.equal(late.configs.length, 2);

// An encoder moderately over its target, here by 25%, is left alone,
// including a large first key frame.
const [, nearTarget] = await startSender();
nearTarget.init.output({{
  type: "key", byteLength: 60000, timestamp: 0, copyTo(target) {{ target.fill(0); }},
}});
assert.equal(emit(nearTarget, 6250), null);
await settle();
assert.equal(nearTarget.configs.length, 1);

// Without a software encoder, keep the hardware one rather than lose video.
softwareSupported = false;
const [, noSoftware] = await startSender();
emit(noSoftware, 135000);
await settle();
assert.equal(noSoftware.configs.length, 1);
assert.equal(noSoftware.state, "configured");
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
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_jpeg_worker_uses_offscreen_canvas_and_transfers_complete_frame() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const source = fs.readFileSync({json.dumps(str(VIDEO_WORKER))}, "utf8");
const posted = [];
let closed = false;
let drawCount = 0;
let encodedOptions;
class TestOffscreenCanvas {{
  constructor(width, height) {{
    this.width = width;
    this.height = height;
  }}
  getContext(kind, options) {{
    assert.equal(kind, "2d");
    assert.equal(options.alpha, false);
    return {{
      drawImage(frame, x, y, width, height) {{
        assert.equal(frame.name, "camera-frame");
        assert.deepEqual([x, y, width, height], [0, 0, 320, 240]);
        drawCount++;
      }},
    }};
  }}
  async convertToBlob(options) {{
    encodedOptions = options;
    return new Blob([new Uint8Array([0xff, 0xd8, 0xff, 0xd9])], {{
      type: "image/jpeg",
    }});
  }}
}}
const self = {{
  postMessage(message, transfer = []) {{ posted.push([message, transfer]); }},
  close() {{ closed = true; }},
}};
const context = vm.createContext({{
  self,
  Blob,
  Uint8Array,
  ArrayBuffer,
  Number,
  Math,
  String,
  Error,
  OffscreenCanvas: TestOffscreenCanvas,
}});
vm.runInContext(source, context);
await self.onmessage({{ data: {{
  type: "configure_jpeg_encoder",
  requestId: 7,
  generation: 9,
  width: 640,
  height: 360,
  quality: 0.72,
}} }});
assert.deepEqual(
  [posted[0][0].type, posted[0][0].requestId, posted[0][0].ok],
  ["reply", 7, true],
);

const frame = {{
  name: "camera-frame",
  timestamp: 123,
  displayWidth: 320,
  displayHeight: 240,
  closed: 0,
  close() {{ this.closed++; }},
}};
await self.onmessage({{ data: {{
  type: "encode_jpeg",
  generation: 9,
  senderGeneration: 11,
  timestamp: 123,
  frame,
}} }});
assert.equal(drawCount, 1);
assert.equal(frame.closed, 1);
assert.equal(encodedOptions.type, "image/jpeg");
assert.equal(encodedOptions.quality, 0.72);
const encoded = posted.at(-1);
assert.equal(encoded[0].type, "jpeg_frame");
assert.equal(encoded[0].generation, 9);
assert.equal(encoded[0].senderGeneration, 11);
assert.equal(encoded[0].timestamp, 123);
assert.deepEqual([...new Uint8Array(encoded[0].buffer)], [0xff, 0xd8, 0xff, 0xd9]);
assert.equal(encoded[1].length, 1);
assert.equal(encoded[1][0], encoded[0].buffer);

await self.onmessage({{ data: {{ type: "close" }} }});
assert.equal(closed, true);
"""
    completed = subprocess.run(
        [
            "node",
            "--no-warnings",
            "--input-type=module",
            "-e",
            script,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_jpeg_worker_rejects_oversized_frame_before_browser_decode() -> None:
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const source = fs.readFileSync({json.dumps(str(VIDEO_WORKER))}, "utf8");
const posted = [];
let decodeCalls = 0;
let now = 0;
let nextTimerId = 0;
const timers = new Map();
const self = {{
  postMessage(message, transfer = []) {{ posted.push([message, transfer]); }},
  close() {{}},
}};
const context = vm.createContext({{
  self,
  Blob,
  Uint8Array,
  ArrayBuffer,
  Number,
  Math,
  String,
  Error,
  Set,
  Date,
  performance: {{ now: () => now }},
  setTimeout(callback, delay) {{
    const id = ++nextTimerId;
    timers.set(id, {{ callback, delay }});
    return id;
  }},
  clearTimeout(id) {{ timers.delete(id); }},
  async createImageBitmap() {{
    decodeCalls++;
    return {{ width: 640, height: 480, close() {{}} }};
  }},
}});
vm.runInContext(source, context);
await self.onmessage({{ data: {{
  type: "configure_jpeg_decoder",
  requestId: 1,
  generation: 4,
}} }});

function jpegHeader(width, height) {{
  return new Uint8Array([
    0xff, 0xd8,
    0xff, 0xc0, 0x00, 0x08, 0x08,
    (height >> 8) & 0xff, height & 0xff,
    (width >> 8) & 0xff, width & 0xff,
    0x01,
    0xff, 0xd9,
  ]);
}}

const oversized = jpegHeader(1920, 1080);
await self.onmessage({{ data: {{
  type: "decode_jpeg",
  generation: 4,
  timestamp: 10,
  buffer: oversized.buffer,
  length: oversized.byteLength,
}} }});
assert.equal(decodeCalls, 0);
assert.equal(posted.at(-1)[0].type, "jpeg_decoder_error");
assert.equal(posted.at(-1)[0].error_count, 1);
assert.match(posted.at(-1)[0].error, /rendering budget/);

now = 1;
await self.onmessage({{ data: {{
  type: "decode_jpeg",
  generation: 4,
  timestamp: 10,
  buffer: oversized.buffer,
  length: oversized.byteLength,
}} }});
assert.equal(
  posted.filter(([message]) => message.type === "jpeg_decoder_error").length,
  1,
);
assert.equal(timers.size, 1);
now = 251;
const scheduled = [...timers.values()][0];
timers.clear();
scheduled.callback();
const errorReports = posted.filter(
  ([message]) => message.type === "jpeg_decoder_error",
);
assert.equal(errorReports.length, 2);
assert.equal(errorReports.at(-1)[0].error_count, 2);

const valid = jpegHeader(640, 480);
await self.onmessage({{ data: {{
  type: "decode_jpeg",
  generation: 4,
  timestamp: 11,
  buffer: valid.buffer,
  length: valid.byteLength,
}} }});
assert.equal(decodeCalls, 1);
assert.equal(posted.at(-1)[0].type, "jpeg_bitmap");
assert.equal(posted.at(-1)[0].timestamp, 11);
"""
    completed = subprocess.run(
        [
            "node",
            "--no-warnings",
            "--input-type=module",
            "-e",
            script,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_camera_sender_falls_back_to_video_element_without_track_processor() -> None:
    """Safari/WebKit and Firefox lack MediaStreamTrackProcessor."""
    script = f"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";


async function load(context) {{
  const {{ createFrontendLoader }} = await import({json.dumps(str(MODULE_LOADER))});
  const frontend = createFrontendLoader({json.dumps(str(VIDEO_ENGINE.parent))}, context,
    "https://ha.example/voip-stack-video.js?v=x");
  return (await frontend.load("voip-stack-video.js")).namespace.VoipStackVideo;
}}

for (const useRvfc of [true, false]) {{
  const videos = [];
  class FakeVideo {{
    constructor() {{
      this.style = {{}};
      this.attrs = {{}};
      this.readyState = 4;
      this.videoWidth = 360; // upright portrait, as WebKit reports on iPhone
      this.videoHeight = 640;
      this.currentTime = 0;
      this.paused = true;
      this.removed = false;
      this.rvfc = null;
      videos.push(this);
      if (useRvfc) {{
        this.requestVideoFrameCallback = (cb) => {{ this.rvfc = cb; return 1; }};
        this.cancelVideoFrameCallback = () => {{ this.rvfc = null; }};
      }}
    }}
    setAttribute(k, v) {{ this.attrs[k] = v; }}
    async play() {{ this.paused = false; }}
    pause() {{ this.paused = true; }}
    remove() {{ this.removed = true; }}
  }}
  const track = Object.assign(new EventTarget(), {{
    readyState: "live",
    stopped: false,
    getSettings() {{ return {{ width: 640, height: 360, frameRate: 15 }}; }},
    stop() {{ this.stopped = true; this.readyState = "ended"; }},
  }});
  const frames = [];
  class FakeCanvas {{
    constructor() {{
      this.width = 0;
      this.height = 0;
      this.drawn = [];
    }}
    getContext() {{
      return {{ fillRect() {{}}, drawImage: (...args) => {{ this.drawn = [args]; }} }};
    }}
  }}
  class FakeVideoFrame {{
    constructor(src, init) {{
      assert.ok(src instanceof FakeCanvas, "frames must come from the orientation-correct canvas");
      assert.equal(src.drawn.length, 1);
      this.width = src.width;
      this.height = src.height;
      this.timestamp = init.timestamp;
      this.closed = 0;
      frames.push(this);
    }}
    close() {{ this.closed++; }}
  }}
  const body = {{ children: [], appendChild(el) {{ this.children.push(el); }} }};
  const context = vm.createContext({{
    EventTarget, performance, console, Blob, URL, setTimeout, clearTimeout,
    setInterval, clearInterval,
    CustomEvent: class CustomEvent extends Event {{
      constructor(type, init) {{ super(type); this.detail = init?.detail; }}
    }},
    WebSocket: {{ OPEN: 1, CONNECTING: 0 }},
    EncodedVideoChunk: class {{ constructor(init) {{ Object.assign(this, init); }} }},
    document: {{
      createElement: (tag) => {{
        if (tag === "canvas") return new FakeCanvas();
        assert.equal(tag, "video");
        return new FakeVideo();
      }},
      body,
    }},
    VideoFrame: FakeVideoFrame,
    navigator: {{ mediaDevices: {{ async getUserMedia() {{
      return {{ getVideoTracks: () => [track], getTracks: () => [track] }};
    }} }} }},
  }});
  assert.equal(typeof context.MediaStreamTrackProcessor, "undefined");
  context.Worker = class {{
    constructor() {{ this.messages = []; workers.push(this); }}
    postMessage(message, transfer = []) {{
      this.messages.push([message, transfer]);
      if (message.type === "configure_jpeg_encoder") {{
        queueMicrotask(() => this.onmessage({{
          data: {{ type: "reply", requestId: message.requestId, ok: true }},
        }}));
      }}
    }}
    terminate() {{}}
  }};
  const workers = [];
  const Video = await load(context);
  const sender = new Video();
  sender._sender._workerUrl = () => "/w.js";
  sender._generation = 3;
  sender._cameraAllowed = true;
  sender._cameraEnabled = true;
  sender._negotiated = {{
    can_send: true, can_receive: false,
    send: {{ codec: "jpeg", encoding: "JPEG", clock_rate: 90000, payload_type: 26 }},
  }};
  sender._ws = {{ readyState: 1, bufferedAmount: 0, send() {{}} }};
  await sender._sender._replaceSender("jpeg", 3, "", false);
  assert.ok(sender._sender._cameraReader, "fallback reader installed");
  assert.equal(videos.length, 1);
  assert.equal(videos[0].attrs.playsinline, "");
  assert.equal(videos[0].muted, true);
  assert.equal(body.children[0], videos[0]);

  // Drive a frame into the encoder.
  if (useRvfc) {{
    await new Promise((r) => setImmediate(r));
    videos[0].currentTime = 0.1;
    videos[0].rvfc(0, {{ mediaTime: 0.1 }});
  }} else {{
    videos[0].currentTime = 0.1;
  }}
  for (let i = 0; i < 40 && !workers[0].messages.some(([m]) => m.type === "encode_jpeg"); i++) {{
    await new Promise((r) => setTimeout(r, 25));
  }}
  assert.ok(workers[0].messages.some(([m]) => m.type === "encode_jpeg"), `frame reached encoder (rvfc=${{useRvfc}})`);
  assert.equal(frames[0].timestamp, 100000);
  // Track settings were landscape 640x360 but the upright video is portrait:
  // the frame must keep the upright orientation instead of being rotated.
  assert.equal(frames[0].width, 360);
  assert.equal(frames[0].height, 640);
  const configure = workers[0].messages.find(([m]) => m.type === "configure_jpeg_encoder")[0];
  assert.equal(configure.width, 360, "encoder must be configured with the upright size");
  assert.equal(configure.height, 640);

  await sender._sender._cleanupSender();
  assert.equal(track.stopped, true);
  assert.equal(videos[0].removed, true);
  assert.equal(videos[0].srcObject, null);
}}
"""
    completed = subprocess.run(
        ["node", "--no-warnings", "--experimental-vm-modules", "--input-type=module", "-e", script],
        cwd=ROOT, check=False, capture_output=True, text=True, timeout=20,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
