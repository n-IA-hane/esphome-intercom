"""Released and absorbed participants cannot regain control through old metadata."""

from types import SimpleNamespace

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from custom_components.voip_stack.authorization import async_require_media_controller
from custom_components.voip_stack.call_scope import call_belongs_to_endpoint
from custom_components.voip_stack.endpoint_session import SessionHandoff
from custom_components.voip_stack.softphone_commands import async_resolve_browser_call_command
from tests.test_media_call_lifetime_ha import admit
from tests.test_projection_work_ha import prepare

pytestmark = pytest.mark.ha


def release_browser(registry, session, endpoint_id):
    participant = session.browser_participant(endpoint_id)
    with SessionHandoff(registry, session):
        registry.release_endpoint_claim(session.call_id, endpoint_id)
        registry.release_leg(session.call_id, participant.leg_id)
    return participant


@pytest.mark.parametrize("service", ["hangup", "answer", "decline"])
async def test_retired_browser_metadata_cannot_authorize_a_late_command(hass, service):
    _entry, _runtime, endpoints, registry = prepare(hass, 2)
    session = admit(registry, "continuing-call", "p000")
    registry.claim_endpoint(session.call_id, "p001", role="destination")
    registry.observe_leg(session.call_id, "native-recipient", role="callee", endpoint_id="p001", state="in_call")
    released = release_browser(registry, session, "p000")
    assert session.metadata["source_endpoint_id"] == "p000", "History survives participant release"
    try:
        command = ServiceCall(hass, "voip_stack", service, {"call_id": session.call_id})
        with pytest.raises(ServiceValidationError):
            await async_resolve_browser_call_command(hass, command,
                endpoint_id="p000", endpoint=endpoints.require("p000"))
        assert not call_belongs_to_endpoint(registry, session.call_id, "p000")
        assert call_belongs_to_endpoint(registry, session.call_id, "p001")
        assert registry.get_session(session.call_id) is session and session.live
    finally:
        await released.close("test_cleanup")
        await registry.shutdown()


async def test_retired_controller_cannot_rebind_media_while_retained_user_can_reconnect(hass):
    _entry, _runtime, _endpoints, registry = prepare(hass, 2)
    session = admit(registry, "continuing-call", "p000")
    registry.claim_endpoint(session.call_id, "p001", role="destination")
    registry.observe_leg(session.call_id, "browser:p001", role="ha_softphone", endpoint_id="p001", state="in_call")
    left = SimpleNamespace(id="left-user", is_admin=False)
    right = SimpleNamespace(id="right-user", is_admin=False)
    session.update_metadata(controller_user_ids={"p000": left.id, "p001": right.id})
    released = release_browser(registry, session, "p000")
    try:
        with pytest.raises(Unauthorized):
            await async_require_media_controller(hass, registry, session.call_id, left, endpoint_id="p000")
        assert await async_require_media_controller(hass, registry, session.call_id,
            right, endpoint_id="p001") == right.id
        with pytest.raises(Unauthorized):
            await async_require_media_controller(hass, registry, session.call_id, left, endpoint_id="p001")
        assert session.metadata["controller_user_ids"] == {"p000": left.id, "p001": right.id}
    finally:
        await released.close("test_cleanup")
        await registry.shutdown()


async def test_absorbed_consultation_id_cannot_be_used_as_media_control_alias(hass):
    _entry, _runtime, _endpoints, registry = prepare(hass, 2)
    original = admit(registry, "C1", "p000")
    consultation = admit(registry, "C2", "p001")
    user = SimpleNamespace(id="consultation-user", is_admin=False)
    consultation.update_metadata(controller_user_ids={"p001": user.id})
    with SessionHandoff(registry, original, consultation):
        original.absorb_consultation(consultation)
    try:
        with pytest.raises(Unauthorized):
            await async_require_media_controller(hass, registry, consultation.call_id,
                user, endpoint_id="p001")
        assert not call_belongs_to_endpoint(registry, consultation.call_id, "p001")
        assert original.live and consultation.absorbed_into_call_id == original.call_id
    finally:
        await registry.shutdown()
