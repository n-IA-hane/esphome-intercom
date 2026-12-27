"""Regression for an in-dialog Wildix offer while Assist owns RTP."""

from __future__ import annotations


from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module as _load_sip_adapter
import asyncio
import logging
import types
import pytest
from .voip_phase1_support import _load_intercom_module
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock
from custom_components.voip_stack.core.media.bridge_video import video_bridge_offer_formats
from custom_components.voip_stack.drivers.sip import bridge_contract
from custom_components.voip_stack.ha.media import application_offer, bridge_offer, bridge_video_offer
from custom_components.voip_stack.ha.media import media_renegotiation as module
from custom_components.voip_stack.ha.media import sip_bridge
from custom_components.voip_stack.core.sip_dialog import PreparedDialogIdentity
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .permanent_media_support import attach_runtime, make_relay, close_relay, make_audio_leg, publish_relay_strategies
from .sip_peer_sockets import bind_media_pair

sip_calls = _load_sip_adapter("drivers.sip.calls")


SDP = _load_intercom_module("core.sdp")
SIP = _load_intercom_module("core.sip")
WIRE = _load_intercom_module("drivers.sip.sip_server_state")
CLIENT = _load_intercom_module("drivers.sip.sip_client")
AUDIO_SEND = SDP.RtpPcmFormat(111, "L16", 16000, 1, 20)
AUDIO_RECEIVE = AUDIO_SEND
OPUS_SEND = SDP.RtpPcmFormat(112, "OPUS", 48000, 2, 20)
OPUS_RECEIVE = OPUS_SEND
DEFAULT_SEND = SDP.RtpPcmFormat(113, "L16", 48000, 1, 10)
DEFAULT_RECEIVE = SDP.RtpPcmFormat(114, "L16", 16000, 1, 20)
ESTABLISHED_SEND = SDP.RtpPcmFormat(115, "L16", 48000, 1, 10)
ESTABLISHED_RECEIVE = SDP.RtpPcmFormat(116, "L16", 16000, 1, 20)


def _video(direction="sendrecv", encoding="JPEG"):
    return SDP.RtpVideoFormat(payload_type={"JPEG": 26, "VP8": 104, "H264": 105}[encoding],
                              encoding=encoding, direction=direction)


JPEG = _video()
H264_SEND = _video("sendonly", "H264")
H264_RECEIVE = _video("recvonly", "H264")


class _InvitePeer(WIRE.SipInvite):
    """Expose the fake media edge's view without copying the wire record schema."""

    @property
    def outbound_rtp_format(self):
        return self.send_format

    @property
    def outbound_rtp_formats(self):
        return self.send_formats

    @property
    def inbound_rtp_format(self):
        return self.recv_format

    @property
    def inbound_rtp_formats(self):
        return self.recv_formats


class _DialogPeer(CLIENT.SipDialog):
    """The fake bidirectional audio edge retains the real SIP dialog model."""

    can_send = True
    can_receive = True


def _invite(**values):
    data = dict(source_host="198.51.100.20", source_port=5060,
        request_uri=SIP.SipUri("HA", "192.0.2.10"), caller_uri=SIP.SipUri("Caller", "198.51.100.20"),
        target="HA", caller="Caller", call_id="call", cseq="1 INVITE",
        send_format=AUDIO_SEND, recv_format=AUDIO_RECEIVE,
        remote_rtp_host="198.51.100.20", remote_rtp_port=42000)
    data.update(values)
    if "remote_sdp" not in data:
        formats = (AUDIO_SEND, OPUS_SEND, DEFAULT_SEND, DEFAULT_RECEIVE,
                   ESTABLISHED_SEND, ESTABLISHED_RECEIVE)
        body = ("v=0\r\no=- 1 1 IN IP4 198.51.100.20\r\ns=Independent peer\r\n"
                "c=IN IP4 198.51.100.20\r\nt=0 0\r\nm=audio 42000 RTP/AVP "
                + " ".join(str(fmt.payload_type) for fmt in formats) + "\r\n")
        body += "".join(f"a=rtpmap:{fmt.payload_type} {fmt.encoding}/{fmt.sample_rate}/{fmt.channels}\r\n"
                        for fmt in formats)
        body += "a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n"
        if (video := data.get("video_format")) is not None:
            body += (f"m=video 42002 RTP/AVP {video.payload_type}\r\n"
                     f"a=rtpmap:{video.payload_type} {video.encoding}/90000\r\na={video.direction}\r\n")
            data.setdefault("remote_video_rtp_host", "198.51.100.20")
            data.setdefault("remote_video_rtp_port", 42002)
        data["remote_sdp"] = body.encode()
    return _InvitePeer(**data)


