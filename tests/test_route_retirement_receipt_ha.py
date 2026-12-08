"""Real route dispatch retains one exact Dial retirement across cleanup I/O."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import asyncio
from dataclasses import replace

from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, DialDisposition, DialOutcome
from custom_components.voip_stack.ha.composition.routing.forward_group import ForwardGroup
from custom_components.voip_stack.ha.composition.routing.forward_operation import ForwardOperation
from custom_components.voip_stack.pbx.dial.forward_plan import ForwardPlan
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardSource
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork
from custom_components.voip_stack.pbx.dial.route_abort import RouteAbortContext
from custom_components.voip_stack.ha.automation.route_decisions import async_release_pending_fork
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
from tests.support.reference_driver import Gate
from tests.test_forward_admission_owner_ha import admission_lab as admission_lab


pytestmark = pytest.mark.ha


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", [
    "pending", "closed", "successor_active", "successor_closed", "control",
])
async def test_route_receipt_survives_only_its_own_drain(admission_lab, completion):
    """Dispatch revokes offers; only that exact admitted Dial may acknowledge it."""
    lab = admission_lab
    registry, session, hass = lab.registry, lab.session, lab.runtime.hass
    runtime = require_runtime_data(hass)
    runtime.endpoints.register(PhoneEndpoint("desk", "Desk", kind=EndpointKind.BROWSER))
    assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
    claim = registry.endpoint_claim_receipt(session.call_id, "desk")
    documents = BrowserDocuments()
    contact = documents.acquire("desk", "document", object(), "owner")
    payload = BrowserLeg("desk", "desk", "Desk", "device",
        media_client_id="document", presence_token=contact.token, presence_record=contact)
    route_future = asyncio.get_running_loop().create_future()
    route = PendingRoute(future=route_future, invite=lab.driver.port.invite)
    route.publish(registry, session.call_id)
    route_token = session.control.admit_route()
    session.artifacts.forward_claim = route_token
    source = ForwardSource(session, lab.driver, lab.driver.port, session.control)
    plan = ForwardPlan("desk", RouteDecision(RouteAction.DIRECT), (), (), None,
        False, False, None, "terminate")
    abort = RouteAbortContext(registry, session.call_id,
        initial_pending=route, initial_token=route_token)
    group = ForwardGroup(ForwardOperation(lab.runtime, registry, source, plan,
        session.artifacts, abort))
    # The runtime and permanent source are real. This fixture supplies the
    # already prepared document offer without acquiring network media.
    group.session, group.generation = session, session.generation
    owner = DialAttempt(session, offers=DocumentOffers(current=lambda leg: documents.is_current(leg.presence_record), legs=[payload]),
        attempts=[], route_future=route_future, claims=(claim,))
    group.dial_attempt = owner
    candidate = owner.offers.candidate(payload)
    closing = Gate()
    started = asyncio.Event()
    closes = 0
    successor = None
    successor_claim = None
    successor_forward = None
    successor_done = asyncio.Event()

    async def dial_document():
        started.set()
        return await candidate.dial()

    async def close_document(mode):
        nonlocal closes
        closes += 1
        await closing.wait()
        await candidate.close(mode)

    async def route_command():
        await asyncio.shield(route_future)
        return DialOutcome(DialDisposition.REROUTE)

    async def close_control(_mode):
        return None

    async def adopt_document(_payload):
        raise AssertionError("A withdrawn document cannot be adopted")

    async def forward_owner():
        nonlocal successor, successor_claim, successor_forward
        result, captured = await run_pickup_fork(session,
            [replace(candidate, dial=dial_document, close=close_document),
             DialCandidate("route", route_command, close_control, control=True)],
            {candidate.candidate_id: payload}, invite=source.invite,
            commit_winner=lambda *_: True, adopt_winner=adopt_document)
        assert captured is owner
        assert result.retirement is not None, "Route dispatch lost the exact retirement receipt"
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert not owner.accepting and not owner.operation.current
        if completion != "pending":
            closing.release.set()
            await result.retirement.wait()
            await owner.close()
            assert session.artifacts.dial_attempt is None
        if completion.startswith("successor"):
            assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
            successor_claim = registry.endpoint_claim_receipt(session.call_id, "desk")
            successor = DialAttempt(session, offers=DocumentOffers(current=lambda _leg: True),
                claims=(successor_claim,))
            session.release_task_name("forward", asyncio.current_task())
            successor_forward = session.create_task(successor_done.wait(), name="forward")
            if completion == "successor_closed":
                await successor.close()
                assert session.artifacts.dial_attempt is None
        elif completion == "control":
            session.install_conversation_control("successor")
        group.finish_route_retirement(result.retirement)
        return result

    if completion != "pending":
        closing.release.set()
    previous = session.create_task(forward_owner(), name="forward")
    try:
        await asyncio.wait_for(started.wait(), 1)
        command = async_release_pending_fork(hass, registry, session.call_id,
            {"destination": "sip:next@example.invalid", "on_failure": "terminate"})
        if completion in {"pending", "closed"}:
            assert await asyncio.wait_for(command, 1)
            assert session.control is source.control
            assert not owner.accepting
            if completion == "pending":
                assert not closing.release.is_set()
                assert claim.retained and not claim.current
            else:
                assert owner.route_retirement.drain.done()
                assert not claim.retained
        else:
            with pytest.raises(ServiceValidationError, match="changed during route retirement"):
                await asyncio.wait_for(command, 1)
            if successor is not None:
                assert successor_claim.current
                assert registry.task_for(session.call_id, "forward") is successor_forward
                assert not successor_forward.done()
                if completion == "successor_active":
                    assert successor.accepting
        assert lab.driver.current() and not lab.driver.port.closed
        assert closes == 1
        await previous
    finally:
        closing.release.set()
        successor_done.set()
        await asyncio.gather(previous, return_exceptions=True)
        await registry.shutdown()
        documents.close()
    assert not session.tasks and not session.cleanup_tasks
    assert lab.driver.port.closes == 1


@pytest.mark.asyncio
async def test_failed_successor_admission_restores_the_exact_last_dial_identity(admission_lab):
    """Publication rollback restores the retained identity, not an empty slot."""
    lab = admission_lab
    owner = DialAttempt(lab.session, offers=DocumentOffers(current=lambda _leg: True))

    async def drain():
        return None

    retirement = owner.retire_for_route(drain)
    await retirement.wait()
    await owner.close()
    successor = None
    try:
        with pytest.raises(RuntimeError, match="successor publication rejected"):
            with SessionHandoff(lab.registry, lab.session):
                successor = DialAttempt(lab.session, offers=DocumentOffers(current=lambda _leg: True))
                assert lab.session.artifacts.dial_operation is successor.operation
                raise RuntimeError("successor publication rejected")
        assert lab.session.artifacts.dial_attempt is None
        assert lab.session.artifacts.dial_operation is owner.operation
        assert owner.owns_route_retirement(retirement)
        assert not successor.operation.current
        assert lab.driver.current() and not lab.driver.port.closed
    finally:
        if successor is not None:
            await successor.close()
        await lab.registry.shutdown()


@pytest.mark.asyncio
async def test_failed_retirement_request_restores_offer_authority(admission_lab):
    """A rejected transaction cannot leave either admission half committed."""
    lab = admission_lab
    owner = DialAttempt(lab.session, offers=DocumentOffers(current=lambda _leg: True))
    try:
        with pytest.raises(RuntimeError, match="request publication rejected"):
            with SessionHandoff(lab.registry, lab.session):
                request = owner.request_route_retirement()
                assert request.current and not owner.operation.current
                raise RuntimeError("request publication rejected")
        assert owner.accepting and owner.operation.current
        assert not owner.retirement_requested and not request.current
        assert lab.session.artifacts.dial_operation is owner.operation
        assert not lab.session.cleanup_tasks
    finally:
        await lab.registry.shutdown()
