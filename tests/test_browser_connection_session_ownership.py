"""A browser connection borrows the PBX session's participants and lifetime."""

import asyncio
import unittest
from unittest.mock import patch

from tests.test_local_softphone_bridge import _load_module, endpoint


bridge_module = _load_module("local_softphone_bridge")
endpoint_registry = _load_module("endpoint_registry")
pbx_runtime = _load_module("pbx_runtime")
session_module = _load_module("endpoint_session")


class BrowserConnectionSessionOwnershipTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = endpoint_registry.EndpointRegistry()
        for name in ("alice", "bob", "carol", "dan"):
            self.directory.register(endpoint(name, capabilities={"audio", "video"}))
        self.calls = pbx_runtime.SipEndpointRuntime(allow_dark_sessions=True)
        self.calls.bind_endpoint_registry(self.directory)
        self.bridge = bridge_module.LocalSoftphoneBridge(
            self.directory, call_registry=self.calls
        )

    def start(self):
        return self.bridge.start_call(
            "alice", "bob", call_id="conversation", caller_owner_id="alice-document"
        )

    async def asyncTearDown(self):
        for session in tuple(self.calls.sessions.values()):
            if session.live:
                await session.terminate(session_module.TerminationIntent.from_external("shutdown"))

    async def test_event_observer_sees_already_committed_participants(self):
        observed = []

        def observer(event):
            session = self.calls.get_session(event.call.call_id)
            observed.append((session.state, tuple(
                (leg.endpoint_id, leg.state) for leg in session.legs.values()
            )))

        self.bridge.subscribe(observer)
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        self.assertIn(("ringing", (("alice", "calling"), ("bob", "ringing"))), observed)
        self.assertIn(("in_call", (("alice", "in_call"), ("bob", "in_call"))), observed)

    async def test_start_keeps_live_browser_participant_and_ignores_closed_history(self):
        session = self.calls.ensure_session("conversation")
        retired = session.add_leg(session_module.CallLeg(
            "browser:retired-alice", session_module.LegKind.BROWSER,
            endpoint_id="alice", state="cancelled", phase=session_module.LegPhase.CLOSED,
        ))
        retained = session.add_leg(session_module.CallLeg(
            "browser:alice", session_module.LegKind.BROWSER,
            endpoint_id="alice", state="calling",
        ))
        self.start()
        connection = self.bridge.connection_for("conversation")
        self.assertIs(connection.caller_leg, retained)
        self.assertIs(session.legs[retired.leg_id], retired)
        self.assertIsNone(retired.frame_transport)
        self.assertIs(retired.phase, session_module.LegPhase.CLOSED)
        self.bridge.answer("conversation", "bob", "bob-document")
        self.bridge.send_audio(
            "conversation", "alice", connection.caller_media.lease.lease.token, b"live")
        lease = connection.callee_media.lease.lease
        self.assertEqual(await self.bridge.receive_audio(
            "conversation", "bob", lease.token), b"live")

    async def test_session_termination_releases_connection_and_pending_receiver(self):
        self.start()
        lease = self.bridge.answer("conversation", "bob", "bob-document").media_lease
        waiter = asyncio.create_task(self.bridge.receive_audio(
            "conversation", "bob", lease.token
        ))
        await asyncio.sleep(0)
        session = self.calls.get_session("conversation")
        await session.terminate(session_module.TerminationIntent.from_external("remote_hangup"))
        with self.assertRaises((bridge_module.LocalCallNotFoundError,
                               bridge_module.LocalMediaLeaseError)):
            await waiter
        self.assertIsNone(self.bridge.get_call("conversation"))
        self.assertFalse(self.directory.require("alice").active_call_id)
        self.assertFalse(self.directory.require("bob").active_call_id)
        self.assertFalse(self.bridge.validate_media_lease("conversation", "bob", lease.token))

    async def test_session_participant_observation_is_the_only_state(self):
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        session = self.calls.get_session("conversation")
        caller = next(leg for leg in session.legs.values() if leg.endpoint_id == "alice")
        self.calls.observe_leg(session.call_id, caller.leg_id, role=caller.role,
                               endpoint_id="alice", state="held", generation=session.generation)
        self.assertEqual(self.bridge.require_call("conversation").caller_state.value, "held")

    async def test_transport_owner_transition_does_not_add_a_second_browser_participation(self):
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        session = self.calls.get_session("conversation")
        participant = self.bridge.connection_for("conversation").caller_leg
        self.calls.transition(session.call_id, owner="ha_softphone", state="in_call",
            endpoint_id="alice")
        matching = [leg for leg in session.legs.values()
                    if leg.endpoint_id == "alice" and leg.kind is session_module.LegKind.BROWSER]
        self.assertEqual(matching, [participant])

    async def test_owner_projection_cannot_revive_a_closed_browser_attempt(self):
        session = self.calls.ensure_session("conversation")
        retired = session.add_leg(session_module.CallLeg(
            "browser:alice", session_module.LegKind.BROWSER,
            endpoint_id="alice", state="cancelled", phase=session_module.LegPhase.CLOSED,
        ))
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        participant = self.bridge.connection_for("conversation").caller_leg
        self.calls.transition(session.call_id, owner="ha_softphone", state="in_call",
            endpoint_id="alice")
        self.assertIsNot(participant, retired)
        self.assertIs(session.legs[retired.leg_id], retired)
        self.assertIs(retired.phase, session_module.LegPhase.CLOSED)
        self.assertEqual(retired.state, "cancelled")
        self.assertIsNone(retired.frame_transport)
        self.assertIs(session.legs[participant.leg_id], participant)
        self.assertEqual(participant.state, "in_call")

    async def test_redirect_keeps_the_retained_participant_object(self):
        self.start()
        session = self.calls.get_session("conversation")
        caller = next(leg for leg in session.legs.values() if leg.endpoint_id == "alice")
        frames, lease = caller.frame_transport, caller.frame_transport.lease
        previous = self.bridge.connection_for("conversation")
        departed = previous.callee_leg
        self.bridge.redirect_ringing("conversation", "carol")
        self.assertIs(session.legs[caller.leg_id], caller)
        self.assertIs(caller.frame_transport, frames)
        self.assertIs(caller.frame_transport.lease, lease)
        self.assertEqual({leg.endpoint_id for leg in session.legs.values()}, {"alice", "carol"})
        self.assertEqual(set(session.endpoint_claims), {"alice", "carol"})
        self.bridge._close_connection(previous)
        self.assertFalse(frames.closed)
        self.assertIs(frames.attachment.owner, self.bridge.connection_for("conversation"))
        answer = self.bridge.answer("conversation", "carol", "carol-document")
        self.bridge.send_audio("conversation", "alice", lease.lease.token, b"retained to successor")
        self.assertEqual(self.bridge.receive_audio_nowait("conversation", "carol",
            answer.media_lease.token), b"retained to successor")
        self.bridge.send_audio("conversation", "carol", answer.media_lease.token, b"successor to retained")
        self.assertEqual(self.bridge.receive_audio_nowait("conversation", "alice",
            lease.lease.token), b"successor to retained")
        await asyncio.gather(*tuple(session.tasks))
        self.assertTrue(departed.closed)
        self.assertTrue(departed.frame_transport.closed)

    async def test_redirect_rollback_restores_exact_attachments_and_queued_media(self):
        self.start()
        answer = self.bridge.answer("conversation", "bob", "bob-document")
        original = self.bridge.connection_for("conversation")
        frames = original.caller_media
        caller_lease = frames.lease.lease
        attachments = (frames.attachment, original.callee_media.attachment)
        self.bridge.send_audio("conversation", "alice", caller_lease.token, b"before cutover")
        prepared = self.bridge.prepare_redirect("conversation", "carol", retained_endpoint_id="alice")
        prepared.commit()
        self.bridge.answer("conversation", "carol", "carol-document")
        self.assertTrue(prepared.rollback())
        self.assertIs(self.bridge.connection_for("conversation"), original)
        self.assertIs(frames.attachment, attachments[0])
        self.assertIs(original.callee_media.attachment, attachments[1])
        self.assertEqual(self.bridge.receive_audio_nowait("conversation", "bob",
            answer.media_lease.token), b"before cutover")
        self.assertTrue(prepared.candidate.callee_media.closed)
        self.assertTrue(prepared.candidate.closed.is_set())
        self.assertEqual(original.callee_leg.media_client_id, "bob-document")
        self.assertEqual(original.callee_state, bridge_module.LocalCallState.IN_CALL)
        self.assertFalse(self.directory.require("carol").active_call_id)

    def publish_redirect_winner(self):
        self.calls.observe_leg("conversation", "browser:carol", role="ha_softphone",
            state="ringing", endpoint_id="carol")
        self.calls.claim_endpoint("conversation", "carol", role="ring_candidate")
        leg = self.calls.get_session("conversation").legs["browser:carol"]
        leg.media_client_id = "carol-document"
        return leg

    async def test_group_publication_preserves_the_attached_local_caller_state(self):
        before = self.start()
        original = self.bridge.connection_for("conversation")
        winner = self.publish_redirect_winner()
        for owner, state in (("router", "ringing"), ("ha_softphone", "remote_ringing")):
            self.calls.upsert("conversation", state=state, owner=owner, route_kind="group",
                ring_endpoint_ids=("carol",))
            self.assertEqual(self.bridge.require_call("conversation"), before)
            self.assertEqual(original.caller_leg.state, "calling")
            self.assertEqual(winner.state, "ringing")
            self.assertIs(winner.phase, session_module.LegPhase.RINGING)
        self.calls.observe_leg("conversation", original.caller_leg.leg_id,
            role="local_phone", endpoint_id="alice", state="held")
        self.assertEqual(self.bridge.require_call("conversation").caller_state.value, "held")

    async def test_redirect_preparation_does_not_mutate_selected_participant(self):
        self.start()
        session = self.calls.get_session("conversation")
        winner = self.publish_redirect_winner()
        original = self.bridge.connection_for("conversation")
        legs, claims, resources = dict(session.legs), dict(session.endpoint_claims), tuple(session.resources)
        prepared = self.bridge.prepare_redirect("conversation", "carol")
        self.assertIs(prepared.candidate.callee_leg, winner)
        self.assertIsNone(winner.frame_transport)
        self.assertEqual((winner.state, winner.phase, winner.media_client_id),
            ("ringing", session_module.LegPhase.RINGING, "carol-document"))
        self.assertEqual((session.legs, session.endpoint_claims, tuple(session.resources)),
            (legs, claims, resources))
        self.assertIs(self.bridge.connection_for("conversation"), original)
        self.assertTrue(prepared.rollback())
        self.assertTrue(prepared.target_media.closed)
        self.assertIsNone(winner.frame_transport)
        self.assertFalse(winner.closed)

    async def test_redirect_keeps_selected_participant_lease_and_queued_frames(self):
        self.start()
        session = self.calls.get_session("conversation")
        original = self.bridge.connection_for("conversation")
        winner = self.publish_redirect_winner()
        claim = next(resource for resource in session.resources
            if resource.name == "endpoint_claim:carol")
        frames = winner.frame_transport = self.bridge._new_endpoint_media("carol")
        lease = frames.lease = bridge_module._MediaLeaseState(bridge_module.LocalMediaLease(
            session.call_id, "carol", "carol-document", "already-published"))
        attachment = frames.prepare_consumer(object(), lambda *_args: None).commit()
        frames.audio.put_nowait(b"accepted before redirect")
        prepared = self.bridge.prepare_redirect("conversation", "carol")
        self.assertIs(winner.frame_transport, frames)
        self.assertIs(frames.attachment, attachment)
        self.assertIs(frames.lease, lease)
        self.assertEqual(tuple(frames.audio._queue), (b"accepted before redirect",))
        prepared.commit(publish=lambda _connection: self.bridge.answer(
            "conversation", "carol", "carol-document"))
        prepared.finalize()
        current = self.bridge.connection_for("conversation")
        self.assertIs(current.callee_leg, winner)
        self.assertIs(current.caller_leg, original.caller_leg)
        self.assertIs(session.legs[winner.leg_id], winner)
        self.assertEqual([leg for leg in session.legs.values() if leg.endpoint_id == "carol"], [winner])
        self.assertIs(next(resource for resource in session.resources
            if resource.name == "endpoint_claim:carol"), claim)
        self.assertIs(winner.frame_transport, frames)
        self.assertIs(frames.lease, lease)
        self.assertFalse(lease.released.is_set())
        self.assertEqual(self.bridge.receive_audio_nowait("conversation", "carol",
            lease.lease.token), b"accepted before redirect")
        caller_lease = current.caller_media.lease.lease
        for endpoint_id, token, peer, peer_token, payload in (
            ("alice", caller_lease.token, "carol", lease.lease.token, b"caller to winner"),
            ("carol", lease.lease.token, "alice", caller_lease.token, b"winner to caller"),
        ):
            self.bridge.send_audio("conversation", endpoint_id, token, payload)
            self.assertEqual(self.bridge.receive_audio_nowait("conversation", peer, peer_token), payload)

    async def test_failed_redirect_snapshot_restores_selected_frame_without_lease(self):
        self.start()
        winner = self.publish_redirect_winner()
        frames = winner.frame_transport = self.bridge._new_endpoint_media("carol")
        attachment = frames.prepare_consumer(object(), lambda *_args: None).commit()
        frames.audio.put_nowait(b"waiting for the selected document")
        frames.video.put_nowait(b"waiting video")
        original = self.bridge.connection_for("conversation")
        caller_attachment = original.caller_media.attachment
        prepared = self.bridge.prepare_redirect("conversation", "carol")
        leases = []
        events = []
        self.bridge.subscribe(events.append)

        def answer(_connection):
            self.bridge.answer("conversation", "carol", "carol-document")
            leases.append(frames.lease)

        with patch.object(self.calls, "_state_snapshot", side_effect=RuntimeError("snapshot failed")):
            with self.assertRaisesRegex(RuntimeError, "snapshot failed"):
                prepared.commit(publish=answer)
        self.assertIs(self.bridge.connection_for("conversation"), original)
        self.assertIs(original.caller_media.attachment, caller_attachment)
        self.assertIs(winner.frame_transport, frames)
        self.assertIs(frames.attachment, attachment)
        self.assertIsNone(frames.lease)
        self.assertFalse(frames.closed or frames.quiesced)
        self.assertEqual(winner.media_client_id, "carol-document")
        self.assertEqual(winner.state, "ringing")
        self.assertEqual(tuple(frames.audio._queue), (b"waiting for the selected document",))
        self.assertEqual(tuple(frames.video._queue), (b"waiting video",))
        self.assertEqual(len(leases), 1)
        self.assertTrue(leases[0].released.is_set())
        self.assertFalse(prepared.committed)
        self.assertEqual(events, [])

    async def test_nested_failed_redirect_discards_only_its_uncommitted_events(self):
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        events = []
        self.bridge.subscribe(events.append)

        def fail_answer(_connection):
            self.bridge.answer("conversation", "carol", "carol-document")
            raise RuntimeError("nested answer failed")

        with self.calls.state_operation():
            self.bridge.set_video_send("conversation", "alice", True)
            prepared = self.bridge.prepare_redirect("conversation", "carol",
                retained_endpoint_id="alice")
            with self.assertRaisesRegex(RuntimeError, "nested answer failed"):
                prepared.commit(publish=fail_answer)
            self.bridge.set_video_send("conversation", "alice", False)
            self.assertEqual(events, [])
        self.assertEqual([event.event_type for event in events],
            [bridge_module.LocalBridgeEventType.VIDEO_UPDATED] * 2)
        self.assertEqual([event.call.caller_video_send for event in events], [True, False])
        self.assertEqual(self.bridge.require_call("conversation").callee_endpoint_id, "bob")

    async def test_prepared_redirect_refuses_a_changed_winner_transport(self):
        self.start()
        winner = self.publish_redirect_winner()
        original = self.bridge.connection_for("conversation")
        prepared = self.bridge.prepare_redirect("conversation", "carol")
        successor = winner.frame_transport = self.bridge._new_endpoint_media("carol")
        with self.assertRaisesRegex(bridge_module.LocalCallStateError, "selected browser participant changed"):
            prepared.commit()
        self.assertTrue(prepared.rollback())
        self.assertIs(self.bridge.connection_for("conversation"), original)
        self.assertIs(winner.frame_transport, successor)
        self.assertFalse(successor.closed)

    async def test_failed_publication_discards_only_its_unpublished_frame_transports(self):
        created = []
        allocate = self.bridge._new_endpoint_media

        def capture(endpoint_id):
            transport = allocate(endpoint_id)
            created.append(transport)
            return transport

        with patch.object(self.bridge, "_new_endpoint_media", side_effect=capture), \
             patch.object(self.bridge, "_commit_participants", side_effect=RuntimeError("publish failed")):
            with self.assertRaisesRegex(RuntimeError, "publish failed"):
                self.start()
        self.assertTrue(all(transport.closed and transport.attachment is None for transport in created))
        self.assertIsNone(self.bridge.connection_for("conversation"))
        self.assertFalse(self.directory.require("alice").active_call_id)
        self.assertFalse(self.directory.require("bob").active_call_id)
        self.assertEqual(self.start().caller_endpoint_id, "alice")

    async def test_frame_transport_closes_even_when_rtp_adapter_cleanup_fails(self):
        self.start()
        connection = self.bridge.connection_for("conversation")
        leg = connection.caller_leg
        events = []

        class BrokenRtpAdapter:
            def quiesce(self):
                events.append("quiesce")

            async def close(self, reason):
                events.append("close")
                raise RuntimeError("RTP cleanup failed")

        leg.media = BrokenRtpAdapter()
        with self.assertRaisesRegex(RuntimeError, "RTP cleanup failed"):
            await leg.close("remote_hangup")
        self.assertTrue(leg.closed)
        self.assertTrue(leg.frame_transport.closed)
        self.assertIsNone(leg.frame_transport.lease)
        self.assertEqual(events, ["quiesce", "close"])

    async def test_absorbed_connection_cannot_release_its_reparented_participant(self):
        self.bridge.start_call("carol", "dan", call_id="consultation",
            caller_owner_id="carol-document")
        self.bridge.answer("consultation", "dan", "dan-document")
        consultation = self.calls.get_session("consultation")
        previous = self.bridge.connection_for("consultation")
        participant = previous.callee_leg
        frames, previous_lease = participant.frame_transport, participant.frame_transport.lease

        def move():
            self.calls.remove_leg("consultation", participant.leg_id)
            self.calls.release_endpoint_claim("consultation", "dan")

        def publish(connection):
            connection.session.absorb_consultation(consultation)

        self.bridge.start_call("alice", "dan", call_id="conversation",
            caller_owner_id="alice-document", answered_owner_id="dan-document",
            callee_leg=participant, ownership_sessions=(consultation,),
            commit_owner=move, publish=publish)
        current = self.bridge.connection_for("conversation")
        self.assertIs(current.callee_leg, participant)
        self.assertIs(current.callee_media, frames)
        self.assertEqual(frames.lease.lease.call_id, "conversation")
        self.assertNotEqual(frames.lease.lease.token, previous_lease.lease.token)
        self.assertTrue(previous_lease.released.is_set())
        successor_lease = frames.lease
        await consultation.terminate(session_module.TerminationIntent.from_external("forwarded"))
        self.assertFalse(frames.closed)
        self.assertIs(frames.lease, successor_lease)
        self.assertFalse(successor_lease.released.is_set())
        self.assertIs(frames.attachment.owner, current)
        self.bridge.send_audio("conversation", "alice", current.caller_media.lease.lease.token,
            b"still connected")
        self.assertEqual(self.bridge.receive_audio_nowait("conversation", "dan",
            successor_lease.lease.token), b"still connected")

    async def test_disconnected_participation_keeps_its_document_and_allows_its_reload(self):
        self.start()
        self.bridge.answer("conversation", "bob", "bob-document")
        for endpoint_id in ("alice", "bob"):
            owner = endpoint_id + "-document"
            lease = self.bridge.acquire_media("conversation", endpoint_id, owner)
            self.assertTrue(self.bridge.release_media("conversation", endpoint_id, lease.token))
            with self.assertRaises(bridge_module.LocalMediaLeaseBusyError):
                self.bridge.acquire_media("conversation", endpoint_id, "another-document")
            replacement = self.bridge.acquire_media("conversation", endpoint_id, owner)
            self.assertNotEqual(replacement.token, lease.token)
            self.assertEqual(replacement.owner_id, owner)

    async def test_terminated_session_cannot_be_restored_by_prepared_detach(self):
        self.start()
        prepared = self.bridge.prepare_detach("conversation", "alice")
        session = self.calls.get_session("conversation")
        await session.terminate(session_module.TerminationIntent.from_external("remote_hangup"))
        self.assertFalse(prepared.rollback())
        self.assertIsNone(self.bridge.get_call("conversation"))
