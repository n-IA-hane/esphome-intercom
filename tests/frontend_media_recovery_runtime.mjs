// Real engine/audio ownership with controlled HA RPC, timers and media APIs.
import assert from "node:assert/strict";
import {installAudioWorkerPlatform, createAudioTransport, emitCapture, flushAudioWorker,
  socketForTransport} from "./support/audio_worker_platform.mjs";

const scenario = process.argv[2];
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
};
const turn = () => new Promise(resolve => setImmediate(resolve));
const until = async predicate => {
  for (let index = 0; index < 100; index++) {
    if (predicate()) return;
    await turn();
  }
  assert.ok(predicate(), "The controlled boundary was not reached");
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)), removeItem: key => values.delete(key)};
};
globalThis.sessionStorage = storage(); globalThis.localStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) {super(type); this.detail = options.detail;}
};
const nativeSchedule = globalThis.setTimeout, nativeCancel = globalThis.clearTimeout;
const timers = new Set();
globalThis.setTimeout = (callback, delay, ...args) => {
  if (delay !== 5000) return nativeSchedule(callback, delay, ...args).unref();
  const timer = {callback, args, unref() {}};
  timers.add(timer);
  return timer;
};
globalThis.clearTimeout = timer => {
  if (!timers.delete(timer)) nativeCancel(timer);
};
const fireTimer = () => {
  assert.equal(timers.size, 1, "Exactly one health or reconnect timer is owned");
  const timer = timers.values().next().value;
  timers.delete(timer);
  return timer.callback(...timer.args);
};
const nodes = () => ({connect: other => other, disconnect() {}});
const tracks = [], contexts = [], newSockets = [], services = [], queries = [];
let microphoneGate, videoSignature;
class AudioContext {
  constructor() {contexts.push(this); this.state = "running"; this.destination = {};
    this.audioWorklet = {addModule: async () => {}};}
  getOutputTimestamp() {return {performanceTime: 1, contextTime: 1};}
  createMediaStreamSource() {return nodes();}
  createGain() {return {...nodes(), gain: {value: 1}};}
  async close() {this.state = "closed";}
}
globalThis.AudioWorkletNode = class {
  constructor(_context, name) {
    this.messages = [];
    this.port = {postMessage: value => this.messages.push(value)};
    if (name === "voip-stack-audio-ready") queueMicrotask(() => this.port.onmessage?.({data: {type: "ready"}}));
  }
  connect(other) {return other;} disconnect() {}
};
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {mediaDevices: {
  async getUserMedia() {
    if (microphoneGate) {
      microphoneGate.entered.resolve();
      await microphoneGate.released.promise;
    }
    const track = {stops: 0, enabled: true, stop() {this.stops++;},
      getSettings: () => ({deviceId: "fixture"})};
    tracks.push(track);
    return {getTracks: () => [track], getAudioTracks: () => [track]};
  },
}}});
globalThis.WebSocket = class {
  static OPEN = 1; static CONNECTING = 0;
  constructor(url) {
    newSockets.push(this); this.url = url; this.readyState = 1; this.closed = 0; this.frames = [];
    queueMicrotask(() => {
      this.onopen?.();
      this.onmessage?.({data: JSON.stringify({tx_format: "48000:s16le:1:20",
        rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"})});
    });
  }
  close() {this.closed++; this.readyState = 3; this.onclose?.();}
  remoteClose() {this.closed++; this.readyState = 3; this.onclose?.();}
  send(value) {this.frames.push(value);}
};
globalThis.document = Object.assign(new EventTarget(), {hidden: false});
globalThis.window = {AudioContext, location: {protocol: "https:", host: "ha.test"},
  addEventListener() {}, setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval};
installAudioWorkerPlatform();
const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const endpoint = "desk", call = "retained-call", device = "desk-device";
const errors = [];
engine.addEventListener("error", event => errors.push(event.detail));
let state, admissionState, controlledLookup, sequence = 0;
engine._hass = {
  async callService(domain, service, data) {services.push({domain, service, data});},
  async callWS(request) {
    if (request.type === "auth/sign_path") {
      if (videoSignature && request.path.startsWith("/api/voip_stack/video_ws?")) {
        videoSignature.paths.push(request.path);
        await videoSignature.released.promise;
      }
      return {path: request.path};
    }
    assert.equal(request.type, "voip_stack/ha_softphone_state");
    if (controlledLookup) return controlledLookup(request);
    if (queries.length && admissionState) return {...admissionState, media_owner: "self"};
    const response = deferred(); queries.push({request, response}); return response.promise;
  },
};
const install = async (generation, callId = call) => {
  await engine.close("replaced_connection");
  state = {endpoint_id: endpoint, device_id: device, call_id: callId, generation,
    state: "in_call", sequence: ++sequence, revision: sequence,
    can_control: true, can_attach_media: true, media_owner: "self", owns_media: true};
  engine._snapshotStore.remember(state);
  engine.retainLocalMedia(callId, endpoint);
  engine._deviceId = device; engine._endpointId = endpoint;
  engine._callId = callId; engine._callGeneration = generation;
  const socket = await createAudioTransport(
    {closed: 0, readyState: 1, close() {this.closed++; this.readyState = 3;}},
    {tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"},
  );
  engine._ws = socket;
  await engine._setupAudio({audio_mode: "full_duplex"}, {call_id: callId,
    tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20", audio_direction: "sendrecv"});
  engine._setState("ACTIVE");
  return {generation, callId, socket, context: engine._audioSession.audioContext,
    playback: engine._audioSession.playbackNode, track: tracks.at(-1)};
};
const healthy = owner => {
  assert.equal(engine._ws, owner.socket, "Late work cannot replace the current socket");
  assert.equal(socketForTransport(owner.socket).closed, 0); assert.equal(owner.context.state, "running");
  assert.equal(engine._audioSession.audioContext, owner.context);
  assert.equal(engine._audioSession.playbackNode, owner.playback);
  assert.equal(owner.track.stops, 0); assert.equal(engine.callId, owner.callId);
  assert.equal(engine._callGeneration, owner.generation);
  assert.equal(engine._audioSession.ready, true); assert.equal(engine._state, "ACTIVE");
};
let survivor;
if (["prepared_reload", "prepared_reload_muted", "prepared_reload_new_generation"].includes(scenario)) {
  const expectedMuted = scenario === "prepared_reload_muted";
  const generation = scenario === "prepared_reload_new_generation" ? 8 : 7;
  sessionStorage.setItem("voip_stack_media_resume_hints_v1", JSON.stringify({
    [endpoint]: {call_id: call, generation: 7, microphone_muted: scenario !== "prepared_reload"},
  }));
  const reloaded = new engine.constructor();
  assert.equal(reloaded.mediaClientId, engine.mediaClientId);
  assert.equal(reloaded.hasLocalMedia(call, endpoint), false,
    "A reloaded document has no local resources before server authorization");
  const prepared = {endpoint_id: endpoint, device_id: device, call_id: call, generation,
    dial_id: 11, sequence: 20, revision: 30, state: "connecting", media_prepared: true,
    can_control: true, can_attach_media: true, media_owner: "available"};
  reloaded._hass = {
    async callWS(request) {
      if (request.type === "auth/sign_path") return {path: request.path};
      assert.equal(request.type, "voip_stack/ha_softphone_state");
      assert.equal(request.media_client_id, reloaded.mediaClientId);
      return {...prepared};
    },
    async callService() {assert.fail("Recovery must join the accepted server command, not send another intention");},
  };
  reloaded._onSoftphoneState(prepared);
  await until(() => reloaded._audioSession.ready && reloaded._state === "ACTIVE");
  assert.equal(reloaded.softphoneStateFor({endpoint_id: endpoint}).state, "connecting");
  assert.equal(reloaded.microphoneMuted, expectedMuted,
    "A resume preference belongs only to the exact authorized occurrence");
  assert.equal(tracks.at(-1).enabled, !expectedMuted);
  assert.equal(newSockets.length, 1);
  const socket = newSockets[0];
  assert.equal(socket.frames.filter(value => typeof value === "string" && JSON.parse(value).type === "audio_ready").length, 1);
  const pcm = Int16Array.from({length: 960}, (_, index) => index % 2 ? -1400 : 1400);
  emitCapture(reloaded._audioSession.captureNode,pcm.buffer);
  await flushAudioWorker();
  const wire = socket.frames.at(-1);
  assert.deepEqual(new Uint8Array(wire).slice(1),
    expectedMuted ? new Uint8Array(pcm.byteLength) : new Uint8Array(pcm.buffer));
  const inbound = new Uint8Array(1 + pcm.byteLength);
  inbound[0] = 1;
  inbound.set(new Uint8Array(pcm.buffer), 1);
  socket.onmessage({data: inbound.buffer});
  await flushAudioWorker();
  const played = reloaded._audioSession.playbackNode.messages.at(-1);
  assert.deepEqual(new Uint8Array(played.buffer).slice(1), new Uint8Array(pcm.buffer));
  reloaded.releaseLocalMedia(call, endpoint);
  await reloaded.close("test_complete");
  assert.equal(socket.closed, 1);
} else if (scenario === "terminal_generation") {
  survivor = await install(8);
  engine._onBusEvent({data: {type: "ended", state: "idle", call_id: call,
    endpoint_id: endpoint, generation: 7}});
  await turn(); healthy(survivor);
  engine._onBusEvent({data: {type: "ended", state: "idle", call_id: call,
    endpoint_id: endpoint, generation: 8}});
  await turn();
  healthy(survivor);
  assert.equal(queries.length, 2, "Events request current projections without revoking media themselves");
  queries[1].response.resolve({...state, state: "idle", sequence: ++sequence,
    revision: sequence, can_attach_media: false, terminal_reason: "cancelled"});
  await turn();
  assert.equal(socketForTransport(survivor.socket).closed, 1); assert.equal(survivor.track.stops, 1);
  queries[0].response.resolve({...state, generation: 7});
  await turn();
  assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).state, "idle");
  assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).terminal_reason, "cancelled");
  assert.equal(newSockets.length, 0, "A late projection cannot revive a retired occurrence");
  survivor = null;
} else if (scenario.startsWith("health_")) {
  class Connection extends EventTarget {
    reconnects = 0;
    async ping() {throw new Error("Control connection lost");}
    reconnect() {this.reconnects++;}
  }
  const connection = new Connection();
  engine._hass.connection = connection;
  const previous = await install(7);
  await fireTimer();
  const checking = fireTimer();
  await until(() => connection.reconnects === 1);
  if (scenario !== "health_current") {
    survivor = await install(scenario === "health_same_generation" ? 7 : 8);
  }
  fireTimer(); // The actual reconnect deadline, not a bypass of its owner.
  await checking;
  if (survivor) healthy(survivor);
  else {
    assert.equal(socketForTransport(previous.socket).closed, 1); assert.equal(previous.track.stops, 1);
    assert.equal(engine.localMediaCallIdFor(endpoint), "");
    assert.equal(errors.length, 1, "A current local media failure remains visible");
  }
} else if (scenario.startsWith("inspection_")) {
  survivor = await install(7);
  const previous = {...state};
  const inspecting = engine._mediaAttachState(call, endpoint);
  await until(() => queries.length === 1);
  if (scenario === "inspection_successor") {
    survivor = await install(8);
  } else if (scenario === "inspection_reset") {
    engine._busConnection = {};
    engine._snapshotStore.clear();
  } else if (scenario === "inspection_revoked") {
    assert.equal(engine.rememberSoftphoneState({...state, kind: "closed",
      sequence: ++sequence, revision: sequence}), true);
  }
  queries[0].response.resolve(previous);
  const inspected = await inspecting;
  assert.equal(inspected, null, "A superseded query cannot authorize media from an old occurrence or connection");
  healthy(survivor);
} else if (scenario === "video_push_during_audio_attach") {
  const old = await install(7, "consultation");
  let backend = {...state, call_id: call, generation: 8, sequence: ++sequence,
    revision: sequence, video_active: false,
    media_handoff: {previous_call_id: old.callId, endpoint_id: endpoint}};
  controlledLookup = () => ({...backend});
  microphoneGate = {entered: deferred(), released: deferred()};
  videoSignature = {paths: [], released: deferred()};
  engine._onSoftphoneState(backend);
  await microphoneGate.entered.promise;
  const attaching = engine._sessionAttachPromise;
  assert.ok(attaching);
  backend = {...backend, video_active: true, sequence: ++sequence, revision: sequence};
  engine._onSoftphoneState(backend);
  assert.equal(engine.softphoneStateFor({endpoint_id: endpoint}).video_active, true);
  microphoneGate.released.resolve();
  await attaching;
  assert.equal(engine._audioSession.ready, true, "Optional video signature cannot delay audio READY");
  assert.equal(engine.callId, call);
  assert.equal(newSockets.length, 1, "Exactly one successor audio socket was acquired");
  await until(() => videoSignature.paths.length);
  const signed = new URL(videoSignature.paths[0], "https://ha.test");
  assert.equal(videoSignature.paths.length, 1);
  assert.equal(signed.searchParams.get("call_id"), call);
  assert.equal(signed.searchParams.get("endpoint_id"), endpoint);
  assert.equal(signed.searchParams.get("client_id"), engine.mediaClientId);
  assert.equal(socketForTransport(old.socket).closed, 1);
  assert.equal(old.track.stops, 1);
  // A pending optional signature belongs to this exact occurrence. Retiring
  // audio before the signature returns must not open a late video socket.
  const starting = engine._videoAttachPromise;
  await engine.close("retire_pending_video_witness");
  videoSignature.released.resolve();
  await starting;
  assert.equal(newSockets.length, 1);
  assert.equal(errors.length, 0);
} else if (scenario.startsWith("replacement_")) {
  // Use the real socket lifecycle and snapshot publication. The older cases
  // above/below deliberately keep their independent, manually installed owner.
  state = {endpoint_id: endpoint, device_id: device, call_id: "consultation", generation: 7,
    state: "in_call", sequence: ++sequence, revision: sequence,
    can_control: true, can_attach_media: true, media_owner: "self", owns_media: true};
  let backend = state, automatic = true;
  controlledLookup = request => {
    assert.equal(request.media_client_id, engine.mediaClientId,
      "Every attachment must inspect this document's backend authority");
    const snapshot = {...backend};
    if (automatic) return snapshot;
    const response = deferred();
    queries.push({request, response, snapshot, replied: false});
    return response.promise;
  };
  const reply = (query, snapshot = query.snapshot) => {
    assert.equal(query.replied, false);
    query.replied = true;
    query.response.resolve(snapshot);
  };
  const pending = callId => queries.filter(query => !query.replied && query.snapshot.call_id === callId);
  const flush = async () => {for (let index = 0; index < 5; index++) await turn();};
  const owner = () => ({generation: engine._callGeneration, callId: engine.callId, socket: engine._ws,
    context: engine._audioSession.audioContext, playback: engine._audioSession.playbackNode,
    track: tracks.at(-1)});
  const offered = (previousCallId, callId, generation) => ({...state, call_id: callId, generation,
    sequence: ++sequence, revision: sequence,
    media_handoff: {endpoint_id: endpoint, previous_call_id: previousCallId}});
  assert.equal(engine.rememberSoftphoneState(state), true);
  engine.retainLocalMedia(state.call_id, endpoint);
  await engine.resumeSession({softphone: true, audio_mode: "full_duplex"}, device, state);
  const previous = owner();
  healthy(previous);
  assert.equal(newSockets.length, 1);
  assert.equal(engine.setMicrophoneMuted(true, {call_id: previous.callId, endpoint_id: endpoint}), true);
  assert.equal(previous.track.enabled, false);
  automatic = false;
  backend = offered(previous.callId, call, 8);
  let reconciling;
  if (scenario === "replacement_reconcile") {
    // The account query captured the old claim, but its server result already
    // describes the newly committed Call. A push overtakes that response.
    reconciling = engine.reconcileLocalMedia();
    await until(() => queries.length === 1);
  }
  const beforePublish = queries.length;
  engine._onSoftphoneState(backend);
  await until(() => queries.length > beforePublish);
  await flush();
  assert.equal(newSockets.length, 1, "A published handoff is not media authorization");
  healthy(previous);
  if (["replacement_lookup_superseded", "replacement_lookup_other",
    "replacement_local_close", "replacement_new_connection"].includes(scenario)) {
    const responses = pending(call);
    if (scenario.startsWith("replacement_lookup_")) {
      assert.ok(responses.length >= 2, "Adoption and ordinary autosync both inspect document authority");
      // Answer autosync first, leaving adoption suspended. A newer push makes
      // its earlier document response stale; readSoftphoneState returns null.
      const superseded = scenario === "replacement_lookup_superseded";
      const denied = superseded ? responses.at(-1).snapshot :
        {...backend, media_owner: "other", owns_media: false};
      if (superseded) {
        backend = {...backend, sequence: ++sequence, revision: sequence};
        engine._onSoftphoneState(backend);
      }
      reply(responses.at(-1), denied);
      await flush();
      assert.equal(newSockets.length, 1, "A rejected autosync lookup cannot open replacement media");
      healthy(previous);
      for (const query of pending(call)) reply(query, denied);
      await flush();
      assert.equal(newSockets.length, 1, "A rejected adoption cannot promote its optimistic claim");
      healthy(previous);
      assert.notEqual(engine.localMediaCallIdFor(endpoint), call);
      if (scenario === "replacement_lookup_superseded") {
        assert.equal(engine.localMediaCallIdFor(endpoint), previous.callId);
        assert.equal(engine.microphoneMuted, true);
      } else {
        socketForTransport(previous.socket).onmessage({data: JSON.stringify({audio_direction: "sendrecv"})});
        await flush();
        assert.equal(previous.track.enabled, false,
          "Rejecting the target claim cannot unmute the still-active predecessor's microphone");
        assert.equal(engine.microphoneMuted, true);
      }
      survivor = previous;
    } else {
      const connection = engine._connectGeneration;
      await engine.close("explicit_local_close");
      assert.ok(engine._connectGeneration > connection);
      if (scenario === "replacement_new_connection") {
        // Keep the same optimistic target claim while replacing its media
        // operation. A late adoption must fence the connection as well as the
        // claim object, or it can restore the old Call over a successful resume.
        automatic = true;
        await engine.resumeSession({softphone: true, audio_mode: "full_duplex"}, device, backend);
        survivor = owner();
        healthy(survivor);
        assert.equal(engine.localMediaCallIdFor(endpoint), call);
      }
      for (const query of pending(call)) reply(query);
      await flush();
      if (survivor) {
        healthy(survivor);
        assert.equal(engine.localMediaCallIdFor(endpoint), call);
        assert.equal(newSockets.length, 2, "Retired work cannot replace a newer connection to the same target");
      } else {
        assert.equal(engine._ws, null);
        assert.equal(engine.callId, "");
        assert.equal(engine._audioSession.ready, false);
        assert.equal(newSockets.length, 1, "An explicit local close cancels the pending adoption");
      }
      assert.equal(socketForTransport(previous.socket).closed, 1);
      assert.equal(previous.track.stops, 1);
    }
    assert.ok(queries.every(query => query.replied));
    assert.equal(errors.length, 0);
  } else {
    if (scenario === "replacement_socket_close") {
      const connection = engine._connectGeneration;
      socketForTransport(previous.socket).remoteClose();
      await flush();
      assert.equal(engine._connectGeneration, connection, "The peer's close is not an explicit local close");
      assert.equal(engine._ws, null);
      assert.equal(previous.track.stops, 1);
    } else if (scenario === "replacement_old_terminal") {
      engine._onBusEvent({data: {type: "ended", state: "idle", call_id: previous.callId,
        endpoint_id: endpoint, generation: previous.generation}});
      await flush();
    } else if (scenario === "replacement_reconcile") {
      reply(queries[0]);
      await reconciling;
    } else if (scenario === "replacement_chain") {
      backend = offered(call, "second-retained-call", 9);
      engine._onSoftphoneState(backend);
      await flush();
      assert.equal(newSockets.length, 1, "Neither step in an unverified handoff chain may open media");
      healthy(previous);
    } else throw new Error("Unknown replacement scenario " + scenario);
    const target = backend;
    assert.equal(newSockets.length, 1, "Lifecycle observations cannot bypass the pending document lookup");
    automatic = true;
    const responses = pending(target.call_id);
    if (scenario === "replacement_reconcile") {
      // Let a concurrent autosync finish before the earlier adoption lookup.
      // Its late continuation must not roll back the completed target owner.
      if (responses.length) reply(responses.at(-1));
    } else {
      for (const query of responses) reply(query);
    }
    await flush();
    assert.equal(engine.callId, target.call_id,
      "A valid document handoff must survive predecessor closure, reconciliation and newer handoffs");
    assert.equal(engine.localMediaCallIdFor(endpoint), target.call_id);
    assert.equal(engine._callGeneration, target.generation);
    assert.equal(newSockets.length, 2, "The replacement owns exactly one media connection");
    survivor = owner();
    healthy(survivor);
    assert.equal(engine.microphoneMuted, true, "The same document keeps its mute across Call-ID changes");
    assert.equal(survivor.track.enabled, false);
    const saved = JSON.parse(sessionStorage.getItem("voip_stack_media_resume_hints_v1"))[endpoint];
    assert.equal(saved.call_id, target.call_id);
    assert.equal(saved.microphone_muted, true);
    for (const query of queries.filter(query => !query.replied)) reply(query);
    await flush();
    // Stale queries and another old terminal event cannot undo the new claim,
    // attach an intermediate Call, or reopen a second audio pipeline.
    engine._onBusEvent({data: {type: "ended", state: "idle", call_id: previous.callId,
      endpoint_id: endpoint, generation: previous.generation}});
    await flush();
    healthy(survivor);
    assert.equal(engine.localMediaCallIdFor(endpoint), target.call_id);
    assert.equal(newSockets.length, 2);
    assert.equal(socketForTransport(previous.socket).closed, 1);
    assert.equal(previous.track.stops, 1);
    assert.equal(errors.length, 0);
  }
} else if (scenario.startsWith("handoff_")) {
  survivor = await install(7, "consultation");
  const handoff = {endpoint_id: endpoint, previous_call_id: "consultation"};
  const offered = {...state, call_id: call, generation: 8, sequence: ++sequence,
    revision: sequence, media_handoff: handoff};
  admissionState = offered;
  assert.equal(engine.rememberSoftphoneState(offered), true);
  const adopting = engine._adoptSoftphoneReplacement(offered);
  await until(() => queries.length === 1);
  if (scenario === "handoff_ended") {
    assert.equal(engine.rememberSoftphoneState({...offered, state: "idle", can_attach_media: false,
      sequence: ++sequence, revision: sequence}), true);
  } else if (scenario === "handoff_successor") {
    assert.equal(engine.rememberSoftphoneState({...offered, call_id: "successor", generation: 9,
      sequence: ++sequence, revision: sequence, media_handoff: null}), true);
  } else if (scenario === "handoff_reset") {
    engine._snapshotStore.clear();
  }
  queries[0].response.resolve({...offered, media_owner: "self"});
  const accepted = await adopting;
  if (scenario === "handoff_current") {
    assert.equal(accepted, true);
    assert.equal(engine.localMediaCallIdFor(endpoint), call);
    assert.equal(newSockets.length, 1); assert.equal(engine._audioSession.ready, true);
    assert.equal(socketForTransport(survivor.socket).closed, 1); survivor = null;
  } else {
    assert.equal(accepted, false, "A stale ownership lookup cannot admit a replacement");
    assert.equal(engine.localMediaCallIdFor(endpoint), "consultation");
    assert.equal(newSockets.length, 0); healthy(survivor);
  }
} else throw new Error("Unknown scenario " + scenario);
assert.equal(services.length, 0, "Local observation and recovery cannot invent PBX commands");
const evidence = {scenario, newSockets: newSockets.length, requests: queries.length,
  localErrors: errors.length, survivor: survivor ? survivor.generation : null};
engine._hass.connection = null;
engine._busConnection = null;
engine.releaseLocalMedia(engine.localMediaCallIdFor(endpoint), endpoint);
await engine.close("test_complete");
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(context => context.state === "closed"));
assert.equal(timers.size, 0);
process.stdout.write(JSON.stringify(evidence));
