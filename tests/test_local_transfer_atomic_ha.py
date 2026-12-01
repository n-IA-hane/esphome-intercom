"""Atomic local transfer publication failure preserves both existing calls."""

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.local_call_media import LocalAudioContract
from custom_components.voip_stack.local_transfer import try_local_audio_transfer
from custom_components.voip_stack.sip_client_types import SipDialog
from .test_automation_originate_ha import lab as lab
from .test_rtp_ownership_stress_ha import _exchange, _new_audio_relay, _peer_socket

pytestmark = pytest.mark.ha


def _client(wire_id, audio):
    contract = audio.contract
    dialog = SipDialog(target=wire_id, remote_host=contract.remote_rtp_host,
        remote_sip_port=5060, remote_rtp_host=contract.remote_rtp_host,
        remote_rtp_port=contract.remote_rtp_port, local_rtp_port=audio.local_port,
        call_id=wire_id, local_uri="sip:pbx@127.0.0.1", remote_uri=f"sip:{wire_id}@127.0.0.1",
        send_format=contract.send_format, recv_format=contract.recv_format,
        send_formats=contract.send_formats, recv_formats=contract.recv_formats,
        signaling_host=contract.source_host, send_dtmf_payload_type=101,
        dtmf_payload_type=101)
    return SimpleNamespace(dialog=dialog, close=AsyncMock(), terminate=AsyncMock(),
        dialog_ids=SimpleNamespace(call_id=wire_id, local_tag="pbx", remote_tag=wire_id),
        on_refer=None, on_media_update=None, on_connected_identity=None,
        on_info_dtmf=None, on_info_video=None)


@pytest.mark.parametrize("failure", ["upsert", "attach_relay", "register_bridge", "flush"])
async def test_owner_failure_does_not_detach_existing_conversations(lab, monkeypatch, failure):
    """Faults after DTMF serialization restore exact owners, sockets and PCM."""
    peers = [_peer_socket() for _ in range(4)]
    connections = []
    original = lab.calls.upsert("original", owner="bridge", state="in_call")
    consultation = lab.calls.upsert("consult", owner="bridge", state="in_call")
    digit = transfer = None
    try:
        first = await _new_audio_relay(lab, original.call_id, ("original", "a"), peers[:2], connections)
        second = await _new_audio_relay(lab, consultation.call_id, ("consult", "c"), peers[2:], connections)
        for session, wire_id, connection in ((original, "a", first), (consultation, "c", second)):
            client = _client(wire_id, connection.right_media)
            lab.calls.add_leg(session.call_id, wire_id, role="callee", state="in_call")
            lab.calls.attach_sip_client(session.call_id, wire_id, client, role="callee", state="in_call")
            lab.calls.set_bridge_link(session.call_id, wire_id)
            lab.calls.attach_relay(session.call_id, connection)
        retained = first.right_media
        retained.prepare_media_update(LocalAudioContract.from_dialog(original.legs["a"].dialog.dialog)).commit()
        ports = set(lab.runtime.rtp_port_pool["used"])
        audio_legs = (first.left_media, first.right_media, second.left_media, second.right_media)
        identities = tuple((audio, audio.receiver, audio.encoder, audio.sender,
            audio.stream.rtp_transport, audio.stream.rtcp_transport,
            audio.stream.rtp_transport.get_protocol(), audio.stream.rtcp_transport.get_protocol(),
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.attachment)
            for audio in audio_legs)
        routes = ((first, peers[0], peers[1], "left"), (first, peers[1], peers[0], "right"),
                  (second, peers[2], peers[3], "left"), (second, peers[3], peers[2], "right"))
        for index, (connection, source, target, side) in enumerate(routes):
            await _exchange(connection, source, target, side, 1, 1000 + index, 100 + index)

        grant = SimpleNamespace(original=original, consultation=consultation,
            pending_call_id="", endpoint_id="", current=lambda: True)
        assert lab.calls.bridge_for(original.call_id) == (original.call_id, "a")
        assert lab.calls.bridge_for(consultation.call_id) == (consultation.call_id, "c")
        assert lab.calls.sip_client_for("a") is original.legs["a"].dialog
        assert lab.calls.sip_client_for("c") is consultation.legs["c"].dialog
        assert {first.left_port, first.right_port, second.left_port, second.right_port} <= ports
        def fail(*_args, **_kwargs):
            raise RuntimeError("injected handoff failure")

        with monkeypatch.context() as scoped:
            if failure == "flush":
                from custom_components.voip_stack.media_leg import MediaConnection
                scoped.setattr(MediaConnection, "flush", fail)
            else:
                scoped.setattr(lab.calls, failure, fail)
            if failure == "upsert":
                with pytest.raises(RuntimeError, match="injected handoff failure"):
                    await try_local_audio_transfer(lab.hass, lab.runtime, grant, None)
            else:
                digit = retained.schedule_dtmf("5", duration_ms=40, connection=retained.attachment)
                assert digit is not None
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(2):
                    while True:
                        raw = await loop.sock_recv(peers[1], 4096)
                        if not is_stun_message(raw) and rtp.parse_packet(raw).payload_type == 101:
                            break
                transfer = asyncio.create_task(try_local_audio_transfer(lab.hass, lab.runtime, grant, None))
                await asyncio.sleep(0)
                assert not transfer.done()
                assert lab.calls.resource_for(original.call_id, "relay") is first
                terminal = []
                async with asyncio.timeout(2):
                    while len(terminal) < 3:
                        raw = await loop.sock_recv(peers[1], 4096)
                        if is_stun_message(raw):
                            continue
                        packet = rtp.parse_packet(raw)
                        if packet.payload_type == 101 and packet.payload[1] & 128:
                            terminal.append(packet)
                assert await digit
                assert len(terminal) == 3
                assert {packet.payload_type for packet in terminal} == {101}
                assert [struct.unpack("!H", packet.payload[2:])[0] for packet in terminal] == [320] * 3
                with pytest.raises(RuntimeError, match="injected handoff failure"):
                    await transfer

        assert not first._stop_requested and not second._stop_requested
        assert set(lab.calls.sessions) == {original.call_id, consultation.call_id}
        assert lab.calls.resource_for(original.call_id, "relay") is first
        assert lab.calls.resource_for(consultation.call_id, "relay") is second
        assert lab.runtime.rtp_port_pool["used"] == ports
        for audio, receiver, encoder, sender, transport, rtcp, protocol, control, fd, control_fd, attachment in identities:
            assert (audio.receiver, audio.encoder, audio.sender) == (receiver, encoder, sender)
            assert (audio.stream.rtp_transport, audio.stream.rtcp_transport) == (transport, rtcp)
            assert (transport.get_protocol(), rtcp.get_protocol()) == (protocol, control)
            assert (audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == (fd, control_fd)
            assert audio.attachment is attachment and attachment.current
        for index, (connection, source, target, side) in enumerate(routes):
            await _exchange(connection, source, target, side, 2, 2000 + index, 100 + index)
    finally:
        for task in (digit, transfer):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (digit, transfer) if task is not None), return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, reason="test_done")
        for connection in connections:
            await connection.stop()
        for peer in peers:
            peer.close()
    assert not lab.runtime.rtp_port_pool["used"]
