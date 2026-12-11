import assert from "node:assert/strict";

const scenario = process.argv[2];
const turn = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key)};
};
globalThis.localStorage = storage(); globalThis.sessionStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
const documentEvents = new EventTarget(), windowEvents = new EventTarget();
globalThis.document = documentEvents;
const tracks = [], contexts = [], preparations = [], errors = [];
let capture = null, rejectAudio = false, rejectVideo = false;
const graphNode = () => ({connect: other => other, disconnect() {}});
class AudioContext {
  constructor() { contexts.push(this); this.state = "running"; this.destination = {};
    this.audioWorklet = {addModule: async () => {}}; }
  getOutputTimestamp() { return {performanceTime: 1, contextTime: 1}; }
  createMediaStreamSource() { return graphNode(); }
  createGain() { return {...graphNode(), gain: {value: 1}}; }
  async close() { this.state = "closed"; }
}
class Worklet {
  constructor(_context, name, options) {
    preparations.push({name, options});
    this.port = {postMessage() {}};
    if (name === "voip-stack-audio-ready") queueMicrotask(() => this.port.onmessage?.({data: {type: "ready"}}));
  }
  connect(other) { return other; }
  disconnect() {}
}
globalThis.AudioWorkletNode = Worklet;
globalThis.window = {AudioContext, isSecureContext: false, location: {protocol: "http:", host: "ha.test"},
  addEventListener: (...args) => windowEvents.addEventListener(...args),
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval};
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {mediaDevices: {
  async getUserMedia(constraints) {
    if (constraints.video ? rejectVideo : rejectAudio) throw new Error(constraints.video ? "camera denied" : "microphone denied");
    const track = {stops: 0, enabled: true, stop() { this.stops++; }, getSettings: () => ({deviceId: "fixture"})};
    tracks.push(track);
    if (capture && !constraints.video) await capture.promise;
    return {getAudioTracks: () => constraints.video ? [] : [track], getVideoTracks: () => constraints.video ? [track] : [],
      getTracks: () => [track]};
  }, addEventListener() {}, enumerateDevices: async () => [],
}}});
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const owner = {endpoint_id: "account", device_id: "device", browser_client: true};
let state = {...owner, state: "idle", call_id: "", generation: 1, dial_id: 1, sequence: 1, revision: 1,
  can_control: true, can_attach_media: false, enabled: true, capabilities: ["audio", "video"]};
const subscriptions = [], contacts = new Map(), services = [], renewals = [];
let query = null;
let rejectStateSubscription = false;
class Connection extends EventTarget {
  async subscribeMessage(callback, request) {
    const row = {callback, request, active: true}; subscriptions.push(row);
    if (request.type === "voip_stack/subscribe_browser_terminal") {
      const key = `${owner.endpoint_id}|${request.document_id}`;
      const token = {epoch: request.connection_epoch}; contacts.set(key, token);
      queueMicrotask(() => { if (row.active) callback({endpoint_id: owner.endpoint_id, renew_after: 60}); });
      return () => { row.active = false; if (contacts.get(key) === token) contacts.delete(key); };
    }
    if (request.type === "voip_stack/subscribe_account_state") {
      if (rejectStateSubscription) {
        throw Object.assign(new Error("Unknown phone endpoint"), {code: "unknown_endpoint"});
      }
      queueMicrotask(() => { if (row.active) callback({...state}); });
    }
    return () => { row.active = false; };
  }
  async sendMessagePromise(request) {
    renewals.push(request);
    return {endpoint_ids: [owner.endpoint_id], renew_after: 60};
  }
}
const connection = new Connection();
const emit = patch => {
  state = {...state, ...patch, sequence: state.sequence + 1, revision: state.revision + 1};
  for (const row of subscriptions) if (row.active && row.request.type === "voip_stack/subscribe_account_state") row.callback({...state});
};
const hass = {connection, async callWS(request) {
  assert.equal(request.type, "voip_stack/account_state");
  if (query) { const result = query; query = null; return result.promise; }
  return {...state};
}, async callService(domain, service, data) {
  services.push({domain, service, data});
  if (service === "answer") emit({state: "in_call", can_answer: false, can_attach_media: false});
}};
engine.addEventListener("error", event => errors.push(event.detail));
engine.configure(hass);
const view = [];
const selector = scenario === "unknown_endpoint_id"
  ? {endpoint_id: owner.endpoint_id} : {device_id: owner.device_id};
