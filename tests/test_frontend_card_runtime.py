#!/usr/bin/env python3
"""Runtime anti-regressions for SIP account card signaling state."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.js_runtime


ROOT = Path(__file__).resolve().parents[1]
CARD = (
    ROOT
    / "custom_components"
    / "voip_stack"
    / "frontend"
    / "voip-stack-card.js"
)
CARD_MODEL = CARD.with_name("voip-stack-card-model.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_card_runtime_follows_authoritative_sip_state_and_call_identity() -> None:
    """Exercise the real card class instead of matching source-code strings."""

    script = rf"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";

const cardModel = await import(pathToFileURL({json.dumps(str(CARD_MODEL))}));
const phonebook = await import(pathToFileURL({json.dumps(str(CARD.with_name("voip-stack-phonebook.js")))}));
const entityIds = await import(pathToFileURL({json.dumps(str(CARD.with_name("voip-stack-entity-ids.js")))}));

let source = fs.readFileSync({json.dumps(str(CARD))}, "utf8");
source = source
  .replace(/import\(`\.\/voip-stack-entity-ids\.js[^`]+`\)/, "Promise.resolve(globalThis.__entityIds)")
  .replace(
    /import\(`\.\/voip-stack-i18n\.js[^`]+`\)/,
    "Promise.resolve(globalThis.__i18n)",
  )
  .replace(/import\(`\.\/voip-phonebook-card\.js[^`]+`\)/, "Promise.resolve(globalThis.__phonebook)")
  .replace(/await import\(`\.\/voip-stack-card-editor\.js[^;]+;/, "")
  .replace(
    /import\(`\.\/voip-stack-card-view\.js[^`]+`\)/,
    "Promise.resolve(globalThis.__cardView)",
  )
  .replace(
    /import\(`\.\/voip-stack-engine\.js[^`]+`\)/,
    "Promise.resolve(globalThis.__engine)",
  )
  .replace(
    /import\(`\.\/voip-stack-card-model\.js[^`]+`\)/,
    "Promise.resolve(globalThis.__cardModel)",
  )
  .replace(/await import[^;]*voip-stack-dashboard-card[^;]*;/, "")
  .replace("class VoipStackCard extends HTMLElement", "export class VoipStackCard extends HTMLElement");

const serviceCalls = [];
const engineEvents = [];
const destinationPhones = new Map();
const destinationListeners = new Set();
let cameraPermissionChecks = 0;
let audioPermissionChecks = 0;
const engine = {{
  configure() {{}},
  registerAccountView() {{}},
  unregisterAccountView() {{}},
  requestAnswerFromUrl() {{}},
  _maybeAutoAnswer() {{}},
  phoneStateFor(endpointId, deviceId) {{
    return destinationPhones.get(endpointId) || [...destinationPhones.values()].find(phone => phone.device_id === deviceId) || null;
  }},
  subscribePhoneStates(listener) {{ destinationListeners.add(listener); return () => destinationListeners.delete(listener); }},
  subscribeAccountState() {{ return () => {{}}; }},
  subscribeCallEvents() {{ return () => {{}}; }},

  async terminateAccountCall(service, scope) {{
    const {{ endpoint_id, ...data }} = scope;
    serviceCalls.push(["voip_stack", service, data]);
    this.releaseLocalMedia(scope.call_id, endpoint_id);
    if (this.endpointId === endpoint_id && this.callId === scope.call_id) {{
      await this.close("terminal_control");
    }}
  }},
  active: false,
  callId: "",
  deviceId: "",
  endpointId: "default",
  _callGeneration: 0,
  _connectGeneration: 0,
  _ws: null,
  accountCallId: "",
  localMediaResources: new Map(),
  mediaIntent: null,
  coalesceAccountAnswer(_endpoint, _call, answer) {{ return answer(); }},
  mediaCleanupPending: false,
  videoVisible: false,
  videoCameraEnabled: false,
  addEventListener() {{}},
  removeEventListener() {{}},
  claimAccountController(card) {{ return !!card?.isConnected; }},
  activateAccountController(card) {{ return !!card?.isConnected; }},
  releaseAccountController() {{}},
  claimVideoCanvas() {{ return false; }},
  releaseVideoCanvas() {{ return false; }},
  clearRingtoneRequest() {{}},
  setRingtoneRequest() {{}},
  unlockRingtone() {{}},
  statsText() {{ return ""; }},
  canMuteMicrophone() {{ return false; }},
  async close(reason) {{
    engineEvents.push(["close", reason, this.callId]);
    this.active = false;
    this.callId = "";
  }},
  suspendVideoForHangup(callId, endpointId = "default") {{
    engineEvents.push(["video-suspend", callId, endpointId]);
    this.videoVisible = false;
    return Promise.resolve();
  }},
  async reconcileSession() {{}},
  async resumeSession() {{ return true; }},
  async prepareVideoCameraPermission() {{ cameraPermissionChecks++; return false; }},
  async prepareAudioCall() {{ audioPermissionChecks++; return true; }},
  // Mirrors the engine's page-wide cache. A pending promise in autoAnswerMedia
  // stands for a permission prompt that is still open.
  autoAnswerMedia: {{ audio: {{ ready: true }}, video: {{ ready: true }} }},
  autoAnswerMediaChecks: [],
  autoAnswerMediaSettled: new Map(),
  async checkAutoAnswerMedia(kind) {{
    this.autoAnswerMediaChecks.push(kind);
    if (this.autoAnswerMediaSettled.has(kind)) return this.autoAnswerMediaSettled.get(kind);
    const result = await this.autoAnswerMedia[kind];
    this.autoAnswerMediaSettled.set(kind, result);
    return result;
  }},
  autoAnswerMediaResult(kind) {{ return this.autoAnswerMediaSettled.get(kind) || null; }},
  recordAutoAnswerMedia(kind, ready) {{
    this.autoAnswerMediaSettled.set(kind, {{ ready }});
  }},
  async startAccountCall() {{ throw new Error("not configured"); }},
}};


// View rendering uses the real shared command/store implementations. Browser
// capture and transport remain shared collaborators controlled by this fixture;
// the independent document-runtime suite exercises them with real graph owners.
globalThis.window = {{addEventListener() {{}}, setTimeout, clearTimeout, setInterval, clearInterval}};
globalThis.localStorage = {{getItem() {{return null;}}}};
globalThis.sessionStorage = {{getItem() {{return null;}}, setItem() {{}}, removeItem() {{}}}};
globalThis.CustomEvent ||= class extends Event {{constructor(type, options = {{}}) {{super(type);this.detail=options.detail;}}}};
const {{voipStackEngine: documentRuntime}} = await import(pathToFileURL({json.dumps(str(CARD.with_name("voip-stack-engine.js")))}));
const runtimeMethods = Object.getPrototypeOf(documentRuntime);
let activityDelivery;
documentRuntime.configure({{connection: {{async subscribeMessage(callback, request) {{
  if (request.type === "voip_stack/subscribe_phone_states") activityDelivery = callback;
  return () => {{}};
}}}}}});
const releaseActivityMonitor = documentRuntime.subscribePhoneStates(() => {{}});
await new Promise(resolve => setImmediate(resolve));
engine.phoneStateSnapshot = () => documentRuntime.phoneStateSnapshot();
let activityRevision = 0;
function publishActivity(activity) {{
  activityDelivery({{kind: activityRevision ? "delta" : "snapshot",
    revision: ++activityRevision, phones: [], removed: [], activity}});
}}
Object.assign(engine, {{
  _mediaDevices: documentRuntime._mediaDevices,
  _ringtoneRequests: new Map(),
  _snapshotStore: new documentRuntime._snapshotStore.constructor(),
  _mediaInspectionReceipts: new WeakSet(),
  _accountScopeSubscriptions: new Map(), _failedMediaAttempts: new Set(), _mediaResumeHints: new Map(), _documentRequestSequence: 0,
  _accountSubscribers: new Set(), _accountSubscriberSelectors: new Map(),
  _documentContacts: {{size:0,associated:()=>false}}, _pendingCallMedia: null,
  dispatchEvent() {{return true;}},
  async retainBrowserTerminal() {{}}, _emit() {{}}, _forceIdle() {{this.active=false;}},
  // This card fixture observes the command boundary. Real descriptor/READY
  // acquisition and late release are exercised by document-runtime scenarios.
  async _discardPreparedAudio() {{}},
  _preparePendingCallMedia() {{return {{sent:false,committed:false,
    async wait() {{}}, async finish() {{}}}};}},
}});
for (const [internal, publicName] of [["_mediaIntent","mediaIntent"],["_localMediaResources","localMediaResources"],
  ["_endpointId","endpointId"],["_callId","callId"]]) {{
  Object.defineProperty(engine, internal, {{get(){{return this[publicName];}},set(value){{this[publicName]=value;}}}});
}}
for (const name of ["rememberAccountState", "accountStateFor", "readAccountState", "readPhoneState",
  "_publishAccountSnapshot", "_adoptAccountReplacement", "_syncUnmountedAccountState", "_mediaAttachState",
  "_syncProgress", "_resetProgress", "_cancelProgress", "_playProgressTone", "_stopProgressTone", "_ensureRingtoneContext",
  "_mediaIdentity", "_mediaAttemptKey", "_retireMediaAttempt", "newDocumentRequestId",
  "retainLocalMedia", "releaseLocalMedia", "hasLocalMedia", "localMediaCallIdFor",
  "tryRetainAuthorizedMedia", "documentMediaAuthorized", "hasLocalMediaForOtherEndpoint", "canSendDtmf",
  "tryAcquireMediaIntent", "releaseMediaIntent", "_persistMediaResumeHints",
  "_syncControlHealthMonitor", "_releaseUnusedAccountScopes", "_ensureBusSubscriptions",
  "originatePhone", "answerPhone", "_dashboardIsBrowser", "cameraSendPreference", "setCameraSendPreference",
  "_browserPhoneInfo", "dashboardSyncOwner", "syncDocumentMedia", "_releaseTerminalMedia",
  "coalesceAccountAnswer"]) engine[name] = runtimeMethods[name];
engine._phoneCommands = runtimeMethods._createPhoneCommands.call(engine);
engine._phoneCommands.startPrepared = (...args) => engine.startAccountCall(...args);
const cards = [];
const sharedHass = {{
  config:{{location_name:"Office HA"}}, user:{{is_admin:true}}, states:{{}}, connection:{{}},
  async callService(...args){{serviceCalls.push(args);}},
  async callWS(request){{
    const card = [...cards].reverse().find(item =>
      request.endpoint_id && item._getAccountEndpointId() === request.endpoint_id ||
      request.device_id && item._getConfigDeviceId() === request.device_id ||
      request.endpoint_id === "default" && !item._getAccountEndpointId());
    const snapshot = card?._accountSnapshot || engine.accountStateFor(request) || {{}};
    return {{state:"idle", ...snapshot, endpoint_id:request.endpoint_id || snapshot.endpoint_id || "default",
      device_id:request.device_id || snapshot.device_id || "account-default-device"}};
  }},
}};
const defaultCallWS = sharedHass.callWS;
engine._hass = sharedHass;

class FakeClassList {{
  constructor() {{ this.values = new Set(); }}
  add(...names) {{ for (const name of names) this.values.add(name); }}
  toggle(name, wanted) {{
    if (wanted) this.values.add(name);
    else this.values.delete(name);
    return !!wanted;
  }}
}}
class FakeElement {{
  constructor() {{
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.className = "";
    this.classList = new FakeClassList();
    const properties = new Map();
    this.style = {{ display: "", setProperty(name, value) {{ properties.set(name, String(value)); }},
      getPropertyValue(name) {{ return properties.get(name) || ""; }} }};
    this.attributes = new Map();
    this.dataset = {{}};
  }}
  setAttribute(name, value) {{ this.attributes.set(name, String(value)); }}
  replaceChildren(...children) {{
    for (const child of this.children || []) {{
      if (!children.includes(child)) {{
        child.parentNode = null;
        child.disconnectedCallback?.();
      }}
    }}
    this.children = children;
    for (const child of children) {{
      if (child.parentNode !== this) {{
        child.parentNode = this;
        child.connectedCallback?.();
      }}
    }}
  }}
  appendChild(child) {{ (this.children ||= []).push(child); child.parentNode = this; return child; }}
  addEventListener() {{}}
  focus() {{}}
}}
class FakeHTMLElement extends EventTarget {{
  constructor() {{
    super();
    this.isConnected = true;
    this.shadowRoot = null;
  }}
  attachShadow() {{
    this.shadowRoot = {{ querySelector() {{ return null; }} }};
    return this.shadowRoot;
  }}
}}
class FakeResizeObserver {{ observe() {{}} disconnect() {{}} }}

const storage = new Map();
const registry = new Map();
let microphonePermissionState = "prompt";
let microphonePermissionError = null;
let microphonePermissionRequests = 0;
const context = vm.createContext({{
  __engine: {{ voipStackEngine: engine }},
  __i18n: {{ voipStackTranslate: (_hass, value) => String(value ?? "") }},
  __cardModel: cardModel,
  __phonebook: phonebook,
  __entityIds: entityIds,
  __cardView: {{
    buildMainCardSkeleton() {{}},
    buildUnconfiguredCardSkeleton() {{}},
  }},
  EventTarget,
  Event,
  CustomEvent: class CustomEvent extends Event {{
    constructor(type, init) {{ super(type); this.detail = init?.detail; }}
  }},
  HTMLElement: FakeHTMLElement,
  ResizeObserver: FakeResizeObserver,
  WheelEvent: {{ DOM_DELTA_LINE: 1, DOM_DELTA_PAGE: 2 }},
  customElements: {{
    get(name) {{ return registry.get(name); }},
    define(name, value) {{ registry.set(name, value); }},
  }},
  document: {{ createElement() {{ return new FakeElement(); }} }},
  localStorage: {{
    getItem(key) {{ return storage.get(key) || null; }},
    setItem(key, value) {{ storage.set(key, String(value)); }},
    removeItem(key) {{ storage.delete(key); }},
  }},
  sessionStorage: {{ getItem() {{ return null; }}, setItem() {{}}, removeItem() {{}} }},
  navigator: {{
    permissions: {{
      async query() {{ return {{ state: microphonePermissionState }}; }},
    }},
    mediaDevices: {{
      async getUserMedia() {{
        microphonePermissionRequests++;
        if (microphonePermissionError) throw microphonePermissionError;
        const track = {{ stop() {{}} }};
        return {{
          getAudioTracks() {{ return [track]; }},
          getTracks() {{ return [track]; }},
        }};
      }},
    }},
  }},
  console,
  URL,
  encodeURIComponent,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  requestAnimationFrame(callback) {{ callback(); }},
  window: {{
    customCards: [],
    innerHeight: 800,
    addEventListener() {{}},
    removeEventListener() {{}},
    location: {{ href: "https://ha.example/", protocol: "https:", host: "ha.example" }},
    scrollBy() {{}},
  }},
}});
const module = new vm.SourceTextModule(source, {{ context }});
await module.link(() => {{ throw new Error("unexpected import"); }});
await module.evaluate();
const Card = module.namespace.VoipStackCard;

// A stale legacy endpoint sensor must not hide a phone discovered by state.
const stateOnly = new Card();
stateOnly.config = {{ mode: "esp_mirror", device_id: "state-phone" }};
stateOnly._availableDevices = [{{ device_id: "state-phone", entities: {{
  voip_state: "sensor.phone_state", voip_endpoint: "sensor.old_endpoint",
}} }}];
stateOnly._hass = {{ states: {{
  "sensor.phone_state": {{ state: "idle" }},
  "sensor.old_endpoint": {{ state: "unavailable" }},
}} }};
assert.equal(stateOnly._isEspUnavailable(), false);
stateOnly._hass.states["sensor.phone_state"].state = "unavailable";
stateOnly._hass.states["sensor.old_endpoint"].state = "legacy route";
assert.equal(stateOnly._isEspUnavailable(), true);
stateOnly._hass.states["sensor.phone_state"].state = "idle";
delete stateOnly._hass.states["sensor.old_endpoint"];
assert.equal(stateOnly._isEspUnavailable(), false);

// The compact card alone observes authoritative phone state. A roster can
// retain an enabled ESP while list_devices omits it and the monitor is offline.
const offlineEntry = {{id:"ws3-route",name:"WS3 LCD",enabled:true,
  metadata:{{endpoint_id:"esphome:ws3",device_id:"ws3",endpoint_kind:"esphome",
    call_policy:{{unavailable:{{action:"voicemail"}}}}}}}};
const logicalBrowser = {{id:"browser-route",name:"Browser without open card",enabled:true,
  metadata:{{endpoint_id:"browser:logical",device_id:"logical",endpoint_kind:"browser",local_ha:true}}}};
const staticContact = {{id:"external-route",name:"Static contact",enabled:true,metadata:{{}}}};
destinationPhones.set("esphome:ws3",{{endpoint_id:"esphome:ws3",device_id:"ws3",availability:"offline",state:"unavailable"}});
destinationPhones.set("browser:logical",{{endpoint_id:"browser:logical",device_id:"logical",availability:"available",state:"idle",connected_documents:1}});
function destinationCard() {{
  const card=new Card();card.config={{mode:"sip_account",device_id:"owner"}};
  card._accountSnapshot={{endpoint_id:"browser:owner"}};
  card._rosterEntries=[offlineEntry,logicalBrowser,staticContact];card._availableDevices=[];
  card._accountDestination="WS3 LCD";
  card._testSelect=new FakeElement();
  card._render=()=>card._renderAccountDestinationSelect(card._testSelect);
  return card;
}}
const destinationOne=destinationCard(),destinationTwo=destinationCard();
await destinationOne._subscribeBusEvents();await destinationTwo._subscribeBusEvents();
assert.equal(destinationListeners.size,2);
for(const listener of destinationListeners)listener({{kind:"snapshot"}});
for(const card of [destinationOne,destinationTwo]) {{
  assert.equal(card._getAccountTargetDevice(),null);
  assert.equal(card._testSelect.children[0].value,"");
  assert.equal(card._testSelect.children[0].selected,true);
  assert.equal(card._testSelect.children.some(option=>option.value==="ws3"),false);
  assert.equal(card._testSelect.children[1].textContent,"Browser without open card");
  assert.equal(card._testSelect.children[2].textContent,"Static contact");
  await assert.rejects(card._startAccountCall({{}},0),/No endpoint available/);
}}
destinationOne.disconnectedCallback();assert.equal(destinationListeners.size,1);
destinationPhones.set("esphome:ws3",{{endpoint_id:"esphome:ws3",device_id:"ws3",availability:"available",state:"idle"}});
for(const listener of destinationListeners)listener({{kind:"delta"}});
assert.equal(destinationTwo._testSelect.children[0].textContent,"WS3 LCD");
assert.equal(destinationTwo._getAccountTargetDevice().name,"WS3 LCD");
assert.equal(destinationTwo._getAccountTargetDevice().route_id,"ws3-route");
destinationTwo.disconnectedCallback();assert.equal(destinationListeners.size,0);
destinationPhones.clear();

// A handset REGISTER on the calling account must not put that account in
// its own dial list. Another account bound only to a card can still be called.
const officeCard = destinationCard();
const makeAccount = (endpointId, deviceId, metadata) => ({{
  id: endpointId, name: endpointId, enabled: true,
  metadata: {{ endpoint_kind: "sip_account", endpoint_id: endpointId, device_id: deviceId, ...metadata }},
}});
const officeRoster = [
  makeAccount("browser:owner", "owner", {{ registered: true, local_ha: false, availability: "available" }}),
  makeAccount("reception", "reception-device", {{ registered: false, ha_binding: true, availability: "available" }}),
  makeAccount("legacy-card", "legacy-card-device", {{ local_ha: true }}),
  makeAccount("offline", "offline-device", {{ registered: false, availability: "offline" }}),
  makeAccount("legacy-offline", "legacy-device", {{ registered: false }}),
];
officeCard._sharedEntityIds = {{ phonebook: "sensor.office_phonebook" }};
officeCard._hass = {{ states: {{ "sensor.office_phonebook": {{ attributes: {{
  roster_json: JSON.stringify({{ contacts: officeRoster }}),
}} }} }} }};
assert.equal(officeCard._loadSharedRoster(), true);
const officeOptions = () => Array.from(officeCard._accountTargets(), (item) => item.device_id);
const expectedOfficeOptions = ["reception-device", "legacy-card-device"];
assert.deepEqual(officeOptions(), expectedOfficeOptions);
officeCard._accountSnapshot = null;
assert.deepEqual(officeOptions(), expectedOfficeOptions); // Device selected, first snapshot still pending.
officeCard.config.device_id = "";
officeCard._accountSnapshot = {{ endpoint_id: "browser:owner" }};
assert.deepEqual(officeOptions(), expectedOfficeOptions);

assert.equal(cardModel.terminalPeerLabel({{
  direction: "incoming",
  caller: "n-IA-hane",
  peer_name: "Waveshare P4 Touch",
  connected_party: "Waveshare P4 Touch",
  answered_by: "Waveshare P4 Touch",
}}), "n-IA-hane");
assert.equal(cardModel.terminalPeerLabel({{
  direction: "outgoing",
  callee: "RG Casa",
  peer_name: "RG Casa",
  connected_party: "Waveshare P4 Touch",
}}), "Waveshare P4 Touch");
assert.equal(cardModel.mirroredEndpointPeerLabel({{
  direction: "outgoing",
  caller: "CG Casa",
  callee: "Waveshare S3 Audio",
  peer_name: "Waveshare S3 Audio",
}}, "Waveshare S3 Audio"), "CG Casa");
assert.equal(cardModel.mirroredEndpointPeerLabel({{
  direction: "outgoing",
  caller: "Waveshare P4 Touch",
  callee: "Daniele",
  peer_name: "Daniele",
}}, "Waveshare P4 Touch"), "Daniele");

function elements() {{
  const names = [
    "audioCallSummary", "audioCallDuration",
    "microphoneBtn", "microphoneLabel", "microphoneIcon",
    "answerBtn", "autoAnswerCheckbox", "autoAnswerRow", "callBtn", "card",
    "declineBtn", "destRow", "destSelect", "destValue", "destValueWrap",
    "dndCheckbox", "dndRow", "err", "hangupBtn", "hangupDuration",
    "hangupPeer", "hangupState", "header", "headerName", "keypadBtn", "keypadLabel",
    "keypadInput", "keypadPanel", "nextBtn", "offlinePanel", "placeholderBtn",
    "prevBtn", "ringtoneCheckbox", "ringtoneRow", "runtimeControls",
    "microphoneAntiAliasCheckbox", "microphoneAntiAliasRow",
    "settingsBtn", "settingsPanel", "accountGroupsPanel", "stats",
    "statusIndicator", "statusReason", "statusText", "videoCameraCheckbox",
    "videoCameraRow", "videoCanvas", "nativeCameraHost", "videoShade",
  ];
  const result = Object.fromEntries(names.map((name) => [name, new FakeElement()]));
  result.renderCallPhoto = (url, incoming) => {{ result.callPhoto = {{url, incoming}}; }};
  result.keypadKeys = {{ one: new FakeElement() }};
  return result;
}}

// These inputs are server deliveries at the fixture transport boundary.
// Admit them through the production reducer before presenting them to a view.
function acceptPhoneSnapshot(card, payload, context = null) {{
  if (!engine.rememberAccountState(payload, context)) return false;
  return card._applyAccountSnapshot(engine.accountStateFor(payload), context);
}}
function deliverPhoneSnapshot(card, payload, context = null) {{
  if (!engine.rememberAccountState(payload, context)) return;
  card._onAccountState(engine.accountStateFor(payload), context);
}}

function makeCard() {{
  const card = new Card();
  card.config = {{ mode: "sip_account", name: "Office HA" }};
  // Each quiescent scenario starts with an empty document store; scenarios
  // that retain an active claim continue to share that claim across views.
  if (!engine.localMediaResources.size && !engine.mediaIntent && !engine._phoneCommands.pendingCount) {{
    engine._snapshotStore.clear();
  }}
  cards.push(card);
  card._hass = sharedHass;
  sharedHass.callService = async (...args) => serviceCalls.push(args);
  sharedHass.callWS = defaultCallWS;
  engine._hass = sharedHass;
  card._skeletonMode = "main";
  card._els = elements();
  card._renderAccountDestinationSelect = () => {{}};
  card._renderGroupControls = () => {{}};
  card._maybeAnswerFromUrl = () => {{}};
  card._captureEndReason = (kind, reason, origin, peer) => {{
    card._lastEndInfo = {{ kind, reason, origin, peer }};
  }};
  card._getDeviceInfo = async () => ({{
    device_id: card._getConfigDeviceId() || "account-default-device",
    endpoint_id: card._getAccountEndpointId() || card.config?.endpoint_id || "default",
    name: "Office HA", browser_client: true,
  }});
  return card;
}}

// Audio activity belongs only to the button subtree. A custom property on the
// card root would invalidate style through unrelated tiles/options as well.
const meterScope = makeCard();
for (const [level, expected] of [[0, "1.0000"], [.25, "1.1200"], [1, "1.2400"], [0, "1.0000"]]) {{
  meterScope._applyHangupAudioLevel(level);
  assert.equal(meterScope._els.hangupBtn.style.getPropertyValue("--voip-hangup-scale"), expected);
  assert.equal(meterScope._els.card.style.getPropertyValue("--voip-hangup-scale"), "",
    "Audio level must not write an inherited property on the whole card");
}}

const activityIdentity = makeCard();
activityIdentity._getAccountEndpointId = () => "office";
activityIdentity._getConfigDeviceId = () => "device-office";
activityIdentity._activeAccountPeerDevice = () => null;
activityIdentity._layoutPhoneActivity = () => {{}};
activityIdentity._els.phoneActivity = new FakeElement();
activityIdentity._els.parkingNotice = new FakeElement();
activityIdentity._accountSnapshot = {{state: "in_call", call_id: "current-call"}};
publishActivity({{parked: [], phones: [
  {{endpoint_id: "peer", name: "Peer", state: "busy", call_ids: ["current-call"]}},
  {{endpoint_id: "other", name: "Other", state: "busy", call_ids: ["another-call"]}},
]}});
activityIdentity._renderPhoneActivity(false);
assert.deepEqual(JSON.parse(activityIdentity._els.phoneActivity.dataset.rows), ["Other: Busy"]);
activityIdentity._accountSnapshot = {{state: "idle", call_id: ""}};
activityIdentity._renderPhoneActivity(false);
assert.deepEqual(JSON.parse(activityIdentity._els.phoneActivity.dataset.rows), ["Peer: Busy", "Other: Busy"]);

const manualIdentity = makeCard();
manualIdentity._accountTargets = () => [{{device_id: "ball", name: "Spotpear"}}];
manualIdentity._accountDestination = "Spotpear";
manualIdentity._accountSnapshot = {{state:"remote_ringing",direction:"outgoing",call_id:"new",dialed_target:"426"}};
assert.equal(manualIdentity._getDestination(), "426", "Use the current call, not the idle picker");
assert.equal(manualIdentity._activeAccountPeerDevice(), null, "Do not attach the previously selected ESP camera");
manualIdentity._accountSnapshot = {{...manualIdentity._accountSnapshot, connected_party_name:"Reception"}};
assert.equal(manualIdentity._getDestination(), "Reception");
manualIdentity._accountSnapshot = {{state:"remote_ringing",direction:"outgoing",call_id:"new",dialed_target:"0123456789abcdef0123456789abcdef"}};
assert.equal(manualIdentity._getDestination(), "0123456789abcdef0123456789abcdef", "Typed SIP usernames retain their spelling");
manualIdentity._accountSnapshot = {{state:"ringing",direction:"incoming",call_id:"new",caller:"+39123456789"}};
assert.equal(manualIdentity._getDestination(), "+39123456789", "An unlisted SIP caller keeps its typed identity");
manualIdentity._accountSnapshot = {{state:"remote_ringing",direction:"outgoing",call_id:"new"}};
assert.equal(manualIdentity._getDestination(), "Unknown");
manualIdentity._accountSnapshot = {{state:"idle"}};
assert.equal(manualIdentity._getDestination(), "Spotpear");

const ws3Mirror = makeCard();
ws3Mirror.config = {{ mode: "esp_mirror", name: "Waveshare S3 Audio" }};
ws3Mirror._activeDeviceInfo = {{
  device_id: "device-ws3", name: "Waveshare S3 Audio", browser_client: false,
}};
destinationPhones.set("ws3", {{endpoint_id:"ws3",device_id:"device-ws3",calls:[
  {{id:"ws3-call",generation:1,state:"confirmed",peer_name:"CG Casa"}},
]}});
ws3Mirror._onMirroredBridgeStateEvent({{ data: {{
  scope: "sip_bridge", state: "in_call", direction: "outgoing", call_id:"ws3-call", generation:1,
  caller: "CG Casa", callee: "Waveshare S3 Audio",
  peer_name: "Waveshare S3 Audio", dest_device_id: "device-ws3",
}} }});
assert.equal(ws3Mirror._mirroredConnectedPeer, "CG Casa");
// Mirror labels and control identity follow the accepted monitor projection.
// Raw bridge events cannot select a Call or replace the displayed peer.
for (const state of ["in_call", "held", "answering"]) {{
  const groupMirror = makeCard();
  groupMirror.config = {{mode:"esp_mirror", name:"Kitchen"}};
  groupMirror._activeDeviceInfo = {{device_id:"device-kitchen",name:"Kitchen",browser_client:false}};
  groupMirror._getEspState = () => state;
  groupMirror._mirroredConnectedPeer = "Family Ring";
  destinationPhones.set("kitchen", {{endpoint_id:"kitchen",device_id:"device-kitchen",calls:[
    {{id:"group-answer",generation:7,state:state === "answering" ? "early" : "confirmed",peer_name:"Office"}},
  ]}});
  groupMirror._onMirroredBridgeStateEvent({{data:{{scope:"sip_bridge",state,
    call_id:"group-answer",generation:7,direction:"outgoing",caller:"Kitchen",callee:"Family Ring",
    connected_party:"Office",answered_by:"Office",source_device_id:"device-kitchen"}}}});
  assert.equal(groupMirror._mirroredConnectedPeer,"Office");
  if (state !== "answering") assert.equal(groupMirror._mirroredCallId,"group-answer");
  assert.equal(groupMirror._lastEndInfo,null);
  groupMirror._onMirroredBridgeStateEvent({{data:{{scope:"sip_bridge",state:"ringing",
    call_id:"next-call",source_device_id:"device-kitchen"}}}});
  assert.equal(groupMirror._mirroredConnectedPeer,"Office", "An unordered bus event cannot replace the monitor peer");
  if (state !== "answering") assert.equal(groupMirror._sessionCallId(),"group-answer");
  groupMirror._onMirroredBridgeStateEvent({{data:{{scope:"sip_bridge",state:"cancelled",
    call_id:"old-call",generation:6,source_device_id:"device-kitchen",reason:"superseded"}}}});
  assert.equal(groupMirror._lastEndInfo,null,"A stale terminal event cannot overwrite the current Call presentation");
  destinationPhones.set("kitchen", {{endpoint_id:"kitchen",device_id:"device-kitchen",calls:[]}});
  assert.equal(groupMirror._sessionCallId(),"");
  assert.equal(groupMirror._mirroredConnectedPeer,"");
  groupMirror._onMirroredBridgeStateEvent({{data:{{scope:"sip_bridge",state:"cancelled",
    call_id:"group-answer",generation:7,source_device_id:"device-kitchen",reason:"cancelled",peer_name:"Office"}}}});
  assert.equal(groupMirror._lastEndInfo.reason,"cancelled");
  assert.equal(groupMirror._lastEndInfo.peer,"Office");
  groupMirror._clearEndReason(false);
  destinationPhones.set("kitchen", {{endpoint_id:"kitchen",device_id:"device-kitchen",calls:[
    {{id:"successor",generation:8,state:"confirmed",peer_name:"Reception"}},
  ]}});
  assert.equal(groupMirror._sessionCallId(),"successor");
  destinationPhones.delete("kitchen");
  assert.equal(groupMirror._sessionCallId(),"", "Monitor reset or revocation immediately removes the old control identity");
  groupMirror._onMirroredBridgeStateEvent({{data:{{scope:"sip_bridge",state:"in_call",
    call_id:"group-answer",generation:7,source_device_id:"device-kitchen"}}}});
  assert.equal(groupMirror._sessionCallId(),"");
  destinationPhones.set("kitchen", {{endpoint_id:"kitchen",device_id:"different-device",calls:[
    {{id:"other-phone",generation:9,state:"confirmed"}},
  ]}});
  assert.equal(groupMirror._sessionCallId(),"", "Another device cannot become this card's Call");
  destinationPhones.set("kitchen", {{endpoint_id:"kitchen",device_id:"device-kitchen",calls:[
    {{id:"first",generation:9,state:"confirmed"}},{{id:"second",generation:9,state:"confirmed"}},
  ]}});
  assert.equal(groupMirror._sessionCallId(),"", "An ambiguous monitor projection cannot choose a control target");
}}
destinationPhones.delete("ws3");
destinationPhones.delete("kitchen");
const mirroredTransfer = makeCard();
mirroredTransfer.config = {{mode:"esp_mirror",device_id:"mirror-transfer-device"}};
mirroredTransfer._getEspState = () => "in_call";
const mirrorCall = generation => ({{endpoint_id:"mirror-transfer",device_id:"mirror-transfer-device",
  calls:[{{id:"retained-mirror-call",generation,state:"confirmed",peer_name:"Office"}}]}});
destinationPhones.set("mirror-transfer",mirrorCall(7));
mirroredTransfer._toggleTransfer();
mirroredTransfer._transferDraft.keypad = true;
mirroredTransfer._transferDraft.manual = "204";
let completeMirroredTransfer;
const mirroredTransferRequests = [];
mirroredTransfer._hass.callWS = request => {{
  mirroredTransferRequests.push(request);
  return new Promise(resolve => {{completeMirroredTransfer=resolve;}});
}};
const pendingMirroredTransfer = mirroredTransfer._submitTransfer();
assert.equal(mirroredTransferRequests[0].service_data.call_id,"retained-mirror-call");
assert.equal(mirroredTransferRequests[0].service_data.expected_generation,7);
destinationPhones.set("mirror-transfer",mirrorCall(8));
mirroredTransfer._render();
mirroredTransfer._toggleTransfer();
const successorTransferDraft = mirroredTransfer._transferDraft;
assert.equal(successorTransferDraft.generation,8);
completeMirroredTransfer({{response:{{success:false,status:486}}}});
await pendingMirroredTransfer;
assert.equal(mirroredTransfer._transferDraft,successorTransferDraft);
assert.equal(mirroredTransfer._errorMsg,"");
assert.equal(mirroredTransfer._sessionCallId(),"retained-mirror-call");
destinationPhones.delete("mirror-transfer");
ws3Mirror._videoSendSwitchEntityId = "switch.p4_send_video";
ws3Mirror._hass.states["switch.p4_send_video"] = {{ state: "on" }};
const mirrorVideoCallsBefore = serviceCalls.length;
await ws3Mirror._toggleVideoCamera(false);
assert.equal(
  JSON.stringify(serviceCalls[mirrorVideoCallsBefore]),
  JSON.stringify(["switch", "turn_off", {{ entity_id: "switch.p4_send_video" }}]),
);

// The ESP accepts video direction changes during a call, so its mirror must
// expose the same Options surface there as it does before dialing.
const p4Mirror = makeCard();
p4Mirror.config = {{ mode: "esp_mirror", device_id: "device-p4" }};
p4Mirror._getEspState = () => "in_call";
p4Mirror._videoSendSwitchEntityId = "switch.p4_send_video";
p4Mirror._hass.states["switch.p4_send_video"] = {{ state: "on" }};
p4Mirror._settingsOpen = true;
p4Mirror._render();
assert.equal(p4Mirror._els.settingsBtn.hidden, false);
assert.equal(p4Mirror._els.settingsPanel.hidden, false);
assert.equal(p4Mirror._els.videoCameraRow.hidden, false);
assert.equal(p4Mirror._els.videoCameraCheckbox.checked, true);
// Service completion can precede the ESP state event. That later update must
// repaint the checkbox on its own, without another click or call-state change.
p4Mirror._voipStateEntityId = "sensor.p4_voip_state";
p4Mirror._hass.states["sensor.p4_voip_state"] = {{ state: "in_call" }};
p4Mirror._availableDevices = [{{ device_id: "device-p4", name: "P4" }}];
p4Mirror._loadSharedRoster = () => {{}};
await p4Mirror._toggleVideoCamera(false);
p4Mirror.hass = {{ ...p4Mirror._hass, states: {{
  ...p4Mirror._hass.states, "switch.p4_send_video": {{ state: "off" }},
}} }};
assert.equal(p4Mirror._els.videoCameraCheckbox.checked, false);
await p4Mirror._toggleVideoCamera(true);
p4Mirror.hass = {{ ...p4Mirror._hass, states: {{
  ...p4Mirror._hass.states, "switch.p4_send_video": {{ state: "on" }},
}} }};
assert.equal(p4Mirror._els.videoCameraCheckbox.checked, true);
for (const pendingState of ["calling", "ringing", "connecting"]) {{
  p4Mirror._getEspState = () => pendingState;
  p4Mirror._render();
  assert.equal(p4Mirror._els.settingsPanel.hidden, true);
}}

const card = makeCard();
// Routing controls display names while persistent references remain opaque.
const routingCard = makeCard();
routingCard.config = {{ mode: "sip_account", device_id: "device-kitchen" }};
const routingRequests = [];
routingCard._hass = {{
  services: {{ voip_stack: {{ set_phone_settings: {{}} }} }},
  callService: async (...args) => routingRequests.push(args),
}};
routingCard._rosterEntries = [
  {{ name: "Kitchen", metadata: {{ device_id: "device-kitchen", endpoint_id: "kitchen",
    call_policy: {{ always: {{ kind: "contact", target: "bedroom" }} }} }} }},
  {{ name: "Renamed bedroom", metadata: {{ endpoint_id: "bedroom" }} }},
];
const routingInput = {{ value: "" }};
routingCard._els.routingPanel = {{ hidden: true }};
routingCard._els.routingControls = {{
  forward_to: {{ input: routingInput, options: {{ dataset: {{}}, replaceChildren() {{}} }} }},
}};
routingCard._renderRoutingControls(true);
assert.equal(routingCard._els.routingPanel.hidden, false);
assert.equal(routingInput.value, "Renamed bedroom");
routingCard._render = () => {{}};
await routingCard._setPhoneRouting("forward_to", "");
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests)), [["voip_stack", "set_phone_settings", {{
  device_id: "device-kitchen", forward_to: "",
}}]]);
assert.equal(routingCard._routingSettingsBusy, false);
// Trunk choices reuse HA's device registry and keep missing selections explicit.
routingCard._hass.devices = {{ line: {{ model: "SIP trunk", name: "Office",
  identifiers: [["voip_stack", "trunk:work"]] }} }};
routingCard._els.trunkRow = {{ hidden: true }};
let trunkOptions = [];
routingCard._els.trunkSelect = {{ value: "", dataset: {{}}, replaceChildren(...items) {{ trunkOptions = items; }} }};
routingCard._renderTrunkPreference(null);
assert.equal(routingCard._els.trunkSelect.disabled, true);
assert.equal(trunkOptions[0].textContent, "Loading...");
routingCard._renderTrunkPreference({{ outbound_trunk_id: "work" }});
assert.equal(routingCard._els.trunkSelect.disabled, false);
assert.equal(routingCard._els.trunkSelect.value, "work");
assert.equal(trunkOptions[1].textContent, "Office");
routingCard._renderTrunkPreference({{ outbound_trunk_id: "removed-line" }});
assert.equal(routingCard._els.trunkSelect.value, "removed-line");
assert.equal(trunkOptions.at(-1).textContent, "Unavailable trunk");
await routingCard._setPhoneRouting("outbound_trunk", "work");
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.pop())), [
  "voip_stack", "set_phone_settings", {{ device_id: "device-kitchen", outbound_trunk: "work" }},
]);
// Explicit zero is unlimited; disabling the override inherits the PBX limit.
routingCard._ringingDraft = {{ deviceId: "device-kitchen", enabled: true,
  seconds: "25", action: "", destination: "Renamed bedroom" }};
await routingCard._saveRingingPolicy();
assert.equal(routingRequests.length, 1);
assert.match(routingCard._errorMsg, /no-answer action/);
routingCard._ringingDraft.action = "forward";
await routingCard._saveRingingPolicy();
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "set_phone_settings", {{ device_id: "device-kitchen",
    ringing_timeout: 25, no_answer_action: "forward", no_answer_to: "Renamed bedroom" }},
]);
assert.equal(routingCard._ringingDraft.seconds, "25");
// Keep the submitted form visible until the matching backend state arrives.
routingCard._els.ringingControls = Object.fromEntries(
  ["enabled","seconds","action","destination","secondsRow","actionRow","destinationRow","save"].map(key => [key, {{}}])
);
const ringingEntries = [
  {{name:"Kitchen",metadata:{{device_id:"device-kitchen",endpoint_id:"kitchen"}}}},
  {{name:"Renamed bedroom",metadata:{{endpoint_id:"bedroom"}}}},
];
routingCard._renderRingingControls("device-kitchen", {{}}, ringingEntries);
assert.equal(routingCard._els.ringingControls.seconds.value, "25");
assert.equal(routingCard._els.ringingControls.enabled.checked, true);
routingCard._renderRingingControls("device-kitchen", {{ringing_timeout:25,no_answer:{{kind:"contact",target:"bedroom"}}}}, ringingEntries);
assert.equal(routingCard._ringingDraft, null);

routingCard._ringingDraft = {{ deviceId: "device-kitchen", enabled: false,
  seconds: "25", action: "forward", destination: "Renamed bedroom" }};
await routingCard._saveRingingPolicy();
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "set_phone_settings", {{ device_id: "device-kitchen", ringing_timeout: null,
    no_answer_action: "forward", no_answer_to: "Renamed bedroom" }},
]);
// Zero must survive the public action and must not clear the saved fallback.
routingCard._ringingDraft = {{ deviceId: "device-kitchen", enabled: true,
  seconds: "0", action: "forward", destination: "Renamed bedroom" }};
await routingCard._saveRingingPolicy();
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "set_phone_settings", {{device_id: "device-kitchen", ringing_timeout: 0,
    no_answer_action: "forward", no_answer_to: "Renamed bedroom"}},
]);
const antiAliasPreference = makeCard();
// Mailbox timeout controls use the same public settings action, including
// the ordinary own-mailbox default without a manually entered endpoint ID.
routingCard._ringingDraft = {{ deviceId: "device-kitchen", enabled: true,
  seconds: "30", action: "voicemail", destination: "" }};
await routingCard._saveRingingPolicy();
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "set_phone_settings", {{device_id: "device-kitchen",
    ringing_timeout: 30, no_answer_action: "voicemail", no_answer_to: ""}},
]);
routingCard._renderRingingControls("device-kitchen", {{ringing_timeout:10,no_answer:{{kind:"voicemail",target:"kitchen"}}}}, ringingEntries);
assert.equal(routingCard._els.ringingControls.seconds.value, "30");
routingCard._renderRingingControls("device-kitchen", {{ringing_timeout:30,no_answer:{{kind:"voicemail",target:"kitchen"}}}}, ringingEntries);
assert.equal(routingCard._ringingDraft, null);
routingCard._loadAccountState = async () => {{}};
await routingCard._setMailboxEnabled(true);
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "set_voicemail_settings", {{device_id: "device-kitchen", enabled: true}},
]);
// Parking delegates to the public action; the list follows authoritative activity.
const parkRequests = [];
routingCard._hass.callWS = async (request) => {{
  parkRequests.push(request);
  return {{response: {{slot: "705", call_id: "retained-call", generation: 3}}}};
}};
routingCard._accountSnapshot = {{state:"in_call",call_id:"routing-park-call",generation:3}};
await routingCard._parkCall();
assert.deepEqual(JSON.parse(JSON.stringify(parkRequests[0])), {{
  type: "call_service", domain: "voip_stack", service: "park",
  service_data: {{device_id: "device-kitchen",call_id:"routing-park-call",expected_generation:3}}, return_response: true,
}});
publishActivity({{parked: ["705"], phones: []}});
assert.deepEqual(engine.phoneStateSnapshot().activity.parked, ["705"]);
publishActivity({{parked: [], phones: []}});
assert.equal(engine.phoneStateSnapshot().activity.parked.length, 0);
routingCard._onCallEvent({{event_type: "voip_stack.activity", data: {{parked: ["obsolete"], phones: []}}}});
assert.equal(engine.phoneStateSnapshot().activity.parked.length, 0);
assert.equal(routingCard._parkingBusy, false);
routingCard._accountSnapshot = {{state: "in_call", call_id: "recording-call", recording: {{active: false}}}};
await routingCard._toggleRecording();
assert.deepEqual(JSON.parse(JSON.stringify(routingRequests.at(-1))), [
  "voip_stack", "start_recording", {{device_id: "device-kitchen", call_id: "recording-call"}},
]);
routingCard._accountSnapshot.recording = {{active: true, owned: true}};
await routingCard._toggleRecording();
assert.equal(routingRequests.at(-1)[1], "stop_recording");
assert.equal(routingCard._recordingBusy, false);
routingCard._hass.callWS = async () => {{throw new Error("Parking lot is full");}};
await routingCard._parkCall();
assert.equal(routingCard._parkingBusy, false);
assert.match(routingCard._errorMsg, /Parking lot is full/);
assert.equal(antiAliasPreference._microphoneAntiAliasEnabled(), true);
antiAliasPreference._toggleMicrophoneAntiAlias();
assert.equal(antiAliasPreference._microphoneAntiAliasEnabled(), false);
assert.equal(
  storage.get("voip_microphone_anti_alias_preferred"),
  "false",
);
antiAliasPreference._toggleMicrophoneAntiAlias();
assert.equal(antiAliasPreference._microphoneAntiAliasEnabled(), true);
assert.equal(storage.get("voip_microphone_anti_alias_preferred"), "true");

// Browser preferences are named after the phone only once the account endpoint
// is known. A setting changed before the first snapshot must be adopted by the
// phone the card then binds to instead of being dropped on a later reload.
storage.clear();
storage.set("voip_ringtone_device-office", "false");
storage.set("voip_ringtone_browser:office", "false");
storage.set("voip_microphone_anti_alias_browser:office", "true");
const earlyRingtone = makeCard();
earlyRingtone._toggleRingtone();
assert.equal(storage.get("voip_ringtone_preferred"), "true");
acceptPhoneSnapshot(earlyRingtone, {{
  endpoint_id: "browser:office", device_id: "device-office", state: "idle", sequence: 1,
}});
assert.equal(earlyRingtone._ringtoneEnabled, true,
  "a ringtone ticked before the endpoint resolved must survive the snapshot");
assert.equal(storage.get("voip_ringtone_browser:office"), "true");
assert.equal(storage.has("voip_ringtone_device-office"), false);
assert.equal(storage.has("voip_ringtone_preferred"), false);
const earlyAntiAlias = makeCard();
earlyAntiAlias._toggleMicrophoneAntiAlias();
assert.equal(earlyAntiAlias._microphoneAntiAliasEnabled(), false);
assert.equal(storage.get("voip_microphone_anti_alias_preferred"), "false");
acceptPhoneSnapshot(earlyAntiAlias, {{
  endpoint_id: "browser:office", device_id: "device-office", state: "idle", sequence: 1,
}});
assert.equal(earlyAntiAlias._microphoneAntiAliasEnabled(), false,
  "a microphone setting changed before the endpoint resolved must survive");
assert.equal(storage.get("voip_microphone_anti_alias_browser:office"), "false");
// A reload of the bound card restores both saved preferences.
const reloadedRingtone = makeCard();
acceptPhoneSnapshot(reloadedRingtone, {{
  endpoint_id: "browser:office", device_id: "device-office", state: "idle", sequence: 1,
}});
assert.equal(reloadedRingtone._ringtoneEnabled, true);
assert.equal(reloadedRingtone._microphoneAntiAliasEnabled(), false);
// A preference saved for a bound phone never moves to another phone.
const rebindOtherPhone = makeCard();
acceptPhoneSnapshot(rebindOtherPhone, {{
  endpoint_id: "browser:kitchen", device_id: "device-kitchen", state: "idle", sequence: 1,
}});
assert.equal(rebindOtherPhone._ringtoneEnabled, false);
assert.equal(rebindOtherPhone._microphoneAntiAliasEnabled(), true);
// An unresolved view cannot donate its choices to the next view that binds.
const pendingDesk = makeCard();
pendingDesk._toggleRingtone();
const otherView = makeCard();
acceptPhoneSnapshot(otherView, {{
  endpoint_id: "browser:garage", device_id: "device-garage", state: "idle", sequence: 1,
}});
assert.equal(otherView._ringtoneEnabled, false);
assert.equal(storage.has("voip_ringtone_browser:garage"), false);
acceptPhoneSnapshot(pendingDesk, {{
  endpoint_id: "browser:desk", device_id: "device-desk", state: "idle", sequence: 1,
}});
assert.equal(pendingDesk._ringtoneEnabled, true);
const base = {{
  endpoint_id: "browser:office",
  device_id: "device-office",
  call_id: "call-A",
  direction: "outgoing",
  caller: "Office HA",
  callee: "Home HA",
  peer_name: "Home HA",
}};

// Native ESPHome camera preview is a presentation fallback for an audio-only
// ESP endpoint. A compile-time SIP video codec must always keep the true SIP
// canvas path authoritative even when the same device also owns a camera entity.
const nativePreview = makeCard();
nativePreview._hass.states["camera.p4"] = {{ state: "idle" }};
nativePreview._availableDevices = [{{
  device_id: "device-p4",
  name: "P4",
  capabilities: ["audio", "dtmf", "camera_preview"],
  camera_entity_id: "camera.p4",
  sip_video_codec: "",
}}];
nativePreview._accountSnapshot = {{
  state: "in_call",
  target_device_id: "device-p4",
  peer_name: "P4",
}};
assert.equal(nativePreview._activeNativeCameraEntityId("in_call"), "camera.p4");
nativePreview._availableDevices[0].sip_video_codec = "jpeg";
nativePreview._availableDevices[0].capabilities.push("video");
assert.equal(nativePreview._activeNativeCameraEntityId("in_call"), "");
nativePreview._availableDevices[0].sip_video_codec = "";
nativePreview._availableDevices[0].capabilities = ["audio", "dtmf", "camera_preview"];
assert.equal(nativePreview._activeNativeCameraEntityId("ringing"), "");
nativePreview._hass.states["camera.p4"].state = "unavailable";
assert.equal(nativePreview._activeNativeCameraEntityId("in_call"), "camera.p4");
nativePreview._accountSnapshot = {{
  state: "in_call",
  target_device_id: "",
  peer_name: "Waveshare_P4_Touch",
}};
nativePreview._availableDevices[0].name = "Waveshare P4 Touch";
assert.equal(nativePreview._activeNativeCameraEntityId("in_call"), "camera.p4");

// A native HA live camera owns media until it leaves the DOM. Switching to
// negotiated SIP video or the transfer form must retire that previous owner,
// including a mount whose helper was still loading when the view changed.
const savedPreviewEngine = {{
  endpointId: engine.endpointId,
  videoVisible: engine.videoVisible,
  claimVideoCanvas: engine.claimVideoCanvas,
}};
const cameraOwners = new Set();
let cameraCreations = 0;
const cameraHelpers = {{ createCardElement(config) {{
  assert.equal(config.camera_view, "live");
  const camera = new FakeElement();
  cameraCreations++;
  camera.connectedCallback = () => cameraOwners.add(camera);
  camera.disconnectedCallback = () => cameraOwners.delete(camera);
  return camera;
}} }};
context.window.loadCardHelpers = async () => cameraHelpers;
engine.endpointId = "camera-preview-owner";
engine.claimVideoCanvas = () => true;
const cameraView = makeCard();
cameraView.config.device_id = "camera-preview-device";
cameraView._getAccountEndpointId = () => "camera-preview-owner";
cameraView._isAccountController = () => true;
cameraView._hass.states["camera.entry"] = {{ state: "idle" }};
cameraView._availableDevices = [{{ device_id: "entry-device", name: "Entry",
  capabilities: ["audio", "camera_preview"], camera_entity_id: "camera.entry" }}];
const cameraCall = {{ state: "in_call", call_id: "camera-call", generation: 1,
  target_device_id: "entry-device", peer_name: "Entry" }};
cameraView._accountSnapshot = {{...cameraCall}};
for (const nextView of ["sip-video", "transfer", "idle", "disconnected"]) {{
  cameraView.isConnected = true;
  engine.videoVisible = false;
  cameraView._transferDraft = null;
  cameraView._accountSnapshot = {{...cameraCall}};
  cameraView._render();
  await cameraView._nativeCameraMountTask;
  assert.equal(cameraOwners.size, 1, `Native camera must mount before ${{nextView}}`);
  const retained = cameraView._nativeCameraCard;
  const creations = cameraCreations;
  for (let i = 0; i < 50; i++) cameraView._render();
  assert.equal(cameraCreations, creations, "Unchanged renders reuse the native camera");
  assert.equal(cameraView._nativeCameraCard, retained);
  if (nextView === "sip-video") engine.videoVisible = true;
  if (nextView === "transfer") cameraView._transferDraft = {{ callId: "camera-call", destination: "" }};
  if (nextView === "idle") cameraView._accountSnapshot = {{ state: "idle" }};
  if (nextView === "disconnected") {{
    cameraView.isConnected = false;
    cameraView.disconnectedCallback();
  }} else cameraView._render();
  assert.equal(cameraOwners.size, 0, `${{nextView}} must release the native camera media owner`);
  assert.equal(cameraView._els.nativeCameraHost.hidden, true);
  assert.equal(cameraView._els.nativeCameraHost.children.length, 0);
  assert.equal(cameraView._nativeCameraCard, null);
}}
for (const nextView of ["sip-video", "transfer", "idle", "disconnected"]) {{
  let finishHelpers;
  context.window.loadCardHelpers = () => new Promise(resolve => {{ finishHelpers = resolve; }});
  cameraView.isConnected = true;
  engine.videoVisible = false;
  cameraView._transferDraft = null;
  cameraView._accountSnapshot = {{...cameraCall}};
  cameraView._render();
  const pendingMount = cameraView._nativeCameraMountTask;
  assert.equal(typeof finishHelpers, "function");
  if (nextView === "sip-video") engine.videoVisible = true;
  if (nextView === "transfer") cameraView._transferDraft = {{ callId: "camera-call", destination: "" }};
  if (nextView === "idle") cameraView._accountSnapshot = {{ state: "idle" }};
  if (nextView === "disconnected") {{
    cameraView.isConnected = false;
    cameraView.disconnectedCallback();
  }} else cameraView._render();
  finishHelpers(cameraHelpers);
  await pendingMount;
  assert.equal(cameraOwners.size, 0, `Late helper cannot restore camera after ${{nextView}}`);
  assert.equal(cameraView._els.nativeCameraHost.hidden, true);
  assert.equal(cameraView._els.nativeCameraHost.children.length, 0);
  assert.equal(cameraView._nativeCameraMountTask, null);
}}
delete context.window.loadCardHelpers;
Object.assign(engine, savedPreviewEngine);

// Dialling a parked slot follows the normal card originate contract. Preserve
// canonical identity and receive-only video, and recheck camera intent after
// required audio preparation without waiting for optional camera capture.
const savedSlotOriginate = engine.startAccountCall;
const savedSlotPermission = engine.prepareVideoCameraPermission;
const savedSlotAudio = engine.prepareAudioCall;
for (const scenario of ["camera-on", "camera-off", "permission-denied",
  "preference-off", "camera-disabled", "audio-only", "video-revoked"]) {{
  engine.setCameraSendPreference(scenario !== "camera-off");
  const slotCard = makeCard();
  slotCard.config.device_id = "slot-canonical-device";
  slotCard._accountSnapshot = {{ state: "idle", endpoint_id: "slot-account",
    device_id: "legacy-device", send_video: scenario !== "camera-off",
    video_camera_send_enabled: true,
    capabilities: scenario === "audio-only" ? ["audio"] : ["audio", "video"] }};
  const commands = [];
  let permissions = 0;
  engine.startAccountCall = async (callee, owner, intent) => {{
    commands.push({{ callee, owner, intent }});
    return null;
  }};
  engine.prepareAudioCall = async () => {{
    if (scenario === "preference-off") engine.setCameraSendPreference(false);
    if (scenario === "camera-disabled") slotCard._accountSnapshot.video_camera_send_enabled = false;
    if (scenario === "video-revoked") slotCard._accountSnapshot.capabilities = ["audio"];
  }};
  engine.prepareVideoCameraPermission = async () => {{permissions++;return scenario !== "permission-denied";}};
  await slotCard._startAccountCall({{ device_id: "retired-device" }}, 0, "701");
  assert.equal(commands.length, 1);
  assert.equal(commands[0].callee.name, "701");
  assert.equal(commands[0].callee.manual, true);
  assert.equal(commands[0].intent.callee, "701");
  assert.equal(commands[0].owner.device_id, "slot-canonical-device");
  assert.equal(commands[0].intent.device_id, "slot-canonical-device");
  assert.equal(commands[0].intent.endpoint_id, "slot-account");
  assert.equal(commands[0].intent.sendVideo, ["camera-on","permission-denied"].includes(scenario), `Slot camera intent: ${{scenario}}`);
  assert.equal(commands[0].intent.receiveVideo, !["audio-only", "video-revoked"].includes(scenario),
    `Remote video is independent of local camera: ${{scenario}}`);
  assert.equal(permissions, 0, "Optional camera capture cannot block a parked-call recovery");
}}
engine.startAccountCall = savedSlotOriginate;
engine.prepareVideoCameraPermission = savedSlotPermission;
engine.prepareAudioCall = savedSlotAudio;

// Engine cleanup emits before HA's terminal snapshot necessarily arrives.
// A card already dispatching Hangup must not reconnect the same audio socket
// from the briefly stale in-call snapshot.
const stoppingCard = makeCard();
stoppingCard._accountSnapshot = {{
  endpoint_id: "default",
  device_id: "account-default-device",
  session_device_id: "account-default-device",
  state: "in_call",
  call_id: "stopping-call",
}};
engine.retainLocalMedia("stopping-call", "default");
let stoppingAttachAttempts = 0;
const savedResumeSession = engine.resumeSession;
engine.resumeSession = async () => {{ stoppingAttachAttempts++; return true; }};
stoppingCard._stopping = true;
const savedStoppingService = engine._hass.callService;
let rejectStoppingCommand;
engine._hass.callService = () => new Promise((_resolve, reject) => {{rejectStoppingCommand=reject;}});
const stoppingCommand = engine._phoneCommands.terminateDocument("hangup", {{
  device_id:"account-default-device",endpoint_id:"default",call_id:"stopping-call"}});
assert.equal(engine._phoneCommands.terminating("default", "stopping-call"), true);
stoppingCard._ensureBrowserAudioPath(stoppingCard._accountSnapshot);
await Promise.resolve();
assert.equal(stoppingAttachAttempts, 0);
stoppingCard._stopping = false;
rejectStoppingCommand(new Error("terminal command declined"));
await assert.rejects(stoppingCommand, /terminal command declined/);
engine._hass.callService = savedStoppingService;
engine.mediaCleanupPending = true;
stoppingCard._ensureBrowserAudioPath(stoppingCard._accountSnapshot);
await Promise.resolve();
assert.equal(stoppingAttachAttempts, 0);
engine.mediaCleanupPending = false;
engine.resumeSession = savedResumeSession;
engine.releaseLocalMedia("stopping-call", "default");

// Enabling Auto Answer on a HA browser phone must prove microphone access for
// the local phone, regardless of the remote destination selected in the
// dialer. That successful user-gesture acquisition is authoritative even when
// the browser Permissions API still reports "prompt".
const autoAnswerCard = makeCard();
autoAnswerCard.config = {{
  mode: "sip_account",
  name: "Casa",
  device_id: "device-casa",
}};
autoAnswerCard._rosterEntries = [{{
  id: "test",
  name: "Test",
  metadata: {{
    device_id: "device-test",
    endpoint_kind: "browser",
    audio_mode: "mic_only",
  }},
}}];
autoAnswerCard._accountDestination = "Test";
assert.equal(autoAnswerCard._getAccountTargetDevice().audio_mode, "mic_only");
let automaticAnswer = null;
autoAnswerCard._answer = async (options) => {{ automaticAnswer = options; }};
// The toggle saves its microphone success for the page-wide check, which the
// ringing call below reuses.
engine.autoAnswerMediaSettled.delete("audio");
await autoAnswerCard._toggleAutoAnswer();
assert.equal(microphonePermissionRequests, 1);
assert.equal(autoAnswerCard._autoAnswer, true);
assert.deepEqual(engine.autoAnswerMediaResult("audio"), {{ ready: true }});
assert.equal(serviceCalls.at(-1)[0], "voip_stack");
assert.equal(serviceCalls.at(-1)[1], "set_auto_answer");
assert.equal(serviceCalls.at(-1)[2].device_id, "device-casa");
assert.equal(serviceCalls.at(-1)[2].auto_answer, true);
assert.equal(storage.has("voip_auto_answer_device-casa"), false);
acceptPhoneSnapshot(autoAnswerCard, {{
  endpoint_id: "default",
  device_id: "device-casa",
  auto_answer: true,
  state: "ringing",
  direction: "incoming",
  call_id: "auto-answer-A",
  audio_direction: "sendrecv",
  sequence: 1,
}});
// _tryAutoAnswer now awaits the page media check before answering.
await settle();
assert.equal(automaticAnswer, null, "The view must not trigger automatic answer");

// A denied permission cannot leave a checked preference that will silently
// remain ringing on every future incoming call.
const deniedAutoAnswerCard = makeCard();
deniedAutoAnswerCard.config = {{
  mode: "sip_account",
  name: "Denied",
  device_id: "device-denied",
}};
microphonePermissionError = new Error("permission denied");
const deniedServiceCount = serviceCalls.length;
// A failed toggle leaves Auto Answer off, so it saves nothing for the check.
engine.autoAnswerMediaSettled.delete("audio");
await deniedAutoAnswerCard._toggleAutoAnswer();
microphonePermissionError = null;
assert.equal(deniedAutoAnswerCard._autoAnswer, false);
assert.equal(engine.autoAnswerMediaResult("audio"), null);
assert.equal(storage.has("voip_auto_answer_device-denied"), false);
assert.equal(serviceCalls.length, deniedServiceCount);
assert.match(deniedAutoAnswerCard._errorMsg, /was not enabled.*permission denied/i);

// The runtime owns permission waits, optional camera failure, paging and
// automatic answer without views. test_frontend_document_runtime.py covers
// those interleavings with the real BrowserAudioSession and runtime methods.
async function settle() {{ for (let i=0;i<8;i++) await Promise.resolve(); }}
engine.autoAnswerMedia = {{audio:{{ready:true}},video:{{ready:true}}}};
engine.autoAnswerMediaSettled.clear();

// ESP mirror cards answer by pressing the ESP's Call button, so the browser's
// microphone permission must not stop them auto-answering.
microphonePermissionState = "prompt";
const espAutoAnswer = makeCard();
espAutoAnswer.config = {{ mode: "esp_mirror", device_id: "device-esp" }};
let espAnswers = 0;
espAutoAnswer._answer = async () => {{ espAnswers++; }};
await espAutoAnswer._tryAutoAnswer();
assert.equal(espAnswers, 1);

// Two views of this browser share its production media-device preference.
// A legacy account value remains observable but cannot decide local capture.
storage.clear();
engine.setCameraSendPreference(false);
const sharedPreferenceA = makeCard();
const sharedPreferenceB = makeCard();
for (const sharedCard of [sharedPreferenceA, sharedPreferenceB]) {{
  sharedCard.config = {{
    mode: "sip_account",
    endpoint_id: "shared",
    device_id: "device-shared",
  }};
  acceptPhoneSnapshot(sharedCard, {{
    endpoint_id: "shared",
    device_id: "device-shared",
    state: "idle",
    auto_answer: true,
    send_video: true,
  }});
  assert.equal(sharedCard._autoAnswer, true);
  assert.equal(sharedCard._accountSnapshot.send_video, true);
}}

// The user contract makes idle camera choice local to this client. Permission
// is proved here, while no account service or account acknowledgement is used.
engine.prepareVideoCameraPermission = async () => {{
  cameraPermissionChecks++;
  return true;
}};
const cameraServiceCount = serviceCalls.length;
await sharedPreferenceA._toggleVideoCamera(false);
assert.equal(engine.cameraSendPreference(), false);
await sharedPreferenceA._toggleVideoCamera(true);
assert.equal(engine.cameraSendPreference(), true);
assert.equal(sharedPreferenceB._videoCameraControlState().value, true);
assert.equal(serviceCalls.length, cameraServiceCount);
assert.equal(cameraPermissionChecks, 1);
assert.equal(
  [...storage.keys()].some((key) => key.includes("video_camera")),
  false,
);
cameraPermissionChecks = 0;
engine.prepareVideoCameraPermission = async () => {{
  cameraPermissionChecks++;
  return false;
}};

// Cards accept only snapshots belonging to their configured logical phone.
const kitchen = makeCard();
kitchen.config = {{
  mode: "sip_account",
  name: "Kitchen",
  device_id: "device-kitchen",
}};
deliverPhoneSnapshot(kitchen, {{ endpoint_id: "default", state: "ringing", call_id: "wrong" }});
assert.equal(kitchen._accountSnapshot, null);
deliverPhoneSnapshot(kitchen, {{ endpoint_id: "kitchen", device_id: "device-kitchen", state: "ringing", call_id: "right" }});
assert.equal(kitchen._accountSnapshot.call_id, "right");
const defaultCard = makeCard();
deliverPhoneSnapshot(defaultCard, {{ state: "ringing", call_id: "legacy" }});
assert.equal(defaultCard._accountSnapshot, null);

// A newly opened page can adopt authoritative media for an already answered
// call even when it did not initiate or answer the dialog locally.
engine.localMediaResources.clear();
engine.active = false;
let recoveredMediaCalls = 0;
engine.resumeSession = async () => {{ recoveredMediaCalls++; return true; }};
const recoveredCard = makeCard();
recoveredCard.config = {{
  mode: "sip_account", device_id: "device-kitchen",
}};
deliverPhoneSnapshot(recoveredCard, {{
  endpoint_id: "kitchen", device_id: "device-kitchen",
  session_device_id: "device-kitchen", state: "in_call",
  call_id: "already-answered", capabilities: ["audio"], sequence: 1,
  can_attach_media: true, media_owner: "available",
}});
await Promise.resolve();
assert.equal(engine.hasLocalMedia("already-answered", "kitchen"), true);
assert.equal(recoveredMediaCalls, 1);
engine.releaseLocalMedia("already-answered", "kitchen");
engine.resumeSession = async () => true;

// Device-only card identity is immutable across backend resolution. Local
// settings and controller ownership must not jump from a Device key to an
// endpoint key after the first snapshot.
const deviceOnly = makeCard();
deviceOnly.config = {{
  mode: "sip_account", name: "Device only", device_id: "device-kiosk",
}};
const runtimeKeyBefore = deviceOnly._accountRuntimeKey();
const storageKeyBefore = deviceOnly._phonePreferenceStorageId();
const targetKeyBefore = deviceOnly._accountTargetStorageKey();
deliverPhoneSnapshot(deviceOnly, {{
  endpoint_id: "browser:kiosk", device_id: "device-kiosk", state: "idle", sequence: 1,
}});
assert.equal(deviceOnly._accountRuntimeKey(), runtimeKeyBefore);
assert.equal(runtimeKeyBefore, "device:device-kiosk");
assert.equal(deviceOnly._phonePreferenceStorageId(), storageKeyBefore);
assert.equal(deviceOnly._accountTargetStorageKey(), targetKeyBefore);

// A disabled or removed idle logical phone must stop advertising a Call
// action immediately. Active calls retain their answer/hangup controls until
// teardown, so the availability flag is handled only by the idle branch.
const disabledPhone = makeCard();
acceptPhoneSnapshot(disabledPhone, {{
  endpoint_id: "browser:disabled", device_id: "device-disabled",
  state: "idle", enabled: false, sequence: 1,
}});
disabledPhone._render();
assert.equal(disabledPhone._els.statusText.textContent, "Phone unavailable");
assert.equal(disabledPhone._els.statusIndicator.className, "status-indicator unavailable");
assert.equal(disabledPhone._els.callBtn.hidden, true);
assert.equal(disabledPhone._els.settingsBtn.hidden, true);

// One browser tab has one media pipeline. A call already claimed by one
// logical phone blocks Call/Answer on every other card, including the
// pre-media phase where engine.active is still false.
engine.active = false;
engine.retainLocalMedia("kitchen-call", "kitchen");
const reopeningKitchen = makeCard();
reopeningKitchen.config = {{mode: "sip_account", device_id: "device-kitchen"}};
reopeningKitchen._accountSnapshot = null;
reopeningKitchen._render();
assert.doesNotMatch(reopeningKitchen._els.statusReason.textContent, /already handling another phone call/i);
acceptPhoneSnapshot(reopeningKitchen, {{
  endpoint_id: "kitchen", device_id: "device-kitchen", state: "in_call",
  call_id: "kitchen-call", direction: "incoming", sequence: 1,
}});
reopeningKitchen._render();
assert.doesNotMatch(reopeningKitchen._els.statusReason.textContent, /already handling another phone call/i);
const hall = makeCard();
hall.config = {{
  mode: "sip_account",
  name: "Hall",
  endpoint_id: "hall",
  device_id: "device-hall",
}};
hall._rosterEntries = [{{
  id: "desk", name: "Desk", enabled: true, metadata: {{}},
}}];
acceptPhoneSnapshot(hall, {{
  endpoint_id: "hall",
  device_id: "device-hall",
  state: "idle",
  sequence: 1,
}});
hall._render();
assert.equal(hall._els.callBtn.disabled, true);
const blockedActionCount = serviceCalls.length;
await hall._startCall();
assert.equal(serviceCalls.length, blockedActionCount);
assert.match(hall._errorMsg, /already handling another phone call/i);
acceptPhoneSnapshot(hall, {{
  endpoint_id: "hall",
  device_id: "device-hall",
  state: "ringing",
  direction: "incoming",
  call_id: "hall-call",
  caller: "Door",
  sequence: 2,
}});
hall._render();
assert.equal(hall._els.answerBtn.disabled, true);
await hall._answer();
assert.equal(serviceCalls.length, blockedActionCount);
engine.releaseLocalMedia("kitchen-call", "kitchen");

// A failed outbound service request must not erase the selected phone. The
// real engine rejects an empty endpoint before sending another service call.
const failedStart = makeCard();
failedStart.config = {{ mode: "sip_account", device_id: "device-casa" }};
acceptPhoneSnapshot(failedStart, {{
  endpoint_id: "browser:casa", device_id: "device-casa", state: "idle",
  name: "Casa", capabilities: ["audio", "video"], sequence: 1,
}});
const failedStartSnapshot = failedStart._accountSnapshot;
const priorStartAccount = engine.startAccountCall;
const startAttempts = [];
engine.startAccountCall = async (target, session, options) => {{
  startAttempts.push({{ target, session, options }});
  throw new Error("could not start SIP call to Waveshare P4 Touch");
}};
await failedStart._startCall("Waveshare P4 Touch");
assert.match(failedStart._errorMsg, /could not start SIP call to Waveshare P4 Touch/);
assert.equal(failedStart._accountSnapshot, failedStartSnapshot);
assert.equal(failedStart._getAccountEndpointId(), "browser:casa");
assert.equal(failedStart._starting, false);
assert.equal(engine.mediaIntent, null);
assert.equal(engine.localMediaResources.size, 0);
await failedStart._startCall("Another endpoint");
assert.equal(startAttempts.length, 2, "Retry must reach the call service again");
assert.equal(startAttempts[0].options.receiveVideo, true, "A normal call accepts the peer camera without a second action");
assert.equal(startAttempts[0].options.sendVideo, false, "Receiving video must not enable the local camera");
assert.deepEqual(startAttempts.map(item => item.options.endpoint_id), ["browser:casa", "browser:casa"]);
assert.deepEqual(startAttempts.map(item => item.options.device_id), ["device-casa", "device-casa"]);
assert.equal(engine.mediaIntent, null);
assert.doesNotMatch(failedStart._errorMsg, /already handling another phone call/);
engine.startAccountCall = priorStartAccount;

// The page-level reservation is atomic across awaits: two cards cannot both
// answer after observing an initially free engine.
const kitchenRace = makeCard();
kitchenRace.config = {{
  mode: "sip_account", device_id: "device-kitchen",
}};
acceptPhoneSnapshot(kitchenRace, {{
  endpoint_id: "kitchen", device_id: "device-kitchen", state: "ringing",
  direction: "incoming", call_id: "race-kitchen", caller: "Door", sequence: 1,
}});
const hallRace = makeCard();
hallRace.config = {{
  mode: "sip_account", device_id: "device-hall",
}};
acceptPhoneSnapshot(hallRace, {{
  endpoint_id: "hall", device_id: "device-hall", state: "ringing",
  direction: "incoming", call_id: "race-hall", caller: "Door", sequence: 1,
}});
let releaseRaceLookup, enterRacePreparation;
const racePreparation = new Promise(resolve => {{enterRacePreparation=resolve;}});
const originalRacePreparation = engine.prepareAudioCall;
engine.prepareAudioCall = async () => {{
  enterRacePreparation();
  await new Promise(resolve => {{releaseRaceLookup=resolve;}});
}};
const answerRaceCount = serviceCalls.length;
const pendingKitchenAnswer = kitchenRace._answer();
await racePreparation;
await hallRace._answer();
assert.equal(serviceCalls.length, answerRaceCount);
assert.match(hallRace._errorMsg, /already handling another phone call/i);
releaseRaceLookup();
await pendingKitchenAnswer;
engine.prepareAudioCall = originalRacePreparation;
assert.equal(serviceCalls.length, answerRaceCount + 1);
assert.equal(serviceCalls.at(-1)[2].call_id, "race-kitchen");
engine.releaseLocalMedia("race-kitchen", "kitchen");

// A rejected Answer must release only the claim created by that operation.
// Otherwise every other logical phone in the page stays blocked even though
// no media WebSocket was ever attached.
const rejectedAnswer = makeCard();
rejectedAnswer.config = {{
  mode: "sip_account", endpoint_id: "patio", device_id: "device-patio",
}};
acceptPhoneSnapshot(rejectedAnswer, {{
  endpoint_id: "patio", device_id: "device-patio", state: "ringing",
  direction: "incoming", call_id: "reject-patio", caller: "Door", sequence: 1,
}});
rejectedAnswer._hass.callService = async () => {{
  throw new Error("answer rejected");
}};
await rejectedAnswer._answer();
assert.match(rejectedAnswer._errorMsg, /answer rejected/i);
assert.equal(engine.hasLocalMedia("reject-patio", "patio"), false);
const postFailureIntent = {{}};
assert.equal(engine.tryAcquireMediaIntent("hall", postFailureIntent), true);
assert.equal(engine.releaseMediaIntent(postFailureIntent), true);

// The same reservation covers outbound calls before the first WS reply has
// supplied a call-id to claim.
const startKitchen = makeCard();
startKitchen.config = {{
  mode: "sip_account", device_id: "device-kitchen",
}};
startKitchen._rosterEntries = [{{ id: "desk", name: "Desk", enabled: true, metadata: {{}} }}];
const startHall = makeCard();
startHall.config = {{
  mode: "sip_account", device_id: "device-hall",
}};
startHall._rosterEntries = [{{ id: "desk", name: "Desk", enabled: true, metadata: {{}} }}];
let releaseStartLookup, enterStartPreparation;
const startPreparation = new Promise(resolve => {{enterStartPreparation=resolve;}});
const originalStartPreparation = engine.prepareAudioCall;
engine.prepareAudioCall = async () => {{
  enterStartPreparation(); await new Promise(resolve => {{releaseStartLookup=resolve;}});
}};
acceptPhoneSnapshot(startKitchen, {{endpoint_id:"kitchen",device_id:"device-kitchen",state:"idle"}});
acceptPhoneSnapshot(startHall, {{endpoint_id:"hall",device_id:"device-hall",state:"idle"}});
const outboundRequests = [];
engine.startAccountCall = async (target, session) => {{
  outboundRequests.push([target, session]);
  return {{
    state: "calling", call_id: "start-kitchen", endpoint_id: session.endpoint_id,
    sequence: 1,
  }};
}};
const pendingKitchenStart = startKitchen._startCall();
await startPreparation;
await startHall._startCall();
assert.equal(outboundRequests.length, 0);
assert.match(startHall._errorMsg, /already handling another phone call/i);
releaseStartLookup();
await pendingKitchenStart;
engine.prepareAudioCall = originalStartPreparation;
assert.equal(outboundRequests.length, 1);
assert.equal(outboundRequests[0][1].endpoint_id, "kitchen");
assert.equal(outboundRequests[0][1].microphone_anti_alias, true);
engine.releaseLocalMedia("start-kitchen", "kitchen");

// A Device-only card resolves its internal endpoint from the backend before
// starting media, without persisting that endpoint in card configuration.
const deviceOnlyOutbound = makeCard();
deviceOnlyOutbound.config = {{ mode: "sip_account", device_id: "device-kitchen" }};
deviceOnlyOutbound._getDeviceInfo = async () => ({{
  device_id: "device-kitchen", endpoint_id: "kitchen", browser_client: true,
}});
deviceOnlyOutbound._rosterEntries = [{{
  id: "desk", name: "Desk", enabled: true, metadata: {{}},
}}];
let deviceOnlyStart;
engine.startAccountCall = async (target, session, options) => {{
  deviceOnlyStart = {{ target, session, options }};
  return {{
    state: "calling", call_id: "endpoint-only", endpoint_id: "kitchen", sequence: 1,
  }};
}};
await deviceOnlyOutbound._startCall();
assert.equal(deviceOnlyStart.session.endpoint_id, "kitchen");
assert.equal(deviceOnlyStart.session.device_id, "device-kitchen");
engine.releaseLocalMedia("endpoint-only", "kitchen");

// An audio-only roster target must never initialize the browser camera. The
// backend already suppresses video in SDP; doing the same before getUserMedia
// prevents needless camera/driver work while calling ESPHome endpoints.
const audioOnly = makeCard();
audioOnly._rosterEntries = [{{
  id: "waveshare-s3", name: "Waveshare S3 Audio", enabled: true,
  metadata: {{ endpoint_kind: "esphome", capabilities: ["audio", "dtmf"] }},
}}];
audioOnly._accountSnapshot = {{
  state: "idle", capabilities: ["audio", "video"],
  video_camera_send_enabled: true,
  send_video: true,
}};
engine.videoCameraEnabled = true;
let audioOnlyStart;
engine.startAccountCall = async (target, session, options) => {{
  audioOnlyStart = {{ target, session, options }};
  return {{ state: "calling", call_id: "audio-only", sequence: 1 }};
}};
const cameraChecksBeforeAudioOnly = cameraPermissionChecks;
await audioOnly._startCall();
assert.equal(audioOnlyStart.target.id, "waveshare-s3");
assert.equal(audioOnlyStart.options.callee, "waveshare-s3");
assert.equal(audioOnlyStart.options.sendVideo, false);
assert.equal(cameraPermissionChecks, cameraChecksBeforeAudioOnly);
engine.releaseLocalMedia("audio-only", "default");

// Labels stay readable while selection and calls retain a public account address.
const duplicateNames = makeCard();
duplicateNames._rosterEntries = [
  {{id:"alice",name:"Kitchen",extension:"201",enabled:true,metadata:{{endpoint_kind:"sip_account",local_ha:true}}}},
  {{id:"bob",name:"Kitchen",extension:"202",enabled:true,metadata:{{endpoint_kind:"sip_account",local_ha:true}}}},
];
duplicateNames._accountDestination = "bob";
const duplicateSelect = new FakeElement();
Card.prototype._renderAccountDestinationSelect.call(duplicateNames,duplicateSelect);
assert.equal(duplicateSelect.children.map(option=>option.value).join(","),"alice,bob");
assert.equal(duplicateSelect.children.map(option=>option.textContent).join(","),"Kitchen,Kitchen");
assert.equal(duplicateNames._getAccountTargetDevice().id,"bob");
await duplicateNames._startCall();
assert.equal(audioOnlyStart.target.id,"bob");
assert.equal(audioOnlyStart.options.callee,"bob");
duplicateNames._accountDestination = "Kitchen";
assert.equal(duplicateNames._getAccountTargetDevice(),null,"An ambiguous saved label cannot choose the first account");
duplicateNames._rosterEntries.pop();
assert.equal(duplicateNames._getAccountTargetDevice().id,"alice","Unique saved display aliases remain compatible");

// The local Call action may publish only the backend's provisional result.
// It must not optimistically promote the card to in_call.
const outbound = makeCard();
outbound._hass = {{...sharedHass, connection:{{}}}};
engine._hass = outbound._hass;
outbound._rosterEntries = [{{
  id: "home-ha",
  name: "Home HA",
  enabled: true,
  metadata: {{}},
}}];
let outboundStart;
engine.startAccountCall = async (target, session, options) => {{
  outboundStart = {{ target, session, options }};
  outbound._hass.callWS = async () => ({{ ...base, state: "calling", sequence: 1 }});
  return {{ success:true, call_id:base.call_id }};
}};
await outbound._startCall();
assert.equal(outboundStart.target.name, "Home HA");
assert.equal(outboundStart.options.callee, "Home HA");
assert.equal(outbound._accountSnapshot.state, "calling");
outbound._render();
assert.equal(outbound._els.statusText.textContent, "Calling Home HA...");
// Lovelace recreating the element is not a user cancellation.  The
// page-level engine must keep the outbound SIP transaction alive so the
// replacement card can adopt it while it is calling or ringing.
assert.equal(outboundStart.options.shouldAbort(), false);
outbound.isConnected = false;
outbound.disconnectedCallback();
assert.equal(outboundStart.options.shouldAbort(), false);

// A service acknowledgement is not a complete phone-state snapshot.
const acknowledged = makeCard();
acknowledged.config.device_id = "device-office";
acknowledged._accountSnapshot = {{...base, state:"idle", send_video:true, capabilities:["audio","video"]}};
acknowledged._ensureBrowserAudioPath = () => {{}};
let stateReads=0;
let acknowledgedStarted=false;
acknowledged._hass.connection={{sendMessagePromise:async request=>{{
 assert.equal(request.type,"voip_stack/account_state");
 if (!acknowledgedStarted) return {{...base,state:"idle",call_id:"",send_video:true,capabilities:["audio","video"]}};
 stateReads++;
 return {{...base, state:"remote_ringing", callee:"426", peer_name:"426", send_video:true,
  capabilities:["audio","video"], sequence:10}};
}}}};
acknowledged._hass.callWS = request => acknowledged._hass.connection.sendMessagePromise(request);
engine._hass = acknowledged._hass;
acknowledged._accountKeypadOpen = true;
acknowledged._accountManualTarget = "426";
engine.startAccountCall=async(target, session, options)=>{{
 assert.equal(target.name, "426");
 assert.equal(target.manual, true);
 assert.equal(options.callee, "426");
 assert.equal(acknowledged._accountKeypadOpen, false);
 acknowledgedStarted=true;
 return {{schema_version:2,success:true,call_id:base.call_id,
  state:"remote_ringing",destination:"426",device_id:"device-office"}};
}};
await acknowledged._startCall();
assert.equal(acknowledged._accountKeypadOpen, false);
assert.equal(acknowledged._accountManualTarget, "426");
assert.equal(stateReads,1);
assert.equal(acknowledged._getDestination(),"426");
assert.equal(acknowledged._accountSnapshot.send_video,true);
acceptPhoneSnapshot(acknowledged, {{...acknowledged._accountSnapshot,state:"in_call",sequence:11}});
context.requestAnimationFrame = callback => callback();
acknowledged._toggleKeypad();
assert.equal(acknowledged._accountKeypadOpen, true);
acceptPhoneSnapshot(acknowledged, {{...acknowledged._accountSnapshot,state:"in_call",sequence:12}});
assert.equal(acknowledged._accountKeypadOpen, true);

assert.deepEqual(acknowledged._accountSnapshot.capabilities,["audio","video"]);

// Transfer reuses the destination UI without sending DTMF or changing preferences.
const transfer = makeCard();
transfer.config.device_id = "phone-device";
transfer._accountSnapshot = {{...base, state:"in_call",call_id:"transfer-original"}};
transfer._accountTargets=()=>[{{id:"desk_1",username:"desk_1",endpoint_kind:"sip_account",device_id:"desk",name:"Studio"}}];
transfer._els.transferBtn=new FakeElement();
transfer._els.transferHangupBtn=new FakeElement();
transfer._toggleTransfer();
assert.equal(transfer._els.callBtn.textContent,"Transfer");
assert.equal(transfer._els.callBtn.hidden,false);
assert.equal(transfer._els.hangupBtn.hidden,true);
assert.equal(transfer._els.transferHangupBtn.hidden,false);
transfer._toggleKeypad();
transfer._pressKeypadKey("4");transfer._pressKeypadKey("2");
assert.equal(transfer._manualTarget(),"42");
assert.equal(transfer._els.keypadInput.hidden,false);
let transferRequests=[];
transfer._hass.callWS=async request=>{{transferRequests.push(request);return {{response:{{success:false,status:486}}}}}};
await transfer._submitTransfer();
assert.equal(transferRequests[0].service,"transfer");
assert.equal(transferRequests[0].service_data.call_id,"transfer-original");
assert.equal(transferRequests[0].service_data.destination,"42");
assert.ok(transfer._transferDraft);
assert.equal(transfer._accountSnapshot.state,"in_call");
transfer._toggleKeypad();
assert.equal(transfer._els.callBtn.disabled,true);
transfer._setAccountTarget("desk_1");
transfer._hass.callWS=async request=>{{transferRequests.push(request);return {{response:{{success:true}}}}}};
await transfer._submitTransfer();
assert.equal(transferRequests[1].service_data.destination,"desk_1");
assert.equal(transfer._transferDraft,null);
transfer._toggleTransfer();
transfer._toggleTransfer();
assert.equal(transfer._transferDraft,null);
transfer._toggleTransfer();
transfer._accountSnapshot={{...base,state:"idle",call_id:""}};
transfer._render();
assert.equal(transfer._transferDraft,null);
assert.equal(transfer._els.callBtn.textContent,"Call");
transfer._accountSnapshot = {{...base,state:"in_call",call_id:"old-transfer"}};
transfer._toggleTransfer();
assert.equal(transfer._els.callBtn.disabled,true);
transfer._setAccountTarget("desk_1");
let finishTransfer;
transfer._hass.callWS=()=>new Promise(resolve=>{{finishTransfer=resolve;}});
const pendingTransfer=transfer._submitTransfer();
const oldDraft=transfer._transferDraft;
await transfer._submitTransfer();
assert.equal(transfer._transferDraft,oldDraft);
transfer._accountSnapshot={{...base,state:"in_call",call_id:"next-call"}};
transfer._render();
finishTransfer({{response:{{success:false,status:486}}}});
await pendingTransfer;
assert.equal(transfer._errorMsg,"");
assert.equal(transfer._accountSnapshot.call_id,"next-call");
assert.equal(transfer._transferDraft,null);


// The backend owns the negotiated video parking capability. Missing/false
// capability still protects browser-local media that cannot be parked.
const videoParking = makeCard();
videoParking.config.device_id = "video-parking-device";
videoParking._els.parkBtn = new FakeElement();
videoParking._els.parkingNotice = new FakeElement();
videoParking._accountSnapshot = {{...base,state:"in_call",call_id:"video-parking-call",
  device_id:"stale-snapshot-device",parking:{{enabled:true}},video_active:true}};
for (const parking of [{{enabled:true}}, {{enabled:true,video_supported:false}}]) {{
  videoParking._accountSnapshot.parking = parking;
  videoParking._render();
  assert.equal(videoParking._els.parkBtn.hidden, false);
  assert.equal(videoParking._els.parkBtn.disabled, true);
  assert.equal(videoParking._els.parkBtn.title, "Parking requires an audio-only call");
}}
videoParking._accountSnapshot.parking.video_supported = true;
videoParking._render();
assert.equal(videoParking._els.parkBtn.hidden, false);
assert.equal(videoParking._els.parkBtn.disabled, false,
  "A backend-supported established video call must expose Park");
assert.equal(videoParking._els.parkBtn.title, "Park call");
let finishVideoParking;
const videoParkRequests = [];
videoParking._hass.callWS = request => {{
  videoParkRequests.push(request);
  return new Promise(resolve => {{ finishVideoParking = resolve; }});
}};
const pendingVideoParking = videoParking._parkCall();
assert.equal(videoParking._els.parkBtn.disabled, true);
await videoParking._parkCall();
assert.equal(videoParkRequests.length, 1);
assert.deepEqual(JSON.parse(JSON.stringify(videoParkRequests[0])), {{
  type:"call_service",domain:"voip_stack",service:"park",
  service_data:{{device_id:"video-parking-device",call_id:"video-parking-call"}},return_response:true,
}});
assert.equal(videoParking._accountSnapshot.call_id,"video-parking-call");
finishVideoParking({{response:{{slot:"701",call_id:"retained-video-call",generation:1}}}});
await pendingVideoParking;
assert.equal(videoParking._parkingBusy, false);
assert.equal(videoParking._els.parkBtn.disabled, false);
videoParking._accountSnapshot.parking.unavailable_reason = "address_conflict";
videoParking._render();
assert.equal(videoParking._els.parkBtn.disabled, true);
assert.equal(videoParking._els.parkBtn.title, "Configure parking in VoIP Stack settings");
videoParking._accountSnapshot.parking = {{enabled:true}};
videoParking._accountSnapshot.video_active = false;
videoParking._render();
assert.equal(videoParking._els.parkBtn.disabled, false);

// Early media does not start the duration clock. The final answer starts a
// ticking clock even when the media path already opened for a selected 183.
const earlyDuration = makeCard();
const realDateNow = Date.now;
const realSetInterval = context.setInterval;
const realClearInterval = context.clearInterval;
let durationTick = null;
let durationClock = 1800000000;
let durationMonotonic = 1000;
context.performance = {{now: () => durationMonotonic}};
Date.now = () => durationClock * 1000;
context.setInterval = callback => {{ durationTick = callback; return 123456; }};
context.clearInterval = () => {{ durationTick = null; }};
try {{
  const earlyCall = {{...base,call_id:"early-duration",early_media:true,
    state:"remote_ringing",connected_at:0,connected_elapsed:0,can_attach_media:true,media_owner:"self",sequence:1}};
  assert.equal(acceptPhoneSnapshot(earlyDuration, earlyCall),true);
  earlyDuration._render();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:00");
  assert.equal(Boolean(earlyDuration._videoDurationTimer),false);
  durationClock += 20;
  assert.equal(acceptPhoneSnapshot(earlyDuration, {{...earlyCall,
    state:"in_call",early_media:false,connected_at:durationClock + 3600,connected_elapsed:0,sequence:2}}),true);
  earlyDuration._render();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:00");
  assert.equal(typeof durationTick,"function");
  durationMonotonic += 7000;
  durationTick();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:07");
  assert.equal(earlyDuration._els.audioCallDuration.textContent,"00:07");
  acceptPhoneSnapshot(earlyDuration, {{...earlyCall,state:"held",
    connected_at:durationClock + 3600,connected_elapsed:6,sequence:3}});
  durationMonotonic += 2000;
  durationTick();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:08");
  const partialHeld = {{...earlyCall,state:"held",connected_at:0,sequence:4}};
  delete partialHeld.connected_elapsed;
  acceptPhoneSnapshot(earlyDuration, partialHeld);
  earlyDuration._render();
  durationMonotonic += 1000;
  durationTick();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:09");
  const reconnectedDuration = makeCard();
  acceptPhoneSnapshot(reconnectedDuration, {{...earlyCall,state:"in_call",
    connected_at:durationClock + 3600,connected_elapsed:40,sequence:4}});
  durationMonotonic += 2000;
  assert.equal(reconnectedDuration._formatVideoCallDuration(),"00:42");
  acceptPhoneSnapshot(earlyDuration, {{...earlyCall,call_id:"new-early-duration",sequence:6}});
  earlyDuration._render();
  assert.equal(earlyDuration._els.hangupDuration.textContent,"00:00");
  assert.equal(Boolean(earlyDuration._videoDurationTimer),false);
}} finally {{
  earlyDuration._syncVideoDurationTimer(false);
  Date.now = realDateNow;
  context.setInterval = realSetInterval;
  context.clearInterval = realClearInterval;
}}

// An account observed from HA retains the same duration UI when a native SIP
// Contact owns media. The existing timer updates its text without a rerender.
const sipDurationObserver = makeCard();
acceptPhoneSnapshot(sipDurationObserver, {{
  endpoint_id: "casa", device_id: "device-casa", call_id: "shared-sip-winner",
  state: "in_call", direction: "incoming", peer_name: "Fanvil X3U Pro",
  connected_at: Date.now() / 1000 - 65, can_attach_media: false, sequence: 3,
}});
sipDurationObserver._render();
assert.equal(sipDurationObserver._els.hangupBtn.hidden, false);
assert.equal(sipDurationObserver._els.audioCallSummary.hidden, false);
assert.equal(sipDurationObserver._els.audioCallDuration.textContent, "01:05");
assert.ok(sipDurationObserver._videoDurationTimer);
sipDurationObserver._render = () => {{ throw new Error("duration tick rerendered the card"); }};
sipDurationObserver._accountSnapshot.connected_at -= 1;
sipDurationObserver._updateCallDuration();
assert.equal(sipDurationObserver._els.audioCallDuration.textContent, "01:06");
sipDurationObserver._syncVideoDurationTimer(false);

// Hold is an established presentation for native observers and browser owners.
// It retains its clock, Hangup and media ownership until the actual terminal.
for (const localMedia of [false, true]) {{
  const heldCard = makeCard();
  const clock = Date.now() / 1000 - 65;
  const heldBase = {{endpoint_id:"casa", device_id:"device-casa", call_id:"held-card",
    state:"in_call", direction:"incoming", connected_at:clock, can_attach_media:localMedia,
    can_control:true, sequence:10, revision:1}};
  acceptPhoneSnapshot(heldCard, heldBase);
  if (localMedia) engine.retainLocalMedia("held-card", "casa");
  const beforeHoldEvents = engineEvents.length;
  acceptPhoneSnapshot(heldCard, {{...heldBase,state:"held",revision:2}});
  heldCard._render();
  assert.equal(heldCard._accountSnapshot.state,"held");
  assert.equal(heldCard._accountSnapshot.connected_at,clock);
  assert.equal(heldCard._els.hangupBtn.hidden,false);
  assert.equal(heldCard._els.callBtn.hidden,true);
  assert.equal(heldCard._els.audioCallSummary.hidden,false);
  assert.equal(heldCard._els.audioCallDuration.textContent,"01:05");
  assert.equal(heldCard._lastEndInfo,null);
  assert.equal(engineEvents.length,beforeHoldEvents);
  if (localMedia) assert.equal(engine.hasLocalMedia("held-card","casa"),true);
  acceptPhoneSnapshot(heldCard, {{...heldBase,revision:3}});
  heldCard._render();
  assert.equal(heldCard._els.hangupBtn.hidden,false);
  assert.equal(heldCard._els.audioCallSummary.hidden,false);
  assert.equal(heldCard._accountSnapshot.connected_at,clock);
  heldCard._syncVideoDurationTimer(false);
  engine.releaseLocalMedia("held-card","casa");
}}

// Provisional SIP responses never render as an answered call. Only the
// authoritative final state can switch the card to "In Call".
assert.equal(acceptPhoneSnapshot(card, {{ ...base, state: "calling", sequence: 1 }}), true);
card._render();
assert.equal(card._els.statusText.textContent, "Calling Home HA...");
assert.equal(card._els.hangupBtn.hidden, false);
assert.equal(card._els.answerBtn.hidden, true);

assert.equal(acceptPhoneSnapshot(card, {{ ...base, state: "remote_ringing", sequence: 2 }}), true);
card._render();
assert.equal(card._els.statusText.textContent, "Home HA is ringing...");
assert.equal(card._els.hangupState.textContent, "Ringing");
assert.equal(acceptPhoneSnapshot(card, {{ ...base, state: "calling", sequence: 1 }}), false);
assert.equal(card._accountSnapshot.state, "remote_ringing");

assert.equal(acceptPhoneSnapshot(card, {{ ...base, state: "in_call", sequence: 3 }}), true);
card._render();
assert.equal(card._els.statusText.textContent, "In Call: Home HA");
assert.equal(card._els.hangupState.textContent, "In call");
assert.equal(acceptPhoneSnapshot(card, {{ ...base, state: "remote_ringing", sequence: 2 }}), false);
assert.equal(card._accountSnapshot.state, "in_call");
assert.equal(acceptPhoneSnapshot(card, {{
  ...base, state: "idle", call_id: "old-call", sequence: 0, revision: 0,
}}), false);
assert.equal(acceptPhoneSnapshot(card, {{
  ...base, state: "idle", call_id: "", sequence: 0, revision: 0,
}}), false);
assert.equal(card._accountSnapshot.state, "in_call");
assert.equal(acceptPhoneSnapshot(card, {{
  ...base, state: "idle", call_id: base.call_id, sequence: 0, revision: 0,
}}), true);

// After HA restarts, a fresh endpoint query may legitimately have no terminal
// Call-ID history. Only an explicitly reconciled read of this card's old call
// may clear it; delayed pushes and reads for a different/new call stay blocked.
const resetView=makeCard();
acceptPhoneSnapshot(resetView, {{...base,state:"in_call",sequence:50}});
assert.equal(acceptPhoneSnapshot(resetView, {{...base,state:"idle",call_id:""}},
  {{authoritative:true,previousSnapshot:{{call_id:"another-call"}}}}),false);
resetView._starting=true;
const beforeReset=engine.accountStateFor(base);
let releaseResetCommand;
const blockedResetCommand = new Promise(resolve => {{releaseResetCommand=resolve;}});
const resetCommand = engine._phoneCommands.run({{...base,device_id:"reset-device",browser_client:true}},
  async () => blockedResetCommand);
assert.equal(acceptPhoneSnapshot(resetView, {{...base,state:"idle",call_id:""}},
  {{authoritative:true,previousSnapshot:beforeReset}}),false);
resetView._starting=false;
releaseResetCommand();
await resetCommand;
assert.equal(acceptPhoneSnapshot(resetView, {{...base,state:"idle",call_id:""}},
  {{authoritative:true,previousSnapshot:beforeReset}}),true);
assert.equal(resetView._accountSnapshot.state,"idle");

// An ended call must retire every temporary presentation, including a service
// reply still pending in this card. Stale idle from a different call remains
// excluded by the identity/reconciliation witnesses directly above.
for (const phase of ["calling", "connecting", "remote_ringing", "ringing", "answering", "terminating"]) {{
  const endedView = makeCard();
  endedView._isAccountController = () => true;
  endedView._accountSnapshot = {{...base, state: phase, call_id: "end-presentation", sequence: 10}};
  endedView._starting = ["calling", "connecting", "answering"].includes(phase);
  endedView._stopping = phase === "terminating";
  endedView._render();
  assert.match(endedView._els.statusIndicator.className, /ringing|transitioning/);
  assert.equal(acceptPhoneSnapshot(endedView, {{...base, state: "idle", call_id: "end-presentation", sequence: 11}}), true);
  endedView._render();
  assert.equal(endedView._starting, false);
  assert.equal(endedView._stopping, false);
  assert.equal(endedView._els.statusIndicator.className, "status-indicator idle");
  assert.equal(endedView._els.answerBtn.hidden, true);
  assert.equal(endedView._els.declineBtn.hidden, true);
  assert.equal(endedView._els.hangupBtn.hidden, true);
  assert.equal(endedView._els.callBtn.hidden, false);
}}

// Pressing Answer sends the exact call service but does not invent an
// in-call state before the backend publishes a final 200/answer snapshot.
const incoming = makeCard();
acceptPhoneSnapshot(incoming, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "ringing",
  direction: "incoming",
  call_id: "incoming-A",
  caller: "Door",
  peer_name: "Door",
  sequence: 1,
}});
incoming._accountKeypadOpen = true;
await incoming._answer();
assert.equal(incoming._accountKeypadOpen, false);
assert.equal(incoming._accountSnapshot.state, "ringing");
assert.equal(audioPermissionChecks > 0, true);
assert.equal(cameraPermissionChecks, 0);
assert.equal(JSON.stringify(serviceCalls.at(-1)), JSON.stringify([
  "voip_stack",
  "answer",
  {{ device_id: "device-office", call_id: "incoming-A", send_video: false }},
]));
engine.releaseLocalMedia("incoming-A", "browser:office");

// A browser without getUserMedia must not answer the SIP dialog and then
// compensate with BYE. The call remains ringing and the card explains why.
const unsupportedMedia = makeCard();
acceptPhoneSnapshot(unsupportedMedia, {{
  endpoint_id: "browser:unsupported", device_id: "device-unsupported",
  state: "ringing", direction: "incoming", call_id: "unsupported-A",
  caller: "Dahua", sequence: 1,
}});
engine.prepareAudioCall = async () => {{
  throw new Error("Microphone access is unavailable in this browser or Home Assistant app.");
}};
const unsupportedServiceCount = serviceCalls.length;
await unsupportedMedia._answer();
assert.equal(serviceCalls.length, unsupportedServiceCount + 1);
assert.equal(serviceCalls.at(-1)[1], "decline");
assert.equal(serviceCalls.at(-1)[2].decline_reason, "media_incompatible");
assert.equal(unsupportedMedia._accountSnapshot.state, "ringing");
assert.match(unsupportedMedia._errorMsg, /Microphone access is unavailable/);
assert.equal(engine.hasLocalMedia("unsupported-A", "browser:unsupported"), false);
engine.prepareAudioCall = async () => {{ audioPermissionChecks++; return true; }};
acceptPhoneSnapshot(incoming, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "answering",
  direction: "incoming",
  call_id: "incoming-A",
  caller: "Door",
  peer_name: "Door",
  sequence: 2,
}});
incoming._render();
assert.equal(incoming._els.statusText.textContent, "Answering Door...");
acceptPhoneSnapshot(incoming, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "in_call",
  direction: "incoming",
  call_id: "incoming-A",
  caller: "Door",
  peer_name: "Door",
  sequence: 3,
}});
incoming._render();
assert.equal(incoming._els.statusText.textContent, "In Call: Door");

// If a different call replaces the ring while device lookup is pending, the
// stale Answer operation is discarded and cannot answer the new call.
const race = makeCard();
acceptPhoneSnapshot(race, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "ringing", direction: "incoming", call_id: "race-A", caller: "A", sequence: 1,
}});
let releaseLookup;
race._getDeviceInfo = () => new Promise((resolve) => {{ releaseLookup = resolve; }});
const pendingAnswer = race._answer();
await Promise.resolve();
acceptPhoneSnapshot(race, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "ringing", direction: "incoming", call_id: "race-B", caller: "B", sequence: 1,
}});
const serviceCount = serviceCalls.length;
releaseLookup({{ device_id: "account-default-device" }});
await pendingAnswer;
assert.equal(serviceCalls.length, serviceCount);
assert.equal(race._accountSnapshot.call_id, "race-B");

// The phone's no-answer route may commit while microphone/worklet preflight
// is still pending. The retired receiver must not send an Answer or Hangup.
const forwardedPreflight = makeCard();
forwardedPreflight.config.device_id = "device-casa";
const ringingCasa = {{
  endpoint_id: "browser:casa", device_id: "device-casa",
  state: "ringing", direction: "incoming", call_id: "local-deadline",
  caller: "Test", callee: "Casa", sequence: 10, revision: 3,
}};
acceptPhoneSnapshot(forwardedPreflight, ringingCasa);
const preflightCommands = [];
forwardedPreflight._hass.callService = async (...args) => preflightCommands.push(args);
let enterPreflight, releasePreflight;
const preflightEntered = new Promise(resolve => {{ enterPreflight = resolve; }});
const previousPrepareAudioCall = engine.prepareAudioCall;
engine.prepareAudioCall = async () => {{
  audioPermissionChecks++;
  enterPreflight();
  await new Promise(resolve => {{ releasePreflight = resolve; }});
  return true;
}};
const preparingAnswer = forwardedPreflight._answer();
await preflightEntered;
deliverPhoneSnapshot(forwardedPreflight, {{
  ...ringingCasa, state: "idle", terminal_reason: "forwarded",
  last_sip_event: "ROUTE_FORWARD", sequence: 11, revision: 4,
}});
releasePreflight();
await preparingAnswer;
assert.equal(preflightCommands.length, 0);
assert.equal(forwardedPreflight._accountSnapshot.state, "idle");
assert.equal(forwardedPreflight._starting, false);
assert.equal(engine.hasLocalMedia("local-deadline", "browser:casa"), false);
assert.equal(engine.mediaIntent, null);
engine.prepareAudioCall = previousPrepareAudioCall;

// The final local ringing check cannot reserve backend state. If voicemail
// wins after the request is sent, the rejection releases only Casa's intent;
// it must not compensate with Hangup or acquire the caller's application media.
const forwardedRequest = makeCard();
forwardedRequest.config.device_id = "device-casa";
acceptPhoneSnapshot(forwardedRequest, {{ ...ringingCasa, call_id: "local-in-flight" }});
const requestCommands = [];
let enterAnswerRequest, rejectAnswerRequest;
const answerRequestEntered = new Promise(resolve => {{ enterAnswerRequest = resolve; }});
forwardedRequest._hass.callService = async (...args) => {{
  requestCommands.push(args);
  assert.equal(args[1], "answer");
  enterAnswerRequest();
  await new Promise((_resolve, reject) => {{ rejectAnswerRequest = reject; }});
}};
const inFlightAnswer = forwardedRequest._answer();
await answerRequestEntered;
assert.equal(requestCommands.length, 1);
assert.equal(requestCommands[0][2].device_id, "device-casa");
assert.equal(requestCommands[0][2].call_id, "local-in-flight");
deliverPhoneSnapshot(forwardedRequest, {{
  ...ringingCasa, call_id: "local-in-flight", state: "idle",
  terminal_reason: "forwarded", last_sip_event: "ROUTE_FORWARD",
  sequence: 12, revision: 5,
}});
const lateAnswerError = new Error("call_id local-in-flight belongs to another phone endpoint");
rejectAnswerRequest(lateAnswerError);
await inFlightAnswer;
assert.equal(requestCommands.length, 1, "late Answer must not issue a compensating Hangup");
assert.equal(forwardedRequest._accountSnapshot.state, "idle");
assert.equal(forwardedRequest._starting, false);
assert.equal(forwardedRequest._errorMsg, lateAnswerError.message);
assert.equal(engine.hasLocalMedia("local-in-flight", "browser:casa"), false);
assert.equal(engine.hasLocalMedia("local-in-flight", "browser:test"), false);
assert.equal(engine.mediaIntent, null);

// Home Assistant may recreate the Lovelace element while an Answer request is
// in flight.  The page-level engine owns the media session, so the detached
// element must not compensate with a late hangup: the replacement card will
// adopt the same authoritative backend call.
const replacement = makeCard();
acceptPhoneSnapshot(replacement, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "ringing", direction: "incoming", call_id: "replace-A", caller: "Door", sequence: 1,
}});
let releaseAnswer;
const replacementCalls = [];
replacement._hass.callService = async (...args) => {{
  replacementCalls.push(args);
  if (args[1] === "answer") await new Promise((resolve) => {{ releaseAnswer = resolve; }});
}};
const pendingReplacementAnswer = replacement._answer({{ videoPermission: false }});
await new Promise(resolve => setImmediate(resolve));
assert.equal(replacementCalls.length, 1);
replacement._lifecycleGeneration++;
replacement.isConnected = false;
releaseAnswer();
await pendingReplacementAnswer;
assert.equal(JSON.stringify(replacementCalls), JSON.stringify([[
  "voip_stack",
  "answer",
  {{ device_id: "device-office", call_id: "replace-A", send_video: false }},
]]));

// Hangup is call-scoped and likewise waits for the backend terminal snapshot.
// Resume this earlier isolated UI scenario with its own authoritative store;
// the replacement scenario above belonged to a different simulated call.
engine.releaseLocalMedia("replace-A", "browser:office");
engine._snapshotStore.clear();
engine.rememberAccountState(incoming._accountSnapshot);
engine.active = true;
engine.callId = "incoming-A";
engine.accountCallId = "incoming-A";
incoming._loadAccountState = async () => {{}};
await incoming._hangup();
assert.equal(JSON.stringify(serviceCalls.at(-1)), JSON.stringify([
  "voip_stack",
  "hangup",
  {{ device_id: "device-office", call_id: "incoming-A" }},
]));

// A non-default phone keeps endpoint_id for subscriptions/media correlation,
// but every public action sends only its Home Assistant Device selector.
const testPhone = makeCard();
testPhone.config = {{
  mode: "sip_account", endpoint_id: "browser:test", device_id: "device-test",
}};
acceptPhoneSnapshot(testPhone, {{
  endpoint_id: "browser:test", device_id: "device-test", state: "in_call",
  direction: "outgoing", call_id: "test-to-ws3", peer_name: "WS3", sequence: 1,
}});
testPhone._loadAccountState = async () => {{}};
await testPhone._hangup();
assert.equal(JSON.stringify(serviceCalls.at(-1)), JSON.stringify([
  "voip_stack",
  "hangup",
  {{ device_id: "device-test", call_id: "test-to-ws3" }},
]));
assert.equal(incoming._accountSnapshot.state, "in_call");
acceptPhoneSnapshot(incoming, {{
  ...incoming._accountSnapshot,
  state: "idle",
  terminal_reason: "local_hangup",
  sequence: 4,
}});
incoming._render();
assert.equal(incoming._els.statusText.textContent, "Call with Door ended.");
assert.match(incoming._els.statusReason.textContent, /Local hangup/);

// A dialed extension or local logical-phone name identifies routing, not the
// remote participant shown after teardown.
const outgoingEnded = makeCard();
acceptPhoneSnapshot(outgoingEnded, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "idle", direction: "outgoing", call_id: "outgoing-ended",
  caller: "Casa", callee: "Waveshare S3 Audio",
  peer_name: "Waveshare S3 Audio", dialed_target: "1000",
  terminal_reason: "remote_hangup", sequence: 1,
}});
outgoingEnded._render();
assert.equal(
  outgoingEnded._els.statusText.textContent,
  "Call with Waveshare S3 Audio ended.",
);

const incomingEnded = makeCard();
acceptPhoneSnapshot(incomingEnded, {{
  endpoint_id: "browser:office", device_id: "device-office",
  state: "idle", direction: "incoming", call_id: "incoming-ended",
  caller: "Waveshare S3 Audio", callee: "Test", dialed_target: "Test",
  terminal_reason: "local_hangup", sequence: 1,
}});
incomingEnded._render();
assert.equal(
  incomingEnded._els.statusText.textContent,
  "Call with Waveshare S3 Audio ended.",
);

// A preferred SIP account has no fixed device_id in its Lovelace config.
// Terminal snapshots may omit both device identifiers, but must not turn the
// already-bound card into the unconfigured skeleton while showing the error.
const terminalWithoutDevice = makeCard();
acceptPhoneSnapshot(terminalWithoutDevice, {{
  endpoint_id: "browser:office", device_id: "device-office",
  session_device_id: "device-office", state: "in_call",
  direction: "outgoing", call_id: "terminal-no-device",
  peer_name: "Controlled peer", sequence: 1,
}});
terminalWithoutDevice._render();
assert.equal(terminalWithoutDevice._getConfigDeviceId(), "device-office");
assert.equal(terminalWithoutDevice._skeletonMode, "main");
acceptPhoneSnapshot(terminalWithoutDevice, {{
  endpoint_id: "browser:office", state: "idle",
  direction: "outgoing", call_id: "terminal-no-device",
  peer_name: "Controlled peer", terminal_reason: "sip_403", sequence: 2,
}});
terminalWithoutDevice._render();
assert.equal(terminalWithoutDevice._getConfigDeviceId(), "device-office");
assert.equal(terminalWithoutDevice._skeletonMode, "main");
assert.match(terminalWithoutDevice._els.statusText.textContent, /ended/i);
assert.match(terminalWithoutDevice._els.statusReason.textContent, /403/);

// The committed terminal snapshot identifies the participation being retired.
// The shared document runtime releases its exact local media ownership.
engine.active = true;
engine.endpointId = "default";
engine.callId = "remote-ended";
engine.rememberAccountState({{endpoint_id:"default",state:"in_call",call_id:"remote-ended",
  can_attach_media:true,media_owner:"self",sequence:4}});
engine.retainLocalMedia("remote-ended", "default");
const remoteEnded = makeCard();
acceptPhoneSnapshot(remoteEnded, {{
  endpoint_id: "default",
  state: "idle",
  call_id: "remote-ended",
  terminal_reason: "remote_hangup",
  sequence: 5,
}});
await Promise.resolve();
assert.equal(engine.hasLocalMedia("remote-ended", "default"), false);
assert.equal(engine.active, false);
assert.deepEqual(engineEvents.at(-1), ["close", "server_media_retired", "remote-ended"]);

// An idle projection without a call identity cannot cancel an inactive media
// preparation. No terminal event has identified that new attempt as ended.
engine.active = false;
engine.endpointId = "default";
engine.callId = "preparing-next";
engine.retainLocalMedia("preparing-next", "default");
const preparingNext = makeCard();
preparingNext._accountSnapshot = {{ endpoint_id: "default" }};
preparingNext._starting = true;
const beforeAnonymousIdle = engineEvents.length;
preparingNext._cleanupAfterTerminalSession({{ state: "idle", call_id: "" }});
await preparingNext._cleanupTask;
assert.equal(engine.localMediaCallIdFor("default"), "preparing-next");
assert.equal(preparingNext._starting, true);
assert.equal(engine.callId, "preparing-next");
assert.equal(engineEvents.length, beforeAnonymousIdle);

// A successor claims the endpoint before resumeSession starts its socket. A
// delayed terminal must preserve that claim, with or without engine identity yet.
for (const successorEngineCallId of ["inactive-successor", ""]) {{
  engine.callId = successorEngineCallId;
  engine.retainLocalMedia("inactive-successor", "default");
  const inactiveSuccessor = makeCard();
  inactiveSuccessor._accountSnapshot = {{ endpoint_id: "default" }};
  const beforeStaleTerminal = engineEvents.length;
  inactiveSuccessor._cleanupAfterTerminalSession({{ state: "idle", call_id: "retired-predecessor" }});
  await inactiveSuccessor._cleanupTask;
  assert.equal(engine.localMediaCallIdFor("default"), "inactive-successor");
  assert.equal(engine.callId, successorEngineCallId);
  assert.equal(engineEvents.length, beforeStaleTerminal);
}}

// The media WebSocket can close before the exact terminal snapshot arrives.
// Inactive audio does not by itself mean that the call identity was released.
engine.callId = "socket-closed-first";
engine.rememberAccountState({{endpoint_id:"default",state:"in_call",call_id:"socket-closed-first",
  can_attach_media:true,media_owner:"self",sequence:1}});
engine.retainLocalMedia("socket-closed-first", "default");
const socketClosedFirst = makeCard();
socketClosedFirst._accountSnapshot = {{ endpoint_id: "default" }};
const beforeExactTerminal = engineEvents.length;
acceptPhoneSnapshot(socketClosedFirst, {{endpoint_id:"default",state:"idle",call_id:"socket-closed-first",sequence:2}});
await socketClosedFirst._cleanupTask;
assert.equal(engine.localMediaCallIdFor("default"), "");
assert.equal(engine.callId, "");
assert.equal(engineEvents.length, beforeExactTerminal + 1);
assert.deepEqual(engineEvents.at(-1), ["close", "server_media_retired", "socket-closed-first"]);

// Media-engine failures are visible in the owning card instead of being
// console-only diagnostics.
const engineErrorCard = makeCard();
engine.endpointId = "";
engineErrorCard._engineErrorListener({{ detail: "Audio media update failed" }});
assert.match(engineErrorCard._errorMsg, /audio media update failed/i);

// A standards-valid audio fallback must still tell the user why the offered
// video stream was rejected instead of hiding the failure in backend logs.
const degradedVideo = makeCard();
    acceptPhoneSnapshot(degradedVideo, {{
  endpoint_id: "default", device_id: "account-default-device",
  state: "in_call", direction: "incoming", call_id: "video-degraded",
  peer_name: "Door", sequence: 1, video_requested: true,
  video_negotiated: false, video_status: "degraded",
  video_failure_reason: "local_video_resources_unavailable",
    }});
    degradedVideo._render();
    assert.equal(degradedVideo._els.statusReason.textContent, "");
    degradedVideo.config.show_extended_info = true;
    degradedVideo._render();
    assert.match(degradedVideo._els.statusReason.textContent, /Video unavailable/i);
assert.match(degradedVideo._els.statusReason.textContent, /allocate video media/i);

// Cancelling an outbound start before its reply has no call ID yet. Invalidate
// the start operation without issuing an unscoped terminal command.
const pendingStartCancel = makeCard();
pendingStartCancel._starting = true;
pendingStartCancel._loadAccountState = async () => {{}};
const beforePendingCancel = serviceCalls.length;
await pendingStartCancel._hangup();
assert.equal(serviceCalls.length, beforePendingCancel);
assert.equal(pendingStartCancel._starting, false);
assert.equal(pendingStartCancel._errorMsg, "");

// A rejected Hangup keeps the exact call claim and attached media available
// so the user can retry instead of silently becoming a spectator.
const rejectedHangup = makeCard();
acceptPhoneSnapshot(rejectedHangup, {{
  endpoint_id: "default", device_id: "account-default-device",
  state: "in_call", direction: "outgoing", call_id: "hangup-rejected",
  peer_name: "Desk", sequence: 1,
}});
engine.retainLocalMedia("hangup-rejected", "default");
engine.active = true;
engine.endpointId = "default";
engine.callId = "hangup-rejected";
const previousTerminate = engine.terminateAccountCall;
engine.terminateAccountCall = async () => {{ throw new Error("hangup denied"); }};
rejectedHangup._loadAccountState = async () => {{}};
await rejectedHangup._hangup();
assert.equal(engine.hasLocalMedia("hangup-rejected", "default"), true);
assert.match(rejectedHangup._errorMsg, /hangup denied/i);
engine.terminateAccountCall = previousTerminate;

// Mailbox shortcuts use the existing phone call and DTMF. A retained Call-ID
// in idle history must not be mistaken for a live call owned by someone else.
const mailbox = makeCard();
mailbox._render = () => {{}};
mailbox._renderMailbox = () => {{}};
mailbox._loadMailbox = async () => {{}};
mailbox._accountSnapshot = {{endpoint_id: "default", state: "in_call", call_id: "ordinary-call", generation: 7, can_control: true}};
let mailboxStarts = 0;
mailbox._startCall = async (destination) => {{
  mailboxStarts++;
  assert.equal(destination, "mailbox");
  mailbox._accountSnapshot = {{endpoint_id: "default", state: "in_call", call_id: "mailbox-call", generation: 8, can_control: true}};
  engine.callId = "mailbox-call";
  return {{state: "in_call", call_id: "mailbox-call", generation: 8}};
}};
await mailbox._mailboxMessage("message-id", false);
assert.equal(mailboxStarts, 0);
assert.match(mailbox._errorMsg, /current call/);
mailbox._accountSnapshot = {{endpoint_id: "default", state: "idle", call_id: "old-finished-call"}};
mailbox._accountManualTarget = "Desk";
mailbox._hass.callWS = async (request) => {{
  assert.equal(request.type, "voip_stack/voicemail/list");
  assert.equal(request.call_id, "mailbox-call");
  return {{messages: [{{id: "message-id"}}], selections: {{"message-id": "02#"}}}};
}};
const mailboxDigits = [];
let mailboxNotification;
let mailboxUnsubscribed = false;
let mailboxHungUp = false;
engine.sendDtmf = (digit, scope) => {{
  assert.equal(scope.endpoint_id, "default");
  assert.equal(scope.call_id, "mailbox-call");
  assert.equal(scope.generation, 8);
  mailboxDigits.push(digit);
  if (mailboxDigits.join("").endsWith("02#2") && mailboxNotification) mailboxNotification({{data: {{
    call_id: "mailbox-call", generation: 8, mailbox_id: "default", message_id: "message-id", operation: "deleted",
  }}}});
  return true;
}};
await mailbox._mailboxMessage("message-id", false);
assert.equal(mailboxStarts, 1);
assert.equal(mailboxDigits.join(""), "02#");
assert.equal(mailbox._accountManualTarget, "Desk");
mailbox._hass.connection = {{subscribeEvents: async (cb, type) => {{
  assert.equal(type, "voip_stack_voicemail_operation");
  mailboxNotification = cb;
  return () => {{mailboxUnsubscribed = true;}};
}}}};
mailbox._hangup = async () => {{mailboxHungUp = true;}};
await mailbox._mailboxMessage("message-id", true);
assert.equal(mailboxStarts, 1);
assert.equal(mailboxDigits.join(""), "02#02#2");
assert.equal(mailboxHungUp, true);
assert.equal(mailboxUnsubscribed, true);
assert.equal(mailbox._mailboxBusy, false);

const pagedMailbox = makeCard();
pagedMailbox._renderMailbox = () => {{}};
const offsets = [];
pagedMailbox._hass.callWS = async (request) => {{
  offsets.push(request.offset);
  return {{total: 3, messages: request.offset === 0 ? [{{id: "one"}}, {{id: "two"}}] : [{{id: "two"}}, {{id: "three"}}]}};
}};
await pagedMailbox._loadMailbox();
await pagedMailbox._loadMailbox(true);
assert.deepEqual(offsets, [0, 2]);
assert.equal(pagedMailbox._mailboxMessages.map((item) => item.id).join(","), "one,two,three");
assert.equal(pagedMailbox._mailboxOffset, 4);

// Every incoming offer preserves the Send Camera intention without opening
// optional camera capture before its required audio preparation and answer.
const originalCameraPreflight = engine.prepareVideoCameraPermission;
engine.setCameraSendPreference(true);
for (const [offered, permission, suppliedPermission, expectedChecks, expectedAnswer] of [
  [false, true, undefined, 0, true],
  [true, true, undefined, 0, true],
  [true, false, undefined, 0, true],
  [true, new Error("camera fixture failure"), undefined, 0, true],
  [false, true, false, 0, false],
  [false, true, true, 0, true],
]) {{
  engine.localMediaResources.clear();
  engine.active = false;
  engine.callId = "";
  engine.mediaIntent = null;
  const answer = makeCard();
  answer.config.device_id = "camera-preference-device";
  answer._accountSnapshot = {{
    endpoint_id: "camera-preference", device_id: "camera-preference-device",
    state: "ringing", direction: "incoming", call_id: `camera-${{offered}}-${{expectedAnswer}}`,
    capabilities: ["audio", "video"], video_offered: offered,
    video_camera_send_enabled: true, send_video: true,
  }};
  answer._loadAccountState = async () => {{}};
  answer._ensureBrowserAudioPath = () => {{}};
  const commands = [];
  answer._hass.callService = async (...args) => commands.push(args);
  let permissionChecks = 0;
  engine.prepareVideoCameraPermission = async () => {{
    permissionChecks++;
    if (permission instanceof Error) throw permission;
    return permission;
  }};
  await answer._answer(typeof suppliedPermission === "boolean"
    ? {{ videoPermission: suppliedPermission }} : {{}});
  assert.equal(permissionChecks, expectedChecks, "Optional camera acquisition cannot block the answer");
  assert.equal(answer._accountSnapshot.send_video, true, "Answer must preserve the logical phone preference");
  assert.equal(answer._starting, false);
  assert.equal(engine.mediaIntent, null);
  assert.equal(answer._errorMsg, "", "An unavailable optional camera cannot fail required audio control");
  assert.equal(commands.length, 1, "Answer must not persist a setting");
  assert.equal(commands[0][1], "answer");
  assert.equal(commands[0][2].send_video, expectedAnswer);
}}
engine.prepareVideoCameraPermission = originalCameraPreflight;
engine.localMediaResources.clear();
releaseActivityMonitor();

"""
    completed = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            "--input-type=module",
            "-e",
            script,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_card_model_normalises_roster_targets_and_media_capabilities() -> None:
    """Exercise the shared pure model used by both the card and its editor."""

    script = rf"""
import assert from "assert/strict";
import {{ pathToFileURL }} from "url";
const model = await import(pathToFileURL({json.dumps(str(CARD_MODEL))}));

assert.deepEqual(model.formatListFromMetadata("audio; video ;"), ["audio", "video"]);
assert.deepEqual(model.formatListFromMetadata(["audio", 8, ""]), ["audio", "8"]);
assert.deepEqual(model.formatListFromMetadata(null), []);
assert.equal(model.publicDialTarget({{device_id:"opaque-device",endpoint_id:"esphome:opaque"}}),"");
assert.equal(model.publicDialTarget({{id:"queue:opaque",metadata:{{virtual_endpoint:"queue"}}}}),"");
assert.equal(model.publicDisplayName({{name:"Kitchen",extension:"201"}}),"Kitchen");
for (const username of ["Meeting room", "réception", "接待", "desk+night"]) {{
  const row = {{id: username, name: "Studio", metadata: {{endpoint_kind: "sip_account", username}}}};
  assert.equal(model.publicDialTarget(row), username);
  assert.equal(model.publicDialTarget(model.targetFromRosterEntry(row)), username);
}}

const esp = model.targetFromRosterEntry({{
  id: "ws3",
  name: "Kitchen ESP",
  address: "192.0.2.10",
  port: 5060,
  metadata: {{
    endpoint_kind: " ESPHome ",
    capabilities: "audio;dtmf",
    sip_transport: "udp",
    audio_mode: "speaker_only",
    camera_entity_id: "camera.kitchen_esp",
    sip_video_codec: "",
  }},
}});
assert.equal(esp.route_id, "ws3");
assert.equal(esp.endpoint_kind, "esphome");
assert.deepEqual(esp.capabilities, ["audio", "dtmf"]);
assert.equal(esp.camera_entity_id, "camera.kitchen_esp");
assert.equal(esp.sip_video_codec, "");
assert.equal(model.targetFromRosterEntry({{metadata:{{sip_video_codec:null,capabilities:["audio","dtmf"]}}}}).sip_video_codec,null);
assert.equal(model.targetFromRosterEntry({{metadata:{{sip_video_codec:" JPEG "}}}}).sip_video_codec,"jpeg");
assert.equal(model.targetFromRosterEntry({{metadata:{{capabilities:["audio","video"]}}}}).sip_video_codec,undefined);


assert.equal(model.normaliseTransport("sip_tcp"), "TCP");
assert.equal(model.normaliseTransport(" UDP "), "UDP");
assert.equal(model.normaliseTransport("ws"), "");
assert.equal(model.normaliseAudioMode("mic_only"), "mic_only");
assert.equal(model.normaliseAudioMode("invalid"), "full_duplex");
assert.equal(model.audioModeLabel("speaker_only"), "SPK");
assert.equal(model.audioModeLabel("invalid"), "FULL");
assert.equal(model.formatCallDuration(100, 165), "01:05");
assert.equal(model.formatCallDuration(100, 3761), "1:01:01");
assert.equal(model.reasonKey("Remote Hangup"), "remote_hangup");
assert.equal(model.reasonKey("vendor failure"), "");
assert.equal(model.formatKnownReason("media-incompatible"), "Media incompatible");
assert.equal(model.formatEndReason({{ kind: "declined", reason: "No thanks", origin: "self" }}), "Local decline: \"No thanks\"");
assert.equal(model.formatEndReason({{ kind: "error", reason: "488", origin: "remote" }}), "Remote error (code 488)");
assert.equal(model.formatVideoFailureReason("remote_video_rejected"), "The remote endpoint rejected video.");
"""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_card_picker_suggests_only_primary_controllable_phone_entities() -> None:
    """Exercise the synchronous Home Assistant card-picker callback."""

    script = rf"""
import fs from "fs";
import vm from "vm";
import assert from "assert/strict";

const source = fs.readFileSync({json.dumps(str(CARD))}, "utf8");
const {{ LEGACY_ACCOUNT_DEVICE_MODEL }} = await import({json.dumps(CARD.with_name("voip-stack-legacy-migration.js").as_uri())});
const registration = source.slice(source.indexOf("window.customCards ="));
const window = {{ customCards: [] }};
vm.runInNewContext(registration, {{ window, LEGACY_ACCOUNT_DEVICE_MODEL }});
const suggest = window.customCards[0].getEntitySuggestion;

const hass = {{
  entities: {{
    "sensor.default_call_state": {{ platform: "voip_stack", device_id: "device-default" }},
    "sensor.casa_call_state": {{ platform: "voip_stack", device_id: "device-casa", translation_key: "phone_endpoint_call_state" }},
    "sensor.ws3_call_state": {{ platform: "voip_stack", device_id: "device-ws3", translation_key: "phone_endpoint_call_state" }},
    "sensor.new_phone_call_state": {{ platform: "voip_stack", device_id: "device-new", translation_key: "phone_endpoint_call_state" }},
    "sensor.new_esp_call_state": {{ platform: "voip_stack", device_id: "device-new-esp", translation_key: "phone_endpoint_call_state" }},
    "sensor.mobile_call_state": {{ platform: "voip_stack", device_id: "device-mobile", translation_key: "phone_endpoint_call_state" }},
    "sensor.casa_endpoint": {{ platform: "voip_stack", device_id: "device-casa", translation_key: "phone_endpoint_connectivity" }},
    "switch.casa_dnd": {{ platform: "voip_stack", device_id: "device-casa", translation_key: "phone_endpoint_dnd" }},
    "sensor.foreign_call_state": {{ platform: "other", device_id: "device-foreign" }},
    "sensor.voip_phonebook": {{ platform: "voip_stack" }},
  }},
  devices: {{
    "device-default": {{ model: LEGACY_ACCOUNT_DEVICE_MODEL }},
    "device-casa": {{ model: LEGACY_ACCOUNT_DEVICE_MODEL }},
    "device-ws3": {{ model: "ESP32-S3" }},
    "device-new": {{ model: LEGACY_ACCOUNT_DEVICE_MODEL }},
    "device-new-esp": {{ model: "ESP32-S3" }},
    "device-mobile": {{ model: "SIP account" }},
  }},
  states: {{
    "sensor.default_call_state": {{ attributes: {{ endpoint_id: "default", endpoint_kind: "browser" }} }},
    "sensor.casa_call_state": {{ attributes: {{ endpoint_id: "browser:casa", endpoint_kind: "browser" }} }},
    "sensor.ws3_call_state": {{ attributes: {{ endpoint_id: "esphome:ws3", endpoint_kind: "esphome" }} }},
    "sensor.new_phone_call_state": {{ state: "unavailable", attributes: {{}} }},
    "sensor.new_esp_call_state": {{ state: "unavailable", attributes: {{}} }},
    "sensor.mobile_call_state": {{ attributes: {{ endpoint_id: "sip:mobile", endpoint_kind: "sip_account" }} }},
    "sensor.casa_endpoint": {{ attributes: {{ endpoint_id: "browser:casa", endpoint_kind: "browser" }} }},
    "switch.casa_dnd": {{ attributes: {{ endpoint_id: "browser:casa", endpoint_kind: "browser" }} }},
    "sensor.foreign_call_state": {{ attributes: {{ endpoint_id: "browser:foreign", endpoint_kind: "browser" }} }},
    "sensor.voip_phonebook": {{ attributes: {{}} }},
  }},
}};

assert.deepEqual(
  JSON.parse(JSON.stringify(suggest(hass, "sensor.default_call_state"))),
  {{ config: {{ type: "custom:voip-stack-card", mode: "sip_account", device_id: "device-default" }} }},
);
assert.deepEqual(
  JSON.parse(JSON.stringify(suggest(hass, "sensor.casa_call_state"))),
  {{ config: {{ type: "custom:voip-stack-card", mode: "sip_account", device_id: "device-casa" }} }},
);
assert.deepEqual(
  JSON.parse(JSON.stringify(suggest(hass, "sensor.ws3_call_state"))),
  {{ config: {{ type: "custom:voip-stack-card", mode: "esp_mirror", device_id: "device-ws3" }} }},
);
assert.deepEqual(
  JSON.parse(JSON.stringify(suggest(hass, "sensor.new_phone_call_state"))),
  {{ config: {{ type: "custom:voip-stack-card", mode: "sip_account", device_id: "device-new" }} }},
);
assert.deepEqual(
  JSON.parse(JSON.stringify(suggest(hass, "sensor.new_esp_call_state"))),
  {{ config: {{ type: "custom:voip-stack-card", mode: "esp_mirror", device_id: "device-new-esp" }} }},
);
assert.equal(suggest(hass, "sensor.mobile_call_state"), null);
assert.equal(suggest(hass, "sensor.casa_endpoint"), null);
assert.equal(suggest(hass, "switch.casa_dnd"), null);
assert.equal(suggest(hass, "sensor.foreign_call_state"), null);
assert.equal(suggest(hass, "sensor.voip_phonebook"), null);
assert.equal(suggest(hass, "sensor.missing"), null);
assert.equal(JSON.stringify(suggest(hass, "sensor.casa_call_state")).includes("endpoint_id"), false);
"""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_shared_entity_identity_refreshes_without_polling() -> None:
    script = f'''
import assert from "node:assert/strict";
import {{ pathToFileURL }} from "node:url";
const {{ VoipEntityIds }} = await import(pathToFileURL({json.dumps(str(CARD.with_name("voip-stack-entity-ids.js")))}));
const resolver = new VoipEntityIds();
let requests = 0, updates = 0, selected = "sensor.original";
const connection = {{ sendMessagePromise: async () => {{
  requests++; return {{ entity_ids: {{ phonebook: selected }} }};
}} }};
let hass = {{ connection, entities: {{}}, states: {{ "sensor.original": {{}} }} }};
const changed = () => updates++;
resolver.update(hass, changed);
await resolver._pending;
assert.equal(resolver.phonebook, "sensor.original");
for (let i = 0; i < 100; i++) resolver.update(hass, changed);
assert.equal(requests, 1);
selected = "sensor.renamed";
hass = {{ ...hass, entities: {{}}, states: {{ "sensor.renamed": {{}}, "sensor.original": {{}} }} }};
resolver.update(hass, changed);
await resolver._pending;
assert.equal(resolver.phonebook, "sensor.renamed");
assert.equal(requests, 2);
selected = null;
resolver.update({{ ...hass, entities: {{}} }}, changed);
await resolver._pending;
assert.equal(resolver.phonebook, null);
assert.equal(updates, 3);
// An obsolete connection response cannot overwrite the new connection's identity.
let finish;
const old = {{ sendMessagePromise: () => new Promise(resolve => {{ finish = resolve; }}) }};
resolver.update({{ connection: old, entities: {{}}, states: {{}} }}, changed);
selected = "sensor.new_server";
resolver.update(hass, changed);
finish({{ entity_ids: {{ phonebook: "sensor.wrong_server" }} }});
await resolver._pending;
if (resolver._pending) await resolver._pending;
assert.equal(resolver.phonebook, "sensor.new_server");
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_native_editors_and_section_strategy_preserve_canonical_selections():
    """Control only the native ha-form boundary, execute the actual editors."""
    script = r'''
