"""Answered waiting callers update the real permanent audio/video owner."""

import asyncio
from dataclasses import replace
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from custom_components.voip_stack.ha.media import media_renegotiation
from custom_components.voip_stack.core.sip_dialog import prepared_media_is_current
from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg

pytestmark = pytest.mark.ha


def _invite(*, payload=96, rate=8000, frame_ms=20, port=41000,
            event_payload=126, event_rate=48000, event_values=frozenset({1, 2, 3})):
    fmt = sdp.RtpPcmFormat(payload, "L16", rate, 1, frame_ms)
    events = sdp.RtpDtmfFormat(event_payload, event_rate, event_values)
    numbers = ",".join(map(str, sorted(event_values)))
    body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP {payload} {event_payload}\r\na=rtpmap:{payload} L16/{rate}/1\r\n"
            f"a=ptime:{frame_ms}\r\na=rtpmap:{event_payload} telephone-event/{event_rate}\r\n"
            f"a=fmtp:{event_payload} {numbers}\r\na=sendrecv\r\n")
    return SipInvite(source_host="127.0.0.1", source_port=5060,
        request_uri=sip.parse_sip_uri("sip:ha@127.0.0.1"),
        caller_uri=sip.parse_sip_uri("sip:peer@127.0.0.1"),
        target="automation", caller="peer", call_id="pending-contract", cseq="2 INVITE",
        remote_sdp=body.encode(), send_format=fmt, recv_format=fmt,
        send_formats=(fmt,), recv_formats=(fmt,), remote_rtp_host="127.0.0.1", remote_rtp_port=port,
        dtmf_direction=sdp.RtpDtmfDirection(events, events, (events,), (events,)),
        initial_response_sent=True)


def datagram():
    value = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    value.bind(("127.0.0.1", 0))
    value.setblocking(False)
    return value


@pytest.fixture
async def pending_media(hass, socket_enabled):
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_audio

    probe = datagram()
    base_port = probe.getsockname()[1]
    probe.close()
    runtime = VoipStackRuntime(transport_config=initialize_duration_config({"rtp_port": base_port}),
        assist_config={}, trunk_config={}, endpoints=EndpointRegistry(), phones=None)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    registry = runtime.sip = CallRegistry(allow_dark_sessions=True)
    from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
    from custom_components.voip_stack.drivers.sip.hold import adopt_sip_media
    compose_leg_drivers(hass, runtime)
    previous = _invite()
    session = registry.upsert(previous.call_id, state="in_call", owner="automation")
    registry.observe_leg(session.call_id, previous.call_id, kind=LegKind.SIP, role="caller", sip_call_id=previous.call_id)
    registry.set_pending_invite(previous.call_id, previous)
    ports = reserve_rtp_ports(hass)
    audio = acquire_leg_audio(hass, previous, ports.ports[0], reservation=ports)
    ports.release()
    await audio.start()
    driver = session.legs[previous.call_id].driver
    assert adopt_sip_media(driver, previous).current
    descriptor = {"audio_leg": audio, "local_rtp_port": audio.local_port,
        "invite": previous, "final_response_sent": True, "audio_rtp_source": audio.sender}
    registry.attach_media(previous.call_id, descriptor, provisional=True)
    try:
        yield SimpleNamespace(runtime=runtime, registry=registry, session=session,
            previous=previous, descriptor=descriptor, audio=audio)
    finally:
        await registry.shutdown()
        assert not registry.sessions
        assert not runtime.rtp_port_pool.snapshot().used_ports
        assert not runtime.media_streams.snapshot()


def with_video(invite, port):
    fmt = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", direction="sendrecv")
    return replace(invite, video_format=fmt, local_video_format=fmt, video_answer_format=fmt,
        remote_video_rtp_host="127.0.0.1", remote_video_rtp_port=port,
        remote_video_rtcp_host="127.0.0.1", remote_video_rtcp_port=port + 1,
        remote_sdp=invite.remote_sdp + (f"m=video {port} RTP/AVP 26\r\n"
            "a=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n").encode())


def identity(stream):
    return (stream, stream.lease, stream.local_port, stream.rtp_socket.fileno(),
        stream.rtcp_socket.fileno(), stream.rtp_transport, stream.rtcp_transport)


async def prepare(hass, lab, previous, accepted):
    result = await media_renegotiation.async_prepare_media_update(
        hass, "127.0.0.1", previous, accepted, "INVITE")
    assert result.status == 200
    assert prepared_media_is_current(result.validate)
    return result


