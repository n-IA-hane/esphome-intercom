"""Retained UAC/UAS video updates use the current dialog and relay owners."""

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.sip import calls as sip_calls


from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .test_outbound_bridge_commit import owned_bridge as owned_bridge
from .permanent_media_support import (
    make_relay, close_relay, registered_relay, publish_relay_strategies,
)
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


def _video_stream():
    data, control = bind_media_pair()
    return MediaStream(data.getsockname()[1], rtp_socket=data, rtcp_socket=control)


@pytest.mark.parametrize("phase", ["prepare", "rollback"])
@pytest.mark.parametrize("ownership", ["current", "replaced", "stale_generation"])
async def test_unrecoverable_converter_restore_terminates_only_current_owner(phase, ownership):
    from custom_components.voip_stack.drivers.sip.video_generation import prepare_owned_video_generation
    from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoTranscodeRestoreError
    session = SimpleNamespace(call_id="logical-video", generation=7)
    video = SimpleNamespace(left=object(), right=object(), left_stream=MediaStream(44000),
        right_stream=MediaStream(44002), _staged_peers={}, _stop_requested=False)
    owner = SimpleNamespace(video_relay=video)
    current, generation_current = [owner], [True]
    registry = SimpleNamespace(resource_for=lambda *_: current[0],
        is_generation_current=lambda *_: generation_current[0], request_termination=Mock())

    async def fail():
        if ownership == "replaced":
            current[0] = SimpleNamespace(video_relay=video)
        elif ownership == "stale_generation":
            generation_current[0] = False
        raise VideoTranscodeRestoreError("replacement and previous encoder both failed")

    async def prepare(**_kwargs):
        if phase == "prepare":
            await fail()
        return AsyncMock(), fail

    video.async_prepare_peer_generation = prepare
    with pytest.raises(VideoTranscodeRestoreError):
        _commit, rollback = await prepare_owned_video_generation(registry, session, video,
            left=object(), right=object())
        await rollback()
    if ownership == "current":
        registry.request_termination.assert_called_once()
        assert registry.request_termination.call_args.args[0] == session.call_id
        assert registry.request_termination.call_args.kwargs == {"generation": 7}
    else:
        registry.request_termination.assert_not_called()


class _AnswerPeer(asyncio.DatagramProtocol):
    """Independent localhost SIP answerer, with every PDU retained in the test."""

    def __init__(self):
        self.requests = []
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, addr):
        from custom_components.voip_stack.core import sip, sdp
        message = sip.parse_message(raw)
        if message.is_response:
            return
        self.requests.append(message)
        if message.method == "ACK":
            return
        headers = [
            *(("Via", value) for value in message.header_values("Via")),
            ("From", message.header("From")),
            ("To", message.header("To") if ";tag=" in message.header("To") else message.header("To") + ";tag=owned-peer"),
            ("Call-ID", message.header("Call-ID")), ("CSeq", message.header("CSeq")),
            ("Contact", "<sip:peer@127.0.0.1:%d>" % self.transport.get_extra_info("sockname")[1]),
        ]
        body = ""
        if message.method == "INVITE":
            audio = sdp.offered_pcm_formats(message.body)[0]
            video = sdp.offered_video_formats(message.body)[0]
            body = sdp.build_answer_directional(
                "127.0.0.1", "127.0.0.1", 41000, audio, audio,
                remote_sdp=message.body, video_port=43000, video_format=video,
                video_direction=sdp.local_direction_for_remote(video.direction),
            )
            headers.append(("Content-Type", "application/sdp"))
        self.transport.sendto(sip.build_response(200, "OK", headers, body.encode()), addr)


@pytest.fixture
async def source_uac(socket_enabled, request):
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.core.sdp import RtpVideoFormat
    transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
        _AnswerPeer, local_addr=("127.0.0.1", 0),
    )
    client = SipCallClient(
        local_ip="127.0.0.1", local_name="owned-source", local_sip_port=0,
        local_rtp_port=42000, local_video_rtp_port=44000,
        video_formats=(RtpVideoFormat(payload_type=103, encoding="H264"),),
        video_direction=getattr(request, "param", "sendrecv"),
        supported_formats=(AudioFormat(16000, "s16le", 1, 10),),
    )
    watcher = None
    try:
        result = await client.invite(
            target="peer", remote_host="127.0.0.1",
            remote_sip_port=transport.get_extra_info("sockname")[1], timeout=1,
        )
        assert result == "in_call"
        watcher = asyncio.create_task(client.wait_for_dialog_termination())
        yield client, peer
    finally:
        if client.dialog is not None:
            await client.terminate(timeout=.5)
        await client.close()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        transport.close()


