"""Staged bridge contracts on real permanent legs and shared consumer tokens.

SIP answers are controlled independent boundaries here. UDP owners, codec
preparations, full contracts, media generations and compensation are real.
"""

from __future__ import annotations


from tests.support.module_loader import load_voip_stack_module as _load_sip_adapter
sip_calls = _load_sip_adapter("drivers.sip.calls")


import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from .permanent_media_support import publish_relay_strategies, registered_relay, make_relay, close_relay
from custom_components.voip_stack.ha.media import bridge_media_updates as updates
from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.core.sip_dialog import PreparedDialogIdentity as PreparedDialogIdentity
from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection as StaleMediaConnection
from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .test_assist_media_renegotiation import (
    AUDIO_SEND as AUDIO_SEND, JPEG, SDP, AcceptedDialogPeer, _bridge, _dialog, _invite, _video, _video_stream,
)

pytestmark = pytest.mark.asyncio


class SourceEndpoint:
    """Independent UAS offer/answer boundary, including a fresh compensation."""

    def __init__(self, previous, candidate):
        self.previous, self.candidate = previous, candidate
        self.active_dialogs = {previous.call_id: SimpleNamespace(invite=previous,
            local_sdp_body="", answer_sdp="", termination_task=None,
            prepared_video_reinvite=None)}
        self.calls = []
        self.prepared = None
        self.committed = self.restored = False
        self.fail_restore = False
        self._pending = None

    def local_sdp_for_call(self, _call_id):
        return ""

    def dialog_key(self, call_id):
        return (call_id, "local", "remote")

    def invite_for_call(self, call_id):
        return self.active_dialogs[call_id].invite

    def remote_uri_for_call(self, call_id):
        active = self.active_dialogs.get(call_id)
        return str(active.invite.caller_uri) if active is not None else ""

    async def async_update_connected_identity(self, *_args, **_kwargs):
        return True

    async def async_prepare_video_reinvite(self, call_id, **kwargs):
        self.calls.append((call_id, kwargs))
        current = self.active_dialogs[call_id].invite
        self._pending = current, self.candidate
        self.active_dialogs[call_id].prepared_video_reinvite = (current, self.candidate, "")
        self.prepared = PreparedEndpointVideoReinvite(self, call_id, current, self.candidate)
        return self.prepared

    def commit_prepared_reinvite(self, call_id, previous, candidate):
        active = self.active_dialogs[call_id]
        if active.invite is not previous or self._pending != (previous, candidate):
            return False
        active.invite = candidate
        self._pending = None
        active.prepared_video_reinvite = None
        self.committed = True
        return True

    async def restore_prepared_reinvite(self, call_id, previous, candidate, *, commit=False, **_kwargs):
        assert commit is False
        self.restored = True
        if self.fail_restore or self.active_dialogs[call_id].invite is not candidate:
            return None
        restored = replace(previous)
        self._pending = candidate, restored
        self.active_dialogs[call_id].prepared_video_reinvite = (candidate, restored, "")
        return restored

    def abort_prepared_reinvite(self, call_id, previous, candidate):
        active = self.active_dialogs[call_id]
        if active.invite is previous and self._pending == (previous, candidate):
            self._pending = None
            active.prepared_video_reinvite = None


@asynccontextmanager
async def connected(monkeypatch, previous, destination, source_candidate, *, existing_video,
        source_send=None, source_receive=None):
    async with _bridge(monkeypatch, previous, destination, existing_video=existing_video) as scope:
        endpoint = SourceEndpoint(previous, source_candidate)
        from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
        require_runtime_data(scope.hass).services.attach("udp_listener", endpoint)
        monkeypatch.setattr(updates, "sip_endpoint_manager", lambda _hass: endpoint)
        from .accepted_sip_test_inputs import accepted_sip_client
        client = accepted_sip_client(destination.call_id, dialog=destination)
        sip_calls.attach_sip_client(scope.registry, scope.session.call_id, destination.call_id, client,
            role="callee", state="in_call")
        if not existing_video:
            from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
            require_runtime_data(scope.hass).transport_config[CONF_VIDEO_TRANSCODING] = False
            for call_id in (previous.call_id, destination.call_id):
                stream = _video_stream()
                scope.streams.append(stream)
                scope.registry.attach_leg_media(scope.session.call_id, call_id, "video", stream)
        builder = updates.bridge_media_binder(scope.hass)
        strategy = builder.prepare_pair(client, scope.relay, source_call_id=scope.session.call_id,
            source_video_send_format=source_send, source_video_receive_format=source_receive)
        await publish_relay_strategies(scope.hass, scope.relay,
            {"left": (None, scope.relay.left_media.attachment.signaling), "right": (client, strategy)})
        scope.client, scope.endpoint, scope.strategy, scope.builder = client, endpoint, strategy, builder
        yield scope


