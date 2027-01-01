"""Behavioral tests for the shared pre-commit route rollback boundary."""

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, document_audio_port


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .routing_test_inputs import _invite, routing as routing

pytestmark = pytest.mark.ha


@pytest.fixture
def abort_env(hass, routing, monkeypatch):
    from custom_components.voip_stack.pbx.dial import route_abort
    from custom_components.voip_stack.ha.sip import signaling as sip_runtime
    from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
    from custom_components.voip_stack.pbx.call import registry as registry_module

    runtime, events = routing
    compose_leg_drivers(hass, runtime)
    from . import routing_test_inputs
    terminal_published = Mock(wraps=routing_test_inputs.project_session_termination)
    monkeypatch.setattr(routing_test_inputs, "project_session_termination", terminal_published)
    terminate_actual = runtime.sip.terminate_call_wait
    terminate = AsyncMock(wraps=terminate_actual)
    cleanup = AsyncMock()
    released = Mock(wraps=registry_module.release_media_reservation)
    server = SimpleNamespace(pending_invites={}, active_dialogs={})

    def final_response(call_id, status, phrase, **kwargs):
        return server.pending_invites.pop(call_id, None) is not None

    async def bye(call_id):
        return server.active_dialogs.pop(call_id, None) is not None

    server.send_final_response = Mock(side_effect=final_response)
    server.async_send_bye = AsyncMock(side_effect=bye)
    monkeypatch.setattr(sip_runtime, "sip_servers", lambda _hass: [server])
    runtime.sip.bind_termination_preparer(
        lambda session, intent: sip_runtime.prepare_sip_termination(hass, session, intent))
    monkeypatch.setattr(registry_module, "release_media_reservation", released)
    monkeypatch.setattr(runtime.sip, "terminate_call_wait", terminate)
    return SimpleNamespace(module=route_abort, hass=hass, registry=runtime.sip,
        terminate=terminate, terminate_actual=terminate_actual, cleanup=cleanup,
        released=released, server=server, events=events,
        terminal_published=terminal_published)


def admitted_call(env, *, answered=True):
    registry = env.registry
    session = registry.upsert("call-1", owner='browser_phone', state="ringing", callee="Casa")
    control = session.control
    registry.transition(session.call_id, owner="router", state="connecting")
    invite = _invite()
    registry.observe_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller",
        state="in_call" if answered else "ringing", sip_call_id=invite.call_id,
        endpoint_id="esp", generation=session.generation)
    records = env.server.active_dialogs if answered else env.server.pending_invites
    records[invite.call_id] = invite
    if answered:
        assert session.claim_answer(session.token, lambda: True)
    registry.set_pending_invite(session.call_id, invite)
    PendingRoute(invite=invite).publish(registry, session.call_id)
    media = {"final_response_sent": answered}
    registry.attach_media(session.call_id, media, provisional=True)
    return session, control, invite, media


def abort_context(env, session, **kwargs):
    """Use the permanent source driver's actual terminal preparation."""
    leg = session.legs.get(session.call_id)
    attempts = kwargs.pop("attempts", ())
    if attempts:
        from custom_components.voip_stack.drivers.sip.outbound_attempts import retire_unclaimed_offers
        release_offers = retire_unclaimed_offers(env.registry, session.call_id, attempts)
    else:
        async def release_offers(still_current):
            await env.cleanup([], [])
    return env.module.RouteAbortContext(env.registry, session.call_id,
        source_driver=leg.driver if leg is not None else None, release_offers=release_offers, **kwargs)


