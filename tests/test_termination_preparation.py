"""Capture, revocation and terminal transport work have one deterministic order."""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module

runtime = load_voip_stack_module('pbx.runtime.registry')
session_types = load_voip_stack_module('pbx.call.session')
terminal = load_voip_stack_module("pbx.call.termination")
causes = load_voip_stack_module("pbx.call.causes")
phases = load_voip_stack_module("pbx.call.phases")
observations = load_voip_stack_module("pbx.call.observations")
sip = load_voip_stack_module("drivers.sip.termination")


class IncomingEndpoint:
    """Concrete protocol owner with the same exact-record admission contract."""

    def __init__(self):
        self.active_dialogs = {}
        self.pending_invites = {}
        self.actions = []
        self.before_action = lambda: None
        self.bye_error = None

    async def async_send_bye(self, identity):
        self.before_action()
        record = self.active_dialogs.get(identity)
        if record is None:
            return False
        self.actions.append((identity, "BYE", record))
        if self.bye_error is not None:
            raise self.bye_error
        self.active_dialogs.pop(identity)
        return True

    def send_final_response(self, identity, status, phrase, *, decline_reason):
        self.before_action()
        record = self.pending_invites.get(identity)
        if record is None:
            return False
        self.actions.append((identity, status, phrase, decline_reason, record))
        self.pending_invites.pop(identity)
        return True


def call(*, answered=False, preparer=None):
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    if preparer is not None:
        registry.bind_termination_preparer(preparer)
    session = registry.upsert("terminal", state="in_call" if answered else "ringing")
    registry.observe_leg(session.call_id, "source-wire", kind=LegKind.SIP, role="caller",
        state="in_call" if answered else "ringing", sip_call_id="source-wire",
        generation=session.generation)
    endpoint = IncomingEndpoint()
    record = object()
    (endpoint.active_dialogs if answered else endpoint.pending_invites)["source-wire"] = record
    return registry, session, endpoint, record


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_prepare_is_synchronous_and_wire_io_follows_revocation(answered):
    seen = []

    def prepare(current, intent):
        assert current is session and current.live and operation.current
        assert not endpoint.actions
        seen.append("prepared")
        return sip.prepare_termination(current, intent, servers=(endpoint,))

    def before_action():
        assert not session.live and not operation.current
        assert session.termination_started.is_set()
        assert seen == ["prepared"]
        seen.append("signaled")

    registry, session, endpoint, original = call(answered=answered, preparer=prepare)
    operation = session.executor.admit("pending-result")
    endpoint.before_action = before_action
    session.add_resource("owned", object(), lambda _reason: seen.append("drained"))
    intent = terminal.TerminationIntent(causes.TerminalReason.BUSY)
    task = session.start_termination(intent)
    assert seen == ["prepared"] and not session.live and not operation.current
    assert session.start_termination(terminal.TerminationIntent(causes.TerminalReason.CANCELLED)) is task
    result = await task
    assert not result.errors and seen == ["prepared", "signaled", "drained"]
    assert len(endpoint.actions) == 1 and endpoint.actions[0][-1] is original
    assert endpoint.actions[0][1] == ("BYE" if answered else 486)


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_delayed_preparation_cannot_acquire_a_new_record_with_the_same_call_id(answered):
    _, session, endpoint, _ = call(answered=answered)
    intent = terminal.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP)
    prepared = sip.prepare_termination(session, intent, servers=(endpoint,))
    task = session.start_termination(intent, preparation=prepared)
    successor = object()
    records = endpoint.active_dialogs if answered else endpoint.pending_invites
    records["source-wire"] = successor
    await task
    assert not endpoint.actions
    assert records["source-wire"] is successor


@pytest.mark.asyncio
async def test_prepared_result_from_old_control_cannot_claim_termination():
    _, session, endpoint, _ = call()
    intent = terminal.TerminationIntent(causes.TerminalReason.BUSY)
    prepared = sip.prepare_termination(session, intent, servers=(endpoint,))

    @dataclass
    class Application:
        session: object

    session.install_application_control(Application(session))
    with pytest.raises(RuntimeError, match="no longer owns"):
        session.start_termination(intent, preparation=prepared)
    assert session.live and session.termination_intent is None
    assert not endpoint.actions
    await session.terminate(intent)


