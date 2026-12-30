"""The documented missed-call notification follows the whole conversation."""

import asyncio
from pathlib import Path

from homeassistant.setup import async_setup_component
import pytest
import yaml

from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .test_automation_originate_ha import assert_call_resources_released
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


async def install_recipe(hass):
    guide = (Path(__file__).parents[1] / "docs/AUTOMATION_DIALPLAN.md").read_text()
    section = guide.split("### Notify a no-answer timeout", 1)[1]
    recipe = yaml.safe_load(section.split("```yaml", 1)[1].split("```", 1)[0])
    recipe["id"] = "missed_call_recipe"
    recipe["triggers"][0]["options"]["destination"] = "bedroom0"
    recipe["actions"][0]["action"] = "notify.mobile_app_recipe_receiver"
    notices = []

    async def notify(call):
        notices.append(call.data["message"])

    hass.services.async_register("notify", "mobile_app_recipe_receiver", notify)
    assert await async_setup_component(hass, "automation", {"automation": [recipe]})
    await hass.async_block_till_done()
    return notices


@pytest.mark.parametrize(("ingress", "case", "reason", "outcome"), [
    ("extension", "rings_out", "no_answer", "missed"),
    ("trunk", "rings_out", "no_answer", "missed"),
    ("extension", "caller_cancels", "cancelled", "ended"),
    ("extension", "busy", "busy", "ended"),
    ("trunk", "declined", "declined", "ended"),
    ("trunk", "unavailable", "unavailable", "failed"),
    ("extension", "answered_menu", "no_answer", "ended"),
    ("trunk", "answered_menu", "no_answer", "ended"),
])
async def test_missed_notification_requires_an_unanswered_call(
    queue_lab, custom_integration_path, ingress, case, reason, outcome,
):
    room = queue_lab
    phone = room.phones[0]
    statuses = {"busy": 486, "declined": 603, "unavailable": 503}
    phone.auto_answer = case in statuses
    phone.final_status = statuses.get(case, 200)
    room.runtime.endpoints.update("bedroom0", policy=PhonePolicy(ringing_timeout=1))
    notices = await install_recipe(room.hass)
    observed = await attach(room, {}, [{"event": "observed_call_end"}], trigger_name="voip_stack.call_ended")
    menu = None
    if case == "answered_menu":
        room.roster.append(RosterEntry("Welcome", extension="999", metadata={
            "virtual_endpoint": "automation", "automation_timeout": 5}))
        room.runtime.directory.replace(room.roster)
        menu = await attach(room, {"destination": "Welcome"}, [
            {"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 0.1}},
            {"action": "voip_stack.forward", "data": {
                "destination": "bedroom0", "ringing_timeout": 0.1, "on_failure": "terminate"}},
        ], trigger_name="voip_stack.call_received")
    if ingress == "trunk":
        bind_peer(room)
        caller = peer_client("UDP")
        # The fixture already registers two providers at 127.0.0.1. Send
        # from this authenticated peer's own address on the loopback network.
        caller.transport, caller.protocol = await room.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    else:
        caller, _audio = await room.caller()
    try:
        result = await caller.invite(target="999" if menu else "bedroom0", remote_host="127.0.0.1",
            remote_sip_port=room.runtime.transport_config["sip_port"], timeout=4)
        if case == "caller_cancels":
            assert result == "ringing"
            await caller.terminate()
        else:
            if result == "ringing":
                result = await caller.wait_for_final(timeout=4)
            if menu:
                assert result == "in_call"
                assert await caller.wait_for_dialog_termination(timeout=4) == "remote_hangup"
            elif case == "rings_out":
                assert result == "sip_480"
        await wait_until(lambda: not room.calls.sessions)
        await room.hass.async_block_till_done()
        assert len(phone.invites) == 1
        if reason == "no_answer":
            assert any(request.method == "CANCEL" for request in phone.requests)
        event, = observed.snapshots
        assert event["ingress"] == ingress
        assert event["reason"] == reason
        assert event["type"] == event["event_type"] == outcome
        assert ("duration_seconds" in event) == bool(menu)
        assert len(notices) == int(outcome == "missed")
        assert_call_resources_released(room)
    finally:
        for run in (observed, menu):
            if run is not None:
                run.detach()
                await asyncio.gather(*run.tasks)
        await caller.terminate()
        await caller.close()
