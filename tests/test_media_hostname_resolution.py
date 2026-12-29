"""Remote SDP names use one numeric destination before media publication."""

import asyncio
from dataclasses import dataclass, replace
import socket
from unittest.mock import patch

import pytest

from tests.voip_phase1_support import audio_format, rtp, sdp, sip, sip_client, sip_listener, sip_rtp_bridge
from custom_components.voip_stack.drivers.sip import bridge_contract
from custom_components.voip_stack.drivers.sip.media_address import (
    MediaAddressError, async_normalize_media_contract,
)
from .permanent_media_support import close_relay, make_audio_leg


@dataclass(frozen=True)
class AddressContract:
    remote_rtp_host: str = "localhost"
    remote_rtp_port: int = 40000
    remote_audio_rtcp_host: str = "localhost"
    remote_video_rtp_host: str = "localhost"
    remote_video_rtp_port: int = 40002
    remote_video_rtcp_host: str = "localhost"
    remote_sdp: bytes = b"c=IN IP4 localhost\r\n"
    call_id: str = "unchanged-public-identity"


async def test_real_dns_snapshot_deduplicates_one_preparation_and_preserves_raw_sdp():
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    calls = []

    async def observed(host, port, **kwargs):
        calls.append((host, kwargs))
        return await original(host, port, **kwargs)

    candidate = AddressContract()
    with patch.object(loop, "getaddrinfo", side_effect=observed):
        normalized = await async_normalize_media_contract(candidate)
        next_generation = await async_normalize_media_contract(candidate)
    assert [item[0] for item in calls] == ["localhost", "localhost"]
    assert all(item[1]["family"] == socket.AF_INET for item in calls)
    assert normalized.remote_rtp_host == normalized.remote_audio_rtcp_host == "127.0.0.1"
    assert normalized.remote_video_rtp_host == normalized.remote_video_rtcp_host == "127.0.0.1"
    assert normalized == next_generation
    assert candidate.remote_rtp_host == "localhost"
    assert normalized.remote_sdp is candidate.remote_sdp
    assert normalized.call_id == candidate.call_id


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0", "::", "2001:db8::1"])
async def test_literals_and_hold_addresses_keep_existing_behavior_without_dns(host):
    candidate = AddressContract(host, 40000, host, host, 40002, host)
    with patch.object(asyncio.get_running_loop(), "getaddrinfo") as resolver:
        assert await async_normalize_media_contract(candidate) is candidate
    resolver.assert_not_called()


async def test_one_compatible_dns_answer_is_selected_without_authorizing_other_answers():
    answers = [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (host, 0))
               for host in ("192.0.2.11", "192.0.2.12")]
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=answers):
        normalized = await async_normalize_media_contract(AddressContract())
    assert normalized.remote_rtp_host == "192.0.2.11"
    assert normalized.remote_video_rtcp_host == "192.0.2.11"
    peer = sip_rtp_bridge.RtpPeer(normalized.remote_rtp_host, 40000, 8,
                                  audio_format.AudioFormat(8000), signaling_host="192.0.2.2")
    assert peer.accepts_source_host("192.0.2.11")
    assert peer.accepts_source_host("192.0.2.2")
    assert not peer.accepts_source_host("192.0.2.12")
    assert not peer.accepts_source_host("192.0.2.99")


async def test_dns_case_variants_share_a_snapshot_without_merging_absolute_names():
    candidate = AddressContract("Media.EXAMPLE", 40000, "media.example",
                                "media.example.", 40002, "MEDIA.EXAMPLE.")
    answers = [[(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (host, 0))]
               for host in ("192.0.2.11", "192.0.2.12")]
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=answers) as resolver:
        normalized = await async_normalize_media_contract(candidate)
    assert [call.args[0] for call in resolver.call_args_list] == ["Media.EXAMPLE", "media.example."]
    assert normalized.remote_rtp_host == normalized.remote_audio_rtcp_host == "192.0.2.11"
    assert normalized.remote_video_rtp_host == normalized.remote_video_rtcp_host == "192.0.2.12"
    assert candidate.remote_rtp_host == "Media.EXAMPLE"
    assert candidate.remote_video_rtp_host == "media.example."
    assert normalized.remote_sdp is candidate.remote_sdp


async def test_failed_preparation_does_not_mutate_previous_generation():
    previous = AddressContract("127.0.0.1", 40000, "", "", 0, "")
    candidate = replace(previous, remote_rtp_host="voip-stack-f4-test.invalid")
    with pytest.raises(MediaAddressError):
        await async_normalize_media_contract(candidate)
    assert previous.remote_rtp_host == "127.0.0.1"
    assert candidate.remote_rtp_host == "voip-stack-f4-test.invalid"


async def test_invalid_dns_label_uses_the_same_resolution_failure_contract():
    candidate = replace(AddressContract(), remote_rtp_host="a" * 64 + ".invalid")
    with pytest.raises(MediaAddressError):
        await async_normalize_media_contract(candidate)