def _dialog(video=None, **values):
    data = dict(target="Peer", remote_host="192.0.2.20", remote_sip_port=5060,
        remote_rtp_host="192.0.2.20", remote_rtp_port=42000, local_rtp_port=41002,
        call_id="destination", local_uri="sip:HA@192.0.2.10", remote_uri="sip:Peer@192.0.2.20",
        send_format=AUDIO_SEND, recv_format=AUDIO_RECEIVE, video_format=video,
        local_video_direction=video.direction if video else "inactive",
        remote_video_rtp_host="192.0.2.20", remote_video_rtp_port=42002 if video else 0,
        remote_video_rtcp_host="192.0.2.20", remote_video_rtcp_port=42003 if video else 0)
    data.update(values)
    return _DialogPeer(**data)


pytestmark = pytest.mark.asyncio


class AcceptedDialogPeer(CLIENT.SipCallClient):
    """The independent SIP answer boundary; media and its transactions are real."""

    def __init__(self, previous, candidate):
        super().__init__(local_ip="192.0.2.10", local_name="fixture",
            local_sip_port=0, local_rtp_port=previous.local_rtp_port,
            supported_formats=[previous.send_format.audio_format])
        self.dialog, self.previous, self.candidate = previous, previous, candidate
        self.dialog_ids = types.SimpleNamespace(call_id=previous.call_id)
        self.video_formats = (previous.video_format,) if previous.video_format else ()
        self.media_endpoints = None
        self.prepared = None
        self.committed = self.restored = False
        self._fixture_pending = None
        self.on_media_update = self.on_connected_identity = None

    async def async_prepare_video_reinvite(self, **kwargs):
        self.prepared = kwargs
        self._fixture_pending = (self.dialog, self.candidate)
        return self.candidate

    def prepared_reinvite_identity(self, candidate):
        if self._fixture_pending is None or self._fixture_pending != (self.dialog, candidate):
            return None
        return PreparedDialogIdentity(self, self.dialog, candidate)

    def commit_prepared_reinvite(self, previous, candidate):
        if self.dialog is not previous or self._fixture_pending != (previous, candidate):
            return False
        self.dialog, self.committed = candidate, True
        self._fixture_pending = None
        return True

    async def restore_prepared_reinvite(self, previous, candidate, *, commit=False, **_kwargs):
        assert commit is False
        self.restored = True
        if self.dialog is not candidate:
            return None
        restored = replace(previous)
        self._fixture_pending = (candidate, restored)
        return restored

    async def async_update_connected_identity(self, _name, _uri, *, expected_dialog, is_current):
        return self.dialog is expected_dialog and is_current()

    def abort_prepared_reinvite(self, previous, candidate):
        if self._fixture_pending == (previous, candidate):
            self.restored = True
            self._fixture_pending = None


def _video_stream():
    data, control = bind_media_pair()
    return MediaStream(data.getsockname()[1], rtp_socket=data, rtcp_socket=control)


@asynccontextmanager
async def _bridge(monkeypatch, previous, destination, *, existing_video=True):
    registry = CallRegistry(allow_dark_sessions=True)
    hass = types.SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
        async_create_task=lambda coro, **_: asyncio.create_task(coro))
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    monkeypatch.setattr(call_projection, "publish_bridge_projection", lambda *_args, **_kwargs: None)
    runtime = attach_runtime(hass, registry, compose_drivers=True)
    runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_TRANSCODING: True})
    session = registry.upsert(previous.call_id, owner="sip_bridge", state="in_call")
    relay = make_relay(bridge_contract.invite_rtp_peer(previous), bridge_contract.dialog_rtp_peer(destination))
    relay.left_media.prepare_media_update(previous).commit()
    relay.right_media.prepare_media_update(destination).commit()
    registry.attach_leg_media(session.call_id, previous.call_id, "audio", relay.left_media)
    registry.attach_leg_media(session.call_id, destination.call_id, "audio", relay.right_media)
    registry.add_leg(session.call_id, previous.call_id, kind=LegKind.SIP, role="caller", state="in_call")
    registry.add_leg(session.call_id, destination.call_id, kind=LegKind.SIP, role="callee", state="in_call")
    session.legs[previous.call_id].driver.bind_incoming_contract(
        replace(previous, initial_response_sent=True))
    registry.attach_relay(session.call_id, relay)
    monkeypatch.setattr(registry, "bridge_for", lambda _: (previous.call_id, destination.call_id))
    monkeypatch.setattr(module, "_call_registry", lambda _: registry)
    streams = []
    video = None
    from custom_components.voip_stack.ha.media.media_signaling import prepare_bridge_audio_strategies
    relay.prepare_signaling(lambda prepared: prepare_bridge_audio_strategies(
        hass, session.call_id, prepared, previous.call_id, destination.call_id))
    await relay.start()
    if existing_video:
        streams = [_video_stream(), _video_stream()]
        for wire_id, stream in zip((previous.call_id, destination.call_id), streams):
            registry.attach_leg_media(session.call_id, wire_id, "video", stream)
        video = SipVideoRtpRelay(left=bridge_contract.invite_video_rtp_peer(previous),
            right=bridge_contract.dialog_video_rtp_peer(destination),
            left_stream=streams[0], right_stream=streams[1])
        await video.start()
        # This policy suite keeps the converter process boundary idle. Its
        # directional contract, permanent UDP legs and generation engine are
        # real; native FFmpeg tests qualify actual encoded frame conversion.
        video._transcode.directions = video.transcode_directions_for(video.left, video.right)
        relay.attach_video_relay(video)
    scope = types.SimpleNamespace(hass=hass, registry=registry, session=session,
        relay=relay, video=video, streams=streams)
    try:
        yield scope
    finally:
        await close_relay(relay)
        await asyncio.gather(*(stream.close() for stream in streams))