@pytest.mark.parametrize("new_owner", ["application", "browser", "policy"])
async def test_pending_owner_changed_before_acceptance_keeps_successor_intact(hass, pending_media, new_owner):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    from custom_components.voip_stack.pbx.call.operations import OperationRevoked
    lab = pending_media
    accepted = _invite(payload=97, rate=16000, frame_ms=10, port=42000)
    result = await prepare(hass, lab, lab.previous, accepted)
    current, address = lab.audio.contract, identity(lab.audio.stream)
    media = None
    if new_owner == "application":
        media = bind_local_call_media(
            hass, invite=lab.previous, port=lab.audio, reservation=None,
            session_id=lab.previous.call_id, leg_id=lab.previous.call_id, on_complete=AsyncMock(),
        )
        await media.start()
        lab.registry.attach_relay(lab.session.call_id, media)
    elif new_owner == "browser":
        lab.registry.attach_media(lab.session.call_id, {"audio_leg": lab.audio,
            "local_rtp_port": lab.audio.local_port, "endpoint_id": "new-browser"})
    else:
        previous_control = lab.session.control
        lab.session.describe_owner("queue")
        assert lab.session.control is previous_control
        lab.session.install_application_control(SimpleNamespace(session=lab.session))
        assert lab.session.control is not previous_control
    try:
        assert not prepared_media_is_current(result.validate)
        if new_owner == "policy":
            with pytest.raises(OperationRevoked):
                await result.commit()
        else:
            with pytest.raises(RuntimeError, match="owner|changed"):
                await result.commit()
        assert lab.audio.contract is current and identity(lab.audio.stream) == address
        assert lab.registry.artifact_for(lab.session.call_id, "pending_invite") is lab.previous
    finally:
        await result.rollback()
        if media is not None:
            await media.stop()


async def test_pending_video_uses_one_real_stream_through_removal_and_resume(hass, pending_media):
    lab = pending_media
    peer = datagram()
    accepted = with_video(lab.previous, peer.getsockname()[1])
    result = await prepare(hass, lab, lab.previous, accepted)
    owner = lab.registry.get_leg_media(lab.session.call_id, accepted.call_id)
    stream = owner.video
    address = identity(stream)
    audio_address = identity(lab.audio.stream)
    used = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    assert stream.attachment is None and video_leg(stream).peer is None
    try:
        await result.commit()
        result.commit_accepted(accepted)
        hold = stream.attachment.owner
        assert isinstance(hold, VideoHoldConnection) and hold.current
        assert lab.descriptor["invite"] is accepted
        assert identity(stream) == address and identity(lab.audio.stream) == audio_address
        assert video_leg(stream).peer.recv_format == accepted.recv_video_format
        raw = rtp.build_packet(rtp.RtpPacket(26, 1, 9000, 0x10203040, b"held-video"))
        await asyncio.get_running_loop().sock_sendto(peer, raw, ("127.0.0.1", stream.local_port))
        async with asyncio.timeout(1):
            while hold.received != 1:
                await asyncio.sleep(0)
        removed = await prepare(hass, lab, accepted, lab.previous)
        await removed.commit()
        removed.commit_accepted(lab.previous)
        assert video_leg(stream).peer is None
        assert stream.attachment.owner is hold and hold.current
        assert identity(stream) == address and set(lab.runtime.rtp_port_pool.snapshot().used_ports) == used
        assert lab.descriptor["local_video_rtp_port"] == stream.local_port
        resumed = await prepare(hass, lab, lab.previous, accepted)
        await resumed.commit()
        resumed.commit_accepted(accepted)
        assert stream.attachment.owner is hold and video_leg(stream).peer is not None
        assert identity(stream) == address and identity(lab.audio.stream) == audio_address
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == used
    finally:
        peer.close()


@pytest.mark.parametrize("phase", ["prepared", "next_revision"])
@pytest.mark.parametrize("failure", ["lease", "rtp_socket", "rtcp_socket"])
async def test_pending_video_rejects_retired_binding_without_accepting_sdp(hass, pending_media, phase, failure):
    lab = pending_media
    accepted = with_video(lab.previous, 43000)
    result = await prepare(hass, lab, lab.previous, accepted)
    stream = lab.registry.get_leg_media(lab.session.call_id, accepted.call_id).video
    if phase == "next_revision":
        await result.commit()
        result.commit_accepted(accepted)
        old = accepted
        result = await prepare(hass, lab, old, replace(accepted, remote_video_rtp_port=43002))
    else:
        old = lab.previous
    audio = identity(lab.audio.stream)
    if failure == "lease":
        stream.lease.release()
    else:
        getattr(stream, failure).close()
    try:
        assert not prepared_media_is_current(result.validate)
        with pytest.raises(RuntimeError, match="leg|binding|descriptor|socket"):
            await result.commit()
        assert lab.registry.artifact_for(lab.session.call_id, "pending_invite") is old
        assert lab.descriptor["invite"] is old
        assert identity(lab.audio.stream) == audio
    finally:
        await result.rollback()


