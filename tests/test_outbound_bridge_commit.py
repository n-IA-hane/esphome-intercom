"""Outbound publication keeps real, permanent leg media under one HA owner.

The SIP answer sender is the controlled boundary. Registry policy, allocation,
RTP/RTCP, codecs, connection publication and cleanup are production objects.
Independent UDP peers verify the resulting media path.
"""
from __future__ import annotations

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack import outbound_bridge_commit as module
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.media_ports import RtpPortReservation
from custom_components.voip_stack.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.runtime_data import VoipStackRuntime
from custom_components.voip_stack.sip_client import SipDialog
from custom_components.voip_stack.sip_listener import SipInvite

pytestmark = pytest.mark.ha


def _datagram():
    value = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    value.bind(("127.0.0.1", 0))
    value.setblocking(False)
    return value


def _dialog(call_id, peer, local_port, fmt):
    return SipDialog(target="desk", remote_host="127.0.0.1", remote_sip_port=5060,
        remote_rtp_host="127.0.0.1", remote_rtp_port=peer.getsockname()[1],
        local_rtp_port=local_port, call_id=call_id,
        local_uri="sip:ha@127.0.0.1", remote_uri="sip:desk@127.0.0.1",
        send_format=fmt, recv_format=fmt, send_formats=(fmt,), recv_formats=(fmt,))


class SignalingBoundary:
    """An accepted typed dialog; native peer suites cover its wire exchange."""

    def __init__(self, dialog, reservation):
        self.dialog = dialog
        self.dialog_ids = SimpleNamespace(call_id=dialog.call_id)
        self.media_reservation = reservation
        self.audio_rtp_socket = self.audio_rtcp_socket = self.audio_media = None
        self.video_rtp_socket = self.video_rtcp_socket = self.video_stream = None
        self.local_video_rtp_port = 0
        self.max_forwards = 70
        self.on_connected_identity = self.on_media_update = self.on_refer = None
        self.connected_party, self.connected_uri = "desk", dialog.remote_uri
        self.closed = self.terminated = 0
        self.ended = asyncio.Event()
        self.signaling_saw_live_media = []

    async def wait_for_dialog_termination(self):
        await self.ended.wait()
        return "remote_hangup"

    async def terminate(self):
        self.terminated += 1
        if self.audio_media is not None:
            stream = self.audio_media.stream
            self.signaling_saw_live_media.append((stream.rtp_socket.fileno(),
                stream.rtcp_socket.fileno(), stream.lease.released, stream.quiesced))

    async def close(self):
        self.closed += 1
        self.ended.set()

    async def async_update_connected_identity(self, name, uri, *, expected_dialog, is_current):
        return self.dialog is expected_dialog and is_current()


class BrowserPcmBoundary:
    """Browser PCM input/output using the actual leg attachment protocol."""

    def __init__(self, leg):
        self.audio_leg, self.prepared_attachment = leg, None
        self.received = asyncio.Queue()

    def prepare_attachment(self, audio_leg=None):
        target = audio_leg or self.audio_leg
        self.prepared_attachment = target.prepare_consumer(self,
            on_pcm=lambda pcm, fmt: self.received.put_nowait((pcm, fmt)),
            pcm_format=target.receiver.output_pcm, variable_pcm=True)
        return self.prepared_attachment

    def activate_attachment(self, *, prepared=None):
        prepared = prepared if prepared is not None else self.prepared_attachment
        assert prepared.attachment.current
        self.audio_leg = prepared.leg


