"""The real B2BUA prefers a common audio payload before answering the caller."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import re
import socket
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot as build_real_peer_snapshot
from tests.test_sip_capabilities_ha import CAPS, register_peer, wait_until
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account
from tests.support.sip_policy import local_transmit_model


async def discovered_linear_target(lab, index, receive_rates, *, ptime=10, maxptime=20):
    """Use a real new REGISTER/OPTIONS observation for this independent phone."""
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from tests.test_automation_originate_ha import register_shared_phone

    target = lab.phones[index]
    rates = tuple(dict.fromkeys(receive_rates))
    assert 16000 in rates, "The fixed16k transmitter is also an advertised receive fallback"
    payloads = {rate: 96 + offset for offset, rate in enumerate(rates)}
    rows = ["v=0", "o=- 4 4 IN IP4 127.0.0.1", "s=Independent directional PCM phone",
            "c=IN IP4 127.0.0.1", "t=0 0",
            "m=audio 0 RTP/AVP " + " ".join(str(payloads[rate]) for rate in rates)]
    rows += [f"a=rtpmap:{payloads[rate]} L16/{rate}/1" for rate in rates]
    if ptime is not None:
        rows.append(f"a=ptime:{ptime}")
    rows += [f"a=maxptime:{maxptime}", "a=sendrecv", ""]
    target.capabilities = "\r\n".join(rows).encode()
    count_before = sum(message.method == "OPTIONS" for message in target.requests)
    # A same-Contact refresh can retain a valid cache. Remove and register it
    # again so this changed independent endpoint negotiates a new observation.
    await register_shared_phone(lab, index, network=True, expires=0)
    await register_shared_phone(lab, index, network=True)
    count_after = sum(message.method == "OPTIONS" for message in target.requests)
    assert count_after > count_before
    registrar = sip_registrar(lab.hass)
    username = f"bedroom{index}"
    row = next(item for item in registrar.registered_roster_entries() if item.id == username)
    assert row.sip_contacts.media.options is not None
    assert row.sip_contacts.media.options.fresh()
    assert row.sip_contacts.media.registered
    expected = {f"L16/{rate}/1" for rate in rates}
    bindings = registrar.registered_contacts(username)
    assert bindings and all(binding.capabilities_fresh for binding in bindings)
    assert expected <= {"/".join(token.split("/")[:3]) for token in bindings[0].capabilities["sip_audio_rx_formats"]}
    target_index = next(position for position, item in enumerate(lab.roster) if item.id == username)
    lab.roster[target_index] = row
    lab.runtime.directory.replace(lab.roster)
    return row


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("source_rate,receive_rates,source_receive_rates,known,asymmetric", [
    pytest.param(16000, (48000, 16000), (48000, 16000), True, True, id="receiver-timing-10ms"),
    pytest.param(16000, (48000, 16000), (48000, 16000), False, True, id="receiver-timing-unspecified"),
    pytest.param(16000, (48000,), (48000, 16000), False, True, id="receiver-prefers-48k-with-16k-fallback"),
    pytest.param(48000, (48000, 16000), (48000, 16000), False, True, id="source-sends-48k"),
    pytest.param(48000, (48000, 16000), (48000,), False, True, id="browser-48k-both-directions"),
    pytest.param(16000, (48000, 16000), (16000,), False, False, id="ordinary-sip"),
])
async def test_bridge_prefers_common_audio_without_losing_conversion_fallbacks(
    trunks, monkeypatch, source_rate, receive_rates, source_receive_rates, known, asymmetric,
    caller_discovery=None,
):
    lab = trunks
    # Every case has real OPTIONS geometry; known selects only whether
    # that receiver also declares ptime10. None invents a fixed TX quantum.
    target = lab.phones[0]
    receive_priority = tuple(dict.fromkeys((*receive_rates, 16000)))
    await discovered_linear_target(lab, 0, receive_priority, ptime=10 if known else None, maxptime=20)
    lab.runtime.endpoints.update("bedroom0", availability="available")
    observed = {}

    def answer():
        request = target.last_request
        assert b"x-voip-stack" not in request.body
        offered = [fmt for fmt in sdp.offered_pcm_formats(request.body) if fmt.encoding == "L16"]
        # Independent endpoint: prefer its own native receive clock, including
        # the16k fallback it advertises for sendrecv. The microphone stays16k.
        receive = next(fmt for rate in receive_priority for fmt in offered if fmt.sample_rate == rate)
        send = next(fmt for fmt in offered if fmt.sample_rate == 16000)
        if not asymmetric:
            send = receive
        observed.update(receive=receive, send=send, offer=request.body)
        selected = list(dict.fromkeys((receive, send)))
        payloads = " ".join(str(fmt.payload_type) for fmt in selected)
        mappings = "".join(f"a=rtpmap:{fmt.payload_type} L16/{fmt.sample_rate}/1\r\n" for fmt in selected)
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Fixed microphone phone\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {target.rtp_socket.getsockname()[1]} RTP/AVP {payloads}\r\n"
            f"{mappings}a=ptime:10\r\na=sendrecv\r\n").encode()
        target.respond(request, target.remote, 200, body)
        target.answered.set()

    monkeypatch.setattr(target, "answer", answer)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    account = sip_test_account(lab, "bedroom1") if caller_discovery is None else None
    caller = SipCallClient(local_ip="127.0.0.2", local_name="managed_caller" if caller_discovery else "Asymmetric caller",
        username=account.username if account is not None else "",
        password=account.password if account is not None else "",
        local_sip_port=0, local_rtp_port=audio.getsockname()[1],
        supported_send_formats=[AudioFormat(source_rate, frame_ms=10)]
            + [AudioFormat(rate,frame_ms=10) for rate in source_receive_rates if rate != source_rate],
        supported_recv_formats=[AudioFormat(rate, frame_ms=10) for rate in source_receive_rates],
        supported_send_rtp_formats=tuple(sdp.RtpPcmFormat(96+index,"L16",rate,1,10) for index,rate in enumerate(source_receive_rates)),
        supported_recv_rtp_formats=tuple(sdp.RtpPcmFormat(96+index,"L16",rate,1,10,max_frame_ms=10) for index,rate in enumerate(source_receive_rates)))
    model_policy = local_transmit_model(monkeypatch, caller)
    class CallerProtocol(SipDatagramQueueProtocol):
        def __init__(self):
            super().__init__(caller.queue)
            self.messages = asyncio.Queue()
            self.responses = []

        def datagram_received(self, raw, address):
            message = sip.parse_message(raw)
            if message.method == "OPTIONS":
                body = CAPS
                if caller_discovery == "incompatible":
                    body = ("v=0\r\no=- 3 3 IN IP4 127.0.0.2\r\ns=Capabilities\r\n"
                        "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 0 RTP/AVP 96\r\n"
                        "a=rtpmap:96 L16/8000/1\r\na=sendrecv\r\n").encode()
                if caller_discovery != "no-ptime":
                    body += b"a=ptime:10\r\n"
                headers = [(key, message.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
                headers += [("To", message.header("To") + ";tag=capabilities"),
                            ("Content-Type", "application/sdp")]
                self.transport.sendto(sip.build_response(200, "OK", headers, body), address)
                return
            self.messages.put_nowait((message, address))
            if message.is_response:
                self.responses.append(message)
            super().datagram_received(raw, address)

    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        CallerProtocol, local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    if caller_discovery is not None:
        build_request = caller._build_pending_invite

        def native_offer():
            # The actual caller explicitly limits receive packets to 10 ms.
            # The receiver ceiling constrains incoming packets, not its TX.
            if b"a=maxptime:" not in caller._pending_invite_body:
                caller._pending_invite_body = re.sub(
                    rb"a=ptime:[^\r\n]+\r\n", b"a=ptime:10\r\na=maxptime:10\r\n",
                    caller._pending_invite_body)
                assert b"a=maxptime:10\r\n" in caller._pending_invite_body
                caller._local_sdp_body = caller._pending_invite_body.decode()
            return build_request()

        monkeypatch.setattr(caller, "_build_pending_invite", native_offer)
    try:
        if caller_discovery is not None:
            await restore_managed_caller(lab, caller, caller_discovery)
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        # Stale OPTIONS preferences cannot reject a valid authoritative INVITE.
        # Every discovery case must also prove both media paths and teardown.
        assert result == "in_call" and caller.dialog is not None
        assert model_policy["local_inputs"] > 0
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        relay = lab.calls.resource_for(session.call_id, "relay")
        expected_receive = receive_rates[0]
        assert observed["receive"].sample_rate == expected_receive
        assert caller.dialog.send_format.sample_rate == source_rate
        target_rate = observed["send"].sample_rate
        # The caller receives its own first offered rate; the destination's
        # transmit rate never lowers it.
        expected_return_rate = source_receive_rates[0]
        assert caller.dialog.recv_format.sample_rate == expected_return_rate
        # Static RX capacity may exceed the peer's TX packet budget. Keep the
        # existing fallback ready; actual compatible10ms packets still bypass it.
        if not relay.left_to_right_passthrough:
            assert relay.left_decoder is not None and relay.right_encoder is not None
            assert relay.left_media.attachment.native_pcm
            assert relay.right_media.encoder is relay.right_encoder
        if expected_return_rate == target_rate and not relay.right_to_left_passthrough:
            # Equal PCM geometry needs only packet reframing when the final
            # receive and transmit contracts choose different nominal quanta.
            src, dst = relay.right_decoder.output_pcm, relay.left_encoder.input_format
            assert (src.sample_rate, src.pcm_format, src.channels) == (dst.sample_rate, dst.pcm_format, dst.channels)
            assert dst == relay.left.outbound_rtp_format.audio_format
        # Both final SDP contracts must agree with media and the UAS dialog.
        endpoint = sip_endpoint_manager(lab.hass)
        uas = next(server.active_dialogs[session.call_id] for server in
            endpoint._dialog_endpoints() if session.call_id in server.active_dialogs)
        assert uas.invite.send_format.sample_rate == caller.dialog.recv_format.sample_rate
        assert any((fmt.payload_type, fmt.encoding, fmt.sample_rate, fmt.channels) ==
            (caller.dialog.send_format.payload_type, caller.dialog.send_format.encoding,
             caller.dialog.send_format.sample_rate, caller.dialog.send_format.channels)
            for fmt in uas.invite.recv_formats)
        if caller_discovery is not None:
            assert caller.dialog.send_format.frame_ms == 20
            assert caller.dialog.recv_format.frame_ms == 10
            assert sdp.parse_sdp(uas.invite.remote_sdp)["maxptime"] == 10
        source_samples = source_rate // 100
        source_payload = struct.pack(f"!{source_samples}h", *([2000] * source_samples))
        destination = (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port)
        for index in range(6):
            await lab.hass.loop.sock_sendto(audio, rtp.build_packet(rtp.RtpPacket(
                caller.dialog.send_format.payload_type, index, index * source_samples, 901, source_payload)), destination)
        async with asyncio.timeout(3):
            packet = rtp.parse_packet((await target.audio.get())[0])
        assert packet.payload_type == observed["receive"].payload_type
        assert len(packet.payload) == expected_receive // 100 * 2
        assert max(struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)) >= 1900
        assert relay.left_to_right_passthrough == (source_rate == expected_receive)
        if source_rate == expected_receive:
            assert packet.payload == source_payload
        target_samples = observed["send"].sample_rate // 100
        target_payload = struct.pack(f"!{target_samples}h", *([3000] * target_samples))
        target_port = int(re.search(rb"m=audio (\d+)", observed["offer"])[1])
        decoder = relay.right_decoder
        actual = decoder.format_for(observed["send"].payload_type) if decoder is not None else relay.right.inbound_rtp_format
        quantum_ms = actual.frame_ms if decoder is not None and decoder.requires_fixed_input(actual) else 10
        # Typed native PCM is queued on the destination leg; its encoder
        # consumes one actual output quantum, with no graph-owned converter.
        quantum_ms = max(quantum_ms, relay.left_encoder.input_format.frame_ms)
        back_count = max(1, (int(quantum_ms) + 9) // 10)
        for index in range(back_count):
            await lab.hass.loop.sock_sendto(target.rtp_socket, rtp.build_packet(rtp.RtpPacket(
                observed["send"].payload_type, index, index * target_samples, 902, target_payload)),
                ("127.0.0.1", target_port))
            if index == 0 and back_count > 1:
                await wait_until(lambda: decoder.has_pending_pcm)
                with pytest.raises(BlockingIOError):
                    audio.recv(4096)
        expected_bytes = expected_return_rate * back_count * 10 * 2 // 1000
        returned_packets, received_bytes = [], 0
        async with asyncio.timeout(3):
            while received_bytes < expected_bytes:
                value = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                returned_packets.append(value)
                received_bytes += len(value.payload)
        assert received_bytes == expected_bytes
        returned = returned_packets[0]
        for first, second in zip(returned_packets, returned_packets[1:]):
            assert (second.timestamp - first.timestamp) & 0xFFFFFFFF == expected_return_rate // 100
        assert returned.payload_type == caller.dialog.recv_format.payload_type
        assert len(returned.payload) == expected_return_rate // 100 * 2
        assert relay.right_to_left_passthrough == (expected_return_rate == target_rate)
        if expected_return_rate == target_rate:
            assert returned.payload == target_payload
        else:
            assert max(struct.unpack(f"!{len(returned.payload)//2}h", returned.payload)) >= 2900
        if not known:
            # This external receive packet may exceed HA's own transmit budget.
            raw = struct.pack("!BBHII", 0x80, observed["send"].payload_type,
                back_count, back_count * target_samples, 902) + target_payload * 2
            await lab.hass.loop.sock_sendto(target.rtp_socket, raw,
                ("127.0.0.1", target_port))
            # A receive preference of 10 ms is not a hard packet limit.
            # Accumulate exactly the sent 20 ms, preserving sample and clock
            # evidence whether the peer receives one packet or two.
            frame_bytes = expected_return_rate // 100 * 2
            reframed, received_bytes = [], 0
            async with asyncio.timeout(3):
                while received_bytes < frame_bytes * 2:
                    packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                    reframed.append(packet)
                    received_bytes += len(packet.payload)
                sizes = [len(packet.payload) for packet in reframed]
                assert sizes in ([frame_bytes * 2], [frame_bytes, frame_bytes])
                if sdp.parse_sdp(uas.invite.remote_sdp)["maxptime"] == 10:
                    assert sizes == [frame_bytes, frame_bytes]
                pcm = b"".join(packet.payload for packet in reframed)
                assert len(pcm) == frame_bytes * 2
                previous = returned_packets[-1]
                for packet in reframed:
                    assert packet.payload_type == caller.dialog.recv_format.payload_type
                    assert packet.ssrc == returned.ssrc
                    assert packet.sequence == (previous.sequence + 1) & 0xffff
                    assert packet.timestamp == (previous.timestamp + len(previous.payload) // 2) & 0xffffffff
                    previous = packet
                if expected_return_rate == target_rate:
                    assert pcm == target_payload * 2
                else:
                    assert all(max(struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)) >= 2900 for packet in reframed)
                # A distinct following frame detects a missing or duplicated tail,
                # including an extra old packet still queued after accumulation.
                marker = struct.pack(f"!{target_samples}h", *([-3000] * target_samples))
                for offset in range(back_count):
                    await lab.hass.loop.sock_sendto(target.rtp_socket, rtp.build_packet(rtp.RtpPacket(
                        observed["send"].payload_type, back_count + 1 + offset,
                        target_samples * (back_count + 2 + offset), 902, marker)),
                        ("127.0.0.1", target_port))
                    if offset == 0 and back_count > 1:
                        await wait_until(lambda: decoder.has_pending_pcm)
                        with pytest.raises(BlockingIOError):
                            audio.recv(4096)
                received_bytes = 0
                while received_bytes < frame_bytes * back_count:
                    following = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                    assert following.payload_type == caller.dialog.recv_format.payload_type
                    assert following.ssrc == returned.ssrc
                    assert following.sequence == (previous.sequence + 1) & 0xffff
                    assert following.timestamp == (previous.timestamp + len(previous.payload) // 2) & 0xffffffff
                    assert len(following.payload) == frame_bytes
                    received_bytes += len(following.payload)
                    if expected_return_rate == target_rate:
                        assert following.payload == marker
                    else:
                        assert all(value < -2900 for value in struct.unpack(f"!{len(following.payload)//2}h", following.payload)[-64:])
                    previous = following
                assert received_bytes == frame_bytes * back_count
        assert caller.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(session.call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        audio.close()


async def restore_managed_caller(lab, caller, discovery):
    """Recreate a persisted managed owner, then learn its real REGISTER/OPTIONS."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.ha.configuration.managed_phones import ManagedPhone, managed_records, save_managed_account
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.ha.configuration.store import config_entry, sip_accounts

    origin = MockConfigEntry(domain="esphome", data={"host": "127.0.0.2"})
    origin.add_to_hass(lab.hass)
    device = dr.async_get(lab.hass).async_get_or_create(config_entry_id=origin.entry_id,
        identifiers={("esphome", "84c7bb000001")},
        connections={(dr.CONNECTION_NETWORK_MAC, "84:c7:bb:00:00:01")}, name="Managed caller")
    state_entity = er.async_get(lab.hass).async_get_or_create("sensor", "esphome", "managed_caller_voip_state",
        device_id=device.id, config_entry=origin)
    lab.hass.states.async_set(state_entity.entity_id, "idle")
    phone = ManagedPhone(device.id, origin.entry_id, "84c7bb000001", "fixture-only",
        username="managed_caller", display_name="Managed caller", api_host="127.0.0.2", extension="430")
    entry = config_entry(lab.hass)
    save_managed_account(lab.hass, entry, phone)
    sync_registry_from_entry(lab.hass, entry)
    restored = managed_records(entry)[device.id]
    caller.local_uri_user = caller.username = restored.username
    caller.password = restored.password
    registrar = sip_registrar(lab.hass)
    registrar.enabled = True
    registrar.update_accounts(sip_accounts(lab.hass))
    # The runtime captured this fixture callable at startup. Restore the actual
    # resolver/projection behind that same callable, without replacing its owner.
    peer_snapshot.async_build_peer_snapshot.side_effect = build_real_peer_snapshot
    await register_peer(lab, caller.protocol, restored.username,
        contact=f"sip:opaque-contact@127.0.0.2:{caller.local_sip_port}")
    await wait_until(lambda: registrar.registered_contacts(restored.username)[0].capabilities is not None)
    entry = next(row for row in registrar.registered_roster_entries() if row.id == restored.username)
    assert entry.metadata["sip_capabilities_known"] is True
    if discovery == "no-ptime":
        assert entry.metadata["sip_audio_tx_formats"] == entry.metadata["sip_audio_rx_formats"] == ["L16/48000/1", "L16/16000/1"]
        assert "sdp_features" not in entry.metadata
        assert "sip_audio_rx_geometry_complete" not in entry.metadata
    peers = await build_real_peer_snapshot(lab.hass)
    peer = next(item for item in peers if item.endpoint_id == restored.endpoint_id)
    assert peer.host == "127.0.0.2" and peer.sip_uri_user == restored.username
    assert peer.device["managed"] and peer.device["registered"]
    assert peer.capabilities == ("audio", "dtmf")
    while not caller.queue.empty():
        caller.queue.get_nowait()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("discovery", ["no-ptime", "compatible", "incompatible"])
async def test_restored_managed_caller_uses_invite_when_discovery_has_no_profile(trunks, monkeypatch, discovery):
    await test_bridge_prefers_common_audio_without_losing_conversion_fallbacks(
        trunks, monkeypatch, 16000, (48000, 16000), (48000, 16000), False, True,
        caller_discovery=discovery)
