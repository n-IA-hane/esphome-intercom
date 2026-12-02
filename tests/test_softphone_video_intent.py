"""Camera intentions cross real SIP and permanent browser media owners."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from .camera_intent_lab import camera_context, ready

pytestmark = pytest.mark.ha
FORMAT_KEYS = ("video_format", "video_send_format", "video_receive_format")


@pytest.mark.parametrize("outgoing", [True, False])
async def test_projector_keeps_accepted_video_when_audio_has_its_own_contract(
        hass, socket_enabled, monkeypatch, outgoing):
    from custom_components.voip_stack.local_call_media import LocalAudioContract
    from custom_components.voip_stack.browser_media_descriptor import record_browser_media_observation

    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        contract = lab.current
        owner = lab.registry.get_leg_media(lab.call_id, lab.call_id)
        # Audio's accepted contract does not carry video fields. This is the
        # same normalization used by the browser's remote re-offer owner.
        update = owner.audio.prepare_media_update(LocalAudioContract.from_negotiated(contract))
        update.commit(notify=False)
        update.finish()
        assert record_browser_media_observation(lab.registry, lab.session, "phone",
            method="INVITE", video_requested=True, accepted=True)
        await hass.async_block_till_done(wait_background_tasks=False)
        assert lab.store["selected_tx_rtp_format"] == owner.audio.contract.send_format.wire_token()
        assert lab.store["selected_rx_rtp_format"] == owner.audio.contract.recv_format.wire_token()
        assert lab.store["video_negotiated"]
        assert lab.store["video_format"] == contract.video_format.wire_token()
        assert lab.store["video_send_format"] == contract.send_video_format.wire_token()
        assert lab.store["video_receive_format"] == contract.recv_video_format.wire_token()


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
            assert lab.audio.audio_leg is snapshot[0].audio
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
    from custom_components.voip_stack.sip_bridge import acquire_leg_video

    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        # A previous video negotiation may have withdrawn m=video while the
        # signaling leg remains alive. That existing lease must be reused.
        retained = acquire_leg_video(hass, lab.call_id, lab.call_id)
        await retained.start()
        snapshot = owner_snapshot(lab)
        previous_generation = lab.session.generation
        task = await pending_choice(lab, True,
            answer={"status": 488} if outcome == "rejected" else {"video": True})
        try:
            if outcome == "superseded":
                lab.session.generation += 1
            lab.peer.release()
            assert await asyncio.wait_for(task, 3) is (outcome == "accepted")
            assert_owner(lab, snapshot)
            assert snapshot[0].video is retained
            assert set(lab.runtime.rtp_port_pool["used"]) == {
                stream.local_port for stream in snapshot[1]}
            if outcome == "accepted":
                await lab.attach_video()
                await lab.jpeg_video(camera_enabled=True)
            await lab.duplex_audio()
        finally:
            lab.session.generation = previous_generation
            lab.peer.release()
            await asyncio.gather(task, return_exceptions=True)
    assert all(sock.fileno() == -1 for sock in snapshot[2])
    assert retained.closed and retained.lease.released


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_camera_intent_wakes_existing_media_owner(
        hass, socket_enabled, monkeypatch, enabled, outgoing, committed):
    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        assert await lab.choose(not enabled)
        snapshot, previous = owner_snapshot(lab), lab.current
        old_formats = {key: lab.store[key] for key in FORMAT_KEYS}
        other = SimpleNamespace(media_generation=9, update_event=asyncio.Event(), camera_send_enabled=not enabled)
        lab.runtime.media.sessions_for("video")[(lab.call_id, "other-phone")] = other
        if not committed:
            reject_commit_once(lab, monkeypatch)
        try:
            assert await lab.choose(enabled) is committed
            assert_owner(lab, snapshot)
            assert other.media_generation == 9 and not other.update_event.is_set()
            assert other.camera_send_enabled is not enabled
            # OFF revokes permission immediately even when its SDP update
            # fails. Rejected ON may never grant capture or transmission.
            assert lab.video.camera_send_enabled is (enabled and committed)
            if committed:
                assert lab.current is not previous
                assert lab.video.local_direction == ("sendrecv" if enabled else "recvonly")
                assert lab.video.generation_updates.state.applied_media_generation == lab.video.media_generation
                assert lab.video_ws.json[-1]["can_send"] is enabled
            else:
                assert {key: lab.store[key] for key in FORMAT_KEYS} == old_formats
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=enabled and committed)
        finally:
            lab.runtime.media.sessions_for("video").pop((lab.call_id, "other-phone"), None)


async def test_rejected_video_addition_releases_staged_media_and_keeps_audio(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        previous, audio = lab.current, lab.audio.audio_leg
        lab.peer.answers.append({"status": 488})
        assert not await lab.choose(True)
        assert lab.current is previous and lab.audio.audio_leg is audio
        assert lab.store["video_failure_reason"] == "sip_488"
        retained = lab.registry.get_leg_media(lab.call_id, lab.call_id).video
        assert retained is not None and not retained.closed and not retained.lease.released
        assert retained.attachment is None
        assert set(lab.runtime.rtp_port_pool["used"]) == {audio.local_port, retained.local_port}
        await lab.duplex_audio()
    assert retained.closed and retained.lease.released


async def test_successful_sdp_answer_rejecting_only_video_keeps_audio_dialog(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch, initial_video=False) as lab:
        previous, audio = lab.current, lab.audio.audio_leg
        lab.peer.answers.append({"video": False, "new_audio": True, "frame_ms": 15})
        assert not await lab.choose(True)
        assert lab.current is not previous and lab.current.video_format is None
        assert lab.audio.audio_leg is audio
        assert audio.contract.send_format == lab.current.send_format
        assert audio.contract.remote_rtp_port == lab.peer.audio.getsockname()[1]
        assert lab.store["video_status"] == "rejected"
        assert lab.store["video_failure_reason"] == "video_rejected"
        retained = lab.registry.get_leg_media(lab.call_id, lab.call_id).video
        assert retained is not None and not retained.closed and not retained.lease.released
        await lab.duplex_audio()


@pytest.mark.parametrize("outgoing", [False, True])
async def test_committed_camera_cycle_publishes_actual_directional_formats(hass, socket_enabled, monkeypatch, outgoing):
    from custom_components.voip_stack.media_session_updates import committed_video_format_state

    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        snapshot = owner_snapshot(lab)
        # A camera toggle changes direction, retaining the selected codec.
        # The peer may still change its own receive budget in each answer;
        # the committed projection must publish that real directional delta.
        for enabled, framerate in ((True, 5), (False, 10), (True, 15)):
            lab.peer.answers.append({"video_framerate": framerate})
            assert await lab.choose(enabled)
            assert {key: lab.store[key] for key in FORMAT_KEYS} == committed_video_format_state(lab.current)
            assert lab.video.send_video_format == lab.current.send_video_format
            assert lab.video.recv_video_format == lab.current.recv_video_format
            assert lab.store["video_direction"] == ("sendrecv" if enabled else "recvonly")
            assert lab.store["video_requested"] is enabled and lab.store["video_negotiated"] is True
            assert lab.current.send_video_format.encoding == "JPEG"
            assert lab.current.send_video_format.max_framerate == framerate
            assert lab.current.recv_video_format.max_framerate is None
            assert_owner(lab, snapshot)
        assert lab.store["media_renegotiations"] == 3
        await lab.jpeg_video(camera_enabled=True)
        # The projection also preserves independently negotiated receive PTs;
        # it must not copy the sender token into all three fields.
        asymmetric = replace(lab.current, local_video_format=replace(lab.current.recv_video_format, payload_type=105))
        projection = committed_video_format_state(asymmetric)
        assert projection["video_send_format"] != projection["video_receive_format"]
        assert projection["video_receive_format"] == asymmetric.recv_video_format.wire_token()


@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize("failure", ["rejected", "commit", "cancelled"])
async def test_uncommitted_camera_intent_preserves_format_metadata(hass, socket_enabled, monkeypatch, outgoing, failure):
    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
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
@pytest.mark.parametrize("stale", ["generation", "replacement_call", "participant_departure"])
async def test_late_camera_intent_never_publishes_to_stale_call(hass, socket_enabled, monkeypatch, outgoing, accepted, stale):
    from custom_components.voip_stack.local_call_media import ApplicationCallSource

    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        assert await lab.choose(False)
        snapshot = owner_snapshot(lab)
        generation = lab.session.generation
        task = await pending_choice(lab, True,
            answer={"video_framerate": 5} if accepted else {"status": 488})
        try:
            if stale == "generation":
                lab.session.generation += 1
            elif stale == "replacement_call":
                contract = lab.current
                replacement = ApplicationCallSource("replacement-call", "127.0.0.1", 42000,
                    contract.send_format, contract.recv_format)
                with lab.registry.state_operation():
                    lab.registry.upsert("replacement-call", owner="ha_softphone", state="in_call",
                        endpoint_id="phone", source_endpoint_id="phone")
                    lab.registry.transfer_endpoint_claim(lab.call_id, "replacement-call", "phone")
                    lab.registry.observe_leg("replacement-call", "browser:phone", role="ha_softphone",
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
            lab.session.generation = generation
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