def _bind_client(monkeypatch, scope, previous, candidate):
    client = AcceptedDialogPeer(previous, candidate)
    sip_calls.attach_sip_client(scope.registry, scope.session.call_id, previous.call_id, client,
        role="caller" if previous.call_id == scope.session.call_id else "callee", state="in_call")
    return client


def _stage_video(monkeypatch, scope, updated, candidate):
    streams = [_video_stream(), _video_stream()]
    scope.streams.extend(streams)
    for wire_id, stream in zip((updated.call_id, candidate.call_id), streams):
        scope.registry.attach_leg_media(scope.session.call_id, wire_id, "video", stream)
    staged = SipVideoRtpRelay(left=bridge_contract.invite_video_rtp_peer(updated),
        right=bridge_contract.dialog_video_rtp_peer(candidate),
        left_stream=streams[0], right_stream=streams[1])
    monkeypatch.setattr(sip_bridge, "prepare_pending_video_connection", lambda *_args, **_kwargs: staged)
    return staged


@pytest.mark.parametrize("generic", [False, True])
async def test_assist_reinvite_returns_audio_answer_and_declines_video(monkeypatch, generic):
    registry = CallRegistry(allow_dark_sessions=True)
    hass = types.SimpleNamespace(data={}, async_create_task=lambda coro, **_: asyncio.create_task(coro))
    attach_runtime(hass, registry, compose_drivers=True)
    session = registry.upsert("call", owner="local_application" if generic else "assist", state="in_call")
    video = _video("recvonly")
    invite = _invite(send_format=OPUS_SEND, recv_format=OPUS_RECEIVE,
        video_format=video, local_video_format=video, video_answer_format=video)
    owner = make_audio_leg(bridge_contract.invite_rtp_peer(invite))
    owner.prepare_media_update(invite).commit()
    registry.add_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller", state="in_call")
    registry.attach_leg_media(session.call_id, invite.call_id, "audio", owner)
    session.legs[invite.call_id].driver.bind_incoming_contract(
        replace(invite, initial_response_sent=True))
    media = bind_local_call_media(
        hass, invite=invite, port=owner, reservation=None,
        session_id=invite.call_id, leg_id=invite.call_id, on_complete=lambda _: None,
    )
    registry.attach_relay(session.call_id, media)
    monkeypatch.setattr(module, "_call_registry", lambda _: registry)
    answer_calls = []
    native_answer = application_offer.build_answer_directional
    def answer(*args, **kwargs):
        answer_calls.append(kwargs)
        return native_answer(*args, **kwargs)
    monkeypatch.setattr(application_offer, "build_answer_directional", answer)
    try:
        await media.start()
        contract, generation = owner.contract, owner.media_generation
        result = await module.async_prepare_media_update(hass, "192.0.2.10", invite, invite, "INVITE")
        assert result.status == 200 and isinstance(result.media_contract, WIRE.SipInvite)
        assert "m=video 0" in result.answer_sdp and "telephone-event/" not in result.answer_sdp
        assert answer_calls == [{"recv_formats": (), "send_formats": (), "audio_rtcp": False,
            "dtmf_direction": None, "remote_sdp": invite.remote_sdp, "audio_direction": "sendrecv",
            "video_port": 0, "video_format": video, "video_direction": "inactive"}]
        assert owner.contract is contract and owner.media_generation == generation
        result.validate()
        await result.commit()
        result.commit_accepted(result.media_contract)
        assert owner.media_generation == generation + 1 and owner.contract.send_format == OPUS_SEND
        assert media.invite == result.media_contract
        assert media.invite.video_format is None and media.invite.remote_video_rtp_port == 0
        assert media.invite.remote_rtp_port == invite.remote_rtp_port
        assert session.legs[invite.call_id].accepted_media_receipt.current
        assert not session.video_intent_lock.locked()
    finally:
        await media.stop()
        await owner.close()