const release = engine.subscribeAccountState(snapshot => view.push(snapshot), selector);
await turn();
const ring = (patch = {}) => emit({state: "ringing", call_id: "call", generation: 5, dial_id: 12,
  direction: "incoming", can_answer: true, audio_direction: "sendrecv", auto_answer: false, ...patch});
if (scenario === "presence") {
  assert.equal(contacts.size, 1);
  await engine.retainBrowserTerminal({endpoint_id: owner.endpoint_id});
  assert.equal(contacts.size, 1, "Selectors resolve to one account/document contact");
  release();
  assert.equal(contacts.size, 1, "Unmounting all views does not end the terminal");
  documentEvents.visibilityState = "hidden";
  documentEvents.dispatchEvent(new Event("visibilitychange"));
  assert.equal(contacts.size, 1, "Visibility alone does not withdraw presence");
  assert.equal(tracks.length, 0, "Presence does not acquire capture");
  const old = subscriptions.filter(row => row.request.type === "voip_stack/subscribe_browser_terminal");
  engine._phoneStateRevoked = true;
  connection.dispatchEvent(new Event("ready"));
  await turn();
  assert.equal(contacts.size, 1, "Read revocation does not filter reconnect presence");
  for (const row of old) row.callback({endpoint_id: "stale-account"});
  assert.ok([...engine._documentContacts.records()].every(row => row.endpointId === owner.endpoint_id));
} else if (["media_inspection_publishes", "media_inspection_then_push"].includes(scenario)) {
  ring();
  state = {...state, state: "in_call", can_answer: false, can_attach_media: true,
    media_owner: "self", sequence: state.sequence + 1, revision: state.revision + 1};
  let sockets = 0;
  globalThis.WebSocket = class {
    static OPEN = 1;
    static CONNECTING = 0;
    constructor() {
      sockets++;
      throw new Error("An inspection cannot launch another media operation");
    }
  };
  const accepted = await engine.readAccountState(owner, {forMedia: true});
  assert.equal(engine.accountStateFor(owner), accepted);
  assert.equal(view.at(-1), accepted, "Every admitted query updates the view through the same reducer");
  assert.equal(accepted.state, "in_call");
  assert.equal(accepted.can_attach_media, true, "Presentation does not erase the admitted authority");
  await engine.syncDocumentMedia(owner, accepted);
  await turn();
  assert.equal(sockets, 0, "A delayed view callback cannot promote an inspection into recovery");
  assert.equal(tracks.length, 0);
  assert.equal(contexts.length, 0);
  assert.equal(engine.localMediaCallIdFor(owner.endpoint_id), "");
  assert.equal(errors.length, 0);
  const resumes = [];
  const resume = engine.resumeSession;
  engine.resumeSession = async (...args) => { resumes.push(args); };
  try {
    // No sequence/generation increase is needed: a normal account
    // observation carries its own purpose even when the facts are unchanged.
    if (scenario === "media_inspection_publishes") await engine.readAccountState(owner);
    else for (const row of subscriptions) {
      if (row.active && row.request.type === "voip_stack/subscribe_account_state") {
        row.callback({...state});
      }
    }
    assert.equal(resumes.length, 1, "An equivalent ordinary observation admits recovery exactly once");
    assert.equal(resumes[0][2].call_id, state.call_id);
    assert.equal(resumes[0][2].generation, state.generation);
    assert.equal(resumes[0][2].sequence, accepted.sequence);
    assert.equal(resumes[0][2].revision, accepted.revision);
    assert.equal(engine.localMediaCallIdFor(owner.endpoint_id), state.call_id);
  } finally {
    engine.resumeSession = resume;
  }
  emit({state: "idle", can_attach_media: false, media_owner: "other"});
  assert.equal(view.at(-1).state, "idle");
} else if (scenario === "media_inspection_scope") {
  ring();
  const previous = engine.accountStateFor(owner);
  const delivered = view.length;
  hass.callWS = async () => ({...state, endpoint_id: "another-account", can_attach_media: true,
    media_owner: "self", state: "in_call", sequence: state.sequence + 1, revision: state.revision + 1});
  await assert.rejects(engine.readAccountState(owner, {forMedia: true}), /does not match/);
  assert.equal(engine.accountStateFor(owner), previous);
  assert.equal(engine.accountStateFor({endpoint_id: "another-account"}), null);
  assert.equal(view.length, delivered);
  assert.equal(tracks.length, 0);
  assert.equal(contexts.length, 0);
} else if (scenario === "late_snapshot") {
  ring();
  const old = {...state};
  query = deferred(); const blocked = query;
  const pending = engine.readAccountState(owner);
  emit({state: "idle", can_answer: false, terminal_reason: "cancelled"});
  blocked.resolve(old);
  assert.equal((await pending).state, "idle");
  assert.equal(engine.accountStateFor(owner).state, "idle");
  assert.equal(engine.rememberAccountState({...old, sequence: 0, revision: 0}), false,
    "A retired occurrence cannot return from an unordered stale reply");
  assert.ok(view.at(-1).state === "idle");
} else if (scenario === "query_runtime_reset") {
  ring();
  const previous = {...state};
  query = deferred();
  const held = query;
  const pending = engine.readAccountState(owner);
  const outcome = pending.then(() => "accepted", () => "superseded");
  state = {...state, generation: 1, dial_id: 1, sequence: 1, revision: 1};
  connection.dispatchEvent(new Event("ready"));
  await turn();
  assert.equal(engine.accountStateFor(owner).generation, 1,
    "A new runtime initial projection may restart its generation counter");
  held.resolve({...previous, state: "in_call"});
  assert.equal(await outcome, "superseded");
  assert.equal(engine.accountStateFor(owner).generation, 1);
  assert.equal(engine.accountStateFor(owner).state, "ringing");
  assert.equal(contacts.size, 1);
  assert.equal(services.length, 0, "A connection reset does not invent a call outcome");
} else if (["stale_answer_generation", "stale_answer_dial"].includes(scenario)) {
  ring();
  const selected = {...state};
  emit(scenario === "stale_answer_generation" ? {generation: 6} : {dial_id: 13});
  await assert.rejects(engine.answerPhone(owner, selected), /no longer ringing/);
  assert.equal(services.length, 0);
  assert.equal(tracks.length, 0, "A stale view cannot start media for a successor occurrence");
  assert.equal(engine.accountStateFor(owner).state, "ringing");
} else if (["stale_decline_generation", "stale_decline_dial"].includes(scenario)) {
  ring();
  const selected = {...state};
  query = deferred();
  const held = query;
  const operation = engine.dashboardTerminate("decline", owner, selected);
  const outcome = assert.rejects(operation, /no longer ringing/);
  await turn();
  emit(scenario === "stale_decline_generation" ? {generation: 6} : {dial_id: 13});
  held.resolve(selected);
  await outcome;
  assert.equal(services.length, 0, "A delayed decline never targets the replacement occurrence");
  assert.equal(engine.accountStateFor(owner).generation, state.generation);
  assert.equal(engine.accountStateFor(owner).dial_id, state.dial_id);
  assert.equal(engine.accountStateFor(owner).state, "ringing");
} else if (["unknown_endpoint_id", "unknown_endpoint_device"].includes(scenario)) {
  ring();
  const previous = {...state};
  const old = subscriptions.filter(row => row.request.type === "voip_stack/subscribe_account_state");
  rejectStateSubscription = true;
  connection.dispatchEvent(new Event("ready"));
  await turn();
  const revoked = engine.accountStateFor(selector);
  assert.equal(revoked.kind, "closed");
  assert.equal(revoked.endpoint_id, owner.endpoint_id);
  assert.equal(revoked.device_id, owner.device_id);
  assert.equal(revoked.state, "unavailable");
  assert.equal(revoked.subscription_error, "unknown_endpoint");
  assert.equal(revoked.can_attach_media, false);
  assert.equal(revoked.can_control, false);
  assert.equal(engine.accountStateFor({endpoint_id: owner.endpoint_id}), revoked);
  assert.equal(engine.accountStateFor({device_id: owner.device_id}), revoked);
  assert.equal(view.at(-1), revoked);
  for (const row of old) row.callback({...previous, can_attach_media: true, media_owner: "self"});
  assert.equal(engine.accountStateFor(owner), revoked,
    "A retired stream cannot restore the removed account's media authority");
  assert.equal(engine.documentMediaAuthorized(previous.call_id, owner.endpoint_id), false);
  assert.equal(state.call_id, previous.call_id, "View revocation does not end a server Call");
  assert.equal(services.length, 0);
  assert.equal(tracks.length, 0);
} else if (scenario === "monitor_snapshot_order") {
  let store = engine.phoneStateSnapshot();
  const observed = [];
  const stop = engine.subscribePhoneStates((event, projection) => { observed.push(event); store = projection; });
  await turn();
  const first = subscriptions.find(row => row.request.type === "voip_stack/subscribe_phone_states");
  const before = {kind: "snapshot", revision: 1, phones: [{...owner, state: "idle", calls: []}]};
  const active = {kind: "delta", revision: 2, phones: [{...owner, state: "in_call",
    calls: [{id: "monitor-call", generation: 7, state: "confirmed"}]}]};
  first.callback(before);
  first.callback(active);
  const acceptedCount = observed.length;
  first.callback(before);
  first.callback({...before, revision: 2});
  assert.equal(observed.length, acceptedCount, "A stale full projection is never published to views");
  assert.equal(engine.phoneStateFor(owner.endpoint_id).calls[0].id, "monitor-call");
  assert.equal(store.phones.get(owner.endpoint_id).calls[0].id, "monitor-call");
  assert.equal(store, engine.phoneStateSnapshot(), "Views share the engine's accepted replica");
  assert.equal(store.phones.set, undefined, "The accepted phone membership has no public mutation operation");
  assert.throws(() => { store.phones.get(owner.endpoint_id).calls[0].id = "forged"; }, TypeError);
  connection.dispatchEvent(new Event("ready"));
  await turn();
  const second = subscriptions.filter(row => row.request.type === "voip_stack/subscribe_phone_states").at(-1);
  assert.notEqual(first, second);
  second.callback({...before, revision: 0});
  assert.equal(engine.phoneStateFor(owner.endpoint_id).state, "idle");
  first.callback({...active, revision: 99});
  assert.equal(engine.phoneStateFor(owner.endpoint_id).state, "idle");
  assert.equal(store.revision, 0, "A new subscription epoch may restart revisions");
  stop();
} else if (["alias_stream", "alias_query", "alias_media_query"].includes(scenario)) {
  ring();
  const previous = {...state};
  let pending = null;
  let held = null;
  if (scenario !== "alias_stream") {
    query = deferred();
    held = query;
    pending = engine.readAccountState({device_id: owner.device_id},
      {forMedia: scenario === "alias_media_query"});
  }
  emit({endpoint_id: "migrated-account", call_id: "replacement-call", generation: 1,
    dial_id: 1, sequence: 1, revision: 1});
  assert.equal(engine.accountStateFor({device_id: owner.device_id}).endpoint_id, "migrated-account",
    "A server-resolved device alias selects its latest accepted endpoint");
  if (held) {
    held.resolve({...previous, can_attach_media: true, media_owner: "self"});
    const result = await pending;
    if (scenario === "alias_media_query") {
      assert.equal(result, null, "The old alias response cannot authorize a media acquisition");
    } else {
      assert.equal(result.endpoint_id, "migrated-account");
    }
  }
  assert.equal(engine.accountStateFor({device_id: owner.device_id}).call_id, "replacement-call");
  assert.equal(view.at(-1).call_id, "replacement-call");
  assert.equal(tracks.length, 0);
  assert.equal(services.length, 0);
} else if (scenario === "storage_spoof") {
  sessionStorage.setItem("voip_stack_owned_softphone_calls", JSON.stringify({
    account: {call_id: "forged-call", generation: 77, microphone_muted: true},
  }));
  const fresh = new engine.constructor();
  assert.equal(fresh.hasLocalMedia("forged-call", "account"), false);
  assert.equal(fresh.accountStateFor(owner), null, "Storage cannot establish that a Call exists");
  assert.equal(fresh.tryRetainAuthorizedMedia("forged-call", "account"), false);
  assert.equal(fresh.hasLocalMediaForOtherEndpoint("other-account"), false,
    "A copied recovery hint cannot reserve another account's microphone");
  const projection = {...state, call_id: "real-call", generation: 8, state: "in_call"};
  fresh.rememberAccountState({...projection, media_owner: "other", can_attach_media: false});
  assert.equal(fresh.tryRetainAuthorizedMedia("real-call", "account"), false);
  assert.equal(fresh.documentMediaAuthorized("forged-call", "account"), false);
  fresh.rememberAccountState({...projection, media_owner: "available", can_attach_media: true});
  assert.equal(fresh.tryRetainAuthorizedMedia("real-call", "account"), true,
    "Only the exact server-authorized document can reserve recovery media");
  assert.equal(fresh.accountStateFor(owner).call_id, "real-call");
  fresh.releaseLocalMedia("real-call", "account");
  assert.equal(fresh.accountStateFor(owner).state, "in_call",
    "Disposing local resources cannot end the authoritative Call");
  assert.equal(services.length, 0);
  assert.equal(tracks.length, 0);
} else if (scenario === "request_sequence_lifecycle") {
  const first = engine.newDocumentRequestId();
  const currentDocument = engine.mediaClientId;
  assert.match(first, /^1:[^:]+$/);
  const navigation = {type: "reload"};
  Object.defineProperty(globalThis, "performance", {
    value: {getEntriesByType: () => [navigation]}, configurable: true,
  });
  delete globalThis.__voipStackMediaClientId;
  const reloaded = new engine.constructor();
  assert.equal(reloaded.mediaClientId, currentDocument);
  assert.match(reloaded.newDocumentRequestId(), /^2:[^:]+$/);
  navigation.type = "navigate";
  delete globalThis.__voipStackMediaClientId;
  const clone = new engine.constructor();
  assert.notEqual(clone.mediaClientId, currentDocument);
  assert.match(clone.newDocumentRequestId(), /^1:[^:]+$/);
  assert.equal(clone.accountStateFor(owner), null);
} else if (scenario === "query_absence") {
  ring();
  state = {...state, state: "idle", call_id: "", generation: 0, sequence: 0, revision: 0,
    can_answer: false};
  await engine._phoneCommands.run(owner, async () => {
    assert.equal(engine.accountStateFor(owner).call_id, "call");
    assert.equal((await engine.readPhoneState(owner)).state, "idle",
      "A fresh account query may observe that the previous Call no longer exists");
    assert.equal(engine.accountStateFor(owner).call_id, "");
    assert.equal(view.at(-1).state, "idle", "Every mounted view receives the same accepted query");
  });
  const absent = {...state};
  query = deferred(); const blocked = query;
  const pending = engine.readPhoneState(owner);
  ring({call_id: "successor", generation: 6, dial_id: 13});
  blocked.resolve(absent);
  assert.equal((await pending).call_id, "successor",
    "An absence read started before a new offer cannot clear the new offer");
  assert.equal(view.at(-1).call_id, "successor");
  assert.equal(engine.rememberAccountState({...absent, call_id: "call", sequence: 100}), false,
    "A different Call's terminal event cannot clear the current offer");
} else if (scenario === "coalesced_answer") {
  ring();
  const selected = {...state};
  await Promise.all([engine.answerPhone(owner, selected), engine.dashboardAnswer(owner, selected)]);
  assert.equal(services.filter(row => row.service === "answer").length, 1);
  assert.equal(tracks.length, 1, "Card and dashboard share one preparation");
  assert.equal(services[0].data.expected_generation, 5);
  assert.equal(services[0].data.dial_id, 12);
  assert.equal(services[0].data.media_client_id, engine.mediaClientId);
} else if (["originate_retirement_success", "originate_retirement_failure"].includes(scenario)) {
  const pending = [];
  const queryState = hass.callWS;
  hass.callWS = async request => {
    if (request.type !== "call_service") return queryState(request);
    assert.equal(request.service, "call");
    const completion = deferred();
    pending.push({request, ...completion});
    return completion.promise;
  };
  const reach = async (condition, message) => {
    for (let index = 0; index < 30 && !condition(); index++) await turn();
    assert.ok(condition(), message);
  };
  const first = engine.originatePhone(owner, "701");
  const firstOutcome = first.then(value => ({value}), error => ({error}));
  await reach(() => pending.length === 1, "The first originate reaches the HA transport");
  emit({state: "calling", call_id: "old-call", generation: 7, direction: "outgoing"});
  await engine.dashboardTerminate("hangup", owner, {...state});
  emit({state: "idle", call_id: "", generation: 7});

  const second = engine.originatePhone(owner, "701");
  await reach(() => pending.length === 2,
    "Retiring the command admits a new identical intention before the old response arrives");
  assert.notEqual(pending[0].request.service_data.request_id, pending[1].request.service_data.request_id);
  assert.match(pending[0].request.service_data.request_id, /^1:[^:]+$/);
  assert.match(pending[1].request.service_data.request_id, /^2:[^:]+$/);
  assert.equal(tracks.length, 2);
  assert.equal(tracks[0].stops, 1, "The retired preparation releases its exact capture");
  assert.equal(tracks[1].stops, 0, "The successor preparation remains live while its response is held");
  emit({state: "calling", call_id: "new-call", generation: 8, direction: "outgoing"});
  const successor = engine.accountStateFor(owner);
  if (scenario === "originate_retirement_failure") {
    pending[0].reject(new Error("Old originate failed"));
    assert.match((await firstOutcome).error.message, /Old originate failed/);
  } else {
    pending[0].resolve({response: {...state, call_id: "old-call", generation: 7}});
    assert.equal((await firstOutcome).value.superseded, true);
  }
  assert.equal(engine._phoneCommands.pendingCount, 1,
    "The predecessor's completion cannot retire the new command token");
  assert.equal(tracks[1].stops, 0, "The predecessor's completion cannot stop the successor capture");
  let duplicateSettled = false;
  const duplicate = engine.originatePhone(owner, "701");
  const duplicateOutcome = duplicate.then(value => {
    duplicateSettled = true;
    return {value};
  }, error => {
    duplicateSettled = true;
    return {error};
  });
  await turn();
  assert.equal(duplicateSettled, false,
    "The predecessor's finally cannot remove the successor's coalescing receipt");
  assert.equal(pending.length, 2, "A duplicate view command still joins the new intention");
  assert.equal(engine.accountStateFor(owner), successor);
  pending[1].resolve({response: {...state}});
  const result = await second;
  assert.equal((await duplicateOutcome).value, result);
  assert.equal(result.call_id, "new-call");
  assert.equal(result.generation, 8);
  assert.equal(engine._phoneCommands.pendingCount, 0);
  assert.equal(pending.length, 2);
  assert.ok(services.every(row => row.service === "hangup" && row.data.call_id === "old-call"));
  assert.equal(engine.accountStateFor(owner), successor);
} else if (scenario === "candidate_failure") {
  rejectAudio = true;
  ring();
  await assert.rejects(engine.answerPhone(owner, state), /microphone denied/);
  assert.deepEqual(services.map(row => row.service), ["decline"]);
  assert.deepEqual(services[0].data, {device_id: owner.device_id, call_id: "call",
    media_client_id: engine.mediaClientId, decline_reason: "media_incompatible", expected_generation: 5, dial_id: 12});
  assert.equal(engine.localMediaCallIdFor(owner.endpoint_id), "");
  assert.equal(contacts.size, 1, "Capture failure does not alter online presence");
  assert.equal(state.state, "ringing", "The failure only reports the failed document candidate");
} else if (scenario === "autoanswer_unmounted") {
  release();
  ring({auto_answer: true});
  await turn(); await turn();
  assert.equal(services.filter(row => row.service === "answer").length, 1);
  assert.equal(view.at(-1).state, "idle", "No card callback performs automatic answer");
  assert.equal(engine.accountStateFor(owner).state, "in_call");
  assert.equal(contacts.size, 1);
} else if (scenario === "percall_autoanswer") {
  release();
  engine.setCameraSendPreference(true);
  ring({answer_mode: "auto", auto_answer: false, video_camera_send_enabled: true});
  for (let index = 0; index < 8; index++) await turn();
  assert.equal(services.length, 1);
  assert.equal(services[0].service, "answer");
  assert.equal(services[0].data.call_id, "call");
  assert.equal(services[0].data.expected_generation, 5);
  assert.equal(services[0].data.dial_id, 12);
  assert.equal(services[0].data.send_video, true,
    "An ordinary automatic source offer keeps the client's camera preference");
  assert.equal(tracks.length, 1, "A duplex source offer prepares its microphone");
  assert.equal(state.auto_answer, false, "A per-call instruction never changes account policy");
  assert.equal(engine.accountStateFor(owner).state, "in_call");
  engine.releaseLocalMedia("call", owner.endpoint_id);
  await engine.close("percall_complete");
  emit({state: "idle", call_id: "", can_answer: false, answer_mode: ""});
  ring({call_id: "normal-incoming", generation: 6, dial_id: 13, answer_mode: ""});
  for (let index = 0; index < 8; index++) await turn();
  assert.equal(services.length, 1, "The next ordinary incoming call remains manual");
  assert.equal(engine.accountStateFor(owner).state, "ringing");
  await engine.answerPhone(owner, {...state});
  assert.equal(services.length, 2);
  assert.equal(services[1].service, "answer");
  assert.equal(services[1].data.call_id, "normal-incoming");
  assert.equal(state.auto_answer, false);
  engine.releaseLocalMedia("normal-incoming", owner.endpoint_id);
} else if (scenario === "percall_autoanswer_disarmed") {
  capture = deferred();
  ring({answer_mode: "auto", auto_answer: false});
  await turn();
  assert.equal(tracks.length, 1);
  emit({answer_mode: ""});
  capture.resolve();
  for (let index = 0; index < 8; index++) await turn();
  assert.equal(services.length, 0, "An instruction withdrawn during capture cannot answer");
  assert.equal(tracks[0].stops, 1);
  assert.equal(engine.localMediaCallIdFor(owner.endpoint_id), "");
  assert.equal(contacts.size, 1);
} else if (scenario === "paging_manual_reply") {
  engine.setCameraSendPreference(true);
  ring({answer_mode: "manual", announcement_id: "paging", audio_direction: "sendrecv",
    auto_answer: true, video_camera_send_enabled: true});
  await turn(); await turn();
  assert.equal(services.length, 0, "An account preference cannot answer an intercom page");
  assert.equal(tracks.length, 0, "The microphone stays off before Answer");
  await engine.answerPhone(owner, {...state});
  assert.equal(services.length, 1);
  assert.equal(services[0].service, "answer");
  assert.equal(services[0].data.send_video, false);
  assert.equal(tracks.length, 1);
  assert.equal(state.auto_answer, true);
} else if (scenario === "paging_no_capture") {
  release();
  ring({answer_mode: "auto", announcement_id: "paging", audio_direction: "recvonly",
    video_offered: true, video_camera_send_enabled: true, send_video: true});
  await turn(); await turn();
  assert.equal(services.filter(row => row.service === "answer").length, 1);
  assert.equal(tracks.length, 0, "Receive-only paging acquires neither microphone nor camera");
  assert.equal(services[0].data.send_video, false);
} else if (["late_capture", "autoanswer_disarmed"].includes(scenario)) {
  capture = deferred();
  ring({auto_answer: scenario === "autoanswer_disarmed"});
  const operation = scenario === "late_capture" ? engine.answerPhone(owner, {...state}) : null;
  await turn();
  assert.equal(tracks.length, 1);
  emit(scenario === "late_capture" ? {state: "idle", terminal_reason: "answered_elsewhere", can_answer: false} : {auto_answer: false});
  capture.resolve();
  if (operation) await assert.rejects(operation, /superseded/i);
  await turn(); await turn();
  assert.equal(services.length, 0, "A late preparation cannot answer or terminate the replacement");
  assert.equal(tracks[0].stops, 1);
  assert.equal(engine.localMediaCallIdFor(owner.endpoint_id), "");
  assert.equal(contacts.size, 1);
} else if (scenario === "autoanswer_next_dial") {
  release();
  capture = deferred();
  ring({auto_answer: true});
  await turn();
  assert.equal(tracks.length, 1);
  emit({dial_id: 13});
  capture.resolve();
  for (let index = 0; index < 8; index++) await turn();
  assert.equal(services.filter(row => row.service === "answer").length, 1);
  assert.equal(services[0].data.dial_id, 13,
    "Finishing an obsolete preparation admits the latest automatic offer exactly once");
  assert.equal(tracks.length, 2);
  assert.equal(tracks[0].stops, 1, "The predecessor capture is retired before the successor");
  assert.equal(engine.accountStateFor(owner).state, "in_call");
} else if (scenario === "optional_camera") {
  rejectVideo = true;
  // Camera intent belongs to this client; the retired account field cannot
  // authorize it or gate the required audio answer.
  engine.setCameraSendPreference(true);
  ring({video_offered: true, video_camera_send_enabled: true, send_video: false});
  await engine.answerPhone(owner, {...state});
  assert.equal(services.filter(row => row.service === "answer").length, 1);
  assert.equal(services[0].data.send_video, true,
    "The optional camera intent does not require capture before the audio answer");
  assert.equal(tracks.length, 1, "Only required audio is acquired before the answer");
  assert.equal(engine.accountStateFor(owner).state, "in_call");
} else throw new Error(`Unknown scenario ${scenario}`);
release();
engine.releaseLocalMedia("call", owner.endpoint_id);
await engine.close("test_complete");
windowEvents.dispatchEvent(new Event("pagehide"));
await turn();
assert.equal(contacts.size, 0);
assert.ok(tracks.every(track => track.stops === 1));
assert.ok(contexts.every(context => context.state === "closed"));
console.log(JSON.stringify({scenario, commands: services.map(row => row.service), tracks: tracks.length,
  contacts: contacts.size, errors}));