class BridgeHarness:
    def __init__(self, hass, registry, runtime, reservation, peers):
        self.hass, self.registry, self.runtime = hass, registry, runtime
        self.ports, self.peers = reservation, peers
        self.relays, self.video_peers = [], []
        self.source_client = None
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        self.invite = SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=sip.parse_sip_uri("sip:desk@127.0.0.1"),
            caller_uri=sip.parse_sip_uri("sip:door@127.0.0.1"), target="desk", caller="door",
            call_id="source-call", cseq="1 INVITE", send_format=fmt, recv_format=fmt,
            send_formats=(fmt,), recv_formats=(fmt,),
            remote_rtp_host="127.0.0.1", remote_rtp_port=peers[0].getsockname()[1],
            remote_sdp=sdp.build_offer_directional("127.0.0.1", "127.0.0.1",
                peers[0].getsockname()[1], [fmt.audio_format], [fmt.audio_format],
                send_rtp_formats=(fmt,), recv_rtp_formats=(fmt,)).encode())
        self.client = SignalingBoundary(_dialog("dest-call", peers[1], reservation.ports[1], fmt), reservation)
        self.winner = OutboundLeg("desk", "sip:desk@127.0.0.1", self.client, reservation)
        self.session = registry.upsert(self.invite.call_id, state="connecting", owner="bridge")
        registry.observe_leg(self.invite.call_id, self.invite.call_id, role="caller", state="connecting")
        registry.add_leg(self.invite.call_id, "dest-call", role="callee", state="in_call")
        registry.attach_sip_client(self.invite.call_id, "dest-call", self.client, state="in_call")

    @property
    def data(self):
        return module.BridgeCommitData(invite=self.invite, winner=self.winner,
            local_ip="127.0.0.1", source_allocation=self.ports,
            local_endpoint_id="browser", source_client=self.source_client)

    @property
    def pool(self):
        return self.runtime.rtp_port_pool["used"]

    def policy(self, **kwargs):
        return module.BridgeCommitPolicy(route_kind="direct", caller="door", callee="desk",
            connected_party="desk", **kwargs)

    async def commit(self, *, session=True, **policy):
        return await module.async_commit_outbound_bridge(self.hass, self.registry,
            self.data, self.policy(**policy), session=self.session if session else None)

    def enable_video(self):
        from custom_components.voip_stack.sip_bridge import (
            acquire_leg_video, invite_video_rtp_peer, dialog_video_rtp_peer,
        )
        from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
        self.video_peers = [_datagram(), _datagram()]
        fmt = sdp.RtpVideoFormat(103, encoding="H264", packetization_mode=1)
        self.invite = replace(self.invite, video_format=fmt, local_video_format=fmt,
            video_answer_format=fmt, remote_video_rtp_host="127.0.0.1",
            remote_video_rtp_port=self.video_peers[0].getsockname()[1], remote_video_payload_types=(103,))
        source_id = self.source_client.dialog_ids.call_id if self.source_client else self.invite.call_id
        left = acquire_leg_video(self.hass, self.invite.call_id, source_id)
        right = acquire_leg_video(self.hass, self.invite.call_id, "dest-call")
        self.client.local_video_rtp_port = right.local_port
        self.client.dialog = replace(self.client.dialog, video_format=fmt, local_video_format=fmt,
            video_answer_format=fmt, remote_video_rtp_host="127.0.0.1",
            remote_video_rtp_port=self.video_peers[1].getsockname()[1],
            local_video_rtp_port=right.local_port, local_video_direction="sendrecv",
            remote_video_payload_types=(103,))
        if self.source_client:
            self.source_client.dialog = replace(self.source_client.dialog, video_format=fmt,
                local_video_format=fmt, video_answer_format=fmt, local_video_direction="sendrecv",
                local_video_rtp_port=left.local_port, remote_video_rtp_host="127.0.0.1",
                remote_video_rtp_port=self.video_peers[0].getsockname()[1], remote_video_payload_types=(103,))
        video = SipVideoRtpRelay(left=invite_video_rtp_peer(self.invite),
            right=dialog_video_rtp_peer(self.client.dialog), left_stream=left, right_stream=right)
        self.winner.video_relay = video
        return video

    async def terminate(self):
        await self.registry.terminate_call_wait(self.invite.call_id, intent=legacy_intent_for(self.registry.terminate_call_wait, "remote_hangup"))

    def assert_released(self):
        assert self.ports.released
        assert not self.pool and not self.runtime.rtp_port_pool.get("leases")
        assert not self.runtime.rtp_port_pool.get("streams")
        assert self.client.terminated == self.client.closed == 1
        assert all(rtp_fd >= 0 and rtcp_fd >= 0 and not released and quiesced
            for rtp_fd, rtcp_fd, released, quiesced in self.client.signaling_saw_live_media)
        assert not self.registry.client_watchers_snapshot()
        assert (self.client.on_media_update, self.client.on_info_dtmf,
            self.client.on_info_video, self.client.on_connected_identity) == self.fixed_callbacks
        for relay in self.relays:
            legs = (relay.audio_leg,) if hasattr(relay, "audio_leg") else (relay.left_media, relay.right_media)
            assert all(leg.closed and leg.stream.lease.released for leg in legs)
            assert all(leg.stream.rtp_socket.fileno() < 0 and leg.stream.rtcp_socket.fileno() < 0 for leg in legs)


