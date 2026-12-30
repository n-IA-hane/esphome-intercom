"""Native contact selection keeps the real IVR Script bound to its CallToken."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
import socket

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.automation import automation_call
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.configuration.contact_devices import (
    async_sync_automation_contact_devices,
    automation_contact_device_identifier,
    automation_contact_event_unique_id,
)
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, DOMAIN
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDatagramQueueProtocol

from .test_automation_contact_device_ha import contact_entry
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_automation_originate_ha import lab as lab, assert_call_resources_released, tts_fixture
from .test_trunk_calls_ha import sip_test_account

pytestmark = pytest.mark.ha


def contact_selection(hass, entry, subentry, field):
    async_sync_automation_contact_devices(hass, entry)
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN,
        automation_contact_device_identifier(entry.entry_id, "welcome-id")), entry.entry_id)
    if field == "destination_device":
        return device.id
    entity = er.async_get(hass).async_get_or_create("event", DOMAIN,
        automation_contact_event_unique_id(entry.entry_id, "welcome-id"), config_entry=entry,
        config_subentry_id=subentry.subentry_id, device_id=device.id, suggested_object_id="welcome_call")
    return entity.entity_id


@pytest.mark.parametrize("ingress, expected", [
    ("trunk", "Alice from outside, +390212345678, on Office line"),
    ("extension", "Alice from an internal phone"),
])
async def test_documented_contact_example_reports_the_caller_and_line(
    hass, custom_integration_path, ingress, expected,
):
    """Run the cookbook's example and read every call field it lists."""
    from pathlib import Path
    import re

    import yaml
    from homeassistant.setup import async_setup_component

    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.ha.configuration.contact_devices import automation_contact_records
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    guide = (Path(__file__).parents[1] / "docs" / "AUTOMATION_DIALPLAN.md").read_text()
    example = next(config for block in re.findall(r"```yaml\n(.*?)```", guide, re.DOTALL)
                   if isinstance(config := yaml.safe_load(block), dict)
                   and config.get("alias") == "Tell me who is calling Welcome")
    entry, subentry = contact_entry(hass)
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="trunk",
        title="Office line", unique_id="trunk:office", data={"trunk_id": "office"}))
    example["triggers"][0]["options"]["destination_entity"] = contact_selection(
        hass, entry, subentry, "destination_entity")
    endpoints, calls = EndpointRegistry(), CallRegistry(allow_dark_sessions=True)
    calls.activate()
    entry.runtime_data = VoipStackRuntime({}, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=calls)
    compose_call_runtime(hass, entry.runtime_data)
    notices, forwards = [], []
    hass.services.async_register("persistent_notification", "create", lambda call: notices.append(dict(call.data)))
    hass.services.async_register(DOMAIN, "forward", lambda call: forwards.append(dict(call.data)))
    assert await async_setup_component(hass, "automation", {"automation": [example]})
    await hass.async_block_till_done()
    session = calls.upsert("documented-welcome", state="ringing", owner="automation", caller="Alice",
        callee="Welcome", route_kind="automation", ingress=ingress, caller_number="+390212345678",
        **({"inbound_trunk_id": "office"} if ingress == "trunk" else {}))
    application = attach_automation_application(
        hass, session, None, automation_contact_records(entry)["welcome-id"], "127.0.0.1")
    try:
        automation_call.queue_automation_request(application)
        await hass.async_block_till_done()
        assert [(item["title"], " ".join(item["message"].split())) for item in notices] == [
            ("Call for Welcome", expected)]
        assert forwards == [{"destination": "Reception"}]
    finally:
        await calls.shutdown()


