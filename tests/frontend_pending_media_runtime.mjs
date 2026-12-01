import assert from "node:assert/strict";

const scenario = process.argv[2];
const scopeMode = process.argv[3] || "";
const queryChanges = {
  query_call: { call_id: "another-call" }, query_generation: { generation: 8 },
  query_endpoint: { endpoint_id: "browser:other" }, query_owner: { media_owner: "other" },
  query_attach: { can_attach_media: false }, query_control: { can_control: false },
  query_sequence: { sequence: 10 }, query_revision: { revision: 23 },
};
const defer = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const turn = () => new Promise(resolve => setImmediate(resolve));
const bounded = async (promise, message) => {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), 1000);
    })]);
  } finally { clearTimeout(timer); }
};
const storage = () => {
  const values = new Map();
  return { getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key) };
};
const queryEntered = defer(), releaseQuery = defer(), captureEntered = defer(), releaseCapture = defer();
const resumeHeld = defer(), releaseResume = defer(), setupFailed = defer();
globalThis.sessionStorage = storage();
globalThis.localStorage = storage();
const tracks = [], contexts = [], worklets = [], sockets = [], events = [];
const graphNode = () => ({ connect: node => node, disconnect() {} });
class AudioContext {
  constructor() {
    contexts.push(this); this.state = "running"; this.destination = {};
    this.audioWorklet = { addModule: async () => {} };
  }
  createMediaStreamSource() { return graphNode(); }
  createGain() { return { ...graphNode(), gain: { value: 1 } }; }
  async close() { this.state = "closed"; }
}
class Worklet {
  constructor(_context, name) {
    this.name = name; this.messages = [];
    this.port = { postMessage: value => this.messages.push(value) };
    worklets.push(this);
  }
  connect(node) { return node; }
  disconnect() {}
}
globalThis.AudioWorkletNode = Worklet;
Object.defineProperty(globalThis, "navigator", { value: { mediaDevices: {
  getUserMedia: async () => {
    if (scenario === "setup_failure") {
      setupFailed.resolve();
      throw new Error("Microphone permission failed after the media socket opened");
    }
    const track = { enabled: true, stops: 0,
      getSettings: () => ({ deviceId: "default" }), stop() { this.stops++; } };
    tracks.push(track);
    if (["cancel_setup", "service_error_setup"].includes(scenario)) {
      captureEntered.resolve();
      await releaseCapture.promise;
    }
    return { getTracks: () => [track], getAudioTracks: () => [track] };
  },
} }, configurable: true });
globalThis.window = {
  location: { protocol: "https:", host: "ha.example" }, AudioContext,
  addEventListener() {},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
};
if (!globalThis.CustomEvent) globalThis.CustomEvent = class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
const endpoint = "browser:desk", device = "desk-device", callId = "retained-sip-call";
let state = { endpoint_id: endpoint, device_id: device, state: "idle", call_id: callId,
  generation: 7, sequence: 10, revision: 20, can_attach_media: false, can_control: true };
const prepared = { ...state, state: "in_call", sequence: 11, revision: 24,
  direction: "incoming", can_attach_media: true, last_sip_event: "BROWSER_MEDIA_PREPARED",
  media_owner: "available", video_active: false };
const otherPhone = { ...state, endpoint_id: "browser:other", device_id: "other-device", call_id: "" };
const preferredPhone = scopeMode === "preferred_mismatch" ? otherPhone : state;
const service = defer(), requested = defer(), audioReady = defer();
let serviceSettled = false, backendReplied = false, aborted = false, queryCount = 0;
void service.promise.then(() => { backendReplied = true; }, () => {});
const listeners = [], requests = [], services = [];
const connection = {
  addEventListener() {}, removeEventListener() {},
  async subscribeMessage(callback, request) {
    const entry = { callback, request, active: true }; listeners.push(entry);
    if (request.type === "voip_stack/subscribe_ha_softphone_state") {
      // Like the native subscription, resolve preferred once per stream.
      const snapshot = request.endpoint_id || request.device_id ? state : preferredPhone;
      entry.endpointId = snapshot.endpoint_id;
      queueMicrotask(() => { if (entry.active) callback({ ...snapshot }); });
    }
    return () => { entry.active = false; };
  },
};
const emit = snapshot => {
  state = { ...snapshot };
  for (const entry of [...listeners]) {
    if (entry.active && entry.request.type === "voip_stack/subscribe_ha_softphone_state" &&
        entry.endpointId === snapshot.endpoint_id) {
      entry.callback({ ...snapshot });
    }
  }
};
const serviceResponse = snapshot => ({ response: { schema_version: 2, success: true,
  operation: "call", phone: { endpoint_id: endpoint, device_id: device, kind: "browser" },
  // The actual public schema intentionally does not carry media or generation.
  call: { call_id: snapshot.call_id, state: snapshot.state, destination: "701" } } });