@pytest.fixture
async def owned_bridge(hass, monkeypatch, socket_enabled):
    """A genuine config-entry runtime; no replacement media or lease allocator."""
    from custom_components.voip_stack import call_projection
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    peers = [_datagram(), _datagram()]
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("browser", "Browser", EndpointKind.BROWSER))
    registry = SipEndpointRuntime(allow_dark_sessions=True)
    registry.activate()
    runtime = VoipStackRuntime(transport_config={"rtp_port": min(peers[0].getsockname()[1], 60000)},
        assist_config={}, trunk_config={}, endpoints=endpoints, phones=None, sip=registry)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    reservation = RtpPortReservation.allocate(hass)
    reservation.bind_audio_sockets()
    h = BridgeHarness(hass, registry, runtime, reservation, peers)
    h.projection = MagicMock()
    h.answer = MagicMock(return_value=True)
    monkeypatch.setattr(call_projection, "publish_media_route", h.projection)
    monkeypatch.setattr(call_projection, "publish_bridge_projection", MagicMock())
    monkeypatch.setattr(module, "send_final_response", h.answer)
    from custom_components.voip_stack import media_signaling
    h.signaling = media_signaling.ensure_leg_signaling(hass, h.client)
    h.fixed_callbacks = (h.client.on_media_update, h.client.on_info_dtmf,
        h.client.on_info_video, h.client.on_connected_identity)
    h.prepare_strategies = MagicMock(wraps=media_signaling.prepare_bridge_audio_strategies)
    monkeypatch.setattr(media_signaling, "prepare_bridge_audio_strategies", h.prepare_strategies)
    original_build, original_start = module.build_invite_client_relay, module.async_start_sip_bridge_media

    def build(**kwargs):
        relay = original_build(**kwargs)
        h.relays.append(relay)
        return relay

    async def start(relay):
        if relay not in h.relays:
            h.relays.append(relay)
        return await original_start(relay)

    monkeypatch.setattr(module, "build_invite_client_relay", build)
    monkeypatch.setattr(module, "async_start_sip_bridge_media", start)
    try:
        yield h
    finally:
        for session in list(registry.sessions.values()):
            await registry.request_termination(session.call_id, module.TerminationIntent.from_external("test_done"))
        for relay in h.relays:
            await relay.stop()
        if h.winner.video_relay is not None:
            await h.winner.video_relay.stop()
        reservation.release()
        for peer in (*peers, *h.video_peers):
            peer.close()
        assert not runtime.rtp_port_pool["used"]
        assert not registry.client_watchers_snapshot()


def _pending_watchers():
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()
        and task.get_name().startswith("voip-bridge-destination-") and not task.done()]


async def _wire_exchange(h, relay):
    """Decode independent L16 samples in both directions, on each leg's port."""
    loop = asyncio.get_running_loop()
    for side, port in enumerate((relay.left_port, relay.right_port)):
        payload = struct.pack("!320h", *([1200 + side * 1000] * 320))
        for sequence in (1, 2):
            packet = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, side + 1, payload))
            await loop.sock_sendto(h.peers[side], packet, ("127.0.0.1", port))
        async with asyncio.timeout(2):
            while True:
                raw, address = await loop.sock_recvfrom(h.peers[1 - side], 4096)
                if is_stun_message(raw):
                    continue
                received = rtp.parse_packet(raw)
                if received.payload == payload:
                    assert address[1] == (relay.right_port if side == 0 else relay.left_port)
                    assert received.payload_type == 96
                    break


