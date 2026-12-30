"""Call-Info stays private across the actual PBX admission and presentation path."""
import asyncio

import pytest

from custom_components.voip_stack.drivers.sip.calls import current_icon_uri
from .test_automation_originate_ha import lab as lab
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_contact_photo_http_ha import book_lab as book_lab, photo_lab as photo_lab
from .test_trunk_calls_ha import trunks as trunks


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("privacy", [False, True])
async def test_digest_peer_icon_is_private_and_never_blindly_propagated(lab, privacy):
    bind_peer(lab)
    caller = peer_client("UDP")
    url = "https://provider.invalid/call-media"
    lab.hass.config.allowlist_external_urls.add("https://provider.invalid/")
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
    lab.hass.config.allowlist_external_urls.add("https://provider.invalid/")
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


@pytest.mark.parametrize("case", ["mixed", "unlisted", "unreachable", "private", "hidden", "revoke"])
async def test_registered_source_and_local_fallback_obey_photo_visibility(photo_lab, monkeypatch, case):
    from unittest.mock import AsyncMock
    from urllib.parse import urlsplit
    from homeassistant.components.http import ApiConfig
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip_invite_size import InviteSizePolicy
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
    from custom_components.voip_stack.ha.contacts import photo_http
    from custom_components.voip_stack.ha.directory import call_photo
    from custom_components.voip_stack.ha.contacts.photos import normalize_photo
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from .test_automation_originate_ha import (
        PHONE_CAPABILITIES, PHONE_PASSWORD, register_client_capabilities, register_shared_phone,
    )
    from .test_contact_photo_http_ha import get, png

    lab = photo_lab
    hass = lab.hass
    hass.config.api = ApiConfig("127.0.0.1", "127.0.0.1", 8123, False)
    if case != "unlisted":
        hass.config.allowlist_external_urls.add("https://provider.invalid/avatars/")
    lab.store.set_fallback_photos({("sip_account", "bedroom1"): lab.pid})
    account = viewer_id(lab.entry, "bedroom1")
    assert account and viewer_id(lab.entry, "bedroom0")
    if case == "hidden":
        lab.store.set_destination_visibility(account, "hidden")
    local = photo_http.photo_path(lab.token, lab.pid)
    monkeypatch.setattr(photo_http, "person_photo_url", lambda *_: "http://127.0.0.1:8123" + local)
    remote = "https://provider.invalid/avatars/source.png"
    blue = normalize_photo(png("blue"))
    fetch = AsyncMock(return_value=blue if case == "mixed" else None)
    monkeypatch.setattr(call_photo, "_fetch", fetch)
    await register_shared_phone(lab, 0, network=True, user_agent="ESPHome-VoIP-Stack Call-Info-Icon/1")
    row = next(item for item in sip_registrar(hass).registered_roster_entries() if item.id == "bedroom0")
    lab.roster[next(i for i, current in enumerate(lab.roster) if current.id == row.id)] = row
    lab.runtime.directory.replace(lab.roster)
    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    caller.invite_size_policy = InviteSizePolicy(path_mtu=8192)
    caller.caller_icon = remote
    build = caller._build_pending_invite
    prefix = b'Call-Info: <https://other.invalid/info>;purpose=info;label="Hello, office", ' \
             b'<https://other.invalid/first.png>;purpose=icon\r\n'
    if case == "private":
        prefix += b"Privacy: id\r\n"
    caller._build_pending_invite = lambda: build().replace(b"Call-Info: ", prefix + b"Call-Info: ", 1)
    screen = lab.phones[0]
    screen.auto_answer = False
    try:
        await register_client_capabilities(lab, 1, caller, PHONE_CAPABILITIES)
        assert await caller.invite(target="bedroom0", remote_host="127.0.0.1",
                                   remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4) == "ringing"
        await asyncio.wait_for(screen.invited.wait(), 2)
        assert remote not in str(screen.invites[0].headers)
        assert "other.invalid" not in str(screen.invites[0].headers)
        picture = sip.call_info_icon(screen.invites[0])
        fetch.assert_not_awaited()
        if case in {"private", "hidden"}:
            assert not picture
        elif case == "unlisted":
            assert urlsplit(picture).path == local
            assert (await get(hass, lab.token, lab.pid + ".jpg")).status == 200
            fetch.assert_not_awaited()
        else:
            path = urlsplit(picture).path
            assert path.startswith("/api/voip_stack/contact_photo/") and path != local
            token, filename = path.split("/")[-2:]
            if case == "revoke":
                lab.store.set_destination_visibility(account, "hidden")
            response = await get(hass, token, filename)
            if case == "revoke":
                assert response.status == 404
                fetch.assert_not_awaited()
            else:
                fetch.assert_awaited_once_with(hass, remote)
                assert response.status == 200
                assert response.body == (blue if case == "mixed" else await lab.photos.async_read(lab.pid))
        screen.answer()
        assert await caller.wait_for_final(timeout=3) == "in_call"
    finally:
        await caller.terminate()
        await caller.close()
        await lab.store.async_flush()