@pytest.mark.parametrize("replace_owner", [False, True])
async def test_bridged_audio_refresh_preserves_owned_video_transcoding(monkeypatch, replace_owner):
    video = _video("recvonly")
    previous = _invite(video_format=video, local_video_format=video)
    destination = _dialog(_video("sendonly", "H264"))
    updated = replace(previous, send_format=ESTABLISHED_SEND, recv_format=ESTABLISHED_RECEIVE)
    async with _bridge(monkeypatch, previous, destination) as scope:
        relay, owned_video = scope.relay, scope.video
        validation = {}
        from custom_components.voip_stack.core.media import media_offer_answer
        native_validate = media_offer_answer.validate_bridged_video_reoffer
        def validate(*args, **kwargs):
            validation.update(kwargs)
            return native_validate(*args, **kwargs)
        monkeypatch.setattr(media_offer_answer, "validate_bridged_video_reoffer", validate)
        # Both codec directions remain provisioned across an audio refresh.
        monkeypatch.setattr(owned_video, "transcodes_from", lambda side: side in {"left", "right"})
        old_audio, old_video = relay.left_media.contract, owned_video.left
        sender, sockets = relay.left_media.sender, (relay.left_media.stream.rtp_socket, relay.left_media.stream.rtcp_socket)
        result = await module.async_prepare_media_update(scope.hass, "192.0.2.10", previous, updated, "INVITE")
        assert result.status == 200
        assert validation["caller_to_peer_transcoding"] is True
        assert validation["peer_to_caller_transcoding"] is True
        answer = SDP.parse_sdp(result.answer_sdp)
        assert answer["payload_order"][0] == ESTABLISHED_RECEIVE.payload_type
        assert ESTABLISHED_SEND.payload_type in answer["payload_order"]
        assert relay.left_media.contract is old_audio and owned_video.left is old_video
        if replace_owner:
            scope.registry.release_resource(scope.session.call_id, f"relay:{scope.session.call_id}", value=relay)
            scope.registry.attach_relay(scope.session.call_id, types.SimpleNamespace(stop=AsyncMock()))
            with pytest.raises(RuntimeError, match="owner changed"):
                await result.commit()
            assert relay.left_media.contract is old_audio and owned_video.left is old_video
            await result.rollback()
        else:
            result.validate()
            await result.commit()
            assert relay.left_media.contract.send_format == ESTABLISHED_SEND
            assert relay.left_media.contract.recv_format == ESTABLISHED_RECEIVE
            assert owned_video.left.send_format == updated.send_video_format
        assert relay.left_media.sender is sender and all(sock.fileno() >= 0 for sock in sockets)


async def test_bridge_video_addition_cancellation_releases_staged_media(monkeypatch):
    previous, updated = _invite(call_id="source"), _invite(call_id="source", video_format=JPEG)
    destination, candidate = _dialog(), _dialog(JPEG)
    async with _bridge(monkeypatch, previous, destination, existing_video=False) as scope:
        client = _bind_client(monkeypatch, scope, destination, candidate)
        staged = _stage_video(monkeypatch, scope, updated, candidate)
        entered = asyncio.Event()
        async def pending_prepare():
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(staged, "prepare", pending_prepare)
        old = scope.relay.left_media.contract, scope.relay.right_media.contract
        task = asyncio.create_task(bridge_video_offer.prepare_bridge_video_change(
            scope.hass, "192.0.2.10", previous, updated, scope.relay))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.restored and staged._stop_requested
        assert scope.relay.video_relay is None
        assert scope.relay.left_media.contract is old[0]
        assert scope.relay.right_media.contract == old[1]
        assert all(stream.rtp_socket.fileno() >= 0 for stream in scope.streams)