async def test_cancelled_dns_preparation_cannot_publish_a_partial_snapshot():
    entered = asyncio.Event()

    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    candidate = AddressContract()
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=stalled):
        task = asyncio.create_task(async_normalize_media_contract(candidate))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert candidate.remote_rtp_host == "localhost"
    assert candidate.remote_video_rtcp_host == "localhost"


async def test_dns_timeout_has_no_partial_result():
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()
    candidate = AddressContract()
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=stalled):
        with pytest.raises(MediaAddressError):
            await async_normalize_media_contract(candidate, timeout=0.01)
    assert candidate.remote_rtp_host == candidate.remote_video_rtcp_host == "localhost"


class SipRecorder:
    def __init__(self):
        self.sent = []

    def sendto(self, data, address):
        self.sent.append(sip.parse_message(data))

    def close(self):
        pass


def client_answer(client, body):
    return sip.parse_message(sip.build_response(200, "OK", [
        ("Via", "SIP/2.0/UDP 127.0.0.1:5060;branch=z9hG4bK-address"),
        ("From", "<sip:HA@127.0.0.1>;tag=local"),
        ("To", "<sip:peer@127.0.0.2>;tag=remote"),
        ("Contact", "<sip:peer@127.0.0.2:5060>"),
        ("Call-ID", client.dialog_ids.call_id), ("CSeq", "1 INVITE"),
        ("Content-Type", "application/sdp")], body))


@pytest.mark.parametrize("advertised", ["localhost", "voip-stack-f4-test.invalid"])
async def test_uac_answer_is_normalized_before_publication_or_acknowledged_and_terminated(advertised):
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
        local_sip_port=5060, local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)])
    recorder = SipRecorder()
    client.transport = recorder
    client._invite_cseq = 1
    body = offer(advertised, 41000)
    response = client_answer(client, body)
    try:
        result = await client._commit_200_ok(response, "peer", "127.0.0.2", 5060,
            "sip:peer@127.0.0.2:5060", "sip:HA@127.0.0.1:5060", "sip:peer@127.0.0.2:5060")
        await asyncio.sleep(0)
        if advertised.endswith(".invalid"):
            assert not result
            assert client.dialog is None
            assert [message.method for message in recorder.sent] == ["ACK", "BYE"]
        else:
            assert result
            assert client.dialog.remote_rtp_host == "127.0.0.1"
            assert [message.method for message in recorder.sent] == ["ACK"]
        assert response.body == body
    finally:
        # The recorder does not implement a remote SIP transaction owner.
        # Retire the software-only established DTO before joining its tasks.
        client.dialog = None
        await client.close()


async def test_provisional_dns_completion_does_not_publish_after_owner_closes():
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
        local_sip_port=5060, local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)])
    client.transport = SipRecorder()
    entered, release = asyncio.Event(), asyncio.Event()
    original = asyncio.get_running_loop().getaddrinfo

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    response = client_answer(client, offer("localhost", 41000))
    try:
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=delayed):
            task = asyncio.create_task(client._commit_200_ok(response, "peer", "127.0.0.2", 5060,
                "sip:peer@127.0.0.2:5060", "sip:HA@127.0.0.1:5060", "sip:peer@127.0.0.2:5060",
                provisional=True))
            await entered.wait()
            client._closing = True
            release.set()
            assert not await task
        assert client.dialog is None
        assert not client.early_dialogs
        assert not client.transport.sent
    finally:
        await client.close()


async def test_cancelled_2xx_dns_is_acknowledged_and_terminated_without_publication():
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
        local_sip_port=5060, local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)])
    recorder = SipRecorder()
    client.transport = recorder
    entered = asyncio.Event()

    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    try:
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=stalled):
            task = asyncio.create_task(client._commit_200_ok(client_answer(client, offer("localhost", 41000)),
                "peer", "127.0.0.2", 5060, "sip:peer@127.0.0.2:5060",
                "sip:HA@127.0.0.1:5060", "sip:peer@127.0.0.2:5060"))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0)
        assert client.dialog is None
        assert [message.method for message in recorder.sent] == ["ACK", "BYE"]
    finally:
        await client.close()


