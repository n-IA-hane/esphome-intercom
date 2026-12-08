"""A fork pickup offers the same restricted choice that its leg commits."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.services.pickup import pickup_phone
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from .routing_test_inputs import routing as routing
from .test_ring_group import ring
from .browser_document_test_inputs import connect_browser


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("allow_external", [False, True])
async def test_browser_fork_pickup_selection_is_present_before_admission(
    hass, routing, monkeypatch, allow_external, hass_admin_user,
):
    runtime, _events = routing
    registry = runtime.sip
    session, browsers = await ring(hass, runtime)
    target = runtime.endpoints.require(browsers[0].endpoint_id)
    selected = DestinationSelection.collected("group", allow_external_numbers=allow_external)
    find_document_participant(session, target.endpoint_id).selection = selected
    picker = PhoneEndpoint("picker", "Picker", username="picker", device_id="picker-device",
        kind=EndpointKind.BROWSER, availability="available")
    runtime.endpoints.register(picker)
    connect_browser(runtime, picker.endpoint_id, document_id="picker-document",
                    user_id=hass_admin_user.id)
    gate = session.artifacts.dial_attempt
    assert gate.session is session and gate.accepting
    origin, control = session.routing_origin, session.control
    committed_selections = []

    def committed(_snapshot):
        leg = find_document_participant(session, picker.endpoint_id)
        if leg is not None and leg.state == "ringing":
            committed_selections.append(leg.selection)

    captured = []

    async def reject_at_document_admission(leg, choice):
        assert leg.endpoint_id == picker.endpoint_id
        assert choice.media_client_id == "picker-document"
        captured.append((leg,
            find_document_participant(session, picker.endpoint_id).selection))
        raise ServiceValidationError("document admission rejected")

    unsubscribe = registry.subscribe_state(committed)
    monkeypatch.setattr(gate.offers, "prepare", reject_at_document_admission)
    call = ServiceCall(hass, "voip_stack", "pickup", {
        "device_id": picker.device_id, "media_client_id": "picker-document"},
        context=Context(user_id=hass_admin_user.id))
    try:
        with pytest.raises(ServiceValidationError, match="pickup candidate failed"):
            await pickup_phone(call, picker, session, target_endpoint=target)
        offered, leg_selection = captured[0]
        expected = selected.redirected(picker.username)
        assert offered.selection == expected, "Fork winner discarded the replaced destination's scope"
        assert leg_selection is offered.selection
        assert committed_selections and all(value is offered.selection for value in committed_selections)
        assert find_document_participant(session, target.endpoint_id).selection is selected
        assert picker.endpoint_id not in session.endpoint_claims
        assert find_document_participant(session, picker.endpoint_id) is None
        assert session.routing_origin == origin and session.control is control and session.live
    finally:
        unsubscribe()
