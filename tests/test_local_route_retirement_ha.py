"""Local source retirement settles only after the common connection flush."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio

import pytest

from custom_components.voip_stack.local_softphone_runtime import (
    PendingLocalSource, async_setup_local_softphone_bridge,
    async_shutdown_local_softphone_bridge, start_local_softphone_call,
)
from custom_components.voip_stack.media_connections import (
    DirectBrowserConnection, acquire_local_endpoint,
)
from custom_components.voip_stack.local_call_media import LocalCallMedia
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.media_leg import MediaConnection
from custom_components.voip_stack.roster import RosterEntry

from .test_trunk_route_outcomes_ha import (
    initial_ha_account, lab as lab, route_outcome_runtime as route_outcome_runtime,
)
from .test_forwarded_local_redirect_ha import _add_group

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("route", ["application", "assist", "sip", "group"])
@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_local_route_flush_failure_preserves_exact_source_and_retry(
    lab, monkeypatch, route, failure,
):
    from custom_components.voip_stack.assist_runtime import AssistConversation

    first = await initial_ha_account(lab, "source-a")
    second = await initial_ha_account(lab, "source-b")
    bridge = async_setup_local_softphone_bridge(lab.hass)
    call = start_local_softphone_call(lab.hass, first.endpoint_id, second.endpoint_id,
        caller_owner_id="owner-a")
    caller = bridge.acquire_media(call.call_id, first.endpoint_id, "owner-a")
    recipient = bridge.answer(call.call_id, second.endpoint_id, "owner-b").media_lease
    original_call = bridge.connection_for(call.call_id)
    original_leases = (original_call.caller_media.lease, original_call.callee_media.lease)
    session = lab.calls.get_session(call.call_id)
    staged = PendingLocalSource(lab.hass, bridge.get_call(call.call_id), "127.0.0.1",
        lab.runtime.transport_config["sip_port"], retained_endpoint_id=first.endpoint_id)
    await acquire_local_endpoint(staged)
    # The route engine receives an explicitly selected retained participant,
    # as for parking/consultation. Its exact source remains live until commit.
    lab.calls.own_resource(call.call_id, f"browser_source:{call.call_id}", staged, None)
    lab.calls.set_pending_invite(call.call_id, staged.invite)
    owners = tuple(lab.calls.get_leg_media(call.call_id, f"{kind}:{first.endpoint_id}")
        for kind in ("local", "browser"))
    fixed = tuple((owner, owner.audio, owner.audio.encoder, owner.audio.receiver,
        owner.audio.sender, owner.audio.stream.rtp_socket, owner.audio.stream.rtcp_socket,
        owner.audio.stream.lease) for owner in owners)
    initial_ports = set(lab.runtime.rtp_port_pool["used"])

    async def consume(_conversation):
        await asyncio.Event().wait()

    monkeypatch.setattr(AssistConversation, "_pipeline_loop", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", extension="403",
        metadata={"virtual_endpoint": "assist_pipeline"}))
    if route == "group":
        _add_group(lab, ["bedroom0"])
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr("custom_components.voip_stack.call_forwarder._roster_from_peers",
        lambda *_args: lab.roster)
    target = {"application": "Wakeup-Caller", "assist": "Assistant",
        "sip": "bedroom0", "group": "Redirect team"}[route]
    application = None
    if route == "application":
        route_task = await lab.calls.forward_call(call_id=call.call_id,
            destination=target, on_failure="resume")
        result = await route_task
        assert result.status in {"ringing", "connected"}
        application = lab.calls.resource_for(call.call_id, "automation")
        assert application is not None and application.media is None
    original_state = session.owner, session.state, dict(session.endpoint_claims)
    original_media = lab.calls.resource_for(call.call_id, "softphone_media")
    original_relay = lab.calls.resource_for(call.call_id, "relay")
    payload = b"\x3c\x00" * 480
    bridge.send_audio(call.call_id, first.endpoint_id, caller.token, payload)
    original_flush = MediaConnection.flush
    seen = []

    def fail_flush(connection):
        expected = LocalCallMedia if route in {"application", "assist"} else DirectBrowserConnection
        if not any(isinstance(item.owner, expected) for item in connection.attachments):
            return original_flush(connection)
        seen.append(True)
        assert bridge.get_call(call.call_id) is None
        assert not original_call.closed.is_set()
        assert not original_call.caller_media.lease.released.is_set()
        assert not original_call.callee_media.lease.released.is_set()
        if failure == "after_flush":
            original_flush(connection)
        raise RuntimeError("injected local route flush failure")

    async def attempt():
        if application is not None:
            await application.answer()
            return None
        task = await lab.calls.forward_call(call_id=call.call_id,
            destination=target, on_failure="resume")
        return await task

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(MediaConnection, "flush", fail_flush)
            if application is not None:
                with pytest.raises(RuntimeError, match="injected local route flush failure"):
                    await attempt()
            else:
                result = await attempt()
                assert result.status == "failed_resumed", result
                assert result.reason is TerminalReason.PROTOCOL_ERROR, result
                assert result.detail == "injected local route flush failure", result
        assert seen == [True]
        assert bridge.connection_for(call.call_id) is original_call
        assert not original_call.closed.is_set()
        assert lab.calls.get_session(call.call_id) is session and session.live
        assert (session.owner, session.state, dict(session.endpoint_claims)) == original_state
        assert lab.calls.resource_for(call.call_id, "softphone_media") is original_media
        assert lab.calls.resource_for(call.call_id, "relay") is original_relay
        assert tuple((owner, owner.audio, owner.audio.encoder, owner.audio.receiver,
            owner.audio.sender, owner.audio.stream.rtp_socket, owner.audio.stream.rtcp_socket,
            owner.audio.stream.lease) for owner in owners) == fixed
        assert all(rtp.fileno() >= 0 and rtcp.fileno() >= 0 and not lease.released
            for _, _, _, _, _, rtp, rtcp, lease in fixed)
        assert set(lab.runtime.rtp_port_pool["used"]) == initial_ports
        assert bridge.validate_media_lease(call.call_id, first.endpoint_id, caller.token)
        assert bridge.validate_media_lease(call.call_id, second.endpoint_id, recipient.token)
        assert bridge.receive_audio_nowait(call.call_id, second.endpoint_id, recipient.token) == payload
        response = b"\x65\x00" * 480
        bridge.send_audio(call.call_id, second.endpoint_id, recipient.token, response)
        assert bridge.receive_audio_nowait(call.call_id, first.endpoint_id, caller.token) == response
        result = await attempt()
        if result is not None:
            assert result.status == "connected", result
        assert session.live and session.state == "in_call"
        assert bridge.get_call(call.call_id) is None and original_call.closed.is_set()
        assert all(lease.released.is_set() for lease in original_leases)
        assert original_call.caller_media.lease is None
        assert original_call.callee_media.lease is None
    finally:
        await lab.calls.terminate_call_wait(call.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        async_shutdown_local_softphone_bridge(lab.hass)
