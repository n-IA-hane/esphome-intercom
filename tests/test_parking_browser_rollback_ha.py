"""A failed card pickup leaves the same parked SIP caller recoverable."""

import asyncio
import json
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack import audio_ws, audio_ws_view
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from .test_browser_logical_availability_ha import resources
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


class Browser:
    def __init__(self):
        self.ready, self.frames, self.messages = asyncio.Event(), asyncio.Queue(), asyncio.Queue()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    async def send_json(self, value):
        self.negotiation = value
        self.ready.set()

    async def send_bytes(self, value):
        self.frames.put_nowait(value)

    def force_close(self):
        self.closed = True
        self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE, data=None))

    async def close(self, **_kwargs):
        self.force_close()


async def measured_browser_duplex(runtime, endpoint_id):
    """Decode each direction at its receiver, over the real audio WS adapter."""
    peer = runtime.phones[0]
    media = audio_ws_view._active_softphone_media_session(runtime.hass, endpoint_id)
    assert media is not None
    browser = Browser()
    task = asyncio.create_task(audio_ws_view._run_audio_session(
        runtime.hass, browser, media, endpoint_id=endpoint_id))
    try:
        await asyncio.wait_for(browser.ready.wait(), 2)
        while not peer.audio.empty():
            peer.audio.get_nowait()
        rate, width, channels, frame_ms = browser.negotiation["tx_format"].split(":")
        assert width == "s16le"
        samples = round(int(rate) * float(frame_ms) / 1000 * int(channels))
        browser_pcm = audio_ws.encode_audio_frame(struct.pack("<h", -2345) * samples)
        for index in range(10):
            await runtime.hass.loop.sock_sendto(peer.rtp_socket,
                rtp.build_packet(rtp.RtpPacket(peer.payload_type, 1000 + index,
                    320000 + 320 * index, 0x9878, struct.pack("!h", 1234) * 320)),
                ("127.0.0.1", media.local_rtp_port))
            for _ in range(round(20 / float(frame_ms))):
                browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=browser_pcm))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            while True:
                pcm = audio_ws.decode_audio_frame(await browser.frames.get())
                values = struct.unpack(f"<{len(pcm) // 2}h", pcm)
                if values and abs(sum(values) / len(values) - 1234) < 20:
                    break
        received_at_browser = list(values[-16:])
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet((await peer.audio.get())[0])
                assert packet.payload_type == peer.payload_type
                values = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
                if values and abs(sum(values) / len(values) + 2345) < 20:
                    break
        return {"browser_decoded_tail": received_at_browser, "SIP_decoded_tail": list(values[-16:])}
    finally:
        browser.force_close()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("pickup_method", ["dial", "service"])
@pytest.mark.parametrize("failure", ["claim_rejected", "claim_exception", "caller_hangup"])
async def test_failed_browser_answer_preserves_audio_parking_and_allows_second_pickup(
    queue_lab, monkeypatch, tmp_path, pickup_method, failure,
):
    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="rollback-operator", username="rollback-operator",
        name="Operator", device_id="rollback-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(operator)
    runtime.runtime.softphone_presence[operator.endpoint_id] = 1
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    evidence = {"first_pickup_method": pickup_method, "failure": failure}

    def save():
        (tmp_path / "failed-browser-pickup-retry.json").write_text(json.dumps(evidence, indent=2) + "\n")

    async def pickup(method, slot):
        data = {"device_id": operator.device_id, "media_client_id": "rollback-browser"}
        if method == "dial":
            return await runtime.hass.services.async_call("voip_stack", "call",
                {**data, "destination": slot}, blocking=True)
        return await runtime.hass.services.async_call("voip_stack", "pickup",
            {**data, "slot": slot}, blocking=True, return_response=True)

    try:
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "before-park-browser",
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
        preanswered = runtime.calls.resource_for(call_id, "preanswered")
        rtcp_transport = rtcp_owner.transport
        ports = set(runtime.runtime.rtp_port_pool["used"])
        evidence["before"] = {"call_id": call_id, "generation": generation, "slot": result["slot"],
            "reserved_ports": sorted(ports), "claims": dict(session.endpoint_claims)}
        original_transition = runtime.calls.transition
        failure_injected = False

        def reject_first_browser_answer(target, *args, **kwargs):
            nonlocal failure_injected
            if (not failure_injected and target == call_id
                    and kwargs.get("owner") == "ha_softphone" and kwargs.get("state") == "in_call"):
                failure_injected = True
                if failure == "claim_exception":
                    raise RuntimeError("injected answer claim failure")
                if failure == "caller_hangup":
                    runtime.phones[0].remote_hangup()
                return None
            return original_transition(target, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(runtime.calls, "transition", reject_first_browser_answer)
            with pytest.raises(ServiceValidationError):
                await pickup(pickup_method, result["slot"])
        evidence["after_failed_answer"] = {"fault_reached": failure_injected,
            "live": session.live, "owner": session.owner, "state": session.state,
            "slot_present": result["slot"] in lot.calls,
            "same_preanswered": runtime.calls.resource_for(call_id, "preanswered") is preanswered,
            "same_media": application.media is media, "RTP_closed": transport.is_closing(),
            "RTCP_closed": rtcp_owner.closed, "reserved_ports": sorted(runtime.runtime.rtp_port_pool["used"])}
        save()
        assert failure_injected, "The injected boundary must be the real browser answer claim"
        if failure == "caller_hangup":
            await wait_until(lambda: not runtime.calls.sessions)
            assert not lot.calls and not runtime.calls.endpoint_claims_snapshot()
            assert resources(runtime)["call_scoped_quiescent"]
            assert not any(resources(runtime)["resource_counts"].values())
            evidence["caller_hangup_cleanup"] = resources(runtime)
            save()
            return
        assert session.live and session.owner == "parking" and session.state == "in_call"
        assert session.generation == generation and session.call_id == call_id
        assert lot.calls[result["slot"]].session is session and lot.calls[result["slot"]].claim is None
        assert runtime.calls.resource_for(call_id, "preanswered") is preanswered
        assert application.media is media and runtime.calls.resource_for(call_id, "relay") is media
        assert media.transport is transport and not transport.is_closing()
        assert media.reservation is reservation and runtime.runtime.rtp_port_pool["used"] == ports
        assert media.rtcp is rtcp_owner and rtcp_owner.transport is rtcp_transport
        assert not rtcp_owner.closed and not rtcp_transport.is_closing()
        assert not runtime.phones[0].bye.is_set() and source_client.dialog_ids == source_ids
        assert not runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        await pickup("service" if pickup_method == "dial" else "dial", result["slot"])
        assert session.live and session.owner == "ha_softphone" and not lot.calls
        assert source_client.dialog_ids == source_ids
        assert session.generation == generation and session.call_id == call_id
        evidence["second_pickup"] = await measured_browser_duplex(runtime, operator.endpoint_id)
        runtime.phones[0].remote_hangup()
        await wait_until(lambda: not runtime.calls.sessions)
        assert resources(runtime)["call_scoped_quiescent"]
        assert not any(resources(runtime)["resource_counts"].values())
        evidence["cleanup"] = resources(runtime)
        save()
    finally:
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, TerminationIntent("test_cleanup"))