async def _video_exchange(h, video):
    loop = asyncio.get_running_loop()
    for side, port in enumerate((video.left_port, video.right_port)):
        payload = b"\x65\x88\x84" + bytes([side + 1]) * 80
        for sequence in (1, 2):
            raw = rtp.build_packet(rtp.RtpPacket(103, sequence, sequence * 9000, 100 + side, payload, True))
            await loop.sock_sendto(h.video_peers[side], raw, ("127.0.0.1", port))
        async with asyncio.timeout(2):
            while True:
                raw, address = await loop.sock_recvfrom(h.video_peers[1 - side], 4096)
                if is_stun_message(raw):
                    continue
                received = rtp.parse_packet(raw)
                if received.payload == payload:
                    assert address[1] == (video.right_port if side == 0 else video.left_port)
                    assert received.payload_type == 103
                    break


@pytest.mark.parametrize("after_greeting", [False, True])
async def test_commit_transfers_bridge_and_owns_destination_watcher(owned_bridge, after_greeting):
    h = owned_bridge
    pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1)
    h.invite = replace(h.invite, send_format=pcma, recv_format=pcma,
        send_formats=(pcma,), recv_formats=(pcma,),
        remote_sdp=sdp.build_offer_directional("127.0.0.1", "127.0.0.1",
            h.peers[0].getsockname()[1], [pcma.audio_format], [pcma.audio_format],
            send_rtp_formats=(pcma,), recv_rtp_formats=(pcma,)).encode())
    previous = None
    if after_greeting:
        from custom_components.voip_stack.sip_bridge import acquire_leg_audio
        sender = rtp.AudioRtpSenderState(7, 1000, 42, 8000)
        previous = acquire_leg_audio(h.hass, h.invite, h.ports.ports[0], reservation=h.ports, sender=sender)
        await previous.start()
        h.registry.attach_media(h.invite.call_id, {"audio_leg": previous,
            "audio_rtp_source": sender, "local_rtp_port": previous.local_port}, provisional=True)
    result = await h.commit(session=False)
    await asyncio.sleep(0)
    assert result is not None and result.relay.connected
    assert h.session.state == "in_call" and h.session.answer_committed
    assert h.registry.resource_for(h.invite.call_id, "relay") is result.relay
    assert h.registry.get_leg_media(h.invite.call_id, "dest-call").audio is result.relay.right_media
    if previous is not None:
        assert result.relay.left_media is previous and previous.sender is sender
        assert (sender.sequence, sender.timestamp, sender.ssrc) == (7, 1000, 42)
    assert h.ports.released and h.pool == set(h.ports.ports)
    h.prepare_strategies.assert_called_once()
    assert (h.client.on_media_update, h.client.on_info_dtmf,
        h.client.on_info_video, h.client.on_connected_identity) == h.fixed_callbacks
    assert h.client.on_media_update is h.session.legs["dest-call"].signaling is h.signaling
    assert h.projection.call_args.args[1:] == (h.invite.call_id, "ha_transcoding")
    watchers = h.registry.client_watchers_snapshot()
    assert len(watchers) == 1 and len(_pending_watchers()) == 1
    assert watchers["dest-call"] is _pending_watchers()[0]
    assert h.answer.call_args.kwargs["expected_generation"] == h.session.generation
    await h.terminate()
    h.assert_released()
    assert not _pending_watchers()


async def test_commit_reuses_registered_session_without_second_watcher(owned_bridge, monkeypatch):
    h = owned_bridge
    watcher = asyncio.create_task(h.client.wait_for_dialog_termination(), name="existing-destination-watcher")
    h.registry.attach_client_watcher("dest-call", watcher)
    monkeypatch.setattr(h.registry, "register_bridge", MagicMock(side_effect=AssertionError("duplicate bridge owner")))
    result = await h.commit()
    assert result is not None and h.registry.get_session(h.invite.call_id) is h.session
    assert h.registry.client_watchers_snapshot() == {"dest-call": watcher}
    assert not _pending_watchers()
    await h.terminate()
    assert watcher.done()
    h.assert_released()