@pytest.mark.parametrize("source_uac", ["sendrecv", "sendonly", "recvonly"], indirect=True)
async def test_uac_source_update_and_compensation_keep_one_dialog_on_real_udp(source_uac):
    from custom_components.voip_stack.ha.media.source_offer import prepare_source_video_update
    from custom_components.voip_stack.core import sdp
    client, peer = source_uac
    previous = client.dialog
    prepared = await prepare_source_video_update(
        object(), "logical-parking-alias", source_client=client,
        local_video_rtp_port=44000, video_formats=(previous.video_format,),
        video_direction="inactive", timeout=1,
    )
    assert prepared is not None and client.dialog is previous
    assert prepared.candidate.local_video_direction == "inactive"
    assert prepared.commit() and client.dialog is prepared.candidate
    restoring = await prepared.compensate(client.dialog)
    assert restoring is not None and client.dialog is prepared.candidate
    assert restoring.candidate.local_video_direction == previous.local_video_direction
    assert restoring.commit()
    assert client.dialog.local_video_direction == previous.local_video_direction
    invites = [m for m in peer.requests if m.method == "INVITE"]
    assert len(invites) == 3
    assert len({m.header("Call-ID") for m in invites}) == 1
    assert [sdp.offered_video_formats(m.body)[0].direction for m in invites] == [previous.local_video_direction, "inactive", previous.local_video_direction]
    audio = [m.body.split(b"m=video", 1)[0].split(b"m=audio", 1)[1] for m in invites]
    assert audio[0] == audio[1] == audio[2]
    assert not any(m.method == "BYE" for m in peer.requests)


async def test_uac_compensation_does_not_touch_a_newer_dialog(source_uac):
    from custom_components.voip_stack.ha.media.source_offer import prepare_source_video_update
    client, peer = source_uac
    previous = client.dialog
    prepared = await prepare_source_video_update(
        object(), "logical-alias", source_client=client,
        local_video_rtp_port=44000, video_formats=(previous.video_format,),
        video_direction="inactive", timeout=1,
    )
    assert prepared is not None
    newer = replace(previous, remote_rtp_port=41002)
    client.dialog = newer
    assert not prepared.commit()
    assert await prepared.compensate(previous) is None
    assert client.dialog is newer
    assert len([m for m in peer.requests if m.method == "INVITE"]) == 2


def _dialog(direction="sendrecv", *, call_id="wire-source"):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.drivers.sip.sip_client import SipDialog
    audio = sdp.RtpPcmFormat(payload_type=0, encoding="PCMU", sample_rate=8000, channels=1)
    video = sdp.RtpVideoFormat(payload_type=103, encoding="H264", direction=direction)
    local_direction = sdp.local_direction_for_remote(direction)
    local_sdp = media_inputs.build_offer_directional("127.0.0.1", "127.0.0.1", 42000,
        [audio.audio_format], [audio.audio_format], video_port=44000,
        video_formats=(video,), video_direction=local_direction)
    return SipDialog(
        target="peer", remote_host="127.0.0.1", remote_sip_port=5060,
        remote_rtp_host="127.0.0.1", remote_rtp_port=41000,
        local_rtp_port=42000, call_id=call_id,
        local_uri="sip:ha@localhost", remote_uri="sip:peer@localhost",
        send_format=audio, recv_format=audio, video_format=video,
        local_video_format=video, remote_video_rtp_host="127.0.0.1",
        remote_video_rtp_port=43000, remote_video_rtcp_port=43001,
        local_video_rtp_port=44000,
        local_video_direction=local_direction, local_sdp_body=local_sdp,
    )


def _uas_compensation_endpoint(previous, candidate, restored, *, local_sdp=None):
    """Use the production UAS compensation policy with an observed offer boundary."""
    from custom_components.voip_stack.core.media.local_offer import LocalOfferOutcome, LocalOfferStatus
    from custom_components.voip_stack.drivers.sip.sip_server_offers import SipServerOffers
    from types import MethodType

    active = SimpleNamespace(invite=previous, local_sdp_body=local_sdp or previous.local_sdp_body,
        answer_sdp="")
    def commit(_call_id, old, new):
        if active.invite is not old:
            return False
        active.invite = new
        active.local_sdp_body = new.local_sdp_body
        return True
    endpoint = SimpleNamespace(active_dialogs={"wire-source": active}, commit_prepared_reinvite=commit,
        async_prepare_local_offer=AsyncMock(return_value=LocalOfferOutcome(
            LocalOfferStatus.ACCEPTED, candidate, restored)), _terminate_dialog=AsyncMock())
    endpoint.restore_prepared_reinvite = MethodType(SipServerOffers.restore_prepared_reinvite, endpoint)
    return endpoint, active


@pytest.mark.parametrize("remote,expected", [("sendonly", "recvonly"), ("recvonly", "sendonly")])
async def test_uas_compensation_restores_local_one_way_direction(remote, expected):
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
    previous, candidate, restored = _dialog(remote), _dialog("inactive"), _dialog(remote)
    endpoint, active = _uas_compensation_endpoint(previous, candidate, restored)
    prepared = PreparedEndpointVideoReinvite(endpoint, "wire-source", previous, candidate,
        previous_local_sdp=active.local_sdp_body)
    restoring = await prepared.compensate(previous)
    assert restoring is not None and active.invite is candidate
    assert endpoint.async_prepare_local_offer.await_args.kwargs["video_direction"] == expected
    assert restoring.commit()
    assert active.invite is restored


