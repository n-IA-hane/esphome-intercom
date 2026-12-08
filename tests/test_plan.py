"""The injected Plan executes the same admitted application contract."""

from dataclasses import dataclass

import pytest

from tests.support.module_loader import load_voip_stack_module


plan_types = load_voip_stack_module("pbx.plan.plan")
routing = load_voip_stack_module('pbx.call.origin')
router = load_voip_stack_module("pbx.plan.router")
selection = load_voip_stack_module("pbx.plan.routing")
route_selection = load_voip_stack_module("pbx.call.route_selection")
registry_types = load_voip_stack_module('pbx.runtime.registry')
executor = load_voip_stack_module('pbx.call.operations')
application_receipt = load_voip_stack_module("pbx.call.application_receipt")


@dataclass
class Application:
    session: object
    media: object = None
    commit_receipt: object = None

    @property
    def resource_name(self):
        return f"test_application:{self.session.call_id}"


def current_call():
    registry = registry_types.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("source", state="ringing", owner="router",
        source_endpoint_id="origin")
    session.set_routing(origin=routing.CallOrigin("extension", "ha"),
        permissions=routing.CallPermissions(("origin", "retained")))
    return registry, session


def configured_plan(decision, entries, admit=lambda decision, *_: decision):
    return plan_types.Plan(resolve=lambda *_: decision, admit=admit,
        applications=plan_types.ApplicationRegistry(entries))


def test_admitting_a_scoped_directory_decision_does_not_repeat_the_lookup():
    _, session = current_call()
    selected = router.RouteDecision(router.RouteAction.DIRECT, target="Desk")
    queries = []

    def resolve(target, entries, account_id, trunk_id):
        queries.append((target, account_id, trunk_id))
        return selected

    plan = plan_types.Plan(resolve=resolve, admit=lambda decision, *_: decision,
                           applications=plan_types.ApplicationRegistry({}))
    decision = plan.lookup("204", (), source_endpoint_id="lobby", trunk_id="main")
    execution = plan.resolve(session.routing_origin, session.routing_permissions,
                             route_selection.DestinationSelection("204"), "204", decision=decision)
    assert execution.step.decision is selected
    assert queries == [("204", "lobby", "main")]


def test_application_continuation_reuses_admission_without_acquiring_the_source():
    _registry, session = current_call()
    decisions = {name: router.RouteDecision(kind, target=name) for name, kind in (
        ("Closed", router.RouteAction.QUEUE), ("Support", router.RouteAction.QUEUE),
        ("Desk", router.RouteAction.DIRECT))}
    rejected, admitted = [], []
    def prepare(request):
        rejected.append(request.decision.target)
        target = {"Closed": "Support", "Support": "Desk"}[request.decision.target]
        return plan_types.ApplicationContinuation(route_selection.DestinationSelection.configured(target))
    def admit(decision, origin, permissions, selected):
        admitted.append((decision.target, origin, permissions, selected))
        return decision
    async def unreachable(_request):
        raise AssertionError("Preparation cannot install an application")
    plan = plan_types.Plan(resolve=lambda target, _entries, _account, _trunk: decisions[target], admit=admit,
        applications=plan_types.ApplicationRegistry({"queue": unreachable}, admissions={"queue": prepare}))
    chosen = route_selection.DestinationSelection.collected("Closed")
    execution = plan.resolve(session.routing_origin, session.routing_permissions, chosen, "Closed")
    before = session.control, session.phase, tuple(session.resources), dict(session.legs), session.revision
    result = plan.prepare(execution, plan_types.ApplicationRequest(session, None, execution.step.decision))
    assert result.dialed == "Desk" and result.step.kind is plan_types.StepKind.DIAL
    assert rejected == ["Closed", "Support"]
    assert [item[0] for item in admitted] == ["Closed", "Support", "Desk"]
    assert all(item[1] is session.routing_origin and item[2] is session.routing_permissions for item in admitted)
    assert admitted[0][3] is chosen
    assert all(item[3].source is route_selection.DestinationSource.CONFIGURATION for item in admitted[1:])
    assert (session.control, session.phase, tuple(session.resources), dict(session.legs), session.revision) == before