def identity(scope):
    return tuple((owner, owner.sender, owner.encoder, owner.stream.rtp_socket.fileno(),
        owner.stream.rtcp_socket.fileno()) for owner in (scope.relay.left_media, scope.relay.right_media))


async def test_connected_identity_survives_accepted_source_revision_and_rejects_successor(monkeypatch):
    """The permanent dispatcher forwards to the current exact source dialog."""
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    from custom_components.voip_stack.drivers.sip import bridge_contract
    source_dialog, destination = _dialog(call_id="identity-source"), _dialog()
    candidate = replace(source_dialog, remote_rtp_port=source_dialog.remote_rtp_port + 10)
    source = AcceptedDialogPeer(source_dialog, candidate)
    client = AcceptedDialogPeer(destination, destination)
    relay = make_relay(bridge_contract.dialog_rtp_peer(source_dialog), bridge_contract.dialog_rtp_peer(destination))
    scope = registered_relay(relay, (source_dialog, destination), call_id="identity-session",
        clients=(source, client), compose_drivers=True)
    scope.relay = relay
    scope.client = client
    scope.builder = updates.bridge_media_binder(scope.hass)
    monkeypatch.setattr(call_projection, "publish_bridge_projection", lambda *_args, **_kwargs: None)
    try:
        forwarded = []

        async def send_identity(name, uri, *, expected_dialog, is_current):
            if not is_current():
                return False
            assert source.dialog is expected_dialog
            forwarded.append((name, uri, expected_dialog))
            return True

        source.async_update_connected_identity = send_identity
        left = scope.builder.prepare_side(source, scope.relay,
            source_call_id=scope.session.call_id, side="left")
        right = scope.builder.prepare_pair(scope.client, scope.relay,
            source_call_id=scope.session.call_id, source_client=source)
        await publish_relay_strategies(scope.hass, scope.relay,
            {"left": (source, left), "right": (scope.client, right)})
        owner_state = identity(scope)
        prepared = await source.on_media_update(source_dialog, candidate, "LOCAL_OFFER")
        prepared.validate()
        await prepared.commit()
        source.dialog = candidate
        prepared.commit_accepted(candidate)
        assert scope.session.legs[source_dialog.call_id].accepted_media_receipt.current
        assert identity(scope) == owner_state
        scope.client.on_connected_identity("Reception", "sip:205@192.0.2.20")
        pending = scope.session.named_tasks[f"voip-bridge-identity-{destination.call_id}"]
        await pending
        assert forwarded[-1][1:] == ("sip:205@192.0.2.20", candidate)

        # A queued identity belongs to the old connection, even though its
        # two SIP participants survive the replacement consumer.
        before = len(forwarded)
        scope.client.on_connected_identity("Next", "sip:206@192.0.2.20")
        task = scope.session.named_tasks[f"voip-bridge-identity-{destination.call_id}"]
        replacement = scope.relay.right_media.prepare_consumer(object())
        replacement.commit()
        await task
        assert len(forwarded) == before

    finally:
        await close_relay(relay)


