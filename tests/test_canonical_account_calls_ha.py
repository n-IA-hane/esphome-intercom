"""Upgrade existing HA receivers, then exercise their public SIP call paths."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
from custom_components.voip_stack.ha.configuration.phone_config import migrate_browser_accounts, endpoint_from_subentry
from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_browser_logical_availability_ha import (
    logical_browser as logical_browser,
    test_late_view_preserves_document_and_service_answer_cancels_noanswer as late_answer,
    test_document_presence_selects_unavailable_or_noanswer_policy as contact_policy,
    test_document_contact_and_view_lifetime_are_separate_from_enabled_state as card_presence,
    registered_phones as registered_phones,
    trunks as trunks,
    lab as lab,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def canonical_browser(logical_browser):
    fixture = logical_browser
    entry = config_entry(fixture.hass)
    before = fixture.browser_subentry.subentry_id
    migrate_browser_accounts(fixture.hass, entry)
    await async_migrate_account_identities(fixture.hass, entry)
    fixture.browser_subentry = entry.subentries[before]
    assert fixture.browser_subentry.data['kind'] == 'sip_account'
    # The transfer peer fixture creates independent runtime-only SIP accounts.
    # Replace only the migrated subject; a full config sync deliberately removes
    # those unconfigured peers and would test fixture deletion, not upgrade.
    configured = endpoint_from_subentry(entry, fixture.browser_subentry)
    previous = fixture.runtime.endpoints.require(configured.endpoint_id)
    fixture.runtime.endpoints.upsert(replace(configured,
        device_id=previous.device_id, entity_ids=previous.entity_ids))
    fixture.browser_endpoint_id = fixture.runtime.endpoints.require(configured.endpoint_id).endpoint_id
    assert fixture.browser_endpoint_id == configured.endpoint_id
    assert fixture.browser_endpoint_id == fixture.browser_subentry.data['username']
    bindings = HaCardBindings(fixture.hass, entry, fixture.runtime,
        lambda ids: recompute_account_availability(fixture.hass, ids))
    fixture.runtime.ha_bindings = bindings
    await bindings.async_start()
    recompute_account_availability(fixture.hass)
    assert fixture.runtime.endpoints.require(fixture.browser_endpoint_id).availability.value == 'offline'
    yield fixture
    await bindings.async_close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_named_destination_calls_its_registered_account_with_a_uri_shaped_name(
    canonical_browser, registered_phones, hass_ws_client,
):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    from .document_media_test_inputs import connected_document, document_context
    from .test_browser_logical_availability_ha import open_browser_ws, resources, ws_request

    lab = canonical_browser
    registrar = _integration_services(lab.hass).get("registrar")
    original_account = registrar.accounts["transfer_b"]
    registry = lab.runtime.endpoints
    registry.update("transfer_b", name="Reception@Hotel")
    async_ensure_endpoint_device(lab.hass, config_entry(lab.hass), registry.require("transfer_b"), registry)
    lab.runtime.directory.replace(roster_from_peers(lab.hass, [], registrar.registered_roster_entries()))
    client = await open_browser_ws(lab, hass_ws_client)
    await ws_request(client, "voip_stack/subscribe_browser_terminal",
        endpoint_id=lab.browser_endpoint_id, document_id="operator-card-document", connection_epoch=1)
    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
        "device_id": "browser-casa", "destination": "Reception@Hotel", "media_client_id": "operator-card-document",
    }, blocking=True, return_response=True,
        context=document_context(lab.runtime, lab.browser_endpoint_id, "operator-card-document")))
    try:
        async with connected_document(lab, lab.browser_endpoint_id, "operator-card-document", command=command):
            reply = await command
            call_id = reply["call"]["call_id"]
            await asyncio.to_thread(registered_phones[1].wait_for, "Call established", 4)
            assert "Incoming call" not in registered_phones[2].read()
            assert registrar.accounts["transfer_b"] == original_account
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": call_id,
            }, blocking=True)
    finally:
        if not command.done():
            command.cancel()
        await asyncio.gather(command, return_exceptions=True)
        await client.close()
    async with asyncio.timeout(3):
        while lab.calls.sessions:
            await asyncio.sleep(.01)
    assert resources(lab)["call_scoped_quiescent"]


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('transport', ['udp', 'tcp'])
@pytest.mark.parametrize('live_document', [False, True])
async def test_canonical_account_routes_by_registered_and_live_document_contacts(
        canonical_browser, registered_phones, transport, live_document, hass_ws_client):
    await contact_policy(canonical_browser, registered_phones, transport, live_document, hass_ws_client)


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_canonical_account_presence_and_enabled_policy_are_distinct(canonical_browser, hass_ws_client):
    await card_presence(canonical_browser, hass_ws_client)


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 3, 'extension': '101'}], indirect=True)
@pytest.mark.parametrize(('transport', 'dial_target'), [('udp', 'Casa'), ('tcp', '101')])
async def test_canonical_late_view_answers_live_document_offer_and_cancels_fallback(
        canonical_browser, registered_phones, hass_ws_client, transport, dial_target):
    assert canonical_browser.browser_subentry.data["username"] == "Casa"
    await late_answer(canonical_browser, registered_phones, hass_ws_client, transport, dial_target)