async def test_uas_compensation_never_overwrites_a_newer_dialog():
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
    previous, candidate, newer = _dialog(), _dialog("inactive"), _dialog("recvonly")
    active = SimpleNamespace(invite=candidate)
    endpoint = SimpleNamespace(
        active_dialogs={"wire-source": active}, commit_prepared_reinvite=Mock(return_value=True),
        restore_prepared_reinvite=AsyncMock(return_value=newer),
    )
    prepared = PreparedEndpointVideoReinvite(endpoint, "wire-source", previous, candidate, committed=True)
    active.invite = newer
    assert await prepared.compensate(candidate) is None
    endpoint.restore_prepared_reinvite.assert_not_awaited()


async def test_uas_compensation_keeps_local_policy_when_remote_offer_was_sendrecv():
    from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
    previous, candidate, restored = _dialog(), _dialog("inactive"), _dialog()
    local_sdp = (
        "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        "m=video 44000 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\na=recvonly\r\n"
    )
    endpoint, active = _uas_compensation_endpoint(previous, candidate, restored, local_sdp=local_sdp)
    endpoint.async_prepare_video_reinvite = AsyncMock(return_value=candidate)
    manager = SipEndpointManager.__new__(SipEndpointManager)
    manager._dialog_endpoints = lambda: [endpoint]
    prepared = await manager.async_prepare_video_reinvite("wire-source", video_direction="inactive")
    assert prepared is not None and prepared.commit()
    restoring = await prepared.compensate(candidate)
    assert restoring is not None and active.invite is candidate
    assert endpoint.async_prepare_local_offer.await_args.kwargs["video_direction"] == "recvonly"
    assert restoring.commit()


async def test_explicit_uac_accepts_logical_alias_but_rejects_wrong_dialog_identity():
    from custom_components.voip_stack.ha.media.source_offer import prepare_source_video_update
    previous, candidate = _dialog(), _dialog("inactive")
    client = SimpleNamespace(
        dialog=previous, dialog_ids=SimpleNamespace(call_id="wire-source"),
        async_prepare_video_reinvite=AsyncMock(return_value=candidate),
    )
    prepared = await prepare_source_video_update(object(), "logical-park-alias", source_client=client)
    assert prepared is not None and prepared.previous is previous
    client.async_prepare_video_reinvite.assert_awaited_once_with(expected_dialog=previous)
    client.async_prepare_video_reinvite.reset_mock()
    client.dialog_ids.call_id = "replacement-wire-dialog"
    assert await prepare_source_video_update(object(), "logical-park-alias", source_client=client) is None
    client.async_prepare_video_reinvite.assert_not_awaited()


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("direction", ["inactive", "sendonly", "recvonly", "sendrecv"])
@pytest.mark.parametrize("outcome", ["commit", "rollback", "stale_control", "stale_dialog", "stale_callback"])
async def test_caller_uac_retained_video_uses_staged_generation(monkeypatch, socket_enabled, side, direction, outcome):
    from custom_components.voip_stack.ha.media import bridge_media_updates as module
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_rtp_peer, dialog_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
    previous, other = _dialog(), _dialog(call_id="wire-destination")
    updated = replace(previous, video_format=replace(previous.video_format, direction=direction))
    left, right = (previous, other) if side == "left" else (other, previous)
    relay = make_relay(dialog_rtp_peer(left), dialog_rtp_peer(right))
    await relay.start()
    streams = (_video_stream(), _video_stream())
    video = SipVideoRtpRelay(left=dialog_video_rtp_peer(left), right=dialog_video_rtp_peer(right),
        left_stream=streams[0], right_stream=streams[1])
    await video.start()
    relay.attach_video_relay(video)
    context = registered_relay(relay, (left, right), compose_drivers=True)
    hass, _registry, session = context.hass, context.registry, context.session
    client = context.clients[0 if side == "left" else 1]
    records = []
    unsubscribe = _registry.subscribe_committed(records.append)
    monkeypatch.setattr(call_projection, "publish_bridge_projection", Mock())
    from custom_components.voip_stack.drivers.sip.dialog_signaling import MediaStrategy
    strategy = module.bridge_media_binder(hass).prepare_side(client, relay,
        source_call_id=session.call_id, side=side)
    strategies = {name: (other_client, strategy if name == side else MediaStrategy(kind="bridge"))
        for name, other_client in zip(("left", "right"), context.clients, strict=True)}
    await publish_relay_strategies(hass, relay, strategies)
    records.clear()
    old_peer = getattr(video, side)
    old_audio = getattr(relay, side)
    previous_control = session.control
    generation = session.generation
    try:
        prepared = await client.on_media_update(previous, updated, "INVITE")
        assert prepared is not None
        assert getattr(video, side) is old_peer
        if outcome != "commit":
            if outcome == "stale_control":
                session.install_conversation_control("successor")
                assert session.control is not previous_control
                assert session.generation == generation
            elif outcome == "stale_dialog":
                client.dialog = replace(previous, remote_rtp_port=41002)
            elif outcome == "stale_callback":
                successor = dict(strategies)
                from custom_components.voip_stack.drivers.sip.dialog_signaling import MediaStrategy
                successor[side] = (client, MediaStrategy(kind="successor"))
                await publish_relay_strategies(hass, relay, successor)
            previous_records = tuple(records)
            if outcome != "rollback":
                expected_error = (
                    "media owner changed"
                    if outcome == "stale_control"
                    else "(ownership changed|strategy changed|generation changed)"
                )
                with pytest.raises(RuntimeError, match=expected_error):
                    await prepared.commit()
            await prepared.rollback()
            assert getattr(video, side) is old_peer
            assert getattr(relay, side) is old_audio
            assert not video._staged_peers
            assert tuple(records) == previous_records
            return
        await prepared.commit()
        assert getattr(video, side).video_format.direction == direction
        assert not video._staged_peers
        assert video._transcode.transcoders == {}
        before_acknowledgement = len(records)
        client.dialog = updated
        from custom_components.voip_stack.core.sip_dialog import (
            AcceptedMediaCommitResult, commit_accepted_media, notify_media_commit,
        )
        assert commit_accepted_media(prepared.commit_accepted, updated) is AcceptedMediaCommitResult.COMMITTED
        notify_media_commit(prepared.on_committed, updated)
        acknowledged = records[before_acknowledgement:]
        # Reapplying an identical accepted description keeps its existing receipt.
        assert len(acknowledged) == int(updated != previous)
        current = session.legs[updated.call_id].accepted_media_receipt
        assert current.current
        if acknowledged:
            assert next(leg for leg in acknowledged[0].snapshot.legs if leg.leg_id == updated.call_id).accepted_media == current.accepted
        assert current.accepted is not None
    finally:
        unsubscribe()
        await close_relay(relay)
        await asyncio.gather(*(stream.close() for stream in streams))


