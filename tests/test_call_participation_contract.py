"""Call, membership and frame-port contracts previously hidden by a local facade.

Transport-free participant drivers exercise the production Call owner. Frame
tests use the production bounded queues and exact media attachments directly.
"""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, bind_document_video, document_audio_port


import asyncio
from dataclasses import asdict
import json
import struct

import pytest

from custom_components.voip_stack.core.audio_format import AudioFormat, PcmFormat
from custom_components.voip_stack.core.transactions import MutationJournal
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointBusyError, EndpointRegistry
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoConnection, FrameVideoPort
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection, StaleMediaConnection
from custom_components.voip_stack.pbx.bridge.participation import live_participants, select_participant
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.session import CallLeg, SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationInitiator, TerminationIntent
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
from tests.support.reference_driver import PortDriver, connection_fixture, prepare_connection


PCM = AudioFormat(16000, PcmFormat.S16LE, 1, 20)


def pcm(value):
    return struct.pack("<h", value) * PCM.nominal_frame_samples


def frame(payload=b"picture"):
    return struct.pack("!BBI", 1, 1, 9000) + payload


def document(port, identity="document", *, current=lambda: True):
    return port.acquire_document(MediaWebSocketOwner(client_id=identity), is_current=current)


def endpoint_directory(registry, *identities):
    directory = EndpointRegistry()
    for identity in identities:
        directory.register(PhoneEndpoint(endpoint_id=identity, name=identity, kind="browser"))
    registry.bind_endpoint_registry(directory)
    return directory


@pytest.mark.asyncio
async def test_busy_pair_claim_rolls_back_only_the_unpublished_new_source():
    registry = CallRegistry(allow_dark_sessions=True)
    directory = endpoint_directory(registry, "alice", "bob", "carol")
    old = registry.upsert("original", state="ringing")
    registry.claim_endpoint(old.call_id, "bob", role="destination")
    proposed = registry.upsert("proposed", state="ringing")
    snapshots = []
    unsubscribe = registry.subscribe_state(snapshots.append)
    try:
        with pytest.raises(EndpointBusyError):
            with SessionHandoff(registry, proposed):
                registry.claim_endpoint(proposed.call_id, "alice", role="source")
                registry.claim_endpoint(proposed.call_id, "bob", role="destination")
        assert not proposed.endpoint_claims and not proposed.resources
        assert directory.require("alice").active_call_id == ""
        assert directory.require("bob").active_call_id == old.call_id
        assert not snapshots
        with SessionHandoff(registry, proposed):
            registry.claim_endpoint(proposed.call_id, "alice", role="source")
            registry.claim_endpoint(proposed.call_id, "carol", role="destination")
        assert len(snapshots) == 1
        assert set(snapshots[0].participants) == {"alice", "carol"}
        assert proposed.endpoint_claims == {"alice": "source", "carol": "destination"}
    finally:
        unsubscribe()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_matching_call_id_cannot_adopt_an_unowned_endpoint_claim():
    registry = CallRegistry(allow_dark_sessions=True)
    directory = endpoint_directory(registry, "alice", "bob")
    directory.claim_call("alice", "orphaned")
    session = registry.upsert("orphaned", state="ringing")
    try:
        with pytest.raises(ValueError, match="unowned endpoint claim"):
            registry.claim_endpoint(session.call_id, "alice", role="source")
        assert not session.endpoint_claims and not session.resources
        assert directory.require("alice").active_call_id == "orphaned"
        assert not directory.require("bob").active_call_id
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_connection_refuses_self_and_foreign_runtime_before_media_preparation():
    registry, session, _, left, right, factory = connection_fixture()
    other, _, _, foreign, _, foreign_factory = connection_fixture()
    try:
        with pytest.raises(ValueError, match="itself"):
            await prepare_connection(session, left, left)
        with pytest.raises(ValueError, match="one PBX runtime"):
            await prepare_connection(session, left, foreign)
        assert factory.prepared == foreign_factory.prepared == []
        assert left.port.attachment is right.port.attachment is None
        assert session.live and not session.answer_committed
    finally:
        await asyncio.gather(registry.shutdown(), other.shutdown())


