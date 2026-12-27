"""Camera intentions cross real SIP and permanent browser media owners."""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from .camera_intent_lab import camera_context, local_description, ready

pytestmark = pytest.mark.ha
FORMAT_KEYS = ("video_format", "video_send_format", "video_receive_format")


def expected_video_formats(accepted):
    """Independent expectation for the three accepted directional contracts."""
    return {key: value.wire_token() if value is not None else ""
        for key, value in zip(FORMAT_KEYS, (accepted.video_format,
            accepted.send_video_format, accepted.recv_video_format), strict=True)}


@pytest.mark.parametrize("enabled", [False, True], ids=["camera-off", "camera-on"])
async def test_camera_between_conversation_commit_and_answer_completion(
        hass, socket_enabled, monkeypatch, enabled):
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent

    choice = initial_invites = None

    async def choose_during_cutover(session, connection, peer):
        nonlocal choice, initial_invites
        initial_invites = tuple(peer.invites)
        leg = find_document_participant(session, "phone")
        assert leg.state == "in_call" and connection.connected
        descriptor = browser_media_descriptor(session.state_runtime, session.call_id, "phone")
        assert descriptor.get("native_video") is None
        assert descriptor["camera_send_authorized"] and descriptor["video_receive_authorized"]
        choice = asyncio.create_task(async_apply_send_video_intent(hass, "phone", enabled))
        async with asyncio.timeout(2):
            while "phone" not in session.camera_send_authorizations:
                await asyncio.sleep(0)
        assert descriptor["camera_send_authorized"] is enabled
        assert descriptor["video_receive_authorized"] and not choice.done()

    try:
        async with camera_context(hass, monkeypatch, outgoing=False,
                before_completion=choose_during_cutover) as lab:
            assert await asyncio.wait_for(choice, 2)
            assert tuple(lab.peer.invites) == initial_invites
            assert lab.video.local_direction == ("sendrecv" if enabled else "recvonly")
            assert lab.video.camera_send_enabled is enabled
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=enabled)
    finally:
        if choice is not None:
            choice.cancel()
            await asyncio.gather(choice, return_exceptions=True)


@pytest.mark.parametrize("outgoing", [True, False])
async def test_projector_keeps_accepted_video_when_audio_has_its_own_contract(
        hass, socket_enabled, monkeypatch, outgoing):
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import record_browser_media_observation

    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        contract = lab.current
        owner = lab.registry.get_leg_media(lab.call_id, lab.call_id)
        # Audio's accepted contract does not carry video fields. This is the
        # same normalization used by the browser's remote re-offer owner.
        update = owner.audio.prepare_media_update(audio_contract_from_negotiated(contract))
        update.commit(notify=False)
        update.finish()
        assert record_browser_media_observation(lab.registry, lab.session, "phone",
            method="INVITE", video_requested=True, accepted=True)
        await hass.async_block_till_done(wait_background_tasks=False)
        assert lab.store["selected_tx_rtp_format"] == lab.store["selected_rx_rtp_format"] == "local/websocket"
        assert owner.audio.contract.send_format == contract.send_format
        assert owner.audio.contract.recv_format == contract.recv_format
        assert lab.store["video_negotiated"]
        assert lab.store["video_send_format"] == lab.video_port.input_format.wire_token()
        assert lab.store["video_receive_format"] == lab.video_port.output_format.wire_token()
        assert lab.video.send_video_format == contract.send_video_format
        assert lab.video.recv_video_format == contract.recv_video_format


async def test_remote_video_withdrawal_clears_formats_in_store_and_public_event(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch) as lab:
        snapshot = owner_snapshot(lab)
        assert all(lab.store[key] for key in FORMAT_KEYS)
        response = await lab.peer.offer(lab, video=False)
        assert response.status_code == 200 and lab.current.video_format is None
        await hass.async_block_till_done(wait_background_tasks=False)
        assert {key: lab.store[key] for key in FORMAT_KEYS} == dict.fromkeys(FORMAT_KEYS, "")
        assert not lab.store["video_negotiated"] and not lab.store["video_active"]
        events = [call.args[0] for call in lab.events.call_args_list]
        assert {key: events[-1][key] for key in FORMAT_KEYS} == dict.fromkeys(FORMAT_KEYS, "")
        phone_events = [event for event in events if event["scope"] == "session"]
        assert phone_events
        assert {key: phone_events[-1][key] for key in FORMAT_KEYS} == dict.fromkeys(FORMAT_KEYS, "")
        assert lab.session.live and lab.store["state"] == "in_call"
        assert lab.store["media_renegotiations"] == 1
        assert_owner(lab, snapshot)
        await lab.duplex_audio()