@pytest.mark.parametrize("rollback", [False, True])
async def test_destination_resume_negotiates_retained_uac_source_on_wire(monkeypatch, socket_enabled, rollback):
    from custom_components.voip_stack.ha.media import bridge_media_updates as module
    from custom_components.voip_stack.ha.diagnostics import media_route
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_rtp_peer, dialog_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from .permanent_media_support import attach_runtime

    previous, updated = _dialog("inactive", call_id="destination"), _dialog(call_id="destination")
    from .accepted_sip_test_inputs import accepted_sip_client
    client = accepted_sip_client(previous.call_id, dialog=previous)
    relay = make_relay(dialog_rtp_peer(_dialog()), dialog_rtp_peer(previous))
    streams = (_video_stream(), _video_stream())
    transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
        _AnswerPeer, local_addr=("127.0.0.1", 0))
    source = SipCallClient(local_ip="127.0.0.1", local_name="retained-source", local_sip_port=0,
        local_rtp_port=relay.left_media.local_port, local_video_rtp_port=streams[0].local_port,
        video_formats=(previous.video_format,), supported_formats=(previous.send_format.audio_format,))
    hass = SimpleNamespace(data={}, async_create_task=lambda coro, *_, **__: asyncio.create_task(coro))
    registry = CallRegistry(allow_dark_sessions=True)
    attach_runtime(hass, registry, compose_drivers=True)
    session = registry.upsert("logical-source", owner="sip_bridge", state="in_call")
    monkeypatch.setattr(module, "call_registry", lambda _: registry)
    monkeypatch.setattr(module, "sip_endpoint_manager", lambda _: pytest.fail("UAC source has no UAS endpoint"))
    monkeypatch.setattr(media_route, "publish_media_route", Mock())
    monkeypatch.setattr(call_projection, "publish_bridge_projection", Mock())
    watcher = None
    try:
        assert await source.invite(target="peer", remote_host="127.0.0.1",
            remote_sip_port=transport.get_extra_info("sockname")[1], timeout=1) == "in_call"
        watcher = asyncio.create_task(source.wait_for_dialog_termination())
        active = source.dialog
        from custom_components.voip_stack.ha.media.source_offer import prepare_source_video_update
        hold = await prepare_source_video_update(hass, session.call_id, source_client=source,
            local_video_rtp_port=streams[0].local_port, video_formats=(active.video_format,),
            video_direction="inactive", timeout=1)
        assert hold is not None and hold.commit()
        held_dialog = source.dialog
        relay.left_media.prepare_media_update(held_dialog).commit()
        relay.right_media.prepare_media_update(previous).commit()
        for wire_id, audio_leg, stream in zip((source.dialog_ids.call_id, previous.call_id),
                (relay.left_media, relay.right_media), streams, strict=True):
            registry.attach_leg_media(session.call_id, wire_id, "audio", audio_leg)
            registry.attach_leg_media(session.call_id, wire_id, "video", stream)
        registry.attach_relay(session.call_id, relay)
        await relay.start()
        video = SipVideoRtpRelay(left=dialog_video_rtp_peer(held_dialog), right=dialog_video_rtp_peer(previous),
            left_stream=streams[0], right_stream=streams[1])
        await video.start()
        relay.attach_video_relay(video)
        for endpoint in (source, client):
            registry.add_leg(session.call_id, endpoint.dialog_ids.call_id,
                kind=LegKind.SIP, role="caller" if endpoint is source else "callee", state="in_call")
            registry.observe_leg(session.call_id, endpoint.dialog_ids.call_id,
                kind=LegKind.SIP, role="caller" if endpoint is source else "callee", state="in_call", bind_signaling=SipClientBinding(endpoint))
        builder = module.bridge_media_binder(hass)
        await publish_relay_strategies(hass, relay, {
            "left": (source, builder.prepare_side(source, relay, source_call_id=session.call_id, side="left")),
            "right": (client, builder.prepare_pair(client, relay, source_call_id=session.call_id, source_client=source)),
        })
        sockets = tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) for stream in streams)
        prepared = await client.on_media_update(previous, updated, "INVITE")
        assert prepared is not None
        assert source.dialog is held_dialog
        assert video.left.video_format.direction == "inactive"
        if rollback:
            await prepared.rollback()
            assert source.dialog.local_video_direction == "inactive"
            assert video.left.video_format.direction == "inactive"
            assert video.right.video_format.direction == "inactive"
        else:
            await prepared.commit()
            assert source.dialog.local_video_direction == "sendrecv"
            assert video.left.video_format.direction == "sendrecv"
            assert video.right.video_format.direction == "sendrecv"
        assert tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) for stream in streams) == sockets
        assert not video._staged_peers
        invites = [m for m in peer.requests if m.method == "INVITE"]
        assert len(invites) == (4 if rollback else 3)
        assert len({m.header("Call-ID") for m in invites}) == 1
    finally:
        if source.dialog is not None:
            await source.terminate(timeout=.5)
        await source.close()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await close_relay(relay)
        await asyncio.gather(*(stream.close() for stream in streams))
        transport.close()