@pytest.mark.parametrize("advertised", ["localhost", "voip-stack-f4-test.invalid"])
async def test_remote_update_resolves_before_media_callback_and_preserves_failed_generation(advertised):
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
        local_sip_port=5060, local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)])
    client.transport = SipRecorder()
    client._invite_cseq = 1
    callbacks = []

    async def prepare(previous, updated, method):
        assert previous is current
        assert updated.remote_rtp_host == "127.0.0.1"
        callbacks.append("prepare")
        async def commit():
            callbacks.append("commit")
        return sip_client.PreparedDialogMediaUpdate(commit=commit)

    try:
        assert await client._commit_200_ok(client_answer(client, offer("127.0.0.2", 41000)),
            "peer", "127.0.0.2", 5060, "sip:peer@127.0.0.2:5060",
            "sip:HA@127.0.0.1:5060", "sip:peer@127.0.0.2:5060")
        current = client.dialog
        client.on_media_update = prepare
        body = offer(advertised, 42000)
        request = sip.parse_message(sip.build_request("UPDATE", current.local_uri, [
            ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-update"),
            ("From", f"<{current.remote_uri}>;tag=remote"),
            ("To", f"<{current.local_uri}>;tag={client.dialog_ids.local_tag}"),
            ("Contact", "<sip:peer@127.0.0.2:5060>"),
            ("Call-ID", current.call_id), ("CSeq", "2 UPDATE"),
            ("Content-Type", "application/sdp")], body))
        assert await client._handle_dialog_media_request(request, "127.0.0.2", 5060) is None
        response = client.transport.sent[-1]
        if advertised.endswith(".invalid"):
            assert response.status_code == 488
            assert client.dialog is current
            assert not callbacks
        else:
            assert response.status_code == 200
            assert client.dialog is not current
            assert client.dialog.remote_rtp_host == "127.0.0.1"
            assert client.dialog.remote_rtp_port == 42000
            assert callbacks == ["prepare", "commit"]
        assert current.remote_rtp_host == "127.0.0.2"
        assert request.body == body
    finally:
        client.dialog = None
        await client.close()


def udp(host="127.0.0.1"):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, 0))
    sock.setblocking(False)
    return sock


def offer(host, port):
    return (f"v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=FQDN media\r\n"
            f"c=IN IP4 {host}\r\nt=0 0\r\nm=audio {port} RTP/AVP 8\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()


@pytest.mark.parametrize("routing", ["direct", "outbound-proxy", "registered-flow"])
async def test_hostname_uac_accepts_symmetric_rtp_from_selected_signaling_peer_only(routing):
    """A logical SIP name cannot replace its selected flow address in RTP admission."""
    loop = asyncio.get_running_loop()
    source, destination, bound_left, bound_right = (udp() for _ in range(4))
    stranger = udp("127.0.0.3")
    failures = []

    class Peer(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            try:
                request = sip.parse_message(raw)
                if request.is_response or request.method == "ACK":
                    return
                body = offer("127.0.0.2", source.getsockname()[1]) if request.method == "INVITE" else b""
                self.transport.sendto(sip.build_uas_response(request, 200, "OK", to_tag="symmetric",
                    contact_uri=f"sip:peer@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}",
                    body=body), address)
            except BaseException as error:
                failures.append(error)

    signaling, _ = await loop.create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
    signal_port = signaling.get_extra_info("sockname")[1]
    nominal_host = "192.0.2.71" if routing == "outbound-proxy" else "localhost"
    wire = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="HA",
        local_sip_port=0, local_rtp_port=bound_right.getsockname()[1],
        outbound_proxy=f"sip:localhost:{signal_port}" if routing == "outbound-proxy" else "",
        supported_send_rtp_formats=(wire,), supported_recv_rtp_formats=(wire,),
        supported_formats=[audio_format.AudioFormat(8000, frame_ms=20)])
    relay = None
    trunk = None
    try:
        if routing == "registered-flow":
            from .voip_phase1_support import sip_trunk, _load_intercom_module
            trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(
                enabled=True, transport="udp", server="127.0.0.1", port=signal_port,
                domain="fixture.test", username="line", auth_username="", password="",
                expires=300, options_interval=30), local_ip="127.0.0.1", local_sip_port=5060)
            await trunk._connect_udp()
            trunk._ensure_receive_task()
            assert await trunk.register(timeout=1) == "registered"
            assert _load_intercom_module("drivers.sip.trunk_signaling").reuse_registered_trunk_flow(trunk, client)
        assert await client.invite(target="peer", remote_host=nominal_host, remote_sip_port=signal_port,
            request_uri=f"sip:peer@{nominal_host}:{signal_port}", timeout=1) == "in_call"
        # Registered flow borrowing already pins its network target; the
        # logical To/Request-URI remains independent in all three routes.
        assert client.dialog.remote_host == ("127.0.0.1" if trunk is not None else nominal_host)
        assert sip.parse_sip_uri(client.dialog.remote_uri).host == nominal_host
        assert client.dialog.remote_rtp_host == "127.0.0.2"
        assert client._resolved_signaling_target == ("127.0.0.1", signal_port)
        peer = bridge_contract.dialog_rtp_peer(client.dialog)
        assert not peer.accepts_source_host("192.0.2.71")
        video_contract = replace(client.dialog, video_format=sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", clock_rate=90000),
            remote_video_rtp_host="127.0.0.2", remote_video_rtp_port=40002)
        video_peer = bridge_contract.dialog_video_rtp_peer(video_contract)
        assert video_peer.accepts_rtp_source_host("127.0.0.1")
        assert video_peer.accepts_rtcp_source_host("127.0.0.1")
        assert not video_peer.accepts_rtp_source_host("192.0.2.71")
        assert not video_peer.accepts_rtcp_source_host("127.0.0.3")
        fmt = client.dialog.recv_format
        relay = sip_rtp_bridge.SipRtpRelay(
            left_media=make_audio_leg(sip_rtp_bridge.RtpPeer("127.0.0.1", destination.getsockname()[1],
                fmt.payload_type, fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), rtp_socket=bound_left),
            right_media=make_audio_leg(peer, rtp_socket=bound_right))
        await relay.start()
        packet = rtp.build_packet(rtp.RtpPacket(8, 100, 16000, 0x12345678, bytes([0x55]) * 160))
        await loop.sock_sendto(source, packet, ("127.0.0.1", relay.right_port))
        async with asyncio.timeout(1):
            forwarded, _ = await loop.sock_recvfrom(destination, 4096)
        assert rtp.parse_packet(forwarded).payload == bytes([0x55]) * 160
        assert relay.right_rx_packets == 1 and relay.dropped == 0
        await loop.sock_sendto(stranger, packet, ("127.0.0.1", relay.right_port))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await loop.sock_recvfrom(destination, 4096)
        assert relay.right_rx_packets == 1 and relay.right_media.counters["drop_addr"] == 1
        assert not failures
    finally:
        if relay is not None:
            await close_relay(relay)
        await client.close()
        if trunk is not None:
            assert trunk.transport is not None and not trunk.transport.is_closing()
            trunk.registered = False
            await trunk.stop()
        signaling.close()
        for sock in (source, destination, bound_left, bound_right, stranger):
            sock.close()


