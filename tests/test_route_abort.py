"""Behavioral tests for the shared pre-commit route rollback boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .test_inbound_softphone_routing import _invite, routing as routing

pytestmark = pytest.mark.ha


@pytest.fixture
def abort_env(hass, routing, monkeypatch):
    from custom_components.voip_stack import route_abort

    runtime, _events = routing
    terminate_actual = route_abort.EndpointTerminationHandler(hass).terminate
    terminate = AsyncMock(wraps=terminate_actual)
    cleanup = AsyncMock()
    route_taken = Mock(wraps=route_abort.take_pending_route)
    released = Mock(wraps=route_abort.release_media_reservation)
    monkeypatch.setattr(route_abort, "take_pending_route", route_taken)
    monkeypatch.setattr(route_abort, "release_media_reservation", released)
    monkeypatch.setattr(route_abort, "async_cleanup_outbound_attempts", cleanup)
    monkeypatch.setattr(route_abort, "EndpointTerminationHandler",
        lambda _hass: SimpleNamespace(terminate=terminate))
    return SimpleNamespace(module=route_abort, hass=hass, registry=runtime.sip,
        terminate=terminate, terminate_actual=terminate_actual, cleanup=cleanup,
        route_taken=route_taken, released=released)


def admitted_call(env, *, answered=True):
    registry = env.registry
    session = registry.upsert("call-1", owner="ha_softphone", state="ringing", callee="Casa")
    control = session.control
    registry.transition(session.call_id, owner="router", state="connecting")
    invite = _invite()
    registry.set_pending_invite(session.call_id, invite)
    registry.set_pending_route(session.call_id, {"invite": invite})
    media = {"final_response_sent": answered}
    registry.attach_media(session.call_id, media, provisional=True)
    return session, control, invite, media


async def test_resume_preserves_invite_and_media(abort_env):
    env = abort_env
    route_abort = env.module
    session, control, invite, media = admitted_call(env)
    publish = Mock()
    resumed = await route_abort.async_abort_route(
        route_abort.RouteAbortContext(env.hass, env.registry, session.call_id,
            consume_source=True, resume_callee="Casa", resume_route_kind="direct",
            transition_resume=True, resume_control=control, route_control=session.control,
            publish_resume=publish),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, "resume", detail="failed"),
    )
    assert resumed
    assert session.control is control and session.owner == "ha_softphone"
    assert session.live and session.state == "ringing"
    assert env.registry.resource_for(session.call_id, "preanswered") is media
    assert env.registry.artifact_for(session.call_id, "pending_invite") is invite
    assert env.registry.artifact_for(session.call_id, "pending_route") is None
    publish.assert_called_once_with()
    env.route_taken.assert_called_once()
    env.terminate.assert_not_awaited()
    env.released.assert_not_called()
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("action,answered,disposition,status", [
    ("terminate", False, "final_response", 480),
    ("busy", True, "bye", 486),
])
async def test_terminal_abort_consumes_source_once(abort_env, action, answered, disposition, status):
    env = abort_env
    route_abort = env.module
    session, _control, _invite, media = admitted_call(env, answered=answered)
    await route_abort.async_abort_route(
        route_abort.RouteAbortContext(env.hass, env.registry, session.call_id,
            consume_source=True, resume_callee="Casa", resume_route_kind="direct"),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, action, detail="failed"),
    )
    assert session.terminated.is_set()
    assert env.registry.artifact_for(session.call_id, "pending_invite") is None
    assert env.registry.resource_for(session.call_id, "preanswered") is None
    env.released.assert_called_once_with(media)
    intent = env.terminate.await_args.args[1]
    assert intent == session.termination_intent
    assert intent.sip_disposition.value == disposition and intent.response_status == status
    assert intent.reason is route_abort.TerminalReason.PROTOCOL_ERROR and intent.detail == "failed"
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_terminal_abort_drains_attempts_before_publishing_even_when_cancelled(abort_env, cancelled):
    from custom_components.voip_stack.session_cleanup import async_wait_for_cleanup

    env = abort_env
    route_abort = env.module
    session, *_ = admitted_call(env)
    started, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close_attempts(*args):
        started.set()
        try:
            await async_wait_for_cleanup(asyncio.create_task(release.wait()))
        finally:
            drained.set()

    async def publish(*args, **kwargs):
        assert drained.is_set()
        return await env.terminate_actual(*args, **kwargs)

    env.cleanup.side_effect = close_attempts
    env.terminate.side_effect = publish
    task = asyncio.create_task(route_abort.async_abort_route(
        route_abort.RouteAbortContext(env.hass, env.registry, session.call_id),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, detail="failed"),
    ))
    await asyncio.wait_for(started.wait(), 1)
    try:
        env.terminate.assert_not_awaited()
        assert session.live
        if cancelled:
            task.cancel()
    finally:
        release.set()
    result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
    assert isinstance(result, asyncio.CancelledError) if cancelled else result is False
    env.terminate.assert_awaited_once()
    assert session.terminated.is_set()


async def test_closed_trunk_cannot_resume(abort_env):
    from custom_components.voip_stack.endpoint_session import SipTerminationDisposition

    env = abort_env
    route_abort = env.module
    session, *_ = admitted_call(env)
    session.artifacts.trunk_closed = True
    await route_abort.async_abort_route(
        route_abort.RouteAbortContext(env.hass, env.registry, session.call_id,
            consume_source=True, resume_callee="Casa", resume_route_kind="direct"),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, "resume", detail="closed"),
    )
    assert env.terminate.await_args.args[1].sip_disposition is SipTerminationDisposition.BYE
    assert session.terminated.is_set()


@pytest.mark.parametrize("action", ["resume", "cleanup"])
async def test_route_abort_retains_the_original_local_source(abort_env, monkeypatch, action):
    from custom_components.voip_stack.local_softphone_runtime import (
        async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge, start_local_softphone_call,
    )

    env = abort_env
    route_abort = env.module
    bridge = async_setup_local_softphone_bridge(env.hass)
    call = start_local_softphone_call(env.hass, "default", "browser", call_id="call-1",
        caller_owner_id="caller-document")
    session = env.registry.get_session(call.call_id)
    connection = bridge.connection_for(session.call_id)
    control = session.control
    env.registry.transition(session.call_id, owner="router", state="connecting")
    resume = Mock()
    hangup = Mock(wraps=bridge.hangup)
    monkeypatch.setattr(bridge, "hangup", hangup)
    try:
        result = await route_abort.async_abort_route(
            route_abort.RouteAbortContext(env.hass, env.registry, session.call_id,
                transition_resume=True, resume_owner="local_bridge", resume_control=control,
                route_control=session.control, publish_resume=resume,
                retained_frame_connection=connection),
            route_abort.RouteAbortIntent(route_abort.TerminalReason.BUSY, action),
        )
        assert result is (action == "resume")
        assert session.owner == ("local_bridge" if action == "resume" else "router")
        assert session.state == ("ringing" if action == "resume" else "connecting")
        assert session.live and bridge.connection_for(session.call_id) is connection
        assert not connection.closed.is_set()
        assert env.registry.resource_for(session.call_id, "browser_connection") is connection
        assert (session.control is control) is (action == "resume")
        hangup.assert_not_called()
        env.terminate.assert_not_awaited()
        assert resume.call_count == (1 if action == "resume" else 0)
    finally:
        async_shutdown_local_softphone_bridge(env.hass)


async def replace_abort_owner(env, session, replacement):
    from custom_components.voip_stack.call_control import CallControl
    from custom_components.voip_stack.endpoint_session import SessionHandoff, TerminationIntent

    if replacement == "generation":
        await env.terminate_actual(session.call_id,
            TerminationIntent(env.module.TerminalReason.LOCAL_HANGUP), generation=session.generation)
        successor = env.registry.upsert(session.call_id, owner="router", state="connecting")
        assert successor.generation != session.generation
    elif replacement in {"route", "consumed_route"}:
        # This is the real admission and offer-publication path, not a
        # replacement CallControl manufactured by the test. A router forwarding
        # to another group keeps its control while installing a new route.
        from custom_components.voip_stack.call_forwarder import _ForwardAdmission
        from custom_components.voip_stack.forward_group import ForwardGroup
        from custom_components.voip_stack.forward_operation import ForwardOperation
        from custom_components.voip_stack.forward_plan import ForwardSource
        from custom_components.voip_stack.roster import RosterEntry
        from custom_components.voip_stack.router import RouteAction, RouteDecision

        successor = session
        control = session.control
        invite = _invite()
        source = ForwardSource(session.call_id, invite, None, None, None, True,
            session=session, control=control)
        entry = RosterEntry("successor-group", name="Successor group")
        plan = SimpleNamespace(destination=entry.name, account=None,
            decision=RouteDecision(RouteAction.GROUP, entry=entry))
        runtime = SimpleNamespace(hass=env.hass)
        admission = _ForwardAdmission(runtime,
            SimpleNamespace(call_id=session.call_id, destination=entry.name), env.registry)
        admission.claim_source(source, plan, session, False)
        assert session.control is control, "Routing admission unexpectedly changed the control"
        operation = ForwardOperation(runtime, env.registry, source, plan, session.artifacts,
            env.module.RouteAbortContext(env.hass, env.registry, session.call_id))
        group = ForwardGroup(operation)
        group.publish_offers()
        route = env.registry.artifact_for(session.call_id, "pending_route")
        if replacement == "consumed_route":
            # commit_sip consumes the decision before it awaits the common
            # media/answer cutover. The routing operation still owns the call.
            assert env.registry.take_pending_route(session.call_id) is route
            route = None
        media = {"final_response_sent": True, "successor": True}
        env.registry.set_pending_invite(successor.call_id, invite)
        env.registry.take_media(successor.call_id, provisional=True)
        env.registry.attach_media(successor.call_id, media, provisional=True)
        return successor, control, invite, media, route
    else:
        successor = session
        with SessionHandoff(env.registry, successor):
            successor.restore_control(CallControl(successor, successor.owner))
    invite = _invite()
    media = {"final_response_sent": True, "successor": True}
    route = {"invite": invite, "successor": True}
    env.registry.set_pending_invite(successor.call_id, invite)
    env.registry.set_pending_route(successor.call_id, route)
    env.registry.take_media(successor.call_id, provisional=True)
    env.registry.attach_media(successor.call_id, media, provisional=True)
    return successor, successor.control, invite, media, route


@pytest.mark.parametrize("replacement", ["generation", "control", "route"])
@pytest.mark.parametrize("action", ["terminate", "resume", "cleanup"])
async def test_old_abort_cannot_mutate_an_already_installed_successor(abort_env, replacement, action):
    env = abort_env
    session, *_ = admitted_call(env)
    settle, resume = Mock(), Mock()
    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id,
        consume_source=True, settle=settle, route_control=session.control,
        publish_resume=resume)
    successor, control, invite, media, route = await replace_abort_owner(env, session, replacement)

    assert await env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR, action)) is False

    assert env.registry.get_session(successor.call_id) is successor and successor.live
    assert successor.control is control and successor.state == "connecting"
    assert env.registry.artifact_for(successor.call_id, "pending_route") is route
    assert env.registry.artifact_for(successor.call_id, "pending_invite") is invite
    assert env.registry.resource_for(successor.call_id, "preanswered") is media
    settle.assert_not_called()
    resume.assert_not_called()
    env.route_taken.assert_not_called()
    env.released.assert_not_called()
    env.terminate.assert_not_awaited()
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("replacement", ["generation", "control", "route", "consumed_route"])
async def test_old_abort_cannot_terminate_successor_after_attempt_drain(abort_env, replacement):
    env = abort_env
    session, *_ = admitted_call(env)
    entered, release = asyncio.Event(), asyncio.Event()

    async def close_attempts(*args):
        entered.set()
        await release.wait()

    env.cleanup.side_effect = close_attempts
    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id,
        consume_source=True, route_control=session.control)
    task = asyncio.create_task(env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR)))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        successor, control, invite, media, route = await replace_abort_owner(env, session, replacement)
        release.set()
        assert await asyncio.wait_for(task, 1) is False

        assert env.registry.get_session(successor.call_id) is successor and successor.live
        assert successor.control is control and successor.state == "connecting"
        assert env.registry.artifact_for(successor.call_id, "pending_route") is route
        assert env.registry.artifact_for(successor.call_id, "pending_invite") is invite
        assert env.registry.resource_for(successor.call_id, "preanswered") is media
        env.terminate.assert_not_awaited()
        env.cleanup.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_rejected_forward_admission_keeps_current_route_lease(abort_env, monkeypatch):
    from homeassistant.exceptions import ServiceValidationError

    env = abort_env
    session, *_ = admitted_call(env)
    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id)
    token, route = session.artifacts.route_token, session.artifacts.pending_route
    # Fail the actual registry transition at the admission's commit boundary.
    # A rejected source claim must not revoke the operation that still owns it.
    monkeypatch.setattr(env.registry, "transition", Mock(return_value=None))
    with pytest.raises(ServiceValidationError):
        await replace_abort_owner(env, session, "route")
    assert session.artifacts.route_token is token
    assert session.artifacts.pending_route is route
    assert context.current()


async def test_child_decision_window_does_not_revoke_route_abort(abort_env):
    env = abort_env
    session, _control, invite, media = admitted_call(env)
    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id,
        consume_source=True, publish_resume=Mock(return_value=True))
    token = session.artifacts.route_token
    env.registry.take_pending_route(session.call_id)
    child = {"future": asyncio.get_running_loop().create_future(), "invite": invite}
    env.registry.set_pending_route(session.call_id, child)
    assert env.registry.take_pending_route(session.call_id) is child
    assert session.artifacts.route_token is token and context.current()

    assert await env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR, "resume")) is True
    assert session.live
    assert env.registry.artifact_for(session.call_id, "pending_invite") is invite
    assert env.registry.resource_for(session.call_id, "preanswered") is media
    env.terminate.assert_not_awaited()


@pytest.mark.parametrize("replacement", ["generation", "control"])
async def test_failed_resume_cannot_consume_successor_after_its_await(abort_env, replacement):
    env = abort_env
    session, previous_control, *_ = admitted_call(env)
    entered, release = asyncio.Event(), asyncio.Event()

    async def resume():
        entered.set()
        await release.wait()
        return False

    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id,
        consume_source=True, transition_resume=True, resume_control=previous_control,
        route_control=session.control, publish_resume=resume)
    task = asyncio.create_task(env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR, "resume")))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        successor, control, invite, media, route = await replace_abort_owner(env, session, replacement)
        release.set()
        assert await asyncio.wait_for(task, 1) is False

        assert env.registry.get_session(successor.call_id) is successor and successor.live
        assert successor.control is control
        assert env.registry.artifact_for(successor.call_id, "pending_route") is route
        assert env.registry.artifact_for(successor.call_id, "pending_invite") is invite
        assert env.registry.resource_for(successor.call_id, "preanswered") is media
        env.released.assert_not_called()
        env.terminate.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_obsolete_abort_drains_only_unadopted_physical_attempts(abort_env, monkeypatch, socket_enabled):
    from custom_components.voip_stack.call_control import CallControl
    from custom_components.voip_stack.endpoint_session import SessionHandoff
    from custom_components.voip_stack.media_ports import RtpPortReservation
    from custom_components.voip_stack.outbound_attempts import OutboundLeg, async_cleanup_outbound_attempts
    from custom_components.voip_stack.runtime_data import require_runtime_data
    from custom_components.voip_stack.sip_client import SipCallClient

    env = abort_env
    runtime = require_runtime_data(env.hass)
    runtime.transport_config["rtp_port"] = 24000
    session, *_ = admitted_call(env)
    attempts, sockets = [], []
    for index in range(2):
        ports = RtpPortReservation.allocate(env.hass)
        ports.bind_audio_sockets()
        sockets.append(ports.audio_socket(ports.ports[0]))
        client = SipCallClient(local_ip="127.0.0.1", local_name="Candidate", local_sip_port=0,
            local_rtp_port=ports.ports[0], call_id=f"candidate-{index}")
        attempts.append(OutboundLeg(f"candidate-{index}", None, client, ports))
    retained, detached = attempts
    env.registry.attach_sip_client(session.call_id, retained.client.dialog_ids.call_id,
        retained.client, state="calling", endpoint_id="esp")
    leg = env.registry.client_leg_for(retained.client, call_id=session.call_id)
    context = env.module.RouteAbortContext(env.hass, env.registry, session.call_id,
        attempts=attempts, route_control=session.control)
    with SessionHandoff(env.registry, session):
        session.restore_control(CallControl(session, session.owner))
    control = session.control
    retained_fd = sockets[0].fileno()
    monkeypatch.setattr(env.module, "async_cleanup_outbound_attempts", async_cleanup_outbound_attempts)
    try:
        assert await env.module.async_abort_route(context,
            env.module.RouteAbortIntent(env.module.TerminalReason.CANCELLED, "cleanup")) is False

        assert session.live and session.control is control
        assert env.registry.client_leg_for(retained.client, call_id=session.call_id) is leg
        assert not retained.ports.released and sockets[0].fileno() == retained_fd
        assert detached.ports.released and sockets[1].fileno() == -1
        env.terminate.assert_not_awaited()
    finally:
        await asyncio.gather(*(attempt.client.close() for attempt in attempts))
        for attempt in attempts:
            attempt.ports.release()


async def test_abort_of_absorbed_consultation_cannot_follow_its_moved_signaling_identity(abort_env):
    from custom_components.voip_stack.endpoint_session import SessionHandoff

    env = abort_env
    consultation, *_ = admitted_call(env)
    moved = env.registry.add_leg(consultation.call_id, consultation.call_id,
        role="callee", endpoint_id="esp", state="in_call")
    context = env.module.RouteAbortContext(env.hass, env.registry, consultation.call_id,
        consume_source=True)
    consultation_route = consultation.artifacts.pending_route
    retained = env.registry.upsert("retained", owner="bridge", state="in_call")
    route = {"invite": _invite(), "retained": True}
    env.registry.set_pending_route(retained.call_id, route)
    with SessionHandoff(env.registry, retained, consultation):
        retained.absorb_consultation(consultation)
        assert env.registry.remove_leg(consultation.call_id, moved.leg_id) is moved
        retained.add_leg(moved)
        env.registry.leg_index[moved.leg_id] = retained.call_id

    assert await env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR)) is False

    assert retained.live and env.registry.get_session(retained.call_id) is retained
    assert retained.legs[moved.leg_id] is moved
    assert env.registry.artifact_for(retained.call_id, "pending_route") is route
    assert consultation.artifacts.pending_route is consultation_route
    env.route_taken.assert_not_called()
    env.terminate.assert_not_awaited()
