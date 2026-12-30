// Exercise the real call owner, worker, media policy and RTC transport. Only the
// browser APIs, WebSocket server and clocks are controlled by this test.
import assert from "node:assert/strict";
import {installAudioWorkerPlatform, emitCapture, flushAudioWorker} from "./support/audio_worker_platform.mjs";

const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key)};
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
const timers = new Map();
let now = 1000, serial = 0;
globalThis.setTimeout = (callback, delay) => {
  timers.set(++serial, {callback, at: now + delay});
  return serial;
};
globalThis.clearTimeout = id => timers.delete(id);
Object.defineProperty(globalThis, "performance", {value: {now: () => now}});
Date.now = () => 1800000000000 + now;
async function advance(ms) {
  now += ms;
  for (const [id, timer] of timers) {
    if (timer.at > now) continue;
    timers.delete(id);
    timer.callback();
  }
  await flushAudioWorker();
}
async function until(predicate) {
  for (let turn = 0; turn < 200; turn++) {
    if (predicate()) return;
    await flushAudioWorker();
  }
  assert.ok(predicate(), "The expected transport event did not arrive");
}

const tracks = [], peers = [], sockets = [];
class AudioNode {
  constructor() {this.port = {postMessage() {}};}
  connect(next) {return next;}
  disconnect() {}
}
class AudioContext {
  constructor() {this.audioWorklet = {async addModule() {}}; this.state = "running"; this.destination = {};}
  createMediaStreamSource() {return new AudioNode();}
  createGain() {return Object.assign(new AudioNode(), {gain: {value: 1}});}
  async close() {this.state = "closed";}
}
globalThis.AudioWorkletNode = AudioNode;
globalThis.window = {AudioContext, location: {protocol: "https:", host: "ha.test"},
  addEventListener() {}, setTimeout, clearTimeout, setInterval, clearInterval};
Object.defineProperty(globalThis, "navigator", {value: {mediaDevices: {
  async getUserMedia() {
    const track = {enabled: true, stopped: false, stop() {this.stopped = true;}};
    tracks.push(track);
    return {getTracks: () => [track], getAudioTracks: () => [track]};
  },
}}});