@pytest.mark.parametrize("superseded", [False, True])
async def test_bridge_activates_video_when_initial_offer_was_recvonly(monkeypatch, superseded):
    previous = _invite(call_id="source", video_format=_video("recvonly"))
    updated = replace(previous, video_format=JPEG, local_video_format=JPEG, video_answer_format=JPEG)
    destination, candidate = _dialog(), _dialog(JPEG)
    async with _bridge(monkeypatch, previous, destination, existing_video=False) as scope:
        client = _bind_client(monkeypatch, scope, destination, candidate)
        staged = _stage_video(monkeypatch, scope, updated, candidate)
        old = scope.relay.left_media.contract, scope.relay.right_media.contract
        result = await module.async_prepare_media_update(scope.hass, "192.0.2.10", previous, updated, "INVITE")
        assert result.status == 200
        assert client.prepared == {"local_video_rtp_port": staged.right_port,
            "video_formats": video_bridge_offer_formats(JPEG, enable_transcoding=True),
            "video_direction": "sendrecv", "expected_dialog": destination}
        assert not staged.started and scope.relay.video_relay is None
        assert scope.relay.left_media.contract is old[0] and scope.relay.right_media.contract is old[1]
        result.validate()
        await result.commit()
        assert client.committed and scope.relay.video_relay is staged and staged.started
        _parsed = SDP.parse_sdp(result.answer_sdp)
        assert f"m=video {staged.left_port}" in result.answer_sdp and "a=sendrecv" in result.answer_sdp
        assert staged.left_stream.attachment.current and staged.right_stream.attachment.current
        if superseded:
            client.dialog = replace(candidate, remote_rtp_port=42004)
            scope.relay.right_media.prepare_media_update(client.dialog).commit()
            new_contract = scope.relay.right_media.contract
            await result.rollback()
            assert scope.relay.video_relay is staged and not staged._stop_requested
            assert staged.left_stream.attachment.current and staged.right_stream.attachment.current
            assert scope.relay.right_media.contract is new_contract
        else:
            await result.finalize()


async def test_bridge_video_removal_updates_both_dialogs_and_stops_media(monkeypatch):
    previous = _invite(call_id="source", video_format=JPEG)
    updated = replace(previous, video_format=None, local_video_format=None, video_answer_format=None,
        remote_video_rtp_port=0, remote_video_rtcp_port=0)
    destination, candidate = _dialog(JPEG), _dialog()
    async with _bridge(monkeypatch, previous, destination) as scope:
        client = _bind_client(monkeypatch, scope, destination, candidate)
        old_video = scope.video
        fds = tuple(stream.rtp_socket.fileno() for stream in scope.streams)
        from custom_components.voip_stack.drivers.sip.media_update import incoming_media_result
        preparation = await bridge_video_offer.prepare_bridge_video_change(scope.hass, "192.0.2.10", previous, updated, scope.relay)
        result = await incoming_media_result(preparation)
        assert result.status == 200
        assert client.prepared == {"local_video_rtp_port": 0, "video_formats": (JPEG,),
            "video_direction": "inactive", "expected_dialog": destination}
        assert scope.relay.video_relay is old_video and not old_video._stop_requested
        result.validate()
        await result.commit()
        assert client.committed and scope.relay.video_relay is None and not old_video._stop_requested
        assert client.dialog is candidate and client._fixture_pending is None
        await result.finalize()
        assert old_video._stop_requested
        assert scope.relay.left_media.contract.send_format == updated.send_format
        assert scope.relay.right_media.contract.remote_rtp_port == candidate.remote_rtp_port
        assert all(video_leg(stream).peer is None for stream in scope.streams)
        assert tuple(stream.rtp_socket.fileno() for stream in scope.streams) == fds


