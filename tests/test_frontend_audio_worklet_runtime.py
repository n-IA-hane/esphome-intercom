#!/usr/bin/env python3
"""Runtime checks for browser microphone resampling."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.js_runtime


PROCESSOR = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "voip_stack"
    / "frontend"
    / "voip-stack-processor.js"
)

PLAYBACK_PROCESSOR = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "voip_stack"
    / "frontend"
    / "voip-stack-playback-processor.js"
)


def _worklet_script(script):
    loader = json.dumps(str(Path(__file__).resolve().parents[1] / "tools/ha_voip_lab/worklet_source.cjs"))
    preamble = (f"import workletSource from {loader};\n" if "import fs " in script
                else f"const workletSource = require({loader});\n")
    script = re.sub(r"\b(Recorder|Processor)\s*=\s*(value|implementation)\b",
                    r"\1 = workletSource.pcmProcessorClass(\2)", script)
    script = re.sub(r"\b(processor|loss|silence|p)\.port\.onmessage",
                    r"\1.pcmPort.onmessage", script)
    return preamble + script.replace("fs.readFileSync(", "workletSource.readPcmWorklet(")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_real_ten_ms_capture_quantum_has_a_bounded_pcm_message():
    script = rf'''
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";
let Recorder;
class Base {{constructor() {{this.messages=[];this.port={{postMessage: value=>this.messages.push(value)}};}}}}
const context=vm.createContext({{AudioWorkletProcessor:Base,sampleRate:48000,
  registerProcessor(_name,value){{Recorder=value;}},ArrayBuffer,DataView,Float32Array,Math,Number,Object,Error}});
vm.runInContext(fs.readFileSync({json.dumps(str(PROCESSOR))},"utf8"),context);
for (const [pcmFormat,channels,bytes] of [["s16le",1,960],["s32le",2,3840]]) {{
  const recorder=new Recorder({{processorOptions:{{format:{{sampleRate:48000,frameMs:10,channels,pcmFormat}}}}}});
  recorder.process([[new Float32Array(479).fill(-.25)]]);
  assert.equal(recorder.messages.length,0,"No padded packet before 10 ms of actual input");
  recorder.process([[new Float32Array(1).fill(-.25)]]);
  assert.equal(recorder.messages.length,1);
  const frame=recorder.messages[0].buffer;
  assert.equal(frame.byteLength,bytes);assert.ok(frame.byteLength+1<=4096);
  assert.equal(frame.byteLength/(channels*(pcmFormat==="s16le"?2:4))/48000,.01);
  const samples=new DataView(frame);
  for(let offset=0;offset<bytes;offset+=pcmFormat==="s16le"?2:4)
    assert.equal(pcmFormat==="s16le"?samples.getInt16(offset,true):samples.getInt32(offset,true),
      pcmFormat==="s16le"?-8192:-536870912);
}}
'''
    subprocess.run(["node", "--input-type=module", "-e", _worklet_script(script)], check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_preparation_ack_requires_real_processing_and_requested_input() -> None:
    script = rf'''
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";
const processors = new Map();
class Base {{
  constructor() {{this.messages=[];this.port={{postMessage: value=>this.messages.push(value)}};}}
}}
const context=vm.createContext({{
  AudioWorkletProcessor:Base, sampleRate:48000,
  registerProcessor(name,value){{processors.set(name,value);}},
  ArrayBuffer,DataView,Float32Array,Math,Number,Object,Error,
}});
vm.runInContext(fs.readFileSync({json.dumps(str(PLAYBACK_PROCESSOR))},"utf8"),context);
const Ready=processors.get("voip-stack-audio-ready");
assert.equal(typeof Ready,"function");
const microphone=new Ready({{processorOptions:{{needsMicrophone:true}}}});
assert.equal(microphone.messages.length,0,"Construction/running context cannot acknowledge processing");
assert.equal(microphone.process([]),true);
assert.equal(microphone.process([[]]),true);
assert.equal(microphone.messages.length,0,"An absent input must not admit the call");
assert.equal(microphone.process([[new Float32Array(128)]]),true);
assert.equal(microphone.messages.length,1,"Digital silence is valid input, no speech/energy gate");
assert.equal(microphone.messages[0].type,"ready");
microphone.process([[new Float32Array(128)]]);
assert.equal(microphone.messages.length,1,"One reply per check, no repeated port traffic while prepared");
microphone.port.onmessage({{data:{{type:"check"}}}});
microphone.process([[new Float32Array(128)]]);
assert.equal(microphone.messages.length,2);
microphone.port.onmessage({{data:{{type:"stop"}}}});
assert.equal(microphone.process([[new Float32Array(128)]]),false,"Retire on handoff or cancellation");
const outputOnly=new Ready({{processorOptions:{{needsMicrophone:false}}}});
assert.equal(outputOnly.process([]),true);
assert.equal(outputOnly.messages.length,1,"A receive-only call needs rendering but no microphone");
'''
    subprocess.run(["node", "--input-type=module", "-e", _worklet_script(script)], check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_playback_distinguishes_packet_loss_from_remote_silence() -> None:
    script = rf'''
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

let Processor;
let now = 1;
class MockAudioWorkletProcessor {{
  constructor() {{
    this.messages = [];
    this.port = {{
      postMessage: (message) => this.messages.push(message),
      onmessage: null,
    }};
  }}
}}
const context = vm.createContext({{
  AudioWorkletProcessor: MockAudioWorkletProcessor,
  sampleRate: 48000,
  registerProcessor(_name, value) {{ Processor = value; }},
  ArrayBuffer,
  DataView,
  Float32Array,
  Math,
  Number,
  Object,
  Error,
}});
Object.defineProperty(context, "currentTime", {{ get: () => now }});
vm.runInContext(fs.readFileSync({json.dumps(str(PLAYBACK_PROCESSOR))}, "utf8"), context);

function audioFrame() {{
  return new ArrayBuffer(320);
}}
function drain(processor) {{
  const output = [[new Float32Array(128)]];
  while (processor._started) {{
    processor.process([], output);
    now += 128 / 48000;
  }}
  assert.equal(processor._starvationPending, true);
}}
function fillToStart(processor) {{
  while (!processor._started) {{
    processor.port.onmessage({{data: {{type: "audio", buffer: audioFrame()}}}});
    now += 0.01;
  }}
}}

const loss = new Processor({{processorOptions: {{format: {{sampleRate: 16000, frameMs: 10, channels: 1, pcmFormat: "s16le"}}}}}});
fillToStart(loss);
drain(loss);
const lossTarget = loss._targetStartFrames;
loss.port.onmessage({{data: {{type: "audio", buffer: audioFrame()}}}});
assert.equal(loss._underruns, 1);
assert.equal(loss._targetStartFrames, lossTarget + 2);

const silence = new Processor({{processorOptions: {{format: {{sampleRate: 16000, frameMs: 10, channels: 1, pcmFormat: "s16le"}}}}}});
fillToStart(silence);
drain(silence);
const silenceTarget = silence._targetStartFrames;
silence.port.onmessage({{data: {{type: "remote_silence_resume"}}}});
silence.port.onmessage({{data: {{type: "audio", buffer: audioFrame()}}}});
assert.equal(silence._underruns, 0);
assert.equal(silence._targetStartFrames, silenceTarget);
assert.equal(silence._hasPreviousInput, true);
'''
    subprocess.run(
        ["node", "--experimental-vm-modules", "--input-type=module", "-"],
        input=_worklet_script(script),
        text=True,
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("target_rate,expected_samples", [(8000, 320), (16000, 640)])
def test_microphone_silence_does_not_reinsert_the_previous_render_quantum(
    target_rate, expected_samples,
) -> None:
    script = rf'''
import assert from "node:assert/strict";
import {{pathToFileURL}} from "node:url";

let Processor;
globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class {{constructor() {{this.port = {{}};}}}};
globalThis.registerProcessor = (_name, implementation) => {{Processor = implementation;}};
await import(pathToFileURL({json.dumps(str(PROCESSOR))}));
const recorder = new Processor({{processorOptions: {{
  antiAlias: false,
  format: {{sampleRate: {target_rate}, frameMs: 20, pcmFormat: "s16le", channels: 1}},
}}}});
const captured = [];
const pcmPort = {{start() {{}}, close() {{}}, onmessage: null,
  postMessage: message => {{if (message.type === "audio") captured.push(...new Int16Array(message.buffer));}},
}};
recorder.port.onmessage({{data: {{type: "attach_transport", port: pcmPort}}}});
for (let quantum = 0; quantum < 20; quantum++) {{
  const input = new Float32Array(128);
  if (quantum === 0) input.fill(0.5);
  assert.equal(recorder.process([[input]]), true);
}}
assert.equal(captured.length, {expected_samples}, "Keep the negotiated frame/sample count");
assert.ok(captured[10] > 16000, "The nonzero control must reach the encoded microphone output");
// Allow the interpolation boundary after the first quantum, then require digital silence.
const silenceStart = Math.ceil(128 * {target_rate} / 48000) + 1;
assert.deepEqual(captured.slice(silenceStart).filter(value => value !== 0), [],
  "Zero-valued input must replace the preceding sample across later render quanta");
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_microphone_anti_alias_filter_is_effective_and_optional() -> None:
    script = rf'''
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

let Processor;
class MockAudioWorkletProcessor {{
  constructor() {{
    this.messages = [];
    this.port = {{
      postMessage: (message) => this.messages.push({{
        ...message,
        buffer: message.buffer.slice(0),
      }}),
    }};
  }}
}}
const context = vm.createContext({{
  AudioWorkletProcessor: MockAudioWorkletProcessor,
  sampleRate: 48000,
  registerProcessor(_name, value) {{ Processor = value; }},
  ArrayBuffer,
  DataView,
  Float32Array,
  Math,
  Number,
  Object,
  Error,
}});
vm.runInContext(fs.readFileSync({json.dumps(str(PROCESSOR))}, "utf8"), context);

function run(antiAlias) {{
  const processorOptions = {{
    format: {{sampleRate: 16000, frameMs: 20, channels: 1, pcmFormat: "s16le"}},
  }};
  if (antiAlias !== undefined) processorOptions.antiAlias = antiAlias;
  const processor = new Processor({{processorOptions}});
  let phase = 0;
  for (let offset = 0; offset < 48000; offset += 128) {{
    const input = new Float32Array(Math.min(128, 48000 - offset));
    for (let i = 0; i < input.length; i++, phase++) {{
      input[i] = 0.4 * Math.sin(2 * Math.PI * 1000 * phase / 48000)
        + 0.4 * Math.sin(2 * Math.PI * 12000 * phase / 48000);
    }}
    processor.process([[input]]);
  }}
  const samples = processor.messages.flatMap((message) => {{
    const view = new DataView(message.buffer);
    const result = [];
    for (let offset = 0; offset < view.byteLength; offset += 2) {{
      result.push(view.getInt16(offset, true) / 32768);
    }}
    return result;
  }});
  function amplitudeAt(frequency) {{
    const start = 4000;
    let sine = 0;
    let cosine = 0;
    for (let i = start; i < samples.length; i++) {{
      const angle = 2 * Math.PI * frequency * (i - start) / 16000;
      sine += samples[i] * Math.sin(angle);
      cosine += samples[i] * Math.cos(angle);
    }}
    return 2 * Math.hypot(sine, cosine) / (samples.length - start);
  }}
  return {{
    frames: processor.messages.length,
    samples: samples.length,
    wanted: amplitudeAt(1000),
    alias: amplitudeAt(4000),
  }};
}}

const implicit = run(undefined);
const enabled = run(true);
const disabled = run(false);
assert.deepEqual(implicit, enabled);
assert.equal(enabled.frames, 50);
assert.equal(enabled.samples, 16000);
assert.ok(Math.abs(enabled.wanted - 0.4) < 0.01);
assert.ok(Math.abs(disabled.wanted - 0.4) < 0.01);
assert.ok(disabled.alias > 0.39);
assert.ok(enabled.alias < disabled.alias * 0.08);
'''
    subprocess.run(
        ["node", "--experimental-vm-modules", "--input-type=module", "-"],
        input=_worklet_script(script),
        text=True,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize("frame_ms,context_rate,channels", [
    (10, 48000, 1), (16, 48000, 1), (20, 48000, 1),
    (32, 48000, 1), (10, 44100, 1), (10, 48000, 2),
])
def test_playback_recovery_does_not_repeat_full_startup_wait(frame_ms, context_rate, channels):
    script = r'''
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const [path, frameMs, rate, channels] = JSON.parse(process.env.CASE);
let Processor, now = 1;
class Worklet {
  constructor() { this.port = {onmessage: null, postMessage() {}}; }
}
const context = vm.createContext({
  AudioWorkletProcessor: Worklet, sampleRate: rate,
  registerProcessor: (_, value) => { Processor = value; },
  ArrayBuffer, DataView, Float32Array, Math, Number, Object, Error,
});
Object.defineProperty(context, 'currentTime', {get: () => now});
vm.runInContext(fs.readFileSync(path, 'utf8'), context);
const p = new Processor({processorOptions: {format: {
  sampleRate: 16000, frameMs, channels, pcmFormat: 's16le',
}}});
function packet(value) {
  const data = new ArrayBuffer(16000 * frameMs / 1000 * channels * 2);
  const view = new DataView(data);
  for (let i = 0; i < data.byteLength; i += 2) view.setInt16(i, value, true);
  p.port.onmessage({data: {type: 'audio', buffer: data}});
}
function render() {
  const output = Array.from({length: channels}, () => new Float32Array(128));
  p.process([], [output]);
  now += 128 / rate;
  return output[0];
}
for (let i = 0; i < 40 && !p._started; i++) {
  packet(4096);
  now += frameMs / 1000;
}
assert(p._started);
for (let i = 0; i < 2000 && !p._starvationPending; i++) render();
assert(p._starvationPending);
p._targetStartFrames = p._maxStartFrames;
const returned = now;
packet(24576);
let next = returned + frameMs / 1000, heard;
while (now - returned < 0.8) {
  while (now >= next) { packet(24576); next += frameMs / 1000; }
  const output = render();
  if (heard === undefined && output.some(value => value > 0.6)) {
    heard = now - 128 / rate;
  }
}
assert(heard !== undefined);
assert((heard - returned) * 1000 <= 40, `Recovery delayed ${(heard - returned) * 1000}ms`);
assert.equal(p._underruns, 1);
assert.equal(p._framesDrop, 0);
'''
    import os
    subprocess.run(
        ["node", "--input-type=module", "-"],
        input=_worklet_script(script), text=True, check=True, capture_output=True,
        env={**os.environ, "CASE": json.dumps([
            str(PLAYBACK_PROCESSOR), frame_ms, context_rate, channels,
        ])},
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_playback_fractional_clock_preserves_count_continuity_and_channels():
    script = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(PATH, 'utf8');
const contextRate = 44100;
for (const [wireRate, frameMs] of [[24000, 15], [48000, 2.5], [16000, 32]]) {
  for (const packets of [100, 1000]) {
    for (const channels of [1, 2]) {
      let Processor;
      const context = vm.createContext({
        AudioWorkletProcessor: class { constructor() { this.port = {postMessage() {}, onmessage: null}; } },
        sampleRate: contextRate, currentTime: 0,
        registerProcessor(_name, value) { Processor = value; },
        ArrayBuffer, DataView, Float32Array, Math, Number, Object, Error,
      });
      vm.runInContext(source, context);
      const p = new Processor({processorOptions: {format: {
        sampleRate: wireRate, frameMs, channels, pcmFormat: 's16le',
      }}});
      const sourceSamples = wireRate * frameMs / 1000;
      function value(index, channel) {
        return Math.round(9000 * Math.sin(2 * Math.PI * (channel ? 1301 : 997) * index / wireRate));
      }
      function packet(index) {
        const buffer = new ArrayBuffer(sourceSamples * channels * 2);
        const view = new DataView(buffer);
        for (let i = 0; i < sourceSamples; i++) {
          for (let ch = 0; ch < channels; ch++) {
            view.setInt16((i * channels + ch) * 2, value(index * sourceSamples + i, ch), true);
          }
        }
        return buffer;
      }
      let total = 0, maxError = 0;
      const counts = new Set();
      for (let n = 0; n < packets; n++) {
        p._push(packet(n));
        const frames = p._available / channels;
        counts.add(frames);
        for (let i = 0; i < frames; i++) {
          const sourcePosition = (total + i) * wireRate / contextRate;
          const base = Math.floor(sourcePosition), fraction = sourcePosition - base;
          for (let ch = 0; ch < channels; ch++) {
            const a = value(Math.max(0, base - 1), ch) / 32768;
            const b = value(base, ch) / 32768;
            const actual = p._ring[(p._read + i * channels + ch) % p._ring.length];
            maxError = Math.max(maxError, Math.abs(actual - (a + (b - a) * fraction)));
          }
        }
        total += frames;
        assert.equal(total, Math.ceil((n + 1) * sourceSamples * contextRate / wireRate));
        assert(p._resamplePosition >= 0 && p._resamplePosition < wireRate);
        p._read = p._write;
        p._available = 0;
      }
      assert.equal(total, packets * frameMs * contextRate / 1000);
      assert.equal(counts.size, 2);
      assert(maxError < 1e-7, `Interpolation discontinuity ${wireRate}/${frameMs}/${channels}: ${maxError}`);
      assert.equal(p._framesDrop, 0);

      // A new remote segment must not inherit the preceding fractional phase.
      p._push(packet(packets));
      p._read = p._write;
      p._available = 0;
      assert(p._resamplePosition !== 0);
      p.port.onmessage({data: {type: 'remote_silence_resume'}});
      p._push(packet(0));
      assert.equal(p._available / channels, Math.ceil(sourceSamples * contextRate / wireRate));
      for (let ch = 0; ch < channels; ch++) {
        assert.equal(p._ring[(p._read + ch) % p._ring.length], value(0, ch) / 32768);
      }
    }
  }
}
'''.replace("PATH", json.dumps(str(PLAYBACK_PROCESSOR)))
    subprocess.run(["node", "-"], input=_worklet_script(script), text=True, check=True, capture_output=True)