@pytest.mark.parametrize("cutover", ["different_application_kind", "same_application_kind"])
async def test_audio_update_stays_staged_until_generation_checked(monkeypatch, cutover):
    previous, destination = _invite(), _dialog()
    fmt = SDP.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    candidate = replace(destination, send_format=fmt, recv_format=fmt, remote_rtp_port=49000)
    async with connected(monkeypatch, previous, destination, previous, existing_video=False) as scope:
        old = scope.relay.right_media.contract
        old_source = scope.relay.left_media.contract
        before = identity(scope)
        pending = await scope.client.on_media_update(destination, candidate, "INVITE")
        assert pending is not None and scope.relay.right_media.contract is old
        scope.registry.release_resource(scope.session.call_id, f"relay:{scope.session.call_id}", value=scope.relay)
        with pytest.raises(RuntimeError, match="ownership changed"):
            await pending.commit()
        await pending.rollback()
        assert scope.relay.right_media.contract is old and identity(scope) == before
        scope.registry.attach_relay(scope.session.call_id, scope.relay)
        current = await scope.client.on_media_update(destination, candidate, "UPDATE")
        await current.commit()
        assert scope.relay.right_media.contract.send_format == fmt
        assert scope.relay.right_media.contract.remote_rtp_port == 49000
        assert scope.relay.left_media.contract is old_source
        stale = await scope.client.on_media_update(destination, candidate, "UPDATE")
        captured = scope.session.control
        if cutover == "different_application_kind":
            scope.session.describe_owner("terminal")
            assert scope.session.control is captured
        scope.session.install_application_control(SimpleNamespace(session=scope.session))
        if cutover == "same_application_kind":
            assert scope.session.owner == captured.name
        assert scope.session.control is not captured
        with pytest.raises(RuntimeError, match="owner changed"):
            await stale.commit()
        await stale.rollback()


async def test_audio_and_video_commit_share_one_owner_check(monkeypatch):
    source_video = _video("recvonly")
    previous, destination = _invite(video_format=source_video), _dialog(JPEG)
    fmt = SDP.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    source_candidate = replace(previous, video_format=JPEG, local_video_format=JPEG,
        send_format=fmt, recv_format=fmt, remote_rtp_port=48000)
    candidate = replace(destination, send_format=fmt, recv_format=fmt, remote_rtp_port=49000)
    async with connected(monkeypatch, previous, destination, source_candidate, existing_video=True) as scope:
        old = scope.relay.left_media.contract, scope.relay.right_media.contract, scope.video.left, scope.video.right
        observed = []
        scope.relay.left_media.observe_revision(lambda: observed.append((scope.relay.left_media.contract,
            scope.relay.right_media.contract, video_leg(scope.video.left_stream).peer,
            video_leg(scope.video.right_stream).peer)))
        prepared = await scope.client.on_media_update(destination, candidate, "INVITE")
        assert prepared is not None and not scope.endpoint.prepared.committed
        assert (scope.relay.left_media.contract, scope.relay.right_media.contract,
            scope.video.left, scope.video.right) == old
        await prepared.commit()
        assert scope.endpoint.prepared.committed
        assert observed == []
        scope.client.dialog = prepared.media_contract
        prepared.commit_accepted(scope.client.dialog)
        for wire_id in (previous.call_id, destination.call_id):
            assert scope.session.legs[wire_id].accepted_media_receipt.current
        assert scope.relay.left_media.contract.send_format == scope.relay.right_media.contract.send_format == fmt
        assert scope.relay.left_media.contract.remote_rtp_port == 48000
        assert scope.relay.right_media.contract.remote_rtp_port == 49000
        assert len(observed) == 1
        assert observed[0] == (scope.relay.left_media.contract, scope.relay.right_media.contract,
            video_leg(scope.video.left_stream).peer, video_leg(scope.video.right_stream).peer)
        assert scope.video.left.video_format.direction == "sendrecv"


