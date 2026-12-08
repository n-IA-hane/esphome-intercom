"""A retained external SIP leg keeps its selected caller policy after transfer."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

from .test_bridge_connected_identity_wire_ha import _identity_phone
from .test_queue_call_ha import wait_until
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .native_document_test_inputs import begin_call, drain_tasks, register_documents


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("mode", ["trunk", "caller", "account"])
async def test_transferred_trunk_leg_respects_forced_from_on_update_and_bye(trunks, monkeypatch, hass_admin_user, mode):
    runtime = trunks
    provider, target = runtime.phones
    _identity_phone(monkeypatch, provider, "External party")
    _identity_phone(monkeypatch, target, "Connected reception")
    runtime.runtime.trunk_configs["home"].update(
        trunk_caller_id_policy=mode, trunk_caller_id="+3906123400", trunk_caller_name="Main office",
    )
    account = PhoneEndpoint(endpoint_id="101", username="101", name="Reception",
        device_id="identity-transfer-card", kind=EndpointKind.SIP_ACCOUNT, availability="available")
    document_id = "identity-transfer-owner"
    context = await register_documents(runtime, (account,), hass_admin_user, (document_id,))
    tasks = []
    try:
        session, _document, command = await begin_call(runtime, account, "External",
            document_id, context, tasks)
        call_id = session.call_id
        await command
        await wait_until(lambda: session.state == "in_call")
        source_leg, = (leg for leg in session.legs.values() if leg.dialog is not None)
        source_client = source_leg.dialog
        contact = source_client.local_contact_uri
        credential = (source_client.username, source_client.auth_username, source_client.password)
        original_dialog_id = source_client.dialog.call_id
        initial = provider.invites[-1]
        expected_initial = "+3906123400" if mode == "trunk" else "101"
        assert sip.parse_sip_uri(sip.name_addr_uri(initial.header("From"))).user == expected_initial

        result = await runtime.hass.services.async_call("voip_stack", "transfer", {
            "device_id": account.device_id, "call_id": call_id, "destination": "bedroom1",
        }, blocking=True, return_response=True, context=context)
        assert result["success"], result
        assert sip_calls.source_sip_client_for(runtime.calls, call_id) is source_client
        destination_id = runtime.calls.bridge_link_for(call_id)
        session = runtime.calls.get_session(call_id)
        await wait_until(lambda: f"voip-bridge-identity-{destination_id}" not in session.named_tasks)

        expected = "+3906123400" if mode == "trunk" else "bedroom1"
        assert sip.parse_sip_uri(source_client.dialog.local_uri).user == expected
        identity_updates = [message for message in provider.requests if message.method == "UPDATE" and not message.body]
        if mode != "trunk":
            assert identity_updates
            assert sip.parse_sip_uri(identity_updates[-1].header("From")).user == "bedroom1"
        else:
            assert all(sip.parse_sip_uri(message.header("From")).user == expected for message in identity_updates)
            assert source_client.local_name == "Main office"
        assert source_client.dialog.call_id == original_dialog_id
        assert source_client.local_contact_uri == contact
        assert (source_client.username, source_client.auth_username, source_client.password) == credential
        assert len(provider.invites) == 1 and len(target.invites) == 1
        assert runtime.calls.resource_for(call_id, "relay") is not None

        await runtime.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_complete"))
        await wait_until(lambda: not runtime.calls.sessions)
        bye = next(message for message in reversed(provider.requests) if message.method == "BYE")
        assert sip.parse_sip_uri(bye.header("From")).user == expected
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await drain_tasks(tasks)