@pytest.mark.asyncio
async def test_preparation_does_not_change_selected_participants_or_publish_media():
    registry, session, _, left, right, _ = connection_fixture()
    identities = tuple(session.legs.values()), session.control, tuple(session.resources)
    notifications = []
    unsubscribe = registry.subscribe_state(notifications.append)
    try:
        prepared = await prepare_connection(session, left, right)
        left.port.dispatch(b"before-admission", None)
        assert prepared.relay.received == []
        assert (tuple(session.legs.values()), session.control, tuple(session.resources)) == identities
        assert not notifications and left.port.attachment is right.port.attachment is None
        await prepared.rollback()
        assert all(driver.current() and not driver.port.closed for driver in (left, right))
        assert not notifications
    finally:
        unsubscribe()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_notifications_discard_failed_nested_changes_and_omit_document_grants():
    registry, session, _, left, _, _ = connection_fixture()
    port = bind_document_audio(left.leg, FrameAudioPort(input_format=PCM, output_format=PCM))
    lease = document(port, "private-document-identity")
    snapshots = []
    unsubscribe = registry.subscribe_state(snapshots.append)
    try:
        with registry.state_operation():
            registry.observe_leg(session.call_id, left.leg_id, kind=LegKind.SIP, role="caller", state="remote_ringing")
            with pytest.raises(RuntimeError, match="nested publication"):
                with SessionHandoff(registry, session):
                    registry.observe_leg(session.call_id, left.leg_id, kind=LegKind.SIP, role="caller", state="held")
                    raise RuntimeError("nested publication")
            registry.observe_leg(session.call_id, left.leg_id, kind=LegKind.SIP, role="caller", state="in_call")
            assert snapshots == []
        assert len(snapshots) == 1
        assert snapshots[0].legs[0].state == "in_call"
        payload = json.dumps(asdict(snapshots[0]))
        assert "private-document-identity" not in payload
        assert "owner_token" not in payload and "media_client_id" not in payload
        assert lease.current
    finally:
        unsubscribe()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_closed_history_and_control_observations_cannot_duplicate_or_revive_participants():
    registry, session, _, left, right, _ = connection_fixture()
    registry.observe_leg(session.call_id, left.leg_id, kind=LegKind.SIP, role="caller", endpoint_id="alice", state="calling")
    retired = CallLeg("browser:retired-alice", LegKind.BROWSER, endpoint_id="alice")
    retired.observe("cancelled", LegPhase.CLOSED)
    session.add_leg(retired)
    identities = dict(session.legs)
    try:
        assert select_participant(session, endpoint_id="alice") is left.leg
        assert live_participants(session) == (left.leg, right.leg)
        for owner in ("router", "ha_softphone"):
            registry.transition(session.call_id, owner=owner, state="ringing", endpoint_id="alice")
            assert session.legs == identities and left.leg.state == "calling"
            assert retired.phase is LegPhase.CLOSED and retired.state == "cancelled"
            assert document_audio_port(retired) is None
        registry.observe_leg(session.call_id, left.leg_id, kind=LegKind.SIP, role="caller", state="held")
        assert session.committed_state.legs[0].state == "held"
        assert select_participant(session, endpoint_id="alice") is left.leg
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter,cause,initiator", [
    (0, TerminalReason.LOCAL_HANGUP, TerminationInitiator.LOCAL_USER),
    (1, TerminalReason.REMOTE_HANGUP, TerminationInitiator.REMOTE_PEER),
    (1, TerminalReason.DECLINED, TerminationInitiator.REMOTE_PEER),
])
async def test_terminal_participant_releases_claims_and_wakes_exact_document(reporter, cause, initiator):
    registry, session, _, left, right, _ = connection_fixture()
    directory = endpoint_directory(registry, "alice", "bob")
    for driver, endpoint in ((left, "alice"), (right, "bob")):
        registry.observe_leg(session.call_id, driver.leg_id, kind=driver.leg.kind, role=driver.leg.role,
            endpoint_id=endpoint, state="ringing")
        registry.claim_endpoint(session.call_id, endpoint)
    port = bind_document_audio(left.leg, FrameAudioPort(input_format=PCM, output_format=PCM))
    lease = document(port, current=left.current)
    waiting = asyncio.create_task(lease.receive())
    try:
        await asyncio.sleep(0)
        intent = TerminationIntent(cause, initiator=initiator)
        assert await (left, right)[reporter].report_termination(intent)
        await session.terminated.wait()
        with pytest.raises(StaleMediaConnection):
            await waiting
        assert session.termination_intent == intent
        assert not registry.sessions and not session.endpoint_claims
        assert all(not directory.require(endpoint).active_call_id for endpoint in ("alice", "bob"))
        assert lease.released.is_set() and port.closed
        assert not await (left, right)[reporter].report_termination(intent)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_leg_frame_cleanup_survives_another_transport_failure():
    events = []
    from custom_components.voip_stack.pbx.call.media import MediaLeg

    class BrokenTransport(MediaLeg):
        def quiesce(self):
            events.append("quiesce")
        async def close(self, _reason):
            events.append("close")
            raise RuntimeError("transport cleanup failed")
    leg = CallLeg("browser:alice", LegKind.BROWSER)
    leg.observe("ringing", LegPhase.RINGING)
    leg.media = BrokenTransport(leg.leg_id)
    port = bind_document_audio(leg, FrameAudioPort(input_format=PCM, output_format=PCM))
    video = bind_document_video(leg, FrameVideoPort())
    lease, video_lease = document(port), document(video)
    with pytest.raises(RuntimeError, match="transport cleanup failed"):
        await leg.close("remote_hangup")
    assert leg.closed and port.closed and video.closed
    assert lease.released.is_set() and video_lease.released.is_set()
    assert events == ["quiesce", "close"]