async def test_cross_codec_video_direction_change_uses_owned_transcoders(monkeypatch):
    h264, vp8 = _video(encoding="H264"), _video(encoding="VP8")
    previous, destination = _invite(video_format=h264), _dialog(vp8)
    candidate = replace(destination, local_video_direction="recvonly",
        video_format=replace(vp8, direction="sendonly"), local_video_format=vp8)
    async with connected(monkeypatch, previous, destination, previous, existing_video=True) as scope:
        generation = []
        # Production configures this before starting the transcoder. This
        # test replaces only the independently qualified FFmpeg boundary.
        from custom_components.voip_stack.ha.media.relay_codecs import RelayCodecs
        scope.video._codecs = RelayCodecs(scope.hass)
        # The independently tested FFmpeg process boundary returns its ready
        # generation; negotiation and per-leg ownership stay real here.
        async def ready_generation(registry, session, video, *, left, right,
                before_commit=None, after_commit=None, **_kwargs):
            generation.append((left, right))
            previous_peers = video.left, video.right
            def validate():
                assert (video.left, video.right) == previous_peers
            async def commit():
                validate()
                before_commit()
                video.left, video.right = left, right
                video._accept_leg_contracts()
                if after_commit:
                    after_commit()
            async def rollback():
                video.left, video.right = previous_peers
            commit.validate = validate
            return commit, rollback
        from custom_components.voip_stack.drivers.sip import video_generation
        monkeypatch.setattr(video_generation, "prepare_owned_video_generation", ready_generation)
        prepared = await scope.client.on_media_update(destination, candidate, "INVITE")
        assert prepared is not None and prepared.answer_video_format is None
        assert not scope.endpoint.calls, "An already compatible transcoded leg needs no peer offer"
        assert scope.video.right.video_format.direction == "sendrecv"
        await prepared.commit()
        assert len(generation) == 1
        assert (scope.video.left.send_format.encoding, scope.video.right.send_format.encoding) == ("H264", "VP8")
        assert scope.video.right.video_format.direction == "sendonly"


@pytest.mark.parametrize("nat,outcome", [(False, "commit"), (True, "commit"),
    (False, "rollback"), (True, "rollback"), (False, "restore_failure"), (True, "restore_failure"),
    (True, "discovery_failure"), (True, "discovery_restore_failure"), (True, "cancel")])