@pytest.mark.parametrize(("advertised", "preferred_ms", "peer_packet_ms"), [
    # Eight 20 ms packets also fill ten 16 ms packets when the other leg repacketizes.
    pytest.param("127.0.0.1", 16, (20,) * 8, id="127.0.0.1"),
    pytest.param("localhost", 16, (20,) * 8, id="localhost"),
    pytest.param("voip-stack-f4-test.invalid", 16, (), id="voip-stack-f4-test.invalid"),
    pytest.param("127.0.0.1", 20, (20, 40, 20, 40, 20), id="direct-20-and-40ms"),
    pytest.param("localhost", 20, (20, 40, 20, 40, 20), id="hostname-20-and-40ms"),
])
async def test_sip_udp_boundary_publishes_numeric_media_and_rejects_unknown_source(
    advertised, preferred_ms, peer_packet_ms,
):
    """Use real SIP ingress, real DNS and independent UDP send/receive oracles."""
    loop = asyncio.get_running_loop()
    source, destination, bound_left, bound_right, signal_bound = (udp() for _ in range(5))
    signaling, stranger = udp("127.0.0.2"), udp("127.0.0.3")
    local_port, remote_port = bound_left.getsockname()[1], bound_right.getsockname()[1]
    signal_port = signal_bound.getsockname()[1]
    body = offer(advertised, source.getsockname()[1])
    accepted = []
    relay = None

    async def on_invite(invite):
        nonlocal relay
        accepted.append(invite)
        assert invite.remote_rtp_host == "127.0.0.1"
        assert invite.remote_sdp == body
        fmt = invite.recv_format
        relay = sip_rtp_bridge.SipRtpRelay(
            left_media=make_audio_leg(bridge_contract.invite_rtp_peer(invite), rtp_socket=bound_left),
            right_media=make_audio_leg(sip_rtp_bridge.RtpPeer("127.0.0.1", destination.getsockname()[1],
                fmt.payload_type, fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), rtp_socket=bound_right),
        )
        await relay.start()
        answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", local_port,
            invite.send_format, invite.recv_format, remote_sdp=body)
        return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

    owner = sip_listener.SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=signal_port,
        local_rtp_port=local_port, supported_formats=[audio_format.AudioFormat(8000, frame_ms=preferred_ms)],
        on_invite=on_invite)
    transport, _ = await loop.create_datagram_endpoint(lambda: owner, sock=signal_bound)
    peer_port = signaling.getsockname()[1]
    headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:{peer_port};branch=z9hG4bK-fqdn;rport"),
        ("From", "<sip:caller@127.0.0.2>;tag=caller"), ("To", "<sip:desk@127.0.0.1>"),
        ("Call-ID", "fqdn-media-wire"), ("CSeq", "1 INVITE"),
        ("Contact", f"<sip:caller@127.0.0.2:{peer_port}>"), ("Content-Type", "application/sdp")]
    request = sip.build_request("INVITE", f"sip:desk@127.0.0.1:{signal_port}", headers, body)
    try:
        await loop.sock_sendto(signaling, request, ("127.0.0.1", signal_port))
        async with asyncio.timeout(3):
            while True:
                raw, _ = await loop.sock_recvfrom(signaling, 65536)
                response = sip.parse_message(raw)
                if response.status_code >= 200:
                    break
        failed = advertised.endswith(".invalid")
        assert response.status_code == (488 if failed else 200)
        assert bool(accepted) is not failed
        if failed:
            assert not owner.active_dialogs
            assert not owner.pending_invites
            return
        ack_headers = [(name, response.header(name)) for name in ("Via", "From", "To", "Call-ID")]
        ack_headers.append(("CSeq", "1 ACK"))
        await loop.sock_sendto(signaling, sip.build_request("ACK", f"sip:desk@127.0.0.1:{signal_port}", ack_headers),
                               ("127.0.0.1", signal_port))
        caller_rx_samples = int(sdp.parse_sdp(body)["ptime"] * 8)
        answer_audio = sdp.parse_sdp(response.body)
        assert caller_rx_samples == 160 and answer_audio["ptime"] == preferred_ms
        assert not answer_audio["maxptime"] or answer_audio["maxptime"] >= max(peer_packet_ms)

        def packet(sequence, timestamp, payload):
            return rtp.build_packet(rtp.RtpPacket(8, sequence, timestamp, 0x12345678, payload))
        # Send toward the advertised media before any inbound packet can latch
        # its numeric source. This independently exercises the TX destination.
        await loop.sock_sendto(destination, packet(1, 0, bytes([0x55]) * caller_rx_samples),
            ("127.0.0.1", remote_port))
        async with asyncio.timeout(1):
            data, _ = await loop.sock_recvfrom(source, 4096)
        assert rtp.parse_packet(data).payload == bytes([0x55]) * caller_rx_samples
        # A peer may send a different packet duration within the accepted envelope.
        payloads = [bytes([0x55 + index]) * (packet_ms * 8) for index, packet_ms in enumerate(peer_packet_ms)]
        timestamp = 0
        for sequence, payload in enumerate(payloads, 1):
            await loop.sock_sendto(source, packet(sequence, timestamp, payload), ("127.0.0.1", local_port))
            timestamp += len(payload)
        expected = b"".join(payloads)
        received = bytearray()
        async with asyncio.timeout(1):
            while len(received) < len(expected):
                data, _ = await loop.sock_recvfrom(destination, 4096)
                received.extend(rtp.parse_packet(data).payload)
        assert bytes(received) == expected
        for sequence, payload in enumerate(payloads[:5], len(payloads) + 1):
            await loop.sock_sendto(stranger, packet(sequence, timestamp, payload), ("127.0.0.1", local_port))
            timestamp += len(payload)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await loop.sock_recvfrom(destination, 4096)
        assert relay.left_rx_packets == len(peer_packet_ms)
        assert relay.left_media.counters["drop_addr"] == 5
        assert relay.right_rx_packets == 1
        assert relay.left_media.counters["drop_payload_size"] == relay.right_media.counters["drop_payload_size"] == 0
        assert owner.active_dialogs["fqdn-media-wire"].invite.remote_rtp_host == "127.0.0.1"
        bye_headers = [(name, value) for name, value in ack_headers if name != "CSeq"]
        bye_headers.append(("CSeq", "2 BYE"))
        await loop.sock_sendto(signaling, sip.build_request("BYE", f"sip:desk@127.0.0.1:{signal_port}", bye_headers),
                               ("127.0.0.1", signal_port))
        async with asyncio.timeout(1):
            while True:
                raw, _ = await loop.sock_recvfrom(signaling, 65536)
                response = sip.parse_message(raw)
                if response.header("CSeq") == "2 BYE":
                    assert response.status_code == 200
                    break
        assert not owner.active_dialogs
        assert not owner.pending_invites
    finally:
        if relay is not None:
            await close_relay(relay)
        transport.close()
        await owner.wait_closed()
        for sock in (source, destination, bound_left, bound_right, signaling, stranger):
            sock.close()
        assert not owner._request_tasks
        assert not owner._maintenance_tasks