@pytest.mark.parametrize("local_parameters", ["", "Z0IAH5WoFAFuQA==,aM48gA=="], ids=["", "local-encoder"])
async def test_bridge_video_inactive_updates_both_video_legs_atomically(monkeypatch, local_parameters):
    remote_format = SDP.RtpVideoFormat(payload_type=105, encoding="H264", profile_level_id="42001f",
        sprop_parameter_sets="Z0IAH5WoFAFuQA==,aM4xUg==", fmtp="max-fs=3600")
    local_sdp = ("v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\ns=Local encoder\r\n"
        "c=IN IP4 192.0.2.10\r\nt=0 0\r\nm=video 43002 RTP/AVP 105\r\n"
        "a=rtpmap:105 H264/90000\r\na=sendrecv\r\n"
        "a=fmtp:105 profile-level-id=42001f;packetization-mode=1;level-asymmetry-allowed=1;max-fs=3600"
        + (f";sprop-parameter-sets={local_parameters}" if local_parameters else "") + "\r\n")
    local_format = SDP.offered_video_formats(local_sdp)[0]
    previous = _invite(call_id="source", video_format=JPEG)
    inactive = _video("inactive")
    updated = replace(previous, video_format=inactive, local_video_format=inactive, video_answer_format=inactive)
    destination = _dialog(remote_format, local_video_format=remote_format, local_sdp_body=local_sdp)
    accepted_video = replace(remote_format, direction="inactive")
    candidate = _dialog(accepted_video, local_video_format=accepted_video)
    async with _bridge(monkeypatch, previous, destination) as scope:
        destination = replace(destination, local_video_rtp_port=scope.video.right_port,
            local_sdp_body=local_sdp.replace("m=video 43002", f"m=video {scope.video.right_port}"))
        client = _bind_client(monkeypatch, scope, destination, candidate)
        old_audio = scope.relay.left_media.contract, scope.relay.right_media.contract
        old_video = scope.video.left, scope.video.right
        result = await module.async_prepare_media_update(scope.hass, "192.0.2.10", previous, updated, "INVITE")
        assert result.status == 200
        assert client.prepared["local_video_rtp_port"] == scope.video.right_port
        assert client.prepared["video_direction"] == "inactive"
        advertised, = client.prepared["video_formats"]
        assert (advertised.payload_type, advertised.encoding, advertised.clock_rate,
            advertised.profile_level_id, advertised.packetization_mode, advertised.level_asymmetry_allowed) == (
                105, "H264", 90000, "42001f", 1, True)
        assert advertised.sprop_parameter_sets == local_parameters
        assert SDP.video_fmtp_parameters(advertised)["max-fs"] == "3600"
        assert SDP.serialized_video_fmtp(advertised) == SDP.serialized_video_fmtp(local_format)
        assert not client.committed
        assert (scope.video.left, scope.video.right) == old_video
        assert scope.relay.left_media.contract is old_audio[0] and scope.relay.right_media.contract is old_audio[1]
        result.validate()
        await result.commit()
        assert client.committed
        assert scope.relay.left_media.contract.send_format == updated.send_format
        assert scope.relay.right_media.contract.send_format == candidate.send_format
        assert scope.video.left.video_format.direction == scope.video.right.video_format.direction == "inactive"
        assert f"m=video {scope.video.left_port}" in result.answer_sdp and "a=inactive" in result.answer_sdp
        await result.finalize()


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("remove_video", [False, True])
async def test_accepted_local_answer_applies_only_its_leg_without_opposite_sip(monkeypatch, side, remove_video):
    from custom_components.voip_stack.ha.media import bridge_media_updates
    previous, destination = _invite(video_format=JPEG), _dialog(JPEG)
    event = SDP.RtpDtmfFormat(118, 16000, frozenset({1, 5}))
    fmt = SDP.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    async with _bridge(monkeypatch, previous, destination) as scope:
        original = previous if side == "left" else destination
        values = dict(send_format=fmt, recv_format=fmt,
            remote_rtp_host="203.0.113.70", remote_rtp_port=49000,
            remote_audio_rtcp_host="203.0.113.71", remote_audio_rtcp_port=49007,
            audio_rtcp_min_interval=5, audio_rtcp_allowed=True,
            remote_video_rtp_host="203.0.113.72", remote_video_rtp_port=0 if remove_video else 49002,
            remote_video_rtcp_host="203.0.113.73", remote_video_rtcp_port=0 if remove_video else 49009,
            video_format=None if remove_video else JPEG,
            local_video_format=None if remove_video else JPEG)
        if side == "left":
            values.update(video_answer_format=None if remove_video else JPEG,
                dtmf_direction=SDP.RtpDtmfDirection(event, event, (event,), (event,)))
        else:
            values.update(dtmf_payload_type=118, dtmf_clock_rate=16000, dtmf_events=event.events,
                send_dtmf_payload_type=118, send_dtmf_clock_rate=16000,
                send_dtmf_events=event.events, recv_dtmf_formats=(event,), send_dtmf_formats=(event,))
        candidate = replace(original, **values)
        opposite_sip = AsyncMock(side_effect=AssertionError("An accepted local answer must not offer to the other leg"))
        from custom_components.voip_stack.ha.media import source_offer
        monkeypatch.setattr(source_offer, "prepare_source_video_update", opposite_sip)
        monkeypatch.setattr(bridge_offer, "prepare_bridge_video_change", opposite_sip)
        leg = getattr(scope.relay, side + "_media")
        other_side = "right" if side == "left" else "left"
        other = getattr(scope.relay, other_side + "_media")
        old_contract, other_contract = leg.contract, other.contract
        old_video = getattr(scope.video, side)
        opposite_video = getattr(scope.video, other_side)
        opposite_video.rx_ssrc, opposite_video.rtcp_source_port = 4567, 42003
        opposite_receive = opposite_video.receive_state
        streams = [leg.stream, other.stream, *scope.streams]
        identities = [(stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(),
            stream.rtp_transport, stream.rtcp_transport) for stream in streams]
        sender, other_codecs = leg.sender, (other.receiver, other.encoder, other.sender)
        observed = []
        leg.observe_revision(lambda: observed.append((
            leg.contract, video_leg(scope.streams[0 if side == "left" else 1]).peer)))
        if side == "left":
            result = await module.async_prepare_media_update(scope.hass, "192.0.2.10", original, candidate, "LOCAL_OFFER")
            assert result.status == 200 and result.media_contract is candidate
        else:
            client = _bind_client(monkeypatch, scope, original, candidate)
            client.on_connected_identity = None
            monkeypatch.setattr(bridge_media_updates, "sip_endpoint_manager", lambda _: None)
            strategy = bridge_media_updates.bridge_media_binder(scope.hass).prepare_pair(
                client, scope.relay, source_call_id=scope.session.call_id)
            await publish_relay_strategies(scope.hass, scope.relay,
                {"left": (None, scope.relay.left_media.attachment.signaling),
                 "right": (client, strategy)})
            result = await client.on_media_update(original, candidate, "LOCAL_OFFER")
        assert leg.contract is old_contract and getattr(scope.video, side) is old_video
        result.validate()
        await result.commit()
        assert observed == []
        if side == "right":
            client.dialog = candidate
        result.commit_accepted(candidate)
        assert scope.session.legs[candidate.call_id].accepted_media_receipt.current
        opposite_sip.assert_not_awaited()
        assert other.contract is other_contract and (other.receiver, other.encoder, other.sender) == other_codecs
        assert leg.sender is sender and leg.contract.send_format == leg.contract.recv_format == fmt
        assert (leg.remote_host, leg.remote_port) == ("203.0.113.70", 49000)
        assert (leg.contract.remote_audio_rtcp_host, leg.contract.remote_audio_rtcp_port) == ("203.0.113.71", 49007)
        assert leg.contract.dtmf_direction.recv == event and leg.contract.dtmf_direction.send == event
        accepted_video = video_leg(scope.streams[0 if side == "left" else 1]).peer
        assert observed == [(leg.contract, accepted_video)]
        if remove_video:
            assert accepted_video is None
        else:
            assert (accepted_video.host, accepted_video.port) == ("203.0.113.72", 49002)
            assert (accepted_video.rtcp_host, accepted_video.rtcp_port) == ("203.0.113.73", 49009)
        actual_opposite = getattr(scope.video, other_side)
        assert (actual_opposite.rx_ssrc, actual_opposite.rtcp_source_port) == (4567, 42003)
        assert actual_opposite.receive_state is opposite_receive
        for stream, rtp_fd, rtcp_fd, rtp_transport, rtcp_transport in identities:
            assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(),
                stream.rtp_transport, stream.rtcp_transport) == (rtp_fd, rtcp_fd, rtp_transport, rtcp_transport)