let hello;
globalThis.WebSocket = class {
  static OPEN = 1;
  static CONNECTING = 0;
  constructor() {
    sockets.push(this);
    this.sent = [];
    this.pcm = [];
    this.bufferedAmount = 0;
    this.readyState = 0;
    queueMicrotask(() => {
      this.readyState = 1;
      this.onopen();
      this.receive(hello);
    });
  }
  receive(payload) {this.onmessage({data: payload instanceof ArrayBuffer ? payload : JSON.stringify(payload)});}
  send(data) {
    if (typeof data === "string") this.sent.push(JSON.parse(data));
    else this.pcm.push(Uint8Array.from(data));
  }
  close() {this.readyState = 3; this.onclose();}
};
class Peer {
  constructor(options) {
    peers.push(this);
    this.options = options;
    this.connectionState = "new";
    this.sent = [];
    this.times = [];
  }
  createDataChannel(label, options) {
    this.label = label;
    this.settings = options;
    return this.channel = {readyState: "connecting", bufferedAmount: 0,
      send: data => {this.sent.push(new Uint8Array(data)); this.times.push(now);},
      close() {this.readyState = "closed";}};
  }
  async createOffer() {return {type: "offer", sdp: "test-offer"};}
  async setLocalDescription() {
    this.onicecandidate({candidate: {candidate: "candidate:test", sdpMid: "0"}});
  }
  async setRemoteDescription(value) {
    this.answer = value;
    if (value.sdp === "invalid") throw Error("Rejected SDP");
  }
  connect() {
    this.connectionState = "connected";
    this.onconnectionstatechange();
  }
  open() {
    this.channel.readyState = "open";
    this.channel.onopen();
  }
  close() {this.connectionState = "closed";}
}
globalThis.RTCPeerConnection = Peer;
installAudioWorkerPlatform();
const {voipStackEngine: engine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");
const endpoint = "desk", device = "desk-device";
const errors = [];
engine.addEventListener("error", event => errors.push(event.detail));
let state, version = 0;
engine._hass = {async callWS(request) {
  if (request.type === "auth/sign_path") return {path: request.path};
  assert.equal(request.type, "voip_stack/account_state");
  return {...state};
}};
const rtc = {iceServers: [{urls: "stun:example.invalid"}]};
async function attach(overrides = {}, initial = "in_call") {
  ++version;
  const call = "voice-" + version;
  state = {endpoint_id: endpoint, call_id: call, device_id: device, state: initial, generation: version,
    can_control: true, can_attach_media: true, media_owner: "self", owns_media: true, sequence: version, revision: version};
  hello = {tx_format: "48000:s16le:1:20", rx_format: "48000:s16le:1:20",
    call_id: call, audio_direction: "sendrecv", media_transport: "websocket", rtc, ...overrides};
  engine.rememberAccountState(state);
  engine.retainLocalMedia(call, endpoint, version);
  await engine.resumeSession({endpoint_id: endpoint, device_id: device}, device, state);
  await flushAudioWorker();
  assert.equal(engine._audioSession.ready, true);
  return sockets.at(-1);
}
async function close() {
  engine.releaseLocalMedia(state.call_id, endpoint);
  await engine.close("complete");
  await flushAudioWorker();
  assert.ok(tracks.every(track => track.stopped));
  assert.ok(peers.every(peer => peer.connectionState === "closed"));
}
const frame = (...values) => {
  const data = new Uint8Array(960 * values.length);
  for (const [index, value] of values.entries()) data.fill(value, index * 960, (index + 1) * 960);
  return data.buffer;
};
const packet = (seq, value) => {
  const data = new Uint8Array(964);
  new DataView(data.buffer).setUint32(0, seq);
  data.fill(value, 4);
  return data.buffer;
};
const capture = async (...values) => {
  emitCapture(engine._audioSession.captureNode, frame(...values));
  await flushAudioWorker();
};
function playback() {
  return engine._audioSession.playbackNode.messages.map(({buffer, byteOffset}) => {
    const pcm = new Uint8Array(buffer, byteOffset);
    return Array.from({length: pcm.length / 960}, (_, index) => {
      const part = pcm.subarray(index * 960, (index + 1) * 960);
      assert.ok(part.every(sample => sample === part[0]));
      return part[0];
    });
  });
}
async function negotiate(socket) {
  await until(() => socket.sent.some(row => row.type === "rtc_offer"));
  const peer = peers.at(-1);
  assert.deepEqual(peer.options, rtc);
  assert.equal(peer.label, "voip-pcm-v1");
  assert.deepEqual(peer.settings, {ordered: false, maxRetransmits: 0});
  assert.equal(peer.channel.binaryType, "arraybuffer");
  assert.deepEqual(socket.sent.filter(row => row.type.startsWith("rtc_")), [
    {type: "rtc_offer", sdp: "test-offer"},
    {type: "rtc_candidate", candidate: "candidate:test", sdpMid: "0", sdpMLineIndex: 0},
  ]);
  socket.receive({type: "rtc_answer", sdp: "answer"});
  await flushAudioWorker();
  assert.deepEqual(peer.answer, {type: "answer", sdp: "answer"});
  peer.connect();
  await flushAudioWorker();
  assert.ok(!socket.sent.some(row => row.type === "rtc_ready"));
  peer.open();
  peer.onconnectionstatechange();
  await flushAudioWorker();
  assert.equal(socket.sent.filter(row => row.type === "rtc_ready").length, 1);
  return peer;
}
async function active(overrides) {
  const socket = await attach(overrides);
  const peer = await negotiate(socket);
  socket.receive({type: "rtc_active"});
  await flushAudioWorker();
  return {peer, socket};
}

for (const options of [{rtc: null}, {media_transport: "local_websocket"}, {audio_direction: "recvonly"},
  {audio_direction: "sendonly"}, {tx_format: "16000:s16le:1:20"}, {rx_format: "48000:s16le:2:10"},
  {tx_format: "48000:s16le:1:30"}, {call_id: "stale"}]) {
  const socket = await attach(options);
  assert.equal(peers.length, 0);
  assert.ok(!socket.sent.some(row => row.type.startsWith("rtc_")));
  await close();
}
globalThis.RTCPeerConnection = undefined;
await attach();
assert.equal(peers.length, 0);
await close();
globalThis.RTCPeerConnection = Peer;

{
  const socket = await attach({}, "remote_ringing");
  assert.equal(peers.length, 0);
  const track = tracks.at(-1), graph = engine._audioSession.audioContext;
  await capture(11, 12);
  assert.equal(socket.pcm.length, 1);
  state = {...state, state: "in_call", revision: state.revision + 1};
  engine._onAccountState(state);
  const peer = await negotiate(socket);
  await capture(13, 14);
  assert.equal(socket.pcm.length, 2, "WebSocket stays live through the readiness exchange");
  assert.equal(peer.sent.length, 0);
  peer.channel.onmessage({data: packet(0, 40)});
  assert.deepEqual(playback(), []);
  socket.receive({type: "rtc_active"});
  socket.receive(new Uint8Array([1, 23]).buffer);
  await flushAudioWorker();
  await capture(21, 22);
  assert.equal(peer.sent.length, 1);
  await advance(10);
  assert.deepEqual(peer.times, [1000, 1010]);
  assert.deepEqual(peer.sent.map(bytes => new DataView(bytes.buffer).getUint32(0)), [0, 1]);
  assert.ok(peer.sent[0].subarray(4).every(v => v === 21) && peer.sent[1].subarray(4).every(v => v === 22));
  assert.equal(socket.pcm.length, 2, "Exactly one upload path remains");
  for (const [sequence, value] of [[0, 41], [2, 43], [1, 42], [2, 43], [10, 51], [11, 52]]) {
    peer.channel.onmessage({data: packet(sequence, value)});
  }
  await flushAudioWorker();
  assert.deepEqual(playback(), [[41, 0], [43, 0], [0, 0], [51, 52]]);
  engine._ws._worker.driver.emitStats();
  await flushAudioWorker();
  assert.equal(engine.stats.sent, 4, "Two WebSocket frames and two RTC datagrams were sent");
  assert.equal(engine.stats.received, 4, "Concealment, stale packets and duplicates are not network input");
  assert.ok(engine.setMicrophoneMuted(true, state));
  await advance(10);
  await capture(25, 26);
  await advance(10);
  assert.equal(track.enabled, false);
  assert.ok(peer.sent.slice(2).every(bytes => bytes.subarray(4).every(v => v === 0)));
  assert.equal(engine._audioSession.audioContext, graph);
  assert.equal(tracks.at(-1), track);
  assert.ok(engine.sendDtmf("3", state));
  await flushAudioWorker();
  assert.equal(socket.sent.at(-1).type, "dtmf", "Control traffic stays on the authenticated socket");
  socket.receive({type: "rtc_fallback"});
  await flushAudioWorker();
  assert.equal(peer.connectionState, "closed");
  assert.ok(!socket.sent.some(row => row.type === "rtc_fallback"), "Do not echo remote fallback");
  socket.receive({type: "rtc_active"});
  await capture(29, 30);
  assert.equal(socket.pcm.length, 3);
  assert.ok(socket.pcm.at(-1).subarray(1).every(v => v === 0));
  assert.equal(engine._audioSession.audioContext, graph);
  await close();
}

{
  const {peer, socket} = await active({tx_format: "48000:s16le:1:10", rx_format: "48000:s16le:1:10"});
  peer.channel.onmessage({data: packet(1, 51)});
  await flushAudioWorker();
  assert.deepEqual(playback(), [[0], [51]]);
  await capture(62);
  assert.equal(peer.sent.length, 1);
  peer.channel.onclose();
  await capture(63);
  assert.equal(socket.pcm.at(-1)[1], 63);
  assert.equal(socket.sent.filter(row => row.type === "rtc_fallback").length, 1);
  await close();
}

{
  // WebViews may expose ICE state without the aggregate connectionState.
  const socket = await attach({tx_format: "48000:s16le:1:10"});
  await until(() => socket.sent.some(row => row.type === "rtc_offer"));
  const peer = peers.at(-1);
  delete peer.connectionState;
  peer.open();
  peer.iceConnectionState = "completed";
  peer.oniceconnectionstatechange();
  socket.receive({type: "rtc_answer", sdp: "answer"});
  await flushAudioWorker();
  assert.equal(socket.sent.at(-1).type, "rtc_ready");
  socket.receive({type: "rtc_active"});
  await flushAudioWorker();
  const rtcState = engine._ws._worker.driver.graph.rtc;
  rtcState.rx = rtcState.tx = 0xffffffff;
  for (const [seq, value] of [[0xffffffff, 7], [0, 8], [0xffffffff, 9]]) {
    peer.channel.onmessage({data: packet(seq, value)});
  }
  await capture(1);
  await advance(10);
  await capture(2);
  assert.deepEqual(peer.sent.map(bytes => new DataView(bytes.buffer).getUint32(0)), [0xffffffff, 0]);
  assert.deepEqual(playback(), [[7, 8]]);
  peer.iceConnectionState = "failed";
  peer.oniceconnectionstatechange();
  await flushAudioWorker();
  assert.equal(socket.sent.at(-1).type, "rtc_fallback");
  await close();
}

{
  const {peer} = await active();
  await capture(11, 12);
  engine.setMicrophoneMuted(true, state);
  engine.setMicrophoneMuted(false, state);
  await advance(10);
  assert.ok(peer.sent[1].subarray(4).every(v => v === 0), "Pending speech cannot survive a mute");
  const lateError = peer.channel.onerror;
  const lateFrame = peer.channel.onmessage;
  await close();
  const replacement = await active();
  lateError();
  lateFrame({data: packet(0, 33)});
  await capture(31, 32);
  assert.deepEqual(playback(), []);
  assert.equal(replacement.peer.sent.length, 1);
  assert.ok(!replacement.socket.sent.some(row => row.type === "rtc_fallback"));
  await close();
}

{
  // A busy renderer delivers the second 10 ms slice 8 ms late. Catch up
  // without bursts or accumulating enough delay to abandon a healthy channel.
  const {peer, socket} = await active({});
  const start = now;
  for (let i = 0; i < 40; i++) {
    await capture(1, 2);
    await advance(18);
    await advance(2);
    await capture(3, 4);
    await advance(4);
    await advance(6);
    await advance(10);
  }
  assert.equal(peer.times.length, 160);
  assert.equal(peer.times.at(-1), start + 1590);
  assert.ok(peer.times.slice(1).every((time, i) => time - peer.times[i] >= 6));
  assert.ok(!socket.sent.some(row => row.type === "rtc_fallback"));
  await close();
}

for (const reason of ["timeout", "rejected", "held", "direction", "malformed", "congested", "stale", "blocked"]) {
  const socket = await attach();
  await until(() => socket.sent.some(row => row.type === "rtc_offer"));
  const peer = peers.at(-1);
  if (reason === "timeout") await advance(8000);
  else if (reason === "rejected") socket.receive({type: "rtc_answer", sdp: "invalid"});
  else {
    await negotiate(socket);
    socket.receive({type: "rtc_active"});
    await flushAudioWorker();
    if (reason === "held") engine._onAccountState({...state, state: "held", revision: state.revision + 1});
    if (reason === "direction") socket.receive({audio_direction: "recvonly"});
    if (reason === "malformed") peer.channel.onmessage({data: new ArrayBuffer(17)});
    if (reason === "congested") {
      peer.channel.bufferedAmount = 964 * 12;
      await capture(5, 6);
    }
    if (reason === "stale") {
      await capture(7, 8);
      await advance(150);
      assert.equal(peer.sent.length, 1, "The late second half cannot be sent in a burst");
    }
    if (reason === "blocked") {
      for (let i = 0; i < 8; i++) await capture(9, 10);
      assert.equal(peer.sent.length, 1, "Unacknowledged packets are bounded even without a timer turn");
    }
  }
  await flushAudioWorker();
  assert.equal(peer.connectionState, "closed", reason);
  assert.equal(socket.sent.filter(row => row.type === "rtc_fallback").length, 1, reason);
  assert.equal(socket.readyState, 1);
  const total = peers.length;
  engine._syncRtcAudio();
  await flushAudioWorker();
  assert.equal(peers.length, total, "Only one attempt per authenticated socket");
  await close();
}
assert.deepEqual(errors, []);

// Saving bandwidth is an explicit choice on this browser. The Opus offer
// must never create a second PCM transport or own a second microphone.
globalThis.RTCRtpReceiver = {getCapabilities: () => ({codecs: [
  {mimeType: "audio/PCMU", clockRate: 8000}, {mimeType: "audio/opus", clockRate: 48000},
]})};
const clocks = [];
globalThis.Audio = class {
  constructor() {clocks.push(this);}
  async play() {assert.equal(this.muted, true);}
  pause() {this.paused = true;}
};
globalThis.MediaStream = class {constructor(tracks) {this.tracks = tracks;}};
class VoicePeer extends Peer {
  addTransceiver(kind, options) {
    assert.equal(kind, "audio");
    assert.deepEqual(options, {direction: "sendrecv"});
    this.replaced = [];
    return {setCodecPreferences: codecs => {this.codecs = codecs;}, currentDirection: "sendrecv",
      sender: {replaceTrack: async track => this.replaced.push(track)}};
  }
  async setRemoteDescription(value) {
    await super.setRemoteDescription(value);
    this.remote = {kind: "audio", stop() {this.stopped = true;}};
    this.ontrack({track: this.remote});
  }
  async getStats() {
    return [{type: "inbound-rtp", packetsReceived: 45}, {type: "outbound-rtp", packetsSent: 52}];
  }
}
globalThis.RTCPeerConnection = VoicePeer;
engine.setAudioCodec("opus");
assert.equal(engine.mediaDeviceState.audio_codec, "opus");
{
  const socket = await attach();
  await until(() => socket.sent.some(row => row.type === "rtc_offer"));
  const peer = peers.at(-1), track = tracks.at(-1);
  assert.deepEqual(peer.codecs, [{mimeType: "audio/opus", clockRate: 48000}]);
  assert.equal(peer.channel, undefined);
  socket.receive({type: "rtc_answer", sdp: "accepted"});
  peer.connect();
  await flushAudioWorker();
  assert.equal(socket.sent.at(-1).type, "rtc_ready");
  await capture(51, 52);
  assert.equal(socket.pcm.length, 1);
  assert.deepEqual(peer.replaced, []);
  socket.receive({type: "rtc_active"});
  await capture(61, 62);
  assert.equal(socket.pcm.length, 1, "The track is the only microphone upload");
  assert.deepEqual(peer.replaced, [track]);
  assert.ok(engine.setMicrophoneMuted(true, state));
  assert.equal(peer.replaced[0].enabled, false);
  assert.equal(engine.stats.sent, 53);
  assert.equal(engine.stats.received, 45);
  await engine.setMediaDevice("audioinput", "headset");
  const headset = tracks.at(-1);
  assert.equal(track.stopped, true);
  assert.equal(headset.enabled, false);
  assert.deepEqual(peer.replaced, [track, headset]);
  engine.setMicrophoneMuted(false, state);
  assert.equal(headset.enabled, true);
  peer.remote.onended();
  await capture(71, 72);
  assert.equal(socket.sent.at(-1).type, "rtc_fallback");
  assert.equal(socket.pcm.at(-1)[1], 71);
  assert.equal(headset.stopped, false);
  assert.equal(peer.remote.stopped, true);
  assert.equal(clocks.at(-1).srcObject, null);
  assert.equal(clocks.at(-1).paused, true);
  await close();
}
{
  globalThis.RTCRtpReceiver.getCapabilities = () => ({codecs: []});
  const socket = await attach();
  await until(() => peers.at(-1).connectionState === "closed");
  await capture(73, 74);
  assert.ok(!socket.sent.some(row => row.type.startsWith("rtc_")));
  assert.equal(socket.pcm.at(-1)[1], 73);
  await close();
}
assert.deepEqual(errors, []);