@pytest.mark.parametrize("cycle", [False, True])
def test_application_continuation_stops_at_cycle_or_original_hop_budget(cycle):
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    _registry, session = current_call()
    seen = []
    async def unreachable(_request):
        raise AssertionError("Preparation cannot install an application")
    def prepare(request):
        number = int(request.decision.target)
        seen.append(number)
        target = str((number + 1) % 2 if cycle else number + 1)
        return plan_types.ApplicationContinuation(route_selection.DestinationSelection.configured(target))
    plan = plan_types.Plan(resolve=lambda target, _entries, _account, _trunk: router.RouteDecision(router.RouteAction.QUEUE, target=target),
        admit=lambda decision, *_: decision,
        applications=plan_types.ApplicationRegistry({"queue": unreachable}, admissions={"queue": prepare}))
    execution = plan.resolve(session.routing_origin, session.routing_permissions,
        route_selection.DestinationSelection("0"), "0")
    control = session.control
    with pytest.raises(PlanAdmissionError) as failure:
        plan.prepare(execution, plan_types.ApplicationRequest(session, None, execution.step.decision))
    assert failure.value.cause is plan_types.TerminalReason.ROUTE_FAILED
    assert failure.value.code == "route_hop_limit_exceeded"
    assert seen == ([0, 1] if cycle else list(range(9)))
    assert session.live and session.control is control and not session.resources


@pytest.mark.asyncio
async def test_application_execution_keeps_canonical_origin_and_exact_admitted_decision():
    _registry, session = current_call()
    decision = router.RouteDecision(router.RouteAction.AUTOMATION, target="service")
    admitted = []
    def admit(route, origin, permissions, selected):
        admitted.append((route, origin, permissions, selected))
        return route
    async def start(request):
        assert request.session is session
        assert request.operation.current
        application = Application(session)
        def install():
            session.add_resource(application.resource_name, application, None)
            session.control.bind_application(application)
            application.commit_receipt = application_receipt.ApplicationCommitReceipt.capture(session, application)
        request.operation.commit(install)
        return plan_types.ApplicationResult.accepted(application)
    plan = configured_plan(decision, {"automation": start}, admit)
    selected = route_selection.DestinationSelection("service")
    resolved = plan.resolve(session.routing_origin, session.routing_permissions, selected, "service")
    result = await plan.execute(resolved,
        plan_types.ApplicationRequest(session, None, resolved.step.decision))
    assert result.disposition is plan_types.ApplicationDisposition.ACCEPTED
    assert result.application.commit_receipt.current
    assert session.control.application is result.application
    assert admitted == [(decision, session.routing_origin, session.routing_permissions, selected)]


@pytest.mark.asyncio
async def test_refused_application_cannot_change_call_phase_or_terminal_cause():
    _registry, session = current_call()
    decision = router.RouteDecision(router.RouteAction.AUTOMATION, target="unknown")
    plan = configured_plan(decision, {})
    resolved = plan.resolve(session.routing_origin, session.routing_permissions,
        route_selection.DestinationSelection("unknown"), "unknown")
    before = session.phase, session.control, session.terminal_reason
    result = await plan.execute(resolved,
        plan_types.ApplicationRequest(session, None, resolved.step.decision))
    assert result.disposition is plan_types.ApplicationDisposition.REFUSED
    assert result.cause is plan_types.TerminalReason.NOT_FOUND
    assert session.live and (session.phase, session.control, session.terminal_reason) == before