async def test_commit_atomically_transfers_provisional_video_owner(owned_bridge, monkeypatch):
    from custom_components.voip_stack import connection_negotiation

    h = owned_bridge
    video = h.enable_video()
    left = video.left_stream
    descriptor_reservation = RtpPortReservation(h.hass, (left.local_port,))
    pending = {"video_stream": left, "local_video_rtp_port": left.local_port,
        "video_rtp_reservation": descriptor_reservation,
        "video_rtp_socket": left.rtp_socket, "video_rtcp_socket": left.rtcp_socket}
    h.registry.attach_media(h.invite.call_id, pending, provisional=True)
    identity = (left, left.rtp_socket, left.rtcp_socket, left.rtp_socket.fileno(),
        left.rtcp_socket.fileno(), left.lease)
    activate = AsyncMock(return_value=None)
    monkeypatch.setattr(connection_negotiation, "prepare_retained_source", activate)
    result = await h.commit(response_already_sent=True)
    committed_video = result.relay.video_relay
    assert committed_video is not None and committed_video.started
    assert committed_video.left_stream is left and committed_video.right_stream is video.right_stream
    assert h.registry.resource_for(h.invite.call_id, "preanswered") is None
    assert not {"video_rtp_reservation", "video_rtp_socket", "video_rtcp_socket"} & pending.keys()
    assert descriptor_reservation.released and not left.lease.released
    assert (left, left.rtp_socket, left.rtcp_socket, left.rtp_socket.fileno(),
        left.rtcp_socket.fileno(), left.lease) == identity
    assert h.registry.get_leg_media(h.invite.call_id, h.invite.call_id).video is left
    assert h.runtime.rtp_port_pool["leases"][left.local_port] == 1
    activate.assert_awaited_once()
    assert activate.await_args.kwargs == {"apply_to_current": True}
    assert result.video_state.projection == {"video_active": True, "video_negotiated": True,
        "video_status": "active", "video_failure_reason": ""}
    await _wire_exchange(h, result.relay)
    await _video_exchange(h, committed_video)
    await h.terminate()
    assert left.closed and left.lease.released
    h.assert_released()


@pytest.mark.parametrize("accepted", [False, True], ids=["refused", "accepted"])
async def test_preanswered_audio_commits_before_optional_video_settles(owned_bridge, monkeypatch, accepted):
    from custom_components.voip_stack import connection_negotiation

    h = owned_bridge
    h.enable_video()
    requested, finish = asyncio.Event(), asyncio.Event()

    async def source_reply(*_args, **_kwargs):
        requested.set()
        await finish.wait()
        return accepted

    async def source_revision(*_args, **_kwargs):
        await source_reply()
        return SimpleNamespace(candidate_invite=h.invite, video_refused=not accepted)

    # Only the peer's signaling result is controlled. Both connection owners,
    # RTP streams, socket leases, codecs and PCM directions are real.
    monkeypatch.setattr(connection_negotiation, "prepare_retained_source", source_revision)
    task = asyncio.create_task(h.commit(response_already_sent=True))
    try:
        await asyncio.wait_for(requested.wait(), 1)
        assert h.session.live and h.session.state == "in_call", "optional video retained the audio commit barrier"
        relay = h.registry.resource_for(h.invite.call_id, "relay")
        assert relay.connected
        await _wire_exchange(h, relay)
        finish.set()
        result = await asyncio.wait_for(task, 2)
        assert result is not None and h.registry.get_session(h.invite.call_id) is h.session
        assert h.session.live and h.session.state == "in_call"
        assert bool(result.relay.video_relay) is accepted
        if accepted:
            await _video_exchange(h, result.relay.video_relay)
        await h.terminate()
        h.assert_released()
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_preanswered_video_activation_uses_source_dialog(monkeypatch):
    from custom_components.voip_stack.sip_endpoint import SipEndpointManager
    from custom_components.voip_stack import sip_local_media
    send, receive, candidate, previous = (object() for _ in range(4))
    endpoint = SimpleNamespace(active_dialogs={"source-call": SimpleNamespace(invite=previous)},
        async_prepare_video_reinvite=AsyncMock(return_value=candidate))
    manager = SimpleNamespace(_dialog_endpoints=lambda: [SimpleNamespace(active_dialogs={}), endpoint])
    async def apply(actual_endpoint, prepare, *, call_id):
        assert actual_endpoint is endpoint and call_id == "source-call"
        assert await prepare() is candidate
        return True
    settlement = AsyncMock(side_effect=apply)
    monkeypatch.setattr(sip_local_media, "apply_endpoint_local_offer", settlement)
    assert await SipEndpointManager.async_activate_video_reinvite(manager, "source-call",
        local_video_rtp_port=40008, video_formats=(receive, send), video_direction="sendrecv")
    endpoint.async_prepare_video_reinvite.assert_awaited_once_with("source-call",
        local_video_rtp_port=40008, video_formats=(receive, send), video_direction="sendrecv")
    settlement.assert_awaited_once()
    assert endpoint.active_dialogs["source-call"].invite is previous


