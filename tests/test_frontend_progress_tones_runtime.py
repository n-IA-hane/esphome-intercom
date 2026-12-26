"""Verify the document's single progress output at the Web Audio boundary."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.skipif(not shutil.which("node"), reason="Node.js unavailable")]


def _run(script):
    preamble = """
import assert from "node:assert/strict";
const sources = [], contexts = [];
class AudioContext {
  constructor() {this.state = 'running'; this.currentTime = 0; this.destination = {}; contexts.push(this);}
  async close() {this.state = "closed";}
  createBuffer(channels, count, rate) {
    assert.equal(channels, 1);
    const data = new Float32Array(count);
    return {duration:count/rate, sampleRate:rate, getChannelData:() => data};
  }
  createBufferSource() {
    return {active:false, connect(){}, disconnect(){},
      start(){this.active = true; sources.push(this);},
      stop(){this.active = false; this.onended?.();}};
  }
}
const turn = () => new Promise(resolve => setImmediate(resolve));
"""
    script = f"const root={json.dumps(FRONTEND.as_uri())};\n" + preamble + script
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_tone_samples_have_the_expected_frequencies_and_cadences():
    _run("""
const {playVoipProgress} = await import(root + '/ringtone.js');
const context = new AudioContext();
const plans = [
  // Country, ring frequencies, ring cadence, busy frequencies, on/off/on for both outcomes.
  ['IT CH ZZ', [425], [1000,4000], [425], [500,500,500], [200,200,200]],
  ['AT', [420], [1000,5000], [420], [400,400,400], [200,200,200]],
  ['DE', [425], [1000,4000], [425], [480,480,480], [240,240,240]],
  ['PT', [425], [1000,5000], [425], [500,500,500], [200,200,200]],
  ['FR', [440], [1500,3500], [440], [500,500,500], [250,250,250]],
  ['NL ES', [425], [1000,4000], [425], [500,500,500], [250,250,250]],
  ['CZ', [425], [1000,4000], [425], [330,330,330], [165,165,165]],
  ['BR', [425], [1000,4000], [425], [250,250,250], [125,125,125]],
  ['SA', [425], [1200,4600], [425], [500,500,500], [250,250,250]],
  ['US CA', [440,480], [2000,4000], [480,620], [500,500,500], [250,250,250]],
  ['GB', [400,450], [400,200,400,2000], [400], [375,375,375], [400,350,225]],
  ['AU', [400,450], [400,200,400,2000], [425], [375,375,375], [375,375,375]],
];
for (const [region, ringHz, ring, finalHz, busy, congestion] of plans) {
  for (const country of region.split(" ")) {
    for (const [kind, hz, pattern] of [
      ["ringback", ringHz, ring], ["busy", finalHz, busy], ["congestion", finalHz, congestion],
    ]) {
      const handle = playVoipProgress(context, country.toLowerCase(), kind);
      const {buffer, loop} = sources.at(-1);
      const samples = buffer.getChannelData(0), rate = buffer.sampleRate;
      assert.equal(loop, kind === 'ringback');
      let start = 0;
      for (const [segment, ms] of pattern.entries()) {
        const end = start + ms * rate / 1000;
        if (segment % 2) {
          assert.ok(samples.subarray(start, end).every(sample => sample === 0));
        } else {
          for (const frequency of hz) {
            // Measure each component independently in the same 100 ms window.
            let cosine = 0, sine = 0;
            for (let n = 0; n < rate / 10; n++) {
              const phase = n * 2 * Math.PI * frequency / rate;
              const sample = samples[start + rate / 100 + n];
              cosine += sample * Math.cos(phase);
              sine += sample * Math.sin(phase);
            }
            assert.ok(20 * Math.hypot(cosine, sine) / rate > 0.035, [country,kind,frequency]);
          }
        }
        start = end;
      }
      assert.equal(samples.length, start);
      await handle.stop();
    }
  }
}
""")


def test_phone_views_share_one_output_and_cancel_stale_audio():
    _run("""
globalThis.localStorage = globalThis.sessionStorage = {getItem:()=>null,setItem(){},removeItem(){}};
globalThis.document = new EventTarget();
globalThis.window = Object.assign(new EventTarget(), {AudioContext, setTimeout, clearTimeout,
  location:{protocol:"http:",host:"ha.test"}});
