"""Real browser controls answer and retrieve SIP peers without a media-start bypass."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
import struct
import socket
import wave

import pytest

from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
from custom_components.voip_stack.core.media.ports import RtpPortLease
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.pbx.call.media import MediaLeg
from custom_components.voip_stack.pbx.bridge.connection import (
    ConnectionCommitReceipt, PreparedParticipantConnection,
)
from custom_components.voip_stack.pbx.call.session import CallLeg, CallSession
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.test_browser_logical_availability_ha import resources
from tests.support.shared_codec_browser import Card
from tests.support.shared_codec_peer import measure_tone
from tests.test_shared_account_codec_media_ha import measure_browser


pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


@dataclass(frozen=True)
class RtpResourceWitness:
    """Retain the actual RTP resources, including predecessors after teardown."""

    stream: MediaStream
    lease: RtpPortLease
    sockets: tuple[socket.socket, socket.socket]
    transports: tuple[asyncio.DatagramTransport, asyncio.DatagramTransport]
    descriptors: tuple[int, int]
    addresses: tuple[tuple, tuple]
    port: int

    @classmethod
    def capture(cls, stream: MediaStream) -> "RtpResourceWitness":
        stream.validate_binding(require_bound=True)
        assert stream.lease is not None
        assert stream.rtp_socket is not None and stream.rtcp_socket is not None
        assert stream.rtp_transport is not None and stream.rtcp_transport is not None
        sockets = (stream.rtp_socket, stream.rtcp_socket)
        return cls(stream, stream.lease, sockets,
                   (stream.rtp_transport, stream.rtcp_transport),
                   tuple(value.fileno() for value in sockets),
                   tuple(value.getsockname() for value in sockets), stream.local_port)

    def assert_current(self) -> None:
        self.stream.validate_binding(require_bound=True)
        assert not self.stream.closed and not self.lease.released
        assert self.stream.lease is self.lease and self.stream.local_port == self.port
        assert self.stream.rtp_socket is self.sockets[0]
        assert self.stream.rtcp_socket is self.sockets[1]
        assert self.stream.rtp_transport is self.transports[0]
        assert self.stream.rtcp_transport is self.transports[1]
        assert tuple(value.fileno() for value in self.sockets) == self.descriptors
        assert tuple(value.getsockname() for value in self.sockets) == self.addresses
        assert not any(value.is_closing() for value in self.transports)

    def assert_closed(self) -> None:
        assert self.stream.closed and self.lease.released
        assert all(value.fileno() == -1 for value in self.sockets)
        assert all(value.is_closing() for value in self.transports)


@dataclass(frozen=True)
class SipParticipantWitness:
    """Separate permanent SIP participation from replaceable media consumers."""

    session: CallSession
    leg: CallLeg
    driver: SipLegDriver
    client: SipCallClient
    media: MediaLeg
    audio: AudioMediaLeg
    audio_resources: RtpResourceWitness
    video_resources: RtpResourceWitness | None
    codecs: tuple[object, object, object]
    dialog_identity: tuple[str, str, str]

    @classmethod
    def capture(cls, session: CallSession, endpoint_id: str, *, video: bool) -> "SipParticipantWitness":
        legs = [leg for leg in session.legs.values()
                if leg.endpoint_id == endpoint_id and leg.sip_call_id]
        assert len(legs) == 1
        leg = legs[0]
        assert isinstance(leg.driver, SipLegDriver)
        assert isinstance(leg.dialog, SipCallClient)
        assert isinstance(leg.media, MediaLeg)
        audio = leg.media.audio
        assert isinstance(audio, AudioMediaLeg)
        ids = leg.dialog.dialog_ids
        assert leg.sip_call_id == ids.call_id and ids.local_tag and ids.remote_tag
        video_resources = None
        if video:
            assert isinstance(leg.media.video, MediaStream)
            video_resources = RtpResourceWitness.capture(leg.media.video)
        return cls(session, leg, leg.driver, leg.dialog, leg.media, audio,
                   RtpResourceWitness.capture(audio.stream), video_resources,
                   (audio.receiver, audio.encoder, audio.sender),
                   (ids.call_id, ids.local_tag, ids.remote_tag))

    def assert_current(self) -> None:
        assert self.session.legs.get(self.leg.leg_id) is self.leg
        assert self.leg.driver is self.driver and self.driver.current()
        assert self.driver.session is self.session and self.driver.leg is self.leg
        assert self.leg.dialog is self.client and self.driver.client is self.client
        ids = self.client.dialog_ids
        assert (ids.call_id, ids.local_tag, ids.remote_tag) == self.dialog_identity
        assert self.leg.sip_call_id == self.dialog_identity[0]
        assert self.leg.media is self.media and not self.media.closed
        assert self.media.audio is self.audio and self.audio.stream is self.audio_resources.stream
        assert self.audio.receiver is self.codecs[0]
        assert self.audio.encoder is self.codecs[1]
        assert self.audio.sender is self.codecs[2]
        self.audio_resources.assert_current()
        if self.video_resources is not None:
            assert self.media.video is self.video_resources.stream
            self.video_resources.assert_current()

    def assert_closed(self) -> None:
        assert self.leg.closed and not self.driver.current() and self.media.closed
        self.audio_resources.assert_closed()
        if self.video_resources is not None:
            self.video_resources.assert_closed()

    @property
    def streams(self) -> tuple[RtpResourceWitness, ...]:
        return (self.audio_resources,) + ((self.video_resources,) if self.video_resources else ())


def browser_resources_quiescent(stats: dict) -> bool:
    """Observe historical browser objects while its control connection is live."""
    resources = stats["browser_resources"]
    # The gesture-unlocked page ringtone outlives calls. Verify its playback
    # separately and require every historical call context to have closed.
    contexts = [item for item in resources["audio_contexts"] if not item["ringtone"]]
    return bool(resources["tracks"] and contexts and resources["media_sockets"]
                and not resources["ringtone_active"]
                and all(track["state"] == "ended" for track in resources["tracks"])
                and all(context["state"] == "closed" for context in contexts)
                and all(sock["state"] == 3 for sock in resources["media_sockets"])
                and stats["progress"]["localMediaResources"] == 0
                and not stats["progress"]["attachPending"]
                and stats["progress"]["phoneOperations"] == 0)


def assert_browser_authorization(stats: dict, session: CallSession, user_id: str) -> CallLeg:
    """Authorize from the server projection/grant, independently of local media."""
    snapshot = stats["server_snapshot"]
    assert snapshot["call_id"] == session.call_id
    assert snapshot["generation"] == session.generation
    assert snapshot["can_attach_media"] is True
    assert snapshot["media_owner"] in {"self", "available"}
    participant = find_document_participant(session, snapshot["endpoint_id"],
        media_client_id=stats["card"]["mediaClientId"])
    assert participant is not None and participant.driver.current()
    grant = session.controllers.document_grant_for(participant.leg_id)
    assert grant is not None and grant.leg is participant
    assert grant.document_id == stats["card"]["mediaClientId"] and grant.user_id == user_id
    return participant


async def until(predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.01)


async def peer_dialog_identity(peer, expected: str) -> dict:
    """Read the independent peer's dialog accepted from the real SIP exchange."""
    offset = len(peer.read())
    await asyncio.to_thread(peer.command, "/callstat")

    def identities():
        plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", peer.read()[offset:])
        return re.findall(r"\baf=\S+ id=([^\s]+)", plain)

    await until(identities)
    observed = identities()
    assert observed == [expected]
    return {"scope": "Independent Baresip /callstat dialog observation; no raw packet capture",
            "sip_call_id": observed[0], "console": peer.read()[offset:]}


