import assert from "node:assert/strict";
import {installAudioWorkerPlatform, createAudioTransport} from "./support/audio_worker_platform.mjs";

const scenario = process.argv[2];
const defer = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)), removeItem: key => values.delete(key)};
};
globalThis.sessionStorage = storage();
globalThis.localStorage = storage();
if (!globalThis.CustomEvent) globalThis.CustomEvent = class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
const captureEntered = defer(), capture = defer(), commandEntered = defer(), command = defer();
const reconnectEntered = defer(), reconnect = defer();
const tracks = [], contexts = [], sockets = [], services = [], errors = [];
const node = () => ({connect: target => target, disconnect() {}});
class AudioContext {
  constructor() {
    contexts.push(this); this.state = "running"; this.destination = {};
    this.audioWorklet = {addModule: async () => {}};
  }
  createMediaStreamSource() { return node(); }
  createGain() { return {...node(), gain: {value: 1}}; }
  async close() { this.state = "closed"; }
}
globalThis.AudioWorkletNode = class {
  constructor() { this.port = {postMessage() {}}; }
  connect(target) { return target; }
  disconnect() {}
};
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
globalThis.window = {location: {protocol: "https:", host: "ha.example"}, AudioContext,
  addEventListener() {}, setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval};
installAudioWorkerPlatform();
let healthy = false;
Object.defineProperty(globalThis, "navigator", {value: {mediaDevices: {
  getUserMedia: async () => {
    if (!healthy) {
      captureEntered.resolve();
      if (scenario === "retired_setup") await capture.promise;
      throw new Error("Audio input failed after the socket was admitted");
    }
    const track = {enabled: true, stops: 0, stop() { this.stops++; },
      getSettings: () => ({deviceId: "default"})};
    tracks.push(track);
    return {getTracks: () => [track], getAudioTracks: () => [track]};
  },
}}, configurable: true});

const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const endpoint = "browser:desk", device = "desk-device", callId = "same-logical-call";
let snapshot = {endpoint_id: endpoint, device_id: device, call_id: callId, generation: 7,
  state: "in_call", media_owner: "self", owns_media: true, can_attach_media: true, can_control: true,
  tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"};
engine._hass = {
  async callWS(request) {
    assert.equal(request.type, "voip_stack/ha_softphone_state");
    assert.equal(request.endpoint_id, endpoint);
    assert.equal(request.media_client_id, engine.mediaClientId);
    return snapshot;
  },
  async callService(domain, service, data) {
    services.push({domain, service, data});
    assert.equal(domain, "voip_stack"); assert.equal(service, "hangup");
    assert.deepEqual(data, {device_id: device, call_id: callId,
      reason: "media_incompatible", expected_generation: 7});
    commandEntered.resolve();
    if (scenario.startsWith("retry_") && services.length === 1) {
      throw Object.assign(new Error("HA connection interrupted"), {code: "voip_control_timeout"});
    }
    if (scenario === "reply_successor") await command.promise;
  },
};
engine._reconnectHaControl = async () => {
  reconnectEntered.resolve();
  if (["retry_successor", "retry_same_generation"].includes(scenario)) await reconnect.promise;
  if (scenario === "retry_remote_successor") snapshot = {...snapshot, generation: 8,
    media_owner: "other", can_attach_media: false};
};
engine._connect = async (deviceId, selectedCall, endpointId, generation) => {
  // The socket boundary is deterministic; the real engine, PhoneCommands and
  // AudioSession run through admission, capture, command waits and cleanup.
  await engine.close("replace_connection", true);
  engine._deviceId = deviceId; engine._endpointId = endpointId;
  engine._callId = selectedCall; engine._callGeneration = generation;
  const socket = await createAudioTransport(
    {readyState: 1, closed: 0, frames: [], send(value) { this.frames.push(value); },
      close() { this.closed++; this.readyState = 3; }}, snapshot,
  );
  sockets.push(socket); engine._ws = socket; engine._lastSessionPayload = snapshot;
  return snapshot;
};
engine.addEventListener("error", event => errors.push(event.detail));
engine.retainLocalMedia(callId, endpoint, snapshot.generation);
const failed = engine.resumeSession({endpoint_id: endpoint}, device, snapshot);

const successor = async () => {
  healthy = true;
  snapshot = {...snapshot, generation: scenario === "retry_same_generation" ? 7 : 8};
  if (scenario === "retry_same_generation") await engine.close("lost_connection");
  await engine.resumeSession({endpoint_id: endpoint}, device, snapshot);
  assert.equal(engine._audioSession.ready, true);
  assert.equal(engine._state, "ACTIVE");
  return {context: engine._audioSession.audioContext, playback: engine._audioSession.playbackNode,
    socket: engine._ws, track: tracks.at(-1)};
};
let replacement;
if (scenario === "retired_setup") {
  await captureEntered.promise;
  replacement = await successor();
  capture.reject(new Error("Retired input setup failed late"));
} else if (scenario === "reply_successor") {
  await commandEntered.promise;
  replacement = await successor();
  command.resolve();
} else if (["retry_successor", "retry_same_generation"].includes(scenario)) {
  await reconnectEntered.promise;
  replacement = await successor();
  reconnect.resolve();
}
await failed;
assert.equal(engine._phoneCommands.terminating(endpoint, callId), false);
assert.equal(services.length, scenario === "retired_setup" ? 0 : scenario === "retry_current" ? 2 : 1);
if (replacement) {
  assert.equal(engine._audioSession.audioContext, replacement.context);
  assert.equal(engine._audioSession.playbackNode, replacement.playback);
  assert.equal(engine._ws, replacement.socket);
  assert.equal(replacement.context.state, "running");
  assert.equal(replacement.socket.closed, 0);
  assert.equal(replacement.track.stops, 0);
  assert.equal(engine._audioSession.ready, true);
  assert.equal(engine._state, "ACTIVE");
  assert.equal(engine.callId, callId);
  assert.equal(engine.hasLocalMedia(callId, endpoint), true);
  assert.equal(sockets[0].closed, 1);
} else {
  assert.equal(engine._state, scenario === "retry_remote_successor" ? "IDLE" : "ERROR");
  if (scenario === "retry_remote_successor") {
    assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).generation, 8);
    assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).state, "in_call");
    assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).media_owner, "other");
  }
  assert.equal(engine.callId, "");
  assert.equal(engine._ws, null);
  assert.equal(sockets[0].closed, 1);
  assert.equal(engine._audioSession.ready, false);
}
assert.equal(errors.length, scenario === "retired_setup" ? 0 : 1);
const evidence = {scenario, terminal_commands: services, successor_preserved: Boolean(replacement),
  final_state: engine._state, ready: engine._audioSession.ready,
  sockets: sockets.map(socket => ({closed: socket.closed, frames: socket.frames})), errors};
await engine.close();
engine.releaseLocalMedia(callId, endpoint);
process.stdout.write(JSON.stringify(evidence));
