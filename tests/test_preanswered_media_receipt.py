"""An already answered trunk still publishes each accepted hold exactly once."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.core.sip import SipUri
from custom_components.voip_stack.core.sip_dialog import AcceptedMediaSuperseded
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.ha.media.media_renegotiation import async_prepare_media_update
from custom_components.voip_stack.pbx.call.media import MediaDirection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_server_state import SipInvite

from .permanent_media_support import attach_runtime, MemoryDatagramTransport

pytestmark = pytest.mark.ha


class RecordedStream(MediaStream):
    """Only the two UDP endpoints are substituted; codecs and admission are real."""

    async def _start(self):
        self.rtp_transport = MemoryDatagramTransport()
        self.rtcp_transport = MemoryDatagramTransport()


@pytest.mark.parametrize("superseded", [False, True])
async def test_preanswered_trunk_publishes_hold_only_with_current_accepted_description(superseded):
    registry = CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop())
    attach_runtime(hass, registry, compose_drivers=True)
    session = registry.upsert("trunk-dialog", state="in_call", owner="automation")
    fmt = RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    previous = SipInvite(source_host="192.0.2.20", source_port=5060,
        request_uri=SipUri("automation", "192.0.2.10"), caller_uri=SipUri("peer", "192.0.2.20"),
        target="automation", caller="peer", call_id=session.call_id, cseq="1 INVITE",
        remote_sdp=b"v=0\r\no=- 1 1 IN IP4 192.0.2.20\r\ns=peer\r\nc=IN IP4 192.0.2.20\r\n"
                   b"t=0 0\r\nm=audio 41000 RTP/AVP 8\r\na=sendrecv\r\n",
        send_format=fmt, recv_format=fmt, remote_rtp_host="192.0.2.20", remote_rtp_port=41000,
        initial_response_sent=True, received_via_trunk=True)
    audio = AudioMediaLeg(previous, RecordedStream(42000))
    leg = registry.add_leg(session.call_id, previous.call_id, kind=LegKind.TRUNK, role="trunk", state="in_call")
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", audio)
    leg.driver.bind_incoming_contract(previous)
    descriptor = {"invite": previous, "audio_leg": audio, "local_rtp_port": audio.local_port}
    registry.attach_media(session.call_id, descriptor, provisional=True)
    registry.set_pending_invite(session.call_id, previous)
    first = leg.accepted_media_receipt
    candidate = replace(previous, cseq="2 INVITE", remote_rtp_port=41100,
        remote_sdp=previous.remote_sdp.replace(b"41000", b"41100").replace(b"sendrecv", b"sendonly"),
        local_audio_direction="recvonly", remote_audio_direction="sendonly")
    prepared = None
    try:
        await audio.start()
        prepared = await async_prepare_media_update(hass, "192.0.2.10", previous, candidate, "INVITE")
        assert prepared.status == 200 and prepared.media_contract is candidate
        assert "a=recvonly" in prepared.answer_sdp
        prepared.validate()
        await prepared.commit()
        assert audio.contract.remote_rtp_port == 41100
        assert leg.accepted_media_receipt is first
        assert session.artifacts.pending_invite is descriptor["invite"] is previous
        if superseded:
            registry.release_resource(session.call_id, f"preanswered:{session.call_id}", value=descriptor)
            replacement = dict(descriptor)
            registry.attach_media(session.call_id, replacement, provisional=True)
            with pytest.raises(AcceptedMediaSuperseded, match="owner changed"):
                prepared.commit_accepted(candidate)
            assert leg.accepted_media_receipt is first
            assert session.artifacts.pending_invite is replacement["invite"] is previous
        else:
            prepared.commit_accepted(candidate)
            receipt = leg.accepted_media_receipt
            assert receipt is not first and receipt.current
            assert receipt.accepted.audio.local is MediaDirection.RECEIVE
            assert receipt.accepted.audio.remote is MediaDirection.SEND
            assert descriptor["invite"] is session.artifacts.pending_invite is candidate
    finally:
        if prepared is not None and prepared.rollback is not None:
            await prepared.rollback()
        await registry.shutdown()