def owner_snapshot(lab):
    owner = lab.registry.get_leg_media(lab.call_id, lab.call_id)
    streams = tuple(stream for stream in (owner.audio.stream, owner.video) if stream is not None)
    sockets = tuple(sock for stream in streams for sock in (stream.rtp_socket, stream.rtcp_socket))
    return owner, streams, sockets, tuple(sock.fileno() for sock in sockets)


def assert_owner(lab, snapshot):
    owner, streams, sockets, fds = snapshot
    assert lab.registry.get_leg_media(lab.call_id, lab.call_id) is owner
    assert tuple(sock.fileno() for sock in sockets) == fds
    assert all(not stream.closed and not stream.lease.released for stream in streams)


async def pending_choice(lab, enabled, *, answer=None):
    lab.peer.waiting.clear()
    lab.peer.hold_next = True
    if answer is not None:
        lab.peer.answers.append(answer)
    task = asyncio.create_task(lab.choose(enabled))
    await ready(task, lab.peer.waiting)
    assert not task.done()
    return task


def reject_commit_once(lab, monkeypatch):
    endpoint = lab.client if lab.client is not None else lab.server
    original = endpoint.commit_prepared_reinvite
    attempts = []

    def reject_first(*args, **kwargs):
        attempts.append(args)
        return False if len(attempts) == 1 else original(*args, **kwargs)

    monkeypatch.setattr(endpoint, "commit_prepared_reinvite", reject_first)
    return attempts


async def test_enabling_video_commits_reserved_media_only_after_reinvite(hass, socket_enabled, monkeypatch):
    from custom_components.voip_stack.core import sdp

    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        snapshot, previous = owner_snapshot(lab), lab.current
        task = await pending_choice(lab, True, answer={"video": True})
        try:
            stream = snapshot[0].video
            assert stream is not None and not stream.closed
            staged_port = sdp.parse_video_sdp(lab.peer.invites[-1].body)["media_port"]
            assert staged_port == stream.local_port
            assert lab.current is previous and not lab.store["video_format"]
            assert lab.sip_audio is snapshot[0].audio
            await lab.duplex_audio()
            lab.peer.release()
            assert await asyncio.wait_for(task, 3)
            assert_owner(lab, snapshot)
            assert lab.current.local_video_rtp_port == stream.local_port
            await lab.attach_video()
            assert lab.video.media_stream is stream
            await lab.jpeg_video(camera_enabled=True)
        finally:
            lab.peer.release()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "superseded"])
async def test_enabling_video_keeps_audio_reservation_owned_until_client_cleanup(
        hass, socket_enabled, monkeypatch, outcome):
    from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_video

    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        # A previous video negotiation may have withdrawn m=video while the
        # signaling leg remains alive. That existing lease must be reused.
        retained = acquire_leg_video(hass, lab.call_id, lab.call_id)
        await retained.start()
        snapshot = owner_snapshot(lab)
        previous_control = lab.session.control
        generation = lab.session.generation
        task = await pending_choice(lab, True,
            answer={"status": 488} if outcome == "rejected" else {"video": True})
        try:
            if outcome == "superseded":
                lab.session.install_conversation_control("successor")
                assert lab.session.control is not previous_control
                assert lab.session.generation == generation
            lab.peer.release()
            assert await asyncio.wait_for(task, 3) is (outcome == "accepted")
            assert_owner(lab, snapshot)
            assert snapshot[0].video is retained
            assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == {
                stream.local_port for stream in snapshot[1]}
            if outcome == "accepted":
                await lab.attach_video()
                await lab.jpeg_video(camera_enabled=True)
            await lab.duplex_audio()
        finally:
            lab.peer.release()
            await asyncio.gather(task, return_exceptions=True)
    assert all(sock.fileno() == -1 for sock in snapshot[2])
    assert retained.closed and retained.lease.released


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize("next_sip_status", [200, 488])
async def test_camera_intent_wakes_existing_media_owner(
        hass, socket_enabled, monkeypatch, enabled, outgoing, next_sip_status):
    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        assert await lab.choose(not enabled)
        snapshot, previous = owner_snapshot(lab), lab.current
        count = len(lab.peer.invites)
        lab.peer.answers.append({"status": next_sip_status})
        other = SimpleNamespace(media_generation=9, update_event=asyncio.Event(), camera_send_enabled=not enabled)
        lab.runtime.media.sessions_for("video")[(lab.call_id, "other-phone")] = other
        try:
            assert await lab.choose(enabled)
            assert lab.current is previous and len(lab.peer.invites) == count
            assert lab.peer.answers == [{"status": next_sip_status}]
            assert_owner(lab, snapshot)
            assert other.media_generation == 9 and not other.update_event.is_set()
            assert other.camera_send_enabled is not enabled
            assert lab.video.camera_send_enabled is enabled
            assert lab.video.local_direction == ("sendrecv" if enabled else "recvonly")
            assert lab.video_contracts[-1]["can_send"] is enabled
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=enabled)
        finally:
            lab.runtime.media.sessions_for("video").pop((lab.call_id, "other-phone"), None)


