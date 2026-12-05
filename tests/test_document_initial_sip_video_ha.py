"""The first SIP answer admits document video on the permanent remote port."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.ha.media import document_sip_video
from .browser_pcm_probe import verify_pcm_only
from .retained_video_peer import retained_document_call
from .test_owned_video_hold_sequence_ha import lab as lab, custom_integrations as custom_integrations
from .test_retained_browser_video_handoff_ha import verify_browser_picture, verify_remote_picture


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("encoding", ["JPEG", "H264"])
@pytest.mark.parametrize("send_camera", [False, True])
async def test_initial_uas_answer_has_real_video_without_reoffer_or_browser_rtp(
    lab, monkeypatch, hass_admin_user, encoding, send_camera,
):
    async with retained_document_call(lab, monkeypatch, hass_admin_user, role="UAS",
            encoding=encoding, send_video=send_camera) as state:
        session = lab.calls.get_session(state.call_id)
        owner = state.source_leg.media
        document = find_document_participant(session, state.endpoint.endpoint_id)
        answer = state.server.local_sdp_for_call(state.call_id)
        audio, video = sdp.parse_sdp(answer), sdp.parse_video_sdp(answer)
        assert video["media_port"] == owner.video.local_port > 0
        assert video["direction"] == ("sendrecv" if send_camera else "recvonly")
        assert audio["media_port"] == owner.audio.local_port
        assert state.native_caller.dialog.remote_video_rtp_port == owner.video.local_port
        assert state.native_caller.dialog.remote_video_rtcp_port == owner.video.local_port + 1
        assert state.source.invite.video_format.direction == ("sendrecv" if send_camera else "sendonly")
        assert state.driver.media_source().invite is state.source.invite
        assert isinstance(document_audio_port(document), FrameAudioPort)
        assert document.media.audio is document_audio_port(document)
        assert document_video_port(document) is state.video.port
        assert state.video.port.direction == ("sendrecv" if send_camera else "recvonly")
        identity = (owner.audio, owner.video, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.video.rtp_socket, owner.video.rtcp_socket,
            owner.audio.stream.lease, owner.video.lease)
        await verify_pcm_only(state)
        await verify_remote_picture(state)
        if send_camera:
            await verify_browser_picture(state)
        assert not state.peer.events, "The first answer must suffice without a recovery re-INVITE"
        assert (owner.audio, owner.video, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.video.rtp_socket, owner.video.rtcp_socket,
            owner.audio.stream.lease, owner.video.lease) == identity
        assert not identity[-1].released and not identity[-2].released


@pytest.mark.parametrize("failure", ["allocation", "prepared_hold"])
async def test_initial_optional_video_failure_keeps_duplex_audio_and_releases_candidate(
    lab, monkeypatch, hass_admin_user, failure,
):
    allocations = []
    acquire = document_sip_video.acquire_leg_video
    prepare = document_sip_video.VideoHoldConnection.prepare

    def allocate(*args):
        if failure == "allocation":
            raise OSError("video ports unavailable")
        stream = acquire(*args)
        allocations.append(stream)
        return stream

    async def fail_prepared(hold):
        await prepare(hold)
        raise OSError("video consumer unavailable")

    monkeypatch.setattr(document_sip_video, "acquire_leg_video", allocate)
    if failure == "prepared_hold":
        monkeypatch.setattr(document_sip_video.VideoHoldConnection, "prepare", fail_prepared)
    async with retained_document_call(lab, monkeypatch, hass_admin_user, role="UAS",
            expect_video=False) as state:
        assert state.source.invite.video_format is None
        assert state.source_leg.media.video is None
        assert sdp.parse_video_sdp(state.server.local_sdp_for_call(state.call_id)) is None
        assert state.native_caller.dialog.video_format is None
        assert state.source_leg.media.audio is state.source.audio_leg
        assert all(stream.closed and stream.lease.released for stream in allocations)
        await verify_pcm_only(state)
        assert not state.peer.events
