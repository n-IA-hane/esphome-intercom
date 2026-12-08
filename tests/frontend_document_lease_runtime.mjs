import assert from "node:assert/strict";

import {BrowserDocumentContacts} from "../custom_components/voip_stack/frontend/voip-stack-document-contacts.js";

const scenario = process.argv[2];
const settle = () => new Promise(resolve => setImmediate(resolve));

function deferred() {
  let resolve;
  const promise = new Promise(accept => { resolve = accept; });
  return {promise, resolve};
}

class Clock {
  now = 0;
  timers = new Set();

  schedule = (callback, delay) => {
    const timer = {callback, at: this.now + delay};
    this.timers.add(timer);
    return timer;
  };

  cancel = timer => {
    this.timers.delete(timer);
  };

  deadlines() {
    return [...this.timers].map(timer => timer.at).sort((left, right) => left - right);
  }

  fireAt(time) {
    const timer = [...this.timers].sort((left, right) => left.at - right.at)[0];
    assert.ok(timer, "The document owner must schedule its next operation");
    assert.equal(timer.at, time);
    this.now = time;
    this.timers.delete(timer);
    return timer.callback();
  }
}

class Connection {
  subscriptions = [];
  renewals = [];
  subscribeInterval = undefined;
  response = {endpoint_ids: ["first", "second"]};

  async subscribeMessage(callback, request) {
    assert.equal(request.type, "voip_stack/subscribe_browser_terminal");
    const row = {callback, request, active: true, stops: 0};
    this.subscriptions.push(row);
    queueMicrotask(() => callback({
      endpoint_id: request.endpoint_id || "first",
      ...(this.subscribeInterval === undefined ? {} : {renew_after: this.subscribeInterval}),
    }));
    return () => {
      row.stops++;
      row.active = false;
    };
  }

  async sendMessagePromise(request) {
    assert.equal(request.type, "voip_stack/renew_browser_terminal");
    this.renewals.push(request);
    return this.response;
  }
}

// This owner may observe a live HA connection without acquiring any media.
const forbiddenMedia = () => assert.fail("Document presence cannot acquire media or open a socket");
globalThis.WebSocket = forbiddenMedia;
globalThis.AudioContext = forbiddenMedia;
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {mediaDevices: {getUserMedia: forbiddenMedia}},
});

const clock = new Clock();
const firstConnection = new Connection();
let connection = firstConnection;
let suspended = false;
const resolved = [];
const contacts = new BrowserDocumentContacts({
  connection: () => connection,
  documentId: () => "document",
  suspended: () => suspended,
  onResolved: endpoint => resolved.push(endpoint),
  isUnknownEndpoint: error => error?.code === "unknown_endpoint",
  schedule: clock.schedule,
  cancel: clock.cancel,
});

if (scenario === "aggregate_default") {
  await Promise.all([
    contacts.retain({endpoint_id: "first"}),
    contacts.retain({device_id: "first-device"}),
    contacts.retain({endpoint_id: "second"}),
    contacts.retain({endpoint_id: "first"}),
  ]);
  assert.equal(firstConnection.subscriptions.length, 3);
  assert.deepEqual(clock.deadlines(), [20000]);
  clock.now = 19999;
  assert.equal(firstConnection.renewals.length, 0);
  await clock.fireAt(20000);
  assert.deepEqual(firstConnection.renewals, [{
    type: "voip_stack/renew_browser_terminal",
    document_id: "document",
    connection_epoch: 0,
  }]);
  assert.deepEqual(clock.deadlines(), [40000]);
  assert.equal(firstConnection.subscriptions.length, 3);
} else if (scenario === "advertised_interval") {
  firstConnection.subscribeInterval = 7;
  firstConnection.response = {endpoint_ids: ["first"], renew_after: 11};
  await contacts.retain({endpoint_id: "first"});
  assert.deepEqual(clock.deadlines(), [7000]);
  await clock.fireAt(7000);
  assert.deepEqual(clock.deadlines(), [18000]);
  assert.equal(firstConnection.renewals.length, 1);
} else if (scenario === "frozen_resume") {
  await contacts.retain({endpoint_id: "first"});
  const predecessor = firstConnection.subscriptions[0];
  suspended = true;
  await clock.fireAt(20000);
  assert.equal(firstConnection.renewals.length, 0);
  assert.deepEqual(clock.deadlines(), []);
  clock.now = 60000;
  suspended = false;
  firstConnection.response = {endpoint_ids: []};
  contacts.resume();
  assert.deepEqual(clock.deadlines(), [60000]);
  await clock.fireAt(60000);
  await settle();
  assert.equal(firstConnection.renewals.length, 1);
  assert.equal(predecessor.stops, 1);
  assert.equal(firstConnection.subscriptions.length, 2);
  assert.equal(firstConnection.subscriptions[1].active, true);
  assert.deepEqual(clock.deadlines(), [80000]);
} else if (scenario === "old_renewal") {
  const held = deferred();
  firstConnection.response = held.promise;
  await contacts.retain({endpoint_id: "first"});
  const predecessor = firstConnection.subscriptions[0];
  const pending = clock.fireAt(20000);
  assert.equal(firstConnection.renewals.length, 1);
  assert.deepEqual(clock.deadlines(), [30000]);
  contacts.reset();
  contacts.ensure();
  await settle();
  const successor = firstConnection.subscriptions[1];
  assert.equal(predecessor.stops, 1);
  assert.equal(successor.request.connection_epoch, 1);
  const accepted = [...resolved];
  predecessor.callback({endpoint_id: "obsolete", renew_after: 1});
  held.resolve({endpoint_ids: [], renew_after: 1});
  await pending;
  assert.deepEqual(resolved, accepted);
  assert.equal(successor.stops, 0);
  assert.equal(successor.active, true);
  assert.deepEqual(clock.deadlines(), [40000]);
  firstConnection.response = {endpoint_ids: ["first"]};
  await clock.fireAt(40000);
  assert.equal(firstConnection.renewals.length, 2);
  assert.equal(firstConnection.renewals[1].connection_epoch, 1);
  assert.deepEqual(clock.deadlines(), [60000]);
} else if (scenario === "disconnect") {
  await contacts.retain({endpoint_id: "first"});
  const predecessor = firstConnection.subscriptions[0];
  clock.now = 5000;
  connection = null;
  contacts.reset();
  assert.equal(predecessor.stops, 1);
  assert.deepEqual(clock.deadlines(), []);
  const accepted = [...resolved];
  predecessor.callback({endpoint_id: "obsolete", renew_after: 1});
  contacts.ensure();
  assert.deepEqual(resolved, accepted);
  assert.deepEqual(clock.deadlines(), []);
  assert.equal(firstConnection.renewals.length, 0);
  connection = new Connection();
  contacts.ensure();
  await settle();
  assert.equal(connection.subscriptions.length, 1);
  assert.equal(connection.subscriptions[0].request.connection_epoch, 1);
  assert.deepEqual(clock.deadlines(), [25000]);
  await clock.fireAt(25000);
  assert.equal(firstConnection.renewals.length, 0);
  assert.equal(connection.renewals.length, 1);
} else {
  assert.fail(`Unknown document lease scenario: ${scenario}`);
}

contacts.dispose();
assert.equal(contacts.size, 0);
assert.deepEqual(clock.deadlines(), []);
for (const current of new Set([firstConnection, connection])) {
  if (!current) continue;
  assert.ok(current.subscriptions.every(row => !row.active && row.stops === 1));
}
