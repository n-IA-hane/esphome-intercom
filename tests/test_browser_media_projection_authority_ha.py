"""Document media projections retain current HA CONTROL without owning presence.

The native query and push boundaries read real Call participants, descriptors,
controller grants, document contacts and HA permissions. A channel owner below
is a real server ownership token; no socket or media loop is needed to exercise
the authorization projection, which cannot itself terminate a Call or contact.
"""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import bind_document_controller


from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.web import websocket_api as api
from custom_components.voip_stack.pbx.call.journal import CallCommitRecord
from custom_components.voip_stack.ha.web.websocket_owner import (
    MediaWebSocketOwner,
    async_claim_call_media_owner,
    async_release_media_owner,
)

from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha

DOCUMENT_ID = "browser-projection-document"
CALL_ID = "retained-projection-call"
LEG_ID = f"browser:kitchen:{DOCUMENT_ID}"


@dataclass
class Connection:
    """Record native WS boundary output with an actual authenticated HA user."""

    user: User
    subscriptions: dict[int, Callable[[], None]] = field(default_factory=dict)
    results: dict[int, dict[str, Any] | None] = field(default_factory=dict)
    events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    errors: list[tuple[int, str, str]] = field(default_factory=list)

    def send_result(self, identity: int, result: dict[str, Any] | None = None) -> None:
        """Save the serialized response independently of later projection work."""
        self.results[identity] = deepcopy(result)

    def send_event(self, identity: int, event: dict[str, Any]) -> None:
        """Save each actual pushed projection without replacing its producer."""
        self.events.append((identity, deepcopy(event)))

    def send_error(self, identity: int, code: str, message: str) -> None:
        """Expose a boundary rejection to the caller's assertions."""
        self.errors.append((identity, code, message))


