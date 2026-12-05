"""Outbound planning keeps the peer's intent apart from an inactive consumer."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.media.connection_negotiation import source_video_offer_direction
from custom_components.voip_stack.core import sdp
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call,
    lab as lab,
    custom_integrations as custom_integrations,
    HeldEndpointPeer,
    verify_picked_up_pcm,
    wait_until,
)
from .test_retained_remote_video_readmission_ha import remote_video_offer


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [True], indirect=True)
@pytest.mark.parametrize("direction,host,expected", [
    ("sendrecv", "127.0.0.1", "sendrecv"),
    ("sendonly", "127.0.0.1", "sendonly"),
    ("recvonly", "127.0.0.1", "recvonly"),
    ("inactive", "127.0.0.1", "inactive"),
    ("sendrecv", "0.0.0.0", "inactive"),
])
async def test_retained_outbound_plan_uses_current_peer_offer_without_publishing_media(
    source_call, monkeypatch, direction, host, expected,
):
    state = source_call
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    identity = (owner.audio, owner.video, owner.audio.stream.rtp_socket.fileno(),
        owner.audio.stream.rtcp_socket.fileno(), owner.video.rtp_socket.fileno(),
        owner.video.rtcp_socket.fileno(), owner.audio.stream.lease, owner.video.lease)
    await state.lab.hass.services.async_call("voip_stack", "park", {
        "device_id": state.endpoint.device_id,
    }, blocking=True, return_response=True)
    response = await remote_video_offer(state, monkeypatch, direction=direction, media_host=host)
    assert response.status_code == 200
    assert sdp.parse_video_sdp(response.body)["direction"] == "inactive"
    accepted = state.client.dialog
    assert sdp.parse_video_sdp(accepted.peer_offer_sdp)["direction"] == direction
    media = state.lab.calls.resource_for(state.call_id, "relay")
    held = media.video_hold
    assert held.current and held.stream is owner.video
    before = len(state.peer.events)
    assert source_video_offer_direction(state.lab.hass, media.invite,
        call_id=state.call_id) == expected
    if expected == "inactive":
        from custom_components.voip_stack.ha.media.connection_negotiation import prepare_retained_source
        destination = replace(media.invite,
            video_format=replace(media.invite.video_format, direction="sendrecv"),
            send_video_format=replace(media.invite.send_video_format, direction="sendrecv"),
            recv_video_format=replace(media.invite.recv_video_format, direction="sendrecv"),
            remote_video_connection_held=False)
        assert await prepare_retained_source(state.lab.hass, media, destination) is None
    assert state.client.dialog is accepted and len(state.peer.events) == before
    assert held.current and owner.video.attachment.owner is held
    assert (owner.audio, owner.video, owner.audio.stream.rtp_socket.fileno(),
        owner.audio.stream.rtcp_socket.fileno(), owner.video.rtp_socket.fileno(),
        owner.video.rtcp_socket.fileno(), owner.audio.stream.lease, owner.video.lease) == identity
    assert not identity[-1].released and not identity[-2].released


@pytest.mark.parametrize("source_call", [True], indirect=True)
async def test_optional_source_video_refusal_keeps_audio_and_publishes_actual_leg_contracts(
    source_call, monkeypatch,
):
    from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg

    state = source_call
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    identity = (owner.audio.stream.rtp_socket.fileno(), owner.audio.stream.rtcp_socket.fileno(),
        owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno(), owner.video.lease)
    await state.lab.hass.services.async_call("voip_stack", "park", {
        "device_id": state.endpoint.device_id,
    }, blocking=True, return_response=True)
    assert (await remote_video_offer(state, monkeypatch, direction="sendrecv")).status_code == 200
    assert state.client.dialog.local_video_direction == "inactive"
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    answers = []

    def decline_optional_video():
        request, remote = state.peer.phone.last_request, state.peer.phone.remote
        fmt = next(value for value in sdp.offered_pcm_formats(request.body)
            if value.encoding == "L16" and value.sample_rate == 16000)
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
            state.peer.phone.rtp_socket.getsockname()[1], fmt, fmt,
            remote_sdp=request.body)
        assert "m=video 0 " in body
        answers.append(body)
        state.peer.phone.payload_type = fmt.payload_type
        state.peer.phone.respond(request, remote, 200, body.encode())

    monkeypatch.setattr(state.peer.phone, "answer", decline_optional_video)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        assert answers and state.client.dialog.video_format is None
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection.video_relay is None
        destination_id = state.lab.calls.bridge_link_for(state.call_id)
        destination = state.lab.calls.get_leg_media(state.call_id, destination_id)
        destination_client = sip_calls.sip_client_for(state.lab.calls, destination_id)
        assert destination_client.dialog.video_format.encoding == "JPEG"
        assert video_leg(owner.video).peer is None
        assert video_leg(destination.video).peer.recv_format.encoding == "JPEG"
        assert {hold.stream for hold in connection.video_holds if hold.current} == {owner.video, destination.video}
        assert (owner.audio.stream.rtp_socket.fileno(), owner.audio.stream.rtcp_socket.fileno(),
            owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno(), owner.video.lease) == identity
        assert not identity[-1].released
        await verify_picked_up_pcm(state)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1",
        }, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()