@pytest.mark.asyncio
async def test_absent_document_media_is_never_replayed_after_admission():
    audio = FrameAudioPort(input_format=PCM, output_format=PCM)
    video = FrameVideoPort()
    video.configure("sendrecv")
    try:
        assert audio.send_pcm(pcm(1), PCM) == 0
        assert not video.emit(frame(b"before-document"))
        audio_lease, video_lease = document(audio), document(video)
        assert audio_lease.frames.empty() and video_lease.frames.empty()
        assert audio.send_pcm(pcm(2), PCM) == 1
        assert video.emit(frame(b"after-document"))
        assert await audio_lease.receive() == pcm(2)
        assert await video_lease.receive() == frame(b"after-document")
        assert audio_lease.frames.empty() and video_lease.frames.empty()
        assert video.suppressed_frames == 1
    finally:
        await asyncio.gather(audio.close(), video.close())


@pytest.mark.asyncio
async def test_failed_disconnect_restores_exact_queued_pcm_lease_and_observer():
    port = FrameAudioPort(input_format=PCM, output_format=PCM)
    received, tapped, ended = [], [], []
    previous = port.prepare_consumer("conversation", on_pcm=lambda data, _: received.append(data)).commit()
    port.observe_pcm(lambda data, _: tapped.append(data), ended.append)
    lease = document(port)
    port.send_pcm(pcm(1), PCM)
    detached = MediaConnection(port.prepare_disconnect("parking"))
    try:
        with pytest.raises(RuntimeError, match="publication failed"):
            with MutationJournal():
                detached.commit()
                port.send_pcm(pcm(9), PCM)
                raise RuntimeError("publication failed")
        assert previous.current and port.document is lease and lease.current
        assert await lease.receive() == pcm(1)
        assert lease.send(pcm(3))
        assert received == tapped == [pcm(3)]
        assert ended == [] and not lease.released.is_set()
        replacement = document(port, "reloaded")
        assert replacement.frames.empty() and lease.released.is_set()
        assert previous.current
    finally:
        await port.close()
    assert ended == ["media_ended"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["audio", "video"])
async def test_releasing_a_document_wakes_a_blocked_receiver_without_closing_membership(transport):
    port = (FrameAudioPort(input_format=PCM, output_format=PCM) if transport == "audio"
        else FrameVideoPort())
    lease = document(port)
    waiting = asyncio.create_task(lease.receive())
    try:
        await asyncio.sleep(0)
        assert lease.release()
        with pytest.raises(StaleMediaConnection):
            await waiting
        assert not port.closed and not port.quiesced
        successor = document(port)
        assert successor.current and not lease.current
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await port.close()


@pytest.mark.asyncio
async def test_video_keyframe_control_reaches_only_the_current_sending_peer():
    left, right = FrameVideoPort(), FrameVideoPort()
    left_document, right_document = document(left, "left"), document(right, "right")
    relation = FrameVideoConnection(left, right, left_direction="sendrecv",
        right_direction="sendrecv", is_current=lambda: True)
    try:
        await relation.prepare()
        relation.commit()
        for lease in (left_document, right_document):
            assert await lease.receive_control() == {"type": "media_update"}
            assert await lease.receive_control() == {"type": "force_key_frame", "feedback": "document"}
        assert left_document.request_key_frame()
        assert await right_document.receive_control() == {"type": "force_key_frame", "feedback": "document"}
        assert left_document.controls.empty()
        relation.set_directions("sendonly", "recvonly")
        for lease in (left_document, right_document):
            assert await lease.receive_control() == {"type": "media_update"}
        assert left_document.request_key_frame()
        assert right_document.controls.empty()
        old = right_document
        right_document = document(right, "reconnected")
        before_stale_request = left_document.controls.qsize()
        assert not old.request_key_frame()
        assert left_document.controls.qsize() == before_stale_request
    finally:
        await relation.stop()
        await asyncio.gather(left.close(), right.close())