const {voipStackEngine:engine} = await import(root + '/voip-stack-engine.js');
assert.equal((await import(root + '/voip-stack-engine.js?v=dev')).voipStackEngine, engine);
engine._hass = {config:{country:'US'}};
engine.resumeSession = async () => {};
const scope = {endpoint_id:'desk', device_id:'phone', call_id:'same', generation:9};
let sequence = 0;
const update = patch => engine._onAccountState({...scope, sequence:++sequence, state:'remote_ringing',
  direction:'outgoing', can_attach_media:true, media_owner:'self', can_control:true, ...patch});
const active = () => sources.filter(item=>item.active);
update({media_owner:'other',ringback:true});
assert.equal(sources.length, 0);
engine.retainLocalMedia(scope.call_id, scope.endpoint_id, scope.generation);
engine._callId = scope.call_id;
engine._endpointId = scope.endpoint_id;
engine._callGeneration = scope.generation;
for (const code of [181,182,183]) update({state:'calling',sip_status_code:code,early_media:code===183});
assert.equal(sources.length, 0);
const first = engine.subscribeAccountState(()=>{}, {endpoint_id:'desk'});
const second = engine.subscribeAccountState(()=>{}, {device_id:'phone'});
update({ringback:true}); update({ringback:true,early_media:true});
assert.equal(sources.length, 1);
assert.equal(active()[0].buffer.duration, 6);
assert.equal(engine.setMicrophoneMuted(true, scope), true);
assert.equal(active().length, 1, 'Microphone mute controls transmission only');
assert.equal(engine.setMicrophoneMuted(false, scope), true);
assert.equal(active().length, 1);
update({ringback:true,early_audio:true});
update({ringback:true});
assert.equal(active().length, 0, 'A stale ringback cannot cover remote audio');
update({state:'held',ringback:true});
update({state:'idle',sip_status_code:486,terminal_reason:'busy',can_attach_media:false});
assert.equal(active().length, 0);
first(); second();

const next = () => {
  scope.generation++;
  engine.retainLocalMedia(scope.call_id, scope.endpoint_id, scope.generation);
  update({ringback:true});
};
next();
assert.equal(active().length, 1);
update({state:'cancelled',sip_status_code:487,terminal_reason:'cancelled'});
assert.equal(active().length, 0);
next();
update({audio_connection_held:true,ringback:true});
assert.equal(active().length, 0);
update({ringback:true});
assert.equal(active().length, 1);
engine._phoneStateDisconnected();
assert.equal(active().length, 0);
next();
window.dispatchEvent(new Event('pagehide'));
assert.equal(active().length, 0);
await turn();
window.dispatchEvent(new Event('pageshow'));
let resume;
assert.ok(contexts.length && contexts.every(c => c.state === 'closed'));
assert.equal(engine._ringtoneContext, null, 'Calling must not reserve an incoming ringtone context');
const blocked = new AudioContext();
engine._audioSession.prepared = {audioContext:blocked};
blocked.state = 'suspended';
blocked.resume = () => new Promise(resolve=>{resume=resolve;});
const count = sources.length;
next();
assert.equal(sources.length, count);
update({state:'in_call'});
blocked.state = 'running';
resume();
await turn();
assert.equal(sources.length, count, 'Late autoplay permission cannot ring an answered call');
assert.equal(blocked.state, 'running', 'Only the call owner can close its media context');
next();
assert.equal(contexts.at(-1), blocked);
update({state:'busy',sip_status_code:486,terminal_reason:'busy',can_attach_media:false});
const terminal = contexts.at(-1);
assert.notEqual(terminal, blocked);
sources.at(-1).stop();
await turn();
assert.equal(terminal.state, 'closed');
assert.equal(blocked.state, 'running');
""")


def test_android_webview_call_output_uses_one_voice_period():
    _run("""
const {BrowserAudioSession} = await import(root + '/voip-stack-audio-session.js');
globalThis.window = {AudioContext: class extends AudioContext {
  constructor(options) {super(); this.options = options;}
}};
const session = new BrowserAudioSession({});
for (const [ua, expected] of [
  ["Mozilla/5.0 (Linux; Android 15; Device Build/ABC; wv) AppleWebKit/537.36", 0.020],
  ["Mozilla/5.0 (Linux; Android 15; Device) Chrome/133 Mobile", undefined],
  ["Mozilla/5.0 (X11; Linux x86_64)", undefined],
]) {
  Object.defineProperty(globalThis, "navigator", {configurable:true, value:{userAgent:ua}});
  const context = session._createAudioContext();
  assert.equal(context.options?.latencyHint, expected);
  assert.equal(context.options?.sampleRate, undefined);
  await context.close();
}
""")
