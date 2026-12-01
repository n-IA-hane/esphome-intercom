// Complete production card and engine modules, with only DOM and HA/media I/O
// boundaries controlled. No extracted methods or replacement ownership engine.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const repo = process.argv[2] || new URL("../", import.meta.url).pathname;
const frontend = path.join(repo, "custom_components/voip_stack/frontend");
const settle = async () => { for (let n = 0; n < 30; n++) await Promise.resolve(); };
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};

async function fixture() {
  const elements = new Map(), storage = new Map();
  class Element extends EventTarget {
    constructor() { super(); this.isConnected = true; }
    attachShadow() { return this.shadowRoot = {querySelector() { return null; }}; }
  }
  const window = new EventTarget();
  window.location = {href: "https://phone.test/", protocol: "https:", host: "phone.test"};
  window.customCards = [];
  const timers = (callback, delay) => { const timer = setTimeout(callback, delay); timer.unref(); return timer; };
  const data = {getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)};
  const context = vm.createContext({EventTarget, Event, URL, console, performance,
    CustomEvent: class extends Event {constructor(name, init) {super(name); this.detail = init?.detail;}},
    HTMLElement: Element, ResizeObserver: class {observe() {} disconnect() {}},
    document: new EventTarget(), navigator: {mediaDevices: {addEventListener() {}, enumerateDevices: async () => []}},
    localStorage: data, sessionStorage: data, window, setTimeout: timers, clearTimeout,
    setInterval, clearInterval, TextDecoder, TextEncoder,
    customElements: {get: name => elements.get(name), define: (name, value) => elements.set(name, value)}});
  const loaded = new Map();
  function load(specifier, parent = "https://phone.test/voip-stack-card.js?v=answer-test") {
    const url = new URL(specifier, parent);
    assert.equal(url.origin, "https://phone.test");
    if (loaded.has(url.href)) return loaded.get(url.href);
    const promise = (async () => {
      const module = new vm.SourceTextModule(fs.readFileSync(path.join(frontend, path.basename(url.pathname)), "utf8"), {
        context, initializeImportMeta(meta) {meta.url = url.href;},
        importModuleDynamically: child => load(child, url.href),
      });
      await module.link(child => load(child, url.href));
      await module.evaluate();
      return module;
    })();
    loaded.set(url.href, promise);
    return promise;
  }
  await load("/voip-stack-card.js?v=answer-test");
  const Card = elements.get("voip-stack-card"), engine = context.__voipStackEngine;
  assert.ok(Card && engine);
  const cards = [], services = [], preflight = deferred(), answer = deferred();
  let prepares = 0, fail = false;
  const snapshot = (endpoint, call) => ({endpoint_id: endpoint, device_id: `${endpoint}-device`,
    state: "ringing", direction: "incoming", role: "callee", can_answer: true, can_control: true,
    call_id: call, auto_answer: true, audio_direction: "sendrecv", send_video: false});
  const phone = {endpoint_id: "desk", device_id: "desk-device", softphone: true};
  const state = snapshot("desk", "incoming");
  const hass = {states: {}, callService: async (domain, service, data) => {
    services.push({domain, service, data});
    await answer.promise;
    if (fail) throw Error("Independent answer failure");
    Object.assign(state, {state: "in_call", can_answer: false});
    for (const card of cards) if (card._softphoneSnapshot.call_id === data.call_id &&
        card._softphoneSnapshot.endpoint_id === "desk") card._softphoneSnapshot = {...state};
  }, callWS: async () => ({...state})};
  engine._hass = hass;
  engine.recordAutoAnswerMedia("audio", true);
  engine.prepareAudioCall = async () => { prepares++; await preflight.promise; };
  engine.syncOwnedSoftphoneState = async () => {};
  function card(endpoint = "desk", call = "incoming") {
    const element = new Card();
    element.config = {mode: "ha_softphone", device_id: `${endpoint}-device`};
    element._hass = hass;
    element._softphoneSnapshot = snapshot(endpoint, call);
    element._autoAnswer = true;
    element._render = () => {};
    element._getDeviceInfo = async () => ({device_id: `${endpoint}-device`});
    element._loadSoftphoneState = async () => {};
    element._ensureHaSoftphoneAudioPath = () => {};
    cards.push(element);
    return element;
  }
  return {engine, card, phone, state, services, preflight, answer,
    prepares: () => prepares, fail: value => {fail = value;}};
}

