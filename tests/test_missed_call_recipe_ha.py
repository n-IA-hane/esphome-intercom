"""The documented missed-call notification follows the whole conversation."""

import asyncio
from pathlib import Path

from homeassistant.setup import async_setup_component
import pytest
import yaml

from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .test_automation_originate_ha import assert_call_resources_released
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_native_route_precedence_ha import attach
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


async def test_missed_notification_requires_an_unanswered_call(queue_lab, custom_integration_path):
    room = queue_lab
    phone = room.phones[0]
    phone.auto_answer = False
    room.runtime.endpoints.update("bedroom0", policy=PhonePolicy(ringing_timeout=1))
    notices = await install_recipe(room.hass)
    room.roster.append(RosterEntry("Welcome", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 5}))
    room.runtime.directory.replace(room.roster)
    menu = await attach(room, {"destination": "Welcome"}, [
        {"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 0.1}},
        {"action": "voip_stack.forward", "data": {
            "destination": "bedroom0", "ringing_timeout": 0.1, "on_failure": "terminate"}},
    ], trigger_name="voip_stack.call_received")
    try:
        # The same extension rings out twice. The second caller already
        # spoke to the menu, so only the first call warrants a notification.
        for target in ("bedroom0", "999"):
            caller, _audio = await room.caller()
            try:
                result = await caller.invite(target=target, remote_host="127.0.0.1",
                    remote_sip_port=room.runtime.transport_config["sip_port"], timeout=4)
                if result == "ringing":
                    result = await caller.wait_for_final(timeout=4)
                if target == "999":
                    assert result == "in_call"
                    assert await caller.wait_for_dialog_termination(timeout=4) == "remote_hangup"
                else:
                    assert result == "sip_480"
                await wait_until(lambda: not room.calls.sessions)
                await room.hass.async_block_till_done()
                assert len(notices) == 1
                assert_call_resources_released(room)
            finally:
                await caller.close()
        assert len(phone.invites) == 2
    finally:
        menu.detach()
        await asyncio.gather(*menu.tasks)
