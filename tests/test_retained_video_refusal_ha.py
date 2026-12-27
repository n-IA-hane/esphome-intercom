"""A refused optional video reoffer must not discard a usable parked audio leg."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import logging

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .test_owned_video_hold_sequence_ha import (
    HeldEndpointPeer,
    lab as lab,
    custom_integrations as custom_integrations,
    verify_picked_up_pcm,
    wait_until,
)
from .retained_video_peer import retained_source_call, remote_video_offer
from .test_parking_audio_pickup_ha import verify_video_exchange


source_call = retained_source_call
pytestmark = pytest.mark.ha


def retained_dialog(state):
    return (state.client.dialog if state.role == "UAC"
        else state.server.invite_for_call(state.call_id))


def signaling_owner(state):
    return (state.client if state.role == "UAC" else next(endpoint
        for endpoint in sip_endpoint_manager(state.lab.hass)._dialog_endpoints()
        if endpoint.invite_for_call(state.call_id) is retained_dialog(state)))


async def held_video_source(state, monkeypatch):
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    await state.lab.hass.services.async_call("voip_stack", "park", {
        "device_id": state.endpoint.device_id,
    }, blocking=True, return_response=True)
    # The independent peer reoffers video while the parking application owns
    # the consumer. Its accepted inactive answer now requires a real resume
    # re-INVITE when a new video-capable phone retrieves the call.
    response = await remote_video_offer(state, monkeypatch,
        enabled=True, sequence=57, direction="sendrecv")
    assert response.status_code == 200
    assert state.client.dialog.local_video_direction == "inactive"
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    application = state.lab.calls.resource_for(state.call_id, "parking")
    assert application.media.video_hold.current
    return owner, application


def reject_offer(phone, status):
    request, remote = phone.last_request, phone.remote
    headers = [(name, request.header(name))
               for name in ("Via", "From", "To", "Call-ID", "CSeq")]
    phone.transport.sendto(sip.build_response(status,
        "Request Pending" if status == 491 else "Not Acceptable Here", headers), remote)


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("status", [488, 491])
async def test_refused_video_resume_commits_duplex_audio_and_can_retry_video(
    source_call, monkeypatch, status, caplog,
):
    caplog.set_level(logging.INFO, logger="custom_components.voip_stack")
    state = source_call
    owner, application = await held_video_source(state, monkeypatch)
    retired_media = application.media
    previous = retained_dialog(state)
    audio = owner.audio
    identity = (audio, audio.contract, audio.stream.rtp_socket, audio.stream.rtcp_socket,
        audio.stream.lease, owner.video, owner.video.rtp_socket, owner.video.rtcp_socket,
        owner.video.lease)
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    offers = []

    def refuse_resume():
        request = state.peer.phone.last_request
        assert sdp.parse_video_sdp(request.body)["direction"] == "sendrecv"
        assert sdp.parse_sdp(request.body)["media_port"] == audio.local_port
        offers.append(request)
        reject_offer(state.peer.phone, status)

    try:
        with monkeypatch.context() as refusal:
            refusal.setattr(state.peer.phone, "answer", refuse_resume)
            await state.lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
            }, blocking=True)
        assert len(offers) == 1 and retained_dialog(state) is previous
        rows = [row for row in caplog.messages if "Video re-INVITE refused" in row]
        assert len(rows) == 1 and f"SIP {status}" in rows[0]
        assert "JPEG" in rows[0] and "Previous audio unchanged" in rows[0]
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
        assert not get_parking_lot(state.lab.hass).calls
        assert state.lab.calls.resource_for(state.call_id, "parking") is None
        assert retired_media.closed.is_set()
        assert not retired_media.video_hold.current
        assert not application.commit_receipt.current
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection.connected and connection.video_relay is None
        assert (owner.audio, owner.audio.contract, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.audio.stream.lease, owner.video,
            owner.video.rtp_socket, owner.video.rtcp_socket, owner.video.lease) == identity
        assert not identity[4].released and not identity[-1].released
        destination_id = state.lab.calls.bridge_link_for(state.call_id)
        destination = state.lab.calls.get_leg_media(state.call_id, destination_id)
        assert {hold.stream for hold in connection.video_holds if hold.current} == {
            owner.video, destination.video}
        assert video_leg(owner.video).peer.recv_format.direction == "inactive"
        await verify_picked_up_pcm(state)

        # A later handoff can retry video on the same retained SIP dialog and
        # transport; refusal must not poison its offer lock or media lease.
        await state.lab.hass.services.async_call("voip_stack", "park", {
            "device_id": "device-bedroom1",
        }, blocking=True, return_response=True)
        # This is a new SIP dialog at the pickup phone, not an RTP retarget
        # within the previous dialog that parking just ended.
        picker.video_port = 0
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        assert retained_dialog(state) is not previous
        assert state.client.dialog.local_video_direction == "sendrecv"
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection.connected and connection.video_relay is not None
        state.media_sequence += 100
        await verify_picked_up_pcm(state)
        await verify_video_exchange(state.lab, connection.video_relay,
            state.peer.video_socket, picker.video_socket)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1",
        }, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
        assert identity[4].released and identity[-1].released
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_refused_optional_video_cannot_revive_a_connection_after_local_bye_started(
    source_call, monkeypatch,
):
    state = source_call
    owner, application = await held_video_source(state, monkeypatch)
    previous = retained_dialog(state)
    signaling = signaling_owner(state)
    native_offer = signaling.async_prepare_local_offer
    native_receive = state.peer.phone.datagram_received
    bye_received = asyncio.Event()
    delayed_byes = []
    termination = None
    committed = []
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    monkeypatch.setattr(state.peer.phone, "answer", lambda: reject_offer(state.peer.phone, 488))

    def delay_bye_response(raw, address):
        request = sip.parse_message(raw)
        if not request.is_response and request.method == "BYE":
            delayed_byes.append((raw, address))
            bye_received.set()
            return
        native_receive(raw, address)

    async def end_after_refusal(*args, **kwargs):
        nonlocal termination
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection is not application.media and connection.connected
        committed.append(connection)
        outcome = await native_offer(*args, **kwargs)
        termination = asyncio.create_task(signaling.terminate(timeout=3)
            if state.role == "UAC" else signaling.async_send_bye(state.call_id, timeout=3))
        await asyncio.wait_for(bye_received.wait(), 2)
        # A pending BYE retains the old SIP object and live media until its
        # final response. Those identities cannot authorize a video upgrade
        # or restore the parking consumer after the audio handoff committed.
        assert retained_dialog(state) is previous
        assert not owner.closed and not owner.audio.closed
        return outcome

    monkeypatch.setattr(state.peer.phone, "datagram_received", delay_bye_response)
    monkeypatch.setattr(signaling, "async_prepare_local_offer", end_after_refusal)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        assert bye_received.is_set()
        assert state.lab.calls.resource_for(state.call_id, "relay") is committed[0]
        assert committed[0].video_relay is None
        assert not get_parking_lot(state.lab.hass).calls
    finally:
        for raw, address in delayed_byes:
            native_receive(raw, address)
        if termination is not None:
            await termination
        picker.video_socket.close()
        picker.video_rtcp_socket.close()
    if state.role == "UAS":
        # This fault starts the low-level local BYE directly. Its caller owns
        # the terminal session intent; the listener never invents one.
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        assert retained_dialog(state) is None
        await state.lab.calls.request_termination(state.call_id, legacy_intent_from(TerminationIntent, "local_hangup"))
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("cancel_cleanup_twice", [False, True])
async def test_unanswered_video_resume_does_not_revive_a_terminated_sip_dialog(
    source_call, monkeypatch, cancel_cleanup_twice,
):
    state = source_call
    owner, _application = await held_video_source(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    audio_lease, video_lease = owner.audio.stream.lease, owner.video.lease
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    unanswered = []
    signaling = signaling_owner(state)
    native_offer = signaling.async_prepare_local_offer
    canceller = None
    release_cleanup = asyncio.Event()
    if cancel_cleanup_twice:
        cleanup_entered = asyncio.Event()
        native_close = owner.audio.close

        async def pause_leg_close(*args, **kwargs):
            cleanup_entered.set()
            await release_cleanup.wait()
            return await native_close(*args, **kwargs)

        async def cancel_twice():
            await asyncio.wait_for(cleanup_entered.wait(), 3)
            # Pickup has already committed audio and may have returned. Cancel
            # an actual independent waiter on the terminal cleanup barrier,
            # while the permanent RTP owner is still closing.
            waiter = asyncio.create_task(state.lab.calls.terminate_call_wait(
                session.call_id, intent=session.termination_intent))
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.sleep(0)
            release_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert session.terminated.is_set()

        monkeypatch.setattr(owner.audio, "close", pause_leg_close)
        canceller = asyncio.create_task(cancel_twice())

    async def bounded_offer(*args, **options):
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection is not _application.media and connection.connected
        return await native_offer(*args, **{**options, "timeout": .2})

    monkeypatch.setattr(signaling, "async_prepare_local_offer", bounded_offer)
    monkeypatch.setattr(state.peer.phone, "answer",
        lambda: unanswered.append(state.peer.phone.last_request))
    try:
        try:
            await state.lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
            }, blocking=True)
        except asyncio.CancelledError:
            # The listener synchronously terminates a timed-out dialog and
            # cancels its owned route. Audio was already committed above;
            # this is a terminal result, never permission to revive parking.
            assert not asyncio.current_task().cancelling()
            assert not session.live and session.termination_intent is not None
        await wait_until(lambda: bool(unanswered))
        assert unanswered
        if canceller is not None:
            await canceller
        await wait_until(lambda: state.client.dialog is None and not state.lab.calls.sessions)
        assert any(request.method == "BYE" for request in state.peer.phone.requests)
        assert not get_parking_lot(state.lab.hass).calls
        assert audio_lease.released and video_lease.released
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release_cleanup.set()
        if canceller is not None:
            canceller.cancel()
            await asyncio.gather(canceller, return_exceptions=True)
        picker.video_socket.close()
        picker.video_rtcp_socket.close()