async def test_preanswered_bridge_activates_explicit_uac_source_without_uas_lookup(owned_bridge, monkeypatch, caplog):
    from custom_components.voip_stack.core.media.local_offer import LocalOfferOutcome, LocalOfferStatus
    from custom_components.voip_stack.core.sip_dialog import PreparedDialogIdentity
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from tests.test_outbound_bridge_commit import (
        SignalingBoundary, _dialog as bridge_dialog, _wire_exchange, _video_exchange,
    )

    h = owned_bridge
    source = SignalingBoundary(bridge_dialog(
        "retained-wire-call", h.peers[0], h.ports.ports[0], h.invite.send_format), h.ports)
    # This signaling boundary advertises its bound loopback ports directly;
    # there is no discovered or translated media endpoint to substitute.
    source.media_endpoints = {}
    h.registry.add_leg(h.invite.call_id, source.dialog_ids.call_id, kind=LegKind.SIP, role="caller", state="in_call")
    sip_calls.attach_sip_client(h.registry, h.invite.call_id, source.dialog_ids.call_id,
        source, role="caller", state="in_call")
    h.source_client = source
    video = h.enable_video()
    previous = source.dialog = replace(source.dialog, local_video_direction="inactive",
        local_sdp_body=media_inputs.build_offer_directional("127.0.0.1", "127.0.0.1",
            source.dialog.local_rtp_port, [source.dialog.send_format.audio_format],
            [source.dialog.recv_format.audio_format], video_port=video.left_port,
            video_format=source.dialog.video_format, video_direction="inactive"))
    candidate = replace(previous, local_video_direction="sendrecv",
        local_sdp_body=previous.local_sdp_body.replace("a=inactive", "a=sendrecv"))
    pending = []

    async def accept_offer(*, expected_dialog, **options):
        assert expected_dialog is previous and source.dialog is previous
        assert options["local_video_rtp_port"] == video.left_port
        assert options["video_direction"] == "sendrecv"
        assert options["media_sockets"] == {
            "video": video.left_stream.rtp_socket,
            "video_rtcp": video.left_stream.rtcp_socket,
        }
        relay = h.registry.resource_for(h.invite.call_id, "relay")
        assert relay.connected and relay.left_media is source.audio_media
        # The optional video offer starts after the common audio connection.
        # Its accepted answer comes from this explicit UAC boundary; all media
        # preparation, application and two-way UDP PCM remain production code.
        await _wire_exchange(h, relay)
        pending.append(PreparedDialogIdentity(source, previous, candidate))
        return LocalOfferOutcome(LocalOfferStatus.ACCEPTED, previous, candidate, 200, "OK", True)

    source.async_prepare_local_offer = AsyncMock(side_effect=accept_offer)
    source.prepared_reinvite_identity = lambda value: next((identity for identity in pending
        if identity.candidate is value and identity.previous is source.dialog), None)

    def commit_offer(old, new):
        if source.dialog is not old or source.prepared_reinvite_identity(new) is None:
            return False
        source.dialog = new
        pending.clear()
        return True

    source.commit_prepared_reinvite = commit_offer
    class UnavailableUasDialog:
        def __getattr__(self, operation):
            pytest.fail(f"A retained UAC source must not call the UAS operation {operation}")

    # The projector can read the installed endpoint. Neither media nor
    # diagnostics can borrow its dialogs or signal on behalf of this UAC.
    guard = UnavailableUasDialog()
    h.runtime.services.adopt("udp_listener", guard)
    commits = []
    native_commit = MediaConnection.commit

    def commit_connection(connection, **options):
        result = native_commit(connection, **options)
        commits.append(connection)
        return result

    monkeypatch.setattr(MediaConnection, "commit", commit_connection)
    result = await h.commit(response_already_sent=True)
    await result.relay.video_upgrade.wait()
    assert result is not None and result.relay.connected
    source.async_prepare_local_offer.assert_awaited_once()
    assert source.dialog is candidate and not pending
    audio = result.relay.left_media
    assert audio.signaling.client is source
    assert audio.signaling.current()[1] is audio.attachment
    assert audio.signaling.current()[2] is audio.attachment.signaling
    assert result.relay.left_media is source.audio_media
    audio_tokens = result.relay._connection.attachments
    assert audio_tokens and any(all(token in connection.attachments for token in audio_tokens)
        for connection in commits)
    assert h.registry.get_leg_media(h.invite.call_id, source.dialog_ids.call_id).audio is audio
    assert result.relay.video_relay is not None and result.relay.video_relay.started
    assert result.relay.video_relay.left_stream is video.left_stream
    await _video_exchange(h, result.relay.video_relay)
    # Terminal preparation inventories *all* listeners after media work ends.
    assert h.runtime.services.release("udp_listener", guard)
    await h.terminate()
    h.assert_released()
    assert source.closed == source.terminated == 1
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    assert not h.session.task_failures