@pytest.mark.parametrize("negotiation", ["local-reinvite", "delayed-ack"])
async def test_uas_cancelled_dns_after_wire_ack_terminates_the_accepted_dialog(negotiation):
    """An ACKed answer cannot leave the previous media generation active."""
    loop = asyncio.get_running_loop()
    bound, peer = udp(), udp("127.0.0.2")
    local_port, peer_port = bound.getsockname()[1], peer.getsockname()[1]
    call_id = "fqdn-cancel-after-ack"
    terminated = []

    async def on_invite(invite):
        answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", 40000,
            invite.send_format, invite.recv_format, remote_sdp=invite.remote_sdp)
        return sip_listener.SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

    async def on_terminated(ended_call, reason):
        terminated.append((ended_call, reason))

    owner = sip_listener.SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=local_port,
        local_rtp_port=40000, supported_formats=[audio_format.AudioFormat(8000)],
        on_invite=on_invite, on_terminated=on_terminated)
    transport, _ = await loop.create_datagram_endpoint(lambda: owner, sock=bound)

    async def receive(predicate):
        async with asyncio.timeout(2):
            while True:
                data, _ = await loop.sock_recvfrom(peer, 65536)
                message = sip.parse_message(data)
                if predicate(message):
                    return message

    def response(request, *, body=b""):
        headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
        headers.append(("Contact", f"<sip:peer@127.0.0.2:{peer_port}>"))
        if body:
            headers.append(("Content-Type", "application/sdp"))
        return sip.build_response(200, "OK", headers, body)

    local_offer = bye_reader = None
    entered, release = asyncio.Event(), asyncio.Event()
    real_getaddrinfo = loop.getaddrinfo
    resolving_tasks = []

    async def delayed(host, *args, **kwargs):
        if host == "localhost":
            resolving_tasks.append(asyncio.current_task())
            entered.set()
            await release.wait()
        return await real_getaddrinfo(host, *args, **kwargs)

    try:
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:{peer_port};branch=z9hG4bK-cancel-dns;rport"),
            ("From", "<sip:peer@127.0.0.2>;tag=peer"), ("To", "<sip:desk@127.0.0.1>"),
            ("Call-ID", call_id), ("CSeq", "1 INVITE"),
            ("Contact", f"<sip:peer@127.0.0.2:{peer_port}>"), ("Content-Type", "application/sdp")]
        await loop.sock_sendto(peer, sip.build_request("INVITE", f"sip:desk@127.0.0.1:{local_port}",
            headers, offer("127.0.0.1", 41000)), ("127.0.0.1", local_port))
        accepted = await receive(lambda message: message.status_code == 200)
        ack_headers = [(name, accepted.header(name)) for name in ("Via", "From", "To", "Call-ID")]
        ack_headers.append(("CSeq", "1 ACK"))
        await loop.sock_sendto(peer, sip.build_request("ACK", f"sip:desk@127.0.0.1:{local_port}", ack_headers),
                               ("127.0.0.1", local_port))
        current = owner.active_dialogs[call_id]
        previous = current.invite
        with patch.object(loop, "getaddrinfo", side_effect=delayed):
            if negotiation == "local-reinvite":
                local_offer = asyncio.create_task(owner.async_prepare_video_reinvite(call_id,
                    local_video_rtp_port=0, video_formats=(), session_refresh=True, timeout=2))
                request = await receive(lambda message: message.method == "INVITE")
                await loop.sock_sendto(peer, response(request, body=offer("localhost", 42000)),
                                       ("127.0.0.1", local_port))
                ack = await receive(lambda message: message.method == "ACK")
                assert sip.parse_cseq(ack.header("CSeq")).number == sip.parse_cseq(request.header("CSeq")).number
            else:
                reinvite_headers = [(name, value) for name, value in ack_headers if name != "CSeq"]
                reinvite_headers.extend([("CSeq", "2 INVITE"),
                    ("Contact", f"<sip:peer@127.0.0.2:{peer_port}>")])
                await loop.sock_sendto(peer, sip.build_request("INVITE", f"sip:desk@127.0.0.1:{local_port}",
                    reinvite_headers), ("127.0.0.1", local_port))
                accepted_offer = await receive(lambda message: message.status_code == 200
                                                and message.header("CSeq") == "2 INVITE")
                answer_headers = [(name, accepted_offer.header(name)) for name in ("Via", "From", "To", "Call-ID")]
                answer_headers.extend([("CSeq", "2 ACK"), ("Content-Type", "application/sdp")])
                await loop.sock_sendto(peer, sip.build_request("ACK", f"sip:desk@127.0.0.1:{local_port}",
                    answer_headers, offer("localhost", 42000)), ("127.0.0.1", local_port))
            await asyncio.wait_for(entered.wait(), 1)
            local_offer = resolving_tasks[0]
            assert current.invite is previous
            assert current.prepared_video_reinvite is None

            async def accept_bye():
                bye = await receive(lambda message: message.method == "BYE")
                await loop.sock_sendto(peer, response(bye), ("127.0.0.1", local_port))
                return bye

            bye_reader = asyncio.create_task(accept_bye())
            local_offer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await local_offer
            done, _ = await asyncio.wait({bye_reader}, timeout=0.2)
            assert bye_reader in done, "Cancelling DNS after wire ACK left the accepted dialog on its previous media contract"
            await bye_reader
        assert call_id not in owner.active_dialogs
        assert current.prepared_video_reinvite is None
        assert not current.local_offer_in_progress
        assert [ended_call for ended_call, _reason in terminated] == [call_id]
    finally:
        release.set()
        for task in (local_offer, bye_reader):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (local_offer, bye_reader) if task is not None), return_exceptions=True)
        transport.close()
        await owner.wait_closed()
        peer.close()
        assert not owner._request_tasks
        assert not owner._maintenance_tasks