@pytest.mark.parametrize("failure", ["relay", "answer"])
async def test_commit_failure_leaves_no_destination_watcher(owned_bridge, monkeypatch, failure):
    h = owned_bridge
    if failure == "relay":
        monkeypatch.setattr(module, "async_start_sip_bridge_media", AsyncMock(side_effect=RuntimeError("media failed")))
    else:
        h.answer.return_value = False
    with pytest.raises(RuntimeError):
        await h.commit(session=False)
    h.assert_released()
    assert not h.registry.sessions and not _pending_watchers()


@pytest.mark.parametrize("failure", ["build", "adopt", "bind", "start", "ended", "successor", "cancel"])
async def test_bridge_failures_release_owned_inventory(owned_bridge, monkeypatch, failure):
    h = owned_bridge
    transports, original_start = [], module.async_start_sip_bridge_media
    successor = None
    async def start(relay):
        nonlocal successor
        await original_start(relay)
        transports.extend((relay.left_transport, relay.right_transport,
            relay.left_media.stream.rtcp_transport, relay.right_media.stream.rtcp_transport))
        if failure in {"ended", "successor"}:
            await h.terminate()
            if failure == "successor":
                successor = h.registry.upsert(h.invite.call_id, state="ringing", owner="router")
        elif failure == "cancel":
            raise asyncio.CancelledError
        elif failure == "start":
            raise RuntimeError("media startup failed")
        return False
    monkeypatch.setattr(module, "async_start_sip_bridge_media", start)
    if failure == "build":
        monkeypatch.setattr(module, "build_invite_client_relay", MagicMock(side_effect=RuntimeError("construction failed")))
    elif failure == "adopt":
        monkeypatch.setattr(h.registry, "attach_relay", MagicMock(side_effect=RuntimeError("adoption failed")))
    elif failure == "bind":
        h.prepare_strategies.side_effect = RuntimeError("binding failed")
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
        await h.commit()
    if failure in {"start", "ended", "successor", "cancel"}:
        assert len(transports) == 4
    assert all(transport.is_closing() for transport in transports)
    h.assert_released()
    assert h.session.terminated.is_set()
    if successor is not None:
        assert h.registry.get_session(h.invite.call_id) is successor
        assert successor.live and successor.state == "ringing"
    else:
        assert not h.registry.sessions
    assert not _pending_watchers()


