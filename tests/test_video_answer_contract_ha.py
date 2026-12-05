"""Wire answers and directional decoder budgets survive leg projections."""

from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.application_source import application_source_from_dialog
from custom_components.voip_stack.drivers.sip.bridge_contract import project_passthrough_receiver_framerate
from custom_components.voip_stack.drivers.sip.sip_client import PreparedDialogMediaUpdate, SipCallClient
from .test_atomic_bridge_media_ha import _invite
from .test_source_video_updates_ha import _dialog

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("receiver_limit", [2, 5, None])
@pytest.mark.parametrize("camera_receive_limit", [1, 10])
def test_current_decoder_budget_replaces_old_answer_without_limiting_reverse_camera(
        receiver_limit, camera_receive_limit):
    camera = _invite(_dialog())
    camera = replace(camera,
        video_format=replace(camera.send_video_format, max_framerate=camera_receive_limit),
        local_video_format=replace(camera.recv_video_format, max_framerate=2),
        video_answer_format=replace(camera.answer_video_format, max_framerate=2))
    updated = project_passthrough_receiver_framerate(camera,
        replace(camera.send_video_format, max_framerate=receiver_limit))
    assert updated.answer_video_format.max_framerate == receiver_limit
    assert updated.recv_video_format.max_framerate == receiver_limit
    assert updated.send_video_format is camera.send_video_format
    assert updated.send_video_format.max_framerate == camera_receive_limit
    assert updated.remote_video_rtp_port == camera.remote_video_rtp_port


async def test_remote_video_answer_keeps_both_imageattr_directions_when_port_is_projected(monkeypatch):
    """Exercise the complete UPDATE answer serializer without a socket mock peer."""
    video = next(fmt for fmt in sdp.DEFAULT_VIDEO_FORMATS if fmt.encoding == "JPEG")
    client = SipCallClient(local_ip="127.0.0.1", local_name="directional-answer",
        local_sip_port=0, local_rtp_port=42000, local_video_rtp_port=44000,
        supported_formats=(AudioFormat(16000, frame_ms=20),), video_formats=(video,),
        video_direction="recvonly")
    previous = replace(_dialog(), call_id=client.dialog_ids.call_id,
        video_format=None, local_video_format=None, local_video_rtp_port=0,
        remote_video_rtp_port=0, remote_video_rtcp_port=0,
        local_video_direction="inactive", remote_target_uri="sip:peer@127.0.0.1")
    client.dialog = previous
    client.dialog_ids.remote_tag = "peer-tag"
    remote = ("v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=Directional camera\r\n"
        "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 41000 RTP/AVP 96\r\n"
        "a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
        "m=video 43000 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n"
        "a=imageattr:26 send [x=800,y=800,sar=1.0] "
        "recv [x=[8:8:800],y=[8:8:800],sar=1.0,q=1.0]\r\n")
    request = sip.parse_message(sip.build_request("UPDATE", previous.local_uri,
        [("Via", "SIP/2.0/UDP 127.0.0.1:5060;branch=z9hG4bK-directional"),
         ("From", f"<{previous.remote_uri}>;tag=peer-tag"),
         ("To", f"<{previous.local_uri}>;tag={client.dialog_ids.local_tag}"),
         ("Call-ID", previous.call_id), ("CSeq", "2 UPDATE"),
         ("Contact", "<sip:peer@127.0.0.1>"), ("Content-Type", "application/sdp")], remote.encode()))
    sent, accepted = [], []

    async def prepare(old, candidate, _method):
        assert old is previous and client.dialog is previous
        async def commit():
            accepted.append(candidate)
        return PreparedDialogMediaUpdate(commit, answer_video_rtp_port=44000)

    def respond(_request, _host, _port, status, _reason, **fields):
        sent.append((status, fields.get("body", b"")))
        return True

    client.on_media_update = prepare
    monkeypatch.setattr(client, "_send_response_to_request", respond)
    try:
        await client._handle_dialog_media_request(request, "127.0.0.1", 5060)
        assert sent[-1][0] == 200 and len(accepted) == 1
        answer = sdp.offered_video_formats(sent[-1][1])[0]
        assert answer.direction == "recvonly"
        selected = answer.image_attributes.recv.sets[0]
        assert selected.x.minimum == selected.x.maximum == 800
        assert selected.y.minimum == selected.y.maximum == 800
        assert client.dialog.video_answer_format is not None
        assert client.dialog.answer_video_format.image_attributes == answer.image_attributes
        projected = application_source_from_dialog(client.dialog,
            call_id="logical", caller="camera", target="browser", allow_video=True)
        assert projected.answer_video_format is client.dialog.answer_video_format
        assert projected.recv_video_format is client.dialog.recv_video_format
    finally:
        client.dialog = None
        await client.close()
