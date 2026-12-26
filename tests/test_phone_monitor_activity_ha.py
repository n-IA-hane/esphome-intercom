"""Activity shares the authorized monitor revision and explicit retractions."""

from copy import deepcopy

import pytest
from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED

from custom_components.voip_stack.ha.presentation import phone_state
from custom_components.voip_stack.ha.web import websocket_api
from custom_components.voip_stack.pbx.park import ParkingLot
from custom_components.voip_stack.ha.presentation.phone_state import phone_state_observer

from . import test_phone_monitor_ha as inputs


pytestmark = pytest.mark.ha
phones = inputs.phones
monitor = inputs.monitor


@pytest.fixture
def global_read_entity(hass, monitor):
    """Use the real integration entity identity for the existing global gate."""
    entry = hass.config_entries.async_entries("voip_stack")[0]
    return er.async_get(hass).async_get_or_create(
        "event", "voip_stack", "voip_stack_call_event", config_entry=entry,
    ).entity_id


def subscribe(hass, *entities, msg_id=20, connection=None):
    """Only the WebSocket delivery boundary is controlled by this witness."""
    return inputs.subscribe(hass, *entities, msg_id=msg_id, connection=connection)


def parked_call(monitor):
    """Reserve a real slot for a Call with no phone dialog to change."""
    lot = monitor.runtime.services.get("parking") or ParkingLot(("701",))
    monitor.runtime.services.adopt("parking", lot, closer=lot.close)
    session = monitor.calls.upsert("parked-without-phone", state="in_call")
    return lot, lot.reserve(session)


@pytest.mark.parametrize("access", ["global-only", "endpoint-only", "both"])
async def test_activity_preserves_global_read_boundary_without_control(
    hass, monitor, global_read_entity, access,
):
    entities = set()
    if access in {"global-only", "both"}:
        entities.add(global_read_entity)
    if access in {"endpoint-only", "both"}:
        entities.add("sensor.kitchen_monitor")
    connection = subscribe(hass, *entities)
    first = inputs.payload(connection)
    assert first["kind"] == "snapshot" and first["revision"] == 1
    assert not any(connection.user.permissions.check_entity(entity, "control") for entity in entities)
    if access == "endpoint-only":
        assert "activity" not in first
    else:
        assert first["activity"] == {"parked": [], "phones": []}
    session = inputs.incoming(monitor)
    await hass.async_block_till_done()
    current = inputs.payload(connection)
    if access == "endpoint-only":
        assert "activity" not in current
        assert set(inputs.by_id(connection)) == {"kitchen"}
        assert inputs.by_id(connection)["kitchen"]["calls"][0]["peer_endpoint_id"] == ""
    else:
        assert current["revision"] == 2
        activity = current["activity"]
        assert {row["endpoint_id"] for row in activity["phones"]} == {"office", "kitchen"}
        assert all(row["call_ids"] == [session.call_id] for row in activity["phones"])
        assert current["phones"] == [] if access == "global-only" else len(current["phones"]) == 1
        if access == "both":
            call = current["phones"][0]["calls"][0]
            assert call["id"] == session.call_id and call["generation"] == session.generation
    assert monitor.calls.get_session(session.call_id) is session and session.live
    assert not monitor.runtime.media.owners_for("audio")
    connection.subscriptions.pop(20)()


async def test_slot_only_activity_has_one_revision_and_explicit_release(
    hass, monitor, global_read_entity,
):
    connection = subscribe(hass, global_read_entity, "sensor.kitchen_monitor")
    initial = deepcopy(inputs.payload(connection))
    lot, parked = parked_call(monitor)
    await hass.async_block_till_done()
    assert inputs.payload(connection) == {
        "kind": "delta", "revision": 2, "phones": [], "removed": [],
        "activity": {"parked": ["701"], "phones": []},
    }
    assert phone_state_observer(hass).previous["kitchen"]["calls"] == initial["phones"][0]["calls"] == []
    lot.release(parked)
    await hass.async_block_till_done()
    assert inputs.payload(connection) == {
        "kind": "delta", "revision": 3, "phones": [], "removed": [],
        "activity": {"parked": [], "phones": []},
    }
    assert not lot.calls
    connection.subscriptions.pop(20)()


@pytest.mark.parametrize("event_type", [EVENT_USER_UPDATED, EVENT_ENTITY_REGISTRY_UPDATED])
async def test_global_read_revoke_retracts_activity_but_keeps_phones_and_presence(
    hass, monitor, global_read_entity, event_type, monkeypatch,
):
    connection = subscribe(hass, global_read_entity, "sensor.kitchen_monitor")
    documents = monitor.runtime.browser_documents
    handle = documents.subscribe(
        "kitchen", "activity-document-identity", connection, connection.user.id,
    )
    try:
        session = inputs.incoming(monitor)
        await hass.async_block_till_done()
        observer = phone_state_observer(hass)
        previous_revision = inputs.payload(connection)["revision"]
        presence = documents.snapshot()
        cached_activity = deepcopy(observer.activity)
        monkeypatch.setattr(
            phone_state, "snapshot_all",
            lambda *_: pytest.fail("Permission refresh must reuse the shared committed projection"),
        )
        connection.user.permissions.entities.remove(global_read_entity)
        event_data = {"user_id": connection.user.id} if event_type == EVENT_USER_UPDATED else {
            "action": "update", "entity_id": global_read_entity,
        }
        hass.bus.async_fire(event_type, event_data)
        await hass.async_block_till_done()
        assert inputs.payload(connection) == {
            "kind": "delta", "revision": previous_revision + 1,
            "phones": [], "removed": [], "activity": None,
        }
        assert documents.is_current(handle.contact) and documents.snapshot() == presence
        assert monitor.calls.get_session(session.call_id) is session and session.live
        assert observer.previous["kitchen"]["calls"][0]["call_id"] == session.call_id
        connection.user.permissions.entities.add(global_read_entity)
        hass.bus.async_fire(event_type, event_data)
        await hass.async_block_till_done()
        assert inputs.payload(connection) == {
            "kind": "delta", "revision": previous_revision + 2,
            "phones": [], "removed": [], "activity": cached_activity,
        }
        assert documents.snapshot() == presence
    finally:
        connection.subscriptions.pop(20)()
        documents.unsubscribe(handle)