@pytest.mark.parametrize("channel", ["query", "push"])
@pytest.mark.parametrize("descriptor_scope", ["account", "document"])
@pytest.mark.parametrize("socket_owner", ["available", "self"])
async def test_control_revocation_retracts_media_permission_without_call_or_presence_loss(
    hass: HomeAssistant, phones, channel: str, descriptor_scope: str, socket_owner: str,
) -> None:
    """A current controller grant cannot override a revoked HA entity policy."""
    entities = er.async_get(hass)
    entities.async_get_or_create("event", "voip_stack", "voip_stack_call_event")
    account_entity = entities.async_get_or_create("sensor", "voip_stack", "projection_kitchen")
    phones.endpoints.update("kitchen", entity_ids=frozenset({account_entity.entity_id}))
    # HA's first user is the permanent owner; exercise a different user whose
    # actual permission groups can be changed through HA's supported API.
    await hass.auth.async_create_user("HA owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("Document controller", group_ids=[GROUP_ID_ADMIN])
    assert not user.is_owner
    connection = Connection(user)
    api.websocket_browser_terminal(hass, connection, {
        "id": 1, "endpoint_id": "kitchen", "document_id": DOCUMENT_ID,
        "connection_epoch": 1,
    })
    assert not connection.errors
    contact = phones.runtime.browser_documents.documents_for("kitchen")[0]
    calls = phones.calls
    with calls.state_operation():
        session = calls.upsert(CALL_ID, state="in_call", owner="browser",
            caller="Office", callee="Kitchen", source_endpoint_id="office",
            dest_endpoint_id="kitchen")
        calls.claim_endpoint(CALL_ID, "kitchen", role="destination")
        calls.observe_leg(CALL_ID, LEG_ID, kind=LegKind.BROWSER, role="ha_softphone", state="in_call", endpoint_id="kitchen")
        participant = session.legs[LEG_ID]
        participant.media_client_id = DOCUMENT_ID
        descriptor = {
            "endpoint_id": "kitchen", "media_client_id": DOCUMENT_ID,
            "leg_id": LEG_ID, "audio_direction": "sendrecv",
        }
        if descriptor_scope == "document":
            descriptor["document_scoped"] = True
            binding = bind_document_controller(calls, CALL_ID, leg_id=LEG_ID,
                document_id=DOCUMENT_ID, user_id=user.id)
            descriptor_key = f"softphone_media_document:kitchen:{DOCUMENT_ID}"
        else:
            binding = None
            calls.bind_controller(CALL_ID, user_id=user.id, endpoint_id="kitchen")
            session.bind_media_owner("kitchen", DOCUMENT_ID)
            descriptor_key = "softphone_media_endpoint:kitchen"
        # This is the already admitted descriptor under test, owned by the real
        # Call. It carries no fake PBX/media policy or asynchronous work.
        calls.own_resource(CALL_ID, f"{descriptor_key}:{CALL_ID}", descriptor, lambda _reason: None)

    channel_claim = None
    owner = MediaWebSocketOwner(user_id=user.id, client_id=DOCUMENT_ID)
    if socket_owner == "self":
        channel_claim = await async_claim_call_media_owner(
            phones.runtime.media, calls, CALL_ID, "kitchen", owner,
            channel="audio", timeout=1,
        )
    await hass.async_block_till_done()
    controllers = session.controllers
    committed = session.committed_state
    records: list[CallCommitRecord] = []
    detach = calls.subscribe_committed(records.append)
    query_id = 10

    async def projection() -> dict[str, Any]:
        """Read the selected public boundary, keeping query and push distinct."""
        nonlocal query_id
        if channel == "query":
            query_id += 1
            api.websocket_ha_softphone_state(hass, connection, {
                "id": query_id, "endpoint_id": "kitchen", "media_client_id": DOCUMENT_ID,
            })
            await hass.async_block_till_done()
            result = connection.results[query_id]
            assert result is not None
            return result
        return [event for identity, event in connection.events if identity == 2][-1]

    def assert_retained(state: dict[str, Any]) -> None:
        """Projection authorization neither retires a Call nor withdraws presence."""
        assert state["call_id"] == CALL_ID
        assert state["generation"] == session.generation
        assert state["state"] == "in_call"
        assert state["connected_documents"] == 1 and state["available"] is True
        assert state.get("kind") != "closed"
        assert calls.get_session(CALL_ID, generation=session.generation) is session
        assert session.live and session.legs[LEG_ID] is participant
        assert participant.media_client_id == DOCUMENT_ID and participant.state == "in_call"
        assert session.controllers is controllers
        if binding is not None:
            assert session.controllers.document_grant_for(LEG_ID) is binding.grant
            assert binding.grant.leg is participant
        assert calls.resource_for(CALL_ID, descriptor_key) is descriptor
        assert session.committed_state is committed and not records
        assert phones.runtime.browser_documents.is_current(contact)
        assert phones.runtime.browser_documents.count("kitchen") == 1
        assert not connection.errors

    try:
        if channel == "push":
            api.websocket_subscribe_ha_softphone_state(hass, connection, {
                "id": 2, "endpoint_id": "kitchen", "media_client_id": DOCUMENT_ID,
            })
        initial = await projection()
        assert initial["can_control"] is True and initial["can_attach_media"] is True
        assert initial["media_owner"] == socket_owner
        assert initial["owns_media"] is (socket_owner == "self")
        assert_retained(initial)

        await hass.auth.async_update_user(user, group_ids=[GROUP_ID_READ_ONLY])
        await hass.async_block_till_done()
        assert user.permissions.check_entity(account_entity.entity_id, "read")
        assert not user.permissions.check_entity(account_entity.entity_id, "control")
        denied = await projection()
        assert denied["can_control"] is False
        assert denied["can_attach_media"] is False
        assert denied["media_owner"] == "other" and denied["owns_media"] is False
        assert_retained(denied)

        # Restoring permission uses the exact still-existing grant and contact;
        # it cannot create a new Call, participant, document or media owner.
        await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
        await hass.async_block_till_done()
        restored = await projection()
        assert restored["can_control"] is True and restored["can_attach_media"] is True
        assert restored["media_owner"] == socket_owner
        assert restored["owns_media"] is (socket_owner == "self")
        assert_retained(restored)
        if channel_claim is not None:
            owners, _lock, owner_key = channel_claim
            assert owners[owner_key] is owner
    finally:
        detach()
        for unsubscribe in tuple(connection.subscriptions.values()):
            unsubscribe()
        phones.runtime.browser_documents.close()
        if channel_claim is not None:
            await async_release_media_owner(*channel_claim, owner)