async def test_rejected_video_addition_releases_staged_media_and_keeps_audio(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        previous, audio = lab.current, lab.sip_audio
        lab.peer.answers.append({"status": 488})
        assert not await lab.choose(True)
        assert lab.current is previous and lab.sip_audio is audio
        assert lab.store["video_failure_reason"] == "sip_488"
        retained = lab.registry.get_leg_media(lab.call_id, lab.call_id).video
        assert retained is not None and not retained.closed and not retained.lease.released
        assert retained.attachment is None
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == {audio.local_port, retained.local_port}
        await lab.duplex_audio()
    assert retained.closed and retained.lease.released


async def test_successful_sdp_answer_rejecting_only_video_keeps_audio_dialog(hass, socket_enabled, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.voip_stack")
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        previous, audio = lab.current, lab.sip_audio
        lab.peer.answers.append({"video": False, "new_audio": True, "frame_ms": 15})
        assert not await lab.choose(True)
        assert lab.current is not previous and lab.current.video_format is None
        assert lab.sip_audio is audio
        assert audio.contract.send_format == lab.current.send_format
        assert audio.contract.remote_rtp_port == lab.peer.audio.getsockname()[1]
        assert lab.store["video_status"] == "rejected"
        assert lab.store["video_failure_reason"] == "video_rejected"
        assert [row for row in caplog.messages if "Enable camera" in row] == [
            f"[{lab.session.generation:03d}] Enable camera | Peer accepted audio but declined video"]
        retained = lab.registry.get_leg_media(lab.call_id, lab.call_id).video
        assert retained is not None and not retained.closed and not retained.lease.released
        await lab.duplex_audio()


@pytest.mark.parametrize("outgoing", [False, True])
async def test_committed_camera_cycle_publishes_actual_directional_formats(hass, socket_enabled, monkeypatch, outgoing):
    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        snapshot = owner_snapshot(lab)
        # The peer updates its receive budget over SIP. Local camera consent
        # can change between those offers without rewriting the accepted SDP.
        from custom_components.voip_stack.core import sdp
        revision = lab.store.get("media_renegotiations", 0)
        for enabled, framerate in ((True, 5), (False, 10), (True, 15)):
            count = len(lab.peer.invites)
            previous_direction = sdp.parse_video_sdp(local_description(lab))["direction"]
            needs_offer = enabled and previous_direction not in {"sendrecv", "sendonly"}
            assert await lab.choose(enabled)
            assert len(lab.peer.invites) == count + int(needs_offer)
            revision += int(needs_offer) + 1
            response = await lab.peer.offer(lab, framerate=framerate)
            assert response.status_code == 200
            async with asyncio.timeout(2):
                while lab.store.get("media_renegotiations", 0) != revision:
                    await asyncio.sleep(0)
            assert lab.store["video_send_format"] == lab.video_port.input_format.wire_token()
            assert lab.store["video_receive_format"] == lab.video_port.output_format.wire_token()
            assert lab.video.send_video_format == lab.current.send_video_format
            assert lab.video.recv_video_format == lab.current.recv_video_format
            assert lab.video_port.direction == ("sendrecv" if enabled else "recvonly")
            assert lab.store["video_negotiated"]
            assert lab.current.send_video_format.encoding == "JPEG"
            assert lab.current.send_video_format.max_framerate == framerate
            assert lab.video_port.input_format.max_framerate == framerate
            assert lab.current.recv_video_format.max_framerate is None
            assert_owner(lab, snapshot)
        await lab.jpeg_video(camera_enabled=True)
        # The projection also preserves independently negotiated receive PTs;
        # it must not copy the sender token into all three fields.
        asymmetric = replace(lab.current, local_video_format=replace(lab.current.recv_video_format, payload_type=105))
        projection = expected_video_formats(asymmetric)
        assert projection["video_send_format"] != projection["video_receive_format"]
        assert projection["video_receive_format"] == asymmetric.recv_video_format.wire_token()


@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize("failure", ["rejected", "commit", "cancelled"])
async def test_uncommitted_camera_intent_preserves_format_metadata(hass, socket_enabled, monkeypatch, outgoing, failure):
    async with camera_context(hass, monkeypatch, outgoing=outgoing, initial_camera_enabled=False) as lab:
        assert await lab.choose(False)
        snapshot = owner_snapshot(lab)
        expected = {key: lab.store[key] for key in FORMAT_KEYS}
        if failure == "commit":
            reject_commit_once(lab, monkeypatch)
        task = await pending_choice(lab, True,
            answer={"status": 488} if failure == "rejected" else {"video_framerate": 5})
        try:
            if failure == "cancelled":
                task.cancel()
            lab.peer.release()
            if failure == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
            else:
                assert not await asyncio.wait_for(task, 3)
            assert {key: lab.store[key] for key in FORMAT_KEYS} == expected
            assert not lab.video.camera_send_enabled
            assert_owner(lab, snapshot)
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=False)
        finally:
            lab.peer.release()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("stale", ["control", "replacement_call", "participant_departure"])
async def test_late_camera_intent_never_publishes_to_stale_call(hass, socket_enabled, monkeypatch, outgoing, accepted, stale):
    from custom_components.voip_stack.core.media.application_source import ApplicationCallSource

    async with camera_context(hass, monkeypatch, outgoing=outgoing, initial_camera_enabled=False) as lab:
        assert await lab.choose(False)
        snapshot = owner_snapshot(lab)
        generation = lab.session.generation
        previous_control = lab.session.control
        task = await pending_choice(lab, True,
            answer={"video_framerate": 5} if accepted else {"status": 488})
        try:
            if stale == "control":
                lab.session.install_conversation_control("successor")
                assert lab.session.control is not previous_control
                assert lab.session.generation == generation
            elif stale == "replacement_call":
                contract = lab.current
                replacement = ApplicationCallSource("replacement-call", "127.0.0.1", 42000,
                    contract.send_format, contract.recv_format)
                with lab.registry.state_operation():
                    lab.registry.upsert("replacement-call", owner='browser_phone', state="in_call",
                        endpoint_id="phone", source_endpoint_id="phone")
                    lab.registry.transfer_endpoint_claim(lab.call_id, "replacement-call", "phone")
                    lab.registry.observe_leg("replacement-call", "browser:phone", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                        endpoint_id="phone", state="in_call")
                    lab.registry.attach_media("replacement-call", {"endpoint_id": "phone", "invite": replacement})
            else:
                assert lab.registry.release_endpoint_claim(lab.call_id, "phone")
            await hass.async_block_till_done(wait_background_tasks=False)
            expected = {key: lab.store.get(key) for key in (*FORMAT_KEYS, "call_id", "state")}
            lab.events.reset_mock()
            lab.peer.release()
            assert not await asyncio.wait_for(task, 3)
            await hass.async_block_till_done(wait_background_tasks=False)
            assert {key: lab.store.get(key) for key in expected} == expected
            assert_owner(lab, snapshot)
            assert not lab.video.camera_send_enabled
            assert not any(message.method == "BYE" for message in lab.peer.messages)
            lab.events.assert_not_called()
        finally:
            lab.peer.release()
            await asyncio.gather(task, return_exceptions=True)


async def test_local_and_remote_reoffers_publish_same_committed_formats(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        lab.peer.answers.append({"codec": "VP8", "video": True})
        assert await lab.choose(True)
        await lab.attach_video()
        lab.peer.codec = "VP8"
        lab.peer.answers.append({"video": True})
        assert await lab.choose(False)
        keys = (*FORMAT_KEYS, "video_direction")
        local = {key: lab.store[key] for key in keys}
    # Compare independent additions from an audio-only baseline. Changing an
    # already negotiated codec is separately governed by direct re-offer policy.
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        snapshot = owner_snapshot(lab)
        response = await lab.peer.offer(lab, codec="VP8", direction="sendonly")
        assert response.status_code == 200
        await lab.attach_video()
        assert {key: lab.store[key] for key in keys} == local
        assert_owner(lab, snapshot)
        assert lab.video.generation_updates.state.applied_media_generation == lab.video.media_generation
        await lab.duplex_audio()
