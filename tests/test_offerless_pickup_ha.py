"""An offerless UDP picker adopts its already admitted participation exactly."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import json
import re
import socket
import struct

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.native_document_test_inputs import (
    answer_call,
    exchange_incoming_sip_pcm,
    until,
)
from tests.test_group_pickup_regressions_ha import prepare_browser_group
from tests.test_trunk_calls_ha import lab as lab, sip_test_account, trunks as trunks

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("mode", ["directed", "parking"])
async def test_offerless_udp_pickup_keeps_admitted_leg_and_advertised_socket(
    trunks, hass_admin_user, monkeypatch, tmp_path, mode,
):
    """The ACK joins C1 using C2's exact Leg, driver and prebound media socket."""
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={
        **entry.data,
        "parking": {**entry.data["parking"], "enabled": True},
    })
    from .test_automation_originate_ha import refresh_shared_phone
    await refresh_shared_phone(runtime, 0)
    account = sip_test_account(runtime, "bedroom0")
    peer = runtime.phones[0]
    picker = SipCallClient(
        local_ip="127.0.0.1",
        local_name="Offerless pickup peer",
        local_uri_user=account.username,
        username=account.username,
        password=account.password,
        local_sip_port=0,
        local_rtp_port=peer.rtp_socket.getsockname()[1],
        supported_send_formats=[AudioFormat(16000, frame_ms=20)],
        supported_recv_formats=[AudioFormat(16000, frame_ms=20)],
        codec_policy=CodecPolicy(audio=("L16",)),
    )
    protocol = SipDatagramQueueProtocol(picker.queue)
    datagrams, observed, adopted = [], {}, []
    receive = protocol.datagram_received

    def record(direction, raw, address):
        message = sip.parse_message(raw)
        datagrams.append((direction, bytes(raw), tuple(address), message))
        return message

    def receive_signal(raw, address):
        message = record("received", raw, address)
        if (message.status_code == 200
                and message.header("CSeq").endswith(" INVITE")
                and message.body and "leg" not in observed):
            preliminary = runtime.calls.get_session(message.header("Call-ID"))
            reservation = preliminary.artifacts.delayed_offer_ports
            port = int(re.search(rb"m=audio (\d+)", message.body)[1])
            payload_type = int(re.search(rb"a=rtpmap:(\d+) L16/16000", message.body)[1])
            source_socket = reservation.audio_socket(port)
            leg = preliminary.legs[picker.dialog_ids.call_id]
            first = rtp.build_packet(rtp.RtpPacket(
                payload_type, 718, 1600, 901, struct.pack("!320h", *([2345] * 320))))
            observed.update(preliminary=preliminary, leg=leg, driver=leg.driver,
                reservation=reservation, socket=source_socket, fd=source_socket.fileno(),
                port=port, first=first, media_before_ack=leg.media)
            peer.rtp_socket.sendto(first, ("127.0.0.1", port))
            observed["queued_before_ack"] = source_socket.recv(4096, socket.MSG_PEEK)
        receive(raw, address)

    protocol.datagram_received = receive_signal
    picker.transport, picker.protocol = await runtime.hass.loop.create_datagram_endpoint(
        lambda: protocol, local_addr=("127.0.0.1", 0))
    picker.local_sip_port = picker.transport.get_extra_info("sockname")[1]
    from .test_automation_originate_ha import PHONE_CAPABILITIES, register_client_capabilities
    await register_client_capabilities(runtime, 0, picker, PHONE_CAPABILITIES)
    send = picker.transport.sendto

    def send_signal(raw, address=None):
        record("sent", raw, address)
        send(raw, address)

    monkeypatch.setattr(picker.transport, "sendto", send_signal)
    create_endpoint = runtime.hass.loop.create_datagram_endpoint

    async def adopt_socket(*args, **kwargs):
        if kwargs.get("sock") is observed.get("socket") and "socket" in observed:
            adopted.append(kwargs["sock"].fileno())
        return await create_endpoint(*args, **kwargs)

    monkeypatch.setattr(runtime.hass.loop, "create_datagram_endpoint", adopt_socket)
    watcher = None
    try:
        async with prepare_browser_group(runtime, hass_admin_user, overall_timeout=15) as group:
            session = group.session
            source = find_document_participant(session, group.source.endpoint_id)
            source_identity = source, source.driver, source.media.audio
            destination = "pickup." + group.endpoints[0].endpoint_id
            if mode == "parking":
                await answer_call(runtime, session, group.endpoints[0],
                    group.documents[group.endpoints[0].endpoint_id], group.context,
                    group.tasks, accept_video=False)
                result = await runtime.hass.services.async_call("voip_stack", "park", {
                    "device_id": group.endpoints[0].device_id,
                }, blocking=True, return_response=True, context=group.context)
                assert result["call_id"] == session.call_id and result["slot"] == "701"
                destination = result["slot"]
            result = await picker.invite(target=destination, remote_host="127.0.0.1",
                remote_sip_port=runtime.runtime.transport_config["sip_port"],
                delayed_offer=True, timeout=3)
            assert result == "in_call"
            assert observed["media_before_ack"] is None
            assert observed["queued_before_ack"] == observed["first"]
            assert observed["leg"].driver is observed["driver"]
            wire_id = picker.dialog_ids.call_id
            watcher = asyncio.create_task(picker.wait_for_dialog_termination())
            await until(lambda: session.legs.get(wire_id) is observed["leg"] or watcher.done())
            assert session.legs.get(wire_id) is observed["leg"], (
                "The delayed ACK must adopt its preadmitted picker into the retained Call",
                [(direction, msg.method, msg.status_code, msg.header("CSeq"))
                 for direction, _raw, _address, msg in datagrams],
            )
            await until(lambda: session.state == "in_call"
                and runtime.calls.resource_for(session.call_id, "relay").connected)
            leg = observed["leg"]
            assert leg.driver is observed["driver"] and leg.driver.current()
            assert leg.driver.session is session
            assert (source, source.driver, source.media.audio) == source_identity
            assert leg.media.audio.stream.rtp_socket is observed["socket"]
            assert leg.media.audio.transport.get_extra_info("socket").fileno() == observed["fd"]
            assert adopted == [observed["fd"]]
            assert sum(item.sip_call_id == wire_id for item in session.legs.values()) == 1
            assert session.call_id != wire_id
            preliminary = observed["preliminary"]
            assert preliminary.absorbed_into_call_id == session.call_id
            assert wire_id in session.absorbed_call_ids
            assert runtime.calls.control_session(wire_id) is None
            await until(lambda: runtime.calls.get_session(wire_id) is None)
            assert runtime.calls.get_session(wire_id) is None
            assert runtime.calls.control_session(wire_id) is None
            assert runtime.calls.leg_index[wire_id] == session.call_id
            assert not leg.media.audio.closed
            assert observed["socket"].fileno() == observed["fd"]
            assert (leg.media.audio.contract.remote_rtp_host,
                leg.media.audio.contract.remote_rtp_port) == (
                    picker.local_ip, peer.rtp_socket.getsockname()[1])
            await exchange_incoming_sip_pcm(runtime, group.audio.socket, picker, peer)
            with pytest.raises(ServiceValidationError, match="consultation was absorbed"):
                await runtime.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": group.source.device_id,
                    "call_id": wire_id,
                }, blocking=True, context=group.context)
            await preliminary.terminate(preliminary.termination_intent)
            observed["reservation"].release()
            assert leg.driver.current() and leg.driver.session is session
            assert leg.media.audio.stream.rtp_socket is observed["socket"]
            assert observed["socket"].fileno() == observed["fd"]
            await exchange_incoming_sip_pcm(runtime, group.audio.socket, picker, peer,
                level=3000, peer_level=9000)
            await picker.terminate()
            await asyncio.wait_for(watcher, 3)
            await until(lambda: runtime.calls.get_session(session.call_id) is None)
            assert observed["socket"].fileno() < 0
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
            assert not runtime.calls.leg_index and not runtime.calls.sessions
    finally:
        await picker.close()
        if watcher is not None:
            if not watcher.done():
                watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        index = []
        for number, (direction, raw, address, message) in enumerate(datagrams):
            filename = f"{number:03d}-{direction}.sip"
            (tmp_path / filename).write_bytes(raw)
            index.append({
                "direction": direction,
                "endpoint": address,
                "file": filename,
                "call_id": message.header("Call-ID"),
                "cseq": message.header("CSeq"),
                "via": message.header("Via"),
                "branch": re.search(r"branch=([^;\s]+)", message.header("Via")).group(1),
            })
        (tmp_path / "peer-datagrams.json").write_text(json.dumps(index, indent=2) + "\n")