let readyAction = () => {};
class MediaSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  constructor(url) {
    this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.frames = [];
    sockets.push(this); events.push("media_socket");
    queueMicrotask(() => {
      if (this.readyState !== 0) return;
      this.readyState = 1; this.onopen?.();
      this.onmessage?.({ data: JSON.stringify({ ...state,
        tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20",
        audio_direction: "sendrecv" }) });
    });
  }
  send(frame) {
    this.frames.push(frame);
    if (typeof frame === "string" && JSON.parse(frame).type === "audio_ready") {
      events.push("audio_ready"); audioReady.resolve();
      readyAction(this);
    }
  }
  close() { this.readyState = 3; this.onclose?.(); }
}
globalThis.WebSocket = MediaSocket;
const { voipStackEngine: engine } = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const hass = {
  connection,
  async callWS(request) {
    requests.push(request);
    if (request.type === "voip_stack/ha_softphone_state") {
      assert.equal(request.media_client_id, engine.mediaClientId);
      queryCount++;
      if (queryCount === 1 && ["cancel_query", "queued_prepared", "late_query_reply", "scope_revoked"].includes(scenario)) {
        queryEntered.resolve();
        return releaseQuery.promise;
      }
      if (queryCount === 2 && scenario === "second_query_generation") return { ...state, generation: 8 };
      if (queryChanges[scenario]) return { ...state, ...queryChanges[scenario] };
      return { ...state };
    }
    if (request.type === "auth/sign_path") return { path: request.path };
    assert.equal(request.type, "call_service"); assert.equal(request.service, "call");
    assert.equal(request.return_response, true);
    assert.equal(request.service_data.media_client_id, engine.mediaClientId);
    events.push("call_request"); requested.resolve(request);
    if (scenario === "ordinary_call") {
      state = { ...prepared, last_sip_event: "INVITE_200" };
      service.resolve(serviceResponse(state));
    }
    return service.promise;
  },
  async callService(...args) { services.push(args); },
};
engine.configure(hass);
const errors = [];
engine.addEventListener("error", event => errors.push(event.detail));
if (["success_during_resume", "cancel_after_success", "cancel_terminal_after_success"].includes(scenario)) {
  const resume = engine._resumeSessionLocked.bind(engine);
  let first = true;
  engine._resumeSessionLocked = async (...args) => {
    await resume(...args);
    if (first) {
      first = false; resumeHeld.resolve(); await releaseResume.promise;
    }
  };
}
// A mounted view has the same exclusive media intent as a real card/Dashboard.
const viewStates = [];
const selector = scopeMode.startsWith("preferred") ? {}
  : scopeMode === "device" ? { device_id: device } : { endpoint_id: endpoint };
const unsubscribe = engine.subscribeSoftphoneState(snapshot => viewStates.push(snapshot), selector);
const phoneStreams = () => listeners.filter(entry => entry.active &&
  entry.request.type === "voip_stack/subscribe_ha_softphone_state");
await turn();
if (scopeMode === "preferred") {
  engine.rememberSoftphoneState({ ...otherPhone, kind: "closed", state: "unavailable" });
}
if (scenario === "stale_replay") engine.rememberSoftphoneState(prepared);
const intent = {};
assert.equal(engine.tryAcquireMediaIntent(endpoint, intent), true);
const successScenarios = ["ready", "duplicate", "queued_prepared", "success_during_resume", "cancel_after_success", "cancel_terminal_after_success"];
if (successScenarios.includes(scenario)) readyAction = () => {
  assert.equal(backendReplied, false, "READY must precede the backend commit reply");
  service.resolve(serviceResponse(state));
};
const operation = engine.startHaSoftphone("701", { endpoint_id: endpoint, device_id: device },
  { shouldAbort: () => aborted });
const outcome = operation.then(value => {
  serviceSettled = true; events.push("call_reply"); return value;
});
void outcome.catch(() => {});
await requested.promise;
if (scopeMode) {
  assert.equal(phoneStreams().length, scopeMode === "preferred_mismatch" ? 2 : 1,
    "A pending call must reuse the resolved phone stream, or open only its own endpoint fallback");
  if (scopeMode === "preferred_mismatch") {
    assert.equal(phoneStreams().at(-1).request.endpoint_id, endpoint,
      "An unrelated preferred phone must not supply this call's observations");
  }
}
if (scenario === "queued_prepared") {
  emit({ ...prepared, call_id: "stale-other-call" });
  await queryEntered.promise;
  emit(prepared); // New, valid event arrives while the old query is in flight.
  releaseQuery.resolve({ ...prepared });
} else if (scenario === "no_prepared") {
  emit({ ...prepared, last_sip_event: "INVITE_200" });
} else if (scenario !== "ordinary_call") {
  emit(prepared);
  if (scenario === "duplicate") emit(prepared);
}
const waitReady = () => bounded(audioReady.promise,
  "BROWSER_MEDIA_PREPARED must attach audio while the public callWS promise is pending");