@pytest.mark.parametrize("field", ["destination_device", "destination_entity"])
@pytest.mark.parametrize("route_kind", ["direct", "transfer", "automation"])
async def test_selected_contact_filter_keeps_observations_and_same_call_reentry(hass, field, route_kind):
    from custom_components.voip_stack.ha.configuration.contact_devices import automation_contact_records
    from custom_components.voip_stack.ha.automation.automation_routing import matches_call
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    entry, subentry = contact_entry(hass)
    selected = contact_selection(hass, entry, subentry, field)
    endpoints = EndpointRegistry()
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    entry.runtime_data = VoipStackRuntime({}, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=calls)
    compose_call_runtime(hass, entry.runtime_data)
    contact = automation_contact_records(entry)["welcome-id"]
    session = calls.upsert("welcome-forward-reentry", state="ringing", owner="automation",
        caller="Caller", callee="Welcome", route_kind=route_kind)
    payload = {"call_id": session.call_id, "generation": session.generation, "direction": "incoming",
        "state": "ringing", "event_type": "automation_requested", "callee": "Welcome", "route_kind": route_kind}
    options = {field: selected}
    assert not matches_call(payload, options, hass=hass)
    assert not matches_call(payload, {"destination": "Welcome"}, hass=hass)
    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    # Conditions and the Event entity must follow the acquired service even
    # when a consumer changes the version-2 presentation fields on its row.
    contact.metadata.update(virtual_endpoint="paging", automation_timeout=400)
    application = attach_automation_application(hass, session, None, contact, "127.0.0.1")
    from custom_components.voip_stack.event import AutomationContactCallEvent
    native_event = AutomationContactCallEvent(hass, entry, contact)
    assert native_event._matches(payload)
    assert application.policy.settings.idle_timeout == 30
    application_control = session.control
    runs = []

    def run_action(variables, *_args):
        runs.append(variables["call"])
        completed = hass.loop.create_future()
        completed.set_result(object())
        return completed

    subject = trigger.VoipCallTrigger(hass, TriggerConfig("voip_stack.call_received", options=options))
    remove = await subject.async_attach_runner(run_action)
    try:
        automation_call.queue_automation_request(application)
        await hass.async_block_till_done()
        assert len(runs) == 1
        assert matches_call(payload, options, hass=hass)
        assert matches_call(payload, {"destination": "Welcome"}, hass=hass)
        assert not matches_call({**payload, "generation": session.generation + 1}, options, hass=hass)
        assert not matches_call({**payload, "generation": session.generation + 1},
            {"destination": "Welcome"}, hass=hass)
        forwarding = application_control.admit_route()
        calls.transition(session.call_id, owner="router", state="ringing", callee="Test", route_kind="transfer")
        forwarded = {**payload, "callee": "Test", "event_type": "ringing", "route_kind": "transfer"}
        assert not matches_call(forwarded, options, hass=hass)
        assert not matches_call(payload, {"destination": "Welcome"}, hass=hass)
        await hass.async_block_till_done()
        assert len(runs) == 1
        # Observation triggers retain their existing contract during handoff.
        # Event Entity history separately follows the original CallToken.
        for event_type in ("dtmf", "ended", "missed", "failed"):
            assert matches_call({**forwarded, "event_type": event_type}, options, hass=hass)
        # A failed forward may resume Welcome; another actual route may enter
        # it again without changing the call's generation.
        forwarding.finish()
        calls.transition(session.call_id, control=application_control, state="ringing", callee="Welcome", route_kind=route_kind)
        application.require_current(session.generation)
        assert matches_call(payload, options, hass=hass)
        automation_call.queue_automation_request(application)
        await hass.async_block_till_done()
        assert len(runs) == 2 and all(run["call_id"] == session.call_id
            and run["generation"] == session.generation for run in runs)
        application.outgoing = True
        assert not matches_call(payload, options, hass=hass)
        assert not matches_call(payload, {"destination": "Welcome"}, hass=hass)
    finally:
        remove()
        await calls.shutdown()