import assert from 'node:assert/strict';
class Element extends EventTarget {
  constructor(){super();this.children=[];this.style={};this.hidden=false;}
  append(...items){this.children.push(...items);}
  appendChild(item){this.append(item);return item;}
  replaceChildren(...items){this.children=[...items];}
  attachShadow(){this.shadowRoot=new Element();return this.shadowRoot;}
  get childElementCount(){return this.children.length;}
}
globalThis.HTMLElement=Element;
globalThis.window=globalThis;
if(!globalThis.CustomEvent)globalThis.CustomEvent=class extends Event{constructor(type,init={}){super(type,init);this.detail=init.detail;}};
const definitions=new Map();
globalThis.customElements={get:name=>definitions.get(name),define:(name,value)=>definitions.set(name,value)};
globalThis.document={createElement:name=>{const Type=definitions.get(name);const item=Type?new Type():new Element();item.localName=name;return item;}};
let nativeLoads=0;
globalThis.loadCardHelpers=async()=>({createCardElement:()=>({constructor:{async getConfigElement(){nativeLoads++;customElements.define('ha-form',class extends Element{});}}})});
const base=__FRONTEND__;
const {ensureNativeForm}=await import(base+'/voip-stack-form.js');
await Promise.all([ensureNativeForm(),ensureNativeForm()]);
assert.equal(nativeLoads,1);
const requests=[];
let devices=[{endpoint_id:'account-A',device_id:'device-A',kind:'sip_account',name:'Reception',extension:'201'},
 {endpoint_id:'esp-A',device_id:'esp-device',kind:'esphome',name:'Kitchen',audio_mode:'full_duplex'}];
