"""Outbound media adapters retain the numeric signaling flow of their dialog."""

import asyncio
from dataclasses import replace
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from .test_source_video_updates_ha import source_uac as source_uac

pytestmark = pytest.mark.ha


async def test_browser_and_application_adapters_keep_selected_signaling_address(
    hass, monkeypatch, source_uac,
):
    from custom_components.voip_stack import audio_ws_view, video_ws_view
    from custom_components.voip_stack.local_call_media import ApplicationCallSource, LocalAudioContract

    client, _peer = source_uac
    # The real UAC fixture established this flow through 127.0.0.1. Change
    # its logical name and SDP destination independently, as with a proxy/NAT.
    client.dialog = replace(client.dialog, remote_host="peer.fixture.invalid",
        remote_rtp_host="127.0.0.2", remote_video_rtp_host="127.0.0.2")
    assert client.dialog.signaling_host == "127.0.0.1"
    call_id = client.dialog.call_id
    session = SimpleNamespace(token=None, live=True, metadata={})
    registry = SimpleNamespace(resolve_session_id=lambda value: value,
        get_session=lambda _id: session, resource_for=lambda *_args: None,
        sip_client_for=lambda _id: client)
    active = SimpleNamespace(call_id=call_id, registry=registry, store={})
    monkeypatch.setattr(audio_ws_view, "active_media_call", lambda *_args: active)
    monkeypatch.setattr(video_ws_view, "active_media_call", lambda *_args: active)
    monkeypatch.setattr(video_ws_view, "transport_config", lambda _hass: {})
    monkeypatch.setattr(video_ws_view, "debug_mode", lambda _hass: False)
    monkeypatch.setattr(video_ws_view, "sip_endpoint_manager", lambda _hass: None)

    audio = audio_ws_view._active_softphone_media_session(hass, "browser")
    video = video_ws_view._active_video_session(hass, "browser")
    local = LocalAudioContract.from_dialog(client.dialog)
    retained = ApplicationCallSource.from_peer_dialog(client.dialog, call_id=call_id,
        caller="Peer", allow_video=True)
    assert audio.signaling_host == video.signaling_host == local.source_host == retained.source_host == "127.0.0.1"
    assert audio.remote_rtp_host == video.remote_rtp_host == local.remote_rtp_host == "127.0.0.2"
    assert client.dialog.remote_host == "peer.fixture.invalid"


async def test_conference_accepts_symmetric_rtp_only_from_selected_signaling_address(
    hass, monkeypatch, source_uac, socket_enabled,
):
    from custom_components.voip_stack import conference
    from custom_components.voip_stack.core import rtp

    client, _peer = source_uac
    loop = asyncio.get_running_loop()
    sockets = []
    for host in ("127.0.0.1", "127.0.0.1", "127.0.0.3"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((host, 0))
        sock.setblocking(False)
        sockets.append(sock)
    bound, source, stranger = sockets
    port = bound.getsockname()[1]
    client.dialog = replace(client.dialog, remote_host="peer.fixture.invalid",
        remote_rtp_host="127.0.0.2", local_rtp_port=port)
    room = conference.ConferenceRoom(hass, name="Symmetric RTP", local_ip="127.0.0.1")
    monkeypatch.setattr(room, "_fire", Mock())
    monkeypatch.setattr(room, "_set_softphone_idle", Mock())
    monkeypatch.setattr(conference, "conference_component", lambda _hass: None)
    reservation = SimpleNamespace(ports=(port, port + 2), take_audio_socket=lambda _port: bound, release=Mock())
    try:
        assert await room.add_client_leg(call_id=client.dialog.call_id, caller="Peer",
            client=client, port_reservation=reservation)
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
        await room.close()
        for sock in sockets:
            sock.close()
    reservation.release.assert_called_once()