def mixed_invite(*, via="192.168.10.23", source="192.168.10.1", user="phone",
                 trunk=False, host="2001:db8::23", rtcp=""):
    owner = sip_listener.SipUdpEndpoint(local_ip="192.168.10.2", local_sip_port=5060,
        local_rtp_port=41000, supported_formats=[audio_format.AudioFormat(8000)], on_invite=None)
    headers = [("Via", f"SIP/2.0/TCP {via}:43718;branch=z9hG4bK-mixed;rport"),
        ("From", "<sip:phone@example.org>;tag=caller"), ("To", "<sip:desk@example.org>"),
        ("Call-ID", "mixed-media"), ("CSeq", "1 INVITE"),
        ("Contact", f"<sip:phone@{source}:34473;transport=tcp>"), ("Content-Type", "application/sdp")]
    body = offer(host, 60324)
    if rtcp:
        body += f"a=rtcp:{rtcp}\r\n".encode()
    if ":" in host:
        body = body.replace(b"c=IN IP4", b"c=IN IP6")
    request = sip.parse_message(sip.build_request("INVITE", "sip:desk@example.org", headers, body))
    addr = source, 34473
    initial = replace(owner._parse_initial_invite(request, addr), signaling_transport="TCP",
                      authenticated_username=user, received_via_trunk=trunk)
    invite = owner._parse_invite(request, addr, initial=initial)
    assert invite.remote_sdp == body and invite.source_host == source
    return invite


