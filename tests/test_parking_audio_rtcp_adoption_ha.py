"""Audio-only HA-requested pickup adopts the retained RTP and RTCP owners."""
import asyncio
import json
import struct

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.parking_lot import ParkingError
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from .test_browser_logical_availability_ha import resources
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def measured_duplex(runtime, relay):
    """Independent SIP sockets send distinct PCM and decode opposite payloads."""
    peers = runtime.phones
    for peer in peers:
        while not peer.audio.empty():
            peer.audio.get_nowait()
    for index in range(10):
        for side, peer, sample, ssrc in (
            ("left", peers[0], 2310, 0x840001),
            ("right", peers[1], -1230, 0x840002),
        ):
            clock = 320
            packet = rtp.build_packet(rtp.RtpPacket(peer.payload_type, 100 + index,
                (100 + index) * clock, ssrc, struct.pack("!h", sample) * clock))
            await runtime.hass.loop.sock_sendto(peer.rtp_socket, packet,
                ("127.0.0.1", getattr(relay, side + "_port")))
        await asyncio.sleep(.02)
    evidence = []
    for peer, expected in ((peers[0], -1230), (peers[1], 2310)):
        found = None
        async with asyncio.timeout(2):
            while found is None:
                packet = rtp.parse_packet((await peer.audio.get())[0])
                assert packet.payload_type == peer.payload_type
                assert len(packet.payload) == 640
                samples = struct.unpack("!320h", packet.payload)
                if all(abs(sample - expected) <= 1 for sample in samples[-64:]):
                    found = {"expected_pcm_s16": expected, "decoded_tail": list(samples[-16:]),
                        "payload_type": packet.payload_type, "samples": len(samples)}
        evidence.append(found)
    return evidence


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("outcome", ["answer", "reject", "cancel"])
async def test_audio_only_HA_pickup_adopts_same_RTCP_and_RTP_owners(queue_lab, tmp_path, outcome):
    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="audio-pickup-operator", username="audio-pickup-operator",
        name="Operator", device_id="audio-pickup-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(operator)
    runtime.runtime.softphone_presence[operator.endpoint_id] = 1
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    receipt = {"outcome": outcome, "RTCP_interval": runtime.runtime.transport_config["audio_rtcp_min_interval"]}
    pickup = None
    def save():
        (tmp_path / "audio-pickup-owner-witness.json").write_text(json.dumps(receipt, indent=2) + "\n")
    try:
        assert receipt["RTCP_interval"] == 5
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "audio-pickup-owner-client",
        }, blocking=True)
        call_id = runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
        session = runtime.calls.get_session(call_id)
        generation = session.generation
        source_client = runtime.calls.sip_client_for(call_id)
        source_ids = source_client.dialog_ids
        result = await runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
        }, blocking=True, return_response=True)
        lot = get_parking_lot(runtime.hass)
        application = runtime.calls.resource_for(call_id, "parking")
        media = application.media
        assert media.video_relay is None
        transport, reservation, rtcp_owner = media.transport, media.reservation, media.rtcp
        assert rtcp_owner is not None and rtcp_owner.minimum_interval == 5
        rtcp_transport = rtcp_owner.transport
        rtcp_socket = rtcp_transport.get_extra_info("socket")
        ports = tuple(reservation.ports)
        receipt["before"] = {"call_id": call_id, "generation": generation,
            "RTP_port": media.local_rtp_port, "RTCP_port": rtcp_owner.local_port,
            "RTCP_owner_id": id(rtcp_owner), "RTP_transport_id": id(transport),
            "RTCP_transport_id": id(rtcp_transport), "RTCP_fd": rtcp_socket.fileno(),
            "reserved_ports": ports, "session_claims": dict(session.endpoint_claims)}
        save()
        if outcome != "answer":
            target = runtime.phones[1]
            target.auto_answer = False
            pickup = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": result["slot"], "answer_timeout": 3,
            }, blocking=True, return_response=True))
            await asyncio.wait_for(target.invited.wait(), 3)
            assert lot.calls[result["slot"]].session is session
            assert application.media is media and media.transport is transport
            assert media.rtcp is rtcp_owner and rtcp_owner.transport is rtcp_transport
            if outcome == "reject":
                target.final_status = 486
                target.answer()
                with pytest.raises(ParkingError):
                    await asyncio.wait_for(pickup, 4)
            else:
                pickup.cancel()
                await asyncio.gather(pickup, return_exceptions=True)
            assert session.live and session.owner == "parking"
            assert lot.calls[result["slot"]].claim is None
            assert application.media is media and media.transport is transport and not transport.is_closing()
            assert media.rtcp is rtcp_owner and rtcp_owner.transport is rtcp_transport
            assert not rtcp_transport.is_closing() and not rtcp_owner.closed
            assert session.generation == generation and source_client.dialog_ids == source_ids
            assert set(session.endpoint_claims) == {"bedroom0"}
            receipt["after_rollback"] = {"slot": result["slot"], "owner": session.owner,
                "generation": session.generation, "claims": dict(session.endpoint_claims),
                "RTCP_owner_id": id(media.rtcp), "RTP_transport_id": id(media.transport),
                "RTCP_transport_id": id(rtcp_owner.transport)}
            save()
            target.auto_answer, target.final_status = True, 200
            target.invited.clear()
        await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": result["slot"], "answer_timeout": 3,
        }, blocking=True, return_response=True)
        assert session.live and session.owner == "bridge" and session.generation == generation
        assert source_client.dialog_ids == source_ids and not lot.calls
        relay = runtime.calls.resource_for(call_id, "relay")
        assert relay.left_transport is transport and relay.audio_rtcp["left"] is rtcp_owner
        assert rtcp_owner.transport is rtcp_transport and rtcp_socket.fileno() == receipt["before"]["RTCP_fd"]
        assert tuple((relay.left_port, relay.right_port)) == ports
        assert runtime.runtime.rtp_port_pool["used"] == set(ports)
        assert len([r for r in session.resources if r.name == "audio_rtcp:" + str(relay.left_port)]) == 1
        receipt["after_pickup"] = {"owner": session.owner, "generation": session.generation,
            "RTCP_owner_id": id(relay.audio_rtcp["left"]), "RTP_transport_id": id(relay.left_transport),
            "RTCP_transport_id": id(rtcp_owner.transport), "RTCP_fd": rtcp_socket.fileno(),
            "reserved_ports": sorted(runtime.runtime.rtp_port_pool["used"]),
            "claims": dict(session.endpoint_claims)}
        receipt["duplex_PCM"] = await measured_duplex(runtime, relay)
        save()
        runtime.phones[0].remote_hangup()
        await wait_until(lambda: not runtime.calls.sessions)
        assert rtcp_owner.closed and transport.is_closing() and rtcp_transport.is_closing()
        assert resources(runtime)["call_scoped_quiescent"]
        assert not any(resources(runtime)["resource_counts"].values())
        receipt["cleanup"] = resources(runtime)
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "audio-pickup-next-client",
        }, blocking=True)
        next_id = runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        assert next_id and next_id != call_id
        await wait_until(lambda: runtime.calls.get_session(next_id).state == "in_call")
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": operator.device_id, "call_id": next_id,
        }, blocking=True)
        await wait_until(lambda: not runtime.calls.sessions)
        receipt["subsequent_call"] = {"call_id": next_id, "connected_and_cleaned": True}
        assert not any(resources(runtime)["resource_counts"].values())
        save()
    except BaseException as error:
        receipt["error"] = type(error).__name__ + ": " + str(error)
        save()
        raise
    finally:
        if pickup is not None and not pickup.done():
            pickup.cancel()
            await asyncio.gather(pickup, return_exceptions=True)
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, TerminationIntent("test_cleanup"))
        assert not runtime.runtime.rtp_port_pool.get("used")
