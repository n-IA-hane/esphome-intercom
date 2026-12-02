"""A ring-group winner adopts the same actual browser participants."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio

import pytest

from custom_components.voip_stack.endpoint_session import LegKind, LegPhase
from custom_components.voip_stack.local_softphone_runtime import (
    async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge,
)
from custom_components.voip_stack.roster import RosterEntry
from .test_automation_originate_ha import assert_call_resources_released
from .test_trunk_route_outcomes_ha import (
    initial_ha_account, lab as lab, route_outcome_runtime as route_outcome_runtime,
)

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


def browser_participants(session, endpoint_id):
    return [leg for leg in session.legs.values()
        if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]


@pytest.mark.parametrize("winner_kind", ["ha", "sip"])
async def test_group_answer_preserves_original_participants_and_call(lab, winner_kind):
    source = await initial_ha_account(lab, "group-source")
    target = await initial_ha_account(lab, "group-target")
    loser = await initial_ha_account(lab, "group-loser")
    target_id = target.endpoint_id if winner_kind == "ha" else "bedroom0"
    group = RosterEntry("Participant group", ha_bridge=True, metadata={
        "group_type": "ring", "members": [target_id, loser.endpoint_id],
        "overall_timeout": 5, "step_timeout": 5,
    })
    lab.roster.append(group)
    lab.runtime.directory.replace(lab.roster)
    bridge = async_setup_local_softphone_bridge(lab.hass)
    lab.phones[0].auto_answer = False
    session = await lab.calls.start_ring_group_from_ha(group, endpoint_id=source.endpoint_id,
        media_client_id="source-document")
    call_id = session.call_id
    token = session.token
    caller, = browser_participants(session, source.endpoint_id)
    try:
        await until(lambda: browser_participants(session, loser.endpoint_id))
        assert session.metadata["dialed_target"] == group.display_name
        assert lab.runtime.softphones[source.endpoint_id]["dialed_target"] == group.display_name
        if winner_kind == "ha":
            await until(lambda: browser_participants(session, target.endpoint_id))
            recipient, = browser_participants(session, target.endpoint_id)
            await lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": target.device_id, "call_id": call_id,
                "media_client_id": "winner-document",
            }, blocking=True)
            await until(lambda: bridge.get_call(call_id) is not None
                and bridge.get_call(call_id).callee_state.value == "in_call")
            connection = bridge.connection_for(call_id)
            assert connection.caller_leg is caller and connection.callee_leg is recipient
            assert browser_participants(session, target.endpoint_id) == [recipient]
            first = bridge.acquire_media(call_id, source.endpoint_id, "source-document")
            second = bridge.acquire_media(call_id, target.endpoint_id, "winner-document")
            forward, backward = b"\x31\x00" * 480, b"\x52\x00" * 480
            bridge.send_audio(call_id, source.endpoint_id, first.token, forward)
            assert await asyncio.wait_for(bridge.receive_audio(call_id, target.endpoint_id, second.token), 1) == forward
            bridge.send_audio(call_id, target.endpoint_id, second.token, backward)
            assert await asyncio.wait_for(bridge.receive_audio(call_id, source.endpoint_id, first.token), 1) == backward
            assert not lab.runtime.rtp_port_pool.get("used"), "A browser-only winner needs no RTP loopback"
        else:
            await asyncio.wait_for(lab.phones[0].invited.wait(), 3)
            destination = next(leg for leg in session.legs.values()
                if leg.endpoint_id == target_id and leg.kind is not LegKind.BROWSER)
            lab.phones[0].answer()
            await until(lambda: session.state == "in_call")
            assert session.legs[destination.leg_id] is destination
            relay = lab.calls.resource_for(call_id, "relay")
            assert relay.audio_leg is destination.media.audio
            assert lab.calls.resource_for(call_id, "softphone_media")["endpoint_id"] == source.endpoint_id
        assert lab.calls.get_session(call_id) is session and session.owns(token)
        assert browser_participants(session, source.endpoint_id) == [caller]
        assert not browser_participants(session, loser.endpoint_id)
        assert set(session.endpoint_claims) == {source.endpoint_id, target_id}
        assert lab.runtime.softphones[source.endpoint_id]["call_id"] == call_id
        assert lab.runtime.softphones[source.endpoint_id]["state"] == "in_call"
        assert session.metadata["dialed_target"] == group.display_name
        assert lab.runtime.softphones[source.endpoint_id]["dialed_target"] == group.display_name
        assert lab.runtime.softphones[source.endpoint_id]["answered_by"] == (
            target.name if winner_kind == "ha" else lab.runtime.endpoints.require(target_id).name)
        assert all(not identity.startswith("browser-origin:") for identity in session.legs)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True)
        await asyncio.wait_for(session.terminated.wait(), 4)
        assert_call_resources_released(lab)
    finally:
        if session.live:
            await lab.calls.terminate_call_wait(call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        async_shutdown_local_softphone_bridge(lab.hass)


@pytest.mark.parametrize("failure", ["before_claims", "after_claims"])
async def test_group_adoption_failure_restores_claims_and_actual_participants(lab, monkeypatch, failure):
    from custom_components.voip_stack import local_softphone_runtime

    source = await initial_ha_account(lab, "group-source")
    target = await initial_ha_account(lab, "group-target")
    group = RosterEntry("Participant group", ha_bridge=True, metadata={
        "group_type": "ring", "members": [target.endpoint_id],
        "overall_timeout": 5, "step_timeout": 5,
    })
    bridge = async_setup_local_softphone_bridge(lab.hass)
    session = await lab.calls.start_ring_group_from_ha(group, endpoint_id=source.endpoint_id,
        media_client_id="source-document")
    call_id = session.call_id
    native_start = local_softphone_runtime.start_local_softphone_call
    native_release = lab.calls.release_endpoint_claim
    restored = []

    def failing_release(identity, endpoint_id, **kwargs):
        if not kwargs.get("retain_browser_participant"):
            return native_release(identity, endpoint_id, **kwargs)
        if failure == "before_claims":
            raise RuntimeError("injected group claim adoption failure")
        result = native_release(identity, endpoint_id, **kwargs)
        if endpoint_id == target.endpoint_id:
            raise RuntimeError("injected group claim adoption failure")
        return result

    def check_rollback(*args, **kwargs):
        caller, = browser_participants(session, source.endpoint_id)
        recipient, = browser_participants(session, target.endpoint_id)
        before = (session.token, session.revision, session.committed_state,
            dict(session.metadata), dict(session.endpoint_claims),
            caller.phase, caller.state, recipient.phase, recipient.state)
        with monkeypatch.context() as fault:
            fault.setattr(lab.calls, "release_endpoint_claim", failing_release)
            with pytest.raises(RuntimeError, match="injected group claim adoption failure"):
                native_start(*args, **kwargs)
        assert (session.token, session.revision, session.committed_state,
            dict(session.metadata), dict(session.endpoint_claims),
            caller.phase, caller.state, recipient.phase, recipient.state) == before
        assert browser_participants(session, source.endpoint_id) == [caller]
        assert browser_participants(session, target.endpoint_id) == [recipient]
        assert source.endpoint_id in session.endpoint_claims and target.endpoint_id in session.endpoint_claims
        assert lab.runtime.endpoints.require(source.endpoint_id).active_call_id == call_id
        assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == call_id
        assert caller.frame_transport is None and recipient.frame_transport is None
        assert bridge.connection_for(call_id) is None and session.live
        restored.append(True)
        raise RuntimeError("injected group claim adoption failure")

    monkeypatch.setattr(local_softphone_runtime, "start_local_softphone_call", check_rollback)
    try:
        await until(lambda: browser_participants(session, target.endpoint_id))
        await lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": target.device_id, "call_id": call_id, "media_client_id": "winner-document",
        }, blocking=True)
        await asyncio.wait_for(session.terminated.wait(), 4)
        assert restored == [True]
        assert_call_resources_released(lab)
    finally:
        if session.live:
            await lab.calls.terminate_call_wait(call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        async_shutdown_local_softphone_bridge(lab.hass)