@pytest.mark.parametrize("route", ["local", "bridge"])
@pytest.mark.parametrize(("changes", "target"), [
    ({}, ("192.0.0.9", 60325)),
    (dict(user=""), ("192.168.10.23", 60325)),
    (dict(trunk=True), ("192.168.10.23", 60325)),
    (dict(source="192.168.10.1"), ("192.168.10.23", 60325)),
    (dict(rtcp="60777"), ("192.168.10.23", 60777)),
    (dict(rtcp="60325 IN IP4 192.168.10.25"), ("192.168.10.25", 60325)),
])
async def test_remote_phone_reports_follow_admitted_audio_only_for_paired_nat(route, changes, target):
    """A phone can offer a private pair while sending from its public SIP flow."""
    from custom_components.voip_stack.drivers.sip import audio_wire
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    from .permanent_media_support import MemoryDatagramTransport

    invite = replace(mixed_invite(**(dict(host="192.168.10.23", source="192.0.0.9") | changes)),
                     audio_rtcp_min_interval=5)
    peer = bridge_contract.invite_rtp_peer(invite)
    contract = (audio_contract_from_negotiated(invite) if route == "local"
                else sip_rtp_bridge.peer_audio_contract(peer))
    leg = make_audio_leg(peer, contract=audio_wire.contract_from(audio_wire.describe(contract)))
    output = MemoryDatagramTransport()
    leg.stream.rtcp_transport = output
    try:
        leg.enable_reports()
        phone = (invite.source_host, 45368)
        wire = rtp.build_packet(rtp.RtpPacket(8, 77, 8000, 0x1234, b"\x55" * 160))
        leg.receive_rtp(wire, ("192.0.2.55", phone[1]))
        leg.receive_rtp(b"bad", phone)
        assert leg.rtcp.remote_host == invite.remote_audio_rtcp_host
        leg.receive_rtp(wire, phone)
        assert (leg.remote_host, leg.remote_port) == phone
        leg.receive_rtp(wire, (invite.remote_rtp_host, invite.remote_rtp_port))
        assert leg.counters["rtp_rx"] == 1
        leg.rtcp.send_report()
        assert output.sent[-1][1] == target
        leg.enable_reports()
        leg.rtcp.send_report()
        assert output.sent[-1][1] == target
    finally:
        await leg.close()


async def test_translated_rtcp_port_needs_a_matching_report_and_expires_with_the_pair():
    from .permanent_media_support import MemoryDatagramTransport

    invite = replace(mixed_invite(host="192.168.10.23", source="192.0.0.9"),
                     audio_rtcp_min_interval=5)
    leg = make_audio_leg(bridge_contract.invite_rtp_peer(invite))
    output = MemoryDatagramTransport()
    leg.stream.rtcp_transport = output
    try:
        leg.enable_reports()
        # RFC 3550 RR and SDES with the same SSRC as the admitted audio.
        report = bytes.fromhex("80c90001 00001234 81ca0003 00001234 01047065 65720000")
        observed = (invite.source_host, 42091)
        leg.receive_rtcp(report, observed)
        assert leg.rtcp.remote_host == invite.remote_rtp_host
        leg.receive_rtp(rtp.build_packet(rtp.RtpPacket(8, 77, 8000, 0x1234, b"\x55" * 160)),
                        (invite.source_host, 45368))
        leg.receive_rtcp(report[:-2], observed)
        leg.receive_rtcp(report.replace(b"\x12\x34", b"\x12\x35"), observed)
        leg.receive_rtcp(report, ("192.0.2.55", observed[1]))
        assert leg.rtcp.remote_port == invite.remote_audio_rtcp_port
        leg.receive_rtcp(report, observed)
        leg.prepare_media_update(replace(leg.contract, local_audio_direction="sendonly")).commit()
        leg.rtcp.send_report()
        assert output.sent[-1][1] == observed
        leg.prepare_media_update(replace(leg.contract, remote_rtp_port=41000,
                                         remote_audio_rtcp_port=41001)).commit()
        leg.rtcp.send_report()
        assert output.sent[-1][1] == (invite.remote_rtp_host, 41001)
    finally:
        await leg.close()


