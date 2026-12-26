"""Call-Info stays private across the actual PBX admission and presentation path."""
import asyncio

import pytest

from custom_components.voip_stack.drivers.sip.calls import current_icon_uri
from .test_automation_originate_ha import lab as lab
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_trunk_calls_ha import trunks as trunks


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("privacy", [False, True])
async def test_digest_peer_icon_is_private_and_never_blindly_propagated(lab, privacy):
    bind_peer(lab)
    caller = peer_client("UDP")
    url = "https://provider.invalid/call-media"
    build = caller._build_pending_invite
    headers = f"Call-Info: <{url}>;purpose=icon\r\n" + ("Privacy: id\r\n" if privacy else "")
    caller._build_pending_invite = lambda: build().replace(b"\r\n\r\n", b"\r\n" + headers.encode() + b"\r\n", 1)
    try:
        state = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert current_icon_uri(session, "recipient") == ("" if privacy else url)
        assert url not in str(lab.phones[0].invites[-1].headers)
        assert url not in str(dict(session.metadata))
        await caller.terminate()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        assert not current_icon_uri(session, "recipient")
    finally:
        await caller.close()


@pytest.mark.parametrize("registered_here", [True, False])
async def test_local_digest_phone_needs_its_own_authenticated_contact(lab, registered_here):
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from .test_automation_originate_ha import PHONE_CAPABILITIES, PHONE_PASSWORD, register_client_capabilities

    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    url = "https://provider.invalid/local-picture"
    caller.caller_icon = url
    try:
        if registered_here:
            await register_client_capabilities(lab, 1, caller, PHONE_CAPABILITIES)
        state = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert current_icon_uri(session, "recipient") == (url if registered_here else "")
        assert url not in str(lab.phones[0].invites[-1].headers)
        await caller.terminate()
    finally:
        await caller.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_provider_answer_and_update_change_the_same_live_picture(trunks, hass_admin_user, monkeypatch):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from .native_document_test_inputs import begin_call, drain_tasks, register_documents
    from .terminal_test_inputs import legacy_intent_from
    from .test_queue_call_ha import wait_until

    provider = trunks.phones[0]
    url = "https://provider.invalid/answer"
    send = provider.transport.sendto

    def send_with_icon(data, addr):
        response = sip.parse_message(data)
        if response.status_code == 200 and response.header("CSeq").endswith(" INVITE"):
            data = data.replace(b"\r\n\r\n", f"\r\nCall-Info: <{url}>;purpose=icon\r\n\r\n".encode(), 1)
        send(data, addr)

    monkeypatch.setattr(provider.transport, "sendto", send_with_icon)
    account = PhoneEndpoint(endpoint_id="101", username="101", name="Reception",
        device_id="icon-device", kind=EndpointKind.SIP_ACCOUNT, availability="available")
    doc = "icon-document"
    context = await register_documents(trunks, (account,), hass_admin_user, (doc,))
    tasks = []
    try:
        session, _, command = await begin_call(trunks, account, "External", doc, context, tasks)
        await command
        await wait_until(lambda: session.state == "in_call")
        assert current_icon_uri(session, "initiator") == url
        req = provider.invites[0]
        host, port = provider.transport.get_extra_info("sockname")
        headers = [
            ("Via", f"SIP/2.0/UDP {host}:{port};branch=z9hG4bK-icon-update"),
            ("From", req.header("To") + ";tag=bedroom"), ("To", req.header("From")),
            ("Call-ID", req.header("Call-ID")), ("CSeq", "4 UPDATE"),
            ("Call-Info", f"<{url}/new>;purpose=icon"),
        ]
        commits = [session.committed_state]
        unsubscribe = trunks.calls.subscribe_state(
            lambda event: commits.append(event) if event.call_id == session.call_id else None)
        try:
            send(sip.build_request("UPDATE", str(sip.parse_sip_uri(req.header("Contact"))), headers), provider.remote)
            await wait_until(lambda: current_icon_uri(session, "initiator") == url + "/new")
        finally:
            unsubscribe()
        # The answer can still publish unrelated media facts after in_call.
        # Compare the consecutive commits that actually carry the image change.
        changes = [(old, new) for old, new in zip(commits, commits[1:])
                   if old.icon_revision != new.icon_revision]
        (before, after), = changes
        assert after.icon_revision == before.icon_revision + 1
        assert before.without_media_observations() == after.without_media_observations()
        assert after.sequence == before.sequence
    finally:
        for active in tuple(trunks.calls.sessions.values()):
            if active.live:
                await trunks.calls.request_termination(active.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await drain_tasks(tasks)
