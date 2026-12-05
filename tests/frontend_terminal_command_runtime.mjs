import assert from "node:assert/strict";
import {installAudioWorkerPlatform, createAudioTransport} from "./support/audio_worker_platform.mjs";

const scenario = process.argv[2];
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
};
const turn = () => new Promise(resolve => setImmediate(resolve));
const until = async predicate => {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (predicate()) return;
    await turn();
  }
  assert.ok(predicate(), "The exact terminal operation did not reach its boundary");
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key)};
};
globalThis.sessionStorage = storage(); globalThis.localStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) {super(type); this.detail = options.detail;}
};
const node = () => ({connect: other => other, disconnect() {}});
const tracks = [], contexts = [];
class AudioContext {
  constructor() {contexts.push(this); this.state = "running"; this.destination = {};
    this.audioWorklet = {addModule: async () => {}};}
  createMediaStreamSource() {return node();}
  createGain() {return {...node(), gain: {value: 1}};}
  async close() {this.state = "closed";}
}
globalThis.AudioWorkletNode = class {
  constructor() {this.port = {postMessage() {}};}
  connect(other) {return other;} disconnect() {}
};
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {mediaDevices: {
  async getUserMedia() {
    const track = {stops: 0, enabled: true, stop() {this.stops++;},
      getSettings: () => ({deviceId: "fixture"})};
    tracks.push(track);
    return {getTracks: () => [track], getAudioTracks: () => [track]};
  },
}}});
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
globalThis.window = {AudioContext, location: {protocol: "https:", host: "ha.test"},
  addEventListener() {}, setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval};
installAudioWorkerPlatform();
const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const endpoint = "desk", call = "retained-call", device = "desk-device";
const requests = [], queries = [], reconnects = [];
let state, sequence = 0;
engine._hass = {
  async callService(domain, service, data) {
    assert.equal(domain, "voip_stack"); assert.equal(service, "hangup");
    assert.equal(data.call_id, call); assert.equal(data.device_id, device);
    assert.equal("endpoint_id" in data, false);
    const response = deferred(); requests.push({data, response});
    return response.promise;
  },
  async callWS(request) {
    assert.equal(request.type, "voip_stack/ha_softphone_state");
    assert.equal(request.endpoint_id, endpoint);
    assert.equal(request.media_client_id, engine.mediaClientId);
    const response = deferred(); queries.push({observed: {...state}, response});
    return response.promise;
  },
};
engine._reconnectHaControl = async () => {
  const ready = deferred(); reconnects.push(ready); await ready.promise;
};
const install = async generation => {
  await engine.close("replaced_connection");
  state = {endpoint_id: endpoint, device_id: device, call_id: call, generation,
    state: "in_call", sequence: ++sequence, revision: sequence,
    can_control: true, can_attach_media: true, media_owner: "self", owns_media: true};
  engine._snapshotStore.remember(state);
  engine.retainLocalMedia(call, endpoint);
  engine._deviceId = device; engine._endpointId = endpoint;
  engine._callId = call; engine._callGeneration = generation;
  const socket = await createAudioTransport(
    {closed: 0, readyState: 1, close() {this.closed++; this.readyState = 3;}},
    {tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"},
  );
  engine._ws = socket;
  await engine._setupAudio({audio_mode: "full_duplex"}, {call_id: call,
    tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"});
  engine._setState("ACTIVE");
  return {generation, socket, context: engine._audioSession.audioContext,
    playback: engine._audioSession.playbackNode, track: tracks.at(-1)};
};
const healthy = owner => {
  assert.equal(engine._ws, owner.socket); assert.equal(owner.socket.closed, 0);
  assert.equal(engine._audioSession.audioContext, owner.context);
  assert.equal(engine._audioSession.playbackNode, owner.playback);
  assert.equal(owner.context.state, "running"); assert.equal(owner.track.stops, 0);
  assert.equal(engine.callId, call); assert.equal(engine._callGeneration, owner.generation);
  assert.equal(engine._audioSession.ready, true); assert.equal(engine._state, "ACTIVE");
};
const terminate = generation => engine.terminateSoftphoneCall("hangup", {
  device_id: device, endpoint_id: endpoint, call_id: call,
  ...(generation === undefined ? {} : {expected_generation: generation}),
});
const predecessor = await install(7);
const first = terminate(scenario === "infer_generation" ? undefined : 7);
await until(() => requests.length === 1);
assert.equal(requests[0].data.expected_generation, 7);
let successor;
if (scenario === "duplicate") {
  const repeated = terminate(7);
  await turn(); assert.equal(requests.length, 1);
  requests[0].response.resolve();
  await Promise.all([first, repeated]);
  assert.equal(predecessor.socket.closed, 1); assert.equal(predecessor.track.stops, 1);
} else if (scenario.startsWith("late_") && scenario !== "late_reply") {
  requests[0].response.reject(Object.assign(new Error("Control interrupted"), {code: "voip_control_timeout"}));
  await until(() => reconnects.length === 1);
  if (scenario === "late_reconnect") {
    successor = await install(8);
    reconnects[0].resolve();
    await first;
    assert.equal(queries.length, 0); assert.equal(requests.length, 1);
  } else {
    reconnects[0].resolve();
    await until(() => queries.length === 1);
    if (scenario === "late_retry_reply") {
      queries[0].response.resolve(queries[0].observed);
      await until(() => requests.length === 2);
      successor = await install(8);
      requests[1].response.resolve();
    } else {
      successor = await install(8);
      queries[0].response.resolve(queries[0].observed);
    }
    await first;
    assert.equal(requests.length, scenario === "late_retry_reply" ? 2 : 1);
  }
  healthy(successor);
} else {
  const sameGeneration = scenario.startsWith("same_generation");
  successor = await install(sameGeneration ? 7 : 8);
  assert.equal(engine._phoneCommands.terminating(endpoint, call), false,
    "A retired terminal capability must not block its successor's media");
  if (["distinct_generations", "same_generation_two_commands"].includes(scenario)) {
    const second = terminate(successor.generation);
    await until(() => requests.length === 2);
    assert.equal(requests[1].data.expected_generation, successor.generation);
    requests[0].response.resolve(); await first;
    healthy(successor);
    assert.equal(engine._phoneCommands.terminating(endpoint, call), true);
    requests[1].response.resolve(); await second;
    assert.equal(successor.socket.closed, 1); assert.equal(successor.track.stops, 1);
  } else {
    requests[0].response.resolve(); await first;
    healthy(successor);
  }
}
assert.equal(engine._phoneCommands.terminating(endpoint, call), false);
const evidence = {scenario, terminal_commands: requests.map(row => row.data),
  queries: queries.length, reconnects: reconnects.length, final_state: engine._state,
  successor_generation: successor?.generation || null,
  successor_socket_closed: successor?.socket.closed ?? null,
  successor_track_stops: successor?.track.stops ?? null};
await engine.close(); engine.releaseLocalMedia(call, endpoint);
process.stdout.write(JSON.stringify(evidence));