async def media_stats(card, predicate, seconds=6):
    async with asyncio.timeout(seconds):
        while True:
            stats = await card.command("stats")
            if predicate(stats):
                return stats
            await asyncio.sleep(.02)


def only_new_streams(stats, old_requests):
    """The retained Call-ID can have two successive, independent browser sockets."""
    selected = {identity: call for identity, call in stats["calls"].items()
                if identity not in old_requests}
    return {**stats, "calls": selected,
            "streams": [stream for stream in stats["streams"]
                        if stream["request_id"] in selected]}


def audio_suffixes(stats, offsets):
    """Measure fresh PCM written after a captured cleanup interleaving."""
    result = {}
    for stream in stats["streams"]:
        key = (stream["request_id"], stream["direction"])
        if key not in offsets:
            continue
        fmt = stats["formats"][key[0]][0 if key[1] == "tx" else 1]
        rate, pcm_format, channels, _frame = fmt.split(":")
        content = Path(stream["file"]).read_bytes()[offsets[key]:]
        width = {"s16le": 2, "s24le": 3, "s32le": 4, "f32le": 4}[pcm_format]
        if len(content) < int(rate) * int(channels) * width // 2:
            return None
        result[key[1]] = {**measure_tone(content, int(rate),
            450 if key[1] == "rx" else 650, pcm_format=pcm_format, channels=int(channels)),
            "bytes_after_cleanup": len(content), "wire_pcm_format": fmt}
    return result if set(result) == {"rx", "tx"} else None


