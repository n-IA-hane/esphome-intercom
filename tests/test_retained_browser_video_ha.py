"""An accepted SIP destination never waits for optional document video."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.drivers.ws.frame_sip_video import FrameSipVideoConnection
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.bridge.participation import select_participant
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.configuration.store import config_entry

from .browser_pcm_probe import verify_pcm_only
from .retained_video_peer import VideoPeer
from . import test_browser_phone_policy_ha as browser_policy_inputs
from .test_browser_phone_policy_ha import lab as lab
from .test_local_source_runtime import document_call
from .test_owned_video_hold_sequence_ha import BrowserBoundary
from .test_video_originate_unknown_ha import set_configured_video_policy

pytestmark = pytest.mark.ha
native_lab = browser_policy_inputs.browser_lab


@pytest.mark.parametrize("completion", ["success", "failure", "publication", "successor", "retired_pending"])
async def test_retained_browser_audio_commits_while_video_preparation_waits(native_lab, monkeypatch, completion):
    lab = native_lab
    config = {CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True}
    lab.runtime.transport_config.update(config)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data=entry.data | config)
    for name in ("browser", "kitchen"):
        lab.runtime.endpoints.update(name, capabilities=frozenset({"audio", "dtmf", "video"}))
    set_configured_video_policy(lab, "bedroom0", True)
    peer = VideoPeer(lab.phones[0], "JPEG")
    monkeypatch.setattr(peer.phone, "answer", peer.answer)
    boundary = BrowserBoundary()
    session, source, document, _recipient = await document_call(lab,
        answered=True, send=True, receive=True, caller_boundary=boundary)
    participant, source_port = source.leg, source.audio_leg
    assert source.media_capabilities.video_send and source.media_capabilities.video_receive
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    entered, release = asyncio.Event(), asyncio.Event()
    original_prepare = FrameSipVideoConnection.prepare
    preparations = []

    async def delayed(video):
        preparations.append(video)
        assert peer.phone.answered.is_set()
        entered.set()
        await release.wait()
        if completion == "failure":
            raise RuntimeError("injected optional video worker failure")
        return await original_prepare(video)

    monkeypatch.setattr(FrameSipVideoConnection, "prepare", delayed)
    route = None
    try:
        route = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination="bedroom0", control_endpoint_id="kitchen", on_failure="resume")
        await asyncio.wait_for(entered.wait(), 3)
        assert peer.phone.answered.is_set(), "The independent destination accepted the INVITE"
        result = await asyncio.wait_for(asyncio.shield(route), .5)
        assert result.status == "connected" and not release.is_set()
        connection = lab.calls.resource_for(session.call_id, "relay")
        assert connection.connected and connection.video_attachment is None
        assert find_document_participant(session, "browser") is participant
        remote = select_participant(session, peer_of=participant.leg_id)
        client, audio_leg = remote.driver.client, remote.media.audio
        assert {connection.left_media, connection.right_media} == {source_port, audio_leg}
        probe = SimpleNamespace(lab=lab, client=client, boundary=boundary, peer=peer, media_sequence=1)
        await verify_pcm_only(probe)
        assert not release.is_set(), "Duplex PCM flows while optional video remains pending"
        accepted = client.dialog
        audio_identity = audio_leg, audio_leg.stream, audio_leg.stream.rtp_socket, audio_leg.stream.lease
        upgrade = connection.video_upgrade.task
        assert upgrade is not None and not upgrade.done()
        successor = None
        if completion in {"successor", "retired_pending"}:
            prepared = await prepare_participant_connection(session, source.leg.driver, remote.driver)
            prepared.commit(connected_party=session.callee, route_kind=session.route_kind)
            successor = prepared.relay
            replacement_tokens = tuple(successor._connection.attachments)
        elif completion == "publication":
            original_flush = MediaConnection.flush

            def fail_video_publication(prepared):
                original_flush(prepared)
                if any(isinstance(item.owner, FrameSipVideoConnection) for item in prepared.attachments):
                    raise RuntimeError("injected optional video publication failure")

            monkeypatch.setattr(MediaConnection, "flush", fail_video_publication)
        if completion == "retired_pending":
            await asyncio.wait_for(connection.stop(), .5)
            assert upgrade.done() and not release.is_set()
        else:
            release.set()
            await asyncio.wait_for(asyncio.shield(upgrade), 2)
        if successor is not None:
            await connection.stop()
            assert lab.calls.resource_for(session.call_id, "relay") is successor
            assert successor.connected and tuple(successor._connection.attachments) == replacement_tokens
            assert all(item.current for item in replacement_tokens)
            assert successor.video_attachment is None
        elif completion == "success":
            assert connection.connected and connection.video_attachment is preparations[0]
            assert connection.video_attachment.connected
        else:
            assert connection.connected and connection.video_attachment is None
            descriptor = browser_media_descriptor(lab.calls, session.call_id, "browser", document_id="browser-owner")
            assert descriptor["video_failure_reason"] == "document_video_unavailable"
        assert client.dialog is accepted, "Optional local video cannot roll back accepted SDP"
        assert (audio_leg, audio_leg.stream, audio_leg.stream.rtp_socket, audio_leg.stream.lease) == audio_identity
        assert find_document_participant(session, "browser") is participant and document_audio_port(participant) is source_port
        assert source_port is document.media.frame_audio and not source_port.closed
        await verify_pcm_only(probe)
    finally:
        release.set()
        if route is not None:
            if not route.done():
                route.cancel()
            await asyncio.gather(route, return_exceptions=True)
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
        peer.video_socket.close()
        peer.video_rtcp_socket.close()
    assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