@pytest.mark.parametrize("superseded", [False, True])
async def test_accepted_unattached_video_uses_same_stream_and_stale_prepare_is_inert(monkeypatch, superseded):
    from custom_components.voip_stack.drivers.sip.media_leg_updates import prepare_accepted_leg_update
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
    previous, destination = _invite(), _dialog()
    candidate = replace(previous, video_format=JPEG, local_video_format=JPEG, video_answer_format=JPEG,
        remote_video_rtp_host="198.51.100.20", remote_video_rtp_port=42002,
        remote_video_rtcp_host="198.51.100.20", remote_video_rtcp_port=42003)
    async with _bridge(monkeypatch, previous, destination, existing_video=False) as scope:
        stream = _video_stream()
        scope.streams.append(stream)
        scope.registry.attach_leg_media(scope.session.call_id, previous.call_id, "video", stream)
        leg = scope.relay.left_media
        old_audio = leg.contract
        fds = stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()
        result = await prepare_accepted_leg_update(scope.registry, scope.session.call_id, previous, candidate)
        assert leg.contract is old_audio and stream.attachment is None and video_leg(stream).peer is None
        if superseded:
            successor = leg.connect_pcm("successor", lambda *_: None)
            with pytest.raises(RuntimeError, match="SIP leg changed"):
                await result.commit()
            await result.rollback()
            assert successor.current and leg.contract is old_audio
            assert stream.attachment is None and video_leg(stream).peer is None
        else:
            await result.commit()
            attachment = stream.attachment
            assert isinstance(attachment.owner, VideoHoldConnection) and attachment.current
            assert video_leg(stream).peer.port == 42002
            removed = replace(candidate, video_format=None, local_video_format=None,
                video_answer_format=None, remote_video_rtp_port=0, remote_video_rtcp_port=0)
            update = await prepare_accepted_leg_update(scope.registry, scope.session.call_id, candidate, removed)
            await update.commit()
            assert stream.attachment is attachment and attachment.current
            assert video_leg(stream).peer is None
            assert attachment.owner.peer.port == attachment.owner.peer.rtcp_port == 0
        assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == fds