for (const phase of ["preflight", "answer-request"]) {
  const lab = await fixture(), first = lab.card(), popup = lab.card();
  first.focusPhoneView();
  if (phase === "answer-request") lab.preflight.resolve();
  const original = first._tryAutoAnswer();
  await settle();
  assert.equal(lab.prepares(), 1);
  if (phase === "answer-request") assert.equal(lab.services.length, 1);
  popup.focusPhoneView();
  const joined = popup._tryAutoAnswer();
  await settle();
  assert.equal(popup._errorMsg, "", `${phase}: another view of this same call is not a competing phone`);
  assert.equal(lab.prepares(), 1, "Only the admitted answer prepares media");
  lab.preflight.resolve();
  lab.answer.resolve();
  await Promise.all([original, joined]);
  assert.equal(lab.services.length, 1, "Same-call auto answer sends one backend answer");
  assert.equal(first._errorMsg, "");
  assert.equal(popup._errorMsg, "");
  assert.equal(lab.engine._mediaIntent, null);
  assert.equal(lab.engine.ownsSoftphoneSession("incoming", "desk"), true);
  assert.equal(lab.engine._softphoneAnswerOperations.size, 0);
}

for (const dashboardFirst of [false, true]) {
  const lab = await fixture(), card = lab.card();
  card.focusPhoneView();
  const first = dashboardFirst ? lab.engine.dashboardAnswer(lab.phone, lab.state) : card._answer();
  await settle();
  assert.equal(lab.prepares(), 1);
  const second = dashboardFirst ? card._answer() : lab.engine.dashboardAnswer(lab.phone, lab.state);
  await settle();
  assert.equal(card._errorMsg, "");
  assert.equal(lab.prepares(), 1);
  lab.preflight.resolve();
  lab.answer.resolve();
  const results = await Promise.all([first, second]);
  assert.equal(lab.services.length, 1, "Dashboard and card use the same admitted answer");
  assert.equal(results[dashboardFirst ? 0 : 1].state, "in_call");
  assert.equal(lab.engine._softphoneAnswerOperations.size, 0);
}

for (const [endpoint, call] of [["other-phone", "incoming"], ["desk", "different-call"]]) {
  const lab = await fixture(), first = lab.card(), other = lab.card(endpoint, call);
  first.focusPhoneView();
  const pending = first._answer();
  await settle();
  other.focusPhoneView();
  await other._answer();
  assert.match(other._errorMsg, /already handling another phone call/i);
  assert.equal(lab.prepares(), 1, "Another account or call cannot borrow the pending operation");
  assert.equal(lab.services.length, 0);
  lab.preflight.resolve();
  lab.answer.resolve();
  await pending;
  assert.equal(lab.services.length, 1);
  assert.equal(lab.services[0].data.call_id, "incoming");
  assert.equal(lab.engine._softphoneAnswerOperations.size, 0);
}

{
  const lab = await fixture(), first = lab.card(), popup = lab.card();
  first.focusPhoneView();
  const original = first._answer();
  await settle();
  popup.focusPhoneView();
  const joined = popup._answer();
  lab.fail(true);
  lab.preflight.resolve();
  lab.answer.resolve();
  await Promise.all([original, joined]);
  for (const card of [first, popup]) assert.equal(card._errorMsg, "Independent answer failure");
  assert.equal(lab.engine._mediaIntent, null);
  assert.equal(lab.engine.ownsSoftphoneSession("incoming", "desk"), false);
  assert.equal(lab.engine._softphoneAnswerOperations.size, 0);
  lab.fail(false);
  popup.focusPhoneView();
  await Promise.all([popup._answer(), first._answer()]);
  assert.equal(lab.services.length, 2, "A failed answer releases the operation for one shared retry");
  assert.equal(popup._errorMsg, "");
  assert.equal(first._errorMsg, "", "A joining view also retires the previous failure on retry");
}

for (const superseded of ["call", "view"]) {
  const lab = await fixture(), first = lab.card(), popup = lab.card();
  first.focusPhoneView();
  const original = first._answer();
  await settle();
  popup.focusPhoneView();
  const joined = popup._answer();
  if (superseded === "call") popup._softphoneSnapshot = {...popup._softphoneSnapshot, call_id: "new-call"};
  else popup._lifecycleGeneration++;
  lab.fail(true);
  lab.preflight.resolve();
  lab.answer.resolve();
  await Promise.all([original, joined]);
  assert.equal(first._errorMsg, "Independent answer failure");
  assert.equal(popup._errorMsg, "", "A retired waiter cannot paint an error on its replacement");
  assert.equal(lab.services.length, 1);
  assert.equal(lab.engine._softphoneAnswerOperations.size, 0);
}

console.log(JSON.stringify({same_call_preflight: true, same_call_answer_request: true,
  card_dashboard_both_orders: true, different_phone_blocked: true, different_call_blocked: true,
  shared_failure_and_retry: true, stale_waiter_error_fenced: true}));
