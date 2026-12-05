"""Real SIP and browser media prove scoped camera revocation on both roles."""

import asyncio

import pytest

from .camera_intent_lab import camera_context

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("outgoing", [False, True], ids=["uas", "uac"])
async def test_direct_camera_cycle_preserves_duplex_audio(hass, socket_enabled, monkeypatch, outgoing):
    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        await lab.duplex_audio()
        await lab.jpeg_video(camera_enabled=True)
        audio, video = lab.sip_audio, lab.video.media_stream
        sockets = (audio.stream.rtp_socket, audio.stream.rtcp_socket, video.rtp_socket, video.rtcp_socket)
        descriptors = tuple(sock.fileno() for sock in sockets)
        for enabled in (False, True):
            assert await lab.choose(enabled)
            assert lab.video.camera_send_enabled is enabled
            assert lab.video_contracts[-1]["camera_send_enabled"] is enabled
            assert lab.video_contracts[-1]["can_send"] is enabled
            assert lab.sip_audio is audio and lab.video.media_stream is video
            assert tuple(sock.fileno() for sock in sockets) == descriptors
            assert not audio.stream.lease.released and not video.lease.released
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=enabled)


@pytest.mark.parametrize("outgoing", [False, True], ids=["uas", "uac"])
@pytest.mark.parametrize("cancel_older", [False, True], ids=["accepted", "compensated"])
async def test_later_off_revokes_pending_camera_grant_before_lock(
        hass, socket_enabled, monkeypatch, outgoing, cancel_older):
    async with camera_context(hass, monkeypatch, outgoing=outgoing, initial_camera_enabled=False) as lab:
        assert await lab.choose(False)
        audio, video = lab.sip_audio, lab.video.media_stream
        sockets = (audio.stream.rtp_socket, audio.stream.rtcp_socket, video.rtp_socket, video.rtcp_socket)
        fds = tuple(sock.fileno() for sock in sockets)
        lab.peer.hold_next = True
        if cancel_older:
            lab.peer.answers = [{"new_audio": True}, {"new_audio": True, "frame_ms": 15}]
        enabling = asyncio.create_task(lab.choose(True))
        disabling = None
        try:
            await asyncio.wait_for(lab.peer.waiting.wait(), 2)
            assert not enabling.done()
            disabling = asyncio.create_task(lab.choose(False))
            await asyncio.sleep(0)
            assert not disabling.done(), "The newer intent must wait for the same owner lock"
            assert not lab.video.camera_send_enabled, "OFF must revoke before waiting for SIP"
            marker = len(lab.video_contracts)
            if cancel_older:
                enabling.cancel()
            lab.peer.release()
            if cancel_older:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(enabling, 3)
                # Compensation commits the new peer endpoint and packet duration.
                assert audio.contract.remote_rtp_port == lab.current.remote_rtp_port
                assert lab.current.remote_rtp_port == lab.peer.audio.getsockname()[1]
                assert audio.contract.send_format == lab.current.send_format
                assert audio.contract.recv_format == lab.current.recv_format
                assert audio.contract.remote_audio_rtcp_port == lab.current.remote_audio_rtcp_port
                lab.peer.release()
            else:
                assert not await asyncio.wait_for(enabling, 3)
                from custom_components.voip_stack.core import sdp
                assert sdp.parse_video_sdp(lab.peer.invites[-1].body)["direction"] == "sendrecv"
            assert await asyncio.wait_for(disabling, 3)
            assert all(not message["camera_send_enabled"] for message in lab.video_contracts[marker:])
            assert not lab.session.camera_send_authorizations["phone"].authorized
            assert lab.sip_audio is audio and lab.video.media_stream is video
            assert tuple(sock.fileno() for sock in sockets) == fds
            assert not audio.stream.lease.released and not video.lease.released
            assert not any(message.method == "BYE" for message in lab.peer.messages)
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=False)
            lab.video_ws.force_close()
            await asyncio.wait_for(lab.tasks[-1], 2)
            await lab.attach_video()
            assert lab.video.media_stream is video and not lab.video.camera_send_enabled
            assert not lab.video_contracts[-1]["can_send"]
            await lab.jpeg_video(camera_enabled=False)
        finally:
            lab.peer.release()
            for task in (enabling, disabling):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (enabling, disabling) if task is not None),
                return_exceptions=True)