@pytest.mark.parametrize("field", ["destination_device", "destination_entity"])
async def test_selected_contact_forward_to_card_does_not_retrigger(lab, monkeypatch, field):
    """A retained Welcome application must not select the forwarded card's ringing."""
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.pbx.call.phases import LegPhase, SessionPhase

    entry = lab.hass.config_entries.async_entries(DOMAIN)[0]
    metadata = {"virtual_endpoint": "automation", "automation_timeout": 30}
    subentry = ConfigSubentry(subentry_type="contact", title="Welcome", unique_id="contact:welcome-id",
        data={"id": "welcome-id", "name": "Welcome", "metadata": metadata})
    lab.hass.config_entries.async_add_subentry(entry, subentry)
    contact = RosterEntry("welcome-id", name="Welcome", ha_bridge=True, metadata=metadata)
    endpoint = PhoneEndpoint(endpoint_id="test-card", name="Test", device_id="test-card-device",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}))
    lab.runtime.endpoints.register(endpoint)
    from .browser_document_test_inputs import connect_browser

    connect_browser(lab.runtime, endpoint.endpoint_id, document_id="automation-contact-card")
    lab.roster.extend([contact, RosterEntry("Test", metadata={"local_ha": True,
        "endpoint_id": endpoint.endpoint_id, "endpoint_kind": endpoint.kind.value})])
    lab.runtime.directory.replace(lab.roster)
    selected = contact_selection(lab.hass, entry, subentry, field)
    config = await trigger.VoipCallTrigger.async_validate_config(lab.hass, {"options": {field: selected}})
    subject = trigger.VoipCallTrigger(lab.hass,
        TriggerConfig("voip_stack.call_received", options=config["options"]))
    tts_fixture(monkeypatch, lab)
    actions = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA([
        {"action": "voip_stack.tts_say", "data": {"tts_entity_id": "tts.test", "message": "Wake up"}},
        {"action": "voip_stack.forward", "data": {"destination": "Test", "on_failure": "terminate"}},
    ]))
    script = Script(lab.hass, actions, "Welcome forwards to a card", DOMAIN)
    runs, ringing = [], asyncio.Event()
    events = []

    def run_action(variables, _description, context):
        task = lab.hass.async_create_task(script.async_run(variables, context=context))
        runs.append(task)
        return task

    remove_trigger = await subject.async_attach_runner(run_action)

    @callback
    def observe(event):
        data = dict(event.data)
        events.append(data)
        if data.get("state") == "ringing" and data.get("callee") == "Test":
            ringing.set()

    remove_observer = lab.hass.bus.async_listen(CALL_EVENT, observe)
    account = sip_test_account(lab, "bedroom1")
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    client = SipCallClient(local_ip="127.0.0.2", local_name="Caller", local_uri_user=account.username,
        local_sip_port=0, local_rtp_port=audio.getsockname()[1], username=account.username,
        password=account.password, supported_formats=[AudioFormat(16000, frame_ms=20)])
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    client.audio_rtp_socket = audio
    call_id = client.dialog_ids.call_id

    def observe_offer(record):
        if (any(leg.leg_id == call_id for leg in record.snapshot.legs)
                and any(leg.endpoint_id == endpoint.endpoint_id
                        and leg.phase is LegPhase.RINGING for leg in record.snapshot.legs)):
            ringing.set()

    remove_commits = lab.calls.subscribe_committed(observe_offer)
    try:
        result = await client.invite(target="welcome-id", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        assert result in {"ringing", "in_call"}
        await asyncio.wait_for(ringing.wait(), 3)
        session = lab.calls.get_session(call_id)
        application = automation_call.automation_call(lab.hass, call_id)
        assert session is not None and application is not None
        # TTS answered this Call before forwarding. Only the offered browser
        # Leg rings; the retained application cannot reacquire routing rights.
        assert session.answer_committed and session.phase is SessionPhase.ESTABLISHED
        offered = find_document_participant(session, endpoint.endpoint_id)
        assert offered is not None and offered.phase is LegPhase.RINGING
        assert not application.commit_receipt.current
        assert lab.calls.resolve_session_id(call_id) == session.call_id
        state = _account_state(lab.hass, endpoint.endpoint_id)
        assert state["state"] == "ringing" and state["call_id"] == session.call_id
        assert len(runs) == 1, events
    finally:
        remove_commits()
        remove_trigger()
        remove_observer()
        await client.terminate()
        session = lab.calls.get_session(call_id)
        if session is not None:
            await asyncio.wait_for(session.terminated.wait(), 3)
        for task in runs:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await client.close()
        audio.close()
        assert_call_resources_released(lab)


@pytest.mark.parametrize("field", ["destination_device", "destination_entity"])
@pytest.mark.parametrize("digits", ["1", "111", "0042"])
@pytest.mark.parametrize(("forward_input", "collection_status"), [
    ("templated", "timeout"), ("extension", "timeout"),
    ("collected", "timeout"), ("collected", "received"),
])
async def test_native_selected_contact_script_speaks_collects_and_forwards_same_call(
    lab, monkeypatch, field, digits, forward_input, collection_status,
):
    entry = lab.hass.config_entries.async_entries(DOMAIN)[0]
    raw = {"id": "welcome-id", "name": "Welcome", "extension": "665",
        "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}}
    subentry = ConfigSubentry(subentry_type="contact", title="Welcome", unique_id="contact:welcome-id", data=raw)
    lab.hass.config_entries.async_add_subentry(entry, subentry)
    if forward_input in {"extension", "collected"}:
        from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id, sync_registry_from_entry

        bedroom = phone_subentry_by_endpoint_id(entry, "bedroom0")
        assert bedroom is not None
        lab.hass.config_entries.async_update_subentry(entry, bedroom,
            data={**bedroom.data, "extension": digits})
        sync_registry_from_entry(lab.hass, entry)
        lab.roster[:] = [replace(row, extension=digits) if row.id == "bedroom0" else row
            for row in lab.roster]
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries

    # The shared outgoing-call fixture has an unconfigured Wakeup-Caller row.
    # Compare the configured directory, not that temporary outgoing-only actor.
    registrar = lab.runtime.services.get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    await lab.hass.async_block_till_done()
    directory_targets = {row.id: (row.extension, row.sip_uri) for row in lab.runtime.directory.snapshot()}
    assert {"bedroom0", "bedroom1", "welcome-id"} <= directory_targets.keys()
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    selected = contact_selection(lab.hass, entry, subentry, field)
    validated = await trigger.VoipCallTrigger.async_validate_config(lab.hass, {"options": {field: selected}})
    subject = trigger.VoipCallTrigger(lab.hass,
        TriggerConfig("voip_stack.call_received", options=validated["options"]))
    stream = tts_fixture(monkeypatch, lab)
    dtmf_results, dtmf_events, context_tokens = [], [], []
    original_say = automation_call.AutomationCall.say
    async def observe_say(application, call):
        execution = automation_call.current_execution.get()
        assert execution is not None
        context_tokens.append(("tts", execution.token, application.session.token))
        return await original_say(application, call)
    monkeypatch.setattr(automation_call.AutomationCall, "say", observe_say)
    original_wait = automation_call.AutomationCall.wait_for_dtmf
    original_forward = automation_call.AutomationCall.forward
    forward_targets = []
    async def observe_forward(application, destination, **kwargs):
        execution = automation_call.current_execution.get()
        assert execution is not None
        context_tokens.append(("forward", execution.token, application.session.token))
        forward_targets.append((application.session.token, destination))
        return await original_forward(application, destination, **kwargs)
    monkeypatch.setattr(automation_call.AutomationCall, "forward", observe_forward)
    async def observe_wait(application, call):
        execution = automation_call.current_execution.get()
        assert execution is not None
        context_tokens.append(("wait", execution.token, application.session.token))
        result = await original_wait(application, call)
        dtmf_results.append((application.session.token, result))
        return result
    monkeypatch.setattr(automation_call.AutomationCall, "wait_for_dtmf", observe_wait)
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
    remove_digits = lab.hass.bus.async_listen(SIP_DTMF_EVENT, lambda event: dtmf_events.append(dict(event.data)))
    wait_action = {"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 2, "max_digits": 32,
        "inter_digit_timeout": .1}}
    if collection_status == "received":
        wait_action["data"]["max_digits"] = len(digits)
    if forward_input == "collected":
        forward_data = {"use_collected_digits": True, "on_failure": "terminate"}
        if collection_status == "received":
            # The native action editor may retain an empty destination selector.
            forward_data["destination"] = ""
    elif forward_input == "extension":
        forward_data = {"destination": digits, "on_failure": "terminate"}
    else:
        wait_action["response_variable"] = "selection"
        forward_data = {
            "destination": "{{ 'bedroom0' if selection.digits in ['1', '111', '0042'] else 'invalid-selection' }}",
            "on_failure": "terminate"}
    actions = [
        {"action": "voip_stack.tts_say", "data": {"tts_entity_id": "tts.test", "message": "Wake up"}},
        wait_action,
        {"action": "voip_stack.forward", "data": forward_data},
    ]
    actions = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions))
    script = Script(lab.hass, actions, "Native Welcome IVR", DOMAIN)
    runs = []

    def run_action(variables, _description, context):
        task = lab.hass.async_create_task(script.async_run(variables, context=context))
        runs.append(task)
        return task

    remove = await subject.async_attach_runner(run_action)
    account = sip_test_account(lab, "bedroom1")
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    client = SipCallClient(local_ip="127.0.0.2", local_name="Caller", local_uri_user=account.username,
        local_sip_port=0, local_rtp_port=audio.getsockname()[1], username=account.username,
        password=account.password, supported_formats=[AudioFormat(16000, frame_ms=20)])
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    client.audio_rtp_socket = audio
    call_id = client.dialog_ids.call_id
    try:
        result = await client.invite(target="welcome-id", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result != "in_call":
            assert result == "ringing", result
            assert await client.wait_for_final(timeout=3) == "in_call"
        session = lab.calls.get_session(call_id)
        assert session is not None and session.owner == "automation"
        application = automation_call.automation_call(lab.hass, call_id)
        assert application is not None and application.contact.id == "welcome-id"
        token = session.token
        received = bytearray()
        async with asyncio.timeout(3):
            while len(received) < len(stream.pcm):
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                if any(packet.payload):
                    received.extend(packet.payload)
        expected = b"".join(stream.pcm[index:index + 2][::-1] for index in range(0, len(stream.pcm), 2))
        assert bytes(received) == expected
        async with asyncio.timeout(3):
            while application.operation is None or application.operation.get_name() != "automation-wait_for_dtmf":
                await asyncio.sleep(0)
        for digit in digits:
            assert await client.send_dtmf_info(digit)
            await asyncio.sleep(.02)
        async with asyncio.timeout(3):
            while not dtmf_results:
                await asyncio.sleep(0)
        assert dtmf_results == [(token, {"status": collection_status, "digits": digits})], dtmf_events
        async with asyncio.timeout(3):
            while not forward_targets:
                await asyncio.sleep(0)
        expected_target = "bedroom0" if forward_input == "templated" else digits
        assert forward_targets == [(token, expected_target)], forward_targets
        await asyncio.wait_for(lab.phones[0].answered.wait(), 3)
        await asyncio.gather(*runs)
        # The public action starts the session-owned forward task. The phone's
        # answer is sent before its native bridge commit updates the projection.
        forwarding = lab.calls.task_for(call_id, "forward")
        if forwarding is not None:
            await asyncio.wait_for(asyncio.shield(forwarding), 3)
        assert len(runs) == 1 and len(stream.calls) == 1
        assert context_tokens == [(phase, token, token) for phase in ("tts", "wait", "forward")]
        assert len(lab.phones[0].invites) == 1
        phone_address = lab.phones[0].transport.get_extra_info("sockname")
        assert lab.phones[0].invites[0].uri == f"sip:bedroom0@{phone_address[0]}:{phone_address[1]}"
        assert not lab.phones[1].invites
        assert lab.calls.get_session(call_id) is session and session.token == token and session.live
        assert session.callee == "bedroom0"
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
        assert {row.id: (row.extension, row.sip_uri) for row in lab.runtime.directory.snapshot()} == directory_targets
    finally:
        remove()
        remove_digits()
        for task in runs:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await client.close()
        audio.close()


@pytest.mark.parametrize("case", [
    "outside", "missing", "empty", "wrong_status", "invalid_digits", "too_long",
    "inactive", "stale_generation", "different_call", "different_generation",
])
async def test_collected_forward_rejects_missing_or_foreign_execution_without_dispatch(lab, monkeypatch, case):
    """The native service must never borrow another execution's keypad result."""
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution
    from custom_components.voip_stack.pbx.call.session import CallToken

    session = lab.calls.upsert("collected-forward-current", state="ringing", owner="automation",
        caller="Caller", callee="Welcome", route_kind="automation")
    contact = RosterEntry("welcome-id", metadata={"virtual_endpoint": "automation", "automation_timeout": 30})
    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    application = attach_automation_application(lab.hass, session, None, contact, "127.0.0.1")
    execution = CallExecution(session.token, {}, dtmf_result={"status": "received", "digits": "111"})
    data = {"use_collected_digits": True, "on_failure": "terminate"}
    if case == "outside":
        execution = None
        data.update(call_id=session.call_id, expected_generation=session.generation)
    elif case == "missing":
        execution.dtmf_result = None
    elif case == "empty":
        execution.dtmf_result = {"status": "timeout", "digits": ""}
    elif case == "wrong_status":
        execution.dtmf_result = {"status": "cancelled", "digits": "111"}
    elif case == "invalid_digits":
        execution.dtmf_result = {"status": "received", "digits": "sip:111@example.invalid"}
    elif case == "too_long":
        execution.dtmf_result = {"status": "received", "digits": "1" * 33}
    elif case == "inactive":
        execution.active = False
    elif case == "stale_generation":
        execution.token = CallToken(session.call_id, session.generation + 1)
    elif case == "different_call":
        other = lab.calls.upsert("collected-forward-other", state="ringing", owner="automation",
            caller="Other", callee="Welcome", route_kind="automation")
        data.update(call_id=other.call_id, expected_generation=other.generation)
    elif case == "different_generation":
        data["expected_generation"] = session.generation + 1

    async def reject_dispatch(*args, **kwargs):
        pytest.fail("Invalid collected input reached the existing forward dispatch")

    monkeypatch.setattr(automation_call.AutomationCall, "forward", reject_dispatch)
    context = current_execution.set(execution)
    try:
        with pytest.raises(ServiceValidationError):
            await lab.hass.services.async_call(DOMAIN, "forward", data, blocking=True)
        assert session.live and session.owner == "automation"
        assert application.controller == ""
        assert not any(phone.invites for phone in lab.phones)
    finally:
        current_execution.reset(context)


@pytest.mark.parametrize("data", [
    {"use_collected_digits": True, "destination": "111"},
    {"use_collected_digits": False},
    {},
])
async def test_collected_forward_schema_rejects_conflicting_or_missing_destination(lab, data):
    with pytest.raises(vol.Invalid):
        await lab.hass.services.async_call(DOMAIN, "forward", data, blocking=True)


@pytest.mark.parametrize("field", ["destination_device", "destination_entity"])
async def test_contact_trigger_rejects_conflicting_disabled_and_stale_selection(hass, field):
    entry, subentry = contact_entry(hass)
    selected = contact_selection(hass, entry, subentry, field)
    other_field = "destination_entity" if field == "destination_device" else "destination_device"
    for conflict in ({"destination": "Welcome"}, {other_field: "another"}, {"destination_account": "phone"},
                     {"destination_match": "prefix"}):
        with pytest.raises(vol.Invalid):
            await trigger.VoipCallTrigger.async_validate_config(hass, {"options": {field: selected, **conflict}})
    hass.config_entries.async_update_subentry(entry, subentry, data={**subentry.data, "enabled": False})
    with pytest.raises(vol.Invalid):
        await trigger.VoipCallTrigger.async_validate_config(hass, {"options": {field: selected}})
    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    async_sync_automation_contact_devices(hass, entry)
    with pytest.raises(vol.Invalid):
        await trigger.VoipCallTrigger.async_validate_config(hass, {"options": {field: selected}})


@pytest.mark.parametrize("field", ["destination_device", "destination_entity"])
async def test_contact_trigger_resolves_current_identity_without_stale_name_fallback(hass, field, monkeypatch):
    from unittest.mock import Mock

    from custom_components.voip_stack.ha.automation.automation_routing import matches_call
    from custom_components.voip_stack.ha.configuration import contact_devices

    entry, subentry = contact_entry(hass)
    selected = contact_selection(hass, entry, subentry, field)
    options = {field: selected}
    payload = {"state": "ringing", "direction": "incoming", "route_kind": "automation", "callee": "Welcome"}
    resolve = Mock(wraps=contact_devices.automation_contact_records)
    monkeypatch.setattr(contact_devices, "automation_contact_records", resolve)
    assert not matches_call({**payload, "event_type": "account_offered"}, options, hass=hass)
    resolve.assert_not_called()
    assert matches_call(payload, options, hass=hass)
    resolve.assert_called_once_with(entry)
    hass.config_entries.async_update_subentry(entry, subentry, title="Renamed IVR",
        data={**subentry.data, "name": "Renamed IVR"})
    assert matches_call({**payload, "callee": "Renamed IVR"}, options, hass=hass)
    assert not matches_call(payload, options, hass=hass)
    current = entry.subentries[subentry.subentry_id]
    hass.config_entries.async_update_subentry(entry, current, data={**current.data, "enabled": False})
    assert not matches_call({**payload, "callee": "Renamed IVR"}, options, hass=hass)
    # Ordinary destination matching remains the established, independent path.
    assert matches_call({"callee": "Desk", "route_kind": "direct"}, {"destination": "Desk"}, hass=hass)
