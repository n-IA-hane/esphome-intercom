"""Full accepted contracts on permanent conference participants, over real SIP/UDP."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
import json
import os
import subprocess
import re
import struct
from pathlib import Path

import pytest

from custom_components.voip_stack.ha.composition.conference import conference_manager
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_automation_originate_ha import assert_call_resources_released
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha

async def duplex(runtime, caller, audio, phone, phase):
    source = struct.pack("!320h", *([1200 + phase] * 320))
    reply = struct.pack("!320h", *([2400 + phase] * 320))
    peer_port = int(re.search(rb"m=audio (\d+)", phone.invites[-1].body)[1])
    async def send():
        for index in range(12):
            for sock, port, pt, payload, ssrc in (
                (audio, caller.dialog.remote_rtp_port, caller.dialog.send_format.payload_type, source, 0x51554555),
                (phone.rtp_socket, peer_port, phone.payload_type, reply, 0x4147454E),
            ):
                packet = rtp.RtpPacket(pt, 100 + phase * 100 + index,
                    32000 + phase * 32000 + index * 320, ssrc, payload)
                await runtime.hass.loop.sock_sendto(sock, rtp.build_packet(packet), ("127.0.0.1", port))
            await asyncio.sleep(.02)
    async def hear_phone():
        async with asyncio.timeout(3):
            while True:
                raw, _ = await phone.audio.get()
                if len(raw) >= 12 and raw[0] >> 6 == 2 and rtp.parse_packet(raw).payload == source:
                    return
    async def hear_caller():
        async with asyncio.timeout(3):
            while True:
                raw = await runtime.hass.loop.sock_recv(audio, 4096)
                if len(raw) >= 12 and raw[0] >> 6 == 2 and rtp.parse_packet(raw).payload == reply:
                    return
    sending = asyncio.create_task(send())
    try:
        await asyncio.gather(hear_phone(), hear_caller())
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)

@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("route", ["direct", "conference"])
async def test_compatible_audio_hold_uses_live_media_owner(queue_lab, route, tmp_path):
    runtime = queue_lab
    room_name = "ArchitectureConference"
    if route == "conference":
        runtime.roster.append(RosterEntry("architecture-conference", name=room_name, ha_bridge=True,
            metadata={"group_type": "conference", "members": ["source", "bedroom0"],
                      "ring_members": ["bedroom0"]}))
        runtime.runtime.directory.replace(runtime.roster)
    caller, audio = await runtime.caller()
    info = {"route": route, "base": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1], text=True).strip(), "responses": []}
    status = None
    try:
        result = await caller.invite(target=room_name if route == "conference" else "bedroom0",
            remote_host="127.0.0.1", remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        if route == "conference":
            manager = conference_manager(runtime.hass, local_ip="127.0.0.1")
            await wait_until(lambda: len(manager.rooms[room_name].legs) == 2)
            ringing = runtime.calls.task_for(caller.dialog_ids.call_id, "conference_ringing")
            if ringing is not None:
                await asyncio.wait_for(asyncio.shield(ringing), 3)
        else:
            await wait_for_bridge(runtime, caller.dialog_ids.call_id)
        await duplex(runtime, caller, audio, runtime.phones[0], phase=0)
        info["two_way_pcm_before"] = True
        previous = caller.dialog
        offer = previous.local_sdp_body.replace("a=sendrecv", "a=sendonly")
        assert "a=sendonly" in offer and "m=video" not in offer
        info["original_offer"] = previous.local_sdp_body
        info["hold_offer_template"] = offer
        def capture(message):
            if message is not None:
                info["responses"].append({"status": message.status_code, "reason": message.reason,
                    "body": message.body.decode(errors="replace")})
        candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=0,
            video_formats=(), video_direction="inactive", session_refresh=True,
            offer_template=offer, timeout=3, response_callback=capture)
        status = caller.last_sip_status_code
        info["hold_status"] = status
        info["candidate_created"] = candidate is not None
        info["dialog_survived"] = caller.dialog is not None
        if candidate is not None:
            assert caller.commit_prepared_reinvite(previous, candidate)
            # A following offer must not race the UAS's asynchronous media commit.
            # Synchronize on that real owner, not on an artificial sleep.
            listener = _integration_services(runtime.hass).get("udp_listener").udp_server.endpoint
            await wait_until(lambda: listener.active_dialogs[caller.dialog_ids.call_id].renegotiations >= 1)
            resume = await caller.async_prepare_video_reinvite(local_video_rtp_port=0,
                video_formats=(), video_direction="inactive", session_refresh=True,
                offer_template=previous.local_sdp_body, timeout=3, response_callback=capture)
            assert resume is not None and caller.commit_prepared_reinvite(candidate, resume)
            await wait_until(lambda: listener.active_dialogs[caller.dialog_ids.call_id].renegotiations >= 2)
        else:
            assert caller.dialog is previous
        await duplex(runtime, caller, audio, runtime.phones[0], phase=1)
        info["two_way_pcm_after_resume_or_refusal"] = True
    finally:
        await caller.terminate()
        runtime.phones[0].remote_hangup()
        await wait_until(lambda: not runtime.calls.sessions)
        assert_call_resources_released(runtime)
        info["resources_released"] = True
        evidence = Path(os.environ["VOIP_AUDIT_EVIDENCE_DIR"]) if "VOIP_AUDIT_EVIDENCE_DIR" in os.environ else tmp_path
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / (route + "-reinvite.json")).write_text(json.dumps(info, indent=2) + "\n")
    assert status == 200, f"A compatible audio hold in {route} must be accepted; actual SIP {status}"


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("changed_leg", ["incoming", "outgoing"])
async def test_conference_reoffer_applies_audio_endpoint_clock_dtmf_rtcp_and_duplex_pcm(queue_lab, tmp_path, monkeypatch, changed_leg):
    """A real 200 changes every audio field before any new peer packet arrives."""
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
    from .sip_peer_sockets import bind_media_pair

    runtime = queue_lab
    room_name = "Full media conference"
    runtime.roster.append(RosterEntry("full-media-conference", name=room_name, ha_bridge=True,
        metadata={"group_type": "conference", "members": ["source", "bedroom0"], "ring_members": ["bedroom0"]}))
    runtime.runtime.directory.replace(runtime.roster)
    caller, old_audio = await runtime.caller()
    new_audio, new_control = bind_media_pair()
    collected = []
    remove_dtmf = runtime.hass.bus.async_listen(SIP_DTMF_EVENT, lambda event: collected.append(dict(event.data)))
    control = None
    info = {"base": subprocess.check_output(["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).resolve().parents[1], text=True).strip()}
    try:
        result = await caller.invite(target=room_name, remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        manager = conference_manager(runtime.hass, local_ip="127.0.0.1")
        await wait_until(lambda: len(manager.rooms[room_name].legs) == 2)
        room = manager.rooms[room_name]
        ringing = runtime.calls.task_for(caller.dialog_ids.call_id, "conference_ringing")
        if ringing is not None:
            await asyncio.wait_for(asyncio.shield(ringing), 3)
        await duplex(runtime, caller, old_audio, runtime.phones[0], phase=0)
        phone = runtime.phones[0]
        member = (room.legs[caller.dialog_ids.call_id] if changed_leg == "incoming"
            else next(item for item in room.legs.values()
                if item.control.application.driver.client is not None))
        leg = member.media
        driver = member.control.application.driver
        client = driver.client
        assert driver.leg.media.audio is leg
        assert member.control.application.commit_receipt.current
        if client is not None:
            assert member.session.legs[client.dialog_ids.call_id] is driver.leg
        transport = leg.transport
        binding = (leg, leg.stream, leg.stream.rtp_socket.fileno(),
            leg.stream.rtcp_socket.fileno(), leg.stream.rtcp_transport, leg.stream.lease, leg.sender)
        previous_generation = leg.media_generation
        previous_ssrc = leg.sender.ssrc
        previous = caller.dialog if changed_leg == "incoming" else client.dialog
        # This independent UA changes its actual advertised wire contract, not
        # a fake room object. A new PT avoids remapping an established RTP PT.
        caller.supported_send_formats = [AudioFormat(48000, "s16le", 1, 10), AudioFormat(16000, "s16le", 1, 20)]
        caller.supported_recv_formats = list(caller.supported_send_formats)
        new_port, control_port = new_audio.getsockname()[1], new_control.getsockname()[1]
        offer = ("v=0\r\no=- 2 2 IN IP4 127.0.0.1\r\ns=Full contract\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {new_port} RTP/AVP 112 126\r\na=rtpmap:112 L16/48000/1\r\n"
            "a=rtpmap:126 telephone-event/8000\r\na=fmtp:126 0-15\r\n"
            f"a=rtcp:{control_port} IN IP4 127.0.0.1\r\na=ptime:10\r\na=maxptime:10\r\na=sendrecv\r\n")
        replies = []
        if changed_leg == "incoming":
            candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=0,
                video_formats=(), video_direction="inactive", session_refresh=True,
                offer_template=offer, timeout=3,
                response_callback=lambda response: replies.append(response) if response is not None else None)
            assert candidate is not None and caller.last_sip_status_code == 200
            assert caller.commit_prepared_reinvite(previous, candidate)
        else:
            # The invited endpoint is an independent UDP UA. Its offer reaches
            # SipCallClient's remote-offer callback, not the inbound SIP server.
            response_queue = asyncio.Queue()
            original_receive = phone.datagram_received

            def receive(raw, address):
                response = sip.parse_message(raw)
                if response.is_response and response.header("CSeq") == "400 INVITE":
                    replies.append(response)
                    response_queue.put_nowait(response)
                original_receive(raw, address)

            monkeypatch.setattr(phone, "datagram_received", receive)
            ids = client.dialog_ids
            port = phone.transport.get_extra_info("sockname")[1]
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-full-conference;rport"),
                ("From", f"<{previous.remote_uri}>;tag={ids.remote_tag}"),
                ("To", f"<{previous.local_uri}>;tag={ids.local_tag}"), ("Call-ID", previous.call_id),
                ("CSeq", "400 INVITE"), ("Contact", f"<sip:bedroom@127.0.0.1:{port}>"),
                ("Content-Type", "application/sdp")]
            phone.transport.sendto(sip.build_request("INVITE", previous.local_uri, headers, offer.encode()), phone.remote)
            async with asyncio.timeout(3):
                while True:
                    response = await response_queue.get()
                    if response.status_code >= 200:
                        break
            assert response.status_code == 200
            ack = [(key, value) for key, value in headers if key not in {"CSeq", "Content-Type"}]
            ack.append(("CSeq", "400 ACK"))
            phone.transport.sendto(sip.build_request("ACK", previous.local_uri, ack), phone.remote)
        info.update(offer=offer, changed_leg=changed_leg,
            responses=[{"status": item.status_code, "sdp": item.body.decode(errors="replace")} for item in replies])
        await wait_until(lambda: leg.media_generation == previous_generation + 1)
        assert (member.media, leg.stream, leg.stream.rtp_socket.fileno(),
            leg.stream.rtcp_socket.fileno(), leg.stream.rtcp_transport, leg.stream.lease, leg.sender) == binding
        assert leg.transport is transport
        assert leg.remote_host == leg.contract.remote_rtp_host == "127.0.0.1"
        assert leg.remote_port == new_port
        assert str(getattr(leg.contract, "signaling_host", "") or getattr(leg.contract, "source_host", "")) == ("127.0.0.2" if changed_leg == "incoming" else "127.0.0.1")
        assert leg.attachment is member.attachment and member.attachment.current
        assert leg.encoder.fmt.payload_type == leg.receiver.selected_format.payload_type == 112
        assert leg.encoder.fmt.rtp_clock_rate == leg.receiver.selected_format.rtp_clock_rate == 48000
        # The peer requested 10 ms from HA. Read HA's independent receive
        # preference from the 200 seen by the wire peer in each dialog.
        assert leg.encoder.fmt.frame_ms == leg.encoder.fmt.max_frame_ms == 10
        answer = next(message.body for message in replies if message.status_code == 200)
        receive_ptime = int(re.search(rb"(?m)^a=ptime:(\d+)\r$", answer)[1])
        assert receive_ptime == (10 if changed_leg == "incoming" else 20)
        assert leg.receiver.selected_format.frame_ms == receive_ptime
        assert leg.dtmf_decoder.formats[126].sample_rate == 8000
        control = leg.rtcp
        assert control is not None and control.remote_port == control_port
        assert control.clock_rate == 48000 and control.reporting_allowed
        assert control.minimum_interval == leg.contract.audio_rtcp_min_interval
        assert control.transport is not None
        # The mixer must send to the accepted destination BEFORE new inbound
        # audio can teach it a different symmetric RTP address.
        async def read_old_destination():
            return (await runtime.hass.loop.sock_recv(old_audio, 65535) if changed_leg == "incoming"
                else (await phone.audio.get())[0])

        if changed_leg == "incoming":
            while True:
                try:
                    old_audio.recv(65535)
                except BlockingIOError:
                    break
        else:
            while not phone.audio.empty():
                phone.audio.get_nowait()
        packets = [rtp.parse_packet(await asyncio.wait_for(runtime.hass.loop.sock_recv(new_audio, 65535), 2))
            for _ in range(3)]
        assert {packet.payload_type for packet in packets} == {112}
        assert {len(packet.payload) for packet in packets} == {960}
        assert [(b.timestamp - a.timestamp) & 0xFFFFFFFF for a, b in zip(packets, packets[1:])] == [480, 480]
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(read_old_destination(), .05)
        peer_port = (int(re.search(rb"m=audio (\d+)", phone.invites[-1].body)[1])
            if changed_leg == "incoming" else caller.dialog.remote_rtp_port)
        peer_socket = phone.rtp_socket if changed_leg == "incoming" else old_audio
        peer_payload = phone.payload_type if changed_leg == "incoming" else caller.dialog.send_format.payload_type
        while not phone.audio.empty():
            phone.audio.get_nowait()

        async def produce():
            for index in range(40):
                # A 10 ms packet is within HA's independent receive envelope
                # and fits the RTP MTU in either dialog.
                raw = rtp.build_packet(rtp.RtpPacket(112, 1000 + index, index * 480, 0x11112222,
                    struct.pack("!480h", *([1234] * 480))))
                await runtime.hass.loop.sock_sendto(new_audio, raw, ("127.0.0.1", leg.local_port))
                if index % 2 == 0:
                    raw = rtp.build_packet(rtp.RtpPacket(peer_payload, 2000 + index // 2,
                        index * 160, 0x33334444, struct.pack("!320h", *([2345] * 320))))
                    await runtime.hass.loop.sock_sendto(peer_socket, raw, ("127.0.0.1", peer_port))
                await asyncio.sleep(.01)

        async def heard(sock, expected, peer=False):
            async with asyncio.timeout(3):
                while True:
                    raw = ((await phone.audio.get())[0] if changed_leg == "incoming"
                        else await runtime.hass.loop.sock_recv(old_audio, 65535)) if peer else await runtime.hass.loop.sock_recv(sock, 65535)
                    packet = rtp.parse_packet(raw)
                    values = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                    key = "phone" if peer else "source"
                    observations = info.setdefault("wire_samples", {}).setdefault(key, [])
                    if len(observations) < 8 or (any(values) and not any(row["peak"] for row in observations)):
                        observations.append({"pt": packet.payload_type, "size": len(packet.payload),
                            "peak": max(map(abs, values), default=0), "tail": list(values[-5:])})
                    if values and all(abs(value - expected) <= 3 for value in values[-80:]):
                        return

        producing = asyncio.create_task(produce())
        try:
            await asyncio.gather(heard(new_audio, 2345), heard(None, 1234, True))
        finally:
            if producing.done() and not producing.cancelled():
                producing.result()
            producing.cancel()
            await asyncio.gather(producing, return_exceptions=True)
        event = rtp.build_packet(rtp.RtpPacket(126, 5000, 80000, 0x55556666,
            bytes([5, 0x80, 0, 160]), marker=True))
        await runtime.hass.loop.sock_sendto(new_audio, event, ("127.0.0.1", leg.local_port))
        await wait_until(lambda: any(item.get("digit") == "5" for item in collected))
        control.send_report()
        from custom_components.voip_stack.core.video_rtcp import parse_compound
        retired_sender = False
        async with asyncio.timeout(2):
            while True:
                report = await runtime.hass.loop.sock_recv(new_control, 4096)
                assert report[1] in {200, 201}
                sender = struct.unpack_from("!I", report, 4)[0]
                if sender == leg.sender.ssrc:
                    break
                # Changing the RTP clock retires the old SSRC with a BYE.
                # That final report may already be queued on the new target.
                assert sender == previous_ssrc
                assert any(item.packet_type == 203 and struct.unpack_from("!I", item.payload)[0] == previous_ssrc
                    for item in parse_compound(report))
                retired_sender = True
        info.update(two_way_pcm=True, old_port_silent=True, rtp_payload_type=112, audio_clock=48000,
            send_ptime_ms=10, receive_ptime_ms=receive_ptime, dtmf_clock=8000, dtmf_received="5", rtcp_target=control_port,
            applied_generation=leg.media_generation, retired_sender_bye=retired_sender)
    finally:
        remove_dtmf()
        info["room_snapshot"] = room.snapshot() if "room" in locals() else None
        await caller.terminate()
        runtime.phones[0].remote_hangup(cseq=401)
        await wait_until(lambda: not runtime.calls.sessions)
        assert_call_resources_released(runtime)
        if control is not None:
            assert control.closed and control.transport is None
        new_audio.close()
        new_control.close()
        evidence = Path(os.environ["VOIP_AUDIT_EVIDENCE_DIR"]) if "VOIP_AUDIT_EVIDENCE_DIR" in os.environ else tmp_path
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / f"conference-full-contract-{changed_leg}.json").write_text(json.dumps(info, indent=2) + "\n")