@pytest.mark.asyncio
async def test_late_application_result_cannot_adopt_a_successor_installation():
    _registry, session = current_call()
    decision = router.RouteDecision(router.RouteAction.AUTOMATION, target="service")
    captured = []
    async def start(request):
        original = Application(session)
        def install():
            session.add_resource(original.resource_name, original, None)
            session.control.bind_application(original)
            original.commit_receipt = application_receipt.ApplicationCommitReceipt.capture(session, original)
        request.operation.commit(install)
        successor = Application(session)
        session.release_resource(original.resource_name, value=original)
        session.add_resource(successor.resource_name, successor, None)
        session.control.bind_application(successor)
        successor.commit_receipt = application_receipt.ApplicationCommitReceipt.capture(session, successor)
        captured.append(successor)
        return plan_types.ApplicationResult.accepted(original)
    plan = configured_plan(decision, {"automation": start})
    resolved = plan.resolve(session.routing_origin, session.routing_permissions,
        route_selection.DestinationSelection("service"), "service")
    with pytest.raises(executor.OperationRevoked):
        await plan.execute(resolved, plan_types.ApplicationRequest(session, None, resolved.step.decision))
    assert session.control.application is captured[0]
    assert captured[0].commit_receipt.current and session.live


@pytest.mark.asyncio
async def test_executor_rejects_replaced_route_value_before_any_application_runs():
    _registry, session = current_call()
    decision = router.RouteDecision(router.RouteAction.AUTOMATION, target="service")
    calls = []
    async def start(request):
        calls.append(request)
        return plan_types.ApplicationResult.refused(plan_types.TerminalReason.BUSY)
    plan = configured_plan(decision, {"automation": start})
    resolved = plan.resolve(session.routing_origin, session.routing_permissions,
        route_selection.DestinationSelection("service"), "service")
    equal_but_unadmitted = router.RouteDecision(router.RouteAction.AUTOMATION, target="service")
    with pytest.raises(ValueError):
        await plan.execute(resolved, plan_types.ApplicationRequest(session, None, equal_but_unadmitted))
    assert not calls


@pytest.mark.asyncio
async def test_registered_dial_reports_start_without_claiming_an_answer():
    _registry, session = current_call()
    decision = router.RouteDecision(router.RouteAction.DIRECT, target="desk")
    started = []
    async def dial(execution, request):
        assert execution.step.decision is decision
        assert request.session is session
        started.append(request)
        return plan_types.RouteLaunch(session, None)
    plan = plan_types.Plan(resolve=lambda *_: decision, admit=lambda decision, *_: decision,
        applications=plan_types.ApplicationRegistry({}), dial=dial)
    execution = plan.resolve(session.routing_origin, session.routing_permissions,
        route_selection.DestinationSelection("desk"), "desk")
    phase = session.phase
    result = await plan.execute(execution, plan_types.ApplicationRequest(session, None, decision))
    assert isinstance(result, plan_types.RouteLaunch)
    assert len(started) == 1 and not session.answer_committed and session.phase is phase


@pytest.mark.asyncio
async def test_pickup_selects_retained_call_without_creating_a_second_call():
    registry, retained = current_call()
    roster = load_voip_stack_module("pbx.plan.roster")
    decision = router.RouteDecision(router.RouteAction.PARKING, target="701",
        entry=roster.RosterEntry("701"),
        parking=selection.ParkingDestination(selection.ParkingMode.PICKUP, "701"))
    plan = configured_plan(decision, {})
    execution = plan.resolve(routing.CallOrigin("extension", "extension"),
        routing.CallPermissions(("picker",)), route_selection.DestinationSelection("701"), "701")
    async def pickup(selected, request):
        assert selected is execution and request.session is None
        assert request.source_endpoint_id == "picker"
        assert registry.sessions == {retained.call_id: retained}
        return retained
    result = await plan.execute(execution,
        plan_types.ApplicationRequest(None, None, decision, source_endpoint_id="picker"), pickup=pickup)
    assert result is retained and registry.sessions == {retained.call_id: retained}


@pytest.mark.asyncio
async def test_non_pickup_step_requires_an_existing_call_before_dispatch():
    decision = router.RouteDecision(router.RouteAction.DIRECT, target="desk")
    plan = configured_plan(decision, {})
    execution = plan.resolve(routing.CallOrigin(), routing.CallPermissions(),
        route_selection.DestinationSelection("desk"), "desk")
    with pytest.raises(ValueError, match="requires an existing call"):
        await plan.execute(execution, plan_types.ApplicationRequest(None, None, decision))
