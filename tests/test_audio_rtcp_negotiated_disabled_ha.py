"""Negotiated RFC 3556 silence preserves audio and the existing socket owner."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant



from tests.terminal_test_inputs import legacy_intent_for

import asyncio
from contextlib import suppress
import socket
import struct
from unittest.mock import AsyncMock

from aiohttp import WSMsgType, web
import pytest

from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from .test_automation_originate_ha import lab as lab, assert_call_resources_released

from .test_trunk_calls_ha import trunks as trunks
from .test_queue_call_ha import queue_lab as queue_lab
from .test_media_transfer_audit_ha import card_accounts as card_accounts

pytestmark = pytest.mark.ha


def datagram():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


def packet(sequence, value, payload_type=96):
    return rtp.build_packet(rtp.RtpPacket(payload_type, sequence, sequence * 320, 0xAABBCCDD,
        struct.pack("!320h", *([value] * 320))))


def loss_block(raw):
    _first, kind, words = struct.unpack_from("!BBH", raw)
    assert kind in {200, 201} and (words + 1) * 4 <= len(raw)
    offset = 28 if kind == 200 else 8
    _ssrc, loss, *_rest = struct.unpack_from("!IIIIII", raw, offset)
    signed = loss & 0xFFFFFF
    return signed - 2**24 if signed & 0x800000 else signed


async def wait_for(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.parametrize("owner_kind", ["local", "relay"])
async def test_negotiated_disabled_initially_keeps_pcm_and_no_control_packets(lab, owner_kind):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_audio
    from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer
    from .permanent_media_support import make_reserved_relay, close_relay
    wire = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    incoming, control, destination, destination_control = (datagram() for _ in range(4))
    reservation = reserve_rtp_ports(lab.hass)
    pcm = []
    if owner_kind == "local":
        contract = LocalAudioContract("duplicate-local", "127.0.0.1", incoming.getsockname()[1], wire, wire,
            local_audio_direction="sendrecv", source_host="127.0.0.1", audio_rtcp_min_interval=5, audio_rtcp_allowed=False,
            remote_audio_rtcp_host="127.0.0.1", remote_audio_rtcp_port=control.getsockname()[1])
        lab.calls.upsert(contract.call_id, state="in_call", owner="automation")
        audio_leg = acquire_leg_audio(lab.hass, contract, reservation.ports[0], reservation=reservation)
        media = bind_local_call_media(
            lab.hass, invite=contract, port=audio_leg, reservation=reservation,
            session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock(),
        )
        media.decoder.add_pcm_observer(lambda frame, _format: pcm.append(frame))
    else:
        def peer(sock, rtcp):
            return RtpPeer("127.0.0.1", sock.getsockname()[1], 96, AudioFormat(16000),
            rtp_format=wire, send_rtp_format=wire, rtcp_host="127.0.0.1", rtcp_port=rtcp.getsockname()[1],
            rtcp_minimum_interval=5, audio_rtcp_allowed=False)
        media = make_reserved_relay(lab.hass, reservation,
            peer(incoming, control), peer(destination, destination_control))
        reservation.release()
        media.observe_audio(lambda side, frame, _format: pcm.append(frame) if side == "left" else None)
    try:
        await media.start()
        port = media.local_rtp_port if owner_kind == "local" else media.left_port
        for sequence, value in [(10, 1000), (11, 2000), (11, 2000)]:
            await lab.hass.loop.sock_sendto(incoming, packet(sequence, value), ("127.0.0.1", port))
        await wait_for(lambda: len(pcm) == 2 and (media.counters["drop_sequence"] if owner_kind == "local" else media.left_media.counters["drop_sequence"]))
        assert b"".join(pcm) == struct.pack("<640h", *([1000] * 320 + [2000] * 320))
        reporters = (media.rtcp,) if owner_kind == "local" else tuple(media.audio_rtcp.values())
        assert reporters and all(not owner.reporting_allowed and owner.task is None for owner in reporters)
        if owner_kind == "local":
            media.tx_queue.put_nowait((struct.pack("<320h", *([3000] * 320)), AudioFormat(16000)))
        else:
            await lab.hass.loop.sock_sendto(destination, packet(20, 3000), ("127.0.0.1", media.right_port))
        async with asyncio.timeout(2):
            while True:
                outbound, _address = await lab.hass.loop.sock_recvfrom(incoming, 4096)
                if any(rtp.parse_packet(outbound).payload):
                    break
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        # Commit the established owner's real negotiated update, then pause and
        # restore that same reporter without releasing its descriptor.
        from dataclasses import replace
        if owner_kind == "local":
            media.prepare_media_update(replace(contract, audio_rtcp_allowed=True))()
            await wait_for(lambda: media.rtcp is not None and media.rtcp.transport is not None)
            owner = media.rtcp
        else:
            media.prepare_peer_reconfiguration("left", replace(media.left, audio_rtcp_allowed=True))()
            await wait_for(lambda: "left" in media.audio_rtcp and media.audio_rtcp["left"].transport is not None)
            owner = media.audio_rtcp["left"]
        transport = owner.transport
        fd = transport.get_extra_info("socket").fileno()
        if owner_kind == "local":
            media.prepare_media_update(replace(media.invite, audio_rtcp_allowed=False))()
        else:
            media.prepare_peer_reconfiguration("left", replace(media.left, audio_rtcp_allowed=False))()
        owner.send_report(bye=True)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        if owner_kind == "local":
            media.prepare_media_update(replace(media.invite, audio_rtcp_allowed=True))()
        else:
            media.prepare_peer_reconfiguration("left", replace(media.left, audio_rtcp_allowed=True))()
        assert owner.transport is transport and transport.get_extra_info("socket").fileno() == fd
        owner.send_report()
        raw, _address = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), 2)
        assert raw[1] in {200, 201}
        owner.set_reporting_allowed(False)
    finally:
        await media.stop()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        if owner_kind == "local":
            await lab.calls.terminate_call_wait(contract.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        else:
            await close_relay(media)
        reservation.release()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        for sock in (incoming, control, destination, destination_control):
            sock.close()


async def test_browser_b0_preserves_prebound_fd_and_duplex_pcm_without_rtcp(
        lab, monkeypatch, aiohttp_client, hass_admin_user):
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    endpoint = PhoneEndpoint(endpoint_id="duplicate-browser", name="Duplicate browser", username="duplicate-browser",
        device_id="duplicate-browser-device", kind="browser", availability="available")
    from .http_document_test_inputs import open_document_audio, wait_document_media
    from .native_document_test_inputs import drain_tasks, register_documents
    document_id = "duplicate-browser-owner"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document_id,))
    phone = lab.phones[0]
    phone.auto_answer = False
    control = datagram()
    @web.middleware
    async def authenticate(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)
    app = web.Application(middlewares=[authenticate])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    tasks = []
    call_id, ws = "", None
    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": endpoint.device_id, "destination": "bedroom0", "media_client_id": document_id,
        }, blocking=True, context=context))
        tasks.append(command)
        prepared = await wait_document_media(lab, endpoint.endpoint_id, document_id, command=command)
        call_id = prepared.call_id
        session = lab.calls.get_session(call_id)
        document = await open_document_audio(
            lab, http, endpoint.endpoint_id, document_id, command=command, media=prepared
        )
        ws = document.socket
        frame_audio = document.media.frame_audio
        frame_lease = frame_audio.document
        assert frame_lease.current
        await asyncio.wait_for(phone.invited.wait(), 2)
        sip_leg, = [leg for leg in session.legs.values() if leg.dialog is not None]
        client = sip_leg.dialog
        request = phone.last_request
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=duplicate"), ("Content-Type", "application/sdp"),
            ("Contact", f"<sip:phone@127.0.0.1:{phone.transport.get_extra_info('sockname')[1]}>")]
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Duplicate\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP 96\r\nb=RS:0\r\nb=RR:0\r\na=rtpmap:96 L16/16000\r\n"
            f"a=rtcp:{control.getsockname()[1]} IN IP4 127.0.0.1\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        phone.transport.sendto(sip.build_response(200, "OK", headers, body), phone.remote)
        await wait_for(lambda: _ha_softphone_state(lab.hass, endpoint.endpoint_id).get("state") == "in_call")
        await asyncio.wait_for(asyncio.shield(command), 2)
        assert client.dialog.audio_rtcp_allowed is False
        prebound = client.audio_media.stream.rtcp_socket
        assert prebound is not None and prebound.fileno() >= 0
        prebound_fd = prebound.fileno()
        media = sip_leg.media.audio
        assert media is client.audio_media
        assert document_audio_port(find_document_participant(session, endpoint.endpoint_id,
            media_client_id=document_id)) is frame_audio
        pcm = []
        media.receiver.add_pcm_observer(lambda frame, _format: pcm.append(frame))
        for sequence, value in [(10, 1000), (11, 2000)]:
            await lab.hass.loop.sock_sendto(phone.rtp_socket, packet(sequence, value, client.dialog.recv_format.payload_type), ("127.0.0.1", client.local_rtp_port))
        delivered = []
        levels = set()
        async with asyncio.timeout(2):
            while True:
                message = await ws.receive()
                assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                if message.type != WSMsgType.BINARY:
                    continue
                frame = decode_audio_frame(message.data)
                delivered.append(frame)
                samples = struct.unpack("<" + "h" * (len(frame) // 2), frame)
                levels.update(value for value in (1000, 2000) if value in samples)
                if levels == {1000, 2000} and not any(frame):
                    break
        assert len(delivered) >= 2 and levels == {1000, 2000}
        await lab.hass.loop.sock_sendto(phone.rtp_socket, packet(11, 2000, client.dialog.recv_format.payload_type), ("127.0.0.1", client.local_rtp_port))
        await wait_for(lambda: media.counters["drop_sequence"] == 1)
        assert b"".join(pcm) == struct.pack("<640h", *([1000] * 320 + [2000] * 320))
        with suppress(asyncio.TimeoutError):
            async with asyncio.timeout(.05):
                while True:
                    message = await ws.receive()
                    assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                    if message.type == WSMsgType.BINARY:
                        assert not any(decode_audio_frame(message.data))
        assert media.rtcp is not None and not media.rtcp.reporting_allowed
        assert client.audio_media.stream.rtcp_socket is prebound and prebound.fileno() == prebound_fd
        # Browser microphone still reaches the SIP peer while reports are off.
        while not phone.audio.empty():
            phone.audio.get_nowait()
        frame = struct.pack("<h", 3000) * (frame_audio.input_format.nominal_frame_bytes // 2)
        await ws.send_bytes(encode_audio_frame(frame))
        async with asyncio.timeout(2):
            while True:
                outbound, _arrived_at = await phone.audio.get()
                payload = rtp.parse_packet(outbound).payload
                if any(payload):
                    break
        assert rtp.parse_packet(outbound).payload
        assert 3000 in struct.unpack("!" + "h" * (len(payload) // 2), payload)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        # Exercise the actual SIP remote-offer transaction and ACK, including
        # parsed dialog policy, browser generation and unchanged descriptor.
        responses = asyncio.Queue()
        original_receive = phone.datagram_received
        def capture(raw, address):
            reply = sip.parse_message(raw)
            if reply.is_response and reply.header("CSeq").endswith(" INVITE"):
                responses.put_nowait(reply)
            else:
                original_receive(raw, address)
        monkeypatch.setattr(phone, "datagram_received", capture)
        sequence = 1
        async def commit(allowed):
            nonlocal sequence
            sequence += 1
            local_port = phone.transport.get_extra_info("sockname")[1]
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{local_port};branch=z9hG4bK-rtcp-{sequence};rport"),
                ("From", request.header("To") + ";tag=duplicate"), ("To", request.header("From")),
                ("Call-ID", request.header("Call-ID")), ("CSeq", f"{sequence} INVITE"),
                ("Contact", f"<sip:phone@127.0.0.1:{local_port}>"), ("Content-Type", "application/sdp")]
            offer = body.replace(b"b=RS:0\r\nb=RR:0\r\n", b"") if allowed else body
            target = sip.name_addr_uri(request.header("Contact"))
            phone.transport.sendto(sip.build_request("INVITE", target, headers, offer), phone.remote)
            async with asyncio.timeout(2):
                while True:
                    reply = await responses.get()
                    if reply.status_code >= 200:
                        break
            assert reply.status_code == 200
            ack_headers = [(key, value) for key, value in headers if key not in {"Content-Type", "CSeq", "To"}]
            ack_headers += [("To", reply.header("To")), ("CSeq", f"{sequence} ACK")]
            phone.transport.sendto(sip.build_request("ACK", target, ack_headers), phone.remote)
            await wait_for(lambda: client.dialog.audio_rtcp_allowed is allowed and media.contract.audio_rtcp_allowed is allowed)
        await commit(True)
        await wait_for(lambda: media.rtcp is not None and media.rtcp.transport is not None)
        owner = media.rtcp
        assert owner.bound_socket is prebound and client.audio_rtcp_socket is None
        transport = owner.transport
        await commit(False)
        await wait_for(lambda: not owner.reporting_allowed)
        owner.send_report(bye=True)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        await commit(True)
        await wait_for(lambda: owner.reporting_allowed)
        assert media.rtcp is owner and owner.transport is transport
        assert prebound.fileno() == prebound_fd
        owner.send_report()
        raw, _address = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), 2)
        assert raw[1] in {200, 201}
        await commit(False)
        await wait_for(lambda: not owner.reporting_allowed)
        assert frame_audio.document is frame_lease and frame_lease.current
        assert sip_leg.media.audio is media
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": endpoint.device_id,
                "call_id": call_id}, blocking=True, context=context)
        if ws is not None:
            await ws.close()
        await drain_tasks(tasks)
        await http.close()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), .05)
        assert prebound.fileno() == -1
        control.close()
        await lab.hass.async_block_till_done()
    assert frame_audio.closed and frame_lease.released.is_set()
    assert_call_resources_released(lab)




@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_incoming_uas_reinvite_bandwidth_updates_existing_browser_owner(
        queue_lab, card_accounts, aiohttp_client, hass_admin_user):
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core import sip
    from .document_media_test_inputs import document_context
    runtime = queue_lab
    card = await card_accounts("rtcp-uas-card")
    document_id = card.endpoint_id + "-owner"
    context = document_context(runtime.runtime, card.endpoint_id, document_id)
    assert context.user_id == hass_admin_user.id
    from homeassistant.helpers import entity_registry as er
    entity = er.async_get(runtime.hass).async_get_or_create("event", "voip_stack", "rtcp-uas-card-event",
        device_id=card.device_id, config_entry=runtime.hass.config_entries.async_entries("voip_stack")[0])
    card = runtime.runtime.endpoints.update(card.endpoint_id, entity_ids={entity.entity_id})
    caller, audio = await runtime.caller()
    control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    control.bind(("127.0.0.2", audio.getsockname()[1] + 1))
    control.setblocking(False)
    caller.audio_rtcp_min_interval = 5
    call_id, ws, answer = "", None, None
    @web.middleware
    async def authenticate(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)
    app = web.Application(middlewares=[authenticate])
    app["hass"] = runtime.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    try:
        assert await caller.invite(target=card.username, remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        answer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "answer", {
            "device_id": card.device_id, "call_id": call_id, "media_client_id": document_id},
            blocking=True, context=context))
        await wait_for(lambda: audio_ws_view._active_softphone_media_session(runtime.hass,
            card.endpoint_id, document_id=document_id, call_id=call_id) is not None)
        ws = await http.ws_connect("/api/voip_stack/ws?endpoint_id=" + card.endpoint_id
            + "&call_id=" + call_id + "&client_id=" + document_id)
        await ws.send_json({"type": "audio_ready"})
        await answer
        assert await caller.wait_for_final(timeout=3) == "in_call"
        media = audio_ws_view._active_softphone_media_session(runtime.hass,
            card.endpoint_id, document_id=document_id, call_id=call_id)
        assert media is not None
        session = runtime.calls.get_session(call_id)
        source_leg = session.legs[call_id]
        source_audio = source_leg.media.audio
        frame_audio = document_audio_port(find_document_participant(session, card.endpoint_id))
        assert media.frame_audio is frame_audio
        assert frame_audio.attachment.current
        await wait_for(lambda: source_audio.rtcp is not None and source_audio.rtcp.transport is not None)
        owner = source_audio.rtcp
        transport = owner.transport
        fd = transport.get_extra_info("socket").fileno()
        dialog = caller.dialog
        sequence = 100
        async def reoffer(allowed):
            nonlocal sequence
            sequence += 1
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:{caller.local_sip_port};branch=z9hG4bK-uas-rtcp-{sequence};rport"),
                ("From", f"<{dialog.local_uri}>;tag={caller.dialog_ids.local_tag}"),
                ("To", f"<{dialog.remote_uri}>;tag={dialog.remote_tag}"),
                ("Call-ID", call_id), ("CSeq", f"{sequence} INVITE"),
                ("Contact", f"<sip:source@127.0.0.2:{caller.local_sip_port}>"), ("Content-Type", "application/sdp")]
            body = dialog.local_sdp_body.replace("b=RS:0\r\n", "").replace("b=RR:0\r\n", "")
            if not allowed:
                body = body.replace("m=audio", "b=RS:0\r\nb=RR:0\r\nm=audio", 1)
            caller.transport.sendto(sip.build_request("INVITE", dialog.remote_target_uri, headers, body.encode()),
                ("127.0.0.1", runtime.runtime.transport_config["sip_port"]))
            async with asyncio.timeout(2):
                while True:
                    raw, _address = await caller.queue.get()
                    reply = sip.parse_message(raw)
                    if reply.is_response and reply.header("CSeq") == f"{sequence} INVITE" and reply.status_code >= 200:
                        break
            assert reply.status_code == 200
            from custom_components.voip_stack.core.sdp_parser import audio_rtcp_allowed
            assert audio_rtcp_allowed(reply.body) is allowed
            ack = [(key, value) for key, value in headers if key not in {"Content-Type", "CSeq"}]
            ack.append(("CSeq", f"{sequence} ACK"))
            caller.transport.sendto(sip.build_request("ACK", dialog.remote_target_uri, ack),
                ("127.0.0.1", runtime.runtime.transport_config["sip_port"]))
            await wait_for(lambda: source_audio.contract.audio_rtcp_allowed is allowed
                and owner.reporting_allowed is allowed)
        await reoffer(False)
        owner.send_report(bye=True)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(runtime.hass.loop.sock_recvfrom(control, 4096), .05)
        await reoffer(True)
        assert source_leg.media.audio is source_audio and source_audio.rtcp is owner
        assert media.frame_audio is frame_audio and owner.transport is transport
        assert transport.get_extra_info("socket").fileno() == fd
        owner.send_report()
        raw, _address = await asyncio.wait_for(runtime.hass.loop.sock_recvfrom(control, 4096), 2)
        assert raw[1] in {200, 201}
        await reoffer(False)
    finally:
        if answer is not None:
            if not answer.done():
                answer.cancel()
            await asyncio.gather(answer, return_exceptions=True)
        if call_id and runtime.calls.get_session(call_id) is not None:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": card.device_id, "call_id": call_id}, blocking=True, context=context)
        if ws is not None:
            await ws.close()
        await http.close()
        control.close()
        await runtime.hass.async_block_till_done()
    assert_call_resources_released(runtime)
