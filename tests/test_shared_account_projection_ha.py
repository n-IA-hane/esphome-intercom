"""Committed browser-leg ownership changes reach the existing account stream."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.terminal_test_inputs import legacy_intent_for


from copy import deepcopy

import pytest

from custom_components.voip_stack.ha.web import websocket_api
from custom_components.voip_stack.ha.presentation import browser_phone_data
from custom_components.voip_stack.ha.presentation import browser_phone_projection
from custom_components.voip_stack.ha.presentation.browser_phone_runtime import (
    _set_browser_phone_call_state,
)
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
from custom_components.voip_stack.ha.presentation.phone_state import phone_state_observer, phone_states
from tests.test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


class Connection:
    def __init__(self, user):
        self.user = user
        self.events = []
        self.subscriptions = {}

    def send_event(self, identity, payload):
        self.events.append(deepcopy(payload))

    def send_result(self, identity):
        pass


async def test_answered_account_stream_only_emits_changed_snapshots(hass, phones, hass_ws_client):
    """An invalidation samples the clock again without changing the answered call."""
    from homeassistant.helpers import entity_registry as er

    entities = er.async_get(hass)
    entities.async_get_or_create("event", "voip_stack", "voip_stack_call_event")
    account = entities.async_get_or_create("event", "voip_stack", "kitchen_call")
    phones.endpoints.update("kitchen", entity_ids={account.entity_id})
    with phones.calls.state_operation():
        session = phones.calls.upsert("card-duration", state="in_call", owner="bridge",
            caller="Office", callee="Kitchen", dest_endpoint_id="kitchen")
        phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
        phones.calls.observe_leg(session.call_id, "physical-leg", kind=LegKind.SIP, role="callee",
            endpoint_id="kitchen", state="in_call")
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    websocket_api.async_register_websocket_api(hass)
    await client.send_json_auto_id({"type": "voip_stack/subscribe_account_state", "endpoint_id": "kitchen"})
    assert (await client.receive_json())["success"]
    initial = (await client.receive_json())["event"]
    assert initial["state"] == "in_call" and initial["connected_at"] > 0

    async def read_through_query():
        await hass.async_block_till_done()
        query = {"type": "voip_stack/account_state", "endpoint_id": "kitchen"}
        await client.send_json_auto_id(query)
        events = []
        while True:
            message = await client.receive_json()
            if message["type"] == "result":
                assert message["success"] and message["id"] == query["id"]
                return events, message["result"]
            assert message["type"] == "event"
            events.append(message["event"])

    try:
        hass.bus.async_fire(websocket_api.ACCOUNT_STATE_EVENT, {"endpoint_id": "kitchen"})
        events, queried = await read_through_query()
        assert queried["connected_at"] == initial["connected_at"]
        assert queried["connected_elapsed"] > initial["connected_elapsed"]
        assert events == [], [{key for key in event if event[key] != initial[key]} for event in events]
        phones.endpoints.update("kitchen", dnd=True)
        events, queried = await read_through_query()
        assert queried["dnd"] and [event["dnd"] for event in events] == [True]
        assert events[0]["call_id"] == session.call_id
    finally:
        await client.close()


@pytest.mark.parametrize("kind", [EndpointKind.BROWSER, EndpointKind.SIP_ACCOUNT])
async def test_duration_projects_the_call_clock_instead_of_a_stale_browser_cache(
    hass, phones, kind
):
    phones.endpoints.update("kitchen", kind=kind)
    with phones.calls.state_operation():
        session = phones.calls.upsert(
            "duration-owner", state="in_call", owner='browser_phone',
            caller="Office", callee="Kitchen", dest_endpoint_id="kitchen",
        )
        phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
        phones.calls.observe_leg(session.call_id, "browser:kitchen", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="kitchen", state="in_call")
    browser_phone_data._browser_phone_store(hass, "kitchen").update(
        call_id=session.call_id, state="in_call", connected_at=1.0,
    )
    state = browser_phone_projection._account_state(hass, "kitchen")
    assert state["connected_at"] == session.event_context.connected_at_epoch
    assert state["connected_at"] > 1.0
    assert state["can_attach_media"]
    await phones.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(phones.calls.terminate_call_wait, "remote_hangup"))
    _set_browser_phone_call_state(
        hass, "idle", endpoint_id="kitchen", call_id=session.call_id,
    )
    assert browser_phone_projection._account_state(hass, "kitchen")["connected_at"] == 0


async def test_closing_losing_browser_updates_stream_without_republishing_sip_dialog(
    hass, phones, hass_admin_user
):
    calls = phones.calls
    from homeassistant.helpers import entity_registry as er

    er.async_get(hass).async_get_or_create(
        "event", "voip_stack", "voip_stack_call_event"
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor", "voip_stack", "kitchen_access"
    )
    phones.endpoints.update(
        "kitchen", kind=EndpointKind.SIP_ACCOUNT, entity_ids={entity.entity_id}
    )
    connection = Connection(hass_admin_user)
    websocket_api.websocket_subscribe_account_state(
        hass, connection, {"id": 1, "endpoint_id": "kitchen"}
    )
    observer = phone_state_observer(hass)
    dialog_updates = []
    detach_dialog = observer.subscribe(dialog_updates.append, kind="dialog")
    try:
        with calls.state_operation():
            session = calls.upsert(
                "shared",
                state="ringing",
                owner="router",
                caller="Office",
                callee="Kitchen",
                source_endpoint_id="office",
                dest_endpoint_id="kitchen",
            )
            calls.claim_endpoint(session.call_id, "kitchen", role="destination")
            calls.observe_leg(
                session.call_id,
                "browser:kitchen",
                kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                endpoint_id="kitchen",
                state="ringing",
            )
        _set_browser_phone_call_state(
            hass,
            "ringing",
            endpoint_id="kitchen",
            call_id=session.call_id,
            caller="Office",
            callee="Kitchen",
            direction="incoming",
        )
        calls.observe_leg(
            session.call_id,
            "independent-sip",
            kind=LegKind.SIP, role="callee",
            endpoint_id="kitchen",
            state="in_call",
        )
        await hass.async_block_till_done()
        before = phone_states(hass)["kitchen"]
        assert before["state"] == "in_call"
        assert connection.events[-1]["state"] == "ringing"
        assert connection.events[-1]["can_attach_media"]
        dialog_count = len(dialog_updates)
        calls.observe_leg(
            session.call_id,
            "browser:kitchen",
            kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="kitchen",
            state="cancelled",
        )
        await hass.async_block_till_done()
        assert phone_states(hass)["kitchen"] == before
        assert len(dialog_updates) == dialog_count, (
            "HA media ownership is not a changed SIP dialog"
        )
        assert connection.events[-1]["state"] == "in_call"
        assert not connection.events[-1]["can_attach_media"]
        assert connection.events[-1]["sequence"] == session.event_context.sequence
        assert connection.events[-1]["revision"] == session.revision
        previous = deepcopy(connection.events)
        observer.refresh()
        assert connection.events == previous, (
            "Unchanged snapshots must remain suppressed"
        )
        from custom_components.voip_stack.ha.presentation.browser_phone_runtime import (
            _publish_account_state,
        )

        _publish_account_state(hass, endpoint_id="kitchen")
        await hass.async_block_till_done()
        assert connection.events == previous, (
            "Identical HA cache publication must remain suppressed"
        )
    finally:
        connection.subscriptions[1]()
        detach_dialog()


async def test_terminal_commit_replay_preserves_native_idle_scope_and_successor(
    hass, phones, hass_admin_user
):
    from homeassistant.helpers import entity_registry as er

    er.async_get(hass).async_get_or_create(
        "event", "voip_stack", "voip_stack_call_event"
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor", "voip_stack", "native_kitchen_access"
    )
    phones.endpoints.update(
        "kitchen", kind=EndpointKind.SIP_ACCOUNT, username="kitchen",
        entity_ids={entity.entity_id},
    )
    connection = Connection(hass_admin_user)
    websocket_api.websocket_subscribe_account_state(
        hass, connection, {"id": 2, "endpoint_id": "kitchen"}
    )
    try:
        calls = phones.calls
        with calls.state_operation():
            session = calls.upsert(
                "native-terminal-A", state="in_call", owner="bridge",
                caller="Kitchen", callee="Office", source_endpoint_id="kitchen",
                dest_endpoint_id="office",
            )
            calls.claim_endpoint(session.call_id, "kitchen", role="source")
            calls.observe_leg(session.call_id, "caller-A", kind=LegKind.SIP, role="caller",
                state="in_call", endpoint_id="kitchen")
        await hass.async_block_till_done()
        assert connection.events[-1]["connected_at"] > 0
        await calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(calls.terminate_call_wait, "remote_hangup"))
        await hass.async_block_till_done()
        terminal = session.committed_state
        assert terminal.phase == "terminated"
        assert connection.events[-1]["state"] == "idle"
        assert connection.events[-1]["call_id"] == session.call_id
        assert connection.events[-1]["generation"] == session.generation
        assert connection.events[-1]["connected_at"] == 0
        ended_events = deepcopy(connection.events)
        observer = phone_state_observer(hass)
        observer._committed(terminal)
        await hass.async_block_till_done()
        assert connection.events == ended_events
        assert not calls.sessions and not calls.endpoint_claims_snapshot()

        with calls.state_operation():
            successor = calls.upsert(
                "native-current-B", state="in_call", owner="bridge",
                caller="Kitchen", callee="Office", source_endpoint_id="kitchen",
                dest_endpoint_id="office",
            )
            calls.claim_endpoint(successor.call_id, "kitchen", role="source")
            calls.observe_leg(successor.call_id, "caller-B", kind=LegKind.SIP, role="caller",
                state="in_call", endpoint_id="kitchen")
        await hass.async_block_till_done()
        successor_events = deepcopy(connection.events)
        observer._committed(terminal)
        await hass.async_block_till_done()
        assert connection.events == successor_events
        assert connection.events[-1]["state"] == "in_call"
        assert connection.events[-1]["call_id"] == successor.call_id
        assert connection.events[-1]["connected_at"] == successor.event_context.connected_at_epoch
    finally:
        connection.subscriptions[2]()


async def test_mailbox_refresh_validates_routes_once_and_rereads_next_batch(hass, phones, monkeypatch):
    from unittest.mock import Mock
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.composition.mailbox import async_refresh_mailbox_state
    from custom_components.voip_stack.ha.configuration import parking_config, config_validation
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import ACCOUNT_STATE_EVENT

    entry = config_entry(hass)
    parking = {"access": "700", "slots": ["*71"], "timeout": 180}
    hass.config_entries.async_update_entry(entry, data={"parking": parking})
    phones.runtime.entry_configuration_signature = None  # Reconciliation has no reusable revision.
    validate_parking = Mock(wraps=parking_config._validated_settings)
    gather_routes = Mock(wraps=config_validation.entry_route_mappings)
    monkeypatch.setattr(parking_config, "_validated_settings", validate_parking)
    monkeypatch.setattr(config_validation, "entry_route_mappings", gather_routes)
    rows = []

    @callback
    def changed(event):
        rows.append(event.data)

    stop = hass.bus.async_listen(ACCOUNT_STATE_EVENT, changed)
    try:
        for index, expected in enumerate((True, False)):
            if index:
                # A mailbox alias now overlaps the parking slot.
                hass.config_entries.async_update_entry(entry, data={"parking": parking, "voicemail_own_code": "*71"})
            await async_refresh_mailbox_state(hass)
            await hass.async_block_till_done()
            assert {row["endpoint_id"] for row in rows} == {"kitchen", "office"}
            assert all(row["parking"]["enabled"] is expected for row in rows)
            assert all(row["voicemail"]["available"] is expected for row in rows)
            assert rows[0]["parking"] is not rows[1]["parking"]
            assert rows[0]["voicemail"] is not rows[1]["voicemail"]
            assert validate_parking.call_count == index + 1
            assert gather_routes.call_count == 2 * (index + 1)
            rows.clear()
    finally:
        stop()