@pytest.mark.asyncio
async def test_failed_preparer_cannot_retain_media_or_commit_rights():
    closed = []

    def broken(_session, _intent):
        raise ValueError("capture failed")

    _, session, _, _ = call(preparer=broken)
    operation = session.executor.admit("pending-result")
    session.add_resource("media", object(), lambda reason: closed.append(reason))
    result = await session.terminate(terminal.TerminationIntent(causes.TerminalReason.MEDIA_ERROR))
    assert not operation.current and closed == [causes.TerminalReason.MEDIA_ERROR]
    assert result.errors == ("prepare:ValueError",)


@pytest.mark.asyncio
async def test_failed_wire_action_does_not_skip_other_captured_dialogs_or_media():
    registry, session, first, _ = call(answered=True)
    registry.observe_leg(session.call_id, "second-wire", kind=LegKind.SIP, role="callee", state="in_call",
        sip_call_id="second-wire", generation=session.generation)
    second = IncomingEndpoint()
    second.active_dialogs["second-wire"] = object()
    first.bye_error = RuntimeError("network unavailable")
    closed = []
    session.add_resource("media", object(), lambda _reason: closed.append(True))
    intent = terminal.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP)
    prepared = sip.prepare_termination(session, intent, servers=(first, second))
    result = await session.terminate(intent, preparation=prepared)
    assert len(first.actions) == len(second.actions) == 1
    assert not second.active_dialogs and closed == [True]
    assert result.errors == ("signaling:ExceptionGroup",)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, OSError("no transport")])
async def test_failed_outgoing_bye_denies_early_redial_and_still_drains(error):
    _, session, _, _ = call(answered=True)
    leg = session.legs["source-wire"]
    client = leg.dialog = SimpleNamespace(dialog=object(), bye=Mock(return_value=False, side_effect=error))
    started = asyncio.get_running_loop().create_future()
    prepared = sip.SipTerminationPreparation(session, session.control, (leg,), (),
        outgoing=(leg, client), bye_started=started)
    closed = []
    session.add_resource("media", object(), lambda reason: closed.append(reason))
    intent = terminal.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP)
    result = await session.terminate(intent, preparation=prepared)
    client.bye.assert_called_once_with()
    assert started.result() is False
    assert closed == [intent.reason]
    assert bool(result.errors) == (error is not None)


@pytest.mark.parametrize("reason,initiator,status", [
    (causes.TerminalReason.NO_ANSWER, terminal.TerminationInitiator.INTERNAL, 480),
    (causes.TerminalReason.TIMEOUT, terminal.TerminationInitiator.TIMEOUT, 480),
    (causes.TerminalReason.TIMEOUT, terminal.TerminationInitiator.REMOTE_PEER, 408),
    (causes.TerminalReason.RUNTIME_SHUTDOWN, terminal.TerminationInitiator.RUNTIME, 503),
    (causes.TerminalReason.UNAVAILABLE, terminal.TerminationInitiator.APPLICATION, 503),
    (causes.TerminalReason.UNAVAILABLE, terminal.TerminationInitiator.ROUTING, 480),
    (causes.TerminalReason.ROUTE_FAILED, terminal.TerminationInitiator.ROUTING, 503),
])
def test_wire_response_policy_is_explicit_and_never_uses_detail(reason, initiator, status):
    for detail in ("", "sip_486", "voicemail_unavailable", "arbitrary text"):
        intent = terminal.TerminationIntent(reason, initiator=initiator, detail=detail)
        assert sip.terminal_response(intent).status == status


def test_core_rejects_wire_fields_unknown_values_and_live_terminal_observations():
    for fields in ({"response_status": 503}, {"sip_disposition": "bye"},
                   {"observation": "idle"}, {"initiator": "timeout"}):
        with pytest.raises(TypeError):
            terminal.TerminationIntent(causes.TerminalReason.CANCELLED, **fields)
    with pytest.raises(ValueError):
        terminal.TerminationIntent(causes.TerminalReason.CANCELLED,
            observation=observations.CallState.ESTABLISHED)
    with pytest.raises(TypeError):
        terminal.TerminationIntent("cancelled")
    with pytest.raises(ValueError):
        sip.SipTerminalResponse(180, "Ringing")
