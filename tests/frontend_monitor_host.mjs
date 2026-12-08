// Controlled HA transport around the production monitor owner.
import assert from "node:assert/strict";

const storage = () => {
  const entries = new Map();
  return {getItem: key => entries.get(key) || null,
    setItem: (key, value) => entries.set(key, String(value)),
    removeItem: key => entries.delete(key)};
};
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
};
globalThis.window = Object.assign(new EventTarget(), {
  location: {protocol: "https:", host: "ha.test"},
  setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
  setInterval: (...args) => setInterval(...args).unref(), clearInterval,
});
globalThis.document = new EventTarget();
Object.defineProperty(globalThis, "navigator", {configurable: true, value: {
  mediaDevices: {enumerateDevices: async () => [], addEventListener() {}},
}});
globalThis.WebSocket = {OPEN: 1, CONNECTING: 0};
const {voipStackEngine} = await import("../custom_components/voip_stack/frontend/voip-stack-engine.js");

export const settle = () => new Promise(resolve => setImmediate(resolve));

export async function monitorHost() {
  const engine = new voipStackEngine.constructor();
  const streams = [];
  let rejectNext = false;
  class Connection extends EventTarget {
    async subscribeMessage(callback, request) {
      if (request.type === "voip_stack/subscribe_phone_states" && rejectNext) {
        rejectNext = false;
        throw new Error("Phone monitor unavailable");
      }
      const stream = {callback, request, active: true};
      streams.push(stream);
      return () => { stream.active = false; };
    }
  }
  const connection = new Connection();
  engine.configure({connection});
  const release = engine.subscribePhoneStates(() => {});
  await settle();
  return {
    engine,
    connection,
    streams,
    emit(event) {
      const stream = streams.findLast(row => row.active &&
        row.request.type === "voip_stack/subscribe_phone_states");
      assert.ok(stream, "The production engine must own a live monitor subscription");
      stream.callback(event);
    },
    async reset({reject = false} = {}) {
      rejectNext = reject;
      connection.dispatchEvent(new Event("ready"));
      await settle();
    },
    close() {
      release();
      connection.dispatchEvent(new Event("disconnected"));
      assert.ok(streams.every(row => !row.active));
    },
  };
}
