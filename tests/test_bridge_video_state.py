"""A public video result describes the accepted connection, not allocation."""

from types import SimpleNamespace

import pytest

from .voip_phase1_support import _load_intercom_module, sdp


projection = _load_intercom_module("drivers.sip.bridge_video_state")


def peer(direction, *, held=False):
    return SimpleNamespace(video_format=sdp.RtpVideoFormat(26, "JPEG", direction=direction),
        connection_held=held)


@pytest.mark.parametrize("source_direction,destination_direction,expected_paths", [
    ("sendrecv", "sendrecv", (True, True)),
    ("recvonly", "sendonly", (False, True)),
    ("sendonly", "recvonly", (True, False)),
    ("inactive", "sendrecv", (False, False)),
    ("sendonly", "sendonly", (False, False)),
])
def test_negotiated_stream_and_available_directions_are_distinct(source_direction, destination_direction, expected_paths):
    video = SimpleNamespace(left=peer(source_direction), right=peer(destination_direction), _stop_requested=False)
    state = projection.committed_bridge_video_state(video,
        source_video=video.left.video_format, destination_video=video.right.video_format)
    assert state.negotiated
    assert (state.source_to_destination, state.destination_to_source) == expected_paths
    assert state.active is any(expected_paths)
    assert not {"camera_send_authorized", "video_requested", "video_receive_allowed"} & state.projection.keys()


def test_allocated_retained_relay_does_not_negotiate_video_with_audio_only_destination():
    video = SimpleNamespace(left=peer("sendrecv"), right=peer("sendrecv"), _stop_requested=False)
    state = projection.committed_bridge_video_state(video,
        source_video=video.left.video_format, destination_video=None,
        failure_reason="remote_video_rejected")
    assert state.projection == {"video_negotiated": False, "video_active": False,
        "video_status": "rejected", "video_failure_reason": "remote_video_rejected"}


def test_clean_refusal_keeps_negotiated_capability_but_reports_disconnected_video():
    accepted_source = sdp.RtpVideoFormat(26, "JPEG", direction="sendrecv")
    accepted_destination = sdp.RtpVideoFormat(26, "JPEG", direction="sendrecv")
    video = SimpleNamespace(left=peer("inactive"), right=peer("inactive"), _stop_requested=False)
    reason = "SIP 488: Not Acceptable Here"
    state = projection.committed_bridge_video_state(video, source_video=accepted_source,
        destination_video=accepted_destination, failure_reason=reason)
    assert state.projection == {"video_negotiated": True, "video_active": False,
        "video_status": "degraded", "video_failure_reason": reason}
    assert accepted_source.direction == accepted_destination.direction == "sendrecv"


def test_held_receiver_and_stopped_transport_do_not_erase_accepted_capability():
    video = SimpleNamespace(left=peer("sendonly"), right=peer("recvonly", held=True), _stop_requested=False)
    selected = video.left.video_format, video.right.video_format
    state = projection.committed_bridge_video_state(video, source_video=selected[0], destination_video=selected[1])
    assert state.negotiated and not state.active
    video.right.connection_held = False
    video._stop_requested = True
    state = projection.committed_bridge_video_state(video, source_video=selected[0], destination_video=selected[1])
    assert state.negotiated and not state.active


@pytest.mark.parametrize("started,current", [(False, True), (True, False)])
def test_uncommitted_or_retired_tokens_cannot_publish_active_video(started, current):
    video = SimpleNamespace(left=peer("sendrecv"), right=peer("sendrecv"),
        started=started, _stop_requested=False,
        _attachments={"left": SimpleNamespace(current=True),
            "right": SimpleNamespace(current=current)})
    state = projection.committed_bridge_video_state(video,
        source_video=video.left.video_format, destination_video=video.right.video_format)
    assert state.negotiated and not state.active
    assert state.projection["video_status"] == "inactive"