const connection={sendMessagePromise:async request=>{requests.push(request);assert.equal(request.type,'voip_stack/list_devices');return{devices};}};
const hass={connection,language:'en',config:{components:['voip_stack']},callWS:request=>connection.sendMessagePromise(request)};
await import(base+'/voip-stack-card-editor.js');
const Editor=customElements.get('voip-stack-card-editor');const editor=new Editor();
editor.setConfig({type:'custom:voip-stack-card',mode:'sip_account',device_id:'device-A',name:'Original',show_extended_info:true,custom_user_option:{keep:true}});
editor.hass=hass;await new Promise(resolve=>setImmediate(resolve));
const form=editor._els.form;
assert.equal(form.localName,'ha-form');
assert.equal(form.data.device_id,'device-A');
const choices=form.schema.find(field=>field.name==='device_id').selector.select.options;
assert(choices.some(option=>option.value==='device-A'&&option.label.includes('Reception')));
assert(!choices.some(option=>option.value==='esp-device'));
assert.equal(form.schema.find(field=>field.name==='show_recording_controls').visible.value,'sip_account');
const changes=[];editor.addEventListener('config-changed',event=>changes.push(event.detail.config));
form.dispatchEvent(new CustomEvent('value-changed',{detail:{value:{name:'Renamed'}}}));
assert.equal(changes.at(-1).device_id,'device-A');assert.equal(changes.at(-1).show_extended_info,true);
assert.deepEqual(changes.at(-1).custom_user_option,{keep:true});assert.equal(changes.at(-1).name,'Renamed');
editor.setConfig({...changes.at(-1),entity_id:'legacy-entity',endpoint_id:'legacy-endpoint'});
editor._els.form.dispatchEvent(new CustomEvent('value-changed',{detail:{value:{device_id:'new-device',show_extended_info:false}}}));
assert.equal(changes.at(-1).device_id,'new-device');
assert(!Object.hasOwn(changes.at(-1),'entity_id'));assert(!Object.hasOwn(changes.at(-1),'endpoint_id'));
assert(!Object.hasOwn(changes.at(-1),'show_extended_info'));assert.deepEqual(changes.at(-1).custom_user_option,{keep:true});
editor._els.form.dispatchEvent(new CustomEvent('value-changed',{detail:{value:{device_id:''}}}));
assert(!Object.hasOwn(changes.at(-1),'device_id'));assert.equal(changes.at(-1).name,'Renamed');
editor.setConfig({...changes.at(-1),device_id:'missing-device'});
assert.equal(editor._els.form.data.device_id,'missing-device');
assert(editor._els.form.schema.find(field=>field.name==='device_id').selector.select.options.some(option=>option.value==='missing-device'&&option.label==='Missing phone'));
await import(base+'/voip-stack-dashboard-card-editor.js');
const DashEditor=customElements.get('voip-stack-dashboard-card-editor');const dash=new DashEditor();
dash.setConfig({type:'custom:voip-stack-dashboard-card',device_id:'device-A',title:'Calls'});dash.hass=hass;await new Promise(resolve=>setImmediate(resolve));
assert.equal(dash._form.localName,'ha-form');
const dashboardChanges=[];dash.addEventListener('config-changed',event=>dashboardChanges.push(event.detail.config));
dash._form.dispatchEvent(new CustomEvent('value-changed',{detail:{value:{title:'Operator'}}}));
assert.equal(dashboardChanges.at(-1).device_id,'device-A');assert.equal(dashboardChanges.at(-1).title,'Operator');
await import(base+'/voip-stack-section-strategy.js');
const strategy=customElements.get('ll-strategy-section-voip-stack');
assert.equal(window.customStrategies.filter(item=>item.type==='voip-stack'&&item.strategyType==='section').length,1);
assert.deepEqual(strategy.getStubConfig(),{type:'custom:voip-stack',account_ids:[]});
const config={type:'custom:voip-stack',account_ids:['account-A']};
let section=await strategy.generate(config,hass);
assert.deepEqual(section.cards,[{type:'custom:voip-stack-card',mode:'sip_account',device_id:'device-A'}]);
devices=[{...devices[0],device_id:'new-device-A',name:'Reception renamed'}];
section=await strategy.generate(config,hass);
assert.equal(section.cards[0].device_id,'new-device-A');assert.deepEqual(config.account_ids,['account-A']);
devices=[];section=await strategy.generate(config,hass);
assert.equal(section.cards.length,1);assert.equal(section.cards[0].type,'markdown');
assert(requests.every(request=>request.type==='voip_stack/list_devices'));
editor.disconnectedCallback();
'''.replace("__FRONTEND__", json.dumps(CARD.parent.as_uri()))
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_peer_labels_keep_literal_sip_names_and_never_use_control_ids():
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const model=await import(pathToFileURL(MODEL));
assert.equal(model.terminalPeerLabel({direction:'incoming',caller_name:'Caffè, Office',caller:'account'}),'Caffè, Office');
assert.equal(model.terminalPeerLabel({direction:'outgoing',connected_party_name:'Desk @ East',connected_party:'DeskEast'}),'Desk @ East');
assert.equal(model.terminalPeerLabel({direction:'outgoing',target:'legacy-ha-device-uuid'}),'');
assert.equal(model.terminalPeerLabel({direction:'outgoing',target:'legacy-ha-device-uuid',dialed_target:'entity_id'}),'entity_id');
assert.equal(model.mirroredEndpointPeerLabel({direction:'outgoing',caller:'Desk@East',callee:'DeskEast'},'Desk@East'),'DeskEast');
assert.equal(model.mirroredEndpointPeerLabel({direction:'incoming',caller:'desk@East',callee:'Desk@East'},'Desk@East'),'desk@East');
assert.equal(model.mirroredEndpointPeerLabel({direction:'outgoing',callee:'Sala, Nord 20%'},'SalaNord20'),'Sala, Nord 20%');
'''.replace("MODEL", json.dumps(str(CARD_MODEL)))
    result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout
