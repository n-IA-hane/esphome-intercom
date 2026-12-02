"""Concurrent camera choices share one real SIP dialog and permanent media."""

import asyncio

import pytest

from .camera_intent_lab import camera_context
from .test_softphone_video_intent import owner_snapshot, assert_owner, pending_choice

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("choices", [(True, False), (True, False, True)])
async def test_overlapping_camera_choices_commit_and_leave_dialog_reusable(hass, socket_enabled, monkeypatch, choices):
    async with camera_context(hass, monkeypatch) as lab:
        assert await lab.choose(False)
        before = len(lab.peer.invites)
        snapshot = owner_snapshot(lab)
        first = await pending_choice(lab, True)
        tasks = [first]
        try:
            for enabled in choices[1:]:
                tasks.append(asyncio.create_task(lab.choose(enabled)))
                await asyncio.sleep(0)
            assert not lab.video.camera_send_enabled, "Newer OFF must revoke before the blocked answer"
            lab.peer.release()
            assert await asyncio.wait_for(asyncio.gather(*tasks), 3) == [True] * len(choices)
            assert lab.client._prepared_reinvite is None
            assert lab.current.local_video_direction == ("sendrecv" if choices[-1] else "recvonly")
            assert lab.video.camera_send_enabled is choices[-1]
            assert await lab.choose(not choices[-1])
            assert lab.client._prepared_reinvite is None
            async with asyncio.timeout(2):
                while sum(message.method == "ACK" for message in lab.peer.messages) != len(lab.peer.invites):
                    await asyncio.sleep(0)
            assert len(lab.peer.invites) == before + len(choices) + 1
            assert len({message.header("Call-ID") for message in lab.peer.invites}) == 1
            assert_owner(lab, snapshot)
            await lab.duplex_audio()
            await lab.jpeg_video(camera_enabled=not choices[-1])
        finally:
            lab.peer.release()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("change", ["participant_departure", "replacement", "generation", "cancel"])
async def test_queued_camera_choice_cannot_mutate_a_stale_or_cancelled_owner(hass, socket_enabled, monkeypatch, change):
    from custom_components.voip_stack.endpoint_session import EndpointCallSession

    async with camera_context(hass, monkeypatch) as lab:
        lock = lab.session.video_intent_lock
        snapshot = owner_snapshot(lab)
        generation = lab.session.generation
        await lock.acquire()
        task = asyncio.create_task(lab.choose(False))
        try:
            await asyncio.sleep(0)
            if change == "participant_departure":
                assert lab.registry.release_endpoint_claim(lab.call_id, "phone")
            elif change == "replacement":
                lab.registry.sessions[lab.call_id] = EndpointCallSession(lab.call_id, generation + 1)
            elif change == "generation":
                lab.session.generation += 1
            else:
                task.cancel()
            lock.release()
            if change == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert not await task
            assert lab.client._prepared_reinvite is None
            assert len(lab.peer.invites) == 1
            assert not lock.locked()
            assert not any(message.method == "BYE" for message in lab.peer.messages)
        finally:
            lab.registry.sessions[lab.call_id] = lab.session
            lab.session.generation = generation
            if lock.locked():
                lock.release()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert_owner(lab, snapshot)


async def test_accepted_camera_choice_is_retired_when_client_starts_closing(hass, socket_enabled, monkeypatch):
    async with camera_context(hass, monkeypatch) as lab:
        original = lab.client.async_prepare_video_reinvite

        async def close_after_answer(**kwargs):
            candidate = await original(**kwargs)
            lab.client._closing = True
            return candidate

        monkeypatch.setattr(lab.client, "async_prepare_video_reinvite", close_after_answer)
        assert not await lab.choose(False)
        assert lab.client._prepared_reinvite is None
        async with asyncio.timeout(2):
            while lab.client.dialog is not None:
                await asyncio.sleep(0)
        assert len(lab.peer.invites) == 2
