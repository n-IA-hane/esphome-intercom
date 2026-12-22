"""Behavioral admission contracts with the real session and registry owners."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import bind_document_controller, find_document_participant


import asyncio
import inspect
from dataclasses import dataclass

import pytest

from tests.support.module_loader import load_voip_stack_module


runtime = load_voip_stack_module('pbx.runtime.registry')
session_types = load_voip_stack_module('pbx.call.session')
executor = load_voip_stack_module('pbx.call.operations')
application_receipt = load_voip_stack_module("pbx.call.application_receipt")
facts = load_voip_stack_module('pbx.call.facts')
routing = load_voip_stack_module('pbx.call.origin')
participation = load_voip_stack_module("pbx.bridge.participation")


class ObservedParticipant(participation.ParticipantDriver):
    """Use the real membership contract with a controllable protocol observer."""

    def __init__(self, registry, session, leg, task):
        super().__init__(registry, session, leg)
        self.task = task

    @property
    def lifetime_task(self):
        return self.task


@dataclass
class Application:
    session: object
    media: object = None
    resource_name: str = "application"


def call(identity="call"):
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert(identity, state="ringing", source_endpoint_id="source")
    return registry, session


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [False, True])
async def test_owned_task_registers_before_body_even_with_an_eager_loop_factory(cleanup):
    _, session = call()
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    executions = []

    async def body():
        task = asyncio.current_task()
        assert task in (session.cleanup_tasks if cleanup else session.tasks)
        assert any(owner() is task for _call, owner in session_types._TASK_LINEAGE.get())
        executions.append(task)
        return "owned"

    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        factory = session.create_cleanup_task if cleanup else session.create_task
        task = factory(body(), name="eager-owned")
        assert executions == []
        assert await task == "owned"
        assert executions == [task]
        never_started = body()
        cancelled = factory(never_started, name="cancel-before-start")
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert inspect.getcoroutinestate(never_started) == inspect.CORO_CLOSED
        assert executions == [task]
    finally:
        loop.set_task_factory(previous)


def test_unknown_state_is_rejected_before_materialisation_or_mutation():
    registry, session = call()
    before = session.state, session.phase, session.revision
    with pytest.raises(ValueError):
        registry.upsert("invalid", state="a-new-state")
    assert registry.get_session("invalid") is None
    with pytest.raises(ValueError):
        registry.transition(session.call_id, state="a-new-state", callee="changed")
    assert (session.state, session.phase, session.revision) == before
    assert session.callee == ""


def test_terminal_reason_cannot_bypass_the_terminal_intent():
    registry, session = call()
    with pytest.raises(TypeError):
        registry.upsert(session.call_id, state="ringing", terminal_reason="busy")
    with pytest.raises(AttributeError):
        session.terminal_reason = session_types.TerminalReason.BUSY
    with pytest.raises(TypeError):
        session.claim_termination("busy")
    with pytest.raises(AttributeError):
        session.termination_intent = session_types.TerminationIntent(session_types.TerminalReason.BUSY)
    with pytest.raises(ValueError, match="TerminationIntent"):
        registry.upsert("terminal-shortcut", state="busy")
    assert registry.get_session("terminal-shortcut") is None
    assert session.live and session.terminal_reason == ""


def test_diagnostic_label_cannot_replace_the_control_or_revive_a_token():
    registry, session = call()
    control = session.control
    operation = session.executor.admit("dial")
    session.describe_owner("another-description")
    assert session.control is control and operation.current
    with pytest.raises(AttributeError):
        session.owner = "application"
    with pytest.raises(TypeError):
        registry.transition(session.call_id, expected_owner="another-description")
    operation.revoke()
    session.describe_owner("ringing")
    assert not operation.current


def test_new_operation_with_same_scope_does_not_renew_a_late_result():
    _, session = call()
    old = session.executor.admit("dial", scope="route")
    new = session.executor.admit("dial", scope="route", replace=True)
    effects = []
    with pytest.raises(executor.OperationRevoked):
        old.commit(lambda: effects.append("old"))
    new.commit(lambda: effects.append("new"))
    old.revoke(cancel_pending=True)
    assert new.current and effects == ["new"]


def test_application_handoff_revokes_prior_operation_identity():
    _, session = call()
    old = session.executor.admit("route")
    application = Application(session)
    old.commit(lambda: session.control.bind_application(application))
    assert session.control.application is application
    with pytest.raises(executor.OperationRevoked):
        old.commit(lambda: session.update_metadata(result="late"))
    assert "result" not in session.metadata


def test_failed_commit_rolls_back_facts_control_and_media_ownership():
    _, session = call()
    session.bind_media_owner("source", "document-1")
    original = session.control, session.routing_origin, session.routing_permissions, session.participants
    operation = session.executor.admit("transfer")
    def fail():
        session.set_routing(origin=routing.CallOrigin(origin="changed"))
        session.update_participants(dest_endpoint_id="replacement")
        session.bind_media_owner("source", "document-2")
        session.control.bind_application(Application(session))
        raise RuntimeError("publication failed")
    with pytest.raises(RuntimeError, match="publication failed"):
        operation.commit(fail)
    assert (session.control, session.routing_origin, session.routing_permissions, session.participants) == original
    assert session.media_owner_for("source") == "document-1"
    assert operation.current


def test_two_call_commit_rejects_revoked_second_call_before_first_mutates():
    registry, first = call("C1")
    second = registry.upsert("C2", state="ringing")
    a = first.executor.admit("attended-transfer")
    b = second.executor.admit("attended-transfer")
    b.revoke()
    with pytest.raises(executor.OperationRevoked):
        executor.commit_operations((a, b), lambda: first.absorb_consultation(second))
    assert first.absorbed_call_ids == () and second.absorbed_into_call_id == ""


def test_two_call_commit_rolls_back_both_calls_on_failure():
    registry, first = call("C1")
    second = registry.upsert("C2", state="ringing")
    a, b = first.executor.admit("transfer"), second.executor.admit("transfer")
    def fail():
        first.absorb_consultation(second)
        first.update_participants(dest_endpoint_id="replacement")
        second.update_participants(source_endpoint_id="other")
        raise RuntimeError("cutover failed")
    with pytest.raises(RuntimeError, match="cutover failed"):
        executor.commit_operations((a, b), fail)
    assert first.absorbed_call_ids == () and second.absorbed_into_call_id == ""
    assert first.participants.dest_endpoint_id == second.participants.source_endpoint_id == ""
    assert a.current and b.current


def test_original_caller_survives_metadata_snapshot_and_is_owned_by_origin():
    _, session = call()
    session.set_routing(origin=routing.CallOrigin(
        ingress="extension", origin="extension", original_caller_account_username="entrance"))
    snapshot = dict(session.metadata)
    assert snapshot["original_caller_account_username"] == "entrance"
    with pytest.raises(TypeError, match="original_caller_account_username"):
        session.update_metadata(original_caller_account_username="desk")
    assert session.routing_origin.original_caller_account_username == "entrance"


def test_call_metadata_is_read_only_and_cannot_change_routing_authority():
    registry, session = call()
    session.set_routing(origin=routing.CallOrigin(origin="extension"),
                        permissions=routing.CallPermissions(("restricted",)))
    before = session.routing_origin, session.routing_permissions
    for writer in (
        lambda: session.metadata.__setitem__("policy_endpoint_ids", ()),
        lambda: session.update_metadata(policy_endpoint_ids=()),
        lambda: session.update_metadata(source_endpoint_id="other"),
        lambda: registry.ensure_session(session.call_id, policy_endpoint_ids=()),
    ):
        with pytest.raises((TypeError, AttributeError)):
            writer()
    exported = dict(session.metadata)
    exported["policy_endpoint_ids"] = ()
    assert (session.routing_origin, session.routing_permissions) == before
    assert session.routing_permissions.denied(("restricted",)) == "restricted"


@pytest.mark.asyncio
async def test_hangup_revokes_commit_before_blocked_cleanup_is_drained():
    registry, session = call()
    operation = session.executor.admit("waiting-for-remote")
    blocked = asyncio.Event()
    session.add_resource("test-resource", object(), lambda _reason: blocked.wait())
    cleanup = session.start_termination(session_types.TerminationIntent(
        session_types.TerminalReason.LOCAL_HANGUP))
    assert not operation.current and not cleanup.done()
    with pytest.raises(executor.OperationRevoked):
        operation.commit(lambda: None)
    blocked.set()
    await cleanup
    assert registry.get_session(session.call_id) is None


@pytest.mark.asyncio
async def test_adopted_application_lifetime_outlives_start_operation_cancel():
    _, session = call()
    operation = session.executor.admit("start-application")
    started, release = asyncio.Event(), asyncio.Event()
    async def application_lifetime():
        started.set()
        await release.wait()
        return "complete"
    task = operation.spawn(application_lifetime(), name="application")
    operation.adopt_task(task)
    await started.wait()
    operation.revoke(cancel_pending=True)
    assert not task.cancelled() and task in session.tasks
    release.set()
    assert await task == "complete"


@pytest.mark.asyncio
async def test_commit_refuses_async_callback_without_running_it():
    _, session = call()
    operation = session.executor.admit("bad-commit")
    ran = []
    async def invalid():
        ran.append(True)
    with pytest.raises(TypeError, match="synchronous"):
        operation.commit(invalid)
    assert ran == [] and operation.current


def install_application(session, media):
    application = Application(session, media)
    session.control.bind_application(application)
    session.add_resource(application.resource_name, application, lambda _reason: None)
    session.add_resource("media", media, lambda _reason: None)
    return application, application_receipt.ApplicationCommitReceipt.capture(session, application, media=media)


def test_application_receipt_requires_exact_resource_wrapper_even_for_same_application():
    _, session = call()
    application, receipt = install_application(session, object())
    assert receipt.current
    session.release_resource(application.resource_name, value=application)
    session.add_resource(application.resource_name, application, lambda _reason: None)
    assert not receipt.current
    with pytest.raises(executor.OperationRevoked):
        receipt.require_current()


@pytest.mark.asyncio
async def test_late_application_cleanup_cannot_terminate_successor_with_same_media():
    _, session = call()
    media = object()
    previous, receipt = install_application(session, media)
    generation = session.generation
    session.release_resource(previous.resource_name, value=previous)
    successor = Application(session, media)
    session.control.bind_application(successor)
    session.add_resource(successor.resource_name, successor, lambda _reason: None)
    assert session.generation == generation
    assert receipt.terminate_if_current(session_types.TerminationIntent(
        session_types.TerminalReason.APPLICATION_FAILED)) is None
    assert session.live and session.control.application is successor
    assert application_receipt.ApplicationCommitReceipt.capture(session, successor, media=media).current


def test_failed_topology_commit_restores_original_application_receipt():
    _, session = call()
    application, receipt = install_application(session, object())
    operation = session.executor.admit("replacement")
    def fail():
        session.release_resource(application.resource_name, value=application)
        session.control.bind_application(Application(session))
        raise RuntimeError("rejected cutover")
    with pytest.raises(RuntimeError, match="rejected cutover"):
        operation.commit(fail)
    assert receipt.current and operation.current


def test_retained_application_cannot_terminate_a_new_route_and_resumes_after_its_failure():
    _, session = call()
    application, receipt = install_application(session, object())
    route = session.control.admit_route()
    assert session.control.application is application
    assert not receipt.current
    receipt.require_retained_for(route)
    assert receipt.terminate_if_current(session_types.TerminationIntent(
        session_types.TerminalReason.APPLICATION_FAILED)) is None
    assert session.live and route.current
    route.finish()
    assert receipt.current
    with pytest.raises(executor.OperationRevoked):
        receipt.require_retained_for(route)


def test_application_receipt_captured_by_the_route_is_current_during_its_completion():
    _, session = call()
    route = session.control.admit_route()
    application, receipt = install_application(session, object())
    assert receipt.current and receipt.route_token is route
    successor = session.control.admit_route()
    assert not receipt.current
    with pytest.raises(executor.OperationRevoked):
        receipt.require_retained_for(route)
    receipt.require_retained_for(successor)
    route.finish()
    assert not receipt.current and successor.current
    successor.finish()
    assert receipt.current and session.control.application is application


def test_call_and_leg_phases_are_closed_and_driver_identity_is_permanent():
    _, session = call()
    leg = session_types.CallLeg("leg", session_types.LegKind.SIP)
    with pytest.raises(TypeError):
        session.phase = "established"
    with pytest.raises(TypeError):
        leg.phase = "answered"
    with pytest.raises(AttributeError):
        leg.state = "ringing"
    with pytest.raises(ValueError):
        leg.observe("unrecognised", session_types.LegPhase.RINGING)
    assert leg.phase is session_types.LegPhase.NEW
    driver = object()
    leg.bind_driver(driver)
    with pytest.raises(RuntimeError, match="permanent driver"):
        leg.bind_driver(object())
    with pytest.raises(RuntimeError, match="permanent driver"):
        leg.driver = None
    assert leg.driver is driver


def test_owned_policy_and_controller_values_do_not_retain_mutable_inputs():
    users = [["endpoint", "user"]]
    controllers = facts.CallControllers(endpoint_users=users, scoped=True)
    users[0][1] = "replacement"
    assert controllers.endpoint_user_ids["endpoint"] == "user"
    with pytest.raises(TypeError):
        controllers.endpoint_user_ids["endpoint"] = "replacement"
    for timeout in (-1, float("nan"), True):
        with pytest.raises(ValueError):
            facts.CallPolicyState(ringing_timeout=timeout)
    _, session = call()
    with pytest.raises(TypeError):
        session.update_metadata(route_ringing_timeout=0)
    session.configure_policy(ringing_timeout=0)
    assert session.policy.ringing_timeout == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("membership", [False, True])
async def test_retire_leg_result_is_revoked_while_its_captured_watcher_drains(membership):
    registry, session = call()
    closed = []
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="ringing",
        bind_signaling=SipClientBinding(object()), closer=lambda reason: closed.append(reason))
    leg = session.legs["peer"]
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def watch():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
    watcher = session.create_task(watch(), name="leg_lifetime:peer")
    leg.bind_driver(ObservedParticipant(registry, session, leg, watcher))
    await started.wait()
    retiring = asyncio.create_task(
        registry.retire_participation(session, leg, reason="cancelled") if membership
        else registry.close_leg(session.call_id, "peer", reason="cancelled")
    )
    await cancelled.wait()
    session.control.bind_application(Application(session))
    release.set()
    assert not await retiring
    assert watcher.done() and closed == [] and session.legs["peer"] is leg


@pytest.mark.asyncio
async def test_retired_membership_releases_only_its_link_grant_and_last_account_claim():
    directory_types = load_voip_stack_module("pbx.account.endpoint_registry")
    endpoint_types = load_voip_stack_module("pbx.account.phone_endpoint")
    registry, session = call()
    directory = directory_types.EndpointRegistry()
    directory.register(endpoint_types.PhoneEndpoint("web", "Web", kind="browser"))
    registry.bind_endpoint_registry(directory)
    registry.claim_endpoint(session.call_id, "web", role="dest")
    legs = []
    for document in ("one", "two"):
        leg_id = f"browser:web:{document}"
        registry.observe_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role='browser_phone', endpoint_id="web", state="in_call")
        leg = session.legs[leg_id]
        leg.media_client_id = document
        bind_document_controller(registry, session.call_id, leg_id=leg_id, document_id=document, user_id=document)
        legs.append(leg)
    first, second = legs
    registry.set_bridge_link(session.call_id, first.leg_id)
    assert await registry.retire_participation(session, first, reason="cancelled")
    assert session.relations.bridge_dest_call_id == ""
    assert session.controllers.document_grant_for(first.leg_id) is None
    assert session.controllers.document_grant_for(second.leg_id).leg is second
    assert "web" in session.endpoint_claims and directory.get("web").active_call_id == session.call_id
    registry.set_bridge_link(session.call_id, second.leg_id)
    assert not await registry.retire_participation(session, first, reason="cancelled")
    assert session.relations.bridge_dest_call_id == second.leg_id
    assert await registry.retire_participation(session, second, reason="cancelled")
    assert "web" not in session.endpoint_claims and not directory.get("web").active_call_id
    assert session.controllers.document_grants == () and session.relations.bridge_dest_call_id == ""


@pytest.mark.asyncio
async def test_terminal_barrier_drains_supervised_cleanup_without_cancelling_it():
    _, session = call()
    release, started = asyncio.Event(), asyncio.Event()
    async def cleanup():
        started.set()
        await release.wait()
        return "released"
    task = session.create_cleanup_task(cleanup(), name="captured-media")
    await started.wait()
    operation = session.executor.admit("hangup")
    terminal = operation.terminate(session_types.TerminationIntent(session_types.TerminalReason.LOCAL_HANGUP))
    await asyncio.sleep(0)
    assert not task.cancelled() and not terminal.done() and not operation.current
    release.set()
    result = await terminal
    assert result.errors == () and await task == "released"


def test_early_media_is_owned_by_the_permanent_leg_and_ends_on_final_answer():
    registry, session = call()
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="remote_ringing")
    leg = session.legs["peer"]
    leg.observe_early_media("early-branch")
    assert session.early_media_active and leg.early_dialog_tag == "early-branch"
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="in_call")
    assert not session.early_media_active and leg.early_dialog_tag == ""


def test_document_leg_selection_refuses_account_ambiguity_without_taking_another_grant():
    _, session = call()
    first = session_types.CallLeg("browser:account:first", session_types.LegKind.BROWSER,
        endpoint_id="account", media_client_id="first")
    second = session_types.CallLeg("browser:account:second", session_types.LegKind.BROWSER,
        endpoint_id="account", media_client_id="second")
    session.add_leg(first)
    session.add_leg(second)
    with pytest.raises(RuntimeError, match="multiple"):
        find_document_participant(session, "account")
    assert find_document_participant(session, "account", media_client_id="first") is first
    assert find_document_participant(session, "account", leg_id=second.leg_id) is second
    assert find_document_participant(session, "account", media_client_id="first", leg_id=second.leg_id) is None
    assert find_document_participant(session, "different", leg_id=first.leg_id) is None