const rejectService = async () => {
  service.reject(new Error("Prepared route did not commit"));
  await assert.rejects(bounded(outcome, "Rejected call must release its candidate"), /did not commit/);
};
const assertNoMediaOwner = () => {
  assert.equal(engine.softphoneCallIdFor(endpoint), "", "Failed candidate must not retain a local media claim");
  assert.equal(engine._ws, null);
  assert.ok(sockets.every(item => item.readyState === 3));
};
let pcmBytes = 0, successorIntent = null;
if (successScenarios.includes(scenario) || scenario === "ordinary_call") {
  await waitReady();
  if (["success_during_resume", "cancel_after_success", "cancel_terminal_after_success"].includes(scenario)) {
    await resumeHeld.promise;
    assert.equal(backendReplied, true);
    assert.equal(serviceSettled, false, "The successful reply must join its unfinished attach");
    assert.equal(sockets[0].readyState, 1);
    if (["cancel_after_success", "cancel_terminal_after_success"].includes(scenario)) {
      aborted = true;
      if (scenario === "cancel_after_success") engine.releaseMediaIntent(intent);
      else emit({ ...prepared, state: "idle", can_attach_media: false, sequence: 12, revision: 25 });
      const reply = await bounded(outcome, "Cancellation must not wait on a retired attach");
      assert.equal(reply.superseded, true);
      assert.equal(services.length, 1);
      assert.equal(services[0][1], "hangup");
      assert.equal(services[0][2].expected_generation, prepared.generation);
      assertNoMediaOwner();
    }
    releaseResume.resolve();
  }
  const reply = await bounded(outcome, "The public call must complete after READY");
  if (!["cancel_after_success", "cancel_terminal_after_success"].includes(scenario)) {
    assert.equal(reply.call_id, callId);
    assert.equal(engine.ownsSoftphoneSession(callId, endpoint), true);
    assert.equal(engine._audioSession.ready, true);
    assert.equal(sockets.length, 1);
    assert.equal(sockets[0].readyState, MediaSocket.OPEN);
    assert.deepEqual(events, ["call_request", "media_socket", "audio_ready", "call_reply"]);
    assert.ok(queryCount >= 1);
    assert.equal(services.length, 0);
    const pcm = Int16Array.from({ length: 960 }, (_, index) => index % 2 ? -1200 : 1200);
    pcmBytes = pcm.byteLength;
    engine._sendAudio(pcm.buffer);
    const wire = sockets[0].frames.at(-1);
    assert.deepEqual(new Uint8Array(wire).slice(1), new Uint8Array(pcm.buffer));
    sockets[0].onmessage({ data: Uint8Array.from(new Uint8Array(wire)).buffer });
    const playback = worklets.find(item => item.name === "voip-stack-playback-processor");
    assert.deepEqual(new Uint8Array(playback.messages.at(-1).buffer).slice(1), new Uint8Array(pcm.buffer));
  }
} else if (scenario === "late_query_reply") {
  await queryEntered.promise;
  const pendingQuery = engine._pendingCallMedia.task;
  service.resolve(serviceResponse(prepared));
  await bounded(outcome, "A normal service reply must not join an unselected prepared-state query");
  assert.equal(backendReplied, true);
  assert.equal(sockets.length, 1);
  const normalSocket = engine._ws;
  releaseQuery.resolve(prepared);
  await pendingQuery;
  assert.equal(engine._ws, normalSocket, "A late preparation query cannot replace the completed normal attach");
  assert.equal(sockets.length, 1);
  assert.equal(engine._audioSession.ready, true);
  assert.equal(engine.ownsSoftphoneSession(callId, endpoint), true);
  assert.equal(services.length, 0);
} else if (scenario === "cancel_query") {
  await queryEntered.promise;
  aborted = true; engine.releaseMediaIntent(intent);
  releaseQuery.resolve(prepared);
  service.resolve(serviceResponse(prepared));
  assert.equal((await outcome).superseded, true);
  assert.equal(sockets.length, 0);
  assert.equal(services.length, 1);
  assert.equal(services[0][2].expected_generation, prepared.generation);
  assertNoMediaOwner();
} else if (scenario === "scope_revoked") {
  await queryEntered.promise;
  const nativeStream = phoneStreams()[0];
  nativeStream.callback({ kind: "closed", reason: "permissions_revoked" });
  releaseQuery.resolve(prepared);
  service.resolve(serviceResponse(prepared));
  assert.equal((await outcome).superseded, true);
  assert.equal(sockets.length, 0, "A query completed after revocation cannot open media");
  assert.equal(services.length, 0, "Revocation does not authorize an old controller to hang up the call");
  assertNoMediaOwner();
} else if (["cancel_setup", "service_error_setup"].includes(scenario)) {
  await bounded(captureEntered.promise, "Setup must reach its asynchronous microphone boundary");
  const attaching = engine._pendingCallMedia.task;
  if (scenario === "cancel_setup") {
    aborted = true; engine.releaseMediaIntent(intent);
    service.resolve(serviceResponse(prepared));
    assert.equal((await bounded(outcome, "Cancelled setup must not block call control")).superseded, true);
    assert.equal(services.length, 1);
    assert.equal(services[0][2].expected_generation, prepared.generation);
  } else {
    await rejectService();
    assert.equal(services.length, 0);
  }
  releaseCapture.resolve();
  await bounded(attaching, "Retired microphone result must be disposed");
  assert.equal(events.includes("audio_ready"), false);
  assertNoMediaOwner();
} else if (scenario === "setup_failure") {
  await bounded(setupFailed.promise, "Failure must happen after media socket admission");
  await engine._pendingCallMedia.task;
  assert.equal(sockets.length, 1);
  assert.equal(events.includes("audio_ready"), false);
  assert.equal(services.length, 0, "A pre-commit setup failure must not hang up the retained SIP caller");
  assertNoMediaOwner();
  await rejectService();
  assert.ok(errors.some(message => String(message).includes("Microphone permission")));
} else if (scenario === "service_error_ready" || scenario.startsWith("successor_")) {
  await waitReady();
  await engine._pendingCallMedia.task;
  assert.equal(engine._sessionAttachKey, "", "Exercise cleanup after the attach Promise's finally");
  if (scenario.startsWith("successor_")) {
    engine.releaseMediaIntent(intent);
    await engine._waitForMediaCleanup();
    successorIntent = {};
    assert.equal(engine.tryAcquireMediaIntent(endpoint, successorIntent), true);
    emit({ ...prepared, generation: scenario === "successor_generation" ? 8 : 7,
      sequence: 20, revision: 40 });
    engine.claimSoftphoneSession(callId, endpoint);
    await engine.resumeSession({ endpoint_id: endpoint, device_id: device }, device, state);
    assert.equal(sockets.length, 2);
    assert.equal(sockets[1].readyState, 1);
    if (scenario === "successor_same_generation") {
      service.resolve(serviceResponse(prepared));
      assert.equal((await outcome).superseded, true);
    } else await rejectService();
    assert.equal(engine._ws, sockets[1], "Old result cannot close the successor using the same Call-ID");
    assert.equal(engine.ownsSoftphoneSession(callId, endpoint), true);
    assert.equal(engine._audioSession.ready, true);
  } else {
    await rejectService();
    assertNoMediaOwner();
  }
  assert.equal(services.length, 0);
} else {
  assert.ok(["stale_replay", "no_prepared", "second_query_generation", ...Object.keys(queryChanges)].includes(scenario));
  for (let index = 0; index < 3; index++) await turn();
  assert.equal(sockets.length, 0, "Mismatching or stale capability must never open media");
  assert.equal(engine.softphoneCallIdFor(endpoint), "");
  if (["stale_replay", "no_prepared"].includes(scenario)) assert.equal(queryCount, 0);
  await rejectService();
  assert.equal(services.length, 0);
  assertNoMediaOwner();
}
engine.releaseMediaIntent(intent);
if (successorIntent) engine.releaseMediaIntent(successorIntent);
engine.releaseSoftphoneSession(callId, endpoint);
let retainedViewStreams = null;
if (scopeMode) {
  retainedViewStreams = phoneStreams().length;
  assert.equal(retainedViewStreams, scenario === "scope_revoked" ? 0 : 1,
    "Finishing or cancelling the pending observer must preserve the mounted view's subscription");
  if (scenario !== "scope_revoked") {
    const before = viewStates.length;
    emit({ ...(scopeMode === "preferred_mismatch" ? otherPhone : state),
      state: "idle", call_id: "", can_attach_media: false });
    assert.equal(viewStates.length, before + 1, "The mounted view must still receive its native state once");
  }
}
unsubscribe();
await engine.close("test_complete");
assert.ok(sockets.every(item => item.readyState === 3));
assert.ok(contexts.every(item => item.state === "closed"));
assert.ok(tracks.every(item => item.stops === 1));
if (scopeMode) assert.equal(phoneStreams().length, 0, "Unmount must release the last phone stream");
console.log(JSON.stringify({ scenario, events, queries: queryCount,
  mediaSockets: sockets.length, PCM_bytes: pcmBytes, stoppedTracks: tracks.length,
  closedContexts: contexts.length, ownerReleased: !engine.softphoneCallIdFor(endpoint),
  ...(scopeMode ? { scopeMode, retainedViewStreams } : {}) }));
