"""A real REFER owns retirement while its committed transfer receipt stays valid."""

import asyncio

import pytest

from custom_components.voip_stack.ha.sip import transfer as call_transfer
from custom_components.voip_stack.pbx.transfer import PreparedTransferConnection
from .test_sip_phone_transfers_ha import registered_phones as registered_phones, establish_consultation
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_refer_result_keeps_committed_receipt_and_captured_media_until_settlement(
    trunks, registered_phones, monkeypatch,
):
    lab = trunks
    original_id, consultation = await establish_consultation(lab, registered_phones)
    original = lab.calls.get_session(original_id)
    original_token = original.token
    original_relay = lab.calls.resource_for(original_id, "relay")
    relay = lab.calls.resource_for(consultation.call_id, "relay")
    destination = next(leg for leg in consultation.legs.values()
        if leg.endpoint_id == "transfer_c")
    audio = destination.media.audio
    media_identity = (audio, audio.sender, audio.encoder, audio.receiver,
        audio.stream.rtp_transport, audio.stream.rtcp_transport,
        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
    departing = tuple(leg for session in (original, consultation)
        for leg in session.legs.values() if leg.endpoint_id == "transfer_b")
    entered, finish_media = asyncio.Event(), asyncio.Event()
    refer_finished, return_to_referrer = asyncio.Event(), asyncio.Event()
    prepare = PreparedTransferConnection.prepare
    transfer = call_transfer.async_transfer_target
    prepared = []

    async def prepare_media(connection):
        result = await prepare(connection)
        prepared.append(connection)
        entered.set()
        await finish_media.wait()
        return result

    async def relay_refer(*args, **kwargs):
        result = await transfer(*args, **kwargs)
        # Media and membership have committed, but the actual REFER task has
        # not returned its final NOTIFY. Retirement must wait for that task.
        refer_finished.set()
        await return_to_referrer.wait()
        return result

    monkeypatch.setattr(PreparedTransferConnection, "prepare", prepare_media)
    monkeypatch.setattr(call_transfer, "async_transfer_target", relay_refer)
    try:
        await asyncio.to_thread(registered_phones[1].command, "/atransferexec")
        await asyncio.wait_for(entered.wait(), 3)
        assert original.live and consultation.live and not consultation.absorbed_into_call_id
        assert lab.calls.resource_for(original_id, "relay") is original_relay
        assert lab.calls.resource_for(consultation.call_id, "relay") is relay
        assert not prepared[0].prepared.committed and prepared[0].prepared.receipt is None
        assert destination.media.audio is audio and audio.attachment.current
        # Local attended transfer is a common membership exchange; it no longer
        # manufactures a third Call or delegates a second Replaces INVITE.
        assert set(lab.calls.sessions) == {original_id, consultation.call_id}
        assert not list(lab.calls.resource_items("replacement_grant"))
        finish_media.set()
        await asyncio.wait_for(refer_finished.wait(), 3)
        receipt = prepared[0].prepared.receipt
        assert receipt is not None and receipt.current and receipt.session is original
        assert original.token == original_token and lab.calls.get_session(original_id) is original
        assert consultation.live and consultation.absorbed_into_call_id == original_id
        assert lab.calls.control_session(consultation.call_id) is None
        assert original.legs[destination.leg_id] is destination
        assert all(not leg.closed for leg in departing)
        replacement = lab.calls.resource_for(original_id, "relay")
        assert replacement is receipt.connection
        assert replacement is not relay
        assert replacement.right_media is relay.right_media
        assert replacement.right_transport is relay.right_transport
        assert (audio, audio.sender, audio.encoder, audio.receiver,
            audio.stream.rtp_transport, audio.stream.rtcp_transport,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == media_identity
        return_to_referrer.set()
        async with asyncio.timeout(3):
            while len(lab.calls.sessions) != 1:
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)
        assert tuple(lab.calls.sessions) == (original_id,)
        assert all(leg.closed for leg in departing)
        assert receipt.current and audio.attachment.current
        await asyncio.to_thread(registered_phones[2].hangup)
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        assert not list(lab.calls.resource_items("replacement_grant"))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.calls.endpoint_claims_snapshot()
        assert not receipt.current
    finally:
        finish_media.set()
        return_to_referrer.set()