@pytest.mark.parametrize("video", [False, True])
async def test_complete_pending_contract_reaches_cached_application_with_actual_udp(hass, pending_media, video):
    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = pending_media
    loop = asyncio.get_running_loop()
    peer, control, video_peer = datagram(), datagram(), datagram()
    address, sender = identity(lab.audio.stream), lab.audio.sender
    stream_reader = reader = application = None
    try:
        accepted = replace(_invite(payload=97, rate=16000, frame_ms=10,
            port=peer.getsockname()[1], event_payload=127, event_rate=16000,
            event_values=frozenset({5})), remote_audio_rtcp_host="127.0.0.1",
            remote_audio_rtcp_port=control.getsockname()[1],
            audio_rtcp_allowed=True, audio_rtcp_min_interval=2.5)
        if video:
            accepted = with_video(accepted, video_peer.getsockname()[1])
        application = attach_automation_application(hass, lab.session, lab.previous,
            RosterEntry("automation:test", name="Automation", metadata={"automation_timeout": 30}), "127.0.0.1")
        assert application.answered and application.commit_receipt.current
        assert lab.session.control.application is application
        result = await prepare(hass, lab, lab.previous, accepted)
        await result.commit()
        result.commit_accepted(accepted)
        assert lab.descriptor["invite"] is accepted
        assert lab.registry.artifact_for(lab.session.call_id, "pending_invite") is accepted
        assert lab.audio.contract.dtmf_direction == accepted.dtmf_direction
        assert (lab.audio.contract.dtmf_payload_type, lab.audio.contract.dtmf_clock_rate,
            lab.audio.contract.dtmf_events) == (127, 16000, frozenset({5}))
        assert lab.audio.contract.audio_rtcp_min_interval == 2.5
        assert identity(lab.audio.stream) == address and lab.audio.sender is sender
        assert lab.registry.resource_for(lab.session.call_id, "relay") is None
        owner = lab.registry.get_leg_media(lab.session.call_id, accepted.call_id)
        video_address = identity(owner.video) if video else None
        assert application.invite is lab.previous
        await application.answer()
        media = application.media
        from custom_components.voip_stack.drivers.sip.sip_local_media import same_media_contract
        assert same_media_contract(media.invite, accepted)
        assert same_media_contract(application.invite, accepted)
        assert media.audio_leg is lab.audio and identity(lab.audio.stream) == address
        assert (media.rtcp.remote_host, media.rtcp.remote_port) == control.getsockname()
        if video:
            assert owner.video.attachment.owner is media.video_hold
            assert isinstance(media.video_hold, VideoHoldConnection)
            assert identity(owner.video) == video_address
        for _ in range(3):
            await media.tx_queue.put((struct.pack("<160h", *([1234] * 160)),
                lab.audio.encoder.input_format))
        packets = []
        async with asyncio.timeout(2):
            while len(packets) < 3:
                packet = rtp.parse_packet((await loop.sock_recvfrom(peer, 4096))[0])
                if any(packet.payload):
                    packets.append(packet)
        assert {packet.payload_type for packet in packets} == {97}
        assert {len(packet.payload) for packet in packets} == {320}
        assert [(b.timestamp-a.timestamp) & 0xFFFFFFFF for a,b in zip(packets, packets[1:])] == [160,160]
        stream_reader = media.input_pcm_stream()
        reader = asyncio.create_task(anext(stream_reader))
        await asyncio.sleep(0)
        for index in range(3):
            raw = rtp.build_packet(rtp.RtpPacket(97, index, index*160, 123,
                struct.pack("!160h", *([2345]*160))))
            await loop.sock_sendto(peer, raw, ("127.0.0.1", lab.audio.local_port))
        decoded = await asyncio.wait_for(reader, 1)
        assert any(value == 2345 for value in struct.unpack(f"<{len(decoded)//2}h", decoded))
        media.rtcp.send_report()
        report, _ = await asyncio.wait_for(loop.sock_recvfrom(control, 4096), 1)
        assert report[1] in {200,201}
    finally:
        if reader is not None and not reader.done():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if stream_reader is not None:
            await stream_reader.aclose()
        if application is not None and application.media is not None:
            await application.media.stop()
        for value in (peer, control, video_peer):
            value.close()
