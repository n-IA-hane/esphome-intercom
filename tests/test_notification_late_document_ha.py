"""Notification-created document joins the original ringing SIP-to-account Dial."""

import asyncio

import pytest

from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.test_browser_logical_availability_ha import (
    open_browser_ws, ws_request, public_phone, resources, end_call,
)
from tests.document_media_test_inputs import connected_document, document_context
from tests.test_shared_account_fork_ha import shared_account as shared_account, assert_no_active_calls

pytestmark = pytest.mark.ha


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
async def test_new_notification_document_answers_same_ringing_sip_call(
    canonical_browser, registered_phones, hass_ws_client,
):
    current = canonical_browser
    endpoint = current.browser_endpoint_id
    old = await open_browser_ws(current, hass_ws_client)
    fresh = None
    response = media = None
    caller = registered_phones[0]
    try:
        await ws_request(old, 'voip_stack/subscribe_browser_terminal', endpoint_id=endpoint,
            document_id='old-background-document', connection_epoch=1)
        await asyncio.to_thread(caller.command, '/dial 221')
        async with asyncio.timeout(4):
            while (phone := await public_phone(current))['state'] != 'ringing':
                await asyncio.sleep(.01)
        identity = phone['calls'][0]['call_id']
        session = current.calls.get_session(identity)
        dial = session.artifacts.dial_attempt
        generation = session.generation
        routing_request = dial.routing_request
        fresh = await open_browser_ws(current, hass_ws_client)
        await ws_request(fresh, 'voip_stack/subscribe_browser_terminal', endpoint_id=endpoint,
            document_id='notification-new-document', connection_epoch=1)
        phone = await public_phone(current)
        assert phone['state'] == 'ringing' and current.runtime.browser_documents.count(endpoint) == 2
        assert session.artifacts.dial_attempt is dial and dial.accepting
        response = asyncio.create_task(current.hass.services.async_call('voip_stack', 'answer', {
            'device_id': 'browser-casa', 'call_id': identity, 'media_client_id': 'notification-new-document',
            'expected_generation': session.generation, 'dial_id': dial.operation.operation_id,
        }, context=document_context(current.runtime, endpoint, 'notification-new-document'), blocking=True))
        media = connected_document(current, endpoint, 'notification-new-document', call_id=identity, command=response)
        document = await media.__aenter__()
        await response
        await asyncio.to_thread(caller.wait_for, 'Call established', 4)
        phone = await public_phone(current)
        assert phone['state'] == 'in_call' and phone['calls'][0]['call_id'] == identity
        assert session.artifacts.dial_attempt is dial and session.generation == generation
        assert dial.routing_request is routing_request
        assert document.media.call_id == identity
        assert document.socket.contracts and not document.socket.closed
        assert session.media_owner_for(endpoint) == 'notification-new-document'
        await current.hass.services.async_call('voip_stack', 'hangup', {
            'device_id': 'browser-casa', 'call_id': identity,
        }, blocking=True)
    finally:
        if response is not None:
            if not response.done():
                response.cancel()
            await asyncio.gather(response, return_exceptions=True)
        if media is not None:
            await media.__aexit__(None, None, None)
        if fresh is not None:
            await fresh.close()
        await old.close()
        await end_call(current, caller)
        assert resources(current)['call_scoped_quiescent']


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
async def test_notification_first_document_joins_its_already_ringing_sip_account(
    shared_account, hass_ws_client,
):
    current, caller, recipients = shared_account
    endpoint = current.browser_endpoint_id
    fresh = response = media = None
    try:
        assert current.runtime.browser_documents.count(endpoint) == 0
        await asyncio.to_thread(caller.command, '/dial 221')
        await asyncio.to_thread(recipients[0].wait_for, 'Incoming call', 4)
        async with asyncio.timeout(4):
            while (phone := await public_phone(current))['state'] != 'ringing':
                await asyncio.sleep(.01)
        identity = phone['calls'][0]['call_id']
        session = current.calls.get_session(identity)
        dial = session.artifacts.dial_attempt
        assert not dial.offers.pending
        generation, routing_request = session.generation, dial.routing_request
        fresh = await open_browser_ws(current, hass_ws_client)
        await ws_request(fresh, 'voip_stack/subscribe_browser_terminal', endpoint_id=endpoint,
            document_id='notification-first-document', connection_epoch=1)
        response = asyncio.create_task(current.hass.services.async_call('voip_stack', 'answer', {
            'device_id': 'browser-casa', 'call_id': identity, 'media_client_id': 'notification-first-document',
            'expected_generation': session.generation, 'dial_id': dial.operation.operation_id,
        }, context=document_context(current.runtime, endpoint, 'notification-first-document'), blocking=True))
        media = connected_document(current, endpoint, 'notification-first-document', call_id=identity, command=response)
        document = await media.__aenter__()
        await response
        await asyncio.to_thread(caller.wait_for, 'Call established', 4)
        assert session.state == 'in_call' and session.artifacts.dial_attempt is dial
        assert session.generation == generation and dial.routing_request is routing_request
        assert session.media_owner_for(endpoint) == 'notification-first-document'
        assert document.socket.contracts
        await assert_no_active_calls(recipients)
        await current.hass.services.async_call('voip_stack', 'hangup', {
            'device_id': 'browser-casa', 'call_id': identity,
        }, blocking=True)
    finally:
        if response is not None:
            if not response.done():
                response.cancel()
            await asyncio.gather(response, return_exceptions=True)
        if media is not None:
            await media.__aexit__(None, None, None)
        if fresh is not None:
            await fresh.close()
        await end_call(current, caller)
