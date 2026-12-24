"""One-way door video survives an automation menu and an agent account fork."""

import asyncio
import socket
import pytest
from homeassistant.helpers.script import Script
from homeassistant.helpers.trigger import TriggerConfig
from custom_components.voip_stack import trigger
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_queue_call_ha import queue_lab as queue_lab, lab as lab, trunks as trunks, wait_until, wait_for_bridge
from .test_native_blind_transfer_handoff_ha import attach_video_peer
from .test_automation_originate_ha import register_shared_phone, PHONE_CAPABILITIES

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("mode", ["sendonly", "early", "refused", "audio", "inactive"])
async def test_sendonly_door_video_reaches_both_registered_queue_contacts(queue_lab, monkeypatch, mode):
    lab = queue_lab
    lab.runtime.transport_config["video_transcoding_enabled"] = True
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    for phone in lab.phones:
        phone.auto_answer = False
        phone.capabilities = PHONE_CAPABILITIES + (
            b"m=video 0 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
            b"a=fmtp:103 profile-level-id=42801f;packetization-mode=1\r\na=recvonly\r\n")
    await register_shared_phone(lab, 0, network=True, peer=lab.phones[1])
    lab.roster.append(RosterEntry("Entry menu", extension="999",
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30}))
    lab.runtime.directory.replace(lab.roster)
    menu = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": "Entry menu"}))
    script = Script(lab.hass, [{"action": "voip_stack.forward",
        "data": {"destination": "401", "on_failure": "terminate"}}], "Entry menu", "automation")
    detach = await menu.async_attach_runner(lambda payload, _, context: lab.hass.async_create_task(
        script.async_run({"trigger": payload}, context)))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        attach_video_peer(monkeypatch, lab.phones[1], receiver, "H264", "recvonly", [], 405)
        listener = None
        video.bind(("127.0.0.2", 0))
        direction = "inactive" if mode == "inactive" else "sendonly"
        fmt = sdp.RtpVideoFormat(payload_type=103, profile_level_id="42800d", packetization_mode=1,
                                 level_asymmetry_allowed=False, direction=direction)
        audio = (sdp.RtpPcmFormat(9, "G722", 8000, 1, 20),)
        client, _ = await lab.caller(local_video_rtp_port=video.getsockname()[1],
            video_formats=() if mode == "audio" else (fmt,), video_direction=direction, generic_video_relay=True,
            supported_send_rtp_formats=audio, supported_recv_rtp_formats=audio)
        try:
            result = await client.invite(target="999", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if result == "ringing":
                result = await client.wait_for_final(timeout=3)
            assert result == "in_call"
            await asyncio.wait_for(asyncio.gather(*(p.invited.wait() for p in lab.phones)), 3)
            for phone in lab.phones:
                formats = sdp.offered_video_formats(phone.invites[0].body)
                if mode in {"inactive", "audio"}:
                    assert not formats
                else:
                    assert any(f.direction == "sendonly" and f.encoding == "H264"
                               and f.packetization_mode == 1 and f.profile_level_id == "42800d"
                               for f in formats), phone.invites[0].body

            # A 32x32 red Baseline IDR (libx264, level 1.3), split into
            # independent single-NAL packets before the final ACK is sent.
            bootstrap = (
                bytes.fromhex("6742800dda25b0110000030001000003000a8f142aa0"),
                bytes.fromhex("68ce0fc8"),
                bytes.fromhex("6588843a118a000218f1c00040f63800087949d75e"),
            )
            early = []
            if mode == "early":
                from custom_components.voip_stack.drivers.sip.sip_server_dialogs import SipServerDialogs
                transaction = SipServerDialogs._run_client_transaction

                async def delay_ack(endpoint, **kwargs):
                    response = await transaction(endpoint, **kwargs)
                    if kwargs["method"] == "INVITE" and kwargs["ids"].call_id == client.dialog_ids.call_id:
                        assert response.status_code == 200
                        from custom_components.voip_stack.core import sip
                        offer = sdp.parse_video_sdp(sip.parse_message(kwargs["raw"]).body)
                        assert offer["direction"] == "recvonly"
                        mapping = sdp.offered_video_formats(response.body)[0]
                        for index, nal in enumerate(bootstrap):
                            data = rtp.build_packet(rtp.RtpPacket(mapping.payload_type, 100 + index,
                                90000, 12345, nal, marker=index == 2))
                            video.sendto(data, ("127.0.0.1", offer["media_port"]))
                            early.append(data)
                        await asyncio.sleep(.03)
                    return response

                monkeypatch.setattr(SipServerDialogs, "_run_client_transaction", delay_ack)

            async def accept_offer(_previous, updated, _method):
                async def commit():
                    assert updated.local_video_rtp_port == video.getsockname()[1]
                return commit

            if mode != "refused":
                client.on_media_update = accept_offer
            listener = asyncio.create_task(client.wait_for_dialog_termination())
            lab.phones[1].answer()
            call_id = client.dialog_ids.call_id
            await wait_for_bridge(lab, call_id)
            relay = lab.calls.resource_for(call_id, "relay")
            await asyncio.wait_for(relay.video_upgrade.wait(), 3)
            assert relay.connected
            if mode not in {"sendonly", "early"}:
                assert relay.video_relay is None
                return
            assert relay.video_relay is not None
            assert client.dialog.local_video_direction == "sendonly"
            if mode == "early":
                assert len(early) == 3
                received = []
                async with asyncio.timeout(1):
                    while len(received) < len(bootstrap):
                        raw = await lab.hass.loop.sock_recv(receiver, 2048)
                        if raw[4:8] == bytes.fromhex("2112a442"):
                            continue
                        received.append(rtp.parse_packet(raw))
                assert [p.payload for p in received] == list(bootstrap)
                assert [p.sequence for p in received] == [100, 101, 102]
                return
            # Check delivery on the selected wire, including the actual RTP
            # address negotiated when the source accepted the new offer.
            payload = bytes.fromhex("658884000af26280")
            for seq in range(5):
                packet = rtp.RtpPacket(client.dialog.send_video_format.payload_type, seq,
                    seq * 9000, 12345, payload, marker=True)
                video.sendto(rtp.build_packet(packet),
                    (client.dialog.remote_video_rtp_host, client.dialog.remote_video_rtp_port))
                await asyncio.sleep(.01)
            async with asyncio.timeout(2):
                while True:
                    raw = await lab.hass.loop.sock_recv(receiver, 2048)
                    if raw[4:8] == bytes.fromhex("2112a442"):  # STUN priming
                        continue
                    assert rtp.parse_packet(raw).payload == payload
                    break
        finally:
            detach()
            await client.terminate()
            if listener is not None:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
            await wait_until(lambda: not lab.calls.sessions)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