async def test_destination_reinvite_can_add_video_to_audio_only_bridge(monkeypatch, nat, outcome):
    previous, destination = _invite(), _dialog()
    fmt = SDP.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    source_candidate = replace(previous, video_format=JPEG, local_video_format=JPEG,
        video_answer_format=JPEG, remote_video_rtp_host=previous.remote_rtp_host,
        remote_video_rtp_port=42002, send_format=fmt, recv_format=fmt, remote_rtp_port=48000)
    candidate = replace(destination, video_format=JPEG, local_video_format=JPEG,
        local_video_direction="sendrecv", remote_video_rtp_host=destination.remote_rtp_host,
        remote_video_rtp_port=42002)
    async with connected(monkeypatch, previous, destination, source_candidate, existing_video=False) as scope:
        before = identity(scope)
        streams = tuple((stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) for stream in scope.streams)
        discovered = {}
        if nat:
            scope.client.media_endpoints = {"audio": object()}
            async def discover(sockets):
                assert scope.relay.video_relay is None
                if outcome in {"discovery_failure", "discovery_restore_failure"}:
                    scope.endpoint.fail_restore = outcome == "discovery_restore_failure"
                    raise OSError("injected STUN failure")
                if outcome == "cancel":
                    raise asyncio.CancelledError
                discovered.update({kind: SimpleNamespace(local_port=sock.getsockname()[1],
                    host="198.51.100.23", port=55001 + index * 17)
                    for index, (kind, sock) in enumerate(sockets.items())})
                return discovered
            scope.client.discover_media_sockets = discover
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await scope.client.on_media_update(destination, candidate, "INVITE")
            assert scope.endpoint.restored and scope.relay.video_relay is None
            assert all(not stream.closed and (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == (rtp_fd, rtcp_fd)
                for stream, rtp_fd, rtcp_fd in streams)
            return
        prepared = await scope.client.on_media_update(destination, candidate, "INVITE")
        if outcome == "discovery_restore_failure":
            assert scope.endpoint.restored, "The wire peer already accepted the added video"
            assert prepared is None or prepared.media_contract is None
            await asyncio.wait_for(scope.session.terminated.wait(), 2)
            assert scope.session.termination_intent.detail == "media_contract_restore_failed"
            assert scope.relay.video_relay is None
            return
        if outcome == "discovery_failure":
            # Optional video is declined, while the independent audio offer is
            # still usable after the failed source offer has been compensated.
            assert scope.endpoint.restored and scope.relay.video_relay is None
            assert prepared is not None and prepared.media_contract.video_format is None
            await prepared.rollback()
            return
        assert prepared is not None and scope.endpoint.prepared is not None
        assert not scope.endpoint.prepared.committed and scope.relay.video_relay is None
        assert scope.endpoint.calls[0][1]["video_formats"] == (JPEG,)
        assert identity(scope) == before
        assert prepared.answer_video_rtp_port == scope.streams[1].local_port
        if nat:
            assert prepared.answer_media_endpoints == {**scope.client.media_endpoints, **discovered}
            assert prepared.answer_media_endpoints["video"].port == 55001
        else:
            assert prepared.answer_media_endpoints is None
        if outcome != "commit":
            scope.endpoint.fail_restore = outcome == "restore_failure"
            if scope.endpoint.fail_restore:
                with pytest.raises(RuntimeError, match="compensate its accepted media contract"):
                    await prepared.rollback()
            else:
                await prepared.rollback()
                assert scope.endpoint.restored
            assert scope.relay.video_relay is None
        else:
            await prepared.commit()
            assert scope.endpoint.prepared.committed and scope.relay.video_relay.started
            assert scope.relay.left_media.contract.send_format == fmt
            assert scope.relay.left_media.contract.remote_rtp_port == 48000
        assert all(not stream.closed and (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == (rtp_fd, rtcp_fd)
            for stream, rtp_fd, rtcp_fd in streams)


async def test_destination_reinvite_removes_video_from_both_bridge_legs(monkeypatch):
    previous, destination = _invite(video_format=JPEG), _dialog(JPEG)
    source_candidate = replace(previous, video_format=None, local_video_format=None,
        remote_video_rtp_port=0, remote_video_rtcp_port=0)
    candidate = replace(destination, video_format=None, local_video_format=None,
        local_video_direction="inactive", remote_video_rtp_port=0, remote_video_rtcp_port=0)
    async with connected(monkeypatch, previous, destination, source_candidate, existing_video=True) as scope:
        old_video = scope.video
        fds = tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) for stream in scope.streams)
        prepared = await scope.client.on_media_update(destination, candidate, "INVITE")
        assert prepared is not None and scope.endpoint.calls[0][1]["local_video_rtp_port"] == 0
        assert not scope.endpoint.prepared.committed and scope.relay.video_relay is old_video
        await prepared.commit()
        assert scope.endpoint.prepared.committed and scope.relay.video_relay is None
        scope.client.dialog = prepared.media_contract
        prepared.commit_accepted(prepared.media_contract)
        assert scope.session.legs[destination.call_id].accepted_media_receipt.current
        await prepared.finalize()
        assert old_video._stop_requested
        assert all(video_leg(stream).peer is None and not stream.closed for stream in scope.streams)
        assert tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) for stream in scope.streams) == fds


async def test_destination_video_addition_preserves_source_directional_h264_receive_limit(monkeypatch):
    source_send = replace(_video(encoding="H264"), profile_level_id="42c00c")
    source_receive = replace(source_send, profile_level_id="42c01f")
    previous, destination = _invite(), _dialog()
    source_candidate = replace(previous, video_format=source_send, local_video_format=source_receive,
        video_answer_format=source_receive, remote_video_rtp_host=previous.remote_rtp_host,
        remote_video_rtp_port=42002)
    candidate = replace(destination, video_format=source_receive, local_video_format=source_send,
        local_video_direction="sendrecv", remote_video_rtp_host=destination.remote_rtp_host,
        remote_video_rtp_port=42002)
    async with connected(monkeypatch, previous, destination, source_candidate, existing_video=False,
            source_send=source_send, source_receive=source_receive) as scope:
        prepared = await scope.client.on_media_update(destination, candidate, "INVITE")
        assert prepared is not None
        assert scope.endpoint.calls[0][1]["video_formats"] == (source_receive,)
        assert not scope.endpoint.prepared.committed
        await prepared.commit()
        assert scope.relay.video_relay.left.send_format.profile_level_id == "42c00c"
        assert scope.relay.video_relay.left.recv_format.profile_level_id == "42c01f"
