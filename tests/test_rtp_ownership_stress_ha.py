"""Repeated real connection changes preserve permanent signaling-leg media.

Each cycle uses real RTP/RTCP sockets and the common bridge/application/pickup
transactions. SIP policy and remote dialogs are covered by the native peers.
"""

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace as replace
import secrets
import socket
import struct

import pytest

from custom_components.voip_stack.ha.media.media_ports import acquire_audio_leg
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
from custom_components.voip_stack.ha.media.media_ports import attach_leg_media, reserve_rtp_ports
from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_video
from custom_components.voip_stack.drivers.sip.bridge_contract import invite_video_rtp_peer
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


def _peer_socket():
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    return peer


def _invite(call_id, peer, *, video=False):
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    held = sdp.RtpVideoFormat(103, encoding="H264", packetization_mode=1, direction="inactive") if video else None
    port = peer.getsockname()[1]
    return SipInvite(source_host="127.0.0.1", source_port=5060,
        request_uri=sip.SipUri("701", "127.0.0.1", 5060),
        caller_uri=sip.SipUri("source", "127.0.0.1", 5060), target="701", caller="Source",
        call_id=call_id, cseq="1 INVITE",
        remote_sdp=sdp.build_answer_directional("127.0.0.1", "127.0.0.1", port, fmt, fmt,
            recv_formats=(fmt,), send_formats=(fmt,), video_port=port if video else 0,
            video_format=held, video_direction="inactive").encode(),
        send_format=fmt, recv_format=fmt, recv_formats=(fmt,), send_formats=(fmt,),
        remote_rtp_host="127.0.0.1", remote_rtp_port=port,
        video_format=held, local_video_format=held, video_answer_format=held,
        remote_video_rtp_host="127.0.0.1" if video else "", remote_video_rtp_port=port if video else 0,
        remote_video_rtcp_host="127.0.0.1" if video else "", remote_video_rtcp_port=port + 1 if video else 0,
        remote_video_payload_types=(103,) if video else ())


async def _new_audio_relay(lab, call_id, wire_ids, peers, owners):
    allocation = reserve_rtp_ports(lab.hass)
    try:
        allocation.bind_audio_sockets()
        legs = []
        for wire_id, peer, port in zip(wire_ids, peers, allocation.ports, strict=True):
            lab.calls.observe_leg(call_id, wire_id, kind=LegKind.SIP, role="caller", state="in_call")
            audio = acquire_audio_leg(lab.hass, _invite(wire_id, peer), port, reservation=allocation)
            attach_leg_media(lab.hass, call_id, wire_id, "audio", audio)
            legs.append(audio)
        relay = SipRtpRelay(left_media=legs[0], right_media=legs[1])
        owners.append(relay)
        await relay.start()
        return relay
    finally:
        allocation.release()


async def _exchange(relay, sender, receiver, side, sequence, sample, source_ssrc):
    payload = struct.pack("!320h", *([sample] * 320))
    packet = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, source_ssrc, payload))
    loop = asyncio.get_running_loop()
    await loop.sock_sendto(sender, packet, ("127.0.0.1", getattr(relay, f"{side}_port")))
    opposite = "right" if side == "left" else "left"
    async with asyncio.timeout(2):
        while True:
            raw, address = await loop.sock_recvfrom(receiver, 4096)
            if is_stun_message(raw):
                continue
            received = rtp.parse_packet(raw)
            if received.payload == payload:
                assert address[1] == getattr(relay, f"{opposite}_port")
                return


def _assert_bound(ports):
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            with pytest.raises(OSError):
                probe.bind(("0.0.0.0", port))


async def test_application_first_rtp_uses_permanent_clock_with_native_eager_tasks(lab):
    """The leg sender exists before HA can run the new PCM consumer."""
    peer = _peer_socket()
    allocation = reserve_rtp_ports(lab.hass)
    call_id = "eager-connection-clock"
    lab.calls.upsert(call_id, owner='browser_phone', state="in_call")
    lab.calls.observe_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="in_call")
    contract = _invite(call_id, peer)
    sender = rtp.AudioRtpSenderState(501, 123456, 0x12345678, 16000)
    audio = acquire_audio_leg(lab.hass, contract, allocation.ports[0], reservation=allocation, sender=sender)
    attach_leg_media(lab.hass, call_id, call_id, "audio", audio)
    media = bind_local_call_media(
        lab.hass, invite=contract, port=audio, reservation=allocation,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=lambda _reason: None,
    )
    try:
        await media.start()
        async with asyncio.timeout(2):
            first = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(peer, 4096))
        assert (first.sequence, first.timestamp, first.ssrc) == (501, 123456, 0x12345678)
        await media.stop()
        assert not audio.transport.is_closing()
    finally:
        await media.stop()
        await lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_done"))
        peer.close()


