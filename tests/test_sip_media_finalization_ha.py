"""An accepted media transaction drains retired workers on every exit path."""

import asyncio

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_client import PreparedDialogMediaUpdate
from .test_sip_client_remote_video_nat_ha import confirmed as confirmed, assert_audio_socket_usable


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("outcome", ["accepted", "dialog-ended", "ack-timeout", "observer-error"])
async def test_remote_accepted_media_finalizes_after_publication_or_terminal_race(confirmed, outcome, caplog):
    client, previous, peer, audio, remote_audio, _stage = confirmed
    events = []

    async def prepare(_previous, candidate, _method):
        async def commit():
            events.append(("commit", client.dialog))
            if outcome == "dialog-ended":
                client.dialog = None
            elif outcome == "ack-timeout":
                client._uas_invite_ack_timeout.set()

        async def rollback():
            events.append(("rollback", client.dialog))

        def published(actual):
            assert client.dialog is actual
            events.append(("publish", actual))
            if outcome == "observer-error":
                raise RuntimeError("injected publication observer error")

        async def finalize():
            events.append(("finalize", client.dialog))
            await asyncio.sleep(0)
            events.append(("drained", client.dialog))

        return PreparedDialogMediaUpdate(commit, rollback, on_committed=published,
            media_contract=candidate, finalize=finalize)

    client.on_media_update = prepare
    request = sip.build_request("INVITE", previous.local_uri, [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{peer.transport.get_extra_info('sockname')[1]};branch=z9hG4bK-finalize;rport"),
        ("From", f"<{previous.remote_uri}>;tag=remote"),
        ("To", f"<{previous.local_uri}>;tag={client.dialog_ids.local_tag}"),
        ("Contact", f"<{previous.remote_target_uri}>"),
        ("Call-ID", client.dialog_ids.call_id), ("CSeq", "2 INVITE"),
        ("Content-Type", "application/sdp")], previous.local_sdp_body.encode())
    peer.transport.sendto(request, ("127.0.0.1", client.local_sip_port))
    raw, address = await asyncio.wait_for(client.queue.get(), 1)
    result = await client._handle_dialog_media_request(sip.parse_message(raw), *address)
    assert result == ("ack_timeout" if outcome in {"dialog-ended", "ack-timeout"} else None)
    if outcome == "observer-error":
        assert "Committed SIP media observer failed" in caplog.text
    expected = ["commit", "publish", "finalize", "drained"]
    if outcome in {"dialog-ended", "ack-timeout"}:
        expected.remove("publish")
    assert [name for name, _ in events] == expected
    assert events[0][1] is previous
    assert events[-1][1] is client.dialog
    if outcome == "dialog-ended":
        assert client.dialog is None
    elif outcome == "ack-timeout":
        assert client.dialog is previous
    else:
        assert client.dialog is not previous
    responses = []
    async with asyncio.timeout(1):
        while not responses or responses[-1].status_code < 200:
            message, _address = await peer.messages.get()
            if message.is_response:
                responses.append(message)
    assert responses[-1].status_code == 200
    await assert_audio_socket_usable(audio, remote_audio)
