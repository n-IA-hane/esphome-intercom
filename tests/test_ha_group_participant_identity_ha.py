"""A ring-group winner adopts the same native document and SIP participants.

These are the former local-bridge invariants exercised through real HA
commands, document READY and the common participant transaction.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.bridge.connection import PreparedParticipantConnection
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, exchange_pcm, register_documents, until,
)
from .test_automation_originate_ha import lab as lab, assert_call_resources_released

pytestmark = pytest.mark.ha


def browser_participants(session, endpoint_id):
    return [leg for leg in session.legs.values()
        if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]


async def group_inputs(lab, user, *, winner_kind="ha", loser=True):
    phones = tuple(PhoneEndpoint(name, name, kind=EndpointKind.BROWSER,
        device_id="device-" + name, availability="available", capabilities=frozenset({"audio"}))
        for name in ("group-source", "group-target", "group-loser"))
    context = await register_documents(lab, phones, user,
        ("source-document", "winner-document", "loser-document"))
    target_id = phones[1].endpoint_id if winner_kind == "ha" else "bedroom0"
    group = RosterEntry("Participant group", ha_bridge=True, metadata={
        "group_type": "ring", "members": [target_id] + ([phones[2].endpoint_id] if loser else []),
        "overall_timeout": 5, "step_timeout": 5,
    })
    lab.roster.append(group)
    lab.runtime.directory.replace(lab.roster)
    return phones, group, target_id, context


async def close_calls(lab, tasks):
    for session in tuple(lab.calls.sessions.values()):
        await lab.calls.terminate_call_wait(session.call_id,
            intent=TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_cleanup"))
    await drain_tasks(tasks)


@pytest.mark.parametrize("winner_kind", ["ha", "sip"])
async def test_group_answer_preserves_original_participants_and_call(lab, hass_admin_user, winner_kind):
    phones, group, target_id, context = await group_inputs(lab, hass_admin_user, winner_kind=winner_kind)
    source, target, loser = phones
    lab.phones[0].auto_answer = False
    tasks = []
    try:
        session, caller_audio, command = await begin_call(lab, source, group.display_name,
            "source-document", context, tasks, receive_video=False)
        call_id, token = session.call_id, session.token
        caller, = browser_participants(session, source.endpoint_id)
        source_identity = caller.driver, caller.media, document_audio_port(caller), document_audio_port(caller).document
        await until(lambda: browser_participants(session, loser.endpoint_id), command=command)
        await command
        assert session.metadata["dialed_target"] == group.display_name
        assert lab.runtime.browser_phone_states[source.endpoint_id]["dialed_target"] == group.display_name
        if winner_kind == "ha":
            await until(lambda: browser_participants(session, target.endpoint_id))
            recipient, = browser_participants(session, target.endpoint_id)
            driver = recipient.driver
            callee_audio = await answer_call(lab, session, target, "winner-document", context, tasks,
                accept_video=False)
            assert browser_participants(session, target.endpoint_id) == [recipient]
            assert recipient.driver is driver and driver.current() and driver.answered
            relay = lab.calls.resource_for(call_id, "relay")
            assert relay.connected
            assert relay.left_media is document_audio_port(caller)
            assert relay.right_media is document_audio_port(recipient)
            assert document_audio_port(caller).attachment.current and document_audio_port(recipient).attachment.current
            await exchange_pcm(caller_audio.socket, callee_audio.socket, 49)
            await exchange_pcm(callee_audio.socket, caller_audio.socket, 82)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports, "Document-only audio needs no RTP loopback"
        else:
            await asyncio.wait_for(lab.phones[0].invited.wait(), 3)
            destination = next(leg for leg in session.legs.values()
                if leg.endpoint_id == target_id and leg.kind is not LegKind.BROWSER)
            driver = destination.driver
            lab.phones[0].answer()
            await until(lambda: session.state == "in_call")
            assert session.legs[destination.leg_id] is destination
            assert destination.driver is driver and driver.current() and driver.answered
            relay = lab.calls.resource_for(call_id, "relay")
            assert relay.connected and relay.left_media is document_audio_port(caller)
            assert relay.right_media is destination.media.audio
        assert lab.calls.get_session(call_id) is session and session.owns(token)
        assert browser_participants(session, source.endpoint_id) == [caller]
        assert (caller.driver, caller.media, document_audio_port(caller), document_audio_port(caller).document) == source_identity
        assert not browser_participants(session, loser.endpoint_id)
        assert set(session.endpoint_claims) == {source.endpoint_id, target_id}
        assert lab.runtime.browser_phone_states[source.endpoint_id]["call_id"] == call_id
        assert lab.runtime.browser_phone_states[source.endpoint_id]["state"] == "in_call"
        assert session.metadata["dialed_target"] == group.display_name
        assert lab.runtime.browser_phone_states[source.endpoint_id]["dialed_target"] == group.display_name
        assert lab.runtime.browser_phone_states[source.endpoint_id]["answered_by"] == (
            target.name if winner_kind == "ha" else lab.runtime.endpoints.require(target_id).name)
        assert all(not identity.startswith("browser-origin:") for identity in session.legs)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True, context=context)
        await until(lambda: not lab.calls.sessions)
        await drain_tasks(tasks)
        assert_call_resources_released(lab)
    finally:
        await close_calls(lab, tasks)


@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_group_adoption_failure_restores_claims_and_actual_participants(
    lab, monkeypatch, hass_admin_user, failure,
):
    phones, group, _target_id, context = await group_inputs(lab, hass_admin_user, loser=False)
    source, target, _loser = phones
    tasks, restored = [], []
    native_commit, native_flush = PreparedParticipantConnection.commit, MediaConnection.flush
    try:
        session, _caller_audio, command = await begin_call(lab, source, group.display_name,
            "source-document", context, tasks, receive_video=False)
        await until(lambda: browser_participants(session, target.endpoint_id), command=command)
        await command

        def fail_flush(connection):
            if failure == "after_flush":
                native_flush(connection)
            raise RuntimeError("injected group publication failure")

        def verify_rollback(prepared, **kwargs):
            if prepared.session is not session:
                return native_commit(prepared, **kwargs)
            caller, = browser_participants(session, source.endpoint_id)
            recipient, = browser_participants(session, target.endpoint_id)
            identities = tuple((leg, leg.driver, leg.media, document_audio_port(leg), leg.phase)
                for leg in (caller, recipient))
            before = (session.token, session.revision, session.committed_state,
                dict(session.endpoint_claims), session.controllers.document_grants,
                session.control, session.call_activities, session.event_context.sequence)
            attachments = tuple(document_audio_port(leg).attachment for leg in (caller, recipient))
            with monkeypatch.context() as fault:
                fault.setattr(MediaConnection, "flush", fail_flush)
                with pytest.raises(RuntimeError, match="injected group publication failure"):
                    native_commit(prepared, **kwargs)
            assert (session.token, session.revision, session.committed_state,
                dict(session.endpoint_claims), session.controllers.document_grants,
                session.control, session.call_activities, session.event_context.sequence) == before
            assert tuple((leg, leg.driver, leg.media, document_audio_port(leg), leg.phase)
                for leg in (caller, recipient)) == identities
            assert tuple(document_audio_port(leg).attachment for leg in (caller, recipient)) == attachments
            assert all(not document_audio_port(leg).closed and leg.driver.current() for leg in (caller, recipient))
            assert browser_participants(session, source.endpoint_id) == [caller]
            assert browser_participants(session, target.endpoint_id) == [recipient]
            assert source.endpoint_id in session.endpoint_claims and target.endpoint_id in session.endpoint_claims
            assert lab.runtime.endpoints.require(source.endpoint_id).active_call_id == session.call_id
            assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == session.call_id
            assert not prepared.committed and prepared.receipt is None and session.live
            restored.append(True)
            raise RuntimeError("injected group publication failure")

        monkeypatch.setattr(PreparedParticipantConnection, "commit", verify_rollback)
        with pytest.raises(ServiceValidationError):
            await answer_call(lab, session, target, "winner-document", context, tasks, accept_video=False)
        await until(lambda: not session.live)
        assert restored == [True]
        await until(lambda: not lab.calls.sessions)
        await drain_tasks(tasks)
        assert_call_resources_released(lab)
    finally:
        await close_calls(lab, tasks)