@pytest.mark.parametrize("closing", ["user_removed", "user_inactive", "runtime_unloaded"])
async def test_closing_retracts_activity_with_the_same_monitor_and_releases_listener(
    hass, monitor, global_read_entity, closing,
):
    connection = subscribe(hass, global_read_entity, "sensor.kitchen_monitor")
    lot, parked = parked_call(monitor)
    await hass.async_block_till_done()
    assert inputs.payload(connection)["activity"]["parked"] == ["701"]
    observer = phone_state_observer(hass)
    if closing == "runtime_unloaded":
        await observer.close()
    else:
        if closing == "user_inactive":
            connection.user.is_active = False
        hass.bus.async_fire(
            EVENT_USER_REMOVED if closing == "user_removed" else EVENT_USER_UPDATED,
            {"user_id": connection.user.id},
        )
        await hass.async_block_till_done()
    assert inputs.payload(connection) == {
        "kind": "closed",
        "reason": "runtime_unloaded" if closing == "runtime_unloaded" else "permissions_revoked",
    }
    assert not observer.projection_listeners and not observer.access_unsubscribers
    count = len(connection.events)
    lot.release(parked)
    await hass.async_block_till_done()
    assert len(connection.events) == count
    connection.subscriptions.pop(20)()


async def test_activity_delivery_error_does_not_block_other_observer_or_commit(
    hass, monitor, global_read_entity, monkeypatch, caplog,
):
    scans = []
    snapshot_all = phone_state.snapshot_all

    def observed_scan(runtime):
        scans.append(runtime)
        return snapshot_all(runtime)

    monkeypatch.setattr(phone_state, "snapshot_all", observed_scan)

    class FailingConnection(inputs.Connection):
        fail = False

        def send_event(self, msg_id, value):
            if self.fail:
                raise RuntimeError("controlled activity delivery failure")
            super().send_event(msg_id, value)

    broken = FailingConnection({global_read_entity, "sensor.kitchen_monitor"})
    subscribe(hass, connection=broken)
    healthy = subscribe(hass, global_read_entity, "sensor.kitchen_monitor", msg_id=21)
    assert len(scans) == 1
    scans.clear()
    broken.fail = True
    session = inputs.incoming(monitor)
    await hass.async_block_till_done()
    current = inputs.payload(healthy)
    assert current["revision"] == 2
    assert current["phones"][0]["calls"][0]["id"] == session.call_id
    assert any(session.call_id in row["call_ids"] for row in current["activity"]["phones"])
    assert len(scans) == 1
    assert monitor.calls.get_session(session.call_id) is session and session.live
    assert broken.subscriptions[20].__self__.closed
    assert len(phone_state_observer(hass).projection_listeners) == 1
    assert "controlled activity delivery failure" in caplog.text
    healthy.subscriptions.pop(21)()
    broken.subscriptions.pop(20)()
    assert not phone_state_observer(hass).unsubscribers


async def test_legacy_external_activity_envelope_keeps_its_permission_contract(
    hass, monitor, global_read_entity,
):
    external = inputs.Connection({global_read_entity})
    websocket_api.websocket_subscribe_call_events(hass, external, {
        "id": 30, "include_activity": True,
    })
    current = subscribe(hass, global_read_entity, "sensor.kitchen_monitor")
    session = inputs.incoming(monitor)
    await hass.async_block_till_done()
    expected = inputs.payload(current)["activity"]
    assert any(session.call_id in row["call_ids"] for row in expected["phones"])
    assert external.events[-1] == (30, {"event_type": "voip_stack.activity", "data": expected})
    external.user.permissions.entities.clear()
    count = len(external.events)
    monitor.endpoints.update("office", name="Updated office")
    await hass.async_block_till_done()
    assert len(external.events) == count
    current.subscriptions.pop(20)()
    external.subscriptions.pop(30)()


async def test_parking_links_only_calls_already_readable_by_the_monitor(hass, monitor, global_read_entity):
    from custom_components.voip_stack.pbx.call.phases import LegKind

    readers = [subscribe(hass, *entities, msg_id=idx) for idx, entities in enumerate((
        [global_read_entity, "sensor.kitchen_monitor"], [global_read_entity], ["sensor.kitchen_monitor"],
    ), 20)]
    lot = monitor.runtime.services.get("parking") or ParkingLot(("701",))
    monitor.runtime.services.adopt("parking", lot, closer=lot.close)
    call = monitor.calls.upsert("parked-peer", state="in_call", source_endpoint_id="kitchen")
    monitor.calls.add_leg(call.call_id, "kitchen", kind=LegKind.SIP, role="caller", state="in_call", endpoint_id="kitchen")
    monitor.calls.claim_endpoint(call.call_id, "kitchen", role="source")
    parked = lot.reserve(call)
    await hass.async_block_till_done()
    try:
        assert inputs.payload(readers[0])["activity"]["parked_calls"] == [
            {"slot": "701", "endpoint_id": "kitchen", "id": call.call_id, "generation": call.generation}]
        assert "parked_calls" not in inputs.payload(readers[1])["activity"]
        assert "activity" not in inputs.payload(readers[2])
    finally:
        lot.release(parked)
        for idx, connection in enumerate(readers, 20):
            connection.subscriptions.pop(idx)()