@pytest.mark.timeout(90)
async def test_105_transfer_park_pickup_video_connection_cycles_preserve_live_leases(lab):
    runtime = lab.runtime
    runtime.transport_config["rtp_port"] = 20000 + 2 * secrets.randbelow(2000)
    baseline_owner = reserve_rtp_ports(lab.hass)
    baseline_owner.bind_audio_sockets()
    baseline = set(runtime.rtp_port_pool.snapshot().used_ports)
    baseline_fds = tuple(sock.fileno() for sock in baseline_owner._audio_sockets)
    peers = [_peer_socket() for _ in range(3)]
    owners = []
    call_id = ""
    completed = 0
    try:
        for cycle in range(105):
            call_id = f"ownership-stress-{cycle}"
            lab.calls.upsert(call_id, owner='browser_phone', state="in_call")
            source_id, first_target, second_source, final_target = call_id, call_id + "-b", call_id + "-c", call_id + "-d"
            first = await _new_audio_relay(lab, call_id, (source_id, first_target), peers[:2], owners)
            second = await _new_audio_relay(lab, call_id, (second_source, final_target), peers[1:], owners)
            all_audio_ports = {first.left_port, first.right_port, second.left_port, second.right_port}
            assert runtime.rtp_port_pool.snapshot().used_ports == baseline | all_audio_ports
            source = first.left_media
            identity = (source.transport, source.stream.rtcp_transport, source.receiver, source.encoder,
                        source.sender, source.stream.rtp_socket.fileno())
            combined = SipRtpRelay(left_media=source, right_media=second.right_media)
            owners.append(combined)
            await combined.start()
            await first.stop()
            await second.stop()
            # Retired routes own no ports; the abandoned signaling legs still do.
            assert runtime.rtp_port_pool.snapshot().used_ports == baseline | all_audio_ports
            await lab.calls.close_leg(call_id, first_target, reason="transfer_complete")
            await lab.calls.close_leg(call_id, second_source, reason="transfer_complete")
            assert runtime.rtp_port_pool.snapshot().used_ports == baseline | {combined.left_port, combined.right_port}
            _assert_bound((combined.left_port, combined.right_port))
            await _exchange(combined, peers[0], peers[2], "left", 1, 1500 + cycle, 10000 + cycle)
            await _exchange(combined, peers[2], peers[0], "right", 1, -2000 - cycle, 20000 + cycle)

            contract = _invite(call_id, peers[0], video=True)
            destination = _invite(final_target, peers[2], video=True)
            video_stream = acquire_leg_video(lab.hass, call_id, source_id)
            video_target = acquire_leg_video(lab.hass, call_id, final_target)
            video = SipVideoRtpRelay(left=invite_video_rtp_peer(contract), right=invite_video_rtp_peer(destination),
                left_stream=video_stream, right_stream=video_target)
            owners.append(video)
            await video.start()
            combined.video_relay = video
            video_identity = (video_stream.rtp_transport, video_stream.rtcp_transport,
                              video_stream.rtp_socket.fileno(), video_stream.rtcp_socket.fileno())
            async def complete(_reason):
                raise AssertionError("A connection change must retain its signaling leg")
            driver = lab.calls.get_session(call_id).legs[source_id].driver
            driver.bind_incoming_contract(contract)
            prepared = await driver.prepare_application(complete)
            try:
                parked = prepared.commit()
            except BaseException:
                await prepared.rollback()
                raise
            assert parked.audio_leg is source
            owners.append(parked)
            await combined.stop()
            assert parked.video_hold.current and not video_stream.rtp_transport.is_closing()
            await lab.calls.close_leg(call_id, final_target, reason="parked_destination_ended")
            assert runtime.rtp_port_pool.snapshot().used_ports == baseline | {source.local_port, video_stream.local_port}

            pickup_id = call_id + "-pickup"
            lab.calls.observe_leg(call_id, pickup_id, kind=LegKind.SIP, role="callee", state="in_call")
            pickup = await PreparedMediaConnection.prepare(parked, _invite(pickup_id, peers[2], video=True))
            resumed = pickup.commit()
            owners.append(resumed)
            await pickup.retire_previous()
            assert resumed.left_media is source and resumed.connected
            assert identity == (source.transport, source.stream.rtcp_transport, source.receiver, source.encoder,
                                source.sender, source.stream.rtp_socket.fileno())
            assert video_identity == (video_stream.rtp_transport, video_stream.rtcp_transport,
                                      video_stream.rtp_socket.fileno(), video_stream.rtcp_socket.fileno())
            assert resumed.video_relay.left_stream is video_stream
            expected_live = baseline | {source.local_port, video_stream.local_port,
                resumed.right_port, resumed.video_relay.right_stream.local_port}
            assert runtime.rtp_port_pool.snapshot().used_ports == expected_live
            _assert_bound([port + offset for port in expected_live for offset in (0, 1)])
            await _exchange(resumed, peers[0], peers[2], "left", 2, 1700 + cycle, 10000 + cycle)
            await _exchange(resumed, peers[2], peers[0], "right", 2, -2200 - cycle, 20000 + cycle)
            await resumed.stop()
            await resumed.stop()
            assert runtime.rtp_port_pool.snapshot().used_ports == expected_live
            await lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_cycle_complete"))
            assert runtime.rtp_port_pool.snapshot().used_ports == baseline
            assert source.stream.rtp_socket.fileno() < 0 and video_stream.rtp_socket.fileno() < 0
            assert tuple(sock.fileno() for sock in baseline_owner._audio_sockets) == baseline_fds
            _assert_bound(baseline)
            completed += 1
            owners.clear()
        assert completed == 105
    finally:
        for owner in reversed(owners):
            await owner.stop()
        if call_id in lab.calls.sessions:
            await lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        baseline_owner.release()
        for peer in peers:
            peer.close()
    assert not runtime.rtp_port_pool.snapshot().used_ports