@pytest.mark.parametrize("protocol", ["uac", "uas"])
@pytest.mark.parametrize("preanswered", [False, True])
@pytest.mark.parametrize("outcome", ["commit", "rollback", "stale_generation", "stale_video_peer", "stale_media_revision", "prepare_failure"])
async def test_parked_source_reoffer_keeps_child_inactive_and_updates_audio_atomically(
    monkeypatch, socket_enabled, protocol, preanswered, outcome,
):
    from custom_components.voip_stack.ha.composition import local_application as local_application
    from custom_components.voip_stack.ha.media import media_renegotiation as uas
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    from custom_components.voip_stack.drivers.sip.application_source import application_source_from_dialog
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_rtp_peer, dialog_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
    from custom_components.voip_stack.core import sip, sdp
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg
    from .permanent_media_support import attach_runtime, make_audio_leg
    from .accepted_sip_test_inputs import accepted_sip_client

    remote_pairs = [bind_media_pair() for _ in range(3)]
    previous = replace(_dialog("inactive"), remote_rtp_port=remote_pairs[0][0].getsockname()[1],
        remote_video_rtp_port=remote_pairs[1][0].getsockname()[1],
        remote_video_rtcp_port=remote_pairs[1][1].getsockname()[1])
    video_format = replace(previous.video_format, payload_type=105, direction="sendrecv")
    updated = replace(previous, remote_audio_direction="sendonly", local_audio_direction="recvonly",
        video_format=video_format, local_video_format=video_format,
        remote_video_rtp_port=remote_pairs[2][0].getsockname()[1],
        remote_video_rtcp_port=remote_pairs[2][1].getsockname()[1])
    canonical = "logical-park" if protocol == "uac" else previous.call_id

    def invite(dialog):
        body = media_inputs.build_offer_directional("127.0.0.1", "127.0.0.1", dialog.remote_rtp_port,
            [dialog.send_format.audio_format], [dialog.recv_format.audio_format],
            video_port=dialog.remote_video_rtp_port, video_formats=(dialog.video_format,),
            audio_direction=dialog.remote_audio_direction, video_direction=dialog.video_format.direction)
        return SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=sip.parse_sip_uri(dialog.local_uri), caller_uri=sip.parse_sip_uri(dialog.remote_uri),
            target="701", caller="retained", call_id=dialog.call_id, cseq="2 INVITE", remote_sdp=body.encode(),
            send_format=dialog.send_format, recv_format=dialog.recv_format,
            remote_rtp_host=dialog.remote_rtp_host, remote_rtp_port=dialog.remote_rtp_port,
            local_audio_direction=dialog.local_audio_direction, remote_audio_direction=dialog.remote_audio_direction,
            video_format=dialog.video_format, local_video_format=dialog.recv_video_format,
            video_answer_format=dialog.recv_video_format, remote_video_rtp_host=dialog.remote_video_rtp_host,
            remote_video_rtp_port=dialog.remote_video_rtp_port, remote_video_rtcp_host="127.0.0.1",
            remote_video_rtcp_port=dialog.remote_video_rtcp_port)

    registry = CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={}, async_create_task=lambda coro, *_, **__: asyncio.create_task(coro))
    attach_runtime(hass, registry, compose_drivers=True)
    session = registry.upsert(canonical, owner="parking", state="in_call", caller="retained", callee="Parking701")
    source = (application_source_from_dialog(previous, call_id=canonical, caller="retained", allow_video=True)
              if protocol == "uac" else invite(previous))
    audio = make_audio_leg(dialog_rtp_peer(previous))
    audio.prepare_media_update(audio_contract_from_negotiated(previous if protocol == "uac" else source)).commit()
    stream = _video_stream()
    registry.attach_leg_media(canonical, previous.call_id, "audio", audio)
    owner = registry.attach_leg_media(canonical, previous.call_id, "video", stream)
    client = accepted_sip_client(previous.call_id, dialog=previous) if protocol == "uac" else None
    leg = registry.add_leg(canonical, previous.call_id, kind=LegKind.SIP, role="caller", state="in_call")
    if protocol == "uac":
        registry.observe_leg(canonical, previous.call_id, kind=LegKind.SIP, role="caller", state="in_call", bind_signaling=SipClientBinding(client))
        from custom_components.voip_stack.drivers.sip.dialog_signaling import ensure_leg_signaling
        ensure_leg_signaling(registry, client)
    else:
        leg.driver.bind_incoming_contract(source)
    media = bind_local_call_media(
        hass, invite=source, port=audio, reservation=None,
        session_id=canonical, leg_id=previous.call_id, on_complete=AsyncMock(),
    )
    video = VideoHoldConnection(stream, dialog_video_rtp_peer(previous))
    await video.start()
    media.video_hold = video
    await media.start()
    source = media.invite
    application = SimpleNamespace(hass=hass, session=session, media=media, source_client=client, invite=source)
    registry.attach_relay(canonical, media)
    registry.own_resource(canonical, "parking:" + canonical, application, None)
    registry.set_pending_invite(canonical, source)
    if preanswered:
        registry.own_resource(canonical, "preanswered:" + canonical,
            {"audio_leg": audio, "local_rtp_port": audio.local_port, "video_stream": stream}, None)
    from custom_components.voip_stack.ha.media import media_ports
    monkeypatch.setattr(media_ports, "acquire_media_stream",
        lambda *_args, **_kwargs: pytest.fail("parked leg must not acquire another media stream"))
    if outcome == "prepare_failure":
        if protocol == "uas":
            from custom_components.voip_stack.ha.media import application_offer
            monkeypatch.setattr(application_offer, "build_answer_directional", Mock(side_effect=ValueError("injected SDP failure")))
        else:
            monkeypatch.setattr(video, "prepare_media_update", Mock(side_effect=RuntimeError("injected stage failure")))
    old_peer, old_audio, old_owner = video.peer, audio.contract, owner
    identity = (audio, audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
        stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.rtp_transport, stream.rtcp_transport)
    prepared = None
    successor = None
    try:
        if protocol == "uac":
            if outcome == "prepare_failure":
                with pytest.raises(RuntimeError, match="injected stage failure"):
                    await client.on_media_update(previous, updated, "INVITE")
            else:
                prepared = await client.on_media_update(previous, updated, "INVITE")
                assert prepared is not None and prepared.answer_video_rtp_port == stream.local_port
        else:
            prepared = await uas.async_prepare_media_update(hass, "127.0.0.1", source, invite(updated), "INVITE")
            if outcome != "prepare_failure":
                assert prepared.status == 200
                section = sdp.parse_video_sdp(prepared.answer_sdp)
                assert section["media_port"] == stream.local_port and section["direction"] == "inactive"
        assert media.invite is source and media.can_send
        assert video.peer is old_peer and audio.contract is old_audio
        if outcome == "prepare_failure":
            if protocol == "uas":
                assert prepared.status == 488
            assert application.invite is source and registry.artifact_for(canonical, "pending_invite") is source
            assert not session.video_intent_lock.locked()
            return
        replacement_peer = replacement_source = None
        if outcome != "commit":
            if outcome == "stale_generation":
                registry.sessions.pop(canonical)
                successor = registry.upsert(canonical, owner="successor", state="in_call")
                assert successor.generation != session.generation
                with pytest.raises(RuntimeError):
                    await prepared.commit()
            elif outcome == "stale_video_peer":
                replacement_peer = replace(old_peer, port=old_peer.port + 10,
                    advertised_port=old_peer.advertised_port + 10,
                    rtcp_port=old_peer.rtcp_port + 10, advertised_rtcp_port=old_peer.advertised_rtcp_port + 10)
                video.prepare_media_update(replacement_peer).commit()
                with pytest.raises(RuntimeError):
                    await prepared.commit()
            elif outcome == "stale_media_revision":
                audio.prepare_media_update(replace(old_audio, remote_rtp_port=old_audio.remote_rtp_port + 10)).commit()
                replacement_source = media.invite
                with pytest.raises(RuntimeError):
                    await prepared.commit()
            await prepared.rollback()
            assert media.invite is (replacement_source if replacement_source is not None else source)
            assert media.can_send and application.invite is source
            assert video.peer is (replacement_peer if replacement_peer is not None else old_peer)
            if successor is not None:
                assert registry.get_session(canonical) is successor and successor.owner == "successor"
        else:
            await prepared.commit()
            if protocol == "uac":
                client.dialog = prepared.media_contract
            if prepared.commit_accepted is not None:
                prepared.commit_accepted(prepared.media_contract)
            if prepared.on_committed is not None:
                prepared.on_committed(prepared.media_contract)
            assert not media.can_send and media.can_receive
            assert video.peer.port == updated.remote_video_rtp_port
            assert video.peer.video_format.direction == "inactive"
            assert video_leg(stream).peer is video.peer
            assert registry.artifact_for(canonical, "pending_invite") == media.invite
        assert media.video_hold is video and stream.attachment.owner is video
        assert old_owner.audio is audio and old_owner.video is stream
        assert (audio, audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
            stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.rtp_transport, stream.rtcp_transport) == identity
    finally:
        if prepared is not None and prepared.rollback is not None and session.video_intent_lock.locked():
            await prepared.rollback()
        await media.stop()
        await video.stop()
        await old_owner.close()
        for pair in remote_pairs:
            for sock in pair:
                sock.close()


