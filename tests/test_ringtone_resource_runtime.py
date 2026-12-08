"""Ringtone retirement owns exact Web Audio nodes and preserves the melody."""

import json
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", ["schedule", "stop_successor", "cleanup_error", "engine_successor"])
def test_ringtone_resource_lifetime(scenario):
    script = r"""
import assert from 'node:assert/strict';
const {playVoipRingtone, RINGTONE_REPEAT_MS} = await import(RINGTONE);
const turn = () => new Promise(resolve => setImmediate(resolve));
const parameter = () => ({values: [],
  setValueAtTime(value, time) { this.values.push(['set', value, time]); },
  linearRampToValueAtTime(value, time) { this.values.push(['ramp', value, time]); },
});
class Context {
  constructor() { this.currentTime = 7; this.state = 'running'; this.destination = {};
    this.oscillators = []; this.gains = []; contexts.push(this); }
  resume() { return Promise.resolve(); }
  createOscillator() {
    const node = {frequency: parameter(), starts: [], stops: [], disconnects: 0, onended: null,
      connect(other) { return other; }, disconnect() { this.disconnects++; },
      start(time) { this.starts.push(time); }, stop(time) { this.stops.push(time); },
      finish() { this.onended?.(); },
    };
    this.oscillators.push(node); return node;
  }
  createGain() {
    const node = {gain: parameter(), disconnects: 0, connect(other) { return other; },
      disconnect() { this.disconnects++; if (this.failure) throw this.failure; },
    };
    this.gains.push(node); return node;
  }
}
const contexts = [];
const context = new Context();
const complete = nodes => nodes.forEach(node => node.finish());
const closeTo = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-10,
  `${actual} differs from ${expected}`);

if (SCENARIO === 'schedule') {
  const playback = playVoipRingtone(context);
  assert.equal(RINGTONE_REPEAT_MS, 2600);
  assert.equal(Object.isFrozen(playback), true);
  assert.equal(context.oscillators.length, 12);
  const pitches = [783.9908719634985, 659.2551138257398, 783.9908719634985, 659.2551138257398];
  const offsets = [0, 0.58, 1.4, 1.98], durations = [0.58, 0.82, 0.58, 0.82];
  const voices = [['sine', 1, 0.96, 0.085], ['triangle', 2, 0.92, 0.035], ['sine', 0.5, 0.98, 0.028]];
  context.oscillators.forEach((node, index) => {
    const note = index % 4, [type, factor, gate, level] = voices[Math.floor(index / 4)];
    const when = 7.01 + offsets[note], end = when + durations[note] * gate;
    assert.equal(node.type, type);
    closeTo(node.frequency.values[0][1], pitches[note] * factor);
    closeTo(node.frequency.values[0][2], when);
    closeTo(node.starts[0], when);
    closeTo(node.stops[0], end + 0.02);
    assert.deepEqual(context.gains[index].gain.values.map(row => row.slice(0, 2)),
      [['set', 0], ['ramp', level], ['ramp', 0]]);
    closeTo(context.gains[index].gain.values[1][2], when + 0.02);
    closeTo(context.gains[index].gain.values[2][2], end);
  });
  complete(context.oscillators); await playback.drained;
  await playback.stop();
  assert.ok(context.oscillators.every(node => node.stops.length === 1 && node.disconnects === 1));
  assert.ok(context.gains.every(node => node.disconnects === 1));
} else if (SCENARIO === 'stop_successor') {
  const predecessor = playVoipRingtone(context), oldNodes = [...context.oscillators];
  const lateEnd = oldNodes[0].onended;
  context.currentTime = 7.2;
  const firstWait = predecessor.stop();
  assert.equal(predecessor.stop(), firstWait, 'Repeated retirement joins the same drain');
  let drained = false; void firstWait.then(() => { drained = true; });
  await turn(); assert.equal(drained, false, 'Native ended notifications complete the running clock');
  const successor = playVoipRingtone(context), newNodes = context.oscillators.slice(12);
  complete(oldNodes.slice(0, 11)); await turn(); assert.equal(drained, false);
  oldNodes.at(-1).finish(); await firstWait;
  await predecessor.stop(); lateEnd();
  assert.ok(oldNodes.every(node => node.stops.length === 2 && node.stops[1] === 7.2 && node.disconnects === 1));
  assert.ok(newNodes.every(node => node.stops.length === 1 && node.disconnects === 0),
    'The old handle and its late callbacks cannot retire successor nodes');
  const secondWait = successor.stop(); complete(newNodes); await secondWait;
  assert.ok(newNodes.every(node => node.stops.length === 2 && node.disconnects === 1));
} else if (SCENARIO === 'cleanup_error') {
  const playback = playVoipRingtone(context);
  const failure = new Error('native disconnect failed'); context.gains[0].failure = failure;
  const drain = playback.stop(); complete(context.oscillators);
  await assert.rejects(drain, error => error instanceof AggregateError && error.errors.includes(failure));
  assert.equal(playback.stop(), drain);
  assert.ok(context.gains.every(node => node.disconnects === 1));
  assert.ok(context.oscillators.every(node => node.disconnects === 1));
} else if (SCENARIO === 'engine_successor') {
  const storage = () => ({getItem: () => null, setItem() {}, removeItem() {}});
  globalThis.localStorage = storage(); globalThis.sessionStorage = storage();
  globalThis.CustomEvent = class extends Event { constructor(type, options = {}) { super(type); this.detail = options.detail; } };
  globalThis.document = new EventTarget();
  const intervals = new Map(); let nextInterval = 0;
  globalThis.window = Object.assign(new EventTarget(), {AudioContext: Context,
    location: {protocol: 'http:', host: 'ha.test'}, setTimeout, clearTimeout,
    setInterval(callback) { const id = ++nextInterval; intervals.set(id, callback); return id; },
    clearInterval(id) { intervals.delete(id); },
  });
  globalThis.clearInterval = window.clearInterval;
  Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {
    mediaDevices: {enumerateDevices: async () => [], addEventListener() {}},
  }});
  const {voipStackEngine: engine} = await import(ENGINE);
  engine.setRingtoneRequest('popup', true, true);
  const ringingContext = contexts.at(-1), oldNodes = [...ringingContext.oscillators];
  const retiredTick = [...intervals.values()][0];
  engine.clearRingtoneRequest('popup');
  engine.setRingtoneRequest('next-call', true, true);
  const newNodes = ringingContext.oscillators.slice(12);
  retiredTick(); complete(oldNodes); await turn();
  assert.equal(ringingContext.oscillators.length, 24, 'A queued old interval has no authority to schedule');
  assert.equal(intervals.size, 1);
  assert.ok(newNodes.every(node => node.stops.length === 1 && node.disconnects === 0));
  engine.clearRingtoneRequest('next-call'); complete(newNodes); await turn();
  assert.equal(intervals.size, 0);
  assert.ok(ringingContext.oscillators.every(node => node.disconnects === 1));
}
"""
    front = ROOT / "custom_components/voip_stack/frontend"
    script = script.replace("import(RINGTONE)", "import(" + json.dumps((front / "ringtone.js").as_uri()) + ")")
    script = script.replace("import(ENGINE)", "import(" + json.dumps((front / "voip-stack-engine.js").as_uri()) + ")")
    script = script.replace("SCENARIO", json.dumps(scenario))
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
