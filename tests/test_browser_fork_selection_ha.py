"""A fork pickup offers the same restricted choice that its leg commits."""

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack import softphone_commands
from custom_components.voip_stack.call_pickup import pickup_phone
from custom_components.voip_stack.dial_fork import ForkAnswerGate
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.routing_selection import DestinationSelection
from .test_inbound_softphone_routing import routing as routing
from .test_ring_group import ring


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("allow_external", [False, True])
async def test_browser_fork_pickup_selection_is_present_before_admission(
    hass, routing, monkeypatch, allow_external,
):
    runtime, _events = routing
    registry = runtime.sip
    session, browsers = ring(hass, runtime)
    target = runtime.endpoints.require(browsers[0].endpoint_id)
    selected = DestinationSelection.collected("group", allow_external_numbers=allow_external)
    session.browser_participant(target.endpoint_id).selection = selected
    picker = PhoneEndpoint("picker", "Picker", username="picker", device_id="picker-device",
        kind=EndpointKind.BROWSER, availability="available")
    runtime.endpoints.register(picker)
    route = {"future": hass.loop.create_future(),
        "ring_group_endpoint_ids": tuple(leg.endpoint_id for leg in browsers),
        "invite": session.artifacts.pending_invite}
    registry.set_pending_route(session.call_id, route)
    gate = ForkAnswerGate(browser_legs=browsers)
    session.add_resource("fork_answer:" + session.call_id, gate, gate.close)
    origin, control = session.routing_origin, session.control
    committed_selections = []

    def committed(_snapshot):
        leg = session.browser_participant(picker.endpoint_id)
        if leg is not None and leg.state == "ringing":
            committed_selections.append(leg.selection)

    captured = []

    async def reject_at_document_admission(*_args, **_kwargs):
        captured.append((next(leg for leg in gate.browser_legs
            if leg.endpoint_id == picker.endpoint_id),
            session.browser_participant(picker.endpoint_id).selection))
        raise ServiceValidationError("document admission rejected")

    unsubscribe = registry.subscribe_state(committed)
    monkeypatch.setattr(softphone_commands, "async_resolve_browser_call_command",
        reject_at_document_admission)
    call = ServiceCall(hass, "voip_stack", "pickup", {
        "device_id": picker.device_id, "media_client_id": "picker-document"})
    try:
        with pytest.raises(ServiceValidationError, match="document admission rejected"):
            await pickup_phone(call, picker, session, target_endpoint=target)
        offered, leg_selection = captured[0]
        expected = selected.redirected(picker.username)
        assert offered.selection == expected, "Fork winner discarded the replaced destination's scope"
        assert leg_selection is offered.selection
        assert committed_selections and all(value is offered.selection for value in committed_selections)
        assert session.browser_participant(target.endpoint_id).selection is selected
        assert picker.endpoint_id not in session.endpoint_claims
        assert session.browser_participant(picker.endpoint_id) is None
        assert session.routing_origin == origin and session.control is control and session.live
    finally:
        unsubscribe()
