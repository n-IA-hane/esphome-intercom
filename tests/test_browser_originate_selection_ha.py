"""Originate through the public HA service with an explicitly selected source account."""

from contextlib import AsyncExitStack

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.directory.account_dialing import account_uses_ha_only
from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .test_browser_logical_availability_ha import open_browser_ws, resources, ws_request
from .test_popup_closed_app_receiver_ha import (
    canonical_browser as canonical_browser,
    closed_popup_receiver as closed_popup_receiver,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def passive_documents(closed_popup_receiver, hass_ws_client, hass_admin_user, request):
    lab = closed_popup_receiver
    mode = request.param
    contacts = lab.runtime.browser_documents
    async with AsyncExitStack() as cleanup:
        count = {"closed": 0, "one": 1, "two": 2, "foreign": 1, "stale": 1}[mode]
        for index in range(count):
            client = await open_browser_ws(lab, hass_ws_client)
            cleanup.push_async_callback(client.close)
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                endpoint_id=lab.browser_endpoint_id, document_id=f"passive-source-document-{index}", connection_epoch=1)
            if mode == "stale":
                await client.close()
                await lab.hass.async_block_till_done()
        documents = contacts.documents_for(lab.browser_endpoint_id)
        assert len(documents) == (0 if mode == "stale" else count)
        user_id = documents[0].user_id if documents else hass_admin_user.id
        if mode == "foreign":
            operator = await lab.hass.auth.async_create_user("Other operator", group_ids=[GROUP_ID_ADMIN])
            assert user_id != operator.id
            user_id = operator.id
        yield Context(user_id=user_id)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("passive_documents", ["closed", "one", "two", "foreign", "stale"], indirect=True)
async def test_account_action_without_source_document_or_sip_contact(
    closed_popup_receiver, registered_phones, passive_documents,
):
    lab = closed_popup_receiver
    endpoints = lab.runtime.endpoints
    source = endpoints.require(lab.browser_endpoint_id)
    entry = config_entry(lab.hass)
    device = async_ensure_endpoint_device(lab.hass, entry, source, endpoints)
    registrar = integration_services(lab.hass).get("registrar")
    endpoints.update("transfer_b", name="Doorbell")
    lab.runtime.directory.replace(roster_from_peers(lab.hass, [], registrar.registered_roster_entries()))
    assert not registrar.registered_contacts(source.username)
    assert registrar.registered_contacts("transfer_b")
    assert account_uses_ha_only(lab.hass, source)
    assert resources(lab)["call_scoped_quiescent"]

    changes = []
    unsubscribe = lab.calls.subscribe_state(changes.append)
    try:
        with pytest.raises(ServiceValidationError) as error:
            await lab.hass.services.async_call("voip_stack", "call", {
                "device_id": device.id, "destination": "Doorbell", "ha_bridge": False,
            }, blocking=True, context=passive_documents)
    finally:
        unsubscribe()
    assert error.value.translation_key == "browser_call_requires_client"
    assert not changes
    assert "Incoming call" not in registered_phones[1].read()
    assert resources(lab)["call_scoped_quiescent"]
