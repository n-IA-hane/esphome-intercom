"""Outbound media adapters retain the numeric signaling flow of their dialog."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from dataclasses import replace
import socket

import pytest
from pytest_homeassistant.common import MockConfigEntry

from .test_source_video_updates_ha import source_uac as source_uac

pytestmark = pytest.mark.ha


@pytest.fixture
async def media_runtime(hass, socket_enabled):
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        base_port = probe.getsockname()[1]
    runtime = VoipStackRuntime(transport_config=initialize_duration_config({"rtp_port": base_port}),
        assist_config={}, trunk_config={}, endpoints=EndpointRegistry(), phones=None)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    runtime.sip = CallRegistry(allow_dark_sessions=True)
    from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
    runtime.sip.bind_endpoint_registry(runtime.endpoints)
    compose_leg_drivers(hass, runtime)
    try:
        yield runtime
    finally:
        await runtime.sip.shutdown()
        assert not runtime.rtp_port_pool.snapshot().used_ports
        assert not runtime.media_streams.snapshot()


async def test_browser_and_application_adapters_keep_selected_signaling_address(
    hass, source_uac, media_runtime,
):
    from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
    from custom_components.voip_stack.drivers.sip.application_source import application_source_from_dialog
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated

    client, _peer = source_uac
    # The real UAC fixture established this flow through 127.0.0.1. Change
    # its logical name and SDP destination independently, as with a proxy/NAT.
    client.dialog = replace(client.dialog, remote_host="peer.fixture.invalid",
        remote_rtp_host="127.0.0.2", remote_video_rtp_host="127.0.0.2")
    assert client.dialog.signaling_host == "127.0.0.1"
    call_id = client.dialog.call_id
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    registry = media_runtime.sip
    _session = registry.upsert(call_id, state="in_call", owner='browser_phone', endpoint_id="browser")
    sip_calls.attach_sip_client(registry, call_id, call_id, client, role="callee", state="in_call")
    allocation = client.media_reservation = reserve_rtp_ports(hass)
    allocation.bind_audio_sockets(ports=(allocation.ports[0],))
    client.dialog = replace(client.dialog, local_rtp_port=allocation.ports[0])
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from .browser_document_test_inputs import connect_browser
    endpoint = media_runtime.endpoints.register(PhoneEndpoint("browser", "Browser", EndpointKind.BROWSER))
    connect_browser(media_runtime, endpoint.endpoint_id, document_id="address-card")
    grant = create_browser_application_source(hass, _session, endpoint, "address-card")
    assert registry.claim_endpoint(call_id, endpoint.endpoint_id, role="source")
    browser = audio_ws_view._active_softphone_media_session(hass, "browser", document_id="address-card")
    assert browser is not None and browser.frame_audio is document_audio_port(grant.leg)
    audio = _session.legs[call_id].driver.acquire_audio()
    allocation.release()
    video = video_ws_view._active_video_session(hass, "browser", document_id="address-card")
    local = audio_contract_from_negotiated(client.dialog)
    retained = application_source_from_dialog(client.dialog, call_id=call_id,
        caller="Peer", allow_video=True)
    assert audio.contract.source_host == video.signaling_host == local.source_host == retained.source_host == "127.0.0.1"
    assert audio.contract.remote_rtp_host == video.remote_rtp_host == local.remote_rtp_host == "127.0.0.2"
    assert client.dialog.remote_host == "peer.fixture.invalid"


async def test_conference_accepts_symmetric_rtp_only_from_selected_signaling_address(
    hass, source_uac, socket_enabled, media_runtime,
):
    from custom_components.voip_stack.ha.composition import conference
    from custom_components.voip_stack.core import rtp

    client, _peer = source_uac
    loop = asyncio.get_running_loop()
    sockets = []
    for host in ("127.0.0.1", "127.0.0.3"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((host, 0))
        sock.setblocking(False)
        sockets.append(sock)
    source, stranger = sockets
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    reservation = reserve_rtp_ports(hass)
    reservation.bind_audio_sockets(ports=(reservation.ports[0],))
    port = reservation.ports[0]
    client.dialog = replace(client.dialog, remote_host="peer.fixture.invalid",
        remote_rtp_host="127.0.0.2", local_rtp_port=port)
    room = conference.ConferenceRoom(hass, name="Symmetric RTP", local_ip="127.0.0.1")
    manager = conference.conference_manager(hass, local_ip="127.0.0.1")
    manager.rooms[room.name] = room
    try:
        client.media_reservation = reservation
        registry = media_runtime.sip
        session = registry.upsert(client.dialog.call_id, caller="Peer", callee=room.name,
            state="in_call", owner="router")
        sip_calls.attach_sip_client(registry, session.call_id, client.dialog.call_id,
            client, role="caller", state="in_call")
        driver = session.legs[client.dialog.call_id].driver
        result = await manager.join_participation(room.name, session, driver, caller="Peer")
        assert result.application is session.control.application
        reservation.release()
        leg = room.legs[client.dialog.call_id]
        fmt = client.dialog.recv_format
        packet = rtp.build_packet(rtp.RtpPacket(fmt.payload_type, 10, 1600, 0x12345678,
            bytes(fmt.audio_format.nominal_frame_bytes)))
        await loop.sock_sendto(source, packet, ("127.0.0.1", port))
        async with asyncio.timeout(1):
            while leg.rx_packets == 0:
                await asyncio.sleep(0)
        assert leg.rx_packets == 1
        await loop.sock_sendto(stranger, packet, ("127.0.0.1", port))
        await asyncio.sleep(0.02)
        assert leg.rx_packets == 1
    finally:
        from custom_components.voip_stack.pbx.call.causes import TerminalReason
        await manager.close(reason=TerminalReason.COMPLETED)
        reservation.release()
        for sock in sockets:
            sock.close()
    assert reservation.released
    assert not media_runtime.rtp_port_pool.snapshot().used_ports
