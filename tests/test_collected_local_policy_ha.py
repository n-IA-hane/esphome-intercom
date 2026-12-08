"""Collected local selection retains the owner's configured forwarding policies."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.automation import automation_call
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.configuration.const import DOMAIN
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipDatagramQueueProtocol

from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import queue_lab as queue_lab
from .test_trunk_calls_ha import trunks as trunks

pytestmark = pytest.mark.ha


async def _select_local_destination(lab, digits, expected_number):
    """Use native call automation and real UDP to observe a fixed owner route."""
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "Wakeup-Caller"
    actions = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA([
        {"action": "voip_stack.wait_for_dtmf", "data": {
            "timeout": 3, "max_digits": len(digits), "terminator": ""}},
        {"action": "voip_stack.forward", "data": {"use_collected_digits": True}},
    ]))
    script = Script(lab.hass, actions, "Collected local owner policy", DOMAIN)
    runs = []

    def runner(variables, _description, context):
        task = lab.hass.async_create_task(script.async_run(variables, context=context))
        runs.append(task)
        return task

    subject = trigger.VoipCallTrigger(lab.hass, TriggerConfig(
        "voip_stack.call_received", options={"destination": "Wakeup-Caller", "ingress": "trunk"}))
    detach = await subject.async_attach_runner(runner)
    caller = peer_client("UDP")
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        progress = await caller.invite(target="450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if progress == "ringing":
            progress = await caller.wait_for_final(timeout=3)
        assert progress == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session is not None and session.owner == "automation"
        token = session.token
        application = automation_call.automation_call(lab.hass, session.call_id)
        control = session.control
        source_driver = application.source_driver
        source_leg = source_driver.leg
        source_audio = source_driver.media_source().audio_leg
        source_stream = source_audio.stream
        source_lease = source_stream.lease
        origin, permissions = session.routing_origin, session.routing_permissions
        async with asyncio.timeout(3):
            while application.operation is None or application.operation.get_name() != "automation-wait_for_dtmf":
                await asyncio.sleep(0)
        for digit in digits:
            assert await caller.send_dtmf_info(digit)
        assert len(runs) == 1
        await asyncio.wait_for(asyncio.gather(*runs), 3)
        await asyncio.wait_for(lab.phones[0].invited.wait(), 3)
        forwarding = lab.calls.task_for(session.call_id, "forward")
        if forwarding is not None:
            await asyncio.wait_for(asyncio.shield(forwarding), 3)
        assert len(lab.phones[0].invites) == 1
        assert sip.parse_sip_uri(lab.phones[0].invites[0].uri).user == expected_number
        assert not lab.phones[1].invites
        assert session.token == token and session.live
        assert session.control is not control and session.control.application is None
        assert session.legs[source_leg.leg_id] is source_leg
        assert source_leg.driver is source_driver and source_driver.current()
        assert source_driver.media_source().audio_leg is source_audio
        assert source_audio.stream is source_stream
        assert source_stream.lease is source_lease
        assert not source_audio.closed and not source_lease.released
        relay = lab.calls.resource_for(session.call_id, "relay")
        assert source_audio in (relay.left_media, relay.right_media)
        assert session.routing_origin == origin
        assert session.routing_permissions == permissions
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        detach()
        for task in runs:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await caller.close()


async def test_collected_local_extension_keeps_saved_unconditional_forward(trunks):
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.configuration.store import config_entry

    lab = trunks
    number = "12025550123"
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Local desk", unique_id="phone:local-desk",
        data={"kind": "sip_account", "name": "Local desk", "username": "local-desk",
              "password": "isolated-test-only", "username_source": "user", "extension": "111",
              "call_policy": {"always": {"kind": "contact", "target": number}}},
    ))
    sync_registry_from_entry(lab.hass, entry)
    assert lab.runtime.endpoints.require("local-desk").policy.always.target == number
    # The local account needs no active Contact for its saved unconditional
    # forwarding policy. The two UDP peers in this fixture represent providers.
    automation = [row for row in lab.roster if row.metadata.get("virtual_endpoint") == "automation"]
    lab.roster[:] = [*compose_directory_entries(lab.hass, [],
        _integration_services(lab.hass).get("registrar").registered_roster_entries()), *automation]
    lab.runtime.directory.replace(lab.roster)
    await _select_local_destination(lab, "111", number)


async def test_collected_local_queue_keeps_configured_immediate_fallback(queue_lab):
    lab = queue_lab
    number = "12025550123"
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        enabled=False, fallback_disabled=number)
    lab.roster[:] = [row for row in lab.roster if row.metadata.get("virtual_endpoint") != "queue"]
    lab.roster.extend(lab.manager.roster_entries())
    lab.runtime.directory.replace(lab.roster)
    assert lab.manager.admission_rejection(lab.identity).destination == number
    await _select_local_destination(lab, "401", number)
    assert not lab.manager.waiting and not lab.manager.reservations