@pytest.mark.parametrize("local_source,preanswered,video", [(False, False, False), (True, False, False), (False, True, True)])
async def test_bridge_success_keeps_media_until_session_termination(owned_bridge, monkeypatch, local_source, preanswered, video):
    h = owned_bridge
    active = None
    if local_source:
        from custom_components.voip_stack.sip_bridge import acquire_leg_audio
        audio = acquire_leg_audio(h.hass, h.client.dialog, h.ports.ports[1],
            call_id=h.invite.call_id, client=h.client, reservation=h.ports)
        active = BrowserPcmBoundary(audio)
        h.runtime.media.sessions_for("audio")[(h.invite.call_id, "browser")] = active
    if video:
        from custom_components.voip_stack import connection_negotiation

        video_route = h.enable_video()
        video_stop = AsyncMock(wraps=video_route.stop)
        monkeypatch.setattr(video_route, "stop", video_stop)
        monkeypatch.setattr(connection_negotiation, "prepare_retained_source", AsyncMock(return_value=None))
    result = await h.commit(local_source=local_source, response_already_sent=preanswered)
    assert result is not None and result.relay.connected
    assert h.ports.released and h.pool
    if active is None:
        await _wire_exchange(h, result.relay)
    else:
        assert result.relay.audio_leg is active.audio_leg
        assert h.pool == {active.audio_leg.local_port}
        assert h.registry.get_leg_media(h.invite.call_id, h.invite.call_id) is None
        loop = asyncio.get_running_loop()
        for sequence in (1, 2):
            raw = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, 77,
                struct.pack("!320h", *([2200] * 320))))
            await loop.sock_sendto(h.peers[1], raw, ("127.0.0.1", active.audio_leg.local_port))
        pcm, fmt = await asyncio.wait_for(active.received.get(), 2)
        assert struct.unpack(f"<{len(pcm)//2}h", pcm)[-1] == 2200
        active.audio_leg.send_pcm(struct.pack("<320h", *([1200] * 320)), fmt)
        async with asyncio.timeout(2):
            while True:
                raw = await loop.sock_recv(h.peers[1], 4096)
                if not is_stun_message(raw) and rtp.parse_packet(raw).payload == struct.pack("!320h", *([1200] * 320)):
                    break
    if video:
        await _video_exchange(h, video_route)
    await h.terminate()
    h.assert_released()
    assert not h.registry.sessions
    if video:
        video_stop.assert_awaited_once()


async def test_repeated_cancellation_waits_for_relay_cleanup(owned_bridge, monkeypatch):
    h = owned_bridge
    entered_start, entered_stop, finish_stop = (asyncio.Event() for _ in range(3))
    original_start = module.async_start_sip_bridge_media
    async def start(relay):
        await original_start(relay)
        stop = relay.stop
        async def slow_stop():
            entered_stop.set()
            await finish_stop.wait()
            await stop()
        monkeypatch.setattr(relay, "stop", slow_stop)
        entered_start.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, "async_start_sip_bridge_media", start)
    task = asyncio.create_task(h.commit())
    try:
        await asyncio.wait_for(entered_start.wait(), 2)
        task.cancel()
        await asyncio.wait_for(entered_stop.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and h.pool and h.client.closed == 0
        finish_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        h.assert_released()
        assert not h.registry.sessions
    finally:
        finish_stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(5, method="thread")
async def test_external_termination_drains_owned_media_start_without_wait_cycle(owned_bridge, monkeypatch):
    h = owned_bridge
    entered = asyncio.Event()
    original = module.async_start_sip_bridge_media
    async def start(relay):
        await original(relay)
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, "async_start_sip_bridge_media", start)
    task = h.session.create_task(h.commit(), name="owned-media-start")
    await asyncio.wait_for(entered.wait(), 2)
    barrier = h.registry.request_termination(h.session.call_id, module.TerminationIntent.from_external("remote_hangup"))
    await asyncio.wait_for(asyncio.shield(barrier), 2)
    assert task.done() and task.cancelled()
    h.assert_released()
    assert not h.registry.sessions


async def test_media_commit_rejects_an_unanswered_destination_without_dialing(owned_bridge):
    h = owned_bridge
    original_dialog = h.client.dialog
    h.client.dialog = None
    try:
        with pytest.raises(RuntimeError, match="no accepted dialog"):
            await h.commit(dest_state="ringing")
        assert not h.registry.client_watchers_snapshot()
        assert not h.relays and h.session.live
        assert not h.answer.called and not h.projection.called
        assert not h.ports.released, "The existing candidate owner retains its allocation"
    finally:
        h.client.dialog = original_dialog