async def test_resume_preserves_invite_and_media(abort_env):
    env = abort_env
    route_abort = env.module
    session, control, invite, media = admitted_call(env)
    publish = Mock()
    resumed = await route_abort.async_abort_route(
        abort_context(env, session,
            resume_callee="Casa", resume_route_kind="direct",
            transition_resume=True, resume_control=control, route_control=session.control,
            publish_resume=publish),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, "resume", detail="failed"),
    )
    assert resumed
    assert session.control is control and session.owner == 'browser_phone'
    assert session.live and session.state == "ringing"
    assert env.registry.resource_for(session.call_id, "preanswered") is media
    assert env.registry.artifact_for(session.call_id, "pending_invite") is invite
    assert env.registry.artifact_for(session.call_id, "pending_route") is None
    publish.assert_called_once_with()
    env.terminate.assert_not_awaited()
    env.released.assert_not_called()
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("action,answered,disposition,status", [
    ("terminate", False, "final_response", 500),
    ("busy", True, "bye", 486),
])
async def test_terminal_abort_consumes_source_once(abort_env, action, answered, disposition, status):
    from custom_components.voip_stack.drivers.sip.termination import SipTerminationPreparation, SipTerminalEvent
    env = abort_env
    route_abort = env.module
    session, _control, _invite, media = admitted_call(env, answered=answered)
    await route_abort.async_abort_route(
        abort_context(env, session,
            resume_callee="Casa", resume_route_kind="direct"),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, action, detail="failed"),
    )
    assert session.terminated.is_set()
    assert env.registry.artifact_for(session.call_id, "pending_invite") is None
    assert env.registry.resource_for(session.call_id, "preanswered") is None
    env.released.assert_called_once_with(media)
    intent = env.terminate.await_args.kwargs["intent"]
    assert intent == session.termination_intent
    prepared = session.termination_preparation
    assert isinstance(prepared, SipTerminationPreparation) and len(prepared.incoming) == 1
    assert prepared.incoming[0].dialog is (disposition == "bye")
    assert prepared.incoming[0].response.status == status
    assert prepared.sent[0].event is (SipTerminalEvent.BYE if answered else SipTerminalEvent.RESPONSE)
    if answered:
        env.server.async_send_bye.assert_awaited_once_with(session.call_id)
        env.server.send_final_response.assert_not_called()
    else:
        env.server.send_final_response.assert_called_once_with(session.call_id, status,
            "Server Internal Error", decline_reason="protocol_error")
        env.server.async_send_bye.assert_not_awaited()
    assert intent.reason is (route_abort.TerminalReason.BUSY if action == "busy"
        else route_abort.TerminalReason.PROTOCOL_ERROR)
    assert intent.detail == "failed"
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_terminal_abort_drains_attempts_before_publishing_even_when_cancelled(abort_env, cancelled):
    from custom_components.voip_stack.core.task_cleanup import async_wait_for_cleanup
    from custom_components.voip_stack.pbx.call.phases import SessionPhase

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
        abort_context(env, session),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, detail="failed"),
    ))
    await asyncio.wait_for(started.wait(), 1)
    try:
        env.terminate.assert_not_awaited()
        assert session.phase is SessionPhase.TERMINATING and not session.live
        assert not session.terminated.is_set()
        assert not session.termination_preparation.sent
        env.terminal_published.assert_not_called()
        env.server.async_send_bye.assert_not_awaited()
        env.released.assert_not_called()
        if cancelled:
            task.cancel()
    finally:
        release.set()
    result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
    assert isinstance(result, asyncio.CancelledError) if cancelled else result is False
    env.terminate.assert_awaited_once()
    env.terminal_published.assert_called_once()
    assert session.terminated.is_set()


async def test_closed_trunk_cannot_resume(abort_env):
    from custom_components.voip_stack.drivers.sip.termination import SipTerminalEvent

    env = abort_env
    route_abort = env.module
    session, *_ = admitted_call(env)
    session.artifacts.trunk_closed = True
    await route_abort.async_abort_route(
        abort_context(env, session,
            resume_callee="Casa", resume_route_kind="direct"),
        route_abort.RouteAbortIntent(route_abort.TerminalReason.PROTOCOL_ERROR, "resume", detail="closed"),
    )
    assert session.termination_preparation.sent[0].event is SipTerminalEvent.BYE
    env.server.async_send_bye.assert_awaited_once_with(session.call_id)
    assert session.terminated.is_set()