async def test_parked_source_accepts_negotiated_codec_change_on_its_existing_hold(socket_enabled):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    from custom_components.voip_stack.drivers.sip.application_source import application_source_from_dialog
    from custom_components.voip_stack.drivers.sip.media_leg_updates import prepare_application_leg_update
    from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_rtp_peer, dialog_video_rtp_peer
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.core.sdp import RtpVideoFormat
    from .permanent_media_support import attach_runtime, make_audio_leg
    from .accepted_sip_test_inputs import accepted_sip_client
    previous = _dialog("inactive")
    audio = make_audio_leg(dialog_rtp_peer(previous))
    stream = _video_stream()
    hass = SimpleNamespace(data={}, async_create_task=lambda coro, *a, **k: asyncio.create_task(coro))
    registry = CallRegistry(allow_dark_sessions=True)
    attach_runtime(hass, registry, compose_drivers=True)
    session = registry.upsert(previous.call_id, owner="parking", state="in_call")
    client = accepted_sip_client(previous.call_id, dialog=previous)
    audio.prepare_media_update(previous).commit()
    registry.observe_leg(session.call_id, previous.call_id, kind=LegKind.SIP, role="caller", state="in_call", bind_signaling=SipClientBinding(client))
    registry.attach_leg_media(session.call_id, previous.call_id, "audio", audio)
    owner = registry.attach_leg_media(session.call_id, previous.call_id, "video", stream)
    source = application_source_from_dialog(previous, call_id=session.call_id, caller="retained", allow_video=True)
    media = bind_local_call_media(
        hass, invite=source, port=audio, reservation=None,
        session_id=session.call_id, leg_id=previous.call_id, on_complete=AsyncMock(),
    )
    held = dialog_video_rtp_peer(previous)
    video = VideoHoldConnection(stream, held)
    await video.start()
    media.video_hold = video
    await media.start()
    registry.attach_relay(session.call_id, media)
    accepted_format = RtpVideoFormat(payload_type=105, encoding="VP8")
    identity = stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()
    try:
        result = await prepare_application_leg_update(registry, session.call_id, previous,
            replace(previous, video_format=accepted_format, local_video_format=accepted_format))
        assert result.contract.video_format.encoding == "VP8"
        assert result.contract.local_video_direction == "inactive"
        assert result.video_port == stream.local_port
        assert video.current and video.peer is held and video_leg(stream).peer is held
        await result.commit()
        assert video.current and video_leg(stream).peer is video.peer
        assert video.peer.send_format.encoding == video.peer.recv_format.encoding == "VP8"
        assert video.peer.video_format.direction == "inactive"
        assert audio.can_receive and audio.can_send
        assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == identity
    finally:
        await media.stop()
        await video.stop()
        await owner.close()
