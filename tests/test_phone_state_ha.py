"""HA and SIP consumers read the same phone dialogs and mailbox state."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.ha.presentation import call_occurrence


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.helpers.trigger import TriggerConfig
from homeassistant.helpers.condition import ConditionConfig
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.ha.presentation.phone_state import phone_states, phone_state_observer
from custom_components.voip_stack.trigger import PhoneStateTrigger, CALL_EVENT
from custom_components.voip_stack.condition import (
    PhoneStateCondition,
    HasRingingCallCondition,
)
from custom_components.voip_stack.ha.automation.automation_context import current_execution
from custom_components.voip_stack.ha.automation.automation_routing import CALL_EVENT_SCHEMA_VERSION

pytestmark = pytest.mark.ha


@pytest.fixture
async def phones(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    for identity, extension in (("kitchen", "101"), ("office", "102")):
        endpoints.register(
            PhoneEndpoint(
                endpoint_id=identity,
                name=identity.title(),
                kind="sip_account", username=identity,
                device_id=identity + "-device",
                extension=extension,
                availability="available",
            )
        )
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    calls.bind_endpoint_registry(endpoints)
    entry.runtime_data = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=endpoints,
        phones=None,
        sip=calls,
    )
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    compose_call_runtime(hass, entry.runtime_data)
    yield SimpleNamespace(hass=hass, calls=calls, endpoints=endpoints, runtime=entry.runtime_data)
    await calls.shutdown()


async def test_phone_state_service_returns_same_calls_as_conditions(hass, phones):
    from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

    await _async_register_services(hass)
    session = phones.calls.upsert(
        "one",
        state="ringing",
        owner="router",
        caller="Office",
        callee="Kitchen",
        source_endpoint_id="office",
        dest_endpoint_id="kitchen",
    )
    phones.calls.add_leg(session.call_id, 'recipient-kitchen', kind=LegKind.SIP, role='callee', state='ringing', endpoint_id='kitchen')
    phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
    response = await hass.services.async_call(
        "voip_stack",
        "get_phone_state",
        {"device_id": "kitchen-device"},
        blocking=True,
        return_response=True,
    )
    assert (
        response["state"] == "ringing" and response["calls"][0]["peer_name"] == "Office"
    )
    assert response["calls"][0]["call_id"] == session.call_id
    assert response["calls"][0]["generation"] == session.generation
    assert snapshot(phones.runtime, "kitchen")[0].peer_user == "office"
    for kind, options in (
        (PhoneStateCondition, {"phone": "kitchen-device", "state": "ringing"}),
        (HasRingingCallCondition, {"phone": "kitchen-device"}),
    ):
        condition = kind(hass, ConditionConfig(options=options))
        assert condition._async_check()
    response["calls"].clear()
    assert phone_states(hass)["kitchen"]["calls"]


async def test_sip_only_account_sensors_follow_committed_dialogs_and_teardown(hass, phones):
    from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor
    from tests.test_native_phone_primitives_ha import platform_for
    from tests.terminal_test_inputs import legacy_intent_for

    entry = hass.config_entries.async_entries("voip_stack")[0]
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "sensor")
    sensors = [PhoneEndpointCallStateSensor(hass, endpoint, phones.endpoints)
               for endpoint in phones.endpoints.endpoints]
    assert all(not sensor.endpoint.account_device_id for sensor in sensors)
    changes = []
    detach = phone_state_observer(hass).subscribe(lambda update, _context: changes.append(update))
    try:
        await platform.async_add_entities(sensors)
        await hass.async_block_till_done()
        assert all(hass.states.get(sensor.entity_id).state == "idle" for sensor in sensors)
        with phones.calls.state_operation():
            session = phones.calls.upsert("sip-only", state="in_call", owner="router",
                caller="Office", callee="Kitchen", source_endpoint_id="office", dest_endpoint_id="kitchen")
            for identity, role in (("office", "caller"), ("kitchen", "callee")):
                phones.calls.observe_leg(session.call_id, "sip-" + identity, kind=LegKind.SIP,
                    role=role, state="in_call", endpoint_id=identity)
                phones.calls.claim_endpoint(session.call_id, identity,
                    role="source" if identity == "office" else "destination")
        await hass.async_block_till_done()
        assert len(session.legs) == 2 and all(leg.kind is LegKind.SIP for leg in session.legs.values())
        assert all(phone["state"] == "in_call" for phone in phone_states(hass).values())
        assert {update["endpoint_id"] for update in changes if update["phone"]["state"] == "in_call"} == {
            "office", "kitchen"}
        assert all(hass.states.get(sensor.entity_id).state == "in_call" for sensor in sensors)
        await phones.calls.terminate_call_wait(session.call_id,
            intent=legacy_intent_for(phones.calls.terminate_call_wait, "test_done"))
        await hass.async_block_till_done()
        assert all(hass.states.get(sensor.entity_id).state == "idle" for sensor in sensors)
        assert not phones.calls.sessions
    finally:
        detach()
        await platform.async_reset()


@pytest.mark.parametrize("kind", ["browser", "esphome"])
async def test_legacy_phone_sensors_follow_canonical_owner(hass, phones, monkeypatch, kind):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor
    from custom_components.voip_stack.ha.presentation import esphome_state_bridge
    from tests.test_native_phone_primitives_ha import platform_for
    from tests.terminal_test_inputs import legacy_intent_for

    endpoint = PhoneEndpoint("legacy", "Legacy phone", kind, username="legacy",
                             device_id="legacy-device", availability="available")
    phones.endpoints.register(endpoint)
    entry = hass.config_entries.async_entries("voip_stack")[0]
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "sensor")
    sensor = PhoneEndpointCallStateSensor(hass, endpoint, phones.endpoints)
    try:
        await platform.async_add_entities([sensor])
        if kind == "browser":
            with phones.calls.state_operation():
                session = phones.calls.upsert("legacy-browser", state="in_call", owner="router",
                    source_endpoint_id=endpoint.endpoint_id)
                phones.calls.observe_leg(session.call_id, "browser:legacy", kind=LegKind.BROWSER,
                    role='browser_phone', projects_account=True, state="in_call", endpoint_id=endpoint.endpoint_id)
                phones.calls.claim_endpoint(session.call_id, endpoint.endpoint_id, role="source")
        else:
            monkeypatch.setattr(esphome_state_bridge, "_get_voip_devices", AsyncMock(return_value=[{
                "device_id": endpoint.device_id, "name": endpoint.name,
                "entities": {"voip_state": "sensor.legacy_native"},
            }]))
            await esphome_state_bridge.async_emit_state_event(hass, "sensor.legacy_native", "in_call", "calling",
                expected_endpoint_id=endpoint.endpoint_id, expected_call_id="physical:legacy")
        await hass.async_block_till_done()
        assert phone_states(hass)[endpoint.endpoint_id]["state"] == "in_call"
        assert hass.states.get(sensor.entity_id).state == "in_call"
        if kind == "browser":
            await phones.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(phones.calls.terminate_call_wait, "test_done"))
        else:
            await esphome_state_bridge.async_emit_state_event(hass, "sensor.legacy_native", "idle", "in_call",
                expected_endpoint_id=endpoint.endpoint_id, expected_call_id="physical:legacy")
        await hass.async_block_till_done()
        assert phone_states(hass)[endpoint.endpoint_id]["state"] == "idle"
        assert hass.states.get(sensor.entity_id).state == "idle"
    finally:
        await platform.async_reset()


@pytest.mark.parametrize("kind", ["sip_account", "browser"])
async def test_phone_sensor_preserves_documented_call_attributes(hass, phones, tmp_path, kind):
    import json
    from copy import deepcopy
    from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor
    from tests.test_native_phone_primitives_ha import platform_for
    from tests.terminal_test_inputs import legacy_intent_for

    endpoint = PhoneEndpoint("subject", "Subject", kind, username="subject",
                             device_id="subject-device", availability="available")
    phones.endpoints.register(endpoint)
    entry = hass.config_entries.async_entries("voip_stack")[0]
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "sensor")
    sensor = PhoneEndpointCallStateSensor(hass, endpoint, phones.endpoints)
    updates, observed = [], {}
    detach = phone_state_observer(hass).subscribe(lambda update, _context: updates.append(deepcopy(update)))

    async def start(identity, *, incoming=False, ingress="extension"):
        source, destination = (("office", endpoint.endpoint_id) if incoming else (endpoint.endpoint_id, "office"))
        with phones.calls.state_operation():
            call = phones.calls.upsert(identity, state="in_call", owner="router",
                caller="Office" if incoming else "Subject", callee="Subject" if incoming else "Office",
                source_endpoint_id=source, dest_endpoint_id=destination, ingress=ingress)
            phones.calls.observe_leg(call.call_id, identity + "-leg",
                kind=LegKind.BROWSER if kind == "browser" else LegKind.SIP,
                role='browser_phone' if kind == "browser" else "callee" if incoming else "caller",
                projects_account=kind == "browser", state="in_call", endpoint_id=endpoint.endpoint_id)
            phones.calls.claim_endpoint(call.call_id, endpoint.endpoint_id,
                role="destination" if incoming else "source")
        await hass.async_block_till_done()
        return call

    def capture(stage):
        state = hass.states.get(sensor.entity_id)
        observed[stage] = {"state": state.state, "attributes": dict(state.attributes)}

    try:
        await platform.async_add_entities([sensor])
        first = await start("first", incoming=True, ingress="trunk")
        capture("first")
        phones.calls.release_endpoint_claim(first.call_id, endpoint.endpoint_id)
        second = await start("second")
        visible = {call["call_id"] for call in phone_states(hass)[endpoint.endpoint_id]["calls"]}
        if kind == "browser":
            # CallRegistry.release_endpoint_claim cancels its projected browser
            # participant; an independent SIP leg retains its own lifetime.
            assert first.legs["first-leg"].state == "cancelled"
            assert visible == {second.call_id}
        else:
            assert visible == {first.call_id, second.call_id}
            capture("two_active")
            assert not ({"call_id", "direction", "ingress", "peer_name", "terminal_reason"}
                        & observed["two_active"]["attributes"].keys())
        await phones.calls.terminate_call_wait(first.call_id,
            intent=legacy_intent_for(phones.calls.terminate_call_wait, "busy"))
        await hass.async_block_till_done()
        capture("second_after_old_terminal")
        await phones.calls.terminate_call_wait(second.call_id,
            intent=legacy_intent_for(phones.calls.terminate_call_wait, "remote_hangup"))
        await hass.async_block_till_done()
        capture("terminal")
        phones.endpoints.update(endpoint.endpoint_id, extension="500")
        await hass.async_block_till_done()
        capture("terminal_after_metadata_update")
        await start("third")
        capture("third")
        (tmp_path / "sensor-attributes-witness.json").write_text(json.dumps(
            {"observed": observed, "owner_updates": updates}, indent=2, default=str))
        expected = {
            "first": {"call_id": "first", "direction": "incoming", "ingress": "trunk", "peer_name": "Office"},
            "second_after_old_terminal": {"call_id": "second", "direction": "outgoing", "ingress": "extension", "peer_name": "Office"},
            "terminal": {"call_id": "second", "direction": "outgoing", "ingress": "extension", "peer_name": "Office", "terminal_reason": "remote_hangup"},
            "terminal_after_metadata_update": {"call_id": "second", "direction": "outgoing", "ingress": "extension", "peer_name": "Office", "terminal_reason": "remote_hangup"},
            "third": {"call_id": "third", "direction": "outgoing", "ingress": "extension", "peer_name": "Office"},
        }
        for stage, attributes in expected.items():
            assert observed[stage]["state"] == ("idle" if stage.startswith("terminal") else "in_call")
            assert {key: observed[stage]["attributes"].get(key) for key in attributes} == attributes
            if not stage.startswith("terminal"):
                assert not observed[stage]["attributes"].get("terminal_reason")
    finally:
        detach()
        for call in tuple(phones.calls.sessions.values()):
            await phones.calls.terminate_call_wait(call.call_id,
                intent=legacy_intent_for(phones.calls.terminate_call_wait, "test_done"))
        await platform.async_reset()


async def test_recipient_reservation_is_invisible_until_delivery_owns_a_leg(hass, phones):
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

    calls = phones.calls
    session = calls.upsert(
        "reserved-recipient", state="calling", owner="router",
        caller="Office", callee="Kitchen",
        source_endpoint_id="office", dest_endpoint_id="kitchen",
    )
    calls.claim_endpoint(session.call_id, "office", role="source")
    calls.claim_endpoint(session.call_id, "kitchen", role="destination")

    source = snapshot(phones.runtime, "office")
    assert len(source) == 1 and source[0].state == "trying"
    assert source[0].direction == "initiator"
    assert phone_states(hass)["office"]["state"] == "calling"
    assert not snapshot(phones.runtime, "kitchen")
    assert phone_states(hass)["kitchen"]["state"] == "idle"
    assert calls.get_session(session.call_id) is session and session.live

    calls.observe_leg(session.call_id, "recipient-kitchen", kind=LegKind.SIP, role="callee",
                      endpoint_id="kitchen", state="ringing")
    recipient = snapshot(phones.runtime, "kitchen")
    assert len(recipient) == 1 and recipient[0].state == "early"
    assert recipient[0].direction == "recipient"
    assert phone_states(hass)["kitchen"]["state"] == "ringing"
    assert snapshot(phones.runtime, "office")[0].state == "trying"


async def test_state_trigger_keeps_exact_call_context_and_suppresses_duplicate_state(
    hass, phones
):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    entry = hass.config_entries.async_entries("voip_stack")[0]
    device = async_ensure_endpoint_device(hass, entry, phones.endpoints.require("kitchen"), phones.endpoints)
    phones.endpoints.update("office", name=device.id)
    condition = PhoneStateCondition(hass, ConditionConfig(options={"phone": device.id, "state": "ringing"}))
    seen, tasks = [], []
    subject = PhoneStateTrigger(
        hass,
        TriggerConfig(
            "voip_stack.phone_state_changed",
            options={"phone": device.id, "to": "ringing"},
        ),
    )

    def runner(payload, description, context):
        async def action():
            await asyncio.sleep(0)
            execution = current_execution.get()
            seen.append((execution.token, payload["phone"]["state"]))

        task = asyncio.create_task(action())
        tasks.append(task)
        return task

    detach = await subject.async_attach_runner(runner)
    try:
        session = phones.calls.upsert(
            "one",
            state="ringing",
            owner="router",
            caller="Office",
            callee="Kitchen",
            source_endpoint_id="office",
            dest_endpoint_id="kitchen",
        )
        phones.calls.add_leg(session.call_id, 'recipient-kitchen', kind=LegKind.SIP, role='callee', state='ringing', endpoint_id='kitchen')
        phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
        await hass.async_block_till_done()
        hass.bus.async_fire(
            CALL_EVENT, {"call_id": session.call_id, "generation": session.generation}
        )
        await hass.async_block_till_done()
        await asyncio.gather(*tasks)
        assert seen == [(session.token, "ringing")]
        assert condition._async_check()
        assert current_execution.get() is None
    finally:
        detach()
    assert not phone_state_observer(hass).listeners


async def test_one_observer_fans_out_and_retains_identity_after_rename(
    hass, phones, monkeypatch
):
    from custom_components.voip_stack.ha.presentation import phone_state
    from custom_components.voip_stack.ha.presentation.call_projection import publish_bridge_projection

    scans = []
    original = phone_state.snapshot_all

    def scan(runtime):
        scans.append(True)
        return original(runtime)

    monkeypatch.setattr(phone_state, "snapshot_all", scan)
    observer = phone_state_observer(hass)
    changes, dialogs, activity = [], [], []
    detach = [
        observer.subscribe(lambda payload, _: changes.append(payload)),
        observer.subscribe(dialogs.append, kind="dialog"),
        observer.subscribe(activity.append, kind="activity"),
    ]
    assert len(scans) == 1
    try:
        session = phones.calls.upsert(
            "one",
            state="ringing",
            owner="router",
            caller="Office",
            callee="Kitchen",
            source_endpoint_id="office",
            dest_endpoint_id="kitchen",
        )
        phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
        phones.calls.observe_leg(session.call_id, "recipient-kitchen", kind=LegKind.SIP, role="callee",
                                  endpoint_id="kitchen", state="ringing")
        publish_bridge_projection(hass, session)
        await hass.async_block_till_done()
        scans.clear()
        phones.endpoints.update("kitchen", name="Dining room")
        await hass.async_block_till_done()
        assert len(scans) == 0
        assert observer.previous["kitchen"]["name"] == "Dining room"
        assert observer.previous["kitchen"]["calls"][0]["call_id"] == session.call_id
        assert changes[-1]["endpoint_id"] == "kitchen"
        assert dialogs and activity
        scans.clear()
        hass.bus.async_fire(
            CALL_EVENT, {"call_id": session.call_id, "generation": session.generation}
        )
        await hass.async_block_till_done()
        assert len(scans) == 0
    finally:
        for unsubscribe in detach:
            unsubscribe()
    scans.clear()
    hass.bus.async_fire(CALL_EVENT, {"call_id": "one"})
    await hass.async_block_till_done()
    assert scans == []
    assert not observer.unsubscribers


async def test_complete_registry_operation_publishes_without_a_manual_call_event(
    hass, phones
):
    from custom_components.voip_stack.ha.presentation.call_projection import publish_bridge_projection

    changes = []
    observer = phone_state_observer(hass)
    detach = observer.subscribe(
        lambda payload, _: changes.append(
            (payload, phones.calls.event_context("one").state)
        )
    )
    try:
        session = phones.calls.upsert(
            "one",
            state="connecting",
            owner="router",
            caller="Office",
            callee="Kitchen",
            source_endpoint_id="office",
            dest_endpoint_id="kitchen",
        )
        publish_bridge_projection(hass, session)
        with phones.calls.state_operation():
            phones.calls.transition(session.call_id, state="ringing")
            phones.calls.add_leg(session.call_id, 'recipient-kitchen', kind=LegKind.SIP, role='callee', state='ringing', endpoint_id='kitchen')
            phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
            assert changes == []
        await hass.async_block_till_done()
        assert len(changes) == 1
        assert changes[0][0]["phone"]["state"] == changes[0][1] == "ringing"
        assert changes[0][0]["call"]["caller"] == "Office"
        assert changes[0][0]["call"]["callee"] == "Kitchen"
        assert changes[0][0]["call"]["schema_version"] == CALL_EVENT_SCHEMA_VERSION
        phones.endpoints.update("kitchen", name="Dining room")
        await hass.async_block_till_done()
        assert changes[-1][0]["phone"]["state"] == "ringing"
        changes.clear()
        publish_bridge_projection(hass, session)
        await hass.async_block_till_done()
        kitchen = [
            (payload, state)
            for payload, state in changes
            if payload["endpoint_id"] == "kitchen"
        ]
        assert kitchen == [], "Replaying a presentation event must not recommit phone state"
    finally:
        detach()


@pytest.mark.parametrize("outer_context", [False, True])
async def test_mailbox_change_does_not_bind_an_unrelated_active_call(
    hass, phones, monkeypatch, outer_context
):
    from custom_components.voip_stack.ha.presentation import phone_state
    from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_CHANGED

    count = 0
    monkeypatch.setattr(
        phone_state,
        "mailbox_state",
        lambda _hass, _endpoint, *, counts=None: {
            "enabled": True,
            "waiting": bool(count),
            "new": count,
            "old": 0,
        },
    )
    session = phones.calls.upsert(
        "active",
        state="in_call",
        owner="router",
        source_endpoint_id="office",
        dest_endpoint_id="kitchen",
    )
    phones.calls.claim_endpoint(session.call_id, "kitchen", role="destination")
    seen, tasks = [], []
    subject = PhoneStateTrigger(
        hass,
        TriggerConfig(
            "voip_stack.mailbox_changed", options={"phone": "kitchen-device"}
        ),
    )

    def runner(payload, description, context):
        async def action():
            seen.append((current_execution.get(), payload["phone"]["mailbox"]["new"]))

        task = asyncio.create_task(action())
        tasks.append(task)
        return task

    detach = await subject.async_attach_runner(runner)
    try:
        count = 1
        from custom_components.voip_stack.ha.automation.automation_context import CallExecution

        binding = (
            current_execution.set(CallExecution(session.token, {}))
            if outer_context
            else None
        )
        try:
            hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": "kitchen"})
        finally:
            if binding is not None:
                current_execution.reset(binding)
        await hass.async_block_till_done()
        await asyncio.gather(*tasks)
        assert seen == [(None, 1)]
    finally:
        detach()


@pytest.mark.parametrize('owned', [True, False])
async def test_esp_observation_cannot_release_a_pbx_owned_phone(hass, phones, monkeypatch, owned):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.presentation import esphome_state_bridge

    phones.endpoints.register(PhoneEndpoint(endpoint_id='esp', name='ESP', kind='esphome',
                                           device_id='esp-device', availability='available'))
    monkeypatch.setattr(esphome_state_bridge, '_get_voip_devices', AsyncMock(return_value=[{
        'device_id': 'esp-device', 'name': 'ESP', 'entities': {'voip_state': 'sensor.esp_state'},
    }]))
    changes = []
    remove = phone_state_observer(hass).subscribe(lambda data, _context: changes.append(data))
    try:
        if owned:
            session = phones.calls.upsert('sip-call', state='in_call', owner='bridge', source_endpoint_id='esp')
            phones.calls.claim_endpoint(session.call_id, 'esp', role='source')
            identity = session.call_id
            before = (session.event_context.state, session.event_context.sequence)
        else:
            identity = 'physical:esp'
            await esphome_state_bridge.async_emit_state_event(
                hass, 'sensor.esp_state', 'in_call', 'calling',
                expected_endpoint_id='esp', expected_call_id=identity,
            )
            assert phone_states(hass)['esp']['state'] == 'in_call'
        await esphome_state_bridge.async_emit_state_event(
            hass, 'sensor.esp_state', 'idle', 'in_call',
            expected_endpoint_id='esp', expected_call_id=identity,
        )
        if owned:
            assert phones.endpoints.require('esp').active_call_id == identity
            assert (session.event_context.state, session.event_context.sequence) == before
            assert phone_states(hass)['esp']['state'] == 'in_call'
        else:
            assert phones.endpoints.require('esp').active_call_id == ''
            assert phone_states(hass)['esp']['state'] == 'idle'
            assert changes[-1]['phone']['state'] == 'idle'
    finally:
        remove()


async def test_released_caller_leg_keeps_the_connected_party(hass, phones):
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state

    calls = call_registry(hass)
    with calls.state_operation():
        session = calls.upsert("outgoing", state="in_call", owner='browser_phone', caller="Office",
                               callee="Casa", connected_party="Mario Rossi",
                               source_endpoint_id="office", endpoint_id="office")
        calls.claim_endpoint(session.call_id, "office", role="source")
        calls.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                          endpoint_id="office", state="in_call")
    await hass.async_block_till_done()
    assert _account_state(hass, "office")["peer_name"] == "Mario Rossi"

    calls.release_endpoint_claim(session.call_id, "office")
    await hass.async_block_till_done()
    terminal = _account_state(hass, "office")
    assert (terminal["terminal_reason"], terminal["callee"], terminal["peer_name"]) == (
        "forwarded", "Casa", "Mario Rossi",
    )


async def test_registry_commit_updates_card_and_releases_losing_browser_without_manual_events(hass, phones):
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

    calls = call_registry(hass)
    with calls.state_operation():
        session = calls.upsert('automatic', state='ringing', owner='browser_phone',
                               caller='Office', callee='Kitchen',
                               dest_endpoint_id='kitchen', endpoint_id='kitchen')
        calls.claim_endpoint(session.call_id, 'kitchen', role='destination')
        calls.observe_leg(session.call_id, 'browser:kitchen', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                          endpoint_id='kitchen', state='ringing')
    await hass.async_block_till_done()
    assert _account_state(hass, 'kitchen')['state'] == 'ringing'
    calls.transition(session.call_id, state='in_call', expected_generation=session.generation)
    calls.observe_leg(session.call_id, 'browser:kitchen', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                      endpoint_id='kitchen', state='in_call')
    await hass.async_block_till_done()
    assert _account_state(hass, 'kitchen')['state'] == 'in_call'
    assert phone_states(hass)['kitchen']['state'] == 'in_call'
    assert all(dialog.state == 'confirmed' for dialog in snapshot(phones.runtime, 'kitchen'))
    calls.release_endpoint_claim(session.call_id, 'kitchen')
    await hass.async_block_till_done()
    assert phone_states(hass)['kitchen']['state'] == 'idle'
    # The public envelope retains its terminal Call-ID for provenance.
    assert not phones.runtime.browser_phone_states['kitchen'].get('call_id')
    assert _account_state(hass, 'kitchen')['state'] == 'idle'
    assert not calls.event_context(session.call_id).terminal_summary_claimed
    assert session.live
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    previous_snapshot = session.committed_state
    terminal_events = []
    unsubscribe = hass.bus.async_listen(CALL_EVENT, lambda event: terminal_events.append(event.data))
    try:
        await calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await hass.async_block_till_done()
    finally:
        unsubscribe()
    ended = [event for event in terminal_events if event.get('terminal_reason')]
    assert len(ended) == 1
    assert (ended[0]['call_id'], ended[0]['generation'], ended[0]['terminal_reason']) == (
        session.call_id, session.generation, session.termination_intent.reason)
    publisher = _integration_services(hass).get('state_publisher')
    assert not publisher.delivered and not publisher.activities
    successor = calls.upsert(session.call_id, state='ringing', caller='Next caller', callee='Office')
    assert successor.generation != session.generation
    expected = {key: dict(value) for key, value in publisher.delivered.items()}
    expected_activities = dict(publisher.activities)
    assert set(expected) == {(successor.call_id, successor.generation)}
    for scope, endpoint in (('sip_bridge', ''), ('phone', 'kitchen')):
        publisher.acknowledge(session, scope, endpoint)
        publisher.acknowledge(session, scope, endpoint, snapshot=previous_snapshot)
    assert publisher.delivered == expected
    assert publisher.activities == expected_activities


async def test_retained_answered_caller_does_not_answer_new_browser_destination(hass, phones):
    calls = phones.calls
    session = calls.upsert('retained', state='in_call', owner='router', caller='SIP caller')
    with calls.state_operation():
        calls.transition(session.call_id, owner='browser_phone', state='ringing',
                         endpoint_id='kitchen', dest_endpoint_id='kitchen', callee='Kitchen')
        calls.claim_endpoint(session.call_id, 'kitchen', role='destination')
        calls.observe_leg(session.call_id, 'browser:kitchen', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                          endpoint_id='kitchen', state='ringing')
    assert session.state == 'in_call'
    assert session.legs['browser:kitchen'].state == 'ringing'
    assert phone_states(hass)['kitchen']['state'] == 'ringing'


async def test_outgoing_browser_state_never_creates_browser_leg_for_sip_destination(hass, phones):
    phones.endpoints.register(PhoneEndpoint(endpoint_id='desk', name='Desk', kind='sip_account'))
    session = phones.calls.upsert('outgoing', state='remote_ringing', owner='browser_phone',
                                  endpoint_id='office', source_endpoint_id='office',
                                  dest_endpoint_id='desk')
    assert not session.legs, 'Presentation metadata cannot create a participant'
    with phones.calls.state_operation():
        phones.calls.claim_endpoint(session.call_id, 'office', role='source')
        phones.calls.observe_leg(session.call_id, 'browser:office', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                                endpoint_id='office', state='remote_ringing')
    assert 'browser:desk' not in session.legs
    assert session.legs['browser:office'].state == 'remote_ringing'


async def test_control_precondition_uses_the_selected_leg_not_the_last_published_state(hass, phones):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.pbx.call.snapshots import CallPrecondition
    from custom_components.voip_stack.ha.runtime.call_guards import validate_call_snapshot

    calls = phones.calls
    session = calls.upsert('retained-guard', state='in_call', owner='router',
                           source_endpoint_id='office', dest_endpoint_id='kitchen')
    calls.observe_leg(session.call_id, 'browser:office', kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id='office', state='in_call')
    calls.observe_leg(session.call_id, 'browser:kitchen', kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id='kitchen', state='ringing')
    guard = CallPrecondition.capture(session)
    call_occurrence.event_fields(calls, session.call_id, 'remote_ringing')
    assert guard.matches(session)
    validate_call_snapshot(calls, session.call_id, endpoint_id='kitchen', expected_state='ringing')
    validate_call_snapshot(calls, session.call_id, endpoint_id='office', expected_state='in_call')
    with pytest.raises(ServiceValidationError):
        validate_call_snapshot(calls, session.call_id, endpoint_id='kitchen', expected_state='in_call')
    calls.observe_leg(session.call_id, 'browser:kitchen', kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id='kitchen', state='in_call')
    assert not guard.matches(session)


@pytest.mark.parametrize("service,extra", [
    ("hangup", {}), ("decline", {}), ("transfer", {"destination": "101"}),
    ("send_dtmf", {"digits": "5"}), ("cancel_deadline", {}),
])
async def test_absorbed_public_id_cannot_control_retained_call_through_native_services(
    hass, phones, service, extra,
):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    await _async_register_services(hass)
    calls = phones.calls
    original = calls.upsert("original", state="in_call", owner="bridge",
                            source_endpoint_id="office", dest_endpoint_id="kitchen")
    consultation = calls.upsert("consultation", state="in_call", owner="bridge",
                                source_endpoint_id="office", dest_endpoint_id="kitchen")
    surviving_leg = calls.add_leg("consultation", "consultation", kind=LegKind.SIP, role="callee", state="in_call")
    with SessionHandoff(calls, original, consultation):
        calls.remove_leg("consultation", surviving_leg.leg_id)
        original.add_leg(surviving_leg)
        calls.add_leg("original", surviving_leg.leg_id, kind=LegKind.SIP, role="callee", state="in_call")
        original.absorb_consultation(consultation)
    await calls.request_termination("consultation", legacy_intent_from(TerminationIntent, "forwarded"))
    assert calls.resolve_session_id("consultation") == "original"
    with pytest.raises(ServiceValidationError, match="absorbed"):
        await hass.services.async_call("voip_stack", service,
            {"call_id": "consultation", **extra}, blocking=True)
    assert calls.get_session("original") is original and original.live
    assert original.legs["consultation"] is surviving_leg and not surviving_leg.closed


async def test_batched_independent_calls_keep_each_phone_trigger_context(hass, phones):
    changes = []
    remove = phone_state_observer(hass).subscribe(lambda payload, _: changes.append(payload))
    try:
        with phones.calls.state_operation():
            for name in ('kitchen', 'office'):
                session = phones.calls.upsert('call-' + name, state='ringing', owner='router',
                                               callee=name, dest_endpoint_id=name)
                phones.calls.claim_endpoint(session.call_id, name, role='destination')
                phones.calls.observe_leg(session.call_id, 'recipient-' + name, kind=LegKind.SIP, role='callee',
                                          endpoint_id=name, state='ringing')
        assert {p['endpoint_id']: p['call']['call_id'] for p in changes} == {
            'kitchen': 'call-kitchen', 'office': 'call-office',
        }
        assert all(p['call']['sequence'] == phones.calls.event_context(p['call']['call_id']).sequence
                   for p in changes)
    finally:
        remove()


async def test_queue_agent_change_pushes_phone_projection_without_call_or_entity_change(hass, phones):
    from custom_components.voip_stack.ha.configuration.const import EVENT_QUEUE_CHANGED

    state = {"value": "available"}
    phones.runtime.queues = SimpleNamespace(phone_summary=lambda endpoint_id: [
        {"queue_id": "stable-queue", "name": "Support", "state": state["value"],
         "logged_in": state["value"] != "logged_out", "paused": state["value"] == "paused",
         "waiting": 0, "busy": False}] if endpoint_id == "kitchen" else [])
    changes = []
    remove = phone_state_observer(hass).subscribe(changes.append, kind="projection")
    try:
        state["value"] = "paused"
        hass.bus.async_fire(EVENT_QUEUE_CHANGED)
        await hass.async_block_till_done()
        assert len(changes) == 1
        assert changes[0].phones["kitchen"]["queue_states"][0]["state"] == "paused"
        state["value"] = "logged_out"
        hass.bus.async_fire(EVENT_QUEUE_CHANGED)
        await hass.async_block_till_done()
        assert changes[-1].phones["kitchen"]["queue_states"][0]["logged_in"] is False
    finally:
        remove()