@pytest.mark.parametrize("action", ["resume", "cleanup"])
async def test_route_abort_retains_the_original_local_source(abort_env, monkeypatch, action):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection

    env = abort_env
    route_abort = env.module
    session = env.registry.upsert("call-1", owner="local_bridge", state="ringing")
    participants = []
    for endpoint_id in ("default", "browser"):
        leg_id = f"browser:{endpoint_id}"
        env.registry.observe_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role='browser_phone',
            state="ringing", endpoint_id=endpoint_id, generation=session.generation)
        leg = session.legs[leg_id]
        bind_document_audio(leg, FrameAudioPort(input_format=AudioFormat(48000, "s16le", 1, 10),
            output_format=AudioFormat(48000, "s16le", 1, 20)))
        env.registry.attach_leg_media(session.call_id, leg_id, "audio", document_audio_port(leg))
        participants.append(leg)
    source, peer = participants
    connection = PcmDuplexConnection(session, document_audio_port(source), document_audio_port(peer))
    connection.bind_participants(source.driver, peer.driver)
    await connection.prepare()
    connection.commit(commit_owner=lambda relay: env.registry.attach_relay(session.call_id, relay))
    attachments = tuple(prepared.attachment for prepared in connection.prepared_attachments)
    control = session.control
    env.registry.transition(session.call_id, owner="router", state="connecting")
    resume = Mock()
    hangup = AsyncMock(wraps=source.driver.hangup)
    monkeypatch.setattr(source.driver, "hangup", hangup)
    try:
        result = await route_abort.async_abort_route(
            abort_context(env, session,
                transition_resume=True, resume_owner="local_bridge", resume_control=control,
                route_control=session.control, publish_resume=resume),
            route_abort.RouteAbortIntent(route_abort.TerminalReason.BUSY, action),
        )
        assert result is (action == "resume")
        assert session.owner == ("local_bridge" if action == "resume" else "router")
        assert session.state == ("ringing" if action == "resume" else "connecting")
        assert session.live and env.registry.resource_for(session.call_id, "relay") is connection
        assert connection.connected and all(attachment.current for attachment in attachments)
        assert session.legs[source.leg_id] is source and session.legs[peer.leg_id] is peer
        assert source.driver.current() and peer.driver.current()
        assert not document_audio_port(source).closed and not document_audio_port(peer).closed
        assert session.control is control
        hangup.assert_not_called()
        env.terminate.assert_not_awaited()
        assert resume.call_count == (1 if action == "resume" else 0)
    finally:
        await connection.stop()


async def replace_abort_owner(env, session, replacement):
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    if replacement == "generation":
        await env.terminate_actual(session.call_id,
            intent=TerminationIntent(env.module.TerminalReason.LOCAL_HANGUP), generation=session.generation)
        # This setup intentionally closes the old call. The abort under test
        # must neither release its successor's media nor send another terminal.
        env.released.reset_mock()
        successor = env.registry.upsert(session.call_id, owner="router", state="connecting")
        assert successor.generation != session.generation
    elif replacement in {"route", "consumed_route"}:
        # Real admission keeps its CallControl while a successor PendingRoute
        # replaces the decision. No partial group/Dial setup is needed here.
        from custom_components.voip_stack.ha.composition.routing.call_forwarder import _ForwardAdmission
        from custom_components.voip_stack.pbx.dial.forward_plan import ForwardRequest
        from custom_components.voip_stack.ha.composition.forward_runtime import ForwardSource
        from custom_components.voip_stack.pbx.plan.roster import RosterEntry
        from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
        from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

        successor = session
        control = session.control
        invite = _invite()
        source = ForwardSource(session, session.legs[session.call_id].driver,
            SimpleNamespace(invite=invite), control)
        entry = RosterEntry("successor-group", name="Successor group")
        plan = SimpleNamespace(destination=entry.name, shown_destination=entry.name, account=None, selection=None,
            decision=RouteDecision(RouteAction.GROUP, entry=entry))
        runtime = SimpleNamespace(hass=env.hass)
        request = ForwardRequest(call_id=session.call_id, selection=DestinationSelection(entry.name),
            on_failure="resume", expected_state="", expected_sequence=0, initial_selection=False,
            trunk_id="", precondition=None, control_endpoint_id="", resolved_decision=plan.decision,
            ring_timeout=None, queue_offer=None)
        admission = _ForwardAdmission(runtime, request, env.registry)
        source = admission.claim_source(source, plan, session, False)
        assert session.control is control, "Routing admission unexpectedly changed the control"
        route = PendingRoute(invite=invite, future=env.hass.loop.create_future())
        route.publish(env.registry, session.call_id)
        if replacement == "consumed_route":
            # Consuming a decision does not revoke the admitted operation
            # while the common media/answer cutover is still preparing.
            assert session.artifacts.pending_route is route
            assert route.withdraw()
            route = None
        media = {"final_response_sent": True, "successor": True}
        env.registry.set_pending_invite(successor.call_id, invite)
        previous = env.registry.resource_for(successor.call_id, "preanswered")
        if previous is not None:
            assert env.registry.release_resource(successor.call_id,
                f"preanswered:{successor.call_id}", value=previous, generation=successor.generation)
        env.registry.attach_media(successor.call_id, media, provisional=True)
        return successor, control, invite, media, route
    else:
        successor = session
        with SessionHandoff(env.registry, successor):
            successor.restore_control(CallControl(successor, successor.owner))
    invite = _invite()
    media = {"final_response_sent": True, "successor": True}
    route = PendingRoute(invite=invite)
    env.registry.set_pending_invite(successor.call_id, invite)
    route.publish(env.registry, successor.call_id)
    previous = env.registry.resource_for(successor.call_id, "preanswered")
    if previous is not None:
        assert env.registry.release_resource(successor.call_id,
            f"preanswered:{successor.call_id}", value=previous, generation=successor.generation)
    env.registry.attach_media(successor.call_id, media, provisional=True)
    return successor, successor.control, invite, media, route