def appended_recording_tone(path, previous_bytes):
    """Measure only independent peer samples written after the parking boundary."""
    raw = path.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    with wave.open(str(path), "rb") as reader:
        rate, width, channels = reader.getframerate(), reader.getsampwidth(), reader.getnchannels()
    assert width == 2 and channels == 1
    offset = 12
    while offset + 8 <= len(raw):
        kind, size = raw[offset:offset + 4], struct.unpack_from("<I", raw, offset + 4)[0]
        start = offset + 8
        if kind == b"data":
            first = start + max(0, (previous_bytes - start + width - 1) // width) * width
            return measure_tone(raw[first:start + size], rate, 650)
        offset = start + size + size % 2
    raise AssertionError("Independent Baresip recording has no data chunk")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 12}], indirect=True)
@pytest.mark.parametrize("registered_phones", [
    {"audio_codecs": {"transfer_a": "PCMU/8000/1", "transfer_b": "PCMU/8000/1"}},
], indirect=True)
async def test_dashboard_answer_press_cannot_cross_two_registered_callers(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch,
):
    runtime = canonical_browser
    first, second, _ = registered_phones
    card = Card()
    monkeypatch.setenv("VOIP_PICKUP_SURFACE", "dashboard")

    async def ring(peer):
        await asyncio.to_thread(peer.command, f"/dial {runtime.browser_endpoint_id}")
        await card.command("wait-answer")
        session, = runtime.calls.sessions.values()
        return session

    try:
        await card.start(runtime, hass_ws_client, tmp_path / "chromium", hass_admin_user,
                         driver_path=Path(__file__).parent / "support/browser_pickup_chromium.py")
        original = await ring(first)
        assert await card.command("press-answer", call_id=original.call_id) == "transfer_a"
        await asyncio.to_thread(first.command, "/hangup")
        await until(lambda: not runtime.calls.sessions and resources(runtime)["call_scoped_quiescent"])
        replacement = await ring(second)
        assert replacement.call_id != original.call_id
        assert await card.command("release-answer", call_id=replacement.call_id) == "transfer_b"
        ringing = await card.command("stats")
        assert not any(row.get("service") in {"answer", "decline"} for row in ringing["requests"])
        assert not ringing["progress"]["starting"] and not ringing["dashboard"]["pending"]
        assert not ringing["browser_resources"]["tracks"] and not replacement.answer_committed

        # A fresh press must still answer exactly once and attach both directions.
        await card.command("answer")
        await asyncio.to_thread(second.wait_for, "Call established", 5)
        connected = await media_stats(card, lambda s: s["card"]["stats"].get("received", 0) >= 55
                                      and s["card"]["stats"].get("sent", 0) >= 55)
        assert sum(row.get("service") == "answer" for row in connected["requests"]) == 1
        assert_browser_authorization(connected, replacement, hass_admin_user.id)
        measure_browser(connected, replacement.call_id, "rx", 550)
        measure_browser(connected, replacement.call_id, "tx", 650)
        await card.command("hangup")
        await until(lambda: not runtime.calls.sessions and resources(runtime)["call_scoped_quiescent"])
        await media_stats(card, browser_resources_quiescent)
    finally:
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await card.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True)
@pytest.mark.parametrize(("surface", "registered_phones"), [
    pytest.param("card", {"audio_codecs": {"transfer_a": "PCMU/8000/1"}}, id="card-audio"),
    pytest.param("dashboard", {"audio_codecs": {"transfer_a": "PCMU/8000/1"}}, id="dashboard-audio"),
    pytest.param("card", {"audio_codecs": {"transfer_a": "PCMU/8000/1"},
                 "video": ("transfer_a",), "video_keyframe_interval": 1}, id="card-video-camera-off"),
    pytest.param("dashboard", {"audio_codecs": {"transfer_a": "PCMU/8000/1"},
                 "video": ("transfer_a",), "video_keyframe_interval": 1}, id="dashboard-video-camera-off"),
], indirect=["registered_phones"])
async def test_real_browser_call_to_parked_sip_peer_activates_audio_before_service_result(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch, surface,
):
    runtime = canonical_browser
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    receive_video = bool(runtime.runtime.transport_config.get("experimental_sip_video"))
    monkeypatch.setenv("VOIP_PICKUP_SURFACE", surface)
    if surface == "dashboard":
        # Test-only speed-dial presentation is read through native get_states.
        # Keep it separate from backend route mappings: a route alias literally
        # named 701 would intentionally conflict with the parking namespace.
        # Commands, phone state, SIP routing and media authorization stay native.
        from homeassistant.helpers import entity_registry as er
        from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json

        directory = [RosterEntry("peer-shortcut", name="External SIP peer", number="transfer_a"),
                     RosterEntry("parking-shortcut", name="Retrieve parked call", number="701")]
        sensor = er.async_get(runtime.hass).async_get_entity_id("sensor", "voip_stack", "voip_stack_phonebook")
        assert sensor
        runtime.hass.states.async_set(sensor, str(len(directory)), {"roster_json": dump_roster_json(directory)})
    card, peer = Card(), registered_phones[0]
    entered, readiness = asyncio.Event(), []
    evidence = {"route": f"real Chromium {surface} -> registered Baresip -> park -> same {surface} calls 701",
                "manual_media_activation": False, "physical_device": False, "receive_video": receive_video,
                "directory_scope": "Two UI-only fixture shortcuts, not validation of the user's home catalog"
                    if surface == "dashboard" else "Native registered peer dialed by account name"}
    playback = None
    native_wait = BrowserPlayback.wait_ready
    baseline_recordings = {}
    commit_checks = []
    result_checks = []
    committed_receipts = []
    lease_releases = {}
    released_lease_owners = {}
    phase = "initial"
    native_commit = PreparedParticipantConnection.commit
    native_release = RtpPortLease.release

    def observe_commit(preparation, *args, **kwargs):
        value = native_commit(preparation, *args, **kwargs)
        receipt = preparation.receipt
        committed_receipts.append((phase, receipt))
        if isinstance(receipt, ConnectionCommitReceipt):
            session = receipt.session
            commit_checks.append({
                "phase": phase, "receipt_id": id(receipt), "call_id": session.call_id,
                "receipt_current": receipt.current,
                "control_current": receipt.control is session.control,
                "connection_current": receipt.connection
                    is session.state_runtime.resource_for(session.call_id, "relay"),
                "participant_ids": [leg.leg_id for leg in receipt.participants],
                "participants_current": [session.legs.get(leg.leg_id) is leg
                    for leg in receipt.participants],
                "attachments_current": [attachment.current for attachment in receipt.attachments],
            })
        else:
            commit_checks.append({"phase": phase, "invalid_receipt": type(receipt).__name__})
        return value

    def observe_release(lease):
        released_lease_owners[id(lease)] = lease
        lease_releases[id(lease)] = lease_releases.get(id(lease), 0) + 1
        return native_release(lease)

    monkeypatch.setattr(PreparedParticipantConnection, "commit", observe_commit)
    monkeypatch.setattr(RtpPortLease, "release", observe_release)

    from custom_components.voip_stack.pbx.call.route_receipt import TransferResult
    native_committed_for = TransferResult.committed_for

    def observe_committed(result, session):
        accepted = native_committed_for(result, session)
        receipt = result.receipt
        result_checks.append({"accepted": accepted, "status": result.status,
            "committed": result.committed, "receipt": type(receipt).__name__,
            "receipt_current": bool(receipt is not None and receipt.current),
            "destination": session.participants.dest_endpoint_id,
            "metadata_destination": session.metadata.get("dest_endpoint_id"),
            "live": session.live,
            "control_current": receipt is not None and getattr(receipt, "control", None) is session.control,
            "connection_current": receipt is not None and getattr(receipt, "connection", None)
                is session.state_runtime.resource_for(session.call_id, "relay"),
            "participants_current": [session.legs.get(leg.leg_id) is leg
                for leg in getattr(receipt, "participants", ())],
            "attachments_current": [attachment.current for attachment in getattr(receipt, "attachments", ())]})
        return accepted

    monkeypatch.setattr(TransferResult, "committed_for", observe_committed)

    async def observe_ready(owner, *, fail_on_detach=False):
        nonlocal playback
        playback = owner
        readiness.append({"event": "wait_ready_enter", "slot_present": "701" in lot.calls,
                          "ready": owner._ready, "attached": owner._connection is not None})
        entered.set()
        try:
            result = await native_wait(owner, fail_on_detach=fail_on_detach)
            readiness.append({"event": "wait_ready_completed", "ready": owner._ready,
                              "slot_present": "701" in lot.calls})
            return result
        except BaseException as error:
            readiness.append({"event": "wait_ready_failed", "error": type(error).__name__})
            raise

    try:
        await card.start(runtime, hass_ws_client, tmp_path / "chromium", hass_admin_user,
                         driver_path=Path(__file__).parent / "support/browser_pickup_chromium.py")
        await card.command("dial", destination="transfer_a")
        await asyncio.to_thread(peer.wait_for, "Call established", 5)
        before = await media_stats(card, lambda s: s["card"]["stats"].get("received", 0) >= 40
                                   and s["card"]["stats"].get("sent", 0) >= 40)
        call_id = before["card"]["callId"]
        assert call_id and before["card"]["localMediaCallId"] == call_id
        original_session = runtime.calls.get_session(call_id)
        assert original_session is not None and original_session.live
        initial_browser = assert_browser_authorization(before, original_session, hass_admin_user.id)
        initial_driver = initial_browser.driver
        initial_grant = original_session.controllers.document_grant_for(initial_browser.leg_id)
        initial_frames = document_audio_port(initial_browser)
        assert isinstance(initial_frames, FrameAudioPort)
        initial_lease = initial_frames.document
        assert initial_lease is not None and initial_lease.current
        evidence["initial"] = {"call_id": call_id,
            "browser_rx": measure_browser(before, call_id, "rx", 450),
            "browser_tx": measure_browser(before, call_id, "tx", 650)}
        if receive_video:
            before = await media_stats(card, lambda s: s["card"].get("video", {}).get("rendered", 0) > 0)
            assert before["card"]["videoActive"] and before["card"]["video"].get("sent", 0) == 0
            evidence["initial"]["receive_video_camera_off"] = before["card"]["video"]
        else:
            assert not before["card"]["videoActive"]
        sip = SipParticipantWitness.capture(original_session, "transfer_a", video=receive_video)
        sip.assert_current()
        evidence["peer_dialog_initial"] = await peer_dialog_identity(peer, sip.dialog_identity[0])
        evidence["sip_participation"] = {
            "public_call_id": original_session.call_id, "leg_id": sip.leg.leg_id,
            "sip_call_id": sip.dialog_identity[0], "local_tag": sip.dialog_identity[1],
            "remote_tag": sip.dialog_identity[2], "driver_type": type(sip.driver).__name__,
            "rtp_ports": [owner.port for owner in sip.streams],
            "socket_descriptors": [owner.descriptors for owner in sip.streams],
        }
        lot = get_parking_lot(runtime.hass)
        phase = "parking"
        await card.command("park")
        await until(lambda: "701" in lot.calls)
        parked = lot.calls["701"]
        assert parked.session is original_session and parked.session.live
        after_park = await media_stats(card, lambda s: s["card"]["state"] == "idle"
                                      and not s["card"]["callId"]
                                      and not s["progress"]["attachPending"]
                                      and not s["progress"]["pending"]
                                      and browser_resources_quiescent(s))
        sip.assert_current()
        evidence["peer_dialog_parked"] = await peer_dialog_identity(peer, sip.dialog_identity[0])
        assert initial_browser.closed
        assert all(lease_releases.get(id(owner.lease), 0) == 0 for owner in sip.streams)
        assert all(track["stop_calls"] == 1 for track in after_park["browser_resources"]["tracks"])
        assert after_park["browser_resources"]["control_sockets"] == [{"state": 1}]
        evidence["parked"] = after_park
        old_requests = {event["request_id"] for event in after_park["wire_events"]
                        if event["event"] == "audio_ws_created"}
        baseline_recordings = {path.name: path.stat().st_size
                               for path in (tmp_path / "transfer_a").glob("*-dec.wav")}
        monkeypatch.setattr(BrowserPlayback, "wait_ready", observe_ready)
        phase = "pickup"
        await card.command("dial", destination="701")
        await asyncio.wait_for(entered.wait(), 4)
        await card.command("prepared-barrier")
        prepared = await card.command("stats")
        evidence["prepared"] = prepared
        pending_call = any(row["pending"] and row.get("service") == "call"
                           and row.get("destination") == "701" for row in prepared["requests"])
        no_new_socket = not (set(prepared["calls"]) - old_requests)
        blocked = bool(pending_call and no_new_socket and not prepared["progress"]["attachPending"]
                   and not playback._ready and playback._connection is None
                   and (prepared["progress"]["starting"] or prepared["progress"].get("intent")))
        # This is an observed dependency cycle, not a 15-second inactivity guess:
        # HA is awaiting READY, the real prepared event was handled by the card,
        # control requests have drained, and no browser media attach can progress.
        assert not blocked, {
            "cycle": "call_service reply waits for browser READY while card waits for the reply",
            "backend": readiness, "browser": prepared["progress"],
            "prepared_snapshots": prepared["audio_path_observations"],
            "wire_events": prepared["wire_events"],
        }
        after = await media_stats(card, lambda s: bool(set(s["calls"]) - old_requests)
                                  and s["card"]["callId"] == call_id
                                  and s["card"]["stats"].get("received", 0) >= 60
                                  and s["card"]["stats"].get("sent", 0) >= 60)
        await until(lambda: not lot.calls)
        assert readiness[0]["slot_present"] and readiness[-1]["event"] == "wait_ready_completed"
        assert readiness[-1]["ready"] and readiness[-1]["slot_present"]
        request = next(event for event in after["wire_events"]
                       if event["event"] == "service_request" and event.get("destination") == "701")
        result = next(event for event in after["wire_events"]
                      if event["event"] == "service_result" and event["id"] == request["id"])
        ready = [event for event in after["wire_events"] if event["event"] == "audio_ready"
                 and event["request_id"] not in old_requests]
        assert ready and result["success"] and request["timestamp"] < ready[0]["timestamp"] < result["timestamp"]
        latest = only_new_streams(after, old_requests)
        evidence["retrieved"] = {"browser_rx": measure_browser(latest, call_id, "rx", 450),
                                 "browser_tx": measure_browser(latest, call_id, "tx", 650),
                                 "stats": after}
        if receive_video:
            after = await media_stats(card, lambda s: s["card"].get("video", {}).get("rendered", 0) > 0)
            assert after["card"]["videoActive"] and after["card"]["video"].get("sent", 0) == 0
            evidence["retrieved"]["receive_video_camera_off"] = after["card"]["video"]
        call_request = next(row for row in after["requests"]
                            if row.get("service") == "call" and row.get("destination") == "701")
        assert call_request["send_video"] is False
        assert peer.read().count("Call established") == 1
        assert runtime.calls.get_session(call_id) is parked.session and parked.session.live
        sip.assert_current()
        evidence["peer_dialog_retrieved"] = await peer_dialog_identity(peer, sip.dialog_identity[0])
        recovered_browser = assert_browser_authorization(after, parked.session, hass_admin_user.id)
        assert recovered_browser is not initial_browser
        assert initial_browser.closed and not initial_driver.current()
        assert after["card"]["localMediaCallId"] == call_id
        pickup_receipts = [receipt for event, receipt in committed_receipts if event == "pickup"]
        assert len(pickup_receipts) == 1, "One pickup adopts exactly one committed conversation"
        receipt = pickup_receipts[0]
        assert isinstance(receipt, ConnectionCommitReceipt) and receipt.current
        assert receipt.session is original_session
        assert len(receipt.participants) == 2
        assert any(leg is sip.leg for leg in receipt.participants)
        assert any(leg is recovered_browser for leg in receipt.participants)
        assert len(receipt.attachments) == 2 and all(value.current for value in receipt.attachments)
        checks = [check for check in commit_checks if check["phase"] == "pickup"]
        assert len(checks) == 1 and checks[0]["receipt_id"] == id(receipt)
        assert checks[0]["receipt_current"] and checks[0]["control_current"]
        assert checks[0]["connection_current"]
        assert checks[0]["participants_current"] == [True, True]
        assert checks[0]["attachments_current"] == [True, True]
        assert all(lease_releases.get(id(owner.lease), 0) == 0 for owner in sip.streams)
        # A retired document may reuse its routing label. Authority belongs to
        # its captured participation, driver, grant, frame lease and receipt.
        recovered_driver = recovered_browser.driver
        recovered_media = recovered_browser.media
        recovered_grant = original_session.controllers.document_grant_for(recovered_browser.leg_id)
        recovered_frames = document_audio_port(recovered_browser)
        assert isinstance(recovered_frames, FrameAudioPort)
        recovered_lease = recovered_frames.document
        recovered_attachment = recovered_frames.attachment
        assert recovered_grant is not initial_grant
        assert recovered_driver is not initial_driver and recovered_frames is not initial_frames
        assert recovered_lease is not None and recovered_lease.current
        offsets = {(stream["request_id"], stream["direction"]): Path(stream["file"]).stat().st_size
                   for stream in only_new_streams(after, old_requests)["streams"]}
        stale_intent = TerminationIntent(TerminalReason.CANCELLED)
        await initial_browser.close("cancelled")
        with pytest.raises(RuntimeError, match="participation has ended or moved"):
            await initial_driver.hangup(stale_intent)
        assert await initial_driver.report_termination(stale_intent) is False
        assert initial_lease.release() is False
        assert initial_lease.send(bytes(initial_frames.input_format.nominal_frame_bytes)) is False
        assert original_session.legs.get(recovered_browser.leg_id) is recovered_browser
        assert recovered_browser.driver is recovered_driver and recovered_driver.current()
        assert recovered_browser.media is recovered_media
        assert original_session.controllers.document_grant_for(recovered_browser.leg_id) is recovered_grant
        assert recovered_grant.leg is recovered_browser
        assert document_audio_port(recovered_browser) is recovered_frames and not recovered_frames.closed
        assert recovered_frames.document is recovered_lease and recovered_lease.current
        assert recovered_frames.attachment is recovered_attachment and recovered_attachment.current
        assert receipt.current and receipt.control is original_session.control
        assert all(attachment.current for attachment in receipt.attachments)
        sip.assert_current()
        after_stale_cleanup = await media_stats(card, lambda stats: audio_suffixes(stats, offsets) is not None)
        evidence["successor_after_old_cleanup"] = {
            "previous_label": initial_browser.leg_id, "current_label": recovered_browser.leg_id,
            "distinct_participation": recovered_browser is not initial_browser,
            "previous_driver_current": initial_driver.current(),
            "receipt_current": receipt.current,
            "fresh_pcm": audio_suffixes(after_stale_cleanup, offsets),
        }
        captured_tasks = tuple(original_session.tasks | original_session.cleanup_tasks)
        phase = "cleanup"
        await card.command("hangup")
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
        cleanup_browser = await media_stats(card, browser_resources_quiescent)
        sip.assert_closed()
        assert recovered_browser.closed
        assert all(task.done() for task in captured_tasks)
        assert all(task.done() for task in original_session.tasks | original_session.cleanup_tasks)
        assert not original_session.task_failures
        assert all(lease_releases.get(id(owner.lease), 0) == 1 for owner in sip.streams)
        local_resources = cleanup_browser["browser_resources"]
        assert all(track["stop_calls"] == 1 for track in local_resources["tracks"])
        assert all(track["kind"] == "audio" for track in local_resources["tracks"])
        assert len(local_resources["tracks"]) > len(after_park["browser_resources"]["tracks"])
        assert len(local_resources["media_sockets"]) > len(after_park["browser_resources"]["media_sockets"])
        assert local_resources["control_sockets"] == [{"state": 1}]
        assert not cleanup_browser["card"]["callId"]
        assert not cleanup_browser["progress"]["localMediaCallId"]
        evidence["browser_cleanup_before_process_close"] = cleanup_browser
        evidence["sip_lease_release_count"] = {
            str(owner.port): lease_releases[id(owner.lease)] for owner in sip.streams}
        evidence["captured_call_tasks_drained"] = [task.get_name() for task in captured_tasks]
        await asyncio.to_thread(peer.close)
        received = []
        for path in (tmp_path / "transfer_a").glob("*-dec.wav"):
            try:
                received.append(appended_recording_tone(path, baseline_recordings.get(path.name, 0)))
            except AssertionError:
                continue
        assert received, "The SIP peer must decode new browser microphone PCM after pickup"
        evidence["independent_peer_rx_after_park"] = received
        evidence["cleanup"] = resources(runtime)
    finally:
        evidence["readiness"] = readiness
        evidence["commit_checks"] = commit_checks
        evidence["result_checks"] = result_checks
        if card.process is not None and card.process.returncode is None:
            try:
                evidence["last_browser"] = await card.command("stats")
            except (TimeoutError, RuntimeError, BrokenPipeError) as error:
                evidence["driver_error"] = str(error)
        (tmp_path / "BROWSER_PARKING_CALL.json").write_text(json.dumps(evidence, indent=2) + "\n")
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await card.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 12}], indirect=True)
@pytest.mark.parametrize("surface", ["card", "dashboard"])
@pytest.mark.parametrize("method", ["dial", "retrieve"])
@pytest.mark.timeout(60)
async def test_registered_p4_source_retrieved_by_chromium_surface(
    canonical_browser, hass_ws_client, hass_admin_user, tmp_path, monkeypatch, surface, method,
):
    """Retain the registered P4 UAS and prove both RTP tones across pickup, then close."""
    from homeassistant.config_entries import ConfigSubentry

    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.runtime.entry import integration_services
    from tests.support.p4_parking_peer import P4ParkingPeer

    lab = canonical_browser
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "sip_registrar_enabled": True,
        "parking": {**entry.data["parking"], "enabled": True}})
    raw = ConfigSubentry(subentry_type="phone", title="Waveshare P4 Touch", unique_id="phone:P4",
        data={"kind": "sip_account", "name": "Waveshare P4 Touch", "username": "P4",
              "password": "isolated-test-only", "username_source": "user"})
    lab.hass.config_entries.async_add_subentry(entry, raw)
    lab.runtime.endpoints.register(endpoint_from_subentry(entry, raw))
    registrar = integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    account = SipAccount("P4", raw.title, raw.data["password"])
    registrar.update_accounts([*registrar.accounts.values(), account])
    peer = P4ParkingPeer(account, lab.runtime.transport_config["sip_port"])
    card = Card()
    monkeypatch.setenv("VOIP_PICKUP_SURFACE", surface)
    evidence = {"surface": surface, "route": "registered simulated P4 -> Casa -> park 701 -> Casa pickup",
        "hardware": False, "camera": "audio-only offer", "phases": {}}

    async def verify_audio(phase, call, old_requests=()):
        last = None
        try:
            async with asyncio.timeout(9):
                while True:
                    stats = await card.command("stats")
                    current = only_new_streams(stats, old_requests)
                    try:
                        decoded = peer.decoded_rx()
                        evidence["phases"][phase] = {
                            "p4_microphone_at_browser": measure_browser(current, call.call_id, "rx", 450),
                            "browser_microphone_at_p4": measure_tone(decoded, peer.client.dialog.recv_format.sample_rate, 650),
                            "p4_received_rtp": peer.receive_clock(),
                        }
                        return stats
                    except (AssertionError, KeyError) as error:
                        last = error
                        await asyncio.sleep(.07)
        except TimeoutError:
            raise AssertionError(f"Missing duplex audio at {phase}: {last}") from None

    try:
        await peer.start()
        contacts = registrar.registered_contacts(account.username)
        assert len(contacts) == 1
        lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        if surface == "dashboard" and method == "dial":
            from homeassistant.helpers import entity_registry as er
            from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
            sensor = er.async_get(lab.hass).async_get_entity_id("sensor", "voip_stack", "voip_stack_phonebook")
            assert sensor
            entries = [RosterEntry("parking-shortcut", name="Retrieve parked call", number="701")]
            lab.hass.states.async_set(sensor, "1", {"roster_json": dump_roster_json(entries)})
        await card.start(lab, hass_ws_client, tmp_path / "p4-chromium", hass_admin_user,
                         driver_path=Path(__file__).parent / "support/browser_pickup_chromium.py")
        target = lab.browser_subentry.data["username"]
        assert await peer.client.invite(target=target, remote_host="127.0.0.1",
            remote_sip_port=peer.sip_port, timeout=4) == "ringing"
        call = lab.calls.get_session(peer.client.dialog_ids.call_id)
        assert call is not None and call.participants.source_endpoint_id == "P4"
        await card.command("wait-answer")
        await card.command("answer")
        assert await peer.client.wait_for_final(timeout=4) == "in_call"
        accepted = peer.client.dialog
        assert (accepted.send_format.encoding, accepted.send_format.sample_rate, accepted.send_format.frame_ms) == ("L16", 16000, 20)
        assert (accepted.recv_format.encoding, accepted.recv_format.sample_rate, accepted.recv_format.frame_ms) == ("L16", 48000, 10)
        peer.start_media()
        first = await verify_audio("established", call)
        source = call.legs[peer.client.dialog_ids.call_id]
        owner = source.media
        manager = integration_services(lab.hass).get("udp_listener")
        key = manager.dialog_key(source.sip_call_id)
        assert key is not None and source.driver.current()
        stream = RtpResourceWitness.capture(owner.audio.stream)
        initial = assert_browser_authorization(first, call, hass_admin_user.id)
        evidence.update(call_id=call.call_id, generation=call.generation, source_leg=source.leg_id,
            source_rtp_port=stream.port, p4_tx=peer.client.dialog.send_format.wire_token(),
            p4_rx=peer.client.dialog.recv_format.wire_token())
        lot = get_parking_lot(lab.hass)
        await card.command("park")
        await until(lambda: "701" in lot.calls)
        parked = await media_stats(card, browser_resources_quiescent)
        assert call.legs[source.leg_id] is source and source.media is owner and key == manager.dialog_key(source.sip_call_id)
        stream.assert_current()
        old_requests = {event["request_id"] for event in parked["wire_events"] if event["event"] == "audio_ws_created"}
        peer.received.clear()
        await card.command(method, destination="701")
        recovered = await verify_audio("retrieved", call, old_requests)
        assert (evidence["phases"]["established"]["p4_received_rtp"]["ssrc"]
                == evidence["phases"]["retrieved"]["p4_received_rtp"]["ssrc"])
        picker = assert_browser_authorization(recovered, call, hass_admin_user.id)
        assert picker is not initial and source.media is owner and source.driver.current()
        assert key == manager.dialog_key(source.sip_call_id) and "701" not in lot.calls
        stream.assert_current()
        await card.command("hangup")
        await until(lambda: peer.client.dialog is None and not [s for s in lab.calls.sessions.values() if s.live])
        idle = await media_stats(card, browser_resources_quiescent)
        await until(lambda: stream.lease.released and not lab.runtime.rtp_port_pool.snapshot().used_ports)
        stream.assert_closed()
        assert not call.tasks and not call.cleanup_tasks and not call.task_failures
        assert not lot.calls and not idle["card"]["callId"]
        assert len(registrar.registered_contacts(account.username)) == 1
        assert resources(lab)["call_scoped_quiescent"]
        evidence["cleanup"] = {"resources": resources(lab), "browser": idle["browser_resources"],
                               "slot_empty": True, "source_rtp_lease_released": True}
    finally:
        try:
            await card.close()
        finally:
            await peer.close()
            (tmp_path / "p4-park-evidence.json").write_text(json.dumps(evidence, indent=2, default=str))
