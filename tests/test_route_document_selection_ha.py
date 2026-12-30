"""Explicit HA routing for an account shared with a registered handset."""

import asyncio

import pytest

from custom_components.voip_stack.ha.composition.native_services import register_native_services
from .native_document_test_inputs import answer_call, register_documents
from .test_automation_originate_ha import assert_call_resources_released
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_answer_ha_only_offers_the_preferred_card(queue_lab, hass_admin_user):
    room = queue_lab
    await register_native_services(room.hass)
    phone = room.runtime.endpoints.require("bedroom1")
    context = await register_documents(room, (phone,), hass_admin_user, ("desk-card",))
    room.runtime.preferred_phone_device_id = phone.device_id
    room.phones[1].auto_answer = False
    rule = await attach(room, {"ingress": "extension"}, [
        {"action": "voip_stack.route", "data": {"action": "answer_ha"}}])
    caller, _audio = await room.caller()
    try:
        assert await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=room.runtime.transport_config["sip_port"], timeout=4) == "ringing"
        await wait_until(lambda: room.runtime.browser_phone_states.get("bedroom1", {}).get("state") == "ringing")
        session = room.calls.get_session(caller.dialog_ids.call_id)
        answer = asyncio.create_task(answer_call(room, session, phone, "desk-card", context, room.document_tasks))
        room.document_tasks.append(answer)
        assert await caller.wait_for_final(timeout=4) == "in_call"
        await asyncio.wait_for(answer, 4)
        assert not any(handset.invites for handset in room.phones)
    finally:
        rule.detach()
        await caller.terminate()
        await asyncio.gather(*rule.tasks)
    await wait_until(lambda: not room.calls.sessions)
    assert_call_resources_released(room)