@pytest.mark.parametrize("replacement", ["generation", "control", "route"])
@pytest.mark.parametrize("action", ["terminate", "resume", "cleanup"])
async def test_old_abort_cannot_mutate_an_already_installed_successor(abort_env, replacement, action):
    env = abort_env
    session, *_ = admitted_call(env)
    settle, resume = Mock(), Mock()
    context = abort_context(env, session,
        settle=settle, route_control=session.control,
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
    env.released.assert_not_called()
    env.terminate.assert_not_awaited()
    env.cleanup.assert_awaited_once()


@pytest.mark.parametrize("replacement", ["generation", "control", "route", "consumed_route"])
async def test_old_abort_cannot_terminate_successor_after_attempt_drain(abort_env, replacement):
    from custom_components.voip_stack.pbx.call.phases import SessionPhase
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError

    env = abort_env
    session, control, invite, media = admitted_call(env)
    token = session.artifacts.route_token
    entered, release = asyncio.Event(), asyncio.Event()

    async def close_attempts(*args):
        entered.set()
        await release.wait()

    env.cleanup.side_effect = close_attempts
    context = abort_context(env, session,
        route_control=session.control)
    task = asyncio.create_task(env.module.async_abort_route(context,
        env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR)))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # Terminal admission linearizes before the first cleanup await. A
        # same-generation successor cannot acquire a call already terminating.
        # The nine pre-claim cases above cover the opposite winner ordering.
        assert session.phase is SessionPhase.TERMINATING and not session.live
        assert session.termination_started.is_set() and not session.terminated.is_set()
        assert session.control is control and session.artifacts.route_token is token
        assert env.registry.artifact_for(session.call_id, "pending_invite") is invite
        assert env.registry.resource_for(session.call_id, "preanswered") is media
        env.terminate.assert_not_awaited()
        env.terminal_published.assert_not_called()
        env.server.async_send_bye.assert_not_awaited()
        env.released.assert_not_called()
        if replacement == "generation":
            with pytest.raises(ValueError, match="already active"):
                env.registry.create_session(session.call_id)
        elif replacement == "control":
            with pytest.raises(RuntimeError):
                await replace_abort_owner(env, session, replacement)
        else:
            with pytest.raises(PlanAdmissionError) as rejected:
                await replace_abort_owner(env, session, replacement)
            assert rejected.value.code == "call_changed_during_operation"
        assert env.registry.get_session(session.call_id) is session
        assert session.control is control and session.artifacts.route_token is token
        release.set()
        assert await asyncio.wait_for(task, 1) is False
        assert session.terminated.is_set()
        env.terminate.assert_awaited_once()
        env.terminal_published.assert_called_once()
        env.cleanup.assert_awaited_once()

        # Public identity reuse is admitted only after the cleanup barrier.
        # Re-running the captured old abort must leave every new owner intact,
        # including a successor whose own decision was already consumed.
        successor, control, invite, media = admitted_call(env)
        assert successor.generation != session.generation
        route = successor.artifacts.pending_route
        if replacement != "generation":
            successor, control, invite, media, route = await replace_abort_owner(env, successor, replacement)
        released = env.released.call_count
        assert await env.module.async_abort_route(context,
            env.module.RouteAbortIntent(env.module.TerminalReason.PROTOCOL_ERROR)) is False

        assert env.registry.get_session(successor.call_id) is successor and successor.live
        assert successor.control is control and successor.state == "connecting"
        assert env.registry.artifact_for(successor.call_id, "pending_route") is route
        assert env.registry.artifact_for(successor.call_id, "pending_invite") is invite
        assert env.registry.resource_for(successor.call_id, "preanswered") is media
        assert env.released.call_count == released
        env.terminate.assert_awaited_once()
        env.terminal_published.assert_called_once()
        env.server.async_send_bye.assert_awaited_once_with(session.call_id)
        assert env.cleanup.await_count == 2
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_rejected_forward_admission_keeps_current_route_lease(abort_env, monkeypatch):
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError

    env = abort_env
    session, *_ = admitted_call(env)
    context = abort_context(env, session)
    token, route = session.artifacts.route_token, session.artifacts.pending_route
    # Admission validates the exact selected driver before replacing a route
    # capability. A refused source cannot revoke its predecessor's lease.
    monkeypatch.setattr(session.legs[session.call_id].driver, "require_current",
        Mock(side_effect=RuntimeError("the selected source was withdrawn")))
    with pytest.raises(PlanAdmissionError) as rejected:
        await replace_abort_owner(env, session, "route")
    assert rejected.value.code == "call_changed_during_operation"
    assert session.artifacts.route_token is token
    assert session.artifacts.pending_route is route
    assert context.current()