async def test_dual_stack_phone_behind_lan_nat_learns_only_valid_audio_source():
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    invite = mixed_invite()
    peer = bridge_contract.invite_rtp_peer(invite)
    contract = audio_contract_from_negotiated(invite)
    assert contract.source_host == peer.signaling_host
    leg = make_audio_leg(peer, contract=contract)
    try:
        phone = ("192.168.10.23", 45696)
        assert leg.remote_host != phone[0]
        packet = rtp.build_packet(rtp.RtpPacket(8, 100, 16000, 0x12345678, bytes([0x55]) * 160))
        leg.receive_rtp(packet, ("192.168.10.24", 45696))
        leg.receive_rtp(b"bad", phone)
        assert leg.remote_host != phone[0]
        leg.receive_rtp(packet, phone)
        leg.receive_rtp(packet, phone)
        assert leg.remote_host != phone[0]
        def frame(i):
            return rtp.build_packet(rtp.RtpPacket(8, i, 160 * i, 0x12345678, bytes([0x55]) * 160))

        other = (phone[0], phone[1] + 1)
        leg.receive_rtp(frame(101), other)
        leg.receive_rtp(frame(102), phone)
        leg.receive_rtp(frame(103), phone)
        assert leg.remote_host != phone[0]
        assert not leg.send_payload(bytes([0x55]) * 160, contract.send_format)
        leg.receive_rtp(frame(104), phone)
        assert (leg.remote_host, leg.remote_port) == phone
        assert leg.counters["rtp_rx"] == 1
        for seq in range(105, 110):
            leg.receive_rtp(frame(seq), other)
        assert (leg.remote_host, leg.remote_port) == phone
        assert leg.counters["rtp_rx"] == 1
    finally:
        await leg.close()


@pytest.mark.parametrize("changes", [dict(user=""), dict(trunk=True), dict(host="192.168.10.4"),
    dict(source="198.51.100.10"), dict(via="127.0.0.1"), dict(via="203.0.113.1"), dict(host="::")])
def test_mixed_media_does_not_expand_other_source_policies(changes):
    invite = mixed_invite(**changes)
    peer = bridge_contract.invite_rtp_peer(invite)
    assert peer.audio_source_hint != changes.get("via", "192.168.10.23")
    assert not peer.accepts_source_host(changes.get("via", "192.168.10.23"))


async def test_mixed_family_return_audio_uses_confirmed_udp_tuple_only():
    loop = asyncio.get_running_loop()
    phone, router, desk, other = udp("127.0.0.2"), udp(), udp(), udp("127.0.0.2")
    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    left = sip_rtp_bridge.RtpPeer(*router.getsockname(), 8, fmt.audio_format,
        rtp_format=fmt, send_rtp_format=fmt, signaling_host="127.0.0.1", audio_source_hint="127.0.0.2")
    right = sip_rtp_bridge.RtpPeer(*desk.getsockname(), 8, fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt)
    relay = sip_rtp_bridge.SipRtpRelay(left_media=make_audio_leg(left), right_media=make_audio_leg(right))

    async def send(sock, port, seq):
        wire = rtp.build_packet(rtp.RtpPacket(8, seq, seq * 160, 321, bytes([0x55]) * 160))
        await loop.sock_sendto(sock, wire, ("127.0.0.1", port))

    async def receive(sock):
        async with asyncio.timeout(1):
            data, _ = await loop.sock_recvfrom(sock, 4096)
            assert rtp.parse_packet(data).payload == bytes([0x55]) * 160

    try:
        await relay.start()
        await send(desk, relay.right_port, 1)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(.05):
                await loop.sock_recvfrom(router, 4096)
        for seq in range(1, 4):
            await send(phone, relay.left_port, seq)
        await receive(desk)
        for seq in range(4, 9):
            await send(other, relay.left_port, seq)
        await send(desk, relay.right_port, 2)
        await receive(phone)
        assert relay.left_media.remote_port == phone.getsockname()[1]
    finally:
        await close_relay(relay)
        for sock in (phone, router, desk, other):
            sock.close()


async def test_same_sdp_hostname_resolves_by_media_family():
    candidate = AddressContract(remote_sdp=(
        b"v=0\r\nc=IN IP6 localhost\r\nm=audio 40000 RTP/AVP 8\r\n"
        b"m=video 40002 RTP/AVP 26\r\nc=IN IP4 localhost\r\n"))
    selected = await async_normalize_media_contract(candidate)
    assert selected.remote_rtp_host == selected.remote_audio_rtcp_host == "::1"
    assert selected.remote_video_rtp_host == selected.remote_video_rtcp_host == "127.0.0.1"
