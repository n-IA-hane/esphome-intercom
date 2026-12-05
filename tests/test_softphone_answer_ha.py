"""Document answer commands submit to the real Dial and cannot seize control."""

import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.services import softphone_answer, softphone_commands
from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.ha.assist.assist_application import AssistCall
from custom_components.voip_stack.ha.automation.automation_call import AutomationCall
from custom_components.voip_stack.ha.composition.local_application import attach_local_application
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.apps.voicemail import DepositSettings, VoicemailDeposit
from custom_components.voip_stack.ha.composition.application_host import attach_application_policy
from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices
from .command_test_inputs import command_runtime as command_runtime

pytestmark = pytest.mark.ha


async def test_ring_group_answer_is_submitted_to_fork_controller(command_runtime):
    lab = command_runtime
    session, driver = lab.create()
    lab.runtime.transport_config[CONF_VIDEO_CAMERA_SEND] = True
    lab.endpoints.update("kitchen", capabilities=frozenset({"video"}))
    dial = lab.offer(session, "kitchen", "bedroom")
    command = await softphone_commands.async_resolve_browser_call_command(lab.hass, lab.service())
    call = lab.service(media_client_id="document-kitchen", send_video=True,
        expected_generation=session.generation, dial_id=dial.operation.operation_id)
    task = asyncio.create_task(softphone_answer.async_answer_browser_call(lab.hass, call, command))
    offer = dial.offers.pending["browser:kitchen:document-kitchen"]
    try:
        choice = await asyncio.wait_for(asyncio.shield(offer.response), 1)
        assert choice.action == "answer_ha" and choice.endpoint_id == "kitchen"
        assert choice.media_client_id == "document-kitchen" and choice.send_video
        assert not task.done() and not session.answer_committed
        assert driver.answers == 0 and not dial.adoptions
        # A controlled third transport supplies the accepted result through
        # the same production admission and receipt API as SIP/document I/O.
        await driver.answer(connected_party="Caller", route_kind="direct")
        receipt = dial.adopt(offer.leg, driver.leg)
        await asyncio.wait_for(task, 1)
        assert receipt.current and driver.answers == 1
        assert not dial.offers.pending["browser:bedroom:document-bedroom"].response.done()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("application_type", [AutomationCall, AssistCall, VoicemailDeposit])
async def test_late_phone_answer_cannot_take_over_an_application(command_runtime, application_type):
    lab = command_runtime
    session, driver = lab.create()
    if application_type is VoicemailDeposit:
        application = attach_application_policy("voicemail",
            lambda call: VoicemailDeposit(call, MailboxServices(lab.hass, None, {}),
                "mailbox", DepositSettings(30, 30)), lab.hass, session, None,
            RosterEntry("application"), "127.0.0.1")
    else:
        application = attach_local_application(application_type, lab.hass, session, None,
            RosterEntry("application"), "127.0.0.1")
    control, revision = session.control, session.revision
    command = softphone_commands.BrowserCallCommand("kitchen", lab.endpoints.require("kitchen"),
        "Cucina", "device-kitchen", session.call_id, lab.calls)
    with pytest.raises(ServiceValidationError) as failure:
        await softphone_answer.async_answer_browser_call(lab.hass, lab.service(), command)
    assert failure.value.translation_key == "call_not_ringing"
    assert session.control is control and session.control.application is application
    assert session.revision == revision and driver.answers == 0


async def test_generic_forward_owner_rejects_direct_answer(command_runtime):
    lab = command_runtime
    session, driver = lab.create()
    route = session.control.admit_route()
    control = session.control
    command = softphone_commands.BrowserCallCommand("kitchen", lab.endpoints.require("kitchen"),
        "Cucina", "device-kitchen", session.call_id, lab.calls)
    with pytest.raises(ServiceValidationError) as failure:
        await softphone_answer.async_answer_browser_call(lab.hass, lab.service(), command)
    assert failure.value.translation_key == "call_not_ringing"
    assert route.current and session.control is control and driver.answers == 0