async def test_child_decision_window_does_not_revoke_route_abort(abort_env):
    env = abort_env
    session, _control, invite, media = admitted_call(env)
    context = abort_context(env, session,
        publish_resume=Mock(return_value=True))
    token = session.artifacts.route_token
    env.registry.get_session(session.call_id).artifacts.pending_route.withdraw()
    child = PendingRoute(future=asyncio.get_running_loop().create_future(), invite=invite)
    child.publish(env.registry, session.call_id)
    assert session.artifacts.pending_route is child
    assert child.withdraw()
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

    context = abort_context(env, session,
        transition_resume=True, resume_control=previous_control,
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
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
    from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    env = abort_env
    runtime = require_runtime_data(env.hass)
    runtime.transport_config["rtp_port"] = 24000
    session, *_ = admitted_call(env)
    attempts, sockets = [], []
    for index in range(2):
        ports = reserve_rtp_ports(env.hass)
        ports.bind_audio_sockets()
        sockets.append(ports.audio_socket(ports.ports[0]))
        client = SipCallClient(local_ip="127.0.0.1", local_name="Candidate", local_sip_port=0,
            local_rtp_port=ports.ports[0], call_id=f"candidate-{index}")
        attempts.append(OutboundLeg(f"candidate-{index}", None, client, ports))
    retained, detached = attempts
    sip_calls.attach_sip_client(env.registry, session.call_id, retained.client.dialog_ids.call_id,
        retained.client, state="calling", endpoint_id="esp")
    leg = sip_calls.client_leg_for(env.registry, retained.client, call_id=session.call_id)
    context = abort_context(env, session,
        attempts=attempts, route_control=session.control)
    with SessionHandoff(env.registry, session):
        session.restore_control(CallControl(session, session.owner))
    control = session.control
    retained_fd = sockets[0].fileno()
    try:
        assert await env.module.async_abort_route(context,
            env.module.RouteAbortIntent(env.module.TerminalReason.CANCELLED, "cleanup")) is False

        assert session.live and session.control is control
        assert sip_calls.client_leg_for(env.registry, retained.client, call_id=session.call_id) is leg
        assert not retained.ports.released and sockets[0].fileno() == retained_fd
        assert detached.ports.released and sockets[1].fileno() == -1
        env.terminate.assert_not_awaited()
    finally:
        await asyncio.gather(*(attempt.client.close() for attempt in attempts))
        for attempt in attempts:
            attempt.ports.release()


async def test_abort_of_absorbed_consultation_cannot_follow_its_moved_signaling_identity(abort_env):
    from custom_components.voip_stack.pbx.call.session import SessionHandoff

    env = abort_env
    consultation, *_ = admitted_call(env)
    moved = env.registry.add_leg(consultation.call_id, consultation.call_id,
        kind=LegKind.SIP, role="callee", endpoint_id="esp", state="in_call")
    context = abort_context(env, consultation,
        )
    consultation_route = consultation.artifacts.pending_route
    retained = env.registry.upsert("retained", owner="bridge", state="in_call")
    route = PendingRoute(invite=_invite())
    route.publish(env.registry, retained.call_id)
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
    env.terminate.assert_not_awaited()


async def test_resolved_route_retains_application_capability_across_retry_and_late_completion(abort_env, monkeypatch):
    """The initial/continuation entry carries the same exact route admission."""
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
    from custom_components.voip_stack.pbx.plan.plan import ApplicationRegistry, ApplicationResult, Plan
    from custom_components.voip_stack.ha.composition.routing.forward_operation import execute_resolved_route
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision

    env = abort_env
    session, _control, invite, media = admitted_call(env)
    driver = session.legs[session.call_id].driver
    acquired = SimpleNamespace(invite=invite)
    monkeypatch.setattr(driver, "acquire_source", AsyncMock(return_value=acquired))
    retained = SimpleNamespace(session=session, media=media,
        resource_name=f"test_application:{session.call_id}", commit_receipt=None)
    with env.registry.state_operation():
        session.add_resource(retained.resource_name, retained, None)
        session.control.bind_application(retained)
        retained.commit_receipt = ApplicationCommitReceipt.capture(session, retained, media=media)
    previous_control, previous_receipt = session.control, retained.commit_receipt
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = []
    successor = None

    async def start(request):
        nonlocal successor
        assert request.session is session and request.previous is retained
        assert request.source_driver is driver and request.source is invite
        token = session.artifacts.route_token
        assert token.current and request.operation.current
        previous_receipt.require_retained_for(token)
        attempts.append(token)
        entered.set()
        await release.wait()
        if len(attempts) == 1:
            return ApplicationResult.refused(env.module.TerminalReason.BUSY, "first attempt refused")
        successor = SimpleNamespace(session=session, media=media,
            resource_name=retained.resource_name, commit_receipt=None)

        def install():
            session.release_resource(retained.resource_name, value=retained)
            session.add_resource(successor.resource_name, successor, None)
            session.control.bind_application(successor)
            successor.commit_receipt = ApplicationCommitReceipt.capture(session, successor, media=media)

        request.operation.commit(install)
        return ApplicationResult.accepted(successor)

    decision = RouteDecision(RouteAction.AUTOMATION, target="retry-application")
    plan = Plan(resolve=lambda *_: decision, admit=lambda decision, *_: decision,
        applications=ApplicationRegistry({"automation": start}))
    runtime = SimpleNamespace(hass=env.hass, config={}, plan=plan, local_ip="192.0.2.10")
    late_error = TerminationIntent(env.module.TerminalReason.APPLICATION_FAILED,
        detail="late previous application completion")
    pending = None
    try:
        for attempt in range(2):
            entered.clear()
            release.clear()
            pending = asyncio.create_task(execute_resolved_route(runtime, session, decision, (), (),
                source_driver=driver, on_failure="resume"))
            async with asyncio.timeout(1):
                while not entered.is_set():
                    assert not pending.done(), pending.result()
                    await asyncio.sleep(0)
            assert session.control is previous_control and session.control.application is retained
            assert not previous_receipt.current
            assert previous_receipt.terminate_if_current(late_error) is None
            assert session.live and session.termination_intent is None
            assert env.registry.resource_for(session.call_id, "preanswered") is media
            release.set()
            result = await asyncio.wait_for(pending, 1)
            assert not attempts[-1].current and session.artifacts.forward_claim is None
            if attempt == 0:
                assert result.status == "failed_resumed" and not result.committed
                assert result.cause is env.module.TerminalReason.BUSY
                assert result.detail == "first attempt refused"
                assert previous_receipt.current and session.control is previous_control
                assert env.registry.resource_for(session.call_id, "preanswered") is media
            else:
                assert result.committed_for(session)
                assert result.receipt is successor.commit_receipt
        assert attempts[0] is not attempts[1]
        assert session.control is not previous_control and session.control.application is successor
        assert not previous_receipt.current and previous_receipt.terminate_if_current(late_error) is None
        assert successor.commit_receipt.current and session.live and session.termination_intent is None
        assert session.legs[driver.leg_id].driver is driver
        assert env.registry.resource_for(session.call_id, "preanswered") is media
        env.terminate.assert_not_awaited()
        env.released.assert_not_called()
    finally:
        release.set()
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
