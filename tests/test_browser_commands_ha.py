"""HA command guards use the actual Call registry, grants and live Dial."""

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.services import browser_commands as commands
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .command_test_inputs import command_runtime as command_runtime

pytestmark = pytest.mark.ha


async def test_browser_command_resolves_pending_call_and_authorizes(command_runtime, hass_read_only_user):
    lab = command_runtime
    session, _driver = lab.create()
    result = await commands.async_resolve_browser_call_command(lab.hass, lab.service())
    assert (result.endpoint_id, result.call_id, result.endpoint_name, result.device_id) == (
        "kitchen", session.call_id, "Cucina", "device-kitchen")
    assert result.registry is lab.calls
    denied = ServiceCall(lab.hass, "voip_stack", "answer", {"device_id": "device-kitchen"},
        context=Context(user_id=hass_read_only_user.id))
    from homeassistant.exceptions import Unauthorized
    with pytest.raises(Unauthorized):
        await commands.async_resolve_browser_call_command(lab.hass, denied)
    assert session.control.application is None and session.live


async def test_browser_command_rejects_foreign_call(command_runtime):
    lab = command_runtime
    session, _ = lab.create("foreign", endpoint_id="bedroom")
    control = session.control
    with pytest.raises(ServiceValidationError, match="another phone endpoint"):
        await commands.async_resolve_browser_call_command(lab.hass, lab.service(call_id="foreign"))
    assert session.control is control and session.live


@pytest.mark.parametrize("projection_id_field", ["call_id", "last_terminal_call_id"])
async def test_forwarded_answer_reports_state_without_reauthorizing_callee(command_runtime, projection_id_field):
    lab = command_runtime
    session, _ = lab.create("forwarded-call", endpoint_id="bedroom")
    lab.runtime.browser_phone_states["kitchen"] = {projection_id_field: session.call_id,
        "state": "idle", "terminal_reason": "forwarded"}
    control, revision = session.control, session.revision
    with pytest.raises(ServiceValidationError, match="no longer ringing") as failure:
        await commands.async_resolve_browser_call_command(lab.hass, lab.service(call_id=session.call_id))
    assert failure.value.translation_domain == "voip_stack"
    assert failure.value.translation_key == "call_not_ringing"
    assert failure.value.translation_placeholders == {"call_id": session.call_id}
    assert session.control is control and session.revision == revision
    assert "kitchen" not in session.endpoint_claims


@pytest.mark.parametrize("service,changes", [
    ("answer", {"last_terminal_call_id": "another-call"}),
    ("answer", {"state": "ringing"}),
    ("answer", {"terminal_reason": "local_hangup"}),
    ("hangup", {}), ("decline", {}),
])
async def test_foreign_guard_is_unchanged_outside_same_forwarded_answer(command_runtime, service, changes):
    lab = command_runtime
    session, _ = lab.create("foreign-call", endpoint_id="bedroom")
    lab.runtime.browser_phone_states["kitchen"] = {"last_terminal_call_id": session.call_id,
        "state": "idle", "terminal_reason": "forwarded", **changes}
    control, revision = session.control, session.revision
    with pytest.raises(ServiceValidationError, match="another phone endpoint") as failure:
        await commands.async_resolve_browser_call_command(lab.hass, lab.service(service, call_id=session.call_id))
    assert failure.value.translation_key is None
    assert session.control is control and session.revision == revision
    assert "kitchen" not in session.endpoint_claims


async def test_terminal_retry_requires_retired_owner_and_explicit_permission(command_runtime):
    lab = command_runtime
    session, driver = lab.create("finished")
    await session.terminate(TerminationIntent(TerminalReason.LOCAL_HANGUP))
    result = await commands.async_resolve_browser_call_command(lab.hass,
        lab.service("hangup", call_id=session.call_id), allow_terminated=True)
    assert result.already_terminated and driver.port.closes == 1
    with pytest.raises(ServiceValidationError):
        await commands.async_resolve_browser_call_command(lab.hass, lab.service(call_id=session.call_id))
    assert driver.port.closes == 1


async def test_bind_controller_converts_registry_conflict(command_runtime):
    lab = command_runtime
    session, _ = lab.create()
    commands.bind_service_call_controller(lab.calls, session.call_id, lab.service(), endpoint_id="kitchen")
    original = session.controllers
    other = ServiceCall(lab.hass, "voip_stack", "answer", {}, context=Context(user_id="other-user"))
    with pytest.raises(ServiceValidationError):
        commands.bind_service_call_controller(lab.calls, session.call_id, other, endpoint_id="kitchen")
    assert session.controllers is original


async def test_ring_group_decline_is_a_leg_decision(command_runtime):
    lab = command_runtime
    session, driver = lab.create()
    dial = lab.offer(session, "kitchen", "bedroom")
    command = await commands.async_resolve_browser_call_command(lab.hass, lab.service("decline"))
    await commands.async_decline_browser_call(lab.hass, lab.service("decline", status=486, reason="Busy Here"), command)
    declined = dial.offers.pending["browser:kitchen:document-kitchen"]
    sibling = dial.offers.pending["browser:bedroom:document-bedroom"]
    assert declined.response.done() and declined.choice.action == "decline"
    assert declined.choice.status == 486 and declined.choice.decline_reason == "busy"
    assert not sibling.response.done() and not sibling.closed
    assert session.live and not driver.port.closed and session.control.application is None
