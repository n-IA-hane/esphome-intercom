"""An answered native destination cannot wait for optional browser video."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack import audio_ws_view
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.local_softphone_runtime import (
    PendingLocalSource, async_setup_local_softphone_bridge, start_local_softphone_call,
)
from custom_components.voip_stack.media_connections import acquire_local_endpoint
from custom_components.voip_stack.store import config_entry

from .browser_pcm_probe import verify_pcm_only
from .retained_video_peer import VideoPeer
from .test_owned_video_hold_sequence_ha import BrowserBoundary
from .test_trunk_route_outcomes_ha import initial_ha_account, lab as lab, route_outcome_runtime as route_outcome_runtime
from .test_video_originate_unknown_ha import set_configured_video_policy

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("completion", ["success", "failure", "publication", "successor", "retired_pending"])
async def test_retained_browser_audio_commits_while_video_preparation_waits(lab, monkeypatch, completion):
    config = {CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True}
    lab.runtime.transport_config.update(config)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data=entry.data | config)
    first = await initial_ha_account(lab, "source-a")
    second = await initial_ha_account(lab, "source-b")
    for endpoint in (first, second):
        lab.runtime.endpoints.update(endpoint.endpoint_id, capabilities=frozenset({"audio", "dtmf", "video"}))
    set_configured_video_policy(lab, "bedroom0", True)
    peer = VideoPeer(lab.phones[0], "JPEG")
    monkeypatch.setattr(peer.phone, "answer", peer.answer)
    bridge = async_setup_local_softphone_bridge(lab.hass)
    call = start_local_softphone_call(lab.hass, first.endpoint_id, second.endpoint_id,
        caller_owner_id="retained-video-owner", request_video=True, enable_caller_video_send=True)
    bridge.answer(call.call_id, second.endpoint_id, "previous-video-owner")
    session = lab.calls.get_session(call.call_id)
    participant = session.browser_participant(first.endpoint_id)
    source = PendingLocalSource(lab.hass, bridge.get_call(call.call_id), "127.0.0.1",
        lab.runtime.transport_config["sip_port"], retained_endpoint_id=first.endpoint_id)
    assert source.invite.video_format is not None
    await acquire_local_endpoint(source)
    lab.calls.own_resource(call.call_id, f"browser_source:{call.call_id}", source, None)
    lab.calls.set_pending_invite(call.call_id, source.invite)
    monkeypatch.setattr("custom_components.voip_stack.call_forwarder._roster_from_peers", lambda *_args: lab.roster)
    entered, release = asyncio.Event(), asyncio.Event()
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
    original = SipVideoRtpRelay.prepare

    async def delayed(video):
        if peer.phone.answered.is_set():
            entered.set()
            await release.wait()
            if completion == "failure":
                raise RuntimeError("injected optional video worker failure")
        return await original(video)

    monkeypatch.setattr(SipVideoRtpRelay, "prepare", delayed)
    route = audio_task = None
    try:
        route = await lab.calls.forward_call(call_id=call.call_id, destination="bedroom0", on_failure="resume")
        await asyncio.wait_for(entered.wait(), 3)
        assert peer.phone.answered.is_set(), "The independent destination has accepted the INVITE"
        result = await asyncio.wait_for(asyncio.shield(route), .5)
        assert result.status == "connected" and not release.is_set()
        connection = lab.calls.resource_for(call.call_id, "relay")
        assert connection.connected and connection.video_relay is None
        assert session.browser_participant(first.endpoint_id) is participant
        client = lab.calls.sip_client_for(lab.calls.bridge_link_for(call.call_id))
        audio = audio_ws_view._active_softphone_media_session(lab.hass, first.endpoint_id)
        boundary = BrowserBoundary()
        audio_task = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, boundary, audio,
            endpoint_id=first.endpoint_id))
        await asyncio.wait_for(boundary.ready.wait(), 2)
        probe = SimpleNamespace(lab=lab, client=client, boundary=boundary, peer=peer, media_sequence=1)
        await verify_pcm_only(probe)
        assert not release.is_set(), "Duplex PCM must flow while optional video remains pending"
        accepted = client.dialog
        audio_leg = connection.audio_leg
        audio_identity = audio_leg, audio_leg.stream, audio_leg.stream.rtp_socket, audio_leg.stream.lease
        successor = None
        if completion in {"successor", "retired_pending"}:
            from custom_components.voip_stack.call_control import CallControl
            from custom_components.voip_stack.endpoint_session import SessionHandoff
            from custom_components.voip_stack.media_connections import DirectBrowserConnection

            successor = DirectBrowserConnection(lab.hass, audio_leg,
                session_call_id=session.call_id, endpoint_id=first.endpoint_id, active_session=audio)
            await successor.prepare()
            with SessionHandoff(lab.calls, session):
                def publish(replacement):
                    lab.calls.release_resource(session.call_id, f"relay:{session.call_id}", value=connection)
                    lab.calls.attach_relay(session.call_id, replacement)
                    lab.calls.transition(session.call_id, control=CallControl(session, "bridge"))
                successor.commit(commit_owner=publish)
            replacement_tokens = tuple(successor._connection.attachments)
        elif completion == "publication":
            from custom_components.voip_stack.media_leg import MediaConnection

            original_flush = MediaConnection.flush
            def fail_video_publication(prepared):
                original_flush(prepared)
                if any(isinstance(item.owner, SipVideoRtpRelay) for item in prepared.attachments):
                    raise RuntimeError("injected optional video publication failure")
            monkeypatch.setattr(MediaConnection, "flush", fail_video_publication)
        if completion == "retired_pending":
            await asyncio.wait_for(connection.stop(), .5)
            assert not release.is_set(), "Retirement must cancel only the obsolete local video preparation"
        else:
            release.set()
            await connection.wait_for_video_upgrade()
        if successor is not None:
            await connection.stop()
            assert lab.calls.resource_for(session.call_id, "relay") is successor
            assert successor.connected and tuple(successor._connection.attachments) == replacement_tokens
            assert all(item.current for item in replacement_tokens)
            assert successor.video_relay is None
        elif completion == "success":
            assert connection.connected and connection.video_relay is not None
        else:
            assert connection.connected and connection.video_relay is None
        assert client.dialog is accepted, "Local optional video cannot roll back the accepted SDP"
        assert (audio_leg, audio_leg.stream, audio_leg.stream.rtp_socket, audio_leg.stream.lease) == audio_identity
        assert session.browser_participant(first.endpoint_id) is participant
        await verify_pcm_only(probe)
    finally:
        release.set()
        if route is not None:
            if not route.done():
                route.cancel()
            await asyncio.gather(route, return_exceptions=True)
        if audio_task is not None:
            audio_task.cancel()
            await asyncio.gather(audio_task, return_exceptions=True)
        if session.live:
            await lab.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
        peer.video_socket.close()
        peer.video_rtcp_socket.close()
    assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
    assert not lab.runtime.rtp_port_pool["used"]