@pytest.mark.parametrize("side", ["left", "right"])
async def test_connected_remote_offer_keeps_audio_when_other_leg_refuses_optional_video(monkeypatch, side, caplog):
    caplog.set_level(logging.INFO, logger=bridge_video_offer.__name__)
    from custom_components.voip_stack.ha.media import bridge_media_updates
    previous = _invite(video_format=_video("inactive"))
    destination = _dialog(_video("inactive"))
    async with _bridge(monkeypatch, previous, destination) as scope:
        original = previous if side == "left" else destination
        fmt = SDP.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
        values = dict(send_format=fmt, recv_format=fmt, remote_rtp_port=49000,
            video_format=JPEG, local_video_format=JPEG, remote_video_rtp_port=49002)
        if side == "right":
            values["local_video_direction"] = "sendrecv"
        candidate = replace(original, **values)
        if side == "left":
            other_client = _bind_client(monkeypatch, scope, destination, None)
            other_client.last_sip_status_code = 488
            result = await module.async_prepare_media_update(scope.hass, "192.0.2.10", original, candidate, "INVITE")
            assert result.status == 200 and "m=video 0" in result.answer_sdp
        else:
            client = _bind_client(monkeypatch, scope, original, candidate)
            client.on_connected_identity = None
            other_client = AcceptedDialogPeer(_dialog(_video("inactive"), call_id=previous.call_id), None)
            other_client.last_sip_status_code = 488
            sip_calls.attach_sip_client(scope.registry, scope.session.call_id, previous.call_id,
                other_client, role="caller", state="in_call")
            strategy = bridge_media_updates.bridge_media_binder(scope.hass).prepare_pair(
                client, scope.relay, source_call_id=scope.session.call_id, source_client=other_client)
            await publish_relay_strategies(scope.hass, scope.relay,
                {"left": (None, scope.relay.left_media.attachment.signaling),
                 "right": (client, strategy)})
            result = await client.on_media_update(original, candidate, "INVITE")
            assert result is not None and result.answer_video_rtp_port == 0
        assert other_client.prepared is not None, "The remote video refusal must be exercised"
        assert [row for row in caplog.messages if "Video relay update failed" in row] == [
            f"[{scope.session.generation:03d}] Video relay update failed | Peer refused re-INVITE (SIP 488) | Requested JPEG sendrecv"]
        assert not other_client.committed and not other_client.restored
        accepted = result.media_contract
        assert accepted.video_format is None and accepted.send_format == accepted.recv_format == fmt
        leg = getattr(scope.relay, side + "_media")
        other_side = "right" if side == "left" else "left"
        other = getattr(scope.relay, other_side + "_media")
        old_contract, other_contract = leg.contract, other.contract
        fd = leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno()
        opposite_video = getattr(scope.video, other_side)
        assert old_contract.send_format != fmt
        result.validate()
        await result.commit()
        assert leg.contract.send_format == fmt and leg.contract.remote_rtp_port == 49000
        assert other.contract is other_contract and getattr(scope.video, other_side) is opposite_video
        assert video_leg(scope.streams[0 if side == "left" else 1]).peer is None
        assert (leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno()) == fd
        assert all(stream.rtp_socket.fileno() >= 0 for stream in scope.streams)


@pytest.mark.parametrize("target,detail", [
    (_video("sendrecv", "H264"), "Incompatible codecs or profiles"),
    (_video("recvonly"), "No compatible direction"),
])
async def test_bridge_diagnostics_explain_absent_video_without_exposing_sdp(monkeypatch, caplog, target, detail):
    previous = _invite(video_format=_video("recvonly"))
    destination = _dialog(target)
    async with _bridge(monkeypatch, previous, destination) as scope:
        caplog.set_level(logging.INFO, logger=sip_bridge.__name__)
        relay, _, _ = await sip_bridge.async_prepare_invite_pair_video(
            scope.hass, previous, destination, call_id=scope.session.call_id,
            left_leg_id=previous.call_id, right_leg_id=destination.call_id, right_peer=scope.video.right)
        if relay is not None:
            await relay.stop()
        rows = [row for row in caplog.messages if detail in row]
        assert len(rows) == 1 and rows[0].startswith(f"[{scope.session.generation:03d}]")
        assert "JPEG" in rows[0] and target.encoding in rows[0]
        assert "198.51.100.20" not in rows[0] and "m=video" not in rows[0]
