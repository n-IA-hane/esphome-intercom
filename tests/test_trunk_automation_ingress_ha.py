"""Native trunk origin survives an Automation destination and filters its trigger."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services

import asyncio

import pytest
from homeassistant.helpers.script import Script
from homeassistant.helpers.trigger import TriggerConfig
from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack import trigger
from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("protocol", ["UDP", "TCP"])
async def test_authenticated_trunk_automation_native_ingress_filter(lab, protocol):
    await register_native_services(lab.hass)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "Wakeup-Caller"
    executed = asyncio.Event()
    script = Script(lab.hass, [{"action": "voip_stack.wait_unanswered", "data": {"duration": 1}}],
        "Trunk Automation ingress", "automation", script_mode="parallel")
    tasks = []
    def runner(payload, description, context):
        executed.set()
        task = lab.hass.async_create_task(script.async_run({"trigger": payload}, context))
        tasks.append(task)
        return task
    native = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": "Wakeup-Caller", "ingress": "trunk"}))
    detach = await native.async_attach_runner(runner)
    caller = peer_client(protocol, host="127.0.0.1")
    try:
        result = await caller.invite(target="450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        assert result == "ringing", (result, caller.last_sip_status_code)
        registrar = _integration_services(lab.hass).get("registrar")
        assert any(principal == "remote_pbx" for _nonce, principal, _cnonce in registrar.nonce_uses)
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session is not None and session.owner == "automation"
        assert session.metadata["inbound_trunk_id"] == "remote"
        async with asyncio.timeout(1):
            await executed.wait()
        assert session.metadata.get("ingress") == "trunk"
        assert session.metadata.get("origin") == "trunk"
    finally:
        detach()
        await caller.terminate()
        await caller.close()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)


@pytest.mark.parametrize("native_line", ["another", "remote"])
async def test_event_routing_can_choose_after_native_rules_abstain(lab, enable_custom_integrations, native_line):
    from datetime import timedelta
    import logging
    from homeassistant.helpers.entity_platform import EntityPlatform
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.event import VoipStackCallEvent
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.runtime.entry import registration_data

    hass = lab.hass
    await register_native_services(hass)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"].update(
        automation_routing_enabled=True, trunk_inbound_default_target="bedroom1")
    assert await async_setup_component(hass, "event", {})
    platform = EntityPlatform(hass=hass, logger=logging.getLogger(__name__), domain="event",
        platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
    platform.config_entry = config_entry(hass)
    await platform.async_add_entities([VoipStackCallEvent(hass, platform.config_entry)])
    caller = peer_client("UDP", host="127.0.0.1")
    try:
        assert await async_setup_component(hass, "automation", {"automation": [{
            "id": "observer",
            "triggers": [{"trigger": "voip_stack.route_requested", "options": {"trunk": native_line}}],
            "actions": [{"event": "route_observation"}],
        }, {
            "id": "event_routing",
            "triggers": [{"trigger": "event.received", "target": {"entity_id": "event.voip_stack_call"},
                          "options": {"event_type": ["route_requested"]}}],
            "actions": [{"delay": {"milliseconds": 75}}, {"action": "voip_stack.select_inbound_destination",
                         "data": {"call_id": "{{ trigger.to_state.attributes.call_id }}", "destination": "bedroom0"}}],
        }]})
        await hass.async_start()
        await hass.async_block_till_done()
        filters = registration_data(hass).route_trigger_filters.values()
        assert any(options.get("trunk") == native_line for options in filters)
        result = await caller.invite(target="8500", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
    finally:
        await caller.terminate()
        await caller.close()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        await platform.async_reset()
    assert_call_resources_released(lab)


@pytest.mark.parametrize("action,status", [("decline", 603), ("busy", 486), ("cancel", 487)])
async def test_initial_trunk_rejection_needs_no_preferred_browser_phone(lab, action, status):
    """A native call-global rejection must win before the fallback phone rings."""
    from custom_components.voip_stack.ha.runtime.entry import preferred_browser_phone
    from .test_native_route_precedence_ha import attach

    await register_native_services(lab.hass)
    bind_peer(lab)
    assert preferred_browser_phone(lab.hass) is None
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "bedroom1"
    decision = await attach(lab, {"ingress": "trunk", "trunk": "remote", "destination_number": "8500"},
                            [{"action": "voip_stack.route", "data": {"action": action}}])
    caller = peer_client("UDP", host="127.0.0.1")
    try:
        result = await caller.invite(target="8500", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            await caller.wait_for_final(timeout=3)
        event, = decision.snapshots
        assert event["inbound_trunk_id"] == "remote" and event["called_number"] == "8500"
        assert not any(phone.invites for phone in lab.phones)
        assert caller.last_sip_status_code == status
        await asyncio.gather(*decision.tasks)
    finally:
        decision.detach()
        await caller.terminate()
        await caller.close()
        await asyncio.gather(*decision.tasks, return_exceptions=True)
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
    assert not lab.calls.endpoint_claims_snapshot()
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


async def test_trunk_rejection_keeps_authorization_generation_and_phone_answer_guards(
    lab, hass_read_only_user, hass_admin_user,
):
    from homeassistant.core import Context
    from homeassistant.exceptions import ServiceValidationError, Unauthorized
    from .test_native_route_precedence_ha import attach

    await register_native_services(lab.hass)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "bedroom1"
    gate = asyncio.Event()
    decision = await attach(lab, {"ingress": "trunk", "trunk": "remote", "destination_number": "8500"},
                            [{"action": "voip_stack.route", "data": {"action": "decline"}}], gate=gate)
    caller = peer_client("UDP", host="127.0.0.1")
    other = peer_client("UDP", caller="102", host="127.0.0.1")
    invite = asyncio.create_task(caller.invite(target="8500", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3))
    try:
        await asyncio.wait_for(decision.started.wait(), 2)
        event, = decision.snapshots
        route = lab.calls.artifact_for(event["call_id"], "pending_route")
        command = {"call_id": event["call_id"], "action": "decline"}
        with pytest.raises(Unauthorized):
            await lab.hass.services.async_call("voip_stack", "route", command,
                blocking=True, context=Context(user_id=hass_read_only_user.id))
        for invalid in ({"expected_generation": event["generation"] + 1}, {"action": "answer_ha"}):
            with pytest.raises(ServiceValidationError):
                await lab.hass.services.async_call("voip_stack", "route", {**command, **invalid},
                    blocking=True, context=Context(user_id=hass_admin_user.id))
        assert not route.future.done()
        gate.set()
        if await invite == "ringing":
            await caller.wait_for_final(timeout=3)
        assert caller.last_sip_status_code == 603
        assert not any(phone.invites for phone in lab.phones)
        result = await other.invite(target="8501", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await other.wait_for_final(timeout=3)
        assert result == "in_call" and len(lab.phones[1].invites) == 1
        assert len(decision.snapshots) == 1
    finally:
        gate.set()
        decision.detach()
        await asyncio.gather(invite, *decision.tasks, return_exceptions=True)
        for peer in (caller, other):
            await peer.terminate()
            await peer.close()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
    assert not lab.calls.endpoint_claims_snapshot()
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
