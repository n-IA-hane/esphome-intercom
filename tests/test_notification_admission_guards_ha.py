"""A late document may not bypass account, controller, lease or launch policy."""

import asyncio
import pytest
from homeassistant.exceptions import ServiceValidationError
from custom_components.voip_stack.ha.services import softphone_answer, softphone_commands
from tests.command_test_inputs import command_runtime as command_runtime

pytestmark = pytest.mark.ha


@pytest.mark.parametrize('case', ['future-tier', 'source-account', 'withdrawn', 'wrong-user',
    'ended-dial', 'old-generation', 'old-dial'])
async def test_late_notification_cannot_bypass_existing_offer_guards(command_runtime, case):
    lab = command_runtime
    session, _driver = lab.create('guard-call', role='source' if case == 'source-account' else 'destination')
    dial = lab.offer(session, 'bedroom' if case == 'source-account' else 'kitchen')
    dial.offers.late_answers = True
    offer = next(iter(dial.offers.pending.values()))
    pending = None
    if case != 'future-tier':
        pending = asyncio.create_task(offer._dial())
        await asyncio.sleep(0)
        assert offer.started
    documents = lab.runtime.browser_documents
    record = documents.acquire('kitchen', 'notification-guard-document', object(),
        'unrelated-user' if case == 'wrong-user' else lab.context.user_id)
    if case == 'withdrawn':
        documents.withdraw(record)
    if case == 'ended-dial':
        dial.operation.finish()
    call = lab.service(call_id=session.call_id, media_client_id=record.document_id,
        expected_generation=session.generation - (case == 'old-generation'),
        dial_id=dial.operation.operation_id + (case == 'old-dial'))
    before = tuple(dial.offers.pending)
    try:
        with pytest.raises(ServiceValidationError):
            command = await softphone_commands.async_resolve_browser_call_command(lab.hass, call)
            await softphone_answer.async_answer_browser_call(lab.hass, call, command)
        assert tuple(dial.offers.pending) == before
        assert not dial.adoptions and session.live
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
