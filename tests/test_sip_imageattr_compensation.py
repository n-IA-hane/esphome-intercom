"""Independent lifecycle witnesses for an accepted optional image-size update."""

from tests import media_negotiation_inputs as media_inputs

from dataclasses import replace
import unittest

from . import test_sip_protocol as protocol
from .voip_phase1_support import asyncio, sdp, sip, sip_client


class ImageAttributeCompensationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client, self.previous, self.sent, self.audio = (
            protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
        )
        parsed = sdp.parse_imageattr("26 send [x=320,y=240] recv [x=320,y=240]")
        self.assertIsNotNone(parsed)
        jpeg = replace(sdp.DEFAULT_VIDEO_FORMATS[3], image_attributes=parsed[1])
        legacy = sdp.remove_image_attributes(jpeg)
        self.client.video_formats = (jpeg,)
        self.client.video_format = jpeg
        self.client.local_video_rtp_port = 43000
        self.client.video_direction = "sendrecv"
        self.previous.local_sdp_body = media_inputs.build_offer_directional(
            "127.0.0.1", "127.0.0.1", 41000,
            [self.audio.audio_format], [self.audio.audio_format],
            video_port=43000, video_formats=(jpeg,),
        )
        self.previous.video_format = legacy
        self.previous.local_video_format = legacy
        self.previous.local_video_rtp_port = 43000
        self.previous.local_video_direction = "sendrecv"
        self.previous.remote_video_rtp_host = "127.0.0.2"
        self.previous.remote_video_rtp_port = 44002
        self.previous.remote_video_rtcp_host = "127.0.0.2"
        self.previous.remote_video_rtcp_port = 44003
        self.previous.imageattr_fallback_needed = True
        self.tasks = []
        self.applied = self.previous

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.client.dialog = None
        self.client.transport = None
        await self.client.close()

    async def next_invite(self, offset=0):
        for _ in range(200):
            for raw, _address in self.sent[offset:]:
                request = sip.parse_message(raw)
                if request.method == "INVITE":
                    return request
            await asyncio.sleep(0)
        self.fail("Accepted remote update was not compensated with the existing offer owner")

    def answer(self, request, *, video_port, audio_port=42002, frame_ms=20):
        audio = replace(self.audio, frame_ms=frame_ms)
        body = sdp.build_answer_directional(
            "127.0.0.2", "127.0.0.2", audio_port, audio, audio,
            remote_sdp=sdp.remove_image_attributes(request.body),
            video_port=video_port,
            video_format=sdp.remove_image_attributes(sdp.DEFAULT_VIDEO_FORMATS[3]),
            video_direction="sendrecv",
        )
        response = protocol.SipProtocolBugFixAsyncTest._response_to_request(
            request, 200, "OK", body,
        )
        self.client.queue.put_nowait((response, ("127.0.0.2", 5060)))

    async def begin(self):
        task = asyncio.create_task(self.client._complete_imageattr_fallback())
        self.tasks.append(task)
        request = await self.next_invite()
        offset = len(self.sent)
        self.answer(request, video_port=44000)
        return task, offset

    def assert_no_bye(self):
        self.assertFalse(any(sip.parse_message(raw).method == "BYE" for raw, _ in self.sent))

    async def finish_restoration(self, task, offset, *, cancelled=False):
        restored = await self.next_invite(offset)
        # A compensating offer is another negotiation: this peer accepts fresh
        # audio/video ports and a new packet duration, not the old snapshot.
        self.answer(restored, video_port=44004, audio_port=42004, frame_ms=10)
        if cancelled:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 1)
        self.assertIsNotNone(self.client.dialog)
        self.assertEqual(self.client.dialog.remote_video_rtp_port, 44004)
        self.assertEqual(self.client.dialog.remote_rtp_port, 42004)
        self.assertEqual(self.client.dialog.send_format.frame_ms, 10)
        self.assertIs(self.applied, self.client.dialog)
        self.assertIsNone(self.client._prepared_reinvite)
        self.assert_no_bye()

    async def test_declined_media_preparation_compensates_accepted_remote_update(self):
        candidates = []

        async def prepare(_previous, candidate, method):
            self.assertEqual(method, "LOCAL_OFFER")
            candidates.append(candidate)
            if len(candidates) == 1:
                return None
            async def commit():
                self.applied = candidate
            return sip_client.PreparedDialogMediaUpdate(commit=commit)

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        await self.finish_restoration(task, offset)
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0].remote_rtp_port, 42002)

    async def test_unapplicable_compensation_ends_dialog_and_releases_offer(self):
        async def prepare(_previous, _candidate, _method):
            # Neither remotely accepted revision can be applied to this owner.
            return None

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        restored = await self.next_invite(offset)
        self.answer(restored, video_port=44004, audio_port=42004, frame_ms=10)
        bye = await protocol.SipProtocolBugFixAsyncTest._wait_for_sent_request(self.sent, "BYE")
        response = protocol.SipProtocolBugFixAsyncTest._response_to_request(bye, 200, "OK")
        self.client.queue.put_nowait((response, ("127.0.0.2", 5060)))
        await asyncio.wait_for(task, 1)
        terminal = await self.client.wait_for_dialog_termination(timeout=1)
        self.assertEqual(terminal, "remote_hangup")
        self.assertIsNone(self.client.dialog)
        self.assertIsNone(self.client._prepared_reinvite)

    async def test_commit_failure_rolls_back_once_then_compensates(self):
        operations = []

        calls = 0

        async def prepare(_previous, candidate, _method):
            nonlocal calls
            calls += 1
            first = calls == 1
            async def commit():
                operations.append("commit" if first else "apply-compensation")
                if first:
                    raise RuntimeError("injected media failure")
                self.applied = candidate
            async def rollback():
                operations.append("rollback" if first else "discard-compensation")
            return sip_client.PreparedDialogMediaUpdate(commit=commit, rollback=rollback)

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        await self.finish_restoration(task, offset)
        self.assertEqual(operations, ["commit", "rollback", "apply-compensation"])

    async def test_cancelled_preparation_compensates_before_propagating_cancel(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def prepare(_previous, candidate, _method):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            async def commit():
                self.applied = candidate
            return sip_client.PreparedDialogMediaUpdate(commit=commit)

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done(), "the owned preparation must finish before cancellation escapes")
        release.set()
        await self.finish_restoration(task, offset, cancelled=True)

    async def exercise_remote_bye(self, phase):
        entered, release = asyncio.Event(), asyncio.Event()
        operations = []
        notifications = []

        async def commit():
            operations.append("commit")
            if phase == "commit":
                entered.set()
                await release.wait()

        async def rollback():
            operations.append("rollback")

        async def prepare(_previous, _candidate, _method):
            if phase == "prepare":
                entered.set()
                await release.wait()
            return sip_client.PreparedDialogMediaUpdate(
                commit=commit, rollback=rollback, on_committed=notifications.append,
            )

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        await asyncio.wait_for(entered.wait(), 1)
        watcher = asyncio.create_task(self.client.wait_for_dialog_termination(timeout=1))
        self.tasks.append(watcher)
        self.client.queue.put_nowait((
            protocol.SipProtocolBugFixAsyncTest._remote_dialog_request(self.client, "BYE", 3),
            ("127.0.0.2", 5060),
        ))
        self.assertEqual(await asyncio.wait_for(watcher, 1), "remote_hangup")
        release.set()
        await asyncio.wait_for(task, 1)
        self.assertIsNone(self.client.dialog)
        self.assertEqual(
            {"reservation_released": self.client._prepared_reinvite is None,
             "operations": operations, "notifications": notifications},
            {"reservation_released": True,
             "operations": ["rollback"] if phase == "prepare" else ["commit", "rollback"],
             "notifications": []},
        )
        self.assertFalse(any(sip.parse_message(raw).method == "INVITE" for raw, _ in self.sent[offset:]))
        self.assert_no_bye()

    async def test_remote_bye_during_preparation_prevents_stale_media_commit(self):
        await self.exercise_remote_bye("prepare")

    async def test_remote_bye_during_commit_rolls_back_unpublished_media(self):
        await self.exercise_remote_bye("commit")

    async def test_cancel_at_owner_ack_applies_fresh_compensation_before_propagating(self):
        operations = []
        acknowledged, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def prepare(_previous, candidate, _method):
            nonlocal calls
            calls += 1
            first = calls == 1
            async def commit():
                operations.append("commit" if first else "apply-compensation")
                self.applied = candidate
                if first:
                    # Pause the real asynchronous application boundary. Once
                    # commit returns, media and signaling publish in the same
                    # event-loop turn, so scheduling cancellation afterward
                    # would already be beyond that linearization point.
                    acknowledged.set()
                    await release.wait()
            async def rollback():
                operations.append("rollback" if first else "discard-compensation")
            return sip_client.PreparedDialogMediaUpdate(commit=commit, rollback=rollback)

        self.client.on_media_update = prepare
        task, offset = await self.begin()
        await asyncio.wait_for(acknowledged.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done(), "accepted media must settle before cancellation escapes")
        release.set()
        await self.finish_restoration(task, offset, cancelled=True)
        self.assertEqual(operations, ["commit", "apply-compensation"],
            "an applied owner must be replaced by fresh compensation, not discarded as staging")
