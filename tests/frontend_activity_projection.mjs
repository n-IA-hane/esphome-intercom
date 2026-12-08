// No PBX, reducer or media-owner algorithm in the host: the real engine accepts
// controlled monitor deliveries and supplies the immutable presentation view.
import assert from "node:assert/strict";
import {monitorHost, settle} from "./frontend_monitor_host.mjs";

const scenario = process.argv[2];
const host = await monitorHost();
const {engine} = host;
const empty = {parked: [], phones: []};
const activity = {parked: ["701"], phones: [{endpoint_id: "desk", device_id: "desk-device",
  name: "Desk", state: "ringing", call_ids: ["call-1"]}]};
const phone = {endpoint_id: "desk", device_id: "desk-device", name: "Desk",
  state: "ringing", calls: [{id: "call-1", generation: 7, state: "early"}]};
const snapshot = (revision = 1) => ({kind: "snapshot", revision,
  phones: structuredClone([phone]), activity: structuredClone(activity)});
const monitorStream = () => host.streams.findLast(row => row.active &&
  row.request.type === "voip_stack/subscribe_phone_states");
const releases = [];
const originalError = console.error;
const errors = [];

try {
  if (scenario === "raw_event_rejected") {
    const busEvents = [];
    releases.push(engine.subscribeCallEvents(event => busEvents.push(event)));
    engine.retainLocalMedia("local-resource-only", "desk");
    sessionStorage.setItem("voip_stack_media_resume_hints_v1",
      JSON.stringify({desk: {call_id: "stored-call", generation: 9}}));
    engine._onBusEvent({event_type: "voip_stack.activity", data: activity});
    assert.equal(engine.phoneStateSnapshot().activity, null,
      "Neither a raw event nor physical resources can seed the accepted monitor");
    assert.equal(engine.phoneStateSnapshot().phones.size, 0);
    assert.equal(busEvents.length, 0, "Raw activity must not reach browser presentation subscribers");
    assert.ok(host.streams.every(row => row.request.include_activity !== true));
    assert.equal(engine.localMediaCallIdFor("desk"), "local-resource-only");
    engine.releaseLocalMedia("local-resource-only", "desk");
  } else if (scenario === "listener_isolation") {
    console.error = (...args) => errors.push(args);
    releases.push(engine.subscribePhoneStates(() => { throw new Error("view failed"); }));
    const healthy = [];
    releases.push(engine.subscribePhoneStates((event, projection) => healthy.push({event, projection})));
    host.emit(snapshot());
    assert.equal(healthy.length, 1);
    assert.equal(healthy[0].projection, engine.phoneStateSnapshot());
    assert.deepEqual(healthy[0].projection.activity, activity);
    assert.equal(errors.length, 1);
    assert.match(String(errors[0][1]), /view failed/);
  } else {
    host.emit(snapshot());
    assert.deepEqual(engine.phoneStateSnapshot().activity, activity);
    assert.equal(engine.phoneStateSnapshot().phones.get("desk").calls[0].id,
      engine.phoneStateSnapshot().activity.phones[0].call_ids[0]);
    if (scenario === "ordered_activity") {
      host.emit({kind: "delta", revision: 2, phones: [], removed: [], activity: empty});
      const accepted = engine.phoneStateSnapshot();
      assert.deepEqual(accepted.activity, empty);
      host.emit(snapshot());
      host.emit({...snapshot(), kind: "delta", revision: 2});
      assert.equal(engine.phoneStateSnapshot(), accepted);
      assert.equal(accepted.phones.get("desk").calls[0].id, "call-1");
      host.emit({kind: "delta", revision: 3, phones: [{...phone, name: "Updated"}], removed: []});
      assert.deepEqual(engine.phoneStateSnapshot().activity, empty,
        "An omitted activity section in a delta retains the accepted section");
      assert.equal(engine.phoneStateSnapshot().phones.get("desk").name, "Updated");
    } else if (scenario === "activity_retraction") {
      const exactPhone = engine.phoneStateSnapshot().phones.get("desk");
      host.emit({kind: "delta", revision: 2, phones: [], removed: [], activity: null});
      assert.equal(engine.phoneStateSnapshot().activity, null);
      assert.equal(engine.phoneStateSnapshot().phones.get("desk"), exactPhone);
      host.emit(snapshot(3));
      host.emit({kind: "snapshot", revision: 4, phones: [phone]});
      assert.equal(engine.phoneStateSnapshot().activity, null,
        "A full snapshot without activity cannot retain a previous entitlement");
    } else if (scenario === "revision_gap") {
      const retired = monitorStream();
      host.emit({kind: "delta", revision: 3, phones: [], removed: [], activity: empty});
      assert.equal(engine.phoneStateSnapshot().activity, null);
      assert.equal(engine.phoneStateSnapshot().phones.size, 0);
      await settle();
      assert.notEqual(monitorStream(), retired);
      host.emit({...snapshot(0), activity: empty});
      const accepted = engine.phoneStateSnapshot();
      retired.callback(snapshot(999));
      assert.equal(engine.phoneStateSnapshot(), accepted);
      assert.deepEqual(accepted.activity, empty);
    } else if (scenario === "runtime_reset") {
      const retired = monitorStream();
      await host.reset();
      assert.equal(engine.phoneStateSnapshot().activity, null);
      assert.equal(engine.phoneStateSnapshot().phones.size, 0);
      host.emit({...snapshot(0), activity: empty});
      retired.callback(snapshot(999));
      assert.deepEqual(engine.phoneStateSnapshot().activity, empty);
      assert.equal(engine.phoneStateSnapshot().revision, 0);
    } else if (scenario === "connection_replacement") {
      const retired = monitorStream();
      const replacement = new host.connection.constructor();
      engine.configure({connection: replacement});
      await settle();
      assert.equal(engine.phoneStateSnapshot().activity, null);
      host.emit({...snapshot(1), activity: empty});
      const accepted = engine.phoneStateSnapshot();
      retired.callback(snapshot(999));
      host.connection.dispatchEvent(new Event("ready"));
      assert.equal(engine.phoneStateSnapshot(), accepted);
      assert.deepEqual(accepted.activity, empty);
    } else if (scenario === "permissions_closed") {
      const retired = monitorStream();
      host.emit({kind: "closed", reason: "permissions_revoked"});
      assert.equal(engine.phoneStateSnapshot().activity, null);
      assert.equal(engine.phoneStateSnapshot().phones.size, 0);
      retired.callback(snapshot(999));
      await host.reset();
      assert.equal(engine.phoneStateSnapshot().activity, null);
      assert.equal(monitorStream(), undefined, "Revoked permission does not self-renew on runtime_ready");
    } else if (scenario === "immutable_replay") {
      const accepted = engine.phoneStateSnapshot();
      const replay = [];
      releases.push(engine.subscribePhoneStates((event, projection) => replay.push({event, projection})));
      assert.equal(replay.length, 1);
      assert.equal(replay[0].projection, accepted);
      assert.equal(replay[0].event.activity, accepted.activity);
      assert.throws(() => { accepted.activity.parked.push("999"); }, TypeError);
      assert.throws(() => { accepted.activity.phones[0].call_ids[0] = "forged"; }, TypeError);
      engine._onBusEvent({event_type: "voip_stack.activity", data: empty});
      assert.equal(engine.phoneStateSnapshot(), accepted);
      assert.deepEqual(accepted.activity, activity);
    } else {
      throw new Error(`Unknown activity scenario: ${scenario}`);
    }
  }
} finally {
  console.error = originalError;
  for (const release of releases.reverse()) release();
  await settle();
  host.close();
}
console.log(JSON.stringify({scenario, result: "passed"}));
